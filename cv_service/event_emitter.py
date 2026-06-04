"""
cv_service/event_emitter.py
────────────────────────────
Batched, thread-safe SQLite event writer for the CV pipeline.

Design
------
The YOLO + ByteTrack processing loop runs at video frame rate (potentially
25–30 fps per camera × 5 cameras = 125–150 frame-evaluation cycles/sec).
Committing a DB transaction per event would create severe lock contention.

Instead, EventEmitter buffers events in memory and flushes to SQLite either:
  - When the buffer reaches BATCH_SIZE events, OR
  - When flush() is called explicitly (end-of-camera / end-of-day).

All emitted events also print as structured JSON to stdout so they appear
in `docker compose logs cv-service` in real time.
"""

from __future__ import annotations

import threading
from typing import Any

from shared.db import db_connection
from shared.logger import get_logger

log = get_logger(__name__)


class EventEmitter:
    """
    Buffers tracking events and batch-inserts them into ``tracking_events``.

    Thread-safe: multiple camera threads can share one emitter instance,
    or each can have its own.  The internal lock serialises buffer access.

    Parameters
    ----------
    db_path:    Absolute path to the SQLite database.
    batch_size: Flush to DB after this many buffered events (default 200).
    """

    _INSERT_SQL = """
        INSERT OR IGNORE INTO tracking_events
            (event_id, timestamp, entity_id, camera_id, zone_id, action,
             confidence, bbox_x, bbox_y, bbox_w, bbox_h, frame_no)
        VALUES
            (:event_id, :timestamp, :entity_id, :camera_id, :zone_id, :action,
             :confidence, :bbox_x, :bbox_y, :bbox_w, :bbox_h, :frame_no)
    """

    def __init__(self, db_path: str, batch_size: int = 1) -> None:
        self._db_path = db_path
        self._batch_size = batch_size
        self._buffer: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._total_emitted = 0

    def emit(self, event: dict[str, Any]) -> None:
        """
        Accept one event dict and emit it.

        Structured JSON is logged immediately to stdout for observability.
        DB write is deferred until the buffer reaches batch_size.
        """
        log.info(
            "tracking_event",
            event_id=event["event_id"],
            entity_id=event["entity_id"],
            camera_id=event.get("camera_id", "unknown"),
            zone_id=event["zone_id"],
            action=event["action"],
            confidence=event.get("confidence"),
        )

        with self._lock:
            self._buffer.append(event)
            if len(self._buffer) >= self._batch_size:
                self._flush_locked()

    def emit_many(self, events: list[dict[str, Any]]) -> None:
        """Bulk-emit a list of events (used by simulation on startup)."""
        if not events:
            return
        with self._lock:
            self._buffer.extend(events)
            # Flush in batch_size chunks to avoid holding the lock too long
            while len(self._buffer) >= self._batch_size:
                self._flush_locked()

        # Log a summary rather than one log line per event for large batches
        log.info(
            "bulk_events_queued",
            count=len(events),
            total_buffered=len(self._buffer),
        )

    def flush(self) -> int:
        """Force-write all buffered events to the DB. Returns count flushed."""
        with self._lock:
            return self._flush_locked()

    @property
    def total_emitted(self) -> int:
        return self._total_emitted

    # ── private ───────────────────────────────────────────────────────────────

    def _flush_locked(self) -> int:
        """Write buffer to DB. MUST be called with self._lock held."""
        if not self._buffer:
            return 0

        batch = self._buffer[:]
        self._buffer.clear()

        try:
            with db_connection(self._db_path) as conn:
                conn.executemany(self._INSERT_SQL, batch)
            count = len(batch)
            self._total_emitted += count
            log.info(
                "events_flushed_to_db",
                count=count,
                total_emitted=self._total_emitted,
            )
            return count
        except Exception as exc:
            # Re-queue failed events so they aren't lost
            self._buffer = batch + self._buffer
            log.error(
                "event_flush_failed",
                error=str(exc),
                re_queued=len(batch),
            )
            return 0
