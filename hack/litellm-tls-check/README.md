# LiteLLM TLS check

This checks that core-agent's Gemini-native requests reach an `openai_compatible` model server behind
a private CA through the chart's LiteLLM gateway. LiteLLM's Gemini-native routes forward no
per-deployment `ssl_verify`, so they reach such a server only through the gateway's combined trust
file, which holds the server's CA beside the public roots. It runs in
`.github/workflows/litellm-tls-check.yml`, on a GitHub-hosted runner, because it needs Docker.

`check.py` renders the chart with `litellm.modelProvider=openai_compatible`, a CA Secret and
`litellm.openaiCompatible.trustCAProcessWide=true`, the opt-in that puts the server's CA in the
combined trust file. A chart from before the opt-in gets no such value, since its schema would refuse
it. It runs
the rendered gateway pod under Docker: the init containers, then the gateway, from the rendered
image, command, args, environment and mounts. The ConfigMap, the CA Secret and the emptyDirs become
host directories, so the check follows whatever the chart renders. The image is the digest that
`values.yaml` pins. `fake_openai.py` is the model server: standard library only, on the host, with a
certificate from a CA made for the run.

It runs the gateway twice:

| Run       | Pod                                              | What it checks                                                                                                                                                              |
| --------- | ------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `chart`   | as rendered                                      | The chat route and `generateContent` both reach the server. A streamed tool call with valid arguments arrives as a `functionCall`. One with malformed arguments is dropped. |
| `control` | without `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` | The chat route still works. `generateContent` fails certificate verification and never reaches the server.                                                                  |

The control is the gateway's environment with `trustCAProcessWide` off, the default. It shows on
every run that core-agent can't reach the server without the opt-in.

The dropped tool call is a known LiteLLM gap, which the chart README's openai_compatible section
names. The check asserts the call is still dropped. If a LiteLLM bump fixes it, that line fails, and the caveat goes with it.

`--chart <dir>` runs against another chart directory, for example one extracted with
`git archive <commit> charts | tar -x -C <dir>`. Add `--expect-gemini-tls-failure` to expect the
`chart` run to fail the way the control does, as a chart that leaves the server's CA out of the
combined trust file does.

`test_check.py` covers the parts that need no Docker: the fake server's answers, the certificates
under Python's strict verification, and the pod-to-`docker run` translation. `make test-python` runs
it.
