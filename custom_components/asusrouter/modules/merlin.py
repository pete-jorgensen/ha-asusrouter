"""Asuswrt-Merlin firmware source.

Asuswrt-Merlin publishes its own update feed, independent of Asus's: a
one-line-per-model manifest, a release note per version, and the images on
SourceForge. A router running stock firmware only ever checks Asus's feed, and
a router running Merlin can check this feed but cannot install from it (Merlin
ships no auto-upgrade script). This module reads the Merlin feed for the
router's model, fetches and verifies an image, and uploads it through the same
`upgrade.cgi` endpoint the web UI's "Upload" button uses.

Feed format (https://fwupdate.asuswrt-merlin.net/manifest2.txt)::

    RT-AX88U#FW3004.388.12#EXT2

Release notes live at ``<fw with dots as underscores>_<ext>_note.txt``, e.g.
``3004_388_12_2_note.txt``. Images are
``<MODEL>_<base>_<ver>.<build>_<ext>.zip`` under
``https://sourceforge.net/projects/asuswrt-merlin/files/<MODEL>/Release/``;
each zip holds the image (``.w``, ``.pkgtb`` or ``.trx``) and a
``sha256sum.sha256`` for it.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import logging
import re
from typing import Any
import zipfile

import aiohttp

_LOGGER = logging.getLogger(__name__)

MERLIN_FEED = "https://fwupdate.asuswrt-merlin.net"
MERLIN_MANIFEST_URL = f"{MERLIN_FEED}/manifest2.txt"
MERLIN_DOWNLOAD_BASE = "https://sourceforge.net/projects/asuswrt-merlin/files"
MERLIN_RELEASE_URL = "https://www.asuswrt-merlin.net/changelog"

IMAGE_SUFFIXES = (".w", ".pkgtb", ".trx")
UPGRADE_ENDPOINT = "upgrade.cgi"
UPGRADE_PAGE = "Advanced_FirmwareUpgrade_Content.asp"

HTTP_OK = 200
MANIFEST_FIELDS = 3  # MODEL#FW...#EXT...
CHECKSUM_FIELDS = 2  # <sha256>  <file>

# "3004.388.12_2", "3.0.0.4.388.12_2", "3004_388_12_2", "388.12_2" (no base)
_VERSION_RE = re.compile(
    r"(?:(?P<base>\d(?:\.\d){3}|\d{4})[._])?"
    r"(?P<minor>\d{3})[._](?P<build>\d+)(?:[._](?P<ext>\d+))?"
)


@dataclass(frozen=True)
class MerlinVersion:
    """A Merlin firmware version, comparable across router spellings."""

    base: int  # 3004 / 3006
    minor: int  # 388 / 102
    build: int  # 12
    ext: int  # 2

    @property
    def tuple(self) -> tuple[int, int, int, int]:
        """Comparable form."""

        return (self.base, self.minor, self.build, self.ext)

    def __str__(self) -> str:
        """Merlin's own notation, e.g. 3004.388.12_2."""

        return f"{self.base}.{self.minor}.{self.build}_{self.ext}"

    @property
    def note_file(self) -> str:
        """Release-note file name on the feed."""

        return f"{self.base}_{self.minor}_{self.build}_{self.ext}_note.txt"

    def image_zip(self, model: str) -> str:
        """Zip file name on SourceForge for `model`."""

        return f"{model}_{self.base}_{self.minor}.{self.build}_{self.ext}.zip"


def parse_version(value: str | None) -> MerlinVersion | None:
    """Parse any of the version spellings the router or the feed use.

    Returns None when the string does not carry a recognisable version.
    """

    if not value:
        return None
    match = _VERSION_RE.search(str(value).strip())
    if not match:
        return None
    base = match.group("base") or "3004"
    base = base.replace(".", "")
    try:
        return MerlinVersion(
            int(base),
            int(match.group("minor")),
            int(match.group("build")),
            int(match.group("ext") or 0),
        )
    except ValueError:
        return None


def parse_manifest(text: str) -> dict[str, MerlinVersion]:
    """Parse the Merlin manifest into {MODEL: version}."""

    result: dict[str, MerlinVersion] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("#")
        if len(parts) < MANIFEST_FIELDS:
            continue
        model = parts[0].strip().upper()
        fw = parts[1].strip()
        ext = parts[2].strip()
        if not fw.startswith("FW") or not ext.startswith("EXT"):
            continue
        version = parse_version(f"{fw[2:]}_{ext[3:]}")
        if version is None:
            continue
        result[model] = version
    return result


def model_key(model: str | None) -> str | None:
    """Normalise a router model name to the manifest's key.

    The manifest uses Asus's `productid`. Some retail variants share an image
    with their sibling (RT-AX86S → RT-AX86U; RT-AX3000 → RT-AX58U).
    """

    if not model:
        return None
    key = model.strip().upper().replace(" ", "_")
    aliases = {
        "RT-AX86S": "RT-AX86U",
        "RT-AX3000": "RT-AX58U",
        "ZENWIFI_PRO_XT12": "XT12",
        "ZENWIFI_XT12": "XT12",
    }
    return aliases.get(key, key)


@dataclass
class MerlinRelease:
    """What the feed says for one model."""

    model: str
    version: MerlinVersion
    release_note: str | None = None

    @property
    def download_url(self) -> str:
        """SourceForge download URL (follows a redirect to a mirror)."""

        return (
            f"{MERLIN_DOWNLOAD_BASE}/{self.model}/Release/"
            f"{self.version.image_zip(self.model)}/download"
        )


async def async_fetch_release(
    session: aiohttp.ClientSession,
    model: str | None,
    with_note: bool = True,
) -> MerlinRelease | None:
    """Read the Merlin feed for `model`; None when it is not in the feed."""

    key = model_key(model)
    if key is None:
        return None

    async with session.get(
        MERLIN_MANIFEST_URL, timeout=aiohttp.ClientTimeout(30)
    ) as resp:
        resp.raise_for_status()
        manifest = parse_manifest(await resp.text())

    version = manifest.get(key)
    if version is None:
        _LOGGER.debug(
            "Model %s (%s) is not in the Merlin manifest", model, key
        )
        return None

    release = MerlinRelease(model=key, version=version)
    if with_note:
        try:
            async with session.get(
                f"{MERLIN_FEED}/{version.note_file}",
                timeout=aiohttp.ClientTimeout(30),
            ) as resp:
                if resp.status == HTTP_OK:
                    release.release_note = (await resp.text()).strip()
        except aiohttp.ClientError as ex:
            _LOGGER.debug("No Merlin release note for %s: %s", version, ex)
    return release


@dataclass
class MerlinImage:
    """A verified firmware image."""

    filename: str
    data: bytes
    sha256: str


def extract_image(zip_bytes: bytes) -> MerlinImage:
    """Pull the image out of a Merlin release zip and verify its checksum.

    Raises ValueError when the zip holds no image or the sum does not match.
    """

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        images = [n for n in names if n.lower().endswith(IMAGE_SUFFIXES)]
        if len(images) != 1:
            raise ValueError(
                f"expected one firmware image in the zip, found {images}"
            )
        image_name = images[0]
        data = zf.read(image_name)

        expected: dict[str, str] = {}
        for name in names:
            if "sha256" in name.lower():
                for line in zf.read(name).decode(errors="ignore").splitlines():
                    parts = line.split()
                    if len(parts) >= CHECKSUM_FIELDS:
                        expected[parts[1].lstrip("*")] = parts[0].lower()

    digest = hashlib.sha256(data).hexdigest()
    if expected and expected.get(image_name) != digest:
        raise ValueError(
            f"sha256 mismatch for {image_name}: "
            f"{digest} != {expected.get(image_name)}"
        )
    if not expected:
        _LOGGER.warning(
            "Merlin zip carries no checksum file; using the image unverified"
        )
    return MerlinImage(filename=image_name, data=data, sha256=digest)


async def async_download_image(
    session: aiohttp.ClientSession,
    release: MerlinRelease,
) -> MerlinImage:
    """Download the release zip and return the verified image."""

    _LOGGER.debug("Downloading Merlin image from %s", release.download_url)
    async with session.get(
        release.download_url,
        timeout=aiohttp.ClientTimeout(total=900),
        allow_redirects=True,
    ) as resp:
        resp.raise_for_status()
        zip_bytes = await resp.read()
    image = extract_image(zip_bytes)
    _LOGGER.debug(
        "Merlin image %s: %d bytes, sha256 %s",
        image.filename,
        len(image.data),
        image.sha256,
    )
    return image


async def async_upload_image(
    session: aiohttp.ClientSession,
    webpanel: str,
    headers: dict[str, str] | None,
    image: MerlinImage,
    verify_ssl: bool | None = None,
) -> bool:
    """Upload an image through `upgrade.cgi`, as the web UI's upload form does.

    `headers` is the authenticated session header (user-agent + `asus_token`
    cookie). The router validates the image, writes it and reboots; the HTTP
    response is the "updating" page, so a 200 means accepted, not installed.
    """

    form = aiohttp.FormData()
    form.add_field("current_page", UPGRADE_PAGE)
    form.add_field("next_page", "")
    form.add_field("action_mode", "")
    form.add_field(
        "file",
        image.data,
        filename=image.filename,
        content_type="application/octet-stream",
    )
    send_headers = dict(headers or {})
    send_headers["referer"] = f"{webpanel}/{UPGRADE_PAGE}"

    async with session.post(
        f"{webpanel}/{UPGRADE_ENDPOINT}",
        data=form,
        headers=send_headers,
        ssl=verify_ssl,
        timeout=aiohttp.ClientTimeout(total=600),
    ) as resp:
        body = await resp.text(errors="ignore")
        _LOGGER.debug(
            "upgrade.cgi answered %s (%d bytes)", resp.status, len(body)
        )
        if resp.status != HTTP_OK:
            return False
        # The router answers the login page when the token was not accepted.
        return (
            "Main_Login.asp" not in body and "login" not in body[:200].lower()
        )


def describe(release: MerlinRelease | None) -> dict[str, Any]:
    """Flat dict for a coordinator / diagnostics."""

    if release is None:
        return {"merlin_available": None, "merlin_release_note": None}
    return {
        "merlin_model": release.model,
        "merlin_available": str(release.version),
        "merlin_release_note": release.release_note,
        "merlin_download_url": release.download_url,
    }


# --- Is this router already running Merlin? ------------------------------
#
# The firmware source is a per-router fact, not a per-integration preference:
# a stock router wants the Merlin feed as an alternative to consider, a Merlin
# router wants it as its real update channel, and an AiMesh node running stock
# wants neither. `MODE_AUTO` reads the router and decides, so neither case
# needs a hand-set option.

MODE_AUTO = "auto"
MODE_ENABLED = "enabled"
MODE_DISABLED = "disabled"
MODES = (MODE_AUTO, MODE_ENABLED, MODE_DISABLED)

# A stock Asus version carries the buildno as its last field and no extension
# (3.0.0.4.388_24762); Merlin carries a small build plus an extension
# (3.0.0.4.388.9_2). Only used when the identity flag is unavailable.
STOCK_BUILD_MIN = 1000


def running_merlin(
    identity: Any = None, firmware: str | None = None
) -> bool | None:
    """Whether the router is running Asuswrt-Merlin.

    The authority is the library's own `identity.merlin`, which it sets when
    the router answers on the `sysinfo` endpoint — a page only Merlin serves.
    When there is no identity to read (the entry has not connected yet, or an
    older library), fall back to the shape of the running version string.

    Returns None when neither signal is available, so a caller can tell
    "not Merlin" from "cannot say".
    """

    flag = getattr(identity, "merlin", None)
    if isinstance(flag, bool):
        return flag

    if not firmware:
        return None
    text = str(firmware)
    if "merlin" in text.lower():
        return True
    version = parse_version(text)
    if version is None:
        return None
    return version.ext > 0 and version.build < STOCK_BUILD_MIN


def normalise_mode(value: Any) -> str:
    """Read the stored option, whatever generation wrote it.

    The option was a plain boolean before auto-detection existed; an entry
    configured then still holds True/False and must keep meaning what the user
    chose, not silently become `auto`.
    """

    if isinstance(value, bool):
        return MODE_ENABLED if value else MODE_DISABLED
    if value in MODES:
        return str(value)
    return MODE_AUTO


def wanted(mode: Any, detected: bool | None) -> bool:
    """Whether to create the Merlin entity for this router.

    In `auto`, an undetermined detection (None) counts as no: a router we
    could not read is not one to point a firmware feed at.
    """

    resolved = normalise_mode(mode)
    if resolved == MODE_ENABLED:
        return True
    if resolved == MODE_DISABLED:
        return False
    return detected is True
