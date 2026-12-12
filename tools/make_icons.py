"""Rebuild the raster icons of the panel from lumine2_panel/page/icon.svg.

    python tools/make_icons.py

Needs `rsvg-convert` (librsvg) on the PATH. Writes icon-<size>.png and icon.ico next to the
SVG; the ICO holds PNG frames, which Windows has read since Vista. The page and the
Chromium window use the PNGs, a Windows shortcut can use the ICO.
"""

import shutil
import struct
import subprocess
import sys
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "lumine2_panel" / "page"
PNG_SIZES = (32, 48, 64, 128, 192, 256, 512)
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)


def render(size):
    return subprocess.run(["rsvg-convert", "-w", str(size), "-h", str(size), str(PAGE / "icon.svg")],
                          check=True, capture_output=True).stdout


def ico(frames):
    """An ICO file from {size: png bytes}; 256 is stored as 0, as the format wants."""
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = len(header) + 16 * len(frames)
    entries, blobs = b"", b""
    for size, data in sorted(frames.items()):
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    return header + entries + blobs


def main():
    if shutil.which("rsvg-convert") is None:
        sys.exit("rsvg-convert is needed (librsvg-bin / librsvg2-bin / librsvg)")
    frames = {size: render(size) for size in sorted({*PNG_SIZES, *ICO_SIZES})}
    for size in PNG_SIZES:
        (PAGE / f"icon-{size}.png").write_bytes(frames[size])
    (PAGE / "icon.ico").write_bytes(ico({size: frames[size] for size in ICO_SIZES}))
    print("wrote", ", ".join(f"icon-{size}.png" for size in PNG_SIZES), "and icon.ico")


if __name__ == "__main__":
    main()
