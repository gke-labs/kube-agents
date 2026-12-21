package gateway

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// teamBindingsText is a bindings' file in the form of the design
// (docs/designs/profile-namespace-bound.md, "Names for the build"): two
// bindings in the order of their names. alice is in both, bob in the second.
const teamBindingsText = `{
  "v": 1,
  "bindings": [
    {
      "name": "team-a",
      "members": [{"backend": "gchat", "user": "Alice@X.com"}],
      "clusters": [
        {"name": "prod", "cluster": {"projectId": "p-a", "location": "us-central1", "clusterName": "c-a"}, "namespaces": ["team-a"]}
      ]
    },
    {
      "name": "team-b",
      "members": [{"backend": "gchat", "user": "alice@x.com"}, {"backend": "slack", "user": "U0BOB"}],
      "clusters": [
        {"name": "prod", "cluster": {"projectId": "p-b", "location": "us-east1", "clusterName": "c-b"}, "namespaces": ["team-b", "shared"]}
      ]
    }
  ]
}`

func teamBindingsPseudonymizer() *Pseudonymizer { return NewPseudonymizer([]byte("salt")) }

// writeTeamBindingsFile writes text as a bindings' file in a new folder.
func writeTeamBindingsFile(t *testing.T, text string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "team-bindings.json")
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func teamBindingNames(bindings []teamBinding) string {
	names := make([]string, 0, len(bindings))
	for _, b := range bindings {
		names = append(names, b.Name)
	}
	return strings.Join(names, ",")
}

func TestLoadTeamBindingsReadsTheBindingsInTheFilesOrder(t *testing.T) {
	bindings, err := loadTeamBindings(writeTeamBindingsFile(t, teamBindingsText), teamBindingsPseudonymizer())
	if err != nil {
		t.Fatal(err)
	}
	if got := teamBindingNames(bindings); got != "team-a,team-b" {
		t.Fatalf("bindings = %s, want team-a,team-b", got)
	}
	b := bindings[1]
	if len(b.Clusters) != 1 || b.Clusters[0].Name != "prod" ||
		b.Clusters[0].Cluster != (teamBindingClusterRef{ProjectID: "p-b", Location: "us-east1", ClusterName: "c-b"}) ||
		strings.Join(b.Clusters[0].Namespaces, ",") != "team-b,shared" {
		t.Errorf("the clusters of team-b = %+v", b.Clusters)
	}
	if len(b.members) != 2 {
		t.Errorf("team-b has %d members, want 2", len(b.members))
	}
}

// A file with an empty list is the file of an install with no binding: it
// loads with no error, it has no binding, and no author finds one.
func TestLoadTeamBindingsReadsAnEmptyListAsNoBinding(t *testing.T) {
	ps := teamBindingsPseudonymizer()
	bindings, err := loadTeamBindings(writeTeamBindingsFile(t, `{"v": 1, "bindings": []}`), ps)
	if err != nil || len(bindings) != 0 {
		t.Fatalf("bindings = %v, err = %v; want no binding and no error", bindings, err)
	}
	alice := TaskRequester{Backend: gchatBackend, Subject: requesterSubject(ps, gchatBackend, "alice@x.com")}
	if got := teamBindingsOf(bindings, []TaskRequester{alice}, false); got != nil {
		t.Errorf("an author finds %s in a file with no binding", teamBindingNames(got))
	}
}

// Each of these gives an error and no bindings: the caller then gives no
// namespace target (the design's state "The gateway cannot read or parse the
// file").
func TestLoadTeamBindingsGivesNoBindingsForAFileItCannotReadOrParse(t *testing.T) {
	const cluster = `{"name": "prod", "cluster": {"projectId": "p", "location": "l", "clusterName": "c"}, "namespaces": ["team-a"]}`
	const member = `{"backend": "gchat", "user": "alice@x.com"}`
	binding := func(members, clusters string) string {
		return `{"v": 1, "bindings": [{"name": "team-a", "members": [` + members + `], "clusters": [` + clusters + `]}]}`
	}
	// The control: the parts of the cases below make a file that loads, so
	// each case fails for the one thing that it changes.
	if bindings, err := loadTeamBindings(writeTeamBindingsFile(t, binding(member, cluster)), teamBindingsPseudonymizer()); err != nil || len(bindings) != 1 {
		t.Fatalf("the control file: %d bindings, err = %v", len(bindings), err)
	}
	for name, text := range map[string]string{
		"not JSON":                       `{"v": 1, "bindings": [`,
		"no list of bindings":            `{"v": 1}`,
		"a null list of bindings":        `{"v": 1, "bindings": null}`,
		"a cluster with no location":     binding(member, `{"name": "prod", "cluster": {"projectId": "p", "clusterName": "c"}, "namespaces": ["team-a"]}`),
		"a cluster with no cluster name": binding(member, `{"name": "prod", "cluster": {"projectId": "p", "location": "l"}, "namespaces": ["team-a"]}`),
		"a list, not an object":          `[]`,
		"text after the object":          `{"v": 1, "bindings": []} {}`,
		"no version":                     `{"bindings": []}`,
		"a null version":                 `{"v": null, "bindings": []}`,
		"a newer version":                `{"v": 2, "bindings": []}`,
		"a version that is no integer":   `{"v": "1", "bindings": []}`,
		"a key the design does not have": `{"v": 1, "bindings": [], "narrow": true}`,
		"a binding key it does not have": `{"v": 1, "bindings": [{"name": "team-a", "members": [` + member + `], "clusters": [` + cluster + `], "tier": "read"}]}`,
		"a member key it does not have":  binding(`{"backend": "gchat", "user": "alice@x.com", "tier": "read"}`, cluster),
		"a binding with no name":         `{"v": 1, "bindings": [{"name": " ", "members": [` + member + `], "clusters": [` + cluster + `]}]}`,
		"no members":                     binding(``, cluster),
		"a backend no member can name":   binding(`{"backend": "console", "user": "alice@x.com"}`, cluster),
		"a member with no user":          binding(`{"backend": "gchat", "user": " "}`, cluster),
		"no clusters":                    binding(member, ``),
		"a cluster with no name":         binding(member, `{"name": "", "cluster": {"projectId": "p", "location": "l", "clusterName": "c"}, "namespaces": ["team-a"]}`),
		"a cluster with no project":      binding(member, `{"name": "prod", "cluster": {"location": "l", "clusterName": "c"}, "namespaces": ["team-a"]}`),
		"no namespaces":                  binding(member, `{"name": "prod", "cluster": {"projectId": "p", "location": "l", "clusterName": "c"}, "namespaces": []}`),
		"an empty namespace":             binding(member, `{"name": "prod", "cluster": {"projectId": "p", "location": "l", "clusterName": "c"}, "namespaces": ["team-a", ""]}`),
	} {
		t.Run(name, func(t *testing.T) {
			bindings, err := loadTeamBindings(writeTeamBindingsFile(t, text), teamBindingsPseudonymizer())
			if err == nil || bindings != nil {
				t.Fatalf("bindings = %v, err = %v; want an error and no bindings", bindings, err)
			}
		})
	}
}

func TestLoadTeamBindingsNamesTheCauseOfNoFile(t *testing.T) {
	ps := teamBindingsPseudonymizer()
	if _, err := loadTeamBindings(filepath.Join(t.TempDir(), "absent.json"), ps); !errors.Is(err, errNoTeamBindingsFile) {
		t.Errorf("a file that isn't there: err = %v, want errNoTeamBindingsFile", err)
	}
	if _, err := loadTeamBindings(writeTeamBindingsFile(t, `{"v": 2, "bindings": [{"form": "new"}]}`), ps); !errors.Is(err, errTeamBindingsVersion) {
		t.Errorf("a newer version with another form: err = %v, want errTeamBindingsVersion", err)
	}
	if _, err := loadTeamBindings(t.TempDir(), ps); err == nil || errors.Is(err, errNoTeamBindingsFile) {
		t.Errorf("a folder in the place of the file: err = %v, want a read error", err)
	}
}

// A file at the size limit is read; one byte more is not. The padding is
// spaces after the object, which JSON permits.
func TestLoadTeamBindingsHoldsTheFileToItsSizeLimit(t *testing.T) {
	ps := teamBindingsPseudonymizer()
	atLimit := teamBindingsText + strings.Repeat(" ", teamBindingsMaxBytes-len(teamBindingsText))
	if bindings, err := loadTeamBindings(writeTeamBindingsFile(t, atLimit), ps); err != nil || len(bindings) != 2 {
		t.Fatalf("a file at the limit: %d bindings, err = %v", len(bindings), err)
	}
	if bindings, err := loadTeamBindings(writeTeamBindingsFile(t, atLimit+" "), ps); !errors.Is(err, errTeamBindingsTooLarge) || bindings != nil {
		t.Fatalf("a file one byte over the limit: bindings = %v, err = %v", bindings, err)
	}
}

func TestTeamBindingsOfTakesTheBindingsThatListEachAuthor(t *testing.T) {
	ps := teamBindingsPseudonymizer()
	bindings, err := parseTeamBindings([]byte(teamBindingsText), ps)
	if err != nil {
		t.Fatal(err)
	}
	requester := func(backend, id string) TaskRequester {
		return TaskRequester{Backend: backend, Subject: requesterSubject(ps, backend, id)}
	}
	alice, bob, carol := requester(gchatBackend, "alice@x.com"), requester(slackBackend, "U0BOB"), requester(gchatBackend, "carol@x.com")
	for _, c := range []struct {
		name    string
		authors []TaskRequester
		want    string
	}{
		{"one author in two bindings gets both, in the file's order", []TaskRequester{alice}, "team-a,team-b"},
		{"one author in one binding", []TaskRequester{bob}, "team-b"},
		{"two authors get only the binding that lists both", []TaskRequester{alice, bob}, "team-b"},
		{"the order of the authors changes nothing", []TaskRequester{bob, alice}, "team-b"},
		{"an author in no binding", []TaskRequester{carol}, ""},
		{"one author in no binding takes each binding away", []TaskRequester{alice, carol}, ""},
		{"no author", nil, ""},
		{"an author with no identity", []TaskRequester{{Backend: gchatBackend}}, ""},
		{"an author with no identity beside a member", []TaskRequester{alice, {Backend: gchatBackend}}, ""},
		{"the same id on another backend is another person", []TaskRequester{requester(slackBackend, "alice@x.com")}, ""},
		{"the console's shared principal", []TaskRequester{requester(consoleBackend, "alice@x.com")}, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := teamBindingNames(teamBindingsOf(bindings, c.authors, false)); got != c.want {
				t.Errorf("bindings = %q, want %q", got, c.want)
			}
		})
	}
	if got := teamBindingsOf(nil, []TaskRequester{alice}, false); got != nil {
		t.Errorf("with no bindings: %v", got)
	}
	// An author list that overflowed matches no binding, also when each
	// author that is on it is a member.
	if got := teamBindingsOf(bindings, []TaskRequester{alice}, true); got != nil {
		t.Errorf("with an author list that overflowed: %s", teamBindingNames(got))
	}
	// The method itself is false for no author, so a later caller of it
	// cannot read "no author" as "each author".
	if bindings[0].listsEach(nil) {
		t.Error("a binding lists each author of an empty list")
	}
}

// An id matches whole and, outside Google Chat, in its own letter case: a
// part of a member's id, a longer id and another letter case on Slack or
// Discord are another person. A space before or after the id in the file
// changes nothing, as for a member of a tier.
func TestTeamBindingsOfMatchesAnIdWholeAndInItsLetterCase(t *testing.T) {
	ps := teamBindingsPseudonymizer()
	binding, err := teamBindingOf(teamBindingDocument{
		Name: "team-a",
		Members: []teamBindingMember{
			{Backend: slackBackend, User: " U0BOB "},
			{Backend: discordBackend, User: "AbC123"},
			{Backend: gchatBackend, User: " Alice@X.com "},
		},
		Clusters: []teamBindingCluster{{
			Name: "prod", Cluster: teamBindingClusterRef{ProjectID: "p", Location: "l", ClusterName: "c"}, Namespaces: []string{"team-a"},
		}},
	}, ps)
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		backend, id string
		want        bool
	}{
		{slackBackend, "U0BOB", true},
		{slackBackend, "u0bob", false},
		{slackBackend, "U0BO", false},
		{slackBackend, "U0BOBX", false},
		{discordBackend, "AbC123", true},
		{discordBackend, "abc123", false},
		{discordBackend, "AbC12", false},
		{gchatBackend, "alice@x.com", true},
		{gchatBackend, "ALICE@X.COM", true},
		{gchatBackend, "alice@x.co", false},
	} {
		turn := TaskRequester{Backend: c.backend, Subject: requesterSubject(ps, c.backend, c.id)}
		if got := len(teamBindingsOf([]teamBinding{binding}, []TaskRequester{turn}, false)) == 1; got != c.want {
			t.Errorf("%s %q: matched = %v, want %v", c.backend, c.id, got, c.want)
		}
	}
}

// The comment of parseTeamBindings names two forms that pass as encoding/json
// reads them. This test holds the comment to the code: a key in another
// letter case is read, and of two equal keys the last counts, also for the
// version.
func TestParseTeamBindingsReadsKeysAsEncodingJSONDoes(t *testing.T) {
	ps := teamBindingsPseudonymizer()
	const rest = `"bindings": [{"NAME": "team-a", "Members": [{"backend": "gchat", "user": "alice@x.com"}], "clusters": [{"name": "prod", "cluster": {"projectId": "p", "location": "l", "clusterName": "c"}, "namespaces": ["team-a"]}]}]`
	if bindings, err := parseTeamBindings([]byte(`{"V": 1, `+rest+`}`), ps); err != nil || teamBindingNames(bindings) != "team-a" {
		t.Errorf("keys in another letter case: bindings = %s, err = %v", teamBindingNames(bindings), err)
	}
	if bindings, err := parseTeamBindings([]byte(`{"v": 2, "v": 1, `+rest+`}`), ps); err != nil || len(bindings) != 1 {
		t.Errorf("two versions, the last one known: %d bindings, err = %v", len(bindings), err)
	}
	if _, err := parseTeamBindings([]byte(`{"v": 1, "v": 2, `+rest+`}`), ps); !errors.Is(err, errTeamBindingsVersion) {
		t.Errorf("two versions, the last one not known: err = %v, want errTeamBindingsVersion", err)
	}
}

// A person of a binding is found by the requester of their turn, as a member
// of a tier is. For each backend that a member can name, the binding has the
// key that the person's turn has (a Google Chat email case-blind, a door
// caller for an a2a-google email and for an a2a-entra object id, a Teams
// object id case-blind, the id as it is on Slack and Discord), and that key
// is the key that buildTierMembers gives the same person.
func TestTeamBindingMembersAreKeyedAsTierMembers(t *testing.T) {
	ps := teamBindingsPseudonymizer()
	users := map[string]string{
		gchatBackend:     "Alice@X.com",
		slackBackend:     "U0ALICE",
		teamsBackend:     strings.ToUpper(entraTestObjectID),
		discordBackend:   "123456789",
		a2aGoogleBackend: "alice@x.com",
		a2aEntraBackend:  entraTestObjectID,
	}
	turns := map[string]string{
		gchatBackend:     "alice@x.com",
		slackBackend:     "U0ALICE",
		teamsBackend:     entraTestObjectID,
		discordBackend:   "123456789",
		a2aGoogleBackend: a2aGoogleCaller("alice@x.com"),
		a2aEntraBackend:  a2aEntraCaller(entraTestObjectID),
	}
	for _, backend := range teamBindingBackends {
		user, ok := users[backend]
		if !ok {
			t.Fatalf("no test user for the member backend %s", backend)
		}
		turn := TaskRequester{Backend: backend, Subject: requesterSubject(ps, backend, turns[backend])}
		binding, err := teamBindingOf(teamBindingDocument{
			Name:    "team-a",
			Members: []teamBindingMember{{Backend: backend, User: user}},
			Clusters: []teamBindingCluster{{
				Name: "prod", Cluster: teamBindingClusterRef{ProjectID: "p", Location: "l", ClusterName: "c"}, Namespaces: []string{"team-a"},
			}},
		}, ps)
		if err != nil {
			t.Fatalf("%s: %v", backend, err)
		}
		tier := buildTierMembers([]TierMember{{Backend: backend, User: user, Tier: "oncall"}}, ps, "")
		if len(tier) != 1 || len(binding.members) != 1 {
			t.Fatalf("%s: %d tier keys and %d binding keys, want 1 and 1", backend, len(tier), len(binding.members))
		}
		if _, ok := tier[turn]; !ok {
			t.Errorf("%s: the tier member does not have the key of the person's turn", backend)
		}
		if got := teamBindingNames(teamBindingsOf([]teamBinding{binding}, []TaskRequester{turn}, false)); got != "team-a" {
			t.Errorf("%s: the turn of the member finds %q, want team-a", backend, got)
		}
	}
}
