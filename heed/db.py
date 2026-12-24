from datetime import datetime, timezone

import uuid

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    """A Heed (partner) account — the caregiver."""

    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)  # caregiver's mobile, for escalation/health SMS
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RingAccount(Base):
    """A Ring account that authorized Heed. Tokens are encrypted at rest."""

    __tablename__ = "ring_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ring_account_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    access_token_enc: Mapped[str] = mapped_column(Text)
    refresh_token_enc: Mapped[str] = mapped_column(Text)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    scope: Mapped[str] = mapped_column(Text, default="")
    # "unclaimed" until the user returns via the Account Link URL and we POST+PATCH app-integrations
    status: Mapped[str] = mapped_column(String(16), default="unclaimed", index=True)
    needs_relink: Mapped[bool] = mapped_column(Boolean, default=False)
    hardware_id: Mapped[str] = mapped_column(String(36), default=lambda: str(uuid.uuid4()))  # Ring's Hardware_Id header
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WebhookEvent(Base):
    """Every verified webhook, persisted BEFORE processing. request_id is the dedupe key."""

    __tablename__ = "webhook_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    ring_account_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    device_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    payload: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)


class Person(Base):
    """The older adult an alert is for. Channels are configured by the caregiver, never by the person."""

    __tablename__ = "people"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)  # the caregiver
    name: Mapped[str] = mapped_column(String(100))
    # JSON list of {"type": "sms"|"log", "to": "+1...", "label": "..."}; the set of types will grow after interviews
    channels: Mapped[str] = mapped_column(Text, default="[]")
    ack_timeout_s: Mapped[int] = mapped_column(Integer, default=120)
    max_repeats: Mapped[int] = mapped_column(Integer, default=2)
    haptic_overrides: Mapped[str] = mapped_column(Text, default="{}")  # {"motion": "n"}: letters that replace the defaults
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Device(Base):
    __tablename__ = "devices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ring_account_pk: Mapped[int] = mapped_column(ForeignKey("ring_accounts.id"), index=True)
    device_id: Mapped[str] = mapped_column(String(256), unique=True, index=True)
    label: Mapped[str] = mapped_column(String(100), default="")
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True)
    alerts_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    cooldown_s: Mapped[int] = mapped_column(Integer, default=60)  # collapse bursts of motion into one alert
    present: Mapped[bool] = mapped_column(Boolean, default=True)  # False after device_removed
    online: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    offline_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status_reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # Ring's own timestamp; can lag
    is_doorbell: Mapped[bool | None] = mapped_column(Boolean, nullable=True)       # capabilities.button_press.supported
    e2e_encryption: Mapped[bool | None] = mapped_column(Boolean, nullable=True)    # configurations.e2e_encryption.enabled: blocks snapshots
    motion_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)    # configurations.motion_detection.enabled ("on"/"off")
    raw_attributes: Mapped[str] = mapped_column(Text, default="{}")  # whatever Ring sent; field names unverified


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # secret in the acknowledge link
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"), index=True)
    device_pk: Mapped[int] = mapped_column(ForeignKey("devices.id"))
    request_id: Mapped[str] = mapped_column(String(128), unique=True)  # one alert per webhook, ever
    event_type: Mapped[str] = mapped_column(String(32))
    sub_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    occurred_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # pending -> sent -> acknowledged | escalated (-> acknowledged later) ; failed = nothing could be delivered
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    repeats_sent: Mapped[int] = mapped_column(Integer, default=0)
    next_action_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Stage 2 (description). none = not applicable, skipped = vision disabled, pending/done/failed
    description_status: Mapped[str] = mapped_column(String(16), default="none")
    description_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    description_attempts: Mapped[int] = mapped_column(Integer, default=0)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    correction: Mapped[str | None] = mapped_column(Text, nullable=True)  # caregiver says the description was wrong
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AlertDelivery(Base):
    """One row per message we tried to send. Kept so we can show 'what did Heed do' and debug."""

    __tablename__ = "alert_deliveries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_id: Mapped[int | None] = mapped_column(ForeignKey("alerts.id"), nullable=True, index=True)
    audience: Mapped[str] = mapped_column(String(16))  # wearer | caregiver
    kind: Mapped[str] = mapped_column(String(16))  # alert | repeat | description | escalation | ack_notice | health | test
    channel: Mapped[str] = mapped_column(String(16))
    ok: Mapped[bool] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChannelTest(Base):
    """Perception test: caregiver sends a test on a channel with the person present and records if it was noticed."""

    __tablename__ = "channel_tests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"), index=True)
    channel_index: Mapped[int] = mapped_column(Integer)
    channel_label: Mapped[str] = mapped_column(String(100), default="")
    sent_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    noticed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PatternTest(Base):
    """Haptic perception test: we played pattern `expected`; the person said it was `answered` (None = couldn't tell)."""

    __tablename__ = "pattern_tests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"), index=True)
    expected: Mapped[str] = mapped_column(String(32))
    answered: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class HealthIssue(Base):
    """An open problem with the setup. notified_at dedupes caregiver messages."""

    __tablename__ = "health_issues"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ring_account_pk: Mapped[int] = mapped_column(ForeignKey("ring_accounts.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # relink | removed | device_offline | status_unreachable
    subject: Mapped[str] = mapped_column(String(256), default="")  # device_id for device issues
    detail: Mapped[str] = mapped_column(String(200), default="")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ActivityLog(Base):
    """Access log the customer can read (Ring Content Policy 1.2.2: easy access to monitoring activity)."""

    __tablename__ = "activity_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    action: Mapped[str] = mapped_column(String(48))  # snapshot_fetched | description_generated | alert_sent | ...
    detail: Mapped[str] = mapped_column(String(200), default="")


class DeletionAudit(Base):
    """Record that a deletion happened (Content Policy 4.1.3 wants an audit trail). Holds no personal data."""

    __tablename__ = "deletion_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    rows_deleted: Mapped[int] = mapped_column(Integer, default=0)


class Heartbeat(Base):
    """Worker liveness. /health reports 503 if this goes stale."""

    __tablename__ = "heartbeat"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def make_engine(url: str):
    if url.startswith("sqlite"):
        kwargs: dict = {"connect_args": {"check_same_thread": False}}
        if ":memory:" in url or url == "sqlite://":
            kwargs["poolclass"] = StaticPool
        return create_engine(url, **kwargs)
    return create_engine(url, pool_pre_ping=True)


def make_session_factory(engine) -> sessionmaker:
    return sessionmaker(engine, expire_on_commit=False)