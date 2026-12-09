/*
Copyright 2026 Google LLC.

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

package controller

import (
	"strconv"
	"strings"
	"testing"
	"time"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// capEditCalls is the cap bucket edits in a nats call log.
func capEditCalls(calls string) []string {
	var edits []string
	for _, line := range strings.Split(calls, "\n") {
		if i := strings.Index(line, " stream edit "); i >= 0 {
			edits = append(edits, line[i+1:])
		}
	}
	return edits
}

// The provision script raises an existing cap bucket's age to the bound and
// never lowers it: a bucket with no age (created before #8910, or put back
// by an older operator's restore) and one younger than the bound are raised
// with one edit of max_age alone, and a bucket at or past the bound is left.
func TestTheProvisionScriptOnlyRaisesTheCapBucketsAge(t *testing.T) {
	const day = 24 * time.Hour
	for _, c := range []struct {
		name     string
		live     time.Duration
		bound    time.Duration
		wantEdit string
	}{
		{"a bucket with no age gets the bound", 0, 7 * day, "stream edit KV_cap --max-age=604800s -f"},
		{"a bucket younger than the bound is raised", 7 * day, 10 * day, "stream edit KV_cap --max-age=864000s -f"},
		{"a bucket at the bound is left", 7 * day, 7 * day, ""},
		{"a bucket past the bound is never lowered", 10 * day, 7 * day, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Setenv(a2aCapBucketMaxAgeEnv, strconv.Itoa(int(c.bound/time.Second)))
			exit, stderr, _, calls := runCapScript(t, map[string]string{"KV_cap.json": capBucketInfoJSON(c.live)})
			if exit != 0 {
				t.Fatalf("exit %d, want 0\nstderr:\n%s", exit, stderr)
			}
			edits := capEditCalls(calls)
			switch {
			case c.wantEdit == "" && len(edits) != 0:
				t.Errorf("edits %q, want none", edits)
			case c.wantEdit != "" && (len(edits) != 1 || edits[0] != c.wantEdit):
				t.Errorf("edits %q, want exactly %q", edits, c.wantEdit)
			}
		})
	}
}

// The read-back: an edit that left the age short, or changed any other field
// of the bucket's config, fails the run rather than reporting the bus
// provisioned. The server's metadata is not config the edit set, and a
// version stamp it rewrites on the update is not a mismatch; nor is an empty
// placement the edit dropped, which is no placement either way.
func TestTheProvisionScriptFailsWhenTheCapBucketReadsBackChanged(t *testing.T) {
	placed := strings.Replace(capBucketInfoJSON(0), `,"allow_direct"`, `,"placement":{"cluster":""},"allow_direct"`, 1)
	for _, c := range []struct {
		name     string
		bucket   string
		also     string
		wantExit int
	}{
		{"another field changed", capBucketInfoJSON(0), `s/"max_bytes":268435456/"max_bytes":1/`, 1},
		{"the age did not take", capBucketInfoJSON(0), `s/"max_age":[0-9]*/"max_age":1/`, 1},
		{"the deny on deletes dropped", capBucketInfoJSON(0), `s/"deny_delete":true/"deny_delete":false/`, 1},
		{"only the server's version stamp moved", capBucketInfoJSON(0), `s/"_nats.ver":"[^"]*"/"_nats.ver":"2.12.15"/`, 0},
		// nats-server 2.10.29 with natscli 0.1.5, as run against the real
		// binaries.
		{"an empty placement dropped", placed, `s/,"placement":{"cluster":""}//`, 0},
		{"a placement set", placed, `s/"placement":{"cluster":""}/"placement":{"cluster":"c2"}/`, 1},
	} {
		t.Run(c.name, func(t *testing.T) {
			if !strings.Contains(c.bucket, `"max_age":0`) {
				t.Fatalf("the case's bucket has no age to raise:\n%s", c.bucket)
			}
			t.Setenv(a2aCapBucketMaxAgeEnv, strconv.Itoa(int(a2aCapBucketMinAge/time.Second)))
			t.Setenv("CAP_EDIT_ALSO", c.also)
			exit, stderr, _, calls := runCapScript(t, map[string]string{"KV_cap.json": c.bucket})
			if len(capEditCalls(calls)) != 1 {
				t.Fatalf("expected the one edit; calls:\n%s", calls)
			}
			if exit != c.wantExit {
				t.Fatalf("exit %d, want %d\nstderr:\n%s", exit, c.wantExit, stderr)
			}
			if c.wantExit != 0 && !strings.Contains(stderr, "does not match") {
				t.Errorf("stderr does not say the read-back failed:\n%s", stderr)
			}
		})
	}
}

// The age the Job is given is checked before the bucket is touched: anything
// but a whole number of seconds from the floor up to nine digits (which keeps
// the nanosecond product inside the shell's 64 bits) fails the run with no
// edit, and so does a bucket whose config can't be read.
func TestTheProvisionScriptRefusesABadCapBucketAge(t *testing.T) {
	for _, v := range []string{"", "abc", "0", "-604800", "604799", "0604800", "604800s", "1000000000"} {
		t.Run(strconv.Quote(v), func(t *testing.T) {
			t.Setenv(a2aCapBucketMaxAgeEnv, v)
			exit, stderr, _, calls := runCapScript(t, map[string]string{"KV_cap.json": capBucketInfoJSON(0)})
			if exit != 1 || !strings.Contains(stderr, a2aCapBucketMaxAgeEnv) {
				t.Fatalf("exit %d, want 1 naming %s\nstderr:\n%s", exit, a2aCapBucketMaxAgeEnv, stderr)
			}
			if edits := capEditCalls(calls); len(edits) != 0 {
				t.Errorf("edits %q, want none", edits)
			}
		})
	}
	t.Run("an unreadable bucket", func(t *testing.T) {
		t.Setenv(a2aCapBucketMaxAgeEnv, "604800")
		exit, stderr, _, calls := runCapScript(t, map[string]string{"KV_cap.json": `{"error":"stream not found"}`})
		if exit != 1 || !strings.Contains(stderr, "could not read the config off the KV_cap stream") {
			t.Fatalf("exit %d, want 1\nstderr:\n%s", exit, stderr)
		}
		if edits := capEditCalls(calls); len(edits) != 0 {
			t.Errorf("edits %q, want none", edits)
		}
	})
}

// The bound reaches the Job as an env var, so it is part of the Job's
// digested name: a profile change that leaves the bound at the floor keeps
// the name (no new run on a default install), and one that raises it is a
// new Job.
func TestTheProvisionJobIsRenamedOnlyWhenTheCapBucketAgeChanges(t *testing.T) {
	agent := a2aTestAgent()
	floor := a2aProvisionJobForm(agent, false, a2aCapBucketMinAge)
	if floor.Name != buildA2AProvisionJob(agent).Name {
		t.Fatalf("buildA2AProvisionJob is not the floor's Job")
	}
	short, _ := a2aCapBucketAge(agent, []agentv1alpha1.AgentProfile{capTestProfile("short", 3600), capTestProfile("unset", 0)})
	if got := a2aProvisionJobForm(agent, false, short).Name; got != floor.Name {
		t.Errorf("profiles under the floor renamed the Job: %s, want %s", got, floor.Name)
	}
	if got := a2aProvisionJobForm(agent, false, a2aCapBucketMinAge+time.Hour).Name; got == floor.Name {
		t.Errorf("a longer bound kept the Job's name %s", got)
	}
	var env string
	for _, e := range floor.Spec.Template.Spec.Containers[0].Env {
		if e.Name == a2aCapBucketMaxAgeEnv {
			env = e.Value
		}
	}
	if env != "604800" {
		t.Errorf("%s = %q, want 604800", a2aCapBucketMaxAgeEnv, env)
	}
}

// The bucket's fixed limits are held on every run, the no-edit path
// included, so a bucket that lost one fails each retry rather than passing
// the first run that finds its age already raised: the Job ends Failed. The
// subject passes in either spelling natscli writes it.
func TestTheProvisionScriptHoldsTheCapBucketsLimitsOnEveryRun(t *testing.T) {
	t.Setenv(a2aCapBucketMaxAgeEnv, strconv.Itoa(int(a2aCapBucketMinAge/time.Second)))
	healthy := capBucketInfoJSON(a2aCapBucketMinAge)
	for _, c := range []struct {
		name    string
		from    string
		to      string
		wantBad string
	}{
		{"the deny on deletes dropped", `"deny_delete":true`, `"deny_delete":false`, "deny_delete"},
		{"discard turned to old", `"discard":"new"`, `"discard":"old"`, "discard"},
		{"another subject added", `"subjects":["$KV.cap.>"]`, `"subjects":["$KV.cap.>","other.>"]`, "subjects"},
		{"more than one value per key", `"max_msgs_per_subject":1,`, `"max_msgs_per_subject":10,`, "max_msgs_per_subject"},
		{"a lower byte limit", `"max_bytes":268435456`, `"max_bytes":1024`, "max_bytes"},
		{"the subject escaped", `"subjects":["$KV.cap.>"]`, `"subjects":["$KV.cap.\u003e"]`, ""},
		{"no byte limit", `"max_bytes":268435456`, `"max_bytes":-1`, ""},
		{"a higher byte limit", `"max_bytes":268435456`, `"max_bytes":536870912`, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			if !strings.Contains(healthy, c.from) {
				t.Fatalf("the fixture has no %s", c.from)
			}
			// The first run passes over the bucket as created; the tampered
			// one is then run twice, as the Job's retries would be.
			if exit, stderr, _, _ := runCapScript(t, map[string]string{"KV_cap.json": healthy}); exit != 0 {
				t.Fatalf("the healthy bucket: exit %d\n%s", exit, stderr)
			}
			tampered := strings.Replace(healthy, c.from, c.to, 1)
			for run := 1; run <= 2; run++ {
				exit, stderr, _, calls := runCapScript(t, map[string]string{"KV_cap.json": tampered})
				if edits := capEditCalls(calls); len(edits) != 0 {
					t.Fatalf("run %d edited the bucket: %q", run, edits)
				}
				if c.wantBad == "" {
					if exit != 0 {
						t.Fatalf("run %d: exit %d, want 0\n%s", run, exit, stderr)
					}
					continue
				}
				if exit != 1 || !strings.Contains(stderr, "no longer holds the limits this render gives it: "+c.wantBad+";") {
					t.Fatalf("run %d: exit %d, want 1 naming %s\n%s", run, exit, c.wantBad, stderr)
				}
			}
		})
	}
}
