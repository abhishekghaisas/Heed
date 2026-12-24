"""Background worker. Run:  python -m heed.worker

One process, one loop, DB-polled, deliberately boring. (Single worker only: the token-refresh lock is per-process.)
Each tick: process webhook rows -> repeat/escalate alerts -> Stage 2 descriptions -> health; daily-ish token refresh;
hourly status poll; heartbeat + optional dead-man's-switch ping.
"""
import json
import logging
import time
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .alerts import ALERT_EVENTS, create_alert, run_due_alerts
from .channels import Channel, build_channels
from .config import Settings, get_settings
from .db import ActivityLog, Device, Heartbeat, Person, RingAccount, WebhookEvent, make_engine, make_session_factory, utcnow, Base
from .description import run_due_descriptions
from .devices import poll_status, set_online, sync_devices, upsert_device
from .health import evaluate, notify
from .logging_setup import quiet_url_loggers
from .ring_client import RingClient, RingError
from .security import TokenCipher
from .tokens import refresh_all_due
from .vision import ClaudeVision, VisionProvider

log = logging.getLogger("heed.worker")
MAX_EVENT_ATTEMPTS = 5


def parse_event(payload: dict) -> dict:
    """Normalise a v1.1 webhook. Ring's docs show sub_type in two places (data.subType vs attributes.sub_type)
    and the timestamp as epoch ms; accept all of it."""
    data = payload.get("data", {})
    attrs = data.get("attributes", {}) or {}
    ts = attrs.get("timestamp")
    try:
        ts = int(ts) if ts is not None else None
    except (TypeError, ValueError):
        ts = None
    return {
        "type": data.get("type", ""),
        "device_id": attrs.get("source"),
        "sub_type": data.get("subType") or attrs.get("sub_type") or attrs.get("subType"),
        "timestamp_ms": ts,
        "account_id": (payload.get("meta") or {}).get("account_id"),
        "component_ids": attrs.get("component_ids"),
    }


class Runtime:
    def __init__(self, settings: Settings, engine, ring: RingClient, cipher: TokenCipher,
                 channels: dict[str, Channel], vision: VisionProvider | None):
        self.settings, self.engine, self.ring, self.cipher, self.channels, self.vision = settings, engine, ring, cipher, channels, vision
        self.SessionLocal = make_session_factory(engine)
        # "never ran": comparing against 0.0 would delay the first run until the machine's monotonic clock (time since BOOT) passes
        # the interval, so a freshly booted server would skip its first token refresh and device sync.
        self._last_refresh = float("-inf")
        self._last_poll = float("-inf")
        self._last_quick_sync = float("-inf")
        self._http = httpx.Client(timeout=5.0)


def handle_event(db: Session, rt: Runtime, ev: WebhookEvent) -> None:
    e = parse_event(json.loads(ev.payload))
    acct = db.scalar(select(RingAccount).where(RingAccount.ring_account_id == e["account_id"])) if e["account_id"] else None
    t = e["type"]
    if acct is None:
        return  # unknown account (e.g. already deleted): nothing to do
    if t in ("device_added", "device_removed", "device_online", "device_offline") and e["device_id"]:
        dev = upsert_device(db, acct, e["device_id"])
        if t == "device_removed":
            dev.present = False
            db.commit()
        elif t in ("device_online", "device_offline"):
            set_online(db, dev, t == "device_online")
    elif t == "app_integration_removed":
        # Ring says the customer removed Heed: stop using, and stop HOLDING, their credentials (Content Policy 4.1.3 spirit).
        acct.status = "removed"
        acct.access_token_enc = rt.cipher.encrypt("")
        acct.refresh_token_enc = rt.cipher.encrypt("")
        acct.needs_relink = True
        db.commit()
    elif t in ALERT_EVENTS and e["device_id"]:
        dev = db.scalar(select(Device).where(Device.device_id == e["device_id"]))
        if dev is None:
            dev = upsert_device(db, acct, e["device_id"])  # alert not possible until caregiver assigns a person; still recorded
        age_s = (time.time() * 1000 - e["timestamp_ms"]) / 1000 if e["timestamp_ms"] else None
        if age_s is not None and age_s > rt.settings.alert_max_age_s:
            # Ring retries for up to ~1 h when we are down; telling someone "somebody is at the door" an hour late is worse than silence.
            log.warning("stale %s event skipped (%d s old)", t, int(age_s))
            person = db.get(Person, dev.person_id) if dev.person_id else None
            if person:
                db.add(ActivityLog(user_id=person.user_id, action="stale_event_skipped", detail=f"{t}, {int(age_s)} s old"))
                db.commit()
            return
        create_alert(db, rt.settings, rt.channels, device=dev, request_id=ev.request_id, event_type=t,
                     sub_type=e["sub_type"], occurred_ms=e["timestamp_ms"], vision_on=rt.vision is not None)


def process_events(db: Session, rt: Runtime, limit: int = 50) -> int:
    rows = db.scalars(select(WebhookEvent).where(WebhookEvent.processed_at.is_(None), WebhookEvent.attempts < MAX_EVENT_ATTEMPTS)
                      .order_by(WebhookEvent.id).limit(limit)).all()
    for ev in rows:
        try:
            handle_event(db, rt, ev)
            ev.processed_at = utcnow()
        except Exception as exc:  # poison event must not block the queue; the type of error is enough to debug
            db.rollback()
            ev = db.get(WebhookEvent, ev.id)
            ev.attempts += 1
            ev.last_error = type(exc).__name__
            log.exception("event %s failed", ev.request_id)
        db.commit()
    return len(rows)


def tick(rt: Runtime) -> dict:
    s = rt.settings
    stats = {}
    with rt.SessionLocal() as db:
        stats["events"] = process_events(db, rt)
        stats["due_alerts"] = run_due_alerts(db, s, rt.channels)
        stats["descriptions"] = run_due_descriptions(db, s, rt.cipher, rt.ring, rt.channels, rt.vision)
        now = time.monotonic()
        if now - rt._last_refresh > 6 * 3600:  # keeps 30-day refresh tokens alive; run well inside that window
            stats["refresh"] = refresh_all_due(db, rt.cipher, rt.ring)
            rt._last_refresh = now
        # New devices (device_added) arrive as bare ids: read their name, doorbell/encryption/motion facts and status soon,
        # not at the next hourly poll. Limited to once per 30 s so a failing sync cannot hammer Ring.
        if now - rt._last_quick_sync > 30 and now - rt._last_poll <= s.status_poll_interval_s:
            rt._last_quick_sync = now
            pending = db.scalars(select(RingAccount).join(Device, Device.ring_account_pk == RingAccount.id)
                                 .where(RingAccount.status == "claimed", RingAccount.needs_relink.is_(False),
                                        Device.present.is_(True), Device.last_status_at.is_(None)).distinct()).all()
            for acct in pending:
                try:
                    sync_devices(db, rt.cipher, rt.ring, acct)
                    stats["quick_sync"] = stats.get("quick_sync", 0) + 1
                except RingError:
                    log.warning("quick device sync failed for an account; will retry")
        if now - rt._last_poll > s.status_poll_interval_s:
            for acct in db.scalars(select(RingAccount).where(RingAccount.status == "claimed", RingAccount.needs_relink.is_(False))):
                try:
                    for dev in sync_devices(db, rt.cipher, rt.ring, acct):
                        if dev.online is None:  # the list (include=status) already told us otherwise; only ask again if it did not
                            poll_status(db, rt.cipher, rt.ring, acct, dev)
                except RingError:
                    log.warning("device sync failed for an account")
            rt._last_poll = now
        evaluate(db, s)
        stats["health_msgs"] = notify(db, s, rt.channels)
        hb = db.get(Heartbeat, 1)
        if hb is None:
            db.add(Heartbeat(id=1))
        else:
            hb.at = utcnow()
        db.commit()
    if s.healthcheck_ping_url:
        try:
            rt._http.get(s.healthcheck_ping_url)
        except httpx.HTTPError:
            log.warning("dead-man's-switch ping failed")
    return stats


def build_runtime(settings: Settings | None = None) -> Runtime:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    vision = ClaudeVision(settings) if settings.vision_enabled and settings.vision_api_key else None
    return Runtime(settings, engine, RingClient(settings), TokenCipher(settings.token_enc_key), build_channels(settings), vision)


def main() -> None:  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    quiet_url_loggers()  # httpx would log pre-signed media URLs at INFO
    rt = build_runtime()
    log.info("worker started")
    while True:
        try:
            tick(rt)
        except Exception:
            log.exception("tick failed")
        time.sleep(rt.settings.worker_tick_s)


if __name__ == "__main__":  # pragma: no cover
    main()