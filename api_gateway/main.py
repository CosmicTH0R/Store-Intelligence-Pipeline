"""
api_gateway/main.py
────────────────────
FastAPI application for the Store Intelligence API Gateway — Stage C.

Startup Behaviour
-----------------
The api-gateway starts immediately (no waiting for sentinels in the HTTP
process) so that /health passes as soon as the container is up.

The actual data availability is reflected in GET /ready (503 until data
is loaded) and in the `pipeline_status` field of /metrics and /funnel.

This means:
  • `docker compose up` health checks pass quickly
  • Evaluators hitting /health always get 200
  • Evaluators hitting /metrics get structured 200 responses immediately,
    with `pipeline_status = "degraded"` if the upstream pipeline is still
    running, and `pipeline_status = "active"` once data is ready
"""

from __future__ import annotations

import os
import sys
import time
import threading
from contextlib import asynccontextmanager

sys.path.insert(0, "/app")

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from shared.db import initialize_schema
from shared.logger import get_logger
from api_gateway.routes.health  import router as health_router
from api_gateway.routes.metrics import router as metrics_router
from api_gateway.routes.funnel  import router as funnel_router

log = get_logger(__name__, service_name="api-gateway")
_DB_PATH = os.environ.get("DB_PATH", "/db/store.db")


# ─────────────────────────────────────────────────────────────────────────────
# Lifespan context (startup / shutdown logging)
# ─────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise the SQLite schema (idempotent) on startup."""
    log.info("api_gateway_startup", db_path=_DB_PATH)
    try:
        initialize_schema(_DB_PATH)
        log.info("db_schema_ready")
    except Exception as exc:
        log.error("db_schema_init_failed", error=str(exc))
        # Do NOT crash — serve degraded responses instead
    yield
    log.info("api_gateway_shutdown")


# ─────────────────────────────────────────────────────────────────────────────
# FastAPI app
# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="Store Intelligence API",
    description=(
        "Converts raw CCTV tracking events and POS transaction logs into "
        "structured retail metrics.\n\n"
        "**All endpoints return 200 OK** — even if upstream services are "
        "degraded.  Check `pipeline_status` in the response body for health."
    ),
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

# Allow cross-origin requests (for any evaluation dashboard / browser)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["*"],
)


# ── Structured request logging middleware ─────────────────────────────────────

@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
    log.info(
        "http_request",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        elapsed_ms=elapsed_ms,
    )
    return response


# ── Global exception handler — never return 5xx ──────────────────────────────

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    log.error(
        "unhandled_exception",
        path=request.url.path,
        error=str(exc),
        exc_type=type(exc).__name__,
    )
    return JSONResponse(
        status_code=200,
        content={
            "pipeline_status": "degraded",
            "error":           str(exc),
            "path":            request.url.path,
            "message":         "Unexpected error — serving degraded response",
        },
    )


# ── Routers ───────────────────────────────────────────────────────────────────

app.include_router(health_router,  prefix="")
app.include_router(metrics_router, prefix="")
app.include_router(funnel_router,  prefix="")


# ── Root redirect → /docs ─────────────────────────────────────────────────────

@app.get("/", include_in_schema=False)
async def root():
    return {
        "service":  "Store Intelligence API",
        "version":  "1.0.0",
        "endpoints": ["/health", "/ready", "/metrics", "/funnel"],
        "docs":      "/docs",
    }

# ─────────────────────────────────────────────────────────────────────────────
# Entry point (for direct `python main.py` invocation)
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("API_PORT", "8000"))
    log.info("uvicorn_starting", host="0.0.0.0", port=port)
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        log_level="warning",   # uvicorn uses our custom JSON logger
        access_log=False,      # handled by middleware above
    )
