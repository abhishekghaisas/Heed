# Staging session: first real contact with Ring

Goal: turn every UNVERIFIED item in the build log (`docs/BUILD_LOG.md`) into a fact (or a bug). Do the steps in order; each one needs less setup than the next.
Use YOUR OWN Ring account and devices only, and only point the indoor camera where everyone in view has agreed.

## 0. Before you start
- Identity verification done in the Developer Portal (required before submitting; do it now anyway).
- Ring shows the Client ID, Client Secret and HMAC key **once** at app creation: put them straight into a password manager and `.env`.
- Never paste real tokens, the client secret or the HMAC key into chat, an issue, or a commit.

## 1. See real payloads first: no tunnel, no server (15 minutes)
1. Open the Ring Developer **Playground** (`developer.amazon.com/ring/console/playground`) with your dev Ring account.
2. If it shows an access token, copy it. (Whether and how it shows one is unverified: look for a "token", "copy" or "authorize" control. If there is none, skip to step 4 and use `--from-db` later.)
3. In a terminal:
   ```
   # macOS: copy the token (Cmd+C), then run the next two lines. (`read -s` hangs: Mac terminals cap a line at ~1024 chars and tokens are longer.)
   export RING_ACCESS_TOKEN=$(pbpaste) && pbcopy < /dev/null     # takes the token from the clipboard, then empties the clipboard
   echo ${#RING_ACCESS_TOKEN}                                    # prints the token LENGTH (over 1000); 0 means the copy failed
   python tools/ring_probe.py devices
   python tools/ring_probe.py status <device_id from the output>
   ```
   Output is saved under `probe_out/` (gitignored). Compare to the guesses in `docs/BUILD_LOG.md`: device attribute names, status shape, capability names.
4. Snapshot timing and the timestamp unit (needs a recording to exist, so walk in front of the camera first):
   ```
   python tools/ring_probe.py snapshot <device_id> --seconds-ago 10 --unit ms
   python tools/ring_probe.py snapshot <device_id> --seconds-ago 10 --unit s     # if ms is rejected
   ```
   Repeat at 2, 5, 10, 30 seconds after you moved. Note: HTTP codes (303, 416, 425, 403), time to first image, image size, mean luminance, and any response header that says recording vs still.

## 2. Create the app (Developer Portal)
1. Console > **Create New App**; accept the agreement; **download the credentials**; Continue to App. For the Challenge, create the app the way your finalist letter/onboarding kit says (the docs also describe "Private App" with the **Cameras and Doorbells** scope; confirm which applies to you).
2. **Account Linking > Staging settings** tab (staging and production are separate), enter all four (all are required):

| Portal field | URL |
|---|---|
| Account Link URL | `https://<tunnel>/ring/link` |
| Token Exchange URL | `https://<tunnel>/ring/token-exchange` |
| Webhook URL | `https://<tunnel>/webhooks/ring` |
| App Homepage URL | `https://<tunnel>/welcome` |

## 3. Public HTTPS tunnel
Ring needs HTTPS URLs that stay the same while you test. Prefer a tunnel with a **stable hostname** (e.g. an ngrok static domain or a Cloudflare named tunnel: check current free-tier terms), otherwise you must re-enter all four URLs every restart.
Running on your laptop means Ring API calls leave from a home IP, so the datacenter-IP 406 problem noted in `docs/BUILD_LOG.md` should not appear yet.

## 4. Configure and run
```
cp .env.example .env     # fill in RING_CLIENT_ID, RING_CLIENT_SECRET, RING_HMAC_KEY, TOKEN_ENC_KEY, SESSION_SECRET
# set: PUBLIC_BASE_URL=https://<tunnel>   COOKIE_SECURE=true   DEBUG_TRACE_FILE=staging_trace.jsonl
rm -f heed.db            # fresh schema (no migrations yet)
uvicorn heed.main:app_factory --factory --port 8000      # terminal 1
python -m heed.worker                                    # terminal 2
```
Prove the path before Ring is involved: `python tools/send_test_webhook.py https://<tunnel>/webhooks/ring --account test --device test`
should print `HTTP 200`. If not, fix the tunnel first (it also writes a `webhook` line to the trace).

## 5. Link your dev Ring account
1. Portal > your app > **Test** > **Log in with Ring** (staging users) and authorize.
2. Watch `staging_trace.jsonl` (`tail -f staging_trace.jsonl`). Expected order: `token_exchange_request`, `token_exchange_result ok`, `account_link_request`, `account_link_match matched`, `account_link_result ok`.
3. **Branch.** Ring's own FAQ says this Connect step runs the full linking flow (token exchange, then Account Link URL). One third-party project says it only grants staging access and you must then link from the app's Ring Appstore page (`ring.com/appstore/<your-app>`). If no `token_exchange_request` line appears, try the Appstore-page route. Record which one worked.
4. The portal's **Test > Validate account linking** (Ring Emulator) tab runs the linking flow and lists the URLs it will use: run it once; it is the closest thing to certification.
5. If a step fails, the trace line before the failure says what Ring actually sent (field names, nonce length, age of `time`).

## 5b. Fastest route to real webhooks: the Ring Emulator (no Ring account or camera needed)
Test page > **Test with Ring Emulator** (Ring's guide: develop.html, "Test with Ring Emulator"). Keep `tail -f staging_trace.jsonl` and the worker terminal open.
1. **Create virtual user** (first name, last name, an email; use a throwaway address).
2. User page > **Locations** > **Add location** > **Generate location**.
3. Location page > **Add virtual device**: add a doorbell AND a camera (Battery Doorbell Plus / Outdoor Cam / Indoor Cam).
4. **Link account**: Ring opens your Account Link URL in a new tab (click through ngrok's warning page if it appears). Expect the trace order from step 5, then **Linked** in the portal.
   Ring then sends `app_integration_added` and a `device_added` per device to your webhook.
5. In another terminal: `python tools/dev_setup.py` (dev only: gives the linked caregiver a person "Maria" with a log-only channel and assigns every device).
6. On a device card, **Trigger an event** (motion, doorbell press, classifications such as vehicle), then watch the worker terminal for `LOG CHANNEL -> ...: Someone is at the door.`
   Open `http://127.0.0.1:4040` too. Turn **Online** off on a device to trigger `device_offline` (the health message appears after the grace period; set `DEVICE_OFFLINE_GRACE_S=10` in `.env` to see it quickly).
7. Record in the findings table: each event's real `type`, where `sub_type` sits, the timestamp, `source`, and the `device_added` / `app_integration_added` payloads.
8. Then run **Validate account linking > Validate staging settings** (about 5 minutes; Ring signs in on your page and confirms the integration becomes active).
Subscription events in the emulator are not relevant yet.

## 6. Real devices and events
```
python tools/ring_probe.py --from-db devices          # note: --from-db goes BEFORE the subcommand
```
Then: assign a person and a camera through the API (`/api/people`, `PATCH /api/devices/{id}`), walk in front of the camera, and read the `webhook` trace line:
where is `sub_type` (`data.subType` or `attributes.sub_type`)? Is `timestamp` epoch ms? Does it match the clock time you moved? Is `X-Signature` really `sha256=<hex>`? Which other headers are present?

## 7. Findings table (fill in, then change code and the build log)
| Question | Guess in code | What Ring actually does | Code to change |
|---|---|---|---|
| Playground gives a token? how | unknown | **Yes** (Dec 20): JWT, 30-min life, scope `ava.v1:read` | done |
| Device list: name / type field names | `name`, `description` | **`attributes.name`, `image_url`**; status/capabilities/configurations/location via `relationships` | done (F21) |
| Status payload shape | `status`/`online` keys | **`online` bool, `reported_at` ISO, `state`, `audio.snooze`** inside `included` type `device-status` | done; still check `GET .../status` |
| Log in with Ring triggers token exchange? | yes (FAQ) | untested; the Emulator's Link account does (Dec 22) | step 5 |
| Token exchange form fields | `code`, `client_id` | **Verified Dec 22**: form-encoded, `client_id` + `code` (74 chars) | done |
| Account link query params | `nonce`, `time` (ms) | **Verified Dec 22**: `nonce` (43 chars), `time` in ms | done |
| Capabilities / configurations / status shapes | unknown | **Verified Dec 21** (`docs/BUILD_LOG.md` section 19) | done |
| Webhook header / signature format | `X-Signature: sha256=hex` | **Verified Dec 22**: `sha256=` + 64 hex; sender `Java-http-client`; `request_id` is 32 hex | done |
| `sub_type` location | both parsed | | `worker.parse_event` |
| Webhook `timestamp` unit / vs recording | epoch ms | | `worker.parse_event` |
| Snapshot timestamp unit accepted | ms | **ms, verified**: Ring searches +/-5 s around it; seconds gives 403 TIME_RANGE_NOT_AUTHORIZED (`docs/BUILD_LOG.md` section 21) | done |
| Where is "not ready" signalled | POST: 416/425/403 | **Also at the pre-signed download (416)** (F23) | done |
| Delay: motion to snapshot available | unmeasured (retry 5-30 s) | | `description_retry_schedule_s` |
| Snapshot size, watermark, luminance | unknown | | `vision` thresholds |
| Event types seen besides motion/button | none | | `worker.handle_event` |

## 8. Clean up
Delete `staging_trace.jsonl` and `probe_out/` when finished (real device and account data). Turn `DEBUG_TRACE_FILE` off. Update `docs/BUILD_LOG.md`: move each confirmed item from UNVERIFIED to VERIFIED, and add any failure to the failures table.
