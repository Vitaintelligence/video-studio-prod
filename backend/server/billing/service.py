"""Entitlements, purchases, App Store notifications, the account view, job charging and account deletion.

The server is the only authority: the app shows what ``account_view`` returns and never grants anything itself.

Entitlement rules
- ``purchases`` holds one row per ``original_transaction_id`` with its latest transaction (a newer ``expires_date``
  replaces an older one; an older transaction never overwrites a newer one).
- A purchase is active when not revoked and its expiry (or billing grace period) is in the future.
- Several active purchases: the highest tier wins, then the later expiry.
- ``credits_per_period`` is granted once per (original_transaction_id, expires_date) period, idempotently.
- REFUND / REVOKE remove the entitlement and claw back that period's grant, but never below zero: what was already
  spent stays spent and an ``admin`` ledger row records the amounts in its (internal) note.
"""

from __future__ import annotations

import shutil
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from server.billing import ledger
from server.billing.apple import AUTO_RENEWABLE, AppleVerifier, InvalidSignedData, VerifiedRenewal, VerifiedTransaction
from server.billing.catalog import TIER_RANK, Catalog, Plan, get_catalog
from server.core.config import Settings
from server.core.errors import AppError, ErrorCode
from server.db.models import (
    AppleNotification,
    Asset,
    CreditLedger,
    Generation,
    Project,
    Purchase,
    SessionRevocation,
    UserCreditBalance,
    UserSettings,
    utcnow,
)

log = structlog.get_logger(__name__)

GRANT_TYPES = {"SUBSCRIBED", "DID_RENEW"}
HANDLED_TYPES = {"SUBSCRIBED", "DID_RENEW", "EXPIRED", "DID_FAIL_TO_RENEW", "GRACE_PERIOD_EXPIRED", "REFUND", "REVOKE",
                 "DID_CHANGE_RENEWAL_STATUS"}
REVOKING_TYPES = {"REFUND", "REVOKE"}


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


# --------------------------------------------------------------------------- entitlement
def effective_expiry(p: Purchase) -> datetime | None:
    exp = _aware(p.expires_date)
    grace = _aware(p.grace_period_expires_at)
    if grace and p.in_billing_retry and (exp is None or grace > exp):
        return grace
    return exp


def is_active(p: Purchase, now: datetime | None = None) -> bool:
    now = now or utcnow()
    exp = effective_expiry(p)
    return p.revocation_date is None and exp is not None and exp > now and p.tier is not None


@dataclass(frozen=True)
class Entitlement:
    purchase: Purchase | None
    plan: Plan | None

    @property
    def active(self) -> bool:
        return self.purchase is not None and self.plan is not None

    @property
    def unlimited(self) -> bool:
        return bool(self.plan and self.plan.unlimited)


def entitlement_for(session: Session, user_id: str, catalog: Catalog) -> Entitlement:
    now = utcnow()
    best: tuple | None = None
    for p in session.scalars(select(Purchase).where(Purchase.user_id == user_id)):
        plan = catalog.plan_for_product(p.product_id)
        if plan is None or not is_active(p, now):
            continue
        rank = (TIER_RANK.get(plan.tier, 0), effective_expiry(p))
        if best is None or rank > best[0]:
            best = (rank, p, plan)
    return Entitlement(best[1], best[2]) if best else Entitlement(None, None)


def ensure_account(session: Session, user_id: str, settings: Settings) -> None:
    catalog = get_catalog(settings)
    if session.scalar(select(UserCreditBalance.user_id).where(UserCreditBalance.user_id == user_id)) is not None:
        return
    ledger.ensure_account(session, user_id, catalog.free_credits, entitlement_for(session, user_id, catalog).active)


# --------------------------------------------------------------------------- charging jobs
def charge_jobs(session: Session, user_id: str, gens: Sequence[Generation], settings: Settings) -> None:
    """Reserve credits for freshly added (flushed or pending) generation rows, inside the caller's transaction."""
    catalog = get_catalog(settings)
    ent = entitlement_for(session, user_id, catalog)
    ledger.reserve(session, user_id, [(g.id, catalog.cost_for_kind(g.kind)) for g in gens], unlimited=ent.unlimited)


# --------------------------------------------------------------------------- account view
def account_view(session: Session, user_id: str, settings: Settings) -> dict:
    catalog = get_catalog(settings)
    ensure_account(session, user_id, settings)
    ent = entitlement_for(session, user_id, catalog)
    p, plan = ent.purchase, ent.plan
    entitlement = {
        "active": ent.active,
        "tier": plan.tier if plan else None,
        "product_id": p.product_id if p else None,
        "expires_at": _iso(effective_expiry(p)) if p else None,
        "will_renew": bool(p.will_renew) if p else False,
        "environment": p.environment if p else None,
    }
    credits = {
        "balance": ledger.balance_of(session, user_id),
        "unlimited": ent.unlimited,
        "period_allowance": (plan.credits_per_period if plan else catalog.free_credits),
        "period_ends_at": _iso(effective_expiry(p)) if p else None,
    }
    rows = [{"id": str(r.id), "delta": r.delta, "reason": r.reason, "ref": r.ref, "created_at": _iso(r.created_at)}
            for r in ledger.recent(session, user_id, 50)]
    return {"entitlement": entitlement, "credits": credits, "ledger": rows}


def config_view(settings: Settings, editing_available: bool | None) -> dict:
    catalog = get_catalog(settings)
    flags = catalog.flags.model_dump()
    if editing_available is False:
        flags["editing"] = False
    return {
        "plans": [p.model_dump() for p in catalog.plans],
        "job_costs": catalog.job_costs.model_dump(),
        "paywall": catalog.paywall.model_dump(),
        "flags": flags,
        "caption_presets_url": "/v1/caption-styles/presets",
    }


# --------------------------------------------------------------------------- purchases
def _grant_key(otid: str, expires_ms: int | None) -> str:
    return f"grant:{otid}:{expires_ms}"


def _apply_transaction(session: Session, p: Purchase | None, txn: VerifiedTransaction, plan: Plan | None,
                       user_id: str) -> Purchase:
    if p is None:
        p = Purchase(id=uuid.uuid4(), user_id=user_id, original_transaction_id=txn.original_transaction_id,
                     transaction_id=txn.transaction_id, product_id=txn.product_id, environment=txn.environment,
                     will_renew=True, in_billing_retry=False, created_at=utcnow())
        session.add(p)
        newer = True
    else:
        same = txn.transaction_id == p.transaction_id
        newer = same or (txn.expires_ms or 0) >= (p.expires_ms or 0)
    if newer:
        p.transaction_id = txn.transaction_id
        p.product_id = txn.product_id
        p.plan_id = plan.id if plan else None
        p.tier = plan.tier if plan else None
        p.environment = txn.environment
        p.purchase_date = txn.purchase_date
        p.expires_date = txn.expires_date
        p.expires_ms = txn.expires_ms
        p.revocation_date = txn.revocation_date
        p.revocation_reason = txn.revocation_reason
    p.updated_at = utcnow()
    session.flush()
    return p


def _apply_renewal(p: Purchase, renewal: VerifiedRenewal | None) -> None:
    if renewal is None or (renewal.original_transaction_id and renewal.original_transaction_id != p.original_transaction_id):
        return
    if renewal.auto_renew is not None:
        p.will_renew = renewal.auto_renew
    if renewal.in_billing_retry is not None:
        p.in_billing_retry = renewal.in_billing_retry
    p.grace_period_expires_at = renewal.grace_period_expires_at


def _grant_if_due(session: Session, p: Purchase, catalog: Catalog) -> bool:
    plan = catalog.plan_for_product(p.product_id)
    if plan is None or plan.unlimited or plan.credits_per_period <= 0 or not is_active(p) or p.expires_ms is None:
        return False
    key = _grant_key(p.original_transaction_id, p.expires_ms)
    if ledger.has_key(session, key):
        return False
    ledger.append(session, p.user_id, plan.credits_per_period, "grant_period", p.original_transaction_id, key,
                  note=f"{plan.id} period ending {_iso(p.expires_date)}")
    return True


def _claw_back(session: Session, p: Purchase, txn: VerifiedTransaction, kind: str) -> None:
    """Remove the revoked period's grant, never taking the balance below zero; record it as an admin row."""
    key = f"clawback:{txn.original_transaction_id}:{txn.expires_ms}"
    if ledger.has_key(session, key):
        return
    grant = session.scalar(select(CreditLedger).where(
        CreditLedger.idempotency_key == _grant_key(txn.original_transaction_id, txn.expires_ms)))
    granted = grant.delta if grant else 0
    user = grant.user_id if grant else p.user_id
    taken = ledger.take_up_to(session, user, granted)
    note = (f"{kind} of {txn.transaction_id}: period grant {granted}, clawed back {taken}, "
            f"{granted - taken} already spent (not clawed back below zero)")
    ledger.append_without_balance(session, user, -taken, "admin", txn.original_transaction_id, key, note=note)


def _lock_purchase(session: Session, otid: str) -> Purchase | None:
    stmt = select(Purchase).where(Purchase.original_transaction_id == otid)
    if session.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    return session.scalar(stmt)


def _retry_on_conflict(session: Session, fn):
    """Run ``fn`` in a transaction; on a unique-key race (verify vs. webhook) roll back and run once more."""
    for attempt in range(2):
        try:
            result = fn()
            session.commit()
            return result
        except IntegrityError:
            session.rollback()
            if attempt == 1:
                raise


def verify_transactions(session: Session, user_id: str, signed: Sequence[str], verifier: AppleVerifier,
                        settings: Settings) -> dict:
    catalog = get_catalog(settings)
    decoded: list[tuple[VerifiedTransaction, Plan]] = []
    for jws in signed:
        try:
            txn = verifier.transaction(jws)
        except InvalidSignedData as exc:
            log.warning("billing_verify_rejected", reason=exc.reason)
            if exc.retryable:
                raise AppError(ErrorCode.BILLING_UNAVAILABLE, "Purchases can't be checked right now. Try again.", 503)
            raise AppError(ErrorCode.INVALID_TRANSACTION, "This purchase could not be verified.", 422)
        plan = catalog.plan_for_product(txn.product_id)
        if plan is None or txn.type != AUTO_RENEWABLE:
            log.warning("billing_verify_unknown_product", product_id=txn.product_id[:128])
            raise AppError(ErrorCode.INVALID_TRANSACTION, "This purchase could not be verified.", 422)
        decoded.append((txn, plan))

    ensure_account(session, user_id, settings)

    def apply():
        for txn, plan in decoded:
            p = _lock_purchase(session, txn.original_transaction_id)
            if p is not None and p.user_id != user_id:
                # Restore on another install / account: the subscription follows the Apple ID that restores it.
                # Credits already granted for a period stay where they were granted (grant keys are per period).
                log.info("billing_purchase_transferred")
                p.user_id = user_id
            p = _apply_transaction(session, p, txn, plan, user_id)
            if txn.revocation_date is not None:
                _claw_back(session, p, txn, "revocation")
            _grant_if_due(session, p, catalog)

    _retry_on_conflict(session, apply)
    log.info("billing_verified", count=len(decoded))
    return account_view(session, user_id, settings)


def handle_notification(session: Session, signed_payload: str, verifier: AppleVerifier, settings: Settings) -> str:
    """Returns the outcome. Raises InvalidSignedData for any verification failure (route -> 400)."""
    catalog = get_catalog(settings)
    n = verifier.notification(signed_payload)
    txn = verifier.transaction(n.signed_transaction_info) if n.signed_transaction_info else None
    renewal = verifier.renewal(n.signed_renewal_info) if n.signed_renewal_info else None

    if session.get(AppleNotification, n.notification_uuid) is not None:
        return "duplicate"

    def apply() -> str:
        outcome = "ignored"
        if n.notification_type in HANDLED_TYPES and txn is not None:
            p = _lock_purchase(session, txn.original_transaction_id)
            plan = catalog.plan_for_product(txn.product_id)
            if p is None:
                outcome = "unmatched"  # no install has verified this subscription yet; verify will pick it up
            elif plan is None:
                outcome = "unknown_product"
            else:
                if n.notification_type in REVOKING_TYPES:
                    current = txn.transaction_id == p.transaction_id or (txn.expires_ms or 0) >= (p.expires_ms or 0)
                    p = _apply_transaction(session, p, txn, plan, p.user_id)
                    if current:
                        p.revocation_date = txn.revocation_date or utcnow()
                    _claw_back(session, p, txn, n.notification_type.lower())
                elif n.notification_type != "DID_CHANGE_RENEWAL_STATUS":
                    p = _apply_transaction(session, p, txn, plan, p.user_id)
                _apply_renewal(p, renewal)
                if n.notification_type == "EXPIRED":
                    p.will_renew = False
                    p.in_billing_retry = False
                if n.notification_type == "GRACE_PERIOD_EXPIRED":
                    p.in_billing_retry = False
                    p.grace_period_expires_at = None
                p.last_notification_type = n.notification_type
                if n.notification_type in GRANT_TYPES:
                    _grant_if_due(session, p, catalog)
                outcome = "handled"
        session.add(AppleNotification(
            notification_uuid=n.notification_uuid, notification_type=n.notification_type[:64],
            subtype=(n.subtype or None) and n.subtype[:64], environment=n.environment,
            original_transaction_id=txn.original_transaction_id if txn else None, outcome=outcome,
            received_at=utcnow()))
        session.flush()
        return outcome

    try:
        outcome = _retry_on_conflict(session, apply)
    except IntegrityError:
        session.rollback()
        return "duplicate"  # a concurrent delivery of the same notificationUUID won
    log.info("apple_notification", type=n.notification_type, subtype=n.subtype, outcome=outcome)
    return outcome


# --------------------------------------------------------------------------- sessions
def revoke_sessions(session: Session, user_id: str, now: int | None = None) -> int:
    revoked_before = int(time.time()) if now is None else now
    row = session.get(SessionRevocation, user_id)
    if row is None:
        session.add(SessionRevocation(user_id=user_id, revoked_before=revoked_before))
    else:
        row.revoked_before = max(row.revoked_before, revoked_before)
    return revoked_before


def revoked_before(session: Session, user_id: str) -> int | None:
    return session.scalar(select(SessionRevocation.revoked_before).where(SessionRevocation.user_id == user_id))


# --------------------------------------------------------------------------- DELETE /v1/me
def anonymous_id() -> str:
    """Random and unlinkable: nothing derived from the user id survives deletion."""
    return f"deleted:{uuid.uuid4().hex}"


def delete_account(session: Session, user_id: str, storage, settings: Settings) -> dict:
    """Delete the user's projects, assets (+ storage objects), generations (+ outputs) and settings; anonymise the
    purchase and ledger rows (kept for Apple and tax records); revoke the device session. Commits."""
    gens = list(session.scalars(select(Generation).where(Generation.user_id == user_id)))
    assets = list(session.scalars(select(Asset).where(Asset.user_id == user_id)))
    keys = [a.storage_key for a in assets]
    for g in gens:
        keys += [k for k in (g.output_storage_key, g.thumbnail_storage_key) if k]

    removed = 0
    for key in keys:
        try:
            storage.delete(key)
            removed += 1
        except Exception:
            log.warning("delete_me_storage_object_failed")  # never echo keys
    _remove_workspaces(settings, [g.id for g in gens])

    anon = anonymous_id()
    session.execute(delete(Generation).where(Generation.user_id == user_id))
    session.execute(delete(Asset).where(Asset.user_id == user_id))
    session.execute(delete(Project).where(Project.user_id == user_id))
    session.execute(delete(UserSettings).where(UserSettings.user_id == user_id))
    from server.services.ugc_service import delete_user_ugc

    delete_user_ugc(session, user_id)  # products + scripts; product photos are Asset rows, removed above
    session.execute(update(Purchase).where(Purchase.user_id == user_id).values(user_id=anon, updated_at=utcnow()))
    session.execute(update(CreditLedger).where(CreditLedger.user_id == user_id).values(user_id=anon))
    session.execute(update(CreditLedger).where(CreditLedger.idempotency_key == f"free:{user_id}")
                    .values(idempotency_key=f"free:{anon}"))
    session.execute(update(UserCreditBalance).where(UserCreditBalance.user_id == user_id).values(user_id=anon))
    revoke_sessions(session, user_id)
    session.commit()
    log.info("account_deleted", generations=len(gens), assets=len(assets), storage_objects=removed)
    return {"generations": len(gens), "assets": len(assets), "storage_objects": removed}


def _remove_workspaces(settings: Settings, gen_ids: list[uuid.UUID]) -> None:
    """Best effort: local engine workspaces (only present when the API shares a disk with the worker; the worker also
    purges them after LOCAL_JOB_RETENTION_HOURS)."""
    from server.runtime.openmontage_runtime import safe_project_id

    root = settings.openmontage_dir / "projects"
    for gid in gen_ids:
        try:
            shutil.rmtree(root / safe_project_id(gid), ignore_errors=True)
        except Exception:
            pass

