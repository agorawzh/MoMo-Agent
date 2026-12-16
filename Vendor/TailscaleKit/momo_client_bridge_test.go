// Copyright (c) MoMo Agent contributors. SPDX-License-Identifier: BSD-3-Clause
package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/net/http2"
	"golang.org/x/net/http2/h2c"
)

type countingListener struct {
	net.Listener
	accepts atomic.Int32
}

func (l *countingListener) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if err == nil {
		l.accepts.Add(1)
	}
	return c, err
}

func TestDefaultValidateTailnetPeer(t *testing.T) {
	for _, valid := range []string{"100.64.0.1:8767", "100.118.16.18:8767", "100.127.255.254:8767"} {
		if _, err := defaultValidateTailnetPeer(valid); err != nil {
			t.Fatalf("expected valid peer %q, got %v", valid, err)
		}
	}
	for _, invalid := range []string{
		"", "127.0.0.1:8767", "192.168.1.1:8767", "100.63.255.255:8767",
		"100.128.0.1:8767", "100.64.0.1:80", "100.64.0.1:443", "[fd7a:115c:a1e0::1]:8767",
	} {
		if _, err := defaultValidateTailnetPeer(invalid); err == nil {
			t.Fatalf("expected invalid peer %q to be rejected", invalid)
		}
	}
}

func TestMoMoClientBridgeH2CMultiplexingLanesAndRebind(t *testing.T) {
	var seenHeaders sync.Map
	releaseSSE := make(chan struct{})
	backendMux := http.NewServeMux()
	backendMux.HandleFunc("/echo", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(momoLocalProxyAuthHeader) != "" || r.Header.Get(momoTailnetPeerHeader) != "" || r.Header.Get(momoLaneHeader) != "" {
			t.Errorf("internal bridge headers leaked to upstream: %v", r.Header)
		}
		seenHeaders.Store(r.URL.Query().Get("id"), r.Proto)
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"proto":%q,"id":%q}`, r.Proto, r.URL.Query().Get("id"))
	})
	backendMux.HandleFunc("/sse", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "data: ready\n\n")
		w.(http.Flusher).Flush()
		<-releaseSSE
		fmt.Fprint(w, "data: done\n\n")
		w.(http.Flusher).Flush()
	})

	rawLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	cntLn := &countingListener{Listener: rawLn}
	h2s := &http2.Server{MaxConcurrentStreams: 128}
	backendSrv := &http.Server{Handler: h2c.NewHandler(backendMux, h2s)}
	go func() { _ = backendSrv.Serve(cntLn) }()
	defer backendSrv.Close()
	peerAddr := rawLn.Addr().String()

	dialer := &net.Dialer{Timeout: 5 * time.Second}
	bridge, err := newMoMoClientBridge(dialer.DialContext, func(raw string) (string, error) {
		if raw != peerAddr {
			return "", fmt.Errorf("unexpected peer %q", raw)
		}
		return raw, nil
	})
	if err != nil {
		t.Fatal(err)
	}
	defer bridge.close()

	addr, token, err := bridge.ensureListener(false)
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{Proxy: nil}}

	// 1. Auth rejection without token.
	unauthReq, _ := http.NewRequest("GET", "http://"+addr+"/echo?id=unauth", nil)
	unauthReq.Header.Set(momoTailnetPeerHeader, peerAddr)
	resp, err := client.Do(unauthReq)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 without bridge auth, got %d", resp.StatusCode)
	}

	// 2. Open SSE stream on interactive lane + run 4 concurrent interactive requests;
	// all 5 must multiplex over HTTP/2 on a SINGLE TCP connection to the backend.
	sseReq, _ := http.NewRequest("GET", "http://"+addr+"/sse", nil)
	sseReq.Header.Set(momoLocalProxyAuthHeader, token)
	sseReq.Header.Set(momoTailnetPeerHeader, peerAddr)
	sseReq.Header.Set(momoLaneHeader, "interactive")
	sseResp, err := client.Do(sseReq)
	if err != nil {
		t.Fatal(err)
	}
	defer sseResp.Body.Close()
	reader := bufio.NewReader(sseResp.Body)
	firstLine, err := reader.ReadString('\n')
	if err != nil || firstLine != "data: ready\n" {
		t.Fatalf("SSE failed to flush immediately: line=%q err=%v", firstLine, err)
	}

	var wg sync.WaitGroup
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			req, _ := http.NewRequest("GET", fmt.Sprintf("http://%s/echo?id=i%d", addr, idx), nil)
			req.Header.Set(momoLocalProxyAuthHeader, token)
			req.Header.Set(momoTailnetPeerHeader, peerAddr)
			req.Header.Set(momoLaneHeader, "interactive")
			r, err := client.Do(req)
			if err != nil {
				t.Errorf("interactive request %d failed: %v", idx, err)
				return
			}
			body, _ := io.ReadAll(r.Body)
			r.Body.Close()
			if r.StatusCode != 200 || !strings.Contains(string(body), "HTTP/2.0") {
				t.Errorf("expected HTTP/2.0 200, got %d %s", r.StatusCode, string(body))
			}
		}(i)
	}
	wg.Wait()
	if got := cntLn.accepts.Load(); got != 1 {
		t.Fatalf("expected all 5 interactive streams (SSE + 4 GETs) on 1 TCP conn, got %d accepts", got)
	}

	// 3. Bulk lane must open its own separate TCP connection (2 total) so bulk cannot HoL-block interactive.
	bulkReq, _ := http.NewRequest("GET", "http://"+addr+"/echo?id=bulk1", nil)
	bulkReq.Header.Set(momoLocalProxyAuthHeader, token)
	bulkReq.Header.Set(momoTailnetPeerHeader, peerAddr)
	bulkReq.Header.Set(momoLaneHeader, "bulk")
	bulkResp, err := client.Do(bulkReq)
	if err != nil {
		t.Fatal(err)
	}
	bulkBody, _ := io.ReadAll(bulkResp.Body)
	bulkResp.Body.Close()
	if bulkResp.StatusCode != 200 || !strings.Contains(string(bulkBody), "HTTP/2.0") {
		t.Fatalf("expected bulk HTTP/2.0 200, got %d %s", bulkResp.StatusCode, string(bulkBody))
	}
	if got := cntLn.accepts.Load(); got != 2 {
		t.Fatalf("expected bulk lane to use separate TCP conn (2 total), got %d", got)
	}
	close(releaseSSE)

	// 4. Simulate iOS reclaiming the local 127.0.0.1 listener while suspended:
	// ensureListener(false) must detect the dead socket and rebind a fresh port with the same token!
	bridge.mu.Lock()
	_ = bridge.ln.Close()
	bridge.mu.Unlock()
	newAddr, newToken, err := bridge.ensureListener(false)
	if err != nil {
		t.Fatalf("expected seamless rebind after listener reclamation, got %v", err)
	}
	if newAddr == addr {
		t.Fatalf("expected fresh loopback port after rebind, got same %q", newAddr)
	}
	if newToken != token {
		t.Fatalf("expected bridge token preserved across rebind")
	}
	reboundReq, _ := http.NewRequest("GET", "http://"+newAddr+"/echo?id=rebound", nil)
	reboundReq.Header.Set(momoLocalProxyAuthHeader, newToken)
	reboundReq.Header.Set(momoTailnetPeerHeader, peerAddr)
	reboundReq.Header.Set(momoLaneHeader, "interactive")
	reboundResp, err := client.Do(reboundReq)
	if err != nil {
		t.Fatalf("request on rebound bridge failed: %v", err)
	}
	reboundResp.Body.Close()
	if reboundResp.StatusCode != 200 {
		t.Fatalf("expected 200 after rebind, got %d", reboundResp.StatusCode)
	}
}

func TestMoMoClientBridgeFallsBackToHTTP11AndClosesOnDialFailure(t *testing.T) {
	// Legacy HTTP/1.1-only Mac server (no h2c support).
	legacy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"proto":%q}`, r.Proto)
	}))
	defer legacy.Close()
	peerAddr := strings.TrimPrefix(legacy.URL, "http://")

	dialer := &net.Dialer{Timeout: 5 * time.Second}
	bridge, err := newMoMoClientBridge(dialer.DialContext, func(raw string) (string, error) {
		return raw, nil
	})
	if err != nil {
		t.Fatal(err)
	}
	defer bridge.close()
	addr, token, err := bridge.ensureListener(false)
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{Proxy: nil}}

	req, _ := http.NewRequest("GET", "http://"+addr+"/v1/capabilities", nil)
	req.Header.Set(momoLocalProxyAuthHeader, token)
	req.Header.Set(momoTailnetPeerHeader, peerAddr)
	req.Header.Set(momoLaneHeader, "interactive")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("expected automatic fallback to HTTP/1.1, got %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 || !strings.Contains(string(body), "HTTP/1.1") {
		t.Fatalf("expected HTTP/1.1 fallback 200, got %d %s", resp.StatusCode, string(body))
	}

	// Negotiating with an older Mac on chat also prepares a new upload lane for its first POST.
	upload, _ := http.NewRequest("POST", "http://"+addr+"/context/v1/audio/chunks", strings.NewReader("recording"))
	upload.Header = req.Header.Clone()
	upload.Header.Set(momoLaneHeader, "bulk")
	uploadResp, err := client.Do(upload)
	if err != nil {
		t.Fatal(err)
	}
	uploadResp.Body.Close()
	if uploadResp.StatusCode != http.StatusOK {
		t.Fatalf("legacy upload returned %d", uploadResp.StatusCode)
	}

	// Verify closed/unreachable backend triggers clean socket close (transport error, NOT fake 502).
	legacy.Close()
	deadReq, _ := http.NewRequest("GET", "http://"+addr+"/v1/capabilities", nil)
	deadReq.Header.Set(momoLocalProxyAuthHeader, token)
	deadReq.Header.Set(momoTailnetPeerHeader, peerAddr)
	deadReq.Header.Set(momoLaneHeader, "interactive")
	if deadResp, err := client.Do(deadReq); err == nil {
		deadResp.Body.Close()
		t.Fatalf("expected transport error when backend is unreachable, got HTTP %d", deadResp.StatusCode)
	}
}

func TestMoMoProxySupportsH2CMultiplexing(t *testing.T) {
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"path":%q}`, r.URL.Path)
	}))
	defer backend.Close()
	_, port, _ := net.SplitHostPort(backend.Listener.Addr().String())
	var portNum int
	fmt.Sscanf(port, "%d", &portNum)

	served := newMoMoServedProxy(portNum)
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	tracked := newMoMoTrackingListener(ln)
	served.listener = tracked
	go func() { _ = served.server.Serve(tracked) }()
	defer served.Close()

	h2Client := &http.Client{
		Timeout: 5 * time.Second,
		Transport: &http2.Transport{
			AllowHTTP: true,
			DialTLSContext: func(ctx context.Context, network, addr string, _ *tls.Config) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, network, addr)
			},
		},
	}
	resp, err := h2Client.Get("http://" + ln.Addr().String() + "/v1/capabilities")
	if err != nil {
		t.Fatalf("h2c request to momoProxy failed: %v", err)
	}
	defer resp.Body.Close()
	if resp.ProtoMajor != 2 || resp.StatusCode != 200 {
		t.Fatalf("expected HTTP/2 200 from momoProxy, got %s %d", resp.Proto, resp.StatusCode)
	}
	// Closing served must immediately tear down hijacked h2c connections so stopped Mac access rejects further requests.
	served.Close()
	afterClose, err := h2Client.Get("http://" + ln.Addr().String() + "/v1/capabilities")
	if err == nil {
		afterClose.Body.Close()
		t.Fatalf("expected error after served.Close() tore down hijacked h2c conn, got HTTP %d", afterClose.StatusCode)
	}
}

func TestIndependentTrafficProgressWithHeldChatAndSticker(t *testing.T) {
	// Hold chat before its receipt, a sticker partway through download, and the event stream open.
	hold := make(chan struct{})
	arrived := make(chan string, 4)
	payload := strings.Repeat("a", 128<<10)
	mux := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Test-Connection", r.RemoteAddr)
		switch r.URL.Path {
		case "/chat", "/stickers", "/events", "/backlog":
			if r.URL.Path == "/stickers" || r.URL.Path == "/events" {
				fmt.Fprint(w, "start")
				w.(http.Flusher).Flush()
			}
			arrived <- r.URL.Path
			select {
			case <-hold:
			case <-r.Context().Done():
				return
			}
		case "/upload":
			body, err := io.ReadAll(r.Body)
			if err != nil || string(body) != payload {
				t.Errorf("incomplete upload: size=%d err=%v", len(body), err)
			}
		}
		fmt.Fprint(w, "done")
	})
	backend := httptest.NewServer(h2c.NewHandler(mux, &http2.Server{}))
	defer backend.Close()
	peer := backend.Listener.Addr().String()
	bridge, err := newMoMoClientBridge((&net.Dialer{}).DialContext, func(string) (string, error) { return peer, nil })
	if err != nil {
		t.Fatal(err)
	}
	defer bridge.close()
	addr, token, err := bridge.ensureListener(false)
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Timeout: 5 * time.Second}
	type result struct {
		path, connection string
		err              error
	}
	send := func(lane, path, method string, body io.Reader) <-chan result {
		ch := make(chan result, 1)
		go func() {
			req, _ := http.NewRequest(method, "http://"+addr+path, body)
			req.Header.Set(momoLocalProxyAuthHeader, token)
			req.Header.Set(momoTailnetPeerHeader, peer)
			req.Header.Set(momoLaneHeader, lane)
			resp, err := client.Do(req)
			var conn string
			if err == nil {
				conn = resp.Header.Get("X-Test-Connection")
				data, readErr := io.ReadAll(resp.Body)
				resp.Body.Close()
				err = readErr
				if err == nil && (resp.StatusCode != 200 || !strings.HasSuffix(string(data), "done")) {
					err = fmt.Errorf("incomplete response: %d", resp.StatusCode)
				}
			}
			ch <- result{path, conn, err}
		}()
		return ch
	}
	var release sync.Once
	unblock := func() { release.Do(func() { close(hold) }) }
	defer unblock()
	held := []<-chan result{
		send("interactive", "/chat", "POST", strings.NewReader("hello")),
		send("events", "/events", "GET", nil),
		send("stickers", "/stickers", "GET", nil),
		send("bulk", "/backlog", "POST", strings.NewReader(payload)),
	}
	for range held {
		select {
		case <-arrived:
		case <-time.After(3 * time.Second):
			t.Fatal("held requests did not reach the backend")
		}
	}
	uploads := send("bulk", "/upload", "POST", strings.NewReader(payload))
	clips := send("playback", "/clip", "GET", nil)
	chat := send("interactive", "/next-message", "POST", strings.NewReader("next"))
	byPath := map[string]string{}
	check := func(ch <-chan result) {
		t.Helper()
		select {
		case r := <-ch:
			if r.err != nil || r.connection == "" {
				t.Fatalf("%s failed: %v", r.path, r.err)
			}
			byPath[r.path] = r.connection
		case <-time.After(2 * time.Second):
			t.Fatal("unrelated request waited on a held lane")
		}
	}
	check(uploads)
	check(clips)
	check(chat)
	unblock()
	for _, ch := range held {
		check(ch)
	}
	if byPath["/next-message"] != byPath["/chat"] || byPath["/backlog"] != byPath["/upload"] {
		t.Fatal("same-lane streams did not reuse their HTTP/2 connection")
	}
	seen := map[string]string{}
	for _, path := range []string{"/chat", "/events", "/stickers", "/upload", "/clip"} {
		conn := byPath[path]
		if other, ok := seen[conn]; ok {
			t.Fatalf("%s and %s shared the same upstream TCP connection", path, other)
		}
		seen[conn] = path
	}
}

type testBlackholeConn struct {
	net.Conn
	hole    atomic.Bool
	unblock chan struct{}
	once    sync.Once
}

func (c *testBlackholeConn) Read(p []byte) (int, error) {
	if c.hole.Load() {
		<-c.unblock
		return 0, io.EOF
	}
	return c.Conn.Read(p)
}

func (c *testBlackholeConn) Write(p []byte) (int, error) {
	if c.hole.Load() {
		return len(p), nil
	}
	return c.Conn.Write(p)
}

func (c *testBlackholeConn) Close() error {
	c.once.Do(func() { close(c.unblock) })
	return c.Conn.Close()
}

func TestMoMoClientBridgeProbeLaneBypassesBlackholedPoolAndResetEvictsZombieStreams(t *testing.T) {
	mux := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-MoMo-Reset-Lane") != "" {
			t.Errorf("internal reset header leaked upstream: %v", r.Header)
		}
		if r.URL.Path == "/sse" {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, "data: ready\n\n")
			w.(http.Flusher).Flush()
			<-r.Context().Done()
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"ok":true,"proto":%q,"remote":%q}`, r.Proto, r.RemoteAddr)
	})
	backend := httptest.NewServer(h2c.NewHandler(mux, &http2.Server{}))
	defer backend.Close()
	peer := backend.Listener.Addr().String()

	var dialCount atomic.Int32
	var mu sync.Mutex
	var conns []*testBlackholeConn
	dial := func(ctx context.Context, network, addr string) (net.Conn, error) {
		raw, err := (&net.Dialer{Timeout: 2 * time.Second}).DialContext(ctx, network, addr)
		if err != nil {
			return nil, err
		}
		dialCount.Add(1)
		bc := &testBlackholeConn{Conn: raw, unblock: make(chan struct{})}
		mu.Lock()
		conns = append(conns, bc)
		mu.Unlock()
		return bc, nil
	}

	bridge, err := newMoMoClientBridge(dial, func(raw string) (string, error) { return raw, nil })
	if err != nil {
		t.Fatal(err)
	}
	defer bridge.close()
	addr, token, err := bridge.ensureListener(false)
	if err != nil {
		t.Fatal(err)
	}

	client := &http.Client{Timeout: 1500 * time.Millisecond, Transport: &http.Transport{Proxy: nil}}
	doReq := func(lane, path string, reset bool) (*http.Response, error) {
		req, _ := http.NewRequest("GET", "http://"+addr+path, nil)
		req.Header.Set(momoLocalProxyAuthHeader, token)
		req.Header.Set(momoTailnetPeerHeader, peer)
		req.Header.Set(momoLaneHeader, lane)
		if reset {
			req.Header.Set("X-MoMo-Reset-Lane", "1")
		}
		return client.Do(req)
	}

	// 1. Warm up interactive lane and keep an active SSE stream open on conn #1, plus warm up bulk lane on conn #2.
	sseClient := &http.Client{Transport: &http.Transport{Proxy: nil}}
	sseReq, _ := http.NewRequest("GET", "http://"+addr+"/sse", nil)
	sseReq.Header.Set(momoLocalProxyAuthHeader, token)
	sseReq.Header.Set(momoTailnetPeerHeader, peer)
	sseReq.Header.Set(momoLaneHeader, "interactive")
	sseResp, err := sseClient.Do(sseReq)
	if err != nil {
		t.Fatalf("sse warmup failed: %v", err)
	}
	defer sseResp.Body.Close()
	buf := make([]byte, 16)
	if _, err := sseResp.Body.Read(buf); err != nil {
		t.Fatalf("sse first read failed: %v", err)
	}

	bulkResp1, err := doReq("bulk", "/v1/capabilities", false)
	if err != nil {
		t.Fatalf("bulk warmup failed: %v", err)
	}
	bulkBody1, _ := io.ReadAll(bulkResp1.Body)
	bulkResp1.Body.Close()

	// 2. Silently blackhole interactive conn #1 (Mac restarted / NAT dropped without RST).
	mu.Lock()
	conns[0].hole.Store(true)
	mu.Unlock()

	// 3. Dedicated "probe" lane must bypass the blackholed interactive pool and succeed immediately on a fresh dial!
	probeResp, err := doReq("probe", "/v1/capabilities", false)
	if err != nil {
		t.Fatalf("probe lane must bypass blackholed interactive h2c pool: %v", err)
	}
	_, _ = io.ReadAll(probeResp.Body)
	probeResp.Body.Close()
	if probeResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on probe lane, got %d", probeResp.StatusCode)
	}

	// 4. X-MoMo-Reset-Lane: 1 on interactive must evict the blackholed non-idle h2c conn and succeed immediately
	// without disturbing the healthy bulk lane!
	resetResp, err := doReq("interactive", "/v1/capabilities", true)
	if err != nil {
		t.Fatalf("X-MoMo-Reset-Lane must evict blackholed non-idle h2c conn: %v", err)
	}
	_, _ = io.ReadAll(resetResp.Body)
	resetResp.Body.Close()
	if resetResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 after lane reset, got %d", resetResp.StatusCode)
	}

	bulkResp2, err := doReq("bulk", "/v1/capabilities", false)
	if err != nil {
		t.Fatalf("bulk lane should remain healthy after interactive reset: %v", err)
	}
	bulkBody2, _ := io.ReadAll(bulkResp2.Body)
	bulkResp2.Body.Close()
	if string(bulkBody1) != string(bulkBody2) {
		t.Fatalf("interactive lane reset unexpectedly disrupted bulk conn: %s vs %s", bulkBody1, bulkBody2)
	}

	// 5. Blackhole the new interactive conn too, then verify bridge.resetUpstream() (used by TsnetMoMoWake)
	// forcibly tears down all lanes even with active hanging streams so recovery succeeds immediately.
	sseReq2, _ := http.NewRequest("GET", "http://"+addr+"/sse", nil)
	sseReq2.Header.Set(momoLocalProxyAuthHeader, token)
	sseReq2.Header.Set(momoTailnetPeerHeader, peer)
	sseReq2.Header.Set(momoLaneHeader, "interactive")
	sseResp2, err := sseClient.Do(sseReq2)
	if err != nil {
		t.Fatalf("second sse warmup failed: %v", err)
	}
	defer sseResp2.Body.Close()
	if _, err := sseResp2.Body.Read(buf); err != nil {
		t.Fatalf("second sse read failed: %v", err)
	}
	mu.Lock()
	for _, c := range conns {
		c.hole.Store(true)
	}
	mu.Unlock()

	bridge.resetUpstream()
	afterWakeResp, err := doReq("interactive", "/v1/capabilities", false)
	if err != nil {
		t.Fatalf("request after resetUpstream() must succeed on a fresh dial: %v", err)
	}
	_, _ = io.ReadAll(afterWakeResp.Body)
	afterWakeResp.Body.Close()
	if afterWakeResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 after resetUpstream(), got %d", afterWakeResp.StatusCode)
	}
}

func TestMoMoClientBridgeAttachmentsLaneIsolationAndDERPHeadroom(t *testing.T) {
	mux := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"remote":%q,"proto":%q}`, r.RemoteAddr, r.Proto)
	})
	backend := httptest.NewServer(h2c.NewHandler(mux, &http2.Server{}))
	defer backend.Close()
	peer := backend.Listener.Addr().String()

	dialer := &net.Dialer{Timeout: 2 * time.Second}
	bridge, err := newMoMoClientBridge(dialer.DialContext, func(raw string) (string, error) { return raw, nil })
	if err != nil {
		t.Fatal(err)
	}
	defer bridge.close()

	attLane, ok := bridge.lanes["attachments"]
	if !ok || attLane == nil {
		t.Fatal("expected dedicated attachments lane in momoClientBridge")
	}
	for name, lane := range bridge.lanes {
		st := lane.currentState()
		if st.h2.ReadIdleTimeout < 25*time.Second || st.h2.PingTimeout < 15*time.Second {
			t.Fatalf("lane %q h2c keepalive too aggressive for congested DERP uploads: ReadIdleTimeout=%v PingTimeout=%v",
				name, st.h2.ReadIdleTimeout, st.h2.PingTimeout)
		}
	}

	addr, token, err := bridge.ensureListener(false)
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{Proxy: nil}}
	doLane := func(lane string, reset bool) string {
		req, _ := http.NewRequest("GET", "http://"+addr+"/ping", nil)
		req.Header.Set(momoLocalProxyAuthHeader, token)
		req.Header.Set(momoTailnetPeerHeader, peer)
		req.Header.Set(momoLaneHeader, lane)
		if reset {
			req.Header.Set(momoResetLaneHeader, "1")
		}
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("lane %s failed: %v", lane, err)
		}
		defer resp.Body.Close()
		body, _ := io.ReadAll(resp.Body)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("lane %s status %d: %s", lane, resp.StatusCode, body)
		}
		return string(body)
	}

	inter1 := doLane("interactive", false)
	att1 := doLane("attachments", false)
	bulk1 := doLane("bulk", false)
	if att1 == inter1 || att1 == bulk1 {
		t.Fatalf("attachments lane must use an isolated TCP/h2c conn: interactive=%s attachments=%s bulk=%s", inter1, att1, bulk1)
	}
	// Resetting interactive must never disturb the active attachments connection.
	_ = doLane("interactive", true)
	att2 := doLane("attachments", false)
	if att1 != att2 {
		t.Fatalf("interactive reset disrupted attachments lane conn: %s vs %s", att1, att2)
	}
}
