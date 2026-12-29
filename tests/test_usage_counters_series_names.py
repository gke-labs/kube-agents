"""The series the usage counters poller reads are the ones the five listeners export.

The operator sums the credential broker's tool-invocation counter over its
success and error outcomes (the commands it ran and the requests it rejected or
failed on before running), and the same counter over blocked, busy and abandoned
into toolExecutionsBlockedTotal, and the event watcher's injected-event counter, and
reads process_start_time_seconds from all four, and counts the watcher's per-cluster
up gauge into the two cluster gauges, and sums the broker's version-control
counter under one verb and status into remediationsProposedTotal, and its
proposal readings (the gauges the readings sweep sets, vcs_readings.py) into the
proposal fields of status.usage, and the chat plugin's inbound-message
counter over its platform label into chatMessagesInboundTotal, and into sessionsTotal the watcher's
triage-sessions counter, the chat plugin's sessions counter and the A2A gateway's, and the chat
plugin's proposals ledger gauge, by origin, into the nine proposalsFrom fields, and LiteLLM's
token and spend families into the three inference totals. Each series name, the status label
key the broker writes and the operator filters on, and each counted outcome
value is a constant on the producer's side and a second copy on the operator's,
and a rename on either side would freeze a status counter silently: the scrape
would still succeed, fold nothing, and read the sample as a fall. Nothing else
holds the copies in step, so this does.

Run: python3 -m unittest discover -s tests -p 'test_usage_counters_series_names.py' -v
"""

import pathlib
import re
import sys
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "agents" / "platform" / "scripts"))
_SCRAPE_GO = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "usage_counters_scrape.go"
_DISPATCHER_GO = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "usage_kanban_dispatcher.go"
_WATCHER_METRICS_GO = _REPO_ROOT / "k8s-operator" / "cmd" / "k8s-event-watcher" / "metrics.go"
_WATCHER_GO = _REPO_ROOT / "k8s-operator" / "cmd" / "k8s-event-watcher" / "watcher.go"
_CLUSTERPROFILES_DISCOVER_GO = _REPO_ROOT / "k8s-operator" / "internal" / "clusterprofiles" / "discover.go"
_BROKER_PY = _REPO_ROOT / "agents" / "platform" / "scripts" / "credential_proxy.py"
_READINGS_PY = _REPO_ROOT / "agents" / "platform" / "scripts" / "vcs_readings.py"
_BUDGET_PY = _REPO_ROOT / "agents" / "platform" / "scripts" / "forge_budget.py"
_PACE_GO = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "usage_forge_pace.go"
_CHAT_METRICS_PY = _REPO_ROOT / "agents" / "chat" / "defaults" / "plugins" / "chat_metrics" / "metrics.py"
_MANIFESTS_GO = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_manifests.go"
_A2A_METRICS_GO = _REPO_ROOT / "a2a" / "gateway" / "metrics.go"
_CURATOR_METRICS_GO = _REPO_ROOT / "a2a" / "memory" / "metrics.go"
_A2A_LIB_PAYLOAD_GO = _REPO_ROOT / "a2a" / "lib" / "payload.go"
_COMMON_TYPES_GO = _REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "common_types.go"
_FEEDBACK_SUMMARY_PY = _REPO_ROOT / "agents" / "platform" / "scripts" / "feedback_summary.py"


def _go_const(path, name):
    # A bare constant or a typed one (`StateFailed TaskState = "failed"`).
    match = re.search(rf'^\s*(?:const\s+)?{name}(?:\s+\w+)?\s*=\s*"([^"]+)"', path.read_text(), re.M)
    assert match, f"{name} not found in {path}"
    return match.group(1)


def _py_const(name, path=None):
    source = (path or _BROKER_PY)
    match = re.search(rf'^{name}\s*=\s*"([^"]+)"', source.read_text(), re.M)
    assert match, f"{name} not found in {source}"
    return match.group(1)


def _go_words(path, body):
    """The strings of a Go composite literal's keys or elements: a quoted
    literal as written, an identifier resolved to the constant it names."""
    words = []
    for quoted, name in re.findall(r'"([^"]+)"|\b([A-Za-z_]\w*)\b(?=\s*(?:[:,}\n]|$))', body):
        if quoted:
            words.append(quoted)
        elif name not in ("true", "false"):
            words.append(_go_const(path, name))
    return words


def _go_set(path, name):
    """The keys of a map[string]bool literal named name in path."""
    match = re.search(rf"{name}\s*=\s*map\[string\]bool\{{([^}}]*)\}}", path.read_text())
    assert match, f"{name} not found in {path}"
    return set(_go_words(path, match.group(1)))


def _watcher_family(field):
    """The Name the watcher registers for the CounterVec stored in field."""
    match = re.search(rf'{field}:\s*prometheus\.NewCounterVec\(prometheus\.CounterOpts\{{\s*Name:\s*"([^"]+)"', _WATCHER_METRICS_GO.read_text())
    assert match, f"{field} has no Name in {_WATCHER_METRICS_GO}"
    return match.group(1)


def _watcher_gauge_family(field):
    """The Name the watcher registers for the GaugeVec stored in field."""
    match = re.search(rf'{field}:\s*prometheus\.NewGaugeVec\(prometheus\.GaugeOpts\{{\s*Name:\s*"([^"]+)"', _WATCHER_METRICS_GO.read_text())
    assert match, f"{field} has no Name in {_WATCHER_METRICS_GO}"
    return match.group(1)


def _py_tuple(name, path, key=None):
    """The quoted strings of a module-level tuple, or of one key's tuple inside a mapping."""
    source = path.read_text()
    if key is None:
        match = re.search(rf'^{name}\b[^=\n]*=\s*\((.*?)\)', source, re.M | re.S)
    else:
        match = re.search(rf'^{name}\b.*?"{key}":\s*\((.*?)\)', source, re.M | re.S)
    assert match, f"{name} not found in {path}"
    return re.findall(r'"([^"]+)"', match.group(1))


class UsageCountersSeriesNamesTest(unittest.TestCase):
    def test_the_litellm_families_the_poller_sums_are_the_scripts(self):
        """LiteLLM is not this repository's code, so neither side can be checked against
        its producer; the workstation summary reads the same families live, and the two
        readers must agree on the suffixed name and its bare sibling, in that order."""
        for go_total, go_bare, key, mapping in (
            ("litellmInputSeries", "litellmInputBareSeries", "in", "TOKEN_FAMILIES"),
            ("litellmOutputSeries", "litellmOutputBareSeries", "out", "TOKEN_FAMILIES"),
            ("litellmSpendSeries", "litellmSpendBareSeries", None, "SPEND_FAMILIES"),
        ):
            with self.subTest(family=go_total):
                families = _py_tuple(mapping, _FEEDBACK_SUMMARY_PY, key)
                self.assertEqual(families[:2], [_go_const(_SCRAPE_GO, go_total), _go_const(_SCRAPE_GO, go_bare)])
                self.assertTrue(families[0].endswith("_total"))
                self.assertEqual(families[0], families[1] + "_total")

    def test_the_brokers_forge_series_are_the_ones_the_poller_reads_into_forge_connected(self):
        for py, go in (
            ("VCS_FORGE_CONNECTED_METRIC", "vcsForgeConnectedSeries"),
            ("VCS_FORGE_REPOSITORIES_METRIC", "vcsForgeRepositoriesSeries"),
            ("VCS_FORGE_CHECKED_AGE_METRIC", "vcsForgeCheckedAgeSeries"),
        ):
            with self.subTest(series=go):
                self.assertEqual(_py_const(py, _READINGS_PY), _go_const(_SCRAPE_GO, go))
        self.assertEqual(_py_const("VCS_PROVIDER_LABEL"), _go_const(_SCRAPE_GO, "vcsProviderLabel"))
        self.assertEqual(_py_const("VCS_READINGS_STATE_LABEL"), _go_const(_SCRAPE_GO, "vcsReadingsStateLabel"))
        connected = re.search(r"^VCS_FORGE_CONNECTED\s*=\s*(\d+)$", _BROKER_PY.read_text(), re.M)
        operator = re.search(r"^\s*vcsForgeConnectedValue\s*=\s*(\d+)$", _SCRAPE_GO.read_text(), re.M)
        self.assertIsNotNone(connected, "VCS_FORGE_CONNECTED not found")
        self.assertIsNotNone(operator, "vcsForgeConnectedValue not found")
        self.assertEqual(connected.group(1), operator.group(1))

    def test_the_brokers_pace_series_are_the_ones_the_poller_reads_into_the_pace_conditions(self):
        """A rename on either side would leave a paced forge with no condition, or
        one that never clears, with every suite green."""
        for py, go in (
            ("VCS_FORGE_PACE_WATCHED_METRIC", "vcsForgePaceWatchedSeries"),
            ("VCS_FORGE_PACE_CALLS_METRIC", "vcsForgePaceCallsSeries"),
            ("VCS_FORGE_PACE_REPOSITORIES_METRIC", "vcsForgePaceRepositoriesSeries"),
            ("VCS_FORGE_PACE_NEEDED_METRIC", "vcsForgePaceNeededSeries"),
            ("VCS_FORGE_PACE_REFUSALS_METRIC", "vcsForgePaceRefusalsSeries"),
            ("VCS_FORGE_PACE_WARNING_METRIC", "vcsForgePaceWarningSeries"),
            ("VCS_PACE_SOURCE_LABEL", "vcsPaceSourceLabel"),
            ("VCS_PACE_WARNING_LABEL", "vcsPaceWarningLabel"),
        ):
            with self.subTest(series=go):
                self.assertEqual(_py_const(py), _go_const(_SCRAPE_GO, go))
        for py, go in (
            ("PACE_SOURCE_DEFAULT", "vcsPaceSourceDefault"),
            ("PACE_SOURCE_CONFIGURED", "vcsPaceSourceConfigured"),
            ("PACE_BEHIND", "vcsPaceWarningBehind"),
            ("PACE_REFUSED", "vcsPaceWarningRefused"),
        ):
            with self.subTest(value=go):
                self.assertEqual(_py_const(py, _BUDGET_PY), _go_const(_SCRAPE_GO, go))
        self.assertEqual(_py_const("CALLS_PER_HOUR_ENV", _BUDGET_PY), _go_const(_PACE_GO, "forgePaceEnv"))
        # The operator takes an absent warning as over only once the broker has
        # watched the window its warnings look back over.
        window = re.search(r"^PACE_WINDOW_SECONDS\s*=\s*(\d+)\.0$", _BUDGET_PY.read_text(), re.M)
        watch = re.search(r"^\s*forgePaceWatchSeconds\s*=\s*(\d+)$", _PACE_GO.read_text(), re.M)
        self.assertIsNotNone(window, "PACE_WINDOW_SECONDS not found")
        self.assertIsNotNone(watch, "forgePaceWatchSeconds not found")
        self.assertEqual(window.group(1), watch.group(1))

    def test_the_provider_the_operator_says_keeps_a_quota_per_owner_is_the_one_whose_forge_does(self):
        # The pace message says "one repository owner" for the provider whose
        # forge scopes its quota (`Forge.quota_scope`) under the base class's.
        scoped = sorted(
            path.parent.name
            for path in (_BUDGET_PY.parent / "providers").glob("*/forge.py")
            if re.search(r"^    def quota_scope\(", path.read_text(), re.M)
        )
        self.assertEqual([_go_const(_PACE_GO, "forgePaceOwnerQuotaProvider")], scoped)

    def test_the_brokers_connection_states_are_the_ones_the_poller_reads_worst_first(self):
        # The order is the severity: the operator's reason is the first state
        # with a repository in it, as the broker's own order has it.
        body = re.search(r"^CONNECTION_STATES\s*=\s*\(([^)]*)\)", _READINGS_PY.read_text(), re.M | re.S)
        self.assertIsNotNone(body, "CONNECTION_STATES not found")
        broker = [_py_const(name, _READINGS_PY) for name in re.findall(r"\bCONNECTION_[A-Z_]+\b", body.group(1))]
        literal = re.search(r"vcsConnectionStates\s*=\s*\[\]string\{([^}]*)\}", _SCRAPE_GO.read_text())
        self.assertIsNotNone(literal, "vcsConnectionStates not found")
        self.assertEqual(broker, _go_words(_SCRAPE_GO, literal.group(1)))
        self.assertEqual(len(broker), len(set(broker)))

    def test_the_brokers_vcs_counter_is_the_one_the_poller_sums_for_proposals(self):
        self.assertEqual(_py_const("VCS_REQUESTS_METRIC"), _go_const(_SCRAPE_GO, "vcsRequestsSeries"))
        self.assertEqual(_py_const("VCS_VERB_LABEL"), _go_const(_SCRAPE_GO, "vcsVerbLabel"))
        self.assertEqual(_py_const("TOOL_STATUS_SUCCESS"), _go_const(_SCRAPE_GO, "vcsStatusSuccess"))
        verb = _go_const(_SCRAPE_GO, "vcsProposalCreateVerb")
        vcs_broker = (_REPO_ROOT / "agents" / "platform" / "scripts" / "vcs_broker.py").read_text()
        match = re.search(r"^VCS_VERBS = frozenset\(\s*\{(.*?)\}\s*\)", vcs_broker, re.M | re.S)
        self.assertIsNotNone(match, "VCS_VERBS not found")
        self.assertIn(verb, set(re.findall(r'"([^"]+)"', match.group(1))))

    def test_every_reading_series_the_poller_reads_is_the_brokers(self):
        for python, go in (
            ("VCS_PROPOSALS_METRIC", "vcsProposalsSeries"),
            ("VCS_PROPOSALS_CLOSED_BY_METRIC", "vcsProposalsClosedBySeries"),
            ("VCS_PROPOSAL_TOUCHES_METRIC", "vcsTouchesSeries"),
            ("VCS_PROPOSAL_TOUCHES_PER_PROPOSAL_METRIC", "vcsTouchesPerProposalSeries"),
            ("VCS_PROPOSALS_IGNORED_METRIC", "vcsProposalsIgnoredSeries"),
            ("VCS_STOCKOUT_PROPOSALS_METRIC", "vcsStockoutProposalsSeries"),
            ("VCS_READINGS_AGE_METRIC", "vcsReadingsAgeSeries"),
        ):
            with self.subTest(series=python):
                self.assertEqual(_py_const(python, _READINGS_PY), _go_const(_SCRAPE_GO, go))

    def test_the_reading_labels_the_poller_filters_on_are_the_brokers(self):
        """The fold selects samples by label key and value; a rename on either
        side would drop a field from the readings with every suite green."""
        for python, path, go in (
            ("VCS_READINGS_STATE_LABEL", _BROKER_PY, "vcsReadingsStateLabel"),
            ("VCS_READINGS_ACTOR_LABEL", _BROKER_PY, "vcsReadingsActorLabel"),
            ("VCS_READINGS_OUTCOME_LABEL", _BROKER_PY, "vcsReadingsOutcomeLabel"),
            ("VCS_READINGS_LE_LABEL", _BROKER_PY, "vcsReadingsLeLabel"),
            ("VCS_READINGS_READING_LABEL", _BROKER_PY, "vcsReadingsReadingLabel"),
            ("STATE_OPEN", _READINGS_PY, "vcsStateOpen"),
            ("STATE_MERGED", _READINGS_PY, "vcsStateMerged"),
            ("STATE_CLOSED", _READINGS_PY, "vcsStateClosed"),
            ("ACTOR_HUMAN", _READINGS_PY, "vcsActorHuman"),
            ("ACTOR_BOT", _READINGS_PY, "vcsActorBot"),
            ("STATE_MERGED", _READINGS_PY, "vcsOutcomeMerged"),
            ("READING_OUTCOMES", _READINGS_PY, "usageReadingOutcomes"),
            ("READING_DETAILS", _READINGS_PY, "usageReadingDetails"),
        ):
            with self.subTest(label=go):
                self.assertEqual(_py_const(python, path), _go_const(_SCRAPE_GO, go))

    def test_the_a2a_gateways_inbound_counter_is_the_chat_counters_other_family(self):
        """On a next-mode install the A2A gateway counts the chat messages it accepts;
        the poller folds that family into chatMessagesInboundTotal beside the plugin's,
        and the platforms the two share are spelled the same."""
        name = "_".join(_go_const(_A2A_METRICS_GO, c) for c in ("metricsNamespace", "metricsSubsystem", "messagesInboundName"))
        self.assertEqual(name, _go_const(_SCRAPE_GO, "a2aMessagesInboundSeries"))
        self.assertEqual("platform", _go_const(_A2A_METRICS_GO, "labelPlatform"))
        helpers = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "manifest_helpers.go"
        for gateway_const, operator_const in (("platformGoogleChat", "interfaceGoogleChat"), ("platformSlack", "interfaceSlack")):
            self.assertEqual(_go_const(_A2A_METRICS_GO, gateway_const), _go_const(helpers, operator_const))

    def test_the_sessions_families_are_the_ones_the_poller_sums(self):
        """sessionsTotal is read from three families: the watcher's triage sessions
        (opened and delivered, not its create attempts), the chat plugin's sessions
        counter on its listener, and the A2A gateway's on a next-mode install."""
        self.assertEqual(_watcher_family("triageSessions"), _go_const(_SCRAPE_GO, "triageSessionsSeries"))
        self.assertNotEqual(_watcher_family("sessionCreates"), _go_const(_SCRAPE_GO, "triageSessionsSeries"))
        self.assertEqual(_py_const("CHAT_SESSIONS_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "chatSessionsSeries"))
        name = "_".join(_go_const(_A2A_METRICS_GO, c) for c in ("metricsNamespace", "metricsSubsystem", "sessionsName"))
        self.assertEqual(name, _go_const(_SCRAPE_GO, "a2aSessionsSeries"))

    def test_the_a2a_gateways_people_gauge_keeps_its_name_and_window_labels(self):
        """The gateway's people-seen gauge and its window label values, and the operator's names for them."""
        name = "_".join(_go_const(_A2A_METRICS_GO, c) for c in ("metricsNamespace", "metricsSubsystem", "peopleSeenName"))
        self.assertEqual(name, "kubeagents_a2a_gateway_people_seen")
        self.assertEqual(name, _go_const(_SCRAPE_GO, "a2aPeopleSeenSeries"))
        self.assertEqual(_go_const(_A2A_METRICS_GO, "labelWindow"), "window")
        self.assertEqual(_go_const(_A2A_METRICS_GO, "labelWindow"), _go_const(_SCRAPE_GO, "a2aPeopleWindowLabel"))
        self.assertEqual(_go_const(_A2A_METRICS_GO, "peopleWindowShortLabel"), "7d")
        self.assertEqual(_go_const(_A2A_METRICS_GO, "peopleWindowShortLabel"), _go_const(_SCRAPE_GO, "a2aPeopleWindowShort"))
        self.assertEqual(_go_const(_A2A_METRICS_GO, "peopleWindowLongLabel"), "30d")
        self.assertEqual(_go_const(_A2A_METRICS_GO, "peopleWindowLongLabel"), _go_const(_SCRAPE_GO, "a2aPeopleWindowLong"))

    def test_the_a2a_gateways_slack_connected_gauge_keeps_its_name(self):
        """The gateway's Slack Socket Mode gauge and the operator's scrape constant agree."""
        name = "_".join(_go_const(_A2A_METRICS_GO, c) for c in ("metricsNamespace", "metricsSubsystem", "slackConnectedName"))
        self.assertEqual(name, "kubeagents_a2a_gateway_slack_connected")
        self.assertEqual(name, _go_const(_SCRAPE_GO, "a2aSlackConnectedSeries"))

    def test_the_chat_plugins_counter_is_the_one_the_poller_sums(self):
        plugin = _CHAT_METRICS_PY.read_text()
        self.assertEqual(_py_const("CHAT_INBOUND_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "chatInboundSeries"))
        self.assertEqual(_py_const("METRICS_PORT_ENV", _CHAT_METRICS_PY), _go_const(_MANIFESTS_GO, "chatMetricsPortEnv"))
        mapping = re.search(r"^HERMES_PLATFORM_LABELS = \{(.*?)\}", plugin, re.M | re.S).group(1)
        labels = set(re.findall(r':\s*"([a-z]+)"', mapping))
        # The chat platforms are the operator's own interface names (its
        # activeInterfaces vocabulary); `api` is Hermes' api_server, which the
        # operator has no name for.
        helpers = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "manifest_helpers.go"
        self.assertEqual({_go_const(helpers, "interfaceGoogleChat"), _go_const(helpers, "interfaceSlack"), _go_const(helpers, "interfaceTeams"), "api"}, labels)

    def test_the_chat_plugins_proposals_ledger_family_and_origins_are_the_ones_the_poller_reads(self):
        """The origins reading selects the ledger gauge's samples by origin; a rename of
        the family, the label or one origin on either side would leave the reading
        absent with every suite green."""
        self.assertEqual(_py_const("PROPOSALS_OPENED_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "proposalsOpenedSeries"))
        self.assertEqual(_py_const("ORIGIN_LABEL", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "proposalsOriginLabel"))
        match = re.search(r"^ORIGINS = \(([^)]*)\)", _CHAT_METRICS_PY.read_text(), re.M)
        self.assertIsNotNone(match, "ORIGINS not found")
        plugin = re.findall(r'"([a-z]+)"', match.group(1))
        operator = re.findall(r'^\s*proposalOrigin[A-Z]\w*\s*=\s*"([a-z]+)"', _SCRAPE_GO.read_text(), re.M)
        self.assertEqual(plugin, operator)
        self.assertEqual(len(plugin), 9)

    def test_the_chat_plugins_proposals_read_age_family_is_the_one_the_poller_reads(self):
        """The origins reading is present only beside a fresh ledger read age; a rename
        of the family on either side would leave the reading absent for good."""
        self.assertEqual(_py_const("PROPOSALS_READ_AGE_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "proposalsOpenedReadAgeSeries"))

    def test_the_usage_summarys_origin_fields_are_the_crds_json_tags(self):
        """The summary reads the nine fields by their json names; a renamed tag would leave
        that origin unprinted with every suite green. The gateway's copy is pinned to the
        script's in test_feedback_summary.py."""
        crd = re.findall(r'json:"(proposalsFrom\w+),omitempty"', _COMMON_TYPES_GO.read_text())
        match = re.search(r"^USAGE_ORIGIN_FIELDS[^=]*= \(([^)]*)\)", _FEEDBACK_SUMMARY_PY.read_text(), re.M)
        self.assertIsNotNone(match, "USAGE_ORIGIN_FIELDS not found")
        self.assertEqual(re.findall(r'"(\w+)"', match.group(1)), crd)
        self.assertEqual(len(crd), 9)

    def test_the_usage_summarys_stockout_fields_are_the_crds_json_tags(self):
        """The summary reads the four stockout fields by their json names; a renamed tag
        would leave stockoutProposals unprinted with every suite green. The gateway's and
        web console's copies are pinned to the script's in test_feedback_summary.py and
        test_web_console_usage_parity.py."""
        crd = re.findall(r'json:"(stockoutProposals\w+),omitempty"', _COMMON_TYPES_GO.read_text())
        match = re.search(r"^USAGE_STOCKOUT_FIELDS[^=]*= \(([^)]*)\)", _FEEDBACK_SUMMARY_PY.read_text(), re.M)
        self.assertIsNotNone(match, "USAGE_STOCKOUT_FIELDS not found")
        self.assertEqual(re.findall(r'"(\w+)"', match.group(1)), crd)
        self.assertEqual(len(crd), 4)

    def test_the_watchers_cluster_gauge_is_the_one_the_poller_counts(self):
        self.assertEqual(_watcher_gauge_family("clusterUp"), _go_const(_SCRAPE_GO, "clusterUpSeries"))
        self.assertEqual(_watcher_gauge_family("clusterUp"), _py_const("AGENT_API_CLUSTER_UP_METRIC", _BROKER_PY))
        self.assertEqual(_watcher_family("clusterDiscoveryErrors"), _py_const("AGENT_API_DISCOVERY_ERRORS_METRIC", _BROKER_PY))
        match = re.search(
            r'clusterDiscoveryErrors:\s*prometheus\.NewCounterVec\(prometheus\.CounterOpts\{.*?\},\s*\[\]string\{([^}]*)\}\)',
            _WATCHER_METRICS_GO.read_text(),
            re.S,
        )
        assert match, f"clusterDiscoveryErrors has no label slice in {_WATCHER_METRICS_GO}"
        self.assertEqual(
            {_py_const("AGENT_API_METRIC_PROFILE_LABEL", _BROKER_PY)},
            set(_go_words(_WATCHER_METRICS_GO, match.group(1))),
        )
        self.assertEqual(
            _go_const(_CLUSTERPROFILES_DISCOVER_GO, "NoProfile"),
            _py_const("AGENT_API_METRIC_NO_PROFILE_VALUE", _BROKER_PY),
        )
        self.assertEqual(
            _go_const(_WATCHER_GO, "directProfile"),
            _py_const("AGENT_API_EVENT_WATCHER_DIRECT_PROFILE", _BROKER_PY),
        )

    def test_the_watchers_watch_set_ready_gauge_is_the_one_the_poller_reads(self):
        self.assertEqual(_go_const(_WATCHER_METRICS_GO, "watchSetReadyMetric"), _go_const(_SCRAPE_GO, "watchSetReadySeries"))
        self.assertEqual(_go_const(_WATCHER_METRICS_GO, "watchSetReadyMetric"), _py_const("AGENT_API_WATCH_SET_READY_METRIC", _BROKER_PY))
        self.assertEqual(_go_const(_MANIFESTS_GO, "eventWatcherMetricsPortEnv"), _py_const("AGENT_API_EVENT_WATCHER_METRICS_PORT_ENV", _BROKER_PY))
        go_port = int(re.search(r"^\s*eventWatcherMetricsPort\s+int32\s*=\s*(\d+)", _MANIFESTS_GO.read_text(), re.M).group(1))
        py_port = int(re.search(r"^AGENT_API_EVENT_WATCHER_DEFAULT_METRICS_PORT\s*=\s*(\d+)", _BROKER_PY.read_text(), re.M).group(1))
        self.assertEqual(go_port, py_port)

    def test_the_cluster_gauges_labels_are_the_ones_the_poller_reads_into_the_scope_condition(self):
        # The watcher's GaugeVec declares its label names in order; the poller reads
        # three of them by name for the ScopeUndeclared condition's cluster triples.
        match = re.search(r'clusterUp:\s*prometheus\.NewGaugeVec\(prometheus\.GaugeOpts\{.*?\},\s*\[\]string\{([^}]*)\}\)', _WATCHER_METRICS_GO.read_text(), re.S)
        assert match, f"clusterUp has no label slice in {_WATCHER_METRICS_GO}"
        labels = set(_go_words(_WATCHER_METRICS_GO, match.group(1)))
        self.assertEqual(
            {_go_const(_SCRAPE_GO, "clusterUpClusterLabel"), _go_const(_SCRAPE_GO, "clusterUpProjectLabel"), _go_const(_SCRAPE_GO, "clusterUpLocationLabel")},
            labels,
        )
        self.assertEqual(
            {_py_const("AGENT_API_METRIC_CLUSTER_LABEL", _BROKER_PY), _py_const("AGENT_API_METRIC_PROJECT_LABEL", _BROKER_PY), _py_const("AGENT_API_METRIC_LOCATION_LABEL", _BROKER_PY)},
            labels,
        )

    def test_the_brokers_counter_is_the_one_the_poller_sums(self):
        self.assertEqual(_py_const("TOOL_INVOCATIONS_METRIC"), _go_const(_SCRAPE_GO, "toolInvocationsSeries"))

    def test_the_watchers_injected_family_is_the_one_the_poller_sums(self):
        self.assertEqual(_watcher_family("eventsInjected"), _go_const(_SCRAPE_GO, "eventsInjectedSeries"))

    def test_every_listener_exports_the_start_time_gauge_the_poller_reads(self):
        name = _go_const(_SCRAPE_GO, "processStartTimeSeries")
        self.assertEqual(name, _py_const("PROCESS_START_TIME_METRIC"))
        self.assertEqual(name, _go_const(_WATCHER_METRICS_GO, "processStartTimeMetric"))
        self.assertEqual(name, _py_const("PROCESS_START_TIME_METRIC", _CHAT_METRICS_PY))
        self.assertEqual(name, _go_const(_A2A_METRICS_GO, "processStartTimeName"))
        self.assertEqual(name, _go_const(_CURATOR_METRICS_GO, "processStartTimeName"))

    def test_decision_memory_series_and_verdicts_are_closed(self):
        import credential_proxy as cp

        self.assertEqual(
            _py_const("DECISION_MEMORY_CHECKS_METRIC"),
            "kubeagents_credential_proxy_decision_memory_checks_total",
        )
        self.assertEqual(cp.DECISION_MEMORY_VERDICTS, frozenset({"allow", "warn", "block", "error"}))
        self.assertEqual(_go_const(_CURATOR_METRICS_GO, "metricsNamespace"), "kubeagents")
        self.assertEqual(_go_const(_CURATOR_METRICS_GO, "metricsSubsystem"), "curator")

    def test_the_counted_outcomes_are_the_brokers_success_and_error(self):
        counted = _go_set(_SCRAPE_GO, "toolInvocationsCountedStatuses")
        self.assertEqual({_py_const("TOOL_STATUS_SUCCESS"), _py_const("TOOL_STATUS_ERROR")}, counted)
        excluded = {_py_const(name) for name in ("TOOL_STATUS_BLOCKED", "TOOL_STATUS_BUSY", "TOOL_STATUS_ABANDONED")}
        self.assertFalse(counted & excluded)
        # The broker declares its whole vocabulary once; the summed and the
        # left-out statuses together must be exactly it, so a status the
        # broker adds and this test does not know fails here rather than
        # landing silently outside every status counter.
        match = re.search(r"^TOOL_STATUSES\s*=\s*frozenset\(\{([^}]*)\}\)", _BROKER_PY.read_text(), re.M)
        self.assertIsNotNone(match, "TOOL_STATUSES not found")
        vocabulary = {_py_const(name.strip()) for name in match.group(1).split(",") if name.strip()}
        self.assertEqual(vocabulary, counted | excluded)

    def test_the_brokers_failure_family_is_the_one_the_poller_sums_into_broker_failures(self):
        self.assertEqual(_py_const("BROKER_FAILURES_METRIC"), _go_const(_SCRAPE_GO, "brokerFailuresSeries"))

    def test_the_refused_outcomes_are_the_brokers_blocked_busy_and_abandoned(self):
        refused = _go_set(_SCRAPE_GO, "toolInvocationsRefusedStatuses")
        self.assertEqual(
            {_py_const("TOOL_STATUS_BLOCKED"), _py_const("TOOL_STATUS_BUSY"), _py_const("TOOL_STATUS_ABANDONED")},
            refused,
        )
        for excluded in ("TOOL_STATUS_SUCCESS", "TOOL_STATUS_ERROR"):
            self.assertNotIn(_py_const(excluded), refused)

    def test_the_two_status_sets_are_the_brokers_whole_vocabulary(self):
        """A status the broker adds and neither set names would land in neither counter."""
        sets = set()
        for name in ("toolInvocationsCountedStatuses", "toolInvocationsRefusedStatuses"):
            sets |= _go_set(_SCRAPE_GO, name)
        # Any module-level declaration shape: a bare name or an annotated one
        # (NAME: Final = ...), either quote style, so a constant written in a
        # shape this test did not foresee is still read rather than skipped.
        vocabulary = set(re.findall(r'^TOOL_STATUS_(?!LABEL\b)\w+(?:\s*:[^=\n]+)?\s*=\s*["\']([^"\']+)["\']', _BROKER_PY.read_text(), re.M))
        self.assertTrue(vocabulary, "no TOOL_STATUS_* constants found in the broker")
        self.assertEqual(vocabulary, sets)

    def test_the_chat_plugins_errored_family_and_the_a2a_terminals_are_the_errored_counters_families(self):
        self.assertEqual(_py_const("CHAT_TURNS_ERRORED_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "chatTurnsErroredSeries"))
        name = "_".join(_go_const(_A2A_METRICS_GO, c) for c in ("metricsNamespace", "metricsSubsystem", "taskTerminalsName"))
        self.assertEqual(name, _go_const(_SCRAPE_GO, "a2aTaskTerminalsSeries"))
        self.assertEqual(_go_const(_A2A_METRICS_GO, "labelState"), _go_const(_SCRAPE_GO, "a2aTerminalStateLabel"))

    def test_the_chat_plugins_negative_feedback_family_is_the_one_the_poller_sums_into_negative_feedback(self):
        self.assertEqual(_py_const("CHAT_FEEDBACK_NEGATIVE_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "chatFeedbackNegativeSeries"))

    def test_the_a2a_gateways_answer_ratings_are_the_feedback_counters_family(self):
        """On a next-mode install the A2A gateway's answer ratings feed both feedback
        counters, split on the rating label: down into negativeFeedbackTotal beside the
        plugin's family, up into positiveFeedbackTotal."""
        name = "_".join(_go_const(_A2A_METRICS_GO, c) for c in ("metricsNamespace", "metricsSubsystem", "answerFeedbackName"))
        self.assertEqual(name, _go_const(_SCRAPE_GO, "a2aAnswerFeedbackSeries"))
        self.assertEqual(_go_const(_A2A_METRICS_GO, "labelRating"), _go_const(_SCRAPE_GO, "a2aRatingLabel"))
        feedback_go = _REPO_ROOT / "a2a" / "gateway" / "feedback.go"
        self.assertEqual(_go_const(feedback_go, "FeedbackUp"), _go_const(_SCRAPE_GO, "a2aRatingUp"))
        self.assertEqual(_go_const(feedback_go, "FeedbackDown"), _go_const(_SCRAPE_GO, "a2aRatingDown"))

    def test_the_a2a_gateways_post_ratings_are_the_autonomous_feedback_counters_family(self):
        """The ratings of the posts the agent made on its own are a family of their own,
        split on the same rating label and values as the answer ratings: down into
        autonomousNegativeFeedbackTotal, up into autonomousPositiveFeedbackTotal."""
        name = "_".join(_go_const(_A2A_METRICS_GO, c) for c in ("metricsNamespace", "metricsSubsystem", "postFeedbackName"))
        self.assertEqual(name, _go_const(_SCRAPE_GO, "a2aPostFeedbackSeries"))
        self.assertNotEqual(name, _go_const(_SCRAPE_GO, "a2aAnswerFeedbackSeries"))

    def test_the_a2a_gateways_event_reports_counter_is_the_stockout_reports_counters_family(self):
        """The A2A gateway's settled event-reports counter feeds stockoutReportsPostedTotal
        (trigger=event-watcher/ccc-stockout, status=posted) and
        stockoutReportsStoredNoHomeTotal (trigger=event-watcher/ccc-stockout,
        status in local, stored_no_home); labels and values must match on both sides."""
        name = "_".join(_go_const(_A2A_METRICS_GO, c) for c in ("metricsNamespace", "metricsSubsystem", "eventReportsName"))
        self.assertEqual(name, "kubeagents_a2a_gateway_event_reports_total")
        self.assertEqual(name, _go_const(_SCRAPE_GO, "a2aEventReportsSeries"))
        self.assertEqual(_go_const(_A2A_METRICS_GO, "labelTrigger"), _go_const(_SCRAPE_GO, "a2aEventTriggerLabel"))
        self.assertEqual(_go_const(_A2A_METRICS_GO, "labelStatus"), _go_const(_SCRAPE_GO, "a2aEventStatusLabel"))
        self.assertEqual(_go_const(_A2A_METRICS_GO, "eventTriggerCCCStockout"), _go_const(_SCRAPE_GO, "a2aTriggerCCCStockout"))
        scheduled_go = _REPO_ROOT / "a2a" / "gateway" / "scheduled_reports.go"
        for gw_const, op_const in (
            ("scheduledPosted", "a2aEventStatusPosted"),
            ("scheduledLocal", "a2aEventStatusLocal"),
            ("scheduledStoredNoHome", "a2aEventStatusStoredNoHome"),
        ):
            with self.subTest(status=op_const):
                self.assertEqual(_go_const(scheduled_go, gw_const), _go_const(_SCRAPE_GO, op_const))
        triggers = re.search(r"metricsEventReportTriggers\s*=\s*\[\]string\{([^}]*)\}", _A2A_METRICS_GO.read_text())
        self.assertIsNotNone(triggers, "metricsEventReportTriggers not found")
        self.assertEqual(
            set(_go_words(_A2A_METRICS_GO, triggers.group(1))),
            {"event-watcher/ccc-stockout", "event-watcher/k8s-event", "drift-detector/gitops-drift"},
        )
        statuses = re.search(r"metricsEventReportStatuses\s*=\s*\[\]string\{([^}]*)\}", _A2A_METRICS_GO.read_text())
        self.assertIsNotNone(statuses, "metricsEventReportStatuses not found")
        status_tokens = set(_go_words(scheduled_go, statuses.group(1)))
        self.assertEqual(
            status_tokens,
            {"posted", "local", "stored_no_home", "post_failed", "post_unknown", "silent", "no_delivery"},
        )
        self.assertNotIn("posting", status_tokens)
        self.assertNotIn("scheduled_delivery", status_tokens)

    def test_the_errored_states_the_poller_filters_on_are_the_a2a_libs_failed_and_rejected(self):
        """The state values are the A2A library's constants; the gateway emits them
        through its terminal list, and the operator's map is the second copy."""
        match = re.search(r"a2aErroredTerminalStates\s*=\s*map\[string\]bool\{([^}]*)\}", _SCRAPE_GO.read_text())
        self.assertIsNotNone(match, "a2aErroredTerminalStates not found")
        states = set(re.findall(r'"([^"]+)":\s*true', match.group(1)))
        self.assertEqual({_go_const(_A2A_LIB_PAYLOAD_GO, "StateFailed"), _go_const(_A2A_LIB_PAYLOAD_GO, "StateRejected")}, states)
        terminals = re.search(r"metricsTerminalStates\s*=\s*\[\]lib\.TaskState\{([^}]*)\}", _A2A_METRICS_GO.read_text())
        self.assertIsNotNone(terminals, "metricsTerminalStates not found")
        for name in ("StateFailed", "StateRejected"):
            self.assertIn(f"lib.{name}", terminals.group(1))

    def test_the_chat_plugins_gave_up_family_is_the_one_the_poller_sums_into_kanban_tasks_gave_up(self):
        self.assertEqual(_py_const("KANBAN_GAVE_UP_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "kanbanGaveUpSeries"))

    def test_the_chat_plugins_dispatcher_gauge_is_the_one_the_poller_reads_into_kanban_dispatcher_failing(self):
        self.assertEqual(_py_const("KANBAN_DISPATCHER_FAILED_TICKS_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "kanbanDispatcherFailedTicksSeries"))
        self.assertEqual(_py_const("BOARD_LABEL", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "kanbanDispatcherBoardLabel"))
        self.assertEqual(_py_const("ERROR_LABEL", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "kanbanDispatcherErrorLabel"))
        self.assertEqual(_py_const("KANBAN_DISPATCHER_FAILING_SECONDS_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "kanbanDispatcherFailingSecondsSeries"))
        self.assertEqual(_py_const("KANBAN_DISPATCHER_STUCK_SECONDS_METRIC", _CHAT_METRICS_PY), _go_const(_SCRAPE_GO, "kanbanDispatcherStuckSecondsSeries"))

    def test_the_stuck_tick_limit_is_the_one_the_condition_message_names(self):
        plugin = re.search(r"^STUCK_TICK_SECONDS = ([0-9.]+)$", _CHAT_METRICS_PY.read_text(), re.M)
        operator = re.search(r"^\s*kanbanDispatcherStuckLimit\s*=\s*(\d+) \* time\.Second$", _DISPATCHER_GO.read_text(), re.M)
        self.assertIsNotNone(plugin, "STUCK_TICK_SECONDS not found")
        self.assertIsNotNone(operator, "kanbanDispatcherStuckLimit not found")
        self.assertEqual(float(plugin.group(1)), float(operator.group(1)))

    def test_the_status_label_key_the_broker_writes_is_the_one_the_poller_filters_on(self):
        self.assertEqual(_py_const("TOOL_STATUS_LABEL"), _go_const(_SCRAPE_GO, "toolInvocationsStatusLabel"))

    def test_the_top_tools_vocabulary_is_the_brokers(self):
        """status.usage.topTools folds the tool counter by tool and subcommand under
        a copy of the broker's vocabularies; a word the broker adds and the
        operator does not know would read as other, with every suite green."""
        import credential_proxy as cp
        import feedback_summary as fs

        source = _SCRAPE_GO.read_text()
        start = source.index("toolInvocationsSubcommands = map[string][]string{")
        body = source[start : source.index("\n\t}\n", start)]
        go = {tool: frozenset(re.findall(r'"([^"]+)"', subs)) for tool, subs in re.findall(r'"(\w+)":\s*\{([^}]*)\}', body)}
        for tool in ("kubectl", "gcloud", "git", "gh"):
            with self.subTest(tool=tool):
                self.assertEqual(go[tool], cp._subcommand_vocabulary(tool))
        self.assertEqual(go["feedback"], frozenset({cp.FEEDBACK_AUDIT_SUBCOMMAND}))
        self.assertEqual(set(go) | {cp.LABEL_OTHER}, set(fs.BROKER_TOOLS))
        self.assertIn("toolLabelOther: {}", body)
        self.assertEqual(_go_const(_SCRAPE_GO, "toolLabelOther"), cp.LABEL_OTHER)
        self.assertEqual(_go_const(_SCRAPE_GO, "toolSubcommandNone"), cp.SUBCOMMAND_NONE)
        order = re.search(r"toolInvocationsStatusOrder\s*=\s*\[\]string\{([^}]*)\}", source)
        self.assertIsNotNone(order, "toolInvocationsStatusOrder not found")
        statuses = _go_words(_SCRAPE_GO, order.group(1))
        self.assertEqual(statuses, list(fs.TOOL_STATUS_ORDER))
        self.assertEqual(set(statuses), set(cp.TOOL_STATUSES))

    def test_the_tool_enum_on_the_status_field_is_the_scrape_maps_keys(self):
        """The CRD's enum on topTools[].tool is a copy of the tools the scrape folds; a
        tool in the map and not the enum fails the whole status patch, not one row."""
        types_go = (_REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "common_types.go").read_text()
        struct = types_go[types_go.index("type ToolUsageSummary struct"):]
        enum = re.search(r"\+kubebuilder:validation:Enum=(\S+)", struct)
        self.assertIsNotNone(enum, "no Enum marker on ToolUsageSummary.Tool")
        source = _SCRAPE_GO.read_text()
        start = source.index("toolInvocationsSubcommands = map[string][]string{")
        body = source[start : source.index("\n\t}\n", start)]
        keys = set(re.findall(r'^\t\t"(\w+)":', body, re.M)) | {_go_const(_SCRAPE_GO, "toolLabelOther")}
        self.assertEqual(set(enum.group(1).split(";")), keys)

    def test_the_top_tools_cap_is_five_everywhere_it_is_spelled(self):
        """The CRD's MaxItems, the operator's cut, the gateway's and the script's row
        caps are four copies of one number; the block's label spells it too."""
        types_go = (_REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "common_types.go").read_text()
        field = types_go[types_go.index("// TopTools is the credential broker's"):types_go.index("TopTools []ToolUsageSummary")]
        max_items = int(re.search(r"\+kubebuilder:validation:MaxItems=(\d+)", field).group(1))
        poller = (_REPO_ROOT / "k8s-operator" / "internal" / "controller" / "usage_counters_poller.go").read_text()
        operator = int(re.search(r"^\s*usageTopToolsShown\s*=\s*(\d+)", poller, re.M).group(1))
        gateway_go = (_REPO_ROOT / "a2a" / "lib" / "feedbacksummary" / "summary.go").read_text()
        gateway = int(re.search(r"^\s*usageTopToolsShown\s*=\s*(\d+)", gateway_go, re.M).group(1))
        import feedback_summary as fs

        self.assertEqual({max_items, operator, gateway, fs.TOP_TOOLS_SHOWN}, {5})
        self.assertIn(f"top {fs.TOP_TOOLS_SHOWN}", fs.TOP_TOOLS_LABEL)

    def test_the_decision_memory_prs_scanned_series_and_job_match(self):
        """The broker's decision-memory PR scan counter and the operator's scrape
        constant agree, and decision_memory.py names the same forge-budget job."""
        self.assertEqual(
            _py_const("DECISION_MEMORY_PRS_SCANNED_METRIC", _BROKER_PY),
            _go_const(_SCRAPE_GO, "decisionMemoryPRsScannedSeries"),
        )
        forge_budget_py = _REPO_ROOT / "agents" / "platform" / "scripts" / "forge_budget.py"
        decision_memory_py = (
            _REPO_ROOT / "agents" / "platform" / "skills" / "decision-memory" / "scripts" / "decision_memory.py"
        )
        self.assertEqual(
            _py_const("JOB_MEMORY_SCAN", forge_budget_py),
            _py_const("MEMORY_SCAN_FORGE_JOB", decision_memory_py),
        )


if __name__ == "__main__":
    unittest.main()
