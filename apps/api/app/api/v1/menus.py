"""The live branch menu PDFs, served from our own domain.

`catalog.menu_pdf.publish` keeps every branch's menu at
``gs://<GCS_IMAGE_BUCKET>/menus/<branch>-menu-<lang>.pdf``. Printed QR codes
used to point straight at that object's ``storage.googleapis.com`` URL, which
ties every printed sticker to the bucket being public-read. This route is the
address they should carry instead — the storefront's ``/menu/<branch>.pdf``
reaches it — and it reads the object with the server's own credentials, so the
bucket can be locked down without breaking a single printed code.

Unauthenticated on purpose: it is the shop's menu, the same thing taped to the
counter. Only filenames the publisher can write are accepted, so it cannot be
used to read anything else in the bucket.
"""

from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, Response

from app.core import object_storage
from app.core.config import settings
from app.core.exceptions import NotFoundError
from app.services.catalog.menu_pdf.publish import LANGS, PREFIX

router = APIRouter()

#: Exactly the names `menu_pdf_filename` produces: a slug, `-menu-`, a language.
_FILENAME = re.compile(
    r"[a-z0-9]+(?:-[a-z0-9]+)*-menu-(?:" + "|".join(LANGS) + r")\.pdf"
)
#: The same freshness the bucket object carries, so a menu edit reaches a
#: phone within the publisher's own 5-minute tick.
_CACHE_CONTROL = "public, max-age=300, s-maxage=300"


@router.get(
    "/{filename}",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}, 404: {}},
)
async def branch_menu_pdf(filename: str) -> Response:
    """One branch's live menu, e.g. ``barsha-heights-menu-en.pdf``."""
    if not _FILENAME.fullmatch(filename):
        raise NotFoundError("Menu not found")
    pdf = await asyncio.to_thread(
        object_storage.download_object,
        bucket=settings.GCS_IMAGE_BUCKET,
        key=f"{PREFIX}{filename}",
    )
    if pdf is None:
        raise NotFoundError("Menu not found")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Cache-Control": _CACHE_CONTROL,
            "Content-Disposition": f'inline; filename="{filename}"',
        },
    )
