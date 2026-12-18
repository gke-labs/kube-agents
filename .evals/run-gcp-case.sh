#!/usr/bin/env bash
set -euo pipefail

CASE_ID="${1:?usage: run-gcp-case.sh <case-id>}"
OUT_DIR="/workspace/out"
mkdir -p "${OUT_DIR}"

write_result() {
  local passed="$1"
  local score="$2"
  local msg="$3"
  local cmd_output="${4:-}"
  python3 - "${CASE_ID}" "${passed}" "${score}" "${msg}" "${cmd_output}" "${GOOGLE_CLOUD_PROJECT:-unset}" "${OUT_DIR}/results.json" <<'PY'
import json
import sys

case_id, passed_s, score_s, msg, cmd_output, project, out_path = sys.argv[1:]
msg_short = msg[:4000]
out_short = cmd_output[:4000]
payload = {
    "schemaVersion": 1,
    "samples": [
        {
            "id": case_id,
            "passed": passed_s == "true",
            "score": float(score_s),
            "message": msg_short,
            "input": "gcloud projects describe ${GOOGLE_CLOUD_PROJECT} --format=value(projectId)",
            "output": out_short,
            "transcript": [
                {
                    "kind": "tool",
                    "content": f"gcloud projects describe {project} --format='value(projectId)'\n{out_short}",
                },
                {
                    "kind": "info",
                    "content": msg_short,
                },
            ],
        }
    ],
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
    fh.write("\n")
PY
}

if [ -z "${GOOGLE_CLOUD_PROJECT:-}" ]; then
  write_result false 0.0 "GOOGLE_CLOUD_PROJECT is not set" ""
  exit 0
fi

if output="$(gcloud projects describe "${GOOGLE_CLOUD_PROJECT}" --format='value(projectId)' 2>&1)"; then
  if [ "${output}" = "${GOOGLE_CLOUD_PROJECT}" ]; then
    write_result true 1.0 "Verified GCP project ${GOOGLE_CLOUD_PROJECT} via service portal" "${output}"
  else
    write_result false 0.0 "Unexpected projectId output: ${output}" "${output}"
  fi
else
  write_result false 0.0 "gcloud projects describe failed: ${output}" "${output}"
fi
