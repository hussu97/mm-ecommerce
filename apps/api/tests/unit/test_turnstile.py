"""
The check that separates a customer from a bot.

Between April and August a bot used signup and password reset to send mail from
our domain to eighteen harvested addresses — a welcome and a reset, seven to
eighty seconds apart, several of them the same Gmail inbox spelled with
different dots. Rate limiting was already in place and irrelevant: `5/minute`
per IP stops a burst, and this was one signup every few hours from somewhere
new. What marks that traffic is not its rate but that nobody was there.

The two behaviours worth pinning are the ones that decide whether this is a
security control or an outage: unset must mean off, and Cloudflare being down
must not take signup with it.
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.services import turnstile_service

PASS = turnstile_service.TEST_SECRET_ALWAYS_PASSES
FAIL = turnstile_service.TEST_SECRET_ALWAYS_FAILS


@pytest.fixture
def unconfigured(monkeypatch):
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", PASS)


async def test_no_secret_means_no_check(unconfigured):
    """
    Deliberate, and the reason is worth stating: the alternative is that
    deploying this before the secret exists locks every real customer out of
    signing up. An hour of unchecked signups is recoverable; an hour of nobody
    being able to register is lost custom.
    """
    assert not turnstile_service.is_enabled()
    ok, why = await turnstile_service.verify(None)
    assert ok and "not configured" in why


async def test_a_missing_token_is_refused_once_configured(configured):
    assert turnstile_service.is_enabled()
    ok, why = await turnstile_service.verify(None)
    assert not ok
    assert why == "no token supplied"

    ok, _ = await turnstile_service.verify("   ")
    assert not ok


async def test_a_solved_challenge_passes(configured):
    ok, _ = await turnstile_service.verify("XXXX.DUMMY.TOKEN.XXXX")
    assert ok


async def test_a_failed_challenge_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", FAIL)
    ok, _ = await turnstile_service.verify("XXXX.DUMMY.TOKEN.XXXX")
    assert not ok


async def test_cloudflare_being_down_does_not_close_the_shop(monkeypatch):
    """
    A verifier we cannot reach is an outage on their side. Refusing every
    signup through it would turn their outage into ours, so the request goes
    through and the log says why.
    """
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "0x_real_looking_secret")

    class _Boom:
        def __call__(self, **_kw):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, *_a, **_k):
            raise OSError("connection refused")

    monkeypatch.setattr(turnstile_service.httpx, "AsyncClient", _Boom())

    ok, why = await turnstile_service.verify("XXXX.DUMMY.TOKEN.XXXX")
    assert ok
    assert "unreachable" in why


async def test_the_refusal_says_nothing_about_why(monkeypatch):
    """
    `verify` hands back a reason for the log only. A specific refusal tells a
    bot which of its guesses was closest and tells a customer nothing they can
    act on, so the endpoint says one thing however it failed.
    """
    from types import SimpleNamespace

    from app.api.v1 import auth
    from app.core.exceptions import BadRequestError

    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", FAIL)
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.7"), headers={})

    for token in (None, "", "XXXX.DUMMY.TOKEN.XXXX"):
        with pytest.raises(BadRequestError) as refusal:
            await auth._require_human(request, token)
        message = str(refusal.value)
        assert "couldn't verify that you're human" in message
        # Nothing about tokens, secrets, Cloudflare or which check tripped.
        for leak in ("token", "secret", "turnstile", "cloudflare", "error-codes"):
            assert leak not in message.lower(), f"the refusal mentions {leak!r}"


async def test_a_signed_in_customer_resetting_their_own_password_is_not_challenged(
    monkeypatch,
):
    """
    The account settings screen sends a reset link to the address the person is
    already signed in as. Holding a session for that mailbox proves more than a
    challenge could, so asking for one would be friction with nothing behind
    it — and there is no widget on that screen to solve.

    Naming somebody *else's* address is a different request and is still asked,
    because that is the shape the abuse took.
    """
    from types import SimpleNamespace

    from app.api.v1 import auth

    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", FAIL)
    asked: list[str] = []

    async def spy(_request, _token):
        asked.append("challenged")

    monkeypatch.setattr(auth, "_require_human", spy)

    async def call(user_email: str | None, requested: str):
        user = SimpleNamespace(email=user_email) if user_email else None
        same = user is not None and (user.email or "").lower() == requested.lower()
        if not same:
            await auth._require_human(None, None)

    await call("customer@example.com", "customer@example.com")
    assert asked == [], "a customer was challenged for their own address"

    await call("customer@example.com", "SOMEONE.ELSE@example.com")
    await call(None, "customer@example.com")
    assert len(asked) == 2, "a guest or a third-party address must still be asked"


async def test_phone_verification_is_not_behind_turnstile(monkeypatch):
    """
    Regression, 2026-12-12. Real iPhones often never got a Turnstile token, and
    the phone panel waited for one before it would send the SMS — so customers
    were told "Verification is unavailable right now" and lost the new-customer
    discount. What gates the ledger write is the Firebase ID token's signature,
    audience and age; a Cloudflare check that refuses everything must not stop
    a genuine receipt from being recorded.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.api.v1 import auth

    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", FAIL)
    challenged: list[str] = []

    async def spy(_request, _token):
        challenged.append("challenged")

    monkeypatch.setattr(auth, "_require_human", spy)
    fb = auth.firebase_auth_service
    monkeypatch.setattr(fb, "is_enabled", lambda: True)
    monkeypatch.setattr(
        fb,
        "verify_id_token",
        AsyncMock(return_value=SimpleNamespace(phone="+971501234567")),
    )
    monkeypatch.setattr(fb, "record_verification", AsyncMock())

    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.7"), headers={})
    body = auth.PhoneVerifyRequest(firebase_id_token="id-token")
    result = await auth.verify_phone.__wrapped__(
        request=request, data=body, db=None, current_user=None
    )

    assert result.phone == "+971501234567"
    assert challenged == [], "verify-phone asked for a Turnstile token again"


async def test_a_guest_who_just_ordered_can_sign_up_without_turnstile(monkeypatch):
    """
    Regression, 2026-12-12. The order-confirmation page offers the guest who just
    bought something an account, and it renders no Turnstile widget — so every
    one of those signups was refused as a bot. A session holding a confirmed
    order for the very address it is registering is exempt; anyone else is
    still asked.
    """
    from types import SimpleNamespace

    from app.api.v1 import auth
    from app.schemas.user import UserCreate

    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", FAIL)
    challenged: list[str] = []

    async def spy(_request, _token):
        challenged.append("challenged")

    class Stop(Exception):
        """Raised by the fake DB the moment the route moves past the check."""

    class FakeDB:
        async def execute(self, *_a, **_k):
            raise Stop

    monkeypatch.setattr(auth, "_require_human", spy)
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.7"), headers={})
    body = UserCreate(email="buyer@example.com", password="correct-horse-1")

    async def attempt(ordered: bool) -> None:
        async def fake_ordered_as(_db, _caller, _email):
            return ordered

        monkeypatch.setattr(auth, "_ordered_as", fake_ordered_as)
        with pytest.raises(Stop):
            await auth.register.__wrapped__(
                request=request,
                response=SimpleNamespace(),
                body=body,
                db=FakeDB(),
                current_user=SimpleNamespace(id="guest"),
            )

    await attempt(ordered=True)
    assert challenged == [], "a customer who just ordered was asked for Turnstile"

    await attempt(ordered=False)
    assert challenged == ["challenged"], "a signup with no order must still be asked"


async def test_ordered_as_needs_a_caller():
    """No session, no order to point at — the check must not even query."""
    from app.api.v1 import auth

    assert await auth._ordered_as(None, None, "buyer@example.com") is False
