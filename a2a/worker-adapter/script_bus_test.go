package workeradapter

import (
	"encoding/json"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

func busTestConfig(profile string) Config {
	return Config{Profile: profile, NATSURL: "tls://bus:4222", BusTokenFile: lib.BusTokenPath, PodName: "helpers-unattended-abc12"}
}

func busTestGetenv(k string) string {
	if k == lib.EnvNATSCAFile {
		return "/etc/a2a-bus-ca/ca.crt"
	}
	return ""
}

// A script whose entry opts in to the bus, on the helpers profile, gets
// exactly the worker's own bus URL, CA file and token path, and its pod name
// as the bus user: the user the callout names the pod connection for, so its
// reply subscription is the pod's own.
func TestAnOptedInHelpersScriptGetsThePodsBusSettings(t *testing.T) {
	sc := lib.DispatchScript{Name: "memory-dream", Path: lib.ScriptRoot + "helpers/memory_dream_row.py", TimeoutSeconds: 300, Bus: true}
	got := scriptBusEnv(sc, busTestConfig(lib.ScriptBusProfile), lib.ScriptBusTier, busTestGetenv)
	want := []string{
		"NATS_URL=tls://bus:4222",
		"A2A_BUS_TOKEN_FILE=" + lib.BusTokenPath,
		"A2A_BUS_USER=helpers-unattended-abc12",
		"NATS_CA_FILE=/etc/a2a-bus-ca/ca.crt",
	}
	if !slices.Equal(got, want) {
		t.Errorf("env %q\nwant %q", got, want)
	}
	if lib.ScriptBusProfile != "helpers" || lib.ScriptBusTier != "unattended" {
		t.Errorf("ScriptBusProfile/Tier are %q/%q; the callout grants the curator's subjects to helpers/unattended only", lib.ScriptBusProfile, lib.ScriptBusTier)
	}
}

// Without the opt-in, on any other profile, or with the worker's own bus
// settings incomplete, a script gets no bus setting at all.
func TestNoBusSettingsWithoutTheOptInOrOffHelpers(t *testing.T) {
	in := lib.DispatchScript{Name: "s", Path: lib.ScriptRoot + "s.py", TimeoutSeconds: 60, Bus: true}
	out := in
	out.Bus = false
	noURL := busTestConfig(lib.ScriptBusProfile)
	noURL.NATSURL = ""
	noToken := busTestConfig(lib.ScriptBusProfile)
	noToken.BusTokenFile = ""
	badPod := busTestConfig(lib.ScriptBusProfile)
	badPod.PodName = "a.b"
	helpers := busTestConfig(lib.ScriptBusProfile)
	cases := map[string]struct {
		sc   lib.DispatchScript
		cfg  Config
		tier string
	}{
		"no opt-in on helpers":                         {out, helpers, lib.ScriptBusTier},
		"opt-in on fleet-audit":                        {in, busTestConfig("fleet-audit"), lib.ScriptBusTier},
		"opt-in on helpers-x":                          {in, busTestConfig("helpers-x"), lib.ScriptBusTier},
		"opt-in on cluster":                            {in, busTestConfig("cluster"), lib.ScriptBusTier},
		"opt-in on helpers, read":                      {in, helpers, "read"},
		"opt-in on helpers, a renamed unattended tier": {in, helpers, "nightly"},
		"no bus URL":                                   {in, noURL, lib.ScriptBusTier},
		"no token file":                                {in, noToken, lib.ScriptBusTier},
		"a multi-token pod":                            {in, badPod, lib.ScriptBusTier},
	}
	for name, c := range cases {
		if got := scriptBusEnv(c.sc, c.cfg, c.tier, busTestGetenv); got != nil {
			t.Errorf("%s: a script got bus settings %q", name, got)
		}
	}
}

// A task can't opt a script in: its parameters land under KA_PARAM_, so a
// parameter named for a bus setting is not one.
func TestATaskParameterIsNeverABusSetting(t *testing.T) {
	origin := profileSubmission(t, "t1", "x", map[string]string{"nats_url": "nats:evil", "a2a_bus_user": "agent", "a2a_bus_token_file": "tmp.t"})
	env, err := scriptEnv(origin, func(string) string { return "" })
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range env {
		for _, name := range []string{"NATS_URL=", "A2A_BUS_USER=", "A2A_BUS_TOKEN_FILE=", "NATS_CA_FILE="} {
			if strings.HasPrefix(e, name) {
				t.Errorf("a task parameter became %s", e)
			}
		}
	}
}

// The field is omitted when false, and a script entry without it (an
// operator, CRD or dispatcher from before it) decodes to no opt-in.
func TestTheBusFieldIsOptionalAndFailsClosed(t *testing.T) {
	raw, err := json.Marshal(lib.DispatchScript{Name: "s", Path: lib.ScriptRoot + "s.py", TimeoutSeconds: 60})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), "bus") {
		t.Errorf("a script without the opt-in renders %s", raw)
	}
	var sc lib.DispatchScript
	if err := json.Unmarshal([]byte(`{"name":"s","path":"/opt/kube-agents/scripts/s.py","timeoutSeconds":60}`), &sc); err != nil {
		t.Fatal(err)
	}
	if sc.Bus {
		t.Error("an entry without bus decoded as opted in")
	}
	// The operator renders the key as "bus" (a2aDispatchScript); a renamed
	// tag on either side would leave every opt-in off.
	var on lib.DispatchScript
	if err := json.Unmarshal([]byte(`{"name":"s","path":"/opt/kube-agents/scripts/s.py","timeoutSeconds":60,"bus":true}`), &on); err != nil {
		t.Fatal(err)
	}
	if !on.Bus {
		t.Error(`an entry with "bus":true decoded as not opted in`)
	}
}

// prepareScript appends the bus settings to the environment the script runs
// with, once each and after the hand-off and parameters, on helpers'
// unattended tier only; a task parameter named for one stays under KA_PARAM_.
func TestPrepareScriptHandsTheBusSettingsToAnOptedInHelpersScript(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	writeScript(t, filepath.Join(root, "dream.sh"), "#!/bin/sh\necho ok\n", 0o755)
	t.Setenv(lib.EnvNATSCAFile, "/etc/a2a-bus-ca/ca.crt")
	heldFor := func(bus bool) *held {
		return &held{offer: lib.DispatchMessage{TaskID: "t1"},
			origin:     profileSubmission(t, "t1", "x", map[string]string{"nats_url": "nats:evil", "a2a_bus_user": "agent"}),
			proxyToken: mintProxy(t, kp, "t1", pwPod, "memory-dream", taskcred.AudienceCredentialProxy),
			script:     &lib.DispatchScript{Name: "memory-dream", Path: lib.ScriptRoot + "dream.sh", TimeoutSeconds: 60, Bus: bus}}
	}
	worker := func(profile, tier string) *profileWorker {
		return &profileWorker{cfg: Config{PodName: pwPod, Profile: profile, NATSURL: "tls://bus:4222", BusTokenFile: lib.BusTokenPath},
			pw: ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check, Tier: tier}}
	}
	count := func(env []string, prefix string) (n int, last string) {
		for _, e := range env {
			if strings.HasPrefix(e, prefix) {
				n, last = n+1, e
			}
		}
		return n, last
	}
	sr, why := worker(lib.ScriptBusProfile, lib.ScriptBusTier).prepareScript(heldFor(true), time.Now().Add(time.Minute))
	if why != "" || sr == nil {
		t.Fatalf("refused: %q", why)
	}
	for prefix, want := range map[string]string{
		"NATS_URL=":           "NATS_URL=tls://bus:4222",
		"A2A_BUS_TOKEN_FILE=": "A2A_BUS_TOKEN_FILE=" + lib.BusTokenPath,
		"A2A_BUS_USER=":       "A2A_BUS_USER=" + pwPod,
		"NATS_CA_FILE=":       "NATS_CA_FILE=/etc/a2a-bus-ca/ca.crt",
	} {
		if n, got := count(sr.env, prefix); n != 1 || got != want {
			t.Errorf("%s: %d entries, last %q; want exactly %q", prefix, n, got, want)
		}
	}
	for name, run := range map[string]func() (*scriptRun, string){
		"no opt-in": func() (*scriptRun, string) {
			return worker(lib.ScriptBusProfile, lib.ScriptBusTier).prepareScript(heldFor(false), time.Now().Add(time.Minute))
		},
		"fleet-audit": func() (*scriptRun, string) {
			return worker("fleet-audit", lib.ScriptBusTier).prepareScript(heldFor(true), time.Now().Add(time.Minute))
		},
		"read tier": func() (*scriptRun, string) {
			return worker(lib.ScriptBusProfile, "read").prepareScript(heldFor(true), time.Now().Add(time.Minute))
		},
	} {
		sr, why := run()
		if why != "" || sr == nil {
			t.Fatalf("%s: refused: %q", name, why)
		}
		for _, prefix := range []string{"NATS_URL=", "A2A_BUS_TOKEN_FILE=", "A2A_BUS_USER=", "NATS_CA_FILE="} {
			if n, got := count(sr.env, prefix); n != 0 {
				t.Errorf("%s: the script got %q", name, got)
			}
		}
	}
}
