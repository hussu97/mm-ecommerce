from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from .address import Address
    from .admin_passkey import AdminPasskey
    from .cart import Cart
    from .order import Order
    from .role import Role


class User(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "users"
    __table_args__ = (
        # Mirrored by migration 335 and `employee_code_service.CODE_PATTERN`.
        CheckConstraint(
            "employee_code IS NULL OR employee_code ~ '^[a-z]+[0-9]{3}$'",
            name="ck_users_employee_code_format",
        ),
        UniqueConstraint("employee_code", name="uq_users_employee_code"),
    )

    email: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False, index=True
    )
    hashed_password: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: When the password was last changed (reset flow, or a staff password edit).
    #: Every access and reset token carries an `iat`; a token whose `iat` predates
    #: this instant is refused, which is how a password reset or a staff password
    #: change immediately invalidates sessions that stateless access tokens could
    #: otherwise keep alive for their full lifetime, and how a reset token becomes
    #: single-use. NULL means the password has never been changed since this
    #: column existed — the common case, and one no `iat` can predate.
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: ISO country for the canonical E.164 phone. Kept separately so admin and
    #: exports can filter/read the country without parsing a presentation value.
    phone_country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    #: When this number was last proved to belong to whoever typed it, via a
    #: Firebase OTP. NULL means never — which is every account that predates
    #: verification, and every one that has only ever typed a number in.
    #:
    #: A timestamp rather than a flag because the proof ages: the question a
    #: coupon asks is not "was this ever verified" but "was it verified
    #: recently enough to still mean something".
    phone_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_guest: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # ─── Staff / POS identity ─────────────────────────────────────────────────
    # A staff member is a User with is_staff=True. They sign in to the console
    # with email + password and to the POS terminal with a numeric PIN.
    is_staff: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="false"
    )
    display_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    staff_number: Mapped[str | None] = mapped_column(
        String(30), unique=True, nullable=True, index=True
    )
    #: The staff member's personal discount code at the counter — first name
    #: and three digits, lowercase (`adar977`). Unique; generated when the
    #: account is created (`employee_code_service`). It is not a secret the
    #: way the PIN is: it is typed in front of the customer and printed on
    #: nothing, and all it unlocks is the staff discount, capped per month.
    employee_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Hashed with the same password hasher — never store the PIN in clear text.
    pin_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("roles.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    is_driver: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="false"
    )
    # Blocks a customer from placing further orders. Kept as a flag rather than
    # a delete so their history stays intact and the block is reversible.
    is_blacklisted: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="false", index=True
    )
    blacklist_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Relationships
    addresses: Mapped[list[Address]] = relationship(
        "Address", back_populates="user", cascade="all, delete-orphan"
    )
    carts: Mapped[list[Cart]] = relationship("Cart", back_populates="user")
    # Orders now reference users four ways (customer, creator, closer, driver),
    # so the customer relationship has to name its column explicitly.
    orders: Mapped[list[Order]] = relationship(
        "Order", back_populates="user", foreign_keys="Order.user_id"
    )
    admin_passkeys: Mapped[list[AdminPasskey]] = relationship(
        "AdminPasskey", back_populates="user", cascade="all, delete-orphan"
    )
    role: Mapped[Role | None] = relationship("Role", lazy="selectin")

    def can(self, permission: str) -> bool:
        """Permission check for staff. Console admins keep unrestricted access."""
        if self.is_admin:
            return True
        return bool(self.role and self.role.has(permission))

    @property
    def is_superadmin(self) -> bool:
        """Whether this user may see and do everything — the unrestricted
        console-admin flag, or a role flagged super-admin. Serialised on
        `UserResponse` so the admin console can show a super-admin every screen
        without enumerating slugs (F-ADM-7). `role` is `lazy="selectin"`, so
        reading it here never lazy-loads.
        """
        return self.is_admin or bool(self.role and self.role.is_super_admin)

    @property
    def permissions(self) -> list[str]:
        """The explicit permission slugs this user's role grants, or none without
        a role. A super-admin is NOT enumerated here — the console reads
        `is_superadmin` for "everything" — so this is exactly what gates which
        screens a non-super staff member sees.
        """
        return list(self.role.permissions or []) if self.role else []

    @property
    def can_access_console(self) -> bool:
        """Whether this user may sign in to the admin console at all.

        Console entry used to be the all-or-nothing `is_admin` flag, which both
        opened the door and made every permission check moot. It is now a lower
        bar: a super-admin always may, and so may any staff member whose role
        grants at least one permission — the sidebar and the per-page gate
        (F-ADM-7) then restrict them to exactly those screens, so a cashier
        signs in and sees only what their role covers. A customer (no role, no
        permissions) still may not, which is what keeps `/auth/login` — open to
        every active account — from being a console door for shoppers.
        """
        return self.is_superadmin or bool(self.permissions)

    def __repr__(self) -> str:
        return f"<User {self.email}>"
