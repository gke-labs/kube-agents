package memory

import (
	"encoding/json"
	"errors"
	"io/fs"
	"path/filepath"
	"regexp"
	"strings"
)

// The broker's managed-repository gate admits a key only when its
// "<type>:<host>" prefix is the name and hosts[0] of a forge the broker built
// (credential_proxy._repository_key). An entry typed for a forge the install
// doesn't serve, or naming a host its forge isn't served at, is keyed and
// listed but admits nothing. The operator writes the served set to the
// gitops-state key served_forges (servedForgesJSON in k8s-operator), from the
// same forge configuration the broker is handed, so the gateway counts only
// the keys the gate can match.

const servedForgesStateKey = "served_forges"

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
