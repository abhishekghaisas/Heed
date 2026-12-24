"""Behaviour built from what Ring REALLY returned on Dec 20-21 2026 (Playground device)."""
from datetime import timedelta

from sqlalchemy import select

from heed.db import Device, HealthIssue, RingAccount, utcnow
from heed.devices import parse_ts, poll_status, sync_devices
from heed.health import evaluate, notify
from heed.ring_client import parse_capabilities, parse_configuration
from tests.test_alerts import alert, mk
from tests.test_description import FakeVision, VisionResult, run
from tests.conftest import LogChannel


def test_parsers_on_the_real_shapes():
    caps = {"video": {"max_resolution": 1080}, "button_press": {"supported": True}, "tamper_detection": None, "battery_status": None}
    assert parse_capabilities(caps) == {"is_doorbell": True, "has_video": True}
    assert parse_capabilities({"video": {"x": 1}, "button_press": None})["is_doorbell"] is None   # null capability = not supported / unknown
    cfg = {"e2e_encryption": {"enabled": False}, "motion_detection": {"enabled": "on"}}
    assert parse_configuration(cfg) == {"e2e_encryption": False, "motion_enabled": True}
    assert parse_configuration({"motion_detection": {"enabled": "off"}})["motion_enabled"] is False   # strings, not booleans
    assert parse_configuration({}) == {"e2e_encryption": None, "motion_enabled": None}


def test_parse_ts_handles_rings_z_suffix():
    assert parse_ts("2026-12-21T05:22:46Z").year == 2026 and parse_ts("garbage") is None and parse_ts(None) is None


def test_sync_stores_doorbell_encryption_motion_and_reported_at(app2, world, fake, ring):
    with app2.state.SessionLocal() as db:
        dev = sync_devices(db, app2.state.cipher, ring, db.get(RingAccount, world["acct"]))[0]
        assert dev.is_doorbell is True and dev.e2e_encryption is False and dev.motion_enabled is True
        assert dev.status_reported_at is not None and dev.status_reported_at.isoformat().startswith("2026-12-20T19:41:44")


def test_poll_status_also_records_reported_at(app2, world, fake, ring):
    with app2.state.SessionLocal() as db:
        acct = db.get(RingAccount, world["acct"])
        dev = db.get(Device, world["device"])
        assert poll_status(db, app2.state.cipher, ring, acct, dev) is True
        assert dev.status_reported_at.isoformat().startswith("2026-12-20T19:41:44")


def test_configurations_failure_leaves_facts_unknown_not_crashing(app2, world, fake, ring):
    fake.config_attrs = {}  # endpoint answers, but with nothing we recognise
    with app2.state.SessionLocal() as db:
        dev = sync_devices(db, app2.state.cipher, ring, db.get(RingAccount, world["acct"]))[0]
        assert dev.e2e_encryption is None and dev.motion_enabled is None


def test_encrypted_camera_skips_snapshots_without_wasting_retries(app2, world, chan, fake):
    with app2.state.SessionLocal() as db:
        db.get(Device, world["device"]).e2e_encryption = True
        db.commit()
    aid = mk(app2, world, chan, vision_on=True)
    v = FakeVision(VisionResult("clear", "Looks like a person."))
    run(app2, v)
    assert alert(app2, aid).description_status == "failed" and v.calls == 0
    assert not [c for c in fake.calls if "/media/" in c[1]]          # never asked Ring for a snapshot
    assert alert(app2, aid).status == "sent"                          # the instant alert still went out


def _make_camera_silent(app, world, *, doorbell):
    with app.state.SessionLocal() as db:
        d = db.get(Device, world["device"])
        d.motion_enabled, d.is_doorbell = False, doorbell
        db.commit()


def test_motion_detection_off_on_a_camera_is_reported_then_resolved(app2, world, chan):
    s = app2.state.settings
    _make_camera_silent(app2, world, doorbell=False)
    with app2.state.SessionLocal() as db:
        evaluate(db, s)
        assert notify(db, s, app2.state.channels) == 1
        evaluate(db, s)
        assert notify(db, s, app2.state.channels) == 0                 # once, not every tick
        assert "Motion detection is switched off on Front door" in [m.text for to, m in chan.sent if to == "+15550001111"][0]
        db.get(Device, world["device"]).motion_enabled = True
        db.commit()
        evaluate(db, s)
        assert notify(db, s, app2.state.channels) == 1                 # "working again"


def test_doorbell_with_motion_off_is_not_a_problem(app2, world, chan):
    _make_camera_silent(app2, world, doorbell=True)                    # button presses still work
    with app2.state.SessionLocal() as db:
        evaluate(db, app2.state.settings)
        assert db.scalar(select(HealthIssue)) is None


def test_unassigned_or_disabled_camera_with_motion_off_is_not_reported(app2, world, chan):
    _make_camera_silent(app2, world, doorbell=False)
    with app2.state.SessionLocal() as db:
        db.get(Device, world["device"]).alerts_enabled = False
        db.commit()
        evaluate(db, app2.state.settings)
        assert db.scalar(select(HealthIssue)) is None