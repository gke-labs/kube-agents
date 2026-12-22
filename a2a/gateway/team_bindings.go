package gateway

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"slices"
	"strings"
)

// The bindings' file (docs/designs/profile-namespace-bound.md, "The profile
// and the binding"): the operator renders each TeamBinding of the install
// into one JSON file, and the gateway reads it to find the bindings of the
// people whose text reaches a bound profile's task. No route calls the reader
// or the match yet.
const (
	// EnvTeamBindingsFile names the path of the file.
	EnvTeamBindingsFile = "A2A_TEAM_BINDINGS_FILE"
	// teamBindingsVersion is the file version this reader knows. A file with
	// another version reads as no file.
	teamBindingsVersion = 1
	// teamBindingsMaxBytes is the size limit of the file, 1 MiB less 4 KiB:
	// the limit that the operator holds one key of one ConfigMap to.
	teamBindingsMaxBytes = (1 << 20) - (4 << 10)
)

var (
	// errNoTeamBindingsFile is loadTeamBindings' answer when the file isn't
	// there: an operator that renders none into the gateway pod.
	errNoTeamBindingsFile = errors.New("no bindings file")
	// errTeamBindingsVersion is its answer for a file with no version or with
	// a version that this reader does not know.
	errTeamBindingsVersion = errors.New("the bindings file has a version this gateway does not read")
	// errTeamBindingsTooLarge is its answer for a file over the size limit.
	errTeamBindingsTooLarge = errors.New("the bindings file is over its size limit")
)

// teamBindingsDocument is the file: one object with the version and the
// bindings, in the order of their names. Bindings is a pointer so that a
// file with no list, or with a null in its place, is not read as a file with
// no binding.
type teamBindingsDocument struct {
	V        int                    `json:"v"`
	Bindings *[]teamBindingDocument `json:"bindings"`
}

// teamBindingDocument is one binding in the file, with the keys of the
// TeamBinding kind.
type teamBindingDocument struct {
	Name     string               `json:"name"`
	Members  []teamBindingMember  `json:"members"`
	Clusters []teamBindingCluster `json:"clusters"`
}

// teamBindingMember is one person of a binding, in the form of a tier
// member without the tier: a backend and the person's id on it.
type teamBindingMember struct {
	Backend string `json:"backend"`
	User    string `json:"user"`
}

// teamBindingCluster is one cluster of a binding and the team's namespaces
// on it.
type teamBindingCluster struct {
	Name       string                `json:"name"`
	Cluster    teamBindingClusterRef `json:"cluster"`
	Namespaces []string              `json:"namespaces"`
}

// teamBindingClusterRef names a cluster as the install's scope does.
type teamBindingClusterRef struct {
	ProjectID   string `json:"projectId"`
	Location    string `json:"location"`
	ClusterName string `json:"clusterName"`
}

// teamBinding is one binding as the match reads it: its name, its clusters,
// and its members keyed as the requester of a turn is.
type teamBinding struct {
	Name     string
	Clusters []teamBindingCluster
	members  map[TaskRequester]bool
}

// loadTeamBindings reads the bindings' file at path, in the file's order. It
// reads the file on each call, as loadScope reads the scope file, so a change
// of a binding needs no restart. Each failure is an error and no bindings: a
// file that isn't there, one that can't be read, one over the size limit, and
// one that parseTeamBindings refuses. The caller gives no namespace target
// then.
func loadTeamBindings(path string, ps *Pseudonymizer) ([]teamBinding, error) {
	raw, err := readTeamBindingsFile(path)
	if errors.Is(err, errNoTeamBindingsFile) {
		return nil, err
	}
	var bindings []teamBinding
	if err == nil {
		bindings, err = parseTeamBindings(raw, ps)
	}
	if err != nil {
		return nil, fmt.Errorf("bindings file %s: %w", path, err)
	}
	return bindings, nil
}

// readTeamBindingsFile is the bytes of the file at path, or an error for a
// file that isn't there, can't be read or is over the size limit.
func readTeamBindingsFile(path string) ([]byte, error) {
	f, err := os.Open(path) // #nosec G304 -- the bindings' file the operator renders into the pod
	if errors.Is(err, os.ErrNotExist) {
		return nil, errNoTeamBindingsFile
	}
	if err != nil {
		return nil, err
	}
	defer func() { _ = f.Close() }()
	// One byte more than the limit, so that a file over it is seen and not cut.
	raw, err := io.ReadAll(io.LimitReader(f, teamBindingsMaxBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > teamBindingsMaxBytes {
		return nil, errTeamBindingsTooLarge
	}
	return raw, nil
}

// parseTeamBindings reads the text of the bindings' file. The version is read
// first and alone: a file with another version can have another form, and it
// reads as no file. A file of this version must be one object with the
// version and the list of bindings; a key that the design does not have is
// refused at each depth. An empty list is no error: it is the file of an
// install that has no binding, and it gives no bindings. Each binding must be
// whole: a name, a member list in
// which each entry names a backend that a tier member can name (other than
// the console, teamBindingBackends) and a user,
// and a cluster list in which each entry has a name, the three parts of a
// cluster and a namespace list with no empty entry. The operator renders the
// file from objects that the API server validated, so a file of another form
// is a defect or the file of a newer operator, and the answer to both is no
// bindings. Two forms pass as encoding/json reads them: a key in another
// letter case, and a key that is there two times, of which the last counts.
// The reader does not hold a binding to the limits and the name rules of the
// kind; the API server does.
func parseTeamBindings(raw []byte, ps *Pseudonymizer) ([]teamBinding, error) {
	var version struct {
		V *int `json:"v"`
	}
	if err := json.Unmarshal(raw, &version); err != nil {
		return nil, err
	}
	if version.V == nil || *version.V != teamBindingsVersion {
		return nil, errTeamBindingsVersion
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var doc teamBindingsDocument
	if err := dec.Decode(&doc); err != nil {
		return nil, err
	}
	if doc.Bindings == nil {
		return nil, errors.New("no list of bindings")
	}
	out := make([]teamBinding, 0, len(*doc.Bindings))
	for i, b := range *doc.Bindings {
		binding, err := teamBindingOf(b, ps)
		if err != nil {
			return nil, fmt.Errorf("binding %d: %w", i, err)
		}
		out = append(out, binding)
	}
	return out, nil
}

// teamBindingOf checks one binding of the file and keys its members. A person
// is keyed as a member of a tier is (buildTierMembers), so the gateway
// matches a person of a binding as it matches a member of a tier.
func teamBindingOf(b teamBindingDocument, ps *Pseudonymizer) (teamBinding, error) {
	if strings.TrimSpace(b.Name) == "" {
		return teamBinding{}, errors.New("no name")
	}
	if len(b.Members) == 0 {
		return teamBinding{}, fmt.Errorf("%s: no members", b.Name)
	}
	members := make([]TierMember, 0, len(b.Members))
	for _, m := range b.Members {
		if !slices.Contains(teamBindingBackends, m.Backend) {
			return teamBinding{}, fmt.Errorf("%s: a member names backend %q; want one of %s", b.Name, m.Backend, strings.Join(teamBindingBackends, ", "))
		}
		if strings.TrimSpace(m.User) == "" {
			return teamBinding{}, fmt.Errorf("%s: a member on %s has no user", b.Name, m.Backend)
		}
		members = append(members, TierMember{Backend: m.Backend, User: m.User})
	}
	if len(b.Clusters) == 0 {
		return teamBinding{}, fmt.Errorf("%s: no clusters", b.Name)
	}
	for _, c := range b.Clusters {
		if c.Name == "" || c.Cluster.ProjectID == "" || c.Cluster.Location == "" || c.Cluster.ClusterName == "" {
			return teamBinding{}, fmt.Errorf("%s: a cluster has no name or lacks a part of its cluster", b.Name)
		}
		if len(c.Namespaces) == 0 || slices.Contains(c.Namespaces, "") {
			return teamBinding{}, fmt.Errorf("%s: cluster %s has no namespaces or an empty one", b.Name, c.Name)
		}
	}
	keyed := buildTierMembers(members, ps, "")
	out := teamBinding{Name: b.Name, Clusters: b.Clusters, members: make(map[TaskRequester]bool, len(keyed))}
	for requester := range keyed {
		out.members[requester] = true
	}
	return out, nil
}

// teamBindingsOf is the bindings that list each author of a task, in the
// file's order (the design's step 2 of "How a task gets its target"). With
// more than one author, a binding counts only if it lists each of them. No
// author matches no binding, and so does an author with no attested identity:
// no member has an empty subject. unknown says that the author list
// overflowed (delegateAuthors): an author who was left off it could be in no
// binding, so no binding matches then.
func teamBindingsOf(bindings []teamBinding, authors []TaskRequester, unknown bool) []teamBinding {
	if unknown {
		return nil
	}
	var out []teamBinding
	for _, b := range bindings {
		if b.listsEach(authors) {
			out = append(out, b)
		}
	}
	return out
}

// listsEach says whether the binding lists each of authors. It is false for
// no author.
func (b teamBinding) listsEach(authors []TaskRequester) bool {
	if len(authors) == 0 {
		return false
	}
	for _, a := range authors {
		if !b.members[a] {
			return false
		}
	}
	return true
}
