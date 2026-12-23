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

// gitspec.go — the one place the two spellings of the forge declaration become one.
//
// `spec.integration.github` is a deprecated alias for one entry in
// `spec.integration.forges` and, when it names a repository, one GitOps entry
// in `spec.integration.repositories`. Folding them here, rather than at each of
// the places that read the integration, is what keeps the alias from being a
// second code path: a consumer calls ResolveGit and never learns which fields
// the administrator wrote. See docs/designs/version-control-support.md §6.

import (
	"errors"
	"fmt"
	"net"
	"regexp"
	"slices"
	"strconv"
	"strings"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/util/validation"
)

// ResolvedIntegration is the forge declaration after the deprecated GitHub
// alias has been folded in and every provider defaulted.
//
// Derived from the spec rather than part of it.
// +kubebuilder:object:generate=false
type ResolvedIntegration struct {
	// Forges are the declared forges, in declaration order.
	Forges []*ResolvedForge
	// Repositories are the declared repositories, in declaration order. The
	// deprecated alias contributes none when it names no repository.
	Repositories []*ResolvedRepository
	// FromDeprecatedAlias records that this came from `spec.integration.github`,
	// so an error can name the field the administrator actually wrote.
	FromDeprecatedAlias bool
}

// ResolvedForge is one declared forge.
// +kubebuilder:object:generate=false
type ResolvedForge struct {
	// Index is the position in `spec.integration.forges`, for field paths.
	Index int
	Name  string
	// Provider is the provider name as declared, lowercased, never empty. It
	// may be unregistered; Problems reports that.
	Provider string
	// ProviderDeclared records that the declaration named the provider, rather
	// than leaving it to the default.
	ProviderDeclared bool
	// Host is the declared host, empty for the provider's default.
	Host string
	// Namespace is the declared organisation, user, or group path.
	Namespace string
	// CredentialsSecret is the name credentialsRef points at, if any.
	CredentialsSecret string
	// CABundleSecret and CABundleKey are what caBundleRef names, if
	// anything. The key is "ca.crt" when the Secret is named without one.
	CABundleSecret string
	CABundleKey    string
	// Scheme is the declared scheme, lowercased, empty for DefaultForgeScheme.
	Scheme string
	// Port is the declared port, zero when none was declared.
	Port int32
	// Identity is the declared login the forge's credential acts as, or
	// empty.
	Identity string
}

// ResolvedRepository is one declared repository.
// +kubebuilder:object:generate=false
type ResolvedRepository struct {
	// Index is the position in `spec.integration.repositories`, for field paths.
	Index int
	// ForgeName is the forge the repository names.
	ForgeName string
	// Forge is that forge, or nil when no declared forge has the name.
	Forge *ResolvedForge
	// Repository is as declared: a URL, an scp remote, a path, or a bare name.
	Repository string
	// Namespace is the repository's own namespace override, if any.
	Namespace string
	// Role is one of the RepositoryRole constants.
	Role string
	// BaseBranch is the branch every pull request onto the repository must
	// target, as declared, or empty.
	BaseBranch string
}

// deprecatedAliasForgeName is the forge the `github` alias declares, so an
// administrator moving to the list spelling can keep the same name.
const deprecatedAliasForgeName = "github"

// ResolveGit folds the two spellings of the forge declaration into one.
//
// It returns (nil, nil) when nothing is declared, which is a valid
// PlatformAgent: repositories can be registered in the gitops-state ConfigMap
// instead. It returns an error only when both spellings are set, because there
// is no precedence rule that would not surprise somebody. Everything else —
// an unknown provider, a repository naming no declared forge — resolves, and
// Problems reports it, so admission can say which field is wrong.
func (in *IntegrationSpec) ResolveGit() (*ResolvedIntegration, error) {
	if in == nil {
		return nil, nil
	}
	// An empty list is still a list: `forges: []` beside `github` is two
	// spellings to the CRD's CEL rule, whose has() is true for it, and the
	// two have to agree.
	listed := in.Forges != nil || in.Repositories != nil
	switch {
	case listed && in.GitHub != nil:
		return nil, fmt.Errorf("set integration.forges and integration.repositories, or integration.github, not both; " +
			"integration.github is a deprecated alias for one forge with provider " + GitProviderGitHub)
	case in.GitHub != nil:
		return resolveDeprecatedAlias(in.GitHub), nil
	case listed:
		return resolveLists(in.Forges, in.Repositories), nil
	default:
		return nil, nil
	}
}

func resolveDeprecatedAlias(github *GitHubSpec) *ResolvedIntegration {
	forge := &ResolvedForge{
		Index:     -1,
		Name:      deprecatedAliasForgeName,
		Provider:  GitProviderGitHub,
		Namespace: strings.TrimSpace(github.Org),
	}
	resolved := &ResolvedIntegration{Forges: []*ResolvedForge{forge}, FromDeprecatedAlias: true}
	if repo := strings.TrimSpace(github.GitRepo); repo != "" && repo != NoRepositorySentinel {
		resolved.Repositories = []*ResolvedRepository{{
			Index:      -1,
			ForgeName:  forge.Name,
			Forge:      forge,
			Repository: repo,
			Role:       RepositoryRoleGitOps,
		}}
	}
	return resolved
}

func resolveLists(forges []ForgeSpec, repositories []RepositorySpec) *ResolvedIntegration {
	resolved := &ResolvedIntegration{}
	byName := make(map[string]*ResolvedForge, len(forges))
	for i, f := range forges {
		provider := strings.ToLower(strings.TrimSpace(f.Provider))
		if provider == "" {
			provider = DefaultGitProvider
		}
		forge := &ResolvedForge{
			Index:            i,
			ProviderDeclared: strings.TrimSpace(f.Provider) != "",
			Name:             strings.TrimSpace(f.Name),
			Provider:         provider,
			Host:             strings.TrimSpace(f.Host),
			Namespace:        strings.TrimSpace(f.Namespace),
			Scheme:           strings.ToLower(strings.TrimSpace(f.Scheme)),
			Port:             f.Port,
			Identity:         strings.TrimSpace(f.Identity),
		}
		if f.CredentialsRef != nil {
			forge.CredentialsSecret = strings.TrimSpace(f.CredentialsRef.Name)
		}
		if f.CABundleRef != nil {
			forge.CABundleSecret = strings.TrimSpace(f.CABundleRef.Name)
			forge.CABundleKey = strings.TrimSpace(f.CABundleRef.Key)
			if forge.CABundleKey == "" {
				forge.CABundleKey = ForgeCABundleDefaultKey
			}
		}
		resolved.Forges = append(resolved.Forges, forge)
		// The schema keys the list on name, so a repeat cannot be stored; the
		// first one wins here only for a spec built in Go.
		if _, seen := byName[forge.Name]; !seen {
			byName[forge.Name] = forge
		}
	}
	for i, r := range repositories {
		name := strings.TrimSpace(r.Forge)
		resolved.Repositories = append(resolved.Repositories, &ResolvedRepository{
			Index:      i,
			ForgeName:  name,
			Forge:      byName[name],
			Repository: strings.TrimSpace(r.Repository),
			Namespace:  strings.TrimSpace(r.Namespace),
			Role:       strings.TrimSpace(r.Role),
			BaseBranch: strings.TrimSpace(r.BaseBranch),
		})
	}
	return resolved
}

// GitProvider returns the registered rules for this forge's provider.
func (f *ResolvedForge) GitProvider() (*GitProvider, error) {
	if f == nil {
		return nil, fmt.Errorf("no forge declared")
	}
	return LookupGitProvider(f.Provider)
}

// valid reports whether the forge's own fields pass its provider's rules, which
// is what a repository on it, and its egress, depend on.
func (f *ResolvedForge) valid() bool {
	return len(f.problems()) == 0
}

// forgeProblem is one field of a forge declaration its provider refuses.
type forgeProblem struct {
	field string
	value string
	err   error
}

// problems applies the forge's provider rules to its own fields: the
// provider's name, then its host, namespace, scheme, port and credentials.
func (f *ResolvedForge) problems() []forgeProblem {
	provider, err := f.GitProvider()
	if err != nil {
		return []forgeProblem{{gitProviderField, f.Provider, err}}
	}
	var out []forgeProblem
	if err := f.providerProblem(); err != nil {
		out = append(out, forgeProblem{gitProviderField, f.Provider, err})
	}
	if err := validateDeclaredValue(gitHostField, f.Host, MaxGitHostLength); err != nil {
		out = append(out, forgeProblem{gitHostField, f.Host, err})
	} else if err := provider.ValidateHost(f.Host); err != nil {
		out = append(out, forgeProblem{gitHostField, f.Host, err})
	}
	if err := validateDeclaredValue(gitNamespaceField, f.Namespace, MaxGitNamespaceLength); err != nil {
		out = append(out, forgeProblem{gitNamespaceField, f.Namespace, err})
	} else if err := provider.ValidateNamespaceOn(f.Host, f.Namespace); err != nil {
		out = append(out, forgeProblem{gitNamespaceField, f.Namespace, err})
	}
	if err := provider.ValidateSchemeOn(f.Host, f.Scheme); err != nil {
		out = append(out, forgeProblem{gitSchemeField, f.Scheme, err})
	}
	if err := provider.ValidatePort(f.Port); err != nil {
		out = append(out, forgeProblem{gitPortField, strconv.Itoa(int(f.Port)), err})
	}
	if err := f.credentialsProblem(provider); err != nil {
		out = append(out, forgeProblem{gitCredentialsField, f.CredentialsSecret, err})
	}
	if err := f.caBundleProblem(provider); err != nil {
		out = append(out, forgeProblem{gitCABundleField, f.CABundleSecret, err})
	}
	if err := f.identityProblem(provider); err != nil {
		out = append(out, forgeProblem{gitIdentityField, f.Identity, err})
	}
	return out
}

// providerProblem is why a forge must name its provider, or nil. A forge at
// a host other than a spelling of github.com names it: left to the default,
// a forge declared for a GitLab instance before the provider field existed
// would be read as a GitHub Enterprise Server and handed a GitHub token. The
// deprecated alias names no host, so it never needs one.
func (f *ResolvedForge) providerProblem() error {
	if f.ProviderDeclared {
		return nil
	}
	host := lowerASCII(strings.TrimSpace(f.Host))
	if host == "" || githubHosts[host] {
		return nil
	}
	// A host the github provider refuses anyway (gitlab.com, a GitHub service
	// domain) is reported at the host, once: the forge is refused either way.
	if gitProviders[GitProviderGitHub].ValidateHost(host) != nil {
		return nil
	}
	return fmt.Errorf("the forge at host %q names no provider; name it: github for a GitHub Enterprise Server, gitlab for a GitLab instance, bitbucket-datacenter for a Bitbucket Data Center instance, azure-devops for an Azure DevOps Server instance", f.Host)
}

// usable reports whether a forge can be served: its own fields are valid, and
// no forge declared before it holds a claim this one contradicts (see
// hostConflicts). Everything that depends on a forge -- its repositories, its
// egress, the organisation the minter is scoped to, the broker's
// configuration -- asks this rather than valid().
func (ri *ResolvedIntegration) usable(f *ResolvedForge) bool {
	if !f.valid() {
		return false
	}
	_, conflicted := ri.hostConflicts()[f]
	return !conflicted
}

// hostConflicts is why each forge that contradicts a forge declared before it
// cannot be served, keyed by the later forge. Only forges whose own fields are
// valid take part, so a forge with a typo can neither hold a host nor be
// refused for one. Three claims are refused:
//
//   - one host claimed by two providers: the broker resolves a repository by
//     its host alone, so one of the two forges would be handed the other's
//     repositories;
//   - a second GitHub host: an install has one GitHub App and one token
//     minter, which mint for one GitHub host, either github.com or one GitHub
//     Enterprise Server instance;
//   - a second CA bundle for the one GitHub host: the broker trusts one CA
//     bundle per host.
//
// Forges of one provider at one host are not refused here: two GitHub forges
// on one host name two organisations, as they always could, and two GitLab
// forges at one host are shadowed by credentialClaims.
func (ri *ResolvedIntegration) hostConflicts() map[*ResolvedForge]string {
	if ri == nil {
		return nil
	}
	conflicts := map[*ResolvedForge]string{}
	byHost := map[string]*ResolvedForge{}
	var github, githubCA *ResolvedForge
	// The first GitHub forge declared holds the install's GitHub host while
	// its host can be read, even when another of its fields is refused, so a
	// typo in it cannot hand the host to a later GitHub forge.
	heldBy, heldHost := ri.firstGitHubHost()
	for _, f := range ri.Forges {
		if !f.valid() {
			continue
		}
		provider, _ := f.GitProvider()
		host := provider.canonicalHost(f.Host)
		if first, taken := byHost[host]; taken && first.Provider != f.Provider {
			conflicts[f] = fmt.Sprintf("%s is already the host of the %s forge at %s; one host is one forge's, so declare only one of the two",
				host, first.Provider, ri.forgePath(first, "").String())
			continue
		}
		if f.Provider == GitProviderGitHub {
			if heldBy != nil && heldBy != f && heldHost != host {
				conflicts[f] = fmt.Sprintf("this install's GitHub host is already %s, declared at %s; an install serves one GitHub host, github.com or one GitHub Enterprise Server",
					heldHost, ri.forgePath(heldBy, "").String())
				continue
			}
			if github != nil && provider.canonicalHost(github.Host) != host {
				conflicts[f] = fmt.Sprintf("this install's GitHub host is already %s, declared at %s; an install serves one GitHub host, github.com or one GitHub Enterprise Server",
					provider.canonicalHost(github.Host), ri.forgePath(github, "").String())
				continue
			}
			if f.CABundleSecret != "" && githubCA != nil &&
				(f.CABundleSecret != githubCA.CABundleSecret || f.CABundleKey != githubCA.CABundleKey) {
				conflicts[f] = fmt.Sprintf("%s already has a CA bundle, from %s; the broker trusts one CA bundle per host, so name the same Secret key on both forges or on one",
					host, ri.forgePath(githubCA, gitCABundleField).String())
				continue
			}
			if github == nil {
				github = f
			}
			if githubCA == nil && f.CABundleSecret != "" {
				githubCA = f
			}
		}
		if _, taken := byHost[host]; !taken {
			byHost[host] = f
		}
	}
	return conflicts
}

// firstGitHubHost is the first GitHub forge declared and its canonical host,
// when that host can be read: the provider is named where the host needs it,
// the host is one the github provider admits, and no forge of another
// provider declared before it holds the host. The forge may be refused for
// another field (a namespace typo, a CA bundle name); its host still holds,
// so the gitops-state key, the broker and the egress stay on it while the
// declaration is repaired. Nil when no GitHub forge is declared or the first
// one's host cannot be read.
func (ri *ResolvedIntegration) firstGitHubHost() (*ResolvedForge, string) {
	if ri == nil {
		return nil, ""
	}
	for _, f := range ri.Forges {
		if f.Provider != GitProviderGitHub {
			continue
		}
		provider, _ := f.GitProvider()
		if f.providerProblem() != nil ||
			validateDeclaredValue(gitHostField, f.Host, MaxGitHostLength) != nil ||
			provider.ValidateHost(f.Host) != nil {
			return nil, ""
		}
		host := provider.canonicalHost(f.Host)
		for _, earlier := range ri.Forges[:slices.Index(ri.Forges, f)] {
			if earlier.Provider == f.Provider || !earlier.valid() {
				continue
			}
			other, _ := earlier.GitProvider()
			if other.canonicalHost(earlier.Host) == host {
				return nil, ""
			}
		}
		return f, host
	}
	return nil, ""
}

// GitHubHost is the install's one GitHub host: the host of the first GitHub
// forge declared, while that host can be read (firstGitHubHost); else the
// host of the first GitHub forge that can be served; else github.com.
// hostConflicts refuses every GitHub forge at another host, so the answer is
// the same for all of them.
func (ri *ResolvedIntegration) GitHubHost() string {
	if _, host := ri.firstGitHubHost(); host != "" {
		return host
	}
	if f := ri.gitHubForge(); f != nil {
		provider, _ := f.GitProvider()
		return provider.canonicalHost(f.Host)
	}
	return gitProviders[GitProviderGitHub].DefaultHost
}

// GitHubForgeRefused reports that validation refuses the first GitHub forge
// declared, the one that decides the install's GitHub host. A caller that holds state derived from the host (the
// gitops-state key) leaves it as it is while this holds.
func (ri *ResolvedIntegration) GitHubForgeRefused() bool {
	if ri == nil {
		return false
	}
	// The first GitHub forge declared decides the host, so its refusal is
	// the one that counts: a later GitHub forge that validation admits
	// does not take the host over (hostConflicts).
	for _, f := range ri.Forges {
		if f.Provider == GitProviderGitHub {
			return !ri.usable(f)
		}
	}
	return false
}

// gitHubForge is the first GitHub forge that can be served, or nil.
func (ri *ResolvedIntegration) gitHubForge() *ResolvedForge {
	if ri == nil {
		return nil
	}
	for _, f := range ri.Forges {
		if f.Provider == GitProviderGitHub && ri.usable(f) {
			return f
		}
	}
	return nil
}

// caBundleProblem is why a forge's caBundleRef cannot be used, or nil.
//
// A provider that does not read a CA bundle refuses the field rather than
// ignore it: an administrator who set it believes the forge's certificate is
// trusted, and a broker that ignored it would answer a certificate error that
// names nothing they did. The names are checked as the API server checks
// them on the broker Deployment, as credentialsProblem does for the Secret.
func (f *ResolvedForge) caBundleProblem(provider *GitProvider) error {
	if f.CABundleSecret == "" {
		return nil
	}
	if !provider.AcceptsCABundle {
		return fmt.Errorf("provider %s does not read a CA bundle; caBundleRef is for a forge at a self-managed host", provider.Name)
	}
	if f.EffectiveScheme() == ForgeSchemeHTTP {
		return fmt.Errorf("caBundleRef cannot be set when scheme is %s", ForgeSchemeHTTP)
	}
	// The provider's own public host presents a certificate the public CAs
	// sign. A private CA there would vouch for that host, and the broker would
	// relax its strict X.509 checks for it.
	if (provider.DefaultHost != "" && f.Host == "") || provider.Hosts[lowerASCII(f.Host)] {
		return fmt.Errorf("caBundleRef is for a self-managed host; %s uses the public CAs", provider.canonicalHost(f.Host))
	}
	if errs := validation.IsDNS1123Subdomain(f.CABundleSecret); len(errs) > 0 {
		return fmt.Errorf("caBundleRef.name %q is not a Secret name: %s", f.CABundleSecret, strings.Join(errs, "; "))
	}
	// Kubernetes holds a Secret's data keys to the ConfigMap key rule.
	if errs := validation.IsConfigMapKey(f.CABundleKey); len(errs) > 0 {
		return fmt.Errorf("caBundleRef.key %q is not a Secret key: %s", f.CABundleKey, strings.Join(errs, "; "))
	}
	return nil
}

// EffectiveScheme is the scheme the forge is reached over.
func (f *ResolvedForge) EffectiveScheme() string {
	if f.Scheme == "" {
		return DefaultForgeScheme
	}
	return f.Scheme
}

// RepoURL is the URL a resolved repository on this forge is seeded as: the
// forge's scheme, the ref's host, the declared port if any, and the path.
// For a GitHub forge it is ref.URL(), so existing entries are unchanged.
func (f *ResolvedForge) RepoURL(ref RepoRef) string {
	authority := ref.Host
	if f.Port != 0 {
		authority = net.JoinHostPort(ref.Host, strconv.Itoa(int(f.Port)))
	}
	return f.EffectiveScheme() + schemeSeparator + authority + pathSeparator + ref.Path
}

// identityProblem is why a forge's identity cannot be used, or nil.
//
// A provider whose broker does not read the field refuses it, as
// caBundleProblem refuses a CA bundle nothing reads: GitHub and GitLab name
// the token's account through their own API, and a declared login there
// would look like a setting that the ownership checks use. The value is held
// to the broker's rule (providers/registry.py): one login, with no space.
func (f *ResolvedForge) identityProblem(provider *GitProvider) error {
	if f.Identity == "" {
		return nil
	}
	if !provider.AcceptsIdentity {
		return fmt.Errorf("provider %s does not read identity: its API names the account the credential acts as", provider.Name)
	}
	if !forgeIdentityRegex.MatchString(f.Identity) {
		return fmt.Errorf("identity %q is not one login: letters, digits and . _ @ + - { }, with no space, at most %d characters", f.Identity, MaxForgeIdentityLength)
	}
	if provider.IdentityPattern != nil && !provider.IdentityPattern.MatchString(f.Identity) {
		if provider.Name == GitProviderAzureDevOps {
			return fmt.Errorf("identity %q is not an Azure DevOps account ID or unique name; use a bare GUID (without braces) or email, with letters, digits and . _ @ + -", f.Identity)
		}
		return fmt.Errorf("identity %q is not an account UUID; a %s forge compares authors by the UUID of the account, such as {0f3b2c1d-aaaa-bbbb-cccc-0123456789ab}", f.Identity, provider.Name)
	}
	return nil
}

// MaxForgeIdentityLength bounds a forge's identity, as the broker does.
const MaxForgeIdentityLength = 255

// forgeIdentityRegex is the broker's rule for a login (providers/registry.py
// `_IDENTITY_RE`): a Bitbucket Cloud account UUID keeps its braces, and a
// Data Center username may hold `@`.
var forgeIdentityRegex = regexp.MustCompile(`^[A-Za-z0-9._@+{}-]{1,255}$`)

// credentialsProblem is why a forge whose provider needs an administrator's
// credential cannot be served, or nil. Without the Secret the broker has no
// token to call the forge with, so a repository on it would be seeded into a
// list the broker then refuses on every call.
//
// The Secret's name is checked too, on every provider that reads it: the
// operator mounts it into the broker's pod, and a name the API server refuses
// there fails the broker Deployment's apply on every reconcile, before the
// status that would say why is written. The CRD refuses it as well; this is
// the same rule for a spec that reached the operator another way.
func (f *ResolvedForge) credentialsProblem(provider *GitProvider) error {
	if !provider.NeedsCredentials {
		return nil
	}
	if f.CredentialsSecret == "" {
		return fmt.Errorf("provider %s needs credentialsRef: a Secret holding the forge's access token under the key %q",
			provider.Name, ForgeCredentialsTokenKey)
	}
	if errs := validation.IsDNS1123Subdomain(f.CredentialsSecret); len(errs) > 0 {
		return fmt.Errorf("credentialsRef.name %q is not a Secret name: %s", f.CredentialsSecret, strings.Join(errs, "; "))
	}
	return nil
}

// ForgeCredentialsTokenKey is the key the operator projects out of a forge's
// credentialsRef Secret, and the file name the broker reads it from.
const ForgeCredentialsTokenKey = "token"

// ForgeCredentialsReadTokenKey is the optional key, in the same Secret, that
// holds a read-only token. The broker uses it only to clone context
// repositories, never on a write route. A Secret without it keeps the broker
// as it was: context repositories clone with no credential.
const ForgeCredentialsReadTokenKey = "read-token"

// ForgeCABundleDefaultKey is the caBundleRef key when none is named, and
// ForgeCABundleFileName is the file the broker reads the bundle from.
const (
	ForgeCABundleDefaultKey = "ca.crt"
	ForgeCABundleFileName   = "ca.crt"
)

// EffectiveNamespace is the namespace a bare repository name is qualified by:
// the repository's own, else its forge's.
func (r *ResolvedRepository) EffectiveNamespace() string {
	if r.Namespace != "" || r.Forge == nil {
		return r.Namespace
	}
	return r.Forge.Namespace
}

// Resolve fully qualifies the repository under its forge's provider rules.
func (r *ResolvedRepository) Resolve() (RepoRef, error) {
	if r.Forge == nil {
		return RepoRef{}, fmt.Errorf("forge %q is not declared in integration.forges", r.ForgeName)
	}
	provider, err := r.Forge.GitProvider()
	if err != nil {
		return RepoRef{}, err
	}
	return provider.ResolveOn(r.Forge.Host, r.Forge.EffectiveScheme(), r.Forge.Port, r.Repository, r.EffectiveNamespace())
}

// ManagedRepoEntry is the gitops-state ConfigMap entry the repository seeds.
func (r *ResolvedRepository) ManagedRepoEntry() (ManagedRepoEntry, error) {
	ref, err := r.Resolve()
	if err != nil {
		return ManagedRepoEntry{}, err
	}
	return ManagedRepoEntry{Type: r.Forge.Provider, URL: r.Forge.RepoURL(ref)}, nil
}

// GitOps returns the repository with role gitops, or nil.
func (ri *ResolvedIntegration) GitOps() *ResolvedRepository {
	if ri == nil {
		return nil
	}
	for _, r := range ri.Repositories {
		if r.Role == RepositoryRoleGitOps {
			return r
		}
	}
	return nil
}

// WithRole returns the repositories with one role, in declaration order.
func (ri *ResolvedIntegration) WithRole(role string) []*ResolvedRepository {
	if ri == nil {
		return nil
	}
	var out []*ResolvedRepository
	for _, r := range ri.Repositories {
		if r.Role == role {
			out = append(out, r)
		}
	}
	return out
}

// PrimaryForge returns the forge of one provider the agent acts for first: the
// forge of the first accepted repository the agent writes to on that provider,
// the GitOps repository before the managed ones; else the first valid forge
// declared with it that names a namespace; else the first valid forge declared
// with it. Nil when no valid forge has the provider.
//
// A GitHub App token is scoped to one organisation, and GITHUB_ORG names one,
// so where several GitHub forges are declared something has to pick; the
// repository the agent's GitOps work lands in is the one that must work.
//
// Only accepted repositories and valid forges count, as for Accepted and the
// egress policy. A refused forge's namespace would otherwise become GITHUB_ORG
// and the minter's primary organisation, and the minter prunes every policy
// outside that organisation: with the webhook off, one mistyped namespace would
// revoke tokens for repositories that were working. A refused GitOps
// repository must not pin the choice to a forge with nothing else to offer
// while another forge has an organisation that would answer.
func (ri *ResolvedIntegration) PrimaryForge(provider string) *ResolvedForge {
	if ri == nil {
		return nil
	}
	for _, role := range writeRoles {
		for _, r := range ri.Accepted(role) {
			if r.Forge != nil && r.Forge.Provider == provider {
				return r.Forge
			}
		}
	}
	var first *ResolvedForge
	for _, f := range ri.Forges {
		if f.Provider != provider || !ri.usable(f) {
			continue
		}
		if f.Namespace != "" {
			return f
		}
		if first == nil {
			first = f
		}
	}
	return first
}

// PrimaryNamespace is the namespace of PrimaryForge(provider): as declared, or
// else the one the first accepted repository the agent writes to on that forge
// implies, the GitOps repository before the managed ones. Only accepted
// repositories count, so a value validation refuses never becomes GITHUB_ORG.
// Context repositories do not count: reading another organisation's repository
// is what they are for.
//
// It is empty when none of that is available, which an empty minter primary
// organisation reads as "accept every organisation". That is legitimate only
// where there is nothing on the forge to scope: an install may declare no
// repository at all. It is empty too while ScopeRefused(provider) holds, so a
// refusal leaves the namespace unset rather than moving it to whatever forge
// or repository validation happened to leave standing.
func (ri *ResolvedIntegration) PrimaryNamespace(provider string) string {
	if ri.ScopeRefused(provider) {
		return ""
	}
	forge := ri.PrimaryForge(provider)
	if forge == nil {
		return ""
	}
	if forge.Namespace != "" {
		return forge.Namespace
	}
	for _, role := range writeRoles {
		for _, r := range ri.Accepted(role) {
			if r.Forge != forge {
				continue
			}
			ref, err := r.Resolve()
			if err != nil {
				continue
			}
			if segments := ref.Segments(); len(segments) >= minNamespacedPathDepth {
				return strings.Join(segments[:len(segments)-1], pathSeparator)
			}
		}
	}
	return ""
}

// ScopeRefused reports that validation refused something the choice of
// PrimaryNamespace(provider) depends on: a forge of that provider, or a
// repository the agent writes to on one. The one declaration a refusal cannot
// move is every forge of the provider valid and naming the same namespace.
//
// The minter prunes every policy outside its primary organisation, and the
// webhook is off by default. Were the choice made from what validation left
// standing, a typo in the GitOps forge's namespace, or in the GitOps
// repository, would move the organisation to another forge's or another
// repository's and revoke the tokens of the repositories that were working.
func (ri *ResolvedIntegration) ScopeRefused(provider string) bool {
	if ri == nil {
		return false
	}
	fixed, declared := true, ""
	for _, f := range ri.Forges {
		if f.Provider != provider {
			continue
		}
		if !ri.usable(f) {
			return true
		}
		if f.Namespace == "" || (declared != "" && f.Namespace != declared) {
			fixed = false
		}
		declared = f.Namespace
	}
	if fixed {
		return false
	}
	_, rejected := ri.check()
	// Only a write repository names the organisation, so only an accepted one
	// can stand in for a refused declaration of the same repository.
	accepted := map[string]bool{}
	for _, r := range ri.Repositories {
		if !rejected[r] && slices.Contains(writeRoles, r.Role) {
			if ref, err := r.Resolve(); err == nil {
				accepted[strings.ToLower(ref.URL())] = true
			}
		}
	}
	// A repository naming no declared forge has no provider to exclude it by,
	// so it counts against every provider: it may be this one's GitOps
	// repository under a mistyped forge name.
	return slices.ContainsFunc(ri.Repositories, func(r *ResolvedRepository) bool {
		return rejected[r] && slices.Contains(writeRoles, r.Role) && (r.Forge == nil || r.Forge.Provider == provider) &&
			!r.restatesAccepted(accepted)
	})
}

// restatesAccepted reports that a refused repository names, by itself, a write
// repository that validation accepted: a second declaration of it, or a full URL of it
// beside a namespace override the grammar refused and the URL never used. Its
// refusal cannot move the organisation, which the accepted one already names.
// It is read without the namespace, which a full URL never uses, and then with
// its effective namespace, so a bare name that qualified to the accepted URL
// and was refused only as a second declaration counts too. A bare name beside
// a refused override does not: the grammar refuses the override again.
func (r *ResolvedRepository) restatesAccepted(accepted map[string]bool) bool {
	if r.Forge == nil || !r.Forge.valid() {
		return false
	}
	provider, err := r.Forge.GitProvider()
	if err != nil {
		return false
	}
	for _, namespace := range []string{"", r.EffectiveNamespace()} {
		if ref, err := provider.ResolveOn(r.Forge.Host, r.Forge.EffectiveScheme(), r.Forge.Port, r.Repository, namespace); err == nil && accepted[strings.ToLower(ref.URL())] {
			return true
		}
	}
	return false
}

// OnRefusedForge returns the repositories withheld because their forge is
// refused: its own fields are invalid, or another credentialed forge already
// holds its host. Problems reports the forge, not them, so a caller that
// explains what is not seeded has to count them itself.
func (ri *ResolvedIntegration) OnRefusedForge() []*ResolvedRepository {
	if ri == nil {
		return nil
	}
	_, shadowed := ri.credentialClaims()
	var withheld []*ResolvedRepository
	for _, r := range ri.Repositories {
		if r.Forge == nil {
			continue
		}
		if _, isShadowed := shadowed[r.Forge]; !ri.usable(r.Forge) || isShadowed {
			withheld = append(withheld, r)
		}
	}
	return withheld
}

// minNamespacedPathDepth is the shortest path from which a namespace can be
// read: one namespace segment and the repository name.
const minNamespacedPathDepth = 2

// Field names in the two spellings of the declaration. Admission reports
// against the field the administrator actually wrote, not the resolved form,
// so a deprecated-alias user is not told about a field they did not set.
const (
	forgesField           = "forges"
	repositoriesField     = "repositories"
	gitHubFieldRoot       = "github"
	gitProviderField      = "provider"
	gitHostField          = "host"
	gitNamespaceField     = "namespace"
	gitCredentialsField   = "credentialsRef"
	gitCABundleField      = "caBundleRef"
	gitSchemeField        = "scheme"
	gitPortField          = "port"
	gitIdentityField      = "identity"
	gitRepositoryField    = "repository"
	gitRepoForgeField     = "forge"
	gitRepoRoleField      = "role"
	gitHubOrgField        = "org"
	gitHubRepoField       = "gitRepo"
	noIndex               = -1
	noRepositorySentinelQ = `"` + NoRepositorySentinel + `"`
)

// IntegrationFieldPath locates a problem under `spec.integration`: a list or
// the alias, an index into the list, and a field of the entry. Index is -1 and
// Field is empty where they do not apply.
// +kubebuilder:object:generate=false
type IntegrationFieldPath struct {
	List  string
	Index int
	Field string
}

// String renders the path the way field.Path does, relative to
// `spec.integration`.
func (p IntegrationFieldPath) String() string {
	var b strings.Builder
	b.WriteString(p.List)
	if p.Index >= 0 {
		fmt.Fprintf(&b, "[%d]", p.Index)
	}
	if p.Field != "" {
		b.WriteString("." + p.Field)
	}
	return b.String()
}

// IntegrationProblem is one field of the declaration its provider refuses.
// +kubebuilder:object:generate=false
type IntegrationProblem struct {
	Path  IntegrationFieldPath
	Value string
	Err   error
}

// forgePath renders the path of one field of a forge in whichever spelling it
// was written. The fields the alias cannot express map onto `github` itself.
func (ri *ResolvedIntegration) forgePath(f *ResolvedForge, field string) IntegrationFieldPath {
	if !ri.FromDeprecatedAlias {
		return IntegrationFieldPath{List: forgesField, Index: f.Index, Field: field}
	}
	if field == gitNamespaceField {
		return IntegrationFieldPath{List: gitHubFieldRoot, Index: noIndex, Field: gitHubOrgField}
	}
	return IntegrationFieldPath{List: gitHubFieldRoot, Index: noIndex}
}

func (ri *ResolvedIntegration) repositoryPath(r *ResolvedRepository, field string) IntegrationFieldPath {
	if !ri.FromDeprecatedAlias {
		return IntegrationFieldPath{List: repositoriesField, Index: r.Index, Field: field}
	}
	if field == gitRepositoryField {
		return IntegrationFieldPath{List: gitHubFieldRoot, Index: noIndex, Field: gitHubRepoField}
	}
	return IntegrationFieldPath{List: gitHubFieldRoot, Index: noIndex}
}

// Problems applies each declared forge's own rules — its hosts, its namespace
// grammar, its path depth — and reports every field that fails, rather than
// stopping at the first. A repository on a forge that is itself invalid is not
// checked: the forge's error is the one to fix, and a second error on every
// repository would bury it.
func (ri *ResolvedIntegration) Problems() []IntegrationProblem {
	problems, _ := ri.check()
	return problems
}

// Accepted returns the repositories with one role that Problems finds nothing
// wrong with, in declaration order: the ones the operator seeds. A repository
// on a forge with a problem is not accepted either, and neither is the second
// of two declarations of one repository. The webhook is off by default, so
// this -- not admission -- is what keeps a refused entry out of the state
// ConfigMap and out of the minter's scopes.
func (ri *ResolvedIntegration) Accepted(role string) []*ResolvedRepository {
	_, rejected := ri.check()
	var out []*ResolvedRepository
	for _, r := range ri.WithRole(role) {
		if !rejected[r] {
			out = append(out, r)
		}
	}
	return out
}

func (ri *ResolvedIntegration) check() ([]IntegrationProblem, map[*ResolvedRepository]bool) {
	if ri == nil {
		return nil, nil
	}
	var problems []IntegrationProblem
	add := func(path IntegrationFieldPath, value string, err error) {
		problems = append(problems, IntegrationProblem{Path: path, Value: value, Err: err})
	}

	_, shadowedBy := ri.credentialClaims()
	conflicts := ri.hostConflicts()
	for _, f := range ri.Forges {
		forgeProblems := f.problems()
		for _, p := range forgeProblems {
			add(ri.forgePath(f, p.field), p.value, p.err)
		}
		if len(forgeProblems) > 0 {
			continue
		}
		if why, conflicted := conflicts[f]; conflicted {
			add(ri.forgePath(f, gitHostField), f.Host, errors.New(why))
			continue
		}
		provider, _ := f.GitProvider()
		if first, shadowed := shadowedBy[f]; shadowed {
			add(ri.forgePath(f, gitHostField), f.Host, fmt.Errorf(
				"%s is already served by %s; the broker holds one credential per host, so declare one forge there and give its token the groups both need",
				provider.canonicalHost(f.Host), ri.forgePath(first, "").String()))
		}
	}

	repoProblems, rejected := ri.checkRepositories(shadowedBy)
	return append(problems, repoProblems...), rejected
}

// checkRepositories is check()'s repository half. shadowedBy is the claims'
// answer: a repository on a shadowed forge is refused with it. Asked with no
// claims at all, it answers which repositories are acceptable for their own
// reasons -- role, namespace, syntax, duplicates -- which is what
// credentialClaims needs to decide whether a forge serves anything, without
// asking the claims it is deciding.
func (ri *ResolvedIntegration) checkRepositories(shadowedBy map[*ResolvedForge]*ResolvedForge) ([]IntegrationProblem, map[*ResolvedRepository]bool) {
	var problems []IntegrationProblem
	rejected := map[*ResolvedRepository]bool{}
	add := func(path IntegrationFieldPath, value string, err error) {
		problems = append(problems, IntegrationProblem{Path: path, Value: value, Err: err})
	}
	// A repository on a shadowed forge is refused with the forge, whose
	// problem is reported against the forge; its own problems are not added.
	shadowedNow := false
	reject := func(r *ResolvedRepository, path IntegrationFieldPath, value string, err error) {
		if !shadowedNow {
			add(path, value, err)
		}
		rejected[r] = true
	}

	gitops := 0
	seen := map[string]int{}
	for _, r := range ri.Repositories {
		shadowedNow = false
		if r.Role == RepositoryRoleGitOps {
			gitops++
			if gitops > 1 {
				reject(r, ri.repositoryPath(r, gitRepoRoleField), r.Role,
					fmt.Errorf("at most one repository may have role %s", RepositoryRoleGitOps))
			}
		} else if r.Role != RepositoryRoleManaged && r.Role != RepositoryRoleContext && r.Role != RepositoryRoleProject {
			reject(r, ri.repositoryPath(r, gitRepoRoleField), r.Role, fmt.Errorf("unsupported role %q; must be one of %s, %s, %s, %s",
				r.Role, RepositoryRoleGitOps, RepositoryRoleManaged, RepositoryRoleContext, RepositoryRoleProject))
		}
		if r.Forge == nil {
			reject(r, ri.repositoryPath(r, gitRepoForgeField), r.ForgeName,
				fmt.Errorf("forge %q is not declared in integration.forges", r.ForgeName))
			continue
		}
		if !ri.usable(r.Forge) {
			// The forge's own problem is reported against the forge.
			rejected[r] = true
			continue
		}
		// A repository on a shadowed forge goes through every check below,
		// with its problems withheld, so it still claims its URL: shadowing
		// then cannot free a later entry this pass would otherwise have
		// refused as its duplicate. That keeps this pass's answer equal to the
		// one credentialClaims measured with no claims, less the shadowed
		// forges' own repositories.
		_, shadowedNow = shadowedBy[r.Forge]
		provider, _ := r.Forge.GitProvider()
		if err := validateDeclaredValue(gitNamespaceField, r.Namespace, MaxGitNamespaceLength); err != nil {
			reject(r, ri.repositoryPath(r, gitNamespaceField), r.Namespace, err)
			continue
		} else if err := provider.ValidateNamespaceOn(r.Forge.Host, r.Namespace); err != nil {
			reject(r, ri.repositoryPath(r, gitNamespaceField), r.Namespace, err)
			continue
		}
		if r.Repository == "" {
			reject(r, ri.repositoryPath(r, gitRepositoryField), r.Repository, errors.New("repository is required"))
			continue
		}
		if r.Repository == NoRepositorySentinel && !ri.FromDeprecatedAlias {
			// The alias has always read it as "no repository", and still does.
			// In a list the way to declare no repository is no entry, and
			// reading it as a bare name would qualify it into a real path.
			reject(r, ri.repositoryPath(r, gitRepositoryField), r.Repository,
				fmt.Errorf("%s is the deprecated github.gitRepo's \"no repository\" value; omit the entry instead",
					noRepositorySentinelQ))
			continue
		}
		if err := validateDeclaredValue(gitRepositoryField, r.Repository, MaxGitRepoURLLength); err != nil {
			reject(r, ri.repositoryPath(r, gitRepositoryField), r.Repository, err)
			continue
		}
		ref, err := r.Resolve()
		if err != nil {
			reject(r, ri.repositoryPath(r, gitRepositoryField), r.Repository,
				fmt.Errorf("invalid %s repository %q: %w", provider.Name, r.Repository, err))
			continue
		}
		// One repository in two roles would be seeded into two of managed_repos,
		// context_repos and project_repos, and the minter would render it one scope or the
		// other depending on which list it read first.
		key := strings.ToLower(ref.URL())
		if first, dup := seen[key]; dup {
			reject(r, ri.repositoryPath(r, gitRepositoryField), r.Repository,
				fmt.Errorf("repository %s is already declared at %s", ref.URL(),
					ri.repositoryPath(ri.Repositories[first], "").String()))
			continue
		}
		// An entry refused for its role is still checked for everything else,
		// but it claims no URL: a later entry naming the same repository in a
		// role that is accepted is not its duplicate.
		if !rejected[r] {
			seen[key] = r.Index
		}
		if shadowedNow {
			rejected[r] = true
		}
	}
	return problems, rejected
}

// Warnings are declarations that are valid but do nothing.
func (ri *ResolvedIntegration) Warnings() []string {
	if ri == nil {
		return nil
	}
	var warnings []string
	_, rejected := ri.check()
	_, shadowedBy := ri.credentialClaims()
	accepted := func(r *ResolvedRepository) bool { return !rejected[r] }
	for _, f := range ri.Forges {
		// A shadowed forge is refused for its host, which says why the broker
		// is not given it; "serves nothing" would send the administrator after
		// a namespace instead.
		_, shadowed := shadowedBy[f]
		if provider, err := f.GitProvider(); err == nil && provider.NeedsCredentials && ri.usable(f) && !shadowed && len(ri.servedNamespaces(f, accepted)) == 0 {
			warnings = append(warnings, fmt.Sprintf(
				"spec.integration.%s names no namespace and no accepted repository, so the broker is not given it: a %s token is never served for a whole host by implication",
				ri.forgePath(f, ""), provider.Name))
		}
		if f.CredentialsSecret != "" && f.Provider == GitProviderGitHub {
			warnings = append(warnings, fmt.Sprintf(
				"spec.integration.%s is ignored for provider %s: GitHub credentials come from the install's GitHub App through the token minter",
				ri.forgePath(f, gitCredentialsField), GitProviderGitHub))
		}
		if f.Scheme == ForgeSchemeHTTP && f.valid() {
			warnings = append(warnings, fmt.Sprintf(
				"spec.integration.%s is http: the forge token and repository contents cross the network unencrypted; use it only for a forge inside the cluster",
				ri.forgePath(f, gitSchemeField)))
		}
	}
	return warnings
}

// ForgeCredentialVolumePrefix and ForgeCAVolumePrefix start the names of the
// volumes the operator mounts a forge's credentialsRef and caBundleRef Secrets
// on.
const (
	ForgeCredentialVolumePrefix = "vcs-forge-credentials-" // #nosec G101 -- Volume name prefix, not a credential
	ForgeCAVolumePrefix         = "vcs-forge-ca-"
)

// IsForgeCredentialVolumeName reports whether name uses a prefix reserved
// for forge credential or CA volumes.
func IsForgeCredentialVolumeName(name string) bool {
	if strings.HasPrefix(name, ForgeCredentialVolumePrefix) || strings.HasPrefix(name, ForgeCAVolumePrefix) {
		return true
	}
	for _, prefix := range ReservedVolumePrefixes {
		if strings.HasPrefix(name, prefix) {
			return true
		}
	}
	return false
}

// ForgeCredentialSecretNames returns the Secret names referenced by
// credentialed forges' credentialsRef in the integration spec, in declaration
// order without duplicates. CA bundle Secrets (caBundleRef) hold public root
// certificates and are intentionally excluded so user-authored containers or
// volumes that also trust the internal CA are not refused.
func (in *IntegrationSpec) ForgeCredentialSecretNames() []string {
	resolved, err := in.ResolveGit()
	if err != nil || resolved == nil {
		return nil
	}
	var out []string
	for _, f := range resolved.Forges {
		provider, err := f.GitProvider()
		if err != nil {
			continue
		}
		if f.CredentialsSecret != "" && provider.NeedsCredentials {
			if !slices.Contains(out, f.CredentialsSecret) {
				out = append(out, f.CredentialsSecret)
			}
		}
	}
	return out
}

// ForgeCredentialRoutes lists the ways a user-authored volume would mount a
// Secret named by a self-managed forge's credentialsRef, either as a `secret`
// volume or as a projected `secret` source.
func (in *IntegrationSpec) ForgeCredentialRoutes(v corev1.Volume) []BusCredentialRoute {
	forgeSecrets := in.ForgeCredentialSecretNames()
	if len(forgeSecrets) == 0 {
		return nil
	}
	var routes []BusCredentialRoute
	if v.Secret != nil && slices.Contains(forgeSecrets, v.Secret.SecretName) {
		routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteSecret, Source: BusCredentialRouteVolumeSource, Secret: v.Secret.SecretName})
	}
	if v.Projected != nil {
		for i, src := range v.Projected.Sources {
			if src.Secret != nil && slices.Contains(forgeSecrets, src.Secret.Name) {
				routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteSecret, Source: i, Secret: src.Secret.Name})
			}
		}
	}
	return routes
}

// ValidateGit is ResolveGit followed by Problems, joined into one error — the
// whole check on the forge declaration, for the reconcile-time callers that
// want it as one call. Admission uses Problems directly, to report per field.
func (in *IntegrationSpec) ValidateGit() error {
	resolved, err := in.ResolveGit()
	if err != nil {
		return err
	}
	var errs []error
	for _, p := range resolved.Problems() {
		errs = append(errs, fmt.Errorf("integration.%s: %w", p.Path, p.Err))
	}
	return errors.Join(errs...)
}

// ForgeEgressPatterns derives the forge half of the operator's FQDN egress
// allowlist from the declaration, rather than listing hosts where the policy is
// written.
//
// GitHub is always included. A repository can be registered in the
// gitops-state ConfigMap without being declared, an install with no
// declaration at all still reaches GitHub today, and a declaration that fails
// validation must not be the thing that takes egress away from a running
// install — the reconcile warning and the webhook are how that gets fixed, not
// a pod that silently loses its forge. So GitHub's patterns come first, and
// each declared forge whose own fields are valid adds its patterns to them.
func ForgeEgressPatterns(in *IntegrationSpec) []string {
	github, err := LookupGitProvider(GitProviderGitHub)
	if err != nil {
		// The registry always carries GitHub; a table without it is a build
		// defect, and gitspec_test.go fails on it.
		panic(err)
	}
	patterns := github.EgressPatterns("")
	resolved, err := in.ResolveGit()
	if err != nil || resolved == nil {
		return patterns
	}
	seen := make(map[string]bool, len(patterns))
	for _, p := range patterns {
		seen[p] = true
	}
	for _, f := range resolved.Forges {
		if !resolved.usable(f) {
			continue
		}
		provider, _ := f.GitProvider()
		for _, p := range provider.EgressPatterns(f.Host) {
			if !seen[p] {
				seen[p] = true
				patterns = append(patterns, p)
			}
		}
	}
	// The install's GitHub host stays reachable while the forge that
	// declares it is refused for another field, as the broker keeps serving
	// it (gitHubBrokerForge): a refusal must not take egress away.
	if host := resolved.GitHubHost(); host != github.DefaultHost && !seen[host] {
		patterns = append(patterns, host)
	}
	return patterns
}

// BrokerForge is one entry of the forge configuration the credential broker
// builds its forges from (VCS_FORGES_CONFIG). The JSON names are the broker's:
// `providers.registry.load_forge_entries` reads them.
// +kubebuilder:object:generate=false
type BrokerForge struct {
	// Name is the declared forge's name, which the operator mounts its
	// credential under. Not read by the broker.
	Name     string `json:"-"`
	Provider string `json:"provider"`
	Host     string `json:"host"`
	Scheme   string `json:"scheme,omitempty"`
	Port     int32  `json:"port,omitempty"`
	// CredentialsSecret is the Secret the token is projected from. Not read by
	// the broker, which is handed the file instead.
	CredentialsSecret string `json:"-"`
	TokenPath         string `json:"tokenPath,omitempty"`
	// ReadTokenPath is where the broker reads the forge's read-only token,
	// set beside TokenPath. The file is there only when the Secret carries
	// the key; the broker checks for it on each call.
	ReadTokenPath string `json:"readTokenPath,omitempty"`
	// CABundleSecret and CABundleKey are the Secret key the CA bundle
	// is projected from. The broker reads the file at CAFile; it is handed the
	// two names too, so that a missing file is answered with what to create.
	CABundleSecret string `json:"caSecret,omitempty"`
	CABundleKey    string `json:"caKey,omitempty"`
	// CAFile is where the broker reads the forge's CA bundle, when the forge
	// names one in caBundleRef.
	CAFile string `json:"caFile,omitempty"`
	// AllowedPaths is never empty on an entry BrokerForges makes for a
	// credentialed forge, and absent on GitHub's, whose minter scopes it.
	AllowedPaths []string `json:"allowedPaths,omitempty"`
	// Identity is the login the forge's credential acts as, when the forge
	// declares one. The broker answers it for `identity` with no call.
	Identity string `json:"identity,omitempty"`
}

// BrokerForges is the forge configuration this declaration hands the
// credential broker, or nil when it needs none.
//
// Nil -- no configuration at all -- is what keeps a github.com-only install
// exactly as it was: the broker builds GitHub alone when nothing names a
// configuration. A valid forge of a provider that needs an administrator's
// credential makes one, and so does a GitHub forge at a GitHub Enterprise
// Server host; GitHub is always the first entry, at the install's one GitHub
// host (GitHubHost), with the CA bundle a GitHub forge there names. A configuration is the broker's whole answer, and an install that
// declares a GitLab forge still carries its GitHub App and may have GitHub
// repositories registered in the gitops-state ConfigMap by hand; dropping
// GitHub from the broker would leave those served by nothing. ForgeEgressPatterns
// keeps GitHub for the same reason.
//
// One entry per host. The broker refuses two forges claiming a host, so a
// second declaration at a host already listed is dropped here, where the
// first one keeps it, rather than crash-looping the broker.
//
// tokenDir is where the operator mounts the forge credentials; each forge's
// token is <tokenDir>/<forge name>/token, and its optional read-only token is
// <tokenDir>/<forge name>/read-token. caDir is where it mounts the CA
// bundles; a forge's is <caDir>/<forge name>/ca.crt.
func (ri *ResolvedIntegration) BrokerForges(tokenDir, caDir string) []BrokerForge {
	if ri == nil {
		return nil
	}
	github, err := LookupGitProvider(GitProviderGitHub)
	if err != nil {
		panic(err) // the registry always carries GitHub; see ForgeEgressPatterns
	}
	// GitHub's entry never carries allowedPaths: its minter scopes it, and
	// the broker refuses the field there.
	out := []BrokerForge{ri.gitHubBrokerForge(caDir)}
	claims, _ := ri.credentialClaims()
	_, rejected := ri.check()
	for _, f := range claims {
		provider, _ := f.GitProvider()
		// The broker serves what the status accepted, not everything that
		// resolves: a repository refused for its role, or as a second
		// declaration, widens nothing. A forge left with no group serves
		// nothing and gets no entry -- an empty list would be the whole host.
		allowed := ri.servedNamespaces(f, func(r *ResolvedRepository) bool { return !rejected[r] })
		if len(allowed) == 0 {
			continue
		}
		entry := BrokerForge{
			Name:              f.Name,
			Provider:          provider.Name,
			Host:              provider.canonicalHost(f.Host),
			Port:              f.Port,
			CredentialsSecret: f.CredentialsSecret,
			TokenPath:         tokenDir + pathSeparator + f.Name + pathSeparator + ForgeCredentialsTokenKey,
			ReadTokenPath:     tokenDir + pathSeparator + f.Name + pathSeparator + ForgeCredentialsReadTokenKey,
			AllowedPaths:      allowed,
			Identity:          f.Identity,
		}
		if f.Scheme != "" && f.Scheme != DefaultForgeScheme {
			entry.Scheme = f.Scheme
		}
		if f.CABundleSecret != "" {
			entry.CABundleSecret = f.CABundleSecret
			entry.CABundleKey = f.CABundleKey
			entry.CAFile = caDir + pathSeparator + f.Name + pathSeparator + ForgeCABundleFileName
		}
		out = append(out, entry)
	}
	if len(out) == 1 && out[0].Host == github.DefaultHost && out[0].CAFile == "" {
		return nil
	}
	return out
}

// gitHubBrokerForge is the broker's GitHub entry: the install's GitHub host,
// and the CA bundle the first GitHub forge there names, if any. caBundleProblem
// refuses a CA bundle at github.com, so the entry for github.com never carries
// one and is what it was before GitHub Enterprise Server.
func (ri *ResolvedIntegration) gitHubBrokerForge(caDir string) BrokerForge {
	entry := BrokerForge{Provider: GitProviderGitHub, Host: ri.GitHubHost()}
	held, _ := ri.firstGitHubHost()
	for _, f := range ri.Forges {
		if f.Provider != GitProviderGitHub || f.CABundleSecret == "" {
			continue
		}
		// The forge that holds the host keeps its CA while another of its
		// fields is refused, so the broker still trusts the instance.
		provider, _ := f.GitProvider()
		if !ri.usable(f) && (f != held || f.caBundleProblem(provider) != nil) {
			continue
		}
		entry.Name = f.Name
		entry.CABundleSecret = f.CABundleSecret
		entry.CABundleKey = f.CABundleKey
		entry.CAFile = caDir + pathSeparator + f.Name + pathSeparator + ForgeCABundleFileName
		break
	}
	return entry
}

// servedNamespaces is the groups a forge serves: its declared namespace and
// the namespace of every repository declared on it that resolves and that
// keep admits, sorted and without repeats. The broker refuses a repository
// outside them before the token is spent, which is the only narrowing a
// GitLab token gets after it is created.
//
// credentialClaims asks it with the repositories acceptable for their own
// reasons (checkRepositories with no claims), because check() asks
// credentialClaims and so cannot be asked back; BrokerForges and Warnings ask
// it with the accepted ones. The two sets differ only by shadowing, which
// removes whole forges, so a forge serves something by one measure exactly
// when it does by the other.
func (ri *ResolvedIntegration) servedNamespaces(f *ResolvedForge, keep func(*ResolvedRepository) bool) []string {
	seen := map[string]bool{}
	if f.Namespace != "" {
		seen[strings.Trim(f.Namespace, pathSeparator)] = true
	}
	for _, r := range ri.Repositories {
		if r.Forge != f || !keep(r) {
			continue
		}
		ref, err := r.Resolve()
		if err != nil {
			continue
		}
		segments := ref.Segments()
		seen[strings.Join(segments[:len(segments)-1], pathSeparator)] = true
	}
	namespaces := make([]string, 0, len(seen))
	for namespace := range seen {
		namespaces = append(namespaces, namespace)
	}
	slices.Sort(namespaces)
	return namespaces
}

// credentialClaims is the one rule for which credentialed forge holds each
// host, used by both check() -- which refuses the rest -- and BrokerForges --
// which hands the claimants to the broker. A forge claims its host when its
// own fields are valid and it serves something; the first in declaration
// order wins, and each later valid forge at that host is shadowed by it.
// A forge that is invalid, or serves nothing, claims nothing, so it can
// neither be handed to the broker nor shadow one that could.
func (ri *ResolvedIntegration) credentialClaims() ([]*ResolvedForge, map[*ResolvedForge]*ResolvedForge) {
	if ri == nil {
		return nil, nil
	}
	var claims []*ResolvedForge
	byHost := map[string]*ResolvedForge{}
	shadowed := map[*ResolvedForge]*ResolvedForge{}
	// What a forge serves is measured by the repositories acceptable for
	// their own reasons, the same set BrokerForges and Warnings measure it by
	// once shadowing is applied: a forge whose only repository is refused
	// serves nothing, so it neither reaches the broker nor shadows a forge
	// that would.
	_, ownRejected := ri.checkRepositories(nil)
	acceptable := func(r *ResolvedRepository) bool { return !ownRejected[r] }
	for _, f := range ri.Forges {
		provider, err := f.GitProvider()
		if err != nil || !provider.NeedsCredentials || !ri.usable(f) || len(ri.servedNamespaces(f, acceptable)) == 0 {
			continue
		}
		host := provider.canonicalHost(f.Host)
		if first, taken := byHost[host]; taken {
			shadowed[f] = first
			continue
		}
		byHost[host] = f
		claims = append(claims, f)
	}
	return claims, shadowed
}
