"""Device bookkeeping: sync from Ring, apply lifecycle webhooks, poll status."""
import json
import logging

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings
from .db import Device, RingAccount, utcnow
from .ring_client import RingClient, RingError, parse_capabilities, parse_configuration, parse_online
from .security import TokenCipher
from .tokens import ring_call

log = logging.getLogger("heed.devices")


def upsert_device(db: Session, acct: RingAccount, device_id: str, attributes: dict | None = None) -> Device:
    dev = db.scalar(select(Device).where(Device.device_id == device_id))
    if dev is None:
        dev = Device(ring_account_pk=acct.id, device_id=device_id)
        db.add(dev)
    dev.ring_account_pk = acct.id
    dev.present = True
    if attributes is not None:
        dev.raw_attributes = json.dumps(attributes)[:20000]
        if not dev.label:
            dev.label = str(attributes.get("name") or attributes.get("description") or "")[:100]  # field name unverified
    db.commit()
    return dev


def sync_devices(db: Session, cipher: TokenCipher, ring: RingClient, acct: RingAccount) -> list[Device]:
    """GET /v1/devices and mirror it. Devices no longer listed are marked not present (never deleted)."""
    listed = ring_call(db, cipher, ring, acct, lambda tok, hw: ring.list_devices(tok, hw))
    seen = set()
    out = []
    for d in listed:
        dev = upsert_device(db, acct, d.device_id, d.attributes)
        status = d.included.get("status", {}) or {}
        online = parse_online(status)
        if online is not None:
            set_online(db, dev, online, reported_at=parse_ts(status.get("reported_at")))
        caps = parse_capabilities(d.included.get("capabilities", {}) or {})
        dev.is_doorbell = caps["is_doorbell"]
        if caps["has_video"]:  # one extra call per camera; failures just leave the facts unknown
            try:
                cfg = parse_configuration(ring_call(db, cipher, ring, acct, lambda tok, hw, i=d.device_id: ring.device_configurations(tok, i, hw)))
                dev.e2e_encryption, dev.motion_enabled = cfg["e2e_encryption"], cfg["motion_enabled"]
            except RingError as e:
                log.warning("configurations unavailable: status=%s", e.status)
        db.commit()
        seen.add(d.device_id)
        out.append(dev)
    for dev in db.scalars(select(Device).where(Device.ring_account_pk == acct.id, Device.present.is_(True))):
        if dev.device_id not in seen:
            dev.present = False
    db.commit()
    return out


def parse_ts(v) -> datetime | None:
    """Ring timestamps look like 2026-12-21T05:22:46Z."""
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def set_online(db: Session, dev: Device, online: bool, reported_at: datetime | None = None) -> None:
    now = utcnow()
    if reported_at is not None:
        dev.status_reported_at = reported_at
    if online:
        dev.offline_since = None
    elif dev.online is not False:
        dev.offline_since = now
    dev.online = online
    dev.last_status_at = now
    db.commit()


def poll_status(db: Session, cipher: TokenCipher, ring: RingClient, acct: RingAccount, dev: Device) -> bool | None:
    """Authoritative check (webhooks can be missed; Ring says offline events also lag). Returns online or None."""
    try:
        attrs = ring_call(db, cipher, ring, acct, lambda tok, hw: ring.device_status(tok, dev.device_id, hw))
    except RingError as e:
        log.warning("status poll failed: status=%s", e.status)
        return None
    online = parse_online(attrs)
    if online is None:
        log.warning("unrecognised status shape for a device; keys=%s", sorted(attrs)[:10])
        return None
    set_online(db, dev, online, reported_at=parse_ts(attrs.get("reported_at")))
    return online