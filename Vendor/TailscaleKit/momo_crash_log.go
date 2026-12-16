// Copyright (c) MoMo Agent contributors. SPDX-License-Identifier: BSD-3-Clause
package main

import "C"
import (
	"errors"
	"os"
	"runtime/debug"
	"strings"
	"sync"
	"syscall"
)

var momoCrashLogMu sync.Mutex

func setMoMoCrashLogPath(path string) error {
	trimmed := strings.TrimSpace(path)
	if trimmed == "" {
		return errors.New("empty crash log path")
	}
	momoCrashLogMu.Lock()
	defer momoCrashLogMu.Unlock()

	f, err := os.OpenFile(trimmed, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o600)
	if err != nil {
		return err
	}
	// debug.SetCrashOutput duplicates the file descriptor inside the Go runtime,
	// so closing f immediately after registration avoids leaking an extra Go *os.File FD.
	err = debug.SetCrashOutput(f, debug.CrashOptions{})
	_ = f.Close()
	return err
}

// TsnetMoMoSetCrashLogPath directs fatal Go runtime crashes and unrecovered panics to a
// private 0600 file so iOS/macOS builds capture stack traces even when stderr is discarded.
//
//export TsnetMoMoSetCrashLogPath
func TsnetMoMoSetCrashLogPath(path *C.char) C.int {
	if path == nil {
		return C.int(syscall.EINVAL)
	}
	trimmed := strings.TrimSpace(C.GoString(path))
	if trimmed == "" {
		return C.int(syscall.EINVAL)
	}
	if err := setMoMoCrashLogPath(trimmed); err != nil {
		return -1
	}
	return 0
}
