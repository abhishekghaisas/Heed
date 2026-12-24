"""Look at what Ring REALLY returns, so the guesses in the README can become facts.

    python tools/ring_probe.py devices
    python tools/ring_probe.py status <device_id>
    python tools/ring_probe.py snapshot <device_id> [--seconds-ago 10 | --ts <epoch>] [--unit ms|s] [--component <id>]
    python tools/ring_probe.py get /v1/devices/<id>/capabilities     # any GET path; follow the `links.related` paths from `devices`

Token source (pick one):
  * RING_ACCESS_TOKEN=<token>   e.g. copied from the Ring Developer Playground (no server needed), or
  * --from-db                   use the tokens Heed stored after "Log in with Ring" (needs your .env; refreshes if needed).

Output goes to ./probe_out/ (gitignored: it holds real device data). Prints key paths and types, not secrets.
"""
import argparse
import json
import os
import pathlib
import sys
import time
import uuid

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
OUT = pathlib.Path("probe_out")
BASE = os.environ.get("RING_API_BASE", "https://api.amazonvision.com")


def hardware_id() -> str:
    OUT.mkdir(exist_ok=True)
    f = OUT / "hardware_id.txt"
    if not f.exists():
        f.write_text(str(uuid.uuid4()))
    return os.environ.get("RING_HARDWARE_ID") or f.read_text().strip()


def get_token_and_hw() -> tuple[str, str]:
    if "--from-db" in sys.argv:
        from sqlalchemy import select

        from heed.config import get_settings
        from heed.db import RingAccount, make_engine, make_session_factory
        from heed.ring_client import RingClient
        from heed.security import TokenCipher
        from heed.tokens import get_access_token

        s = get_settings()
        db = make_session_factory(make_engine(s.database_url))()
        acct = db.scalar(select(RingAccount).order_by(RingAccount.id.desc()))
        if acct is None:
            sys.exit("no Ring account in the database yet: finish 'Log in with Ring' first")
        return get_access_token(db, TokenCipher(s.token_enc_key), RingClient(s), acct), acct.hardware_id
    tok = os.environ.get("RING_ACCESS_TOKEN")
    if not tok:
        sys.exit("set RING_ACCESS_TOKEN (from the Playground) or pass --from-db")
    return tok, hardware_id()


def describe_token(token: str) -> None:
    """Print the token's expiry and scopes by reading its payload locally (nothing is sent anywhere, nothing secret is printed)."""
    import base64

    try:
        payload = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=" * (-len(token.split(".")[1]) % 4)))
        left = int(payload["exp"] - time.time())
        state = f"expires in {left // 60} min" if left > 0 else f"EXPIRED {(-left) // 60} min ago: get a fresh token from the Playground"
        print(f"token: scopes={payload.get('scopes')}  {state}")
    except Exception:
        print("token: could not read expiry (not a JWT?)")


def headers(token: str, hw: str, json_body: bool = False) -> dict:
    h = {"Authorization": f"Bearer {token}", "User-Agent": "Heed-probe/0.1", "Hardware_Id": hw}
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def shape(obj, path="$", depth=0, out=None):
    """Print key paths with types and a short, masked example. Lists of typed objects show the first of EACH type."""
    out = [] if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            shape(v, f"{path}.{k}", depth + 1, out)
    elif isinstance(obj, list):
        out.append(f"{path}  list[{len(obj)}]")
        seen = set()
        for i, item in enumerate(obj):
            key = item.get("type") if isinstance(item, dict) else None
            if key in seen:
                continue
            seen.add(key)
            shape(item, f"{path}[{i}]", depth + 1, out)
            if key is None:
                break
    else:
        ex = str(obj)
        if any(w in path.lower() for w in ("email", "token", "phone", "address")) or len(ex) > 30:
            ex = ex[:3] + "…"
        out.append(f"{path}  {type(obj).__name__}  e.g. {ex}")
    return out


def save(name: str, text: str | bytes):
    OUT.mkdir(exist_ok=True)
    (OUT / name).write_bytes(text if isinstance(text, bytes) else text.encode())
    print(f"   saved probe_out/{name}")


def cmd_devices(a, token, hw):
    t = time.time()
    r = httpx.get(f"{BASE}/v1/devices?include=status,capabilities", headers=headers(token, hw), timeout=20)
    print(f"GET /v1/devices -> HTTP {r.status_code} in {time.time() - t:.2f}s")
    print("  response headers:", sorted(r.headers.keys()))
    if not r.is_success:
        return print("  body:", r.text[:300])
    save("devices.json", json.dumps(r.json(), indent=2))
    print("\n".join("  " + l for l in shape(r.json())))
    print("\n  Your devices (ids shown only in YOUR terminal; do not paste them):")
    for d in r.json().get("data", []):
        print(f"    {d['id']}   name={d.get('attributes', {}).get('name')}")
        for rel, v in (d.get("relationships") or {}).items():
            print(f"      {rel}: {(v.get('links') or {}).get('related')}")


def cmd_status(a, token, hw):
    r = httpx.get(f"{BASE}/v1/devices/{a.device_id}/status", headers=headers(token, hw), timeout=20)
    print(f"GET status -> HTTP {r.status_code}")
    if r.is_success:
        save(f"status_{a.device_id[-6:]}.json", json.dumps(r.json(), indent=2))
        print("\n".join("  " + l for l in shape(r.json())))
    else:
        print("  body:", r.text[:300])


def cmd_get(a, token, hw):
    r = httpx.get(f"{BASE}{a.path}", headers=headers(token, hw), timeout=20)
    print(f"GET {a.path.split('/')[-1]} -> HTTP {r.status_code}")
    if r.is_success:
        name = "get_" + a.path.strip("/").replace("/", "_")[-40:] + ".json"
        save(name, json.dumps(r.json(), indent=2))
        print("\n".join("  " + l for l in shape(r.json())))
    else:
        print("  body:", r.text[:300])


def cmd_snapshot(a, token, hw):
    ts_s = a.ts if a.ts is not None else time.time() - a.seconds_ago
    ts = int(ts_s * 1000) if a.unit == "ms" else int(ts_s)
    body = {"type": "at_timestamp", "timestamp": ts}
    if a.component:
        body["components"] = [{"component_id": a.component}]
    start = time.time()
    attempt = 0
    while True:
        attempt += 1
        got = _snapshot_once(a, token, hw, body, attempt, start)
        if got or time.time() - start >= a.poll:
            return
        time.sleep(5)


def _snapshot_once(a, token, hw, body, attempt, start) -> bool:
    """One POST + download. Returns True when an image was saved. Prints Ring's error body when something fails."""
    t0 = time.time()
    r = httpx.post(f"{BASE}/v1/devices/{a.device_id}/media/image/download", headers=headers(token, hw, True), json=body,
                   follow_redirects=False, timeout=30)
    t1 = time.time()
    print(f"[attempt {attempt}, +{t0 - start:.0f}s] POST snapshot (timestamp={body['timestamp']}, unit={a.unit}) -> HTTP {r.status_code} in {t1 - t0:.2f}s")
    if attempt == 1:
        print("  response headers:", {k: v for k, v in r.headers.items() if k.lower() not in ("set-cookie", "location")})
    if r.status_code in (416, 425, 403) and r.status_code != 403 or (r.status_code == 403 and "time range" in r.text.lower()):
        print("  body:", r.text[:300], "\n  (416/425 = recording not ready; 403 'time range' = no recording at that time)")
        return False
    if r.status_code in (401, 403):
        print("  Ring rejected the token. If it says EXPIRED above, get a new one; otherwise the token's scopes may not cover media.")
        return False
    if r.status_code != 303 or "location" not in r.headers:
        print("  unexpected; body:", r.text[:300])
        return False
    img = httpx.get(r.headers["location"], timeout=30)  # pre-signed URL: no Authorization header
    print(f"  GET pre-signed image -> HTTP {img.status_code}, {len(img.content)} bytes, {time.time() - t1:.2f}s")
    if not img.is_success:
        # Seen live (Dec 21 2026): 303 on the POST, then 416 here with a small JSON body = no recording covers that moment yet
        print("  image headers:", {k: v for k, v in img.headers.items() if k.lower() in ("content-type", "content-length")})
        print("  body:", img.text[:300])
        return False
    print("  image headers:", {k: v for k, v in img.headers.items() if k.lower() in ("content-type", "content-length") or "x-" in k.lower()})
    save(f"snapshot_{int(time.time())}.jpg", img.content)
    print(f"  IMAGE AVAILABLE after {time.time() - start:.1f}s ({attempt} attempt(s))")
    try:
        import io

        from PIL import Image

        from heed.vision import mean_luminance
        with Image.open(io.BytesIO(img.content)) as im:
            print(f"  image size {im.size[0]}x{im.size[1]}, mean luminance {mean_luminance(img.content):.0f}/255")
    except Exception as e:  # pragma: no cover
        print("  (could not inspect image:", type(e).__name__, ")")
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from-db", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices")
    s = sub.add_parser("status"); s.add_argument("device_id")
    g = sub.add_parser("get"); g.add_argument("path", help="e.g. /v1/devices/<id>/capabilities")
    n = sub.add_parser("snapshot"); n.add_argument("device_id")
    n.add_argument("--seconds-ago", type=float, default=10.0)
    n.add_argument("--ts", type=float, help="epoch SECONDS to request (overrides --seconds-ago)")
    n.add_argument("--unit", choices=["ms", "s"], default="ms", help="unit sent to Ring (docs unclear; try both)")
    n.add_argument("--component")
    n.add_argument("--poll", type=int, default=0, metavar="SECONDS",
                   help="keep retrying every 5 s for up to this long until an image arrives (measures how long a recording takes to appear)")
    a = ap.parse_args()
    token, hw = get_token_and_hw()
    describe_token(token)
    {"devices": cmd_devices, "status": cmd_status, "snapshot": cmd_snapshot, "get": cmd_get}[a.cmd](a, token, hw)


if __name__ == "__main__":
    main()