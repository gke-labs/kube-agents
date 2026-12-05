# helpers-cluster persona

The persona of the `helpers-cluster` AgentProfile, which runs the install's deterministic helper scripts that read one target cluster, as script-run tasks (#5622). It is the cluster-target sibling of the [`helpers`](../../helpers/persona/README.md) profile: a helper that reads every cluster in the install's scope runs one task per cluster here, each confined to the cluster it names. A task names one script from the profile's `spec.scripts` allowlist, and the worker runs it with no model turn. The scripts are in the worker image under `/opt/kube-agents/scripts/`, not here.

`AgentProfile` requires a persona, so this one is as small as the format allows: a manifest ([`persona.yaml`](persona.yaml)) that grants no tools, no skills, no MCP servers, and instructions ([`instructions.md`](instructions.md)) that only say what the profile is for. Its parameters are the cluster target, `project`, `cluster` and `location`, all required; `helpers` has its own persona because its parameters are the non-target set, and the worker refuses a profile whose parameters differ from its persona's.

It's published as the `persona-helpers-cluster` image (`a2a/Dockerfile.persona-helpers-cluster`): this directory under `/files`, on the base image that `images.json` pins for the persona images, as the other persona images are.

`skills_manifest.sha256` is this directory's content manifest, which the profile worker checks the image's files against at start ([Content manifest](../../../a2a/lib/persona/README.md#content-manifest)). After changing any file here, run `make persona-manifests` (or `make docs-generate`, which runs it) from the repository root; `a2a/cmd/persona`'s tests fail until the manifest matches.
