import json
import urllib.parse

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from heed.alerts import acknowledge
from heed.channels import Message, VoiceCallChannel, twilio_signature
from heed.db import Alert, AlertDelivery, Person
from heed import haptics as h
from tests.conftest import LogChannel
from tests.test_alerts import alert, mk
from tests.test_api import signed_in

NUMBERS = {"doorbell": "+15550000001", "motion": "+15550000002", "package": "+15550000003",
           "device_problem": "+15550000004", "test": "+15550000005"}


def voice_settings(settings):
    settings.voice_account_sid, settings.voice_auth_token = "ACvoice", "voice-secret"
    settings.voice_numbers = json.dumps(NUMBERS)
    settings.voice_ring_seconds = 12
    return settings


def channel(settings, seen):
    def handler(req):
        seen.append({"url": str(req.url), "body": urllib.parse.parse_qs(req.content.decode()), "auth": req.headers.get("authorization")})
        return httpx.Response(201, json={"sid": "CA1"})
    return VoiceCallChannel(voice_settings(settings), http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_call_uses_the_caller_number_for_the_alert_type_and_hangs_up_quickly(settings):
    seen = []
    ch = channel(settings, seen)
    res = ch.send("+15559998888", Message(text="Someone is at the door. (Front <door>)", haptic=h.payload("doorbell"), alert_token="tok123"))
    assert res.ok
    b = seen[0]["body"]
    assert b["From"] == [NUMBERS["doorbell"]] and b["To"] == ["+15559998888"] and b["Timeout"] == ["12"]
    assert "Accounts/ACvoice/Calls.json" in seen[0]["url"] and seen[0]["auth"].startswith("Basic ")
    assert "&lt;door&gt;" in b["Twiml"][0]  # message text is XML-escaped in the spoken part
    assert b["StatusCallback"] == [f"{settings.public_base_url}/webhooks/voice/tok123"] and "answered" in b["StatusCallbackEvent"]


def test_each_alert_type_gets_a_different_caller_number(settings):
    seen = []
    ch = channel(settings, seen)
    for kind in ("doorbell", "motion", "package", "device_problem", "test"):
        ch.send("+1555", Message(text="x", haptic=h.payload(kind)))
    assert [s["body"]["From"][0] for s in seen] == list(NUMBERS.values())


def test_missing_config_or_number_is_a_reported_failure_not_fake_success(settings):
    assert VoiceCallChannel(settings).send("+1555", Message(text="x", haptic=h.payload("doorbell"))).ok is False
    seen = []
    ch = channel(settings, seen)
    ch.s.voice_numbers = json.dumps({"doorbell": "+1555"})
    r = ch.send("+1555", Message(text="x", haptic=h.payload("motion")))
    assert r.ok is False and "no caller number" in r.error and seen == []


def _world_with_call(app2, world, consent):
    chan = LogChannel()
    app2.state.channels = {"sms": chan, "log": chan, "call": chan}
    chan.type = "call"
    with app2.state.SessionLocal() as db:
        p = db.get(Person, world["person"])
        p.channels = json.dumps([{"type": "call", "to": "+15559998888", "consent": consent}])
        db.commit()
    return chan


def test_no_consent_means_no_call_and_a_recorded_reason(app2, world):
    chan = _world_with_call(app2, world, consent=False)
    aid = mk(app2, world, chan)
    assert [to for to, _ in chan.sent] == ["+15550001111"]  # only the caregiver was texted; Maria was NOT called
    with app2.state.SessionLocal() as db:
        d = db.scalars(select(AlertDelivery).where(AlertDelivery.channel == "call")).all()
    assert [(x.ok, x.error) for x in d] == [(False, "no consent to automated calls")]
    assert alert(app2, aid).status == "escalated"  # nothing delivered, so the caregiver is told at once


def test_with_consent_the_call_goes_out_carrying_the_alert_type_and_token(app2, world):
    chan = _world_with_call(app2, world, consent=True)
    aid = mk(app2, world, chan)
    (to, msg), = chan.sent
    assert to == "+15559998888" and msg.haptic["kind"] == "doorbell" and msg.alert_token == alert(app2, aid).token


def test_followup_descriptions_never_trigger_a_phone_call(app2, world):
    from heed.alerts import _deliver, person_channels
    chan = _world_with_call(app2, world, consent=True)
    with app2.state.SessionLocal() as db:
        _deliver(db, app2.state.channels, person_channels(db.get(Person, world["person"])), Message(text="Looks like a box."),
                 alert_id=None, audience="wearer", kind="description")
    assert chan.sent == []


def _callback(client, token, status, settings, duration=None, sig=None):
    params = {"CallStatus": status, "CallSid": "CA1"}
    if duration is not None:
        params["CallDuration"] = str(duration)
    url = f"{settings.public_base_url}/webhooks/voice/{token}"
    sig = sig or twilio_signature(settings.voice_auth_token, url, params)
    return client.post(f"/webhooks/voice/{token}", data=params, headers={"X-Twilio-Signature": sig})


def test_answered_call_acknowledges_the_alert(app2, world, settings):
    voice_settings(settings)
    chan = LogChannel()
    aid = mk(app2, world, chan)
    token = alert(app2, aid).token
    c = TestClient(app2)
    assert _callback(c, token, "in-progress", settings).status_code == 204
    assert alert(app2, aid).status == "acknowledged"


def test_unanswered_call_does_not_acknowledge(app2, world, settings):
    voice_settings(settings)
    aid = mk(app2, world, LogChannel())
    token = alert(app2, aid).token
    c = TestClient(app2)
    assert _callback(c, token, "completed", settings, duration=0).status_code == 204
    assert _callback(c, token, "no-answer", settings).status_code == 204
    assert alert(app2, aid).status == "sent"


def test_forged_status_callbacks_are_rejected(app2, world, settings):
    voice_settings(settings)
    aid = mk(app2, world, LogChannel())
    token = alert(app2, aid).token
    c = TestClient(app2)
    assert _callback(c, token, "in-progress", settings, sig="bogus").status_code == 403
    assert alert(app2, aid).status == "sent"
    settings.voice_auth_token = ""  # unconfigured server must not accept anything
    assert _callback(c, token, "in-progress", settings, sig="").status_code == 403


def test_signature_matches_twilios_published_algorithm_shape():
    # sorted key+value pairs appended to the full URL, HMAC-SHA1, base64 (also cross-checked against Twilio's library during development)
    a = twilio_signature("k", "https://x/y", {"b": "2", "a": "1"})
    assert a == twilio_signature("k", "https://x/y", {"a": "1", "b": "2"}) and a != twilio_signature("k", "https://x/z", {"a": "1", "b": "2"})


def test_api_refuses_call_test_without_consent_and_exports_contacts(app2, fake, settings):
    voice_settings(settings)
    chan = LogChannel()
    app2.state.channels = {"sms": chan, "log": chan, "call": VoiceCallChannel(settings)}
    c = signed_in(app2, fake)
    pid = c.post("/api/people", json={"name": "Maria", "channels": [{"type": "call", "to": "+15559998888"}]}).json()["id"]
    assert c.post(f"/api/people/{pid}/channels/0/test").status_code == 422
    vcf = c.get(f"/api/people/{pid}/contacts.vcf")
    assert vcf.status_code == 200 and vcf.headers["content-type"].startswith("text/vcard")
    assert vcf.text.count("BEGIN:VCARD") == 5 and "FN:Heed Door" in vcf.text and f"TEL;TYPE=CELL:{NUMBERS['doorbell']}" in vcf.text
    assert "TAP rest rest TAP TAP rest" in vcf.text  # the tap script rides along in the contact note


def test_contacts_export_needs_configured_numbers(app2, fake, settings):
    chan = LogChannel()
    app2.state.channels = {"sms": chan, "log": chan}
    c = signed_in(app2, fake)
    pid = c.post("/api/people", json={"name": "Maria"}).json()["id"]
    assert c.get(f"/api/people/{pid}/contacts.vcf").status_code == 409