// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The key the credential broker's write gate reads a managed_repos entry as:
// `<type>:<host>/<path>`, host and path lowercased. This file is the Go copy
// of that reading, which is agents/platform/scripts/gitops_workspace.py
// `_repository_keys` over agents/platform/scripts/repo_ref.py `parse`. It is
// wider than the operator's own parser (ParseRepoRef): any scheme, userinfo,
// a `?query` or `#fragment` all resolve. The removal of a managed_repos entry
// compares these keys, because an entry the broker reads as a repository
// grants the write whatever the operator's parser makes of its spelling.
//
// Two readings are left out, and such an entry has no key here: a bracketed
// host that is an IP address (`[::1]`) and a host that keeps a character
// outside ASCII once lowercased. That keeps Python's address parser and its
// Unicode lowercasing out of Go. A bracketed host in the other form urlsplit
// reads, `[v<hex>.<name>]`, has its key, with its `v` in either case: the
// broker runs on the credential-proxy image's Python 3.14, which reads a
// capital `V` there, and Python 3.12 does not.
//
// testdata/managed_repo_broker_keys.json holds the two copies together: this
// package's test and TestRepositoryKeysMatchTheOperator in
// agents/platform/scripts/test_gitops_workspace.py both read it.
const (
	brokerKeyTypeSeparator   = ":"
	brokerKeyPathSeparator   = "/"
	brokerKeySchemeSeparator = "://"
	brokerKeyNetlocPrefix    = "//"
	// brokerKeyNetlocEnd are the characters that end a URL's host part, and
	// brokerKeyFragment and brokerKeyQuery the ones that end its path.
	brokerKeyNetlocEnd   = "/?#"
	brokerKeyFragment    = "#"
	brokerKeyQuery       = "?"
	brokerKeyUserinfoEnd = "@"
	brokerKeyPortStart   = ":"
	brokerKeyBracketOpen = "["
	brokerKeyBracketEnd  = "]"
	// brokerKeyLastLeadingStripped is the last of the characters Python's
	// urlsplit strips from the front of a URL, U+0000 to U+0020, and
	// brokerKeyRemovedBytes the ones it then drops from anywhere in it.
	brokerKeyLastLeadingStripped = ' '
	brokerKeyRemovedBytes        = "\t\r\n"
	brokerKeyGitSuffix           = ".git"
	brokerKeyFlagPrefix          = "-"
	// brokerKeyGitHubDepth is the depth of a GitHub path, owner/name, and
	// brokerKeyMinDepth the fewest segments any forge's repository has.
	brokerKeyGitHubDepth = 2
	brokerKeyMinDepth    = 2
	// brokerKeyAzureGitSegment is the segment Azure DevOps writes into a
	// clone or web URL, `<org>/<project>/_git/<repo>` or, for a project's
	// default repository, `<org>/_git/<project>`: repo_ref.py's
	// AZURE_DEVOPS_GIT_SEGMENT, with the depth of each form and the place of
	// the segment in it.
	brokerKeyAzureGitSegment       = "_git"
	brokerKeyAzureGitDepth         = 4
	brokerKeyAzureGitIndex         = 2
	brokerKeyAzureDefaultRepoDepth = 3
	brokerKeyAzureDefaultRepoIndex = 1
	// brokerKeyKelvin is the one character outside ASCII that Python's
	// str.lower() turns into an ASCII letter. Go's strings.ToLower turns
	// more of them into ASCII (U+0130 to "i"), so the fold is written out.
	brokerKeyKelvin      = 'K'
	brokerKeyKelvinLower = 'k'
	gitLabCanonicalHost  = "gitlab.com"
	bitbucketCloudHost   = "bitbucket.org"
	gitHubWWWHost        = "www.github.com"
	gitHubSSHHost        = "ssh.github.com"
)

var (
	// brokerKeyScpRemote is repo_ref.py SCP_REMOTE_RE: `[user@]host:path`.
	brokerKeyScpRemote = regexp.MustCompile(`^(?:[^/@]+@)?([^/:]+):(.+)$`)
	// brokerKeySegment is repo_ref.py SEGMENT_RE, for a whole segment.
	brokerKeySegment = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)
	// brokerKeyPort is gitops_workspace.py _PORT_RE: a URL, a bare
	// `host:port/path` or an scp remote that names a port.
	brokerKeyPort = regexp.MustCompile(`(?i)^(?:[a-z][a-z0-9+.-]*://(?:[^/@]+@)?[^/:]+:\p{Nd}+(?:/|$)|[^/@:]+:\p{Nd}+(?:/|$)|[^/@]+@[^/:]+:\p{Nd}+/[^/]+/)`)
	// brokerKeyFutureAddress is the one bracketed host Python's urlsplit
	// reads that is not an IP address (urllib.parse _check_bracketed_host,
	// as of Python 3.13).
	brokerKeyFutureAddress = regexp.MustCompile(`^[vV][a-fA-F0-9]+\..+$`)
	// brokerKeyTraversal are repo_ref.py TRAVERSAL_SEGMENTS.
	brokerKeyTraversal = map[string]bool{".": true, "..": true, brokerKeyGitSuffix: true}
	// brokerKeyKnownHosts are repo_ref.py KNOWN_HOSTS, the hosts a schemeless
	// path may name, and brokerKeyGitHubHosts its GITHUB_HOSTS.
	brokerKeyKnownHosts = map[string]bool{
		agentv1alpha1.DefaultGitHubHost: true, gitLabCanonicalHost: true, bitbucketCloudHost: true, agentv1alpha1.DefaultAzureDevOpsHost: true,
	}
	brokerKeyGitHubHosts = map[string]bool{agentv1alpha1.DefaultGitHubHost: true, gitHubWWWHost: true, gitHubSSHHost: true}
)

// brokerLower is Python's str.lower() where its result is ASCII: ASCII
// letters, and the Kelvin sign. Any other character stays as it is.
func brokerLower(s string) string {
	return strings.Map(func(r rune) rune {
		switch {
		case r >= 'A' && r <= 'Z':
			return r + ('a' - 'A')
		case r == brokerKeyKelvin:
			return brokerKeyKelvinLower
		}
		return r
	}, s)
}

// brokerTrimSpace is Python's str.strip(): the whitespace Go trims, and the
// four separator controls U+001C to U+001F, which Go does not.
func brokerTrimSpace(s string) string {
	return strings.TrimFunc(s, func(r rune) bool {
		return (r >= '\u001c' && r <= '\u001f') || strings.TrimSpace(string(r)) == ""
	})
}

// brokerRepoRef is repo_ref.py RepoRef: a host, possibly empty, lowercased,
// and a path of safe segments.
type brokerRepoRef struct {
	host, path string
}

func (r brokerRepoRef) segments() []string {
	return strings.Split(r.path, brokerKeyPathSeparator)
}

// brokerSafeSegment is repo_ref.py _safe_segment.
func brokerSafeSegment(segment string) bool {
	return brokerKeySegment.MatchString(segment) && !brokerKeyTraversal[segment] && !strings.HasPrefix(segment, brokerKeyFlagPrefix)
}

// brokerTrimPath is repo_ref.py _trim: surrounding slashes and one trailing
// `.git` go, in either order; a `.git` that is a whole segment stays.
func brokerTrimPath(path string) string {
	path = strings.Trim(path, brokerKeyPathSeparator)
	if name, cut := strings.CutSuffix(path, brokerKeyGitSuffix); cut && name != "" && !strings.HasSuffix(name, brokerKeyPathSeparator) {
		path = name
	}
	return strings.Trim(path, brokerKeyPathSeparator)
}

// brokerAzureDevOpsGitPath is repo_ref.py normalize_azure_devops_git_path:
// `<org>/<project>/_git/<repo>` is `<org>/<project>/<repo>`, and
// `<org>/_git/<project>` is `<org>/<project>/<project>`. A path of any other
// depth, or with `_git` elsewhere or in another case, stays as it is.
func brokerAzureDevOpsGitPath(path string) string {
	segments := strings.Split(path, brokerKeyPathSeparator)
	switch {
	case len(segments) == brokerKeyAzureGitDepth && segments[brokerKeyAzureGitIndex] == brokerKeyAzureGitSegment:
		segments = []string{segments[0], segments[1], segments[brokerKeyAzureGitDepth-1]}
	case len(segments) == brokerKeyAzureDefaultRepoDepth && segments[brokerKeyAzureDefaultRepoIndex] == brokerKeyAzureGitSegment:
		project := segments[brokerKeyAzureDefaultRepoDepth-1]
		segments = []string{segments[0], project, project}
	default:
		return path
	}
	return strings.Join(segments, brokerKeyPathSeparator)
}

// brokerNetlocHost is the host Python's urlsplit reads from the part of a URL
// up to the first `/`, `?` or `#`: what follows the last `@`, without its
// port. With a bracket in that part, the host is what the brackets hold, or
// what stands before the first `:` when only the userinfo has brackets, and
// it must be in the `v<hex>.<name>` form. ok is false where urlsplit raises
// on a bracket, and for a bracketed IP address.
func brokerNetlocHost(netloc string) (host string, ok bool) {
	hostAndPort := netloc
	if at := strings.LastIndex(netloc, brokerKeyUserinfoEnd); at >= 0 {
		hostAndPort = netloc[at+len(brokerKeyUserinfoEnd):]
	}
	opens, ends := strings.Contains(netloc, brokerKeyBracketOpen), strings.Contains(netloc, brokerKeyBracketEnd)
	if opens != ends {
		return "", false
	}
	before, bracketed, bracket := strings.Cut(hostAndPort, brokerKeyBracketOpen)
	if !bracket {
		host, _, _ = strings.Cut(hostAndPort, brokerKeyPortStart)
		return host, !opens || brokerKeyFutureAddress.MatchString(host)
	}
	host, port, _ := strings.Cut(bracketed, brokerKeyBracketEnd)
	if before != "" || (port != "" && !strings.HasPrefix(port, brokerKeyPortStart)) {
		return "", false
	}
	return host, brokerKeyFutureAddress.MatchString(host)
}

// brokerURLHostAndPath is the host and path Python's urlsplit reads from a
// value that holds `://`: the leading characters up to U+0020 and every tab,
// CR and LF go, then the scheme, the host is brokerNetlocHost's, and the path
// ends at the first `#` or `?`. ok is false where brokerNetlocHost's is.
func brokerURLHostAndPath(text string) (host, path string, ok bool) {
	url := strings.Map(func(r rune) rune {
		if strings.ContainsRune(brokerKeyRemovedBytes, r) {
			return -1
		}
		return r
	}, strings.TrimLeftFunc(text, func(r rune) bool { return r <= brokerKeyLastLeadingStripped }))
	if scheme, rest, found := strings.Cut(url, brokerKeyPortStart); found && agentURLSchemeRegex.MatchString(scheme) {
		url = rest
	}
	netloc := ""
	if strings.HasPrefix(url, brokerKeyNetlocPrefix) {
		url = url[len(brokerKeyNetlocPrefix):]
		end := strings.IndexAny(url, brokerKeyNetlocEnd)
		if end < 0 {
			end = len(url)
		}
		netloc, url = url[:end], url[end:]
	}
	url, _, _ = strings.Cut(url, brokerKeyFragment)
	url, _, _ = strings.Cut(url, brokerKeyQuery)
	host, ok = brokerNetlocHost(netloc)
	return host, url, ok
}

// brokerParseRepoRef is repo_ref.py parse: a URL in any scheme, an scp-style
// remote, or a bare path, where a first segment that is a known forge host
// names that host. A path on dev.azure.com is read without its `/_git/`
// (brokerAzureDevOpsGitPath), whatever the entry's type.
func brokerParseRepoRef(value string) (brokerRepoRef, bool) {
	text := brokerTrimSpace(value)
	if text == "" || utf8.RuneCountInString(text) > agentRepoRefMaxLength {
		return brokerRepoRef{}, false
	}
	var host, path string
	if strings.Contains(text, brokerKeySchemeSeparator) {
		var ok bool
		if host, path, ok = brokerURLHostAndPath(text); !ok || host == "" {
			return brokerRepoRef{}, false
		}
	} else if scp := brokerKeyScpRemote.FindStringSubmatch(text); scp != nil {
		host, path = scp[1], scp[2]
	} else {
		path = text
	}
	path = brokerTrimPath(path)
	if host == "" {
		if first, rest, found := strings.Cut(path, brokerKeyPathSeparator); found {
			rest = strings.Trim(rest, brokerKeyPathSeparator)
			if brokerKeyKnownHosts[brokerLower(first)] && rest != "" {
				host, path = first, rest
			}
		}
	}
	if path == "" {
		return brokerRepoRef{}, false
	}
	ref := brokerRepoRef{host: brokerLower(host), path: path}
	if strings.ContainsFunc(ref.host, func(r rune) bool { return r > unicode.MaxASCII }) {
		return brokerRepoRef{}, false
	}
	for _, segment := range ref.segments() {
		if !brokerSafeSegment(segment) {
			return brokerRepoRef{}, false
		}
	}
	if ref.host == agentv1alpha1.DefaultAzureDevOpsHost {
		ref.path = brokerAzureDevOpsGitPath(ref.path)
	}
	return ref, true
}

// brokerIsGitHubSlug is repo_ref.py is_github_slug: a bare owner/name that
// is already in its parsed form, whose owner is no spelling of GitHub's host.
func brokerIsGitHubSlug(value string) bool {
	ref, ok := brokerParseRepoRef(value)
	return ok && ref.host == "" && len(ref.segments()) == brokerKeyGitHubDepth &&
		!brokerKeyGitHubHosts[brokerLower(ref.segments()[0])] && value == ref.path
}

// brokerRepoKey is the key the credential broker's write gate reads entry
// as, on an install whose GitHub host is githubHost ("" for github.com), and
// false for an entry the gate reads as nothing. It is gitops_workspace.py
// _repository_keys for one entry: a GitHub entry is keyed on github.com (a
// bare owner/name included) or on the install's GitHub Enterprise Server
// host, never both, and any other forge's entry on the host it names. An
// azure-devops entry on a host other than dev.azure.com, an Azure DevOps
// Server, is read without its `/_git/` too (_repo_segments_for_kind).
func brokerRepoKey(entry agentv1alpha1.ManagedRepoEntry, githubHost string) (string, bool) {
	kind, url := brokerTrimSpace(entry.Type), brokerTrimSpace(entry.URL)
	if kind == "" || url == "" {
		return "", false
	}
	installHost := brokerLower(githubHost)
	if installHost == "" || brokerKeyGitHubHosts[installHost] {
		installHost = agentv1alpha1.DefaultGitHubHost
	}
	ref, parsed := brokerParseRepoRef(url)
	item := ""
	switch {
	case kind != agentv1alpha1.GitProviderGitHub:
		if parsed && kind == agentv1alpha1.GitProviderAzureDevOps && ref.host != "" && ref.host != agentv1alpha1.DefaultAzureDevOpsHost {
			ref.path = brokerAzureDevOpsGitPath(ref.path)
		}
		if parsed && ref.host != "" && len(ref.segments()) >= brokerKeyMinDepth {
			item = ref.host + brokerKeyPathSeparator + ref.path
		}
	case parsed && (ref.host == "" || ref.host == agentv1alpha1.DefaultGitHubHost) && len(ref.segments()) == brokerKeyGitHubDepth:
		// A github.com repository: read only on a github.com install.
		if installHost == agentv1alpha1.DefaultGitHubHost {
			item = agentv1alpha1.DefaultGitHubHost + brokerKeyPathSeparator + ref.path
		}
	case parsed && installHost != agentv1alpha1.DefaultGitHubHost && !brokerKeyPort.MatchString(url) &&
		ref.host == installHost && len(ref.segments()) == brokerKeyGitHubDepth && brokerIsGitHubSlug(ref.path):
		item = installHost + brokerKeyPathSeparator + ref.path
	}
	if item == "" {
		return "", false
	}
	return kind + brokerKeyTypeSeparator + brokerLower(item), true
}
