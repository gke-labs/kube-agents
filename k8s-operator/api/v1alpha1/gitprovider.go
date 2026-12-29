/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package v1alpha1

// gitprovider.go — what a forge states about itself, so validation can dispatch.
//
// Before this, the CRD asserted GitHub's rules without saying so: `Org` carried
// GitHub's namespace grammar in a `+kubebuilder:validation:Pattern`, and
// `GitRepo` was checked for length, non-graphic runes, and "exactly one slash
// once the host has been discarded". None of that is a host check, and none of
// it is stated as GitHub's rather than as every forge's, so there was nowhere
// for a second forge's rules to go.
//
// A `GitProvider` states four things: which hosts are its own, what its default
// host is, what a namespace may look like, and how deep a repository path may
// be. Validation is then a lookup and a dispatch, and adding a forge is adding
// a table entry rather than widening a shared check.
// `docs/designs/version-control-support.md` §6 is the design.
//
// GitHub, GitLab, Gitea, Bitbucket Cloud and Bitbucket Data Center are
// registered, each with the agent-side provider that honours it, because a
// provider the CRD accepts and the agent discards is a worse failure than one
// the CRD refuses.
//
// Gitea has no default host: it serves whatever host the administrator
// declares and no other, it may be reached over plain http when that is
// declared, and its credential is a token the administrator supplies in a
// Secret rather than one the minter issues.

import (
	"fmt"
	"net"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	"k8s.io/apimachinery/pkg/util/validation"
)

const (
	// GitProviderGitHub is the `provider` value naming GitHub, and the `type` of
	// a `managed_repos` entry the agent has a provider for.
	GitProviderGitHub = "github"

	// GitProviderGitLab names GitLab: gitlab.com, or a self-managed instance
	// at the host the forge declares.
	GitProviderGitLab = "gitlab"

	// GitProviderGitea is the `provider` value naming a self-managed Gitea.
	GitProviderGitea = "gitea"

	// GitProviderBitbucket names Bitbucket Cloud, at bitbucket.org only.
	GitProviderBitbucket = "bitbucket"

	// GitProviderBitbucketDataCenter names a Bitbucket Data Center instance
	// at the host the forge declares. It has no default host. Bitbucket Cloud
	// and Data Center are two APIs, so they are two providers.
	GitProviderBitbucketDataCenter = "bitbucket-datacenter"

	// GitProviderAzureDevOps names Azure DevOps Repos: dev.azure.com (Azure
	// DevOps Services), or a self-hosted Azure DevOps Server instance at the
	// host the forge declares.
	GitProviderAzureDevOps = "azure-devops"

	// DefaultAzureDevOpsHost is the azure-devops provider's default host.
	DefaultAzureDevOpsHost = "dev.azure.com"

	// azureDevOpsPathDepth is Azure DevOps's rule: a repository is
	// `organization/project/repository` (or `collection/project/repository` on
	// Azure DevOps Server).
	azureDevOpsPathDepth = 3

	// azureDevOpsGitSegment is the URL layout segment Azure DevOps inserts
	// between `<org>/<project>` and `<repo>` in clone and web URLs.
	azureDevOpsGitSegment = "_git"

	// azureDevOpsGitPathDepth is the segment count of a pasted Azure DevOps
	// URL that carries `/_git/`: `<org>/<project>/_git/<repo>`.
	azureDevOpsGitPathDepth = 4

	// azureDevOpsGitSegmentIndex is the zero-based index of `_git` in
	// `<org>/<project>/_git/<repo>`.
	azureDevOpsGitSegmentIndex = 2

	// azureDevOpsDefaultRepoGitDepth is the segment count of a pasted Azure
	// DevOps default-repository URL (`<org>/_git/<project>`), where project
	// and repository share the same name.
	azureDevOpsDefaultRepoGitDepth = 3

	// azureDevOpsDefaultRepoGitIndex is the zero-based index of `_git` in
	// `<org>/_git/<project>`.
	azureDevOpsDefaultRepoGitIndex = 1

	// DefaultBitbucketHost is the bitbucket provider's one host.
	DefaultBitbucketHost = "bitbucket.org"

	// DefaultGitHubHost is the github provider's default host.
	DefaultGitHubHost = "github.com"

	// ForgeSchemeHTTPS and ForgeSchemeHTTP are the `scheme` values a forge may
	// declare. HTTPS is the default; HTTP is accepted only where the provider
	// allows it and only when written out.
	ForgeSchemeHTTPS = "https"
	ForgeSchemeHTTP  = "http"

	// DefaultForgeScheme is assumed when a forge's `scheme` is omitted.
	DefaultForgeScheme = ForgeSchemeHTTPS

	// MinForgePort and MaxForgePort bound a forge's declared `port`.
	MinForgePort = 1
	MaxForgePort = 65535

	// MaxGiteaNamespaceLength is Gitea's limit on a user or organisation name.
	MaxGiteaNamespaceLength = 40

	// giteaPathDepth is Gitea's rule: a repository is exactly `owner/name`.
	giteaPathDepth = 2

	// DefaultGitProvider is assumed when a forge's `provider` is
	// omitted, and is what the deprecated `spec.integration.github` alias means.
	DefaultGitProvider = GitProviderGitHub

	// MaxGitHostLength bounds a forge's `host` at the DNS limit.
	MaxGitHostLength = 253

	// MaxGitNamespaceLength bounds a forge's or repository's `namespace` in the CRD
	// schema. It is deliberately looser than any provider's own limit — a nested
	// GitLab group path is longer than a GitHub org — because the tight bound is
	// the provider's to apply, and a schema pattern cannot dispatch on a sibling
	// field.
	MaxGitNamespaceLength = 255

	// githubPathDepth is GitHub's rule: a repository is exactly `owner/name`.
	githubPathDepth = 2

	// gitlabMinPathDepth is GitLab's floor: a project sits under at least one
	// group or user. Groups nest, so there is no ceiling.
	gitlabMinPathDepth = 2

	// bitbucketPathDepth is the rule of both Bitbucket providers: a
	// repository is `workspace/slug` on Cloud and `KEY/slug` on Data Center.
	// A Cloud project is not in the repository path.
	bitbucketPathDepth = 2

	// MaxGitHubRepoNameLength is GitHub's limit on a repository name. With
	// the owner's 39 it also keeps the longest URL the operator renders,
	// `https://github.com/` and `owner/name`, at 159 characters, inside the
	// 256 repo_ref.py's MAX_REPO_LENGTH lets the broker read.
	MaxGitHubRepoNameLength = 100
)

// gitlabNamespaceRegex is a GitLab group path: one or more segments, each
// starting with a letter, digit or underscore and not ending in a dot. The
// whole path is bounded by MaxGitNamespaceLength. RE2 matches in linear
// time, so the nested repetition cannot backtrack.
var gitlabNamespaceRegex = regexp.MustCompile(
	`^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?(/[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?)*$`)

// bitbucketWorkspaceRegex is a Bitbucket Cloud workspace ID: lowercase
// letters, digits, `-` and `_`. One segment: a Cloud token is narrowed by
// workspace, and the project is not in the path.
var bitbucketWorkspaceRegex = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]*$`)

// bitbucketAccountUUIDRegex is a Bitbucket Cloud account UUID, with its braces
// or without them; the broker writes it with braces, as Bitbucket writes every
// author.
var bitbucketAccountUUIDRegex = regexp.MustCompile(
	`^(\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})$`)

// azureDevOpsIdentityRegex is an Azure DevOps bare account GUID (without
// braces) or unique name (email). Matches the broker's `_AUTHOR_RE` so a
// configured identity cannot break ownership checks or readings sweeps.
var azureDevOpsIdentityRegex = regexp.MustCompile(`^[A-Za-z0-9._@+-]{1,255}$`)

// bitbucketProjectKeyRegex is a Bitbucket Data Center project key: a letter,
// then letters, digits and `_`. The broker's
// providers/bitbucket_datacenter package reads a key with the same rule. A
// personal repository (`~user/slug`) is not served in this release.
var bitbucketProjectKeyRegex = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_]*$`)

// azureDevOpsNamespaceRegex is an Azure DevOps organization (or collection on
// Server), optionally followed by a project name: one or two segments, each
// starting with a letter, digit or underscore and not ending in a dot.
var azureDevOpsNamespaceRegex = regexp.MustCompile(
	`^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?(/[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?)?$`)

// githubHosts is every spelling of github.com that can appear in a remote this
// install produces. `ssh.github.com` is the SSH-over-443 endpoint. A GitHub
// Enterprise Server host is not a spelling of github.com: it is a declared
// host of the github provider, which is SelfManaged.
var githubHosts = map[string]bool{
	"github.com":     true,
	"www.github.com": true,
	"ssh.github.com": true,
}

// GitProvider is one forge's rules — the unit validation dispatches on.
//
// Not part of the API surface: it is a compiled-in table, not a CRD field, and
// its regexp member has no DeepCopy.
// +kubebuilder:object:generate=false
type GitProvider struct {
	// Name is the `provider` value, and the `type` written into the
	// `managed_repos` state ConfigMap.
	Name string
	// DefaultHost is assumed for a repository that names no host.
	DefaultHost string
	// Hosts are the spellings a repository may name. A repository naming a host
	// outside this set is rejected rather than rewritten, which is the defect
	// repo_ref.go's header describes.
	Hosts map[string]bool
	// NamespacePattern is the forge's grammar for an owning organisation, user,
	// or group path.
	NamespacePattern *regexp.Regexp
	// MaxNamespaceLength bounds a namespace under this forge's own rules.
	MaxNamespaceLength int
	// MaxNameLength bounds the repository name, the path's last segment,
	// under this forge's own rules. 0 means unbounded.
	MaxNameLength int
	// MinPathDepth and MaxPathDepth bound the repository path in segments.
	// MaxPathDepth of 0 means unbounded, for a forge with nested groups.
	MinPathDepth int
	MaxPathDepth int
	// Egress are the FQDN patterns the provider's traffic needs: its API,
	// its clone endpoints, and any host it serves content from. They cover
	// every entry in Hosts, so a declaration naming one of those adds nothing.
	Egress []string
	// SelfManaged admits a declared host outside Hosts: an instance of this
	// forge at a hostname its operator chose. A host another registered
	// provider serves is still refused, and a repository on such a forge must
	// name the declared host or none -- see Resolve.
	SelfManaged bool
	// ReservedSegmentSuffixes are endings the forge refuses on a group or
	// project path segment. GitLab refuses `.git` and `.atom`; a namespace
	// segment ending in one would be read by the broker with the clone
	// suffix trimmed, so the two would disagree on what the token may reach.
	ReservedSegmentSuffixes []string
	// NeedsCredentials is a forge whose credential an administrator supplies
	// in the Secret credentialsRef names, rather than one the install mints.
	// A forge of this provider without credentialsRef is refused: the broker
	// has nothing to call it with.
	NeedsCredentials bool

	// AcceptsCABundle is a forge whose broker client reads a CA bundle the
	// administrator names in caBundleRef. A provider without it refuses the
	// field: a CA that nothing reads would hide a certificate problem.
	AcceptsCABundle bool
	// LayoutSegments are first path segments that are the instance's URL
	// layout, not a namespace: Bitbucket Data Center's clone URL is
	// `/scm/KEY/slug.git`, its web page is `/projects/KEY/repos/slug`, and a
	// personal repository's page is `/users/<user>/repos/slug`. The broker
	// reads a first segment `users` as a personal repository and refuses it. A
	// repository declared that way is refused with the form to write instead,
	// where the depth check would only say it is too deep.
	LayoutSegments []string
	// GitPathSegment, when set, is a URL layout segment inserted before the
	// repository name in pasted clone or web URLs (Azure DevOps's `_git`),
	// which Resolve strips to produce the canonical path.
	GitPathSegment string
	// IdentityPattern, when set, is the only form of identity this
	// provider's broker accepts: its broker refuses any other at start, so
	// the operator refuses it first. Bitbucket Cloud compares authors by
	// account UUID.
	IdentityPattern *regexp.Regexp
	// AcceptsIdentity is a forge whose broker reads `identity`, the login its
	// credential acts as, for a token that cannot name its own account. A
	// provider without it refuses the field: an identity that nothing reads
	// would hide the reason an ownership check is refused.
	AcceptsIdentity bool
	// ReservedDomains are domains under which the provider runs its own
	// services. A host at one of them, or under one, is never a
	// self-managed instance: `api.github.com` and `acme.ghe.com` are
	// GitHub's, and a forge declared there would be handed a credential and
	// a CA for a host the provider operates. Every other provider refuses
	// them too, as it refuses Hosts.
	ReservedDomains []string

	// AcceptsPort is a forge whose broker client and clone URL accept a
	// non-default port.
	AcceptsPort bool

	// Schemes are the `scheme` values a declaration may use. An empty scheme
	// is always DefaultForgeScheme, which every provider must list.
	Schemes map[string]bool
}

// giteaNamespaceRegex is Gitea's user and organisation name grammar: letters,
// digits, `_`, `-` and `.`, not starting or ending with `-` or `.`.
var giteaNamespaceRegex = regexp.MustCompile(`^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_])?$`)

// gitProviders is the registry. Adding a forge is adding an entry here and the
// agent-side provider that honours it.
var gitProviders = map[string]*GitProvider{
	GitProviderGitHub: {
		Name:               GitProviderGitHub,
		DefaultHost:        DefaultGitHubHost,
		Hosts:              githubHosts,
		NamespacePattern:   githubOrgRegex,
		MaxNamespaceLength: MaxGitHubOrgLength,
		MaxNameLength:      MaxGitHubRepoNameLength,
		MinPathDepth:       githubPathDepth,
		MaxPathDepth:       githubPathDepth,
		// raw.githubusercontent.com and the release/archive download hosts
		// sit under githubusercontent.com; api.github.com and codeload under
		// the wildcard.
		Egress: []string{"github.com", "*.github.com", "*.githubusercontent.com"},
		// A GitHub Enterprise Server instance at the host the forge declares.
		// One GitHub host per install: see ResolvedIntegration.hostConflicts.
		SelfManaged:     true,
		AcceptsCABundle: true,
		// github.com and its subdomains, the content and asset domains, the
		// Pages and Codespaces domains, and GitHub Enterprise Cloud with data
		// residency (`<name>.ghe.com`), which GitHub operates and which is
		// not a Server instance.
		ReservedDomains: []string{
			"github.com", "githubusercontent.com", "githubassets.com", "githubapp.com",
			"github.io", "github.dev", "ghe.com",
		},
		Schemes: map[string]bool{ForgeSchemeHTTPS: true},
	},
	GitProviderGitea: {
		Name:               GitProviderGitea,
		NamespacePattern:   giteaNamespaceRegex,
		MaxNamespaceLength: MaxGiteaNamespaceLength,
		MinPathDepth:       giteaPathDepth,
		MaxPathDepth:       giteaPathDepth,
		// The API and the clone endpoint are both on the declared host,
		// which EgressPatterns adds as a literal.
		SelfManaged:      true,
		NeedsCredentials: true,
		AcceptsCABundle:  true,
		AcceptsPort:      true,
		Schemes:          map[string]bool{ForgeSchemeHTTPS: true, ForgeSchemeHTTP: true},
	},
	GitProviderGitLab: {
		Name:        GitProviderGitLab,
		DefaultHost: "gitlab.com",
		// www.gitlab.com is a spelling of gitlab.com, and folds to it.
		Hosts:              map[string]bool{"gitlab.com": true, "www.gitlab.com": true},
		NamespacePattern:   gitlabNamespaceRegex,
		MaxNamespaceLength: MaxGitNamespaceLength,
		MinPathDepth:       gitlabMinPathDepth,
		// Unbounded: groups nest.
		MaxPathDepth: 0,
		// The API and clones are gitlab.com itself; registry and pages
		// content sit under the wildcard. A self-managed host is added as a
		// literal by EgressPatterns.
		Egress:                  []string{"gitlab.com", "*.gitlab.com"},
		SelfManaged:             true,
		ReservedSegmentSuffixes: []string{".git", ".atom"},
		NeedsCredentials:        true,
		AcceptsCABundle:         true,
		Schemes:                 map[string]bool{ForgeSchemeHTTPS: true},
	},
	GitProviderBitbucket: {
		Name:        GitProviderBitbucket,
		DefaultHost: DefaultBitbucketHost,
		// www.bitbucket.org is a spelling of bitbucket.org, and folds to it.
		Hosts:              map[string]bool{DefaultBitbucketHost: true, "www.bitbucket.org": true},
		NamespacePattern:   bitbucketWorkspaceRegex,
		MaxNamespaceLength: MaxGitNamespaceLength,
		MinPathDepth:       bitbucketPathDepth,
		MaxPathDepth:       bitbucketPathDepth,
		// Clones are bitbucket.org itself, and the REST API is
		// api.bitbucket.org, under the wildcard.
		Egress: []string{DefaultBitbucketHost, "*.bitbucket.org"},
		// One host, which the public CAs sign: no self-managed instance and
		// no CA bundle. A Data Center instance is the other provider.
		NeedsCredentials: true,
		AcceptsIdentity:  true,
		IdentityPattern:  bitbucketAccountUUIDRegex,
		// bitbucket.org and its subdomains, and Atlassian's own domains: a
		// Bitbucket Data Center forge declared at one would be handed
		// Atlassian's traffic.
		ReservedDomains: []string{DefaultBitbucketHost, "bitbucket.io", "atlassian.com", "atlassian.net"},
	},
	GitProviderBitbucketDataCenter: {
		Name: GitProviderBitbucketDataCenter,
		// No default host: an instance is always at the host the forge
		// declares, so ValidateHost refuses an empty one.
		NamespacePattern:   bitbucketProjectKeyRegex,
		MaxNamespaceLength: MaxGitNamespaceLength,
		MinPathDepth:       bitbucketPathDepth,
		MaxPathDepth:       bitbucketPathDepth,
		LayoutSegments:     []string{"scm", "projects", "users"},
		// The declared host is added as a literal by EgressPatterns.
		SelfManaged:      true,
		NeedsCredentials: true,
		AcceptsCABundle:  true,
		AcceptsIdentity:  true,
	},
	GitProviderAzureDevOps: {
		Name:               GitProviderAzureDevOps,
		DefaultHost:        DefaultAzureDevOpsHost,
		Hosts:              map[string]bool{DefaultAzureDevOpsHost: true},
		NamespacePattern:   azureDevOpsNamespaceRegex,
		MaxNamespaceLength: MaxGitNamespaceLength,
		MinPathDepth:       azureDevOpsPathDepth,
		MaxPathDepth:       azureDevOpsPathDepth,
		GitPathSegment:     azureDevOpsGitSegment,
		// dev.azure.com serves both the REST API and HTTPS Git clones; a
		// self-hosted Azure DevOps Server host is added as a literal by
		// EgressPatterns.
		Egress:                  []string{DefaultAzureDevOpsHost, "*." + DefaultAzureDevOpsHost},
		SelfManaged:             true,
		ReservedSegmentSuffixes: []string{".git"},
		NeedsCredentials:        true,
		AcceptsCABundle:         true,
		AcceptsIdentity:         true,
		IdentityPattern:         azureDevOpsIdentityRegex,
		ReservedDomains:         []string{DefaultAzureDevOpsHost, "visualstudio.com"},
		Schemes:                 map[string]bool{ForgeSchemeHTTPS: true},
	},
}

// GitProviderNames lists the registered providers in sorted order, for an error
// message that tells an administrator what they could have written instead.
func GitProviderNames() []string {
	return providerNames(gitProviders)
}

func providerNames(table map[string]*GitProvider) []string {
	names := make([]string, 0, len(table))
	for name := range table {
		names = append(names, name)
	}
	// Sorted so the message is stable across runs; a map range order is not.
	sort.Strings(names)
	return names
}

// LookupGitProvider returns the rules for a declared provider name. An empty
// name means the default, which is what the deprecated GitHub alias resolves to.
func LookupGitProvider(name string) (*GitProvider, error) {
	return lookupGitProvider(name, gitProviders)
}

func lookupGitProvider(name string, table map[string]*GitProvider) (*GitProvider, error) {
	trimmed := strings.TrimSpace(name)
	if trimmed == "" {
		trimmed = DefaultGitProvider
	}
	provider, ok := table[strings.ToLower(trimmed)]
	if !ok {
		return nil, fmt.Errorf("unsupported git provider %q; must be one of %s",
			name, strings.Join(providerNames(table), ", "))
	}
	return provider, nil
}

// ValidateHost reports whether a declared host is one this provider serves.
// An empty host is the provider's default, allowed wherever there is one. A
// self-managed provider also serves a host of its operator's choosing, but
// never one another registered provider claims: a GitLab or Gitea forge
// declared at github.com would otherwise send GitHub's repositories its token.
func (p *GitProvider) ValidateHost(host string) error {
	return p.validateHost(host, gitProviders)
}

func (p *GitProvider) validateHost(host string, table map[string]*GitProvider) error {
	trimmed := lowerASCII(strings.TrimSpace(host))
	if trimmed == "" {
		if p.DefaultHost == "" {
			return fmt.Errorf("%s has no default host; host is required", p.Name)
		}
		return nil
	}
	if p.Hosts[trimmed] {
		return nil
	}
	// Said by name, not left to the hostname check: a self-managed instance
	// at a context path or on another port is a real install, and the
	// administrator must learn that it is not supported, not that the value
	// is malformed.
	if strings.ContainsAny(trimmed, ":/") {
		return fmt.Errorf("host %q names a port or a path; write the hostname alone. The broker reaches a forge at the root path of its host on port 443, and an instance at a context path or on another port is not supported", host)
	}
	if !p.SelfManaged {
		return fmt.Errorf("host %q is not a %s host", host, p.Name)
	}
	if p.reserves(trimmed) {
		return fmt.Errorf("host %q is a service %s operates, not a self-managed %s instance", host, p.Name, p.Name)
	}
	for _, name := range providerNames(table) {
		if other := table[name]; other != p && other.serves(trimmed) {
			return fmt.Errorf("host %q is a %s host, not a %s one", host, other.Name, p.Name)
		}
	}
	// A DNS subdomain label by label, and at least two labels: the regex this
	// replaced admitted `gitlab..example.com` and `gitlab.-x.com`, which then
	// reached the egress policy and the broker as a host nothing resolves.
	if len(validation.IsDNS1123Subdomain(trimmed)) > 0 || !strings.Contains(trimmed, ".") {
		return fmt.Errorf("host %q is not a hostname", host)
	}
	return nil
}

// serves reports whether host is this provider's: one of its spellings, or any
// name its egress patterns cover -- api.github.com, gist.github.com and
// raw.githubusercontent.com are GitHub's however they are spelled, and a
// self-managed forge declared at one would be handed GitHub's traffic. A
// wildcard pattern also covers the domain it is rooted at.
func (p *GitProvider) serves(host string) bool {
	if p.Hosts[host] || p.reserves(host) {
		return true
	}
	for _, pattern := range p.Egress {
		domain := strings.TrimPrefix(pattern, "*.")
		if host == domain || strings.HasSuffix(host, "."+domain) {
			return true
		}
	}
	return false
}

// reserves reports whether host is one of ReservedDomains or under one.
func (p *GitProvider) reserves(host string) bool {
	for _, domain := range p.ReservedDomains {
		if host == domain || strings.HasSuffix(host, "."+domain) {
			return true
		}
	}
	return false
}

// canonicalHost is the host a repository on a forge declared at host
// resolves to: a spelling of one of this provider's hosts folds to
// DefaultHost, and a self-managed host is itself, lowered.
func (p *GitProvider) canonicalHost(host string) string {
	trimmed := lowerASCII(strings.TrimSpace(host))
	if trimmed == "" || p.Hosts[trimmed] {
		return p.DefaultHost
	}
	return trimmed
}

// BrokerMaxRepoRefLength is the longest repository reference the credential
// broker parses: repo_ref.py's MAX_REPO_LENGTH, applied to the whole value. A
// repository the operator seeds into managed_repos is read back by that parser,
// so one longer than this would be accepted here and refused there on every
// call. GitHub's own limits keep a github.com URL far below it; a nested GitLab
// group path can reach it.
const BrokerMaxRepoRefLength = 256

// isForgeHost reports whether a path segment is a forge's host rather than a
// group: a spelling of any registered provider's host, or this forge's own
// declared host. GitLab's group grammar admits a dot, so its grammar alone
// cannot tell `github.com` or `gitlab.example.com` from a group named
// `my.group`; the broker lifts such a first segment off as a host and then
// refuses it, so a namespace or a repository path starting with one is refused
// here, where the status can name it, rather than rendered into a forge
// configuration the broker will not start with.
func isForgeHost(segment, canonical string) bool {
	s := lowerASCII(strings.TrimSpace(segment))
	if s == "" {
		return false
	}
	if s == canonical {
		return true
	}
	for _, provider := range gitProviders {
		if provider.Hosts[s] {
			return true
		}
	}
	return false
}

// ValidateNamespaceOn is ValidateNamespace for a namespace declared on a forge
// at host: the grammar, and a first segment that is not a forge host.
func (p *GitProvider) ValidateNamespaceOn(host, namespace string) error {
	if err := p.ValidateNamespace(namespace); err != nil {
		return err
	}
	trimmed := strings.Trim(strings.TrimSpace(namespace), pathSeparator)
	if first, _, _ := strings.Cut(trimmed, pathSeparator); isForgeHost(first, p.canonicalHost(host)) {
		return fmt.Errorf("%s namespace %q starts with %q, which is a forge host, not a group; name the group alone",
			p.Name, trimmed, first)
	}
	return nil
}

// ValidateScheme reports whether a declared scheme is one this provider may be
// reached over. An empty scheme is DefaultForgeScheme.
func (p *GitProvider) ValidateScheme(scheme string) error {
	trimmed := lowerASCII(strings.TrimSpace(scheme))
	if trimmed == "" || p.Schemes == nil && trimmed == DefaultForgeScheme || p.Schemes[trimmed] {
		return nil
	}
	allowed := make([]string, 0, len(p.Schemes))
	for s := range p.Schemes {
		allowed = append(allowed, s)
	}
	sort.Strings(allowed)
	return fmt.Errorf("scheme %q is not supported for %s; must be one of %s",
		scheme, p.Name, strings.Join(allowed, ", "))
}

// ValidateSchemeOn checks the scheme against the provider and, for plain http,
// requires the host to be an in-cluster Kubernetes Service name (*.svc or
// *.svc.cluster.local).
func (p *GitProvider) ValidateSchemeOn(host, scheme string) error {
	if err := p.ValidateScheme(scheme); err != nil {
		return err
	}
	if lowerASCII(strings.TrimSpace(scheme)) == ForgeSchemeHTTP {
		h := lowerASCII(strings.TrimSpace(host))
		if !strings.HasSuffix(h, ".svc") && !strings.HasSuffix(h, ".svc.cluster.local") {
			return fmt.Errorf("scheme %q is only permitted for in-cluster Kubernetes Service hosts (*.svc or *.svc.cluster.local); got host %q",
				ForgeSchemeHTTP, host)
		}
	}
	return nil
}

// portProviderNames lists, sorted, the providers whose broker client and clone
// URL accept a port, for the refusal that names them.
func portProviderNames() []string {
	var names []string
	for _, name := range GitProviderNames() {
		if gitProviders[name].AcceptsPort {
			names = append(names, name)
		}
	}
	return names
}

// ValidatePort reports whether a declared port is allowed. Zero means none
// was declared. Only a forge whose provider accepts a custom port may declare
// one: the other providers' broker clients and clone URLs do not carry a port.
func (p *GitProvider) ValidatePort(port int32) error {
	if port == 0 {
		return nil
	}
	if !p.AcceptsPort {
		return fmt.Errorf("provider %s does not accept a port; only %s does", p.Name, strings.Join(portProviderNames(), ", "))
	}
	if port < MinForgePort || port > MaxForgePort {
		return fmt.Errorf("port %d is outside %d-%d", port, MinForgePort, MaxForgePort)
	}
	return nil
}

// ValidateNamespace applies this forge's grammar to an owning organisation,
// user, or group path. An empty namespace is allowed: it may be inferable from
// the repository, and the caller decides whether it had to be present.
func (p *GitProvider) ValidateNamespace(namespace string) error {
	trimmed := strings.TrimSpace(namespace)
	if trimmed == "" {
		return nil
	}
	if len([]rune(trimmed)) > p.MaxNamespaceLength {
		return fmt.Errorf("%s namespace exceeds maximum length of %d characters",
			p.Name, p.MaxNamespaceLength)
	}
	if !p.NamespacePattern.MatchString(trimmed) {
		return fmt.Errorf("invalid %s namespace %q", p.Name, trimmed)
	}
	for _, segment := range strings.Split(trimmed, pathSeparator) {
		if p.GitPathSegment != "" && lowerASCII(segment) == p.GitPathSegment {
			return fmt.Errorf("invalid %s namespace %q: %q is reserved for URL syntax", p.Name, trimmed, p.GitPathSegment)
		}
		for _, suffix := range p.ReservedSegmentSuffixes {
			if strings.HasSuffix(lowerASCII(segment), suffix) {
				return fmt.Errorf("invalid %s namespace %q: a segment may not end in %q", p.Name, trimmed, suffix)
			}
		}
	}
	return nil
}

// Resolve turns a declared repository into a fully-qualified ref under this
// provider's rules: the declared host, or this provider's default; a namespace
// supplied from the declaration when the repository gave only a bare name; and
// a path this forge admits.
//
// It refuses a host belonging to another forge rather than discarding it. That
// refusal is the point of the function — the code it replaces stripped the host
// and then counted slashes, so a GitLab remote became a GitHub repository.
//
// The returned host is the canonical one, not whichever spelling was used,
// because everything downstream compares hosts by string. Every entry in Hosts
// is an alternative spelling of DefaultHost, so a host from either source — the
// repository or the declaration — folds to DefaultHost. Declaring
// a forge `host: ssh.github.com` and writing it inside the repository URL therefore
// agree, where before the declared spelling was carried through verbatim and
// seeded a clone URL git cannot fetch over HTTPS.
//
// A self-managed forge's canonical host is the declared host itself, and a
// repository on it may name that host or none: the declared host never
// replaces one the repository names.
//
// The namespace this produces is checked against the provider's grammar
// wherever it came from. Checking only the declared `namespace` field would
// leave `gitlab.com/project` resolving to `https://github.com/gitlab.com/project`
// — a namespace GitHub's own rules reject, arriving as a repository path
// segment instead of as the field the rules are attached to.
func (p *GitProvider) Resolve(host, repository, namespace string) (RepoRef, error) {
	return p.ResolveOn(host, DefaultForgeScheme, 0, repository, namespace)
}

// ResolveOn is Resolve with the forge's effective scheme and port, so the
// 256-character broker limit is measured against the exact URL ManagedRepoEntry
// seeds into gitops-state (including `:port` and `http://` when declared).
func (p *GitProvider) ResolveOn(host, scheme string, port int32, repository, namespace string) (RepoRef, error) {
	if err := p.ValidateHost(host); err != nil {
		return RepoRef{}, err
	}
	canonical := p.canonicalHost(host)
	// The hosts a repository on this forge may name. A self-managed forge is
	// one instance at one host, so a repository naming any other -- gitlab.com
	// on a forge declared at gitlab.example.com -- is refused, never moved onto
	// the declared host. That is the rule the shared resolver promises every
	// provider: a declared host never replaces a host the repository names.
	ownHosts := p.Hosts
	if canonical != p.DefaultHost {
		ownHosts = map[string]bool{canonical: true}
	}

	// Every spelling of this provider's host lifts out of a schemeless path,
	// not just DefaultHost. The parser this replaces stripped both
	// `github.com/` and `www.github.com/`, and a CR written either way has to
	// keep resolving after an operator upgrade; none of these spellings can be
	// a namespace, because each contains a dot and GitHub's owner grammar
	// allows none. repo_ref.py's KNOWN_HOSTS is narrower, and the Go side is
	// the one bound by what the CRD already admitted.
	ref, err := parseRepoRef(repository, p.liftableHosts(canonical))
	if err != nil {
		return RepoRef{}, err
	}
	if ref.Host != "" && lowerASCII(ref.Host) != canonical && !ownHosts[lowerASCII(ref.Host)] {
		return RepoRef{}, fmt.Errorf("repository %q names host %q, which is not a %s host",
			repository, ref.Host, p.Name)
	}
	// Only a bare name is qualified by the namespace. A value that names a
	// host and one segment, such as an organisation URL, is a URL missing its
	// repository, and the depth check below refuses it as that.
	bare := ref.Host == ""
	// `github.com/` is a host and nothing else, refused as empty in its other
	// spellings (`https://github.com/`). Its trailing separator is what says
	// so: without one, `github.com` is a repository name GitHub allows, and
	// `/github.com` and `github.com.git/` spell that name as `/infra` and
	// `infra.git/` spell `infra`.
	if raw := strings.TrimSpace(repository); bare && strings.HasSuffix(raw, pathSeparator) &&
		p.liftableHosts(canonical)[lowerASCII(strings.Trim(raw, pathSeparator))] {
		return RepoRef{}, fmt.Errorf("repository %q names the host %q and no repository", repository, strings.Trim(raw, pathSeparator))
	}
	// A dotted first segment the namespace grammar refuses is a host, most
	// often another forge's (`gitlab.com/group/project`). Said here, the
	// refusal names it; left to the depth check, it would send the
	// administrator to shorten the path instead.
	if first, _, isPath := strings.Cut(ref.Path, pathSeparator); bare && isPath && strings.Contains(first, ".") &&
		(p.ValidateNamespace(first) != nil || isForgeHost(first, canonical)) {
		return RepoRef{}, fmt.Errorf("repository %q starts with %q, which reads as a host %s does not serve; a repository on another forge needs a forge of its own",
			repository, first, p.Name)
	}
	ref.Host = canonical

	if p.GitPathSegment != "" {
		segs := ref.Segments()
		switch {
		case len(segs) == azureDevOpsGitPathDepth && segs[azureDevOpsGitSegmentIndex] == p.GitPathSegment:
			ref.Path = segs[0] + pathSeparator + segs[1] + pathSeparator + segs[azureDevOpsGitPathDepth-1]
		case len(segs) == azureDevOpsDefaultRepoGitDepth && segs[azureDevOpsDefaultRepoGitIndex] == p.GitPathSegment:
			ref.Path = segs[0] + pathSeparator + segs[azureDevOpsDefaultRepoGitDepth-1] + pathSeparator + segs[azureDevOpsDefaultRepoGitDepth-1]
		}
	}

	if bare && len(strings.Split(ref.Path, pathSeparator)) < p.MinPathDepth {
		trimmed := strings.Trim(strings.TrimSpace(namespace), pathSeparator)
		if trimmed == "" {
			if !strings.Contains(ref.Path, pathSeparator) {
				return RepoRef{}, fmt.Errorf("repository %q names no namespace and none was declared", repository)
			}
		} else if !strings.Contains(ref.Path, pathSeparator) ||
			len(strings.Split(trimmed, pathSeparator))+len(strings.Split(ref.Path, pathSeparator)) == p.MinPathDepth {
			ref.Path = trimmed + pathSeparator + ref.Path
		}
	}

	segments := ref.Segments()
	// The namespace prepended above is checked the same way: a declared
	// namespace that starts with a host would seed a path the broker reads with
	// that host lifted off.
	if len(segments) > 0 && isForgeHost(segments[0], canonical) {
		return RepoRef{}, fmt.Errorf("repository %q resolves to a path starting with %q, which is a forge host, not a group",
			repository, segments[0])
	}
	if len(segments) > 0 && slices.Contains(p.LayoutSegments, lowerASCII(segments[0])) {
		if p.MaxPathDepth > 0 && len(segments) <= p.MaxPathDepth {
			// Already KEY/repository, but with a key that the broker reads as
			// the instance's URL layout (a personal repository for users/).
			return RepoRef{}, fmt.Errorf("repository %q names the project key %q, which is a word of the %s URL layout (%s); this release does not serve a project with that key",
				repository, segments[0], p.Name, strings.Join(p.LayoutSegments, ", "))
		}
		return RepoRef{}, fmt.Errorf("repository %q is a %s clone or web URL; write it as the project key and the repository slug, KEY/repository",
			repository, p.Name)
	}
	for _, segment := range segments {
		if !safeRepoSegment(segment) {
			return RepoRef{}, fmt.Errorf("invalid repository path segment %q", segment)
		}
	}
	if len(segments) < p.MinPathDepth {
		return RepoRef{}, fmt.Errorf("repository %q has %d path segments; %s requires at least %d",
			repository, len(segments), p.Name, p.MinPathDepth)
	}
	if p.MaxPathDepth > 0 && len(segments) > p.MaxPathDepth {
		return RepoRef{}, fmt.Errorf("repository %q has %d path segments; %s allows at most %d",
			repository, len(segments), p.Name, p.MaxPathDepth)
	}
	// The agent and the broker read the URL this renders with repo_ref.py,
	// which drops a trailing `.git` again, so a name that still ends in one
	// after the parser's single strip would name another repository there:
	// `foo.git.git` renders `.../foo.git`, which they read as `foo`.
	name := segments[len(segments)-1]
	if p.GitPathSegment != "" && lowerASCII(name) == p.GitPathSegment {
		return RepoRef{}, fmt.Errorf("repository %q names %q, which is reserved for %s URL syntax",
			repository, name, p.Name)
	}
	if strings.HasSuffix(name, gitSuffix) {
		return RepoRef{}, fmt.Errorf("repository %q names %q, which still ends in %q once one %q is dropped; the agent and the broker would read it as %q",
			repository, name, gitSuffix, gitSuffix, strings.TrimSuffix(name, gitSuffix))
	}
	if p.MaxNameLength > 0 && len(name) > p.MaxNameLength {
		return RepoRef{}, fmt.Errorf("repository %q names %q, which exceeds %s's maximum repository name length of %d characters",
			repository, name, p.Name, p.MaxNameLength)
	}
	resolvedNamespace := strings.Join(segments[:len(segments)-1], pathSeparator)
	if err := p.ValidateNamespace(resolvedNamespace); err != nil {
		return RepoRef{}, fmt.Errorf("repository %q resolves to %w", repository, err)
	}
	authority := ref.Host
	if port != 0 {
		authority = net.JoinHostPort(ref.Host, strconv.Itoa(int(port)))
	}
	effScheme := lowerASCII(strings.TrimSpace(scheme))
	if effScheme == "" {
		effScheme = DefaultForgeScheme
	}
	seededURL := effScheme + schemeSeparator + authority + pathSeparator + ref.Path
	if n := len(seededURL); n > BrokerMaxRepoRefLength {
		return RepoRef{}, fmt.Errorf("repository %q resolves to a %d-character URL; the credential broker reads at most %d",
			repository, n, BrokerMaxRepoRefLength)
	}
	return ref, nil
}

// ParseRepoRef reads a repository as Resolve does before it applies any of
// this provider's rules: a schemeless first segment spelling one of its hosts
// is lifted out, so `github.com//o/r` reads as host github.com and path
// `o/r`, as it does to the agent. The package-level ParseRepoRef lifts none.
// A self-managed forge has no host of its own until one is declared, so it
// lifts none here either.
func (p *GitProvider) ParseRepoRef(value string) (RepoRef, error) {
	return parseRepoRef(value, p.schemelessHosts())
}

// schemelessHosts is DefaultHost plus every alternative spelling in Hosts; a
// provider with no DefaultHost lifts nothing.
func (p *GitProvider) schemelessHosts() map[string]bool {
	hosts := map[string]bool{}
	// A provider with no default host lifts only the host the forge declares
	// (liftableHosts).
	if p.DefaultHost != "" {
		hosts[p.DefaultHost] = true
	}
	for host := range p.Hosts {
		hosts[host] = true
	}
	return hosts
}

// liftableHosts is what Resolve lifts out of a schemeless path on a forge
// whose canonical host is canonical: this provider's own spellings, and a
// self-managed host. The provider's own spellings stay liftable on a
// self-managed forge so that `gitlab.com/g/p` is read as naming gitlab.com
// and refused by the host check, rather than as a three-segment path in a
// group called gitlab.com.
func (p *GitProvider) liftableHosts(canonical string) map[string]bool {
	hosts := p.schemelessHosts()
	if canonical != "" {
		hosts[canonical] = true
	}
	return hosts
}

// EgressPatterns returns the FQDN patterns a declaration on host needs. A host
// this provider serves, or none, is covered by the provider's own patterns; any
// other host is added as a literal, which is the case a self-managed forge at a
// customer-chosen hostname needs and no pattern in this repository could cover.
func (p *GitProvider) EgressPatterns(host string) []string {
	patterns := append([]string(nil), p.Egress...)
	trimmed := strings.ToLower(strings.TrimSpace(host))
	if trimmed == "" || p.Hosts[trimmed] {
		return patterns
	}
	return append(patterns, trimmed)
}
