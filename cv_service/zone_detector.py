"""
cv_service/zone_detector.py
────────────────────────────
Camera file auto-discovery and real-video zone-state tracking.

Camera Discovery
----------------
Scans DATA_DIR for video files and matches each file to a zone using the
keyword map from ``Config.zone_filename_keywords``.  Unmatched files are
assigned zone_id="unknown" and logged at WARNING level.

ZoneStateTracker
----------------
Maintains the "currently visible entity set" for one camera.  On each frame:
  - New entity_id in detections → emit "enter" event
  - entity_id absent from detections for > max_age frames → emit "exit" event

For the entrance camera, additionally infers direction of travel:
  - Centroid crosses tripwire y=50% top-to-bottom → "exit" (leaving store)
  - Centroid crosses tripwire y=50% bottom-to-top → "enter" (entering store)
  Without direction confirmation, appearance still emits "enter" by default.

All events are returned as :class:`TrackingEvent` dicts ready for the
:class:`EventEmitter` to write to SQLite.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from shared.config import Config
from shared.logger import get_logger
from cv_service.video_simulator import TrackingEvent, CameraSpec, CAMERA_SPECS
import uuid
from datetime import datetime, timezone

log = get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Camera discovery
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class DiscoveredCamera:
    camera_id: str
    zone_id: str
    file_path: str
    file_name: str
    status: str = "active"   # "active" | "missing" | "error"


def discover_cameras(data_dir: str, cfg: Config) -> list[DiscoveredCamera]:
    """
    Scan *data_dir* for video files and match each to a zone.

    Uses ``Config.zone_filename_keywords`` (ordered dict) — first keyword
    match wins.  Returns one :class:`DiscoveredCamera` per video file found.
    Logs a WARNING for any file that cannot be matched to a known zone.

    Parameters
    ----------
    data_dir:  Directory to scan (e.g. ``"/data"``).
    cfg:       Pipeline configuration (provides keyword map and extensions).

    Returns
    -------
    list[DiscoveredCamera]
        Empty list if no video files are found.
    """
    data_path = Path(data_dir)
    if not data_path.exists():
        log.warning("data_dir_missing", path=data_dir)
        return []

    discovered: list[DiscoveredCamera] = []
    
    # ── First priority: Read cameras.json if it exists
    cameras_json_path = data_path / "cameras.json"
    if cameras_json_path.exists():
        log.info("using_cameras_json_config", path=str(cameras_json_path))
        with open(cameras_json_path, 'r') as f:
            cam_map = json.load(f)
            
        for cam_id, cam_info in cam_map.items():
            source = cam_info.get("source")
            zone_name = cam_info.get("zone_name", "unknown")
            
            # The source is expected to be e.g. "data/cam3.mp4". 
            # In docker, data_dir is "/data", so we should check if file exists.
            # Handle absolute or relative paths
            if source.startswith("data/"):
                source = source.replace("data/", "/data/")
            
            file_path = Path(source)
            if not file_path.exists():
                # Try finding it just by name in the data_dir
                fallback_path = data_path / Path(source).name
                if fallback_path.exists():
                    file_path = fallback_path
                else:
                    log.warning("camera_source_not_found", source=source, cam_id=cam_id)
                    continue

            cam = DiscoveredCamera(
                camera_id=cam_id,
                zone_id=zone_name,
                file_path=str(file_path),
                file_name=file_path.name,
            )
            discovered.append(cam)
            log.info("camera_discovered_via_json", file=cam.file_name, camera_id=cam.camera_id, zone_id=cam.zone_id)
            
        return discovered

    # ── Fallback: Scan video files and guess via keywords
    log.info("cameras_json_missing_falling_back_to_filename_scan")
    video_files = [
        f for f in data_path.iterdir()
        if f.is_file() and f.suffix.lower() in cfg.video_extensions
    ]

    if not video_files:
        log.warning(
            "no_video_files_found",
            data_dir=data_dir,
            extensions=list(cfg.video_extensions),
        )
        return []

    for vf in sorted(video_files):
        name_lower = vf.stem.lower()
        matched_zone = "unknown"
        matched_camera_id = f"cam_{vf.stem.lower().replace(' ', '_')}"

        for zone_id, keywords in cfg.zone_filename_keywords.items():
            if any(kw in name_lower for kw in keywords):
                matched_zone = zone_id
                matched_camera_id = f"cam_{zone_id}"
                break

        if matched_zone == "unknown":
            log.warning(
                "camera_zone_unmatched",
                file=vf.name,
                hint="Rename the file to include a keyword like 'entrance' or 'checkout'",
            )

        cam = DiscoveredCamera(
            camera_id=matched_camera_id,
            zone_id=matched_zone,
            file_path=str(vf),
            file_name=vf.name,
        )
        discovered.append(cam)
        log.info(
            "camera_discovered",
            file=vf.name,
            camera_id=cam.camera_id,
            zone_id=cam.zone_id,
        )

    return discovered


# ─────────────────────────────────────────────────────────────────────────────
# Per-camera entity state tracking
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class _EntityState:
    """Runtime state for a single tracked entity within one camera."""
    entity_id: int
    first_centroid_y: Optional[float] = None     # y at first detection (normalised)
    last_centroid_y:  Optional[float] = None     # most recent y (normalised)
    frames_missing:   int = 0                    # consecutive frames without detection
    confirmed:        bool = False               # True once min_hits reached
    hit_count:        int = 0


class ZoneStateTracker:
    """
    Tracks entity enter/exit events for a single camera across video frames.

    Parameters
    ----------
    camera_id:    Camera identifier (e.g. ``"cam_entrance"``).
    zone_id:      Zone this camera covers (e.g. ``"entrance"``).
    fps:          Video frame rate (used to compute timestamps).
    start_ts:     Wall-clock datetime for frame 0 (used for event timestamps).
    max_age:      Frames without detection before emitting an "exit" event.
    min_hits:     Detections required before emitting first "enter" event.
    is_entrance:  If True, infer enter/exit direction from centroid movement.
    """

    def __init__(
        self,
        camera_id: str,
        zone_id: str,
        fps: float,
        start_ts: datetime,
        zone_config: dict = None,
        frame_width: float = 1920.0,
        frame_height: float = 1080.0,
        max_age: int = 30,
        min_hits: int = 3,
        is_entrance: bool = False,
    ) -> None:
        self.camera_id = camera_id
        self.zone_id = zone_id
        self.fps = fps
        self.start_ts = start_ts
        self.max_age = max_age
        self.min_hits = min_hits
        self.is_entrance = is_entrance
        self.frame_width = frame_width or 1920.0
        self.frame_height = frame_height or 1080.0
        
        zone_config = zone_config or {}
        
        self.tripwire = zone_config.get("tripwire", {})
        self.tripwire_enabled = self.tripwire.get("enabled", False)
        self.tripwire_y = self.tripwire.get("y_ratio", 0.50)
        self.enter_direction = self.tripwire.get("enter_direction", "up")
        
        polygon_pts = zone_config.get("polygon", [])
        if polygon_pts:
            from shapely.geometry import Polygon
            self.polygon = Polygon(polygon_pts)
        else:
            self.polygon = None

        self._states: dict[int, _EntityState] = {}   # entity_id → state
        self._active: set[int] = set()               # entities currently "entered"

    def update(
        self,
        entity_ids: list[int],
        bboxes_xywhn: list[list[float]],  # normalised [cx, cy, w, h]
        confidences: list[float],
        frame_no: int,
    ) -> list[dict]:
        """
        Process one frame of detections and return a list of crossing events.

        Parameters
        ----------
        entity_ids:     List of stable entity IDs from ByteTrack.
        bboxes_xywhn:   Corresponding normalised bounding boxes [cx,cy,w,h].
        confidences:    Detection confidence scores.
        frame_no:       Frame index (0-based).

        Returns
        -------
        List of event dicts (schema matches ``TrackingEvent.to_dict()``).
        """
        events: list[dict] = []
        current_frame_ids = set(entity_ids)
        ts = self._frame_ts(frame_no)

        # ── Update states for detected entities ──────────────────────────
        for eid, bbox, conf in zip(entity_ids, bboxes_xywhn, confidences):
            cx, cy, bw, bh = bbox  # normalised cx, cy

            if self.polygon:
                from shapely.geometry import Point
                abs_x = cx * self.frame_width
                abs_y = cy * self.frame_height
                if not self.polygon.contains(Point(abs_x, abs_y)):
                    continue

            if eid not in self._states:
                self._states[eid] = _EntityState(
                    entity_id=eid,
                    first_centroid_y=cy,
                    last_centroid_y=cy,
                )
            else:
                self._states[eid].last_centroid_y = cy
                self._states[eid].frames_missing = 0

            st = self._states[eid]
            st.hit_count += 1

            # Confirm track once min_hits reached
            if not st.confirmed and st.hit_count >= self.min_hits:
                st.confirmed = True

            # Emit "enter" for newly active, confirmed entities
            if st.confirmed and eid not in self._active:
                action = self._enter_action(st)
                events.append(self._make_event(eid, action, ts, conf, bbox, frame_no))
                self._active.add(eid)

        # ── Mark missing entities and emit "exit" after max_age frames ───
        for eid in list(self._states.keys()):
            if eid not in current_frame_ids:
                self._states[eid].frames_missing += 1
                if (
                    self._states[eid].frames_missing >= self.max_age
                    and eid in self._active
                ):
                    action = self._exit_action(self._states[eid])
                    events.append(
                        self._make_event(eid, action, ts, 0.0, [0, 0, 0, 0], frame_no)
                    )
                    self._active.discard(eid)
                    del self._states[eid]

        return events

    def flush(self) -> list[dict]:
        """
        Emit "exit" events for all entities still active at end of video.
        Call once after the last frame has been processed.
        """
        events: list[dict] = []
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for eid in list(self._active):
            st = self._states.get(eid)
            action = self._exit_action(st) if st else "exit"
            events.append({
                "event_id":   str(uuid.uuid4()),
                "timestamp":  ts,
                "entity_id":  eid,
                "camera_id":  self.camera_id,
                "zone_id":    self.zone_id,
                "action":     action,
                "confidence": 0.0,
                "bbox_x": 0, "bbox_y": 0, "bbox_w": 0, "bbox_h": 0,
                "frame_no":   -1,
            })
        self._active.clear()
        self._states.clear()
        return events

    # ── private helpers ───────────────────────────────────────────────────

    def _frame_ts(self, frame_no: int) -> str:
        delta_secs = frame_no / self.fps
        dt = self.start_ts.replace(tzinfo=None) + \
             __import__("datetime").timedelta(seconds=delta_secs)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + \
               f"{int((delta_secs % 1) * 1000):03d}Z"

    def _enter_action(self, st: _EntityState) -> str:
        """
        For entrance camera: determine if entity is entering or exiting the
        store based on centroid direction relative to the tripwire.
        For all other cameras: always "enter".
        """
        if not self.tripwire_enabled:
            return "enter"
        first_y = st.first_centroid_y or 0.5
        last_y  = st.last_centroid_y  or 0.5
        
        # Determine direction
        if self.enter_direction == "up":
            # Moving upward (y decreasing) across tripwire → customer entering store
            if first_y > self.tripwire_y and last_y <= self.tripwire_y:
                return "enter"
            elif first_y <= self.tripwire_y and last_y > self.tripwire_y:
                return "exit"
        elif self.enter_direction == "down":
            if first_y < self.tripwire_y and last_y >= self.tripwire_y:
                return "enter"
            elif first_y >= self.tripwire_y and last_y < self.tripwire_y:
                return "exit"
                
        return "enter"  # default if direction unclear

    def _exit_action(self, st: Optional[_EntityState]) -> str:
        if not self.tripwire_enabled or st is None:
            return "exit"
        # Reverse of enter action
        first_y = st.first_centroid_y or 0.5
        last_y  = st.last_centroid_y  or 0.5
        
        if self.enter_direction == "up":
            return "exit" if first_y > self.tripwire_y else "enter"
        elif self.enter_direction == "down":
            return "exit" if first_y < self.tripwire_y else "enter"
            
        return "exit"

    def _make_event(
        self,
        entity_id: int,
        action: str,
        ts: str,
        conf: float,
        bbox: list,
        frame_no: int,
    ) -> dict:
        bx, by, bw, bh = (int(v) for v in bbox) if len(bbox) == 4 else (0, 0, 0, 0)
        return {
            "event_id":   str(uuid.uuid4()),
            "timestamp":  ts,
            "entity_id":  entity_id,
            "camera_id":  self.camera_id,
            "zone_id":    self.zone_id,
            "action":     action,
            "confidence": round(conf, 3),
            "bbox_x": bx, "bbox_y": by, "bbox_w": bw, "bbox_h": bh,
            "frame_no":   frame_no,
        }
