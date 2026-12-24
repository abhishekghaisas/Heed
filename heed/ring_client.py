"""Thin client for Ring's OAuth + Partner API. Sync httpx, boring on purpose.

Never log tokens, codes, pre-signed media URLs or secrets.

Ring requires User-Agent and Hardware_Id on every request (docs: Hardware_Id is a UUID
identifying each user+device combination in OUR system). We keep one per Ring account.
"""
import time
from dataclasses import dataclass, field

import httpx

from .config import Settings


class RingError(Exception):
    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(f"{message} (HTTP {status})" if status else message)
        self.status = status
        self.body = body


class RingAuthError(RingError):
    """Refresh/code rejected (invalid_grant): the user must re-link."""


class RingTokenRejected(RingError):
    """API call got 401/403: access token expired/revoked. Caller refreshes once and retries."""


class MediaNotReady(RingError):
    """Snapshot/clip not available (yet): 416, 425, or the 403 'time range' response."""


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str
    scope: str
    expires_in: int


@dataclass
class RingUser:
    account_id: str
    email: str | None
    first_name: str | None
    last_name: str | None
    phone_number: str | None


@dataclass
class RingDevice:
    device_id: str
    attributes: dict = field(default_factory=dict)  # raw: field names not yet confirmed against live API
    included: dict = field(default_factory=dict)


def parse_online(attrs: dict) -> bool | None:
    """Online/offline from a device-status payload. Real shape (Dec 20 2026): {"online": true, "reported_at": "...Z", "state": null, ...}.
    Other shapes are still tried; returns None if nothing is recognised."""
    for key in ("online", "is_online"):
        if isinstance(attrs.get(key), bool):
            return attrs[key]
    for key in ("status", "state", "connectivity", "connection_state"):
        v = attrs.get(key)
        if isinstance(v, str):
            if v.lower() in ("online", "connected", "up"):
                return True
            if v.lower() in ("offline", "disconnected", "down"):
                return False
        if isinstance(v, dict):
            inner = parse_online(v)
            if inner is not None:
                return inner
    return None


def _on_off(v) -> bool | None:
    """Ring configuration switches are STRINGS ("on"/"off"), not booleans (seen on motion_detection.enabled)."""
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        if v.lower() in ("on", "enabled", "true"):
            return True
        if v.lower() in ("off", "disabled", "false"):
            return False
    return None


def parse_capabilities(attrs: dict) -> dict:
    """Capabilities are objects when supported and null when not. button_press.supported marks a doorbell."""
    bp = attrs.get("button_press")
    return {"is_doorbell": bool(bp.get("supported")) if isinstance(bp, dict) else None,
            "has_video": isinstance(attrs.get("video"), dict)}


def parse_configuration(attrs: dict) -> dict:
    e2e = attrs.get("e2e_encryption")
    motion = attrs.get("motion_detection")
    return {"e2e_encryption": _on_off(e2e.get("enabled")) if isinstance(e2e, dict) else None,
            "motion_enabled": _on_off(motion.get("enabled")) if isinstance(motion, dict) else None}


def error_code(resp) -> str:
    """Ring errors look like {"errors":[{"id","status","code":"MEDIA_NOT_FOUND","detail","meta"}]} (seen Dec 21 2026)."""
    try:
        return str(resp.json()["errors"][0].get("code", ""))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return ""


class RingClient:
    MAX_RETRIES = 3

    def __init__(self, settings: Settings, http: httpx.Client | None = None, sleep=time.sleep):
        self.s = settings
        self.http = http or httpx.Client(timeout=10.0)
        self._sleep = sleep

    # ---- plumbing -------------------------------------------------------
    def _headers(self, access_token: str | None = None, json_body: bool = False, hardware_id: str | None = None) -> dict:
        h = {"User-Agent": self.s.user_agent}
        hw = self.s.ring_hardware_id or hardware_id  # explicit override wins (tooling), else per-account id
        if hw:
            h["Hardware_Id"] = hw
        if access_token:
            h["Authorization"] = f"Bearer {access_token}"
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Send with 429 backoff (honours Retry-After)."""
        for attempt in range(self.MAX_RETRIES + 1):
            try:
                resp = self.http.request(method, url, **kwargs)
            except httpx.HTTPError as e:
                raise RingError(f"network error calling Ring: {type(e).__name__}") from e
            if resp.status_code != 429 or attempt == self.MAX_RETRIES:
                return resp
            try:
                delay = float(resp.headers.get("Retry-After", ""))
            except ValueError:
                delay = 2.0 ** attempt
            self._sleep(min(delay, 30.0))
        return resp  # pragma: no cover

    def _api(self, method: str, path: str, access_token: str, hardware_id: str | None = None, json_body=None) -> httpx.Response:
        kwargs: dict = {"headers": self._headers(access_token, json_body is not None, hardware_id)}
        if json_body is not None:
            kwargs["json"] = json_body
        resp = self._send(method, f"{self.s.ring_api_base}{path}", **kwargs)
        if resp.status_code in (401, 403):
            raise RingTokenRejected("Ring rejected the access token", resp.status_code, resp.text[:200])
        return resp

    def _token_request(self, form: dict, hardware_id: str | None = None) -> TokenSet:
        form = {**form, "client_id": self.s.ring_client_id, "client_secret": self.s.ring_client_secret}
        resp = self._send("POST", self.s.ring_oauth_url, data=form, headers=self._headers(hardware_id=hardware_id))
        if resp.status_code in (400, 401):
            # Only an explicit invalid_grant means "the user must re-link". Other 400/401s are OUR problem
            # (bad client secret, missing header...) and must not mark every account dead.
            try:
                err = resp.json().get("error")
            except ValueError:
                err = None
            if err == "invalid_grant":
                raise RingAuthError("Ring rejected the grant", resp.status_code)
            raise RingError("token endpoint rejected the request", resp.status_code, str(err)[:100])
        if not resp.is_success:
            raise RingError("token endpoint error", resp.status_code)
        d = resp.json()
        return TokenSet(
            access_token=d["access_token"],
            refresh_token=d["refresh_token"],
            scope=d.get("scope", ""),
            expires_in=int(d.get("expires_in", 14400)),
        )

    # ---- OAuth ----------------------------------------------------------
    def exchange_code(self, code: str, hardware_id: str | None = None) -> TokenSet:
        return self._token_request({"grant_type": "authorization_code", "code": code}, hardware_id)

    def refresh(self, refresh_token: str, hardware_id: str | None = None) -> TokenSet:
        return self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token}, hardware_id)

    # ---- Partner API: identity & linking ---------------------------------
    def users_me(self, access_token: str, hardware_id: str | None = None) -> RingUser:
        resp = self._api("GET", "/v1/users/me", access_token, hardware_id)
        if not resp.is_success:
            raise RingError("users/me failed", resp.status_code)
        data = resp.json()["data"]
        a = data.get("attributes", {})
        return RingUser(
            account_id=data["id"],
            email=a.get("email"),
            first_name=a.get("first_name"),
            last_name=a.get("last_name"),
            phone_number=a.get("phone_number"),
        )

    def create_app_integration(self, access_token: str, account_identifier: str, nonce: str, hardware_id: str | None = None) -> None:
        """POST /v1/accounts/me/app-integrations -> status 'awaiting'."""
        resp = self._api("POST", "/v1/accounts/me/app-integrations", access_token, hardware_id,
                         json_body={"account_identifier": account_identifier, "nonce": nonce})
        if not resp.is_success:
            raise RingError("app-integrations POST failed", resp.status_code, resp.text[:300])

    def complete_app_integration(self, access_token: str, account_identifier: str | None = None, hardware_id: str | None = None) -> None:
        """PATCH status=completed. Mandatory: without it the integration stays paused."""
        body: dict = {"status": "completed"}
        if account_identifier:
            body["account_identifier"] = account_identifier
        resp = self._api("PATCH", "/v1/accounts/me/app-integrations", access_token, hardware_id, json_body=body)
        if not resp.is_success:
            raise RingError("app-integrations PATCH failed", resp.status_code, resp.text[:300])

    # ---- Partner API: devices ---------------------------------------------
    def list_devices(self, access_token: str, hardware_id: str | None = None) -> list[RingDevice]:
        """GET /v1/devices?include=status,capabilities.

        Real response shape (seen Dec 20 2026 via the Playground): JSON:API. A device holds only POINTERS in
        relationships.<name>.data = {type, id}; the content (e.g. `device-status` with a boolean `online`) sits in `included`.
        So we index `included` by (type, id) and follow each device's relationships; the result is keyed by relationship
        name: RingDevice.included["status"] = {online, reported_at, state, audio...}.
        """
        resp = self._api("GET", "/v1/devices?include=status,capabilities", access_token, hardware_id)
        if not resp.is_success:
            raise RingError("list devices failed", resp.status_code)
        doc = resp.json()
        index: dict[tuple[str, str], dict] = {}
        for item in doc.get("included", []) or []:
            index[(str(item.get("type")), str(item.get("id")))] = item.get("attributes", {}) or {}
        out = []
        for d in doc.get("data", []):
            resolved: dict[str, dict] = {}
            for rel_name, rel in (d.get("relationships") or {}).items():
                ref = (rel or {}).get("data")
                if isinstance(ref, dict) and (str(ref.get("type")), str(ref.get("id"))) in index:
                    resolved[rel_name] = index[(str(ref["type"]), str(ref["id"]))]
            out.append(RingDevice(device_id=d["id"], attributes=d.get("attributes", {}), included=resolved))
        return out

    def device_status(self, access_token: str, device_id: str, hardware_id: str | None = None) -> dict:
        """GET /v1/devices/{id}/status -> raw attributes (shape unverified)."""
        resp = self._api("GET", f"/v1/devices/{device_id}/status", access_token, hardware_id)
        if not resp.is_success:
            raise RingError("device status failed", resp.status_code)
        return resp.json().get("data", {}).get("attributes", {})

    def device_configurations(self, access_token: str, device_id: str, hardware_id: str | None = None) -> dict:
        """GET /v1/devices/{id}/configurations -> attributes (e2e_encryption.enabled, motion_detection.enabled "on"/"off", ...)."""
        resp = self._api("GET", f"/v1/devices/{device_id}/configurations", access_token, hardware_id)
        if not resp.is_success:
            raise RingError("device configurations failed", resp.status_code)
        return resp.json().get("data", {}).get("attributes", {})

    # ---- Partner API: media -------------------------------------------------
    def snapshot_at(self, access_token: str, device_id: str, timestamp_ms: int,
                    component_id: str | None = None, hardware_id: str | None = None) -> bytes:
        """POST media/image/download (at_timestamp) -> 303 -> pre-signed URL (fetched WITHOUT the bearer token).

        Request body shape (type/timestamp/components) is from Ring's docs; the timestamp UNIT (ms) is
        assumed from the webhook payload and must be confirmed in staging.
        Raises MediaNotReady for 416/425 and for the 403 'time range' response.
        """
        body: dict = {"type": "at_timestamp", "timestamp": timestamp_ms}
        if component_id is not None:
            body["components"] = [{"component_id": component_id}]
        kwargs = {"headers": self._headers(access_token, True, hardware_id), "json": body, "follow_redirects": False}
        resp = self._send("POST", f"{self.s.ring_api_base}/v1/devices/{device_id}/media/image/download", **kwargs)
        if resp.status_code in (416, 425):
            raise MediaNotReady(f"snapshot not ready: {error_code(resp) or resp.status_code}", resp.status_code)
        if resp.status_code == 403:
            # TIME_RANGE_NOT_AUTHORIZED = a time outside the allowed window (a seconds value read as ms lands in 1970).
            # Not a bad token. We still treat it as retryable-not-ready: retrying is cheap, giving up early loses a description.
            if error_code(resp) == "TIME_RANGE_NOT_AUTHORIZED" or "time range" in resp.text.lower():
                raise MediaNotReady("snapshot time range not authorized", 403)
            raise RingTokenRejected("Ring rejected the access token", 403)
        if resp.status_code == 401:
            raise RingTokenRejected("Ring rejected the access token", 401)
        if resp.status_code != 303 or not resp.headers.get("location"):
            raise RingError("unexpected snapshot response", resp.status_code)
        try:
            img = self.http.get(resp.headers["location"])  # pre-signed: no Authorization header
        except httpx.HTTPError as e:
            raise RingError(f"network error fetching snapshot: {type(e).__name__}") from e
        if img.status_code in (416, 425):
            # Seen live (Dec 21 2026): the POST answers 303, and the PRE-SIGNED download then answers 416 with a JSON error
            # when no recording covers that moment / it is not ready yet. Same meaning as 416/425 on the POST: retry later.
            raise MediaNotReady(f"snapshot not ready at download: {error_code(img) or img.status_code}", img.status_code)
        if not img.is_success:
            raise RingError("snapshot download failed", img.status_code)
        return img.content