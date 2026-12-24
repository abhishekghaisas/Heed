import json

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from heed.channels import Message, SmsChannel
from heed.db import (Alert, ChannelTest, DeletionAudit, Device, Person, RingAccount, User, WebhookEvent)
from heed.devices import poll_status, sync_devices
from heed.vision import ClaudeVision
from tests.conftest import link_params
from tests.test_worker_health import store, wh


def signed_in(app, fake, account_id="ava1.ring.account.ABC123", email="jane.doe@example.com"):
    fake.account_id, fake.email = account_id, email
    fake.valid_codes.add("good-code")
    c = TestClient(app, follow_redirects=False)
    assert c.post("/ring/token-exchange", data={"code": "good-code", "client_id": "cid"}).status_code == 200
    assert c.get("/ring/link", params=link_params(account_id)).status_code == 303
    return c


def test_api_requires_sign_in(app2):
    c = TestClient(app2)
    for path in ("/api/people", "/api/devices", "/api/alerts", "/api/activity"):
        assert c.get(path).status_code == 401


def test_setup_flow_person_device_perception_test(app2, fake, chan):
    c = signed_in(app2, fake)
    assert c.put("/api/me", json={"phone": "+15550001111"}).status_code == 200
    assert c.put("/api/me", json={"phone": "555-1111"}).status_code == 422  # must be E.164
    pid = c.post("/api/people", json={"name": "Maria", "channels": [{"type": "log", "to": "+1555", "label": "Phone"}]}).json()["id"]

    with app2.state.SessionLocal() as db:  # worker would normally sync devices
        acct = db.scalar(select(RingAccount))
        sync_devices(db, app2.state.cipher, app2.state.ring, acct)
    dev = c.get("/api/devices").json()[0]
    assert dev["label"] == "Front door"
    assert c.patch(f"/api/devices/{dev['id']}", json={"person_id": pid, "cooldown_s": 30}).status_code == 200

    t = c.post(f"/api/people/{pid}/channels/0/test").json()
    assert t["sent"] is True and "test from Heed" in chan.sent[-1][1].text
    assert c.post(f"/api/tests/{t['test_id']}/noticed", json={"noticed": False}).status_code == 200
    assert c.get(f"/api/people/{pid}/tests").json()[0]["noticed"] is False
    assert c.post(f"/api/people/{pid}/channels/9/test").status_code == 404


def test_caregivers_cannot_touch_each_others_data(app2, fake, chan, world):
    c = signed_in(app2, fake, "ava1.ring.account.USERB", "b@example.com")  # a different caregiver
    # 'world' fixture created user A's person/device
    assert c.get("/api/people").json() == []
    assert c.put(f"/api/people/{world['person']}", json={"name": "hijack"}).status_code == 404
    assert c.patch(f"/api/devices/{world['device']}", json={"label": "x"}).status_code == 404
    assert c.post(f"/api/people/{world['person']}/channels/0/test").status_code == 404


def test_cannot_assign_device_to_someone_elses_person(app2, fake, chan, world):
    c = signed_in(app2, fake, "ava1.ring.account.USERB", "b@example.com")
    with app2.state.SessionLocal() as db:
        sync_devices(db, app2.state.cipher, app2.state.ring, db.scalar(select(RingAccount).where(RingAccount.user_id != world["user"])))
    dev = c.get("/api/devices").json()[0]
    assert c.patch(f"/api/devices/{dev['id']}", json={"person_id": world["person"]}).status_code == 404


def test_delete_account_removes_everything_and_leaves_count_only_audit(app2, fake, chan):
    c = signed_in(app2, fake)
    pid = c.post("/api/people", json={"name": "Maria", "channels": [{"type": "log", "to": "+1555"}]}).json()["id"]
    with app2.state.SessionLocal() as db:
        acct = db.scalar(select(RingAccount))
        dev = sync_devices(db, app2.state.cipher, app2.state.ring, acct)[0]
        dev.person_id = pid
        db.commit()
    store(app2, wh("w1", "button_press"))
    from heed.worker import process_events
    from tests.conftest import make_runtime
    with app2.state.SessionLocal() as db:
        process_events(db, make_runtime(app2))
        assert db.scalar(select(Alert)) is not None
    r = c.post("/api/account/delete").json()
    assert r["deleted"] is True and "Ring app" in r["note"]
    with app2.state.SessionLocal() as db:
        for model in (User, RingAccount, Person, Device, Alert, WebhookEvent, ChannelTest):
            assert db.scalar(select(model)) is None, model.__name__
        audit = db.scalar(select(DeletionAudit))
        assert audit.rows_deleted > 0
    assert c.get("/api/people").status_code == 401  # session cleared


def test_activity_log_records_what_heed_did(app2, fake, chan):
    c = signed_in(app2, fake)
    pid = c.post("/api/people", json={"name": "Maria", "channels": [{"type": "log", "to": "+1555"}]}).json()["id"]
    with app2.state.SessionLocal() as db:
        dev = sync_devices(db, app2.state.cipher, app2.state.ring, db.scalar(select(RingAccount)))[0]
        dev.person_id = pid
        db.commit()
    store(app2, wh("w2", "button_press"))
    from heed.worker import process_events
    from tests.conftest import make_runtime
    with app2.state.SessionLocal() as db:
        process_events(db, make_runtime(app2))
    actions = [a["action"] for a in c.get("/api/activity").json()]
    assert "alert_sent" in actions


def test_sync_devices_marks_missing_not_present_and_parses_status(app2, world, fake, ring):
    fake.devices = [{"id": "dev2", "attributes": {}}]
    with app2.state.SessionLocal() as db:
        acct = db.get(RingAccount, world["acct"])
        sync_devices(db, app2.state.cipher, ring, acct)
        assert db.get(Device, world["device"]).present is False  # dev1 vanished from Ring's list
        dev2 = db.scalar(select(Device).where(Device.device_id == "dev2"))
        fake.status_attrs = {"online": False}
        assert poll_status(db, app2.state.cipher, ring, acct, dev2) is False and dev2.offline_since is not None
        fake.status_attrs = {"weird": 1}
        assert poll_status(db, app2.state.cipher, ring, acct, dev2) is None  # unknown shape: no guessing


def test_sms_channel_reports_unconfigured_instead_of_faking_success(settings):
    assert SmsChannel(settings).send("+1555", Message("hi")).ok is False


def test_sms_channel_request_shape(settings):
    settings.sms_account_sid, settings.sms_auth_token, settings.sms_from_number = "AC1", "tok", "+15550000000"
    seen = {}
    def handler(req):
        seen["url"], seen["body"], seen["auth"] = str(req.url), req.content.decode(), req.headers.get("authorization")
        return httpx.Response(201, json={})
    ch = SmsChannel(settings, http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert ch.send("+15551112222", Message("Alert", ack_url="https://h/ack/x")).ok
    assert "Accounts/AC1/Messages.json" in seen["url"] and "https%3A%2F%2Fh%2Fack%2Fx" in seen["body"] and seen["auth"].startswith("Basic ")


def test_claude_vision_request_shape_and_json_parse(settings):
    settings.vision_api_key = "k"
    seen = {}
    def handler(req):
        seen["h"], seen["b"] = dict(req.headers), json.loads(req.content)
        return httpx.Response(200, json={"content": [{"type": "text", "text": '```json\n{"quality":"clear","summary":"Looks like a box."}\n```'}]})
    v = ClaudeVision(settings, http=httpx.Client(transport=httpx.MockTransport(handler)))
    r = v.describe(b"\xff\xd8img")
    assert r.quality == "clear" and r.summary == "Looks like a box."
    assert seen["h"]["x-api-key"] == "k" and "anthropic-version" in seen["h"]
    assert seen["b"]["model"] == settings.vision_model and seen["b"]["messages"][0]["content"][0]["type"] == "image"


def test_sync_devices_follows_relationships_to_included_status_real_ring_shape(app2, world, fake, ring):
    # included[0].id ("st-1") is NOT the device id ("dev1"): the old code looked it up by device id and never found it
    with app2.state.SessionLocal() as db:
        acct = db.get(RingAccount, world["acct"])
        dev = sync_devices(db, app2.state.cipher, ring, acct)[0]
        assert dev.device_id == "dev1" and dev.label == "Front door" and dev.online is True and dev.offline_since is None
    fake.included[0]["attributes"]["online"] = False
    with app2.state.SessionLocal() as db:
        acct = db.get(RingAccount, world["acct"])
        dev = sync_devices(db, app2.state.cipher, ring, acct)[0]
        assert dev.online is False and dev.offline_since is not None


def test_list_devices_exposes_resolved_relationships_by_name(settings, fake, ring):
    d = ring.list_devices("tok")[0]
    assert d.included["status"]["online"] is True and d.included["status"]["reported_at"].endswith("Z")
    assert "capabilities" in d.included and d.attributes["name"] == "Front door"


def test_list_devices_tolerates_missing_included_and_relationships(settings, fake, ring):
    fake.devices = [{"id": "devX", "attributes": {"name": "Bare"}}]
    fake.included = []
    d = ring.list_devices("tok")[0]
    assert d.device_id == "devX" and d.included == {}