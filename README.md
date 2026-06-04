# Store Intelligence Pipeline

An enterprise-grade computer vision and analytics pipeline designed to convert raw CCTV store footage and Point-of-Sale (POS) transaction logs into structured, highly-reliable retail metrics.

This system guarantees stability through strict microservice decoupling, in-memory SQLite Write-Ahead Logging (WAL) concurrency, rigorous Shapely spatial geometry, and built-in graceful degradation mechanisms that ensure the API never fails.

## 🚀 Key Features

- **Spatial Polygon Geometry:** Uses `shapely` and exact JSON definitions (`data/zones.json`) to map coordinate centroids. Detections are dynamically strictly filtered ensuring precise physical boundary enforcement.
- **Monotonic Funnel Integrity:** Overcomes fragmented visual tracking (lack of cross-camera ReID) by algorithmically forcing downstream conversion stages to strictly constrain on upstream stages using a $min(raw, prev)$ monotonic invariant bounding formula.
- **Graceful API Degradation:** The API Gateway is designed to **never crash**. If the upstream Computer Vision or Analytics services fail, the API automatically serves the latest valid cached metrics with a `pipeline_status = "degraded"` flag.
- **Robust Staff Classification:** Differentiates genuine customers from store staff using a dual-heuristic of high-crossing frequency and extended dwell times to prevent skewed conversion rates.
- **Zero-Touch Configuration:** Computer vision detection parameters (like YOLO Confidence and ByteTrack Max Age) are fully tunable at runtime through standard environment variables via Docker Compose.

---

## 🏗️ Architecture at a Glance

The pipeline uses three containerized microservices communicating seamlessly over an in-memory SQLite database:

1. **CV Service (`cv_service`):** Ingests video streams using a dedicated thread per camera. Employs YOLOv8 + ByteTrack/BoT-SORT for object detection. Calculates zone intersections via Shapely and emits immutable `tracking_events`.
2. **Analytics Service (`analytics_service`):** Ingests POS logs, polls the tracking database, and manages the Session State Machine to deduplicate re-entries within a configurable 5-minute grace window.
3. **API Gateway (`api_gateway`):** A FastAPI server that dynamically aggregates the SQL sessions and POS transactions on-the-fly.

*For deep architectural details and trade-offs, see [DESIGN.md](./DESIGN.md) and [CHOICES.md](./CHOICES.md).*

---

## 📂 Directory Structure

```text
store-intelligence/
├── analytics_service/      # POS data ingestion and Session state machine
├── api_gateway/            # FastAPI layer for aggregating metrics and funnel
├── cv_service/             # YOLOv8 + ByteTrack computer vision and Shapely filtering
├── data/                   # Video assets, zones.json, and pos_data.csv
├── frontend/               # React (Vite) real-time interactive dashboard
├── shared/                 # Shared SQLite WAL logic, config, and structured logging
├── docker-compose.yml      # Orchestrates all microservices 
├── .env.example            # Zero-touch configurable environment variables
├── README.md               # You are here
├── DESIGN.md               # Technical architectural diagrams and data contracts
└── CHOICES.md              # Engineering trade-offs and decision logs
```

---

## 🚦 Getting Started

### Prerequisites
- [Docker](https://docs.docker.com/get-docker/)
- [Docker Compose](https://docs.docker.com/compose/install/)
- Node.js (Optional, for running the frontend separately)

### Quickstart

1. **Clone the repository and set up environment overrides (Optional):**
   ```bash
   cp .env.example .env
   ```
2. **Boot the entire pipeline:**
   ```bash
   docker compose up -d --build
   ```
   *The Compose orchestration relies on internal sentinels and will automatically spin up the CV service, followed by the Analytics Engine, and finally the API.*

3. **Verify Health:**
   ```bash
   curl -s http://localhost:8000/health
   curl -s http://localhost:8000/metrics
   ```

4. **Launch the Real-time Dashboard:**
   Navigate into the frontend folder to run the React UI:
   ```bash
   cd frontend
   npm install
   npm run dev
   ```
   *Open [http://localhost:3000](http://localhost:3000) to view the live dashboard.*

---

## 📡 API Endpoints

The API Gateway runs on `http://localhost:8000`. Full interactive Swagger documentation is available at `http://localhost:8000/docs`.

### `GET /metrics`
Returns store traffic counts and the primary conversion rate (unique POS transactions divided by unique valid visitors).

```json
{
  "generated_at": "2026-06-01T07:50:16Z",
  "pipeline_status": "active",
  "traffic": {
    "unique_visitor_sessions": 2,
    "staff_filtered_count": 0
  },
  "transactions": {
    "unique_billable_transactions": 24
  },
  "conversion": {
    "rate": 12.0,
    "rate_pct": "1200.00%",
    "numerator": 24,
    "denominator": 2,
    "valid": false
  }
}
```

### `GET /funnel`
Returns the 5-stage visitor drop-off funnel from store entry to final purchase, bounded monotonically.

```json
{
  "generated_at": "2026-06-01T07:50:24Z",
  "pipeline_status": "active",
  "funnel_stages": [
    {
      "stage": "entrance",
      "label": "Store Entry",
      "count": 2,
      "pct_of_top": 1.0,
      "drop_off_to_next": 0.0
    },
    {
      "stage": "purchase",
      "label": "Completed Purchase (POS)",
      "count": 2,
      "pct_of_top": 1.0,
      "drop_off_to_next": null
    }
  ],
  "summary": {
    "monotone_invariant_valid": true
  }
}
```

---

## ⚙️ Configuration

The pipeline requires **zero hardcoded magic numbers**. You can tune everything from YOLO tracking sensitivities to staff dwell-time thresholds in your `.env` file. See `.env.example` for the full list of exposed environment variables.
