"""Offline verification of StoreKit 2 / App Store Server Notification V2 JWS with Apple's official
``app-store-server-library`` (MIT). No App Store Server API key and no Apple API call is involved; the only network
access is the library's optional OCSP revocation check (``APPLE_ENABLE_ONLINE_CHECKS``, default on in production).

Each library ``SignedDataVerifier`` accepts exactly one environment, so we hold one per accepted environment:

- APPLE_ENVIRONMENT=Production -> Production, then Sandbox (App Review / TestFlight purchase in the sandbox)
- APPLE_ENVIRONMENT=Sandbox    -> Sandbox
- development + BILLING_ALLOW_XCODE_LOCAL=true -> also Xcode. Xcode StoreKit-testing transactions are signed by a
  local Xcode certificate, so the library decodes them WITHOUT signature verification (documented library behaviour
  for Environment.XCODE). ``Settings.assert_billing_safe`` refuses this outside development.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import structlog
from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier, VerificationException, VerificationStatus

from server.core.config import Settings

log = structlog.get_logger(__name__)

AUTO_RENEWABLE = "Auto-Renewable Subscription"


class InvalidSignedData(Exception):
    def __init__(self, reason: str, retryable: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


class BillingUnavailable(Exception):
    """The verifier cannot be built (e.g. missing root certificates). Fail closed."""


def ms_to_dt(ms: int | None) -> datetime | None:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if ms is not None else None


@dataclass(frozen=True)
class VerifiedTransaction:
    original_transaction_id: str
    transaction_id: str
    product_id: str
    bundle_id: str
    environment: str
    type: str | None
    purchase_date: datetime | None
    expires_ms: int | None
    revocation_date: datetime | None
    revocation_reason: int | None

    @property
    def expires_date(self) -> datetime | None:
        return ms_to_dt(self.expires_ms)


@dataclass(frozen=True)
class VerifiedRenewal:
    original_transaction_id: str | None
    auto_renew: bool | None
    in_billing_retry: bool | None
    grace_period_expires_at: datetime | None


@dataclass(frozen=True)
class VerifiedNotification:
    notification_uuid: str
    notification_type: str
    subtype: str | None
    environment: str | None
    signed_transaction_info: str | None
    signed_renewal_info: str | None


def _env_value(v) -> str | None:
    if v is None:
        return None
    return v.value if hasattr(v, "value") else str(v)


def accepted_environments(settings: Settings) -> list[Environment]:
    primary = Environment(settings.apple_environment)
    envs = [primary]
    if primary == Environment.PRODUCTION:
        envs.append(Environment.SANDBOX)
    if settings.xcode_transactions_allowed and Environment.XCODE not in envs:
        envs.append(Environment.XCODE)
    if settings.app_env != "development":
        envs = [e for e in envs if e in (Environment.PRODUCTION, Environment.SANDBOX)]  # belt and braces
    return envs


def load_root_certificates(directory: Path) -> list[bytes]:
    certs = [p.read_bytes() for p in sorted(Path(directory).glob("*.cer"))]
    if not certs:
        raise BillingUnavailable("no Apple root certificates found")
    return certs


class AppleVerifier:
    def __init__(self, settings: Settings, root_certificates: list[bytes] | None = None):
        settings.assert_billing_safe()
        roots = root_certificates if root_certificates is not None else load_root_certificates(settings.apple_root_certs_dir)
        self.bundle_id = settings.apple_bundle_id
        self._verifiers = [
            SignedDataVerifier(roots, settings.apple_online_checks, env, settings.apple_bundle_id,
                               settings.apple_app_apple_id)
            for env in accepted_environments(settings)
        ]

    def _first(self, method: str, jws: str):
        if not isinstance(jws, str) or not jws or len(jws) > 64 * 1024:
            raise InvalidSignedData("malformed")
        failures: list[VerificationStatus] = []
        for verifier in self._verifiers:
            try:
                return getattr(verifier, method)(jws)
            except VerificationException as exc:
                failures.append(exc.status)
            except Exception:  # cattrs structure errors on garbage payloads, etc.
                failures.append(VerificationStatus.VERIFICATION_FAILURE)
        # Report the most specific failure: a signature/identity failure beats "wrong environment".
        specific = [s for s in failures if s != VerificationStatus.INVALID_ENVIRONMENT] or failures
        status = specific[0] if specific else VerificationStatus.VERIFICATION_FAILURE
        raise InvalidSignedData(status.name, retryable=status == VerificationStatus.RETRYABLE_VERIFICATION_FAILURE)

    def transaction(self, jws: str) -> VerifiedTransaction:
        t = self._first("verify_and_decode_signed_transaction", jws)
        if not t.originalTransactionId or not t.transactionId or not t.productId:
            raise InvalidSignedData("incomplete transaction")
        return VerifiedTransaction(
            original_transaction_id=str(t.originalTransactionId), transaction_id=str(t.transactionId),
            product_id=t.productId, bundle_id=t.bundleId, environment=_env_value(t.environment) or "",
            type=_env_value(t.type) or t.rawType, purchase_date=ms_to_dt(t.purchaseDate),
            expires_ms=t.expiresDate, revocation_date=ms_to_dt(t.revocationDate),
            revocation_reason=t.rawRevocationReason,
        )

    def renewal(self, jws: str) -> VerifiedRenewal:
        r = self._first("verify_and_decode_renewal_info", jws)
        status = r.rawAutoRenewStatus
        return VerifiedRenewal(
            original_transaction_id=r.originalTransactionId,
            auto_renew=None if status is None else int(status) == 1,
            in_billing_retry=r.isInBillingRetryPeriod,
            grace_period_expires_at=ms_to_dt(r.gracePeriodExpiresDate),
        )

    def notification(self, jws: str) -> VerifiedNotification:
        n = self._first("verify_and_decode_notification", jws)
        if not n.notificationUUID:
            raise InvalidSignedData("notification without UUID")
        data = n.data
        return VerifiedNotification(
            notification_uuid=str(n.notificationUUID)[:64],
            notification_type=_env_value(n.notificationType) or n.rawNotificationType or "UNKNOWN",
            subtype=_env_value(n.subtype) or n.rawSubtype,
            environment=_env_value(data.environment) if data else None,
            signed_transaction_info=data.signedTransactionInfo if data else None,
            signed_renewal_info=data.signedRenewalInfo if data else None,
        )


def build_apple_verifier(settings: Settings) -> AppleVerifier:
    return AppleVerifier(settings)
