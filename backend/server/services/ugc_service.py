"""Create flow, server side: products (photo and/or SSRF-safe link fetch) and template scripts with a claim guard.

The product page is fetched by services/safe_fetch.py and parsed by services/product_page.py; nothing from the page
is logged. Product photos (uploaded, or the page's og:image fetched through the same guard) are stored as Asset rows
with purpose=product_photo, so DELETE /v1/me removes them with the rest of the user's files.
"""

from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from typing import Callable

import structlog
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from server.core.config import Settings
from server.core.errors import AppError, ErrorCode
from server.db.models import Asset, UgcProduct, UgcScript
from server.schemas.ugc import PhotoOut, ProductOut, ScriptOut
from server.services import safe_fetch
from server.services.product_page import parse_product_page
from server.services.storage import StorageService, sanitize_filename, validate_key
from server.services.ugc_scripts import script_id, write_scripts

log = structlog.get_logger(__name__)
PHOTO_PURPOSE = "product_photo"
MAX_PHOTOS = 3
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_REMOTE_PHOTO_BYTES = safe_fetch.MAX_BYTES
_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def sniff_image(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _store_photo(session: Session, storage: StorageService, user_id: str, data: bytes) -> Asset:
    ctype = sniff_image(data)
    if ctype is None:
        raise AppError(ErrorCode.INVALID_REQUEST, "Photos must be PNG, JPEG or WebP.", 422)
    asset_id = uuid.uuid4()
    filename = f"product.{_EXT[ctype]}"
    key = validate_key(f"uploads/{sanitize_filename(user_id, default='user')}/{asset_id.hex}/{filename}")
    with tempfile.TemporaryDirectory(prefix="ugc-") as tmp:
        path = Path(tmp) / filename
        path.write_bytes(data)
        storage.put_file(key, path, ctype)
    asset = Asset(id=asset_id, user_id=user_id, project_id=None, filename=filename, content_type=ctype,
                  purpose=PHOTO_PURPOSE, storage_key=key, size_bytes=len(data), status="uploaded")
    session.add(asset)
    return asset


def create_product(session: Session, storage: StorageService, settings: Settings, *, user_id: str, url: str | None,
                   note: str | None, photos: list[bytes], fetcher: Callable[..., safe_fetch.FetchResult] | None = None
                   ) -> tuple[UgcProduct, list[str]]:
    fetcher = fetcher or safe_fetch.fetch
    if not url and not photos:
        raise AppError(ErrorCode.INVALID_REQUEST, "Add a product photo or a link.", 422)
    if len(photos) > MAX_PHOTOS:
        raise AppError(ErrorCode.INVALID_REQUEST, f"Add at most {MAX_PHOTOS} photos.", 422)
    warnings: list[str] = []
    page: dict = {}
    if url:
        if not settings.ugc_fetch_links:
            warnings.append("link_unreadable")
        else:
            try:
                res = fetcher(url)
                page = parse_product_page(res.body, res.url)
            except safe_fetch.FetchError as exc:
                if exc.code in ("scheme_not_allowed", "credentials_not_allowed", "host_not_allowed", "port_not_allowed",
                                "address_not_allowed", "invalid_url"):
                    raise AppError(ErrorCode.INVALID_REQUEST, "That link can't be used. Paste a public http(s) product page.",
                                   422)
                log.info("ugc_link_unreadable", reason=exc.code)  # the code only, never the URL
                warnings.append("link_unreadable")
    if not photos and not page.get("name") and not page.get("facts") and not note:
        raise AppError(ErrorCode.INVALID_REQUEST, "We couldn't read that link. Add a photo or a short note instead.", 422)

    assets = [_store_photo(session, storage, user_id, p) for p in photos]
    if page.get("image_url") and len(assets) < MAX_PHOTOS:
        try:
            img = fetcher(page["image_url"], accept=("image/png", "image/jpeg", "image/webp"), max_bytes=MAX_REMOTE_PHOTO_BYTES)
            assets.append(_store_photo(session, storage, user_id, img.body))
        except (safe_fetch.FetchError, AppError):
            warnings.append("photo_unreadable")
    title = page.get("name") or (note or "")[:60].strip() or "Your product"
    product = UgcProduct(
        id=uuid.uuid4(), user_id=user_id, title=title[:120], note=note, source_url=url, facts=page.get("facts", []),
        data={k: page.get(k, "") for k in ("brand", "price", "currency")}, photo_asset_ids=[str(a.id) for a in assets])
    session.add(product)
    session.commit()
    log.info("ugc_product_created", facts=len(product.facts), photos=len(assets), from_link=bool(url))
    return product, warnings


def get_product(session: Session, product_id: uuid.UUID, user_id: str) -> UgcProduct:
    p = session.get(UgcProduct, product_id)
    if p is None or p.user_id != user_id:
        raise AppError(ErrorCode.NOT_FOUND, "Product not found.", 404)
    return p


def product_out(session: Session, storage: StorageService, p: UgcProduct, warnings: list[str] | None = None) -> ProductOut:
    ids = [uuid.UUID(i) for i in p.photo_asset_ids or []]
    rows = {a.id: a for a in session.scalars(select(Asset).where(Asset.id.in_(ids), Asset.user_id == p.user_id))} if ids else {}
    photos = [PhotoOut(id=i, url=storage.url_for(rows[i].storage_key)) for i in ids if i in rows]
    return ProductOut(id=p.id, title=p.title, facts=list(p.facts or []), photos=photos, note=p.note,
                      source_url=p.source_url, warnings=warnings or [])


def create_scripts(session: Session, settings: Settings, *, user_id: str, product_id: uuid.UUID, length_s: int,
                   tone: str) -> list[ScriptOut]:
    p = get_product(session, product_id, user_id)
    product = {"name": p.title, "facts": list(p.facts or []), "note": p.note or "", **(p.data or {})}
    drafts = write_scripts(product, length_s, tone, llm_enabled=settings.ugc_script_llm_enabled, provider=None)
    out: list[ScriptOut] = []
    for d in drafts:
        sid = uuid.UUID(script_id(str(p.id), d["angle"], length_s, tone, d["sentences"]).ljust(32, "0")[:32])
        row = session.get(UgcScript, sid)
        if row is None:
            row = UgcScript(id=sid, user_id=user_id, product_id=p.id, angle=d["angle"], length_s=length_s, tone=tone,
                            sentences=d["sentences"], blocked=d["blocked"])
            session.add(row)
        out.append(ScriptOut(id=row.id, angle=row.angle, sentences=list(row.sentences), blocked=list(row.blocked)))
    session.commit()
    log.info("ugc_scripts_created", count=len(out), blocked=sum(len(s.blocked) for s in out), length_s=length_s)
    return out


def delete_user_ugc(session: Session, user_id: str) -> None:
    """Called by account deletion (same transaction). Photo assets are deleted with the user's other assets."""
    session.execute(delete(UgcScript).where(UgcScript.user_id == user_id))
    session.execute(delete(UgcProduct).where(UgcProduct.user_id == user_id))
