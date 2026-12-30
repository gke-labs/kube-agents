package workeradapter

import (
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// TestToolChildrenGetOnlyTheAllowlistMinusCredentials: every name off the
// allowlist is withheld, whatever it is; every allowlisted name passes,
// unless it has a credential word, which withholds it anyway.
func TestToolChildrenGetOnlyTheAllowlistMinusCredentials(t *testing.T) {
	never := []string{
		"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
		"GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GEMINI_BASE_URL",
		"GEMINI_API_KEY", "OPENAI_API_KEY", "AICORE_CLIENT_SECRET", "AI_API_URL", "GW_CLIENT_SECRET",
		"NATS_URL", "NATS_PASSWORD", "A2A_BUS_TOKEN_FILE", "LITELLM_MASTER_KEY", "AGY_LLM_GATEWAY_URL",
		"HF_TOKEN", "GITHUB_TOKEN", "SLACK_BOT_TOKEN", "AWS_SECRET_ACCESS_KEY",
		"SOME_FUTURE_SECRET", "SOME_NEW_SETTING", "api_key", "apiKey",
		// allowlisted prefixes, overridden by a credential word
		"PROFILE_TASK_API_KEY", "PROFILE_TRIGGER_TOKEN",
		// #9852's script-only delegate targets file (scriptdelegate.go): never a
		// tool child's.
		"KA_DELEGATE_TARGETS_FILE",
	}
	keep := []string{
		"PATH", "HOME", "LANG", "LC_ALL", "TERM", "TZ", "KUBECONFIG",
		"CREDENTIAL_PROXY_URL", "CREDENTIAL_PROXY_TOKEN_FILE", "CREDENTIAL_PROXY_TASK_TOKEN_FILE",
		"PROFILE_TASK_PROJECT", "PROFILE_TASK_DRY_RUN", "PROFILE_TRIGGER_STREAM", "PROFILE_TRIGGER_ORIGIN",
		"KUBE_PROXY_URL", "KUBEAGENTS_SCOPE_DECLARED", "FLEET_AUDIT_REPORT_STORE", "KUBE_AGENTS_KUBECONFIG_DIR", "GKE_PROJECT_ID",
		"GOOGLE_CLOUD_UNIVERSE_DOMAIN", "KUBE_AGENTS_VCS_ROOT", "KUBE_AGENTS_VCS_AUTHOR_EMAIL", "GIT_AUTHOR_NAME",
		// a tool-children declared file (declaredfiles.go)
		EnvScopeClusterSetFile,
	}
	var env []string
	for _, n := range append(slices.Clone(never), keep...) {
		env = append(env, n+"=v-"+n)
	}
	got := toolChildEnv(env)
	for _, n := range never {
		if slices.ContainsFunc(got, func(kv string) bool { return strings.HasPrefix(kv, n+"=") }) {
			t.Errorf("%s reaches a tool child", n)
		}
	}
	for _, n := range keep {
		if !slices.Contains(got, n+"=v-"+n) {
			t.Errorf("%s was withheld from a tool child, which needs it", n)
		}
	}
}

// TestDeclaredFileVariablesReachToolChildrenOnlyByScope: a declared file
// whose scope takes in tool children reaches every tool child (the harness
// hands one filtered environment to its shell, MCP stdio servers, hooks and
// sciontool alike), and a script-only one, such as #9852's targets file,
// reaches none, even when the pod's own environment carries it.
func TestDeclaredFileVariablesReachToolChildrenOnlyByScope(t *testing.T) {
	// A test-only script-only entry, shaped like #9852's targets file, which
	// scriptdelegate.go writes itself rather than through declaredFiles.
	scriptOnly := declaredFile{name: "delegate-targets.json", env: "KA_DELEGATE_TARGETS_FILE", scope: declaredScript,
		build: func(*lib.Envelope) ([]byte, bool) { return nil, false }}
	for _, e := range append(slices.Clone(declaredFiles), scriptOnly) {
		got := toolChildEnv([]string{"PATH=/bin", e.env + "=/scratch/declared-x/" + e.name})
		reaches := slices.Contains(got, e.env+"=/scratch/declared-x/"+e.name)
		if want := e.scope&declaredToolChildren != 0; reaches != want {
			t.Errorf("%s (scope %b) reaches tool children: %v, want %v", e.env, e.scope, reaches, want)
		}
	}
}

// TestTheAllowlistHoldsNoCredential: no allowlisted name is caught by the
// credential-word layer (it would be dead weight there), CREDENTIAL_PROXY_*
// aside.
func TestTheAllowlistHoldsNoCredential(t *testing.T) {
	for _, n := range toolChildAllowedNames {
		if credentialish(n) {
			t.Errorf("allowlisted %s has a credential word, so it never passes: drop it or rename it", n)
		}
	}
}

// TestASecretSourcedVariableIsWithheld: a variable the operator names as
// Secret-sourced (EnvToolWithheld) is withheld whatever its name, and a name
// the list doesn't hold, with no credential word, passes.
func TestASecretSourcedVariableIsWithheld(t *testing.T) {
	// Allowlisted names, so the Secret layer is what withholds them.
	env := []string{EnvToolWithheld + "=GITOPS_STATE_PATH, KUBE_PROXY_URL", "GITOPS_STATE_PATH=/s", "KUBE_PROXY_URL=https://x", "GKE_LOCATION=eu"}
	got := toolChildEnv(env)
	for _, n := range []string{"GITOPS_STATE_PATH", "KUBE_PROXY_URL"} {
		if slices.ContainsFunc(got, func(kv string) bool { return strings.HasPrefix(kv, n+"=") }) {
			t.Errorf("Secret-sourced %s reaches a tool child", n)
		}
	}
	if !slices.Contains(got, "GKE_LOCATION=eu") {
		t.Error("an allowlisted name the list doesn't hold was withheld")
	}
	if w := WithheldFromToolChildren(env); !slices.Equal(w, []string{EnvToolWithheld, "GITOPS_STATE_PATH", "KUBE_PROXY_URL"}) {
		t.Errorf("withheld %q", w)
	}
}

// TestAToolChildBuiltFromTheFilteredEnvCannotPrintACredential runs a real
// child with the filtered environment, as a tool would, and has it print its
// environment.
func TestAToolChildBuiltFromTheFilteredEnvCannotPrintACredential(t *testing.T) {
	cmd := exec.Command("/usr/bin/env")
	cmd.Env = toolChildEnv([]string{"PATH=/usr/bin:/bin", "ANTHROPIC_API_KEY=sk-secret-value", "GOOGLE_GEMINI_BASE_URL=http://gw", "NATS_PASSWORD=bus-secret", "HF_TOKEN=hf-secret", "HOME=/h"})
	out, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range []string{"sk-secret-value", "http://gw", "bus-secret", "hf-secret"} {
		if strings.Contains(string(out), s) {
			t.Errorf("a tool child printed %q", s)
		}
	}
	if !strings.Contains(string(out), "HOME=/h") {
		t.Error("an allowlisted variable did not reach the child")
	}
}

// toolWrapperVars is every variable the image's tool wrappers read, by the
// file that reads it: a tool child must see each one, or the wrapper takes
// another path (a session pod's kubectl falls back to the broker, which
// refuses the session caller).
var toolWrapperVars = map[string][]string{
	"deploy/sandbox/session-kubectl.sh":                        {"CREDENTIAL_PROXY_EXEC_URL", "CREDENTIAL_PROXY_REFUSAL_FILE", "CREDENTIAL_PROXY_URL", "HOME", "KUBE_PROXY_MODE", "KUBE_PROXY_URL", "KUBEAGENTS_KUBECTL_COST_TIER", "SANDBOX_MEMORY_LIMIT_BYTES"},
	"deploy/sandbox/kubectl_context_registered.sh":             {"CREDENTIAL_PROXY_TOKEN_FILE", "HOME", "KUBE_PROXY_CA_FILE", "KUBE_PROXY_URL", "KUBECONFIG"},
	"agents/platform/scripts/credential_proxy_client.py":       {"CREDENTIAL_PROXY_TOKEN_FILE", "CREDENTIAL_PROXY_URL", "HERMES_HOME", "KUBE_PROXY_CA_FILE", "KUBE_PROXY_HOST_CONTEXT", "KUBE_PROXY_URL", "KUBECONFIG"},
	"deploy/sandbox/kubectl-admit.py":                          {"KUBEAGENTS_KUBECTL_COST_TIER", "KUBECTL_ADMIT_ON_BUSY", "KUBECTL_ADMIT_GUARD_PATH", "KUBECTL_ADMIT_RUN_DIR"},
	"deploy/sandbox/shell-memory-guard.py":                     {"SANDBOX_MEMORY_LIMIT_BYTES"},
	"agents/platform/scripts/vcs_client.py":                    {"KUBE_AGENTS_LOCAL_GIT", "KUBE_AGENTS_VCS_AUTHOR_NAME", "KUBE_AGENTS_VCS_ROOT", "KUBE_AGENTS_VCS_TTL_HOURS"},
	"a2a/worker-adapter/refusal.go (the write-refusal record)": {"CREDENTIAL_PROXY_REFUSAL_FILE", "CREDENTIAL_PROXY_REFUSAL_TASK"},
}

// TestToolChildrenGetWhatTheToolWrappersRead: every variable the image's
// tool wrappers are known to read reaches a tool child, and each wrapper
// file still mentions the variables listed for it.
func TestToolChildrenGetWhatTheToolWrappersRead(t *testing.T) {
	for file, vars := range toolWrapperVars {
		path, _, _ := strings.Cut(file, " ")
		src, err := os.ReadFile(filepath.Join("..", "..", path))
		if err != nil {
			t.Errorf("%s: %v", path, err)
			continue
		}
		for _, v := range vars {
			if !strings.Contains(string(src), v) {
				t.Errorf("%s no longer mentions %s: update toolWrapperVars", path, v)
			}
			if Withheld(v) {
				t.Errorf("%s (read by %s) is withheld from tool children", v, path)
			}
		}
	}
}

// toolFiles is every script the worker image installs from the repository:
// the .py and .sh sources of a2a/Dockerfile.worker's COPY lines (a copied
// directory contributes its scripts), build-stage copies (--from) aside.
func toolFiles(t *testing.T) []string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("..", "Dockerfile.worker"))
	if err != nil {
		t.Fatal(err)
	}
	joined := strings.ReplaceAll(string(b), "\\\n", " ")
	var out []string
	for _, line := range strings.Split(joined, "\n") {
		f := strings.Fields(line)
		if len(f) < 3 || f[0] != "COPY" {
			continue
		}
		var srcs []string
		from := false
		for _, w := range f[1:] {
			if strings.HasPrefix(w, "--from") {
				from = true
			}
			if !strings.HasPrefix(w, "--") {
				srcs = append(srcs, w)
			}
		}
		if from || len(srcs) < 2 {
			continue
		}
		for _, src := range srcs[:len(srcs)-1] {
			path := filepath.Join("..", "..", src)
			fi, err := os.Stat(path)
			if err != nil {
				continue
			}
			if fi.IsDir() {
				_ = filepath.WalkDir(path, func(p string, d fs.DirEntry, err error) error {
					if err == nil && !d.IsDir() && (strings.HasSuffix(p, ".py") || strings.HasSuffix(p, ".sh")) {
						rel, _ := filepath.Rel(filepath.Join("..", ".."), p)
						out = append(out, rel)
					}
					return nil
				})
			} else if strings.HasSuffix(src, ".py") || strings.HasSuffix(src, ".sh") {
				out = append(out, src)
			}
		}
	}
	slices.Sort(out)
	return slices.Compact(out)
}

// personaFiles is every file of the shipped personas a turn reads or runs:
// each agents/*/persona tree, and agents/cluster/skills, which the image
// copies in as skills. Markdown counts for the commands it tells the model
// to run.
func personaFiles(t *testing.T) []string {
	t.Helper()
	var out []string
	roots, _ := filepath.Glob(filepath.Join("..", "..", "agents", "*", "persona"))
	roots = append(roots, filepath.Join("..", "..", "agents", "cluster", "skills"))
	for _, root := range roots {
		_ = filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
			if err == nil && !d.IsDir() && (strings.HasSuffix(p, ".py") || strings.HasSuffix(p, ".sh") || strings.HasSuffix(p, ".md")) {
				rel, _ := filepath.Rel(filepath.Join("..", ".."), p)
				out = append(out, rel)
			}
			return nil
		})
	}
	slices.Sort(out)
	return out
}

// toolChildWithheldOnPurpose is a variable a tool file or persona reads that
// tool children still don't get, with the reason.
var toolChildWithheldOnPurpose = map[string]string{
	"A2A_DELEGATE_SOCKET":      "read by scripts/lib/delegate_client.py, which a helper script runs: the worker sets it in that one script run's environment (startScriptDelegate), and a model's tool child must not reach a script's delegate socket",
	"KA_DELEGATE_TARGETS_FILE": "read by scripts/lib/delegate_client.py, which a helper script runs: the worker sets it beside A2A_DELEGATE_SOCKET in that one script run's environment (startScriptDelegate), never a tool child's",
	"NODE_NAME":                "a value the model fills in from its evidence (support-escalation-bundle's SKILL.md), not one the pod provides",
	"NODE_ZONE":                "a value the model fills in from its evidence (support-escalation-bundle's SKILL.md), not one the pod provides",
	"CUDA_VERSION":             "names a variable inside cluster workloads' container images, which upgrade_shape_tables.py reads from pod specs, not its own environment",
	"NVIDIA_REQUIRE_CUDA":      "names a variable inside cluster workloads' container images, which upgrade_shape_tables.py reads from pod specs, not its own environment",
	"GO_LICENSES_BIN":          "read by hack/licenses/notices.sh, which runs in the image's build stage and does not ship in the image",
	"LICENSE_FILE":             "read by hack/licenses/notices.sh, which runs in the image's build stage and does not ship in the image",
	"NOTICES_FOR":              "read by hack/licenses/notices.sh, which runs in the image's build stage and does not ship in the image",
	"FEEDBACK_PROMPT_DELAY":    "read by feedback_prompt.py's main(), the Hermes job's entry point; the helpers row runs feedback_prompt_row.py, which takes the delay as KA_PARAM_DELAY and imports feedback_prompt.py only for its message and delay parser",
	"FEEDBACK_PROMPT_ENABLED":  "read by feedback_prompt.py's main(), the Hermes job's entry point; the helpers row runs feedback_prompt_row.py, which takes the switch as KA_PARAM_ENABLED and imports feedback_prompt.py only for its message and delay parser",
	// sa_role_watch.py ships in the image as the helpers profile's script entry.
	// Script mode starts it with its own environment (script.go's scriptHandoffEnv
	// plus KA_PARAM_<NAME>), not a tool child's, and its Hermes path runs on the
	// Platform Agent, outside this image.
	"KA_PARAM_MANAGEMENT_PROJECT": "a script-mode parameter (script.go's scriptParamPrefix), which script mode hands sa_role_watch.py itself; the script is not run as a tool child",
	"KA_PARAM_NAMESPACE":          "a script-mode parameter (script.go's scriptParamPrefix), which script mode hands sa_role_watch.py itself; the script is not run as a tool child",
	"KA_PARAM_DRY_RUN":            "a script-mode parameter (script.go's scriptParamPrefix), which script mode hands the script itself (sa_role_watch.py, the findings nudge); a script is not run as a tool child",
	"SA_ROLE_WATCH_STATE":         "read on sa_role_watch.py's Hermes path, which runs on the Platform Agent, not in this image",
	"SA_ROLE_WATCH_PROJECT":       "read on sa_role_watch.py's Hermes path, which runs on the Platform Agent, not in this image",
	"GCP_PROJECT_ID":              "read on sa_role_watch.py's Hermes path, which runs on the Platform Agent, not in this image",
	// The findings nudge and the modules it imports (scripts/findings-nudge,
	// #5622): run as a profile's script task, which gets the script runner's
	// own environment, never a tool child's.
	"SESSION_KV_ENDPOINT":      "the findings nudge's queue endpoint on the platform agent; a profile pod is given no Session KV address",
	"SESSION_KV_API_KEY":       "the findings nudge's queue key on the platform agent; a profile pod is given no Session KV key",
	"SESSION_KV_DB_PATH":       "chat_notify.py's Session KV database on the platform agent, imported by the findings nudge, and eod_report_generator.py's database path there; a profile pod has none, and the recap's script mode reads the ledger through the broker",
	"FINDINGS_NUDGE_HOME":      "the findings nudge's state-home override on the platform agent; a profile run keeps no state file there",
	"A2A_NOTIFY_PLATFORM":      "chat_notify.py's home-channel routing on the platform agent, imported by the findings nudge; a profile pod posts no home message",
	"A2A_NOTIFY_CONVERSATIONS": "chat_notify.py's home-channel routing on the platform agent, imported by the findings nudge; a profile pod posts no home message",
	"NATS_URL":                 "chat_notify.py's bus connection on the platform agent, imported by the findings nudge; a tool child gets no bus credential",
	"NATS_USER":                "chat_notify.py's bus identity on the platform agent, imported by the findings nudge; a tool child gets no bus credential",
	"A2A_BUS_USER":             "chat_notify.py's bus identity on the platform agent, imported by the findings nudge; a tool child gets no bus credential",
	"NATS_CA_FILE":             "chat_notify.py's bus CA on the platform agent, imported by the findings nudge; a tool child gets no bus credential",
	"KAGE_SLACK_UX":            "the platform agent's Slack presentation switch, read by slack_presenter.py where the findings nudge imports it; unset means on",
	// eod_report_generator.py ships in the image as the helpers profile's
	// script entry too, on the same terms: script mode hands it its own
	// environment, not a tool child's.
	"EOD_EXCLUDE_NAMESPACES": "read by eod_report_generator.py from its own environment on the platform agent; script mode's (script.go's scriptHandoffEnv plus KA_PARAM_<NAME>) does not carry it, so a script run takes the default; the script is not run as a tool child",
	"KA_PARAM_CLUSTER_NAME":  "a script-mode parameter (script.go's scriptParamPrefix), the row's cluster_name, which script mode hands eod_report_generator.py itself; the script is not run as a tool child",
	"CLUSTER_NAME":           "read by eod_report_generator.py from its own environment on the platform agent for the recap's header; a script run reads it from its cluster_name row parameter instead; the script is not run as a tool child",
	// stall_watch.py ships in the image as the helpers profile's stall-watch
	// entry and helpers-cluster's stall-scan entry (#10730), with the modules
	// it imports. Script mode starts it with its own environment, not a tool
	// child's, and nothing a model runs imports those modules.
	"KA_PARAM_CLUSTER":               "a script-mode parameter (script.go's scriptParamPrefix), the stall-scan child's cluster target, which script mode hands stall_watch.py itself; the script is not run as a tool child",
	"KA_PARAM_CUTOVER_AT":            "a script-mode parameter (script.go's scriptParamPrefix), the stall watch row's cutover, which script mode hands stall_watch.py itself; the script is not run as a tool child",
	"KA_PARAM_HERMES_OWNER":          "a script-mode parameter (script.go's scriptParamPrefix), the stall watch row's Hermes job owner, which script mode hands stall_watch.py itself; the script is not run as a tool child",
	"KA_PARAM_PROJECT":               "a script-mode parameter (script.go's scriptParamPrefix), the stall-scan child's cluster target, which script mode hands stall_watch.py itself; the script is not run as a tool child",
	"KA_PARAM_LOCATION":              "a script-mode parameter (script.go's scriptParamPrefix), the stall-scan child's cluster target, which script mode hands stall_watch.py itself; the script is not run as a tool child",
	"KA_PARAM_MIN_AGE_MINUTES":       "a script-mode parameter (script.go's scriptParamPrefix), the stall watch row's alert age, which script mode hands stall_watch.py itself; the script is not run as a tool child",
	"KA_SCHEDULE_SETTINGS_FILE":      "the built-in row's settings file (schedulesettings.go), which the worker names in a script run's own environment and a script child's; stall_watch.py is not run as a tool child",
	"STALL_WATCH_STATE":              "read on stall_watch.py's Hermes path, which runs on the Platform Agent, not in this image; a helper run keeps its state through helper_state",
	"STALL_WATCH_PROJECT":            "stall_watch.py sets it in its own environment from KA_PARAM_MANAGEMENT_PROJECT on a script run (run_as_script) and reads it back; on its Hermes path the Platform Agent sets it; the script is not run as a tool child",
	"STALL_WATCH_EXCLUDE_NAMESPACES": "read on stall_watch.py's Hermes path, which runs on the Platform Agent; a helper run reads the row's settings file instead",
	"STALL_WATCH_MIN_AGE_MINUTES":    "read on stall_watch.py's Hermes path, which runs on the Platform Agent; a helper run reads the row's settings file instead",
	"STALL_WATCH_KINDS":              "read on stall_watch.py's Hermes path, which runs on the Platform Agent; a helper run reads the row's settings file instead",
	"STALL_WATCH_REPORT_SCRIPT":      "an override of stall_report.py's path, read on every path (report_source); unset in a script run, so the script finds stall_report.py beside itself; it is not run as a tool child",
	"KUBEAGENTS_SCOPE_FILE":          "read by fleet_scope_targets.py, which ships here only as stall_watch.py's import; a helper run takes its clusters from the gateway's scope listing, and the file reads are the module's platform-agent path; not run as a tool child",
	"KUBEAGENTS_RESOLVED_SCOPE_FILE": "read by fleet_scope_targets.py, which ships here only as stall_watch.py's import; a helper run takes its clusters from the gateway's scope listing, and the file reads are the module's platform-agent path; not run as a tool child",
	"KUBEAGENTS_SCOPE_CLUSTERS_FILE": "read by fleet_scope_targets.py, which ships here only as stall_watch.py's import; a helper run takes its clusters from the gateway's scope listing, and the file reads are the module's platform-agent path; not run as a tool child",
	"KUBE_PROXY_IN_USE_URL":          "read by gke_endpoint.py, which ships here only as stall_watch.py's import; the platform-agent container sets it for callers that hop into the shell sandbox, and the module is not run as a tool child",
	"HERMES_MANAGED_CONFIG_PATH":     "read by sandbox_exec.py, which ships here only as stall_watch.py's import, for the Hermes config on the platform agent; in this image it is unset, so the default path is missing and the sandbox counts as off, as a helper run needs; the module is not run as a tool child",
}

var (
	pyEnvRead    = regexp.MustCompile(`(?:environ\.get|environ\[|getenv)\(?\s*["']([A-Z][A-Z0-9_]+)["']`)
	pyEnvConst   = regexp.MustCompile(`_ENVS?\s*=\s*\(?((?:\s*["'][A-Z][A-Z0-9_]+["']\s*,?)+)`)
	quotedName   = regexp.MustCompile(`["']([A-Z][A-Z0-9_]+)["']`)
	shEnvRead    = regexp.MustCompile(`\$\{?([A-Z][A-Z0-9_]+)`)
	shAssignment = regexp.MustCompile(`(?:^|[^$\w{])([A-Z][A-Z0-9_]+)=`)
	shRead       = regexp.MustCompile(`\bread\s+(?:-r\s+)?((?:[A-Z][A-Z0-9_]+\s*)+)`)
	mdCode       = regexp.MustCompile("(?s)```.*?```|`[^`\n]+`")
	mdPrintenv   = regexp.MustCompile(`printenv((?:\s+[A-Z][A-Z0-9_]+)+)`)
)

// envNamesRead is every environment variable name a tool file reads, as
// far as a scan can tell: Python's environ/getenv calls and *_ENV(S) string
// constants, and a shell script's $NAME uses minus the names it assigns
// itself.
func envNamesRead(path string, src []byte) []string {
	names := map[string]bool{}
	if strings.HasSuffix(path, ".py") {
		for _, m := range pyEnvRead.FindAllSubmatch(src, -1) {
			names[string(m[1])] = true
		}
		for _, m := range pyEnvConst.FindAllSubmatch(src, -1) {
			for _, q := range quotedName.FindAllSubmatch(m[1], -1) {
				names[string(q[1])] = true
			}
		}
	} else {
		text := src
		if strings.HasSuffix(path, ".md") {
			// A doc's commands: its code spans and fences.
			text = []byte(strings.Join(func() []string {
				var out []string
				for _, m := range mdCode.FindAll(src, -1) {
					out = append(out, string(m))
				}
				return out
			}(), "\n"))
			for _, m := range mdPrintenv.FindAllSubmatch(text, -1) {
				for _, n := range strings.Fields(string(m[1])) {
					names[n] = true
				}
			}
		}
		local := map[string]bool{}
		for _, m := range shAssignment.FindAllSubmatch(text, -1) {
			local[string(m[1])] = true
		}
		for _, m := range shRead.FindAllSubmatch(text, -1) {
			for _, n := range strings.Fields(string(m[1])) {
				local[n] = true
			}
		}
		for _, m := range shEnvRead.FindAllSubmatch(text, -1) {
			if n := string(m[1]); !local[n] {
				names[n] = true
			}
		}
		for n := range names {
			if local[n] {
				delete(names, n)
			}
		}
	}
	out := make([]string, 0, len(names))
	for n := range names {
		out = append(out, n)
	}
	slices.Sort(out)
	return out
}

// TestEveryVariableAToolOrPersonaReadsReachesToolChildren scans every tool
// file the image installs and every shipped persona file for the environment
// variables they read: each must reach a tool child, or be withheld on
// purpose with a reason.
func TestEveryVariableAToolOrPersonaReadsReachesToolChildren(t *testing.T) {
	for _, path := range append(toolFiles(t), personaFiles(t)...) {
		src, err := os.ReadFile(filepath.Join("..", "..", path))
		if err != nil {
			t.Errorf("%s: %v", path, err)
			continue
		}
		for _, n := range envNamesRead(path, src) {
			if _, ok := toolChildWithheldOnPurpose[n]; ok {
				continue
			}
			if Withheld(n) {
				t.Errorf("%s reads %s, which tool children don't get: allow it, or list it in toolChildWithheldOnPurpose with the reason", path, n)
			}
		}
	}
}

// TestTheScanFindsWhatTheWrappersAreKnownToRead checks the scanner against
// the hand-kept list: every variable toolWrapperVars names for a scanned file
// is one the scan finds there, so a scan that went blind would fail here.
func TestTheScanFindsWhatTheWrappersAreKnownToRead(t *testing.T) {
	for file, vars := range toolWrapperVars {
		path, _, _ := strings.Cut(file, " ")
		if !slices.Contains(toolFiles(t), path) {
			continue
		}
		src, err := os.ReadFile(filepath.Join("..", "..", path))
		if err != nil {
			t.Fatal(err)
		}
		found := envNamesRead(path, src)
		for _, v := range vars {
			if !slices.Contains(found, v) {
				t.Errorf("the scan of %s misses %s, which it reads", path, v)
			}
		}
	}
}

// TestTheOperatorRendersTheSameWithheldListName: the operator, a separate
// module, renders lib.EnvToolWithheld for profile workers under its own
// constant; the two must stay the same name.
func TestTheOperatorRendersTheSameWithheldListName(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "k8s-operator", "internal", "controller", "agentprofile_pool.go"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(src), `envToolWithheld = "`+lib.EnvToolWithheld+`"`) {
		t.Errorf("the operator's envToolWithheld is not %q", lib.EnvToolWithheld)
	}
}
