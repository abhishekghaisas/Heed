import itertools
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from heed import haptics as h
from tests.test_alerts import mk
from tests.test_api import signed_in


def test_default_vocabulary_is_valid_and_every_pair_differs_by_at_least_two_dots():
    assert h.validate_letters(h.DEFAULT_LETTERS) == []
    letters = list(h.DEFAULT_LETTERS.values())
    assert h.min_distance(letters) >= 2
    assert all(h.distance(a, b) >= 2 for a, b in itertools.combinations(letters, 2))


def test_every_alert_type_has_a_different_number_of_taps():
    counts = [h.tap_count(l) for l in h.DEFAULT_LETTERS.values()]
    assert len(set(counts)) == len(counts) == 5


def test_same_tap_count_is_refused_even_if_dots_differ_enough():
    # M and D differ by 2 dots but both have 3 taps: the pair that felt "very similar" on a real phone
    assert h.distance("d", "m") == 2 and h.tap_count("d") == h.tap_count("m")
    problems = h.validate_letters({**h.DEFAULT_LETTERS, "motion": "m"})
    assert any("different number of taps" in p for p in problems)


def test_braille_cells_are_the_standard_ones():
    assert h.cell_bits("d") == [1, 0, 0, 1, 1, 0]   # dots 1,4,5
    assert h.cell_bits("v") == [1, 1, 1, 0, 0, 1]   # dots 1,2,3,6
    assert h.cell_bits("b") == [1, 1, 0, 0, 0, 0]   # dots 1,2


def test_confusable_or_duplicate_or_unknown_letters_are_rejected():
    assert "differ by only 1" in h.validate_letters({**h.DEFAULT_LETTERS, "motion": "p", "package": "f"})[0]
    assert "share a letter" in h.validate_letters({**h.DEFAULT_LETTERS, "motion": "d"})[0]
    assert h.validate_letters({"doorbell": "1"}) and h.validate_letters({"nonsense": "a"})
    with pytest.raises(ValueError):
        h.vocabulary({"motion": "s"})  # S is 1 dot from I


def test_each_alert_type_has_a_distinct_shape():
    shapes = {k: tuple(h.encode(k)) for k in h.DEFAULT_LETTERS}
    assert len(set(shapes.values())) == len(shapes)
    assert sum(s.on for s in h.encode("device_problem") if s.ms >= h.ATTENTION_MS) == 2   # urgent: two long buzzes
    assert sum(s.on for s in h.encode("doorbell") if s.ms >= h.ATTENTION_MS) == 1


def test_android_waveform_is_off_on_alternating_and_matches_duration():
    segs = h.encode("doorbell")
    w = h.to_android_waveform(segs)
    assert w["timings"][0] == 0 and w["amplitudes"][0] == 0           # starts with an OFF entry (0 ms) because the pattern starts ON
    assert len(w["timings"]) == len(w["amplitudes"]) and sum(w["timings"]) == h.total_ms(segs)
    assert all(a in (0, 255) for a in w["amplitudes"]) and w["repeat"] == -1


def test_ahap_has_one_event_per_on_segment_with_increasing_times():
    segs = h.encode("motion")
    a = h.to_ahap(segs)
    times = [e["Event"]["Time"] for e in a["Pattern"]]
    assert len(times) == sum(s.on for s in segs) and times == sorted(times) and a["Version"] == 1.0
    assert all(e["Event"]["EventType"] == "HapticContinuous" for e in a["Pattern"])


def test_describe_is_readable_aloud():
    assert h.describe("doorbell") == "one long buzz, pause, then six beats: TAP rest rest TAP TAP rest"
    assert h.describe("device_problem").startswith("two long buzzes")


def test_event_to_kind_mapping():
    assert h.kind_for_event("button_press", None) == "doorbell"
    assert h.kind_for_event("motion_detected", "package_delivery") == "package"
    assert h.kind_for_event("motion_detected", "human") == "motion"
    assert h.kind_for_event("motion_detected", None) == "motion"


def test_confusion_summary():
    r = h.confusions([("doorbell", "doorbell"), ("doorbell", "motion"), ("doorbell", None), ("motion", "motion")])
    assert r["trials"] == 4 and r["overall_accuracy"] == 0.5
    d = r["by_kind"]["doorbell"]
    assert d["accuracy"] == 0.33 and d["mistaken_for"] == {"motion": 1} and d["unsure"] == 1
    assert h.confusions([])["overall_accuracy"] is None


def test_alert_carries_the_haptic_payload_for_future_channels(app2, world, chan):
    mk(app2, world, chan)
    msg = chan.sent[0][1]
    assert msg.haptic["kind"] == "doorbell" and msg.haptic["letter"] == "D" and msg.haptic["android"]["timings"]


def test_per_person_letter_override_changes_the_payload(app2, world, chan):
    from heed.db import Person
    with app2.state.SessionLocal() as db:
        db.get(Person, world["person"]).haptic_overrides = json.dumps({"doorbell": "o"})
        db.commit()
    mk(app2, world, chan)
    assert chan.sent[0][1].haptic["letter"] == "O"


def test_api_vocabulary_overrides_and_perception_test(app2, fake, chan):
    c = signed_in(app2, fake)
    pid = c.post("/api/people", json={"name": "Maria"}).json()["id"]
    v = c.get("/api/haptics/vocabulary", params={"person_id": pid}).json()
    assert {p["kind"] for p in v["patterns"]} == set(h.DEFAULT_LETTERS) and v["patterns"][0]["words"]
    # a confusable swap is refused with a reason
    r = c.put(f"/api/people/{pid}/haptic-letters", json={"letters": {"motion": "p", "package": "f"}})
    assert r.status_code == 422 and "differ by only" in r.json()["detail"]
    # a safe swap is accepted and shows up in the vocabulary
    assert c.put(f"/api/people/{pid}/haptic-letters", json={"letters": {"doorbell": "o"}}).status_code == 200
    d = [p for p in c.get("/api/haptics/vocabulary", params={"person_id": pid}).json()["patterns"] if p["kind"] == "doorbell"][0]
    assert d["letter"] == "O"
    # perception test: Maria mixes up doorbell and motion
    for exp, ans in [("doorbell", "doorbell"), ("doorbell", "motion"), ("motion", None)]:
        assert c.post(f"/api/people/{pid}/haptic-tests", json={"expected": exp, "answered": ans}).status_code == 201
    s = c.get(f"/api/people/{pid}/haptic-tests").json()
    assert s["by_kind"]["doorbell"]["mistaken_for"] == {"motion": 1} and s["by_kind"]["motion"]["unsure"] == 1
    assert c.post(f"/api/people/{pid}/haptic-tests", json={"expected": "nonsense"}).status_code == 422


def test_other_caregivers_cannot_read_or_write_a_persons_haptics(app2, fake, chan, world):
    c = signed_in(app2, fake, "ava1.ring.account.USERB", "b@example.com")
    pid = world["person"]
    assert c.get("/api/haptics/vocabulary", params={"person_id": pid}).status_code == 404
    assert c.put(f"/api/people/{pid}/haptic-letters", json={"letters": {"doorbell": "o"}}).status_code == 404
    assert c.post(f"/api/people/{pid}/haptic-tests", json={"expected": "doorbell"}).status_code == 404
    assert c.get(f"/api/people/{pid}/haptic-tests").status_code == 404