"""Hand a captured session (or Keeta's in-page orders) to the mm-ecommerce API.

The same HTTPS-with-bearer push the standalone scraper used for bulk ingest: the
worker holds the shared `AGGREGATOR_SESSION_PUSH_TOKEN`, the API checks it in
constant time. The session blobs are sealed on arrival, so the token is the only
secret in flight.

`pull_sessions` is the deploy/restart counterpart: the API is the source of
truth, and a new worker with an empty volume hydrates local `storage_state`
files from the encrypted row rather than asking for a login.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from .config import settings

logger = logging.getLogger(__name__)


def _headers() -> dict[str, str]:
    token = (settings.AGGREGATOR_SESSION_PUSH_TOKEN or "").strip()
    if not token:
        raise RuntimeError(
            "AGGREGATOR_SESSION_PUSH_TOKEN is empty. Set it in apps/api/.env "
            "(or the worker env). GitHub secrets only reach production after a deploy."
        )
    return {"Authorization": f"Bearer {token}"}


async def push_session(payload: dict[str, Any]) -> dict[str, Any]:
    """POST one captured session to /aggregators/session."""
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/session"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, json=payload, headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def report_reauth_backoff(channel: str, backoff_until: float | None) -> None:
    """Tell the API when this channel's login will next be re-driven, so the ingest
    can skip a reauth wait the heal daemon will not honour in time. `backoff_until`
    is a unix timestamp (seconds) or None to clear. Best-effort — a reporting blip
    must never fail the heal loop."""
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/worker/reauth-backoff"
    iso = (
        datetime.fromtimestamp(backoff_until, tz=UTC).isoformat()
        if backoff_until is not None
        else None
    )
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            url, json={"channel": channel, "backoff_until": iso}, headers=_headers()
        )
        resp.raise_for_status()


async def pull_sessions() -> list[dict[str, Any]]:
    """GET every live session blob the worker is allowed to hydrate from.

    Empty list if the API has nothing yet (first login still to happen), not
    an error. A 401/5xx still raises — those are config/availability faults.
    """
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/worker/sessions"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(url, headers=_headers())
        resp.raise_for_status()
        body = resp.json()
    if isinstance(body, list):
        return body
    return body.get("sessions") or []


async def pull_session_health() -> list[dict[str, Any]]:
    """GET the small, secret-free session-health rows used by the heal poll.

    The daemon asks every five minutes. Hydrating cookies, tokens and browser
    storage on every one of those reads transferred ~155 KB and decrypted every
    session even when all channels were healthy. The API owns the liveness
    policy, so this response includes its final `needs_heal` verdict.
    """
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/worker/needs-heal"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, headers=_headers())
        resp.raise_for_status()
        body = resp.json()
    if isinstance(body, list):
        return body
    return body.get("sessions") or []


async def pull_keeta_hours() -> dict[str, Any]:
    """GET MM's weekly schedule per Keeta shop for the in-page hours write.

    Returns `{dry_run, shops:[{shop_id, branch_id, weekly}]}` — `weekly` keyed
    `sun`..`sat` (seconds-from-midnight). The worker has no DB, so this is where
    MM's source-of-truth schedule reaches the Keeta job. An empty `shops` list
    (sync gated off, or no mapped shop has an MM schedule) means "leave the
    portal as-is". A 401/5xx raises (config/availability fault)."""
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/worker/keeta/hours"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(url, headers=_headers())
        resp.raise_for_status()
        body = resp.json()
    if not isinstance(body, dict):
        return {"dry_run": True, "shops": []}
    return {
        "dry_run": bool(body.get("dry_run", True)),
        "shops": body.get("shops") or [],
    }


async def push_keeta_hours_result(outcomes: list[dict]) -> dict[str, Any]:
    """POST per-shop Keeta hours outcomes to /aggregators/keeta/hours-result so
    each is recorded as a `branch_hours_sync_run` row (and alerted on failure).
    Each outcome is `{shop_id, ok, error?, dry_run, planned?}`."""
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/keeta/hours-result"
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(url, json={"outcomes": outcomes}, headers=_headers())
        resp.raise_for_status()
        return resp.json()


#: The API's worker-command kinds. A claim/poll names its kind; with none the
#: API answers for busy mode only.
KEETA_SHOP_STATUS = "keeta_shop_status"
KEETA_ITEM_STATUS = "keeta_item_status"


async def commands_waiting(channel: str, kind: str = KEETA_SHOP_STATUS) -> int:
    """GET how many commands of `kind` wait for this channel (the cheap poll)."""
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/worker/commands/waiting"
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            url, params={"channel": channel, "kind": kind}, headers=_headers()
        )
        resp.raise_for_status()
        return int((resp.json() or {}).get("waiting") or 0)


async def claim_commands(
    channel: str, kind: str = KEETA_SHOP_STATUS
) -> list[dict[str, Any]]:
    """POST-claim the waiting commands: `[{id, shop_id, desired, dry_run, weekly}]`.

    Claimed at run time, not at poll time, so a command never sits claimed
    behind a long job and times out before it starts.
    """
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/worker/commands/claim"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url, params={"channel": channel, "kind": kind}, headers=_headers()
        )
        resp.raise_for_status()
        return list((resp.json() or {}).get("commands") or [])


async def plan_keeta_availability(
    shop_id: str, spus: list[dict], choice_groups: list[dict]
) -> dict[str, Any]:
    """POST one Keeta shop's fresh read; the API answers with what to write to
    make it match MM (`{dry_run, spu, choice_skus, summary, report}`)."""
    url = (
        f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/worker/"
        "keeta-availability/plan"
    )
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            url,
            json={"shop_id": shop_id, "spus": spus, "choice_groups": choice_groups},
            headers=_headers(),
        )
        resp.raise_for_status()
        return resp.json() or {}


async def push_command_result(
    command_id: str,
    *,
    ok: bool,
    dry_run: bool,
    error: str | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    """POST one command's outcome; the API moves the register's busy chip."""
    url = (
        f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/worker/commands/"
        f"{command_id}/result"
    )
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url,
            json={"ok": ok, "dry_run": dry_run, "error": error, "result": result},
            headers=_headers(),
        )
        resp.raise_for_status()


async def push_keeta_orders(payloads: list[dict]) -> dict[str, Any]:
    """POST in-page-fetched Keeta order payloads to /aggregators/keeta/orders.

    Chunks by a few getOrders responses at a time — a full-month multi-shop
    dump can be tens of MB and a single POST times out at the edge before the
    API finishes the Decimal-safe upserts.
    """
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/keeta/orders"
    chunk_size = 2
    ingested = 0
    async with httpx.AsyncClient(timeout=180) as client:
        for i in range(0, len(payloads), chunk_size):
            chunk = payloads[i : i + chunk_size]
            resp = await client.post(url, json={"payloads": chunk}, headers=_headers())
            resp.raise_for_status()
            body = resp.json()
            ingested += int(body.get("ingested") or 0)
    return {"ingested": ingested}


async def push_keeta_menu(payloads: list[dict]) -> dict[str, Any]:
    """POST the in-page-fetched Keeta menu (one payload per shop) to
    /aggregators/keeta/menu. Small (a bakery menu), so a single POST is fine."""
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/keeta/menu"
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(url, json={"payloads": payloads}, headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def push_deliveroo_menu(payloads: list[dict]) -> dict[str, Any]:
    """POST the in-page-captured Deliveroo menu (one payload per restaurant:
    `{rst_id, menu}`) to /aggregators/deliveroo/menu. Hours are not in this
    push — the API reads them over httpx. Small, single POST."""
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/deliveroo/menu"
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(url, json={"payloads": payloads}, headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def push_keeta_finance(payloads: list[dict]) -> dict[str, Any]:
    """POST in-page-fetched Keeta finance payloads to /aggregators/keeta/finance.

    Mirrors the orders push: chunked to avoid edge timeouts on a large dump.
    Returns accumulated `{"statements": int, "payouts": int}` across all chunks.
    When the worker obtained only download-task metadata (no settled figures yet),
    the API still responds 200 with zero counts; the caller should log that case.

    ONE bill per request: a weekly billing XLSX is hundreds of per-order statement
    lines, and the API ingests each on its own committed session. Two bills to a
    request pushed a single request past the ~60s edge timeout (a 504 the worker saw
    while the API kept working); one bill keeps every request short and lets a failed
    one retry on the next run without dragging its neighbour down.
    """
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/keeta/finance"
    chunk_size = 1
    statements = 0
    payouts = 0
    failures = 0
    async with httpx.AsyncClient(timeout=180) as client:
        for i in range(0, len(payloads), chunk_size):
            chunk = payloads[i : i + chunk_size]
            try:
                resp = await client.post(
                    url, json={"payloads": chunk}, headers=_headers()
                )
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                # One bill's request failing (a slow edge timeout, a transient 5xx)
                # must not drop the bills after it — the API commits per bill and the
                # ingest is idempotent, so a skipped bill simply lands on the next
                # run. Logged and counted; the caller surfaces a non-zero failure.
                failures += 1
                logger.warning("keeta finance bill push failed (%s) — skipped", exc)
                continue
            body = resp.json()
            statements += int(body.get("statements") or 0)
            payouts += int(body.get("payouts") or 0)
    return {"statements": statements, "payouts": payouts, "failures": failures}


async def push_deliveroo_finance(payloads: list[dict]) -> dict[str, Any]:
    """POST in-page-fetched Deliveroo invoice payloads to /aggregators/deliveroo/finance.

    Mirrors the Keeta finance push: chunked to avoid edge timeouts on a large
    dump. Each payload carries one invoice's raw dict plus its statement CSV
    text and (when Cloudflare let the download through) its statement PDF as
    base64. Returns accumulated `{"statements": int, "lines": int}`.
    """
    url = f"{settings.AGGREGATOR_API_URL}/api/v1/aggregators/deliveroo/finance"
    chunk_size = 2
    statements = 0
    lines = 0
    async with httpx.AsyncClient(timeout=180) as client:
        for i in range(0, len(payloads), chunk_size):
            chunk = payloads[i : i + chunk_size]
            resp = await client.post(url, json={"payloads": chunk}, headers=_headers())
            resp.raise_for_status()
            body = resp.json()
            statements += int(body.get("statements") or 0)
            lines += int(body.get("lines") or 0)
    return {"statements": statements, "lines": lines}
