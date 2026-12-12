package memory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"strings"

	"github.com/nats-io/nats.go"
)

// maxProjectReplyBytes bounds a project reply the asker decodes: ten records
// at the 4 KiB text cap, with their tags, sources and envelope.
const maxProjectReplyBytes = 256 << 10

// ErrProjectReplySchema is a reply on the project subject that doesn't carry
// ProjectReplySchema: a shared-path reply, or nothing the curator wrote.
var ErrProjectReplySchema = errors.New("reply is not a project query reply")

// RequestProjectQuery asks the curator one project memory query on
// SubjectProjectQuery and returns its reply. It is the gateway's: nobody else
// may publish the subject. The request goes through the connection's muxed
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
// JSON that isn't an array), is an error, so the gateway never counts a
// repository visible that the broker would not let the planner read.
func ConfiguredProjectRepos() ([]string, error) {
	_, _, projectPath := gitopsStateFilePaths()
	raw, err := readFileViaRoot(projectPath)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	return parseRepoListStrict(raw, errProjectReposShape)
}

// errProjectReposShape and errManagedReposShape are a list value that isn't
// a JSON array of {"type", "url"} objects. They name no part of the value.
var (
	errProjectReposShape = errors.New("project_repos is not a JSON array of {type, url} objects")
	errManagedReposShape = errors.New("managed_repos is not a JSON array of {type, url} objects")
)

// parseRepoListStrict is each entry's url, or errShape when any entry, or the
// value as a whole, is outside the broker's shape (gitops_workspace.py
// _parse_repos_json): a JSON array of objects with a non-empty string type
// and url.
func parseRepoListStrict(raw []byte, errShape error) ([]string, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return nil, nil
	}
	var items []json.RawMessage
	if trimmed[0] != '[' || json.Unmarshal(trimmed, &items) != nil {
		return nil, errShape
	}
	urls := make([]string, 0, len(items))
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
		urls = append(urls, strings.TrimSpace(url))
	}
	return urls, nil
}

// ConfiguredManagedRepos reads /etc/gitops/managed_repos (GITOPS_STATE_PATH
// moves it), the install's managed repository list, in the broker's shape
// alone, as ConfiguredProjectRepos reads its list: a missing or empty list is
// empty, and one that can't be read or holds any other shape is an error. The
// operator writes the list as {type, url} objects, so its value reads as
// before. The curator's own role resolution reads the file its own way.
func ConfiguredManagedRepos() ([]string, error) {
	managedPath, _, _ := gitopsStateFilePaths()
	raw, err := readFileViaRoot(managedPath)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	return parseRepoListStrict(raw, errManagedReposShape)
}
