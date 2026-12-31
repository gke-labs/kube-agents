package memory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"slices"
	"strings"

	"github.com/nats-io/nats.go"
)

// maxProjectReplyBytes bounds a project reply the asker decodes: ten project
// records at the 4 KiB text cap, with their tags, sources and envelope. A
// reply of decision records is held to the same bound; the curator caps
// their count, not their text.
const maxProjectReplyBytes = 256 << 10

// ErrProjectReplySchema is a reply on the project subject that doesn't carry
// ProjectReplySchema: a shared-path reply, or nothing the curator wrote.
var ErrProjectReplySchema = errors.New("reply is not a project query reply")

// RequestProjectQuery asks the curator one project memory query on
// SubjectProjectQuery and returns its reply. It is the gateway's: nobody else
// may publish the subject. req.Records goes out as set
// (ProjectQueryRecordsDecisions asks for decision records) and is left out of
// the request when empty. The request goes through the connection's muxed
// reply inbox, which keeps the first reply to a request and drops any later
// one, so a second or late answer to the same request never reaches the
// caller. ctx bounds the wait. A reply whose schema isn't ProjectReplySchema
// is refused (ErrProjectReplySchema), and one carrying an error comes back
// with it in resp.Error and no error here: the caller decides what an error
// reply means, and the reply's text is the curator's, never logged.
func RequestProjectQuery(ctx context.Context, nc *nats.Conn, req ProjectQueryRequest) (MemoryQueryResponse, error) {
	if nc == nil {
		return MemoryQueryResponse{}, errors.New("NATS connection is nil")
	}
	req.Schema = ProjectQuerySchema
	req.Query = strings.TrimSpace(req.Query)
	if req.Query == "" {
		return MemoryQueryResponse{}, errors.New("query is required")
	}
	body, err := json.Marshal(req)
	if err != nil {
		return MemoryQueryResponse{}, err
	}
	msg, err := nc.RequestWithContext(ctx, SubjectProjectQuery, body)
	if err != nil {
		return MemoryQueryResponse{}, err
	}
	if len(msg.Data) > maxProjectReplyBytes {
		return MemoryQueryResponse{}, fmt.Errorf("reply exceeds %d bytes", maxProjectReplyBytes)
	}
	var resp MemoryQueryResponse
	if err := json.Unmarshal(msg.Data, &resp); err != nil {
		return MemoryQueryResponse{}, fmt.Errorf("invalid reply: %w", err)
	}
	if resp.Schema != ProjectReplySchema {
		return MemoryQueryResponse{}, ErrProjectReplySchema
	}
	return resp, nil
}

// ConfiguredProjectRepos reads /etc/gitops/project_repos (GITOPS_STATE_PATH
// moves it beside managed_repos), the install's project repository list, as
// strictly as the credential broker reads it (gitops_workspace.py
// _parse_repos_json): a JSON array of {"type", "url"} objects. A missing or
// empty list is empty. One that exists but can't be read, or holds anything
// else (bare strings, an entry with no type or url, one repository per line,
// JSON that isn't an array), is an error. Of a list in that shape, it returns
// the owner/name of each entry the broker keys for the planner's github.com
// reads: typed exactly github, a url brokerGitHubSlug reads, on an install
// whose GitHub host is github.com. Any other entry is left out, as the broker
// leaves it out, so the gateway never counts a repository visible that the
// broker would not let the planner read. When the broker serves no GitHub
// forge at github.com (configuredServedForges), no entry counts, and an
// entry outside that forge's allowed paths (configuredServedForgePaths) is
// left out; a served_forges or served_forge_paths value that can't be read
// is an error.
func ConfiguredProjectRepos() ([]string, error) {
	// served_forges and served_forge_paths first: a value that can't be
	// read fails the list even when the list is missing or yields no key,
	// so the refusal names it.
	host := configuredGitHubHost()
	served, err := configuredServedForges(host)
	if err != nil {
		return nil, err
	}
	paths, err := configuredServedForgePaths()
	if err != nil {
		return nil, err
	}
	_, _, projectPath := gitopsStateFilePaths()
	raw, err := readFileViaRoot(projectPath)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	slugs, err := parseProjectReposStrict(raw, host)
	if err != nil || len(slugs) == 0 {
		return slugs, err
	}
	if !served[githubRepoType+":"+githubCanonicalHost] {
		return nil, nil
	}
	return slices.DeleteFunc(slugs, func(slug string) bool { return !servedForgePathAllows(paths, GitHubRepoKey(slug)) }), nil
}

// errProjectReposShape and errManagedReposShape are a list value that isn't
// a JSON array of {"type", "url"} objects. They name no part of the value.
var (
	errProjectReposShape = errors.New("project_repos is not a JSON array of {type, url} objects")
	errManagedReposShape = errors.New("managed_repos is not a JSON array of {type, url} objects")
)

// repoListEntry is one entry of a repository list in the broker's shape.
type repoListEntry struct{ repoType, url string }

// parseRepoListShape is each entry of a list in the broker's shape
// (gitops_workspace.py _parse_repos_json): a JSON array of objects with a
// non-empty string type and url, other keys ignored. A missing or empty value
// is no entries. errShape is returned when any entry, or the value as a
// whole, is outside that shape: the broker would skip a malformed entry, and
// refusing the whole list instead keeps any part of a hand-edited value from
// counting.
func parseRepoListShape(raw []byte, errShape error) ([]repoListEntry, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return nil, nil
	}
	var items []json.RawMessage
	if trimmed[0] != '[' || json.Unmarshal(trimmed, &items) != nil {
		return nil, errShape
	}
	entries := make([]repoListEntry, 0, len(items))
	for _, item := range items {
		var entry map[string]any
		if json.Unmarshal(item, &entry) != nil || entry == nil {
			return nil, errShape
		}
		repoType, _ := entry["type"].(string)
		url, _ := entry["url"].(string)
		if strings.TrimSpace(repoType) == "" || strings.TrimSpace(url) == "" {
			return nil, errShape
		}
		entries = append(entries, repoListEntry{repoType: repoType, url: url})
	}
	return entries, nil
}

// parseProjectReposStrict is the owner/name of each entry the broker keys for
// github.com reads on an install whose GitHub host is installHost, or
// errProjectReposShape when any entry, or the value as a whole, is outside the
// broker's shape.
func parseProjectReposStrict(raw []byte, installHost string) ([]string, error) {
	entries, err := parseRepoListShape(raw, errProjectReposShape)
	if err != nil {
		return nil, err
	}
	urls := make([]string, 0, len(entries))
	for _, e := range entries {
		repoType, url := e.repoType, e.url
		// The broker keys every other type under that type, and the GitHub
		// forge never asks for it; it skips a github.com slug on an install
		// with another GitHub host, and a github entry whose url isn't a
		// github.com owner/name.
		if repoType != githubRepoType || installHost != githubCanonicalHost {
			continue
		}
		if slug := brokerGitHubSlug(url); slug != "" {
			urls = append(urls, slug)
		}
	}
	return urls, nil
}

// ConfiguredManagedRepos reads /etc/gitops/managed_repos (GITOPS_STATE_PATH
// moves it), the install's managed repository list, in the broker's shape
// alone, as ConfiguredProjectRepos reads its list: a missing or empty list is
// empty, and one that can't be read or holds any other shape is an error. Of
// a list in that shape, it returns each entry's key as the broker's
// managed-repository gate keys it, "<type>:<host>/<path>" (brokerRepoKey),
// each once, for the forge of each entry and the install's GitHub host. An
// entry the broker skips is left out, and so is a key whose "<type>:<host>"
// is no forge the broker serves (configuredServedForges), which the gate
// keys but never matches, and a key outside its forge's allowed paths
// (configuredServedForgePaths), which the forge's parse refuses. A
// served_forges or served_forge_paths value that can't be read is an error.
func ConfiguredManagedRepos() ([]string, error) {
	// served_forges first, as ConfiguredProjectRepos reads it.
	host := configuredGitHubHost()
	served, err := configuredServedForges(host)
	if err != nil {
		return nil, err
	}
	paths, err := configuredServedForgePaths()
	if err != nil {
		return nil, err
	}
	managedPath, _, _ := gitopsStateFilePaths()
	raw, err := readFileViaRoot(managedPath)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	keys, err := parseManagedReposStrict(raw, host)
	if err != nil || len(keys) == 0 {
		return keys, err
	}
	return slices.DeleteFunc(keys, func(key string) bool {
		return !served[repoKeyForge(key)] || !servedForgePathAllows(paths, key)
	}), nil
}

// parseManagedReposStrict is the broker key of each entry, each once, or
// errManagedReposShape when any entry, or the value as a whole, is outside
// the broker's shape.
func parseManagedReposStrict(raw []byte, installHost string) ([]string, error) {
	entries, err := parseRepoListShape(raw, errManagedReposShape)
	if err != nil {
		return nil, err
	}
	var keys []string
	for _, e := range entries {
		if key := brokerRepoKey(e.repoType, e.url, installHost); key != "" && !slices.Contains(keys, key) {
			keys = append(keys, key)
		}
	}
	return keys, nil
}

// GitHubRepoKey is the broker key of a github.com owner/name, as
// ConfiguredManagedRepos returns one: the key ConfiguredProjectRepos's
// entries carry.
func GitHubRepoKey(slug string) string {
	return githubRepoType + ":" + githubCanonicalHost + "/" + strings.ToLower(slug)
}

// RepoKeyPath is the path of a broker key ("<type>:<host>/<path>"), or "".
func RepoKeyPath(key string) string {
	_, hostPath, ok := strings.Cut(key, ":")
	if !ok {
		return ""
	}
	_, path, _ := strings.Cut(hostPath, "/")
	return path
}
