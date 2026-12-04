"""
BLP textures to images. Pillow decodes BLP2 (the DXT1/3/5 and palettised
variants the 3.3.5a client uses); this is the thin layer that hands it bytes
and gets RGBA back, plus the PNG encoder the pages serve.
"""

from __future__ import annotations

import io
import struct

from PIL import Image


class BLPError(Exception):
    pass


def _raw1(data: bytes) -> Image.Image:
    """BLP2 compression 1: 8-bit palette indices, then an alpha plane of
    alpha_depth bits per pixel. Pillow decodes the colours but loses the
    alpha, so this reads mip 0 directly."""
    alpha_depth = data[9]
    width, height = struct.unpack_from("<II", data, 12)
    offset, size = struct.unpack_from("<II", data, 20), struct.unpack_from("<II", data, 84)
    offset, size = offset[0], size[0]
    palette = struct.unpack_from("<256I", data, 148)
    rgb = bytearray()
    for entry in palette:
        rgb += bytes(((entry >> 16) & 255, (entry >> 8) & 255, entry & 255))
    n = width * height
    indices = data[offset:offset + n]
    im = Image.frombytes("P", (width, height), bytes(indices))
    im.putpalette(bytes(rgb))
    im = im.convert("RGBA")
    if alpha_depth == 8:
        alpha = data[offset + n:offset + 2 * n]
        im.putalpha(Image.frombytes("L", (width, height), bytes(alpha)))
    elif alpha_depth == 1:
        bits = data[offset + n:offset + n + (n + 7) // 8]
        alpha = bytes(255 if (bits[i >> 3] >> (i & 7)) & 1 else 0 for i in range(n))
        im.putalpha(Image.frombytes("L", (width, height), alpha))
    elif alpha_depth == 4:
        nib = data[offset + n:offset + n + (n + 1) // 2]
        alpha = bytes(((nib[i >> 1] >> (4 * (i & 1))) & 15) * 17 for i in range(n))
        im.putalpha(Image.frombytes("L", (width, height), alpha))
    else:
        im.putalpha(255)
    return im


def to_image(data: bytes) -> Image.Image:
    if data[:4] == b"BLP2" and len(data) > 148 and data[8] == 1:
        try:
            return _raw1(data)
        except (struct.error, ValueError) as exc:
            raise BLPError(f"raw1: {exc}") from exc
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as exc:  # noqa: BLE001 - Pillow raises a mix of types
        raise BLPError(f"{type(exc).__name__}: {exc}") from exc
    im = im.convert("RGBA")
    # BLP2 header byte 9 is the alpha depth; Pillow hands back alpha 0 for
    # DXT1 textures that have none, which would make them vanish when composited
    if data[:4] == b"BLP2" and len(data) > 11 and data[9] == 0:
        im.putalpha(255)
    return im


def to_png(data: bytes, size: int | None = None) -> bytes:
    im = to_image(data)
    if size and im.size != (size, size):
        im = im.resize((size, size), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue()


def image_png(im: Image.Image) -> bytes:
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()
