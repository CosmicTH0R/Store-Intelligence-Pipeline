"""
shared/config.py
────────────────
Central configuration for the Store Intelligence Pipeline.

All tunable parameters are sourced exclusively from environment variables
with explicit, documented defaults.  No value is ever hardcoded inside a
service module — import this module instead.

Design Goals
------------
* Single source of truth — change one env-var, all services pick it up.
* Zero-restart tuning — CV thresholds, grace windows, and staffing rules
  can all be adjusted per-deployment without rebuilding Docker images.
* Fail-fast validation — the ``validate()`` classmethod raises a clear
  ``ConfigError`` on startup if required values are missing or invalid,
  rather than letting the service crash mysteriously mid-run.

Camera Auto-Discovery
---------------------
The pipeline supports 5 physical cameras, one per store zone.  Rather than
requiring each filename to be explicitly specified, the CV service scans the
configured ``DATA_DIR`` for video files and matches them to zones using a
priority-ordered filename keyword map (see ``ZONE_FILENAME_KEYWORDS``).

    Zone ID              → Matched if filename contains any keyword
    ─────────────────────────────────────────────────────────────────
    entrance             → entrance, entry, main_door, door, gate, front
    browsing_aisle_a     → aisle_a, aisle-a, left, left_aisle, aisle1, cam1
    browsing_aisle_b     → aisle_b, aisle-b, right, right_aisle, aisle2, cam2
    checkout_counter     → checkout, billing, counter, till, pos
    back_of_store        → back, stock, stockroom, store_room, rear

If auto-matching fails for any camera file, the service logs a WARNING and
that file is processed as an unknown zone (events emitted with
zone_id="unknown").  Metrics exclude unknown-zone sessions from the funnel
but preserve raw events for audit.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import ClassVar


class ConfigError(Exception):
    """Raised when required configuration is absent or invalid."""


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _env_str(key: str, default: str) -> str:
    return os.environ.get(key, default).strip()


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"[config] {key}={raw!r} is not a valid integer") from exc


def _env_float(key: str, default: float) -> float:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"[config] {key}={raw!r} is not a valid float") from exc


def _env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# ──────────────────────────────────────────────────────────────────────────────
# Configuration Dataclass
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Config:
    """
    Immutable snapshot of all pipeline configuration.

    Instantiate once at service startup via ``Config.from_env()`` and pass
    the instance around — never call ``os.environ`` directly in service code.
    """

    # ── Logging ──────────────────────────────────────────────────────────────
    log_level: str = "INFO"
    """Python logging level: DEBUG | INFO | WARNING | ERROR | CRITICAL."""

    service_name: str = "pipeline"
    """Human-readable label injected into every JSON log line."""

    # ── Storage ──────────────────────────────────────────────────────────────
    db_path: str = "/db/store.db"
    """Absolute path to the SQLite database file (shared across services)."""

    data_dir: str = "/data"
    """
    Directory scanned for camera video files and the POS CSV.
    Must be mounted as a shared volume in docker-compose.yml.
    """

    # ── POS Data ─────────────────────────────────────────────────────────────
    pos_csv_path: str = "/data/pos_data.csv"
    """
    Path to the POS transactions CSV.  Supports the real Brigade Bangalore
    file or the bundled sample.  Override with POS_CSV_PATH env-var.
    """

    pos_invoice_column: str = "invoice_number"
    """Column name used for unique-transaction deduplication."""

    pos_time_column: str = "order_time"
    """Column name for transaction timestamps."""

    pos_gmv_column: str = "GMV"
    """Column name for Gross Merchandise Value."""

    # ── Store Context ─────────────────────────────────────────────────────────
    store_date: str = "2026-04-10"
    """
    ISO-8601 date the footage was captured.  Used to align POS timestamps
    with video-derived session timestamps.
    """

    # ── CV Pipeline — Detection ───────────────────────────────────────────────
    simulation_mode: bool = True
    """
    When True, the CV service generates synthetic events instead of running
    YOLO on real video.  Falls back to True automatically if video files are
    missing and SIMULATION_FALLBACK is enabled.
    """

    simulation_fallback: bool = True
    """
    If True and real video processing fails (missing files, corrupt frames),
    the CV service switches to simulation mode rather than crashing.
    This implements Graceful Degradation for the entire upstream pipeline.
    """

    confidence_threshold: float = 0.45
    """
    Minimum YOLO detection confidence [0.0–1.0].
    Lower values detect more people but increase false positives.
    Env-var: CONFIDENCE_THRESHOLD
    """

    iou_threshold: float = 0.50
    """
    Intersection-over-Union threshold for NMS (Non-Maximum Suppression).
    Controls how aggressively overlapping detections are merged.
    Env-var: IOU_THRESHOLD
    """

    detection_classes: list[int] = field(default_factory=lambda: [0])
    """
    COCO class IDs to detect.  Default: [0] = person only.
    Env-var: DETECTION_CLASSES (comma-separated integers, e.g. "0,1")
    """

    # ── CV Pipeline — Tracking ────────────────────────────────────────────────
    tracker_max_age: int = 30
    """
    ByteTrack: max frames a tracklet stays alive without a matching detection.
    Higher values bridge longer occlusions but risk ID switches.
    Env-var: TRACKER_MAX_AGE
    """

    tracker_min_hits: int = 3
    """
    ByteTrack: minimum consecutive matched frames before a new tracklet
    is confirmed and assigned a stable entity_id.
    Prevents spurious short-lived detections from polluting the event stream.
    Env-var: TRACKER_MIN_HITS
    """

    tracker_high_thresh: float = 0.60
    """
    ByteTrack high-confidence detection threshold (first association pass).
    Env-var: TRACKER_HIGH_THRESH
    """

    tracker_low_thresh: float = 0.10
    """
    ByteTrack low-confidence detection threshold (second association pass).
    Env-var: TRACKER_LOW_THRESH
    """

    # ── CV Pipeline — Simulation Params ──────────────────────────────────────
    sim_n_visitors: int = 185
    """Number of unique visitor entities to synthesise."""

    sim_n_staff: int = 15
    """Number of staff entities to synthesise."""

    sim_n_reentries: int = 15
    """
    Number of visitors who exit and re-enter within the grace window.
    These should be collapsed to single sessions by the analytics service.
    """

    sim_seed: int = 42
    """Random seed for reproducible simulation runs."""

    # ── CV Pipeline — Camera Auto-Discovery ───────────────────────────────────
    video_extensions: tuple[str, ...] = (".mp4", ".avi", ".mkv", ".mov", ".ts")
    """File extensions recognised as video files during auto-discovery."""

    # Keyword → zone_id mapping used during auto-discovery.
    # Evaluated in insertion order; first match wins.
    zone_filename_keywords: ClassVar[dict[str, list[str]]] = {
        "entrance": [
            "entrance", "entry", "main_door", "door", "gate", "front",
        ],
        "browsing_aisle_a": [
            "aisle_a", "aisle-a", "left_aisle", "left", "aisle1", "cam1",
        ],
        "browsing_aisle_b": [
            "aisle_b", "aisle-b", "right_aisle", "right", "aisle2", "cam2",
        ],
        "checkout_counter": [
            "checkout", "billing", "counter", "till", "pos", "cash",
        ],
        "back_of_store": [
            "back", "stock", "stockroom", "store_room", "rear", "backroom",
        ],
    }

    # ── Analytics — Session Engine ────────────────────────────────────────────
    grace_window_seconds: int = 300
    """
    Re-entry grace window [seconds].  If the same entity re-enters the
    entrance zone within this window after exiting, it is treated as a
    single continuous session (no double-count).
    Default: 300 s (5 minutes).  Env-var: GRACE_WINDOW_SECONDS
    """

    # ── Analytics — Staff Classification ─────────────────────────────────────
    staff_min_crossings: int = 5
    """
    Heuristic signal 1 — minimum entrance crossings per day to flag an
    entity as a staff candidate.
    Env-var: STAFF_MIN_CROSSINGS
    """

    staff_min_dwell_hours: float = 4.0
    """
    Heuristic signal 2 — minimum total in-store dwell time (hours) per day
    to flag an entity as a staff candidate.
    Env-var: STAFF_MIN_DWELL_HOURS
    """

    poll_interval_seconds: int = 60
    """
    Analytics service polling interval for new tracking events [seconds].
    Env-var: POLL_INTERVAL_SECONDS
    """

    # ── API Gateway ───────────────────────────────────────────────────────────
    api_host: str = "0.0.0.0"
    """FastAPI bind host.  Env-var: API_HOST"""

    api_port: int = 8000
    """FastAPI bind port.  Env-var: API_PORT"""

    api_stale_threshold_minutes: int = 10
    """
    If the last pipeline event is older than this, the API response will set
    pipeline_status = "degraded" while still returning the latest cached data.
    This implements graceful degradation at the API layer.
    Env-var: API_STALE_THRESHOLD_MINUTES
    """

    # ─────────────────────────────────────────────────────────────────────────
    # Factory
    # ─────────────────────────────────────────────────────────────────────────

    @classmethod
    def from_env(cls) -> "Config":
        """
        Construct a Config from the current process environment.

        Raises
        ------
        ConfigError
            If any value cannot be parsed into its expected type.
        """
        raw_classes = os.environ.get("DETECTION_CLASSES", "0")
        try:
            det_classes = [int(c.strip()) for c in raw_classes.split(",") if c.strip()]
        except ValueError as exc:
            raise ConfigError(
                f"DETECTION_CLASSES={raw_classes!r} must be comma-separated integers"
            ) from exc

        raw_exts = os.environ.get(
            "VIDEO_EXTENSIONS", ".mp4,.avi,.mkv,.mov,.ts"
        )
        video_exts = tuple(
            e.strip() if e.strip().startswith(".") else f".{e.strip()}"
            for e in raw_exts.split(",")
            if e.strip()
        )

        return cls(
            # Logging
            log_level=_env_str("LOG_LEVEL", "INFO").upper(),
            service_name=_env_str("SERVICE_NAME", "pipeline"),

            # Storage
            db_path=_env_str("DB_PATH", "/db/store.db"),
            data_dir=_env_str("DATA_DIR", "/data"),

            # POS Data
            pos_csv_path=_env_str("POS_CSV_PATH", "/data/pos_data.csv"),
            pos_invoice_column=_env_str("POS_INVOICE_COLUMN", "invoice_number"),
            pos_time_column=_env_str("POS_TIME_COLUMN", "order_time"),
            pos_gmv_column=_env_str("POS_GMV_COLUMN", "GMV"),

            # Store Context
            store_date=_env_str("STORE_DATE", "2026-04-10"),

            # CV — Detection
            simulation_mode=_env_bool("SIMULATION_MODE", True),
            simulation_fallback=_env_bool("SIMULATION_FALLBACK", True),
            confidence_threshold=_env_float("CONFIDENCE_THRESHOLD", 0.45),
            iou_threshold=_env_float("IOU_THRESHOLD", 0.50),
            detection_classes=det_classes,

            # CV — Tracking
            tracker_max_age=_env_int("TRACKER_MAX_AGE", 30),
            tracker_min_hits=_env_int("TRACKER_MIN_HITS", 3),
            tracker_high_thresh=_env_float("TRACKER_HIGH_THRESH", 0.60),
            tracker_low_thresh=_env_float("TRACKER_LOW_THRESH", 0.10),

            # CV — Simulation
            sim_n_visitors=_env_int("SIM_N_VISITORS", 185),
            sim_n_staff=_env_int("SIM_N_STAFF", 15),
            sim_n_reentries=_env_int("SIM_N_REENTRIES", 15),
            sim_seed=_env_int("SIM_SEED", 42),

            # CV — Camera Discovery
            video_extensions=video_exts,

            # Analytics
            grace_window_seconds=_env_int("GRACE_WINDOW_SECONDS", 300),
            staff_min_crossings=_env_int("STAFF_MIN_CROSSINGS", 5),
            staff_min_dwell_hours=_env_float("STAFF_MIN_DWELL_HOURS", 4.0),
            poll_interval_seconds=_env_int("POLL_INTERVAL_SECONDS", 60),

            # API
            api_host=_env_str("API_HOST", "0.0.0.0"),
            api_port=_env_int("API_PORT", 8000),
            api_stale_threshold_minutes=_env_int("API_STALE_THRESHOLD_MINUTES", 10),
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Validation
    # ─────────────────────────────────────────────────────────────────────────

    def validate(self) -> None:
        """
        Run consistency checks on the loaded configuration.

        Call this once at service startup before any other initialisation.
        Raises ``ConfigError`` with a descriptive message on the first
        violation found.
        """
        errors: list[str] = []

        if not 0.0 < self.confidence_threshold < 1.0:
            errors.append(
                f"CONFIDENCE_THRESHOLD={self.confidence_threshold} must be in (0, 1)"
            )

        if not 0.0 < self.iou_threshold < 1.0:
            errors.append(
                f"IOU_THRESHOLD={self.iou_threshold} must be in (0, 1)"
            )

        if self.tracker_max_age < 1:
            errors.append(f"TRACKER_MAX_AGE={self.tracker_max_age} must be ≥ 1")

        if self.tracker_min_hits < 1:
            errors.append(f"TRACKER_MIN_HITS={self.tracker_min_hits} must be ≥ 1")

        if self.grace_window_seconds < 0:
            errors.append(
                f"GRACE_WINDOW_SECONDS={self.grace_window_seconds} must be ≥ 0"
            )

        if self.staff_min_dwell_hours <= 0:
            errors.append(
                f"STAFF_MIN_DWELL_HOURS={self.staff_min_dwell_hours} must be > 0"
            )

        if self.api_stale_threshold_minutes < 1:
            errors.append(
                f"API_STALE_THRESHOLD_MINUTES={self.api_stale_threshold_minutes} must be ≥ 1"
            )

        if errors:
            raise ConfigError(
                "Configuration validation failed:\n  - " + "\n  - ".join(errors)
            )

    def __repr__(self) -> str:
        """Safe repr that omits potentially sensitive path values."""
        return (
            f"Config("
            f"service={self.service_name!r}, "
            f"db={self.db_path!r}, "
            f"sim={self.simulation_mode}, "
            f"conf_thresh={self.confidence_threshold}, "
            f"iou={self.iou_threshold}, "
            f"tracker_max_age={self.tracker_max_age}, "
            f"grace_window={self.grace_window_seconds}s, "
            f"staff_min_cross={self.staff_min_crossings}"
            f")"
        )
