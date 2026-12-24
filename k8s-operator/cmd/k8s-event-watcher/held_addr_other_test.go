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

//go:build !linux

package main

import (
	"net"
	"sync"
	"testing"
)

// heldAddrIsExclusive says no other socket can be given a held address. Not
// here: the port is free between the close and the owner's listen.
const heldAddrIsExclusive = false

// heldAddr is a loopback address nothing listens on until its owner does: the
// port of a listener that was opened and closed. A connection to it is
// refused, as one to an absent server is.
//
// This is the form for kernels other than Linux. It does not hold the port:
// another process can be given it between the close and the owner's listen.
// held_addr_linux_test.go holds it with a bound socket that does not listen,
// which is where the continuous-integration runners need it; other kernels do
// not answer a connection to such a socket, so it would time out and not be
// refused.
type heldAddr struct {
	addr string

	mu       sync.Mutex
	released bool
}

// holdLoopbackAddr picks a heldAddr and releases it when the test ends.
func holdLoopbackAddr(t *testing.T) *heldAddr {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	h := &heldAddr{addr: ln.Addr().String()}
	if err := ln.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}
	t.Cleanup(h.release)
	return h
}

// listen starts listening on the address. The caller owns the listener. It
// fails once the address is released, and when another process took the port.
func (h *heldAddr) listen() (net.Listener, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.released {
		return nil, errHeldAddrReleased
	}
	ln, err := net.Listen("tcp", h.addr)
	if err != nil {
		return nil, err
	}
	h.released = true
	return ln, nil
}

func (h *heldAddr) release() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.released = true
}
