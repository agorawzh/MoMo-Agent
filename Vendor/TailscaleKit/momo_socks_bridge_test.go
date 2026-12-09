// Copyright (c) MoMo Agent contributors
// SPDX-License-Identifier: BSD-3-Clause

package main

import (
	"bufio"
	"crypto/tls"
	"encoding/binary"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"
	"time"

	"tailscale.com/net/tshttpproxy"
)

// startMockSOCKS5 starts a minimal RFC 1928 no-auth SOCKS5 server supporting IPv4, IPv6, and domain targets.
func startMockSOCKS5(t *testing.T) (string, func()) {
	t.Helper()
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go serveMockSOCKS5Conn(c)
		}
	}()
	return ln.Addr().String(), func() { _ = ln.Close() }
}

func serveMockSOCKS5Conn(c net.Conn) {
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(5 * time.Second))
	var hdr [2]byte
	if _, err := io.ReadFull(c, hdr[:]); err != nil || hdr[0] != 5 {
		return
	}
	methods := make([]byte, hdr[1])
	if _, err := io.ReadFull(c, methods); err != nil {
		return
	}
	if _, err := c.Write([]byte{5, 0}); err != nil {
		return
	}
	var req [4]byte
	if _, err := io.ReadFull(c, req[:]); err != nil || req[0] != 5 || req[1] != 1 {
		return
	}
	var host string
	switch req[3] {
	case 1:
		var ip [4]byte
		if _, err := io.ReadFull(c, ip[:]); err != nil {
			return
		}
		host = net.IP(ip[:]).String()
	case 3:
		var l [1]byte
		if _, err := io.ReadFull(c, l[:]); err != nil {
			return
		}
		name := make([]byte, l[0])
		if _, err := io.ReadFull(c, name); err != nil {
			return
		}
		host = string(name)
	case 4:
		var ip [16]byte
		if _, err := io.ReadFull(c, ip[:]); err != nil {
			return
		}
		host = net.IP(ip[:]).String()
	default:
		return
	}
	var portBuf [2]byte
	if _, err := io.ReadFull(c, portBuf[:]); err != nil {
		return
	}
	port := binary.BigEndian.Uint16(portBuf[:])
	target, err := net.DialTimeout("tcp", net.JoinHostPort(host, strconv.Itoa(int(port))), 3*time.Second)
	if err != nil {
		_, _ = c.Write([]byte{5, 5, 0, 1, 0, 0, 0, 0, 0, 0})
		return
	}
	defer target.Close()
	if _, err := c.Write([]byte{5, 0, 0, 1, 127, 0, 0, 1, 0, 0}); err != nil {
		return
	}
	_ = c.SetDeadline(time.Time{})
	done := make(chan struct{}, 2)
	go func() { _, _ = io.Copy(target, c); done <- struct{}{} }()
	go func() { _, _ = io.Copy(c, target); done <- struct{}{} }()
	<-done
}

func TestSocksBridgeAuthAndTunneling(t *testing.T) {
	socksAddr, stopSocks := startMockSOCKS5(t)
	defer stopSocks()

	tlsBackend := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, "socks-tls-ok")
	}))
	defer tlsBackend.Close()

	plainBackend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, "socks-http-ok")
	}))
	defer plainBackend.Close()

	bridgeURL, err := socksBridgeURL(socksAddr)
	if err != nil {
		t.Fatalf("socksBridgeURL failed: %v", err)
	}
	if bridgeURL.Scheme != "http" || bridgeURL.User == nil {
		t.Fatalf("expected authenticated http bridge URL, got %v", bridgeURL)
	}

	// 1. Unauthenticated CONNECT and plain HTTP must be rejected with 407.
	unauthURL := &url.URL{Scheme: "http", Host: bridgeURL.Host}
	rawConn, err := net.DialTimeout("tcp", bridgeURL.Host, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.WriteString(rawConn, "CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
	resp, err := http.ReadResponse(bufio.NewReader(rawConn), &http.Request{Method: http.MethodConnect})
	_ = rawConn.Close()
	if err != nil || resp.StatusCode != http.StatusProxyAuthRequired {
		t.Fatalf("expected 407 for unauthenticated CONNECT, got resp=%v err=%v", resp, err)
	}

	unauthClient := &http.Client{
		Transport: &http.Transport{Proxy: http.ProxyURL(unauthURL)},
		Timeout:   2 * time.Second,
	}
	unauthResp, err := unauthClient.Get(plainBackend.URL)
	if err != nil {
		t.Fatalf("unexpected transport error on unauthenticated GET: %v", err)
	}
	_ = unauthResp.Body.Close()
	if unauthResp.StatusCode != http.StatusProxyAuthRequired {
		t.Fatalf("expected 407 for unauthenticated HTTP proxy GET, got %d", unauthResp.StatusCode)
	}

	// 2. Verify tshttpproxy.GetAuthHeader produces a valid Basic auth header (used by derphttp).
	authHdr, err := tshttpproxy.GetAuthHeader(bridgeURL)
	if err != nil || !strings.HasPrefix(authHdr, "Basic ") {
		t.Fatalf("tshttpproxy.GetAuthHeader failed: hdr=%q err=%v", authHdr, err)
	}

	// 3. Authenticated HTTPS over CONNECT through bridge -> mock SOCKS5 -> TLS backend.
	tlsClient := &http.Client{
		Transport: &http.Transport{
			Proxy:           http.ProxyURL(bridgeURL),
			TLSClientConfig: &tls.Config{InsecureSkipVerify: true},
		},
		Timeout: 5 * time.Second,
	}
	tlsResp, err := tlsClient.Get(tlsBackend.URL)
	if err != nil {
		t.Fatalf("HTTPS via SOCKS5 bridge failed: %v", err)
	}
	body, _ := io.ReadAll(tlsResp.Body)
	_ = tlsResp.Body.Close()
	if string(body) != "socks-tls-ok" {
		t.Fatalf("unexpected HTTPS body: %q", string(body))
	}

	// 4. Authenticated plain HTTP through bridge -> mock SOCKS5 -> HTTP backend.
	plainResp, err := tlsClient.Get(plainBackend.URL)
	if err != nil {
		t.Fatalf("HTTP via SOCKS5 bridge failed: %v", err)
	}
	body, _ = io.ReadAll(plainResp.Body)
	_ = plainResp.Body.Close()
	if string(body) != "socks-http-ok" {
		t.Fatalf("unexpected HTTP body: %q", string(body))
	}

	// 5. Simulate iOS reclaiming the loopback listener while suspended -> next lookup must rebind transparently.
	socksBridgePool.mu.Lock()
	oldBridge := socksBridgePool.bridges[socksAddr]
	socksBridgePool.mu.Unlock()
	if oldBridge == nil {
		t.Fatal("expected bridge in pool")
	}
	_ = oldBridge.listener.Close()
	// Give Serve goroutine a moment or rely on listenerAlive() eviction.
	reboundURL, err := socksBridgeURL(socksAddr)
	if err != nil {
		t.Fatalf("rebound socksBridgeURL failed: %v", err)
	}
	if reboundURL.Host == bridgeURL.Host {
		t.Fatalf("expected new listener port after reclaimed socket, still got %s", reboundURL.Host)
	}
	reboundClient := &http.Client{
		Transport: &http.Transport{Proxy: http.ProxyURL(reboundURL)},
		Timeout:   5 * time.Second,
	}
	reboundResp, err := reboundClient.Get(plainBackend.URL)
	if err != nil {
		t.Fatalf("request over rebound SOCKS5 bridge failed: %v", err)
	}
	body, _ = io.ReadAll(reboundResp.Body)
	_ = reboundResp.Body.Close()
	if string(body) != "socks-http-ok" {
		t.Fatalf("unexpected rebound body: %q", string(body))
	}
}
