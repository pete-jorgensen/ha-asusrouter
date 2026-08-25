"""Tests for the Asuswrt-Merlin firmware source (parsing only, no router)."""

from __future__ import annotations

import hashlib
import importlib.util
import io
from pathlib import Path
import sys
import zipfile

import pytest

# Load the module directly: importing the package would pull in Home Assistant.
# Run with `pytest --noconftest tests/test_merlin.py` for the same reason.
_PATH = (
    Path(__file__).parent.parent
    / "custom_components"
    / "asusrouter"
    / "modules"
    / "merlin.py"
)
_SPEC = importlib.util.spec_from_file_location("asusrouter_merlin", _PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
merlin = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = merlin  # dataclasses need the module registered
_SPEC.loader.exec_module(merlin)

MANIFEST = """RT-AX58U#FW3004.388.12#EXT2
RT-AX86U#FW3004.388.12#EXT2
RT-AX88U#FW3004.388.12#EXT2
XT12#FW3006.102.8#EXT4
RT-AX56U#FW3004.388.8#EXT4
"""


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("3004.388.12_2", (3004, 388, 12, 2)),
        ("3.0.0.4.388.12_2", (3004, 388, 12, 2)),
        ("3004_388_12_2", (3004, 388, 12, 2)),
        ("3.0.0.4.388_24385", (3004, 388, 24385, 0)),
        ("3006.102.8_4", (3006, 102, 8, 4)),
        ("388.9_2", (3004, 388, 9, 2)),
        ("", None),
        (None, None),
        ("garbage", None),
    ],
)
def test_parse_version(value, expected):
    """Every spelling the router or the feed uses parses to the same tuple."""
    parsed = merlin.parse_version(value)
    assert (parsed.tuple if parsed else None) == expected


def test_version_str_and_files():
    """Merlin notation, note file and image zip names."""
    v = merlin.parse_version("3.0.0.4.388.12_2")
    assert str(v) == "3004.388.12_2"
    assert v.note_file == "3004_388_12_2_note.txt"
    assert v.image_zip("RT-AX88U") == "RT-AX88U_3004_388.12_2.zip"


def test_parse_manifest():
    """The manifest maps model to version; junk lines are skipped."""
    result = merlin.parse_manifest(MANIFEST + "\n# comment\nbroken line\n")
    assert set(result) == {
        "RT-AX58U",
        "RT-AX86U",
        "RT-AX88U",
        "XT12",
        "RT-AX56U",
    }
    assert str(result["RT-AX88U"]) == "3004.388.12_2"
    assert str(result["XT12"]) == "3006.102.8_4"


@pytest.mark.parametrize(
    ("model", "key"),
    [
        ("RT-AX88U", "RT-AX88U"),
        ("rt-ax86s", "RT-AX86U"),
        ("RT-AX3000", "RT-AX58U"),
        (None, None),
    ],
)
def test_model_key(model, key):
    """Retail siblings share an image."""
    assert merlin.model_key(model) == key


def test_newer():
    """Comparison is numeric per field."""
    a = merlin.parse_version("3004.388.9_2")
    b = merlin.parse_version("3004.388.12_0")
    c = merlin.parse_version("3004.388.12_2")
    assert a.tuple < b.tuple < c.tuple


def _make_zip(
    image: bytes, with_sum: bool = True, tamper: bool = False
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("RT-AX88U_3004_388.12_2_ubi.w", image)
        zf.writestr("README-merlin.txt", "readme")
        if with_sum:
            digest = hashlib.sha256(b"other" if tamper else image).hexdigest()
            zf.writestr(
                "sha256sum.sha256", f"{digest}  RT-AX88U_3004_388.12_2_ubi.w\n"
            )
    return buf.getvalue()


def test_extract_image_verifies():
    """The bundled checksum must match."""
    image = b"\x00firmware\x01" * 100
    out = merlin.extract_image(_make_zip(image))
    assert out.filename.endswith(".w")
    assert out.data == image
    assert out.sha256 == hashlib.sha256(image).hexdigest()


def test_extract_image_rejects_mismatch():
    """A wrong checksum is an error, not a warning."""
    with pytest.raises(ValueError, match="sha256 mismatch"):
        merlin.extract_image(_make_zip(b"fw", tamper=True))


def test_extract_image_needs_one_image():
    """A zip with no image is an error."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("README-merlin.txt", "readme")
    with pytest.raises(ValueError, match="expected one firmware image"):
        merlin.extract_image(buf.getvalue())


def test_download_url():
    """SourceForge layout."""
    release = merlin.MerlinRelease(
        model="RT-AX88U", version=merlin.parse_version("3004.388.12_2")
    )
    assert release.download_url == (
        "https://sourceforge.net/projects/asuswrt-merlin/files/RT-AX88U/Release/"
        "RT-AX88U_3004_388.12_2.zip/download"
    )


# --- detecting whether the router already runs Merlin --------------------


class _Identity:
    """Enough of the library's AsusDevice for the detection to read."""

    def __init__(self, merlin_flag):
        self.merlin = merlin_flag


def test_running_merlin_reads_the_identity_flag():
    """The library's own flag is the authority when it is there."""
    assert merlin.running_merlin(_Identity(True)) is True
    assert merlin.running_merlin(_Identity(False)) is False


def test_running_merlin_identity_beats_the_version_shape():
    """A stock-looking version cannot override an identity saying Merlin."""
    assert merlin.running_merlin(_Identity(True), "3.0.0.4.388_24762") is True
    assert merlin.running_merlin(_Identity(False), "3.0.0.4.388.9_2") is False


def test_running_merlin_falls_back_to_the_version_shape():
    """With no identity, Merlin's small build + extension gives it away."""
    assert merlin.running_merlin(None, "3.0.0.4.388.9_2") is True
    assert merlin.running_merlin(None, "3004.388.12_2") is True
    # Stock Asus: the buildno is the last field and there is no extension.
    assert merlin.running_merlin(None, "3.0.0.4.388_24762") is False


def test_running_merlin_says_so_by_name():
    """Some firmwares spell it out."""
    assert merlin.running_merlin(None, "Merlin 3004.388.12_2") is True


def test_running_merlin_cannot_always_say():
    """No identity and no readable version is None, not False."""
    assert merlin.running_merlin() is None
    assert merlin.running_merlin(None, "") is None
    assert merlin.running_merlin(None, "unknown") is None
    assert merlin.running_merlin(object(), None) is None


def test_normalise_mode_reads_a_stored_boolean_as_an_explicit_choice():
    """A boolean in the options is a yes or a no, not an unset value."""
    assert merlin.normalise_mode(True) == merlin.MODE_ENABLED
    assert merlin.normalise_mode(False) == merlin.MODE_DISABLED


def test_normalise_mode_passes_modes_through_and_defaults_to_auto():
    """Anything unrecognised is auto, the safe default."""
    for mode in merlin.MODES:
        assert merlin.normalise_mode(mode) == mode
    assert merlin.normalise_mode(None) == merlin.MODE_AUTO
    assert merlin.normalise_mode("nonsense") == merlin.MODE_AUTO


def test_wanted_auto_follows_the_detection():
    """Auto is the whole point: the router decides."""
    assert merlin.wanted(merlin.MODE_AUTO, True) is True
    assert merlin.wanted(merlin.MODE_AUTO, False) is False
    # Undetermined is not a reason to add a firmware feed.
    assert merlin.wanted(merlin.MODE_AUTO, None) is False


def test_wanted_explicit_modes_ignore_the_detection():
    """An explicit choice is not second-guessed."""
    assert merlin.wanted(merlin.MODE_ENABLED, False) is True
    assert merlin.wanted(merlin.MODE_DISABLED, True) is False
    assert merlin.wanted(True, False) is True
    assert merlin.wanted(False, True) is False
