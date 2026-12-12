"""
The register application, built — without booting anything.

`app.pos_main` is the process entrypoint: it configures logging and Sentry for
`mm-pos-api` and attaches the lifespan (pool warm-up, memory recycling). Both
of those belong to *a process*, so importing `pos_main` from anywhere else
would re-point the importer's logging at the register's service name.

The MCP server (`app.services.mcp.dispatch`) needs the register's route table
inside the storefront process — to describe the POS operations and to call
them in-process as the signed-in staff member, through exactly the middleware,
dependencies and permission checks a terminal goes through. It builds its copy
here, with no lifespan, so there is one definition of what the register app is
and two ways to run it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

from app.api.v1.pos_router import pos_api_router
from app.app_setup import add_system_endpoints, configure
from app.core.config import settings

__all__ = ["create_pos_app"]


def create_pos_app(*, lifespan: Callable[[FastAPI], Any] | None = None) -> FastAPI:
    """The register API, configured and routed. *lifespan* only in the process
    that serves it (`app.pos_main`)."""
    app = FastAPI(
        title="Melting Moments POS API",
        description="Register API for the Melting Moments point of sale",
        version="0.1.0",
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None if settings.is_production else "/redoc",
        openapi_url=None if settings.is_production else "/openapi.json",
        lifespan=lifespan,
    )

    # Read by the device-token dependency: a paired terminal authenticates here
    # and nowhere else.
    app.state.is_pos_app = True

    configure(
        app,
        allowed_hosts=settings.POS_ALLOWED_HOSTS,
        cors_origins=settings.POS_CORS_ORIGINS,
    )
    add_system_endpoints(app, service="mm-pos-api")

    app.include_router(pos_api_router, prefix="/api/v1")
    return app
