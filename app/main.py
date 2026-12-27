"""FastAPI application entrypoint for Tomato Live."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.cache import cache
from app.config import settings
from app.database import init_db
from app.errors import register_exception_handlers
from app.routes import auth, eval as eval_routes, orders, payments, riders, support
from app.services.dispatch_service import dispatch_worker


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize database tables and run the async dispatch worker."""
    init_db()
    await dispatch_worker.start()
    try:
        yield
    finally:
        await dispatch_worker.stop()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="Tomato Live order dispatch, live tracking, payments & AI support backend.",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    register_exception_handlers(app)

    app.include_router(auth.router)
    app.include_router(orders.router)
    app.include_router(riders.router)
    app.include_router(payments.router)
    app.include_router(support.router)
    app.include_router(eval_routes.router)

    @app.get("/health", tags=["Health"], summary="Service health check")
    def health() -> dict[str, str]:
        return {
            "status": "ok",
            "cache_backend": cache.backend,
            "database": "sqlite" if settings.effective_database_url.startswith("sqlite") else "postgresql",
        }

    return app


app = create_app()
