"""Ring-alert haptic vocabulary: each alert type is a short, learnable vibration pattern. Platform-neutral DATA.

This module only DESIGNS and VALIDATES patterns and exports them (Android waveform, Apple AHAP, plain-text description).
How a pattern reaches a person is a separate, platform-specific question:
  * Android native app: can play a waveform in the background (not tested by us: no Android device).
  * iPhone: custom patterns play only while OUR app is in the foreground (forum-reported, not Apple docs), so on iPhone
    this is for practice and for the perception test, NOT for background Ring alerts.
Nothing here has been felt on a real phone yet. Pulse lengths are starting guesses to be tuned with real users.

Design (hypotheses to test in interviews, not facts):
  * One pattern = ATTENTION marker (long buzz) + gap + a 6-slot Braille cell (slot = pulse if that dot is raised) read dots 1..6.
  * Letters are chosen so every pair of cells differs in >= 2 dots AND every alert type has a different NUMBER OF TAPS.
    (First hands-on result, Dec 18 2026: Doorbell D and Motion M "felt very similar". Both had 3 taps, the same length and the
    same tap-tap ending, so a dot-distance rule alone was the wrong test. Counting taps is the most robust thing to tell apart by touch.)
  * Urgent patterns (device_problem) get a double attention marker so they feel different before the cell even starts.
"""
from dataclasses import dataclass

BRAILLE = {  # standard English Braille letter cells (dot numbers)
    "a": "1", "b": "12", "c": "14", "d": "145", "e": "15", "f": "124", "g": "1245", "h": "125", "i": "24",
    "j": "245", "k": "13", "l": "123", "m": "134", "n": "1345", "o": "135", "p": "1234", "q": "12345",
    "r": "1235", "s": "234", "t": "2345", "u": "136", "v": "1236", "w": "2456", "x": "1346", "y": "13456", "z": "1356",
}

# event kind -> default letter, chosen so tap counts are all different (3, 4, 2, 1, 5):
#   D = Door, V = Visitor/motion, I = Item/package, A = Alert/device problem, Q = test only
DEFAULT_LETTERS = {"doorbell": "d", "motion": "v", "package": "i", "device_problem": "a", "test": "q"}
URGENT = {"device_problem"}
MIN_CELL_DISTANCE = 2

ATTENTION_MS = 450
SLOT_MS = 220          # one dot position (pulse or rest)
PULSE_MS = 140         # a pulse is shorter than its slot so adjacent pulses stay distinct
GAP_AFTER_ATTENTION_MS = 500


@dataclass(frozen=True)
class Segment:
    on: bool
    ms: int


def cell_bits(letter: str) -> list[int]:
    dots = BRAILLE[letter.lower()]
    return [1 if str(i) in dots else 0 for i in range(1, 7)]


def tap_count(letter: str) -> int:
    return sum(cell_bits(letter))


def distance(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(cell_bits(a), cell_bits(b)))


def min_distance(letters: list[str]) -> int:
    pairs = [(a, b) for i, a in enumerate(letters) for b in letters[i + 1:]]
    return min((distance(a, b) for a, b in pairs), default=99)


def validate_letters(mapping: dict[str, str]) -> list[str]:
    """Return a list of problems (empty = OK). Used for defaults and for per-person overrides."""
    problems = []
    for kind, letter in mapping.items():
        if kind not in DEFAULT_LETTERS:
            problems.append(f"unknown alert type {kind!r}")
        if not isinstance(letter, str) or letter.lower() not in BRAILLE:
            problems.append(f"{letter!r} is not a letter a-z")
    if problems:
        return problems
    letters = [v.lower() for v in mapping.values()]
    if len(set(letters)) != len(letters):
        problems.append("two alert types share a letter")
    elif min_distance(letters) < MIN_CELL_DISTANCE:
        worst = min(((distance(a, b), a, b) for i, a in enumerate(letters) for b in letters[i + 1:]))
        problems.append(f"letters {worst[1].upper()} and {worst[2].upper()} differ by only {worst[0]} dot(s); "
                        f"they are too easy to confuse (need >= {MIN_CELL_DISTANCE})")
    counts = {}
    for kind, letter in mapping.items():
        counts.setdefault(tap_count(letter.lower()), []).append(kind)
    for n, kinds in sorted(counts.items()):
        if len(kinds) > 1:
            problems.append(f"{' and '.join(kinds)} both have {n} taps; give each alert type a different number of taps")
            break
    return problems


def vocabulary(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Letters in effect: defaults + a person's overrides. Raises ValueError if the result is confusable."""
    mapping = {**DEFAULT_LETTERS, **{k: v.lower() for k, v in (overrides or {}).items()}}
    problems = validate_letters(mapping)
    if problems:
        raise ValueError("; ".join(problems))
    return mapping


def encode(kind: str, letters: dict[str, str] | None = None) -> list[Segment]:
    """Segments (on/off + ms) for one alert type. Always starts and ends with a defined shape."""
    letter = (letters or DEFAULT_LETTERS)[kind]
    segs: list[Segment] = [Segment(True, ATTENTION_MS)]
    if kind in URGENT:
        segs += [Segment(False, 200), Segment(True, ATTENTION_MS)]
    segs.append(Segment(False, GAP_AFTER_ATTENTION_MS))
    for bit in cell_bits(letter):
        if bit:
            segs += [Segment(True, PULSE_MS), Segment(False, SLOT_MS - PULSE_MS)]
        else:
            segs.append(Segment(False, SLOT_MS))
    return merge(segs)


def merge(segs: list[Segment]) -> list[Segment]:
    out: list[Segment] = []
    for s in segs:
        if out and out[-1].on == s.on:
            out[-1] = Segment(s.on, out[-1].ms + s.ms)
        else:
            out.append(s)
    return out


def total_ms(segs: list[Segment]) -> int:
    return sum(s.ms for s in segs)


def to_android_waveform(segs: list[Segment]) -> dict:
    """VibrationEffect.createWaveform(timings, amplitudes, -1): timings alternate OFF,ON starting with OFF."""
    timings, amps = [], []
    if segs and segs[0].on:
        timings.append(0), amps.append(0)
    for s in segs:
        timings.append(s.ms)
        amps.append(255 if s.on else 0)
    return {"timings": timings, "amplitudes": amps, "repeat": -1}


def to_ahap(segs: list[Segment]) -> dict:
    """Apple Haptic and Audio Pattern (AHAP) JSON. Shape written from Apple's published format; NOT yet played on a device."""
    events, t = [], 0
    for s in segs:
        if s.on:
            events.append({"Event": {"Time": round(t / 1000, 3), "EventType": "HapticContinuous",
                                      "EventDuration": round(s.ms / 1000, 3),
                                      "EventParameters": [{"ParameterID": "HapticIntensity", "ParameterValue": 1.0},
                                                          {"ParameterID": "HapticSharpness", "ParameterValue": 0.5}]}})
        t += s.ms
    return {"Version": 1.0, "Pattern": events}


def describe(kind: str, letters: dict[str, str] | None = None) -> str:
    """Words a caregiver can read aloud or a trainer can tap out: 'long buzz, pause, then six beats: TAP rest rest TAP TAP rest'."""
    letter = (letters or DEFAULT_LETTERS)[kind]
    marker = "two long buzzes" if kind in URGENT else "one long buzz"
    beats = " ".join("TAP" if b else "rest" for b in cell_bits(letter))
    return f"{marker}, pause, then six beats: {beats}"


def payload(kind: str, letters: dict[str, str] | None = None) -> dict:
    """Everything a delivery channel/app needs for one alert type, in one JSON-able dict."""
    segs = encode(kind, letters)
    letter = (letters or DEFAULT_LETTERS)[kind]
    return {"kind": kind, "letter": letter.upper(), "dots": BRAILLE[letter], "duration_ms": total_ms(segs),
            "words": describe(kind, letters), "android": to_android_waveform(segs), "ahap": to_ahap(segs)}


def kind_for_event(event_type: str, sub_type: str | None) -> str:
    if event_type == "button_press":
        return "doorbell"
    if sub_type == "package_delivery":
        return "package"
    return "motion"


def confusions(rows: list[tuple[str, str | None]]) -> dict:
    """Perception-test summary from (expected, answered) pairs. answered None = person couldn't tell.

    Returns accuracy per kind and the confusion counts, so the caregiver sees WHICH patterns this person mixes up.
    """
    per: dict[str, dict] = {}
    for exp, ans in rows:
        d = per.setdefault(exp, {"trials": 0, "correct": 0, "mistaken_for": {}, "unsure": 0})
        d["trials"] += 1
        if ans == exp:
            d["correct"] += 1
        elif ans is None:
            d["unsure"] += 1
        else:
            d["mistaken_for"][ans] = d["mistaken_for"].get(ans, 0) + 1
    for d in per.values():
        d["accuracy"] = round(d["correct"] / d["trials"], 2)
    total = sum(d["trials"] for d in per.values())
    ok = sum(d["correct"] for d in per.values())
    return {"overall_accuracy": round(ok / total, 2) if total else None, "trials": total, "by_kind": per}