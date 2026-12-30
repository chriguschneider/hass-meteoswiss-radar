"""Tests for the brand icon set shipped with the integration.

Since HA 2026.3 the brands proxy API serves
custom_components/meteoswiss_radar/brand/ in preference to the brands CDN,
so those PNGs are a release artifact: if they go missing or change shape,
every user falls back to the puzzle-piece icon and nothing else in the
suite would notice. The drawing they are rendered from is
docs/images/icon.svg (docs/brands-icon.md).
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BRAND_DIR = ROOT / "custom_components" / "meteoswiss_radar" / "brand"

# (filename, edge length in px)
ICONS = (("icon.png", 256), ("icon@2x.png", 512))

# Parsed by hand rather than with Pillow: the suite must run without Pillow
# installed, and a PNG header check is enough to catch the realistic failure
# modes (file missing, truncated, wrong dimensions, or a JPEG renamed to
# .png).
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _png_size(path: Path) -> tuple[int, int]:
    """Return (width, height) from the IHDR chunk of a PNG."""
    header = path.read_bytes()[:24]
    assert header[:8] == PNG_MAGIC, f"{path.name} is not a PNG"
    assert header[12:16] == b"IHDR", f"{path.name} has no leading IHDR chunk"
    width = int.from_bytes(header[16:20], "big")
    height = int.from_bytes(header[20:24], "big")
    return width, height


@pytest.mark.parametrize(("filename", "edge"), ICONS)
def test_shipped_brand_icon_has_expected_dimensions(filename, edge):
    path = BRAND_DIR / filename
    assert path.is_file(), (
        f"{filename} is missing from {BRAND_DIR.name}/ - HA falls back to the "
        "puzzle-piece icon. Render it again, see docs/brands-icon.md."
    )
    assert _png_size(path) == (edge, edge)


def test_brand_folder_holds_only_the_icon_set():
    """No strays: everything in the folder ships in the release zip."""
    actual = {p.name for p in BRAND_DIR.iterdir() if p.is_file()}
    assert actual == {filename for filename, _ in ICONS}


def test_icon_source_is_in_the_repository():
    """The PNGs cannot be rendered again without the drawing."""
    assert (ROOT / "docs" / "images" / "icon.svg").is_file()
