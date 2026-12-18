"""Server-driven config, account/credits, App Store purchase verification, App Store Server Notifications V2, and
account deletion (BILLING_CONTRACT_M1)."""

from __future__ import annotations

import json

import structlog
from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from server.api.dependencies import (
    get_db,
    get_principal,
    get_rate_limiter_dep,
    get_redis_dep,
    get_settings_dep,
    get_storage_dep,
)
from server.billing import service as billing
from server.billing.apple import AppleVerifier, InvalidSignedData
from server.core.errors import AppError, ErrorCode, error_body
from server.core.security import Principal
from server.schemas.billing import AccountOut, ConfigOut, VerifyRequest
from server.services import generation_service as gsvc
from server.services.capabilities import read_snapshot

router = APIRouter(tags=["billing"])
log = structlog.get_logger(__name__)

VERIFY_PATH = "/v1/billing/verify"
NOTIFICATIONS_PATH = "/v1/billing/apple/notifications"


def get_verifier(request: Request) -> AppleVerifier:
    try:
        return request.app.state.get_apple_verifier()
    except Exception:
        log.error("apple_verifier_unavailable", exc_info=True)
        raise AppError(ErrorCode.BILLING_UNAVAILABLE, "Purchases can't be checked right now. Try again.", 503)


def _editing_available(redis_client) -> bool | None:
    try:
        snap = read_snapshot(redis_client)
    except Exception:
        return None
    if snap is None:
        return None
    return bool(snap.get("editing", snap.get("generation_available", False)))


@router.get("/v1/config", response_model=ConfigOut)
def get_config(principal: Principal = Depends(get_principal), settings=Depends(get_settings_dep),
               redis_client=Depends(get_redis_dep)):
    return billing.config_view(settings, _editing_available(redis_client))


@router.get("/v1/me/account", response_model=AccountOut)
def get_account(principal: Principal = Depends(get_principal), session=Depends(get_db),
                settings=Depends(get_settings_dep)):
    gsvc.reap_stale_generations(session, settings, user_id=principal.user_id)
    return billing.account_view(session, principal.user_id, settings)


@router.post(VERIFY_PATH, response_model=AccountOut)
def verify_purchases(body: VerifyRequest, request: Request, principal: Principal = Depends(get_principal),
                     session=Depends(get_db), settings=Depends(get_settings_dep), limiter=Depends(get_rate_limiter_dep)):
    limiter.hit("billing_verify", principal.user_id, settings.rate_limit_billing_verify_per_minute)
    verifier = get_verifier(request)
    return billing.verify_transactions(session, principal.user_id, body.signed_transactions, verifier, settings)


@router.post(NOTIFICATIONS_PATH, include_in_schema=True)
async def apple_notifications(request: Request, session=Depends(get_db), settings=Depends(get_settings_dep),
                              limiter=Depends(get_rate_limiter_dep)):
    """Called by Apple (no auth). 200 once the signature is valid (handled, ignored or duplicate); 400 otherwise."""
    ip = request.client.host if request.client else "unknown"
    limiter.hit("apple_notifications", ip, settings.rate_limit_apple_notifications_per_minute)
    try:
        payload = json.loads(await request.body() or b"null")
        signed = payload.get("signedPayload") if isinstance(payload, dict) else None
        if not isinstance(signed, str) or not signed:
            raise ValueError("missing signedPayload")
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(error_body(ErrorCode.INVALID_REQUEST, "Invalid notification."), status_code=400)
    verifier = get_verifier(request)
    try:
        outcome = await run_in_threadpool(billing.handle_notification, session, signed, verifier, settings)
    except InvalidSignedData as exc:
        log.warning("apple_notification_rejected", reason=exc.reason)
        if exc.retryable:  # OCSP unreachable: let Apple retry later
            return JSONResponse(error_body(ErrorCode.BILLING_UNAVAILABLE, "Try again later."), status_code=503)
        return JSONResponse(error_body(ErrorCode.INVALID_REQUEST, "Invalid signature."), status_code=400)
    return {"status": "ok", "outcome": outcome}


@router.delete("/v1/me", status_code=204)
def delete_me(principal: Principal = Depends(get_principal), session=Depends(get_db), settings=Depends(get_settings_dep),
              storage=Depends(get_storage_dep), limiter=Depends(get_rate_limiter_dep)):
    limiter.hit("account_delete", principal.user_id, settings.rate_limit_account_delete_per_minute)
    billing.delete_account(session, principal.user_id, storage, settings)
    return Response(status_code=204)
