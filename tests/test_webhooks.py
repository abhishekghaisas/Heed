import hashlib
import hmac
import json

from sqlalchemy import select

from heed.db import WebhookEvent
from tests.conftest import KEY


def event(request_id="req-1", etype="motion_detected"):
    return {"meta": {"version": "1.1", "time": "2026-12-15T00:00:00Z", "request_id": request_id,
                     "account_id": "ava1.ring.account.ABC123"},
            "data": {"id": "x", "type": etype, "attributes": {"source": "ava1.ring.device.D1",
                     "source_type": "device", "timestamp": "2026-12-15T00:00:00Z", "sub_type": "human"}}}


def post(client, body: bytes, sig=None):
    s = sig if sig is not None else "sha256=" + hmac.new(KEY.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/webhooks/ring", content=body, headers={"X-Signature": s, "Content-Type": "application/json"})


def rows(app):
    with app.state.SessionLocal() as db:
        return list(db.scalars(select(WebhookEvent)))


def test_valid_event_persisted(client, app):
    r = post(client, json.dumps(event()).encode())
    assert r.status_code == 200
    (row,) = rows(app)
    assert row.request_id == "req-1" and row.event_type == "motion_detected"
    assert row.device_id == "ava1.ring.device.D1" and row.processed_at is None


def test_bad_signature_rejected_and_not_stored(client, app):
    assert post(client, json.dumps(event()).encode(), sig="sha256=deadbeef").status_code == 401
    assert rows(app) == []


def test_signature_checked_on_raw_bytes_not_reserialised(client, app):
    # Odd spacing: re-serialising would change the bytes and break the HMAC.
    raw = b'{ "meta" : {"request_id":"r9","account_id":"a"} , "data":{"type":"button_press","attributes":{"source":"d"}} }'
    assert post(client, raw).status_code == 200
    assert rows(app)[0].event_type == "button_press"


def test_duplicate_request_id_stored_once_and_still_200(client, app):
    body = json.dumps(event()).encode()
    assert post(client, body).status_code == 200
    assert post(client, body).status_code == 200
    assert len(rows(app)) == 1


def test_malformed_payload_400(client):
    assert post(client, b'{"nope": 1}').status_code == 400
    assert post(client, b"not json").status_code == 400
