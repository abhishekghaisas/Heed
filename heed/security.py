"""Crypto helpers: webhook signatures, account-link nonces, token encryption."""
import base64
import hashlib
import hmac
import time

from cryptography.fernet import Fernet


def verify_signature(key: str, raw_body: bytes, header: str | None) -> bool:
    """Verify Ring's X-Signature (``sha256=<hexdigest>``) over the RAW body bytes."""
    if not header:
        return False
    received = header.strip()
    if received.lower().startswith("sha256="):
        received = received[7:]
    expected = hmac.new(key.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, received.lower())


def compute_nonce(key: str, time_ms: str | int, ring_account_id: str) -> str:
    """base64url(HMAC_SHA256(key, "<time>:<account_id>")) without padding."""
    digest = hmac.new(key.encode(), f"{time_ms}:{ring_account_id}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def nonce_matches(expected: str, received: str) -> bool:
    return hmac.compare_digest(expected.encode(), received.encode())


def link_is_fresh(time_ms: str | int, *, max_age_s: int, future_skew_s: int, now_ms: int | None = None) -> bool:
    """Reject links older than max_age_s or timestamped in the future."""
    try:
        t = int(time_ms)
    except (TypeError, ValueError):
        return False
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    age_s = (now - t) / 1000
    return -future_skew_s <= age_s <= max_age_s


class TokenCipher:
    """Encrypts tokens at rest."""

    def __init__(self, key: str):
        self._f = Fernet(key.encode())

    def encrypt(self, plaintext: str) -> str:
        return self._f.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        return self._f.decrypt(ciphertext.encode()).decode()


def mask_email(email: str) -> str:
    """u***r@example.com — what we send Ring as account_identifier."""
    local, _, domain = email.partition("@")
    if len(local) <= 2:
        masked = local[:1] + "***"
    else:
        masked = local[0] + "***" + local[-1]
    return f"{masked}@{domain}"
