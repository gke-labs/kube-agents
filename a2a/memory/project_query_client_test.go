package memory

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// projectReplyBytes is a project reply carrying one record whose text is
// text, as the curator would send it.
func projectReplyBytes(t *testing.T, schema, text string) []byte {
	t.Helper()
	src := []RecordSource{{Type: SourceTypePR, Ref: "acme/app#1"}}
	b, err := json.Marshal(MemoryQueryResponse{Schema: schema, Backend: "hindsight", Bank: ProjectBankID,
		Results: []HindsightRecallResult{{ID: "r1", DocumentID: "okf:acme/app:d1", Repo: "acme/app", Text: text, Source: &src}}})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// serveRepliesOnRawReply answers each project query with every body in
// replies, in order, onto the request's reply subject: a responder that
// answers twice or late, which the server doesn't stop (there is no
// server-enforced single reply on the curator's service replies).
func serveRepliesOnRawReply(t *testing.T, url string, gap time.Duration, replies ...[]byte) chan []byte {
	t.Helper()
	got := make(chan []byte, 1)
	nc := connectAs(t, url, "curator", "c")
	if _, err := nc.Subscribe(SubjectProjectQuery, func(m *nats.Msg) {
		select {
		case got <- m.Data:
		default:
		}
		for i, body := range replies {
			if i > 0 {
				time.Sleep(gap)
			}
			_ = nc.Publish(m.Reply, body)
		}
		_ = nc.Flush()
	}); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return got
}

// The gateway's request crosses accounts and comes back with the curator's
// first reply. A second reply to the same request, sent at once or after the
// first was read, never reaches the caller: the next request gets its own
// answer, not the earlier request's straggler.
func TestRequestProjectQueryKeepsOnlyTheFirstReply(t *testing.T) {
	for _, gap := range []time.Duration{0, 200 * time.Millisecond} {
		t.Run(gap.String(), func(t *testing.T) {
			url := startProjectBus(t, curatorRendersPublish)
			serveRepliesOnRawReply(t, url, gap,
				projectReplyBytes(t, ProjectReplySchema, "first"),
				projectReplyBytes(t, ProjectReplySchema, "second"))
			gw := connectAs(t, url, "gateway", "g")
			for round := range 2 {
				ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
				resp, err := RequestProjectQuery(ctx, gw, ProjectQueryRequest{Query: "who owns the rollout?", Task: "task-1"})
				cancel()
				if err != nil {
					t.Fatalf("round %d: %v", round, err)
				}
				if len(resp.Results) != 1 || resp.Results[0].Text != "first" {
					t.Fatalf("round %d: results %+v, want only the first reply's record", round, resp.Results)
				}
				// Let a late second reply land before the next request.
				time.Sleep(gap + 100*time.Millisecond)
			}
		})
	}
}

// The request carries exactly the agreed fields under the project schema,
// with the query trimmed, so the curator's strict decode takes it.
func TestRequestProjectQuerySendsTheAgreedRequest(t *testing.T) {
	url := startProjectBus(t, curatorRendersPublish)
	got := serveRepliesOnRawReply(t, url, 0, projectReplyBytes(t, ProjectReplySchema, "x"))
	gw := connectAs(t, url, "gateway", "g")
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if _, err := RequestProjectQuery(ctx, gw, ProjectQueryRequest{Schema: "other", Query: "  q  ", MaxRecords: 10, Task: "task-1"}); err != nil {
		t.Fatal(err)
	}
	raw := <-got
	req, err := decodeProjectQuery(raw)
	if err != nil {
		t.Fatalf("the curator's decode refused the request: %v", err)
	}
	if req.Schema != ProjectQuerySchema || req.Query != "q" || req.MaxRecords != 10 || req.Task != "task-1" {
		t.Fatalf("request %+v", req)
	}
}

// The records field goes out as set, in a request the curator's strict decode
// takes, and a request without it is the request as it was: no records key.
func TestRequestProjectQuerySendsTheRecordsField(t *testing.T) {
	url := startProjectBus(t, curatorRendersPublish)
	got := serveRepliesOnRawReply(t, url, 0, projectReplyBytes(t, ProjectReplySchema, "x"))
	gw := connectAs(t, url, "gateway", "g")
	for _, tc := range []struct {
		records, wantBody, wantDecoded string
	}{
		{"", `{"schema":"kube-agents.memory.project-query.v1","query":"q","max_records":10,"task":"task-1"}`, ProjectQueryRecordsProject},
		{ProjectQueryRecordsProject, `{"schema":"kube-agents.memory.project-query.v1","query":"q","max_records":10,"records":"project","task":"task-1"}`, ProjectQueryRecordsProject},
		{ProjectQueryRecordsDecisions, `{"schema":"kube-agents.memory.project-query.v1","query":"q","max_records":10,"records":"decisions","task":"task-1"}`, ProjectQueryRecordsDecisions},
	} {
		// The deadline only ends a hang: the stand-in answers at once.
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		_, err := RequestProjectQuery(ctx, gw, ProjectQueryRequest{Query: "q", MaxRecords: 10, Records: tc.records, Task: "task-1"})
		cancel()
		if err != nil {
			t.Fatalf("records %q: %v", tc.records, err)
		}
		// The stand-in hands the request over before it replies.
		raw := <-got
		if string(raw) != tc.wantBody {
			t.Errorf("records %q: sent %s, want %s", tc.records, raw, tc.wantBody)
		}
		req, err := decodeProjectQuery(raw)
		if err != nil || req.Records != tc.wantDecoded {
			t.Errorf("records %q: the curator's decode read %q, err %v, want %q", tc.records, req.Records, err, tc.wantDecoded)
		}
	}
}

// A reply that isn't the project reply's schema (a shared-path reply) is
// refused, and an empty query is never sent.
func TestRequestProjectQueryRefusesAnotherSchemaAndAnEmptyQuery(t *testing.T) {
	url := startProjectBus(t, curatorRendersPublish)
	got := serveRepliesOnRawReply(t, url, 0, projectReplyBytes(t, MemoryQueryReplySchema, "shared"))
	gw := connectAs(t, url, "gateway", "g")
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if _, err := RequestProjectQuery(ctx, gw, ProjectQueryRequest{Query: " \n "}); err == nil {
		t.Fatal("an empty query was accepted")
	}
	select {
	case <-got:
		t.Fatal("an empty query was published")
	case <-time.After(100 * time.Millisecond):
	}
	if _, err := RequestProjectQuery(ctx, gw, ProjectQueryRequest{Query: "q"}); !errors.Is(err, ErrProjectReplySchema) {
		t.Fatalf("err = %v, want ErrProjectReplySchema", err)
	}
}

// With nothing answering, the request ends at its deadline.
func TestRequestProjectQueryEndsAtItsDeadline(t *testing.T) {
	url := startProjectBus(t, curatorRendersPublish)
	gw := connectAs(t, url, "gateway", "g")
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()
	if _, err := RequestProjectQuery(ctx, gw, ProjectQueryRequest{Query: "q"}); err == nil {
		t.Fatal("no error with nothing answering")
	}
}

// The managed list reads as the credential broker's gate reads it: missing or
// empty is an empty list, any value outside the broker's shape is an error,
// and an entry in that shape gives the key the gate gives it, per forge, each
// once.
func TestConfiguredManagedRepos(t *testing.T) {
	dir := t.TempDir()
	t.Setenv(gitopsStateEnv, dir)
	if got, err := ConfiguredManagedRepos(); err != nil || len(got) != 0 {
		t.Fatalf("missing list: %v %v", got, err)
	}
	write := func(name, v string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name), []byte(v), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for name, v := range map[string]string{"empty": "", "blank": " \n", "an empty array": "[]"} {
		write(defaultManagedReposFile, v)
		if got, err := ConfiguredManagedRepos(); err != nil || len(got) != 0 {
			t.Fatalf("%s: %v %v, want an empty list", name, got, err)
		}
	}
	write(defaultManagedReposFile, `[{"type":"github","url":"https://github.com/Acme/App"},{"type":"github","url":"acme/app"},`+
		`{"type":"gitlab","url":"https://gitlab.example.com/Acme/Infra"},{"type":"github","url":"https://ghe.example.com/acme/web"},`+
		`{"type":"gitlab","url":"https://gitlab.com/acme"},{"type":"gitlab","url":"https://github.com/acme/mistyped"}]`)
	// No served_forges key, as from an operator that predates it: GitHub at
	// the install's host alone, so the GitLab entry doesn't count.
	got, err := ConfiguredManagedRepos()
	if want := []string{"github:github.com/acme/app"}; err != nil || !slices.Equal(got, want) {
		t.Fatalf("a github.com install with no served forges key: %v %v, want %v", got, err, want)
	}
	write(servedForgesStateKey, `["github:github.com","gitlab:gitlab.example.com"]`)
	got, err = ConfiguredManagedRepos()
	if want := []string{"github:github.com/acme/app", "gitlab:gitlab.example.com/acme/infra"}; err != nil || !slices.Equal(got, want) {
		t.Fatalf("a github.com install: %v %v, want %v", got, err, want)
	}
	// A forge the broker isn't handed admits nothing, so its entries don't count.
	write(servedForgesStateKey, `["github:github.com","gitlab:gitlab.com"]`)
	got, err = ConfiguredManagedRepos()
	if want := []string{"github:github.com/acme/app"}; err != nil || !slices.Equal(got, want) {
		t.Fatalf("GitLab served at another host: %v %v, want %v", got, err, want)
	}
	// On a GitHub Enterprise install, the broker keys the enterprise host's
	// entries and skips every github.com one.
	write(githubHostStateKey, "ghe.example.com\n")
	write(servedForgesStateKey, `["github:ghe.example.com","gitlab:gitlab.example.com"]`)
	got, err = ConfiguredManagedRepos()
	if want := []string{"gitlab:gitlab.example.com/acme/infra", "github:ghe.example.com/acme/web"}; err != nil || !slices.Equal(got, want) {
		t.Fatalf("an enterprise install: %v %v, want %v", got, err, want)
	}
	if err := os.Remove(filepath.Join(dir, servedForgesStateKey)); err != nil {
		t.Fatal(err)
	}
	got, err = ConfiguredManagedRepos()
	if want := []string{"github:ghe.example.com/acme/web"}; err != nil || !slices.Equal(got, want) {
		t.Fatalf("an enterprise install with no served forges key: %v %v, want %v", got, err, want)
	}
	// A served_forges value outside the operator's shape makes the list
	// unreadable, rather than counting against a guess.
	for name, v := range map[string]string{
		"broken JSON":         `["github:ghe.example.com"`,
		"null":                `null`,
		"an object":           `{"github":"ghe.example.com"}`,
		"a non-string":        `["github:ghe.example.com",1]`,
		"upper case":          `["GitHub:ghe.example.com"]`,
		"no host":             `["github"]`,
		"a path":              `["github:ghe.example.com/acme"]`,
		"a port":              `["github:ghe.example.com:8443"]`,
		"spaces":              `[" github:ghe.example.com"]`,
		"a trailing dot host": `["github:ghe.example.com."]`,
	} {
		write(servedForgesStateKey, v)
		if got, err := ConfiguredManagedRepos(); err == nil {
			t.Errorf("served forges %s: read as %v, want an error", name, got)
		}
	}
	write(servedForgesStateKey, `[]`)
	if got, err := ConfiguredManagedRepos(); err != nil || len(got) != 0 {
		t.Errorf("no forge served: %v %v, want an empty list", got, err)
	}
	// A key that is there but can't be read is an error, not the default.
	servedPath := filepath.Join(dir, servedForgesStateKey)
	if err := os.Remove(servedPath); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(servedPath, 0o700); err != nil {
		t.Fatal(err)
	}
	if got, err := ConfiguredManagedRepos(); err == nil {
		t.Errorf("an unreadable served forges key: read as %v, want an error", got)
	}
	if err := os.Remove(servedPath); err != nil {
		t.Fatal(err)
	}
	write(servedForgesStateKey, `["github:ghe.example.com","gitlab:gitlab.example.com"]`)
	for name, v := range map[string]string{
		"bare strings":          `["acme/app","https://github.com/acme/web"]`,
		"a bare string beside":  `[{"type":"github","url":"https://github.com/acme/app"},"acme/web"]`,
		"no type":               `[{"url":"https://github.com/acme/app"}]`,
		"no url":                `[{"type":"github"}]`,
		"one repository a line": "acme/app\nacme/web",
		"an object, not a list": `{"type":"github","url":"https://github.com/acme/app"}`,
	} {
		write(defaultManagedReposFile, v)
		if got, err := ConfiguredManagedRepos(); err == nil {
			t.Errorf("%s: read as %v, want an error", name, got)
		}
	}
}

// The project list reads as the credential broker reads it: missing or empty
// is an empty list, a JSON array of {type, url} objects gives each url, and a
// list that can't be read, or holds any other shape, is an error, never a
// list (the broker would let the planner read none of it).
func TestConfiguredProjectRepos(t *testing.T) {
	dir := t.TempDir()
	t.Setenv(gitopsStateEnv, dir)
	if got, err := ConfiguredProjectRepos(); err != nil || len(got) != 0 {
		t.Fatalf("missing list: %v %v", got, err)
	}
	path := filepath.Join(dir, defaultProjectReposFile)
	write := func(v string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(v), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for name, v := range map[string]string{"empty": "", "blank": " \n", "an empty array": "[]"} {
		write(v)
		if got, err := ConfiguredProjectRepos(); err != nil || len(got) != 0 {
			t.Fatalf("%s: %v %v, want an empty list", name, got, err)
		}
	}
	write(`[{"type":"github","url":"https://github.com/acme/plans"},{"type":"github","url":" https://github.com/Acme/Roadmap ","ref":"main"}]`)
	got, err := ConfiguredProjectRepos()
	if err != nil || !slices.Equal(got, []string{"acme/plans", "acme/roadmap"}) {
		t.Fatalf("list: %v %v", got, err)
	}
	// The project list counts only while the broker serves GitHub at
	// github.com, and is unreadable while served_forges is.
	served := filepath.Join(dir, servedForgesStateKey)
	for v, want := range map[string][]string{
		`["github:github.com","gitlab:gitlab.com"]`: {"acme/plans", "acme/roadmap"},
		`["gitlab:gitlab.com"]`:                     nil,
		`[]`:                                        nil,
	} {
		if err := os.WriteFile(served, []byte(v), 0o600); err != nil {
			t.Fatal(err)
		}
		if got, err := ConfiguredProjectRepos(); err != nil || !slices.Equal(got, want) {
			t.Errorf("served forges %s: %v %v, want %v", v, got, err, want)
		}
	}
	if err := os.WriteFile(served, []byte(`"github:github.com"`), 0o600); err != nil {
		t.Fatal(err)
	}
	if got, err := ConfiguredProjectRepos(); err == nil {
		t.Errorf("a served forges value outside its shape: read as %v, want an error", got)
	}
	if err := os.Remove(served); err != nil {
		t.Fatal(err)
	}
	for name, v := range map[string]string{
		"bare strings":          `["acme/plans","https://github.com/acme/other"]`,
		"a bare string beside":  `[{"type":"github","url":"https://github.com/acme/plans"},"acme/other"]`,
		"no type":               `[{"url":"https://github.com/acme/other"}]`,
		"an empty type":         `[{"type":" ","url":"https://github.com/acme/other"}]`,
		"no url":                `[{"type":"github","repo":"acme/other"}]`,
		"a url that isn't text": `[{"type":"github","url":7}]`,
		"one repository a line": "acme/plans\nacme/other",
		"an object, not a list": `{"type":"github","url":"https://github.com/acme/other"}`,
		"truncated JSON":        `[{"type":"github","url":"https://github.com/acme/plans"}`,
		"a null entry":          `[null]`,
		"a nested list":         `[[{"type":"github","url":"https://github.com/acme/other"}]]`,
	} {
		write(v)
		if got, err := ConfiguredProjectRepos(); err == nil {
			t.Errorf("%s: read as %v, want an error", name, got)
		}
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(path, 0o700); err != nil {
		t.Fatal(err)
	}
	if got, err := ConfiguredProjectRepos(); err == nil {
		t.Fatalf("an unreadable list read as %v, want an error", got)
	}
}

// TestConfiguredProjectReposCountsWhatTheBrokerKeysForGitHub pins entries in
// the broker's shape that don't count, so the list reads but none of them is
// returned: those the broker leaves out of the planner's github.com reads, and
// a type padded with spaces, which the broker strips and keys but the gateway
// leaves out (it fails closed).
func TestConfiguredProjectReposCountsWhatTheBrokerKeysForGitHub(t *testing.T) {
	dir := t.TempDir()
	t.Setenv(gitopsStateEnv, dir)
	write := func(name, v string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name), []byte(v), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	rendered := `{"type":"github","url":"https://github.com/acme/plans"}`
	for name, entry := range map[string]string{
		"another forge's type on a github.com url": `{"type":"gitlab","url":"https://github.com/acme/other"}`,
		"github typed in another case":             `{"type":"GitHub","url":"https://github.com/acme/other"}`,
		"github typed with a space":                `{"type":" github","url":"https://github.com/acme/other"}`,
		"a github.com spelling the broker refuses": `{"type":"github","url":"https://www.github.com/acme/other"}`,
		"an enterprise url typed github":           `{"type":"github","url":"https://ghe.example.com/acme/other"}`,
		"a group, not a repository":                `{"type":"github","url":"https://github.com/acme"}`,
		"three segments":                           `{"type":"github","url":"https://github.com/acme/other/tree"}`,
		"a gitlab project":                         `{"type":"gitlab","url":"https://gitlab.com/acme/other"}`,
	} {
		write(defaultProjectReposFile, "["+rendered+","+entry+"]")
		if got, err := ConfiguredProjectRepos(); err != nil || !slices.Equal(got, []string{"acme/plans"}) {
			t.Errorf("%s: read as %v %v, want only acme/plans", name, got, err)
		}
	}

	write(defaultProjectReposFile, "["+rendered+"]")
	for _, host := range []string{"", "github.com", "GitHub.com\n", "www.github.com", "not a host", "localhost"} {
		write(githubHostStateKey, host)
		if got, err := ConfiguredProjectRepos(); err != nil || !slices.Equal(got, []string{"acme/plans"}) {
			t.Errorf("github_host %q: read as %v %v, want acme/plans", host, got, err)
		}
	}
	// On a GitHub Enterprise install the broker skips every github.com slug,
	// so nothing on the list counts.
	// Trimmed as Python's str.strip() trims, separators U+001C-U+001F
	// included, so the broker's enterprise host is the gateway's too.
	// A host with a non-ASCII letter is github.com, as the broker reads it:
	// Go would fold gİe to gie, Python keeps it a host its check refuses.
	write(githubHostStateKey, "gİe.example.com")
	if got, err := ConfiguredProjectRepos(); err != nil || !slices.Equal(got, []string{"acme/plans"}) {
		t.Errorf("github_host gİe.example.com: read as %v %v, want acme/plans", got, err)
	}
	// The Kelvin sign (U+212A) is the one non-ASCII letter Python lower-cases
	// to ASCII (k), so the broker reads ghe.\u212a8s.example.com as an
	// enterprise host, and so must the gateway.
	for _, host := range []string{"ghe.example.com\n", "ghe.example.com\x1c", "\x1fghe.example.com", "ghe.\u212a8s.example.com", "GHE.\u212a8S.example.com"} {
		write(githubHostStateKey, host)
		if got, err := ConfiguredProjectRepos(); err != nil || len(got) != 0 {
			t.Errorf("an enterprise install (%q): read as %v %v, want nothing", host, got, err)
		}
	}
}

// A served_forges value that can't be read makes both lists unreadable, even
// when a list is missing, empty or yields no key, so the refusal names the
// broken key rather than reading as an unlisted repository.
func TestAnUnreadableServedForgesKeyFailsAListThatYieldsNoKey(t *testing.T) {
	for name, list := range map[string]string{
		"missing":           "",
		"empty":             `[]`,
		"only skipped keys": `[{"type":"github","url":"https://github.com/acme/app?x=1"}]`,
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			t.Setenv("GITOPS_STATE_PATH", dir)
			if err := os.WriteFile(filepath.Join(dir, servedForgesStateKey), []byte("junk"), 0o600); err != nil {
				t.Fatal(err)
			}
			if list != "" {
				for _, f := range []string{"managed_repos", "project_repos"} {
					if err := os.WriteFile(filepath.Join(dir, f), []byte(list), 0o600); err != nil {
						t.Fatal(err)
					}
				}
			}
			if got, err := ConfiguredManagedRepos(); err == nil {
				t.Errorf("managed list: read as %v, want an error", got)
			}
			if got, err := ConfiguredProjectRepos(); err == nil {
				t.Errorf("project list: read as %v, want an error", got)
			}
		})
	}
}
