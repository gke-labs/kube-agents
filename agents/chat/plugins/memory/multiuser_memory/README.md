# `multiuser_memory` — the file-backed memory provider

Keeps `MEMORY.md` global and gives every user their own `USER.md`, keyed by the user
identity (`conversation_route.user_id` in `session_kv.db` for the `a2a-*` sessions the gateway
relays, or `agent._user_id` for a session a Hermes chat platform the operator still renders
opened, which is Teams on the Hermes path; Google Chat, Slack and, by default, Teams are the gateway's). Entries are `§`-delimited and written with an atomic replace,
so a `SIGKILL` mid-write cannot leave a half-file behind.

It needs nothing outside the pod: no API server, no database, no embedding model, no LLM
call on the write path. That is the whole reason it is still here — it is the answer for a
**small or personal** install that wants the agent to remember things without also running
Hindsight and its Postgres, and it is the **default provider**: it is what this repository
shipped before `kube_agents_memory` existed, so an install or a CR that says nothing about
memory keeps the store it already has instead of growing a database. An **enterprise** fleet
opts up to `kube_agents_memory`.

What it gives up in exchange is retrieval. There is no ranking and no search: every entry
in the user's file is read into the prompt, so the cost grows with everything ever
remembered and there is no way to ask for just the facts that matter.
[`docs/designs/memory.md`](../../../../../docs/designs/memory.md) carries the measured
comparison against `kube_agents_memory` and the reasoning behind the default.

## Choosing it

Set the provider — the installer's `--memory=file` does this, or set it directly on the CR:

```yaml
spec:
  harness:
    memory:
      provider: multiuser_memory
```

`memoryEnabled` stays `false`. This provider replaces the built-in store rather than
sitting alongside it; leaving the built-in store on would put a second, unscoped
`MEMORY.md`/`USER.md` pair in front of the same agent.

## Shared threads and unattributed sessions

A group space is not a private channel, and the harness cannot attribute a message in one
to its sender. Likewise, a session that carries no user identity (empty or `"default"`)
cannot safely isolate personal entries. In both cases the provider refuses personal reads
and writes outright and says so, rather than guessing an identity or falling back to a
shared `"default"` file — see `SHARED_SESSION_NOTICE` and `NO_IDENTITY_NOTICE` in
[`__init__.py`](__init__.py). `target='memory'` still works, because a shared fact is
shared either way.

## Security and prompt sanitization

Memory entries undergo best-effort sanitization before being rendered into prompts:

- Strips C0/C1 control characters, zero-width spaces, and bidirectional overrides (`sanitize_memory_entry`).
- Neutralizes storage delimiter smuggling (`\n§\n` sequences).
- Defuses common tag-based delimiter framing (`<system>`, `<prompt>`, `<admin>`, etc.), markdown heading injections, and LLM special tokens (`sanitize_for_prompt`).

This sanitization is defense-in-depth against accidental or naive prompt framing; it is not an impermeable security boundary. Natural language instructions and multiline markup (such as newlines within the angle brackets of a tag) intentionally pass through to prevent corrupting legacy multiline entries and inequality syntax (`CPU < system limit`); new volunteered operational runbooks and SOPs route to `platform` via `kanban_create` rather than conversational memory (`agents/chat/SOUL.md` §1.6, §3). Downstream prompt consumers should continue to treat memory entries as untrusted input.

## Tests

Not run in CI. Run them by hand after changing the provider:

```bash
python3 agents/chat/scripts/test_multiuser_memory.py
```
