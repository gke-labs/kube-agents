package memory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go"
	"golang.org/x/sync/errgroup"
)

// The project memory query (slice 2 of the project planner). The gateway asks
// it on behalf of the named planner profile; the curator answers from
// ProjectBankID, or, for a request whose records field says decisions, with
// the shared bank's records under the shared tag (the decision records,
// answerDecisionRecords), which is off unless ProjectQueryDecisionsEnvVar
// turns it on. Its subject, request and reply are separate from
// a2a.memory.query's, and a request names no bank and no tag: the curator
// fixes both for each kind of record.
const (
	// SubjectProjectQuery is the project memory query's request/reply subject.
	SubjectProjectQuery = "a2a.memory.project"
	// ProjectQuerySchema is the only request schema the curator accepts on it.
	ProjectQuerySchema = "kube-agents.memory.project-query.v1"
	// ProjectReplySchema marks a reply as the project query's, so the gateway
	// refuses a shared-path reply arriving on this subject.
	ProjectReplySchema = "kube-agents.memory.project-reply.v1"

	// ProjectQueryRecordsProject and ProjectQueryRecordsDecisions are the two
	// values a request's records field takes: the project records of the
	// listed project repositories, or the shared bank's records under the
	// shared tag (the decision records). A request without the field asks for
	// ProjectQueryRecordsProject.
	ProjectQueryRecordsProject   = "project"
	ProjectQueryRecordsDecisions = "decisions"

	// projectBackendOff and projectBackendHindsight are the backend a project
	// reply names: off when nothing is asked of Hindsight, hindsight when the
	// answer is its recall.
	projectBackendOff       = "off"
	projectBackendHindsight = "hindsight"

	maxProjectRequestBytes    = 8 << 10
	maxProjectQueryBytes      = 2 << 10
	maxProjectTaskBytes       = 256
	maxProjectResultTextBytes = 4 << 10
	maxProjectRecords         = 10
	defaultProjectRecords     = 5

	// ProjectQueryEnvVar, "true", is the operator's switch for the curator to
	// answer SubjectProjectQuery (projectQueryEnabled).
	ProjectQueryEnvVar = "CURATOR_PROJECT_QUERY"
	// ProjectQueryDecisionsEnvVar, "true", lets the project query answer
	// decision records (projectQueryDecisionsEnabled). No operator renders it.
	ProjectQueryDecisionsEnvVar = "CURATOR_PROJECT_QUERY_DECISIONS"

	projectQueryTimeout = 10 * time.Second

	// serviceImportReplyPrefix starts the reply subject the NATS server mints
	// in the exporting account for a request imported from another one.
	serviceImportReplyPrefix = "_R_."

	// projectSourcesMetadataKey holds a project document's sources, as JSON,
	// in its Hindsight metadata (RetainProjectRecord).
	projectSourcesMetadataKey = "sources"
)

// ProjectQueryRequest is the project memory query. It names no repository,
// tags, bank or action: the curator searches every repository the install's
// project_repos lists, or the decision records, with tags it fixes itself.
type ProjectQueryRequest struct {
	Schema     string `json:"schema"`
	Query      string `json:"query"`
	MaxRecords int    `json:"max_records,omitempty"`
	// Records says which records the query answers: ProjectQueryRecordsProject
	// (also when absent, empty or null) or ProjectQueryRecordsDecisions. Any
	// other value is refused.
	Records string `json:"records,omitempty"`
	// Task is the asking task's id, for the curator's log line only, so it
	// must look like one (reProjectTaskID): free text never reaches a log.
	Task string `json:"task,omitempty"`
}

// decodeProjectQuery reads a request strictly: one JSON object, no field the
// schema doesn't name, the exact schema, and every field within its cap.
func decodeProjectQuery(raw []byte) (ProjectQueryRequest, error) {
	var req ProjectQueryRequest
	if len(raw) > maxProjectRequestBytes {
		return req, fmt.Errorf("request exceeds %d bytes", maxProjectRequestBytes)
	}
	// encoding/json matches keys case-insensitively and keeps the last of a
	// repeated key, which DisallowUnknownFields lets through; strict here
	// means each key exactly as the schema spells it, once.
	if err := checkProjectQueryKeys(raw); err != nil {
		return req, err
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil {
		return ProjectQueryRequest{}, fmt.Errorf("invalid request: %w", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return ProjectQueryRequest{}, errors.New("invalid request: trailing data after the object")
	}
	if req.Schema != ProjectQuerySchema {
		return ProjectQueryRequest{}, fmt.Errorf("unsupported schema %q", req.Schema)
	}
	req.Query = strings.TrimSpace(req.Query)
	switch {
	case req.Query == "":
		return ProjectQueryRequest{}, errors.New("query is required")
	case len(req.Query) > maxProjectQueryBytes:
		return ProjectQueryRequest{}, fmt.Errorf("query exceeds %d bytes", maxProjectQueryBytes)
	case req.MaxRecords < 0 || req.MaxRecords > maxProjectRecords:
		return ProjectQueryRequest{}, fmt.Errorf("max_records must be between 0 and %d", maxProjectRecords)
	case req.Records != "" && req.Records != ProjectQueryRecordsProject && req.Records != ProjectQueryRecordsDecisions:
		return ProjectQueryRequest{}, fmt.Errorf("records must be %q or %q", ProjectQueryRecordsProject, ProjectQueryRecordsDecisions)
	case len(req.Task) > maxProjectTaskBytes:
		return ProjectQueryRequest{}, fmt.Errorf("task exceeds %d bytes", maxProjectTaskBytes)
	case req.Task != "" && !reProjectTaskID.MatchString(req.Task):
		return ProjectQueryRequest{}, errors.New("task is not a task id")
	}
	if req.MaxRecords == 0 {
		req.MaxRecords = defaultProjectRecords
	}
	if req.Records == "" {
		req.Records = ProjectQueryRecordsProject
	}
	return req, nil
}

// reProjectTaskID is the shape of a task id the project query logs.
var reProjectTaskID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]*$`)

// projectQueryKeys are the request's keys, spelled exactly.
var projectQueryKeys = map[string]bool{"schema": true, "query": true, "max_records": true, "records": true, "task": true}

// checkProjectQueryKeys refuses a request whose top-level object has a key
// not spelled exactly as the schema names it, or any key twice.
func checkProjectQueryKeys(raw []byte) error {
	dec := json.NewDecoder(bytes.NewReader(raw))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return errors.New("invalid request: not a JSON object")
	}
	seen := map[string]bool{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return fmt.Errorf("invalid request: %w", err)
		}
		key, _ := tok.(string)
		if !projectQueryKeys[key] {
			return fmt.Errorf("invalid request: unknown field %q", key)
		}
		if seen[key] {
			return fmt.Errorf("invalid request: field %q repeated", key)
		}
		seen[key] = true
		var skip json.RawMessage
		if err := dec.Decode(&skip); err != nil {
			return fmt.Errorf("invalid request: %w", err)
		}
	}
	return nil
}

// configuredProjectRepoKeys is the canonical key of every repository the
// install's project_repos lists, deduplicated, in list order.
func configuredProjectRepoKeys() ([]string, error) {
	entries, err := configuredProjectEntries()
	if err != nil {
		return nil, err
	}
	var keys []string
	for _, entry := range entries {
		if key := CanonicalRepoID(entry); key != "" && !slices.Contains(keys, key) {
			keys = append(keys, key)
		}
	}
	return keys, nil
}

// HandleProjectQuery answers one project memory query from ProjectBankID: the
// active records of every listed project repository, each with its
// repository, tags, text (capped) and sources as indexed. With no Hindsight,
// or no project repository listed, project memory is off: backend "off" and
// no results. A request for decision records is answered by
// answerDecisionRecords instead, whatever the project repository list holds.
// Logs carry ids and counts only, never the query, text or tags.
func (c *Curator) HandleProjectQuery(ctx context.Context, raw []byte) MemoryQueryResponse {
	resp := MemoryQueryResponse{Schema: ProjectReplySchema, Bank: ProjectBankID, Results: []HindsightRecallResult{}}
	req, err := decodeProjectQuery(raw)
	if err != nil {
		resp.Error = err.Error()
		c.log.Info("curator: project query refused", "reason", "decode")
		return resp
	}
	if req.Records == ProjectQueryRecordsDecisions {
		return c.answerDecisionRecords(ctx, resp, req.Query, req.MaxRecords, req.Task)
	}
	if c.cfg.Hindsight == nil {
		resp.Backend = "off"
		return resp
	}
	repos, err := configuredProjectRepoKeys()
	if err != nil {
		resp.Error = "the project repository list could not be read"
		c.log.Warn("curator: project query refused", "task", req.Task, "reason", "project list unreadable")
		return resp
	}
	if len(repos) == 0 {
		resp.Backend = "off"
		return resp
	}
	resp.Backend = "hindsight"
	recalled, reason := recallProjectRepos(ctx, c.cfg.Hindsight, req.Query, repos)
	if reason != "" {
		resp.Error = "project recall failed"
		c.log.Warn("curator: project recall failed", "task", req.Task, "reason", reason)
		return resp
	}
	for i, repo := range repos {
		if len(resp.Results) >= req.MaxRecords {
			break
		}
		repoTag := ProjectTagPrefix + repo
		hits, sources := recalled[i].hits, recalled[i].sources
		prefix := DocPrefix + repo + ":"
		for _, hit := range hits {
			if len(resp.Results) >= req.MaxRecords {
				break
			}
			// Belt and braces over the bank's own filter: a hit is this
			// repository's active project document, or it isn't returned.
			if !strings.HasPrefix(hit.DocumentID, prefix) || !slices.Contains(hit.Tags, repoTag) ||
				!slices.Contains(hit.Tags, "status:"+string(StatusActive)) {
				continue
			}
			src, ok := sources[hit.DocumentID]
			if !ok {
				src = []RecordSource{}
			}
			resp.Results = append(resp.Results, HindsightRecallResult{
				ID:         hit.ID,
				DocumentID: hit.DocumentID,
				Repo:       repo,
				Tags:       hit.Tags,
				Text:       capUTF8(hit.Text, maxProjectResultTextBytes),
				Source:     &src,
			})
		}
	}
	c.log.Info("curator: project query answered", "task", req.Task, "repos", len(repos), "results", len(resp.Results))
	return resp
}

// answerDecisionRecords answers a project query that asks for decision
// records: the shared bank's records under the shared tag, with or without a
// project repository listed. The bank and the tag are fixed here; of the
// request, only the query text, the record cap and the task id (for the log)
// get in. The bank is the shared bank's fixed name, not the bank the curator's
// Hindsight client was started with, which HandleQuery reads. The hits take
// the passes the shared query's Hindsight recall takes (HandleQuery): a
// project record is never answered, and a record from an untrusted source is
// framed as data. A hit carries no repository, which is a project record's
// field. Its sources come from the curator's own record index, never from the
// bank, which holds none for a shared record: the sources of the record a hit
// resolves to (lookupRecordForRecallResult), [] when that record names none,
// and no field at all for a hit the index doesn't hold. A record that only a
// hit's text gives (the frame pass's parse) is not one the index holds. The
// index is the curator's records at query time (its files, and what index
// requests left in memory), so it can be newer or older than the bank's
// document. With the branch switched off
// (projectQueryDecisionsEnabled), or with no Hindsight, the answer is backend
// "off" and says no more.
func (c *Curator) answerDecisionRecords(ctx context.Context, resp MemoryQueryResponse, query string, maxRecords int, task string) MemoryQueryResponse {
	resp.Bank = DefaultBankID
	if !projectQueryDecisionsEnabled() || c.cfg.Hindsight == nil {
		resp.Backend = projectBackendOff
		return resp
	}
	resp.Backend = projectBackendHindsight
	hits, err := c.cfg.Hindsight.RecallScoped(ctx, DefaultBankID, RecallQuery{
		Query: query, Tags: []string{SharedTag}, TagsMatch: tagsMatchAllStrict,
	})
	if err != nil {
		resp.Error = "decision recall failed"
		c.log.Warn("curator: decision recall failed", "task", task, "reason", "recall")
		return resp
	}
	// With no hit, neither pass has a record to look up, and the index (a
	// read of the curator's records) is not built.
	if len(hits) > 0 {
		// The index HandleQuery gives the same two passes.
		_, byID, byDocID := c.queryRecordIndex()
		hits = dropProjectRecallResults(hits, c.cfg.RepoID, byID, byDocID)
		if len(hits) > maxRecords {
			hits = hits[:maxRecords]
		}
		if len(hits) > 0 {
			resp.Results = FrameRecallResultsForRepo(hits, c.cfg.RepoID, byID, byDocID)
			for i, hit := range hits {
				if rec, ok := lookupRecordForRecallResult(hit, c.cfg.RepoID, byID, byDocID); ok {
					src := append([]RecordSource{}, rec.Meta.Sources...)
					resp.Results[i].Source = &src
				}
			}
		}
	}
	c.log.Info("curator: project query answered", "task", task, "records", ProjectQueryRecordsDecisions, "results", len(resp.Results))
	return resp
}

// projectRecallConcurrency bounds how many project repositories one query
// recalls at once. The gateway waits 3 s for the answer before a planner
// task starts without it, so the repositories are asked side by side rather
// than in turn: the answer takes about one recall and one document list, not
// one per repository. The handler's own deadline (projectQueryTimeout) still
// caps the whole query.
const projectRecallConcurrency = 4

// projectRepoRecall is one repository's active hits and, when it has any,
// its documents' sources.
type projectRepoRecall struct {
	hits    []HindsightRecallResult
	sources map[string][]RecordSource
}

// recallProjectRepos recalls every repository in repos from ProjectBankID,
// projectRecallConcurrency at a time, and answers them in repos' order. The
// first failure stops the rest and is named ("recall" or "document list");
// nothing is answered then.
func recallProjectRepos(ctx context.Context, hs *HindsightClient, query string, repos []string) ([]projectRepoRecall, string) {
	out := make([]projectRepoRecall, len(repos))
	reasons := make([]string, len(repos))
	g, ctx := errgroup.WithContext(ctx)
	g.SetLimit(projectRecallConcurrency)
	for i, repo := range repos {
		g.Go(func() error {
			repoTag := ProjectTagPrefix + repo
			hits, err := hs.RecallScoped(ctx, ProjectBankID, RecallQuery{
				Query: query, Tags: []string{repoTag, "status:" + string(StatusActive)}, TagsMatch: tagsMatchAllStrict,
			})
			if err != nil {
				reasons[i] = "recall"
				return err
			}
			if len(hits) == 0 {
				return nil
			}
			sources, err := projectDocumentSources(ctx, hs, repoTag)
			if err != nil {
				reasons[i] = "document list"
				return err
			}
			out[i] = projectRepoRecall{hits: hits, sources: sources}
			return nil
		})
	}
	if g.Wait() != nil {
		for _, why := range reasons {
			if why != "" {
				return nil, why
			}
		}
		return nil, "recall"
	}
	return out, ""
}

// projectDocumentSources maps each project document of one repository to the
// sources RetainProjectRecord stored with it. A document whose metadata holds
// none, or holds them unreadably, maps to no entry, which the caller answers
// as an empty list: the gateway refuses that record as having no source.
func projectDocumentSources(ctx context.Context, hs *HindsightClient, repoTag string) (map[string][]RecordSource, error) {
	docs, err := hs.ListDocumentsTagged(ctx, ProjectBankID, []string{repoTag})
	if err != nil {
		return nil, err
	}
	out := make(map[string][]RecordSource, len(docs))
	for _, doc := range docs {
		raw, ok := doc.DocumentMetadata[projectSourcesMetadataKey]
		if !ok {
			continue
		}
		var src []RecordSource
		if json.Unmarshal([]byte(raw), &src) != nil || src == nil {
			continue
		}
		out[doc.ID] = src
	}
	return out, nil
}

// capUTF8 cuts s to at most n bytes without splitting a rune.
func capUTF8(s string, n int) string {
	if len(s) <= n {
		return s
	}
	cut := n
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut]
}

// projectQueryEnabled reports whether the operator rendered the switch that
// lets the curator answer the project query. The operator sets it only with
// the curator's publish on the service replies (_R_.>), so the curator never
// takes requests it has no grant to answer.
func projectQueryEnabled() bool {
	return os.Getenv(ProjectQueryEnvVar) == "true"
}

// projectQueryDecisionsEnabled reports whether the project query answers
// decision records (answerDecisionRecords). It is off unless the curator's
// environment sets ProjectQueryDecisionsEnvVar to exactly "true", the one
// value projectQueryEnabled takes. No operator renders the variable, so no
// install answers decision records unless someone sets it on the curator by
// hand. Off, a request for decision records gets backend "off" and no record,
// and nothing is asked of Hindsight. Project records are answered the same
// either way.
func projectQueryDecisionsEnabled() bool {
	return os.Getenv(ProjectQueryDecisionsEnvVar) == "true"
}

// handleProjectQueryMsg answers one request on SubjectProjectQuery. A message
// on any other subject, or with nowhere to reply, is dropped.
func (c *Curator) handleProjectQueryMsg(ctx context.Context, msg *nats.Msg) {
	// The reply subject must be one the server minted for an imported
	// request (_R_.): the gateway's request crosses from TRUSTED, and the
	// curator's publish on _R_.> is for exactly those replies. The server
	// holds the curator to _R_.> and its memory reply namespace; this keeps
	// a project answer out of the reply namespace too.
	if msg == nil || msg.Subject != SubjectProjectQuery || !strings.HasPrefix(msg.Reply, serviceImportReplyPrefix) {
		return
	}
	qCtx, cancel := context.WithTimeout(ctx, projectQueryTimeout)
	defer cancel()
	raw, err := json.Marshal(c.HandleProjectQuery(qCtx, msg.Data))
	if err != nil {
		c.log.Warn("curator: project reply not encoded")
		return
	}
	if msg.Respond(raw) != nil {
		c.log.Warn("curator: project reply not sent")
	}
}
