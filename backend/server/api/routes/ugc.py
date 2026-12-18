"""Create flow: POST /v1/ugc/products (photo and/or link), POST /v1/ugc/scripts, POST /v1/ugc/claims/check.

Products accept either JSON {url, note} or multipart/form-data with fields `photo` (repeatable, PNG/JPEG/WebP, 8 MB
each), `url` and `note`. The multipart body is parsed in memory here (capped), never spooled to disk by Starlette.
"""

from __future__ import annotations

import json
import re

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

from server.api.dependencies import get_db, get_principal, get_rate_limiter_dep, get_settings_dep, get_storage_dep
from server.core.errors import AppError, ErrorCode
from server.core.security import Principal
from server.schemas.ugc import ClaimCheckIn, ClaimCheckOut, ProductLinkIn, ProductOut, ScriptsCreate, ScriptsOut
from server.services import ugc_service
from server.services.claim_guard import check_sentences

router = APIRouter(prefix="/v1/ugc", tags=["create"])
PRODUCTS_PATH = "/v1/ugc/products"
MAX_JSON_BYTES = 16 * 1024
MAX_MULTIPART_BYTES = ugc_service.MAX_PHOTOS * ugc_service.MAX_PHOTO_BYTES + 64 * 1024
_BOUNDARY = re.compile(r"boundary=(?:\"([^\"]{1,70})\"|([^;\s]{1,70}))", re.I)
_FIELD_NAME = re.compile(r"(?:^|;)\s*name=\"([^\"]*)\"", re.I)


def multipart_parts(body: bytes, boundary: bytes) -> list[tuple[str, dict[str, str], bytes]]:
    """[(field_name, headers, content)] for every part, in order."""
    out = []
    for seg in body.split(b"--" + boundary)[1:]:
        if seg.startswith(b"--"):
            break
        if seg.startswith(b"\r\n"):
            seg = seg[2:]
        head, sep, content = seg.partition(b"\r\n\r\n")
        if not sep:
            continue
        if content.endswith(b"\r\n"):
            content = content[:-2]
        headers: dict[str, str] = {}
        for line in head.decode("latin-1").split("\r\n"):
            k, colon, v = line.partition(":")
            if colon:
                headers[k.strip().lower()] = v.strip()
        m = _FIELD_NAME.search(headers.get("content-disposition", ""))
        if m:
            out.append((m.group(1), headers, content))
    return out


async def _read_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise AppError(ErrorCode.PAYLOAD_TOO_LARGE, "Request body too large.", 413)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise AppError(ErrorCode.PAYLOAD_TOO_LARGE, "Request body too large.", 413)
    return bytes(body)


async def _product_input(request: Request) -> tuple[ProductLinkIn, list[bytes]]:
    ctype = request.headers.get("content-type", "").lower()
    if ctype.startswith("application/json"):
        try:
            return ProductLinkIn.model_validate(json.loads(await _read_body(request, MAX_JSON_BYTES) or b"{}")), []
        except (ValueError, ValidationError):
            raise AppError(ErrorCode.INVALID_REQUEST, "Send {url, note} as JSON.", 422)
    if not ctype.startswith("multipart/form-data"):
        raise AppError(ErrorCode.INVALID_REQUEST, "Send JSON {url, note} or multipart/form-data with a photo.", 415)
    m = _BOUNDARY.search(request.headers.get("content-type", ""))
    if not m:
        raise AppError(ErrorCode.INVALID_REQUEST, "Malformed multipart request.", 422)
    parts = multipart_parts(await _read_body(request, MAX_MULTIPART_BYTES), (m.group(1) or m.group(2)).encode("latin-1"))
    fields: dict[str, str] = {}
    photos: list[bytes] = []
    for name, _headers, content in parts:
        if name == "photo":
            if not content:
                continue
            if len(content) > ugc_service.MAX_PHOTO_BYTES:
                raise AppError(ErrorCode.PAYLOAD_TOO_LARGE, "Each photo must be at most 8 MB.", 413)
            photos.append(content)
        elif name in ("url", "note") and name not in fields:
            fields[name] = content.decode("utf-8", "replace")[:2000]
    try:
        return ProductLinkIn.model_validate(fields), photos
    except ValidationError:
        raise AppError(ErrorCode.INVALID_REQUEST, "The note must be at most 200 characters.", 422)


_PRODUCT_BODY_DOC = {"requestBody": {"required": True, "content": {
    "application/json": {"schema": ProductLinkIn.model_json_schema()},
    "multipart/form-data": {"schema": {"type": "object", "properties": {
        "photo": {"type": "array", "items": {"type": "string", "format": "binary"}, "maxItems": ugc_service.MAX_PHOTOS},
        "url": {"type": "string"}, "note": {"type": "string", "maxLength": 200}}}}}}}


@router.post("/products", response_model=ProductOut, status_code=201, openapi_extra=_PRODUCT_BODY_DOC)
async def create_product(request: Request, principal: Principal = Depends(get_principal), session=Depends(get_db),
                         settings=Depends(get_settings_dep), storage=Depends(get_storage_dep),
                         limiter=Depends(get_rate_limiter_dep)):
    limiter.hit("ugc", principal.user_id, settings.rate_limit_ugc_per_minute)
    body, photos = await _product_input(request)

    def work():
        product, warnings = ugc_service.create_product(session, storage, settings, user_id=principal.user_id,
                                                       url=body.url, note=body.note, photos=photos)
        return ugc_service.product_out(session, storage, product, warnings)

    return await run_in_threadpool(work)


@router.post("/scripts", response_model=ScriptsOut)
def create_scripts(body: ScriptsCreate, principal: Principal = Depends(get_principal), session=Depends(get_db),
                   settings=Depends(get_settings_dep), limiter=Depends(get_rate_limiter_dep)):
    limiter.hit("ugc", principal.user_id, settings.rate_limit_ugc_per_minute)
    return ScriptsOut(scripts=ugc_service.create_scripts(session, settings, user_id=principal.user_id,
                                                         product_id=body.product_id, length_s=body.length_s,
                                                         tone=body.tone))


@router.post("/claims/check", response_model=ClaimCheckOut)
def check_claims(body: ClaimCheckIn, principal: Principal = Depends(get_principal)):
    blocked = check_sentences(body.sentences)
    return ClaimCheckOut(ok=not blocked, blocked=blocked)
