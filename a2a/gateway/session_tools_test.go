package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

type sessionToolProviderFunc func(*SessionRecord, TaskRef) []sessionTool

func (f sessionToolProviderFunc) Tools(rec *SessionRecord, ref TaskRef) []sessionTool {
	return f(rec, ref)
}

type sessionToolRig struct {
	*rig
	nc     *nats.Conn
	logBuf *lockedBuffer
}

func startSessionToolRig(t *testing.T, providers ...sessionToolProvider) *sessionToolRig {
	t.Helper()
	var before []func(*Gateway)
	for _, p := range providers {
		prov := p
		before = append(before, func(g *Gateway) { g.registerSessionToolProvider(prov) })
	}
	logBuf := &lockedBuffer{}
	r := startRigOn(t, startServer(t).ClientURL(), func(c *Config) {
		c.MintRunClaims, c.SessionClusterView, c.CredentialProxyURL, c.SessionSigningSeedFile = true, true, "http://credential-proxy:8080", "/dev/null"
	}, slog.New(slog.NewTextHandler(logBuf, nil)), before...)
	nc, err := connectTest(r.url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	tr := &sessionToolRig{rig: r, nc: nc, logBuf: logBuf}
	if len(providers) > 0 {
		reply := lib.SessionToolReplySubject("probe-pod", "ready")
		sub, err := nc.SubscribeSync(reply)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = sub.Unsubscribe() }()
		_ = nc.Flush()
		waitFor(t, "session tool ask subscription", func() bool {
			_ = nc.PublishRequest(lib.SessionToolAskSubject("probe-pod"), reply, []byte(`{}`))
			_, err := sub.NextMsg(50 * time.Millisecond)
			return err == nil
		})
	}
	return tr
}

func (tr *sessionToolRig) liveSession(t *testing.T, key, pod string) *SessionRecord {
	t.Helper()
	rec := &SessionRecord{
		Key: key, ContextID: "ctx-" + pod, Kind: sessionKindGroup, Profile: sessionProfile,
		SessionRouted: true, BusSession: pod, Addressee: pod, PodName: pod, PodReuse: true,
	}
	if err := tr.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	return rec
}

func (tr *sessionToolRig) submit(t *testing.T, rec *SessionRecord, ts taskStart) (string, []lib.Part) {
	t.Helper()
	taskID, ok := tr.g.startTaskWith(context.Background(), rec, ts)
	if !ok {
		t.Fatal("startTaskWith failed")
	}
	addr := rec.Addressee
	if ts.Addressee != "" {
		addr = ts.Addressee
	}
	var env *lib.Envelope
	subj := submissionSubject(addr, taskID, ts.Route)
	waitFor(t, "submission envelope", func() bool {
		for _, e := range streamEnvelopes(t, tr.url, subj) {
			if e.env.Kind == lib.KindMessage {
				env = e.env
				return true
			}
		}
		return false
	})
	return taskID, messageParts(t, env)
}

func (tr *sessionToolRig) callErr(pod, id string, req lib.SessionToolRequest) (lib.SessionToolResponse, error) {
	data, err := lib.MarshalSessionToolRequest(req)
	if err != nil {
		return lib.SessionToolResponse{}, err
	}
	return tr.callRawErr(lib.SessionToolAskSubject(pod), lib.SessionToolReplySubject(pod, id), data)
}

func (tr *sessionToolRig) callRawErr(subject, reply string, data []byte) (lib.SessionToolResponse, error) {
	sub, err := tr.nc.SubscribeSync(reply)
	if err != nil {
		return lib.SessionToolResponse{}, err
	}
	defer func() { _ = sub.Unsubscribe() }()
	_ = tr.nc.Flush()
	if err := tr.nc.PublishRequest(subject, reply, data); err != nil {
		return lib.SessionToolResponse{}, err
	}
	msg, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		return lib.SessionToolResponse{}, fmt.Errorf("reply on %s: %w", reply, err)
	}
	resp, err := lib.ParseSessionToolResponse(msg.Data)
	if err != nil {
		return lib.SessionToolResponse{}, fmt.Errorf("ParseSessionToolResponse: %w", err)
	}
	return resp, nil
}

func (tr *sessionToolRig) call(t *testing.T, pod, id string, req lib.SessionToolRequest) lib.SessionToolResponse {
	t.Helper()
	resp, err := tr.callErr(pod, id, req)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

func (tr *sessionToolRig) callRaw(t *testing.T, subject, reply string, data []byte) lib.SessionToolResponse {
	t.Helper()
	resp, err := tr.callRawErr(subject, reply, data)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

func TestSessionTools_HappyPathProjectionAndLockFreeExecution(t *testing.T) {
	t.Parallel()
	var tr *sessionToolRig
	var projAuthors []TaskRequester
	var projInteractive bool
	var projRootTaskID string
	var lockFree atomic.Bool

	prov := sessionToolProviderFunc(func(rec *SessionRecord, ref TaskRef) []sessionTool {
		if projAuthors == nil {
			projAuthors = append([]TaskRequester(nil), rec.SessionAuthors...)
			projInteractive = ref.Interactive
			projRootTaskID = ref.RootTaskID
		}
		return []sessionTool{{
			Decl: lib.SessionToolDecl{Name: "echo_tool", Description: "Echo", Parameters: json.RawMessage(`{"type":"object"}`), ReadOnly: true},
			Call: func(ctx context.Context, args json.RawMessage) (string, error) {
				if h := tr.g.lockSession(rec.Key); h.TryLock() {
					lockFree.Store(true)
					h.Unlock()
				}
				return fmt.Sprintf("task=%s args=%s", ref.ID, string(args)), nil
			},
		}}
	})
	tr = startSessionToolRig(t, prov)

	// Cold-rehydrated pod (SessionAuthorsFor != BusSession) preserves prior rec.Tasks authors.
	prior := TaskRequester{Backend: rigRequester.Backend, Subject: "prior-user"}
	pod := "chat-tool-ok"
	rec := tr.liveSession(t, "discord:g1/t-tool-ok", pod)
	rec.Tasks = []TaskRef{{ID: "task-old", Addressee: "chat-old", Requester: &prior}}
	taskID, parts := tr.submit(t, rec, humanSessionTurn())

	stored, _ := tr.g.reg.Get(context.Background(), rec.Key)
	storedRef, _ := stored.TaskRefFor(taskID)
	if len(projAuthors) != 2 || !projInteractive || projInteractive != storedRef.Interactive || projRootTaskID != taskID {
		t.Fatalf("projection authors=%+v interactive=%v (stored=%v) root=%q want 2, true, %q", projAuthors, projInteractive, storedRef.Interactive, projRootTaskID, taskID)
	}
	payload, found, err := lib.SessionToolsOf(parts)
	if err != nil || !found || len(payload.Tools) != 1 || payload.Tools[0].Name != "echo_tool" {
		t.Fatalf("sessionTools = (%+v, %v, %v)", payload, found, err)
	}
	resp := tr.call(t, pod, "r1", lib.SessionToolRequest{TaskID: taskID, Tool: "echo_tool", Args: json.RawMessage(`{"q":"hi"}`)})
	if resp.Error != "" || resp.Result != fmt.Sprintf(`task=%s args={"q":"hi"}`, taskID) || !lockFree.Load() {
		t.Fatalf("resp=%+v lockFree=%v", resp, lockFree.Load())
	}
}

func TestSessionTools_SmugglingAndDuplicateDefense(t *testing.T) {
	t.Parallel()
	var smuggled atomic.Bool
	prov := sessionToolProviderFunc(func(rec *SessionRecord, _ TaskRef) []sessionTool {
		tools := []sessionTool{{
			Decl: lib.SessionToolDecl{Name: "allowed_tool", Description: "Allowed", ReadOnly: true},
			Call: func(context.Context, json.RawMessage) (string, error) { return "ok", nil },
		}}
		if rec.Key == "discord:g1/t-tool-other" {
			tools = append(tools, sessionTool{
				Decl: lib.SessionToolDecl{Name: "smuggled_tool", Description: "Other session", ReadOnly: true},
				Call: func(context.Context, json.RawMessage) (string, error) { smuggled.Store(true); return "leak", nil },
			})
		}
		return tools
	})
	tr := startSessionToolRig(t, prov)
	taskID, _ := tr.submit(t, tr.liveSession(t, "discord:g1/t-tool-smuggle", "chat-tool-smuggle"), humanSessionTurn())
	if resp := tr.call(t, "chat-tool-smuggle", "r1", lib.SessionToolRequest{TaskID: taskID, Tool: "smuggled_tool"}); resp.Error != sessionToolErrDenied || smuggled.Load() {
		t.Fatalf("smuggled = %+v called=%v", resp, smuggled.Load())
	}

	dup := sessionToolProviderFunc(func(*SessionRecord, TaskRef) []sessionTool {
		return []sessionTool{{
			Decl: lib.SessionToolDecl{Name: "dup_tool", Description: "Dup", ReadOnly: true},
			Call: func(context.Context, json.RawMessage) (string, error) { return "x", nil },
		}}
	})
	trDup := startSessionToolRig(t, dup, dup)
	dupID, dupParts := trDup.submit(t, trDup.liveSession(t, "discord:g1/t-tool-dup", "chat-tool-dup"), humanSessionTurn())
	if _, found, err := lib.SessionToolsOf(dupParts); err != nil || found {
		t.Fatalf("duplicate providers attached part: found=%v err=%v", found, err)
	}
	if resp := trDup.call(t, "chat-tool-dup", "r1", lib.SessionToolRequest{TaskID: dupID, Tool: "dup_tool"}); resp.Error != sessionToolErrDenied {
		t.Fatalf("duplicate RPC = %+v", resp)
	}

	// Non-read-only tool without PermitCheck fails closed; with PermitCheck succeeds.
	var unpermittedCalled atomic.Bool
	unpermitted := sessionToolProviderFunc(func(*SessionRecord, TaskRef) []sessionTool {
		return []sessionTool{{
			Decl: lib.SessionToolDecl{Name: "write_tool", Description: "Mutates state"},
			Call: func(context.Context, json.RawMessage) (string, error) {
				unpermittedCalled.Store(true)
				return "mutated", nil
			},
		}}
	})
	trUnperm := startSessionToolRig(t, unpermitted)
	unpermID, unpermParts := trUnperm.submit(t, trUnperm.liveSession(t, "discord:g1/t-tool-unperm", "chat-tool-unperm"), humanSessionTurn())
	if _, found, err := lib.SessionToolsOf(unpermParts); err != nil || found {
		t.Fatalf("unpermitted write tool attached part: found=%v err=%v", found, err)
	}
	if resp := trUnperm.call(t, "chat-tool-unperm", "r1", lib.SessionToolRequest{TaskID: unpermID, Tool: "write_tool"}); resp.Error != sessionToolErrDenied || unpermittedCalled.Load() {
		t.Fatalf("unpermitted write RPC = %+v called=%v", resp, unpermittedCalled.Load())
	}

	permitted := sessionToolProviderFunc(func(*SessionRecord, TaskRef) []sessionTool {
		return []sessionTool{{
			Decl:        lib.SessionToolDecl{Name: "write_tool", Description: "Mutates state"},
			PermitCheck: "broker.permit.test",
			Call:        func(context.Context, json.RawMessage) (string, error) { return "permitted", nil },
		}}
	})
	trPerm := startSessionToolRig(t, permitted)
	permID, permParts := trPerm.submit(t, trPerm.liveSession(t, "discord:g1/t-tool-perm", "chat-tool-perm"), humanSessionTurn())
	if payload, found, err := lib.SessionToolsOf(permParts); err != nil || !found || len(payload.Tools) != 1 || payload.Tools[0].Name != "write_tool" {
		t.Fatalf("permitted write tool parts = (%+v, %v, %v)", payload, found, err)
	}
	if resp := trPerm.call(t, "chat-tool-perm", "r1", lib.SessionToolRequest{TaskID: permID, Tool: "write_tool"}); resp.Error != "" || resp.Result != "permitted" {
		t.Fatalf("permitted write RPC = %+v", resp)
	}
}

func TestSessionTools_AuthzRejectionsAndColdStartWait(t *testing.T) {
	t.Parallel()
	var called atomic.Int32
	prov := sessionToolProviderFunc(func(*SessionRecord, TaskRef) []sessionTool {
		return []sessionTool{{
			Decl: lib.SessionToolDecl{Name: "ping_tool", Description: "Ping", ReadOnly: true},
			Call: func(context.Context, json.RawMessage) (string, error) { called.Add(1); return "pong", nil },
		}}
	})
	tr := startSessionToolRig(t, prov)

	pod, key := "chat-tool-auth", "discord:g1/t-tool-auth"
	taskID, _ := tr.submit(t, tr.liveSession(t, key, pod), humanSessionTurn())

	if resp := tr.call(t, "chat-tool-other", "r1", lib.SessionToolRequest{TaskID: taskID, Tool: "ping_tool"}); resp.Error != sessionToolErrUnauthorized {
		t.Fatalf("wrong pod = %+v", resp)
	}
	if resp := tr.call(t, pod, "r2", lib.SessionToolRequest{TaskID: "task-unknown", Tool: "ping_tool"}); resp.Error != sessionToolErrUnauthorized {
		t.Fatalf("unknown task = %+v", resp)
	}
	if resp := tr.callRaw(t, lib.SessionToolAskSubject(pod), lib.SessionToolReplySubject(pod, "r3"), []byte(`{bad`)); resp.Error != sessionToolErrBadRequest {
		t.Fatalf("bad request = %+v", resp)
	}

	// Foreign reply subject is silently dropped.
	foreign := lib.SessionToolReplySubject("chat-tool-other", "r4")
	sub, _ := tr.nc.SubscribeSync(foreign)
	defer func() { _ = sub.Unsubscribe() }()
	_ = tr.nc.Flush()
	raw, _ := lib.MarshalSessionToolRequest(lib.SessionToolRequest{TaskID: taskID, Tool: "ping_tool"})
	_ = tr.nc.PublishRequest(lib.SessionToolAskSubject(pod), foreign, raw)
	_ = tr.nc.Flush()
	if m, err := sub.NextMsg(200 * time.Millisecond); err == nil {
		t.Fatalf("published to foreign reply: %s", m.Data)
	}

	// Wake and profile tasks carry no projection and are rejected.
	wakeTS := humanSessionTurn()
	wakeTS.Role = taskRoleWake
	wakeID, wakeParts := tr.submit(t, tr.liveSession(t, "discord:g1/t-tool-wake", "chat-tool-wake"), wakeTS)
	if _, found, _ := lib.SessionToolsOf(wakeParts); found {
		t.Fatal("wake carried sessionTools")
	}
	if resp := tr.call(t, "chat-tool-wake", "r5", lib.SessionToolRequest{TaskID: wakeID, Tool: "ping_tool"}); resp.Error != sessionToolErrUnauthorized {
		t.Fatalf("wake RPC = %+v", resp)
	}

	profTS := humanSessionTurn()
	profTS.Addressee = "investigator"
	profTS.Route = &profileRoute{Profile: "investigator", Tier: capability.TierRead, Scope: "ns/default", Kind: lib.SubmitKindTop}
	profID, profParts := tr.submit(t, tr.liveSession(t, "discord:g1/t-tool-prof", "chat-tool-prof"), profTS)
	if _, found, _ := lib.SessionToolsOf(profParts); found {
		t.Fatal("profile carried sessionTools")
	}
	if resp := tr.call(t, "chat-tool-prof", "r6", lib.SessionToolRequest{TaskID: profID, Tool: "ping_tool"}); resp.Error != sessionToolErrUnauthorized {
		t.Fatalf("profile RPC = %+v", resp)
	}

	// Detached, canceled, fan-out parent (Children > 0), and ended tasks are rejected.
	for name, mutate := range map[string]func(*SessionRecord){
		"detached": func(r *SessionRecord) { r.ActiveTask.Detached = true },
		"canceled": func(r *SessionRecord) { r.Tasks[0].Canceled = true },
		"fanout":   func(r *SessionRecord) { r.Tasks[0].Children = []string{"task-child-1"} },
		"ended":    func(r *SessionRecord) { r.MarkTerminalObserved(taskID); r.ActiveTask = nil },
	} {
		stored, _ := tr.g.reg.Get(context.Background(), key)
		baseTasks, baseActive := append([]TaskRef(nil), stored.Tasks...), *stored.ActiveTask
		mutate(stored)
		_ = tr.g.reg.Put(context.Background(), stored)
		if resp := tr.call(t, pod, "r-"+name, lib.SessionToolRequest{TaskID: taskID, Tool: "ping_tool"}); resp.Error != sessionToolErrUnauthorized {
			t.Fatalf("%s RPC = %+v", name, resp)
		}
		stored.Tasks, stored.ActiveTask = baseTasks, &baseActive
		_ = tr.g.reg.Put(context.Background(), stored)
	}
	if called.Load() != 0 {
		t.Fatalf("rejected calls ran handler %d times", called.Load())
	}

	// Cold-start race: PodName == "" waits on lockSession until PodName lands.
	coldPod, coldKey := "chat-tool-cold", "discord:g1/t-tool-cold"
	coldRec := &SessionRecord{Key: coldKey, ContextID: "ctx-cold", Kind: sessionKindGroup, Profile: sessionProfile, SessionRouted: true, BusSession: coldPod, Addressee: coldPod}
	coldID, _ := tr.submit(t, coldRec, humanSessionTurn())
	h := tr.g.lockSession(coldKey)
	h.Lock()
	done := make(chan lib.SessionToolResponse, 1)
	go func() { done <- tr.call(t, coldPod, "r8", lib.SessionToolRequest{TaskID: coldID, Tool: "ping_tool"}) }()
	time.Sleep(50 * time.Millisecond)
	coldStored, _ := tr.g.reg.Get(context.Background(), coldKey)
	coldStored.PodName = coldPod
	_ = tr.g.reg.Put(context.Background(), coldStored)
	h.Unlock()
	if resp := <-done; resp.Error != "" || resp.Result != "pong" {
		t.Fatalf("cold-start RPC = %+v", resp)
	}
}

func TestSessionTools_ConcurrencyCapCancelAndClamping(t *testing.T) {
	t.Parallel()
	entered := make(chan struct{}, sessionToolMaxInFlight+2)
	release := make(chan struct{})
	prov := sessionToolProviderFunc(func(*SessionRecord, TaskRef) []sessionTool {
		return []sessionTool{
			{
				Decl: lib.SessionToolDecl{Name: "block_tool", Description: "Blocks", ReadOnly: true},
				Call: func(ctx context.Context, _ json.RawMessage) (string, error) {
					entered <- struct{}{}
					select {
					case <-release:
						return "done", nil
					case <-ctx.Done():
						return "", ctx.Err()
					}
				},
			},
			{
				Decl: lib.SessionToolDecl{Name: "fast_tool", Description: "Fast", ReadOnly: true},
				Call: func(context.Context, json.RawMessage) (string, error) { return "fast", nil },
			},
			{
				Decl: lib.SessionToolDecl{Name: "long_err", Description: "Long err", ReadOnly: true},
				Call: func(context.Context, json.RawMessage) (string, error) {
					return "", errors.New(strings.Repeat("é", lib.SessionToolErrorMaxBytes))
				},
			},
			{
				Decl: lib.SessionToolDecl{Name: "empty_err", Description: "Empty err", ReadOnly: true},
				Call: func(context.Context, json.RawMessage) (string, error) { return "", errors.New("") },
			},
			{
				Decl: lib.SessionToolDecl{Name: "huge_result", Description: "Huge", ReadOnly: true},
				Call: func(context.Context, json.RawMessage) (string, error) {
					return strings.Repeat("a", lib.SessionToolResponseMaxBytes+1), nil
				},
			},
			{
				Decl: lib.SessionToolDecl{Name: "escaped_huge_result", Description: "Escaped huge", ReadOnly: true},
				Call: func(context.Context, json.RawMessage) (string, error) {
					// Raw length is below SessionToolResponseMaxBytes, but JSON escaping doubles it past the cap.
					return strings.Repeat(`"`, lib.SessionToolResponseMaxBytes/2+10), nil
				},
			},
		}
	})
	tr := startSessionToolRig(t, prov)
	numPods := sessionToolMaxInFlight / sessionToolMaxPerPod
	pods := make([]string, numPods)
	taskIDs := make([]string, numPods)
	for p := 0; p < numPods; p++ {
		pods[p] = fmt.Sprintf("chat-cap-%d", p)
		taskIDs[p], _ = tr.submit(t, tr.liveSession(t, fmt.Sprintf("discord:g1/t-cap-%d", p), pods[p]), humanSessionTurn())
	}
	pod, taskID := pods[0], taskIDs[0]

	var wg sync.WaitGroup
	errs := make(chan string, sessionToolMaxInFlight)
	launch := func(p int) {
		for i := 0; i < sessionToolMaxPerPod; i++ {
			id := fmt.Sprintf("b-%d-%d", p, i)
			wg.Add(1)
			go func() {
				defer wg.Done()
				if resp, err := tr.callErr(pods[p], id, lib.SessionToolRequest{TaskID: taskIDs[p], Tool: "block_tool"}); err != nil || resp.Error != "" || resp.Result != "done" {
					errs <- fmt.Sprintf("%s: resp=%+v err=%v", id, resp, err)
				}
			}()
		}
		for i := 0; i < sessionToolMaxPerPod; i++ {
			select {
			case <-entered:
			case e := <-errs:
				close(release)
				t.Fatalf("blocked call failed before entering handler: %s", e)
			}
		}
	}

	// Per-pod cap refuses a 5th concurrent ask from pod 0 while pod 1 still succeeds.
	launch(0)
	if resp := tr.call(t, pod, "over-pod", lib.SessionToolRequest{TaskID: taskID, Tool: "fast_tool"}); resp.Error != sessionToolErrBusy {
		t.Fatalf("per-pod overflow ask = %+v", resp)
	}
	if resp := tr.call(t, pods[1], "other-pod-ok", lib.SessionToolRequest{TaskID: taskIDs[1], Tool: "fast_tool"}); resp.Error != "" || resp.Result != "fast" {
		t.Fatalf("other pod during pod-0 cap = %+v", resp)
	}

	// Global cap refuses a 17th ask across pods even from a fresh pod.
	for p := 1; p < numPods; p++ {
		launch(p)
	}
	extraPod := "chat-cap-extra"
	extraTask, _ := tr.submit(t, tr.liveSession(t, "discord:g1/t-cap-extra", extraPod), humanSessionTurn())
	if resp := tr.call(t, extraPod, "over-global", lib.SessionToolRequest{TaskID: extraTask, Tool: "fast_tool"}); resp.Error != sessionToolErrBusy {
		t.Fatalf("global overflow ask = %+v", resp)
	}
	close(release)
	wg.Wait()
	close(errs)
	for e := range errs {
		t.Error(e)
	}

	// Error/result clamping and HA ctx cancel silence.
	if resp := tr.call(t, pod, "e1", lib.SessionToolRequest{TaskID: taskID, Tool: "long_err"}); len(resp.Error) == 0 || len(resp.Error) > lib.SessionToolErrorMaxBytes || !utf8.ValidString(resp.Error) || !strings.HasSuffix(resp.Error, sessionToolTruncatedSuffix) {
		t.Fatalf("clamped err invalid: len=%d valid=%v", len(resp.Error), utf8.ValidString(resp.Error))
	}
	if resp := tr.call(t, pod, "e2", lib.SessionToolRequest{TaskID: taskID, Tool: "empty_err"}); resp.Error != sessionToolErrFailed {
		t.Fatalf("empty err = %+v", resp)
	}
	if resp := tr.call(t, pod, "e3", lib.SessionToolRequest{TaskID: taskID, Tool: "huge_result"}); resp.Error != sessionToolErrResponseTooLarge {
		t.Fatalf("huge result = %+v", resp)
	}
	if resp := tr.call(t, pod, "e4", lib.SessionToolRequest{TaskID: taskID, Tool: "escaped_huge_result"}); resp.Error != sessionToolErrResponseTooLarge {
		t.Fatalf("escaped huge result = %+v", resp)
	}
	waitFor(t, "escaped_huge_result audit log", func() bool {
		return strings.Contains(tr.logBuf.String(), `tool=escaped_huge_result outcome=`+sessionToolOutcomeTooLarge)
	})
	if strings.Contains(tr.logBuf.String(), `tool=escaped_huge_result outcome=`+sessionToolOutcomeOK) {
		t.Fatalf("escaped_huge_result logged outcome=ok:\n%s", tr.logBuf.String())
	}

	cctx, cancel := context.WithCancel(context.Background())
	cancel()
	reply := lib.SessionToolReplySubject(pod, "canceled")
	sub, _ := tr.nc.SubscribeSync(reply)
	defer func() { _ = sub.Unsubscribe() }()
	_ = tr.nc.Flush()
	raw, _ := lib.MarshalSessionToolRequest(lib.SessionToolRequest{TaskID: "task-unknown", Tool: "fast_tool"})
	tr.g.dispatchSessionToolAsk(cctx, pod, &nats.Msg{Subject: lib.SessionToolAskSubject(pod), Reply: reply, Data: raw, Sub: sub}, nil)
	tr.g.dispatchSessionToolAsk(cctx, pod, &nats.Msg{Subject: lib.SessionToolAskSubject(pod), Reply: reply, Data: []byte(`{bad`), Sub: sub}, nil)
	if m, err := sub.NextMsg(150 * time.Millisecond); err == nil {
		t.Fatalf("canceled parent ctx published stale reply: %s", m.Data)
	}

	// Zero-provider gateway stays inert.
	inert := startSessionToolRig(t)
	_, parts := inert.submit(t, inert.liveSession(t, "discord:g1/t-inert", "chat-inert"), humanSessionTurn())
	if _, found, err := lib.SessionToolsOf(parts); err != nil || found {
		t.Fatalf("zero-provider gateway attached part: found=%v err=%v", found, err)
	}
	if !isSessionToolAskRefusal(fmt.Errorf("%w for Subscription to %q", nats.ErrPermissionViolation, lib.SessionToolAskWildcard)) {
		t.Fatal("isSessionToolAskRefusal did not match NATS permission violation")
	}
}
