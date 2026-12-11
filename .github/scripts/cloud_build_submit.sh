#!/usr/bin/env bash
# Runs `gcloud builds submit` with the given arguments, and submits it once
# more when the build died on BuildKit's "flightcontrol: exceeded retry
# timeout" (#3911) or a registry "429 Too Many Requests" (#7033, #7666).
# docker-publish-gcp.yml runs every image build through it.
#
# Those errors are Cloud Build's builder giving up or a registry rate limit,
# not the Dockerfile: the same commit builds on a second submit. Main's publish
# failed on it for 7 of 9 pushes on 2026-11-23 under a busy push rate, against
# 13 of 13 green the night before, and nothing retried, so those commits' images
# were never published.
#
# Only those exact strings earn the retry, and only one. Any other failure, and
# a second failure, exits with gcloud's status, so a build that is really broken
# still fails the job. The retry is announced as a workflow warning, so a run
# that needed it is visible in the run summary, not only in the log. A rate limit
# failure waits RATE_LIMIT_BACKOFF_SECONDS before resubmitting.
#
# A retry widens a race that already exists: the builds in main's publish runs
# are not serialised, since a run takes about as long as the time between
# merges, so a retried older commit can land the `:latest` and `:buildcache`
# its Cloud Build config pushes after a newer commit's. The workflow's
# `latest` job moves the other images' `:latest` to the head of main, one job
# at a time (#8791). Images are also
# tagged by commit SHA, and nothing pulls these by SHA but this workflow; the
# smoke reads `:latest` and `:buildcache` only as a build cache.
#
# Usage: .github/scripts/cloud_build_submit.sh <gcloud builds submit arguments...>
set -euo pipefail

# The BuildKit message the retry is for. Matched as a fixed string.
readonly FLIGHTCONTROL_ERROR="flightcontrol: exceeded retry timeout"
# A base-image pull that a registry answered with "429 Too Many Requests" is a
# rate limit, not the source (#7033, #7666): it earns the same one resubmit,
# after a pause so the second build does not meet the same limit.
# Matched only on an error line so informational output earlier in the build
# (e.g. Dockerfile test steps verifying 429 error messages) is not mistaken for a
# registry failure (#7666).
readonly RATE_LIMIT_PATTERN='ERROR:.*429 Too Many Requests'
readonly RATE_LIMIT_BACKOFF_SECONDS="${CI_BUILD_RATE_LIMIT_BACKOFF_SECONDS:-120}"
# Submits allowed in total: the first, plus one retry.
readonly MAX_ATTEMPTS=2
# Exit status for a call with no arguments.
readonly USAGE_EXIT=2

if [[ $# -eq 0 ]]; then
  echo "usage: $0 <gcloud builds submit arguments...>" >&2
  exit "${USAGE_EXIT}"
fi

build_log="$(mktemp)"
trap 'rm -f "${build_log}"' EXIT

attempt=1
while true; do
  status=0
  # The log still streams to the job; the copy is only read for the error.
  gcloud builds submit "$@" 2>&1 | tee "${build_log}" || status=$?
  if [[ "${status}" -eq 0 ]]; then
    exit 0
  fi
  if [[ "${attempt}" -ge "${MAX_ATTEMPTS}" ]]; then
    exit "${status}"
  fi
  # The 429 is asked first: a log carrying both lines (a rate-limited pull
  # that BuildKit then reports as flightcontrol) gets the backoff.
  if grep -qE "${RATE_LIMIT_PATTERN}" "${build_log}"; then
    echo "::warning title=Cloud Build retried (#7033)::gcloud builds submit died on a registry '429 Too Many Requests' (#7033) (attempt ${attempt} of ${MAX_ATTEMPTS}); submitting it again in ${RATE_LIMIT_BACKOFF_SECONDS}s."
    sleep "${RATE_LIMIT_BACKOFF_SECONDS}"
    attempt=$((attempt + 1))
    continue
  fi
  if grep -qF "${FLIGHTCONTROL_ERROR}" "${build_log}"; then
    echo "::warning title=Cloud Build retried (#3911)::gcloud builds submit died on '${FLIGHTCONTROL_ERROR}' (attempt ${attempt} of ${MAX_ATTEMPTS}); submitting it again."
    attempt=$((attempt + 1))
    continue
  fi
  exit "${status}"
done
