// Copyright (c) MoMo Agent contributors
// SPDX-License-Identifier: BSD-3-Clause

package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/net/proxy"
)

const (
	socksBridgeUser        = "momo"
	maxCachedSocksBridges  = 8
	socksBridgeDialTimeout = 10 * time.Second
)

type socksHTTPBridge struct {
	upstream   string
	listener   net.Listener
	server     *http.Server
	proxyURL   *url.URL
	expectAuth string
	createdAt  time.Time
	exited     atomic.Bool
}

func (b *socksHTTPBridge) close() {
	b.exited.Store(true)
	_ = b.server.Close()
	_ = b.listener.Close()
}

// listenerAlive probes the local 127.0.0.1 listener to detect sockets silently reclaimed
// by iOS while the app was suspended.
func (b *socksHTTPBridge) listenerAlive() bool {
	if b.exited.Load() {
		return false
	}
	conn, err := net.DialTimeout("tcp4", b.listener.Addr().String(), 80*time.Millisecond)
	if err != nil {
		return false
	}
	_ = conn.Close()
	return true
}

var socksBridgePool = struct {
	mu      sync.Mutex
	bridges map[string]*socksHTTPBridge
}{
	bridges: make(map[string]*socksHTTPBridge),
}

// pruneDeadSocksBridges evicts any loopback bridge whose listener exited or was reclaimed
// by iOS during background suspension.
func pruneDeadSocksBridges() {
	socksBridgePool.mu.Lock()
	var dead []*socksHTTPBridge
	for k, b := range socksBridgePool.bridges {
		if !b.listenerAlive() {
			delete(socksBridgePool.bridges, k)
			dead = append(dead, b)
		}
	}
	socksBridgePool.mu.Unlock()
	for _, b := range dead {
		go b.close()
	}
}

// socksBridgeURL returns a loopback HTTP CONNECT proxy URL authenticated with a
// random per-bridge credential that forwards requests through the given SOCKS5
// upstream ("host:port"). This allows both Go's http.Transport and Tailscale's
// derphttp (which only speaks HTTP CONNECT + Proxy-Authorization) to traverse
// SOCKS5-only system and PAC proxies transparently.
func socksBridgeURL(socksAddr string) (*url.URL, error) {
	host, port, err := net.SplitHostPort(strings.TrimSpace(socksAddr))
	if err != nil || host == "" || port == "" {
		return nil, fmt.Errorf("invalid SOCKS5 proxy address %q", socksAddr)
	}
	normalized := net.JoinHostPort(host, port)

	socksBridgePool.mu.Lock()
	existing := socksBridgePool.bridges[normalized]
	socksBridgePool.mu.Unlock()

	if existing != nil {
		if existing.listenerAlive() {
			cloned := *existing.proxyURL
			return &cloned, nil
		}
		socksBridgePool.mu.Lock()
		if socksBridgePool.bridges[normalized] == existing {
			delete(socksBridgePool.bridges, normalized)
		}
		socksBridgePool.mu.Unlock()
		go existing.close()
	}

	socksBridgePool.mu.Lock()
	defer socksBridgePool.mu.Unlock()

	if existing, ok := socksBridgePool.bridges[normalized]; ok && !existing.exited.Load() {
		cloned := *existing.proxyURL
		return &cloned, nil
	}

	bridge, err := startSocksHTTPBridge(normalized)
	if err != nil {
		return nil, err
	}

	if len(socksBridgePool.bridges) >= maxCachedSocksBridges {
		var oldestKey string
		var oldest *socksHTTPBridge
		for k, v := range socksBridgePool.bridges {
			if oldest == nil || v.createdAt.Before(oldest.createdAt) {
				oldestKey = k
				oldest = v
			}
		}
		if oldest != nil {
			delete(socksBridgePool.bridges, oldestKey)
			go oldest.close()
		}
	}

	socksBridgePool.bridges[normalized] = bridge
	cloned := *bridge.proxyURL
	return &cloned, nil
}

func startSocksHTTPBridge(socksAddr string) (*socksHTTPBridge, error) {
	var rawSecret [32]byte
	if _, err := rand.Read(rawSecret[:]); err != nil {
		return nil, err
	}
	secret := hex.EncodeToString(rawSecret[:])
	expectAuth := "Basic " + base64.StdEncoding.EncodeToString([]byte(socksBridgeUser+":"+secret))

	baseDialer := &net.Dialer{Timeout: socksBridgeDialTimeout, KeepAlive: 30 * time.Second}
	socksDialer, err := proxy.SOCKS5("tcp", socksAddr, nil, baseDialer)
	if err != nil {
		return nil, err
	}

	dialThroughSocks := func(ctx context.Context, network, addr string) (net.Conn, error) {
		if cd, ok := socksDialer.(proxy.ContextDialer); ok {
			return cd.DialContext(ctx, network, addr)
		}
		type result struct {
			conn net.Conn
			err  error
		}
		ch := make(chan result, 1)
		go func() {
			c, dialErr := socksDialer.Dial(network, addr)
			ch <- result{c, dialErr}
		}()
		select {
		case <-ctx.Done():
			go func() {
				if r := <-ch; r.conn != nil {
					_ = r.conn.Close()
				}
			}()
			return nil, ctx.Err()
		case r := <-ch:
			return r.conn, r.err
		}
	}

	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}

	httpTransport := &http.Transport{
		DialContext:           dialThroughSocks,
		Proxy:                 nil,
		MaxIdleConns:          16,
		IdleConnTimeout:       60 * time.Second,
		ResponseHeaderTimeout: 30 * time.Second,
	}

	b := &socksHTTPBridge{
		upstream:   socksAddr,
		listener:   ln,
		expectAuth: expectAuth,
		createdAt:  time.Now(),
		proxyURL: &url.URL{
			Scheme: "http",
			User:   url.UserPassword(socksBridgeUser, secret),
			Host:   ln.Addr().String(),
		},
	}

	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth := r.Header.Get("Proxy-Authorization")
		if subtle.ConstantTimeCompare([]byte(gotAuth), []byte(b.expectAuth)) != 1 {
			w.Header().Set("Proxy-Authenticate", `Basic realm="momo-socks-bridge"`)
			http.Error(w, "Proxy Authentication Required", http.StatusProxyAuthRequired)
			return
		}
		if r.Method == http.MethodConnect {
			handleSocksConnect(w, r, dialThroughSocks)
			return
		}
		handleSocksHTTP(w, r, httpTransport)
	})

	b.server = &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 15 * time.Second,
	}

	go func() {
		defer func() {
			b.exited.Store(true)
			httpTransport.CloseIdleConnections()
			socksBridgePool.mu.Lock()
			if socksBridgePool.bridges[socksAddr] == b {
				delete(socksBridgePool.bridges, socksAddr)
			}
			socksBridgePool.mu.Unlock()
		}()
		_ = b.server.Serve(ln)
	}()

	return b, nil
}

func handleSocksConnect(w http.ResponseWriter, r *http.Request, dialSocks func(context.Context, string, string) (net.Conn, error)) {
	target := r.Host
	host, port, err := net.SplitHostPort(target)
	if err != nil || host == "" || port == "" {
		http.Error(w, "Bad CONNECT target", http.StatusBadRequest)
		return
	}
	dialCtx, cancel := context.WithTimeout(r.Context(), socksBridgeDialTimeout)
	upstreamConn, err := dialSocks(dialCtx, "tcp", target)
	cancel()
	if err != nil {
		http.Error(w, "SOCKS5 upstream dial failed", http.StatusBadGateway)
		return
	}

	hijacker, ok := w.(http.Hijacker)
	if !ok {
		_ = upstreamConn.Close()
		http.Error(w, "Hijacking unsupported", http.StatusInternalServerError)
		return
	}
	clientConn, clientBuf, err := hijacker.Hijack()
	if err != nil {
		_ = upstreamConn.Close()
		return
	}

	if _, err := io.WriteString(clientConn, "HTTP/1.1 200 Connection Established\r\n\r\n"); err != nil {
		_ = clientConn.Close()
		_ = upstreamConn.Close()
		return
	}

	var clientReader io.Reader = clientConn
	if clientBuf != nil && clientBuf.Reader.Buffered() > 0 {
		clientReader = io.MultiReader(
			io.LimitReader(clientBuf.Reader, int64(clientBuf.Reader.Buffered())),
			clientConn,
		)
	}

	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		_, _ = io.Copy(upstreamConn, clientReader)
		closeWriteOrAll(upstreamConn)
	}()
	go func() {
		defer wg.Done()
		_, _ = io.Copy(clientConn, upstreamConn)
		closeWriteOrAll(clientConn)
	}()
	wg.Wait()
	_ = clientConn.Close()
	_ = upstreamConn.Close()
}

func closeWriteOrAll(conn net.Conn) {
	if cw, ok := conn.(interface{ CloseWrite() error }); ok {
		_ = cw.CloseWrite()
		return
	}
	_ = conn.Close()
}

func handleSocksHTTP(w http.ResponseWriter, r *http.Request, tr *http.Transport) {
	outReq := r.Clone(r.Context())
	outReq.RequestURI = ""
	if outReq.URL.Scheme == "" {
		outReq.URL.Scheme = "http"
	}
	if outReq.URL.Host == "" {
		outReq.URL.Host = r.Host
	}
	outReq.Header.Del("Proxy-Authorization")
	outReq.Header.Del("Proxy-Connection")

	resp, err := tr.RoundTrip(outReq)
	if err != nil {
		status := http.StatusBadGateway
		if errors.Is(err, context.Canceled) {
			status = http.StatusRequestTimeout
		}
		http.Error(w, "SOCKS5 HTTP forward failed", status)
		return
	}
	defer resp.Body.Close()

	// Support HTTP 101 Switching Protocols (e.g. Tailscale /ts2021 Noise upgrade) if routed over plain HTTP.
	if resp.StatusCode == http.StatusSwitchingProtocols {
		if rw, ok := resp.Body.(io.ReadWriteCloser); ok {
			if hijacker, ok := w.(http.Hijacker); ok {
				clientConn, clientBuf, err := hijacker.Hijack()
				if err != nil {
					return
				}
				var sb strings.Builder
				sb.WriteString("HTTP/1.1 101 Switching Protocols\r\n")
				for k, vals := range resp.Header {
					for _, v := range vals {
						sb.WriteString(k + ": " + v + "\r\n")
					}
				}
				sb.WriteString("\r\n")
				if _, err := io.WriteString(clientConn, sb.String()); err != nil {
					_ = clientConn.Close()
					return
				}
				var clientReader io.Reader = clientConn
				if clientBuf != nil && clientBuf.Reader.Buffered() > 0 {
					clientReader = bufio.NewReader(io.MultiReader(
						io.LimitReader(clientBuf.Reader, int64(clientBuf.Reader.Buffered())),
						clientConn,
					))
				}
				var wg sync.WaitGroup
				wg.Add(2)
				go func() {
					defer wg.Done()
					_, _ = io.Copy(rw, clientReader)
					_ = rw.Close()
				}()
				go func() {
					defer wg.Done()
					_, _ = io.Copy(clientConn, rw)
					// Unblock goroutine 1 promptly if client never sends FIN after upstream closes.
					_ = clientConn.Close()
				}()
				wg.Wait()
				_ = clientConn.Close()
				return
			}
		}
	}

	for k, vals := range resp.Header {
		for _, v := range vals {
			w.Header().Add(k, v)
		}
	}
	w.WriteHeader(resp.StatusCode)
	_, _ = io.Copy(w, resp.Body)
}
