"""Image preparation for returning images to the calling model as MCP image content.

The calling model (e.g. Claude in Claude Code) looks at the image itself, so the
service needs no model permissions. Images are downscaled to a size vision models
use natively (long edge <= 1568 px) to keep payloads small and readable.
"""

import base64
import io

from PIL import Image, ImageOps

from .netguard import FetchError

Image.MAX_IMAGE_PIXELS = 80_000_000      # decompression-bomb guard
MAX_EDGE = 1568
JPEG_QUALITY = 80
PASSTHROUGH_MAX_BYTES = 1_000_000        # small PNG/JPEG that already fit are returned as-is


def _open(data):
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Image.DecompressionBombError:
        raise FetchError("image is too large (pixel count)")
    except Exception:
        raise FetchError("not a decodable image (supported: png, jpeg, gif, webp, bmp)")
    return img


def _to_jpeg(img):
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, "white")
        bg.paste(img, mask=img.split()[-1])
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return buf.getvalue()


def prepare_image(data, max_edge=MAX_EDGE):
    """Return (bytes, format, info) ready to send as MCP image content."""
    img = _open(data)
    src_fmt = (img.format or "").lower()
    orig = img.size
    frames = getattr(img, "n_frames", 1)
    if frames > 1:
        img.seek(0)                       # animated gif/webp: first frame
    img = ImageOps.exif_transpose(img)
    fits = max(img.size) <= max_edge
    if fits and frames == 1 and src_fmt in ("png", "jpeg") and len(data) <= PASSTHROUGH_MAX_BYTES:
        out, fmt = data, src_fmt
    else:
        if not fits:
            img.thumbnail((max_edge, max_edge))
        out, fmt = _to_jpeg(img), "jpeg"
    return out, fmt, {"source_format": src_fmt, "original_size": list(orig),
                      "returned_size": list(img.size), "bytes": len(out),
                      **({"note": f"animated image ({frames} frames): first frame only"} if frames > 1 else {})}


def screenshot_tiles(b64png, width=1280, tile_height=1280, max_tiles=3):
    """Split a full-page PNG screenshot into readable JPEG tiles from the top of the page."""
    img = _open(base64.b64decode(b64png)).convert("RGB")
    full = img.size
    if img.width > width:
        img = img.resize((width, max(1, int(img.height * width / img.width))))
    tiles = []
    for top in range(0, img.height, tile_height):
        if len(tiles) >= max_tiles:
            break
        tiles.append(_to_jpeg(img.crop((0, top, img.width, min(top + tile_height, img.height)))))
    covered = min(img.height, tile_height * max_tiles)
    return tiles, {"page_size": list(full), "scaled_width": img.width, "tiles": len(tiles),
                   "covered_height": covered, "page_height_scaled": img.height,
                   "truncated": covered < img.height,
                   "bytes": sum(len(t) for t in tiles)}
