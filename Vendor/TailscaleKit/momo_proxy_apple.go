// Copyright (c) MoMo Agent contributors
// SPDX-License-Identifier: BSD-3-Clause

//go:build darwin || ios

package main

/*
#cgo LDFLAGS: -framework CFNetwork -framework CoreFoundation
#include <CFNetwork/CFNetwork.h>
#include <CoreFoundation/CoreFoundation.h>
#include <stdlib.h>
#include <string.h>

static int momo_copy_cfstring(CFStringRef str, char **out) {
    if (!str || !out) return 0;
    CFIndex size = CFStringGetMaximumSizeForEncoding(CFStringGetLength(str), kCFStringEncodingUTF8) + 1;
    if (size <= 1) return 0;
    char *buf = (char *)malloc((size_t)size);
    if (!buf) return 0;
    if (!CFStringGetCString(str, buf, size, kCFStringEncodingUTF8)) {
        free(buf);
        return 0;
    }
    *out = buf;
    return 1;
}

// Selects the best proxy from a CFNetwork proxy array.
// Return codes:
//   0 = direct (kCFProxyTypeNone)
//   1 = HTTP/HTTPS CONNECT proxy (*host, *port populated)
//   2 = SOCKS proxy (*host, *port populated)
//   3 = PAC URL (allow_pac != 0, *extra populated with PAC URL string)
//   4 = PAC inline JavaScript (allow_pac != 0, *extra populated with JS string)
//  -1 = failure / malformed entry
static int momo_pick_proxy_from_array(CFArrayRef proxies, int allow_pac, char **host, int *port, char **extra) {
    if (!proxies) return -1;
    CFIndex count = CFArrayGetCount(proxies);
    if (count == 0) return 0;
    CFDictionaryRef chosen = NULL;
    int chosenKind = 0;
    for (CFIndex i = 0; i < count; i++) {
        CFDictionaryRef proxy = (CFDictionaryRef)CFArrayGetValueAtIndex(proxies, i);
        if (!proxy) continue;
        CFStringRef type = (CFStringRef)CFDictionaryGetValue(proxy, kCFProxyTypeKey);
        int kind = 0;
        if (!type || CFEqual(type, kCFProxyTypeNone)) {
            kind = 0;
        } else if (CFEqual(type, kCFProxyTypeHTTP) || CFEqual(type, kCFProxyTypeHTTPS)) {
            kind = 1;
        } else if (CFEqual(type, kCFProxyTypeSOCKS)) {
            kind = 2;
        } else if (allow_pac && CFEqual(type, kCFProxyTypeAutoConfigurationURL)) {
            kind = 3;
        } else if (allow_pac && CFEqual(type, kCFProxyTypeAutoConfigurationJavaScript)) {
            kind = 4;
        } else {
            continue;
        }
        if (i == 0 && kind == 0) {
            return 0;
        }
        if (kind == 1) {
            chosen = proxy;
            chosenKind = 1;
            break;
        }
        if (chosen == NULL || ((chosenKind == 3 || chosenKind == 4) && kind == 2)) {
            chosen = proxy;
            chosenKind = kind;
        }
    }
    if (!chosen || chosenKind == 0) return 0;
    if (chosenKind == 1 || chosenKind == 2) {
        CFStringRef name = (CFStringRef)CFDictionaryGetValue(chosen, kCFProxyHostNameKey);
        CFNumberRef number = (CFNumberRef)CFDictionaryGetValue(chosen, kCFProxyPortNumberKey);
        if (!name || !number || !CFNumberGetValue(number, kCFNumberIntType, port)) return -1;
        if (!momo_copy_cfstring(name, host)) return -1;
        return chosenKind;
    }
    if (chosenKind == 3 && extra) {
        CFTypeRef val = CFDictionaryGetValue(chosen, kCFProxyAutoConfigurationURLKey);
        if (!val) return -1;
        CFStringRef urlStr = NULL;
        if (CFGetTypeID(val) == CFURLGetTypeID()) {
            urlStr = CFURLGetString((CFURLRef)val);
        } else if (CFGetTypeID(val) == CFStringGetTypeID()) {
            urlStr = (CFStringRef)val;
        }
        if (!urlStr || !momo_copy_cfstring(urlStr, extra)) return -1;
        return 3;
    }
    if (chosenKind == 4 && extra) {
        CFStringRef jsStr = (CFStringRef)CFDictionaryGetValue(chosen, kCFProxyAutoConfigurationJavaScriptKey);
        if (!jsStr || !momo_copy_cfstring(jsStr, extra)) return -1;
        return 4;
    }
    return -1;
}

static int momo_system_proxy(const char *target, char **host, int *port, char **extra) {
    CFURLRef url = CFURLCreateWithBytes(NULL, (const UInt8 *)target, (CFIndex)strlen(target), kCFStringEncodingUTF8, NULL);
    if (!url) return -1;
    CFDictionaryRef settings = CFNetworkCopySystemProxySettings();
    if (!settings) {
        CFRelease(url);
        return 0;
    }
    CFArrayRef proxies = CFNetworkCopyProxiesForURL(url, settings);
    CFRelease(settings);
    CFRelease(url);
    if (!proxies) return -1;
    int result = momo_pick_proxy_from_array(proxies, 1, host, port, extra);
    CFRelease(proxies);
    return result;
}

static int momo_eval_pac_script(const char *script, const char *target, char **host, int *port) {
    if (!script || !target) return -1;
    CFStringRef cfScript = CFStringCreateWithCString(NULL, script, kCFStringEncodingUTF8);
    if (!cfScript) {
        cfScript = CFStringCreateWithCString(NULL, script, kCFStringEncodingISOLatin1);
    }
    if (!cfScript) return -1;
    CFURLRef cfURL = CFURLCreateWithBytes(NULL, (const UInt8 *)target, (CFIndex)strlen(target), kCFStringEncodingUTF8, NULL);
    if (!cfURL) {
        CFRelease(cfScript);
        return -1;
    }
    CFErrorRef cfErr = NULL;
    CFArrayRef proxies = CFNetworkCopyProxiesForAutoConfigurationScript(cfScript, cfURL, &cfErr);
    CFRelease(cfScript);
    CFRelease(cfURL);
    if (cfErr) CFRelease(cfErr);
    if (!proxies) return -1;
    int result = momo_pick_proxy_from_array(proxies, 0, host, port, NULL);
    CFRelease(proxies);
    return result;
}
*/
import "C"

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"encoding/hex"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/net/http/httpproxy"
	"tailscale.com/net/netns"
	"tailscale.com/net/tshttpproxy"
)

func init() {
	// MoMo embeds tsnet purely in userspace (netstack) and creates zero system utun interfaces.
	// Disable tailscale netns IP_BOUND_IF pinning so outbound controlplane/DERP/UDP sockets obey
	// the macOS/iOS kernel routing table — seamlessly traversing Clash/Surge/Mihomo/Shadowrocket
	// TUN + Fake-IP interfaces while LAN subnets continue routing directly over en0/en1.
	netns.SetEnabled(false)
	// Do not inherit a launcher's stale shell proxy into the native app node.
	_ = os.Unsetenv("ALL_PROXY")
	_ = os.Unsetenv("all_proxy")
	// Register before the first tsnet server starts. This changes only the
	// control/DERP HTTP transport, not the tailnet-only application transport.
	if err := tshttpproxy.SetProxyFunc(func(target *url.URL) (*url.URL, error) {
		appleProxy.RLock()
		policy := appleProxy.policy
		appleProxy.RUnlock()
		return resolveAppleProxy(target, policy, systemProxy)
	}); err != nil {
		panic(err)
	}
}

type appleProxyPolicy struct{ mode, address string }

var appleProxy = struct {
	sync.RWMutex
	policy appleProxyPolicy
}{}

type autoDirectEntry struct {
	reachable bool
	expires   time.Time
	sysSig    string
}

type autoDirectInFlight struct {
	done      chan struct{}
	reachable bool
}

var autoDirectCache = struct {
	sync.Mutex
	gen      uint64
	m        map[string]autoDirectEntry
	inflight map[string]*autoDirectInFlight
}{
	m:        make(map[string]autoDirectEntry),
	inflight: make(map[string]*autoDirectInFlight),
}

type pacScriptEntry struct {
	script  string
	err     error
	expires time.Time
}

type pacScriptInFlight struct {
	done   chan struct{}
	script string
	err    error
}

var pacScriptCache = struct {
	sync.Mutex
	gen      uint64
	m        map[string]pacScriptEntry
	inflight map[string]*pacScriptInFlight
}{
	m:        make(map[string]pacScriptEntry),
	inflight: make(map[string]*pacScriptInFlight),
}

type pacEvalResult struct {
	kind int
	host string
	port int
	err  error
}

type pacEvalEntry struct {
	result  pacEvalResult
	expires time.Time
}

type pacEvalInFlight struct {
	done   chan struct{}
	result pacEvalResult
}

var pacEvalCache = struct {
	sync.Mutex
	gen      uint64
	m        map[string]pacEvalEntry
	inflight map[string]*pacEvalInFlight
}{
	m:        make(map[string]pacEvalEntry),
	inflight: make(map[string]*pacEvalInFlight),
}

const maxPACScriptBytes = 1 << 20 // 1 MiB

// Bound concurrent Apple CFNetwork cgo calls (system proxy + PAC JS evaluation) and
// cgo getaddrinfo DNS lookups during parallel DERP netcheck probes so Go does not
// spawn dozens of permanent OS threads (M's) on iOS.
var (
	appleCFProxySem   = make(chan struct{}, 2)
	directProbeDNSSem = make(chan struct{}, 4)
)

var pacHTTPClient = &http.Client{
	Timeout: 1500 * time.Millisecond,
	Transport: &http.Transport{
		Proxy:               nil, // Never recurse back into tshttpproxy while fetching PAC.
		MaxIdleConns:        4,
		IdleConnTimeout:     30 * time.Second,
		TLSHandshakeTimeout: 1200 * time.Millisecond,
	},
}

func clearAutoDirectCache() {
	autoDirectCache.Lock()
	autoDirectCache.gen++
	autoDirectCache.m = make(map[string]autoDirectEntry)
	autoDirectCache.Unlock()

	pacScriptCache.Lock()
	pacScriptCache.gen++
	pacScriptCache.m = make(map[string]pacScriptEntry)
	pacScriptCache.Unlock()

	pacEvalCache.Lock()
	pacEvalCache.gen++
	pacEvalCache.m = make(map[string]pacEvalEntry)
	pacEvalCache.Unlock()

	pruneDeadSocksBridges()
}

// isFakeIP returns true for RFC 2544 Fake-IP TUN pools (198.18.0.0/15) and
// RFC 6052 NAT64-wrapped Fake-IPs (64:ff9b::198.18.0.0/15) used by Clash/Mihomo/
// Surge/Shadowrocket TUN adapters.
func isFakeIP(ip net.IP) bool {
	if ip == nil {
		return false
	}
	if ip4 := ip.To4(); ip4 != nil {
		return ip4[0] == 198 && (ip4[1] == 18 || ip4[1] == 19)
	}
	if ip16 := ip.To16(); ip16 != nil {
		if ip16[0] == 0x00 && ip16[1] == 0x64 && ip16[2] == 0xff && ip16[3] == 0x9b &&
			ip16[4] == 0 && ip16[5] == 0 && ip16[6] == 0 && ip16[7] == 0 &&
			ip16[8] == 0 && ip16[9] == 0 && ip16[10] == 0 && ip16[11] == 0 {
			embedded := net.IPv4(ip16[12], ip16[13], ip16[14], ip16[15])
			return isFakeIP(embedded)
		}
	}
	return false
}

// isDirectPublicIP returns true only for genuine globally routable unicast IPs.
// Rejects Fake-IP TUN ranges (198.18.0.0/15, NAT64-wrapped Fake-IPs, RFC 5180 2001:2::/48),
// CGNAT/Tailscale ranges (100.64.0.0/10), RFC1918 private networks, loopback, and link-local.
// Note: pure TUN-only users (no system HTTP proxy) bypass direct probing altogether via
// resolveAppleProxyWithSigProbe (returning nil, nil immediately so tsnet dials through TUN),
// while dual Fake-IP TUN + System HTTP Proxy users must NOT bypass the HTTP proxy in `auto`
// mode because tailscale's `derphttp.dialNode` dials hardcoded literal DERP IPs (missing
// Fake-IP domain rules) whenever proxy is nil.
func isDirectPublicIP(ip net.IP) bool {
	if ip == nil || ip.IsUnspecified() || ip.IsLoopback() || ip.IsPrivate() ||
		ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() || ip.IsMulticast() {
		return false
	}
	if isFakeIP(ip) {
		return false
	}
	if ip4 := ip.To4(); ip4 != nil {
		// 100.64.0.0/10 (RFC 6598 CGNAT / Tailscale)
		if ip4[0] == 100 && ip4[1] >= 64 && ip4[1] <= 127 {
			return false
		}
		return true
	}
	if ip16 := ip.To16(); ip16 != nil {
		// RFC 6052 Well-Known NAT64 prefix 64:ff9b::/96 -> validate embedded IPv4!
		if ip16[0] == 0x00 && ip16[1] == 0x64 && ip16[2] == 0xff && ip16[3] == 0x9b &&
			ip16[4] == 0 && ip16[5] == 0 && ip16[6] == 0 && ip16[7] == 0 &&
			ip16[8] == 0 && ip16[9] == 0 && ip16[10] == 0 && ip16[11] == 0 {
			embedded := net.IPv4(ip16[12], ip16[13], ip16[14], ip16[15])
			return isDirectPublicIP(embedded)
		}
		// RFC 5180 IPv6 benchmark range 2001:2::/48
		if ip16[0] == 0x20 && ip16[1] == 0x01 && ip16[2] == 0x00 && ip16[3] == 0x02 &&
			ip16[4] == 0 && ip16[5] == 0 {
			return false
		}
	}
	return true
}

func defaultProbeDirectHost(target *url.URL) bool {
	return defaultProbeDirectHostWithSig(target, "")
}

func defaultProbeDirectHostWithSig(target *url.URL, sysSig string) bool {
	if target == nil {
		return false
	}
	host := target.Hostname()
	if host == "" {
		return false
	}
	port := target.Port()
	useTLS := target.Scheme == "https" || target.Scheme == "wss" || port == "443"
	if port == "" {
		// Port-80 targets (e.g. http://controlplane.tailscale.com/ts2021) are probed
		// on port 443 with real TLS SNI so DPI that accepts TCP SYN on port 80 and resets
		// on HTTP Host/Upgrade cannot spoof direct reachability.
		port = "443"
		useTLS = true
	} else if port == "80" && (target.Scheme == "http" || target.Scheme == "ws") {
		port = "443"
		useTLS = true
	}
	addr := net.JoinHostPort(host, port)

	// Fast cache hit + generation-fenced singleflight deduplication so a cache clear during
	// a VPN/proxy switch can never be poisoned by a stale pre-switch probe.
	now := time.Now()
	autoDirectCache.Lock()
	startGen := autoDirectCache.gen
	if entry, ok := autoDirectCache.m[addr]; ok && entry.sysSig == sysSig && now.Before(entry.expires) {
		autoDirectCache.Unlock()
		return entry.reachable
	}
	if call, ok := autoDirectCache.inflight[addr]; ok {
		autoDirectCache.Unlock()
		<-call.done
		return call.reachable
	}
	call := &autoDirectInFlight{done: make(chan struct{})}
	autoDirectCache.inflight[addr] = call
	autoDirectCache.Unlock()

	reachable, ttl := runDirectHostProbe(host, port, useTLS)

	autoDirectCache.Lock()
	if autoDirectCache.gen == startGen {
		autoDirectCache.m[addr] = autoDirectEntry{reachable: reachable, expires: time.Now().Add(ttl), sysSig: sysSig}
	}
	call.reachable = reachable
	delete(autoDirectCache.inflight, addr)
	close(call.done)
	autoDirectCache.Unlock()
	return reachable
}

func lookupDirectProbeIPs(ctx context.Context, host string, lookup func(context.Context, string, string) ([]net.IP, error)) ([]net.IP, error) {
	select {
	case directProbeDNSSem <- struct{}{}:
		defer func() { <-directProbeDNSSem }()
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	return lookup(ctx, "ip", host)
}

func runDirectHostProbe(host, port string, useTLS bool) (bool, time.Duration) {
	// Single shared tight deadline (900ms) covering BOTH DNS and TLS handshake so
	// blocked endpoints never starve netcheck's post-STUN budget.
	probeCtx, probeCancel := context.WithTimeout(context.Background(), 900*time.Millisecond)
	defer probeCancel()

	var candidates []net.IP
	if parsed := net.ParseIP(host); parsed != nil {
		if !isDirectPublicIP(parsed) {
			return false, 30 * time.Second
		}
		candidates = []net.IP{parsed}
	} else {
		ips, err := lookupDirectProbeIPs(probeCtx, host, net.DefaultResolver.LookupIP)
		if err != nil || len(ips) == 0 {
			return false, 15 * time.Second
		}
		// Require genuine public IPs before bypassing a configured system proxy so Fake-IP TUN
		// + System Proxy users continue sending domain-addressed CONNECT requests to Clash/Surge
		// (avoiding derphttp's raw IPv4 fallback missing domain rules).
		var v4s, v6s []net.IP
		for _, ip := range ips {
			if !isDirectPublicIP(ip) {
				return false, 30 * time.Second
			}
			if ip.To4() != nil {
				v4s = append(v4s, ip)
			} else {
				v6s = append(v6s, ip)
			}
		}
		candidates = append(v4s, v6s...)
		if len(candidates) > 2 {
			candidates = candidates[:2]
		}
	}

	// Use an unbound OS-routed dialer matching tsnet's own netns-disabled sockets.
	dialer := &net.Dialer{Timeout: 900 * time.Millisecond}
	dialOne := func(ctx context.Context, ip net.IP) bool {
		dialAddr := net.JoinHostPort(ip.String(), port)
		if useTLS {
			tlsDialer := &tls.Dialer{
				NetDialer: dialer,
				Config: &tls.Config{
					ServerName: host,
					MinVersion: tls.VersionTLS12,
				},
			}
			conn, err := tlsDialer.DialContext(ctx, "tcp", dialAddr)
			if err == nil {
				_ = conn.Close()
				return true
			}
			return false
		}
		conn, err := dialer.DialContext(ctx, "tcp", dialAddr)
		if err == nil {
			_ = conn.Close()
			return true
		}
		return false
	}

	if len(candidates) == 1 {
		if dialOne(probeCtx, candidates[0]) {
			return true, 60 * time.Second
		}
		return false, 15 * time.Second
	}

	// Race up to 2 candidates in parallel so a blackholed IPv4 never starves IPv6 / secondary IP.
	dialCtx, dialCancel := context.WithCancel(probeCtx)
	defer dialCancel()
	results := make(chan bool, len(candidates))
	for _, ip := range candidates {
		targetIP := ip
		go func() {
			results <- dialOne(dialCtx, targetIP)
		}()
	}
	for range candidates {
		if <-results {
			dialCancel()
			return true, 60 * time.Second
		}
	}
	return false, 15 * time.Second
}

func cacheAutoDirectResult(addr string, reachable bool, ttl time.Duration, sysSig string) {
	autoDirectCache.Lock()
	autoDirectCache.m[addr] = autoDirectEntry{reachable: reachable, expires: time.Now().Add(ttl), sysSig: sysSig}
	autoDirectCache.Unlock()
}

//export TsnetMoMoSetProxy
func TsnetMoMoSetProxy(mode, address *C.char) C.int {
	if mode == nil || address == nil {
		return C.int(syscall.EINVAL)
	}
	policy, err := parseAppleProxy(C.GoString(mode), C.GoString(address))
	if err != nil {
		return C.int(syscall.EINVAL)
	}
	appleProxy.Lock()
	appleProxy.policy = policy
	appleProxy.Unlock()
	clearAutoDirectCache()
	return 0
}

func parseAppleProxy(mode, address string) (appleProxyPolicy, error) {
	if mode == "auto" || mode == "system" || mode == "direct" {
		return appleProxyPolicy{mode: mode}, nil
	}
	u, err := url.Parse(address)
	if mode != "manual" || err != nil || u == nil || u.Hostname() == "" ||
		(u.Scheme != "http" && u.Scheme != "https") ||
		u.User != nil || (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.Fragment != "" {
		return appleProxyPolicy{}, errors.New("invalid proxy address")
	}
	port, err := strconv.Atoi(u.Port())
	if err != nil || port < 1 || port > 65535 {
		return appleProxyPolicy{}, errors.New("invalid proxy port")
	}
	u.Path = ""
	return appleProxyPolicy{mode: mode, address: u.String()}, nil
}

func resolveAppleProxy(target *url.URL, policy appleProxyPolicy, system func(*url.URL) (*url.URL, error)) (*url.URL, error) {
	return resolveAppleProxyWithSigProbe(target, policy, system, defaultProbeDirectHostWithSig)
}

func resolveAppleProxyWithProbe(
	target *url.URL,
	policy appleProxyPolicy,
	system func(*url.URL) (*url.URL, error),
	probeDirect func(*url.URL) bool,
) (*url.URL, error) {
	var sigProbe func(*url.URL, string) bool
	if probeDirect != nil {
		sigProbe = func(u *url.URL, _ string) bool { return probeDirect(u) }
	}
	return resolveAppleProxyWithSigProbe(target, policy, system, sigProbe)
}

func resolveAppleProxyWithSigProbe(
	target *url.URL,
	policy appleProxyPolicy,
	system func(*url.URL) (*url.URL, error),
	probeDirect func(*url.URL, string) bool,
) (*url.URL, error) {
	// Loopback always stays local. System destination bypass rules are applied
	// by CFNetwork. Shell HTTP(S)_PROXY and NO_PROXY do not override GUI settings.
	bypass := httpproxy.Config{HTTPProxy: "http://proxy.invalid", HTTPSProxy: "http://proxy.invalid"}
	if proxy, err := bypass.ProxyFunc()(target); proxy == nil || err != nil {
		return nil, err
	}
	if policy.mode == "direct" {
		return nil, nil
	}
	if policy.mode == "manual" {
		return (&httpproxy.Config{HTTPProxy: policy.address, HTTPSProxy: policy.address}).ProxyFunc()(target)
	}
	if policy.mode == "auto" {
		sysProxy, sysErr := system(target)
		sig := "none"
		if sysProxy != nil {
			sig = sysProxy.Redacted()
		} else if sysErr != nil {
			sig = "err:" + sysErr.Error()
		}
		if sysProxy == nil && sysErr == nil {
			return nil, nil
		}
		// Prefer genuine public-IP direct routing whenever end-to-end TLS succeeds (avoids local
		// HTTP proxy reloads dropping long-lived DERP sockets), falling back to the system proxy
		// when blocked or when Fake-IP TUN + System Proxy are both active.
		if probeDirect != nil && probeDirect(target, sig) {
			return nil, nil
		}
		return sysProxy, sysErr
	}
	return system(target)
}

func fetchPACScriptCached(pacURL string) (string, error) {
	parsed, err := url.Parse(strings.TrimSpace(pacURL))
	if err != nil || parsed == nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" {
		return "", errors.New("invalid PAC URL")
	}
	key := parsed.String()
	now := time.Now()

	pacScriptCache.Lock()
	startGen := pacScriptCache.gen
	if entry, ok := pacScriptCache.m[key]; ok && now.Before(entry.expires) {
		pacScriptCache.Unlock()
		return entry.script, entry.err
	}
	if call, ok := pacScriptCache.inflight[key]; ok {
		pacScriptCache.Unlock()
		<-call.done
		return call.script, call.err
	}
	call := &pacScriptInFlight{done: make(chan struct{})}
	pacScriptCache.inflight[key] = call
	pacScriptCache.Unlock()

	script, fetchErr := fetchPACScriptHTTP(key)
	ttl := 60 * time.Second
	if fetchErr != nil {
		ttl = 10 * time.Second
	}

	pacScriptCache.Lock()
	if pacScriptCache.gen == startGen {
		pacScriptCache.m[key] = pacScriptEntry{script: script, err: fetchErr, expires: time.Now().Add(ttl)}
	}
	call.script = script
	call.err = fetchErr
	delete(pacScriptCache.inflight, key)
	close(call.done)
	pacScriptCache.Unlock()

	return script, fetchErr
}

func fetchPACScriptHTTP(pacURL string) (string, error) {
	req, err := http.NewRequest(http.MethodGet, pacURL, nil)
	if err != nil {
		return "", err
	}
	resp, err := pacHTTPClient.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return "", errors.New("PAC URL returned non-2xx status")
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxPACScriptBytes+1))
	if err != nil {
		return "", err
	}
	if len(body) == 0 || len(body) > maxPACScriptBytes {
		return "", errors.New("PAC script empty or too large")
	}
	return string(body), nil
}

func evalPACScript(script string, target *url.URL) (*url.URL, error) {
	if target == nil || strings.TrimSpace(script) == "" {
		return nil, errors.New("invalid PAC evaluation arguments")
	}
	sum := sha256.Sum256([]byte(script))
	cacheKey := hex.EncodeToString(sum[:8]) + "|" + target.Scheme + "|" + target.Host
	now := time.Now()

	pacEvalCache.Lock()
	startGen := pacEvalCache.gen
	if entry, ok := pacEvalCache.m[cacheKey]; ok && now.Before(entry.expires) {
		pacEvalCache.Unlock()
		return resolvedProxyURLFromEval(entry.result)
	}
	if call, ok := pacEvalCache.inflight[cacheKey]; ok {
		pacEvalCache.Unlock()
		<-call.done
		return resolvedProxyURLFromEval(call.result)
	}
	call := &pacEvalInFlight{done: make(chan struct{})}
	pacEvalCache.inflight[cacheKey] = call
	pacEvalCache.Unlock()

	res := runPACEval(script, target)
	ttl := 60 * time.Second
	if res.err != nil {
		ttl = 10 * time.Second
	}

	pacEvalCache.Lock()
	if pacEvalCache.gen == startGen {
		pacEvalCache.m[cacheKey] = pacEvalEntry{result: res, expires: time.Now().Add(ttl)}
	}
	call.result = res
	delete(pacEvalCache.inflight, cacheKey)
	close(call.done)
	pacEvalCache.Unlock()

	return resolvedProxyURLFromEval(res)
}

func runPACEval(script string, target *url.URL) pacEvalResult {
	appleCFProxySem <- struct{}{}
	defer func() { <-appleCFProxySem }()

	// Sanitize any invalid non-UTF8 comments (e.g. GBK/Latin-1) and wrap FindProxyForURL safely
	// inside try/catch (so ES6 `const FindProxyForURL = ...` scripts never throw TypeError) to
	// normalize "SOCKS5 host:port" into Apple CFNetwork's expected "SOCKS host:port".
	cleanScript := strings.ToValidUTF8(script, " ")
	wrapped := cleanScript + "\n;(function(){try{if(typeof FindProxyForURL==='function'){var __momoOrig=FindProxyForURL;FindProxyForURL=function(u,h){var r=__momoOrig(u,h);return typeof r==='string'?r.replace(/\\bSOCKS5\\b/gi,'SOCKS'):r;};}}catch(e){}})();\n"
	cScript := C.CString(wrapped)
	defer C.free(unsafe.Pointer(cScript))
	cTarget := C.CString(target.String())
	defer C.free(unsafe.Pointer(cTarget))

	var host *C.char
	var port C.int
	kind := int(C.momo_eval_pac_script(cScript, cTarget, &host, &port))
	hostStr := ""
	if host != nil {
		hostStr = C.GoString(host)
		C.free(unsafe.Pointer(host))
	}
	if kind < 0 {
		return pacEvalResult{kind: kind, err: errors.New("cannot evaluate PAC script")}
	}
	return pacEvalResult{kind: kind, host: hostStr, port: int(port)}
}

func resolvedProxyURLFromEval(res pacEvalResult) (*url.URL, error) {
	if res.err != nil {
		return nil, res.err
	}
	switch res.kind {
	case 0:
		return nil, nil
	case 1:
		if res.host == "" || res.port < 1 || res.port > 65535 {
			return nil, errors.New("invalid system proxy address")
		}
		return &url.URL{Scheme: "http", Host: net.JoinHostPort(res.host, strconv.Itoa(res.port))}, nil
	case 2:
		if res.host == "" || res.port < 1 || res.port > 65535 {
			return nil, errors.New("invalid SOCKS5 proxy address")
		}
		return socksBridgeURL(net.JoinHostPort(res.host, strconv.Itoa(res.port)))
	default:
		return nil, errors.New("cannot resolve system proxy configuration")
	}
}

func querySystemProxyRaw(targetURL string) (kind int, hostStr, extraStr string, port int) {
	appleCFProxySem <- struct{}{}
	defer func() { <-appleCFProxySem }()

	raw := C.CString(targetURL)
	defer C.free(unsafe.Pointer(raw))
	var host *C.char
	var cPort C.int
	var extra *C.char
	kind = int(C.momo_system_proxy(raw, &host, &cPort, &extra))
	if host != nil {
		hostStr = C.GoString(host)
		C.free(unsafe.Pointer(host))
	}
	if extra != nil {
		extraStr = C.GoString(extra)
		C.free(unsafe.Pointer(extra))
	}
	port = int(cPort)
	return kind, hostStr, extraStr, port
}

func systemProxy(target *url.URL) (*url.URL, error) {
	// Release appleCFProxySem immediately after reading CFNetwork settings so PAC evaluation
	// (which also acquires appleCFProxySem) never nests semaphore acquisitions.
	kind, hostStr, extraStr, port := querySystemProxyRaw(target.String())
	switch kind {
	case 0, 1, 2:
		return resolvedProxyURLFromEval(pacEvalResult{kind: kind, host: hostStr, port: port})
	case 3:
		if extraStr == "" {
			return nil, errors.New("system PAC URL missing")
		}
		script, err := fetchPACScriptCached(extraStr)
		if err != nil {
			return nil, err
		}
		return evalPACScript(script, target)
	case 4:
		if extraStr == "" {
			return nil, errors.New("system PAC script missing")
		}
		return evalPACScript(extraStr, target)
	default:
		return nil, errors.New("cannot read system proxy configuration")
	}
}
