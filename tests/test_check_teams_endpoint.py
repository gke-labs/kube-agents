"""scripts/installer/check_teams_endpoint.sh: every PASS, FAIL and SKIP line.

The script runs for real, against stand-ins for `curl`, `dig` and
`openssl s_client` on a PATH that holds nothing else it could reach the
network with. Everything else `openssl` does is the real binary reading a
certificate made here, so the expiry verdict is openssl's own.
"""

import os
import pathlib
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import textwrap
import time
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "installer" / "check_teams_endpoint.sh"
_RECEIVER = _REPO_ROOT / "a2a" / "teamsinbound" / "server.go"
_HOST = "teams.example.com"
_URL = f"https://{_HOST}/api/v1/teams/events"
_CHALLENGE = 'Bearer realm="teams-inbound"'
_PIN = "203.0.113.10"
_AT_PIN = f"at {_PIN}"
_DNS_FIX = (f"Fix: create a record for {_HOST} that points at your load balancer's public address, in a public "
            "DNS zone; a new record can take some minutes to appear.")
_NEXT = ("Next, on Microsoft's side: in the Azure portal, open your Azure Bot resource, then Configuration, set "
         f"Messaging endpoint to {_URL} and select Apply.")
_FAILED = (" check(s) failed. Fix them and run this again before you set Messaging endpoint (Azure portal, your "
           f"Azure Bot resource, Configuration) to {_URL}.")
_SKIP_EXPIRY = "SKIP  Expiry: not checked, because the HTTPS request ended before a certificate could be read."
_SKIP_ROUTE = "SKIP  Route: not checked, because the HTTPS request did not complete."
# What the script calls besides the three stand-ins.
_REAL_TOOLS = ("bash", "cat", "grep", "mktemp", "rm", "sed", "sleep", "tr")
_PROXY = "http://proxy.example.com:3128"
# The address curl reports when a proxy carried the request: the proxy's own.
_PROXY_IP = "192.0.2.99"
_NO_DIG = "dig is not installed, so no public resolver was asked"
_DIG_SILENT = "the public resolver 8.8.8.8 was asked and did not answer"

_CURL_STUB = """\
#!/usr/bin/env bash
# Records its arguments; answers the probe (the call with -D) from the
# environment, and the bare resolver call with STUB_RESOLVE_*.
printf '%s\\n' "$*" >>"$STUB_LOG"
headers_file=""
prev=""
for arg in "$@"; do
  [ "$prev" = "-D" ] && headers_file="$arg"
  prev="$arg"
done
if [ -z "$headers_file" ]; then
  printf '%s' "${STUB_RESOLVE_IP:-}"
  exit "${STUB_RESOLVE_EXIT:-0}"
fi
if [ "${STUB_CURL_EXIT:-0}" -ne 0 ]; then
  printf '%b\\n' "${STUB_CURL_STDERR:-curl: (7) failed}" >&2
  printf '000\\n%s\\n' "${STUB_REMOTE_IP:-}"
  [ -n "${STUB_CERTS_ON_FAILURE:-}" ] && cat "$STUB_CERTS_ON_FAILURE"
  exit "$STUB_CURL_EXIT"
fi
printf '%b' "${STUB_HEADERS:-}" >"$headers_file"
printf '%s\\n%s\\n' "${STUB_STATUS:-401}" "${STUB_REMOTE_IP:-}"
if [ -n "${STUB_CERTS:-}" ]; then
  printf 'Subject:CN = stub\\nIssuer:CN = stub\\n'
  cat "$STUB_CERTS"
fi
"""

_DIG_STUB = """\
#!/usr/bin/env bash
printf 'dig %s\\n' "$*" >>"$STUB_LOG"
last=""
for arg in "$@"; do last="$arg"; done
if [ "$last" = "A" ]; then printf '%b' "${STUB_DIG_A:-}"; else printf '%b' "${STUB_DIG_AAAA:-}"; fi
exit "${STUB_DIG_EXIT:-0}"
"""

_OPENSSL_STUB = """\
#!/usr/bin/env bash
# s_client hands over the test's certificate, or hangs; the rest is the real
# openssl.
if [ "$1" = "s_client" ]; then
  printf 'openssl %s\\n' "$*" >>"$STUB_LOG"
  [ -n "${STUB_SCLIENT_SLEEP:-}" ] && exec sleep "$STUB_SCLIENT_SLEEP"
  [ -n "${STUB_CERT:-}" ] && cat "$STUB_CERT"
  exit 0
fi
exec "$REAL_OPENSSL" "$@"
"""


@unittest.skipUnless(shutil.which("openssl"), "needs openssl to make the test certificates")
class CheckTeamsEndpointTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = pathlib.Path(cls._tmp.name)
        cls.real_openssl = shutil.which("openssl")
        cls.certs = {days: cls._make_cert(days) for days in (14, 15, 90)}
        cls.expired = cls._make_expired_cert()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def _make_cert(cls, days):
        cert = cls.tmp / f"cert-{days}.pem"
        subprocess.run(
            [cls.real_openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(days),
             "-subj", f"/CN={_HOST}", "-keyout", str(cls.tmp / f"key-{days}.pem"), "-out", str(cert)],
            check=True, capture_output=True,
        )
        return cert

    @classmethod
    def _make_expired_cert(cls):
        """A certificate that ended yesterday, or None where this openssl refuses to sign one."""
        key, csr, cert = cls.tmp / "key-expired.pem", cls.tmp / "expired.csr", cls.tmp / "cert-expired.pem"
        made = subprocess.run([cls.real_openssl, "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj",
                               f"/CN={_HOST}", "-keyout", str(key), "-out", str(csr)], capture_output=True)
        signed = subprocess.run([cls.real_openssl, "x509", "-req", "-in", str(csr), "-signkey", str(key),
                                 "-days", "-1", "-out", str(cert)], capture_output=True)
        return cert if made.returncode == 0 and signed.returncode == 0 and cert.exists() else None

    def _prepare(self, *args, dig=True, tools=("curl", "openssl"), **stub_env):
        work = pathlib.Path(tempfile.mkdtemp(dir=self.tmp))
        bin_dir = work / "bin"
        bin_dir.mkdir()
        for name in _REAL_TOOLS:
            (bin_dir / name).symlink_to(shutil.which(name))
        stubs = {"curl": _CURL_STUB, "openssl": _OPENSSL_STUB}
        for name in tools:
            self._write_stub(bin_dir / name, stubs[name])
        if dig:
            self._write_stub(bin_dir / "dig", _DIG_STUB)
        log = work / "calls.log"
        log.touch()
        env = {
            "PATH": str(bin_dir),
            "TMPDIR": str(work),
            "STUB_LOG": str(log),
            "REAL_OPENSSL": self.real_openssl,
            # The probe hands the chain over, as curl 7.88 and later does.
            "STUB_CERTS": str(self.certs[90]),
            "STUB_CERT": str(self.certs[90]),
            "STUB_REMOTE_IP": _PIN,
            "STUB_DIG_A": f"{_PIN}\\n",
            "STUB_HEADERS": f"HTTP/2 401\\r\\nwww-authenticate: {_CHALLENGE}\\r\\n\\r\\n",
        }
        env.update(stub_env)
        return [str(bin_dir / "bash"), str(_SCRIPT), *args], env, log

    def _run(self, *args, dig=True, tools=("curl", "openssl"), **stub_env):
        command, env, log = self._prepare(*args, dig=dig, tools=tools, **stub_env)
        started = time.monotonic()
        # A session of its own, so that what the run leaves behind can be counted.
        proc = subprocess.run(command, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
                              timeout=120, start_new_session=True)
        proc.elapsed = time.monotonic() - started
        proc.calls = log.read_text()
        return proc

    def _group_is_empty(self, pgid, within=3.0):
        """Whether every process of the run's group is gone, the orphans included."""
        deadline = time.monotonic() + within
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return True
            if time.monotonic() > deadline:
                return False
            time.sleep(0.05)

    @staticmethod
    def _write_stub(path, body):
        path.write_text(textwrap.dedent(body))
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def _line(self, proc, label):
        """The one output line for a check, by its label."""
        found = [l for l in proc.stdout.splitlines() if re.match(rf"(PASS|FAIL|SKIP)  {label}:", l)]
        self.assertEqual(len(found), 1, proc.stdout)
        return found[0]

    def _curl_calls(self, proc):
        return [l for l in proc.calls.splitlines() if not l.startswith(("dig ", "openssl "))]

    def _route_fail(self, status, headers=""):
        proc = self._run(_HOST, STUB_STATUS=status, STUB_HEADERS=headers)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        for label in ("DNS", "Certificate", "Expiry"):
            self.assertTrue(self._line(proc, label).startswith("PASS  "), proc.stdout)
        line = self._line(proc, "Route")
        self.assertTrue(line.startswith(f"FAIL  Route: POST {_URL} {_AT_PIN} with no token got "), line)
        self.assertIn(" Fix: ", line)
        return line

    def _probe_fail(self, code, stderr, **env):
        proc = self._run(_HOST, STUB_CURL_EXIT=code, STUB_CURL_STDERR=stderr, **env)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        return proc

    # --- what the script is held to -------------------------------------

    def test_route_and_challenge_are_the_receivers_own(self):
        go = _RECEIVER.read_text()
        path = re.search(r'^\s*EventsPath\s*=\s*"([^"]+)"', go, re.MULTILINE).group(1)
        challenge = re.search(r"^\s*challengeNoBearer\s*=\s*`([^`]+)`", go, re.MULTILINE).group(1)
        script = _SCRIPT.read_text()
        self.assertIn(f'readonly EVENTS_PATH="{path}"', script)
        self.assertIn(f"readonly RECEIVER_CHALLENGE='{challenge}'", script)
        self.assertEqual(challenge, _CHALLENGE)

    def test_help_prints_usage_and_exits_zero_in_any_position(self):
        for args in (("--help",), ("-h",), (_HOST, "--help"), ("-h", _HOST)):
            with self.subTest(args=args):
                proc = self._run(*args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(proc.stdout.startswith("Usage: check_teams_endpoint.sh <hostname>\n"), proc.stdout)
                self.assertIn("It prints one PASS, FAIL or SKIP line per check", proc.stdout)
                self.assertIn("Timeouts bound every call: 5s per DNS question, 10s to connect and 20s in all\n"
                              "per HTTPS request, 20s for openssl to read a certificate.", proc.stdout)
                self.assertEqual(proc.calls, "", "--help reached the network tools")

    def test_usage_errors_exit_two_and_call_nothing(self):
        bare = "is not a bare host name"
        for args, said in (((), "Usage: check_teams_endpoint.sh <hostname>"),
                           ((_HOST, "extra"), "Usage: check_teams_endpoint.sh <hostname>"),
                           ((f"https://{_HOST}",), bare),
                           ((f"{_HOST}/api",), bare),
                           ((f"{_HOST}:443",), bare),
                           (("-bad.example.com",), bare),
                           (("teams_inbound.example.com",), bare),
                           ((f"{_HOST};id",), bare),
                           ((f"{_HOST}\nevil.example.com",), bare),
                           ((f"{_HOST}\n",), bare),
                           ((f"{_HOST} ",), bare),
                           (("",), bare),
                           (("teams..example.com",), "has two dots in a row, which leaves an empty label"),
                           ((f"{_HOST}..",), "has two dots in a row, which leaves an empty label"),
                           (("203.0.113.10",), "is an IP address"),
                           (("2001:db8::10",), "is an IP address"),
                           (("[2001:db8::10]",), "is an IP address")):
            with self.subTest(args=args):
                proc = self._run(*args)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertEqual(proc.stdout, "")
                self.assertIn(said, proc.stderr)
                self.assertEqual(proc.calls, "")


    def test_a_non_ascii_name_is_refused_under_a_utf8_locale(self):
        for locale in ("en_US.UTF-8", "C.UTF-8"):
            for name in ("t\u00ebams.example.com", "teams.ex\u00e4mple.com", "\u0442eams.example.com"):
                with self.subTest(locale=locale, name=name):
                    proc = self._run(name, LC_ALL=locale, LANG=locale)
                    self.assertEqual(proc.returncode, 2, proc.stdout)
                    self.assertIn("is not a bare host name", proc.stderr)
                    self.assertEqual(proc.calls, "")
    def test_a_trailing_dot_is_the_same_name(self):
        proc = self._run(f"{_HOST}.")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines()[0], f"Checking {_URL} from this machine.")
        self.assertIn(f"@8.8.8.8 -q {_HOST} -t A\n", proc.calls)

    def test_a_missing_tool_is_named_and_exits_two(self):
        for present, missing in ((("openssl",), "curl"), (("curl",), "openssl")):
            with self.subTest(missing=missing):
                proc = self._run(_HOST, tools=present)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertIn(f"{missing} is not installed", proc.stderr)

    # --- every check passing --------------------------------------------

    def test_all_checks_pass_and_point_at_microsofts_side(self):
        proc = self._run(_HOST, STUB_DIG_A=f"lb.example.net.\\n{_PIN}\\n203.0.113.11\\n", STUB_DIG_AAAA="2001:db8::10\\n")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [
            f"Checking {_URL} from this machine.",
            f"PASS  DNS: {_HOST} resolves to {_PIN} 203.0.113.11 2001:db8::10 at the public resolver 8.8.8.8; the "
            f"remaining checks go to {_PIN} only, the first of them, and the others are not checked.",
            f"PASS  Certificate: {_HOST} {_AT_PIN} presents a certificate that is valid for the name and chains to "
            "a root this machine trusts.",
            self._line(proc, "Expiry"),
            f"PASS  Route: POST {_URL} {_AT_PIN} with no token is answered by the receiver: 401 with the challenge "
            f"{_CHALLENGE}.",
            _NEXT,
        ])
        self.assertRegex(self._line(proc, "Expiry"),
                         r"^PASS  Expiry: the certificate is good until .+ GMT, more than 14 days from now\.$")
        self.assertNotIn("Issues", proc.stdout)

    def test_the_probe_is_a_bounded_unauthenticated_post_pinned_to_the_public_address(self):
        proc = self._run(_HOST, STUB_DIG_A=f"{_PIN}\\n203.0.113.11\\n")
        probe = [l for l in proc.calls.splitlines() if " -D " in l]
        self.assertEqual(len(probe), 1, proc.calls)
        self.assertIn(f"--connect-timeout 10 --max-time 20 --resolve {_HOST}:443:{_PIN} -X POST "
                      f"-H Content-Type: application/json --data {{}} {_URL}", probe[0])
        self.assertNotIn("uthorization", proc.calls)
        for flag in ("-L", "--location", "-k", "--insecure"):
            self.assertNotIn(f" {flag} ", f" {probe[0]} ")
        self.assertIn(f"dig +short +time=5 +tries=1 @8.8.8.8 -q {_HOST} -t A\n", proc.calls)
        self.assertIn(f"dig +short +time=5 +tries=1 @8.8.8.8 -q {_HOST} -t AAAA\n", proc.calls)
        self.assertNotIn("s_client", proc.calls, "the probe handed the certificate over, and openssl still connected")

    def test_every_curl_call_ignores_curlrc(self):
        for kwargs in ({}, {"dig": False}):
            with self.subTest(kwargs=kwargs):
                calls = self._curl_calls(self._run(_HOST, **kwargs))
                self.assertEqual(len(calls), 2 if kwargs else 1, calls)
                for call in calls:
                    self.assertTrue(call.startswith("-q "), call)

    def test_a_mixed_case_header_from_http1_is_read(self):
        proc = self._run(_HOST, STUB_HEADERS=f"HTTP/1.1 401 Unauthorized\\r\\nWWW-Authenticate:   {_CHALLENGE}\\r\\n\\r\\n")
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_a_repeated_header_is_read_at_its_first(self):
        basic = 'Basic realm="corp"'
        proc = self._run(_HOST, STUB_HEADERS=f"HTTP/2 401\\r\\nwww-authenticate: {basic}\\r\\n"
                                             f"www-authenticate: {_CHALLENGE}\\r\\n\\r\\n")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn(f"its challenge is '{basic}'", self._line(proc, "Route"))
        proc = self._run(_HOST, STUB_HEADERS=f"HTTP/2 401\\r\\nwww-authenticate: {_CHALLENGE}\\r\\n"
                                             f"www-authenticate: {basic}\\r\\n\\r\\n")
        self.assertEqual(proc.returncode, 0, proc.stdout)


    def test_a_header_is_found_among_many_lines(self):
        many = "".join(f"x-filler-{n}: {n}\\r\\n" for n in range(300))
        proc = self._run(_HOST, STUB_HEADERS=f"HTTP/2 401\\r\\n{many}www-authenticate: {_CHALLENGE}\\r\\n{many}\\r\\n")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        proc = self._run(_HOST, STUB_HEADERS=f"HTTP/2 401\\r\\nx-www-authenticate: {_CHALLENGE}\\r\\n\\r\\n")
        self.assertIn("its challenge is 'none'", self._line(proc, "Route"))
    # --- DNS -------------------------------------------------------------

    def test_no_public_record_fails_dns_and_skips_the_rest_unprobed(self):
        proc = self._run(_HOST, STUB_DIG_A="")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.splitlines(), [
            f"Checking {_URL} from this machine.",
            f"FAIL  DNS: the public resolver 8.8.8.8 has no A or AAAA record for {_HOST}. {_DNS_FIX}",
            "SKIP  Certificate: not checked, because the DNS check failed.",
            "SKIP  Expiry: not checked, because the DNS check failed.",
            "SKIP  Route: not checked, because the DNS check failed.",
            "1" + _FAILED,
        ])
        self.assertEqual(self._curl_calls(proc), [], "a name with no public address was connected to")

    def test_a_cname_or_a_remark_with_no_address_is_no_record(self):
        for answer in ("cafe.bad.\\n", ";; Warning: query response not set\\n", ";; 203.0.113.10\\n", "bad:name.\\n"):
            with self.subTest(answer=answer):
                proc = self._run(_HOST, STUB_DIG_A=answer)
                self.assertTrue(self._line(proc, "DNS").startswith(
                    "FAIL  DNS: the public resolver 8.8.8.8 has no A or AAAA"), proc.stdout)

    def test_a_remark_on_a_zero_exit_is_not_an_address(self):
        proc = self._run(_HOST, STUB_DIG_A=f";; Warning: Message parser reports malformed message packet.\\n{_PIN}\\n")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self._line(proc, "DNS"),
                         f"PASS  DNS: {_HOST} resolves to {_PIN} at the public resolver 8.8.8.8; the remaining "
                         f"checks go to {_PIN}.")

    def test_only_non_public_answers_fail_dns(self):
        for answer_a, answer_aaaa in (("10.0.0.5\\n", ""), ("172.16.0.1\\n", ""), ("172.31.255.1\\n", ""),
                                      ("192.168.1.1\\n", ""), ("127.0.0.1\\n", ""), ("169.254.169.254\\n", ""),
                                      ("100.64.0.1\\n", ""), ("100.127.255.254\\n", ""), ("0.0.0.0\\n", ""),
                                      ("", "fd00::1\\n"), ("", "fc00::1\\n"), ("", "fe80::1\\n"), ("", "febf::1\\n"),
                                      ("", "::1\\n"), ("", "::\\n"), ("10.0.0.5\\n", "fd00::1\\n"),
                                      ("224.0.0.1\\n", ""), ("239.255.255.250\\n", ""), ("240.0.0.1\\n", ""),
                                      ("255.255.255.255\\n", ""), ("", "::ffff:203.0.113.10\\n"),
                                      ("", "::ffff:cb00:710a\\n"), ("", "::10.0.0.1\\n"), ("", "::2\\n"),
                                      ("", "fec0::1\\n"), ("", "ff02::1\\n"), ("", "64:ff9b::cb00:710a\\n"),
                                      ("", "2::1\\n"), ("", "200::1\\n"), ("", "4000::1\\n"),
                                      ("", "1fff::1\\n")):
            with self.subTest(a=answer_a, aaaa=answer_aaaa):
                proc = self._run(_HOST, STUB_DIG_A=answer_a, STUB_DIG_AAAA=answer_aaaa)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                shown = " ".join((answer_a + answer_aaaa).replace("\\n", " ").split())
                self.assertEqual(
                    self._line(proc, "DNS"),
                    f"FAIL  DNS: the public resolver 8.8.8.8 gives only non-public addresses for {_HOST} ({shown}), "
                    f"and Microsoft cannot reach those. {_DNS_FIX}",
                )
                self.assertEqual(self._line(proc, "Route"), "SKIP  Route: not checked, because the DNS check failed.")
                self.assertEqual(self._curl_calls(proc), [])

    def test_addresses_beside_the_non_public_ranges_are_public(self):
        for address in ("172.15.0.1", "172.32.0.1", "100.63.255.1", "100.128.0.1", "11.0.0.1", "192.169.0.1",
                        "169.253.0.1", "126.0.0.1", "223.255.255.1"):
            with self.subTest(address=address):
                proc = self._run(_HOST, STUB_DIG_A=f"{address}\\n", STUB_REMOTE_IP=address)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertIn(f"the remaining checks go to {address}.", self._line(proc, "DNS"))
        # Global unicast, 2000::/3, the documentation range the other tests use included.
        for address in ("2001:db8::1", "2000::1", "3fff:ffff::1", "2606:4700:10::6814:179a"):
            with self.subTest(address=address):
                proc = self._run(_HOST, STUB_DIG_A="", STUB_DIG_AAAA=f"{address}\\n", STUB_REMOTE_IP=address)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertIn(f"the remaining checks go to {address}.", self._line(proc, "DNS"))

    def test_a_mix_passes_on_the_public_answer_and_says_what_it_ignored(self):
        proc = self._run(_HOST, STUB_DIG_A=f"10.0.0.5\\n{_PIN}\\n", STUB_DIG_AAAA="fd00::1\\n::ffff:10.0.0.5\\n")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(
            self._line(proc, "DNS"),
            f"PASS  DNS: {_HOST} resolves to {_PIN} at the public resolver 8.8.8.8; the remaining checks go to "
            f"{_PIN}. The non-public answers (10.0.0.5 fd00::1 ::ffff:10.0.0.5) were ignored: Microsoft cannot "
            "reach them.",
        )
        self.assertIn(f"--resolve {_HOST}:443:{_PIN} ", proc.calls)


    def test_with_several_public_addresses_only_the_first_is_checked_and_said(self):
        proc = self._run(_HOST, STUB_DIG_A=f"{_PIN}\\n203.0.113.11\\n")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(
            self._line(proc, "DNS"),
            f"PASS  DNS: {_HOST} resolves to {_PIN} 203.0.113.11 at the public resolver 8.8.8.8; the remaining "
            f"checks go to {_PIN} only, the first of them, and the others are not checked.",
        )
        probes = [l for l in self._curl_calls(proc) if " -D " in l]
        self.assertEqual(len(probes), 1, "each address was probed")
        self.assertNotIn("203.0.113.11", probes[0])

    def test_a_single_label_name_that_is_a_record_type_is_asked_as_a_name(self):
        proc = self._run("mx")
        self.assertIn("dig +short +time=5 +tries=1 @8.8.8.8 -q mx -t A\n", proc.calls)
        self.assertIn("dig +short +time=5 +tries=1 @8.8.8.8 -q mx -t AAAA\n", proc.calls)
    def test_an_ipv6_only_name_passes_dns_with_the_remark_and_is_pinned(self):
        proc = self._run(_HOST, STUB_DIG_A="", STUB_DIG_AAAA="2001:db8::10\\n2001:db8::11\\n", STUB_CERTS="",
                         STUB_REMOTE_IP="2001:db8::10")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(
            self._line(proc, "DNS"),
            f"PASS  DNS: {_HOST} resolves to 2001:db8::10 2001:db8::11 at the public resolver 8.8.8.8; the "
            "remaining checks go to 2001:db8::10 only, the first of them, and the others are not checked. The name "
            "has no public A record, only AAAA, so a machine without IPv6 cannot run the remaining checks.",
        )
        self.assertIn(f"--resolve {_HOST}:443:2001:db8::10 ", proc.calls)
        self.assertIn(f"openssl s_client -connect [2001:db8::10]:443 -servername {_HOST}\n", proc.calls)

    def test_an_ipv6_only_name_this_machine_cannot_reach_does_not_blame_the_load_balancer(self):
        for code, stderr in (("7", "curl: (7) Failed to connect to teams.example.com port 443 after 0 ms: Couldn't connect to server"),
                             ("28", "curl: (28) Failed to connect to teams.example.com port 443 after 10002 ms: Timeout was reached")):
            with self.subTest(code=code):
                proc = self._probe_fail(code, stderr, STUB_DIG_A="", STUB_DIG_AAAA="2001:db8::10\\n")
                said = stderr.split(") ", 1)[1]
                self.assertEqual(
                    self._line(proc, "Certificate"),
                    f"FAIL  Certificate: this machine could not connect to the IPv6 address 2001:db8::10 on port "
                    f"443: {said}. {_HOST} has no public A record, and a machine without an IPv6 route fails here "
                    f"whatever the load balancer does. Fix: run this check from a machine with IPv6, or give "
                    f"{_HOST} an A record.",
                )
                self.assertNotIn("check that the load balancer", self._line(proc, "Certificate"))
                self.assertEqual(self._line(proc, "Expiry"), _SKIP_EXPIRY)
                self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)

    def test_without_dig_the_system_resolver_is_used_and_said(self):
        proc = self._run(_HOST, dig=False, STUB_RESOLVE_IP="198.51.100.7", STUB_REMOTE_IP="198.51.100.7")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        chose = "at 198.51.100.7, the address this machine's resolver chose"
        self.assertEqual(proc.stdout.splitlines(), [
            f"Checking {_URL} from this machine.",
            f"PASS  DNS: {_HOST} resolves to 198.51.100.7 with this machine's own resolver ({_NO_DIG}; a private DNS "
            "view passes here too).",
            f"PASS  Certificate: {_HOST} {chose} presents a certificate that is valid for the name and chains to a "
            "root this machine trusts.",
            self._line(proc, "Expiry"),
            f"PASS  Route: POST {_URL} {chose} with no token is answered by the receiver: 401 with the challenge "
            f"{_CHALLENGE}.",
            _NEXT,
        ])
        self.assertNotIn("--resolve", proc.calls)

    def test_the_system_resolver_lookup_is_bounded_and_off_the_proxy(self):
        proc = self._run(_HOST, dig=False)
        lookup = [l for l in self._curl_calls(proc) if " -D " not in l]
        self.assertEqual(len(lookup), 1, proc.calls)
        self.assertEqual(lookup[0], f"-q -sS -o /dev/null --noproxy * -w %{{remote_ip}} --connect-timeout 10 "
                                    f"--max-time 20 https://{_HOST}/")

    def test_the_system_resolver_with_no_address_known_says_only_who_chose(self):
        proc = self._run(_HOST, dig=False, STUB_RESOLVE_IP="", STUB_REMOTE_IP="", STUB_RESOLVE_EXIT="7")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self._line(proc, "DNS"),
                         f"PASS  DNS: {_HOST} resolves with this machine's own resolver ({_NO_DIG}; a private DNS "
                         "view passes here too).")
        self.assertIn(f"{_HOST} at the address this machine's resolver chose presents",
                      self._line(proc, "Certificate"))
        self.assertIn(f"POST {_URL} at the address this machine's resolver chose with no token",
                      self._line(proc, "Route"))

    def test_the_system_resolver_failing_or_giving_a_private_address_fails_dns(self):
        proc = self._run(_HOST, dig=False, STUB_RESOLVE_EXIT="6")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self._line(proc, "DNS"),
                         f"FAIL  DNS: {_HOST} does not resolve with this machine's own resolver ({_NO_DIG}). "
                         f"{_DNS_FIX}")
        for address in ("10.1.2.3", "::ffff:10.1.2.3", "fd00::5"):
            with self.subTest(address=address):
                proc = self._run(_HOST, dig=False, STUB_RESOLVE_IP=address)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertEqual(self._line(proc, "DNS"),
                                 f"FAIL  DNS: this machine's own resolver gives the non-public address {address} "
                                 f"for {_HOST} ({_NO_DIG}), and Microsoft cannot reach it. {_DNS_FIX}")
                self.assertEqual(self._line(proc, "Certificate"),
                                 "SKIP  Certificate: not checked, because the DNS check failed.")

    def test_without_dig_behind_a_proxy_a_failed_lookup_says_it_cannot_tell(self):
        proc = self._run(_HOST, dig=False, STUB_RESOLVE_EXIT="6", HTTPS_PROXY=_PROXY)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(
            self._line(proc, "DNS"),
            f"FAIL  DNS: this machine's own resolver does not resolve {_HOST} ({_NO_DIG}), and with HTTPS_PROXY set "
            "that can mean only that this network resolves names through its proxy: this check cannot tell. Fix: "
            "install dig, or run this check from a machine with direct DNS.",
        )
        self.assertEqual(self._line(proc, "Route"), "SKIP  Route: not checked, because the DNS check failed.")

    def test_a_silent_public_resolver_falls_back_and_says_it_was_asked(self):
        proc = self._run(_HOST, STUB_DIG_EXIT="9", STUB_DIG_A=";; communications error to 8.8.8.8#53: timed out\\n",
                         STUB_RESOLVE_IP="198.51.100.7", STUB_REMOTE_IP="198.51.100.7")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(
            self._line(proc, "DNS"),
            f"PASS  DNS: {_HOST} resolves to 198.51.100.7 with this machine's own resolver ({_DIG_SILENT}; a private "
            "DNS view passes here too).",
        )
        self.assertNotIn("no public resolver was asked", proc.stdout)
        self.assertNotIn("--resolve", proc.calls)

    # --- proxy and trust store -------------------------------------------

    def test_a_proxy_that_carried_the_request_is_named_and_nothing_is_said_to_go_to_the_pin(self):
        for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            with self.subTest(name=name):
                proc = self._run(_HOST, STUB_DIG_A=f"{_PIN}\\n203.0.113.11\\n", STUB_REMOTE_IP=_PROXY_IP,
                                 **{name: _PROXY})
                self.assertEqual(proc.returncode, 0, proc.stdout)
                through = f"through the proxy that {name} names, which picks the address itself"
                self.assertEqual(
                    self._line(proc, "DNS"),
                    f"PASS  DNS: {_HOST} resolves to {_PIN} 203.0.113.11 at the public resolver 8.8.8.8; {name} is "
                    "set, and the proxy it names picks the address for the remaining checks.",
                )
                self.assertEqual(self._line(proc, "Certificate"),
                                 f"PASS  Certificate: {_HOST} {through} presents a certificate that is valid for "
                                 "the name and chains to a root this machine trusts.")
                self.assertIn(f"POST {_URL} {through} with no token", self._line(proc, "Route"))
                self.assertNotIn(f"at {_PIN}", proc.stdout)
                self.assertNotIn(f"go to {_PIN}", proc.stdout)

    def test_a_proxy_variable_curl_did_not_use_ends_pinned_and_says_so(self):
        # HTTPS_PROXY with the host in NO_PROXY: curl connects to the pinned address and reports it.
        proc = self._run(_HOST, HTTPS_PROXY=_PROXY, NO_PROXY=_HOST, STUB_REMOTE_IP=_PIN)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn(f"--resolve {_HOST}:443:{_PIN} ", proc.calls)
        self.assertEqual(self._line(proc, "DNS"),
                         f"PASS  DNS: {_HOST} resolves to {_PIN} at the public resolver 8.8.8.8; the remaining "
                         f"checks go to {_PIN}.")
        self.assertEqual(self._line(proc, "Certificate"),
                         f"PASS  Certificate: {_HOST} {_AT_PIN} presents a certificate that is valid for the name "
                         "and chains to a root this machine trusts.")
        self.assertIn(f"POST {_URL} {_AT_PIN} with no token", self._line(proc, "Route"))
        self.assertNotIn("proxy", proc.stdout)

    def test_the_pin_is_passed_whatever_proxy_variable_is_set(self):
        proc = self._run(_HOST, HTTPS_PROXY=_PROXY, STUB_REMOTE_IP=_PROXY_IP)
        self.assertIn(f"--resolve {_HOST}:443:{_PIN} ", proc.calls)

    def test_a_proxy_that_cannot_be_reached_is_blamed_not_the_load_balancer(self):
        for code, said in (("7", "Failed to connect to proxy.example.com port 3128 after 0 ms: Couldn't connect to server"),
                           ("28", "Connection timed out after 10001 milliseconds")):
            with self.subTest(code=code):
                proc = self._probe_fail(code, f"curl: ({code}) {said}", HTTPS_PROXY=_PROXY, STUB_REMOTE_IP="")
                self.assertEqual(
                    self._line(proc, "Certificate"),
                    f"FAIL  Certificate: the HTTPS request did not get through the proxy that HTTPS_PROXY names: "
                    f"{said}. This says nothing about the load balancer. Fix: check that proxy, or run this check "
                    f"from a machine that reaches {_HOST} directly.",
                )
                self.assertIn("HTTPS_PROXY is set, and the proxy it names picks the address",
                              self._line(proc, "DNS"))
                self.assertEqual(self._line(proc, "Expiry"), _SKIP_EXPIRY)
                self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)

    def test_without_dig_a_proxy_that_carried_the_request_is_named(self):
        proc = self._run(_HOST, dig=False, HTTPS_PROXY=_PROXY, STUB_RESOLVE_IP="198.51.100.7", STUB_REMOTE_IP=_PROXY_IP)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn(f"{_HOST} through the proxy that HTTPS_PROXY names, which picks the address itself presents",
                      self._line(proc, "Certificate"))
        proc = self._run(_HOST, dig=False, HTTPS_PROXY=_PROXY, NO_PROXY=_HOST, STUB_RESOLVE_IP="198.51.100.7",
                         STUB_REMOTE_IP="198.51.100.7")
        self.assertIn(f"{_HOST} at 198.51.100.7, the address this machine's resolver chose presents",
                      self._line(proc, "Certificate"))

    def test_a_custom_trust_store_is_said_on_the_certificate_line(self):
        for name in ("CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
            with self.subTest(name=name):
                remark = f" {name} is set, so a custom trust store judged this, which a public client does not have."
                proc = self._run(_HOST, **{name: "/etc/corp/ca.pem"})
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertTrue(self._line(proc, "Certificate").endswith("a root this machine trusts." + remark))
                proc = self._probe_fail("60", "curl: (60) SSL certificate problem: self-signed certificate",
                                        **{name: "/etc/corp/ca.pem"})
                self.assertTrue(self._line(proc, "Certificate").endswith("intermediate certificates." + remark))
        self.assertNotIn("custom trust store", self._run(_HOST).stdout)

    # --- certificate -----------------------------------------------------

    def test_a_certificate_curl_refuses_fails_and_the_route_is_skipped(self):
        for code, said in (("60", "SSL certificate problem: self-signed certificate"),
                           ("51", "SSL: no alternative certificate subject name matches target host name")):
            with self.subTest(code=code):
                proc = self._probe_fail(code, f"curl: ({code}) {said}\\nMore details here", STUB_CERTS="")
                self.assertEqual(
                    self._line(proc, "Certificate"),
                    f"FAIL  Certificate: curl does not accept the certificate {_HOST} {_AT_PIN} presents: {said}. "
                    f"Fix: serve a certificate issued for {_HOST} by a public certificate authority, with its "
                    "intermediate certificates.",
                )
                self.assertTrue(self._line(proc, "Expiry").startswith("PASS  "), proc.stdout)
                self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)
                self.assertEqual(proc.stdout.splitlines()[-1], "1" + _FAILED)
                self.assertIn(f"openssl s_client -connect {_PIN}:443 -servername {_HOST}\n", proc.calls)

    def test_an_expired_certificate_fails_both_certificate_and_expiry(self):
        if self.expired is None:
            self.skipTest("this openssl does not sign a certificate that has already ended")
        proc = self._probe_fail("60", "curl: (60) SSL certificate problem: certificate has expired",
                                STUB_CERTS="", STUB_CERT=str(self.expired))
        self.assertTrue(self._line(proc, "Certificate").startswith(
            f"FAIL  Certificate: curl does not accept the certificate {_HOST} {_AT_PIN} presents: SSL certificate "
            "problem: certificate has expired. Fix: "), proc.stdout)
        self.assertRegex(self._line(proc, "Expiry"),
                         r"^FAIL  Expiry: the certificate ends on .+ GMT, which is past or within 14 days\. Fix: ")
        self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)
        self.assertEqual(proc.stdout.splitlines()[-1], "2" + _FAILED)

    def test_curls_error_line_is_found_behind_a_warning(self):
        proc = self._probe_fail("60", "Warning: unknown --write-out variable: 'certs'\\n"
                                      "curl: (60) SSL certificate problem: self-signed certificate", STUB_CERTS="")
        self.assertIn("presents: SSL certificate problem: self-signed certificate. Fix:", self._line(proc, "Certificate"))

    def test_no_connection_fails_the_certificate_and_skips_the_rest(self):
        proc = self._probe_fail("7", "curl: (7) Failed to connect to teams.example.com port 443 after 3 ms: Couldn't connect to server")
        self.assertEqual(
            self._line(proc, "Certificate"),
            f"FAIL  Certificate: no connection to {_HOST} {_AT_PIN} on port 443: Failed to connect to "
            "teams.example.com port 443 after 3 ms: Couldn't connect to server. Fix: check that the load balancer "
            "listens on 443 at that address and that no firewall blocks this machine.",
        )
        self.assertEqual(self._line(proc, "Expiry"), _SKIP_EXPIRY)
        self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)
        self.assertNotIn("s_client", proc.calls)

    def test_a_timeout_names_its_stage_when_curl_does(self):
        fix = (" Fix: check that the load balancer answers on 443 at that address and that no firewall drops this "
               "machine's packets, then run this again.")
        for said, stage in (("Failed to connect to teams.example.com port 443 after 10002 ms: Timeout was reached",
                             " while connecting"),
                            ("Connection timed out after 10001 milliseconds", " while connecting"),
                            ("SSL connection timeout", " during the TLS handshake"),
                            ("Operation timed out after 20001 milliseconds with 0 bytes received", "")):
            with self.subTest(said=said):
                proc = self._probe_fail("28", f"curl: (28) {said}")
                self.assertEqual(
                    self._line(proc, "Certificate"),
                    f"FAIL  Certificate: the HTTPS request to {_HOST} {_AT_PIN} timed out{stage}: {said}.{fix}",
                )
                self.assertEqual(self._line(proc, "Expiry"), _SKIP_EXPIRY)
                self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)

    def test_a_timeout_after_the_handshake_still_judges_the_certificate_it_was_handed(self):
        # curl 7.88 and later reports the chain it saw even when the answer never came.
        proc = self._run(_HOST, STUB_CURL_EXIT="28", STUB_CERTS_ON_FAILURE=str(self.certs[14]),
                         STUB_CURL_STDERR="curl: (28) Operation timed out after 20001 milliseconds with 0 bytes received")
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(self._line(proc, "Expiry").startswith("FAIL  Expiry: the certificate ends on "), proc.stdout)
        self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)
        self.assertEqual(proc.stdout.splitlines()[-1], "2" + _FAILED)
        self.assertNotIn("s_client", proc.calls)

    def test_a_failed_handshake_has_its_own_line(self):
        said = "OpenSSL SSL_connect: SSL_ERROR_SYSCALL in connection to teams.example.com:443"
        proc = self._probe_fail("35", f"curl: (35) {said}")
        self.assertEqual(
            self._line(proc, "Certificate"),
            f"FAIL  Certificate: the TLS handshake with {_HOST} {_AT_PIN} failed: {said}. Fix: check that the HTTPS "
            "listener has a certificate attached; a managed certificate serves only once its status is active.",
        )
        self.assertEqual(self._line(proc, "Expiry"), _SKIP_EXPIRY)
        self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)

    def test_any_other_curl_failure_claims_nothing_about_the_certificate(self):
        for code, said in (("52", "Empty reply from server"), ("56", "Recv failure: Connection reset by peer"),
                           ("6", "Could not resolve host: teams.example.com")):
            with self.subTest(code=code):
                proc = self._probe_fail(code, f"curl: ({code}) {said}")
                self.assertEqual(
                    self._line(proc, "Certificate"),
                    f"FAIL  Certificate: the HTTPS request to {_HOST} {_AT_PIN} did not complete: {said}. Fix: act "
                    "on curl's message and run this again.",
                )
                self.assertEqual(self._line(proc, "Expiry"), _SKIP_EXPIRY)
                self.assertEqual(self._line(proc, "Route"), _SKIP_ROUTE)

    # --- expiry ----------------------------------------------------------

    def test_expiry_turns_between_fourteen_and_fifteen_days(self):
        for source in ("STUB_CERTS", "STUB_CERT"):
            with self.subTest(source=source):
                other = {"STUB_CERTS": ""} if source == "STUB_CERT" else {}
                proc = self._run(_HOST, **{**other, source: str(self.certs[15])})
                self.assertEqual(proc.returncode, 0, proc.stdout)
                proc = self._run(_HOST, **{**other, source: str(self.certs[14])})
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertRegex(
                    self._line(proc, "Expiry"),
                    r"^FAIL  Expiry: the certificate ends on .+ GMT, which is past or within 14 days\. Fix: renew or "
                    r"replace it; if it is a managed certificate, find out why its renewal has not happened\.$",
                )
                self.assertTrue(self._line(proc, "Route").startswith("PASS  "), "a near-expiry certificate hid the route check")

    def test_an_older_curl_has_openssl_read_the_certificate_from_the_same_address(self):
        proc = self._run(_HOST, STUB_CERTS="")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn(f"openssl s_client -connect {_PIN}:443 -servername {_HOST}\n", proc.calls)
        proc = self._run(_HOST, dig=False, STUB_CERTS="")
        self.assertIn(f"openssl s_client -connect {_HOST}:443 -servername {_HOST}\n", proc.calls)

    def test_a_certificate_openssl_cannot_read_fails_expiry(self):
        proc = self._run(_HOST, STUB_CERTS="", STUB_CERT="")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(
            self._line(proc, "Expiry"),
            f"FAIL  Expiry: openssl could not read the certificate from {_PIN}:443 within 20 seconds, so its end date "
            f"is unknown. Fix: run 'openssl s_client -connect {_PIN}:443 -servername {_HOST}' and read its error.",
        )

    def test_an_openssl_that_hangs_is_killed_at_the_bound(self):
        proc = self._run(_HOST, STUB_CERTS="", STUB_SCLIENT_SLEEP="40", CHECK_TEAMS_OPENSSL_TIMEOUT_SECONDS="1")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertLess(proc.elapsed, 20, "the openssl read was not bounded")
        self.assertTrue(self._line(proc, "Expiry").startswith(
            f"FAIL  Expiry: openssl could not read the certificate from {_PIN}:443 within 1 seconds, so its end date "
            "is unknown. Fix: "), proc.stdout)
        self.assertTrue(self._line(proc, "Route").startswith("PASS  "), proc.stdout)

    def test_behind_a_proxy_an_unreadable_certificate_blames_the_route_not_the_server(self):
        proc = self._run(_HOST, STUB_CERTS="", STUB_CERT="", HTTPS_PROXY=_PROXY, STUB_REMOTE_IP=_PROXY_IP)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(
            self._line(proc, "Expiry"),
            f"FAIL  Expiry: openssl could not read the certificate from {_PIN}:443 within 20 seconds, so its end date "
            "is unknown. openssl does not use the proxy that HTTPS_PROXY names and connects directly, so this can be "
            f"this machine's route and says nothing about the server. Fix: run this check from a machine that "
            f"reaches {_HOST} without a proxy.",
        )

    def test_behind_a_proxy_a_date_openssl_read_says_it_was_read_directly(self):
        note = f" openssl read it directly from {_PIN}:443, not through the proxy that HTTPS_PROXY names."
        proc = self._run(_HOST, STUB_CERTS="", HTTPS_PROXY=_PROXY, STUB_REMOTE_IP=_PROXY_IP)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertRegex(self._line(proc, "Expiry"),
                         r"^PASS  Expiry: the certificate is good until .+ GMT, more than 14 days from now\." + re.escape(note) + "$")
        proc = self._run(_HOST, STUB_CERTS="", STUB_CERT=str(self.certs[14]), HTTPS_PROXY=_PROXY, STUB_REMOTE_IP=_PROXY_IP)
        self.assertTrue(self._line(proc, "Expiry").endswith("has not happened." + note), proc.stdout)
        # The probe's own certificate came through the proxy, and a direct run reads from where it connected.
        for env in ({"HTTPS_PROXY": _PROXY, "STUB_REMOTE_IP": _PROXY_IP}, {"STUB_CERTS": ""},
                    {"STUB_CERTS": "", "HTTPS_PROXY": _PROXY, "NO_PROXY": _HOST}):
            with self.subTest(env=env):
                self.assertNotIn("openssl read it directly", self._run(_HOST, **env).stdout)

    def test_the_openssl_read_leaves_no_process_behind(self):
        command, env, _ = self._prepare(_HOST, STUB_CERTS="")
        proc = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        self.assertEqual(proc.wait(timeout=60), 0)
        self.assertTrue(self._group_is_empty(proc.pid), "a watchdog or its sleep outlived the run")

    def test_fast_openssl_reads_do_not_race_the_watchdog_teardown(self):
        for attempt in range(10):
            with self.subTest(attempt=attempt):
                command, env, _ = self._prepare(_HOST, STUB_CERTS="", HTTPS_PROXY=_PROXY, STUB_REMOTE_IP=_PROXY_IP)
                started = time.monotonic()
                proc = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, start_new_session=True)
                stdout, stderr = proc.communicate(timeout=30)
                elapsed = time.monotonic() - started
                self.assertEqual(proc.returncode, 0, stdout + stderr)
                self.assertIn("PASS  Expiry: the certificate is good until ", stdout)
                self.assertLess(elapsed, 10, "a fast openssl read waited out the watchdog timeout")
                self.assertTrue(self._group_is_empty(proc.pid), "a watchdog or its sleep outlived the run")

    def test_a_terminated_run_takes_openssl_and_the_watchdog_along(self):
        command, env, log = self._prepare(_HOST, STUB_CERTS="", STUB_SCLIENT_SLEEP="40")
        proc = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            deadline = time.monotonic() + 30
            while "s_client" not in log.read_text():
                self.assertLess(time.monotonic(), deadline, "the run never reached openssl")
                time.sleep(0.05)
            time.sleep(0.3)
            os.kill(proc.pid, signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=15), 143)
            self.assertTrue(self._group_is_empty(proc.pid), "openssl or the watchdog outlived a terminated run")
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def test_a_timeout_override_that_is_not_whole_seconds_is_a_usage_error(self):
        for value in ("abc", "0", "00", "1.5", "-1", " 5", "5s"):
            with self.subTest(value=value):
                proc = self._run(_HOST, CHECK_TEAMS_OPENSSL_TIMEOUT_SECONDS=value)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertEqual(proc.stdout, "")
                self.assertIn(f"CHECK_TEAMS_OPENSSL_TIMEOUT_SECONDS is '{value}', and it must be a whole number of "
                              "seconds above 0.", proc.stderr)
                self.assertEqual(proc.calls, "")
        self.assertEqual(self._run(_HOST, CHECK_TEAMS_OPENSSL_TIMEOUT_SECONDS="7").returncode, 0)

    # --- route -----------------------------------------------------------

    def test_another_servers_401_names_its_challenge(self):
        for headers, shown in (('HTTP/2 401\\r\\nwww-authenticate: Basic realm="corp"\\r\\n\\r\\n', "'Basic realm=\"corp\"'"),
                               ('HTTP/2 401\\r\\nwww-authenticate: Bearer error="invalid_token"\\r\\n\\r\\n',
                                "'Bearer error=\"invalid_token\"'"),
                               ("HTTP/2 401\\r\\n\\r\\n", "'none'")):
            with self.subTest(shown=shown):
                line = self._route_fail("401", headers)
                self.assertIn(f"got 401 from another server: its challenge is {shown}, and the receiver's is "
                              f"'{_CHALLENGE}'. An authenticating proxy in front of the route is the likely cause.", line)
                self.assertIn("Fix: exempt /api/v1/teams/events from that proxy", line)

    def test_what_a_server_sent_is_printed_as_bounded_printable_ascii(self):
        hostile = "Basic \\x1b[31mred\\x1b[0m\\x07\\xc3\\xa9" + "A" * 400
        line = self._route_fail("401", f"HTTP/2 401\\r\\nwww-authenticate: {hostile}\\r\\n\\r\\n")
        shown = re.search(r"its challenge is '([^']*)', and the receiver's", line).group(1)
        self.assertEqual(shown, ("Basic [31mred[0m" + "A" * 400)[:200])
        line = self._route_fail("302", "HTTP/2 302\\r\\nlocation: https://evil.example/\\x1b]0;x\\x07" + "B" * 400 + "\\r\\n\\r\\n")
        shown = re.search(r"got a redirect \(302\) to '([^']*)'\. The receiver", line).group(1)
        self.assertEqual(shown, ("https://evil.example/]0;x" + "B" * 400)[:200])
        proc = self._probe_fail("52", "curl: (52) Empty \\x1b[2Jreply " + "C" * 400)
        self.assertNotIn("\x1b", proc.stdout)
        said = re.search(r"did not complete: (.*)\. Fix: act", self._line(proc, "Certificate")).group(1)
        self.assertEqual(said, ("Empty [2Jreply " + "C" * 400)[:200])

    def test_404_means_the_path_is_not_routed(self):
        line = self._route_fail("404")
        self.assertIn("got 404. The path is likely not routed to the receiver, or is rewritten on the way", line)
        self.assertIn(f"Fix: route /api/v1/teams/events on {_HOST} to the Service <agent>-teams-inbound, port 8100, "
                      "with the path unchanged.", line)

    def test_a_success_means_another_backend_answered(self):
        for status in ("200", "202"):
            with self.subTest(status=status):
                line = self._route_fail(status)
                self.assertIn(f"got {status}. The receiver never accepts a request with no token, so another backend "
                              "answered, likely the load balancer's default backend or another application", line)

    def test_a_redirect_names_where_it_points(self):
        line = self._route_fail("302", "HTTP/2 302\\r\\nlocation: https://login.example.com/start\\r\\n\\r\\n")
        self.assertIn("got a redirect (302) to 'https://login.example.com/start'. The receiver never redirects", line)
        self.assertIn("a sign-in page means an authenticating proxy", line)
        line = self._route_fail("301", "HTTP/2 301\\r\\n\\r\\n")
        self.assertIn("got a redirect (301) to 'no Location header'", line)

    def test_403_means_something_in_front_refused(self):
        line = self._route_fail("403")
        self.assertIn("got 403. The receiver refuses a request with no token with 401, so something in front "
                      "refused this one, likely a firewall, a security policy or a source-address rule.", line)

    def test_a_gateway_error_means_no_healthy_receiver(self):
        for status in ("502", "503", "504"):
            with self.subTest(status=status):
                line = self._route_fail(status)
                self.assertIn(f"got {status}. The route exists, and the load balancer has no healthy receiver behind "
                              "it.", line)
                self.assertIn("use a TCP health check on 8100", line)

    def test_any_other_status_is_not_the_receivers_answer(self):
        for status in ("405", "500"):
            with self.subTest(status=status):
                line = self._route_fail(status)
                self.assertIn(f"got {status}, which the receiver does not answer to this request (it answers 401).", line)


if __name__ == "__main__":
    unittest.main()
