# Mock LLM

`mocks/llm` is a scale-test fixture: an OpenAI-compatible chat completions server that answers from
a fixed script. It stands in for the model behind LiteLLM, so a scale run spends no model tokens and
gets the same answer for the same request. An install never deploys it. It is used with the
[mock fleet](../fleet/README.md); [`mock-fleet-scale-twin.md`](../../docs/designs/mock-fleet-scale-twin.md)
has the design.

## Run it

```bash
python3 -m mocks.llm.server
```

Run it from the repository root. The server listens on `127.0.0.1:8080`; `--host` and `--port`
change that, and the image listens on every interface. It has no authentication and no TLS.

```bash
docker build -f mocks/llm/Dockerfile -t mock-llm:local .
```

## What it serves

| Path                        | What it does                                            |
| --------------------------- | ------------------------------------------------------- |
| `POST /v1/chat/completions` | Answers from the script, as JSON or as a stream.        |
| `GET /v1/models`            | Lists one model, `mock-fleet-scripted-v1`.              |
| `GET /admin/stats`          | Returns the request counters since the process started. |
| `GET /healthz`              | Answers `200` when the process is up.                   |

## The script

The server reads `stream`, the roles in `messages`, the text of the `system` and `user` messages,
and the names in `tools`. It reads nothing else, and it echoes the `model` of the request.

- A request that offers a tool named `terminal`, and has no `tool` message yet, gets one call to
  that tool. The argument is a `kubectl get` command: events when the text has `incident` and not
  `fleet-audit`, workloads in every other case.
- Any other request gets a fixed sentence: one for `fleet-audit`, one for `incident`, and a default.

So a conversation is at most one tool call and one reply. A request that does not offer `terminal`
gets the reply at once, because the script has the arguments of no other tool.

With `"stream": true` the reply comes as Server-Sent Events in four chunks, and the server waits
`--sse-delay-ms` (25 by default) before each one. A tool call comes as one chunk with no wait. The
wait is the only latency the server models: it does not depend on the length of the prompt or of
the reply.

## Limits

- The `usage` block is an estimate: one prompt token for each four bytes of the request body, and
  one completion token for each four characters of the reply. A stream has none.
- Every tool call has the same `id`, and two completions in the same second have the same `id`.
- `messages` and `tools` must be lists of objects, or the request gets `400`. The server checks no
  other field.
- A request body over 10 MiB gets `413`, and a chunked body gets `411`: send a `Content-Length`.
- A connection that sends nothing for 30 seconds is closed.

## Test it

```bash
python3 -m pytest mocks/llm
```

`make test-python` runs the same tests.
