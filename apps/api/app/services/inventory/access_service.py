"""Branch authorization boundaries.

Born for the inventory surfaces and now the one branch boundary for every
staff route that takes a branch from the request — the register's tills,
checks, order lists and availability included. A console admin or a
super-admin role is estate-wide; everyone else works at the branches their
`UserBranch` rows name, and a branch id in a request body or query string is
a claim to check, not a fact.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError
from app.models.role import UserBranch
from app.models.user import User

__all__ = ["assert_branch_access", "branch_filter", "branch_ids_for", "is_estate_wide"]


def is_estate_wide(user: User) -> bool:
    return bool(user.is_admin or (user.role and user.role.is_super_admin))


async def assert_branch_access(
    db: AsyncSession, user: User, branch_id: uuid.UUID
) -> None:
    if is_estate_wide(user):
        return
    allowed = await db.scalar(
        select(UserBranch.id).where(
            UserBranch.user_id == user.id,
            UserBranch.branch_id == branch_id,
        )
    )
    if allowed is None:
        raise ForbiddenError("You are not assigned to this branch")


def branch_ids_for(user: User):
    return select(UserBranch.branch_id).where(UserBranch.user_id == user.id)


async def branch_filter(
    db: AsyncSession, user: User, column: Any, branch_id: uuid.UUID | None
) -> Any | None:
    """The WHERE clause for a list a branch id may narrow.

    A named branch must be one of the caller's (403 otherwise) and narrows to
    it; no branch means every branch for an estate-wide caller (`None`, add no
    clause) and the caller's own branches for everyone else.
    """
    if branch_id is not None:
        await assert_branch_access(db, user, branch_id)
        return column == branch_id
    if is_estate_wide(user):
        return None
    return column.in_(branch_ids_for(user))
