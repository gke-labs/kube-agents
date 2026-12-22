package memory

import (
	"net/url"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

// The credential broker keys a registered GitHub repository by the slug
// gitops_workspace.extract_github_slug reads from its url (repo_ref.parse,
// narrowed to the canonical host), and skips every github.com slug on an install
// whose GitHub host is not github.com. brokerGitHubSlug and configuredGitHubHost
// read a gitops-state list entry the same way, so the gateway counts a
// repository visible only when the broker would key it for the planner's
// github.com reads. brokerGitHubSlug is narrower than the broker on purpose:
// a spelling it doesn't take (an scp remote, another scheme, userinfo, a port,
// a query or fragment) is a repository the gateway doesn't count, which fails
// closed. tests/data/github_registration_slugs.json holds both readers to the
// same rows.

const (
	githubCanonicalHost         = "github.com"
	githubRepoType              = "github"
	githubHostStateKey          = "github_host"
	brokerMaxRepoLength         = 256
	githubRepoPathSegment       = 2
	azureDevOpsGitSegment       = "_git"
	azureDevOpsGitPathDepth     = 4
	azureDevOpsGitSegmentIndex  = 2
	azureDevOpsDefaultRepoDepth = 3
	azureDevOpsDefaultRepoIndex = 1
)

var (
	brokerSegmentRE  = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)
	brokerHostnameRE = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$`)
	// brokerKnownHosts are the hosts repo_ref.parse lifts off a schemeless
	// value's first segment (KNOWN_HOSTS).
	brokerKnownHosts = map[string]bool{"github.com": true, "gitlab.com": true, "bitbucket.org": true, "dev.azure.com": true}
	// githubHostSpellings are repo_ref.GITHUB_HOSTS: a github_host value naming
	// one of them is github.com.
	githubHostSpellings = map[string]bool{"github.com": true, "www.github.com": true, "ssh.github.com": true}
	// nonAzureDevOpsHostedDomains are hosted domains of other forges where
	// `/_git/` is a literal path segment rather than Azure DevOps URL syntax.
	nonAzureDevOpsHostedDomains = map[string]bool{
		"github.com":        true,
		"www.github.com":    true,
		"ssh.github.com":    true,
		"gitlab.com":        true,
		"www.gitlab.com":    true,
		"bitbucket.org":     true,
		"www.bitbucket.org": true,
	}
)

// brokerGitHubSlug is the lower-cased owner/name the broker keys a
// github-typed registration url by, or "" when the gateway doesn't count it.
// It takes https:// and http:// urls on github.com, github.com/owner/name, and
// a bare owner/name, each with an optional trailing .git or slash.
func brokerGitHubSlug(raw string) string {
	host, path, ok := brokerRepoRef(raw, false)
	segments := strings.Split(path, "/")
	if !ok || (host != "" && host != githubCanonicalHost) || len(segments) != githubRepoPathSegment {
		return ""
	}
	// The broker keys an owner that is a spelling of github.com, but no
	// GitHub read ever asks for the key. Left out, it fails closed.
	if githubHostSpellings[strings.ToLower(segments[0])] {
		return ""
	}
	return strings.ToLower(path)
}

// brokerRepoRef is the host and path repo_ref.parse reads from a
// registration url, narrowed as brokerGitHubSlug's comment says: an https://
// or http:// url with no userinfo, port, query or fragment, a schemeless path
// whose first segment is a known host, or a bare path (host ""). Every
// segment is one repo_ref._safe_segment takes. ok is false for anything else.
// With port, a numeric port is dropped from the host, as urlsplit's hostname
// drops it: the broker keys another forge's url that way, and the operator
// seeds a forge on a non-default port with its port (gitspec.go RepoURL).
func brokerRepoRef(raw string, port bool) (host, path string, ok bool) {
	text := pythonStrip(raw)
	// Non-ASCII anywhere is left out: Go's lower-casing folds some letters to
	// ASCII ones (U+0130 to i) that Python's doesn't, which would turn a host
	// the broker refuses into github.com.
	if text == "" || len(text) > brokerMaxRepoLength || !isASCII(text) {
		return "", "", false
	}
	if strings.Contains(text, "://") {
		u, err := url.Parse(text)
		if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.User != nil || (u.Port() != "" && !port) ||
			u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || u.Opaque != "" || u.RawPath != "" {
			return "", "", false
		}
		// url.Parse decodes a percent-escape in the host, which Python's
		// urlsplit keeps as written: g%c4%b0thub.com reads back here as a
		// non-ASCII host that lower-cases to github.com, while the broker keys
		// the escaped text. So the decoded host is held ASCII too.
		if !isASCII(u.Hostname()) {
			return "", "", false
		}
		host, path = strings.ToLower(u.Hostname()), u.Path
		if host == "" {
			return "", "", false
		}
	} else {
		if strings.ContainsAny(text, "@:?#") {
			return "", "", false
		}
		path = text
	}
	path = trimBrokerRepoPath(path)
	if host == "" && strings.Contains(path, "/") {
		first, rest, _ := strings.Cut(path, "/")
		rest = strings.Trim(rest, "/")
		if brokerKnownHosts[strings.ToLower(first)] && rest != "" {
			host, path = strings.ToLower(first), rest
		}
	}
	if path == "" {
		return "", "", false
	}
	// A name still ending in .git after the trim is keyed by the broker, but
	// a request for it reads back without the suffix, so no read ever asks
	// for that key. Left out, it fails closed.
	if strings.HasSuffix(strings.ToLower(path), ".git") {
		return "", "", false
	}
	segments := strings.Split(path, "/")
	for _, s := range segments {
		if !brokerSegmentRE.MatchString(s) || s == "." || s == ".." || s == ".git" || strings.HasPrefix(s, "-") {
			return "", "", false
		}
	}
	path = normalizeAzureDevOpsGitPath(host, path)
	return host, path, true
}

// normalizeAzureDevOpsGitPath collapses Azure DevOps `/_git/` URL paths
// (<org>/<project>/_git/<repo> -> <org>/<project>/<repo> and
// <org>/_git/<project> -> <org>/<project>/<project>) when host is non-empty
// and not one of the other forges' hosted domains, matching
// repo_ref._normalize_azure_devops_git_path.
func normalizeAzureDevOpsGitPath(host, path string) string {
	if host == "" || nonAzureDevOpsHostedDomains[host] {
		return path
	}
	segments := strings.Split(path, "/")
	switch {
	case len(segments) == azureDevOpsGitPathDepth && segments[azureDevOpsGitSegmentIndex] == azureDevOpsGitSegment:
		return segments[0] + "/" + segments[1] + "/" + segments[azureDevOpsGitPathDepth-1]
	case len(segments) == azureDevOpsDefaultRepoDepth && segments[azureDevOpsDefaultRepoIndex] == azureDevOpsGitSegment:
		project := segments[azureDevOpsDefaultRepoDepth-1]
		return segments[0] + "/" + project + "/" + project
	default:
		return path
	}
}

// brokerRepoKey is the key the broker's managed-repository gate gives one
// list entry (gitops_workspace._repository_keys), lower-cased:
// "<type>:<host>/<path>", or "" when the gateway doesn't count the entry.
//
//   - A github entry on github.com is keyed "github:github.com/owner/name", only
//     on an install whose GitHub host is github.com.
//   - A github entry on the install's GitHub Enterprise host is keyed under that
//     host, with an owner/name path whose owner isn't a spelling of github.com.
//   - Any other type is keyed under the host its url states, less any port,
//     with at least two path segments (a group alone is skipped).
//
// Two entries the broker keys are left out, since no forge ever asks for
// their key, so the planner can't read them: a type that is github in
// another case, and another forge's type on a spelling of github.com.
//
// The type must be written exactly, with no padding the broker would strip,
// and is kept as written, as the broker keeps it. A spelling brokerRepoRef
// doesn't take is left out, so the gateway can count fewer repositories than
// the broker keys, never more. tests/data/managed_repo_keys.json holds both
// to the same rows.
func brokerRepoKey(repoType, rawURL, installHost string) string {
	if repoType == "" || pythonStrip(repoType) != repoType || !isASCII(repoType) || strings.Contains(repoType, ":") ||
		(repoType != githubRepoType && strings.EqualFold(repoType, githubRepoType)) {
		return ""
	}
	if repoType == githubRepoType {
		if slug := brokerGitHubSlug(rawURL); slug != "" {
			if installHost != githubCanonicalHost {
				return ""
			}
			return githubRepoType + ":" + githubCanonicalHost + "/" + slug
		}
		if installHost == githubCanonicalHost {
			return ""
		}
		host, path, ok := brokerRepoRef(rawURL, false)
		segments := strings.Split(path, "/")
		if !ok || host != installHost || len(segments) != githubRepoPathSegment || githubHostSpellings[strings.ToLower(segments[0])] {
			return ""
		}
		return githubRepoType + ":" + host + "/" + strings.ToLower(path)
	}
	host, path, ok := brokerRepoRef(rawURL, true)
	if !ok || host == "" || githubHostSpellings[host] || len(strings.Split(path, "/")) < githubRepoPathSegment {
		return ""
	}
	return repoType + ":" + host + "/" + strings.ToLower(path)
}

// trimBrokerRepoPath is repo_ref._trim: surrounding slashes off, then one
// trailing .git off a name (never a whole .git segment), then slashes again.
func trimBrokerRepoPath(path string) string {
	path = strings.Trim(path, "/")
	if name := strings.TrimSuffix(path, ".git"); name != path && name != "" && !strings.HasSuffix(name, "/") {
		path = name
	}
	return strings.Trim(path, "/")
}

// configuredGitHubHost is the install's GitHub host from the gitops-state
// github_host file beside the repository lists, read as
// gitops_workspace.github_host reads it: github.com when the file is missing,
// unreadable, or not a fully qualified hostname, and for any spelling of
// github.com.
func configuredGitHubHost() string {
	_, _, projectPath := gitopsStateFilePaths()
	raw, err := readFileViaRoot(filepath.Join(filepath.Dir(projectPath), githubHostStateKey))
	if err != nil {
		return githubCanonicalHost
	}
	// Non-ASCII is github.com, as Python's lower-casing leaves it a host
	// the broker's hostname check refuses (Go's folds U+0130 to i). The one
	// exception is the Kelvin sign (U+212A), which Python lower-cases to k,
	// so the broker reads a host spelled with it as that ASCII host.
	text := strings.ReplaceAll(pythonStrip(string(raw)), "\u212a", "k")
	host := strings.ToLower(text)
	if !isASCII(text) || !brokerHostnameRE.MatchString(host) || githubHostSpellings[host] {
		return githubCanonicalHost
	}
	return host
}

// pythonStrip is Python's str.strip(): it trims what unicode.IsSpace does and
// the four separators U+001C to U+001F, which Python counts as whitespace
// and Go doesn't.
func pythonStrip(s string) string {
	return strings.TrimFunc(s, func(r rune) bool { return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f) })
}

func isASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] >= utf8.RuneSelf {
			return false
		}
	}
	return true
}
