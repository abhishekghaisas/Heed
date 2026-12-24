import json

from sqlalchemy import select

from heed.db import RingAccount, User
from tests.conftest import link_params


def exchange(client, code="good-code", client_id="cid"):
    return client.post("/ring/token-exchange", data={"code": code, "client_id": client_id})


def accounts(app):
    with app.state.SessionLocal() as db:
        return list(db.scalars(select(RingAccount)))


def test_token_exchange_stores_unclaimed_encrypted(client, app, fake):
    assert exchange(client).status_code == 200
    (a,) = accounts(app)
    assert a.ring_account_id == fake.account_id and a.status == "unclaimed"
    assert "a0" != a.access_token_enc and app.state.cipher.decrypt(a.access_token_enc) == "a0"
    assert app.state.cipher.decrypt(a.refresh_token_enc) == "r0"


def test_token_exchange_is_form_encoded_with_required_headers(client, fake):
    exchange(client)
    method, url, body, headers = fake.calls[0]
    assert url == "https://oauth.ring.com/oauth/token"
    assert headers["content-type"].startswith("application/x-www-form-urlencoded")
    assert "grant_type=authorization_code" in body and "code=good-code" in body
    assert headers["user-agent"] == "Heed/0.1" and "hardware_id" in headers


def test_token_exchange_order_code_then_users_me(client, fake):
    exchange(client)
    assert [c[1].rsplit("/", 1)[-1] for c in fake.calls] == ["token", "me"]


def test_token_exchange_failure_is_non_2xx_and_stores_nothing(client, app):
    assert exchange(client, code="bad").status_code == 502
    assert accounts(app) == []


def test_token_exchange_wrong_client_id(client, app, fake):
    assert exchange(client, client_id="other").status_code == 400
    assert fake.calls == []


def test_relink_keeps_one_row_newest_tokens(client, app, fake):
    exchange(client)
    fake.valid_codes.add("code2")
    exchange(client, code="code2")
    assert len(accounts(app)) == 1


def test_full_link_flow_claims_and_posts_then_patches(client, app, fake):
    exchange(client)
    r = client.get("/ring/link", params=link_params())
    assert r.status_code == 303 and r.headers["location"] == "/welcome"
    posts = [c for c in fake.calls if c[0] == "POST" and c[1].endswith("app-integrations")]
    patches = [c for c in fake.calls if c[0] == "PATCH"]
    assert len(posts) == 1 and len(patches) == 1
    sent = json.loads(posts[0][2])
    assert sent["account_identifier"] == "j***e@example.com"  # masked, server-derived
    assert json.loads(patches[0][2])["status"] == "completed"
    assert posts[0][3]["authorization"] == "Bearer a0"
    (a,) = accounts(app)
    assert a.status == "claimed" and a.user_id is not None
    with app.state.SessionLocal() as db:
        assert db.scalar(select(User)).email == "jane.doe@example.com"
    assert client.get("/welcome").status_code == 200  # session cookie set


def test_nonce_passed_through_unchanged(client, fake):
    exchange(client)
    p = link_params()
    client.get("/ring/link", params=p)
    post = next(c for c in fake.calls if c[0] == "POST" and c[1].endswith("app-integrations"))
    assert json.loads(post[2])["nonce"] == p["nonce"]


def test_link_rejects_stale_time(client, fake):
    exchange(client)
    n = len(fake.calls)
    assert client.get("/ring/link", params=link_params(age_s=601)).status_code == 400
    assert len(fake.calls) == n


def test_link_rejects_future_time(client, fake):
    exchange(client)
    assert client.get("/ring/link", params=link_params(age_s=-120)).status_code == 400


def test_link_rejects_wrong_nonce_and_missing_params(client, fake):
    exchange(client)
    p = link_params()
    assert client.get("/ring/link", params={**p, "nonce": "AAAA"}).status_code == 400
    assert client.get("/ring/link").status_code == 400


def test_link_cannot_be_replayed_after_claim(client, fake):
    exchange(client)
    p = link_params()
    assert client.get("/ring/link", params=p).status_code == 303
    assert client.get("/ring/link", params=p).status_code == 400  # no longer unclaimed


def test_link_matches_correct_account_among_several(client, app, fake):
    exchange(client)
    fake.account_id = "ava1.ring.account.OTHER"
    fake.valid_codes.add("c2")
    exchange(client, code="c2")
    assert len(accounts(app)) == 2
    assert client.get("/ring/link", params=link_params("ava1.ring.account.OTHER")).status_code == 303
    claimed = {a.ring_account_id: a.status for a in accounts(app)}
    assert claimed == {"ava1.ring.account.ABC123": "unclaimed", "ava1.ring.account.OTHER": "claimed"}


def test_link_failure_from_ring_does_not_claim(client, app, fake):
    exchange(client)
    fake.integration_status = 400
    assert client.get("/ring/link", params=link_params()).status_code == 502
    assert accounts(app)[0].status == "unclaimed"
