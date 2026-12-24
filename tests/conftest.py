import json
import time

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from heed.config import Settings
from heed.main import create_app
from heed.ring_client import RingClient
from heed.security import compute_nonce

KEY = "test-hmac-key"


class FakeRing:
    """Stands in for Ring's OAuth + API via httpx.MockTransport. Records calls."""

    def __init__(self):
        self.calls = []
        self.account_id = "ava1.ring.account.ABC123"
        self.email = "jane.doe@example.com"
        self.valid_codes = {"good-code"}
        self.refresh_n = 0
        self.refresh_fails = False
        self.integration_status = 200
        self.retry_429_once = False
        self.reject_next_api = 0  # next N authenticated API calls get 403 (expired token)
        # Shape copied from a real Ring Playground response (Dec 20 2026): devices only POINT at status via relationships.
        self.devices = [{"id": "dev1", "type": "devices", "attributes": {"name": "Front door", "image_url": "https://img.example/x.jpg"},
                         "relationships": {"status": {"data": {"type": "device-status", "id": "st-1"}, "links": {"related": "/v1/devices/dev1/status"}},
                                           "capabilities": {"data": {"type": "device-capabilities", "id": "cap-1"}}}}]
        self.included = [{"type": "device-status", "id": "st-1", "attributes": {"reported_at": "2026-12-20T19:41:44Z", "online": True, "state": None,
                                                                              "audio": {"snooze": {"active": None, "until": None}}}},
                         {"type": "device-capabilities", "id": "cap-1",
                          "attributes": {"video": {"codecs": ["AVC"], "ratio": "16:9", "max_resolution": 1080}, "button_press": {"supported": True},
                                         "two_way_audio": {"supported": True}, "tamper_detection": None, "contact_detection": None,
                                         "battery_status": None, "motion_detection": {"configurations": ["enabled", "motion_zones"]}}}]
        # Real shape (Dec 21 2026): switches are STRINGS "on"/"off"; e2e_encryption is an object with a boolean
        self.config_attrs = {"e2e_encryption": {"enabled": False}, "audio": {"customizable_slots": None, "volume": 11},
                             "motion_detection": {"enabled": "on", "motion_zones": [{"id": "z1", "vertices": [{"x": 0, "y": 0}]}]},
                             "image_enhancements": {"hdr": "off", "color_night_vision": "off", "privacy_zones": []}}
        self.status_attrs = {"reported_at": "2026-12-20T19:41:44Z", "online": True, "state": None}
        self.media_script = []  # statuses for successive pre-signed DOWNLOADS (e.g. [416, 200]); empty = 200 with the image
        self.snapshot_script = []  # list of status codes for successive snapshot POSTs; 303 when empty/"ok"
        self.image = b"\xff\xd8fake-jpeg"

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        body = req.content.decode()
        self.calls.append((req.method, url, body, dict(req.headers)))
        if self.retry_429_once:
            self.retry_429_once = False
            return httpx.Response(429, headers={"Retry-After": "1"})
        if url.endswith("/oauth/token"):
            form = dict(p.split("=", 1) for p in body.split("&"))
            if form["grant_type"] == "authorization_code":
                if form["code"] not in self.valid_codes:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                self.valid_codes.discard(form["code"])  # single use
                return httpx.Response(200, json=self._tokens("a0", "r0"))
            if self.refresh_fails:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.refresh_n += 1
            return httpx.Response(200, json=self._tokens(f"a{self.refresh_n}", f"r{self.refresh_n}"))
        if "/v1/devices" in url or "/media/" in url or "pre-signed" in url:
            if "pre-signed" in url:
                code = self.media_script.pop(0) if self.media_script else 200
                if code != 200:
                    return httpx.Response(code, json={"errors": [{"id": "r1", "status": str(code), "code": "MEDIA_NOT_FOUND",
                                                                  "detail": "No media found in time range 1-2", "meta": {"timestamp": "2026-12-21T23:28:34Z"}}]})
                return httpx.Response(200, content=self.image, headers={"content-type": "image/jpeg"})
            if self.reject_next_api > 0:
                self.reject_next_api -= 1
                return httpx.Response(403, json={"errors": [{"detail": "expired"}]})
            if url.endswith("/media/image/download"):
                step = self.snapshot_script.pop(0) if self.snapshot_script else "ok"
                if step == "ok":
                    return httpx.Response(303, headers={"location": "https://media.example/pre-signed?x=1"})
                if step == 403:
                    return httpx.Response(403, json={"errors": [{"id": "r2", "status": "403", "code": "TIME_RANGE_NOT_AUTHORIZED",
                                                                 "detail": "Requested time range is not within authorized boundaries"}]})
                return httpx.Response(step, text="not ready")
            if url.endswith("/configurations"):
                return httpx.Response(200, json={"data": {"type": "device-configurations", "id": "cfg-1", "attributes": self.config_attrs}})
            if url.endswith("/status"):
                return httpx.Response(200, json={"data": {"attributes": self.status_attrs}})
            if "/v1/devices" in url:
                return httpx.Response(200, json={"data": self.devices, "included": self.included})
        if url.endswith("/v1/users/me"):
            return httpx.Response(200, json={"data": {"id": self.account_id, "type": "users", "attributes": {
                "first_name": "Jane", "last_name": "Doe", "email": self.email, "phone_number": "+1555"}}})
        if url.endswith("/v1/accounts/me/app-integrations"):
            return httpx.Response(self.integration_status, json={"data": {"attributes": {"status": "awaiting"}}})
        return httpx.Response(404)

    @staticmethod
    def _tokens(a, r):
        return {"access_token": a, "refresh_token": r, "scope": "devices", "expires_in": 14400, "token_type": "Bearer"}


@pytest.fixture
def settings():
    return Settings(
        ring_client_id="cid", ring_client_secret="csecret", ring_hmac_key=KEY,
        token_enc_key=Fernet.generate_key().decode(), session_secret="s" * 32,
        database_url="sqlite://", cookie_secure=False, ring_hardware_id="11111111-2222-3333-4444-555555555555",
    )


@pytest.fixture
def fake():
    return FakeRing()


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def ring(settings, fake, sleeps):
    return RingClient(settings, http=httpx.Client(transport=httpx.MockTransport(fake.handler)), sleep=sleeps.append)


@pytest.fixture
def app(settings, ring):
    return create_app(settings, ring)


@pytest.fixture
def client(app):
    return TestClient(app, follow_redirects=False)


def link_params(account_id="ava1.ring.account.ABC123", age_s=0):
    t = str(int(time.time() * 1000) - age_s * 1000)
    return {"nonce": compute_nonce(KEY, t, account_id), "time": t}


# ---- helpers for alert/worker tests -------------------------------------------------------
import json as _json

from heed.channels import LogChannel, Message, SendResult
from heed.db import Device, Person, RingAccount, User
from heed.worker import Runtime


class FailChannel(LogChannel):
    type = "sms"

    def send(self, to, msg):
        return SendResult(False, "boom")


@pytest.fixture
def chan():
    return LogChannel()


@pytest.fixture
def app2(settings, ring, chan):
    """App whose 'sms' and 'log' channels are the same recording LogChannel."""
    return create_app(settings, ring, channels={"sms": chan, "log": chan})


@pytest.fixture
def world(app2, chan):
    """A claimed Ring account, caregiver with a phone, one person with one channel, one assigned camera."""
    with app2.state.SessionLocal() as db:
        user = User(email="care@example.com", phone="+15550001111")
        db.add(user)
        db.flush()
        acct = RingAccount(ring_account_id="ava1.ring.account.ABC123", access_token_enc=app2.state.cipher.encrypt("a0"),
                           refresh_token_enc=app2.state.cipher.encrypt("r0"), access_expires_at=utcnow_plus(3600),
                           status="claimed", user_id=user.id)
        db.add(acct)
        db.flush()
        person = Person(user_id=user.id, name="Maria", channels=_json.dumps([{"type": "log", "to": "+15559998888"}]),
                        ack_timeout_s=60, max_repeats=1)
        db.add(person)
        db.flush()
        dev = Device(ring_account_pk=acct.id, device_id="dev1", label="Front door", person_id=person.id, cooldown_s=60)
        db.add(dev)
        db.commit()
        return {"user": user.id, "acct": acct.id, "person": person.id, "device": dev.id}


def utcnow_plus(seconds):
    from datetime import timedelta

    from heed.db import utcnow
    return utcnow() + timedelta(seconds=seconds)


def make_runtime(app, vision=None):
    return Runtime(app.state.settings, app.state.engine, app.state.ring, app.state.cipher, app.state.channels, vision)