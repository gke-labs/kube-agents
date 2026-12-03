package workeradapter

// The session's tool-call capture: instrumentation for the evals, never
// published. The front door's activity part carries no arguments (the
// bridge's shape), so an eval that grades what a tool was called with reads
// the arguments here instead: every tool call a session pod's harness makes,
// whichever harness it is, as the driver decodes it (EventActivity), scrubbed
// and capped, held in this process's memory for the pod's life.
//
// It is in memory, not in a file, because the harness and every shell the
// agent runs share this process's uid: a file this process writes, the agent
// could rewrite, and an eval graded on it could be gamed. The bench reads it
// through a loopback port this process binds at start (TrajectoryAddr), which
// no other process in the pod can bind while this one lives, with the client
// in this binary (`worker-adapter trajectory <task>`, FetchTrajectory) run by
// kubectl exec. The port serves reads only. The agent can read its own
// session's scrubbed calls through it; it made them, so that hides nothing
// from it. Nothing here reaches the TASKS stream, a chat surface or the disk.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"net"
	"net/http"
	"net/url"
	"slices"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

const (
	// TrajectoryCommand is the subcommand that prints a task's capture:
	// `worker-adapter trajectory <task id>`.
	TrajectoryCommand = "trajectory"
	// TrajectoryAddr is the capture's read port: loopback only, never the
	// pod IP. It is in no Service and no containerPort.
	TrajectoryAddr = "127.0.0.1:7346"
	// TrajectorySentinel heads the client's output, so a reader tells a
	// capture (even an empty one) from a failure to read one.
	TrajectorySentinel = "__SESSION_TRAJECTORY__"

	trajectoryPath = "/trajectory"
	// The caps, as the bridge route's worker trajectory has them: an input
	// past trajectoryInputCap bytes is kept as its head, a task keeps at most
	// trajectoryCallsCap calls and trajectoryTaskBytes bytes, and the store
	// keeps the last trajectoryTasksKept tasks within trajectoryStoreBytes.
	trajectoryInputCap  = 2000
	trajectoryInputHead = 1000
	// trajectoryScrubMax bounds what of one input is scrubbed at all: the
	// served head is far shorter, and scrubbing a harness line's full 8 MB
	// would hold the event loop for seconds.
	trajectoryScrubMax   = 64 << 10
	trajectoryToolMax    = 200
	trajectoryCallsCap   = 2000
	trajectoryTaskBytes  = 4 << 20
	trajectoryTasksKept  = 8
	trajectoryStoreBytes = 16 << 20

	// The read port's timeouts, and the client's for one read.
	trajectoryReadHeaderTimeout = 5 * time.Second
	trajectoryWriteTimeout      = 30 * time.Second
	trajectoryIdleTimeout       = time.Minute
	trajectoryFetchTimeout      = 10 * time.Second
)

// TrajectoryCall is one captured tool call.
type TrajectoryCall struct {
	Seq   int             `json:"seq"`
	Tool  string          `json:"tool"`
	Input json.RawMessage `json:"input,omitempty"`
	At    time.Time       `json:"at"`
}

// TaskTrajectory is a task's capture as the port serves it. Known is false
// for a task this process holds nothing for: never seen, or evicted.
type TaskTrajectory struct {
	Task    string           `json:"task"`
	Known   bool             `json:"known"`
	Calls   []TrajectoryCall `json:"calls"`
	Dropped int              `json:"dropped,omitempty"`
}

type taskCapture struct {
	calls   []TrajectoryCall
	bytes   int
	dropped int
}

// TrajectoryStore holds the session's captured tool calls by task. The zero
// value is not usable; a nil store records nothing.
type TrajectoryStore struct {
	mu    sync.Mutex
	tasks map[string]*taskCapture
	order []string // task ids, oldest first
	bytes int

	tasksKept  int
	storeBytes int
	callsCap   int
	taskBytes  int
}

// NewTrajectoryStore is an empty capture.
func NewTrajectoryStore() *TrajectoryStore {
	return newTrajectoryStoreWithCaps(trajectoryTasksKept, trajectoryStoreBytes, trajectoryCallsCap, trajectoryTaskBytes)
}

func newTrajectoryStoreWithCaps(tasksKept, storeBytes, callsCap, taskBytes int) *TrajectoryStore {
	return &TrajectoryStore{
		tasks:      map[string]*taskCapture{},
		tasksKept:  tasksKept,
		storeBytes: storeBytes,
		callsCap:   callsCap,
		taskBytes:  taskBytes,
	}
}

func (s *TrajectoryStore) capCalls() int {
	if s != nil && s.callsCap > 0 {
		return s.callsCap
	}
	return trajectoryCallsCap
}

func (s *TrajectoryStore) capTaskBytes() int {
	if s != nil && s.taskBytes > 0 {
		return s.taskBytes
	}
	return trajectoryTaskBytes
}

func (s *TrajectoryStore) capTasksKept() int {
	if s != nil && s.tasksKept > 0 {
		return s.tasksKept
	}
	return trajectoryTasksKept
}

func (s *TrajectoryStore) capStoreBytes() int {
	if s != nil && s.storeBytes > 0 {
		return s.storeBytes
	}
	return trajectoryStoreBytes
}

// Record captures one tool call of task: its input scrubbed (seen's values,
// then the inline shape rules, and the whole value of a key that looks like
// a secret) and capped. seen may be nil. Safe on a nil store.
func (s *TrajectoryStore) Record(task, tool string, input json.RawMessage, seen *answerscrub.Seen, at time.Time) {
	if s == nil || task == "" {
		return
	}
	in := scrubTrajectoryInput(input, seen)
	tool = cutUTF8(tool, trajectoryToolMax)
	size := len(tool) + len(in)
	s.mu.Lock()
	defer s.mu.Unlock()
	c := s.tasks[task]
	if c == nil {
		c = &taskCapture{}
		s.tasks[task] = c
		s.order = append(s.order, task)
		s.evictLocked(task)
	}
	if len(c.calls) >= s.capCalls() || c.bytes+size > s.capTaskBytes() {
		c.dropped++
		return
	}
	c.calls = append(c.calls, TrajectoryCall{Seq: len(c.calls) + c.dropped + 1, Tool: tool, Input: in, At: at.UTC()})
	c.bytes += size
	s.bytes += size
	s.evictLocked(task)
}

// evictLocked drops the oldest tasks past the store's caps, never current,
// the task being recorded.
func (s *TrajectoryStore) evictLocked(current string) {
	for (len(s.order) > s.capTasksKept() || s.bytes > s.capStoreBytes()) && len(s.order) > 1 {
		i := 0
		if s.order[0] == current {
			i = 1
		}
		id := s.order[i]
		s.bytes -= s.tasks[id].bytes
		delete(s.tasks, id)
		s.order = slices.Delete(s.order, i, i+1)
	}
}

// Task is task's capture as served.
func (s *TrajectoryStore) Task(task string) TaskTrajectory {
	out := TaskTrajectory{Task: task, Calls: []TrajectoryCall{}}
	if s == nil {
		return out
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if c := s.tasks[task]; c != nil {
		out.Known, out.Dropped = true, c.dropped
		out.Calls = slices.Clone(c.calls)
	}
	return out
}

// scrubTrajectoryInput scrubs and caps a tool call's input. It is decoded
// (numbers kept as written), and every string value goes through
// answerscrub.Scrub (the seen values, when there are any, and the inline
// shape rules), with a secret-looking key's whole value replaced. Then the
// whole serialised input is scrubbed once more as one text, keys included,
// which catches what spans fields (a name and its value in an env list, a
// flag and its value in an argv array). If that second pass leaves text that
// is no longer JSON, the input is stored as Redacted.
//
// An input past trajectoryInputCap is kept as its head in the truncated
// shape, and "bytes" is the input's size as the harness sent it. At most
// trajectoryScrubMax bytes of string values, and of the serialised text, are
// scrubbed, so a huge input can't hold the event loop; only the head is
// kept, and it lies well inside that. Input that isn't JSON is scrubbed and
// kept as text the same way.
func scrubTrajectoryInput(raw json.RawMessage, seen *answerscrub.Seen) json.RawMessage {
	if len(raw) == 0 {
		return raw
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil || dec.More() {
		text := answerscrub.Scrub(cutUTF8(string(raw), trajectoryScrubMax), seen)
		if len(raw) <= trajectoryInputCap {
			out, _ := json.Marshal(text)
			return out
		}
		return truncatedTrajectoryInput(len(raw), text)
	}
	budget := trajectoryScrubMax
	first, err := json.Marshal(scrubTrajectoryValue(v, seen, &budget))
	if err != nil {
		return redactedTrajectoryInput()
	}
	if len(raw) > trajectoryInputCap || len(first) > trajectoryInputCap {
		return truncatedTrajectoryInput(len(raw), answerscrub.Scrub(cutUTF8(string(first), trajectoryScrubMax), seen))
	}
	whole := answerscrub.Scrub(string(first), seen)
	if !json.Valid([]byte(whole)) {
		return redactedTrajectoryInput()
	}
	if len(whole) > trajectoryInputCap {
		return truncatedTrajectoryInput(len(raw), whole)
	}
	return json.RawMessage(whole)
}

// truncatedTrajectoryInput is the shape the bench reads as truncated: the
// input's size and the head of its scrubbed text.
func truncatedTrajectoryInput(size int, scrubbed string) json.RawMessage {
	out, _ := json.Marshal(map[string]any{"truncated": true, "bytes": size, "head": cutUTF8(scrubbed, trajectoryInputHead)})
	return out
}

func redactedTrajectoryInput() json.RawMessage {
	out, _ := json.Marshal(answerscrub.Redacted)
	return out
}

// scrubTrajectoryValue scrubs every string in v, spending budget on their
// bytes: a string past what's left is cut to it first (and an empty budget
// leaves strings empty). Map keys are walked in order, as they serialise, so
// what's cut is what lies past the head.
func scrubTrajectoryValue(v any, seen *answerscrub.Seen, budget *int) any {
	switch t := v.(type) {
	case string:
		t = cutUTF8(t, max(*budget, 0))
		*budget -= len(t)
		return answerscrub.Scrub(t, seen)
	case []any:
		for i := range t {
			t[i] = scrubTrajectoryValue(t[i], seen, budget)
		}
		return t
	case map[string]any:
		out := make(map[string]any, len(t))
		for _, k := range slices.Sorted(maps.Keys(t)) {
			if answerscrub.SecretLookingKey(k) {
				out[k] = answerscrub.Redacted
				continue
			}
			out[k] = scrubTrajectoryValue(t[k], seen, budget)
		}
		return out
	default:
		return v
	}
}

// cutUTF8 is s cut to at most n bytes, never inside a rune.
func cutUTF8(s string, n int) string {
	if len(s) <= n {
		return s
	}
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}

// ServeTrajectory binds the capture's read port on addr, which must be a
// loopback address, and serves store from it until ctx ends. It returns the
// bound address. An error means the session runs with no capture.
func ServeTrajectory(ctx context.Context, store *TrajectoryStore, addr string, log *slog.Logger) (net.Addr, error) {
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return nil, err
	}
	if ip := net.ParseIP(host); ip == nil || !ip.IsLoopback() {
		return nil, fmt.Errorf("trajectory capture: %q is not a loopback address", addr)
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return nil, err
	}
	mux := http.NewServeMux()
	mux.HandleFunc(trajectoryPath, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			w.Header().Set("Allow", http.MethodGet)
			http.Error(w, "read only", http.StatusMethodNotAllowed)
			return
		}
		task := r.URL.Query().Get("task")
		if task == "" {
			http.Error(w, "task is required", http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(store.Task(task))
	})
	srv := &http.Server{Handler: mux, ReadHeaderTimeout: trajectoryReadHeaderTimeout,
		WriteTimeout: trajectoryWriteTimeout, IdleTimeout: trajectoryIdleTimeout}
	go func() {
		<-ctx.Done()
		_ = srv.Close()
	}()
	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Warn("trajectory capture: the read port stopped; the session goes on without it", "err", err)
		}
	}()
	return ln.Addr(), nil
}

// FetchTrajectory prints task's capture from the port at addr: the sentinel
// line, then the capture as one JSON document. An error writes nothing, so a
// reader sees no sentinel and counts the capture unread.
func FetchTrajectory(ctx context.Context, addr, task string, w io.Writer) error {
	ctx, cancel := context.WithTimeout(ctx, trajectoryFetchTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+addr+trajectoryPath+"?task="+url.QueryEscape(task), nil)
	if err != nil {
		return err
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("trajectory capture: %s", resp.Status)
	}
	limit := int64(trajectoryTaskBytes * 2)
	body, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		return err
	}
	if int64(len(body)) > limit {
		return fmt.Errorf("trajectory capture: the answer is past %d bytes", limit)
	}
	_, err = fmt.Fprintf(w, "%s\n%s", TrajectorySentinel, body)
	return err
}
