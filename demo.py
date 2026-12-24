"""Runs Heed end to end on your machine. Ring is faked (no network); everything else is the real code:
real webhook route + signature check, real worker, real alert state machine, real guardrails.
    python demo.py
"""
import hashlib, hmac, io, json, os, time
from datetime import timedelta

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from heed.channels import LogChannel
from heed.config import Settings
from heed.db import Alert, AlertDelivery, Device, RingAccount, utcnow
from heed.main import create_app
from heed.ring_client import RingClient
from heed.security import compute_nonce
from heed.vision import FakeVision, VisionResult
from heed.worker import Runtime, tick
from tests.conftest import FakeRing

KEY = "demo-hmac-key"
ACCT = "ava1.ring.account.DEMO"


def say(t=""): print(t)
def head(t): print(f"\n=== {t} " + "=" * max(0, 66 - len(t)))


class Phone(LogChannel):
    """Prints what a real phone/SMS would receive."""
    def __init__(self, who): super().__init__(); self.who = who
    def send(self, to, msg):
        super().send(to, msg)
        print(f"   [{self.who} receives] {msg.text}" + (f"   (tap: /ack/...{msg.ack_url[-6:]})" if msg.ack_url else ""))
        from heed.channels import SendResult
        return SendResult(True)


class Router(LogChannel):
    """One 'sms' channel that routes by phone number so we can label who got what."""
    def __init__(self): super().__init__(); self.phones = {"+15550001111": Phone("CAREGIVER"), "+15559998888": Phone("MARIA    ")}
    def send(self, to, msg): return self.phones[to].send(to, msg)


fake = FakeRing(); fake.account_id = ACCT
img = io.BytesIO(); Image.new("RGB", (64, 64), (120, 130, 140)).save(img, "JPEG"); fake.image = img.getvalue()
settings = Settings(ring_client_id="cid", ring_client_secret="s", ring_hmac_key=KEY, token_enc_key=Fernet.generate_key().decode(),
                    session_secret="x" * 32, database_url="sqlite://", cookie_secure=False, public_base_url="https://heed.example",
                    description_first_delay_s=30)
ring = RingClient(settings, http=httpx.Client(transport=httpx.MockTransport(fake.handler)), sleep=lambda s: None)
router = Router()
app = create_app(settings, ring, channels={"sms": router, "log": router})
client = TestClient(app, follow_redirects=False)
vision = FakeVision(VisionResult("clear", "Looks like one person at the front door holding a box."))
rt = Runtime(settings, app.state.engine, ring, app.state.cipher, app.state.channels, vision)
db = lambda: app.state.SessionLocal()


def webhook(rid, etype="button_press", sig=None, ts=None):
    body = json.dumps({"meta": {"version": "1.1", "request_id": rid, "account_id": ACCT},
                       "data": {"id": "x", "type": etype, "attributes": {"source": "dev1", "source_type": "devices", "timestamp": ts or int(time.time() * 1000)}}}).encode()
    s = sig or "sha256=" + hmac.new(KEY.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/webhooks/ring", content=body, headers={"X-Signature": s, "Content-Type": "application/json"})


def expire(alert_id=None, desc=False):
    with db() as d:
        for a in d.scalars(select(Alert)):
            if alert_id in (None, a.id):
                if desc and a.description_next_at: a.description_next_at = utcnow() - timedelta(seconds=1)
                if not desc and a.next_action_at: a.next_action_at = utcnow() - timedelta(seconds=1)
        d.commit()


head("1. Caregiver links Ring (Ring calls us, then redirects the browser)")
r = client.post("/ring/token-exchange", data={"code": "good-code", "client_id": "cid"}); say(f"token exchange -> HTTP {r.status_code}")
t = str(int(time.time() * 1000)); r = client.get("/ring/link", params={"nonce": compute_nonce(KEY, t, ACCT), "time": t})
say(f"account link (nonce verified, signed in passwordless) -> HTTP {r.status_code} redirect to {r.headers['location']}")
with db() as d: say(f"Ring account status in DB: {d.scalar(select(RingAccount)).status}")

head("2. Caregiver sets up Maria and assigns the camera")
client.put("/api/me", json={"phone": "+15550001111"})
pid = client.post("/api/people", json={"name": "Maria", "ack_timeout_s": 60, "max_repeats": 1,
                  "channels": [{"type": "sms", "to": "+15559998888", "label": "Her phone"}]}).json()["id"]
from heed.devices import sync_devices
with db() as d: sync_devices(d, app.state.cipher, ring, d.scalar(select(RingAccount)))
dev = client.get("/api/devices").json()[0]; client.patch(f"/api/devices/{dev['id']}", json={"person_id": pid})
say(f"devices from Ring: {dev['label']!r} -> assigned to Maria")
say("perception test (caregiver sits with Maria):"); n = client.post(f"/api/people/{pid}/channels/0/test").json()
client.post(f"/api/tests/{n['test_id']}/noticed", json={"noticed": True}); say(f"   Maria noticed it: {client.get(f'/api/people/{pid}/tests').json()[0]['noticed']}")

head("3. Security basics at the webhook")
say(f"forged signature  -> HTTP {webhook('forged', sig='sha256=deadbeef').status_code} (rejected, nothing stored)")
say(f"real doorbell     -> HTTP {webhook('door-1').status_code}")
say(f"same one again    -> HTTP {webhook('door-1').status_code} (Ring retry: accepted, ignored)")

head("4. Worker: doorbell -> instant alert (no AI yet)")
tick(rt)
with db() as d: a1 = d.scalar(select(Alert)); tok1 = a1.token; say(f"alert status: {a1.status}")

head("5. Maria taps 'I saw this' before the timeout")
say(f"opening the link alone changes nothing: {client.get(f'/ack/{tok1}').status_code}, status still {db().scalar(select(Alert)).status}")
client.post(f"/ack/{tok1}"); expire(); tick(rt)
with db() as d: say(f"after tap: status={d.scalar(select(Alert)).status}; timeout passes -> no reminder, no caregiver text")

head("6. Stage 2: ~30s later the description follows (Maria already acknowledged; she still gets it)")
fake.snapshot_script = [425]  # Ring says 'recording not ready' once
expire(desc=True); tick(rt); say("   (Ring said 'not ready' -> Heed waits and retries; nothing sent yet)")
expire(desc=True); tick(rt)

head("7. Second visitor, Maria does NOT respond -> reminder -> escalation")
with db() as d: d.get(Device, 1).cooldown_s = 0; d.commit()
webhook("door-2"); tick(rt)
say("   ...60s pass, no tap -> reminder...");  expire(); tick(rt)
say("   ...another 60s, still nothing -> text the caregiver...");  expire(); tick(rt)
say("   ...description finishes after escalation, so the caregiver gets the detail too:"); expire(desc=True); tick(rt)
with db() as d:
    a = d.scalars(select(Alert).order_by(Alert.id.desc())).first(); say(f"alert status: {a.status}"); tok = a.token
say("later, Maria finally taps the link:"); client.post(f"/ack/{tok}")

head("8. Guardrails: what the AI is NOT allowed to say")
from heed.vision import check_summary
for bad in ["It seems nobody is there.", "Looks like a man at the door.", "Looks like it is safe outside."]:
    say(f"   {bad!r:45} -> {check_summary(bad)}")
say(f"   {'Looks like a white van is parked outside.'!r:45} -> {check_summary('Looks like a white van is parked outside.')!r}")

head("9. Health: the camera goes offline")
webhook("off-1", "device_offline"); tick(rt)
with db() as d: d.get(Device, 1).offline_since = utcnow() - timedelta(hours=1); d.commit()
tick(rt); say("(camera stays offline; 2nd tick sends nothing new)"); tick(rt)
webhook("on-1", "device_online"); tick(rt)

head("10. Is the worker alive?")
say(f"GET /health -> {client.get('/health').json()}")

head("11. Haptic vocabulary: what each alert FEELS like (design only; not yet felt on a phone)")
from heed import haptics as H
for k in H.DEFAULT_LETTERS: say(f"   {k:15} letter {H.DEFAULT_LETTERS[k].upper()}  {H.describe(k)}   [{H.total_ms(H.encode(k))/1000:.1f}s]")
r = client.put(f"/api/people/{pid}/haptic-letters", json={"letters": {"motion": "p", "package": "f"}})
say(f"swap motion->P and package->F: HTTP {r.status_code}  {r.json()['detail']}")
for exp, ans in [("doorbell", "doorbell"), ("doorbell", "motion"), ("motion", "motion"), ("package", None)]:
    client.post(f"/api/people/{pid}/haptic-tests", json={"expected": exp, "answered": ans})
say("perception test result: " + json.dumps(client.get(f"/api/people/{pid}/haptic-tests").json()["by_kind"]["doorbell"]))

head("Everything Heed did (delivery log)")
with db() as d:
    for r in d.scalars(select(AlertDelivery).order_by(AlertDelivery.id)):
        say(f"   {r.audience:9} {r.kind:11} ok={r.ok}")