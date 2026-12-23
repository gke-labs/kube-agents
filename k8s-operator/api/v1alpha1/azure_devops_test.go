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

import (
	"encoding/json"
	"strings"
	"testing"
)

func azureDevOpsProvider(t *testing.T) *GitProvider {
	t.Helper()
	provider, err := lookupGitProvider(GitProviderAzureDevOps, gitProviders)
	if err != nil {
		t.Fatalf("lookupGitProvider(%s) = %v", GitProviderAzureDevOps, err)
	}
	return provider
}

func adoForge(name, host, namespace string) ForgeSpec {
	return ForgeSpec{
		Name:           name,
		Provider:       GitProviderAzureDevOps,
		Host:           host,
		Namespace:      namespace,
		CredentialsRef: &ForgeCredentialsRef{Name: name + "-token"},
	}
}

func TestAzureDevOpsProviderIsAvailable(t *testing.T) {
	for _, name := range []string{GitProviderAzureDevOps, " Azure-DevOps "} {
		if _, err := LookupGitProvider(name); err != nil {
			t.Errorf("LookupGitProvider(%q) = %v, expected the provider", name, err)
		}
	}
	spec := &IntegrationSpec{
		Forges: []ForgeSpec{
			adoForge("ado", "", "myorg/myproj"),
			adoForge("ado-server", "ado.example.com", "DefaultCollection"),
		},
		Repositories: []RepositorySpec{
			repo("ado", "infra", RepositoryRoleGitOps),
			repo("ado-server", "platform/apps", RepositoryRoleManaged),
		},
	}
	resolved, err := spec.ResolveGit()
	if err != nil {
		t.Fatal(err)
	}
	if paths := problemPaths(resolved); len(paths) != 0 {
		t.Errorf("Problems() = %v, expected none", paths)
	}
	names := map[string]bool{}
	for _, forge := range resolved.BrokerForges("/t", "/c") {
		names[forge.Name] = true
	}
	if !names["ado"] || !names["ado-server"] {
		t.Errorf("BrokerForges() names %v, expected entries for both Azure DevOps forges", names)
	}
	egress := strings.Join(ForgeEgressPatterns(spec), ",")
	for _, host := range []string{"dev.azure.com", "*.dev.azure.com", "ado.example.com"} {
		if !strings.Contains(egress, host) {
			t.Errorf("ForgeEgressPatterns() = %s, expected %s", egress, host)
		}
	}
	if got := resolved.Accepted(RepositoryRoleGitOps); len(got) != 1 {
		t.Errorf("Accepted(gitops) = %v, expected the Azure DevOps repository", got)
	}
}

func TestAzureDevOpsResolvesThreeLevelAndGitURLs(t *testing.T) {
	provider := azureDevOpsProvider(t)
	for repository, want := range map[string]string{
		"https://dev.azure.com/myorg/myproj/_git/infra":       "https://dev.azure.com/myorg/myproj/infra",
		"https://dev.azure.com/myorg/myproj/_git/infra.git":   "https://dev.azure.com/myorg/myproj/infra",
		"https://myorg@dev.azure.com/myorg/myproj/_git/infra": "https://dev.azure.com/myorg/myproj/infra",
		"https://dev.azure.com/myorg/_git/myproj":             "https://dev.azure.com/myorg/myproj/myproj",
		"dev.azure.com/myorg/myproj/_git/infra":               "https://dev.azure.com/myorg/myproj/infra",
		"dev.azure.com/myorg/myproj/infra":                    "https://dev.azure.com/myorg/myproj/infra",
		"myorg/myproj/_git/infra":                             "https://dev.azure.com/myorg/myproj/infra",
		"myorg/myproj/infra":                                  "https://dev.azure.com/myorg/myproj/infra",
		"infra":                                               "https://dev.azure.com/myorg/myproj/infra",
	} {
		ref, err := provider.Resolve("", repository, "myorg/myproj")
		if err != nil {
			t.Errorf("Resolve(%q) = %v", repository, err)
			continue
		}
		if ref.URL() != want {
			t.Errorf("Resolve(%q) = %q, expected %q", repository, ref.URL(), want)
		}
	}
	// Org-only namespace qualifies a two-segment <project>/<repo> path.
	ref, err := provider.Resolve("", "myproj/infra", "myorg")
	if err != nil {
		t.Fatalf("Resolve(myproj/infra, myorg) = %v", err)
	}
	if ref.URL() != "https://dev.azure.com/myorg/myproj/infra" {
		t.Errorf("Resolve(myproj/infra, myorg) = %q", ref.URL())
	}
	// Self-hosted Azure DevOps Server.
	ref, err = provider.Resolve("ado.example.com", "https://ado.example.com/DefaultCollection/myproj/_git/infra", "")
	if err != nil {
		t.Fatalf("Resolve(Server URL) = %v", err)
	}
	if ref.URL() != "https://ado.example.com/DefaultCollection/myproj/infra" {
		t.Errorf("Resolve(Server URL) = %q", ref.URL())
	}
	for _, repository := range []string{
		"myorg/infra",                                  // only 2 segments without org namespace
		"myorg/myproj/extra/infra",                     // 4 segments without _git
		"https://github.com/myorg/myproj/r",            // another forge's host
		"https://ado.example.com/o/p/r",                // Server host on cloud forge
		"https://dev.azure.com/myorg/myproj/_git/_git", // reserved _git as repo name after collapse
		"myorg/myproj/_git",                            // reserved _git as repo name
		"https://dev.azure.com/myorg/myproj/_GIT",      // reserved _git (uppercase) as repo name
	} {
		if ref, err := provider.Resolve("", repository, ""); err == nil {
			t.Errorf("Resolve(%q) = %q, expected a refusal", repository, ref.URL())
		}
	}
	if ref, err := provider.Resolve("", "_git", "myorg/myproj"); err == nil {
		t.Errorf("Resolve(%q, %q) = %q, expected a refusal", "_git", "myorg/myproj", ref.URL())
	}
	for _, ns := range []string{"myorg", "myorg/myproj", "DefaultCollection/My_Project-1"} {
		if err := provider.ValidateNamespace(ns); err != nil {
			t.Errorf("ValidateNamespace(%q) = %v", ns, err)
		}
	}
	for _, ns := range []string{"myorg/myproj/extra", "-myorg", "myorg.", "myorg/", "myorg.git", "myorg/myproj.git", "MYORG.GIT"} {
		if err := provider.ValidateNamespace(ns); err == nil {
			t.Errorf("ValidateNamespace(%q) accepted invalid namespace", ns)
		}
	}
}

func TestAzureDevOpsHostCABundleAndCredentialsRules(t *testing.T) {
	provider := azureDevOpsProvider(t)
	for _, host := range []string{"", "dev.azure.com", "DEV.AZURE.COM", "ado.example.com"} {
		if err := provider.ValidateHost(host); err != nil {
			t.Errorf("ValidateHost(%q) = %v", host, err)
		}
	}
	for _, host := range []string{
		"sub.dev.azure.com", "acme.visualstudio.com", "github.com", "gitlab.com", "bitbucket.org",
		"ado.example.com:8443", "ado.example.com/tfs",
	} {
		if err := provider.ValidateHost(host); err == nil {
			t.Errorf("ValidateHost(%q) accepted a disallowed host", host)
		}
	}
	for _, ns := range []string{"_git", "myorg/_git", "myorg/_GIT"} {
		if err := provider.ValidateNamespace(ns); err == nil {
			t.Errorf("ValidateNamespace(%q) accepted reserved _git segment", ns)
		}
	}
	// Other self-managed providers refuse Azure DevOps domains.
	for _, name := range []string{GitProviderGitHub, GitProviderGitLab, GitProviderBitbucketDataCenter} {
		other, err := LookupGitProvider(name)
		if err != nil {
			t.Fatal(err)
		}
		for _, host := range []string{"dev.azure.com", "acme.visualstudio.com"} {
			if err := other.ValidateHost(host); err == nil {
				t.Errorf("%s accepted Azure DevOps host %q", name, host)
			}
		}
	}
	for name, tc := range map[string]struct {
		forge ForgeSpec
		path  string
		want  string
	}{
		"no credential": {
			ForgeSpec{Name: "ado", Provider: GitProviderAzureDevOps, Namespace: "myorg"},
			"forges[0].credentialsRef", "needs credentialsRef",
		},
		"CA bundle on default host": {
			func() ForgeSpec {
				f := adoForge("ado", "", "myorg")
				f.CABundleRef = &ForgeCABundleRef{Name: "ado-ca"}
				return f
			}(),
			"forges[0].caBundleRef", "public CAs",
		},
		"CA bundle on explicit dev.azure.com": {
			func() ForgeSpec {
				f := adoForge("ado", "dev.azure.com", "myorg")
				f.CABundleRef = &ForgeCABundleRef{Name: "ado-ca"}
				return f
			}(),
			"forges[0].caBundleRef", "public CAs",
		},
	} {
		resolved, _ := (&IntegrationSpec{Forges: []ForgeSpec{tc.forge}}).ResolveGit()
		if got := problemPaths(resolved)[tc.path]; !strings.Contains(got, tc.want) {
			t.Errorf("%s: Problems()[%s] = %q, expected %q", name, tc.path, got, tc.want)
		}
	}
	// CA bundle on custom Azure DevOps Server host is accepted.
	server := adoForge("ado-server", "ado.example.com", "DefaultCollection/myproj")
	server.CABundleRef = &ForgeCABundleRef{Name: "ado-ca"}
	server.Identity = "agent@example.com"
	resolved, _ := (&IntegrationSpec{Forges: []ForgeSpec{server}}).ResolveGit()
	if got := problemPaths(resolved); len(got) != 0 {
		t.Errorf("Problems() = %v for valid Server forge with caBundleRef and identity", got)
	}
}

func TestBrokerForgesCarriesAzureDevOps(t *testing.T) {
	cloud := adoForge("ado", "", "myorg/myproj")
	cloud.Identity = "agent@example.com"
	server := adoForge("ado-server", "ADO.Example.com", "DefaultCollection")
	server.CABundleRef = &ForgeCABundleRef{Name: "ado-ca"}
	spec := &IntegrationSpec{
		Forges: []ForgeSpec{cloud, server},
		Repositories: []RepositorySpec{
			repo("ado", "infra", RepositoryRoleGitOps),
			repo("ado-server", "platform/apps", RepositoryRoleManaged),
		},
	}
	resolved, err := spec.ResolveGit()
	if err != nil {
		t.Fatal(err)
	}
	if problems := resolved.Problems(); len(problems) != 0 {
		t.Fatalf("Problems() = %v, expected none", problems)
	}
	forges := resolved.BrokerForges("/t", "/c")
	if len(forges) != 3 {
		t.Fatalf("BrokerForges() = %+v, expected GitHub and two Azure DevOps forges", forges)
	}
	data, _ := json.Marshal(forges[1:])
	want := `[{"provider":"azure-devops","host":"dev.azure.com","tokenPath":"/t/ado/token","readTokenPath":"/t/ado/read-token","allowedPaths":["myorg/myproj"],"identity":"agent@example.com"},` +
		`{"provider":"azure-devops","host":"ado.example.com","tokenPath":"/t/ado-server/token","readTokenPath":"/t/ado-server/read-token","caSecret":"ado-ca","caKey":"ca.crt","caFile":"/c/ado-server/ca.crt","allowedPaths":["DefaultCollection","DefaultCollection/platform"]}]`
	if string(data) != want {
		t.Errorf("BrokerForges()[1:] =\n%s\nexpected\n%s", data, want)
	}
}

func TestAzureDevOpsIdentityValidation(t *testing.T) {
	t.Parallel()
	for _, valid := range []string{"agent@example.com", "0f3b2c1d-aaaa-bbbb-cccc-0123456789ab"} {
		spec := &IntegrationSpec{
			Forges: []ForgeSpec{{
				Name:           "ado",
				Provider:       GitProviderAzureDevOps,
				Namespace:      "myorg/myproj",
				CredentialsRef: &ForgeCredentialsRef{Name: "ado-token"},
				Identity:       valid,
			}},
		}
		resolved, err := spec.ResolveGit()
		if err != nil {
			t.Fatalf("ResolveGit(%q) error = %v", valid, err)
		}
		if problems := resolved.Problems(); len(problems) != 0 {
			t.Errorf("Problems(%q) = %v, expected none", valid, problems)
		}
	}
	for _, invalid := range []string{"{0f3b2c1d-aaaa-bbbb-cccc-0123456789ab}", "user{1}"} {
		spec := &IntegrationSpec{
			Forges: []ForgeSpec{{
				Name:           "ado",
				Provider:       GitProviderAzureDevOps,
				Namespace:      "myorg/myproj",
				CredentialsRef: &ForgeCredentialsRef{Name: "ado-token"},
				Identity:       invalid,
			}},
		}
		resolved, err := spec.ResolveGit()
		if err != nil {
			t.Fatalf("ResolveGit(%q) error = %v", invalid, err)
		}
		if problems := resolved.Problems(); len(problems) == 0 {
			t.Errorf("expected problem for invalid Azure DevOps identity %q, got none", invalid)
		}
	}
}
