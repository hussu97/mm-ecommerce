"""The catalog-sync drain finishes every pending job in one tick, against a real
database.

`sync_product` commits per integrator, which expires every row the session has
loaded. The drain used to read its batch of jobs as rows up front, so touching
the second job lazy-loaded an expired row outside a greenlet (MissingGreenlet):
each tick finished one job and crashed, and a 27-product Christmas launch queued
at one product per 15 minutes.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.catalog_sync import OUTBOX_DONE, OUTBOX_PENDING, CatalogSyncOutbox
from app.models.product import Product
from app.services.aggregators import catalog_sync

DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        not DATABASE_URL, reason="needs a database — set TEST_DATABASE_URL"
    ),
    pytest.mark.asyncio,
]


async def test_one_tick_drains_every_pending_job(monkeypatch):
    engine = create_async_engine(DATABASE_URL)
    Session = async_sessionmaker(engine)  # expire_on_commit=True, like the app's
    tag = uuid.uuid4().hex[:8]
    async with Session() as db:
        await db.execute(
            delete(CatalogSyncOutbox).where(CatalogSyncOutbox.status == OUTBOX_PENDING)
        )
        products = [
            Product(name=f"Drain {i}", slug=f"pytest-drain-{tag}-{i}") for i in range(3)
        ]
        db.add_all(products)
        await db.flush()
        ids = [p.id for p in products]
        db.add_all(CatalogSyncOutbox(product_id=i, reason="test") for i in ids)
        await db.commit()

    seen: list = []

    async def fake_sync(db, *, product_id, dry_run):
        # Like the real one: commits per system, which expires the session.
        seen.append(product_id)
        await db.commit()
        return {"ok": True}

    monkeypatch.setattr(catalog_sync, "sync_product", fake_sync)
    monkeypatch.setattr(settings, "CATALOG_SYNC_ENABLED", True)
    try:
        async with Session() as db:
            summary = await catalog_sync.process_outbox(db)
        assert summary == {"processed": 3, "errors": 0}
        assert sorted(seen) == sorted(ids)
        async with Session() as db:
            statuses = (
                await db.execute(
                    select(CatalogSyncOutbox.status, CatalogSyncOutbox.attempts).where(
                        CatalogSyncOutbox.product_id.in_(ids)
                    )
                )
            ).all()
        assert statuses == [(OUTBOX_DONE, 1)] * 3
    finally:
        async with Session() as db:
            await db.execute(
                delete(CatalogSyncOutbox).where(CatalogSyncOutbox.product_id.in_(ids))
            )
            await db.execute(delete(Product).where(Product.id.in_(ids)))
            await db.commit()
        await engine.dispose()
