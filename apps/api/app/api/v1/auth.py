from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from fastapi import (
    APIRouter,
    Depends,
    Query,
    Request,
    Response,
    status,
)
from jose import JWTError
from pydantic import BaseModel, Field
from slowapi.util import get_remote_address
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.core.config import settings
from app.core.database import AsyncSessionFactory
from app.core.deps import (
    get_current_active_user,
    get_db,
    get_optional_user,
)
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    UnauthorizedError,
)
from app.core.limiter import limiter
from app.core.permissions import require
from app.core.phone import describe_phone, normalise_phone
from app.core.security import (
    create_access_token,
    create_password_reset_token,
    create_refresh_token,
    decode_password_reset_token,
    hash_password,
    verify_password,
)
from app.models import AdminPasskey, User, WebAuthnChallenge
from app.models.order import Order, OrderStatusEnum
from app.models.refresh_token import RefreshToken
from app.schemas.user import (
    GuestSessionRequest,
    LoginRequest,
    PasswordResetConfirm,
    PasswordResetRequest,
    TokenResponse,
    UserCreate,
    UserResponse,
    UserUpdate,
)
from app.services import email_service, firebase_auth_service, turnstile_service
from app.services.orders.order_service import normalise_locale

logger = logging.getLogger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# Cookie helpers
# ---------------------------------------------------------------------------

_ACCESS_COOKIE = "mm_access_token"
_REFRESH_COOKIE = "mm_refresh_token"

SUPERADMIN_EMAIL = "admin@meltingmomentscakes.com"
ADMIN_PASSKEY_EXCLUDED_EMAILS = {SUPERADMIN_EMAIL}
WEBAUTHN_CHALLENGE_TTL_MINUTES = 10
#: Ceremony for a sign-in that starts without an email (the login page's
#: "Sign in with a passkey" button and passkey autofill). Its challenge row has
#: no user and an empty email; verify finds it by the challenge the browser
#: signed, and the account by the credential.
DISCOVERABLE_CEREMONY = "discoverable"

#: Public-key algorithms this RP will accept when a browser creates a passkey.
#: Stated explicitly rather than left to py_webauthn's default, because the set
#: is what decides *which authenticators can register at all* and it must not be
#: allowed to drift silently underneath us. ES256 (-7) covers Apple platform
#: authenticators (Touch ID / Face ID / iCloud Keychain) and most security keys;
#: RS256 (-257) is the one Microsoft Windows Hello needs — its TPM-backed keys
#: are frequently RSA, so an RP that advertises only ES256 fails Windows Hello
#: registration while working fine on Apple. EdDSA (-8) covers the newer FIDO2
#: keys that prefer it. Drop RS256 and Windows Hello quietly stops working; the
#: guard in test_admin_passkey_algorithms.py exists so that can't happen unseen.
WEBAUTHN_SUPPORTED_PUB_KEY_ALGS = [
    COSEAlgorithmIdentifier.ECDSA_SHA_256,
    COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
    COSEAlgorithmIdentifier.EDDSA,
]


def _set_auth_cookies(
    response: Response,
    access_token: str,
    refresh_token: str,
) -> None:
    response.set_cookie(
        key=_ACCESS_COOKIE,
        value=access_token,
        httponly=True,
        samesite=settings.cookie_samesite,
        secure=settings.cookie_secure,
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )
    response.set_cookie(
        key=_REFRESH_COOKIE,
        value=refresh_token,
        httponly=True,
        samesite=settings.cookie_samesite,
        secure=settings.cookie_secure,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60,
        path="/api/v1/auth",
    )


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(key=_ACCESS_COOKIE, path="/")
    response.delete_cookie(key=_REFRESH_COOKIE, path="/api/v1/auth")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _revoke_family(token_family: uuid.UUID) -> None:
    """Revoke every refresh token in a family, on a session of its own.

    Called from the reuse-detection path in `/refresh`, which raises immediately
    afterwards — and `get_db` rolls the request session back on that raise. A
    dedicated committed session (the `webhook_log_service.Recorder` /
    `_stamp_last_seen` shape) is what makes the revocation outlive the 401 that
    triggers it.
    """
    async with AsyncSessionFactory() as session:
        await session.execute(
            update(RefreshToken)
            .where(RefreshToken.token_family == token_family)
            .values(is_revoked=True)
        )
        await session.commit()


async def _make_token_response(
    user: User,
    db: AsyncSession,
    *,
    token_family: uuid.UUID | None = None,
) -> TokenResponse:
    """Mint an access token and a fresh refresh token for *user*.

    A login (``token_family=None``) opens a new rotation family; a rotation in
    ``/refresh`` passes the presented token's family so the whole lineage can be
    tracked and, on replay of a spent token, revoked together.
    """
    token = create_access_token(
        user_id=str(user.id),
        email=user.email,
        is_admin=user.is_admin,
        is_guest=user.is_guest,
    )
    raw_refresh, refresh_hash = create_refresh_token()
    expires_at = datetime.now(timezone.utc) + timedelta(
        days=settings.REFRESH_TOKEN_EXPIRE_DAYS
    )
    rt = RefreshToken(
        id=uuid.uuid4(),
        user_id=user.id,
        token_hash=refresh_hash,
        expires_at=expires_at,
        is_revoked=False,
        token_family=token_family or uuid.uuid4(),
    )
    db.add(rt)
    await db.flush()
    return TokenResponse(
        access_token=token,
        refresh_token=raw_refresh,
        user=UserResponse.model_validate(user),
    )


def _admin_origin() -> str:
    return settings.ADMIN_URL.rstrip("/")


def _admin_rp_id() -> str:
    hostname = urlparse(settings.ADMIN_URL).hostname
    return hostname or "localhost"


def _is_passkey_allowed(user: User) -> bool:
    return (
        bool(user.is_admin)
        and bool(user.is_active)
        and user.email.lower() not in ADMIN_PASSKEY_EXCLUDED_EMAILS
    )


def _options_payload(options: object) -> dict:
    return json.loads(options_to_json(options))


async def _delete_expired_webauthn_challenges(db: AsyncSession) -> None:
    await db.execute(
        delete(WebAuthnChallenge).where(
            WebAuthnChallenge.expires_at < datetime.now(timezone.utc)
        )
    )


async def _store_webauthn_challenge(
    *,
    db: AsyncSession,
    user: User | None,
    email: str,
    challenge: bytes,
    ceremony: str,
) -> None:
    await _delete_expired_webauthn_challenges(db)
    # A usernameless challenge has no email to scope "the latest one" by, and
    # two browsers may hold one each at once, so none is superseded here: each
    # is found by its own value and expires on the TTL.
    if ceremony != DISCOVERABLE_CEREMONY:
        await db.execute(
            delete(WebAuthnChallenge).where(
                WebAuthnChallenge.email == email.lower(),
                WebAuthnChallenge.ceremony == ceremony,
            )
        )
    db.add(
        WebAuthnChallenge(
            id=uuid.uuid4(),
            user_id=user.id if user else None,
            email=email.lower(),
            challenge=bytes_to_base64url(challenge),
            ceremony=ceremony,
            expires_at=datetime.now(timezone.utc)
            + timedelta(minutes=WEBAUTHN_CHALLENGE_TTL_MINUTES),
        )
    )
    await db.flush()


async def _get_webauthn_challenge(
    *,
    db: AsyncSession,
    email: str,
    ceremony: str,
    user_id: uuid.UUID | None = None,
) -> WebAuthnChallenge:
    stmt = (
        select(WebAuthnChallenge)
        .where(
            WebAuthnChallenge.email == email.lower(),
            WebAuthnChallenge.ceremony == ceremony,
            WebAuthnChallenge.expires_at >= datetime.now(timezone.utc),
        )
        .order_by(WebAuthnChallenge.created_at.desc())
        .limit(1)
    )
    if user_id is not None:
        stmt = stmt.where(WebAuthnChallenge.user_id == user_id)
    result = await db.execute(stmt)
    challenge = result.scalar_one_or_none()
    if not challenge:
        raise BadRequestError("Passkey challenge has expired. Please try again.")
    return challenge


def _signed_challenge(credential: dict) -> str:
    """The challenge the authenticator signed, read from `clientDataJSON`."""
    try:
        client_data = json.loads(
            base64url_to_bytes(credential["response"]["clientDataJSON"])
        )
        value = client_data["challenge"]
    except (KeyError, TypeError, ValueError) as exc:
        raise BadRequestError("Invalid passkey response") from exc
    if not isinstance(value, str) or not value:
        raise BadRequestError("Invalid passkey response")
    return value


async def _get_discoverable_challenge(
    *, db: AsyncSession, credential: dict
) -> WebAuthnChallenge:
    """
    Find the usernameless challenge this response answers.

    There is no email to key it by, so it is looked up by the value the browser
    says it signed. That is only a lookup: `verify_authentication_response` then
    checks the signature covers exactly that challenge, so a forged
    `clientDataJSON` finds a row and still fails.
    """
    result = await db.execute(
        select(WebAuthnChallenge)
        .where(
            WebAuthnChallenge.ceremony == DISCOVERABLE_CEREMONY,
            WebAuthnChallenge.challenge == _signed_challenge(credential),
            WebAuthnChallenge.expires_at >= datetime.now(timezone.utc),
        )
        .limit(1)
    )
    challenge = result.scalar_one_or_none()
    if not challenge:
        raise BadRequestError("Passkey challenge has expired. Please try again.")
    return challenge


def _user_handle_matches(credential: dict, user: User) -> bool:
    """
    A discoverable credential returns the user handle it was registered with
    (`user.id.bytes`, see registration). When present it must name the same
    account the credential id does; absent is allowed, as the spec permits.
    """
    response = credential.get("response")
    handle = response.get("userHandle") if isinstance(response, dict) else None
    if not handle:
        return True
    try:
        return base64url_to_bytes(handle) == user.id.bytes
    except (TypeError, ValueError):
        return False


class AdminLoginOptionsRequest(BaseModel):
    email: str


class AdminLoginOptionsResponse(BaseModel):
    email: str
    is_admin: bool
    has_passkey: bool
    password_enabled: bool
    passkey_allowed: bool
    is_superadmin: bool
    #: Whether this account may enter the console at all. No longer the same as
    #: `is_admin`: a staff member whose role grants any permission may sign in and
    #: is then restricted to those screens (F-ADM-7). The login form gates the
    #: password step on this, not on `is_admin`, so a limited-role cashier can get
    #: past the email step while a shopper still cannot.
    can_access_console: bool


class PasskeyRegistrationOptionsResponse(BaseModel):
    options: dict


class PasskeyRegistrationVerifyRequest(BaseModel):
    credential: dict
    name: str | None = Field(default=None, max_length=100)


class AdminPasskeyResponse(BaseModel):
    id: str
    name: str | None
    created_at: str
    last_used_at: str | None


class PasskeyLoginOptionsRequest(BaseModel):
    #: Omit for a usernameless sign-in: the browser offers every discoverable
    #: passkey it holds for this site and the credential names the account.
    email: str | None = None


class PasskeyLoginOptionsResponse(BaseModel):
    options: dict


class PasskeyLoginVerifyRequest(BaseModel):
    #: Omit when the options were requested without an email.
    email: str | None = None
    credential: dict


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


async def _require_human(request: Request, token: str | None) -> None:
    """
    Refuse a form nobody filled in.

    Applied to the two endpoints that make us send mail to an address the
    caller chose, which is what made them worth abusing. The refusal says
    nothing about which check failed: a bot learns from a specific error and a
    customer cannot act on one either.
    """
    ok, reason = await turnstile_service.verify(
        token, remote_ip=get_remote_address(request)
    )
    if ok:
        return
    logger.warning(
        "Turnstile refused a request from %s: %s", get_remote_address(request), reason
    )
    raise BadRequestError(
        "We couldn't verify that you're human. Please refresh the page and try again."
    )


#: An order in one of these states was really placed — paid online, or
#: confirmed for cash on delivery — and has not been undone.
_PLACED_ORDER_STATUSES = (
    OrderStatusEnum.CONFIRMED,
    OrderStatusEnum.ARRIVED_AT_POS,
    OrderStatusEnum.PACKED,
    OrderStatusEnum.OUT_FOR_DELIVERY,
    OrderStatusEnum.DELIVERED,
)


async def _ordered_as(db: AsyncSession, caller: User | None, email: str) -> bool:
    """
    Whether this session has just placed a real order under this email.

    The order-confirmation page offers to turn the guest who just bought
    something into an account, and it has no Turnstile widget — so with the
    check switched on, every one of those signups was refused as a bot ("no
    token supplied", 2026-12-11 and -12). A session holding a confirmed order
    for the address it is signing up has proved more than a bot check can: the
    abuse Turnstile is here for was harvested addresses, one signup each, and
    nobody harvests an address by buying a cake for it.
    """
    if caller is None:
        return False
    found = await db.execute(
        select(Order.id)
        .where(
            Order.user_id == caller.id,
            func.lower(Order.email) == email.lower(),
            Order.status.in_(_PLACED_ORDER_STATUSES),
        )
        .limit(1)
    )
    return found.scalar_one_or_none() is not None


@router.post(
    "/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new user account",
)
@limiter.limit("5/minute")
async def register(
    request: Request,
    response: Response,
    body: UserCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> TokenResponse:
    if not await _ordered_as(db, current_user, body.email):
        await _require_human(request, body.turnstile_token)

    result = await db.execute(select(User).where(User.email == body.email.lower()))
    if result.scalar_one_or_none():
        raise ConflictError("An account with this email already exists")

    phone = describe_phone(body.phone)
    user = User(
        id=uuid.uuid4(),
        email=body.email.lower(),
        hashed_password=hash_password(body.password),
        phone=phone.e164 or body.phone,
        phone_country=phone.country,
        is_active=True,
        is_admin=False,
        is_guest=False,
    )
    db.add(user)
    await db.flush()
    await db.refresh(user)

    # Awaited inline, per the policy in `email_service`'s module docstring:
    # a BackgroundTask runs after the response, and on serverless the process
    # can be frozen the moment the response goes out — the welcome email was
    # this route's silent-drop candidate. The funnel never raises and pushes
    # the network call to a thread, so this costs one Resend round-trip and
    # cannot fail the registration.
    await email_service.send_welcome(user.email, normalise_locale(body.locale))
    token_resp = await _make_token_response(user, db)
    _set_auth_cookies(response, token_resp.access_token, token_resp.refresh_token)
    return token_resp


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Login with email and password",
)
@limiter.limit("5/minute")
async def login(
    request: Request,
    response: Response,
    body: LoginRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    result = await db.execute(select(User).where(User.email == body.email.lower()))
    user = result.scalar_one_or_none()

    if (
        not user
        or not user.hashed_password
        # bcrypt is ~0.3s of CPU: off the event loop so a sign-in does not
        # stall every other request on the single worker.
        or not await asyncio.to_thread(
            verify_password, body.password, user.hashed_password
        )
    ):
        raise UnauthorizedError("Invalid email or password")
    if not user.is_active:
        raise ForbiddenError("Account is inactive")
    # If user was a guest before, upgrade them on login
    if user.is_guest:
        user.is_guest = False

    token_resp = await _make_token_response(user, db)
    _set_auth_cookies(response, token_resp.access_token, token_resp.refresh_token)
    return token_resp


@router.post(
    "/admin/login-options",
    response_model=AdminLoginOptionsResponse,
    summary="Resolve admin login options for an email",
)
@limiter.limit("10/minute")
async def admin_login_options(
    request: Request,
    body: AdminLoginOptionsRequest,
    db: AsyncSession = Depends(get_db),
) -> AdminLoginOptionsResponse:
    email = body.email.lower()
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()

    # The gate is now console access, not full-admin: a limited-role cashier is
    # let through to the password step and restricted by the sidebar afterwards.
    # The blank payload for everyone else stays byte-identical to the admin-only
    # one it replaced, so this still leaks nothing about which emails exist.
    if not user or not user.is_active or not user.can_access_console:
        return AdminLoginOptionsResponse(
            email=email,
            is_admin=False,
            has_passkey=False,
            password_enabled=False,
            passkey_allowed=False,
            is_superadmin=False,
            can_access_console=False,
        )

    is_superadmin = email == SUPERADMIN_EMAIL
    # Passkeys remain an admin-only enrolment (`_is_passkey_allowed` is gated on
    # `is_admin`), so a limited-role console user signs in with a password.
    passkey_allowed = _is_passkey_allowed(user)
    passkey_count = 0
    if passkey_allowed:
        passkey_count = (
            await db.execute(
                select(func.count(AdminPasskey.id)).where(
                    AdminPasskey.user_id == user.id
                )
            )
        ).scalar_one()

    return AdminLoginOptionsResponse(
        email=email,
        is_admin=user.is_admin,
        has_passkey=passkey_count > 0,
        password_enabled=bool(user.hashed_password),
        passkey_allowed=passkey_allowed,
        is_superadmin=is_superadmin,
        can_access_console=True,
    )


@router.post(
    "/admin/passkeys/register/options",
    response_model=PasskeyRegistrationOptionsResponse,
    summary="Create passkey registration options for the current admin",
)
async def passkey_registration_options(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require("admin.users.manage")),
) -> PasskeyRegistrationOptionsResponse:
    if not _is_passkey_allowed(current_user):
        raise ForbiddenError("Passkeys are not available for this admin account")

    existing = (
        (
            await db.execute(
                select(AdminPasskey).where(AdminPasskey.user_id == current_user.id)
            )
        )
        .scalars()
        .all()
    )
    options = generate_registration_options(
        rp_id=_admin_rp_id(),
        rp_name="Melting Moments Admin",
        user_id=current_user.id.bytes,
        user_name=current_user.email,
        user_display_name=current_user.email,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
        supported_pub_key_algs=WEBAUTHN_SUPPORTED_PUB_KEY_ALGS,
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(passkey.credential_id))
            for passkey in existing
        ],
    )
    await _store_webauthn_challenge(
        db=db,
        user=current_user,
        email=current_user.email,
        challenge=options.challenge,
        ceremony="registration",
    )
    return PasskeyRegistrationOptionsResponse(options=_options_payload(options))


@router.post(
    "/admin/passkeys/register/verify",
    response_model=AdminPasskeyResponse,
    summary="Verify and store a new passkey for the current admin",
)
async def passkey_registration_verify(
    body: PasskeyRegistrationVerifyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require("admin.users.manage")),
) -> AdminPasskeyResponse:
    if not _is_passkey_allowed(current_user):
        raise ForbiddenError("Passkeys are not available for this admin account")

    challenge = await _get_webauthn_challenge(
        db=db,
        email=current_user.email,
        ceremony="registration",
        user_id=current_user.id,
    )
    try:
        verified = verify_registration_response(
            credential=body.credential,
            expected_challenge=base64url_to_bytes(challenge.challenge),
            expected_rp_id=_admin_rp_id(),
            expected_origin=_admin_origin(),
            require_user_verification=False,
        )
    except Exception as exc:
        raise BadRequestError("Passkey registration failed. Please try again.") from exc

    credential_id = bytes_to_base64url(verified.credential_id)
    existing = await db.execute(
        select(AdminPasskey).where(AdminPasskey.credential_id == credential_id)
    )
    if existing.scalar_one_or_none():
        raise ConflictError("This passkey is already registered")

    response_payload = body.credential.get("response", {})
    transports = response_payload.get("transports")
    passkey = AdminPasskey(
        id=uuid.uuid4(),
        user_id=current_user.id,
        credential_id=credential_id,
        public_key=bytes_to_base64url(verified.credential_public_key),
        sign_count=verified.sign_count,
        name=body.name or "Admin passkey",
        transports=transports if isinstance(transports, list) else None,
    )
    db.add(passkey)
    await db.delete(challenge)
    await db.flush()
    await db.refresh(passkey)

    return AdminPasskeyResponse(
        id=str(passkey.id),
        name=passkey.name,
        created_at=passkey.created_at.isoformat(),
        last_used_at=None,
    )


@router.get(
    "/admin/passkeys",
    response_model=list[AdminPasskeyResponse],
    summary="List passkeys for the current admin",
)
async def list_admin_passkeys(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require("admin.users.manage")),
) -> list[AdminPasskeyResponse]:
    if not _is_passkey_allowed(current_user):
        return []

    passkeys = (
        (
            await db.execute(
                select(AdminPasskey)
                .where(AdminPasskey.user_id == current_user.id)
                .order_by(AdminPasskey.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        AdminPasskeyResponse(
            id=str(passkey.id),
            name=passkey.name,
            created_at=passkey.created_at.isoformat(),
            last_used_at=passkey.last_used_at.isoformat()
            if passkey.last_used_at
            else None,
        )
        for passkey in passkeys
    ]


@router.delete(
    "/admin/passkeys/{passkey_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete one passkey for the current admin",
)
async def delete_admin_passkey(
    passkey_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require("admin.users.manage")),
) -> None:
    result = await db.execute(
        select(AdminPasskey).where(
            AdminPasskey.id == passkey_id,
            AdminPasskey.user_id == current_user.id,
        )
    )
    passkey = result.scalar_one_or_none()
    if passkey:
        await db.delete(passkey)
        await db.flush()


@router.post(
    "/admin/passkeys/login/options",
    response_model=PasskeyLoginOptionsResponse,
    summary="Create passkey login options, for an admin email or usernameless",
)
@limiter.limit("10/minute")
async def passkey_login_options(
    request: Request,
    body: PasskeyLoginOptionsRequest,
    db: AsyncSession = Depends(get_db),
) -> PasskeyLoginOptionsResponse:
    """
    Start a passkey sign-in.

    With an email, the browser is told which credentials belong to that account.
    Without one, `allowCredentials` is empty and the browser offers whichever
    discoverable passkeys it holds for this site: the login page's first step,
    before anybody has typed anything. That path looks up no account, so it
    tells a caller nothing about which emails exist.
    """
    if not body.email:
        options = generate_authentication_options(
            rp_id=_admin_rp_id(),
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        await _store_webauthn_challenge(
            db=db,
            user=None,
            email="",
            challenge=options.challenge,
            ceremony=DISCOVERABLE_CEREMONY,
        )
        return PasskeyLoginOptionsResponse(options=_options_payload(options))

    email = body.email.lower()
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if not user or not _is_passkey_allowed(user):
        raise UnauthorizedError("Passkey login is not available for this account")

    passkeys = (
        (await db.execute(select(AdminPasskey).where(AdminPasskey.user_id == user.id)))
        .scalars()
        .all()
    )
    if not passkeys:
        raise BadRequestError("No passkeys are registered for this account")

    options = generate_authentication_options(
        rp_id=_admin_rp_id(),
        allow_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(passkey.credential_id))
            for passkey in passkeys
        ],
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    await _store_webauthn_challenge(
        db=db,
        user=user,
        email=email,
        challenge=options.challenge,
        ceremony="authentication",
    )
    return PasskeyLoginOptionsResponse(options=_options_payload(options))


@router.post(
    "/admin/passkeys/login/verify",
    response_model=TokenResponse,
    summary="Verify a passkey login response and create an admin session",
)
@limiter.limit("10/minute")
async def passkey_login_verify(
    request: Request,
    response: Response,
    body: PasskeyLoginVerifyRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    credential_id = body.credential.get("id")
    if not isinstance(credential_id, str):
        raise BadRequestError("Invalid passkey response")

    if body.email:
        email = body.email.lower()
        user_result = await db.execute(select(User).where(User.email == email))
        user = user_result.scalar_one_or_none()
        if not user or not _is_passkey_allowed(user):
            raise UnauthorizedError("Passkey login is not available for this account")

        passkey_result = await db.execute(
            select(AdminPasskey).where(
                AdminPasskey.user_id == user.id,
                AdminPasskey.credential_id == credential_id,
            )
        )
        passkey = passkey_result.scalar_one_or_none()
        if not passkey:
            raise UnauthorizedError("Passkey not recognized")

        challenge = await _get_webauthn_challenge(
            db=db,
            email=email,
            ceremony="authentication",
            user_id=user.id,
        )
    else:
        # Usernameless: the credential id (unique across all accounts) names the
        # account. Nothing here is trusted until the signature verifies below.
        passkey = (
            await db.execute(
                select(AdminPasskey).where(AdminPasskey.credential_id == credential_id)
            )
        ).scalar_one_or_none()
        if not passkey:
            raise UnauthorizedError(
                "This passkey isn't registered to an admin account. "
                "Sign in with your email instead."
            )
        user = await db.get(User, passkey.user_id)
        if not user or not _is_passkey_allowed(user):
            raise UnauthorizedError("Passkey login is not available for this account")
        if not _user_handle_matches(body.credential, user):
            raise UnauthorizedError("Passkey not recognized")
        challenge = await _get_discoverable_challenge(db=db, credential=body.credential)
    try:
        verified = verify_authentication_response(
            credential=body.credential,
            expected_challenge=base64url_to_bytes(challenge.challenge),
            expected_rp_id=_admin_rp_id(),
            expected_origin=_admin_origin(),
            credential_public_key=base64url_to_bytes(passkey.public_key),
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=False,
        )
    except Exception as exc:
        raise UnauthorizedError("Passkey login failed") from exc

    passkey.sign_count = verified.new_sign_count
    passkey.last_used_at = datetime.now(timezone.utc)
    await db.delete(challenge)
    token_resp = await _make_token_response(user, db)
    _set_auth_cookies(response, token_resp.access_token, token_resp.refresh_token)
    return token_resp


class PhoneVerifyRequest(BaseModel):
    #: The Firebase ID token the browser holds after the OTP — a signed JWT
    #: with a phone claim, hence the generous ceiling.
    firebase_id_token: str = Field(min_length=1, max_length=4096)
    #: Accepted and ignored. Storefront builds before 2026-12-12 still send it;
    #: nothing reads it — see `verify_phone` for why the check was dropped.
    turnstile_token: str | None = Field(None, max_length=2048)


class PhoneVerifyResponse(BaseModel):
    #: The number Firebase says was proved, E.164. Echoed back so the checkout
    #: stores the string the order and the coupon check will compare on, rather
    #: than whatever was typed into the field.
    phone: str
    verified: bool = True


@router.post(
    "/verify-phone",
    response_model=PhoneVerifyResponse,
    summary="Record a completed phone verification",
)
@limiter.limit("10/minute")
async def verify_phone(
    request: Request,
    data: PhoneVerifyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    """
    Record that somebody proved they hold a phone number.

    Firebase sent the code and checked it; what is verified here is the receipt.
    See `firebase_auth_service` for why that needs no secret of ours.

    Open to guests, because a guest is who it is for. Rate limited, because
    every call is a signature check against a cached key.

    **Not behind Turnstile, deliberately.** It was until 2026-12-12, and on
    real iPhones Cloudflare often never produced a token — the signup form
    logged "no token supplied" from customers who got in on a retry, and the
    phone panel, which waited for the token before sending, told every one of
    them "Verification is unavailable right now". A bot check here guards
    nothing: the only thing that gets a row written is an ID token Google
    signed for our project after its own reCAPTCHA *and* a real SMS code, and a
    forged or replayed one fails the signature, audience and `auth_time`
    checks below whatever else it carries.
    """

    if not firebase_auth_service.is_enabled():
        # Configuration, not the caller's fault — but it must not read as
        # success, or the caller ends up holding an unverified number it
        # believes is verified.
        raise BadRequestError("Phone verification is unavailable right now")

    try:
        proof = await firebase_auth_service.verify_id_token(data.firebase_id_token)
    except firebase_auth_service.VerificationError as exc:
        # The reason goes to the log. Telling a caller which check failed tells
        # them which part of a forged token to fix next.
        logger.warning("Phone verification refused: %s", exc)
        raise BadRequestError("That verification could not be confirmed")

    await firebase_auth_service.record_verification(
        db, proof, user_id=current_user.id if current_user else None
    )
    return PhoneVerifyResponse(phone=proof.phone)


class PhoneVerifiedResponse(BaseModel):
    phone: str
    verified: bool


@router.get(
    "/phone-verified",
    response_model=PhoneVerifiedResponse,
    summary="Whether this number has already been proved",
)
@limiter.limit("60/minute")
async def phone_already_verified(
    request: Request,
    phone: str = Query(max_length=30),
    db: AsyncSession = Depends(get_db),
):
    """
    Has this number been proved recently enough to still count?

    A proof belongs to the **number**, not to the address it was first entered
    on. Somebody who verified their mobile saving a home address and then adds a
    work one is the same person with the same handset, and asking them to sit
    through a second SMS is a step that proves nothing new. The ledger has always
    known this — `is_phone_verified` looks the number up and never looked at an
    address — but nothing asked it, so the form re-offered the button every time.

    Public, because the guest saving an address is exactly who it is for, and
    because it discloses nothing: you have to already know the number to ask,
    and the answer is one bit about a number you typed.

    Normalised on the way in, so `0501234567` finds the row Firebase wrote as
    `+971501234567`.
    """
    return PhoneVerifiedResponse(
        phone=normalise_phone(phone) or phone,
        verified=await firebase_auth_service.is_phone_verified(db, phone),
    )


@router.post(
    "/guest",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a guest session",
)
async def create_guest_session(
    response: Response,
    body: GuestSessionRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    email = body.email or f"guest-{uuid.uuid4().hex[:8]}@guest.local"

    guest = User(
        id=uuid.uuid4(),
        email=email.lower(),
        hashed_password=None,
        is_active=True,
        is_admin=False,
        is_guest=True,
    )
    db.add(guest)
    await db.flush()
    await db.refresh(guest)

    token_resp = await _make_token_response(guest, db)
    _set_auth_cookies(response, token_resp.access_token, token_resp.refresh_token)
    return token_resp


@router.get(
    "/me",
    response_model=UserResponse,
    summary="Get current user profile",
)
async def get_me(
    current_user: User = Depends(get_current_active_user),
) -> UserResponse:
    return UserResponse.model_validate(current_user)


@router.put(
    "/me",
    response_model=UserResponse,
    summary="Update current user profile",
)
async def update_me(
    body: UserUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    if body.phone is not None:
        phone = describe_phone(body.phone)
        current_user.phone = phone.e164 or body.phone
        current_user.phone_country = phone.country

    await db.flush()
    await db.refresh(current_user)
    return UserResponse.model_validate(current_user)


@router.post(
    "/forgot-password",
    status_code=status.HTTP_200_OK,
    summary="Request a password reset email",
)
@limiter.limit("5/minute")
async def forgot_password(
    request: Request,
    body: PasswordResetRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> dict:
    # A signed-in customer asking for a link to their own address has already
    # proved more than a challenge could: they hold a session for the mailbox
    # in question. The account settings screen does exactly this, and putting a
    # widget there would be friction with nothing behind it. Anyone else — a
    # guest, or a signed-in account naming somebody else's address — is asked.
    same_person = (
        current_user is not None
        and (current_user.email or "").lower() == body.email.lower()
    )
    if not same_person:
        await _require_human(request, body.turnstile_token)

    result = await db.execute(select(User).where(User.email == body.email.lower()))
    user = result.scalar_one_or_none()

    # Always return 200 to avoid email enumeration
    if user and not user.is_guest:
        reset_token = create_password_reset_token(str(user.id), user.email)
        # Awaited inline — see `email_service`'s module docstring. This is the
        # one email whose silent loss is indistinguishable from the enumeration
        # 200 below: the user sees the same "check your inbox" either way, so a
        # dropped BackgroundTask here was undiagnosable by design. The funnel
        # never raises. Known trade: the existing-account branch now carries a
        # Resend round-trip the unknown-address branch does not, a timing tell
        # this endpoint accepts — the 5/minute limit above throttles anyone
        # trying to read it at scale, and a lost reset email locks a real
        # customer out today.
        await email_service.send_password_reset(
            user.email,
            reset_token,
            normalise_locale(body.locale),
        )

    return {"message": "If this email exists, a password reset link has been sent"}


@router.post(
    "/reset-password",
    status_code=status.HTTP_200_OK,
    summary="Reset password using a reset token",
)
async def reset_password(
    body: PasswordResetConfirm,
    db: AsyncSession = Depends(get_db),
) -> dict:
    try:
        payload = decode_password_reset_token(body.token)
        user_id = uuid.UUID(payload["sub"])
    except (JWTError, KeyError, ValueError):
        raise BadRequestError("Invalid or expired reset token")

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise BadRequestError("Invalid reset token")

    # Single use. A reset token is valid until its `exp`, so without this the
    # same token could reset the password repeatedly inside that window. Once a
    # reset lands it stamps `password_changed_at` to now; a token issued at or
    # before that instant is spent. This also invalidates any *other* reset token
    # (or session) minted before this change.
    now = datetime.now(timezone.utc)
    iat = payload.get("iat")
    issued_at = (
        datetime.fromtimestamp(int(iat), tz=timezone.utc) if iat is not None else None
    )
    if (
        user.password_changed_at is not None
        and issued_at is not None
        and issued_at <= user.password_changed_at
    ):
        raise BadRequestError("Invalid or expired reset token")

    user.hashed_password = hash_password(body.new_password)
    # Ends every session that predates the change: stamps the cut-off the access
    # tokens are checked against, and revokes every refresh token outright so a
    # stolen session cannot be rotated forward past the reset.
    user.password_changed_at = now
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id)
        .values(is_revoked=True)
    )
    await db.flush()

    return {"message": "Password updated successfully"}


# ---------------------------------------------------------------------------
# Refresh token rotation
# ---------------------------------------------------------------------------


class RefreshRequest(BaseModel):
    refresh_token: str | None = None


@router.post(
    "/refresh",
    response_model=TokenResponse,
    summary="Rotate refresh token and issue a new access token",
)
async def refresh_token(
    request: Request,
    response: Response,
    body: RefreshRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    raw = body.refresh_token or request.cookies.get(_REFRESH_COOKIE)
    if not raw:
        raise UnauthorizedError("Invalid or expired refresh token")

    token_hash = hashlib.sha256(raw.encode()).hexdigest()

    result = await db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == token_hash)
    )
    rt = result.scalar_one_or_none()

    if not rt:
        raise UnauthorizedError("Invalid or expired refresh token")

    if rt.is_revoked:
        # Reuse detection. A refresh token is single-use: rotation revokes it the
        # instant it is spent. Seeing a revoked one presented again is the
        # signature of a stolen token being replayed — the legitimate client and
        # the thief cannot both hold a *live* token in the same family, so one of
        # them is using a spent one. We cannot tell which, so we end the whole
        # family: every session descended from that original login is revoked,
        # forcing a fresh sign-in that the thief cannot complete.
        #
        # On its own committed session, because this request is about to 401 and
        # `get_db` rolls the request session back on the raise — the revocation
        # is exactly the side-write that must survive that rollback (CLAUDE.md
        # rule 2), or the replay would revoke nothing.
        if rt.token_family is not None:
            await _revoke_family(rt.token_family)
        raise UnauthorizedError("Invalid or expired refresh token")

    if rt.expires_at < datetime.now(timezone.utc):
        raise UnauthorizedError("Invalid or expired refresh token")

    # Rotation: revoke the presented token and mint its successor in the same
    # family, so a later replay of this now-spent token trips the branch above.
    rt.is_revoked = True

    user_result = await db.execute(select(User).where(User.id == rt.user_id))
    user = user_result.scalar_one_or_none()
    if not user or not user.is_active:
        raise UnauthorizedError("User not found or inactive")

    token_resp = await _make_token_response(user, db, token_family=rt.token_family)
    _set_auth_cookies(response, token_resp.access_token, token_resp.refresh_token)
    return token_resp


# ---------------------------------------------------------------------------
# Logout
# ---------------------------------------------------------------------------


class LogoutRequest(BaseModel):
    refresh_token: str | None = None


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke refresh token (logout)",
)
async def logout(
    request: Request,
    response: Response,
    body: LogoutRequest,
    db: AsyncSession = Depends(get_db),
) -> None:
    raw = body.refresh_token or request.cookies.get(_REFRESH_COOKIE)
    if raw:
        token_hash = hashlib.sha256(raw.encode()).hexdigest()
        result = await db.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
        rt = result.scalar_one_or_none()
        if rt and not rt.is_revoked:
            rt.is_revoked = True
            await db.flush()
    _clear_auth_cookies(response)


# ---------------------------------------------------------------------------
# Guest cleanup (admin only)
# ---------------------------------------------------------------------------


@router.delete(
    "/guests/cleanup",
    status_code=status.HTTP_200_OK,
    summary="Delete old guest users with no cart (admin only)",
)
async def cleanup_guests(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require("admin.users.manage")),
) -> dict:
    from app.models.cart import Cart

    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    cart_user_subq = (
        select(Cart.user_id).where(Cart.user_id.isnot(None)).scalar_subquery()
    )

    stmt = (
        delete(User)
        .where(
            User.is_guest == True,  # noqa: E712
            User.created_at < cutoff,
            User.id.not_in(cart_user_subq),
        )
        .returning(User.id)
        .execution_options(synchronize_session=False)
    )
    result = await db.execute(stmt)
    deleted_ids = result.scalars().all()
    await db.flush()
    return {"deleted": len(deleted_ids)}
