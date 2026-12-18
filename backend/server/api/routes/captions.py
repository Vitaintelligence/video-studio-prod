"""Caption styles: built-in presets, screenshot analysis (local, free) and the user's saved style.

The analysed screenshot is held in memory only for the duration of the request: it is never written to disk or
storage and never logged. The multipart body is parsed here (not by Starlette's form parser, which spools larger
files to a temporary file on disk).
"""

from __future__ import annotations

import re

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from server.api.dependencies import get_db, get_principal, get_rate_limiter_dep, get_settings_dep
from server.core.errors import AppError, ErrorCode
from server.core.security import Principal
from server.schemas.caption import (
    CaptionAnalysisOut,
    CaptionPresetList,
    CaptionPresetOut,
    CaptionStyleBody,
    CaptionStyleOut,
)
from server.services import caption_styles
from server.services.caption_style_analyzer import CaptionImageError, analyze_caption_image

router = APIRouter(tags=["captions"])
log = structlog.get_logger(__name__)

ANALYZE_PATH = "/v1/caption-styles/analyze"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_ANALYZE_BODY_BYTES = MAX_IMAGE_BYTES + 64 * 1024  # room for multipart headers / boundaries
IMAGE_FIELD = "image"
DECLARED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
GENERIC_TYPES = {"", "application/octet-stream"}  # many clients (e.g. Dart's http) send this by default
_BOUNDARY = re.compile(r"boundary=(?:\"([^\"]{1,70})\"|([^;\s]{1,70}))", re.I)
_FIELD_NAME = re.compile(r"(?:^|;)\s*name=\"([^\"]*)\"", re.I)


def _sniff(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _multipart_field(body: bytes, boundary: bytes, field: str) -> tuple[dict[str, str], bytes] | None:
    """(headers, content) of the first part named `field`, parsed entirely in memory."""
    delimiter = b"--" + boundary
    for seg in body.split(delimiter)[1:]:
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
            key, colon, value = line.partition(":")
            if colon:
                headers[key.strip().lower()] = value.strip()
        m = _FIELD_NAME.search(headers.get("content-disposition", ""))
        if m and m.group(1) == field:
            return headers, content
    return None


async def _read_image(request: Request) -> bytes:
    ctype = request.headers.get("content-type", "")
    if not ctype.lower().startswith("multipart/form-data"):
        raise AppError(ErrorCode.INVALID_REQUEST, "Send the screenshot as multipart/form-data field 'image'.", 422)
    m = _BOUNDARY.search(ctype)
    if not m:
        raise AppError(ErrorCode.INVALID_REQUEST, "Malformed multipart request.", 422)
    boundary = (m.group(1) or m.group(2)).encode("latin-1")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_ANALYZE_BODY_BYTES:
        raise AppError(ErrorCode.PAYLOAD_TOO_LARGE, "Image exceeds the 8 MB limit.", 413)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_ANALYZE_BODY_BYTES:
            raise AppError(ErrorCode.PAYLOAD_TOO_LARGE, "Image exceeds the 8 MB limit.", 413)
    part = _multipart_field(bytes(body), boundary, IMAGE_FIELD)
    del body
    if part is None:
        raise AppError(ErrorCode.INVALID_REQUEST, "Send the screenshot as multipart/form-data field 'image'.", 422)
    headers, data = part
    if not data:
        raise AppError(ErrorCode.INVALID_REQUEST, "The image is empty.", 422)
    if len(data) > MAX_IMAGE_BYTES:
        raise AppError(ErrorCode.PAYLOAD_TOO_LARGE, "Image exceeds the 8 MB limit.", 413)
    declared_type = headers.get("content-type", "").split(";")[0].strip().lower()
    if declared_type not in DECLARED_IMAGE_TYPES | GENERIC_TYPES or _sniff(data) is None:
        raise AppError(ErrorCode.INVALID_REQUEST, "Image must be PNG, JPEG or WebP.", 422)
    return data


@router.get("/v1/caption-styles/presets", response_model=CaptionPresetList)
def list_caption_presets(principal: Principal = Depends(get_principal)):
    return CaptionPresetList(presets=[CaptionPresetOut(id=p["id"], name=p["name"], style=p["style"])
                                      for p in caption_styles.list_presets()])


_ANALYZE_BODY_DOC = {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
    "type": "object", "required": [IMAGE_FIELD],
    "properties": {IMAGE_FIELD: {"type": "string", "format": "binary",
                                 "description": "PNG, JPEG or WebP screenshot, at most 8 MB"}}}}}}}


@router.post(ANALYZE_PATH, response_model=CaptionAnalysisOut, openapi_extra=_ANALYZE_BODY_DOC)
async def analyze_caption_screenshot(request: Request, principal: Principal = Depends(get_principal),
                                     settings=Depends(get_settings_dep), limiter=Depends(get_rate_limiter_dep)):
    limiter.hit("caption_analyze", principal.user_id, settings.rate_limit_caption_analyze_per_minute)
    data = await _read_image(request)
    try:
        result = await run_in_threadpool(analyze_caption_image, data)
    except CaptionImageError as exc:
        raise AppError(ErrorCode.INVALID_REQUEST, str(exc), 422)
    except Exception as exc:  # noqa: BLE001 - log the class only: a traceback with locals would include the image
        log.error("caption_style_analysis_failed", error=type(exc).__name__)
        raise AppError(ErrorCode.INTERNAL_ERROR, "Something went wrong.", 500)
    finally:
        del data
    log.info("caption_style_analyzed", confidence=result["confidence"])  # never the image or any text in it
    return CaptionAnalysisOut(**result)


@router.get("/v1/me/caption-style", response_model=CaptionStyleOut)
def get_my_caption_style(principal: Principal = Depends(get_principal), session=Depends(get_db)):
    return CaptionStyleOut(style=caption_styles.get_user_style(session, principal.user_id))


@router.put("/v1/me/caption-style", response_model=CaptionStyleOut)
def put_my_caption_style(body: CaptionStyleBody, principal: Principal = Depends(get_principal), session=Depends(get_db)):
    return CaptionStyleOut(style=caption_styles.set_user_style(session, principal.user_id, body.style))
