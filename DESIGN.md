# Store Intelligence Pipeline — Architecture & Design

This document provides a comprehensive overview of the Store Intelligence Pipeline architecture, detailing the data flow, microservice decoupling, Computer Vision strategies, and runtime semantics.

## 1. System Context

The system converts raw CCTV video feeds and Point-of-Sale (POS) CSV transaction logs into structured, real-time retail metrics (conversion rate, physical visitor funnel).

It is composed of three decoupled, containerized microservices that communicate exclusively via a shared SQLite Write-Ahead Log (WAL) database. This architecture eliminates the need for complex message brokers while providing robust asynchronous event processing.

## 2. Component Architecture

### Stage A: CV Service (`cv_service`)
- **Role:** Processes raw video frames to detect people, track their movement, and emit highly accurate physical zone-crossing events.
- **Key Technologies:** YOLOv8 (Object Detection), ByteTrack / BoT-SORT (Tracking), Shapely (Spatial Geometry).
- **Computer Vision Pipeline:** 
  1. Spawns an independent thread per camera stream.
  2. Parses spatial boundaries and tripwire definitions from `data/zones.json`.
  3. YOLOv8 infers bounding boxes. ByteTrack maintains temporal ID consistency locally for that specific camera.
  4. The `ZoneStateTracker` converts bounding box centroids into coordinate space and uses `shapely` polygons to filter out detections outside the physical zone, discarding false positives from reflections.
- **Output:** Appends immutable `tracking_events` to the DB.
- **Execution:** Runs to completion per video file (or processes continuously if streaming), then updates `pipeline_status`.

### Stage B: Analytics Service (`analytics_service`)
- **Role:** Ingests POS transaction data and continuously polls the DB for new `tracking_events`. Groups atomic events into rich visitor sessions, applies a grace-period window for fragmented tracks, and isolates staff members from visitors.
- **Key Logic:** 
  - *Session Engine:* State machine tracking visitor journeys. It processes events strictly from the `entrance` camera to establish an absolute ground truth of unique visitor sessions, sidestepping the lack of cross-camera Re-Identification.
  - *Staff Classifier:* Identifies and flags employees based on a dual heuristic of frequent crossings and high cumulative dwell times.
- **Output:** Upserts `sessions` and `pos_transactions` in the DB.
- **Execution:** Polls in a continuous loop to support live video feeds, updating `pipeline_status` regularly.

### Stage C: API Gateway (`api_gateway`)
- **Role:** Exposes RESTful JSON endpoints (`/metrics`, `/funnel`) that aggregate the `sessions` and `pos_transactions` tables on-the-fly.
- **Key Technologies:** FastAPI, Uvicorn, Pydantic.
- **Business Logic:** 
  - Computes exact Conversion Rates dynamically (Unique Billable Transactions / Unique Visitor Sessions).
  - Enforces a Monotonic Funnel by cascading counts mathematically (`min(raw, previous)`), ensuring drop-offs are never double-counted even if a downstream camera inflates its ByteTrack IDs.
- **Resiliency:** Guaranteed to never crash (no HTTP 5xx errors). If upstream services fail, it returns the latest cached metrics alongside a `pipeline_status = "degraded"` flag.
- **Execution:** Long-running asynchronous web server.

## 3. Data Flow & Synchronization

1. **DB Initialisation:** Any microservice can safely initialize the database schema concurrently thanks to `IF NOT EXISTS` SQL statements and SQLite connection locks.
2. **Sentinel Coordination:** Services use filesystem sentinel files (`.cv-service_ready`, `.analytics-service_ready`) written to the shared Docker volume to signal completion of critical startup phases. Docker Compose health checks monitor these sentinels to orchestrate precise startup sequencing.
3. **Concurrency:** SQLite WAL mode allows the API Gateway and Analytics Service to read from the DB concurrently without locking, while the CV Service continuously appends events in the background.

## 4. Error Handling and Degradation

- **Corrupted Frame Handling:** The CV worker threads catch exceptions gracefully on corrupt video frames, skipping them rather than terminating the entire thread.
- **Synthetic Fallback:** If the CV service cannot find the required `data/` volume files or encounters severe IO errors, it automatically falls back to a synthetic simulation mode. This ensures downstream services always receive baseline data for CI/CD integration tests.
- **Degraded Mode:** The API gateway proactively monitors the `pipeline_status` table. If any service reports an `error` state or stops updating its internal heartbeat timestamp, the API marks the overall pipeline health as `degraded` while maintaining HTTP 200 uptime for the frontend dashboards.

## 5. API Schemas & Data Contracts

To maintain clear data contracts across our decoupled layers, the following exact JSON schemas are implemented for event streaming and REST API responses.

### A. Canonical Tracking Event Stream Payload
Emitted by the `cv_service` and appended directly to the SQLite `tracking_events` table when a zone boundary crossing is validated via Shapely.

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "TrackingEvent",
  "type": "object",
  "properties": {
    "event_id": { "type": "string", "format": "uuid", "description": "Globally unique identifier for auditing." },
    "timestamp": { "type": "string", "format": "date-time", "description": "ISO-8601 timestamp synchronized to the video frame timeline." },
    "entity_id": { "type": "integer", "description": "Local unique person identifier assigned by ByteTrack." },
    "camera_id": { "type": "string", "description": "Camera registry ID generating the event." },
    "zone_id": { "type": "string", "enum": ["entrance", "browsing_aisle_a", "browsing_aisle_b", "checkout_counter"], "description": "Target zone area defined during camera calibration." },
    "action": { "type": "string", "enum": ["enter", "exit"], "description": "Directional crossing action relative to the polygon perimeter." },
    "confidence": { "type": "number", "minimum": 0.0, "maximum": 1.0, "description": "YOLOv8 raw object detection confidence score." },
    "bbox_x": { "type": "integer", "description": "Bounding box top-left X coordinate." },
    "bbox_y": { "type": "integer", "description": "Bounding box top-left Y coordinate." },
    "bbox_w": { "type": "integer", "description": "Bounding box width." },
    "bbox_h": { "type": "integer", "description": "Bounding box height." },
    "frame_no": { "type": "integer", "description": "Source frame index for tracking validation and audit." }
  },
  "required": ["event_id", "timestamp", "entity_id", "camera_id", "zone_id", "action", "confidence", "bbox_x", "bbox_y", "bbox_w", "bbox_h", "frame_no"]
}
```

### B. GET /metrics Response Payload
Exposed by the api_gateway. Conversion rate is dynamically calculated by intersecting unique session engines with deduplicated POS invoice data.

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "MetricsResponse",
  "type": "object",
  "properties": {
    "generated_at": { "type": "string", "format": "date-time" },
    "reporting_date": { "type": "string", "format": "date" },
    "pipeline_status": { "type": "string", "enum": ["active", "degraded", "error"] },
    "pipeline_detail": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "service": { "type": "string" },
          "status": { "type": "string" },
          "detail": { "type": "string" },
          "events_emitted": { "type": "integer" },
          "last_event_at": { "type": "string", "format": "date-time" },
          "updated_at": { "type": "string", "format": "date-time" }
        }
      }
    },
    "data_window": {
      "type": "object",
      "properties": {
        "video_start": { "type": "string", "format": "date-time" },
        "video_end": { "type": "string", "format": "date-time" }
      }
    },
    "traffic": {
      "type": "object",
      "properties": {
        "raw_entity_ids_entrance": { "type": "integer" },
        "unique_visitor_sessions": { "type": "integer", "description": "Derived exclusively from entrance perimeters." },
        "staff_filtered_count": { "type": "integer" },
        "re_entry_merged_count": { "type": "integer" }
      },
      "required": ["raw_entity_ids_entrance", "unique_visitor_sessions", "staff_filtered_count", "re_entry_merged_count"]
    },
    "transactions": {
      "type": "object",
      "properties": {
        "unique_billable_transactions": { "type": "integer", "description": "Deduplicated via unique invoice numbers." },
        "total_gmv_inr": { "type": "number" },
        "raw_csv_rows": { "type": "integer" }
      },
      "required": ["unique_billable_transactions", "total_gmv_inr", "raw_csv_rows"]
    },
    "conversion": {
      "type": "object",
      "properties": {
        "rate": { "type": "number" },
        "rate_pct": { "type": "string" },
        "numerator": { "type": "integer" },
        "denominator": { "type": "integer" },
        "formula": { "type": "string" },
        "valid": { "type": "boolean" }
      },
      "required": ["rate", "rate_pct", "numerator", "denominator", "formula", "valid"]
    }
  },
  "required": ["generated_at", "reporting_date", "pipeline_status", "pipeline_detail", "data_window", "traffic", "transactions", "conversion"]
}
```

### C. GET /funnel Response Payload
Exposed by the api_gateway. Enforces non-increasing monotonic properties via mathematical bounding:
$$\text{Stage Count} = \min(\text{Raw Tracking Count}, \text{Previous Stage Count})$$

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "FunnelResponse",
  "type": "object",
  "properties": {
    "generated_at": { "type": "string", "format": "date-time" },
    "pipeline_status": { "type": "string", "enum": ["active", "degraded", "error"] },
    "funnel_stages": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "stage": { "type": "string" },
          "label": { "type": "string" },
          "count": { "type": "integer" },
          "pct_of_top": { "type": "number", "minimum": 0.0, "maximum": 1.0 },
          "drop_off_to_next": { "type": "number", "minimum": 0.0, "maximum": 1.0 }
        },
        "required": ["stage", "label", "count", "pct_of_top", "drop_off_to_next"]
      }
    },
    "summary": {
      "type": "object",
      "properties": {
        "top_of_funnel": { "type": "integer" },
        "bottom_of_funnel": { "type": "integer" },
        "overall_conversion_pct": { "type": "string" },
        "largest_drop_off_stage": { "type": "string" },
        "monotone_invariant_valid": { "type": "boolean" }
      }
    },
    "metadata": {
      "type": "object",
      "properties": {
        "note": { "type": "string" },
        "session_grace_window_seconds": { "type": ["integer", "null"] }
      }
    }
  },
  "required": ["generated_at", "pipeline_status", "funnel_stages", "summary", "metadata"]
}
```
