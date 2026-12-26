"""Compare artwork without changing the image bytes used for tagging."""

import threading
import time
from collections import OrderedDict
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageChops, ImageFilter, ImageStat

# Leave space for the FLAC picture header in a 24-bit metadata block.
COVER_LIMIT = 16_000_000
COVER_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png"}
_decode = threading.Lock()


def image_cover(data):
    if not data or len(data) > COVER_LIMIT:
        return None
    try:
        with Image.open(BytesIO(data), formats=list(COVER_FORMATS)) as image:
            if image.width * image.height > 40_000_000 or image.mode == "CMYK":
                return None
            if image.format not in COVER_FORMATS:
                return None
            mime = COVER_FORMATS[image.format]
            image.verify()
        return mime, data
    except OSError, SyntaxError, ValueError, Image.DecompressionBombError:
        return None


@lru_cache(maxsize=3)
def signature(cover):
    # Decode one large image at a time even with concurrent Telegram downloads.
    with _decode, Image.open(BytesIO(cover[1])) as image:
        size = image.size
        image.draft("RGB", (320, 320))
        image.thumbnail((320, 320))
        preview = image.convert("RGB")
        return size, preview


def detail(image):
    gray = image.convert("L")
    blurred = gray.filter(ImageFilter.GaussianBlur(1))
    return ImageStat.Stat(ImageChops.difference(gray, blurred)).rms[0]


def best_cover(current, *candidates):
    """Anchor comparison to the original to avoid drifting between editions."""
    reference = None
    best = None
    width = height = 0
    for cover in (current, *candidates):
        if not cover or cover == best:
            continue
        try:
            (w, h), preview = signature(cover)
        except OSError, ValueError, SyntaxError, Image.DecompressionBombError:
            continue
        if w <= width or h <= height:
            continue
        sample = preview.resize((24, 24))
        if reference is not None:
            original, reference_size, sharpness = reference
            delta = ImageStat.Stat(ImageChops.difference(original, sample))
            if sum(delta.mean) / 3 > 8 or max(delta.rms) > 24:
                continue
            # Measure local contrast at a common scale, not at native resolution.
            if detail(preview.resize(reference_size)) < sharpness * 0.75:
                continue
        if cover is current:
            reference = sample, preview.size, detail(preview)
        best, width, height = cover, w, h
    return best


class CoverCache:
    """Keep alternative editions for comparison with each track's own cover."""

    def __init__(self, budget=64 * 1024 * 1024):
        self.budget = budget
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            entry = self.entries.get(key)
            if entry and time.monotonic() < entry[0]:
                self.entries.move_to_end(key)
                return entry[1]
            self.entries.pop(key, None)

    def put(self, key, covers):
        size = sum(len(data) for _, data in covers)
        if not size or size > self.budget:
            return
        with self.lock:
            self.entries.pop(key, None)
            self.entries[key] = (time.monotonic() + 3600, covers, size)
            while len(self.entries) > 128 or sum(item[2] for item in self.entries.values()) > self.budget:
                self.entries.popitem(last=False)
