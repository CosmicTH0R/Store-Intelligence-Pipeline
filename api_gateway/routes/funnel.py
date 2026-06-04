"""api_gateway/routes/funnel.py — GET /funnel endpoint."""
import os
from fastapi import APIRouter
from api_gateway.query_engine import get_funnel

router = APIRouter()
_DB_PATH = os.environ.get("DB_PATH", "/db/store.db")


@router.get("/funnel", tags=["Analytics"])
async def funnel():
    """
    ## Visitor Drop-off Funnel

    Returns a 5-stage funnel showing how visitors progress from store
    entry to purchase completion.

    ### Stages (in order)
    1. **entrance** — Unique deduplicated visitor sessions (staff excluded)
    2. **browsing_aisle_a** — Unique visitors seen in the Left Aisle camera
    3. **browsing_aisle_b** — Unique visitors seen in the Right Aisle camera
    4. **checkout_counter** — Unique visitors seen at the Billing Counter camera
    5. **purchase** — Completed purchases (unique invoices from POS CSV)

    ### Monotone Guarantee
    Each stage count is guaranteed to be ≤ the previous stage count.
    The `summary.monotone_invariant_valid` field confirms this at runtime.

    ### `pipeline_status` field
    - `"active"` — upstream services healthy
    - `"degraded"` — metrics served from latest cached DB state

    This endpoint **never returns 5xx**.
    """
    return get_funnel(_DB_PATH)
