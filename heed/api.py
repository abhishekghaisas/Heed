"""Caregiver JSON API + the one-tap acknowledge page. UI comes after interviews; these are the stable bones.

Auth: the session cookie set at account linking (passwordless via the Ring email, as Ring's UX guide recommends).
Every query is scoped to the signed-in user: a caregiver can only ever see their own people, devices and alerts.
"""
import hmac
import json
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import haptics
from .alerts import acknowledge, person_channels, person_letters
from .channels import Message, twilio_signature
from .db import (ActivityLog, Alert, AlertDelivery, ChannelTest, DeletionAudit, Device, HealthIssue, Heartbeat, Person,
                 PatternTest, RingAccount, User, WebhookEvent, utcnow)
from .routes import get_db

api = APIRouter()


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("user_id")
    user = db.get(User, uid) if uid else None
    if user is None:
        raise HTTPException(401, "not signed in")
    return user


def _own_accounts(db: Session, user: User) -> list[int]:
    return list(db.scalars(select(RingAccount.id).where(RingAccount.user_id == user.id)))


def _own_person(db: Session, user: User, person_id: int) -> Person:
    p = db.get(Person, person_id)
    if p is None or p.user_id != user.id:
        raise HTTPException(404, "not found")
    return p


class MeIn(BaseModel):
    phone: str | None = Field(default=None, pattern=r"^\+[1-9]\d{7,14}$")  # E.164


class ChannelIn(BaseModel):
    type: str = Field(pattern=r"^(sms|call|log)$")
    to: str = Field(min_length=3, max_length=64)
    label: str = Field(default="", max_length=60)
    consent: bool = False  # required for type "call": the person (or their legal guardian) agreed to automated calls


class PersonIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    channels: list[ChannelIn] = []
    ack_timeout_s: int = Field(default=120, ge=30, le=1800)
    max_repeats: int = Field(default=2, ge=0, le=5)


class DeviceIn(BaseModel):
    label: str | None = Field(default=None, max_length=100)
    person_id: int | None = None
    alerts_enabled: bool | None = None
    cooldown_s: int | None = Field(default=None, ge=0, le=3600)


class CorrectionIn(BaseModel):
    text: str = Field(max_length=500)


class LettersIn(BaseModel):
    letters: dict[str, str]  # e.g. {"motion": "n"}; validated for confusability


class PatternAnswerIn(BaseModel):
    expected: str
    answered: str | None = None  # None = "I couldn't tell"


class NoticedIn(BaseModel):
    noticed: bool


@api.put("/api/me")
def update_me(body: MeIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    user.phone = body.phone
    db.commit()
    return {"ok": True}


@api.get("/api/people")
def list_people(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [{"id": p.id, "name": p.name, "channels": person_channels(p), "ack_timeout_s": p.ack_timeout_s,
             "max_repeats": p.max_repeats} for p in db.scalars(select(Person).where(Person.user_id == user.id))]


@api.post("/api/people", status_code=201)
def create_person(body: PersonIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = Person(user_id=user.id, name=body.name, channels=json.dumps([c.model_dump() for c in body.channels]),
               ack_timeout_s=body.ack_timeout_s, max_repeats=body.max_repeats)
    db.add(p)
    db.commit()
    return {"id": p.id}


@api.put("/api/people/{person_id}")
def update_person(person_id: int, body: PersonIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _own_person(db, user, person_id)
    p.name, p.ack_timeout_s, p.max_repeats = body.name, body.ack_timeout_s, body.max_repeats
    p.channels = json.dumps([c.model_dump() for c in body.channels])
    db.commit()
    return {"ok": True}


@api.get("/api/devices")
def list_devices(user: User = Depends(current_user), db: Session = Depends(get_db)):
    accts = _own_accounts(db, user)
    rows = db.scalars(select(Device).where(Device.ring_account_pk.in_(accts), Device.present.is_(True))).all()
    return [{"id": d.id, "label": d.label, "person_id": d.person_id, "alerts_enabled": d.alerts_enabled,
             "cooldown_s": d.cooldown_s, "online": d.online, "is_doorbell": d.is_doorbell,
             "e2e_encryption": d.e2e_encryption, "motion_enabled": d.motion_enabled,
             "status_reported_at": d.status_reported_at.isoformat() if d.status_reported_at else None} for d in rows]


@api.patch("/api/devices/{device_pk}")
def update_device(device_pk: int, body: DeviceIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Device, device_pk)
    if d is None or d.ring_account_pk not in _own_accounts(db, user):
        raise HTTPException(404, "not found")
    if body.person_id is not None:
        _own_person(db, user, body.person_id)
        d.person_id = body.person_id
    for f in ("label", "alerts_enabled", "cooldown_s"):
        v = getattr(body, f)
        if v is not None:
            setattr(d, f, v)
    db.commit()
    return {"ok": True}


@api.post("/api/people/{person_id}/channels/{index}/test")
def send_channel_test(person_id: int, index: int, request: Request, user: User = Depends(current_user),
                      db: Session = Depends(get_db)):
    """Perception test, step 1: send a test on ONE channel while the person is present."""
    p = _own_person(db, user, person_id)
    chans = person_channels(p)
    if not 0 <= index < len(chans):
        raise HTTPException(404, "no such channel")
    c = chans[index]
    st = request.app.state
    ch = st.channels.get(c["type"])
    if c["type"] == "call" and not c.get("consent"):
        raise HTTPException(422, "automated calls need the person's consent first")
    res = ch.send(c["to"], Message(text="This is a test from Heed. Nothing is wrong.",
                                   haptic=haptics.payload("test", person_letters(p)) if c["type"] == "call" else None)) if ch else None
    ok = bool(res and res.ok)
    db.add(AlertDelivery(alert_id=None, audience="wearer", kind="test", channel=c["type"], ok=ok,
                         error=None if ok else (res.error if res else "unknown channel")[:200]))
    t = ChannelTest(person_id=p.id, channel_index=index, channel_label=c.get("label", ""), sent_ok=ok)
    db.add(t)
    db.commit()
    return {"test_id": t.id, "sent": ok}


@api.post("/api/tests/{test_id}/noticed")
def record_noticed(test_id: int, body: NoticedIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Perception test, step 2: the caregiver records whether the person noticed it."""
    t = db.get(ChannelTest, test_id)
    if t is None:
        raise HTTPException(404, "not found")
    _own_person(db, user, t.person_id)
    t.noticed = body.noticed
    db.commit()
    return {"ok": True}


@api.get("/api/people/{person_id}/tests")
def list_tests(person_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _own_person(db, user, person_id)
    rows = db.scalars(select(ChannelTest).where(ChannelTest.person_id == person_id).order_by(ChannelTest.id.desc())).all()
    return [{"id": t.id, "channel": t.channel_label or t.channel_index, "sent": t.sent_ok, "noticed": t.noticed} for t in rows]


@api.get("/api/haptics/vocabulary")
def haptic_vocabulary(person_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Every alert type's pattern (words + Android waveform + AHAP). With person_id: that person's letters."""
    letters = person_letters(_own_person(db, user, person_id)) if person_id is not None else dict(haptics.DEFAULT_LETTERS)
    return {"min_cell_distance": haptics.MIN_CELL_DISTANCE, "patterns": [haptics.payload(k, letters) for k in letters]}


@api.put("/api/people/{person_id}/haptic-letters")
def set_haptic_letters(person_id: int, body: LettersIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Swap letters for one person (e.g. if the perception test shows two patterns get confused). Refuses confusable sets."""
    p = _own_person(db, user, person_id)
    try:
        haptics.vocabulary(body.letters)
    except ValueError as e:
        raise HTTPException(422, str(e))
    p.haptic_overrides = json.dumps({k: v.lower() for k, v in body.letters.items()})
    db.commit()
    return {"ok": True, "letters": haptics.vocabulary(body.letters)}


@api.post("/api/people/{person_id}/haptic-tests", status_code=201)
def record_pattern_answer(person_id: int, body: PatternAnswerIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Perception test for patterns: caregiver plays `expected` (in a practice app), records what the person said it was."""
    _own_person(db, user, person_id)
    known = set(haptics.DEFAULT_LETTERS)
    if body.expected not in known or (body.answered is not None and body.answered not in known):
        raise HTTPException(422, f"alert types are {sorted(known)}")
    db.add(PatternTest(person_id=person_id, expected=body.expected, answered=body.answered))
    db.commit()
    return {"ok": True}


@api.get("/api/people/{person_id}/haptic-tests")
def pattern_summary(person_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Accuracy per alert type and which patterns this person mixes up."""
    _own_person(db, user, person_id)
    rows = db.scalars(select(PatternTest).where(PatternTest.person_id == person_id)).all()
    return haptics.confusions([(r.expected, r.answered) for r in rows])


@api.get("/api/people/{person_id}/contacts.vcf")
def contacts_vcard(person_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """One contact card per alert type (Heed Door, Heed Visitor...) with its caller number, to import on the person's phone.
    The custom vibration for each contact must still be recorded by hand in iPhone Settings (it cannot be installed from a file)."""
    p = _own_person(db, user, person_id)
    call = request.app.state.channels.get("call")
    numbers = call.numbers() if call else {}
    names = {"doorbell": "Door", "motion": "Visitor", "package": "Package", "device_problem": "Problem", "test": "Test"}
    cards = []
    for kind, label in names.items():
        if numbers.get(kind):
            cards.append(f"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Heed {label}\r\nN:{label};Heed;;;\r\nTEL;TYPE=CELL:{numbers[kind]}\r\n"
                         f"NOTE:{haptics.describe(kind, person_letters(p))}\r\nEND:VCARD\r\n")
    if not cards:
        raise HTTPException(409, "no caller numbers configured (VOICE_NUMBERS)")
    return Response("".join(cards), media_type="text/vcard",
                    headers={"Content-Disposition": 'attachment; filename="heed-contacts.vcf"'})


@api.get("/api/alerts")
def list_alerts(user: User = Depends(current_user), db: Session = Depends(get_db)):
    people = list(db.scalars(select(Person.id).where(Person.user_id == user.id)))
    rows = db.scalars(select(Alert).where(Alert.person_id.in_(people)).order_by(Alert.id.desc()).limit(100)).all()
    return [{"id": a.id, "event": a.event_type, "status": a.status, "created_at": a.created_at.isoformat(),
             "acknowledged_at": a.acknowledged_at.isoformat() if a.acknowledged_at else None,
             "description": a.description, "description_status": a.description_status} for a in rows]


@api.post("/api/alerts/{alert_id}/correction")
def correct_description(alert_id: int, body: CorrectionIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    a = db.get(Alert, alert_id)
    if a is None:
        raise HTTPException(404, "not found")
    _own_person(db, user, a.person_id)
    a.correction = body.text
    db.commit()
    return {"ok": True}


@api.get("/api/activity")
def activity(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """What Heed did with the customer's Ring data (Ring Content Policy 1.2.2)."""
    rows = db.scalars(select(ActivityLog).where(ActivityLog.user_id == user.id).order_by(ActivityLog.id.desc()).limit(200)).all()
    return [{"at": r.at.isoformat(), "action": r.action, "detail": r.detail} for r in rows]


@api.post("/api/account/delete")
def delete_account(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Delete everything we hold for this caregiver (Content Policy 4.1.1/4.1.3). Keeps only a count-only audit row.

    Ring tokens are deleted too. With one-way linking the app can't DELETE the integration; the user removes
    Heed from Ring's app (the response says so).
    """
    accts = _own_accounts(db, user)
    ring_ids = list(db.scalars(select(RingAccount.ring_account_id).where(RingAccount.id.in_(accts))))
    people = list(db.scalars(select(Person.id).where(Person.user_id == user.id)))
    dev_pks = list(db.scalars(select(Device.id).where(Device.ring_account_pk.in_(accts))))
    alert_ids = list(db.scalars(select(Alert.id).where(Alert.person_id.in_(people))))
    n = 0
    for stmt in (
        delete(AlertDelivery).where(AlertDelivery.alert_id.in_(alert_ids)),
        delete(Alert).where(Alert.id.in_(alert_ids)),
        delete(ChannelTest).where(ChannelTest.person_id.in_(people)),
        delete(PatternTest).where(PatternTest.person_id.in_(people)),
        delete(Device).where(Device.id.in_(dev_pks)),
        delete(Person).where(Person.id.in_(people)),
        delete(HealthIssue).where(HealthIssue.ring_account_pk.in_(accts)),
        delete(WebhookEvent).where(WebhookEvent.ring_account_id.in_(ring_ids)),
        delete(ActivityLog).where(ActivityLog.user_id == user.id),
        delete(RingAccount).where(RingAccount.id.in_(accts)),
        delete(User).where(User.id == user.id),
    ):
        n += db.execute(stmt).rowcount or 0
    db.add(DeletionAudit(rows_deleted=n))
    db.commit()
    request.session.clear()
    return {"deleted": True, "note": "Also remove Heed from your Ring app (Ring Appstore > My Apps) to revoke access on Ring's side."}


# ---------------------------------------------------------------------------
# Phone-call status callback: answering the call counts as acknowledging the alert. Twilio signs the request; we verify it.
# The alert token in the path is a second secret. Note: an answering machine also "answers"; keep ring time short.
# ---------------------------------------------------------------------------
@api.post("/webhooks/voice/{token}")
async def voice_status(token: str, request: Request, db: Session = Depends(get_db)):
    st = request.app.state
    form = {k: str(v) for k, v in (await request.form()).items()}
    expected = twilio_signature(st.settings.voice_auth_token, f"{st.settings.public_base_url}{request.url.path}", form)
    if not st.settings.voice_auth_token or not hmac.compare_digest(expected, request.headers.get("x-twilio-signature", "")):
        raise HTTPException(403, "bad signature")
    if form.get("CallStatus") in ("in-progress", "completed") and (form.get("CallStatus") == "in-progress" or int(form.get("CallDuration", "0") or 0) > 0):
        a = acknowledge(db, st.settings, st.channels, token)
        if a is None:
            raise HTTPException(404, "unknown alert")
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# One-tap acknowledge page. Opened by the older adult or whoever is with them: huge button, no login, no jargon.
# The link token is a 24-byte secret; GET shows the page, POST confirms (so link previews can't acknowledge).
# ---------------------------------------------------------------------------
_PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Heed</title><style>
body{{margin:0;font-family:system-ui,sans-serif;background:#000;color:#fff;display:flex;min-height:100vh;align-items:center;justify-content:center;text-align:center}}
main{{padding:24px;max-width:30em}} p{{font-size:2rem;line-height:1.3}}
button{{font-size:2.4rem;font-weight:700;padding:1.2rem 2rem;width:100%;border:4px solid #fff;border-radius:16px;background:#ffd400;color:#000}}
button:focus{{outline:6px solid #fff}}</style><main>{body}</main></html>"""


@api.get("/ack/{token}", response_class=HTMLResponse)
def ack_page(token: str, db: Session = Depends(get_db)):
    a = db.scalar(select(Alert).where(Alert.token == token))
    if a is None:
        return HTMLResponse(_PAGE.format(body="<p>This link is not valid.</p>"), status_code=404)
    if a.status == "acknowledged":
        return _PAGE.format(body="<p>Thank you. Your family knows you saw it.</p>")
    return _PAGE.format(body=f'<p>Alert received.</p><form method="post"><button type="submit">I saw this</button></form>')


@api.post("/ack/{token}", response_class=HTMLResponse)
def ack_confirm(token: str, request: Request, db: Session = Depends(get_db)):
    st = request.app.state
    a = acknowledge(db, st.settings, st.channels, token)
    if a is None:
        return HTMLResponse(_PAGE.format(body="<p>This link is not valid.</p>"), status_code=404)
    return _PAGE.format(body="<p>Thank you. Your family knows you saw it.</p>")