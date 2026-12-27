// Copyright 2026 The Kubernetes Authors.
// Licensed under the Apache License, Version 2.0 (the "License");

package main

import (
	"cmp"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	DefaultEnterpriseVersion = "3.17.0"
	DefaultBotLogin          = "kube-agents[bot]"
	DefaultBranch            = "main"
	DefaultMintedValue       = "mock-eval-install-value"

	contentTypeHeader    = "Content-Type"
	textContentType      = "text/plain; charset=utf-8"
	metadataFlavorHeader = "Metadata-Flavor"
	metadataFlavorGoogle = "Google"
	adminResetPath       = "/_admin/reset"
	apiPrefix            = "/api/v3"
	httpsScheme          = "https://"
	stateOpen            = "open"
	stateClosed          = "closed"
)

var (
	smartHTTPPathRE = regexp.MustCompile(`^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)\.git/(info/refs|git-upload-pack|git-receive-pack)$`)
	gitServices     = map[string]bool{"git-upload-pack": true, "git-receive-pack": true}
)

// Config configures the mock GitHub Enterprise Server and token broker.
type Config struct {
	PublicHost, Owner, Repo, DefaultBranch, ReposDir string
	BotLogin, EnterpriseVersion, MintedValue         string
	Logger                                           *log.Logger
}

type issueComment struct {
	ID                   int
	Body                 string
	CreatedAt, UpdatedAt time.Time
}

type pullRecord struct {
	Number                             int
	Title, Body, State                 string
	Draft                              bool
	HeadRef, HeadSHA, BaseRef, BaseSHA string
	Labels                             []string
	Comments                           []issueComment
	CreatedAt, UpdatedAt               time.Time
	ClosedAt                           *time.Time
}

// Server serves the GHES API/Git smart-HTTP handler and the token broker handler.
type Server struct {
	cfg           Config
	store         *gitStore
	logger        *log.Logger
	oidcJWT       string
	mux           *http.ServeMux
	mu            sync.RWMutex
	nextPR        int
	nextCommentID int
	pulls         map[int]*pullRecord
	labels        map[string]map[string]any
	statuses      map[string]map[string]map[string]any
}

// New constructs and seeds a mock GHES Server.
func New(cfg Config) (*Server, error) {
	if cfg.PublicHost == "" || cfg.Owner == "" || cfg.Repo == "" || cfg.ReposDir == "" {
		return nil, errors.New("PublicHost, Owner, Repo, and ReposDir are required")
	}
	cfg.DefaultBranch = cmp.Or(cfg.DefaultBranch, DefaultBranch)
	cfg.BotLogin = cmp.Or(cfg.BotLogin, DefaultBotLogin)
	cfg.EnterpriseVersion = cmp.Or(cfg.EnterpriseVersion, DefaultEnterpriseVersion)
	cfg.MintedValue = cmp.Or(cfg.MintedValue, DefaultMintedValue)
	if cfg.Logger == nil {
		cfg.Logger = log.New(io.Discard, "", 0)
	}
	store, err := newGitStore(cfg)
	if err != nil {
		return nil, err
	}
	enc := base64.RawURLEncoding
	s := &Server{
		cfg: cfg, store: store, logger: cfg.Logger,
		oidcJWT: enc.EncodeToString([]byte(`{"alg":"RS256","typ":"JWT"}`)) + "." +
			enc.EncodeToString([]byte(`{"iss":"https://accounts.google.com","sub":"mock-eval-sa"}`)) + "." +
			enc.EncodeToString([]byte("mock-eval-signature-bytes")),
	}
	s.mux = s.buildRoutes()
	return s, s.Reset(context.Background())
}

// NewHandler returns the GHES + Git smart-HTTP http.Handler for cfg.
func NewHandler(cfg Config) (http.Handler, error) { return New(cfg) }

// Reset wipes and re-seeds the bare repository and clears all in-memory PR state.
func (s *Server) Reset(ctx context.Context) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := s.store.seed(ctx); err != nil {
		return err
	}
	s.nextPR, s.nextCommentID, s.pulls = 0, 0, map[int]*pullRecord{}
	s.labels, s.statuses = map[string]map[string]any{}, map[string]map[string]map[string]any{}
	return nil
}

// TokenBrokerHandler serves /token, health probes, /_admin/reset, and the GCE metadata OIDC stub.
func (s *Server) TokenBrokerHandler() http.Handler {
	mux := http.NewServeMux()
	ok := func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
	}
	mux.HandleFunc("GET /version", ok)
	mux.HandleFunc("GET /healthz", ok)
	mux.HandleFunc("POST "+adminResetPath, s.handleReset)
	mux.HandleFunc("POST /token", func(w http.ResponseWriter, r *http.Request) {
		var req map[string]any
		_ = decodeJSON(r, &req)
		s.logger.Printf("token-broker POST /token org=%v repos=%v -> 200", req["org_name"], req["repositories"])
		w.Header().Set(contentTypeHeader, textContentType)
		_, _ = io.WriteString(w, s.cfg.MintedValue)
	})
	mux.HandleFunc("GET /computeMetadata/v1/instance/service-accounts/default/identity", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(metadataFlavorHeader) != metadataFlavorGoogle {
			s.notImplemented(w, r)
			return
		}
		w.Header().Set(metadataFlavorHeader, metadataFlavorGoogle)
		w.Header().Set(contentTypeHeader, textContentType)
		_, _ = io.WriteString(w, s.oidcJWT)
	})
	mux.HandleFunc("/computeMetadata/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set(metadataFlavorHeader, metadataFlavorGoogle)
		http.NotFound(w, r)
	})
	mux.HandleFunc("/", s.notImplemented)
	return mux
}

// ServeHTTP handles GHES REST API, GraphQL, Git smart-HTTP, and admin reset requests.
func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("X-GitHub-Enterprise-Version", s.cfg.EnterpriseVersion)
	if m := smartHTTPPathRE.FindStringSubmatch(r.URL.EscapedPath()); m != nil {
		s.handleSmartHTTP(w, r, m[1], m[2], m[3])
		return
	}
	s.mux.ServeHTTP(w, r)
}

func (s *Server) buildRoutes() *http.ServeMux {
	mux := http.NewServeMux()
	repo := apiPrefix + "/repos/{owner}/{repo}"
	empty := func(w http.ResponseWriter, _ *http.Request) { writeJSON(w, http.StatusOK, []any{}) }
	mux.HandleFunc("POST "+adminResetPath, s.handleReset)
	mux.HandleFunc("POST /api/graphql", func(w http.ResponseWriter, r *http.Request) {
		var b struct {
			Query string `json:"query"`
		}
		if decodeJSON(r, &b) == nil && strings.Contains(b.Query, "viewer") {
			writeJSON(w, http.StatusOK, map[string]any{"data": map[string]any{"viewer": map[string]any{"login": s.cfg.BotLogin}}})
			return
		}
		s.notImplemented(w, r)
	})
	mux.HandleFunc("GET "+apiPrefix+"/meta", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"verifiable_password_authentication": false})
	})
	mux.HandleFunc("GET "+apiPrefix+"/user", func(w http.ResponseWriter, _ *http.Request) { writeJSON(w, http.StatusOK, s.botUser()) })
	mux.HandleFunc("GET "+repo, s.repoRoute(func(w http.ResponseWriter, _ *http.Request) {
		full := s.fullName()
		writeJSON(w, http.StatusOK, map[string]any{
			"id": 1, "name": s.cfg.Repo, "full_name": full, "private": false, "default_branch": s.cfg.DefaultBranch,
			"allow_auto_merge": false, "html_url": httpsScheme + s.cfg.PublicHost + "/" + full, "clone_url": httpsScheme + s.cfg.PublicHost + "/" + full + gitSuffix,
			"owner": map[string]any{"login": s.cfg.Owner, "type": "Organization"}, "permissions": map[string]bool{"admin": false, "push": true, "pull": true},
		})
	}))
	mux.HandleFunc("GET "+repo+"/git/refs/heads", s.repoRoute(func(w http.ResponseWriter, r *http.Request) { s.handleListRefs(w, r, "") }))
	mux.HandleFunc("GET "+repo+"/git/matching-refs/heads/{prefix...}", s.repoRoute(func(w http.ResponseWriter, r *http.Request) { s.handleListRefs(w, r, r.PathValue("prefix")) }))
	mux.HandleFunc("GET "+repo+"/branches/{branch...}", s.repoRoute(s.handleBranch))
	mux.HandleFunc("GET "+repo+"/rules/branches/{branch...}", s.repoRoute(empty))
	mux.HandleFunc("GET "+repo+"/commits", s.repoRoute(func(w http.ResponseWriter, r *http.Request) {
		perPage, _ := parsePagination(r)
		s.mu.RLock()
		sha, ok := s.store.resolveRef(r.Context(), cmp.Or(r.URL.Query().Get("sha"), "HEAD"))
		var commits []gitCommit
		var err error
		if ok {
			commits, err = s.store.logCommits(r.Context(), sha, perPage, false)
		}
		s.mu.RUnlock()
		if !ok || err != nil {
			writeJSON(w, http.StatusNotFound, map[string]string{"message": "Not Found"})
			return
		}
		writeJSON(w, http.StatusOK, s.commitObjects(commits))
	}))
	mux.HandleFunc("GET "+repo+"/commits/{sha}/status", s.repoRoute(s.handleStatus))
	mux.HandleFunc("POST "+repo+"/statuses/{sha}", s.repoRoute(s.handleStatus))
	mux.HandleFunc("GET "+repo+"/labels", s.repoRoute(s.handleLabels))
	mux.HandleFunc("POST "+repo+"/labels", s.repoRoute(s.handleLabels))
	mux.HandleFunc("GET "+repo+"/labels/{name}", s.repoRoute(s.handleLabels))
	mux.HandleFunc("PATCH "+repo+"/labels/{name}", s.repoRoute(s.handleLabels))
	mux.HandleFunc("GET "+repo+"/pulls", s.repoRoute(s.handleListPulls))
	mux.HandleFunc("POST "+repo+"/pulls", s.repoRoute(s.handleCreatePull))
	mux.HandleFunc("GET "+repo+"/pulls/{number}", s.pullRoute(false, s.handlePullGet))
	mux.HandleFunc("PATCH "+repo+"/pulls/{number}", s.pullRoute(true, s.handlePatchPull))
	mux.HandleFunc("GET "+repo+"/pulls/{number}/files", s.pullRoute(false, func(w http.ResponseWriter, r *http.Request, pr *pullRecord) {
		files, err := s.store.diffFiles(r.Context(), pr.BaseSHA, pr.HeadSHA)
		if err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"message": err.Error()})
			return
		}
		perPage, page := parsePagination(r)
		writeJSON(w, http.StatusOK, paginate(files, perPage, page))
	}))
	mux.HandleFunc("GET "+repo+"/pulls/{number}/commits", s.pullRoute(false, func(w http.ResponseWriter, r *http.Request, pr *pullRecord) {
		commits, err := s.store.logCommits(r.Context(), pr.BaseSHA+".."+pr.HeadSHA, 0, true)
		if err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"message": err.Error()})
			return
		}
		perPage, page := parsePagination(r)
		writeJSON(w, http.StatusOK, s.commitObjects(paginate(commits, perPage, page)))
	}))
	mux.HandleFunc("GET "+repo+"/pulls/{number}/reviews", s.pullRoute(false, func(w http.ResponseWriter, r *http.Request, _ *pullRecord) { empty(w, r) }))
	mux.HandleFunc("GET "+repo+"/pulls/{number}/comments", s.pullRoute(false, func(w http.ResponseWriter, r *http.Request, _ *pullRecord) { empty(w, r) }))
	mux.HandleFunc("GET "+repo+"/issues/{number}", s.pullRoute(false, func(w http.ResponseWriter, r *http.Request, pr *pullRecord) {
		writeJSON(w, http.StatusOK, s.prJSON(r.Context(), pr, true, false))
	}))
	mux.HandleFunc("GET "+repo+"/issues/{number}/comments", s.pullRoute(false, s.handleIssueCommentsGet))
	mux.HandleFunc("POST "+repo+"/issues/{number}/comments", s.pullRoute(true, s.handleIssueCommentsPost))
	mux.HandleFunc("POST "+repo+"/issues/{number}/labels", s.pullRoute(true, s.handleIssueLabels))
	mux.HandleFunc("DELETE "+repo+"/issues/{number}/labels/{label}", s.pullRoute(true, s.handleIssueLabels))
	mux.HandleFunc("/", s.notImplemented)
	return mux
}

func (s *Server) repoRoute(fn http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !strings.EqualFold(r.PathValue("owner"), s.cfg.Owner) || !strings.EqualFold(r.PathValue("repo"), s.cfg.Repo) {
			writeJSON(w, http.StatusNotFound, map[string]string{"message": "Not Found"})
			return
		}
		fn(w, r)
	}
}

func (s *Server) pullRoute(write bool, fn func(http.ResponseWriter, *http.Request, *pullRecord)) http.HandlerFunc {
	return s.repoRoute(func(w http.ResponseWriter, r *http.Request) {
		num, err := strconv.Atoi(r.PathValue("number"))
		if err != nil {
			writeJSON(w, http.StatusNotFound, map[string]string{"message": "Not Found"})
			return
		}
		if write {
			s.mu.Lock()
			defer s.mu.Unlock()
		} else {
			s.mu.RLock()
			defer s.mu.RUnlock()
		}
		pr, ok := s.pulls[num]
		if !ok {
			writeJSON(w, http.StatusNotFound, map[string]string{"message": "Not Found"})
			return
		}
		fn(w, r, pr)
	})
}

func (s *Server) handleReset(w http.ResponseWriter, r *http.Request) {
	if err := s.Reset(r.Context()); err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"message": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "reset"})
}

func (s *Server) handleSmartHTTP(w http.ResponseWriter, r *http.Request, owner, repo, endpoint string) {
	if !strings.EqualFold(owner, s.cfg.Owner) || !strings.EqualFold(repo, s.cfg.Repo) ||
		(endpoint == "info/refs" && ((r.Method != http.MethodGet && r.Method != http.MethodHead) || !gitServices[r.URL.Query().Get("service")])) {
		writeJSON(w, http.StatusNotFound, map[string]string{"message": "Not Found"})
		return
	}
	if endpoint != "info/refs" && r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"message": "Method Not Allowed"})
		return
	}
	if endpoint == "git-receive-pack" {
		s.mu.Lock()
		defer s.mu.Unlock()
		s.store.serveSmartHTTP(w, r, s.cfg.BotLogin)
		// Refresh open PR heads atomically under the same write lock with a non-cancelable
		// context so client disconnects cannot leave pr.HeadSHA stale.
		syncCtx := context.WithoutCancel(r.Context())
		now := time.Now().UTC()
		for _, pr := range s.pulls {
			if pr.State == stateOpen {
				if sha, ok := s.store.resolveRef(syncCtx, refsHeadsPrefix+pr.HeadRef); ok && sha != pr.HeadSHA {
					pr.HeadSHA, pr.UpdatedAt = sha, now
				}
			}
		}
		return
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	s.store.serveSmartHTTP(w, r, s.cfg.BotLogin)
}

func (s *Server) handleListRefs(w http.ResponseWriter, r *http.Request, prefix string) {
	s.mu.RLock()
	refs, err := s.store.listRefs(r.Context(), prefix)
	s.mu.RUnlock()
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"message": err.Error()})
		return
	}
	out := make([]map[string]any, 0, len(refs))
	for _, ref := range refs {
		out = append(out, map[string]any{"ref": ref.Ref, "object": map[string]string{"sha": ref.SHA, "type": "commit"}})
	}
	writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleBranch(w http.ResponseWriter, r *http.Request) {
	branch := r.PathValue("branch")
	if strings.HasSuffix(branch, "/protection") {
		writeJSON(w, http.StatusNotFound, map[string]string{"message": "Branch not protected"})
		return
	}
	s.mu.RLock()
	sha, ok := s.store.resolveRef(r.Context(), refsHeadsPrefix+branch)
	var commits []gitCommit
	if ok {
		commits, _ = s.store.logCommits(r.Context(), sha, 1, false)
	}
	s.mu.RUnlock()
	if !ok || len(commits) == 0 {
		writeJSON(w, http.StatusNotFound, map[string]string{"message": "Branch not found"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"name": branch, "protected": false, "commit": s.commitObjects(commits)[0]})
}

func (s *Server) handleStatus(w http.ResponseWriter, r *http.Request) {
	sha := r.PathValue("sha")
	if r.Method == http.MethodGet {
		s.mu.RLock()
		out := make([]map[string]any, 0, len(s.statuses[sha]))
		for _, st := range s.statuses[sha] {
			out = append(out, st)
		}
		s.mu.RUnlock()
		writeJSON(w, http.StatusOK, map[string]any{"state": "pending", "sha": sha, "statuses": out})
		return
	}
	var req map[string]any
	if decodeJSON(r, &req) != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"message": "invalid JSON"})
		return
	}
	ctxName, _ := req["context"].(string)
	s.mu.Lock()
	if s.statuses[sha] == nil {
		s.statuses[sha] = map[string]map[string]any{}
	}
	s.statuses[sha][ctxName] = req
	s.mu.Unlock()
	writeJSON(w, http.StatusCreated, req)
}

func (s *Server) handleLabels(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if name := r.PathValue("name"); name != "" {
		lbl, ok := s.labels[strings.ToLower(name)]
		if !ok {
			writeJSON(w, http.StatusNotFound, map[string]string{"message": "Not Found"})
			return
		}
		if r.Method == http.MethodPatch {
			var p map[string]any
			_ = decodeJSON(r, &p)
			for k, v := range p {
				lbl[k] = v
			}
		}
		writeJSON(w, http.StatusOK, lbl)
		return
	}
	if r.Method == http.MethodGet {
		out := make([]map[string]any, 0, len(s.labels))
		for _, l := range s.labels {
			out = append(out, l)
		}
		writeJSON(w, http.StatusOK, out)
		return
	}
	var req map[string]any
	if decodeJSON(r, &req) != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"message": "label name required"})
		return
	}
	labelName, _ := req["name"].(string)
	if labelName == "" {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"message": "label name required"})
		return
	}
	s.labels[strings.ToLower(labelName)] = req
	writeJSON(w, http.StatusCreated, req)
}

func (s *Server) handleListPulls(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	wantState, wantHead, wantBase := cmp.Or(q.Get("state"), stateOpen), stripOwnerPrefix(q.Get("head"), s.cfg.Owner), q.Get("base")
	s.mu.RLock()
	defer s.mu.RUnlock()
	var matched []*pullRecord
	for _, pr := range s.pulls {
		if (wantState == "all" || pr.State == wantState) && (wantHead == "" || pr.HeadRef == wantHead) && (wantBase == "" || pr.BaseRef == wantBase) {
			matched = append(matched, pr)
		}
	}
	asc, byUpd := q.Get("direction") == "asc", q.Get("sort") == "updated"
	slices.SortFunc(matched, func(a, b *pullRecord) int {
		ta, tb := a.CreatedAt, b.CreatedAt
		if byUpd {
			ta, tb = a.UpdatedAt, b.UpdatedAt
		}
		c := cmp.Or(ta.Compare(tb), cmp.Compare(a.Number, b.Number))
		if asc {
			return c
		}
		return -c
	})
	perPage, page := parsePagination(r)
	sliced := paginate(matched, perPage, page)
	out := make([]map[string]any, 0, len(sliced))
	for _, pr := range sliced {
		out = append(out, s.prJSON(r.Context(), pr, false, false))
	}
	writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleCreatePull(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Title, Body, Head, Base string
		Draft                   bool
	}
	if decodeJSON(r, &req) != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"message": "invalid JSON"})
		return
	}
	headRef, baseRef := stripOwnerPrefix(req.Head, s.cfg.Owner), cmp.Or(req.Base, s.cfg.DefaultBranch)
	s.mu.Lock()
	defer s.mu.Unlock()
	headSHA, okHead := s.store.resolveRef(r.Context(), refsHeadsPrefix+headRef)
	baseTip, okBase := s.store.resolveRef(r.Context(), refsHeadsPrefix+baseRef)
	if !okHead || !okBase {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]any{"message": "Validation Failed", "errors": []map[string]string{{"resource": "PullRequest", "code": "invalid", "field": "head"}}})
		return
	}
	for _, existing := range s.pulls {
		if existing.State == stateOpen && existing.HeadRef == headRef && existing.BaseRef == baseRef {
			writeJSON(w, http.StatusUnprocessableEntity, map[string]any{"message": "Validation Failed", "errors": []map[string]string{{"resource": "PullRequest", "code": "custom", "message": fmt.Sprintf("A pull request already exists for %s:%s.", s.cfg.Owner, headRef)}}})
			return
		}
	}
	mbOut, _ := s.store.bare(r.Context(), "merge-base", baseTip, headSHA)
	now := time.Now().UTC()
	s.nextPR++
	pr := &pullRecord{Number: s.nextPR, Title: req.Title, Body: req.Body, State: stateOpen, Draft: req.Draft, HeadRef: headRef, HeadSHA: headSHA, BaseRef: baseRef, BaseSHA: cmp.Or(strings.TrimSpace(string(mbOut)), baseTip), CreatedAt: now, UpdatedAt: now}
	s.pulls[pr.Number] = pr
	writeJSON(w, http.StatusCreated, s.prJSON(r.Context(), pr, false, true))
}

func (s *Server) handlePullGet(w http.ResponseWriter, r *http.Request, pr *pullRecord) {
	if strings.Contains(r.Header.Get("Accept"), "application/vnd.github.v3.diff") {
		diff, err := s.store.bare(r.Context(), "diff", "--no-renames", pr.BaseSHA, pr.HeadSHA)
		if err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"message": err.Error()})
			return
		}
		w.Header().Set(contentTypeHeader, textContentType)
		_, _ = w.Write(diff)
		return
	}
	writeJSON(w, http.StatusOK, s.prJSON(r.Context(), pr, false, true))
}

func (s *Server) handlePatchPull(w http.ResponseWriter, r *http.Request, pr *pullRecord) {
	var p struct{ Title, Body, State *string }
	if decodeJSON(r, &p) != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"message": "invalid JSON"})
		return
	}
	now := time.Now().UTC()
	if p.Title != nil {
		pr.Title = *p.Title
	}
	if p.Body != nil {
		pr.Body = *p.Body
	}
	if p.State != nil {
		if *p.State == stateClosed {
			if pr.State == stateOpen {
				if sha, ok := s.store.resolveRef(r.Context(), refsHeadsPrefix+pr.HeadRef); ok {
					pr.HeadSHA = sha
				}
			}
			pr.State, pr.ClosedAt = stateClosed, &now
		} else if *p.State == stateOpen {
			pr.State, pr.ClosedAt = stateOpen, nil
		}
	}
	pr.UpdatedAt = now
	writeJSON(w, http.StatusOK, s.prJSON(r.Context(), pr, false, true))
}

func (s *Server) handleIssueCommentsGet(w http.ResponseWriter, _ *http.Request, pr *pullRecord) {
	out := make([]map[string]any, 0, len(pr.Comments))
	for _, c := range pr.Comments {
		out = append(out, s.commentJSON(pr.Number, c))
	}
	writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleIssueCommentsPost(w http.ResponseWriter, r *http.Request, pr *pullRecord) {
	var req struct {
		Body string `json:"body"`
	}
	if decodeJSON(r, &req) != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"message": "invalid JSON"})
		return
	}
	now := time.Now().UTC()
	s.nextCommentID++
	c := issueComment{ID: s.nextCommentID, Body: req.Body, CreatedAt: now, UpdatedAt: now}
	pr.Comments = append(pr.Comments, c)
	pr.UpdatedAt = now
	writeJSON(w, http.StatusCreated, s.commentJSON(pr.Number, c))
}

func (s *Server) commentJSON(prNumber int, c issueComment) map[string]any {
	return map[string]any{
		"id": c.ID, "body": c.Body, "user": s.botUser(),
		"created_at": c.CreatedAt.Format(time.RFC3339), "updated_at": c.UpdatedAt.Format(time.RFC3339),
		"html_url": fmt.Sprintf("%s%s/%s/pull/%d#issuecomment-%d", httpsScheme, s.cfg.PublicHost, s.fullName(), prNumber, c.ID),
	}
}

func (s *Server) handleIssueLabels(w http.ResponseWriter, r *http.Request, pr *pullRecord) {
	if r.Method == http.MethodPost {
		var req struct {
			Labels []string `json:"labels"`
		}
		if decodeJSON(r, &req) != nil {
			writeJSON(w, http.StatusBadRequest, map[string]string{"message": "invalid JSON"})
			return
		}
		for _, name := range req.Labels {
			if !slices.ContainsFunc(pr.Labels, func(e string) bool { return strings.EqualFold(e, name) }) {
				pr.Labels = append(pr.Labels, name)
			}
		}
		writeJSON(w, http.StatusOK, s.labelObjectsLocked(pr.Labels))
		return
	}
	target, before := r.PathValue("label"), len(pr.Labels)
	pr.Labels = slices.DeleteFunc(pr.Labels, func(e string) bool { return strings.EqualFold(e, target) })
	if len(pr.Labels) == before {
		writeJSON(w, http.StatusNotFound, map[string]string{"message": "Label does not exist"})
		return
	}
	writeJSON(w, http.StatusOK, s.labelObjectsLocked(pr.Labels))
}

func (s *Server) fullName() string { return s.cfg.Owner + "/" + s.cfg.Repo }
func (s *Server) botUser() map[string]any {
	return map[string]any{"login": s.cfg.BotLogin, "id": 1, "type": "Bot"}
}

func (s *Server) commitObjects(commits []gitCommit) []map[string]any {
	out := make([]map[string]any, 0, len(commits))
	for _, c := range commits {
		author := map[string]string{"name": c.AuthorName, "email": c.AuthorEmail, "date": c.AuthorDate}
		committer := map[string]string{"name": c.CommitterName, "email": c.CommitterMail, "date": c.CommitterDate}
		out = append(out, map[string]any{"sha": c.SHA, "html_url": fmt.Sprintf("%s%s/%s/commit/%s", httpsScheme, s.cfg.PublicHost, s.fullName(), c.SHA), "author": s.botUser(), "commit": map[string]any{"message": c.Message, "author": author, "committer": committer}})
	}
	return out
}

func (s *Server) prJSON(ctx context.Context, pr *pullRecord, asIssue, withStats bool) map[string]any {
	full, htmlURL := s.fullName(), fmt.Sprintf("%s%s/%s/pull/%d", httpsScheme, s.cfg.PublicHost, s.fullName(), pr.Number)
	var closedAt any
	if pr.ClosedAt != nil {
		closedAt = pr.ClosedAt.Format(time.RFC3339)
	}
	obj := map[string]any{
		"number": pr.Number, "title": pr.Title, "body": pr.Body, "state": pr.State, "user": s.botUser(),
		"labels": s.labelObjectsLocked(pr.Labels), "html_url": htmlURL,
		"created_at": pr.CreatedAt.Format(time.RFC3339), "updated_at": pr.UpdatedAt.Format(time.RFC3339), "closed_at": closedAt,
	}
	if asIssue {
		obj["pull_request"] = map[string]any{"url": fmt.Sprintf("%s%s%s/repos/%s/pulls/%d", httpsScheme, s.cfg.PublicHost, apiPrefix, full, pr.Number), "html_url": htmlURL, "merged_at": nil}
		return obj
	}
	obj["draft"], obj["merged_at"], obj["auto_merge"] = pr.Draft, nil, nil
	obj["head"] = map[string]any{"ref": pr.HeadRef, "sha": pr.HeadSHA, "repo": map[string]any{"full_name": full}}
	obj["base"] = map[string]any{"ref": pr.BaseRef, "sha": pr.BaseSHA, "repo": map[string]any{"full_name": full}}
	if withStats {
		commits, _ := s.store.logCommits(ctx, pr.BaseSHA+".."+pr.HeadSHA, 0, false)
		files, _ := s.store.diffFiles(ctx, pr.BaseSHA, pr.HeadSHA)
		obj["commits"], obj["changed_files"] = len(commits), len(files)
	}
	return obj
}

func (s *Server) labelObjectsLocked(names []string) []map[string]any {
	out := make([]map[string]any, 0, len(names))
	for _, name := range names {
		if existing, ok := s.labels[strings.ToLower(name)]; ok {
			out = append(out, existing)
		} else {
			out = append(out, map[string]any{"name": name})
		}
	}
	return out
}

func (s *Server) notImplemented(w http.ResponseWriter, r *http.Request) {
	s.logger.Printf("501 Not Implemented: %s %s", r.Method, r.URL.EscapedPath())
	writeJSON(w, http.StatusNotImplemented, map[string]string{"message": fmt.Sprintf("not implemented in mock github: %s %s", r.Method, r.URL.EscapedPath())})
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set(contentTypeHeader, "application/json")
	w.WriteHeader(status)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(payload)
}

func decodeJSON(r *http.Request, dst any) error {
	defer func() { _ = r.Body.Close() }()
	return json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(dst)
}

func parsePagination(r *http.Request) (perPage, page int) {
	perPage, page = 30, 1
	if v, err := strconv.Atoi(r.URL.Query().Get("per_page")); err == nil && v > 0 {
		perPage = min(v, 100)
	}
	if v, err := strconv.Atoi(r.URL.Query().Get("page")); err == nil && v > 0 {
		page = v
	}
	return perPage, page
}

func paginate[T any](items []T, perPage, page int) []T {
	start := (page - 1) * perPage
	if start >= len(items) {
		return []T{}
	}
	return items[start:min(start+perPage, len(items))]
}

func stripOwnerPrefix(head, owner string) string {
	if prefix, branch, ok := strings.Cut(head, ":"); ok && strings.EqualFold(prefix, owner) {
		return branch
	}
	return head
}
