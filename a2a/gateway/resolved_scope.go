package gateway

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"slices"
	"sync"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

// The resolved scope (#4119): the projects a folder, organization, Shared VPC
// host or Metrics Scope declaration reaches, which the scope publisher Job
// writes to one ConfigMap and the gateway reads to confirm a profile task's
// target. The publisher, the operator and this reader share the document's
// shape and the member hash (docs/designs/multi-project-scope.md, section 5).
const (
	// resolvedScopeVersion is the document version this reader knows; any
	// other version reads as no document.
	resolvedScopeVersion = 1
	// resolvedScopeDataKey is the ConfigMap key that holds the document.
	resolvedScopeDataKey = "resolved-scope.json"
	// scopeClustersDataKey is the cluster listings' one binaryData key in
	// their own ConfigMap (#9662): the gzip JSON map clustersRef points to.
	scopeClustersDataKey = "scope-clusters.json.gz"
	// scopeClustersMaxBytes bounds what the gateway inflates from that key.
	// The publisher writes no listing whose JSON passes it
	// (scope_publisher.LISTING_MAX_JSON_BYTES, held equal by its tests): it
	// marks clustersListingOverflow instead.
	scopeClustersMaxBytes = 16 << 20
	// resolvedScopeStateOK is the only document state that admits a target.
	resolvedScopeStateOK = "ok"
	// resolvedOutcomeOK is the only row outcome that admits a target.
	resolvedOutcomeOK = "ok"
	// resolvedScopeCacheTTL is how long one ConfigMap read answers routed
	// tasks, so a burst of tasks does not read the API server each time.
	resolvedScopeCacheTTL = 30 * time.Second
	// resolvedScopeReadTimeout bounds one ConfigMap read.
	resolvedScopeReadTimeout = 5 * time.Second
	// publisherInterval is how often the operator starts a publisher Job. It
	// and the two below are the operator's scopePublishInterval and
	// scopeListingBudgetPerBlock and the reconcile's LIST_BUDGET_SECONDS; the
	// bound they give must stay the operator's ScopeResolved bound.
	publisherInterval = 15 * time.Minute
	// publisherListBudget is the publisher's lookup budget per
	// publisherProjectsPerBudget projects of the cap, the reconcile's
	// LIST_BUDGET_SECONDS per 100 projects.
	publisherListBudget        = 300 * time.Second
	publisherProjectsPerBudget = 100
	// defaultScopeMaxProjects is the CRD's default for spec.scope.maxProjects.
	defaultScopeMaxProjects = 100
	// memberHashPrefix names the hash the member hash is.
	memberHashPrefix = "sha256:"
	// resolvedScopeClockSkew is how far ahead of this clock a stamp may be
	// and still count as fresh: the operator's scopeClockSkewAllowance. A stamp
	// further ahead would never go stale.
	resolvedScopeClockSkew = time.Minute
	// jsonNullLiteral is the JSON null token treated as absent when decoding
	// optional raw fields on resolvedScope.
	jsonNullLiteral = "null"
)

// resolvedScope is the publisher's document.
type resolvedScope struct {
	V                int           `json:"v"`
	ResolvedAt       string        `json:"resolvedAt"`
	MemberHash       string        `json:"memberHash"`
	State            string        `json:"state"`
	ExcludedProjects []string      `json:"excludedProjects"`
	Projects         []resolvedRow `json:"projects"`
	// Clusters is the cluster listing of each member project (#5621) that
	// a source attached to this document: configMapResolvedScope sets it
	// from the listing ConfigMap clustersRef points to. It is never the
	// wire document's own `clusters` map, which is not read (#10680). Kept
	// raw: it is read only for the scopeClusters page (resolvedClustersOf),
	// so a malformed listing costs the page, never the admissions the rows
	// decide.
	Clusters json.RawMessage `json:"-"`
	// ClustersRef points to the cluster listings' own ConfigMap (#9662):
	// its name, the run's resolvedAt and a sha256 of the gzip bytes. Kept
	// raw: only the scopeClusters page reads it, through clustersOf, which
	// serves no listing on anything it can't trust (#10680).
	ClustersRef json.RawMessage `json:"clustersRef,omitempty"`
	// ClustersListingOverflow is set only on a document whose run wrote no
	// listing object because the listing would not fit one
	// (scope_publisher.py attach_listing): how many projects' listings it
	// left unwritten. Kept raw, as is ClustersListingUnwritten, so a
	// malformed mark costs only the warning (warnNoListing), never the read
	// of the rows the admissions decide.
	ClustersListingOverflow json.RawMessage `json:"clustersListingOverflow,omitempty"`
	// ClustersListingUnwritten is set only on a document whose run's
	// listing write was refused (scope_publisher.py attach_listing, #10680):
	// {"code": "forbidden"|"not-found"|"api-error", "projects": <count>}.
	ClustersListingUnwritten json.RawMessage `json:"clustersListingUnwritten,omitempty"`
	// Carried is the publisher's carry-forward of members it counts against
	// the cap but gives no row (a Metrics Scope member no run could name, a
	// member also declared explicitly or the management project), kept raw:
	// admissions never read it, and only scopeHoldsNoCluster and
	// buildScopeProjects do, failing closed on any entry they can't account
	// for.
	Carried json.RawMessage `json:"carried,omitempty"`
	// Containers is each declared folder, organization, Shared VPC host or
	// selector with this run's outcome and member count (scope_publisher.py
	// DOC_CONTAINERS: [{"id", "outcome", "projects"}]). Kept raw so a
	// malformed entry never costs the admissions the rows decide;
	// resolvedContainersOf decodes it for session scope summaries.
	Containers json.RawMessage `json:"containers,omitempty"`
}

// resolvedContainer is one container or selector entry in
// resolvedScope.Containers.
type resolvedContainer struct {
	ID       string `json:"id"`
	Outcome  string `json:"outcome"`
	Projects int    `json:"projects"`
}

// resolvedCarriedEntry is one carry-forward member entry in
// resolvedScope.Carried.
type resolvedCarriedEntry struct {
	ID          string   `json:"id"`
	Via         []string `json:"via"`
	Outcome     string   `json:"outcome"`
	ConfirmedAt string   `json:"confirmedAt"`
}

// resolvedContainersOf decodes doc.Containers. Absent or null returns nil,
// true; malformed JSON returns nil, false so callers that check completeness
// fail closed.
func resolvedContainersOf(doc *resolvedScope) ([]resolvedContainer, bool) {
	if doc == nil || len(doc.Containers) == 0 || string(doc.Containers) == jsonNullLiteral {
		return nil, true
	}
	var containers []resolvedContainer
	if err := json.Unmarshal(doc.Containers, &containers); err != nil {
		return nil, false
	}
	return containers, true
}

// resolvedCarriedOf decodes doc.Carried. Absent or null returns nil, true;
// malformed JSON returns nil, false so callers that check completeness fail
// closed.
func resolvedCarriedOf(doc *resolvedScope) ([]resolvedCarriedEntry, bool) {
	if doc == nil || len(doc.Carried) == 0 || string(doc.Carried) == jsonNullLiteral {
		return nil, true
	}
	var carried []resolvedCarriedEntry
	if err := json.Unmarshal(doc.Carried, &carried); err != nil {
		return nil, false
	}
	return carried, true
}

// resolvedClusters is one member project's entry in the cluster listing:
// when its listing was read, and its clusters as
// [location, name] pairs. A probe that fails keeps the previous entry, `at`
// included; a project with no entry is one no probe has listed. Complete and
// MissingLocations are the publisher's word on whether every location
// answered (#10388): Complete is true only for a literal `complete: true`
// with no `missingLocations`, so an entry from a publisher that doesn't
// write them, or one that writes them malformed, is not complete.
// MissingLocations is the list as written, when it is a list of strings.
type resolvedClusters struct {
	At               string     `json:"at"`
	Clusters         [][]string `json:"clusters"`
	Complete         bool       `json:"complete,omitempty"`
	MissingLocations []string   `json:"missingLocations,omitempty"`
}

// resolvedClustersOf is the cluster listing attached to doc (doc.Clusters,
// never the wire document's own map: #10680), or false when there is none to
// give: no document, one whose state admits nothing, no listing attached, or
// a value that isn't a map. Each entry is read on its own,
// as the publisher's `_clean_clusters` reads a previous document's: one whose
// `at` isn't the publisher's time format, or whose clusters aren't a list of
// [location, name] string pairs, is left out, so it reads as a project no
// probe has listed and the rest of the map still counts.
func resolvedClustersOf(doc *resolvedScope) (map[string]resolvedClusters, bool) {
	if doc == nil || doc.V != resolvedScopeVersion || doc.State != resolvedScopeStateOK || len(doc.Clusters) == 0 {
		return nil, false
	}
	var entries map[string]json.RawMessage
	if err := json.Unmarshal(doc.Clusters, &entries); err != nil || entries == nil {
		return nil, false
	}
	out := make(map[string]resolvedClusters, len(entries))
	for project, raw := range entries {
		if e, ok := resolvedClustersEntry(raw); ok {
			out[project] = e
		}
	}
	return out, true
}

// resolvedClustersEntry is one `clusters` entry, or false when it isn't
// whole: an object whose `at` is a string in the publisher's time format and
// whose `clusters` is a list of two-string lists. Its `complete` and
// `missingLocations` never cost the entry: one absent or malformed reads as
// not complete.
func resolvedClustersEntry(raw json.RawMessage) (resolvedClusters, bool) {
	var e struct {
		At               json.RawMessage   `json:"at"`
		Clusters         []json.RawMessage `json:"clusters"`
		Complete         json.RawMessage   `json:"complete"`
		MissingLocations json.RawMessage   `json:"missingLocations"`
	}
	if json.Unmarshal(raw, &e) != nil || e.Clusters == nil {
		return resolvedClusters{}, false
	}
	at, ok := jsonString(e.At)
	if !ok {
		return resolvedClusters{}, false
	}
	if _, err := time.Parse(resolvedListingTimeFormat, at); err != nil {
		return resolvedClusters{}, false
	}
	out := resolvedClusters{At: at, Clusters: make([][]string, 0, len(e.Clusters))}
	for _, p := range e.Clusters {
		var pair []json.RawMessage
		if json.Unmarshal(p, &pair) != nil || len(pair) != 2 {
			return resolvedClusters{}, false
		}
		location, ok1 := jsonString(pair[0])
		name, ok2 := jsonString(pair[1])
		if !ok1 || !ok2 {
			return resolvedClusters{}, false
		}
		out.Clusters = append(out.Clusters, []string{location, name})
	}
	if len(e.MissingLocations) > 0 {
		var missing []string
		if json.Unmarshal(e.MissingLocations, &missing) == nil && missing != nil {
			out.MissingLocations = missing
		}
	}
	// Strict by design: #10389's publisher omits missingLocations on a
	// complete listing, and its _clean_clusters drops a complete and
	// missingLocations pair that isn't well formed, so a true beside any
	// missingLocations (an empty list or null included) is not complete.
	out.Complete = string(e.Complete) == "true" && len(e.MissingLocations) == 0
	return out, true
}

// jsonString is raw as a JSON string, and false for anything else (null
// included, which json.Unmarshal into a string would leave as "").
func jsonString(raw json.RawMessage) (string, bool) {
	var v string
	if len(raw) == 0 || raw[0] != '"' || json.Unmarshal(raw, &v) != nil {
		return "", false
	}
	return v, true
}

// resolvedListingTimeFormat is the `at` stamp's format, the publisher's
// SNAPSHOT_TIME_FORMAT.
const resolvedListingTimeFormat = "2006-01-02T15:04:05Z"

// resolvedRow is one container- or selector-derived member project.
type resolvedRow struct {
	ID          string   `json:"id"`
	Via         []string `json:"via"`
	Outcome     string   `json:"outcome"`
	ConfirmedAt string   `json:"confirmedAt"`
}

// errUnresolved is checkTargetScope's refusal for a target only the resolved
// scope can confirm: a project the declaration does not list, under a
// declaration with a container or selector. It reads as the "can't confirm"
// refusal to a caller that does not look further, and profileRouteFor turns
// it into the resolved scope's own answer.
type errUnresolved struct{ errRefused }

func (e errUnresolved) Unwrap() error { return e.errRefused }

// declaresResolution reports whether decl names anything only a resolution
// can expand into projects.
func declaresResolution(decl *scopeDeclaration) bool {
	return len(decl.Folders)+len(decl.Organizations)+len(decl.SharedVpcHosts)+len(decl.MetricsScopes) > 0
}

// scopeMaxProjects is decl's resolved-set cap, or the CRD's default.
func scopeMaxProjects(decl *scopeDeclaration) int {
	if decl.MaxProjects == nil || *decl.MaxProjects <= 0 {
		return defaultScopeMaxProjects
	}
	return *decl.MaxProjects
}

// resolvedScopeBound is how old a document or a row may be before the
// gateway stops trusting it: two publisher cycles, each the interval plus the
// lookup budget for the cap.
func resolvedScopeBound(maxProjects int) time.Duration {
	budgets := (maxProjects + publisherProjectsPerBudget - 1) / publisherProjectsPerBudget
	return 2 * (publisherInterval + time.Duration(budgets)*publisherListBudget)
}

// memberHash is the hash of the declaration fields that decide membership,
// as canonical JSON: keys sorted, no whitespace, each list sorted with
// duplicates removed, maxProjects defaulted. exclude.clusters is left out:
// the gateway applies it from the declaration directly. The publisher
// computes the same bytes in Python.
func memberHash(decl *scopeDeclaration) string {
	canonical := map[string]any{
		"exclude":        map[string]any{"projects": sortedUnique(decl.Exclude.Projects)},
		"folders":        sortedUnique(decl.Folders),
		"maxProjects":    scopeMaxProjects(decl),
		"metricsScopes":  sortedUnique(decl.MetricsScopes),
		"organizations":  sortedUnique(decl.Organizations),
		"projects":       sortedUnique(decl.Projects),
		"sharedVpcHosts": sortedUnique(decl.SharedVpcHosts),
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(canonical); err != nil {
		return ""
	}
	sum := sha256.Sum256(bytes.TrimRight(buf.Bytes(), "\n"))
	return memberHashPrefix + hex.EncodeToString(sum[:])
}

func sortedUnique(values []string) []string {
	out := slices.Clone(values)
	slices.Sort(out)
	out = slices.Compact(out)
	if out == nil {
		return []string{}
	}
	return out
}

// checkResolvedScope confirms t against the resolved scope doc (nil when
// none could be read), for a declaration with a container or selector and a
// target project it does not list. It admits only a fresh `ok` row from a
// fresh, current document.
func checkResolvedScope(doc *resolvedScope, decl *scopeDeclaration, now time.Time, t clusterTarget) error {
	return newResolvedIndex(doc, decl).check(now, t)
}

// resolvedIndex is doc read once for decl: the bound, whether the member
// hash matches, and the rows and exclusions by project, so a caller checking
// many targets (the scopeClusters page) pays for the hash and the scan once
// rather than per target. check is checkResolvedScope's one statement.
type resolvedIndex struct {
	doc      *resolvedScope
	bound    time.Duration
	current  bool
	rows     map[string]resolvedRow
	excluded map[string]bool
}

// onResolvedIndex, when set (tests only), runs each time newResolvedIndex
// builds an index, so a test can count builds instead of timing them.
var onResolvedIndex func()

func newResolvedIndex(doc *resolvedScope, decl *scopeDeclaration) *resolvedIndex {
	if onResolvedIndex != nil {
		onResolvedIndex()
	}
	x := &resolvedIndex{doc: doc, bound: resolvedScopeBound(scopeMaxProjects(decl))}
	if doc == nil || doc.V != resolvedScopeVersion {
		return x
	}
	x.current = doc.MemberHash == memberHash(decl)
	x.rows = make(map[string]resolvedRow, len(doc.Projects))
	for _, r := range doc.Projects {
		if _, dup := x.rows[r.ID]; !dup { // the first row for a project decides, as a scan would
			x.rows[r.ID] = r
		}
	}
	x.excluded = make(map[string]bool, len(doc.ExcludedProjects))
	for _, p := range doc.ExcludedProjects {
		x.excluded[p] = true
	}
	return x
}

func (x *resolvedIndex) check(now time.Time, t clusterTarget) error {
	doc := x.doc
	if doc != nil && doc.V == resolvedScopeVersion && doc.State != resolvedScopeStateOK {
		// too-large or error: no refresh clears it until the scope or the cap changes.
		return refusedFor(t, noticeTargetUnpublished, t, doc.State)
	}
	if doc == nil || doc.V != resolvedScopeVersion || !x.current {
		return refusedFor(t, noticeTargetStale, t)
	}
	if !freshWithin(doc.ResolvedAt, now, x.bound) {
		return refusedFor(t, noticeTargetStale, t)
	}
	if x.excluded[t.Project] {
		return refusedFor(t, noticeTargetExcluded, t)
	}
	row, ok := x.rows[t.Project]
	if !ok {
		return refusedFor(t, noticeTargetUnconfirmed, t)
	}
	bound := x.bound
	if row.Outcome != resolvedOutcomeOK {
		return refusedFor(t, noticeTargetUnreadable, t, row.Outcome)
	}
	if !freshWithin(row.ConfirmedAt, now, bound) {
		return refusedFor(t, noticeTargetUnconfirmed, t)
	}
	return nil
}

// freshWithin reports whether stamp (RFC 3339) is no older than bound at now
// and not ahead of now by more than resolvedScopeClockSkew. An unparsable
// stamp is not fresh.
func freshWithin(stamp string, now time.Time, bound time.Duration) bool {
	at, err := time.Parse(time.RFC3339, stamp)
	return err == nil && now.Sub(at) <= bound && !at.After(now.Add(resolvedScopeClockSkew))
}

// resolvedListingCache is a resolvedScopeSource that attaches each
// document's cluster listing itself and keeps the parsed listing of the
// document it last served, so the scopeClusters page doesn't re-read and
// re-parse the listing on every submission.
type resolvedListingCache interface {
	clustersOf(doc *resolvedScope) (map[string]resolvedClusters, bool)
	// listedFromConfigMap is whether clustersOf served doc a listing from
	// the listings' own ConfigMap (#9662); when it didn't, it served none
	// (#10680).
	listedFromConfigMap(doc *resolvedScope) bool
}

// resolvedScopeSource reads the resolved scope document.
type resolvedScopeSource interface {
	load(ctx context.Context) (*resolvedScope, error)
}

// errNoResolvedScope is a ConfigMap with no document under its key: the
// operator's empty object before the first publisher run.
var errNoResolvedScope = errors.New("no resolved scope document")

// configMapResolvedScope reads the document from the publisher's ConfigMap
// with the gateway's own ServiceAccount, whose Role allows get on that one
// name, and keeps each answer for resolvedScopeCacheTTL.
type configMapResolvedScope struct {
	client    kubernetes.Interface
	namespace string
	name      string
	now       func() time.Time

	mu     sync.Mutex
	readAt time.Time
	doc    *resolvedScope
	err    error

	// The parsed cluster listing of listingDoc, the document load served:
	// a fresh read is a new pointer, so the cache follows the document.
	listingDoc    *resolvedScope
	listing       map[string]resolvedClusters
	listingKnown  bool
	listingServed bool

	// clustersName is the cluster listings' ConfigMap (#9662,
	// A2A_SCOPE_CLUSTERS_CONFIGMAP), "" when none is named; log says once per
	// document when its listing couldn't be read, so it served none.
	clustersName string
	log          *slog.Logger
	warnedFor    string
	// The last listing read and verified, by its digest: the document is
	// re-read every resolvedScopeCacheTTL, but its listing changes only when
	// a publisher run does, so the same digest is not fetched again.
	verifiedSHA string
	verified    json.RawMessage
}

// clustersOf is doc's cluster listing (listingFor), read and parsed once per
// document read.
func (s *configMapResolvedScope) clustersOf(doc *resolvedScope) (map[string]resolvedClusters, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if doc == nil || doc != s.listingDoc {
		listing, known, served := s.listingFor(doc)
		if doc == nil {
			return listing, known
		}
		s.listingDoc, s.listing, s.listingKnown, s.listingServed = doc, listing, known, served
	}
	return s.listing, s.listingKnown
}

func (s *configMapResolvedScope) listedFromConfigMap(doc *resolvedScope) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return doc != nil && doc == s.listingDoc && s.listingServed
}

// listingFor is doc's cluster listings, from their own ConfigMap when doc
// points there and the bytes match the pointer. Anything else serves no
// listing (nil, false, false), never the wire document's own `clusters` map
// (#10680): no listing ConfigMap named, no pointer, a pointer for another
// object or run, or a listing that can't be read, is refused, is missing or
// doesn't match. None of these errors; a failed read is logged here, and
// warnNoListing reports a document marked as having no listing.
func (s *configMapResolvedScope) listingFor(doc *resolvedScope) (listing map[string]resolvedClusters, known, served bool) {
	if doc == nil || s.clustersName == "" || len(doc.ClustersRef) == 0 || doc.V != resolvedScopeVersion || doc.State != resolvedScopeStateOK {
		return nil, false, false
	}
	var ref struct {
		Name       string `json:"name"`
		ResolvedAt string `json:"resolvedAt"`
		SHA256     string `json:"sha256"`
	}
	if json.Unmarshal(doc.ClustersRef, &ref) != nil || ref.Name != s.clustersName || ref.ResolvedAt != doc.ResolvedAt || ref.SHA256 == "" {
		return nil, false, false
	}
	if ref.SHA256 == s.verifiedSHA && s.verified != nil {
		listed := *doc
		listed.Clusters = s.verified
		listing, known = resolvedClustersOf(&listed)
		return listing, known, true
	}
	ctx, cancel := context.WithTimeout(context.Background(), resolvedScopeReadTimeout)
	defer cancel()
	raw, err := s.readListing(ctx, ref.SHA256)
	if err != nil {
		if s.log != nil && s.warnedFor != doc.ResolvedAt {
			s.warnedFor = doc.ResolvedAt
			s.log.Warn("scope cluster listings unreadable; the listings read as unknown and every project as unlisted", "configmap", s.clustersName, "resolvedAt", doc.ResolvedAt, "err", err)
		}
		return nil, false, false
	}
	s.verifiedSHA, s.verified = ref.SHA256, raw
	listed := *doc
	listed.Clusters = raw
	listing, known = resolvedClustersOf(&listed)
	return listing, known, true
}

// readListing is the listing ConfigMap's map as JSON, when its gzip bytes'
// sha256 is want: the digest covers exactly the bytes inflated.
func (s *configMapResolvedScope) readListing(ctx context.Context, want string) (json.RawMessage, error) {
	cm, err := s.client.CoreV1().ConfigMaps(s.namespace).Get(ctx, s.clustersName, metav1.GetOptions{})
	if err != nil {
		return nil, err
	}
	data, ok := cm.BinaryData[scopeClustersDataKey]
	if !ok || len(data) == 0 {
		return nil, errors.New("no cluster listing in the ConfigMap")
	}
	sum := sha256.Sum256(data)
	if hex.EncodeToString(sum[:]) != want {
		return nil, errors.New("the cluster listing is not the resolved scope's (digest mismatch)")
	}
	zr, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return nil, err
	}
	defer zr.Close()
	out, err := io.ReadAll(io.LimitReader(zr, scopeClustersMaxBytes+1))
	if err != nil {
		return nil, err
	}
	if len(out) > scopeClustersMaxBytes {
		return nil, errors.New("the cluster listing inflates past its bound")
	}
	return out, nil
}

func newConfigMapResolvedScope(client kubernetes.Interface, namespace, name string) *configMapResolvedScope {
	return &configMapResolvedScope{client: client, namespace: namespace, name: name, now: time.Now}
}

func (s *configMapResolvedScope) load(ctx context.Context) (*resolvedScope, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.readAt.IsZero() && s.now().Sub(s.readAt) < resolvedScopeCacheTTL {
		return s.doc, s.err
	}
	s.doc, s.err = s.read(ctx)
	s.readAt = s.now()
	return s.doc, s.err
}

func (s *configMapResolvedScope) read(ctx context.Context) (*resolvedScope, error) {
	cm, err := s.client.CoreV1().ConfigMaps(s.namespace).Get(ctx, s.name, metav1.GetOptions{})
	if err != nil {
		return nil, err
	}
	raw, ok := cm.Data[resolvedScopeDataKey]
	if !ok || raw == "" {
		return nil, errNoResolvedScope
	}
	var doc resolvedScope
	if err := json.Unmarshal([]byte(raw), &doc); err != nil {
		return nil, fmt.Errorf("resolved scope %s/%s: %w", s.namespace, s.name, err)
	}
	return &doc, nil
}

// SetResolvedScope arms the resolved-scope check with the ConfigMap the
// publisher writes (A2A_RESOLVED_SCOPE_CONFIGMAP). Without it, a target only
// a resolution can confirm is refused as unconfirmed.
func (g *Gateway) SetResolvedScope(client kubernetes.Interface, namespace, name string) {
	g.resolvedScope = newConfigMapResolvedScope(client, namespace, name)
}

// SetScopeClusters names the cluster listings' ConfigMap (#9662,
// A2A_SCOPE_CLUSTERS_CONFIGMAP) to the armed resolved scope, whose
// scopeClusters page then reads the listings there when the document points
// to them. A no-op before SetResolvedScope or with no name.
func (g *Gateway) SetScopeClusters(name string) {
	if s, ok := g.resolvedScope.(*configMapResolvedScope); ok && name != "" {
		s.mu.Lock()
		s.clustersName, s.log = name, g.log
		s.mu.Unlock()
	}
}

// checkScope checks t against decl and, for a target only the resolved scope
// can confirm, against the resolved scope.
func (g *Gateway) checkScope(decl *scopeDeclaration, t clusterTarget) error {
	err := checkTargetScope(decl, g.cfg.ManagementProject, t)
	var unresolved errUnresolved
	if !errors.As(err, &unresolved) || g.resolvedScope == nil {
		return err
	}
	doc, lerr := g.loadResolvedScope()
	if lerr != nil {
		g.log.Warn("resolved scope unreadable; refusing the target", "target", t.String(), "err", lerr)
	}
	return checkResolvedScope(doc, decl, time.Now(), t)
}

// loadResolvedScope is the resolved scope document, bounded by
// resolvedScopeReadTimeout: nil with the error when it can't be read, and nil
// when the gateway reads none.
func (g *Gateway) loadResolvedScope() (*resolvedScope, error) {
	if g.resolvedScope == nil {
		return nil, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), resolvedScopeReadTimeout)
	defer cancel()
	doc, err := g.resolvedScope.load(ctx)
	if err != nil {
		return nil, err
	}
	return doc, nil
}

// scopeVerdict is checkScope against a document already read and indexed
// (newResolvedIndex; armed false when the gateway reads none): the same two
// steps, so a caller checking many targets reads and indexes the document
// once and every verdict comes from the same one.
func (g *Gateway) scopeVerdict(decl *scopeDeclaration, idx *resolvedIndex, armed bool, now time.Time) func(clusterTarget) error {
	return func(t clusterTarget) error {
		err := checkTargetScope(decl, g.cfg.ManagementProject, t)
		var unresolved errUnresolved
		if !errors.As(err, &unresolved) || !armed {
			return err
		}
		return idx.check(now, t)
	}
}

// resolvedClusters is the document's parsed cluster listing, from the
// source's cache when it keeps one (configMapResolvedScope, which reads it
// from the listing ConfigMap), and whether the listings' own ConfigMap
// served it (#9662). A source that keeps none (a test fake) serves the
// listing it attached to doc.Clusters.
func (g *Gateway) resolvedClusters(doc *resolvedScope) (map[string]resolvedClusters, bool, bool) {
	if c, ok := g.resolvedScope.(resolvedListingCache); ok {
		listing, known := c.clustersOf(doc)
		return listing, known, c.listedFromConfigMap(doc)
	}
	listing, known := resolvedClustersOf(doc)
	return listing, known, false
}
