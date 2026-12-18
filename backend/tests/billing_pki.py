"""A throwaway test PKI shaped like Apple's (root -> intermediate -> leaf, with Apple's marker OIDs) so App Store JWS
can be signed locally and verified by the real ``SignedDataVerifier``. No Apple network, no Apple key."""

from __future__ import annotations

import base64
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

LEAF_OID = "1.2.840.113635.100.6.11.1"  # Apple: App Store receipt signing
INTERMEDIATE_OID = "1.2.840.113635.100.6.2.1"  # Apple: WWDR intermediate marker

BUNDLE_ID = "com.adcut.app"
DAY_MS = 24 * 3600 * 1000


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _cert(subject_key, subject_cn, issuer_key, issuer_cn, *, ca: bool, marker_oid: str | None):
    now = datetime.now(timezone.utc)
    b = (x509.CertificateBuilder().subject_name(_name(subject_cn)).issuer_name(_name(issuer_cn))
         .public_key(subject_key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - timedelta(days=30)).not_valid_after(now + timedelta(days=3650))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=not ca, content_commitment=False, key_encipherment=False,
                                      data_encipherment=False, key_agreement=False, key_cert_sign=ca, crl_sign=ca,
                                      encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(subject_key.public_key()), critical=False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False))
    if marker_oid:
        b = b.add_extension(x509.UnrecognizedExtension(x509.ObjectIdentifier(marker_oid), b"\x05\x00"), critical=False)
    return b.sign(issuer_key, hashes.SHA256())


def _der(cert) -> bytes:
    return cert.public_bytes(serialization.Encoding.DER)


@dataclass
class FakeApplePKI:
    root_der: bytes
    x5c: list[str]
    leaf_key_pem: bytes

    @classmethod
    def create(cls, name: str = "Test") -> "FakeApplePKI":
        root_key = ec.generate_private_key(ec.SECP256R1())
        inter_key = ec.generate_private_key(ec.SECP256R1())
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        root = _cert(root_key, f"{name} Root CA", root_key, f"{name} Root CA", ca=True, marker_oid=None)
        inter = _cert(inter_key, f"{name} Intermediate", root_key, f"{name} Root CA", ca=True, marker_oid=INTERMEDIATE_OID)
        leaf = _cert(leaf_key, f"{name} Signing", inter_key, f"{name} Intermediate", ca=False, marker_oid=LEAF_OID)
        pem = leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption())
        return cls(root_der=_der(root), x5c=[base64.b64encode(_der(c)).decode() for c in (leaf, inter, root)],
                   leaf_key_pem=pem)

    def sign(self, payload: dict) -> str:
        return jwt.encode(payload, self.leaf_key_pem, algorithm="ES256", headers={"x5c": self.x5c})

    # ------------------------------------------------------------------ payload builders
    def transaction(self, *, product_id: str = "com.adcut.app.pro.monthly", otid: str = "1000000000000001",
                    txid: str | None = None, expires_ms: int | None = None, environment: str = "Sandbox",
                    bundle_id: str = BUNDLE_ID, revoked: bool = False, type_: str = "Auto-Renewable Subscription") -> str:
        return self.sign(transaction_payload(product_id=product_id, otid=otid, txid=txid, expires_ms=expires_ms,
                                             environment=environment, bundle_id=bundle_id, revoked=revoked, type_=type_))

    def renewal(self, *, otid: str = "1000000000000001", auto_renew: bool = True, billing_retry: bool = False,
                grace_ms: int | None = None, environment: str = "Sandbox",
                product_id: str = "com.adcut.app.pro.monthly") -> str:
        p = {"originalTransactionId": otid, "autoRenewProductId": product_id, "productId": product_id,
             "autoRenewStatus": 1 if auto_renew else 0, "isInBillingRetryPeriod": billing_retry,
             "environment": environment, "signedDate": now_ms()}
        if grace_ms is not None:
            p["gracePeriodExpiresDate"] = grace_ms
        return self.sign(p)

    def notification(self, notification_type: str, *, signed_transaction: str | None = None,
                     signed_renewal: str | None = None, subtype: str | None = None, uuid_: str | None = None,
                     environment: str = "Sandbox", bundle_id: str = BUNDLE_ID) -> str:
        data = {"bundleId": bundle_id, "environment": environment, "bundleVersion": "1"}
        if signed_transaction:
            data["signedTransactionInfo"] = signed_transaction
        if signed_renewal:
            data["signedRenewalInfo"] = signed_renewal
        p = {"notificationType": notification_type, "notificationUUID": uuid_ or str(uuid.uuid4()), "data": data,
             "version": "2.0", "signedDate": now_ms()}
        if subtype:
            p["subtype"] = subtype
        return self.sign(p)


def now_ms() -> int:
    return int(time.time() * 1000)


def transaction_payload(*, product_id, otid, txid=None, expires_ms=None, environment="Sandbox", bundle_id=BUNDLE_ID,
                        revoked=False, type_="Auto-Renewable Subscription") -> dict:
    now = now_ms()
    p = {
        "originalTransactionId": otid, "transactionId": txid or f"{otid}-{expires_ms or now}",
        "bundleId": bundle_id, "productId": product_id, "subscriptionGroupIdentifier": "21000000",
        "purchaseDate": now - DAY_MS, "originalPurchaseDate": now - DAY_MS,
        "expiresDate": expires_ms if expires_ms is not None else now + 30 * DAY_MS,
        "quantity": 1, "type": type_, "inAppOwnershipType": "PURCHASED", "signedDate": now,
        "environment": environment, "transactionReason": "PURCHASE", "storefront": "USA", "storefrontId": "143441",
    }
    if revoked:
        p["revocationDate"] = now
        p["revocationReason"] = 0
    return p
