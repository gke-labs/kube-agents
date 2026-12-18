package webhook

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
)

// An update that leaves the spec as it is stored is admitted, each refusal
// turned into a warning, when the stored spec's refused entry is one the
// render leaves out of the Pod (controller.RenderLeavesOut;
// gke-labs/kube-agents#9279). The operator's own writes are such updates: its
// finalizer add and its bus annotations. Refusing them kept the finalizer off,
// and the reconcile stopped before it wrote the condition that names the
// entry. Any other refusal, such as a volume under the bus token's name,
// still refuses the update. A change to the spec is checked in full.
func TestAnUpdateThatLeavesTheSpecAsStoredIsAdmittedWithWarnings(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	emptyDir := corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}
	privileged := corev1.Container{Name: "logger", Image: "example.com/logger:1",
		SecurityContext: &corev1.SecurityContext{Privileged: ptr.To(true)}}

	for _, tc := range []struct {
		name     string
		dep      *agentv1alpha1.DeploymentSpec
		field    string // the refusal's field, which the warning must name
		admitted bool   // whether the unchanged-spec update is admitted
	}{
		{"a hostPath volume", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "host", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/var"}}}},
		}, "spec.deployment.extraVolumes[0]", true},
		{"a volume under a reserved operator name", &agentv1alpha1.DeploymentSpec{
			SidecarVolumes: []corev1.Volume{{Name: "agent-credential-proxy-token", VolumeSource: emptyDir}},
		}, "spec.deployment.sidecarVolumes[0].name", true},
		{"a storage whose claim name the API server refuses", &agentv1alpha1.DeploymentSpec{
			Storages: []agentv1alpha1.StorageSpec{{Name: "cache-", MountPath: "/c"}},
		}, "spec.deployment.storages[0].name", true},
		// On a list RenderLeavesOut reads, under a name it doesn't cover.
		{"a volume under the bus token's volume name", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "a2a-bus-token", VolumeSource: emptyDir}},
		}, "spec.deployment.extraVolumes[0].name", false},
		// A left-out entry's other refusal: the hostPath is dropped, but the
		// name refusal isn't excused by it.
		{"a hostPath volume under the bus token's volume name", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "a2a-bus-token", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/var"}}}},
		}, "spec.deployment.extraVolumes[0].name", false},
		{"a privileged sidecar", &agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{privileged},
		}, "spec.deployment.sidecars[0].securityContext.privileged", true},
		{"an init container that adds a capability", &agentv1alpha1.DeploymentSpec{
			InitContainers: []corev1.Container{{Name: "setup", Image: "example.com/setup:1",
				SecurityContext: &corev1.SecurityContext{Capabilities: &corev1.Capabilities{Add: []corev1.Capability{"NET_ADMIN"}}}}},
		}, "spec.deployment.initContainers[0].securityContext.capabilities.add", true},
		{"a projected volume sourcing an inference key Secret", &agentv1alpha1.DeploymentSpec{
			SidecarVolumes: []corev1.Volume{{Name: "keys", VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{Sources: []corev1.VolumeProjection{
				{ConfigMap: &corev1.ConfigMapProjection{LocalObjectReference: corev1.LocalObjectReference{Name: "settings"}}},
				{Secret: &corev1.SecretProjection{LocalObjectReference: corev1.LocalObjectReference{Name: "litellm-caller-keys"}}},
			}}}}},
		}, "spec.deployment.sidecarVolumes[0].projected.sources[1].secret.name", true},
		// The name rule reads the form of the name, so the render leaves out a
		// volume with the key form and another name in front too.
		{"a secret volume with the inference key form and another name in front", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "keys", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "other-agent-inference-key-agent"}}}},
		}, "spec.deployment.extraVolumes[0].secret.secretName", true},
		{"a sensitive environment variable", &agentv1alpha1.DeploymentSpec{
			Env: []corev1.EnvVar{{Name: "API_SERVER_KEY", Value: "x"}},
		}, "spec.deployment.env[0].name", true},
		{"a privileged sidecar beside a volume under the bus token's volume name", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "a2a-bus-token", VolumeSource: emptyDir}},
			Sidecars:     []corev1.Container{privileged},
		}, "spec.deployment.extraVolumes[0].name", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			stored := gatewayVolumesTestAgent(tc.dep)
			if _, err := val.ValidateCreate(ctx, stored); err == nil {
				t.Fatal("the entry is admitted on create; it can't stand for a refused one")
			}
			// The finalizer add and an annotation, with the spec the defaulter
			// leaves, as the API server hands them to this webhook.
			metadataOnly := defaulted(t, stored)
			metadataOnly.Finalizers = append(metadataOnly.Finalizers, "kubeagents.x-k8s.io/finalizer")
			metadataOnly.Annotations = map[string]string{"example.com/note": "x"}
			warnings, err := val.ValidateUpdate(ctx, stored, metadataOnly)
			if !tc.admitted {
				assertFieldErrorUnder(t, err, tc.field)
				return
			}
			if err != nil {
				t.Fatalf("an update leaving the spec as stored was refused: %v", err)
			}
			if !anyWarningNames(warnings, tc.field) {
				t.Errorf("warnings %q do not name %s", warnings, tc.field)
			}

			// The same update with any change to the spec is refused, as before.
			changed := metadataOnly.DeepCopy()
			changed.Spec.Deployment.Tag = ptr.To("v2")
			_, err = val.ValidateUpdate(ctx, stored, changed)
			assertFieldErrorUnder(t, err, tc.field)
		})
	}
}

// The spec compared is the stored one as the defaulter leaves it: the
// defaulter runs on every update before this webhook, so an object stored
// while the webhook was off, which lacks its defaults, still counts as
// unchanged when only the defaults differ.
func TestAStoredSpecMissingItsDefaultsCountsAsUnchanged(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	stored := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{{Name: "host", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/var"}}}},
	})
	stored.Spec.Harness = &agentv1alpha1.HarnessSpec{}
	if stored.Spec.Mode != nil || stored.Spec.Deployment.ImagePullPolicy != nil {
		t.Fatal("the stored object already carries the defaults")
	}
	incoming := defaulted(t, stored)
	incoming.Finalizers = []string{"kubeagents.x-k8s.io/finalizer"}
	if _, err := val.ValidateUpdate(ctx, stored, incoming); err != nil {
		t.Fatalf("an update whose spec differs from the stored one only by the defaulter's fields was refused: %v", err)
	}

	// The retired mode is a default too: the operator's mode migration patch
	// sets only what the defaulter sets, so it is admitted the same way.
	stored.Spec.Mode = ptr.To("today")
	patched := defaulted(t, stored)
	if _, err := val.ValidateUpdate(ctx, stored, patched); err != nil {
		t.Fatalf("the mode migration patch was refused: %v", err)
	}
}

// A valid object's unchanged update carries no warnings, and a create is
// checked as before: the rule reads only an update's stored object.
func TestTheUnchangedSpecRuleAddsNothingElsewhere(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	valid := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{{Name: "scratch", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}},
	})
	incoming := defaulted(t, valid)
	incoming.Finalizers = []string{"kubeagents.x-k8s.io/finalizer"}
	warnings, err := val.ValidateUpdate(ctx, valid, incoming)
	if err != nil || len(warnings) != 0 {
		t.Errorf("a valid object's unchanged update: warnings %q, err %v; want neither", warnings, err)
	}
}

// defaulted is a copy of agent as the mutating webhook leaves it.
func defaulted(t *testing.T, agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
	t.Helper()
	out := agent.DeepCopy()
	if err := (&PlatformAgentCustomDefaulter{}).Default(context.Background(), out); err != nil {
		t.Fatal(err)
	}
	return out
}

func anyWarningNames(warnings []string, field string) bool {
	for _, w := range warnings {
		if strings.HasPrefix(w, field) && strings.Contains(w, "this update leaves the spec as it is") {
			return true
		}
	}
	return false
}

// assertFieldErrorUnder fails unless err is a refusal naming a field at or
// under prefix.
func assertFieldErrorUnder(t *testing.T, err error, prefix string) {
	t.Helper()
	if err == nil {
		t.Fatalf("admitted; want a refusal at %s", prefix)
	}
	if !strings.Contains(err.Error(), prefix) {
		t.Fatalf("refused, but not at %s: %v", prefix, err)
	}
}

// The operator's first write to a PlatformAgent, its finalizer add, passes
// admission on an object whose stored spec holds a refused entry: the
// reconcile goes on to the render, which leaves the entry out and names it,
// where before the refusal ended every pass before the render. The fake
// client runs this webhook on each Update the reconciler makes, with the
// defaulter first, as the API server does. The finalizer add is an Update;
// the operator's patches (mode migration, bus annotations) are not run
// through it here, and the tests above cover their unchanged-spec shape.
func TestTheOperatorsFinalizerAddPassesAdmissionOverARefusedEntry(t *testing.T) {
	ctx := context.Background()
	scheme := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := agentv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	stored := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{{Name: "host", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/var"}}}},
	})
	stored.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: "p", Location: "l", ClusterName: "c"}
	val := &PlatformAgentCustomValidator{}
	var refused []error
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(stored).
		WithInterceptorFuncs(interceptor.Funcs{
			Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
				if incoming, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
					current := &agentv1alpha1.PlatformAgent{}
					if err := c.Get(ctx, client.ObjectKeyFromObject(incoming), current); err != nil {
						return err
					}
					admitted := defaulted(t, incoming)
					if _, err := val.ValidateUpdate(ctx, current, admitted); err != nil {
						refused = append(refused, err)
						return err
					}
				}
				return c.Update(ctx, obj, opts...)
			},
		}).Build()
	r := &controller.PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(stored)}); err != nil {
		t.Fatalf("the pass that adds the finalizer: %v (admission refusals: %v)", err, refused)
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(stored), got); err != nil {
		t.Fatal(err)
	}
	if !slices.Contains(got.Finalizers, "kubeagents.x-k8s.io/finalizer") {
		t.Errorf("finalizers %v: the operator's finalizer is missing", got.Finalizers)
	}
}

// A second agent's update that leaves the spec as stored is admitted, with
// a warning: the operator names the other agents on the SinglePlatformAgent
// condition, and refusing the update would stop the agent's reconcile before
// it writes it. A change to the spec, and a create, are still refused.
func TestASecondAgentsUnchangedSpecUpdateIsAdmitted(t *testing.T) {
	ctx := context.Background()
	scheme := runtime.NewScheme()
	if err := agentv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	first := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{})
	first.Name = "first"
	second := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{})
	second.Name = "second"
	val := &PlatformAgentCustomValidator{Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(first, second).Build()}
	incoming := defaulted(t, second)
	incoming.Finalizers = []string{"kubeagents.x-k8s.io/finalizer"}
	warnings, err := val.ValidateUpdate(ctx, second, incoming)
	if err != nil {
		t.Fatalf("a second agent's unchanged-spec update: %v, want admitted", err)
	}
	if !slices.ContainsFunc(warnings, func(w string) bool {
		return strings.Contains(w, "only one PlatformAgent is allowed per cluster") && strings.Contains(w, "SinglePlatformAgent")
	}) {
		t.Fatalf("admitted without the warning naming the rule and the condition: %q", warnings)
	}

	changed := defaulted(t, second)
	changed.Spec.Deployment.Image = "example.com/other"
	if _, err := val.ValidateUpdate(ctx, second, changed); err == nil || !strings.Contains(err.Error(), "only one PlatformAgent") {
		t.Fatalf("a second agent's spec change: err = %v, want the one-per-cluster refusal", err)
	}
	third := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{})
	third.Name = "third"
	if _, err := val.ValidateCreate(ctx, defaulted(t, third)); err == nil || !strings.Contains(err.Error(), "only one PlatformAgent") {
		t.Fatalf("a third agent's create: err = %v, want the one-per-cluster refusal", err)
	}
}

// Only the rule's own refusal is admitted: another refusal with an empty
// field path, or the same words on a field, still refuses.
func TestOnlyTheOnePerClusterRefusalIsRecognised(t *testing.T) {
	e := onePlatformAgentPerCluster()
	if !isOnePlatformAgentPerCluster(metav1.StatusCause{Type: metav1.CauseType(e.Type), Field: e.Field, Message: e.ErrorBody()}) {
		t.Fatal("the rule's own refusal is not recognised")
	}
	for name, c := range map[string]metav1.StatusCause{
		"another refusal at the root": {Type: metav1.CauseType(e.Type), Field: e.Field, Message: "Forbidden: something else"},
		"the same words on a field":   {Type: metav1.CauseType(e.Type), Field: "spec", Message: e.ErrorBody()},
		"another type":                {Type: metav1.CauseTypeFieldValueInvalid, Field: e.Field, Message: e.ErrorBody()},
	} {
		if isOnePlatformAgentPerCluster(c) {
			t.Errorf("%s is recognised as the one-per-cluster refusal", name)
		}
	}
}

// A second agent stored while admission didn't run takes the operator's
// finalizer add once it runs. Before, that update was refused and every pass
// ended there. The fake client runs this webhook on each Update, defaulter
// first, as the API server does; the envtest beside it
// (TestASecondStoredAgentReconcilesAndNamesTheFirstEnvtest) also
// reads the condition the next pass writes, which needs a real API server.
func TestASecondAgentStoredPastAdmissionTakesItsFinalizer(t *testing.T) {
	ctx := context.Background()
	scheme := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := agentv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	first := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{})
	first.Name, first.Namespace = "first", "ns-first"
	first.CreationTimestamp = metav1.NewTime(time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC))
	second := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{})
	second.Name, second.Namespace = "second", "ns-second"
	second.CreationTimestamp = metav1.NewTime(time.Date(2026, 1, 2, 0, 0, 0, 0, time.UTC))
	second.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: "p", Location: "l", ClusterName: "c"}
	var refused []error
	val := &PlatformAgentCustomValidator{}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(first, second).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{
			Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
				if incoming, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
					current := &agentv1alpha1.PlatformAgent{}
					if err := c.Get(ctx, client.ObjectKeyFromObject(incoming), current); err != nil {
						return err
					}
					val.Client = c
					if _, err := val.ValidateUpdate(ctx, current, defaulted(t, incoming)); err != nil {
						refused = append(refused, err)
						return err
					}
				}
				return c.Update(ctx, obj, opts...)
			},
		}).Build()
	r := &controller.PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(second)}
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("the pass that adds the finalizer: %v (admission refusals: %v)", err, refused)
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
		t.Fatal(err)
	}
	if !slices.Contains(got.Finalizers, "kubeagents.x-k8s.io/finalizer") {
		t.Fatalf("finalizers %v: the operator's finalizer is missing", got.Finalizers)
	}
}
