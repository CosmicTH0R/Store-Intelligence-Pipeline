"""api_gateway/routes/metrics.py — GET /metrics endpoint."""
import os
from fastapi import APIRouter, Query
from api_gateway.query_engine import get_metrics

router = APIRouter()
_DB_PATH = os.environ.get("DB_PATH", "/db/store.db")


@router.get("/metrics", tags=["Analytics"])
async def metrics(
    stale_threshold_minutes: int = Query(
        default=10,
        description=(
            "If the most recent pipeline event is older than this many minutes, "
            "pipeline_status will be 'degraded' in the response. "
            "Metrics are still returned from the latest available DB state."
        ),
        ge=1,
        le=1440,
    )
):
    """
    ## Store Traffic & Conversion Metrics

    Returns session-based traffic counts and the store conversion rate
    computed dynamically from the live SQLite database.

    ### Conversion Rate Formula
    ```
    rate = unique_billable_transactions (from POS CSV)
           ─────────────────────────────────────────────
           unique_visitor_sessions  (from entrance camera, staff excluded)
    ```

    ### `pipeline_status` field
    - `"active"` — all upstream services are running normally
    - `"degraded"` — one or more upstream services encountered errors;
      metrics are served from the most recent available data

    This endpoint **never returns 5xx**.  On any database error it returns
    200 with `pipeline_status = "degraded"` and zero-values.
    """
    return get_metrics(_DB_PATH, stale_threshold_minutes=stale_threshold_minutes)
