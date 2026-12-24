"""Stage 1: instant alert -> wait for acknowledge -> repeat -> escalate to the caregiver. NO AI in this path.

State machine on Alert.status:
  pending --send--> sent --ack--> acknowledged
                      |--(timeout, repeats left)--> sent (repeat)
                      |--(timeout, none left)-----> escalated --ack--> acknowledged (caregiver told)
  pending --nothing delivered--> escalated immediately (a silent failure is the worst outcome)
Rules: the alert always goes first; if the person acknowledged, never send the escalation text.
"""
import json
import logging
import secrets
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .channels import Channel, Message
from .config import Settings
from . import haptics
from .db import ActivityLog, Alert, AlertDelivery, Device, Person, User, utcnow

log = logging.getLogger("heed.alerts")

ALERT_EVENTS = {"motion_detected": "Motion", "button_press": "Someone rang the bell"}


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=utcnow().tzinfo)


def person_channels(person: Person) -> list[dict]:
    try:
        v = json.loads(person.channels or "[]")
        return [c for c in v if isinstance(c, dict) and c.get("type") and c.get("to")]
    except ValueError:
        return []


def person_letters(person: Person) -> dict[str, str]:
    """This person's haptic letters: defaults plus overrides. Falls back to defaults if stored overrides are invalid."""
    try:
        return haptics.vocabulary(json.loads(person.haptic_overrides or "{}"))
    except (ValueError, TypeError):
        return dict(haptics.DEFAULT_LETTERS)


def alert_text(device: Device, event_type: str, sub_type: str | None) -> str:
    where = device.label or "your camera"
    if event_type == "button_press":
        return f"Someone is at the door. ({where})"
    if sub_type == "human":
        return f"A person was detected. ({where})"
    if sub_type in ("package_delivery",):
        return f"A package delivery was detected. ({where})"
    return f"Motion was detected. ({where})"


def _deliver(db: Session, channels: dict[str, Channel], targets: list[dict], msg: Message, *,
             alert_id: int | None, audience: str, kind: str) -> int:
    """Send msg on every target. Returns how many succeeded. Records every attempt."""
    ok_count = 0
    for t in targets:
        if t["type"] == "call":
            if not msg.haptic:
                continue  # only alerts ring (follow-up descriptions and notices must never trigger a phone call)
            if not t.get("consent"):
                db.add(AlertDelivery(alert_id=alert_id, audience=audience, kind=kind, channel="call", ok=False,
                                     error="no consent to automated calls"))
                continue
        ch = channels.get(t["type"])
        res = ch.send(t["to"], msg) if ch else None
        ok = bool(res and res.ok)
        ok_count += ok
        if not ok:  # an escalation that fails must be loud: nothing else will retry it
            log.warning("delivery FAILED: audience=%s kind=%s channel=%s reason=%s", audience, kind, t["type"],
                        res.error if res else "unknown channel")
        db.add(AlertDelivery(alert_id=alert_id, audience=audience, kind=kind, channel=t["type"], ok=ok,
                             error=None if ok else (res.error if res else "unknown channel")[:200]))
    db.commit()
    return ok_count


def caregiver_targets(user: User | None) -> list[dict]:
    return [{"type": "sms", "to": user.phone}] if user and user.phone else []


def create_alert(db: Session, settings: Settings, channels: dict[str, Channel], *, device: Device, request_id: str,
                 event_type: str, sub_type: str | None, occurred_ms: int | None, vision_on: bool) -> Alert | None:
    """Create + send Stage 1. Returns None if suppressed (disabled, no person, cooldown, duplicate)."""
    if event_type not in ALERT_EVENTS or not device.alerts_enabled or device.person_id is None:
        return None
    if db.scalar(select(Alert).where(Alert.request_id == request_id)):
        return None
    now = utcnow()
    last = db.scalar(select(Alert).where(Alert.device_pk == device.id).order_by(Alert.created_at.desc()))
    if last and (now - _aware(last.created_at)).total_seconds() < device.cooldown_s and event_type == last.event_type:
        return None  # burst of motion: the first alert already went out

    person = db.get(Person, device.person_id)
    alert = Alert(token=secrets.token_urlsafe(24), person_id=person.id, device_pk=device.id, request_id=request_id,
                  event_type=event_type, sub_type=sub_type, occurred_ms=occurred_ms,
                  description_status="pending" if vision_on else "skipped",
                  description_next_at=now + timedelta(seconds=settings.description_first_delay_s) if vision_on else None)
    db.add(alert)
    db.commit()

    msg = Message(text=alert_text(device, event_type, sub_type), ack_url=f"{settings.public_base_url}/ack/{alert.token}",
                  haptic=haptics.payload(haptics.kind_for_event(event_type, sub_type), person_letters(person)),
                  alert_token=alert.token)
    sent = _deliver(db, channels, person_channels(person), msg, alert_id=alert.id, audience="wearer", kind="alert")
    db.add(ActivityLog(user_id=person.user_id, action="alert_sent", detail=f"{event_type} on {device.label or 'camera'}"))
    if sent:
        alert.status = "sent"
        alert.next_action_at = now + timedelta(seconds=person.ack_timeout_s)
        db.commit()
    else:
        escalate(db, settings, channels, alert, reason="Heed could not reach them on any channel")
    return alert


def acknowledge(db: Session, settings: Settings, channels: dict[str, Channel], token: str) -> Alert | None:
    alert = db.scalar(select(Alert).where(Alert.token == token))
    if alert is None:
        return None
    if alert.status == "acknowledged":
        return alert  # idempotent: second tap changes nothing
    was_escalated = alert.status == "escalated"
    alert.status = "acknowledged"
    alert.acknowledged_at = utcnow()
    alert.next_action_at = None
    db.commit()
    if was_escalated:  # tell the caregiver the worry is over
        person = db.get(Person, alert.person_id)
        user = db.get(User, person.user_id)
        _deliver(db, channels, caregiver_targets(user), Message(text=f"{person.name} confirmed they saw the alert."),
                 alert_id=alert.id, audience="caregiver", kind="ack_notice")
    return alert


def escalate(db: Session, settings: Settings, channels: dict[str, Channel], alert: Alert, *, reason: str) -> None:
    if alert.status in ("acknowledged", "escalated"):
        return  # acknowledged -> never send the escalation text
    person = db.get(Person, alert.person_id)
    user = db.get(User, person.user_id)
    device = db.get(Device, alert.device_pk)
    base = alert_text(device, alert.event_type, alert.sub_type)
    text = f"{person.name} has not confirmed this alert: {base}"
    if alert.description:
        text += f" {alert.description}"
    text += f" ({reason})"
    _deliver(db, channels, caregiver_targets(user), Message(text=text), alert_id=alert.id,
             audience="caregiver", kind="escalation")
    alert.status = "escalated"
    alert.escalated_at = utcnow()
    alert.next_action_at = None
    db.commit()


def run_due_alerts(db: Session, settings: Settings, channels: dict[str, Channel]) -> int:
    """Repeat or escalate every alert whose wait has expired. Returns number handled."""
    now = utcnow()
    due = db.scalars(select(Alert).where(Alert.status == "sent", Alert.next_action_at <= now)).all()
    for alert in due:
        person = db.get(Person, alert.person_id)
        if alert.repeats_sent < person.max_repeats:
            device = db.get(Device, alert.device_pk)
            msg = Message(text="Reminder: " + alert_text(device, alert.event_type, alert.sub_type),
                          ack_url=f"{settings.public_base_url}/ack/{alert.token}", alert_token=alert.token,
                          haptic=haptics.payload(haptics.kind_for_event(alert.event_type, alert.sub_type), person_letters(person)))
            _deliver(db, channels, person_channels(person), msg, alert_id=alert.id, audience="wearer", kind="repeat")
            alert.repeats_sent += 1
            alert.next_action_at = now + timedelta(seconds=person.ack_timeout_s)
            db.commit()
        else:
            escalate(db, settings, channels, alert, reason="no response after reminders")
    return len(due)