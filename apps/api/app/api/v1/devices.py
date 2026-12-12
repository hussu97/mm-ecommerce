"""Terminal registration, pairing, and printer configuration."""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionFactory
from app.core.deps import get_db
from app.core.exceptions import ConflictError, UnauthorizedError
from app.core.limiter import limiter
from app.core.permissions import ensure_person, require
from app.core.security import delegated_actor
from app.models import (
    Branch,
    Device,
    DeviceStatusEnum,
    Printer,
)
from app.models.base import utcnow
from app.models.branch import branch_joined_loads
from app.models.device_push_token import DevicePushToken
from app.models.user import User
from app.schemas.pos import (
    BranchResponse,
    DeviceCreate,
    DevicePairRequest,
    DevicePairResponse,
    DeviceResponse,
    DeviceSessionResponse,
    DeviceUpdate,
    PrinterCreate,
    PrinterResponse,
    PrinterUpdate,
)
from app.schemas.pos_counter import DeviceHeartbeatRequest
from app.services import audit_service, crud_service, push_service
from app.services.inventory.access_service import assert_branch_access
from app.services.orders import custom_order_service
from app.services.pos import busy_mode_service

logger = logging.getLogger("mm.pos.devices")

router = APIRouter()

PAIRING_CODE_TTL = timedelta(minutes=15)
PAIRING_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I/O/0/1


def hash_device_token(token: str) -> str:
    """Device tokens are high-entropy, so a fast digest is the right primitive."""
    return hashlib.sha256(token.encode()).hexdigest()


def _generate_pairing_code() -> str:
    return "".join(secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(8))


#: How stale `last_seen_at` may get before an authenticated request refreshes it.
#: Comfortably under the five minutes the dashboards treat as offline, so a
#: terminal that is talking to us is never reported as down; long enough that a
#: busy till ringing up a check does not write a row per request.
SEEN_REFRESH_SECONDS = 60


#: The platforms `devices.platform` may hold. Mirrors the CHECK in
#: `124_device_build_platform` and in `Device.__table_args__`; a header naming
#: anything else is dropped rather than written, because the alternative is a
#: constraint violation inside a best-effort stamp.
ALLOWED_PLATFORMS = ("ios", "android")

#: Column widths from the model. A header is client-supplied and arrives at
#: whatever length the client felt like; truncating is kinder than a 500 from a
#: bookkeeping write, and the first 30 characters of a version string are the
#: version string.
_MAX_APP_VERSION = 30
_MAX_BUILD_NUMBER = 20


@dataclass(frozen=True)
class ReportedBuild:
    """
    What the `X-App-*` headers said, cleaned up enough to store.

    Every field optional and independently so: a terminal on a build that
    predates one of these headers still sends the others, and half an answer is
    worth more than none. `None` means *the device said nothing*, which is why
    `changed_from` below treats it as "no news" rather than "cleared" — a
    missing header must never blank a column that a previous request filled.
    """

    app_version: str | None = None
    build_number: str | None = None
    platform: str | None = None

    @classmethod
    def from_headers(
        cls,
        app_version: str | None,
        build_number: str | None,
        platform: str | None,
    ) -> ReportedBuild:
        def clean(value: str | None, limit: int) -> str | None:
            if value is None:
                return None
            trimmed = value.strip()[:limit]
            return trimmed or None

        normalised = (platform or "").strip().lower()
        return cls(
            app_version=clean(app_version, _MAX_APP_VERSION),
            build_number=clean(build_number, _MAX_BUILD_NUMBER),
            platform=normalised if normalised in ALLOWED_PLATFORMS else None,
        )

    def changed_from(self, device: Device) -> bool:
        """
        Whether any of this is news.

        Compared against a row already in memory, so asking costs nothing — and
        a terminal ringing up sales all afternoon on an unchanged build writes
        nothing beyond its ordinary `last_seen_at` throttle.
        """
        return any(
            value is not None and value != getattr(device, field)
            for field, value in (
                ("app_version", self.app_version),
                ("build_number", self.build_number),
                ("platform", self.platform),
            )
        )

    def as_updates(self) -> dict[str, str]:
        """Only what was actually reported. See the note on `None` above."""
        return {
            field: value
            for field, value in (
                ("app_version", self.app_version),
                ("build_number", self.build_number),
                ("platform", self.platform),
            )
            if value is not None
        }


async def _stamp_last_seen(
    device_id: uuid.UUID, now, build: ReportedBuild | None = None
) -> None:
    """
    Write `last_seen_at`, and whatever the app said about itself, on a session
    of its own — and never complain.

    Its own session because this runs inside an auth *dependency*, and a
    dependency that commits the request session commits whatever the request
    had written so far — half a state change, made permanent by a bookkeeping
    stamp. The convention is that services flush and the request commits
    exactly once; a side-fact like "this terminal spoke to us" goes on a
    dedicated short-lived session, the same shape as `email_service._log`
    and the webhook `Recorder`, so it also survives if the request later
    rolls back — the terminal did speak to us, whatever its request did.

    Best-effort by design: a till whose stamp cannot be written is still a
    till that authenticated, and failing its sale over a dashboard freshness
    column would invert what matters.
    """
    try:
        values: dict = {"last_seen_at": now}
        if build is not None:
            values.update(build.as_updates())
        async with AsyncSessionFactory() as session:
            await session.execute(
                update(Device).where(Device.id == device_id).values(**values)
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 — see the docstring
        logger.warning("Could not stamp last_seen_at for device %s: %s", device_id, exc)


async def authenticate_device(
    db: AsyncSession, token: str | None, build: ReportedBuild | None = None
) -> Device:
    """
    Resolve the `X-Device-Token` header to a paired device, and record that we
    heard from it.

    `last_seen_at` used to be written only by pairing and by the explicit
    heartbeat, which a terminal sends once at launch. Five minutes later every
    dashboard reported it offline — including tills that had been ringing up
    sales all afternoon, which made "offline devices" a number nobody could act
    on. Seen means last spoke to us, so it is stamped here, at the single choke
    point every device-authenticated request passes through.

    Throttled to one write a minute per device. Without that a till mid-service
    would write a row per tap.

    The build the app reports rides along on the same write. It is the same kind
    of fact — something true about the terminal rather than about its request —
    and it has the same failure budget, which is none: a version column is not
    worth failing a sale over.

    A *change* of build skips the throttle. That is the moment worth catching,
    it happens once per update rather than once per tap, and waiting up to a
    minute to record it would mean a terminal that updates and then goes quiet
    reports the old build until it next speaks.
    """
    device = await _resolve_device(db, token)
    stamp = _note_seen(device, build)
    if stamp is not None:
        # The durable write goes through `_stamp_last_seen` — never
        # `db.commit()` here, which used to commit the whole request session
        # from inside an auth dependency.
        await _stamp_last_seen(device.id, *stamp)

    return device


def _note_seen(
    device: Device, build: ReportedBuild | None
) -> tuple[datetime, ReportedBuild | None] | None:
    """
    Apply the throttled "we heard from it" stamp to the in-memory row, and say
    whether it still has to be written — as `(now, build)` for
    `_stamp_last_seen`, or None when nothing is due.

    The in-memory copy is refreshed so the throttle and anything else this
    request reads off the row agree with what is written.
    """
    now = utcnow()
    seen_is_stale = (
        device.last_seen_at is None
        or (now - device.last_seen_at).total_seconds() >= SEEN_REFRESH_SECONDS
    )
    build_is_news = build is not None and build.changed_from(device)
    if not (seen_is_stale or build_is_news):
        return None
    device.last_seen_at = now
    if build is not None:
        for field, value in build.as_updates().items():
            setattr(device, field, value)
    return now, build


async def _resolve_device(db: AsyncSession, token: str | None) -> Device:
    """The paired, enabled device a token names — or the 401 that says why not."""
    if not token:
        raise UnauthorizedError("Device token required")
    stmt = select(Device).where(
        Device.token_hash == hash_device_token(token),
        Device.deleted_at.is_(None),
    )
    device = (await db.execute(stmt)).scalar_one_or_none()
    if device is None:
        # The only 401 here that means "this terminal is no longer paired": the
        # token matches no device, so it is worthless and the app is right to
        # throw it away and ask for a new pairing code.
        #
        # Coded, because the register cannot tell that from the wording. It used
        # to treat *every* 401 from the heartbeat as an unpairing — including a
        # missing header and the wrong-host refusal below — and discard a
        # working device token over a configuration mistake. That is why a
        # terminal asked for a pairing code every morning.
        raise UnauthorizedError("Unrecognised device token", code="device_revoked")
    if device.status == DeviceStatusEnum.DISABLED.value:
        # Deliberately *not* coded. The token is still good and the device
        # record still exists — an admin flips the status back and the terminal
        # carries on. Clearing the pairing here would turn a two-second fix in
        # the console into a trip to the shop with a pairing code.
        raise UnauthorizedError("This device has been disabled")

    return device


async def get_current_device(
    request: Request,
    x_device_token: str | None = Header(None, alias="X-Device-Token"),
    # Optional, every one of them. A terminal on a build that predates these
    # headers authenticates exactly as before and simply reports nothing, which
    # is what lets this ship ahead of the app.
    x_app_version: str | None = Header(None, alias="X-App-Version"),
    x_app_build: str | None = Header(None, alias="X-App-Build"),
    x_app_platform: str | None = Header(None, alias="X-App-Platform"),
    db: AsyncSession = Depends(get_db),
) -> Device:
    """Resolve a paired device, and only on the register API."""
    _refuse_off_register_host(request)
    return await authenticate_device(
        db,
        x_device_token,
        ReportedBuild.from_headers(x_app_version, x_app_build, x_app_platform),
    )


def _refuse_off_register_host(request: Request) -> None:
    """
    A device token works on the register API only.

    A device token is a long-lived credential sitting on a shop counter, and
    the register has its own application and hostname precisely so that
    credential has one place it works. Honouring it on the public storefront
    host as well would give that boundary away for nothing — the terminal
    never calls there, so refusing costs no real client anything.
    """
    on_pos_app = getattr(request.app.state, "is_pos_app", False)
    if not on_pos_app:
        if settings.POS_REQUIRE_POS_HOST:
            raise UnauthorizedError(
                "Device tokens are only accepted by the register API"
            )
        logger.warning(
            "Device token used against the storefront API — point this terminal "
            "at the register host, then set POS_REQUIRE_POS_HOST=true"
        )


async def get_heartbeat_device(
    request: Request,
    x_device_token: str | None = Header(None, alias="X-Device-Token"),
    x_app_version: str | None = Header(None, alias="X-App-Version"),
    x_app_build: str | None = Header(None, alias="X-App-Build"),
    x_app_platform: str | None = Header(None, alias="X-App-Platform"),
    db: AsyncSession = Depends(get_db),
) -> AsyncIterator[Device]:
    """
    `get_current_device` for the heartbeat, which writes the device row itself.

    The ordinary dependency stamps `last_seen_at` (and the reported build) on a
    session of its own, so the stamp survives a request that rolls back. The
    heartbeat then wrote the same row again on the request session — so every
    stale heartbeat held two of the register app's five pool connections and
    wrote the row twice, the second write superseding the first.

    Here the stamp is left on the in-memory row, where the heartbeat's own
    UPDATE carries it in the request transaction. Only if the handler fails —
    when that transaction will roll back — is the side-session stamp written,
    so "this terminal spoke to us" survives exactly as it did before.
    """
    _refuse_off_register_host(request)
    device = await _resolve_device(db, x_device_token)
    device_id = device.id
    stamp = _note_seen(
        device, ReportedBuild.from_headers(x_app_version, x_app_build, x_app_platform)
    )
    try:
        yield device
    except Exception:
        if stamp is not None:
            # End the failed request's transaction first: its own UPDATE of
            # this row may already hold the row lock, and the side session's
            # write would wait on it for good. `get_db` rolls back regardless;
            # this only does it before the stamp rather than after. (The id was
            # read up front: the rollback expires the row.)
            await db.rollback()
            await _stamp_last_seen(device_id, *stamp)
        raise


# ─── Devices (admin) ──────────────────────────────────────────────────────────


def _shown_to(request: Request, device: Device) -> DeviceResponse:
    """A live pairing code is a credential for a few minutes: shown to a person
    at the console, never handed to an app acting for them."""
    out = DeviceResponse.model_validate(device)
    if out.pairing_code and delegated_actor(request):
        out = out.model_copy(update={"pairing_code": None})
    return out


@router.get("", response_model=list[DeviceResponse])
async def list_devices(
    request: Request,
    branch_id: uuid.UUID | None = None,
    type: str | None = None,
    include_deleted: bool = False,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("admin.devices.manage")),
):
    filters = []
    if branch_id:
        filters.append(Device.branch_id == branch_id)
    if type:
        filters.append(Device.type == type)
    devices = await crud_service.list_all(
        db, Device, include_deleted=include_deleted, filters=filters
    )
    return [_shown_to(request, d) for d in devices]


@router.post("", response_model=DeviceResponse, status_code=status.HTTP_201_CREATED)
async def create_device(
    request: Request,
    data: DeviceCreate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("admin.devices.manage")),
):
    await crud_service.get_or_404(db, Branch, data.branch_id)
    if await crud_service.reference_taken(db, Device, "reference", data.reference):
        raise ConflictError(f"Device reference '{data.reference}' is already in use")
    device = await crud_service.create(db, Device, data)
    await audit_service.log_action(
        db,
        action="CREATE",
        entity_type="device",
        entity_id=str(device.id),
        entity_label=device.name,
        admin=admin,
        changes={"created": data.model_dump(mode="json")},
        request=request,
    )
    return device


@router.get("/{device_id}", response_model=DeviceResponse)
async def get_device(
    request: Request,
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("admin.devices.manage")),
):
    device = await crud_service.get_or_404(db, Device, device_id, include_deleted=True)
    return _shown_to(request, device)


@router.put("/{device_id}", response_model=DeviceResponse)
async def update_device(
    request: Request,
    device_id: uuid.UUID,
    data: DeviceUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("admin.devices.manage")),
):
    device = await crud_service.get_or_404(db, Device, device_id)
    if data.reference and await crud_service.reference_taken(
        db, Device, "reference", data.reference, exclude_id=device_id
    ):
        raise ConflictError(f"Device reference '{data.reference}' is already in use")
    device = await crud_service.update(db, device, data)
    await audit_service.log_action(
        db,
        action="UPDATE",
        entity_type="device",
        entity_id=str(device_id),
        entity_label=device.name,
        admin=admin,
        changes={"data": data.model_dump(mode="json", exclude_unset=True)},
        request=request,
    )
    return _shown_to(request, device)


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(
    request: Request,
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("admin.devices.manage")),
):
    device = await crud_service.get_or_404(db, Device, device_id)
    label = device.name
    # Revoking the token immediately locks the physical terminal out.
    device.token_hash = None
    device.pairing_code = None
    await crud_service.soft_delete(db, device)
    await audit_service.log_action(
        db,
        action="DELETE",
        entity_type="device",
        entity_id=str(device_id),
        entity_label=label,
        admin=admin,
        changes={"deleted_id": str(device_id)},
        request=request,
    )


@router.post("/{device_id}/pairing-code", response_model=DeviceResponse)
async def issue_pairing_code(
    request: Request,
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("admin.devices.manage")),
):
    """
    Mint a short-lived code the iPad types once to claim this device slot.
    Issuing a new code invalidates any existing pairing.
    """
    # The code is redeemed for a device token at the public register host — a
    # credential that outlives any connected app acting for this admin.
    ensure_person(request, "Issuing a device pairing code")
    device = await crud_service.get_or_404(db, Device, device_id)
    device.pairing_code = _generate_pairing_code()
    device.pairing_code_expires_at = utcnow() + PAIRING_CODE_TTL
    device.token_hash = None
    device.status = DeviceStatusEnum.AVAILABLE.value
    await db.flush()
    await db.refresh(device)
    await audit_service.log_action(
        db,
        action="UPDATE",
        entity_type="device",
        entity_id=str(device_id),
        entity_label=device.name,
        admin=admin,
        changes={"pairing_code_issued": True},
        request=request,
    )
    return device


@router.post("/{device_id}/unpair", response_model=DeviceResponse)
async def unpair_device(
    request: Request,
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("admin.devices.manage")),
):
    device = await crud_service.get_or_404(db, Device, device_id)
    device.token_hash = None
    device.pairing_code = None
    device.pairing_code_expires_at = None
    device.status = DeviceStatusEnum.AVAILABLE.value
    await db.flush()
    await db.refresh(device)
    await audit_service.log_action(
        db,
        action="UPDATE",
        entity_type="device",
        entity_id=str(device_id),
        entity_label=device.name,
        admin=admin,
        changes={"unpaired": True},
        request=request,
    )
    return device


# ─── Pairing (called by the terminal, no admin session) ───────────────────────


@router.post("/pair", response_model=DevicePairResponse)
@limiter.limit("10/minute")
async def pair_device(
    request: Request,
    data: DevicePairRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Exchange a one-time pairing code for a long-lived device token.

    The token is returned exactly once; only its digest is stored.

    Hardened (F-POS-30): a dedicated rate limit (the code is 8 chars over a
    32-symbol alphabet, so an un-throttled endpoint is a guessable-code oracle);
    refused off the register host, since a terminal only ever pairs against the
    POS app and the public storefront host has no business minting device tokens
    (this endpoint saw dozens of stray hits a day there); and an audit row, so a
    pairing — the birth of a long-lived counter credential — leaves a trail.
    """
    # Refuse on the storefront host. The register API is the only place a
    # terminal pairs; honouring it on the public host gives that boundary away
    # for a request no real terminal makes.
    if not getattr(request.app.state, "is_pos_app", False):
        raise UnauthorizedError("Device pairing is only accepted by the register API")

    stmt = select(Device).where(
        Device.pairing_code == data.pairing_code.upper().strip(),
        Device.deleted_at.is_(None),
    )
    device = (await db.execute(stmt)).scalar_one_or_none()
    if device is None:
        raise UnauthorizedError("Invalid pairing code")
    if (
        device.pairing_code_expires_at is None
        or device.pairing_code_expires_at < utcnow()
    ):
        raise UnauthorizedError("This pairing code has expired")

    token = secrets.token_urlsafe(32)
    device.token_hash = hash_device_token(token)
    device.pairing_code = None
    device.pairing_code_expires_at = None
    device.status = DeviceStatusEnum.USED.value
    # Through the same sanitiser the headers use, so a pairing body cannot put a
    # platform in the column that the CHECK will not accept, or a version longer
    # than the column holds.
    reported = ReportedBuild.from_headers(
        data.app_version, data.build_number, data.platform
    )
    for field, value in reported.as_updates().items():
        setattr(device, field, value)
    device.os_version = data.os_version
    device.model_identifier = data.model_identifier
    device.last_seen_at = utcnow()
    await db.flush()
    await db.refresh(device)

    # The device is its own actor here — there is no signed-in admin on the pair
    # call. Recorded so the minting of a counter credential is not invisible.
    await audit_service.log_actor_action(
        db,
        action="UPDATE",
        entity_type="device",
        entity_id=str(device.id),
        entity_label=device.name,
        actor_id=device.id,
        actor_email=f"device:{device.reference}",
        changes={"paired": True},
        request=request,
    )

    branch = await crud_service.get_or_404(db, Branch, device.branch_id)
    return DevicePairResponse(
        device=DeviceResponse.model_validate(device),
        device_token=token,
        branch=BranchResponse.model_validate(branch),
        custom_orders_enabled=await custom_order_service.branch_id(db) == branch.id,
    )


@router.post("/heartbeat", response_model=DeviceSessionResponse)
async def device_heartbeat(
    body: DeviceHeartbeatRequest | None = None,
    device: Device = Depends(get_heartbeat_device),
    db: AsyncSession = Depends(get_db),
):
    """
    Terminals ping this so the console can show which are online.

    It doubles as the terminal's cold-start call: it returns the branch too, so
    a paired-but-signed-out terminal can render its own name without a user
    token it does not yet have.

    A local-first register also reports what it is holding: its unsynced and
    parked sales, when the oldest was closed, and the counter mode it runs. The
    body is optional and so is every field in it — an older build sends none
    and nothing about it changes; a field left out leaves its column alone.
    """
    if body is not None:
        reported = body.model_dump(exclude_unset=True)
        if "pending_sales" in reported:
            device.pending_sales = body.pending_sales
        if "parked_sales" in reported:
            device.parked_sales = body.parked_sales
        if "oldest_pending_at" in reported:
            device.oldest_pending_sale_at = body.oldest_pending_at
        if "counter_mode" in reported:
            device.counter_mode = body.counter_mode
        if reported.keys() & {"pending_sales", "parked_sales", "oldest_pending_at"}:
            device.sync_reported_at = utcnow()
    device.last_seen_at = utcnow()
    await db.flush()
    # Every column the response reads is already what was just written — the
    # row was loaded by the auth dependency and `updated_at` is stamped in
    # Python — except a client-sent instant, which Postgres normalises to UTC.
    # Read that one back so the reply is what a fresh read of the row says.
    if body is not None and "oldest_pending_at" in body.model_fields_set:
        await db.refresh(device, ["oldest_pending_sale_at"])
    # Only the branch's own columns are serialised: skip the four relationships
    # `Branch` eager-loads by default (four more round trips per heartbeat).
    branch = await crud_service.get_or_404(
        db, Branch, device.branch_id, options=branch_joined_loads()
    )
    return DeviceSessionResponse(
        device=DeviceResponse.model_validate(device),
        branch=BranchResponse.model_validate(branch),
        custom_orders_enabled=await custom_order_service.branch_id(db) == branch.id,
        busy=busy_mode_service.to_response(await busy_mode_service.status(db, branch)),
    )


# ─── Printers ─────────────────────────────────────────────────────────────────

printers_router = APIRouter()


@printers_router.get("", response_model=list[PrinterResponse])
async def list_printers(
    branch_id: uuid.UUID | None = None,
    device_id: uuid.UUID | None = None,
    role: str | None = None,
    include_deleted: bool = False,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("admin.devices.manage")),
):
    filters = []
    if branch_id:
        filters.append(Printer.branch_id == branch_id)
    if device_id:
        filters.append(Printer.device_id == device_id)
    if role:
        filters.append(Printer.role == role)
    return await crud_service.list_all(
        db, Printer, include_deleted=include_deleted, filters=filters
    )


@printers_router.post(
    "", response_model=PrinterResponse, status_code=status.HTTP_201_CREATED
)
async def create_printer(
    data: PrinterCreate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("admin.devices.manage")),
):
    await crud_service.get_or_404(db, Branch, data.branch_id)
    printer = await crud_service.create(db, Printer, data)
    if printer.is_default:
        await _clear_other_defaults(db, printer)
    return printer


@printers_router.get("/{printer_id}", response_model=PrinterResponse)
async def get_printer(
    printer_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("admin.devices.manage")),
):
    return await crud_service.get_or_404(db, Printer, printer_id, include_deleted=True)


@printers_router.put("/{printer_id}", response_model=PrinterResponse)
async def update_printer(
    printer_id: uuid.UUID,
    data: PrinterUpdate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("admin.devices.manage")),
):
    printer = await crud_service.get_or_404(db, Printer, printer_id)
    printer = await crud_service.update(db, printer, data)
    if printer.is_default:
        await _clear_other_defaults(db, printer)
    return printer


@printers_router.delete("/{printer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_printer(
    printer_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("admin.devices.manage")),
):
    printer = await crud_service.get_or_404(db, Printer, printer_id)
    await crud_service.soft_delete(db, printer)


@printers_router.get("/for-device/me", response_model=list[PrinterResponse])
async def printers_for_current_device(
    device: Device = Depends(get_current_device),
    db: AsyncSession = Depends(get_db),
):
    """
    Printers the calling terminal should use: its own, plus any branch-wide
    printer not bound to a specific device.
    """
    stmt = (
        select(Printer)
        .where(
            Printer.branch_id == device.branch_id,
            Printer.deleted_at.is_(None),
            Printer.is_active.is_(True),
            (Printer.device_id == device.id) | (Printer.device_id.is_(None)),
        )
        .order_by(Printer.is_default.desc(), Printer.name)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _clear_other_defaults(db: AsyncSession, printer: Printer) -> None:
    """One default printer per (branch, role)."""
    stmt = select(Printer).where(
        Printer.branch_id == printer.branch_id,
        Printer.role == printer.role,
        Printer.is_default.is_(True),
        Printer.id != printer.id,
    )
    for other in (await db.execute(stmt)).scalars().all():
        other.is_default = False
    await db.flush()


# ─── Push registration ────────────────────────────────────────────────────────


class PushTokenRegisterRequest(BaseModel):
    """What a register tells us so it can be woken."""

    #: Apple's device token, hex.
    token: str = Field(min_length=32, max_length=200)
    #: The app that owns it — `com.meltingmoments.pos` for the iPad register,
    #: `com.meltingmoments.posmanager` for the phone. It is the APNs topic, and
    #: a push to the wrong one is silently dropped by Apple.
    bundle_id: str = Field(min_length=1, max_length=100)
    #: The counter this device stands on. Until it is set the device receives
    #: nothing — a push is addressed to a kitchen, not to a business.
    branch_id: uuid.UUID | None = None
    device_id: uuid.UUID | None = None
    #: True for a TestFlight or debug build. Sandbox tokens are not valid on the
    #: production APNs host and vice versa, and the failure names nothing useful,
    #: so the app has to tell us which it is.
    is_sandbox: bool = False


class PushTokenResponse(BaseModel):
    id: str
    branch_id: str | None
    bundle_id: str
    is_sandbox: bool
    push_enabled: bool


@router.post("/push-token", response_model=PushTokenResponse)
async def register_push_token(
    data: PushTokenRegisterRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.register.access")),
):
    """
    Register this device for order notifications, or update its registration.

    Called on every launch, so it upserts on the token: a row per launch would
    mean the same iPad buzzing five times for one order.

    Gated on `pos.register.access` and branch membership (F-POS-13): this is a
    register endpoint carrying staff name and phone in its order payloads, and it
    was open to `get_current_active_user` — any active account, a storefront
    customer's included — with a client-chosen `branch_id`, so a customer could
    register (or, below, revoke) a push token for any branch. It now demands the
    register permission and that the caller actually belongs to the branch they
    are wiring the device to.

    `push_enabled` in the response says whether the server can actually send —
    false means no APNs key is configured, and the app should keep polling
    rather than assume silence means no orders.
    """
    # A push token is addressed to a branch (a kitchen), so the caller must be
    # assigned to that branch. Admins pass; a cashier only for their own shops.
    if data.branch_id is not None:
        await assert_branch_access(db, user, data.branch_id)
    row = await push_service.register_token(
        db,
        token=data.token.strip(),
        bundle_id=data.bundle_id.strip(),
        branch_id=data.branch_id,
        device_id=data.device_id,
        user_id=user.id,
        is_sandbox=data.is_sandbox,
    )
    return PushTokenResponse(
        id=str(row.id),
        branch_id=str(row.branch_id) if row.branch_id else None,
        bundle_id=row.bundle_id,
        is_sandbox=row.is_sandbox,
        push_enabled=push_service.is_enabled(),
    )


@router.delete("/push-token/{token}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_push_token(
    token: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.register.access")),
):
    """Stop sending to this device — a sign-out, or notifications turned off.

    Scoped to the owner (F-POS-13): it used to revoke by the path token alone, so
    any active account that knew or guessed a token string could silence any
    branch's register. The caller must now hold `pos.register.access` and be
    assigned to the branch the token belongs to.
    """
    row = (
        (
            await db.execute(
                select(DevicePushToken).where(DevicePushToken.token == token)
            )
        )
        .scalars()
        .first()
    )
    if row is not None and row.revoked_at is None:
        # A token bound to a branch may only be revoked by someone assigned to
        # that branch. An unbound (inert) token has no branch to gate on.
        if row.branch_id is not None:
            await assert_branch_access(db, user, row.branch_id)
        row.revoked_at = utcnow()
        row.revoked_reason = "revoked by device"
