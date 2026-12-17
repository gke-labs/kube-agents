#!/usr/bin/env bash
# Runs `gcloud builds submit` with the given arguments, and submits it again
# when the build died on BuildKit's "flightcontrol: exceeded retry timeout"
# (#3911) or a registry "429 Too Many Requests" (#7033, #7666).
# docker-publish-gcp.yml runs every image build through it.
#
# Those errors are Cloud Build's builder giving up or a registry rate limit,
# not the Dockerfile: the same commit builds on a second submit. Main's publish
# failed on it for 7 of 9 pushes on 2026-11-23 under a busy push rate, against
# 13 of 13 green the night before, and nothing retried, so those commits' images
# were never published.
#
# Each error has its own budget. flightcontrol earns up to three resubmits, the
# Nth after N times FLIGHTCONTROL_BACKOFF_SECONDS: one immediate resubmit was not
# enough, since on 2026-12-15 and 2026-12-17 a publish died on it twice in a row,
# as the smoke had on 12-14 (hack/ci-deploy.sh, #9714, which this mirrors). A
# rate limit earns one resubmit, after RATE_LIMIT_BACKOFF_SECONDS. Only an
# error line carrying those strings earns a resubmit. Any other failure, and a
# failure past its budget, exits with gcloud's status, so a build that is really
# broken still fails the job. Each resubmit is announced as a workflow warning,
# so a run that needed it is visible in the run summary, not only in the log.
# Three flightcontrol deaths add about six minutes of waiting to the step, eight
# with a rate limit as well.
#
# main's publish runs go one at a time, the newest waiting run winning (the
# workflow's concurrency group), so a retry delays the next run rather than
# racing it. The workflow's `latest` job moves the other images' `:latest` to
# the head of main, one job at a time (#8791). Images are also tagged by commit
# SHA, and nothing pulls these by SHA but this workflow; the smoke reads
# `:latest` and `:buildcache` only as a build cache.
#
# Usage: .github/scripts/cloud_build_submit.sh <gcloud builds submit arguments...>
set -euo pipefail

# The BuildKit message the retry is for, matched only on an error line (the
# 429's shape, as hack/ci-deploy.sh's BUILD_FLIGHTCONTROL_PATTERN), so a log that
# merely quotes the phrase earns nothing.
readonly FLIGHTCONTROL_ERROR="flightcontrol: exceeded retry timeout"
readonly FLIGHTCONTROL_PATTERN="ERROR:.*${FLIGHTCONTROL_ERROR}"
readonly FLIGHTCONTROL_MAX_RESUBMITS=3
readonly FLIGHTCONTROL_BACKOFF_SECONDS="${CI_BUILD_FLIGHTCONTROL_BACKOFF_SECONDS:-60}"
# A base-image pull that a registry answered with "429 Too Many Requests" is a
# rate limit, not the source (#7033, #7666): it earns one resubmit, after a
# pause so the second build does not meet the same limit.
# Matched only on an error line so informational output earlier in the build
# (e.g. Dockerfile test steps verifying 429 error messages) is not mistaken for a
# registry failure (#7666).
readonly RATE_LIMIT_PATTERN='ERROR:.*429 Too Many Requests'
readonly RATE_LIMIT_BACKOFF_SECONDS="${CI_BUILD_RATE_LIMIT_BACKOFF_SECONDS:-120}"
readonly RATE_LIMIT_MAX_RESUBMITS=1
# Exit status for a call with no arguments.
readonly USAGE_EXIT=2

if [[ $# -eq 0 ]]; then
  echo "usage: $0 <gcloud builds submit arguments...>" >&2
  exit "${USAGE_EXIT}"
fi

build_log="$(mktemp)"
trap 'rm -f "${build_log}"' EXIT

flightcontrol_resubmits=0
rate_limit_resubmits=0
while true; do
  status=0
  # The log still streams to the job; the copy is only read for the error.
  gcloud builds submit "$@" 2>&1 | tee "${build_log}" || status=$?
  if [[ "${status}" -eq 0 ]]; then
    exit 0
  fi
  # The 429 is asked first: a log carrying both lines (a rate-limited pull
  # that BuildKit then reports as flightcontrol) spends the rate limit's budget
  # and gets its backoff. Once that budget is spent, such a log falls through
  # to flightcontrol's, as hack/ci-deploy.sh's smoke retry does.
  if [[ "${rate_limit_resubmits}" -lt "${RATE_LIMIT_MAX_RESUBMITS}" ]] && grep -qE "${RATE_LIMIT_PATTERN}" "${build_log}"; then
    rate_limit_resubmits=$((rate_limit_resubmits + 1))
    echo "::warning title=Cloud Build retried (#7033)::gcloud builds submit died on a registry '429 Too Many Requests' (#7033) (resubmit ${rate_limit_resubmits} of ${RATE_LIMIT_MAX_RESUBMITS}); submitting it again in ${RATE_LIMIT_BACKOFF_SECONDS}s."
    sleep "${RATE_LIMIT_BACKOFF_SECONDS}"
    continue
  fi
  if [[ "${flightcontrol_resubmits}" -lt "${FLIGHTCONTROL_MAX_RESUBMITS}" ]] && grep -qE "${FLIGHTCONTROL_PATTERN}" "${build_log}"; then
    flightcontrol_resubmits=$((flightcontrol_resubmits + 1))
    wait_seconds=$((FLIGHTCONTROL_BACKOFF_SECONDS * flightcontrol_resubmits))
    echo "::warning title=Cloud Build retried (#3911)::gcloud builds submit died on '${FLIGHTCONTROL_ERROR}' (resubmit ${flightcontrol_resubmits} of ${FLIGHTCONTROL_MAX_RESUBMITS}); submitting it again in ${wait_seconds}s."
    sleep "${wait_seconds}"
    continue
  fi
  exit "${status}"
done
