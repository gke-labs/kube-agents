package hermesbridge

import (
	"errors"
	"net"
	"syscall"
	"testing"
)

var errHeldAddrReleased = errors.New("the held address was already released or is listening")

// freeLoopbackAddr is a loopback address for a test that never starts a
// server there: a connection to it is refused. On Linux the test holds the
// address until it ends (held_addr_linux_test.go).
func freeLoopbackAddr(t *testing.T) string {
	t.Helper()
	return holdLoopbackAddr(t).addr
}

// The stand-in fails as an absent server does: a connection is refused with
// the errno the bridge retries on, the owner's listen answers at the same
// address, and it listens once.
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
}
