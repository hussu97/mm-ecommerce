"""Print what the direct-portal availability reconcile would write — and write
nothing.

`portal_availability` keeps a non-Foodics branch's own Careem / noon /
Deliveroo outlets in step with MM's availability (Keeta is planned by the
headed worker against its own read and reported on its command). Deliveroo's
plan is read from its live item availability (Live orders → Menu items) with
the self-serve draft saying which product offers which size; what it would
write is one PUT of the outlet's Sold out today / Off the menu lists. This runs one planning pass the way the
loop would and prints the plan: every item it would take off or put back on,
every size held back by `off_only`, every shared size code the products
disagree on, and every portal item nothing in MM matches. It reads the portals
and the database; it never calls a portal write, whatever
`PORTAL_AVAILABILITY_LIVE_CHANNELS` says.

    docker exec -w /app -e PYTHONPATH=/app <api container> \\
        python -m scripts.portal_availability_report [--off-only]

Review this before listing a channel live.
"""

from __future__ import annotations

import argparse
import asyncio

from app.core.config import settings
from app.core.database import SchedulerSessionFactory
from app.services.aggregators import portal_availability as pa


async def main(off_only: bool) -> None:
    if off_only:
        settings.PORTAL_AVAILABILITY_DIRECTION = "off_only"
    async with SchedulerSessionFactory() as db:
        refs = await pa.direct_portal_branches(db)
    if not refs:
        print("No active non-Foodics branch is mapped to a direct portal.")
        return
    for ref in refs:
        # plan_branch only reads; apply_plans (the writer) is never called here.
        plans, _ = await pa.plan_branch(ref)
        print(pa.render(ref.branch_name, plans))
        if pa.KEETA in ref.outlets:
            print(
                "-- keeta: planned by the worker against its own read — see the "
                "latest keeta_item_status command's result"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--off-only",
        action="store_true",
        help="plan as PORTAL_AVAILABILITY_DIRECTION=off_only would",
    )
    asyncio.run(main(parser.parse_args().off_only))
