"""One contact email on the website: the contact page's.

The owner chose it on 2 January 2027. The privacy policy gave a Gmail address,
and a retired UI string (`contact.email_desc`, in neither the seed nor any page)
still sent a third one out inside every page's translations. The privacy page now
prints the contact page's address, as it already does the phone; its stored copy
is changed to match, for the console.

Guarded, per convention 7: each statement matches the address it replaces.

Revision ID: 343_one_contact_email
Revises: 342_sharjah_whatsapp
Create Date: 2027-01-02
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "343_one_contact_email"
down_revision: Union[str, None] = "342_sharjah_whatsapp"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD, _NEW = "meltingmomentscakes@gmail.com", "fatema_f@hotmail.co.uk"


def _privacy(old: str, new: str) -> None:
    conn = op.get_bind()
    for locale in ("en", "ar"):
        conn.execute(
            sa.text(
                "UPDATE cms_pages SET content = jsonb_set(content, "
                "CAST(:path AS text[]), to_jsonb(CAST(:new AS text))), updated_at = now() "
                "WHERE slug = 'privacy' AND content #>> CAST(:path AS text[]) = :old"
            ),
            {"path": [locale, "contact", "email"], "old": old, "new": new},
        )


def upgrade() -> None:
    _privacy(_OLD, _NEW)
    op.execute(
        "DELETE FROM ui_translations WHERE namespace = 'contact' "
        "AND key = 'email_desc' AND value = 'hello@meltingmomentscakes.com'"
    )


def downgrade() -> None:
    # The retired string stays gone: nothing reads it.
    _privacy(_NEW, _OLD)
