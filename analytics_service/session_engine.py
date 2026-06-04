"""
analytics_service/session_engine.py
─────────────────────────────────────
Deduplicates raw tracking events into visitor sessions.

Algorithm
---------
Events are fetched from ``tracking_events`` WHERE zone_id='entrance',
ordered by timestamp ASC.  This is the ONLY zone used for session counting
(one camera = one source of truth for visitor entry/exit).

State machine per entity_id:

    ┌──────────┐  entrance/enter   ┌──────────┐
    │  NO      │ ──────────────► │  ACTIVE  │ ◄─── re-enter within grace window
    │ SESSION  │                  └────┬─────┘
    └──────────┘                       │ entrance/exit
                                       ▼
                                 ┌──────────┐
                                 │  GRACE   │  (GRACE_WINDOW_SECONDS)
                                 │  PERIOD  │
                                 └────┬─────┘
                                      │ TTL expires
                                      ▼
                                 ┌──────────┐
                                 │  CLOSED  │
                                 └──────────┘

Edge Cases Handled
------------------
* Re-entry within grace window → single session (entrance_crossings + 1)
* Re-entry AFTER grace window expires → new session, old session finalized
* Multiple entrance/enter events with no exit (e.g., camera reset) → 
  entrance_crossings incremented, session remains active
* Events from non-entrance cameras → ignored by session engine
  (those cameras contribute to funnel aggregate counts only)
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from shared.db import db_connection, get_connection
from shared.logger import get_logger

log = get_logger(__name__)

_TS_FORMATS = [
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
]


def _parse_ts(ts_str: str) -> datetime:
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(ts_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unrecognised timestamp format: {ts_str!r}")


def _fmt_ts(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ─────────────────────────────────────────────────────────────────────────────
# In-memory session state
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class _Session:
    session_id:         str
    entity_id:          int
    start_time:         datetime
    end_time:           Optional[datetime]  = None
    entity_type:        str                 = "unknown"
    zones_visited:      list[str]           = field(default_factory=list)
    entrance_crossings: int                 = 1
    total_dwell_secs:   float               = 0.0
    status:             str                 = "active"     # active | grace_period | closed
    grace_start:        Optional[datetime]  = None
    last_enter_time:    Optional[datetime]  = None  # tracks entrance entry for dwell calc

    def to_db_row(self) -> dict:
        return {
            "session_id":         self.session_id,
            "entity_id":          self.entity_id,
            "start_time":         _fmt_ts(self.start_time),
            "end_time":           _fmt_ts(self.end_time),
            "entity_type":        self.entity_type,
            "zones_visited":      json.dumps(self.zones_visited),
            "entrance_crossings": self.entrance_crossings,
            "total_dwell_secs":   round(self.total_dwell_secs, 1),
            "status":             self.status,
            "grace_start":        _fmt_ts(self.grace_start),
        }


# ─────────────────────────────────────────────────────────────────────────────
# Session Engine
# ─────────────────────────────────────────────────────────────────────────────

class SessionEngine:
    """
    Processes zone-crossing events from the entrance camera and maintains
    a deduplicated session per entity.

    Parameters
    ----------
    db_path:              SQLite database path.
    grace_window_seconds: Re-entry window before a session is considered new.
    """

    _UPSERT_SQL = """
        INSERT INTO sessions
            (session_id, entity_id, start_time, end_time, entity_type,
             zones_visited, entrance_crossings, total_dwell_secs,
             status, grace_start, updated_at)
        VALUES
            (:session_id, :entity_id, :start_time, :end_time, :entity_type,
             :zones_visited, :entrance_crossings, :total_dwell_secs,
             :status, :grace_start, strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        ON CONFLICT(entity_id) DO UPDATE SET
            session_id         = excluded.session_id,
            end_time           = excluded.end_time,
            entity_type        = excluded.entity_type,
            zones_visited      = excluded.zones_visited,
            entrance_crossings = excluded.entrance_crossings,
            total_dwell_secs   = excluded.total_dwell_secs,
            status             = excluded.status,
            grace_start        = excluded.grace_start,
            updated_at         = strftime('%Y-%m-%dT%H:%M:%SZ','now')
    """

    def __init__(self, db_path: str, grace_window_seconds: int = 300) -> None:
        self._db_path = db_path
        self._grace_window = grace_window_seconds
        self._sessions: dict[int, _Session] = {}   # entity_id → live session
        self._dirty: set[int] = set()              # entity_ids with pending DB writes

    def process_all(self) -> tuple[int, int]:
        """
        Read ALL entrance-zone events from the DB and build sessions.

        Returns
        -------
        (sessions_created, reentries_merged)
        """
        conn = get_connection(self._db_path)
        try:
            rows = conn.execute(
                """
                SELECT event_id, timestamp, entity_id, zone_id, action,
                       confidence, frame_no
                FROM   tracking_events
                WHERE  zone_id = 'entrance'
                ORDER  BY timestamp ASC
                """
            ).fetchall()
        finally:
            conn.close()

        log.info("session_engine_processing_events", count=len(rows))

        sessions_created = 0
        reentries_merged = 0

        for row in rows:
            eid    = row["entity_id"]
            ts     = _parse_ts(row["timestamp"])
            action = row["action"]

            if action == "enter":
                result = self._handle_enter(eid, ts)
                if result == "created":
                    sessions_created += 1
                elif result == "reentry":
                    reentries_merged += 1
            elif action == "exit":
                self._handle_exit(eid, ts)

        # Finalise any sessions still in active/grace_period state
        now = datetime.utcnow()
        for eid, sess in self._sessions.items():
            if sess.status in ("active", "grace_period"):
                self._close_session(sess, now)
                self._dirty.add(eid)

        # Persist all sessions
        self._flush_all()

        log.info(
            "session_engine_complete",
            sessions_created=sessions_created,
            reentries_merged=reentries_merged,
            total_sessions=len(self._sessions),
        )
        return sessions_created, reentries_merged

    # ── state machine handlers ─────────────────────────────────────────────

    def _handle_enter(self, eid: int, ts: datetime) -> str:
        """Returns 'created' | 'reentry' | 'extended'."""
        if eid not in self._sessions:
            # Brand new entity
            self._sessions[eid] = _Session(
                session_id=str(uuid.uuid4()),
                entity_id=eid,
                start_time=ts,
                last_enter_time=ts,
                status="active",
            )
            self._dirty.add(eid)
            return "created"

        sess = self._sessions[eid]

        if sess.status == "grace_period":
            elapsed = (ts - sess.grace_start).total_seconds()
            if elapsed <= self._grace_window:
                # ── RE-ENTRY within grace window ─────────────────────────
                log.info(
                    "reentry_merged",
                    entity_id=eid,
                    elapsed_secs=round(elapsed, 1),
                    grace_window=self._grace_window,
                )
                sess.status = "active"
                sess.grace_start = None
                sess.last_enter_time = ts
                sess.entrance_crossings += 1
                self._dirty.add(eid)
                return "reentry"
            else:
                # Grace period expired → close old session, create new one
                self._close_session(sess, sess.grace_start)
                self._flush_entity(eid)
                self._sessions[eid] = _Session(
                    session_id=str(uuid.uuid4()),
                    entity_id=eid,
                    start_time=ts,
                    last_enter_time=ts,
                    status="active",
                )
                self._dirty.add(eid)
                return "created"

        elif sess.status == "active":
            # Additional entrance/enter without prior exit (edge case: camera skip)
            sess.entrance_crossings += 1
            sess.last_enter_time = ts
            self._dirty.add(eid)
            return "extended"

        # closed → treat as new
        self._sessions[eid] = _Session(
            session_id=str(uuid.uuid4()),
            entity_id=eid,
            start_time=ts,
            last_enter_time=ts,
            status="active",
        )
        self._dirty.add(eid)
        return "created"

    def _handle_exit(self, eid: int, ts: datetime) -> None:
        if eid not in self._sessions:
            return   # Exit with no corresponding enter → ignore

        sess = self._sessions[eid]
        if sess.status == "active":
            sess.status = "grace_period"
            sess.grace_start = ts
            # Accumulate dwell time
            if sess.last_enter_time:
                sess.total_dwell_secs += (ts - sess.last_enter_time).total_seconds()
                sess.last_enter_time = None
            self._dirty.add(eid)

    def _close_session(self, sess: _Session, end_ts: datetime) -> None:
        if sess.status == "active" and sess.last_enter_time:
            sess.total_dwell_secs += (end_ts - sess.last_enter_time).total_seconds()
        sess.end_time = end_ts
        sess.status   = "closed"

    # ── DB persistence ─────────────────────────────────────────────────────

    def _flush_all(self) -> None:
        if not self._sessions:
            return
        rows = [sess.to_db_row() for sess in self._sessions.values()]
        with db_connection(self._db_path) as conn:
            conn.executemany(self._UPSERT_SQL, rows)
        log.info("sessions_persisted", count=len(rows))
        self._dirty.clear()

    def _flush_entity(self, eid: int) -> None:
        if eid not in self._sessions:
            return
        row = self._sessions[eid].to_db_row()
        with db_connection(self._db_path) as conn:
            conn.execute(self._UPSERT_SQL, row)
        self._dirty.discard(eid)
