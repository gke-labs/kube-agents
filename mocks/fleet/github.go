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
	"fmt"
	"net/http"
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
	githubBotAuthor          = "kube-agents-bot"
	githubHumanAuthor        = "platform-maintainer"
	githubTokenTTL           = time.Hour
	githubBaseEpochStr       = "2026-01-01T00:00:00Z"
	githubItemStep           = 10 * time.Minute
	githubMaxCommentsServed  = 5000
	githubInstallPartsLen    = 4
	githubRepoMinParts       = 3
	githubIssueIDBase        = 100000
	githubPullIDBase         = 200000
	githubCommentIDStride    = 10000
	githubCommentUserMod     = 2
	githubDiffAdditions      = 3
	githubDiffChanges        = 4
	githubDefaultRepo        = "repo-0001"
	githubDiffMediaType      = "application/vnd.github.v3.diff"
	githubSyntheticDiffPatch = "@@ -10,3 +10,5 @@\n resources:\n+  limits:\n+    memory: 512Mi\n"
	// #nosec G101 -- synthetic mock value, never a real credential
	githubSyntheticInstallValue = "mock-fleet-installation-value-0000000000"
)

var githubBaseEpoch = mustParseEpoch(githubBaseEpochStr)

func mustParseEpoch(raw string) time.Time {
	t, err := time.Parse(time.RFC3339, raw)
	if err != nil {
		panic("invalid githubBaseEpochStr: " + err.Error())
	}
	return t
}

// GitHubHandler procedurally serves api.github.com REST v3 endpoints at
// configurable repo, issue, PR, and comment history scale.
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
	if p, err := strconv.Atoi(r.URL.Query().Get("page")); err == nil && p > 0 {
		page = p
	}
	perPage = githubDefaultPerPage
	if pp, err := strconv.Atoi(r.URL.Query().Get("per_page")); err == nil && pp > 0 {
		if pp > githubMaxPerPage {
			pp = githubMaxPerPage
		}
		perPage = pp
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
				"core":   map[string]any{"limit": githubRateLimitCore, "remaining": githubRateLimitCore - githubRateLimitCoreUsed, "reset": time.Now().Add(time.Hour).Unix()},
				"search": map[string]any{"limit": githubRateLimitSearch, "remaining": githubRateLimitSearch - 1, "reset": time.Now().Add(time.Minute).Unix()},
			},
		})
		return
	case path == "user":
		gh.writeJSON(w, http.StatusOK, map[string]any{"login": githubBotAuthor, "id": 1})
		return
	case path == "graphql" || path == "api/graphql":
		gh.identityReq.Add(1)
		gh.writeJSON(w, http.StatusOK, map[string]any{
			"data": map[string]any{
				"viewer": map[string]any{"login": githubBotAuthor},
			},
		})
		return
	case len(parts) == githubInstallPartsLen && parts[0] == "app" && parts[1] == "installations" && parts[3] == "access_tokens":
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
	return num%githubCommentUserMod == 0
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
		{"name": "priority:p2"},
	}
}

func hasAllLabels(itemLabels []map[string]any, required []string) bool {
	if len(required) == 0 {
		return true
	}
	present := make(map[string]bool, len(itemLabels))
	for _, l := range itemLabels {
		if name, ok := l["name"].(string); ok {
			present[name] = true
		}
	}
	for _, req := range required {
		if !present[req] {
			return false
		}
	}
	return true
}

func (gh *GitHubHandler) buildIssueJSON(owner, repo string, rl repoLayout, num int) map[string]any {
	ts := itemTimestamp(num)
	state := rl.stateOf(num)
	obj := map[string]any{
		"id":         githubIssueIDBase + num,
		"number":     num,
		"title":      fmt.Sprintf("Mock item #%d in %s/%s", num, owner, repo),
		"state":      state,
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
			"ref":  fmt.Sprintf("fix/finding-%05d", num),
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
	if num == 1 && !rl.isPR(num) {
		return cfg.GitHubCommentsPerLedger
	}
	if rl.isPR(num) {
		return cfg.GitHubCommentsPerPR
	}
	return 1
}

func (gh *GitHubHandler) serveRepo(w http.ResponseWriter, r *http.Request, owner, repo string, rest []string) {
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
		if len(rest) == githubRepoMinParts && rest[2] == "comments" {
			gh.serveComments(w, r, owner, repo, rl, num, false)
			return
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
	case "labels":
		gh.writeJSON(w, http.StatusOK, []map[string]any{
			{"name": githubAuditLabel},
			{"name": githubComplianceLabel},
			{"name": githubRemediationLabel},
		})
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
				ref := fmt.Sprintf("fix/finding-%05d", num)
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
			"patch":     githubSyntheticDiffPatch,
		})
	}
	setLinkHeader(w, r, page, perPage, total)
	gh.writeJSON(w, http.StatusOK, out)
}

func (gh *GitHubHandler) serveSearchIssues(w http.ResponseWriter, r *http.Request) {
	gh.searchReq.Add(1)
	cfg := gh.store.Get()
	rl := gh.layout()
	q := r.URL.Query().Get("q")
	page, perPage := parsePageParams(r)

	wantPR := strings.Contains(q, "is:pr")
	wantIssue := strings.Contains(q, "is:issue")
	wantOpen := strings.Contains(q, "is:open")
	wantClosed := strings.Contains(q, "is:closed")
	wantMerged := strings.Contains(q, "is:merged")
	wantUnmerged := strings.Contains(q, "is:unmerged")

	owner := cfg.GitHubOrg
	repo := githubDefaultRepo
	for _, tok := range strings.Fields(q) {
		if slug, ok := strings.CutPrefix(tok, "repo:"); ok {
			if o, rName, ok := strings.Cut(slug, "/"); ok {
				owner, repo = o, rName
			}
		}
	}

	matching := make([]int, 0)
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
		matching = append(matching, num)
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
