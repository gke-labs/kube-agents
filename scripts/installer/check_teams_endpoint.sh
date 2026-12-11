#!/usr/bin/env bash
# ==============================================================================
# Microsoft Teams endpoint reachability check
# ==============================================================================
# Run from a machine outside the cluster, after the Teams receiver has a public
# HTTPS address and before that address is given to Microsoft. It asks three
# things of the address the way Microsoft's Bot Framework would meet it: the
# name resolves to a public address, the certificate there is one this machine
# accepts and is not about to end, and the events route is answered by the
# receiver itself (a2a/teamsinbound) and not by something in front of it. It
# reads no install state and no credential, sends no token, and makes no call
# to Microsoft.
set -e
# ASCII everywhere: a letter in the host name pattern means A to Z, whatever
# locale the caller has.
export LC_ALL=C

# The receiver's public route and what it answers to a POST with no bearer
# token: a2a/teamsinbound/server.go, EventsPath and challengeNoBearer. Keep
# these in step with that file.
readonly EVENTS_PATH="/api/v1/teams/events"
readonly RECEIVER_STATUS="401"
readonly RECEIVER_CHALLENGE='Bearer realm="teams-inbound"' # a WWW-Authenticate challenge, not a credential
readonly CHALLENGE_HEADER="www-authenticate"
readonly REDIRECT_HEADER="location"
# The body of the probe: a JSON object, as an activity is, carrying nothing.
readonly PROBE_BODY="{}"
readonly PROBE_CONTENT_TYPE="Content-Type: application/json"
# What the probe reports on stdout: the status on line 1, the address curl
# connected to on line 2, then the certificate chain as PEM. %{certs} needs
# curl 7.88.0; an older curl prints nothing for it, and so does any curl that
# refused the certificate, and the expiry check then reads the certificate
# with openssl instead.
readonly PROBE_WRITE_OUT='%{http_code}\n%{remote_ip}\n%{certs}'
readonly PROBE_STATUS_LINE="1"
readonly PROBE_ADDRESS_LINE="2"

# What the route is pointed at: the Service the operator renders for the
# receiver (<agent> is the PlatformAgent's name) and its one port.
readonly RECEIVER_SERVICE="<agent>-teams-inbound"
readonly RECEIVER_PORT="8100"

readonly HTTPS_PORT="443"
# Google Public DNS: an answer from it is an answer the internet gets, which a
# workstation's own resolver (split-horizon DNS, /etc/hosts) does not promise.
readonly PUBLIC_RESOLVER="8.8.8.8"
readonly DNS_TIMEOUT_SECONDS="5"
readonly DNS_TRIES="1"
readonly CONNECT_TIMEOUT_SECONDS="10"
readonly REQUEST_TIMEOUT_SECONDS="20"
# openssl s_client has no timeout of its own, so it is killed after this long.
# Overridable for one run, as the installer's Helm timeouts are.
readonly OPENSSL_TIMEOUT_VARIABLE="CHECK_TEAMS_OPENSSL_TIMEOUT_SECONDS"
readonly OPENSSL_TIMEOUT_SECONDS="${CHECK_TEAMS_OPENSSL_TIMEOUT_SECONDS:-20}"
readonly WATCHDOG_DRAIN_SECONDS="1"
readonly WHOLE_SECONDS_PATTERN='^[0-9]+$'
# A certificate this close to its end is reported before Teams goes quiet.
readonly CERT_MIN_DAYS_LEFT="14"
readonly SECONDS_PER_DAY="86400"

# curl's exit codes this script tells apart (man curl, EXIT CODES).
readonly CURL_EXIT_RESOLVE="6"
readonly CURL_EXIT_CONNECT="7"
readonly CURL_EXIT_TIMEOUT="28"
readonly CURL_EXIT_HANDSHAKE="35"
readonly CURL_EXIT_PEER_NAME="51"
readonly CURL_EXIT_PEER_CERT="60"
# curl's own words for the stage a timeout happened at (lib/connect.c,
# lib/vtls): matched to say the stage, and nothing is said when neither fits.
readonly CURL_SAID_CONNECT_TIMEOUT='Connection timed out|Failed to connect|Connection time-out'
readonly CURL_SAID_HANDSHAKE_TIMEOUT='SSL connection timeout|SSL/TLS connection timeout'
readonly CURL_ERROR_LINE='^curl: \([0-9]+\) '
# Keeps the system-resolver lookup off any proxy: a proxy resolves the name
# itself, and the question is what this machine's resolver says.
readonly CURL_NO_PROXY="*"

# The variables that put a proxy between curl and the address, and the ones
# that replace the trust store curl and openssl judge a certificate against.
readonly PROXY_VARIABLES="HTTPS_PROXY https_proxy ALL_PROXY all_proxy"
readonly TRUST_STORE_VARIABLES="CURL_CA_BUNDLE SSL_CERT_FILE SSL_CERT_DIR"

readonly IPV4_PATTERN='^[0-9]{1,3}(\.[0-9]{1,3}){3}$'
readonly IPV6_PATTERN='^[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*$'
# IPv4 addresses Microsoft cannot reach: this-network, RFC 1918, loopback,
# link-local, carrier-grade NAT (100.64.0.0/10), and multicast and reserved
# (224.0.0.0/3).
readonly NON_PUBLIC_IPV4_PATTERN='^(0|10|127)\.|^169\.254\.|^192\.168\.|^172\.(1[6-9]|2[0-9]|3[01])\.|^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.|^(22[4-9]|2[3-5][0-9])\.'
# The one IPv6 range that is public: global unicast, 2000::/3, a first group
# of four digits from 2000 to 3fff. Loopback, IPv4-mapped and -compatible,
# NAT64 (64:ff9b::/96), unique-local, link-local, site-local and multicast
# addresses all fall outside it.
readonly PUBLIC_IPV6_PATTERN='^[23][0-9A-Fa-f]{3}:'
readonly HOSTNAME_PATTERN='^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$'
readonly EMPTY_LABEL=".."

# What a server sends is printed only as printable ASCII, cut to this length.
readonly PRINTABLE_ASCII='\040-\176'
readonly MAX_SHOWN_LENGTH="200"

readonly EXIT_FAILED_CHECK="1"
readonly EXIT_USAGE="2"
# 128 + SIGTERM, as a shell reports a signalled exit.
readonly EXIT_SIGNALLED="143"

readonly SCRIPT_NAME="check_teams_endpoint.sh"

usage() {
  cat <<USAGE
Usage: ${SCRIPT_NAME} <hostname>

Checks the public HTTPS address of the Microsoft Teams receiver from this
machine, before you give the address to Microsoft. <hostname> is the bare
DNS name, such as teams.example.com, with no scheme and no path.

It prints one PASS, FAIL or SKIP line per check, each FAIL with what to fix:
  DNS          the name resolves to a public address (asked of the public
               resolver ${PUBLIC_RESOLVER} when dig is installed, of this machine's
               resolver otherwise); a private address fails
  Certificate  the certificate is valid for the name and chains to a root
               this machine trusts
  Expiry       the certificate has more than ${CERT_MIN_DAYS_LEFT} days left
  Route        a POST to https://<hostname>${EVENTS_PATH} with no token
               is answered by the receiver: ${RECEIVER_STATUS} and the challenge
               ${RECEIVER_CHALLENGE}
With a public DNS answer, the other checks connect to its first address, and
the Certificate and Route lines name it; with a proxy variable set and used,
the proxy picks the address. A check that cannot run because an earlier one
failed prints SKIP.

Timeouts bound every call: ${DNS_TIMEOUT_SECONDS}s per DNS question, ${CONNECT_TIMEOUT_SECONDS}s to connect and ${REQUEST_TIMEOUT_SECONDS}s in all
per HTTPS request, ${OPENSSL_TIMEOUT_SECONDS}s for openssl to read a certificate.

Exit status: 0 when every check passes, ${EXIT_FAILED_CHECK} when any check fails, ${EXIT_USAGE} on a usage
error or a missing tool. Needs bash, curl and openssl; dig is optional. Reads
and sends no credential, ignores ~/.curlrc, and makes no call to Microsoft.
USAGE
}

# Any position, as the print_instructions_* helpers read theirs.
for arg in "$@"; do
  case "$arg" in
    -h|--help)
      usage
      exit 0
      ;;
  esac
done

if [ "$#" -ne 1 ]; then
  usage >&2
  exit "$EXIT_USAGE"
fi

if ! [[ "$OPENSSL_TIMEOUT_SECONDS" =~ $WHOLE_SECONDS_PATTERN ]] || [ "$OPENSSL_TIMEOUT_SECONDS" -eq 0 ]; then
  echo "${OPENSSL_TIMEOUT_VARIABLE} is '${OPENSSL_TIMEOUT_SECONDS}', and it must be a whole number of seconds above 0." >&2
  exit "$EXIT_USAGE"
fi

# A fully qualified name's trailing dot is the same name.
TARGET_HOST="${1%.}"
readonly TARGET_HOST
unbracketed="${TARGET_HOST#[}"
unbracketed="${unbracketed%]}"
if [[ "$unbracketed" =~ $IPV4_PATTERN ]] || [[ "$unbracketed" =~ $IPV6_PATTERN ]]; then
  echo "'${1}' is an IP address. Pass the DNS name the certificate is issued for, such as teams.example.com: Microsoft is given a name, and a certificate names one." >&2
  exit "$EXIT_USAGE"
fi
if [[ "$1" == *"$EMPTY_LABEL"* ]]; then
  echo "'${1}' has two dots in a row, which leaves an empty label. Pass the DNS name as it is registered, such as teams.example.com." >&2
  exit "$EXIT_USAGE"
fi
if ! [[ "$TARGET_HOST" =~ $HOSTNAME_PATTERN ]]; then
  echo "'${1}' is not a bare host name. Pass the DNS name alone, such as teams.example.com, with no https:// and no path; a name holds letters, digits, dots and hyphens only." >&2
  exit "$EXIT_USAGE"
fi

for tool in curl openssl; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "${tool} is not installed, and this check needs it." >&2
    exit "$EXIT_USAGE"
  fi
done

readonly EVENTS_URL="https://${TARGET_HOST}${EVENTS_PATH}"

# The openssl read and its watchdog while they run, so that an exit for any
# reason, a signal included, takes them along.
openssl_launching=false
reader_pid=""
watchdog_pid=""
WORK_DIR="$(mktemp -d)"
readonly WORK_DIR
cleanup() {
  local pid pending_pid=""
  [ "${BASH_SUBSHELL:-0}" -eq 0 ] || return 0
  if [ "$openssl_launching" = true ]; then
    pending_pid="${!:-}"
  fi
  for pid in "$pending_pid" "$reader_pid" "$watchdog_pid"; do
    if [ -n "$pid" ]; then
      kill -ALRM "$pid" 2>/dev/null || true
    fi
  done
  for pid in "$pending_pid" "$watchdog_pid" "$reader_pid"; do
    if [ -n "$pid" ]; then
      wait "$pid" 2>/dev/null || true
    fi
  done
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT
trap 'exit "$EXIT_SIGNALLED"' HUP INT TERM
readonly HEADERS_FILE="${WORK_DIR}/headers"
readonly PROBE_OUT_FILE="${WORK_DIR}/probe.out"
readonly CURL_ERR_FILE="${WORK_DIR}/curl.err"
readonly SCLIENT_OUT_FILE="${WORK_DIR}/s_client.out"
readonly CERT_FILE="${WORK_DIR}/cert.pem"
readonly READER_PID_FILE="${WORK_DIR}/reader.pid"

failures=0

pass() {
  printf 'PASS  %s\n' "$1"
}

fail() {
  printf 'FAIL  %s\n' "$1"
  failures=$((failures + 1))
}

skip() {
  printf 'SKIP  %s\n' "$1"
}

# A value a server or resolver sent, safe to print: printable ASCII only, one
# line, cut to MAX_SHOWN_LENGTH.
printable() {
  local value
  value="$(printf '%s' "$1" | LC_ALL=C tr -cd "$PRINTABLE_ASCII")"
  printf '%s' "${value:0:$MAX_SHOWN_LENGTH}"
}

is_address() {
  [[ "$1" =~ $IPV4_PATTERN ]] || [[ "$1" =~ $IPV6_PATTERN ]]
}

is_ipv6() {
  [[ "$1" == *:* ]]
}

is_public_address() {
  if is_ipv6 "$1"; then
    [[ "$1" =~ $PUBLIC_IPV6_PATTERN ]] || return 1
  elif [[ "$1" =~ $NON_PUBLIC_IPV4_PATTERN ]]; then
    return 1
  fi
}

# The first of the named variables that is set, or nothing.
first_set_variable() {
  local name
  for name in "$@"; do
    if [ -n "${!name:-}" ]; then
      printf '%s' "$name"
      return 0
    fi
  done
}

# shellcheck disable=SC2086 # the lists are split into names on purpose
proxy_variable="$(first_set_variable $PROXY_VARIABLES)"
# shellcheck disable=SC2086
trust_store_variable="$(first_set_variable $TRUST_STORE_VARIABLES)"
readonly proxy_variable trust_store_variable

# What the DNS check leaves for the others: whether to go on, the public
# address to connect to (empty when this machine's resolver was used), the
# address that resolver gave when it was used, and the public answer's line,
# which is printed once the probe has shown where the request went.
dns_passed=false
pinned_address=""
system_address=""
public_addresses=""
dns_remark=""
# What the probe then did: the address curl connected to, and whether a proxy
# carried the request. curl decides that, NO_PROXY included, so it is read
# from the address curl reports: with a proxy variable set, anything but the
# address the DNS check judged, no address at all included, is taken as the
# proxy's doing.
probe_address=""
proxy_carried=false

# Where the HTTPS request went, in words, for the Certificate and Route lines.
target_words() {
  if [ "$proxy_carried" = true ]; then
    printf 'through the proxy that %s names, which picks the address itself' "$proxy_variable"
  elif [ -n "$pinned_address" ]; then
    printf 'at %s' "$pinned_address"
  elif [ -n "$probe_address" ]; then
    printf 'at %s, the address this machine'"'"'s resolver chose' "$probe_address"
  else
    printf 'at the address this machine'"'"'s resolver chose'
  fi
}

# The addresses in dig's short answer, one per line; a CNAME's target and
# dig's own ";;" remarks are each on a line of their own, are not addresses,
# and are dropped.
addresses_only() {
  local line
  while IFS= read -r line; do
    if is_address "$line"; then
      printf '%s\n' "$line"
    fi
  done
}

readonly DNS_FIX="Fix: create a record for ${TARGET_HOST} that points at your load balancer's public address, in a public DNS zone; a new record can take some minutes to appear."

# Asks the public resolver. Returns non-zero when it could not be asked.
check_dns_publicly() {
  local answer_a answer_aaaa address public_v4="" public_v6="" non_public="" public
  # -q and -t, so that a name that is also a record type is read as the name.
  answer_a="$(dig +short "+time=${DNS_TIMEOUT_SECONDS}" "+tries=${DNS_TRIES}" "@${PUBLIC_RESOLVER}" -q "$TARGET_HOST" -t A)" || return 1
  answer_aaaa="$(dig +short "+time=${DNS_TIMEOUT_SECONDS}" "+tries=${DNS_TRIES}" "@${PUBLIC_RESOLVER}" -q "$TARGET_HOST" -t AAAA)" || return 1
  while IFS= read -r address; do
    [ -n "$address" ] || continue
    if ! is_public_address "$address"; then
      non_public="${non_public:+${non_public} }${address}"
    elif is_ipv6 "$address"; then
      public_v6="${public_v6:+${public_v6} }${address}"
    else
      public_v4="${public_v4:+${public_v4} }${address}"
    fi
  done < <(printf '%s\n%s\n' "$answer_a" "$answer_aaaa" | addresses_only)
  public="${public_v4}${public_v4:+${public_v6:+ }}${public_v6}"
  if [ -z "$public" ] && [ -z "$non_public" ]; then
    fail "DNS: the public resolver ${PUBLIC_RESOLVER} has no A or AAAA record for ${TARGET_HOST}. ${DNS_FIX}"
    return 0
  fi
  if [ -z "$public" ]; then
    fail "DNS: the public resolver ${PUBLIC_RESOLVER} gives only non-public addresses for ${TARGET_HOST} (${non_public}), and Microsoft cannot reach those. ${DNS_FIX}"
    return 0
  fi
  # The first public A record, or the first AAAA when the name has no A.
  pinned_address="${public%% *}"
  if [ -n "$non_public" ]; then
    dns_remark=" The non-public answers (${non_public}) were ignored: Microsoft cannot reach them."
  fi
  if [ -z "$public_v4" ]; then
    dns_remark="${dns_remark} The name has no public A record, only AAAA, so a machine without IPv6 cannot run the remaining checks."
  fi
  public_addresses="$public"
  dns_passed=true
}

# The public answer's PASS line, said after the probe so that it tells where
# the remaining checks went and not where they were meant to go.
report_public_dns() {
  local went
  [ -n "$public_addresses" ] || return 0
  if [ "$proxy_carried" = true ]; then
    went="${proxy_variable} is set, and the proxy it names picks the address for the remaining checks"
  elif [ "$public_addresses" = "$pinned_address" ]; then
    went="the remaining checks go to ${pinned_address}"
  else
    went="the remaining checks go to ${pinned_address} only, the first of them, and the others are not checked"
  fi
  pass "DNS: ${TARGET_HOST} resolves to ${public_addresses} at the public resolver ${PUBLIC_RESOLVER}; ${went}.${dns_remark}"
}

# curl resolves the name before it connects and exits CURL_EXIT_RESOLVE when
# it cannot, so it stands in for a resolver tool this machine may not have;
# when it also connects, it says which address the resolver gave.
check_dns_with_system_resolver() {
  local why="$1" status=0 address
  address="$(
    curl -q -sS -o /dev/null --noproxy "$CURL_NO_PROXY" -w '%{remote_ip}' \
      --connect-timeout "$CONNECT_TIMEOUT_SECONDS" --max-time "$REQUEST_TIMEOUT_SECONDS" \
      "https://${TARGET_HOST}/" 2>/dev/null
  )" || status=$?
  if [ "$status" -eq "$CURL_EXIT_RESOLVE" ] && [ -n "$proxy_variable" ]; then
    fail "DNS: this machine's own resolver does not resolve ${TARGET_HOST} (${why}), and with ${proxy_variable} set that can mean only that this network resolves names through its proxy: this check cannot tell. Fix: install dig, or run this check from a machine with direct DNS."
    return 0
  fi
  if [ "$status" -eq "$CURL_EXIT_RESOLVE" ]; then
    fail "DNS: ${TARGET_HOST} does not resolve with this machine's own resolver (${why}). ${DNS_FIX}"
    return 0
  fi
  is_address "$address" || address=""
  if [ -n "$address" ] && ! is_public_address "$address"; then
    fail "DNS: this machine's own resolver gives the non-public address ${address} for ${TARGET_HOST} (${why}), and Microsoft cannot reach it. ${DNS_FIX}"
    return 0
  fi
  system_address="$address"
  dns_passed=true
  pass "DNS: ${TARGET_HOST} resolves${address:+ to ${address}} with this machine's own resolver (${why}; a private DNS view passes here too)."
}

check_dns() {
  local why="dig is not installed, so no public resolver was asked"
  if command -v dig >/dev/null 2>&1; then
    if check_dns_publicly; then
      return 0
    fi
    why="the public resolver ${PUBLIC_RESOLVER} was asked and did not answer"
  fi
  check_dns_with_system_resolver "$why"
}

# One request serves the certificate, expiry and route checks: an
# unauthenticated POST to the address the DNS check judged, redirects not
# followed, the response headers kept and the body dropped. -q comes first so
# that ~/.curlrc cannot turn verification off or add a header.
probe_status=""
probe_exit=0
probe_route() {
  local pin=() judged="${pinned_address:-$system_address}"
  # curl ignores --resolve for the target when it does go through a proxy.
  if [ -n "$pinned_address" ]; then
    pin=(--resolve "${TARGET_HOST}:${HTTPS_PORT}:${pinned_address}")
  fi
  curl -q -sS -o /dev/null -D "$HEADERS_FILE" -w "$PROBE_WRITE_OUT" \
    --connect-timeout "$CONNECT_TIMEOUT_SECONDS" --max-time "$REQUEST_TIMEOUT_SECONDS" \
    "${pin[@]}" -X POST -H "$PROBE_CONTENT_TYPE" --data "$PROBE_BODY" "$EVENTS_URL" \
    >"$PROBE_OUT_FILE" 2>"$CURL_ERR_FILE" || probe_exit=$?
  probe_status="$(printable "$(sed -n "${PROBE_STATUS_LINE}p" "$PROBE_OUT_FILE")")"
  probe_address="$(sed -n "${PROBE_ADDRESS_LINE}p" "$PROBE_OUT_FILE")"
  is_address "$probe_address" || probe_address=""
  if [ -n "$proxy_variable" ] && { [ -z "$probe_address" ] || [ "$probe_address" != "$judged" ]; }; then
    proxy_carried=true
  fi
  # The leaf certificate, when this curl reports the chain.
  sed "1,${PROBE_ADDRESS_LINE}d" "$PROBE_OUT_FILE" | openssl x509 -outform PEM >"$CERT_FILE" 2>/dev/null || true
}

# curl's own error, without its "curl: (NN) " prefix: the line that carries
# the prefix, or the first line when none does.
curl_said() {
  local line said=""
  while IFS= read -r line; do
    if [[ "$line" =~ $CURL_ERROR_LINE ]]; then
      said="${line#*) }"
      break
    fi
    [ -n "$said" ] || said="$line"
  done <"$CURL_ERR_FILE"
  printable "$said"
}

# The value of a response header, by lower-case name; the first when repeated.
# One grep finds it, so a server that sends many header lines costs no loop.
response_header() {
  local name="$1" line
  [ -f "$HEADERS_FILE" ] || return 0
  line="$(grep -i -m 1 "^${name}:" "$HEADERS_FILE" || true)"
  [ -n "$line" ] || return 0
  line="${line%$'\r'}"
  line="${line#*:}"
  printable "${line#"${line%%[![:space:]]*}"}"
}

# Whether the probe failed before it was connected: curl could not connect,
# or timed out while connecting ($1 is curl's words).
could_not_connect() {
  [ "$probe_exit" -eq "$CURL_EXIT_CONNECT" ] \
    || { [ "$probe_exit" -eq "$CURL_EXIT_TIMEOUT" ] && [[ "$1" =~ $CURL_SAID_CONNECT_TIMEOUT ]]; }
}

# Whether the handshake got as far as a certificate, which the expiry check
# needs when the probe itself handed none over.
certificate_presented=false
check_certificate() {
  local where said store="" subject
  where="$(target_words)"
  subject="${TARGET_HOST} ${where}"
  if [ -n "$trust_store_variable" ]; then
    store=" ${trust_store_variable} is set, so a custom trust store judged this, which a public client does not have."
  fi
  if [ "$probe_exit" -eq 0 ]; then
    certificate_presented=true
    pass "Certificate: ${subject} presents a certificate that is valid for the name and chains to a root this machine trusts.${store}"
    return 0
  fi
  said="$(curl_said)"
  if [ "$probe_exit" -eq "$CURL_EXIT_PEER_CERT" ] || [ "$probe_exit" -eq "$CURL_EXIT_PEER_NAME" ]; then
    certificate_presented=true
    fail "Certificate: curl does not accept the certificate ${subject} presents: ${said}. Fix: serve a certificate issued for ${TARGET_HOST} by a public certificate authority, with its intermediate certificates.${store}"
  elif [ "$proxy_carried" = true ] && could_not_connect "$said"; then
    fail "Certificate: the HTTPS request did not get through the proxy that ${proxy_variable} names: ${said}. This says nothing about the load balancer. Fix: check that proxy, or run this check from a machine that reaches ${TARGET_HOST} directly."
  elif is_ipv6 "$pinned_address" && could_not_connect "$said"; then
    fail "Certificate: this machine could not connect to the IPv6 address ${pinned_address} on port ${HTTPS_PORT}: ${said}. ${TARGET_HOST} has no public A record, and a machine without an IPv6 route fails here whatever the load balancer does. Fix: run this check from a machine with IPv6, or give ${TARGET_HOST} an A record."
  elif [ "$probe_exit" -eq "$CURL_EXIT_CONNECT" ]; then
    fail "Certificate: no connection to ${subject} on port ${HTTPS_PORT}: ${said}. Fix: check that the load balancer listens on ${HTTPS_PORT} at that address and that no firewall blocks this machine."
  elif [ "$probe_exit" -eq "$CURL_EXIT_TIMEOUT" ]; then
    local stage=""
    if [[ "$said" =~ $CURL_SAID_CONNECT_TIMEOUT ]]; then
      stage=" while connecting"
    elif [[ "$said" =~ $CURL_SAID_HANDSHAKE_TIMEOUT ]]; then
      stage=" during the TLS handshake"
    fi
    fail "Certificate: the HTTPS request to ${subject} timed out${stage}: ${said}. Fix: check that the load balancer answers on ${HTTPS_PORT} at that address and that no firewall drops this machine's packets, then run this again."
  elif [ "$probe_exit" -eq "$CURL_EXIT_HANDSHAKE" ]; then
    fail "Certificate: the TLS handshake with ${subject} failed: ${said}. Fix: check that the HTTPS listener has a certificate attached; a managed certificate serves only once its status is active."
  else
    fail "Certificate: the HTTPS request to ${subject} did not complete: ${said}. Fix: act on curl's message and run this again."
  fi
}

# Reads the certificate with openssl, from the address the probe went to,
# killed after OPENSSL_TIMEOUT_SECONDS: s_client has no timeout flag, and
# timeout(1) is not on every machine this runs on.
read_certificate_with_openssl() {
  local target="$1" reader prior_bg_pid="${!:-}"
  : >"$READER_PID_FILE"
  openssl_launching=true
  # The watchdog starts first so that reader has watchdog_pid from the fork on
  # and can end the watchdog before the main shell reaps either process. SIGALRM
  # stays at SIG_DFL in the main shell, so a signal that lands before a
  # subshell installs its trap terminates it in the kernel before it forks a
  # child, and a signal that lands after runs the trap to SIGKILL and reap the
  # child.
  (
    trap '' EXIT
    trap 'if [ -n "${!:-}" ] && [ "${!:-}" != "$prior_bg_pid" ]; then kill -KILL "$!" 2>/dev/null || true; wait "$!" 2>/dev/null || true; fi; exit 0' HUP INT ALRM TERM
    sleep "$OPENSSL_TIMEOUT_SECONDS" &
    first_sleeper=$!
    wait "$first_sleeper" 2>/dev/null || true
    prior_bg_pid="$first_sleeper"
    if [ -s "$READER_PID_FILE" ]; then
      IFS= read -r target_pid <"$READER_PID_FILE" || true
      if [ -n "$target_pid" ]; then
        kill -ALRM "$target_pid" 2>/dev/null || true
      fi
      sleep "$WATCHDOG_DRAIN_SECONDS" &
      second_sleeper=$!
      wait "$second_sleeper" 2>/dev/null || true
      prior_bg_pid="$second_sleeper"
    fi
  ) >/dev/null 2>&1 &
  watchdog_pid=$!
  (
    trap '' EXIT
    prior_bg_pid="$watchdog_pid"
    trap 'if [ -n "${!:-}" ] && [ "${!:-}" != "$prior_bg_pid" ]; then kill -KILL "$!" 2>/dev/null || true; wait "$!" 2>/dev/null || true; fi; kill -ALRM "$watchdog_pid" 2>/dev/null || true; exit 0' HUP INT ALRM TERM
    openssl s_client -connect "$target" -servername "$TARGET_HOST" </dev/null >"$SCLIENT_OUT_FILE" 2>/dev/null &
    sclient_pid=$!
    wait "$sclient_pid" 2>/dev/null || true
    prior_bg_pid="$sclient_pid"
    kill -ALRM "$watchdog_pid" 2>/dev/null || true
  ) >/dev/null 2>&1 &
  reader=$!
  reader_pid="$reader"
  openssl_launching=false
  printf '%s\n' "$reader" >"$READER_PID_FILE"
  wait "$watchdog_pid" 2>/dev/null || true
  watchdog_pid=""
  kill -ALRM "$reader" 2>/dev/null || true
  wait "$reader" 2>/dev/null || true
  reader_pid=""
  : >"$READER_PID_FILE"
  openssl x509 -in "$SCLIENT_OUT_FILE" -outform PEM >"$CERT_FILE" 2>/dev/null || true
}

check_expiry() {
  local not_after read_note="" target="${pinned_address:-$TARGET_HOST}"
  if [ ! -s "$CERT_FILE" ] && [ "$certificate_presented" != true ]; then
    skip "Expiry: not checked, because the HTTPS request ended before a certificate could be read."
    return 0
  fi
  if [ ! -s "$CERT_FILE" ]; then
    if is_ipv6 "$target"; then
      target="[${target}]"
    fi
    target="${target}:${HTTPS_PORT}"
    read_certificate_with_openssl "$target"
    if [ ! -s "$CERT_FILE" ]; then
      if [ "$proxy_carried" = true ]; then
        fail "Expiry: openssl could not read the certificate from ${target} within ${OPENSSL_TIMEOUT_SECONDS} seconds, so its end date is unknown. openssl does not use the proxy that ${proxy_variable} names and connects directly, so this can be this machine's route and says nothing about the server. Fix: run this check from a machine that reaches ${TARGET_HOST} without a proxy."
      else
        fail "Expiry: openssl could not read the certificate from ${target} within ${OPENSSL_TIMEOUT_SECONDS} seconds, so its end date is unknown. Fix: run 'openssl s_client -connect ${target} -servername ${TARGET_HOST}' and read its error."
      fi
      return 0
    fi
    if [ "$proxy_carried" = true ]; then
      read_note=" openssl read it directly from ${target}, not through the proxy that ${proxy_variable} names."
    fi
  fi
  not_after="$(openssl x509 -in "$CERT_FILE" -noout -enddate 2>/dev/null || true)"
  not_after="$(printable "${not_after#notAfter=}")"
  if openssl x509 -in "$CERT_FILE" -noout -checkend "$((CERT_MIN_DAYS_LEFT * SECONDS_PER_DAY))" >/dev/null 2>&1; then
    pass "Expiry: the certificate is good until ${not_after}, more than ${CERT_MIN_DAYS_LEFT} days from now.${read_note}"
  else
    fail "Expiry: the certificate ends on ${not_after}, which is past or within ${CERT_MIN_DAYS_LEFT} days. Fix: renew or replace it; if it is a managed certificate, find out why its renewal has not happened.${read_note}"
  fi
}

check_route() {
  local challenge location what
  if [ "$probe_exit" -ne 0 ]; then
    skip "Route: not checked, because the HTTPS request did not complete."
    return 0
  fi
  what="Route: POST ${EVENTS_URL} $(target_words) with no token"
  challenge="$(response_header "$CHALLENGE_HEADER")"
  case "$probe_status" in
    "$RECEIVER_STATUS")
      if [ "$challenge" = "$RECEIVER_CHALLENGE" ]; then
        pass "${what} is answered by the receiver: ${RECEIVER_STATUS} with the challenge ${RECEIVER_CHALLENGE}."
      else
        fail "${what} got ${RECEIVER_STATUS} from another server: its challenge is '${challenge:-none}', and the receiver's is '${RECEIVER_CHALLENGE}'. An authenticating proxy in front of the route is the likely cause. Fix: exempt ${EVENTS_PATH} from that proxy; Microsoft cannot sign in to it, and the receiver checks Microsoft's token itself."
      fi
      ;;
    404)
      fail "${what} got 404. The path is likely not routed to the receiver, or is rewritten on the way: the receiver serves ${EVENTS_PATH} and nothing else. Fix: route ${EVENTS_PATH} on ${TARGET_HOST} to the Service ${RECEIVER_SERVICE}, port ${RECEIVER_PORT}, with the path unchanged."
      ;;
    2*)
      fail "${what} got ${probe_status}. The receiver never accepts a request with no token, so another backend answered, likely the load balancer's default backend or another application on this host. Fix: route ${EVENTS_PATH} on ${TARGET_HOST} to the Service ${RECEIVER_SERVICE}, port ${RECEIVER_PORT}."
      ;;
    3*)
      location="$(response_header "$REDIRECT_HEADER")"
      fail "${what} got a redirect (${probe_status}) to '${location:-no Location header}'. The receiver never redirects, so something in front does: a sign-in page means an authenticating proxy, another host name means this name is served by another site. Fix: serve ${EVENTS_PATH} on ${TARGET_HOST} itself, with no redirect and no sign-in."
      ;;
    403)
      fail "${what} got 403. The receiver refuses a request with no token with ${RECEIVER_STATUS}, so something in front refused this one, likely a firewall, a security policy or a source-address rule. Fix: let requests from the internet, or at least from Microsoft's AzureBotService addresses, reach ${EVENTS_PATH}; this machine must be allowed too for this check to pass."
      ;;
    502|503|504)
      fail "${what} got ${probe_status}. The route exists, and the load balancer has no healthy receiver behind it. Fix: check that the receiver pod is Running and Ready, and that the load balancer's health check does not expect an HTTP 200 from port ${RECEIVER_PORT}: the receiver has none to give there, so use a TCP health check on ${RECEIVER_PORT}."
      ;;
    *)
      fail "${what} got ${probe_status}, which the receiver does not answer to this request (it answers ${RECEIVER_STATUS}). Something in front of the receiver, or another backend, answered. Fix: route ${EVENTS_PATH} on ${TARGET_HOST} to the Service ${RECEIVER_SERVICE}, port ${RECEIVER_PORT}, with the method and path unchanged."
      ;;
  esac
}

echo "Checking ${EVENTS_URL} from this machine."
check_dns
if [ "$dns_passed" = true ]; then
  probe_route
  report_public_dns
  check_certificate
  check_expiry
  check_route
else
  for label in Certificate Expiry Route; do
    skip "${label}: not checked, because the DNS check failed."
  done
fi

if [ "$failures" -eq 0 ]; then
  echo "Next, on Microsoft's side: in the Azure portal, open your Azure Bot resource, then Configuration, set Messaging endpoint to ${EVENTS_URL} and select Apply."
  exit 0
fi

echo "${failures} check(s) failed. Fix them and run this again before you set Messaging endpoint (Azure portal, your Azure Bot resource, Configuration) to ${EVENTS_URL}."
exit "$EXIT_FAILED_CHECK"
