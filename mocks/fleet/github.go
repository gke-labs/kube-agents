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

package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

const (
	githubAPIHost            = "api.github.com"
	githubDefaultPerPage     = 30
	githubMaxPerPage         = 100
	githubSearchResultCap    = 1000
	githubRateLimitCore      = 5000
	githubRateLimitCoreUsed  = 10
	githubRateLimitSearch    = 30
	githubAuditLabel         = "agent:audit"
	githubComplianceLabel    = "audit:compliance-audit"
	githubRemediationLabel   = "audit:remediation"
	githubPriorityLabel      = "priority:p2"
	githubDefaultLabelColor  = "ededed"
	githubBotAuthor          = "kube-agents-bot"
	githubBotEmail           = "kube-agents-bot@users.noreply.github.com"
	githubHumanAuthor        = "platform-maintainer"
	githubHumanAuthorID      = 2
	githubTokenTTL           = time.Hour
	githubBaseEpochStr       = "2026-01-01T00:00:00Z"
	githubItemStep           = 10 * time.Minute
	githubMaxCommentsServed  = 5000
	githubInstallPartsLen    = 4
	githubRepoMinParts       = 3
	githubLabelsSegment      = "labels"
	githubIssueIDBase        = 100000
	githubPullIDBase         = 200000
	githubCommentIDStride    = 10000
	githubCommentUserMod     = 2
	githubMergedMod          = 2
	githubMaxPage            = 1 << 20
	githubGraphQLMaxBody     = 1 << 20
	githubGraphQLRefusal     = "the mock answers the viewer query only"
	githubFixBranchFormat    = "fix/finding-%05d"
	githubCoreLimitWindow    = time.Hour
	githubSearchLimitWindow  = time.Minute
	githubDiffAdditions      = 3
	githubDiffChanges        = 4
	githubDefaultRepo        = "repo-0001"
	githubDiffMediaType      = "application/vnd.github.v3.diff"
	githubSyntheticDiffPath  = "clusters/c-0001/deployment-0000.yaml"
	githubSyntheticDiffHunk  = "@@ -10,3 +10,5 @@\n resources:\n+  limits:\n+    memory: 512Mi\n"
	githubSyntheticDiffPatch = "diff --git a/" + githubSyntheticDiffPath + " b/" + githubSyntheticDiffPath + "\n--- a/" + githubSyntheticDiffPath + "\n+++ b/" + githubSyntheticDiffPath + "\n" + githubSyntheticDiffHunk
	githubEventClosed        = "closed"
	githubValidationFailed   = "Validation Failed"
	// #nosec G101 -- synthetic mock value, never a real credential
	githubSyntheticInstallValue = "mock-fleet-installation-value-0000000000"
)

// githubViewerQuery is the one GraphQL document the stub answers: the login
// of the viewer, anonymous or named, with nothing else selected.
var githubViewerQuery = regexp.MustCompile(`^\s*(query(\s+\w+)?\s*)?\{\s*viewer\s*\{\s*login\s*\}\s*\}\s*$`)

var githubBaseEpoch = mustParseEpoch(githubBaseEpochStr)

func mustParseEpoch(raw string) time.Time {
	t, err := time.Parse(time.RFC3339, raw)
	if err != nil {
		panic("invalid githubBaseEpochStr: " + err.Error())
	}
	return t
}

// GitHubHandler procedurally serves the GitHub REST v3 endpoints, for
// api.github.com, github.com and github.<cluster_domain>, at configurable
// issue, PR, and comment history scale per repository.
//
// Numbering layout per repo (matching real GitHub where issues and PRs share
// one monotonic counter and newer PRs sort ahead of older open issues when
// ordered created desc):
//
//	[1 .. openIssues]                             -> open issues (#1 is the audit ledger)
//	(openIssues .. openIssues+closedIssues]       -> closed issues
//	(issuesTotal .. issuesTotal+closedPRs]        -> historical closed/merged remediation PRs
//	(issuesTotal+closedPRs .. totalItems]         -> open remediation PRs
type GitHubHandler struct {
	store *ConfigStore

	requests      atomic.Int64
	issuesListReq atomic.Int64
	pullsListReq  atomic.Int64
	pullGetReq    atomic.Int64
	commentsReq   atomic.Int64
	searchReq     atomic.Int64
	identityReq   atomic.Int64
}

func newGitHubHandler(store *ConfigStore) *GitHubHandler {
	return &GitHubHandler{store: store}
}

func (gh *GitHubHandler) writeJSON(w http.ResponseWriter, code int, body any) {
	raw, err := json.Marshal(body)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", contentTypeJSON)
	w.Header().Set("X-RateLimit-Limit", strconv.Itoa(githubRateLimitCore))
	w.Header().Set("X-RateLimit-Remaining", strconv.Itoa(githubRateLimitCore-1))
	w.WriteHeader(code)
	_, _ = w.Write(raw)
}

func parsePageParams(r *http.Request) (page int, perPage int) {
	page = 1
	// Bounded so page*per_page cannot overflow: a page past the end is an
	// empty list, as on GitHub, never a negative slice bound. A number too
	// large for an int is past the end too.
	p, err := strconv.Atoi(r.URL.Query().Get("page"))
	switch {
	case errors.Is(err, strconv.ErrRange) && p > 0:
		page = githubMaxPage
	case err == nil && p > 0:
		page = min(p, githubMaxPage)
	}
	perPage = githubDefaultPerPage
	pp, err := strconv.Atoi(r.URL.Query().Get("per_page"))
	switch {
	case errors.Is(err, strconv.ErrRange) && pp > 0:
		perPage = githubMaxPerPage
	case err == nil && pp > 0:
		perPage = min(pp, githubMaxPerPage)
	}
	return page, perPage
}

func setLinkHeader(w http.ResponseWriter, r *http.Request, page, perPage, total int) {
	if total <= 0 {
		return
	}
	lastPage := (total + perPage - 1) / perPage
	if page >= lastPage {
		return
	}
	host := strings.TrimSpace(r.Host)
	if host == "" {
		host = githubAPIHost
	}
	q := r.URL.Query()
	q.Set("page", strconv.Itoa(page+1))
	q.Set("per_page", strconv.Itoa(perPage))
	nextURL := fmt.Sprintf("https://%s%s?%s", host, r.URL.Path, q.Encode())
	q.Set("page", strconv.Itoa(lastPage))
	lastURL := fmt.Sprintf("https://%s%s?%s", host, r.URL.Path, q.Encode())
	w.Header().Set("Link", fmt.Sprintf(`<%s>; rel="next", <%s>; rel="last"`, nextURL, lastURL))
}

func (gh *GitHubHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	gh.requests.Add(1)
	path := strings.Trim(r.URL.Path, "/")
	path = strings.TrimPrefix(path, "api/v3/")
	parts := strings.Split(path, "/")

	switch {
	case path == "rate_limit":
		gh.writeJSON(w, http.StatusOK, map[string]any{
			"resources": map[string]any{
				"core":   map[string]any{"limit": githubRateLimitCore, "remaining": githubRateLimitCore - githubRateLimitCoreUsed, "reset": time.Now().Add(githubCoreLimitWindow).Unix()},
				"search": map[string]any{"limit": githubRateLimitSearch, "remaining": githubRateLimitSearch - 1, "reset": time.Now().Add(githubSearchLimitWindow).Unix()},
			},
		})
		return
	case path == "user":
		gh.writeJSON(w, http.StatusOK, map[string]any{"login": githubBotAuthor, "id": 1})
		return
	case path == "graphql" || path == "api/graphql":
		// Only the viewer query is modelled. The viewer body for a mutation
		// or for any other query would read as a write that happened or as
		// a repository with no data.
		var body struct {
			Query string `json:"query"`
		}
		_ = json.NewDecoder(io.LimitReader(r.Body, githubGraphQLMaxBody)).Decode(&body)
		if !githubViewerQuery.MatchString(body.Query) {
			gh.writeJSON(w, http.StatusBadRequest, map[string]any{
				"errors": []map[string]any{{"message": githubGraphQLRefusal}},
			})
			return
		}
		gh.identityReq.Add(1)
		gh.writeJSON(w, http.StatusOK, map[string]any{
			"data": map[string]any{
				"viewer": map[string]any{"login": githubBotAuthor},
			},
		})
		return
	case len(parts) == githubInstallPartsLen && parts[0] == "app" && parts[1] == "installations" && parts[3] == "access_tokens":
		// Minting an installation token is a POST, as the Google token
		// exchange is.
		if r.Method != http.MethodPost {
			http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
			return
		}
		gh.writeJSON(w, http.StatusCreated, map[string]any{
			"token":      githubSyntheticInstallValue,
			"expires_at": time.Now().Add(githubTokenTTL).UTC().Format(time.RFC3339),
		})
		return
	case path == "search/issues":
		gh.serveSearchIssues(w, r)
		return
	case len(parts) >= githubRepoMinParts && parts[0] == "repos":
		gh.serveRepo(w, r, parts[1], parts[2], parts[3:])
		return
	default:
		http.NotFound(w, r)
	}
}

type repoLayout struct {
	openIssues   int
	closedIssues int
	closedPRs    int
	openPRs      int
}

func (rl repoLayout) totalIssues() int { return rl.openIssues + rl.closedIssues }
func (rl repoLayout) totalPRs() int    { return rl.closedPRs + rl.openPRs }
func (rl repoLayout) total() int       { return rl.totalIssues() + rl.totalPRs() }

func (rl repoLayout) isPR(num int) bool { return num > rl.totalIssues() }

func (rl repoLayout) stateOf(num int) string {
	if num <= rl.openIssues {
		return "open"
	}
	if num <= rl.totalIssues() {
		return "closed"
	}
	if num <= rl.totalIssues()+rl.closedPRs {
		return "closed"
	}
	return "open"
}

func (rl repoLayout) mergedOf(num int) bool {
	if !rl.isPR(num) || rl.stateOf(num) != "closed" {
		return false
	}
	// Half of historical closed PRs are merged, half closed-unmerged (exercises
	// decision_memory.py's closed-unmerged N+1 diff/comment walk).
	return num%githubMergedMod == 0
}

func (gh *GitHubHandler) layout() repoLayout {
	cfg := gh.store.Get()
	return repoLayout{
		openIssues:   cfg.GitHubOpenIssuesPerRepo,
		closedIssues: cfg.GitHubClosedIssuesPerRepo,
		closedPRs:    cfg.GitHubClosedPRsPerRepo,
		openPRs:      cfg.GitHubOpenPRsPerRepo,
	}
}

func itemTimestamp(num int) string {
	return githubBaseEpoch.Add(time.Duration(num) * githubItemStep).UTC().Format(time.RFC3339)
}

func (gh *GitHubHandler) labelsFor(rl repoLayout, num int) []map[string]any {
	if num == 1 && rl.openIssues > 0 {
		return []map[string]any{
			{"name": githubAuditLabel},
			{"name": githubComplianceLabel},
		}
	}
	if rl.isPR(num) {
		return []map[string]any{
			{"name": githubRemediationLabel},
			{"name": githubComplianceLabel},
		}
	}
	return []map[string]any{
		{"name": githubPriorityLabel},
	}
}

func hasAllLabels(itemLabels []map[string]any, required []string) bool {
	if len(required) == 0 {
		return true
	}
	present := make(map[string]bool, len(itemLabels))
	for _, l := range itemLabels {
		if name, ok := l["name"].(string); ok {
			present[strings.ToLower(name)] = true
		}
	}
	for _, req := range required {
		if !present[strings.ToLower(req)] {
			return false
		}
	}
	return true
}

func hasAnyLabel(itemLabels []map[string]any, excluded []string) bool {
	if len(excluded) == 0 {
		return false
	}
	present := make(map[string]bool, len(itemLabels))
	for _, l := range itemLabels {
		if name, ok := l["name"].(string); ok {
			present[strings.ToLower(name)] = true
		}
	}
	for _, ex := range excluded {
		if present[strings.ToLower(ex)] {
			return true
		}
	}
	return false
}

func (gh *GitHubHandler) buildIssueJSON(owner, repo string, rl repoLayout, num int) map[string]any {
	ts := itemTimestamp(num)
	state := rl.stateOf(num)
	var closedAt any
	if state == "closed" {
		closedAt = ts
	}
	obj := map[string]any{
		"id":         githubIssueIDBase + num,
		"number":     num,
		"title":      fmt.Sprintf("Mock item #%d in %s/%s", num, owner, repo),
		"state":      state,
		"closed_at":  closedAt,
		"body":       fmt.Sprintf("Synthetic historical item #%d for scale testing.", num),
		"html_url":   fmt.Sprintf("https://github.com/%s/%s/issues/%d", owner, repo, num),
		"created_at": ts,
		"updated_at": ts,
		"user":       map[string]any{"login": githubBotAuthor, "id": 1},
		"labels":     gh.labelsFor(rl, num),
		"comments":   gh.commentCount(rl, num),
	}
	if num == 1 && rl.openIssues > 0 {
		obj["title"] = "Compliance Audit Ledger"
		obj["body"] = "<!-- audit-findings-all:[] -->\n# Compliance Audit Ledger"
	}
	if rl.isPR(num) {
		obj["pull_request"] = map[string]any{
			"url":      fmt.Sprintf("https://%s/repos/%s/%s/pulls/%d", githubAPIHost, owner, repo, num),
			"html_url": fmt.Sprintf("https://github.com/%s/%s/pull/%d", owner, repo, num),
		}
		if rl.mergedOf(num) {
			obj["pull_request"].(map[string]any)["merged_at"] = ts
		}
	}
	return obj
}

func (gh *GitHubHandler) buildPullJSON(owner, repo string, rl repoLayout, num int) map[string]any {
	ts := itemTimestamp(num)
	state := rl.stateOf(num)
	merged := rl.mergedOf(num)
	var mergedAt any
	if merged {
		mergedAt = ts
	}
	var closedAt any
	if state == "closed" {
		closedAt = ts
	}
	fullName := owner + "/" + repo
	return map[string]any{
		"id":         githubPullIDBase + num,
		"number":     num,
		"title":      fmt.Sprintf("fix(compliance): mock remediation PR #%d", num),
		"state":      state,
		"draft":      false,
		"merged":     merged,
		"merged_at":  mergedAt,
		"closed_at":  closedAt,
		"body":       fmt.Sprintf("<!-- audit-remediation:compliance-audit:finding-%05d -->\nAutomated fix #%d.", num, num),
		"html_url":   fmt.Sprintf("https://github.com/%s/%s/pull/%d", owner, repo, num),
		"created_at": ts,
		"updated_at": ts,
		"user":       map[string]any{"login": githubBotAuthor, "id": 1},
		"labels":     gh.labelsFor(rl, num),
		"head": map[string]any{
			"ref":  fmt.Sprintf(githubFixBranchFormat, num),
			"sha":  fmt.Sprintf("%040x", num),
			"repo": map[string]any{"full_name": fullName},
		},
		"base": map[string]any{
			"ref":  "main",
			"sha":  fmt.Sprintf("%040x", 1),
			"repo": map[string]any{"full_name": fullName},
		},
		"comments": gh.commentCount(rl, num),
	}
}

func (gh *GitHubHandler) commentCount(rl repoLayout, num int) int {
	cfg := gh.store.Get()
	if num == 1 && rl.openIssues > 0 {
		return cfg.GitHubCommentsPerLedger
	}
	if rl.isPR(num) {
		return cfg.GitHubCommentsPerPR
	}
	return 1
}

func (gh *GitHubHandler) serveRepo(w http.ResponseWriter, r *http.Request, owner, repo string, rest []string) {
	// Labels are the one thing the stub lets a caller write. Any other write
	// is refused: answering it from a read handler would give a 200 and a
	// list to a client that then records an issue or a comment it never made.
	isRead := r.Method == http.MethodGet || r.Method == http.MethodHead
	if !isRead && !(len(rest) > 0 && rest[0] == githubLabelsSegment) {
		http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
		return
	}
	rl := gh.layout()
	if len(rest) == 0 {
		gh.writeJSON(w, http.StatusOK, map[string]any{
			"full_name":      owner + "/" + repo,
			"default_branch": "main",
			"private":        false,
		})
		return
	}
	switch rest[0] {
	case "issues":
		if len(rest) == 1 {
			gh.serveIssuesList(w, r, owner, repo, rl)
			return
		}
		num, err := strconv.Atoi(rest[1])
		if err != nil || num < 1 || num > rl.total() {
			http.NotFound(w, r)
			return
		}
		if len(rest) == 2 {
			gh.writeJSON(w, http.StatusOK, gh.buildIssueJSON(owner, repo, rl, num))
			return
		}
		if len(rest) == githubRepoMinParts {
			switch rest[2] {
			case "comments":
				gh.serveComments(w, r, owner, repo, rl, num, false)
				return
			case "events":
				gh.serveIssueEvents(w, r, rl, num)
				return
			}
		}
	case "pulls":
		if len(rest) == 1 {
			gh.servePullsList(w, r, owner, repo, rl)
			return
		}
		num, err := strconv.Atoi(rest[1])
		if err != nil || !rl.isPR(num) || num > rl.total() {
			http.NotFound(w, r)
			return
		}
		if len(rest) == 2 {
			gh.pullGetReq.Add(1)
			if strings.Contains(r.Header.Get("Accept"), "diff") {
				w.Header().Set("Content-Type", githubDiffMediaType)
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(githubSyntheticDiffPatch))
				return
			}
			gh.writeJSON(w, http.StatusOK, gh.buildPullJSON(owner, repo, rl, num))
			return
		}
		if len(rest) == githubRepoMinParts {
			switch rest[2] {
			case "comments":
				gh.serveComments(w, r, owner, repo, rl, num, true)
				return
			case "reviews":
				gh.writeJSON(w, http.StatusOK, []any{})
				return
			case "files":
				gh.servePullFiles(w, r)
				return
			case "commits":
				gh.servePullCommits(w, r, owner, repo, num)
				return
			}
		}
	case "collaborators":
		if len(rest) == githubRepoMinParts && rest[2] == "permission" {
			gh.identityReq.Add(1)
			gh.writeJSON(w, http.StatusOK, map[string]any{
				"permission": "write",
				"role_name":  "write",
				"user":       map[string]any{"login": rest[1]},
			})
			return
		}
	case githubLabelsSegment:
		gh.serveLabels(w, r, rest)
		return
	}
	http.NotFound(w, r)
}

func seededLabelNames() []string {
	return []string{
		githubAuditLabel,
		githubComplianceLabel,
		githubRemediationLabel,
		githubPriorityLabel,
	}
}

func buildLabelJSON(name, color, description string) map[string]any {
	if color == "" {
		color = githubDefaultLabelColor
	}
	return map[string]any{
		"name":        name,
		"color":       color,
		"description": description,
	}
}

func (gh *GitHubHandler) serveLabels(w http.ResponseWriter, r *http.Request, rest []string) {
	if len(rest) == 1 {
		switch r.Method {
		case http.MethodGet, http.MethodHead:
			names := seededLabelNames()
			out := make([]map[string]any, 0, len(names))
			for _, name := range names {
				out = append(out, buildLabelJSON(name, githubDefaultLabelColor, ""))
			}
			gh.writeJSON(w, http.StatusOK, out)
		case http.MethodPost:
			var req struct {
				Name        string `json:"name"`
				Color       string `json:"color"`
				Description string `json:"description"`
			}
			if r.Body != nil {
				_ = json.NewDecoder(r.Body).Decode(&req)
			}
			gh.writeJSON(w, http.StatusCreated, buildLabelJSON(req.Name, req.Color, req.Description))
		default:
			http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
		}
		return
	}
	if len(rest) == 2 {
		targetName := rest[1]
		switch r.Method {
		case http.MethodGet, http.MethodHead:
			for _, seeded := range seededLabelNames() {
				if strings.EqualFold(seeded, targetName) {
					gh.writeJSON(w, http.StatusOK, buildLabelJSON(seeded, githubDefaultLabelColor, ""))
					return
				}
			}
			http.NotFound(w, r)
		case http.MethodPatch:
			var req struct {
				NewName     string `json:"new_name"`
				Name        string `json:"name"`
				Color       string `json:"color"`
				Description string `json:"description"`
			}
			if r.Body != nil {
				_ = json.NewDecoder(r.Body).Decode(&req)
			}
			outName := targetName
			if req.NewName != "" {
				outName = req.NewName
			} else if req.Name != "" {
				outName = req.Name
			}
			gh.writeJSON(w, http.StatusOK, buildLabelJSON(outName, req.Color, req.Description))
		case http.MethodDelete:
			w.WriteHeader(http.StatusNoContent)
		default:
			http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
		}
		return
	}
	http.NotFound(w, r)
}

func (gh *GitHubHandler) serveIssuesList(w http.ResponseWriter, r *http.Request, owner, repo string, rl repoLayout) {
	gh.issuesListReq.Add(1)
	state := r.URL.Query().Get("state")
	if state == "" {
		state = "open"
	}
	var reqLabels []string
	if raw := strings.TrimSpace(r.URL.Query().Get("labels")); raw != "" {
		for _, tok := range strings.Split(raw, ",") {
			if t := strings.TrimSpace(tok); t != "" {
				reqLabels = append(reqLabels, t)
			}
		}
	}
	page, perPage := parsePageParams(r)

	// GitHub /repos/{o}/{r}/issues returns BOTH issues AND PRs in created desc order.
	matching := make([]int, 0)
	for num := rl.total(); num >= 1; num-- {
		if state != "all" && rl.stateOf(num) != state {
			continue
		}
		if !hasAllLabels(gh.labelsFor(rl, num), reqLabels) {
			continue
		}
		matching = append(matching, num)
	}
	start := (page - 1) * perPage
	if start >= len(matching) {
		gh.writeJSON(w, http.StatusOK, []any{})
		return
	}
	end := min(start+perPage, len(matching))
	out := make([]map[string]any, 0, end-start)
	for _, num := range matching[start:end] {
		out = append(out, gh.buildIssueJSON(owner, repo, rl, num))
	}
	setLinkHeader(w, r, page, perPage, len(matching))
	gh.writeJSON(w, http.StatusOK, out)
}

func (gh *GitHubHandler) servePullsList(w http.ResponseWriter, r *http.Request, owner, repo string, rl repoLayout) {
	gh.pullsListReq.Add(1)
	state := r.URL.Query().Get("state")
	if state == "" {
		state = "open"
	}
	wantHead := strings.TrimSpace(r.URL.Query().Get("head"))
	wantBase := strings.TrimSpace(r.URL.Query().Get("base"))
	page, perPage := parsePageParams(r)

	matching := make([]int, 0)
	if wantBase == "" || wantBase == "main" {
		for num := rl.total(); num > rl.totalIssues(); num-- {
			if state != "all" && rl.stateOf(num) != state {
				continue
			}
			if wantHead != "" {
				ref := fmt.Sprintf(githubFixBranchFormat, num)
				if wantHead != ref && wantHead != owner+":"+ref {
					continue
				}
			}
			matching = append(matching, num)
		}
	}
	start := (page - 1) * perPage
	if start >= len(matching) {
		gh.writeJSON(w, http.StatusOK, []any{})
		return
	}
	end := min(start+perPage, len(matching))
	out := make([]map[string]any, 0, end-start)
	for _, num := range matching[start:end] {
		out = append(out, gh.buildPullJSON(owner, repo, rl, num))
	}
	setLinkHeader(w, r, page, perPage, len(matching))
	gh.writeJSON(w, http.StatusOK, out)
}

func (gh *GitHubHandler) serveComments(w http.ResponseWriter, r *http.Request, owner, repo string, rl repoLayout, num int, review bool) {
	gh.commentsReq.Add(1)
	page, perPage := parsePageParams(r)
	total := gh.commentCount(rl, num)
	if review {
		total = 0
	}
	if total > githubMaxCommentsServed {
		total = githubMaxCommentsServed
	}
	start := (page - 1) * perPage
	if start >= total {
		gh.writeJSON(w, http.StatusOK, []any{})
		return
	}
	end := min(start+perPage, total)
	out := make([]map[string]any, 0, end-start)
	for i := start; i < end; i++ {
		author := githubBotAuthor
		if i == total-1 {
			author = githubHumanAuthor
		}
		ts := itemTimestamp(num + i)
		commentID := num*githubCommentIDStride + i + 1
		out = append(out, map[string]any{
			"id":         commentID,
			"body":       fmt.Sprintf("Comment #%d on %s/%s#%d", i+1, owner, repo, num),
			"created_at": ts,
			"updated_at": ts,
			"user":       map[string]any{"login": author, "id": 1 + (i % githubCommentUserMod)},
			"html_url":   fmt.Sprintf("https://github.com/%s/%s/issues/%d#issuecomment-%d", owner, repo, num, commentID),
		})
	}
	setLinkHeader(w, r, page, perPage, total)
	gh.writeJSON(w, http.StatusOK, out)
}

func (gh *GitHubHandler) servePullFiles(w http.ResponseWriter, r *http.Request) {
	cfg := gh.store.Get()
	page, perPage := parsePageParams(r)
	total := cfg.GitHubFilesPerPR
	start := (page - 1) * perPage
	if start >= total {
		gh.writeJSON(w, http.StatusOK, []any{})
		return
	}
	end := min(start+perPage, total)
	out := make([]map[string]any, 0, end-start)
	for i := start; i < end; i++ {
		out = append(out, map[string]any{
			"filename":  fmt.Sprintf("clusters/c-%04d/deployment-%04d.yaml", 1+(i%max(cfg.Clusters, 1)), i),
			"status":    "modified",
			"additions": githubDiffAdditions,
			"deletions": 1,
			"changes":   githubDiffChanges,
			"patch":     githubSyntheticDiffHunk,
		})
	}
	setLinkHeader(w, r, page, perPage, total)
	gh.writeJSON(w, http.StatusOK, out)
}

func (gh *GitHubHandler) servePullCommits(w http.ResponseWriter, r *http.Request, owner, repo string, num int) {
	page, _ := parsePageParams(r)
	if page > 1 {
		gh.writeJSON(w, http.StatusOK, []any{})
		return
	}
	ts := itemTimestamp(num)
	sha := fmt.Sprintf("%040x", num)
	gitActor := map[string]any{
		"name":  githubBotAuthor,
		"email": githubBotEmail,
		"date":  ts,
	}
	gh.writeJSON(w, http.StatusOK, []map[string]any{
		{
			"sha":      sha,
			"html_url": fmt.Sprintf("https://github.com/%s/%s/commit/%s", owner, repo, sha),
			"author":   map[string]any{"login": githubBotAuthor, "id": 1},
			"commit": map[string]any{
				"author":    gitActor,
				"committer": gitActor,
				"message":   fmt.Sprintf("fix(compliance): mock remediation PR #%d", num),
			},
		},
	})
}

func (gh *GitHubHandler) serveIssueEvents(w http.ResponseWriter, r *http.Request, rl repoLayout, num int) {
	page, _ := parsePageParams(r)
	if page > 1 || rl.stateOf(num) != "closed" {
		gh.writeJSON(w, http.StatusOK, []any{})
		return
	}
	ts := itemTimestamp(num)
	gh.writeJSON(w, http.StatusOK, []map[string]any{
		{
			"id":         num*githubCommentIDStride + 1,
			"event":      githubEventClosed,
			"created_at": ts,
			"actor":      map[string]any{"login": githubHumanAuthor, "id": githubHumanAuthorID},
		},
	})
}

// tokenizeSearchQuery splits a GitHub search query string on ASCII whitespace
// while keeping quoted segments (e.g. label:"status:claimed") inside one token.
func tokenizeSearchQuery(q string) []string {
	var tokens []string
	var cur strings.Builder
	inQuote := false
	for i := 0; i < len(q); i++ {
		ch := q[i]
		if ch == '"' {
			inQuote = !inQuote
			cur.WriteByte(ch)
			continue
		}
		if !inQuote && (ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r') {
			if cur.Len() > 0 {
				tokens = append(tokens, cur.String())
				cur.Reset()
			}
			continue
		}
		cur.WriteByte(ch)
	}
	if cur.Len() > 0 {
		tokens = append(tokens, cur.String())
	}
	return tokens
}

func unquoteSearchValue(v string) string {
	if len(v) >= 2 && v[0] == '"' && v[len(v)-1] == '"' {
		return v[1 : len(v)-1]
	}
	return v
}

// splitSearchQualifier parses a token into (negated, key, value, true) only
// when a colon appears outside double quotes and is preceded by a non-empty
// qualifier key. Quoted free-text phrases containing colons (e.g.
// `"audit:compliance-audit"`) return isQualifier=false.
func splitSearchQualifier(tok string) (negated bool, key string, val string, isQualifier bool) {
	raw := tok
	if strings.HasPrefix(raw, "-") {
		negated = true
		raw = raw[1:]
	}
	colonIdx := strings.IndexByte(raw, ':')
	quoteIdx := strings.IndexByte(raw, '"')
	if colonIdx <= 0 || (quoteIdx >= 0 && quoteIdx < colonIdx) {
		return false, "", "", false
	}
	return negated, raw[:colonIdx], unquoteSearchValue(raw[colonIdx+1:]), true
}

func matchesMockBotAuthor(candidate string) bool {
	return strings.EqualFold(candidate, githubBotAuthor) ||
		strings.EqualFold(candidate, "app/"+githubBotAuthor)
}

func (gh *GitHubHandler) serveSearchIssues(w http.ResponseWriter, r *http.Request) {
	gh.searchReq.Add(1)
	cfg := gh.store.Get()
	rl := gh.layout()
	q := r.URL.Query().Get("q")
	page, perPage := parsePageParams(r)

	var (
		wantPR         bool
		wantIssue      bool
		wantOpen       bool
		wantClosed     bool
		wantMerged     bool
		wantUnmerged   bool
		wantArchived   bool
		includeLabels  []string
		excludeLabels  []string
		wantAuthors    []string
		excludeAuthors []string
		textTerms      []string
	)

	applyTypeQualifier := func(val string, negated bool) bool {
		switch strings.ToLower(val) {
		case "pr":
			if negated {
				wantIssue = true
			} else {
				wantPR = true
			}
			return true
		case "issue":
			if negated {
				wantPR = true
			} else {
				wantIssue = true
			}
			return true
		default:
			return false
		}
	}

	applyStateQualifier := func(val string, negated bool) bool {
		switch strings.ToLower(val) {
		case "open":
			if negated {
				wantClosed = true
			} else {
				wantOpen = true
			}
			return true
		case "closed":
			if negated {
				wantOpen = true
			} else {
				wantClosed = true
			}
			return true
		default:
			return false
		}
	}

	owner := cfg.GitHubOrg
	repo := githubDefaultRepo
	for _, tok := range tokenizeSearchQuery(q) {
		negated, key, val, isQualifier := splitSearchQualifier(tok)
		if !isQualifier {
			textTerms = append(textTerms, strings.ToLower(unquoteSearchValue(tok)))
			continue
		}
		switch strings.ToLower(key) {
		case "is":
			if applyTypeQualifier(val, negated) || applyStateQualifier(val, negated) {
				continue
			}
			switch strings.ToLower(val) {
			case "merged":
				if negated {
					wantUnmerged = true
				} else {
					wantMerged = true
				}
			case "unmerged":
				if negated {
					wantMerged = true
				} else {
					wantUnmerged = true
				}
			default:
				gh.writeJSON(w, http.StatusUnprocessableEntity, map[string]any{
					"message": githubValidationFailed,
					"errors":  []map[string]any{{"message": fmt.Sprintf("unsupported search qualifier %q", tok)}},
				})
				return
			}
		case "type":
			if !applyTypeQualifier(val, negated) {
				gh.writeJSON(w, http.StatusUnprocessableEntity, map[string]any{
					"message": githubValidationFailed,
					"errors":  []map[string]any{{"message": fmt.Sprintf("unsupported search qualifier %q", tok)}},
				})
				return
			}
		case "state":
			if !applyStateQualifier(val, negated) {
				gh.writeJSON(w, http.StatusUnprocessableEntity, map[string]any{
					"message": githubValidationFailed,
					"errors":  []map[string]any{{"message": fmt.Sprintf("unsupported search qualifier %q", tok)}},
				})
				return
			}
		case "repo":
			if o, rName, ok := strings.Cut(val, "/"); ok {
				owner, repo = o, rName
			}
		case "label":
			if negated {
				excludeLabels = append(excludeLabels, val)
			} else {
				includeLabels = append(includeLabels, val)
			}
		case "author":
			if negated {
				excludeAuthors = append(excludeAuthors, val)
			} else {
				wantAuthors = append(wantAuthors, val)
			}
		case "archived":
			if strings.EqualFold(val, "true") != negated {
				wantArchived = true
			}
		default:
			gh.writeJSON(w, http.StatusUnprocessableEntity, map[string]any{
				"message": githubValidationFailed,
				"errors":  []map[string]any{{"message": fmt.Sprintf("unsupported search qualifier %q", tok)}},
			})
			return
		}
	}

	authorMatches := func() bool {
		if len(wantAuthors) > 0 {
			matched := false
			for _, a := range wantAuthors {
				if matchesMockBotAuthor(a) {
					matched = true
					break
				}
			}
			if !matched {
				return false
			}
		}
		for _, ex := range excludeAuthors {
			if matchesMockBotAuthor(ex) {
				return false
			}
		}
		return true
	}()

	matching := make([]int, 0)
	if !wantArchived && authorMatches {
		for num := rl.total(); num >= 1; num-- {
			isPR := rl.isPR(num)
			if wantPR && !isPR {
				continue
			}
			if wantIssue && isPR {
				continue
			}
			st := rl.stateOf(num)
			if wantOpen && st != "open" {
				continue
			}
			if wantClosed && st != "closed" {
				continue
			}
			merged := rl.mergedOf(num)
			if wantMerged && !merged {
				continue
			}
			if wantUnmerged && merged {
				continue
			}
			labels := gh.labelsFor(rl, num)
			if !hasAllLabels(labels, includeLabels) || hasAnyLabel(labels, excludeLabels) {
				continue
			}
			if len(textTerms) > 0 {
				issueObj := gh.buildIssueJSON(owner, repo, rl, num)
				haystack := strings.ToLower(fmt.Sprintf("%v %v", issueObj["title"], issueObj["body"]))
				matchedAll := true
				for _, term := range textTerms {
					if !strings.Contains(haystack, term) {
						matchedAll = false
						break
					}
				}
				if !matchedAll {
					continue
				}
			}
			matching = append(matching, num)
		}
	}
	totalCount := len(matching)
	// Real GitHub Search API caps returned results at 1,000.
	capped := matching
	if len(capped) > githubSearchResultCap {
		capped = capped[:githubSearchResultCap]
	}
	start := (page - 1) * perPage
	items := make([]map[string]any, 0)
	if start < len(capped) {
		end := min(start+perPage, len(capped))
		for _, num := range capped[start:end] {
			items = append(items, gh.buildIssueJSON(owner, repo, rl, num))
		}
	}
	setLinkHeader(w, r, page, perPage, len(capped))
	gh.writeJSON(w, http.StatusOK, map[string]any{
		"total_count":        totalCount,
		"incomplete_results": false,
		"items":              items,
	})
}
