package memory

import (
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
// moves it beside managed_repos), the install's project repository list. A
// missing list is empty, and one that exists but can't be read is an error.
func ConfiguredProjectRepos() ([]string, error) {
	return configuredProjectEntries()
}

// ConfiguredManagedRepos reads /etc/gitops/managed_repos (GITOPS_STATE_PATH
// moves it), the install's managed repository list. A missing list is empty,
// and one that exists but can't be read is an error.
func ConfiguredManagedRepos() ([]string, error) {
	managedPath, _, _ := gitopsStateFilePaths()
	raw, err := readFileViaRoot(managedPath)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	entries, _ := parseRepoStateEntries(raw)
	return entries, nil
}
