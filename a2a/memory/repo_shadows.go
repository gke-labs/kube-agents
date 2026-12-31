package memory

import (
	"errors"
	"io/fs"
	"net/url"
	"regexp"
	"strings"
)

// RepoShadow is where one entry of the managed or project list may point, read
// leniently: the host and path of every entry in the broker's shape, counted
// or not. The gateway admits a hostless ref only on the entries it counts
// (ConfiguredManagedRepos, ConfiguredProjectRepos), but leaving an entry out
// is fail-closed only for that entry: under the rule that a ref counts when
// exactly one listed repository has its path, a second repository the gateway
// leaves out (a spelling it doesn't key, a forge it doesn't count as served,
// a path outside its forge's allowed paths, or a forge the broker may serve
// while the operator writes no served_forges key) still leaves it unknown
// which one a record cites. The gateway counts
// each shadow toward that ambiguity and never toward admission.
//
// Host is lower-cased, or "" when it can't be told (any host). Path is the
// lower-cased path with surrounding slashes and one trailing .git trimmed, or
// "" when it can't be read (any path).
type RepoShadow struct {
	Host, Path string
}

// Matches reports whether the shadow may be a repository at path.
func (s RepoShadow) Matches(path string) bool {
	return s.Path == "" || s.Path == path
}

// SameHost reports whether the shadow is known to be at host, so that a
// shadow sharing the counted entry's host and path is that repository in
// another spelling rather than a second one.
func (s RepoShadow) SameHost(host string) bool {
	return s.Host != "" && s.Host == host
}

// ConfiguredRepoShadows is the shadow of every entry of the managed and
// project lists. A missing list has none. A list outside the broker's shape is
// an error, as it is to the readers that count entries.
func ConfiguredRepoShadows() ([]RepoShadow, error) {
	managedPath, _, projectPath := gitopsStateFilePaths()
	host := configuredGitHubHost()
	var out []RepoShadow
	for _, p := range []struct {
		path string
		err  error
	}{{managedPath, errManagedReposShape}, {projectPath, errProjectReposShape}} {
		raw, err := readFileViaRoot(p.path)
		if err != nil {
			if errors.Is(err, fs.ErrNotExist) {
				continue
			}
			return nil, err
		}
		entries, err := parseRepoListShape(raw, p.err)
		if err != nil {
			return nil, err
		}
		for _, e := range entries {
			out = append(out, repoShadow(e.repoType, e.url, host))
		}
	}
	return out, nil
}

// brokerSCPRemote is repo_ref.SCP_REMOTE_RE, the broker's scp-like remote,
// [user@]host:path: the user part, which may hold a colon, comes off before
// the host is cut at the next colon.
var brokerSCPRemote = regexp.MustCompile(`^(?:[^/@]+@)?([^/:]+):(.+)$`)

// repoShadow reads one entry's host and path as loosely as any spelling the
// broker might key: a URL of any scheme (userinfo, port, query and fragment
// ignored), an scp remote ([user@]host:path, read as the broker reads it), a
// schemeless path whose first segment is a known host, or a bare path, which
// a github entry keys under the install's GitHub host. The entry is trimmed
// as the broker's str.strip() trims it (pythonStrip). Anything it can't read
// is {"", ""}, a shadow of every repository.
func repoShadow(repoType, rawURL, installHost string) RepoShadow {
	text := pythonStrip(rawURL)
	if text == "" || !isASCII(text) {
		return RepoShadow{}
	}
	var host, path string
	switch {
	case strings.Contains(text, "://"):
		u, err := url.Parse(text)
		if err != nil || !isASCII(u.Hostname()) {
			return RepoShadow{}
		}
		host, path = u.Hostname(), u.Path
	case strings.Contains(text, ":"):
		if m := brokerSCPRemote.FindStringSubmatch(text); m != nil {
			host, path = m[1], m[2]
			break
		}
		before, after, _ := strings.Cut(text, ":")
		if _, h, ok := strings.Cut(before, "@"); ok {
			before = h
		}
		host, path = before, after
	default:
		path = text
		if first, rest, ok := strings.Cut(strings.Trim(text, "/"), "/"); ok && brokerKnownHosts[strings.ToLower(first)] {
			host, path = first, rest
		} else if strings.EqualFold(pythonStrip(repoType), githubRepoType) {
			host = installHost
		}
	}
	rawHost := strings.ToLower(host)
	host = strings.TrimSuffix(rawHost, ".")
	path = strings.Trim(path, "/")
	if name := strings.TrimSuffix(path, ".git"); name != path && name != "" {
		path = strings.Trim(name, "/")
	}
	if path == "" {
		return RepoShadow{}
	}
	if rawHost == azureDevOpsCanonicalHost || (rawHost != "" && pythonStrip(repoType) == azureDevOpsRepoType) {
		path = normalizeAzureDevOpsGitPath(path)
	}
	path = strings.ToLower(path)
	return RepoShadow{Host: host, Path: path}
}

// RepoKeyHost is the host of a broker key, "<type>:<host>/<path>".
func RepoKeyHost(key string) string {
	forge := repoKeyForge(key)
	_, host, _ := strings.Cut(forge, ":")
	return host
}
