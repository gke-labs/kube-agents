package controller

import (
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// capTestProfile is a bound profile with queueTimeoutSeconds q (0 is unset).
func capTestProfile(name string, q int32) agentv1alpha1.AgentProfile {
	return agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: name}, Spec: agentv1alpha1.AgentProfileSpec{QueueTimeoutSeconds: q}}
}

// The capability bucket's age bound: the 7-day floor with the defaults, a
// profile's queue timeout past about 6.7 days raising it and named as the
// cause, an unset queue timeout read as the 1-hour default rather than as no
// wait, and a queue timeout longer than the submit stream keeps anything
// clamped to that retention. A submit stream at the render's 3 days keeps the
// bound at the floor whatever the queue timeouts, so the install here reports
// a live stream kept for 30 days, as an older operator could have created it.
func TestTheCapabilityBucketAgeBound(t *testing.T) {
	const day = 24 * time.Hour
	agent := a2aTestAgent()
	agent.Status.ProfileSubmitMaxAgeSeconds = ptr.To(int64(30 * day / time.Second))
	deadline := resolveProfileMaxTaskDeadline(agent)
	retention := time.Duration(dispatchSubmitRetentionSeconds(agent)) * time.Second
	for _, c := range []struct {
		name       string
		profiles   []agentv1alpha1.AgentProfile
		want       time.Duration
		wantDriver string
	}{
		{"no profiles", nil, a2aCapBucketMinAge, ""},
		{"an unset queue timeout is the default hour", []agentv1alpha1.AgentProfile{capTestProfile("p", 0)}, a2aCapBucketMinAge, ""},
		{"a queue timeout under the floor", []agentv1alpha1.AgentProfile{capTestProfile("p", int32(5*day/time.Second))}, a2aCapBucketMinAge, ""},
		{"a queue timeout past the floor, the longest named", []agentv1alpha1.AgentProfile{
			capTestProfile("short", 3600), capTestProfile("long", int32(2*retention/time.Second)), capTestProfile("mid", int32(retention/2/time.Second)),
		}, retention + deadline + time.Hour, "long"},
	} {
		got, driver := a2aCapBucketAge(agent, c.profiles)
		if got != c.want || driver != c.wantDriver {
			t.Errorf("%s: a2aCapBucketAge = %s, %q; want %s, %q", c.name, got, driver, c.want, c.wantDriver)
		}
	}
	if retention+deadline+time.Hour <= a2aCapBucketMinAge {
		t.Fatalf("the test's long profile must pass the floor: retention %s, deadline %s", retention, deadline)
	}
	// At the render's own retention no queue timeout passes the floor.
	if got, driver := a2aCapBucketAge(a2aTestAgent(), []agentv1alpha1.AgentProfile{capTestProfile("long", 1<<31-1)}); got != a2aCapBucketMinAge || driver != "" {
		t.Errorf("at the render's submit retention: %s, %q; want the floor", got, driver)
	}
}

// The bound follows the install's task deadline cap and the submit stream's
// live retention, the dispatcher's own limits: a lower cap gives a lower
// bound (the live bucket never follows it down; the provision script only
// raises), and a submit stream with no age is held to the year the dispatcher
// allows.
func TestTheCapabilityBucketAgeBoundFollowsTheDispatchersLimits(t *testing.T) {
	long := []agentv1alpha1.AgentProfile{capTestProfile("long", int32(30*24*time.Hour/time.Second))}
	agent := a2aTestAgent()
	agent.Status.ProfileSubmitMaxAgeSeconds = ptr.To(int64(60 * 24 * time.Hour / time.Second))
	before, _ := a2aCapBucketAge(agent, long)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{Profiles: &agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(60)}}}
	after, _ := a2aCapBucketAge(agent, long)
	if want := before - resolveProfileMaxTaskDeadline(a2aTestAgent()) + time.Minute; after != want {
		t.Errorf("with a 60s task deadline cap: %s, want %s", after, want)
	}
	unlimited := a2aTestAgent()
	unlimited.Status.ProfileSubmitMaxAgeSeconds = ptr.To(int64(0))
	huge := []agentv1alpha1.AgentProfile{capTestProfile("huge", 1<<31-1)}
	got, _ := a2aCapBucketAge(unlimited, huge)
	if want := a2aMaxSubmitRetention + resolveProfileMaxTaskDeadline(unlimited) + time.Hour; got != want {
		t.Errorf("a submit stream with no age: %s, want the year's cap %s", got, want)
	}
}

// The highest bound the operator can render: a submit stream held to the
// dispatcher's year, the CRD's ceiling on the task deadline cap (21600s, the
// default), and the longest queue timeout. The verifier refuses a larger one
// (cmd/verifier capBucketMaxAge, pinned there to the same 31561200 seconds).
func TestTheVerifiersCeilingIsTheHighestBound(t *testing.T) {
	agent := a2aTestAgent()
	agent.Status.ProfileSubmitMaxAgeSeconds = ptr.To(int64(0))
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{Profiles: &agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(21600)}}}
	got, _ := a2aCapBucketAge(agent, []agentv1alpha1.AgentProfile{capTestProfile("huge", 1<<31-1)})
	if got != 31561200*time.Second {
		t.Errorf("the highest bound is %s (%d s), want 31561200 s, the verifier's ceiling", got, int64(got/time.Second))
	}
}

// The verifier is given the bound as an env var, so a new bound rolls it, and
// its start raises the bucket's age (#8958).
func TestTheVerifierIsGivenTheCapBucketBound(t *testing.T) {
	agent := a2aTestAgent()
	for _, c := range []struct {
		dep  *appsv1.Deployment
		want string
	}{
		{buildA2AVerifierDeployment(agent), "604800"},
		{buildA2AVerifierDeploymentWithCapAge(agent, 10*24*time.Hour), "864000"},
	} {
		got := ""
		for _, e := range c.dep.Spec.Template.Spec.Containers[0].Env {
			if e.Name == a2aCapBucketMaxAgeEnv {
				got = e.Value
			}
		}
		if got != c.want {
			t.Errorf("%s = %q, want %q", a2aCapBucketMaxAgeEnv, got, c.want)
		}
	}
}
