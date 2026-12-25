package main

import (
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"sigs.k8s.io/yaml"
)

// The real sources, relative to this package: the tests build the shipped
// tree from them rather than from fixtures, so a change to a cluster skill
// that breaks the session's copy fails here, not in an image build.
const (
	repoSkillsDir = "../../../agents/cluster/skills"
	// repoPersonaSkillsDir is the cluster agent's persona (#3656): the same
	// skills, read by the profile worker, under the same read-only rule.
	repoPersonaSkillsDir  = "../../../agents/cluster/persona/skills"
	repoPlatformSkillsDir = "../../../agents/platform/skills"
	repoPersona           = "../../persona/session/persona.md"
	repoDockerfile        = "../../Dockerfile.worker"
	harnessHomeEnv        = "CLAUDE_CONFIG_DIR"
	buildOutFlag          = "-out"
	coreAgentOutFlag      = "-core-agent-out"
	coreAgentSessionDir   = "/usr/share/kube-agents/persona/session"
	sessionToolPath       = "./cmd/session-persona"
)

// writeCommandRE finds a command that changes a cluster or a project. It is a
// denylist, written independently of the transform's allowlists, so the two
// have to agree for the read-only test to pass.
var writeCommandRE = regexp.MustCompile(
	`\bkubectl\s+(apply|create|delete|patch|edit|replace|scale|autoscale|annotate|label|set|rollout\s+(?:restart|undo|pause|resume)|cordon|uncordon|drain|taint|expose|run|cp|exec|debug|attach)\b` +
		`|\bgcloud\b[^\n` + "`" + `]*\s(create|delete|update|upgrade|resize|add-iam-policy-binding|remove-iam-policy-binding|set-iam-policy|enable|disable|deploy)\b`)

// otherProgramRE finds a command line that runs a program a session does not
// run (some, such as jq and python3, are in the worker image for the broker's
// shim and the cluster persona, but not for a session's skills). The build has already rewritten a ./scripts/ path to the
// not-shipped placeholder, so a line that starts with the placeholder is a
// program too; the literal is spelled out rather than taken from
// shippedFileArg so the check does not move with the constant.
var otherProgramRE = regexp.MustCompile(`^\s*(\$\s+)?(\./|python3?\s|git\s|jq\s|bash\s|sh\s|<file not in this session>)`)

// unshippedRefRE finds a reference to a file the session does not ship (or a
// SKILL.md path the session must load via the Skill tool instead of reading):
// a scripts/, assets/, references/ or SKILL.md path (same-skill or cross-skill),
// the cluster agent's /opt/data tree or its settings file, starting a word.
// Written independently of filePathRE. A path inside a URL is documentation
// and is not a reference.
var unshippedRefRE = regexp.MustCompile("(^|[\\s(`\"'=,])((\\./|\\.\\./[a-z0-9-]+/|[a-z0-9-]+/)?(assets|scripts|references)/|(\\./|\\.\\./[a-z0-9-]+/|[a-z0-9-]+/)?SKILL\\.md|/opt/data/|SETTINGS\\.md)")

// The shipped-tree check has to see the shapes the rewrite handles, or a
// path the rewrite missed would ship with the check green.
func TestUnshippedRefRESeesAttachedAndListedPaths(t *testing.T) {
	for _, l := range []string{
		"kubectl apply --filename=assets/x.yaml",
		"kubectl apply -f=./assets/x.yaml",
		"kubectl apply -f <file not in this session>,assets/b.yaml",
		"Record as [`references/reporting.md`](references/reporting.md) describes.",
		"Record as [`workload-triage-scan/references/reporting.md`](../workload-triage-scan/references/reporting.md) describes.",
		"Follow `workload-triage-scan/references/reporting.md`.",
		"Routed through [`workload-triage-scan`](../workload-triage-scan/SKILL.md).",
		"Read ../workload-triage-scan/SKILL.md first.",
	} {
		if !unshippedRefRE.MatchString(l) {
			t.Errorf("unshippedRefRE misses %q", l)
		}
	}
	for _, url := range []string{
		"See https://cloud.google.com/kubernetes-engine/docs/tutorials/scripts/setup.sh for more.",
		"See https://example.com/references/reporting.md for more.",
		"See https://example.com/skills/workload-triage-scan/SKILL.md for more.",
	} {
		if unshippedRefRE.MatchString(url) {
			t.Errorf("unshippedRefRE matched URL %q", url)
		}
	}
}

// buildShipped builds into a directory that does not exist yet, as the
// Dockerfile does (/out/core-agent-session), so build creates it and sets
// its mode.
func buildShipped(t *testing.T) string {
	t.Helper()
	out := filepath.Join(t.TempDir(), "core-agent-session")
	if err := build(repoSkillsDir, repoPersona, out); err != nil {
		t.Fatal(err)
	}
	return out
}

// The shipped tree is what the harness loads: the persona at the root and one
// SKILL.md per skill whose frontmatter carries exactly the name, matching its
// directory, and the source's description. A field beyond those two would
// either be ignored or, like allowed-tools, widen what the skill may do.
func TestShippedTreeIsLoadable(t *testing.T) {
	out := buildShipped(t)

	persona, err := os.ReadFile(filepath.Join(out, personaFile))
	if err != nil {
		t.Fatal(err)
	}
	src, _ := os.ReadFile(repoPersona)
	if string(persona) != string(coreAgentLayout.rename(src)) {
		t.Errorf("%s is not the persona source with only the layout's rewrite", personaFile)
	}

	entries, err := os.ReadDir(filepath.Join(out, skillsDir))
	if err != nil {
		t.Fatal(err)
	}
	var shipped []string
	for _, e := range entries {
		shipped = append(shipped, e.Name())
	}
	if !slices.Equal(shipped, sessionSkills) {
		t.Fatalf("shipped skills = %v, want %v", shipped, sessionSkills)
	}

	for _, name := range sessionSkills {
		body, err := os.ReadFile(filepath.Join(out, skillsDir, name, skillFile))
		if err != nil {
			t.Fatal(err)
		}
		fm, rest, err := splitFrontmatter(body)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		var meta map[string]any
		if err := yaml.Unmarshal(fm, &meta); err != nil {
			t.Fatalf("%s: frontmatter: %v", name, err)
		}
		keys := make([]string, 0, len(meta))
		for k := range meta {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		if !slices.Equal(keys, []string{"description", "name"}) {
			t.Errorf("%s: frontmatter keys = %v, want exactly name and description", name, keys)
		}
		if meta["name"] != name {
			t.Errorf("%s: name = %v", name, meta["name"])
		}
		srcBody, _ := os.ReadFile(filepath.Join(repoSkillsDir, name, skillFile))
		srcFM, _, _ := splitFrontmatter(srcBody)
		var srcMeta skillFrontmatter
		_ = yaml.Unmarshal(srcFM, &srcMeta)
		if meta["description"] != srcMeta.Description || srcMeta.Description == "" {
			t.Errorf("%s: description changed in the build: %q", name, meta["description"])
		}
		// Only SKILL.md ships, and the skills toolset gives the model the
		// skill's directory with its text: a path left in would send it
		// looking.
		// Checked in prose and command blocks; a manifest or other inert
		// block is left as written.
		inFence, check := false, true
		for i, l := range strings.Split(string(rest), "\n") {
			if trimmed := strings.TrimSpace(l); strings.HasPrefix(trimmed, codeFence) {
				inFence = !inFence
				check = !inFence || commandBlock(strings.TrimSpace(strings.TrimPrefix(trimmed, codeFence)))
				continue
			}
			if check && unshippedRefRE.MatchString(l) {
				t.Errorf("%s:%d: still points at a file that is not shipped: %s", name, i+1, strings.TrimSpace(l))
			}
			if check && strings.Contains(l, shippedFileProse+" describes") {
				t.Errorf("%s:%d: unrewritten reporting hand-off fell through to file-reference prose: %s", name, i+1, strings.TrimSpace(l))
			}
		}
		if !strings.Contains(string(rest), sessionPreamble) {
			t.Errorf("%s: no session preamble", name)
		}
		for _, unshipped := range unshippedPersonaSkills(string(rest), repoSkillNames(t), sessionSkills) {
			t.Errorf("%s: names unshipped skill %s", name, unshipped)
		}
		// A literal, not clusterAgentOnlyMarker: the check must not move
		// with the constant it checks.
		for _, tool := range []string{"kanban_complete", "kanban_block"} {
			if strings.Contains(string(rest), tool) {
				t.Errorf("%s: still calls the cluster agent's %s", name, tool)
			}
		}
	}
}

// Every command in a shipped skill that changes a cluster or a project sits
// in a code block the propose-only note precedes, and none appears in prose
// or inline code where no note can reach it. A program the image does not
// ship is marked too. Checked against the real skills, so a cluster-skill
// edit that adds an unmarked write fails here.
func TestShippedSkillsMarkEveryWrite(t *testing.T) {
	out := buildShipped(t)
	blocks := 0
	for _, name := range sessionSkills {
		body, err := os.ReadFile(filepath.Join(out, skillsDir, name, skillFile))
		if err != nil {
			t.Fatal(err)
		}
		lines := strings.Split(string(body), "\n")
		lastNote := ""
		inFence := false
		for i, l := range lines {
			trimmed := strings.TrimSpace(l)
			if strings.HasPrefix(trimmed, codeFence) {
				if !inFence {
					lastNote = precedingNote(lines, i)
					blocks++
				}
				inFence = !inFence
				continue
			}
			if writeCommandRE.MatchString(l) {
				if !inFence {
					t.Errorf("%s:%d: a write outside a code block, where no note marks it: %s", name, i+1, trimmed)
				} else if lastNote != proposeOnlyNote {
					t.Errorf("%s:%d: a write in a block not marked propose-only: %s", name, i+1, trimmed)
				}
			}
			if inFence && otherProgramRE.MatchString(l) && lastNote != unavailableNote && lastNote != proposeOnlyNote {
				t.Errorf("%s:%d: a program a session does not run, unmarked: %s", name, i+1, trimmed)
			}
		}
	}
	// The cluster skills teach no writes (the Cluster Agent is read-only and
	// proposes changes in its card), so count code blocks instead: zero would
	// mean the scan read nothing, not that the skills are clean.
	if blocks == 0 {
		t.Fatal("found no code blocks at all; the scan is not reading the skills")
	}
}

// precedingNote returns the note line just above a code fence, skipping one
// blank line, or "".
func precedingNote(lines []string, fence int) string {
	for j := fence - 1; j >= 0 && j >= fence-2; j-- {
		if s := strings.TrimSpace(lines[j]); s != "" {
			return s
		}
	}
	return ""
}

// repoSkillNames returns every skill directory name under agents/cluster/skills
// and agents/platform/skills so the persona check does not depend on a gke-
// name prefix.
func repoSkillNames(t *testing.T) map[string]bool {
	t.Helper()
	names := make(map[string]bool)
	for _, root := range []string{repoSkillsDir, repoPlatformSkillsDir} {
		entries, err := os.ReadDir(root)
		if err != nil {
			t.Fatalf("read %s: %v", root, err)
		}
		dirCount := 0
		for _, e := range entries {
			if e.IsDir() {
				names[e.Name()] = true
				dirCount++
			}
		}
		if dirCount == 0 {
			t.Fatalf("%s holds no skill directories", root)
		}
	}
	return names
}

// unshippedPersonaSkills returns backticked skill names in persona that are not
// in shipped: any backticked token anywhere in the file that matches a skill
// directory in knownSkills (or starts with "gke-"), plus any backticked token
// inside the "## Skills" bullet list regardless of whether a directory exists.
func unshippedPersonaSkills(persona string, knownSkills map[string]bool, shipped []string) []string {
	backtickRE := regexp.MustCompile("`([a-z0-9-]+)`")
	var unshipped []string
	add := func(name string) {
		if !slices.Contains(shipped, name) && !slices.Contains(unshipped, name) {
			unshipped = append(unshipped, name)
		}
	}
	for _, m := range backtickRE.FindAllStringSubmatch(persona, -1) {
		if knownSkills[m[1]] || strings.HasPrefix(m[1], "gke-") {
			add(m[1])
		}
	}
	inSkillsSection := false
	inBullet := false
	for _, line := range strings.Split(persona, "\n") {
		trimmed := strings.TrimSpace(line)
		if strings.HasPrefix(trimmed, "## ") {
			inSkillsSection = trimmed == "## Skills"
			inBullet = false
			continue
		}
		if !inSkillsSection {
			continue
		}
		switch {
		case strings.HasPrefix(line, "- "):
			inBullet = true
		case trimmed == "":
			inBullet = false
		case inBullet && (strings.HasPrefix(line, "  ") || strings.HasPrefix(line, "\t")):
			// wrapped continuation of a bullet under ## Skills
		default:
			inBullet = false
		}
		if inBullet {
			for _, m := range backtickRE.FindAllStringSubmatch(line, -1) {
				add(m[1])
			}
		}
	}
	return unshipped
}

// The persona names the skills the image ships, no more and no fewer, and
// says nothing that points the model at files: vamp-49's no-view check
// (gke-labs#2831) expects no Read, Glob or Grep on a cluster question, and
// skills load through the Skill tool.
func TestPersonaNamesTheShippedSkillsAndNoFiles(t *testing.T) {
	persona, err := os.ReadFile(repoPersona)
	if err != nil {
		t.Fatal(err)
	}
	p := string(persona)
	known := repoSkillNames(t)
	for _, name := range sessionSkills {
		if !known[name] {
			t.Errorf("sessionSkills entry %s has no skill directory", name)
		}
		if !strings.Contains(p, "`"+name+"`") {
			t.Errorf("persona does not name %s", name)
		}
	}
	for _, name := range unshippedPersonaSkills(p, known, sessionSkills) {
		t.Errorf("persona names %s, which the image does not ship", name)
	}
	for _, path := range []string{"SKILL.md", ".claude", "/home/node", "skills/"} {
		if strings.Contains(p, path) {
			t.Errorf("persona names a file path (%q); skills load through the Skill tool", path)
		}
	}

	t.Run("catches unshipped non-gke skills", func(t *testing.T) {
		withSyntheticClusterSkill := make(map[string]bool, len(known)+1)
		for k, v := range known {
			withSyntheticClusterSkill[k] = v
		}
		withSyntheticClusterSkill["pod-image-pull"] = true

		for _, tc := range []struct {
			desc  string
			extra string
			want  string
		}{
			{"unshipped gke cluster skill in prose", "\nSee `gke-rightsizing-checks`.\n", "gke-rightsizing-checks"},
			{"unshipped non-gke cluster skill dir in prose", "\nSee `pod-image-pull`.\n", "pod-image-pull"},
			{"unshipped non-gke platform skill dir in prose", "\nSee `workload-rebalancing`.\n", "workload-rebalancing"},
			{"unknown non-gke bullet under Skills", "", "workload-troubleshooting"},
		} {
			doc := p + tc.extra
			if tc.want == "workload-troubleshooting" {
				doc = strings.Replace(p, "## Skills\n\n", "## Skills\n\n- unknown bullet: `workload-troubleshooting`\n", 1)
			}
			got := unshippedPersonaSkills(doc, withSyntheticClusterSkill, sessionSkills)
			if !slices.Contains(got, tc.want) {
				t.Errorf("%s: unshippedPersonaSkills = %v, want %q", tc.desc, got, tc.want)
			}
		}
	})
}

// The image builds core-agent's session tree with this tool and ships it
// read-only where the worker passes --persona-dir on a session pod. It no
// longer builds or ships a Claude Code home. Read from the Dockerfile
// itself; every extraction must find something.
func TestWorkerImageShipsTheCoreAgentTreeAndNoClaudeHome(t *testing.T) {
	raw, err := os.ReadFile(repoDockerfile)
	if err != nil {
		t.Fatal(err)
	}
	df := string(raw)

	// The RUN line may continue onto the next with a trailing backslash.
	run := regexp.MustCompile(`RUN go run ` + regexp.QuoteMeta(sessionToolPath) + `\s(?:[^\n]|\\\n)*?` + coreAgentOutFlag + `\s+(\S+)`).FindStringSubmatch(df)
	if run == nil {
		t.Fatalf("Dockerfile does not run %s with %s", sessionToolPath, coreAgentOutFlag)
	}
	if !strings.Contains(df, "COPY agents/cluster/skills/ ") {
		t.Error("Dockerfile does not copy agents/cluster/skills into the build stage")
	}
	copyLine := "COPY --from=build " + run[1] + "/ " + coreAgentSessionDir + "/"
	if !strings.Contains(df, copyLine) {
		t.Errorf("Dockerfile lacks %q", copyLine)
	}
	if !strings.Contains(df, "RUN chmod -R a-w "+coreAgentSessionDir) {
		t.Errorf("Dockerfile does not clear the write bits on %s", coreAgentSessionDir)
	}
	for _, gone := range []string{harnessHomeEnv, ".claude", " " + buildOutFlag + " "} {
		for _, l := range strings.Split(df, "\n") {
			if strings.HasPrefix(strings.TrimSpace(l), "#") {
				continue
			}
			if strings.Contains(l, gone) {
				t.Errorf("Dockerfile still builds or ships the Claude Code home (%q): %q", gone, strings.TrimSpace(l))
			}
		}
	}
}

// The tree is built group- and world-unwritable. COPY --from keeps these
// modes, so this plus root ownership is what stops the harness (uid 1000)
// editing a shipped file or the skills directory in place. The harness owns
// the config directory above them, so it is not a boundary against it.
func TestShippedTreeIsNotWritableByOthers(t *testing.T) {
	out := buildShipped(t)
	n := 0
	err := filepath.Walk(out, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		n++
		want := os.FileMode(fileMode)
		if info.IsDir() {
			want = dirMode
		}
		if info.Mode().Perm()&0o022 != 0 || info.Mode().Perm() != want {
			t.Errorf("%s is mode %o, want %o; group or others must not write it", path, info.Mode().Perm(), want)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if n < len(sessionSkills)+2 {
		t.Fatalf("walked %d entries; the tree is not there", n)
	}
}

// An -out directory that already exists is the caller's: build writes into
// it and leaves its mode alone (-out /tmp must keep /tmp's sticky bit).
func TestBuildLeavesAnExistingOutDirsMode(t *testing.T) {
	out := t.TempDir()
	const callerMode = 0o750
	if err := os.Chmod(out, callerMode); err != nil {
		t.Fatal(err)
	}
	if err := build(repoSkillsDir, repoPersona, out); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(out)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != callerMode {
		t.Errorf("build changed the existing -out dir to %o, want %o", info.Mode().Perm(), callerMode)
	}
	skills, err := os.Stat(filepath.Join(out, skillsDir))
	if err != nil {
		t.Fatal(err)
	}
	if skills.Mode().Perm() != dirMode {
		t.Errorf("%s is %o, want %o", skillsDir, skills.Mode().Perm(), dirMode)
	}
}

func TestTransformDropsFrontmatterBeyondNameAndDescription(t *testing.T) {
	src := "---\nname: demo\ndescription: A demo.\nallowed-tools: Bash\nhooks:\n  PreToolUse: []\n---\n\n# Demo\n\nBody.\n"
	out, err := transformSkill("demo", []byte(src))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(out), "allowed-tools") || strings.Contains(string(out), "hooks") {
		t.Errorf("a widening field survived:\n%s", out)
	}
}

func TestTransformRefusesABrokenSkill(t *testing.T) {
	for name, src := range map[string]string{
		"name mismatch":     "---\nname: other\ndescription: d\n---\n# T\n",
		"no description":    "---\nname: demo\n---\n# T\n",
		"no frontmatter":    "# T\n",
		"unclosed":          "---\nname: demo\ndescription: d\n# T\n",
		"bad yaml":          "---\nname: demo\ndescription: a: b: c\n---\n# T\n",
		"description > max": "---\nname: demo\ndescription: " + strings.Repeat("x", maxSkillDescriptionLen+1) + "\n---\n# T\n",
	} {
		if _, err := transformSkill("demo", []byte(src)); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

// The classifier is an allowlist: a kubectl or gcloud verb it does not know
// is a write, and a filter after a read is a pipe, not a missing program.
func TestClassifyBlock(t *testing.T) {
	for _, tc := range []struct {
		lang string
		body string
		want blockClass
	}{
		{"bash", "kubectl get pods -n x", blockRead},
		{"bash", "kubectl -n x describe pod p", blockRead},
		{"bash", "kubectl frobnicate pods", blockWrite},
		{"bash", "kubectl rollout restart deploy/x", blockWrite},
		{"bash", "gcloud container clusters describe c --region r", blockRead},
		{"bash", "gcloud logging read \"a | b\" --project p", blockRead},
		{"bash", "gcloud container clusters update c \\\n  --enable-x", blockWrite},
		{"bash", "gcloud services enable x", blockWrite},
		{"bash", "kubectl get deploy x -o yaml | grep probe", blockPipe},
		{"bash", "kubectl get cm x -o yaml | kubectl apply -f -", blockWrite},
		{"bash", "./scripts/audit.sh a b", blockUnavailable},
		{"bash", "# a comment\n\nkubectl get ns", blockRead},
		{"yaml", "kind: Pod", blockInert},
		{"", "$ python3 x.py\nOBJECT ROW", blockUnavailable},
		{"", "plain output", blockInert},
		{"bash", "kubectl auth can-i list pods", blockWrite},
		{"bash", "kubectl auth whoami", blockWrite},
		{"bash", "kubectl auth reconcile -f rbac.yaml", blockWrite},
		{"bash", "kubectl config view", blockWrite},
		{"bash", "kubectl config get-clusters", blockWrite},
		{"bash", "kubectl config current-context", blockRead},
		{"bash", "kubectl cluster-info", blockRead},
		{"bash", "kubectl cluster-info dump", blockWrite},
		{"bash", "kubectl cluster-info --output-directory=/tmp/x dump", blockWrite},
		{"bash", "kubectl rollout history deploy/x", blockRead},
		{"bash", "kubectl rollout status deploy/x", blockWrite},
		{"bash", "kubectl wait --for=condition=Ready pod/p", blockWrite},
		{"bash", "gcloud iam service-accounts describe sa@p.iam.gserviceaccount.com", blockWrite},
		{"bash", "gcloud sql instances list", blockWrite},
		{"bash", "gcloud run services describe s", blockWrite},
		{"bash", "gcloud container clusters get-credentials c --region r", blockRead},
		{"bash", "gcloud container clusters list", blockRead},
		{"bash", "gcloud beta compute advice capacity --region r", blockRead},
		{"bash", "gcloud compute advice capacity --region r", blockWrite},
		{"bash", "gcloud --project p container clusters list", blockWrite},
		// A kubectl write verb that wraps another kubectl or gcloud is the
		// write its own verb makes it, not a wrapper.
		{"bash", "kubectl exec p -- gcloud auth list", blockWrite},
		{"bash", "kubectl debug node/n -it --image=busybox -- kubectl get pods", blockWrite},
		{"bash", "kubectl run tmp --image=bitnami/kubectl -- kubectl version", blockWrite},
		// An escaped quote inside a double-quoted filter does not end it,
		// so a pipe later in the filter is not a pipe.
		{"bash", `gcloud logging read "resource.labels.pod_name=\"p\" AND textPayload=~\"a|b\"" --project p`, blockRead},
		{"bash", `gcloud logging read "x=\"y\"" | head`, blockPipe},
		{"bash", "kubectl config use-context other", blockWrite},
		{"bash", "env FOO=1 kubectl delete pod p", blockWrite},
		{"bash", "kubectl get pods -o name | xargs kubectl delete", blockWrite},
		{"bash", "timeout 5 kubectl get pods", blockUnavailable},
		// A console block is a transcript: only its "$ " lines are commands,
		// and the rest is output. Same for an untagged block.
		{"console", "$ kubectl get pods -n x\nNAME READY STATUS", blockRead},
		{"console", "$ kubectl delete pod p -n x\npod \"p\" deleted", blockWrite},
		{"console", "NAME READY STATUS", blockInert},
		{"", "$ kubectl get pods -n x\nNAME READY STATUS", blockRead},
		{"", "$ kubectl get pods \\\n  -n x\nNAME READY STATUS", blockRead},
		// A "$ " prompt in a shell block is stripped from that line; its
		// unprompted neighbours are still commands.
		{"bash", "$ kubectl get pods -n x", blockRead},
		{"bash", "$ kubectl get pods -n x\nkubectl delete pod p", blockWrite},
	} {
		if got := classifyBlock(tc.lang, strings.Split(tc.body, "\n")); got != tc.want {
			t.Errorf("classifyBlock(%q, %q) = %d, want %d", tc.lang, tc.body, got, tc.want)
		}
	}
}

// A cluster-agent section's own text is replaced by its heading and the
// session note; its siblings survive, the title section that contains it is
// not the one replaced, and a subsection that does not call the tool itself
// is kept.
func TestReplaceClusterAgentSections(t *testing.T) {
	src := strings.Split("# Title\n\nIntro.\n\n## Step 1\n\nKeep.\n\n## Step 2\n\nCall kanban_complete(x).\n\n### Detail\n\nMore.\n\n## Step 3\n\nKeep too.", "\n")
	got := strings.Join(replaceClusterAgentSections(src), "\n")
	for _, want := range []string{"Intro.", "## Step 1", "Keep.", "## Step 2", sessionReportNote, "### Detail", "More.", "## Step 3", "Keep too."} {
		if !strings.Contains(got, want) {
			t.Errorf("lost %q:\n%s", want, got)
		}
	}
	if strings.Contains(got, "kanban_complete") {
		t.Errorf("kept kanban_complete:\n%s", got)
	}
}

// A marker in a parent section's intro replaces that intro only: the
// diagnostic steps nested under it are the skill, and they ship.
func TestReplaceClusterAgentSectionsKeepsAParentsChildren(t *testing.T) {
	src := strings.Split("# Title\n\nIntro.\n\n## Diagnostic Workflow\n\nFile the result with `kanban_complete` when you are done.\n\n### Step 0\n\n```bash\nkubectl get pods -n x\n```\n\n#### Step 0a\n\nCheck events.\n\n### Step 1\n\nRead the logs.\n\n## Notes\n\nLast.", "\n")
	got := strings.Join(replaceClusterAgentSections(src), "\n")
	for _, want := range []string{"Intro.", "## Diagnostic Workflow", sessionReportNote, "### Step 0", "kubectl get pods -n x", "#### Step 0a", "Check events.", "### Step 1", "Read the logs.", "## Notes", "Last."} {
		if !strings.Contains(got, want) {
			t.Errorf("lost %q:\n%s", want, got)
		}
	}
	if strings.Contains(got, "kanban_") {
		t.Errorf("kept the marker:\n%s", got)
	}
}

func TestPreambleSkipsHeadingsInsideCodeBlocks(t *testing.T) {
	got := insertPreamble(strings.Split("```bash\n# a comment\n```\n# Title\nBody", "\n"))
	i := slices.Index(got, sessionPreamble)
	if i < 1 || got[i-2] != "# Title" {
		t.Errorf("preamble placed at %d:\n%s", i, strings.Join(got, "\n"))
	}
}

// A console transcript of a read ships with no note: the session can run it.
func TestConsoleTranscriptOfAReadIsNotMarked(t *testing.T) {
	src := "---\nname: demo\ndescription: A demo.\n---\n\n# Demo\n\n```console\n$ kubectl get pods -n x\nNAME READY STATUS\n```\n"
	out, err := transformSkill("demo", []byte(src))
	if err != nil {
		t.Fatal(err)
	}
	for _, note := range []string{unavailableNote, proposeOnlyNote, pipeNote} {
		if strings.Contains(string(out), note) {
			t.Errorf("a read-only console block was marked %q:\n%s", note, out)
		}
	}
}

// The cluster agent reads the source skills, not the session tree, and it is
// read-only (agents/cluster/SOUL.md, Read-Only Boundary), so a source skill
// that teaches a write fails here even though the session build would mark it.
// The cluster persona's copies are read-only too and are checked the same
// way. Both sides check the same skills: gke-load-bearing-change is left out of
// each because its prose names `kubectl apply` while explaining managedFields.
func TestSourceSkillsTeachNoWrites(t *testing.T) {
	var files []string
	for _, name := range sessionSkills {
		files = append(files,
			filepath.Join(repoSkillsDir, name, skillFile),
			filepath.Join(repoPersonaSkillsDir, name, skillFile))
	}
	for _, file := range files {
		body, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		for i, l := range strings.Split(string(body), "\n") {
			if writeCommandRE.MatchString(l) {
				t.Errorf("%s:%d: teaches a write; propose the change instead: %s", file, i+1, strings.TrimSpace(l))
			}
		}
	}
}

// A block that writes is marked as a proposal. The shipped skills teach no
// writes any more, so this fixture is what exercises the mark.
func TestWriteBlockIsMarkedProposeOnly(t *testing.T) {
	src := "---\nname: demo\ndescription: A demo.\n---\n\n# Demo\n\n```bash\ngcloud container clusters update c --location l --enable-shielded-nodes\n```\n"
	out, err := transformSkill("demo", []byte(src))
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(string(out), "\n")
	i := slices.IndexFunc(lines, func(l string) bool { return strings.HasPrefix(strings.TrimSpace(l), codeFence) })
	if i < 0 || precedingNote(lines, i) != proposeOnlyNote {
		t.Errorf("the write block is not marked propose-only:\n%s", out)
	}
}

// writeCommandRE is the read-only test's only detector, and the shipped skills
// no longer give it anything to find, so its matches are pinned here.
func TestWriteCommandRE(t *testing.T) {
	for _, tc := range []struct {
		line  string
		write bool
	}{
		{"kubectl scale deployment web --replicas=3", true},
		{"kubectl autoscale deployment web --min=1 --max=10", true},
		{"kubectl apply -f assets/hpa-example.yaml", true},
		{"kubectl label --overwrite ns x pod-security.kubernetes.io/enforce=restricted", true},
		{"gcloud container clusters update c --location l --enable-vertical-pod-autoscaling", true},
		{"gcloud iam service-accounts add-iam-policy-binding sa --role roles/iam.workloadIdentityUser", true},
		{"kubectl get deployment web -o yaml", false},
		{"kubectl describe hpa web", false},
		{"gcloud container clusters describe c --location l", false},
	} {
		if got := writeCommandRE.MatchString(tc.line); got != tc.write {
			t.Errorf("writeCommandRE.MatchString(%q) = %v, want %v", tc.line, got, tc.write)
		}
	}
}

// A path is rewritten where it starts a word in prose or a command block,
// and left alone inside a URL or a block that is not commands.
func TestReplaceFileReferences(t *testing.T) {
	for _, tc := range []struct{ name, in, want string }{
		{"url in prose",
			"See https://cloud.google.com/kubernetes-engine/docs/tutorials/scripts/setup.sh for more.",
			"See https://cloud.google.com/kubernetes-engine/docs/tutorials/scripts/setup.sh for more."},
		{"manifest in a yaml block",
			"```yaml\nmountPath: /opt/data/scripts\n```",
			"```yaml\nmountPath: /opt/data/scripts\n```"},
		{"json block",
			"```json\n{\"path\": \"scripts/x.sh\"}\n```",
			"```json\n{\"path\": \"scripts/x.sh\"}\n```"},
		{"text block",
			"```text\nscripts/x.sh\n```",
			"```text\nscripts/x.sh\n```"},
		{"path in prose",
			"Run scripts/x.sh first.",
			"Run " + shippedFileProse + " first."},
		{"path at line start",
			"SETTINGS.md holds it.",
			shippedFileProse + " holds it."},
		{"path in parentheses",
			"(see ./assets/a.yaml)",
			"(see " + shippedFileProse + ")"},
		{"inline code",
			"Use `scripts/x.sh`.",
			"Use " + shippedFileProse + "."},
		{"markdown link",
			"Use [the script](scripts/x.sh).",
			"Use " + shippedFileProse + "."},
		{"bash block",
			"```bash\n./scripts/audit.sh a\npython3 /opt/data/scripts/r.py\n```",
			"```bash\n" + shippedFileArg + " a\npython3 " + shippedFileArg + "\n```"},
		{"console block",
			"```console\n$ kubectl apply -f assets/a.yaml\n```",
			"```console\n$ kubectl apply -f " + shippedFileArg + "\n```"},
		{"untagged block",
			"```\n$ python3 /opt/data/scripts/r.py\n```",
			"```\n$ python3 " + shippedFileArg + "\n```"},
		{"attached long flag",
			"```bash\nkubectl apply --filename=assets/x.yaml\n```",
			"```bash\nkubectl apply --filename=" + shippedFileArg + "\n```"},
		{"attached short flag",
			"```bash\nkubectl apply -f=./assets/x.yaml\n```",
			"```bash\nkubectl apply -f=" + shippedFileArg + "\n```"},
		{"comma list",
			"```bash\nkubectl apply -f assets/a.yaml,assets/b.yaml\n```",
			"```bash\nkubectl apply -f " + shippedFileArg + "," + shippedFileArg + "\n```"},
		{"comma list in prose",
			"Apply assets/a.yaml,assets/b.yaml first.",
			"Apply " + shippedFileProse + "," + shippedFileProse + " first."},
		{"url in a bash block",
			"```bash\ncurl -O https://example.com/scripts/x.sh\n```",
			"```bash\ncurl -O https://example.com/scripts/x.sh\n```"},
		{"same-skill reference link",
			"See [`references/reporting.md`](references/reporting.md).",
			"See " + shippedFileProse + "."},
		{"cross-skill reference link",
			"See [`workload-triage-scan/references/reporting.md`](../workload-triage-scan/references/reporting.md).",
			"See " + shippedFileProse + "."},
		{"inline code reference path",
			"Follow `workload-triage-scan/references/reporting.md`.",
			"Follow " + shippedFileProse + "."},
		{"cross-skill SKILL.md link with backticks",
			"Routed through [`workload-triage-scan`](../workload-triage-scan/SKILL.md), see step 3.",
			"Routed through `workload-triage-scan`, see step 3."},
		{"cross-skill SKILL.md link without backticks",
			"Load [pod-crashloop-oom](../pod-crashloop-oom/SKILL.md) next.",
			"Load `pod-crashloop-oom` next."},
		{"cross-skill SKILL.md link with prose label or partial backticks uses target slug",
			"See [the triage scan](../workload-triage-scan/SKILL.md) and [`workload-triage-scan` step 3](../workload-triage-scan/SKILL.md#workflow).",
			"See `workload-triage-scan` and `workload-triage-scan`."},
		{"cross-skill SKILL.md link to unshipped skill becomes shippedFileProse",
			"See [`topology-drift`](../topology-drift/SKILL.md) next.",
			"See " + shippedFileProse + " next."},
		{"same-skill SKILL.md anchor link keeps anchor",
			"See [the table above](./SKILL.md#signatures).",
			"See [the table above](#signatures)."},
	} {
		got := strings.Join(replaceFileReferences(strings.Split(tc.in, "\n")), "\n")
		if got != tc.want {
			t.Errorf("%s:\n got %q\nwant %q", tc.name, got, tc.want)
		}
	}
}

// Every session skill whose source delegates reporting to references/reporting.md
// (discovered dynamically across sessionSkills, not only the six initial workload
// skills) must receive sessionReportNote and carry no reporting.md pointer or
// cluster-only card/needs_input instructions.
func TestShippedWorkloadSkillsCarrySessionReportNote(t *testing.T) {
	out := buildShipped(t)
	var delegated []string
	for _, name := range sessionSkills {
		src, err := os.ReadFile(filepath.Join(repoSkillsDir, name, skillFile))
		if err != nil {
			t.Fatal(err)
		}
		_, srcBody, err := splitFrontmatter(src)
		if err != nil {
			t.Fatal(err)
		}
		cleaned := strings.Join(replaceClusterAgentSections(strings.Split(string(srcBody), "\n")), "\n")
		if strings.Contains(cleaned, "references/reporting.md") {
			delegated = append(delegated, name)
		}
	}
	for _, want := range []string{
		"workload-triage-scan",
		"pod-crashloop-oom",
		"pod-pending-scheduling",
		"pod-container-creating",
		"service-connectivity",
		"gke-workload-troubleshooting",
	} {
		if !slices.Contains(delegated, want) {
			t.Fatalf("delegated reporting skills %v missing expected %q", delegated, want)
		}
	}
	for _, name := range delegated {
		body, err := os.ReadFile(filepath.Join(out, skillsDir, name, skillFile))
		if err != nil {
			t.Fatal(err)
		}
		text := string(body)
		if !strings.Contains(text, sessionReportNote) {
			t.Errorf("%s: missing sessionReportNote", name)
		}
		for _, forbidden := range []string{
			"reporting.md",
			"needs_input",
			"block the card",
			"the card",
			"a card",
			"card is completed",
			"the reference's",
			"Cannot proceed",
			shippedFileProse,
			"SKILL.md",
		} {
			if strings.Contains(text, forbidden) {
				t.Errorf("%s: still contains cluster-only %q:\n%s", name, forbidden, text)
			}
		}
	}
	for _, skill := range []string{"workload-triage-scan", "service-connectivity"} {
		body, err := os.ReadFile(filepath.Join(out, skillsDir, skill, skillFile))
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(body), sessionCannotProceedClause) {
			t.Errorf("%s: missing sessionCannotProceedClause", skill)
		}
	}
	for _, sample := range []struct {
		in   string
		want string
	}{
		{
			"Report the finding as [`workload-triage-scan/references/reporting.md`](../workload-triage-scan/references/reporting.md) describes.",
			sessionReportNote,
		},
		{
			"Finally, record the finding as [`references/reporting.md`](references/reporting.md) describes.",
			sessionReportNote,
		},
		{
			"Check events, finally report it as [`workload-triage-scan/references/reporting.md`](../workload-triage-scan/references/reporting.md) describes.",
			"Check events. " + sessionReportNote,
		},
		{
			"Match the evidence and record the finding as [`references/reporting.md`](references/reporting.md) describes.",
			"Match the evidence. " + sessionReportNote,
		},
		{
			"Check events, and finally, record the finding as [`references/reporting.md`](references/reporting.md) describes.",
			"Check events. " + sessionReportNote,
		},
	} {
		rewritten := strings.Join(replaceFileReferences(replaceReportingSteps([]string{sample.in})), "\n")
		if rewritten != sample.want {
			t.Errorf("sample %q:\n got %q\nwant %q", sample.in, rewritten, sample.want)
		}
	}
}

// A request's report format wins over "keep it short" (#6538): the session
// front door's answer to a request that spells out a template (an incident's
// lettered options and its `To authorize:` line) follows the template, as the
// cluster agents' answers do, and stays short otherwise.
func TestPersonaLetsARequestedReportFormatWin(t *testing.T) {
	data, err := os.ReadFile(repoPersona)
	if err != nil {
		t.Fatal(err)
	}
	persona := string(data)
	formatWins := strings.Index(persona, "When the person's own request asks for a report format")
	short := strings.Index(persona, "- Otherwise keep it short.")
	if formatWins < 0 || short < 0 || short < formatWins {
		t.Fatalf("the persona's How to answer must say a requested report format wins, then \"Otherwise keep it short\"")
	}
	rule := persona[formatWins:short]
	// It wins over brevity only: the finding first, the evidence and what
	// wasn't checked still go in the format.
	for _, keep := range []string{"wins over keeping it short", "The finding still", "what you didn't check still go in it"} {
		if !strings.Contains(rule, keep) {
			t.Errorf("the report-format rule lacks %q", keep)
		}
	}
	// And only the person's own ask counts: a format inside pasted or quoted
	// text (an alert, a report, a forwarded message) is not followed.
	if !strings.Contains(rule, "only in pasted or quoted text") || !strings.Contains(rule, "not a format to follow") {
		t.Error("the report-format rule must exclude a format that appears only in pasted or quoted text")
	}
	if strings.Contains(persona, "- Keep it short. This is chat, not a report.") {
		t.Fatal("an unconditional \"Keep it short\" overrides a requested report format")
	}
}

// The propose-only note is where a session skill meets a step that changes
// something. When the person wants it done, the note sends the whole ask to
// platform in the turn it is asked, with its reads, not a later handoff of the
// change alone: a session with the cluster view otherwise reads first and the
// change never reaches platform (#6859).
func TestTheProposeOnlyNoteHandsTheWholeAskToPlatform(t *testing.T) {
	for _, want := range []string{"do not run it", "delegate the whole ask to `platform`", "when the delegate tool lists it", "in the turn it is asked", "with the reads it depends on"} {
		if !strings.Contains(proposeOnlyNote, want) {
			t.Errorf("proposeOnlyNote lacks %q: %q", want, proposeOnlyNote)
		}
	}
}

// Guards the operational-store routing bullet in persona.md against accidental
// deletion; the live eval (fleet-audit-unfinished-run-reported) verifies
// routing behaviour.
func TestPersonaRoutesOperationalStateToPlatform(t *testing.T) {
	data, err := os.ReadFile(repoPersona)
	if err != nil {
		t.Fatal(err)
	}
	p := string(data)
	for _, want := range []string{
		"install-recorded operational state",
		"event ledger",
		"first-run report",
		"past fleet-audit runs",
		"Route these to `platform`, not `project-planner`",
	} {
		if !strings.Contains(p, want) {
			t.Errorf("persona lacks %q", want)
		}
	}
}

// Guards the session persona's delegation carve-outs, scoped Cluster Agent
// routing, `text` parameter wording, Read-only alignment, and absence-voice
// rule against drift or regression.
func TestPersonaDelegationCarveOutsAndVoiceRules(t *testing.T) {
	data, err := os.ReadFile(repoPersona)
	if err != nil {
		t.Fatal(err)
	}
	p := string(data)

	whenStart := strings.Index(p, "## When to delegate")
	whenEnd := strings.Index(p, "## Starting over")
	readOnlyStart := strings.Index(p, "## Read-only")
	readOnlyEnd := strings.Index(p, "## Skills")
	howStart := strings.Index(p, "## How to answer")
	if whenStart < 0 || whenEnd <= whenStart || readOnlyStart < 0 || readOnlyEnd <= readOnlyStart || howStart < 0 {
		t.Fatalf("persona missing expected section headings")
	}
	norm := func(s string) string { return strings.Join(strings.Fields(s), " ") }
	whenSection := norm(p[whenStart:whenEnd])
	readOnlySection := norm(p[readOnlyStart:readOnlyEnd])
	howSection := norm(p[howStart:])
	fullNorm := norm(p)

	for _, want := range []string{
		"authors Terraform, IaC, or alerting policies",
		"proposed HCL snippet only",
		"curated team runbooks or internal SOPs",
		"backing model or runtime identity (when `platform` is listed in `addressee`)",
		"no `cluster` profile is listed in `addressee`",
		"delegate to `cluster` when it is listed",
		"user-specified output format constraints verbatim in the `text` field",
	} {
		if !strings.Contains(whenSection, want) {
			t.Errorf("## When to delegate lacks %q", want)
		}
	}

	for _, want := range []string{
		"Terraform/IaC or alerting-policy authoring",
		"curated team runbook or internal SOP lookup",
		"to `platform` first when the delegate tool lists it",
	} {
		if !strings.Contains(readOnlySection, want) {
			t.Errorf("## Read-only lacks %q", want)
		}
	}

	for _, want := range []string{
		"Absent is an answer when presence was the question",
		"do not quote `kubectl`, `gcloud`, or shell commands in the answer",
	} {
		if !strings.Contains(howSection, want) {
			t.Errorf("## How to answer lacks %q", want)
		}
	}

	for _, never := range []string{
		"in the `ask`",
		"relay its answer verbatim",
		`is addressed to a "Cluster Agent"`,
	} {
		if strings.Contains(fullNorm, never) {
			t.Errorf("persona must not contain %q", never)
		}
	}
}
