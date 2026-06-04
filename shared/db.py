"""
shared/db.py
────────────
SQLite database layer for the Store Intelligence Pipeline.

Design Principles
-----------------
*  WAL mode — enables concurrent readers + one writer without blocking.
   The cv-service writes tracking_events while the analytics-service reads
   them, and the api-gateway reads sessions — all simultaneously.

*  Per-call connections — each function call creates and owns its connection.
   Callers use ``with db_connection(cfg) as conn:`` for automatic cleanup.
   This is the safest pattern for multi-process/multi-thread SQLite access
   without a connection pool.

*  Schema idempotence — ``initialize_schema()`` uses ``CREATE TABLE IF NOT
   EXISTS`` and ``CREATE INDEX IF NOT EXISTS`` so it is safe to call on every
   service startup, even if the DB already exists.

*  Sentinel-based service coordination — the ``mark_service_ready()`` and
   ``is_service_ready()`` helpers write/check a filesystem sentinel file
   (``/db/.<service>_ready``) rather than a DB row.  This avoids circular
   dependency where a service needs a DB that requires another service to
   have written to it first.

*  Graceful degradation — ``get_pipeline_health()`` returns a composite
   health dict that the API layer uses to set ``pipeline_status`` without
   ever blocking or crashing.

Tables
------
tracking_events
    Raw zone-crossing events emitted by the CV service.  One row per event.
    Append-only (never updated, never deleted during normal operation).

sessions
    Deduplicated visitor/staff sessions computed by the analytics service.
    The session engine upserts rows here as it processes events.

pos_transactions
    One row per unique invoice from the POS CSV.  Loaded at analytics
    service startup.

pipeline_status
    Key-value health table updated by each service at regular intervals.
    Provides the api-gateway with a live view of upstream service health.

camera_registry
    One row per discovered camera file.  Populated by the cv-service at
    startup after auto-discovery; used by the api-gateway to expose camera
    metadata in /metrics.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator

from shared.logger import get_logger

log = get_logger(__name__, service_name=os.environ.get("SERVICE_NAME", "db"))

# ─────────────────────────────────────────────────────────────────────────────
# DDL — table definitions
# ─────────────────────────────────────────────────────────────────────────────

_DDL = """
-- ── tracking_events ──────────────────────────────────────────────────────
-- Append-only log of every zone-crossing event emitted by the CV pipeline.
-- One row = one physical "enter" or "exit" crossing detected on any camera.
CREATE TABLE IF NOT EXISTS tracking_events (
    event_id    TEXT    NOT NULL,           -- UUID v4, globally unique
    timestamp   TEXT    NOT NULL,           -- ISO-8601 with ms, UTC
    entity_id   INTEGER NOT NULL,           -- ByteTrack stable ID (per-camera)
    camera_id   TEXT    NOT NULL DEFAULT 'unknown',
                                            -- maps to camera_registry.camera_id
    zone_id     TEXT    NOT NULL,           -- matches a key in zones.json
    action      TEXT    NOT NULL            -- 'enter' | 'exit'
                        CHECK (action IN ('enter', 'exit')),
    confidence  REAL,                       -- detection confidence [0.0–1.0]
    bbox_x      INTEGER,                    -- bounding box top-left x (pixels)
    bbox_y      INTEGER,                    -- bounding box top-left y (pixels)
    bbox_w      INTEGER,                    -- bounding box width (pixels)
    bbox_h      INTEGER,                    -- bounding box height (pixels)
    frame_no    INTEGER,                    -- source frame index (auditability)
    created_at  TEXT    NOT NULL            -- DB insert time, UTC
                        DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (event_id)
);

CREATE INDEX IF NOT EXISTS idx_te_entity_ts
    ON tracking_events (entity_id, timestamp);

CREATE INDEX IF NOT EXISTS idx_te_zone_action
    ON tracking_events (zone_id, action);

CREATE INDEX IF NOT EXISTS idx_te_camera
    ON tracking_events (camera_id);

CREATE INDEX IF NOT EXISTS idx_te_timestamp
    ON tracking_events (timestamp);

-- ── sessions ──────────────────────────────────────────────────────────────
-- One row per deduplicated visitor/staff session.
-- Updated in-place by the analytics service as events are processed.
-- A single entity that re-enters within the grace window keeps ONE row here.
CREATE TABLE IF NOT EXISTS sessions (
    session_id          TEXT    NOT NULL,   -- UUID v4
    entity_id           INTEGER NOT NULL,   -- matches tracking_events.entity_id
    primary_camera_id   TEXT,               -- camera where entity first seen
    start_time          TEXT    NOT NULL,   -- session open timestamp (UTC)
    end_time            TEXT,               -- session close timestamp; NULL = still active
    entity_type         TEXT    NOT NULL    -- 'visitor' | 'staff' | 'unknown'
                                DEFAULT 'unknown'
                                CHECK (entity_type IN ('visitor', 'staff', 'unknown')),
    zones_visited       TEXT    NOT NULL    -- JSON array of zone_ids in visit order
                                DEFAULT '[]',
    entrance_crossings  INTEGER NOT NULL    -- total entrance enter events merged
                                DEFAULT 1,
    total_dwell_secs    REAL    NOT NULL    -- cumulative in-store time (seconds)
                                DEFAULT 0.0,
    status              TEXT    NOT NULL    -- 'active' | 'grace_period' | 'closed'
                                DEFAULT 'active'
                                CHECK (status IN ('active', 'grace_period', 'closed')),
    grace_start         TEXT,               -- timestamp when grace period began
    updated_at          TEXT    NOT NULL
                                DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (session_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_entity
    ON sessions (entity_id);               -- one active session per entity

CREATE INDEX IF NOT EXISTS idx_sessions_type_status
    ON sessions (entity_type, status);

CREATE INDEX IF NOT EXISTS idx_sessions_start
    ON sessions (start_time);

-- ── pos_transactions ──────────────────────────────────────────────────────
-- One row per unique invoice_number from the POS CSV.
-- Multi-item orders are collapsed: qty and values are summed.
CREATE TABLE IF NOT EXISTS pos_transactions (
    invoice_number  TEXT    NOT NULL,       -- unique billing document ID
    order_id        TEXT,                   -- may differ per line item; first seen
    order_time      TEXT,                   -- transaction timestamp (UTC or local)
    customer_name   TEXT,
    salesperson     TEXT,
    total_gmv       REAL,                   -- sum of GMV across all line items
    total_nmv       REAL,                   -- sum of NMV across all line items
    total_qty       INTEGER,                -- sum of qty across all line items
    line_item_count INTEGER NOT NULL        -- number of raw CSV rows collapsed
                            DEFAULT 1,
    skus            TEXT    NOT NULL        -- JSON array of SKUs on this invoice
                            DEFAULT '[]',
    created_at      TEXT    NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (invoice_number)
);

CREATE INDEX IF NOT EXISTS idx_pos_order_time
    ON pos_transactions (order_time);

-- ── pipeline_status ───────────────────────────────────────────────────────
-- Lightweight health signalling table.  Each service upserts its own row.
-- The api-gateway reads this to decide pipeline_status ('active'|'degraded').
CREATE TABLE IF NOT EXISTS pipeline_status (
    service         TEXT    NOT NULL,       -- 'cv-service' | 'analytics-service'
    status          TEXT    NOT NULL        -- 'starting' | 'running' | 'complete' | 'error'
                            CHECK (status IN ('starting', 'running', 'complete', 'error')),
    detail          TEXT,                   -- human-readable status message
    events_emitted  INTEGER NOT NULL DEFAULT 0,
    last_event_at   TEXT,                   -- timestamp of most recent event/update
    updated_at      TEXT    NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (service)
);

-- ── camera_registry ───────────────────────────────────────────────────────
-- Populated by the cv-service at startup after auto-discovery.
CREATE TABLE IF NOT EXISTS camera_registry (
    camera_id       TEXT    NOT NULL,       -- slug derived from filename
    zone_id         TEXT    NOT NULL,       -- matched zone (or 'unknown')
    file_path       TEXT    NOT NULL,       -- absolute path inside container
    file_name       TEXT    NOT NULL,       -- original filename
    status          TEXT    NOT NULL        -- 'active' | 'missing' | 'error'
                            CHECK (status IN ('active', 'missing', 'error')),
    registered_at   TEXT    NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (camera_id)
);
"""


# ─────────────────────────────────────────────────────────────────────────────
# Connection helpers
# ─────────────────────────────────────────────────────────────────────────────

def _apply_pragmas(conn: sqlite3.Connection) -> None:
    """
    Apply performance and safety pragmas to a freshly opened connection.

    WAL mode allows concurrent readers while a single writer is active,
    which is our primary use-case (cv writes events; analytics reads them).
    NORMAL synchronous mode is a safe middle ground: durable enough, but
    not as slow as FULL mode.
    """
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA cache_size=-8000;")   # 8 MB page cache
    conn.row_factory = sqlite3.Row


@contextmanager
def db_connection(db_path: str) -> Generator[sqlite3.Connection, None, None]:
    """
    Context manager that yields an open, pragma-configured SQLite connection.

    The connection is committed and closed on normal exit; rolled back and
    closed on exception.  Never hold a connection open across I/O waits or
    thread boundaries — open a fresh one instead.

    Parameters
    ----------
    db_path:
        Absolute filesystem path to the SQLite file.  The parent directory
        must already exist (created by the Docker volume mount).

    Yields
    ------
    sqlite3.Connection
        Configured with WAL mode, row_factory, and standard pragmas.

    Example
    -------
    >>> with db_connection("/db/store.db") as conn:
    ...     rows = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()
    """
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        _apply_pragmas(conn)
        yield conn
        conn.commit()
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()


def get_connection(db_path: str) -> sqlite3.Connection:
    """
    Return a raw open connection for callers that manage their own lifecycle.

    **Prefer** the ``db_connection`` context manager.  Use this only when
    a long-lived connection is explicitly required (e.g., the analytics
    service's main processing loop).

    The caller is responsible for calling ``.commit()`` / ``.rollback()``
    and ``.close()``.
    """
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
    _apply_pragmas(conn)
    return conn


# ─────────────────────────────────────────────────────────────────────────────
# Schema initialisation
# ─────────────────────────────────────────────────────────────────────────────

def initialize_schema(db_path: str) -> None:
    """
    Create all tables and indexes if they do not already exist.

    Safe to call multiple times — all DDL statements use ``IF NOT EXISTS``.
    Logs a structured event on success so the startup sequence is traceable
    in container logs.

    Parameters
    ----------
    db_path:
        Absolute path to the SQLite file.  Created automatically by SQLite
        if it does not exist; parent directory must be present.

    Raises
    ------
    sqlite3.OperationalError
        If the DB file is not writable (e.g., permissions, disk full).
    """
    log.info(
        "initializing_db_schema",
        db_path=db_path,
        tables=[
            "tracking_events",
            "sessions",
            "pos_transactions",
            "pipeline_status",
            "camera_registry",
        ],
    )
    with db_connection(db_path) as conn:
        conn.executescript(_DDL)

    log.info("db_schema_ready", db_path=db_path)


# ─────────────────────────────────────────────────────────────────────────────
# Pipeline status helpers
# ─────────────────────────────────────────────────────────────────────────────

def upsert_pipeline_status(
    db_path: str,
    service: str,
    status: str,
    detail: str = "",
    events_emitted: int = 0,
    last_event_at: str | None = None,
) -> None:
    """
    Upsert the health row for *service* in the ``pipeline_status`` table.

    Parameters
    ----------
    db_path:    Path to the SQLite file.
    service:    Service identifier (e.g. ``"cv-service"``).
    status:     One of ``"starting" | "running" | "complete" | "error"``.
    detail:     Human-readable status message (appears in /metrics response).
    events_emitted:
                Running count of events produced/consumed by this service.
    last_event_at:
                ISO-8601 timestamp of the most recent event handled.
    """
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO pipeline_status
                (service, status, detail, events_emitted, last_event_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(service) DO UPDATE SET
                status         = excluded.status,
                detail         = excluded.detail,
                events_emitted = excluded.events_emitted,
                last_event_at  = COALESCE(excluded.last_event_at, pipeline_status.last_event_at),
                updated_at     = excluded.updated_at
            """,
            (service, status, detail, events_emitted, last_event_at, now_utc),
        )

    log.info(
        "pipeline_status_updated",
        service=service,
        status=status,
        events_emitted=events_emitted,
    )


def get_pipeline_health(db_path: str) -> dict:
    """
    Return a health snapshot for ALL registered services.

    This is the source of truth for the ``pipeline_status`` field returned
    by ``GET /metrics`` and ``GET /funnel``.  It never raises — on any DB
    error it returns a safe ``"degraded"`` response so the API layer can
    still serve cached data.

    Returns
    -------
    dict with keys:
        ``overall``: ``"active"`` | ``"degraded"``
        ``services``: list of per-service status dicts
        ``last_checked``: UTC ISO-8601 timestamp
    """
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with db_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT service, status, detail, events_emitted, last_event_at, updated_at "
                "FROM pipeline_status"
            ).fetchall()

        services = [dict(r) for r in rows]
        error_states = {"error"}
        overall = (
            "degraded"
            if any(s["status"] in error_states for s in services)
            else "active"
        )
        return {
            "overall": overall,
            "services": services,
            "last_checked": now_utc,
        }
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "pipeline_health_check_failed",
            error=str(exc),
            fallback="degraded",
        )
        return {
            "overall": "degraded",
            "services": [],
            "last_checked": now_utc,
            "error": str(exc),
        }


# ─────────────────────────────────────────────────────────────────────────────
# Sentinel file helpers (service coordination without circular DB deps)
# ─────────────────────────────────────────────────────────────────────────────

def _sentinel_path(db_path: str, service: str) -> Path:
    """Return the sentinel file path for *service* in the same dir as the DB."""
    db_dir = Path(db_path).parent
    return db_dir / f".{service}_ready"


def mark_service_ready(db_path: str, service: str) -> None:
    """
    Write a sentinel file to signal that *service* has completed its
    initial processing and is ready for downstream services.

    The file path is ``<db_dir>/.<service>_ready``.  Docker Compose health
    checks poll for this file using a lightweight Python one-liner.

    Parameters
    ----------
    db_path:    Path to SQLite DB (used to derive the sentinel directory).
    service:    Short service name, e.g. ``"cv-service"``.
    """
    sentinel = _sentinel_path(db_path, service)
    sentinel.write_text(
        datetime.now(timezone.utc).isoformat(),
        encoding="utf-8",
    )
    log.info("service_ready_sentinel_written", service=service, path=str(sentinel))


def is_service_ready(db_path: str, service: str) -> bool:
    """Return True if the sentinel file for *service* exists."""
    return _sentinel_path(db_path, service).exists()


def clear_sentinels(db_path: str) -> None:
    """
    Remove all sentinel files in the DB directory.

    Called at CV service startup to ensure a clean run when containers
    are restarted without pruning the named volume.
    """
    db_dir = Path(db_path).parent
    removed = []
    for f in db_dir.glob(".*_ready"):
        f.unlink(missing_ok=True)
        removed.append(f.name)
    if removed:
        log.info("sentinels_cleared", files=removed)
