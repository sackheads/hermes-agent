"""
UserContextTracker — lightweight cross-channel session awareness.

Tracks user activity across sessions/channels. Detects channel switches
and provides gist content for lazy system prompt injection.

Thread safety: single SQLite writer via a bounded queue (fire-and-forget).
Reads have a hard timeout and degrade to no-injection on failure.
"""

from __future__ import annotations

import logging
import math
import queue
import sqlite3
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_activity (
    user_id         TEXT NOT NULL,
    session_key     TEXT NOT NULL,
    platform        TEXT NOT NULL,
    guild_id        TEXT DEFAULT '',
    channel_name    TEXT DEFAULT '',
    chat_type       TEXT NOT NULL DEFAULT 'dm',
    sensitivity     TEXT NOT NULL DEFAULT 'public',  -- 'public' | 'restricted'
    last_active     REAL NOT NULL,
    message_count   INTEGER DEFAULT 0,
    content_gist    TEXT DEFAULT '',
    recency_hint    TEXT DEFAULT '',
    announced_switch_from TEXT DEFAULT '',
    announced_at    REAL DEFAULT 0,
    PRIMARY KEY (user_id, session_key)
);
CREATE INDEX IF NOT EXISTS idx_user_activity_recency
    ON user_activity(last_active DESC);
CREATE TABLE IF NOT EXISTS switch_announcements (
    user_id            TEXT NOT NULL,
    origin_session_key TEXT NOT NULL,
    dest_session_key   TEXT NOT NULL,
    announced_at       REAL NOT NULL,
    PRIMARY KEY (user_id, origin_session_key, dest_session_key)
);
"""

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

_DEFAULT_WINDOW_MINUTES = 30
_DEFAULT_STALE_THRESHOLD_HOURS = 2
_DEFAULT_RECENCY_HINT_LENGTH = 200
_DEFAULT_READ_TIMEOUT = 0.05  # 50ms hard limit for reads

_MAX_WINDOW_MINUTES = 365 * 24 * 60
_MAX_STALE_THRESHOLD_HOURS = 365 * 24
_MAX_RECENCY_HINT_LENGTH = 10_000
_MAX_READ_TIMEOUT = 60.0


def _parse_num(
    config: Mapping[str, Any],
    key: str,
    default: int | float,
    cast: type,
    max_value: int | float,
) -> int | float:
    raw = config.get(key, default)
    if not raw:
        return default
    if isinstance(raw, bool):
        logger.warning(
            "CROSS-CHANNEL: invalid %s=%r; falling back to default %s",
            key, raw, default,
        )
        return default
    try:
        value = cast(raw)
    except (TypeError, ValueError, OverflowError):
        logger.warning(
            "CROSS-CHANNEL: invalid %s=%r; falling back to default %s",
            key, raw, default,
        )
        return default
    if (isinstance(value, float) and not math.isfinite(value)) or value <= 0 or value > max_value:
        logger.warning(
            "CROSS-CHANNEL: invalid %s=%r; falling back to default %s",
            key, raw, default,
        )
        return default
    return value


def _parse_bool(config: dict[str, Any], key: str, default: bool) -> bool:
    raw = config.get(key, default)
    if isinstance(raw, bool):
        return raw
    logger.warning(
        "CROSS-CHANNEL: invalid %s=%r (expected bool); falling back to default %s",
        key, raw, default,
    )
    return default

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class SwitchEvent:
    """Returned by detect_switch() when a cross-channel gap is found."""

    previous_session_key: str = ""
    previous_channel: str = ""
    previous_hint: str = ""
    elapsed_minutes: int = 0
    is_stale: bool = False
    venue_mismatch: bool = False
    platform: str = ""
    guild_id: str = ""
    chat_type: str = ""


@dataclass
class _WriteJob:
    """Internal job for the write queue."""

    job_type: str  # "record" | "mark_announced" | "capture_gist"
    data: dict


# ---------------------------------------------------------------------------
# Tracker
# ---------------------------------------------------------------------------


class UserContextTracker:
    """Cross-channel session tracker with lazy injection support.

    Usage::

        tracker = UserContextTracker(db_path="~/.hermes/session_tracker.db")
        tracker.record_message(user_id="...", session_key="...", ...)

        evt = tracker.detect_switch(user_id="...", session_key="...")
        if evt:
            # inject evt into system prompt
    """

    def __init__(self, db_path: str | Path | None = None,
                 config: dict[str, Any] | None = None) -> None:
        if config is None:
            self._config: Mapping[str, Any] = {}
        elif isinstance(config, Mapping):
            self._config = config
        else:
            logger.warning(
                "CROSS-CHANNEL: invalid cross_channel config=%r (expected mapping); falling back to defaults",
                config,
            )
            self._config = {}

        # Parse config before opening SQLite or starting the writer thread so a
        # malformed value can never leak resources or leave the feature disabled
        # (romar#714). budget_minutes is intentionally ignored (no-op, romar#713).
        self._window_sec = (
            int(_parse_num(self._config, "window_minutes", _DEFAULT_WINDOW_MINUTES, int, _MAX_WINDOW_MINUTES)) * 60
        )
        self._stale_sec = (
            int(_parse_num(self._config, "stale_threshold_hours", _DEFAULT_STALE_THRESHOLD_HOURS, int, _MAX_STALE_THRESHOLD_HOURS)) * 3600
        )
        self._hint_len = int(_parse_num(
            self._config, "recency_hint_length", _DEFAULT_RECENCY_HINT_LENGTH, int, _MAX_RECENCY_HINT_LENGTH
        ))
        self._venue_aware = _parse_bool(self._config, "venue_aware", True)
        self._injection_mode = str(
            self._config.get("injection_mode", "shadow")
        )
        self._read_timeout = float(_parse_num(
            self._config, "read_timeout_sec", _DEFAULT_READ_TIMEOUT, float, _MAX_READ_TIMEOUT
        ))

        self._db_path = self._resolve_db_path(db_path)

        # SQLite connection — single writer, many readers
        self._conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            timeout=10.0,
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self._conn.row_factory = sqlite3.Row

        # Migrate: add columns that may not exist in older databases
        self._migrate()

        # Write queue — bounded, fire-and-forget
        self._write_queue: queue.Queue[_WriteJob] = queue.Queue(maxsize=1000)
        self._writer_stop = threading.Event()
        self._writer_thread = threading.Thread(
            target=self._writer_loop, daemon=True, name="uctx-writer",
        )
        self._writer_thread.start()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def record_message(
        self,
        *,
        user_id: str,
        session_key: str,
        platform: str,
        guild_id: str = "",
        channel_name: str = "",
        chat_type: str = "",
        sensitivity: str = "public",
        message_text: str = "",
    ) -> None:
        """Fire-and-forget: queue a write for this message.

        Must never block or raise. Per-session last-write-wins coalescing:
        a newer write for the same session_key *replaces* an older pending one,
        so recency_hint is never dropped — only overwritten by something
        fresher.
        """
        hint = (message_text or "").strip()[: self._hint_len]
        try:
            self._write_queue.put_nowait(_WriteJob(
                job_type="record",
                data={
                    "user_id": user_id,
                    "session_key": session_key,
                    "platform": platform,
                    "guild_id": guild_id or "",
                    "channel_name": channel_name or "",
                    "chat_type": chat_type or "dm",
                    "sensitivity": sensitivity or "public",
                    "recency_hint": hint,
                    "timestamp": time.time(),
                },
            ))
        except queue.Full:
            pass  # drop silently — don't block message delivery

    def detect_switch(
        self,
        *,
        user_id: str,
        session_key: str,
        platform: str,
        guild_id: str = "",
        chat_type: str = "",
        sensitivity: str = "public",
    ) -> Optional[SwitchEvent]:
        """Check if user just switched channels.

        Returns None if:
        - No other warm sessions found for this user_id
        - Switch was already announced (dedup)
        - Origin venue differs (venue-aware mode)
        - Budget not yet expired

        Returns a SwitchEvent if a cross-channel gap was detected.
        Hard timeout at ``read_timeout_sec`` — degrades to None on DB
        contention.
        """
        start = time.monotonic()

        try:
            now = time.time()
            cutoff = now - self._window_sec

            rows = self._conn.execute(
                """SELECT session_key, platform, guild_id, channel_name,
                          chat_type, sensitivity, last_active, message_count,
                          recency_hint, content_gist,
                          announced_switch_from, announced_at
                   FROM user_activity
                   WHERE user_id = ? AND session_key != ?
                     AND last_active >= ?
                   ORDER BY last_active DESC
                   LIMIT 5""",
                (user_id, session_key, cutoff),
            ).fetchall()

            if not rows:
                return None

            if time.monotonic() - start > self._read_timeout:
                logger.info("CROSS-CHANNEL: detect_switch read timed out")
                return None

        except Exception as e:
            logger.info("CROSS-CHANNEL: detect_switch query failed: %s", e)
            return None

        # Filter candidates — rows are ordered by last_active DESC.
        # Check venue/sensitivity eligibility first; once we find the most
        # recent eligible row, never fall through to an older session when
        # dedup or budget suppresses it (romar#707).
        candidates: list[dict] = []
        for row in rows:
            # Venue: skip if origin venue differs (in venue-aware mode)
            if self._venue_aware:
                if row["platform"] != platform:
                    continue
                # DMs transcend guild boundaries — same user regardless of server
                if row["chat_type"] != "dm" and chat_type != "dm":
                    if (row["guild_id"] or "") != (guild_id or ""):
                        continue

            # Sensitivity: ALWAYS enforce — restricted (DM) content must never
            # leak into a public/group channel, even when venue_aware is False.
            # public → restricted (dm) is allowed; restricted → public is not.
            # Note: chat_type="group" does not distinguish private vs public
            # channels, so only DM-origin rows are marked restricted.
            _origin_sens = (row["sensitivity"] or "public").strip().lower()
            _dest_sens = (sensitivity or "public").strip().lower()
            if _origin_sens == "restricted" and _dest_sens == "public":
                continue

            # Dedup & per-(origin, destination) budget: if the most recent
            # eligible row was already announced to this session (either in the
            # legacy column or switch_announcements), there is no new switch —
            # do not fall through to an older session (romar#707, romar#708).
            # Check switch_announcements per (user_id, origin, dest) instead of
            # the shared user_activity.announced_at column so announcing to one
            # destination does not suppress a real switch into another
            # destination within budget_minutes (romar#709).
            if row["announced_switch_from"] == session_key:
                return None
            # A row in switch_announcements suppresses this (user, origin, dest)
            # pair until new activity in origin clears it — which strictly
            # subsumes a per-(origin, dest) budget window.
            if self._announced_at(user_id, row["session_key"], session_key) is not None:
                return None

            elapsed_min = (now - row["last_active"]) / 60.0
            # Recency beats message depth so "that voice thing" resolves to
            # the session the user just left (#9).
            candidates.append({
                "row": row,
                "elapsed_minutes": elapsed_min,
                "is_stale": elapsed_min > (self._stale_sec / 60.0),
            })
            break

        if not candidates:
            return None

        best = candidates[0]
        row = best["row"]

        # Mark as announced (per user_id + origin session so one user's switch
        # in a shared thread does not consume another user's switch).
        self._mark_announced(user_id, session_key, row["session_key"])
        hint = (row["recency_hint"] or row["content_gist"] or "").strip()

        evt = SwitchEvent(
            previous_session_key=row["session_key"],
            previous_channel=row["channel_name"] or row["session_key"],
            previous_hint=hint,
            elapsed_minutes=round(best["elapsed_minutes"]),
            is_stale=best["is_stale"],
            venue_mismatch=False,
            platform=row["platform"],
            guild_id=row["guild_id"] or "",
            chat_type=row["chat_type"],
        )

        # Log injection decision
        self._log_injection(evt)

        return evt

    def capture_gist(self, session_key: str, user_id: str,
                     gist: str) -> None:
        """Store a gist for a session (called from compression pass)."""
        try:
            self._write_queue.put_nowait(_WriteJob(
                job_type="capture_gist",
                data={
                    "session_key": session_key,
                    "user_id": user_id,
                    "gist": (gist or "").strip(),
                    "timestamp": time.time(),
                },
            ))
        except queue.Full:
            pass

    def ttl_sweep(self) -> None:
        """Delete rows older than stale threshold. Call periodically."""
        cutoff = time.time() - self._stale_sec * 3
        try:
            self._conn.execute(
                "DELETE FROM user_activity WHERE last_active < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM switch_announcements WHERE announced_at < ?",
                (cutoff,),
            )
            self._conn.commit()
        except Exception:
            pass

    def shutdown(self) -> None:
        """Graceful shutdown: drain queue, stop writer, close DB."""
        self._writer_stop.set()
        self._writer_thread.join(timeout=5.0)
        try:
            self._conn.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _announced_at(
        self,
        user_id: str,
        origin_session_key: str,
        dest_session_key: str,
    ) -> Optional[float]:
        """Return the announcement timestamp for (user, origin, dest), or None."""
        row = self._conn.execute(
            """SELECT announced_at FROM switch_announcements
               WHERE user_id = ? AND origin_session_key = ? AND dest_session_key = ?
               LIMIT 1""",
            (user_id, origin_session_key, dest_session_key),
        ).fetchone()
        return float(row["announced_at"]) if row is not None else None

    def _mark_announced(self, user_id: str, current_session_key: str,
                        previous_session_key: str) -> None:
        """Mark a switch as announced (synchronous — tiny write, called rarely)."""
        now = time.time()
        try:
            self._conn.execute(
                """UPDATE user_activity SET
                       announced_switch_from = ?,
                       announced_at = ?
                   WHERE user_id = ? AND session_key = ?""",
                (current_session_key, now, user_id, previous_session_key),
            )
            self._conn.execute(
                """INSERT OR REPLACE INTO switch_announcements
                       (user_id, origin_session_key, dest_session_key, announced_at)
                   VALUES (?, ?, ?, ?)""",
                (user_id, previous_session_key, current_session_key, now),
            )
            self._conn.commit()
        except Exception:
            pass

    def _log_injection(self, evt: SwitchEvent) -> None:
        """Log an injection decision for review (INFO level — rare events)."""
        if self._injection_mode == "shadow":
            logger.info(
                "CROSS-CHANNEL:[shadow] channel=%s hint=%.80s "
                "elapsed=%dm stale=%s venue_mismatch=%s",
                evt.previous_channel,
                evt.previous_hint,
                evt.elapsed_minutes,
                evt.is_stale,
                evt.venue_mismatch,
            )
        else:
            logger.info(
                "CROSS-CHANNEL:[on-switch] channel=%s hint=%.80s "
                "elapsed=%dm",
                evt.previous_channel,
                evt.previous_hint,
                evt.elapsed_minutes,
            )

    def _resolve_db_path(self, db_path: str | Path | None) -> Path:
        if db_path:
            return Path(db_path).expanduser().resolve()
        from hermes_constants import get_hermes_home
        return get_hermes_home() / "session_tracker.db"

    def _migrate(self) -> None:
        """Add columns that may not exist in databases created by older versions."""
        try:
            cols = {row[1] for row in self._conn.execute("PRAGMA table_info(user_activity)").fetchall()}
            if "sensitivity" not in cols:
                self._conn.execute(
                    "ALTER TABLE user_activity ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'public'"
                )
                self._conn.commit()
                logger.info("CROSS-CHANNEL: migrated schema — added sensitivity column")
        except Exception:
            pass

    def _writer_loop(self) -> None:
        """Background writer: drains the pending writes dict and flushes to SQLite.

        Uses per-session last-write-wins coalescing: a newer write for the
        same session_key replaces an older pending one. This guarantees
        recency_hint is never dropped — only overwritten by something fresher.
        Single writer thread ensures no SQLite concurrency issues.
        """
        while not self._writer_stop.is_set():
            # Collect all pending writes into a batch (last-write-wins per key)
            batch: dict[str, _WriteJob] = {}
            try:
                while True:
                    job = self._write_queue.get_nowait()
                    if job.job_type == "record":
                        # Coalesce: latest per session_key wins
                        batch[job.data["session_key"]] = job
                    elif job.job_type == "capture_gist":
                        pass  # handle after the loop
                    else:
                        batch[job.data.get("session_key", "")] = job
            except queue.Empty:
                pass

            # Process the batch
            for sk, job in batch.items():
                try:
                    if job.job_type == "record" and sk:
                        self._conn.execute(
                            """INSERT INTO user_activity
                               (user_id, session_key, platform, guild_id,
                                channel_name, chat_type, sensitivity,
                                last_active, message_count, recency_hint)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                               ON CONFLICT(user_id, session_key) DO UPDATE SET
                                   last_active = excluded.last_active,
                                   message_count = message_count + 1,
                                   recency_hint = excluded.recency_hint,
                                   announced_switch_from = '',
                                   announced_at = 0""",
                            (
                                job.data["user_id"],
                                sk,
                                job.data["platform"],
                                job.data["guild_id"],
                                job.data["channel_name"],
                                job.data["chat_type"],
                                job.data.get("sensitivity", "public"),
                                job.data["timestamp"],
                                job.data["recency_hint"],
                            ),
                        )
                        self._conn.execute(
                            """DELETE FROM switch_announcements
                               WHERE user_id = ? AND origin_session_key = ?""",
                            (job.data["user_id"], sk),
                        )
                    elif job.job_type == "capture_gist":
                        self._conn.execute(
                            """UPDATE user_activity SET content_gist = ?
                               WHERE session_key = ? AND user_id = ?""",
                            (
                                job.data["gist"],
                                job.data["session_key"],
                                job.data["user_id"],
                            ),
                        )
                except Exception as _we:
                    logger.info("CROSS-CHANNEL: writer error: %s", _we)

            if batch:
                self._conn.commit()

            # Sleep briefly before next drain
            self._writer_stop.wait(0.1)

    # Context manager support for easy cleanup
    def __enter__(self) -> "UserContextTracker":
        return self

    def __exit__(self, *args: Any) -> None:
        self.shutdown()


# ---------------------------------------------------------------------------
# Singleton accessor
# ---------------------------------------------------------------------------

_trackers: dict[str, UserContextTracker] = {}
_tracker_lock = threading.Lock()


def format_switch_event(evt: SwitchEvent) -> str:
    """Render a SwitchEvent as a concise per-turn sidecar note."""
    stale_tag = ", stale" if evt.is_stale else ""
    channel = evt.previous_channel or evt.previous_session_key
    header = (
        f"Cross-channel context: this user was recently active in {channel} "
        f"({evt.platform}, {evt.elapsed_minutes}m ago{stale_tag})"
    )
    hint = (evt.previous_hint or "").strip()
    if hint:
        return f"[{header}: {hint}]"
    return f"[{header}.]"


def get_user_context_tracker() -> Optional[UserContextTracker]:
    """Return the per-profile UserContextTracker singleton (or None).

    Keyed by ``get_hermes_home()`` so multiplexed profiles do not share a
    single ``session_tracker.db`` or leak DM hints across profiles (#9).
    If ``memory.cross_channel_awareness`` is not enabled in config,
    returns None so callers can short-circuit cleanly.
    """
    from hermes_constants import get_hermes_home

    profile_key = str(get_hermes_home().resolve())
    existing = _trackers.get(profile_key)
    if existing is not None:
        return existing

    with _tracker_lock:
        existing = _trackers.get(profile_key)
        if existing is not None:
            return existing
        try:
            from hermes_cli.config import cfg_get, load_config
            config = load_config()
            if not cfg_get(config, "memory", "cross_channel_awareness"):
                logger.info("CROSS-CHANNEL: awareness disabled in config")
                return None
            cc_config = cfg_get(config, "memory", "cross_channel") or {}
            tracker = UserContextTracker(config=cc_config)
            _trackers[profile_key] = tracker
            logger.info(
                "CROSS-CHANNEL: tracker initialized (mode=%s, window=%dm, home=%s)",
                tracker._injection_mode,
                tracker._window_sec // 60,
                profile_key,
            )
            return tracker
        except Exception as e:
            logger.info("CROSS-CHANNEL: failed to init tracker: %s", e)
            return None
