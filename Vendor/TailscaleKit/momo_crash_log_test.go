// Copyright (c) MoMo Agent contributors. SPDX-License-Identifier: BSD-3-Clause
package main

import (
	"encoding/binary"
	"net/netip"
	"os"
	"path/filepath"
	"runtime/debug"
	"testing"
	"time"

	wgconn "github.com/tailscale/wireguard-go/conn"
	"github.com/tailscale/wireguard-go/device"
	"github.com/tailscale/wireguard-go/tun/tuntest"
	"tailscale.com/net/tstun"
	"tailscale.com/types/key"
	"tailscale.com/util/eventbus"
	"tailscale.com/util/usermetric"
)

func TestMoMoCrashLogPathConfiguresPrivateOutputFile(t *testing.T) {
	t.Cleanup(func() {
		_ = debug.SetCrashOutput(nil, debug.CrashOptions{})
	})

	if err := setMoMoCrashLogPath("   "); err == nil {
		t.Fatal("expected empty crash log path to fail")
	}

	path := filepath.Join(t.TempDir(), "tailscale-go-crash.log")
	if err := setMoMoCrashLogPath(path); err != nil {
		t.Fatalf("setMoMoCrashLogPath failed: %v", err)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("expected crash log file to be created: %v", err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("expected 0600 permissions on crash log file, got %o", perm)
	}
	// Re-registering the same path (e.g. after node restart) must succeed cleanly.
	if err := setMoMoCrashLogPath(path); err != nil {
		t.Fatalf("second setMoMoCrashLogPath failed: %v", err)
	}
}

// Regression test for the iOS TestFlight SIGABRT crash (`panic("ipnlocal: watchdog timeout")`):
// In tailscale.com v1.104.1, iOS set device.WithPreallocatedBuffersPerPool(64) (a blocking WaitPool),
// causing >64 outbound packets to an unreachable peer to stall RoutineReadFromTUN and hold tstun's
// outboundMu until ipnlocal's watchdog panicked. tailscale.com v1.106.6 replaces WaitPool with
// non-blocking WithQueueStagedGlobalLimit(64) and an independent tstun injection queue.
func TestIOSWireGuardStagedQueueLimitDoesNotDeadlockTstunInjection(t *testing.T) {
	opts := []device.Option{
		device.WithQueueStagedSize(64),
		device.WithQueueOutboundSize(64),
		device.WithQueueInboundSize(64),
		device.WithQueueHandshakeSize(64),
		device.WithQueueStagedGlobalLimit(64),
	}
	chTUN := tuntest.NewChannelTUN()
	bus := eventbus.New()
	defer bus.Close()
	wrapped := tstun.Wrap(t.Logf, chTUN.TUN(), new(usermetric.Registry), bus)
	defer wrapped.Close()
	wrapped.Start()

	dev := device.NewDevice(wrapped, wgconn.NewDefaultBind(), device.NewLogger(device.LogLevelSilent, ""), opts...)
	defer dev.Close()

	priv := key.NewNode()
	peer := key.NewNode()
	cfg := "private_key=" + priv.UntypedHexString() + "\n" +
		"public_key=" + peer.Public().UntypedHexString() + "\n" +
		"endpoint=127.0.0.1:1\n" +
		"allowed_ip=100.64.0.2/32\n"
	if err := dev.IpcSet(cfg); err != nil {
		t.Fatalf("IpcSet: %v", err)
	}
	if err := dev.Up(); err != nil {
		t.Fatalf("Up: %v", err)
	}

	pkt := make([]byte, 40)
	pkt[0] = 0x45
	binary.BigEndian.PutUint16(pkt[2:4], uint16(len(pkt)))
	pkt[8] = 64
	pkt[9] = 17 // UDP
	src := netip.MustParseAddr("100.64.0.1").As4()
	dst := netip.MustParseAddr("100.64.0.2").As4()
	copy(pkt[12:16], src[:])
	copy(pkt[16:20], dst[:])
	var sum uint32
	for i := 0; i < 20; i += 2 {
		sum += uint32(binary.BigEndian.Uint16(pkt[i : i+2]))
	}
	for sum > 0xffff {
		sum = (sum & 0xffff) + (sum >> 16)
	}
	binary.BigEndian.PutUint16(pkt[10:12], ^uint16(sum))

	done := make(chan struct{})
	go func() {
		defer close(done)
		for i := 0; i < 128; i++ {
			_ = wrapped.InjectOutbound(pkt)
		}
	}()

	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("InjectOutbound deadlocked after exceeding 64 staged packets to an unreachable peer")
	}
}
