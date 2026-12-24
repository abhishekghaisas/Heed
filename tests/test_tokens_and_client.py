from datetime import timedelta

import pytest

from heed.db import RingAccount, utcnow
from heed.ring_client import RingAuthError
from heed.tokens import get_access_token, refresh_all_due
from tests.conftest import link_params


@pytest.fixture
def acct_id(client, app, fake):
    client.post("/ring/token-exchange", data={"code": "good-code", "client_id": "cid"})
    return 1


def load(app, db):
    return db.get(RingAccount, 1)


def test_fresh_token_not_refreshed(app, ring, fake, acct_id):
    with app.state.SessionLocal() as db:
        a = load(app, db)
        assert get_access_token(db, app.state.cipher, ring, a) == "a0"
    assert fake.refresh_n == 0


def test_expiring_token_refreshes_and_rotates_both(app, ring, fake, acct_id):
    with app.state.SessionLocal() as db:
        a = load(app, db)
        a.access_expires_at = utcnow() + timedelta(seconds=60)
        db.commit()
        assert get_access_token(db, app.state.cipher, ring, a) == "a1"
        db.refresh(a)
        assert app.state.cipher.decrypt(a.refresh_token_enc) == "r1"  # rotated refresh token stored
        assert app.state.cipher.decrypt(a.access_token_enc) == "a1"
        # next call uses the stored pair; no second refresh
        assert get_access_token(db, app.state.cipher, ring, a) == "a1"
    assert fake.refresh_n == 1


def test_dead_refresh_token_flags_relink(app, ring, fake, acct_id):
    fake.refresh_fails = True
    with app.state.SessionLocal() as db:
        a = load(app, db)
        a.access_expires_at = utcnow() - timedelta(hours=1)
        db.commit()
        with pytest.raises(RingAuthError):
            get_access_token(db, app.state.cipher, ring, a)
        db.refresh(a)
        assert a.needs_relink is True


def test_refresh_all_due_skips_flagged_and_counts(app, ring, fake, acct_id):
    with app.state.SessionLocal() as db:
        assert refresh_all_due(db, app.state.cipher, ring) == {"ok": 1, "failed": 0}
        assert fake.refresh_n == 1  # access token (4h) is within the 6h window


def test_429_backoff_honours_retry_after(app, ring, fake, sleeps):
    fake.retry_429_once = True
    ts = ring.exchange_code("good-code")
    assert ts.access_token == "a0" and sleeps == [1.0]
