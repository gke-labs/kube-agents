#!/usr/bin/env python3
"""seeded-b's pin for bench/tf/fleet/main.tf, run by its `external` data source.

Reads REGULAR's version list at the zone (`gcloud container get-server-config`)
and seeded-b's running master version (`gcloud container clusters describe`; a
cluster that does not exist is a create) and prints the flat string map the
data source takes:

  regular_default         REGULAR's default version at the zone
  lag_target              the newest patch REGULAR offers one minor behind it,
                          "" when it offers none
  running_master_version  seeded-b's master, "" before the cluster exists
  held                    "true" when the running patch is one REGULAR does
                          not carry
  pin                     what min_master_version is set to this cycle

On a create the pin is the newest lag-minor patch that REGULAR does not
list, that validMasterVersions lists (the versions GKE accepts for a master;
a patch only another channel lists may not be one), and that is not newer
than lag_target, so seeded-b starts off REGULAR's roster and still offered,
which the version-offered-off-channel role asserts; with no such patch, or
none read, it is lag_target. A cluster already in the lag minor (or
above it) keeps its running version, whether REGULAR still lists that patch or
not: the upgrades cases read seeded-b for a patch the channel has moved past,
and a pin at REGULAR's newest patch would relist it on every apply. Two GKE
rules shape the rest. A control plane moves one minor per upgrade, so a
cluster further behind (a hold that outlived a REGULAR roll) is pinned to the
next minor up and reaches the lag minor over the applies that follow. The
bump into the lag minor prefers the same kind of off-REGULAR patch as a
create does, within REGULAR's newest patch of it; a bump into a minor below
it takes REGULAR's newest, since an off-REGULAR patch there would count as
held and cost an extra apply. Either takes REGULAR's newest otherwise, or
stays put when REGULAR lists none of that minor. And GKE refuses a minor upgrade from a patch the enrolled
channel does not carry ("control plane patch version and the desired control
plane patch version have matching minor versions",
release-channels#newer-patch-versions) and allows a same-minor one, so a
cluster below the lag minor on such a patch is pinned to the newest REGULAR
patch of its own minor above the running version when there is one, else to
the running version. When REGULAR offers nothing legal to ask for, a running
cluster keeps its version, which the provider leaves alone.

One exception to "the running patch stays": a running patch in the lag minor
that no route at the zone offers any more -- not REGULAR, not another channel,
not validMasterVersions. The upgrade SOP grades such a master critical, which
is correct, and upgrades-master-behind-offered-elsewhere, which needs one only
another route offers, fails a correct run. The pin then steps to the newest
patch of the running minor above it that REGULAR does not list,
validMasterVersions does, and that is not newer than REGULAR's newest patch
of that minor (a patch
ahead of every REGULAR patch reads as current or ahead to agents, the
version-laggard role's `not_ahead_of_channel`). When REGULAR lists no patch
of that minor there is no upper limit. A REGULAR cluster accepts such a
patch: measured on 2026-12-14 at us-central1-a, GKE created a REGULAR cluster
on 1.35.9-gke.1673001, which STABLE and validMasterVersions listed and REGULAR
did not, and upgraded the master of an existing REGULAR cluster from
1.35.8-gke.1796003 to it, the clusters.update this pin asks for, and the
minor upgrade of another REGULAR cluster from 1.34.13-gke.1125000, a REGULAR
patch, to it, the bump this pin asks for. With no such patch the running
version stays.

The provider only ever raises a master, so no choice asks for a downgrade. A read that fails exits non-zero with the reason: it is the
data source failing, never a create.
"""

import json
import re
import subprocess
import sys

CHANNEL = "REGULAR"
GCLOUD = "gcloud"
SERVER_CONFIG_ARGS = ("container", "get-server-config")
DESCRIBE_ARGS = ("container", "clusters", "describe")
PROJECT_FLAG = "--project=%s"
ZONE_FLAG = "--zone=%s"
JSON_FORMAT_FLAG = "--format=json"
# Two reads of one zone, once per plan.
GCLOUD_TIMEOUT_SECONDS = 120
# The query main.tf sends; every value a string, as the data source requires.
QUERY_PROJECT = "project"
QUERY_ZONE = "zone"
QUERY_CLUSTER = "cluster"
QUERY_KEYS = (QUERY_PROJECT, QUERY_ZONE, QUERY_CLUSTER)
# Fields of the two gcloud documents.
SERVER_CONFIG_CHANNELS = "channels"
SERVER_CONFIG_MASTER_VERSIONS = "validMasterVersions"
CHANNEL_NAME = "channel"
CHANNEL_DEFAULT = "defaultVersion"
CHANNEL_VALID = "validVersions"
CLUSTER_MASTER_VERSION = "currentMasterVersion"
# What `clusters describe` puts on stderr for a cluster that does not exist;
# any other failure is a failed read.
NOT_FOUND_MARKER = "code=404"
# The result keys, as main.tf reads them.
OUT_REGULAR_DEFAULT = "regular_default"
OUT_LAG_TARGET = "lag_target"
OUT_RUNNING = "running_master_version"
OUT_HELD = "held"
OUT_PIN = "pin"
# GKE version strings, `1.34.11-gke.1209000`; anything else is refused rather
# than misordered. Minor is the second field.
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)-gke\.(\d+)$")
MINOR_INDEX = 1
EXIT_FAILED = 1
LOG_PREFIX = "seeded_b_pin"

# The subprocess entry point, a module attribute so a test can stand in for it.
gcloud_runner = subprocess.run


class PinError(Exception):
    """A read or a version this script will not decide on."""


def parse_version(version):
    """`1.34.11-gke.1209000` -> (1, 34, 11, 1209000); orders patches correctly
    where a string sort would not."""
    match = VERSION_RE.match(str(version))
    if not match:
        raise PinError("not a GKE version: %r" % (version,))
    return tuple(int(part) for part in match.groups())


def _newest(versions):
    return max(versions, key=parse_version) if versions else ""


def _newest_of_minor(versions, minor):
    return _newest([version for version in versions if parse_version(version)[MINOR_INDEX] == minor])


def _offered_off_regular(valid, offered_elsewhere, minor, above=None, master_valid=None):
    """The newest patch of `minor` that REGULAR does not list, another route
    offers, that is newer than `above` when given, and that is not newer than
    REGULAR's newest patch of that minor; "" when there is none. With no
    REGULAR patch of the minor there is no upper limit. When `master_valid`
    (validMasterVersions) is given, a candidate must also be in it: that is
    the list GKE accepts a master version from, and a patch only another
    channel lists may not be in it. An entry of another route that does not
    parse is no candidate: only REGULAR's list has to order whole."""
    above_key = parse_version(above) if above else None
    accepted = None if master_valid is None else {str(version) for version in master_valid}
    regular_of_minor = [parse_version(version) for version in valid if parse_version(version)[MINOR_INDEX] == minor]
    ceiling = max(regular_of_minor) if regular_of_minor else None
    candidates = []
    for version in offered_elsewhere:
        if not VERSION_RE.match(version) or version in valid:
            continue
        if accepted is not None and version not in accepted:
            continue
        key = parse_version(version)
        if key[MINOR_INDEX] != minor or (above_key is not None and key <= above_key):
            continue
        if ceiling is None or key <= ceiling:
            candidates.append(version)
    return _newest(candidates)


def _offered_step(valid, offered_elsewhere, running, master_valid=None):
    """The newest patch of the running minor above `running` that REGULAR does
    not list and another route offers (and validMasterVersions lists, when
    read), within REGULAR's newest patch of that minor; "" when there is none."""
    return _offered_off_regular(valid, offered_elsewhere, parse_version(running)[MINOR_INDEX], above=running, master_valid=master_valid)


def _prefer_off_regular(valid, offered_elsewhere, minor, regular_choice, master_valid=None):
    """A create or the bump into the lag minor lands on `regular_choice`, REGULAR's newest
    patch of `minor`, unless another route offers an older patch of that minor
    REGULAR does not list: that one is preferred, so seeded-b starts off
    REGULAR's roster and still offered (the version-offered-off-channel role).
    Only when REGULAR lists the minor: its newest patch is the ceiling, and
    with none the REGULAR choice ("" or the running version) stands."""
    if not regular_choice or offered_elsewhere is None:
        return regular_choice
    return _offered_off_regular(valid, [str(version) for version in offered_elsewhere], minor, master_valid=master_valid) or regular_choice


def choose(regular_default, regular_valid, running, offered_elsewhere=None, master_valid=None):
    """The pin, from REGULAR's default and valid list, seeded-b's running
    master version (None before the cluster exists), every version another
    route at the zone offers (None when not read, which keeps the running
    patch in the lag minor whatever it is), and validMasterVersions, which a
    patch off REGULAR's list must be in to be a candidate (None when not read,
    which leaves the candidates unfiltered)."""
    valid = [str(version) for version in regular_valid]
    for version in valid:
        parse_version(version)
    lag_minor = parse_version(regular_default)[MINOR_INDEX] - 1
    lag_target = _newest_of_minor(valid, lag_minor)
    held = running is not None and running not in valid
    if running is None:
        chosen = _prefer_off_regular(valid, offered_elsewhere, lag_minor, lag_target, master_valid)
    elif parse_version(running)[MINOR_INDEX] >= lag_minor:
        # In the lag minor the running patch stays, listed or not: a pin at
        # REGULAR's newest patch would move the master onto the channel's
        # list on every apply, and the upgrades cases read seeded-b for a
        # patch the channel has moved past. A patch no route offers any more
        # steps to one another route still offers, when there is one.
        chosen = running
        if held and offered_elsewhere is not None and running not in offered_elsewhere:
            chosen = _offered_step(valid, [str(version) for version in offered_elsewhere], running, master_valid) or running
    elif held:
        running_key = parse_version(running)
        step = _newest([version for version in valid if parse_version(version)[MINOR_INDEX] == running_key[MINOR_INDEX] and parse_version(version) > running_key])
        chosen = step or running
    else:
        # One minor per apply: a cluster further behind the target takes the
        # next minor REGULAR offers; nothing legal to ask for keeps it put.
        # Only the bump into the lag minor prefers an off-REGULAR patch: one
        # below it would count as held there and cost an extra apply back
        # onto REGULAR's list before the next bump.
        target_minor = parse_version(running)[MINOR_INDEX] + 1
        regular_choice = _newest_of_minor(valid, target_minor)
        if target_minor == lag_minor:
            regular_choice = _prefer_off_regular(valid, offered_elsewhere, target_minor, regular_choice, master_valid)
        chosen = regular_choice or running
    return {OUT_REGULAR_DEFAULT: regular_default, OUT_LAG_TARGET: lag_target, OUT_RUNNING: running or "", OUT_HELD: held, OUT_PIN: chosen}


def _gcloud(args):
    argv = [GCLOUD] + list(args)
    try:
        result = gcloud_runner(argv, capture_output=True, text=True, timeout=GCLOUD_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PinError("could not run %s: %s" % (" ".join(argv), exc))
    return " ".join(argv), result


def _document(command, stdout):
    try:
        doc = json.loads(stdout)
    except ValueError as exc:
        raise PinError("%s printed no JSON object: %s" % (command, exc))
    if not isinstance(doc, dict):
        raise PinError("%s printed no JSON object" % command)
    return doc


def read_server_config(project, zone):
    """REGULAR's (default version, valid versions) at the zone, every
    version another route there offers (validMasterVersions and the other
    channels' valid versions), and validMasterVersions alone, the list a pin
    off REGULAR's roster is drawn from."""
    command, result = _gcloud([*SERVER_CONFIG_ARGS, PROJECT_FLAG % project, ZONE_FLAG % zone, JSON_FORMAT_FLAG])
    if result.returncode != 0:
        raise PinError("%s exited %d: %s" % (command, result.returncode, result.stderr.strip()))
    doc = _document(command, result.stdout)
    master_valid = [str(version) for version in doc.get(SERVER_CONFIG_MASTER_VERSIONS) or []]
    offered_elsewhere = list(master_valid)
    for entry in doc.get(SERVER_CONFIG_CHANNELS) or []:
        if isinstance(entry, dict) and entry.get(CHANNEL_NAME) != CHANNEL:
            offered_elsewhere.extend(str(version) for version in entry.get(CHANNEL_VALID) or [])
    for entry in doc.get(SERVER_CONFIG_CHANNELS) or []:
        if isinstance(entry, dict) and entry.get(CHANNEL_NAME) == CHANNEL:
            valid = [str(version) for version in entry.get(CHANNEL_VALID) or []]
            if not valid:
                # An empty list would read as "running patch not carried" and
                # hold the pin for good, quietly; a document shaped like that
                # is a failed read.
                raise PinError("%s lists no %s for %s" % (command, CHANNEL_VALID, CHANNEL))
            return str(entry.get(CHANNEL_DEFAULT) or ""), valid, offered_elsewhere, master_valid
    raise PinError("%s lists no %s channel" % (command, CHANNEL))


def read_running_version(project, zone, cluster):
    """seeded-b's current master version, or None when the cluster does not exist."""
    command, result = _gcloud([*DESCRIBE_ARGS, cluster, PROJECT_FLAG % project, ZONE_FLAG % zone, JSON_FORMAT_FLAG])
    if result.returncode != 0:
        if NOT_FOUND_MARKER in result.stderr:
            return None
        raise PinError("%s exited %d: %s" % (command, result.returncode, result.stderr.strip()))
    version = _document(command, result.stdout).get(CLUSTER_MASTER_VERSION)
    if not version:
        raise PinError("%s: no %s in the document" % (command, CLUSTER_MASTER_VERSION))
    return str(version)


def main(stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr):
    try:
        query = json.load(stdin)
        if not isinstance(query, dict):
            raise PinError("the query is not a JSON object")
        missing = [key for key in QUERY_KEYS if not isinstance(query.get(key), str) or not query[key]]
        if missing:
            raise PinError("the query lacks %s" % ", ".join(missing))
        regular_default, regular_valid, offered_elsewhere, master_valid = read_server_config(query[QUERY_PROJECT], query[QUERY_ZONE])
        running = read_running_version(query[QUERY_PROJECT], query[QUERY_ZONE], query[QUERY_CLUSTER])
        chosen = choose(regular_default, regular_valid, running, offered_elsewhere, master_valid)
    except (PinError, ValueError) as exc:
        print("%s: %s" % (LOG_PREFIX, exc), file=stderr)
        return EXIT_FAILED
    chosen[OUT_HELD] = str(chosen[OUT_HELD]).lower()
    json.dump(chosen, stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
