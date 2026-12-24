from datetime import timedelta

import pytest
from PIL import Image
import io

from heed.alerts import acknowledge, escalate
from heed.db import Alert, utcnow
from heed.description import run_due_descriptions
from heed.vision import TOO_DARK, UNCLEAR, FakeVision, VisionResult, check_summary
from tests.conftest import make_runtime
from tests.test_alerts import alert, mk


def jpeg(color):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, "JPEG")
    return buf.getvalue()


def run(app, vision):
    with app.state.SessionLocal() as db:
        for a in db.scalars(__import__("sqlalchemy").select(Alert)):
            if a.description_next_at:
                a.description_next_at = utcnow() - timedelta(seconds=1)
        db.commit()
        return run_due_descriptions(db, app.state.settings, app.state.cipher, app.state.ring, app.state.channels, vision)


@pytest.fixture
def lit(fake):
    fake.image = jpeg((120, 130, 140))


def test_description_sent_after_stage1_and_stored(app2, world, chan, fake, lit):
    aid = mk(app2, world, chan, vision_on=True)
    v = FakeVision(VisionResult("clear", "Looks like one person at the door holding a box."))
    run(app2, v)
    a = alert(app2, aid)
    assert a.description_status == "done" and a.description.startswith("Looks like")
    assert [m.text for _, m in chan.sent][-1].startswith("Looks like")
    # the snapshot request is exactly the documented shape and the pre-signed GET carries no bearer token
    post = [c for c in fake.calls if c[1].endswith("/media/image/download")][0]
    assert '"at_timestamp"' in post[2] and "authorization" in post[3]
    media = [c for c in fake.calls if "pre-signed" in c[1]][0]
    assert "authorization" not in media[3]


def test_not_ready_then_retry_then_success(app2, world, chan, fake, lit):
    fake.snapshot_script = [425, 416, 403]  # not ready, not found, 'time range' 403
    aid = mk(app2, world, chan, vision_on=True)
    v = FakeVision(VisionResult("clear", "It seems a car pulled up."))
    for _ in range(3):
        run(app2, v)
        assert alert(app2, aid).description_status == "pending"
    run(app2, v)
    assert alert(app2, aid).description_status == "done" and alert(app2, aid).description_attempts == 3


def test_gives_up_after_schedule_and_stage1_unaffected(app2, world, chan, fake, lit):
    fake.snapshot_script = [425] * 20
    aid = mk(app2, world, chan, vision_on=True)
    for _ in range(10):
        run(app2, FakeVision(VisionResult("clear", "x")))
    a = alert(app2, aid)
    assert a.description_status == "failed" and a.status == "sent" and len(chan.sent) == 1


def test_description_still_sent_if_acknowledged_but_no_escalation(app2, world, chan, fake, lit):
    aid = mk(app2, world, chan, vision_on=True)
    with app2.state.SessionLocal() as db:
        acknowledge(db, app2.state.settings, app2.state.channels, db.get(Alert, aid).token)
    run(app2, FakeVision(VisionResult("clear", "Looks like a delivery driver.".replace("delivery driver", "person with a parcel"))))
    assert alert(app2, aid).description_status == "done" and len(chan.sent) == 2
    assert all("has not confirmed" not in m.text for _, m in chan.sent)


def test_description_after_escalation_also_goes_to_caregiver(app2, world, chan, fake, lit):
    aid = mk(app2, world, chan, vision_on=True)
    with app2.state.SessionLocal() as db:
        escalate(db, app2.state.settings, app2.state.channels, db.get(Alert, aid), reason="t")
    run(app2, FakeVision(VisionResult("clear", "Looks like a person with a parcel.")))
    assert any(to == "+15550001111" and "More detail" in m.text for to, m in chan.sent)


def test_vision_disabled_means_skipped_and_no_snapshot_fetched(app2, world, chan, fake):
    aid = mk(app2, world, chan, vision_on=False)
    assert alert(app2, aid).description_status == "skipped"
    assert run(app2, None) == 0 and not [c for c in fake.calls if "/media/" in c[1]]


def test_dark_frame_not_sent_to_model(app2, world, chan, fake):
    fake.image = jpeg((2, 2, 2))
    aid = mk(app2, world, chan, vision_on=True)
    v = FakeVision(VisionResult("clear", "Looks like a person."))
    run(app2, v)
    assert v.calls == 0 and alert(app2, aid).description == TOO_DARK


def test_unclear_quality_says_so(app2, world, chan, fake, lit):
    aid = mk(app2, world, chan, vision_on=True)
    run(app2, FakeVision(VisionResult("unclear", "Looks like a shape.")))
    assert alert(app2, aid).description == UNCLEAR


def test_provider_error_is_swallowed(app2, world, chan, fake, lit):
    aid = mk(app2, world, chan, vision_on=True)
    run(app2, FakeVision(RuntimeError("down")))
    assert alert(app2, aid).description_status == "failed" and alert(app2, aid).status == "sent"


@pytest.mark.parametrize("bad", [
    "It seems nobody is there.", "Looks like no one is outside.", "Looks like the porch is empty.",
    "Looks like it is safe.", "Looks like a man at the door.", "Looks like a woman with a bag.",
    "Looks like John Smith is here and I recognize him.", "Someone is at the door.", "Looks like a suspicious person.",
])
def test_guardrails_reject(bad):
    assert check_summary(bad) is None


@pytest.mark.parametrize("good", [
    "Looks like one person at the front door holding a box.", "It seems a white van is parked outside.",
    "Looks like two people near the door.",
])
def test_guardrails_accept(good):
    assert check_summary(good) == good


def test_only_first_sentence_kept_when_all_sentences_are_clean():
    assert check_summary("Looks like a person with a box. They are near the gate.") == "Looks like a person with a box."


def test_any_bad_sentence_rejects_the_whole_description():
    # a model that volunteers threat assessments is misbehaving; say nothing rather than half-trust it
    assert check_summary("Looks like a person with a box. They may be a threat to you.") is None


def test_416_at_the_download_step_is_retried_not_treated_as_failure(app2, world, chan, fake, lit):
    """Real Ring (Dec 21 2026): POST -> 303, then the pre-signed download itself answers 416 when there is no recording yet."""
    fake.media_script = [416, 425]
    aid = mk(app2, world, chan, vision_on=True)
    v = FakeVision(VisionResult("clear", "It seems a car pulled up."))
    for _ in range(2):
        run(app2, v)
        assert alert(app2, aid).description_status == "pending"     # still waiting, NOT failed
    run(app2, v)
    assert alert(app2, aid).description_status == "done" and alert(app2, aid).description_attempts == 2


def test_snapshot_at_raises_media_not_ready_for_download_step_416_and_425(settings, fake, ring):
    import pytest
    from heed.ring_client import MediaNotReady
    for code in (416, 425):
        fake.media_script = [code]
        with pytest.raises(MediaNotReady):
            ring.snapshot_at("tok", "dev1", 1770989995231)


def test_ring_error_codes_are_read_from_the_real_error_body(settings, fake, ring):
    import pytest
    from heed.ring_client import MediaNotReady, RingTokenRejected, error_code
    fake.media_script = [416]
    with pytest.raises(MediaNotReady, match="MEDIA_NOT_FOUND"):
        ring.snapshot_at("tok", "dev1", 1770989995231)
    fake.snapshot_script = [403]                      # TIME_RANGE_NOT_AUTHORIZED: out of window, not a bad token
    with pytest.raises(MediaNotReady, match="not authorized"):
        ring.snapshot_at("tok", "dev1", 1)
    import httpx
    assert error_code(httpx.Response(416, json={"errors": [{"code": "MEDIA_NOT_FOUND"}]})) == "MEDIA_NOT_FOUND"
    assert error_code(httpx.Response(500, text="oops")) == "" and error_code(httpx.Response(200, json={})) == ""