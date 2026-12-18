"""The always-on worker daemon: one priority queue, one browser at a time.

This replaces the three host-cron one-shot containers (keeta pull, nightly warm,
2-minute heal) and their single shared `flock`. It is a long-lived process that
runs under a RESIDENT Xvfb (see docker-entrypoint.sh) but keeps NO browser
resident: a scheduler coroutine enqueues jobs on cadence, and a SINGLE consumer
drains the queue one job at a time, spawning Chrome for that job and tearing it
down after. One consumer ⇒ at most one Chrome ever ⇒ the RAM guarantee on the
e2-small, and job priority means a RELOGIN preempts a queued cookie WARM.

Every job runs under a hard `asyncio.wait_for` budget: a wedged Chrome (a stuck
OTP wait, a hung page.goto) is SIGKILLed via `browser.kill_live_chrome()` — the
in-process equivalent of the cron's `timeout -k 30 <budget>` — and the consumer
moves on. Nothing a job does can kill the consumer.

Cadences, timeouts and poll intervals are `config.Settings` fields (worker
tunables, defaults reproduce the retired cron timings); there are no bare magic
numbers here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import browser, observability, push, reauth, warm
from .browser import NeedsHumanLogin, NotLoggedInError
from .channels.probes import CHANNEL_PROBES
from .config import settings
from .queue import Job, JobKind, JobQueue

logger = logging.getLogger("aggregator-bootstrap")

#: Asia/Dubai is a permanent UTC+4 (no daylight saving since 1972), so we add a
#: fixed offset instead of depending on tzdata being present in the slim image.
_DXB_UTC_OFFSET = timedelta(hours=4)

#: JobKind → the Settings field holding its hard per-job timeout budget.
_TIMEOUT_FIELDS: dict[JobKind, str] = {
    JobKind.RELOGIN: "WORKER_RELOGIN_TIMEOUT_SECONDS",
    JobKind.WARM: "WORKER_WARM_TIMEOUT_SECONDS",
    JobKind.KEETA_ORDERS: "WORKER_KEETA_ORDERS_TIMEOUT_SECONDS",
    JobKind.KEETA_FINANCE: "WORKER_KEETA_FINANCE_TIMEOUT_SECONDS",
    JobKind.DELIVEROO_FINANCE: "WORKER_DELIVEROO_FINANCE_TIMEOUT_SECONDS",
    JobKind.KEETA_MENU: "WORKER_KEETA_MENU_TIMEOUT_SECONDS",
    JobKind.DELIVEROO_MENU: "WORKER_DELIVEROO_MENU_TIMEOUT_SECONDS",
    JobKind.KEETA_HOURS: "WORKER_KEETA_HOURS_TIMEOUT_SECONDS",
    JobKind.KEETA_SHOP_STATUS: "WORKER_KEETA_SHOP_STATUS_TIMEOUT_SECONDS",
    JobKind.KEETA_ITEM_STATUS: "WORKER_KEETA_ITEM_STATUS_TIMEOUT_SECONDS",
}

#: Channels the API remints itself over httpx (`policy.server_refreshable` —
#: currently Deliveroo only). heal_poll already skips these; job-failure used
#: to enqueue a headed RELOGIN anyway (a failed DELIVEROO_MENU capture then
#: burned Chrome doing what the next API sweep does for free). Instant set so
#: a failed job does not wait on pull_sessions.
_SERVER_REFRESHABLE_CHANNELS = frozenset({"deliveroo"})


def next_daily_dxb(hour: int, now_utc: datetime) -> datetime:
    """The next UTC instant at which the Dubai wall-clock reads `hour`:00.

    Kept as a pure function of `now_utc` so the scheduler stays testable. Returns a
    tz-aware UTC datetime strictly in the future (if `hour` has already passed today
    in Dubai, it rolls to tomorrow). This is how the nightly anti-bot warm stays
    aligned with the API's 23:00 Dubai (`AGGREGATOR_RUN_HOUR_DXB`) sweep window.
    """
    dxb_now = now_utc.astimezone(timezone.utc) + _DXB_UTC_OFFSET
    target = dxb_now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= dxb_now:
        target += timedelta(days=1)
    return target - _DXB_UTC_OFFSET


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _jitter() -> timedelta:
    """A random 0..`WORKER_JITTER_SECONDS` spread (zero when the setting is <= 0).

    Added to every scheduled fire so jobs pinned to the same wall-clock hour (the
    two nightly warms) and boot-relative interval jobs that would re-align on a
    restart do not arrive at the single consumer in a burst.
    """
    span = settings.WORKER_JITTER_SECONDS
    if span <= 0:
        return timedelta(0)
    return timedelta(seconds=random.uniform(0, span))


def _touch_heartbeat() -> None:
    """Bump the heartbeat file the compose healthcheck watches.

    Touched every scheduler tick (and after every job), so a daemon whose event
    loop is alive but idle still looks healthy, while a wedged loop goes stale.
    """
    path = Path(settings.WORKER_HEARTBEAT_PATH)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError:  # pragma: no cover — a heartbeat write failure is non-fatal
        logger.warning("daemon: could not touch heartbeat %s", path)


def _warm_channels() -> list[str]:
    """The channels to warm nightly, parsed from WORKER_WARM_CHANNELS."""
    out: list[str] = []
    for raw in settings.WORKER_WARM_CHANNELS.split(","):
        ch = raw.strip()
        if not ch:
            continue
        if ch not in CHANNEL_PROBES:
            logger.warning("daemon: ignoring unknown warm channel %r", ch)
            continue
        out.append(ch)
    return out


def _timeout_for(kind: JobKind) -> int:
    return int(getattr(settings, _TIMEOUT_FIELDS[kind]))


def _relogin_in_cooldown(channel: str) -> bool:
    """True when `channel` is inside its reauth backoff or its post-success floor.

    The same gate the heal poll applies, so an on-demand RELOGIN escalated from a
    failed job cannot tight-loop headed Chrome (each login pegs both vCPUs). Reads
    the two persisted cooldown files; called via `to_thread` off the event loop.
    """
    return (
        reauth._reauth_cooldown_remaining(channel) > 0
        or reauth._success_cooldown_remaining(channel) > 0
    )


async def _dispatch(job: Job) -> "reauth.ReloginOutcome | None":
    """Map a job to the existing coroutine that does the work — reuse, not reimpl.

    RELOGIN drives the stored login in a worker thread: `reauth._try_auto_relogin`
    is synchronous and starts its own event loop (`asyncio.run`), which cannot run
    inside the daemon's loop, so `to_thread` gives it one. It never raises; its
    outcome decides whether the channel's backoff is cleared or armed — and is
    returned so the consumer can chain follow-up work (a keeta orders pull while
    the fresh session is still valid).
    """
    if job.kind is JobKind.RELOGIN:
        outcome = await asyncio.to_thread(reauth._try_auto_relogin, job.channel)
        if outcome is reauth.ReloginOutcome.OK:
            # Stamp the success so `_heal_poll` will not re-drive a healthy-but-
            # short-lived session (Talabat's rotating cookie) again for
            # WORKER_MIN_RELOGIN_INTERVAL_SECONDS — the headed-Chrome CPU floor.
            await asyncio.to_thread(reauth._record_relogin_success, job.channel)
            await asyncio.to_thread(reauth._clear_reauth_backoff, job.channel)
        else:
            await asyncio.to_thread(
                reauth._record_reauth_failure,
                job.channel,
                transient=(outcome is reauth.ReloginOutcome.TRANSIENT),
            )
        return outcome
    if job.kind is JobKind.WARM:
        await warm.warm_channel(job.channel)
        return
    if job.kind is JobKind.KEETA_ORDERS:
        # Refresh the keeta session cookies + pull orders in-page (Keeta is
        # mtgsig-signed in-page, the one channel the API's httpx sweep cannot reach).
        # Finance is a separate nightly KEETA_FINANCE job so its slow downloads never
        # block a heal/orders behind them on the single consumer. (This is
        # warm_keeta_orders, NOT warm_channel("keeta") — the latter also pulls finance
        # and is the manual/CLI full pull.)
        await warm.warm_keeta_orders()
        return
    if job.kind is JobKind.KEETA_FINANCE:
        await warm.pull_keeta_finance_in_page()
        return
    if job.kind is JobKind.KEETA_MENU:
        # Read the Keeta menu in-page (mtgsig) and push it for the catalog sync.
        await warm.pull_keeta_menu_in_page()
        return
    if job.kind is JobKind.DELIVEROO_FINANCE:
        await warm.pull_deliveroo_invoices_in_page()
        return
    if job.kind is JobKind.DELIVEROO_MENU:
        # Capture the Deliveroo menu in-page (headed logon-pass). Hours are
        # httpx on the API — this job must not capture or push them.
        await warm.pull_deliveroo_menu_in_page()
        return
    if job.kind is JobKind.KEETA_SHOP_STATUS:
        await _run_keeta_shop_status()
        return
    if job.kind is JobKind.KEETA_ITEM_STATUS:
        await _run_keeta_item_status()
        return
    if job.kind is JobKind.KEETA_HOURS:
        # Persistent-profile in-page POST of `/api/scm/business-hour/update`.
        # One Chrome, torn down after — never a second browser beside finance/orders.
        # MM is the source of truth: pull each shop's whole weekly schedule from
        # the API (the DB-less worker's only route to it), mirror it in-page, then
        # report each shop's outcome back so it lands in `branch_hours_sync_run`.
        sched = await push.pull_keeta_hours()
        shops = sched.get("shops") or []
        dry = bool(sched.get("dry_run", True))
        if shops:
            # Recorded before the write, so a run that fails or times out is not
            # re-enqueued every poll; the nightly run is the retry.
            _write_applied_keeta_week(_keeta_week_fingerprint(sched))
        if not shops:
            # Sync gated off, or no mapped shop has an MM schedule: keep-alive
            # only (re-POST the portal's own map), nothing to record.
            await warm.write_keeta_hours_in_page(persist=True)
            return
        windows = [
            {"shop_id": s.get("shop_id"), "weekly": s.get("weekly")}
            for s in shops
            if s.get("shop_id")
        ]
        result = await warm.write_keeta_hours_in_page(
            windows=windows, persist=True, dry_run=dry
        )
        outcomes = _keeta_hours_outcomes(result, dry_run=dry)
        if outcomes:
            await push.push_keeta_hours_result(outcomes)
        return
    raise ValueError(f"unknown job kind {job.kind!r}")  # pragma: no cover


async def _run_keeta_shop_status() -> None:
    """Busy mode on Keeta: claim the waiting commands, rest/open each shop with
    the portal's own store-status verbs, and report each outcome — which is
    what moves the register's chip. One Chrome for the whole batch."""
    commands = await push.claim_commands("keeta")
    if not commands:
        return
    dry = any(bool(c.get("dry_run", True)) for c in commands)
    try:
        results = await warm.set_keeta_shop_status_in_page(commands, dry_run=dry)
    except Exception as exc:  # noqa: BLE001 — report it, then let the guard see it
        for command in commands:
            await push.push_command_result(
                str(command["id"]), ok=False, dry_run=dry, error=str(exc)[:500]
            )
        raise
    by_id = {str(r.get("id")): r for r in results}
    for command in commands:
        result = by_id.get(str(command["id"]))
        if result is None:
            await push.push_command_result(
                str(command["id"]),
                ok=False,
                dry_run=dry,
                error="the Keeta page did not write this shop",
            )
            continue
        await push.push_command_result(
            str(command["id"]),
            ok=bool(result.get("ok")),
            dry_run=bool(result.get("dry_run", dry)),
            error=result.get("error"),
            result={k: result[k] for k in ("observed", "planned") if k in result}
            or None,
        )


async def _run_keeta_item_status() -> None:
    """Keeta item availability: claim the waiting reconcile commands, let the
    API plan each shop against this run's read, write it, report each outcome
    (the plan's text report rides along for the trail). One Chrome."""
    commands = await push.claim_commands("keeta", kind=push.KEETA_ITEM_STATUS)
    if not commands:
        return
    try:
        results = await warm.reconcile_keeta_availability_in_page(commands)
    except Exception as exc:  # noqa: BLE001 — report it, then let the guard see it
        for command in commands:
            await push.push_command_result(
                str(command["id"]), ok=False, dry_run=True, error=str(exc)[:500]
            )
        raise
    by_id = {str(r.get("id")): r for r in results}
    for command in commands:
        result = by_id.get(str(command["id"])) or {
            "ok": False,
            "error": "the Keeta page did not reconcile this shop",
        }
        await push.push_command_result(
            str(command["id"]),
            ok=bool(result.get("ok")),
            dry_run=bool(result.get("dry_run", True)),
            error=result.get("error"),
            result={
                k: result[k]
                for k in ("planned", "applied", "write_errors", "report")
                if result.get(k) is not None
            }
            or None,
        )


async def _command_poll(queue: JobQueue) -> None:
    """Enqueue a Keeta busy-mode job, or an item-availability job, when the API
    says one is waiting. Busy mode is polled first: a cashier is watching it."""
    for kind, job, label in (
        (push.KEETA_SHOP_STATUS, JobKind.KEETA_SHOP_STATUS, "busy-mode"),
        (push.KEETA_ITEM_STATUS, JobKind.KEETA_ITEM_STATUS, "item-availability"),
    ):
        try:
            waiting = await push.commands_waiting("keeta", kind=kind)
        except Exception:  # noqa: BLE001 — a transient API blip must not kill the loop
            logger.debug("daemon: command poll could not reach the API", exc_info=True)
            return
        if waiting and await queue.put(job, "keeta"):
            logger.info("daemon: %s Keeta %s command(s) — enqueued", waiting, label)


def _keeta_week_fingerprint(sched: dict[str, Any]) -> str:
    """A stable hash of the Keeta week the API wants, per shop, plus `dry_run`."""
    shops = sorted(
        (str(s.get("shop_id")), s.get("weekly"))
        for s in (sched.get("shops") or [])
        if s.get("shop_id")
    )
    body = json.dumps(
        {"dry_run": bool(sched.get("dry_run", True)), "shops": shops},
        sort_keys=True,
    )
    return hashlib.sha256(body.encode()).hexdigest()


def _applied_keeta_week_path() -> Path:
    """Beside the heartbeat on the worker's volume, so a redeploy remembers it."""
    return Path(settings.WORKER_HEARTBEAT_PATH).with_name("keeta_hours.applied")


def _read_applied_keeta_week() -> str | None:
    try:
        return _applied_keeta_week_path().read_text().strip() or None
    except OSError:
        return None


def _write_applied_keeta_week(fingerprint: str) -> None:
    path = _applied_keeta_week_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(fingerprint)
    except OSError:  # pragma: no cover — worst case the next poll re-runs it
        logger.warning("daemon: could not record the applied Keeta week at %s", path)


async def _keeta_hours_poll(queue: JobQueue) -> None:
    """Re-apply Keeta's hours as soon as the week MM wants for it changes.

    Every other marketplace is pushed from the API each hour, but Keeta's save
    is in-page, so before this it changed once a night. A holiday added for
    today, or an hours edit, then waited until 05:00 — and a holiday's weekday
    stayed shut a morning longer than it should. This reads the week (one cheap
    GET, no browser) and starts the Chrome write only when it differs from the
    one last applied: when a holiday is added or removed, when one passes at
    midnight, or when someone edits the hours.
    """
    try:
        sched = await push.pull_keeta_hours()
    except Exception:  # noqa: BLE001 — a transient API blip must not kill the loop
        logger.debug("daemon: Keeta hours poll could not reach the API", exc_info=True)
        return
    if not sched.get("shops"):
        return
    if _keeta_week_fingerprint(sched) == _read_applied_keeta_week():
        return
    if await queue.put(JobKind.KEETA_HOURS, "keeta"):
        logger.info("daemon: Keeta week changed — hours write enqueued")


def _keeta_hours_outcomes(
    result: dict[str, Any], *, dry_run: bool
) -> list[dict[str, Any]]:
    """Map `write_keeta_today_hours` per-shop results to the API's outcome shape.

    A `skipped` shop (no weekly map to mirror) records nothing; a dry-run shop
    carries its `planned` body; a live shop is `ok` iff the save returned
    `code == 0`, else the raw response is the error.
    """
    outcomes: list[dict[str, Any]] = []
    for item in result.get("results") or []:
        shop_id = item.get("shopId")
        if not shop_id or item.get("skipped"):
            continue
        if "planned" in item:
            outcomes.append(
                {
                    "shop_id": str(shop_id),
                    "ok": True,
                    "dry_run": True,
                    "planned": item["planned"],
                }
            )
            continue
        raw = item.get("raw")
        code = raw.get("code") if isinstance(raw, dict) else None
        ok = code == 0
        outcomes.append(
            {
                "shop_id": str(shop_id),
                "ok": ok,
                "dry_run": dry_run,
                "error": None if ok else str(raw)[:500],
            }
        )
    return outcomes


async def run_job_guarded(queue: JobQueue, job: Job) -> None:
    """Run one job under its hard timeout. Nothing here escapes to the consumer.

    On timeout: SIGKILL the wedged Chrome and park the channel on the SHORT
    (transient) backoff — a wedge is not a human-only wall. On a dead stored
    session (`NeedsHumanLogin`/`NotLoggedInError` from a warm/pull): escalate to a
    RELOGIN, which preempts the queue, mirroring the old warm cron's --auto-relogin.
    Any other error is logged and swallowed.
    """
    budget = _timeout_for(job.kind)
    label = f"{job.kind.name}{('/' + job.channel) if job.channel else ''}"
    logger.info("daemon: running %s (budget %ss)", label, budget)
    outcome: reauth.ReloginOutcome | None = None
    try:
        outcome = await asyncio.wait_for(_dispatch(job), timeout=budget)
    except (asyncio.TimeoutError, TimeoutError):
        logger.error("daemon: %s exceeded %ss — killing Chrome", label, budget)
        observability.note_job_timeout(job.kind.name, job.channel, budget)
        browser.kill_live_chrome()
        if job.channel:
            await asyncio.to_thread(
                reauth._record_reauth_failure, job.channel, transient=True
            )
    except (NeedsHumanLogin, NotLoggedInError) as exc:
        if job.kind is not JobKind.RELOGIN and job.channel:
            # A job found its stored session dead. Escalate to a RELOGIN — but
            # honour the SAME cooldowns the heal poll uses, or a job that keeps
            # failing signed-out (a keeta session that dies within seconds of a
            # relogin) would tight-loop headed Chrome logins, each pegging this
            # e2-small's CPU. The job-failure path used to enqueue unconditionally;
            # the success floor just stamped by that relogin now blocks the loop,
            # and the next scheduled run (or heal poll, out of cooldown) retries.
            in_cooldown = await asyncio.to_thread(_relogin_in_cooldown, job.channel)
            if in_cooldown:
                logger.info(
                    "daemon: %s is dead but in relogin cooldown — not re-driving",
                    label,
                )
            elif job.channel in _SERVER_REFRESHABLE_CHANNELS:
                # Same skip heal_poll applies: the API remints this channel.
                logger.info(
                    "daemon: %s is dead but server-refreshable — leaving it to the API",
                    label,
                )
            else:
                logger.warning(
                    "daemon: %s stored session is dead (%s) — enqueuing RELOGIN",
                    label,
                    exc,
                )
                await queue.put(JobKind.RELOGIN, job.channel)
        else:
            logger.warning("daemon: %s needs a human login: %s", label, exc)
    except Exception as exc:  # noqa: BLE001 — one job must never kill the consumer
        logger.exception("daemon: %s failed", label)
        observability.capture_exception(
            exc, tags={"kind": job.kind.name, "channel": job.channel or "-"}
        )
    else:
        logger.info("daemon: finished %s", label)
        # Capture-while-fresh: keeta's merchant session signs out server-side within
        # minutes (its cookie TTL is long but the session is not), so waiting for the
        # 3-hourly KEETA_ORDERS to hydrate the session it just minted finds it dead —
        # the silent zero-orders gap. Pull orders NOW, while the session is fresh. The
        # queue dedupes, and the success floor stamped above stops a failed pull from
        # re-driving a relogin, so this cannot loop.
        if (
            job.kind is JobKind.RELOGIN
            and job.channel == "keeta"
            and outcome is reauth.ReloginOutcome.OK
        ):
            logger.info("daemon: keeta relogin OK — pulling orders while fresh")
            await queue.put(JobKind.KEETA_ORDERS, "keeta")


async def _heal_poll(queue: JobQueue) -> None:
    """Ask the API which sessions are dead and enqueue a RELOGIN for each.

    Reads the API's status-only verdict rather than hydrating/decrypting every
    credential bundle on every five-minute poll. The API remains the one owner of
    "dead" (including advisory cookie-expiry policy), and per-channel backoff still
    keeps a human-only channel from being re-driven every poll. A channel that went
    healthy on its own has any standing backoff cleared, exactly as before.
    """
    try:
        channels = await push.pull_session_health()
    except Exception:  # noqa: BLE001 — a transient API blip must not kill the loop
        logger.exception("daemon: heal poll could not read session health")
        return
    for channel in channels:
        ch = channel.get("channel")
        if not ch:
            continue
        needs_heal = channel.get("needs_heal")
        if needs_heal is None:
            # Rolling-deploy compatibility with an API slot that still returns
            # the original status/expiry-only response.
            needs_heal = bool(
                channel.get("status") != "live"
                or channel.get("token_expired")
                or channel.get("cookie_expired")
            )
        if not needs_heal:
            await asyncio.to_thread(reauth._clear_reauth_backoff, ch)
            continue
        if channel.get("server_refreshable") or ch in _SERVER_REFRESHABLE_CHANNELS:
            # The API renews this channel itself over httpx (Deliveroo re-mints its
            # token before every sweep). A headed RELOGIN here would burn a Chrome
            # on this e2-small doing what the next API sweep does for free.
            continue
        if reauth._reauth_cooldown_remaining(ch) > 0:
            continue
        # A channel that re-logged in successfully within the floor is not re-driven
        # again yet, even if it looks dead — this is what stops Talabat's hourly
        # cookie rotation from spawning a headed Chrome on every 2-minute heal poll.
        if reauth._success_cooldown_remaining(ch) > 0:
            continue
        if await queue.put(JobKind.RELOGIN, ch):
            logger.info("daemon: %s is dead — enqueued RELOGIN", ch)


@dataclass
class _Daily:
    """A once-a-day job pinned to a Dubai wall-clock hour."""

    next_at: datetime
    kind: JobKind
    channel: str
    hour: int


def _daily_jobs(now: datetime) -> list[_Daily]:
    """The once-a-day jobs pinned to a Dubai wall-clock hour, with jitter applied.

    Pure enough to unit-test: Keeta hours (when enabled) sits after Keeta finance
    on the same one-Chrome queue (05:00 vs 04:00 DXB) so the slow download
    finishes first. Hours Chrome is skipped unless WORKER_KEETA_HOURS_ENABLED —
    catalog writes are a separate API flag the worker does not see.
    """
    daily: list[_Daily] = [
        _Daily(
            next_at=next_daily_dxb(settings.WORKER_WARM_HOUR_DXB, now) + _jitter(),
            kind=JobKind.WARM,
            channel=ch,
            hour=settings.WORKER_WARM_HOUR_DXB,
        )
        for ch in _warm_channels()
    ]
    daily.append(
        _Daily(
            next_at=next_daily_dxb(settings.WORKER_DELIVEROO_FINANCE_HOUR_DXB, now)
            + _jitter(),
            kind=JobKind.DELIVEROO_FINANCE,
            channel="deliveroo",
            hour=settings.WORKER_DELIVEROO_FINANCE_HOUR_DXB,
        )
    )
    # Keeta FINANCE is nightly (settled files are slow to re-download); Keeta ORDERS
    # is the frequent interval job below (capture-before-masking). Splitting them
    # keeps the long finance download off the every-few-hours hot path.
    daily.append(
        _Daily(
            next_at=next_daily_dxb(settings.WORKER_KEETA_FINANCE_HOUR_DXB, now)
            + _jitter(),
            kind=JobKind.KEETA_FINANCE,
            channel="keeta",
            hour=settings.WORKER_KEETA_FINANCE_HOUR_DXB,
        )
    )
    if settings.WORKER_KEETA_HOURS_ENABLED:
        daily.append(
            _Daily(
                next_at=next_daily_dxb(settings.WORKER_KEETA_HOURS_HOUR_DXB, now)
                + _jitter(),
                kind=JobKind.KEETA_HOURS,
                channel="keeta",
                hour=settings.WORKER_KEETA_HOURS_HOUR_DXB,
            )
        )
    return daily


async def _run_scheduler(queue: JobQueue) -> None:
    """Enqueue jobs on their cadence. Idempotent: the queue dedupes, so re-enqueuing
    a still-pending job is a no-op — the scheduler never has to track in-flight state
    beyond its own next-due timers."""
    now = _now_utc()
    daily = _daily_jobs(now)
    # Interval jobs fire immediately on start, so a fresh deploy pulls Keeta orders
    # and heals dead sessions at once rather than waiting a full cadence.
    keeta_delta = timedelta(hours=settings.WORKER_KEETA_PULL_INTERVAL_HOURS)
    heal_delta = timedelta(seconds=settings.WORKER_HEAL_POLL_SECONDS)
    keeta_next = now
    heal_next = now
    command_delta = timedelta(seconds=max(settings.WORKER_COMMAND_POLL_SECONDS, 1))
    command_next = now
    #: Keeta HOURS change poll — only where the Keeta hours write is enabled.
    hours_poll_delta = timedelta(
        seconds=max(settings.WORKER_KEETA_HOURS_POLL_SECONDS, 60)
    )
    hours_poll_next = now if settings.WORKER_KEETA_HOURS_ENABLED else None
    #: Keeta MENU cadence — disabled when the interval is <= 0.
    menu_hours = settings.WORKER_KEETA_MENU_INTERVAL_HOURS
    menu_delta = timedelta(hours=menu_hours) if menu_hours > 0 else None
    menu_next = now
    #: Deliveroo MENU cadence — disabled when the interval is <= 0. Hours are
    #: httpx on the API; this job is the headed logon-pass menu capture only.
    del_menu_hours = settings.WORKER_DELIVEROO_MENU_INTERVAL_HOURS
    del_menu_delta = timedelta(hours=del_menu_hours) if del_menu_hours > 0 else None
    del_menu_next = now
    tick = max(settings.WORKER_SCHEDULER_TICK_SECONDS, 1)

    hours_note = (
        f"@{settings.WORKER_KEETA_HOURS_HOUR_DXB:02d}:00 DXB"
        if settings.WORKER_KEETA_HOURS_ENABLED
        else "off"
    )
    logger.info(
        "daemon: scheduler up — warm=%s@%02d:00 DXB, keeta orders every %sh, "
        "keeta finance @%02d:00 DXB, keeta hours %s, keeta menu every %sh, "
        "deliveroo menu every %sh, heal every %ss",
        [d.channel for d in daily if d.kind is JobKind.WARM],
        settings.WORKER_WARM_HOUR_DXB,
        settings.WORKER_KEETA_PULL_INTERVAL_HOURS,
        settings.WORKER_KEETA_FINANCE_HOUR_DXB,
        hours_note,
        menu_hours if menu_hours > 0 else 0,
        del_menu_hours if del_menu_hours > 0 else 0,
        settings.WORKER_HEAL_POLL_SECONDS,
    )
    while True:
        now = _now_utc()
        _touch_heartbeat()
        for entry in daily:
            if now >= entry.next_at:
                await queue.put(entry.kind, entry.channel)
                entry.next_at = next_daily_dxb(entry.hour, now) + _jitter()
        if now >= keeta_next:
            await queue.put(JobKind.KEETA_ORDERS, "keeta")
            keeta_next = now + keeta_delta + _jitter()
        if menu_delta is not None and now >= menu_next:
            await queue.put(JobKind.KEETA_MENU, "keeta")
            menu_next = now + menu_delta + _jitter()
        if del_menu_delta is not None and now >= del_menu_next:
            await queue.put(JobKind.DELIVEROO_MENU, "deliveroo")
            del_menu_next = now + del_menu_delta + _jitter()
        if now >= heal_next:
            await _heal_poll(queue)
            heal_next = now + heal_delta
        if now >= command_next:
            await _command_poll(queue)
            command_next = now + command_delta
        if hours_poll_next is not None and now >= hours_poll_next:
            await _keeta_hours_poll(queue)
            hours_poll_next = now + hours_poll_delta
        # Wake for whichever comes first: the next scheduler tick or the next
        # command poll (which is the shorter of the two by default).
        await asyncio.sleep(
            max(1.0, min(tick, (command_next - _now_utc()).total_seconds()))
        )


async def _run_consumer(queue: JobQueue) -> None:
    """The single browser worker: one job at a time, forever."""
    while True:
        job = await queue.get()
        try:
            await run_job_guarded(queue, job)
        finally:
            queue.complete(job)
        _touch_heartbeat()


async def run_daemon() -> None:
    """Run the scheduler and the single consumer until the process is stopped."""
    queue = JobQueue()
    logger.info("aggregator worker daemon starting")
    _touch_heartbeat()
    await asyncio.gather(_run_consumer(queue), _run_scheduler(queue))
