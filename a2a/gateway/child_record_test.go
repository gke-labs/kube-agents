package gateway

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A delegated child's record artifact (#9795) reaches its profile parent
// beside the result: whole when the gateway's scrub leaves it as it is,
// refused when the scrub changes it, never relayed over the cap.

func completeChildWithRecord(t *testing.T, r *rig, env *lib.Envelope, text string, record []byte) {
	t.Helper()
	ctx := context.Background()
	child := r.execFor(t, env, "cluster")
	part, err := lib.RecordArtifactPart(record)
	if err != nil {
		t.Fatal(err)
	}
	if err := child.PublishArtifact(ctx, lib.Artifact{ArtifactID: "r-" + env.TaskID, Name: lib.ArtifactRecord, Parts: []lib.Part{part}}); err != nil {
		t.Fatal(err)
	}
	if err := child.PublishArtifact(ctx, lib.Artifact{ArtifactID: "a-" + env.TaskID, Name: lib.ArtifactResult,
		Parts: []lib.Part{{Kind: "text", Text: text}}}); err != nil {
		t.Fatal(err)
	}
	if err := child.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
}

func TestAChildsRecordArtifactReachesItsProfileParent(t *testing.T) {
	t.Parallel()
	for name, entries := range map[string][]string{"one child": {"a"}, "a batch": {"a", "b"}} {
		t.Run(name, func(t *testing.T) {
			r := startProfileRig(t)
			_, origin, kids := profileBatchParent(t, r, "console:tab-child-record-"+strings.ReplaceAll(name, " ", "-"), entries...)
			completeChildWithRecord(t, r, kids[0], "capped", []byte(sealedCleanRecord))
			waitFor(t, "the child's end on the parent's .in", func() bool {
				return len(childResultsOn(t, r, "chat", origin.TaskID)) == 1
			})
			got := childResultsOn(t, r, "chat", origin.TaskID)[0]
			if string(got.Record) != sealedCleanRecord || got.RecordRefused != "" || got.Text != "capped" {
				t.Fatalf("parent read record %.40q refused %q text %q, want the record whole", got.Record, got.RecordRefused, got.Text)
			}
		})
	}
}

func TestARecordArtifactTheGatewaysScrubChangesIsRefused(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	_, origin, kids := profileBatchParent(t, r, "console:tab-child-record-scrub", "a")
	completeChildWithRecord(t, r, kids[0], "capped", []byte(sealedPlantedRecord))
	waitFor(t, "the child's end on the parent's .in", func() bool {
		return len(childResultsOn(t, r, "chat", origin.TaskID)) == 1
	})
	got := childResultsOn(t, r, "chat", origin.TaskID)[0]
	if got.Record != nil || got.RecordRefused != childRecordScrubbed {
		t.Fatalf("parent read record %.40q refused %q, want it refused", got.Record, got.RecordRefused)
	}
	if strings.Contains(got.Text, childTestToken) {
		t.Fatalf("the token reached the parent")
	}
}

func TestChildRecordRelaysOnlyAnUnchangedRecordInTheCap(t *testing.T) {
	if rec, why := childRecord([]byte(sealedCleanRecord)); string(rec) != sealedCleanRecord || why != "" {
		t.Errorf("clean: %.40q %q", rec, why)
	}
	if rec, why := childRecord([]byte(sealedPlantedRecord)); rec != nil || why != childRecordScrubbed {
		t.Errorf("planted: %.40q %q", rec, why)
	}
	if rec, why := childRecord(make([]byte, lib.ChildRecordCap+1)); rec != nil || why != "" {
		t.Errorf("over the cap: %d bytes %q", len(rec), why)
	}
}

// A record at the cap is relayed; one whose end would crowd the bus's
// payload limit with the text's escaping goes without it, so the end still
// reaches the parent, which reads the text's capped record.
func TestARecordThatWouldCrowdTheBusLimitIsDroppedAndTheEndStillSent(t *testing.T) {
	t.Parallel()
	big := []byte(strings.Repeat("r", lib.ChildRecordCap))
	for name, tc := range map[string]struct {
		text string
		want bool
	}{
		"plain text":   {text: "capped", want: true},
		"escaped text": {text: strings.Repeat("<", lib.ChildResultTextCap-1024), want: false},
	} {
		t.Run(name, func(t *testing.T) {
			r := startProfileRig(t)
			_, origin, kids := profileBatchParent(t, r, "console:tab-child-record-big-"+strings.ReplaceAll(name, " ", "-"), "a")
			completeChildWithRecord(t, r, kids[0], tc.text, big)
			waitFor(t, "the child's end on the parent's .in", func() bool {
				return len(childResultsOn(t, r, "chat", origin.TaskID)) == 1
			})
			got := childResultsOn(t, r, "chat", origin.TaskID)[0]
			if (len(got.Record) == lib.ChildRecordCap) != tc.want || got.RecordRefused != "" || got.Text != tc.text {
				t.Fatalf("record %d bytes, refused %q, text %d bytes; want relayed=%v", len(got.Record), got.RecordRefused, len(got.Text), tc.want)
			}
		})
	}
}

// A bus that refuses the end with its record (a payload limit under the
// budget) still gets the end, sent again with the text alone.
func TestAnEndRefusedWithItsRecordIsSentAgainWithout(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.childEndPublishHook = func(p lib.Part) error {
		if c, ok := lib.ChildResultOf([]lib.Part{p}); ok && len(c.Record) > 0 {
			return errors.New("maximum payload exceeded")
		}
		return nil
	}
	_, origin, kids := profileBatchParent(t, r, "console:tab-child-record-refused-bus", "a")
	completeChildWithRecord(t, r, kids[0], "capped", []byte(sealedCleanRecord))
	waitFor(t, "the child's end on the parent's .in", func() bool {
		return len(childResultsOn(t, r, "chat", origin.TaskID)) == 1
	})
	got := childResultsOn(t, r, "chat", origin.TaskID)[0]
	if got.Record != nil || got.RecordRefused != "" || got.Text != "capped" {
		t.Fatalf("parent read record %.40q refused %q text %q, want the text alone", got.Record, got.RecordRefused, got.Text)
	}
}

// A child's worker that refused its record has the parent told so, with the
// gateway's fixed reason and no record.
func TestAWorkersRecordRefusalReachesItsProfileParent(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	_, origin, kids := profileBatchParent(t, r, "console:tab-child-record-worker-refused", "a")
	ctx := context.Background()
	child := r.execFor(t, kids[0], "cluster")
	if err := child.PublishArtifact(ctx, lib.Artifact{ArtifactID: "r-" + kids[0].TaskID, Name: lib.ArtifactRecord, Parts: []lib.Part{lib.RecordRefusedPart()}}); err != nil {
		t.Fatal(err)
	}
	if err := child.PublishArtifact(ctx, lib.Artifact{ArtifactID: "a-" + kids[0].TaskID, Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "capped"}}}); err != nil {
		t.Fatal(err)
	}
	if err := child.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child's end on the parent's .in", func() bool {
		return len(childResultsOn(t, r, "chat", origin.TaskID)) == 1
	})
	got := childResultsOn(t, r, "chat", origin.TaskID)[0]
	if got.Record != nil || got.RecordRefused != childRecordWorkerScrubbed || got.Text != "capped" {
		t.Fatalf("parent read record %.40q refused %q text %q, want the worker's refusal", got.Record, got.RecordRefused, got.Text)
	}
}
