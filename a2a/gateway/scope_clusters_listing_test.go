package gateway

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	k8sfake "k8s.io/client-go/kubernetes/fake"
	k8stesting "k8s.io/client-go/testing"
)

const (
	listingTestNS        = "kubeagents-system"
	listingTestResolved  = "pa-resolved-scope"
	listingTestClusters  = "pa-scope-clusters"
	listingTestResolveAt = "2026-12-15T10:00:00Z"
)

// listingGzip is the publisher's listing bytes for clusters: gzip of the
// map's compact JSON, and its sha256 as clustersRef carries it.
func listingGzip(t *testing.T, clusters map[string]resolvedClusters) ([]byte, string) {
	t.Helper()
	raw, err := json.Marshal(clusters)
	if err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, err := zw.Write(raw); err != nil {
		t.Fatal(err)
	}
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(buf.Bytes())
	return buf.Bytes(), hex.EncodeToString(sum[:])
}

// listingDoc is an ok document pointing (when sha is set) at the listing
// ConfigMap for this run. Its Clusters field already lists "doc-cluster" in
// team-a, so a path that serves anything but the verified listing ConfigMap's
// bytes shows up as that cluster (#10680).
func listingDoc(t *testing.T, refName, refAt, sha string) *resolvedScope {
	t.Helper()
	own, err := json.Marshal(map[string]resolvedClusters{"team-a": {At: listingTestResolveAt, Clusters: [][]string{{"us-east1", "doc-cluster"}}}})
	if err != nil {
		t.Fatal(err)
	}
	doc := &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: listingTestResolveAt, Clusters: own}
	if sha != "" {
		ref, _ := json.Marshal(map[string]string{"name": refName, "resolvedAt": refAt, "sha256": sha})
		doc.ClustersRef = ref
	}
	return doc
}

func listingSource(client *k8sfake.Clientset, logs *lockedBuffer) *configMapResolvedScope {
	s := newConfigMapResolvedScope(client, listingTestNS, listingTestResolved)
	s.clustersName = listingTestClusters
	s.log = slog.New(slog.NewTextHandler(logs, nil))
	return s
}

func clusterNames(listing map[string]resolvedClusters, project string) []string {
	var out []string
	for _, pair := range listing[project].Clusters {
		out = append(out, pair[1])
	}
	return out
}

// TestTheListingConfigMapServesWhenItsBytesMatchThePointer (#9662): a
// document pointing at the listing ConfigMap for this run, whose bytes match
// the digest, is read from there.
func TestTheListingConfigMapServesWhenItsBytesMatchThePointer(t *testing.T) {
	t.Parallel()
	data, sha := listingGzip(t, map[string]resolvedClusters{"team-a": {At: listingTestResolveAt, Clusters: [][]string{{"us-east1", "listed-a"}, {"us-east1", "listed-b"}}}})
	client := k8sfake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: listingTestNS, Name: listingTestClusters},
		BinaryData: map[string][]byte{scopeClustersDataKey: data},
	})
	s := listingSource(client, &lockedBuffer{})
	listing, known := s.clustersOf(listingDoc(t, listingTestClusters, listingTestResolveAt, sha))
	if !known {
		t.Fatal("listing not known")
	}
	if got := clusterNames(listing, "team-a"); strings.Join(got, ",") != "listed-a,listed-b" {
		t.Fatalf("team-a's clusters = %v, want the listing ConfigMap's", got)
	}
}

// TestAVerifiedListingIsNotFetchedAgainForTheSameDigest: the document is
// re-read every cache TTL, a fresh pointer each time; while its digest is
// the one already verified, the listing ConfigMap is not read again.
func TestAVerifiedListingIsNotFetchedAgainForTheSameDigest(t *testing.T) {
	t.Parallel()
	data, sha := listingGzip(t, map[string]resolvedClusters{"team-a": {At: listingTestResolveAt, Clusters: [][]string{{"us-east1", "listed-a"}}}})
	client := k8sfake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: listingTestNS, Name: listingTestClusters},
		BinaryData: map[string][]byte{scopeClustersDataKey: data},
	})
	gets := 0
	client.PrependReactor("get", "configmaps", func(k8stesting.Action) (bool, runtime.Object, error) {
		gets++
		return false, nil, nil
	})
	s := listingSource(client, &lockedBuffer{})
	for range 3 {
		listing, known := s.clustersOf(listingDoc(t, listingTestClusters, listingTestResolveAt, sha))
		if !known || strings.Join(clusterNames(listing, "team-a"), ",") != "listed-a" {
			t.Fatalf("listing = %+v (known %v), want the listing ConfigMap's", listing, known)
		}
	}
	if gets != 1 {
		t.Fatalf("the listing ConfigMap was read %d times for one digest, want 1", gets)
	}
	// A new digest is read afresh, and a mismatch is not served from the cache.
	_, other := listingGzip(t, map[string]resolvedClusters{"team-x": {At: listingTestResolveAt}})
	listing, known := s.clustersOf(listingDoc(t, listingTestClusters, listingTestResolveAt, other))
	if gets != 2 || known || listing != nil {
		t.Fatalf("a new digest: %d reads, listing %+v (known %v); want a second read and no listing", gets, listing, known)
	}
}

// TestAListingThatCantBeTrustedServesNoListing (#10680): a digest that
// doesn't match, a pointer for another object or another run, no listing
// name (an older operator), no pointer, a ConfigMap that isn't there or is
// forbidden, or bytes that aren't gzip: each serves no listing (unknown),
// never the cluster the document already carries and never an error, and a
// failed read is logged once per document.
func TestAListingThatCantBeTrustedServesNoListing(t *testing.T) {
	t.Parallel()
	data, sha := listingGzip(t, map[string]resolvedClusters{"team-a": {At: listingTestResolveAt, Clusters: [][]string{{"us-east1", "listed-a"}}}})
	other, otherSHA := listingGzip(t, map[string]resolvedClusters{"team-x": {At: listingTestResolveAt}})
	withListing := func(b []byte) *k8sfake.Clientset {
		return k8sfake.NewSimpleClientset(&corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: listingTestNS, Name: listingTestClusters},
			BinaryData: map[string][]byte{scopeClustersDataKey: b},
		})
	}
	forbidden := k8sfake.NewSimpleClientset()
	forbidden.PrependReactor("get", "configmaps", func(k8stesting.Action) (bool, runtime.Object, error) {
		return true, nil, apierrors.NewForbidden(schema.GroupResource{Resource: "configmaps"}, listingTestClusters, nil)
	})
	cases := map[string]struct {
		client  *k8sfake.Clientset
		doc     *resolvedScope
		noName  bool
		wantLog bool
	}{
		"another run's bytes":      {client: withListing(other), doc: listingDoc(t, listingTestClusters, listingTestResolveAt, sha), wantLog: true},
		"a pointer to other bytes": {client: withListing(data), doc: listingDoc(t, listingTestClusters, listingTestResolveAt, otherSHA), wantLog: true},
		"another object's pointer": {client: withListing(data), doc: listingDoc(t, "somebody-else", listingTestResolveAt, sha)},
		"another run's pointer":    {client: withListing(data), doc: listingDoc(t, listingTestClusters, "2026-12-14T10:00:00Z", sha)},
		"no listing name":          {client: withListing(data), doc: listingDoc(t, listingTestClusters, listingTestResolveAt, sha), noName: true},
		"no pointer":               {client: withListing(data), doc: listingDoc(t, "", "", "")},
		"no listing ConfigMap":     {client: k8sfake.NewSimpleClientset(), doc: listingDoc(t, listingTestClusters, listingTestResolveAt, sha), wantLog: true},
		"a forbidden read":         {client: forbidden, doc: listingDoc(t, listingTestClusters, listingTestResolveAt, sha), wantLog: true},
		"bytes that aren't gzip":   {client: withListing([]byte("plain")), doc: listingDoc(t, listingTestClusters, listingTestResolveAt, func() string { s := sha256.Sum256([]byte("plain")); return hex.EncodeToString(s[:]) }()), wantLog: true},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			logs := &lockedBuffer{}
			s := listingSource(c.client, logs)
			if c.noName {
				s.clustersName = ""
			}
			listing, known := s.clustersOf(c.doc)
			if known || listing != nil {
				t.Fatalf("listing = %+v (known %v), want no listing", listing, known)
			}
			g := &Gateway{log: s.log, resolvedScope: s}
			if _, _, listed := g.resolvedClusters(c.doc); listed {
				t.Fatal("a listing that didn't serve reads as served from the ConfigMap")
			}
			// A second read of the same run (a fresh pointer, as the cache's
			// reload gives) logs no second time.
			again := *c.doc
			s.clustersOf(&again)
			const line = "scope cluster listings unreadable"
			if n := strings.Count(logs.String(), line); (n == 1) != c.wantLog || n > 1 {
				t.Fatalf("logged %d times, want %v once: %s", n, c.wantLog, logs.String())
			}
		})
	}
}

// TestAListingThatInflatesPastItsBoundIsRefused (#9775 review): bytes whose
// digest matches but that inflate past scopeClustersMaxBytes are refused and
// logged, and no listing serves. 16 MiB of one byte gzips to
// some 16 KiB, so the case is cheap to build.
func TestAListingThatInflatesPastItsBoundIsRefused(t *testing.T) {
	t.Parallel()
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, err := zw.Write(bytes.Repeat([]byte(" "), scopeClustersMaxBytes+1)); err != nil {
		t.Fatal(err)
	}
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(buf.Bytes())
	client := k8sfake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: listingTestNS, Name: listingTestClusters},
		BinaryData: map[string][]byte{scopeClustersDataKey: buf.Bytes()},
	})
	logs := &lockedBuffer{}
	s := listingSource(client, logs)
	listing, known := s.clustersOf(listingDoc(t, listingTestClusters, listingTestResolveAt, hex.EncodeToString(sum[:])))
	if known || listing != nil {
		t.Fatalf("listing = %+v (known %v), want no listing", listing, known)
	}
	if !strings.Contains(logs.String(), "inflates past its bound") {
		t.Fatalf("the refusal is not logged: %s", logs.String())
	}
}

// TestTheNoListingWarningFollowsWhetherTheListingServed (#9775 review,
// #10680): a document marked as having no listing that still points to a
// listing ConfigMap warns that pages list none only when the listing didn't
// serve: no listing ConfigMap named, a pointer for another object, or bytes
// that don't match. When the listing served, it stays quiet.
func TestTheNoListingWarningFollowsWhetherTheListingServed(t *testing.T) {
	t.Parallel()
	data, sha := listingGzip(t, map[string]resolvedClusters{"team-a": {At: listingTestResolveAt, Clusters: [][]string{{"us-east1", "listed-a"}}}})
	other, _ := listingGzip(t, map[string]resolvedClusters{"team-x": {At: listingTestResolveAt}})
	withListing := func(b []byte) *k8sfake.Clientset {
		return k8sfake.NewSimpleClientset(&corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: listingTestNS, Name: listingTestClusters},
			BinaryData: map[string][]byte{scopeClustersDataKey: b},
		})
	}
	marked := func(refName string) *resolvedScope {
		doc := listingDoc(t, refName, listingTestResolveAt, sha)
		doc.Clusters = nil
		doc.ClustersListingOverflow = json.RawMessage("3630")
		return doc
	}
	const line = "resolved scope has no cluster listing"
	for name, c := range map[string]struct {
		client   *k8sfake.Clientset
		clusters string
		refName  string
		wantWarn bool
	}{
		"the listing served":         {client: withListing(data), clusters: listingTestClusters, refName: listingTestClusters},
		"no listing ConfigMap named": {client: withListing(data), refName: listingTestClusters, wantWarn: true},
		"another object's pointer":   {client: withListing(data), clusters: listingTestClusters, refName: "somebody-else", wantWarn: true},
		"bytes that don't match":     {client: withListing(other), clusters: listingTestClusters, refName: listingTestClusters, wantWarn: true},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			logs := &lockedBuffer{}
			s := listingSource(c.client, &lockedBuffer{})
			s.clustersName = c.clusters
			g := &Gateway{cfg: &Config{}, log: slog.New(slog.NewTextHandler(logs, nil)), resolvedScope: s}
			doc := marked(c.refName)
			// The page build is what warns, on the listing it was served.
			page := g.buildScopeClustersFor(scopeFrom(t, `{"present":true,"projects":["team-a"]}`), doc, capability.Scope(installScope), g.cfg.DelegationWidthMax, time.Now())
			if got := strings.Contains(logs.String(), line); got != c.wantWarn {
				t.Fatalf("warned %v, want %v (page %+v): %s", got, c.wantWarn, page, logs.String())
			}
			if c.wantWarn != page.Unknown {
				t.Fatalf("page %+v: unknown %v, want %v", page, page.Unknown, c.wantWarn)
			}
		})
	}
}

// wireListingSource is a configMapResolvedScope reading raw as the resolved
// scope document and, when listing is set, the listing ConfigMap's bytes.
func wireListingSource(t *testing.T, raw string, listing []byte, logs *lockedBuffer) *configMapResolvedScope {
	t.Helper()
	objs := []runtime.Object{&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: listingTestNS, Name: listingTestResolved},
		Data:       map[string]string{resolvedScopeDataKey: raw},
	}}
	if listing != nil {
		objs = append(objs, &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: listingTestNS, Name: listingTestClusters},
			BinaryData: map[string][]byte{scopeClustersDataKey: listing},
		})
	}
	return listingSource(k8sfake.NewSimpleClientset(objs...), logs)
}

// wireDocWithOwnMap is an ok wire document whose own `clusters` map lists
// "doc-cluster" in team-a, as a publisher before #10680 wrote it, with
// clustersRef when ref is set.
func wireDocWithOwnMap(ref string) string {
	raw := `{"v":1,"resolvedAt":"` + listingTestResolveAt + `","memberHash":"sha256:x","state":"ok","excludedProjects":[],` +
		`"projects":[{"id":"team-a","via":["folders/1"],"outcome":"ok"}],` +
		`"clusters":{"team-a":{"at":"` + listingTestResolveAt + `","clusters":[["us-east1","doc-cluster"]]}}`
	if ref != "" {
		raw += `,"clustersRef":` + ref
	}
	return raw + "}"
}

// TestAWireDocumentsOwnClustersMapIsNotRead (#10680): a document read from
// the ConfigMap that carries its own `clusters` map and no pointer serves no
// listing: the map is not decoded at all, so no path can serve it.
func TestAWireDocumentsOwnClustersMapIsNotRead(t *testing.T) {
	t.Parallel()
	logs := &lockedBuffer{}
	s := wireListingSource(t, wireDocWithOwnMap(""), nil, logs)
	doc, err := s.load(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(doc.Clusters) != 0 {
		t.Fatalf("the wire document's own map was decoded: %s", doc.Clusters)
	}
	if listing, known := s.clustersOf(doc); known || listing != nil {
		t.Fatalf("listing = %+v (known %v), want no listing", listing, known)
	}
	g := &Gateway{log: slog.New(slog.DiscardHandler), resolvedScope: s}
	if listing, known, listed := g.resolvedClusters(doc); known || listed || listing != nil {
		t.Fatalf("resolvedClusters = %+v (known %v, listed %v), want no listing", listing, known, listed)
	}
	if logs.String() != "" {
		t.Fatalf("no pointer logged a read failure: %s", logs.String())
	}
}

// TestAnUnreadableListingDoesNotServeTheWireDocumentsMap (#10680): a wire
// document with its own `clusters` map and a pointer whose listing can't be
// read serves no listing, not the document's map, and warns once.
func TestAnUnreadableListingDoesNotServeTheWireDocumentsMap(t *testing.T) {
	t.Parallel()
	_, sha := listingGzip(t, map[string]resolvedClusters{"team-a": {At: listingTestResolveAt, Clusters: [][]string{{"us-east1", "listed-a"}}}})
	ref := `{"name":"` + listingTestClusters + `","resolvedAt":"` + listingTestResolveAt + `","sha256":"` + sha + `"}`
	logs := &lockedBuffer{}
	s := wireListingSource(t, wireDocWithOwnMap(ref), nil, logs) // no listing ConfigMap
	for range 2 {
		s.readAt = time.Time{} // a fresh read: a new document pointer for the same run
		doc, err := s.load(context.Background())
		if err != nil {
			t.Fatal(err)
		}
		if listing, known := s.clustersOf(doc); known || listing != nil {
			t.Fatalf("listing = %+v (known %v), want no listing", listing, known)
		}
	}
	const line = "scope cluster listings unreadable; the listings read as unknown"
	if n := strings.Count(logs.String(), line); n != 1 {
		t.Fatalf("warned %d times, want once: %s", n, logs.String())
	}
}

// TestADocumentWithBothItsOwnMapAndAPointerServesFromTheListing (#10680): a
// document as a 0.62.0 publisher wrote it, carrying both its own `clusters`
// map and a valid pointer, serves the listing ConfigMap's clusters.
func TestADocumentWithBothItsOwnMapAndAPointerServesFromTheListing(t *testing.T) {
	t.Parallel()
	data, sha := listingGzip(t, map[string]resolvedClusters{"team-a": {At: listingTestResolveAt, Clusters: [][]string{{"us-east1", "listed-a"}}}})
	ref := `{"name":"` + listingTestClusters + `","resolvedAt":"` + listingTestResolveAt + `","sha256":"` + sha + `"}`
	s := wireListingSource(t, wireDocWithOwnMap(ref), data, &lockedBuffer{})
	doc, err := s.load(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	g := &Gateway{log: slog.New(slog.DiscardHandler), resolvedScope: s}
	listing, known, listed := g.resolvedClusters(doc)
	if !known || !listed || strings.Join(clusterNames(listing, "team-a"), ",") != "listed-a" {
		t.Fatalf("listing = %+v (known %v, listed %v), want the listing ConfigMap's listed-a", listing, known, listed)
	}
}

// TestSetScopeClustersArmsTheListingOnlyOnTheConfigMapSource: the setter
// names the listing on the gateway's own reader, and is a no-op before the
// resolved scope is armed or with no name.
func TestSetScopeClustersArmsTheListingOnlyOnTheConfigMapSource(t *testing.T) {
	t.Parallel()
	g := &Gateway{log: slog.New(slog.DiscardHandler)}
	g.SetScopeClusters(listingTestClusters) // before SetResolvedScope: nothing to arm
	g.SetResolvedScope(k8sfake.NewSimpleClientset(), listingTestNS, listingTestResolved)
	g.SetScopeClusters("")
	if s := g.resolvedScope.(*configMapResolvedScope); s.clustersName != "" {
		t.Fatalf("an empty name armed %q", s.clustersName)
	}
	g.SetScopeClusters(listingTestClusters)
	if s := g.resolvedScope.(*configMapResolvedScope); s.clustersName != listingTestClusters || s.log == nil {
		t.Fatalf("listing name %q (log %v), want %q with the gateway's log", s.clustersName, s.log != nil, listingTestClusters)
	}
}

// TestTheGatewayReadsTheListingThePublisherWrites: the bytes in
// testdata/scope-clusters-listing.json.gz are scope_publisher.encode_listing's
// for a known map (test_scope_publisher.py holds the file to that function),
// so the two languages agree on the format and the digest.
func TestTheGatewayReadsTheListingThePublisherWrites(t *testing.T) {
	t.Parallel()
	data, err := os.ReadFile(filepath.Join("testdata", "scope-clusters-listing.json.gz"))
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(data)
	const want = "ca02274659ccf248b01e7d38a7354f268b92089a235285c66ae1ad6976be3ac3"
	if got := hex.EncodeToString(sum[:]); got != want {
		t.Fatalf("fixture digest %s, want %s: regenerate it with scope_publisher.encode_listing", got, want)
	}
	client := k8sfake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: listingTestNS, Name: listingTestClusters},
		BinaryData: map[string][]byte{scopeClustersDataKey: data},
	})
	s := listingSource(client, &lockedBuffer{})
	listing, known := s.clustersOf(listingDoc(t, listingTestClusters, listingTestResolveAt, want))
	if !known || strings.Join(clusterNames(listing, "team-a"), ",") != "web,api" || len(listing["team-b"].Clusters) != 0 {
		t.Fatalf("listing = %+v (known %v), want team-a web,api and an empty team-b", listing, known)
	}
}

// splitListing is raw, a resolved scope document written with its `clusters`
// map inline, as the publisher writes it from #10680: the map moved to the
// listing ConfigMap (listingTestClusters in ns, gzip JSON) and the document
// pointing there for its run. A document with no map, or an empty one, is
// returned as it is with no listing ConfigMap, as attach_listing writes none.
func splitListing(t *testing.T, ns, raw string) (string, *corev1.ConfigMap) {
	t.Helper()
	var doc map[string]json.RawMessage
	if err := json.Unmarshal([]byte(raw), &doc); err != nil {
		return raw, nil // a document that doesn't read is the test's to give
	}
	clusters, ok := doc["clusters"]
	delete(doc, "clusters")
	var entries map[string]json.RawMessage
	if !ok || json.Unmarshal(clusters, &entries) != nil || len(entries) == 0 {
		out, err := json.Marshal(doc)
		if err != nil {
			t.Fatal(err)
		}
		return string(out), nil
	}
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, err := zw.Write(clusters); err != nil {
		t.Fatal(err)
	}
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(buf.Bytes())
	var resolvedAt string
	_ = json.Unmarshal(doc["resolvedAt"], &resolvedAt)
	ref, err := json.Marshal(map[string]string{"name": listingTestClusters, "resolvedAt": resolvedAt, "sha256": hex.EncodeToString(sum[:])})
	if err != nil {
		t.Fatal(err)
	}
	doc["clustersRef"] = ref
	out, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return string(out), &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: listingTestClusters},
		BinaryData: map[string][]byte{scopeClustersDataKey: buf.Bytes()},
	}
}

// armResolvedScope arms g's resolved scope with raw as the document in
// ConfigMap name in ns, its `clusters` map moved to the listing ConfigMap
// (splitListing) and that ConfigMap named, as an install from #9662 runs.
func armResolvedScope(t *testing.T, g *Gateway, ns, name, raw string) {
	t.Helper()
	doc, listing := splitListing(t, ns, raw)
	objs := []runtime.Object{&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name},
		Data:       map[string]string{resolvedScopeDataKey: doc},
	}}
	if listing != nil {
		objs = append(objs, listing)
	}
	g.SetResolvedScope(k8sfake.NewSimpleClientset(objs...), ns, name)
	g.SetScopeClusters(listingTestClusters)
}
