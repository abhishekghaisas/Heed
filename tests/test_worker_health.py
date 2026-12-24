import json
import time
from datetime import timedelta

import httpx
from sqlalchemy import select

from heed.db import Alert, Device, HealthIssue, RingAccount, WebhookEvent, utcnow
from heed.health import evaluate, notify
from heed.ring_client import MediaNotReady, RingClient, RingTokenRejected
from heed.tokens import ring_call
from heed.worker import parse_event, process_events, tick
from tests.conftest import make_runtime

ACCT = "ava1.ring.account.ABC123"


def wh(request_id, etype, device="dev1", sub=None, where="attributes", ts=None, account=ACCT):
    ts = int(time.time() * 1000) if ts is None else ts   # events must look fresh: the worker skips events older than ALERT_MAX_AGE_S
    attrs = {"source": device, "source_type": "devices", "timestamp": ts}
    data = {"id": f"{device}_{etype}_{ts}", "type": etype, "attributes": attrs}
    if sub and where == "attributes":
        attrs["sub_type"] = sub
    if sub and where == "data":
        data["subType"] = sub
    return {"meta": {"version": "1.1", "request_id": request_id, "account_id": account}, "data": data}


def store(app, payload):
    with app.state.SessionLocal() as db:
        db.add(WebhookEvent(request_id=payload["meta"]["request_id"], event_type=payload["data"]["type"],
                            ring_account_id=payload["meta"]["account_id"], payload=json.dumps(payload)))
        db.commit()


def test_parse_event_accepts_both_subtype_locations_and_epoch_ms():
    a = parse_event(wh("1", "motion_detected", sub="human", where="attributes", ts=1770989995231))
    b = parse_event(wh("2", "motion_detected", sub="human", where="data", ts=1770989995231))
    assert a["sub_type"] == b["sub_type"] == "human" and a["timestamp_ms"] == 1770989995231


def test_motion_webhook_becomes_alert_via_worker(app2, world, chan):
    store(app2, wh("e1", "button_press"))
    rt = make_runtime(app2)
    with app2.state.SessionLocal() as db:
        assert process_events(db, rt) == 1
        assert db.scalar(select(WebhookEvent)).processed_at is not None
        a = db.scalar(select(Alert))
        assert a.status == "sent" and abs(a.occurred_ms - time.time() * 1000) < 60_000 and a.description_status == "skipped"
    assert len(chan.sent) == 1


def test_unknown_event_and_unknown_account_are_marked_processed(app2, world, chan):
    store(app2, wh("e2", "subscription_activated"))
    store(app2, wh("e3", "motion_detected", account="someone-else"))
    with app2.state.SessionLocal() as db:
        process_events(db, make_runtime(app2))
        assert all(e.processed_at for e in db.scalars(select(WebhookEvent)))
    assert chan.sent == []


def test_poison_event_does_not_block_the_queue_and_stops_after_max_attempts(app2, world, chan):
    with app2.state.SessionLocal() as db:
        db.add(WebhookEvent(request_id="bad", event_type="x", ring_account_id=ACCT, payload="{not json"))
        db.commit()
    store(app2, wh("good", "button_press"))
    rt = make_runtime(app2)
    for _ in range(7):
        with app2.state.SessionLocal() as db:
            process_events(db, rt)
    with app2.state.SessionLocal() as db:
        bad = db.scalar(select(WebhookEvent).where(WebhookEvent.request_id == "bad"))
        good = db.scalar(select(WebhookEvent).where(WebhookEvent.request_id == "good"))
        assert bad.processed_at is None and bad.attempts == 5 and bad.last_error == "JSONDecodeError"
        assert good.processed_at is not None
    assert len(chan.sent) == 1


def test_device_lifecycle_events(app2, world, chan):
    rt = make_runtime(app2)
    store(app2, wh("o1", "device_offline"))
    with app2.state.SessionLocal() as db:
        process_events(db, rt)
        d = db.get(Device, world["device"])
        assert d.online is False and d.offline_since is not None
    store(app2, wh("o2", "device_online"))
    store(app2, wh("n1", "device_added", device="dev-new"))
    store(app2, wh("r1", "device_removed", device="dev1"))
    with app2.state.SessionLocal() as db:
        process_events(db, rt)
        assert db.scalar(select(Device).where(Device.device_id == "dev-new")).present is True
        d = db.get(Device, world["device"])
        assert d.online is True and d.present is False


def test_offline_device_notifies_caregiver_once_after_grace_then_reports_recovery(app2, world, chan):
    s = app2.state.settings
    with app2.state.SessionLocal() as db:
        d = db.get(Device, world["device"])
        d.online, d.offline_since = False, utcnow() - timedelta(minutes=5)
        db.commit()
        evaluate(db, s)
        assert db.scalar(select(HealthIssue)) is None  # inside grace period: no noise
        d.offline_since = utcnow() - timedelta(hours=1)
        db.commit()
        evaluate(db, s)
        assert notify(db, s, app2.state.channels) == 1
        evaluate(db, s)
        assert notify(db, s, app2.state.channels) == 0  # deduped
        d.online, d.offline_since = True, None
        db.commit()
        evaluate(db, s)
        assert notify(db, s, app2.state.channels) == 1
        assert notify(db, s, app2.state.channels) == 0
    texts = [m.text for to, m in chan.sent if to == "+15550001111"]
    assert "Front door is offline" in texts[0] and "working again" in texts[1]


def test_expired_link_and_removed_integration_are_reported(app2, world, chan):
    s = app2.state.settings
    with app2.state.SessionLocal() as db:
        db.get(RingAccount, world["acct"]).needs_relink = True
        db.commit()
        evaluate(db, s)
        assert notify(db, s, app2.state.channels) == 1
        db.get(RingAccount, world["acct"]).status = "removed"
        db.commit()
        evaluate(db, s)
        kinds = sorted(i.kind for i in db.scalars(select(HealthIssue)))
        assert kinds == ["relink", "removed"]
    assert "reconnect" in chan.sent[0][1].text


def test_integration_removed_webhook_marks_account(app2, world, chan):
    store(app2, wh("x1", "app_integration_removed"))
    with app2.state.SessionLocal() as db:
        process_events(db, make_runtime(app2))
        assert db.get(RingAccount, world["acct"]).status == "removed"


def test_tick_writes_heartbeat_and_health_endpoint_reflects_staleness(app2, world, chan):
    from fastapi.testclient import TestClient
    c = TestClient(app2)
    assert c.get("/health").json()["worker"] == "never_started"
    tick(make_runtime(app2))
    assert c.get("/health").status_code == 200
    from heed.db import Heartbeat
    with app2.state.SessionLocal() as db:
        db.get(Heartbeat, 1).at = utcnow() - timedelta(minutes=10)
        db.commit()
    assert c.get("/health").status_code == 503


# ---- Ring client behaviour -------------------------------------------------------------------------------
def acct_of(app, world):
    return app.state.SessionLocal(), world["acct"]


def test_403_triggers_one_refresh_and_retry(app2, world, fake, ring):
    fake.reject_next_api = 1
    with app2.state.SessionLocal() as db:
        a = db.get(RingAccount, world["acct"])
        devs = ring_call(db, app2.state.cipher, ring, a, lambda tok, hw: ring.list_devices(tok, hw))
        assert devs[0].device_id == "dev1" and fake.refresh_n == 1 and not a.needs_relink


def test_persistent_403_flags_relink(app2, world, fake, ring):
    fake.reject_next_api = 5
    with app2.state.SessionLocal() as db:
        a = db.get(RingAccount, world["acct"])
        try:
            ring_call(db, app2.state.cipher, ring, a, lambda tok, hw: ring.list_devices(tok, hw))
            assert False
        except RingTokenRejected:
            pass
        assert db.get(RingAccount, world["acct"]).needs_relink is True


def test_non_invalid_grant_400_does_not_mark_account_dead(app2, world, fake, ring, settings):
    import httpx
    def handler(req):
        return httpx.Response(400, json={"error": "invalid_request"})
    bad = RingClient(settings, http=httpx.Client(transport=httpx.MockTransport(handler)))
    from heed.ring_client import RingAuthError, RingError
    try:
        bad.refresh("r0")
        assert False
    except RingAuthError:
        assert False, "must not be treated as a dead refresh token"
    except RingError as e:
        assert e.status == 400


def test_2xx_other_than_200_is_success_for_integration_calls(settings):
    seen = []
    def handler(req):
        seen.append(req.method)
        return httpx.Response(201 if req.method == "POST" else 204)
    c = RingClient(settings, http=httpx.Client(transport=httpx.MockTransport(handler)))
    c.create_app_integration("t", "a***b@x.com", "n")
    c.complete_app_integration("t", "a***b@x.com")
    assert seen == ["POST", "PATCH"]


def test_each_account_gets_its_own_hardware_id_header(app2, world, fake, ring, settings):
    settings.ring_hardware_id = ""  # no global override
    with app2.state.SessionLocal() as db:
        a = db.get(RingAccount, world["acct"])
        ring.list_devices("tok", a.hardware_id)
    hdrs = [c[3] for c in fake.calls if c[1].endswith("include=status,capabilities")][0]
    assert hdrs["hardware_id"] == a.hardware_id and len(a.hardware_id) == 36


# ---- staging support -------------------------------------------------------------------------------------
def test_app_integration_removed_purges_stored_tokens(app2, world, chan):
    store(app2, wh("x2", "app_integration_removed"))
    with app2.state.SessionLocal() as db:
        process_events(db, make_runtime(app2))
        a = db.get(RingAccount, world["acct"])
        assert a.status == "removed" and a.needs_relink is True
        assert app2.state.cipher.decrypt(a.access_token_enc) == "" and app2.state.cipher.decrypt(a.refresh_token_enc) == ""


def test_trace_is_off_by_default_and_masks_secrets_when_on(app2, fake, tmp_path):
    from fastapi.testclient import TestClient
    c = TestClient(app2)
    c.post("/ring/token-exchange", data={"code": "SECRETCODE123", "client_id": "cid"})
    assert not list(tmp_path.iterdir())  # nothing written anywhere when disabled
    app2.state.settings.debug_trace_file = str(tmp_path / "t.jsonl")
    fake.valid_codes.add("SECRETCODE123")
    c.post("/ring/token-exchange", data={"code": "SECRETCODE123", "client_id": "cid"})
    text = (tmp_path / "t.jsonl").read_text()
    assert "SECRETCODE123" not in text and "SECR" in text and "len 13" in text
    lines = [json.loads(l) for l in text.splitlines()]
    assert lines[0]["kind"] == "token_exchange_request" and lines[0]["form_fields"] == ["client_id", "code"]
    assert lines[-1]["kind"] == "token_exchange_result" and lines[-1]["ok"] is True


def test_token_exchange_tolerates_missing_client_id_and_rejects_missing_code(app2, fake):
    from fastapi.testclient import TestClient
    c = TestClient(app2)
    fake.valid_codes.add("c1")
    assert c.post("/ring/token-exchange", data={"code": "c1"}).status_code == 200      # no client_id: still fine
    assert c.post("/ring/token-exchange", data={"client_id": "cid"}).status_code == 400  # no code
    assert c.post("/ring/token-exchange", data={"code": "x", "client_id": "WRONG"}).status_code == 400


def test_webhook_trace_records_headers_and_body_but_masks_signature(app2, world, tmp_path):
    from fastapi.testclient import TestClient
    import hashlib, hmac
    app2.state.settings.debug_trace_file = str(tmp_path / "w.jsonl")
    body = json.dumps(wh("t1", "button_press")).encode()
    sig = "sha256=" + hmac.new(app2.state.settings.ring_hmac_key.encode(), body, hashlib.sha256).hexdigest()
    TestClient(app2).post("/webhooks/ring", content=body, headers={"X-Signature": sig})
    rec = json.loads((tmp_path / "w.jsonl").read_text().splitlines()[0])
    assert rec["kind"] == "webhook" and rec["signature_ok"] is True and "x-signature" in rec["header_names"]
    assert sig not in json.dumps(rec) and "button_press" in rec["body"]


def test_new_device_gets_its_facts_soon_after_device_added_not_an_hour_later(app2, world, fake, chan):
    """Real Ring sends device_added with only the device id; names and capabilities must be read promptly (Dec 22 2026 trace)."""
    store(app2, wh("na1", "device_added", device="dev-brand-new"))
    rt = make_runtime(app2)
    rt._last_poll = time.monotonic()      # the hourly poll is NOT due
    fake.devices[0]["id"] = "dev-brand-new"
    with app2.state.SessionLocal() as db:
        db.get(Device, world["device"]).last_status_at = utcnow()   # the pre-existing fixture device is already synced
        db.commit()
    tick(rt)
    with app2.state.SessionLocal() as db:
        d = db.scalar(select(Device).where(Device.device_id == "dev-brand-new"))
        assert d.label == "Front door" and d.is_doorbell is True and d.online is True


def test_quick_sync_is_rate_limited_and_survives_ring_errors(app2, world, fake, chan):
    rt = make_runtime(app2)
    rt._last_poll = time.monotonic()
    fake.reject_next_api = 10                       # every call fails
    s1 = tick(rt)
    s2 = tick(rt)                                   # within 30 s: must not try again
    assert "quick_sync" not in s1 and "quick_sync" not in s2
    assert sum(1 for c in fake.calls if "/v1/devices" in c[1]) <= 4   # a couple of attempts, not one per tick


def test_first_tick_runs_refresh_and_sync_even_on_a_freshly_booted_machine(app2, world, fake, chan, monkeypatch):
    """Timers must start at 'never ran', not 0.0: monotonic() counts from boot, so a new server would otherwise wait out the interval."""
    monkeypatch.setattr(time, "monotonic", lambda: 5.0)        # 5 seconds of uptime
    rt = make_runtime(app2)
    stats = tick(rt)
    assert "refresh" in stats                                   # token refresh ran on the very first tick
    assert any("/v1/devices" in c[1] for c in fake.calls)       # and so did the device sync


def test_http_client_loggers_cannot_leak_presigned_urls(app2):
    import logging
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.INFO)          # what basicConfig(INFO) effectively gave us before
    from heed.main import create_app
    create_app(app2.state.settings)                              # app start-up must put them back to WARNING+
    assert all(logging.getLogger(n).getEffectiveLevel() >= logging.WARNING for n in ("httpx", "httpcore"))


def test_hourly_sync_does_not_repeat_status_calls_the_list_already_answered(app2, world, fake, chan):
    rt = make_runtime(app2)                                      # first tick runs the hourly sync (timers start at never-ran)
    tick(rt)
    status_calls = [c for c in fake.calls if c[1].endswith("/status")]
    assert status_calls == []                                    # list_devices already carried each device's status


# ---- stale events and loud delivery failures --------------------------------------------------------------
def _ev(rid, etype, age_s):
    p = wh(rid, etype, ts=int((time.time() - age_s) * 1000))
    store(app_holder[0], p)


app_holder = [None]


def test_old_events_are_recorded_but_never_alert_the_person(app2, world, chan):
    app_holder[0] = app2
    _ev("old1", "button_press", age_s=3600)           # Ring retried this for an hour while we were down
    _ev("fresh1", "button_press", age_s=5)
    with app2.state.SessionLocal() as db:
        process_events(db, make_runtime(app2))
        alerts = db.scalars(select(Alert)).all()
        assert len(alerts) == 1 and alerts[0].request_id == "fresh1"
        assert all(e.processed_at for e in db.scalars(select(WebhookEvent)))          # both events were handled
        from heed.db import ActivityLog
        assert [a.action for a in db.scalars(select(ActivityLog)) if a.action == "stale_event_skipped"] == ["stale_event_skipped"]
    assert len(chan.sent) == 1


def test_event_without_a_timestamp_still_alerts(app2, world, chan):
    p = wh("nots", "button_press")
    del p["data"]["attributes"]["timestamp"]
    store(app2, p)
    with app2.state.SessionLocal() as db:
        process_events(db, make_runtime(app2))
        assert db.scalar(select(Alert)) is not None


def test_failed_deliveries_are_logged_loudly_without_phone_numbers(app2, world, caplog):
    import logging
    from tests.conftest import FailChannel
    app2.state.channels = {"log": FailChannel(), "sms": FailChannel()}
    caplog.set_level(logging.WARNING, logger="heed.alerts")
    mk_alert = __import__("tests.test_alerts", fromlist=["mk"]).mk
    mk_alert(app2, world, None)
    assert "delivery FAILED" in caplog.text and "reason=boom" in caplog.text
    assert "+1555" not in caplog.text