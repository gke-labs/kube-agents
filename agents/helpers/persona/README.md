# helpers persona

The persona of the `helpers` AgentProfile, which runs the install's deterministic helper scripts as script-run tasks: a task names one script from the profile's `spec.scripts` allowlist, and the worker runs it with no model turn. Each helper's port adds its script to the worker image under `/opt/kube-agents/scripts/`, not here.

`AgentProfile` requires a persona, so this one is as small as the format allows: a manifest ([`persona.yaml`](persona.yaml)) that grants no tools, no skills, no MCP servers, and instructions ([`instructions.md`](instructions.md)) that only say what the profile is for. The profile sets `scriptsOnly`, so the gateway refuses a prompt task on it; a model turn here would have nothing to work with anyway.

It's published as the `persona-helpers` image (`a2a/Dockerfile.persona-helpers`): this directory under `/files`, on the base image that `images.json` pins for the persona images, as `persona-cluster`, `persona-tse` and `persona-fleet-audit` are.

`skills_manifest.sha256` is this directory's content manifest, which the profile worker checks the image's files against at start ([Content manifest](../../../a2a/lib/persona/README.md#content-manifest)). After changing any file here, run `make persona-manifests` (or `make docs-generate`, which runs it) from the repository root; `a2a/cmd/persona`'s tests fail until the manifest matches.
