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
	githubCanonicalHost   = "github.com"
	githubRepoType        = "github"
	githubHostStateKey    = "github_host"
	brokerMaxRepoLength   = 256
	githubRepoPathSegment = 2
)

var (
	brokerSegmentRE  = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)
	brokerHostnameRE = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$`)
	// brokerKnownHosts are the hosts repo_ref.parse lifts off a schemeless
	// value's first segment (KNOWN_HOSTS).
	brokerKnownHosts = map[string]bool{"github.com": true, "gitlab.com": true, "bitbucket.org": true}
	// githubHostSpellings are repo_ref.GITHUB_HOSTS: a github_host value naming
	// one of them is github.com.
	githubHostSpellings = map[string]bool{"github.com": true, "www.github.com": true, "ssh.github.com": true}
)

// brokerGitHubSlug is the lower-cased owner/name the broker keys a
// github-typed registration url by, or "" when the gateway doesn't count it.
// It takes https:// and http:// urls on github.com, github.com/owner/name, and
// a bare owner/name, each with an optional trailing .git or slash.
func brokerGitHubSlug(raw string) string {
	text := pythonStrip(raw)
	// Non-ASCII anywhere is left out: Go's lower-casing folds some letters to
	// ASCII ones (U+0130 to i) that Python's doesn't, which would turn a host
	// the broker refuses into github.com.
	if text == "" || len(text) > brokerMaxRepoLength || !isASCII(text) {
		return ""
	}
	var host, path string
	if strings.Contains(text, "://") {
		u, err := url.Parse(text)
		if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.User != nil || u.Port() != "" ||
			u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || u.Opaque != "" || u.RawPath != "" {
			return ""
		}
		host, path = strings.ToLower(u.Hostname()), u.Path
		if host == "" {
			return ""
		}
	} else {
		if strings.ContainsAny(text, "@:?#") {
			return ""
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
	if host != "" && host != githubCanonicalHost {
		return ""
	}
	segments := strings.Split(path, "/")
	if len(segments) != githubRepoPathSegment {
		return ""
	}
	// The broker keys these two, but no GitHub read ever asks for the key:
	// a name still ending in .git after the trim (a request for it reads
	// back without the suffix), and an owner that is a spelling of
	// github.com. Left out, they fail closed.
	if githubHostSpellings[strings.ToLower(segments[0])] || strings.HasSuffix(strings.ToLower(segments[1]), ".git") {
		return ""
	}
	for _, s := range segments {
		if !brokerSegmentRE.MatchString(s) || s == "." || s == ".." || s == ".git" || strings.HasPrefix(s, "-") {
			return ""
		}
	}
	return strings.ToLower(path)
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
	// the broker's hostname check refuses (Go's folds U+0130 to i).
	text := pythonStrip(string(raw))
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
