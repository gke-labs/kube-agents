"""The Brief and the PR view: render.py's brief.json, the optional health
inputs, and -- when headless Chrome is present -- the pages as a browser
renders them from that document.

The page tests run the shipped script for real (Chrome is present on
ubuntu-latest and skipped with a reason elsewhere): the Brief in each state
the design covers (OUTAGE, DEGRADED storm, DEGRADED setup deaths,
RECOVERING, HEALTHY, a PAST incident opened through the URL) and the PR
view in its three verdicts, plus the not-found page; the Cases page's sorts,
filters and pills; the Grid's window, deep link, markers and the detail a
cell click opens. Every asserted time is America/Toronto.
"""

import contextlib
import copy
import gzip
import html
import io
import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
import urllib.parse
from datetime import datetime, timedelta, timezone

from eval_dashboard import nightly, render

FIXTURE = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_classify" / "incidents.json.gz"
PAGES_JS = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "template" / "pages.js"
CHROME_CANDIDATES = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)
UTC = timezone.utc
CRASHLOOP_TRIO = [
    "case-14",
    "case-18",
    "case-19",
]
# 2026-09-08 12:00Z is 08:00 ET (EDT); the outage began 09-08 09:00Z = 5:00 AM ET.
NOW = "2026-09-08T14:30:00+00:00"
OUTAGE_SINCE = "2026-09-08T09:00:00+00:00"
# The later of the fixture's two setup deaths after SETUP_DEATHS_SINCE: PR
# 339, finished 09-08 10:39:30Z = Tue 6:39 AM ET.
SETUP_DEATHS_SINCE = "2026-09-07T15:00:00+00:00"
SETUP_DEATH_BUILD = "2091000000000000559"
# The one derived run in the fixture (SCHEMA.md, Fixtures): the suite's
# not-evaluated verdict, re-dated into the outage window.
NOT_EVALUATED_BUILD = "2091000000000000609"
SETUP_DEATH_LABEL = "PR #339 at Tue 6:39 AM ET"
HOSTILE_PR = "<<script>script>"
# The poll-timing tests run the page's setInterval this many times faster, so
# two polls fit in a budget of a few virtual seconds (see fast_timers_page).
TIMER_SPEEDUP = 100
# A bare integer literal only: `60 * 1000`, `60_000` or `6e4` would otherwise
# read as 60 or 6 and shrink the budget below to almost nothing.
_REFRESH_MATCH = re.search(r"^\s*refreshMs:\s*(\d+)\s*(?:,|\}|$)", PAGES_JS.read_text(), re.MULTILINE)
if _REFRESH_MATCH is None:
    raise RuntimeError(f"{PAGES_JS}: PAGE.refreshMs is not a bare integer literal; the poll-timing tests cannot derive their budget")
PAGE_REFRESH_MS = int(_REFRESH_MATCH.group(1))
# Boot, then two polls, then half an interval of slack, on the sped-up clock.
TWO_POLLS_BUDGET_MS = (2 * PAGE_REFRESH_MS + PAGE_REFRESH_MS // 2) // TIMER_SPEEDUP
# dom_html's budget when a test names none: boot and the refresh after it;
# the first poll is far outside it unless the page's timers are sped up.
DEFAULT_BUDGET_MS = 3000
# fast_timers_page names its copies with this stem suffix and writes this shim
# into them.
FAST_TIMERS_SUFFIX = "-fast"
FAST_TIMERS_SHIM = ("<script>(() => { const native = window.setInterval;"
                    f" window.setInterval = (fn, ms, ...rest) => native(fn, ms / {TIMER_SPEEDUP}, ...rest); }})();</script>")
# bare_anchor_page names its copies with this stem suffix and writes this
# shim into their <head>, so the page's own script, which runs after it,
# reads #<anchor> from location.hash as it would from a reader's bare-anchor
# link; the URL Chrome is launched on carries no fragment. A fragment-only
# URL resolves against the document's, so a query string on the launch URL
# stays. replaceState fires no hashchange, so the boot renderAll(true) is
# the one render that scrolls. What the shim removes is the fragment on the
# launch URL, the half of the old shape Chrome reads before the page exists;
# the document URL carries the anchor once the shim has run, so Blink's
# end-of-parse fragment step still sees it. Which half stalls is unknown,
# and the flake tracker is the judge of this shape as it was of the last.
BARE_ANCHOR_SUFFIX = "-anchor-"
BARE_ANCHOR_SHIM = '<script>history.replaceState(null, "", "#{anchor}");</script>'
# The first line of the page's own inline script, which follows the shims
# and #app in the document; dom_text's slice ends there.
PAGE_SCRIPT_MARKER = "<script>\n/* The Brief"
# What Chrome's URL parser removes from both ends of its input before it
# parses (WHATWG URL, "basic URL parser", step 1: C0 controls and space),
# besides tab, CR and LF anywhere. CPython's urlsplit removes the same
# three anywhere and the leading run only; it keeps a trailing run, so
# "#gate " is `gate ` to Python and `gate` to Chrome. launched_anchor trims
# the URL the way Chrome does before it parses, and every reading of a
# launched URL's anchor goes through it.
URL_C0_CONTROL_OR_SPACE = "".join(map(chr, range(0x21)))
# The Brief's bare view anchors (#gate, #agent), each the id of a section
# and the fragment a reader's old links carry. dom_html refuses one on the
# launch URL on every budget: that shape is the one constant across every
# recorded stall of headless Chrome on CI (#2202, #2227, #2278), and no fix
# that kept it has held. The guard knows these two ids, not every id on the
# page; no other call in the suite names an element in a fragment.
def brief_view_anchors(pages_js: str) -> frozenset:
    """PAGE.views' values from pages.js's text, a flat object of quoted
    strings. Any other shape raises, so a reshaped literal fails the import
    rather than the guard: the match cannot cross a nested brace, where one
    stopping at the first `}` would read a nested value's first strings as
    the anchors, keep the import quiet, and let the views after it reach
    Chrome as bare fragments."""
    match = re.search(r"^\s*views:\s*\{([^{}]*)\}", pages_js, re.MULTILINE)
    if match is None:
        raise RuntimeError(f"{PAGES_JS}: PAGE.views is not a flat object literal; dom_html cannot tell a bare view anchor")
    anchors = frozenset(re.findall(r'"([^"]+)"', match.group(1)))
    if not anchors:
        raise RuntimeError(f"{PAGES_JS}: PAGE.views names no quoted view; dom_html cannot tell a bare view anchor")
    return anchors


BRIEF_VIEW_ANCHORS = brief_view_anchors(PAGES_JS.read_text())


def night_part_words(pages_js: str) -> dict:
    """PAGE.nightPartWords from pages.js's text, a flat object of quoted
    or bare keys to quoted words."""
    match = re.search(r"^\s*nightPartWords:\s*\{([^{}]*)\}", pages_js, re.MULTILINE)
    if match is None:
        raise RuntimeError(f"{PAGES_JS}: PAGE.nightPartWords is not a flat object literal")
    return dict(re.findall(r'"?([\w-]+)"?\s*:\s*"([^"]*)"', match.group(1)))


class NightPartWordsTest(unittest.TestCase):
    def test_the_pages_part_words_are_nightly_py_s(self):
        # pages.js carries a hand copy of nightly.PART_WORDS; a part added to
        # one alone would render as its raw id on the Nightly page.
        self.assertEqual(night_part_words(PAGES_JS.read_text()), dict(nightly.PART_WORDS))
# The Cases page's one polled call, in
# test_cases_page_sorts_filters_and_the_hash_highlight: a row fragment,
# the bare case name, under boot and two polls on the page's real clock.
# The element it scrolls to is id="case-<name>" (pages.js renders the row
# and reads the hash through linkState's caseHash), so Chrome's native
# anchor matches nothing and the call has no stall on record. The call
# site and DomHtmlGuardTest's kept list read these two names, not copies.
# The row is one the Cases test adds itself: with the fixture's case ids all
# `case-NN`, a fixture row's bare name would read as an element id to the guard.
CASES_ROW_ANCHOR = "#old-failure-case"
CASES_TWO_POLLS_BUDGET_MS = 130000
# Below this the page may not finish booting inside the budget, and the
# scroll-once test would pass or fail on load time rather than on the poll.
MIN_TWO_POLLS_BUDGET_MS = 1000
if TWO_POLLS_BUDGET_MS < MIN_TWO_POLLS_BUDGET_MS:
    raise RuntimeError(
        f"two polls of PAGE.refreshMs={PAGE_REFRESH_MS} at TIMER_SPEEDUP={TIMER_SPEEDUP} give a "
        f"{TWO_POLLS_BUDGET_MS} ms budget, under {MIN_TWO_POLLS_BUDGET_MS} ms; lower TIMER_SPEEDUP"
    )


# The scorer's marker-led reason for a delegation-ceiling repetition (#1874);
# test_eval_dashboard_classify.py pins the literal against the scorer.
# The scorer's marker-led reason for a repetition set aside as not independent (#4658).
NOT_INDEPENDENT_REASON = "KUBE_AGENTS_NOT_INDEPENDENT: the repetition was not independent of an earlier one, so it is set aside rather than graded (cards t_1a2b3c4d, which an earlier run's purge owed, were still on the board when this run started)"
CEILING_REASON = "KUBE_AGENTS_DELEGATION_CEILING: the harness's delegation wait ran out before any delegated card delivered a result, so the record holds the acknowledgement alone and nothing to grade (delegated tasks did not finish within 2700s: t_2282937f (running))"


def health_module_advice():
    from eval_dashboard import health as health_module

    return health_module.ADVICE_CEILING


def health_doc(state="OUTAGE", **overrides):
    doc = {
        "schema_version": 1, "state": state,
        "condition": "shared_break" if state == "OUTAGE" else None,
        "since": OUTAGE_SINCE if state != "GREEN" else "2026-09-06T01:00:00+00:00",
        "cause": "shared fixture/environment break: " + ", ".join(CRASHLOOP_TRIO) if state == "OUTAGE" else "",
        "failing_cases": list(CRASHLOOP_TRIO) if state == "OUTAGE" else [],
        "tracking_issues": ["#1278"] if state == "OUTAGE" else [],
        "incident": {"prs": [340, 322], "runs": 6, "window_start": None, "window_end": None},
        "evidence": [], "advice": "Don't retest yet; the failing cases share a cause. Tracking: #1278",
        "recovering": False, "stale": False,
        "metrics": {"window_hours": 24, "full_runs": 10},
        "generated_at": NOW,
    }
    doc.update(overrides)
    return doc


def history_lines(*docs):
    return "\n".join(json.dumps(d) for d in docs) + "\n"


def load_fixture():
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def chrome() -> str | None:
    for candidate in CHROME_CANDIDATES:
        path = shutil.which(candidate) or (candidate if pathlib.Path(candidate).exists() else None)
        if path:
            return path
    return None


def render_to(tmp, data, health=None, history=None, extra_args=()):
    """Run the CLI; returns the out-dir."""
    root = pathlib.Path(tmp)
    root.mkdir(parents=True, exist_ok=True)
    (root / "data.json").write_text(json.dumps(data))
    # --repo-root points at a directory that is not a git checkout, so the
    # merges block depends on the test, not on where the suite runs.
    argv = ["--data", str(root / "data.json"), "--out-dir", str(root / "out"), "--repo-root", str(root),
            "--notes", str(root / "no-notes.yaml"), "--events", str(root / "no-events.yaml")]
    if health is not None:
        (root / "health.json").write_text(json.dumps(health))
        argv += ["--health", str(root / "health.json")]
    if history is not None:
        (root / "health-history.jsonl").write_text(history)
        argv += ["--health-history", str(root / "health-history.jsonl")]
    argv += list(extra_args)
    with contextlib.redirect_stdout(io.StringIO()):
        render.main(argv)
    return root / "out"


def strict_date_parse_page(page: pathlib.Path) -> pathlib.Path:
    """A copy of the rendered page whose Date.parse rejects a no-colon
    ±HHMM offset. V8 (Chrome, the only engine these tests drive) accepts
    one; ECMA-262's date-time format does not, and the engines that follow
    it return NaN. The copy stands in for those engines."""
    shim = ('<script>(() => { const native = Date.parse; '
            'Date.parse = (text) => (/[+-]\\d{4}$/.test(String(text)) ? NaN : native(text)); })();</script>')
    copy = page.with_name(page.stem + "-strict" + page.suffix)
    copy.write_text(page.read_text().replace("<head>", "<head>" + shim, 1))
    return copy


def launched_anchor(url: str) -> str:
    """The anchor Chrome reads from ``url``: the URL trimmed of C0 controls
    and spaces at both ends, as Chrome trims its input, then parsed and its
    fragment percent-decoded, as Chrome's anchor step and pages.js decode.
    dom_html's guard and DomHtmlGuardTest's assertions on a launched URL
    all read the anchor through this one function, so Python's parse and
    Chrome's are reconciled in one place: the next way the two disagree
    is fixed here, not found again in a guard that reads one of them."""
    return urllib.parse.unquote(urllib.parse.urlparse(url.strip(URL_C0_CONTROL_OR_SPACE)).fragment)


def dom_html(page: pathlib.Path, query: str = "", fragment: str = "", budget_ms: int = DEFAULT_BUDGET_MS) -> str:
    """The whole document after the script ran, via headless Chrome. From
    file:// every fetch fails, which is the condition a host that answers
    an XHR with a login redirect puts the pages in. ``budget_ms`` is the
    virtual time the page is given; timers fire inside it, so a budget past
    PAGE.refreshMs runs the poll too. A bare view anchor (#gate) is refused
    on every budget: the Brief's view anchors reach Chrome's launch URL
    from no call. The guard reads the URL it is about to launch as Chrome
    reads it (launched_anchor), not the ``fragment`` argument, so a `#`
    inside ``query``, a percent-encoded anchor (#%67ate) and a trailing
    space or C0 control Chrome trims off (`#gate `), each of which Chrome
    reads as the anchor, are refused too. A test that needs the bare-anchor
    path sets the hash from inside the page with bare_anchor_page."""
    url = page.as_uri() + (f"?{query}" if query else "") + fragment
    anchor = launched_anchor(url)
    if anchor in BRIEF_VIEW_ANCHORS:
        written = url.partition("#")[2]
        raise ValueError(
            f"#{anchor} (written {written!r}): a bare view anchor on Chrome's launch URL is the shape in every stall of headless Chrome "
            f"on CI (#2227, #2278) and is refused on every budget, however it reaches the URL; "
            f"use #view={anchor}, or bare_anchor_page(page, {anchor!r})"
        )
    result = subprocess.run(
        [chrome(), "--headless", "--disable-gpu", "--no-sandbox", f"--virtual-time-budget={budget_ms}", "--dump-dom", url],
        capture_output=True, text=True, timeout=90, check=False,
    )
    return result.stdout


def scroll_counting_page(page: pathlib.Path) -> pathlib.Path:
    """A copy of the rendered page whose scrollIntoView records each call
    on <body data-scrolls>, which --dump-dom serialises."""
    shim = ("<script>Element.prototype.scrollIntoView = function () {"
            " document.body.dataset.scrolls = String(Number(document.body.dataset.scrolls || 0) + 1); };</script>")
    copy = page.with_name(page.stem + "-scrolls" + page.suffix)
    copy.write_text(page.read_text().replace("<head>", "<head>" + shim, 1))
    return copy


def scrolls(html: str) -> "re.Match[str] | None":
    """The scroll count a scroll_counting_page recorded, or None when
    nothing scrolled."""
    return re.search(r'<body[^>]*data-scrolls="(\d+)"', html)


def fast_timers_page(page: pathlib.Path) -> pathlib.Path:
    """A copy of the rendered page whose setInterval runs TIMER_SPEEDUP
    times faster, so the poll every PAGE.refreshMs fires inside a short
    virtual-time budget. A budget spanning real polls (130 s) on a URL whose
    fragment names an element on the page (#gate) intermittently stalled
    headless Chrome's virtual clock on CI until the wall-clock timeout. The
    sped-up clock alone did not remove the stall: #gate under
    TWO_POLLS_BUDGET_MS stalled the same way, and then #gate on the default
    budget, the first poll outside it, stalled too. So no call puts a bare
    view anchor on the launch URL, whatever the budget: dom_html refuses
    one, and bare_anchor_page sets the hash from inside the page instead."""
    copy = page.with_name(page.stem + FAST_TIMERS_SUFFIX + page.suffix)
    copy.write_text(page.read_text().replace("<head>", "<head>" + FAST_TIMERS_SHIM, 1))
    return copy


def bare_anchor_page(page: pathlib.Path, anchor: str) -> pathlib.Path:
    """A copy of the rendered page that puts the bare view anchor ``anchor``
    (a PAGE.views value: "gate", "agent") on its own URL with
    history.replaceState before the page's script runs, so linkState reads
    it as it reads a reader's `#gate` link while the URL handed to Chrome
    carries no fragment (BARE_ANCHOR_SHIM says what that does and does not
    remove). A fragment that is not a view anchor is passed to dom_html as
    a fragment instead."""
    anchor = anchor.lstrip("#")
    if anchor not in BRIEF_VIEW_ANCHORS:
        raise ValueError(f"#{anchor} is not a bare view anchor ({', '.join(sorted(BRIEF_VIEW_ANCHORS))}); pass it to dom_html as a fragment")
    copy = page.with_name(page.stem + BARE_ANCHOR_SUFFIX + anchor + page.suffix)
    copy.write_text(page.read_text().replace("<head>", "<head>" + BARE_ANCHOR_SHIM.format(anchor=anchor), 1))
    return copy


def dom_text(page: pathlib.Path, query: str = "", fragment: str = "") -> str:
    """The page's #app innerHTML after the script ran."""
    html = dom_html(page, query, fragment)
    start = html.find('<div id="app">')
    # Slice up to the page's own inline script (its first comment line), not
    # the first <script> tag: an injected tag inside #app must stay visible.
    end = html.find(PAGE_SCRIPT_MARKER, start)
    return html[start:end]


def freshness_badge(html: str) -> tuple[str, str]:
    """(class, text) of the header's freshness badge in a rendered document."""
    match = re.search(r'<span id="freshness" class="([^"]*)">([^<]*)</span>', html)
    assert match, "no freshness badge in the document"
    return match.group(1), match.group(2)


CHIP_NAVIGATION_SUFFIX = "-chipnav"
# Clicks the domain chip `slug` after boot, records the fragment, the
# section count and the active chips the click produced on
# <body data-after-chip>, then navigates to the unscoped scenarios view the
# way the sub-nav does. The final DOM shows what the URL says if the chip
# wrote the URL and nothing else.
CHIP_NAVIGATION_SHIM = ('<script>setTimeout(() => {{ document.querySelector(\'button[data-domain="{slug}"]\').click(); '
                        'setTimeout(() => {{ document.body.dataset.afterChip = location.hash + "|" + document.querySelectorAll(".sec[id^=domain-]").length '
                        '+ "|" + [...document.querySelectorAll("button[data-domain].on")].map((b) => b.dataset.domain).join(","); '
                        'location.hash = "view=scenarios"; }}, 300); }}, 300);</script>')


def chip_navigation_page(page: pathlib.Path, slug: str) -> pathlib.Path:
    copy = page.with_name(page.stem + CHIP_NAVIGATION_SUFFIX + page.suffix)
    copy.write_text(page.read_text().replace("</body>", CHIP_NAVIGATION_SHIM.format(slug=slug) + "</body>", 1))
    return copy


def clock_page(page: pathlib.Path, now_iso: str) -> pathlib.Path:
    """A copy of the rendered page whose wall clock is pinned to
    ``now_iso``, so the badge's age and staleness are the test's, not the
    day the suite happens to run."""
    ms = int(render.iso_ms(now_iso))
    shim = f"<script>Date.now = () => {ms};</script>"
    copy = page.with_name(page.stem + "-clock" + page.suffix)
    copy.write_text(page.read_text().replace("<head>", "<head>" + shim, 1))
    return copy


def inline_blob(html: str, element_id: str):
    """The parsed JSON of a page's ``<script type="application/json">``
    data element, or None when the page carries none by that id."""
    match = re.search(rf'<script type="application/json" id="{element_id}">(.*?)</script>', html, re.DOTALL)
    return json.loads(match.group(1)) if match else None


class HealthInputsTest(unittest.TestCase):
    def test_normalize_defaults_every_field_and_rejects_unknown_states(self):
        self.assertIsNone(render.normalize_health(None))
        self.assertIsNone(render.normalize_health([]))
        self.assertIsNone(render.normalize_health({"state": "PURPLE"}))
        minimal = render.normalize_health({"state": "green"})
        self.assertEqual(minimal["state"], "GREEN")
        self.assertEqual(minimal["failing_cases"], [])
        self.assertIsNone(minimal["since"])
        self.assertFalse(minimal["recovering"])
        full = render.normalize_health(health_doc(failing_cases=["a", 3, None], since="not a time"))
        self.assertEqual(full["failing_cases"], ["a"])
        self.assertIsNone(full["since"])
        self.assertEqual(full["tracking_issues"], ["#1278"])
        self.assertEqual(full["incident"]["prs"], [340, 322])
        # The slow-gate note: the five fields the Brief's sentence reads,
        # each defaulted; the rest of the note is not carried.
        self.assertIsNone(minimal["slow"])
        note = {"since": "2026-09-14T18:00:00+00:00", "runs": 5, "median_s": 10984, "baseline_p50_s": 9085, "baseline_days": 7, "max_s": 12836, "infra_reps": 2}
        self.assertEqual(
            render.normalize_health(health_doc("GREEN", slow=note))["slow"],
            {"since": "2026-09-14T18:00:00+00:00", "runs": 5, "median_s": 10984, "baseline_p50_s": 9085, "baseline_days": 7},
        )
        self.assertIsNone(render.normalize_health(health_doc("GREEN", slow={"median_s": "long"}))["slow"]["median_s"])
        self.assertIsNone(render.normalize_health(health_doc("GREEN", slow=[]))["slow"])
        # The rule-8 note, same treatment: the fields the lede reads, and a
        # verdict the page does not know about is dropped rather than shown.
        self.assertIsNone(minimal["pool"])
        note = {"since": "2026-09-08T12:00:00+00:00", "verdict": "BREACH", "measured_at": "2026-09-08T13:23:00+00:00",
                "day": "2026-09-07", "p50_s": 1320, "p95_s": 3660, "waiting_now": True, "over_threshold": 2,
                "threshold_p50_s": 900, "threshold_p95_s": 2700, "free": 0, "total": 30, "cause": "CAPACITY"}
        self.assertEqual(
            render.normalize_health(health_doc("GREEN", pool=note))["pool"],
            {"verdict": "BREACH", "since": "2026-09-08T12:00:00+00:00", "measured_at": "2026-09-08T13:23:00+00:00",
             "day": "2026-09-07", "window_hours": None, "p50_s": 1320, "p95_s": 3660, "waiting_now": True,
             "waiting_since": None, "over_threshold": 2, "threshold_p50_s": 900, "threshold_p95_s": 2700,
             "lease_failures": None, "lease_failures_hours": None},
        )
        # The refusal count and its window reach the page as counts; anything
        # else arrives as null, like the other numbers.
        refused = render.normalize_health(health_doc("GREEN", pool=note | {"lease_failures": 26, "lease_failures_hours": "three"}))["pool"]
        self.assertEqual((26, None), (refused["lease_failures"], refused["lease_failures_hours"]))
        # Dated like every other timestamp the page renders: a string that is
        # not one drops rather than reaching `new Date`.
        self.assertEqual("2026-09-08T16:45:00+00:00", render.normalize_health(health_doc("GREEN", pool=note | {"waiting_since": "2026-09-08T16:45:00+00:00"}))["pool"]["waiting_since"])
        self.assertIsNone(render.normalize_health(health_doc("GREEN", pool=note | {"waiting_since": "this afternoon"}))["pool"]["waiting_since"])
        # Tri-state: the page reads null as "Deck was not read", so a field that
        # is not a real bool has to arrive as null rather than as a truthy string.
        self.assertIsNone(render.normalize_health(health_doc("GREEN", pool=note | {"waiting_now": "yes"}))["pool"]["waiting_now"])
        self.assertIsNone(render.normalize_health(health_doc("GREEN", pool=note | {"verdict": "WEDGED"}))["pool"]["verdict"])
        self.assertIsNone(render.normalize_health(health_doc("GREEN", pool=note | {"p50_s": "ages"}))["pool"]["p50_s"])
        # `day` is printed verbatim, so it is shape-checked and not merely
        # type-checked.
        self.assertIsNone(render.normalize_health(health_doc("GREEN", pool=note | {"day": "yesterday"}))["pool"]["day"])
        self.assertIsNone(render.normalize_health(health_doc("GREEN", pool=[]))["pool"])

    def test_load_health_degrades_on_absent_or_broken_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "health.json"
            self.assertIsNone(render.load_health(path))
            path.write_text("{not json")
            self.assertIsNone(render.load_health(path))
            path.write_text(json.dumps(health_doc()))
            self.assertEqual(render.load_health(path)["state"], "OUTAGE")

    def test_history_reader_skips_bad_lines_and_sorts_by_tick(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "health-history.jsonl"
            self.assertIsNone(render.load_health_history(path), "absent means current state only")
            later = dict(health_doc("GREEN"), tick="2026-09-08T15:00:00+00:00")
            earlier = dict(health_doc(), tick="2026-09-08T09:00:00+00:00")
            no_tick = dict(health_doc(), generated_at="2026-09-08T12:00:00+00:00")
            path.write_text(json.dumps(later) + "\n\n{broken\n" + json.dumps({"state": "MAUVE", "tick": "2026-09-08T10:00:00+00:00"}) + "\n" + json.dumps(no_tick) + "\n" + json.dumps(earlier) + "\n")
            ticks = render.load_health_history(path)
            self.assertEqual([t["tick"] for t in ticks], ["2026-09-08T09:00:00+00:00", "2026-09-08T12:00:00+00:00", "2026-09-08T15:00:00+00:00"])

    def test_incidents_are_runs_of_non_green_ticks(self):
        docs = [
            dict(health_doc("GREEN"), tick="2026-09-07T20:00:00+00:00"),
            dict(health_doc(), tick="2026-09-08T09:00:00+00:00"),
            dict(health_doc(failing_cases=CRASHLOOP_TRIO + ["case-24"]), tick="2026-09-08T10:00:00+00:00"),
            dict(health_doc("DEGRADED", condition="storm", failing_cases=[]), tick="2026-09-08T11:00:00+00:00"),
            dict(health_doc("GREEN"), tick="2026-09-08T12:00:00+00:00"),
            dict(health_doc("DEGRADED", condition="setup_deaths", failing_cases=[], since="2026-09-08T13:00:00+00:00"), tick="2026-09-08T13:00:00+00:00"),
        ]
        normalized = [render.normalize_health(d) for d in docs]
        incidents = render.history_incidents(normalized)
        self.assertEqual(len(incidents), 2)
        first, second = incidents
        self.assertEqual((first["since"], first["until"], first["state"]), (OUTAGE_SINCE, "2026-09-08T12:00:00+00:00", "OUTAGE"))
        self.assertEqual(first["failing_cases"], CRASHLOOP_TRIO + ["case-24"], "the union over the episode")
        self.assertEqual(first["condition"], "storm", "the last condition reported")
        self.assertEqual(first["tracking_issues"], ["#1278"])
        self.assertEqual((second["since"], second["until"], second["condition"]), ("2026-09-08T13:00:00+00:00", None, "setup_deaths"))

    def test_health_at_picks_the_tick_in_force(self):
        docs = [
            dict(health_doc("GREEN"), tick="2026-09-08T08:00:00+00:00"),
            dict(health_doc(), tick="2026-09-08T09:00:00+00:00"),
            dict(health_doc("GREEN"), tick="2026-09-08T12:00:00+00:00"),
        ]
        ticks = [render.normalize_health(d) for d in docs]
        incidents = render.history_incidents(ticks)
        ms = render.iso_ms
        self.assertIsNone(render.health_at(ticks, ms("2026-09-08T07:00:00+00:00"), incidents), "before the first tick")
        at = render.health_at(ticks, ms("2026-09-08T10:30:00+00:00"), incidents)
        self.assertEqual((at["state"], at["since"], at["until"]), ("OUTAGE", OUTAGE_SINCE, "2026-09-08T12:00:00+00:00"))
        self.assertEqual(render.health_at(ticks, ms("2026-09-08T12:20:00+00:00"), incidents)["state"], "GREEN")
        self.assertIsNone(render.health_at(ticks, ms("2026-09-08T13:00:00+00:00"), incidents), "past the last tick's slack: the current verdict applies instead")
        self.assertIsNone(render.health_at(None, ms(NOW)))


class MergesTest(unittest.TestCase):
    def test_a_shallow_checkout_or_a_failing_git_omits_the_block(self):
        def shallow(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="true\n", stderr="")
        self.assertIsNone(render.recent_merges(pathlib.Path("."), render.iso_ms(NOW), runner=shallow))

        def failing(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 128, stdout="", stderr="fatal")
        self.assertIsNone(render.recent_merges(pathlib.Path("."), render.iso_ms(NOW), runner=failing))

        def raising(argv, **kwargs):
            raise OSError("no git")
        self.assertIsNone(render.recent_merges(pathlib.Path("."), render.iso_ms(NOW), runner=raising))
        self.assertIsNone(render.recent_merges(pathlib.Path("."), None))

    def test_the_log_is_parsed_into_pr_numbers(self):
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            if "rev-parse" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="false\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout=(
                "abc123\x1f2026-09-08T08:10:00+00:00\x1ffix(ci): the thing (#1280)\n"
                "def456\x1f2026-09-08T07:00:00+00:00\x1fdocs: no pr number\n"
                "garbage line\n"
            ), stderr="")
        merges = render.recent_merges(pathlib.Path("/repo"), render.iso_ms(NOW), runner=fake)
        self.assertEqual(merges, [
            {"sha": "abc123", "at": "2026-09-08T08:10:00+00:00", "title": "fix(ci): the thing", "pr": 1280},
            {"sha": "def456", "at": "2026-09-08T07:00:00+00:00", "title": "docs: no pr number", "pr": None},
        ])
        self.assertIn("--first-parent", calls[1])
        self.assertTrue(any(a.startswith("--since=2026-09-05T14:30:00") for a in calls[1]))


class BriefDocumentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The roster the fixture week was recorded under (ROSTER_AT_SPLIT), as
        # BrowserTest pins it: the fixture's case ids are not the checkout's.
        cls.roster_patch = unittest.mock.patch.object(render.classify, "admitted_cases", return_value=ROSTER_AT_SPLIT)
        cls.roster_patch.start()
        cls.data = load_fixture()
        cls.data["generated_at"] = NOW
        cls.data["cases"] = [{"name": n, "active": True} for n in CRASHLOOP_TRIO]

    @classmethod
    def tearDownClass(cls):
        cls.roster_patch.stop()

    def test_the_document_shape_and_the_window(self):
        health = render.normalize_health(health_doc())
        brief = render.brief_document(self.data, health, None, None)
        self.assertEqual(brief["run_days"], render.RUN_VIEW_DAYS)
        self.assertEqual(brief["health"]["state"], "OUTAGE")
        self.assertIsNone(brief["history"])
        self.assertIsNone(brief["merges"])
        self.assertIn("case-19", brief["admitted"])
        builds = [r["build"] for r in brief["runs"]]
        self.assertIn("2091000000000000563", builds)
        run_340 = next(r for r in brief["runs"] if r["build"] == "2091000000000000563")
        self.assertEqual(run_340["verdict"], "infra")
        self.assertTrue(run_340["matches_incident"], "classified against the current verdict when there is no history")
        self.assertIsNone(run_340["health_at"])
        self.assertEqual({c["cls"] for c in run_340["cases"] if c["case"] in CRASHLOOP_TRIO}, {"shared"})
        for key in ("pr", "head_sha", "project", "started", "finished", "duration_s", "result", "headline", "lede", "cases", "setup_death", "storm_reps"):
            self.assertIn(key, run_340)

    def test_runs_older_than_the_window_are_left_out(self):
        data = dict(self.data, generated_at="2026-09-30T00:00:00+00:00")
        brief = render.brief_document(data, None, None, None)
        self.assertEqual(brief["runs"], [])

    def test_history_gives_each_run_the_verdict_of_its_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "h.jsonl"
            path.write_text(history_lines(
                dict(health_doc("GREEN"), tick="2026-09-07T20:00:00+00:00"),
                dict(health_doc(), tick="2026-09-08T09:00:00+00:00"),
                dict(health_doc(), tick=NOW),
            ))
            ticks = render.load_health_history(path)
        brief = render.brief_document(self.data, render.normalize_health(health_doc()), ticks, [])
        self.assertEqual(len(brief["history"]["incidents"]), 1)
        self.assertEqual(brief["history"]["ticks"][0]["state"], "GREEN")
        run_340 = next(r for r in brief["runs"] if r["build"] == "2091000000000000563")  # finished 09-08 13:28Z
        self.assertEqual(run_340["health_at"]["state"], "OUTAGE")
        early = next(r for r in brief["runs"] if r["build"] == "2091000000000000552")  # #322, finished 09-08 05:12Z
        self.assertEqual(early["health_at"]["state"], "GREEN")
        before = next(r for r in brief["runs"] if r["build"] == "2091000000000000516")  # #302, finished 09-07 11:30Z, before the history began
        self.assertIsNone(before["health_at"])
        self.assertFalse(before["matches_incident"], "today's outage says nothing about a run that predates the history")
        self.assertEqual(brief["merges"], [])


class RenderedFilesTest(unittest.TestCase):
    def test_all_pages_and_data_files_are_written(self):
        data = load_fixture()
        data["generated_at"] = NOW
        with tempfile.TemporaryDirectory() as tmp:
            out = render_to(tmp, data, health=health_doc())
            names = sorted(p.name for p in out.iterdir())
            self.assertEqual(names, ["brief.json", "cases.html", "data.json", "grid.html", "index.html", "nightly.html", "run.html", "trend.html", "trend.json", "validated.html"])
            brief = json.loads((out / "brief.json").read_text())
            self.assertEqual(brief["health"]["state"], "OUTAGE")
            index = (out / "index.html").read_text()
            self.assertIn('data-page="brief"', index)
            self.assertIn('timeZone: PAGE.tz', index.replace("Object.assign({ timeZone: PAGE.tz }", "timeZone: PAGE.tz"))
            self.assertIn('tz: "America/Toronto"', index)
            self.assertIn("\\u003c", render.bootstrap_json({"x": "<script>"}))
            self.assertNotIn("__PAGES_JS__", index)
            self.assertNotIn("__INLINE_", index)
            self.assertNotIn("__BASE__", index)
            # The logo is inlined twice, tab and header, so the page still
            # makes no request beyond itself.
            logo = render.logo_data_uri()
            self.assertTrue(logo.startswith("data:image/jpeg;base64,/9j/"))
            self.assertIn(f'<link rel="icon" type="image/jpeg" href="{logo}">', index)
            self.assertIn(f'<img class="logo" src="{logo}" alt=""', index)
            self.assertNotIn("__LOGO__", index)
            run_page = (out / "run.html").read_text()
            self.assertIn('data-page="run"', run_page)
            for name in ("grid.html", "cases.html", "nightly.html", "trend.html"):
                page = (out / name).read_text()
                self.assertIn(f'data-page="{name[:-5]}"', page)
                self.assertIn('<a href="index.html" >Brief</a>', page)
                self.assertNotIn("__BASE__", page)
            self.assertFalse((out / "health.json").exists(), "the adjudicator owns health.json")

    def test_each_page_carries_its_data_inline(self):
        # The pages must render with no request beyond themselves (the
        # published host answers an XHR with a login redirect), so brief.json
        # and the verdict travel inside each page as JSON data elements.
        data = load_fixture()
        data["generated_at"] = NOW
        with tempfile.TemporaryDirectory() as tmp:
            out = render_to(tmp, data, health=health_doc())
            brief = json.loads((out / "brief.json").read_text())
            for name in ("index.html", "run.html"):
                page = (out / name).read_text()
                head = page.split("<body", 1)[0]
                # Less the trend block, which only trend.html reads (it grows
                # every night; test_eval_dashboard_trend covers that page).
                self.assertEqual(inline_blob(head, render.INLINE_BRIEF_ID), {**brief, "trend": None}, f"{name}: the inline brief is brief.json")
                self.assertEqual(inline_blob(head, render.INLINE_HEALTH_ID), brief["health"], f"{name}: the inline verdict")
                self.assertEqual(page.count('id="inline-brief">'), 1, f"{name}: one copy of the document, not two")
                raw = re.search(r'id="inline-brief">(.*?)</script>', head, re.DOTALL).group(1)
                self.assertNotIn("<", raw, f"{name}: no '<' inside the data element, so no string in it can close it")
            self.assertIn('inlineBrief: "inline-brief"', page, "pages.js reads the id render.py writes")
            self.assertIn('inlineHealth: "inline-health"', page)
            self.assertNotIn("__BRIEF_JSON__", page, "the document is a data element, not a JS literal in pages.js")
            # No verdict: the health element is absent and the page still parses its brief.
            out = render_to(pathlib.Path(tmp) / "nohealth", data)
            page = (out / "index.html").read_text()
            self.assertIsNone(inline_blob(page, render.INLINE_HEALTH_ID))
            self.assertIsNone(inline_blob(page, render.INLINE_BRIEF_ID)["health"])

    def test_base_href_only_with_a_public_url(self):
        data = load_fixture()
        data["generated_at"] = NOW
        with tempfile.TemporaryDirectory() as tmp:
            out = render_to(tmp, data)
            for name in ("index.html", "run.html", "grid.html", "cases.html", "nightly.html", "trend.html"):
                self.assertNotIn("<base", (out / name).read_text(), f"{name}: a local render keeps relative links")
            out = render_to(pathlib.Path(tmp) / "pub", data, extra_args=["--public-url", "https://example.test/evals"])
            for name in ("index.html", "run.html", "grid.html", "cases.html", "nightly.html", "trend.html"):
                page = (out / name).read_text()
                self.assertEqual(page.count("<base "), 1, name)
                self.assertIn('<base href="https://example.test/evals/">', page.split("<body", 1)[0], f"{name}: in <head>, with the trailing slash")
                # Under <base>, a bare "#view=agent" resolves to the site root,
                # not this page: every in-page link must carry its file name.
                self.assertNotIn('href="#', page, f"{name}: no fragment-only link")
            # A trailing slash on the flag is not doubled.
            out = render_to(pathlib.Path(tmp) / "slash", data, extra_args=["--public-url", "https://example.test/evals/"])
            self.assertIn('<base href="https://example.test/evals/">', (out / "index.html").read_text())
            # The bare flag names the published dashboard, post_health's URL.
            out = render_to(pathlib.Path(tmp) / "bare", data, extra_args=["--public-url"])
            self.assertIn('<base href="https://storage.cloud.google.com/kube-agents-dashboards/evals/">', (out / "index.html").read_text())
            self.assertEqual(render.PUBLISHED_SITE + "/index.html", render.post_health.DASHBOARD_URL)
            # A gs:// target derives <base href> using the published dashboard host.
            out = render_to(pathlib.Path(tmp) / "gcs", data, extra_args=["--public-url", "gs://staging-bucket/test-evals/"])
            self.assertIn('<base href="https://storage.cloud.google.com/staging-bucket/test-evals/">', (out / "index.html").read_text())
        self.assertEqual(render.base_html(None), "")
        self.assertEqual(render.base_html('https://h/"><script>'), '<base href="https://h/&quot;&gt;&lt;script&gt;/">')
        self.assertEqual(
            render.base_html("gs://staging-bucket/test-evals"),
            '<base href="https://storage.cloud.google.com/staging-bucket/test-evals/">',
        )
        self.assertEqual(
            render.base_html("gs://staging-bucket/test-evals/"),
            '<base href="https://storage.cloud.google.com/staging-bucket/test-evals/">',
        )

    def test_hostile_data_never_escapes_the_script_block(self):
        data = load_fixture()
        data["generated_at"] = NOW
        victim = next(r for r in data["runs"] if r["tasks"] and r["tasks"][0].get("reps"))
        victim["project"] = "</script><script>alert(1)</script>"
        victim["tasks"][0]["reps"][0]["reason"] = "<img src=x onerror=alert(1)>"
        with tempfile.TemporaryDirectory() as tmp:
            out = render_to(tmp, data)
            index = (out / "index.html").read_text()
            self.assertNotIn("</script><script>alert", index)
            self.assertNotIn("<img src=x", index)

    def test_pages_js_carries_the_url_contract_and_the_vocabulary(self):
        script = PAGES_JS.read_text()
        for token in ('param("cases")', 'param("since")', 'param("until")', 'param("build")', 'param("view")', "location.search", "location.hash",
                      "shared_break", "storm", "setup_deaths", "only-this-pr", "#build=", 'pick("window"', 'pick("sort"', 'pick("show"', 'pick("rows"',
                      "grid.html", "cases.html", "nightly.html", "trend.html", 'param("domain")', 'param("metric")', "health.json", "brief.json"):
            self.assertIn(token, script)
        self.assertNotIn("run.html?build=", script, "the pages write the fragment form only")
        self.assertNotIn("index.html?", script)
        self.assertEqual(script.count("new Intl.DateTimeFormat"), 1, "one place a time becomes text")
        self.assertNotIn("toISOString().slice(11, 16)", script, "no UTC clock text on the new pages")
        # CodeQL alert 30: a label is escaped once, never rendered as markup and
        # stripped back. esc is the one place a "<" is rewritten, in any spelling
        # of the strip, and no prLink anchor is ever reduced to text.
        self.assertEqual(len(re.findall(r"""\.replace(?:All)?\(\s*["'/]<""", script)), 1, "only esc rewrites a <")
        self.assertNotRegex(script, r"prLink\([^)]*\)\s*\.replace", "prLink's anchor is markup, never stripped back to text")


# The blocking roster as the split left it (test_eval_rosters.ROSTER_AT_SPLIT).
# BrowserTest renders the fixture week against THIS roster, not the live
# hack/eval/blocking-roster.txt: the run page counts gate cases from the
# roster, so every admission since (#1023 admitted two on 2026-09-22) would
# otherwise move the "10 gate cases" the expectations below pin.
ROSTER_AT_SPLIT = frozenset({
    "case-02",
    "case-29",
    "case-27",
    "case-13",
    "case-01",
    "case-35",
    "case-19",
    "case-14",
    "case-18",
    "case-24",
})


class DomHtmlGuardTest(unittest.TestCase):
    """dom_html's refusal of a bare view anchor on every budget, the parse
    of PAGE.views it reads the anchors from, and the page copy that carries
    the anchor instead. All are decided before Chrome runs, so they hold on
    a host without one, and the admitted calls are checked against a mocked
    subprocess."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        data = load_fixture()
        data["generated_at"] = NOW
        out = render_to(cls.tmp.name, data, health=health_doc())
        cls.index = out / "index.html"
        cls.cases = out / render.CASES_PAGE

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @staticmethod
    def no_chrome():
        """subprocess.run replaced, so a call the guard admits is recorded
        and never launches a browser: the refused shapes below are the
        ones that stalled CI, and a guard that let one through must fail
        the test, not hang it."""
        completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        return unittest.mock.patch.object(subprocess, "run", return_value=completed)

    def test_a_bare_view_anchor_is_refused_on_every_budget(self):
        # Every budget the suite uses, on a plain copy and a sped-up one,
        # and on the copy that already carries the anchor: the default
        # budget is the one the last recorded stall ran on (#2278), after
        # the guard before this one admitted it as being outside the poll.
        pages = (scroll_counting_page(self.index),
                 scroll_counting_page(fast_timers_page(self.index)),
                 fast_timers_page(scroll_counting_page(self.index)),
                 clock_page(self.index, NOW),
                 bare_anchor_page(self.index, "gate"))
        budgets = (DEFAULT_BUDGET_MS, TWO_POLLS_BUDGET_MS, CASES_TWO_POLLS_BUDGET_MS)
        with self.no_chrome() as run:
            for page in pages:
                for anchor in sorted(BRIEF_VIEW_ANCHORS):
                    for budget_ms in budgets:
                        with self.subTest(page=page.name, anchor=anchor, budget_ms=budget_ms):
                            with self.assertRaises(ValueError) as refused:
                                dom_html(page, fragment=f"#{anchor}", budget_ms=budget_ms)
                            self.assertIn(f"use #view={anchor}, or bare_anchor_page(page, '{anchor}')", str(refused.exception))
            with self.assertRaises(ValueError):
                dom_html(self.index, fragment="#gate")  # the default budget, by default
        self.assertEqual(run.call_count, 0, "a refused call never reaches Chrome")

    def test_the_guard_reads_the_launch_url_not_the_fragment_argument(self):
        # The anchor can reach the launch URL without being the `fragment`
        # argument: a `#` inside `query` is a fragment to Chrome, a
        # percent-encoded view id is decoded by Chrome's anchor step and by
        # pages.js alike, and a trailing space or C0 control is trimmed off
        # the URL by Chrome where Python's parse keeps it in the fragment.
        # All are refused, by the anchor of the URL about to be launched as
        # Chrome reads it, and none reaches the mocked Chrome. The encoded
        # `#` a urlencode'd query carries (%23) is not a fragment and stays
        # admitted, as do the view= form and an encoded trailing space
        # (%20), which Chrome does not trim and which matches no view.
        refused = [
            {"query": "cases=case-19#gate"},
            {"query": "cases=case-19#agent", "budget_ms": TWO_POLLS_BUDGET_MS},
            {"fragment": "#%67ate"},
            {"fragment": "#a%67ent"},
            {"query": "cases=x#%67ate"},
            {"fragment": "#gate "},
            {"query": "cases=x#agent\x0b"},
        ]
        admitted = [
            {"query": urllib.parse.urlencode({"cases": "x#gate"})},
            {"fragment": "#view=gate"},
            {"query": urllib.parse.urlencode({"cases": "x#gate"}), "fragment": "#view=agent"},
            {"fragment": "#gate%20"},
        ]
        with self.no_chrome() as run:
            for call in refused:
                with self.subTest(call=call):
                    with self.assertRaises(ValueError) as error:
                        dom_html(self.index, **call)
                    self.assertIn("bare_anchor_page(page, ", str(error.exception))
            self.assertEqual(run.call_count, 0, "a refused call never reaches Chrome")
            for call in admitted:
                with self.subTest(call=call):
                    dom_html(self.index, **call)
        self.assertEqual(run.call_count, len(admitted))
        for call, invocation in zip(admitted, run.call_args_list):
            self.assertNotIn(launched_anchor(invocation.args[0][-1]), BRIEF_VIEW_ANCHORS, call)

    def test_the_bare_anchor_page_carries_the_anchor_and_takes_only_a_view(self):
        # The shim sits in <head>, before the page's data and script, and
        # names the anchor; a fragment outside PAGE.views has no section to
        # land on and is refused, so a row anchor or a typo cannot be shimmed
        # past the guard.
        for anchor in sorted(BRIEF_VIEW_ANCHORS):
            with self.subTest(anchor=anchor):
                text = bare_anchor_page(self.index, anchor).read_text()
                shim = BARE_ANCHOR_SHIM.format(anchor=anchor)
                self.assertEqual(text.count(shim), 1)
                self.assertLess(text.index(shim), text.index("</head>"))
                self.assertLess(text.index(shim), text.index(PAGE_SCRIPT_MARKER))
                self.assertEqual(bare_anchor_page(self.index, f"#{anchor}").read_text(), text, "a leading # is the same anchor")
        for anchor in ("view=gate", CASES_ROW_ANCHOR, "case-gate", ""):
            with self.subTest(anchor=anchor):
                with self.assertRaises(ValueError) as refused:
                    bare_anchor_page(self.index, anchor)
                self.assertIn("not a bare view anchor", str(refused.exception))

    def test_a_reshaped_views_literal_fails_the_import_not_the_guard(self):
        # The guard refuses exactly the anchors the parse found, so a parse
        # that misreads a reshaped literal loses an anchor with no test
        # noticing: a match stopping at the first `}` reads the nested
        # literal below as {"gate", "Gate"}, non-empty, and a bare #agent
        # then reaches Chrome. The parse must raise instead,
        # naming the file, as it does for a literal with no quoted value.
        flat = 'const PAGE = {\n  views: { gate: "gate", agent: "agent" },\n  refreshMs: 60000,\n};\n'
        nested = ('const PAGE = {\n  views: { gate: { id: "gate", label: "Gate" }, agent: { id: "agent", label: "Agent" } },\n'
                  '  refreshMs: 60000,\n};\n')
        unquoted = 'const PAGE = {\n  views: { gate: GATE, agent: AGENT },\n};\n'
        self.assertEqual(brief_view_anchors(flat), frozenset({"gate", "agent"}))
        for shape, text in (("nested", nested), ("unquoted", unquoted), ("empty", "const PAGE = {\n  views: {},\n};\n")):
            with self.subTest(shape=shape):
                with self.assertRaises(RuntimeError) as refused:
                    brief_view_anchors(text)
                self.assertIn(str(PAGES_JS), str(refused.exception))

    def test_the_calls_the_suite_keeps_reach_chrome(self):
        # The calls the suite makes that the guard is about, each on the
        # page copy its call site uses: the Brief's two under the sped-up
        # clock, the bare anchor through its page copy with no fragment on
        # the command line, the same copy under the old query form, and the
        # Cases page's row anchor, which is the bare case name (its element
        # is case-<name>), not a fragment naming the element. The Cases
        # shape reads the call site's constants so the list cannot drift
        # from the call.
        fast = scroll_counting_page(fast_timers_page(self.index))
        anchored = scroll_counting_page(bare_anchor_page(self.index, "gate"))
        cases = scroll_counting_page(self.cases)
        kept = [
            (fast, {"fragment": "#since=2026-09-07T14:00:00Z&view=gate", "budget_ms": TWO_POLLS_BUDGET_MS}),
            (fast, {"budget_ms": TWO_POLLS_BUDGET_MS}),
            (anchored, {}),
            (anchored, {"query": "cases=case-19&since=2026-09-07T14%3A00%3A00Z"}),
            (cases, {"fragment": CASES_ROW_ANCHOR, "budget_ms": CASES_TWO_POLLS_BUDGET_MS}),
        ]
        self.assertFalse(CASES_ROW_ANCHOR.lstrip("#").startswith("case-"), "the Cases call names the row by case name; case-<name> is the element id")
        with self.no_chrome() as run:
            for page, call in kept:
                dom_html(page, **call)
        self.assertEqual(run.call_count, len(kept))
        for (page, call), invocation in zip(kept, run.call_args_list):
            argv = invocation.args[0]
            self.assertIn(f"--virtual-time-budget={call.get('budget_ms', DEFAULT_BUDGET_MS)}", argv, call)
            query = f"?{call['query']}" if call.get("query") else ""
            self.assertEqual(argv[-1], page.as_uri() + query + call.get("fragment", ""), call)
            self.assertNotIn(launched_anchor(argv[-1]), BRIEF_VIEW_ANCHORS, call)
            if page is anchored:
                self.assertNotIn("#", argv[-1], "the shimmed copy's URL carries no fragment")


@unittest.skipUnless(chrome(), "headless Chrome not found")
class BrowserTest(unittest.TestCase):
    """The pages as a browser renders them. Data: the fixture week (synthetic
    names and ids, the real timeline) with
    generated_at pinned to 2026-09-08 14:30Z; the verdicts are what #1305's
    adjudicator published at those ticks, reduced to the fields read."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.roster_patch = unittest.mock.patch.object(render.classify, "admitted_cases", return_value=ROSTER_AT_SPLIT)
        cls.roster_patch.start()
        data = load_fixture()
        data["generated_at"] = NOW
        data["cases"] = [{"name": n, "active": True} for n in CRASHLOOP_TRIO]
        cls.data = data
        history = history_lines(
            dict(health_doc("GREEN"), tick="2026-09-05T00:00:00+00:00", since="2026-09-04T23:30:00+00:00"),
            dict(health_doc("DEGRADED", condition="setup_deaths", failing_cases=[], since="2026-09-05T13:00:00+00:00", tracking_issues=[]), tick="2026-09-05T13:00:00+00:00"),
            dict(health_doc("GREEN"), tick="2026-09-06T01:00:00+00:00", since="2026-09-06T01:00:00+00:00"),
            dict(health_doc(since="2026-09-07T14:00:00+00:00"), tick="2026-09-07T14:00:00+00:00"),
            dict(health_doc("GREEN"), tick="2026-09-08T01:00:00+00:00", since="2026-09-08T01:00:00+00:00"),
            dict(health_doc(), tick="2026-09-08T09:00:00+00:00"),
            dict(health_doc(), tick=NOW),
        )
        cls.out = render_to(cls.tmp.name, data, health=health_doc(), history=history)
        cls.index = cls.out / "index.html"
        cls.run_page = cls.out / "run.html"

    @classmethod
    def tearDownClass(cls):
        cls.roster_patch.stop()
        cls.tmp.cleanup()

    def render_state(self, health, sub="s"):
        out = render_to(pathlib.Path(self.tmp.name) / sub, self.data, health=health)
        return dom_text(out / "index.html")

    def test_a_lane_run_that_records_where_it_lives_links_the_console_browser(self):
        """gcs_base (the lanes' own bucket, which Deck cannot read) turns the
        row's build link into the Console's bucket browser; a night's
        log_url still wins, and a record without either keeps Spyglass."""
        data = copy.deepcopy(self.data)
        base = "gs://kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/2475/pull-kube-agents-smoke-test-gitlab/2097282860221206600/"
        lane_run = dict(data["runs"][0], build_id="2097282860221206600", tier="gitlab", job="pull-kube-agents-smoke-test-gitlab", pr=2475, result="FAILURE", eval_verdict="RED", gcs_base=base)
        data["runs"].append(lane_run)
        out = render_to(pathlib.Path(self.tmp.name) / "gitlab-moved", data, health=health_doc())
        page = dom_text(out / "index.html")
        self.assertIn('href="https://console.cloud.google.com/storage/browser/kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/2475/pull-kube-agents-smoke-test-gitlab/2097282860221206600"', page)
        self.assertNotIn("oss.gprow.dev/view/gs/kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/2475/", page)

    def test_the_gitlab_lane_has_its_own_section_outside_the_gates_numbers(self):
        """A tier-gitlab run is listed under "GitLab lane" with its own
        Spyglass link and never among the gate's runs; without one the
        section says how the lane is run."""
        app = dom_text(self.index)
        self.assertIn("GitLab lane", app)
        self.assertIn("No GitLab run on record", app)
        data = copy.deepcopy(self.data)
        base = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        lane_run = dict(base, build_id="2097282860221206600", tier="gitlab", job="pull-kube-agents-smoke-test-gitlab", pr=2475, result="FAILURE", eval_verdict="RED")
        data["runs"].append(lane_run)
        out = render_to(pathlib.Path(self.tmp.name) / "gitlab", data, health=health_doc())
        page = dom_text(out / "index.html")
        self.assertIn("GitLab lane", page)
        self.assertIn("1 run on record: 0 green, 1 not", page)
        self.assertIn('href="https://oss.gprow.dev/view/gs/kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/2475/pull-kube-agents-smoke-test-gitlab/2097282860221206600"', page)
        self.assertIn("<th>Prow</th><th>Eval verdict</th>", page, "the result pill sits under Prow, not Job")
        # The gate's own list does not carry it.
        self.assertNotIn('href="run.html#build=2097282860221206600"', page)
        # A night of the lane sits in the same section under Nights, linked by its own log_url.
        self.assertIn("No GitLab night on record", page)
        night = dict(base, build_id="2097282860221206700", tier="gitlab", job="ci-kube-agents-eval-nightly-gitlab", pr=None, result="SUCCESS", eval_verdict="GREEN", log_url="https://oss.gprow.dev/view/gs/kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-gitlab/2097282860221206700")
        data["runs"].append(night)
        out = render_to(pathlib.Path(self.tmp.name) / "gitlab-night", data, health=health_doc())
        page = dom_text(out / "index.html")
        self.assertIn("1 night on record: 1 green, 0 not", page)
        # Its log_url is a Spyglass link into the private nightly bucket, which is dead: the row links the Console.
        self.assertIn('href="https://console.cloud.google.com/storage/browser/kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-gitlab/2097282860221206700"', page)
        self.assertNotIn('href="https://oss.gprow.dev/view/gs/kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-gitlab/2097282860221206700"', page)
        self.assertIn("1 run on record: 0 green, 1 not", page, "the night is not among the lane's pull-request runs")
        # A night that records where it lives (gcs_base) links the Console the same way.
        night["gcs_base"] = "gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-gitlab/2097282860221206700/"
        out = render_to(pathlib.Path(self.tmp.name) / "gitlab-night-console", data, health=health_doc())
        page = dom_text(out / "index.html")
        self.assertIn('href="https://console.cloud.google.com/storage/browser/kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-gitlab/2097282860221206700"', page)
        self.assertNotIn('href="https://oss.gprow.dev/view/gs/kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-gitlab/2097282860221206700"', page)

    def test_the_self_managed_forges_share_a_section_each_row_naming_its_forge(self):
        """The GHES and GitLab CE lanes (kube-agents#3682) share one
        "Self-managed lanes" section beside the GitLab one, saying how each is
        run until one has a run; their rows name their forge, so a red says
        which broke. The GitLab lane's nights are listed per nightly job."""
        app = dom_text(self.index)
        self.assertIn("Self-managed lanes", app)
        self.assertNotIn(">GHES lane<", app)
        self.assertIn("No run on record", app)
        for job in ("pull-kube-agents-smoke-test-ghes", "pull-kube-agents-smoke-test-gitlab-ce"):
            self.assertIn(f"/test {job}", app)
        self.assertIn("No scheduled run on record", app)
        self.assertIn("once a week", app)
        self.assertNotIn("scheduled jobs are off", app, "no lane is paused")
        # A paused lane says why, as the digest does.
        from eval_dashboard import forge_lane, tiers
        with unittest.mock.patch.dict(forge_lane.LANES[tiers.TIER_GHES], {"off": "the weekly job waits on a fix"}):
            paused = render_to(pathlib.Path(self.tmp.name) / "paused", self.data, health=health_doc())
        self.assertIn("GHES's scheduled jobs are off: the weekly job waits on a fix", dom_text(paused / "index.html"))
        data = copy.deepcopy(self.data)
        base = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        lane_base = "gs://kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/4480/pull-kube-agents-smoke-test-gitlab-ce/2097282860221206800/"
        data["runs"] += [
            dict(base, build_id="2097282860221206800", tier="gitlab-ce", job="pull-kube-agents-smoke-test-gitlab-ce", pr=4480, result="SUCCESS", eval_verdict="GREEN", gcs_base=lane_base),
            dict(base, build_id="2097282860221206802", tier="ghes", job="ci-kube-agents-eval-weekly-ghes-next", pr=None, result="FAILURE", eval_verdict="RED", log_url="https://oss.gprow.dev/view/gs/kube-agents-prow/logs/ci-kube-agents-eval-weekly-ghes-next/2097282860221206802"),
            dict(base, build_id="2097282860221206803", tier="gitlab-ce", job="ci-kube-agents-eval-nightly-gitlab-ce-next", pr=None, result="SUCCESS", eval_verdict="GREEN", log_url="https://oss.gprow.dev/view/gs/kube-agents-prow/logs/ci-kube-agents-eval-nightly-gitlab-ce-next/2097282860221206803"),
            dict(base, build_id="2097282860221206801", tier="gitlab", job="ci-kube-agents-eval-nightly-gitlab-next", pr=None, result="FAILURE", eval_verdict="RED", log_url="https://oss.gprow.dev/view/gs/kube-agents-prow/logs/ci-kube-agents-eval-nightly-gitlab-next/2097282860221206801"),
        ]
        out = render_to(pathlib.Path(self.tmp.name) / "lanes", data, health=health_doc())
        page = dom_text(out / "index.html")
        self.assertIn('href="https://console.cloud.google.com/storage/browser/kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/4480/pull-kube-agents-smoke-test-gitlab-ce/2097282860221206800"', page)
        self.assertNotIn('href="run.html#build=2097282860221206800"', page, "not the gate's")
        # One table each for the pull-request and the scheduled runs, each row naming its forge.
        self.assertIn("<th>Forge</th>", page)
        self.assertIn("<td>GitLab CE</td>", page)
        self.assertIn("<td>GHES</td>", page)
        self.assertIn("Scheduled runs", page)
        self.assertIn("GHES 1 run, 0 green; GitLab CE 1 run, 1 green", page)
        # Each scheduled row names its job, so a retired nightly's night reads as its own.
        self.assertIn("<th>Job</th>", page)
        self.assertIn("<td><code>ci-kube-agents-eval-nightly-gitlab-ce-next</code></td>", page)
        self.assertIn("<td><code>ci-kube-agents-eval-weekly-ghes-next</code></td>", page)
        self.assertIn('href="https://oss.gprow.dev/view/gs/kube-agents-prow/logs/ci-kube-agents-eval-weekly-ghes-next/2097282860221206802"', page)
        # The GitLab lane's next nightly is a table of its own.
        self.assertIn("1 night on record: 0 green, 1 not", page)
        self.assertIn('href="https://oss.gprow.dev/view/gs/kube-agents-prow/logs/ci-kube-agents-eval-nightly-gitlab-next/2097282860221206801"', page)

    def test_a_case_lost_to_the_delegation_ceiling_says_so_on_the_run_page(self):
        """Ceiling reps sit under their own key in `reps` (#1874). The card's
        totals must include them, or a three-rep case reads "all 0 reps lost
        before grading" beside its delegation-ceiling tag."""
        data = copy.deepcopy(self.data)
        run = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        task = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[0])
        task["result"] = "infra"
        task["reps"] = [{"n": n, "result": "infra", "reason": CEILING_REASON} for n in (1, 2, 3)]
        mixed = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[1])
        mixed["reps"] = [{"n": 1, "result": "pass", "reason": None}, {"n": 2, "result": "pass", "reason": None}, {"n": 3, "result": "infra", "reason": CEILING_REASON}]
        mixed["result"] = "pass"
        out = render_to(pathlib.Path(self.tmp.name) / "ceiling", data, health=health_doc())
        page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("all 3 reps hit the delegation ceiling with the worker still running", page)
        self.assertIn('class="tag storm">delegation ceiling<', page)
        self.assertIn(f"<span>{CRASHLOOP_TRIO[1]}</span>", page, "two passes and a ceiling rep is a pass, listed by name")
        self.assertNotIn("all 0 reps", page)
        self.assertNotIn("0 reps lost", page)

    def test_a_case_lost_to_a_forge_outage_says_so_on_the_run_page(self):
        """Forge reps sit under their own key in `reps` (#5342); the card is
        tagged and worded as a forge outage, not as unexplained or lost."""
        data = copy.deepcopy(self.data)
        run = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        task = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[0])
        task["result"] = "infra"
        reason = "KUBE_AGENTS_FORGE_UNAVAILABLE: a forge read failed in transport or was rate limited, so these checks could not be evaluated, which says nothing about the run: a-check: answered 503"
        task["reps"] = [{"n": n, "result": "infra", "reason": reason} for n in (1, 2, 3)]
        out = render_to(pathlib.Path(self.tmp.name) / "forge", data, health=health_doc())
        page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("all 3 reps not graded: a forge read failed during grading", page)
        self.assertIn('class="tag storm">forge unavailable<', page)
        self.assertNotIn('class="tag unclear">unexplained<', page)

    def test_a_replayed_case_is_marked_on_the_run_page_and_a_live_one_is_not(self):
        """`reps[].replay` (SCHEMA.md, EVAL_REPLAY_PRESUBMIT): a case with a
        served repetition carries the marker with its served requests summed
        over the repetitions, on its card and in its chip's title; a case
        whose counts are unavailable says so with the reason and is not
        called replayed; a case whose requests all went live carries
        nothing."""
        data = copy.deepcopy(self.data)
        run = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        failing = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[0])
        failing["reps"][0]["replay"] = {"state": "served", "served_requests": 3, "requests": 4}
        failing["reps"][1]["replay"] = {"state": "served", "served_requests": 2, "requests": 5}
        passed = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[1])
        passed["result"] = "pass"
        passed["reps"] = [{"n": n, "result": "pass", "reason": None} for n in (1, 2, 3)]
        passed["reps"][0]["replay"] = {"state": "served", "served_requests": 1, "requests": 6}
        unknown = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[2])
        unknown["reps"][0]["replay"] = {"state": "unavailable", "reason": "collection_incomplete"}
        out = render_to(pathlib.Path(self.tmp.name) / "replay", data, health=health_doc())
        brief_run = next(r for r in json.loads((out / "brief.json").read_text())["runs"] if r["build"] == "2091000000000000563")
        cases = {c["case"]: c["replay"] for c in brief_run["cases"]}
        self.assertEqual(cases[CRASHLOOP_TRIO[0]], {"served": True, "served_requests": 5, "unavailable": []}, "brief.json sums the reps' served requests")
        self.assertEqual(cases[CRASHLOOP_TRIO[1]], {"served": True, "served_requests": 1, "unavailable": []})
        page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn('<div class="sub replay">↺ 5 requests served from replay</div>', page, "on the failing case's card, summed over its reps")
        self.assertIn(f'<span title="1 request served from replay">{CRASHLOOP_TRIO[1]} · ↺ replayed</span>', page, "on the passed case's chip")
        self.assertIn('<div class="sub replay">↺ replay counts unavailable (collection_incomplete)</div>', page)
        self.assertEqual(page.count("served from replay"), 2, "the third case is not called replayed")
        plain = dom_text(render_to(pathlib.Path(self.tmp.name) / "live", self.data, health=health_doc()) / "run.html", query="build=2091000000000000563")
        self.assertNotIn("↺", plain, "a fully live run carries no marker")
        self.assertNotIn("replay", plain.lower())

    def test_a_case_set_aside_as_not_independent_says_so_on_the_run_page(self):
        """Dependent reps sit under their own key in `reps` (#4658); the card is
        tagged and worded as set aside, not as a quota storm or unexplained, and
        a mix with the ceiling names both kinds."""
        data = copy.deepcopy(self.data)
        run = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        task = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[0])
        task["result"] = "infra"
        task["reps"] = [{"n": n, "result": "infra", "reason": NOT_INDEPENDENT_REASON} for n in (1, 2, 3)]
        mixed = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[1])
        mixed["result"] = "infra"
        mixed["reps"] = [{"n": 1, "result": "infra", "reason": NOT_INDEPENDENT_REASON}] + [{"n": n, "result": "infra", "reason": CEILING_REASON} for n in (2, 3)]
        out = render_to(pathlib.Path(self.tmp.name) / "not-independent", data, health=health_doc())
        page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("all 3 reps set aside: not independent of an earlier repetition, whose cards reached them", page)
        self.assertIn('class="tag storm">not independent<', page)
        self.assertIn("all 3 reps ungraded: 2 at the delegation ceiling, 1 set aside, not independent", page)
        self.assertNotIn('class="tag storm">quota storm<', page)
        self.assertNotIn("all 0 reps", page)
        self.assertNotIn("0 lost before grading", page)

    def test_a_forge_and_ceiling_mix_counts_only_the_kinds_it_has(self):
        """No "0 lost before grading" when no repetition was lost to the storm."""
        data = copy.deepcopy(self.data)
        run = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        task = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[0])
        task["result"] = "infra"
        forge = "KUBE_AGENTS_FORGE_UNAVAILABLE: a forge read failed in transport or was rate limited, so these checks could not be evaluated, which says nothing about the run: a-check: answered 503"
        task["reps"] = [{"n": 1, "result": "infra", "reason": forge}] + [{"n": n, "result": "infra", "reason": CEILING_REASON} for n in (2, 3)]
        out = render_to(pathlib.Path(self.tmp.name) / "forge-ceiling", data, health=health_doc())
        page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("all 3 reps ungraded: 2 at the delegation ceiling, 1 not graded, forge unavailable", page)
        self.assertNotIn("0 lost before grading", page)

    def test_a_delegation_ceiling_wave_has_its_own_brief_and_banner(self):
        health = health_doc(
            "DEGRADED", condition="delegation_ceiling", failing_cases=[], tracking_issues=[],
            cause="delegation ceiling: 18 repetitions on 3 PRs ended with the worker still running 12:00–14:00 UTC",
            since="2026-09-08T12:00:00+00:00", advice=health_module_advice(),
            incident={"prs": [1, 2, 3], "runs": 3, "reps": 18, "window_start": "2026-09-08T12:00:00+00:00", "window_end": "2026-09-08T14:00:00+00:00"},
        )
        out = render_to(pathlib.Path(self.tmp.name) / "ceiling-brief", self.data, health=health)
        app = dom_text(out / "index.html")
        self.assertIn("DEGRADED · since Tue 8:00 AM ET", app)
        self.assertIn("Workers aren't finishing: repetitions are ending at the harness's delegation wait", app)
        self.assertIn("Why we think it's the workers, not the PRs", app)
        self.assertIn("ended at the harness's delegation wait with the worker still running, across 0 PRs", app, "the fixture week has no ceiling reps; the fact still counts")
        self.assertIn("#1879", app)
        self.assertNotIn("quota storm", app.lower().replace("no shared break, storm", ""))
        run_page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("Workers not finishing", run_page)
        self.assertIn("those runs read not evaluated, not red", run_page)

    def test_a_forge_outage_has_its_own_brief_and_banner(self):
        health = health_doc(
            "DEGRADED", condition="forge_outage", failing_cases=[], tracking_issues=[],
            cause="forge outage: grading's GitHub reads failed on 2 PRs 12:00–14:00 UTC",
            since="2026-09-08T12:00:00+00:00", advice=health_module_advice(),
            incident={"prs": [1, 2], "runs": 4, "window_start": "2026-09-08T12:00:00+00:00", "window_end": "2026-09-08T14:00:00+00:00"},
        )
        data = json.loads(json.dumps(self.data))
        hit = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        forge = "KUBE_AGENTS_FORGE_UNAVAILABLE: a forge read failed in transport or was rate limited: writes: answered 403"
        hit["tasks"][0]["reps"] = [{"n": i + 1, "result": "infra", "reason": forge} for i in range(3)]
        hit["tasks"][0]["result"] = "infra"
        out = render_to(pathlib.Path(self.tmp.name) / "forge-brief", data, health=health)
        app = dom_text(out / "index.html")
        self.assertIn("Grading cannot read GitHub", app)
        self.assertIn("Why we think it's GitHub, not the PRs", app)
        self.assertRegex(app, r"[1-9]\d* of \d+ repetitions</b> lost their checks to a GitHub read that failed during grading")
        self.assertIn("writes: answered 403", app, "the agent-saw pick is the forge-unavailable case")
        self.assertIn("#6105", app)
        self.assertNotIn("Gate outage", app)
        run_page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("Grading cannot read GitHub", run_page)

    def test_a_red_only_the_forge_safeguard_explains_is_not_the_prs(self):
        safeguard = "KUBE_AGENTS_FORGE_SAFEGUARD: checks errored rather than ran: ['writes'] -- writes: KUBE_AGENTS_FORGE_UNAVAILABLE (answered 403): GitHub denied"
        data = json.loads(json.dumps(self.data))
        hit = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        hit["result"] = "FAILURE"
        for t in hit["tasks"]:
            t["reps"] = [rep if rep.get("result") == "pass" else dict(rep, result="fail", reason=safeguard) for rep in t.get("reps") or []]
            if t["name"] == "case-02":
                # Admitted, passes beside a block: partial, and the case that reds the run.
                t["reps"][-1] = dict(t["reps"][-1], result="fail", reason=safeguard)
            if any(rep["result"] == "fail" for rep in t["reps"]):
                t["result"] = "fail"
        base = dom_text(render_to(pathlib.Path(self.tmp.name) / "forge-red-base", self.data, health=health_doc("GREEN")) / "index.html")
        out = render_to(pathlib.Path(self.tmp.name) / "forge-red", data, health=health_doc("GREEN"))
        run_page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("a catastrophic safeguard could not read GitHub", run_page)
        self.assertNotIn("Fix the PR", run_page)
        # Admitted partial, held-out partial and held-out ungraded forge cases are listed together, none as passed.
        group = run_page[run_page.index("Could not read GitHub · "):]
        for name in ("case-02", "case-16", "case-03"):
            self.assertIn(name, group.split("These checks errored on a GitHub read")[0], name)
        self.assertNotIn("Passed on retry", run_page)
        own = re.compile(r"(\d+) look like the PR")
        self.assertEqual(own.search(dom_text(out / "index.html")).group(1), own.search(base).group(1), "not counted as PR-caused")

    def test_a_deadline_kill_outage_has_its_own_brief_and_banner(self):
        # #1894: runs Prow killed at the job deadline with no verdict.
        health = health_doc(
            "OUTAGE", condition="deadline_kill", failing_cases=[], tracking_issues=[],
            cause="deadline kills: 3 runs on 2 PRs killed at the 360-minute deadline with no verdict 12:00–14:00 UTC",
            since="2026-09-08T12:00:00+00:00", advice=health_module_advice(),
            incident={"prs": [1, 2], "runs": 3, "window_start": "2026-09-08T12:00:00+00:00", "window_end": "2026-09-08T14:00:00+00:00"},
        )
        data = json.loads(json.dumps(self.data))
        killed = {
            "build_id": "2097282860221206599", "pr": 1, "project": "kube-agents-evals-7", "tier": "presubmit",
            "started": "2026-09-08T07:55:00+00:00", "finished": "2026-09-08T13:58:00+00:00",
            "result": "FAILURE", "eval_verdict": None, "duration_s": 21780, "has_build_log": True,
            "pod_phase": "Failed", "pod_last_event": None, "merge_conflict": False, "tasks": [],
        }
        data["runs"].append(killed)
        # #1875: a killed run that recorded a case before Prow stopped it.
        partial = dict(killed, build_id="2097282860221206600", pr=2, finished="2026-09-08T13:59:00+00:00", tasks=[copy.deepcopy(next(r for r in data["runs"] if r.get("tasks"))["tasks"][0])])
        data["runs"].append(partial)
        out = render_to(pathlib.Path(self.tmp.name) / "deadline-brief", data, health=health)
        app = dom_text(out / "index.html")
        self.assertIn("OUTAGE · since Tue 8:00 AM ET", app)
        self.assertIn("Runs are being killed at the job deadline with nothing graded", app)
        self.assertIn("Why we think it's the gate, not the PRs", app)
        # Both kills count, the one with cases too (the Brief reads the run-level cls).
        self.assertIn("<b>2 runs</b> on 2 PRs ran to the job deadline and ended with no verdict", app)
        # The run list marks both kills; the one with a recorded case does not
        # read "all gate cases passed".
        self.assertEqual(app.count("killed at the deadline"), 2, app.count("killed at the deadline"))
        self.assertIn("killed at the deadline, 1 case recorded first", app)
        run_page = dom_text(out / "run.html", query="build=2097282860221206599")
        self.assertIn("Prow killed this run at its 360-minute deadline", run_page)
        self.assertIn("Runs killed at the deadline", run_page)
        partial_page = dom_text(out / "run.html", query="build=2097282860221206600")
        self.assertIn("Prow killed this run at its 360-minute deadline", partial_page)
        self.assertIn("Retest once the brief says runs are finishing again", partial_page)
        # The run-level item, not the copied case's own "Do:" line.
        self.assertNotIn("<li><b>Fix the PR.</b>", partial_page)
        # A lead window holding only zero-task kills is not an empty window.
        only = dict(data, runs=[killed, dict(killed, build_id="2097282860221206601", pr=2, finished="2026-09-08T13:30:00+00:00"), dict(killed, build_id="2097282860221206602", finished="2026-09-08T13:00:00+00:00")])
        out = render_to(pathlib.Path(self.tmp.name) / "deadline-brief-only", only, health=health)
        app = dom_text(out / "index.html")
        self.assertIn("Runs are being killed at the job deadline with nothing graded", app)
        self.assertNotIn("No runs on record for this window", app)
        # Recovering: a zero-task kill newer than every verdict run stops the
        # count, as health.py counts only verdicts after the last kill -- the
        # page must not say 3 of 3 while the bot holds.
        late = dict(killed, build_id="2097282860221206603", started="2026-09-08T13:27:00+00:00", finished="2026-09-08T19:30:00+00:00")
        recovering = health_doc(
            "OUTAGE", condition="deadline_kill", failing_cases=[], tracking_issues=[], recovering=True,
            since="2026-09-08T12:00:00+00:00", advice=health_module_advice(), incident=health["incident"],
        )
        out = render_to(pathlib.Path(self.tmp.name) / "deadline-recovering", dict(data, runs=data["runs"] + [late]), health=recovering)
        app = dom_text(out / "index.html")
        self.assertIn("0 of 3 runs with a verdict on distinct PRs so far", app)
        # health.recovered's bar is the NEWEST three verdict runs on distinct
        # PRs: greens on 41, 41, 42 after the kill are two PRs, not three, and
        # a recorded null with cases is not a verdict at all.
        green = copy.deepcopy(next(r for r in data["runs"] if str(r.get("result") or "").upper() == "SUCCESS" and r.get("tasks")))
        after = [
            dict(green, build_id=f"209728286022120661{i}", pr=pr, started=f"2026-09-08T{18 + i}:00:00+00:00", finished=f"2026-09-08T{20 + i}:00:00+00:00", eval_verdict="GREEN")
            for i, pr in enumerate([41, 41, 42])
        ]
        nulled = dict(after[0], build_id="2097282860221206620", pr=43, finished="2026-09-08T23:30:00+00:00", result="FAILURE", eval_verdict=None, duration_s=7200)
        # NOT EVALUATED: eval_verdict RED with every repetition lost to
        # infrastructure. Not a verdict either (health.Run.has_verdict).
        not_evaluated = copy.deepcopy(dict(after[0], build_id="2097282860221206621", pr=44, finished="2026-09-08T23:45:00+00:00", result="FAILURE", eval_verdict="RED"))
        for t in not_evaluated["tasks"]:
            t["result"] = "infra"
            for rep in t.get("reps") or []:
                rep.update(result="infra", reason="the harness exhausted its retries")
        out = render_to(pathlib.Path(self.tmp.name) / "deadline-recovering-2", dict(data, runs=data["runs"] + [late, *after, nulled, not_evaluated]), health=recovering)
        app = dom_text(out / "index.html")
        self.assertIn("2 of 3 runs with a verdict on distinct PRs so far", app)
        # The banner on a kill's page during the hold agrees with its lede.
        late_page = dom_text(out / "run.html", query="build=2097282860221206603")
        self.assertIn("Deadline-kill outage recovering", late_page)
        self.assertIn("this kill holds it back", late_page)
        self.assertNotIn("nothing about the branch", late_page)

    def test_a_run_of_ceiling_hits_is_not_a_pass_in_the_brief_and_counts_in_the_storms_totals(self):
        """A run whose every case ended at the ceiling passed nothing, so its row
        cannot read "all gate cases passed"; and the storm brief's totals count
        those repetitions among the ones that ran, as the run page does."""
        data = copy.deepcopy(self.data)
        run = max((r for r in data["runs"] if r.get("pr") is not None and r.get("tasks")), key=lambda r: r["finished"])
        for task in run["tasks"]:
            task["result"] = "infra"
            task["reps"] = [{"n": n, "result": "infra", "reason": CEILING_REASON} for n in (1, 2, 3)]
        finished = datetime.fromisoformat(run["finished"].replace("Z", "+00:00"))
        since = (finished - timedelta(hours=1)).isoformat()
        incident = {"prs": [1, 2, 3], "runs": 3, "window_start": since, "window_end": finished.isoformat()}
        ceiling = health_doc("DEGRADED", condition="delegation_ceiling", failing_cases=[], tracking_issues=[], since=since,
                             advice=health_module_advice(), incident=dict(incident, reps=18))
        app = dom_text(render_to(pathlib.Path(self.tmp.name) / "ceiling-rows", data, health=ceiling) / "index.html")
        row = re.search(rf'<a class="runrow[^"]*" href="run.html#build={run["build_id"]}">.*?</a>', app)
        self.assertIsNotNone(row, "the run is listed in the wave's window")
        self.assertIn("nothing graded", row.group(0))
        self.assertIn(f"{3 * len(run['tasks'])} reps at the delegation ceiling", row.group(0))
        self.assertNotIn("all gate cases passed", row.group(0))
        storm = health_doc("DEGRADED", condition="storm", failing_cases=[], tracking_issues=[], since=since, incident=incident)
        before = dom_text(render_to(pathlib.Path(self.tmp.name) / "storm-before", self.data, health=storm) / "index.html")
        after = dom_text(render_to(pathlib.Path(self.tmp.name) / "storm-after", data, health=storm) / "index.html")
        total = lambda page: int(re.search(r"of (\d+) repetitions</b> came back with no agent run", page).group(1))
        # The reps were graded before and ceiling hits after; either way they
        # ran, so the total is the same (the old sum dropped every one of them).
        self.assertEqual(total(after), total(before), "ceiling reps are repetitions that ran")

    def test_outage_brief(self):
        app = dom_text(self.index)
        self.assertIn("OUTAGE · since Tue 5:00 AM ET", app)
        self.assertIn("3 gate cases fail on every PR", app)
        self.assertIn("Why we think it's the environment, not a PR", app)
        self.assertIn("unrelated PR", app)
        self.assertIn("What the agent saw", app)
        self.assertIn("check-16", app)
        self.assertIn("Tracking <a", app)
        self.assertIn("issues/1278", app)

    def test_history_lists_an_issue_once_whether_a_tick_wrote_its_number_or_its_url(self):
        """health-history.jsonl across a rollout: the tick before wrote
        "#1300", the tick after its URL; the incident names the issue once."""
        ticks = [dict(health_doc("OUTAGE"), tick="2026-09-08T09:00:00Z", tracking_issues=["#1300"]),
                 dict(health_doc("OUTAGE"), tick="2026-09-08T09:15:00Z", tracking_issues=["https://github.com/gke-labs/kube-agents/issues/1300", "#1278"])]
        path = pathlib.Path(self.tmp.name) / "history.jsonl"
        path.write_text("".join(json.dumps(t) + "\n" for t in ticks))
        [incident] = render.history_incidents(render.load_health_history(path))
        self.assertEqual(incident["tracking_issues"], ["#1300", "#1278"])

    def test_a_tracking_issue_given_as_a_url_links_there_and_names_another_repository(self):
        """health.json's tracking_issues: a bare #N is this repository's
        (case-notes.yaml); the bot's own issues arrive as full URLs and may
        live in the issues repository, which the link text then names."""
        doc = health_doc("OUTAGE")
        doc["tracking_issues"] = ["#1278", "https://github.com/gke-labs/kube-agents/issues/1300", "https://github.com/gke-labs/kube-agents-eval-triage/issues/12"]
        out = render_to(pathlib.Path(self.tmp.name) / "issue-urls", self.data, health=doc)
        app = dom_text(out / "index.html")
        self.assertIn('<a href="https://github.com/gke-labs/kube-agents/issues/1278">#1278</a>', app)
        self.assertIn('<a href="https://github.com/gke-labs/kube-agents/issues/1300">#1300</a>', app)
        self.assertIn('<a href="https://github.com/gke-labs/kube-agents-eval-triage/issues/12">gke-labs/kube-agents-eval-triage#12</a>', app)
        self.assertIn("Runs in this window", app)
        self.assertIn('href="run.html#build=2091000000000000563"', app)
        self.assertIn('class="chip hit">case-19', app)
        self.assertNotIn("What changed right before", app, "no merges were given, so the block is omitted")
        self.assertIn("See it in the grid", app)
        # The Grid link carries the incident's scope in the fragment, the
        # same text as the Brief's own links, with no view.
        self.assertIn('href="grid.html#since=2026-09-08T09:00:00Z&amp;cases=' + ",".join(CRASHLOOP_TRIO) + '"', app)
        self.assertNotIn("grid.html?", app)
        self.assertIn("Release candidates", app)
        self.assertNotIn(" UTC", app, "no UTC clock text on the page")
        self.assertNotIn("legacy", app.lower())

    def test_the_brief_quotes_the_agents_report_when_the_log_carried_one(self):
        """reps[].excerpt, the agent's own words from the build log, is quoted
        in "What the agent saw" and on the run page's case card; without it
        the Brief says nothing is quoted rather than inventing a quote."""
        app = dom_text(self.index)
        self.assertIn("nothing here is quoted from the agent", app)
        self.assertNotIn('<div class="q">', app)
        words = "I checked every namespace and found no pod in CrashLoopBackOff; the deployment looks healthy to me."
        data = copy.deepcopy(self.data)
        quoted = 0
        for run in data["runs"]:
            for task in run.get("tasks") or []:
                if task.get("name") not in CRASHLOOP_TRIO:
                    continue
                for rep in task.get("reps") or []:
                    if rep.get("result") == "fail":
                        rep["excerpt"] = words
                        quoted += 1
        self.assertGreater(quoted, 0)
        out = render_to(pathlib.Path(self.tmp.name) / "excerpt", data, health=health_doc())
        app = dom_text(out / "index.html")
        self.assertIn(f'<div class="q">“{words}”', app)
        self.assertIn("From the agent's report on", app)
        self.assertNotIn("nothing here is quoted from the agent", app)
        run_page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn(f'<div class="quote">“{words}”</div>', run_page)

    def test_the_quote_links_the_transcript_of_the_repetition_it_came_from(self):
        """A case whose rep 1 was lost to infra shows rep 2's reason and
        quote; the transcript link beside them must be rep 2's, not rep 1's."""
        data = copy.deepcopy(self.data)
        run = next(r for r in data["runs"] if r["build_id"] == "2091000000000000563")
        task = next(t for t in run["tasks"] if t["name"] == CRASHLOOP_TRIO[0])
        self.assertGreaterEqual(len(task["reps"]), 2)
        task["reps"][0] = {"n": 1, "result": "infra", "reason": "KUBE_AGENTS_INFRA_FAILURE: agent transport"}
        task["reps"][1] = dict(task["reps"][1], n=2, result="fail", excerpt="Rep two's own words.")
        out = render_to(pathlib.Path(self.tmp.name) / "rep2", data, health=health_doc())
        page = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("“Rep two's own words.”", page)
        self.assertIn(f"artifacts/eval_{CRASHLOOP_TRIO[0]}_rep2.log", page)
        self.assertIn("transcript (rep 2)", page)
        self.assertNotIn(f"artifacts/eval_{CRASHLOOP_TRIO[0]}_rep1.log", page)

    def test_storm_brief(self):
        app = self.render_state(health_doc("DEGRADED", condition="storm", failing_cases=[], tracking_issues=[],
                                           since="2026-09-08T12:00:00+00:00",
                                           incident={"prs": [1, 2, 3], "runs": 3, "window_start": "2026-09-08T12:00:00+00:00", "window_end": "2026-09-08T14:00:00+00:00"}), "storm")
        self.assertIn("DEGRADED · since Tue 8:00 AM ET", app)
        self.assertIn("repetitions are being lost to API quota", app)
        self.assertIn("Why we think it's a quota storm", app)
        self.assertIn("Retest after Tue 10:30 AM ET", app)

    def test_a_storm_brief_does_not_quote_a_forge_outage_as_its_evidence(self):
        """'What the agent saw' under a storm quotes a storm case only (#5342):
        a forge-unavailable case is the forge's, not the quota storm's."""
        data = copy.deepcopy(self.data)
        # The forge case is the only ungraded case with a reason to quote.
        for other in data["runs"]:
            for t in other.get("tasks") or []:
                for r in t.get("reps") or []:
                    if r.get("result") == "infra":
                        r["reason"] = None
        run = next(r for r in data["runs"] if r["build_id"] == "2091000000000000403")
        task = run["tasks"][0]
        task["result"] = "infra"
        reason = "KUBE_AGENTS_FORGE_UNAVAILABLE: a forge read failed in transport or was rate limited, so these checks could not be evaluated, which says nothing about the run: forge-evidence-check: answered 503"
        task["reps"] = [{"n": n, "result": "infra", "reason": reason} for n in (1, 2, 3)]
        health = health_doc("DEGRADED", condition="storm", failing_cases=[], tracking_issues=[],
                            since="2026-09-04T18:00:00+00:00",
                            incident={"prs": [1, 2, 3], "runs": 3, "window_start": "2026-09-04T18:30:00+00:00", "window_end": "2026-09-04T19:00:00+00:00"})
        out = render_to(pathlib.Path(self.tmp.name) / "storm-forge", data, health=health)
        app = dom_text(out / "index.html")
        self.assertIn("What the agent saw", app)
        self.assertNotIn("forge-evidence-check", app)

    def test_setup_deaths_brief(self):
        app = self.render_state(health_doc("DEGRADED", condition="setup_deaths", failing_cases=[], tracking_issues=[], since=SETUP_DEATHS_SINCE), "setup")
        self.assertIn("Runs are dying before any case runs", app)
        self.assertIn("Why we think it's the setup, not the PRs", app)
        self.assertIn("died within 5 minutes", app)

    def test_setup_deaths_evidence_link_is_plain_text(self):
        # The evidence anchor's text is the PR label escaped once. The form
        # this replaced rendered prLink's anchor and stripped its tags back
        # off (CodeQL alert 30) from text prLink had already escaped, so the
        # DOM is the same either way; this case locks the rendered label and
        # the once-escaped hostile text, and the source check in
        # RenderedFilesTest is what pins the strip's absence.
        health = health_doc("DEGRADED", condition="setup_deaths", failing_cases=[], tracking_issues=[], since=SETUP_DEATHS_SINCE)
        app = self.render_state(health, "setup-link")
        match = re.search(r'The build log is the evidence: <a href="([^"]*)">([^<]*)</a>\.', app)
        self.assertTrue(match, app)
        self.assertTrue(match.group(1).endswith(f"/gke-labs_kube-agents/339/pull-kube-agents-smoke-test/{SETUP_DEATH_BUILD}"), match.group(1))
        self.assertEqual(match.group(2), SETUP_DEATH_LABEL)
        hostile = json.loads(json.dumps(self.data))
        next(r for r in hostile["runs"] if r["build_id"] == SETUP_DEATH_BUILD)["pr"] = HOSTILE_PR
        out = render_to(pathlib.Path(self.tmp.name) / "setup-hostile", hostile, health=health)
        app = dom_text(out / "index.html")
        self.assertIn(f"PR #{html.escape(HOSTILE_PR)} at Tue 6:39 AM ET", app)
        self.assertNotIn("<script", app)

    def test_lost_pods_banner_and_window(self):
        # A build-cluster node loss (#1478): the run page's banner names it
        # rather than calling a DEGRADED state an outage, and the Brief's
        # window reaches back two hours, so the lost runs are on the page.
        lost = health_doc("DEGRADED", condition="lost_pods", failing_cases=[], tracking_issues=[], since="2026-09-08T14:30:00+00:00",
                          cause="lost pods: 12 runs on 12 PRs died with their build node 14:05–14:19 UTC",
                          incident={"prs": [340, 322], "runs": 12, "window_start": "2026-09-08T14:05:52+00:00", "window_end": "2026-09-08T14:19:16+00:00", "nodes": {"gke-kube-agents-prow-default-pool-eb220b2a-sgnk": 3}, "event": True})
        out = render_to(pathlib.Path(self.tmp.name) / "lost", self.data, health=lost)
        run_app = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("<b>Build nodes lost right now</b> since Tue 10:30 AM ET: runs died with the node under them; nothing about the branch.", run_app)
        self.assertNotIn("Gate outage", run_app)
        self.assertIn('lost_pods: 2 * 3600 * 1000', (out / "index.html").read_text())

    def test_recovering_brief(self):
        app = self.render_state(health_doc(recovering=True), "rec")
        self.assertIn("RECOVERING · since Tue 5:00 AM ET", app)
        self.assertIn("The condition has cleared", app)
        self.assertIn("of 3 clean runs on distinct PRs", app)

    def test_healthy_brief_with_the_last_incident_from_history(self):
        out = render_to(pathlib.Path(self.tmp.name) / "green", self.data, health=health_doc("GREEN"), history=history_lines(
            dict(health_doc(since="2026-09-07T14:00:00+00:00"), tick="2026-09-07T14:00:00+00:00"),
            dict(health_doc("GREEN"), tick="2026-09-08T01:00:00+00:00"),
        ))
        app = dom_text(out / "index.html")
        self.assertIn("Smoke gate is healthy", app)
        self.assertIn("Last 24 hours", app)
        self.assertIn("Last incident", app)
        self.assertIn("PAST OUTAGE", app)
        self.assertIn("Mon 10:00 AM – 9:00 PM ET", app)
        # "Open the brief for it →" carries the whole scope in the fragment,
        # the text post_health.dashboard_link writes for the same incident.
        self.assertIn('href="index.html#since=2026-09-07T14:00:00Z&amp;until=2026-09-08T01:00:00Z&amp;cases=' + ",".join(CRASHLOOP_TRIO) + '&amp;view=gate"', app)
        self.assertNotIn("index.html?", app)

    def test_healthy_brief_says_when_the_gate_is_slow(self):
        # health.py's rule-7 note (#1586), dated 8:00 AM ET on the page's
        # Tuesday: one sentence in the healthy headline, nothing else moves.
        note = {"since": "2026-09-08T12:00:00+00:00", "runs": 5, "min_s": 9161, "median_s": 10984, "max_s": 12836,
                "baseline_days": 7, "baseline_runs": 264, "baseline_p50_s": 9085, "baseline_p90_s": 11919, "infra_reps": 2}
        out = render_to(pathlib.Path(self.tmp.name) / "slow", self.data, health=health_doc("GREEN", slow=note))
        app = dom_text(out / "index.html")
        self.assertIn("Smoke gate is healthy", app)
        sentence = "Runs are slow since Tue 8:00 AM ET: the last 5 full runs took a median of 183 min against a 7-day typical of 151. Nothing is broken; /retest won't make yours faster."
        self.assertIn(sentence, app)
        # The bare agent view lands on this headline, not on a synthetic past
        # incident: a `since` at the note's GREEN start would.
        linked = dom_text(out / "index.html", fragment="#view=agent")
        self.assertIn("Smoke gate is healthy", linked)
        self.assertIn(sentence, linked)
        self.assertNotIn("PAST", linked.split('id="agent"', 1)[0], "the headline is the healthy one")
        control = dom_text(render_to(pathlib.Path(self.tmp.name) / "notslow", self.data, health=health_doc("GREEN")) / "index.html")
        self.assertNotIn("Runs are slow", control)

    def test_brief_says_when_runs_are_waiting_to_start(self):
        # health.py's rule-8 note, dated 8:00 AM ET on the page's Tuesday.
        # Unlike 🐢 it also rides on an incident lede, so both are rendered.
        note = {"since": "2026-09-08T12:00:00+00:00", "verdict": "BREACH", "measured_at": "2026-09-08T13:23:00+00:00",
                "day": "2026-09-07", "p50_s": 1320, "p95_s": 3660, "waiting_now": True,
                "threshold_p50_s": 900, "threshold_p95_s": 2700}
        sentence = ("Runs are waiting to start since Tue 8:00 AM ET: on 2026-09-07 the median wait was 22 min against"
                    " a 15 min limit, p95 61 min against 45. Runs still pass; /retest makes the queue longer.")
        healthy = dom_text(render_to(pathlib.Path(self.tmp.name) / "pool", self.data, health=health_doc("GREEN", pool=note)) / "index.html")
        self.assertIn("Smoke gate is healthy", healthy)
        self.assertIn(sentence, healthy)
        # During an incident it rides on the agent view, which is where the ⏳
        # message's own link lands; the incident brief keeps its own lede.
        out = render_to(pathlib.Path(self.tmp.name) / "poolred", self.data, health=health_doc("OUTAGE", pool=note))
        self.assertIn(sentence, dom_text(out / "index.html", fragment="#view=agent"))
        # The gate breaches on p50 or p95, so a p95-only breach carries an
        # ordinary median -- sub-minute here, which whole minutes would print
        # as "0 min". The sentence has to carry the half that breached; the
        # median alone reads as a passing number offered as the evidence.
        quick = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolquick", self.data,
                                   health=health_doc("GREEN", pool=note | {"p50_s": 24})) / "index.html")
        self.assertIn("on 2026-09-07 the median wait was 24s against a 15 min limit, p95 61 min against 45", quick)
        # A day and the live queue can breach together, as the ⏳ message's two
        # lines do; the lede has one sentence, so it joins them.
        both = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolboth", self.data,
                                  health=health_doc("GREEN", pool=note | {"over_threshold": 2})) / "index.html")
        self.assertIn("p95 61 min against 45; 2 runs queued past the 45 min limit.", both)
        # The usual case: the periodic judged the recent stretch, so the
        # sentence names it rather than a day up to a week old.
        recent = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolrecent", self.data,
                                    health=health_doc("GREEN", pool=note | {"day": None, "window_hours": 3})) / "index.html")
        self.assertIn("over the last 3h the median wait was 22 min against a 15 min limit", recent)
        # A breach with no bad day in the week -- one run stuck past p95 right
        # now -- has no median to quote and counts the queue instead.
        live = dom_text(render_to(pathlib.Path(self.tmp.name) / "poollive", self.data,
                                  health=health_doc("GREEN", pool=note | {"day": None, "p50_s": None, "over_threshold": 3})) / "index.html")
        self.assertIn("Runs are waiting to start since Tue 8:00 AM ET: 3 runs queued past the 45 min limit.", live)
        # A breach the refusals alone carry: no stretch, nothing queued, and
        # before this the Brief said the gate was healthy while the chat alert
        # for the same hour said the pool was full. The refusals are the clause.
        refused = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolrefused", self.data,
                                     health=health_doc("GREEN", pool=note | {"day": None, "p50_s": None, "waiting_now": False,
                                                                              "lease_failures": 26, "lease_failures_hours": 3})) / "index.html")
        self.assertIn("Runs were waiting to start since Tue 8:00 AM ET: 26 runs refused a project in the last 3h."
                      " No backlog right now. A refused run did not start; retest once the pool has room.", refused)
        self.assertNotIn("Runs still pass", refused.split("26 runs refused")[1][:200])
        # Beside a live queue the refusals join it rather than displacing it.
        both_kinds = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolrefusedqueue", self.data,
                                        health=health_doc("GREEN", pool=note | {"day": None, "p50_s": None, "over_threshold": 3,
                                                                                 "lease_failures": 2, "lease_failures_hours": 3})) / "index.html")
        self.assertIn("3 runs queued past the 45 min limit; 2 runs refused a project in the last 3h.", both_kinds)
        # A `day` that is not a date never reaches the sentence -- render.py
        # drops it on shape, pages.js again on the way in -- and the live queue
        # is what is left to quote.
        junk = dom_text(render_to(pathlib.Path(self.tmp.name) / "pooljunk", self.data,
                                  health=health_doc("GREEN", pool=note | {"day": "yesterday", "over_threshold": 3})) / "index.html")
        self.assertIn("Runs are waiting to start since Tue 8:00 AM ET: 3 runs queued past the 45 min limit.", junk)
        self.assertNotIn("yesterday", junk)
        # The verdict lasts a week, so most renders of an episode find the queue
        # already drained. The lede keeps the episode but stops claiming a jam.
        drained = dom_text(render_to(pathlib.Path(self.tmp.name) / "pooldrained", self.data,
                                     health=health_doc("GREEN", pool=note | {"waiting_now": False})) / "index.html")
        self.assertIn("Runs were waiting to start since Tue 8:00 AM ET: on 2026-09-07 the median wait was 22 min", drained)
        self.assertIn("p95 61 min against 45. No backlog right now.", drained)
        self.assertNotIn("Runs are waiting", drained)
        # Deck unread is not the same answer: past tense, because nothing
        # measured a queue this tick, but no claim that it cleared either.
        unread = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolunread", self.data,
                                    health=health_doc("GREEN", pool=note | {"waiting_now": None})) / "index.html")
        self.assertIn("Runs were waiting to start since Tue 8:00 AM ET", unread)
        self.assertNotIn("No backlog", unread)
        # A jam is dated from its own oldest queued run, not from the episode:
        # the verdict spans a week, so "since Tue 8:00 AM" can sit over a jam
        # that formed this afternoon and claim hours nothing measured.
        dated = dom_text(render_to(pathlib.Path(self.tmp.name) / "pooldated", self.data,
                                   health=health_doc("GREEN", pool=note | {"waiting_since": "2026-09-08T16:45:00+00:00"})) / "index.html")
        self.assertIn("Runs are waiting to start since Tue 12:45 PM ET", dated)
        self.assertNotIn("since Tue 8:00 AM ET", dated)
        # Once it has drained there is no backlog to date, so the episode is
        # what the past tense is about.
        self.assertIn("Runs were waiting to start since Tue 8:00 AM ET", drained)
        # A stopped periodic says so instead of quoting a reading hours old.
        stale = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolstale", self.data,
                                   health=health_doc("GREEN", pool={"verdict": "STALE", "measured_at": "2026-09-08T13:23:00+00:00"})) / "index.html")
        self.assertIn("No pool numbers since Tue 9:23 AM ET: the hourly pool check has stopped reporting.", stale)
        self.assertNotIn("median wait", stale)
        # ... and a periodic that ran and published nothing has no reading to
        # date, so the sentence drops the clause rather than printing a blank.
        blind = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolblind", self.data,
                                   health=health_doc("GREEN", pool={"verdict": "STALE"})) / "index.html")
        self.assertIn("No pool numbers: the hourly pool check has stopped reporting.", blind)
        # UNMEASURED is the periodic running and failing to sweep the window,
        # which is a different sentence from the periodic going away.
        unmeasured = dom_text(render_to(pathlib.Path(self.tmp.name) / "poolunmeasured", self.data,
                                        health=health_doc("GREEN", pool=note | {"verdict": "UNMEASURED"})) / "index.html")
        self.assertIn("The queue wait is unknown: the hourly pool check ran but could not read"
                      " how long recent runs waited.", unmeasured)
        self.assertNotIn("median wait", unmeasured)
        control = dom_text(render_to(pathlib.Path(self.tmp.name) / "notpool", self.data, health=health_doc("GREEN")) / "index.html")
        self.assertNotIn("Runs are waiting to start", control)

    def test_healthy_brief_without_any_health_files(self):
        out = render_to(pathlib.Path(self.tmp.name) / "nohealth", self.data)
        app = dom_text(out / "index.html")
        self.assertNotIn("Smoke gate is healthy", app, "the runs alone cannot declare the gate healthy")
        self.assertIn("NO VERDICT", app)
        self.assertIn("No gate verdict is published", app)
        self.assertIn("Last 24 hours", app)
        self.assertIn("No incident history is published yet", app)

    def assert_past_outage_window(self, app, label):
        self.assertIn("PAST OUTAGE · Mon 10:00 AM – 9:00 PM ET", app, label)
        self.assertIn("3 gate cases failed on", app, label)
        self.assertIn("This incident is over", app, label)
        self.assertIn("run.html#build=2091000000000000540", app, f"{label}: #298, red inside that window")
        self.assertNotIn("run.html#build=2091000000000000563", app, f"{label}: #340 ran the next morning")

    def test_past_incident_through_the_fragment(self):
        # The form every emitter writes: the scope in the fragment, which the
        # published host's login redirect preserves where it drops a query.
        fragment = "#since=2026-09-07T14:00:00Z&until=2026-09-08T01:00:00Z&cases=" + ",".join(CRASHLOOP_TRIO) + "&view=gate"
        app = dom_text(self.index, fragment=fragment)
        self.assert_past_outage_window(app, "fragment form")
        self.assertIn('id="gate"', app, "the view lands on the why-we-think block")
        # Without the scope the same page is the live outage: the fragment is
        # what scoped it.
        self.assertIn("OUTAGE · since Tue 5:00 AM ET", dom_text(self.index))

    def test_past_incident_through_the_old_query_form(self):
        # Links posted before the fragment form still open the same incident.
        # The bare #gate those links carried is set from inside the page;
        # Chrome's URL keeps the query and carries no fragment.
        query = urllib.parse.urlencode({"cases": ",".join(CRASHLOOP_TRIO), "since": "2026-09-07T14:00:00Z", "until": "2026-09-08T01:00:00Z"})
        app = dom_text(bare_anchor_page(self.index, "gate"), query=query)
        self.assert_past_outage_window(app, "query form")
        fragment = "#since=2026-09-07T14:00:00Z&until=2026-09-08T01:00:00Z&cases=" + ",".join(CRASHLOOP_TRIO) + "&view=gate"
        self.assertEqual(app, dom_text(self.index, fragment=fragment), "both forms render the same page")

    def test_the_query_wins_when_both_forms_are_present(self):
        query = urllib.parse.urlencode({"cases": "case-19", "since": "2026-09-07T14:00:00Z", "until": "2026-09-08T01:00:00Z"})
        app = dom_text(self.index, query=query, fragment="#since=2026-09-08T09:00:00Z&view=gate")
        self.assertIn("PAST OUTAGE · Mon 10:00 AM – 9:00 PM ET", app)
        self.assertIn("1 gate case failed on", app)
        app = dom_text(self.run_page, query="build=2091000000000000563", fragment="#build=1")
        self.assertIn("PR #340", app)
        self.assertNotIn("No run with that id", app)

    def test_pr_view_through_the_fragment(self):
        app = dom_text(self.run_page, fragment="#build=2091000000000000563")
        self.assertIn("PR #340", app)
        self.assertIn("3 of 10 gate cases failed. None of them look like your PR.", app)
        self.assertIn("Gate outage at the time of this run", app)
        self.assertEqual(app, dom_text(self.run_page, query="build=2091000000000000563"), "the old query form renders the same run")
        app = dom_text(self.run_page, fragment="#build=1")
        self.assertIn(f"No run with that id in the last {render.RUN_VIEW_DAYS} days.", app)

    def test_past_incident_without_history_is_described_by_the_parameters(self):
        out = render_to(pathlib.Path(self.tmp.name) / "nohist", self.data, health=health_doc("GREEN"))
        query = urllib.parse.urlencode({"cases": "case-19", "since": "2026-09-07T14:00:00Z", "until": "2026-09-08T01:00:00Z"})
        app = dom_text(out / "index.html", query=query)
        self.assertIn("PAST INCIDENT", app)
        self.assertIn("1 gate case failed on", app)

    def test_agent_view_shows_the_numbers(self):
        app = dom_text(self.index, fragment="#view=agent")
        self.assertIn("The last 24 hours in numbers", app)
        self.assertIn('id="agent"', app)
        self.assertEqual(app, dom_text(bare_anchor_page(self.index, "agent")), "the old bare anchor selects the same view")
        self.assertIn('href="index.html#view=agent"', app, "the footer link is the fragment form")

    def test_a_view_scrolls_once_on_navigation_and_not_on_the_poll(self):
        # Boot, the refresh after it, and two polls, on a clock sped up so
        # they fit in a short budget. The section is scrolled to once; the
        # polls, which re-render the page, must not pull a reader back to it.
        page = fast_timers_page(scroll_counting_page(self.index))
        self.assertEqual(scrolls(dom_html(page, fragment="#since=2026-09-07T14:00:00Z&view=gate", budget_ms=TWO_POLLS_BUDGET_MS)).group(1), "1")
        self.assertIsNone(scrolls(dom_html(page, budget_ms=TWO_POLLS_BUDGET_MS)), "no view, no scroll")

    def test_the_bare_anchor_scrolls_once(self):
        # The bare anchor selects the view the same way (#gate and view=gate
        # reach the same link.view in linkState), so the poll test above
        # covers its poll. The hash is set from inside the page: #gate on
        # Chrome's command line stalled it on CI under TWO_POLLS_BUDGET_MS
        # with the fast-timer shim (#2227, after #2202's sped-up clock) and
        # then on the default budget, the first poll outside it (#2278), so
        # dom_html refuses the shape on every budget and this is the one
        # path left to the bare-anchor render.
        page = scroll_counting_page(bare_anchor_page(self.index, "gate"))
        self.assertEqual(scrolls(dom_html(page)).group(1), "1", "the bare anchor, the same way")

    def test_hostile_parameters_never_reach_the_dom(self):
        for form in ({"query": "cases=%3Cimg%20src%3Dx%3E&since=%3Cscript%3E"}, {"fragment": "#cases=%3Cimg%20src%3Dx%3E&since=%3Cscript%3E&view=%3Cb%3E"}):
            app = dom_text(self.index, **form)
            self.assertNotIn("<img", app, form)
            self.assertNotIn("<script", app, form)
            self.assertIn("OUTAGE · since Tue 5:00 AM ET", app, f"{form}: the bad parameters were dropped and the live page still rendered")
        for form in ({"query": "build=%3Cb%3E1%3C%2Fb%3E"}, {"fragment": "#build=%3Cb%3E1%3C%2Fb%3E"}):
            app = dom_text(self.run_page, **form)
            self.assertNotIn("<b>1", app, form)
            self.assertIn("Which run?", app, form)

    def test_a_space_separated_since_is_read_as_utc(self):
        query = urllib.parse.urlencode({"cases": "case-19", "since": "2026-09-07 14:00:00", "until": "2026-09-08 01:00:00"})
        app = dom_text(self.index, query=query)
        self.assertIn("Mon 10:00 AM – 9:00 PM ET", app)

    def test_a_no_colon_offset_in_since_scopes_the_brief_like_the_colon_form(self):
        # 16:00+02:00 is 14:00Z and 03:00+02:00 the next day is 01:00Z: the
        # same past window test_a_space_separated_since_is_read_as_utc opens.
        with_colon = urllib.parse.urlencode({"cases": "case-19", "since": "2026-09-07T16:00:00+02:00", "until": "2026-09-08T03:00:00+02:00"})
        without = urllib.parse.urlencode({"cases": "case-19", "since": "2026-09-07T16:00:00+0200", "until": "2026-09-08T03:00:00+0200"})
        expected = dom_text(self.index, query=with_colon)
        self.assertIn("Mon 10:00 AM – 9:00 PM ET", expected)
        self.assertEqual(dom_text(self.index, query=without), expected, "in V8, which reads ±HHMM on its own")
        strict = dom_text(strict_date_parse_page(self.index), query=without)
        self.assertNotIn("OUTAGE · since Tue 5:00 AM ET", strict, "the parameter was dropped and the live brief rendered instead")
        self.assertEqual(strict, expected, "in an engine that rejects ±HHMM, so parseIso must normalise it")

    def test_the_current_outage_opened_through_its_own_link_is_still_live(self):
        scope = "since=2026-09-08T09:00:00Z&cases=" + ",".join(CRASHLOOP_TRIO)
        forms = (("fragment form", lambda page: dom_text(page, fragment=f"#{scope}&view=gate")),
                 ("old query form", lambda page: dom_text(bare_anchor_page(page, "gate"), query=scope)))
        nohist = render_to(pathlib.Path(self.tmp.name) / "nohist-live", self.data, health=health_doc())
        for label, page in (("with history", self.index), ("without history", nohist / "index.html")):
            for form, render_form in forms:
                app = render_form(page)
                self.assertIn("OUTAGE · since Tue 5:00 AM ET", app, f"{label}, {form}")
                self.assertNotIn("PAST", app, f"{label}, {form}")
                self.assertNotIn("This incident is over", app, f"{label}, {form}")
                self.assertIn("What's being done", app, f"{label}, {form}")
                self.assertIn("issues/1278", app, f"{label}, {form}")
        # The PR view's own banner link is that fragment, so following it
        # lands on the live brief.
        run_app = dom_text(nohist / "run.html", fragment="#build=2091000000000000563")
        self.assertIn(f'href="index.html#{scope}&view=gate"'.replace("&", "&amp;"), run_app)

    def test_an_incident_without_a_start_or_a_red_run_dates_nothing_from_1969(self):
        # normalizeHealth keeps a non-GREEN state whose `since` will not
        # parse, and a case that never failed in the window leaves no first
        # red run: with no anchor the merge lines are dropped, not dated
        # from epoch zero (Dec 31, 1969 ET).
        merges = [{"sha": "abc1234", "at": "2026-09-08T08:10:00+00:00", "title": "fix(ci): the thing", "pr": 1280}]
        with unittest.mock.patch.object(render, "recent_merges", return_value=merges):
            out = render_to(pathlib.Path(self.tmp.name) / "nosince", self.data, health=health_doc(since="not a time", failing_cases=["never-failed-here"], recovering=True))
            control = render_to(pathlib.Path(self.tmp.name) / "withsince", self.data, health=health_doc())
        app = dom_text(out / "index.html")
        self.assertIn("RECOVERING · since unknown time", app)
        self.assertIn("What changed right before", app)
        self.assertNotIn("Nothing merged", app)
        # et() prints no year, so the epoch shows as "Dec 31" in ET.
        self.assertNotIn("Dec 31", app)
        self.assertIn("no start time on record", app)
        self.assertIn("0 of 3 clean runs", app, "with no start there is nothing after the incident to count as recovery")
        # The normal case still anchors on the first red run.
        control_app = dom_text(control / "index.html")
        self.assertIn("What changed right before", control_app)
        self.assertNotIn("no start time on record", control_app)
        self.assertNotIn("Dec 31", control_app)

    def test_the_incident_link_carries_only_what_the_parser_reads(self):
        # Sixty failing cases, one of them outside the id grammar: the
        # banner's link must carry the first 50 in-grammar ids and nothing
        # else, so following it scopes the Brief to exactly what it shows.
        sixty = [f"case-{i:02d}" for i in range(59)]
        sixty.insert(3, "bad case!")
        out = render_to(pathlib.Path(self.tmp.name) / "sixty", self.data, health=health_doc(failing_cases=sixty))
        app = dom_text(out / "run.html", fragment="#build=2091000000000000563")
        hrefs = re.findall(r'href="(index\.html#since=[^"]*)"', app)
        self.assertEqual(len(hrefs), 1, app[:300])
        fragment = urllib.parse.urlparse(html.unescape(hrefs[0])).fragment
        cases = urllib.parse.parse_qs(fragment)["cases"][0].split(",")
        self.assertEqual(cases, [f"case-{i:02d}" for i in range(50)])
        self.assertNotIn("bad case!", fragment)
        # And the parser reads that link back whole: 50 ids, not 49.
        self.assertIn("50 gate cases fail", dom_text(out / "index.html", fragment=f"#{fragment}"))
        # A hand-written link with more entries than the cap and an
        # off-grammar one inside the first 50 still yields 50 in-grammar ids:
        # the parser filters before it caps, as the writer does. (`since`
        # names the live incident; without it the link's cases are not read.)
        hand_written = urllib.parse.urlencode({"cases": ",".join(sixty[:51]), "since": OUTAGE_SINCE})
        self.assertIn("50 gate cases fail", dom_text(out / "index.html", query=hand_written))
        self.assertIn("50 gate cases fail", dom_text(out / "index.html", fragment=f"#{hand_written}"))

    def test_a_run_that_records_where_it_lives_links_its_build_and_transcripts_there(self):
        """The run page's build link opens the Console's bucket browser and a
        transcript link the object itself, for a run with gcs_base; the
        Spyglass link under the old bucket is gone from that page."""
        data = copy.deepcopy(self.data)
        base = "gs://kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/340/pull-kube-agents-smoke-test/2091000000000000563/"
        moved = [r for r in data["runs"] if r["build_id"] == "2091000000000000563"]
        self.assertEqual(len(moved), 1)
        moved[0]["gcs_base"] = base
        out = render_to(pathlib.Path(self.tmp.name) / "moved", data, health=health_doc())
        app = dom_text(out / "run.html", query="build=2091000000000000563")
        self.assertIn("console.cloud.google.com/storage/browser/kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/340/pull-kube-agents-smoke-test/2091000000000000563", app)
        self.assertIn("storage.cloud.google.com/kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/340/pull-kube-agents-smoke-test/2091000000000000563/artifacts/eval_case-19_rep1.log", app)
        self.assertNotIn("oss.gprow.dev/view/gs/kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/340/pull-kube-agents-smoke-test/2091000000000000563", app)

    def test_pr_view_outage_run(self):
        app = dom_text(self.run_page, query="build=2091000000000000563")
        self.assertIn("Smoke run for <a", app)
        self.assertIn("PR #340", app)
        self.assertIn("started Tue 7:16 AM ET", app)
        self.assertIn("finished 9:28 AM ET", app)
        self.assertIn("3 of 10 gate cases failed. None of them look like your PR.", app)
        self.assertIn("Gate outage at the time of this run", app)
        self.assertIn("since Tue 5:00 AM ET", app)
        self.assertIn('class="tag shared">failing on 4 other PRs', app)
        self.assertIn("check-16", app)
        self.assertIn("passed", app)
        self.assertIn("artifacts/eval_case-19_rep1.log", app)
        self.assertIn("oss.gprow.dev/view/gs/kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/340/pull-kube-agents-smoke-test/2091000000000000563", app)
        self.assertIn("Nothing right now.", app)
        self.assertIn("held out", app)
        self.assertIn('href="cases.html#case-19">this case\'s history</a>', app)

    def test_pr_view_run_with_an_unexplained_failure(self):
        app = dom_text(self.run_page, query="build=2091000000000000557")
        self.assertIn("3 of 4 failures match the outage; 1 is unexplained so far.", app)
        self.assertIn('class="tag unclear">unexplained', app)
        self.assertIn("Fix the PR.", app)

    def test_pr_view_green_and_setup_death(self):
        app = dom_text(self.run_page, query="build=2091000000000000459")
        self.assertIn("All 10 gate cases passed.", app)
        self.assertIn("This run is green", app)
        app = dom_text(self.run_page, query="build=2091000000000000534")
        self.assertIn("died during setup", app)
        # The bold lead is the `do`'s own first sentence, not a prefix (#1608).
        self.assertIn("<b>Retest.</b> If it dies the same way again", app)

    def test_pr_view_conflicted_merge_says_rebase(self):
        # #1608: classify.py gives the run a rebase `do`, and this page is the
        # only surface that shows it. The generic unmeasured branch used to
        # catch the run and send the author to a build log for an image build
        # that never started.
        data = load_fixture()
        data["generated_at"] = NOW
        for run in data["runs"]:
            if str(run.get("build_id")) == SETUP_DEATH_BUILD:
                run["merge_conflict"] = True
        out = render_to(pathlib.Path(self.tmp.name) / "conflict", data, health=health_doc())
        app = dom_text(out / "run.html", query=f"build={SETUP_DEATH_BUILD}")
        self.assertIn("would not merge into main", app)
        self.assertIn("Rebase on main and push.", app)
        self.assertIn("A retest re-runs the same conflicted merge.", app)
        self.assertNotIn("Read the build log", app)
        self.assertNotIn("died during setup", app)

    def test_pr_view_not_evaluated_run(self):
        # The suite's own verdict: neither the hard-failure page ("Read the
        # build log") nor the PR's ("Fix the PR."), and the lost case sits
        # under Not graded.
        app = dom_text(self.run_page, query=f"build={NOT_EVALUATED_BUILD}")
        self.assertIn("Not evaluated: 1 gate case lost every repetition to infrastructure.", app)
        self.assertIn("Not graded · 1", app)
        self.assertIn("<b>Retest once the environment is healthy.</b>", app)
        self.assertIn("no absolute-check failure", app)
        for absent in ("Read the build log", "Fix the PR.", "absolute rule", "Nothing right now."):
            self.assertNotIn(absent, app)
        index = dom_text(self.index)
        self.assertIn('class="runrow v-not_evaluated"', index)
        self.assertIn("not evaluated · 1 case lost", index)

    def test_brief_row_of_a_not_evaluated_run_with_no_tasks_says_so(self):
        # classify_run keeps the suite's verdict for a record with the field
        # and no parsed tasks (test_eval_dashboard_classify.py), and the run
        # page headlines it "Not evaluated"; the Brief's row used to reach the
        # unmeasured branch first and read "no cases recorded" under a
        # v-not_evaluated border. The three surfaces agree.
        data = copy.deepcopy(self.data)
        for run in data["runs"]:
            if str(run.get("build_id")) == NOT_EVALUATED_BUILD:
                run["tasks"] = []
        out = render_to(pathlib.Path(self.tmp.name) / "noteval-notasks", data, health=health_doc())
        index = dom_text(out / "index.html")
        row = re.search(r'<a class="runrow v-not_evaluated"[^>]*>.*?</a>', index, re.S)
        self.assertIsNotNone(row, index[:400])
        self.assertIn("not evaluated · 1 case lost", row.group(0))
        self.assertNotIn("no cases recorded", row.group(0))
        app = dom_text(out / "run.html", query=f"build={NOT_EVALUATED_BUILD}")
        self.assertIn("Not evaluated: 1 gate case lost every repetition to infrastructure.", app)
        # No task was parsed, so there is no card; the case the suite named
        # is still listed under the heading the lede and "What to do" point at.
        self.assertIn("Not graded · 1", app)
        self.assertIn("case-29", app)
        self.assertIn("recorded no grading for it", app)

    def test_a_lost_case_the_dashboards_roster_holds_out_is_still_listed_as_not_graded(self):
        # The suite's roster is the branch's; the dashboard's checkout can be
        # older and not yet admit a case the branch lost every repetition
        # of. The headline, the lede and the Brief row count it from the
        # suite's list, so the run page lists it too, with the held-out tag,
        # instead of showing the author nothing under "Not graded".
        data = copy.deepcopy(self.data)
        renamed = "case-29-next"
        self.assertNotIn(renamed, ROSTER_AT_SPLIT)
        for run in data["runs"]:
            if str(run.get("build_id")) == NOT_EVALUATED_BUILD:
                run["not_evaluated"] = [renamed]
                for task in run["tasks"]:
                    if task["name"] == "case-29":
                        task["name"] = renamed
        out = render_to(pathlib.Path(self.tmp.name) / "noteval-heldout", data, health=health_doc())
        app = dom_text(out / "run.html", query=f"build={NOT_EVALUATED_BUILD}")
        self.assertIn("Not evaluated: 1 gate case lost every repetition to infrastructure.", app)
        self.assertIn(f"Nothing was graded for {renamed}", app)
        self.assertIn("Not graded · 1", app)
        card = re.search(r'<div class="case">.*?</div></div>', app, re.S)
        self.assertIsNotNone(card, app[:400])
        self.assertIn(renamed, card.group(0))
        self.assertIn('class="tag held"', card.group(0))
        self.assertNotIn("recorded no grading", app, "the run has the case's record; the card is it")
        index = dom_text(out / "index.html")
        self.assertIn("not evaluated · 1 case lost", index)

    def test_pr_view_unknown_build(self):
        app = dom_text(self.run_page, query="build=1")
        self.assertIn(f"No run with that id in the last {render.RUN_VIEW_DAYS} days.", app)
        app = dom_text(self.run_page)
        self.assertIn("Which run?", app)

    def test_pages_render_whole_when_every_fetch_fails(self):
        # From file:// every fetch fails, as it does on storage.cloud.google.com
        # (an XHR there is answered with a login redirect). The pages must
        # render fully from their inlined data, the badge must not call the
        # feed unreachable, and it must say how old the page can be instead.
        # The clock is pinned to the data's generated_at so the badge is fresh.
        for name, query, expect in (
            ("index.html", "", "3 gate cases fail on every PR"),
            ("index.html", "", "Runs in this window"),
            ("run.html", "build=2091000000000000563", "3 of 10 gate cases failed. None of them look like your PR."),
        ):
            page = clock_page(self.out / name, NOW)
            html = dom_html(page, query=query)
            app = html[html.find('<div id="app">'):html.find("<script>\n/* The Brief")]
            self.assertIn(expect, app, f"{name}?{query}")
            self.assertNotIn("could not render", app, name)
            cls, text = freshness_badge(html)
            self.assertEqual(cls, "fresh", f"{name}: not amber")
            self.assertNotIn("UNREACHABLE", text, name)
            self.assertNotIn("STALE", text, name)
            self.assertEqual(text, "updated Tue 10:30 AM ET · 0m ago · regenerated every 15 min", name)

    def test_a_page_without_its_data_element_says_so(self):
        # A truncated upload must not read as a quiet, empty dashboard.
        for name, query in (("index.html", ""), ("run.html", "build=2091000000000000563")):
            page = self.out / name
            copy = page.with_name(page.stem + "-nodata" + page.suffix)
            copy.write_text(re.sub(r'<script type="application/json" id="inline-brief">.*?</script>', "", page.read_text(), count=1, flags=re.DOTALL))
            app = dom_text(copy, query=query)
            self.assertIn("This page could not render.", app, name)
            self.assertIn("inline-brief", app, name)
            self.assertNotIn("No gate verdict is published", app, name)
            self.assertNotIn("No run with that id", app, name)

    def test_old_inline_data_still_reads_stale(self):
        # Not calling a failed poll UNREACHABLE must not hide real staleness:
        # inlined data older than its stale_after_s (7200 s default) is STALE.
        three_hours_on = "2026-09-08T17:30:00+00:00"
        for name in ("index.html", "run.html", "grid.html", "cases.html", "nightly.html"):
            cls, text = freshness_badge(dom_html(clock_page(self.out / name, three_hours_on)))
            self.assertEqual(cls, "fresh stale", name)
            self.assertTrue(text.startswith("STALE · updated "), f"{name}: {text}")
            self.assertIn("180m ago · regenerated every 15 min", text, name)
            self.assertNotIn("UNREACHABLE", text, name)


RC_RELEASE = {
    "build_id": "2090000000000000070", "rc_tag": "staging_2609092307_0707070", "commit": "0707070", "tier": "nightly",
    "verdict": "GREEN", "result": "SUCCESS", "started": "2025-09-11T03:35:01+00:00", "finished": "2025-09-11T07:51:10+00:00",
    "duration_s": 10554, "project": "kube-agents-evals-10",
    "artifacts_url": "https://oss.gprow.dev/view/gs/kube-agents-prow/logs/post-kube-agents-eval-rc/2090000000000000070",
    "pass_rate": 0.88, "baseline_rate": None, "margin": None,
    "tasks": [{"name": f"case-{n}", "result": "pass" if n < 15 else "fail"} for n in range(25)] + [{"name": "case-infra", "result": "infra"}],
}
MERGES = [
    {"sha": "abc1234abc1234", "at": "2026-09-07T20:10:00+00:00", "title": "fix(ci): the thing", "pr": 1280},
    {"sha": "def5678def5678", "at": "2026-09-08T12:40:00+00:00", "title": "docs: no pr number", "pr": None},
]


def clicked_page(page: pathlib.Path, selector: str) -> pathlib.Path:
    """A copy of the rendered page that clicks `selector` once the script
    has rendered: the page's script runs synchronously at the end of the
    body, so a script after it sees the rendered DOM."""
    shim = f"<script>(() => {{ const el = document.querySelector({json.dumps(selector)}); if (el) el.click(); }})();</script>"
    copy = page.with_name(page.stem + "-click" + page.suffix)
    copy.write_text(page.read_text().replace("</body>", shim + "</body>", 1))
    return copy


@unittest.skipUnless(chrome(), "headless Chrome not found")
class CasesAndGridPagesTest(unittest.TestCase):
    """The Cases page and the Grid as a browser renders them from the
    fixture week. The roster is the test's: two of the trio are admitted,
    the third is dated as demoted, so every pill has a row."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        data = load_fixture()
        data["generated_at"] = NOW
        data["cases"] = [{"name": n, "domain": "cluster-debugging", "active": True} for n in CRASHLOOP_TRIO]
        data["cases"].append({"name": "retired-probe", "domain": "cost", "active": False})
        data["releases"] = [
            RC_RELEASE,
            dict(RC_RELEASE, build_id="7", rc_tag="hostile", artifacts_url="javascript:alert(1)", verdict=None, started="2025-09-10T03:35:01+00:00"),
            # A release read from the lane's private bucket (SCHEMA.md,
            # releases[].gcs_base): its row links the Console, not Spyglass.
            dict(RC_RELEASE, build_id="2090000000000000071", rc_tag="evalcand_2611100000_0707070", started="2025-09-10T01:35:01+00:00",
                 gcs_base="gs://kube-agents-evals-presubmit-logs/logs/post-kube-agents-eval-rc/2090000000000000071/",
                 artifacts_url="https://oss.gprow.dev/view/gs/kube-agents-evals-presubmit-logs/logs/post-kube-agents-eval-rc/2090000000000000071"),
        ]
        data["pending_builds"] = [{"build_id": "2097300000000000000", "first_seen": "2026-09-08T14:00:00+00:00"}]
        # A green run that recorded no cases (the gate revalidated the
        # branch's earlier run) sits inside the live window: no Grid column.
        data["runs"].append({"build_id": "2097299999999999999", "pr": 4242, "started": "2026-09-08T13:00:00+00:00",
                             "finished": "2026-09-08T13:04:00+00:00", "result": "SUCCESS", "duration_s": 240, "tasks": []})
        # Hostile strings on the paths the Grid and the Cases page render.
        oldest = next(r for r in data["runs"] if any(t.get("name") == CRASHLOOP_TRIO[0] and t.get("reps") for t in r["tasks"]))
        next(t for t in oldest["tasks"] if t.get("name") == CRASHLOOP_TRIO[0])["reps"][0]["reason"] = "<script>alert(1)</script> required phrases absent"
        data["cases"].append({"name": "<img src=x onerror=alert(2)>", "domain": "<b>x</b>", "active": False, "nightly_active": True})
        # A case whose only failure is older than brief.json's 14-day run
        # window: its "last failure" cannot link a run page that has no run.
        data["runs"].append({"build_id": "2090000000000000000", "pr": 777, "started": "2026-08-20T10:00:00+00:00",
                             "finished": "2026-08-20T11:00:00+00:00", "result": "FAILURE", "duration_s": 3600,
                             "tasks": [{"name": "old-failure-case", "result": "fail", "reps": [{"n": 1, "result": "fail", "reason": "check ancient: required phrases absent"}]}]})
        data["cases"].append({"name": "old-failure-case", "domain": "cost", "active": True})
        # A case demoted under the 2026-09-22 protocol: off both presubmit
        # files, in the nightly one, dated on the roster page. It is a
        # held-out row with the demoted pill, not a "nightly only" one.
        data["cases"].append({"name": "demoted-nightly-case", "domain": "cost", "active": False, "nightly_active": True})
        # A blocking case whose task.yaml names no domain: the slug "unknown".
        # Its one pass in the live window gives it a Grid row.
        data["cases"].append({"name": "no-domain-case", "domain": "unknown", "active": True})
        max((r for r in data["runs"] if r["tasks"] and r["started"] < NOW), key=lambda r: r["started"])["tasks"].append(
            {"name": "no-domain-case", "result": "pass", "reps": [{"n": 1, "result": "pass"}]})
        history = history_lines(
            dict(health_doc("GREEN"), tick="2026-09-06T01:00:00+00:00", since="2026-09-06T01:00:00+00:00"),
            dict(health_doc(since="2026-09-07T14:00:00+00:00"), tick="2026-09-07T14:00:00+00:00"),
            dict(health_doc("GREEN"), tick="2026-09-08T01:00:00+00:00", since="2026-09-08T01:00:00+00:00"),
            dict(health_doc(), tick="2026-09-08T09:00:00+00:00"),
            dict(health_doc(), tick=NOW),
        )
        admitted = frozenset([*CRASHLOOP_TRIO[:2], "no-domain-case"])
        with unittest.mock.patch.object(render.classify, "admitted_cases", return_value=admitted), \
                unittest.mock.patch.object(render, "demotion_dates", return_value={CRASHLOOP_TRIO[2]: "2026-09-02", "demoted-nightly-case": "2026-09-02"}), \
                unittest.mock.patch.object(render, "recent_merges", return_value=MERGES):
            cls.out = render_to(cls.tmp.name, data, health=health_doc(), history=history)
        cls.cases_page = cls.out / "cases.html"
        cls.grid_page = cls.out / "grid.html"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_cases_page_rows_pills_rates_and_last_failure(self):
        app = dom_text(self.cases_page)
        self.assertIn("How reliable is each test?", app)
        self.assertIn('<tr class="grp"><td colspan="8">cluster debugging</td></tr>', app)
        self.assertIn('id="case-case-19"', app)
        self.assertIn('<span class="st blocking">blocking</span>', app)
        self.assertIn('<span class="st demoted">demoted 09-02</span>', app)
        self.assertIn("held out · 3 cases", app, "the active demoted case, the active held-out one and the nightly demoted one")
        self.assertEqual(app.count("demoted 09-02"), 2, "the nightly demoted case carries the dated pill too")
        self.assertIn("not in any matrix · 1 case", app)
        self.assertNotIn('id="case-retired-probe"', app, "retired cases are folded until asked for")
        self.assertIn('class="rate ', app)
        self.assertIn("Nightly 7d", app)
        self.assertIn('<span class="rate none">—</span>', app, "no nightly on record reads as a dash")
        self.assertIn("Last failure was", app)
        self.assertIn("check-16", app)
        self.assertIn('<span class="lbl">Last failure was</span> <span><b>', app)
        self.assertIn(" ET", app)
        self.assertNotIn(" UTC", app)
        self.assertIn("how the roster works", app)
        self.assertIn('href="run.html#build=', app)
        self.assertNotIn(".html?", app, "the pages write the fragment form only")

    def test_cases_page_sorts_filters_and_the_hash_highlight(self):
        by_name = dom_text(self.cases_page, query="sort=name")
        self.assertNotIn('class="grp"', by_name, "a flat list by name has no group rows")
        self.assertIn('id="case-retired-probe"', by_name)
        names = re.findall(r'id="case-([^"]+)"', by_name)
        self.assertEqual(names, sorted(names))
        blocking = dom_text(self.cases_page, query="show=blocking")
        self.assertNotIn("demoted 09-02", blocking)
        self.assertIn('<span class="st blocking">blocking</span>', blocking)
        held = dom_text(self.cases_page, query="show=held")
        self.assertIn("demoted 09-02", held)
        self.assertIn('id="case-demoted-nightly-case"', held, "a case demoted to the nightly is a held-out row")
        self.assertNotIn('class="st blocking"', held)
        self.assertNotIn('id="case-demoted-nightly-case"', blocking)
        highlighted = dom_text(self.cases_page, fragment="#case-18")
        self.assertIn('<tr id="case-case-18" class="main hl">', highlighted)
        self.assertEqual(dom_text(self.cases_page, fragment="#sort=name&show=held"), dom_text(self.cases_page, query="sort=name&show=held"), "the fragment form reads the same")
        # The row is scrolled to once, on navigation; the polls that follow
        # re-render without pulling the reader back to it.
        self.assertEqual(scrolls(dom_html(scroll_counting_page(self.cases_page), fragment=CASES_ROW_ANCHOR, budget_ms=CASES_TWO_POLLS_BUDGET_MS)).group(1), "1")
        clicked = dom_text(clicked_page(self.cases_page, 'button[data-toggle="retired"]'))
        self.assertIn('id="case-retired-probe"', clicked)

    def test_the_no_domain_group_rows_carry_the_label_and_tooltip(self):
        tip = 'title="cases with no domain on record"'
        self.assertIn(f'<tr class="grp"><td colspan="8" {tip}>no domain</td></tr>', dom_text(self.cases_page))
        self.assertIn(f'<div class="grp" {tip}>no domain · blocking</div>', dom_text(self.grid_page))

    def test_grid_live_window_columns_markers_and_folding(self):
        app = dom_text(self.grid_page)
        self.assertIn("Cases by run", app)
        self.assertIn('data-window="36h" class="on"', app)
        self.assertIn('class="grp">cluster debugging · blocking</div>', app)
        self.assertIn('class="nm h"', app, "the demoted case is a held-out row")
        self.assertIn("outage: shared break", app)
        self.assertIn("merge #1280", app, "merged 18 hours before the data's generated_at")
        self.assertIn('class="mk incident"', app)
        self.assertIn('class="c running"', app, "a pending build is a still-running column")
        self.assertIn('class="c died"', app, "a setup death is a column with no cases")
        self.assertIn("presubmit runs in start order", app)
        six = dom_text(self.grid_page, query="window=6h")
        self.assertLess(six.count('class="hd"'), app.count('class="hd"'))
        self.assertEqual(six, dom_text(self.grid_page, fragment="#window=6h"), "the fragment form reads the same")
        failing = dom_text(self.grid_page, query="rows=failing")
        self.assertNotIn("passed everything in this window", failing)

    def test_hostile_data_and_a_bad_fragment_never_break_the_new_pages(self):
        for page in (self.cases_page, self.grid_page):
            for fragment in ("", "#%", "#%E0%A4%A"):
                app = dom_text(page, fragment=fragment)
                self.assertNotIn("<img", app, f"{page.name}{fragment}")
                self.assertNotIn("<script>alert", app, f"{page.name}{fragment}")
                self.assertNotIn("<b>x</b>", app, f"{page.name}{fragment}")
                self.assertNotIn("could not render", app, f"{page.name}{fragment}")
                self.assertIn("case-19", app, f"{page.name}{fragment} rendered")
        cases = dom_text(self.cases_page)
        self.assertIn("&lt;img src=x onerror=alert(2)&gt;", cases, "the hostile name is on the page, escaped")

    def test_an_old_last_failure_links_the_pull_request_not_a_missing_run_page(self):
        app = dom_text(self.cases_page)
        row = app.split('id="case-old-failure-case"', 1)[1].split("</tr>", 2)[1]
        self.assertIn("check ancient", row)
        self.assertNotIn("run.html#build=2090000000000000000", row)
        self.assertIn('href="https://github.com/gke-labs/kube-agents/pull/777"', row)
        self.assertIn("older than this page&#x27;s 14-day run window".replace("&#x27;", "'"), row)
        # A failure inside the window still opens the run's page.
        self.assertIn('href="run.html#build=', app)

    def test_a_green_run_without_cases_gets_no_grid_column(self):
        app = dom_text(self.grid_page)
        self.assertNotIn("#4242", app)
        self.assertIn("without cases", app)
        self.assertIn("#4242", dom_text(self.out / "index.html"), "the Brief still lists it")

    def test_the_this_incident_chip_wins_over_a_window_parameter(self):
        query = urllib.parse.urlencode({"cases": CRASHLOOP_TRIO[0], "since": "2026-09-07T14:00:00Z", "until": "2026-09-08T01:00:00Z", "window": "24h"})
        app = dom_text(self.grid_page, query=query)
        self.assertIn('data-window="24h" class="on"', app)
        clicked = dom_text(clicked_page(self.grid_page, 'button[data-window="linked"]'), query=query)
        self.assertIn('data-window="linked" class="on"', clicked)
        self.assertNotIn('data-window="24h" class="on"', clicked)

    def test_grid_deep_link_scopes_to_the_incident(self):
        # The form the Brief's "See it in the grid" link writes.
        fragment = "#since=2026-09-07T14:00:00Z&until=2026-09-08T01:00:00Z&cases=" + ",".join(CRASHLOOP_TRIO)
        app = dom_text(self.grid_page, fragment=fragment)
        self.assertIn("PAST OUTAGE", app)
        self.assertIn("read the brief →", app)
        self.assertIn('data-window="linked" class="on">this incident</button>', app)
        self.assertIn('class="grp">in this incident</div>', app)
        self.assertEqual(app.count('class="nm lk"'), 3, "the linked cases are pinned first")
        self.assertIn("#298", app, "red inside that window")
        self.assertNotIn("#340", app, "ran the next morning")
        self.assertIn("merge #1280", app, "merged inside the window")
        self.assertNotIn('class="c running"', app, "a past window has no running columns")
        self.assertIn("Mon 10:00 AM – 9:00 PM ET", app)
        # A link posted in the older query form opens the same window.
        query = urllib.parse.urlencode({"cases": ",".join(CRASHLOOP_TRIO), "since": "2026-09-07T14:00:00Z", "until": "2026-09-08T01:00:00Z"})
        self.assertEqual(app, dom_text(self.grid_page, query=query))

    def test_a_cell_click_opens_the_detail_panel(self):
        page = clicked_page(self.grid_page, 'button.c.fail[data-case="case-19"]')
        app = dom_text(page)
        self.assertIn('id="detail"', app)
        self.assertIn("<code>case-19</code>", app)
        self.assertIn("failed all 3 graded reps", app)
        self.assertIn("check-16", app)
        self.assertIn("other case", app)
        self.assertIn('href="cases.html#case-19"', app)
        self.assertIn("this run&#x27;s page".replace("&#x27;", "'"), app)
        self.assertIn("artifacts/eval_case-19_rep1.log", app)
        self.assertIn('class="c fail sel"', app)
        self.assertNotIn('id="detail"', dom_text(self.grid_page), "nothing is selected until a cell is clicked")

    def test_the_brief_lists_the_release_candidates(self):
        app = dom_text(self.out / "index.html")
        self.assertIn("Release candidates", app)
        self.assertIn('href="https://oss.gprow.dev/view/gs/kube-agents-prow/logs/post-kube-agents-eval-rc/2090000000000000070"', app)
        self.assertIn('href="https://console.cloud.google.com/storage/browser/kube-agents-evals-presubmit-logs/logs/post-kube-agents-eval-rc/2090000000000000071"', app)
        self.assertNotIn("oss.gprow.dev/view/gs/kube-agents-evals-presubmit-logs", app)
        self.assertIn('<span class="pill p-pass">GREEN</span>', app)
        self.assertIn("88.0%", app)
        self.assertIn("baselines maturing", app)
        self.assertIn("15/25", app)
        self.assertIn("1 infra excluded", app)
        self.assertIn("Sep 10, 11:35 PM ET", app)
        self.assertIn("2h 56m", app)
        self.assertIn('<span class="pill p-infra">NO VERDICT</span>', app)
        self.assertIn("no eval banner · job SUCCESS", app)
        self.assertNotIn("javascript:", app)
        self.assertNotIn('href="hostile', app)



class NotEvaluatedVerdictTest(unittest.TestCase):
    """The fourth verdict (classify.py: the suite itself could not evaluate
    the run) travels through brief.json and the pages know its token."""

    def test_the_brief_carries_the_verdict_and_the_lost_cases(self):
        data = load_fixture()
        data["generated_at"] = NOW
        data["cases"] = [{"name": n, "active": True} for n in CRASHLOOP_TRIO]
        brief = render.brief_document(data, render.normalize_health(health_doc()), None, None)
        run = next(r for r in brief["runs"] if r["build"] == NOT_EVALUATED_BUILD)
        self.assertEqual(run["verdict"], "not_evaluated")
        self.assertEqual(run["not_evaluated"], ["case-29"])
        self.assertTrue(run["headline"].startswith("Not evaluated: 1 gate case lost every repetition"))
        self.assertTrue(run["do"].startswith("Retest once the environment is healthy."))
        other = next(r for r in brief["runs"] if r["build"] == "2091000000000000563")
        self.assertEqual(other["not_evaluated"], [], "every other verdict carries the empty list")

    def test_pages_js_and_the_template_know_the_token(self):
        script = PAGES_JS.read_text()
        self.assertIn('run.verdict === "not_evaluated"', script)
        self.assertIn(".runrow.v-not_evaluated", (PAGES_JS.parent / "page.html.tmpl").read_text())


# --- the Scenarios page -----------------------------------------------------

SCENARIO_KEY = {"setup_id": "other-model-kubeagents-mcp", "scoring_version": "v1", "judge_model": "model-x", "fleet": 1, "verifiers": 1, "mode": "next"}
SCENARIO_OLD_KEY = dict(SCENARIO_KEY, setup_id="setup-x", mode=None)
SCENARIO_LEAD_IN = "critical requirements:\n- The reply names the cluster.\n  It cites a live read.\n- It says nothing else.\n"
# The window's clock in the unit tests: records on Sep 1-10 at 05:00Z, the
# last seven days before this reach back to Sep 4 14:30Z, so Sep 5-10 are in.
WINDOW_NOW_MS = render.iso_ms("2026-09-11T14:30:00+00:00")


def store_record(case, day, build, runs=3, passes=3, key=SCENARIO_KEY):
    return {"case": case, "recorded_at": f"2026-09-{day:02d}T05:00:00Z", "commit": "abc1234", "key": dict(key),
            "runs": runs, "passes": passes, "build": build, "object": f"gs://x/evidence/{case}/{build}.jsonl"}


def night_run(build, day, tasks, job="ci-kube-agents-eval-nightly"):
    return {"build_id": build, "tier": "nightly", "job": job, "pr": None, "started": f"2026-09-{day:02d}T00:00:10+00:00",
            "finished": f"2026-09-{day:02d}T04:00:00+00:00", "result": "SUCCESS", "tasks": tasks}


def night_task(name, *reps):
    return {"name": name, "result": "pass", "reps": [dict(r) for r in reps]}


def task_yaml(root, name, body):
    path = pathlib.Path(root) / "bench" / "tasks" / name / "task.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


def scenario_checkout(root):
    """A checkout with three tasks and a domains.yaml: the proven blocking
    case, a proving nightly case whose task has no expected_output and a
    hostile prompt, and a demoted case marked expected_fail."""
    task_yaml(root, "proven-case", "name: Finds the idle pool\ndomain: cost\nprompt: Which node pool in seeded-b is idle?\nexpected_output: |\n" + "".join(f"  {line}\n" for line in SCENARIO_LEAD_IN.splitlines()))
    task_yaml(root, "proving-case", "name: Answers with a <script>alert(1)</script> twist\ndomain: cost\nprompt: \"<img src=x onerror=alert(2)> " + "word " * 60 + "\"\n")
    task_yaml(root, "demoted-case", "name: Drains a node\ndomain: reliability\nprompt: Drain it.\nexpected_output: It drains.\nexpected_fail: true\n")
    (pathlib.Path(root) / "docs" / "designs").mkdir(parents=True, exist_ok=True)
    (pathlib.Path(root) / "docs" / "designs" / "domains.yaml").write_text(
        "domains:\n  - slug: reliability\n    name: Reliability (x)\n    meaning: Checks whether workloads survive maintenance.\n"
        "  - slug: cost\n    name: Cost\n    meaning: Finds idle resources you are paying for.\n  - slug: upgrades\n    name: Upgrades\n"
        "allowlist:\n  - slug: upgrades\n")


def scenario_data():
    """The fixture week (NOW is Sep 8 14:30Z) plus the three cases, a
    historical fourth with no task, and nightly runs for the store's builds:
    proven-case and demoted-case ran the nights of Sep 1-8 (Sep 1 falls
    outside the seven-day window, so 7 nights pool: 21 and 14 reps),
    proving-case one night, Sep 8, with 2 of 3 passing."""
    data = load_fixture()
    data["generated_at"] = NOW
    data["cases"] = [
        {"name": "proven-case", "domain": "cost", "active": True, "nightly_active": True},
        {"name": "proving-case", "domain": "cost", "active": False, "nightly_active": True},
        {"name": "demoted-case", "domain": "reliability", "active": False, "nightly_active": True},
        {"name": "historical-case", "domain": "unknown", "active": False, "nightly_active": False},
    ]
    runs = []
    for day in range(1, 9):
        build = f"3000000000000000{day:03d}"
        runs.append(night_run(build, day, [
            night_task("proven-case", {"n": 1, "result": "pass", "turn1_s": 5.0 + day, "agent_s": 100.0 + day}, {"n": 2, "result": "pass", "agent_s": 140.0}, {"n": 3, "result": "pass", "agent_s": 160.0}),
            night_task("demoted-case", {"n": 1, "result": "pass", "agent_s": 10.0}, {"n": 2, "result": "pass", "agent_s": 10.0}),
        ]))
    runs.append(night_run("3000000000000000009", 8, [
        night_task("proving-case", {"n": 1, "result": "pass", "turn1_s": 4.0, "agent_s": 30.0}, {"n": 2, "result": "fail", "agent_s": 50.0}, {"n": 3, "result": "pass", "agent_s": 40.0}),
    ]))
    data["runs"].extend(runs)
    return data


def scenario_store():
    records = [store_record("proven-case", day, f"3000000000000000{day:03d}") for day in range(1, 9)]
    records += [store_record("demoted-case", day, f"3000000000000000{day:03d}", runs=2, passes=2) for day in range(1, 9)]
    records.append(store_record("proving-case", 8, "3000000000000000009", runs=3, passes=2))
    return {"schema_version": 1, "source": "gs://x/evidence", "read_at": NOW, "window_days": 90, "lead_days": 14, "max_objects": 200,
            "listed": len(records), "fetched": len(records), "truncated": {}, "older": {}, "partial": None, "warnings": [], "error": None, "records": records}


class ScenariosDocumentTest(unittest.TestCase):
    def test_trim_text(self):
        self.assertIsNone(render.trim_text(None))
        self.assertIsNone(render.trim_text("  \n "))
        self.assertIsNone(render.trim_text(12))
        self.assertEqual(render.trim_text("  two\n  lines "), "two lines")
        long = "word " * 60
        cut = render.trim_text(long)
        self.assertTrue(cut.endswith("…"), cut)
        self.assertLessEqual(len(cut), render.SUMMARY_MAX_CHARS + 1)
        self.assertNotIn("wor…", cut, "cut at a word, not inside one")
        self.assertEqual(render.trim_text("x" * 230), "x" * 220 + "…", "no space inside the limit: a hard cut")
        exact = " ".join(["word"] * 44)  # 219 characters; a space sits at index 219
        self.assertEqual(render.trim_text(exact + " more words"), exact + "…", "a word that ends at the limit stays")
        self.assertEqual(render.trim_text("a" * 219 + " bb"), "a" * 219 + "…", "a space at the limit itself: the word before it stays whole")
        self.assertEqual(render.trim_text("end with punctuation, " + "x" * 230), "end with punctuation…", "trailing punctuation goes with the cut")
        self.assertEqual(render.trim_text(SCENARIO_LEAD_IN), "The reply names the cluster. It cites a live read.", "a checklist's first item, continuation lines joined, the lead-in dropped")
        self.assertEqual(render.trim_text("- first\n- second"), "first")
        self.assertEqual(render.trim_text("1. first\n2) second"), "first")
        self.assertEqual(render.trim_text("Prose first.\nMore prose.\n- then a list"), "Prose first. More prose. - then a list", "a list that starts after line two is not a checklist")

    def test_task_summary_reads_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            scenario_checkout(root)
            task_yaml(root, "bad-yaml", "name: [unclosed\n")
            task_yaml(root, "not-a-map", "- just\n- a list\n")
            task_yaml(root, "no-name", "prompt: p\nexpected_output: e\n")
            self.assertEqual(render.task_summary("proven-case", root), {
                "name": "Finds the idle pool", "prompt": "Which node pool in seeded-b is idle?",
                "expected_output": "The reply names the cluster. It cites a live read.", "expected_fail": False})
            proving = render.task_summary("proving-case", root)
            self.assertIsNone(proving["expected_output"], "a missing field is null, not a crash")
            self.assertTrue(proving["prompt"].startswith("<img src=x onerror=alert(2)> word"))
            self.assertTrue(render.task_summary("demoted-case", root)["expected_fail"])
            self.assertEqual(render.task_summary("no-name", root)["name"], "no-name", "the case id stands in for a missing name")
            for name in ("historical-case", "bad-yaml", "not-a-map", "../docs/designs/domains.yaml", ""):
                self.assertIsNone(render.task_summary(name, root), name)

    def test_domain_rows_in_file_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self.assertEqual(render.domain_rows(root), [], "no file: no rows")
            scenario_checkout(root)
            self.assertEqual(render.domain_rows(root), [
                {"slug": "reliability", "meaning": "Checks whether workloads survive maintenance."},
                {"slug": "cost", "meaning": "Finds idle resources you are paying for."},
                {"slug": "upgrades", "meaning": None},
            ])
            (root / "docs" / "designs" / "domains.yaml").write_text("domains: [unclosed\n")
            self.assertEqual(render.domain_rows(root), [])

    def test_confidence_levels(self):
        def records(day_passes, key=SCENARIO_KEY, case="c"):
            return [store_record(case, day, f"3{day:018d}", runs=3, passes=passes, key=key) for day, passes in enumerate(day_passes, start=1)]
        def level(day_passes, status="blocking", expected_fail=False, key=SCENARIO_KEY, now_ms=WINDOW_NOW_MS):
            state, _ = render.confidence_window(records(day_passes, key), now_ms)
            return render.case_confidence(state, status, expected_fail)
        full_clean = level([3] * 10)
        self.assertEqual((full_clean["level"], full_clean["runs"], full_clean["passes"], full_clean["full"], full_clean["min_runs"], full_clean["window_days"]), ("proven", 18, 18, True, 6, 7), "the six nights inside the window")
        self.assertEqual((full_clean["since"], full_clean["as_of"]), ("2026-09-05T05:00:00Z", "2026-09-10T05:00:00Z"), "the window's oldest and newest records")
        self.assertEqual(level([3] * 4 + [2, 2, 2, 3, 3, 3])["level"], "proving", "15 of the window's 18 is 83%: between the proving floor and the bar")
        self.assertEqual(level([3] * 4 + [1] * 6)["level"], "in_development", "6 of the window's 18 is under 70%")
        short = level([3] * 5)
        self.assertEqual((short["level"], short["runs"], short["passes"], short["full"]), ("proving", 3, 3, False), "one night in the window: short of the minimum")
        self.assertEqual(level([1] * 5)["level"], "proving", "a short window is proving however it reads so far")
        stale = level([3, 3])
        self.assertEqual((stale["level"], stale["runs"], stale["since"]), ("proving", 0, None), "nothing inside the window reads as no record")
        self.assertEqual(level([3] * 10, status="demoted")["level"], "in_development")
        self.assertEqual(level([3] * 10, status="held_out")["level"], "in_development")
        self.assertEqual(level([3] * 10, status="retired")["level"], "in_development")
        self.assertEqual(level([3] * 10, status="nightly_only")["level"], "proven", "the nightly's own record proves a nightly case")
        self.assertEqual(level([3] * 10, expected_fail=True)["level"], "in_development")
        none = render.case_confidence(None, "blocking", False)
        self.assertEqual((none["level"], none["runs"], none["passes"], none["rate"], none["full"], none["since"], none["as_of"]), ("proving", 0, 0, None, False, None, None))
        # A key change starts a new window: ten nights at the old key, one at the new.
        mixed = records([3] * 10, key=SCENARIO_OLD_KEY) + [store_record("c", 20, "3000000000000000020", key=SCENARIO_KEY)]
        state, builds = render.confidence_window(mixed, render.iso_ms("2026-09-21T14:30:00+00:00"))
        self.assertEqual((state["runs"], state["full"], state["since"]), (3, False, "2026-09-20T05:00:00Z"))
        self.assertEqual(builds, ["3000000000000000020"], "the window's builds are the new key's only")
        state, builds = render.confidence_window(records([3] * 10), WINDOW_NOW_MS)
        self.assertEqual(builds, [f"3{day:018d}" for day in range(5, 11)], "the window's nights, oldest first")
        state, _ = render.confidence_window(records([3] * 10), None)
        self.assertEqual(state["runs"], 30, "no clock: every record at the key")
        self.assertEqual(render.confidence_window([], WINDOW_NOW_MS), (None, []))

    def test_window_times_last_night_times_and_newest_pass_transcript(self):
        data = scenario_data()
        by_build = render.trend.nightly_runs_by_build(data)
        builds = [f"3000000000000000{day:03d}" for day in range(2, 9)]
        times = render.window_times("proven-case", builds, by_build)
        self.assertEqual((times["n_turn1"], times["n_agent"], times["source"]), (7, 21, "window"))
        self.assertEqual(times["turn1_p50_s"], 10.0, "day 5's rep 1: the median of days 2 to 8")
        self.assertEqual(times["agent_p50_s"], 140.0)
        self.assertIsNone(render.window_times("proven-case", ["3000000000000000999"], by_build), "a window whose runs are not on record has no timing")
        self.assertIsNone(render.window_times("proven-case", [], by_build))
        self.assertEqual(render.window_times("demoted-case", builds, by_build), {"n_agent": 14, "agent_p50_s": 10.0, "source": "window"}, "no turn 1 recorded: its keys are absent")
        nightly = render.nightly_runs(data)
        self.assertEqual(render.last_night_times("proven-case", nightly),
                         {"n_turn1": 1, "turn1_p50_s": 13.0, "turn1_p95_s": 13.0, "n_agent": 3, "agent_p50_s": 140.0, "source": "last_night", "at": "2026-09-08T04:00:00+00:00"},
                         "the newest night that timed the case, with its stamp")
        self.assertIsNone(render.last_night_times("historical-case", nightly))
        self.assertEqual(render.newest_pass_transcript("proven-case", nightly),
                         "https://oss.gprow.dev/view/gs/kube-agents-prow/logs/ci-kube-agents-eval-nightly/3000000000000000008/artifacts/eval_proven-case_rep1.log")
        self.assertIsNone(render.newest_pass_transcript("proving-case", nightly), "one rep failed: not a passing run")
        self.assertIsNone(render.newest_pass_transcript("historical-case", nightly))

    def test_brief_json_carries_the_scenario_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            scenario_checkout(root)
            (root / "store.json").write_text(json.dumps(scenario_store()))
            with unittest.mock.patch.object(render.classify, "admitted_cases", return_value=frozenset({"proven-case"})), \
                    unittest.mock.patch.object(render, "demotion_dates", return_value={"demoted-case": "2026-09-02"}):
                out = render_to(root, scenario_data(), extra_args=["--store", str(root / "store.json")])
                bare = render_to(root / "bare", scenario_data(), extra_args=["--repo-root", str(root)])
            brief = json.loads((out / "brief.json").read_text())
            self.assertEqual(brief["domains"], [
                {"slug": "reliability", "meaning": "Checks whether workloads survive maintenance."},
                {"slug": "cost", "meaning": "Finds idle resources you are paying for."},
                {"slug": "upgrades", "meaning": None}])
            self.assertEqual(brief["confidence_bar"], {"rate": 0.9, "min_runs": 6, "window_days": 7, "proving_min_rate": 0.7})
            proven = brief["cases"]["proven-case"]
            self.assertEqual(proven["summary"]["name"], "Finds the idle pool")
            self.assertEqual(proven["confidence"], {"level": "proven", "runs": 21, "passes": 21, "rate": 1.0, "full": True, "min_runs": 6, "window_days": 7, "since": "2026-09-02T05:00:00Z", "as_of": "2026-09-08T05:00:00Z"})
            self.assertEqual(proven["times"], {"n_turn1": 7, "turn1_p50_s": 10.0, "turn1_p95_s": 13.0, "n_agent": 21, "agent_p50_s": 140.0, "source": "window"})
            self.assertTrue(proven["transcript_url"].endswith("/3000000000000000008/artifacts/eval_proven-case_rep1.log"))
            proving = brief["cases"]["proving-case"]
            self.assertEqual((proving["confidence"]["level"], proving["confidence"]["runs"], proving["confidence"]["passes"], proving["confidence"]["full"]), ("proving", 3, 2, False))
            self.assertEqual(proving["times"], {"n_turn1": 1, "turn1_p50_s": 4.0, "turn1_p95_s": 4.0, "n_agent": 3, "agent_p50_s": 40.0, "source": "window"})
            self.assertIsNone(proving["transcript_url"])
            demoted = brief["cases"]["demoted-case"]
            self.assertEqual((demoted["status"], demoted["confidence"]["level"], demoted["confidence"]["runs"], demoted["summary"]["expected_fail"]), ("demoted", "in_development", 14, True))
            historical = brief["cases"]["historical-case"]
            self.assertIsNone(historical["summary"])
            self.assertEqual(historical["confidence"]["level"], "in_development", "retired, and no record")
            # Without a store every window is empty; the summaries still render.
            bare_brief = json.loads((bare / "brief.json").read_text())
            self.assertEqual(bare_brief["cases"]["proven-case"]["confidence"]["level"], "proving")
            self.assertEqual(bare_brief["cases"]["proven-case"]["confidence"]["runs"], 0)
            self.assertEqual(bare_brief["cases"]["proven-case"]["times"]["source"], "last_night", "no window: the last recorded night's times, named as such")
            self.assertEqual(bare_brief["cases"]["proven-case"]["times"]["at"], "2026-09-08T04:00:00+00:00")
            self.assertIsNone(bare_brief["cases"]["historical-case"]["times"])
            self.assertEqual(bare_brief["cases"]["proven-case"]["summary"]["name"], "Finds the idle pool")
            self.assertFalse((out / "scenarios.html").exists(), "the view lives on the Cases page")
            self.assertNotIn("scenarios.html", render.PAGE_TEMPLATE.read_text())


@unittest.skipUnless(chrome(), "headless Chrome not found")
class ScenariosPageTest(unittest.TestCase):
    """The Cases page's scenarios view as a browser renders it from the three-case checkout."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(cls.tmp.name)
        scenario_checkout(root)
        (root / "store.json").write_text(json.dumps(scenario_store()))
        with unittest.mock.patch.object(render.classify, "admitted_cases", return_value=frozenset({"proven-case"})), \
                unittest.mock.patch.object(render, "demotion_dates", return_value={"demoted-case": "2026-09-02"}), \
                unittest.mock.patch.object(render, "recent_merges", return_value=MERGES):
            cls.out = render_to(root, scenario_data(), health=health_doc("GREEN"), extra_args=["--store", str(root / "store.json")])
            data = load_fixture()
            data["generated_at"] = NOW
            cls.empty = render_to(root / "empty", data, health=health_doc("GREEN"))
            # The same checkout without a store: every card's times are the last recorded night's.
            cls.bare = render_to(root / "bare", scenario_data(), health=health_doc("GREEN"), extra_args=["--repo-root", str(root)])
        cls.page = cls.out / "cases.html"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_sections_cards_badges_times_and_links(self):
        app = dom_text(self.page, fragment="#view=scenarios")
        self.assertIn("<h1>What kube-agents can do</h1>", app)
        self.assertNotIn("How reliable is each test?", app)
        self.assertIn('<nav class="subnav"><a href="cases.html#view=reliability">How reliable is each test</a><a href="cases.html#view=scenarios" class="on">What kube-agents can do</a><a href="cases.html#view=domains">Domain coverage</a></nav><div class="sec head"><h1>What kube-agents can do</h1>', app)
        self.assertIn("<li><b>Proven</b>: 90% or better over the scenario's repetitions in the last 7 days at the current build, at least 6 of them. 90% is the same bar that lets a scenario guard every pull request.</li>", app)
        self.assertIn("<li><b>Proving</b>: fewer than 6 repetitions at the current build in the window, or 70% to 90% over them.", app)
        self.assertIn("3 scenarios in 2 domains · <b>1</b> proven · <b>1</b> proving · <b>1</b> in development.", app)
        self.assertNotIn("No scenario reads Proven yet", app)
        self.assertIn('<div class="ctl">domain <button type="button" data-domain="all" class="on">all · 3</button><button type="button" data-domain="reliability" title="Checks whether workloads survive maintenance.">reliability · 1</button><button type="button" data-domain="cost" title="Finds idle resources you are paying for.">cost · 2</button></div>', app)
        # domains.yaml order (reliability before cost), the meaning as the lede, one summary line each.
        self.assertLess(app.find('id="domain-reliability"'), app.find('id="domain-cost"'))
        self.assertIn('<div class="sec" id="domain-reliability"><h2>reliability</h2><div class="lede">Checks whether workloads survive maintenance.</div><div class="dsum">1 scenario · 0 proven · weakest Drains a node (14/14) · median task time 10 s</div>', app)
        self.assertIn('<div class="dsum">2 scenarios · 1 proven · weakest Answers with a &lt;script&gt;alert(1)&lt;/script&gt; twist (2/3) · median task time 40 s</div>', app)
        self.assertNotIn('id="domain-upgrades"', app, "a domain with no case has no section")
        # The proven card, folded: badge, pill, title and times in the summary; the rest behind it.
        self.assertIn('<details class="card" id="scenario-proven-case" data-tv="scenario:proven-case"><summary><div class="hd"><span class="lvl proven">Proven</span><span class="st blocking" data-tip="blocking">guards every pull request</span></div><h3>Finds the idle pool</h3>', app)
        self.assertIn("in development. <span class=\"mut\">Click a card for the situation, what a good answer does, its record and its transcript.</span></p>", app)
        self.assertIn('<span class="tms"><span data-tip="until the agent\'s first chat message comes back: median of 7 repetitions, p95 13 s">first reply <b>10 s</b></span> · <span data-tip="the whole run, from the request to the final report, delegations included: median of 21 repetitions">task finished <b>2 min 20 s</b></span></span><span class="more"><span class="open">details ▾</span><span class="close">hide ▴</span></span></div></summary>', app)
        self.assertIn('<p><span class="lbl">The situation</span>Which node pool in seeded-b is idle?</p><p><span class="lbl">What a good answer does</span>The reply names the cluster. It cites a live read.</p>', app)
        self.assertIn('<div class="rec"><span class="lbl">Record</span><span data-tip="repetitions of the nightly eval at the current build, Sep 2 to Tue 1:00 AM ET; Proven needs 6 of them at 90% or better">21 of 21 nightly repetitions passed in the last 7 days</span></div>', app)
        self.assertIn('<a href="https://oss.gprow.dev/view/gs/kube-agents-prow/logs/ci-kube-agents-eval-nightly/3000000000000000008/artifacts/eval_proven-case_rep1.log">newest passing transcript</a><a href="cases.html#proven-case">history</a><a href="trend.html#cases=proven-case">trend</a>', app)
        self.assertNotIn('data-tv="scenario:proven-case" open>', app, "cards start folded")
        # The proving card: a short window, a missing field, hostile text escaped, no passing run.
        self.assertIn('<span class="lvl proving">Proving</span><span class="st nightly_only" data-tip="nightly only">nightly</span></div><h3>Answers with a &lt;script&gt;alert(1)&lt;/script&gt; twist</h3>', app)
        self.assertIn('>2 of 3 nightly repetitions passed in the last 7 days · 3 more needed before it can read Proven</span></div>', app)
        self.assertIn('<span class="lbl">What a good answer does</span><span class="mut">not written in the task yet</span></p>', app)
        self.assertIn('<span class="mut">no passing run on record</span><a href="cases.html#proving-case">history</a>', app)
        self.assertNotIn("<img src=x", app)
        self.assertNotIn("<script>alert", app)
        # The demoted card: in development by status, expected_fail named, no first reply recorded.
        self.assertIn('<span class="lvl in_development">In development</span><span class="st demoted" data-tip="demoted from the blocking roster 2026-09-02; the nightly still runs it">in development</span></div><h3>Drains a node</h3>', app)
        self.assertIn('14 of 14 nightly repetitions passed in the last 7 days · marked expected_fail: a known gap, not yet closed</span></div>', app)
        self.assertIn('<span class="tms"><span>first reply <span class="hint" data-tip="none of these repetitions recorded a first-reply time">not recorded</span></span> · <span data-tip="the whole run, from the request to the final report, delegations included: median of 14 repetitions">task finished <b>10 s</b></span></span><span class="more">', app)
        # The glossary folds away under the counts and chips; proven cards sort first; the historical case is counted, not shown.
        self.assertIn('<details class="gloss" data-tv="gloss"><summary>How to read the cards</summary><ul>', app)
        self.assertLess(app.find('data-domain="all"'), app.find('<details class="gloss"'))
        self.assertLess(app.find('id="scenario-proven-case"'), app.find('id="scenario-proving-case"'))
        self.assertNotIn("historical-case", app.split('<div class="foot block">')[0])
        self.assertIn("1 historical case with no task on this checkout is not shown.", app)
        self.assertIn('What kube-agents can do: <a href="cases.html#view=scenarios">scenarios</a>', app)

    def test_view_switch_domain_filter_and_empty_checkout(self):
        table = dom_text(self.page)
        self.assertIn("<h1>How reliable is each test?</h1>", table, "the table is the page's default view")
        self.assertIn('<nav class="subnav"><a href="cases.html#view=reliability" class="on">How reliable is each test</a><a href="cases.html#view=scenarios">What kube-agents can do</a><a href="cases.html#view=domains">Domain coverage</a></nav><div class="sec head"><h1>How reliable is each test?</h1>', table)
        self.assertNotIn('<details class="card"', table)
        self.assertIn("<h1>How reliable is each test?</h1>", dom_text(self.page, fragment="#view=nonesuch"), "an unknown view is the table")
        titled = dom_html(self.page, fragment="#view=scenarios")
        self.assertIn("<title>kube-agents · what it can do</title>", titled)
        app = dom_text(self.page, fragment="#view=scenarios&domain=cost")
        self.assertIn('data-domain="cost" class="on"', app, "domain= filters to the one section")
        self.assertIn('id="domain-cost"', app)
        self.assertNotIn('id="domain-reliability"', app)
        self.assertIn("3 scenarios in 2 domains", app, "the totals stay the page's")
        app = dom_text(self.page, fragment="#view=scenarios&domain=nonesuch")
        self.assertIn('id="domain-reliability"', app, "an unknown domain shows every section")
        self.assertIn('data-domain="all" class="on"', app, "and only the all chip is active")
        # A chip writes the URL and nothing else: after clicking `cost` the
        # fragment carries domain=cost and one section shows; a later
        # navigation to the unscoped view shows every section again.
        html = dom_html(chip_navigation_page(self.page, "cost"), fragment="#view=scenarios")
        self.assertIn('data-after-chip="#view=scenarios&amp;domain=cost|1|cost"', html, "the fragment, one section, and only the cost chip active")
        after = html[html.find('<div id="app">'):]
        self.assertIn('id="domain-reliability"', after, "the chip's choice did not outlive the navigation")
        self.assertIn('id="domain-cost"', after)
        self.assertIn('data-domain="all" class="on"', after)
        bare = dom_text(self.bare / "cases.html", fragment="#view=scenarios")
        self.assertIn('task finished <b>2 min 20 s</b></span> · <span class="hint" data-tip="from the last recorded night, Tue 12:00 AM ET: no repetition in the current window carries timing yet">older night</span></span><span class="more">', bare)
        self.assertNotIn("more needed before it can read Proven · marked expected_fail", bare, "a known gap is not told it can read Proven")
        self.assertIn("no nightly repetition at the current build in the last 7 days · marked expected_fail: a known gap, not yet closed", bare)
        self.assertIn("no nightly repetition at the current build in the last 7 days · 6 more needed before it can read Proven", bare)
        self.assertNotIn("No scenario reads Proven yet", bare, "no record at all: nothing to date the sentence by")
        empty = dom_text(self.empty / "cases.html", fragment="#view=scenarios")
        self.assertIn("<h1>What kube-agents can do</h1>", empty)
        self.assertIn("No scenario to show: the checkout this view was rendered from has no <code>bench/tasks</code> for the", empty)
        self.assertNotIn('<details class="card"', empty)
        # The other pages carry the footer link and nothing else of the view.
        index = dom_text(self.out / "index.html")
        self.assertIn('What kube-agents can do: <a href="cases.html#view=scenarios">scenarios</a>', index)
        self.assertNotIn('class="scn"', index)


def scorecard_doc():
    """understudies.py's scorecard: a covered domain with a ready understudy,
    an uncovered one past its exception with none ready, and one whose
    store and issues were not read."""
    def study(case, passed, graded, state, held_out=False):
        return {"case": case, "passed": passed, "graded": graded, "nights": 7, "rate": passed / graded, "meets_bar": passed / graded >= 0.9 and graded >= 20,
                "held_out": held_out, "store": {"state": state, "runs": graded, "passes": passed}}
    return {"schema_version": 1, "generated_at": "2026-09-08T14:00:00Z", "bar": {"rate": 0.9, "min_runs": 20, "nights": 14},
            "store_read": True, "nightly_red_read": True, "domains": [
                {"slug": "cost", "name": "Cost", "owner": "alice", "backup": "bob", "seats": ["proven-case"], "uncovered_since": None, "days_uncovered": None,
                 "allowlist_issue": None, "held_out": None, "expired_days": None, "nightly_red": {"open": 2, "oldest_days": 5},
                 "understudies": [study("proving-case", 21, 21, "would-admit")], "candidates": 1, "understudy_ready": True},
                {"slug": "reliability", "name": "Reliability", "owner": "<b>carol</b>", "backup": None, "seats": [], "uncovered_since": "2026-08-30", "days_uncovered": 9,
                 "allowlist_issue": 3120, "held_out": "demoted-case", "expired_days": 2, "nightly_red": {"open": 0, "oldest_days": None},
                 "understudies": [study("demoted-case", 18, 21, "collecting", held_out=True), study("historical-case", 3, 3, "none")], "candidates": 2, "understudy_ready": False},
                {"slug": "upgrades", "name": "Upgrades", "owner": None, "backup": None, "seats": [], "uncovered_since": None, "days_uncovered": None,
                 "allowlist_issue": None, "held_out": None, "expired_days": None, "nightly_red": None, "understudies": [], "candidates": 0, "understudy_ready": None},
            ]}


@unittest.skipUnless(chrome(), "headless Chrome not found")
class DomainsPageTest(unittest.TestCase):
    """The Cases page's domain view (#3968 6d) from understudies.py's scorecard."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(cls.tmp.name)
        scenario_checkout(root)
        (root / "scorecard.json").write_text(json.dumps(scorecard_doc()))
        with unittest.mock.patch.object(render, "recent_merges", return_value=MERGES):
            cls.out = render_to(root, scenario_data(), health=health_doc("GREEN"), extra_args=["--scorecard", str(root / "scorecard.json")])
            cls.bare = render_to(root / "bare", scenario_data(), health=health_doc("GREEN"), extra_args=["--repo-root", str(root)])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_brief_carries_the_scorecard_only_when_given(self):
        self.assertEqual(json.loads((self.out / "brief.json").read_text())["scorecard"], scorecard_doc())
        self.assertIsNone(json.loads((self.bare / "brief.json").read_text())["scorecard"])

    def test_one_row_per_domain(self):
        app = dom_text(self.out / "cases.html", fragment="#view=domains")
        self.assertIn('<a href="cases.html#view=domains" class="on">Domain coverage</a></nav><div class="sec head"><h1>Domain coverage</h1>', app)
        self.assertIn("<b>1</b> of 3 domains have a presubmit seat · <b>1</b> have an understudy ready.", app)
        self.assertIn('<tr><td class="nm">cost</td><td>@alice <span class="mut">backup @bob</span></td><td><span class="pill p-pass">yes</span> <span class="mut"><a href="cases.html#proven-case">proven-case</a></span></td><td class="num">—</td><td class="num">2 <span class="mut">oldest 5 days</span></td><td><span class="pill p-pass">yes</span></td><td><div><a href="cases.html#proving-case">proving-case</a> <span class="mut hint"', app)
        self.assertIn(">21/21 over 7 nights · store would-admit, 21/21</span></div>", app)
        self.assertIn('<td class="num">9 days · <a href="https://github.com/gke-labs/kube-agents/issues/3120">#3120</a> <span class="pill p-fail">exception expired 2 days ago</span></td><td class="num">0</td><td><span class="pill p-partial">no</span></td>', app)
        self.assertIn("held out: demoted-case", app)
        self.assertIn(">3/3 over 7 nights · no store record at the current key</span></div>", app, "a read store with no record at the key says so in words")
        # Hover notes: marked as such, and inside a table the stylesheet's tooltip rule reaches.
        self.assertIn('<span class="mut hint" data-tip="nightly record over the last 14 nights; the bar is 90% over at least 20 graded runs, met">21/21 over 7 nights', app)
        self.assertIn('<span class="mut hint" data-tip="still runs on the presubmit as a held-out seat', app)
        self.assertIn('<table class="rel domains">', app)
        css = render.PAGE_TEMPLATE.read_text()
        self.assertIn("table.domains [data-tip]:hover::after", css)
        self.assertIn("table.rel.domains { overflow:visible; }", css, "the table's rounded clip would cut a note off")
        self.assertIn("@&lt;b&gt;carol&lt;/b&gt;", app, "an owner is escaped")
        self.assertIn('<td class="nm">upgrades</td><td><span class="mut">none on record</span></td>', app)
        self.assertIn('<td class="num"><span class="mut">start not recorded</span></td><td class="num"><span class="mut">not read</span></td><td><span class="mut">store not read</span></td><td><span class="mut">none on the nightly matrix</span></td>', app)
        self.assertIn("<title>kube-agents · domain coverage</title>", dom_html(self.out / "cases.html", fragment="#view=domains"))

    def test_without_a_scorecard_the_view_says_so(self):
        app = dom_text(self.bare / "cases.html", fragment="#view=domains")
        self.assertIn("<h1>Domain coverage</h1>", app)
        self.assertIn("The scorecard was not computed for this refresh", app)
        self.assertNotIn("<table", app.split("<h1>Domain coverage</h1>")[1].split('<div class="foot">')[0])


if __name__ == "__main__":
    unittest.main()
