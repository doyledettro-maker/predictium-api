"""
Predictium API - FastAPI Application Entry Point

NBA predictions platform backend with:
- Cognito JWT authentication
- Stripe subscription management
- S3-based prediction storage
- PostgreSQL user/subscription database
"""

import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.config import get_settings
from app.db.database import async_session_maker, engine
from app.models.page_view import PageView
from app.models.twitter_follower_snapshot import TwitterFollowerSnapshot
from app.routers import (
    analytics_router,
    auth_router,
    billing_router,
    devices_router,
    health_router,
    me_router,
    meta_router,
    predictions_router,
    webhooks_router,
)
from app.services.cognito import cognito_service
from app.routers.devices import prune_stale_devices
from app.services.report_scheduler import daily_report_loop

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


async def stale_device_loop() -> None:
    """Once a day, delete push devices not seen for 30 days."""
    import asyncio

    while True:
        try:
            async with async_session_maker() as db:
                removed = await prune_stale_devices(db)
            if removed:
                logger.info("Pruned %d stale push device(s)", removed)
        except Exception as e:  # table missing before the migration, DB down
            logger.warning("Stale device prune skipped (%s)", type(e).__name__)
        await asyncio.sleep(24 * 3600)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Application lifespan manager.
    
    Handles startup and shutdown tasks:
    - Startup: Log configuration, verify connections
    - Shutdown: Clean up resources
    """
    settings = get_settings()

    # Startup
    logger.info(f"Starting Predictium API ({settings.app_env})")
    logger.info(f"CORS origins: {settings.cors_origins}")
    cors_warning = settings.cors_origins_warning()
    if cors_warning:
        logger.warning(cors_warning)
    if settings.founder_exceptions_malformed:
        logger.error(
            f"ALERT FOUNDER_EXCEPTION_SUBS has {settings.founder_exceptions_malformed} malformed entry(s), ignored. "
            "Whoever was meant does not get founder pricing. Correct the setting; it takes account ids, separated by commas."
        )

    # Ensure the analytics table exists (idempotent; canonical DDL also lives
    # in Predictium_Front_End/database/migrations/006_page_views.sql)
    report_task = None
    if settings.analytics_ingest_key:
        try:
            import asyncio

            async with engine.begin() as conn:
                await conn.run_sync(
                    PageView.metadata.create_all,
                    tables=[PageView.__table__, TwitterFollowerSnapshot.__table__],
                )
                # create_all never alters an existing table. Columns added
                # after 006 are applied here idempotently so a deploy is
                # self-healing (canonical DDL: Predictium_Front_End/database/
                # migrations/008_page_views_utm_content.sql).
                await conn.execute(
                    text("ALTER TABLE page_views ADD COLUMN IF NOT EXISTS utm_content VARCHAR(128)")
                )
            report_task = asyncio.create_task(daily_report_loop())
        except Exception:
            logger.exception("Analytics startup failed; analytics endpoints may be degraded")

    import asyncio

    prune_task = asyncio.create_task(stale_device_loop())

    yield

    # Shutdown
    logger.info("Shutting down Predictium API")
    if report_task:
        report_task.cancel()
    prune_task.cancel()
    await cognito_service.close()


# Create FastAPI app
settings = get_settings()

app = FastAPI(
    title="Predictium API",
    description="NBA predictions platform backend",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if not settings.is_production else None,
    redoc_url="/redoc" if not settings.is_production else None,
)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    """On /devices, a 422 never echoes what was sent: it could be a push token."""
    if request.url.path.startswith("/devices"):
        errors = [
            {k: v for k, v in err.items() if k in ("type", "loc", "msg")}
            for err in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})
    return await request_validation_exception_handler(request, exc)


# Include routers
app.include_router(health_router)
app.include_router(meta_router)
app.include_router(auth_router)
app.include_router(predictions_router)
app.include_router(billing_router)
app.include_router(webhooks_router)
app.include_router(analytics_router)
app.include_router(devices_router)
app.include_router(me_router)


@app.get("/")
async def root():
    """Root endpoint with API info."""
    return {
        "name": "Predictium API",
        "version": "1.0.0",
        "status": "operational",
    }


if __name__ == "__main__":
    import uvicorn
    
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=not settings.is_production,
    )
