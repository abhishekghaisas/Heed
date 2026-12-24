"""Opt-in staging trace: records the SHAPE of the first real requests from Ring so guesses can be checked against reality.

Off unless DEBUG_TRACE_FILE is set. Writes JSON lines to that local file (gitignored). Never records tokens, codes, secrets or
signatures in full (masked to a short prefix plus length). Webhook bodies ARE written in full (they hold device and account ids
and nothing secret), so keep the file local, delete it when done, and never enable this in production.
"""
import json
import time


def mask(value) -> str:
    s = "" if value is None else str(value)
    return f"{s[:4]}…(len {len(s)})" if s else "(empty)"


def trace(settings, kind: str, **fields) -> None:
    path = getattr(settings, "debug_trace_file", "")
    if not path:
        return
    rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": kind, **fields}
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass  # tracing must never break a request