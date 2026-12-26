#!/usr/bin/env bash
# Runs a cosign command, and runs it again when it failed on a transient
# Sigstore error: at most 3 attempts in all, waiting 15 s and then 30 s.
# docker-publish-ghcr.yml and docker-publish-gcp.yml sign every image through
# it, and the release scripts in scripts/release/ sign through it too, by way
# of cosign_with_retry in scripts/release/common.sh.
#
# cosign retries a failed transparency log upload once on its own, then gives
# up. Main's publish failed that way on 2026-12-11 (Rekor answered 500) and
# 2026-12-12 (an HTML 502 page from Rekor), and the images after the failed one
# were never signed.
#
# Only cosign's own error lines are read, with every image reference among the
# wrapped command's arguments, and any bracketed one (a bracketed span holding
# a / or @), taken out first, so an image name can't decide it. A retry needs
# a transient shape on them: an HTTP 5xx (also bracketed, [502]), a reset
# connection, a timeout, an unexpected EOF, an HTML or other non-JSON body, or
# cosign's HTTP client giving up after its own retries (it retries only a 5xx,
# a 429 or a connection error). A 501 is not transient and is not retried, and
# neither is a 429: the 4xx check below refuses it first. An error line naming
# authentication, permission, a 4xx status or verification is never retried,
# even with a transient shape next to it, and neither is any failure matching
# neither list. Those exit at once with cosign's own status, as does the third
# failure. Each retry is a workflow warning naming the attempt and the reason,
# so a run that needed one shows it in the run summary.
#
# A retry runs the whole command again. If the first attempt wrote its
# transparency log entry and then failed (a 5xx sent after the write, or the
# signature push to the registry failing), the retry writes a second entry for
# the same digest, and the image can carry two signatures. Either verifies;
# nothing reads the count.
#
# Usage: .github/scripts/cosign_retry.sh cosign <arguments...>
set -euo pipefail

readonly MAX_ATTEMPTS=3
# The first wait; each later one doubles it. Tests set it to 0.
readonly BASE_DELAY_SECONDS="${COSIGN_RETRY_BASE_DELAY_SECONDS:-15}"

# cosign's error lines: "Error: ..." and "error during command execution: ...".
readonly ERROR_LINE_PATTERN='^(Error: |error during command execution: )'
# Never retried. Checked first, so a 401 or 403 sent as an HTML page stays
# refused. OIDC and token cover keyless signing's identity token too: a 5xx or
# timeout fetching it from GitHub is deliberately not retried, so a no-retry
# on "getting OIDC token: ... 503" is this choice, not a missed shape.
readonly PERMANENT_PATTERN='status (code )?4[0-9][0-9]|\[4[0-9][0-9]\]|UNAUTHORIZED|DENIED|[Uu]nauthori[sz]ed|[Ff]orbidden|[Pp]ermission|[Aa]uthenticat|[Vv]erif|OIDC|oidc|[Tt]oken'
readonly TRANSIENT_PATTERN='status (code )?5(0[02-9]|[1-9][0-9])|\[5(0[02-9]|[1-9][0-9])\]|5(0[02-9]|[1-9][0-9]) (Internal Server Error|Server Error|Bad Gateway|Service Unavailable|Gateway Timeout)|connection reset|i/o timeout|TLS handshake timeout|context deadline exceeded|Client\.Timeout|unexpected EOF|<html|<!DOCTYPE|invalid character .<. looking for beginning of value'
# cosign's HTTP client giving up on its own retries, which only a transient
# error earns. Read after the shapes above, so the reason names the status when
# the line has one, and only when the line names no status: one the shapes
# above didn't take (a 501) is not retried for it.
readonly GAVE_UP_PATTERN='giving up after [0-9]+ attempt\(s\)'

if [[ $# -lt 1 || "$1" != "cosign" ]]; then
  echo "usage: $0 cosign <arguments...>" >&2
  exit 2
fi

# transient_reason prints the transient shape that earns a retry, or nothing.
transient_reason() {
  local output_file=$1
  shift
  local errors arg
  errors=$(grep -E "$ERROR_LINE_PATTERN" "$output_file" || true)
  [[ -n "$errors" ]] || return 0
  errors=$(sed -E 's/\[[^]]*[/@][^]]*\]//g' <<<"$errors")
  for arg in "$@"; do
    if [[ "$arg" == */* ]]; then
      errors=${errors//"$arg"/}
    fi
  done
  if grep -qE "$PERMANENT_PATTERN" <<<"$errors"; then
    return 0
  fi
  local reason
  reason=$(grep -oE "$TRANSIENT_PATTERN" <<<"$errors" | head -n 1 || true)
  if [[ -z "$reason" ]] && ! grep -qE 'status (code )?[0-9]{3}' <<<"$errors"; then
    reason=$(grep -oE "$GAVE_UP_PATTERN" <<<"$errors" | head -n 1 || true)
  fi
  printf '%s' "$reason"
}

output_file=$(mktemp)
trap 'rm -f "$output_file"' EXIT

attempt=1
while true; do
  set +e
  "$@" 2>&1 | tee "$output_file"
  status=${PIPESTATUS[0]}
  set -e
  if [[ $status -eq 0 ]]; then
    exit 0
  fi
  if [[ $attempt -ge $MAX_ATTEMPTS ]]; then
    exit "$status"
  fi
  reason=$(transient_reason "$output_file" "$@")
  if [[ -z "$reason" ]]; then
    exit "$status"
  fi
  delay=$((BASE_DELAY_SECONDS * (1 << (attempt - 1))))
  echo "::warning title=cosign retried::attempt ${attempt} of ${MAX_ATTEMPTS} failed on a transient Sigstore error (${reason}); retrying in ${delay}s"
  sleep "$delay"
  attempt=$((attempt + 1))
done
