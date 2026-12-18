"""The daemon's pure logic: Dubai wall-clock scheduling, the timeout guard,
job→coroutine routing, and dead-session escalation. No real browser is opened —
`_dispatch` and the browser/reauth calls are mocked."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from aggregator_bootstrap import daemon, push, reauth, warm
from aggregator_bootstrap.browser import NeedsHumanLogin
from aggregator_bootstrap.queue import Job, JobKind, JobQueue


# ── Dubai wall-clock scheduling ──────────────────────────────────────────────
def test_next_daily_dxb_later_today():
    # 10:00 UTC = 14:00 Dubai (UTC+4); the 22:00 DXB warm is still ahead today.
    now = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    got = daemon.next_daily_dxb(22, now)
    # 22:00 Dubai today == 18:00 UTC today.
    assert got == datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc)
    assert got > now


def test_next_daily_dxb_rolls_to_tomorrow_when_passed():
    # 19:00 UTC = 23:00 Dubai; 22:00 DXB has already passed, so it rolls a day.
    now = datetime(2026, 1, 1, 19, 0, tzinfo=timezone.utc)
    got = daemon.next_daily_dxb(22, now)
    assert got == datetime(2026, 1, 2, 18, 0, tzinfo=timezone.utc)
    assert got > now


def test_next_daily_dxb_is_aligned_to_the_hour():
    now = datetime(2026, 6, 15, 3, 27, 41, tzinfo=timezone.utc)
    got = daemon.next_daily_dxb(22, now)
    assert (got.minute, got.second, got.microsecond) == (0, 0, 0)


# ── the per-job timeout guard ────────────────────────────────────────────────
async def test_run_job_guarded_kills_chrome_and_backs_off_on_timeout(monkeypatch):
    killed = []
    backoffs = []

    async def _overrun(_job):
        await asyncio.sleep(5)  # far beyond the tiny budget below

    monkeypatch.setattr(daemon, "_dispatch", _overrun)
    monkeypatch.setattr(daemon, "_timeout_for", lambda kind: 0.01)
    monkeypatch.setattr(daemon.browser, "kill_live_chrome", lambda: killed.append(True))
    monkeypatch.setattr(
        reauth,
        "_record_reauth_failure",
        lambda ch, *, transient=False: backoffs.append((ch, transient)),
    )

    q = JobQueue()
    job = Job(kind=JobKind.WARM, seq=0, channel="noon")
    # Must NOT raise — the consumer has to survive a wedged job.
    await daemon.run_job_guarded(q, job)

    assert killed == [True]  # the wedged Chrome was force-killed
    assert backoffs == [("noon", True)]  # a wedge is transient, not human-needed


async def test_run_job_guarded_swallows_errors(monkeypatch):
    async def _boom(_job):
        raise RuntimeError("marketplace 5xx")

    monkeypatch.setattr(daemon, "_dispatch", _boom)
    monkeypatch.setattr(daemon, "_timeout_for", lambda kind: 30)

    q = JobQueue()
    # A plain error is logged and swallowed, never propagated to the consumer.
    await daemon.run_job_guarded(
        q, Job(kind=JobKind.KEETA_ORDERS, seq=0, channel="keeta")
    )


async def test_run_job_guarded_escalates_dead_session_to_relogin(monkeypatch):
    async def _dead(_job):
        raise NeedsHumanLogin("stored state no longer authenticates")

    monkeypatch.setattr(daemon, "_dispatch", _dead)
    monkeypatch.setattr(daemon, "_timeout_for", lambda kind: 30)

    q = JobQueue()
    await daemon.run_job_guarded(q, Job(kind=JobKind.WARM, seq=0, channel="talabat"))
    # A dead warm enqueues a RELOGIN (which preempts the queue), like the old
    # --auto-relogin cron did.
    assert (JobKind.RELOGIN, "talabat") in q.pending()


async def test_run_job_guarded_chains_keeta_orders_after_a_fresh_relogin(
    monkeypatch, tmp_path
):
    """Keeta's merchant session dies fast, so the 3-hourly pull hydrates a dead one.
    A successful keeta RELOGIN must pull orders immediately, while it is fresh."""
    monkeypatch.setattr(reauth.settings, "STORAGE_STATE_DIR", str(tmp_path))

    async def _ok(_job):
        return reauth.ReloginOutcome.OK

    monkeypatch.setattr(daemon, "_dispatch", _ok)
    monkeypatch.setattr(daemon, "_timeout_for", lambda kind: 30)

    q = JobQueue()
    await daemon.run_job_guarded(q, Job(kind=JobKind.RELOGIN, seq=0, channel="keeta"))
    assert (JobKind.KEETA_ORDERS, "keeta") in q.pending()


async def test_run_job_guarded_does_not_chain_for_other_channels(monkeypatch, tmp_path):
    monkeypatch.setattr(reauth.settings, "STORAGE_STATE_DIR", str(tmp_path))

    async def _ok(_job):
        return reauth.ReloginOutcome.OK

    monkeypatch.setattr(daemon, "_dispatch", _ok)
    monkeypatch.setattr(daemon, "_timeout_for", lambda kind: 30)

    q = JobQueue()
    await daemon.run_job_guarded(q, Job(kind=JobKind.RELOGIN, seq=0, channel="noon"))
    assert q.pending() == set()  # only keeta chains an orders pull


async def test_run_job_guarded_does_not_reloop_relogin_when_in_cooldown(
    monkeypatch, tmp_path
):
    """A job that keeps failing signed-out (a keeta session that died within seconds
    of its relogin) must NOT re-drive a headed relogin while the success floor holds
    — otherwise it tight-loops headed Chrome and pegs the box's CPU."""
    monkeypatch.setattr(reauth.settings, "STORAGE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(reauth.settings, "WORKER_MIN_RELOGIN_INTERVAL_SECONDS", 900)
    reauth._record_relogin_success("keeta")  # a relogin just succeeded

    async def _dead(_job):
        raise NeedsHumanLogin("signed out again within seconds")

    monkeypatch.setattr(daemon, "_dispatch", _dead)
    monkeypatch.setattr(daemon, "_timeout_for", lambda kind: 30)

    q = JobQueue()
    await daemon.run_job_guarded(
        q, Job(kind=JobKind.KEETA_ORDERS, seq=0, channel="keeta")
    )
    assert q.pending() == set()  # in cooldown → no relogin, no loop


async def test_run_job_guarded_does_not_relogin_server_refreshable_on_failure(
    monkeypatch,
):
    """A failed Deliveroo menu capture used to enqueue a headed RELOGIN even
    though the API remints the token itself. Skip on job failure, not only heal."""

    async def _dead(_job):
        raise NeedsHumanLogin("menu capture signed out")

    monkeypatch.setattr(daemon, "_dispatch", _dead)
    monkeypatch.setattr(daemon, "_timeout_for", lambda kind: 30)

    q = JobQueue()
    await daemon.run_job_guarded(
        q, Job(kind=JobKind.DELIVEROO_MENU, seq=0, channel="deliveroo")
    )
    assert q.pending() == set()  # server_refreshable → no headed relogin


async def test_run_job_guarded_still_escalates_non_refreshable_channels(
    monkeypatch,
):
    """Talabat is headed-only; a dead session on job failure still enqueues RELOGIN."""

    async def _dead(_job):
        raise NeedsHumanLogin("stored state no longer authenticates")

    monkeypatch.setattr(daemon, "_dispatch", _dead)
    monkeypatch.setattr(daemon, "_timeout_for", lambda kind: 30)

    q = JobQueue()
    await daemon.run_job_guarded(
        q, Job(kind=JobKind.DELIVEROO_MENU, seq=0, channel="talabat")
    )
    assert (JobKind.RELOGIN, "talabat") in q.pending()


# ── job → coroutine routing ──────────────────────────────────────────────────
async def test_dispatch_relogin_clears_backoff_on_success(monkeypatch):
    calls = {}

    def _relogin(ch):
        calls["relogin"] = ch
        return reauth.ReloginOutcome.OK

    def _clear(ch):
        calls["clear"] = ch

    monkeypatch.setattr(reauth, "_try_auto_relogin", _relogin)
    monkeypatch.setattr(reauth, "_clear_reauth_backoff", _clear)

    await daemon._dispatch(Job(kind=JobKind.RELOGIN, seq=0, channel="deliveroo"))
    assert calls == {"relogin": "deliveroo", "clear": "deliveroo"}


async def test_dispatch_relogin_records_backoff_on_failure(monkeypatch):
    recorded = {}

    monkeypatch.setattr(
        reauth, "_try_auto_relogin", lambda ch: reauth.ReloginOutcome.TRANSIENT
    )
    monkeypatch.setattr(
        reauth,
        "_record_reauth_failure",
        lambda ch, *, transient=False: recorded.update(ch=ch, transient=transient),
    )

    await daemon._dispatch(Job(kind=JobKind.RELOGIN, seq=0, channel="careem"))
    assert recorded == {"ch": "careem", "transient": True}


async def test_dispatch_routes_warm_keeta_and_deliveroo(monkeypatch):
    seen = []

    async def _warm(channel):
        seen.append(("warm", channel))

    async def _keeta_orders():
        seen.append(("keeta_orders", None))

    async def _deliveroo():
        seen.append(("deliveroo_finance", None))

    async def _keeta_finance():
        seen.append(("keeta_finance", None))

    async def _keeta_hours(**kwargs):
        seen.append(("keeta_hours", kwargs.get("persist")))

    async def _pull_keeta_hours():
        # No mapped shop has an MM schedule (sync gated off): keep-alive path.
        return {"dry_run": True, "shops": []}

    monkeypatch.setattr(warm, "warm_channel", _warm)
    monkeypatch.setattr(warm, "warm_keeta_orders", _keeta_orders)
    monkeypatch.setattr(warm, "pull_deliveroo_invoices_in_page", _deliveroo)
    monkeypatch.setattr(warm, "pull_keeta_finance_in_page", _keeta_finance)
    monkeypatch.setattr(warm, "write_keeta_hours_in_page", _keeta_hours)
    monkeypatch.setattr(daemon.push, "pull_keeta_hours", _pull_keeta_hours)

    await daemon._dispatch(Job(kind=JobKind.WARM, seq=0, channel="noon"))
    await daemon._dispatch(Job(kind=JobKind.KEETA_ORDERS, seq=1, channel="keeta"))
    await daemon._dispatch(Job(kind=JobKind.KEETA_FINANCE, seq=2, channel="keeta"))
    await daemon._dispatch(
        Job(kind=JobKind.DELIVEROO_FINANCE, seq=3, channel="deliveroo")
    )
    await daemon._dispatch(Job(kind=JobKind.KEETA_HOURS, seq=4, channel="keeta"))

    assert seen == [
        ("warm", "noon"),
        ("keeta_orders", None),  # KEETA_ORDERS = session refresh + orders (no finance)
        ("keeta_finance", None),  # KEETA_FINANCE is the separate nightly finance pull
        ("deliveroo_finance", None),
        ("keeta_hours", True),
    ]


# ── heal poll ────────────────────────────────────────────────────────────────
async def test_heal_poll_enqueues_relogin_for_dead_out_of_backoff(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(reauth.settings, "STORAGE_STATE_DIR", str(tmp_path))

    async def _health():
        return [
            {"channel": "noon", "needs_heal": False},
            {
                "channel": "talabat",
                "needs_heal": True,
                "server_refreshable": False,
            },
        ]

    monkeypatch.setattr(daemon.push, "pull_session_health", _health)
    # Keep the healthy-channel clear offline.
    monkeypatch.setattr(reauth, "_clear_reauth_backoff", lambda ch: None)

    q = JobQueue()
    await daemon._heal_poll(q)
    assert q.pending() == {(JobKind.RELOGIN, "talabat")}  # live noon is not enqueued


async def test_heal_poll_respects_backoff(monkeypatch, tmp_path):
    monkeypatch.setattr(reauth.settings, "STORAGE_STATE_DIR", str(tmp_path))

    async def _health():
        return [
            {
                "channel": "talabat",
                "needs_heal": True,
                "server_refreshable": False,
            }
        ]

    async def _noop_report(channel, backoff_until):
        return None

    monkeypatch.setattr(daemon.push, "pull_session_health", _health)
    monkeypatch.setattr(reauth.push, "report_reauth_backoff", _noop_report)
    # Arm a standing backoff via a thread — exactly how the daemon calls the sync,
    # asyncio.run-based helper — so its own run() does not clash with this loop.
    await asyncio.to_thread(reauth._record_reauth_failure, "talabat")

    q = JobQueue()
    await daemon._heal_poll(q)
    assert q.pending() == set()  # in backoff → not enqueued


async def test_heal_poll_skips_api_refreshable_channel(monkeypatch, tmp_path):
    """A dead Deliveroo session is renewed server-side, never with Chrome."""
    monkeypatch.setattr(reauth.settings, "STORAGE_STATE_DIR", str(tmp_path))

    async def _health():
        return [
            {
                "channel": "deliveroo",
                "needs_heal": True,
                "server_refreshable": True,
            }
        ]

    monkeypatch.setattr(daemon.push, "pull_session_health", _health)

    q = JobQueue()
    await daemon._heal_poll(q)
    assert q.pending() == set()


def test_daily_jobs_schedules_keeta_hours_after_finance(monkeypatch):
    """KEETA_HOURS is a daily job at 05:00 DXB, after KEETA_FINANCE at 04:00."""
    monkeypatch.setattr(daemon.settings, "WORKER_KEETA_HOURS_ENABLED", True)
    monkeypatch.setattr(daemon, "_jitter", lambda: timedelta(0))
    monkeypatch.setattr(daemon, "_warm_channels", lambda: [])
    # 20:00 UTC = 00:00 Dubai — both 04:00 and 05:00 DXB are still ahead today.
    now = datetime(2026, 1, 1, 20, 0, tzinfo=timezone.utc)
    jobs = daemon._daily_jobs(now)
    by_kind = {j.kind: j for j in jobs}
    assert JobKind.KEETA_HOURS in by_kind
    hours = by_kind[JobKind.KEETA_HOURS]
    finance = by_kind[JobKind.KEETA_FINANCE]
    assert hours.channel == "keeta"
    assert hours.hour == 5
    assert finance.hour == 4
    # 04:00 DXB = 00:00 UTC next day; 05:00 DXB = 01:00 UTC next day.
    assert finance.next_at == datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc)
    assert hours.next_at == datetime(2026, 1, 2, 1, 0, tzinfo=timezone.utc)
    assert hours.next_at > finance.next_at


def test_keeta_hours_outcomes_maps_results():
    """A dry-run shop carries `planned`, a live save is ok iff code==0, and a
    shop with no weekly map to mirror records nothing."""
    result = {
        "results": [
            {"shopId": "s-dry", "planned": {"shopId": "s-dry"}, "dry_run": True},
            {"shopId": "s-ok", "raw": {"code": 0}},
            {"shopId": "s-bad", "raw": {"code": 12, "msg": "nope"}},
            {"shopId": "s-skip", "raw": {}, "skipped": True},
        ]
    }
    live = daemon._keeta_hours_outcomes(result, dry_run=False)
    by_shop = {o["shop_id"]: o for o in live}
    assert set(by_shop) == {"s-dry", "s-ok", "s-bad"}  # skipped shop omitted
    assert by_shop["s-dry"] == {
        "shop_id": "s-dry",
        "ok": True,
        "dry_run": True,
        "planned": {"shopId": "s-dry"},
    }
    assert by_shop["s-ok"]["ok"] is True and by_shop["s-ok"]["dry_run"] is False
    assert by_shop["s-bad"]["ok"] is False and "12" in by_shop["s-bad"]["error"]


def test_daily_jobs_skips_keeta_hours_when_disabled(monkeypatch):
    """Catalog writes are off — do not launch Chrome for KEETA_HOURS."""
    monkeypatch.setattr(daemon.settings, "WORKER_KEETA_HOURS_ENABLED", False)
    monkeypatch.setattr(daemon, "_jitter", lambda: timedelta(0))
    monkeypatch.setattr(daemon, "_warm_channels", lambda: [])
    now = datetime(2026, 1, 1, 20, 0, tzinfo=timezone.utc)
    kinds = {j.kind for j in daemon._daily_jobs(now)}
    assert JobKind.KEETA_HOURS not in kinds
    assert JobKind.KEETA_FINANCE in kinds  # finance still runs nightly


async def test_scheduler_skips_disabled_catalog_chrome(monkeypatch, tmp_path):
    """Interval 0 / hours disabled: first tick must not enqueue catalog Chrome."""
    monkeypatch.setattr(daemon.settings, "WORKER_KEETA_MENU_INTERVAL_HOURS", 0)
    monkeypatch.setattr(daemon.settings, "WORKER_DELIVEROO_MENU_INTERVAL_HOURS", 0)
    monkeypatch.setattr(daemon.settings, "WORKER_KEETA_HOURS_ENABLED", False)
    monkeypatch.setattr(daemon.settings, "WORKER_JITTER_SECONDS", 0)
    monkeypatch.setattr(daemon.settings, "WORKER_SCHEDULER_TICK_SECONDS", 1)
    monkeypatch.setattr(daemon.settings, "WORKER_HEAL_POLL_SECONDS", 10_000)
    monkeypatch.setattr(daemon.settings, "WORKER_HEARTBEAT_PATH", str(tmp_path / "hb"))
    monkeypatch.setattr(daemon, "_jitter", lambda: timedelta(0))
    monkeypatch.setattr(daemon, "_warm_channels", lambda: [])

    async def _no_heal(_queue):
        return None

    monkeypatch.setattr(daemon, "_heal_poll", _no_heal)

    enqueued: list[tuple[JobKind, str]] = []

    class _Q:
        async def put(self, kind, channel):
            enqueued.append((kind, channel))
            return True

    async def _sleep(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", _sleep)

    with pytest.raises(asyncio.CancelledError):
        await daemon._run_scheduler(_Q())

    kinds = {kind for kind, _ in enqueued}
    assert JobKind.KEETA_MENU not in kinds
    assert JobKind.DELIVEROO_MENU not in kinds
    assert JobKind.KEETA_HOURS not in kinds
    assert JobKind.KEETA_ORDERS in kinds  # still fires on boot


async def test_scheduler_enqueues_menu_when_interval_positive(monkeypatch, tmp_path):
    """A positive interval still fires the menu job on the first tick."""
    monkeypatch.setattr(daemon.settings, "WORKER_KEETA_MENU_INTERVAL_HOURS", 12)
    monkeypatch.setattr(daemon.settings, "WORKER_DELIVEROO_MENU_INTERVAL_HOURS", 12)
    monkeypatch.setattr(daemon.settings, "WORKER_KEETA_HOURS_ENABLED", False)
    monkeypatch.setattr(daemon.settings, "WORKER_JITTER_SECONDS", 0)
    monkeypatch.setattr(daemon.settings, "WORKER_SCHEDULER_TICK_SECONDS", 1)
    monkeypatch.setattr(daemon.settings, "WORKER_HEAL_POLL_SECONDS", 10_000)
    monkeypatch.setattr(daemon.settings, "WORKER_HEARTBEAT_PATH", str(tmp_path / "hb"))
    monkeypatch.setattr(daemon, "_jitter", lambda: timedelta(0))
    monkeypatch.setattr(daemon, "_warm_channels", lambda: [])

    async def _no_heal(_queue):
        return None

    monkeypatch.setattr(daemon, "_heal_poll", _no_heal)

    enqueued: list[tuple[JobKind, str]] = []

    class _Q:
        async def put(self, kind, channel):
            enqueued.append((kind, channel))
            return True

    async def _sleep(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", _sleep)

    with pytest.raises(asyncio.CancelledError):
        await daemon._run_scheduler(_Q())

    kinds = {kind for kind, _ in enqueued}
    assert JobKind.KEETA_MENU in kinds
    assert JobKind.DELIVEROO_MENU in kinds
    assert JobKind.KEETA_HOURS not in kinds


# ── Busy mode on Keeta ───────────────────────────────────────────────────────


async def test_command_poll_enqueues_only_when_something_waits(monkeypatch):
    waiting = {"n": 0}

    async def _waiting(channel, kind=push.KEETA_SHOP_STATUS):
        assert channel == "keeta"
        return waiting["n"] if kind == push.KEETA_SHOP_STATUS else 0

    monkeypatch.setattr(push, "commands_waiting", _waiting)
    q = JobQueue()
    await daemon._command_poll(q)
    assert q.pending() == set()
    waiting["n"] = 1
    await daemon._command_poll(q)
    assert q.pending() == {(JobKind.KEETA_SHOP_STATUS, "keeta")}


async def test_command_poll_survives_an_api_blip(monkeypatch):
    async def _boom(channel, kind=push.KEETA_SHOP_STATUS):
        raise RuntimeError("api down")

    monkeypatch.setattr(push, "commands_waiting", _boom)
    q = JobQueue()
    await daemon._command_poll(q)  # does not raise
    assert q.pending() == set()


async def test_shop_status_rests_and_opens_and_reports_each(monkeypatch):
    commands = [
        {"id": "c1", "shop_id": "111", "desired": "closed", "dry_run": False},
        {"id": "c2", "shop_id": "222", "desired": "open", "dry_run": False},
    ]
    seen: dict = {}
    reported: list[tuple[str, bool, str | None]] = []

    async def _claim(channel, kind=push.KEETA_SHOP_STATUS):
        assert kind == push.KEETA_SHOP_STATUS
        return commands

    async def _set(cmds, *, dry_run):
        seen.update(commands=cmds, dry_run=dry_run)
        return [
            {
                "id": "c1",
                "ok": True,
                "dry_run": False,
                "observed": {"deliveryRestStatus": 2},
            },
            {"id": "c2", "ok": False, "dry_run": False, "error": "keeta refused: nope"},
        ]

    async def _report(command_id, *, ok, dry_run, error=None, result=None):
        reported.append((command_id, ok, error))

    monkeypatch.setattr(push, "claim_commands", _claim)
    monkeypatch.setattr(warm, "set_keeta_shop_status_in_page", _set)
    monkeypatch.setattr(push, "push_command_result", _report)

    await daemon._dispatch(Job(kind=JobKind.KEETA_SHOP_STATUS, seq=0, channel="keeta"))

    assert seen["dry_run"] is False and len(seen["commands"]) == 2
    assert reported[0] == ("c1", True, None)
    assert (
        reported[1][0] == "c2" and reported[1][1] is False and "nope" in reported[1][2]
    )


async def test_shop_status_reports_failure_when_the_browser_dies(monkeypatch):
    reported: list[tuple[str, bool]] = []

    async def _claim(channel, kind=push.KEETA_SHOP_STATUS):
        return [{"id": "c1", "shop_id": "111", "desired": "closed", "dry_run": False}]

    async def _set(cmds, *, dry_run):
        raise RuntimeError("chrome crashed")

    async def _report(command_id, *, ok, dry_run, error=None, result=None):
        reported.append((command_id, ok))

    monkeypatch.setattr(push, "claim_commands", _claim)
    monkeypatch.setattr(warm, "set_keeta_shop_status_in_page", _set)
    monkeypatch.setattr(push, "push_command_result", _report)

    with pytest.raises(RuntimeError):
        await daemon._dispatch(
            Job(kind=JobKind.KEETA_SHOP_STATUS, seq=0, channel="keeta")
        )
    assert reported == [("c1", False)]


async def test_command_poll_enqueues_an_item_reconcile_on_its_own_kind(monkeypatch):
    async def _waiting(channel, kind=push.KEETA_SHOP_STATUS):
        return 1 if kind == push.KEETA_ITEM_STATUS else 0

    monkeypatch.setattr(push, "commands_waiting", _waiting)
    q = JobQueue()
    await daemon._command_poll(q)
    assert q.pending() == {(JobKind.KEETA_ITEM_STATUS, "keeta")}


async def test_item_status_claims_its_kind_and_reports_the_plan(monkeypatch):
    claimed: list[str] = []
    reported: list[tuple] = []

    async def _claim(channel, kind=push.KEETA_SHOP_STATUS):
        claimed.append(kind)
        return [{"id": "c1", "shop_id": "1644170195", "desired": "reconcile"}]

    async def _reconcile(cmds):
        return [
            {
                "id": "c1",
                "ok": True,
                "dry_run": True,
                "planned": {"to_off": 2},
                "report": "== keeta ==",
                "applied": 0,
            }
        ]

    async def _report(command_id, *, ok, dry_run, error=None, result=None):
        reported.append((command_id, ok, dry_run, result))

    monkeypatch.setattr(push, "claim_commands", _claim)
    monkeypatch.setattr(warm, "reconcile_keeta_availability_in_page", _reconcile)
    monkeypatch.setattr(push, "push_command_result", _report)

    await daemon._dispatch(Job(kind=JobKind.KEETA_ITEM_STATUS, seq=0, channel="keeta"))

    assert claimed == [push.KEETA_ITEM_STATUS]
    assert reported == [
        (
            "c1",
            True,
            True,
            {"planned": {"to_off": 2}, "applied": 0, "report": "== keeta =="},
        )
    ]


async def test_keeta_availability_reads_plans_then_writes(monkeypatch):
    from aggregator_bootstrap import keeta_pull

    posts: list[tuple[str, dict]] = []

    async def _signed(page, endpoint, shop_id, payload):
        posts.append((endpoint, payload))
        if endpoint == keeta_pull.KEETA_SPU_ENDPOINT:
            return {"code": 0, "data": {"spuList": [{"id": 11, "status": 1}]}}
        if endpoint == keeta_pull.KEETA_CHOICE_GROUP_LIST_ENDPOINT:
            return {"code": 0, "data": {"list": [{"id": 500}]}}
        return {"code": 0}

    async def _prime(page, who):
        return None

    class _Page:
        async def close(self):
            return None

    class _Ctx:
        async def new_page(self):
            return _Page()

    seen: dict = {}

    async def _plan(shop_id, spus, groups):
        seen.update(shop=shop_id, spus=spus, groups=groups)
        return {
            "dry_run": dry["v"],
            "spu": {"11": 0, "12": 1},
            "choice_skus": [{"group_id": "500", "sku_id": "2", "status": 0}],
            "summary": {"to_off": 2, "to_on": 1},
            "report": "r",
        }

    monkeypatch.setattr(keeta_pull, "_signed_post", _signed)
    monkeypatch.setattr(keeta_pull, "_prime_keeta_session", _prime)
    cmd = [{"id": "c1", "shop_id": "1644170195"}]

    dry = {"v": True}
    out = await keeta_pull.reconcile_keeta_availability(_Ctx(), cmd, plan_for=_plan)
    assert seen["shop"] == "1644170195" and seen["groups"] == [{"id": 500}]
    assert out[0]["ok"] and out[0]["dry_run"] and out[0]["applied"] == 0
    assert not any(
        e
        in (
            keeta_pull.KEETA_SPU_BATCH_STATUS_ENDPOINT,
            keeta_pull.KEETA_CHOICE_SKU_STATUS_ENDPOINT,
        )
        for e, _ in posts
    )

    posts.clear()
    dry["v"] = False
    out = await keeta_pull.reconcile_keeta_availability(_Ctx(), cmd, plan_for=_plan)
    writes = [
        (e, p)
        for e, p in posts
        if e
        in (
            keeta_pull.KEETA_SPU_BATCH_STATUS_ENDPOINT,
            keeta_pull.KEETA_CHOICE_SKU_STATUS_ENDPOINT,
        )
    ]
    assert out[0]["ok"] and out[0]["applied"] == 3
    assert {
        (p.get("status"), tuple(p.get("idList") or ()))
        for e, p in writes
        if e == keeta_pull.KEETA_SPU_BATCH_STATUS_ENDPOINT
    } == {(0, (11,)), (1, (12,))}
    assert [
        p for e, p in writes if e == keeta_pull.KEETA_CHOICE_SKU_STATUS_ENDPOINT
    ] == [
        {
            "shopId": 1644170195,
            "choiceGroupId": 500,
            "choiceGroupSkuId": 2,
            "choiceGroupIds": [],
            "status": 0,
        }
    ]


async def test_keeta_availability_write_order_and_per_item_errors(monkeypatch):
    """Products off, then sizes on, then sizes off, then products on — so a
    choice group never passes through zero (Keeta's 107000602) and a product
    comes back with its sizes right. One refused write is listed per item and
    does not fail the run when the others went through."""
    from aggregator_bootstrap import keeta_pull

    order: list[tuple] = []

    async def _signed(page, endpoint, shop_id, payload):
        if endpoint == keeta_pull.KEETA_SPU_BATCH_STATUS_ENDPOINT:
            order.append(("spu", payload["status"], tuple(payload["idList"])))
        elif endpoint == keeta_pull.KEETA_CHOICE_SKU_STATUS_ENDPOINT:
            order.append(("sku", payload["status"], payload["choiceGroupSkuId"]))
            if payload["choiceGroupSkuId"] == 9:
                return {"code": 107000602, "message": "minimum selections"}
        if endpoint == keeta_pull.KEETA_SPU_ENDPOINT:
            return {"code": 0, "data": {"spuList": []}}
        if endpoint == keeta_pull.KEETA_CHOICE_GROUP_LIST_ENDPOINT:
            return {"code": 0, "data": {"list": []}}
        return {"code": 0}

    async def _prime(page, who):
        return None

    class _Page:
        async def close(self):
            return None

    class _Ctx:
        async def new_page(self):
            return _Page()

    async def _plan(shop_id, spus, groups):
        return {
            "dry_run": False,
            "spu": {"11": 1, "12": 0},
            "choice_skus": [
                {"group_id": "500", "sku_id": "2", "status": 0},
                {"group_id": "500", "sku_id": "3", "status": 1},
                {"group_id": "600", "sku_id": "9", "status": 0},
            ],
            "summary": {},
            "report": "r",
        }

    monkeypatch.setattr(keeta_pull, "_signed_post", _signed)
    monkeypatch.setattr(keeta_pull, "_prime_keeta_session", _prime)
    out = await keeta_pull.reconcile_keeta_availability(
        _Ctx(), [{"id": "c1", "shop_id": "1644170195"}], plan_for=_plan
    )
    assert order == [
        ("spu", 0, (12,)),
        ("sku", 1, 3),
        ("sku", 0, 2),
        ("sku", 0, 9),
        ("spu", 1, (11,)),
    ]
    assert out[0]["ok"] is True and out[0]["applied"] == 4
    assert len(out[0]["write_errors"]) == 1
    assert out[0]["write_errors"][0].startswith("choice 600:9 -> 0")
    assert "107000602" in out[0]["error"]


def test_keeta_shop_status_bodies_are_the_portals_own():
    from aggregator_bootstrap.keeta_pull import (
        keeta_shop_status_body,
        keeta_status_matches,
    )

    path, body = keeta_shop_status_body("1644189187", "closed")
    assert path == "/api/scm/shop/status/set-rest"
    assert body == {
        "opSource": 1,
        "shopId": 1644189187,
        "reasonCode": 7,
        "operateSceneKey": "MERCHANT_INITIATIVE_SET_REST",
    }
    path, body = keeta_shop_status_body("1644189187", "open")
    assert path == "/api/scm/shop/status/set-open"
    assert body == {"opSource": 1, "shopId": 1644189187}
    # Read back on the rest status: a shop outside its hours reads closed anyway.
    assert keeta_status_matches(
        {"deliveryRestStatus": 2, "businessStatus": 2}, "closed"
    )
    assert keeta_status_matches({"deliveryRestStatus": 1, "businessStatus": 2}, "open")
    assert not keeta_status_matches({"deliveryRestStatus": 1}, "closed")
    assert not keeta_status_matches(None, "open")


# ── Keeta hours follow the week MM wants ─────────────────────────────────────


def _week(wed_open: bool = True) -> dict:
    closed = [{"startTime": 0, "endTime": 0, "option": 1}]
    open_ = [{"startTime": 28800, "endTime": 84600, "option": 1}]
    return {
        "dry_run": False,
        "shops": [
            {
                "shop_id": "1644174206",
                "branch_id": "b1",
                "weekly": {"tue": open_, "wed": open_ if wed_open else closed},
            }
        ],
    }


async def test_keeta_hours_poll_enqueues_when_the_week_changes(monkeypatch, tmp_path):
    """A holiday added for today changes the week → the write runs now, once."""
    monkeypatch.setattr(daemon.settings, "WORKER_HEARTBEAT_PATH", str(tmp_path / "hb"))
    week = {"now": _week(wed_open=True)}

    async def _pull():
        return week["now"]

    monkeypatch.setattr(push, "pull_keeta_hours", _pull)
    daemon._write_applied_keeta_week(daemon._keeta_week_fingerprint(week["now"]))

    q = JobQueue()
    await daemon._keeta_hours_poll(q)
    assert q.pending() == set()  # unchanged: no Chrome

    week["now"] = _week(wed_open=False)  # the holiday
    await daemon._keeta_hours_poll(q)
    assert q.pending() == {(JobKind.KEETA_HOURS, "keeta")}


async def test_keeta_hours_poll_runs_once_when_nothing_was_ever_applied(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(daemon.settings, "WORKER_HEARTBEAT_PATH", str(tmp_path / "hb"))

    async def _pull():
        return _week()

    monkeypatch.setattr(push, "pull_keeta_hours", _pull)
    q = JobQueue()
    await daemon._keeta_hours_poll(q)
    assert q.pending() == {(JobKind.KEETA_HOURS, "keeta")}


async def test_keeta_hours_poll_ignores_gated_off_and_api_blips(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon.settings, "WORKER_HEARTBEAT_PATH", str(tmp_path / "hb"))
    q = JobQueue()

    async def _empty():
        return {"dry_run": True, "shops": []}

    monkeypatch.setattr(push, "pull_keeta_hours", _empty)
    await daemon._keeta_hours_poll(q)

    async def _boom():
        raise RuntimeError("api down")

    monkeypatch.setattr(push, "pull_keeta_hours", _boom)
    await daemon._keeta_hours_poll(q)  # does not raise
    assert q.pending() == set()


async def test_keeta_hours_job_records_the_week_it_applied(monkeypatch, tmp_path):
    """Recorded at the start of the write, so the next poll is a no-op."""
    monkeypatch.setattr(daemon.settings, "WORKER_HEARTBEAT_PATH", str(tmp_path / "hb"))

    async def _pull():
        return _week(wed_open=False)

    async def _write(**kwargs):
        return {"results": []}

    async def _report(outcomes):
        return None

    monkeypatch.setattr(push, "pull_keeta_hours", _pull)
    monkeypatch.setattr(push, "push_keeta_hours_result", _report)
    monkeypatch.setattr(warm, "write_keeta_hours_in_page", _write)

    await daemon._dispatch(Job(kind=JobKind.KEETA_HOURS, seq=0, channel="keeta"))

    q = JobQueue()
    await daemon._keeta_hours_poll(q)
    assert q.pending() == set()
