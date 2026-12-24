"""Token storage and refresh. Refresh tokens ROTATE: always persist the new pair."""
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import RingAccount, utcnow
from .ring_client import RingAuthError, RingClient, RingTokenRejected, TokenSet
from .security import TokenCipher

_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


def save_tokens(db: Session, cipher: TokenCipher, ring_account_id: str, ts: TokenSet, *, status: str | None = None,
                hardware_id: str | None = None) -> RingAccount:
    """Insert or update the token pair for an account (newest pair wins)."""
    acct = db.scalar(select(RingAccount).where(RingAccount.ring_account_id == ring_account_id))
    expires = utcnow() + timedelta(seconds=ts.expires_in)
    if acct is None:
        acct = RingAccount(
            ring_account_id=ring_account_id,
            access_token_enc=cipher.encrypt(ts.access_token),
            refresh_token_enc=cipher.encrypt(ts.refresh_token),
            access_expires_at=expires,
            scope=ts.scope,
            status=status or "unclaimed",
        )
        if hardware_id:
            acct.hardware_id = hardware_id
        db.add(acct)
    else:
        acct.access_token_enc = cipher.encrypt(ts.access_token)
        acct.refresh_token_enc = cipher.encrypt(ts.refresh_token)
        acct.access_expires_at = expires
        acct.scope = ts.scope
        acct.needs_relink = False
        if status:
            acct.status = status
    db.commit()
    return acct


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def get_access_token(db: Session, cipher: TokenCipher, ring: RingClient, acct: RingAccount, *, margin_s: int = 300, force: bool = False) -> str:
    """Return a valid access token, refreshing (under a per-account lock) if needed.

    Raises RingAuthError (and flags needs_relink) if the refresh token is dead.
    """
    with _locks[acct.ring_account_id]:
        db.refresh(acct)  # another thread may have refreshed while we waited
        fresh_enough = _aware(acct.access_expires_at) - utcnow() > timedelta(seconds=margin_s)
        if fresh_enough and not force:
            return cipher.decrypt(acct.access_token_enc)
        try:
            ts = ring.refresh(cipher.decrypt(acct.refresh_token_enc), acct.hardware_id)
        except RingAuthError:
            acct.needs_relink = True
            db.commit()
            raise
        save_tokens(db, cipher, acct.ring_account_id, ts)
        return ts.access_token


def refresh_all_due(db: Session, cipher: TokenCipher, ring: RingClient, *, within_s: int = 6 * 3600) -> dict:
    """Daily job: keep refresh tokens alive (they expire after ~30 days of disuse)."""
    done = failed = 0
    for acct in db.scalars(select(RingAccount).where(RingAccount.needs_relink.is_(False))):
        try:
            get_access_token(db, cipher, ring, acct, margin_s=within_s)
            done += 1
        except Exception:  # one bad account must not stop the loop; never log tokens
            failed += 1
    return {"ok": done, "failed": failed}


def ring_call(db: Session, cipher: TokenCipher, ring: RingClient, acct: RingAccount, fn, *, margin_s: int = 300):
    """Run ``fn(access_token, hardware_id)``. On 401/403 refresh ONCE and retry (Ring: 403 = expired token).

    If the retry is also rejected the link is dead: flag needs_relink and re-raise.
    """
    token = get_access_token(db, cipher, ring, acct, margin_s=margin_s)
    try:
        return fn(token, acct.hardware_id)
    except RingTokenRejected:
        token = get_access_token(db, cipher, ring, acct, margin_s=margin_s, force=True)
        try:
            return fn(token, acct.hardware_id)
        except RingTokenRejected:
            acct.needs_relink = True
            db.commit()
            raise