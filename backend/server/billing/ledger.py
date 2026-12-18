"""Append-only credit ledger with a cached per-user balance.

Invariants
- ``user_credit_balance.balance == SUM(credit_ledger.delta)`` per user: every ledger row is written in the same DB
  transaction as the matching balance change (helpers here never commit, except ``ensure_account``).
- Every row has a UNIQUE ``idempotency_key``: ``free:{user}``, ``reserve:{generation}``, ``refund:{generation}``,
  ``grant:{original_transaction_id}:{expires_ms}``, ``clawback:{original_transaction_id}:{expires_ms}``.
- Spending is a conditional UPDATE (``... SET balance = balance - n WHERE balance >= n``). On Postgres the row lock
  makes a concurrent spender wait and re-check; on SQLite writers are serialised by the database lock. Either way two
  parallel requests cannot both spend the last credit, and the balance never goes below zero through a reserve.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from server.core.errors import AppError, ErrorCode
from server.db.models import CreditLedger, UserCreditBalance, utcnow

REASONS = ("grant_period", "reserve", "refund", "settle", "admin")


def has_key(session: Session, key: str) -> bool:
    return session.scalar(select(CreditLedger.id).where(CreditLedger.idempotency_key == key)) is not None


def balance_of(session: Session, user_id: str) -> int:
    return int(session.scalar(select(UserCreditBalance.balance).where(UserCreditBalance.user_id == user_id)) or 0)


def append(session: Session, user_id: str, delta: int, reason: str, ref: str | None, key: str,
           note: str | None = None) -> CreditLedger:
    """Write one ledger row and move the cached balance by ``delta``. Does not commit."""
    assert reason in REASONS, reason
    row = CreditLedger(id=uuid.uuid4(), user_id=user_id, delta=int(delta), reason=reason, ref=ref,
                       idempotency_key=key, note=note, created_at=utcnow())
    session.add(row)
    session.flush()  # surfaces a duplicate idempotency key here, inside the caller's transaction
    n = session.execute(update(UserCreditBalance).where(UserCreditBalance.user_id == user_id)
                        .values(balance=UserCreditBalance.balance + int(delta), updated_at=utcnow())).rowcount
    if not n:
        session.add(UserCreditBalance(user_id=user_id, balance=int(delta), updated_at=utcnow()))
        session.flush()
    return row


def ensure_account(session: Session, user_id: str, free_credits: int, entitled: bool) -> bool:
    """Create the cached balance row once; grant the free allowance once to a user with no entitlement.

    Runs in its own short transaction (commits). The PK insert decides the single winner under concurrency.
    Call it before the caller stages any other change in ``session``. Returns True if this call created the account.
    """
    if session.scalar(select(UserCreditBalance.user_id).where(UserCreditBalance.user_id == user_id)) is not None:
        return False
    try:
        session.add(UserCreditBalance(user_id=user_id, balance=0, updated_at=utcnow()))
        session.flush()
        if free_credits > 0 and not entitled:
            append(session, user_id, free_credits, "grant_period", "free_credits", f"free:{user_id}",
                   note="free allowance for users without an entitlement")
        session.commit()
        return True
    except IntegrityError:
        session.rollback()  # a concurrent request created it first
        return False


def reserve(session: Session, user_id: str, items: Sequence[tuple[uuid.UUID, int]], *, unlimited: bool) -> None:
    """Reserve ``cost`` for each (generation_id, cost), all or nothing, inside the caller's transaction.

    Unlimited tiers write 0-delta reserve rows (usage is still counted). Raises 402 INSUFFICIENT_CREDITS (after
    rolling the caller's transaction back) when the balance cannot cover the total.
    """
    total = 0 if unlimited else sum(max(0, int(c)) for _, c in items)
    if total > 0:
        n = session.execute(
            update(UserCreditBalance)
            .where(UserCreditBalance.user_id == user_id, UserCreditBalance.balance >= total)
            .values(balance=UserCreditBalance.balance - total, updated_at=utcnow())
        ).rowcount
        if n != 1:
            session.rollback()
            balance = balance_of(session, user_id)
            raise AppError(ErrorCode.INSUFFICIENT_CREDITS, "Not enough credits for this edit.", 402,
                           details={"needed": total, "balance": balance})
    now = utcnow()
    for gid, cost in items:
        delta = 0 if unlimited else -max(0, int(cost))
        session.add(CreditLedger(id=uuid.uuid4(), user_id=user_id, delta=delta, reason="reserve", ref=str(gid),
                                 idempotency_key=f"reserve:{gid}", created_at=now))
    session.flush()


def refund_generation(session: Session, generation_id: uuid.UUID) -> bool:
    """Return a job's reserve (idempotent on the generation id). Does not commit.

    The amount comes from the reserve row itself, so later price changes never alter a refund.
    """
    key = f"refund:{generation_id}"
    if has_key(session, key):
        return False
    reserved = session.scalar(select(CreditLedger).where(CreditLedger.idempotency_key == f"reserve:{generation_id}"))
    if reserved is None:
        return False  # not a charged job (e.g. text-to-video generation, or created before billing existed)
    append(session, reserved.user_id, -reserved.delta, "refund", str(generation_id), key)
    return True


def take_up_to(session: Session, user_id: str, amount: int, attempts: int = 5) -> int:
    """Remove up to ``amount`` credits without taking the balance below zero; returns what was removed.

    Conditional update + retry, so a concurrent reserve cannot push the balance negative. Does not commit.
    """
    for _ in range(attempts):
        current = max(0, balance_of(session, user_id))
        take = min(max(0, amount), current)
        if take == 0:
            return 0
        n = session.execute(update(UserCreditBalance)
                            .where(UserCreditBalance.user_id == user_id, UserCreditBalance.balance >= take)
                            .values(balance=UserCreditBalance.balance - take, updated_at=utcnow())).rowcount
        if n == 1:
            return take
    return 0


def append_without_balance(session: Session, user_id: str, delta: int, reason: str, ref: str | None, key: str,
                           note: str | None = None) -> CreditLedger:
    """Ledger row whose balance movement was already applied (``take_up_to``). Does not commit."""
    row = CreditLedger(id=uuid.uuid4(), user_id=user_id, delta=int(delta), reason=reason, ref=ref,
                       idempotency_key=key, note=note, created_at=utcnow())
    session.add(row)
    session.flush()
    return row


def recent(session: Session, user_id: str, limit: int = 50) -> list[CreditLedger]:
    return list(session.scalars(select(CreditLedger).where(CreditLedger.user_id == user_id)
                                .order_by(CreditLedger.created_at.desc(), CreditLedger.id.desc()).limit(limit)))
