package webhook

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The token minter's size limit at admission: a save whose GitHub
// repositories the minter policy ConfigMap cannot hold is refused. Every
// repository here is synthetic.

const (
	minterLimitRepositoriesPath = "spec.integration.repositories"
	minterLimitOrg              = "limit-org"
	// minterLimitFits and minterLimitOver are list lengths either side of
	// what the padded template below lets the ConfigMap hold (about 250).
	minterLimitFits = 200
	minterLimitOver = 300
)

// minterLimitTemplate is a base policy padded to about 4 KiB, so a few
// hundred repositories reach the ConfigMap's 1 MiB of data.
var minterLimitTemplate = "version: 'minty.abcxyz.dev/v2'\n# " + strings.Repeat("p", 4096) + `
scope:
  platform-agent-scope:
    repositories:
      - 'x'
`

func minterLimitConfigMap() *corev1.ConfigMap {
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "github-token-minter-config", Namespace: "default"},
		Data:       map[string]string{"default.yaml": minterLimitTemplate},
	}
}

func minterLimitRepositories(forge string, n int) []agentv1alpha1.RepositorySpec {
	repos := make([]agentv1alpha1.RepositorySpec, 0, n)
	for i := range n {
		role := agentv1alpha1.RepositoryRoleManaged
		if i == 0 {
			role = agentv1alpha1.RepositoryRoleGitOps
		}
		repos = append(repos, agentv1alpha1.RepositorySpec{Forge: forge, Repository: fmt.Sprintf("repo-%05d", i), Role: role})
	}
	return repos
}

func minterLimitGitHubAgent(n int) *agentv1alpha1.PlatformAgent {
	agent := storageAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges:       []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: minterLimitOrg}},
		Repositories: minterLimitRepositories("github", n),
	}}
	return agent
}

// minterLimitState is the gitops-state ConfigMap of an install whose lists
// already hold n GitHub repositories.
func minterLimitState(t *testing.T, n int) *corev1.ConfigMap {
	t.Helper()
	entries := make([]map[string]string, 0, n)
	for i := range n {
		entries = append(entries, map[string]string{"type": "github", "url": fmt.Sprintf("https://github.com/%s/repo-%05d", minterLimitOrg, i)})
	}
	body, err := json.Marshal(entries)
	if err != nil {
		t.Fatal(err)
	}
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gitops-state", Namespace: "default"},
		Data:       map[string]string{"managed_repos": string(body)},
	}
}

func minterLimitValidator(objs ...client.Object) *PlatformAgentCustomValidator {
	scheme := runtime.NewScheme()
	_ = clientgoscheme.AddToScheme(scheme)
	_ = agentv1alpha1.AddToScheme(scheme)
	return &PlatformAgentCustomValidator{Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()}
}

// minterLimitGitLabForge is a stored-token forge, which has no minter policy.
func minterLimitGitLabForge() agentv1alpha1.ForgeSpec {
	return agentv1alpha1.ForgeSpec{Name: "gitlab", Provider: "gitlab", Namespace: "limit-group",
		CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"}}
}

// minterLimitUnreadableValidator is a validator whose client fails every
// read of a ConfigMap, counting them.
func minterLimitUnreadableValidator(reads *int) *PlatformAgentCustomValidator {
	scheme := runtime.NewScheme()
	_ = clientgoscheme.AddToScheme(scheme)
	_ = agentv1alpha1.AddToScheme(scheme)
	cl := fake.NewClientBuilder().WithScheme(scheme).WithInterceptorFuncs(interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*corev1.ConfigMap); ok {
				*reads++
				return errors.New("the API server is unreachable")
			}
			return c.Get(ctx, key, obj, opts...)
		},
	}).Build()
	return &PlatformAgentCustomValidator{Client: cl}
}

// A ConfigMap the size check cannot read admits the save with a warning: an
// error from the validator is a denial whatever the failurePolicy, and the
// reconcile makes the check again. What the other checks refused is still
// refused, and a declaration with no GitHub repository reads nothing.
func TestTheWebhookAdmitsWithAWarningWhenTheMinterCheckCannotRead(t *testing.T) {
	ctx := context.Background()
	const notChecked = "was not checked against the token minter's size"

	t.Run("a GitHub list is admitted with a warning", func(t *testing.T) {
		reads := 0
		warnings, err := minterLimitUnreadableValidator(&reads).ValidateCreate(ctx, minterLimitGitHubAgent(minterLimitOver))
		if err != nil {
			t.Fatalf("a read error denied the save: %v", err)
		}
		if reads == 0 {
			t.Fatalf("the check read no ConfigMap")
		}
		if !strings.Contains(strings.Join(warnings, "\n"), notChecked) {
			t.Fatalf("no warning says the list %s: %v", notChecked, warnings)
		}
	})

	// The reconcile does not merge such a spec either: it returns the same
	// error and retries until the list is repaired.
	t.Run("a stored list that does not parse is admitted with a warning that names it", func(t *testing.T) {
		for _, broken := range []string{"{broken", "null"} {
			state := minterLimitState(t, 1)
			state.Data["context_repos"] = broken
			val := minterLimitValidator(minterLimitConfigMap(), state)
			warnings, err := val.ValidateCreate(ctx, minterLimitGitHubAgent(minterLimitOver))
			if err != nil {
				t.Fatalf("context_repos %q denied the save: %v", broken, err)
			}
			joined := strings.Join(warnings, "\n")
			if !strings.Contains(joined, notChecked) || !strings.Contains(joined, "context_repos in ConfigMap test-agent-gitops-state does not parse") {
				t.Fatalf("context_repos %q: no warning names the list that does not parse: %v", broken, warnings)
			}
		}
	})

	// A spec the GitHub organisation cannot be read from cannot be sized
	// either. The checks that refuse its entry deny the save on their own,
	// and the size check adds its warning.
	t.Run("a spec whose organisation does not resolve is denied by its own check, with the warning", func(t *testing.T) {
		agent := minterLimitGitHubAgent(minterLimitOver)
		agent.Spec.Integration.Forges = append(agent.Spec.Integration.Forges, agentv1alpha1.ForgeSpec{Name: "github-other", Namespace: "other-org"})
		agent.Spec.Integration.Repositories = append(agent.Spec.Integration.Repositories,
			agentv1alpha1.RepositorySpec{Forge: "github-other", Repository: "gitlab.com/x/y", Role: agentv1alpha1.RepositoryRoleManaged})
		warnings, err := minterLimitValidator(minterLimitConfigMap(), minterLimitState(t, 1)).ValidateCreate(ctx, agent)
		if err == nil {
			t.Fatalf("a spec with a refused repository was admitted")
		}
		if strings.Contains(err.Error(), "token minter cannot hold") {
			t.Fatalf("the size refusal was made for a spec that cannot be sized: %v", err)
		}
		if !strings.Contains(strings.Join(warnings, "\n"), notChecked) {
			t.Fatalf("no warning says the list %s: %v", notChecked, warnings)
		}
	})

	t.Run("what another check refused is still refused", func(t *testing.T) {
		reads := 0
		agent := minterLimitGitHubAgent(minterLimitOver)
		agent.Spec.Storage = storageAgent("0").Spec.Storage
		_, err := minterLimitUnreadableValidator(&reads).ValidateCreate(ctx, agent)
		assertFieldError(t, err, "spec.storage.size")
	})

	t.Run("a stored-token forge reads no ConfigMap", func(t *testing.T) {
		reads := 0
		agent := storageAgent("")
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
			Forges:       []agentv1alpha1.ForgeSpec{minterLimitGitLabForge()},
			Repositories: minterLimitRepositories("gitlab", minterLimitOver),
		}}
		warnings, err := minterLimitUnreadableValidator(&reads).ValidateCreate(ctx, agent)
		if err != nil {
			t.Fatalf("a GitLab list was refused: %v", err)
		}
		if reads != 0 {
			t.Fatalf("the check read a ConfigMap %d times for a declaration with no GitHub repository", reads)
		}
		if strings.Contains(strings.Join(warnings, "\n"), notChecked) {
			t.Fatalf("a GitLab list drew the minter warning: %v", warnings)
		}
	})
}

func TestTheWebhookRefusesAListTheMinterCannotHold(t *testing.T) {
	ctx := context.Background()

	t.Run("a create that fits is admitted", func(t *testing.T) {
		val := minterLimitValidator(minterLimitConfigMap())
		if _, err := val.ValidateCreate(ctx, minterLimitGitHubAgent(minterLimitFits)); err != nil {
			t.Fatalf("%d repositories refused: %v", minterLimitFits, err)
		}
	})

	t.Run("a create over the limit is refused with sizes and no names", func(t *testing.T) {
		val := minterLimitValidator(minterLimitConfigMap())
		_, err := val.ValidateCreate(ctx, minterLimitGitHubAgent(minterLimitOver))
		assertFieldError(t, err, minterLimitRepositoriesPath)
		for _, want := range []string{
			fmt.Sprintf("with this spec merged in: %d repositories, 0 of them in the lists already", minterLimitOver),
			"bytes of data (limit 1048576)", "bytes of annotations (limit 262144)", "repositories fit", "Shorten spec.integration.repositories",
			"or remove entries from the repository lists in ConfigMap test-agent-gitops-state",
		} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("the refusal does not say %q: %v", want, err)
			}
		}
		if strings.Contains(err.Error(), "repo-") || strings.Contains(err.Error(), minterLimitOrg) {
			t.Errorf("the refusal names a repository or the organisation: %v", err)
		}
	})

	t.Run("an edit that takes a fitting install over the limit is refused", func(t *testing.T) {
		val := minterLimitValidator(minterLimitConfigMap(), minterLimitState(t, minterLimitFits))
		_, err := val.ValidateUpdate(ctx, minterLimitGitHubAgent(minterLimitFits), minterLimitGitHubAgent(minterLimitOver))
		assertFieldError(t, err, minterLimitRepositoriesPath)
	})

	t.Run("an update that leaves a refused spec as stored is admitted", func(t *testing.T) {
		// The operator's finalizer and annotation writes on an object that
		// was stored while the webhook was off.
		val := minterLimitValidator(minterLimitConfigMap())
		stored := minterLimitGitHubAgent(minterLimitOver)
		updated := stored.DeepCopy()
		updated.Finalizers = []string{"kubeagents.x-k8s.io/finalizer"}
		if _, err := val.ValidateUpdate(ctx, stored, updated); err != nil {
			t.Fatalf("a metadata-only update was refused: %v", err)
		}
	})

	t.Run("an install already over the limit may shorten its list and may not lengthen it", func(t *testing.T) {
		val := minterLimitValidator(minterLimitConfigMap(), minterLimitState(t, minterLimitOver))
		stored := minterLimitGitHubAgent(minterLimitOver)
		if _, err := val.ValidateUpdate(ctx, stored, minterLimitGitHubAgent(minterLimitOver-10)); err != nil {
			t.Fatalf("a shorter list was refused: %v", err)
		}
		_, err := val.ValidateUpdate(ctx, stored, minterLimitGitHubAgent(minterLimitOver+1))
		assertFieldError(t, err, minterLimitRepositoriesPath)
		if want := fmt.Sprintf("%d repositories, %d of them in the lists already", minterLimitOver+1, minterLimitOver); !strings.Contains(err.Error(), want) {
			t.Errorf("the refusal does not say %q: %v", want, err)
		}
	})

	t.Run("an install already over the limit may add a stored-token forge's repository", func(t *testing.T) {
		// The minter holds no policy for it, so the ConfigMap the stored
		// lists already make too large grows no further.
		val := minterLimitValidator(minterLimitConfigMap(), minterLimitState(t, minterLimitOver))
		stored := minterLimitGitHubAgent(minterLimitOver)
		updated := minterLimitGitHubAgent(minterLimitOver)
		updated.Spec.Integration.Forges = append(updated.Spec.Integration.Forges, minterLimitGitLabForge())
		updated.Spec.Integration.Repositories = append(updated.Spec.Integration.Repositories,
			agentv1alpha1.RepositorySpec{Forge: "gitlab", Repository: "project", Role: agentv1alpha1.RepositoryRoleManaged})
		if _, err := val.ValidateUpdate(ctx, stored, updated); err != nil {
			t.Fatalf("a GitLab repository was refused for the minter: %v", err)
		}
	})

	t.Run("lists already over the limit with no policy do not stop an edit that adds nothing", func(t *testing.T) {
		// The reconcile refuses these lists; admission must still let the
		// list be shortened.
		val := minterLimitValidator(minterLimitConfigMap(), minterLimitState(t, minterLimitOver))
		if _, err := val.ValidateCreate(ctx, minterLimitGitHubAgent(minterLimitOver)); err != nil {
			t.Fatalf("a spec that adds nothing to the lists was refused: %v", err)
		}
	})

	t.Run("a stored-token forge is never checked", func(t *testing.T) {
		val := minterLimitValidator(minterLimitConfigMap())
		agent := storageAgent("")
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
			Forges:       []agentv1alpha1.ForgeSpec{minterLimitGitLabForge()},
			Repositories: minterLimitRepositories("gitlab", 2000),
		}}
		if _, err := val.ValidateCreate(ctx, agent); err != nil {
			t.Fatalf("2000 GitLab repositories refused: %v", err)
		}
	})

	t.Run("without a minter policy ConfigMap nothing is checked", func(t *testing.T) {
		val := minterLimitValidator()
		if _, err := val.ValidateCreate(ctx, minterLimitGitHubAgent(minterLimitOver)); err != nil {
			t.Fatalf("refused with no minter policy ConfigMap: %v", err)
		}
	})
}
