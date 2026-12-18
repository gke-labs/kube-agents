// Package busproxy is test infrastructure for publishes whose acks are lost:
// a TCP proxy between a client and an embedded nats-server that counts the
// task publishes it forwards and, on request, loses one publish's ack, puts
// an uncommitted twin ahead of a publish, holds acks back, or refuses
// connections; and the buses it sits in front of, one server or the three
// routed servers a default install runs (gke-labs#6284, gke-labs#8493).
//
// The lib tests and the worker-adapter tests both use it; nothing outside
// tests imports it.
package busproxy

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"net"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Wait bounds each wait a test makes for something the bus or a client does
// on its own: a disconnect noticed, a server started, a stream created.
// Reaching it is a failure, never a pass.
const Wait = 20 * time.Second

// poll paces the reads Await makes.
const poll = 20 * time.Millisecond

// replicatedBusSize is the bus a default install runs: three servers, and
// streams of three replicas. replicatedBusStarts is how many times a
// cluster is started before the test gives up on finding free route ports.
const (
	replicatedBusSize   = 3
	replicatedBusStarts = 3
)

// streamCreateAttempt bounds one call that creates TASKS; a replicated bus
// answers none until it has elected a meta leader.
const streamCreateAttempt = 2 * time.Second

// tasksInterestProbe is a concrete subject under TASKS's a2a.tasks.> wildcard,
// checked on every server's global account so a replicated bus does not return
// before the stream leader's subscription interest has crossed the routes.
const tasksInterestProbe = "a2a.tasks.probe"

// tasksStreamSubjects, tasksStreamMaxAge and tasksStreamDuplicates are the
// TASKS stream configuration CreateTasksStream provisions.
const (
	tasksStreamSubjects   = "a2a.tasks.>"
	tasksStreamMaxAge     = 72 * time.Hour
	tasksStreamDuplicates = 2 * time.Minute
)

// missSubjectFillA and missSubjectFillB are the dotless filler bytes
// rewriteMissedSubject writes across a matched publish subject's span so no
// stream, API, or non-root wildcard subscription matches and the server
// answers 503 No Responders.
const (
	missSubjectFillA    = '_'
	missSubjectFillB    = '0'
	protocolSpace       = ' '
	protocolTab         = '\t'
	protocolWhitespace  = " \t"
	protocolCRLF        = "\r\n"
	protocolPUB         = "PUB"
	protocolHPUB        = "HPUB"
	protocolPUBPrefix   = "PUB "
	protocolHPUBPrefix  = "HPUB "
	pubFieldsNoReply    = 3
	pubFieldsWithReply  = 4
	hpubFieldsNoReply   = 4
	hpubFieldsWithReply = 5
)

// DefaultAckLatency is how long a proxy with SlowAcks holds a publish ack
// when AckLatency is zero.
const DefaultAckLatency = 100 * time.Millisecond

// taskPublish opens every publish to a task subject as the client writes it:
// "PUB a2a.tasks." matches the HPUB a JetStream publish with a message id is.
var taskPublish = []byte("PUB a2a.tasks.")

// streamAck is in every publish ack TASKS sends: the ack names its stream.
var streamAck = []byte(`"stream":"` + lib.TasksStream + `"`)

// Proxy sits between a client and the bus, counts the task publishes the
// client sends, and on request loses one publish's ack, puts an uncommitted
// twin ahead of a publish, or refuses connections.
type Proxy struct {
	t        *testing.T
	ln       net.Listener
	upstream string
	// publish opens the publishes the proxy counts and ack is in each of
	// their acks: task publishes and TASKS unless StartWatching says
	// otherwise.
	publish, ack []byte

	// LoseAt, when not zero, is which task publish, counted from the first
	// one through the proxy, loses its ack: the publish is forwarded,
	// everything the server sends on that connection from then on is held
	// back, and once the server's ack has come back (so the stream holds
	// the message) Cut runs and the connection is dropped, as an expired
	// grant drops it. The stream stored the message and the publisher never
	// hears so: gke-labs#6284.
	LoseAt atomic.Int64
	// Cut, when set, runs before the connection the ack was lost on is
	// dropped. Set it before the publish it is for.
	Cut func()
	// TwinNext makes the proxy write a copy of the next task publish, under
	// another reply subject, directly ahead of it: on a replicated stream
	// the copy is proposed and not yet committed when the publish itself
	// arrives, as when a publish taken into the reconnect buffer is flushed
	// and a resend follows it at once.
	TwinNext atomic.Bool
	// SwallowAcks makes the proxy drop every publish ack the server sends
	// and keep the connection: a publish the stream never answers.
	SwallowAcks atomic.Bool
	// Shut makes the proxy close every connection it accepts at once.
	Shut atomic.Bool
	// SlowAcks makes the proxy hold each publish ack back for AckLatency
	// (DefaultAckLatency when zero) before it forwards it: a bus that takes
	// a while to answer.
	SlowAcks   atomic.Bool
	AckLatency time.Duration
	// DropOnceOn, when set, makes the proxy drop the client connection the
	// first time a client chunk contains these bytes, holding back the
	// server's reply on that connection. Set it before the client dials.
	DropOnceOn []byte
	// DroppedOnce is 1 once DropOnceOn has dropped a connection; storing 0
	// arms it again.
	DroppedOnce atomic.Int64
	// MissOnceOn, when set, makes the proxy overwrite the subject in place
	// with a dotless single-token filler on the first client PUB or HPUB
	// whose subject matches these bytes (a subject substring or full
	// subject, or a "PUB "/"HPUB "-prefixed subject prefix), so no stream,
	// API, or non-root wildcard subscription matches and the server answers
	// that request with 503 No Responders while keeping the connection up.
	// Set it before the client dials.
	MissOnceOn []byte
	// MissedOnce is 1 once MissOnceOn has rewritten a publish subject;
	// storing 0 arms it again.
	MissedOnce atomic.Int64

	// Pubs counts the watched publishes clients sent, Lost the acks lost,
	// Twinned the twins written, and NoResponders the 503 answers the
	// server sent back.
	Pubs, Lost, Twinned, NoResponders atomic.Int64

	mu    sync.Mutex
	conns []net.Conn
}

// Start starts the proxy in front of the server at busURL and returns it with
// the URL a client dials. It counts, loses and twins task publishes.
func Start(t *testing.T, busURL string) (*Proxy, string) {
	t.Helper()
	return start(t, busURL, taskPublish, streamAck)
}

// StartWatching is Start for the publishes to subjects under prefix (such as
// "a2a.stop.") that stream acks, in place of task publishes.
func StartWatching(t *testing.T, busURL, prefix, stream string) (*Proxy, string) {
	t.Helper()
	return start(t, busURL, []byte("PUB "+prefix), []byte(`"stream":"`+stream+`"`))
}

func start(t *testing.T, busURL string, publish, ack []byte) (*Proxy, string) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("proxy listen: %v", err)
	}
	p := &Proxy{t: t, ln: ln, upstream: strings.TrimPrefix(busURL, "nats://"), publish: publish, ack: ack}
	t.Cleanup(func() {
		_ = ln.Close()
		p.DropAll()
	})
	go p.accept()
	return p, "nats://" + ln.Addr().String()
}

// DropAll closes every connection through the proxy.
func (p *Proxy) DropAll() {
	p.mu.Lock()
	defer p.mu.Unlock()
	for _, c := range p.conns {
		_ = c.Close()
	}
	p.conns = nil
}

func (p *Proxy) ackLatency() time.Duration {
	if p.AckLatency > 0 {
		return p.AckLatency
	}
	return DefaultAckLatency
}

func (p *Proxy) accept() {
	for {
		cl, err := p.ln.Accept()
		if err != nil {
			return
		}
		if p.Shut.Load() {
			_ = cl.Close()
			continue
		}
		up, err := net.Dial("tcp", p.upstream)
		if err != nil {
			_ = cl.Close()
			continue
		}
		p.mu.Lock()
		p.conns = append(p.conns, cl, up)
		p.mu.Unlock()
		go p.pipe(cl, up)
	}
}

// pipe forwards one client connection both ways until either side ends.
func (p *Proxy) pipe(cl, up net.Conn) {
	var holding atomic.Bool
	acked := make(chan struct{})
	go func() { // server -> client
		var ackOnce sync.Once
		buf := make([]byte, 64<<10)
		for {
			n, err := up.Read(buf)
			if n > 0 {
				if holding.Load() {
					// The publish ack names its stream; nothing else the
					// server sends this connection after the publish does.
					if bytes.Contains(buf[:n], p.ack) {
						ackOnce.Do(func() { close(acked) })
					}
				} else {
					if p.SwallowAcks.Load() && bytes.Contains(buf[:n], p.ack) {
						continue
					}
					p.NoResponders.Add(int64(bytes.Count(buf[:n], []byte("NATS/1.0 503"))))
					if p.SlowAcks.Load() && bytes.Contains(buf[:n], p.ack) {
						time.Sleep(p.ackLatency())
					}
					_, _ = cl.Write(buf[:n])
				}
			}
			if err != nil {
				_ = cl.Close()
				return
			}
		}
	}()
	buf := make([]byte, 64<<10)
	for { // client -> server
		n, err := cl.Read(buf)
		if n > 0 {
			chunk := buf[:n]
			if k := int64(bytes.Count(chunk, p.publish)); k > 0 {
				after := p.Pubs.Add(k)
				if p.TwinNext.CompareAndSwap(true, false) {
					chunk = p.withTwin(chunk)
				}
				if at := p.LoseAt.Load(); at > after-k && at <= after {
					holding.Store(true)
					go func() {
						select {
						case <-acked:
						case <-time.After(Wait):
							p.t.Error("proxy: the server never acked the publish it was sent")
						}
						p.Lost.Add(1)
						if p.Cut != nil {
							p.Cut()
						}
						_ = cl.Close()
						_ = up.Close()
					}()
				}
			}
			if len(p.MissOnceOn) > 0 {
				if subjStart, subjEnd, ok := p.findMissedPublishSubject(chunk); ok && p.MissedOnce.CompareAndSwap(0, 1) {
					chunk = rewriteMissedSubject(chunk, subjStart, subjEnd)
				}
			}
			_, _ = up.Write(chunk)
			if len(p.DropOnceOn) > 0 && bytes.Contains(chunk, p.DropOnceOn) && p.DroppedOnce.CompareAndSwap(0, 1) {
				holding.Store(true)
				_ = cl.Close()
				_ = up.Close()
				return
			}
		}
		if err != nil {
			_ = up.Close()
			return
		}
	}
}

// withTwin returns chunk with a copy of its first task publish written
// directly ahead of that publish. The copy differs in the last byte of its
// reply subject alone, so it carries the same message id and its answer
// reaches no request.
func (p *Proxy) withTwin(chunk []byte) []byte {
	start := bytes.Index(chunk, p.publish)
	if start > 0 && chunk[start-1] == 'H' { // #nosec G602 -- start > 0 is checked first
		start--
	}
	lineEnd := bytes.Index(chunk[start:], []byte("\r\n"))
	if lineEnd < 0 {
		p.t.Error("proxy: the publish's control line is not whole in one read")
		return chunk
	}
	// HPUB <subject> <reply> <header bytes> <total bytes>
	fields := strings.Fields(string(chunk[start : start+lineEnd]))
	if len(fields) != 5 {
		p.t.Errorf("proxy: publish control line %q, want HPUB with a reply subject", chunk[start:start+lineEnd])
		return chunk
	}
	total, err := strconv.Atoi(fields[4])
	end := start + lineEnd + len("\r\n") + total + len("\r\n")
	if err != nil || end > len(chunk) {
		p.t.Errorf("proxy: the publish (%s bytes) is not whole in one read of %d", fields[4], len(chunk))
		return chunk
	}
	twin := bytes.Clone(chunk[start:end])
	last := len("HPUB ") + len(fields[1]) + len(" ") + len(fields[2]) - 1
	if twin[last] == 'A' {
		twin[last] = 'B'
	} else {
		twin[last] = 'A'
	}
	p.Twinned.Add(1)
	out := make([]byte, 0, len(chunk)+len(twin))
	out = append(out, chunk[:start]...)
	out = append(out, twin...)
	return append(out, chunk[start:]...)
}

type publishToken struct {
	raw   []byte
	start int
	end   int
}

// findMissedPublishSubject scans client protocol frames in chunk for the first
// PUB or HPUB control line whose subject matches p.MissOnceOn and reports that
// subject's [start, end) byte span in chunk. Non-publish commands and publish
// payloads are skipped so SUB lines and message bodies cannot match.
func (p *Proxy) findMissedPublishSubject(chunk []byte) (int, int, bool) {
	for pos := 0; pos < len(chunk); {
		lineEnd := bytes.Index(chunk[pos:], []byte(protocolCRLF))
		if lineEnd < 0 {
			break
		}
		line := chunk[pos : pos+lineEnd]
		nextPos := pos + lineEnd + len(protocolCRLF)
		if subject, subjStart, subjEnd, payloadBytes, isHPUB, ok := parsePublishLine(line); ok {
			if matchesMissOnce(subject, p.MissOnceOn, isHPUB) {
				return pos + subjStart, pos + subjEnd, true
			}
			if len(chunk)-nextPos < len(protocolCRLF) || payloadBytes > len(chunk)-nextPos-len(protocolCRLF) {
				break
			}
			nextPos += payloadBytes + len(protocolCRLF)
		}
		pos = nextPos
	}
	return -1, -1, false
}

func parsePublishLine(line []byte) (subject []byte, subjStart, subjEnd, payloadBytes int, isHPUB, ok bool) {
	if !bytes.HasPrefix(line, []byte(protocolPUB)) && !bytes.HasPrefix(line, []byte(protocolHPUB)) {
		return nil, 0, 0, 0, false, false
	}
	tokens := make([]publishToken, 0, hpubFieldsWithReply+1)
	for i := 0; i < len(line) && len(tokens) <= hpubFieldsWithReply; {
		for i < len(line) && (line[i] == protocolSpace || line[i] == protocolTab) {
			i++
		}
		if i >= len(line) {
			break
		}
		start := i
		for i < len(line) && line[i] != protocolSpace && line[i] != protocolTab {
			i++
		}
		tokens = append(tokens, publishToken{raw: line[start:i], start: start, end: i})
	}
	n := len(tokens)
	if n < pubFieldsNoReply || n > hpubFieldsWithReply {
		return nil, 0, 0, 0, false, false
	}
	switch string(tokens[0].raw) {
	case protocolPUB:
		if n != pubFieldsNoReply && n != pubFieldsWithReply {
			return nil, 0, 0, 0, false, false
		}
	case protocolHPUB:
		if n != hpubFieldsNoReply && n != hpubFieldsWithReply {
			return nil, 0, 0, 0, false, false
		}
		isHPUB = true
	default:
		return nil, 0, 0, 0, false, false
	}
	total, err := strconv.Atoi(string(tokens[n-1].raw))
	if err != nil || total < 0 {
		return nil, 0, 0, 0, false, false
	}
	if isHPUB {
		hdr, err := strconv.Atoi(string(tokens[n-2].raw))
		if err != nil || hdr < 0 || hdr > total {
			return nil, 0, 0, 0, false, false
		}
	}
	return tokens[1].raw, tokens[1].start, tokens[1].end, total, isHPUB, true
}

func matchesMissOnce(subject, pattern []byte, isHPUB bool) bool {
	if bytes.HasPrefix(pattern, []byte(protocolHPUBPrefix)) {
		if !isHPUB {
			return false
		}
		return matchPrefixedSubject(subject, pattern[len(protocolHPUBPrefix):])
	}
	if bytes.HasPrefix(pattern, []byte(protocolPUBPrefix)) {
		return matchPrefixedSubject(subject, pattern[len(protocolPUBPrefix):])
	}
	return bytes.Contains(subject, pattern)
}

func matchPrefixedSubject(subject, rest []byte) bool {
	trimmed := bytes.TrimRight(rest, protocolWhitespace)
	if len(trimmed) < len(rest) {
		return len(trimmed) > 0 && bytes.Equal(subject, trimmed)
	}
	return bytes.HasPrefix(subject, rest)
}

func rewriteMissedSubject(chunk []byte, start, end int) []byte {
	if start < 0 || end <= start || end > len(chunk) {
		return chunk
	}
	out := bytes.Clone(chunk)
	span := out[start:end]
	fill := byte(missSubjectFillA)
	if bytes.Count(span, []byte{missSubjectFillA}) == len(span) {
		fill = missSubjectFillB
	}
	for i := range span {
		span[i] = fill
	}
	return out
}

// StartBareBus starts one JetStream server with no stream on it and returns
// its URL.
func StartBareBus(t *testing.T) string {
	t.Helper()
	s, err := server.NewServer(&server.Options{
		Host: "127.0.0.1", Port: -1, JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
	})
	if err != nil {
		t.Fatalf("new server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(Wait) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(func() {
		s.Shutdown()
		s.WaitForShutdown()
	})
	return s.ClientURL()
}

// StartBus is StartBareBus with the TASKS stream on it.
func StartBus(t *testing.T) string {
	t.Helper()
	busURL := StartBareBus(t)
	CreateTasksStream(t, busURL, 1)
	return busURL
}

// CreateTasksStream creates TASKS with replicas, retrying until the bus has
// a leader to create it and, on a replicated stream, TASKS has elected its
// stream leader.
func CreateTasksStream(t *testing.T, busURL string, replicas int) {
	t.Helper()
	nc, err := nats.Connect(busURL)
	if err != nil {
		t.Fatalf("provision connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("provision jetstream: %v", err)
	}
	// Poll Stream first and only CreateStream on ErrStreamNotFound: a retry
	// after a timed-out create must not send UpdateStream while TASKS is
	// still electing its stream leader, because nats-server marks a
	// leaderless update responded without replying and stalls out the call's
	// deadline.
	Await(t, fmt.Sprintf("TASKS with %d replicas", replicas), func() bool {
		ctx, cancel := context.WithTimeout(context.Background(), streamCreateAttempt)
		defer cancel()
		stream, err := js.Stream(ctx, lib.TasksStream)
		if errors.Is(err, jetstream.ErrStreamNotFound) {
			stream, err = js.CreateStream(ctx, jetstream.StreamConfig{
				Name:       lib.TasksStream,
				Subjects:   []string{tasksStreamSubjects},
				Retention:  jetstream.LimitsPolicy,
				MaxAge:     tasksStreamMaxAge,
				Duplicates: tasksStreamDuplicates,
				Replicas:   replicas,
			})
		}
		if err != nil {
			return false
		}
		if replicas > 1 {
			info := stream.CachedInfo()
			return info != nil && info.Cluster != nil && info.Cluster.Leader != ""
		}
		return true
	})
}

// StartReplicatedBus starts the bus a default install runs, three routed
// JetStream servers with TASKS on three replicas, and returns the URL of
// one of them.
func StartReplicatedBus(t *testing.T) string {
	t.Helper()
	return StartReplicatedBusServers(t)[0].ClientURL()
}

// StartReplicatedBusServers is StartReplicatedBus returning the servers, for
// a test that takes one of them down. Each has its own client URL, which it
// does not advertise to its clients.
func StartReplicatedBusServers(t *testing.T) []*server.Server {
	t.Helper()
	for attempt := 1; ; attempt++ {
		servers, ok := tryStartReplicatedBus(t)
		if ok {
			CreateTasksStream(t, servers[0].ClientURL(), replicatedBusSize)
			Await(t, "TASKS interest on every server", func() bool {
				for _, s := range servers {
					if ga := s.GlobalAccount(); ga == nil || !ga.SubscriptionInterest(tasksInterestProbe) {
						return false
					}
				}
				return true
			})
			return servers
		}
		for _, s := range servers {
			s.Shutdown()
			s.WaitForShutdown()
		}
		if attempt == replicatedBusStarts {
			t.Fatalf("each of %d clusters had a server that was not ready or not routed", replicatedBusStarts)
		}
	}
}

// tryStartReplicatedBus starts one cluster; ok is false when a server lost
// its route port to another socket and the cluster has to start again.
func tryStartReplicatedBus(t *testing.T) (servers []*server.Server, ok bool) {
	t.Helper()
	ports := make([]int, replicatedBusSize)
	var routes []*url.URL
	for i := range ports {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatalf("pick a route port: %v", err)
		}
		ports[i] = ln.Addr().(*net.TCPAddr).Port
		_ = ln.Close()
		routes = append(routes, &url.URL{Scheme: "nats-route", Host: fmt.Sprintf("127.0.0.1:%d", ports[i])})
	}
	for i := range ports {
		opts := &server.Options{
			ServerName: fmt.Sprintf("n%d", i), Host: "127.0.0.1", Port: -1,
			JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
			// NoAdvertise keeps the other servers' URLs from the client, so
			// every reconnect goes through the proxy it first dialed.
			Cluster: server.ClusterOpts{Name: "resend", Host: "127.0.0.1", Port: ports[i], NoAdvertise: true},
			Routes:  routes,
		}
		// One route per peer, so NumRoutes counts peers.
		opts.Cluster.PoolSize = -1
		s, err := server.NewServer(opts)
		if err != nil {
			t.Fatalf("new server: %v", err)
		}
		go s.Start()
		t.Cleanup(func() {
			s.Shutdown()
			s.WaitForShutdown()
		})
		servers = append(servers, s)
	}
	for _, s := range servers {
		if !s.ReadyForConnections(Wait) {
			return servers, false
		}
	}
	// Routed, and with a JetStream meta leader: a stream create sent before
	// there is one gets no answer and waits out its deadline.
	led := func() bool {
		leader := false
		for _, s := range servers {
			if s.NumRoutes() < replicatedBusSize-1 {
				return false
			}
			leader = leader || s.JetStreamIsLeader()
		}
		return leader
	}
	return servers, until(Wait, led)
}

// Await fails the test unless ready comes true within Wait.
func Await(t *testing.T, what string, ready func() bool) {
	t.Helper()
	if !until(Wait, ready) {
		t.Fatalf("waiting for %s: not within %s", what, Wait)
	}
}

// until polls ready until it reports true or within has passed.
func until(within time.Duration, ready func() bool) bool {
	deadline := time.Now().Add(within)
	for {
		if ready() {
			return true
		}
		if time.Now().After(deadline) {
			return false
		}
		time.Sleep(poll)
	}
}
