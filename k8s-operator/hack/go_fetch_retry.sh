#!/bin/sh
# Runs a Go command that fetches modules (`go mod download`, `go get`) and runs
# it again when it failed on a transient error from Google's Go module services:
# proxy.golang.org or sum.golang.org answering `stream error: stream ID N;
# INTERNAL_ERROR; received from peer` (#9932). Image builds failed on it several
# times a day, past their job's own retry, at steps that changed nothing.
#
# It retries up to GO_FETCH_RETRIES times (default 3), the Nth after N times
# GO_FETCH_BACKOFF_SECONDS (default 15). Any other failure, and one past the
# budget, exits with the command's own status. It changes nothing about
# verification: GOSUMDB, GOPROXY and the sums are whatever the caller set, and
# the module cache keeps what an earlier attempt verified.
#
# Only the successful attempt's stdout is printed, so a caller that captures it
# (`MODULE_SUM="$(go-fetch-retry go mod download -json ...)"`) never reads two
# attempts' output run together. Each attempt's stderr is printed after it ends,
# so a long fetch logs nothing until it returns. Both streams are searched for
# the error: `go mod download -json` reports a module's error in the JSON on
# stdout, not on stderr. A failure that also carries the error for another
# module is retried too, and still fails with its own status after the budget.
#
# Image builds install it as /usr/local/bin/go-fetch-retry. k8s-operator/Dockerfile
# builds from k8s-operator/, so it has a copy at k8s-operator/hack/go_fetch_retry.sh,
# which tests/test_go_fetch_retry.py holds identical to this file.
#
# Usage: go_fetch_retry.sh <command...>
set -u

# The error the retry is for, as the Go command reports it.
TRANSIENT_PATTERN='stream error: stream ID [0-9]+; INTERNAL_ERROR'
max_retries="${GO_FETCH_RETRIES:-3}"
backoff="${GO_FETCH_BACKOFF_SECONDS:-15}"

if [ "$#" -eq 0 ]; then
  echo "usage: $0 <command...>" >&2
  exit 2
fi

out="$(mktemp)" || exit 1
err="$(mktemp)" || { rm -f "$out"; exit 1; }
trap 'rm -f "$out" "$err"' EXIT

retries=0
while :; do
  status=0
  "$@" >"$out" 2>"$err" || status=$?
  cat "$err" >&2
  if [ "$status" -eq 0 ]; then
    cat "$out"
    exit 0
  fi
  if [ "$retries" -ge "$max_retries" ] || ! grep -Eq "$TRANSIENT_PATTERN" "$out" "$err"; then
    cat "$out"
    exit "$status"
  fi
  retries=$((retries + 1))
  wait_seconds=$((backoff * retries))
  echo "go-fetch-retry: a transient Go module service error (#9932); running it again (retry ${retries} of ${max_retries}) in ${wait_seconds}s: $*" >&2
  sleep "$wait_seconds"
done
