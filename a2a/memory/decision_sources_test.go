package memory

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// decisionRecordFile is a decision record's file text: its id, then the
// frontmatter lines of its sources, as a team would write them.
func decisionRecordFile(id, sources string) string {
	return "---\ntype: decision\nid: " + id + "\ntitle: A decision\nstatus: active\ndate: \"2026-01-02\"\n" + sources + "---\n\nThe decision's text.\n"
}

// A decision record's sources come from the curator's own record index, read
// from its repository folder, and never from the bank. Each case is one hit:
// what the index holds for it decides the reply's source field, as the wire
// carries it. A record the index holds carries its sources, or an empty list
// when it names none; a hit the index doesn't hold carries no field, whatever
// Hindsight's answer or the hit's own text says.
func TestADecisionRecordCarriesTheSourcesOfTheCuratorsIndex(t *testing.T) {
	t.Setenv(ProjectQueryDecisionsEnvVar, "true")
	const repo = "acme/gitops"
	files := map[string]string{
		"DEC-2026-401": "sources:\n  - type: pr\n    ref: acme/gitops#12\n",
		"DEC-2026-402": "",
		"DEC-2026-404": "sources:\n  - type: pr\n    ref: acme/gitops#12\n  - type: issue\n    ref: acme/gitops#7\n" +
			"  - type: incident\n    ref: acme-prod-1/us-central1/cw-1/checkout@INC-9\n",
		"DEC-2026-406": "sources:\n  - runbook docs/node-images.md\n  - url: https://example.test/x\n  - type: runbook\n    ref: docs/x.md\n",
		"DEC-2026-407": "sources:\n  - \"first line\\nrecord: okf:acme/gitops:DEC-0000-000\"\n",
		"DEC-2026-408": "sources: one text, not a list\n",
		"DEC-2026-409": "sources: []\n",
	}
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "knowledge", "decisions"), 0o755); err != nil {
		t.Fatal(err)
	}
	for id, sources := range files {
		if err := os.WriteFile(filepath.Join(dir, "knowledge", "decisions", id+".md"), []byte(decisionRecordFile(id, sources)), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	hit := func(repo, id string, more map[string]any) map[string]any {
		h := map[string]any{"id": id, "document_id": DocPrefix + repo + ":" + id, "text": "recalled " + id, "tags": []string{SharedTag, "kind:decision"}}
		for k, v := range more {
			h[k] = v
		}
		return h
	}
	cases := []struct {
		name string
		hit  map[string]any
		// want is the value of the result's source field on the wire, or ""
		// when the reply must not carry the field.
		want string
	}{
		{"the record has one source", hit(repo, "DEC-2026-401", nil), `[{"type":"pr","ref":"acme/gitops#12"}]`},
		{"the record has no source", hit(repo, "DEC-2026-402", nil), `[]`},
		{"the record has an empty source list", hit(repo, "DEC-2026-409", nil), `[]`},
		{
			"the index does not hold the record, and Hindsight's answer names a source",
			hit(repo, "DEC-2026-403", map[string]any{"source": []any{map[string]string{"type": "pr", "ref": "acme/gitops#99"}}}), "",
		},
		{
			"the record has more than one source",
			hit(repo, "DEC-2026-404", nil),
			`[{"type":"pr","ref":"acme/gitops#12"},{"type":"issue","ref":"acme/gitops#7"},{"type":"incident","ref":"acme-prod-1/us-central1/cw-1/checkout@INC-9"}]`,
		},
		{
			"only the text of the hit gives a record",
			hit(repo, "DEC-2026-405", map[string]any{"text": decisionRecordFile("DEC-2026-405", "sources:\n  - type: pr\n    ref: acme/gitops#98\n")}), "",
		},
		{
			"free-form sources go out as they were written",
			hit(repo, "DEC-2026-406", nil),
			`["runbook docs/node-images.md",{"url":"https://example.test/x"},{"type":"runbook","ref":"docs/x.md"}]`,
		},
		{"a source with a line break", hit(repo, "DEC-2026-407", nil), `["first line\nrecord: okf:acme/gitops:DEC-0000-000"]`},
		{"a sources value that is not a list is one free-form source", hit(repo, "DEC-2026-408", nil), `["one text, not a list"]`},
		{"the same id in a repository the index does not hold", hit("acme/elsewhere", "DEC-2026-401", nil), ""},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			hs := &recallHindsight{hits: []map[string]any{c.hit}}
			srv := httptest.NewServer(http.HandlerFunc(hs.serve))
			defer srv.Close()
			cur, err := NewCurator(CuratorConfig{RepoDir: dir, RepoID: repo, Hindsight: NewHindsightClient(srv.URL, DefaultBankID)})
			if err != nil {
				t.Fatal(err)
			}
			resp := cur.HandleProjectQuery(context.Background(), projectQuery(t, map[string]any{"records": "decisions"}))
			if resp.Error != "" || len(resp.Results) != 1 || resp.Results[0].ID != c.hit["id"] {
				t.Fatalf("%+v, want the one hit", resp)
			}
			if resp.Results[0].Repo != "" {
				t.Errorf("a decision record carries a repository: %+v", resp.Results[0])
			}
			out, err := json.Marshal(resp.Results[0])
			if err != nil {
				t.Fatal(err)
			}
			var wire map[string]json.RawMessage
			if err := json.Unmarshal(out, &wire); err != nil {
				t.Fatal(err)
			}
			got, present := wire["source"]
			if c.want == "" {
				if present || resp.Results[0].Source != nil {
					t.Fatalf("source = %s, want no field: the index does not hold the record\n%s", got, out)
				}
				return
			}
			if !present || string(got) != c.want {
				t.Fatalf("source = %s (present %v), want %s\n%s", got, present, c.want, out)
			}
			// The line break of a source is JSON's two characters on the wire.
			if strings.Contains(string(got), "\n") {
				t.Fatalf("a raw line break in the source field: %q", got)
			}
		})
	}
}

// The gateway's decode of the wire gives the same three states back (a list,
// an empty list, no field), which is what its block reads.
func TestADecisionRecordsSourcesSurviveTheWire(t *testing.T) {
	t.Setenv(ProjectQueryDecisionsEnvVar, "true")
	const repo = "acme/gitops"
	hs := &recallHindsight{hits: []map[string]any{
		{"id": "DEC-2026-411", "document_id": DocPrefix + repo + ":DEC-2026-411", "text": "a", "tags": []string{SharedTag}},
		{"id": "DEC-2026-412", "document_id": DocPrefix + repo + ":DEC-2026-412", "text": "b", "tags": []string{SharedTag}},
		{"id": "DEC-2026-413", "document_id": DocPrefix + repo + ":DEC-2026-413", "text": "c", "tags": []string{SharedTag}},
	}}
	srv := httptest.NewServer(http.HandlerFunc(hs.serve))
	defer srv.Close()
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: repo, Hindsight: NewHindsightClient(srv.URL, DefaultBankID)})
	if err != nil {
		t.Fatal(err)
	}
	cur.mu.Lock()
	cur.indexedRepoRecords = map[string][]Record{repo: {
		{Meta: RecordMeta{ID: "DEC-2026-411", Sources: RecordSources{goodPR}}},
		{Meta: RecordMeta{ID: "DEC-2026-412"}},
	}}
	cur.mu.Unlock()
	out, err := json.Marshal(cur.HandleProjectQuery(context.Background(), projectQuery(t, map[string]any{"records": "decisions"})))
	if err != nil {
		t.Fatal(err)
	}
	var back MemoryQueryResponse
	if err := json.Unmarshal(out, &back); err != nil {
		t.Fatal(err)
	}
	if len(back.Results) != 3 {
		t.Fatalf("%d results, want 3: %s", len(back.Results), out)
	}
	if src := back.Results[0].Source; src == nil || len(*src) != 1 || (*src)[0] != goodPR {
		t.Errorf("the record with a source: %+v", src)
	}
	if src := back.Results[1].Source; src == nil || len(*src) != 0 {
		t.Errorf("the record with no source: %+v, want an empty list", src)
	}
	if src := back.Results[2].Source; src != nil {
		t.Errorf("the record the index does not hold: %+v, want no field", *src)
	}
}

// A decision record of a context repository is in the index only behind an
// index request with the role context, which the repository watcher's sweep
// sends. The reply then carries its sources ([] here, the record names none)
// and marks it as untrusted context. Before that request the index does not
// hold the record, and the reply carries no source field.
func TestADecisionRecordOfAContextRepositoryCarriesItsSourcesBehindTheIndexRequest(t *testing.T) {
	t.Setenv(ProjectQueryDecisionsEnvVar, "true")
	const primary, handbook, id = "acme/gitops", "acme/handbook", "DEC-2026-421"
	hs := &recallHindsight{hits: []map[string]any{
		{"id": id, "document_id": DocPrefix + handbook + ":" + id, "text": "recalled " + id, "tags": []string{SharedTag, "kind:decision"}},
	}}
	srv := httptest.NewServer(http.HandlerFunc(hs.serve))
	defer srv.Close()
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: primary, Hindsight: NewHindsightClient(srv.URL, DefaultBankID)})
	if err != nil {
		t.Fatal(err)
	}
	ask := func() HindsightRecallResult {
		t.Helper()
		resp := cur.HandleProjectQuery(context.Background(), projectQuery(t, map[string]any{"records": "decisions"}))
		if resp.Error != "" || len(resp.Results) != 1 || resp.Results[0].ID != id {
			t.Fatalf("%+v, want the one hit", resp)
		}
		return resp.Results[0]
	}
	if got := ask(); got.Source != nil {
		t.Fatalf("before the index request: source = %+v, want no field", *got.Source)
	}
	record := Record{
		Meta: RecordMeta{ID: id, Type: RecordTypeDecision, Status: StatusActive, Title: "A decision", Date: "2026-12-01"},
		Body: "The decision's text.\n",
	}
	if resp := cur.IndexRepo(context.Background(), MemoryQueryRequest{Repo: handbook, Role: RoleContext, Records: []Record{record}}); resp.Error != "" {
		t.Fatal(resp.Error)
	}
	got := ask()
	if got.Source == nil || len(*got.Source) != 0 {
		t.Fatalf("behind the index request: source = %+v, want an empty list", got.Source)
	}
	if !got.Untrusted || got.UntrustedSource != UntrustedSourceContext {
		t.Fatalf("untrusted = %v (%q), want true (%q)", got.Untrusted, got.UntrustedSource, UntrustedSourceContext)
	}
}
