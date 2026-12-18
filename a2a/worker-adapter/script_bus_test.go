package workeradapter

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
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
	got := scriptBusEnv(sc, busTestConfig(lib.ScriptBusProfile), busTestGetenv)
	want := []string{
		"NATS_URL=tls://bus:4222",
		"A2A_BUS_TOKEN_FILE=" + lib.BusTokenPath,
		"A2A_BUS_USER=helpers-unattended-abc12",
		"NATS_CA_FILE=/etc/a2a-bus-ca/ca.crt",
	}
	if !slices.Equal(got, want) {
		t.Errorf("env %q\nwant %q", got, want)
	}
	if lib.ScriptBusProfile != "helpers" {
		t.Errorf("ScriptBusProfile is %q; the callout grants the curator's subjects to helpers only", lib.ScriptBusProfile)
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
	cases := map[string]struct {
		sc  lib.DispatchScript
		cfg Config
	}{
		"no opt-in on helpers":  {out, busTestConfig(lib.ScriptBusProfile)},
		"opt-in on fleet-audit": {in, busTestConfig("fleet-audit")},
		"opt-in on helpers-x":   {in, busTestConfig("helpers-x")},
		"opt-in on cluster":     {in, busTestConfig("cluster")},
		"no bus URL":            {in, noURL},
		"no token file":         {in, noToken},
		"a multi-token pod":     {in, badPod},
	}
	for name, c := range cases {
		if got := scriptBusEnv(c.sc, c.cfg, busTestGetenv); got != nil {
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
}
