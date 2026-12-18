"""Billing M1: config, account, App Store verification (real library, local test PKI), notifications, the credit
ledger (reserve/refund, idempotency, concurrency, variants, unlimited) and DELETE /v1/me."""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select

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
from server.db.session import get_sessionmaker
from server.runtime.base import JobContext, RuntimeOrchestrator, RuntimeResult
from server.runtime.mock_runtime import MockRuntime
from server.worker.tasks import execute_generation
from tests.billing_pki import DAY_MS, FakeApplePKI, now_ms
from tests.conftest import TEST_TOKEN

PRO_M = "com.adcut.app.pro.monthly"
STARTER_M = "com.adcut.app.starter.monthly"
ULT_M = "com.adcut.app.ultimate.monthly"
INSTRUCTION = "Turn this footage into a short vertical UGC ad with tight pacing."


@pytest.fixture(scope="module")
def pki():
    return FakeApplePKI.create()


def _make_client(env, fake_redis, enqueued, monkeypatch, pki, **envvars):
    from fastapi.testclient import TestClient

    from server.api.main import create_app
    from server.core import config
    from server.services.ratelimit import RateLimiter

    certs = env["tmp"] / "test-apple-certs"
    certs.mkdir(exist_ok=True)
    (certs / "TestRoot.cer").write_bytes(pki.root_der)
    monkeypatch.setenv("APPLE_ROOT_CERTS_DIR", str(certs))
    monkeypatch.delenv("BILLING_CATALOG_JSON", raising=False)  # real defaults: free_credits = 3
    for k, v in envvars.items():
        monkeypatch.setenv(k, v)
    config.reset_settings_cache()
    settings = config.get_settings()
    app = create_app(settings)
    limiter = RateLimiter(fake_redis)
    app.state.get_redis = lambda: fake_redis
    app.state.get_rate_limiter = lambda: limiter
    app.state.enqueue = lambda gid: enqueued.append(gid) or "task"
    c = TestClient(app)
    c.headers.update({"Authorization": f"Bearer {TEST_TOKEN}"})
    c.app_ = app
    c.settings = settings
    return c


@pytest.fixture()
def bclient(env, fake_redis, enqueued, monkeypatch, pki):
    with _make_client(env, fake_redis, enqueued, monkeypatch, pki) as c:
        yield c


def _upload(client, env):
    from tests.conftest import FIXTURE_VIDEO

    body = {"filename": FIXTURE_VIDEO.name, "content_type": "video/mp4", "purpose": "source_video",
            "size_bytes": FIXTURE_VIDEO.stat().st_size}
    p = client.post("/v1/uploads/presign", json=body).json()
    assert client.put(p["url"], content=FIXTURE_VIDEO.read_bytes(), headers={**p["headers"], "Authorization": ""}).status_code == 200
    done = client.post(f"/v1/uploads/{p['asset_id']}/complete")
    assert done.status_code == 200
    return done.json()


def _edit(client, asset_id, key=None):
    return client.post("/v1/edits", json={"asset_ids": [asset_id], "instruction": INSTRUCTION, "platform": "tiktok",
                                          "aspect_ratio": "9:16"}, headers={"Idempotency-Key": key or uuid.uuid4().hex})


def _account(client):
    r = client.get("/v1/me/account")
    assert r.status_code == 200, r.text
    return r.json()


def _ledger_rows(user_id="dev"):
    with get_sessionmaker()() as s:
        return list(s.scalars(select(CreditLedger).where(CreditLedger.user_id == user_id)))


def _assert_ledger_consistent(user_id="dev"):
    with get_sessionmaker()() as s:
        total = s.scalar(select(func.coalesce(func.sum(CreditLedger.delta), 0)).where(CreditLedger.user_id == user_id))
        cached = s.scalar(select(UserCreditBalance.balance).where(UserCreditBalance.user_id == user_id))
    assert total == cached, (total, cached)
    return cached


def _set_balance(user_id: str, target: int):
    """Move a user's balance to ``target`` with an admin ledger row (keeps SUM == cached)."""
    from server.billing import ledger

    with get_sessionmaker()() as s:
        cur = ledger.balance_of(s, user_id)
        ledger.append(s, user_id, target - cur, "admin", None, f"test-adjust:{uuid.uuid4()}")
        s.commit()


class Scripted(RuntimeOrchestrator):
    name = "scripted"

    def __init__(self, fn):
        self.fn = fn

    def run_generation(self, ctx: JobContext) -> RuntimeResult:
        return self.fn(ctx)


def _run(client, gid, runtime):
    return execute_generation(str(gid), settings=client.settings, runtime=runtime, shutdown_requested=lambda: False)


# ============================================================================ config / account shapes
def test_config_shape(bclient):
    r = bclient.get("/v1/config")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"plans", "job_costs", "paywall", "flags", "caption_presets_url"}
    assert body["caption_presets_url"] == "/v1/caption-styles/presets"
    assert set(body["job_costs"]) == {"edit", "revision", "variant", "broll"}
    assert set(body["paywall"]) == {"headline", "bullets"} and isinstance(body["paywall"]["bullets"], list)
    assert set(body["flags"]) == {"editing", "purchases", "review_mode"}
    assert len(body["plans"]) == 6
    for p in body["plans"]:
        assert set(p) == {"id", "tier", "cycle", "product_id", "credits_per_period", "unlimited", "badge"}
        assert "price" not in str(p).lower()
    plans = {p["id"]: p for p in body["plans"]}
    assert {p["product_id"] for p in body["plans"]} == {
        f"com.adcut.app.{t}.{c}" for t in ("starter", "pro", "ultimate") for c in ("monthly", "annual")} - {
        "com.adcut.app.ultimate.annual"} | {"com.adcut.app.unlimited.annual"}  # ASC id for Ultimate yearly
    # credits_per_period is per billing period: annual = 12 x monthly
    for tier in ("starter", "pro"):
        assert plans[f"{tier}_annual"]["credits_per_period"] == 12 * plans[f"{tier}_monthly"]["credits_per_period"]
    assert plans["pro_annual"]["credits_per_period"] == 3600 and plans["starter_annual"]["credits_per_period"] == 1200
    assert plans["ultimate_monthly"]["unlimited"] and plans["ultimate_annual"]["unlimited"]
    assert bclient.get("/v1/config", headers={"Authorization": ""}).status_code == 401


def test_config_override_without_code_change(env, fake_redis, enqueued, monkeypatch, pki):
    with _make_client(env, fake_redis, enqueued, monkeypatch, pki,
                      BILLING_CATALOG_JSON='{"job_costs": {"edit": 2, "revision": 1, "variant": 1, "broll": 5}, '
                                           '"flags": {"editing": true, "purchases": false, "review_mode": true}}') as c:
        body = c.get("/v1/config").json()
        assert body["job_costs"]["edit"] == 2 and body["flags"] == {"editing": True, "purchases": False, "review_mode": True}


def test_account_shape_and_free_credits_granted_once(bclient):
    body = _account(bclient)
    assert set(body) == {"entitlement", "credits", "ledger"}
    assert body["entitlement"] == {"active": False, "tier": None, "product_id": None, "expires_at": None,
                                   "will_renew": False, "environment": None}
    assert body["credits"] == {"balance": 3, "unlimited": False, "period_allowance": 3, "period_ends_at": None}
    assert len(body["ledger"]) == 1
    row = body["ledger"][0]
    assert set(row) == {"id", "delta", "reason", "ref", "created_at"}
    assert row["delta"] == 3 and row["reason"] == "grant_period"
    assert _account(bclient)["credits"]["balance"] == 3  # never granted twice
    assert len(_ledger_rows()) == 1
    assert bclient.get("/v1/me/account", headers={"Authorization": ""}).status_code == 401


# ============================================================================ verify
def test_verify_valid_transaction_grants_once_per_period(bclient, pki):
    exp = now_ms() + 30 * DAY_MS
    jws = pki.transaction(product_id=PRO_M, otid="2000000000000001", expires_ms=exp)
    r = bclient.post("/v1/billing/verify", json={"signed_transactions": [jws]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["entitlement"]["active"] and body["entitlement"]["tier"] == "pro"
    assert body["entitlement"]["product_id"] == PRO_M and body["entitlement"]["environment"] == "Sandbox"
    assert body["entitlement"]["will_renew"] is True and body["entitlement"]["expires_at"].endswith("Z")
    assert body["credits"] == {"balance": 3 + 300, "unlimited": False, "period_allowance": 300,
                               "period_ends_at": body["entitlement"]["expires_at"]}
    # same period again (restore, retry, another JWS of the same period): no second grant
    assert bclient.post("/v1/billing/verify", json={"signed_transactions": [jws, jws]}).json()["credits"]["balance"] == 303
    # next period (renewal): one more grant
    nxt = pki.transaction(product_id=PRO_M, otid="2000000000000001", expires_ms=exp + 30 * DAY_MS)
    assert bclient.post("/v1/billing/verify", json={"signed_transactions": [nxt]}).json()["credits"]["balance"] == 603
    # an older transaction never rolls the purchase back
    body = bclient.post("/v1/billing/verify", json={"signed_transactions": [jws]}).json()
    assert body["credits"]["balance"] == 603
    with get_sessionmaker()() as s:
        p = s.scalar(select(Purchase))
        assert p.expires_ms == exp + 30 * DAY_MS
    grants = [r for r in _ledger_rows() if r.idempotency_key.startswith("grant:")]
    assert len(grants) == 2
    _assert_ledger_consistent()


@pytest.mark.parametrize("case", ["bad_signature", "tampered", "wrong_bundle", "unknown_product", "wrong_environment",
                                  "not_a_subscription", "garbage"])
def test_verify_rejects_invalid_transactions(bclient, pki, case):
    if case == "bad_signature":
        jws = FakeApplePKI.create("Untrusted").transaction()  # well-formed chain, but not to our trusted root
    elif case == "tampered":
        head, _payload, sig = pki.transaction().split(".")
        other = pki.transaction(product_id="com.adcut.app.unlimited.annual").split(".")[1]
        jws = ".".join([head, other, sig])  # valid chain, payload swapped -> signature no longer matches
    elif case == "wrong_bundle":
        jws = pki.transaction(bundle_id="com.someone.else")
    elif case == "unknown_product":
        jws = pki.transaction(product_id="com.adcut.app.mystery.monthly")
    elif case == "wrong_environment":
        jws = pki.transaction(environment="Production")  # server is configured for Sandbox
    elif case == "not_a_subscription":
        jws = pki.transaction(type_="Consumable")
    else:
        jws = "not.a.jws"
    r = bclient.post("/v1/billing/verify", json={"signed_transactions": [jws]})
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "INVALID_TRANSACTION"
    with get_sessionmaker()() as s:
        assert s.scalar(select(func.count()).select_from(Purchase)) == 0


def test_verify_is_atomic_when_one_of_several_is_invalid(bclient, pki):
    good = pki.transaction(otid="2100000000000001")
    bad = pki.transaction(otid="2100000000000002", product_id="com.adcut.app.mystery.monthly")
    assert bclient.post("/v1/billing/verify", json={"signed_transactions": [good, bad]}).status_code == 422
    assert _account(bclient)["entitlement"]["active"] is False


def test_real_apple_root_rejects_test_chain(env, pki):
    """The shipped Apple Root CA G3 never trusts a locally minted chain."""
    from server.billing.apple import AppleVerifier, InvalidSignedData
    from server.core.config import BACKEND_DIR, Settings

    s = Settings(_env_file=None, app_env="test", apple_enable_online_checks=False,
                 apple_root_certs_dir=BACKEND_DIR / "server" / "billing" / "certs")
    v = AppleVerifier(s)
    with pytest.raises(InvalidSignedData):
        v.transaction(pki.transaction())


def test_highest_tier_wins_and_unexpired_only(bclient, pki):
    starter = pki.transaction(product_id=STARTER_M, otid="2200000000000001", expires_ms=now_ms() + 60 * DAY_MS)
    pro = pki.transaction(product_id=PRO_M, otid="2200000000000002", expires_ms=now_ms() + 10 * DAY_MS)
    expired_ult = pki.transaction(product_id=ULT_M, otid="2200000000000003", expires_ms=now_ms() - DAY_MS)
    body = bclient.post("/v1/billing/verify", json={"signed_transactions": [starter, pro, expired_ult]}).json()
    assert body["entitlement"]["tier"] == "pro" and body["credits"]["unlimited"] is False
    assert body["credits"]["balance"] == 3 + 100 + 300  # one grant per active period; nothing for the expired one


def test_verify_body_with_large_jws_is_not_rejected_by_body_limit(bclient, pki):
    jws = [pki.transaction(otid=f"23000000000000{i:02d}") for i in range(20)]
    r = bclient.post("/v1/billing/verify", json={"signed_transactions": jws})
    assert r.status_code == 200, r.text  # > the 64 KB default JSON cap


# ============================================================================ notifications
def _notify(client, payload, **kw):
    return client.post("/v1/billing/apple/notifications", json={"signedPayload": payload}, **kw)


def test_webhook_renew_expire_refund_idempotent(bclient, pki):
    otid = "3000000000000001"
    exp1 = now_ms() + 30 * DAY_MS
    bclient.post("/v1/billing/verify", json={"signed_transactions": [pki.transaction(otid=otid, expires_ms=exp1)]})
    assert _account(bclient)["credits"]["balance"] == 303

    # DID_RENEW: next period granted once, even if Apple retries the same notification
    exp2 = exp1 + 30 * DAY_MS
    renew = pki.notification("DID_RENEW", signed_transaction=pki.transaction(otid=otid, expires_ms=exp2),
                             signed_renewal=pki.renewal(otid=otid))
    noauth = {"Authorization": ""}
    r = _notify(bclient, renew, headers=noauth)
    assert r.status_code == 200 and r.json()["outcome"] == "handled"
    assert _notify(bclient, renew, headers=noauth).json()["outcome"] == "duplicate"
    # a different notification for the same period does not grant again either
    _notify(bclient, pki.notification("DID_RENEW", signed_transaction=pki.transaction(otid=otid, expires_ms=exp2)))
    acct = _account(bclient)
    assert acct["credits"]["balance"] == 603 and acct["entitlement"]["active"]

    # DID_CHANGE_RENEWAL_STATUS (auto-renew off) -> will_renew false
    _notify(bclient, pki.notification("DID_CHANGE_RENEWAL_STATUS", subtype="AUTO_RENEW_DISABLED",
                                      signed_transaction=pki.transaction(otid=otid, expires_ms=exp2),
                                      signed_renewal=pki.renewal(otid=otid, auto_renew=False)))
    assert _account(bclient)["entitlement"]["will_renew"] is False

    # spend some credits so the refund claw-back is partial
    _set_balance("dev", 250)

    # REFUND of the current period: entitlement removed; claw back at most what is left, never below zero
    refund = pki.notification("REFUND", signed_transaction=pki.transaction(otid=otid, expires_ms=exp2, revoked=True))
    assert _notify(bclient, refund).json()["outcome"] == "handled"
    assert _notify(bclient, refund).json()["outcome"] == "duplicate"
    acct = _account(bclient)
    assert acct["entitlement"]["active"] is False
    assert acct["credits"]["balance"] == 0  # 300 granted, 250 left -> 250 clawed, 50 already spent stays spent
    admin = [r for r in _ledger_rows() if r.idempotency_key.startswith("clawback:")]
    assert len(admin) == 1 and admin[0].reason == "admin" and admin[0].delta == -250
    assert "already spent" in admin[0].note and "50" in admin[0].note
    assert "note" not in acct["ledger"][0]
    _assert_ledger_consistent()
    with get_sessionmaker()() as s:
        assert s.scalar(select(func.count()).select_from(AppleNotification)) == 4


def test_webhook_expired_and_grace_period(bclient, pki):
    otid = "3100000000000001"
    exp = now_ms() + 2 * DAY_MS
    bclient.post("/v1/billing/verify", json={"signed_transactions": [pki.transaction(otid=otid, expires_ms=exp)]})
    # billing retry with a grace period that outlives the (now past) expiry keeps access until the grace ends
    past = now_ms() - 1000
    _notify(bclient, pki.notification("DID_FAIL_TO_RENEW", subtype="GRACE_PERIOD",
                                      signed_transaction=pki.transaction(otid=otid, txid="t-1", expires_ms=past),
                                      signed_renewal=pki.renewal(otid=otid, billing_retry=True,
                                                                 grace_ms=now_ms() + 3 * DAY_MS)))
    with get_sessionmaker()() as s:  # an older-period txn never rolls back the stored one, so force the past expiry
        p = s.scalar(select(Purchase))
        p.expires_date, p.expires_ms = utcnow() - timedelta(seconds=1), past
        s.commit()
    assert _account(bclient)["entitlement"]["active"] is True
    _notify(bclient, pki.notification("GRACE_PERIOD_EXPIRED",
                                      signed_transaction=pki.transaction(otid=otid, txid="t-1", expires_ms=past)))
    assert _account(bclient)["entitlement"]["active"] is False
    _notify(bclient, pki.notification("EXPIRED", subtype="VOLUNTARY",
                                      signed_transaction=pki.transaction(otid=otid, txid="t-1", expires_ms=past)))
    acct = _account(bclient)
    assert acct["entitlement"]["active"] is False and acct["entitlement"]["will_renew"] is False


def test_webhook_rejects_bad_signature_and_malformed_body(bclient, pki):
    evil = FakeApplePKI.create("Evil")
    bad = evil.notification("DID_RENEW", signed_transaction=evil.transaction())
    r = _notify(bclient, bad, headers={"Authorization": ""})
    assert r.status_code == 400
    # valid envelope, nested transaction signed by someone else
    mixed = pki.notification("DID_RENEW", signed_transaction=evil.transaction())
    assert _notify(bclient, mixed).status_code == 400
    assert _notify(bclient, pki.notification("DID_RENEW", bundle_id="com.other.app")).status_code == 400
    assert bclient.post("/v1/billing/apple/notifications", json={"nope": 1}).status_code == 400
    assert bclient.post("/v1/billing/apple/notifications", json=[1, 2]).status_code == 400
    with get_sessionmaker()() as s:
        assert s.scalar(select(func.count()).select_from(AppleNotification)) == 0


def test_webhook_ignored_and_unmatched_types_return_200(bclient, pki):
    assert _notify(bclient, pki.notification("TEST")).json()["outcome"] == "ignored"
    assert _notify(bclient, pki.notification("PRICE_INCREASE", signed_transaction=pki.transaction())).json()["outcome"] == "ignored"
    # SUBSCRIBED for a subscription no install has verified yet: acknowledged, picked up later by verify
    r = _notify(bclient, pki.notification("SUBSCRIBED", subtype="INITIAL_BUY",
                                          signed_transaction=pki.transaction(otid="3200000000000001")))
    assert r.status_code == 200 and r.json()["outcome"] == "unmatched"


def test_webhook_is_rate_limited_per_ip(env, fake_redis, enqueued, monkeypatch, pki):
    with _make_client(env, fake_redis, enqueued, monkeypatch, pki, RATE_LIMIT_APPLE_NOTIFICATIONS_PER_MINUTE="2") as c:
        codes = [_notify(c, "x.y.z").status_code for _ in range(3)]
        assert codes == [400, 400, 429]


# ============================================================================ ledger: reserve / 402 / refund
def test_402_insufficient_credits_body_and_no_job_created(bclient, env):
    a = _upload(bclient, env)
    _account(bclient)
    _set_balance("dev", 1)
    assert _edit(bclient, a["id"]).status_code == 202
    r = _edit(bclient, a["id"])
    assert r.status_code == 402
    err = r.json()["error"]
    assert err["code"] == "INSUFFICIENT_CREDITS"
    assert err["details"] == {"needed": 1, "balance": 0}
    assert err["needed"] == 1 and err["balance"] == 0  # mirrored for clients that read them on `error`
    with get_sessionmaker()() as s:
        assert s.scalar(select(func.count()).select_from(Generation)) == 1
        assert s.scalar(select(func.count()).select_from(Project)) == 1  # the rejected edit's project rolled back
    assert _assert_ledger_consistent() == 0


def test_idempotent_replay_does_not_double_charge(bclient, env, enqueued):
    a = _upload(bclient, env)
    r1 = _edit(bclient, a["id"], key="same-key")
    r2 = _edit(bclient, a["id"], key="same-key")
    assert r1.status_code == r2.status_code == 202 and r1.json()["id"] == r2.json()["id"]
    assert r2.headers.get("Idempotent-Replay") == "true"
    assert _account(bclient)["credits"]["balance"] == 2
    assert len([r for r in _ledger_rows() if r.reason == "reserve"]) == 1
    # a replay still works when the balance is now zero (it is not a new charge)
    _set_balance("dev", 0)
    assert _edit(bclient, a["id"], key="same-key").status_code == 202


def test_reserve_then_refund_on_failure_is_idempotent(bclient, env):
    a = _upload(bclient, env)
    gid = _edit(bclient, a["id"]).json()["id"]
    assert _account(bclient)["credits"]["balance"] == 2
    fail = Scripted(lambda ctx: RuntimeResult("failed", error_code="GENERATION_FAILED", detail="boom", provider="x"))
    assert _run(bclient, gid, fail) == "failed"
    assert _account(bclient)["credits"]["balance"] == 3
    # redelivery of the same task / repeated terminal writes: no second refund
    assert _run(bclient, gid, fail) == "already_terminal"
    from server.services import generation_service as gsvc

    with get_sessionmaker()() as s:
        assert gsvc.mark_failed(s, uuid.UUID(gid), "GENERATION_FAILED", "x") is False
    rows = [r for r in _ledger_rows() if r.ref == gid]
    assert sorted((r.reason, r.delta) for r in rows) == [("refund", 1), ("reserve", -1)]
    assert _account(bclient)["ledger"][0]["reason"] == "refund"
    _assert_ledger_consistent()


def test_refund_on_cancel_queued_and_running(bclient, env):
    a = _upload(bclient, env)
    queued = _edit(bclient, a["id"]).json()["id"]
    assert bclient.post(f"/v1/edits/{queued}/cancel").json()["status"] == "cancelled"
    assert bclient.post(f"/v1/edits/{queued}/cancel").status_code == 200  # cancelling twice refunds once
    assert _account(bclient)["credits"]["balance"] == 3

    running = _edit(bclient, a["id"]).json()["id"]

    def cancel_mid_run(ctx: JobContext):
        bclient.post(f"/v1/edits/{running}/cancel")  # running -> cancel_requested (no refund yet)
        assert _account(bclient)["credits"]["balance"] == 2
        abort = ctx.poll()
        return RuntimeResult("aborted", abort=abort, provider="x")

    assert _run(bclient, running, Scripted(cancel_mid_run)) == "cancelled"
    assert _account(bclient)["credits"]["balance"] == 3
    assert len([r for r in _ledger_rows() if r.reason == "refund"]) == 2
    _assert_ledger_consistent()


def test_success_keeps_the_reserve_as_the_charge(bclient, env):
    a = _upload(bclient, env)
    gid = _edit(bclient, a["id"]).json()["id"]
    assert _run(bclient, gid, MockRuntime(0.0)) == "completed"
    assert _account(bclient)["credits"]["balance"] == 2
    assert not [r for r in _ledger_rows() if r.reason == "refund"]


def test_timeout_and_queue_failure_refund(bclient, env, enqueued):
    from server.services import generation_service as gsvc
    from server.services.queue import QueueUnavailable

    a = _upload(bclient, env)
    gid = uuid.UUID(_edit(bclient, a["id"]).json()["id"])
    # hard time limit / lost worker: started long ago, never finished -> reaped as TIMEOUT with refund
    with get_sessionmaker()() as s:
        g = s.get(Generation, gid)
        g.status, g.started_at = "running", utcnow() - timedelta(days=1)
        s.commit()
    assert _account(bclient)["credits"]["balance"] == 3  # GET account reaps this user's stale jobs
    with get_sessionmaker()() as s:
        g = s.get(Generation, gid)
        assert g.status == "failed" and g.error_code == "TIMEOUT"
        assert gsvc.reap_stale_generations(s, bclient.settings) == 0

    # queue down at enqueue: the job fails and is refunded
    def down(_gid):
        raise QueueUnavailable("down")

    bclient.app_.state.enqueue = down
    r = _edit(bclient, a["id"])
    assert r.status_code == 503
    assert _account(bclient)["credits"]["balance"] == 3
    _assert_ledger_consistent()


def test_redelivery_backstop_refunds_a_terminal_job_without_refund(bclient, env):
    a = _upload(bclient, env)
    gid = uuid.UUID(_edit(bclient, a["id"]).json()["id"])
    with get_sessionmaker()() as s:  # e.g. terminal state written by a path that predates billing
        g = s.get(Generation, gid)
        g.status = "failed"
        s.commit()
    assert _account(bclient)["credits"]["balance"] == 2
    assert _run(bclient, gid, MockRuntime(0.0)) == "already_terminal"
    assert _account(bclient)["credits"]["balance"] == 3


def test_text_to_video_generations_are_not_charged(bclient, valid_body):
    assert bclient.post("/v1/generations", json=valid_body).status_code == 202
    assert _account(bclient)["credits"]["balance"] == 3


# ============================================================================ concurrency
def test_parallel_spend_race_only_one_request_gets_the_last_credit(bclient, env):
    """Real threads, separate sessions and connections, one file-backed DB (SQLite here; Postgres with
    TEST_DATABASE_URL). Exactly one of N simultaneous edits may take the last credit."""
    from server.schemas.edit import EditCreate
    from server.services import edit_service as es
    from server.core.errors import AppError

    a = _upload(bclient, env)
    # attach the asset to a project first, so the racing transactions share no row except the balance
    assert _edit(bclient, a["id"]).status_code == 202
    _set_balance("dev", 1)
    n = 8
    barrier = threading.Barrier(n)
    results: list = [None] * n

    def worker(i):
        req = EditCreate(asset_ids=[uuid.UUID(a["id"])], instruction=INSTRUCTION, platform="tiktok", aspect_ratio="9:16")
        barrier.wait()
        try:
            with get_sessionmaker()() as s:
                es.create_edit(s, req, user_id="dev", idempotency_key=f"race-{i}", settings=bclient.settings)
            results[i] = "ok"
        except AppError as exc:
            results[i] = exc.code.value
        except Exception as exc:  # noqa: BLE001
            results[i] = repr(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert results.count("ok") == 1, results
    assert all(r in ("ok", "INSUFFICIENT_CREDITS", "RATE_LIMITED") for r in results), results
    assert _assert_ledger_consistent() == 0
    with get_sessionmaker()() as s:
        assert s.scalar(select(func.count()).select_from(Generation)) == 2
        assert s.scalar(select(func.count()).select_from(CreditLedger).where(CreditLedger.reason == "reserve")) == 2


def test_parallel_reserve_on_the_ledger_alone(bclient):
    """The conditional UPDATE itself (no preceding generation INSERT to serialise writers): 12 threads race for
    5 credits, one credit each. A read-then-write implementation over-spends here even on SQLite."""
    from server.billing import ledger
    from server.core.errors import AppError

    _account(bclient)
    _set_balance("dev", 5)
    n = 12
    barrier = threading.Barrier(n)
    results: list = [None] * n

    def worker(i):
        barrier.wait()
        try:
            with get_sessionmaker()() as s:
                ledger.reserve(s, "dev", [(uuid.uuid4(), 1)], unlimited=False)
                s.commit()
            results[i] = "ok"
        except AppError as exc:
            results[i] = (exc.code.value, exc.details)
        except Exception as exc:  # noqa: BLE001
            results[i] = repr(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert results.count("ok") == 5, results
    assert all(r == "ok" or (r[0] == "INSUFFICIENT_CREDITS" and r[1]["needed"] == 1) for r in results), results
    assert _assert_ledger_consistent() == 0


def test_parallel_free_credit_grant_happens_once(bclient):
    n = 6
    barrier = threading.Barrier(n)
    out = []

    def worker():
        from server.billing import service as billing

        barrier.wait()
        with get_sessionmaker()() as s:
            billing.ensure_account(s, "dev", bclient.settings)
        out.append(1)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(out) == n
    assert _assert_ledger_consistent() == 3


# ============================================================================ variants / unlimited
def test_variants_reserve_all_or_nothing(bclient, env):
    a = _upload(bclient, env)
    eid = _edit(bclient, a["id"]).json()["id"]  # balance 3 -> 2
    r = bclient.post(f"/v1/edits/{eid}/variants", json={"count": 3, "strategy": "hooks"},
                     headers={"Idempotency-Key": "v1"})
    assert r.status_code == 402
    assert r.json()["error"]["details"] == {"needed": 3, "balance": 2}
    with get_sessionmaker()() as s:
        assert s.scalar(select(func.count()).select_from(Generation).where(Generation.kind == "variant")) == 0
    r = bclient.post(f"/v1/edits/{eid}/variants", json={"count": 2, "strategy": "hooks"},
                     headers={"Idempotency-Key": "v2"})
    assert r.status_code == 202 and len(r.json()["items"]) == 2
    again = bclient.post(f"/v1/edits/{eid}/variants", json={"count": 2, "strategy": "hooks"},
                         headers={"Idempotency-Key": "v2"})
    assert again.status_code == 202 and again.headers.get("Idempotent-Replay") == "true"
    assert _account(bclient)["credits"]["balance"] == 0
    assert len([r for r in _ledger_rows() if r.reason == "reserve"]) == 3
    _assert_ledger_consistent()


def test_variants_queue_failure_refunds_every_unenqueued_variant(bclient, env):
    from server.services.queue import QueueUnavailable

    a = _upload(bclient, env)
    eid = _edit(bclient, a["id"]).json()["id"]
    calls = []

    def flaky(gid):
        calls.append(gid)
        if len(calls) > 1:
            raise QueueUnavailable("down")
        return "task"

    bclient.app_.state.enqueue = flaky
    r = bclient.post(f"/v1/edits/{eid}/variants", json={"count": 2, "strategy": "hooks"})
    assert r.status_code == 503
    assert _account(bclient)["credits"]["balance"] == 1  # 3 - edit - first variant (enqueued); second refunded
    with get_sessionmaker()() as s:
        statuses = sorted(s.scalars(select(Generation.status).where(Generation.kind == "variant")))
    assert statuses == ["failed", "queued"]


def test_unlimited_tier_writes_zero_delta_reserves(bclient, env, pki):
    a = _upload(bclient, env)
    body = bclient.post("/v1/billing/verify", json={"signed_transactions": [
        pki.transaction(product_id=ULT_M, otid="4000000000000001")]}).json()
    assert body["entitlement"]["tier"] == "ultimate" and body["credits"]["unlimited"] is True
    _set_balance("dev", 0)
    for _ in range(3):
        assert _edit(bclient, a["id"]).status_code == 202
    eid = _edit(bclient, a["id"]).json()["id"]
    assert bclient.post(f"/v1/edits/{eid}/variants", json={"count": 2, "strategy": "hooks"}).status_code == 202
    reserves = [r for r in _ledger_rows() if r.reason == "reserve"]
    assert len(reserves) == 6 and all(r.delta == 0 for r in reserves)
    assert _account(bclient)["credits"]["balance"] == 0
    assert not [r for r in _ledger_rows() if r.idempotency_key.startswith("grant:")]  # unlimited: no period grant


# ============================================================================ startup / environment safety
def test_production_refuses_unverified_jws_settings(env, monkeypatch):
    from server.api.main import create_app
    from server.core.config import Settings

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ORCHESTRATOR_PROVIDER", "local_edit")
    monkeypatch.setenv("BILLING_ALLOW_XCODE_LOCAL", "true")
    with pytest.raises(ValueError, match="BILLING_ALLOW_XCODE_LOCAL"):
        create_app(Settings(_env_file=None))
    monkeypatch.setenv("BILLING_ALLOW_XCODE_LOCAL", "false")
    for unsigned in ("Xcode", "LocalTesting"):
        monkeypatch.setenv("APPLE_ENVIRONMENT", unsigned)
        with pytest.raises(ValueError, match="APPLE_ENVIRONMENT"):
            create_app(Settings(_env_file=None))
    monkeypatch.setenv("APPLE_ENVIRONMENT", "Production")
    with pytest.raises(ValueError, match="APPLE_APP_APPLE_ID"):
        create_app(Settings(_env_file=None))
    monkeypatch.setenv("APPLE_APP_APPLE_ID", "1234567890")
    create_app(Settings(_env_file=None))  # Production + Sandbox, Apple-signed only


def test_production_environment_also_accepts_sandbox_but_never_xcode(env):
    from server.billing.apple import accepted_environments
    from server.core.config import Settings

    s = Settings(_env_file=None, app_env="production", orchestrator_provider="local_edit",
                 apple_environment="Production", apple_app_apple_id=1)
    assert [e.value for e in accepted_environments(s)] == ["Production", "Sandbox"]
    s = Settings(_env_file=None, app_env="test", billing_allow_xcode_local=True)
    assert [e.value for e in accepted_environments(s)] == ["Sandbox"]  # flag only works in development


def test_xcode_storekit_transactions_only_in_development_with_flag(env, fake_redis, enqueued, monkeypatch, pki):
    xcode_signer = FakeApplePKI.create("Xcode local")  # not chained to any trusted root
    jws = xcode_signer.transaction(environment="Xcode", otid="5000000000000001")
    with _make_client(env, fake_redis, enqueued, monkeypatch, pki, APP_ENV="development",
                      BILLING_ALLOW_XCODE_LOCAL="true") as c:
        body = c.post("/v1/billing/verify", json={"signed_transactions": [jws]}).json()
        assert body["entitlement"]["active"] and body["entitlement"]["environment"] == "Xcode"
        # sandbox purchases still need a real signature in the same configuration
        bad = FakeApplePKI.create("x").transaction(environment="Sandbox", otid="5000000000000002")
        assert c.post("/v1/billing/verify", json={"signed_transactions": [bad]}).status_code == 422
    with _make_client(env, fake_redis, enqueued, monkeypatch, pki, APP_ENV="development",
                      BILLING_ALLOW_XCODE_LOCAL="false") as c:
        assert c.post("/v1/billing/verify", json={"signed_transactions": [jws]}).status_code == 422


# ============================================================================ DELETE /v1/me
def test_delete_me_removes_user_data_keeps_anonymised_accounting(env, fake_redis, enqueued, monkeypatch, pki):
    from server.core import config
    from server.services.storage import LocalStorage

    install = uuid.uuid4()
    with _make_client(env, fake_redis, enqueued, monkeypatch, pki, AUTH_MODE="device_session",
                      DEVICE_AUTH_SECRET="device-session-test-secret-0123456789abcdef") as c:
        token = c.post("/v1/auth/device-session", json={"install_id": str(install)}).json()["access_token"]
        c.headers.update({"Authorization": f"Bearer {token}"})
        other = c.post("/v1/auth/device-session", json={"install_id": str(uuid.uuid4())}).json()["access_token"]

        a = _upload(c, env)
        eid = _edit(c, a["id"]).json()["id"]
        assert _run(c, eid, MockRuntime(0.0)) == "completed"
        style = c.get("/v1/caption-styles/presets").json()["presets"][1]["style"]
        assert c.put("/v1/me/caption-style", json={"style": style}).status_code == 200
        c.post("/v1/billing/verify", json={"signed_transactions": [pki.transaction(otid="6000000000000001")]})
        # another user's data must survive
        c.post("/v1/billing/verify", json={"signed_transactions": [pki.transaction(otid="6000000000000002")]},
               headers={"Authorization": f"Bearer {other}"})

        storage = LocalStorage(config.get_settings().local_storage_path)
        with get_sessionmaker()() as s:
            g = s.get(Generation, uuid.UUID(eid))
            user = g.user_id
            keys = [s.get(Asset, uuid.UUID(a["id"])).storage_key, g.output_storage_key, g.thumbnail_storage_key]
        keys = [k for k in keys if k]
        assert len(keys) >= 2 and all(storage.exists(k) for k in keys)

        r = c.delete("/v1/me")
        assert r.status_code == 204 and r.content == b""
        assert not any(storage.exists(k) for k in keys)
        with get_sessionmaker()() as s:
            for model in (Generation, Asset, Project, UserSettings):
                assert s.scalar(select(func.count()).select_from(model).where(model.user_id == user)) == 0
            assert s.scalar(select(func.count()).select_from(CreditLedger).where(CreditLedger.user_id == user)) == 0
            assert s.scalar(select(func.count()).select_from(Purchase).where(Purchase.user_id == user)) == 0
            anon_purchase = s.scalar(select(Purchase).where(Purchase.original_transaction_id == "6000000000000001"))
            assert anon_purchase.user_id.startswith("deleted:")
            anon_rows = list(s.scalars(select(CreditLedger).where(CreditLedger.user_id == anon_purchase.user_id)))
            assert {r.reason for r in anon_rows} >= {"grant_period", "reserve"}
            assert not any(user in (r.idempotency_key or "") for r in anon_rows)
            assert s.get(UserCreditBalance, anon_purchase.user_id).balance == sum(r.delta for r in anon_rows)
            assert s.get(SessionRevocation, user) is not None
            # the other user is untouched
            assert s.scalar(select(Purchase).where(Purchase.original_transaction_id == "6000000000000002")).user_id.startswith("device:")

        # the device session is revoked...
        assert c.get("/v1/me/account").status_code == 401
        assert c.get("/v1/me/account", headers={"Authorization": f"Bearer {other}"}).status_code == 200
        # ...and the install can start over as a fresh, empty account
        fresh = c.post("/v1/auth/device-session", json={"install_id": str(install)}).json()["access_token"]
        acct = c.get("/v1/me/account", headers={"Authorization": f"Bearer {fresh}"}).json()
        assert acct["entitlement"]["active"] is False and len(acct["ledger"]) == 1
        assert c.get("/v1/projects", headers={"Authorization": f"Bearer {fresh}"}).json()["items"] == []


def test_delete_me_requires_auth(bclient):
    assert bclient.delete("/v1/me", headers={"Authorization": ""}).status_code == 401
