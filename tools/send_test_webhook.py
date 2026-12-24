"""Send a correctly SIGNED fake webhook to YOUR server, to prove the tunnel + signature + worker path before Ring sends real ones.

    python tools/send_test_webhook.py https://<your-tunnel>/webhooks/ring --account <ring_account_id> --device <device_id> [--type motion_detected]

Uses RING_HMAC_KEY from .env. The payload follows Ring's documented v1.1 shape; a real event may differ (that is what the trace is for).
"""
import argparse
import hashlib
import hmac
import json
import pathlib
import sys
import time
import uuid

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from heed.config import get_settings  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("url")
ap.add_argument("--account", required=True)
ap.add_argument("--device", required=True)
ap.add_argument("--type", default="button_press")
a = ap.parse_args()
key = get_settings().ring_hmac_key
body = json.dumps({"meta": {"version": "1.1", "request_id": str(uuid.uuid4()), "account_id": a.account},
                   "data": {"id": "test", "type": a.type, "attributes": {"source": a.device, "source_type": "devices",
                                                                          "timestamp": int(time.time() * 1000)}}}).encode()
sig = "sha256=" + hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
r = httpx.post(a.url, content=body, headers={"X-Signature": sig, "Content-Type": "application/json"}, timeout=10)
print(f"HTTP {r.status_code}: {r.text[:100]}")