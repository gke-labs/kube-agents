package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/signal"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"testing"
	"unsafe"

	"sigs.k8s.io/yaml"
)

// The console at the PlatformAgent CRD's repository limit: the list comes
// from the PlatformAgent, a save takes the whole list or says why not, and
// no answer the page polls grows with the list.

const (
	// scaleLimit is the limit the tests expect of the console.
	scaleLimit = 2000
	// envListVariable is GITOPS_REPOS, spelled out so this file reads the
	// same against a console that renames its constant.
	envListVariable = "GITOPS_REPOS"
	// platformAgentCRDPath is the chart's copy of the CRD, from this package.
	platformAgentCRDPath = "../../../charts/kube-agents/crds/kubeagents.x-k8s.io_platformagents.yaml"

	// demoRepositoriesEnv, set to a count, makes TestServeADemoConsole
	// serve the console on demoListenEnv (default demoListenDefault) over a
	// fake cluster holding that many repositories, until interrupted.
	// demoClusterLimitEnv is the limit that fake cluster's API enforces.
	demoRepositoriesEnv = "WEB_CONSOLE_DEMO_REPOSITORIES"
	demoClusterLimitEnv = "WEB_CONSOLE_DEMO_CLUSTER_LIMIT"
	demoListenEnv       = "WEB_CONSOLE_DEMO_LISTEN"
	demoListenDefault   = "127.0.0.1:8080"
)

// repoCluster is a fake Kubernetes API serving one PlatformAgent.
type repoCluster struct {
	mu sync.Mutex
	// repos is spec.integration.repositories as a GET answers it.
	repos []map[string]any
	// annotations are the PlatformAgent's, as the last PATCH left them.
	annotations map[string]any
	// getStatus and getBody, when set, replace a GET's answer.
	getStatus int
	getBody   string
	// failGets is how many of the next GETs answer 503 before GETs work
	// again, and patchStatus, when set, is what every PATCH answers.
	failGets    int
	patchStatus int
	// patchMessage, when set, is the message of that answer.
	patchMessage string
	// limit is the most repositories a PATCH may carry; over it the API
	// answers as the API server does for a list past the CRD's maxItems.
	limit int
	// patches counts the PATCH requests received, refused ones included.
	patches int
	server  *httptest.Server
}

func scaleRepos(n int) []map[string]any {
	repos := make([]map[string]any, n)
	for i := range repos {
		role := "managed"
		if i == 0 {
			role = "gitops"
		}
		repos[i] = map[string]any{"forge": "github", "repository": fmt.Sprintf("acme/service-%04d", i), "role": role}
	}
	return repos
}

func newRepoCluster(repos []map[string]any, limit int) *repoCluster {
	c := &repoCluster{repos: repos, limit: limit, annotations: map[string]any{}}
	c.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c.mu.Lock()
		defer c.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodGet:
			if c.failGets > 0 {
				c.failGets--
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
			if c.getStatus != 0 {
				w.WriteHeader(c.getStatus)
				_, _ = io.WriteString(w, c.getBody)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"metadata": map[string]any{"annotations": c.annotations},
				"spec": map[string]any{"integration": map[string]any{
					"forges":       []map[string]any{{"name": "github", "provider": "github"}},
					"repositories": c.repos,
				}},
			})
		case http.MethodPatch:
			c.patches++
			if c.patchStatus != 0 {
				w.WriteHeader(c.patchStatus)
				message := "Too many requests, please try again later."
				if c.patchMessage != "" {
					message = c.patchMessage
				}
				_ = json.NewEncoder(w).Encode(map[string]any{"kind": "Status", "status": "Failure", "code": c.patchStatus, "message": message})
				return
			}
			var body struct {
				Metadata struct {
					Annotations map[string]any `json:"annotations"`
				} `json:"metadata"`
				Spec struct {
					Integration struct {
						Repositories []map[string]any `json:"repositories"`
					} `json:"integration"`
				} `json:"spec"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			if n := len(body.Spec.Integration.Repositories); n > c.limit {
				w.WriteHeader(http.StatusUnprocessableEntity)
				_ = json.NewEncoder(w).Encode(map[string]any{
					"kind": "Status", "status": "Failure", "reason": "Invalid", "code": http.StatusUnprocessableEntity,
					"message": fmt.Sprintf("PlatformAgent.kubeagents.x-k8s.io \"platform-agent\" is invalid: spec.integration.repositories: Too many: %d: must have at most %d items", n, c.limit),
				})
				return
			}
			c.repos = body.Spec.Integration.Repositories
			for k, v := range body.Metadata.Annotations {
				c.annotations[k] = v
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "ok"})
		default:
			http.NotFound(w, r)
		}
	}))
	return c
}

func (c *repoCluster) patchCount() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.patches
}

func (c *repoCluster) stored() []map[string]any {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.repos
}

// scaleConsole is a console with a Kubernetes client on cluster, started as
// main starts it: from the environment, which here holds no list.
func scaleConsole(t *testing.T, cluster *repoCluster) *server {
	t.Helper()
	t.Cleanup(cluster.server.Close)
	cfg := loadConfig()
	cfg.PodNamespace, cfg.PlatformAgentName = "kubeagents-system", "platform-agent"
	s := newServer(cfg)
	s.kube = &kubeClient{base: cluster.server.URL, token: "sa-token", client: cluster.server.Client()}
	return s
}

func getJSON(t *testing.T, handler http.HandlerFunc, path string) (int, map[string]any) {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, path, nil)
	req.Host = "localhost"
	rec := httptest.NewRecorder()
	handler(rec, req)
	return rec.Code, decodeObject(t, rec.Body.Bytes())
}

func decodeObject(t *testing.T, raw []byte) map[string]any {
	t.Helper()
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("answer is not a JSON object: %v\n%.300s", err, raw)
	}
	return out
}

func repoNames(t *testing.T, answer map[string]any) []string {
	t.Helper()
	list, ok := answer["repositories"].([]any)
	if !ok {
		t.Fatalf("answer has no repositories list: %v", answer)
	}
	names := make([]string, len(list))
	for i, item := range list {
		names[i], _ = item.(map[string]any)["repository"].(string)
	}
	return names
}

func saveRequest(n int) map[string]any {
	repos := make([]map[string]any, n)
	for i := range repos {
		role := "managed"
		if i == 0 {
			role = "gitops"
		}
		repos[i] = map[string]any{"repository": fmt.Sprintf("acme/service-%04d", i), "role": role, "provider": "github", "forge": "github"}
	}
	return map[string]any{"topology": "custom", "repositories": repos}
}

// The console's limit is one constant. The CRD's limit is the one that
// counts, and the console must never be the lower of the two: a list the API
// server takes is a list the console reads and saves.
func TestTheConsoleLimitCoversTheCRDs(t *testing.T) {
	raw, err := os.ReadFile(platformAgentCRDPath)
	if err != nil {
		t.Fatal(err)
	}
	var crd struct {
		Spec struct {
			Versions []struct {
				Schema struct {
					OpenAPIV3Schema struct {
						Properties map[string]struct {
							Properties map[string]struct {
								Properties map[string]struct {
									MaxItems int `json:"maxItems"`
								} `json:"properties"`
							} `json:"properties"`
						} `json:"properties"`
					} `json:"openAPIV3Schema"`
				} `json:"schema"`
			} `json:"versions"`
		} `json:"spec"`
	}
	if err := yaml.Unmarshal(raw, &crd); err != nil {
		t.Fatal(err)
	}
	if len(crd.Spec.Versions) == 0 {
		t.Fatal("the CRD has no version")
	}
	crdLimit := crd.Spec.Versions[0].Schema.OpenAPIV3Schema.Properties["spec"].Properties["integration"].Properties["repositories"].MaxItems
	if crdLimit == 0 {
		t.Fatal("the CRD has no maxItems on spec.integration.repositories")
	}
	if maxRepositoriesCount < crdLimit {
		t.Errorf("the console takes %d repositories and the CRD %d: raise maxRepositoriesCount to the CRD's limit", maxRepositoriesCount, crdLimit)
	}
	if maxRepositoriesCount != scaleLimit {
		t.Errorf("maxRepositoriesCount = %d, want %d", maxRepositoriesCount, scaleLimit)
	}
	crdForges := crd.Spec.Versions[0].Schema.OpenAPIV3Schema.Properties["spec"].Properties["integration"].Properties["forges"].MaxItems
	if crdForges == 0 {
		t.Fatal("the CRD has no maxItems on spec.integration.forges")
	}
	if maxForgesCount < crdForges {
		t.Errorf("a save names %d forges and the CRD takes %d: raise maxForgesCount to the CRD's limit", maxForgesCount, crdForges)
	}
}

// 51 and 2,000 repositories save whole; 2,001 are refused before anything
// reaches the cluster, and the answer says how many and that nothing was
// saved.
func TestASaveTakesTheListUpToTheLimitAndRefusesOneMore(t *testing.T) {
	for _, n := range []int{51, scaleLimit} {
		cluster := newRepoCluster(scaleRepos(3), scaleLimit)
		s := scaleConsole(t, cluster)
		rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", saveRequest(n))
		if rec.Code != http.StatusOK {
			t.Fatalf("saving %d repositories: status %d, want 200: %.300s", n, rec.Code, rec.Body.String())
		}
		if got := len(cluster.stored()); got != n {
			t.Errorf("saving %d repositories stored %d", n, got)
		}
		answer := decodeObject(t, rec.Body.Bytes())
		if got := len(repoNames(t, answer)); got != n {
			t.Errorf("saving %d repositories answered with %d", n, got)
		}
		if answer["total"] != float64(n) || answer["max_repositories"] != float64(scaleLimit) {
			t.Errorf("saving %d repositories: total = %v, max_repositories = %v", n, answer["total"], answer["max_repositories"])
		}
	}

	cluster := newRepoCluster(scaleRepos(3), scaleLimit+1)
	s := scaleConsole(t, cluster)
	rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", saveRequest(scaleLimit+1))
	answer := decodeObject(t, rec.Body.Bytes())
	if rec.Code != http.StatusBadRequest || answer["error"] != "too_many_repositories" {
		t.Fatalf("saving %d repositories: status %d, error %v, want 400 too_many_repositories", scaleLimit+1, rec.Code, answer["error"])
	}
	detail, _ := answer["detail"].(string)
	for _, want := range []string{"2001", "2000", "Nothing was saved"} {
		if !strings.Contains(detail, want) {
			t.Errorf("the refusal %q does not say %q", detail, want)
		}
	}
	if cluster.patchCount() != 0 || len(cluster.stored()) != 3 {
		t.Errorf("a refused save reached the cluster: %d patches, %d repositories stored", cluster.patchCount(), len(cluster.stored()))
	}
}

// A list the cluster refuses is not saved in part, on the cluster or in the
// console's own copy, and the answer carries the cluster's reason.
func TestASaveTheClusterRefusesSavesNothingAndSaysWhy(t *testing.T) {
	const crdLimit = 64
	cluster := newRepoCluster(scaleRepos(60), crdLimit)
	s := scaleConsole(t, cluster)
	if _, before := getJSON(t, s.handleRepositoriesGet, "/api/repositories"); before["total"] != float64(60) {
		t.Fatalf("total before the save = %v, want 60", before["total"])
	}

	rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", saveRequest(crdLimit+1))
	answer := decodeObject(t, rec.Body.Bytes())
	if rec.Code != http.StatusUnprocessableEntity || answer["error"] != "save_refused" {
		t.Fatalf("status %d, error %v, want 422 save_refused: %v", rec.Code, answer["error"], answer["detail"])
	}
	detail, _ := answer["detail"].(string)
	for _, want := range []string{"nothing was saved", "Too many: 65: must have at most 64 items"} {
		if !strings.Contains(detail, want) {
			t.Errorf("the refusal %q does not say %q", detail, want)
		}
	}
	if strings.Contains(detail, "{") {
		t.Errorf("the refusal shows the API's raw answer: %q", detail)
	}
	if cluster.patchCount() != 1 || len(cluster.stored()) != 60 {
		t.Errorf("after a refused save: %d patches, %d repositories stored, want 1 and 60", cluster.patchCount(), len(cluster.stored()))
	}
	if _, after := getJSON(t, s.handleRepositoriesGet, "/api/repositories"); after["total"] != float64(60) {
		t.Errorf("total after the refused save = %v, want 60", after["total"])
	}

	// A patch the API server throttles or meets with a conflict is a
	// failure to try again, not a refusal of the list.
	for _, status := range []int{http.StatusTooManyRequests, http.StatusConflict, http.StatusInternalServerError} {
		throttled := newRepoCluster(scaleRepos(3), scaleLimit)
		throttled.patchStatus = status
		busy := scaleConsole(t, throttled)
		rec := postJSON(t, busy.handleRepositoriesSet, "/api/repositories", saveRequest(5))
		answer := decodeObject(t, rec.Body.Bytes())
		detail, _ := answer["detail"].(string)
		if rec.Code != http.StatusInternalServerError || answer["error"] != "patch_failed" || strings.Contains(detail, "refused") {
			t.Errorf("a patch answered %d: status %d, error %v, detail %q, want 500 patch_failed", status, rec.Code, answer["error"], detail)
		}
	}

	// Connecting one more than the cluster takes is refused the same way.
	cluster.mu.Lock()
	cluster.repos = scaleRepos(crdLimit)
	cluster.mu.Unlock()
	rec = postJSON(t, s.handleRepositoriesConnect, "/api/repositories/connect", map[string]any{"repository": "acme/one-more", "role": "managed"})
	if answer = decodeObject(t, rec.Body.Bytes()); rec.Code != http.StatusUnprocessableEntity || answer["error"] != "save_refused" {
		t.Errorf("connect past the cluster's limit: status %d, error %v, want 422 save_refused", rec.Code, answer["error"])
	}
	if len(cluster.stored()) != crdLimit {
		t.Errorf("a refused connect stored %d repositories, want %d", len(cluster.stored()), crdLimit)
	}
}

// Connecting a repository to a full list is refused before the cluster is
// asked, and a body past the size one save may carry is refused as too
// large, not as bad JSON.
func TestConnectAtTheLimitAndAnOversizedSaveAreRefused(t *testing.T) {
	cluster := newRepoCluster(scaleRepos(scaleLimit), scaleLimit+1)
	s := scaleConsole(t, cluster)
	rec := postJSON(t, s.handleRepositoriesConnect, "/api/repositories/connect", map[string]any{"repository": "acme/one-more", "role": "managed"})
	answer := decodeObject(t, rec.Body.Bytes())
	if rec.Code != http.StatusBadRequest || answer["error"] != "too_many_repositories" {
		t.Errorf("connect at the limit: status %d, error %v, want 400 too_many_repositories", rec.Code, answer["error"])
	}
	if cluster.patchCount() != 0 {
		t.Errorf("a connect past the limit sent %d patches", cluster.patchCount())
	}

	// 2,000 entries with names of 1,000 characters are under the body
	// limit. With names of 1,700 the body is past the 3 MiB the API server
	// takes as one patch, and the console refuses it itself.
	long := saveRequest(scaleLimit)
	for _, r := range long["repositories"].([]map[string]any) {
		r["repository"] = r["repository"].(string) + "/" + strings.Repeat("x", 980)
	}
	if rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", long); rec.Code != http.StatusOK {
		t.Errorf("a save of %d repositories with 1,000-character names: status %d, want 200: %.200s", scaleLimit, rec.Code, rec.Body.String())
	}
	patches := cluster.patchCount()
	for _, r := range long["repositories"].([]map[string]any) {
		r["repository"] = r["repository"].(string) + strings.Repeat("y", 700)
	}
	rec = postJSON(t, s.handleRepositoriesSet, "/api/repositories", long)
	answer = decodeObject(t, rec.Body.Bytes())
	if rec.Code != http.StatusRequestEntityTooLarge || answer["error"] != "request_too_large" {
		t.Errorf("an oversized save: status %d, error %v, want 413 request_too_large", rec.Code, answer["error"])
	}
	if detail, _ := answer["detail"].(string); !strings.Contains(detail, "Nothing was saved") {
		t.Errorf("the refusal %q does not say that nothing was saved", detail)
	}
	if cluster.patchCount() != patches {
		t.Errorf("an oversized save reached the cluster")
	}
}

// A change that starts from the current list (connect, disconnect) is not
// made from a list the console could not read: the PlatformAgent's read can
// fail and the write that follows succeed, and the write would then replace
// the list with an empty or older one, plus or minus one entry.
func TestAChangeIsNotMadeFromAListThatCouldNotBeRead(t *testing.T) {
	connect := map[string]any{"repository": "acme/one-more", "role": "managed"}
	disconnect := map[string]any{"repository": "acme/service-0007"}
	for name, readFirst := range map[string]bool{"a console that never read the list": false, "a console holding an older list": true} {
		cluster := newRepoCluster(scaleRepos(60), scaleLimit)
		s := scaleConsole(t, cluster)
		if readFirst {
			getJSON(t, s.handleRepositoriesGet, "/api/repositories")
		}
		for _, change := range []struct {
			handler http.HandlerFunc
			path    string
			body    map[string]any
		}{
			{s.handleRepositoriesDisconnect, "/api/repositories/disconnect", disconnect},
			{s.handleRepositoriesConnect, "/api/repositories/connect", connect},
		} {
			cluster.mu.Lock()
			cluster.failGets = 1
			cluster.mu.Unlock()
			rec := postJSON(t, change.handler, change.path, change.body)
			answer := decodeObject(t, rec.Body.Bytes())
			if rec.Code != http.StatusServiceUnavailable || answer["error"] != "list_unread" {
				t.Errorf("%s, %s: status %d, error %v, want 503 list_unread", name, change.path, rec.Code, answer["error"])
			}
			if cluster.patchCount() != 0 || len(cluster.stored()) != 60 {
				t.Fatalf("%s, %s: %d patches, %d repositories stored, want 0 and 60", name, change.path, cluster.patchCount(), len(cluster.stored()))
			}
			cluster.mu.Lock()
			cluster.failGets = 0
			cluster.mu.Unlock()
		}

		// The list answer says the same, so the page offers no save from it.
		cluster.mu.Lock()
		cluster.failGets = 1
		cluster.mu.Unlock()
		if _, answer := getJSON(t, s.handleRepositoriesGet, "/api/repositories"); answer["unread"] != true {
			t.Errorf("%s: the list answer of a failed read has unread = %v, want true", name, answer["unread"])
		}
		// Once the read works the same changes go through.
		if _, answer := getJSON(t, s.handleRepositoriesGet, "/api/repositories"); answer["unread"] != nil {
			t.Errorf("%s: the list answer of a good read has unread = %v", name, answer["unread"])
		}
		if rec := postJSON(t, s.handleRepositoriesDisconnect, "/api/repositories/disconnect", disconnect); rec.Code != http.StatusOK || len(cluster.stored()) != 59 {
			t.Errorf("%s: disconnect after a good read: status %d, %d stored, want 200 and 59", name, rec.Code, len(cluster.stored()))
		}
	}
}

// A list answer pairs the list with the unread mark of the same read. Two
// requests overlap while the PlatformAgent goes from unreadable to readable:
// the first reads nothing, the second reads the list. The first must not
// answer its empty list as one that was read, or the dialog would offer a
// save from it.
//
// The overlap is a matter of timing, so a round catches a handler that reads
// the two under separate holds of the lock only now and then: this test
// guards the pairing, it does not prove it. The pairing holds because
// readRepositoriesState takes both under one hold.
func TestAListAnswerPairsTheListWithItsOwnUnreadMark(t *testing.T) {
	const rounds, requests = 40, 4
	for round := 0; round < rounds; round++ {
		cluster := newRepoCluster(scaleRepos(60), scaleLimit)
		cluster.mu.Lock()
		cluster.failGets = 1
		cluster.mu.Unlock()
		s := scaleConsole(t, cluster)
		answers := make([]map[string]any, requests)
		var wg sync.WaitGroup
		for i := range answers {
			wg.Add(1)
			go func() {
				defer wg.Done()
				req := httptest.NewRequest(http.MethodGet, "/api/repositories", nil)
				req.Host = "localhost"
				rec := httptest.NewRecorder()
				s.handleRepositoriesGet(rec, req)
				_ = json.Unmarshal(rec.Body.Bytes(), &answers[i])
			}()
		}
		wg.Wait()
		for _, answer := range answers {
			if answer["total"] == float64(0) && answer["unread"] != true {
				t.Fatalf("round %d: an answer with no repositories has unread = %v, while the cluster holds 60: the list of a failed read was paired with a later read's mark", round, answer["unread"])
			}
		}
	}
}

// A body within the size limit can spell a million empty entries. They are
// counted and refused without being built in memory, which the container's
// limit would not hold.
//
// The measure is what the handler allocates in all, and the bound is what
// the entries alone would occupy if they were kept, as one slice of exactly
// their number. A handler that builds them allocates several times that
// (about 900 MB here: the slice grows as it is appended to). One that counts
// them allocates about 9 MB, and about 97 MB under the race detector, where
// sync.Pool drops objects on purpose and the JSON decoder's pooled state is
// allocated again for most entries; that is short-lived, not kept.
func TestASaveOfAMillionEmptyEntriesIsCountedNotBuilt(t *testing.T) {
	const entries = 1_000_000
	maxAllocated := uint64(entries) * uint64(unsafe.Sizeof(repositoryInfo{}))
	cluster := newRepoCluster(scaleRepos(3), scaleLimit)
	s := scaleConsole(t, cluster)
	body := `{"repositories":[` + strings.Repeat("{},", entries-1) + `{}]}`
	req := httptest.NewRequest(http.MethodPost, "/api/repositories", strings.NewReader(body))
	req.Host = "localhost"
	rec := httptest.NewRecorder()
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	s.handleRepositoriesSet(rec, req)
	runtime.ReadMemStats(&after)
	answer := decodeObject(t, rec.Body.Bytes())
	detail, _ := answer["detail"].(string)
	if rec.Code != http.StatusBadRequest || answer["error"] != "too_many_repositories" || !strings.Contains(detail, "1000000") {
		t.Errorf("status %d, error %v, detail %q, want 400 too_many_repositories naming 1000000", rec.Code, answer["error"], detail)
	}
	if allocated := after.TotalAlloc - before.TotalAlloc; allocated > maxAllocated {
		t.Errorf("refusing %d empty entries allocated %d bytes, want under the %d the entries would occupy if kept", entries, allocated, maxAllocated)
	}
	if cluster.patchCount() != 0 {
		t.Errorf("a refused save reached the cluster")
	}
}

// The forges of a save are counted the same way: a body of one repository
// and a million empty forges is refused without the forges being built. The bound is the one the repositories' test
// uses, so it clears what counting allocates under the race detector (about
// 97 MB, the JSON decoder's state again); a handler that builds the forges
// allocates about 340 MB, answers 200 and sends a patch.
func TestASaveOfAMillionEmptyForgesIsCountedNotBuilt(t *testing.T) {
	const entries = 1_000_000
	maxAllocated := uint64(entries) * uint64(unsafe.Sizeof(repositoryInfo{}))
	cluster := newRepoCluster(scaleRepos(3), scaleLimit)
	s := scaleConsole(t, cluster)
	body := `{"topology":"custom","repositories":[{"repository":"acme/gitops","role":"gitops","provider":"github","forge":"github"}],"forges":[` + strings.Repeat("{},", entries-1) + `{}]}`
	req := httptest.NewRequest(http.MethodPost, "/api/repositories", strings.NewReader(body))
	req.Host = "localhost"
	rec := httptest.NewRecorder()
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	s.handleRepositoriesSet(rec, req)
	runtime.ReadMemStats(&after)
	answer := decodeObject(t, rec.Body.Bytes())
	detail, _ := answer["detail"].(string)
	if rec.Code != http.StatusBadRequest || answer["error"] != "too_many_forges" || !strings.Contains(detail, "1000000") {
		t.Errorf("status %d, error %v, detail %q, want 400 too_many_forges naming 1000000", rec.Code, answer["error"], detail)
	}
	if allocated := after.TotalAlloc - before.TotalAlloc; allocated > maxAllocated {
		t.Errorf("refusing %d empty forges allocated %d bytes, want under %d", entries, allocated, maxAllocated)
	}
	if cluster.patchCount() != 0 {
		t.Errorf("a refused save reached the cluster")
	}
}

// A save names up to 16 forges, the CRD's limit; 17 are refused before
// anything reaches the cluster.
func TestASaveTakesForgesUpToTheLimitAndRefusesOneMore(t *testing.T) {
	save := func(forges int) map[string]any {
		body := saveRequest(3)
		list := make([]map[string]any, 0, forges)
		for i := range forges {
			list = append(list, map[string]any{"name": fmt.Sprintf("forge-%d", i), "provider": "github"})
		}
		body["forges"] = list
		return body
	}
	cluster := newRepoCluster(scaleRepos(3), scaleLimit)
	s := scaleConsole(t, cluster)
	rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", save(maxForgesCount))
	if rec.Code != http.StatusOK {
		t.Fatalf("saving with %d forges: status %d, want 200: %.300s", maxForgesCount, rec.Code, rec.Body.String())
	}
	patches := cluster.patchCount()

	rec = postJSON(t, s.handleRepositoriesSet, "/api/repositories", save(maxForgesCount+1))
	answer := decodeObject(t, rec.Body.Bytes())
	if rec.Code != http.StatusBadRequest || answer["error"] != "too_many_forges" {
		t.Fatalf("saving with %d forges: status %d, error %v, want 400 too_many_forges", maxForgesCount+1, rec.Code, answer["error"])
	}
	detail, _ := answer["detail"].(string)
	for _, want := range []string{"17", "16", "Nothing was saved"} {
		if !strings.Contains(detail, want) {
			t.Errorf("the refusal %q does not say %q", detail, want)
		}
	}
	if cluster.patchCount() != patches {
		t.Errorf("a refused save reached the cluster")
	}
}

// The console keeps the first 4 KiB of a failed call's answer, so a refusal
// with a longer message arrives as a Status object cut short. The user reads
// the start of the message as text, marked as shortened, not the cut JSON,
// and the log line names the status once.
func TestALongRefusalIsShownAsTextAndMarkedShortened(t *testing.T) {
	const cause = `spec.integration.repositories[7].repository: Invalid value: "acme/bad name": must match the pattern;`
	message := strings.Repeat(cause, 72)
	if len(message) != 7200 {
		t.Fatalf("the message has %d characters, want 7200", len(message))
	}
	cluster := newRepoCluster(scaleRepos(3), scaleLimit)
	cluster.patchStatus, cluster.patchMessage = http.StatusUnprocessableEntity, message
	s := scaleConsole(t, cluster)
	logged := captureLog(t)
	rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", saveRequest(3))
	answer := decodeObject(t, rec.Body.Bytes())
	if rec.Code != http.StatusUnprocessableEntity || answer["error"] != "save_refused" {
		t.Fatalf("status %d, error %v, want 422 save_refused", rec.Code, answer["error"])
	}
	detail, _ := answer["detail"].(string)
	const lead = "The cluster refused the repository list, so nothing was saved: "
	reason, found := strings.CutPrefix(detail, lead)
	if !found {
		t.Fatalf("the detail %.200q does not start with %q", detail, lead)
	}
	shown, marked := strings.CutSuffix(reason, refusalShortenedMark)
	if !marked {
		t.Errorf("the reason does not end with the shortened mark: %.80q", reason[max(0, len(reason)-80):])
	}
	if len(shown) < 3000 || !strings.HasPrefix(message, shown) {
		t.Errorf("the reason shows %d characters that are not the start of the cluster's message: %.200q", len(shown), shown)
	}
	for _, raw := range []string{`{"code"`, `"kind"`, `\"`, "HTTP 422"} {
		if strings.Contains(reason, raw) {
			t.Errorf("the reason holds %q, a piece of the raw answer: %.200q", raw, reason)
		}
	}
	if got := strings.Count(logged.String(), "HTTP 422:"); got != 1 {
		t.Errorf("the log names the status %d times, want once: %.300s", got, logged.String())
	}
}

// The start of a JSON string is read up to where it was cut: inside an
// escape, inside a character of several bytes, or nowhere.
func TestJSONStringStartReadsUpToTheCut(t *testing.T) {
	for _, c := range []struct {
		raw, want string
		whole     bool
	}{
		{`all of it","reason":"Invalid"`, "all of it", true},
		{`cut in plain te`, "cut in plain te", false},
		{`a \"quoted\" word and a cut \`, `a "quoted" word and a cut `, false},
		{`cut in \u00`, "cut in ", false},
		{"cut in caf\xc3", "cut in caf", false},
		{`line\nbreak`, "line\nbreak", false},
		{``, "", false},
	} {
		got, whole := jsonStringStart(c.raw)
		if got != c.want || whole != c.whole {
			t.Errorf("jsonStringStart(%q) = %q, %v, want %q, %v", c.raw, got, whole, c.want, c.whole)
		}
	}
}

// A save writes a category only where the user's choice differs from what
// the name gives, so the annotation does not grow with the list.
func TestASaveWritesOnlyTheCategoriesTheNameDoesNotGive(t *testing.T) {
	cluster := newRepoCluster(scaleRepos(3), scaleLimit)
	s := scaleConsole(t, cluster)
	req := saveRequest(scaleLimit)
	req["repositories"].([]map[string]any)[7]["category"] = "iam"
	if rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", req); rec.Code != http.StatusOK {
		t.Fatalf("status %d: %.300s", rec.Code, rec.Body.String())
	}
	cluster.mu.Lock()
	raw, _ := cluster.annotations[repoMetadataAnnotation].(string)
	cluster.mu.Unlock()
	var meta struct {
		Categories map[string]string `json:"categories"`
	}
	if err := json.Unmarshal([]byte(raw), &meta); err != nil {
		t.Fatalf("the metadata annotation is not JSON: %v: %q", err, raw)
	}
	if len(meta.Categories) != 1 || meta.Categories["acme/service-0007"] != "iam" {
		t.Errorf("the annotation holds %d categories, want the one chosen: %.200s", len(meta.Categories), raw)
	}
	// A reader gets the chosen category back, and infers the others.
	_, answer := getJSON(t, s.handleRepositoriesGet, "/api/repositories?page=1&page_size=25")
	list := answer["repositories"].([]any)
	if got := list[7].(map[string]any)["category"]; got != "iam" {
		t.Errorf("the chosen category reads back as %v, want iam", got)
	}
	if got := list[8].(map[string]any)["category"]; got != "workloads" {
		t.Errorf("an inferred category reads back as %v, want workloads", got)
	}
}

// The list comes from the PlatformAgent. With no list in the environment
// (the chart renders none for a console with a client) the console starts
// and serves all 2,000; and when the PlatformAgent cannot be read, missing
// or malformed, the answer says so and does not pass an empty or older list
// off as the current one.
func TestTheListIsReadFromThePlatformAgent(t *testing.T) {
	t.Setenv(envListVariable, "")
	cluster := newRepoCluster(scaleRepos(scaleLimit), scaleLimit)
	s := scaleConsole(t, cluster)
	console := httptest.NewServer(s.routes())
	t.Cleanup(console.Close)

	get := func(path string) (int, map[string]any) {
		req, _ := http.NewRequest(http.MethodGet, console.URL+path, nil)
		req.Host = "localhost"
		resp, err := console.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		raw, _ := io.ReadAll(resp.Body)
		return resp.StatusCode, decodeObject(t, raw)
	}
	if code, _ := get("/healthz"); code != http.StatusOK {
		t.Fatalf("/healthz = %d, want 200", code)
	}
	code, answer := get("/api/repositories")
	if code != http.StatusOK || answer["total"] != float64(scaleLimit) || len(repoNames(t, answer)) != scaleLimit {
		t.Fatalf("status %d, total %v, %d repositories, want 200 and %d", code, answer["total"], len(repoNames(t, answer)), scaleLimit)
	}
	if notice, has := answer["notice"]; has {
		t.Errorf("a list read from the PlatformAgent carries a notice: %v", notice)
	}

	for name, broken := range map[string]struct {
		status int
		body   string
	}{
		"missing":   {http.StatusNotFound, `{"kind":"Status","code":404}`},
		"malformed": {http.StatusOK, `{"spec": {"integration": {"repositories": [`},
	} {
		// A console that has read the list keeps it, and says it is old.
		cluster.mu.Lock()
		cluster.getStatus, cluster.getBody = broken.status, broken.body
		cluster.mu.Unlock()
		_, answer := get("/api/repositories?page=1")
		notice, _ := answer["notice"].(string)
		if answer["total"] != float64(scaleLimit) || !strings.Contains(notice, "could not be read from the PlatformAgent") {
			t.Errorf("%s PlatformAgent after a good read: total %v, notice %q", name, answer["total"], notice)
		}

		// A console that never read it shows an empty list, and says why.
		fresh := newServer(config{PodNamespace: "kubeagents-system", PlatformAgentName: "platform-agent"})
		fresh.kube = s.kube
		_, answer = getJSON(t, fresh.handleRepositoriesGet, "/api/repositories")
		notice, _ = answer["notice"].(string)
		// The notice does not carry the failed read's error, which names
		// the API server's address.
		if strings.Contains(notice, "127.0.0.1") || strings.Contains(notice, "HTTP ") {
			t.Errorf("%s PlatformAgent: the notice %q carries the read's error", name, notice)
		}
		if answer["total"] != float64(0) || !strings.Contains(notice, "could not be read from the PlatformAgent") {
			t.Errorf("%s PlatformAgent on a first read: total %v, notice %q", name, answer["total"], notice)
		}
	}
}

// The upgrade mixes. A new console under an older chart still gets the list
// in its environment: the PlatformAgent's list wins, and the environment's
// stands in only while the PlatformAgent cannot be read, with a notice. A
// console without a client has the environment's list alone, and an entry
// past the limit is counted in a notice, not dropped in silence.
func TestTheEnvironmentListStandsInOnlyWhereThePlatformAgentIsNot(t *testing.T) {
	envList, _ := json.Marshal([]map[string]any{{"forge": "github", "repository": "acme/from-the-chart", "role": "gitops"}})
	t.Setenv(envListVariable, string(envList))
	cluster := newRepoCluster(scaleRepos(60), scaleLimit)
	cluster.getStatus, cluster.getBody = http.StatusServiceUnavailable, "starting"
	s := scaleConsole(t, cluster)

	_, answer := getJSON(t, s.handleRepositoriesGet, "/api/repositories")
	notice, _ := answer["notice"].(string)
	if names := repoNames(t, answer); len(names) != 1 || names[0] != "acme/from-the-chart" || !strings.Contains(notice, "could not be read from the PlatformAgent") {
		t.Errorf("before the PlatformAgent answers: repositories %v, notice %q", names, notice)
	}
	cluster.mu.Lock()
	cluster.getStatus = 0
	cluster.mu.Unlock()
	_, answer = getJSON(t, s.handleRepositoriesGet, "/api/repositories")
	if _, has := answer["notice"]; has || answer["total"] != float64(60) {
		t.Errorf("once the PlatformAgent answers: total %v, notice %v, want its 60 and none", answer["total"], answer["notice"])
	}

	// No client: 60 entries from the environment are all shown.
	sixty, _ := json.Marshal(scaleRepos(60))
	t.Setenv(envListVariable, string(sixty))
	noClient := newServer(loadConfig())
	noClient.kube = nil
	_, answer = getJSON(t, noClient.handleRepositoriesGet, "/api/repositories")
	if _, has := answer["notice"]; has || answer["total"] != float64(60) {
		t.Errorf("no client, 60 in the environment: total %v, notice %v", answer["total"], answer["notice"])
	}

	// No client: 2,001 short entries fit the variable; one is past the limit.
	short := make([]map[string]any, scaleLimit+1)
	for i := range short {
		short[i] = map[string]any{"repository": "a/" + strconv.Itoa(i)}
	}
	over, _ := json.Marshal(short)
	t.Setenv(envListVariable, string(over))
	noClient = newServer(loadConfig())
	noClient.kube = nil
	_, answer = getJSON(t, noClient.handleRepositoriesGet, "/api/repositories")
	notice, _ = answer["notice"].(string)
	if answer["total"] != float64(scaleLimit) || !strings.Contains(notice, "1 more") {
		t.Errorf("no client, 2,001 in the environment: total %v, notice %q", answer["total"], notice)
	}
}

// GET /api/repositories pages and searches on the server: a page holds at
// most the page size, in the list's order, with the totals a pager needs.
func TestTheListEndpointPagesAndSearches(t *testing.T) {
	repos := scaleRepos(scaleLimit)
	repos[1500]["repository"] = "Acme/Payments-API"
	repos[1999]["repository"] = "acme/payments-web"
	s := scaleConsole(t, newRepoCluster(repos, scaleLimit))

	page := func(query string) ([]string, map[string]any, map[string]any) {
		t.Helper()
		code, answer := getJSON(t, s.handleRepositoriesGet, "/api/repositories?"+query)
		if code != http.StatusOK {
			t.Fatalf("%s: status %d: %v", query, code, answer)
		}
		meta, _ := answer["page"].(map[string]any)
		if meta == nil {
			t.Fatalf("%s: the answer has no page", query)
		}
		if _, has := answer["helm_values_yaml"]; has {
			t.Errorf("%s: a page carries the whole list's Helm values", query)
		}
		return repoNames(t, answer), meta, answer
	}

	names, meta, answer := page("page=1")
	if len(names) != 25 || names[0] != "acme/service-0000" || names[24] != "acme/service-0024" {
		t.Errorf("page 1: %d names, first %q, last %q", len(names), names[0], names[len(names)-1])
	}
	if answer["total"] != float64(scaleLimit) || meta["pages"] != float64(80) || meta["matched"] != float64(scaleLimit) || meta["size"] != float64(25) || meta["number"] != float64(1) {
		t.Errorf("page 1: total %v, page %v", answer["total"], meta)
	}

	names, meta, _ = page("page=3&page_size=100")
	if len(names) != 100 || names[0] != "acme/service-0200" || names[99] != "acme/service-0299" || meta["pages"] != float64(20) {
		t.Errorf("page 3 of 100: %d names, first %q, page %v", len(names), names[0], meta)
	}
	// The same request gives the same page: the order is the list's own.
	again, _, _ := page("page=3&page_size=100")
	if strings.Join(again, ",") != strings.Join(names, ",") {
		t.Errorf("the same page read twice differs")
	}

	// A page past the end is the last page.
	names, meta, _ = page("page=999&page_size=50")
	if len(names) != 50 || names[49] != "acme/payments-web" || meta["number"] != float64(40) {
		t.Errorf("page 999 of 50: %d names, last %q, page %v", len(names), names[len(names)-1], meta)
	}

	// The search is on the name, without case, and keeps the list's order.
	names, meta, answer = page("q=PAYMENTS&page_size=25")
	if strings.Join(names, ",") != "Acme/Payments-API,acme/payments-web" || meta["matched"] != float64(2) || meta["pages"] != float64(1) || answer["total"] != float64(scaleLimit) {
		t.Errorf("search: %v, page %v, total %v", names, meta, answer["total"])
	}
	names, meta, _ = page("q=service-19&page=2&page_size=25")
	if len(names) != 25 || names[0] != "acme/service-1925" || meta["matched"] != float64(99) || meta["pages"] != float64(4) {
		t.Errorf("search page 2: %d names, first %q, page %v", len(names), names[0], meta)
	}
	names, meta, _ = page("q=no-such-name")
	if len(names) != 0 || meta["matched"] != float64(0) || meta["pages"] != float64(1) || meta["number"] != float64(1) {
		t.Errorf("a search with no match: %v, page %v", names, meta)
	}

	// The search text is limited in characters, as the page's search box
	// is: 200 characters of two or three bytes each are a search, 201 are
	// not.
	if code, answer := getJSON(t, s.handleRepositoriesGet, "/api/repositories?q="+url.QueryEscape(strings.Repeat("é", 100)+strings.Repeat("語", 100))); code != http.StatusOK || answer["total"] != float64(scaleLimit) {
		t.Errorf("a search of 200 multi-byte characters: status %d, total %v, want 200 and the list's length", code, answer["total"])
	}
	for _, bad := range []string{"page=0", "page=x", "page_size=0", "page_size=101", "page_size=-5", "q=" + strings.Repeat("a", 201), "q=" + url.QueryEscape(strings.Repeat("語", 201))} {
		code, answer := getJSON(t, s.handleRepositoriesGet, "/api/repositories?"+bad)
		if code != http.StatusBadRequest || answer["error"] != "invalid_page" {
			t.Errorf("%.40s: status %d, error %v, want 400 invalid_page", bad, code, answer["error"])
		}
	}

	// With no paging parameter the answer is the whole list, as a save needs.
	_, whole := getJSON(t, s.handleRepositoriesGet, "/api/repositories")
	if _, has := whole["page"]; has || len(repoNames(t, whole)) != scaleLimit || whole["helm_values_yaml"] == nil {
		t.Errorf("the whole list: page %v, %d repositories", whole["page"], len(repoNames(t, whole)))
	}
}

// GET /api/insights, which the page polls every 30 seconds, carries the head
// of the list and its length, so its size does not grow with the list; the
// gitops repository is in it wherever it sits in the list.
func TestInsightsCarriesTheHeadOfTheListAndItsLength(t *testing.T) {
	repos := scaleRepos(scaleLimit)
	repos[0]["role"], repos[1500]["role"] = "managed", "gitops"
	s := scaleConsole(t, newRepoCluster(repos, scaleLimit))

	req := httptest.NewRequest(http.MethodGet, "/api/insights", nil)
	req.Host = "localhost"
	rec := httptest.NewRecorder()
	s.handleInsights(rec, req)
	const maxInsightsBytes = 32 << 10
	if rec.Body.Len() > maxInsightsBytes {
		t.Errorf("the insights answer is %d bytes with %d repositories, want under %d", rec.Body.Len(), scaleLimit, maxInsightsBytes)
	}
	answer := decodeObject(t, rec.Body.Bytes())
	names := repoNames(t, answer)
	if answer["repositories_total"] != float64(scaleLimit) || len(names) != 50 {
		t.Fatalf("repositories_total %v with %d repositories, want %d and 50", answer["repositories_total"], len(names), scaleLimit)
	}
	if names[0] != "acme/service-1500" || names[1] != "acme/service-0000" || names[49] != "acme/service-0048" {
		t.Errorf("the head of the list: first %q, second %q, last %q", names[0], names[1], names[49])
	}

	// A list that fits is carried whole and in order.
	small := scaleConsole(t, newRepoCluster(scaleRepos(50), scaleLimit))
	rec = httptest.NewRecorder()
	small.handleInsights(rec, req)
	answer = decodeObject(t, rec.Body.Bytes())
	if names := repoNames(t, answer); answer["repositories_total"] != float64(50) || len(names) != 50 || names[0] != "acme/service-0000" || names[49] != "acme/service-0049" {
		t.Errorf("a list of 50: repositories_total %v, %d repositories", answer["repositories_total"], len(names))
	}
}

// TestServeADemoConsole is not a test: it serves the console over a fake
// cluster for a person to look at, and runs only when asked to. See
// demoRepositoriesEnv.
func TestServeADemoConsole(t *testing.T) {
	count, err := strconv.Atoi(os.Getenv(demoRepositoriesEnv))
	if err != nil {
		t.Skipf("set %s to a repository count to serve a demo console", demoRepositoriesEnv)
	}
	if count < 0 {
		t.Fatalf("%s is %d; it must be zero or more", demoRepositoriesEnv, count)
	}
	limit := scaleLimit
	if raw := os.Getenv(demoClusterLimitEnv); raw != "" {
		if limit, err = strconv.Atoi(raw); err != nil {
			t.Fatalf("%s: %v", demoClusterLimitEnv, err)
		}
	}
	addr := os.Getenv(demoListenEnv)
	if addr == "" {
		addr = demoListenDefault
	}
	t.Setenv(envListVariable, "")
	s := scaleConsole(t, newRepoCluster(scaleRepos(count), limit))
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{Handler: s.routes()}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	go func() {
		<-ctx.Done()
		_ = srv.Close()
	}()
	fmt.Printf("demo console: http://%s with %d repositories; the fake cluster takes %d. Ctrl-C stops it.\n", listener.Addr(), count, limit)
	if err := srv.Serve(listener); err != nil && err != http.ErrServerClosed {
		t.Fatal(err)
	}
}
