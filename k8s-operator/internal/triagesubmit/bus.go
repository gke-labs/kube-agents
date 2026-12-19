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

package triagesubmit

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"
)

// The trigger subjects (lib.TriggerSubmitSubject, lib.TriggerReplySubject).
// The reply namespace is the gateway's own, not the caller's _INBOX: the
// triage-watchers principal may subscribe a2a.trigger.reply.<source>.> and
// nothing else.
func submitSubject(source string) string { return "a2a.trigger." + source + ".submit" }
func replySubject(source, id string) string {
	return "a2a.trigger.reply." + source + "." + id
}

// tokenMax bounds the projected token read; a ServiceAccount token is a few
// KiB.
const tokenMax = 64 * 1024

// Bus is the NATS Requester: one connection per process, opened on first use,
// authenticated with the projected token read from its file at each connect
// (the kubelet rotates it). The token is never logged or kept beyond the
// connect.
type Bus struct {
	cfg  Config
	name string

	mu sync.Mutex
	nc *nats.Conn
}

// NewBus returns a Bus for cfg; name is the connection's name on the server.
func NewBus(cfg Config, name string) *Bus { return &Bus{cfg: cfg, name: name} }

func (b *Bus) conn() (*nats.Conn, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.nc != nil && !b.nc.IsClosed() {
		return b.nc, nil
	}
	nc, err := nats.Connect(b.cfg.NATSURL,
		nats.Name(b.name),
		nats.RootCAs(b.cfg.CAFile),
		nats.TokenHandler(func() string { return readToken(b.cfg.TokenFile) }),
		nats.MaxReconnects(-1),
	)
	if err != nil {
		return nil, fmt.Errorf("triagesubmit: connect to the bus: %w", err)
	}
	b.nc = nc
	return nc, nil
}

// readToken returns the token file's content, trimmed, or "" when it cannot be
// read: the server then refuses the connect, which is the error the caller
// sees. The path is the operator's projected volume, never a request's input.
func readToken(path string) string {
	f, err := os.Open(path) // #nosec G304 -- the operator-rendered A2A_BUS_TOKEN_FILE path
	if err != nil {
		return ""
	}
	defer func() { _ = f.Close() }()
	buf := make([]byte, tokenMax)
	n, _ := f.Read(buf)
	return strings.TrimSpace(string(buf[:n]))
}

// Request publishes data on source's submit subject with a fresh reply subject
// in source's reply namespace, and waits for the answer until ctx ends.
func (b *Bus) Request(ctx context.Context, source string, data []byte) ([]byte, error) {
	nc, err := b.conn()
	if err != nil {
		return nil, err
	}
	reply := replySubject(source, nuid.Next())
	sub, err := nc.SubscribeSync(reply)
	if err != nil {
		return nil, fmt.Errorf("triagesubmit: subscribe for the reply: %w", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	if err := nc.PublishRequest(submitSubject(source), reply, data); err != nil {
		return nil, fmt.Errorf("triagesubmit: publish: %w", err)
	}
	msg, err := sub.NextMsgWithContext(ctx)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			return nil, fmt.Errorf("triagesubmit: no reply before the deadline: %w", err)
		}
		return nil, fmt.Errorf("triagesubmit: reply: %w", err)
	}
	return msg.Data, nil
}

// Close closes the connection, if open.
func (b *Bus) Close() {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.nc != nil {
		b.nc.Close()
		b.nc = nil
	}
}
