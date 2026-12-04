"""`GET /menus/{filename}` serves a branch's live menu PDF from our domain —
the address a printed QR carries — and nothing else from the bucket."""

from __future__ import annotations

import pytest

from app.api.v1 import menus
from app.core.exceptions import NotFoundError

pytestmark = pytest.mark.asyncio

BUCKET = menus.settings.GCS_IMAGE_BUCKET


@pytest.fixture
def bucket(monkeypatch):
    objects = {
        f"menus/barsha-heights-menu-{lang}.pdf": b"%PDF-1.7 " + lang.encode()
        for lang in ("en", "ar")
    }
    reads: list[dict] = []

    def _download(**kwargs):
        reads.append(kwargs)
        assert kwargs["bucket"] == BUCKET
        return objects.get(kwargs["key"])

    monkeypatch.setattr(menus.object_storage, "download_object", _download)
    return reads


@pytest.mark.parametrize("lang", ["en", "ar"])
async def test_serves_the_published_menu_inline(bucket, lang):
    response = await menus.branch_menu_pdf(f"barsha-heights-menu-{lang}.pdf")
    assert response.body == b"%PDF-1.7 " + lang.encode()
    assert response.media_type == "application/pdf"
    assert (
        response.headers["content-disposition"]
        == f'inline; filename="barsha-heights-menu-{lang}.pdf"'
    )
    assert "max-age=300" in response.headers["cache-control"]
    assert bucket == [
        {"bucket": BUCKET, "key": f"menus/barsha-heights-menu-{lang}.pdf"}
    ]


async def test_unknown_branch_is_a_404(bucket):
    with pytest.raises(NotFoundError):
        await menus.branch_menu_pdf("karama-menu-en.pdf")


@pytest.mark.parametrize(
    "filename",
    [
        "..%2Fbackups%2Fdb.sql",
        "barsha-heights-menu-fr.pdf",
        "barsha-heights-menu-en.PDF",
        "Barsha-Heights-menu-en.pdf",
        "barsha-heights.pdf",
        "logo.png",
        "-menu-en.pdf",
    ],
)
async def test_refuses_anything_the_publisher_cannot_write(bucket, filename):
    with pytest.raises(NotFoundError):
        await menus.branch_menu_pdf(filename)
    assert bucket == []
