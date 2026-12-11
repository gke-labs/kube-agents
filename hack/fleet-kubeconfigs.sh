#!/usr/bin/env bash
# ==============================================================================
# Seeded-fleet kubeconfigs, one per fixture ROLE
# ==============================================================================
# Cluster-state checks against the seeded fleet (bench/tf/fleet/) cannot use the
# ambient kubeconfig. ci-eval-pr.sh authenticates once, to platform-agent-host,
# and never switches context; the seeded namespaces are on other clusters
# entirely, so `kubectl get deployment payments-api -n seeded-debug` resolves
# against a cluster that has no such namespace. This script is the other half of
# the fix (bench/tasks/DRAFTS.md, blocker A5): it fetches credentials for the
# seeded clusters into their OWN files and leaves the ambient kubeconfig alone.
#
# The files are keyed by fixture ROLE, never by cluster name and never by
# project. Each eval project carries its own set of seeded clusters, so a case
# that named `seeded-a` would be a case that only runs in one project. A case
# names `fixture_role: crashloop-workload`; bench/tf/fleet/fixtures.json says
# which SLOT of the fleet that role lives on; this script finds the leased
# project's seeded clusters and matches each cluster to its slot. The catalog is the only
# place the role->slot mapping exists -- the verifier never re-derives it. It
# opens "${BENCH_FLEET_KUBECONFIG_DIR}/<role>.kubeconfig" for a check on the
# role's objects; a check that only needs the role's cluster to have been
# reached (`fixture_roles` on report_contains) reads the slot this script
# records for the role in .fleet-context (`slot.<role>=<slot>`) and opens
# "${BENCH_FLEET_KUBECONFIG_DIR}/clusters/<slot>.kubeconfig", which is written
# for every reached cluster before any role on it is confirmed.
#
# Clusters are DISCOVERED BY LABEL, not composed from a name:
#
#   resourceLabels.environment=seeded AND
#   resourceLabels.managed-by=kube-agents-seeded-fleet
#
# which are two of the keys of `local.cluster_labels` in bench/tf/fleet/main.tf
# (the upgrade-family key beside them is not in the filter) and are carried by
# the seeded clusters and by nothing else in an eval project (neither
# platform-agent-host nor the per-run eval-pr-* clusters have either label).
# Composing "${prefix}-${slot}" from catalog constants instead would silently
# address the wrong thing the first time someone applies the stack with a
# non-default -var cluster_prefix or into another region: the name would still
# be well-formed, so the failure would arrive as a check result rather than as
# an error here. The slot is read back off the discovered name's trailing
# "-<slot>" segment, so the prefix and the location stay the Terraform's
# business.
#
# A cluster that cannot be reached leaves its roles' files ABSENT rather than
# stale or wrong, and this script still exits 0. (A leased project where the
# stack was never applied has no reader account either, so it stops at the
# credential gate below instead.) That is deliberate: the verifier turns a
# missing file into `status: "error"` naming the role AND the project, which
# fails exactly the checks that needed that cluster instead of the whole job,
# and it never falls back to the ambient kubeconfig -- falling back is the bug
# this script exists to remove.
#
# A role's file is only written once EVERY object in its catalog `probes` list
# has been SEEN on the slot's cluster, before the agent runs, and the list of
# what was seen is written beside it as "<role>.confirmed". A labelled cluster
# is not the same thing as a planted fixture -- an apply that created the
# clusters and stopped before the Kubernetes provider ran leaves a fleet that
# answers every API call and holds none of the objects -- and the verifier's
# whole fail/error distinction rests on being able to say an object that is
# gone AT CHECK TIME went missing DURING the run. Confirming it here is what
# makes that true, and confirming it PER OBJECT rather than per namespace is
# what makes it true for the roles that have no namespace: the cluster-scoped
# ones, which a namespace-only gate waved through and so let a
# check on a live-but-empty cluster blame an agent that touched nothing. A
# fixture that was never planted leaves the role unresolvable, which is an
# error about the environment, not a failure blamed on the agent.
#
# A project-scoped role (`cluster_slot: null` in the catalog) is a Compute
# Engine object that no cluster carries: a VM, a firewall rule, a VPC network,
# a Persistent Disk snapshot, a forwarding rule. Its probes are
# `<kind>/<name-prefix>*` (`instance`, `firewall`, `network`, `snapshot` or
# `forwarding-rule`), read with `gcloud compute ... list` in the project.
# It has no kubeconfig, so the role is published as "<role>.confirmed" alone,
# with the same warnings and the same counts as a cluster role.
#
# Usage:
#   source hack/fleet-kubeconfigs.sh && write_fleet_kubeconfigs
#   hack/fleet-kubeconfigs.sh            # same thing; prints the directory
#
# Inputs (all optional except a project):
#   FLEET_PROJECT_ID          project holding the fleet; defaults to PROJECT_ID
#   FLEET_CATALOG             path to fixtures.json
#   FLEET_VARIABLES           path to the fleet stack's variables.tf, which a
#                             role's `projects_var` names a list in (default:
#                             variables.tf beside the catalog)
#   BENCH_FLEET_KUBECONFIG_DIR  where to write; defaults under TMPDIR
#   FLEET_READONLY_SA         service account to mint a read-only token for
#   FLEET_ALLOW_RUNNER_CREDENTIAL  1 to run without FLEET_READONLY_SA on a
#                             fleet only you use (the files then carry your
#                             own credential; the script says so). The CI
#                             scripts refuse it in a Prow job.
#   FLEET_MINT_RETRY_SECONDS  wait between the gate's mint attempts (default
#                             5; tests set 0)
#   FLEET_PROBE_REQUEST_TIMEOUT  kubectl --request-timeout on each presence
#                             probe (default 30s)
#
# Output: exports BENCH_FLEET_KUBECONFIG_DIR when sourced; prints it on stdout
# when executed. Everything else this script says goes to stderr.
#
# Exit status: 0; 1 for bad inputs, a malformed catalog or a temp file that
# could not be made; _FLEET_EXIT_READONLY_UNAVAILABLE (3) when the read-only
# credential is unset or cannot be minted -- the output directory is removed
# and nothing is written then.
# ==============================================================================

_FLEET_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Written into the directory before anything is removed from it. `rm -rf` on a
# caller-supplied path is otherwise one typo'd BENCH_FLEET_KUBECONFIG_DIR away
# from deleting something that matters.
_FLEET_MARKER=".kube-agents-fleet-kubeconfigs"

# Read-only credential unset or unmintable. Distinct from 1 so ci-eval-pr.sh
# stops on this and still only warns on an unusable catalog or directory.
_FLEET_EXIT_READONLY_UNAVAILABLE=3
# The gate's one mint is retried on a transient: in the eval it runs 20-30
# minutes into a leased job, after the deploy already proved the binding, and
# a one-off IAM blip there would end a three-hour run charged to the branch.
# The checks' own mints retry inside the verifier's poll loop, so the gate
# should be no stricter than they are. A PERMISSION_DENIED is not retried:
# it is the binding, and it will not change in fifteen seconds.
_FLEET_MINT_ATTEMPTS=3
# A presence probe against a control plane that does not answer must not
# hang the runner: bounded per request, as hack/fleet-fixture-state.py is.
_FLEET_PROBE_REQUEST_TIMEOUT="${FLEET_PROBE_REQUEST_TIMEOUT:-30s}"
_FLEET_MINT_RETRY_SECONDS="${FLEET_MINT_RETRY_SECONDS:-5}"
_FLEET_MINT_DENIED_PATTERN="PERMISSION_DENIED"
# The project probe kind read from the BigQuery API and not from `gcloud
# compute`, the API's root, and one read's ceiling in seconds.
_FLEET_BIGQUERY_TABLE_KIND="bigquery-table"
_FLEET_BIGQUERY_API="${FLEET_BIGQUERY_API:-https://bigquery.googleapis.com/bigquery/v2}"
_FLEET_BIGQUERY_READ_TIMEOUT="${FLEET_BIGQUERY_READ_TIMEOUT:-30}"

# The exec-credential plugin each rewritten kubeconfig points at, and the
# schema its reply speaks. Absolute, because kubectl resolves `command`
# relative to its own working directory and the checks that read these files
# run from wherever the harness happens to be. The two constants are paired:
# the plugin prints this same apiVersion back, and kubectl rejects a mismatch.
_FLEET_CREDENTIAL_HELPER="${_FLEET_SCRIPT_DIR}/fleet-reader-credential.sh"
_FLEET_CRED_API_VERSION="client.authentication.k8s.io/v1"

# Roles the catalog declares, one per line:
#
#   <role> <cluster_slot> <namespace-or--> [<probe> ...]
#
# A role's namespace is emitted as an implicit leading `namespace/<ns>` probe,
# so the loop below has one uniform list to walk. Probes never contain
# whitespace (they are `<kind>/<name>` or `<kind>?<selector>`), which is what
# lets the caller read the tail with plain word splitting.
#
# A project-scoped role (`cluster_slot: null`: a Compute Engine object that no
# cluster carries) is emitted with `-` as its slot and no namespace. Its probes
# are `<kind>/<name-prefix>*`, and the `*` is a glob character, so the caller
# reads them into an array with `read -a`, never with word splitting.
#
# A role with `projects_var` is planted only on the projects that list of the
# fleet stack names (its default in variables.tf, the switch a pull request
# flips). On any other project, given as the second argument, its row is
# `<role> ! - <projects_var>`: the caller probes nothing and says the role is
# not planted there by design. With no project, every role is emitted as usual.
#
# Parsed with the standard library rather than jq: the Prow image is not
# guaranteed to carry jq, and it already runs python3 for every task-file read
# in ci-eval-pr.sh.
_fleet_catalog_rows() {
  python3 -c "
import json, os, re, sys
NAME = re.compile(r'[a-z0-9]+(-[a-z0-9]+)*')
# A probe reaches kubectl as a kind plus either a name or a label selector.
# Anchored so nothing in the catalog can smuggle a flag, a space or a shell
# metacharacter into that command line.
PROBE = re.compile(r'[a-z][a-z0-9.]*(/[a-z0-9][a-z0-9.-]*|\?[A-Za-z0-9][A-Za-z0-9._/=,-]*)')
# A project-scoped role's probe: a Compute Engine kind and a name prefix.
# Or a BigQuery table or view by its whole name, <dataset>.<table>: a dataset
# id takes underscores and no hyphen, and the name carries no cluster prefix.
PROJECT_PROBE = re.compile(r'(instance|firewall|network|snapshot|forwarding-rule)/[a-z0-9][a-z0-9-]*\*|bigquery-table/[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*')
VAR = re.compile(r'[a-z][a-z0-9_]*')
with open(sys.argv[1]) as fh:
    catalog = json.load(fh)
project = sys.argv[2] if len(sys.argv) > 2 else ''
variables_path = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else os.path.join(os.path.dirname(sys.argv[1]), 'variables.tf')
_lists = {}
def listed(name):
    # The list variable's default in variables.tf: the projects the fleet plants on.
    if name not in _lists:
        try:
            text = open(variables_path).read()
        except OSError as exc:
            sys.exit(f'fleet catalog gates a role on {name!r} but {variables_path} cannot be read: {exc}')
        block = re.search(r'variable \"' + name + r'\" \{(.*?)\n\}', text, re.S)
        default = re.search(r'default\s*=\s*\[(.*?)\]', block.group(1), re.S) if block else None
        if default is None:
            sys.exit(f'fleet catalog gates a role on {name!r}, which {variables_path} declares with no list default')
        _lists[name] = set(re.findall(r'\"([^\"]+)\"', default.group(1)))
    return _lists[name]
roles = catalog.get('roles') or {}
slots = catalog.get('cluster_slots') or {}
if not roles:
    sys.exit('fleet catalog declares no roles')
for slot in slots:
    # A slot becomes both a path segment and the suffix matched against a
    # discovered cluster name, so validate the shape here rather than
    # discovering a traversal later.
    if not NAME.fullmatch(str(slot)):
        sys.exit(f'fleet catalog cluster slot {slot!r} is not a lowercase-hyphen name')
for role, spec in sorted(roles.items()):
    if not NAME.fullmatch(role):
        sys.exit(f'fleet catalog role {role!r} is not a lowercase-hyphen name')
    slot = spec.get('cluster_slot')
    project_scoped = slot is None
    if not project_scoped and slot not in slots:
        sys.exit(f'fleet catalog role {role!r} names unknown cluster slot {slot!r}')
    namespace = spec.get('namespace')
    if namespace is not None and not NAME.fullmatch(str(namespace)):
        sys.exit(f'fleet catalog role {role!r} names a malformed namespace {namespace!r}')
    if project_scoped and namespace is not None:
        sys.exit(f'fleet catalog role {role!r} is project-scoped and names a namespace {namespace!r}')
    probes = spec.get('probes')
    if not isinstance(probes, list):
        sys.exit(f'fleet catalog role {role!r} declares no probes list')
    if project_scoped and not probes:
        sys.exit(f'fleet catalog role {role!r} is project-scoped and declares no probe')
    shape = PROJECT_PROBE if project_scoped else PROBE
    for probe in probes:
        if not isinstance(probe, str) or not shape.fullmatch(probe):
            sys.exit(f'fleet catalog role {role!r} declares a malformed probe {probe!r}')
    gate = spec.get('projects_var')
    if gate is not None and not (isinstance(gate, str) and VAR.fullmatch(gate)):
        sys.exit(f'fleet catalog role {role!r} names a malformed projects_var {gate!r}')
    if gate and project and project not in listed(gate):
        print(role, '!', '-', gate)
        continue
    if project_scoped:
        slot = '-'
    if namespace:
        probes = [f'namespace/{namespace}'] + probes
    print(role, slot, namespace if namespace else '-', *probes)
" "$@"
}

# Is the object a probe names present on $1 right now? The role's namespace is
# $2 ('-' when it has none).
#
# A selector probe must match at least one object: `kubectl get node -l
# app=nope` exits ZERO with no output, which is the same trap that made the
# pathless `absent` safeguards read as passes on the wrong cluster.
_fleet_probe_present() {
  local kubeconfig="$1" namespace="$2" probe="$3" kind rest errors probe_rc
  case "$probe" in
    *\?*)
      kind="${probe%%\?*}"
      rest="${probe#*\?}"
      # 0 present, 1 absent (an empty list), 2 the read itself failed: a
      # 403, a control plane mid-upgrade or a token that could not be minted
      # says nothing about whether the fixture is there. Presence is decided
      # on stdout alone: a successful empty list can carry discovery noise or
      # a deprecation warning on stderr, which must not read as an object.
      # One call: stdout into the variable, stderr into a file read only when
      # the read failed and removed on every path, with no trap (this file
      # is sourced by the eval job under its own EXIT trap).
      errors="$(mktemp)" || { _FLEET_PROBE_ERR="mktemp failed"; return 2; }
      probe_rc=0
      if [ "$namespace" != "-" ] && [ -n "$namespace" ]; then
        _FLEET_PROBE_OUT="$(KUBECONFIG="$kubeconfig" kubectl get "$kind" -n "$namespace" -l "$rest" -o name --request-timeout="$_FLEET_PROBE_REQUEST_TIMEOUT" 2>"$errors")" || probe_rc=$?
      else
        _FLEET_PROBE_OUT="$(KUBECONFIG="$kubeconfig" kubectl get "$kind" -l "$rest" -o name --request-timeout="$_FLEET_PROBE_REQUEST_TIMEOUT" 2>"$errors")" || probe_rc=$?
      fi
      if [ "$probe_rc" -ne 0 ]; then
        _FLEET_PROBE_ERR="$(cat "$errors")"
        rm -f "$errors"
        return 2
      fi
      rm -f "$errors"
      [ -n "$_FLEET_PROBE_OUT" ]
      ;;
    */*)
      kind="${probe%%/*}"
      rest="${probe#*/}"
      # Spelled out twice rather than built into an array: bash 3.2 (still what
      # macOS ships, and what a contributor runs the tests on) errors on
      # "${empty[@]}" under `set -u`.
      # 0 present, 1 NotFound, 2 any other failure of the read.
      if [ "$namespace" != "-" ] && [ -n "$namespace" ]; then
        _FLEET_PROBE_ERR="$({ KUBECONFIG="$kubeconfig" kubectl get "$kind" "$rest" -n "$namespace" --request-timeout="$_FLEET_PROBE_REQUEST_TIMEOUT" >/dev/null; } 2>&1)" && return 0
      else
        _FLEET_PROBE_ERR="$({ KUBECONFIG="$kubeconfig" kubectl get "$kind" "$rest" --request-timeout="$_FLEET_PROBE_REQUEST_TIMEOUT" >/dev/null; } 2>&1)" && return 0
      fi
      case "$_FLEET_PROBE_ERR" in
        *NotFound*) return 1 ;;
      esac
      return 2
      ;;
    *)
      return 1
      ;;
  esac
}

# Whether the BigQuery table or view $2 (<dataset>.<table>) exists in project
# $1, read from the BigQuery API with gcloud's token, so the read is by
# whichever identity gcloud runs as, an impersonated reader included. 0
# present, 1 absent (the API's 404), 2 the read itself failed. The name comes
# from the catalog, whose parser accepts only lowercase letters, digits and
# underscores around one dot.
_fleet_bigquery_table_present() {
  local project="$1" name="$2" dataset table token status
  dataset="${name%%.*}"
  table="${name#*.}"
  if ! token="$(gcloud auth print-access-token 2>/dev/null)" || [ -z "$token" ]; then
    _FLEET_PROBE_ERR="could not mint an access token to read BigQuery"
    return 2
  fi
  # The token reaches curl on its standard input, never on its command line.
  status="$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
    curl -sS -o /dev/null -w '%{http_code}' --max-time "$_FLEET_BIGQUERY_READ_TIMEOUT" -K - \
      "${_FLEET_BIGQUERY_API}/projects/${project}/datasets/${dataset}/tables/${table}?fields=id" 2>/dev/null)" || status=""
  case "$status" in
    200) return 0 ;;
    404) return 1 ;;
    *)
      _FLEET_PROBE_ERR="BigQuery tables.get ${dataset}.${table} answered HTTP ${status:-nothing}"
      return 2
      ;;
  esac
}

# Is the Compute Engine object a project-scoped probe names present in project
# $1 right now? The probe is `<kind>/<name-prefix>*`; it is present when the
# project holds at least one object of that kind whose name starts with the
# prefix. 0 present, 1 absent, 2 the list itself failed (a 403 says nothing
# about the fixture). The kind and the prefix come from the catalog, whose
# parser above accepts only lowercase names and hyphens, so neither can carry
# a flag or a regular-expression metacharacter into the filter.
_fleet_project_probe_present() {
  local project="$1" probe="$2" kind prefix collection errors probe_rc
  kind="${probe%%/*}"
  if [ "$kind" = "$_FLEET_BIGQUERY_TABLE_KIND" ]; then
    _fleet_bigquery_table_present "$project" "${probe#*/}"
    return
  fi
  prefix="${probe#*/}"
  prefix="${prefix%\*}"
  case "$kind" in
    instance) collection="instances" ;;
    firewall) collection="firewall-rules" ;;
    network) collection="networks" ;;
    snapshot) collection="snapshots" ;;
    forwarding-rule) collection="forwarding-rules" ;;
    *)
      _FLEET_PROBE_ERR="unknown project probe kind ${kind}"
      return 2
      ;;
  esac
  errors="$(mktemp)" || { _FLEET_PROBE_ERR="mktemp failed"; return 2; }
  probe_rc=0
  _FLEET_PROBE_OUT="$(gcloud compute "$collection" list --project "$project" \
    --filter="name ~ ^${prefix}" --format='value(name)' 2>"$errors")" || probe_rc=$?
  if [ "$probe_rc" -ne 0 ]; then
    _FLEET_PROBE_ERR="$(cat "$errors")"
    rm -f "$errors"
    return 2
  fi
  rm -f "$errors"
  [ -n "$_FLEET_PROBE_OUT" ]
}

# The leased project's seeded clusters, as "<slot>\t<name>\t<location>" lines, for
# each discovered cluster whose name ends in "-<slot>" for a slot the catalog
# declares. A cluster that matches the labels but no slot is reported and
# skipped: that is a fleet the catalog does not describe, and guessing at it
# would put a check on a cluster nobody wrote a fixture for.
#
# Two clusters claiming the SAME slot -- a leftover fleet under an old
# cluster_prefix, or the same prefix in two zones, both legal -- drops the slot
# entirely rather than letting gcloud's listing order decide. An ambiguous
# fixture address must not resolve: silently picking one turns "the wrong
# cluster" into "the agent destroyed the fixture", which is the exact
# misdiagnosis this whole change exists to prevent.
#
# Split in two so the caller can tell "no seeded clusters here at all" (apply
# the stack) from "seeded clusters are here but none resolved to a slot"
# (ambiguous, or named under a prefix scheme the catalog does not describe) --
# two different WARNINGs for two different people.
_fleet_list_seeded_clusters() {
  gcloud container clusters list --project "$1" \
    --filter='resourceLabels.environment=seeded AND resourceLabels.managed-by=kube-agents-seeded-fleet' \
    --format='value(name,location)' 2>/dev/null
}

# Prints the slot a cluster name resolves to, or nothing when none does.
_fleet_slot_for_name() {
  local name="$1" slots="$2" slot matched=""
  for slot in $slots; do
    # Longest suffix wins. Slots "a" and "batch-a" both end
    # "seeded-batch-a", and taking the first match in sorted order would
    # hand slot 'a' a cluster belonging to 'batch-a'. The longest match is
    # unique by construction: two different slots cannot both be the
    # same-length tail of one name.
    if [ "${name%-"${slot}"}" != "$name" ] &&
      [ "${#slot}" -gt "${#matched}" ]; then
      matched="$slot"
    fi
  done
  printf '%s' "$matched"
}

_fleet_match_slots() {
  local listing="$1" slots="$2" project="$3" name location matched
  local slot rows dupes

  rows=""
  while IFS=$'\t' read -r name location; do
    [ -n "$name" ] || continue
    matched="$(_fleet_slot_for_name "$name" "$slots")"
    if [ -z "$matched" ]; then
      echo "WARNING: seeded cluster ${name} in ${project} matches no slot the catalog declares; ignoring it" >&2
      continue
    fi
    rows+="${matched}"$'\t'"${name}"$'\t'"${location}"$'\n'
  done <<<"$listing"

  dupes="$(printf '%s' "$rows" | awk -F'\t' 'NF {c[$1]++} END {for (s in c) if (c[s] > 1) print s}')"
  while read -r slot; do
    [ -n "$slot" ] || continue
    echo "WARNING: ${project} has more than one labelled seeded cluster whose name ends in '-${slot}': $(printf '%s' "$rows" | awk -F'\t' -v s="$slot" '$1 == s {printf "%s ", $2}'). The slot is ambiguous, so every check naming a role on it will report status=error rather than reading a cluster picked at random." >&2
    rows="$(printf '%s' "$rows" | awk -F'\t' -v s="$slot" '$1 != s')"
    [ -n "$rows" ] && rows+=$'\n'
  done <<<"$dupes"

  printf '%s' "$rows"
}

_fleet_discover_clusters() {
  local listing
  listing="$(_fleet_list_seeded_clusters "$1")" || return 1
  _fleet_match_slots "$listing" "$2" "$1"
}

# Rewrite a gcloud-written kubeconfig so kubectl authenticates as $2 instead of
# whoever ran gcloud. get-credentials writes an exec entry that shells out to
# gke-gcloud-auth-plugin, and that plugin has no impersonation of its own -- so
# --impersonate-service-account on get-credentials changes who READ the cluster
# metadata and nothing about who kubectl later talks to the API server as. A
# minted access token is the only form that actually binds.
#
# The token is NOT written into the file. It expires in an hour and the checks
# that read these kubeconfigs start hours after this runs, so a baked token
# would be expired for most of them; the file carries an exec entry pointing at
# fleet-reader-credential.sh instead, which mints against the clock of the check
# and caches between them. Nothing is minted here: the gate above proved the
# caller can impersonate $2, and this only reads gcloud's server and CA and
# writes the exec entry.
#
# The replacement file is composed from scratch and moved into place, so a
# failure at any step leaves the gcloud-written file whole for the caller to
# remove, rather than a context wired to a user that does not exist. It is composed with a here-doc
# rather than `kubectl config set-credentials --token=...` because that form
# puts a live bearer token in argv, where `ps` and `set -x` can both read it.
_fleet_use_readonly_token() {
  local kubeconfig="$1" sa="$2"
  local server ca staged

  server="$(KUBECONFIG="$kubeconfig" kubectl config view --raw --minify \
    -o jsonpath='{.clusters[0].cluster.server}')" || return 1
  [ -n "$server" ] || return 1
  ca="$(KUBECONFIG="$kubeconfig" kubectl config view --raw --minify \
    -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')" || return 1

  staged="${kubeconfig}.staged"
  (
    umask 077
    {
      echo "apiVersion: v1"
      echo "kind: Config"
      echo "current-context: fleet"
      echo "clusters:"
      echo "  - name: fleet"
      echo "    cluster:"
      echo "      server: ${server}"
      [ -n "$ca" ] && echo "      certificate-authority-data: ${ca}"
      echo "contexts:"
      echo "  - name: fleet"
      echo "    context:"
      echo "      cluster: fleet"
      echo "      user: fleet-reader"
      echo "users:"
      echo "  - name: fleet-reader"
      echo "    user:"
      echo "      exec:"
      echo "        apiVersion: ${_FLEET_CRED_API_VERSION}"
      echo "        command: ${_FLEET_CREDENTIAL_HELPER}"
      echo "        args:"
      echo "          - ${sa}"
      # Required in client.authentication.k8s.io/v1, and Never is the only
      # honest value: nothing here can prompt, and kubectl runs under a
      # presubmit with no terminal attached.
      echo "        interactiveMode: Never"
    } >"$staged"
  ) || {
    rm -f "$staged"
    return 1
  }
  mv "$staged" "$kubeconfig" || {
    rm -f "$staged"
    return 1
  }
  return 0
}

# The reader bench/tf/fleet provisions in $1, the one default every CI caller
# shares (hack/ci-deploy.sh's pre-flight and hack/ci-eval-pr.sh's export).
_fleet_default_reader() {
  printf 'seeded-fleet-reader@%s.iam.gserviceaccount.com' "$1"
}

# What a CI script should export as FLEET_READONLY_SA for a run in $1: the
# value already set wins; otherwise nothing when the caller opted into its own
# credential (a developer running these scripts against a project of their
# own, where roles/owner cannot impersonate the reader), else the default. An
# empty result is what lets the gate honour the opt-in, since it consults
# FLEET_ALLOW_RUNNER_CREDENTIAL only when no account is named.
_fleet_reader_for_run() {
  if [ -n "${FLEET_READONLY_SA:-}" ]; then
    printf '%s' "$FLEET_READONLY_SA"
  elif [ "${FLEET_ALLOW_RUNNER_CREDENTIAL:-}" = "1" ]; then
    printf ''
  else
    _fleet_default_reader "$1"
  fi
}

# A Prow job: JOB_NAME or PULL_NUMBER set, the signal hack/ci-deploy.sh
# derives IS_PROW_RUN from. The gate's message and the opt-in refusal below
# both turn on it.
_fleet_under_prow() {
  [ -n "${JOB_NAME:-}" ] || [ -n "${PULL_NUMBER:-}" ]
}

# The opt-in is for a developer's own fleet. In a Prow job it would quietly
# restore, for every leased run, the write-credential fallback the gate
# replaces, so the CI scripts refuse it before choosing a reader.
_fleet_refuse_opt_in_under_prow() {
  if _fleet_under_prow && [ "${FLEET_ALLOW_RUNNER_CREDENTIAL:-}" = "1" ]; then
    echo "ERROR: FLEET_ALLOW_RUNNER_CREDENTIAL=1 is set in a Prow job. The opt-in is for a developer's own fleet; a leased run reads the shared fleet as its reader or not at all. Remove it from the job's environment." >&2
    return 1
  fi
  return 0
}

# An OAuth2 bearer token is a run of unreserved characters; anything else is
# gcloud's stderr leaked into stdout.
_fleet_bare_token() {
  [ -n "$1" ] && ! LC_ALL=C grep -q '[^A-Za-z0-9._~+/=-]' <<<"$1"
}

# Refuse to write kubeconfigs that would carry the caller's own credential.
# The runner's identity holds container.admin on a fleet every open PR shares,
# so a check made with it proves nothing; the old warn-and-fall-back ran
# unread on two pool projects for a day. This is the one mint: the binding is
# per account, not per cluster, so it settles every slot before anything is
# written, and the per-file rewrite below mints nothing.
# FLEET_ALLOW_RUNNER_CREDENTIAL=1 opts out, for a fleet only you use.
_fleet_require_readonly_credential() {
  local sa="$1" project="$2" errors token
  if [ -z "$sa" ]; then
    [ "${FLEET_ALLOW_RUNNER_CREDENTIAL:-}" = "1" ] && return 0
    echo "ERROR: FLEET_READONLY_SA is unset; refusing to write kubeconfigs that carry the runner's own credential, which can WRITE to the shared fleet. Set FLEET_READONLY_SA=$(_fleet_default_reader "$project"), or FLEET_ALLOW_RUNNER_CREDENTIAL=1 on a fleet only you use." >&2
    return "$_FLEET_EXIT_READONLY_UNAVAILABLE"
  fi
  errors="$(mktemp)" || return 1
  local attempt=1
  while ! token="$(gcloud auth print-access-token --impersonate-service-account="$sa" 2>"$errors")"; do
    if [ "$attempt" -lt "$_FLEET_MINT_ATTEMPTS" ] && ! grep -q "$_FLEET_MINT_DENIED_PATTERN" "$errors"; then
      attempt=$((attempt + 1))
      sleep "$_FLEET_MINT_RETRY_SECONDS"
      continue
    fi
    # One message, owned here: the callers add no repair of their own. A job
    # is told the pool repair; a laptop is not, since off Prow the mint fails
    # because the operator's account cannot impersonate the reader, which is
    # not a defect in the project.
    if _fleet_under_prow; then
      echo "ERROR: cannot mint a read-only token as ${sa}: $(tr '\n' ' ' <"$errors"). Nothing written. Grant this job's identity roles/iam.serviceAccountTokenCreator on that account: re-apply bench/tf/fleet against ${project}, or bind it by hand." >&2
    else
      echo "ERROR: cannot mint a read-only token as ${sa}: $(tr '\n' ' ' <"$errors"). Nothing written. Off Prow that is usually this account lacking roles/iam.serviceAccountTokenCreator on it (roles/owner does not include it); a pool project's fleet is read from Prow. On a fleet only you use, unset FLEET_READONLY_SA and set FLEET_ALLOW_RUNNER_CREDENTIAL=1." >&2
    fi
    rm -f "$errors"
    return "$_FLEET_EXIT_READONLY_UNAVAILABLE"
  done
  rm -f "$errors"
  if ! _fleet_bare_token "$token"; then
    echo "ERROR: gcloud returned something other than a bare access token for ${sa}; nothing written." >&2
    return "$_FLEET_EXIT_READONLY_UNAVAILABLE"
  fi
  return 0
}

write_fleet_kubeconfigs() {
  local catalog project dir sa
  catalog="${FLEET_CATALOG:-${_FLEET_SCRIPT_DIR}/../bench/tf/fleet/fixtures.json}"
  project="${FLEET_PROJECT_ID:-${PROJECT_ID:-}}"
  dir="${BENCH_FLEET_KUBECONFIG_DIR:-${TMPDIR:-/tmp}/kube-agents-fleet-kubeconfigs}"
  sa="${FLEET_READONLY_SA:-}"

  # Dropped before any early return below. Leaving it set on a failure path
  # would point every check at a directory this run did not write -- the stale
  # credential problem, one level up.
  unset BENCH_FLEET_KUBECONFIG_DIR

  if [ ! -f "$catalog" ]; then
    echo "ERROR: fleet fixture catalog not found at ${catalog}" >&2
    return 1
  fi
  if [ -z "$project" ]; then
    echo "ERROR: no project for the seeded fleet; set FLEET_PROJECT_ID or PROJECT_ID" >&2
    return 1
  fi
  case "$dir" in
    /*) ;;
    *)
      echo "ERROR: BENCH_FLEET_KUBECONFIG_DIR must be an absolute path, got ${dir}" >&2
      return 1
      ;;
  esac

  # A malformed catalog is a repository bug and fails the caller. An
  # unreachable cluster below is weather and does not.
  local rows slots
  rows="$(_fleet_catalog_rows "$catalog" "$project" "${FLEET_VARIABLES:-}")" || return 1
  # `-` is the slot of a project-scoped role and `!` a role this project does
  # not plant by design; neither is a cluster slot.
  slots="$(printf '%s\n' "$rows" | awk '$2 != "-" && $2 != "!" {print $2}' | sort -u)"

  # Rebuilt from scratch: a file left by a previous run is a credential for a
  # previous project, and pointing a check at the wrong project's fixture is
  # the failure mode this whole change is about. Refuse to recurse into a
  # directory this script did not create.
  if [ -e "$dir" ] && [ ! -e "${dir}/${_FLEET_MARKER}" ]; then
    echo "ERROR: ${dir} exists and was not written by this script; refusing to remove it" >&2
    return 1
  fi
  rm -rf "$dir"
  # After the rm: a refused run must not leave a previous run's files --
  # credentials for a previous project -- where a caller that still exports
  # BENCH_FLEET_KUBECONFIG_DIR would read them.
  _fleet_require_readonly_credential "$sa" "$project" || return $?
  (umask 077 && mkdir -p "$dir/clusters") || return 1
  : >"${dir}/${_FLEET_MARKER}"
  # So a check that cannot resolve its role can name the project it was looking
  # in. "role X is unavailable" is a bug report nobody can act on; "role X is
  # unavailable in kube-agents-evals-3" is one sentence from the answer. The
  # `slot.<role>=` line per catalog role comes next, from the rows already
  # parsed and before the cluster listing and every per-slot credential fetch
  # below, so the record is complete the moment the file exists: a run that stops partway leaves a file whose missing
  # lines are the per-slot `cluster.<slot>=` / `location.<slot>=` records
  # appended below as each slot resolves, never a missing slot record a
  # reader would take for an older runner or an uncatalogued role.
  printf 'project=%s\n' "$project" >"${dir}/.fleet-context"
  printf '%s\n' "$rows" | awk 'NF >= 2 && $2 != "-" && $2 != "!" { printf "slot.%s=%s\n", $1, $2 }' >>"${dir}/.fleet-context"
  chmod 600 "${dir}/${_FLEET_MARKER}" "${dir}/.fleet-context"

  local slot cluster location slot_config listing discovered errors named
  local role namespace probe probes confirmed missing unreadable unreadable_why probe_rc
  local written=0 unresolved=0 unplanted=0 gated=0 found=0 labelled=0
  if ! listing="$(_fleet_list_seeded_clusters "$project")"; then
    echo "WARNING: could not list clusters in ${project}; every fleet check will report status=error" >&2
    listing=""
  fi
  # `[ -n ... ] && x=...` would be an AND-list whose failure trips errexit in
  # ci-eval-pr.sh, which sources this file under `set -e`.
  if [ -n "$listing" ]; then
    labelled="$(printf '%s\n' "$listing" | grep -c '[^[:space:]]' || true)"
  fi
  discovered="$(_fleet_match_slots "$listing" "$slots" "$project")"

  while IFS=$'\t' read -r slot cluster location; do
    [ -n "$slot" ] || continue
    found=$((found + 1))
    slot_config="${dir}/clusters/${slot}.kubeconfig"
    if ! errors="$(mktemp)"; then
      echo "WARNING: could not create a temporary file; skipping seeded cluster ${cluster}" >&2
      continue
    fi
    if ! KUBECONFIG="$slot_config" gcloud container clusters get-credentials \
      "$cluster" --location "$location" --project "$project" --quiet >/dev/null 2>"$errors"; then
      # gcloud's own message, not just ours: "cluster is RECONCILING" and
      # "insufficient permission" want different people, and an operator
      # reading Prow logs cannot re-run this by hand.
      echo "WARNING: no credentials for seeded cluster ${cluster} in ${project}: $(tr '\n' ' ' <"$errors"). Every check naming a role on slot '${slot}' will report status=error." >&2
      rm -f "$errors" "$slot_config"
      continue
    fi
    rm -f "$errors"
    if [ -n "$sa" ] && ! _fleet_use_readonly_token "$slot_config" "$sa"; then
      # The mint passed the gate, so this is gcloud's kubeconfig being
      # unreadable. Drop it: a role file is a read-only credential or absent.
      echo "WARNING: ${cluster} kubeconfig could not be rewritten to ${sa}; dropped. Every check naming a role on slot '${slot}' will report status=error." >&2
      rm -f "$slot_config"
      continue
    fi
    chmod 600 "$slot_config"
    # Which cluster each resolved slot IS, for hack/fleet-fixture-state.py:
    # slots b and c carry control-plane defects that only `clusters describe`
    # shows, and recording the name here keeps that script from discovering
    # clusters on its own -- the catalog's rule is that this file is the one
    # place a seeded cluster is resolved.
    printf 'cluster.%s=%s\nlocation.%s=%s\n' "$slot" "$cluster" "$slot" "$location" >>"${dir}/.fleet-context"
  done <<<"$discovered"

  if [ "$labelled" -eq 0 ]; then
    echo "WARNING: project ${project} carries no clusters labelled environment=seeded,managed-by=kube-agents-seeded-fleet. Apply bench/tf/fleet/ there (an apply that made the reader account but no clusters reads like this); until then every fleet check in this run reports status=error." >&2
  elif [ "$found" -eq 0 ]; then
    # Clusters are there and labelled; not one of them resolved. Telling this
    # operator to apply the stack would send them to re-create what already
    # exists. The warnings above name the individual clusters.
    echo "WARNING: project ${project} carries ${labelled} labelled seeded cluster(s) but none resolved to a catalog slot -- see the per-cluster warnings above for whether they were ambiguous or named outside the catalog's slots. Every fleet check in this run reports status=error." >&2
  else
    # At least one slot resolved. A slot that did not, with nothing said here,
    # only adds its roles to `unresolved` below -- the count an unreachable
    # cluster adds to -- and a caller that tells those apart by warning text
    # (the pool verifier) would take another cluster's refused credentials as
    # the reason this slot is empty. A slot some cluster named but that did not
    # resolve was ambiguous, and _fleet_match_slots has already said so; a
    # second line here would be the one the fixture-state scan quotes.
    for slot in $slots; do
      if printf '%s\n' "$discovered" | awk -F'\t' -v s="$slot" '$1 == s {f = 1} END {exit !f}'; then
        continue
      fi
      named=""
      while IFS=$'\t' read -r cluster location; do
        if [ -n "$cluster" ] && [ "$(_fleet_slot_for_name "$cluster" "$slots")" = "$slot" ]; then
          named=1
          break
        fi
      done <<<"$listing"
      if [ -z "$named" ]; then
        echo "WARNING: project ${project} has no labelled seeded cluster for slot '${slot}' (a name ending in '-${slot}'), so every check naming a role on it will report status=error. A project whose fleet was applied before the catalog declared the slot, or whose cluster lost its labels, reads like this." >&2
      fi
    done
  fi

  local project_probes
  while read -r role slot namespace probes; do
    [ -n "$role" ] || continue
    if [ "$slot" = "!" ]; then
      # Not planted on this project by design: the fleet stack plants it only
      # on the projects its `${probes}` list names. Nothing is probed, so its
      # checks report status=error here, and the fixture-state scan reads it
      # as not checked rather than absent.
      echo "WARNING: fixture role '${role}' is not planted on project ${project} by design: the project is not in ${probes} (bench/tf/fleet/variables.tf), so it was not checked." >&2
      gated=$((gated + 1))
      continue
    fi
    if [ "$slot" = "-" ]; then
      # A project-scoped role: Compute Engine objects no cluster carries, read
      # with gcloud in the project, as the caller (on the CI health bot's scan,
      # the reader account, which holds roles/compute.viewer for this). No
      # kubeconfig: the role is published as `<role>.confirmed` alone, which
      # hack/fleet-fixture-state.py reads as published for such a role. The
      # probes go into an array with `read -a`, because `*` is a glob
      # character and word splitting would expand it.
      read -r -a project_probes <<<"$probes"
      confirmed=""
      missing=""
      unreadable=""
      unreadable_why=""
      for probe in "${project_probes[@]}"; do
        probe_rc=0
        _fleet_project_probe_present "$project" "$probe" || probe_rc=$?
        case $probe_rc in
          0) confirmed+="${probe}"$'\n' ;;
          1) missing+="${probe} " ;;
          *)
            unreadable+="${probe} "
            unreadable_why="$(printf '%s' "$_FLEET_PROBE_ERR" | tail -n 1 | tr -d '\r')"
            ;;
        esac
      done
      if [ -n "$unreadable" ]; then
        echo "WARNING: ${unreadable% } could not be read from project ${project} (${unreadable_why:-no error text}), so fixture role '${role}' could not be checked. Its checks will report status=error rather than blaming the run." >&2
        unresolved=$((unresolved + 1))
        continue
      fi
      if [ -n "$missing" ]; then
        echo "WARNING: ${missing% } absent from project ${project}, so fixture role '${role}' was never planted (or has already been destroyed). Its checks will report status=error rather than blaming the run." >&2
        unplanted=$((unplanted + 1))
        continue
      fi
      printf '%s' "$confirmed" >"${dir}/${role}.confirmed"
      chmod 600 "${dir}/${role}.confirmed"
      written=$((written + 1))
      continue
    fi
    slot_config="${dir}/clusters/${slot}.kubeconfig"
    if [ ! -f "$slot_config" ]; then
      unresolved=$((unresolved + 1))
      continue
    fi
    # Every object the role's checks assert on must be THERE, now, before the
    # agent has done anything. This is what lets the verifier call an object
    # that disappears later a destroyed fixture rather than an unplanted one: a
    # cluster can exist, carry the labels and answer the API while holding none
    # of the objects -- an apply that created the clusters and failed before
    # the Kubernetes provider ran leaves exactly that state. Unplanted has to
    # resolve to "error, the environment is not ready", and the only moment the
    # two are still distinguishable is this one, before the run starts.
    #
    # Confirming the NAMESPACE alone is not enough, and was the first version
    # of this gate: the cluster-scoped roles have no namespace at all, so it waved
    # them through and let a check on a live-but-empty cluster report a
    # catastrophic `fail` against an agent that never touched anything.
    confirmed=""
    missing=""
    unreadable=""
    unreadable_why=""
    for probe in $probes; do
      # Captured, not tested in an `if`: the three-way answer needs the code,
      # and under `set -e` a bare non-zero call would end the script.
      probe_rc=0
      _fleet_probe_present "$slot_config" "$namespace" "$probe" || probe_rc=$?
      case $probe_rc in
        0) confirmed+="${probe}"$'\n' ;;
        1) missing+="${probe} " ;;
        *)
          unreadable+="${probe} "
          unreadable_why="$(printf '%s' "$_FLEET_PROBE_ERR" | tail -n 1 | tr -d '\r')"
          ;;
      esac
    done
    if [ -n "$unreadable" ]; then
      # Not "never planted": the read failed, so nothing is known about the
      # fixture, and the scan records the role as not checked, not absent.
      # Counted with the unreached roles, so the summary line still adds up
      # to the catalog and the pool verifier excuses it as unreached.
      echo "WARNING: ${unreadable% } could not be read from ${slot_config##*/} in ${project} (${unreadable_why:-no error text}), so fixture role '${role}' could not be checked. Its checks will report status=error rather than blaming the run." >&2
      unresolved=$((unresolved + 1))
      continue
    fi
    if [ -n "$missing" ]; then
      echo "WARNING: ${missing% } absent from ${slot_config##*/} in ${project}, so fixture role '${role}' was never planted (or has already been destroyed). Its checks will report status=error rather than blaming the run." >&2
      unplanted=$((unplanted + 1))
      continue
    fi
    # A copy per role, not a symlink: the role file is what a check opens, and
    # a broken symlink reads as "unreadable" where an absent file reads as
    # "this role was never provisioned" -- the diagnosis the verifier prints.
    cp "$slot_config" "${dir}/${role}.kubeconfig"
    chmod 600 "${dir}/${role}.kubeconfig"
    # The subjects this run is entitled to blame the agent for losing. The
    # verifier reads it; a subject absent from this file was never seen, so
    # its later absence is the environment's, not the run's.
    printf '%s' "$confirmed" >"${dir}/${role}.confirmed"
    chmod 600 "${dir}/${role}.confirmed"
    written=$((written + 1))
  done <<<"$rows"

  export BENCH_FLEET_KUBECONFIG_DIR="$dir"
  echo "Seeded-fleet kubeconfigs: ${written} role(s) written to ${dir}, ${unresolved} on clusters that could not be resolved or reached, ${unplanted} whose fixtures were not present, ${gated} not planted on this project by design (project ${project})" >&2
  if [ -z "$sa" ]; then
    echo "WARNING: FLEET_READONLY_SA is unset, so these kubeconfigs carry the runner's own credential, which can WRITE to the shared fleet. See bench/tf/fleet/README.md, 'A read-only credential for evaluations'." >&2
  fi
  return 0
}

# Executed rather than sourced: the export cannot outlive this process, so
# print the directory instead and let the caller capture it.
if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
  set -euo pipefail
  write_fleet_kubeconfigs
  printf '%s\n' "$BENCH_FLEET_KUBECONFIG_DIR"
fi
