"""Stage 2: turn a snapshot into a hedged plain-language sentence. Best effort; Stage 1 never waits on this.

Guardrails live HERE, in code, not just in the prompt: Ring's Computer Vision Guidelines warn that vision
models state wrong things confidently, cameras are wide-angle and high, and subjects can be 2-10% of the frame.
We therefore (1) skip dark frames before spending a model call, (2) force a structured answer with a quality
field, (3) reject any text that claims absence/safety or identifies someone, (4) always hedge.
"""
import base64
import io
import json
import re
from dataclasses import dataclass

import httpx

from .config import Settings

UNCLEAR = "The camera picture was too unclear to describe."
TOO_DARK = "It was too dark to make out what is there."

PROMPT = (
    "You describe a still image from a home camera for an older adult who may not be able to see their phone. "
    "Reply with ONLY a JSON object: {\"quality\": \"clear\"|\"unclear\", \"summary\": string}. "
    "Rules for summary: one short sentence, plain words, start with 'Looks like' or 'It seems'. "
    "Describe only what is visible: number of people (if you can tell), what they carry or do, a vehicle, a package, an animal. "
    "NEVER say nobody/no one is there, never say it is safe or nothing is happening, "
    "never name or identify anyone, never guess age, gender, race, or intent. "
    "The image has a Ring watermark; ignore it. If subjects are tiny, dark, blurry or you are unsure, set quality to 'unclear'."
)

_FORBIDDEN = [
    r"\bno ?one\b", r"\bnobody\b", r"\bempty\b", r"\bnothing\b", r"\bsafe\b", r"\bsecure\b", r"\bharmless\b",
    r"\bno[- ]one\b", r"\bnot (a )?(threat|danger)\b", r"\bsuspicious\b", r"\bdangerous\b", r"\bthreat",
    r"\bI recogni[sz]e\b", r"\brecogni[sz]ed\b", r"\bnamed\b", r"\bknown to\b", r"\blooks like (mr|mrs|ms|dr)\b",
    r"\b(elderly|teen|teenage|teenager|child|children|kid|kids|boy|girl|man|men|woman|women|male|female|guy|lady)\b",
    r"\b(black|white|asian|latino|hispanic)\s+(person|people|individual)\b",
]
_FORBIDDEN_RE = re.compile("|".join(_FORBIDDEN), re.IGNORECASE)
_HEDGE_RE = re.compile(r"^(looks like|it seems|it looks like|seems like|appears)", re.IGNORECASE)


@dataclass
class VisionResult:
    quality: str  # clear | unclear
    summary: str


def mean_luminance(image_bytes: bytes) -> float | None:
    """0-255 mean brightness, or None if the bytes are not a readable image."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as im:
            g = im.convert("L")
            g.thumbnail((64, 64))
            px = g.tobytes()
        return sum(px) / len(px) if px else None
    except Exception:
        return None


def check_summary(text: str) -> str | None:
    """Return the sentence if it passes the guardrails, else None. Truncates to one sentence."""
    text = (text or "").strip().replace("\n", " ")
    if not text or len(text) > 300:
        return None
    if _FORBIDDEN_RE.search(text):
        return None
    if not _HEDGE_RE.match(text):
        return None
    m = re.match(r"^(.+?[.!?])(\s|$)", text)
    sentence = (m.group(1) if m else text).strip()
    return sentence if sentence.endswith((".", "!", "?")) else sentence + "."


class VisionProvider:
    def describe(self, image: bytes) -> VisionResult:  # pragma: no cover - interface
        raise NotImplementedError


class FakeVision(VisionProvider):
    def __init__(self, result: VisionResult | Exception):
        self.result = result
        self.calls = 0

    def describe(self, image: bytes) -> VisionResult:
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class ClaudeVision(VisionProvider):
    """Claude Messages API (image + text). Needs vision_enabled and vision_api_key; unmeasured for cost/latency."""

    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.s = settings
        self.http = http or httpx.Client(timeout=20.0)

    def describe(self, image: bytes) -> VisionResult:
        body = {
            "model": self.s.vision_model,
            "max_tokens": 200,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                              "data": base64.b64encode(image).decode()}},
                {"type": "text", "text": PROMPT},
            ]}],
        }
        r = self.http.post(
            "https://api.anthropic.com/v1/messages", json=body,
            headers={"x-api-key": self.s.vision_api_key, "anthropic-version": self.s.vision_api_version,
                     "content-type": "application/json"},
        )
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
        text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
        d = json.loads(text)
        return VisionResult(quality=str(d.get("quality", "unclear")), summary=str(d.get("summary", "")))


def describe_snapshot(provider: VisionProvider, image: bytes, min_luminance: float) -> str | None:
    """Full guarded path. Returns text to show, or None when we should say nothing at all."""
    lum = mean_luminance(image)
    if lum is not None and lum < min_luminance:
        return TOO_DARK
    res = provider.describe(image)
    if res.quality != "clear":
        return UNCLEAR
    return check_summary(res.summary)  # None if it broke a rule: better silent than wrong