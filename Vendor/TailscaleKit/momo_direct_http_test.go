// Copyright (c) MoMo Agent contributors. SPDX-License-Identifier: BSD-3-Clause
package main

import (
	"bytes"
	"compress/gzip"
	"context"
	"fmt"
	"io"
	"math"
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

func TestMoMoDirectHTTPStreamSSEUploadTimeoutAndCancel(t *testing.T) {
	releaseSSE := make(chan struct{})
	mux := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/echo":
			body, _ := io.ReadAll(r.Body)
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			fmt.Fprintf(w, `{"method":%q,"proto":%q,"len":%d,"auth":%q}`, r.Method, r.Proto, len(body), r.Header.Get("Authorization"))
		case "/sse":
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, "data: first\n\n")
			w.(http.Flusher).Flush()
			select {
			case <-releaseSSE:
				fmt.Fprint(w, "data: second\n\n")
				w.(http.Flusher).Flush()
			case <-r.Context().Done():
			}
		case "/hang":
			<-r.Context().Done()
		}
	})
	backend := httptest.NewServer(h2c.NewHandler(mux, &http2.Server{}))
	defer backend.Close()
	peer := backend.Listener.Addr().String()

	var conns []*testBlackholeConn
	var mu sync.Mutex
	dial := func(ctx context.Context, network, addr string) (net.Conn, error) {
		raw, err := (&net.Dialer{Timeout: 2 * time.Second}).DialContext(ctx, network, addr)
		if err != nil {
			return nil, err
		}
		bc := &testBlackholeConn{Conn: raw, unblock: make(chan struct{})}
		mu.Lock()
		conns = append(conns, bc)
		mu.Unlock()
		return bc, nil
	}

	bridge, err := newMoMoClientBridge(dial, func(s string) (string, error) { return s, nil })
	if err != nil {
		t.Fatal(err)
	}
	defer bridge.close()

	// 1. Direct in-memory POST with 512 KiB payload (no loopback socket, no URLSession!).
	payload := bytes.Repeat([]byte("M"), 512*1024)
	id, meta, code, err := openDirectHTTPStream(1, bridge, momoDirectReq{
		Peer:      peer,
		Method:    "POST",
		Path:      "/echo",
		Headers:   map[string]string{"Authorization": "Bearer secret-ok"},
		Lane:      "bulk",
		TimeoutMs: 5000,
	}, payload)
	if err != nil || code != 0 || meta.Status != 200 || meta.ContentType != "application/json" || meta.Proto != "HTTP/2.0" {
		t.Fatalf("direct POST failed: id=%d meta=%+v code=%d err=%v", id, meta, code, err)
	}
	var out bytes.Buffer
	buf := make([]byte, 4096)
	for {
		n, rcode := readDirectHTTPStream(id, buf)
		if rcode != 0 {
			t.Fatalf("unexpected read code %d", rcode)
		}
		if n == 0 {
			break
		}
		out.Write(buf[:n])
	}
	closeDirectHTTPStream(id)
	if !bytes.Contains(out.Bytes(), []byte(`"len":524288`)) || !bytes.Contains(out.Bytes(), []byte(`"auth":"Bearer secret-ok"`)) {
		t.Fatalf("unexpected echo body: %s", out.String())
	}

	// 2. Streaming SSE survives past header TimeoutMs (header timer disarms once headers arrive!).
	sseID, sseMeta, sseCode, err := openDirectHTTPStream(1, bridge, momoDirectReq{
		Peer:      peer,
		Method:    "GET",
		Path:      "/sse",
		Lane:      "events",
		TimeoutMs: 150,
	}, nil)
	if err != nil || sseCode != 0 || sseMeta.Status != 200 || sseMeta.ContentType != "text/event-stream" {
		t.Fatalf("SSE open failed: meta=%+v code=%d err=%v", sseMeta, sseCode, err)
	}
	n, rcode := readDirectHTTPStream(sseID, buf)
	if rcode != 0 || string(buf[:n]) != "data: first\n\n" {
		t.Fatalf("SSE first chunk failed: n=%d code=%d data=%q", n, rcode, string(buf[:n]))
	}
	time.Sleep(250 * time.Millisecond) // Longer than header TimeoutMs (150ms)!
	close(releaseSSE)
	n2, rcode2 := readDirectHTTPStream(sseID, buf)
	if rcode2 != 0 || string(buf[:n2]) != "data: second\n\n" {
		t.Fatalf("SSE second chunk after header timeout failed: n=%d code=%d data=%q", n2, rcode2, string(buf[:n2]))
	}
	closeDirectHTTPStream(sseID)

	// 3. Header timeout returns momoDirectErrTimeout (-2).
	_, _, hangCode, hangErr := openDirectHTTPStream(1, bridge, momoDirectReq{
		Peer:      peer,
		Method:    "GET",
		Path:      "/hang",
		Lane:      "interactive",
		TimeoutMs: 120,
	}, nil)
	if hangErr == nil || hangCode != momoDirectErrTimeout {
		t.Fatalf("expected timeout code %d, got code=%d err=%v", momoDirectErrTimeout, hangCode, hangErr)
	}

	// 4. Blackhole interactive lane -> probe lane bypasses it AND ResetLane evicts zombie conn immediately!
	idWarm, _, _, err := openDirectHTTPStream(1, bridge, momoDirectReq{Peer: peer, Method: "GET", Path: "/echo", Lane: "interactive", TimeoutMs: 2000}, nil)
	if err != nil {
		t.Fatal(err)
	}
	closeDirectHTTPStream(idWarm)
	mu.Lock()
	for _, c := range conns {
		c.hole.Store(true)
	}
	mu.Unlock()

	probeID, probeMeta, probeCode, probeErr := openDirectHTTPStream(1, bridge, momoDirectReq{
		Peer: peer, Method: "GET", Path: "/echo", Lane: "probe", TimeoutMs: 1500,
	}, nil)
	if probeErr != nil || probeCode != 0 || probeMeta.Status != 200 {
		t.Fatalf("direct probe lane failed to bypass blackholed pool: code=%d err=%v", probeCode, probeErr)
	}
	closeDirectHTTPStream(probeID)

	resetID, resetMeta, resetCode, resetErr := openDirectHTTPStream(1, bridge, momoDirectReq{
		Peer: peer, Method: "GET", Path: "/echo", Lane: "interactive", ResetLane: true, TimeoutMs: 1500,
	}, nil)
	if resetErr != nil || resetCode != 0 || resetMeta.Status != 200 {
		t.Fatalf("direct reset_lane failed to evict blackholed pool: code=%d err=%v", resetCode, resetErr)
	}
	closeDirectHTTPStream(resetID)

	// 5. Closing an in-flight stream immediately unblocks Read.
	sse2Cancel := make(chan struct{})
	var readDone atomic.Bool
	blockSrv := httptest.NewServer(h2c.NewHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "hi")
		w.(http.Flusher).Flush()
		<-sse2Cancel
	}), &http2.Server{}))
	defer blockSrv.Close()
	defer close(sse2Cancel)
	b2, _ := newMoMoClientBridge((&net.Dialer{Timeout: 2 * time.Second}).DialContext, func(s string) (string, error) { return s, nil })
	defer b2.close()
	sid, _, _, err := openDirectHTTPStream(2, b2, momoDirectReq{Peer: blockSrv.Listener.Addr().String(), Method: "GET", Path: "/s", Lane: "events", TimeoutMs: 2000}, nil)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = readDirectHTTPStream(sid, buf[:2])
	doneCh := make(chan int, 1)
	go func() {
		_, rcode := readDirectHTTPStream(sid, buf)
		readDone.Store(true)
		doneCh <- int(rcode)
	}()
	time.Sleep(40 * time.Millisecond)
	closeDirectHTTPStream(sid)
	select {
	case rcode := <-doneCh:
		if !readDone.Load() {
			t.Fatal("expected read to exit")
		}
		// P0-3 regression: local cancellation must return momoDirectErrCanceled (-3), NEVER momoDirectErrLink (-4)!
		if rcode != int(momoDirectErrCanceled) {
			t.Fatalf("expected momoDirectErrCanceled (-3) after local close, got %d", rcode)
		}
	case <-time.After(1 * time.Second):
		t.Fatal("closeDirectHTTPStream did not unblock pending Read")
	}

	// 6. Pre-allocated stream ID allows cancelling an in-flight dial/header wait in <100ms
	//    even when TimeoutMs is 30s.
	hangRelease := make(chan struct{})
	hangSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-hangRelease:
		case <-r.Context().Done():
		}
	}))
	defer hangSrv.Close()
	defer close(hangRelease)
	preID := allocDirectHTTPStream(2)
	openDone := make(chan int, 1)
	go func() {
		_, _, code, _ := openDirectHTTPStreamWithID(2, preID, b2, momoDirectReq{
			Peer: hangSrv.Listener.Addr().String(), Method: "GET", Path: "/hang", Lane: "probe", TimeoutMs: 30000,
		}, nil)
		openDone <- int(code)
	}()
	time.Sleep(50 * time.Millisecond)
	tCancel := time.Now()
	closeDirectHTTPStream(preID)
	select {
	case code := <-openDone:
		if code != int(momoDirectErrCanceled) {
			t.Fatalf("expected momoDirectErrCanceled (-3) on mid-dial cancel, got %d", code)
		}
		if elapsed := time.Since(tCancel); elapsed > 500*time.Millisecond {
			t.Fatalf("mid-dial cancel took too long: %v", elapsed)
		}
	case <-time.After(1 * time.Second):
		t.Fatal("closeDirectHTTPStream(preID) failed to cancel in-flight openDirectHTTPStreamWithID")
	}

	// 7. P1-6 regression: transparent gzip negotiation & decompression over Direct FFI.
	gzSrv := httptest.NewServer(h2c.NewHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.Contains(r.Header.Get("Accept-Encoding"), "gzip") {
			t.Errorf("expected Direct FFI to negotiate Accept-Encoding: gzip, got %q", r.Header.Get("Accept-Encoding"))
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Content-Encoding", "gzip")
		gz := gzip.NewWriter(w)
		_, _ = gz.Write([]byte(`{"gzipped":true,"msg":"hello-direct-ffi"}`))
		_ = gz.Close()
	}), &http2.Server{}))
	defer gzSrv.Close()
	gzID, gzMeta, gzCode, gzErr := openDirectHTTPStream(2, b2, momoDirectReq{
		Peer: gzSrv.Listener.Addr().String(), Method: "GET", Path: "/gz", Lane: "interactive", TimeoutMs: 2000,
	}, nil)
	if gzErr != nil || gzCode != 0 || gzMeta.Status != 200 {
		t.Fatalf("gzip direct open failed: code=%d err=%v", gzCode, gzErr)
	}
	var gzOut bytes.Buffer
	for {
		n, rc := readDirectHTTPStream(gzID, buf)
		if rc != 0 {
			t.Fatalf("gzip direct read error: %d", rc)
		}
		if n == 0 {
			break
		}
		gzOut.Write(buf[:n])
	}
	closeDirectHTTPStream(gzID)
	if gzOut.String() != `{"gzipped":true,"msg":"hello-direct-ffi"}` {
		t.Fatalf("unexpected gunzipped body: %q", gzOut.String())
	}

	// 8. P1-5 regression: body_idle_timeout_ms unblocks stalled HTTP/1.1 body read with -2 (timeout).
	stallRelease := make(chan struct{})
	stallSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/octet-stream")
		w.Header().Set("Content-Length", "1000")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("0123456789"))
		w.(http.Flusher).Flush()
		select {
		case <-stallRelease:
		case <-r.Context().Done():
		}
	}))
	defer stallSrv.Close()
	defer close(stallRelease)
	stID, _, stCode, stErr := openDirectHTTPStream(2, b2, momoDirectReq{
		Peer: stallSrv.Listener.Addr().String(), Method: "GET", Path: "/stall", Lane: "bulk", TimeoutMs: 2000, BodyIdleTimeoutMs: 150,
	}, nil)
	if stErr != nil || stCode != 0 {
		t.Fatalf("stall open failed: code=%d err=%v", stCode, stErr)
	}
	n1, rc1 := readDirectHTTPStream(stID, buf)
	if rc1 != 0 || n1 != 10 {
		t.Fatalf("expected initial 10 bytes, got n=%d rc=%d", n1, rc1)
	}
	_, rc2 := readDirectHTTPStream(stID, buf)
	closeDirectHTTPStream(stID)
	if rc2 != momoDirectErrTimeout {
		t.Fatalf("expected momoDirectErrTimeout (-2) on stalled body read, got %d", rc2)
	}

	// 9. P0-5 regression: concurrent server.recErr & getLastErr must be race-free under -race.
	srvObj := &server{}
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				srvObj.recErr(fmt.Errorf("err-%d-%d", idx, j))
				_ = srvObj.getLastErr()
				srvObj.markStarted()
				_ = srvObj.isStarted()
			}
		}(i)
	}
	wg.Wait()

	// 10. NEW-P0-2 regression: lazy momoGzipReadCloser must handle empty 204 gzip responses cleanly,
	//     enforce BodyIdleTimeoutMs on stalled gzip headers, and be race-free on concurrent Read+Close.
	gzEdgeRelease := make(chan struct{})
	gzEdgeSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/gz-empty":
			w.Header().Set("Content-Encoding", "gzip")
			w.WriteHeader(http.StatusNoContent)
		case "/gz-stall":
			w.Header().Set("Content-Encoding", "gzip")
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush()
			select {
			case <-gzEdgeRelease:
			case <-r.Context().Done():
			}
		case "/gz-race":
			w.Header().Set("Content-Encoding", "gzip")
			w.WriteHeader(http.StatusOK)
			gz := gzip.NewWriter(w)
			_, _ = gz.Write([]byte("partial-gzip-chunk"))
			_ = gz.Flush()
			w.(http.Flusher).Flush()
			select {
			case <-gzEdgeRelease:
			case <-r.Context().Done():
			}
		}
	}))
	defer gzEdgeSrv.Close()
	defer close(gzEdgeRelease)

	emptyGzID, emptyMeta, emptyCode, emptyErr := openDirectHTTPStream(2, b2, momoDirectReq{
		Peer: gzEdgeSrv.Listener.Addr().String(), Method: "GET", Path: "/gz-empty", Lane: "interactive", TimeoutMs: 1000,
	}, nil)
	if emptyErr != nil || emptyCode != 0 || emptyMeta.Status != 204 {
		t.Fatalf("empty gzip open failed: status=%d code=%d err=%v", emptyMeta.Status, emptyCode, emptyErr)
	}
	en, erc := readDirectHTTPStream(emptyGzID, buf)
	closeDirectHTTPStream(emptyGzID)
	if en != 0 || erc != 0 {
		t.Fatalf("expected clean EOF (0,0) on empty gzip 204, got n=%d rc=%d", en, erc)
	}

	stallGzID, _, stallGzCode, stallGzErr := openDirectHTTPStream(2, b2, momoDirectReq{
		Peer: gzEdgeSrv.Listener.Addr().String(), Method: "GET", Path: "/gz-stall", Lane: "interactive", TimeoutMs: 1000, BodyIdleTimeoutMs: 120,
	}, nil)
	if stallGzErr != nil || stallGzCode != 0 {
		t.Fatalf("stalled gzip open must return headers without hanging: code=%d err=%v", stallGzCode, stallGzErr)
	}
	_, stallGzRC := readDirectHTTPStream(stallGzID, buf)
	closeDirectHTTPStream(stallGzID)
	if stallGzRC != momoDirectErrTimeout {
		t.Fatalf("expected momoDirectErrTimeout (-2) on stalled gzip header read, got %d", stallGzRC)
	}

	raceGzID, _, raceGzCode, raceGzErr := openDirectHTTPStream(2, b2, momoDirectReq{
		Peer: gzEdgeSrv.Listener.Addr().String(), Method: "GET", Path: "/gz-race", Lane: "interactive", TimeoutMs: 1000,
	}, nil)
	if raceGzErr != nil || raceGzCode != 0 {
		t.Fatalf("race gzip open failed: code=%d err=%v", raceGzCode, raceGzErr)
	}
	nPart, rcPart := readDirectHTTPStream(raceGzID, buf)
	if rcPart != 0 || nPart == 0 {
		t.Fatalf("expected first gunzipped chunk, got n=%d rc=%d", nPart, rcPart)
	}
	raceDone := make(chan int, 1)
	go func() {
		_, rc := readDirectHTTPStream(raceGzID, buf)
		raceDone <- int(rc)
	}()
	time.Sleep(25 * time.Millisecond)
	closeDirectHTTPStream(raceGzID)
	if rc := <-raceDone; rc != int(momoDirectErrCanceled) {
		t.Fatalf("expected momoDirectErrCanceled (-3) on concurrent gzip close, got %d", rc)
	}
}

func TestMoMoDirectHTTPStreamAsyncNonBlockingConcurrency(t *testing.T) {
	release := make(chan struct{})
	var inflight atomic.Int32
	srv := httptest.NewServer(h2c.NewHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/slow":
			inflight.Add(1)
			defer inflight.Add(-1)
			select {
			case <-release:
				w.Header().Set("Content-Type", "text/plain")
				_, _ = w.Write([]byte("async-ok"))
			case <-r.Context().Done():
			}
		case "/sse":
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: ping\n\n"))
			w.(http.Flusher).Flush()
			<-r.Context().Done()
		}
	}), &http2.Server{}))
	defer srv.Close()

	dial := func(ctx context.Context, network, addr string) (net.Conn, error) {
		return (&net.Dialer{Timeout: 2 * time.Second}).DialContext(ctx, network, addr)
	}
	bridge, err := newMoMoClientBridge(dial, func(s string) (string, error) { return s, nil })
	if err != nil {
		t.Fatal(err)
	}
	defer bridge.close()

	const parallel = 16
	done := make(chan error, parallel)
	for i := 0; i < parallel; i++ {
		go func(idx int) {
			id, meta, code, err := openDirectHTTPStream(10, bridge, momoDirectReq{
				Peer:      srv.Listener.Addr().String(),
				Method:    "GET",
				Path:      "/slow",
				Lane:      "context",
				TimeoutMs: 5000,
			}, nil)
			if err != nil || code != 0 || meta.Status != 200 {
				done <- fmt.Errorf("stream %d open failed: code=%d status=%d err=%v", idx, code, meta.Status, err)
				return
			}
			defer closeDirectHTTPStream(id)
			pooled := momoAsyncReadBufPool.Get().(*[]byte)
			defer momoAsyncReadBufPool.Put(pooled)
			n, rc := readDirectHTTPStream(id, *pooled)
			if rc != 0 || string((*pooled)[:n]) != "async-ok" {
				done <- fmt.Errorf("stream %d read failed: n=%d rc=%d body=%q", idx, n, rc, string((*pooled)[:n]))
				return
			}
			done <- nil
		}(i)
	}

	deadline := time.Now().Add(2 * time.Second)
	for inflight.Load() < parallel && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if got := inflight.Load(); got != parallel {
		t.Fatalf("expected %d concurrent streams in flight, got %d", parallel, got)
	}
	close(release)
	for i := 0; i < parallel; i++ {
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}

	// Invalid server handle returns momoDirectErrBadHandle synchronously via async runner and cleans up preallocID.
	prealloc := allocDirectHTTPStream(999999)
	gotCode := make(chan int, 1)
	runAsyncDirectStreamOpen(999999, prealloc, `{"peer":"127.0.0.1:80","path":"/"}`, nil, func(result int, _ []byte) {
		gotCode <- result
	})
	if code := <-gotCode; code != int(momoDirectErrBadHandle) {
		t.Fatalf("expected bad handle (%d), got %d", momoDirectErrBadHandle, code)
	}
}

func TestMoMoCallbackQueueBoundsConcurrencyAndValidatesFFILengths(t *testing.T) {
	q := newMoMoCallbackQueue(2)
	const total = 64
	var active atomic.Int32
	var maxActive atomic.Int32
	var completed atomic.Int32
	var wg sync.WaitGroup
	wg.Add(total)
	for i := 0; i < total; i++ {
		go func() {
			q.enqueue(func() {
				defer wg.Done()
				cur := active.Add(1)
				for {
					prev := maxActive.Load()
					if cur <= prev || maxActive.CompareAndSwap(prev, cur) {
						break
					}
				}
				time.Sleep(2 * time.Millisecond)
				active.Add(-1)
				completed.Add(1)
			})
		}()
	}
	wg.Wait()
	if completed.Load() != total {
		t.Fatalf("expected %d callbacks executed, got %d", total, completed.Load())
	}
	if peak := maxActive.Load(); peak > 2 {
		t.Fatalf("momoCallbackQueue exceeded worker bound: peak concurrency=%d > 2", peak)
	}

	// Unsigned size_t clamping must never turn large unsigned values into negative slice bounds.
	if got := clampAsyncReadBytes(^uint64(0)); got != momoMaxAsyncReadBytes {
		t.Fatalf("clampAsyncReadBytes(max uint64) = %d, want %d", got, momoMaxAsyncReadBytes)
	}
	if got := clampAsyncReadBytes(4096); got != 4096 {
		t.Fatalf("clampAsyncReadBytes(4096) = %d, want 4096", got)
	}
	if validDirectBodyLen(uint64(math.MaxInt32)+1, true) {
		t.Fatal("expected bodyLen > MaxInt32 to be rejected")
	}
	if validDirectBodyLen(16, false) {
		t.Fatal("expected non-zero bodyLen with nil pointer to be rejected")
	}
	if !validDirectBodyLen(0, false) || !validDirectBodyLen(1024, true) {
		t.Fatal("expected valid bodyLen combinations to be accepted")
	}
}
