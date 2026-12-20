package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/memory"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
)

func sendUserMemoryAskNATS(t *testing.T, natsURL, pod string, ask lib.UserMemoryAsk) lib.UserMemoryAnswer {
	t.Helper()
	nc, err := connectTest(natsURL)
	if err != nil {
		t.Fatalf("connect nats: %v", err)
	}
	defer nc.Close()

	payload, err := lib.MarshalUserMemoryAsk(ask)
	if err != nil {
		t.Fatalf("marshal ask: %v", err)
	}
	replySubj := lib.UserMemoryReplySubject(pod, nuid.Next())
	sub, err := nc.SubscribeSync(replySubj)
	if err != nil {
		t.Fatalf("subscribe reply: %v", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	if err := nc.Flush(); err != nil {
		t.Fatalf("flush: %v", err)
	}
	if err := nc.PublishRequest(lib.UserMemoryAskSubject(pod), replySubj, payload); err != nil {
		t.Fatalf("publish ask: %v", err)
	}
	msg, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("waiting for memory RPC reply on %s: %v", replySubj, err)
	}
	ans, err := lib.ParseUserMemoryAnswer(msg.Data)
	if err != nil {
		t.Fatalf("parse answer: %v (raw=%q)", err, string(msg.Data))
	}
	return ans
}

func waitForSessionTaskReady(t *testing.T, r *rig, conv string) (*SessionRecord, *lib.Envelope) {
	t.Helper()
	env := waitForSessionSubmission(t, r, conv)
	var rec *SessionRecord
	waitFor(t, "session pod recorded for "+conv, func() bool {
		got, err := r.g.reg.Get(context.Background(), conv)
		if err != nil || got == nil || got.ActiveTask == nil || got.BusSession == "" {
			return false
		}
		rec = got
		return true
	})
	return rec, env
}

type gatewayFakeHindsightDoc struct {
	ID        string
	Content   string
	Tags      []string
	Metadata  map[string]string
	Timestamp string
}

type gatewayFakeHindsight struct {
	mu         sync.Mutex
	bankExists bool
	strategies map[string]any
	defaultStr string
	docs       map[string]gatewayFakeHindsightDoc
}

func startGatewayFakeHindsight(t *testing.T) (*gatewayFakeHindsight, string) {
	t.Helper()
	f := &gatewayFakeHindsight{docs: map[string]gatewayFakeHindsightDoc{}}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()

		prefix := "/v1/default/banks/" + usermemory.DefaultHindsightBankID
		if !strings.HasPrefix(r.URL.Path, prefix) {
			http.Error(w, "wrong bank", http.StatusNotFound)
			return
		}
		sub := strings.TrimPrefix(r.URL.Path, prefix)
		w.Header().Set("Content-Type", "application/json")

		switch {
		case r.Method == http.MethodPut && sub == "":
			f.bankExists = true
			_, _ = w.Write([]byte(`{}`))
		case r.Method == http.MethodGet && sub == "/config":
			if !f.bankExists {
				http.Error(w, "not found", http.StatusNotFound)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"bank_id": usermemory.DefaultHindsightBankID,
				"config": map[string]any{
					"retain_strategies":       f.strategies,
					"retain_default_strategy": f.defaultStr,
				},
			})
		case r.Method == http.MethodPatch && sub == "/config":
			var body struct {
				Updates struct {
					RetainStrategies      map[string]any `json:"retain_strategies"`
					RetainDefaultStrategy string         `json:"retain_default_strategy"`
				} `json:"updates"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			f.strategies = body.Updates.RetainStrategies
			f.defaultStr = body.Updates.RetainDefaultStrategy
			_, _ = w.Write([]byte(`{}`))
		case r.Method == http.MethodPost && sub == "/memories":
			var body struct {
				Items []struct {
					Content    string            `json:"content"`
					DocumentID string            `json:"document_id"`
					Tags       []string          `json:"tags"`
					Metadata   map[string]string `json:"metadata"`
					Timestamp  string            `json:"timestamp"`
				} `json:"items"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			f.bankExists = true
			for _, it := range body.Items {
				f.docs[it.DocumentID] = gatewayFakeHindsightDoc{
					ID:        it.DocumentID,
					Content:   it.Content,
					Tags:      slices.Clone(it.Tags),
					Metadata:  it.Metadata,
					Timestamp: it.Timestamp,
				}
			}
			_, _ = w.Write([]byte(`{}`))
		case r.Method == http.MethodGet && sub == "/documents":
			if !f.bankExists {
				http.Error(w, "not found", http.StatusNotFound)
				return
			}
			wantTags := r.URL.Query()["tags"]
			var items []memory.HindsightDocument
			for _, d := range f.docs {
				if gatewayTagsMatchAnyStrict(d.Tags, wantTags) {
					items = append(items, memory.HindsightDocument{
						ID:               d.ID,
						Tags:             slices.Clone(d.Tags),
						TextLength:       len(d.Content),
						DocumentMetadata: d.Metadata,
					})
				}
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"items": items})
		case r.Method == http.MethodDelete && strings.HasPrefix(sub, "/documents/"):
			rawID := strings.TrimPrefix(sub, "/documents/")
			id, err := url.PathUnescape(rawID)
			if err != nil {
				id = rawID
			}
			if _, ok := f.docs[id]; !ok {
				http.Error(w, "not found", http.StatusNotFound)
				return
			}
			delete(f.docs, id)
			_, _ = w.Write([]byte(`{}`))
		case r.Method == http.MethodPost && sub == "/memories/recall":
			if !f.bankExists {
				http.Error(w, "not found", http.StatusNotFound)
				return
			}
			var body struct {
				Tags []string `json:"tags"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			var results []memory.HindsightRecallResult
			for _, d := range f.docs {
				if gatewayTagsMatchAnyStrict(d.Tags, body.Tags) {
					results = append(results, memory.HindsightRecallResult{
						ID:         d.ID,
						DocumentID: d.ID,
						Text:       d.Content,
						Type:       "world",
						Tags:       slices.Clone(d.Tags),
					})
				}
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"results": results})
		default:
			http.Error(w, "unhandled", http.StatusNotFound)
		}
	}))
	t.Cleanup(srv.Close)
	return f, srv.URL
}

func gatewayTagsMatchAnyStrict(docTags, wantTags []string) bool {
	if len(docTags) == 0 || len(wantTags) == 0 {
		return false
	}
	for _, dt := range docTags {
		for _, wt := range wantTags {
			if dt == wt {
				return true
			}
		}
	}
	return false
}

func TestUserMemoryRPC_EndToEndAcrossBackends(t *testing.T) {
	t.Parallel()
	backends := []struct {
		name  string
		setup func(t *testing.T) *rig
	}{
		{
			name: "file_kv",
			setup: func(t *testing.T) *rig {
				r, _, _ := startMemorySessionRig(t, true, nil)
				return r
			},
		},
		{
			name: "hindsight",
			setup: func(t *testing.T) *rig {
				_, hsURL := startGatewayFakeHindsight(t)
				r, _ := startRigWithSpawnerCap(t, RouteSession, 0, func(c *Config) {
					c.MemoryMode = MemoryModeHindsight
					c.HindsightAPIURL = hsURL
				})
				return r
			},
		},
	}

	for _, tc := range backends {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			r := tc.setup(t)

			// Conversation 1 for Alice (1001 -> test:bnaylor): memory enabled part
			// is attached even though zero notes are stored yet.
			r.adapter.inbox <- InboundMessage{
				Conversation: "discord:dm-rpc-alice-1",
				Kind:         sessionKindDM,
				AuthorID:     "1001",
				MessageID:    "m-rpc-1",
				Text:         "remember my preferred cluster is prod-obsidian-419",
			}
			rec1, env1 := waitForSessionTaskReady(t, r, "discord:dm-rpc-alice-1")
			enabled, found, err := lib.ExtractUserMemoryEnabled(env1.Payload)
			if err != nil || !found || enabled == nil || enabled.State != lib.UserMemoryStateAttributed {
				t.Fatalf("enabled part = %+v found=%v err=%v, want attributed", enabled, found, err)
			}
			pod := rec1.BusSession
			taskID := rec1.ActiveTask.TaskID

			const (
				alicePersonal1 = "preferred cluster is prod-obsidian-419"
				alicePersonal2 = "timezone is America/New_York"
				sharedNote     = "team release window is Tuesdays at 14:00 UTC"
			)

			// Remember two personal notes and one shared note via NATS RPC.
			ans := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:   lib.UserMemoryOpRemember,
				Task: taskID,
				Text: alicePersonal1,
			})
			if !ans.OK || ans.Note == nil || ans.Note.ID == "" || ans.Note.Scope != lib.UserMemoryScopePersonal {
				t.Fatalf("remember personal 1 = %+v", ans)
			}
			personalID1 := ans.Note.ID

			ans = sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:    lib.UserMemoryOpRemember,
				Task:  taskID,
				Text:  alicePersonal2,
				Scope: lib.UserMemoryScopePersonal,
			})
			if !ans.OK || ans.Note == nil {
				t.Fatalf("remember personal 2 = %+v", ans)
			}

			ans = sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:    lib.UserMemoryOpRemember,
				Task:  taskID,
				Text:  sharedNote,
				Scope: lib.UserMemoryScopeShared,
			})
			if !ans.OK || ans.Note == nil || ans.Note.Scope != lib.UserMemoryScopeShared {
				t.Fatalf("remember shared = %+v", ans)
			}

			// List personal and shared separately.
			listPersonal := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:    lib.UserMemoryOpList,
				Task:  taskID,
				Scope: lib.UserMemoryScopePersonal,
			})
			if !listPersonal.OK || len(listPersonal.Entries) != 2 {
				t.Fatalf("list personal = %+v, want 2 entries", listPersonal)
			}
			listShared := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:    lib.UserMemoryOpList,
				Task:  taskID,
				Scope: lib.UserMemoryScopeShared,
			})
			if !listShared.OK || len(listShared.Entries) != 1 || listShared.Entries[0].Text != sharedNote {
				t.Fatalf("list shared = %+v, want [%q]", listShared, sharedNote)
			}

			// Conversation 2 for Alice recalls both personal notes + shared note.
			r.adapter.inbox <- InboundMessage{
				Conversation: "discord:dm-rpc-alice-2",
				Kind:         sessionKindDM,
				AuthorID:     "1001",
				MessageID:    "m-rpc-2",
				Text:         "what is my preferred cluster?",
			}
			_, env2 := waitForSessionTaskReady(t, r, "discord:dm-rpc-alice-2")
			mem2, found, err := lib.ExtractUserMemory(env2.Payload)
			if err != nil || !found || mem2 == nil {
				t.Fatalf("conv 2 recall = %+v found=%v err=%v", mem2, found, err)
			}
			texts2 := memoryEntryTexts(mem2.Entries)
			if !containsString(texts2, alicePersonal1) || !containsString(texts2, sharedNote) {
				t.Fatalf("conv 2 recalled %v, want %q and %q", texts2, alicePersonal1, sharedNote)
			}

			// Conversation for Bob (1002 -> test:adam) sees ONLY sharedNote, never Alice's.
			r.adapter.inbox <- InboundMessage{
				Conversation: "discord:dm-rpc-bob-1",
				Kind:         sessionKindDM,
				AuthorID:     "1002",
				MessageID:    "m-rpc-bob-1",
				Text:         "what is my preferred cluster?",
			}
			_, envBob := waitForSessionTaskReady(t, r, "discord:dm-rpc-bob-1")
			memBob, found, err := lib.ExtractUserMemory(envBob.Payload)
			if err != nil || !found || memBob == nil {
				t.Fatalf("bob recall = %+v found=%v err=%v", memBob, found, err)
			}
			bobTexts := memoryEntryTexts(memBob.Entries)
			if !containsString(bobTexts, sharedNote) || containsString(bobTexts, alicePersonal1) || containsString(bobTexts, alicePersonal2) {
				t.Fatalf("bob recalled %v, want only %q", bobTexts, sharedNote)
			}

			// Forget one personal note by ID.
			forgot := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:   lib.UserMemoryOpForget,
				Task: taskID,
				ID:   personalID1,
			})
			if !forgot.OK || forgot.Removed != 1 {
				t.Fatalf("forget by id = %+v, want removed=1", forgot)
			}
			listAfterForget := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:   lib.UserMemoryOpList,
				Task: taskID,
			})
			if !listAfterForget.OK || len(listAfterForget.Entries) != 1 || listAfterForget.Entries[0].Text != alicePersonal2 {
				t.Fatalf("list after forget = %+v, want only %q", listAfterForget, alicePersonal2)
			}

			// forget_all clears ONLY Alice's personal notes and leaves sharedNote intact.
			forgotAll := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:   lib.UserMemoryOpForgetAll,
				Task: taskID,
			})
			if !forgotAll.OK {
				t.Fatalf("forget_all = %+v", forgotAll)
			}
			listEmpty := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:   lib.UserMemoryOpList,
				Task: taskID,
			})
			if !listEmpty.OK || len(listEmpty.Entries) != 0 {
				t.Fatalf("list after forget_all = %+v, want 0", listEmpty)
			}
			listSharedStill := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
				Op:    lib.UserMemoryOpList,
				Task:  taskID,
				Scope: lib.UserMemoryScopeShared,
			})
			if !listSharedStill.OK || len(listSharedStill.Entries) != 1 || listSharedStill.Entries[0].Text != sharedNote {
				t.Fatalf("shared notes after forget_all = %+v, want [%q]", listSharedStill, sharedNote)
			}

			// Gateway logs must never leak note text or user tags.
			logs := r.logs.String()
			aliceTag := usermemory.UserTag(r.g.ps.Hash("test:bnaylor"))
			for _, sensitive := range []string{alicePersonal1, alicePersonal2, sharedNote, aliceTag} {
				if strings.Contains(logs, sensitive) {
					t.Errorf("gateway logs leaked %q:\n%s", sensitive, logs)
				}
			}
		})
	}
}

func TestUserMemoryRPC_InjectEvalAttributionIsolatesEvalUsersAndFailsClosedUnarmed(t *testing.T) {
	t.Parallel()

	t.Run("armed inject door attributes verified eval principals and isolates eval-user-a vs eval-user-b", func(t *testing.T) {
		t.Parallel()
		mapPath := filepath.Join(t.TempDir(), "inject-principals.txt")
		if err := os.WriteFile(mapPath, []byte("inject:eval-user-a eval:eval-user-a\ninject:eval-user-b eval:eval-user-b\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		r, _, _ := startMemorySessionRig(t, true, func(c *Config) {
			c.InjectListen = "127.0.0.1:0"
			c.InjectToken = "test-inject-token"
			c.InjectPrincipalMapPath = mapPath
		})

		submitInject := func(conv, author, text string) (*SessionRecord, *lib.Envelope) {
			t.Helper()
			principal := r.g.resolveInjectPrincipal(author)
			if principal == "" {
				t.Fatalf("resolveInjectPrincipal(%q) = empty", author)
			}
			pod := "chat-" + strings.TrimPrefix(conv, "inject:")
			rec := &SessionRecord{
				Key:           conv,
				ContextID:     "ctx-" + pod,
				Kind:          injectConversationKind,
				Profile:       sessionProfile,
				SessionRouted: true,
				BusSession:    pod,
				Addressee:     pod,
				PodName:       pod,
			}
			if err := r.g.reg.Put(context.Background(), rec); err != nil {
				t.Fatal(err)
			}
			ts := taskStart{
				Text:      text,
				MessageID: "inj-" + conv,
				Principal: principal,
				Requester: TaskRequester{Backend: injectBackend, Subject: requesterSubject(r.g.ps, injectBackend, author)},
				Authority: BuildAuthority(r.g.ps, func(string) string { return "" }, principal, injectBackend, author, injectVerifiedBy, conv, injectConversationKind, nil, true),
			}
			taskID, ok := r.g.startTaskWith(context.Background(), rec, ts)
			if !ok {
				t.Fatalf("startTaskWith(%s) failed", conv)
			}
			got := streamEnvelopes(t, r.url, lib.TaskInSubject(pod, taskID))
			if len(got) != 1 {
				t.Fatalf("got %d submissions for %s, want 1", len(got), conv)
			}
			updated, err := r.g.reg.Get(context.Background(), conv)
			if err != nil || updated == nil {
				t.Fatalf("reg.Get(%s): %v", conv, err)
			}
			return updated, got[0].env
		}

		// eval-user-a remembers canary-west-7 in conversation 1.
		recA1, envA1 := submitInject("inject:eval-a-1", "eval-user-a", "remember my primary cluster is canary-west-7")
		enA1, found, err := lib.ExtractUserMemoryEnabled(envA1.Payload)
		if err != nil || !found || enA1.State != lib.UserMemoryStateAttributed {
			t.Fatalf("eval-user-a enabled = %+v found=%v err=%v, want attributed", enA1, found, err)
		}
		ansA := sendUserMemoryAskNATS(t, r.url, recA1.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpRemember,
			Task: recA1.ActiveTask.TaskID,
			Text: "primary cluster is canary-west-7",
		})
		if !ansA.OK || ansA.Note == nil {
			t.Fatalf("eval-user-a remember failed: %+v", ansA)
		}

		// eval-user-a recalls canary-west-7 in a separate conversation 2.
		_, envA2 := submitInject("inject:eval-a-2", "eval-user-a", "what is my primary cluster?")
		memA2, found, err := lib.ExtractUserMemory(envA2.Payload)
		if err != nil || !found || memA2 == nil || memA2.State != lib.UserMemoryStateAttributed {
			t.Fatalf("eval-user-a conv 2 recall = %+v found=%v err=%v", memA2, found, err)
		}
		if texts := memoryEntryTexts(memA2.Entries); len(texts) != 1 || texts[0] != "primary cluster is canary-west-7" {
			t.Fatalf("eval-user-a conv 2 entries = %v, want [primary cluster is canary-west-7]", texts)
		}

		// eval-user-b starts a conversation: must NEVER see eval-user-a's note!
		recB1, envB1 := submitInject("inject:eval-b-1", "eval-user-b", "what is my primary cluster?")
		if memB1, found, err := lib.ExtractUserMemory(envB1.Payload); err != nil || found || memB1 != nil {
			t.Fatalf("eval-user-b leaked eval-user-a memory: %+v found=%v err=%v", memB1, found, err)
		}
		ansB := sendUserMemoryAskNATS(t, r.url, recB1.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpRemember,
			Task: recB1.ActiveTask.TaskID,
			Text: "primary cluster is alpha-north-9",
		})
		if !ansB.OK {
			t.Fatalf("eval-user-b remember failed: %+v", ansB)
		}

		// eval-user-b conv 2 recalls only alpha-north-9; eval-user-a conv 3 recalls only canary-west-7.
		_, envB2 := submitInject("inject:eval-b-2", "eval-user-b", "primary cluster?")
		memB2, found, err := lib.ExtractUserMemory(envB2.Payload)
		if err != nil || !found || len(memB2.Entries) != 1 || memB2.Entries[0].Text != "primary cluster is alpha-north-9" {
			t.Fatalf("eval-user-b conv 2 = %+v found=%v err=%v", memB2, found, err)
		}
		_, envA3 := submitInject("inject:eval-a-3", "eval-user-a", "primary cluster?")
		memA3, found, err := lib.ExtractUserMemory(envA3.Payload)
		if err != nil || !found || len(memA3.Entries) != 1 || memA3.Entries[0].Text != "primary cluster is canary-west-7" {
			t.Fatalf("eval-user-a conv 3 = %+v found=%v err=%v", memA3, found, err)
		}
	})

	t.Run("unarmed inject door fails closed and refuses personal remember", func(t *testing.T) {
		t.Parallel()
		r, _, _ := startMemorySessionRig(t, true, nil) // InjectListen == ""
		rec := &SessionRecord{
			Key:           "inject:unarmed-1",
			ContextID:     "ctx-unarmed",
			Kind:          injectConversationKind,
			Profile:       sessionProfile,
			SessionRouted: true,
			BusSession:    "chat-unarmed",
			Addressee:     "chat-unarmed",
			PodName:       "chat-unarmed",
		}
		if err := r.g.reg.Put(context.Background(), rec); err != nil {
			t.Fatal(err)
		}
		ts := taskStart{
			Text:      "remember something",
			MessageID: "inj-unarmed",
			Principal: "eval:eval-user-a",
			Requester: TaskRequester{Backend: injectBackend, Subject: requesterSubject(r.g.ps, injectBackend, "eval-user-a")},
			Authority: BuildAuthority(r.g.ps, func(string) string { return "" }, "eval:eval-user-a", injectBackend, "eval-user-a", injectVerifiedBy, rec.Key, injectConversationKind, nil, true),
		}
		taskID, ok := r.g.startTaskWith(context.Background(), rec, ts)
		if !ok {
			t.Fatal("startTaskWith failed")
		}
		ans := sendUserMemoryAskNATS(t, r.url, rec.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpRemember,
			Task: taskID,
			Text: "should be refused",
		})
		if ans.OK || ans.Error != userMemoryRPCErrPersonalUnattr {
			t.Fatalf("unarmed inject personal remember = %+v, want error %q", ans, userMemoryRPCErrPersonalUnattr)
		}
	})
}

func TestUserMemoryRPC_ScopeAndAuthorizationRefusals(t *testing.T) {
	t.Parallel()

	t.Run("group refuses personal ops but allows shared remember/list/forget", func(t *testing.T) {
		t.Parallel()
		r, _, _ := startMemorySessionRig(t, true, nil)
		r.adapter.inbox <- InboundMessage{
			Conversation: "discord:guild/rpc-group",
			Kind:         sessionKindGroup,
			AuthorID:     "1001",
			MessageID:    "m-grp-rpc-1",
			Text:         "remember team note",
		}
		rec, env := waitForSessionTaskReady(t, r, "discord:guild/rpc-group")
		en, found, err := lib.ExtractUserMemoryEnabled(env.Payload)
		if err != nil || !found || en.State != lib.UserMemoryStateSharedSpace {
			t.Fatalf("group enabled = %+v found=%v err=%v, want shared-space", en, found, err)
		}
		pod := rec.BusSession
		taskID := rec.ActiveTask.TaskID

		for _, op := range []lib.UserMemoryAsk{
			{Op: lib.UserMemoryOpRemember, Task: taskID, Text: "private fact"},
			{Op: lib.UserMemoryOpList, Task: taskID},
			{Op: lib.UserMemoryOpForget, Task: taskID, ID: "n-1"},
			{Op: lib.UserMemoryOpForgetAll, Task: taskID},
		} {
			ans := sendUserMemoryAskNATS(t, r.url, pod, op)
			if ans.OK || ans.Error != userMemoryRPCErrPersonalGroup {
				t.Fatalf("group personal %s = %+v, want %q", op.Op, ans, userMemoryRPCErrPersonalGroup)
			}
		}

		// Shared scope works for remember, list, forget.
		rem := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
			Op:    lib.UserMemoryOpRemember,
			Task:  taskID,
			Text:  "oncall rotates Mondays",
			Scope: lib.UserMemoryScopeShared,
		})
		if !rem.OK || rem.Note == nil {
			t.Fatalf("group shared remember = %+v", rem)
		}
		listed := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
			Op:    lib.UserMemoryOpList,
			Task:  taskID,
			Scope: lib.UserMemoryScopeShared,
		})
		if !listed.OK || len(listed.Entries) != 1 || listed.Entries[0].Text != "oncall rotates Mondays" {
			t.Fatalf("group shared list = %+v", listed)
		}
		forgot := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
			Op:    lib.UserMemoryOpForget,
			Task:  taskID,
			ID:    rem.Note.ID,
			Scope: lib.UserMemoryScopeShared,
		})
		if !forgot.OK || forgot.Removed != 1 {
			t.Fatalf("group shared forget = %+v", forgot)
		}
	})

	t.Run("console refuses personal ops with unattributable notice", func(t *testing.T) {
		t.Parallel()
		r, _, _ := startMemorySessionRig(t, true, nil)
		r.adapter.inbox <- InboundMessage{
			Conversation: "console:rpc-tab-1",
			Kind:         sessionKindDM,
			Backend:      consoleBackend,
			AuthorID:     consoleAuthor,
			MessageID:    "m-console-rpc-1",
			Text:         "remember my cluster",
		}
		rec, _ := waitForSessionTaskReady(t, r, "console:rpc-tab-1")
		ans := sendUserMemoryAskNATS(t, r.url, rec.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpRemember,
			Task: rec.ActiveTask.TaskID,
			Text: "my cluster",
		})
		if ans.OK || ans.Error != userMemoryRPCErrPersonalUnattr {
			t.Fatalf("console personal remember = %+v, want %q", ans, userMemoryRPCErrPersonalUnattr)
		}
	})

	t.Run("pod mismatch, unknown task, ended/detached task, unknown JSON fields, memory off", func(t *testing.T) {
		t.Parallel()
		r, _, _ := startMemorySessionRig(t, true, nil)
		r.adapter.inbox <- InboundMessage{
			Conversation: "discord:dm-rpc-auth",
			Kind:         sessionKindDM,
			AuthorID:     "1001",
			MessageID:    "m-auth-1",
			Text:         "hello",
		}
		rec, _ := waitForSessionTaskReady(t, r, "discord:dm-rpc-auth")
		pod := rec.BusSession
		taskID := rec.ActiveTask.TaskID

		// Wrong pod asking for Alice's active task is refused.
		wrongPod := sendUserMemoryAskNATS(t, r.url, "chat-imposter-9999", lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpList,
			Task: taskID,
		})
		if wrongPod.OK || wrongPod.Error != userMemoryRPCErrNotThisPods {
			t.Fatalf("wrong pod = %+v, want %q", wrongPod, userMemoryRPCErrNotThisPods)
		}

		// Unknown task is refused with the same error (no task-existence oracle).
		unknownTask := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpList,
			Task: "task-does-not-exist",
		})
		if unknownTask.OK || unknownTask.Error != userMemoryRPCErrNotThisPods {
			t.Fatalf("unknown task = %+v, want %q", unknownTask, userMemoryRPCErrNotThisPods)
		}

		// Unknown JSON field (attempting to supply user_id) is rejected.
		raw := []byte(fmt.Sprintf(`{"op":"remember","task":%q,"text":"hi","user_id":"user:victim"}`, taskID))
		if ans := r.g.handleUserMemoryAsk(context.Background(), pod, raw); ans.OK || ans.Error != userMemoryRPCErrMalformed {
			t.Fatalf("unknown field ask = %+v, want malformed", ans)
		}

		// forget_all with shared scope is rejected.
		rawForgetShared := []byte(fmt.Sprintf(`{"op":"forget_all","task":%q,"scope":"shared"}`, taskID))
		if ans := r.g.handleUserMemoryAsk(context.Background(), pod, rawForgetShared); ans.OK || ans.Error != userMemoryRPCErrMalformed {
			t.Fatalf("forget_all shared = %+v, want malformed", ans)
		}

		// Reply subject outside the asking pod's namespace is dropped silently.
		nc, err := connectTest(r.url)
		if err != nil {
			t.Fatal(err)
		}
		defer nc.Close()
		wrongReply := lib.UserMemoryReplySubject("chat-other-pod", nuid.Next())
		sub, err := nc.SubscribeSync(wrongReply)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = sub.Unsubscribe() }()
		_ = nc.Flush()
		payload, _ := lib.MarshalUserMemoryAsk(lib.UserMemoryAsk{Op: lib.UserMemoryOpList, Task: taskID})
		_ = nc.PublishRequest(lib.UserMemoryAskSubject(pod), wrongReply, payload)
		if msg, err := sub.NextMsg(200 * time.Millisecond); err != nats.ErrTimeout {
			t.Fatalf("expected drop on foreign reply subject, got msg=%v err=%v", msg, err)
		}

		// Mark task detached -> refused as ended.
		gotRec, err := r.g.reg.Get(context.Background(), "discord:dm-rpc-auth")
		if err != nil {
			t.Fatal(err)
		}
		gotRec.ActiveTask.Detached = true
		if err := r.g.reg.Put(context.Background(), gotRec); err != nil {
			t.Fatal(err)
		}
		detachedAns := sendUserMemoryAskNATS(t, r.url, pod, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpList,
			Task: taskID,
		})
		if detachedAns.OK || detachedAns.Error != userMemoryRPCErrTurnEnded {
			t.Fatalf("detached task = %+v, want %q", detachedAns, userMemoryRPCErrTurnEnded)
		}

		// MemoryModeOff refuses asks and never attaches UserMemoryEnabledPart.
		rOff, _, _ := startMemorySessionRig(t, false, func(c *Config) {
			c.MemoryMode = MemoryModeOff
		})
		rOff.adapter.inbox <- InboundMessage{
			Conversation: "discord:dm-rpc-off",
			Kind:         sessionKindDM,
			AuthorID:     "1001",
			MessageID:    "m-off-rpc",
			Text:         "hello",
		}
		recOff, envOff := waitForSessionTaskReady(t, rOff, "discord:dm-rpc-off")
		if en, found, err := lib.ExtractUserMemoryEnabled(envOff.Payload); err != nil || found || en != nil {
			t.Fatalf("memory off attached enabled part: %+v found=%v err=%v", en, found, err)
		}
		offAns := sendUserMemoryAskNATS(t, rOff.url, recOff.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpList,
			Task: recOff.ActiveTask.TaskID,
		})
		if offAns.OK || offAns.Error != userMemoryRPCErrDisabled {
			t.Fatalf("memory off ask = %+v, want %q", offAns, userMemoryRPCErrDisabled)
		}
	})

	t.Run("wake and scheduled turns never advertise enabled part and are refused on RPC", func(t *testing.T) {
		t.Parallel()
		r, _, _ := startMemorySessionRig(t, true, nil)

		recWake := &SessionRecord{
			Key: "discord:dm-rpc-wake", ContextID: "ctx-rpc-wake", Kind: sessionKindDM,
			Profile: sessionProfile, SessionRouted: true, BusSession: "chat-rpc-wake", Addressee: "chat-rpc-wake", PodName: "chat-rpc-wake",
		}
		if err := r.g.reg.Put(context.Background(), recWake); err != nil {
			t.Fatal(err)
		}
		tsWake := taskStart{
			Text:      "child returned",
			Role:      taskRoleWake,
			Requester: TaskRequester{Backend: discordBackend, Subject: requesterSubject(r.g.ps, discordBackend, "1001")},
			Authority: BuildAuthority(r.g.ps, func(string) string { return "" }, "test:bnaylor", discordBackend, "1001", "principal-map", recWake.Key, sessionKindDM, nil, true),
		}
		wakeTaskID, ok := r.g.startTaskWith(context.Background(), recWake, tsWake)
		if !ok {
			t.Fatal("wake submit failed")
		}
		wakeEnvs := streamEnvelopes(t, r.url, lib.TaskInSubject(recWake.BusSession, wakeTaskID))
		if en, found, err := lib.ExtractUserMemoryEnabled(wakeEnvs[0].env.Payload); err != nil || found || en != nil {
			t.Fatalf("wake turn carried userMemoryEnabled: %+v found=%v err=%v", en, found, err)
		}
		wakeAns := sendUserMemoryAskNATS(t, r.url, recWake.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpList,
			Task: wakeTaskID,
		})
		if wakeAns.OK || wakeAns.Error != userMemoryRPCErrNotHumanTurn {
			t.Fatalf("wake RPC = %+v, want %q", wakeAns, userMemoryRPCErrNotHumanTurn)
		}

		recSched := &SessionRecord{
			Key: "discord:dm-rpc-sched", ContextID: "ctx-rpc-sched", Kind: sessionKindDM,
			Profile: sessionProfile, SessionRouted: true, BusSession: "chat-rpc-sched", Addressee: "chat-rpc-sched", PodName: "chat-rpc-sched",
		}
		if err := r.g.reg.Put(context.Background(), recSched); err != nil {
			t.Fatal(err)
		}
		tsSched := taskStart{
			Text:      "nightly check",
			Scheduled: true,
			Requester: TaskRequester{Backend: discordBackend, Subject: requesterSubject(r.g.ps, discordBackend, "1001")},
			Authority: BuildAuthority(r.g.ps, func(string) string { return "" }, "test:bnaylor", discordBackend, "1001", "principal-map", recSched.Key, sessionKindDM, nil, true),
		}
		schedTaskID, ok := r.g.startTaskWith(context.Background(), recSched, tsSched)
		if !ok {
			t.Fatal("scheduled submit failed")
		}
		schedEnvs := streamEnvelopes(t, r.url, lib.TaskInSubject(recSched.BusSession, schedTaskID))
		if en, found, err := lib.ExtractUserMemoryEnabled(schedEnvs[0].env.Payload); err != nil || found || en != nil {
			t.Fatalf("scheduled turn carried userMemoryEnabled: %+v found=%v err=%v", en, found, err)
		}
		schedAns := sendUserMemoryAskNATS(t, r.url, recSched.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpList,
			Task: schedTaskID,
		})
		if schedAns.OK || schedAns.Error != userMemoryRPCErrNotHumanTurn {
			t.Fatalf("scheduled RPC = %+v, want %q", schedAns, userMemoryRPCErrNotHumanTurn)
		}
	})

	t.Run("one-shot session turn on fixed-route install (SessionRouted false) can call memory RPC", func(t *testing.T) {
		t.Parallel()
		r, _, _ := startMemorySessionRig(t, true, nil)
		rec := &SessionRecord{
			Key:           "discord:dm-oneshot",
			ContextID:     "ctx-oneshot",
			Kind:          sessionKindDM,
			Profile:       sessionProfile,
			SessionRouted: false,
			BusSession:    "chat-oneshot-1",
			Addressee:     "chat-oneshot-1",
			PodName:       "chat-oneshot-1",
		}
		if err := r.g.reg.Put(context.Background(), rec); err != nil {
			t.Fatal(err)
		}
		ts := taskStart{
			Text:      "remember my preferred region is us-central1",
			MessageID: "m-oneshot-1",
			Principal: "test:bnaylor",
			Requester: TaskRequester{Backend: discordBackend, Subject: requesterSubject(r.g.ps, discordBackend, "1001")},
			Authority: BuildAuthority(r.g.ps, func(string) string { return "" }, "test:bnaylor", discordBackend, "1001", "principal-map", rec.Key, sessionKindDM, nil, true),
		}
		taskID, ok := r.g.startTaskWith(context.Background(), rec, ts)
		if !ok {
			t.Fatal("one-shot startTaskWith failed")
		}
		ans := sendUserMemoryAskNATS(t, r.url, rec.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpRemember,
			Task: taskID,
			Text: "preferred region is us-central1",
		})
		if !ans.OK || ans.Note == nil {
			t.Fatalf("one-shot remember = %+v, want OK", ans)
		}
	})

	t.Run("heavily JSON-escaped list_memories answer trims cleanly under 64 KiB", func(t *testing.T) {
		t.Parallel()
		r, _, _ := startMemorySessionRig(t, true, nil)
		// Each note is 2000 '<' characters, which JSON-escapes to 12,000 bytes
		// ("\u003c"); 8 notes = 16,000 raw bytes (under UserMemoryMaxTotalBytes)
		// but ~96,000 JSON bytes (over UserMemoryAnswerMaxBytes = 64 KiB).
		escapedText := strings.Repeat("<", lib.UserMemoryMaxEntryBytes)
		notes := make([]usermemory.Note, 8)
		for i := range notes {
			notes[i] = usermemory.Note{
				ID:    fmt.Sprintf("n-esc-%d", i),
				Scope: usermemory.NoteScopePersonal,
				Text:  escapedText,
			}
		}
		r.g.userMemoryStore = &fakeUserMemoryStore{
			listScopedFn: func(context.Context, usermemory.Scope, usermemory.NoteScope) ([]usermemory.Note, error) {
				return notes, nil
			},
		}
		r.adapter.inbox <- InboundMessage{
			Conversation: "discord:dm-escaped-rpc",
			Kind:         sessionKindDM,
			AuthorID:     "1001",
			MessageID:    "m-esc-rpc-1",
			Text:         "list my memories",
		}
		rec, _ := waitForSessionTaskReady(t, r, "discord:dm-escaped-rpc")
		ans := sendUserMemoryAskNATS(t, r.url, rec.BusSession, lib.UserMemoryAsk{
			Op:   lib.UserMemoryOpList,
			Task: rec.ActiveTask.TaskID,
		})
		if !ans.OK {
			t.Fatalf("escaped list_memories = %+v, want OK trimmed response", ans)
		}
		if len(ans.Entries) == 0 || len(ans.Entries) >= len(notes) {
			t.Fatalf("escaped list_memories entries = %d, want 1..%d", len(ans.Entries), len(notes)-1)
		}
		raw, err := lib.MarshalUserMemoryAnswer(ans)
		if err != nil || len(raw) > lib.UserMemoryAnswerMaxBytes {
			t.Fatalf("encoded answer len=%d err=%v, want <= %d", len(raw), err, lib.UserMemoryAnswerMaxBytes)
		}
	})
}

var (
	_ UserMemoryResetSink = (*InjectAdapter)(nil)
	_ UserMemoryResetSink = (*sideDoorAdapter)(nil)
)

func postInjectJSON(t *testing.T, baseURL, path, token, body string) (int, []byte) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, baseURL+path, bytes.NewBufferString(body))
	if err != nil {
		t.Fatal(err)
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, raw
}

func waitInjectSessionTask(t *testing.T, rig *injectRig, conv string) (*SessionRecord, *lib.Envelope) {
	t.Helper()
	var rec *SessionRecord
	var env *lib.Envelope
	waitFor(t, "inject session submission for "+conv, func() bool {
		gotRec, err := rig.g.reg.Get(context.Background(), conv)
		if err != nil || gotRec == nil || gotRec.ActiveTask == nil || gotRec.BusSession == "" {
			return false
		}
		got := streamEnvelopes(t, rig.url, lib.TaskInSubject(gotRec.BusSession, gotRec.ActiveTask.TaskID))
		if len(got) == 0 {
			return false
		}
		rec = gotRec
		env = got[0].env
		return true
	})
	return rec, env
}

func TestInjectUserMemoryScopeAndReset(t *testing.T) {
	t.Parallel()

	mapFile := filepath.Join(t.TempDir(), "inject-scope-principal-map")
	fixture := strings.Join([]string{
		"inject:devops-bench eval:devops-bench",
		"inject:eval-user-a eval:eval-user-a",
		"inject:eval-user-b eval:eval-user-b",
	}, "\n") + "\n"
	if err := os.WriteFile(mapFile, []byte(fixture), 0o600); err != nil {
		t.Fatal(err)
	}

	spawn := &fakeSpawner{}
	rig := startInjectRigSpawning(t, func(c *Config) {
		c.DefaultAddressee = RouteSession
		c.SpawnSessions = true
		c.MemoryMode = MemoryModeFile
		c.InjectPrincipalMapPath = mapFile
		c.CapabilityOptional = true
	}, spawn)
	createUserMemoryBucket(t, rig.url)

	// 1. Invalid memoryScope on POST /inject returns 400.
	for _, bad := range []string{"../escape", "UPPER", "has space", strings.Repeat("a", 49)} {
		body := fmt.Sprintf(`{"conversation":"bad-scope","author":"devops-bench","text":"hi","memoryScope":%q}`, bad)
		code, raw := postInjectJSON(t, rig.base, injectPath, injectTestToken, body)
		if code != http.StatusBadRequest {
			t.Fatalf("POST /inject bad memoryScope %q -> %d %s, want 400", bad, code, string(raw))
		}
	}

	// 2. Remember under devops-bench with memoryScope="mc-run-a".
	code, raw := postInjectJSON(t, rig.base, injectPath, injectTestToken,
		`{"conversation":"scope-a-1","author":"devops-bench","text":"remember canary-a","memoryScope":"mc-run-a"}`)
	if code != http.StatusOK {
		t.Fatalf("POST /inject scope-a-1 -> %d %s", code, string(raw))
	}
	recA1, _ := waitInjectSessionTask(t, rig, "inject:scope-a-1")
	remA := sendUserMemoryAskNATS(t, rig.url, recA1.BusSession, lib.UserMemoryAsk{
		Op:   lib.UserMemoryOpRemember,
		Task: recA1.ActiveTask.TaskID,
		Text: "preferred cluster is canary-a",
	})
	if !remA.OK || remA.Note == nil {
		t.Fatalf("remember mc-run-a = %+v", remA)
	}

	// 3. New conversation with SAME author + SAME memoryScope recalls the note.
	code, raw = postInjectJSON(t, rig.base, injectPath, injectTestToken,
		`{"conversation":"scope-a-2","author":"devops-bench","text":"which cluster?","memoryScope":"mc-run-a"}`)
	if code != http.StatusOK {
		t.Fatalf("POST /inject scope-a-2 -> %d %s", code, string(raw))
	}
	_, envA2 := waitInjectSessionTask(t, rig, "inject:scope-a-2")
	memA2, found, err := lib.ExtractUserMemory(envA2.Payload)
	if err != nil || !found || len(memA2.Entries) != 1 || memA2.Entries[0].Text != "preferred cluster is canary-a" {
		t.Fatalf("mc-run-a recall = %+v found=%v err=%v", memA2, found, err)
	}

	// 4. SAME author with DIFFERENT memoryScope ("mc-run-b") and with NO memoryScope see nothing.
	for _, tc := range []struct {
		conv string
		body string
	}{
		{"scope-b-1", `{"conversation":"scope-b-1","author":"devops-bench","text":"which cluster?","memoryScope":"mc-run-b"}`},
		{"scope-bare-1", `{"conversation":"scope-bare-1","author":"devops-bench","text":"which cluster?"}`},
	} {
		code, raw = postInjectJSON(t, rig.base, injectPath, injectTestToken, tc.body)
		if code != http.StatusOK {
			t.Fatalf("POST /inject %s -> %d %s", tc.conv, code, string(raw))
		}
		_, envOther := waitInjectSessionTask(t, rig, "inject:"+tc.conv)
		if memOther, ok, err := lib.ExtractUserMemory(envOther.Payload); err != nil || ok || memOther != nil {
			t.Fatalf("%s leaked mc-run-a note: %+v found=%v err=%v", tc.conv, memOther, ok, err)
		}
	}

	// Seed a bare devops-bench note so we can confirm /memory/reset for mc-run-a leaves it intact.
	recBare, err := rig.g.reg.Get(context.Background(), "inject:scope-bare-1")
	if err != nil || recBare == nil {
		t.Fatalf("get bare rec: %v", err)
	}
	remBare := sendUserMemoryAskNATS(t, rig.url, recBare.BusSession, lib.UserMemoryAsk{
		Op:   lib.UserMemoryOpRemember,
		Task: recBare.ActiveTask.TaskID,
		Text: "bare note stays",
	})
	if !remBare.OK {
		t.Fatalf("remember bare = %+v", remBare)
	}

	// 5. Distinct authors under the SAME memoryScope remain isolated from each other.
	code, raw = postInjectJSON(t, rig.base, injectPath, injectTestToken,
		`{"conversation":"iso-a","author":"eval-user-a","text":"remember alpha","memoryScope":"mc-same"}`)
	if code != http.StatusOK {
		t.Fatalf("POST /inject iso-a -> %d %s", code, string(raw))
	}
	recIsoA, _ := waitInjectSessionTask(t, rig, "inject:iso-a")
	if rem := sendUserMemoryAskNATS(t, rig.url, recIsoA.BusSession, lib.UserMemoryAsk{
		Op: lib.UserMemoryOpRemember, Task: recIsoA.ActiveTask.TaskID, Text: "alpha-only secret",
	}); !rem.OK {
		t.Fatalf("remember iso-a = %+v", rem)
	}
	code, raw = postInjectJSON(t, rig.base, injectPath, injectTestToken,
		`{"conversation":"iso-b","author":"eval-user-b","text":"what cluster?","memoryScope":"mc-same"}`)
	if code != http.StatusOK {
		t.Fatalf("POST /inject iso-b -> %d %s", code, string(raw))
	}
	_, envIsoB := waitInjectSessionTask(t, rig, "inject:iso-b")
	if memB, ok, err := lib.ExtractUserMemory(envIsoB.Payload); err != nil || ok || memB != nil {
		t.Fatalf("eval-user-b leaked eval-user-a note under shared memoryScope: %+v found=%v err=%v", memB, ok, err)
	}

	// 6. POST /memory/reset auth & validation.
	if code, _ := postInjectJSON(t, rig.base, memoryResetPath, "", `{"author":"devops-bench","memoryScope":"mc-run-a"}`); code != http.StatusUnauthorized {
		t.Fatalf("POST /memory/reset without token -> %d, want 401", code)
	}
	getReq, _ := http.NewRequest(http.MethodGet, rig.base+memoryResetPath, nil)
	getReq.Header.Set("Authorization", "Bearer "+injectTestToken)
	getResp, err := http.DefaultClient.Do(getReq)
	if err != nil {
		t.Fatal(err)
	}
	_ = getResp.Body.Close()
	if getResp.StatusCode != http.StatusMethodNotAllowed {
		t.Fatalf("GET /memory/reset -> %d, want 405", getResp.StatusCode)
	}
	for _, badBody := range []string{
		`{}`,
		`{"author":"unmapped"}`,
		`{"author":"devops-bench","memoryScope":"BAD"}`,
		`{"author":"devops-bench","unknown":1}`,
		`{"author":"devops-bench"} trailing`,
	} {
		if code, raw := postInjectJSON(t, rig.base, memoryResetPath, injectTestToken, badBody); code != http.StatusBadRequest {
			t.Fatalf("POST /memory/reset %s -> %d %s, want 400", badBody, code, string(raw))
		}
	}

	// 7. POST /memory/reset clears mc-run-a and leaves bare devops-bench intact.
	code, raw = postInjectJSON(t, rig.base, memoryResetPath, injectTestToken,
		`{"author":"devops-bench","memoryScope":"mc-run-a"}`)
	if code != http.StatusOK {
		t.Fatalf("POST /memory/reset mc-run-a -> %d %s, want 200", code, string(raw))
	}
	var resetResp injectMemoryResetResponse
	if err := json.Unmarshal(raw, &resetResp); err != nil || !resetResp.OK || resetResp.Deleted != 1 {
		t.Fatalf("POST /memory/reset body = %s (parsed %+v, err=%v), want ok=true deleted=1", string(raw), resetResp, err)
	}

	// Re-checking mc-run-a recalls nothing.
	code, raw = postInjectJSON(t, rig.base, injectPath, injectTestToken,
		`{"conversation":"scope-a-3","author":"devops-bench","text":"which cluster?","memoryScope":"mc-run-a"}`)
	if code != http.StatusOK {
		t.Fatalf("POST /inject scope-a-3 -> %d %s", code, string(raw))
	}
	_, envA3 := waitInjectSessionTask(t, rig, "inject:scope-a-3")
	if memA3, ok, err := lib.ExtractUserMemory(envA3.Payload); err != nil || ok || memA3 != nil {
		t.Fatalf("mc-run-a after reset still recalled: %+v found=%v err=%v", memA3, ok, err)
	}

	// Bare devops-bench still recalls its untouched note.
	code, raw = postInjectJSON(t, rig.base, injectPath, injectTestToken,
		`{"conversation":"scope-bare-2","author":"devops-bench","text":"bare?"}`)
	if code != http.StatusOK {
		t.Fatalf("POST /inject scope-bare-2 -> %d %s", code, string(raw))
	}
	_, envBare2 := waitInjectSessionTask(t, rig, "inject:scope-bare-2")
	memBare2, ok, err := lib.ExtractUserMemory(envBare2.Payload)
	if err != nil || !ok || len(memBare2.Entries) != 1 || memBare2.Entries[0].Text != "bare note stays" {
		t.Fatalf("bare devops-bench after mc-run-a reset = %+v found=%v err=%v", memBare2, ok, err)
	}

	// 8. POST /memory/reset when MemoryModeOff returns 200 ok=true deleted=0.
	rigOff := startInjectRigSpawning(t, func(c *Config) {
		c.DefaultAddressee = RouteSession
		c.SpawnSessions = true
		c.MemoryMode = MemoryModeOff
		c.InjectPrincipalMapPath = mapFile
		c.CapabilityOptional = true
	}, &fakeSpawner{})
	code, raw = postInjectJSON(t, rigOff.base, memoryResetPath, injectTestToken,
		`{"author":"devops-bench","memoryScope":"mc-off"}`)
	if code != http.StatusOK {
		t.Fatalf("POST /memory/reset memory off -> %d %s, want 200", code, string(raw))
	}
	var offResp injectMemoryResetResponse
	if err := json.Unmarshal(raw, &offResp); err != nil || !offResp.OK || offResp.Deleted != 0 {
		t.Fatalf("POST /memory/reset off body = %s, want ok=true deleted=0", string(raw))
	}
}
