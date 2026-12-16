// Copyright (c) MoMo Agent contributors
// SPDX-License-Identifier: BSD-3-Clause
//go:build darwin || ios

package main

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"runtime/pprof"
	"sync"
	"sync/atomic"
	"tailscale.com/net/netmon"
	"tailscale.com/net/netns"
	"tailscale.com/util/eventbus"
	"testing"
	"time"
)

func TestMoMoAppleProxyResolution(t *testing.T) {
	for _, test := range []struct {
		name, target, mode, address, want string
		calls                             int
	}{
		{"system HTTPS", "https://controlplane.tailscale.com/key", "system", "", "http://127.0.0.1:7890", 1},
		{"system upgrade", "http://controlplane.tailscale.com/ts2021", "system", "", "http://127.0.0.1:7890", 1},
		{"manual", "https://controlplane.tailscale.com/key", "manual", "http://proxy.invalid:8080", "http://proxy.invalid:8080", 0},
		{"direct", "https://controlplane.tailscale.com/key", "direct", "", "", 0},
		{"loopback", "http://127.0.0.1:1234", "manual", "http://proxy.invalid:8080", "", 0},
		{"IPv6 loopback", "http://[::1]:1234", "system", "", "", 0},
		{"localhost", "http://localhost:1234", "system", "", "", 0},
	} {
		t.Run(test.name, func(t *testing.T) {
			calls := 0
			u, _ := url.Parse(test.target)
			got, err := resolveAppleProxy(u, appleProxyPolicy{test.mode, test.address}, func(*url.URL) (*url.URL, error) { calls++; return url.Parse("http://127.0.0.1:7890") })
			actual := ""
			if got != nil {
				actual = got.String()
			}
			if err != nil || actual != test.want || calls != test.calls {
				t.Fatalf("proxy=%q calls=%d err=%v", actual, calls, err)
			}
		})
	}
}

func TestMoMoAppleProxyChangesAndFailure(t *testing.T) {
	t.Setenv("HTTP_PROXY", "http://127.0.0.1:1")
	t.Setenv("HTTPS_PROXY", "http://127.0.0.1:1")
	t.Setenv("NO_PROXY", "*")
	u, _ := url.Parse("https://controlplane.tailscale.com/key")
	current := "http://127.0.0.1:7890"
	resolver := func(*url.URL) (*url.URL, error) {
		if current == "" {
			return nil, nil
		}
		return url.Parse(current)
	}
	for _, value := range []string{current, "http://127.0.0.1:7891", ""} {
		current = value
		got, err := resolveAppleProxy(u, appleProxyPolicy{}, resolver)
		actual := ""
		if got != nil {
			actual = got.String()
		}
		if err != nil || actual != value {
			t.Fatal("did not follow updated system proxy")
		}
	}
	want := errors.New("proxy configuration unavailable")
	got, err := resolveAppleProxy(u, appleProxyPolicy{}, func(*url.URL) (*url.URL, error) { return nil, want })
	if got != nil || !errors.Is(err, want) {
		t.Fatal("proxy errors must not silently become direct connections")
	}
}

func TestMoMoAppleProxyValidation(t *testing.T) {
	for _, value := range []string{"http://127.0.0.1:7890", "https://proxy.example:443/", "http://[::1]:1080"} {
		if _, err := parseAppleProxy("manual", value); err != nil {
			t.Fatal(err)
		}
	}
	for _, value := range []string{"", "127.0.0.1:7890", "http://proxy", "http://proxy:0", "http://proxy:65536", "ftp://proxy:80", "socks5://proxy:1080", "http://user:secret@proxy:80", "http://proxy:80/path", "http://proxy:80?x=1", "http://proxy:80#x"} {
		if _, err := parseAppleProxy("manual", value); err == nil {
			t.Fatalf("accepted invalid address %q", value)
		}
	}
	if _, err := parseAppleProxy("auto", ""); err != nil {
		t.Fatalf("expected auto mode to be accepted, got %v", err)
	}
	if _, err := parseAppleProxy("unknown", ""); err == nil {
		t.Fatal("accepted invalid mode")
	}
}

func TestMoMoAppleAutoProxyDirectFirstWithSystemFallback(t *testing.T) {
	u, _ := url.Parse("https://derp20b.tailscale.com/derp")
	sysProxy, _ := url.Parse("http://127.0.0.1:7890")

	// 1. Direct reachable -> bypasses system proxy (faster + avoids Clash reloads).
	got, err := resolveAppleProxyWithProbe(u, appleProxyPolicy{mode: "auto"}, func(*url.URL) (*url.URL, error) {
		return sysProxy, nil
	}, func(*url.URL) bool { return true })
	if err != nil || got != nil {
		t.Fatalf("expected direct (nil proxy) when direct is reachable, got proxy=%v err=%v", got, err)
	}

	// 2. Direct unreachable -> seamlessly falls back to system proxy.
	got, err = resolveAppleProxyWithProbe(u, appleProxyPolicy{mode: "auto"}, func(*url.URL) (*url.URL, error) {
		return sysProxy, nil
	}, func(*url.URL) bool { return false })
	if err != nil || got == nil || got.String() != sysProxy.String() {
		t.Fatalf("expected fallback to system proxy, got proxy=%v err=%v", got, err)
	}

	// 3. Unsupported PAC system proxy + direct reachable -> bypasses PAC cleanly!
	pacErr := errors.New("system proxy uses PAC")
	got, err = resolveAppleProxyWithProbe(u, appleProxyPolicy{mode: "auto"}, func(*url.URL) (*url.URL, error) {
		return nil, pacErr
	}, func(*url.URL) bool { return true })
	if err != nil || got != nil {
		t.Fatalf("expected direct bypass when PAC fails but direct works, got proxy=%v err=%v", got, err)
	}

	// 4. No system proxy configured -> returns direct with zero probe overhead.
	probeCalls := 0
	got, err = resolveAppleProxyWithProbe(u, appleProxyPolicy{mode: "auto"}, func(*url.URL) (*url.URL, error) {
		return nil, nil
	}, func(*url.URL) bool { probeCalls++; return true })
	if err != nil || got != nil || probeCalls != 0 {
		t.Fatalf("expected 0 probe calls without system proxy, got calls=%d proxy=%v err=%v", probeCalls, got, err)
	}

	// 5. Clash/Surge/Mihomo Fake-IP range (198.18.0.0/15, NAT64 64:ff9b::/96 wrapping Fake-IP)
	//    is never treated as a directly routable public IP (pure TUN-only users skip probeDirect
	//    via sysProxy==nil, while dual Fake-IP TUN + System Proxy users must route via CONNECT
	//    so derphttp does not bypass Fake-IP domain rules with raw IPv4 literals).
	for _, fake := range []string{"198.18.0.37", "198.19.255.254", "64:ff9b::c612:0025"} {
		ip := net.ParseIP(fake)
		if !isFakeIP(ip) || isDirectPublicIP(ip) {
			t.Fatalf("unexpected Fake-IP classification for %s", fake)
		}
	}
	for _, nonRoutable := range []string{"64:ff9b::10.0.0.1", "2001:2::1", "100.64.0.1", "100.118.16.18", "127.0.0.1", "10.0.0.1", "192.168.1.1", "::1"} {
		ip := net.ParseIP(nonRoutable)
		if isDirectPublicIP(ip) {
			t.Fatalf("expected non-routable IP %s to be rejected", nonRoutable)
		}
	}
	for _, pub := range []string{"1.1.1.1", "8.8.8.8", "64:ff9b::1.1.1.1", "198.20.0.1", "198.17.255.254", "2606:4700:4700::1111"} {
		ip := net.ParseIP(pub)
		if !isDirectPublicIP(ip) {
			t.Fatalf("expected public IP %s to be accepted", pub)
		}
	}
	clearAutoDirectCache()
	fakeURL, _ := url.Parse("https://198.18.0.37/key")
	if defaultProbeDirectHost(fakeURL) {
		t.Fatal("defaultProbeDirectHost must immediately reject literal Fake-IP 198.18.0.37")
	}

	// 6. NEW-P1-1 regression: alternating per-target system proxy signatures (e.g. macOS bypass
	//    rule or HTTPS-only proxy) must NOT thrash/wipe unrelated cached targets.
	clearAutoDirectCache()
	cacheAutoDirectResult("derp20b.tailscale.com:443", true, 60*time.Second, "http://127.0.0.1:7890")
	otherURL, _ := url.Parse("http://controlplane.tailscale.com/ts2021")
	_, _ = resolveAppleProxyWithSigProbe(otherURL, appleProxyPolicy{mode: "auto"}, func(*url.URL) (*url.URL, error) {
		return nil, nil
	}, defaultProbeDirectHostWithSig)
	autoDirectCache.Lock()
	_, stillCached := autoDirectCache.m["derp20b.tailscale.com:443"]
	autoDirectCache.Unlock()
	if !stillCached {
		t.Fatal("alternating target with different system proxy signature must not wipe unrelated cache entries")
	}
}

func TestMoMoAppleProxyRecoversWithoutClientRestart(t *testing.T) {
	// Run this binary with a dead ALL_PROXY to catch nested/cached SOCKS routes.
	if os.Getenv("ALL_PROXY") != "" || os.Getenv("all_proxy") != "" {
		t.Fatal("nested proxy was not removed")
	}
	mon, err := netmon.New(eventbus.New(), t.Logf)
	if err != nil {
		t.Fatal(err)
	}
	defer mon.Close()
	dial := netns.NewDialer(t.Logf, mon)
	dead, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	current := "http://" + dead.Addr().String()
	dead.Close()
	transport := &http.Transport{DialContext: dial.DialContext, Proxy: func(r *http.Request) (*url.URL, error) {
		return resolveAppleProxy(r.URL, appleProxyPolicy{}, func(*url.URL) (*url.URL, error) { return url.Parse(current) })
	}}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: 2 * time.Second}
	if resp, err := client.Get("http://control.invalid/key"); err == nil {
		resp.Body.Close()
		t.Fatal("dead proxy bypassed to direct")
	}
	for _, marker := range []string{"recovered", "switched"} {
		proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, marker) }))
		current = proxy.URL
		resp, err := client.Get("http://control.invalid/key")
		if err != nil {
			proxy.Close()
			t.Fatal(err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		proxy.Close()
		if string(body) != marker {
			t.Fatal("response did not use current proxy")
		}
	}
}

func TestMoMoNetnsDisabledForUserspaceTsnet(t *testing.T) {
	mon, err := netmon.New(eventbus.New(), t.Logf)
	if err != nil {
		t.Fatal(err)
	}
	defer mon.Close()
	d, ok := netns.NewDialer(t.Logf, mon).(*net.Dialer)
	if !ok {
		t.Fatalf("expected plain *net.Dialer when netns is disabled, got %T", netns.NewDialer(t.Logf, mon))
	}
	if d.Control != nil {
		t.Fatal("netns.NewDialer must not attach IP_BOUND_IF Control hook in userspace tsnet")
	}
	lc := netns.Listener(t.Logf, mon)
	if lc.Control != nil {
		t.Fatal("netns.Listener must not attach IP_BOUND_IF Control hook in userspace tsnet")
	}
}

func TestMoMoApplePACEvaluationAndCaching(t *testing.T) {
	target, _ := url.Parse("https://controlplane.tailscale.com/key")

	// 1. DIRECT PAC result.
	got, err := evalPACScript(`function FindProxyForURL(url, host) { return "DIRECT"; }`, target)
	if err != nil || got != nil {
		t.Fatalf("expected DIRECT (nil proxy), got proxy=%v err=%v", got, err)
	}

	// 2. HTTP PROXY PAC result.
	got, err = evalPACScript(`function FindProxyForURL(url, host) { return "PROXY 127.0.0.1:7892; DIRECT"; }`, target)
	if err != nil || got == nil || got.String() != "http://127.0.0.1:7892" {
		t.Fatalf("expected http://127.0.0.1:7892, got proxy=%v err=%v", got, err)
	}

	// 3. Both SOCKS and SOCKS5 PAC results resolve to an authenticated loopback HTTP-CONNECT bridge.
	socksAddr, stopSocks := startMockSOCKS5(t)
	defer stopSocks()
	for _, directive := range []string{"SOCKS " + socksAddr, "SOCKS5 " + socksAddr} {
		got, err = evalPACScript(`function FindProxyForURL(url, host) { return "`+directive+`"; }`, target)
		if err != nil || got == nil || got.Scheme != "http" || got.User == nil {
			t.Fatalf("expected authenticated loopback bridge for PAC %q, got proxy=%v err=%v", directive, got, err)
		}
	}

	// 4. PAC URL fetching + caching + clearAutoDirectCache invalidation.
	clearAutoDirectCache()
	fetches := 0
	pacServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fetches++
		_, _ = io.WriteString(w, `function FindProxyForURL(url, host) { return "PROXY 127.0.0.1:7890"; }`)
	}))
	defer pacServer.Close()

	s1, err := fetchPACScriptCached(pacServer.URL + "/proxy.pac")
	if err != nil || s1 == "" {
		t.Fatalf("first PAC fetch failed: %v", err)
	}
	s2, err := fetchPACScriptCached(pacServer.URL + "/proxy.pac")
	if err != nil || s2 != s1 || fetches != 1 {
		t.Fatalf("expected cached PAC script with 1 fetch, got fetches=%d err=%v", fetches, err)
	}
	clearAutoDirectCache()
	_, err = fetchPACScriptCached(pacServer.URL + "/proxy.pac")
	if err != nil || fetches != 2 {
		t.Fatalf("expected second fetch after clearAutoDirectCache, got fetches=%d err=%v", fetches, err)
	}

	// 5. ES6 const FindProxyForURL and non-UTF8 comment bytes must evaluate safely without TypeError/NULL.
	got, err = evalPACScript("// \xff\xfe gbk-comment\nconst FindProxyForURL = (url, host) => 'PROXY 127.0.0.1:7893';", target)
	if err != nil || got == nil || got.String() != "http://127.0.0.1:7893" {
		t.Fatalf("expected const/non-UTF8 PAC to resolve to http://127.0.0.1:7893, got proxy=%v err=%v", got, err)
	}
}

func TestMoMoAppleProxyAndDNSProbeBoundOSThreadGrowth(t *testing.T) {
	// 1. Burst of 32 concurrent systemProxy calls (simulating parallel DERP netcheck) must
	//    stay bounded by appleCFProxySem (cap 2) instead of spawning dozens of permanent OS threads.
	u, _ := url.Parse("https://derp20b.tailscale.com/derp")
	// Warm up one call so baseline CFNetwork/runtime threads are established first.
	_, _ = systemProxy(u)
	beforeThreads := pprof.Lookup("threadcreate").Count()
	var wg sync.WaitGroup
	for i := 0; i < 32; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, _ = systemProxy(u)
		}()
	}
	wg.Wait()
	afterThreads := pprof.Lookup("threadcreate").Count()
	if delta := afterThreads - beforeThreads; delta > 6 {
		t.Fatalf("32 concurrent systemProxy calls spawned %d extra OS threads (before=%d after=%d); expected <= 6", delta, beforeThreads, afterThreads)
	}

	// 2. lookupDirectProbeIPs must cap concurrent DNS lookups at cap(directProbeDNSSem) == 4
	//    and honor context cancellation while waiting for a slot.
	var active atomic.Int32
	var maxActive atomic.Int32
	var dnsWG sync.WaitGroup
	for i := 0; i < 24; i++ {
		dnsWG.Add(1)
		go func() {
			defer dnsWG.Done()
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			ips, err := lookupDirectProbeIPs(ctx, "example.com", func(_ context.Context, _, _ string) ([]net.IP, error) {
				cur := active.Add(1)
				for {
					prev := maxActive.Load()
					if cur <= prev || maxActive.CompareAndSwap(prev, cur) {
						break
					}
				}
				time.Sleep(5 * time.Millisecond)
				active.Add(-1)
				return []net.IP{net.ParseIP("1.1.1.1")}, nil
			})
			if err != nil || len(ips) != 1 {
				t.Errorf("lookupDirectProbeIPs failed: ips=%v err=%v", ips, err)
			}
		}()
	}
	dnsWG.Wait()
	if peak := maxActive.Load(); peak > 4 {
		t.Fatalf("lookupDirectProbeIPs exceeded concurrency bound: peak=%d > 4", peak)
	}

	// Verify context cancellation immediately aborts waiting when all 4 slots are occupied.
	blockCh := make(chan struct{})
	started := make(chan struct{}, 4)
	var holdWG sync.WaitGroup
	for i := 0; i < 4; i++ {
		holdWG.Add(1)
		go func() {
			defer holdWG.Done()
			_, _ = lookupDirectProbeIPs(context.Background(), "slow.invalid", func(_ context.Context, _, _ string) ([]net.IP, error) {
				started <- struct{}{}
				<-blockCh
				return nil, errors.New("blocked")
			})
		}()
	}
	for i := 0; i < 4; i++ {
		<-started
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	_, err := lookupDirectProbeIPs(ctx, "waiter.invalid", func(_ context.Context, _, _ string) ([]net.IP, error) {
		t.Error("lookup callback should not have been invoked after context deadline")
		return nil, nil
	})
	close(blockCh)
	holdWG.Wait()
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected DeadlineExceeded when DNS slots saturated, got %v", err)
	}
}
