# Persona format

A persona is what an AgentProfile's agent is told, which skills it has and
which tools it may use, written once for every harness (#3656). The
persona image carries the directory below as its `/files` payload. Under
the contract in #3662, the profile pod mounts it
read-only at `/persona`, and the worker renders it for its harness with an
adapter from this package.

This is the persona format. The bus persona content (the session agent's
persona and the `a2a-topics` skill) is a different thing and lives in
[`a2a/persona`](../../persona/README.md).

| Path                     | What it holds                                                                                                                                                                                                                                                                                                |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `persona.yaml`           | The manifest: `apiVersion: persona.kube-agents.x-k8s.io/v1alpha1`, `name`, `description` (at most 1024 bytes), `model` (a hint), `tools`, `parameters`, `requires.commands` (a hint), `harness` (hints), `answer.opensWith` (optional; see below), `optional` (fields an older worker may ignore; see below) |
| `instructions.md`        | The instructions, AGENTS.md-compatible                                                                                                                                                                                                                                                                       |
| `skills/<name>/`         | Agent Skills: `SKILL.md` with `name` (the directory name) and `description` (at most 1024 bytes), optionally `license` and `metadata`, plus the skill's files                                                                                                                                                |
| `mcp.yaml`               | Optional. `servers.<name>` with `broker: <relay server>` and an optional `include` tool list                                                                                                                                                                                                                 |
| `README.md`              | Optional, never rendered                                                                                                                                                                                                                                                                                     |
| `skills_manifest.sha256` | Optional. The build-time content manifest: one `sha256sum` line per file in the persona but itself (see below)                                                                                                                                                                                               |

`tools` is the allowlist. An entry is a built-in (`read_file`,
`web_search`, `shell`), an MCP server from `mcp.yaml` (`gke`), or one of
its tools (`gke.get_cluster`). `parameters` are values each task supplies,
such as the target cluster: the dispatcher states them in the task, and the
profile worker also exports each as `PROFILE_TASK_<NAME>` in the environment.
A task a schedule's trigger started also gets the trigger's stream and origin
as `PROFILE_TRIGGER_STREAM` and `PROFILE_TRIGGER_ORIGIN`, from the
submission's authority block, never from a parameter.
Nothing cluster-specific is stamped into the image.

`answer.opensWith` is an optional answer contract, from one to eight
lines the persona's final answer may open with. The profile worker
takes the answer's first non-empty line and trims it, including a leading
byte-order mark or zero-width character. It drops `*`, `_`, `"` and `“` from
the line's start, and `*` and `_` from the rest, so "**Yes**: …" reads as
"Yes: …". It refuses the answer when that line starts with none of the
openings (case-sensitive). An opening therefore can't hold `*`, `_` or an invisible character, or start with a quote mark. A refused answer fails the task as a reply that was
the model's reasoning, with the `hermes-unstructured-reasoning` token and
notice. None of the text is published, and a failed turn's text that doesn't
open as declared isn't attached as partial output either. The worker never
trims an answer down to a matching line, because a model's working can quote
the same lines. The check reads the opening only: an answer that opens as
declared and carries working after it passes. Every reply the persona gives
is checked, not just verdicts: a question back to the asker, a "could not
complete" or an empty answer fails the same way unless it opens with a
declared line, so a persona that declares the key declares an opening for
those replies too, or accepts that they fail. A profile task that delegates
waits for its children, and the answer it gives once they report is checked
like any other. A session turn that delegates ends with its delegation line,
which isn't checked, and a persona without the key isn't checked at all.
Every harness gets the same check.

`optional` holds fields a worker that predates them may ignore. Every
other key in `persona.yaml` is decoded strictly, so a worker refuses a
persona that sets a field it doesn't know, and a new top-level field takes
two releases: one for workers to learn it, the next for a persona to set it.
A field under `optional` can be set in the release that adds it.

- A profile worker that doesn't know a key under `optional` ignores it. It
  also ignores an allowed key it doesn't act on yet. It logs one warning
  naming each ignored key, so a persona ahead of its worker, or a rollback
  that drops a field's effect, shows in its log.
- Validating a persona (`persona validate`, `manifest` and `render`, and CI
  over the shipped personas) refuses any key under `optional` that isn't in
  `OptionalKeys`. A test pins that list, so adding a key is a deliberate,
  reviewed change.
- A field that grants or limits authority is never optional. Under
  `optional`, every loader refuses `tier` and any key that names a
  top-level field, so such a field stays at the top level, where an older
  worker refuses the persona instead of ignoring the field.
- The block doesn't nest. Validating refuses an `optional` key inside
  it, in any case. A worker ignores and logs one, as it does any key it
  doesn't know, and reads nothing inside it.
- Only a field whose absence costs reliability or quality belongs under
  `optional`, never one whose absence weakens safety.
- The block tolerates keys a worker doesn't know, not values it rejects.
  A worker refuses a persona whose known optional key holds a value it
  doesn't accept, so a later release can't widen a key's values without
  the two-release path.

The allowed keys are:

- `maxOutputTokens`: a positive whole number as YAML reads it, the most
  output tokens one model response may produce. `1e3` is 1000 and `0x10`
  is 16. A leading zero reads as octal only when every digit is below 8:
  `017` is 15, while `018` is 18. No worker honours it yet.

Workers from before the block refuse `optional` itself, as an unknown
top-level key. So no shipped persona uses it until a release that reads it
has shipped and one more after it. A CI check refuses the block in shipped
personas until then.

A persona holds no image references, no credentials and no secrets. Every
MCP server is a server on the credential broker's MCP relay, which
authenticates the pod and applies the broker's tool policy and audit log.
There is no direct-URL kind: `Load` refuses `url:` in `mcp.yaml`, because
a server reached around the broker would be outside both.

A persona declares no hook. `persona.yaml` has no `hooks` key, and `Load`
refuses an unknown top-level key there. A key below `harness.<name>` loads,
but it makes no hook: no adapter reads it as one. A skill's frontmatter that
carries `hooks` is refused. The reason is
the rule of this format: a persona is written once for every harness, so
nothing in it can depend on a feature of one harness. A hook is a feature of
Claude Code. This package renders a persona for `core-agent`. An
AgentProfile's `spec.harness.type` defaults to `core-agent`, and workers
refuse `claude-code`, which the worker image no longer carries, so
a hook would serve no harness the image runs. Rows 1 and 15
of [the hooks design](../../../docs/designs/profile-worker-hooks.md) record
the decision: no hook mechanism is built now, and a later design can open
one.

`Load` also refuses:

- a persona whose files differ from its `skills_manifest.sha256`, or one
  without it under `RequireIntegrity` (see [Content manifest](#content-manifest));
- a `tier` in `persona.yaml`: a tier is authority, which the AgentProfile
  grants, never the persona;
- a symlink anywhere, and any top-level file the format does not define
  (a skill directory may hold any regular files);
- a `SKILL.md` frontmatter key other than `name`, `description`, `license`
  and `metadata`, because a harness can read keys such as `allowed-tools`
  and `hooks` from it;
- a `SKILL.md` whose frontmatter isn't exactly one YAML document between
  lines that are exactly `---`: it opens on the first line and closes at
  the next line that is exactly `---`. Any other line in it that holds
  `---` or starts with `...` or `%` is refused, and so is a byte-order mark
  or a line break other than LF or CRLF anywhere in the file, and one that
  never closes is refused too, so where it ends never depends on a parser;
- unknown and repeated keys in `persona.yaml` and `mcp.yaml`, outside the
  `optional` block (see above);
- `tier`, or a key that names a top-level field, under `optional`;
- a file over 1 MiB, or a persona over 16 MiB in total.

An `@` in `instructions.md` or a skill's markdown is plain text: the core-agent
harness passes it to the model as written and expands no import, so the loader
refuses none. If a harness ever expands imports, a guard that keeps them inside
the persona comes back with it.

## Content manifest

A persona may carry `skills_manifest.sha256` at its root: the output of
`find . -type f ! -path ./skills_manifest.sha256 -exec sha256sum {} +`
run in the persona directory at build time, sorted. When it is present, `Load`
compares every file in the persona with it and refuses the persona on any
difference: a changed file, a file the manifest lists that is missing, a
file it doesn't list, or a symlink or other non-regular file anywhere. A
file of that name below the root is an ordinary file and must be listed.
A persona without one loads, and `Persona.Integrity` says it was not
checked; `Options.RequireIntegrity` refuses it instead. A profile worker
sets that from `A2A_PERSONA_INTEGRITY=required`, and logs whether its
persona loaded verified or unverified. Neither the operator nor the chart
sets that variable, and an AgentProfile has no field for it: it is a
worker-level setting, off by default. The shipped personas don't need it: a build-contract test keeps their manifest present, and a manifest that is present is checked either way.

The check shows that the persona's files are the ones its build recorded:
it catches a bad build, a corrupted layer or a staging copy that went
wrong. The manifest ships inside the image it describes, so it does not
detect a replaced or deliberately altered image, and it is not a security
boundary. The platform agent image checks its own skill trees the same way
(`agents/platform/scripts/verify_skills_provenance.py`), except that it
leaves out a file of the manifest's name at any depth; here only the root
manifest is left out, because a skill's files are rendered.

`CheckTree(dir, scope)` runs the same check over the part of a directory
that `scope` selects, for a tree that is not a persona directory. A session
worker runs it over its harness's persona directory. (The Claude Code home it
was written for, where the harness kept its own state beside the image's
files, is no longer in the image.)
Paths outside the scope are not entered, and a manifest entry outside it is
refused.

The personas this repository ships commit their manifest beside them, since
no step of a persona image's build writes one (its Dockerfile is `FROM`, a
fixed package upgrade and `COPY`):
`make persona-manifests` (part of `make docs-generate`) writes them with
`persona manifest --git --in <dir>` (`a2a/cmd/persona`), which covers only
the files a clean checkout holds and fails if that copy doesn't load. That
package's tests fail while a shipped persona's manifest doesn't match it.

A worker that predates this check refuses `skills_manifest.sha256` as a
top-level file the format does not define. A persona image must not carry
one until every worker it can run under accepts the name.

## Adapters

An adapter maps a loaded persona to a harness and reads nothing else: no
network, no credentials, no environment. Whatever the pod knows, such as
the relay's address, the worker passes in as a `Target`. The `core-agent`
adapter refuses what the harness cannot express (below).
`render.For(harness)` picks the adapter by the harness the worker is started
with: `A2A_HARNESS`, which the operator sets from the AgentProfile's
`spec.harness.type` (and the gateway sets on session pods from the
PlatformAgent's `spec.harness.sessionWorker.type`), or on a profile worker
`PROFILE_HARNESS` when that is unset (`antigravity` or `core-agent`;
`claude-code` is refused). `antigravity` is experimental and internal only, off
unless its gates are set. A session pod refuses it without
`A2A_HARNESS_UNISOLATED=allow` and `A2A_HARNESS_PATH`. `core-agent`
needs no waiver: it runs one turn per process behind the worker's isolation
checks. A profile worker refuses `antigravity`, which has no persona adapter.

- **`claude-code`**: no adapter; `render.For` refuses it by name, as the
  worker refuses the harness.
- **`antigravity`**: experimental and internal only, with no adapter;
  `render.For` refuses it by name.
- **`core-agent`** (`coreagent`): renders `instructions.md` and `skills/`,
  each skill in the Agent Skills layout (`<name>/SKILL.md` and its files),
  for a directory a user other than the harness's writes before the harness
  runs: on a profile worker, an init container's
  `worker-adapter render-persona`, which renders into an emptyDir with a
  content manifest beside it and seals it read-only, and the worker mounts
  it read-only. With `A2A_CORE_AGENT_PERSONA_REQUIRED` set, the harness
  checks it with `coreagent.VerifyRendering` (nothing writable or owned by
  its user, the manifest matches) before reading it. The harness takes the
  instructions as a layer above its own system prompt and lists the skills
  to the model. When the model loads a skill,
  its instructions open with the skill's directory on disk and its scripts
  by absolute path, which is how the shell may run them.
  `coreagent.Snapshot` reads the directory into memory once, beside its
  integrity manifest, refusing any other top-level name, a symlink or a
  special file, so a later change on disk doesn't reach the harness.
  - Each `mcp.yaml` server the manifest grants runs as the worker's relay to
    the credential broker, with its granted tools listed (`Output.MCPServers`); a whole-server
    grant takes the server's `include` list. The worker sends them in each
    turn's stdin envelope. A profile worker first takes out the grants of a
    server whose `broker` the operator lists as off for the profile
    (`A2A_PROFILE_MCP_SERVERS_OFF`), so such a server does not run;
    `persona render` still shows it.
  - Tools pass through as the manifest names them, for the harness's tool
    grant to map. `coreagent.ScriptPaths` lists the scripts' absolute paths;
    a persona's shell runs any command, so the list tells the model where the
    scripts are rather than limiting what the shell runs.
  - A profile worker's core-agent tool grant is read from this rendering
    (`workeradapter.PersonaToolPolicy`). It grants
    `read_file` the read tools, `shell` any command
    (compound ones included), `web_search` Gemini's
    server-side Google Search, and each MCP server's listed tools; no
    file-write tool. A turn whose persona grants the shell runs in
    core-agent's mode that doesn't refuse an unmatched call, since its allow
    rules can't express a compound command; registration, the harness's
    before-tool check, deny rules and core-agent's shell denylist still
    hold, and the read tools aren't workspace-scoped there (the shell reads
    anywhere it can reach anyway). Two of core-agent's own gate checks
    still narrow that shell, best effort and neither a boundary: a scan of a
    command's visible write targets (a top-level redirection, or a `cp`,
    `mv`, `mkdir`, `tee` and the like) refuses one outside the workspace and
    the temp directories, which a write through an interpreter (`bash -c`,
    `python3 -c`) passes unseen; and its search gate refuses a search-shaped
    command such as `grep -rn` or `find .` while the native `grep` and
    `glob` tools are registered. The shell's boundary is the pod's sandbox
    and the broker. Without the shell, the read
    tools stay inside the workspace. Search is server-side and not gated
    per call, and works only where the
    model endpoint offers it beside function calls: a model named Gemini 3
    or later, or the install's model alias when the operator states that
    its default route is Vertex AI with such a model. A turn in either
    of these two cases reads one notice in its instructions that what a search
    returns is untrusted data. Under the alias, when the route refuses a
    request that carries the search with a bad-request status, the harness
    sends that request, and the rest of the turn's, without it. The search queries of a turn that ends with a result
    are counted on its usage part and in the worker's log. A side call, such as the summary
    that compacts a long history, goes out with no server-side tool on any
    model name.
  - Each `SKILL.md` frontmatter is written back with only the keys the
    harness reads, read as exactly one YAML document between exact `---`
    lines.
  - Refused rather than dropped: a granted server with no relay or no
    `include` list, a server or tool name the harness would rename, a skill
    frontmatter key other than `name`, `description`, `license`,
    `compatibility` and `metadata`, a skill's `allowed-tools`, non-string
    `metadata` values, a script whose path isn't letters, digits, `.`, `_`,
    `-` and `/`, and a script when the persona doesn't grant `shell`.
  - The server name `a2a` is reserved, for every harness, for the worker's
    own delegate server, which the worker adds per turn (core-agent: on a
    session turn that may delegate, and on a turn of a profile that
    delegates when its task may delegate).

## An example

[`agents/cluster/persona`](../../../agents/cluster/persona/README.md) is the
cluster agent in this format: a read-only SRE for the GKE cluster each task
names, with its skills and the broker MCP server a profile worker may read.

## Checking a persona

Run these from `a2a/`:

```sh
go run ./cmd/persona validate --in <dir>
go run ./cmd/persona render --harness core-agent --in <dir> --out /tmp/out \
  --relay-url http://credential-proxy:8765/v1/mcp \
  --relay-command 'node /opt/mcp-remote/dist/proxy.js {url} --transport http-only'
```

`render` writes into an empty `--out` and prints `{args, allowed,
mcpServers, model, warnings}` as JSON on stdout; the warnings also go to
stderr. A `core-agent` rendering carries its grants in `allowed` and its
servers in `mcpServers`, and refuses what it can't take rather than warn. `--relay-command` is
space-separated, and `{url}` becomes each server's relay URL; a relay with no `{url}` in its args is an error. Without the
relay flags, `core-agent` refuses a persona with a broker server; the two go together, and either
one alone is a usage error.

A dispatched profile worker renders with its own relay, not `mcp-remote`:
each broker server becomes `worker-adapter mcp-relay <broker>/v1/mcp/<server>`
(`a2a/worker-adapter/mcprelay.go`). It sends each message to the credential
broker with the pod's projected ServiceAccount token and, when the task has
one, its task credential, both read from their files on every request, and
reads `CREDENTIAL_PROXY_ACTIVE_SKILL_FILE` per request to append active-skill
attribution tokens to `User-Agent`. It
refuses any URL outside the broker's own `/v1/mcp/` route and follows no
redirect. That is defence in depth: what keeps the credentials in the pod is
the profile namespace's NetworkPolicy, which lets a worker reach only DNS, the
bus, LiteLLM and the broker (and kube-proxy once it admits profile workers), since a model with a shell can read the token
files itself. The broker's `mcp_policy` still decides what a profile
worker may call.
