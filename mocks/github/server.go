// Copyright 2026 The Kubernetes Authors.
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
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/cgi" // #nosec G504 -- Go >= 1.6.3 fixes CVE-2016-5386; required to serve git-http-backend CGI
	"net/url"
	"os"
	"os/exec"
	"path"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	defaultEnterpriseVersion = "3.17.0"
	defaultMintyPrefix       = "ghs_"
	defaultMintySuffix       = "mock_installation_0001"
	defaultBotID             = 1
	defaultBotType           = "Bot"
	maxPageSize              = 100
	gitHTTPBackendBinaryName = "git-http-backend"
	gitHTTPBackendDebianPath = "/usr/lib/git-core/git-http-backend"
	gitHTTPBackendRHPath     = "/usr/libexec/git-core/git-http-backend"
	contentTypeNosniff       = "nosniff"
)

var logSanitizer = strings.NewReplacer("\r", "", "\n", "")

func sanitizeLogValue(v string) string {
	return logSanitizer.Replace(v)
}

type ServerConfig struct {
	PublicHost string
	BotLogin   string
	Token      string
	GitBackend string
}

type Server struct {
	store      *Store
	publicHost string
	botUser    User
	token      string
	gitBackend string
}

func NewServer(store *Store, cfg ServerConfig) *Server {
	publicHost := strings.TrimSpace(cfg.PublicHost)
	if publicHost == "" {
		publicHost = defaultPublicHost
	}
	botLogin := strings.TrimSpace(cfg.BotLogin)
	if botLogin == "" {
		botLogin = defaultBotLogin
	}
	token := strings.TrimSpace(cfg.Token)
	if token == "" {
		token = defaultMintyPrefix + defaultMintySuffix
	}
	gitBackend := strings.TrimSpace(cfg.GitBackend)
	if gitBackend == "" {
		gitBackend = locateGitHTTPBackend()
	}
	return &Server{
		store:      store,
		publicHost: publicHost,
		botUser: User{
			Login: botLogin,
			ID:    defaultBotID,
			Type:  defaultBotType,
		},
		token:      token,
		gitBackend: gitBackend,
	}
}

func locateGitHTTPBackend() string {
	candidates := []string{
		gitHTTPBackendDebianPath,
		gitHTTPBackendRHPath,
	}
	if out, err := exec.Command(gitBinaryName, "--exec-path").Output(); err == nil {
		execPath := strings.TrimSpace(string(out))
		if execPath != "" {
			candidates = append([]string{path.Join(execPath, gitHTTPBackendBinaryName)}, candidates...)
		}
	}
	for _, candidate := range candidates {
		if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
			return candidate
		}
	}
	return ""
}

func (s *Server) MintyHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/token", s.handleMintyToken)
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, "ok\n")
	})
	return mux
}

func (s *Server) handleMintyToken(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.WriteHeader(http.StatusOK)
	_, _ = io.WriteString(w, s.token+"\n")
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	started := time.Now()
	rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
	defer func() {
		log.Printf("%q %q %d %s", sanitizeLogValue(r.Method), sanitizeLogValue(r.URL.Path), rec.status, time.Since(started).Round(time.Millisecond)) // #nosec G706 -- sanitized with CR/LF stripped and %q quoting
	}()

	s.setCommonHeaders(rec)

	reqPath := r.URL.Path

	// Mock control & Minty token endpoints.
	switch {
	case reqPath == "/_mock/healthz" || reqPath == "/healthz":
		rec.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(rec, "ok\n")
		return
	case reqPath == "/_mock/reset":
		s.handleMockReset(rec, r)
		return
	case strings.HasPrefix(reqPath, "/_mock/repos/"):
		s.handleMockSeed(rec, r)
		return
	case reqPath == "/token":
		s.handleMintyToken(rec, r)
		return
	case reqPath == "/api/graphql" || reqPath == "/graphql":
		s.handleGraphQL(rec, r)
		return
	}

	// Git smart HTTP: /{owner}/{repo}.git/...
	if isGitSmartHTTPPath(reqPath) {
		s.handleGitSmartHTTP(rec, r)
		return
	}

	// REST API: accept both GHES (/api/v3/...) and github.com api (/...) prefixes.
	apiPath := reqPath
	if strings.HasPrefix(apiPath, "/api/v3/") {
		apiPath = strings.TrimPrefix(apiPath, "/api/v3")
	} else if apiPath == "/api/v3" {
		apiPath = "/"
	}

	s.handleREST(rec, r, apiPath)
}

func (s *Server) setCommonHeaders(w http.ResponseWriter) {
	w.Header().Set("X-GitHub-Enterprise-Version", defaultEnterpriseVersion)
	w.Header().Set("X-RateLimit-Limit", "5000")
	w.Header().Set("X-RateLimit-Remaining", "4999")
	w.Header().Set("X-RateLimit-Reset", strconv.FormatInt(time.Now().Add(time.Hour).Unix(), 10))
	w.Header().Set("X-RateLimit-Resource", "core")
}

func isGitSmartHTTPPath(reqPath string) bool {
	trimmed := strings.TrimPrefix(reqPath, "/")
	parts := strings.Split(trimmed, "/")
	if len(parts) < 3 {
		return false
	}
	if !strings.HasSuffix(parts[1], ".git") {
		return false
	}
	rest := strings.Join(parts[2:], "/")
	return rest == "info/refs" || rest == "git-upload-pack" || rest == "git-receive-pack" || rest == "HEAD"
}

func (s *Server) handleGitSmartHTTP(w http.ResponseWriter, r *http.Request) {
	if s.gitBackend == "" {
		s.writeJSONError(w, http.StatusInternalServerError, "git-http-backend binary not found")
		return
	}
	trimmed := strings.TrimPrefix(r.URL.Path, "/")
	parts := strings.Split(trimmed, "/")
	owner := parts[0]
	repo := strings.TrimSuffix(parts[1], ".git")
	slug, err := s.store.repoKey(owner, repo)
	if err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := s.store.EnsureRepoSeeded(slug, false); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}

	handler := &cgi.Handler{
		Path: s.gitBackend,
		Dir:  s.store.ReposRoot(),
		Env: []string{
			"GIT_PROJECT_ROOT=" + s.store.ReposRoot(),
			"GIT_HTTP_EXPORT_ALL=1",
			"REMOTE_USER=" + s.botUser.Login,
		},
	}
	handler.ServeHTTP(w, r)
}

func (s *Server) handleMockReset(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		s.writeJSONError(w, http.StatusMethodNotAllowed, "POST required")
		return
	}
	if err := s.store.ResetAll(); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusOK, map[string]any{"reset": true})
}

func (s *Server) handleMockSeed(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		s.writeJSONError(w, http.StatusMethodNotAllowed, "POST required")
		return
	}
	rest := strings.TrimPrefix(r.URL.Path, "/_mock/repos/")
	parts := strings.Split(rest, "/")
	if len(parts) != 3 || parts[2] != "seed" {
		s.writeJSONError(w, http.StatusNotFound, "not found")
		return
	}
	slug, err := s.store.repoKey(parts[0], parts[1])
	if err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	var payload struct {
		Files map[string]string `json:"files"`
		Reset bool              `json:"reset"`
	}
	if err := json.NewDecoder(r.Body).Decode(&payload); err != nil && !errors.Is(err, io.EOF) {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := s.store.SeedFiles(slug, payload.Files, payload.Reset); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusOK, map[string]any{"seeded": slug})
}

func (s *Server) handleGraphQL(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		s.writeJSONError(w, http.StatusMethodNotAllowed, "POST required")
		return
	}
	// GraphQL viewer query used by providers/github/forge.py (whoami_graphql) to identify the App bot login.
	s.writeJSON(w, http.StatusOK, map[string]any{
		"data": map[string]any{
			"viewer": map[string]any{
				"login": s.botUser.Login,
			},
		},
	})
}

func (s *Server) handleREST(w http.ResponseWriter, r *http.Request, apiPath string) {
	switch {
	case apiPath == "/meta" && r.Method == http.MethodGet:
		s.writeJSON(w, http.StatusOK, map[string]any{
			"verifiable_password_authentication": false,
		})
		return
	case apiPath == "/user" && r.Method == http.MethodGet:
		s.writeJSON(w, http.StatusOK, s.botUser)
		return
	case apiPath == "/search/issues" && r.Method == http.MethodGet:
		s.handleSearchIssues(w, r)
		return
	case strings.HasPrefix(apiPath, "/repos/"):
		s.handleRepoREST(w, r, strings.TrimPrefix(apiPath, "/repos/"))
		return
	default:
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
	}
}

func (s *Server) handleRepoREST(w http.ResponseWriter, r *http.Request, tail string) {
	parts := strings.Split(strings.TrimSuffix(tail, "/"), "/")
	if len(parts) < 2 {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	owner, repo := parts[0], parts[1]
	slug, err := s.store.repoKey(owner, repo)
	if err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := s.store.EnsureRepoSeeded(slug, false); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}

	sub := parts[2:]
	if len(sub) == 0 {
		if r.Method == http.MethodGet {
			s.handleGetRepo(w, slug)
			return
		}
		s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}

	switch sub[0] {
	case "issues":
		s.handleIssuesREST(w, r, slug, sub[1:])
	case "pulls":
		s.handlePullsREST(w, r, slug, sub[1:])
	case "labels":
		s.handleLabelsREST(w, r, slug, sub[1:])
	case "branches":
		s.handleBranchesREST(w, r, slug, sub[1:])
	case "rules":
		// GET /repos/{owner}/{repo}/rules/branches/{branch}
		s.writeJSON(w, http.StatusOK, []any{})
	case "rulesets":
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
	case "git":
		s.handleGitREST(w, r, slug, sub[1:])
	case "contents":
		s.handleContentsREST(w, r, slug, sub[1:])
	case "collaborators":
		s.handleCollaboratorsREST(w, r, slug, sub[1:])
	case "statuses":
		s.handleStatusesREST(w, r, slug, sub[1:])
	case "commits":
		s.handleCommitsREST(w, r, slug, sub[1:])
	default:
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
	}
}

func (s *Server) handleGetRepo(w http.ResponseWriter, slug string) {
	parts := strings.SplitN(slug, "/", 2)
	s.writeJSON(w, http.StatusOK, map[string]any{
		"id":               1,
		"name":             parts[1],
		"full_name":        slug,
		"private":          true,
		"default_branch":   "main",
		"allow_auto_merge": false,
		"html_url":         fmt.Sprintf("https://%s/%s", s.publicHost, slug),
		"clone_url":        fmt.Sprintf("https://%s/%s.git", s.publicHost, slug),
		"owner":            map[string]any{"login": parts[0]},
		"permissions":      map[string]bool{"admin": true, "push": true, "pull": true},
	})
}

// --- Issues ---

func (s *Server) handleIssuesREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	// /issues
	if len(sub) == 0 {
		switch r.Method {
		case http.MethodGet:
			s.handleListIssues(w, r, slug)
		case http.MethodPost:
			s.handleCreateIssue(w, r, slug)
		default:
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
		return
	}

	// /issues/comments/{id}/reactions
	if len(sub) == 3 && sub[0] == "comments" && sub[2] == "reactions" && r.Method == http.MethodPost {
		s.writeJSON(w, http.StatusCreated, map[string]any{"id": 1, "content": "eyes"})
		return
	}

	number, err := strconv.Atoi(sub[0])
	if err != nil {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}

	if len(sub) == 1 {
		switch r.Method {
		case http.MethodGet:
			s.handleGetIssue(w, slug, number)
		case http.MethodPatch:
			s.handleUpdateIssue(w, r, slug, number)
		default:
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
		return
	}

	switch sub[1] {
	case "comments":
		if r.Method == http.MethodGet {
			s.handleListIssueComments(w, r, slug, number)
		} else if r.Method == http.MethodPost {
			s.handleCreateIssueComment(w, r, slug, number)
		} else {
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
	case "labels":
		if len(sub) == 2 && r.Method == http.MethodPost {
			s.handleAddIssueLabels(w, r, slug, number)
		} else if len(sub) == 3 && r.Method == http.MethodDelete {
			labelName, _ := url.PathUnescape(sub[2])
			s.handleRemoveIssueLabel(w, slug, number, labelName)
		} else {
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
	case "events":
		if r.Method == http.MethodGet {
			s.handleListIssueEvents(w, r, slug, number)
		} else {
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
	default:
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
	}
}

func (s *Server) handleCreateIssue(w http.ResponseWriter, r *http.Request, slug string) {
	var body struct {
		Title  string   `json:"title"`
		Body   string   `json:"body"`
		Labels []string `json:"labels"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	if strings.TrimSpace(body.Title) == "" {
		s.writeJSONError(w, http.StatusUnprocessableEntity, "title is required")
		return
	}

	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	now := time.Now().UTC()
	num := state.NextNumber
	state.NextNumber++

	rec := &IssueRecord{
		Number:    num,
		Title:     body.Title,
		Body:      body.Body,
		State:     "open",
		Labels:    dedupeLabels(body.Labels),
		User:      s.botUser,
		CreatedAt: now,
		UpdatedAt: now,
	}
	for _, labelName := range rec.Labels {
		s.ensureLabelExistsLocked(state, labelName)
	}
	state.Issues[num] = rec
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusCreated, s.formatIssue(slug, state, rec))
}

func (s *Server) handleListIssues(w http.ResponseWriter, r *http.Request, slug string) {
	query := r.URL.Query()
	wantState := query.Get("state")
	if wantState == "" {
		wantState = "open"
	}
	var wantLabels []string
	if raw := strings.TrimSpace(query.Get("labels")); raw != "" {
		for _, part := range strings.Split(raw, ",") {
			if trimmed := strings.TrimSpace(part); trimmed != "" {
				wantLabels = append(wantLabels, strings.ToLower(trimmed))
			}
		}
	}

	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	var matched []*IssueRecord
	for _, rec := range state.Issues {
		if wantState != "all" && rec.State != wantState {
			continue
		}
		if !hasAllLabels(rec.Labels, wantLabels) {
			continue
		}
		matched = append(matched, rec)
	}
	sort.Slice(matched, func(i, j int) bool {
		return matched[i].Number > matched[j].Number
	})
	paged := paginateSlice(matched, query)
	out := make([]map[string]any, 0, len(paged))
	for _, rec := range paged {
		out = append(out, s.formatIssue(slug, state, rec))
	}
	s.store.mu.Unlock()

	s.writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleGetIssue(w http.ResponseWriter, slug string, number int) {
	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	s.writeJSON(w, http.StatusOK, s.formatIssue(slug, state, rec))
}

func (s *Server) handleUpdateIssue(w http.ResponseWriter, r *http.Request, slug string, number int) {
	var body struct {
		Title       *string   `json:"title"`
		Body        *string   `json:"body"`
		State       *string   `json:"state"`
		StateReason *string   `json:"state_reason"`
		Labels      *[]string `json:"labels"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}

	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	now := time.Now().UTC()
	if body.Title != nil {
		rec.Title = *body.Title
	}
	if body.Body != nil {
		rec.Body = *body.Body
	}
	if body.State != nil && (*body.State == "open" || *body.State == "closed") {
		if *body.State == "closed" && rec.State != "closed" {
			rec.ClosedAt = &now
			closer := s.botUser
			rec.ClosedBy = &closer
			evID := state.NextID
			state.NextID++
			state.Events[number] = append(state.Events[number], &EventRecord{
				ID:        evID,
				Event:     "closed",
				Actor:     s.botUser,
				CreatedAt: now,
			})
		} else if *body.State == "open" {
			rec.ClosedAt = nil
		}
		rec.State = *body.State
	}
	if body.StateReason != nil {
		rec.StateReason = *body.StateReason
	}
	if body.Labels != nil {
		rec.Labels = dedupeLabels(*body.Labels)
		for _, labelName := range rec.Labels {
			s.ensureLabelExistsLocked(state, labelName)
		}
	}
	rec.UpdatedAt = now
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusOK, s.formatIssue(slug, state, rec))
}

func (s *Server) handleListIssueComments(w http.ResponseWriter, r *http.Request, slug string, number int) {
	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	if _, ok := state.Issues[number]; !ok {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	paged := paginateSlice(state.Comments[number], r.URL.Query())
	out := make([]map[string]any, 0, len(paged))
	for _, c := range paged {
		out = append(out, s.formatComment(slug, number, c, false))
	}
	s.store.mu.Unlock()
	s.writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleCreateIssueComment(w http.ResponseWriter, r *http.Request, slug string, number int) {
	var body struct {
		Body string `json:"body"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}

	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	now := time.Now().UTC()
	id := state.NextID
	state.NextID++
	comment := &CommentRecord{
		ID:        id,
		Body:      body.Body,
		User:      s.botUser,
		CreatedAt: now,
		UpdatedAt: now,
	}
	state.Comments[number] = append(state.Comments[number], comment)
	rec.UpdatedAt = now
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusCreated, s.formatComment(slug, number, comment, false))
}

func (s *Server) handleAddIssueLabels(w http.ResponseWriter, r *http.Request, slug string, number int) {
	var body struct {
		Labels []string `json:"labels"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}

	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	rec.Labels = dedupeLabels(append(rec.Labels, body.Labels...))
	for _, name := range rec.Labels {
		s.ensureLabelExistsLocked(state, name)
	}
	rec.UpdatedAt = time.Now().UTC()
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusOK, s.formatIssueLabels(state, rec.Labels))
}

func (s *Server) handleRemoveIssueLabel(w http.ResponseWriter, slug string, number int, labelName string) {
	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	var kept []string
	removed := false
	for _, existing := range rec.Labels {
		if strings.EqualFold(existing, labelName) {
			removed = true
			continue
		}
		kept = append(kept, existing)
	}
	if !removed {
		s.writeJSONError(w, http.StatusNotFound, "Label does not exist")
		return
	}
	rec.Labels = kept
	rec.UpdatedAt = time.Now().UTC()
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusOK, s.formatIssueLabels(state, rec.Labels))
}

func (s *Server) handleListIssueEvents(w http.ResponseWriter, r *http.Request, slug string, number int) {
	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	if _, ok := state.Issues[number]; !ok {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	paged := paginateSlice(state.Events[number], r.URL.Query())
	out := make([]map[string]any, 0, len(paged))
	for _, ev := range paged {
		out = append(out, map[string]any{
			"id":         ev.ID,
			"event":      ev.Event,
			"actor":      ev.Actor,
			"created_at": ev.CreatedAt.UTC().Format(time.RFC3339),
		})
	}
	s.store.mu.Unlock()
	s.writeJSON(w, http.StatusOK, out)
}

// --- Pull Requests ---

func (s *Server) handlePullsREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	if len(sub) == 0 {
		switch r.Method {
		case http.MethodGet:
			s.handleListPulls(w, r, slug)
		case http.MethodPost:
			s.handleCreatePull(w, r, slug)
		default:
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
		return
	}

	if len(sub) == 3 && sub[0] == "comments" && sub[2] == "reactions" && r.Method == http.MethodPost {
		s.writeJSON(w, http.StatusCreated, map[string]any{"id": 1, "content": "eyes"})
		return
	}

	number, err := strconv.Atoi(sub[0])
	if err != nil {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}

	if len(sub) == 1 {
		switch r.Method {
		case http.MethodGet:
			s.handleGetPull(w, r, slug, number)
		case http.MethodPatch:
			s.handleUpdatePull(w, r, slug, number)
		default:
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
		return
	}

	switch sub[1] {
	case "commits":
		if r.Method == http.MethodGet {
			s.handleListPullCommits(w, r, slug, number)
		} else {
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
	case "files":
		if r.Method == http.MethodGet {
			s.handleListPullFiles(w, r, slug, number)
		} else {
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
	case "comments":
		if r.Method == http.MethodGet {
			s.handleListPullComments(w, r, slug, number)
		} else {
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
	case "reviews":
		if r.Method == http.MethodGet {
			s.handleListPullReviews(w, r, slug, number)
		} else if r.Method == http.MethodPost {
			s.handleCreatePullReview(w, r, slug, number)
		} else {
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
	default:
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
	}
}

func (s *Server) handleCreatePull(w http.ResponseWriter, r *http.Request, slug string) {
	var body struct {
		Title string `json:"title"`
		Body  string `json:"body"`
		Head  string `json:"head"`
		Base  string `json:"base"`
		Draft bool   `json:"draft"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	if strings.TrimSpace(body.Title) == "" || strings.TrimSpace(body.Head) == "" || strings.TrimSpace(body.Base) == "" {
		s.writeJSONError(w, http.StatusUnprocessableEntity, "title, head, and base are required")
		return
	}
	headRef := body.Head
	if idx := strings.Index(headRef, ":"); idx >= 0 {
		headRef = headRef[idx+1:]
	}
	headSHA, err := s.store.ResolveRef(slug, headRef)
	if err != nil {
		s.writeJSONError(w, http.StatusUnprocessableEntity, fmt.Sprintf("head branch %q does not exist", headRef))
		return
	}
	baseSHA, err := s.store.ResolveRef(slug, body.Base)
	if err != nil {
		s.writeJSONError(w, http.StatusUnprocessableEntity, fmt.Sprintf("base branch %q does not exist", body.Base))
		return
	}

	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	// Reject duplicate open PR for same head+base (matches GitHub 422 behavior).
	for _, existing := range state.Issues {
		if existing.IsPullRequest && existing.State == "open" && existing.HeadRef == headRef && existing.BaseRef == body.Base {
			s.writeJSONError(w, http.StatusUnprocessableEntity, fmt.Sprintf("A pull request already exists for %s:%s", strings.SplitN(slug, "/", 2)[0], headRef))
			return
		}
	}

	now := time.Now().UTC()
	num := state.NextNumber
	state.NextNumber++
	rec := &IssueRecord{
		Number:        num,
		Title:         body.Title,
		Body:          body.Body,
		State:         "open",
		Draft:         body.Draft,
		User:          s.botUser,
		CreatedAt:     now,
		UpdatedAt:     now,
		IsPullRequest: true,
		HeadRef:       headRef,
		HeadSHA:       headSHA,
		BaseRef:       body.Base,
		BaseSHA:       baseSHA,
	}
	state.Issues[num] = rec
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusCreated, s.formatPull(slug, state, rec))
}

func (s *Server) handleListPulls(w http.ResponseWriter, r *http.Request, slug string) {
	query := r.URL.Query()
	wantState := query.Get("state")
	if wantState == "" {
		wantState = "open"
	}
	wantHead := query.Get("head")
	if idx := strings.Index(wantHead, ":"); idx >= 0 {
		wantHead = wantHead[idx+1:]
	}
	wantBase := query.Get("base")
	sortBy := query.Get("sort")
	if sortBy == "" {
		sortBy = "created"
	}
	direction := query.Get("direction")
	if direction == "" {
		direction = "desc"
	}

	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	var matched []*IssueRecord
	for _, rec := range state.Issues {
		if !rec.IsPullRequest {
			continue
		}
		if wantState != "all" && rec.State != wantState {
			continue
		}
		if wantHead != "" && rec.HeadRef != wantHead {
			continue
		}
		if wantBase != "" && rec.BaseRef != wantBase {
			continue
		}
		matched = append(matched, rec)
	}
	sort.Slice(matched, func(i, j int) bool {
		var less bool
		if sortBy == "updated" {
			if matched[i].UpdatedAt.Equal(matched[j].UpdatedAt) {
				less = matched[i].Number < matched[j].Number
			} else {
				less = matched[i].UpdatedAt.Before(matched[j].UpdatedAt)
			}
		} else {
			less = matched[i].Number < matched[j].Number
		}
		if direction == "asc" {
			return less
		}
		return !less
	})
	paged := paginateSlice(matched, query)
	out := make([]map[string]any, 0, len(paged))
	for _, rec := range paged {
		out = append(out, s.formatPull(slug, state, rec))
	}
	s.store.mu.Unlock()
	s.writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleGetPull(w http.ResponseWriter, r *http.Request, slug string, number int) {
	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok || !rec.IsPullRequest {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	headRev, baseRev := s.effectivePullRevs(slug, rec)
	if strings.Contains(r.Header.Get("Accept"), "diff") {
		s.store.mu.Unlock()
		diffText, diffErr := s.store.DiffPR(slug, baseRev, headRev)
		if diffErr != nil {
			s.writeJSONError(w, http.StatusInternalServerError, diffErr.Error())
			return
		}
		w.Header().Set("Content-Type", "application/vnd.github.v3.diff; charset=utf-8")
		w.Header().Set("X-Content-Type-Options", contentTypeNosniff)
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, diffText) // #nosec G705 -- unified git diff served as application/vnd.github.v3.diff with nosniff, never HTML
		return
	}
	payload := s.formatPull(slug, state, rec)
	s.store.mu.Unlock()
	s.writeJSON(w, http.StatusOK, payload)
}

func (s *Server) handleUpdatePull(w http.ResponseWriter, r *http.Request, slug string, number int) {
	var body struct {
		Title *string `json:"title"`
		Body  *string `json:"body"`
		State *string `json:"state"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}

	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok || !rec.IsPullRequest {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	now := time.Now().UTC()
	if body.Title != nil {
		rec.Title = *body.Title
	}
	if body.Body != nil {
		rec.Body = *body.Body
	}
	if body.State != nil && (*body.State == "open" || *body.State == "closed") {
		if *body.State == "closed" && rec.State != "closed" {
			// Freeze head SHA at close time (matching GitHub behavior in translate.py).
			if liveHead, resolveErr := s.store.ResolveRef(slug, rec.HeadRef); resolveErr == nil {
				rec.HeadSHA = liveHead
			}
			rec.ClosedAt = &now
			closer := s.botUser
			rec.ClosedBy = &closer
			evID := state.NextID
			state.NextID++
			state.Events[number] = append(state.Events[number], &EventRecord{
				ID:        evID,
				Event:     "closed",
				Actor:     s.botUser,
				CreatedAt: now,
			})
		} else if *body.State == "open" {
			rec.ClosedAt = nil
		}
		rec.State = *body.State
	}
	rec.UpdatedAt = now
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusOK, s.formatPull(slug, state, rec))
}

func (s *Server) handleListPullCommits(w http.ResponseWriter, r *http.Request, slug string, number int) {
	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok || !rec.IsPullRequest {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	headRev, baseRev := s.effectivePullRevs(slug, rec)
	s.store.mu.Unlock()

	commits, err := s.store.ListPRCommits(slug, baseRev, headRev)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	paged := paginateSlice(commits, r.URL.Query())
	out := make([]map[string]any, 0, len(paged))
	for _, c := range paged {
		out = append(out, map[string]any{
			"sha":      c.SHA,
			"html_url": fmt.Sprintf("https://%s/%s/commit/%s", s.publicHost, slug, c.SHA),
			"commit": map[string]any{
				"message": c.Message,
				"author": map[string]any{
					"name":  c.AuthorName,
					"email": c.AuthorEmail,
					"date":  c.AuthorDate,
				},
				"committer": map[string]any{
					"name":  c.CommitterName,
					"email": c.CommitterEmail,
					"date":  c.CommitterDate,
				},
			},
		})
	}
	s.writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleListPullFiles(w http.ResponseWriter, r *http.Request, slug string, number int) {
	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	rec, ok := state.Issues[number]
	if !ok || !rec.IsPullRequest {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	headRev, baseRev := s.effectivePullRevs(slug, rec)
	s.store.mu.Unlock()

	files, err := s.store.ListPRFiles(slug, baseRev, headRev)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	paged := paginateSlice(files, r.URL.Query())
	s.writeJSON(w, http.StatusOK, paged)
}

func (s *Server) handleListPullComments(w http.ResponseWriter, r *http.Request, slug string, number int) {
	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	if _, ok := state.Issues[number]; !ok {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	paged := paginateSlice(state.ReviewComments[number], r.URL.Query())
	out := make([]map[string]any, 0, len(paged))
	for _, c := range paged {
		out = append(out, s.formatComment(slug, number, c, true))
	}
	s.store.mu.Unlock()
	s.writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleListPullReviews(w http.ResponseWriter, r *http.Request, slug string, number int) {
	s.store.mu.Lock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	if _, ok := state.Issues[number]; !ok {
		s.store.mu.Unlock()
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	paged := paginateSlice(state.Reviews[number], r.URL.Query())
	out := make([]map[string]any, 0, len(paged))
	for _, rev := range paged {
		out = append(out, map[string]any{
			"id":           rev.ID,
			"state":        rev.State,
			"body":         rev.Body,
			"user":         rev.User,
			"submitted_at": rev.SubmittedAt.UTC().Format(time.RFC3339),
			"html_url":     fmt.Sprintf("https://%s/%s/pull/%d#pullrequestreview-%d", s.publicHost, slug, number, rev.ID),
		})
	}
	s.store.mu.Unlock()
	s.writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleCreatePullReview(w http.ResponseWriter, r *http.Request, slug string, number int) {
	var body struct {
		Body  string `json:"body"`
		Event string `json:"event"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	reviewState := strings.ToUpper(strings.TrimSpace(body.Event))
	switch reviewState {
	case "APPROVE":
		reviewState = "APPROVED"
	case "REQUEST_CHANGES":
		reviewState = "CHANGES_REQUESTED"
	case "", "COMMENT":
		reviewState = "COMMENTED"
	}

	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	if _, ok := state.Issues[number]; !ok {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	now := time.Now().UTC()
	id := state.NextID
	state.NextID++
	rev := &ReviewRecord{
		ID:          id,
		State:       reviewState,
		Body:        body.Body,
		User:        s.botUser,
		SubmittedAt: now,
	}
	state.Reviews[number] = append(state.Reviews[number], rev)
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusOK, map[string]any{
		"id":           rev.ID,
		"state":        rev.State,
		"body":         rev.Body,
		"user":         rev.User,
		"submitted_at": rev.SubmittedAt.UTC().Format(time.RFC3339),
	})
}

// --- Labels ---

func (s *Server) handleLabelsREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}

	if len(sub) == 0 {
		switch r.Method {
		case http.MethodGet:
			var labels []Label
			for _, label := range state.Labels {
				labels = append(labels, label)
			}
			sort.Slice(labels, func(i, j int) bool { return labels[i].Name < labels[j].Name })
			s.writeJSON(w, http.StatusOK, labels)
		case http.MethodPost:
			var body struct {
				Name        string `json:"name"`
				Color       string `json:"color"`
				Description string `json:"description"`
			}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				s.writeJSONError(w, http.StatusBadRequest, err.Error())
				return
			}
			key := strings.ToLower(strings.TrimSpace(body.Name))
			if key == "" {
				s.writeJSONError(w, http.StatusUnprocessableEntity, "name is required")
				return
			}
			if _, exists := state.Labels[key]; exists {
				s.writeJSONError(w, http.StatusUnprocessableEntity, "already_exists")
				return
			}
			id := state.NextID
			state.NextID++
			color := strings.TrimPrefix(strings.ToLower(strings.TrimSpace(body.Color)), "#")
			if color == "" {
				color = "ededed"
			}
			label := Label{ID: id, Name: body.Name, Color: color, Description: body.Description}
			state.Labels[key] = label
			if err := s.store.saveRepoLocked(slug, state); err != nil {
				s.writeJSONError(w, http.StatusInternalServerError, err.Error())
				return
			}
			s.writeJSON(w, http.StatusCreated, label)
		default:
			s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		}
		return
	}

	rawName, _ := url.PathUnescape(strings.Join(sub, "/"))
	key := strings.ToLower(rawName)
	existing, exists := state.Labels[key]
	switch r.Method {
	case http.MethodGet:
		if !exists {
			s.writeJSONError(w, http.StatusNotFound, "Not Found")
			return
		}
		s.writeJSON(w, http.StatusOK, existing)
	case http.MethodPatch:
		if !exists {
			s.writeJSONError(w, http.StatusNotFound, "Not Found")
			return
		}
		var body struct {
			NewName     *string `json:"new_name"`
			Name        *string `json:"name"`
			Color       *string `json:"color"`
			Description *string `json:"description"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			s.writeJSONError(w, http.StatusBadRequest, err.Error())
			return
		}
		if body.NewName != nil && *body.NewName != "" {
			existing.Name = *body.NewName
		} else if body.Name != nil && *body.Name != "" {
			existing.Name = *body.Name
		}
		if body.Color != nil {
			existing.Color = strings.TrimPrefix(strings.ToLower(strings.TrimSpace(*body.Color)), "#")
		}
		if body.Description != nil {
			existing.Description = *body.Description
		}
		delete(state.Labels, key)
		state.Labels[strings.ToLower(existing.Name)] = existing
		if err := s.store.saveRepoLocked(slug, state); err != nil {
			s.writeJSONError(w, http.StatusInternalServerError, err.Error())
			return
		}
		s.writeJSON(w, http.StatusOK, existing)
	case http.MethodDelete:
		if !exists {
			s.writeJSONError(w, http.StatusNotFound, "Not Found")
			return
		}
		delete(state.Labels, key)
		if err := s.store.saveRepoLocked(slug, state); err != nil {
			s.writeJSONError(w, http.StatusInternalServerError, err.Error())
			return
		}
		w.WriteHeader(http.StatusNoContent)
	default:
		s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
	}
}

// --- Branches, Git Refs, Contents, Collaborators, Statuses, Check-Runs ---

func (s *Server) handleBranchesREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	if r.Method != http.MethodGet {
		s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	if len(sub) == 0 {
		branches, err := s.store.ListBranches(slug, "")
		if err != nil {
			s.writeJSONError(w, http.StatusInternalServerError, err.Error())
			return
		}
		out := make([]map[string]any, 0, len(branches))
		for _, b := range branches {
			out = append(out, map[string]any{
				"name":      b.Name,
				"protected": false,
				"commit":    map[string]any{"sha": b.SHA},
			})
		}
		s.writeJSON(w, http.StatusOK, out)
		return
	}
	if sub[len(sub)-1] == "protection" {
		s.writeJSONError(w, http.StatusNotFound, "Branch not protected")
		return
	}
	branchName, _ := url.PathUnescape(strings.Join(sub, "/"))
	sha, err := s.store.ResolveRef(slug, branchName)
	if err != nil {
		s.writeJSONError(w, http.StatusNotFound, "Branch not found")
		return
	}
	info, err := s.store.CommitInfo(slug, sha)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusOK, map[string]any{
		"name":      branchName,
		"protected": false,
		"commit": map[string]any{
			"sha": info.SHA,
			"commit": map[string]any{
				"message": info.Message,
				"author": map[string]any{
					"name":  info.AuthorName,
					"email": info.AuthorEmail,
					"date":  info.AuthorDate,
				},
				"committer": map[string]any{
					"name":  info.CommitterName,
					"email": info.CommitterEmail,
					"date":  info.CommitterDate,
				},
			},
		},
	})
}

func (s *Server) handleGitREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	// GET /repos/{owner}/{repo}/git/matching-refs/heads/{prefix...}
	if r.Method == http.MethodGet && len(sub) >= 2 && sub[0] == "matching-refs" && sub[1] == "heads" {
		prefix, _ := url.PathUnescape(strings.Join(sub[2:], "/"))
		branches, err := s.store.ListBranches(slug, prefix)
		if err != nil {
			s.writeJSONError(w, http.StatusInternalServerError, err.Error())
			return
		}
		out := make([]map[string]any, 0, len(branches))
		for _, b := range branches {
			out = append(out, map[string]any{
				"ref": "refs/heads/" + b.Name,
				"object": map[string]any{
					"sha":  b.SHA,
					"type": "commit",
				},
			})
		}
		s.writeJSON(w, http.StatusOK, out)
		return
	}
	s.writeJSONError(w, http.StatusNotFound, "Not Found")
}

func (s *Server) handleContentsREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	filePath, _ := url.PathUnescape(strings.Join(sub, "/"))
	switch r.Method {
	case http.MethodGet:
		ref := r.URL.Query().Get("ref")
		isDir, data, sha, entries, err := s.store.ReadPath(slug, ref, filePath)
		if err != nil {
			s.writeJSONError(w, http.StatusNotFound, "Not Found")
			return
		}
		if isDir {
			s.writeJSON(w, http.StatusOK, entries)
			return
		}
		s.writeJSON(w, http.StatusOK, map[string]any{
			"type":     "file",
			"encoding": "base64",
			"size":     len(data),
			"name":     path.Base(filePath),
			"path":     strings.TrimPrefix(filePath, "/"),
			"sha":      sha,
			"content":  base64.StdEncoding.EncodeToString(data),
		})
	case http.MethodPut:
		if len(sub) == 0 {
			s.writeJSONError(w, http.StatusNotFound, "Not Found")
			return
		}
		var body struct {
			Message string `json:"message"`
			Content string `json:"content"`
			Branch  string `json:"branch"`
			SHA     string `json:"sha"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			s.writeJSONError(w, http.StatusBadRequest, err.Error())
			return
		}
		normalized := strings.ReplaceAll(strings.ReplaceAll(body.Content, "\n", ""), "\r", "")
		decoded, err := base64.StdEncoding.DecodeString(normalized)
		if err != nil {
			s.writeJSONError(w, http.StatusUnprocessableEntity, "content is not valid base64")
			return
		}
		created, blobSHA, commitSHA, err := s.store.WriteFile(slug, body.Branch, filePath, decoded, body.SHA, body.Message)
		if err != nil {
			if errors.Is(err, ErrConflict) {
				s.writeJSONError(w, http.StatusConflict, "sha does not match")
				return
			}
			s.writeJSONError(w, http.StatusInternalServerError, err.Error())
			return
		}
		status := http.StatusOK
		if created {
			status = http.StatusCreated
		}
		cleanPath := strings.TrimPrefix(filePath, "/")
		s.writeJSON(w, status, map[string]any{
			"content": map[string]any{
				"type": "file",
				"name": path.Base(cleanPath),
				"path": cleanPath,
				"sha":  blobSHA,
				"size": len(decoded),
			},
			"commit": map[string]any{
				"sha": commitSHA,
			},
		})
	case http.MethodDelete:
		if len(sub) == 0 {
			s.writeJSONError(w, http.StatusNotFound, "Not Found")
			return
		}
		var body struct {
			Message string `json:"message"`
			SHA     string `json:"sha"`
			Branch  string `json:"branch"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil && !errors.Is(err, io.EOF) {
			s.writeJSONError(w, http.StatusBadRequest, err.Error())
			return
		}
		commitSHA, err := s.store.DeleteFile(slug, body.Branch, filePath, body.SHA, body.Message)
		if err != nil {
			if errors.Is(err, os.ErrNotExist) {
				s.writeJSONError(w, http.StatusNotFound, "Not Found")
				return
			}
			if errors.Is(err, ErrConflict) {
				s.writeJSONError(w, http.StatusConflict, "sha does not match")
				return
			}
			s.writeJSONError(w, http.StatusInternalServerError, err.Error())
			return
		}
		s.writeJSON(w, http.StatusOK, map[string]any{
			"content": nil,
			"commit": map[string]any{
				"sha": commitSHA,
			},
		})
	default:
		s.writeJSONError(w, http.StatusMethodNotAllowed, "Method Not Allowed")
	}
}

func (s *Server) handleCollaboratorsREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	// GET /repos/{owner}/{repo}/collaborators/{login}/permission
	if r.Method == http.MethodGet && len(sub) == 2 && sub[1] == "permission" {
		login, _ := url.PathUnescape(sub[0])
		s.writeJSON(w, http.StatusOK, map[string]any{
			"permission": "write",
			"user":       User{Login: login, ID: 1, Type: "User"},
		})
		return
	}
	s.writeJSONError(w, http.StatusNotFound, "Not Found")
}

func (s *Server) handleStatusesREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	if r.Method != http.MethodPost || len(sub) != 1 {
		s.writeJSONError(w, http.StatusNotFound, "Not Found")
		return
	}
	sha := sub[0]
	var body struct {
		State       string `json:"state"`
		Context     string `json:"context"`
		Description string `json:"description"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		s.writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	s.store.mu.Lock()
	defer s.store.mu.Unlock()
	state, err := s.store.loadRepoLocked(slug)
	if err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	id := state.NextID
	state.NextID++
	rec := &StatusRecord{
		ID:          id,
		State:       body.State,
		Context:     body.Context,
		Description: body.Description,
		CreatedAt:   time.Now().UTC(),
	}
	state.Statuses[sha] = append(state.Statuses[sha], rec)
	if err := s.store.saveRepoLocked(slug, state); err != nil {
		s.writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.writeJSON(w, http.StatusCreated, rec)
}

func (s *Server) handleCommitsREST(w http.ResponseWriter, r *http.Request, slug string, sub []string) {
	// GET /repos/{owner}/{repo}/commits/{sha}/check-runs
	if r.Method == http.MethodGet && len(sub) == 2 && sub[1] == "check-runs" {
		s.writeJSON(w, http.StatusOK, map[string]any{
			"total_count": 0,
			"check_runs":  []any{},
		})
		return
	}
	s.writeJSONError(w, http.StatusNotFound, "Not Found")
}

// --- Search ---

func (s *Server) handleSearchIssues(w http.ResponseWriter, r *http.Request) {
	q := strings.TrimSpace(r.URL.Query().Get("q"))
	tokens := splitSearchQuery(q)

	var (
		wantRepo      string
		wantKind      string // "issue", "pr", ""
		wantState     string // "open", "closed", ""
		wantMerged    *bool
		wantAuthor    string
		includeLabels []string
		excludeLabels []string
		freeText      []string
	)

	for _, tok := range tokens {
		switch {
		case strings.HasPrefix(tok, "repo:"):
			wantRepo = strings.TrimPrefix(tok, "repo:")
		case tok == "is:issue":
			wantKind = "issue"
		case tok == "is:pr":
			wantKind = "pr"
		case tok == "is:open":
			wantState = "open"
		case tok == "is:closed":
			wantState = "closed"
		case tok == "is:merged":
			t := true
			wantMerged = &t
		case tok == "is:unmerged":
			f := false
			wantMerged = &f
		case strings.HasPrefix(tok, "author:"):
			wantAuthor = strings.TrimPrefix(tok, "author:")
		case strings.HasPrefix(tok, "label:"):
			includeLabels = append(includeLabels, strings.ToLower(unquote(strings.TrimPrefix(tok, "label:"))))
		case strings.HasPrefix(tok, "-label:"):
			excludeLabels = append(excludeLabels, strings.ToLower(unquote(strings.TrimPrefix(tok, "-label:"))))
		default:
			freeText = append(freeText, strings.ToLower(unquote(tok)))
		}
	}

	var slugs []string
	if wantRepo != "" {
		validSlug, err := s.store.parseRepoSlug(wantRepo)
		if err != nil {
			s.writeJSONError(w, http.StatusBadRequest, err.Error())
			return
		}
		slugs = []string{validSlug}
	}
	s.store.mu.Lock()
	if wantRepo == "" {
		for slug := range s.store.repos {
			slugs = append(slugs, slug)
		}
		sort.Strings(slugs)
	}

	type searchHit struct {
		slug  string
		state *RepoState
		rec   *IssueRecord
	}
	var hits []searchHit
	for _, slug := range slugs {
		state, err := s.store.loadRepoLocked(slug)
		if err != nil {
			continue
		}
		for _, rec := range state.Issues {
			if wantKind == "issue" && rec.IsPullRequest {
				continue
			}
			if wantKind == "pr" && !rec.IsPullRequest {
				continue
			}
			if wantState != "" && rec.State != wantState {
				continue
			}
			if wantMerged != nil {
				isMerged := rec.MergedAt != nil
				if isMerged != *wantMerged {
					continue
				}
			}
			if wantAuthor != "" && !matchesSearchAuthor(rec.User.Login, wantAuthor) {
				continue
			}
			if !hasAllLabels(rec.Labels, includeLabels) {
				continue
			}
			if hasAnyLabel(rec.Labels, excludeLabels) {
				continue
			}
			if len(freeText) > 0 {
				haystack := strings.ToLower(rec.Title + "\n" + rec.Body)
				matchedAll := true
				for _, term := range freeText {
					if !strings.Contains(haystack, term) {
						matchedAll = false
						break
					}
				}
				if !matchedAll {
					continue
				}
			}
			hits = append(hits, searchHit{slug: slug, state: state, rec: rec})
		}
	}

	sortBy := r.URL.Query().Get("sort")
	order := r.URL.Query().Get("order")
	if order == "" {
		order = "desc"
	}
	sort.Slice(hits, func(i, j int) bool {
		var less bool
		if sortBy == "updated" {
			less = hits[i].rec.UpdatedAt.Before(hits[j].rec.UpdatedAt)
		} else {
			less = hits[i].rec.CreatedAt.Before(hits[j].rec.CreatedAt)
		}
		if hits[i].rec.CreatedAt.Equal(hits[j].rec.CreatedAt) && hits[i].rec.UpdatedAt.Equal(hits[j].rec.UpdatedAt) {
			less = hits[i].rec.Number < hits[j].rec.Number
		}
		if order == "asc" {
			return less
		}
		return !less
	})

	totalCount := len(hits)
	paged := paginateSlice(hits, r.URL.Query())
	items := make([]map[string]any, 0, len(paged))
	for _, hit := range paged {
		items = append(items, s.formatIssue(hit.slug, hit.state, hit.rec))
	}
	s.store.mu.Unlock()

	s.writeJSON(w, http.StatusOK, map[string]any{
		"total_count":        totalCount,
		"incomplete_results": false,
		"items":              items,
	})
}

func matchesSearchAuthor(login, queryAuthor string) bool {
	if strings.EqualFold(login, queryAuthor) {
		return true
	}
	if strings.HasPrefix(queryAuthor, "app/") {
		slug := strings.TrimPrefix(queryAuthor, "app/")
		return strings.EqualFold(login, slug+"[bot]") || strings.EqualFold(strings.TrimSuffix(login, "[bot]"), slug)
	}
	return strings.EqualFold(strings.TrimSuffix(login, "[bot]"), queryAuthor)
}

func splitSearchQuery(q string) []string {
	var tokens []string
	var current strings.Builder
	inQuotes := false
	for _, r := range q {
		switch {
		case r == '"':
			inQuotes = !inQuotes
			current.WriteRune(r)
		case r == ' ' && !inQuotes:
			if current.Len() > 0 {
				tokens = append(tokens, current.String())
				current.Reset()
			}
		default:
			current.WriteRune(r)
		}
	}
	if current.Len() > 0 {
		tokens = append(tokens, current.String())
	}
	return tokens
}

func unquote(v string) string {
	return strings.Trim(v, `"`)
}

// --- Formatting & Helpers ---

func (s *Server) effectivePullRevs(slug string, rec *IssueRecord) (string, string) {
	headRev := rec.HeadSHA
	if rec.State == "open" && rec.HeadRef != "" {
		if liveHead, err := s.store.ResolveRef(slug, rec.HeadRef); err == nil {
			headRev = liveHead
		}
	}
	baseRev := rec.BaseSHA
	if rec.State == "open" && rec.BaseRef != "" {
		if liveBase, err := s.store.ResolveRef(slug, rec.BaseRef); err == nil {
			baseRev = liveBase
		}
	}
	return headRev, baseRev
}

func (s *Server) formatIssue(slug string, state *RepoState, rec *IssueRecord) map[string]any {
	kindPath := "issues"
	if rec.IsPullRequest {
		kindPath = "pull"
	}
	obj := map[string]any{
		"id":         rec.Number,
		"number":     rec.Number,
		"title":      rec.Title,
		"body":       rec.Body,
		"state":      rec.State,
		"user":       rec.User,
		"labels":     s.formatIssueLabels(state, rec.Labels),
		"assignees":  nonNilUsers(rec.Assignees),
		"html_url":   fmt.Sprintf("https://%s/%s/%s/%d", s.publicHost, slug, kindPath, rec.Number),
		"created_at": rec.CreatedAt.UTC().Format(time.RFC3339),
		"updated_at": rec.UpdatedAt.UTC().Format(time.RFC3339),
		"closed_at":  formatNullableTime(rec.ClosedAt),
	}
	if rec.StateReason != "" {
		obj["state_reason"] = rec.StateReason
	}
	if rec.IsPullRequest {
		obj["pull_request"] = map[string]any{
			"url":       fmt.Sprintf("https://%s/api/v3/repos/%s/pulls/%d", s.publicHost, slug, rec.Number),
			"html_url":  fmt.Sprintf("https://%s/%s/pull/%d", s.publicHost, slug, rec.Number),
			"merged_at": formatNullableTime(rec.MergedAt),
		}
	}
	return obj
}

func (s *Server) formatPull(slug string, state *RepoState, rec *IssueRecord) map[string]any {
	headSHA, baseSHA := s.effectivePullRevs(slug, rec)
	commitCount := 0
	if commits, err := s.store.ListPRCommits(slug, baseSHA, headSHA); err == nil {
		commitCount = len(commits)
	}
	changedFiles := 0
	if files, err := s.store.ListPRFiles(slug, baseSHA, headSHA); err == nil {
		changedFiles = len(files)
	}
	repoObj := map[string]any{
		"full_name": slug,
		"html_url":  fmt.Sprintf("https://%s/%s", s.publicHost, slug),
	}
	return map[string]any{
		"id":               rec.Number,
		"number":           rec.Number,
		"title":            rec.Title,
		"body":             rec.Body,
		"state":            rec.State,
		"draft":            rec.Draft,
		"user":             rec.User,
		"labels":           s.formatIssueLabels(state, rec.Labels),
		"html_url":         fmt.Sprintf("https://%s/%s/pull/%d", s.publicHost, slug, rec.Number),
		"created_at":       rec.CreatedAt.UTC().Format(time.RFC3339),
		"updated_at":       rec.UpdatedAt.UTC().Format(time.RFC3339),
		"closed_at":        formatNullableTime(rec.ClosedAt),
		"merged_at":        formatNullableTime(rec.MergedAt),
		"merge_commit_sha": nullableString(rec.MergeCommitSHA),
		"commits":          commitCount,
		"changed_files":    changedFiles,
		"head": map[string]any{
			"ref":  rec.HeadRef,
			"sha":  headSHA,
			"repo": repoObj,
		},
		"base": map[string]any{
			"ref":  rec.BaseRef,
			"sha":  baseSHA,
			"repo": repoObj,
		},
	}
}

func (s *Server) formatComment(slug string, number int, c *CommentRecord, isReviewComment bool) map[string]any {
	obj := map[string]any{
		"id":         c.ID,
		"body":       c.Body,
		"user":       c.User,
		"created_at": c.CreatedAt.UTC().Format(time.RFC3339),
		"updated_at": c.UpdatedAt.UTC().Format(time.RFC3339),
		"html_url":   fmt.Sprintf("https://%s/%s/issues/%d#issuecomment-%d", s.publicHost, slug, number, c.ID),
	}
	if isReviewComment {
		obj["path"] = c.Path
		obj["line"] = c.Line
		obj["html_url"] = fmt.Sprintf("https://%s/%s/pull/%d#discussion_r%d", s.publicHost, slug, number, c.ID)
	}
	return obj
}

func (s *Server) ensureLabelExistsLocked(state *RepoState, name string) {
	key := strings.ToLower(strings.TrimSpace(name))
	if key == "" {
		return
	}
	if _, ok := state.Labels[key]; !ok {
		id := state.NextID
		state.NextID++
		state.Labels[key] = Label{ID: id, Name: name, Color: "ededed"}
	}
}

func (s *Server) formatIssueLabels(state *RepoState, names []string) []Label {
	out := make([]Label, 0, len(names))
	for _, name := range names {
		if label, ok := state.Labels[strings.ToLower(name)]; ok {
			out = append(out, label)
		} else {
			out = append(out, Label{Name: name, Color: "ededed"})
		}
	}
	return out
}

func dedupeLabels(labels []string) []string {
	seen := make(map[string]struct{}, len(labels))
	var out []string
	for _, raw := range labels {
		trimmed := strings.TrimSpace(raw)
		if trimmed == "" {
			continue
		}
		key := strings.ToLower(trimmed)
		if _, ok := seen[key]; ok {
			continue
		}
		seen[key] = struct{}{}
		out = append(out, trimmed)
	}
	return out
}

func hasAllLabels(have, wantLower []string) bool {
	if len(wantLower) == 0 {
		return true
	}
	haveSet := make(map[string]struct{}, len(have))
	for _, l := range have {
		haveSet[strings.ToLower(l)] = struct{}{}
	}
	for _, w := range wantLower {
		if _, ok := haveSet[w]; !ok {
			return false
		}
	}
	return true
}

func hasAnyLabel(have, excludedLower []string) bool {
	if len(excludedLower) == 0 {
		return false
	}
	haveSet := make(map[string]struct{}, len(have))
	for _, l := range have {
		haveSet[strings.ToLower(l)] = struct{}{}
	}
	for _, e := range excludedLower {
		if _, ok := haveSet[e]; ok {
			return true
		}
	}
	return false
}

func paginateSlice[T any](items []T, query url.Values) []T {
	perPage := 30
	if raw := query.Get("per_page"); raw != "" {
		if parsed, err := strconv.Atoi(raw); err == nil && parsed > 0 {
			perPage = min(parsed, maxPageSize)
		}
	}
	page := 1
	if raw := query.Get("page"); raw != "" {
		if parsed, err := strconv.Atoi(raw); err == nil && parsed > 0 {
			page = parsed
		}
	}
	start := (page - 1) * perPage
	if start >= len(items) {
		return []T{}
	}
	end := min(start+perPage, len(items))
	return items[start:end]
}

func nonNilUsers(users []User) []User {
	if users == nil {
		return []User{}
	}
	return users
}

func formatNullableTime(t *time.Time) any {
	if t == nil {
		return nil
	}
	return t.UTC().Format(time.RFC3339)
}

func nullableString(v string) any {
	if v == "" {
		return nil
	}
	return v
}

func (s *Server) writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func (s *Server) writeJSONError(w http.ResponseWriter, status int, message string) {
	s.writeJSON(w, status, map[string]any{"message": message})
}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (r *statusRecorder) WriteHeader(code int) {
	r.status = code
	r.ResponseWriter.WriteHeader(code)
}
