"""
The register API — pos.meltingmomentscakes.com.

A separate application from the storefront/admin API, on its own hostname and
in its own container, sharing the codebase and the database but not the route
table. Two reasons it is worth the extra process:

  * A terminal on a shop counter should not be able to reach the customer
    accounts, the CMS or the bulk import endpoints. Narrowing the surface is
    worth more than any amount of per-endpoint checking.
  * Tills keep trading while the website is being deployed, restarted or
    hammered by a campaign, because they are no longer the same process.

    python -m app.pos_serve     (production: supervised, see that module)
    uvicorn app.pos_main:app    (local)
"""

from __future__ import annotations

import logging

from app.app_setup import (
    configure_observability,
    make_lifespan,
)
from app.pos_app import create_pos_app

# Structured logging and Sentry, before the app exists, so a failure during
# construction is still reported.
configure_observability(service="mm-pos-api")

logger = logging.getLogger("mm.pos")

#: RSS after `malloc_trim` above which the worker asks `app.pos_serve` for a
#: replacement. It boots at ~175-200 MB and each in-process FIFO replay ratchets
#: it up (`app.core.memory_telemetry`). The handover briefly runs old and new
#: side by side, so this sits well under the container's 384 MiB.
RECYCLE_ABOVE_MB = 280

# The app itself is defined once, in `app.pos_app`, so the MCP server can build
# the same route table in the storefront process without this module's
# process-wide logging setup. Hosts (POS_ALLOWED_HOSTS), CORS and the
# `is_pos_app` flag the device-token dependency reads are all set there.
app = create_pos_app(
    # The storefront app owns the i18n seed; two processes racing the same
    # upsert on boot buys nothing and can deadlock.
    lifespan=make_lifespan(
        "Melting Moments POS API", seed=False, recycle_above_mb=RECYCLE_ABOVE_MB
    ),
)
