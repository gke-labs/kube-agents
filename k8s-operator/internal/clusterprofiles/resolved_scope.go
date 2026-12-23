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

package clusterprofiles

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha1" // #nosec G505 -- Legacy cluster_agent_profile.py profile_name compatibility for dedup snapshot migration, non-cryptographic
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"slices"
	"sort"
	"strings"
	"time"
)

// Validation constants mirrored from a2a/gateway/resolved_scope.go and
// agents/platform/scripts/scope_publisher.py. Cross-module parity tests pin
// these values and every verdict rule against a2a/gateway.
const (
	// ScopeProfilePrefix begins every synthetic Profile key derived by
	// ScopeProfileName for a cluster discovered from the scope ConfigMaps.
	ScopeProfilePrefix = "scope-"

	resolvedScopeVersion       = 1
	resolvedScopeStateOK       = "ok"
	resolvedOutcomeOK          = "ok"
	resolvedOutcomeUnreachable = "unreachable"
	resolvedOutcomeOverCap     = "over-cap"
	scopeClustersMaxBytes      = 16 << 20
	publisherInterval          = 15 * time.Minute
	publisherListBudget        = 300 * time.Second
	publisherProjectsPerBudget = 100
	defaultScopeMaxProjects    = 100
	memberHashPrefix           = "sha256:"
	resolvedScopeClockSkew     = time.Minute
	resolvedListingTimeFormat  = "2006-01-02T15:04:05Z"

	maxScopeProfileNameLen = 63
	scopeProfileHashLen    = 8
)

var (
	nonProfileCharPattern = regexp.MustCompile(`[^a-z0-9-]+`)
	multiDashPattern      = regexp.MustCompile(`-{2,}`)
)

// ScopeProfileName derives a deterministic, filesystem-safe Profile key for a
// cluster discovered from the scope ConfigMaps. It starts with
// ScopeProfilePrefix, stays within 63 lowercase ASCII characters matching
// [a-z0-9-], and carries a 32-bit (8-hex-char) SHA-256 suffix over the
// NUL-delimited (project, location, cluster) triple so distinct triples whose
// sanitized names look alike (e.g. "a-b"/"c" vs "a"/"b-c") stay distinct on
// key and dedup snapshot filename. It never equals "direct" or NoProfile ("-").
func ScopeProfileName(id Identity) string {
	raw := strings.ToLower(id.Project + "-" + id.Cluster + "-" + id.Location)
	sanitized := strings.Trim(multiDashPattern.ReplaceAllString(nonProfileCharPattern.ReplaceAllString(raw, "-"), "-"), "-")
	sum := sha256.Sum256([]byte(id.Project + "\x00" + id.Location + "\x00" + id.Cluster))
	suffix := hex.EncodeToString(sum[:])[:scopeProfileHashLen]
	maxStem := maxScopeProfileNameLen - len(ScopeProfilePrefix) - 1 - len(suffix)
	if len(sanitized) > maxStem {
		sanitized = strings.TrimRight(sanitized[:maxStem], "-")
	}
	if sanitized == "" {
		return ScopeProfilePrefix + suffix
	}
	return ScopeProfilePrefix + sanitized + "-" + suffix
}

// LegacyProfileName computes the Hermes Cluster Agent profile directory name
// that agents/platform/scripts/cluster_agent_profile.py:profile_name derives
// for id. Used only to seed a newly scope-named cluster's dedup cache from its
// pre-retirement snapshot file when Hermes profiles are removed.
func LegacyProfileName(id Identity) string {
	raw := strings.ToLower("cluster-" + id.Project + "-" + id.Cluster + "-" + id.Location)
	name := strings.Trim(multiDashPattern.ReplaceAllString(nonProfileCharPattern.ReplaceAllString(raw, "-"), "-"), "-")
	if len(name) > maxScopeProfileNameLen {
		sum := sha1.Sum([]byte(name)) // #nosec G401 -- Matches cluster_agent_profile.py profile_name for legacy snapshot lookup, non-cryptographic
		digest := hex.EncodeToString(sum[:])[:scopeProfileHashLen]
		name = name[:maxScopeProfileNameLen-9] + "-" + digest
	}
	return name
}

// ScopeFiles names the three mounted scope ConfigMap files that the operator
// and scope publisher produce: scope.json (<agent>-config),
// resolved-scope.json (<agent>-resolved-scope), and scope-clusters.json.gz
// (<agent>-scope-clusters), plus the install's management project ID.
type ScopeFiles struct {
	ScopeFile         string
	ResolvedScopeFile string
	ScopeClustersFile string
	ManagementProject string
	// Now is the clock for freshness checks; nil uses time.Now.
	Now func() time.Time
	// maxListingBytes overrides scopeClustersMaxBytes in boundary tests; 0
	// uses scopeClustersMaxBytes.
	maxListingBytes int
}

// ScopeRevision identifies one version of the mounted scope ConfigMaps for
// downstream caches (#3658 comment 2, part 4b). ScopeSHA256 hashes the raw
// scope.json bytes so changes to explicit projects or exclusions alter the
// revision even when resolved-scope.json carries no rows for them;
// ClustersSHA256 carries the verified scope-clusters.json.gz SHA-256 once the
// listing matches clustersRef, so a lagged or modified listing never shares a
// revision with a verified snapshot.
type ScopeRevision struct {
	MemberHash     string
	ResolvedAt     string
	ScopeSHA256    string
	ClustersSHA256 string
}

// ScopeReader supplies validated scope snapshots for operator-side watchers
// (#3658 comment 2, part 4b). A future fleet read cache wraps this interface
// keyed on ScopeSnapshot.Revision without changing callers. Per-cluster
// Facts(cluster) joins when a consumer or memory store needs it.
type ScopeReader interface {
	Read(ctx context.Context) ScopeSnapshot
}

// FileScopeReader reads validated scope snapshots from mounted ConfigMap files.
type FileScopeReader struct {
	Files ScopeFiles
}

// NewFileScopeReader returns a ScopeReader backed by the mounted ConfigMap files.
func NewFileScopeReader(files ScopeFiles) *FileScopeReader {
	return &FileScopeReader{Files: files}
}

// Read returns a validated ScopeSnapshot, failing safe if ctx is already canceled.
func (r *FileScopeReader) Read(ctx context.Context) ScopeSnapshot {
	if ctx != nil && ctx.Err() != nil {
		return ScopeSnapshot{DegradedReason: fmt.Sprintf("scope read canceled: %v", ctx.Err())}
	}
	if r == nil {
		return ScopeSnapshot{DegradedReason: "scope reader is nil"}
	}
	return ReadScopeSnapshot(r.Files)
}

// ScopeSnapshot is one validated read of the three mounted scope files.
//
// When Usable is true, Clusters holds every cluster admitted by scope.json,
// resolved-scope.json, and scope-clusters.json.gz in sorted (project,
// location, cluster) order. When Usable is false (a file is absent, unreadable,
// malformed, stale, wrong version or state, memberHash-mismatched, missing
// clustersRef, digest-mismatched, or over the inflate bound), Clusters is nil
// and DegradedReason says why: callers must retain running non-excluded watches
// and admit no new clusters from the snapshot.
//
// ScopeReadable is true whenever scope.json itself parsed cleanly, even when
// Usable is false, so IsExcluded and ShouldDrop still stop clusters newly
// excluded in scope.json immediately while resolved-scope.json re-publishes.
// Revision.ScopeSHA256 is populated whenever ScopeReadable is true; State,
// Revision.MemberHash, and Revision.ResolvedAt are populated whenever
// resolved-scope.json parses cleanly (even if state != "ok", stale, or
// memberHash-mismatched) so reporting consumers can surface stale/too-large
// status while fail-closed watchers stay closed.
type ScopeSnapshot struct {
	Clusters                []ProfileIdentity
	Usable                  bool
	ScopeReadable           bool
	State                   string
	Revision                ScopeRevision
	DegradedReason          string
	MalformedExcludeGlobs   []string
	MalformedExcludeGlobErr error
	MalformedGlobRefused    []ProfileIdentity

	decl                 *scopeDeclaration
	excludes             compiledProjectExcludes
	management           string
	now                  time.Time
	bound                time.Duration
	index                *resolvedIndex
	listing              map[string]scopeProjectListing
	admittedSet          map[string]bool
	excludedByName       map[string][]Identity
	hasFailedContainers  bool
	hasOverCapContainers bool
	hasUnresolvedCarried bool
}

type scopeProjectListing struct {
	entry    resolvedClusters
	clusters map[string]bool
	whole    bool
}

type compiledProjectExcludes struct {
	exact    map[string]bool
	regexps  []*regexp.Regexp
	firstErr error
	badPats  []string
}

func compileProjectExcludes(patterns []string) compiledProjectExcludes {
	c := compiledProjectExcludes{
		exact:   make(map[string]bool, len(patterns)),
		regexps: make([]*regexp.Regexp, 0, len(patterns)),
	}
	for _, pattern := range patterns {
		c.exact[pattern] = true
		re, err := regexp.Compile(fnmatchRegexp(pattern))
		if err != nil {
			if c.firstErr == nil {
				c.firstErr = fmt.Errorf("exclude.projects entry %q: %w", pattern, err)
			}
			c.badPats = append(c.badPats, pattern)
			continue
		}
		c.regexps = append(c.regexps, re)
	}
	return c
}

// matches evaluates project against all valid compiled patterns so one
// malformed glob never disables valid patterns that follow it. If any valid
// pattern matches, it returns (true, nil); otherwise if any pattern failed to
// compile, it returns (false, firstErr) so admission checks can fail closed.
func (c compiledProjectExcludes) matches(project string) (bool, error) {
	if isProjectNumber(project) {
		return c.exact[project], nil
	}
	for _, re := range c.regexps {
		if re.MatchString(project) {
			return true, nil
		}
	}
	if c.firstErr != nil {
		return false, c.firstErr
	}
	return false, nil
}

// scopeDeclaration mirrors a2a/gateway/profiles.go's scopeDeclaration for
// scope.json (renderScopeJSON in the operator).
type scopeDeclaration struct {
	Present        bool     `json:"present"`
	Projects       []string `json:"projects"`
	Folders        []string `json:"folders"`
	Organizations  []string `json:"organizations"`
	SharedVpcHosts []string `json:"sharedVpcHosts"`
	MetricsScopes  []string `json:"metricsScopes"`
	MaxProjects    *int     `json:"maxProjects"`
	Exclude        struct {
		Projects []string `json:"projects"`
		Clusters []struct {
			ProjectID   string `json:"projectId"`
			Location    string `json:"location"`
			ClusterName string `json:"clusterName"`
		} `json:"clusters"`
	} `json:"exclude"`
}

// resolvedScope mirrors a2a/gateway/resolved_scope.go's resolvedScope. Inline
// `clusters` is intentionally ignored (#10680): listings are read exclusively
// from ScopeClustersFile after verifying clustersRef.
type resolvedScope struct {
	V                        int                 `json:"v"`
	ResolvedAt               string              `json:"resolvedAt"`
	MemberHash               string              `json:"memberHash"`
	State                    string              `json:"state"`
	ExcludedProjects         []string            `json:"excludedProjects"`
	Projects                 []resolvedRow       `json:"projects"`
	Containers               []resolvedContainer `json:"containers,omitempty"`
	Carried                  json.RawMessage     `json:"carried,omitempty"`
	ClustersRef              json.RawMessage     `json:"clustersRef,omitempty"`
	ClustersListingOverflow  json.RawMessage     `json:"clustersListingOverflow,omitempty"`
	ClustersListingUnwritten json.RawMessage     `json:"clustersListingUnwritten,omitempty"`
}

type resolvedContainer struct {
	ID       string `json:"id"`
	Outcome  string `json:"outcome"`
	Projects int    `json:"projects"`
}

type resolvedRow struct {
	ID          string   `json:"id"`
	Via         []string `json:"via"`
	Outcome     string   `json:"outcome"`
	ConfirmedAt string   `json:"confirmedAt"`
}

type resolvedClusters struct {
	At               string     `json:"at"`
	Clusters         [][]string `json:"clusters"`
	Complete         bool       `json:"complete,omitempty"`
	MissingLocations []string   `json:"missingLocations,omitempty"`
}

type scopeVerdictKind int

const (
	scopeAdmitted scopeVerdictKind = iota
	scopeExcluded
	scopeOutOfScope
	scopeUnresolved
	scopeUnconfirmed
)

type scopeVerdictError struct {
	kind   scopeVerdictKind
	reason string
}

func (e scopeVerdictError) Error() string { return e.reason }

// ReadScopeSnapshot reads and validates the three mounted scope ConfigMap files
// using a2a/gateway's rules. It never returns an error; every failure mode
// yields a fail-safe snapshot with Usable=false and a descriptive
// DegradedReason.
func ReadScopeSnapshot(files ScopeFiles) ScopeSnapshot {
	nowFn := files.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	now := nowFn()

	decl, scopeSHA, err := loadScopeDeclaration(files.ScopeFile)
	if err != nil {
		return ScopeSnapshot{DegradedReason: fmt.Sprintf("scope file: %v", err)}
	}
	excludes := compileProjectExcludes(decl.Exclude.Projects)
	bound := resolvedScopeBound(scopeMaxProjects(decl))
	excludedByName := make(map[string][]Identity, len(decl.Exclude.Clusters))
	for _, c := range decl.Exclude.Clusters {
		if c.ClusterName != "" {
			id := Identity{Project: c.ProjectID, Location: c.Location, Cluster: c.ClusterName}
			excludedByName[c.ClusterName] = append(excludedByName[c.ClusterName], id)
		}
	}
	snap := ScopeSnapshot{
		ScopeReadable:           true,
		Revision:                ScopeRevision{ScopeSHA256: scopeSHA},
		MalformedExcludeGlobs:   excludes.badPats,
		MalformedExcludeGlobErr: excludes.firstErr,
		decl:                    decl,
		excludes:                excludes,
		management:              files.ManagementProject,
		now:                     now,
		bound:                   bound,
		excludedByName:          excludedByName,
	}

	doc, err := loadResolvedScopeFile(files.ResolvedScopeFile)
	if err != nil {
		snap.DegradedReason = fmt.Sprintf("resolved scope file: %v", err)
		return snap
	}
	snap.State = doc.State
	snap.Revision.MemberHash = doc.MemberHash
	snap.Revision.ResolvedAt = doc.ResolvedAt
	if doc.V != resolvedScopeVersion {
		snap.DegradedReason = fmt.Sprintf("resolved scope version is %d, want %d", doc.V, resolvedScopeVersion)
		return snap
	}
	if doc.State != resolvedScopeStateOK {
		snap.DegradedReason = fmt.Sprintf("resolved scope state is %q, want %q", doc.State, resolvedScopeStateOK)
		return snap
	}
	if wantHash := memberHash(decl); doc.MemberHash != wantHash {
		snap.DegradedReason = "resolved scope memberHash does not match scope.json"
		return snap
	}
	if !freshWithin(doc.ResolvedAt, now, bound) {
		snap.DegradedReason = fmt.Sprintf("resolved scope resolvedAt %q is stale or ahead of clock (bound %s)", doc.ResolvedAt, bound)
		return snap
	}

	var ref struct {
		Name       string `json:"name"`
		ResolvedAt string `json:"resolvedAt"`
		SHA256     string `json:"sha256"`
	}
	// Missing clustersRef (including an empty clusters map, overflow, or
	// unwritten listing) is treated as unusable so running watches are retained
	// fail-safe, matching a2a/gateway/resolved_scope.go.
	if len(doc.ClustersRef) == 0 {
		snap.DegradedReason = describeMissingClustersRef(doc)
		return snap
	}
	if err := json.Unmarshal(doc.ClustersRef, &ref); err != nil || ref.Name == "" || ref.ResolvedAt != doc.ResolvedAt || ref.SHA256 == "" {
		snap.DegradedReason = "resolved scope clustersRef is malformed or does not match resolvedAt"
		return snap
	}

	maxBytes := files.maxListingBytes
	if maxBytes <= 0 {
		maxBytes = scopeClustersMaxBytes
	}
	rawListing, err := readVerifiedScopeClustersFile(files.ScopeClustersFile, ref.SHA256, maxBytes)
	if err != nil {
		snap.DegradedReason = fmt.Sprintf("scope clusters file: %v", err)
		return snap
	}
	var entries map[string]json.RawMessage
	if err := json.Unmarshal(rawListing, &entries); err != nil || entries == nil {
		snap.DegradedReason = "scope clusters file does not decode to a JSON map"
		return snap
	}

	idx := newResolvedIndex(doc, decl)
	snap.Usable = true
	snap.Revision.ClustersSHA256 = ref.SHA256
	snap.index = idx
	snap.listing = make(map[string]scopeProjectListing, len(entries))
	snap.admittedSet = make(map[string]bool)
	for _, c := range doc.Containers {
		switch c.Outcome {
		case resolvedOutcomeOK:
		case resolvedOutcomeOverCap:
			snap.hasOverCapContainers = true
		default:
			snap.hasFailedContainers = true
		}
	}
	if len(doc.Carried) > 0 && string(doc.Carried) != "null" {
		var carried []struct {
			ID      string `json:"id"`
			Outcome string `json:"outcome"`
		}
		if json.Unmarshal(doc.Carried, &carried) == nil {
			for _, item := range carried {
				// Match scope_publisher.py's settled rule: any carried member
				// with outcome "unreachable" OR an all-digit unnamed project
				// number (regardless of outcome, e.g. denied/api-disabled)
				// leaves the pass unsettled so missing rows are retained.
				if item.Outcome == resolvedOutcomeUnreachable || isProjectNumber(item.ID) {
					snap.hasUnresolvedCarried = true
					break
				}
			}
		}
	}

	projects := make([]string, 0, len(entries))
	for p := range entries {
		projects = append(projects, p)
	}
	sort.Strings(projects)

	var admitted []Identity
	var malformedRefused []Identity
	for _, project := range projects {
		entry, ok := resolvedClustersEntry(entries[project])
		if !ok {
			continue
		}
		if !brokerSegment.MatchString(project) {
			continue
		}
		pl := scopeProjectListing{
			entry:    entry,
			clusters: make(map[string]bool, len(entry.Clusters)),
			whole:    true,
		}
		var projectAdmitted []Identity
		for _, pair := range entry.Clusters {
			if len(pair) != 2 || !brokerSegment.MatchString(pair[0]) || !brokerSegment.MatchString(pair[1]) {
				pl.whole = false
				continue
			}
			id := Identity{Project: project, Location: pair[0], Cluster: pair[1]}
			if excluded, _ := snap.IsExcluded(id); excluded {
				snap.excludedByName[id.Cluster] = append(snap.excludedByName[id.Cluster], id)
				continue
			}
			pl.clusters[id.String()] = true
			if err := scopeAdmitsTargetWith(decl, excludes, files.ManagementProject, idx, now, id); err == nil {
				projectAdmitted = append(projectAdmitted, id)
			} else if excludes.firstErr != nil && (files.ManagementProject == "" || id.Project != files.ManagementProject) {
				var ve scopeVerdictError
				if errors.As(err, &ve) && ve.kind == scopeUnconfirmed {
					malformedRefused = append(malformedRefused, id)
				}
			}
		}
		snap.listing[project] = pl
		admitted = append(admitted, projectAdmitted...)
	}

	sortIdentities := func(list []Identity) []Identity {
		sort.Slice(list, func(i, j int) bool {
			if list[i].Project != list[j].Project {
				return list[i].Project < list[j].Project
			}
			if list[i].Location != list[j].Location {
				return list[i].Location < list[j].Location
			}
			return list[i].Cluster < list[j].Cluster
		})
		return slices.Compact(list)
	}
	admitted = sortIdentities(admitted)
	if len(admitted) > 0 {
		snap.Clusters = make([]ProfileIdentity, 0, len(admitted))
		for _, id := range admitted {
			snap.admittedSet[id.String()] = true
			snap.Clusters = append(snap.Clusters, ProfileIdentity{
				Profile:  ScopeProfileName(id),
				Identity: id,
			})
		}
	}
	malformedRefused = sortIdentities(malformedRefused)
	if len(malformedRefused) > 0 {
		snap.MalformedGlobRefused = make([]ProfileIdentity, 0, len(malformedRefused))
		for _, id := range malformedRefused {
			snap.MalformedGlobRefused = append(snap.MalformedGlobRefused, ProfileIdentity{
				Profile:  ScopeProfileName(id),
				Identity: id,
			})
		}
	}
	return snap
}

// Lists reports whether this snapshot is usable and positively lists and admits
// id from scope-clusters.json.gz.
func (s ScopeSnapshot) Lists(id Identity) bool {
	return s.Usable && s.admittedSet[id.String()]
}

// HasExcludedClusterNamed reports whether scope.json or the verified listing
// contains an excluded cluster named name. When a non-numeric management
// project ID is known, only excluded clusters in that project (or with an
// unspecified project) count as bare-name candidates for the host cluster.
// Used alongside admitted candidates to apply the bare-name ambiguity rule so
// the host is never misidentified or watched twice.
func (s ScopeSnapshot) HasExcludedClusterNamed(name string) bool {
	if !s.ScopeReadable || name == "" {
		return false
	}
	filterProject := ""
	if s.management != "" && !isProjectNumber(s.management) {
		filterProject = s.management
	}
	for _, id := range s.excludedByName[name] {
		if filterProject != "" && id.Project != "" && id.Project != filterProject {
			continue
		}
		return true
	}
	return false
}

// IsExcluded reports whether id is explicitly excluded by scope.json
// (exclude.clusters or exclude.projects, with the management project exempt
// from exclude.projects) or by a usable resolved-scope.json's excludedProjects.
// Valid exclude.projects patterns still match even if another pattern in the
// list failed to compile. It enforces scope.json exclusions even when Usable
// is false (e.g., while the scope publisher is re-running after an
// exclude.projects change).
func (s ScopeSnapshot) IsExcluded(id Identity) (bool, string) {
	if !s.ScopeReadable || s.decl == nil {
		return false, ""
	}
	if clusterExcluded(s.decl, id) {
		return true, "excluded by scope.json exclude.clusters"
	}
	isManagement := s.management != "" && id.Project == s.management
	if !isManagement {
		if excluded, _ := s.excludes.matches(id.Project); excluded {
			return true, "excluded by scope.json exclude.projects"
		}
		if s.Usable && s.index != nil && s.index.excluded[id.Project] {
			return true, "excluded by resolved-scope excludedProjects"
		}
	}
	return false, ""
}

// ProfileAdmissible reports whether a cluster read from --profiles-dir may be
// admitted under the active scope.json. Unlike IsExcluded (which only stops
// confirmed exclusions on already-running watches), ProfileAdmissible also
// fails closed for non-management projects when scope.json contains a
// malformed exclude.projects glob, matching a2a/gateway's refusal semantics.
func (s ScopeSnapshot) ProfileAdmissible(id Identity) (bool, string) {
	if excluded, reason := s.IsExcluded(id); excluded {
		return false, reason
	}
	if !s.ScopeReadable || s.decl == nil {
		return true, ""
	}
	isManagement := s.management != "" && id.Project == s.management
	if !isManagement && s.excludes.firstErr != nil {
		return false, fmt.Sprintf("scope.json has a malformed exclude.projects glob (%v)", s.excludes.firstErr)
	}
	return true, ""
}

// ShouldDrop reports whether a currently-watched cluster id should be stopped
// according to this snapshot. It is fail-safe:
//
//   - An unreadable scope.json never drops anything.
//   - Explicit exclusions (exclude.clusters, exclude.projects, excludedProjects)
//     always drop immediately, even while resolved-scope.json is refreshing.
//   - Any other degraded snapshot (missing, stale, wrong version/state,
//     memberHash mismatch, overflow/unwritten listing, digest mismatch, or over
//     inflate cap) drops nothing.
//   - A project whose row is unreachable or whose confirmedAt is stale, or a
//     missing row when any declared container failed to resolve (containers
//     outcome other than ok/over-cap) or carried an unreachable unnamed member,
//     drops nothing; a project that cleanly left scope (removed from scope.json
//     or resolved rows on a run where every source answered, or outcome
//     denied/api-disabled/over-cap) drops.
//   - An in-scope project drops an absent cluster ONLY when its listing entry
//     is present, Complete (literal true with no missingLocations), structurally
//     whole, and fresh within the resolved scope bound.
func (s ScopeSnapshot) ShouldDrop(id Identity) (bool, string) {
	if !s.ScopeReadable || s.decl == nil {
		return false, ""
	}
	if excluded, reason := s.IsExcluded(id); excluded {
		return true, reason
	}
	if !s.Usable || s.index == nil {
		return false, ""
	}

	err := checkTargetScopeWith(s.decl, s.excludes, s.management, id)
	if err != nil {
		var ve scopeVerdictError
		if !errors.As(err, &ve) {
			return false, ""
		}
		switch ve.kind {
		case scopeExcluded:
			return true, ve.reason
		case scopeOutOfScope:
			return true, ve.reason
		case scopeUnconfirmed:
			// E.g. an unresolved project-number exclusion or malformed glob:
			// never widen (admitting new clusters is refused), and do not drop
			// unrelated running watches across the fleet.
			return false, ""
		case scopeUnresolved:
			row, ok := s.index.rows[id.Project]
			if !ok {
				if s.hasFailedContainers || s.hasUnresolvedCarried {
					return false, ""
				}
				if s.hasOverCapContainers {
					return true, "project is no longer in resolved scope (a declared source is over cap)"
				}
				return true, "project is no longer in resolved scope"
			}
			if row.Outcome == resolvedOutcomeUnreachable {
				return false, ""
			}
			if row.Outcome != resolvedOutcomeOK {
				return true, fmt.Sprintf("project outcome is %q in resolved scope", row.Outcome)
			}
			if !freshWithin(row.ConfirmedAt, s.now, s.bound) {
				return false, ""
			}
		}
	}

	pl, listed := s.listing[id.Project]
	if !listed {
		return false, ""
	}
	if pl.clusters[id.String()] {
		return false, ""
	}
	if !pl.whole || !pl.entry.Complete || !freshWithin(pl.entry.At, s.now, s.bound) {
		return false, ""
	}
	return true, "absent from complete fresh scope-clusters listing"
}

func loadScopeDeclaration(path string) (*scopeDeclaration, string, error) {
	if path == "" {
		return nil, "", errors.New("path is empty")
	}
	raw, err := os.ReadFile(path) // #nosec G304 -- Operator-mounted scope.json path from flag
	if err != nil {
		return nil, "", err
	}
	var decl scopeDeclaration
	if err := json.Unmarshal(raw, &decl); err != nil {
		return nil, "", fmt.Errorf("parse %s: %w", path, err)
	}
	sum := sha256.Sum256(raw)
	return &decl, hex.EncodeToString(sum[:]), nil
}

func loadResolvedScopeFile(path string) (*resolvedScope, error) {
	if path == "" {
		return nil, errors.New("path is empty")
	}
	raw, err := os.ReadFile(path) // #nosec G304 -- Operator-mounted resolved-scope.json path from flag
	if err != nil {
		return nil, err
	}
	if len(bytes.TrimSpace(raw)) == 0 {
		return nil, errors.New("empty resolved scope document")
	}
	var doc resolvedScope
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, fmt.Errorf("parse %s: %w", path, err)
	}
	return &doc, nil
}

func readVerifiedScopeClustersFile(path, wantSHA256 string, maxBytes int) ([]byte, error) {
	if path == "" {
		return nil, errors.New("path is empty")
	}
	raw, err := os.ReadFile(path) // #nosec G304 -- Operator-mounted scope-clusters.json.gz path from flag
	if err != nil {
		return nil, err
	}
	if len(raw) == 0 {
		return nil, errors.New("empty scope clusters file")
	}
	sum := sha256.Sum256(raw)
	if hex.EncodeToString(sum[:]) != wantSHA256 {
		return nil, errors.New("digest mismatch against resolved-scope clustersRef")
	}
	zr, err := gzip.NewReader(bytes.NewReader(raw))
	if err != nil {
		return nil, err
	}
	defer func() { _ = zr.Close() }()
	out, err := io.ReadAll(io.LimitReader(zr, int64(maxBytes)+1))
	if err != nil {
		return nil, err
	}
	if len(out) > maxBytes {
		return nil, errors.New("inflated scope clusters listing exceeds bound")
	}
	return out, nil
}

func describeMissingClustersRef(doc *resolvedScope) string {
	if len(doc.ClustersListingOverflow) > 0 && string(doc.ClustersListingOverflow) != "null" {
		return "resolved scope has no clustersRef (clustersListingOverflow)"
	}
	if len(doc.ClustersListingUnwritten) > 0 && string(doc.ClustersListingUnwritten) != "null" {
		return "resolved scope has no clustersRef (clustersListingUnwritten)"
	}
	return "resolved scope has no clustersRef"
}

// resolvedClustersEntry mirrors a2a/gateway/resolved_scope.go's
// resolvedClustersEntry byte-for-byte in its acceptance and completeness rules.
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
	out.Complete = string(e.Complete) == "true" && len(e.MissingLocations) == 0
	return out, true
}

func jsonString(raw json.RawMessage) (string, bool) {
	var v string
	if len(raw) == 0 || raw[0] != '"' || json.Unmarshal(raw, &v) != nil {
		return "", false
	}
	return v, true
}

func declaresResolution(decl *scopeDeclaration) bool {
	return len(decl.Folders)+len(decl.Organizations)+len(decl.SharedVpcHosts)+len(decl.MetricsScopes) > 0
}

func scopeMaxProjects(decl *scopeDeclaration) int {
	if decl == nil || decl.MaxProjects == nil || *decl.MaxProjects <= 0 {
		return defaultScopeMaxProjects
	}
	return *decl.MaxProjects
}

func resolvedScopeBound(maxProjects int) time.Duration {
	if maxProjects <= 0 {
		maxProjects = defaultScopeMaxProjects
	}
	budgets := (maxProjects + publisherProjectsPerBudget - 1) / publisherProjectsPerBudget
	return 2 * (publisherInterval + time.Duration(budgets)*publisherListBudget)
}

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

func freshWithin(stamp string, now time.Time, bound time.Duration) bool {
	at, err := time.Parse(time.RFC3339, stamp)
	return err == nil && now.Sub(at) <= bound && !at.After(now.Add(resolvedScopeClockSkew))
}

type resolvedIndex struct {
	doc      *resolvedScope
	bound    time.Duration
	current  bool
	rows     map[string]resolvedRow
	excluded map[string]bool
}

func newResolvedIndex(doc *resolvedScope, decl *scopeDeclaration) *resolvedIndex {
	x := &resolvedIndex{doc: doc, bound: resolvedScopeBound(scopeMaxProjects(decl))}
	if doc == nil || doc.V != resolvedScopeVersion {
		return x
	}
	x.current = doc.MemberHash == memberHash(decl)
	x.rows = make(map[string]resolvedRow, len(doc.Projects))
	for _, r := range doc.Projects {
		if _, dup := x.rows[r.ID]; !dup {
			x.rows[r.ID] = r
		}
	}
	x.excluded = make(map[string]bool, len(doc.ExcludedProjects))
	for _, p := range doc.ExcludedProjects {
		x.excluded[p] = true
	}
	return x
}

func (x *resolvedIndex) check(now time.Time, id Identity) error {
	doc := x.doc
	if doc != nil && doc.V == resolvedScopeVersion && doc.State != resolvedScopeStateOK {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: fmt.Sprintf("resolved scope state is %q", doc.State)}
	}
	if doc == nil || doc.V != resolvedScopeVersion || !x.current {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: "resolved scope is stale or mismatched"}
	}
	if !freshWithin(doc.ResolvedAt, now, x.bound) {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: "resolved scope is stale"}
	}
	if x.excluded[id.Project] {
		return scopeVerdictError{kind: scopeExcluded, reason: "excluded by resolved-scope excludedProjects"}
	}
	row, ok := x.rows[id.Project]
	if !ok {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: "project not in resolved scope"}
	}
	if row.Outcome != resolvedOutcomeOK {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: fmt.Sprintf("project outcome is %q", row.Outcome)}
	}
	if !freshWithin(row.ConfirmedAt, now, x.bound) {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: "project confirmation is stale"}
	}
	return nil
}

func clusterExcluded(decl *scopeDeclaration, id Identity) bool {
	if decl == nil {
		return false
	}
	for _, c := range decl.Exclude.Clusters {
		if c.ProjectID == id.Project && c.Location == id.Location && c.ClusterName == id.Cluster {
			return true
		}
	}
	return false
}

// checkTargetScope mirrors a2a/gateway/profiles.go's checkTargetScope for
// cluster targets.
func checkTargetScope(decl *scopeDeclaration, management string, id Identity) error {
	if decl == nil {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: "no scope declaration"}
	}
	return checkTargetScopeWith(decl, compileProjectExcludes(decl.Exclude.Projects), management, id)
}

func checkTargetScopeWith(decl *scopeDeclaration, excludes compiledProjectExcludes, management string, id Identity) error {
	if decl == nil {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: "no scope declaration"}
	}
	isManagement := management != "" && id.Project == management
	numberUnresolved := false
	if !isManagement {
		excluded, err := excludes.matches(id.Project)
		if err != nil {
			return scopeVerdictError{kind: scopeUnconfirmed, reason: err.Error()}
		}
		if excluded {
			return scopeVerdictError{kind: scopeExcluded, reason: "excluded by scope.json exclude.projects"}
		}
		numberUnresolved = !isProjectNumber(id.Project) && slices.ContainsFunc(decl.Exclude.Projects, isProjectNumber)
	}
	if clusterExcluded(decl, id) {
		return scopeVerdictError{kind: scopeExcluded, reason: "excluded by scope.json exclude.clusters"}
	}
	explicit := slices.Contains(decl.Projects, id.Project)
	if numberUnresolved && (!decl.Present || explicit || !declaresResolution(decl)) {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: "unresolved project-number exclusion"}
	}
	if !decl.Present || isManagement {
		return nil
	}
	if explicit {
		return nil
	}
	if declaresResolution(decl) {
		return scopeVerdictError{kind: scopeUnresolved, reason: "requires resolved scope confirmation"}
	}
	return scopeVerdictError{kind: scopeOutOfScope, reason: "project is outside scope.json"}
}

func scopeAdmitsTarget(decl *scopeDeclaration, management string, idx *resolvedIndex, now time.Time, id Identity) error {
	if decl == nil {
		return scopeVerdictError{kind: scopeUnconfirmed, reason: "no scope declaration"}
	}
	return scopeAdmitsTargetWith(decl, compileProjectExcludes(decl.Exclude.Projects), management, idx, now, id)
}

func scopeAdmitsTargetWith(decl *scopeDeclaration, excludes compiledProjectExcludes, management string, idx *resolvedIndex, now time.Time, id Identity) error {
	err := checkTargetScopeWith(decl, excludes, management, id)
	if err == nil {
		return nil
	}
	var ve scopeVerdictError
	if errors.As(err, &ve) && ve.kind == scopeUnresolved && idx != nil {
		return idx.check(now, id)
	}
	return err
}

func projectExcluded(project string, patterns []string) (bool, error) {
	return compileProjectExcludes(patterns).matches(project)
}

func isProjectNumber(project string) bool {
	if project == "" {
		return false
	}
	for _, r := range project {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

// fnmatchRegexp mirrors a2a/gateway/profiles.go's fnmatchRegexp.
func fnmatchRegexp(pattern string) string {
	var b strings.Builder
	b.WriteString("^(?s:")
	runes := []rune(pattern)
	for i := 0; i < len(runes); i++ {
		switch c := runes[i]; c {
		case '*':
			b.WriteString(".*")
			for i+1 < len(runes) && runes[i+1] == '*' {
				i++
			}
		case '?':
			b.WriteString(".")
		case '[':
			j := i + 1
			if j < len(runes) && runes[j] == '!' {
				j++
			}
			if j < len(runes) && runes[j] == ']' {
				j++
			}
			for j < len(runes) && runes[j] != ']' {
				j++
			}
			if j >= len(runes) {
				b.WriteString(`\[`)
				continue
			}
			set := runes[i+1 : j]
			i = j
			switch {
			case len(set) == 0:
				b.WriteString(`[^\x00-\x{10FFFF}]`)
			case len(set) == 1 && set[0] == '!':
				b.WriteString(".")
			default:
				b.WriteString("[")
				k := 0
				if set[0] == '!' {
					b.WriteString("^")
					k = 1
				}
				for ; k < len(set); k++ {
					switch set[k] {
					case '\\', '[', '^':
						b.WriteString(`\`)
					}
					b.WriteRune(set[k])
				}
				b.WriteString("]")
			}
		default:
			b.WriteString(regexp.QuoteMeta(string(c)))
		}
	}
	b.WriteString(")$")
	return b.String()
}
