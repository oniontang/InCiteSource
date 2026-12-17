"""Prepare table and figure rows and backfill missing images."""

from __future__ import annotations

import base64
import binascii
import logging
import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import url2pathname

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..models import Document, Resource
from ..ocr.models import OcrBlock, OcrPage, ParsedDocument
from ..ocr.netguard import OutboundUrlError, assert_public_url, is_obviously_private_url


logger = logging.getLogger(__name__)


_IMG_KEY_RE = re.compile(r"_(\d+)_(\d+)_(\d+)_(\d+)\.")


def _nearest_title(block: OcrBlock, titles: list[OcrBlock]) -> str | None:
    if not titles:
        return None
    y = block.bbox[1]
    nearest = min(titles, key=lambda item: abs(item.bbox[1] - y))
    return nearest.content.strip()[:200] or None


def _image_headers(url: str, token: str) -> dict[str, str]:
    """Headers for fetching an OCR image.

    Paddle hands back *presigned* BOS URLs (``?authorization=bce-auth-v1/...``)
    which already carry their own signature. Adding ``Authorization: bearer
    <token>`` to one of those makes BOS answer ``400 MissingDateHeader`` —
    every figure download failed that way, which is why no slice ever had an
    image. Presigned URLs are fetched bare; the token is only attached to
    unsigned Paddle hosts (and never to a third-party host).
    """
    if not token:
        return {}
    host = (urlparse(url).hostname or "").lower()
    if not host.endswith((".bcebos.com", ".baidubce.com", ".aistudio-app.com")):
        return {}
    query = parse_qs(urlparse(url).query)
    if any(key.lower().startswith("authorization") for key in query):
        return {}
    return {"Authorization": f"bearer {token}"}


def _local_image_source(url: str, allowed_root: Path) -> Path:
    """Resolve a ``file:`` image URL to a path inside ``allowed_root``.

    ``url2pathname`` is required: on Windows ``urlparse("file:///D:/a.jpg").path``
    is ``/D:/a.jpg``, and ``Path()`` turns that into the *relative* path
    ``D:a.jpg``. Raises ValueError when the target escapes the OCR output dir
    (``file:///etc/passwd``, ``../`` segments, symlinks out of the tree).
    """
    parsed = urlparse(url)
    if parsed.netloc not in {"", "localhost"}:
        raise ValueError(f"file URL with a host is not allowed: {url}")
    raw = url2pathname(parsed.path)
    if not raw:
        raise ValueError(f"file URL has no path: {url}")
    source = Path(raw).resolve()
    root = Path(allowed_root).resolve()
    if not source.is_relative_to(root):
        raise ValueError(f"file URL escapes the OCR output dir: {url}")
    return source


def _match_image_url(page: OcrPage, block: OcrBlock) -> str | None:
    if not page.images:
        return None
    bx0, by0, bx1, by1 = block.bbox
    best_url: str | None = None
    best_distance = float("inf")
    for key, url in page.images.items():
        match = _IMG_KEY_RE.search(key)
        if not match:
            continue
        x0, y0, x1, y1 = (float(value) for value in match.groups())
        distance = abs(x0 - bx0) + abs(y0 - by0) + abs(x1 - bx1) + abs(y1 - by1)
        if distance < best_distance:
            best_distance = distance
            best_url = url
    if best_url is not None and best_distance <= 40:
        return best_url
    return next(iter(page.images.values()), None)


async def _fetch_image(
    client: httpx.AsyncClient,
    url: str,
    target: Path,
    *,
    token: str,
    allowed_root: Path,
    allow_private: bool,
) -> bool:
    """Write one vendor image to ``target``. Returns True on success."""
    if url.startswith("file:"):
        # Local provider (MinerU zip) already wrote the file under this
        # document's OCR dir. Confine the read to that directory: image URLs
        # ultimately come from a vendor response, so "file:///etc/passwd" or
        # "file:///C:/Users/..." must not be copied.
        try:
            source = _local_image_source(url, allowed_root)
            target.write_bytes(source.read_bytes())
        except (OSError, ValueError) as exc:
            logger.warning("image copy failed: %s (%s)", url, exc)
            return False
        return True
    if url.startswith("data:"):
        try:
            _, _, payload = url.partition(",")
            target.write_bytes(base64.b64decode(payload))
        except (ValueError, binascii.Error) as exc:
            logger.warning("image data URL decode failed: %s", exc)
            return False
        return True
    if is_obviously_private_url(url):
        # Vendor-supplied image URL pointing at a loopback/link-local
        # address: refuse without a request (see app/ocr/netguard.py).
        logger.warning("image URL rejected (non-public host): %s", url)
        return False
    # Full DNS-resolving guard: an internal *hostname* passes the literal-IP
    # check but still must not be fetched. The DNS-free check above only
    # rejects obvious targets without paying a lookup.
    try:
        await assert_public_url(url, allow_private=allow_private)
    except OutboundUrlError as exc:
        logger.warning("image URL rejected: %s (%s)", url, exc)
        return False
    try:
        response = await client.get(url, headers=_image_headers(url, token))
    except httpx.HTTPError as exc:
        logger.warning("image download failed: %s (%s)", url, exc)
        return False
    if response.status_code != 200 or not response.content:
        logger.warning("image download failed HTTP %s: %s", response.status_code, url)
        return False
    target.write_bytes(response.content)
    return True


def _iter_resource_blocks(
    pages: list[OcrPage],
) -> Iterator[tuple[OcrPage, OcrBlock, list[OcrBlock], str, str]]:
    """Yield (page, block, titles, resource_id, type) in ingest order.

    Tables and figures share one per-page bucket counter; resource ids are
    derived from it, so every consumer (save / backfill) must iterate the
    same way or the ids drift.
    """
    for page in pages:
        titles = [b for b in page.blocks if b.label == "figure_title"]
        bucket = 0
        for block in page.blocks:
            if block.label == "table":
                yield page, block, titles, f"tbl_{page.page_index}_{bucket}", "table"
                bucket += 1
            elif block.label in {"figure", "chart", "image"}:
                yield page, block, titles, f"fig_{page.page_index}_{bucket}", "figure"
                bucket += 1


async def prepare_resources(
    doc_id: str,
    parsed: ParsedDocument,
    settings: Settings,
    ocr_settings: Settings | None = None,
) -> list[Resource]:
    """Download figures and build detached rows before acquiring a write lock.

    ``ocr_settings`` is the resolved OCR configuration; image URLs from
    Paddle need its token, so it is preferred over the plain settings.
    """
    image_token = (ocr_settings or settings).paddleocr_api_token
    resource_dir = settings.resources_dir / doc_id
    resource_dir.mkdir(parents=True, exist_ok=True)

    resources = []
    failed_images = 0
    async with httpx.AsyncClient(timeout=30.0) as client:
        for page, block, titles, resource_id, kind in _iter_resource_blocks(
            parsed.pages
        ):
            if kind == "table":
                resources.append(
                    Resource(
                        doc_id=doc_id,
                        resource_id=resource_id,
                        type="table",
                        title=_nearest_title(block, titles),
                        content=block.content,
                        page_idx=page.page_index,
                    )
                )
                continue

            image_path: str | None = None
            url = _match_image_url(page, block)
            if url:
                target = resource_dir / f"{resource_id}.jpg"
                if target.exists() and target.stat().st_size > 0:
                    # Reindex reuses previously downloaded images.
                    image_path = str(target)
                elif await _fetch_image(
                    client,
                    url,
                    target,
                    token=image_token,
                    allowed_root=settings.ocr_dir / doc_id,
                    allow_private=settings.incite_ocr_allow_private_hosts,
                ):
                    image_path = str(target)
                else:
                    failed_images += 1
            resources.append(
                Resource(
                    doc_id=doc_id,
                    resource_id=resource_id,
                    type="figure",
                    title=_nearest_title(block, titles),
                    content=None,
                    image_path=image_path,
                    page_idx=page.page_index,
                )
            )

    if failed_images:
        logger.warning(
            "%s OCR image(s) could not be downloaded for document %s",
            failed_images,
            doc_id,
        )
    return resources


async def backfill_images(
    db: AsyncSession,
    doc: Document,
    parsed: ParsedDocument,
    settings: Settings,
    ocr_settings: Settings | None = None,
) -> dict:
    """Download figure images that an earlier ingest failed to fetch.

    Only fills ``resources.image_path``; TOC, chunks and FTS are untouched,
    so this is safe to run against a live archive (unlike a full reindex,
    which re-runs TOC arbitration).
    """
    image_token = (ocr_settings or settings).paddleocr_api_token
    resource_dir = settings.resources_dir / doc.id
    resource_dir.mkdir(parents=True, exist_ok=True)

    rows = {
        row.resource_id: row
        for row in (
            await db.execute(
                select(Resource).where(
                    Resource.doc_id == doc.id, Resource.type == "figure"
                )
            )
        ).scalars()
    }

    counts = {"downloaded": 0, "reused": 0, "failed": 0, "missing": 0}
    async with httpx.AsyncClient(timeout=30.0) as client:
        for page, block, _titles, resource_id, kind in _iter_resource_blocks(
            parsed.pages
        ):
            if kind != "figure":
                continue
            row = rows.get(resource_id)
            if row is None:
                counts["missing"] += 1
                continue
            if row.image_path and Path(row.image_path).exists():
                counts["reused"] += 1
                continue
            url = _match_image_url(page, block)
            target = resource_dir / f"{resource_id}.jpg"
            if url and await _fetch_image(
                client,
                url,
                target,
                token=image_token,
                allowed_root=settings.ocr_dir / doc.id,
                allow_private=settings.incite_ocr_allow_private_hosts,
            ):
                row.image_path = str(target)
                counts["downloaded"] += 1
            else:
                counts["failed"] += 1

    return {"doc_id": doc.id, **counts}
