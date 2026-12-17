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

// unattended_repository.go — how one repository item of an entry of
// `spec.schedules.unattendedWrites` resolves against the forge declaration.
//
// An item names its forge, its host and its path. The forge is read from the
// item by its name and is never found by the host. An item gets a row only
// where a forge of that name is declared, has the host of the item, and is
// the forge that the operator uses for that host, and where the path is a
// repository of that forge by the rules of its provider. In each other case
// it gets no row, and the error says why. See
// docs/designs/unattended-write-permit.md.

import (
	"fmt"
	"slices"
)

// UnattendedRepositoryRow is one repository item that resolved.
// +kubebuilder:object:generate=false
type UnattendedRepositoryRow struct {
	// Forge is the name of the forge, as the item names it.
	Forge string
	// Provider is the provider of that forge.
	Provider string
	// Host is the canonical host of that forge.
	Host string
	// Path is the path of the repository on that host, as the item has it.
	Path string
}

// UnattendedRepository resolves one repository item of an entry of
// spec.schedules.unattendedWrites: the forge by its name, never by the host.
// It returns the row of the item, or an error that says why the item has no
// row.
func (ri *ResolvedIntegration) UnattendedRepository(forge, host, path string) (UnattendedRepositoryRow, error) {
	return ri.UnattendedRepositoryResolver()(forge, host, path)
}

// UnattendedRepositoryResolver is UnattendedRepository for the items of one
// pass: it reads the forge entries of the broker one time.
func (ri *ResolvedIntegration) UnattendedRepositoryResolver() func(forge, host, path string) (UnattendedRepositoryRow, error) {
	entries := ri.BrokerForges("", "")
	return func(forge, host, path string) (UnattendedRepositoryRow, error) {
		return ri.unattendedRepository(entries, forge, host, path)
	}
}

// unattendedRepository is UnattendedRepository with entries as BrokerForges.
func (ri *ResolvedIntegration) unattendedRepository(entries []BrokerForge, forge, host, path string) (UnattendedRepositoryRow, error) {
	if forge == "" || host == "" || path == "" {
		return UnattendedRepositoryRow{}, fmt.Errorf("a repository names its forge, its host and its path")
	}
	f := ri.forgeNamed(forge)
	if f == nil {
		return UnattendedRepositoryRow{}, fmt.Errorf("no forge named %q is declared in spec.integration", forge)
	}
	provider, err := f.GitProvider()
	if err != nil {
		return UnattendedRepositoryRow{}, fmt.Errorf("the forge %q cannot be served: %w", forge, err)
	}
	// The host of the item, by the provider of the forge that the item names:
	// each spelling of one host is one host, as for the declaration.
	canonical := provider.canonicalHost(f.Host)
	if provider.canonicalHost(host) != canonical {
		return UnattendedRepositoryRow{}, fmt.Errorf("the forge %q is at host %s, not at %q", forge, canonical, host)
	}
	if !ri.servesHost(entries, f, provider, canonical) {
		return UnattendedRepositoryRow{}, fmt.Errorf("the forge %q is not the forge that the operator uses for host %s", forge, canonical)
	}
	// The provider's own rules for a repository on this forge, with no
	// namespace to qualify a bare name. The path that comes back must be the
	// path of the item: a first part that reads as a host, or a `.git` end
	// that the parser drops, is another path than the item wrote.
	ref, err := provider.ResolveOn(f.Host, f.EffectiveScheme(), f.Port, path, "")
	if err != nil {
		return UnattendedRepositoryRow{}, fmt.Errorf("the path %q is not a repository of the forge %q: %w", path, forge, err)
	}
	if ref.Path != path {
		return UnattendedRepositoryRow{}, fmt.Errorf("the path %q is not a repository of the forge %q: it reads as %q", path, forge, ref.Path)
	}
	return UnattendedRepositoryRow{Forge: f.Name, Provider: provider.Name, Host: canonical, Path: path}, nil
}

// forgeNamed is the declared forge of that name, or nil. The deprecated alias
// declares one forge, named deprecatedAliasForgeName.
func (ri *ResolvedIntegration) forgeNamed(name string) *ResolvedForge {
	if ri == nil {
		return nil
	}
	for _, f := range ri.Forges {
		if f.Name == name {
			return f
		}
	}
	return nil
}

// servesHost reports whether f is the forge that the operator uses for its
// canonical host. entries is BrokerForges. For a provider with a credential,
// that is the forge of the first entry for the host: the entry of the forge
// that holds the host by credentialClaims and serves something. A GitHub
// forge can be served, and its host is the install's one GitHub host.
func (ri *ResolvedIntegration) servesHost(entries []BrokerForge, f *ResolvedForge, provider *GitProvider, canonical string) bool {
	if !provider.NeedsCredentials {
		return provider.Name == GitProviderGitHub && ri.usable(f) && ri.GitHubHost() == canonical
	}
	first := slices.IndexFunc(entries, func(entry BrokerForge) bool { return entry.Host == canonical })
	return first >= 0 && entries[first].Name == f.Name && entries[first].Provider == provider.Name
}
