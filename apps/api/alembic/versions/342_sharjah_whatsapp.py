"""The website's WhatsApp and phone number is the Sharjah branch's.

The owner confirmed it on 2 January 2027: 050 486 5186, which is also the phone
on the Sharjah branch row. The contact page is the one place the website keeps
its number (`apps/web/lib/business.ts`), so changing it there changes the footer,
the FAQ, the structured data and the `llms*.txt` files with it. The contact
page's search description quotes the number too, and the privacy policy's stored
copy is kept in step for the console, though the page no longer prints it.

Guarded, per convention 7: each write matches the number it replaces, so an edit
made in the console since is left alone.

Revision ID: 342_sharjah_whatsapp
Revises: 341_seo_facts_and_copy
Create Date: 2027-01-02
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "342_sharjah_whatsapp"
down_revision: Union[str, None] = "341_seo_facts_and_copy"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DESCRIPTION = (
    "Message Melting Moments Cakes on WhatsApp {} for custom cakes, dessert boxes "
    "and corporate gifting. Based in Sharjah, delivering across the UAE."
)
_OLD, _NEW = "+971 55 554 3052", "+971 50 486 5186"
_PHONE = (_OLD, _NEW)
_LINK = ("https://wa.me/971555543052", "https://wa.me/971504865186")

#: (page, path, what it says today, what to write).
CHANGES: list[tuple[str, list[str], tuple[str, str]]] = [
    ("contact", ["en", "info", "phone"], _PHONE),
    ("contact", ["ar", "info", "phone"], _PHONE),
    ("contact", ["en", "info", "whatsapp"], _LINK),
    ("contact", ["ar", "info", "whatsapp"], _LINK),
    (
        "contact",
        ["en", "seo", "description"],
        (_DESCRIPTION.format(_OLD), _DESCRIPTION.format(_NEW)),
    ),
    ("privacy", ["en", "contact", "phone"], _PHONE),
    ("privacy", ["ar", "contact", "phone"], _PHONE),
]


def _write(reverse: bool) -> None:
    conn = op.get_bind()
    for slug, path, (old, new) in CHANGES:
        if reverse:
            old, new = new, old
        conn.execute(
            sa.text(
                "UPDATE cms_pages SET content = jsonb_set(content, "
                "CAST(:path AS text[]), to_jsonb(CAST(:new AS text))), updated_at = now() "
                "WHERE slug = :slug AND content #>> CAST(:path AS text[]) = :old"
            ),
            {"slug": slug, "path": path, "old": old, "new": new},
        )


def upgrade() -> None:
    _write(reverse=False)


def downgrade() -> None:
    _write(reverse=True)
