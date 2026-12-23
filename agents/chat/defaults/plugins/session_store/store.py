import json
import logging
import os
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

# Nothing in this repository pins the sys.path entry the Hermes plugin loader
# uses, so locate the shared helpers from this file's own location rather than
# guessing between `from ..common...` and `from plugins.common...` — either
# guess fails silently as an unloadable plugin. See plugins/common/__init__.py.
_PLUGINS_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGINS_DIR not in sys.path:
    sys.path.insert(0, _PLUGINS_DIR)

from chat_metrics import metrics as chat_metrics  # noqa: E402
from common.redactor import AuditRedactor  # noqa: E402

try:
    from . import turn_context
except ImportError:  # loaded as a top-level module, as the tests load it
    import turn_context  # noqa: E402

logger = logging.getLogger("hermes.plugin.session_store")

DEFAULT_SESSION_KV_DB_PATH = "/var/lib/kube-agents/session/session_kv.db"
DEFAULT_RETENTION_DAYS = 7
# The managed scope (HERMES_MANAGED_DIR, /etc/hermes when unset or empty, as
# managed_scope.py resolves it) and its SQLite journal-mode pin. The operator renders
# `database.journal_mode: delete` whenever the agent pod has a runtime class: under
# gVisor the volume that holds this database is a gofer mount that accepts WAL and
# then corrupts it. The Session KV server reads the same pin for the same file, and
# deploy/shared/sqlite_journal_migrate.py converts a database that predates it.
MANAGED_DIR_ENV = "HERMES_MANAGED_DIR"
DEFAULT_MANAGED_DIR = "/etc/hermes"
MANAGED_CONFIG_NAME = "config.yaml"
JOURNAL_MODE_CONFIG_SECTION = "database"
JOURNAL_MODE_CONFIG_KEY = "journal_mode"
JOURNAL_MODE_DELETE = "delete"
# The session's origin (docs/designs/proposal-origin.md §2.1), the keys the
# Session KV server reads (agents/platform/scripts/session_kv_server.py
# ORIGIN_KEY, ORIGIN_PLATFORM_KEY). A session this plugin records on a chat
# platform is a chat session unless another writer recorded its origin first.
# The origin platform is a chat metrics label (HERMES_PLATFORM_LABELS), as the
# hermes-bridge writes it. The chat platforms are that map's labels less
# API_PLATFORM_LABEL, the gateway's own API port: a session on the API port or
# on a platform outside the map gets no origin keys here, so it resolves as
# `other` until the agent API records its own origin.
ORIGIN_KEY = "origin"
ORIGIN_PLATFORM_KEY = "origin_platform"
ORIGIN_CHAT = "chat"
API_PLATFORM_LABEL = "api"
CREATE_SESSION_METADATA_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS session_metadata (
    session_id TEXT PRIMARY KEY,
    metadata TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


class SessionMetadata:
    """Fixed metadata retained for a Hermes session."""

    KEYS = (
        "session_id",
        "platform",
        "user_id",
        "user_email_hash",
        "user_resource",
        "chat_id",
        "thread_id",
        "updated_at",
        ORIGIN_KEY,
        ORIGIN_PLATFORM_KEY,
    )

    def __init__(
        self,
        session_id: str,
        platform: str = "",
        user_id: str = "",
        user_email: str = "",
        user_email_hash: str = "",
        user_resource: str = "",
        chat_id: str = "",
        thread_id: str = "",
        updated_at: str = "",
    ) -> None:
        self.session_id = session_id
        self.platform = platform
        # On Google Chat the "user id" IS the address, so it is pseudonymised on
        # the same terms as the e-mail; on Slack it is already an opaque member
        # id and stays readable.
        self.user_id = AuditRedactor.pseudonymise_identity(user_id)
        if user_email_hash:
            self.user_email_hash = user_email_hash
        else:
            self.user_email_hash = AuditRedactor.hmac_hash(user_email) if user_email else ""
        self.user_resource = user_resource
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.updated_at = updated_at or datetime.now(timezone.utc).isoformat()

    @classmethod
    def from_event(cls, event: Any, session_id: str) -> "SessionMetadata":
        source = getattr(event, "source", None)
        if source is None:
            return cls(session_id=session_id)

        platform = _platform_value(source)
        user_id = getattr(source, "user_id", None) or ""
        user_resource = getattr(source, "user_id_alt", None) or ""

        return cls(
            session_id=session_id,
            platform=platform,
            user_id=user_id,
            user_email=user_id if platform == "google_chat" else "",
            user_resource=user_resource,
            chat_id=getattr(source, "chat_id", None) or "",
            thread_id=getattr(source, "thread_id", None) or "",
        )

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "session_id": self.session_id,
            "platform": self.platform,
            "user_id": self.user_id,
            "user_email_hash": self.user_email_hash,
            "user_resource": self.user_resource,
            "chat_id": self.chat_id,
            "thread_id": self.thread_id,
            "updated_at": self.updated_at,
        }
        return {
            key: value
            for key, value in data.items()
            if key in self.KEYS and value is not None and value != ""
        }


def _session_kv_db_path() -> str:
    return os.getenv("SESSION_KV_DB_PATH", DEFAULT_SESSION_KV_DB_PATH)


def _managed_journal_mode() -> str:
    """The managed scope's `database.journal_mode`, lower-cased, or `""` when it does not say."""
    managed_dir = os.getenv(MANAGED_DIR_ENV, "").strip() or DEFAULT_MANAGED_DIR
    path = os.path.join(managed_dir, MANAGED_CONFIG_NAME)
    try:
        import yaml

        with open(path, "r", encoding="utf-8") as handle:
            config = yaml.safe_load(handle)
    except FileNotFoundError:
        return ""
    except Exception as exc:
        logger.warning("session_store: cannot read %s for the journal mode: %s", path, exc)
        return ""
    section = config.get(JOURNAL_MODE_CONFIG_SECTION) if isinstance(config, dict) else None
    mode = section.get(JOURNAL_MODE_CONFIG_KEY) if isinstance(section, dict) else None
    return mode.strip().lower() if isinstance(mode, str) else ""


def _retention_days() -> int:
    raw = os.getenv("SESSION_KV_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS))
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_RETENTION_DAYS


def _chat_platform_label(platform: Any) -> Optional[str]:
    """The chat metrics label for a Hermes chat platform name, or None for any other platform."""
    name = str(platform or "").strip().lower()
    label = chat_metrics.HERMES_PLATFORM_LABELS.get(name)
    if not label or label == API_PLATFORM_LABEL:
        return None
    return label


def _merge_origin(existing: Optional[str], metadata: Dict[str, Any]) -> Dict[str, Any]:
    """`metadata` with the stored row's origin carried forward.

    A row with no origin is recorded as `chat` on the event's platform when
    that platform is a chat platform; on any other platform it gets no origin
    keys.
    """
    merged = dict(metadata)
    stored: Any = {}
    if existing:
        try:
            stored = json.loads(existing)
        except ValueError:
            stored = {}
    if isinstance(stored, dict) and stored.get(ORIGIN_KEY):
        merged[ORIGIN_KEY] = stored[ORIGIN_KEY]
        merged[ORIGIN_PLATFORM_KEY] = stored.get(ORIGIN_PLATFORM_KEY, "")
    else:
        label = _chat_platform_label(metadata.get("platform"))
        if label is not None:
            merged[ORIGIN_KEY] = ORIGIN_CHAT
            merged[ORIGIN_PLATFORM_KEY] = label
    return merged


def _platform_value(source: Any) -> str:
    platform = getattr(source, "platform", "") or ""
    return getattr(platform, "value", None) or str(platform)


class SessionMetadataStore:
    """Thread-safe lazy SQLite connection for session metadata writes."""

    _conn: Optional[sqlite3.Connection] = None
    _db_path = ""
    _lock = threading.RLock()

    @classmethod
    def get_db_connection(cls) -> sqlite3.Connection:
        db_path = _session_kv_db_path()
        with cls._lock:
            if cls._conn is None or cls._db_path != db_path:
                cls._close_unlocked()
                cls._conn = cls._open_connection(db_path)
                cls._db_path = db_path
            return cls._conn

    @classmethod
    def write(cls, session_id: str, metadata: Dict[str, Any]) -> bool:
        """Upsert the session's row; True when this write created it.

        A row created is a session this plugin first saw, which is what the
        sessions counter counts: Hermes' own store does not say whether
        get_or_create_session created, and the row is written under the same
        lock, so one session is counted once however many messages it has.
        The retention sweep below bounds that: a session idle past
        SESSION_KV_RETENTION_DAYS whose row was swept, then written to again,
        is counted a second time.

        The row is read and rewritten in one `BEGIN IMMEDIATE` transaction:
        an origin already on it is carried forward, and a row without one is
        recorded as a chat session on the event's platform when that is a chat
        platform.
        """
        for attempt in range(2):
            with cls._lock:
                conn = cls.get_db_connection()
                try:
                    # One transaction from the read to the write, so an origin
                    # another writer records in between is not replaced.
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute(
                        "SELECT metadata FROM session_metadata WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    payload = json.dumps(_merge_origin(row[0] if row else None, metadata), sort_keys=True)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO session_metadata
                            (session_id, metadata, updated_at)
                        VALUES (?, ?, CURRENT_TIMESTAMP)
                        """,
                        (session_id, payload),
                    )
                    conn.execute(
                        "DELETE FROM session_metadata WHERE updated_at < datetime('now', ?)",
                        (f"-{_retention_days()} days",),
                    )
                    conn.commit()
                    return row is None
                except sqlite3.Error:
                    cls._close_unlocked()
                    if attempt == 1:
                        raise
        return False

    @classmethod
    def _open_connection(cls, db_path: str) -> sqlite3.Connection:
        db_dir = os.path.dirname(db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
        # WAL unless the managed scope pins DELETE. Under the pin this connection sets no
        # mode at all: a new file keeps SQLite's rollback journal, and switching a file
        # still in WAL is entrypoint step 1.7's job, done before the gateway starts.
        if _managed_journal_mode() != JOURNAL_MODE_DELETE:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.commit()
        conn.execute(CREATE_SESSION_METADATA_TABLE_SQL)
        conn.commit()
        return conn

    @classmethod
    def _close_unlocked(cls) -> None:
        if cls._conn is not None:
            try:
                cls._conn.close()
            except sqlite3.Error:
                pass
            finally:
                cls._conn = None
                cls._db_path = ""


def write_session_metadata(session_id: str, metadata: Dict[str, Any]) -> bool:
    """Write the row; True when it was created, False when updated or not written."""
    if not session_id:
        return False

    try:
        return SessionMetadataStore.write(session_id, metadata)
    except Exception as exc:
        logger.error(
            "Failed to write session metadata for session %s: %s",
            session_id,
            exc,
            exc_info=True,
        )
        return False


def count_session(platform: str) -> None:
    """Count one new session on the chat_metrics registry; never raises."""
    try:
        chat_metrics.REGISTRY.record_session(platform)
    except Exception as exc:  # noqa: BLE001 -- the count never costs a turn
        logger.error("Failed to count a session: %s", exc, exc_info=True)


def log_event_to_db(
    event: Any,
    gateway: Any,
    session_store: Any,
    **kwargs: Any,
) -> Optional[Dict[str, str]]:
    """Persist session metadata before Hermes dispatches a gateway message."""
    # Cleared first and kept after return: the turn runs later in this task's
    # context (turn_context.py says where Hermes copies it).
    turn_context.bind_session("")
    try:
        source = getattr(event, "source", None)
        if source is None:
            return None

        session_entry = session_store.get_or_create_session(source)
        session_id = getattr(session_entry, "session_id", "") or ""
        # The turn's own session id, for the kanban patches' origin read: a
        # gateway turn binds only the chat id where a tool can read it.
        turn_context.bind_session(session_id)
        metadata = SessionMetadata.from_event(event, session_id)
        if write_session_metadata(session_id, metadata.to_dict()):
            count_session(metadata.platform)
    except Exception as exc:
        logger.error(
            "Error in session_store pre_gateway_dispatch hook: %s",
            exc,
            exc_info=True,
        )

    return None
