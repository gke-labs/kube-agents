package controller

import (
	"context"
	"encoding/json"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	dispatcherMapFixturePath  = "../../../a2a/authcallout/testdata/rendered-identity-map-dispatcher.json"
	dispatchConfigFixturePath = "../../../a2a/lib/testdata/rendered-dispatch-config.json"
	testDispatcherImage       = "registry.example/a2a-dispatcher:test"
)

func withDispatcher(t *testing.T) {
	t.Helper()
	t.Setenv(a2aDispatcherImageEnvVar, testDispatcherImage)
}

// The dispatcher is on by default, at the release set's image, and off only
// at A2A_PROFILE_DISPATCHER=false (the chart's operator.profileDispatcher
// .enabled). Off, the operator renders none of it: no Deployment, no dispatch
// ConfigMap, no identity-map entry (and none of the operator's own grants for
// the profile durables). TASKS is the same size either way: the durables are
// on PROFILE_SUBMITS (contract addendum 7).
func TestTheDispatcherIsOnByDefaultAndOffAtFalse(t *testing.T) {
	agent := a2aTestAgent()
	hasIdentity := func() bool {
		doc, err := renderA2AAuthMap(agent, nil)
		if err != nil {
			t.Fatal(err)
		}
		for _, id := range doc.Identities {
			if id.User == a2aDispatcherUser {
				return true
			}
		}
		return false
	}
	t.Setenv(a2aDispatcherImageEnvVar, "")
	t.Setenv(operatorImageEnvVar, "registry.example/kube-agents/k8s-operator:1.2.3")
	// On by default, at the release set's image.
	if got, want := a2aDispatcherImage(), "registry.example/kube-agents/a2a-dispatcher:1.2.3"; got != want || !a2aDispatcherEnabled() {
		t.Errorf("by default the dispatcher's image is %q (on %v), want %q", got, a2aDispatcherEnabled(), want)
	}
	// Only "false" turns it off.
	for _, v := range []string{"", "true", "no", "0", "FALSE "} {
		t.Setenv(a2aProfileDispatcherEnvVar, v)
		if !a2aDispatcherEnabled() {
			t.Errorf("%s=%q turned the dispatcher off; only \"false\" does", a2aProfileDispatcherEnvVar, v)
		}
	}
	t.Setenv(a2aProfileDispatcherEnvVar, "false")
	if a2aDispatcherEnabled() || a2aDispatcherImage() != "" {
		t.Fatalf("the dispatcher is on with %s=false (image %q)", a2aProfileDispatcherEnvVar, a2aDispatcherImage())
	}
	if hasIdentity() {
		t.Error("the identity map carries the dispatcher with it switched off")
	}
	tasksWithout := a2aTasksMaxConsumers(agent)
	if want := max(a2aTasksConsumerBudget(agent), a2aTasksMaxConsumersFloor); tasksWithout != want {
		t.Errorf("TASKS is created at %d, want %d with no dispatcher", tasksWithout, want)
	}
	// A default install: no dispatcher, and the rendered bridge's 10 workers
	// put the budget (110) above the floor, so TASKS is created at it.
	def := &agentv1alpha1.PlatformAgent{}
	if got, want := a2aTasksMaxConsumers(def), a2aTasksConsumerBudget(def); got != want || got <= a2aTasksMaxConsumersFloor {
		t.Errorf("a default install's TASKS is created at %d, want its budget %d, above the floor %d", got, want, a2aTasksMaxConsumersFloor)
	}

	scheme := setupScheme()
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, chartProfileNamespace(agent)).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	ctx := context.Background()
	if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, nil, true); err != nil || profileErr != nil {
		t.Fatalf("reconcile: %v / %v", err, profileErr)
	}
	name := a2aDispatcherName(agent)
	for _, check := range []struct {
		obj client.Object
		key types.NamespacedName
	}{
		{&appsv1.Deployment{}, types.NamespacedName{Namespace: agent.Namespace, Name: name}},
		{&corev1.ConfigMap{}, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}},
		{&corev1.ServiceAccount{}, types.NamespacedName{Namespace: agent.Namespace, Name: name}},
	} {
		if err := c.Get(ctx, check.key, check.obj); !apierrors.IsNotFound(err) {
			t.Errorf("%T %s rendered with the dispatcher switched off: %v", check.obj, check.key, err)
		}
	}

	t.Setenv(a2aProfileDispatcherEnvVar, "")
	withDispatcher(t)
	if !hasIdentity() {
		t.Error("switched back on, the identity map has no dispatcher")
	}
	if got := a2aTasksMaxConsumers(agent); got != tasksWithout {
		t.Errorf("with an image, TASKS is created at %d, want %d: the profile durables take no TASKS slot", got, tasksWithout)
	}
	if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, nil, true); err != nil || profileErr != nil {
		t.Fatalf("reconcile with an image: %v / %v", err, profileErr)
	}
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: name}, &appsv1.Deployment{}); err != nil {
		t.Errorf("with an image, no Deployment: %v", err)
	}
}

// The dispatcher's grants are exactly the contract's, and in particular it
// reads no task subject and creates no consumer on TASKS.
func TestTheDispatcherIdentityHoldsOnlyItsContractGrants(t *testing.T) {
	agent := a2aTestAgent()
	id := dispatcherIdentity(agent, agent.Namespace, []string{"tse"}, []string{"profile-tse-read-top", "profile-tse-read-child"})
	if id.serviceAccount != "system:serviceaccount:test-ns:test-agent-a2a-dispatcher" || id.auth != a2aAuthCallout {
		t.Errorf("serviceAccount %q, auth %v", id.serviceAccount, id.auth)
	}
	for _, s := range id.subscribe {
		if s == ">" || slices.Contains([]string{"a2a.tasks.>", "a2a.>", "a2a.tasks.*.*.in", "a2a.tasks.*.*.events"}, s) {
			t.Errorf("the dispatcher subscribes to %s; it reads submissions only through its durables", s)
		}
	}
	for _, p := range id.publish {
		switch p {
		case "$JS.API.CONSUMER.CREATE.TASKS.>", "$JS.API.CONSUMER.DURABLE.CREATE.TASKS.>", "$KV.cap.>", "a2a.tasks.>", ">":
			t.Errorf("the dispatcher publishes %s", p)
		}
	}
	for _, p := range id.publish {
		if strings.Contains(p, "TASKS") || strings.Contains(p, "PROFILE_SUBMITS.*") || strings.Contains(p, "profile-*") {
			t.Errorf("the dispatcher's grant %s reaches TASKS or a wildcard of consumers: it reads only its own durables", p)
		}
	}
	for _, p := range id.publish {
		if strings.HasSuffix(p, ".events") || p == "a2a.tasks.*.*.supervisor" {
			t.Errorf("the dispatcher publishes %s: its terminals go on its profiles' .supervisor, so .events stays the executor's alone", p)
		}
	}
	for _, want := range []string{"$KV.PROFILE_LEASES.>", "a2a.dispatch.*.*.*", "a2a.tasks.tse.*.supervisor", "a2a.cap.verify.dispatcher",
		"$JS.API.CONSUMER.MSG.NEXT.PROFILE_SUBMITS.profile-tse-read-top", "$JS.ACK.PROFILE_SUBMITS.profile-tse-read-child.>"} {
		if !slices.Contains(id.publish, want) {
			t.Errorf("the dispatcher can't publish %s", want)
		}
	}
	if !slices.Contains(id.publish, "$JS.API.DIRECT.GET.DISPATCH_STOPS.a2a.stop.tse.*") {
		t.Error("the dispatcher can't read its profile's stop records by subject")
	}
	for _, p := range id.publish {
		if strings.HasPrefix(p, "a2a.stop.") || p == "$JS.API.DIRECT.GET.DISPATCH_STOPS.>" {
			t.Errorf("the dispatcher publishes %s: stop records are the gateway's to write, and it reads only its own profiles'", p)
		}
	}
	for _, want := range []string{"a2a.stop.tse.*", "a2a.dispatch.*.*.*.accept", "a2a.dispatch.*.*.*.lease", "a2a.cap.reply.dispatcher.>"} {
		if !slices.Contains(id.subscribe, want) {
			t.Errorf("the dispatcher can't subscribe %s", want)
		}
	}
}

// One dispatcher, replaced with Recreate, running the operator's image, as
// its own ServiceAccount, told where its config is.
func TestTheDispatcherDeploymentRunsOneDispatcher(t *testing.T) {
	withDispatcher(t)
	agent := a2aTestAgent()
	dep := buildA2ADispatcherDeployment(agent)
	if *dep.Spec.Replicas != 1 || dep.Spec.Strategy.Type != appsv1.RecreateDeploymentStrategyType {
		t.Errorf("replicas %d, strategy %s; two dispatchers would each enforce the ceiling on half the picture", *dep.Spec.Replicas, dep.Spec.Strategy.Type)
	}
	pod := dep.Spec.Template.Spec
	if pod.ServiceAccountName != a2aDispatcherName(agent) || pod.Containers[0].Image != testDispatcherImage {
		t.Errorf("serviceAccount %q, image %q", pod.ServiceAccountName, pod.Containers[0].Image)
	}
	env := map[string]string{}
	for _, e := range pod.Containers[0].Env {
		env[e.Name] = e.Value
	}
	if env["DISPATCH_CONFIGMAP"] != a2aDispatchConfigName(agent) {
		t.Errorf("DISPATCH_CONFIGMAP = %q", env["DISPATCH_CONFIGMAP"])
	}
	// The metrics listener: the env var the process binds (envMetricsPort in
	// a2a/cmd/dispatcher, the same literal) and the container port the
	// chart's PodMonitoring scrapes come from one constant.
	if env["A2A_DISPATCHER_METRICS_PORT"] != "9098" || a2aDispatcherMetricsPortEnv != "A2A_DISPATCHER_METRICS_PORT" {
		t.Errorf("A2A_DISPATCHER_METRICS_PORT = %q", env["A2A_DISPATCHER_METRICS_PORT"])
	}
	declared := false
	for _, p := range pod.Containers[0].Ports {
		declared = declared || (p.Name == a2aDispatcherMetricsPortName && p.ContainerPort == a2aDispatcherMetricsPort)
	}
	if !declared {
		t.Errorf("ports %+v declare no %s port %d", pod.Containers[0].Ports, a2aDispatcherMetricsPortName, a2aDispatcherMetricsPort)
	}
}

// The config the dispatcher reads: every value resolved, refused profiles
// left out, and a durable per (tier, kind) for the rest.
func TestTheDispatchConfigIsResolvedAndListsTheDurables(t *testing.T) {
	agent := a2aTestAgent()
	both := testAgentProfile(agent.Namespace, "tse", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}
		p.Spec.Concurrency = 3
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "cluster", Required: true}}
	})
	refused := testAgentProfile(agent.Namespace, "platform") // the bridge's addressee
	cfg, err := desiredDispatchConfig(agent, []agentv1alpha1.AgentProfile{both, refused})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Ceiling != defaultKanbanMaxInProgress || cfg.ChildReserve != 2 || cfg.InteractiveReserve != 2 || cfg.LeaseSeconds != 90 || cfg.Namespace != "test-ns" || cfg.ProfileNamespace != "test-ns-profiles" {
		t.Errorf("config = %+v", cfg)
	}
	if len(cfg.Profiles) != 1 || cfg.Profiles[0].Name != "tse" {
		t.Fatalf("profiles = %+v, want tse alone (platform is refused)", cfg.Profiles)
	}
	var names []string
	for _, d := range cfg.Profiles[0].Durables {
		names = append(names, d.Name)
	}
	want := []string{"profile-tse-read-top", "profile-tse-read-child", "profile-tse-unattended-top", "profile-tse-unattended-child"}
	if !slices.Equal(names, want) {
		t.Errorf("durables = %v, want %v", names, want)
	}
	again, _ := desiredDispatchConfig(agent, []agentv1alpha1.AgentProfile{both, refused})
	if again.Version != cfg.Version || cfg.Version == "" {
		t.Errorf("version %q then %q: the version must follow the content", cfg.Version, again.Version)
	}
	tuned := agent.DeepCopy()
	tuned.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{Profiles: &agentv1alpha1.ProfileTuning{LeaseSeconds: ptr.To(120)}}}
	changed, _ := desiredDispatchConfig(tuned, []agentv1alpha1.AgentProfile{both})
	if changed.Version == cfg.Version {
		t.Error("a tuning change kept the version")
	}
}

// A profile's spec.scripts reaches the dispatch config as written, so the
// dispatcher can hold a task's script to the list and take its path from
// here (#5622). A timeout over the task's deadline as rendered, which the
// install's limit caps below spec.lifecycle's, is cut to that deadline, so
// the config the dispatcher validates always holds it.
func TestTheDispatchConfigCarriesAProfilesScripts(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{Profiles: &agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(600)}}}
	helpers := testAgentProfile(agent.Namespace, "helpers", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Lifecycle.ActiveDeadlineSeconds = 1800
		p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{
			{Name: "stall-watch", Path: agentv1alpha1.AgentProfileScriptRoot + "stall_watch.py", TimeoutSeconds: 120},
			{Name: "leeway-watch", Path: agentv1alpha1.AgentProfileScriptRoot + "leeway/watch.py", TimeoutSeconds: 1200},
		}
	})
	plain := testAgentProfile(agent.Namespace, "tse")
	cfg, err := desiredDispatchConfig(agent, []agentv1alpha1.AgentProfile{helpers, plain})
	if err != nil {
		t.Fatal(err)
	}
	byName := map[string]a2aDispatchProfile{}
	for _, p := range cfg.Profiles {
		byName[p.Name] = p
	}
	want := []a2aDispatchScript{
		{Name: "stall-watch", Path: agentv1alpha1.AgentProfileScriptRoot + "stall_watch.py", TimeoutSeconds: 120},
		{Name: "leeway-watch", Path: agentv1alpha1.AgentProfileScriptRoot + "leeway/watch.py", TimeoutSeconds: 600},
	}
	if got := byName["helpers"]; got.ActiveDeadlineSeconds != 600 || !slices.Equal(got.Scripts, want) {
		t.Errorf("helpers: deadline %d, scripts %+v; want 600 and %+v", got.ActiveDeadlineSeconds, got.Scripts, want)
	}
	if got := byName["tse"].Scripts; got != nil {
		t.Errorf("a profile with no spec.scripts rendered scripts %+v", got)
	}
}

// spec.scripts[].bus reaches the dispatch config on the helpers profile
// alone (#9951): the auth callout grants the curator's subjects to helpers
// pods only, so an opt-in on any other profile is dropped here, and the
// worker drops it again. Off, the field is omitted, so a dispatcher or worker
// from before it reads the same config.
func TestTheDispatchConfigCarriesTheBusOptInOnHelpersOnly(t *testing.T) {
	agent := a2aTestAgent()
	optIn := func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{
			{Name: "memory-dream", Path: agentv1alpha1.AgentProfileScriptRoot + "helpers/memory_dream_row.py", TimeoutSeconds: 300, Bus: true},
			{Name: "feedback-prompt", Path: agentv1alpha1.AgentProfileScriptRoot + "helpers/feedback_prompt_row.py", TimeoutSeconds: 300},
		}
	}
	profiles := []agentv1alpha1.AgentProfile{
		testAgentProfile(agent.Namespace, "helpers", optIn),
		testAgentProfile(agent.Namespace, "fleet-audit", optIn),
		testAgentProfile(agent.Namespace, "helpers-x", optIn),
	}
	cfg, err := desiredDispatchConfig(agent, profiles)
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.Profiles) != len(profiles) {
		t.Fatalf("rendered %d profiles, want %d", len(cfg.Profiles), len(profiles))
	}
	for _, p := range cfg.Profiles {
		want := map[string]bool{"memory-dream": p.Name == "helpers", "feedback-prompt": false}
		if len(p.Scripts) != len(want) {
			t.Fatalf("%s: scripts %+v", p.Name, p.Scripts)
		}
		for _, sc := range p.Scripts {
			if sc.Bus != want[sc.Name] {
				t.Errorf("%s/%s: bus %v, want %v", p.Name, sc.Name, sc.Bus, want[sc.Name])
			}
		}
	}
	raw, err := json.Marshal(a2aDispatchScript{Name: "s", Path: agentv1alpha1.AgentProfileScriptRoot + "s.py", TimeoutSeconds: 60})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), "bus") {
		t.Errorf("a script without the opt-in renders %s", raw)
	}
	// The worker decodes the key as "bus" (lib.DispatchScript); a renamed tag
	// on either side would leave every opt-in off.
	on, err := json.Marshal(a2aDispatchScript{Name: "s", Path: agentv1alpha1.AgentProfileScriptRoot + "s.py", TimeoutSeconds: 60, Bus: true})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(on), `"bus":true`) {
		t.Errorf("an opted-in script renders %s, without \"bus\":true", on)
	}
	if helpersProfileName != "helpers" {
		t.Errorf("helpersProfileName is %q; the callout grants the curator's subjects to helpers only", helpersProfileName)
	}
}

// spec.scriptsOnly reaches the dispatch config as written, so the dispatcher
// refuses a submission naming no script even when the gateway that sent it
// read no card saying so (#5622). It isn't inferred from spec.scripts either
// way: a profile with scripts and no opt-in takes prompts too.
func TestTheDispatchConfigCarriesScriptsOnly(t *testing.T) {
	agent := a2aTestAgent()
	helpers := testAgentProfile(agent.Namespace, "helpers", func(p *agentv1alpha1.AgentProfile) { p.Spec.ScriptsOnly = true })
	scripted := testAgentProfile(agent.Namespace, "tse", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{{Name: "stall-watch", Path: agentv1alpha1.AgentProfileScriptRoot + "stall_watch.py", TimeoutSeconds: 120}}
	})
	cfg, err := desiredDispatchConfig(agent, []agentv1alpha1.AgentProfile{helpers, scripted})
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range cfg.Profiles {
		if want := p.Name == "helpers"; p.ScriptsOnly != want {
			t.Errorf("%s: scriptsOnly %v; want %v", p.Name, p.ScriptsOnly, want)
		}
	}
}

// A pinned profile's entry says so, so the dispatcher lets it keep its
// cluster target even when its card declares project alone (#6667); an
// unpinned profile's entry carries no pinned key at all, so the config an
// older dispatcher reads is unchanged for it.
func TestTheDispatchConfigMarksAPinnedProfile(t *testing.T) {
	agent := a2aTestAgent()
	pinned := testAgentProfile(agent.Namespace, "prod-agent", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "project", Required: true}}
	})
	plain := testAgentProfile(agent.Namespace, "tse")
	cfg, err := desiredDispatchConfig(agent, []agentv1alpha1.AgentProfile{pinned, plain})
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range cfg.Profiles {
		raw, err := json.Marshal(p)
		if err != nil {
			t.Fatal(err)
		}
		switch p.Name {
		case "prod-agent":
			if !p.Pinned || !strings.Contains(string(raw), `"pinned":true`) {
				t.Errorf("the pinned profile's entry %s doesn't say it is pinned", raw)
			}
		case "tse":
			if p.Pinned || strings.Contains(string(raw), `"pinned"`) {
				t.Errorf("an unpinned profile's entry %s carries a pinned key", raw)
			}
		}
	}
}

// The cross-module fixtures: the identity map with the dispatcher in it,
// which the callout suite runs a real server against, and the dispatch
// config, which lib decodes and validates.
func TestRenderedDispatcherFixtures(t *testing.T) {
	withDispatcher(t)
	// The flag-off render: the callout's dispatcher contract suite runs a
	// real server against these grants (the bucketed render has its own
	// fixture).
	t.Setenv(a2aDispatcherBucketedGrantsEnvVar, "false")
	// With the operator, whose durable grants come with the dispatcher.
	withOperatorBusPrincipal(t)
	agent := authMapTestAgent()
	tse := testAgentProfile(agent.Namespace, "tse", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "project", Required: true}, {Name: "location", Required: true}, {Name: "cluster", Required: true}}
		p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{{Name: "stall-watch", Path: agentv1alpha1.AgentProfileScriptRoot + "stall_watch.py", TimeoutSeconds: 300}}
		// Set, so lib's strict decode holds the JSON name equal (#8290).
		p.Spec.RepositoryReads = true
		p.Spec.ScriptsOnly = true
	})
	cm, _ := singleA2AAuthMapShard(t, agent, []agentv1alpha1.AgentProfile{tse})
	checkFixture(t, dispatcherMapFixturePath, cm.Data[a2aAuthMapKey])
	cfgMap, err := buildA2ADispatchConfigMap(agent, []agentv1alpha1.AgentProfile{tse}, nil)
	if err != nil {
		t.Fatal(err)
	}
	checkFixture(t, dispatchConfigFixturePath, cfgMap.Data[a2aDispatchConfigKey])
	var decoded map[string]any
	if err := json.Unmarshal([]byte(cfgMap.Data[a2aDispatchConfigKey]), &decoded); err != nil {
		t.Fatalf("the dispatch config is not JSON: %v", err)
	}
}

// spec.repositoryReads reaches the profile's dispatch entry (#8290), and
// unset writes no key, so a profile that never set it renders the bytes it
// did before the field existed and the config's version doesn't move.
func TestRepositoryReadsReachesTheDispatchEntry(t *testing.T) {
	agent := authMapTestAgent()
	on := testAgentProfile(agent.Namespace, "planner", func(p *agentv1alpha1.AgentProfile) { p.Spec.RepositoryReads = true })
	off := testAgentProfile(agent.Namespace, "tse")
	if e := dispatchProfileEntry(agent, &on, nil); !e.RepositoryReads {
		t.Errorf("opted-in entry %+v; want repositoryReads", e)
	}
	raw, err := json.Marshal(dispatchProfileEntry(agent, &off, nil))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), "repositoryReads") {
		t.Errorf("an unset profile's entry writes the key: %s", raw)
	}
}

// Turning the image off removes what the dispatcher had: the owned objects
// in the agent's namespace, and the pod-read Role and binding in the profile
// namespace that carry this agent's labels, and nothing someone else made.
func TestRemovingTheDispatcherImageRemovesTheDispatcher(t *testing.T) {
	withDispatcher(t)
	agent := a2aTestAgent()
	scheme := setupScheme()
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, chartProfileNamespace(agent)).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	ctx := context.Background()
	if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, nil, true); err != nil || profileErr != nil {
		t.Fatalf("render: %v / %v", err, profileErr)
	}
	pns := profileNamespaceName(agent)
	name := a2aDispatcherName(agent)
	for _, check := range []struct {
		obj client.Object
		key types.NamespacedName
	}{
		{&appsv1.Deployment{}, types.NamespacedName{Namespace: agent.Namespace, Name: name}},
		{&corev1.ConfigMap{}, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}},
		{&rbacv1.Role{}, types.NamespacedName{Namespace: pns, Name: name}},
		{&rbacv1.RoleBinding{}, types.NamespacedName{Namespace: pns, Name: name}},
	} {
		if err := c.Get(ctx, check.key, check.obj); err != nil {
			t.Fatalf("precondition: %T %s not rendered: %v", check.obj, check.key, err)
		}
	}
	t.Setenv(a2aProfileDispatcherEnvVar, "false")
	if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, nil, true); err != nil || profileErr != nil {
		t.Fatalf("remove: %v / %v", err, profileErr)
	}
	for _, check := range []struct {
		obj client.Object
		key types.NamespacedName
	}{
		{&appsv1.Deployment{}, types.NamespacedName{Namespace: agent.Namespace, Name: name}},
		{&corev1.ServiceAccount{}, types.NamespacedName{Namespace: agent.Namespace, Name: name}},
		{&corev1.ConfigMap{}, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}},
		{&rbacv1.Role{}, types.NamespacedName{Namespace: agent.Namespace, Name: name}},
		{&rbacv1.Role{}, types.NamespacedName{Namespace: pns, Name: name}},
		{&rbacv1.RoleBinding{}, types.NamespacedName{Namespace: pns, Name: name}},
	} {
		if err := c.Get(ctx, check.key, check.obj); !apierrors.IsNotFound(err) {
			t.Errorf("%T %s survived the image going away: %v", check.obj, check.key, err)
		}
	}
	// A Role under the dispatcher's name in the profile namespace that
	// doesn't carry this agent's labels is someone else's, and stays.
	foreign := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: pns, Labels: map[string]string{"x": "y"}}}
	if err := c.Create(ctx, foreign); err != nil {
		t.Fatal(err)
	}
	if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, nil, true); err != nil || profileErr != nil {
		t.Fatalf("remove again: %v / %v", err, profileErr)
	}
	if err := c.Get(ctx, types.NamespacedName{Namespace: pns, Name: name}, &rbacv1.Role{}); err != nil {
		t.Errorf("an unlabelled Role under the dispatcher's name was deleted: %v", err)
	}
}

// TASKS is sized for the sessions alone, dispatcher or not: the profiles'
// durables live on PROFILE_SUBMITS, whose cap is their allowance.
func TestTheProfileDurablesTakeNoTasksSlot(t *testing.T) {
	agent := a2aTestAgent()
	t.Setenv(a2aProfileDispatcherEnvVar, "false")
	without := a2aTasksMaxConsumers(agent)
	withDispatcher(t)
	if got := a2aTasksMaxConsumers(agent); got != without {
		t.Errorf("a new TASKS with a dispatcher gets max_consumers %d, want %d as without one", got, without)
	}
	script := a2aProvisionScript(agent)
	if !strings.Contains(script, "--max-consumers="+strconv.Itoa(a2aProfileDurablesAllowed)+" --defaults") || !strings.Contains(script, "stream add PROFILE_SUBMITS") {
		t.Error("the provision script doesn't create PROFILE_SUBMITS with the durables' allowance as its cap")
	}
}

// The reserves are disjoint shares of the ceiling that always leave a slot
// for top-level unattended work, child first, and nothing at a ceiling of 1.
func TestTheDispatchReservesLeaveASlotForEveryKind(t *testing.T) {
	for ceiling, want := range map[int][2]int{
		1: {0, 0}, 2: {1, 0}, 3: {1, 1}, 4: {2, 1}, 5: {2, 2}, 6: {2, 2}, 7: {3, 2}, 8: {3, 3}, 9: {3, 3}, 10: {4, 3}, 11: {4, 4},
	} {
		agent := profileTunedAgent(ptr.To(ceiling), nil)
		child, interactive := dispatchReserves(agent, ceiling)
		if child != want[0] || interactive != want[1] {
			t.Errorf("ceiling %d: child %d, interactive %d; want %d, %d", ceiling, child, interactive, want[0], want[1])
		}
		if ceiling > 1 && child+interactive > ceiling-1 {
			t.Errorf("ceiling %d: reserves %d+%d leave no slot for top-level unattended work", ceiling, child, interactive)
		}
	}
}

// Raising the ceiling never lowers the shared slots, the ones top-level
// unattended work runs in (#9356), whether the child reserve is the default
// or the CR's.
func TestARaisedCeilingNeverLowersTheSharedSlots(t *testing.T) {
	for _, childReserve := range []*int{nil, ptr.To(1), ptr.To(4)} {
		prev := 0
		for ceiling := 3; ceiling <= 20; ceiling++ {
			agent := profileTunedAgent(ptr.To(ceiling), nil)
			agent.Spec.Harness.Tuning.Profiles.ChildReserve = childReserve
			child, interactive := dispatchReserves(agent, ceiling)
			shared := ceiling - child - interactive
			if shared < 1 || shared < prev {
				t.Errorf("childReserve %v, ceiling %d: child %d, interactive %d leave %d shared, after %d at ceiling %d",
					ptrString(childReserve), ceiling, child, interactive, shared, prev, ceiling-1)
			}
			prev = shared
		}
	}
}

// A ceiling too small for every reserve warns on the PlatformAgent, naming
// the reserve that is short; the default ceiling honours both.
func TestASmallCeilingWarnsWhichReserveIsShort(t *testing.T) {
	for ceiling, want := range map[int][]string{
		1: {"child reserve is 0 of 1", "interactive reserve is 0 of 1", "at least 3"},
		2: {"interactive reserve is 0 of 1", "at least 3"},
		3: nil,
		4: nil,
		5: nil,
		6: nil,
		7: nil,
	} {
		agent := profileTunedAgent(ptr.To(ceiling), nil)
		child, interactive := dispatchReserves(agent, ceiling)
		msg := dispatchReservesShortfall(agent, ceiling, child, interactive)
		if len(want) == 0 && msg != "" {
			t.Errorf("ceiling %d warns: %s", ceiling, msg)
		}
		for _, w := range want {
			if !strings.Contains(msg, w) {
				t.Errorf("ceiling %d: warning %q doesn't say %q", ceiling, msg, w)
			}
		}
	}
	// The advice follows the CR's child reserve, not the default's: at
	// ceiling 3 a child reserve of 2 leaves the interactive reserve short,
	// and 4 is the smallest ceiling that honours both.
	short := profileTunedAgent(ptr.To(3), nil)
	short.Spec.Harness.Tuning.Profiles.ChildReserve = ptr.To(2)
	child, interactive := dispatchReserves(short, 3)
	if msg := dispatchReservesShortfall(short, 3, child, interactive); !strings.Contains(msg, "interactive reserve is 0 of 1") || !strings.Contains(msg, "at least 4") {
		t.Errorf("ceiling 3, childReserve 2: warning %q", msg)
	}
	withDispatcher(t)
	agent := profileTunedAgent(ptr.To(2), nil)
	scheme := setupScheme()
	rec := record.NewFakeRecorder(10)
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme, Recorder: rec}
	if _, err := r.reconcileA2ADispatcher(context.Background(), agent, nil, false); err != nil {
		t.Fatal(err)
	}
	select {
	case e := <-rec.Events:
		if !strings.Contains(e, reasonProfileReservesShort) || !strings.Contains(e, "interactive reserve") {
			t.Errorf("event = %q", e)
		}
	default:
		t.Error("a ceiling of 2 wrote no warning")
	}
}

// A task deadline past the cap is clamped in the dispatch config, warned on,
// and the callout is told the same bound for task credentials.
func TestATaskDeadlinePastTheCapIsClampedAndWarned(t *testing.T) {
	withDispatcher(t)
	agent := a2aTestAgent()
	long := testAgentProfile(agent.Namespace, "slow", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Lifecycle.ActiveDeadlineSeconds = 86400
	})
	short := testAgentProfile(agent.Namespace, "quick")
	cfg, err := desiredDispatchConfig(agent, []agentv1alpha1.AgentProfile{long, short})
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]int{}
	for _, p := range cfg.Profiles {
		got[p.Name] = p.ActiveDeadlineSeconds
	}
	if got["slow"] != 21600 || got["quick"] != int(short.Spec.Lifecycle.ActiveDeadlineSeconds) {
		t.Errorf("deadlines = %v, want slow clamped to 21600 and quick as set", got)
	}
	scheme := setupScheme()
	rec := record.NewFakeRecorder(10)
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme, Recorder: rec}
	if _, err := r.reconcileA2ADispatcher(context.Background(), agent, []agentv1alpha1.AgentProfile{long, short}, false); err != nil {
		t.Fatal(err)
	}
	warned := false
	for len(rec.Events) > 0 {
		e := <-rec.Events
		warned = warned || (strings.Contains(e, reasonProfileDeadlineCapped) && strings.Contains(e, "slow") && strings.Contains(e, "clamped to 21600s"))
	}
	if !warned {
		t.Error("no warning for the clamped deadline")
	}
	// A refused profile has no tasks to cap, and gets no warning.
	refused := testAgentProfile(agent.Namespace, "platform", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Lifecycle.ActiveDeadlineSeconds = 86400
	})
	rec2 := record.NewFakeRecorder(10)
	r2 := &PlatformAgentReconciler{Client: c, Scheme: scheme, Recorder: rec2}
	if _, err := r2.reconcileA2ADispatcher(context.Background(), agent, []agentv1alpha1.AgentProfile{refused}, false); err != nil {
		t.Fatal(err)
	}
	for len(rec2.Events) > 0 {
		if e := <-rec2.Events; strings.Contains(e, reasonProfileDeadlineCapped) {
			t.Errorf("a refused profile was warned about its deadline: %s", e)
		}
	}
	env := map[string]string{}
	for _, e := range buildA2ACalloutDeployment(agent, "", 1).Spec.Template.Spec.Containers[0].Env {
		env[e.Name] = e.Value
	}
	if env["A2A_TASK_CREDENTIAL_MAX_LIFETIME"] != "6h0m0s" {
		t.Errorf("the callout's credential lifetime = %q, want the cap", env["A2A_TASK_CREDENTIAL_MAX_LIFETIME"])
	}
	// Lowered on the CR, the clamp and the callout move together.
	lowered := agent.DeepCopy()
	lowered.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{Profiles: &agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(900)}}}
	cfg, _ = desiredDispatchConfig(lowered, []agentv1alpha1.AgentProfile{short})
	env = map[string]string{}
	for _, e := range buildA2ACalloutDeployment(lowered, "", 1).Spec.Template.Spec.Containers[0].Env {
		env[e.Name] = e.Value
	}
	lifetime, err := time.ParseDuration(env["A2A_TASK_CREDENTIAL_MAX_LIFETIME"])
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Profiles[0].ActiveDeadlineSeconds != 900 || lifetime != 900*time.Second {
		t.Errorf("lowered to 900s: the clamp gives %ds and the callout %s; they must be the same bound", cfg.Profiles[0].ActiveDeadlineSeconds, lifetime)
	}
}

// Switched off, a next install renders exactly what it did before the
// dispatcher existed: no dispatcher principal, no durable grants
// on the operator, TASKS sized for sessions alone, no dispatcher objects,
// and no durable syncs from the AgentProfile controller.
func TestSwitchedOffRendersNoDispatcherAndNoGrantsForIt(t *testing.T) {
	t.Setenv(a2aProfileDispatcherEnvVar, "false")
	withOperatorBusPrincipal(t)
	agent := a2aTestAgent()
	doc, err := renderA2AAuthMap(agent, []agentv1alpha1.AgentProfile{testAgentProfile(agent.Namespace, "tse")})
	if err != nil {
		t.Fatal(err)
	}
	for _, id := range doc.Identities {
		if id.User == a2aDispatcherUser {
			t.Error("the identity map has a dispatcher with the dispatcher off")
		}
		if id.User == a2aOperatorBusUser {
			for _, p := range id.Grants.Publish {
				if strings.Contains(p, "CONSUMER") {
					t.Errorf("the operator holds %s with the dispatcher off", p)
				}
			}
		}
	}
	if got, want := a2aTasksMaxConsumers(agent), max(a2aTasksConsumerBudget(agent), a2aTasksMaxConsumersFloor); got != want {
		t.Errorf("a fresh TASKS gets max_consumers %d with the dispatcher off, want %d", got, want)
	}
	scheme := setupScheme()
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, chartProfileNamespace(agent)).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	if _, err := r.reconcileA2ADispatcher(context.Background(), agent, nil, true); err != nil {
		t.Fatal(err)
	}
	for _, obj := range []client.Object{&appsv1.Deployment{}, &corev1.ServiceAccount{}, &corev1.ConfigMap{}} {
		name := a2aDispatcherName(agent)
		if _, isCM := obj.(*corev1.ConfigMap); isCM {
			name = a2aDispatchConfigName(agent)
		}
		if err := c.Get(context.Background(), types.NamespacedName{Namespace: agent.Namespace, Name: name}, obj); !apierrors.IsNotFound(err) {
			t.Errorf("%T rendered with the dispatcher off: %v", obj, err)
		}
	}
	p := testAgentProfile(agent.Namespace, "tse")
	h := newProfileHarness(t, agent, &p)
	h.reconcile(agent.Namespace, "tse")
	if len(h.dir.durables) != 0 {
		t.Errorf("durables synced with the dispatcher off: %+v", h.dir.durables)
	}
}

// Deleting the PlatformAgent removes the dispatcher's pod-read Role and
// binding in the profile namespace, which nothing owns: left behind, a later
// ServiceAccount of the dispatcher's name would inherit pod read there. A
// pair under that name without this agent's labels is someone else's, and
// stays.
func TestHandleDeletionRemovesTheDispatchersPodReadRBAC(t *testing.T) {
	for _, own := range []bool{true, false} {
		scheme := setupScheme()
		agent := a2aTestAgent()
		agent.Finalizers = []string{platformAgentFinalizer}
		now := metav1.Now()
		agent.DeletionTimestamp = &now
		role, binding := buildA2ADispatcherPodsRole(agent), buildA2ADispatcherPodsRoleBinding(agent)
		if own {
			withCommonLabels(role, agent)
			withCommonLabels(binding, agent)
		} else {
			role.Labels = map[string]string{labelInstance: "foreign-agent"}
			binding.Labels = map[string]string{labelInstance: "foreign-agent"}
		}
		cl := fake.NewClientBuilder().WithScheme(scheme).
			WithObjects(agent.DeepCopy(), role, binding).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		ctx := context.Background()
		current := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name}, current); err != nil {
			t.Fatal(err)
		}
		if _, err := r.handleDeletion(ctx, current); err != nil {
			t.Fatalf("handleDeletion (own=%v): %v", own, err)
		}
		key := types.NamespacedName{Namespace: profileNamespaceName(agent), Name: a2aDispatcherName(agent)}
		for _, obj := range []client.Object{&rbacv1.Role{}, &rbacv1.RoleBinding{}} {
			err := cl.Get(ctx, key, obj)
			switch {
			case own && !apierrors.IsNotFound(err):
				t.Errorf("this agent's dispatcher pod-read %T survived deletion: %v", obj, err)
			case !own && err != nil:
				t.Errorf("a foreign %T under the dispatcher's name was deleted: %v", obj, err)
			}
		}
	}
}

// The task credential lifetime ceiling is one value for the minter and both
// verifiers. A dispatcher minting longer than the callout or the broker
// allows has every credential refused, which fails every profile task.
func TestTheCredentialLifetimeIsOneValueForMinterAndVerifiers(t *testing.T) {
	withDispatcher(t)
	scheme := setupScheme()
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{
		Profiles: &agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(900)},
	}}
	profile := testAgentProfile(agent.Namespace, "auditor")
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, &profile, profileNamespaceObject(agent)).Build()
	cfg, err := (&PlatformAgentReconciler{Client: cl, Scheme: scheme}).credentialProxyProfileConfigFor(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	lifetime := func(env []corev1.EnvVar) string {
		for _, e := range env {
			if e.Name == credentialProxyTaskCredentialMaxLifetimeEnvVar {
				return e.Value
			}
		}
		return "(absent)"
	}
	got := map[string]string{
		"callout":    lifetime(buildA2ACalloutDeployment(agent, "", 1).Spec.Template.Spec.Containers[0].Env),
		"broker":     lifetime(credentialProxyProfileEnv(cfg)),
		"dispatcher": lifetime(buildA2ADispatcherDeployment(agent).Spec.Template.Spec.Containers[0].Env),
	}
	for who, v := range got {
		if v != "15m0s" {
			t.Errorf("the %s's credential lifetime = %s, want the install's 900s cap (15m0s); all three: %v", who, v, got)
		}
	}
}

// The dispatch config's submission retention is the stream's max age, as the
// provision script renders it: a dispatcher keeping tombstones for less than
// the stream keeps submissions would let a re-created durable replay
// finished tasks.
func TestTheDispatchConfigsRetentionIsTheSubmitStreamsMaxAge(t *testing.T) {
	agent := a2aTestAgent()
	cfg, err := desiredDispatchConfig(agent, nil)
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`stream add PROFILE_SUBMITS[^\n]*\n[^\n]*\n\s*--max-age=(\d+)h`).FindStringSubmatch(a2aProvisionScript(agent))
	if m == nil {
		t.Fatal("no PROFILE_SUBMITS --max-age in the provision script")
	}
	hours, _ := strconv.Atoi(m[1])
	if cfg.SubmitRetentionSeconds != hours*3600 || cfg.SubmitRetentionSeconds == 0 {
		t.Errorf("the dispatch config's submitRetentionSeconds = %d, the stream's max age %dh", cfg.SubmitRetentionSeconds, hours)
	}
}

// DISPATCH_STOPS is provisioned exactly as the contract has it: the stop
// subjects, a day's retention (longer than any task), one record per task,
// 64MiB, direct get, and at most one consumer, the tightest cap JetStream
// has.
func TestTheStopStreamIsProvisionedToItsContract(t *testing.T) {
	script := a2aProvisionScript(a2aTestAgent())
	m := regexp.MustCompile(`stream add DISPATCH_STOPS((?:[^\n]*\\\n)*[^\n]*)`).FindStringSubmatch(script)
	if m == nil {
		t.Fatal("the provision script doesn't add DISPATCH_STOPS")
	}
	for _, flag := range []string{"--allow-direct", "--subjects='a2a.stop.>'", "--max-age=24h", "--max-bytes=67108864", "--max-msgs-per-subject=1", "--max-consumers=1", "--storage=file", "--discard=old", `--replicas="${STREAM_REPLICAS}"`} {
		if !strings.Contains(m[1], flag) {
			t.Errorf("DISPATCH_STOPS is added without %s: %s", flag, m[0])
		}
	}
}

// A CR's spec.deployment.env can't hand a broker-side container a seed file
// of its choosing: A2A_TASK_SIGNING_SEED_FILE is reserved.
func TestTheSeedFileEnvIsReserved(t *testing.T) {
	merged := mergeCredentialProxyEnv(nil, []corev1.EnvVar{
		{Name: a2aTaskSigningSeedFileEnvVar, Value: "/tmp/theirs"},
		{Name: "HARMLESS_PLUGIN_SETTING", Value: "kept"},
	})
	if _, count := envValueCount(merged, a2aTaskSigningSeedFileEnvVar); count != 0 {
		t.Errorf("%s survived the merge from spec.deployment.env", a2aTaskSigningSeedFileEnvVar)
	}
	if value, count := envValueCount(merged, "HARMLESS_PLUGIN_SETTING"); count != 1 || value != "kept" {
		t.Error("the merge dropped an unrelated variable; the reserved list is too wide")
	}
}

// A repaired task-signing key rolls the dispatcher: the seed is a file mount,
// so only a pod-template change gets the new one to a running dispatcher.
func TestARepairedSigningKeyRollsTheDispatcher(t *testing.T) {
	withDispatcher(t)
	agent := a2aTestAgent()
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, chartProfileNamespace(agent)).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	hash := func() string {
		t.Helper()
		dep := &appsv1.Deployment{}
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatcherName(agent)}, dep); err != nil {
			t.Fatalf("get the dispatcher: %v", err)
		}
		return dep.Spec.Template.Annotations[a2aTaskSigningKeyHashAnnotation]
	}
	if _, err := r.reconcileA2ADispatcher(ctx, agent, nil, true); err != nil {
		t.Fatal(err)
	}
	before := hash()
	if before == "" {
		t.Fatal("the dispatcher's pod template carries no signing-key hash")
	}
	// Damage the seed; the next pass repairs the key in place.
	sec := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aTaskSigningKeyName(agent)}, sec); err != nil {
		t.Fatal(err)
	}
	sec.Data["task-signing-seed"] = []byte("not a seed")
	if err := cl.Update(ctx, sec); err != nil {
		t.Fatal(err)
	}
	if _, err := r.reconcileA2ADispatcher(ctx, agent, nil, true); err != nil {
		t.Fatal(err)
	}
	if after := hash(); after == before {
		t.Errorf("the signing key was repaired and the dispatcher's pod template didn't change (%s)", after)
	}
}

// dispatcherGrantsGoldenPath is the per-profile half of the dispatcher's
// grants at a small N, as the operator spells it with the bucketed-grants
// flag off. lib.DispatcherGrants checks the same file
// (a2a/lib/dispatchgrants_test.go): lib is the one spelling with the flag on
// (#5381), and this module can't import it, so the file is what holds the
// two spellings equal until the flag-off render is deleted.
const dispatcherGrantsGoldenPath = "../../../a2a/lib/testdata/dispatcher-grants-golden.json"

type dispatcherGrantsGoldenProfile struct {
	Name     string   `json:"name"`
	Tiers    []string `json:"tiers,omitempty"`
	Draining bool     `json:"draining,omitempty"`
}

type dispatcherGrantsGolden struct {
	Profiles  []dispatcherGrantsGoldenProfile `json:"profiles"`
	Publish   []string                        `json:"publish"`
	Subscribe []string                        `json:"subscribe"`
}

func TestDispatcherGrantsGoldenFixture(t *testing.T) {
	agent := a2aTestAgent()
	golden := dispatcherGrantsGolden{Profiles: []dispatcherGrantsGoldenProfile{
		{Name: "alpha", Tiers: []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}},
		{Name: "beta", Tiers: []string{agentv1alpha1.AgentProfileTierRead}},
		{Name: "gone", Draining: true},
	}}
	var names, durables []string
	for _, p := range golden.Profiles {
		names = append(names, p.Name)
		for _, tier := range p.Tiers {
			for _, kind := range a2aSubmitKinds {
				durables = append(durables, profileDurableName(p.Name, tier, kind))
			}
		}
	}
	fixed := dispatcherIdentity(agent, agent.Namespace, nil, nil)
	full := dispatcherIdentity(agent, agent.Namespace, names, durables)
	golden.Publish = without(full.publish, fixed.publish)
	golden.Subscribe = without(full.subscribe, fixed.subscribe)
	var buf strings.Builder
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	if err := enc.Encode(golden); err != nil {
		t.Fatal(err)
	}
	checkFixture(t, dispatcherGrantsGoldenPath, buf.String())
}

// without is s with every element of drop removed, in s's order.
func without(s, drop []string) []string {
	out := []string{}
	for _, x := range s {
		if !slices.Contains(drop, x) {
			out = append(out, x)
		}
	}
	return out
}

// The dispatcher's fence admits the collector's namespace on the metrics port
// and nothing else, on the dispatcher's own pods: the counter names every
// profile, tier and failure share, so the pod network does not read it.
func TestTheDispatcherFenceAdmitsOnlyTheCollectorOnTheMetricsPort(t *testing.T) {
	agent := a2aTestAgent()
	np := buildA2ADispatcherNetworkPolicy(agent)
	if np.Name != a2aDispatcherName(agent) || np.Namespace != agent.Namespace {
		t.Errorf("fence %s/%s", np.Namespace, np.Name)
	}
	sel := np.Spec.PodSelector.MatchLabels
	if len(sel) != len(a2aDispatcherPodSelector(agent)) || sel["app"] != a2aDispatcherName(agent) {
		t.Errorf("fence selects %v, want the dispatcher's pods", sel)
	}
	if len(np.Spec.PolicyTypes) != 1 || np.Spec.PolicyTypes[0] != networkingv1.PolicyTypeIngress {
		t.Errorf("policy types %v, want Ingress alone", np.Spec.PolicyTypes)
	}
	if len(np.Spec.Ingress) != 1 {
		t.Fatalf("%d ingress rules, want the collector's alone", len(np.Spec.Ingress))
	}
	rule := np.Spec.Ingress[0]
	if len(rule.From) != 1 || rule.From[0].PodSelector != nil || rule.From[0].IPBlock != nil ||
		rule.From[0].NamespaceSelector == nil || len(rule.From[0].NamespaceSelector.MatchLabels) != 1 ||
		rule.From[0].NamespaceSelector.MatchLabels[labelMetadataName] != gmpNamespace {
		t.Errorf("peers %+v, want the %s namespace alone", rule.From, gmpNamespace)
	}
	if len(rule.Ports) != 1 || rule.Ports[0].Port == nil || rule.Ports[0].Port.IntVal != a2aDispatcherMetricsPort {
		t.Errorf("ports %+v, want %d alone", rule.Ports, a2aDispatcherMetricsPort)
	}
}

// ptrString names an optional reserve in a failure: "default" when unset.
func ptrString(p *int) string {
	if p == nil {
		return "default"
	}
	return strconv.Itoa(*p)
}
