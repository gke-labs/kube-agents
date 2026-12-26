package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

var (
	validBaseBranchPattern      = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._/-]*$`)
	validRefsHeadsPrefixPattern = regexp.MustCompile(`^refs/heads/[A-Za-z0-9]`)
	validForgeNamePattern       = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`)
	// refusalStatuses are the API server's answers that refuse a patch for
	// what it holds: invalid against the CRD (422), denied by an admission
	// rule (400, 403, 422) or too large (413). Any other failure, a conflict
	// or a throttled call among them, is answered 500 patch_failed with the
	// error's text.
	refusalStatuses = map[int]bool{
		http.StatusBadRequest:            true,
		http.StatusForbidden:             true,
		http.StatusRequestEntityTooLarge: true,
		http.StatusUnprocessableEntity:   true,
	}
	allowedForgeProviders = map[string]bool{
		"github":               true,
		"gitlab":               true,
		"gitea":                true,
		"bitbucket":            true,
		"bitbucket-datacenter": true,
		"azure-devops":         true,
	}
)

const (
	repoTopologyAnnotation = "kubeagents.x-k8s.io/repository-topology"
	repoMetadataAnnotation = "kubeagents.x-k8s.io/repository-metadata"
	reposCacheTTL          = 10 * time.Second

	categoryMonorepo  = "monorepo"
	categoryInfra     = "infra"
	categoryWorkloads = "workloads"
	categoryIAM       = "iam"
	categoryContext   = "context"
	categoryCustom    = "custom"

	// The providers the PlatformAgent CRD's forge enum registers, as the
	// errors name them.
	allowedForgeProvidersText = "github, gitlab, gitea, bitbucket, bitbucket-datacenter, or azure-devops"
	// The provider a forge with no provider reads as.
	defaultForgeProvider = "github"

	// maxRepositoriesCount is the most repositories the console reads from
	// GITOPS_REPOS or saves. It is the console's own number, not the CRD's:
	// the PlatformAgent CRD puts its own limit on
	// spec.integration.repositories (MaxItems on Repositories in
	// k8s-operator/api/v1alpha1), which the console's role cannot read.
	// TestTheConsoleLimitCoversTheCRDs holds this number at or above the
	// CRD's. While the CRD's limit is lower, the API server refuses a longer
	// list and the save reports that refusal.
	maxRepositoriesCount = 2000
	// maxForgesCount is the most forges a save's body names. It equals the
	// CRD's limit on spec.integration.forges (MaxItems on Forges), and the
	// page sends back the forges the cluster declares, so a real save names
	// no more. TestTheConsoleLimitCoversTheCRDs holds it at or above the
	// CRD's.
	maxForgesCount      = 16
	maxBaseBranchLength = 200
	repositoriesTimeout = 10 * time.Second

	// maxRepositoriesBodyBytes is the body limit of a save: 3 MiB, the most
	// the API server takes as the body of one patch. A list that fills it
	// could not be stored anyway (an object is held to about 1.5 MiB), and
	// the body is read whole before its entries are counted, so more room
	// would only cost memory. 2,000 entries with names of 1,000 characters
	// fit.
	maxRepositoriesBodyBytes = 3 << 20

	// GET /api/repositories answers one page when the request names any of
	// these parameters, and the whole list when it names none.
	repositoriesParamPage     = "page"
	repositoriesParamPageSize = "page_size"
	repositoriesParamQuery    = "q"
	// defaultRepositoriesPageSize and maxRepositoriesPageSize bound one
	// page; the page offers 25, 50 and 100.
	defaultRepositoriesPageSize = 25
	maxRepositoriesPageSize     = 100
	// maxRepositoriesQueryLength bounds the search text, which travels in
	// the URL, in characters: the page's search boxes take as many.
	maxRepositoriesQueryLength = 200
	// insightsRepositoriesPreview is how many repositories GET /api/insights
	// carries. The page polls that route, so it gets the head of the list
	// and the total, and reads the rest in pages.
	insightsRepositoriesPreview = 50

	roleGitOps = "gitops"

	// The error codes of a save or a change that was not made.
	errCodeTooManyRepositories = "too_many_repositories"
	errCodeTooManyForges       = "too_many_forges"
	errCodeRequestTooLarge     = "request_too_large"
	errCodeSaveRefused         = "save_refused"
	errCodeListUnread          = "list_unread"

	// What a refused save tells the user. Each says that nothing was saved:
	// a save is one merge patch, which the API server applies whole or not
	// at all.
	tooManyRepositoriesDetail = "The list has %d repositories and at most %d can be saved. Nothing was saved."
	tooManyForgesDetail       = "The save names %d forges and at most %d can be saved. Nothing was saved."
	saveBodyTooLargeDetail    = "The repository list is larger than the %d bytes one save may carry. Nothing was saved."
	saveRefusedDetail         = "The cluster refused the repository list, so nothing was saved: %s"
	listUnreadDetail          = "The repository list could not be read from the PlatformAgent, so it was not changed. Try again."
	// The notice carries no detail of the failed read: the error names the
	// API server's address, which goes to the log only.
	listNotReadNotice = "The repository list could not be read from the PlatformAgent. What is shown may be out of date."
	// What refusalMessage puts after a reason the error text holds only the
	// start of.
	refusalShortenedMark = " ... (the cluster's message is longer; it is shortened here)"
	// upstreamStatusPrefix is how doJSON starts the error of a failed call,
	// and statusMessageKey how a Status object's message starts in its JSON.
	upstreamStatusPrefix = "HTTP %d: "
	statusMessageKey     = `"message":"`
	// maxCutEscapeBytes is the longest piece a cut can leave unfinished at
	// the end of a JSON string: an escape of the form \uXXXX.
	maxCutEscapeBytes = 6
	listCutNotice     = "The list given to the console at start holds %d more repositories than the %d it reads; those are not shown."
)

type forgeInfo struct {
	Name      string `json:"name"`
	Provider  string `json:"provider"`
	Host      string `json:"host,omitempty"`
	Namespace string `json:"namespace,omitempty"`
}

type repositoriesResponse struct {
	Topology     string           `json:"topology"`
	Repositories []repositoryInfo `json:"repositories"`
	Forges       []forgeInfo      `json:"forges"`
	// HelmValuesYAML covers the whole list, and a paged answer leaves it out.
	HelmValuesYAML string `json:"helm_values_yaml,omitempty"`
	// Total is the length of the whole list, whatever part Repositories
	// holds, and MaxRepositories the most a save takes.
	Total           int `json:"total"`
	MaxRepositories int `json:"max_repositories"`
	// Page is set on a paged answer.
	Page *repositoriesPage `json:"page,omitempty"`
	// Notice says why the list may be incomplete or out of date.
	Notice string `json:"notice,omitempty"`
	// Unread is true when the PlatformAgent could not be read for this
	// answer, so the list is an older one, the environment's or empty. The
	// page does not offer a save from such a list.
	Unread bool `json:"unread,omitempty"`
}

// repositoriesPage describes the page a paged answer holds: its number
// (from 1), its size, how many entries matched the search and how many pages
// they make.
type repositoriesPage struct {
	Number  int    `json:"number"`
	Size    int    `json:"size"`
	Pages   int    `json:"pages"`
	Matched int    `json:"matched"`
	Query   string `json:"query"`
}

// repositoriesPageQuery is a request for one page.
type repositoriesPageQuery struct {
	Number int
	Size   int
	Query  string
}

// clusterRefusalError is a save the API server refused for what it holds:
// the list is over the CRD's limit, an admission rule denied it, or the
// object would be too large (refusalStatuses).
type clusterRefusalError struct {
	status  int
	message string
}

func (e *clusterRefusalError) Error() string {
	return fmt.Sprintf("HTTP %d: %s", e.status, e.message)
}

type repositoriesSetRequest struct {
	Topology     string         `json:"topology"`
	Repositories repositoryList `json:"repositories"`
	Forges       forgeList      `json:"forges,omitempty"`
}

// repositoryList and forgeList are the lists of a save's body. Each is read
// one entry at a time and holds no entry past its limit: a body within the
// size limit can spell millions of empty entries, which must not be built in
// memory before they are counted.
type (
	repositoryList []repositoryInfo
	forgeList      []forgeInfo
)

// tooManyRepositoriesError is a save's list longer than the console takes.
type tooManyRepositoriesError struct{ count int }

func (e *tooManyRepositoriesError) Error() string {
	return fmt.Sprintf(tooManyRepositoriesDetail, e.count, maxRepositoriesCount)
}

// tooManyForgesError is a save that names more forges than the console takes.
type tooManyForgesError struct{ count int }

func (e *tooManyForgesError) Error() string {
	return fmt.Sprintf(tooManyForgesDetail, e.count, maxForgesCount)
}

func (l *repositoryList) UnmarshalJSON(raw []byte) error {
	entries, count, err := decodeListUpTo[repositoryInfo](raw, maxRepositoriesCount, "repositories")
	if err != nil {
		return err
	}
	if count > maxRepositoriesCount {
		return &tooManyRepositoriesError{count: count}
	}
	*l = entries
	return nil
}

func (l *forgeList) UnmarshalJSON(raw []byte) error {
	entries, count, err := decodeListUpTo[forgeInfo](raw, maxForgesCount, "forges")
	if err != nil {
		return err
	}
	if count > maxForgesCount {
		return &tooManyForgesError{count: count}
	}
	*l = entries
	return nil
}

// decodeListUpTo reads the JSON list raw, the value of the field name, one
// entry at a time. It returns the first limit entries and how many the list
// holds; the entries past limit are counted and not kept. A JSON null is no
// list and no entries.
func decodeListUpTo[T any](raw []byte, limit int, name string) ([]T, int, error) {
	if string(bytes.TrimSpace(raw)) == "null" {
		return nil, 0, nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('[') {
		return nil, 0, fmt.Errorf("%s is not a list", name)
	}
	out := []T{}
	count := 0
	for dec.More() {
		count++
		if count > limit {
			var skipped struct{}
			if err := dec.Decode(&skipped); err != nil {
				return nil, 0, err
			}
			continue
		}
		var entry T
		if err := dec.Decode(&entry); err != nil {
			return nil, 0, err
		}
		out = append(out, entry)
	}
	return out, count, nil
}

type platformAgentRepoSpec struct {
	Forge      string `json:"forge"`
	Repository string `json:"repository"`
	Role       string `json:"role"`
	BaseBranch string `json:"baseBranch,omitempty"`
	Namespace  string `json:"namespace,omitempty"`
}

type platformAgentCRForRepos struct {
	Metadata struct {
		Annotations map[string]string `json:"annotations,omitempty"`
	} `json:"metadata,omitempty"`
	Spec struct {
		Integration *struct {
			Forges       []forgeInfo             `json:"forges,omitempty"`
			Repositories []platformAgentRepoSpec `json:"repositories,omitempty"`
			GitHub       *struct {
				GitRepo string `json:"gitRepo,omitempty"`
				Org     string `json:"org,omitempty"`
			} `json:"github,omitempty"`
		} `json:"integration,omitempty"`
	} `json:"spec,omitempty"`
}

type repoMetadataPayload struct {
	Categories map[string]string `json:"categories"`
}

func inferCategory(repo, role string) string {
	lower := strings.ToLower(repo)
	switch {
	case strings.Contains(lower, "iam") || strings.Contains(lower, "rbac") || strings.Contains(lower, "policy") ||
		strings.Contains(lower, "policies") || strings.Contains(lower, "security") || strings.Contains(lower, "auth"):
		return categoryIAM
	case strings.Contains(lower, "infra") || strings.Contains(lower, "platform") || strings.Contains(lower, "cluster") ||
		strings.Contains(lower, "terraform") || strings.Contains(lower, "vpc") || strings.Contains(lower, "network"):
		return categoryInfra
	case strings.Contains(lower, "workload") || strings.Contains(lower, "app") || strings.Contains(lower, "microservice") ||
		strings.Contains(lower, "service") || strings.Contains(lower, "deploy"):
		return categoryWorkloads
	case strings.Contains(lower, "monorepo") || strings.Contains(lower, "fleet"):
		return categoryMonorepo
	case role == "context" || role == "project":
		return categoryContext
	case role == "gitops":
		return categoryInfra
	default:
		return categoryWorkloads
	}
}

func validateBaseBranch(b string) error {
	if b == "" {
		return nil
	}
	if len(b) > maxBaseBranchLength {
		return fmt.Errorf("baseBranch exceeds %d characters", maxBaseBranchLength)
	}
	if b == "HEAD" || b == "refs/heads/HEAD" {
		return fmt.Errorf("baseBranch may not be HEAD")
	}
	if strings.HasPrefix(b, "refs/heads/") && !validRefsHeadsPrefixPattern.MatchString(b) {
		return fmt.Errorf("baseBranch after refs/heads/ must start with a letter or digit and may not be HEAD")
	}
	if strings.HasPrefix(b, "heads/") {
		return fmt.Errorf("baseBranch may not start with heads/: write the branch name, or refs/heads/ and the name")
	}
	if strings.HasPrefix(b, "refs/heads/refs/heads/") || strings.HasPrefix(b, "refs/heads/heads/") {
		return fmt.Errorf("baseBranch may carry one refs/heads/ prefix, not nested prefixes")
	}
	if strings.Contains(b, "..") || strings.Contains(b, "/.") || strings.Contains(b, "//") ||
		strings.Contains(b, "@{") || strings.Contains(b, ".lock/") {
		return fmt.Errorf("baseBranch contains forbidden git sequences (.., /., //, @{, or .lock/)")
	}
	if strings.HasSuffix(b, "/") || strings.HasSuffix(b, ".") || strings.HasSuffix(b, ".lock") {
		return fmt.Errorf("baseBranch may not end with '/', '.', or '.lock'")
	}
	if !validBaseBranchPattern.MatchString(b) {
		return fmt.Errorf("baseBranch contains invalid characters")
	}
	return nil
}

func deriveTopology(repos []repositoryInfo, explicit string) string {
	top := strings.ToLower(strings.TrimSpace(explicit))
	if len(repos) == 0 {
		return "none"
	}
	if top != "" && top != "none" {
		return top
	}
	if len(repos) == 1 && repos[0].Role == "gitops" {
		return "monorepo"
	}
	if len(repos) > 1 && len(repos) <= 3 {
		hasContext := false
		for _, r := range repos {
			// Read-only repositories, context or project, make the
			// layout custom rather than a split of writable ones.
			if r.Role == "context" || r.Role == "project" {
				hasContext = true
				break
			}
		}
		if !hasContext {
			return "split"
		}
	}
	return "custom"
}

func generateHelmValuesYAML(forges []forgeInfo, repos []repositoryInfo) string {
	var sb strings.Builder
	sb.WriteString("platformAgent:\n  integration:\n    forges:\n")
	if len(forges) == 0 {
		sb.WriteString("      - name: github\n        provider: github\n")
	} else {
		for _, f := range forges {
			provider := f.Provider
			if provider == "" {
				provider = defaultForgeProvider
			}
			sb.WriteString(fmt.Sprintf("      - name: %s\n        provider: %s\n", f.Name, provider))
			if f.Host != "" {
				sb.WriteString(fmt.Sprintf("        host: %q\n", f.Host))
			}
			if f.Namespace != "" {
				sb.WriteString(fmt.Sprintf("        namespace: %q\n", f.Namespace))
			}
		}
	}
	sb.WriteString("    repositories:\n")
	if len(repos) == 0 {
		sb.WriteString("      []\n")
	} else {
		for _, r := range repos {
			forgeName := r.Forge
			if forgeName == "" {
				forgeName = r.Provider
				if forgeName == "" {
					forgeName = "github"
				}
			}
			sb.WriteString(fmt.Sprintf("      - forge: %s\n        repository: %s\n        role: %s\n", forgeName, r.Repository, r.Role))
			if r.BaseBranch != "" {
				sb.WriteString(fmt.Sprintf("        baseBranch: %s\n", r.BaseBranch))
			}
		}
	}
	return sb.String()
}

func (s *server) currentRepositories(ctx context.Context) []repositoryInfo {
	repos, _ := s.readRepositories(ctx)
	return repos
}

func (s *server) currentRepositoriesFresh(ctx context.Context) []repositoryInfo {
	state := s.readRepositoriesStateWithRefresh(ctx, true)
	return state.repos
}

// readRepositories is the current list and whether the PlatformAgent could
// not be read for it.
func (s *server) readRepositories(ctx context.Context) (repos []repositoryInfo, unread bool) {
	state := s.readRepositoriesState(ctx)
	return state.repos, state.unread
}

// repositoriesState is the list with everything an answer says about it.
type repositoriesState struct {
	repos    []repositoryInfo
	topology string
	forges   []forgeInfo
	notice   string
	unread   bool
}

// readRepositoriesState reads the list again and returns it with its
// topology, forges, notice and unread mark, all taken under one hold of the
// lock so that they describe the same read.
func (s *server) readRepositoriesState(ctx context.Context) repositoriesState {
	return s.readRepositoriesStateWithRefresh(ctx, false)
}

func (s *server) readRepositoriesStateWithRefresh(ctx context.Context, forceRefresh bool) repositoriesState {
	if s.kube != nil || !s.hasCachedRepositories() {
		s.refreshRepositories(ctx, forceRefresh)
	}

	s.reposMu.RLock()
	defer s.reposMu.RUnlock()
	state := repositoriesState{
		repos:    s.cachedRepos,
		topology: s.cachedTopology,
		forges:   s.cachedForges,
		notice:   s.cachedNotice,
		unread:   s.cachedUnread,
	}
	if state.repos == nil {
		state.repos = s.cfg.Repositories
	}
	if state.repos == nil {
		state.repos = []repositoryInfo{}
	}
	return state
}

func (s *server) hasCachedRepositories() bool {
	s.reposMu.RLock()
	defer s.reposMu.RUnlock()
	return s.cachedRepos != nil
}

func (s *server) refreshRepositoriesFromCluster(ctx context.Context) {
	s.refreshRepositories(ctx, false)
}

func (s *server) refreshRepositories(ctx context.Context, force bool) {
	s.reposMu.Lock()
	defer s.reposMu.Unlock()
	if s.kube == nil && s.cachedRepos != nil {
		return
	}
	s.channelCacheMu.Lock()
	cacheOn := s.channelCacheEnabled
	s.channelCacheMu.Unlock()
	if !force && cacheOn && s.cachedRepos != nil && !s.reposCachedAt.IsZero() && time.Since(s.reposCachedAt) < reposCacheTTL {
		return
	}

	repos := s.cfg.Repositories
	if repos == nil {
		repos = []repositoryInfo{}
	}
	notice, unread := "", false
	if s.cfg.RepositoriesCut > 0 {
		notice = fmt.Sprintf(listCutNotice, s.cfg.RepositoriesCut, maxRepositoriesCount)
	}
	explicitTopology := ""
	forges := []forgeInfo{{Name: "github", Provider: "github"}}

	if s.kube != nil {
		var pa platformAgentCRForRepos
		path := fmt.Sprintf(platformAgentsAPIPath, s.cfg.PodNamespace, s.cfg.PlatformAgentName)
		if err := s.kube.get(ctx, path, &pa); err == nil {
			if pa.Metadata.Annotations != nil {
				explicitTopology = pa.Metadata.Annotations[repoTopologyAnnotation]
			}
			if pa.Spec.Integration != nil {
				if len(pa.Spec.Integration.Forges) > 0 {
					forges = pa.Spec.Integration.Forges
				}
				forgeMap := map[string]forgeInfo{}
				for _, f := range forges {
					forgeMap[f.Name] = f
				}

				var catMap map[string]string
				if rawMeta := pa.Metadata.Annotations[repoMetadataAnnotation]; rawMeta != "" {
					var meta repoMetadataPayload
					if err := json.Unmarshal([]byte(rawMeta), &meta); err == nil {
						catMap = meta.Categories
					}
				}

				crRepos := make([]repositoryInfo, 0, len(pa.Spec.Integration.Repositories))
				for _, r := range pa.Spec.Integration.Repositories {
					fName := r.Forge
					if fName == "" {
						fName = "github"
					}
					fInfo := forgeMap[fName]
					provider := fInfo.Provider
					if provider == "" {
						provider = "github"
					}
					cat := ""
					if catMap != nil {
						cat = catMap[r.Repository]
					}
					if cat == "" {
						cat = inferCategory(r.Repository, r.Role)
					}
					info := repositoryInfo{
						Forge:      fName,
						Provider:   provider,
						Host:       fInfo.Host,
						Repository: r.Repository,
						Role:       r.Role,
						BaseBranch: r.BaseBranch,
						Category:   cat,
					}
					info.URL = repositoryURL(info)
					crRepos = append(crRepos, info)
				}
				if len(crRepos) == 0 && pa.Spec.Integration.GitHub != nil {
					if gitRepo := strings.TrimSpace(pa.Spec.Integration.GitHub.GitRepo); gitRepo != "" {
						org := strings.TrimSpace(pa.Spec.Integration.GitHub.Org)
						if org != "" && !strings.Contains(gitRepo, "/") && !strings.Contains(gitRepo, "://") {
							gitRepo = org + "/" + gitRepo
						}
						cat := ""
						if catMap != nil {
							cat = catMap[gitRepo]
						}
						if cat == "" {
							cat = inferCategory(gitRepo, "gitops")
						}
						info := repositoryInfo{
							Forge:      "github",
							Provider:   "github",
							Repository: gitRepo,
							Role:       "gitops",
							Category:   cat,
						}
						info.URL = repositoryURL(info)
						crRepos = append(crRepos, info)
					}
				}
				repos = crRepos
				notice = ""
			}
		} else {
			// The list is not shown as empty or stale without saying so.
			log.Printf(logPrefix+"could not read the repository list from the PlatformAgent: %v", err)
			notice = listNotReadNotice
			unread = true
			if s.cachedRepos != nil {
				s.cachedNotice, s.cachedUnread = notice, true
				return
			}
		}
	}

	topology := deriveTopology(repos, explicitTopology)

	for i := range repos {
		if repos[i].Category == "" {
			repos[i].Category = inferCategory(repos[i].Repository, repos[i].Role)
		}
		if repos[i].URL == "" {
			repos[i].URL = repositoryURL(repos[i])
		}
	}

	s.cachedRepos = repos
	s.cachedTopology = topology
	s.cachedForges = forges
	if !unread && ctx.Err() == nil {
		s.reposCachedAt = time.Now()
	} else {
		s.reposCachedAt = time.Time{}
	}
	s.cachedNotice, s.cachedUnread = notice, unread
}

// repositoriesToChange is the current list for a change that starts from it
// (connect, disconnect). It forces a live read bypassing reposCacheTTL so a
// concurrent kubectl/Helm/GitOps edit cannot be overwritten. ok is false when
// the PlatformAgent could not be read just now.
func (s *server) repositoriesToChange(ctx context.Context) (repos []repositoryInfo, ok bool) {
	state := s.readRepositoriesStateWithRefresh(ctx, true)
	return state.repos, !state.unread
}

// parseRepositoriesPageQuery reads the paging parameters of a list request.
// paged is false when the request names none of them.
func parseRepositoriesPageQuery(values url.Values) (query repositoriesPageQuery, paged bool, err error) {
	query = repositoriesPageQuery{Number: 1, Size: defaultRepositoriesPageSize}
	for _, name := range []string{repositoriesParamPage, repositoriesParamPageSize, repositoriesParamQuery} {
		if values.Has(name) {
			paged = true
		}
	}
	if raw := values.Get(repositoriesParamPage); raw != "" {
		if query.Number, err = strconv.Atoi(raw); err != nil || query.Number < 1 {
			return query, paged, fmt.Errorf("%s must be a whole number from 1", repositoriesParamPage)
		}
	}
	if raw := values.Get(repositoriesParamPageSize); raw != "" {
		if query.Size, err = strconv.Atoi(raw); err != nil || query.Size < 1 || query.Size > maxRepositoriesPageSize {
			return query, paged, fmt.Errorf("%s must be a whole number from 1 to %d", repositoriesParamPageSize, maxRepositoriesPageSize)
		}
	}
	query.Query = strings.TrimSpace(values.Get(repositoriesParamQuery))
	if utf8.RuneCountInString(query.Query) > maxRepositoriesQueryLength {
		return query, paged, fmt.Errorf("%s may hold at most %d characters", repositoriesParamQuery, maxRepositoriesQueryLength)
	}
	return query, paged, nil
}

// pageOfRepositories returns one page of the repositories whose name
// contains the search text, compared without case, in the list's own order.
// A page number past the end gives the last page, so a list that shrank
// under the reader still shows something.
func pageOfRepositories(repos []repositoryInfo, query repositoriesPageQuery) ([]repositoryInfo, repositoriesPage) {
	matched := repos
	if query.Query != "" {
		needle := strings.ToLower(query.Query)
		matched = make([]repositoryInfo, 0, len(repos))
		for _, r := range repos {
			if strings.Contains(strings.ToLower(r.Repository), needle) {
				matched = append(matched, r)
			}
		}
	}
	pages := (len(matched) + query.Size - 1) / query.Size
	if pages < 1 {
		pages = 1
	}
	number := query.Number
	if number > pages {
		number = pages
	}
	start := (number - 1) * query.Size
	end := start + query.Size
	if end > len(matched) {
		end = len(matched)
	}
	items := make([]repositoryInfo, end-start)
	copy(items, matched[start:end])
	return items, repositoriesPage{Number: number, Size: query.Size, Pages: pages, Matched: len(matched), Query: query.Query}
}

// repositoriesPreview is the head of the list for GET /api/insights: the
// list as it is when it fits, and otherwise its first entries with the
// gitops repository moved to the front when it sits further down, because
// the page names that one as the pull request target.
func repositoriesPreview(repos []repositoryInfo) []repositoryInfo {
	if len(repos) <= insightsRepositoriesPreview {
		return repos
	}
	preview := make([]repositoryInfo, 0, insightsRepositoriesPreview)
	for i, r := range repos {
		if r.Role == roleGitOps && i >= insightsRepositoriesPreview {
			preview = append(preview, r)
			break
		}
	}
	return append(preview, repos[:insightsRepositoriesPreview-len(preview)]...)
}

func (s *server) handleRepositoriesGet(w http.ResponseWriter, r *http.Request) {
	query, paged, err := parseRepositoriesPageQuery(r.URL.Query())
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid_page", "The list request is not valid: "+err.Error()+".")
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), repositoriesTimeout)
	defer cancel()

	state := s.readRepositoriesState(ctx)
	repos, topology, forges := state.repos, state.topology, state.forges
	notice, unread := state.notice, state.unread

	if forges == nil {
		forges = []forgeInfo{{Name: "github", Provider: "github"}}
	}

	res := repositoriesResponse{
		Topology:        topology,
		Repositories:    repos,
		Forges:          forges,
		Total:           len(repos),
		MaxRepositories: maxRepositoriesCount,
		Notice:          notice,
		Unread:          unread,
	}
	if paged {
		items, page := pageOfRepositories(repos, query)
		res.Repositories, res.Page = items, &page
	} else {
		res.HelmValuesYAML = generateHelmValuesYAML(forges, repos)
	}
	writeJSON(w, http.StatusOK, res)
}

// decodeRepositoriesSave reads a save's body into req. It answers the
// request and returns false when the body is too large or is not JSON.
func decodeRepositoriesSave(w http.ResponseWriter, r *http.Request, req any) bool {
	r.Body = http.MaxBytesReader(w, r.Body, maxRepositoriesBodyBytes)
	if err := json.NewDecoder(r.Body).Decode(req); err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			writeError(w, http.StatusRequestEntityTooLarge, errCodeRequestTooLarge, fmt.Sprintf(saveBodyTooLargeDetail, maxRepositoriesBodyBytes))
			return false
		}
		var tooMany *tooManyRepositoriesError
		if errors.As(err, &tooMany) {
			writeError(w, http.StatusBadRequest, errCodeTooManyRepositories, tooMany.Error())
			return false
		}
		var tooManyForges *tooManyForgesError
		if errors.As(err, &tooManyForges) {
			writeError(w, http.StatusBadRequest, errCodeTooManyForges, tooManyForges.Error())
			return false
		}
		writeError(w, http.StatusBadRequest, "invalid_json", "Request body is not valid JSON.")
		return false
	}
	return true
}

// writeSaveError answers a save the cluster did not take. A refusal carries
// the API server's own reason; anything else is a failure, with what the
// handler says of it.
func writeSaveError(w http.ResponseWriter, err error, failure string) {
	var refusal *clusterRefusalError
	if errors.As(err, &refusal) {
		writeError(w, http.StatusUnprocessableEntity, errCodeSaveRefused, fmt.Sprintf(saveRefusedDetail, refusal.message))
		return
	}
	writeError(w, http.StatusInternalServerError, "patch_failed", fmt.Sprintf(failure, err))
}

// refusalMessage is the reason in a failed API call's error text: the
// message of the Status object the API server answered with. The error keeps
// only the start of a long answer (maxUpstreamErrorBytes), so the Status
// object may be cut; then the reason is what the cut left of its message,
// marked as shortened. With no Status object it is the answer's text.
func refusalMessage(status int, err error) string {
	text := strings.TrimPrefix(err.Error(), fmt.Sprintf(upstreamStatusPrefix, status))
	at := strings.Index(text, "{")
	if at < 0 {
		return text
	}
	var parsed struct {
		Message string `json:"message"`
	}
	if json.Unmarshal([]byte(text[at:]), &parsed) == nil && parsed.Message != "" {
		return parsed.Message
	}
	if start := strings.Index(text, statusMessageKey); start >= 0 {
		if message, whole := jsonStringStart(text[start+len(statusMessageKey):]); message != "" {
			if whole {
				return message
			}
			return message + refusalShortenedMark
		}
	}
	return text
}

// jsonStringStart reads the JSON string whose text after the opening quote
// is raw, which may end before the closing quote. It returns the string, or
// as much of it as raw holds, and whether the closing quote was there.
func jsonStringStart(raw string) (string, bool) {
	end, whole := len(raw), false
	for i := 0; i < len(raw); i++ {
		if raw[i] == '"' {
			end, whole = i, true
			break
		}
		if raw[i] == '\\' {
			i++
		}
	}
	// A cut can fall inside an escape or inside a character of several
	// bytes; drop bytes from the end until what is left reads as a string.
	for dropped := 0; dropped <= maxCutEscapeBytes && end >= 0; dropped, end = dropped+1, end-1 {
		var out string
		if json.Unmarshal([]byte(`"`+raw[:end]+`"`), &out) == nil && utf8.ValidString(raw[:end]) {
			return out, whole
		}
		whole = false
	}
	return "", false
}

func (s *server) handleRepositoriesSet(w http.ResponseWriter, r *http.Request) {
	var req repositoriesSetRequest
	if !decodeRepositoriesSave(w, r, &req) {
		return
	}

	gitopsCount := 0
	categories := make(map[string]string)
	validatedRepos := make([]repositoryInfo, 0, len(req.Repositories))
	forgesNeeded := make(map[string]forgeInfo)
	// forgeOrder holds each name in the order it first went into forgesNeeded:
	// the cluster's forges first, as declared, then new ones. The first GitHub
	// forge sets the install's GitHub host, so the save must not reorder them.
	var forgeOrder []string
	needForge := func(f forgeInfo) {
		if _, seen := forgesNeeded[f.Name]; !seen {
			forgeOrder = append(forgeOrder, f.Name)
		}
		forgesNeeded[f.Name] = f
	}

	s.reposMu.RLock()
	cachedForges := make([]forgeInfo, len(s.cachedForges))
	copy(cachedForges, s.cachedForges)
	s.reposMu.RUnlock()

	for _, cf := range cachedForges {
		if cf.Name != "" {
			needForge(cf)
		}
	}

	for _, f := range req.Forges {
		f.Name = strings.TrimSpace(f.Name)
		if f.Name == "" {
			continue
		}
		if !validForgeNamePattern.MatchString(f.Name) {
			writeError(w, http.StatusBadRequest, "invalid_forge", fmt.Sprintf("Forge name %q is invalid.", f.Name))
			return
		}
		f.Provider = strings.ToLower(strings.TrimSpace(f.Provider))
		if f.Provider == "" {
			f.Provider = "github"
		}
		if !allowedForgeProviders[f.Provider] {
			writeError(w, http.StatusBadRequest, "invalid_provider", fmt.Sprintf("Provider %q is invalid; must be %s.", f.Provider, allowedForgeProvidersText))
			return
		}
		needForge(f)
	}

	usedForgeNames := make(map[string]bool)

	for i, r := range req.Repositories {
		r.Repository = strings.TrimSpace(r.Repository)
		if r.Repository == "" {
			writeError(w, http.StatusBadRequest, "invalid_repository", fmt.Sprintf("Repository entry #%d has an empty repository path.", i+1))
			return
		}
		if strings.EqualFold(r.Repository, "none") {
			writeError(w, http.StatusBadRequest, "invalid_repository", fmt.Sprintf("Repository entry #%d cannot be 'None'.", i+1))
			return
		}

		r.Role = strings.ToLower(strings.TrimSpace(r.Role))
		if r.Role == "" {
			if gitopsCount == 0 {
				r.Role = "gitops"
			} else {
				r.Role = "managed"
			}
		}
		if r.Role != "gitops" && r.Role != "managed" && r.Role != "context" && r.Role != "project" {
			writeError(w, http.StatusBadRequest, "invalid_role", fmt.Sprintf("Repository %q has invalid role %q; must be 'gitops', 'managed', 'context', or 'project'.", r.Repository, r.Role))
			return
		}
		if r.Role == "gitops" {
			gitopsCount++
			if gitopsCount > 1 {
				writeError(w, http.StatusBadRequest, "multiple_gitops_repos", "At most one repository may have role 'gitops'. Secondary repositories must be 'managed', 'context', or 'project'.")
				return
			}
		}

		r.BaseBranch = strings.TrimSpace(r.BaseBranch)
		if err := validateBaseBranch(r.BaseBranch); err != nil {
			writeError(w, http.StatusBadRequest, "invalid_base_branch", fmt.Sprintf("Repository %q has invalid base branch: %v", r.Repository, err))
			return
		}
		if (r.Role == "context" || r.Role == "project") && r.BaseBranch != "" {
			writeError(w, http.StatusBadRequest, "invalid_base_branch", fmt.Sprintf("Repository %q has role '%s'; %s repositories cannot set a baseBranch.", r.Repository, r.Role, r.Role))
			return
		}

		r.Provider = strings.ToLower(strings.TrimSpace(r.Provider))
		if r.Provider == "" {
			r.Provider = "github"
		}
		if !allowedForgeProviders[r.Provider] {
			writeError(w, http.StatusBadRequest, "invalid_provider", fmt.Sprintf("Repository %q has invalid provider %q; must be %s.", r.Repository, r.Provider, allowedForgeProvidersText))
			return
		}
		r.Forge = strings.TrimSpace(r.Forge)
		if r.Forge == "" || r.Forge == r.Provider {
			if _, literalExists := forgesNeeded[r.Provider]; !literalExists {
				for _, cf := range cachedForges {
					if strings.EqualFold(cf.Provider, r.Provider) && cf.Name != "" {
						r.Forge = cf.Name
						break
					}
				}
			}
		}
		if r.Forge == "" {
			r.Forge = r.Provider
		}
		if !validForgeNamePattern.MatchString(r.Forge) {
			writeError(w, http.StatusBadRequest, "invalid_forge", fmt.Sprintf("Repository %q has invalid forge name %q.", r.Repository, r.Forge))
			return
		}

		if existingForge, exists := forgesNeeded[r.Forge]; exists {
			if r.Host == "" {
				r.Host = existingForge.Host
			}
		} else {
			needForge(forgeInfo{
				Name:     r.Forge,
				Provider: r.Provider,
			})
		}
		usedForgeNames[r.Forge] = true

		r.Category = strings.ToLower(strings.TrimSpace(r.Category))
		if r.Category == "" {
			r.Category = inferCategory(r.Repository, r.Role)
		}
		categories[r.Repository] = r.Category

		if r.URL == "" {
			r.URL = repositoryURL(r)
		}

		validatedRepos = append(validatedRepos, r)
	}

	forgesList := make([]forgeInfo, 0, len(forgesNeeded))
	for _, f := range req.Forges {
		fName := strings.TrimSpace(f.Name)
		if fName != "" {
			usedForgeNames[fName] = true
		}
	}
	for _, name := range forgeOrder {
		if usedForgeNames[name] {
			forgesList = append(forgesList, forgesNeeded[name])
		}
	}
	if len(forgesList) == 0 {
		forgesList = append(forgesList, forgeInfo{Name: "github", Provider: "github"})
	}

	topology := deriveTopology(validatedRepos, req.Topology)

	ctx, cancel := context.WithTimeout(r.Context(), repositoriesTimeout)
	defer cancel()

	saved, err := s.saveRepositoriesToCluster(ctx, topology, validatedRepos, forgesList, categories)
	if err != nil {
		log.Printf(logPrefix+"could not patch PlatformAgent repositories: %v", err)
		writeSaveError(w, err, "Failed to update PlatformAgent in cluster: %v")
		return
	}

	writeJSON(w, http.StatusOK, savedRepositoriesResponse(topology, validatedRepos, saved))
}

// savedRepositoriesResponse is the answer to a save that went through: the
// whole list as saved.
func savedRepositoriesResponse(topology string, repos []repositoryInfo, forges []forgeInfo) repositoriesResponse {
	return repositoriesResponse{
		Topology:        topology,
		Repositories:    repos,
		Forges:          forges,
		HelmValuesYAML:  generateHelmValuesYAML(forges, repos),
		Total:           len(repos),
		MaxRepositories: maxRepositoriesCount,
	}
}

// saveRepositoriesToCluster patches the PlatformAgent and returns the forges
// in the order it wrote them, which is the cluster's.
func (s *server) saveRepositoriesToCluster(ctx context.Context, topology string, validatedRepos []repositoryInfo, forgesList []forgeInfo, categories map[string]string) ([]forgeInfo, error) {
	if s.kube != nil {
		path := fmt.Sprintf(platformAgentsAPIPath, s.cfg.PodNamespace, s.cfg.PlatformAgentName)
		existingForges := map[string]map[string]any{}
		var clusterForgeOrder []string
		existingRepos := map[string]map[string]any{}
		hasGitHubAlias := false
		var rawCR map[string]any
		if err := s.kube.get(ctx, path, &rawCR); err != nil {
			return nil, fmt.Errorf("read PlatformAgent before patch: %w", err)
		}
		if spec, ok := rawCR["spec"].(map[string]any); ok {
			if integ, ok := spec["integration"].(map[string]any); ok {
				if gVal, exists := integ["github"]; exists && gVal != nil {
					hasGitHubAlias = true
				}
				if rawForges, ok := integ["forges"].([]any); ok {
					for _, item := range rawForges {
						if fm, ok := item.(map[string]any); ok {
							if name, _ := fm["name"].(string); name != "" {
								existingForges[name] = fm
								clusterForgeOrder = append(clusterForgeOrder, name)
							}
						}
					}
				}
				if rawRepos, ok := integ["repositories"].([]any); ok {
					for _, item := range rawRepos {
						if rm, ok := item.(map[string]any); ok {
							fName, _ := rm["forge"].(string)
							if fName == "" {
								fName = "github"
							}
							rName, _ := rm["repository"].(string)
							if rName != "" {
								existingRepos[strings.ToLower(fName+":"+rName)] = rm
							}
						}
					}
				}
			}
		}

		// The forges the cluster declares keep its order, as read just now, and
		// new ones follow in the order given: the first GitHub forge sets the
		// install's GitHub host, and the console's cache can be older.
		pending := make(map[string]forgeInfo, len(forgesList))
		for _, f := range forgesList {
			pending[f.Name] = f
		}
		ordered := make([]forgeInfo, 0, len(forgesList))
		for _, name := range clusterForgeOrder {
			if f, ok := pending[name]; ok {
				ordered = append(ordered, f)
				delete(pending, name)
			}
		}
		for _, f := range forgesList {
			if _, ok := pending[f.Name]; ok {
				ordered = append(ordered, f)
			}
		}
		forgesList = ordered

		mergedForges := make([]map[string]any, 0, len(forgesList))
		for _, f := range forgesList {
			fm := map[string]any{}
			if prev, ok := existingForges[f.Name]; ok {
				for k, v := range prev {
					fm[k] = v
				}
			}
			fm["name"] = f.Name
			// A forge cached from the cluster with no provider has none to
			// write; the CRD refuses "", and an absent provider reads as github.
			if f.Provider != "" {
				fm["provider"] = f.Provider
			}
			if f.Host != "" {
				fm["host"] = f.Host
			}
			if f.Namespace != "" {
				fm["namespace"] = f.Namespace
			}
			mergedForges = append(mergedForges, fm)
		}

		mergedRepos := make([]map[string]any, 0, len(validatedRepos))
		for _, vr := range validatedRepos {
			rm := map[string]any{}
			key := strings.ToLower(vr.Forge + ":" + vr.Repository)
			if prev, ok := existingRepos[key]; ok {
				for k, v := range prev {
					rm[k] = v
				}
			}
			rm["forge"] = vr.Forge
			rm["repository"] = vr.Repository
			rm["role"] = vr.Role
			if vr.BaseBranch != "" {
				rm["baseBranch"] = vr.BaseBranch
			} else {
				delete(rm, "baseBranch")
			}
			mergedRepos = append(mergedRepos, rm)
		}

		// Only a category the name does not already give is written. A
		// reader infers the rest, and the annotation stays well under the
		// 256 KiB all of an object's annotations may take together.
		chosen := make(map[string]string)
		for _, vr := range validatedRepos {
			if cat := categories[vr.Repository]; cat != "" && cat != inferCategory(vr.Repository, vr.Role) {
				chosen[vr.Repository] = cat
			}
		}
		metadataJSON, _ := json.Marshal(repoMetadataPayload{Categories: chosen})

		integrationPatch := map[string]any{
			"forges":       mergedForges,
			"repositories": mergedRepos,
		}
		if hasGitHubAlias {
			integrationPatch["github"] = nil
		}

		patch := map[string]any{
			"metadata": map[string]any{
				"annotations": map[string]string{
					repoTopologyAnnotation: topology,
					repoMetadataAnnotation: string(metadataJSON),
				},
			},
			"spec": map[string]any{
				"integration": integrationPatch,
			},
		}

		if status, err := s.kube.doJSON(ctx, http.MethodPatch, path, patch, nil); err != nil {
			if refusalStatuses[status] {
				return nil, &clusterRefusalError{status: status, message: refusalMessage(status, err)}
			}
			return nil, err
		}
	}

	s.reposMu.Lock()
	s.cachedRepos = validatedRepos
	s.cachedTopology = topology
	s.cachedForges = forgesList
	s.reposCachedAt = time.Now()
	s.cachedNotice, s.cachedUnread = "", false
	s.reposMu.Unlock()
	return forgesList, nil
}

type repoConnectRequest struct {
	Repository string `json:"repository"`
	Role       string `json:"role,omitempty"`
	Category   string `json:"category,omitempty"`
	BaseBranch string `json:"base_branch,omitempty"`
	Provider   string `json:"provider,omitempty"`
	Forge      string `json:"forge,omitempty"`
}

func (s *server) handleRepositoriesConnect(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBodyBytes)
	var req repoConnectRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_json", "Request body is not valid JSON.")
		return
	}

	repoName := strings.TrimSpace(req.Repository)
	if repoName == "" || strings.EqualFold(repoName, "none") {
		writeError(w, http.StatusBadRequest, "invalid_repository", "Repository name cannot be empty or 'None'.")
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), repositoriesTimeout)
	defer cancel()

	existing, ok := s.repositoriesToChange(ctx)
	if !ok {
		writeError(w, http.StatusServiceUnavailable, errCodeListUnread, listUnreadDetail)
		return
	}
	existingList := make([]repositoryInfo, len(existing))
	copy(existingList, existing)

	role := strings.ToLower(strings.TrimSpace(req.Role))
	if role == "" {
		hasGitops := false
		for _, er := range existingList {
			if er.Role == "gitops" {
				hasGitops = true
				break
			}
		}
		if !hasGitops {
			role = "gitops"
		} else {
			role = "managed"
		}
	}
	if role != "gitops" && role != "managed" && role != "context" && role != "project" {
		writeError(w, http.StatusBadRequest, "invalid_role", "Role must be 'gitops', 'managed', 'context', or 'project'.")
		return
	}

	baseBranch := strings.TrimSpace(req.BaseBranch)
	if (role == "context" || role == "project") && baseBranch != "" {
		writeError(w, http.StatusBadRequest, "invalid_base_branch", fmt.Sprintf("Repository %q has role '%s'; %s repositories cannot set a baseBranch.", repoName, role, role))
		return
	}
	if err := validateBaseBranch(baseBranch); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_base_branch", fmt.Sprintf("Invalid base branch: %v", err))
		return
	}

	s.reposMu.RLock()
	forges := make([]forgeInfo, len(s.cachedForges))
	copy(forges, s.cachedForges)
	s.reposMu.RUnlock()

	provider := strings.ToLower(strings.TrimSpace(req.Provider))
	forge := strings.TrimSpace(req.Forge)
	if provider == "" && forge == "" {
		if len(forges) > 0 && forges[0].Name != "" {
			forge = forges[0].Name
			provider = strings.ToLower(strings.TrimSpace(forges[0].Provider))
		} else if len(existingList) > 0 && existingList[0].Forge != "" {
			forge = existingList[0].Forge
			provider = strings.ToLower(strings.TrimSpace(existingList[0].Provider))
		}
	}
	// A declared forge decides its own provider (an empty one reads as
	// github); the request's provider only matters for a forge not declared.
	if forge != "" {
		for _, f := range forges {
			if f.Name == forge {
				provider = strings.ToLower(strings.TrimSpace(f.Provider))
				if provider == "" {
					provider = "github"
				}
				break
			}
		}
	}
	if provider == "" {
		provider = "github"
	}
	if !allowedForgeProviders[provider] {
		writeError(w, http.StatusBadRequest, "invalid_provider", fmt.Sprintf("Provider %q is invalid; must be %s.", provider, allowedForgeProvidersText))
		return
	}
	if forge == "" || forge == provider {
		hasLiteral := false
		for _, f := range forges {
			if f.Name == provider {
				hasLiteral = true
				break
			}
		}
		if !hasLiteral {
			for _, f := range forges {
				if strings.EqualFold(f.Provider, provider) && f.Name != "" {
					forge = f.Name
					break
				}
			}
		}
	}
	if forge == "" {
		forge = provider
	}
	if !validForgeNamePattern.MatchString(forge) {
		writeError(w, http.StatusBadRequest, "invalid_forge", fmt.Sprintf("Forge name %q is invalid.", forge))
		return
	}

	category := strings.ToLower(strings.TrimSpace(req.Category))
	if category == "" {
		category = inferCategory(repoName, role)
	}

	// The browse link is built on the declared forge's host, as a refresh
	// builds it: Gitea and Bitbucket Data Center have no default host.
	forgeHost := ""
	for _, f := range forges {
		if f.Name == forge {
			forgeHost = f.Host
			break
		}
	}

	// If making this repo 'gitops', demote any previous gitops repo to 'managed'
	if role == "gitops" {
		for i := range existingList {
			if strings.EqualFold(existingList[i].Repository, repoName) {
				continue
			}
			if existingList[i].Role == "gitops" {
				existingList[i].Role = "managed"
			}
		}
	}

	found := false
	for i := range existingList {
		if strings.EqualFold(existingList[i].Repository, repoName) {
			existingList[i].Role = role
			existingList[i].Category = category
			existingList[i].BaseBranch = baseBranch
			existingList[i].Provider = provider
			existingList[i].Forge = forge
			existingList[i].Host = forgeHost
			existingList[i].URL = repositoryURL(existingList[i])
			found = true
			break
		}
	}
	if !found {
		newInfo := repositoryInfo{
			Forge:      forge,
			Provider:   provider,
			Host:       forgeHost,
			Repository: repoName,
			Role:       role,
			BaseBranch: baseBranch,
			Category:   category,
		}
		newInfo.URL = repositoryURL(newInfo)
		existingList = append(existingList, newInfo)
	}
	if len(existingList) > maxRepositoriesCount {
		writeError(w, http.StatusBadRequest, errCodeTooManyRepositories, fmt.Sprintf(tooManyRepositoriesDetail, len(existingList), maxRepositoriesCount))
		return
	}

	hasForge := false
	for _, f := range forges {
		if f.Name == forge {
			hasForge = true
			break
		}
	}
	if !hasForge {
		forges = append(forges, forgeInfo{Name: forge, Provider: provider})
	}

	topology := deriveTopology(existingList, "")

	categories := make(map[string]string)
	for _, r := range existingList {
		categories[r.Repository] = r.Category
	}

	saved, err := s.saveRepositoriesToCluster(ctx, topology, existingList, forges, categories)
	if err != nil {
		log.Printf(logPrefix+"could not connect repository: %v", err)
		writeSaveError(w, err, "Failed to update repositories: %v")
		return
	}

	writeJSON(w, http.StatusOK, savedRepositoriesResponse(topology, existingList, saved))
}

type repoDisconnectRequest struct {
	Repository string `json:"repository"`
}

func (s *server) handleRepositoriesDisconnect(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBodyBytes)
	var req repoDisconnectRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_json", "Request body is not valid JSON.")
		return
	}

	repoName := strings.TrimSpace(req.Repository)
	if repoName == "" {
		writeError(w, http.StatusBadRequest, "invalid_repository", "Repository name is required.")
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), repositoriesTimeout)
	defer cancel()

	existing, ok := s.repositoriesToChange(ctx)
	if !ok {
		writeError(w, http.StatusServiceUnavailable, errCodeListUnread, listUnreadDetail)
		return
	}
	newList := make([]repositoryInfo, 0, len(existing))
	for _, er := range existing {
		if !strings.EqualFold(er.Repository, repoName) {
			newList = append(newList, er)
		}
	}

	s.reposMu.RLock()
	forges := s.cachedForges
	s.reposMu.RUnlock()

	topology := deriveTopology(newList, "")

	categories := make(map[string]string)
	for _, r := range newList {
		categories[r.Repository] = r.Category
	}

	saved, err := s.saveRepositoriesToCluster(ctx, topology, newList, forges, categories)
	if err != nil {
		log.Printf(logPrefix+"could not disconnect repository: %v", err)
		writeSaveError(w, err, "Failed to update repositories: %v")
		return
	}

	writeJSON(w, http.StatusOK, savedRepositoriesResponse(topology, newList, saved))
}

type repoProposePRRequest struct {
	Repository  string `json:"repository"`
	BaseBranch  string `json:"base_branch,omitempty"`
	Title       string `json:"title"`
	Description string `json:"description,omitempty"`
	Changes     string `json:"changes,omitempty"`
}

type repoProposePRResponse struct {
	Repository string `json:"repository"`
	BaseBranch string `json:"base_branch"`
	Title      string `json:"title"`
	Prompt     string `json:"prompt"`
}

func (s *server) handleRepositoriesProposePR(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBodyBytes)
	var req repoProposePRRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_json", "Request body is not valid JSON.")
		return
	}

	repoName := strings.TrimSpace(req.Repository)
	if repoName == "" {
		writeError(w, http.StatusBadRequest, "invalid_repository", "Target repository is required.")
		return
	}

	title := strings.TrimSpace(req.Title)
	if title == "" {
		writeError(w, http.StatusBadRequest, "invalid_title", "PR title/intent is required.")
		return
	}

	baseBranch := strings.TrimSpace(req.BaseBranch)
	if baseBranch == "" {
		baseBranch = "main"
	}

	var promptBuilder strings.Builder
	promptBuilder.WriteString(fmt.Sprintf("Open a pull request on repository %q (base branch %q) with title %q.\n\nUse the submit-suggestion skill to branch, modify the manifests, commit, and submit the PR through the credential proxy.\n", repoName, baseBranch, title))

	if desc := strings.TrimSpace(req.Description); desc != "" {
		promptBuilder.WriteString(fmt.Sprintf("\nDescription:\n%s\n", desc))
	}
	if changes := strings.TrimSpace(req.Changes); changes != "" {
		promptBuilder.WriteString(fmt.Sprintf("\nDesired Manifest Changes:\n%s\n", changes))
	}

	writeJSON(w, http.StatusOK, repoProposePRResponse{
		Repository: repoName,
		BaseBranch: baseBranch,
		Title:      title,
		Prompt:     promptBuilder.String(),
	})
}
