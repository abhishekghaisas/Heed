import hashlib
import hmac

from heed.security import TokenCipher, compute_nonce, link_is_fresh, mask_email, nonce_matches, verify_signature
from cryptography.fernet import Fernet

K = "k"
BODY = b'{"meta":{"request_id":"r1"}}'


def sig(body=BODY, key=K):
    return hmac.new(key.encode(), body, hashlib.sha256).hexdigest()


def test_signature_with_and_without_prefix():
    assert verify_signature(K, BODY, "sha256=" + sig())
    assert verify_signature(K, BODY, sig())


def test_signature_rejects_tampering_missing_wrong_key():
    assert not verify_signature(K, BODY + b" ", "sha256=" + sig())
    assert not verify_signature(K, BODY, None)
    assert not verify_signature(K, BODY, "")
    assert not verify_signature(K, BODY, "sha256=" + sig(key="other"))


def test_nonce_deterministic_and_unpadded():
    n = compute_nonce(K, "1700000000000", "acct")
    assert n == compute_nonce(K, 1700000000000, "acct")
    assert "=" not in n and "+" not in n and "/" not in n
    assert n != compute_nonce(K, "1700000000001", "acct")
    assert n != compute_nonce(K, "1700000000000", "acct2")
    assert nonce_matches(n, n) and not nonce_matches(n, n[:-1] + "x")


def test_freshness_window():
    now = 1_700_000_000_000
    kw = dict(max_age_s=600, future_skew_s=5, now_ms=now)
    assert link_is_fresh(now - 1000, **kw)
    assert link_is_fresh(now - 600_000, **kw)
    assert not link_is_fresh(now - 601_000, **kw)
    assert not link_is_fresh(now + 60_000, **kw)  # future
    assert not link_is_fresh("garbage", **kw)


def test_cipher_roundtrip():
    c = TokenCipher(Fernet.generate_key().decode())
    enc = c.encrypt("secret-token")
    assert enc != "secret-token" and c.decrypt(enc) == "secret-token"


def test_mask_email():
    assert mask_email("user@example.com") == "u***r@example.com"
    assert mask_email("ab@example.com") == "a***@example.com"
