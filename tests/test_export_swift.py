import importlib.util
import pathlib

from heed import haptics as h

spec = importlib.util.spec_from_file_location("export_swift", pathlib.Path(__file__).resolve().parent.parent / "tools" / "export_swift.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_generated_swift_lists_every_alert_with_matching_letter_bits_and_timing():
    src = mod.render()
    for kind, letter in h.DEFAULT_LETTERS.items():
        assert f'kind: "{kind}"' in src and f'letter: "{letter.upper()}"' in src
        assert "bits: [" + ", ".join(str(b) for b in h.cell_bits(letter)) + "]" in src
    assert f"attentionMs = {h.ATTENTION_MS}" in src and f"slotMs = {h.SLOT_MS}" in src and f"pulseMs = {h.PULSE_MS}" in src
    assert src.count("urgent: true") == len(h.URGENT)


def test_checked_in_swift_file_is_up_to_date():
    path = mod.target_path()
    assert path.exists(), f"missing {path}"
    assert path.read_text() == mod.render(), "run: python tools/export_swift.py"