from datetime import timedelta

from sqlalchemy import select

from heed.alerts import acknowledge, create_alert, run_due_alerts
from heed.channels import LogChannel
from heed.db import Alert, AlertDelivery, Device, Person, utcnow
from tests.conftest import FailChannel


def mk(app, world, chan, **kw):
    args = dict(request_id="r1", event_type="button_press", sub_type=None, occurred_ms=1770989995231, vision_on=False)
    args.update(kw)
    with app.state.SessionLocal() as db:
        dev = db.get(Device, world["device"])
        a = create_alert(db, app.state.settings, app.state.channels, device=dev, **args)
        return a.id if a else None


def alert(app, aid):
    with app.state.SessionLocal() as db:
        return db.get(Alert, aid)


def test_stage1_sends_on_wearer_channel_with_ack_link(app2, world, chan):
    aid = mk(app2, world, chan)
    a = alert(app2, aid)
    assert a.status == "sent" and a.next_action_at is not None
    (to, msg), = chan.sent
    assert to == "+15559998888" and "door" in msg.text.lower() and msg.ack_url.endswith(f"/ack/{a.token}")


def test_burst_of_motion_is_one_alert_but_different_event_type_still_alerts(app2, world, chan):
    assert mk(app2, world, chan, request_id="m1", event_type="motion_detected") is not None
    assert mk(app2, world, chan, request_id="m2", event_type="motion_detected") is None  # inside cooldown
    assert mk(app2, world, chan, request_id="b1", event_type="button_press") is not None


def test_unassigned_or_disabled_device_never_alerts(app2, world, chan):
    with app2.state.SessionLocal() as db:
        db.get(Device, world["device"]).alerts_enabled = False
        db.commit()
    assert mk(app2, world, chan) is None and chan.sent == []


def test_duplicate_request_id_alerts_once(app2, world, chan):
    assert mk(app2, world, chan, request_id="dup") is not None
    with app2.state.SessionLocal() as db:
        db.get(Device, world["device"]).cooldown_s = 0
        db.commit()
    assert mk(app2, world, chan, request_id="dup") is None


def test_nothing_delivered_escalates_immediately(app2, world):
    bad = FailChannel()
    app2.state.channels = {"log": bad, "sms": LogChannel()}  # wearer channel fails, caregiver SMS works
    care = app2.state.channels["sms"]
    aid = mk(app2, world, None)
    assert alert(app2, aid).status == "escalated"
    assert care.sent and "could not reach" in care.sent[0][1].text


def test_timeout_repeats_then_escalates(app2, world, chan):
    aid = mk(app2, world, chan)
    for _ in range(2):  # repeat once (max_repeats=1), then escalate
        with app2.state.SessionLocal() as db:
            db.get(Alert, aid).next_action_at = utcnow() - timedelta(seconds=1)
            db.commit()
            assert run_due_alerts(db, app2.state.settings, app2.state.channels) == 1
    texts = [m.text for _, m in chan.sent]
    assert texts[1].startswith("Reminder:") and "has not confirmed" in texts[2]
    assert chan.sent[2][0] == "+15550001111"  # caregiver phone
    assert alert(app2, aid).status == "escalated"


def test_acknowledged_alert_is_never_escalated(app2, world, chan):
    aid = mk(app2, world, chan)
    with app2.state.SessionLocal() as db:
        a = db.get(Alert, aid)
        acknowledge(db, app2.state.settings, app2.state.channels, a.token)
        a.next_action_at = utcnow() - timedelta(seconds=1)
        db.commit()
        run_due_alerts(db, app2.state.settings, app2.state.channels)
    assert len(chan.sent) == 1  # only the original alert


def test_ack_after_escalation_tells_caregiver_and_is_idempotent(app2, world, chan):
    aid = mk(app2, world, chan)
    with app2.state.SessionLocal() as db:
        from heed.alerts import escalate
        a = db.get(Alert, aid)
        escalate(db, app2.state.settings, app2.state.channels, a, reason="test")
        acknowledge(db, app2.state.settings, app2.state.channels, a.token)
        acknowledge(db, app2.state.settings, app2.state.channels, a.token)
    notices = [m.text for _, m in chan.sent if "confirmed they saw" in m.text]
    assert notices == ["Maria confirmed they saw the alert."]


def test_ack_page_get_does_not_acknowledge_post_does(app2, world, chan):
    from fastapi.testclient import TestClient
    aid = mk(app2, world, chan)
    token = alert(app2, aid).token
    c = TestClient(app2)
    assert c.get(f"/ack/{token}").status_code == 200 and alert(app2, aid).status == "sent"
    assert c.post(f"/ack/{token}").status_code == 200 and alert(app2, aid).status == "acknowledged"
    assert c.get("/ack/not-a-token").status_code == 404


def test_every_delivery_attempt_is_recorded(app2, world, chan):
    mk(app2, world, chan)
    with app2.state.SessionLocal() as db:
        rows = list(db.scalars(select(AlertDelivery)))
    assert [(r.audience, r.kind, r.ok) for r in rows] == [("wearer", "alert", True)]


def test_log_channel_prints_the_ack_link_for_dev_testing(app2, world, caplog):
    import logging
    from heed.channels import LogChannel
    caplog.set_level(logging.INFO, logger="heed.channels")
    ch = LogChannel()
    ch.send("+15550000000", __import__("heed.channels", fromlist=["Message"]).Message(text="Hi", ack_url="https://x.example/ack/tok"))
    assert "[ack: https://x.example/ack/tok]" in caplog.text and "0000: Hi" in caplog.text