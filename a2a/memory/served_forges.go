package memory

import (
	"bytes"
	"encoding/json"
	"errors"
	"io/fs"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"unicode"
)

// The broker's managed-repository gate admits a key only when its
// "<type>:<host>" prefix is the name and hosts[0] of a forge the broker built
// (credential_proxy._repository_key). An entry typed for a forge the install
// doesn't serve, or naming a host its forge isn't served at, is keyed and
// listed but admits nothing. The operator writes the served set to the
// gitops-state key served_forges (servedForgesJSON in k8s-operator), from the
// same forge configuration the broker is handed, so the gateway counts only
// the keys the gate can match.

const (
	servedForgesStateKey     = "served_forges"
	servedForgePathsStateKey = "served_forge_paths"

	// The broker's provider names (each forge class's `name`) whose
	// allowedPaths read differently from GitLab's (forgeAllowedPrefix).
	giteaRepoType               = "gitea"
	bitbucketRepoType           = "bitbucket"
	bitbucketDataCenterRepoType = "bitbucket-datacenter"
	// giteaMaxPrefixDepth is gitea/forge.py PATH_DEPTH: owner or owner/name.
	giteaMaxPrefixDepth = 2
	// azureDevOpsMaxPrefixDepth is azure_devops/forge.py
	// MAX_ALLOWED_PREFIX_DEPTH: org or org/project.
	azureDevOpsMaxPrefixDepth = 2
	// bitbucketPrefixDepth is the one workspace a Bitbucket Cloud entry is.
	bitbucketPrefixDepth = 1
	// azureDevOpsGitPathSegment is azure_devops/forge.py GIT_PATH_SEGMENT,
	// refused in an allowedPaths entry.
	azureDevOpsGitPathSegment = "_git"
	// jsonNull is a JSON null value.
	jsonNull = "null"
)

// bitbucketCloudHosts is bitbucket/forge.py HOSTS, the hosts an allowedPaths
// entry may lead with there.
var bitbucketCloudHosts = []string{"bitbucket.org", "www.bitbucket.org"}

// bitbucketProjectKeyRE is bitbucket_datacenter/forge.py _PROJECT_KEY_RE,
// matched whole.
var bitbucketProjectKeyRE = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_]*$`)

// errServedForgesShape is a served_forges value that isn't a JSON array of
// "<provider>:<host>" strings. It names no part of the value.
var errServedForgesShape = errors.New(`served_forges is not a JSON array of "<provider>:<host>" strings`)

var servedForgeRE = regexp.MustCompile(`^[a-z][a-z0-9-]*:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$`)

// configuredServedForges is the set of "<provider>:<host>" the broker serves.
// With no served_forges key, as on an operator that predates it, it is
// GitHub at the install's GitHub host alone: the broker's default with no
// forge configuration, and never wider than what any install serves, so a
// gateway ahead of its operator counts no repository of another forge. A key
// that can't be read, or holds anything else, is an error, which makes both
// lists unreadable.
func configuredServedForges(installHost string) (map[string]bool, error) {
	_, _, projectPath := gitopsStateFilePaths()
	raw, err := readFileViaRoot(filepath.Join(filepath.Dir(projectPath), servedForgesStateKey))
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return map[string]bool{githubRepoType + ":" + installHost: true}, nil
		}
		return nil, err
	}
	return parseServedForges(raw)
}

// parseServedForges reads the operator's value: a JSON array of
// "<provider>:<host>" strings, lower case, as servedForgesJSON writes it.
// Anything else is errServedForgesShape. An empty array serves nothing.
func parseServedForges(raw []byte) (map[string]bool, error) {
	var entries []string
	if err := json.Unmarshal(raw, &entries); err != nil || entries == nil {
		return nil, errServedForgesShape
	}
	served := make(map[string]bool, len(entries))
	for _, entry := range entries {
		if !servedForgeRE.MatchString(entry) {
			return nil, errServedForgesShape
		}
		served[entry] = true
	}
	return served, nil
}

// errServedForgePathsShape is a served_forge_paths value that isn't a JSON
// object of "<provider>:<host>" to an array of strings or null. It names no
// part of the value.
var errServedForgePathsShape = errors.New(`served_forge_paths is not a JSON object of "<provider>:<host>" to a list of paths or null`)

// forgePathRule is one served forge's allowed paths, as its broker forge
// normalizes them: restricted false is the whole host. A restricted forge
// whose entries all fail to read keeps no prefix and admits nothing.
type forgePathRule struct {
	restricted bool
	prefixes   [][]string
}

// The broker's forge.parse refuses a repository outside its forge's
// allowedPaths (403 REPOSITORY_NOT_ALLOWED), so a listed entry there is keyed
// and admits nothing, as an unserved forge's entry admits nothing. The
// operator writes each served forge's allowedPaths, as the broker is handed
// them, to the gitops-state key served_forge_paths (servedForgePathsJSON in
// k8s-operator), and the gateway counts only the keys inside them.
//
// One rule mirrors every provider: a key counts when the lower-cased
// segments of its path start with every segment of one prefix. The key path
// is what parse returns, lower-cased (credential_proxy._repository_key), and
// is ASCII (brokerRepoRef refuses anything else), where lower() is
// casefold(). Per provider, of the 2-or-more-segment paths parse returns:
//
//   - gitlab (GitLabForge.parse, GitLabForge._prefix): casefolded segment
//     prefix, any depth. Exactly this rule.
//   - gitea (GiteaForge.parse, GiteaForge._prefix): the same comparison on an
//     owner/name, with prefixes of one or two segments.
//   - bitbucket (BitbucketCloudForge.parse, bitbucket _allowed_prefix): the
//     workspace, parts[0], in a set of one-segment prefixes, which is a
//     one-segment prefix match.
//   - bitbucket-datacenter (BitbucketDataCenterForge.parse,
//     bitbucket_datacenter _allowed_prefix): the project key, parts[0], in a
//     set of casefolded keys, the same.
//   - azure-devops (AzureDevOpsForge.parse, azure_devops _allowed_prefix):
//     "org" or "org/project" of an org/project/repo in a set of one- or
//     two-segment prefixes, which is a prefix match of that depth.
//
// forgeAllowedPrefix normalizes an entry as that provider's constructor
// does. GitHub's broker forge takes no allowedPaths, and the operator writes
// null for it; a list there, or for a provider not named above, reads
// GitLab's way.

// configuredServedForgePaths is the allowed-path rule of each served forge,
// keyed "<provider>:<host>". With no served_forge_paths key, as from an
// operator that predates it, it is nil: no path restriction anywhere, which
// counts what the served forges alone count. A key that can't be read, or
// holds anything else, is an error, which makes both lists unreadable.
func configuredServedForgePaths() (map[string]forgePathRule, error) {
	_, _, projectPath := gitopsStateFilePaths()
	raw, err := readFileViaRoot(filepath.Join(filepath.Dir(projectPath), servedForgePathsStateKey))
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	return parseServedForgePaths(raw)
}

// parseServedForgePaths reads the operator's value: a JSON object whose keys
// are "<provider>:<host>" strings in served_forges's shape and whose values
// are an array of strings or null. Anything else is errServedForgePathsShape.
// null and an empty array are the whole host, as the broker reads them. An
// entry forgeAllowedPrefix can't read is no prefix, and the forge's other
// entries still count. Where the provider's constructor would refuse that
// entry, the broker doesn't start (build_forges raises), so it serves
// nothing at all.
func parseServedForgePaths(raw []byte) (map[string]forgePathRule, error) {
	var doc map[string]json.RawMessage
	if err := json.Unmarshal(raw, &doc); err != nil || doc == nil {
		return nil, errServedForgePathsShape
	}
	rules := make(map[string]forgePathRule, len(doc))
	for forge, value := range doc {
		if !servedForgeRE.MatchString(forge) {
			return nil, errServedForgePathsShape
		}
		if string(bytes.TrimSpace(value)) == jsonNull {
			rules[forge] = forgePathRule{}
			continue
		}
		// Pointers, so that a null in the array is told from "".
		var paths []*string
		if err := json.Unmarshal(value, &paths); err != nil || slices.Contains(paths, nil) {
			return nil, errServedForgePathsShape
		}
		if len(paths) == 0 {
			rules[forge] = forgePathRule{}
			continue
		}
		provider, host, _ := strings.Cut(forge, ":")
		rule := forgePathRule{restricted: true}
		for _, path := range paths {
			if prefix, ok := forgeAllowedPrefix(provider, host, *path); ok {
				rule.prefixes = append(rule.prefixes, prefix)
			}
		}
		rules[forge] = rule
	}
	return rules, nil
}

// forgeAllowedPrefix is one allowedPaths entry as the provider's broker
// forge reads it: the lower-cased segments its parse compares, or ok false
// where its constructor raises. Each provider refuses whitespace anywhere
// and an entry that trims ("/") to nothing. bitbucket-datacenter's is one
// project key (bitbucket_datacenter _allowed_prefix). Every other provider
// reads the entry with repo_segments against its own hosts (brokerRepoRef
// here, then the host lift) and refuses an entry that leads with its host:
// gitlab and any other provider at any depth (GitLabForge._prefix), gitea at
// one or two segments (GiteaForge._prefix), bitbucket at one, its hosts being
// bitbucket.org and www.bitbucket.org (bitbucket _allowed_prefix), and
// azure-devops at one or two with no _git segment (azure_devops
// _allowed_prefix). brokerRepoRef reads fewer spellings than repo_ref.parse
// (no scp remote, query or userinfo), so an entry spelled that way is no
// prefix here: narrower than the broker, never wider.
func forgeAllowedPrefix(provider, host, entry string) ([]string, bool) {
	if strings.ContainsFunc(entry, func(r rune) bool { return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f) }) {
		return nil, false
	}
	trimmed := strings.Trim(entry, "/")
	if trimmed == "" {
		return nil, false
	}
	if provider == bitbucketDataCenterRepoType {
		if !bitbucketProjectKeyRE.MatchString(trimmed) {
			return nil, false
		}
		return []string{strings.ToLower(trimmed)}, true
	}
	hosts := []string{host}
	if provider == bitbucketRepoType {
		hosts = bitbucketCloudHosts
	}
	refHost, path, ok := brokerRepoRef(trimmed, false)
	if !ok || (refHost != "" && !slices.Contains(hosts, refHost)) {
		return nil, false
	}
	segments := strings.Split(strings.ToLower(path), "/")
	if refHost == "" && len(segments) > 1 && slices.Contains(hosts, segments[0]) {
		segments = segments[1:]
	}
	depthOK := true
	switch provider {
	case giteaRepoType:
		depthOK = len(segments) <= giteaMaxPrefixDepth
	case bitbucketRepoType:
		depthOK = len(segments) == bitbucketPrefixDepth
	case azureDevOpsRepoType:
		depthOK = len(segments) <= azureDevOpsMaxPrefixDepth && !slices.Contains(segments, azureDevOpsGitPathSegment)
	}
	if !depthOK || slices.Contains(hosts, segments[0]) {
		return nil, false
	}
	return segments, true
}

// servedForgePathAllows reports whether a broker key's path is inside its
// forge's allowed paths: always with no served_forge_paths key (rules nil),
// never for a forge the value doesn't name.
func servedForgePathAllows(rules map[string]forgePathRule, key string) bool {
	if rules == nil {
		return true
	}
	rule, ok := rules[repoKeyForge(key)]
	if !ok {
		return false
	}
	if !rule.restricted {
		return true
	}
	segments := strings.Split(RepoKeyPath(key), "/")
	for _, prefix := range rule.prefixes {
		if len(prefix) <= len(segments) && slices.Equal(segments[:len(prefix)], prefix) {
			return true
		}
	}
	return false
}

// repoKeyForge is the "<type>:<host>" prefix of a broker key, split as
// RepoKeyPath splits it, or "".
func repoKeyForge(key string) string {
	repoType, hostPath, ok := strings.Cut(key, ":")
	if !ok {
		return ""
	}
	host, _, ok := strings.Cut(hostPath, "/")
	if !ok {
		return ""
	}
	return repoType + ":" + host
}
