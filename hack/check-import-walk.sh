#!/usr/bin/env bash
# Runs a real `terraform import` against full-install, the way lifecycle.sh's
# resource adoption does before an apply, and fails if the import walk cannot
# evaluate the configuration.
#
# The import walk is not a plan. A data source with no instance in state
# evaluates there as unknown as a whole, so a count or for_each that turns on a
# data source, or on keys taken from one, is unknown, and Terraform refuses
# every import with "Invalid for_each argument" or "Invalid count argument"
# before it calls the provider. `terraform test` and `terraform plan` read the
# data sources first and never see it. That is how a re-keyed project-number
# input passed every suite and broke the RC pipeline's KMS adoption, which then
# failed the apply with a 409 on the key ring the import should have adopted.
#
# The import is of random_password.session_kv_api_key, which needs no cloud
# call; the walk evaluates the whole configuration whichever address it
# imports. lifecycle.sh's own import overrides are in place for the run, as
# they are around its imports. The google provider holds a placeholder token
# and talks to a local stub for the two APIs the reads it makes in the walk
# call (Resource Manager for the project, Cloud Billing for its billing info),
# so nothing leaves the machine. The cases enable drift Pub/Sub and Chat, whose
# modules take project numbers read at the root: with no scope (no source
# project, the RC pipeline's shape) and with a source project and a
# cross-project Chat.
#
# Run via `make import-check`; CI runs it in validate.yml after the loop that
# initialises every root.
set -euo pipefail
cd "$(dirname "$0")/.."

readonly COMPOSITION=terraform/examples/full-install
readonly LIFECYCLE=lifecycle.sh
readonly IMPORT_ADDRESS=random_password.session_kv_api_key
readonly IMPORT_ID=import-check-placeholder
readonly PLACEHOLDER_PROJECT=import-check-project
readonly PLACEHOLDER_SOURCE_PROJECT=import-check-source
readonly PLACEHOLDER_CHAT_PROJECT=import-check-chat
readonly PLACEHOLDER_CLUSTER=import-check-cluster
readonly PLACEHOLDER_LOCATION=us-central1
readonly PLACEHOLDER_API_SERVER_KEY=import-check-key
readonly PLACEHOLDER_ACCESS_TOKEN=import-check-placeholder-token
readonly STUB_PROJECT_NUMBER=123456789012
readonly STUB_HOST=127.0.0.1
# The stub writes its port here once it listens; how long to wait for it.
readonly STUB_PORT_FILE_NAME=stub-port
readonly STUB_START_ATTEMPTS=50
readonly STUB_START_INTERVAL_SECONDS=0.1
readonly STUB_API_PATH=/v1/
readonly STUB_LOG_NAME=stub.log

command -v terraform >/dev/null 2>&1 || {
  echo "ERROR: terraform is required to check the import walk." >&2
  exit 1
}
command -v python3 >/dev/null 2>&1 || {
  echo "ERROR: python3 is required for the Google API stub the import walk reads from." >&2
  exit 1
}

work=$(mktemp -d)
stub_pid=""

cd "$COMPOSITION"

# lifecycle.sh's `set -euo pipefail` and `cd` to its own directory come along
# with the source; the composition directory is that directory.
# shellcheck disable=SC1090,SC1091
KUBE_AGENTS_SOURCE_ONLY=true source "./$LIFECYCLE"

# shellcheck disable=SC2329 # invoked by the EXIT trap below
cleanup() {
  drop_override
  if [[ -n "$stub_pid" ]]; then kill "$stub_pid" 2>/dev/null || true; fi
  rm -rf "$work"
}

# The two Google endpoints the walk's reads call, answering every project with
# the same number. Anything else is a 404 and a line in the stub's log, which a
# failure prints.
python3 -I -c '
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

host, port_file, number = sys.argv[1], sys.argv[2], sys.argv[3]

class Stub(BaseHTTPRequestHandler):
    def do_GET(self):
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) == 4 and parts[1] == "projects" and parts[3] == "billingInfo":
            body = {"name": "projects/%s/billingInfo" % parts[2], "projectId": parts[2], "billingEnabled": False}
        elif len(parts) == 3 and parts[1] == "projects":
            body = {"projectId": parts[2], "name": parts[2], "projectNumber": number, "lifecycleState": "ACTIVE"}
        else:
            sys.stderr.write("unanswered: GET %s\n" % self.path)
            self.send_error(404)
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass

server = HTTPServer((host, 0), Stub)
with open(port_file, "w") as f:
    f.write(str(server.server_address[1]))
server.serve_forever()
' "$STUB_HOST" "$work/$STUB_PORT_FILE_NAME" "$STUB_PROJECT_NUMBER" 2>"$work/$STUB_LOG_NAME" &
stub_pid=$!

with_override
trap cleanup EXIT

for _ in $(seq "$STUB_START_ATTEMPTS"); do
  [[ -s "$work/$STUB_PORT_FILE_NAME" ]] && break
  sleep "$STUB_START_INTERVAL_SECONDS"
done
if [[ ! -s "$work/$STUB_PORT_FILE_NAME" ]]; then
  echo "ERROR: the Google API stub did not start." >&2
  cat "$work/$STUB_LOG_NAME" >&2
  exit 1
fi
stub_endpoint="http://$STUB_HOST:$(cat "$work/$STUB_PORT_FILE_NAME")$STUB_API_PATH"

# The provider prefers an access token to every other credential, so the
# runner's own credentials, if any, are never used.
export GOOGLE_OAUTH_ACCESS_TOKEN=$PLACEHOLDER_ACCESS_TOKEN
export GOOGLE_RESOURCE_MANAGER_CUSTOM_ENDPOINT=$stub_endpoint
export GOOGLE_CLOUD_BILLING_CUSTOM_ENDPOINT=$stub_endpoint

common_vars=(
  -var="project_id=$PLACEHOLDER_PROJECT"
  -var="cluster_name=$PLACEHOLDER_CLUSTER"
  -var="location=$PLACEHOLDER_LOCATION"
  -var="api_server_key=$PLACEHOLDER_API_SERVER_KEY"
  -var=enable_drift_pubsub=true
  -var=enable_google_chat=true
)
case_names=(no-scope source-project-and-cross-project-chat)
case_vars=(
  ""
  "-var=scope={projects=[\"$PLACEHOLDER_SOURCE_PROJECT\"]} -var=chat_project_id=$PLACEHOLDER_CHAT_PROJECT"
)

# -backend=false and a no-op when validate.yml's own init has already run, as
# in check-tfvar-console.sh; -state keeps the imported state out of the tree.
terraform init -backend=false -input=false >/dev/null

status=0
for i in "${!case_names[@]}"; do
  name=${case_names[$i]}
  # shellcheck disable=SC2206 # the case's -var flags, split on spaces by design
  extra=(${case_vars[$i]})
  if output=$(terraform import -input=false -no-color -lock=false \
    -state="$work/$name.tfstate" "${common_vars[@]}" ${extra[@]+"${extra[@]}"} \
    "$IMPORT_ADDRESS" "$IMPORT_ID" 2>&1); then
    echo "import walk ($name): ok"
    continue
  fi
  status=1
  echo "ERROR: import walk ($name): terraform import failed; lifecycle.sh's resource adoption would fail the same way." >&2
  errors=$(awk '/Error/ { found = 1 } found' <<<"$output")
  printf '%s\n' "${errors:-$output}" >&2
  if [[ -s "$work/$STUB_LOG_NAME" ]]; then
    echo "The Google API stub left these requests unanswered:" >&2
    cat "$work/$STUB_LOG_NAME" >&2
  fi
done
exit "$status"
