# Apple root certificates (public)

Trust anchors for offline verification of StoreKit 2 transactions and App Store Server Notifications V2 with
Apple's `app-store-server-library` (`SignedDataVerifier`). Public certificates: safe to commit.

| File | Source | SHA-256 fingerprint (DER) | Validity |
|---|---|---|---|
| `AppleRootCA-G3.cer` | https://www.apple.com/certificateauthority/AppleRootCA-G3.cer | `63:34:3A:BF:B8:9A:6A:03:EB:B5:7E:9B:3F:5F:A7:BE:7C:4F:5C:75:6F:30:17:B3:A8:C4:88:C3:65:3E:91:79` | 2014-04-30 to 2039-04-30 |

Downloaded 2026-12-18 from apple.com/certificateauthority. Subject and issuer: `CN=Apple Root CA - G3, OU=Apple
Certification Authority, O=Apple Inc., C=US` (self-signed, ECDSA P-384).

Only G3 is shipped: App Store JWS (transactions, renewal info, notifications) chain to Apple Root CA - G3, and the
library accepts any list of roots, so trusting the older G2 / Apple Inc. roots would only widen the trust set.

Verify a file:

    openssl x509 -inform DER -in AppleRootCA-G3.cer -noout -subject -fingerprint -sha256

Every `*.cer` in this directory is loaded as a trusted root (`APPLE_ROOT_CERTS_DIR`). Do not add test certificates here;
the tests mint their own throwaway PKI (`tests/billing_pki.py`).
