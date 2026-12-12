"""
Opening a till is scoped to the caller's branch and that branch's registers.

`POST /tills/open` took `branch_id` and `device_id` from the body and checked
neither. Opening a till on a device first *hands over* whatever till is open
there — it closes the other cashier's shift on the caller's count — so anyone
with register access could open a till at a shop they do not work at, or close
another branch's till by quoting its iPad's id. The register, the console and
the MCP server all reach this route, so the rule has to live here.

Real Postgres: branch membership, devices and the handover close are rows.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.deps import get_current_active_user, get_db
from app.models.audit_log import AuditLog
from app.models.branch import Branch, BranchBusinessDay
from app.models.device import Device
from app.models.inventory import Warehouse
from app.models.role import Role, UserBranch
from app.models.till import DrawerOperation, Till
from app.models.user import User
from app.pos_main import app as pos_app

_DB_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not _DB_URL, reason="needs a database — set TEST_DATABASE_URL"
)


@pytest.fixture
async def Session():
    engine = create_async_engine(_DB_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def world(Session):
    """Two branches, each with a paired register; a cashier at each."""
    tag = uuid.uuid4().hex[:8]
    ids: dict = {}
    async with Session() as s:
        for key in ("a", "b"):
            branch = Branch(name=f"tillscope {key} {tag}", reference=f"TS{key}-{tag}")
            s.add(branch)
            await s.flush()
            s.add(Warehouse(branch_id=branch.id, name="Default", is_default=True))
            device = Device(
                name=f"Reg {key}",
                reference=f"TS{key}-{tag}",
                type="cashier",
                status="used",
                branch_id=branch.id,
            )
            cashier = User(
                email=f"tillscope-{key}-{tag}@example.com",
                is_active=True,
                is_staff=True,
            )
            s.add_all([device, cashier])
            await s.flush()
            s.add(UserBranch(user_id=cashier.id, branch_id=branch.id))
            ids[key] = {"branch": branch.id, "device": device.id, "user": cashier.id}
        spare = Device(
            name="Spare",
            reference=f"TSs-{tag}",
            type="cashier",
            status="available",
            branch_id=ids["a"]["branch"],
        )
        s.add(spare)
        await s.commit()
        ids["spare_device"] = spare.id
    yield ids

    users = [ids["a"]["user"], ids["b"]["user"]]
    branches = [ids["a"]["branch"], ids["b"]["branch"]]
    async with Session() as s:
        till_ids = select(Till.id).where(Till.branch_id.in_(branches))
        await s.execute(
            DrawerOperation.__table__.delete().where(
                DrawerOperation.till_id.in_(till_ids)
            )
        )
        await s.execute(Till.__table__.delete().where(Till.branch_id.in_(branches)))
        await s.execute(
            BranchBusinessDay.__table__.delete().where(
                BranchBusinessDay.branch_id.in_(branches)
            )
        )
        await s.execute(AuditLog.__table__.delete().where(AuditLog.admin_id.in_(users)))
        await s.execute(
            UserBranch.__table__.delete().where(UserBranch.user_id.in_(users))
        )
        await s.execute(Device.__table__.delete().where(Device.branch_id.in_(branches)))
        await s.execute(User.__table__.delete().where(User.id.in_(users)))
        await s.execute(
            Warehouse.__table__.delete().where(Warehouse.branch_id.in_(branches))
        )
        await s.execute(Branch.__table__.delete().where(Branch.id.in_(branches)))
        await s.commit()


def _as(Session, user_id):
    """Route the POS app's DB and principal through a committing session and a
    cashier who holds register access and nothing else."""

    async def db():
        async with Session() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    pos_app.dependency_overrides[get_db] = db
    pos_app.dependency_overrides[get_current_active_user] = lambda: User(
        id=user_id,
        email="cashier@example.com",
        is_active=True,
        is_staff=True,
        is_admin=False,
        role=Role(name="cashier", permissions=["pos.register.access"]),
    )
    return AsyncClient(
        transport=ASGITransport(app=pos_app), base_url="http://testserver"
    )


async def _open(Session, user_id, branch_id, device_id, amount="100"):
    try:
        async with _as(Session, user_id) as client:
            return await client.post(
                "/api/v1/tills/open",
                json={
                    "branch_id": str(branch_id),
                    "device_id": str(device_id) if device_id else None,
                    "opening_amount": amount,
                },
            )
    finally:
        pos_app.dependency_overrides.clear()


async def test_a_cashier_opens_a_till_on_their_own_branch_register(Session, world):
    a = world["a"]
    resp = await _open(Session, a["user"], a["branch"], a["device"])
    assert resp.status_code == 201, resp.text
    assert resp.json()["branch_id"] == str(a["branch"])


async def test_a_cashier_cannot_open_a_till_at_a_branch_they_do_not_work_at(
    Session, world
):
    resp = await _open(Session, world["a"]["user"], world["b"]["branch"], None)
    assert resp.status_code == 403
    assert "not assigned to this branch" in resp.json()["detail"]


async def test_another_branchs_ipad_cannot_be_used_to_close_its_till(Session, world):
    """The attack the handover made possible: quote B's iPad from branch A."""
    a, b = world["a"], world["b"]
    opened = await _open(Session, b["user"], b["branch"], b["device"])
    assert opened.status_code == 201, opened.text

    resp = await _open(Session, a["user"], a["branch"], b["device"], amount="0")
    assert resp.status_code == 403
    assert "not a register at this branch" in resp.json()["detail"]

    async with Session() as s:
        till = await s.get(Till, uuid.UUID(opened.json()["id"]))
    assert till.status == "open", "B's till must not have been handed over"
    assert till.closed_at is None


async def test_an_unpaired_or_disabled_device_cannot_hold_a_till(Session, world):
    a = world["a"]
    resp = await _open(Session, a["user"], a["branch"], world["spare_device"])
    assert resp.status_code == 403
    assert "not paired" in resp.json()["detail"]

    async with Session() as s:
        device = await s.get(Device, a["device"])
        device.status = "disabled"
        await s.commit()
    resp = await _open(Session, a["user"], a["branch"], a["device"])
    assert resp.status_code == 403


async def test_an_unknown_device_is_refused(Session, world):
    a = world["a"]
    resp = await _open(Session, a["user"], a["branch"], uuid.uuid4())
    assert resp.status_code == 403


async def test_a_shift_change_on_the_same_branch_still_hands_over(Session, world):
    """The handover the check must not break: a second cashier of the same
    branch signs in on the iPad the first left open."""
    a = world["a"]
    async with Session() as s:
        colleague = User(
            email=f"tillscope-colleague-{uuid.uuid4().hex[:8]}@example.com",
            is_active=True,
            is_staff=True,
        )
        s.add(colleague)
        await s.flush()
        s.add(UserBranch(user_id=colleague.id, branch_id=a["branch"]))
        await s.commit()
        colleague_id = colleague.id
    try:
        first = await _open(Session, a["user"], a["branch"], a["device"])
        assert first.status_code == 201, first.text

        second = await _open(
            Session, colleague_id, a["branch"], a["device"], amount="120"
        )
        assert second.status_code == 201, second.text

        async with Session() as s:
            outgoing = await s.get(Till, uuid.UUID(first.json()["id"]))
        assert outgoing.status == "closed"
        assert outgoing.closing_amount == Decimal("120.00")
    finally:
        async with Session() as s:
            till_ids = select(Till.id).where(Till.user_id == colleague_id)
            await s.execute(
                DrawerOperation.__table__.delete().where(
                    DrawerOperation.till_id.in_(till_ids)
                )
            )
            await s.execute(Till.__table__.delete().where(Till.user_id == colleague_id))
            await s.execute(
                AuditLog.__table__.delete().where(AuditLog.admin_id == colleague_id)
            )
            await s.execute(
                UserBranch.__table__.delete().where(UserBranch.user_id == colleague_id)
            )
            await s.execute(User.__table__.delete().where(User.id == colleague_id))
            await s.commit()
