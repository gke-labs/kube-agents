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

package main

import (
	"errors"
	"net"
	"syscall"
	"testing"
)

var errHeldAddrReleased = errors.New("the held address was already released or is listening")

// The stand-in fails as an absent gateway does: a connection is refused with
// ECONNREFUSED, the owner's listen answers at the same address, and it listens
// at most once (and never after release).
func TestHeldAddrRefusesUntilItsOwnerListens(t *testing.T) {
	h := holdLoopbackAddr(t)
	if c, err := net.Dial("tcp", h.addr); !errors.Is(err, syscall.ECONNREFUSED) {
		if err == nil {
			_ = c.Close()
		}
		t.Fatalf("dial of a held address = %v, want ECONNREFUSED", err)
	}
	ln, err := h.listen()
	if err != nil {
		t.Fatalf("listen on the held address: %v", err)
	}
	defer ln.Close()
	if got := ln.Addr().String(); got != h.addr {
		t.Fatalf("listening on %s, want the held %s", got, h.addr)
	}
	c, err := net.Dial("tcp", h.addr)
	if err != nil {
		t.Fatalf("dial once the owner listens: %v", err)
	}
	_ = c.Close()
	if _, err := h.listen(); !errors.Is(err, errHeldAddrReleased) {
		t.Fatalf("second listen = %v, want errHeldAddrReleased", err)
	}

	released := holdLoopbackAddr(t)
	released.release()
	released.release() // idempotent
	if _, err := released.listen(); !errors.Is(err, errHeldAddrReleased) {
		t.Fatalf("listen after release = %v, want errHeldAddrReleased", err)
	}
}
