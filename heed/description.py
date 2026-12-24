"""Stage 2 worker step: fetch snapshot (retry while Ring says 'not ready'), describe, send follow-up.

Never delays or blocks Stage 1. Snapshot bytes live only in memory for the duration of the call and are never
written to disk or the database; only the final sentence is stored (data minimisation, Content Policy 4.1).
"""
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .alerts import _deliver, caregiver_targets, person_channels
from .channels import Channel, Message
from .config import Settings
from .db import ActivityLog, Alert, Device, Person, RingAccount, User, utcnow
from .ring_client import MediaNotReady, RingClient, RingError
from .security import TokenCipher
from .tokens import ring_call
from .vision import VisionProvider, describe_snapshot

log = logging.getLogger("heed.description")


def schedule(settings: Settings) -> list[int]:
    return [int(x) for x in settings.description_retry_schedule_s.split(",") if x.strip()]


def run_due_descriptions(db: Session, settings: Settings, cipher: TokenCipher, ring: RingClient,
                         channels: dict[str, Channel], vision: VisionProvider | None) -> int:
    now = utcnow()
    due = db.scalars(select(Alert).where(Alert.description_status == "pending", Alert.description_next_at <= now)).all()
    for alert in due:
        _attempt(db, settings, cipher, ring, channels, vision, alert)
    return len(due)


def _fail(db: Session, alert: Alert) -> None:
    alert.description_status = "failed"
    alert.description_next_at = None
    db.commit()


def _attempt(db, settings, cipher, ring, channels, vision, alert: Alert) -> None:
    if vision is None or alert.occurred_ms is None:
        return _fail(db, alert)
    device = db.get(Device, alert.device_pk)
    if device.e2e_encryption is True:  # Ring blocks partner access to video when end-to-end encryption is on
        return _fail(db, alert)
    acct = db.get(RingAccount, device.ring_account_pk)
    delays = schedule(settings)
    try:
        image = ring_call(db, cipher, ring, acct,
                          lambda tok, hw: ring.snapshot_at(tok, device.device_id, alert.occurred_ms, hardware_id=hw))
    except MediaNotReady:
        if alert.description_attempts >= len(delays):
            return _fail(db, alert)
        alert.description_next_at = utcnow() + timedelta(seconds=delays[alert.description_attempts])
        alert.description_attempts += 1
        db.commit()
        return
    except RingError as e:
        log.warning("snapshot failed: status=%s", e.status)
        return _fail(db, alert)

    person = db.get(Person, alert.person_id)
    db.add(ActivityLog(user_id=person.user_id, action="snapshot_fetched", detail=f"{device.label or 'camera'}"))
    try:
        text = describe_snapshot(vision, image, settings.vision_min_luminance)
    except Exception as e:  # provider down, bad JSON...: Stage 1 already went out, so just stop
        log.warning("vision failed: %s", type(e).__name__)
        return _fail(db, alert)
    del image  # not stored anywhere
    if not text:
        return _fail(db, alert)

    alert.description = text
    alert.description_status = "done"
    alert.description_next_at = None
    db.add(ActivityLog(user_id=person.user_id, action="description_generated", detail="sent to vision provider"))
    db.commit()
    # Follow-up always goes to the person, even if they already acknowledged (rule: only the ESCALATION is skipped).
    _deliver(db, channels, person_channels(person), Message(text=text, urgent=False), alert_id=alert.id,
             audience="wearer", kind="description")
    if alert.status == "escalated":  # the caregiver already got the bare alert; give them the detail too
        _deliver(db, channels, caregiver_targets(db.get(User, person.user_id)), Message(text=f"More detail: {text}"),
                 alert_id=alert.id, audience="caregiver", kind="description")