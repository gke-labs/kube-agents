// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//go:build linux

package main

import (
	"errors"
	"net"
	"os"
	"sync"
	"syscall"
	"testing"
)

const (
	// heldAddrReleased is heldAddr.fd once listen or the test's cleanup took
	// the socket.
	heldAddrReleased = -1
	// heldAddrName names the socket's file to the net package; nothing reads it.
	heldAddrName = "held-loopback-addr"
	// heldAddrIsExclusive says no other socket can be given a held address,
	// so its owner's listen cannot find the port taken.
	heldAddrIsExclusive = true
)

// heldAddr is a loopback address the test owns for as long as it runs and
// nothing listens on: a TCP socket bound to a kernel-picked port and never
// put in the listening state. On Linux a connection to it is refused, as one
// to an absent server is, and no other socket can take the port, in this test
// binary or another: the socket is bound without SO_REUSEADDR, so the kernel
// neither hands the port to a bind of port 0 nor allows a bind that names it.
// A port read from a listener that was then closed has neither property: the
// next bind of port 0 in the same test or anywhere on the machine can be given
// the exact same ephemeral port immediately.
//
// Linux only. Other kernels do not answer a connection to a bound socket that
// does not listen, so it times out there and is not refused; held_addr_other_test.go
// has their form.
type heldAddr struct {
	addr string

	mu sync.Mutex
	fd int
}

// holdLoopbackAddr binds a heldAddr and releases it when the test ends.
func holdLoopbackAddr(t *testing.T) *heldAddr {
	t.Helper()
	// Under ForkLock, as the standard library opens a socket: a subprocess
	// another goroutine starts between the two calls would inherit the bound
	// socket and keep the port after this test releases it.
	syscall.ForkLock.RLock()
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_STREAM, 0)
	if err == nil {
		syscall.CloseOnExec(fd)
	}
	syscall.ForkLock.RUnlock()
	if err != nil {
		t.Fatalf("socket: %v", err)
	}
	h := &heldAddr{fd: fd}
	t.Cleanup(h.release)
	if err := syscall.Bind(fd, &syscall.SockaddrInet4{Addr: [4]byte{127, 0, 0, 1}}); err != nil {
		t.Fatalf("bind: %v", err)
	}
	sa, err := syscall.Getsockname(fd)
	if err != nil {
		t.Fatalf("getsockname: %v", err)
	}
	in4, ok := sa.(*syscall.SockaddrInet4)
	if !ok {
		t.Fatalf("getsockname = %T, want an IPv4 address", sa)
	}
	h.addr = (&net.TCPAddr{IP: net.IP(in4.Addr[:]), Port: in4.Port}).String()
	return h
}

// listen starts listening on the held socket itself, so the address goes
// from refusing to accepting with no moment at which it is unbound. The
// caller owns the listener. It fails once the address is released.
func (h *heldAddr) listen() (net.Listener, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.fd < 0 {
		return nil, errHeldAddrReleased
	}
	if err := syscall.Listen(h.fd, syscall.SOMAXCONN); err != nil {
		return nil, err
	}
	// FileListener serves a duplicate of the descriptor; f.Close closes ours.
	f := os.NewFile(uintptr(h.fd), heldAddrName)
	h.fd = heldAddrReleased
	defer f.Close()
	return net.FileListener(f)
}

func (h *heldAddr) release() {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.fd != heldAddrReleased {
		_ = syscall.Close(h.fd)
		h.fd = heldAddrReleased
	}
}

// On Linux no other socket can be given the held address: neither an explicit
// bind of that port nor a sequence of ephemeral port-0 binds (the exact reuse
// pattern that broke TestRealMain_HoldsTheInformersUntilTheGatewayWaitEnds) can
// collide with a held address, and repeated holdLoopbackAddr calls stay distinct.
func TestHeldAddrCannotBeBoundByAnother(t *testing.T) {
	const heldCount = 16
	held := make(map[string]*heldAddr, heldCount)
	for range heldCount {
		h := holdLoopbackAddr(t)
		if _, dup := held[h.addr]; dup {
			t.Fatalf("holdLoopbackAddr returned duplicate address %s", h.addr)
		}
		held[h.addr] = h
		if ln, err := net.Listen("tcp", h.addr); !errors.Is(err, syscall.EADDRINUSE) {
			if err == nil {
				_ = ln.Close()
			}
			t.Fatalf("a second listener on a held address %s = %v, want EADDRINUSE", h.addr, err)
		}
	}
	// Ephemeral binds must never reuse any held port.
	for range 64 {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatalf("ephemeral listen: %v", err)
		}
		addr := ln.Addr().String()
		_ = ln.Close()
		if _, collision := held[addr]; collision {
			t.Fatalf("ephemeral port-0 bind reused held address %s", addr)
		}
	}

	// Releasing a held address must close its OS socket descriptor, not only
	// mark it released in memory. Checking Getsockname on the closed fd proves
	// the kernel released the socket without racing another process to rebind
	// the freed port.
	released := holdLoopbackAddr(t)
	fd := released.fd
	released.release()
	if sa, err := syscall.Getsockname(fd); err == nil {
		if in4, ok := sa.(*syscall.SockaddrInet4); ok {
			if got := (&net.TCPAddr{IP: net.IP(in4.Addr[:]), Port: in4.Port}).String(); got == released.addr {
				t.Fatalf("release did not close fd %d: still bound to %s", fd, got)
			}
		}
	}
}
