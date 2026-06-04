"""
analytics_service/staff_classifier.py
───────────────────────────────────────
Post-processing heuristic classifier to tag entity sessions as 'staff'.

Strategy: 2-of-3 Independent Heuristic Signals
------------------------------------------------
No single signal is reliable enough on its own (a customer who browses
for hours could trip the dwell-time threshold; a curious visitor might
re-enter twice near closing).  We require at least 2 of 3 independent
behavioural signals before classifying an entity as staff.

Signal 1 — Crossing Frequency
    Threshold: entrance_crossings >= STAFF_MIN_CROSSINGS (default 5)
    Rationale: Store staff cross the entrance repeatedly throughout the
    day for breaks, deliveries, smoke breaks, etc.  A genuine customer
    very rarely crosses the entrance more than 2–3 times.

Signal 2 — Dwell Time
    Threshold: total_dwell_secs >= STAFF_MIN_DWELL_HOURS × 3600
    Rationale: Staff are present for 8+ hour shifts.  Customers typically
    spend 15 minutes to 2 hours in-store.

Signal 3 — Zone Affinity
    Threshold: "checkout_counter" OR "back_of_store" in zones_visited
               AND "browsing_aisle_a" NOT in zones_visited
    Rationale: Staff operate from fixed stations (billing, stockroom).
    Customers browse merchandise aisles before reaching checkout.

Preservation Guarantee
----------------------
Staff sessions are UPDATED (entity_type = 'staff') but never DELETED.
Raw tracking events and session records remain intact for audit.
"""

from __future__ import annotations

import json
from typing import NamedTuple

from shared.db import db_connection
from shared.logger import get_logger

log = get_logger(__name__)


class ClassificationResult(NamedTuple):
    staff_count:   int
    visitor_count: int
    unknown_count: int


def classify_sessions(
    db_path: str,
    min_crossings: int  = 5,
    min_dwell_hours: float = 4.0,
) -> ClassificationResult:
    """
    Classify ALL closed sessions in the ``sessions`` table.

    Re-runs from scratch on each call (idempotent) so it handles
    partial updates safely.  All sessions initially land in 'unknown'
    state; this function tags them as 'visitor' or 'staff'.

    Parameters
    ----------
    db_path:          Path to the SQLite database.
    min_crossings:    Signal 1 threshold (STAFF_MIN_CROSSINGS env-var).
    min_dwell_hours:  Signal 2 threshold (STAFF_MIN_DWELL_HOURS env-var).

    Returns
    -------
    ClassificationResult with staff/visitor/unknown counts.
    """
    min_dwell_secs = min_dwell_hours * 3600.0

    with db_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT session_id, entity_id, entrance_crossings,
                   total_dwell_secs, zones_visited
            FROM   sessions
            WHERE  status = 'closed'
            """
        ).fetchall()

    if not rows:
        log.info("staff_classifier_no_closed_sessions")
        return ClassificationResult(0, 0, 0)

    staff_ids:   list[str] = []
    visitor_ids: list[str] = []

    for row in rows:
        zones = json.loads(row["zones_visited"] or "[]")

        # ── Signal 1: crossing frequency ──────────────────────────────────
        sig_crossings = row["entrance_crossings"] >= min_crossings

        # ── Signal 2: total dwell time ────────────────────────────────────
        sig_dwell = row["total_dwell_secs"] >= min_dwell_secs

        # ── Signal 3: zone affinity ───────────────────────────────────────
        # Heavy checkout or back presence WITHOUT browsing = staff pattern
        sig_zone = (
            ("checkout_counter" in zones or "back_of_store" in zones)
            and "browsing_aisle_a" not in zones
        )

        signals_true = sum([sig_crossings, sig_dwell, sig_zone])

        log.info(
            "entity_classified",
            entity_id=row["entity_id"],
            crossings=row["entrance_crossings"],
            dwell_hrs=round(row["total_dwell_secs"] / 3600, 2),
            sig_crossings=sig_crossings,
            sig_dwell=sig_dwell,
            sig_zone=sig_zone,
            signals=signals_true,
            decision="staff" if signals_true >= 2 else "visitor",
        )

        if signals_true >= 2:
            staff_ids.append(row["session_id"])
        else:
            visitor_ids.append(row["session_id"])

    # ── Batch update entity_type ───────────────────────────────────────────
    with db_connection(db_path) as conn:
        if staff_ids:
            conn.executemany(
                "UPDATE sessions SET entity_type = 'staff' WHERE session_id = ?",
                [(sid,) for sid in staff_ids],
            )
        if visitor_ids:
            conn.executemany(
                "UPDATE sessions SET entity_type = 'visitor' WHERE session_id = ?",
                [(sid,) for sid in visitor_ids],
            )

    result = ClassificationResult(
        staff_count=len(staff_ids),
        visitor_count=len(visitor_ids),
        unknown_count=len(rows) - len(staff_ids) - len(visitor_ids),
    )

    log.info(
        "staff_classification_complete",
        staff=result.staff_count,
        visitors=result.visitor_count,
        unknown=result.unknown_count,
        total_sessions=len(rows),
    )
    return result
