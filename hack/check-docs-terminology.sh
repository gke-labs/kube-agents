#!/usr/bin/env bash
# ==============================================================================
# 🔍 Documentation terminology guard
# ==============================================================================
# Fails when documentation uses an identifier that does not match the source of
# truth. These are not style preferences: every rule below corresponds to a
# real defect that shipped, where a reader copy-pasting from the docs would
# have got a name that does not resolve.
#
# Portable to bash 3.2 (macOS) as well as CI. Deliberately fails loudly rather
# than skipping checks it cannot run.
# ==============================================================================

set -uo pipefail

readonly FORBIDDEN_OKF_NAME_PATTERN='Operational Knowledge Framework'
readonly FORBIDDEN_OKF_NAME_REASON='Wrong OKF expansion. The published specification is Open Knowledge Format (https://github.com/GoogleCloudPlatform/open-knowledge-format).'

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1

FAILED=0

# Documentation this guard inspects. The guard itself is excluded, since it
# necessarily contains the strings it forbids.
FILE_LIST=$(mktemp)
GREP_ERR=$(mktemp)
GREP_FAILURES=$(mktemp)
trap 'rm -f "$FILE_LIST" "$GREP_ERR" "$GREP_FAILURES"' EXIT

git ls-files '*.md' '*.mdx' \
  | grep -v '^docs/site/node_modules/' \
  | grep -v '^hack/check-docs-terminology.sh$' \
  > "$FILE_LIST"

# The test seam. DOCS_TERMINOLOGY_EXTRA_FILES names a file whose lines are more
# paths to scan, appended to the tracked set rather than replacing it, so the
# copy floors below still see the real documents that satisfy them.
# tests/test_docs_terminology_guard.py hands the guard a path built to fail
# one check and reads the verdict; nothing else sets it.
if [ -n "${DOCS_TERMINOLOGY_EXTRA_FILES:-}" ]; then
  if [ ! -r "$DOCS_TERMINOLOGY_EXTRA_FILES" ]; then
    echo "ERROR: DOCS_TERMINOLOGY_EXTRA_FILES=${DOCS_TERMINOLOGY_EXTRA_FILES} is not readable; the guard cannot run." >&2
    exit 1
  fi
  cat "$DOCS_TERMINOLOGY_EXTRA_FILES" >> "$FILE_LIST"
fi

FILE_COUNT=$(wc -l < "$FILE_LIST" | tr -d ' ')
if [ "$FILE_COUNT" -eq 0 ]; then
  echo "ERROR: no documentation files found - the guard cannot run." >&2
  exit 1
fi

echo "Checking terminology across ${FILE_COUNT} documentation files..."

# search <extended-regex> -> prints "path:line:text" matches, empty if none.
#
# "No matches" and "grep would not run" are different answers and used to be
# reported the same way. A pattern grep refuses to compile, or a file it cannot
# read, is a check that did not happen; folded into an empty result by
# `2>/dev/null || true` it becomes a check that passed, which is the one failure
# mode a guard must not have. The exit status cannot tell them apart -- xargs
# reports the same code whether grep found nothing or rejected the pattern -- so
# the discriminator is stderr, recorded here and reported at the end so every
# broken pattern is named rather than only the first.
search() {
  local out
  : > "$GREP_ERR"
  out=$(tr '\n' '\0' < "$FILE_LIST" | xargs -0 grep -nEI -H "$1" 2>"$GREP_ERR")
  if [ -s "$GREP_ERR" ]; then
    printf 'pattern: %s\n' "$1" >> "$GREP_FAILURES"
    sed 's/^/  /' "$GREP_ERR" >> "$GREP_FAILURES"
    return 2
  fi
  printf '%s' "$out"
}

# forbid <extended-regex> <explanation>
forbid() {
  local hits
  hits=$(search "$1")
  if [ -n "$hits" ]; then
    echo "::error::$2"
    printf '%s\n\n' "$hits" | sed 's/^/    /'
    FAILED=1
  fi
}

# --- Identity names -------------------------------------------------------
# Ground truth: install.defaults.env for the GCP service accounts and the
# namespace, scripts/installer/common.sh for the Kubernetes service accounts.
forbid 'kubeagents-platform-agent-gsa' \
  "Wrong GCP service account name. install.defaults.env sets DEFAULT_PLATFORM_AGENT_GSA_NAME=kubeagents-platform-gsa."

forbid 'platform-agent-ksa' \
  "Wrong Kubernetes service account name. common.sh sets PLATFORM_AGENT_KSA_NAME=kubeagents-platform-agent (no -ksa suffix)."

# --- Eval results tied to a third-party model ------------------------------
# The evidence store keys each case's record by the agent model (<model>-kubeagents-mcp).
# A third-party model's key in a document is a pass count or timing attributed to that
# model in public; the records cite the date of the model change instead
# (docs/eval-gate-roster.md). Product docs that list a model as a BYOM option name the
# bare model, never the key, so this matches results only.
forbid 'claude-[a-z0-9.-]*-kubeagents(-mcp)?' \
  "An eval evidence-store key names a third-party model in public documentation. Cite the date of the model change instead (docs/eval-gate-roster.md does)."

# --- Namespace ------------------------------------------------------------
forbid 'platform-agent-system' \
  "Stale namespace. install.defaults.env sets DEFAULT_NAMESPACE=kubeagents-system."

# --- Open Knowledge Format (OKF) ------------------------------------------
# Ground truth: https://github.com/GoogleCloudPlatform/open-knowledge-format
# (linked from docs/architecture/06-api-and-data-contracts.md §5).
forbid "$FORBIDDEN_OKF_NAME_PATTERN" "$FORBIDDEN_OKF_NAME_REASON"

# --- GKE host-discovery label -------------------------------------------
# Ground truth: scripts/installer/common.sh. The Terraform full-install
# composition must mirror the stable key because it cannot source Bash.
HOST_LABEL=$(awk -F'"' '/^KUBE_AGENTS_HOST_LABEL=/{print $2; exit}' scripts/installer/common.sh)
if [ -z "$HOST_LABEL" ]; then
  echo "ERROR: could not read KUBE_AGENTS_HOST_LABEL from scripts/installer/common.sh." >&2
  exit 1
fi

WRONG_HOST_LABEL=$(search 'kube-?agents-host=true' | grep -vF "${HOST_LABEL}=true" || true)
if [ -n "$WRONG_HOST_LABEL" ]; then
  echo "::error::Documented host-discovery label does not match KUBE_AGENTS_HOST_LABEL=${HOST_LABEL}."
  printf '%s\n\n' "$WRONG_HOST_LABEL" | sed 's/^/    /'
  FAILED=1
fi

if ! grep -qE "\"${HOST_LABEL}\"[[:space:]]*=[[:space:]]*\"true\"" terraform/examples/full-install/main.tf; then
  echo "::error::Terraform full-install composition does not apply ${HOST_LABEL}=true."
  FAILED=1
fi

# --- Go toolchain ---------------------------------------------------------
# Two ground truths, because two different things in this repository need Go
# and they need different versions:
#   k8s-operator/go.mod                 — the toolchain that builds the operator
#   scripts/installer/min_versions.sh   — the toolchain install.sh needs to build
#                                         the Minty CLI for the KMS key import
#
# One rule for both cannot be right, and this check used to have one. A single
# ground truth forces the operator's number onto every sentence about the key
# import, because any other number there reads as stale — so the prose either
# states a version the import does not need, or dodges the guard by not
# writing one. Widening the window to {0,60} sharpened the check for the
# operator and, in the same stroke, pulled the import's sentences into its
# reach, which is what made telling the two apart unavoidable.
GO_MOD_VERSION=$(awk '/^go /{print $2; exit}' k8s-operator/go.mod)
if [ -z "$GO_MOD_VERSION" ]; then
  echo "ERROR: could not read the go directive from k8s-operator/go.mod." >&2
  exit 1
fi
GO_MINOR=$(printf '%s' "$GO_MOD_VERSION" | cut -d. -f1,2)   # 1.25.8 -> 1.25

MINTY_GO_MINOR=$(awk -F'"' '/^MIN_GO_VERSION=/{print $2; exit}' scripts/installer/min_versions.sh)
if [ -z "$MINTY_GO_MINOR" ]; then
  echo "ERROR: could not read MIN_GO_VERSION from scripts/installer/min_versions.sh." >&2
  exit 1
fi

# {0,60} rather than {0,20}: at 20 this reached only "Go 1.N+." in the operator
# development guide. INSTALL.md states it inside a padded table cell and
# k8s-operator/README.md behind a ~38-character markdown link, so both sat
# outside the window and a stale version in either passed the check.
#
# `[Gg]o`, because the token minter guide writes the requirement lowercase —
# "`go` 1.21+", the way you type the binary rather than the way you name the
# language. A case-sensitive `Go` read straight past that line, which is how
# the canonical page kept a stale version through three rounds of correcting
# the pages that defer to it. The word boundaries keep Django and mongo out;
# without them, case-insensitivity would match any word ending in "go" that
# happens to precede a version number.
GO_MENTIONS=$(search '\b[Gg]o\b[^0-9]{0,60}1\.[0-9]+\+')

# Which number a sentence owes is decided by whether it is about the key
# import. Naming the Minty CLI is the clearest signal, but the install skill
# stated the requirement as "only needed if performing automated `.pem` import
# during install" and named no tool, so it read as an operator sentence and
# kept the operator's number for a path that never builds the operator. The
# subject matter has to be the test, not the brand name.
#
# A single line can owe both: INSTALL.md's prerequisites table states one Go
# requirement for building the operator and, in the same cell, for importing
# the key. So the rule is a set rather than one expected string — a line about
# the import must carry Minty's number and may carry the operator's; any other
# line must carry the operator's and nothing else. Checking only "does it
# contain the required number" would let the second number on a shared line go
# stale unseen, which is the hole splitting this check would otherwise open.
MINTY_SUBJECT='minty|token[ -]minter|\.pem|private key'

WRONG_GO=""
while IFS= read -r HIT; do
  [ -n "$HIT" ] || continue

  # `search` emits `path:line:text`. Classify and version-check the text alone:
  # the path is not prose and must not vote. It did — every path component is
  # part of the string, and `docs/…/deploy/token-minter.md` contains
  # "token-minter", so every Go sentence in the one file most likely to discuss
  # both toolchains was pre-classified as the import's, whatever it said. An
  # operator sentence there was failed for "does not state 1.21+".
  HIT_TEXT=${HIT#*:}        # drop path:
  HIT_TEXT=${HIT_TEXT#*:}   # drop line:

  if printf '%s\n' "$HIT_TEXT" | grep -qiE "$MINTY_SUBJECT"; then
    REQUIRED="${MINTY_GO_MINOR}+"
    ALLOWED="^(${GO_MINOR}|${MINTY_GO_MINOR})\+$"
    OWED="the Minty CLI import needs MIN_GO_VERSION=${MINTY_GO_MINOR} (scripts/installer/min_versions.sh)"
  else
    REQUIRED="${GO_MINOR}+"
    ALLOWED="^${GO_MINOR}\+$"
    OWED="building the operator needs go ${GO_MOD_VERSION} (k8s-operator/go.mod)"
  fi

  REASON=""
  if ! printf '%s\n' "$HIT_TEXT" | grep -qF "$REQUIRED"; then
    REASON="does not state ${REQUIRED} — ${OWED}"
  else
    STRAY=$(printf '%s\n' "$HIT_TEXT" | grep -oE '1\.[0-9]+\+' | grep -Ev "$ALLOWED" | sort -u | tr '\n' ' ')
    if [ -n "$STRAY" ]; then
      REASON="also states ${STRAY}which matches no Go requirement in this repository"
    fi
  fi

  if [ -n "$REASON" ]; then
    WRONG_GO="${WRONG_GO}${HIT}
  -> ${REASON}
"
  fi
done <<< "$GO_MENTIONS"

if [ -n "$WRONG_GO" ]; then
  echo "::error::Documented Go version does not match its source of truth (operator: go ${GO_MOD_VERSION}; Minty CLI: ${MINTY_GO_MINOR}). A line counts as the Minty CLI's when it is about the private-key import."
  printf '%s\n' "$WRONG_GO" | sed 's/^/    /'
  FAILED=1
fi

# --- cert-manager version -------------------------------------------------
# Ground truth: the tag half of the images.json pin (tag@sha256:<digest>): the
# version is what a page quotes. Markdown pages quote the version back, one of them
# inside a copy-pasteable `kubectl apply` URL, and nothing else catches them. The
# regex below sees only lines that name cert-manager. The variables.tf default
# and the tfvars example are held to images.json by check 6 of
# hack/check-image-inventory.sh; the mirror_images.sh comment is not checked.
# Left unguarded, the next cert-manager bump would hand readers a manifest the
# install does not use.
CERT_MANAGER_VERSION=$(jq -r '.images[] | select(.name == "cert-manager-controller") | .tag | split("@")[0]' images.json)
if [ -z "$CERT_MANAGER_VERSION" ] || [ "$CERT_MANAGER_VERSION" = "null" ]; then
  echo "ERROR: no cert-manager-controller pin in images.json; the version guard cannot run." >&2
  exit 1
fi

# `v1.13.0+` is a floor — the oldest release the operator's webhook works
# against — not a claim about what provisioning installs, so the trailing `+`
# form is exempt. A line carrying both a floor and a pin is exempted too; that
# has not happened, and the alternative is a regex nobody can maintain.
WRONG_CERT_MANAGER=$(search 'cert-manager[^.]{0,40}v[0-9]+\.[0-9]+\.[0-9]+([^+]|$)' \
  | grep -Ev 'v[0-9]+\.[0-9]+\.[0-9]+\+' \
  | grep -vF "$CERT_MANAGER_VERSION" || true)
if [ -n "$WRONG_CERT_MANAGER" ]; then
  echo "::error::Documented cert-manager version does not match images.json (${CERT_MANAGER_VERSION})."
  printf '%s\n\n' "$WRONG_CERT_MANAGER" | sed 's/^/    /'
  FAILED=1
fi

# --- fleet-audit finding id pattern ---------------------------------------
# Ground truth: FINDING_ID_RE in the fleet-audit harness. Two documents quote
# this pattern back to the model — the skill's findings-document reference and
# the ledger design doc — and an
# id that does not match is rejected before anything is published. When the
# pattern was last relaxed, every copy silently went stale, so the docs told
# the model to generate ids the validator refused.
AUDIT_SCRIPT=agents/platform/skills/fleet-audit/scripts/audit_report.py
if [ ! -f "$AUDIT_SCRIPT" ]; then
  echo "ERROR: ${AUDIT_SCRIPT} not found; the finding-id guard cannot run." >&2
  exit 1
fi

# The source pattern, rewritten into the form prose should use: a non-capturing
# group reads as noise to a human, and `\Z` is a Python-ism whose only
# difference from `$` (not matching before a trailing newline) is precisely why
# the code uses it and precisely what prose does not need to say.
ID_PATTERN=$(awk -F"r\"" '/^FINDING_ID_RE = re\.compile\(/{print $2; exit}' "$AUDIT_SCRIPT" \
  | sed 's/)$//; s/"$//; s/(?:/(/g; s/\\Z/$/')
if [ -z "$ID_PATTERN" ]; then
  echo "ERROR: could not read FINDING_ID_RE from ${AUDIT_SCRIPT}." >&2
  exit 1
fi

# Any line quoting a finding-id-shaped character class must quote this exact
# pattern. Anchored on `[a-z0-9._-]`, which is specific enough not to collide
# with the unrelated slug rules elsewhere in the docs.
ID_HITS=$(search '\[a-z0-9\._-\]')
ID_SEARCH_OK=$?
WRONG_ID=$(printf '%s' "$ID_HITS" | grep -vF "$ID_PATTERN" || true)
if [ -n "$WRONG_ID" ]; then
  echo "::error::Documented finding-id pattern does not match FINDING_ID_RE in ${AUDIT_SCRIPT} (expected ${ID_PATTERN})."
  printf '%s\n\n' "$WRONG_ID" | sed 's/^/    /'
  FAILED=1
fi

# A guard that passes because every copy disappeared is not a passing guard --
# unless the search is what disappeared them, which is why the status is read.
# `cap_guard` above carries the long form of this note.
if [ "$ID_SEARCH_OK" -eq 0 ]; then
  ID_COPIES=$(printf '%s' "$ID_HITS" | grep -cF "$ID_PATTERN" || true)
  if [ "${ID_COPIES:-0}" -lt 1 ]; then
    echo "::error::No document quotes the finding-id pattern any more; either restore it or drop this guard."
    FAILED=1
  fi
fi

# --- fleet-audit rendering caps -------------------------------------------
# Ground truth: the module constants in the fleet-audit harness. Every one is
# hand-copied into the skill's reference files, the governance SOPs, the design doc, and the site
# so the model knows what the renderer will do to its output, and until now
# nothing checked a single copy. A stale cap is not cosmetic: it teaches the
# model to pad an excerpt the clipper then truncates mid-object, or to withhold
# findings against a budget that has moved.

# cap_value <CONSTANT> -> its integer literal, underscore separators removed
cap_value() {
  awk -v name="$1" '$1 == name && $2 == "=" { gsub(/_/, "", $3); print $3; exit }' \
    "$AUDIT_SCRIPT"
}

# group_digits 60000 -> 60,000. Prose uses both spellings; source uses neither.
group_digits() {
  printf '%s' "$1" | sed -e :a -e 's/\(.*[0-9]\)\([0-9]\{3\}\)/\1,\2/;ta'
}

# spellings <CONSTANT> -> alternation of every form documentation may use.
# Small values get their English word too, because the SOPs write "five per
# run" and "under sixteen characters"; without the word form, correcting a
# changed cap by hand would leave the guard permanently red.
WORDS="zero one two three four five six seven eight nine ten eleven twelve \
thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty"
spellings() {
  local value grouped word alt
  value=$(cap_value "$1")
  [ -n "$value" ] || return 1
  # The result is interpolated into an extended regex below, so anything that is
  # not a bare integer is a constant this function cannot spell -- and a stray
  # `(` or `+` from, say, `MAX_X = int(1e5)` would make grep reject the whole
  # pattern rather than say so. Refuse it here; the loop that calls this treats
  # a refusal as fatal.
  case "$value" in *[!0-9]*) return 1 ;; esac
  alt="$value"
  grouped=$(group_digits "$value")
  [ "$grouped" != "$value" ] && alt="${alt}|${grouped}"
  word=$(printf '%s' "$WORDS" | awk -v n="$value" '{ print (n < NF) ? $(n + 1) : "" }')
  [ -n "$word" ] && alt="${alt}|${word}"
  printf '(%s)' "$alt"
}

# cap_guard <probe> <good> <explanation> [<except>]
# The probe pins the number to the phrase that names it, so an unrelated figure
# elsewhere on the same line can neither satisfy nor trip the check. Anything
# the probe finds and the good pattern does not is a stale copy.
cap_guard() {
  local probe="$1" good="$2" why="$3" except="${4:-}" all hits copies probe_ok
  all=$(search "$probe")
  probe_ok=$?
  if [ -n "$all" ] && [ -n "$except" ]; then
    all=$(printf '%s\n' "$all" | grep -vE "$except" || true)
  fi
  hits=$(printf '%s' "$all" | grep -vE "$good" || true)
  if [ -n "$hits" ]; then
    echo "::error::$why"
    printf '%s\n\n' "$hits" | sed 's/^/    /'
    FAILED=1
  fi
  # A guard that passes because every copy disappeared is not a passing guard --
  # unless the search itself is what disappeared them. A broken pattern or an
  # unreadable file makes `search` return nothing for every probe, and every
  # cap guard below then announces that its cap is undocumented. Those
  # confident wrong diagnoses bury the one line that names the real cause, which
  # `search` has already recorded and the report at the end of this section
  # prints. Say nothing here and let that line be the answer.
  if [ "$probe_ok" -eq 0 ]; then
    copies=$(printf '%s' "$all" | grep -cE "$good" || true)
    if [ "${copies:-0}" -lt 1 ]; then
      echo "::error::No document states this cap any more; restore it or drop the guard. ($why)"
      FAILED=1
    fi
  fi
}

for CONSTANT in MAX_EXCERPT_LINES MAX_EXCERPT_CHARS MAX_COMMAND_CHARS \
  MAX_BODY_CHARS BODY_BUDGET MAX_SCOPE_ROWS AUTO_PROMOTION_CAP MIN_NA_REASON_CHARS \
  MIN_CHECK_COMMAND_CHARS; do
  if ! spellings "$CONSTANT" > /dev/null; then
    echo "ERROR: could not read ${CONSTANT} from ${AUDIT_SCRIPT} as an integer." >&2
    exit 1
  fi
done

# The excerpt clip is always written as a pair — "40 lines / 2,000 characters"
# — so one probe pins both halves; splitting them would let a line quote the
# right line count beside the wrong character count and pass twice. The second
# alternative is the skill's bolded phrasing, `**40 lines and** 2,000
# characters`: the closing `**` falls between "and" and the number, with no
# space before it. Spelling it `and \*\* ` instead matches nothing, which the
# copies floor cannot catch while the slash form still matches six files.
JOIN='( ?/ ?| and\*\* )'
cap_guard \
  "[0-9]+ lines${JOIN}[0-9,]+" \
  "$(spellings MAX_EXCERPT_LINES) lines${JOIN}$(spellings MAX_EXCERPT_CHARS)" \
  "Documented excerpt clip does not match MAX_EXCERPT_LINES/MAX_EXCERPT_CHARS in ${AUDIT_SCRIPT}."

cap_guard \
  'command to [0-9,]+' \
  "command to $(spellings MAX_COMMAND_CHARS)" \
  "Documented command clip does not match MAX_COMMAND_CHARS in ${AUDIT_SCRIPT}."

# GitHub's hard limit and the renderer's own budget share the "body at N"
# idiom, so each excludes the other's subject rather than accepting both
# numbers — a line that swapped them would otherwise read as correct.
cap_guard \
  'GitHub caps an? [a-z]* ?body at [0-9,]+' \
  "GitHub caps an? [a-z]* ?body at $(spellings MAX_BODY_CHARS)" \
  "Documented GitHub body limit does not match MAX_BODY_CHARS in ${AUDIT_SCRIPT}."

# `targets` is an ordinary English verb, so its arm requires a four-or-more
# digit figure — otherwise a future "the sweep targets 3 clusters" would be read
# as a stale copy of this cap. `body at` is specific enough to take any number.
cap_guard \
  'body at [0-9][0-9,]*|targets \*{0,2}[0-9]{1,3},?[0-9]{3}' \
  "(body at |targets \*{0,2})$(spellings BODY_BUDGET)" \
  "Documented body budget does not match BODY_BUDGET in ${AUDIT_SCRIPT}." \
  'GitHub caps an? '

cap_guard \
  'scope tables? (at|to) [0-9,]+ rows' \
  "scope tables? (at|to) $(spellings MAX_SCOPE_ROWS) rows" \
  "Documented scope-table cap does not match MAX_SCOPE_ROWS in ${AUDIT_SCRIPT}."

PROMOTION_TAIL='(per run|auto-promotions per run|PRs per)'
cap_guard \
  "([Aa]t most|[Cc]apped at) \*{0,2}[a-z0-9]+\*{0,2} ${PROMOTION_TAIL}" \
  "([Aa]t most|[Cc]apped at) \*{0,2}$(spellings AUTO_PROMOTION_CAP)\*{0,2} ${PROMOTION_TAIL}" \
  "Documented auto-promotion cap does not match AUTO_PROMOTION_CAP in ${AUDIT_SCRIPT}."

cap_guard \
  'reason under [a-z0-9]+ characters' \
  "reason under $(spellings MIN_NA_REASON_CHARS) characters" \
  "Documented not-applicable reason floor does not match MIN_NA_REASON_CHARS in ${AUDIT_SCRIPT}."

# The check-command floor. The six SOPs and the skill write it "anything under
# eight characters"; the ledger design writes it "shorter than eight
# characters". Both spellings are in the probe so the ledger is covered too, and
# the subject word keeps this distinct from the reason floor above, so the two
# cannot satisfy each other. This probe subsumes the bare "anything under" form,
# so the audit stream's narrower copy of the same guard is not carried alongside
# it — two guards on one cap would report every drift twice.
cap_guard \
  '(anything under|shorter than) [a-z0-9]+ characters' \
  "(anything under|shorter than) $(spellings MIN_CHECK_COMMAND_CHARS) characters" \
  "Documented check-command floor does not match MIN_CHECK_COMMAND_CHARS in ${AUDIT_SCRIPT}."

# `checks_run[].command` is published at MAX_COMMAND_CHARS, not MAX_CELL_CHARS:
# the appendix exists so a reader can re-run a command, and one clipped to an
# ellipsis cannot be re-run while still reading as though it could. Two guards
# here used to pin MAX_CELL_CHARS to that field instead, which taught the model
# a 120-character ceiling the renderer stopped enforcing. The allowance is
# quoted twice in the same breath — once as what the field gets, once as what
# `evidence.command` gets — so both spellings get a probe, because a document
# that corrected one and not the other would still teach a length the renderer
# disagrees with. MAX_CELL_CHARS itself is now an internal legibility clip on
# the remaining columns and is deliberately not documented anywhere; a guard on
# an undocumented cap can only be satisfied by inventing prose for it.
cap_guard \
  '[0-9,]+-character allowance' \
  "$(spellings MAX_COMMAND_CHARS)-character allowance" \
  "Documented checks_run command allowance does not match MAX_COMMAND_CHARS in ${AUDIT_SCRIPT}."

cap_guard \
  'allowed [0-9,]+ characters' \
  "allowed $(spellings MAX_COMMAND_CHARS) characters" \
  "Documented evidence.command allowance does not match MAX_COMMAND_CHARS in ${AUDIT_SCRIPT}."

# `evidence.command` is the roomy field, and the SOPs contrast it against the
# cell clip above. Anchored on "allowed", since "command to 2,000" already has
# its own guard and the two idioms must not satisfy each other.
cap_guard \
  'allowed [0-9,]+ characters' \
  "allowed $(spellings MAX_COMMAND_CHARS) characters" \
  "Documented evidence.command budget does not match MAX_COMMAND_CHARS in ${AUDIT_SCRIPT}."

# --- Checks that could not run --------------------------------------------
# Reported after the last `search` call so every broken pattern is named at
# once, and reported at all because a check that did not run is not a check that
# passed.
if [ -s "$GREP_FAILURES" ]; then
  echo "::error::A terminology check could not run: grep rejected a pattern, or could not read a file."
  sed 's/^/    /' "$GREP_FAILURES"
  FAILED=1
fi

# --- Result ---------------------------------------------------------------
if [ "$FAILED" -eq 0 ]; then
  echo "Terminology check passed."
else
  echo "Terminology check failed. Fix the identifiers above, or update this guard"
  echo "if the source of truth itself has changed."
fi

exit "$FAILED"
