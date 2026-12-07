"""Detect a stable visual gutter without generating OCR or review evidence."""
from functools import lru_cache
from sro_robot.core.photo_layout import spread_cut

from PIL import Image, ImageOps


@lru_cache(maxsize=256)
def photo_spread(path):
    """Return oriented geometry for an immutable, already validated original."""
    try:
        image = Image.open(path)
    except Image.DecompressionBombError:
        return None
    with image:
        if (image.format not in {'JPEG', 'PNG'} or getattr(image, 'n_frames', 1) != 1
                or image.width * image.height > 12_000_000):
            return None
        size = image.size[::-1] if image.getexif().get(274, 1) in (5, 6, 7, 8) else image.size
        if min(size) < 300 or size[0] < 1.25 * size[1]:
            return None
        ImageOps.exif_transpose(image, in_place=True)
        cut = spread_cut(image)
        return (size, cut) if cut is not None else None
