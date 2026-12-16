"""
Structural guards for the WP5 scheduler discipline.

Full pool behaviour under load is not unit-testable — you cannot provoke the
race that stranded a connection in a unit test, which is why the original bug
reached production. What IS checkable is the shape: that every loop is
leader-elected, beats a heartbeat, and draws its locks from the scheduler pool.
These assert that shape so a future loop cannot quietly drop one of the
guarantees.
"""

from __future__ import annotations

import inspect

from app.core import advisory_lock, database, heartbeat


def test_advisory_lock_binds_to_the_scheduler_engine():
    # F-OPS-13: the leader lock (checked out for the whole life of leadership)
    # must live on the scheduler pool, never a request-pool connection.
    assert advisory_lock.engine is database.scheduler_engine


def test_the_source_event_sweeper_is_leader_elected_and_disciplined():
    from app.services.inventory import source_event_service as ses

    src = inspect.getsource(ses.run_sweeper_forever)
    # Leader election it did not have before (F-OPS-2).
    assert "advisory_lock.held" in src
    # A per-tick budget so a wedged branch cannot pin the leader connection.
    assert "asyncio.timeout" in src
    # Sleeps first (recovery work, not urgent) and beats.
    assert "asyncio.sleep" in src
    assert 'heartbeat.beat("inventory_source_event_sweeper")' in src

    # The per-branch lock is now non-blocking with a lock_timeout (was a blocking
    # xact lock with none), and one session per branch.
    try_lock = inspect.getsource(ses._try_lock_branch_inventory)
    assert "pg_try_advisory_xact_lock" in try_lock
    assert "lock_timeout" in try_lock
    sweep = inspect.getsource(ses.sweep_pending_once)
    assert "SchedulerSessionFactory" in sweep


#: Loop module → the `run_forever`/loop function whose source must beat, and the
#: heartbeat name it must beat. Names must match `heartbeat.LOOP_NAMES` and the
#: `spawn_tracked(..., name=...)` calls in `app_setup`.
_LOOP_BEATS = {
    "app.services.delivery.delivery_scheduler": (
        "run_forever",
        "delivery_scheduler",
    ),
    "app.services.log_retention": ("run_forever", "log_retention"),
    "app.services.inventory.source_event_service": (
        "run_sweeper_forever",
        "inventory_source_event_sweeper",
    ),
    "app.services.pos.daily_sales_email": ("run_forever", "daily_sales_email"),
    "app.services.pos.business_day_service": (
        "run_forever",
        "business_day_sweeper",
    ),
    "app.services.branch_hours_sync": ("run_forever", "branch_hours_sync"),
    "app.services.aggregators.busy_sync": ("run_forever", "busy_sync"),
    "app.services.grubops.grubops_reconcile": ("run_forever", "grubops_reconcile"),
    "app.services.grubops.grubops_orders": ("run_forever", "grubops_orders"),
    "app.services.aggregators.portal_availability": (
        "run_forever",
        "portal_availability",
    ),
    "app.services.inventory.auto_availability_service": (
        "run_forever",
        "auto_availability",
    ),
    "app.services.inventory.replenishment.history": (
        "run_forever",
        "replenishment",
    ),
    "app.services.customer_service": ("run_forever", "customer_cache"),
    "app.services.storefront_cache": ("run_forever", "storefront_boundaries"),
    "app.services.inventory.cost_maintenance_service": (
        "run_settle_forever",
        "costing_settle",
    ),
    "app.services.payments.payment_reconcile_service": (
        "run_forever",
        "payment_reconcile",
    ),
    "app.services.catalog.menu_pdf.publish": ("run_forever", "menu_pdf_publish"),
}


def test_every_loop_beats_its_registered_heartbeat():
    import importlib

    for module_path, (func_name, beat_name) in _LOOP_BEATS.items():
        module = importlib.import_module(module_path)
        src = inspect.getsource(getattr(module, func_name))
        assert f'heartbeat.beat("{beat_name}")' in src, (
            f"{module_path}.{func_name} does not beat {beat_name!r}"
        )
        assert beat_name in heartbeat.LOOP_NAMES, (
            f"{beat_name!r} is not declared in heartbeat.LOOP_NAMES"
        )


def test_the_costing_loops_are_leader_elected_and_disciplined():
    from app.services.inventory import cost_maintenance_service as cms
    from app.services.inventory import costing_service

    settle = inspect.getsource(cms.run_settle_forever)
    # One connection for lock and work, a hard per-tick ceiling, sleeps first.
    assert "advisory_lock.held_session" in settle
    assert "asyncio.timeout" in settle
    assert "asyncio.sleep" in settle
    # Tick ≤ 30 s keeps the provisional window under a minute.
    assert cms._SETTLE_TICK_SECONDS <= 30
    assert cms._SETTLE_BUDGET_SECONDS < cms._SETTLE_TIMEOUT_SECONDS
    # The estate sweep beats too (it is the settle loop's backstop).
    estate = inspect.getsource(cms.run_forever)
    assert 'heartbeat.beat("costing_estate_sweeper")' in estate
    assert "costing_estate_sweeper" in heartbeat.LOOP_NAMES

    # The settler takes the SAME per-branch key the posting path waits on, but
    # tried — never waited — under a lock_timeout, one warehouse per commit.
    try_lock = inspect.getsource(costing_service._try_lock_branch)
    assert "pg_try_advisory_xact_lock" in try_lock
    assert 'f"inventory:{branch_id}"' in try_lock
    sweep = inspect.getsource(costing_service.settle_marked)
    assert "lock_timeout" in sweep
    assert "budget_seconds" in sweep
    assert "await db.commit()" in sweep


def test_the_aggregator_supervisor_beats_while_leading():
    from app.services.aggregators import ingest

    # A dedicated beater child, because the supervisor blocks in `gather` for the
    # whole leadership tenure and the daily/rolling children tick too rarely.
    src = inspect.getsource(ingest._leader_heartbeat_forever)
    assert 'heartbeat.beat("aggregator_ingest")' in src
    assert "aggregator_ingest" in heartbeat.LOOP_NAMES


def test_push_triggered_promote_runs_in_the_scheduler_not_the_web_process():
    # A Keeta push used to run promote+reconcile as a task on the HTTP worker's
    # own event loop, undoing the web/scheduler process split. The push now only
    # signals; the leader-elected supervisor answers it, under a budget.
    from app.api.v1 import aggregators
    from app.services.aggregators import ingest

    supervisor = inspect.getsource(ingest.run_aggregator_schedulers_forever)
    assert "run_push_promote_watcher_forever()" in supervisor
    assert "asyncio.timeout" in inspect.getsource(ingest._run_requested_promote)
    push = inspect.getsource(aggregators.push_keeta_orders)
    assert "request_push_promote" in push
    assert "sweep_promote_once" not in push
    assert "create_task" not in inspect.getsource(ingest.request_push_promote)


def test_heartbeat_names_match_the_spawned_loop_names():
    # The names `/health` reports must be exactly the names spawned. The loops
    # were lifted out of the lifespan into `start_storefront_schedulers` so a
    # dedicated process (`app.scheduler_runner`) can own them; the names live
    # there now.
    from app import app_setup

    spawn_src = inspect.getsource(app_setup.start_storefront_schedulers)
    for name in heartbeat.LOOP_NAMES:
        assert f'name="{name}"' in spawn_src, (
            f"{name!r} is in heartbeat.LOOP_NAMES but no loop is spawned under it"
        )
