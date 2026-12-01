package hermesbridge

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
)

var errHeldAddrReleased = errors.New("the held address was already released or is listening")

// heldAddr is a loopback address the test owns for as long as it runs and
// nothing listens on: a TCP socket bound to a kernel-picked port and never
// put in the listening state. A connection to it is refused, as one to an
// absent server is, and no other socket can take the port, in this test
// binary or another: the socket is bound without SO_REUSEADDR, so the kernel
// neither hands the port to a bind of port 0 nor allows a bind that names it.
// A port read from a listener that was then closed has neither property: the
// next test server to start anywhere on the machine can be given it.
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

// freeLoopbackAddr is a held loopback address for a test that never starts a
// server there: every connection to it is refused until the test ends.
func freeLoopbackAddr(t *testing.T) string {
	t.Helper()
	return holdLoopbackAddr(t).addr
}

// listen starts listening on the held socket itself, so the address goes
// from refusing to accepting with no moment at which it is unbound. The
// caller owns the listener. It fails once the address is released.
func (h *heldAddr) listen() (net.Listener, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.fd == heldAddrReleased {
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

// The stand-in fails as an absent server does and cannot be served by
// anything else: a connection is refused with the errno the bridge retries
// on, a second bind of the address fails, and the owner's listen answers.
func TestHeldAddrRefusesUntilItsOwnerListens(t *testing.T) {
	h := holdLoopbackAddr(t)
	if c, err := net.Dial("tcp", h.addr); !errors.Is(err, syscall.ECONNREFUSED) {
		if err == nil {
			_ = c.Close()
		}
		t.Fatalf("dial of a held address = %v, want ECONNREFUSED", err)
	}
	if ln, err := net.Listen("tcp", h.addr); !errors.Is(err, syscall.EADDRINUSE) {
		if err == nil {
			_ = ln.Close()
		}
		t.Fatalf("a second listener on a held address = %v, want EADDRINUSE", err)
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
