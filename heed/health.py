"""Health monitor: tell the caregiver when Heed can't do its job. One message per problem, reminders after a day.

Heed cannot report its own death. Run an external dead-man's switch (HEALTHCHECK_PING_URL) and watch /health.
"""
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .alerts import _aware, _deliver, caregiver_targets
from .channels import Channel, Message
from .config import Settings
from .db import Device, HealthIssue, RingAccount, User, utcnow

log = logging.getLogger("heed.health")

MESSAGES = {
    "relink": "Heed lost its connection to your Ring account and can't send alerts. Please reconnect it from the Ring app.",
    "removed": "Heed was removed from your Ring account, so alerts have stopped. Add it again from the Ring Appstore.",
    "device_offline": "{subject} is offline, so Heed can't alert you about it. Check its power and Wi-Fi.",
    "motion_off": "Motion detection is switched off on {subject}, so Heed will not alert you about movement. Turn it on in the Ring app.",
}
RESOLVED = "Good news: {what} is working again."


def _open(db: Session, acct: RingAccount, kind: str, subject: str = "", detail: str = "") -> HealthIssue:
    issue = db.scalar(select(HealthIssue).where(HealthIssue.ring_account_pk == acct.id, HealthIssue.kind == kind,
                                                HealthIssue.subject == subject, HealthIssue.resolved_at.is_(None)))
    if issue is None:
        issue = HealthIssue(ring_account_pk=acct.id, kind=kind, subject=subject, detail=detail[:200])
        db.add(issue)
        db.commit()
    return issue


def _resolve(db: Session, acct: RingAccount, kind: str, subject: str = "") -> HealthIssue | None:
    issue = db.scalar(select(HealthIssue).where(HealthIssue.ring_account_pk == acct.id, HealthIssue.kind == kind,
                                                HealthIssue.subject == subject, HealthIssue.resolved_at.is_(None)))
    if issue:
        issue.resolved_at = utcnow()
        db.commit()
    return issue


def evaluate(db: Session, settings: Settings) -> None:
    """Open/close issues from current state. Pure DB; the worker keeps the state fresh."""
    now = utcnow()
    for acct in db.scalars(select(RingAccount).where(RingAccount.status.in_(["claimed", "removed"]))):
        if acct.status == "removed":
            _open(db, acct, "removed")
            continue
        if acct.needs_relink:
            _open(db, acct, "relink")
        else:
            _resolve(db, acct, "relink")
        for dev in db.scalars(select(Device).where(Device.ring_account_pk == acct.id, Device.present.is_(True))):
            subject = dev.device_id
            offline_long = (dev.online is False and dev.offline_since is not None and
                            (now - _aware(dev.offline_since)).total_seconds() >= settings.device_offline_grace_s)
            if offline_long:
                _open(db, acct, "device_offline", subject, dev.label)
            elif dev.online is not False:
                _resolve(db, acct, "device_offline", subject)
            # a camera that is assigned to someone, alerting is on, but Ring's motion detection is off = it will never alert
            silent = (dev.motion_enabled is False and dev.is_doorbell is not True and dev.alerts_enabled and dev.person_id is not None)
            if silent:
                _open(db, acct, "motion_off", subject, dev.label)
            else:
                _resolve(db, acct, "motion_off", subject)


def notify(db: Session, settings: Settings, channels: dict[str, Channel]) -> int:
    """Send new/reminder/resolved messages. Returns messages attempted."""
    now = utcnow()
    n = 0
    for issue in db.scalars(select(HealthIssue).where(HealthIssue.resolved_at.is_(None))):
        due = issue.notified_at is None or (now - _aware(issue.notified_at)).total_seconds() >= settings.health_remind_after_s
        if not due:
            continue
        acct = db.get(RingAccount, issue.ring_account_pk)
        user = db.get(User, acct.user_id) if acct.user_id else None
        dev = db.scalar(select(Device).where(Device.device_id == issue.subject)) if issue.subject else None
        text = MESSAGES.get(issue.kind, "Heed has a problem.").format(subject=(dev.label if dev and dev.label else "A camera"))
        _deliver(db, channels, caregiver_targets(user), Message(text=text, urgent=False), alert_id=None,
                 audience="caregiver", kind="health")
        issue.notified_at = now
        db.commit()
        n += 1
    # resolved-but-never-told: one short good-news message, only if we had told them about the problem
    for issue in db.scalars(select(HealthIssue).where(HealthIssue.resolved_at.is_not(None), HealthIssue.notified_at.is_not(None),
                                                      HealthIssue.detail != "__closed__")):
        acct = db.get(RingAccount, issue.ring_account_pk)
        user = db.get(User, acct.user_id) if acct.user_id else None
        what = issue.detail or issue.kind.replace("_", " ")
        _deliver(db, channels, caregiver_targets(user), Message(text=RESOLVED.format(what=what), urgent=False),
                 alert_id=None, audience="caregiver", kind="health")
        issue.detail = "__closed__"
        db.commit()
        n += 1
    return n