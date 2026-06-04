"""
cv_service/main.py
───────────────────
CV Service entry point — Stage A of the Store Intelligence Pipeline.

Startup Sequence
----------------
1. Load config from environment (Config.from_env()).
2. Initialise the SQLite schema (shared with analytics + api services).
3. Clear stale sentinel files from previous runs.
4. Update pipeline_status to "starting".
5a. SIMULATION MODE (default / fallback):
    - Generate synthetic events via VideoSimulator.
    - Bulk-write all events to tracking_events table.
    - Write camera_registry rows for the 5 virtual cameras.
5b. REAL VIDEO MODE (when video files exist in DATA_DIR):
    - Discover and match camera files via discover_cameras().
    - Generate bytetrack.yaml from config values (no hardcoding).
    - Spawn one processing thread per camera.
    - Each thread: OpenCV → YOLO → ByteTrack → ZoneStateTracker → EventEmitter.
    - Graceful fallback to simulation if ALL camera threads fail to open.
6. Mark cv-service sentinel file ready so analytics-service can start.
7. Update pipeline_status to "complete".
8. Sleep indefinitely (health check target).

Graceful Degradation
--------------------
If a camera file fails to open (corrupt, wrong codec, missing), that camera
thread logs an ERROR, updates pipeline_status with details, and exits
cleanly.  Other cameras continue processing.  If ALL cameras fail, the
service falls back to simulation (if SIMULATION_FALLBACK=true).
"""

from __future__ import annotations

import os
import sys
import threading
import time
import yaml
import json
from datetime import datetime, timezone
from pathlib import Path

# Ensure /app is on the path when running inside Docker
sys.path.insert(0, "/app")

from shared.config import Config, ConfigError
from shared.db import (
    initialize_schema,
    upsert_pipeline_status,
    mark_service_ready,
    clear_sentinels,
    db_connection,
)
from shared.logger import get_logger
from cv_service.event_emitter import EventEmitter
from cv_service.video_simulator import VideoSimulator, CAMERA_SPECS
from cv_service.zone_detector import discover_cameras, ZoneStateTracker

log = get_logger(__name__, service_name="cv-service")

SERVICE_NAME = "cv-service"
_FRAME_SKIP  = int(os.environ.get("FRAME_SKIP", "5"))       # process 1 in N frames
_MAX_FRAMES  = os.environ.get("MAX_FRAMES_PER_CAMERA")      # None = unlimited


# ─────────────────────────────────────────────────────────────────────────────
# ByteTrack YAML generator
# ─────────────────────────────────────────────────────────────────────────────

def _write_bytetrack_yaml(cfg: Config, path: str = "/tmp/bytetrack.yaml") -> str:
    """
    Write a ByteTrack config YAML from environment-sourced config values.
    Returns the path to the written file.
    """
    bt_config = {
        "tracker_type": "bytetrack",
        "track_high_thresh": cfg.tracker_high_thresh,
        "track_low_thresh":  cfg.tracker_low_thresh,
        "new_track_thresh":  cfg.tracker_high_thresh - 0.1,
        "track_buffer":      cfg.tracker_max_age,
        "match_thresh":      1.0 - cfg.iou_threshold,
        "min_box_area":      10,
        "mot20":             False,
    }
    Path(path).write_text(yaml.dump(bt_config), encoding="utf-8")
    log.info("bytetrack_yaml_written", path=path, config=bt_config)
    return path


# ─────────────────────────────────────────────────────────────────────────────
# Real video camera processor
# ─────────────────────────────────────────────────────────────────────────────

def _process_camera(
    camera_id: str,
    zone_id: str,
    file_path: str,
    cfg: Config,
    emitter: EventEmitter,
    bt_yaml_path: str,
    zones_config: dict,
    errors: list,
) -> None:
    """
    Worker thread: runs YOLO+ByteTrack on one camera file and emits events.
    Appends to *errors* on failure so the main thread can detect total failure.
    """
    try:
        import cv2
        from ultralytics import YOLO

        cap = cv2.VideoCapture(file_path)
        if not cap.isOpened():
            raise RuntimeError(f"Cannot open video: {file_path}")

        fps         = cap.get(cv2.CAP_PROP_FPS) or 25.0
        frame_width = cap.get(cv2.CAP_PROP_FRAME_WIDTH)
        frame_height = cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        max_frames  = int(_MAX_FRAMES) if _MAX_FRAMES else total_frames
        store_date  = cfg.store_date

        # Derive video start timestamp from store_date (assume store opens at 9am)
        start_ts = datetime.strptime(f"{store_date} 09:00:00", "%Y-%m-%d %H:%M:%S")

        model = YOLO("yolov8n.pt")
        tracker = ZoneStateTracker(
            camera_id=camera_id,
            zone_id=zone_id,
            fps=fps,
            start_ts=start_ts,
            zone_config=zones_config.get(zone_id, {}),
            frame_width=frame_width,
            frame_height=frame_height,
            max_age=cfg.tracker_max_age,
            min_hits=cfg.tracker_min_hits,
            is_entrance=(zone_id == "entrance"),
        )

        log.info(
            "camera_processing_started",
            camera_id=camera_id,
            zone_id=zone_id,
            fps=fps,
            total_frames=total_frames,
            frame_skip=_FRAME_SKIP,
            max_frames=max_frames,
        )

        frame_no = 0
        processed = 0

        while processed < max_frames:
            ret, frame = cap.read()
            if not ret:
                break

            frame_no += 1
            # Frame skipping for CPU performance
            if (frame_no - 1) % _FRAME_SKIP != 0:
                continue

            try:
                results = model.track(
                    frame,
                    persist=True,
                    classes=cfg.detection_classes,
                    conf=cfg.confidence_threshold,
                    iou=cfg.iou_threshold,
                    tracker="botsort.yaml",
                    verbose=False,
                )
                boxes = results[0].boxes
                if boxes is not None and boxes.id is not None:
                    entity_ids   = boxes.id.int().cpu().tolist()
                    bboxes_xywhn = boxes.xywhn.cpu().tolist()
                    confidences  = boxes.conf.cpu().tolist()
                else:
                    entity_ids, bboxes_xywhn, confidences = [], [], []

                events = tracker.update(entity_ids, bboxes_xywhn, confidences, frame_no)
                if events:
                    emitter.emit_many(events)

            except Exception as frame_err:
                log.warning(
                    "frame_processing_error",
                    camera_id=camera_id,
                    frame_no=frame_no,
                    error=str(frame_err),
                )

            processed += 1

        # Flush remaining active entities
        exit_events = tracker.flush()
        if exit_events:
            emitter.emit_many(exit_events)

        cap.release()
        log.info(
            "camera_processing_complete",
            camera_id=camera_id,
            frames_processed=processed,
            events_emitted=emitter.total_emitted,
        )

    except Exception as exc:
        log.error(
            "camera_thread_fatal_error",
            camera_id=camera_id,
            error=str(exc),
            exc_info=True,
        )
        errors.append({"camera_id": camera_id, "error": str(exc)})


# ─────────────────────────────────────────────────────────────────────────────
# Camera registry helper
# ─────────────────────────────────────────────────────────────────────────────

def _register_cameras(db_path: str, cameras: list, status: str = "active") -> None:
    """Write camera metadata to camera_registry table."""
    rows = [
        {
            "camera_id": cam.camera_id,
            "zone_id":   cam.zone_id,
            "file_path": cam.file_path if hasattr(cam, "file_path") else "simulation",
            "file_name": cam.file_name if hasattr(cam, "file_name") else cam.camera_id,
            "status":    status,
        }
        for cam in cameras
    ]
    with db_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO camera_registry
                (camera_id, zone_id, file_path, file_name, status)
            VALUES (:camera_id, :zone_id, :file_path, :file_name, :status)
            """,
            rows,
        )
    log.info("cameras_registered", count=len(rows))


# ─────────────────────────────────────────────────────────────────────────────
# Simulation mode
# ─────────────────────────────────────────────────────────────────────────────

def _run_simulation(cfg: Config, db_path: str) -> int:
    """Run synthetic event generation. Returns total events written."""
    log.info(
        "simulation_mode_starting",
        n_visitors=cfg.sim_n_visitors,
        n_staff=cfg.sim_n_staff,
        n_reentries=cfg.sim_n_reentries,
        seed=cfg.sim_seed,
    )
    upsert_pipeline_status(db_path, SERVICE_NAME, "running", "Generating simulation events")

    sim = VideoSimulator(
        store_date=cfg.store_date,
        n_visitors=cfg.sim_n_visitors,
        n_staff=cfg.sim_n_staff,
        n_reentries=cfg.sim_n_reentries,
        seed=cfg.sim_seed,
    )
    events = [e.to_dict() for e in sim.generate_all_events()]

    emitter = EventEmitter(db_path, batch_size=500)
    emitter.emit_many(events)
    total = emitter.flush()

    # Register virtual cameras
    class _VirtualCam:
        def __init__(self, spec):
            self.camera_id = spec.camera_id
            self.zone_id   = spec.zone_id
            self.file_path = "simulation"
            self.file_name = spec.camera_id

    _register_cameras(db_path, [_VirtualCam(s) for s in CAMERA_SPECS])

    log.info("simulation_mode_complete", events_written=total)
    return total


# ─────────────────────────────────────────────────────────────────────────────
# Real video mode
# ─────────────────────────────────────────────────────────────────────────────

def _run_real_video(cfg: Config, db_path: str) -> tuple[int, bool]:
    """
    Discover camera files and process with YOLO+ByteTrack.

    Returns (total_events, all_failed).
    """
    cameras = discover_cameras(cfg.data_dir, cfg)
    if not cameras:
        log.warning("real_video_no_cameras_found", fallback="simulation")
        return 0, True
        
    zones_file = Path(cfg.data_dir) / "zones.json"
    zones_config = {}
    if zones_file.exists():
        with open(zones_file, "r") as f:
            data = json.load(f)
            for z in data.get("zones", []):
                zones_config[z["id"]] = z
    else:
        log.warning("zones_json_missing", path=str(zones_file))

    _register_cameras(db_path, cameras)
    bt_yaml = _write_bytetrack_yaml(cfg)
    emitter  = EventEmitter(db_path, batch_size=1)
    errors:  list = []

    upsert_pipeline_status(
        db_path, SERVICE_NAME, "running",
        f"Processing {len(cameras)} cameras",
    )

    threads = []
    for cam in cameras:
        t = threading.Thread(
            target=_process_camera,
            args=(cam.camera_id, cam.zone_id, cam.file_path, cfg, emitter, bt_yaml, zones_config, errors),
            name=f"cam-{cam.camera_id}",
            daemon=True,
        )
        threads.append(t)
        t.start()
        log.info("camera_thread_started", camera_id=cam.camera_id)

    for t in threads:
        t.join()

    total = emitter.flush()
    all_failed = len(errors) == len(cameras)

    if errors:
        log.warning(
            "camera_errors_occurred",
            failed=len(errors),
            total=len(cameras),
            errors=[e["camera_id"] for e in errors],
        )

    return total, all_failed


# ─────────────────────────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    log.info("cv_service_starting", service=SERVICE_NAME)

    # ── 1. Load and validate config ──────────────────────────────────────────
    try:
        cfg = Config.from_env()
        cfg.validate()
    except ConfigError as exc:
        log.error("config_validation_failed", error=str(exc))
        sys.exit(1)

    log.info("config_loaded", config=repr(cfg))
    db_path = cfg.db_path

    # ── 2. Initialise DB schema ──────────────────────────────────────────────
    initialize_schema(db_path)

    # ── 3. Clear stale sentinels from previous runs ──────────────────────────
    clear_sentinels(db_path)

    # ── 4. Signal starting ───────────────────────────────────────────────────
    upsert_pipeline_status(db_path, SERVICE_NAME, "starting", "Initialising CV pipeline")

    # ── 5. Process video / simulate ──────────────────────────────────────────
    total_events = 0
    used_simulation = False

    if cfg.simulation_mode:
        log.info("mode_selected", mode="simulation", reason="SIMULATION_MODE=true")
        total_events = _run_simulation(cfg, db_path)
        used_simulation = True
    else:
        log.info("mode_selected", mode="real_video", data_dir=cfg.data_dir)
        total_events, all_failed = _run_real_video(cfg, db_path)

        if all_failed:
            if cfg.simulation_fallback:
                log.warning(
                    "real_video_failed_falling_back_to_simulation",
                    reason="all camera threads failed",
                )
                upsert_pipeline_status(
                    db_path, SERVICE_NAME, "running",
                    "Real video failed — running simulation fallback (DEGRADED)",
                )
                total_events = _run_simulation(cfg, db_path)
                used_simulation = True
            else:
                log.error(
                    "real_video_failed_no_fallback",
                    hint="Set SIMULATION_FALLBACK=true to enable graceful degradation",
                )
                upsert_pipeline_status(db_path, SERVICE_NAME, "error", "All cameras failed")
                sys.exit(1)

    # ── 6. Write sentinel — signals analytics-service to start ───────────────
    mark_service_ready(db_path, SERVICE_NAME)

    # ── 7. Update final status ───────────────────────────────────────────────
    detail = (
        f"Simulation complete — {total_events} events generated"
        if used_simulation
        else f"Video processing complete — {total_events} events"
    )
    upsert_pipeline_status(
        db_path, SERVICE_NAME, "complete", detail, events_emitted=total_events,
        last_event_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    log.info(
        "cv_service_complete",
        total_events=total_events,
        mode="simulation" if used_simulation else "real_video",
    )

    # ── 8. Stay alive for health checks ─────────────────────────────────────
    log.info("cv_service_idle", note="Sleeping — sentinel file active for health checks")
    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
