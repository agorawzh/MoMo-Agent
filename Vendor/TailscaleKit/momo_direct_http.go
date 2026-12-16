// Copyright (c) MoMo Agent contributors. SPDX-License-Identifier: BSD-3-Clause
package main

/*
#include <errno.h>
#include <stddef.h>
#include <stdlib.h>

typedef void (*momo_stream_open_cb)(void *ctx, int result, char *meta_json);
typedef void (*momo_stream_read_cb)(void *ctx, int result, unsigned char *data);

static inline void momo_invoke_stream_open_cb(void *cb, void *ctx, int result, char *meta_json) {
	if (cb != NULL) {
		((momo_stream_open_cb)cb)(ctx, result, meta_json);
	}
}

static inline void momo_invoke_stream_read_cb(void *cb, void *ctx, int result, unsigned char *data) {
	if (cb != NULL) {
		((momo_stream_read_cb)cb)(ctx, result, data);
	}
}
*/
import "C"
import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

const (
	momoDirectErrGeneric   C.int = -1
	momoDirectErrTimeout   C.int = -2
	momoDirectErrCanceled  C.int = -3
	momoDirectErrLink      C.int = -4
	momoDirectErrInvalid   C.int = -5
	momoDirectErrBadHandle C.int = -6
)

type momoDirectReq struct {
	Peer              string            `json:"peer"`
	Method            string            `json:"method"`
	Path              string            `json:"path"`
	Headers           map[string]string `json:"headers,omitempty"`
	Lane              string            `json:"lane,omitempty"`
	ResetLane         bool              `json:"reset_lane,omitempty"`
	TimeoutMs         int               `json:"timeout_ms,omitempty"`
	BodyIdleTimeoutMs int               `json:"body_idle_timeout_ms,omitempty"`
}

type momoDirectMeta struct {
	Status      int    `json:"status"`
	ContentType string `json:"content_type,omitempty"`
	RetryAfter  string `json:"retry_after,omitempty"`
	Proto       string `json:"proto,omitempty"`
}

type momoGzipReadCloser struct {
	base io.ReadCloser
	gz   *gzip.Reader
	eof  bool
}

func (g *momoGzipReadCloser) Read(p []byte) (int, error) {
	if g.eof {
		return 0, io.EOF
	}
	if g.gz == nil {
		gz, err := gzip.NewReader(g.base)
		if err != nil {
			if errors.Is(err, io.EOF) {
				g.eof = true
				return 0, io.EOF
			}
			return 0, err
		}
		g.gz = gz
	}
	return g.gz.Read(p)
}

func (g *momoGzipReadCloser) Close() error {
	// Close only the underlying response body; never touch g.gz concurrently with Read()
	// since compress/gzip.Reader is not goroutine-safe. Closing base immediately unblocks
	// any in-flight gz.Read without data races.
	return g.base.Close()
}

type momoDirectStream struct {
	sd                C.int
	mu                sync.Mutex
	canceled          bool
	idleTimedOut      atomic.Bool
	body              io.ReadCloser
	cancel            context.CancelFunc
	onClose           func()
	bodyIdleTimeoutMs int
}

func (st *momoDirectStream) isCanceled() bool {
	st.mu.Lock()
	c := st.canceled
	st.mu.Unlock()
	return c
}

func (st *momoDirectStream) attachCancel(cancel context.CancelFunc, onClose func(), bodyIdleTimeoutMs int) bool {
	st.mu.Lock()
	defer st.mu.Unlock()
	if st.canceled {
		return false
	}
	st.cancel = cancel
	st.onClose = onClose
	st.bodyIdleTimeoutMs = bodyIdleTimeoutMs
	return true
}

func (st *momoDirectStream) attachBody(body io.ReadCloser) bool {
	st.mu.Lock()
	defer st.mu.Unlock()
	if st.canceled {
		return false
	}
	st.body = body
	return true
}

func (st *momoDirectStream) currentBody() (io.ReadCloser, context.CancelFunc, int) {
	st.mu.Lock()
	defer st.mu.Unlock()
	return st.body, st.cancel, st.bodyIdleTimeoutMs
}

func (st *momoDirectStream) close() {
	st.mu.Lock()
	if st.canceled {
		st.mu.Unlock()
		return
	}
	st.canceled = true
	cancel := st.cancel
	body := st.body
	onClose := st.onClose
	st.cancel = nil
	st.body = nil
	st.onClose = nil
	st.mu.Unlock()

	// Context cancellation is non-blocking and immediately aborts in-flight dials/reads.
	if cancel != nil {
		cancel()
	}
	// Run probe socket teardown and http2.transportResponseBody.Close() asynchronously so
	// TsnetMoMoStreamClose never blocks Swift @MainActor / cooperative threads on cc.wmu.
	if onClose != nil || body != nil {
		go func() {
			if onClose != nil {
				onClose()
			}
			if body != nil {
				_ = body.Close()
			}
		}()
	}
}

func allocDirectHTTPStream(sd C.int) C.int {
	st := &momoDirectStream{sd: sd}
	momoDirectStreams.mu.Lock()
	defer momoDirectStreams.mu.Unlock()
	id := momoDirectStreams.next
	momoDirectStreams.next++
	if momoDirectStreams.next <= 0 {
		momoDirectStreams.next = 1
	}
	for momoDirectStreams.m[id] != nil {
		id++
		if id <= 0 {
			id = 1
		}
	}
	momoDirectStreams.m[id] = st
	return id
}

var momoDirectStreams = struct {
	mu   sync.Mutex
	next C.int
	m    map[C.int]*momoDirectStream
}{
	next: 1,
	m:    make(map[C.int]*momoDirectStream),
}

func classifyDirectError(err error, timedOut bool) C.int {
	if timedOut || errors.Is(err, context.DeadlineExceeded) {
		return momoDirectErrTimeout
	}
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		return momoDirectErrTimeout
	}
	if errors.Is(err, context.Canceled) {
		return momoDirectErrCanceled
	}
	if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) ||
		errors.Is(err, net.ErrClosed) || errors.Is(err, syscall.ECONNRESET) ||
		errors.Is(err, syscall.ECONNREFUSED) || errors.Is(err, syscall.EPIPE) ||
		errors.Is(err, syscall.EHOSTUNREACH) || errors.Is(err, syscall.ENETUNREACH) {
		return momoDirectErrLink
	}
	msg := strings.ToLower(err.Error())
	if strings.Contains(msg, "timeout") || strings.Contains(msg, "deadline") {
		return momoDirectErrTimeout
	}
	if strings.Contains(msg, "reset") || strings.Contains(msg, "refused") ||
		strings.Contains(msg, "closed") || strings.Contains(msg, "broken pipe") ||
		strings.Contains(msg, "eof") || strings.Contains(msg, "could not be established") {
		return momoDirectErrLink
	}
	return momoDirectErrGeneric
}

func closeMoMoDirectStreams(sd C.int) {
	momoDirectStreams.mu.Lock()
	var victims []*momoDirectStream
	for id, st := range momoDirectStreams.m {
		if st.sd == sd {
			delete(momoDirectStreams.m, id)
			victims = append(victims, st)
		}
	}
	momoDirectStreams.mu.Unlock()
	for _, st := range victims {
		st.close()
	}
}

func openDirectHTTPStream(sd C.int, bridge *momoClientBridge, spec momoDirectReq, bodyBytes []byte) (C.int, momoDirectMeta, C.int, error) {
	return openDirectHTTPStreamWithID(sd, 0, bridge, spec, bodyBytes)
}

func openDirectHTTPStreamWithID(sd C.int, preallocID C.int, bridge *momoClientBridge, spec momoDirectReq, bodyBytes []byte) (C.int, momoDirectMeta, C.int, error) {
	var st *momoDirectStream
	id := preallocID
	if id > 0 {
		momoDirectStreams.mu.Lock()
		st = momoDirectStreams.m[id]
		momoDirectStreams.mu.Unlock()
		if st == nil {
			// Already cancelled/closed before open started.
			return 0, momoDirectMeta{}, momoDirectErrCanceled, context.Canceled
		}
	} else {
		id = allocDirectHTTPStream(sd)
		momoDirectStreams.mu.Lock()
		st = momoDirectStreams.m[id]
		momoDirectStreams.mu.Unlock()
	}

	cleanupFailed := func() {
		closeDirectHTTPStream(id)
	}

	peer, err := bridge.validatePeer(spec.Peer)
	if err != nil {
		cleanupFailed()
		return 0, momoDirectMeta{}, momoDirectErrInvalid, err
	}
	method := strings.ToUpper(strings.TrimSpace(spec.Method))
	if method == "" {
		method = http.MethodGet
	}
	path := spec.Path
	if !strings.HasPrefix(path, "/") || strings.HasPrefix(path, "//") ||
		strings.ContainsAny(path, "#\r\n") {
		cleanupFailed()
		return 0, momoDirectMeta{}, momoDirectErrInvalid, errors.New("invalid request path")
	}

	laneName := strings.ToLower(strings.TrimSpace(spec.Lane))
	var lane *momoLaneTransport
	var cleanupOnClose func()
	if laneName == momoProbeLane {
		probeLane := newMoMoLaneTransport(bridge.dial, bridge.legacyPeers, momoProbeDialTimeout, true)
		lane = probeLane
		cleanupOnClose = probeLane.close
	} else {
		lane = bridge.lanes[laneName]
		if lane == nil {
			lane = bridge.lanes["bulk"]
		}
		if spec.ResetLane {
			lane.reset()
		}
	}

	ctx, cancel := context.WithCancel(bridge.baseCtx)
	if !st.attachCancel(cancel, cleanupOnClose, spec.BodyIdleTimeoutMs) {
		cancel()
		if cleanupOnClose != nil {
			cleanupOnClose()
		}
		cleanupFailed()
		return 0, momoDirectMeta{}, momoDirectErrCanceled, context.Canceled
	}

	var bodyReader io.Reader
	if len(bodyBytes) > 0 {
		bodyReader = bytes.NewReader(bodyBytes)
	}
	req, err := http.NewRequestWithContext(ctx, method, "http://"+peer+path, bodyReader)
	if err != nil {
		cleanupFailed()
		return 0, momoDirectMeta{}, momoDirectErrInvalid, err
	}
	req.Host = peer
	if len(bodyBytes) > 0 {
		req.ContentLength = int64(len(bodyBytes))
	}
	hasAcceptEncoding := false
	hasRange := false
	for k, v := range spec.Headers {
		lower := strings.ToLower(strings.TrimSpace(k))
		if lower == "" || lower == "host" || lower == "content-length" ||
			lower == strings.ToLower(momoLocalProxyAuthHeader) ||
			lower == strings.ToLower(momoTailnetPeerHeader) ||
			lower == strings.ToLower(momoLaneHeader) ||
			lower == strings.ToLower(momoResetLaneHeader) {
			continue
		}
		if lower == "accept-encoding" {
			hasAcceptEncoding = true
		} else if lower == "range" {
			hasRange = true
		}
		req.Header.Set(k, v)
	}
	// Negotiate gzip automatically over Tailscale/DERP (matching URLSession) except for HEAD/Range/SSE,
	// and transparently gunzip below whenever Content-Encoding: gzip is returned.
	if !hasAcceptEncoding && !hasRange && method != http.MethodHead && laneName != "events" {
		req.Header.Set("Accept-Encoding", "gzip")
	}

	var headerTimer *time.Timer
	var headerDone atomic.Bool
	var timedOut atomic.Bool
	if spec.TimeoutMs > 0 {
		headerTimer = time.AfterFunc(time.Duration(spec.TimeoutMs)*time.Millisecond, func() {
			if headerDone.CompareAndSwap(false, true) {
				timedOut.Store(true)
				cancel()
			}
		})
	}
	resp, err := lane.RoundTrip(req)
	roundTripWon := headerDone.CompareAndSwap(false, true)
	if headerTimer != nil {
		headerTimer.Stop()
	}
	if err != nil {
		cleanupFailed()
		if st.isCanceled() && !timedOut.Load() {
			return 0, momoDirectMeta{}, momoDirectErrCanceled, context.Canceled
		}
		return 0, momoDirectMeta{}, classifyDirectError(err, timedOut.Load()), err
	}
	if !roundTripWon {
		_ = resp.Body.Close()
		cleanupFailed()
		return 0, momoDirectMeta{}, momoDirectErrTimeout, context.DeadlineExceeded
	}

	var responseBody io.ReadCloser = resp.Body
	if strings.EqualFold(strings.TrimSpace(resp.Header.Get("Content-Encoding")), "gzip") && !resp.Uncompressed {
		// Defer gzip.NewReader to the first Read() so stalled/empty bodies remain bounded
		// by bodyIdleTimeoutMs and 204/0-byte responses return clean EOF.
		responseBody = &momoGzipReadCloser{base: resp.Body}
	}

	if !st.attachBody(responseBody) {
		_ = responseBody.Close()
		cleanupFailed()
		return 0, momoDirectMeta{}, momoDirectErrCanceled, context.Canceled
	}

	contentType := resp.Header.Get("Content-Type")
	if idx := strings.IndexByte(contentType, ';'); idx >= 0 {
		contentType = strings.TrimSpace(contentType[:idx])
	}
	meta := momoDirectMeta{
		Status:      resp.StatusCode,
		ContentType: contentType,
		RetryAfter:  resp.Header.Get("Retry-After"),
		Proto:       resp.Proto,
	}
	return id, meta, 0, nil
}

func readDirectHTTPStream(streamID C.int, buf []byte) (int, C.int) {
	momoDirectStreams.mu.Lock()
	st := momoDirectStreams.m[streamID]
	momoDirectStreams.mu.Unlock()
	if st == nil {
		return 0, momoDirectErrBadHandle
	}
	body, cancel, idleTimeoutMs := st.currentBody()
	if body == nil {
		if st.isCanceled() {
			return 0, momoDirectErrCanceled
		}
		return 0, momoDirectErrBadHandle
	}
	if len(buf) == 0 {
		return 0, 0
	}
	var idleTimer *time.Timer
	var readDone atomic.Bool
	if idleTimeoutMs > 0 && cancel != nil {
		idleTimer = time.AfterFunc(time.Duration(idleTimeoutMs)*time.Millisecond, func() {
			if readDone.CompareAndSwap(false, true) {
				st.idleTimedOut.Store(true)
				cancel()
			}
		})
	}
	n, err := body.Read(buf)
	_ = readDone.CompareAndSwap(false, true)
	if idleTimer != nil {
		idleTimer.Stop()
	}
	if n > 0 {
		return n, 0
	}
	if err == io.EOF {
		return 0, 0
	}
	if err != nil {
		if st.idleTimedOut.Load() {
			return 0, momoDirectErrTimeout
		}
		if st.isCanceled() {
			return 0, momoDirectErrCanceled
		}
		return 0, classifyDirectError(err, false)
	}
	return 0, 0
}

func closeDirectHTTPStream(streamID C.int) C.int {
	momoDirectStreams.mu.Lock()
	st := momoDirectStreams.m[streamID]
	delete(momoDirectStreams.m, streamID)
	momoDirectStreams.mu.Unlock()
	if st == nil {
		return 0
	}
	st.close()
	return 0
}

//export TsnetMoMoStreamAlloc
func TsnetMoMoStreamAlloc(sd C.int) C.int {
	momoDirectStreams.mu.Lock()
	if getServer(sd) == nil {
		momoDirectStreams.mu.Unlock()
		return momoDirectErrBadHandle
	}
	st := &momoDirectStream{sd: sd}
	id := momoDirectStreams.next
	momoDirectStreams.next++
	if momoDirectStreams.next <= 0 {
		momoDirectStreams.next = 1
	}
	for momoDirectStreams.m[id] != nil {
		id++
		if id <= 0 {
			id = 1
		}
	}
	momoDirectStreams.m[id] = st
	momoDirectStreams.mu.Unlock()
	return id
}

//export TsnetMoMoStreamOpenWithID
func TsnetMoMoStreamOpenWithID(sd C.int, preallocID C.int, reqJSON *C.char, body *C.uchar, bodyLen C.size_t, metaOut **C.char) C.int {
	if reqJSON == nil || metaOut == nil {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		return momoDirectErrInvalid
	}
	*metaOut = nil
	s := getServer(sd)
	if s == nil {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		return momoDirectErrBadHandle
	}
	var spec momoDirectReq
	if err := json.Unmarshal([]byte(C.GoString(reqJSON)), &spec); err != nil {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		s.recErr(err)
		return momoDirectErrInvalid
	}
	bridge, err := getOrCreateClientBridge(sd, s)
	if err != nil {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		s.recErr(err)
		return momoDirectErrGeneric
	}
	if !validDirectBodyLen(uint64(bodyLen), body != nil) {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		return momoDirectErrInvalid
	}
	var bodyBytes []byte
	if bodyLen > 0 {
		bodyBytes = C.GoBytes(unsafe.Pointer(body), C.int(bodyLen))
	}
	id, meta, code, openErr := openDirectHTTPStreamWithID(sd, preallocID, bridge, spec, bodyBytes)
	if openErr != nil {
		s.recErr(openErr)
		return code
	}
	encoded, err := json.Marshal(meta)
	if err != nil {
		closeDirectHTTPStream(id)
		s.recErr(err)
		return momoDirectErrGeneric
	}
	*metaOut = C.CString(string(encoded))
	return id
}

//export TsnetMoMoStreamOpen
func TsnetMoMoStreamOpen(sd C.int, reqJSON *C.char, body *C.uchar, bodyLen C.size_t, metaOut **C.char) C.int {
	preallocID := TsnetMoMoStreamAlloc(sd)
	if preallocID <= 0 {
		if metaOut != nil {
			*metaOut = nil
		}
		return preallocID
	}
	return TsnetMoMoStreamOpenWithID(sd, preallocID, reqJSON, body, bodyLen, metaOut)
}

//export TsnetMoMoStreamRead
func TsnetMoMoStreamRead(streamID C.int, buf *C.uchar, bufLen C.size_t) C.int {
	if buf == nil || bufLen == 0 {
		return momoDirectErrInvalid
	}
	if bufLen > C.size_t(math.MaxInt32) {
		bufLen = C.size_t(math.MaxInt32)
	}
	slice := unsafe.Slice((*byte)(unsafe.Pointer(buf)), bufLen)
	n, code := readDirectHTTPStream(streamID, slice)
	if code != 0 {
		return code
	}
	return C.int(n)
}

var momoAsyncReadBufPool = sync.Pool{
	New: func() any {
		b := make([]byte, 64*1024)
		return &b
	},
}

const (
	momoMaxAsyncReadBytes   = 256 * 1024
	momoAsyncCallbackWorker = 2
)

// momoCallbackQueue runs async C FFI completion callbacks on a tiny fixed pool of goroutines
// so bursts of concurrent stream opens/reads/cancels never trigger unbounded Go OS thread (M)
// creation inside cgo transitions on iOS.
type momoCallbackQueue struct {
	workers int
	once    sync.Once
	mu      sync.Mutex
	cond    *sync.Cond
	pending []func()
	head    int
}

func newMoMoCallbackQueue(workers int) *momoCallbackQueue {
	if workers < 1 {
		workers = 1
	}
	q := &momoCallbackQueue{workers: workers}
	q.cond = sync.NewCond(&q.mu)
	return q
}

func (q *momoCallbackQueue) start() {
	for i := 0; i < q.workers; i++ {
		go q.worker()
	}
}

func (q *momoCallbackQueue) worker() {
	for {
		q.mu.Lock()
		for q.head >= len(q.pending) {
			q.cond.Wait()
		}
		fn := q.pending[q.head]
		q.pending[q.head] = nil
		q.head++
		if q.head >= len(q.pending) {
			q.pending = q.pending[:0]
			q.head = 0
		} else if q.head >= 64 && q.head*2 >= len(q.pending) {
			n := copy(q.pending, q.pending[q.head:])
			for i := n; i < len(q.pending); i++ {
				q.pending[i] = nil
			}
			q.pending = q.pending[:n]
			q.head = 0
		}
		q.mu.Unlock()
		if fn != nil {
			fn()
		}
	}
}

func (q *momoCallbackQueue) enqueue(fn func()) {
	if fn == nil {
		return
	}
	q.once.Do(q.start)
	q.mu.Lock()
	q.pending = append(q.pending, fn)
	q.cond.Signal()
	q.mu.Unlock()
}

var momoAsyncCallbacks = newMoMoCallbackQueue(momoAsyncCallbackWorker)

func clampAsyncReadBytes(maxBytes uint64) int {
	if maxBytes > momoMaxAsyncReadBytes {
		return momoMaxAsyncReadBytes
	}
	return int(maxBytes)
}

func validDirectBodyLen(bodyLen uint64, hasPtr bool) bool {
	if bodyLen > math.MaxInt32 {
		return false
	}
	if bodyLen > 0 && !hasPtr {
		return false
	}
	return true
}

func runAsyncDirectStreamOpen(sd C.int, preallocID C.int, reqStr string, bodyBytes []byte, cb func(result int, metaJSON []byte)) {
	s := getServer(sd)
	if s == nil {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		cb(int(momoDirectErrBadHandle), nil)
		return
	}
	var spec momoDirectReq
	if err := json.Unmarshal([]byte(reqStr), &spec); err != nil {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		s.recErr(err)
		cb(int(momoDirectErrInvalid), nil)
		return
	}
	bridge, err := getOrCreateClientBridge(sd, s)
	if err != nil {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		s.recErr(err)
		cb(int(momoDirectErrGeneric), nil)
		return
	}
	id, meta, code, openErr := openDirectHTTPStreamWithID(sd, preallocID, bridge, spec, bodyBytes)
	if openErr != nil {
		s.recErr(openErr)
		cb(int(code), nil)
		return
	}
	encoded, err := json.Marshal(meta)
	if err != nil {
		closeDirectHTTPStream(id)
		s.recErr(err)
		cb(int(momoDirectErrGeneric), nil)
		return
	}
	cb(int(id), encoded)
}

// TsnetMoMoStreamOpenAsync copies request arguments synchronously, returns immediately without
// blocking the caller's thread, and runs the HTTP/2 or HTTP/1.1 RoundTrip on a lightweight Go
// goroutine backed by Go's non-blocking netpoller. Invokes cb(ctx, streamIDOrErr, metaJSON)
// exactly once; the caller takes ownership of metaJSON (when non-NULL) and must free() it.
//
//export TsnetMoMoStreamOpenAsync
func TsnetMoMoStreamOpenAsync(sd C.int, preallocID C.int, reqJSON *C.char, body *C.uchar, bodyLen C.size_t, ctx unsafe.Pointer, cb unsafe.Pointer) {
	if cb == nil {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		return
	}
	if reqJSON == nil || !validDirectBodyLen(uint64(bodyLen), body != nil) {
		if preallocID > 0 {
			closeDirectHTTPStream(preallocID)
		}
		C.momo_invoke_stream_open_cb(cb, ctx, momoDirectErrInvalid, nil)
		return
	}
	reqStr := C.GoString(reqJSON)
	var bodyBytes []byte
	if bodyLen > 0 {
		bodyBytes = C.GoBytes(unsafe.Pointer(body), C.int(bodyLen))
	}
	go runAsyncDirectStreamOpen(sd, preallocID, reqStr, bodyBytes, func(result int, metaJSON []byte) {
		momoAsyncCallbacks.enqueue(func() {
			var metaPtr *C.char
			if result > 0 && len(metaJSON) > 0 {
				metaPtr = C.CString(string(metaJSON))
			}
			C.momo_invoke_stream_open_cb(cb, ctx, C.int(result), metaPtr)
		})
	})
}

// TsnetMoMoStreamReadAsync returns immediately without blocking the caller's thread, reading the
// next chunk on a Go goroutine and invoking cb(ctx, bytesOrErr, data) exactly once. When
// bytesOrErr > 0, data is a C.malloc'd buffer of that exact length owned by the caller (free()).
//
//export TsnetMoMoStreamReadAsync
func TsnetMoMoStreamReadAsync(streamID C.int, maxBytes C.size_t, ctx unsafe.Pointer, cb unsafe.Pointer) {
	if cb == nil {
		return
	}
	if maxBytes == 0 {
		C.momo_invoke_stream_read_cb(cb, ctx, momoDirectErrInvalid, nil)
		return
	}
	capLen := clampAsyncReadBytes(uint64(maxBytes))
	go func() {
		var pooled *[]byte
		var buf []byte
		if capLen <= 64*1024 {
			pooled = momoAsyncReadBufPool.Get().(*[]byte)
			buf = (*pooled)[:capLen]
		} else {
			buf = make([]byte, capLen)
		}
		n, code := readDirectHTTPStream(streamID, buf)
		var chunk []byte
		if code == 0 && n > 0 {
			if pooled != nil {
				chunk = make([]byte, n)
				copy(chunk, buf[:n])
			} else {
				chunk = buf[:n]
			}
		}
		if pooled != nil {
			momoAsyncReadBufPool.Put(pooled)
		}
		momoAsyncCallbacks.enqueue(func() {
			var outPtr *C.uchar
			var result C.int
			if code != 0 {
				result = code
			} else if len(chunk) > 0 {
				outPtr = (*C.uchar)(C.CBytes(chunk))
				if outPtr == nil {
					result = momoDirectErrGeneric
				} else {
					result = C.int(len(chunk))
				}
			} else {
				result = 0
			}
			C.momo_invoke_stream_read_cb(cb, ctx, result, outPtr)
		})
	}()
}

//export TsnetMoMoStreamClose
func TsnetMoMoStreamClose(streamID C.int) C.int {
	return closeDirectHTTPStream(streamID)
}

//export TsnetMoMoResetLane
func TsnetMoMoResetLane(sd C.int, laneName *C.char) C.int {
	s := getServer(sd)
	if s == nil {
		return momoDirectErrBadHandle
	}
	momoClientBridges.Lock()
	bridge := momoClientBridges.m[sd]
	momoClientBridges.Unlock()
	if bridge == nil {
		return 0
	}
	name := ""
	if laneName != nil {
		name = strings.ToLower(strings.TrimSpace(C.GoString(laneName)))
	}
	if name == "" || name == "*" {
		bridge.resetUpstream()
		return 0
	}
	if lane := bridge.lanes[name]; lane != nil {
		lane.reset()
	}
	return 0
}
