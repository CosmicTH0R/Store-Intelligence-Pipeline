"""
analytics_service/main.py
──────────────────────────
Analytics Service entry point — Stage B of the Store Intelligence Pipeline.

Startup Sequence
----------------
1. Load config and validate.
2. Wait for cv-service sentinel file (is_service_ready checks /db/.cv-service_ready).
3. Ensure POS CSV exists (generate sample if not).
4. Ingest POS CSV → pos_transactions table.
5. Run SessionEngine.process_all() → builds sessions from entrance events.
6. Run classify_sessions() → tags sessions as visitor/staff.
7. Write analytics-service sentinel → api-gateway can start.
8. Enter polling loop: re-run session engine + classifier every POLL_INTERVAL_SECONDS
   to handle any new events (supports live RTSP / long-running video scenarios).
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, "/app")

from shared.config import Config, ConfigError
from shared.db import (
    initialize_schema,
    upsert_pipeline_status,
    mark_service_ready,
    is_service_ready,
)
from shared.logger import get_logger
from analytics_service.pos_ingestor import ensure_pos_csv, ingest_pos_csv
from analytics_service.session_engine import SessionEngine
from analytics_service.staff_classifier import classify_sessions

log = get_logger(__name__, service_name="analytics-service")

SERVICE_NAME  = "analytics-service"
CV_SERVICE    = "cv-service"


def _wait_for_cv(db_path: str, poll_secs: int = 3, timeout_secs: int = 600) -> None:
    """Block until the cv-service sentinel file appears."""
    log.info("waiting_for_cv_service", timeout_secs=timeout_secs)
    elapsed = 0
    while not is_service_ready(db_path, CV_SERVICE):
        if elapsed >= timeout_secs:
            raise TimeoutError(
                f"cv-service did not become ready within {timeout_secs}s"
            )
        time.sleep(poll_secs)
        elapsed += poll_secs
        if elapsed % 30 == 0:
            log.info("still_waiting_for_cv_service", elapsed_secs=elapsed)
    log.info("cv_service_ready_detected")


def main() -> None:
    log.info("analytics_service_starting", service=SERVICE_NAME)

    # ── 1. Config ─────────────────────────────────────────────────────────────
    try:
        cfg = Config.from_env()
        cfg.validate()
    except ConfigError as exc:
        log.error("config_validation_failed", error=str(exc))
        sys.exit(1)

    db_path  = cfg.db_path
    csv_path = cfg.pos_csv_path

    # ── 2. Wait for CV service ────────────────────────────────────────────────
    try:
        _wait_for_cv(db_path)
    except TimeoutError as exc:
        log.error("cv_service_timeout", error=str(exc))
        upsert_pipeline_status(db_path, SERVICE_NAME, "error", str(exc))
        sys.exit(1)

    upsert_pipeline_status(db_path, SERVICE_NAME, "starting", "CV service ready — ingesting POS")

    # ── 3. POS CSV ────────────────────────────────────────────────────────────
    try:
        actual_csv_path = ensure_pos_csv(csv_path, store_date=cfg.store_date)
        n_invoices = ingest_pos_csv(
            actual_csv_path, db_path,
            invoice_col=cfg.pos_invoice_column,
            time_col=cfg.pos_time_column,
            gmv_col=cfg.pos_gmv_column,
        )
    except Exception as exc:
        log.error("pos_ingest_failed", error=str(exc), exc_info=True)
        upsert_pipeline_status(db_path, SERVICE_NAME, "error", f"POS ingest failed: {exc}")
        sys.exit(1)

    log.info("pos_ingest_complete", unique_invoices=n_invoices)
    upsert_pipeline_status(
        db_path, SERVICE_NAME, "running",
        f"POS loaded ({n_invoices} invoices) — building sessions",
    )

    # ── 4 & 5. Session engine + staff classification ──────────────────────────
    try:
        engine = SessionEngine(db_path, grace_window_seconds=cfg.grace_window_seconds)
        created, merged = engine.process_all()

        result = classify_sessions(
            db_path,
            min_crossings=cfg.staff_min_crossings,
            min_dwell_hours=cfg.staff_min_dwell_hours,
        )
    except Exception as exc:
        log.error("session_processing_failed", error=str(exc), exc_info=True)
        upsert_pipeline_status(db_path, SERVICE_NAME, "error", f"Session processing failed: {exc}")
        sys.exit(1)

    log.info(
        "initial_processing_complete",
        sessions_created=created,
        reentries_merged=merged,
        staff_classified=result.staff_count,
        visitors_classified=result.visitor_count,
    )

    upsert_pipeline_status(
        db_path, SERVICE_NAME, "running",
        f"Sessions built: {result.visitor_count} visitors, {result.staff_count} staff",
        events_emitted=created,
        last_event_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    # ── 6. Write sentinel → api-gateway can start ────────────────────────────
    mark_service_ready(db_path, SERVICE_NAME)
    log.info("analytics_service_ready_sentinel_written")

    # ── 7. Polling loop (handles live/streaming video scenarios) ─────────────
    log.info(
        "analytics_service_entering_poll_loop",
        poll_interval_secs=cfg.poll_interval_seconds,
        note="Re-runs session engine periodically to catch new events",
    )
    while True:
        time.sleep(cfg.poll_interval_seconds)
        try:
            engine2 = SessionEngine(db_path, grace_window_seconds=cfg.grace_window_seconds)
            engine2.process_all()
            classify_sessions(
                db_path,
                min_crossings=cfg.staff_min_crossings,
                min_dwell_hours=cfg.staff_min_dwell_hours,
            )
            upsert_pipeline_status(
                db_path, SERVICE_NAME, "running",
                "Polling for new events",
                last_event_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
        except Exception as exc:
            log.warning("poll_loop_error", error=str(exc))


if __name__ == "__main__":
    main()
