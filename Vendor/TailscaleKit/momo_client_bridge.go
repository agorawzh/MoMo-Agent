// Copyright (c) MoMo Agent contributors. SPDX-License-Identifier: BSD-3-Clause
package main

/*
#include <errno.h>
#include <stdlib.h>
*/
import "C"
import (
	"context"
	crand "crypto/rand"
	"crypto/subtle"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/net/http2"
	"tailscale.com/tailcfg"
)

const (
	momoLocalProxyAuthHeader = "X-MoMo-Local-Proxy-Auth"
	momoTailnetPeerHeader    = "X-MoMo-Tailnet-Peer"
	momoLaneHeader           = "X-MoMo-Lane"
	momoResetLaneHeader      = "X-MoMo-Reset-Lane"
	momoProbeLane            = "probe"
	momoTailnetPort          = 8767
	momoDefaultDialTimeout   = 10 * time.Second
	momoProbeDialTimeout     = 5 * time.Second
)

var (
	momoTailnetCgnatPrefix = netip.MustParsePrefix("100.64.0.0/10")
	momoClientBridges      = struct {
		sync.Mutex
		m map[C.int]*momoClientBridge
	}{m: make(map[C.int]*momoClientBridge)}
)

type momoDialFunc func(ctx context.Context, network, addr string) (net.Conn, error)

type momoTrackedUpstreamConn struct {
	net.Conn
	owner *momoLaneState
	once  sync.Once
}

func (c *momoTrackedUpstreamConn) Close() error {
	var err error
	c.once.Do(func() {
		c.owner.mu.Lock()
		delete(c.owner.conns, c)
		c.owner.mu.Unlock()
		err = c.Conn.Close()
	})
	return err
}

type momoLaneState struct {
	h2     *http2.Transport
	h1     *http.Transport
	mu     sync.Mutex
	closed bool
	conns  map[*momoTrackedUpstreamConn]struct{}
}

func newMoMoLaneState(baseDial momoDialFunc, dialTimeout time.Duration, ephemeral bool) *momoLaneState {
	st := &momoLaneState{
		conns: make(map[*momoTrackedUpstreamConn]struct{}),
	}
	trackedDial := func(ctx context.Context, network, addr string) (net.Conn, error) {
		dialCtx := ctx
		var cancel context.CancelFunc
		if dialTimeout > 0 {
			if deadline, ok := ctx.Deadline(); !ok || time.Until(deadline) > dialTimeout {
				dialCtx, cancel = context.WithTimeout(ctx, dialTimeout)
				defer cancel()
			}
		}
		conn, err := baseDial(dialCtx, network, addr)
		if err != nil {
			return nil, err
		}
		tracked := &momoTrackedUpstreamConn{Conn: conn, owner: st}
		st.mu.Lock()
		if st.closed {
			st.mu.Unlock()
			_ = conn.Close()
			return nil, net.ErrClosed
		}
		st.conns[tracked] = struct{}{}
		st.mu.Unlock()
		return tracked, nil
	}
	st.h2 = &http2.Transport{
		AllowHTTP: true,
		DialTLSContext: func(ctx context.Context, _ string, addr string, _ *tls.Config) (net.Conn, error) {
			return trackedDial(ctx, "tcp", addr)
		},
		ReadIdleTimeout:            30 * time.Second,
		PingTimeout:                15 * time.Second,
		MaxReadFrameSize:           16 << 10, // Keep 16 KiB frames so large responses never block PING/interactive streams over slow DERP
		DisableCompression:         true,
		StrictMaxConcurrentStreams: false,
	}
	st.h1 = &http.Transport{
		Proxy:               nil,
		DialContext:         trackedDial,
		MaxIdleConns:        32,
		MaxIdleConnsPerHost: 16,
		IdleConnTimeout:     120 * time.Second,
		DisableKeepAlives:   ephemeral,
		DisableCompression:  true,
		ForceAttemptHTTP2:   false,
	}
	return st
}

func (s *momoLaneState) closeIdle() {
	s.h2.CloseIdleConnections()
	s.h1.CloseIdleConnections()
}

func (s *momoLaneState) closeAll() {
	s.mu.Lock()
	s.closed = true
	active := make([]*momoTrackedUpstreamConn, 0, len(s.conns))
	for c := range s.conns {
		active = append(active, c)
	}
	s.conns = make(map[*momoTrackedUpstreamConn]struct{})
	s.mu.Unlock()
	for _, c := range active {
		_ = c.Close()
	}
	s.h2.CloseIdleConnections()
	s.h1.CloseIdleConnections()
}

// momoLaneTransport multiplexes all requests in one traffic lane over a
// persistent HTTP/2 (h2c) TCP connection dialed directly through tsnet.Server.Dial, with
// automatic sticky fallback to persistent HTTP/1.1 keep-alive for older HTTP/1.1-only Macs,
// and atomic lane reset to forcibly evict half-open/blackholed connections even with active streams.
type momoLaneTransport struct {
	dial          momoDialFunc
	fallbackPeers *sync.Map // peer host:port -> HTTP/1 preference expiry
	dialTimeout   time.Duration
	ephemeral     bool
	mu            sync.RWMutex
	state         *momoLaneState
}

func newMoMoLaneTransport(dial momoDialFunc, legacyPeers *sync.Map, dialTimeout time.Duration, ephemeral bool) *momoLaneTransport {
	return &momoLaneTransport{
		dial:          dial,
		fallbackPeers: legacyPeers,
		dialTimeout:   dialTimeout,
		ephemeral:     ephemeral,
		state:         newMoMoLaneState(dial, dialTimeout, ephemeral),
	}
}

func (t *momoLaneTransport) currentState() *momoLaneState {
	t.mu.RLock()
	st := t.state
	t.mu.RUnlock()
	return st
}

func isH2CProtocolRejection(err error) bool {
	if err == nil {
		return false
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "http/1.1 header") || strings.Contains(msg, "malformed http response")
}

func (t *momoLaneTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	st := t.currentState()
	if st == nil {
		return nil, net.ErrClosed
	}
	peer := req.URL.Host
	if until, ok := t.fallbackPeers.Load(peer); ok && time.Now().Before(until.(time.Time)) {
		return st.h1.RoundTrip(req)
	}
	resp, err := st.h2.RoundTrip(req)
	if err == nil {
		return resp, nil
	}
	if req.Context().Err() != nil {
		return nil, err
	}
	rejected := isH2CProtocolRejection(err)
	if rejected {
		t.fallbackPeers.Store(peer, time.Now().Add(10*time.Minute))
	}
	// Some HTTP/1-only peers close on the h2 preface before returning a parseable header.
	// A transient h2c reset/EOF on a warm socket must first retry h2c once on a fresh dial
	// before falling back to HTTP/1.1, and ONLY true protocol rejection pins fallbackPeers.
	closed := err.Error() == "http2: client conn could not be established" || errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) ||
		errors.Is(err, syscall.EPIPE) || errors.Is(err, syscall.ECONNRESET)
	safeRead := (req.Method == http.MethodGet || req.Method == http.MethodHead) && (req.Body == nil || req.Body == http.NoBody)
	if safeRead && closed && !rejected {
		if retryResp, retryErr := st.h2.RoundTrip(req); retryErr == nil {
			return retryResp, nil
		} else if req.Context().Err() != nil {
			return nil, retryErr
		} else if isH2CProtocolRejection(retryErr) {
			rejected = true
			t.fallbackPeers.Store(peer, time.Now().Add(10*time.Minute))
		}
	}
	if safeRead && (rejected || closed) {
		resp, fallbackErr := st.h1.RoundTrip(req)
		if fallbackErr == nil && rejected {
			t.fallbackPeers.Store(peer, time.Now().Add(10*time.Minute))
		}
		return resp, fallbackErr
	}
	return nil, err
}

func (t *momoLaneTransport) CloseIdleConnections() {
	if st := t.currentState(); st != nil {
		st.closeIdle()
	}
}

func (t *momoLaneTransport) reset() {
	t.mu.Lock()
	old := t.state
	t.state = newMoMoLaneState(t.dial, t.dialTimeout, t.ephemeral)
	t.mu.Unlock()
	if old != nil {
		old.closeAll()
	}
}

func (t *momoLaneTransport) close() {
	t.mu.Lock()
	old := t.state
	t.state = nil
	t.mu.Unlock()
	if old != nil {
		old.closeAll()
	}
}

// momoClientBridge exposes a rebindable 127.0.0.1 HTTP forwarder that feeds directly into
// tsnet.Server.Dial via independent h2c transports for each traffic lane.
//
// When iOS suspends the process and reclaims the loopback listening socket, ensureListener
// rebinds 127.0.0.1:0 in <1ms without tearing down or cold-restarting the tsnet.Server.
type momoClientBridge struct {
	mu           sync.Mutex
	token        string
	dial         momoDialFunc
	legacyPeers  *sync.Map
	validatePeer func(string) (string, error)
	lanes        map[string]*momoLaneTransport
	baseCtx      context.Context
	cancel       context.CancelFunc
	ln           net.Listener
	srv          *http.Server
	addr         string
	closed       bool
}

func defaultValidateTailnetPeer(raw string) (string, error) {
	ap, err := netip.ParseAddrPort(strings.TrimSpace(raw))
	if err != nil || !ap.IsValid() || !ap.Addr().Is4() || !momoTailnetCgnatPrefix.Contains(ap.Addr()) || ap.Port() != momoTailnetPort {
		return "", errors.New("invalid tailnet peer")
	}
	return ap.String(), nil
}

func newMoMoClientBridge(dial momoDialFunc, validatePeer func(string) (string, error)) (*momoClientBridge, error) {
	var raw [16]byte
	if _, err := crand.Read(raw[:]); err != nil {
		return nil, err
	}
	if validatePeer == nil {
		validatePeer = defaultValidateTailnetPeer
	}
	ctx, cancel := context.WithCancel(context.Background())
	legacyPeers := new(sync.Map)
	lanes := make(map[string]*momoLaneTransport)
	for _, name := range []string{"interactive", "attachments", "events", "playback", "stickers", "bulk", "context", "desktop-control", "desktop-media"} {
		lanes[name] = newMoMoLaneTransport(dial, legacyPeers, momoDefaultDialTimeout, false)
	}
	return &momoClientBridge{
		token:        hex.EncodeToString(raw[:]),
		dial:         dial,
		legacyPeers:  legacyPeers,
		validatePeer: validatePeer,
		lanes:        lanes,
		baseCtx:      ctx,
		cancel:       cancel,
	}, nil
}

func (b *momoClientBridge) newReverseProxy(lane *momoLaneTransport) *httputil.ReverseProxy {
	rp := &httputil.ReverseProxy{
		Transport:     lane,
		FlushInterval: -1,
		Director: func(req *http.Request) {
			peer := req.Header.Get(momoTailnetPeerHeader)
			req.Header.Del(momoLocalProxyAuthHeader)
			req.Header.Del(momoTailnetPeerHeader)
			req.Header.Del(momoLaneHeader)
			req.Header.Del(momoResetLaneHeader)
			req.URL.Scheme = "http"
			req.URL.Host = peer
			req.Host = peer
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			// On pre-header transport failures (peer offline / reset / timeout), close the
			// local connection cleanly instead of synthesizing a 502 HTML page so URLSession
			// observes a real URLError and transport retry/recovery policies behave accurately.
			if hj, ok := w.(http.Hijacker); ok {
				if conn, _, hijackErr := hj.Hijack(); hijackErr == nil {
					_ = conn.Close()
					return
				}
			}
			w.WriteHeader(http.StatusBadGateway)
		},
	}
	return rp
}

func (b *momoClientBridge) handler() http.Handler {
	proxies := make(map[string]*httputil.ReverseProxy, len(b.lanes))
	for name, lane := range b.lanes {
		proxies[name] = b.newReverseProxy(lane)
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth := r.Header.Get(momoLocalProxyAuthHeader)
		if subtle.ConstantTimeCompare([]byte(auth), []byte(b.token)) != 1 {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		peer, err := b.validatePeer(r.Header.Get(momoTailnetPeerHeader))
		if err != nil {
			http.Error(w, "invalid peer", http.StatusBadRequest)
			return
		}
		r.Header.Set(momoTailnetPeerHeader, peer)
		laneName := strings.ToLower(strings.TrimSpace(r.Header.Get(momoLaneHeader)))
		resetRequested := strings.TrimSpace(r.Header.Get(momoResetLaneHeader)) == "1"
		if laneName == momoProbeLane {
			// Dedicated unpooled probe lane: always dials a brand-new TCP/h2c connection
			// bypassing all cached lane pools so silent-socket detection never piles onto a dead socket.
			probeLane := newMoMoLaneTransport(b.dial, b.legacyPeers, momoProbeDialTimeout, true)
			defer probeLane.close()
			b.newReverseProxy(probeLane).ServeHTTP(w, r)
			return
		}
		resolved := laneName
		proxy := proxies[resolved]
		if proxy == nil {
			resolved = "bulk"
			proxy = proxies[resolved]
		}
		if resetRequested {
			b.lanes[resolved].reset()
		}
		proxy.ServeHTTP(w, r)
	})
}

func (b *momoClientBridge) listenerAliveLocked() bool {
	if b.ln == nil || b.addr == "" {
		return false
	}
	conn, err := net.DialTimeout("tcp", b.addr, 150*time.Millisecond)
	if err != nil {
		return false
	}
	_ = conn.Close()
	return true
}

func (b *momoClientBridge) ensureListener(forceRebind bool) (string, string, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.closed {
		return "", "", errors.New("client bridge closed")
	}
	if !forceRebind && b.listenerAliveLocked() {
		return b.addr, b.token, nil
	}
	oldSrv := b.srv
	oldLn := b.ln
	b.srv = nil
	b.ln = nil
	b.addr = ""
	if oldSrv != nil {
		_ = oldSrv.Close()
	} else if oldLn != nil {
		_ = oldLn.Close()
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return "", "", err
	}
	srv := &http.Server{
		Handler:           b.handler(),
		BaseContext:       func(net.Listener) context.Context { return b.baseCtx },
		ReadHeaderTimeout: 15 * time.Second,
		IdleTimeout:       120 * time.Second,
		MaxHeaderBytes:    32768,
	}
	b.ln = ln
	b.srv = srv
	b.addr = ln.Addr().String()
	go func(s *http.Server, l net.Listener) {
		_ = s.Serve(l)
	}(srv, ln)
	return b.addr, b.token, nil
}

func (b *momoClientBridge) closeIdleUpstream() {
	for _, lane := range b.lanes {
		lane.CloseIdleConnections()
	}
}

func (b *momoClientBridge) resetUpstream() {
	for _, lane := range b.lanes {
		lane.reset()
	}
}

func (b *momoClientBridge) close() {
	b.mu.Lock()
	if b.closed {
		b.mu.Unlock()
		return
	}
	b.closed = true
	srv := b.srv
	ln := b.ln
	b.srv = nil
	b.ln = nil
	b.addr = ""
	b.mu.Unlock()
	b.cancel()
	if srv != nil {
		_ = srv.Close()
	} else if ln != nil {
		_ = ln.Close()
	}
	for _, lane := range b.lanes {
		lane.close()
	}
}

func getOrCreateClientBridge(sd C.int, s *server) (*momoClientBridge, error) {
	momoClientBridges.Lock()
	defer momoClientBridges.Unlock()
	if getServer(sd) == nil {
		return nil, net.ErrClosed
	}
	if existing := momoClientBridges.m[sd]; existing != nil {
		return existing, nil
	}
	bridge, err := newMoMoClientBridge(s.s.Dial, nil)
	if err != nil {
		return nil, err
	}
	momoClientBridges.m[sd] = bridge
	return bridge, nil
}

func closeMoMoClientBridge(sd C.int) {
	momoClientBridges.Lock()
	bridge := momoClientBridges.m[sd]
	delete(momoClientBridges.m, sd)
	momoClientBridges.Unlock()
	if bridge != nil {
		bridge.close()
	}
}

//export TsnetMoMoEnsureClientProxy
func TsnetMoMoEnsureClientProxy(sd C.int, forceRebind C.int, addrOut *C.char, addrLen C.size_t, tokenOut *C.char) C.int {
	if addrOut == nil || addrLen == 0 || tokenOut == nil {
		return -1
	}
	*addrOut = '\x00'
	*tokenOut = '\x00'
	s := getServer(sd)
	if s == nil {
		return C.EBADF
	}
	bridge, err := getOrCreateClientBridge(sd, s)
	if err != nil {
		return s.recErr(err)
	}
	addr, token, err := bridge.ensureListener(forceRebind != 0)
	if err != nil {
		return s.recErr(err)
	}
	if len(token) != 32 {
		return s.recErr(fmt.Errorf("libtailscale: unexpected bridge token length %d", len(token)))
	}
	out := unsafe.Slice((*byte)(unsafe.Pointer(addrOut)), addrLen)
	n := copy(out, addr)
	if n >= len(out) {
		out[len(out)-1] = '\x00'
		return C.ERANGE
	}
	out[n] = '\x00'
	tok := unsafe.Slice((*byte)(unsafe.Pointer(tokenOut)), 33)
	copy(tok, token)
	tok[32] = '\x00'
	return 0
}

//export TsnetMoMoWake
func TsnetMoMoWake(sd C.int, breakDERP C.int) C.int {
	s := getServer(sd)
	if s == nil {
		return C.EBADF
	}
	momoClientBridges.Lock()
	bridge := momoClientBridges.m[sd]
	momoClientBridges.Unlock()
	clearAutoDirectCache()
	lc, err := s.s.LocalClient()
	if err != nil {
		return s.recErr(err)
	}
	// Run Tailscale's official mobile foreground resume sequence over in-memory LocalClient FIRST
	// (rebind local UDP sockets -> trigger fresh STUN -> optionally recycle stale DERP sockets),
	// then flush/reset upstream client lanes AFTER so fresh retries never dial over a dying DERP socket.
	actions := []string{"rebind", "restun"}
	if breakDERP != 0 {
		actions = append(actions, "break-derp-conns")
	}
	var firstErr error
	for _, action := range actions {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		err := lc.DebugAction(ctx, action)
		cancel()
		if err != nil && firstErr == nil {
			firstErr = err
		}
	}
	if bridge != nil {
		if breakDERP != 0 {
			bridge.resetUpstream()
		} else {
			bridge.closeIdleUpstream()
		}
	}
	return s.recErr(firstErr)
}

//export TsnetMoMoPing
func TsnetMoMoPing(sd C.int, peerIP *C.char, kind *C.char, timeoutMs C.int, jsonOut **C.char) C.int {
	if peerIP == nil || kind == nil || jsonOut == nil {
		return -1
	}
	*jsonOut = nil
	s := getServer(sd)
	if s == nil {
		return C.EBADF
	}
	ip, err := netip.ParseAddr(strings.TrimSpace(C.GoString(peerIP)))
	if err != nil || !ip.Is4() || !momoTailnetCgnatPrefix.Contains(ip) {
		return s.recErr(errors.New("invalid tailnet peer IP"))
	}
	var pingType tailcfg.PingType
	switch strings.ToLower(strings.TrimSpace(C.GoString(kind))) {
	case "disco":
		pingType = tailcfg.PingDisco
	case "tsmp":
		pingType = tailcfg.PingTSMP
	default:
		return s.recErr(errors.New("unsupported ping type"))
	}
	lc, err := s.s.LocalClient()
	if err != nil {
		return s.recErr(err)
	}
	timeout := time.Duration(timeoutMs) * time.Millisecond
	if timeout <= 0 {
		timeout = 3 * time.Second
	}
	if timeout > 15*time.Second {
		timeout = 15 * time.Second
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	res, err := lc.Ping(ctx, ip, pingType)
	if err != nil {
		return s.recErr(err)
	}
	payload, err := json.Marshal(res)
	if err != nil {
		return s.recErr(err)
	}
	*jsonOut = C.CString(string(payload))
	return 0
}

//export TsnetMoMoLoginInteractive
func TsnetMoMoLoginInteractive(sd C.int) C.int {
	s := getServer(sd)
	if s == nil {
		return C.EBADF
	}
	lc, err := s.s.LocalClient()
	if err != nil {
		return s.recErr(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	return s.recErr(lc.StartLoginInteractive(ctx))
}
