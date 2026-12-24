from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All secrets come from environment variables. Never commit real values."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Ring credentials (shown once in the Developer Portal)
    ring_client_id: str
    ring_client_secret: str
    ring_hmac_key: str  # webhook signature + account-link nonce

    # Our own secrets
    token_enc_key: str  # Fernet key: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    session_secret: str

    database_url: str = "sqlite:///./heed.db"

    # Ring HTTP details
    ring_api_base: str = "https://api.amazonvision.com"
    ring_oauth_url: str = "https://oauth.ring.com/oauth/token"
    ring_hardware_id: str = ""  # stable UUID; onboarding kit shows a Hardware_Id header
    user_agent: str = "Heed/0.1"

    # Staging only: JSON-lines trace of request shapes (header/field names, masked secrets). Empty = off. See heed/trace.py.
    debug_trace_file: str = ""

    # Account-link freshness (Ring: reject nonces older than 600 s or in the future)
    link_max_age_seconds: int = 600
    link_future_skew_seconds: int = 5

    # Refresh when fewer than this many seconds remain on the access token
    refresh_margin_seconds: int = 300

    post_link_redirect: str = "/welcome"
    public_base_url: str = "http://localhost:8000"  # used to build acknowledge links in messages

    # Alerts
    alert_max_age_s: int = 600  # an event older than this is NOT sent as an alert (Ring retries webhooks for ~1 h after an outage)
    ack_timeout_default_s: int = 120
    description_retry_schedule_s: str = "5,10,20,30,30,30"  # Ring's guidance: back off on 416/425 for ~2 min
    description_first_delay_s: int = 5

    # SMS (Twilio-style REST). Empty = SMS channel reports failure instead of pretending.
    sms_account_sid: str = ""
    sms_auth_token: str = ""
    sms_from_number: str = ""

    # Voice calls (Twilio-style REST). A call from a number the person saved as a contact makes THEIR PHONE play that contact's
    # custom vibration (verified by hand on an iPhone: locked, silent, Focus). One caller number per alert type.
    voice_account_sid: str = ""
    voice_auth_token: str = ""
    voice_numbers: str = "{}"  # JSON: {"doorbell": "+1...", "motion": "+1...", "package": "+1...", "device_problem": "+1...", "test": "+1..."}
    voice_ring_seconds: int = 12  # ring this long then hang up (short enough that voicemail does not pick up)

    # Stage 2 vision. OFF by default: sending Ring snapshots to a third party needs a privacy-policy
    # disclosure + consent first (Ring Content Policy 4.1.1-4.1.3).
    vision_enabled: bool = False
    vision_api_key: str = ""
    vision_model: str = "claude-haiku-5-5"
    vision_api_version: str = "2023-06-01"
    vision_min_luminance: float = 25.0  # 0-255 mean; darker frames are not sent to the model

    # Health monitor
    device_offline_grace_s: int = 15 * 60
    health_remind_after_s: int = 24 * 3600
    status_poll_interval_s: int = 3600
    healthcheck_ping_url: str = ""  # optional dead-man's switch (e.g. healthchecks.io): pinged each healthy worker tick
    worker_stale_after_s: int = 120
    worker_tick_s: float = 2.0
    cookie_secure: bool = True  # set false only for local http dev


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]