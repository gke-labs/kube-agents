package workeradapter

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// offPersona writes a persona with two servers: dd, whose broker server is
// datadog, and docs, whose broker server is developer_knowledge. tools is its
// tools list beside read_file.
func offPersona(t *testing.T, tools ...string) string {
	t.Helper()
	dir := t.TempDir()
	manifest := "apiVersion: " + persona.APIVersion + "\nname: gate\ndescription: A persona for the tests of the servers that are off.\ntools:\n  - read_file\n"
	for _, tool := range tools {
		manifest += "  - " + tool + "\n"
	}
	for name, content := range map[string]string{
		persona.ManifestFile: manifest,
		persona.MCPFile:      "servers:\n  dd:\n    broker: datadog\n    include: [search_logs, get_monitor]\n  docs:\n    broker: developer_knowledge\n    include: [search]\n",
		"instructions.md":    "Answer from the logs.\n",
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// offWorker is a profile worker's configuration for the persona at dir, with
// a relay and the broker servers that are off.
func offWorker(dir string, off ...string) ProfileWorkerConfig {
	env := map[string]string{
		EnvCredentialProxyURL:       "http://credential-proxy.ns.svc:8765",
		EnvCredentialProxyTokenFile: "/var/run/broker/token",
		EnvCredentialProxyTaskToken: "/run/task/token",
	}
	return ProfileWorkerConfig{
		PersonaDir:    dir,
		Harness:       persona.CoreAgent,
		Relay:         ProfileRelay("/usr/local/bin/worker-adapter", func(k string) string { return env[k] }),
		MCPServersOff: off,
	}
}

func serverNames(servers []persona.MCPServer) []string {
	names := []string{}
	for _, s := range servers {
		names = append(names, s.Name)
	}
	return names
}

// A persona server whose broker server is off for the profile renders with no
// server and no tools entry, for a grant of the whole server and for grants
// of single tools. The match is on the server's broker, not on its name in the
// persona. With no such name in the list the persona renders whole.
func TestAPersonaServerWhoseBrokerIsOffIsLeftOutOfTheRender(t *testing.T) {
	both := []string{"dd", "docs"}
	for _, tc := range []struct {
		name        string
		tools, off  []string
		wantServers []string
		wantAllowed []string
	}{
		{"off, granted whole", []string{"dd", "docs.search"}, []string{"datadog"}, []string{"docs"}, []string{"read_file", "docs.search"}},
		{"off, single tools granted", []string{"dd.search_logs", "dd.get_monitor", "docs"}, []string{"other", "datadog"}, []string{"docs"}, []string{"read_file", "docs"}},
		{"no list", []string{"dd", "docs.search"}, nil, both, []string{"read_file", "dd", "docs.search"}},
		{"another broker server is off", []string{"dd", "docs.search"}, []string{"observability"}, both, []string{"read_file", "dd", "docs.search"}},
		{"the persona's name of the server, not its broker", []string{"dd", "docs.search"}, []string{"dd"}, both, []string{"read_file", "dd", "docs.search"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logged bytes.Buffer
			out, _, err := renderPersona(offWorker(offPersona(t, tc.tools...), tc.off...), slog.New(slog.NewTextHandler(&logged, nil)))
			if err != nil {
				t.Fatal(err)
			}
			if got := serverNames(out.MCPServers); !reflect.DeepEqual(got, tc.wantServers) {
				t.Errorf("servers = %v, want %v", got, tc.wantServers)
			}
			if !reflect.DeepEqual(out.Allowed, tc.wantAllowed) {
				t.Errorf("tools = %v, want %v", out.Allowed, tc.wantAllowed)
			}
			leftOut := len(tc.wantServers) < len(both)
			if got := strings.Contains(logged.String(), "server=dd broker=datadog"); got != leftOut {
				t.Errorf("the log names the server that is left out: %v, want %v:\n%s", got, leftOut, logged.String())
			}
		})
	}
}

// The turn envelope has no entry for a server that is off, and the grant of
// the rendering builds: no tools entry is left with no server.
func TestTheTurnEnvelopeHasNoEntryForAServerThatIsOff(t *testing.T) {
	for _, tc := range []struct {
		off  []string
		want []string
	}{{[]string{"datadog"}, []string{"docs"}}, {nil, []string{"dd", "docs"}}} {
		out, _, err := renderPersona(offWorker(offPersona(t, "dd", "docs.search"), tc.off...), nil)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := coreAgentProfileDriver(newCoreAgentDriver(), *out, t.TempDir()); err != nil {
			t.Errorf("off %v: the grant of the rendering: %v", tc.off, err)
		}
		line, err := turnDriver(Driver(newCoreAgentDriver()), out.MCPServers, nil).EncodeUser("hello")
		if err != nil {
			t.Fatal(err)
		}
		var env coreagentwire.Envelope
		if err := json.Unmarshal(line, &env); err != nil {
			t.Fatal(err)
		}
		names := []string{}
		for _, s := range env.MCP {
			names = append(names, s.Name)
		}
		if !reflect.DeepEqual(names, tc.want) {
			t.Errorf("off %v: the envelope's servers = %v, want %v", tc.off, names, tc.want)
		}
	}
}

// The operator, a separate module, renders lib.EnvProfileMCPServersOff for
// profile workers under its own constant; the two must stay the same name.
func TestTheOperatorRendersTheSameServersOffName(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "k8s-operator", "internal", "controller", "agentprofile_pool.go"))
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`(?m)^\s*profileWorkerMCPServersOffEnv\s*=\s*"([^"]*)"$`).FindSubmatch(src)
	if m == nil {
		t.Fatal("the operator's source has no constant profileWorkerMCPServersOffEnv with a string value")
	}
	if got := string(m[1]); got != lib.EnvProfileMCPServersOff {
		t.Errorf("the operator's profileWorkerMCPServersOffEnv is %q, and the worker's is %q", got, lib.EnvProfileMCPServersOff)
	}
}
