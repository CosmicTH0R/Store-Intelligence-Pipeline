"""api_gateway/routes/health.py — /health and /ready endpoints."""
import os
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from api_gateway.query_engine import get_health, get_readiness

router = APIRouter()
_DB_PATH = os.environ.get("DB_PATH", "/db/store.db")


@router.get("/health", tags=["Operations"])
async def health():
    """
    Liveness probe. Returns 200 as long as the process is alive.
    Used by Docker Compose health checks for the api-gateway service.
    """
    return get_health(_DB_PATH)


@router.get("/ready", tags=["Operations"])
async def ready():
    """
    Readiness probe. Returns 200 only when the DB is accessible and
    POS data has been loaded. Used to verify the pipeline is warmed up.
    """
    result = get_readiness(_DB_PATH)
    status_code = 200 if result.get("ready") else 503
    return JSONResponse(content=result, status_code=status_code)
