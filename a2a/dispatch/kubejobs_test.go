package dispatch

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apiequality "k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/kubernetes/fake"
	k8stesting "k8s.io/client-go/testing"
	"k8s.io/utils/ptr"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The template as the operator renders it, reduced: what matters is that
// the Job carries it untouched.
func kubeJobsTemplate() corev1.PodTemplateSpec {
	return corev1.PodTemplateSpec{
		ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"app.kubernetes.io/component": "profile-worker",
			lib.ProfileNameLabel: "inv", lib.ProfileTierLabel: "unattended"}},
		Spec: corev1.PodSpec{
			RestartPolicy:      corev1.RestartPolicyNever,
			ServiceAccountName: "agentprofile-inv-unattended",
			Containers:         []corev1.Container{{Name: "worker", Image: "worker:1", Env: []corev1.EnvVar{{Name: "PROFILE_WORKER_ONE_SHOT", Value: "1"}}}},
		},
	}
}

// kubeJobsTemplateRaw is kubeJobsTemplate as JSON.
func kubeJobsTemplateRaw(t *testing.T) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(kubeJobsTemplate())
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

// kubeJobsHash is the rendering kubeJobsConfig's reference names.
const kubeJobsHash = "h1"

func kubeJobsConfig(t *testing.T) lib.DispatchConfig {
	t.Helper()
	prof := testProfile("inv", 1, "unattended")
	prof.ActiveDeadlineSeconds = 600
	prof.JobTemplateRef = &lib.DispatchJobTemplateRef{Hash: kubeJobsHash}
	cfg := testDispatchConfig(6, prof)
	cfg.ProfileNamespace = "ns-profiles"
	cfg.JobLabels = map[string]string{"app.kubernetes.io/instance": "ns-pa", lib.DispatchJobLabel: "true"}
	return cfg
}

// newKubeJobsWithParam is NewKubeJobs on kube for cfg, whose profiles' params
// hold kubeJobsTemplate at kubeJobsHash.
func newKubeJobsWithParam(t *testing.T, kube kubernetes.Interface, cfg *lib.DispatchConfig) *KubeJobs {
	t.Helper()
	tmpl := kubeJobsTemplateRaw(t)
	k := NewKubeJobs(kube, func() lib.DispatchConfig { return *cfg })
	k.getTemplate = func(context.Context, string, string) ([]byte, error) {
		return []byte(`{"metadata":{"annotations":{"` + lib.DispatchJobTemplateHashAnnotation + `":"` + kubeJobsHash + `"}},"spec":{"template":` + string(tmpl) + `}}`), nil
	}
	return k
}

// The Job is the template untouched, named by the task, with the config's
// labels and the shape the admission policy requires; a second Launch finds
// it rather than failing.
func TestTheKubeJobIsTheTemplateAsRendered(t *testing.T) {
	cfg := kubeJobsConfig(t)
	kube := fake.NewClientset()
	k := newKubeJobsWithParam(t, kube, &cfg)
	ctx := context.Background()
	for range 2 {
		if _, err := k.Launch(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); err != nil {
			t.Fatal(err)
		}
	}
	job, err := kube.BatchV1().Jobs("ns-profiles").Get(ctx, JobName("inv", "unattended", lib.SubmitKindTop, "task-1"), metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if !apiequality.Semantic.DeepEqual(job.Spec.Template, kubeJobsTemplate()) {
		t.Errorf("the Job's template differs from the config's:\n got %+v\nwant %+v", job.Spec.Template, kubeJobsTemplate())
	}
	for k, v := range cfg.JobLabels {
		if job.Labels[k] != v {
			t.Errorf("Job label %s=%q, want %q", k, job.Labels[k], v)
		}
	}
	if job.Spec.BackoffLimit == nil || *job.Spec.BackoffLimit != 0 {
		t.Errorf("backoffLimit %v, want 0: a task is never re-run", job.Spec.BackoffLimit)
	}
	if job.Spec.Parallelism != nil || job.Spec.Completions != nil || job.Spec.ManualSelector != nil || job.Spec.PodFailurePolicy != nil {
		t.Errorf("the Job sets a field the policy refuses: %+v", job.Spec)
	}
	if job.Spec.TTLSecondsAfterFinished == nil {
		t.Error("no ttlSecondsAfterFinished")
	}
	if d := job.Spec.ActiveDeadlineSeconds; d == nil || *d < 600 {
		t.Errorf("activeDeadlineSeconds %v, want a backstop past the task's 600s", d)
	}
	if job.Annotations[jobTaskAnnotation] != "task-1" {
		t.Errorf("annotations %v", job.Annotations)
	}
	if JobName("inv", "unattended", lib.SubmitKindTop, "task-1") == JobName("inv", "unattended", lib.SubmitKindTop, "task-2") || len(JobName("a", "b", lib.SubmitKindTop, "c")) > 63 {
		t.Error("Job names must differ per task and fit a label value")
	}
}

// A profile the config has no template for is refused, not launched bare.
func TestAKubeJobNeedsATemplate(t *testing.T) {
	cfg := kubeJobsConfig(t)
	cfg.Profiles[0].JobTemplateRef = nil
	kube := fake.NewClientset()
	if _, err := newKubeJobsWithParam(t, kube, &cfg).Launch(context.Background(), "inv", "unattended", lib.SubmitKindTop, "task-1"); err == nil {
		t.Fatal("launched a Job for a profile with no template")
	}
	if jobs, _ := kube.BatchV1().Jobs("ns-profiles").List(context.Background(), metav1.ListOptions{}); len(jobs.Items) != 0 {
		t.Errorf("%d Jobs created", len(jobs.Items))
	}
}

// Pod is the Job's own Ready pod; a failed Job, a failed pod or a Job gone
// is failed; a pod with the Job's label but not controlled by it is not the
// Job's. Delete is idempotent.
// A Launch that finds the task's Job already there (an earlier pass, or a
// restart) reports that Job's creation, so the dispatcher's start window
// counts from when the Job's own deadline does.
func TestAKubeJobIsFoundAgainWithItsCreation(t *testing.T) {
	cfg := kubeJobsConfig(t)
	created := metav1.NewTime(time.Now().Add(-time.Hour).Truncate(time.Second))
	existing, err := buildJob(cfg, &cfg.Profiles[0], kubeJobsTemplateRaw(t), "unattended", lib.SubmitKindTop, "task-1")
	if err != nil {
		t.Fatal(err)
	}
	existing.CreationTimestamp = created
	kube := fake.NewClientset(existing)
	got, err := newKubeJobsWithParam(t, kube, &cfg).Launch(context.Background(), "inv", "unattended", lib.SubmitKindTop, "task-1")
	if err != nil {
		t.Fatal(err)
	}
	if !got.Equal(created.Time) {
		t.Errorf("Launch reported creation %s, want the existing Job's %s", got, created.Time)
	}
}

func TestKubeJobsFindsTheJobsPod(t *testing.T) {
	cfg := kubeJobsConfig(t)
	kube := fake.NewClientset()
	k := newKubeJobsWithParam(t, kube, &cfg)
	ctx := context.Background()
	name := JobName("inv", "unattended", lib.SubmitKindTop, "task-1")
	if _, failed, err := k.Pod(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); err != nil || !failed {
		t.Errorf("no Job: failed %v err %v, want failed", failed, err)
	}
	if _, err := k.Launch(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); err != nil {
		t.Fatal(err)
	}
	job, _ := kube.BatchV1().Jobs("ns-profiles").Get(ctx, name, metav1.GetOptions{})
	job.UID = "job-uid"
	if _, err := kube.BatchV1().Jobs("ns-profiles").Update(ctx, job, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	pod := func(n string, owner *batchv1.Job, ready bool, phase corev1.PodPhase) *corev1.Pod {
		p := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: n, Namespace: "ns-profiles", Labels: map[string]string{jobNameLabel: name}},
			Spec: corev1.PodSpec{ServiceAccountName: "agentprofile-inv-unattended"}, Status: corev1.PodStatus{Phase: phase}}
		if owner != nil {
			p.OwnerReferences = []metav1.OwnerReference{*metav1.NewControllerRef(owner, batchv1.SchemeGroupVersion.WithKind("Job"))}
		}
		if ready {
			p.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}
		}
		return p
	}
	if _, err := kube.CoreV1().Pods("ns-profiles").Create(ctx, pod("impostor", nil, true, corev1.PodRunning), metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	if p, failed, err := k.Pod(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); p != "" || failed || err != nil {
		t.Errorf("only a pod the Job doesn't control: %q %v %v, want none yet", p, failed, err)
	}
	if _, err := kube.CoreV1().Pods("ns-profiles").Create(ctx, pod("job-pod", job, true, corev1.PodRunning), metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	if p, failed, err := k.Pod(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); p != "job-pod" || failed || err != nil {
		t.Errorf("Pod = %q %v %v, want job-pod", p, failed, err)
	}
	job.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobFailed, Status: corev1.ConditionTrue}}
	if _, err := kube.BatchV1().Jobs("ns-profiles").Update(ctx, job, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, failed, _ := k.Pod(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); !failed {
		t.Error("a failed Job isn't failed")
	}
	for range 2 {
		if err := k.Delete(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := kube.BatchV1().Jobs("ns-profiles").Get(ctx, name, metav1.GetOptions{}); !apierrors.IsNotFound(err) {
		t.Errorf("the Job survived Delete: %v", err)
	}
}

// A failed pod of the Job's is failed, even before the Job says so.
func TestAFailedKubeJobPodIsFailed(t *testing.T) {
	cfg := kubeJobsConfig(t)
	kube := fake.NewClientset()
	k := newKubeJobsWithParam(t, kube, &cfg)
	ctx := context.Background()
	if _, err := k.Launch(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); err != nil {
		t.Fatal(err)
	}
	name := JobName("inv", "unattended", lib.SubmitKindTop, "task-1")
	job, _ := kube.BatchV1().Jobs("ns-profiles").Get(ctx, name, metav1.GetOptions{})
	p := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "job-pod", Namespace: "ns-profiles", Labels: map[string]string{jobNameLabel: name},
		OwnerReferences: []metav1.OwnerReference{{APIVersion: "batch/v1", Kind: "Job", Name: name, UID: job.UID, Controller: ptr.To(true)}}},
		Status: corev1.PodStatus{Phase: corev1.PodFailed}}
	if _, err := kube.CoreV1().Pods("ns-profiles").Create(ctx, p, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, failed, err := k.Pod(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); !failed || err != nil {
		t.Errorf("failed %v err %v, want failed", failed, err)
	}
}

// The operator's render (k8s-operator's TestRenderedDispatchJobFixture)
// decodes into lib's config, validates, and builds a Job: the template comes
// through whole (its ServiceAccount, restartPolicy Never, no token
// automount), and the Job carries the operator's labels, the dispatcher's
// marker among them, by which the operator's teardown finds it.
func TestTheRenderedJobConfigBuildsAJob(t *testing.T) {
	raw, err := os.ReadFile("testdata/rendered-dispatch-config-jobs.json")
	if err != nil {
		t.Fatal(err)
	}
	var cfg lib.DispatchConfig
	if err := json.Unmarshal(raw, &cfg); err != nil {
		t.Fatal(err)
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("the rendered config doesn't validate: %v", err)
	}
	job, err := renderedFixtureJob(t, cfg)
	if err != nil {
		t.Fatal(err)
	}
	spec := job.Spec.Template.Spec
	if spec.ServiceAccountName != "agentprofile-tse-unattended" || spec.RestartPolicy != corev1.RestartPolicyNever ||
		spec.AutomountServiceAccountToken == nil || *spec.AutomountServiceAccountToken || len(spec.Containers) == 0 {
		t.Errorf("the template didn't come through whole: %+v", spec)
	}
	if job.Labels[lib.DispatchJobLabel] != "true" || job.Labels["app.kubernetes.io/instance"] != "test-ns-test-agent" {
		t.Errorf("Job labels %v: want the operator's, with %s", job.Labels, lib.DispatchJobLabel)
	}
	if job.Namespace != "test-ns-profiles" {
		t.Errorf("namespace %q", job.Namespace)
	}
}

var updateDispatcherJob = flag.Bool("update-dispatcher-job", false, "rewrite the dispatcher Job fixture the operator's admission envtest admits")

// The operator's envtest for the dispatcher Job admission policy
// (k8s-operator/config/admission/a2a-dispatcher-job-policy.yaml) creates the
// Job in this file as the dispatcher and requires it admitted. Generated here
// by buildJob from the operator's rendered config, so a change to either the
// Job the dispatcher builds or the template the operator renders that the
// policy would refuse fails a test instead of every unattended task.
var dispatcherJobFixture = filepath.Join("..", "..", "k8s-operator", "internal", "controller", "testdata", "a2a-dispatcher-job.json")

func TestTheBuiltJobMatchesTheAdmissionFixture(t *testing.T) {
	raw, err := os.ReadFile("testdata/rendered-dispatch-config-jobs.json")
	if err != nil {
		t.Fatal(err)
	}
	var cfg lib.DispatchConfig
	if err := json.Unmarshal(raw, &cfg); err != nil {
		t.Fatal(err)
	}
	job, err := renderedFixtureJob(t, cfg)
	if err != nil {
		t.Fatal(err)
	}
	job.TypeMeta = metav1.TypeMeta{APIVersion: "batch/v1", Kind: "Job"}
	got, err := json.MarshalIndent(job, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	got = append(got, '\n')
	if *updateDispatcherJob {
		if err := os.WriteFile(dispatcherJobFixture, got, 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(dispatcherJobFixture)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(want) {
		t.Fatalf("the Job buildJob makes no longer matches %s: rerun with -update-dispatcher-job, then the operator's TestTheDispatcherJobPolicy envtest, which admits it", dispatcherJobFixture)
	}
}

// A Job that already finished (its one pod exited, say on an offer a
// stopping dispatcher abandoned) will never take the task: failed, by the
// Job's condition or by its Succeeded pod, rather than waited on for the
// whole start limit.
func TestAFinishedKubeJobIsFailed(t *testing.T) {
	for name, finish := range map[string]func(t *testing.T, kube *fake.Clientset, job *batchv1.Job){
		"complete": func(t *testing.T, kube *fake.Clientset, job *batchv1.Job) {
			job.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}}
			if _, err := kube.BatchV1().Jobs(job.Namespace).Update(context.Background(), job, metav1.UpdateOptions{}); err != nil {
				t.Fatal(err)
			}
		},
		"its pod succeeded": func(t *testing.T, kube *fake.Clientset, job *batchv1.Job) {
			p := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "job-pod", Namespace: job.Namespace, Labels: map[string]string{jobNameLabel: job.Name},
				OwnerReferences: []metav1.OwnerReference{{APIVersion: "batch/v1", Kind: "Job", Name: job.Name, UID: job.UID, Controller: ptr.To(true)}}},
				Status: corev1.PodStatus{Phase: corev1.PodSucceeded}}
			if _, err := kube.CoreV1().Pods(job.Namespace).Create(context.Background(), p, metav1.CreateOptions{}); err != nil {
				t.Fatal(err)
			}
		},
	} {
		t.Run(name, func(t *testing.T) {
			cfg := kubeJobsConfig(t)
			kube := fake.NewClientset()
			k := newKubeJobsWithParam(t, kube, &cfg)
			ctx := context.Background()
			if _, err := k.Launch(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); err != nil {
				t.Fatal(err)
			}
			job, err := kube.BatchV1().Jobs("ns-profiles").Get(ctx, JobName("inv", "unattended", lib.SubmitKindTop, "task-1"), metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			finish(t, kube, job)
			if _, failed, err := k.Pod(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); !failed || err != nil {
				t.Errorf("failed %v err %v, want failed", failed, err)
			}
		})
	}
}

// The dispatcher Job policy's refusal is ErrJobRefusedByPolicy; another
// Forbidden (RBAC, say) is not.
func TestAPolicyRefusalIsTold(t *testing.T) {
	for name, c := range map[string]struct {
		msg  string
		want bool
	}{
		"the policy": {"ValidatingAdmissionPolicy 'kube-agents-a2a-dispatcher-job' with binding 'kube-agents-a2a-dispatcher-job' denied request: must have exactly the pod spec", true},
		"rbac":       {"User cannot create resource jobs", false},
	} {
		t.Run(name, func(t *testing.T) {
			cfg := kubeJobsConfig(t)
			kube := fake.NewClientset()
			kube.PrependReactor("create", "jobs", func(k8stesting.Action) (bool, runtime.Object, error) {
				return true, nil, apierrors.NewForbidden(batchv1.Resource("jobs"), "x", errors.New(c.msg))
			})
			_, err := newKubeJobsWithParam(t, kube, &cfg).Launch(context.Background(), "inv", "unattended", lib.SubmitKindTop, "task-1")
			if err == nil || errors.Is(err, ErrJobRefusedByPolicy) != c.want {
				t.Errorf("err %v: refused-by-policy %v, want %v", err, errors.Is(err, ErrJobRefusedByPolicy), c.want)
			}
		})
	}
}

// renderedFixtureJob launches tse's Job from cfg through Launch, on a fake
// clientset, reading the template from the operator's rendered
// DispatchJobTemplate fixture, and returns the Job it created.
func renderedFixtureJob(t *testing.T, cfg lib.DispatchConfig) (*batchv1.Job, error) {
	t.Helper()
	param, err := os.ReadFile("testdata/rendered-dispatch-job-template.json")
	if err != nil {
		t.Fatal(err)
	}
	kube := fake.NewSimpleClientset()
	k := NewKubeJobs(kube, func() lib.DispatchConfig { return cfg })
	k.getTemplate = func(_ context.Context, ns, name string) ([]byte, error) {
		if ns != cfg.ProfileNamespace || name != "kube-agents-dispatch-job-profile-tse" {
			t.Fatalf("read %s/%s, want the param the config names", ns, name)
		}
		return param, nil
	}
	if _, err := k.Launch(context.Background(), "tse", "unattended", lib.SubmitKindTop, "task-1"); err != nil {
		return nil, err
	}
	return kube.BatchV1().Jobs(cfg.ProfileNamespace).Get(context.Background(), JobName("tse", "unattended", lib.SubmitKindTop, "task-1"), metav1.GetOptions{})
}

// A config that names a template reads it from the param only while the
// param carries the rendering the config names: a param from another
// rendering, or none, holds the launch with ErrJobTemplateNotCurrent, and no
// Job is built. The param read is always the profile's own, and a profile
// with no reference has no template.
func TestTheJobTemplateIsReadOnlyWhenItIsTheConfigsRendering(t *testing.T) {
	ref := &lib.DispatchJobTemplateRef{Hash: "aaaa"}
	param := func(hash string) []byte {
		return []byte(`{"metadata":{"annotations":{"` + lib.DispatchJobTemplateHashAnnotation + `":"` + hash + `"}},"spec":{"template":{"spec":{"containers":[{"name":"w"}]}}}}`)
	}
	cases := []struct {
		name    string
		get     func() ([]byte, error)
		current bool
	}{
		{"current", func() ([]byte, error) { return param("aaaa"), nil }, true},
		{"another rendering", func() ([]byte, error) { return param("bbbb"), nil }, false},
		{"no hash", func() ([]byte, error) {
			return []byte(`{"spec":{"template":{"spec":{"containers":[{"name":"w"}]}}}}`), nil
		}, false},
		{"no containers", func() ([]byte, error) {
			return []byte(`{"metadata":{"annotations":{"` + lib.DispatchJobTemplateHashAnnotation + `":"aaaa"}},"spec":{"template":{"spec":{}}}}`), nil
		}, false},
		{"missing", func() ([]byte, error) {
			return nil, apierrors.NewNotFound(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "dispatchjobtemplates"}, lib.DispatchJobTemplateName("tse"))
		}, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			var asked string
			k := &KubeJobs{getTemplate: func(_ context.Context, _ string, name string) ([]byte, error) { asked = name; return c.get() }}
			prof := &lib.DispatchProfile{Name: "tse", JobTemplateRef: ref}
			tmpl, err := k.jobTemplate(context.Background(), "ns", prof, "unattended")
			if asked != lib.DispatchJobTemplateName("tse") {
				t.Errorf("read %q; want the profile's own param", asked)
			}
			if c.current {
				if err != nil || len(tmpl) == 0 {
					t.Fatalf("template %s, err %v: want the param's", tmpl, err)
				}
				return
			}
			if err == nil || !errors.Is(err, ErrJobTemplateNotCurrent) {
				t.Fatalf("err %v, want the launch held", err)
			}
		})
	}
	k := &KubeJobs{getTemplate: func(context.Context, string, string) ([]byte, error) {
		t.Fatal("a profile with no reference had a param looked up")
		return nil, nil
	}}
	if tmpl, err := k.jobTemplate(context.Background(), "ns", &lib.DispatchProfile{Name: "tse"}, "unattended"); err == nil || len(tmpl) != 0 {
		t.Fatalf("no reference: template %s, err %v; want no template", tmpl, err)
	}
}

// getJobTemplate reads the param at its API path, in the profile namespace,
// and a 404 from the API server reads as NotFound, which jobTemplate turns
// into a held launch.
func TestGetJobTemplateReadsTheParamsPath(t *testing.T) {
	var asked string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked = r.URL.Path
		w.Header().Set("Content-Type", "application/json")
		if strings.HasSuffix(r.URL.Path, "/gone") {
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"kind":"Status","apiVersion":"v1","status":"Failure","reason":"NotFound","code":404}`))
			return
		}
		_, _ = w.Write([]byte(`{"metadata":{"name":"x"}}`))
	}))
	defer srv.Close()
	kube, err := kubernetes.NewForConfig(&rest.Config{Host: srv.URL})
	if err != nil {
		t.Fatal(err)
	}
	k := NewKubeJobs(kube, nil)
	if _, err := k.getTemplate(context.Background(), "test-ns-profiles", "kube-agents-dispatch-job-profile-tse"); err != nil {
		t.Fatal(err)
	}
	if want := "/apis/kubeagents.x-k8s.io/v1alpha1/namespaces/test-ns-profiles/dispatchjobtemplates/kube-agents-dispatch-job-profile-tse"; asked != want {
		t.Errorf("read %s, want %s", asked, want)
	}
	if _, err := k.getTemplate(context.Background(), "test-ns-profiles", "gone"); !apierrors.IsNotFound(err) {
		t.Errorf("a 404 reads as %v, want NotFound", err)
	}
}

// A built Job retains safe-to-evict: "false" on its pod template so the
// cluster autoscaler does not evict a running dispatch pod during scale-down (#8135).
func TestBuiltJobRetainsSafeToEvictAnnotation(t *testing.T) {
	cfg := kubeJobsConfig(t)
	tmpl := kubeJobsTemplate()
	const safeToEvict = "cluster-autoscaler.kubernetes.io/safe-to-evict"
	tmpl.Annotations = map[string]string{safeToEvict: "false"}
	raw, err := json.Marshal(tmpl)
	if err != nil {
		t.Fatal(err)
	}
	job, err := buildJob(cfg, &cfg.Profiles[0], raw, "unattended", lib.SubmitKindTop, "task-1")
	if err != nil {
		t.Fatal(err)
	}
	if got := job.Spec.Template.Annotations[safeToEvict]; got != "false" {
		t.Errorf("built Job safe-to-evict annotation = %q; want %q", got, "false")
	}
}
