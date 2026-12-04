package gateway

import (
	"testing"
)

// On an eval install the door echoes each static-token task's caller as
// evalCaller, on the send's answer and on tasks/get, so an eval harness can
// check every turn ran as the caller it asked for; two callers each see
// their own. Anywhere else the key is absent.
func TestTheDoorEchoesTheEvalCallerOnlyOnAnEvalInstall(t *testing.T) {
	t.Parallel()
	t.Run("eval install", func(t *testing.T) {
		t.Parallel()
		r := startA2ARigTuned(t, func(d *A2ADoor) Adapter { return d }, a2aRigTuning{
			doorOptions: func(o *A2ADoorOptions) { o.EvalCallerEcho = true },
		})
		for _, caller := range []string{a2aTestCaller, a2aTestOtherCaller} {
			sent := taskOf(t, r.rpc(t, caller, a2aMethodSend, sendParams("hello from "+caller, "m-"+caller, "ctx-"+caller, false)))
			if got := sent.Metadata[a2aEvalCallerMetadataKey]; got != caller {
				t.Fatalf("send's %s = %v, want %q", a2aEvalCallerMetadataKey, got, caller)
			}
			got := taskOf(t, r.rpc(t, caller, a2aMethodGet, map[string]any{"id": sent.ID}))
			if got.Metadata[a2aEvalCallerMetadataKey] != caller {
				t.Fatalf("tasks/get's %s = %v, want %q", a2aEvalCallerMetadataKey, got.Metadata[a2aEvalCallerMetadataKey], caller)
			}
		}
	})
	t.Run("any other install", func(t *testing.T) {
		t.Parallel()
		r := startA2ARig(t)
		sent := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("hello", "m-1", "ctx-1", false)))
		got := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": sent.ID}))
		for _, o := range []a2aTaskObject{sent, got} {
			if v, ok := o.Metadata[a2aEvalCallerMetadataKey]; ok {
				t.Fatalf("%s = %v on an install without the eval switch", a2aEvalCallerMetadataKey, v)
			}
		}
	})
}

// The gateway's switch is read only as exactly "true".
func TestTheEvalMemoryCallersSwitchReadsOnlyTrue(t *testing.T) {
	t.Setenv("NATS_URL", "nats://127.0.0.1:4222")
	t.Setenv("NATS_PASSWORD", "pw")
	t.Setenv("DISCORD_TOKEN", "x")
	for _, tc := range []struct {
		raw  string
		want bool
	}{{"", false}, {"True", false}, {"1", false}, {"true", true}} {
		t.Setenv(envEvalMemoryCallers, tc.raw)
		cfg, err := FromEnv()
		if err != nil {
			t.Fatal(err)
		}
		if cfg.EvalMemoryCallers != tc.want {
			t.Errorf("%s=%q: EvalMemoryCallers = %v, want %v", envEvalMemoryCallers, tc.raw, cfg.EvalMemoryCallers, tc.want)
		}
	}
}
