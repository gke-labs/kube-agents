package gateway

import (
	"context"
	"go/ast"
	"go/parser"
	"go/token"
	"log/slog"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	k8sfake "k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// TestSpawnSetsPodDeadlineMirroringTheAdapters: the pod-level
// activeDeadlineSeconds the adapter's contract assumes — sized above the
// adapter's own deadline by the fixed grace, with the adapter's half
// rendered from the same number so the two layers cannot drift.
func TestSpawnSetsPodDeadlineMirroringTheAdapters(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}

	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1", BusSession: "chat-otter-abcd", Addressee: "chat-otter-abcd"}
	if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1, cfg.SessionClusterView); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-abcd", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if pod.Spec.ActiveDeadlineSeconds == nil {
		t.Fatal("spawned pod has no activeDeadlineSeconds; a wedged adapter has no owner")
	}
	want := int64((15*time.Minute + podDeadlineGrace) / time.Second)
	if *pod.Spec.ActiveDeadlineSeconds != want {
		t.Fatalf("activeDeadlineSeconds = %d, want %d (deadline + grace)", *pod.Spec.ActiveDeadlineSeconds, want)
	}
	found := ""
	for _, e := range pod.Spec.Containers[0].Env {
		if e.Name == "A2A_TASK_DEADLINE_SECONDS" {
			found = e.Value
		}
	}
	if found != "900" {
		t.Fatalf("worker env A2A_TASK_DEADLINE_SECONDS = %q, want 900 (the same number the pod deadline is sized from)", found)
	}
}

// TestSpawnedSessionPodsSetNdots3: a session pod dials the broker and the
// kube-api proxy by their 4-dot service names, so it lowers ndots to 3 and
// the names are asked as written first (#5590). Only ndots changes: the DNS
// policy stays ClusterFirst, with the cluster's nameservers and search list.
func TestSpawnedSessionPodsSetNdots3(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1", BusSession: "chat-otter-abcd", Addressee: "chat-otter-abcd"}
	if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1, cfg.SessionClusterView); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-abcd", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if pod.Spec.DNSPolicy != "" && pod.Spec.DNSPolicy != corev1.DNSClusterFirst {
		t.Errorf("dnsPolicy %q, want the default ClusterFirst", pod.Spec.DNSPolicy)
	}
	dns := pod.Spec.DNSConfig
	if dns == nil {
		t.Fatal("session pod has no dnsConfig, so the resolver keeps ndots:5")
	}
	if len(dns.Nameservers) != 0 || len(dns.Searches) != 0 {
		t.Errorf("dnsConfig adds nameservers %v or searches %v; it should change only ndots", dns.Nameservers, dns.Searches)
	}
	var ndots []string
	for _, o := range dns.Options {
		if o.Name == "ndots" && o.Value != nil {
			ndots = append(ndots, *o.Value)
		}
	}
	if len(ndots) != 1 || ndots[0] != "3" {
		t.Errorf("ndots options %v, want exactly one, 3", ndots)
	}
}

// TestSessionPodNdotsIsTheOperators: the operator is a separate Go module,
// so sessionPodNdots is a copy of its brokerCallerPodNdots
// (k8s-operator/internal/controller/pod_dns.go). This reads that file, so a
// change here that leaves the operator behind fails; the operator's
// TestBrokerCallerPodNdotsIsTheGateways is the same check from the other
// side, because each module's tests run only when that module changes.
func TestSessionPodNdotsIsTheOperators(t *testing.T) {
	const name = "brokerCallerPodNdots"
	file := filepath.Join("..", "..", "k8s-operator", "internal", "controller", "pod_dns.go")
	parsed, err := parser.ParseFile(token.NewFileSet(), file, nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	for _, decl := range parsed.Decls {
		gen, ok := decl.(*ast.GenDecl)
		if !ok || gen.Tok != token.CONST {
			continue
		}
		for _, spec := range gen.Specs {
			values := spec.(*ast.ValueSpec)
			for i, ident := range values.Names {
				if ident.Name != name || i >= len(values.Values) {
					continue
				}
				lit, ok := values.Values[i].(*ast.BasicLit)
				if !ok || lit.Kind != token.STRING {
					t.Fatalf("%s: %s is not a string literal", file, name)
				}
				got, err := strconv.Unquote(lit.Value)
				if err != nil {
					t.Fatal(err)
				}
				if got != sessionPodNdots {
					t.Errorf("the operator's %s is %q and sessionPodNdots is %q; change both together", name, got, sessionPodNdots)
				}
				return
			}
		}
	}
	t.Fatalf("%s declares no constant %s", file, name)
}

// TestSpawnCarriesTheOriginSequence: the pod is told which message on its
// ...in subject is the submission it exists to run. Without it the worker
// scans the subject and, past TASKS's per-subject cap, cannot tell the
// evicted submission's successor from the request itself.
func TestSpawnCarriesTheOriginSequence(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}

	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-3", BusSession: "chat-otter-4242", Addressee: "chat-otter-4242"}
	if _, err := s.Spawn(context.Background(), rec, "task-3", "", 4242, false); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-4242", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	found := ""
	for _, e := range pod.Spec.Containers[0].Env {
		if e.Name == lib.EnvOriginSeq {
			found = e.Value
		}
	}
	if found != "4242" {
		t.Fatalf("worker env %s = %q, want the stream sequence the publish returned", lib.EnvOriginSeq, found)
	}
}

// TestSpawnStatesAnUnknownOriginSequence: a spawner that could not determine a
// sequence says so rather than leaving the variable off. Absent means "spawned
// by an older gateway", which the worker is entitled to answer with the scan;
// the sentinel means "asked and could not tell", which it should not be
// silently confused with.
func TestSpawnStatesAnUnknownOriginSequence(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}

	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-4", BusSession: "chat-otter-0000", Addressee: "chat-otter-0000"}
	if _, err := s.Spawn(context.Background(), rec, "task-4", "", 0, false); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-0000", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	found, present := "", false
	for _, e := range pod.Spec.Containers[0].Env {
		if e.Name == lib.EnvOriginSeq {
			found, present = e.Value, true
		}
	}
	if !present {
		t.Fatalf("%s is absent; a current spawner states the sentinel rather than saying nothing, because absence is how the worker recognises an older one", lib.EnvOriginSeq)
	}
	if found != lib.OriginSeqUnknown {
		t.Fatalf("worker env %s = %q, want %q", lib.EnvOriginSeq, found, lib.OriginSeqUnknown)
	}
}

// TestSpawnCarriesOwnerReference: spawned pods are owned by the gateway's
// Deployment, so Kubernetes GC reaps sessions when it goes — cleanupA2A or
// any other deletion — with no operator exception to IsControlledBy.
func TestSpawnCarriesOwnerReference(t *testing.T) {
	dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{
		Name: "agent-a2a-gateway", Namespace: "test-ns", UID: types.UID("uid-123"),
	}}
	cs := k8sfake.NewSimpleClientset(dep)
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 30 * time.Minute, OwnerDeployment: "agent-a2a-gateway"}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	if err := s.resolveOwner(context.Background()); err != nil {
		t.Fatal(err)
	}

	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-2", BusSession: "chat-lynx-ef01", Addressee: "chat-lynx-ef01"}
	if _, err := s.Spawn(context.Background(), rec, "task-2", "", 1, false); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-lynx-ef01", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(pod.OwnerReferences) != 1 {
		t.Fatalf("ownerReferences = %v, want exactly the gateway Deployment", pod.OwnerReferences)
	}
	or := pod.OwnerReferences[0]
	if or.Kind != "Deployment" || or.Name != "agent-a2a-gateway" || or.UID != types.UID("uid-123") ||
		or.Controller == nil || !*or.Controller {
		t.Fatalf("ownerReference = %+v", or)
	}
}

// TestResolveOwner: unset spawns unowned pods (playground); a configured
// owner that cannot be read refuses rather than quietly reopening the
// orphaned-session window.
func TestResolveOwner(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	s := &podSpawner{cfg: &Config{Namespace: "test-ns"}, client: cs, log: slog.Default()}
	if err := s.resolveOwner(context.Background()); err != nil || s.owner != nil {
		t.Fatalf("unset owner: err=%v owner=%+v", err, s.owner)
	}

	s = &podSpawner{cfg: &Config{Namespace: "test-ns", OwnerDeployment: "missing"}, client: cs, log: slog.Default()}
	if err := s.resolveOwner(context.Background()); err == nil {
		t.Fatal("missing owner deployment accepted")
	}
}

// The session pod's credential shape — the pin for gke-labs#1270.
//
// The issue is that the bus password arrives as an environment variable, and
// the model harness the adapter launches is its child at the same UID in the
// same PID namespace, so it can read the adapter's environment through
// /proc/1/environ no matter how carefully the adapter builds the child's env.
// Withholding it from the child was never the fix; not having it in the
// environment at all is. This asserts both halves: what is gone, and what
// replaced it.
func TestSpawnedSessionsCarryNoBusPasswordAndAPodBoundTokenInstead(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute, NATSURL: "nats://bus:4222"}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}

	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-9", BusSession: "chat-otter-1a2b", Addressee: "chat-otter-1a2b"}
	if _, err := s.Spawn(context.Background(), rec, "task-9", "", 1, cfg.SessionClusterView); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-1a2b", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	c := pod.Spec.Containers[0]

	// Requests and limits on the session container, both resources: a
	// namespace ResourceQuota that requires limits refuses the pod at
	// admission otherwise, and a refused session pod is a delegation that
	// never starts.
	for _, res := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
		req, ok := c.Resources.Requests[res]
		if !ok || req.IsZero() {
			t.Errorf("session pod has no %s request", res)
		}
		lim, ok := c.Resources.Limits[res]
		if !ok || lim.IsZero() {
			t.Errorf("session pod has no %s limit; a limits-requiring quota refuses it", res)
		}
		if ok && req.Cmp(lim) > 0 {
			t.Errorf("session pod %s request %s exceeds its limit %s", res, req.String(), lim.String())
		}
	}

	// Ephemeral storage too, with the limit equal to the request: the
	// scratch emptyDir is bounded, and a LimitRange defaulting a smaller
	// limit would refuse a request with no limit of its own.
	if req, lim := c.Resources.Requests[corev1.ResourceEphemeralStorage], c.Resources.Limits[corev1.ResourceEphemeralStorage]; req.Cmp(resource.MustParse(workerEphemeralStorageRequest)) != 0 || lim.Cmp(req) != 0 {
		t.Errorf("session pod ephemeral-storage request %s, limit %s; want both %s", req.String(), lim.String(), workerEphemeralStorageRequest)
	}
	for _, v := range pod.Spec.Volumes {
		if v.Name == "scratch" && (v.EmptyDir == nil || v.EmptyDir.SizeLimit == nil || v.EmptyDir.SizeLimit.Cmp(resource.MustParse(workerScratchSizeLimit)) != 0) {
			t.Errorf("session scratch volume = %+v, want an emptyDir with sizeLimit %s", v, workerScratchSizeLimit)
		}
	}

	// Nothing in the environment carries a credential, by value or by
	// reference. Checked as "no env var reads a Secret" rather than as "no
	// env var is named NATS_PASSWORD", because the hole is the delivery
	// mechanism and renaming the variable would not close it.
	for _, e := range c.Env {
		if e.Name == "NATS_PASSWORD" || e.Name == "NATS_USER" {
			t.Errorf("session pod still carries %s; that is the /proc/1/environ read gke-labs#1270 is about", e.Name)
		}
		if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil {
			t.Errorf("env %s reads Secret %s/%s; a session credential must not arrive in the environment at all",
				e.Name, e.ValueFrom.SecretKeyRef.Name, e.ValueFrom.SecretKeyRef.Key)
		}
	}

	// The replacement: a projected token, audience-bound and pod-bound,
	// mounted at the path the adapter reads.
	if pod.Spec.ServiceAccountName != "agent-a2a-session" {
		t.Errorf("serviceAccountName = %q, want the session account the callout's map is keyed on", pod.Spec.ServiceAccountName)
	}
	// A second, default-audience token would be an API-server credential
	// sitting next to the bus one, which is what this pod is least entitled
	// to hold.
	if pod.Spec.AutomountServiceAccountToken == nil || *pod.Spec.AutomountServiceAccountToken {
		t.Error("automountServiceAccountToken is not false; the pod would get a default-audience token as well")
	}

	var proj *corev1.ServiceAccountTokenProjection
	for _, v := range pod.Spec.Volumes {
		if v.Projected == nil {
			continue
		}
		for _, src := range v.Projected.Sources {
			if src.ServiceAccountToken != nil {
				proj = src.ServiceAccountToken
			}
		}
	}
	if proj == nil {
		t.Fatal("no projected ServiceAccount token on the session pod; it has no way to authenticate to the bus")
	}
	if proj.Audience != lib.BusTokenAudience {
		t.Errorf("token audience = %q, want %q; the wrong audience is refused by the callout, and an EMPTY one is the cluster-wide credential the binding exists to prevent",
			proj.Audience, lib.BusTokenAudience)
	}
	if proj.ExpirationSeconds == nil || *proj.ExpirationSeconds != busTokenExpirationSeconds {
		t.Errorf("token expirationSeconds = %v, want %d", proj.ExpirationSeconds, busTokenExpirationSeconds)
	}

	// Mounted where the adapter looks. A mismatch here fails as "no token
	// file" at connect, which reads like a cluster problem rather than a
	// two-constant disagreement, so it is pinned against lib's own path.
	var mount *corev1.VolumeMount
	for i, m := range c.VolumeMounts {
		if m.MountPath == path.Dir(lib.BusTokenPath) {
			mount = &c.VolumeMounts[i]
		}
	}
	if mount == nil {
		t.Fatalf("no volume mounted at %s; the adapter would find no token file", path.Dir(lib.BusTokenPath))
	}
	if !mount.ReadOnly {
		t.Error("the token mount is writable")
	}

	// And the pod is told its own name by the kubelet, which is what the
	// adapter pins its inbox prefix from.
	var podNameEnv *corev1.EnvVar
	for i, e := range c.Env {
		if e.Name == lib.EnvPodName {
			podNameEnv = &c.Env[i]
		}
	}
	if podNameEnv == nil {
		t.Fatalf("no %s on the session pod; the adapter cannot pin the inbox prefix the callout grants it", lib.EnvPodName)
	}
	if podNameEnv.Value != "" {
		t.Errorf("%s is set to a literal %q; it must come from the downward API, so it is the name the API server will attest rather than the name we believe we used",
			lib.EnvPodName, podNameEnv.Value)
	}
	if podNameEnv.ValueFrom == nil || podNameEnv.ValueFrom.FieldRef == nil ||
		podNameEnv.ValueFrom.FieldRef.FieldPath != "metadata.name" {
		t.Errorf("%s does not come from metadata.name: %+v", lib.EnvPodName, podNameEnv.ValueFrom)
	}
}

// TestClusterViewProjectsOnlyTheSessionAudience: with the view on, the pod
// gains exactly one more projected token (the broker's session audience) and
// the broker env; automount stays false and no default-audience token exists.
func TestClusterViewProjectsOnlyTheSessionAudience(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute, NATSURL: "nats://bus:4222",
		SessionClusterView:   true,
		CredentialProxyURL:   "http://agent-credential-proxy.test-ns.svc.cluster.local:8765",
		KubeProxyURL:         "https://agent-kube-proxy.test-ns.svc.cluster.local:8443",
		KubeProxyCAConfigMap: "agent-kube-proxy-ca-bundle",
		KubeProxyHostContext: "in-cluster",
		KubeProxyMode:        "read-only-dry-run"}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-9", BusSession: "chat-otter-1a2b", Addressee: "chat-otter-1a2b"}
	if _, err := s.Spawn(context.Background(), rec, "task-9", "", 1, cfg.SessionClusterView); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-1a2b", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if pod.Spec.AutomountServiceAccountToken == nil || *pod.Spec.AutomountServiceAccountToken {
		t.Fatal("automount is not false with the view on")
	}
	audiences := map[string]*corev1.ProjectedVolumeSource{}
	for _, v := range pod.Spec.Volumes {
		if v.Projected == nil {
			continue
		}
		for _, src := range v.Projected.Sources {
			if src.ServiceAccountToken != nil {
				audiences[src.ServiceAccountToken.Audience] = v.Projected
			}
		}
	}
	if len(audiences) != 2 || audiences[lib.BusTokenAudience] == nil || audiences[credentialProxySessionAudience] == nil {
		t.Fatalf("projected audiences = %v, want exactly the bus and the session audience", audiences)
	}
	if mode := audiences[credentialProxySessionAudience].DefaultMode; mode == nil || *mode != credentialProxyTokenMode {
		t.Errorf("session token mode = %v, want %o (uid 1000 reads a root-written file)", mode, credentialProxyTokenMode)
	}
	c := pod.Spec.Containers[0]
	env := map[string]string{}
	for _, e := range c.Env {
		env[e.Name] = e.Value
	}
	if env["CREDENTIAL_PROXY_URL"] != cfg.CredentialProxyURL ||
		env["CREDENTIAL_PROXY_TOKEN_FILE"] != credentialProxyTokenMountPath+"/"+credentialProxyTokenFile ||
		env["KUBE_PROXY_URL"] != cfg.KubeProxyURL ||
		env["KUBE_PROXY_CA_FILE"] != kubeProxyCAMountPath+"/"+kubeProxyCAFile ||
		env["KUBE_PROXY_HOST_CONTEXT"] != cfg.KubeProxyHostContext ||
		env["KUBE_PROXY_MODE"] != cfg.KubeProxyMode ||
		env["HERMES_HOME"] != sessionHermesHome || env[lib.EnvClusterView] != "true" {
		t.Fatalf("cluster-view env = %v", env)
	}
	var mounted, caMounted bool
	for _, m := range c.VolumeMounts {
		if m.MountPath == credentialProxyTokenMountPath && m.ReadOnly {
			mounted = true
		}
		if m.Name == kubeProxyCAVolume && m.MountPath == kubeProxyCAMountPath && m.ReadOnly {
			caMounted = true
		}
	}
	if !mounted {
		t.Fatal("the session token is not mounted read-only at the path the shim reads")
	}
	if !caMounted {
		t.Fatal("the kube-proxy CA bundle is not mounted read-only")
	}
}

// The exec tier's URL reaches the session pod only when the gateway has one,
// and only under the cluster view.
func TestClusterViewPassesTheExecTierURLWhenSet(t *testing.T) {
	const execURL = "http://agent-credential-proxy-exec-tier.test-ns.svc.cluster.local:8765"
	for name, tc := range map[string]struct {
		view    bool
		execURL string
		want    string
	}{
		"view with exec tier":    {view: true, execURL: execURL, want: execURL},
		"view without exec tier": {view: true},
		"no view":                {execURL: execURL},
	} {
		t.Run(name, func(t *testing.T) {
			cs := k8sfake.NewSimpleClientset()
			cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
				TaskDeadline: 15 * time.Minute, NATSURL: "nats://bus:4222", SessionClusterView: tc.view,
				CredentialProxyURL: "http://agent-credential-proxy.test-ns.svc.cluster.local:8765", CredentialProxyExecURL: tc.execURL}
			s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
			rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-9", BusSession: "chat-otter-1a2b", Addressee: "chat-otter-1a2b"}
			if _, err := s.Spawn(context.Background(), rec, "task-9", "", 1, cfg.SessionClusterView); err != nil {
				t.Fatal(err)
			}
			pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-1a2b", metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			got, set := "", false
			for _, e := range pod.Spec.Containers[0].Env {
				if e.Name == "CREDENTIAL_PROXY_EXEC_URL" {
					got, set = e.Value, true
				}
			}
			if got != tc.want || set != (tc.want != "") {
				t.Errorf("CREDENTIAL_PROXY_EXEC_URL = %q (set %v), want %q", got, set, tc.want)
			}
		})
	}
}

// The kubectl admission's tier reaches the session pod beside KUBE_PROXY_URL,
// always named there (the gateway's valid tier, else "default"), and only where
// the wrapper runs the admission (the cluster view with a kube-proxy).
func TestClusterViewPassesTheKubectlCostTier(t *testing.T) {
	const proxy = "https://agent-kube-proxy.test-ns.svc.cluster.local:8443"
	for name, tc := range map[string]struct {
		view  bool
		proxy string
		tier  string
		want  string
	}{
		"view with tier":       {view: true, proxy: proxy, tier: "fleet", want: "fleet"},
		"view without tier":    {view: true, proxy: proxy, want: "default"},
		"view with a bad tier": {view: true, proxy: proxy, tier: "Fleet/../x", want: "default"},
		"view without a proxy": {view: true, tier: "fleet"},
		"no view":              {proxy: proxy, tier: "fleet"},
	} {
		t.Run(name, func(t *testing.T) {
			cs := k8sfake.NewSimpleClientset()
			cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
				TaskDeadline: 15 * time.Minute, NATSURL: "nats://bus:4222", SessionClusterView: tc.view,
				CredentialProxyURL: "http://agent-credential-proxy.test-ns.svc.cluster.local:8765",
				KubeProxyURL:       tc.proxy, KubectlCostTier: tc.tier}
			s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
			rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-9", BusSession: "chat-otter-1a2b", Addressee: "chat-otter-1a2b"}
			if _, err := s.Spawn(context.Background(), rec, "task-9", "", 1, cfg.SessionClusterView); err != nil {
				t.Fatal(err)
			}
			pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-1a2b", metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			got, set := "", false
			for _, e := range pod.Spec.Containers[0].Env {
				if e.Name == "KUBEAGENTS_KUBECTL_COST_TIER" {
					got, set = e.Value, true
				}
			}
			if got != tc.want || set != (tc.want != "") {
				t.Errorf("KUBEAGENTS_KUBECTL_COST_TIER = %q (set %v), want %q", got, set, tc.want)
			}
			// The pod's own memory limit rides with the tier (#8100), from
			// the Downward API, so the admission charges against it under
			// gVisor too.
			var limit *corev1.EnvVar
			for i, e := range pod.Spec.Containers[0].Env {
				if e.Name == "SANDBOX_MEMORY_LIMIT_BYTES" {
					limit = &pod.Spec.Containers[0].Env[i]
				}
			}
			if (limit != nil) != (tc.want != "") {
				t.Fatalf("SANDBOX_MEMORY_LIMIT_BYTES set %v, want %v", limit != nil, tc.want != "")
			}
			if limit != nil {
				ref := limit.ValueFrom
				if limit.Value != "" || ref == nil || ref.ResourceFieldRef == nil ||
					ref.ResourceFieldRef.Resource != "limits.memory" ||
					ref.ResourceFieldRef.ContainerName != pod.Spec.Containers[0].Name {
					t.Errorf("SANDBOX_MEMORY_LIMIT_BYTES = %+v, want the container's limits.memory from the Downward API", *limit)
				}
			}
		})
	}
}

// TestNoClusterViewSpawnsTodaysPod: the flag off renders the pod exactly as
// before - no broker env, one projected audience.
func TestNoClusterViewSpawnsTodaysPod(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute, NATSURL: "nats://bus:4222"}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-9", BusSession: "chat-otter-1a2b", Addressee: "chat-otter-1a2b"}
	if _, err := s.Spawn(context.Background(), rec, "task-9", "", 1, cfg.SessionClusterView); err != nil {
		t.Fatal(err)
	}
	pod, _ := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-1a2b", metav1.GetOptions{})
	for _, e := range pod.Spec.Containers[0].Env {
		if strings.HasPrefix(e.Name, "CREDENTIAL_PROXY_") || e.Name == lib.EnvClusterView || e.Name == "HERMES_HOME" {
			t.Errorf("%s rendered with the view off", e.Name)
		}
	}
	n := 0
	for _, v := range pod.Spec.Volumes {
		if v.Projected != nil {
			n++
		}
	}
	if n != 1 {
		t.Fatalf("%d projected volumes with the view off, want 1", n)
	}
}

// mintSessionName is load-bearing for the callout in a way it was not before,
// and it had no test.
//
// The minted name becomes the pod name, and the pod name is what the API server
// attests and the callout turns into subjects, a consumer name and an inbox
// prefix. A name with a dot in it is a legal pod name and three subject tokens;
// one over 63 characters is refused by the API server at create. The callout
// refuses a bad name rather than issuing wrong grants, so the failure would be
// "every session refused at connect" — pinned at the mint instead.
func TestMintedSessionNamesAreOneSubjectTokenAndALegalPodName(t *testing.T) {
	seen := map[string]bool{}
	for _, profile := range []string{"chat", "platform", "a", "some-longer-profile-name"} {
		for i := 0; i < 200; i++ {
			name := mintSessionName(profile)
			if !lib.ValidSubjectToken(name) {
				t.Fatalf("minted %q, which is not a single dot-free DNS-1123 label; the callout refuses it and the session never connects", name)
			}
			if len(name) > 63 {
				t.Fatalf("minted %q (%d chars); the API server refuses a pod name over 63", name, len(name))
			}
			if !strings.HasPrefix(name, profile+"-") {
				t.Fatalf("minted %q, which does not name its profile", name)
			}
			seen[name] = true
		}
	}
	// Not a collision bound, just a check that the suffix varies at all: a
	// mint that returned one name per profile would make every respawn an
	// AlreadyExists against a terminating predecessor.
	if len(seen) < 100 {
		t.Errorf("only %d distinct names from 800 mints; the suffix is not varying", len(seen))
	}
}

// The capability contract's two halves reach the session pod, and they carry
// the gateway's OWN resolved values rather than defaults the pod would pick.
//
// This is the pairing test for the mint. The gateway mints under
// cfg.AuthorityScope and the executor checks against A2A_AUTHORITY_SCOPE, and
// the verifier compares them — so an unrendered scope is not a missing nicety,
// it is every task refused. It would also be refused *quietly*: the executor's
// fallback is capability.NamespaceScope(""), which is `namespace/-`, and that
// placeholder mismatches any real namespace the gateway minted under — the
// refusal comes from the two scopes differing, not from the placeholder being
// empty of everything, so the failure arrives as a scope refusal and reads
// like a capability bug.
func TestSpawnRendersTheCapabilityContractFromTheGatewaysOwnConfig(t *testing.T) {
	for _, tc := range []struct {
		name         string
		optional     bool
		wantRequired string
	}{
		{"armed", false, "true"},
		{"relaxed for a mixed-version install", true, "false"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cs := k8sfake.NewSimpleClientset()
			cfg := &Config{
				Namespace: "test-ns", WorkerImage: "img",
				SessionServiceAccount: "agent-a2a-session",
				TaskDeadline:          15 * time.Minute,
				CapabilityOptional:    tc.optional,
			}
			// The same call the gateway makes at construction, before it
			// builds a spawner: the scope the pod is told has to be the
			// one the minter will actually use.
			cfg.defaultCapabilityCeiling()
			s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}

			rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1",
				BusSession: "chat-otter-abcd", Addressee: "chat-otter-abcd"}
			if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1, cfg.SessionClusterView); err != nil {
				t.Fatal(err)
			}
			pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-abcd", metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			env := map[string]string{}
			for _, e := range pod.Spec.Containers[0].Env {
				env[e.Name] = e.Value
			}
			if got, want := env["A2A_AUTHORITY_SCOPE"], string(cfg.AuthorityScope); got != want {
				t.Errorf("A2A_AUTHORITY_SCOPE = %q, want %q — the scope the gateway mints under.\n"+
					"An executor checking against a different scope refuses every task it is given.", got, want)
			}
			if env["A2A_AUTHORITY_SCOPE"] == "namespace/-" {
				t.Error("the session pod is told the empty scope; the gateway's own namespace never reached its config")
			}
			if got := env["A2A_CAPABILITY_REQUIRED"]; got != tc.wantRequired {
				t.Errorf("A2A_CAPABILITY_REQUIRED = %q, want %q — one switch arms or relaxes both halves", got, tc.wantRequired)
			}
			// The pod is told nothing it could derive a DIFFERENT scope
			// from. A POD_NAMESPACE here would give the adapter a second
			// source that agrees today and drifts the first time the
			// gateway is given an explicit ceiling.
			if _, ok := env["POD_NAMESPACE"]; ok {
				t.Error("the session pod carries POD_NAMESPACE; that is a second source for a value the gateway already resolved")
			}
		})
	}
}

// A wake reports what a delegation came back with. Given the delegate tool,
// a wake that reads an interim answer ("still checking, the results will
// post here") delegates again, and the chain loops to the depth bound with
// nothing answered (#2819). So a wake's pod has the tool off unless the
// gateway let that wake delegate again (TaskRef.WakeDelegate, #6861); a
// human turn's keeps it.
func TestAWakePodHasNoDelegateToolUnlessTheGatewayLetsItDelegate(t *testing.T) {
	for _, tc := range []struct {
		name, role, want string
		wakeDelegate     bool
	}{
		{"a human turn", "", "on", false},
		{"a wake", taskRoleWake, "off", false},
		{"a wake the gateway let delegate", taskRoleWake, "on", true},
		// The mark means nothing on any other entry: only a wake reads it.
		{"a human turn marked anyway", "", "on", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cs := k8sfake.NewSimpleClientset()
			cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session", TaskDeadline: time.Minute}
			s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
			rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1", BusSession: "chat-otter-wake", Addressee: "chat-otter-wake",
				Tasks: []TaskRef{{ID: "task-1", Addressee: "chat-otter-wake", Role: tc.role, WakeDelegate: tc.wakeDelegate}}}
			if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1, cfg.SessionClusterView); err != nil {
				t.Fatal(err)
			}
			pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-wake", metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			got := ""
			for _, e := range pod.Spec.Containers[0].Env {
				if e.Name == lib.EnvDelegateTool {
					got = e.Value
				}
			}
			if got != tc.want {
				t.Errorf("%s = %q, want %q", lib.EnvDelegateTool, got, tc.want)
			}
		})
	}
}

// The worker reads the conversation so far from a file (lib.EnvPrimerFile),
// so the pod has to carry the primer annotation, mount it through the
// downward API at the path the env names, and mount it read-only. A primer
// left on the annotation alone reaches nobody, and every turn starts cold.
func TestSpawnMountsTheTranscriptPrimerForTheWorker(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session", TaskDeadline: time.Minute}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1", BusSession: "chat-otter-prim", Addressee: "chat-otter-prim"}
	if _, err := s.Spawn(context.Background(), rec, "task-1", "User: hi\n\nYou: hello\n", 1, false); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-prim", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if got := pod.Annotations[annoPrimer]; got != "User: hi\n\nYou: hello\n" {
		t.Errorf("primer annotation = %q", got)
	}

	var envPath string
	for _, e := range pod.Spec.Containers[0].Env {
		if e.Name == lib.EnvPrimerFile {
			envPath = e.Value
		}
	}
	var mountPath string
	for _, m := range pod.Spec.Containers[0].VolumeMounts {
		if m.Name == primerVolume {
			if !m.ReadOnly {
				t.Error("the primer is mounted writable")
			}
			mountPath = m.MountPath
		}
	}
	var fileOK bool
	for _, v := range pod.Spec.Volumes {
		if v.Name != primerVolume || v.DownwardAPI == nil {
			continue
		}
		for _, item := range v.DownwardAPI.Items {
			if item.FieldRef != nil && item.FieldRef.FieldPath == "metadata.annotations['"+annoPrimer+"']" && mountPath+"/"+item.Path == envPath {
				fileOK = true
			}
		}
	}
	if envPath == "" || mountPath == "" || !fileOK {
		t.Errorf("primer not wired: env %s=%q, mount %q, downward-API file at the env's path %v", lib.EnvPrimerFile, envPath, mountPath, fileOK)
	}
}

// The operator renders the exec tier's URL as A2A_CREDENTIAL_PROXY_EXEC_URL;
// FromEnv reads that name, and an unset variable leaves the field empty.
func TestFromEnvReadsTheExecTierURL(t *testing.T) {
	setBaseEnv(t)
	const execURL = "http://agent-credential-proxy-exec-tier.test-ns.svc.cluster.local:8765"
	t.Setenv("A2A_CREDENTIAL_PROXY_EXEC_URL", execURL)
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.CredentialProxyExecURL != execURL {
		t.Errorf("CredentialProxyExecURL = %q, want %q", cfg.CredentialProxyExecURL, execURL)
	}
	t.Setenv("A2A_CREDENTIAL_PROXY_EXEC_URL", "")
	if cfg, err = FromEnv(); err != nil {
		t.Fatal(err)
	}
	if cfg.CredentialProxyExecURL != "" {
		t.Errorf("CredentialProxyExecURL = %q with the variable unset, want empty", cfg.CredentialProxyExecURL)
	}
}

func TestSpawnPropagatesImagePullRefsAndUniverseDomain(t *testing.T) {
	setBaseEnv(t)
	t.Setenv(envImagePullRefs, " mirror-pull , extra-pull , mirror-pull , ")
	t.Setenv(envGoogleCloudUniverseDomain, "universe.example.test")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(cfg.ImagePullRefs, ",") != "mirror-pull,extra-pull" {
		t.Fatalf("ImagePullRefs = %v, want [mirror-pull extra-pull]", cfg.ImagePullRefs)
	}
	if cfg.UniverseDomain != "universe.example.test" {
		t.Fatalf("UniverseDomain = %q, want universe.example.test", cfg.UniverseDomain)
	}

	cs := k8sfake.NewSimpleClientset()
	cfg.Namespace = "test-ns"
	cfg.WorkerImage = "img"
	cfg.SessionServiceAccount = "agent-a2a-session"
	cfg.TaskDeadline = 15 * time.Minute
	cfg.SessionClusterView = true
	cfg.CredentialProxyURL = "http://proxy:8765"
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}

	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1", BusSession: "chat-otter-pull", Addressee: "chat-otter-pull"}
	if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1, cfg.SessionClusterView); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-pull", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(pod.Spec.ImagePullSecrets) != 2 || pod.Spec.ImagePullSecrets[0].Name != "mirror-pull" || pod.Spec.ImagePullSecrets[1].Name != "extra-pull" {
		t.Fatalf("spawned pod ImagePullSecrets = %v, want [mirror-pull extra-pull]", pod.Spec.ImagePullSecrets)
	}
	var gotUniverse string
	for _, ev := range pod.Spec.Containers[0].Env {
		if ev.Name == envGoogleCloudUniverseDomain {
			gotUniverse = ev.Value
		}
	}
	if gotUniverse != "universe.example.test" {
		t.Fatalf("spawned pod %s = %q, want universe.example.test", envGoogleCloudUniverseDomain, gotUniverse)
	}
}

// TestSpawnSetsSessionRuntimeClass verifies that SessionRuntimeClass sets
// spec.runtimeClassName on both cold and warm session pods, omits it when
// empty, and changes warmShape so a runtime-class rollout rotates warm pods.
func TestSpawnSetsSessionRuntimeClass(t *testing.T) {
	const (
		ns                 = "test-ns"
		gvisorRuntimeClass = "gvisor"
		coldPodName        = "chat-otter-cold"
		warmPodName        = "chat-otter-warm"
	)
	newSpawner := func(runtimeClass string) (*podSpawner, *k8sfake.Clientset) {
		cs := k8sfake.NewSimpleClientset()
		cfg := &Config{
			Namespace:             ns,
			WorkerImage:           "img",
			SessionServiceAccount: "agent-a2a-session",
			SessionReuse:          true,
			SessionRuntimeClass:   runtimeClass,
			TaskDeadline:          15 * time.Minute,
		}
		return &podSpawner{cfg: cfg, client: cs, log: slog.Default()}, cs
	}

	plainSpawner, plainCS := newSpawner("")
	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1", BusSession: coldPodName, Addressee: coldPodName, SessionRouted: true}
	if _, err := plainSpawner.Spawn(context.Background(), rec, "task-1", "", 1, false); err != nil {
		t.Fatal(err)
	}
	if err := plainSpawner.SpawnWarm(context.Background(), warmPodName); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{coldPodName, warmPodName} {
		pod, err := plainCS.CoreV1().Pods(ns).Get(context.Background(), name, metav1.GetOptions{})
		if err != nil {
			t.Fatal(err)
		}
		if pod.Spec.RuntimeClassName != nil {
			t.Errorf("plain %s RuntimeClassName = %q, want nil", name, *pod.Spec.RuntimeClassName)
		}
	}

	gvisorSpawner, gvisorCS := newSpawner(gvisorRuntimeClass)
	if _, err := gvisorSpawner.Spawn(context.Background(), rec, "task-1", "", 1, false); err != nil {
		t.Fatal(err)
	}
	if err := gvisorSpawner.SpawnWarm(context.Background(), warmPodName); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{coldPodName, warmPodName} {
		pod, err := gvisorCS.CoreV1().Pods(ns).Get(context.Background(), name, metav1.GetOptions{})
		if err != nil {
			t.Fatal(err)
		}
		if pod.Spec.RuntimeClassName == nil || *pod.Spec.RuntimeClassName != gvisorRuntimeClass {
			t.Errorf("gvisor %s RuntimeClassName = %v, want %q", name, pod.Spec.RuntimeClassName, gvisorRuntimeClass)
		}
	}
	if plainSpawner.warmShape() == gvisorSpawner.warmShape() {
		t.Fatalf("warmShape() unchanged (%q) when SessionRuntimeClass switched to %q; warm pool would not rotate", plainSpawner.warmShape(), gvisorRuntimeClass)
	}
}

// TestSessionRuntimeClassEnvIsTheOperators holds envSessionRuntimeClass equal
// to the operator's a2aSessionRuntimeClassEnvVar across the two Go modules.
func TestSessionRuntimeClassEnvIsTheOperators(t *testing.T) {
	const operatorConst = "a2aSessionRuntimeClassEnvVar"
	file := filepath.Join("..", "..", "k8s-operator", "internal", "controller", "platformagent_a2a_manifests.go")
	parsed, err := parser.ParseFile(token.NewFileSet(), file, nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	for _, decl := range parsed.Decls {
		gen, ok := decl.(*ast.GenDecl)
		if !ok || gen.Tok != token.CONST {
			continue
		}
		for _, spec := range gen.Specs {
			values := spec.(*ast.ValueSpec)
			for i, ident := range values.Names {
				if ident.Name != operatorConst {
					continue
				}
				lit, ok := values.Values[i].(*ast.BasicLit)
				if !ok {
					t.Fatalf("%s is not a string literal", operatorConst)
				}
				got, err := strconv.Unquote(lit.Value)
				if err != nil {
					t.Fatal(err)
				}
				if got != envSessionRuntimeClass {
					t.Fatalf("%s = %q in %s, gateway reads %q", operatorConst, got, file, envSessionRuntimeClass)
				}
				return
			}
		}
	}
	t.Fatalf("%s not found in %s", operatorConst, file)
}
