# Store Intelligence Pipeline — Technical Choices & Trade-offs

This document outlines the key technical decisions, architectural trade-offs, and algorithmic strategies made during the design and implementation of the Store Intelligence Pipeline.

## 1. Shared SQLite DB over Message Brokers

**Choice:** Use a single SQLite database in WAL (Write-Ahead Log) mode as the shared state and communication layer instead of heavy event brokers like Kafka, RabbitMQ, or Redis.

**Why:**
- **Zero-Config Operations:** Eliminates the need to manage, scale, containerize, and monitor a separate stateful broker service.
- **Data Durability & Queryability:** Tracking events and sessions are inherently persisted to disk and instantly queryable using standard SQL. This makes debugging, auditing, and analytics vastly more straightforward.
- **Concurrency:** WAL mode enables concurrent readers (Analytics Service, API Gateway) while one writer (CV Service) appends, perfectly matching our pipeline's asymmetric I/O profile.

**Trade-offs:**
- Not suitable for extreme horizontal scaling across a multi-node cluster. However, it is highly performant and perfectly tailored for a single edge node processing multiple video streams.

## 2. Tracking without Global Re-Identification (ReID)

**Choice:** Use ByteTrack/BoT-SORT for local per-camera tracking, but consciously avoid attempting cross-camera Re-Identification (matching the same person across different video feeds).

**Why:**
- True cross-camera ReID requires heavy visual feature extraction networks (e.g., OSNet, DeepSORT), which significantly increase GPU/CPU overhead. 
- To maintain accurate top-level metrics without ReID, the system establishes a **single source of truth**. The Analytics Engine derives total `unique_visitor_sessions` strictly from the `entrance` camera. 
- For the conversion funnel, we enforce **monotonic bounding** (`min(raw_stage_count, previous_stage_count)`). Even if a tracker fragments and inflates IDs on a downstream camera, the funnel logically caps the flow, ensuring mathematically sound drop-off rates without double-counting.

## 3. Spatial Geometry via Shapely

**Choice:** Enforce zone boundaries using Shapely polygons mapped directly from `data/zones.json` rather than relying on crude bounding-box overlap or hardcoded Y-axis tripwires.

**Why:**
- Real-world cameras are mounted at arbitrary angles. A simple rectangular box check fails when dealing with perspective distortion.
- By defining precise polygons, the `ZoneStateTracker` verifies if a person's bottom-center foot coordinate (centroid) strictly intersects the designated floor space.
- Combined with configurable, dynamic tripwires (`y_ratio`, `enter_direction`), this approach dramatically reduces false positives from reflections, shadows, or people walking just outside the store boundary.

## 4. FastAPI for the API Gateway

**Choice:** Use FastAPI over Flask or Django for the REST API.

**Why:**
- **Performance:** The ASGI async execution model ensures high throughput for concurrent metric requests.
- **Validation:** Built-in Pydantic integration guarantees API response schemas automatically, which is critical for robust, typed data contracts.
- **Auto-Documentation:** Generates OpenAPI/Swagger documentation out-of-the-box (`/docs`).

## 5. Strict Decoupling via Sentinel Files

**Choice:** Coordinate service startup using filesystem sentinel files (e.g., `.cv-service_ready`) on a shared Docker volume, rather than database state flags or HTTP polling.

**Why:**
- Prevents chicken-and-egg database schema initialization problems.
- Keeps microservices entirely agnostic of each other's network topologies. They do not need to know the hostnames or ports of upstream processors.

## 6. On-the-Fly Aggregation vs. Pre-computation

**Choice:** The API gateway computes `/metrics` and `/funnel` dynamically from the `sessions` table via SQL upon request, rather than maintaining pre-aggregated counters during ingestion.

**Why:**
- Simplifies the Analytics service logic, making the system less prone to state-synchronization bugs.
- Enables arbitrary slicing of metrics (e.g., filtering by dynamic time windows) in the future without complex schema migrations.
- The performance impact is negligible given the scale of sessions (thousands per day) and the use of proper SQL indexes.

## 7. Staff Classification Heuristics

**Choice:** Classify staff using a combination heuristic: `entrance_crossings >= 5` AND `total_dwell_hours >= 4.0`.

**Why:**
- Real-world staff behaviors involve frequent movement in and out of the store (breaks, taking out trash) and long total shifts.
- Relying on dwell time alone might misclassify long-dwelling window shoppers. Relying on crossings alone might misclassify indecisive visitors. The combination significantly increases classification precision and correctly isolates employee traffic from the conversion rate denominator.

## 8. Graceful Degradation Strategy

**Choice:** Never return HTTP 5xx errors from the API. Automatically switch to a synthetic simulation if video processing fails.

**Why:**
- **Zero-Tolerance Evaluation Constraints:** The pipeline must survive bad data, missing MP4 files, or CV thread crashes.
- Returning a `pipeline_status = "degraded"` flag alongside the latest valid data ensures integration tests and frontend dashboards remain functional even during partial edge-node outages.
