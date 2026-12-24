# Heed build log

The full engineering history: design decisions, every verified Ring fact, and every failure with its cause and fix. The front page is [`README.md`](../README.md). Section numbers here are referenced from other docs.

Heed makes sure an older adult with hearing or vision loss can perceive their Ring alerts, and tells their family when it can't.
This repo is the backend: Ring account linking, token lifecycle, webhook intake, **Stage 1 alerting** (send → acknowledge → repeat →
escalate), guarded **Stage 2 descriptions**, device sync, a **health monitor**, and a caregiver API.

**Status (Dec 24, 2026):** 148 automated tests pass and `demo.py` runs end to end on the author's machine. **Nothing has yet been run
against real Ring.** Everything below marked UNVERIFIED is a guess until the staging session.

---------------------------------------------------------------------------------------------------

## 1. Run it

    pip install -r requirements-dev.txt      # re-run after pulling: requirements changed (Pillow added)
    cp .env.example .env                     # fill in values; never commit it
    python -m pytest                         # 148 tests, no network
    python demo.py                           # see it work end to end (Ring faked, no .env needed)
    uvicorn heed.main:app_factory --factory --port 8000 --no-access-log    # web: link, webhook, ack page, caregiver API
    python -m heed.worker                                   # worker: ONE process only (see Limits)

`demo.py` borrows its fake Ring from `tests/conftest.py`, so keep the two in sync (see Failures F1).

**After pulling schema changes, delete your local dev database file (e.g. `heed.db`).** There are no migrations yet (Alembic comes before
production), and new columns/tables (`people.haptic_overrides`, `pattern_tests`, earlier `users.phone`, `ring_accounts.hardware_id`) are only created in a fresh DB. Tests and `demo.py` use in-memory DBs, so they are unaffected.

## 2. Endpoints

| Use | Route |
|---|---|
| Ring Token Exchange URL | `POST /ring/token-exchange` |
| Ring Account Link URL | `GET /ring/link?nonce=&time=` |
| Ring Webhook URL | `POST /webhooks/ring` |
| Ring App Homepage URL (required) | `/welcome` for now; becomes the caregiver app |
| One-tap acknowledge (link in messages) | `GET/POST /ack/{token}` |
| Uptime monitor | `GET /health` (503 if the worker stopped ticking) |
| Caregiver API (session cookie) | `/api/me`, `/api/people`, `/api/devices`, `/api/people/{id}/channels/{i}/test`, `/api/tests/{id}/noticed`, `/api/alerts`, `/api/alerts/{id}/correction`, `/api/activity`, `/api/account/delete` |

## 3. How an alert flows

1. **Webhook:** verify signature on the raw body → dedupe on `meta.request_id` → persist → 200. Nothing else inline.
   (Ring: 2xx = delivered, 4xx = permanent failure, never retried; 5xx/timeout = retried up to 7 times over ~1 h.)
2. **Worker:** a `button_press` / `motion_detected` on a device assigned to a person (enabled, outside its cooldown) creates an Alert
   and sends **Stage 1 immediately** on the person's channels with a one-tap link. No AI in this path.
3. **No acknowledgement** within `ack_timeout_s` → reminder (up to `max_repeats`) → text the caregiver. If *nothing* could be delivered,
   escalate immediately. An acknowledged alert is never escalated; acknowledging after escalation tells the caregiver.
   Opening the link doesn't acknowledge (GET shows a button; POST confirms), so link previews can't fake it.
4. **Stage 2** (only if `VISION_ENABLED`; **see section 12: Ring already ships its own descriptions, so this may be dropped or replaced**): after ~5 s fetch the snapshot (`at_timestamp`; retry 416/425/403-"time range" on
   5/10/20/30/30/30 s), skip dark frames, ask the model for `{quality, summary}`, run code-level guardrails, send a follow-up
   (also to the caregiver if already escalated). Snapshot bytes are never stored. Any failure just means no follow-up.

**Guardrails (in code, not just the prompt):** rejects text claiming absence or safety ("nobody", "empty", "safe"), threat talk, naming or
recognising anyone, and person descriptors (man/woman/child/elderly, race+person). Must start with a hedge ("Looks like…"). One sentence.
If *any* sentence breaks a rule the whole description is dropped: silence beats a half-trusted answer.

## 4. Health monitor

Per Ring account: expired link, app removed from Ring, device offline past `DEVICE_OFFLINE_GRACE_S`. One SMS per problem, a reminder
after 24 h, one "working again". Device status is also polled hourly because webhooks can be missed and Ring says offline events lag.
**Heed cannot report its own death:** set `HEALTHCHECK_PING_URL` to an external dead-man's switch and point an uptime monitor at `/health`.

## 5. Ring Content Policy (read Dec 15, 2026) and what the code does about it

| Policy | Code |
|---|---|
| 4.1.1/4.1.2 disclose third parties, affirmative consent | Vision is **off by default**. Turning it on needs your privacy policy to name the provider and a consent screen (**not built**). |
| 4.1.3 deletion incl. downstream, audit log | `/api/account/delete` removes our rows + tokens; count-only audit row; snapshots never stored. One-way linking can't revoke on Ring's side: the response tells the user to remove Heed in the Ring app. |
| 1.2.2 customer can see monitoring activity | `/api/activity` (alerts sent, snapshots fetched, descriptions generated). |
| 4.2 no biometrics/identification | Descriptions forbidden from naming people or guessing age/gender/race. No face, voice or plate code. |
| 2.2 / 1.4 accurate claims, health disclaimers | Never promise speed or accuracy; listing copy needs "not an emergency service / not medical". |

**Program Requirements are still unread.** Ring says we're responsible for video security and an abuse-report path.

## 6. What is VERIFIED vs UNVERIFIED

Verified from Ring's official docs (read Dec 15): nonce formula (`HMAC-SHA256(key, "<time>:<account_id>")`, URL-safe base64, no padding,
`time` in ms, 600 s window); passwordless linking allowed; POST then mandatory PATCH on `app-integrations`; webhook `X-Signature: sha256=<hex>`
over raw body; v1.1 payload (`meta.account_id`, `meta.request_id`, `data.attributes.source`, epoch-ms `timestamp`); `User-Agent` and `Hardware_Id`
required on every request; 403/401 on expired token; snapshots via POST `…/media/image/download` → 303 → pre-signed URL (no bearer token on that
GET); components array in the request **body** for multi-camera devices; watermark on all media; request full resolution.

**UNVERIFIED (check first in staging):**
- Snapshot request: body shape is documented, but the `timestamp` **unit** (ms) and whether the webhook time equals a recording start are assumed.
  The only source for the `at_timestamp`/`latest_in_range` bodies and the 403 "time range" behaviour is an **unofficial** third-party client
  (jacklachan/ring-partner-py) that reports range requests 403 in the Playground while `at_timestamp` at an Event History start works.
- Where `sub_type` lives: Ring's own pages disagree (`data.subType` vs `attributes.sub_type`). Both are parsed.
- Device list/status field names (`name`, `status`…): stored raw in `devices.raw_attributes`; `parse_online` returns "unknown" instead of guessing.
- Whether Ring cares that `Hardware_Id` is one UUID per Ring account.
- Claude API vision call: `anthropic-version` defaults to `2023-06-01` (current docs examples show a newer value; configurable); model
  `claude-haiku-5-5` is a placeholder until measured on real watermarked snapshots for accuracy, latency and cost.
- Twilio-style SMS request is standard but has never sent a real text. US carrier registration takes days to weeks.
- Camera/doorbell webhooks being generally available today; sensors/chimes are Early Access (not built).

## 7. Build log: what worked

- Reviewed the original scaffold against Ring's docs: nonce, passwordless matching, POST+PATCH, signature format all matched.
- Applied the four review fixes (`.gitignore`, 401/403 refresh-and-retry, any-2xx, `invalid_grant`-only relink) and added tests for each.
- Built Stage 1 end to end, plus Stage 2, health monitor, device sync, caregiver API, perception test, activity log, account deletion.
- 30 original tests kept passing throughout; 57 added (87 total). `demo.py` exercises the real web app, worker, state machine and
  guardrails with only Ring faked, and runs clean on the author's machine (Python 3.12, macOS arm64).
- Verified cross-caregiver isolation by test (one caregiver cannot read or modify another's people, devices or tests).
- Poison webhook rows don't block the queue (stop after 5 attempts).

## 8. Failures and fixes (kept honest on purpose)

| # | What went wrong | Cause | Fix / lesson |
|---|---|---|---|
| F1 | `demo.py` died: `No module named 'PIL'` | New dependency (Pillow) added after the venv was built | `pip install -r requirements-dev.txt` after every pull. |
| F2 | `demo.py` died: `list devices failed` | Old `tests/conftest.py` on disk; the demo borrows its fake Ring, which lacked a devices endpoint | Copy **all** changed files. `RingError` now includes the HTTP status in its message so this reads `(HTTP 404)` next time. |
| F3 | Original scaffold: `.venv/` not ignored | Missing line | Fixed. |
| F4 | Original client: expired token on an API call → hard failure | Only refreshed by the clock; Ring uses 403 for expiry | `ring_call` refreshes once and retries; persistent 403 flags relink. |
| F5 | Original client: any 400 on refresh marked the account "must re-link" forever | Too broad | Only `invalid_grant` does; other 400/401 are our fault and raise a normal error. |
| F6 | Original client treated only HTTP 200 as success | Over-strict | Any 2xx. |
| F7 | One global `Hardware_Id` for every user | Not what Ring's docs say | One UUID per Ring account. |
| F8 | Test fixtures used a date-string timestamp and only `attributes.sub_type` | Guessed from memory | Docs: epoch ms, and subType shown in two places; parser accepts both. |
| F9 | My guardrail test expected a good first sentence to survive a bad second one | Wrong expectation, code was right | Whole description is rejected if any sentence breaks a rule; tests now say so. |
| F10 | My "other caregiver" test unexpectedly owned the first caregiver's data | Both used the same Ring account id, so the link flow (correctly, per Ring) handed the account to the new sign-in | Tests use distinct accounts. Side effect noted in Limits. |
| F11 | Pillow `getdata()` deprecation warning | Deprecated API | Uses `tobytes()`. |
| F12 | First `demo.py` narrative was wrong (description arrived early; two alerts fired) | Script bugs, not product bugs | Script fixed. |
| F13 | Research gaps | Ring's main docs page truncated before the webhook/media sections; Claude docs URL fetch was blocked until searched | Gaps are listed under UNVERIFIED; snapshot-body details lean on an unofficial client and are labelled as such. |
| F16 | **First hands-on feel test (Dec 18): Doorbell (D) and Motion (M) felt very similar** | I validated patterns by Braille-dot distance (>= 2). D and M both had 3 taps, equal length, and a tap-tap ending; device problem (S) also had 3 taps. The metric measured paper, not touch | Rule changed: every alert type must have a **different tap count** (new defaults D, V, I, A, Q = 3, 4, 2, 1, 5). Still a hypothesis: re-feel on the phone, and watch 4 vs 5 taps (hard to count fast). |
| F14 | My first default letters (S for device problem, T for test) were only 1 dot apart | Chosen for mnemonics without checking distance | The new validator flagged it at once; test letter changed to Q. Lesson: check confusability by code, not intuition. |
| F15 | My own tests used K as a "safe" doorbell swap; the validator refused it (K differs from M by 1 dot) | Same mistake again | Tests use O. The validator was right both times. |

## 9. Known issues and limits

- **Single worker only:** the token-refresh lock is per-process and the queue is DB-polled. Don't run two.
- SQLite for dev; Postgres + Alembic before production. Webhook handler uses synchronous DB calls inside an async route (fine at this volume).
- Re-linking a Ring account to a *different* Heed caregiver moves the Ring account but leaves `people` rows with the old caregiver.
- Ring may return 406 for datacenter IPs: get a static egress IP and give it to Ring support.
- Rate limit is 100 requests/s per partner; the client backs off on 429 using `Retry-After`.
- `RingError` messages never contain tokens or pre-signed URLs; keep it that way.

## 10. Not built (depends on interviews or Ring)

- Which channels the older adult actually gets (web push, speech, watch, Braille), caregiver UI, alert wording, default timeouts,
  whether motion alerts are wanted or only doorbell presses, daily summary.
- Needs Ring: sensors and chimes (Early Access, no date), audio captions.
- Consent screen and privacy policy for the vision provider; Program Requirements read-through; abuse-report path.

## 11. Next: staging session checklist (full runbook with a findings table: `docs/STAGING.md`)

1. Tunnel + `PUBLIC_BASE_URL`; run web and worker. 2. Enter the three URLs in the portal; "Log in with Ring" on the Test page.
3. `GET /v1/devices`: record real field names (`devices.raw_attributes`) and the status shape. 4. Trigger real motion: note where `sub_type`
sits and compare the webhook timestamp with the real time. 5. Fetch snapshots at +2/5/10/30 s; record status codes, delay, and watermark size.
Turn each finding into a code fix and move it from UNVERIFIED to VERIFIED above.

## 12. Competitive landscape (searched Dec 17, 2026)

**Method and limits:** web searches only. A search engine cannot see inside the Ring Appstore, so absence of a competitor here is
**not proof**. Re-check the Appstore in-app right before submission (earlier manual check: Oct 23, 2026, ~110 apps) and update this table.

| Product | What it does | Overlap with Heed | What it does NOT do (as far as found) |
|---|---|---|---|
| **Ring Video Descriptions** (Ring, native) | AI text description of the main subject and action, inside the Ring push notification. Per-device toggle, first few seconds of the clip, can be inaccurate. Launched June 2025 as a beta for Ring Home Premium (US/Canada, English). | **High: duplicates Stage 2.** | Doesn't choose channels by the person's senses, test perception, acknowledge, or escalate. |
| **Density "Routines"** (Ring Appstore launch partner) | Monitors an older adult for falls and routine changes, alerts family. | Low. Same audience, different job. | Alerts go to family, not matched to the person's senses. |
| **Senior Safety Detection** (Mercury Alert AI), **Senior Fall Detection**, Remy, Beside Care, FallGuard, memories.ai | Fall / bed-exit / wandering detection, daily digests, caregiver notifications. Some list device-offline alerts. | Low to medium: **caregiver device-offline alerts overlap our health monitor.** | Not about whether the older adult perceived a Ring alert. |
| **Alexa routine / IFTTT + smart bulbs** (DIY) | Flash lights when the doorbell rings. Ring support points customers here; Ring says it has no light/vibration accessories for deaf users. One user reported 15-30 s IFTTT delays. | Medium: the existing workaround for deaf users. | No acknowledgement, no escalation, no health check, fiddly setup. Alexa integration is out of scope for us. |
| **Visualfy** (app + Visualfy Home hardware) | Recognises sounds (doorbell, alarms) and turns them into light/vibration alerts. | Low to medium. | Works from sound and its own hardware, not Ring's API; no caregiver loop. |
| **Vibration Braille / Morse research and apps** (V-Braille 2010, TactBack 2016, Morse SMS 2014, Samsung Good Vibes 2019, HaptiBraille, HapticType, Sparsh) | Turn text into vibration for deafblind readers, mostly on Android. | **Medium: the mechanism is not novel.** | Not connected to Ring; no alert vocabulary, perception test per person, or escalation found. Many are small unvetted projects. |
| **Ring app itself** | VoiceOver reported usable by at least one blind user after a recent update (single forum report). | Weakens "screen readers can't use Ring" as a pitch. | Alert delivery before the app is opened; caregiver loop. |
| **iOS / Android sound recognition** (from memory, NOT searched) | Detects physical doorbell sounds, alerts the user. | Low: doesn't see Ring notifications. | Verify before citing. |

**Where Heed is different (the pitch):** (1) match the alert channel to the person's actual senses; (2) a perception test during setup;
(3) acknowledge, then escalate to a human when the person didn't perceive it; (4) monitor the whole alerting chain. No product found does all four.

**Consequences for the build:**
- **Stage 2 is not a differentiator.** Judges will ask "doesn't Ring do this?" Prefer using Ring's own description text if the Partner API
  exposes it (see Q1 below); if it does, remove our vision provider, the consent screen and the privacy-policy burden entirely.
  Keep our own Stage 2 only for channels Ring's text doesn't reach (speech to hearing aids, Braille display).
- Lead demos and the Aging-prize story with the perception loop, not with descriptions.
- Don't pitch the health monitor as unique; pitch it as part of the chain.

## 13. Open questions for the Ring email (add to the draft)

1. **NEW:** Do Ring's Video Descriptions (the AI text, plus Single Event / Unusual Event Alerts) appear in the Partner API, for example in
   Event History or webhooks? Can a partner app use them, and does that need any subscription on the customer's side?
2. When do dynamic scopes (sensors, chimes) reach general availability, and can a sensor app publish by March 1, 2027?
3. Are camera/doorbell webhooks and snapshots fully GA today?
4. Does the Sensors API expose the Outside Door Sensor Gen 3?
5. Content Policy / Program Requirements: any restriction on sending snapshots to a third-party model, on SMS or push escalation, or extra review for
   accessibility apps? Is there an abuse-report format Ring expects?
6. Which Ring account does the challenge Multi Plan attach to?
7. Does the challenge include any messaging or infrastructure credits (e.g. for SMS)? (Do not count on it.)
8. Does the timestamp in the `motion_detected` webhook match a recording start, and in what unit does `at_timestamp` expect it?
9. Where does `sub_type` live in the v1.1 payload (`data.subType` or `attributes.sub_type`)?

## 14. SMS decision (Dec 17, 2026)

SMS carrier registration costs money and calendar time. From Twilio's published pricing and reseller pages (figures differ by a few dollars and change often;
confirm before paying): sole-proprietor 10DLC about $19.50 one-time (brand ~$4-4.50 + campaign vetting $15, vetting non-refundable) plus ~$2/month, one
number, ~1,000 msgs/day to T-Mobile; standard brand about $61 up front and up to $10/month; **toll-free verification has no registration fee** and is usually faster
(number rental and per-message fees still apply; at most a few cents per alert). Toll-free verification now asks for separate privacy-policy and terms URLs,
and carriers expect recipient opt-in. **Decision pending:** avoid SMS for v1 (web push + email + voice-call backstop) or use toll-free. SMS stays a one-class plug-in (`channels.py`).

## 15. Haptic alert vocabulary (decision Dec 18, 2026: we build this)

**Idea:** each Ring alert type is a short, learnable vibration pattern, so a deafblind person can tell "door" from "motion" from "problem"
by touch alone. Because the set of alerts is tiny, a person can recognise a pattern from its start (guessing from a prefix is a hypothesis to test).

**What exists in code (`heed/haptics.py`, `/api/haptics/vocabulary`, `/api/people/{id}/haptic-letters`, `/api/people/{id}/haptic-tests`):**
- Pattern = one long buzz (two for urgent device problems), a pause, then a 6-slot Braille cell read dots 1 to 6 (TAP where a dot is raised).
- Defaults: doorbell **D** (3 taps), motion **V** for visitor (4), package **I** for item (2), device problem **A** for alert (1, plus two long buzzes), test **Q** (5).
- **Two enforced rules**, for defaults and for per-person overrides: every pair of cells differs by at least 2 dots, **and every alert type has a different number of taps**.
  The second rule was added after the first hands-on feel test (see F16): dot distance alone let Doorbell and Motion both have 3 taps and feel nearly identical.
- Exports for any delivery path: plain words, Android `VibrationEffect` waveform (timings + amplitudes), Apple AHAP JSON.
- Alerts already carry the pattern in `Message.haptic`, ready for a channel that can vibrate (none exists yet).
- Perception test for patterns: record what the person said each pattern was; `GET .../haptic-tests` returns accuracy per alert type and which patterns get mixed up;
  the caregiver can then swap letters (validator refuses confusable swaps).

**Platform reality (read before promising anything):**
- **iPhone:** a developer-forum answer says custom vibration works only while the app is in the foreground and that the system owns Critical Alert behaviour
  (forum-reported, **not Apple documentation**). So on iPhone the vocabulary is for practice and the perception test, not for background Ring alerts.
- **Android:** a native app can play a waveform from a push message in the background (**from general knowledge; not verified, and we have no Android device**).
- Ring has no vibrating hardware; its support says it has no light or vibration accessories for deaf users. Vibration can only come from the person's own phone or watch.
- **No pattern has been felt on a real phone yet.** Timings (450 ms buzz, 220 ms slots, 140 ms taps) are starting guesses.
- The phone must be on and nearby (still the biggest practical risk).

**Prior art (do not claim novelty for vibration Braille itself):** V-Braille (2010), TactBack (2016, phone + smartwatch), Morse-SMS for a deafblind user on Android (2014),
Samsung Good Vibes (2019), and open-source projects HaptiBraille, HapticType and Sparsh. All are about reading *text*. None found ties vibration to Ring, a fixed alert vocabulary,
a perception test, or escalation. One survey paper notes deafblind people were mostly absent from the design and evaluation of these systems: that is the gap the interviews fill.
We chose **not** to test Sparsh (it could already render Ring's notification text as vibration on Android; unverified).

**Open questions for interviews:** can this person feel and tell apart these patterns; do they know Braille (many people who lose sight late don't, so also test
simple rhythm patterns with no Braille knowledge needed); how fast and how long is tolerable at 3 a.m.; phone vs watch; how they carry and charge the phone.

**Next steps:** (1) `ios/` holds a tiny foreground practice app (SwiftUI + Core Haptics; real iPhone only; free Apple ID works, rebuild every 7 days) with Feel, Test (perception quiz) and Tune tabs; **written but never compiled or run, so expect a first-build fix**; `tools/export_swift.py` regenerates its `Patterns.swift` (in `ios/HeedHaptics/HeedHaptics/` once the Xcode project exists) from `heed/haptics.py` and a test fails if they drift;
(2) decide whether an Android app is realistic without an Android device; (3) take printed pattern cards ("TAP rest rest TAP TAP rest") to interviews.

## 16. Staging tooling (Dec 18, 2026)
- `docs/STAGING.md`: step-by-step runbook (Playground first, then portal, tunnel, linking, real webhooks) with a findings table.
- `tools/ring_probe.py`: calls `/v1/devices`, status and snapshot with a Playground token (`RING_ACCESS_TOKEN`) or Heed's stored tokens (`--from-db`);
  prints key paths/types (not secrets), saves raw output to `probe_out/`, times snapshots and tries both timestamp units.
- `tools/send_test_webhook.py`: sends a correctly signed fake webhook to prove the tunnel + signature + worker path before Ring does.
- `DEBUG_TRACE_FILE`: opt-in JSON-lines trace of the SHAPE of real token-exchange, account-link and webhook requests (masked secrets, full webhook bodies). Staging only.
- Token exchange now reads the form by hand: a missing `client_id` or an extra field no longer produces a bare 422 before we can log what Ring sent.
- `app_integration_removed` now also purges our stored tokens for that account.
- Research notes from Ring's docs (Dec 18): all four URLs (Account Link, Token Exchange, Webhook, **App Homepage**) are required; staging and production URL sets are separate;
  staging users are authorised via Test > Log in with Ring (up to 10); Ring's FAQ says that flow runs the normal token exchange + account link, while one third-party project says it only
  grants staging access and linking happens from the app's Ring Appstore page: **unresolved until the first real run**.

## 17. Call-triggered vibration (hand-tested Dec 19, 2026)

**Result: it works.** On an iPhone, a Google Voice call from a number saved as a contact with a custom vibration made the phone play that
contact's vibration in **every scenario on the checklist**: unlocked, locked, silent switch on, Sleep Focus on, in a pocket, on a bed or nightstand.
No app was running on the phone. This is the only way found for a server-side Ring event to produce a custom vibration on a locked iPhone
(Apple stops Core Haptics when an app is backgrounded; web `vibrate` is unsupported on iOS and ignored by Chrome on Android 8+).

**Not yet recorded (do not claim until tested):** whether Door and Visitor were reliably *distinguishable by feel*; whether the contact name showed
and no "Spam Likely" label appeared; whether the vibration repeats the whole pattern on every ring; the exact Focus configuration used;
latency from a real Ring event to a buzz; behaviour with Twilio (a business provider) instead of Google Voice.

**What was built:** `VoiceCallChannel` (Twilio-style Calls API: one caller number per alert type from `VOICE_NUMBERS`, short ring then hang up,
spoken message if answered); answering the call **acknowledges** the alert through a signed status callback (`/webhooks/voice/{token}`, signature cross-checked
against Twilio's own library); **consent is enforced in code** (no `consent: true` on a `call` channel means no call, and the reason is recorded);
follow-up descriptions and notices never ring; `GET /api/people/{id}/contacts.vcf` exports the five Heed contacts with tap scripts;
`docs/CALL_VIBRATION_SETUP.md` is the caregiver's phone-setup guide. Request shape for the Calls API is unverified until a real call.

**Limits and risks:** the custom vibrations must be recorded by hand on the phone (cannot be installed from a file); the setup can silently break
(new phone, deleted contact, Focus change), so periodic test calls are needed (**planned, not built**); an answering machine counts as "answered"
(ring time is kept short); automated calls to a cell phone need the person's consent and may need carrier/provider registration (unchecked);
a Mac, iPad or Watch on the same Apple Account can take the call (see failure F18).

**What we can honestly say:** Apple does not let third-party apps play custom vibrations in the background; Heed gets the phone's own call
feature to do it, and owns the vocabulary, setup, testing, trigger, acknowledgement and escalation around it.

Failures and corrections added with this work:
| # | What went wrong | Cause | Fix / lesson |
|---|---|---|---|
| F17 | I told you Android web push could carry vibration patterns | The `vibrate` option is deprecated and Chrome on Android 8+ ignores it (sources conflicted; I should have said so) | Not relied on. Web vibration works only for Chromium on Android, foreground, after a tap; never on iPhone. |
| F18 | First call test rang the Mac, not the iPhone | Continuity ("Calls on Other Devices") sends cellular calls to Macs/iPads/Watches on the same Apple Account | Turn it off per device; added to the setup guide. |
| F19 | I offered a foreground "nightstand mode" as a route to real alerts | iOS stops the haptic engine when the app is backgrounded, closed, locked, killed or interrupted; the person cannot tell it has stopped | Dropped as a primary design; the call route replaces it. |
| F20 | My first call-channel test expected silence while the caregiver was also messaged | Test shared one recording channel for both | Correct behaviour; test now asserts the caregiver was told and Maria was not called. |

## 18. First real Ring data (Dec 20, 2026, Playground token, no server)

**Success.** `GET /v1/devices?include=status,capabilities` returned HTTP 200 in 0.7 s for the Playground's synthetic device. The token (from the Playground) lasted
30 minutes and carried the scope `ava.v1:read`. Response headers contained `x-request-id` (keep it for support tickets) and no rate-limit headers.

**VERIFIED shape (JSON:API):**
- `data[].attributes`: `name`, `image_url`.
- `data[].relationships`: `status`, `capabilities`, `configurations`, `location`; each is a pointer `{data: {type, id}, links: {related: "/v1/devices/..."}}`.
- `included[]` holds the content. `device-status` attributes: `online` (**boolean**), `reported_at` (ISO timestamp), `state` (null), `audio.snooze.{active, until}`.
- `meta.time` is the server time.

**Failure caught by real data (F21):** `list_devices` indexed `included` by the *device's own id* and looked for a key named `status`, so the online flag would never have been found.
Real Ring uses separate ids and the type name `device-status`. Fixed: `included` is indexed by (type, id) and resolved through each device's `relationships`, giving
`RingDevice.included["status"]`. Three new tests use the real shape (123 total). Lesson: the fake Ring was built from my assumptions, so it passed while being wrong; fixtures should be
copied from real responses (now done for devices).

**Still to inspect:** capabilities, configurations, location (use `python tools/ring_probe.py get <related link>`), the status endpoint, whether the Playground device can produce
snapshots/webhooks, and `reported_at` freshness (status can lag up to an hour, so a stale `reported_at` should count as "unknown", not "online").

| # | What went wrong | Cause | Fix / lesson |
|---|---|---|---|
| F21 | Device online status would never be read from Ring's real response | Code looked up status by device id under the key `status`; Ring links it via `relationships` and calls it `device-status` | Resolve relationships; tests with the real payload shape. |
| F22 | The Playground token (a JWT whose payload contains app and account identifiers) was pasted into chat inside the command line | Pasting a whole command | It expires in 30 minutes, but treat tokens, client ids and device ids as private; share only the probe's masked output. |

## 19. More real Ring data (Dec 21, 2026): capabilities, configurations, status

All three calls returned HTTP 200 for the Playground's synthetic device. **VERIFIED shapes:**
- `GET /v1/devices/{id}/capabilities`: supported capabilities are objects, unsupported ones are `null`. `button_press.supported: true` marks a doorbell. Also `video`
  (codecs, ratio 16:9, max 1080), `two_way_audio.supported`, `motion_detection.configurations`, `image_enhancements.configurations`, and nulls for tamper, flood, smoke,
  glass-break, contact, freeze, CO, battery and audio slots on this device.
- `GET /v1/devices/{id}/configurations`: `e2e_encryption.enabled` (bool), `motion_detection.enabled` (**the string "on"**, not a boolean), `motion_detection.motion_zones[]` (polygons of x/y vertices),
  `image_enhancements.{hdr, color_night_vision, ir_led_night_vision, auto_zoom_track}` ("off"), `audio.volume` (int), `privacy_zones[]`.
- `GET /v1/devices/{id}/status`: same attributes as the `included` status: `online` (bool), `reported_at`, `state`, `audio.snooze`. Every response carries `meta.time`.

**What we built from it (tests use these exact shapes):**
- Devices now record `is_doorbell`, `e2e_encryption`, `motion_enabled` and Ring's own `status_reported_at`, and the caregiver API exposes them.
- **Encrypted camera:** if end-to-end encryption is on, Ring blocks partner access to video, so Stage 2 is skipped immediately (no wasted retries). Instant alerts are unaffected.
- **New health check:** a camera that is assigned to a person with alerts on but whose Ring **motion detection is off** will never alert, silently. Heed now tells the caregiver once, then reports when it is fixed.
  A doorbell with motion off is not flagged (button presses still work).
- Config switches are parsed as "on"/"off" strings.

**Still UNVERIFIED:** the string used for "off" (assumed "off"); whether Smart Alerts (human/package/vehicle) appears anywhere in configurations (not seen in the printed fields; the probe only prints the first list element);
what a real indoor camera, a real doorbell or a contact sensor report (this was one synthetic device); `reported_at` here equalled the moment the token was issued, so it probably reflects the synthetic device, not real behaviour;
the Event History endpoint; snapshots.

## 20. First real snapshot request (Dec 21, 2026, Playground device)

**VERIFIED:**
- `POST /v1/devices/{id}/media/image/download` with `{"type": "at_timestamp", "timestamp": <epoch ms>}` and a token whose scope is only `ava.v1:read` returned **HTTP 303 in 0.72 s**.
  So read scope is enough for snapshots and the request body was accepted. (The first attempt returned 401 with an empty body only because the token had expired 17 hours earlier.)
- **Following the 303 to the pre-signed URL returned HTTP 416 with a small JSON error (211 bytes).** So "recording not ready / nothing covers that moment" can arrive at the *download* step, not only at the POST.
  The POST and the download share one `x-request-id`.

**Failure caught by real data (F23):** `snapshot_at` treated 416/425 as "not ready" only on the POST; on the download it raised a generic error, so Stage 2 would have given up on the first attempt and
never used its retry schedule. Fixed: 416/425 at the download step now raise `MediaNotReady` like on the POST; two new tests (134 total). The test fake can now script download statuses.

**Still UNVERIFIED:** the timestamp unit. A 416 is what you would also get for a timestamp far in the future, so a wrong unit cannot be ruled out until we see an image or try `--unit s`.
Also unknown: the body of the 416, how long a real recording takes to become fetchable, the image size and watermark, and any header saying recording vs stored still. The synthetic Playground device may never have recordings: a real camera is needed.
Probe: `python tools/ring_probe.py snapshot $DEVICE_ID --seconds-ago 10 --poll 60` now prints Ring's error body and retries every 5 s to measure time-to-available; try `--unit s` too.

| # | What went wrong | Cause | Fix / lesson |
|---|---|---|---|
| F23 | Snapshot retries would never have run | 416/425 was only recognised on the POST; Ring also returns it at the pre-signed download | Handle it at both steps; tests script the download status. |
| F24 | `read -s` hung the terminal; then `echo ${#TOKEN}` showed 35 | macOS caps a `read` line near 1024 chars (tokens are ~1300), and the clipboard held my command, not the token | Runbook now uses `pbpaste`, with a length check before and after. |

## 21. Snapshot semantics learned from real errors (Dec 21, 2026)

Experiments: three runs against the Playground device (`--seconds-ago 10`, `--poll 30`, and `--unit s`).

**VERIFIED:**
- **Timestamp unit is epoch milliseconds.** Ring's 416 error said `No media found in time range 1797895698193-1797895708193` for a requested `1797895703193`: it echoes our value in ms and searches
  **plus/minus 5 seconds** around it. So `at_timestamp` means "media overlapping a 10-second window centred on that moment".
- **Error body shape:** `{"errors":[{"id": <request id>, "status": "416", "code": "MEDIA_NOT_FOUND", "detail": "...", "meta": {"timestamp": "..."}}]}`. `id` equals the `x-request-id` header: quote it in support tickets.
- **Two different failures:** `416 MEDIA_NOT_FOUND` = the time is valid but no recording overlaps it (so far); `403 TIME_RANGE_NOT_AUTHORIZED` ("not within authorized boundaries") = the time is outside the allowed window
  (a seconds value read as ms lands in 1970). A 403 here is NOT a bad token.
- Timing: the POST takes about 0.4 to 0.7 s and the download step about 0.3 s, so one attempt costs roughly one second.
- The Playground's synthetic device has **no media**: six attempts over 29 s all returned MEDIA_NOT_FOUND. It cannot tell us how long a real recording takes to appear.

**Decisions:** exceptions now carry Ring's error `code`; `MEDIA_NOT_FOUND` stays retryable; `TIME_RANGE_NOT_AUTHORIZED` is still retried (cheap, and giving up early would lose a description)
but is logged distinctly. Revisit once a real camera shows whether 403 ever precedes a recording.

**Still UNVERIFIED:** time from motion to a fetchable recording; image size, watermark and any recording-vs-still header; whether the window is always exactly 5 s; what `latest_in_range` looks like.
Next: link the kit camera (portal + tunnel) and run `--poll 90` right after real motion.

## 22. Portal notes (Dec 22, 2026)
- The Test page stays locked until App information (four tabs for a Public app) and Account linking are saved. Drafts and placeholder images are in `portal/` (outputs), within Ring's character limits.
- Account linking has **Staging** and **Production** tabs; Production offers "Copy from staging settings". Changing the Account Link, App Homepage or Token Exchange URL after validation means validating again.
- **Test with Ring Emulator** (virtual user, locations, cameras/doorbells, on-demand events) needs no Ring account or devices and sends signed webhooks to the staging Webhook URL: the quickest source of real payloads.
  `tools/dev_setup.py` (dev only) assigns the emulator's devices to a person so alerts fire.
- Ring's docs say staging users need a US Ring account with an active Ring Protection plan, and only US-located devices are supported.

## 23. First real account link (Dec 22, 2026, Ring Emulator virtual user): VERIFIED against Ring

The whole one-way linking flow worked end to end against Ring's real servers (the browser landed on `/welcome` showing the linked email).

**Verified from the trace:**
- **Token exchange request:** `application/x-www-form-urlencoded`, fields exactly `client_id` and `code` (74 characters). Our reply was accepted; the token response carried scope `ava.v1:read` and `expires_in` 14400 (4 h).
- **Order:** token exchange (19:23:09), then the browser opened the Account Link URL (19:23:15). The two device webhooks arrived within a second of the link.
- **Account Link query:** `nonce` and `time` only; `time` is epoch **milliseconds**; the nonce is 43 characters (base64url of a 32-byte HMAC, no padding); it matched an unclaimed account and was fresh. Our `users/me`, `app-integrations` POST and PATCH calls were accepted.
- **Webhooks (real):** sender `Java-http-client/25.0.5.1`; headers `accept-encoding, content-length, content-type, host, user-agent, x-signature` (+ ngrok's `x-forwarded-*`), no `accept` header; `X-Signature` is `sha256=<64 hex>` and verified.
  `meta` = `{version: "1.1", time: <ISO, nanoseconds, Z>, request_id: <32 hex chars, NOT a UUID>, account_id}`. `data.id` = `<source>_<type>_<timestamp>`.
  `app_integration_added`: `attributes.source` = the **account id**, `source_type` "users". `device_added`: `attributes.source` = the **device id**, `source_type` "devices",
  plus `relationships.devices.links.self = /v1/devices/<id>`. One `device_added` per virtual device, same timestamp.
- **Latency:** an event's own `timestamp` to Ring's `meta.time` was about 150 to 230 ms (Ring to our server added little on top).
- ngrok's free-plan warning page did not interfere with the emulator or the redirect.

**Failures and fixes from this round:**
| # | What went wrong | Cause | Fix / lesson |
|---|---|---|---|
| F25 | A freshly booted server would skip its first token refresh and device sync | Worker timers started at `0.0` and were compared with `time.monotonic()` (seconds since BOOT) | Timers start at "never ran" (-inf); regression test fakes 5 s of uptime. Found because the sandbox clock was young. |
| F26 | New devices would sit unlabeled and unclassified for up to an hour | `device_added` carries only the device id and the full sync ran hourly | The worker now syncs promptly (at most every 30 s) when a device has never been read; test added. |
| F27 | Emulator said "No device types available for this app" | The app's Compatibility device filters had to be set (scopes already showed Cameras and Doorbells) | Selected device types on the Compatibility tab, saved, retried: worked. Lesson: the emulator reads the listing's device types. |

**Still UNVERIFIED:** motion and button-press payloads (not yet triggered), `device_offline`/`device_online` payloads, `sub_type` location, snapshot timing against a real recording (the emulator's cameras have no real media; the kit camera is needed),
what `subscription_*` events look like, and behaviour of real (not virtual) accounts.

## 24. A day of real worker logs (Dec 22-23, 2026): VERIFIED and FIXED

The worker ran for about 24 hours against Ring's real servers with the emulator's linked account.

**Verified:**
- **Refresh tokens rotate correctly in the real world.** Four `POST oauth.ring.com/oauth/token` refreshes, each HTTP 200, each followed by successful API calls with the new access token (so the stored, rotated refresh token was valid every time).
- The hourly sync (`GET /v1/devices?include=status,capabilities`, then per-device `configurations` and `status`) returned 200 on every cycle.
- The worker survives a laptop sleeping: hourly polls stretched to 69-76 minutes because macOS's monotonic clock does not advance during sleep. Harmless in development; a server does not sleep.
- Before the quick-sync fix the first device read happened 54 minutes after the link (the next hourly poll), as predicted. Restart the worker to pick up the new code.

**Failures and fixes:**
| # | What went wrong | Cause | Fix / lesson |
|---|---|---|---|
| F28 | The worker's INFO log printed every request URL | `httpx` logs full URLs at INFO. Snapshot downloads use **pre-signed media URLs**, which grant access to a customer's image, and every URL carries device ids | `heed/logging_setup.py` keeps `httpx`/`httpcore` at WARNING (worker and web app); test added. Never log request URLs. |
| F29 | Two redundant Ring calls per device per hour | The sync already receives each device's status via `include=status`, then the worker asked for it again | Only poll a device's status when the list did not provide one. |
| F30 | Web access logs record sensitive URL parts | uvicorn's access log prints the full request line: the Account Link `nonce`, the acknowledge link token (a secret), and webhook paths | Run with `--no-access-log` (README run line updated). Consider redaction before production. |

Operational notes: device ids and account ids appear in URLs and event ids; they are not secrets but are private, so keep logs and traces local and short-lived.

## 25. First real alerts end to end (Dec 23, 2026, Ring Emulator events)

Three events triggered from the emulator (two motion, one doorbell press) each produced an alert in the worker:
`Motion was detected. (Playground Device)` at 12:38:15 and 12:38:23, and `Someone is at the door. (Playground Device)` at 12:38:25.

**Verified:** the real `motion_detected` and `button_press` event type names match our constants; the signed webhook, worker, device lookup, person assignment and alert wording all work on real Ring traffic;
the per-device cooldown behaves (the second motion came 8 s after the first, outside the 5 s cooldown; the doorbell press is a different event type and always alerts).

**Observed, not yet fixed:** both virtual devices are named "Playground Device", so an alert cannot say which device fired. Real devices carry customer-chosen names and the caregiver can rename any device (`PATCH /api/devices/{id}`).
That log was from a worker started before the quick-sync and URL-logging fixes: restart it after copying new files.

**Dev tooling:** `LogChannel` now prints the one-tap acknowledge link (marked `[ack: ...]`), so the acknowledge page and escalation timing can be tried through the tunnel. It is a dev-only channel: the link is a secret, never use this channel in production.

**Still UNVERIFIED:** the raw bodies of `motion_detected` / `button_press` (where `sub_type` sits, any classification fields), `device_offline` / `device_online`, the acknowledge and escalation loop with real alerts, and snapshots from a camera with real recordings.

## 26. Acknowledge loop timing and two safety gaps (Dec 23, 2026, restarted worker)

**Verified with real Ring emulator events:** alerts fired and each reminder followed its alert by 60.3 s (the configured 60 s plus up to one 2 s tick); each alert has its own acknowledge link;
the URL-logging fix works (no `httpx` request lines after the restart). The pasted log ended before the escalation window, and with no SMS configured a failed escalation wrote nothing to the log.

| # | Gap found | Risk | Fix |
|---|---|---|---|
| F31 | A failed delivery (for example the escalation text) was only recorded in the database | The worker log looked healthy while nobody had been told | `_deliver` now logs `delivery FAILED: audience, kind, channel, reason` at WARNING (never phone numbers). |
| F32 | After downtime, Ring's webhook retries (about 1 hour) would be processed as fresh alerts | "Someone is at the door" an hour late, to someone who may be alarmed or confused | Events older than `ALERT_MAX_AGE_S` (default 600) never alert the person; they are logged and written to the activity log as `stale_event_skipped`. An event with no timestamp still alerts. |

Test fixtures used a fixed old timestamp and began failing under the new guard (which is the guard working); the helper now stamps events with the current time.

**Open design question:** should the caregiver be told "Heed was down and missed N events"? Not built.

## 27. The escalation that went to nobody (Dec 23, 2026)

**What happened:** after the reminder, a minute passed and nothing appeared in the worker log. The alert had in fact been marked `escalated`, but the caregiver had **no phone number**
(`tools/dev_setup.py` only sets one when given `--caregiver-phone`), so `_deliver` looped over an empty target list: no message, no error, no log line, no database trace.

| # | What went wrong | Why it matters | Fix |
|---|---|---|---|
| F33 | An empty list of recipients was treated as success | The core promise is "tell a human if the alert was missed"; escalating to nobody looked identical to escalating to somebody | `_deliver` now treats "nobody to notify" as a failure: logs `NOBODY TO NOTIFY` at ERROR and records a failed delivery (`channel=none`). Applies to the person's channels and to the caregiver. |
| F34 | Nothing told the caregiver (or a developer) that escalation could not work | A caregiver could finish setup without a phone number | `GET /api/people` returns `escalation_ready`; `dev_setup.py` warns when the phone is missing. The real setup UI must make this unmissable and block "finish" until a phone or other escalation channel is set. |

**Design note:** the caregiver's phone is currently the only escalation address, and health warnings use it too. If it is missing, Heed cannot even warn about that. Needs an alternative (email, a second contact) before launch.
