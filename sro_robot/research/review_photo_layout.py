"""Detect a stable visual gutter without generating OCR or review evidence."""
from functools import lru_cache
from statistics import StatisticsError, correlation, median

from PIL import Image, ImageFilter, ImageOps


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
        with image.convert('L') as gray:
            gray.thumbnail((480, 480), Image.Resampling.LANCZOS)
            columns, rows = gray.size
            with gray.filter(ImageFilter.GaussianBlur(3)) as background:
                mask = bytes(ambient > 120 and pixel < 202 and ambient - pixel >= 24
                             for pixel, ambient in zip(gray.tobytes(), background.tobytes()))

    # The central blank stripe must persist through multiple overlapping text bands.
    bands = []
    for index in range(6):
        start, end = (round(rows * (.10 + .13 * index + shift)) for shift in (0, .13))
        bands.append([sum(mask[start * columns + x:end * columns + x:columns]) / (end - start)
                      for x in range(columns)])
    stripe = max(3, round(.012 * columns))
    inner, outer = round(.035 * columns), round(.145 * columns)
    candidates = []
    for x in range(round(.39 * columns), round(.64 * columns)):
        levels = [sum(b[x-stripe:x+stripe]) / (2 * stripe) for b in bands]
        sides = [min(sum(b[x-outer:x-inner]), sum(b[x+inner:x+outer])) / (outer - inner) for b in bands]
        ratios = [middle / side for middle, side in zip(levels, sides) if side > .012]
        if sum(ratio < .45 for ratio in ratios) >= 4 and max(levels) <= .23:
            candidates.append((sum(levels) + .04 * median(ratios), x))
    if not candidates:
        return None
    score = min(score for score, _ in candidates)
    best = [x for value, x in candidates if value <= score + .006]
    if best[-1] - best[0] > .09 * columns:
        return None
    cut = round(median(best))

    def ink(y, left, right):
        return sum(mask[y * columns + left:y * columns + right])

    # A running heading spanning both columns indicates a single wide sheet.
    # Ignore the outermost edge, where a photograph may show window or desk trim.
    if any(ink(y, cut - stripe, cut + stripe) >= stripe * .65
           and min(ink(y, cut - outer, cut - stripe), ink(y, cut + stripe, cut + outer)) >= (outer - stripe) * .12
           for y in range(round(.035 * rows), round(.13 * rows))):
        return None

    # Aligned rows from one two-column sheet also leave a central blank stripe.
    # Prefer the intact original when the text on the two sides moves in lockstep.
    pairs = [(ink(y, cut - outer, cut - inner), ink(y, cut + inner, cut + outer))
             for y in range(rows//8, 7*rows//8)]
    try:
        if correlation(*zip(*pairs)) > .84:
            return None
    except StatisticsError:
        return None
    return size, round(cut * size[0] / columns)
