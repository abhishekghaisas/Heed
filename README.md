# Heed

**Heed makes Ring alerts perceivable for older adults with hearing or vision loss, and tells their family when an alert was missed.**

Status: working prototype for the [Ring App Challenge](https://developer.amazon.com/ring) (staging only; not yet certified or published). Heed is an independent project: Ring and Amazon are trademarks of their owners, and Heed is not endorsed by them.

> **Heed is not an emergency or medical service.** It does not call emergency services and must not be relied on to replace one.

## The idea

A Ring notification assumes you can hear a chime or read a phone screen. Heed sits between Ring and the person and does four things:

1. **Matches the alert to how the person actually perceives it**: a distinct vibration pattern per alert type, a spoken message, or a short large-text notice.
2. **Tests it**: a caregiver runs a perception test during setup and records which alerts the person really notices.
3. **Closes the loop**: the person confirms with one tap; if they do not, Heed repeats, then tells a family caregiver.
4. **Watches the chain**: Heed warns the caregiver if the Ring link expires, a camera goes offline, or motion detection is switched off.

```mermaid
flowchart LR
    R[Ring event<br/>doorbell / motion] -->|signed webhook| H[Heed server]
    H --> A[Alert on the person's channels]
    A -->|one tap| C[Confirmed]
    A -->|no response| M[Reminder]
    M -->|still no response| F[Caregiver notified]
    H -.-> W[Health monitor:<br/>link, camera, motion setting]
```

## What exists today

| Area | State |
|---|---|
| Ring account linking (OAuth, passwordless sign-in), token refresh and rotation | Working against Ring's staging environment |
| Webhook intake (signature, de-duplication, stale-event guard) | Working against Ring's emulator |
| Alert flow: instant alert, acknowledge, reminder, escalation | Working; escalation channel (SMS) not yet configured |
| Device sync, doorbell/encryption/motion facts, health monitor | Working |
| Haptic alert vocabulary (distinct tap counts per alert type) | Designed and hand-tested on an iPhone |
| Call-triggered vibration (a call from a saved contact plays that contact's custom vibration) | Hand-tested; server-side call channel built, not yet tried with a real provider |
| Scene descriptions from camera snapshots | Built, **off by default** (needs a consent step and a privacy policy first) |
| Caregiver web interface | Not built (JSON API only) |
| Privacy policy, terms, consent screen | Not built |
| Interviews with older adults and caregivers | Not started |

Everything not yet confirmed against real Ring is listed in [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md) under "UNVERIFIED".

## Quick start

Requires Python 3.12.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest            # 148 tests, no network needed
python demo.py              # full alert flow with Ring faked; no configuration needed
```

To run the real services you need Ring credentials from the Ring Developer Portal and a public HTTPS address (a tunnel is fine in development):

```bash
cp .env.example .env        # fill in the values; never commit .env
uvicorn heed.main:app_factory --factory --port 8000 --no-access-log   # web: linking, webhooks, API
python -m heed.worker                                                  # worker: alerts, reminders, health (run ONE)
```

Step-by-step portal, tunnel and emulator instructions: [`docs/STAGING.md`](docs/STAGING.md).

### Main settings (`.env`)

| Variable | Purpose |
|---|---|
| `RING_CLIENT_ID`, `RING_CLIENT_SECRET`, `RING_HMAC_KEY` | Credentials from the Ring Developer Portal (shown once) |
| `TOKEN_ENC_KEY`, `SESSION_SECRET` | Generate yourself: encrypts stored tokens; signs session cookies |
| `DATABASE_URL` | SQLite for development; Postgres before production |
| `PUBLIC_BASE_URL`, `COOKIE_SECURE` | Public HTTPS address; secure cookies |
| `VOICE_*`, `SMS_*` | Optional phone-call and text providers (unconfigured channels report failure, never fake success) |
| `VISION_ENABLED` | Off by default; see Privacy below |
| `DEBUG_TRACE_FILE` | Staging only: traces request shapes with secrets masked |
| `ALERT_MAX_AGE_S` | Events older than this never alert the person (default 600) |

## Haptic alert vocabulary

Each alert type is a short vibration pattern: one long buzz (two for device problems), a pause, then a six-slot Braille cell where a tap marks a raised dot. Every alert type has a **different number of taps**, because counting taps is the easiest thing to tell apart by touch (a first test showed that two patterns with equal tap counts felt nearly identical).

| Alert | Letter | Taps |
|---|---|---|
| Device problem | A | 1 (plus two long buzzes) |
| Package | I | 2 |
| Doorbell | D | 3 |
| Motion | V | 4 |
| Test | Q | 5 |

**Platform reality:** iOS does not let third-party apps play custom vibrations in the background. Heed's route on iPhone is to place a short phone call from a number the person saved as a contact with its own custom vibration (setup guide: [`docs/CALL_VIBRATION_SETUP.md`](docs/CALL_VIBRATION_SETUP.md)). Android could do it with a native app, which is untested. A small practice app for feeling the patterns lives in [`ios/`](ios/README.md) (written but not yet compiled by the author's tooling; builds with a free Apple ID).

## Repository layout

```
heed/        backend package: Ring client, alerts, health, haptics, channels, API, worker
tests/       148 tests; Ring responses are modelled on real captured shapes
tools/       ring_probe.py (inspect real Ring responses), send_test_webhook.py, dev_setup.py, export_swift.py
docs/        STAGING.md (runbook), CALL_VIBRATION_SETUP.md (caregiver guide), BUILD_LOG.md (full history)
ios/         SwiftUI practice app for the haptic patterns
demo.py      end-to-end demonstration with Ring faked
```

## Privacy and security notes

- Ring tokens are encrypted at rest. Tokens, codes, secrets and pre-signed media URLs are never logged (HTTP client loggers are held at WARNING).
- Webhooks are verified (HMAC-SHA256 over the raw body) and de-duplicated; stale events never alert the person.
- Snapshots are never stored. The vision step is **off by default** because sending images to a third-party model requires naming that provider in a privacy policy and obtaining consent (Ring Content Policy).
- Automated calls require a recorded consent flag; without it no call is placed.
- Account deletion removes stored data and tokens and keeps only a count-only audit record.
- The staging trace and `probe_out/` contain real device and account identifiers: keep them local and delete them when done.

## Known limitations

- Needs a caregiver contact (phone) for escalation; without one, escalation reaches nobody (Heed logs this loudly and exposes `escalation_ready` in the API).
- Single worker process only; no database migrations yet (delete the dev database after schema changes).
- Real recording-to-snapshot timing, `sub_type` placement in real motion events, and behaviour with real cameras are still to be measured.
- Not yet reviewed against Ring's Program Requirements.

## Documentation

- [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md): design decisions, verified Ring facts, every failure and fix.
- [`docs/STAGING.md`](docs/STAGING.md): first-contact runbook for Ring's portal, emulator and tunnel.
- [`docs/CALL_VIBRATION_SETUP.md`](docs/CALL_VIBRATION_SETUP.md): caregiver guide for call-triggered vibration.

## License

Not yet chosen. All rights reserved until one is added.
