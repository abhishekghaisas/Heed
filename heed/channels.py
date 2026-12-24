"""Delivery channels. A channel takes a plain Message and returns a SendResult. Never raises.

Which channels the older adult actually gets (sound? spoken? watch? Braille?) is an interview question,
so this layer is deliberately a small registry: adding a channel = one class + one line in build_channels.
"""
import base64
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from xml.sax.saxutils import escape

import httpx

from .config import Settings

log = logging.getLogger("heed.channels")


@dataclass
class Message:
    text: str  # plain, short, big-text friendly. No markup.
    ack_url: str | None = None  # link that opens the one-tap acknowledge page
    urgent: bool = True
    haptic: dict | None = None  # haptics.payload(...): which alert type this is (the call channel picks its caller number from it)
    alert_token: str | None = None  # lets a call-status callback acknowledge the right alert


@dataclass
class SendResult:
    ok: bool
    error: str = ""  # short reason; never contains secrets or phone numbers


class Channel:
    type = "base"

    def send(self, to: str, msg: Message) -> SendResult:  # pragma: no cover - interface
        raise NotImplementedError


class LogChannel(Channel):
    """Development channel: records messages in memory and the log. Also what tests use."""

    type = "log"

    def __init__(self):
        self.sent: list[tuple[str, Message]] = []

    def send(self, to: str, msg: Message) -> SendResult:
        self.sent.append((to, msg))
        # DEV channel only: it also prints the one-tap acknowledge link (a secret) so the acknowledge flow can be tried through a tunnel.
        log.info("LOG CHANNEL -> %s: %s%s", to[-4:], msg.text, f"  [ack: {msg.ack_url}]" if msg.ack_url else "")
        return SendResult(True)


class SmsChannel(Channel):
    """SMS through a Twilio-style REST API. Reports failure (instead of faking success) when unconfigured.

    US carrier registration (10DLC / toll-free verification) is separate and can take days to weeks.
    """

    type = "sms"

    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.s = settings
        self.http = http or httpx.Client(timeout=10.0)

    def send(self, to: str, msg: Message) -> SendResult:
        if not (self.s.sms_account_sid and self.s.sms_auth_token and self.s.sms_from_number):
            return SendResult(False, "sms not configured")
        body = msg.text + (f"\nTap to confirm you saw this: {msg.ack_url}" if msg.ack_url else "")
        try:
            r = self.http.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{self.s.sms_account_sid}/Messages.json",
                data={"To": to, "From": self.s.sms_from_number, "Body": body},
                auth=(self.s.sms_account_sid, self.s.sms_auth_token),
            )
        except httpx.HTTPError as e:
            return SendResult(False, f"network: {type(e).__name__}")
        return SendResult(True) if r.is_success else SendResult(False, f"sms http {r.status_code}")


def twilio_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    """Twilio's request signature: base64(HMAC-SHA1(token, url + sorted key+value pairs)). Cross-checked against Twilio's own library."""
    data = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    return base64.b64encode(hmac.new(auth_token.encode(), data.encode(), hashlib.sha1).digest()).decode()


class VoiceCallChannel(Channel):
    """Places a short phone call whose CALLER NUMBER encodes the alert type. The recipient's phone then vibrates with the pattern
    saved for that contact. If answered, a spoken message plays and the status callback acknowledges the alert.

    Needs: recipient consent (enforced by the alert layer), one caller number per alert type, and the caregiver having saved those
    numbers as contacts with custom vibrations on the person's phone. Request shape follows Twilio's Calls API; unverified until a real call.
    """

    type = "call"

    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.s = settings
        self.http = http or httpx.Client(timeout=10.0)

    def numbers(self) -> dict[str, str]:
        try:
            return json.loads(self.s.voice_numbers or "{}")
        except ValueError:
            return {}

    def send(self, to: str, msg: Message) -> SendResult:
        if not (self.s.voice_account_sid and self.s.voice_auth_token):
            return SendResult(False, "voice not configured")
        kind = (msg.haptic or {}).get("kind")
        caller = self.numbers().get(kind or "")
        if not caller:
            return SendResult(False, f"no caller number for {kind or 'unknown'} alerts")
        data: dict[str, str | list[str]] = {
            "To": to, "From": caller, "Timeout": str(self.s.voice_ring_seconds),
            "Twiml": f"<Response><Say>{escape(msg.text)}</Say></Response>",
        }
        if msg.alert_token:
            data.update({"StatusCallback": f"{self.s.public_base_url}/webhooks/voice/{msg.alert_token}",
                         "StatusCallbackMethod": "POST",
                         "StatusCallbackEvent": ["answered", "completed"]})
        try:
            r = self.http.post(f"https://api.twilio.com/2010-04-01/Accounts/{self.s.voice_account_sid}/Calls.json",
                               data=data, auth=(self.s.voice_account_sid, self.s.voice_auth_token))
        except httpx.HTTPError as e:
            return SendResult(False, f"network: {type(e).__name__}")
        return SendResult(True) if r.is_success else SendResult(False, f"voice http {r.status_code}")


def build_channels(settings: Settings, extra: dict[str, Channel] | None = None) -> dict[str, Channel]:
    channels: dict[str, Channel] = {"sms": SmsChannel(settings), "call": VoiceCallChannel(settings), "log": LogChannel()}
    channels.update(extra or {})
    return channels