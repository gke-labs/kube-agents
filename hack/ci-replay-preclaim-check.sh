#!/usr/bin/env bash
# The re-record's pre-claim check (I-871, hack/replay-proxy/README.md,
# "Re-recording after main's prompts move"): after ci-teardown.sh and
# ci-connection-test.sh and before the gate claims, run the check whose
# leftovers can't change a recorded answer (REPLAY_PRECLAIM_CHECKS: IAM),
# report-only. Exits non-zero only when the check could not run at all
# (prerecord_check.py itself crashing, or a timeout), so the periodic releases
# its lease without a claim; a finding, or an IAM read the verifier could not
# finish (written as advisory or a note), never stops the tick. The other
# eight are enforced after the deploy (ci-env.sh, _replay_prerecord_check).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/ci-env.sh"
trap dump_prow_artifacts_on_failure EXIT

if [ "${EVAL_REPLAY_RERECORD:-false}" != "true" ]; then
  echo "ERROR: ci-replay-preclaim-check.sh runs only in the re-record job (EVAL_REPLAY_RERECORD=true)." >&2
  exit 2
fi
# The IAM check reads the project through the verifier and gcloud, not the
# cluster, so it needs no cluster credentials; ci-connection-test.sh, which
# runs just before, has already checked the cluster.
artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
mkdir -p "${artifact_dir}"
replay_preclaim_check "${TARGET_NAMESPACE:-kubeagents-system}" "${artifact_dir}"
