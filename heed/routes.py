import json
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import RingAccount, User, WebhookEvent
from .ring_client import RingError
from .trace import mask, trace
from .security import compute_nonce, link_is_fresh, mask_email, nonce_matches, verify_signature
from .tokens import get_access_token, save_tokens

log = logging.getLogger("heed")
router = APIRouter()


def get_db(request: Request):
    db = request.app.state.SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _page(msg: str, status: int) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>Heed</title><p>{msg}</p>", status_code=status)


@router.get("/health")
def health(request: Request, db: Session = Depends(get_db)):
    """200 when the web app is up AND the worker has ticked recently. Point an uptime monitor here."""
    from datetime import timezone

    from .db import Heartbeat, utcnow

    hb = db.get(Heartbeat, 1)
    stale_after = request.app.state.settings.worker_stale_after_s
    if hb is None:
        return JSONResponse({"ok": True, "worker": "never_started"}, status_code=200)  # web-only dev runs
    at = hb.at if hb.at.tzinfo else hb.at.replace(tzinfo=timezone.utc)
    age = (utcnow() - at).total_seconds()
    ok = age <= stale_after
    return JSONResponse({"ok": ok, "worker_age_s": int(age)}, status_code=200 if ok else 503)


@router.get("/welcome", response_class=HTMLResponse)
def welcome(request: Request):
    if not request.session.get("user_id"):
        return _page("Please start from the Ring Appstore.", 401)
    # Ring's UX guide: show the person which account/email was just linked.
    from html import escape

    email = request.session.get("linked_email", "")
    return _page(f"Heed is connected to your Ring account{(' (' + escape(email) + ')') if email else ''}. Setup continues here.", 200)


# ---------------------------------------------------------------------------
# Step 1: Ring POSTs the Token Exchange URL (form-encoded, NOT JSON).
# Order matters; any failure -> non-2xx (Ring does not retry); 200 only at the end.
# ---------------------------------------------------------------------------
@router.post("/ring/token-exchange")
async def token_exchange(request: Request, db: Session = Depends(get_db)):
    st = request.app.state
    # Read the form by hand: a missing/extra field must not become a bare 422 before we can log what Ring really sent.
    try:
        form = await request.form()
    except Exception:
        form = {}
    code = form.get("code")
    client_id = form.get("client_id")
    trace(st.settings, "token_exchange_request", content_type=request.headers.get("content-type"),
          form_fields=sorted(form.keys()), code=mask(code), client_id_present=client_id is not None,
          client_id_matches=(client_id == st.settings.ring_client_id) if client_id is not None else None)
    if not code:
        return PlainTextResponse("missing code", status_code=400)
    if client_id is not None and client_id != st.settings.ring_client_id:
        return PlainTextResponse("bad client", status_code=400)
    hw = str(uuid.uuid4())  # becomes this account's Hardware_Id if it is new (existing accounts keep theirs)
    try:
        ts = st.ring.exchange_code(code, hw)  # code: single use, 60 s
        me = st.ring.users_me(ts.access_token, hw)
        save_tokens(db, st.cipher, me.account_id, ts, status="unclaimed", hardware_id=hw)  # idempotent: newest pair wins
    except RingError as e:
        log.warning("token exchange failed: %s", e)
        trace(st.settings, "token_exchange_result", ok=False, error=str(e))
        return PlainTextResponse("exchange failed", status_code=502)
    trace(st.settings, "token_exchange_result", ok=True, scope=ts.scope, expires_in=ts.expires_in)
    return PlainTextResponse("ok", status_code=200)


# ---------------------------------------------------------------------------
# Step 2: browser lands on Account Link URL with ?nonce=&time=
# ---------------------------------------------------------------------------
def match_unclaimed(db: Session, hmac_key: str, nonce: str, time_ms: str) -> RingAccount | None:
    for acct in db.scalars(select(RingAccount).where(RingAccount.status == "unclaimed")):
        if nonce_matches(compute_nonce(hmac_key, time_ms, acct.ring_account_id), nonce):
            return acct
    return None


@router.get("/ring/link")
def account_link(request: Request, nonce: str = "", time: str = "", db: Session = Depends(get_db)):
    st = request.app.state
    s = st.settings
    trace(s, "account_link_request", query_params=sorted(request.query_params.keys()), time=time, nonce=mask(nonce),
          fresh=bool(nonce and time and link_is_fresh(time, max_age_s=s.link_max_age_seconds, future_skew_s=s.link_future_skew_seconds)))
    if not nonce or not time or not link_is_fresh(
        time, max_age_s=s.link_max_age_seconds, future_skew_s=s.link_future_skew_seconds
    ):
        return _page("This link has expired. Please start again from the Ring Appstore.", 400)

    acct = match_unclaimed(db, s.ring_hmac_key, nonce, time)
    trace(s, "account_link_match", matched=acct is not None,
          unclaimed_accounts=len(db.scalars(select(RingAccount).where(RingAccount.status == "unclaimed")).all()))
    if acct is None:
        return _page("We couldn't match this link. Please start again from the Ring Appstore.", 400)

    try:
        token = get_access_token(db, st.cipher, st.ring, acct, margin_s=s.refresh_margin_seconds)
        me = st.ring.users_me(token, acct.hardware_id)
        if not me.email:
            return _page("Your Ring account has no email we can use.", 400)

        # Passwordless: the Ring email (fetched server-side) identifies the Heed account.
        user = db.scalar(select(User).where(User.email == me.email.lower()))
        if user is None:
            user = User(email=me.email.lower())
            db.add(user)
            db.commit()

        identifier = mask_email(me.email)  # from server-side identity, never from the browser
        st.ring.create_app_integration(token, identifier, nonce, acct.hardware_id)
        st.ring.complete_app_integration(token, identifier, acct.hardware_id)  # mandatory
    except RingError as e:
        log.warning("account link failed: %s", e)
        trace(s, "account_link_result", ok=False, error=str(e))
        return _page("We couldn't finish linking. Please try again from the Ring Appstore.", 502)

    acct.status = "claimed"
    acct.user_id = user.id
    db.commit()
    trace(s, "account_link_result", ok=True)
    request.session["user_id"] = user.id
    request.session["linked_email"] = me.email.lower()
    return RedirectResponse(s.post_link_redirect, status_code=303)


# ---------------------------------------------------------------------------
# Webhooks: verify RAW body -> dedupe -> persist -> 200 fast (<5 s). No work inline.
# ---------------------------------------------------------------------------
@router.post("/webhooks/ring")
async def ring_webhook(request: Request, db: Session = Depends(get_db)):
    raw = await request.body()
    sig_ok = verify_signature(request.app.state.settings.ring_hmac_key, raw, request.headers.get("x-signature"))
    trace(request.app.state.settings, "webhook", signature_ok=sig_ok, header_names=sorted(request.headers.keys()),
          content_type=request.headers.get("content-type"), user_agent=request.headers.get("user-agent"),
          signature=mask(request.headers.get("x-signature")), body=raw[:6000].decode("utf-8", errors="replace"))
    if not sig_ok:
        return PlainTextResponse("bad signature", status_code=401)
    try:
        body = json.loads(raw)
        meta, data = body["meta"], body["data"]
        request_id = meta["request_id"]
        attrs = data.get("attributes", {})
    except (ValueError, KeyError, TypeError):
        return PlainTextResponse("bad payload", status_code=400)

    db.add(
        WebhookEvent(
            request_id=request_id,
            event_type=data.get("type", "unknown"),
            ring_account_id=meta.get("account_id"),
            device_id=attrs.get("source"),
            payload=raw.decode("utf-8", errors="replace"),
        )
    )
    try:
        db.commit()
    except IntegrityError:  # duplicate request_id: already have it
        db.rollback()
    # A worker (later) picks up rows where processed_at IS NULL.
    return JSONResponse({"ok": True})