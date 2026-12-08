"""Keep Hermes' system boilerplate out of Slack when KAGE_SLACK_UX is on.

Installed into the image at ``/opt/hermes/gateway/slack_boilerplate.py``.
``apply_slack_boilerplate.py`` wires the call sites to it; with the flag off
each returns what it was handed, so every platform, and Slack itself, get
upstream's text.

What it removes or rewords, and why
-----------------------------------
**The cron wrapper.** ``cron/scheduler_delivery.py::_deliver_result`` wraps
every cron delivery in::

    Cronjob Response: <job name>
    (job_id: <id>)
    -------------

    <report>

    To stop or manage this job, send me a new message (e.g. "stop reminder <name>").

The first message a new Slack user reads is the first-install inventory report,
and it opened with that header. On Slack the report goes out as
``cron.wrap_response: false`` would send it. The switch itself stays on: the
chat relay (``deploy/docker/plugins/chat/adapter.py``) reads the job id
back out of the header, and it and every non-Slack target keep the wrapper. The
choice is per target, so one delivery to both Slack and the relay wraps the
relay's copy only.

**The heartbeat.** Hermes can post an edited-in-place heartbeat into a turn
that runs past three minutes, ``⏳ Working — 3 min — terminal``: the name of the
tool running, or ``starting API call #52``. It is opt-in on Slack: upstream's
Slack display tier sets ``long_running_notifications`` off, and a stock install
does not turn it on. Where an operator has, Slack gets Hermes' generic mode (a
phrase from ``gateway/assets/status_phrases.yaml``, "still on it"), the same as
``long_running_notifications: generic`` for Slack alone. It is not dropped in a
thread: the thread's status line needs a Slack scope the app may not have and
fails silently without it, so the heartbeat is the one sign of life that always
arrives. ``off`` stays off.

**The back-online notices.** After a restart Hermes announces that the gateway
is back: ``♻ Gateway restarted successfully.`` to the chat that asked for the
restart and ``♻️ Gateway online — Hermes is back and ready.`` to the home
channel. Neither is sent to Slack: ``drop_notice`` gates both call sites. The
session-database warnings with their ``hermes doctor`` commands are not
broadcast to a Slack home channel either; the gateway already logs the
underlying error. The one-time busy-input hint about Hermes' queue/interrupt
setting is not appended on Slack (so it is not marked seen either, and another
platform still gets it).

**The two replies built around an exception.** The ``/steer`` failure and the
provider authentication failure are replaced where they are built:
``error_reply`` returns the plain reply for a Slack source, so no exception of
any length or shape reaches it, and logs the exception instead. On an operator
install a turn with a Slack source is a card wake's turn; a user's own turn
runs through the API server, which builds its own reply and is not patched
here.

What it leaves alone
--------------------
Every other system reply the gateway words itself: the busy acks, the drain and
restart refusals, the ``/restart``, ``/stop`` and ``/steer`` replies, the
shutdown and restarting notices, and the provider error replies built after a
turn has started. This module does not touch ``SlackAdapter.send`` or
``SlackAdapter.edit_message``, Hermes' own Slack adapter. An operator install
does not run that adapter: the A2A gateway holds the Slack connection, and a
turn's text leaves the agent through the bridge or the kanban notifier's
stand-in adapter, neither of which is a ``SlackAdapter``. Those replies carry
upstream's wording on those paths.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

try:
    import slack_presenter as _presenter
except ImportError:  # the scripts directory is not on PYTHONPATH
    _presenter = None

#: The flag, read here only to word the warning when the presenter is missing.
FLAG_ENV = "KAGE_SLACK_UX"

#: ``slack_presenter.FLAG_ON_VALUES``, copied because the warning below fires
#: exactly when that module cannot be imported. Unset is on there too.
FLAG_ON_VALUES = frozenset({"1", "true", "yes", "on"})

#: The platform name cron targets and message sources carry for Slack.
PLATFORM = "slack"

#: ``_display_surface_mode``'s values: the heartbeat as upstream writes it, the
#: phrase-catalog form, and none.
MODE_RAW = "raw"
MODE_GENERIC = "generic"
MODE_OFF = "off"

#: What Slack is told when the model provider refuses the turn's credentials,
#: and what the log line says the exception it replaces was.
AUTH_FAILED = "I can't reach the model right now (authentication failed)."
AUTH_FAILED_LOG = "provider authentication failed"

#: What Slack is told when ``/steer`` raises; the exception is logged.
STEER_FAILED = "I couldn't add that to what I'm working on — send it again once I've answered."

_warned_missing = False


def enabled() -> bool:
    """Whether ``KAGE_SLACK_UX`` is on and the presenter is importable."""
    global _warned_missing
    if _presenter is not None:
        return _presenter.enabled()
    value = os.environ.get(FLAG_ENV)
    if (value is None or value.strip().lower() in FLAG_ON_VALUES) and not _warned_missing:
        _warned_missing = True
        logger.warning(
            "slack_boilerplate: %s is on but slack_presenter is not importable; "
            "treating the flag as off", FLAG_ENV,
        )
    return False


def _platform_name(platform: Any) -> str:
    """``Platform.SLACK`` or ``"slack"`` alike, lower-cased."""
    return str(getattr(platform, "value", platform) or "").strip().lower()


def cron_delivery_text(
    target: Any, content: str, delivery_text: str,
    extract_media: Callable[[str], tuple[list, str]],
) -> str:
    """The text one cron target is sent: ``delivery_text`` unless it is Slack.

    ``content`` is the unwrapped job output, ``delivery_text`` the wrapped one
    after ``extract_media``. For Slack with the flag on the result is
    ``extract_media(content)``'s text, which is exactly what upstream sends when
    ``cron.wrap_response`` is false; the attachments are the same either way,
    since the wrapper carries none.
    """
    if _platform_name(getattr(target, "platform_name", "")) != PLATFORM or not enabled():
        return delivery_text
    _media, text = extract_media(content)
    if text != delivery_text:
        job = getattr(target, "job", None) or {}
        logger.info(
            "slack_boilerplate: job '%s' posts to slack:%s without the cron wrapper",
            job.get("id", "?"), getattr(target, "chat_id", "?"),
        )
    return text


def long_running_mode(source: Any, mode: str) -> str:
    """The heartbeat's display mode for ``source``: generic on Slack where it was raw."""
    if mode != MODE_RAW or not enabled():
        return mode
    if _platform_name(getattr(source, "platform", "")) != PLATFORM:
        return mode
    return MODE_GENERIC


def drop_notice(platform: Any) -> bool:
    """Whether a back-online notice to ``platform`` is skipped: Slack, with the flag on."""
    return _platform_name(platform) == PLATFORM and enabled()


def _logged(what: str, error: str, reply: str) -> str:
    logger.warning("slack_boilerplate: %s (not shown on Slack): %s", what, error)
    return reply


def error_reply(
    platform: Any, upstream: str, plain: str, what: str | None = None, error: Any = None,
) -> str:
    """An exception-bearing reply as its call site builds it: ``plain`` on Slack.

    ``upstream`` is Hermes' own reply, exception text included, and comes back
    unchanged with the flag off or for any platform other than Slack. On Slack
    the exception never leaves the process; when ``what`` is given, ``error``
    is logged under it first (``/steer`` logs its own and passes neither).
    """
    if _platform_name(platform) != PLATFORM or not enabled():
        return upstream
    if what is not None:
        return _logged(what, str(error), plain)
    return plain
