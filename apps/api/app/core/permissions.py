"""
The one home for staff permission checks.

The `_require(user, permission)` helper used to be copy-pasted into five
routers, which made every check an imperative first statement somebody had to
remember to write. One forgotten line already shipped as a hole: `add_item`
gated only its open-price case, so any authenticated active user could add
priced lines to any check whose id they could name (see the comment on
`pos_orders.add_item`). A check that lives in the route decorator's signature
cannot be forgotten the same way — the route either declares what it demands
or visibly declares nothing, and `grep 'require("'` audits the whole surface.

Two forms, one rule:

* `require(permission)` — a dependency factory for the normal case, where the
  permission is known when the route is declared. Use it as the parameter that
  used to be `Depends(get_current_active_user)`; it resolves the same user,
  refuses the same way, and returns the user for handlers that need it.
* `ensure(user, permission)` — the imperative form, for the handful of sites
  where the permission depends on the request body (an open price or charge,
  refund vs payment) and a static dependency cannot express it.
  Each such site carries a comment saying why it stays inline.

And one check that is about *who is at the keyboard*, not what they hold:

* `ensure_person(request, action)` — refuses a request made by an app acting
  for the user (Claude over MCP: an access token carrying an `act` claim) for
  the few things that must stay with a person: setting a password or PIN,
  minting a device pairing code. A connection is revocable and expires; what
  these mint is neither, so trading one for the other would outlive the
  revoke. `tests/unit/test_mcp_catalogue.py` fails if a route that accepts a
  credential field is exposed to MCP without this call.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Depends

from app.core.deps import get_current_active_user
from app.core.exceptions import ForbiddenError
from app.core.security import delegated_actor
from app.models.user import User

__all__ = [
    "SUPERADMIN",
    "assert_no_escalation",
    "ensure",
    "require",
    "require_any",
    "require_superadmin",
]

#: The stamp `require_superadmin` carries in place of a slug. It is not in
#: `ALL_PERMISSIONS`, so no role can be granted it: only `User.is_superadmin`
#: (the console-admin flag, or a role flagged super-admin) passes.
SUPERADMIN = "superadmin"


def ensure(user: User, permission: str, *, message: str | None = None) -> None:
    """Refuse *user* unless they hold *permission*.

    The message defaults to naming the permission, which is what every router's
    copy of `_require` said; *message* exists for the one caller (the till
    spot check) whose wording predates this module and must not change under a
    refactor that promises identical behaviour.
    """
    if not user.can(permission):
        raise ForbiddenError(message or f"You do not have permission to {permission}")


def ensure_person(request: object, action: str) -> None:
    """Refuse *action* when the request comes from an app acting for the user
    (see the module docstring), with a message the app can relay."""
    if delegated_actor(request):
        raise ForbiddenError(
            f"{action} can only be done in the console by a person, not by a "
            "connected app."
        )


def require(
    permission: str, *, message: str | None = None
) -> Callable[..., Awaitable[User]]:
    """A FastAPI dependency that admits only holders of *permission*.

    Returns the resolved user, so it slots in wherever
    `Depends(get_current_active_user)` stood — the handler keeps its `user`
    when it reads one, and names the parameter `_` when it does not.
    """

    async def _check(user: User = Depends(get_current_active_user)) -> User:
        ensure(user, permission, message=message)
        return user

    # Stamped on the closure so a test can assert which permission a route
    # demands without spelling the check out in source-string matching.
    _check.permission = permission  # type: ignore[attr-defined]
    return _check


def require_any(
    *permissions: str, message: str | None = None
) -> Callable[..., Awaitable[User]]:
    """A dependency that admits a holder of *any one* of *permissions*.

    For a read that several roles legitimately reach by different doors — a menu
    group the register renders and a catalogue manager edits, a tax the till
    prices with and a settings manager maintains. Gating it on a single slug
    would lock out one of them; leaving it on bare `get_current_active_user` let
    any signed-in account through, a storefront customer's token included, which
    is the gap this closes. Admins pass regardless (`User.can` short-circuits on
    `is_admin`).
    """
    if not permissions:
        raise ValueError("require_any needs at least one permission")

    async def _check(user: User = Depends(get_current_active_user)) -> User:
        if not any(user.can(p) for p in permissions):
            raise ForbiddenError(
                message or "You do not have permission to " + " or ".join(permissions)
            )
        return user

    # Both stamps: `.permission` keeps the single-slug introspection the route
    # guard and permission tests already rely on working, and `.permissions`
    # carries the full set for anything that wants it.
    _check.permission = permissions[0]  # type: ignore[attr-defined]
    _check.permissions = permissions  # type: ignore[attr-defined]
    return _check


def require_superadmin(*, message: str | None = None) -> Callable[..., Awaitable[User]]:
    """A dependency that admits only a super-admin.

    For data the owner wants kept above every delegable permission — staff
    passports, visas and labour cards, which no role may be granted access to,
    however broad. A slug could be added to some role by anyone holding
    `admin.users.manage`; `is_superadmin` can only be set by an admin
    (`assert_no_escalation`).
    """

    async def _check(user: User = Depends(get_current_active_user)) -> User:
        if not user.is_superadmin:
            raise ForbiddenError(message or "Only a super-admin can do this")
        return user

    # Same stamp `require` leaves, so the route-authenticator guard sees it.
    _check.permission = SUPERADMIN  # type: ignore[attr-defined]
    return _check


def assert_no_escalation(
    actor: User,
    *,
    permissions: list[str] | None = None,
    is_super_admin: bool = False,
) -> None:
    """Refuse to let *actor* hand out authority they do not themselves hold.

    `admin.users.manage` is what lets a shift manager add a cashier without
    being made a console admin. On its own it is also the only permission that
    can mint every other one: write a role holding the lot, or flip
    `is_super_admin`, assign it to yourself, and the grant you were given
    becomes the grant you took. So the role editor is delegable, but only
    downwards — a non-admin composes roles out of the permissions they already
    have, and no others.

    `is_admin` is unrestricted here for the same reason `User.can()`
    short-circuits on it: that is the owner account, and it is what hands out
    `admin.users.manage` in the first place.
    """
    if actor.is_admin:
        return
    if is_super_admin:
        raise ForbiddenError("Only an admin can create a super-admin role")
    beyond = sorted(p for p in (permissions or []) if not actor.can(p))
    if beyond:
        raise ForbiddenError(
            "You cannot grant permissions you do not hold: " + ", ".join(beyond)
        )
