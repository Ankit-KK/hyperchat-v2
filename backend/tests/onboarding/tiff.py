"""The file GHSA-rr9w-vmjp-9cg9 needs: a one-pixel TIFF of signed 32-bit integers holding the lowest one."""

import io

from PIL import Image


def _tiff() -> bytes:
    out, im = io.BytesIO(), Image.new("I", (1, 1))
    im.putpixel((0, 0), -2**31)
    im.save(out, "TIFF")
    return out.getvalue()


TIFF = _tiff()
assert TIFF[:4] == b"II*\x00" and Image.open(io.BytesIO(TIFF)).getpixel((0, 0)) == -2**31
