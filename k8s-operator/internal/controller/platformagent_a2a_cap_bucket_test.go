package controller

import (
	"testing"
	"time"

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
