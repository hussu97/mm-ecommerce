"""Admin-created transfer orders fanning out to per-branch children, against a
real Postgres.

An admin raises one order from a source branch and allocates quantities to
destinations; it fans out into one child transfer each, and **nothing moves at
create time**. The source till then marks each child sent (its stock leaves), and
the destination books what actually arrived — short or over. The sent-vs-received
difference is never silently absorbed: the sender's stock stays down by what it
shipped, the destination rises by what it accepted, and the line records both
with the receiver's reason. Overriding the source's on-hand at create writes a
shortfall adjustment so the fan-out is covered.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import BadRequestError, ConflictError
from app.models.branch import Branch
from app.models.inventory import (
    InventoryItem,
    InventoryLevel,
    InventoryTransaction,
    InventoryTransactionItem,
    Warehouse,
)
from app.models.inventory_v2 import BranchInventorySettings
from app.models.operations import (
    TransferOrder,
    TransferOrderStatusEnum,
    TransferStatusEnum,
)
from app.models.user import User
from app.services.inventory import inventory_service, transfer_service
from tests.integration._stock import seed_stock

DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        not DATABASE_URL, reason="needs a database — set TEST_DATABASE_URL"
    ),
    pytest.mark.asyncio,
]

MARKER = "pytest-transfer"


async def _make_branch(db, name: str) -> tuple[Branch, Warehouse]:
    branch = Branch(
        name=f"{MARKER} {name}", reference=f"{MARKER}-{uuid.uuid4().hex[:12]}"
    )
    db.add(branch)
    await db.flush()
    warehouse = Warehouse(branch_id=branch.id, name="Default stock", is_default=True)
    db.add(warehouse)
    db.add(
        BranchInventorySettings(
            branch_id=branch.id,
            inventory_enabled=True,
            production_enabled=True,
            sales_consumption_enabled=True,
            allow_negative_stock=True,
            go_live_at=inventory_service.utcnow(),
            go_live_sequence=0,
        )
    )
    return branch, warehouse


@pytest.fixture
async def env():
    engine = create_async_engine(DATABASE_URL)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as db:
        source, source_wh = await _make_branch(db, "source")
        dest, dest_wh = await _make_branch(db, "dest")
        user = User(
            email=f"{MARKER}-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x"
        )
        db.add(user)
        item = InventoryItem(
            sku=f"{MARKER}-{uuid.uuid4().hex[:10]}",
            name="Flour",
            kind="raw_material",
            tracking_mode="stocked",
            storage_unit="kg",
            ingredient_unit="kg",
            storage_to_ingredient_factor=Decimal("1"),
        )
        db.add(item)
        await db.flush()
        await seed_stock(
            db,
            branch_id=source.id,
            warehouse_id=source_wh.id,
            item_id=item.id,
            quantity="100",
            unit_cost="3",
        )
        db.add(
            InventoryLevel(
                item_id=item.id, warehouse_id=dest_wh.id, quantity=Decimal("0")
            )
        )
        await db.commit()
        ids = SimpleNamespace(
            source=source.id,
            dest=dest.id,
            source_wh=source_wh.id,
            dest_wh=dest_wh.id,
            user=user.id,
            item=item.id,
        )
    yield engine, Session, ids

    async with Session() as db:
        await db.execute(text("SET session_replication_role = 'replica'"))
        branch_ids = [ids.source, ids.dest]
        await db.execute(
            InventoryTransactionItem.__table__.delete().where(
                InventoryTransactionItem.transaction_id.in_(
                    select(InventoryTransaction.id).where(
                        InventoryTransaction.branch_id.in_(branch_ids)
                    )
                )
            )
        )
        await db.execute(
            InventoryTransaction.__table__.delete().where(
                InventoryTransaction.branch_id.in_(branch_ids)
            )
        )
        # Deleting the parent cascades to its children and their lines.
        await db.execute(
            TransferOrder.__table__.delete().where(
                TransferOrder.source_branch_id.in_(branch_ids)
            )
        )
        await db.execute(
            InventoryLevel.__table__.delete().where(InventoryLevel.item_id == ids.item)
        )
        await db.execute(
            BranchInventorySettings.__table__.delete().where(
                BranchInventorySettings.branch_id.in_(branch_ids)
            )
        )
        await db.execute(
            InventoryItem.__table__.delete().where(InventoryItem.id == ids.item)
        )
        await db.execute(
            Warehouse.__table__.delete().where(Warehouse.branch_id.in_(branch_ids))
        )
        await db.execute(User.__table__.delete().where(User.id == ids.user))
        await db.execute(Branch.__table__.delete().where(Branch.id.in_(branch_ids)))
        await db.execute(text("SET session_replication_role = 'origin'"))
        await db.commit()
    await engine.dispose()


async def _level(db, item_id, warehouse_id) -> Decimal:
    level = (
        await db.execute(
            select(InventoryLevel).where(
                InventoryLevel.item_id == item_id,
                InventoryLevel.warehouse_id == warehouse_id,
            )
        )
    ).scalar_one()
    return Decimal(str(level.quantity))


def _alloc(branch_id, quantity):
    return SimpleNamespace(branch_id=branch_id, quantity=Decimal(str(quantity)))


def _item(item_id, allocations, *, override=False, unit="storage"):
    return SimpleNamespace(
        item_id=item_id, unit=unit, override=override, allocations=allocations
    )


async def _order(db, ids, quantity, *, override=False):
    source = await db.get(Branch, ids.source)
    user = await db.get(User, ids.user)
    return await transfer_service.create_transfer_order(
        db,
        source_branch=source,
        user=user,
        items=[_item(ids.item, [_alloc(ids.dest, quantity)], override=override)],
    )


async def test_report_carries_the_items_real_unit_label(env):
    """The serialised order resolves the abstract "storage" entry unit to the
    item's real unit ("kg" here), so the report shows that, not the word
    "storage" (child lines and the per-item totals)."""
    from app.api.v1.operations import _serialise_order

    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 10)
        await db.commit()
        order_id = order.id

    async with Session() as db:
        order = await transfer_service.load_transfer_order(db, order_id)
        payload = await _serialise_order(db, order)
        assert payload.children[0].items[0].unit == "storage"
        assert payload.children[0].items[0].display_unit == "kg"
        assert payload.total_by_item[0].display_unit == "kg"


async def test_creating_an_order_moves_no_stock_until_it_is_sent(env):
    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 10)
        await db.commit()
        order_id = order.id
        child_id = order.children[0].id

    async with Session() as db:
        # Pending: nothing has left the source yet.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("100")
        order = await transfer_service.load_transfer_order(db, order_id)
        assert order.status == TransferOrderStatusEnum.PENDING.value

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        await transfer_service.mark_transfer_sent(db, transfer=child, user=user)
        await db.commit()

    async with Session() as db:
        assert await _level(db, ids.item, ids.source_wh) == Decimal("90")
        assert await _level(db, ids.item, ids.dest_wh) == Decimal("0")
        order = await transfer_service.load_transfer_order(db, order_id)
        assert order.status == TransferOrderStatusEnum.SENT.value
        child = order.children[0]
        assert child.sent_transaction_id is not None
        assert child.received_transaction_id is None
        assert Decimal(str(child.items[0].sent_quantity)) == Decimal("10")


async def test_sending_a_modified_quantity_records_a_sending_variance(env):
    """The picker ships fewer than requested: only what left moves stock, the
    requested quantity is preserved as the baseline, and the report flags it."""
    from app.api.v1.operations import _build_report

    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 10)
        await db.commit()
        order_id = order.id
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        line_id = child.items[0].id
        await transfer_service.mark_transfer_sent(
            db, transfer=child, user=user, sent={line_id: Decimal("6")}
        )
        await db.commit()

    async with Session() as db:
        # Only the 6 that actually left moved stock; requested (10) is untouched.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("94")
        child = await transfer_service.load_transfer(db, child_id)
        assert Decimal(str(child.items[0].sent_quantity)) == Decimal("6")
        assert Decimal(str(child.items[0].quantity)) == Decimal("10")

        order = await transfer_service.load_transfer_order(db, order_id)
        report = await _build_report(db, order)
        assert report.children[0].has_sending_variance is True


async def test_sending_the_requested_quantity_has_no_variance(env):
    from app.api.v1.operations import _build_report

    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 10)
        await db.commit()
        order_id = order.id
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        # A bodyless send (no map) ships every line as requested.
        await transfer_service.mark_transfer_sent(db, transfer=child, user=user)
        await db.commit()

    async with Session() as db:
        order = await transfer_service.load_transfer_order(db, order_id)
        report = await _build_report(db, order)
        assert report.children[0].has_sending_variance is False


async def test_completed_query_returns_both_sent_and_received_legs(env):
    """The POS completed list surfaces a leg this branch sent and a leg it
    received; a still-pending leg is absent."""
    from sqlalchemy import and_, or_

    from app.models.operations import Transfer

    _engine, Session, ids = env
    # Send a leg from source → dest (source's completed *send*; dest's completed
    # *receive* once booked in). Source has POS, so it stays "sent" until received.
    async with Session() as db:
        order = await _order(db, ids, 5)
        await db.commit()
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        await transfer_service.mark_transfer_sent(db, transfer=child, user=user)
        await db.commit()

    async def _completed(db, branch_id):
        stmt = select(Transfer).where(
            or_(
                and_(
                    Transfer.source_branch_id == branch_id,
                    Transfer.sent_transaction_id.isnot(None),
                ),
                and_(
                    Transfer.branch_id == branch_id,
                    Transfer.received_transaction_id.isnot(None),
                ),
            )
        )
        return list((await db.execute(stmt)).scalars().unique().all())

    async with Session() as db:
        # Source sees it as a completed send; dest not yet (not received).
        assert [t.id for t in await _completed(db, ids.source)] == [child_id]
        assert await _completed(db, ids.dest) == []

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        line_id = child.items[0].id
        await transfer_service.receive_transfer(
            db, transfer=child, user=user, received={line_id: Decimal("5")}
        )
        await db.commit()

    async with Session() as db:
        # Now the destination sees it as a completed receive too.
        assert [t.id for t in await _completed(db, ids.dest)] == [child_id]


async def test_short_receipt_leaves_the_loss_on_the_sender(env):
    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 10)
        await db.commit()
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        await transfer_service.mark_transfer_sent(db, transfer=child, user=user)
        await db.commit()

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        line_id = child.items[0].id
        await transfer_service.receive_transfer(
            db,
            transfer=child,
            user=user,
            received={line_id: Decimal("8")},
            reasons={line_id: "two bags split in transit"},
        )
        await db.commit()

    async with Session() as db:
        # Source down by what it shipped (10); dest up only by what arrived (8).
        assert await _level(db, ids.item, ids.source_wh) == Decimal("90")
        assert await _level(db, ids.item, ids.dest_wh) == Decimal("8")
        child = await transfer_service.load_transfer(db, child_id)
        assert child.status == "closed"
        assert Decimal(str(child.items[0].received_quantity)) == Decimal("8")
        assert child.items[0].variance_reason == "two bags split in transit"


async def test_over_receipt_is_credited_to_the_destination(env):
    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 5)
        await db.commit()
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        await transfer_service.mark_transfer_sent(db, transfer=child, user=user)
        await db.commit()

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        line_id = child.items[0].id
        await transfer_service.receive_transfer(
            db,
            transfer=child,
            user=user,
            received={line_id: Decimal("7")},
            reasons={line_id: "found two extra in the crate"},
        )
        await db.commit()

    async with Session() as db:
        assert await _level(db, ids.item, ids.source_wh) == Decimal("95")
        assert await _level(db, ids.item, ids.dest_wh) == Decimal("7")


async def test_creating_an_order_is_idempotent_on_client_request_id(env):
    _engine, Session, ids = env
    token = "admin-token-abc"
    async with Session() as db:
        source = await db.get(Branch, ids.source)
        user = await db.get(User, ids.user)
        first = await transfer_service.create_transfer_order(
            db,
            source_branch=source,
            user=user,
            items=[_item(ids.item, [_alloc(ids.dest, 10)])],
            client_request_id=token,
        )
        await db.commit()
        first_id = first.id

    async with Session() as db:
        source = await db.get(Branch, ids.source)
        user = await db.get(User, ids.user)
        again = await transfer_service.create_transfer_order(
            db,
            source_branch=source,
            user=user,
            items=[_item(ids.item, [_alloc(ids.dest, 10)])],
            client_request_id=token,
        )
        await db.commit()
        assert again.id == first_id

    async with Session() as db:
        # Create moves no stock, and the second create did not raise a second order.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("100")
        count = (
            (
                await db.execute(
                    select(TransferOrder).where(
                        TransferOrder.source_branch_id == ids.source
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(count) == 1


async def test_override_writes_a_shortfall_adjustment_to_cover_the_fan_out(env):
    _engine, Session, ids = env
    async with Session() as db:
        # Sending 120 with only 100 on hand, without override, is refused.
        with pytest.raises(BadRequestError):
            await _order(db, ids, 120)
        await db.rollback()

    async with Session() as db:
        order = await _order(db, ids, 120, override=True)
        await db.commit()
        order_id = order.id

    async with Session() as db:
        # The 20-unit shortfall was topped up, so on-hand now covers the fan-out.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("120")
        order = await transfer_service.load_transfer_order(db, order_id)
        assert order.adjustment_group_id is not None


async def test_unshipped_override_topup_is_reversed_on_send(env):
    """The bug behind ADJ-003147/003148: a shortfall top-up covers the requested
    fan-out at create, but the picker then ships less than was topped up. The
    unshipped remainder must be put back, not left as phantom stock on the
    source."""
    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 120, override=True)
        await db.commit()
        order_id = order.id
        child_id = order.children[0].id

    async with Session() as db:
        # 100 on hand, topped up by 20 to cover the 120 fan-out.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("120")

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        line_id = child.items[0].id
        # Picker ships only 5 of the 120 requested, so 15 of the +20 top-up
        # never leaves.
        await transfer_service.mark_transfer_sent(
            db, transfer=child, user=user, sent={line_id: Decimal("5")}
        )
        await db.commit()

    async with Session() as db:
        # 100 real + 20 topped up - 5 shipped = 115, then the 15 of the top-up
        # that never shipped is reversed: back to the real 100, no phantom left.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("100")
        reversal = (
            (
                await db.execute(
                    select(InventoryTransaction).where(
                        InventoryTransaction.source_type
                        == "transfer_shortfall_reversal",
                        InventoryTransaction.source_id == str(order_id),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(reversal) == 1
        order = await transfer_service.load_transfer_order(db, order_id)
        # Reversal is grouped with the top-up so the report reads them together.
        assert reversal[0].correction_group_id == order.adjustment_group_id


async def test_fully_shipped_override_topup_is_not_reversed(env):
    """When the send ships the whole topped-up fan-out, the top-up was consumed
    by the shipment — nothing is left to reverse."""
    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 120, override=True)
        await db.commit()
        order_id = order.id
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        await transfer_service.mark_transfer_sent(db, transfer=child, user=user)
        await db.commit()

    async with Session() as db:
        # 100 + 20 topped up - 120 shipped = 0, and no reversal was written.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("0")
        reversals = (
            (
                await db.execute(
                    select(InventoryTransaction).where(
                        InventoryTransaction.source_type
                        == "transfer_shortfall_reversal",
                        InventoryTransaction.source_id == str(order_id),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert reversals == []


async def test_cancelling_a_pending_order_moves_no_stock(env):
    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 10)
        await db.commit()
        order_id = order.id
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        order = await transfer_service.cancel_transfer_order(
            db, order_id=order_id, user=user
        )
        await db.commit()
        assert order.status == TransferOrderStatusEnum.CANCELLED.value
        assert order.children[0].status == TransferStatusEnum.CANCELLED.value

    async with Session() as db:
        assert await _level(db, ids.item, ids.source_wh) == Decimal("100")
        assert await _level(db, ids.item, ids.dest_wh) == Decimal("0")
        # The till can no longer ship a cancelled leg.
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        with pytest.raises(ConflictError):
            await transfer_service.mark_transfer_sent(db, transfer=child, user=user)


async def test_the_till_cancels_one_leg_and_cannot_cancel_it_twice(env):
    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 120, override=True)
        await db.commit()
        order_id = order.id
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        leg = await transfer_service.cancel_transfer(
            db, transfer_id=child_id, user=user
        )
        await db.commit()
        assert leg.status == TransferStatusEnum.CANCELLED.value

    async with Session() as db:
        order = await transfer_service.load_transfer_order(db, order_id)
        assert order.status == TransferOrderStatusEnum.CANCELLED.value
        # Its only leg is gone, so the +20 top-up is reversed too.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("100")
        user = await db.get(User, ids.user)
        with pytest.raises(ConflictError):
            await transfer_service.cancel_transfer(db, transfer_id=child_id, user=user)


async def test_cancelling_reverses_an_override_topup_that_never_shipped(env):
    """Cancelling instead of sending must not leave the create-time top-up behind
    as phantom stock on the source."""
    _engine, Session, ids = env
    async with Session() as db:
        order = await _order(db, ids, 120, override=True)
        await db.commit()
        order_id = order.id

    async with Session() as db:
        assert await _level(db, ids.item, ids.source_wh) == Decimal("120")
        user = await db.get(User, ids.user)
        await transfer_service.cancel_transfer_order(db, order_id=order_id, user=user)
        await db.commit()

    async with Session() as db:
        # The +20 top-up is reversed: back to the real 100.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("100")


async def test_cancelling_keeps_sent_legs_and_refuses_when_nothing_is_pending(env):
    _engine, Session, ids = env
    async with Session() as db:
        source = await db.get(Branch, ids.source)
        user = await db.get(User, ids.user)
        third, _third_wh = await _make_branch(db, "third")
        await db.flush()
        third_id = third.id
        order = await transfer_service.create_transfer_order(
            db,
            source_branch=source,
            user=user,
            items=[_item(ids.item, [_alloc(ids.dest, 10), _alloc(third_id, 5)])],
        )
        await db.commit()
        order_id = order.id
        dest_child = next(c.id for c in order.children if c.branch_id == ids.dest)

    try:
        async with Session() as db:
            user = await db.get(User, ids.user)
            child = await transfer_service.load_transfer(db, dest_child)
            await transfer_service.mark_transfer_sent(db, transfer=child, user=user)
            await db.commit()

        async with Session() as db:
            user = await db.get(User, ids.user)
            order = await transfer_service.cancel_transfer_order(
                db, order_id=order_id, user=user
            )
            await db.commit()
            by_branch = {c.branch_id: c.status for c in order.children}
            assert by_branch[ids.dest] == TransferStatusEnum.SENT.value
            assert by_branch[third_id] == TransferStatusEnum.CANCELLED.value
            # Only the sent leg is live, so the order reads as sent.
            assert order.status == TransferOrderStatusEnum.SENT.value

        async with Session() as db:
            # The shipped 10 stays shipped.
            assert await _level(db, ids.item, ids.source_wh) == Decimal("90")
            user = await db.get(User, ids.user)
            with pytest.raises(ConflictError):
                await transfer_service.cancel_transfer_order(
                    db, order_id=order_id, user=user
                )
    finally:
        async with Session() as db:
            await db.execute(text("SET session_replication_role = 'replica'"))
            await db.execute(
                TransferOrder.__table__.delete().where(TransferOrder.id == order_id)
            )
            await db.execute(
                InventoryLevel.__table__.delete().where(
                    InventoryLevel.warehouse_id.in_(
                        select(Warehouse.id).where(Warehouse.branch_id == third_id)
                    )
                )
            )
            await db.execute(
                InventoryTransactionItem.__table__.delete().where(
                    InventoryTransactionItem.transaction_id.in_(
                        select(InventoryTransaction.id).where(
                            InventoryTransaction.branch_id == third_id
                        )
                    )
                )
            )
            await db.execute(
                InventoryTransaction.__table__.delete().where(
                    InventoryTransaction.branch_id == third_id
                )
            )
            await db.execute(
                BranchInventorySettings.__table__.delete().where(
                    BranchInventorySettings.branch_id == third_id
                )
            )
            await db.execute(
                Warehouse.__table__.delete().where(Warehouse.branch_id == third_id)
            )
            await db.execute(Branch.__table__.delete().where(Branch.id == third_id))
            await db.execute(text("SET session_replication_role = 'origin'"))
            await db.commit()


async def test_return_ships_from_source_immediately(env):
    _engine, Session, ids = env
    async with Session() as db:
        source = await db.get(Branch, ids.source)
        dest = await db.get(Branch, ids.dest)
        user = await db.get(User, ids.user)
        line = SimpleNamespace(
            item_id=ids.item,
            quantity=Decimal("4"),
            unit="storage",
            variance_reason="expired",
        )
        order = await transfer_service.create_return_order(
            db,
            source_branch=source,
            destination_branch=dest,
            user=user,
            lines=[line],
        )
        await db.commit()
        order_id = order.id

    async with Session() as db:
        # A return ships immediately, so the source is already down.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("96")
        order = await transfer_service.load_transfer_order(db, order_id)
        assert order.kind == "return"
        child = order.children[0]
        assert child.items[0].variance_reason == "expired"
        assert child.sent_transaction_id is not None


async def test_sending_to_a_non_pos_branch_auto_completes(env):
    _engine, Session, ids = env
    async with Session() as db:
        dest = await db.get(Branch, ids.dest)
        dest.uses_pos = False
        await db.commit()

    async with Session() as db:
        order = await _order(db, ids, 6)
        await db.commit()
        child_id = order.children[0].id

    async with Session() as db:
        user = await db.get(User, ids.user)
        child = await transfer_service.load_transfer(db, child_id)
        await transfer_service.mark_transfer_sent(db, transfer=child, user=user)
        await db.commit()

    async with Session() as db:
        # No till to receive it, so marking it sent books it straight in and closes.
        assert await _level(db, ids.item, ids.source_wh) == Decimal("94")
        assert await _level(db, ids.item, ids.dest_wh) == Decimal("6")
        child = await transfer_service.load_transfer(db, child_id)
        assert child.status == "closed"
        assert child.received_transaction_id is not None


async def test_a_closed_destination_is_refused(env):
    """A branch that has stopped trading can't be sent stock: the picker hides
    it, and the API refuses a stale form or direct call that still names it."""
    _engine, Session, ids = env
    async with Session() as db:
        dest = await db.get(Branch, ids.dest)
        dest.is_active = False
        await db.flush()
        with pytest.raises(BadRequestError, match="not an active branch"):
            await _order(db, ids, 10)
        await db.rollback()
