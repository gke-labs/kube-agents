# a2a/web - the console

A status dashboard and a chat pane over the a2a bus. The top strip and the dashboard panels show what the bus knows: sessions and their liveness, recent tasks and why they failed, conversations by backend, blackboard topics, stream capacity and protocol anomalies. The chat pane at the bottom talks to the chatops gateway through its console door, the same way a Discord or Google Chat user would, `/session` included. Only the page's own commands stay local.

The page connects to the bus's websocket listener as the `console` NATS user. That user has the read grants the old `web` view had, plus two publishes (`chat.console.*.in` for a typed message, `chat.console.*.confirm` for a confirm, which only this user holds) and one subscribe (`chat.console.*.out`). It can't write anywhere on `a2a.>`, and the verify button in the footer shows the server refusing it. The page reads answers from the TASKS stream like every other backend's. The gateway also puts each task's end on `chat.console.<token>.out` as a frame with `"kind": "result"`, for a console client that would rather not read TASKS, and the page skips those frames. A kanban card's posts arrive on the same subject as `notify` frames, each naming the turn that filed the card (`replyTo`); the card's report alone also carries the report mark (`report: true`). The page keeps the id on the entry and, in a pane that can send, shows a `reply` button under the text only when the frame carries both, so a progress note or plan line gets none. Against a gateway older than the mark, no frame carries it and the page offers no `reply` button. A `result` frame a client missed while not subscribed is recovered from TASKS; a missed `notify` frame is lost, since core NATS keeps nothing.

## Posture

The operator runs a small console server beside the bus (`<agent>-a2a-console`). It serves this page, hands it the `console` password from the creds Secret when the page loads, and proxies the page's websocket to the bus. There's no password to paste and one port-forward reaches everything.

Port-forward only. The console server's Service is ClusterIP and its pod refuses all in-cluster traffic. The bus's websocket port admits the console server and nothing else in the pod network. Port-forwards work because they enter from the node, which NetworkPolicy doesn't govern. There's one shared `console` principal, no TLS, no ingress and no per-user identity. kubectl RBAC on the namespace is the authentication, and in practice that gate is `pods/portforward` on the console pod: whoever holds that verb gets the console password from `/config.json` too, the same as anyone else running a process on the workstation while the forward is open.

We expect this to grow into in-cluster ingress with per-user identity, which needs the NATS account split. The frame format, the reducer and the page shouldn't change when it does.

## Against the install

```sh
kubectl -n kubeagents-system port-forward svc/platform-agent-a2a-console 8080:8080
# open http://localhost:8080
```

Use local port 8080. The bus only accepts the page from `http://localhost:8080` and `http://127.0.0.1:8080`, so the console server refuses any other port up front with a 421 that says so.

Type into the chat pane. A turn shows as pending and attaches in place once its submission shows up on TASKS; a `delegate` turn attaches to the stripped task the gateway submits. A stop word, a bare `/session`, `/session off`, `/session stop` and a bare `/feedback` or `/feedback summary` never become a task, so they show as sent at once and the gateway answers with a notice. The footer's `usage summary` button sends `/feedback summary` as if typed; the gateway's answer is a notice holding a fenced block, and any notice with a fenced block carries a `copy` button that puts the block, fences stripped, on the clipboard. A card's report whose frame carries the report mark and names its turn has a `reply` button: a click puts a chip over the box saying the reply goes under that report, the next accepted typed turn is sent with the report's `replyTo`, so the agent's follow-up opens with the report, and the chip clears on that send, from its ×, on `/clear`, or on `/new`. The footer's button neither carries the reply nor consumes it. A turn with no task after 30s gets a note saying so: status questions and refused turns get a gateway notice instead of a task, and if no notice came, the gateway may be slow or may have dropped it. After 10 minutes a pending turn stops waiting. `/help` lists the local commands, which are never published; any other slash line is sent.

The read-only view still works, through the same port-forward: open `http://localhost:8080/?ws=ws://localhost:8080/bus&user=web&pass=<web-password>`. It has no input box. The console server's `/bus` passes the page's own credential through, so the bus sees `web`. A port-forward straight to the bus (`svc/platform-agent-a2a-nats 9222`) no longer serves a browser: the install's websocket listener serves TLS under the bus's own CA, which no browser trusts, and its certificate names the Service, not `localhost`.

Origin is browser-asserted and non-browser clients omit it, so the allow-list is a second fence. The boundary is the grant list.

## Local dev (no cluster)

Node 22+ (`nats.ws` uses the global `WebSocket`). Install with `--legacy-peer-deps` until `@vitejs/plugin-react`'s peer range covers vite 8.

`dev/nats.conf` mirrors the operator's rendered config on the points that matter: the ws listener and the exact grant lists for `web` and `console` (from `webIdentity()` and `consoleIdentity()` in `k8s-operator/internal/controller/platformagent_a2a_identities.go`). Re-mirror if those lists move, and re-run the live suite against it. It also carries a dev `gateway` user, so a local gateway binary or the live suite's fake gateway can answer console turns.

```sh
nats-server -c dev/nats.conf     # terminal 1
node dev/seed.mjs --live         # terminal 2: history + a task every ~20s
npm run dev                      # terminal 3
# open http://localhost:5173/?ws=ws://localhost:9222&user=console&pass=dev-console
```

To run the console server itself against this file, build the page (`npm run build`) and start `go run ./cmd/console` from `a2a/` with `CONSOLE_STATIC_DIR=web/dist`, `CONSOLE_BUS_URL=http://localhost:9222` and `CONSOLE_PASSWORD_FILE` pointing at a file containing `dev-console`. Then open `http://localhost:8080`. `dev/nats.conf` allows that origin too.

With no gateway running, a sent turn stays pending and gets the 30s note.

## Tests

```sh
npm test          # unit: protocol, reducer, derived views, commands, components
npx tsc --noEmit  # strict, browser-shaped
# live, against the local dev server over real ws:
A2A_WS_URL=ws://localhost:9222 npm test -- livebus
# live, against the install, through the console server's port-forward:
A2A_WS_URL=ws://localhost:8080/bus npm test -- livebus
```

The live suite has two cases. The read-only one: all four taps attach, seeded history replays as non-live, a fresh publish arrives exactly once, and the `web` probe is refused. The console one: a sent turn gets a notice and a submission, the pending line attaches, a durable that doesn't exist reads as not-found, TASKS stream info comes back, and the `console` probe is refused. Locally a fake gateway answers the turn.

Against the install, port-forward the console server (`svc/platform-agent-a2a-console 8080:8080`) and use its `/bus` as above, set `A2A_SKIP_SEED=1` (no seed user in hand), `A2A_WEB_PASS` and `A2A_CONSOLE_PASS` from the creds Secret, and `A2A_FAKE_GATEWAY=0` so the real gateway answers. That sends one real turn to the agent.

`livesequence` watches a new task run somewhere on the install and asserts the event sequence the page renders: submission first, `working` before terminal, exactly one `final` with nothing after it, a non-empty `result`. Drive the task from chat while it waits.

```sh
A2A_WS_URL=ws://localhost:8080/bus A2A_WEB_PASS=... npm test -- livesequence
```

## Shape notes, for whoever touches this next

- **The grants dictate the client.** `_INBOX.<user>` must be the inbox prefix or every JS API reply is unsubscribable. Consumers are ephemeral ordered pull consumers because the grant enumerates `$JS.API.CONSUMER.CREATE.<stream>.>` and `MSG.NEXT.<stream>.*` per stream and nothing wider. Four attach loops, one per stream, each retrying on its own so a fresh install lights up as provisioning runs. A stream that won't attach says which one and the last error.
- **Liveness is CONSUMER.INFO.** Nothing publishes heartbeats. The page polls the durables it can name (`gateway-relay`, `bridge-<profile>`, `<session>-in`) every 5s. A pull outstanding or a recent delivery means a live process. A worker's `-in` consumer only exists while it runs a task, so a missing one with nothing in flight reads as idle, not gone.
- **Capacity is STREAM.INFO.** Bytes against `max_bytes` and consumers against `max_consumers`, whichever is fuller. KV sizes aren't shown: the only read that returns them also lists every key.
- **Spend is the `usage` artifact.** Each executor publishes one data part per finished turn (`model`, `inputTokens`, `outputTokens`, `costUsd`, `durationMs`, all optional; payload spec "Reserved artifact names"): the worker adapter from the harness result line, the hermes-bridge from the API turn's answer and the turn's wall time, the bridge's CLI executor the wall time alone. The task keeps the sum; the cost column shows it, the spend panel and tile sum the tasks that reported and say "over N of M tasks" when a cost or token sum covers fewer tasks than reported, and an absent figure reads as unknown, never as zero: only the counts a turn sent are printed. Under its totals the spend panel splits the same tasks by the agent each was for: the platform agent, each agent profile the page has seen a card or a worker for, and one row for every other task (a session pod's own turns among them), so the rows' task counts, tokens and cost sum to the totals. The split covers what the totals cover, the tasks the page has read from the TASKS stream, and it is no since-install figure. Each answer in the transcript carries the parts published since the last answer as its footer, summed, so the steered turns one answer settles show one figure. Cost appears only when a harness priced its own turns: Hermes behind the gateway never does, and neither does an Antigravity (`agy`) worker, which reports tokens and no cost.
- **The trim and the cap match the gateway's.** The input trims with Go's `strings.TrimSpace` set, not JS `trim()`, and refuses over 16384 bytes before publishing, so the page never shows a turn as sent that the gateway would drop.
- **Retirement is data-driven.** A session that answers as the addressee of its own task subject (the session worker pods) retires to `done` on terminal. A standing service answering for a profile under its own name (the bridge: addressee `platform`, session `platform-bridge`) does not.
- **The transcript is the reserved artifact names.** `result` chunks merge into one answer entry, and so do each turn's `turn` chunks (an earlier turn's answer on a task that ran follow-ups), each answer its own entry ahead of the result. `progress` lines go in the transcript, and `thinking`/`activity` stay off it but count toward the type's activity LED.
