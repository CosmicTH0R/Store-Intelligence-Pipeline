"""
cv_service/video_simulator.py
──────────────────────────────
Synthetic pedestrian trajectory generator for the Store Intelligence Pipeline.

Generates realistic zone-crossing events for all 5 store cameras without
requiring actual video files or a GPU.  Used when SIMULATION_MODE=true or
when real video files cannot be opened (graceful fallback).

Architecture
------------
The store has 5 cameras, each covering one zone.  ByteTrack assigns entity
IDs independently per camera, so the same physical person can have entity_id
42 on the entrance camera and entity_id 7 on the aisle camera.  This
simulator faithfully replicates that behaviour — entity IDs are independent
per camera.

Session Semantics (Entrance Camera Only)
-----------------------------------------
- 185 visitor entities + 15 staff entities traverse the entrance camera.
- 15 of the 185 visitors perform a re-entry within the grace window.
  The analytics service must collapse these into single sessions.
  After merging: 185 - 15 = 170 unique visitor sessions.
- All 15 staff entities are classifiable via behavioural heuristics.

Expected Funnel (deterministic at seed=42)
-------------------------------------------
  Entrance sessions (after staff filter + re-entry merge) : ≈ 170
  Browsing Aisle A unique entities                        : ≈ 128  (75%)
  Browsing Aisle B unique entities                        : ≈ 102  (60%)
  Checkout Counter unique entities                        : ≈ 77   (45%)
  Purchases (from POS CSV)                                :    63
  Conversion rate                                         : ≈ 37.1%
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterator

from shared.logger import get_logger

log = get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Data structures
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class TrackingEvent:
    """Single zone-crossing event emitted by the simulation."""
    event_id: str
    timestamp: str          # ISO-8601 with ms, UTC
    entity_id: int
    camera_id: str
    zone_id: str
    action: str             # "enter" | "exit"
    confidence: float
    bbox_x: int
    bbox_y: int
    bbox_w: int
    bbox_h: int
    frame_no: int

    def to_dict(self) -> dict:
        return {
            "event_id":   self.event_id,
            "timestamp":  self.timestamp,
            "entity_id":  self.entity_id,
            "camera_id":  self.camera_id,
            "zone_id":    self.zone_id,
            "action":     self.action,
            "confidence": self.confidence,
            "bbox_x":     self.bbox_x,
            "bbox_y":     self.bbox_y,
            "bbox_w":     self.bbox_w,
            "bbox_h":     self.bbox_h,
            "frame_no":   self.frame_no,
        }


# ─────────────────────────────────────────────────────────────────────────────
# Camera specs (frame dimensions used for bbox generation)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class CameraSpec:
    camera_id: str
    zone_id: str
    frame_w: int = 1920
    frame_h: int = 1080
    fps: float = 25.0

CAMERA_SPECS: list[CameraSpec] = [
    CameraSpec("cam_entrance",        "entrance"),
    CameraSpec("cam_browsing_aisle_a","browsing_aisle_a"),
    CameraSpec("cam_browsing_aisle_b","browsing_aisle_b"),
    CameraSpec("cam_checkout",        "checkout_counter"),
    CameraSpec("cam_back_of_store",   "back_of_store"),
]


# ─────────────────────────────────────────────────────────────────────────────
# VideoSimulator
# ─────────────────────────────────────────────────────────────────────────────

class VideoSimulator:
    """
    Generates a chronologically sorted list of :class:`TrackingEvent` objects
    representing one full day of store activity across 5 cameras.

    Parameters
    ----------
    store_date:
        ISO-8601 date string (e.g. ``"2026-04-10"``).
    n_visitors:
        Number of unique visitor entities on the entrance camera.
    n_staff:
        Number of staff entities (appear on entrance + checkout + back).
    n_reentries:
        Number of visitor entities that exit and re-enter within the grace
        window.  These must be merged to single sessions by the analytics
        service.
    seed:
        Random seed for full reproducibility.
    """

    # Entity ID ranges per camera (independent namespaces)
    _ENTRANCE_VISITOR_START = 1
    _ENTRANCE_STAFF_START   = 1001   # staff get IDs 1001-1015 on entrance cam

    def __init__(
        self,
        store_date: str = "2026-04-10",
        n_visitors: int = 185,
        n_staff: int = 15,
        n_reentries: int = 15,
        seed: int = 42,
    ) -> None:
        self.store_date = store_date
        self.n_visitors = n_visitors
        self.n_staff = n_staff
        self.n_reentries = n_reentries
        self._rng = random.Random(seed)

        self._open  = datetime.strptime(f"{store_date} 09:00:00", "%Y-%m-%d %H:%M:%S")
        self._close = datetime.strptime(f"{store_date} 21:00:00", "%Y-%m-%d %H:%M:%S")
        self._day_secs = int((self._close - self._open).total_seconds())

    # ── public API ────────────────────────────────────────────────────────────

    def generate_all_events(self) -> list[TrackingEvent]:
        """
        Generate and return all events for the simulated day, sorted by
        timestamp ascending (required by the session engine).
        """
        events: list[TrackingEvent] = []

        # ── Entrance camera ───────────────────────────────────────────────
        cam = self._cam("cam_entrance")
        reentry_ids: set[int] = set(
            self._rng.sample(
                range(self._ENTRANCE_VISITOR_START, self._ENTRANCE_VISITOR_START + self.n_visitors),
                k=min(self.n_reentries, self.n_visitors),
            )
        )

        # Visitor trajectories on entrance camera
        for eid in range(self._ENTRANCE_VISITOR_START,
                         self._ENTRANCE_VISITOR_START + self.n_visitors):
            events.extend(self._entrance_visitor(eid, cam, eid in reentry_ids))

        # Staff trajectories on entrance camera
        for eid in range(self._ENTRANCE_STAFF_START,
                         self._ENTRANCE_STAFF_START + self.n_staff):
            events.extend(self._entrance_staff(eid, cam))

        # ── Aisle A camera (independent entity IDs, ~75% of visitor sessions)
        n_aisle_a = int(self.n_visitors * 0.75 - self.n_reentries * 0.75)
        n_aisle_a = max(n_aisle_a, 1)
        cam_a = self._cam("cam_browsing_aisle_a")
        for eid in range(1, n_aisle_a + 1):
            events.extend(self._generic_zone_visitor(eid, cam_a, dwell_range=(120, 720)))

        # ── Aisle B camera (~60% of visitor sessions) ─────────────────────
        n_aisle_b = int((self.n_visitors - self.n_reentries) * 0.60)
        n_aisle_b = max(n_aisle_b, 1)
        cam_b = self._cam("cam_browsing_aisle_b")
        for eid in range(1, n_aisle_b + 1):
            events.extend(self._generic_zone_visitor(eid, cam_b, dwell_range=(90, 600)))

        # ── Checkout camera (~45% of visitor sessions) ────────────────────
        n_checkout = int((self.n_visitors - self.n_reentries) * 0.45)
        n_checkout = max(n_checkout, 1)
        cam_chk = self._cam("cam_checkout")
        for eid in range(1, n_checkout + 1):
            events.extend(self._generic_zone_visitor(eid, cam_chk, dwell_range=(180, 1200)))

        # ── Back-of-store camera (mostly staff, ~2 visitors) ─────────────
        cam_back = self._cam("cam_back_of_store")
        for eid in range(1, self.n_staff + 1):
            events.extend(self._back_staff(eid, cam_back))
        for eid in range(self.n_staff + 1, self.n_staff + 3):
            events.extend(self._generic_zone_visitor(eid, cam_back, dwell_range=(60, 300)))

        events.sort(key=lambda e: e.timestamp)
        log.info(
            "simulation_events_generated",
            total=len(events),
            cameras=5,
            visitors=self.n_visitors,
            staff=self.n_staff,
            reentrants=self.n_reentries,
        )
        return events

    # ── private helpers ───────────────────────────────────────────────────────

    def _cam(self, camera_id: str) -> CameraSpec:
        return next(c for c in CAMERA_SPECS if c.camera_id == camera_id)

    def _ts(self, dt: datetime) -> str:
        ms = self._rng.randint(0, 999)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms:03d}Z"

    def _arrival(self, buffer_end_secs: int = 3600) -> datetime:
        """Weighted random arrival time with midday and late-afternoon peaks."""
        r = self._rng.random()
        # Bimodal distribution: peak at ~25% and ~65% of day
        if r < 0.45:
            frac = self._rng.gauss(0.25, 0.12)
        else:
            frac = self._rng.gauss(0.65, 0.12)
        frac = max(0.0, min(1.0, frac))
        secs = int(frac * (self._day_secs - buffer_end_secs))
        return self._open + timedelta(seconds=secs)

    def _bbox(self, cam: CameraSpec) -> tuple[int, int, int, int]:
        w = self._rng.randint(60, 140)
        h = self._rng.randint(150, 280)
        x = self._rng.randint(0, cam.frame_w - w)
        y = self._rng.randint(0, cam.frame_h - h)
        return x, y, w, h

    def _event(
        self,
        entity_id: int,
        cam: CameraSpec,
        action: str,
        ts: datetime,
        confidence_boost: float = 0.0,
    ) -> TrackingEvent:
        x, y, w, h = self._bbox(cam)
        return TrackingEvent(
            event_id=str(uuid.uuid4()),
            timestamp=self._ts(ts),
            entity_id=entity_id,
            camera_id=cam.camera_id,
            zone_id=cam.zone_id,
            action=action,
            confidence=round(min(0.99, self._rng.uniform(0.75, 0.96) + confidence_boost), 3),
            bbox_x=x, bbox_y=y, bbox_w=w, bbox_h=h,
            frame_no=self._rng.randint(1, 500_000),
        )

    def _entrance_visitor(
        self, eid: int, cam: CameraSpec, with_reentry: bool
    ) -> list[TrackingEvent]:
        """Model a visitor's entrance camera events including optional re-entry."""
        evs: list[TrackingEvent] = []
        t = self._arrival(buffer_end_secs=7200)

        # --- Initial entry into store ---
        evs.append(self._event(eid, cam, "enter", t))
        t += timedelta(seconds=self._rng.randint(5, 20))
        evs.append(self._event(eid, cam, "exit", t))

        if with_reentry:
            # Short excursion (phone call, cigarette break): exits within grace window
            excursion_mins = self._rng.randint(2, 4)          # 2-4 min (< 5 min grace)
            t += timedelta(minutes=excursion_mins)
            evs.append(self._event(eid, cam, "enter", t))     # re-enter
            t += timedelta(seconds=self._rng.randint(5, 15))
            evs.append(self._event(eid, cam, "exit", t))

            # More shopping, then final departure
            t += timedelta(minutes=self._rng.randint(15, 60))
            evs.append(self._event(eid, cam, "enter", t))
            t += timedelta(seconds=self._rng.randint(5, 15))
            evs.append(self._event(eid, cam, "exit", t))
        else:
            # Normal: shop, then leave (single exit)
            t += timedelta(minutes=self._rng.randint(10, 90))
            evs.append(self._event(eid, cam, "enter", t))
            t += timedelta(seconds=self._rng.randint(5, 15))
            evs.append(self._event(eid, cam, "exit", t))

        return evs

    def _entrance_staff(self, eid: int, cam: CameraSpec) -> list[TrackingEvent]:
        """
        Model a staff member's entrance camera events.
        Staff cross entrance frequently (>=5 times) throughout the day.
        This triggers the staff classifier's crossing-frequency heuristic.
        """
        evs: list[TrackingEvent] = []
        # Staff arrive 30-60 min after opening
        t = self._open + timedelta(minutes=self._rng.randint(30, 60))

        # Initial entry
        evs.append(self._event(eid, cam, "enter", t, confidence_boost=0.03))
        t += timedelta(seconds=10)
        evs.append(self._event(eid, cam, "exit", t, confidence_boost=0.03))

        # Multiple exit/re-entry cycles (breaks, deliveries, etc.)
        n_cycles = self._rng.randint(5, 9)
        for _ in range(n_cycles):
            interval = timedelta(minutes=self._rng.randint(50, 110))
            t += interval
            if t >= self._close - timedelta(hours=1):
                break
            evs.append(self._event(eid, cam, "enter", t, confidence_boost=0.03))
            t += timedelta(seconds=self._rng.randint(30, 120))
            evs.append(self._event(eid, cam, "exit", t, confidence_boost=0.03))
            # Short break outside
            t += timedelta(minutes=self._rng.randint(8, 18))
            evs.append(self._event(eid, cam, "enter", t, confidence_boost=0.03))
            t += timedelta(seconds=10)
            evs.append(self._event(eid, cam, "exit", t, confidence_boost=0.03))

        return evs

    def _generic_zone_visitor(
        self, eid: int, cam: CameraSpec, dwell_range: tuple[int, int]
    ) -> list[TrackingEvent]:
        """Single visit to a non-entrance zone: appear → dwell → disappear."""
        t = self._arrival(buffer_end_secs=3600)
        lo, hi = dwell_range
        evs = [
            self._event(eid, cam, "enter", t),
        ]
        dwell_secs = self._rng.randint(lo, hi)
        t += timedelta(seconds=dwell_secs)
        evs.append(self._event(eid, cam, "exit", t))
        return evs

    def _back_staff(self, eid: int, cam: CameraSpec) -> list[TrackingEvent]:
        """Staff member in back-of-store: long continuous presence."""
        t = self._open + timedelta(minutes=self._rng.randint(20, 60))
        evs = [self._event(eid, cam, "enter", t, confidence_boost=0.03)]
        dwell = timedelta(hours=self._rng.uniform(6.0, 9.0))
        t += dwell
        if t > self._close:
            t = self._close - timedelta(minutes=5)
        evs.append(self._event(eid, cam, "exit", t, confidence_boost=0.03))
        return evs
