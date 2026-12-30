package memory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"reflect"
	"strings"
	"time"
)

const (
	defaultHindsightTimeout = 45 * time.Second
	maxHindsightRespBytes   = 4 << 20
	maxContextTitleLen      = 200
	documentsPageSize       = 100
	defaultRecallBudget     = "low"
	defaultRecallMaxTokens  = 2048

	// tagsMatchAnyStrict matches a memory carrying any of the query's tags
	// and excludes untagged ones; tagsMatchAllStrict needs every tag.
	tagsMatchAnyStrict = "any_strict"
	tagsMatchAllStrict = "all_strict"
	// updateModeReplace makes a retain with a document id replace that
	// document rather than add to it.
	updateModeReplace = "replace"

	// Hindsight bank config endpoint path and JSON payload keys used by
	// EnsureBankConfig.
	hindsightConfigPath                 = "/config"
	hindsightFieldMission               = "mission"
	hindsightFieldRetainStrategies      = "retain_strategies"
	hindsightFieldRetainDefaultStrategy = "retain_default_strategy"
	hindsightFieldUpdates               = "updates"

	bankReflectMission = "The decision register of a Kubernetes platform team. " +
		"Each memory is a recorded infrastructure decision or a lesson learned from a fixed incident, " +
		"with its identifier, status (proposed, active, rejected, superseded), and pull request. " +
		"Answer by citing record identifiers and pull requests; prefer active records over " +
		"superseded or rejected ones and warn when a record is still proposed."
)

// defaultRecallTypes are the memory types a recall searches when the query
// names none: the decision bank's verbatim units.
var defaultRecallTypes = []string{"world", "experience"}

// HindsightStatusError records a non-2xx HTTP status from Hindsight so callers
// can distinguish 404 (unprovisioned bank or already-deleted document) from
// transport or server failures while preserving the standard error message.
type HindsightStatusError struct {
	Method     string
	Path       string
	StatusCode int
	Body       string
}

func (e *HindsightStatusError) Error() string {
	return fmt.Sprintf("hindsight %s %s returned %d: %s", e.Method, e.Path, e.StatusCode, e.Body)
}

// IsHindsightNotFound reports whether err represents an HTTP 404 from Hindsight.
func IsHindsightNotFound(err error) bool {
	var se *HindsightStatusError
	return errors.As(err, &se) && se.StatusCode == http.StatusNotFound
}

// HindsightClient manages the kube-agents-decisions bank over Hindsight's REST API.
type HindsightClient struct {
	apiRoot    string
	baseURL    string
	bankID     string
	httpClient *http.Client
}

// HindsightRecallResult represents one retrieved memory chunk from Hindsight.
type HindsightRecallResult struct {
	ID              string   `json:"id"`
	DocumentID      string   `json:"document_id"`
	Text            string   `json:"text"`
	Tags            []string `json:"tags"`
	Untrusted       bool     `json:"untrusted,omitempty"`
	UntrustedSource string   `json:"untrusted_source,omitempty"`
	// Type is the memory unit's type (world, experience, observation).
	Type string `json:"type,omitempty"`
	// MentionedAt is when the memory was ingested, as Hindsight reports it.
	MentionedAt string `json:"mentioned_at,omitempty"`
	// Repo and Source are the project query's own fields. On a project record
	// (HandleProjectQuery) they are the record's repository, and its sources
	// as indexed: Source is always present there, [] when the record has
	// none. On a decision record (answerDecisionRecords) Repo is empty, and
	// Source is the sources of the record in the curator's own index, [] when
	// that record names none, and absent when the index doesn't hold the
	// record. The shared path leaves both empty, and nothing Hindsight
	// answers sets them (RecallScoped clears them).
	Repo   string          `json:"repo,omitempty"`
	Source *[]RecordSource `json:"source,omitempty"`
}

// RecallQuery is one recall against a bank: the query text, the tags a hit
// may carry and how they match, the memory types to search, and the budget.
// Zero fields take RecallBank's defaults.
type RecallQuery struct {
	Query     string
	Tags      []string
	TagsMatch string
	Types     []string
	Budget    string
	MaxTokens int
}

// RetainItem is one memory to write: its text and the scope it is filed
// under (tags, and the observation scopes Hindsight consolidates it within),
// the bank's retain strategy to extract it with, and a document id that
// makes a rewrite of the same item replace rather than duplicate it.
type RetainItem struct {
	Content           string
	DocumentID        string
	Context           string
	Tags              []string
	ObservationScopes [][]string
	Strategy          string
	Metadata          map[string]string
	Timestamp         string
}

// HindsightDocument represents one document summary from GET /documents.
type HindsightDocument struct {
	ID               string            `json:"id"`
	Tags             []string          `json:"tags"`
	TextLength       int               `json:"text_length"`
	DocumentMetadata map[string]string `json:"document_metadata"`
}

// NewHindsightClient constructs a client for the given Hindsight API URL and bank ID.
func NewHindsightClient(apiURL, bankID string) *HindsightClient {
	if bankID == "" {
		bankID = DefaultBankID
	}
	root := strings.TrimRight(apiURL, "/")
	return &HindsightClient{
		apiRoot: root,
		baseURL: root + "/v1/default/banks/" + url.PathEscape(bankID),
		bankID:  bankID,
		httpClient: &http.Client{
			Timeout: defaultHindsightTimeout,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}
}

func (h *HindsightClient) bankURL(bankID string) string {
	if bankID == "" || bankID == h.bankID || h.apiRoot == "" {
		return h.baseURL
	}
	return h.apiRoot + "/v1/default/banks/" + url.PathEscape(bankID)
}

func (h *HindsightClient) doBankJSON(ctx context.Context, bankID, method, path string, reqBody, respBody any) error {
	var bodyReader io.Reader
	if reqBody != nil {
		raw, err := json.Marshal(reqBody)
		if err != nil {
			return fmt.Errorf("marshal request: %w", err)
		}
		bodyReader = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, h.bankURL(bankID)+path, bodyReader)
	if err != nil {
		return err
	}
	if reqBody != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := h.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("hindsight %s %s: %w", method, path, err)
	}
	defer resp.Body.Close()
	rawResp, err := io.ReadAll(io.LimitReader(resp.Body, maxHindsightRespBytes))
	if err != nil {
		return fmt.Errorf("read hindsight response: %w", err)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return &HindsightStatusError{
			Method:     method,
			Path:       path,
			StatusCode: resp.StatusCode,
			Body:       strings.TrimSpace(string(rawResp)),
		}
	}
	if respBody != nil && len(rawResp) > 0 {
		if err := json.Unmarshal(rawResp, respBody); err != nil {
			return fmt.Errorf("unmarshal hindsight response: %w", err)
		}
	}
	return nil
}

func (h *HindsightClient) doJSON(ctx context.Context, method, path string, reqBody, respBody any) error {
	return h.doBankJSON(ctx, h.bankID, method, path, reqBody, respBody)
}

// EnsureBank idempotently creates and configures the Hindsight bank with
// retain_extraction_mode: chunks and enable_observations: false so OKF record
// identifiers and YAML guards are stored verbatim without LLM paraphrasing.
func (h *HindsightClient) EnsureBank(ctx context.Context) error {
	return h.EnsureBankID(ctx, h.bankID)
}

// EnsureBankID is EnsureBank for bankID.
func (h *HindsightClient) EnsureBankID(ctx context.Context, bankID string) error {
	if err := h.doBankJSON(ctx, bankID, http.MethodPut, "", map[string]any{
		"mission": bankReflectMission,
	}, nil); err != nil {
		return err
	}
	updates := map[string]any{
		"retain_strategies": map[string]any{
			RecordStrategy: map[string]any{
				"retain_extraction_mode": "chunks",
			},
		},
		"retain_default_strategy": RecordStrategy,
		"enable_observations":     false,
		"reflect_mission":         bankReflectMission,
	}
	return h.doBankJSON(ctx, bankID, http.MethodPatch, "/config", map[string]any{
		"updates": updates,
	}, nil)
}

// EnsureBankConfig idempotently provisions bankID with mission, retain
// strategies, and default retain strategy without altering existing banks that
// already carry every required strategy and default. Non-404 errors from
// reading the existing bank config are returned immediately rather than
// falling through to bank creation.
func (h *HindsightClient) EnsureBankConfig(ctx context.Context, bankID, mission string, strategies map[string]any, defaultStrategy string) error {
	if strings.TrimSpace(bankID) == "" {
		return errors.New("ensure bank config: no bank named")
	}
	var existing struct {
		Config struct {
			RetainStrategies      map[string]any `json:"retain_strategies"`
			RetainDefaultStrategy string         `json:"retain_default_strategy"`
		} `json:"config"`
	}
	err := h.doBankJSON(ctx, bankID, http.MethodGet, hindsightConfigPath, nil, &existing)
	if err == nil {
		hasAll := existing.Config.RetainDefaultStrategy == defaultStrategy
		if hasAll {
			for k, want := range strategies {
				got, ok := existing.Config.RetainStrategies[k]
				if !ok || !hindsightStrategyMatches(got, want) {
					hasAll = false
					break
				}
			}
		}
		if hasAll {
			return nil
		}
	} else if !IsHindsightNotFound(err) {
		return err
	}
	if err := h.doBankJSON(ctx, bankID, http.MethodPut, "", map[string]any{
		hindsightFieldMission: mission,
	}, nil); err != nil {
		return err
	}
	updates := map[string]any{
		hindsightFieldRetainStrategies:      strategies,
		hindsightFieldRetainDefaultStrategy: defaultStrategy,
	}
	return h.doBankJSON(ctx, bankID, http.MethodPatch, hindsightConfigPath, map[string]any{
		hindsightFieldUpdates: updates,
	}, nil)
}

func hindsightStrategyMatches(got, want any) bool {
	wantMap, ok := want.(map[string]any)
	if !ok {
		return reflect.DeepEqual(got, want)
	}
	gotMap, ok := got.(map[string]any)
	if !ok {
		return false
	}
	for k, wv := range wantMap {
		gv, exists := gotMap[k]
		if !exists || !hindsightStrategyMatches(gv, wv) {
			return false
		}
	}
	return true
}

// RetainRecord upserts one OKF record into Hindsight with document_id="okf:<repo>:<id>"
// and update_mode="replace".
func (h *HindsightClient) RetainRecord(ctx context.Context, repoID string, rec Record) error {
	if rec.IsProject() {
		// The bank is shared: every admitted pod can recall any of it. Project
		// memory stays out of it, and is served only by the named planner's recall.
		return nil
	}
	return h.doJSON(ctx, http.MethodPost, "/memories", map[string]any{
		"items": []any{recordRetainItem(repoID, rec)},
		"async": false,
	}, nil)
}

// RetainProjectRecord upserts one project record into ProjectBankID, as
// RetainRecord does a shared one. Anything but a project record is refused:
// the project bank holds project memory alone.
func (h *HindsightClient) RetainProjectRecord(ctx context.Context, repoID string, rec Record) error {
	if !rec.IsProject() {
		return fmt.Errorf("retain project record: %q is not a project record", rec.Meta.ID)
	}
	item := recordRetainItem(repoID, rec)
	// The project query answers with each record's sources as indexed, and a
	// recall hit carries no frontmatter, so they ride in the document's
	// metadata, written back exactly as the file had them.
	sources := rec.Meta.Sources
	if sources == nil {
		sources = []RecordSource{}
	}
	raw, err := json.Marshal(sources)
	if err != nil {
		return fmt.Errorf("retain project record %q: %w", rec.Meta.ID, err)
	}
	item["metadata"].(map[string]string)[projectSourcesMetadataKey] = string(raw)
	return h.doBankJSON(ctx, ProjectBankID, http.MethodPost, "/memories", map[string]any{
		"items": []any{item},
		"async": false,
	}, nil)
}

// recordRetainItem is one record's Hindsight memory item.
func recordRetainItem(repoID string, rec Record) map[string]any {
	text := rec.RenderForIndex()
	ctxTitle := fmt.Sprintf("%s: %s", rec.Meta.ID, rec.Meta.Title)
	if len(ctxTitle) > maxContextTitleLen {
		ctxTitle = ctxTitle[:maxContextTitleLen]
	}
	item := map[string]any{
		"content":     text,
		"document_id": rec.DocumentID(repoID),
		"update_mode": "replace",
		"context":     ctxTitle,
		"tags":        rec.Tags(),
		"metadata": map[string]string{
			"id":           rec.Meta.ID,
			"type":         string(rec.Meta.Type),
			"status":       string(rec.Meta.Status),
			"path":         rec.Path,
			"pull_request": rec.Meta.Evidence.PullRequest,
			"sha256":       rec.ContentSHA256(),
		},
		"strategy": RecordStrategy,
	}
	if rec.Meta.Date != "" && len(rec.Meta.Date) >= 10 {
		item["timestamp"] = rec.Meta.Date[:10] + "T00:00:00Z"
	}
	return item
}

// ListDocuments returns all documents tagged scope:shared in the bank.
func (h *HindsightClient) ListDocuments(ctx context.Context) ([]HindsightDocument, error) {
	return h.ListDocumentsTagged(ctx, h.bankID, []string{SharedTag})
}

// ListDocumentsTagged returns every document in bankID carrying any of tags,
// untagged documents excluded, paging until a short page.
func (h *HindsightClient) ListDocumentsTagged(ctx context.Context, bankID string, tags []string) ([]HindsightDocument, error) {
	if err := checkScoped("list documents", bankID, tags); err != nil {
		return nil, err
	}
	var tagQuery strings.Builder
	for _, tag := range tags {
		tagQuery.WriteString("&tags=" + url.QueryEscape(tag))
	}
	var all []HindsightDocument
	offset := 0
	for {
		path := fmt.Sprintf("/documents?limit=%d&offset=%d%s&tags_match=%s",
			documentsPageSize, offset, tagQuery.String(), tagsMatchAnyStrict)
		var page struct {
			Items []HindsightDocument `json:"items"`
		}
		if err := h.doBankJSON(ctx, bankID, http.MethodGet, path, nil, &page); err != nil {
			return nil, err
		}
		all = append(all, page.Items...)
		if len(page.Items) < documentsPageSize {
			break
		}
		offset += documentsPageSize
	}
	return all, nil
}

// DeleteDocument deletes one document by document_id from the bank.
func (h *HindsightClient) DeleteDocument(ctx context.Context, docID string) error {
	return h.DeleteDocumentInBank(ctx, h.bankID, docID)
}

// DeleteDocumentInBank deletes one document by document_id from bankID.
func (h *HindsightClient) DeleteDocumentInBank(ctx context.Context, bankID, docID string) error {
	if strings.TrimSpace(bankID) == "" || strings.TrimSpace(docID) == "" {
		return fmt.Errorf("delete document: no bank or document named")
	}
	return h.doBankJSON(ctx, bankID, http.MethodDelete, "/documents/"+url.PathEscape(docID), nil, nil)
}

// RetainItems writes items to bankID. With async, Hindsight acknowledges
// before extraction finishes.
func (h *HindsightClient) RetainItems(ctx context.Context, bankID string, items []RetainItem, async bool) error {
	if len(items) == 0 {
		return nil
	}
	body := make([]map[string]any, 0, len(items))
	for _, it := range items {
		if err := checkScoped("retain", bankID, it.Tags); err != nil {
			return err
		}
		item := map[string]any{"content": it.Content, "tags": it.Tags}
		if it.DocumentID != "" {
			item["document_id"] = it.DocumentID
			item["update_mode"] = updateModeReplace
		}
		if it.Context != "" {
			item["context"] = it.Context
		}
		if len(it.ObservationScopes) > 0 {
			item["observation_scopes"] = it.ObservationScopes
		}
		if it.Strategy != "" {
			item["strategy"] = it.Strategy
		}
		if len(it.Metadata) > 0 {
			item["metadata"] = it.Metadata
		}
		if it.Timestamp != "" {
			item["timestamp"] = it.Timestamp
		}
		body = append(body, item)
	}
	return h.doBankJSON(ctx, bankID, http.MethodPost, "/memories", map[string]any{
		"items": body,
		"async": async,
	}, nil)
}

// Recall queries the client's configured Hindsight bank for records matching query and tag groups.
func (h *HindsightClient) Recall(ctx context.Context, query string, tags []string, tagsMatch string) ([]HindsightRecallResult, error) {
	return h.RecallBank(ctx, h.bankID, query, tags, tagsMatch)
}

// RecallBank queries the specified Hindsight bank for records matching query and tag groups.
func (h *HindsightClient) RecallBank(ctx context.Context, bankID, query string, tags []string, tagsMatch string) ([]HindsightRecallResult, error) {
	if len(tags) == 0 {
		tags = []string{SharedTag}
	}
	if bankID == "" {
		bankID = h.bankID
	}
	if tagsMatch == "" {
		tagsMatch = tagsMatchAllStrict
	}
	return h.RecallScoped(ctx, bankID, RecallQuery{Query: query, Tags: tags, TagsMatch: tagsMatch})
}

// RecallScoped runs q against bankID, matching any of q's tags unless q says
// otherwise. It refuses a query with no bank or no tags: an unscoped recall
// would read every person's memories.
func (h *HindsightClient) RecallScoped(ctx context.Context, bankID string, q RecallQuery) ([]HindsightRecallResult, error) {
	if err := checkScoped("recall", bankID, q.Tags); err != nil {
		return nil, err
	}
	tagsMatch, budget, maxTokens, types := q.TagsMatch, q.Budget, q.MaxTokens, q.Types
	if tagsMatch == "" {
		tagsMatch = tagsMatchAnyStrict
	}
	if budget == "" {
		budget = defaultRecallBudget
	}
	if maxTokens <= 0 {
		maxTokens = defaultRecallMaxTokens
	}
	if len(types) == 0 {
		types = defaultRecallTypes
	}
	body := map[string]any{
		"query":      q.Query,
		"budget":     budget,
		"max_tokens": maxTokens,
		"types":      types,
		"tags":       q.Tags,
		"tags_match": tagsMatch,
	}
	var resp struct {
		Results []HindsightRecallResult `json:"results"`
	}
	if err := h.doBankJSON(ctx, bankID, http.MethodPost, "/memories/recall", body, &resp); err != nil {
		return nil, err
	}
	for i := range resp.Results {
		resp.Results[i].Repo, resp.Results[i].Source = "", nil
	}
	return resp.Results, nil
}

// checkScoped refuses a call on the scoped methods that names no bank (the
// client's own bank is the decision register, never a silent default for
// someone's memories) or carries no tag, or a blank one: a blank tag is what
// an unattributed turn's empty person tag looks like.
func checkScoped(op, bankID string, tags []string) error {
	if strings.TrimSpace(bankID) == "" {
		return fmt.Errorf("%s: no bank named", op)
	}
	if len(tags) == 0 {
		return fmt.Errorf("%s: no tags (refusing an unscoped call)", op)
	}
	for _, tag := range tags {
		if strings.TrimSpace(tag) == "" {
			return fmt.Errorf("%s: a blank tag (refusing an unscoped call)", op)
		}
	}
	return nil
}
