"""Bounded same-original photo rescans shared by office and calibration."""
from __future__ import annotations

from contextlib import closing
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import tempfile

from sro_robot.research.review_schema import (
    APPOINTMENT_REQUIRED, FILING_CAPTION_PROTOCOL, MARGIN_RESCAN_PROTOCOL,
    PAGE_RESCAN_PROTOCOL, PARTY_RESCAN_PROTOCOL, SPREAD_RESCAN_PROTOCOL,
)

_VISION_SWIFT = Path(__file__).with_name("appointment_vision.swift")
_VISION_BUILD_DIR = _VISION_SWIFT.resolve().parents[2] / ".local-run" / "appointment-vision"
_SWIFT = "/usr/bin/swift"
_VISION_LAUNCH_ERRORS = {
    errno.ENOENT, errno.EACCES, errno.ENOEXEC,
    # macOS errno values, which Python may not export under these names.
    getattr(errno, "EBADEXEC", 85), getattr(errno, "EBADARCH", 86), getattr(errno, "EBADMACHO", 88),
}


def vision_binary_path(source: bytes | None = None) -> Path:
    digest = hashlib.sha256(_VISION_SWIFT.read_bytes() if source is None else source).hexdigest()
    return _VISION_BUILD_DIR / f"{platform.machine()}-{platform.mac_ver()[0]}-{digest}"


def vision_build_directory_owned(path: Path, forbidden_permissions: int) -> bool:
    directory = path.lstat()
    return (stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid()
            and not directory.st_mode & forbidden_permissions)


def _vision_command() -> tuple[str, ...]:
    if sys.platform == "darwin" and os.environ.get("SRO_APPOINTMENT_VISION_NATIVE") == "1":
        try:
            path = vision_binary_path()
            executable = path.lstat()
            if (vision_build_directory_owned(path.parent.parent, 0o022)
                    and vision_build_directory_owned(path.parent, 0o077)
                    and stat.S_ISREG(executable.st_mode) and executable.st_uid == os.getuid()
                    and not executable.st_mode & 0o077
                    and executable.st_mode & stat.S_IXUSR):
                return (str(path),)
        except OSError:
            pass
    return _SWIFT, str(_VISION_SWIFT)


def _read_vision(command, mode, inputs, budget, stage):
    args = [mode, *map(str, inputs)]
    try:
        return subprocess.run([*command, *args], capture_output=True, check=True, text=True,
                              timeout=budget.timeout(12, stage)).stdout
    except OSError as exc:
        # A local executable can disappear or be rejected by the OS before
        # launch. Keep the existing interpreter path in those cases only.
        if len(command) != 1 or exc.errno not in _VISION_LAUNCH_ERRORS:
            raise
        return subprocess.run([_SWIFT, str(_VISION_SWIFT), *args], capture_output=True,
                              check=True, text=True, timeout=budget.timeout(12, stage)).stdout


def _vision_readings(command, mode, inputs, budget, stage, frames=None):
    """Pair each reading order with its own tokens and input crop."""
    locations = getattr(budget, "photo_locations", None) if frames else None
    request = mode + "-words" if locations is not None else mode
    output = _read_vision(command, request, inputs, budget, stage)
    parts = [part.strip() for part in output.split('\f')[:-1]]
    orders = 2 if mode == "page" else 1
    expected = orders * len(inputs)
    if locations is None or len(parts) == expected:
        return parts
    if len(parts) != 2 * expected or len(frames) != len(inputs):
        return []
    from .source_locations import vision_words
    readings = parts[::2]
    for i, (text, payload) in enumerate(zip(readings, parts[1::2])):
        try:
            tokens = json.loads(payload)
        except ValueError:
            continue
        locations.record_photo_read(text, vision_words(text, tokens), frames[i // orders])
    return readings


def spread_gutter(layout: str) -> float | None:
    """Find one persistent vertical gap between two substantial text regions."""
    boxes = []
    for line in layout.splitlines():
        x1, x2, y = map(float, line.split())
        if 0 <= x1 < x2 <= 1 and .12 < y < .89:
            boxes.append((x1, x2, y))
    if len(boxes) < 24:
        return None
    runs = []
    for i in range(56, 145):
        x = i / 200
        left = [b for b in boxes if b[1] <= x - .01]
        right = [b for b in boxes if b[0] >= x + .01]
        if min(len(left), len(right)) < 10 or len(left) + len(right) < .95 * len(boxes):
            continue
        if min(max(b[1] for b in side) - min(b[0] for b in side) for side in (left, right)) < .19:
            continue
        top = min(max(b[2] for b in side) for side in (left, right))
        bottom = max(min(b[2] for b in side) for side in (left, right))
        if top - bottom < .24:
            continue
        if runs and runs[-1][-1] == i - 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    wide = [run for run in runs if len(run) >= 5]
    return (wide[0][0] + wide[0][-1]) / 400 if len(wide) == 1 else None


def spread_left_inset(layout, cut, width):
    """Locate a wide empty/sidebar margin from the left page's long text rows."""
    left_edges = []
    for line in layout.splitlines():
        start, stop, y = map(float, line.split())
        if 0 <= start < stop <= cut / width and .09 < y < .91 and (stop - start) * width >= .30 * cut:
            left_edges.append(start * width)
    if len(left_edges) >= 8 and (edge := min(left_edges)) >= .20 * cut:
        return round(edge - .06 * cut)
    return 0


def capture_spread_docket(image, cut, texts, run, directory, budget):
    """Collect bounded same-original docket evidence, without choosing a case."""
    from PIL import Image, ImageEnhance, ImageOps
    import pytesseract
    from sro_robot.core import ocr
    from sro_robot.core.appointment_extract import extract_appointment_fields
    from sro_robot.core.extract import _case_candidate_locations

    if image.width < 1.25 * image.height or len(texts) != 4 or not 0 < cut < image.width:
        return {}
    left = [extract_appointment_fields([text]) for text in texts[:2]]
    required = {'court', 'doc_date', 'debtor_name'}
    if (any(_case_candidate_locations(text) for text in texts[:2])
            or any(not required <= fields.keys() for fields in left)
            or any(left[0][name]['value'].casefold() != left[1][name]['value'].casefold() for name in required)):
        return {}
    right = [list(_case_candidate_locations(text)) for text in texts[2:]]
    if any(len(cases) != 1 for cases in right):
        return {}
    first, second = (cases[0][0] for cases in right)
    district, _, serial_year = first.partition('-')
    other_district, _, other_serial_year = second.partition('-')
    # A bounded disagreement is the observable reason for the line rescan.
    if (district != other_district or first == second or len(serial_year) != len(other_serial_year)
            or serial_year.partition('/')[2] != other_serial_year.partition('/')[2]
            or sum(a != b for a, b in zip(serial_year, other_serial_year)) != 1):
        return {}
    try:
        budget.timeout(1, 'appointment docket rescan')
        paths = []
        with closing(image.crop((0, 0, cut, image.height))) as page:
            for name, scale in (('color', 1.25), ('gray', 1.5)):
                size = (max(1, round(page.width * scale)), max(1, round(page.height * scale)))
                if size[0] * size[1] > ocr.DEFAULT_MAX_IMAGE_PIXELS:
                    return {}
                target = directory / ('docket-left-' + name + '.png')
                with closing(page.resize(size, Image.Resampling.BICUBIC)) as enlarged:
                    if name == 'color':
                        with closing(ImageEnhance.Contrast(enlarged).enhance(1.10)) as prepared:
                            prepared.save(target)
                    else:
                        with closing(enlarged.convert('L')) as gray, closing(ImageOps.autocontrast(gray)) as prepared:
                            prepared.save(target)
                paths.append(target)
        if budget.photo_locations is not None:
            left_readings = run('text', *paths, frames=[(0, 0, cut / image.width, 1)] * 2)
        else:
            left_readings = run('text', *paths)
        if len(left_readings) != 2 or not all(left_readings):
            return {}
        with closing(image.crop((cut, 0, image.width, image.height))) as page:
            target = directory / 'docket-right.png'
            page.save(target)
            encoded, = run('case-boxes', target)
            boxes = json.loads(encoded)
            if not isinstance(boxes, list) or len(boxes) != 1 or not isinstance(boxes[0], dict):
                return {}
            box = boxes[0]
            identified = {case for case, *_ in _case_candidate_locations(box.get('text', ''))}
            if len(identified) != 1 or not identified <= {first, second}:
                return {}
            quad = box.get('quad')
            if (not isinstance(quad, list) or len(quad) != 4
                    or any(not isinstance(point, list) or len(point) != 2
                           or any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1
                                  for value in point) for point in quad)):
                return {}
            tl, bl, br, tr = [(x * page.width, y * page.height) for x, y in quad]
            if (max(point[1] for point in quad) > .40 or tl[0] >= tr[0] or bl[0] >= br[0]
                    or tl[1] >= bl[1] or tr[1] >= br[1]):
                return {}
            # Ordered glyph corners must form a convex quad, not a crossed or
            # folded polygon that could rectify unrelated pixels.
            for a, b, c in zip(quad, quad[1:] + quad[:1], quad[2:] + quad[:2]):
                if (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]) >= 0:
                    return {}
            width = round(math.dist(tl, tr) * 4)
            height = round(math.dist(tl, bl) * 4)
            if min(width, height) < 4 or (width + 32) * (height + 32) > ocr.DEFAULT_MAX_IMAGE_PIXELS:
                return {}
            with closing(page.convert('L')) as gray:
                with closing(gray.transform((width, height), Image.Transform.QUAD, (*tl, *bl, *br, *tr),
                                            resample=Image.Resampling.BICUBIC)) as line:
                    with closing(ImageOps.autocontrast(line)) as contrast, closing(
                            ImageOps.expand(contrast, border=16, fill=220)) as padded:
                        docket_file = directory / 'rectified-docket.png'
                        padded.save(docket_file)
            right_readings = []
            for psm in (8, 13):
                text = pytesseract.image_to_string(
                    str(docket_file), lang='eng', config=f'--psm {psm} -c tessedit_char_whitelist=A0123456789-/',
                    timeout=budget.timeout(budget.tesseract_timeout_seconds, 'appointment docket rescan'),
                ).strip()
                if not text:
                    return {}
                right_readings.append(text)
        return {'protocol': 'appointment-spread-docket-v1', 'completed_reads': 5,
                'vision_reads': 3, 'tesseract_reads': 2,
                'left_readings': left_readings, 'right_readings': right_readings, 'right_quad': quad,
                'right_vision_case': next(iter(identified)),
                'quad_frame': 'right-page-top-origin', 'quad_order': ['top-left', 'bottom-left', 'bottom-right', 'top-right'],
                'left_transforms': ['resize-1.25-contrast-1.10', 'resize-1.5-grayscale-autocontrast'],
                'right_transform': 'quad-4x-grayscale-autocontrast-padding-16', 'right_padding_fill': 220,
                'right_language': 'eng', 'right_psm': [8, 13], 'right_whitelist': 'A0123456789-/'}
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError, ocr.OcrProcessingTimeout):
        return {}


def capture_appointment_party(path: Path, variants: list[str], budget, *, max_pixels=None, office=False) -> dict:
    """Use two bounded page reads when Tesseract leaves required appointment data missing."""
    from PIL import Image, ImageEnhance, ImageOps
    from sro_robot.core import ocr
    from sro_robot.core.appointment_extract import appointment_caption_subject, extract_appointment_fields
    from .photo_layout import spread_cut

    command = _vision_command()
    if sys.platform != 'darwin' or (len(command) != 1 and not Path(command[0]).is_file()):
        return {}
    fields = extract_appointment_fields(variants)

    def run(mode, *inputs, frames=None):
        return _vision_readings(command, mode, inputs, budget, 'appointment party rescan',
                                frames if office else None)

    try:
        budget.timeout(1, 'appointment party rescan')
        image = ocr.oriented_photo_page(path, budget, max_pixels or ocr.DEFAULT_MAX_IMAGE_PIXELS)
        with closing(image), tempfile.TemporaryDirectory(prefix='appointment-party-') as directory:
            directory = Path(directory)
            full = directory / 'spread.png'
            if image.width >= 1.25 * image.height:
                image.save(full)
                layout, = run('layout', full)
                gutter = spread_gutter(layout)
                visual = spread_cut(image) if gutter is None and (office or image.width >= 1.8 * image.height) else None
                if gutter is not None or visual:
                    cut = round(gutter * image.width) if gutter is not None else visual
                    inputs = []
                    pages = [{"x": [0, cut]}, {"x": [cut, image.width]}]
                    proof = {"protocol": SPREAD_RESCAN_PROTOCOL, "engine": "macOS Vision",
                             "platform": platform.mac_ver()[0], "size": list(image.size),
                             "completed_reads": 1, "pages": pages}
                    try:
                        for i, page in enumerate(pages):
                            x1, x2 = page["x"]
                            with closing(image.crop((x1, 0, x2, image.height))) as crop:
                                png, gray_file = directory / f'region-{i}.png', directory / f'region-{i}-gray.png'
                                crop.save(png)
                                with closing(crop.convert('L')) as gray:
                                    gray.save(gray_file)
                                inputs.extend((png, gray_file))
                        split = cut / image.width
                        texts = run('text', *inputs, frames=[(0, 0, split, 1)] * 2 + [(split, 0, 1, 1)] * 2)
                    except (OSError, ValueError, subprocess.SubprocessError, ocr.OcrProcessingTimeout):
                        return proof if gutter is not None else {}
                    if len(texts) == 4 and all(texts):
                        if gutter is None:
                            # A pixel gutter is a crop suggestion. Only retain it
                            # when two actual left-page reads identify one act.
                            left_fields = [extract_appointment_fields([text]) for text in texts[:2]]
                            if any(not left_fields[0].get(name, {}).get('value') or
                                   left_fields[0][name]['value'] != left_fields[1].get(name, {}).get('value')
                                   for name in ('case_number', 'court', 'doc_date')):
                                return {}
                        for page, pair in zip(pages, (texts[:2], texts[2:])):
                            page["readings"] = pair
                        proof["completed_reads"] = 5
                        if (image.width >= 1.8 * image.height and image.width * image.height <= 4_000_000
                                and (inset := spread_left_inset(layout, cut, image.width))):
                            try:
                                inputs = []
                                for i, (start, end) in enumerate(((inset, cut), (cut, image.width))):
                                    with closing(image.crop((start, 0, end, image.height))) as crop:
                                        size = (crop.width * 3 // 2, crop.height * 3 // 2)
                                        with closing(crop.resize(size, Image.Resampling.BICUBIC)) as scaled:
                                            color, gray = directory / f'wide-{i}.png', directory / f'wide-{i}-gray.png'
                                            with closing(ImageEnhance.Contrast(scaled).enhance(1.12)) as enhanced:
                                                enhanced.save(color)
                                            with closing(scaled.convert('L')) as flat:
                                                flat.save(gray)
                                    inputs.extend((color, gray))
                                extra = run('text', *inputs, frames=[(inset / image.width, 0, split, 1)] * 2
                                            + [(split, 0, 1, 1)] * 2)
                            except (OSError, ValueError, subprocess.SubprocessError, ocr.OcrProcessingTimeout):
                                return proof
                            if len(extra) == 4 and all(extra):
                                proof['wide_rescan'] = {'left_inset': inset, 'readings': [extra[:2], extra[2:]]}
                            if 'debtor_name' not in fields and inset >= .30 * cut:
                                # The wider inset keeps role lines starting to the
                                # left of the principal court text block.
                                scope = inset - round(.08 * cut)
                                color, gray = directory / 'filing-left-color.png', directory / 'filing-left-gray.png'
                                try:
                                    with closing(image.crop((scope, 0, cut, image.height))) as crop:
                                        size = (round(crop.width * 1.5), round(crop.height * 1.5))
                                        with closing(crop.resize(size, Image.Resampling.BICUBIC)) as scaled:
                                            with closing(ImageEnhance.Contrast(scaled).enhance(1.12)) as enhanced:
                                                enhanced.save(color)
                                            with closing(scaled.convert('L')) as flat, closing(ImageOps.autocontrast(flat)) as enhanced:
                                                enhanced.save(gray)
                                    filing = run('text', color, gray, frames=[(scope / image.width, 0, split, 1)] * 2)
                                except (OSError, ValueError, subprocess.SubprocessError, ocr.OcrProcessingTimeout):
                                    return proof
                                if len(filing) == 2 and all(filing):
                                    proof['wide_filing_rescan'] = {
                                        'protocol': 'appointment-wide-filing-v1', 'completed_reads': 2,
                                        'left_inset': scope, 'principal_inset': inset, 'readings': filing,
                                        'transforms': ['resize-1.5-contrast-1.12', 'resize-1.5-grayscale-autocontrast'],
                                    }
                        if docket := capture_spread_docket(image, cut, texts, run, directory, budget):
                            proof['docket_rescan'] = docket
                    return proof if gutter is not None or proof['completed_reads'] == 5 else {}
            if set(APPOINTMENT_REQUIRED) <= fields.keys():
                return {}
            if image.width < 1.5 * image.height:
                inset = max(1, image.width // 100)
                plain, enhanced = directory / 'page.png', directory / 'inset.png'
                image.save(plain)
                with closing(image.crop((inset, 0, image.width - inset, image.height))) as crop:
                    with closing(crop.convert('L')) as gray, closing(ImageOps.autocontrast(gray)) as contrast:
                        contrast.save(enhanced)
                gray_file = directory / 'gray.png'
                with closing(image.convert('L')) as gray:
                    gray.save(gray_file)
                edge = inset / image.width
                texts = run('page', plain, enhanced, gray_file,
                            frames=[(0, 0, 1, 1), (edge, 0, 1 - edge, 1), (0, 0, 1, 1)])
                if len(texts) != 6 or not all(texts[:4:2]):
                    return {}
                proof = {"protocol": PAGE_RESCAN_PROTOCOL, "engine": "macOS Vision", "platform": platform.mac_ver()[0],
                        "photo_width": image.width, "completed_reads": 2,
                        "crops": [{"x": bounds, "text": text} for bounds, text in
                                  zip(([0, image.width], [inset, image.width - inset]), texts[:4:2])]}
                if texts[1] and texts[5]:
                    proof["margin_rescan"] = {"protocol": MARGIN_RESCAN_PROTOCOL, "additional_reads": 1,
                                              "color": texts[1], "grayscale": texts[5]}
                # A tall frame can split an otherwise readable caption into
                # misplaced fragments. Reuse the top-three-fifths scope at
                # higher resolution, but only if the full reads lack a debtor.
                if (image.height >= image.width and 'debtor_name' not in fields
                        and not any('debtor_name' in extract_appointment_fields([text]) for text in texts)):
                    bottom = image.height * 3 // 5
                    try:
                        with closing(image.crop((0, 0, image.width, bottom))) as top:
                            scale = min(2, 3400 / max(top.size))
                            size = (max(1, round(top.width * scale)), max(1, round(top.height * scale)))
                            color_path, gray_path = directory / 'filing-color.png', directory / 'filing-gray.png'
                            with closing(top.resize(size, Image.Resampling.BICUBIC)) as enlarged:
                                enlarged.save(color_path)
                            with closing(top.convert('L')) as gray, closing(ImageOps.autocontrast(gray)) as contrast:
                                with closing(contrast.resize(size, Image.Resampling.BICUBIC)) as enlarged:
                                    enlarged.save(gray_path)
                        captions = run('text', color_path, gray_path, frames=[(0, 0, 1, bottom / image.height)] * 2)
                    except (OSError, ValueError, subprocess.SubprocessError, ocr.OcrProcessingTimeout):
                        return proof
                    if len(captions) == 2 and all(appointment_caption_subject(text) for text in captions):
                        proof["filing_caption"] = {"protocol": FILING_CAPTION_PROTOCOL, "completed_reads": 2,
                                                   "height": image.height, "bottom": bottom, "readings": captions}
                return proof
            if 'debtor_name' in fields:
                return {}
            titles, = run('titles', full)
            centers = {float(value) for value in titles.splitlines()}
            if len(centers) != 1:
                return {}
            center, = centers
            paths, regions = [], []
            for i, (left, right) in enumerate(((.36, .41), (.385, .367))):
                x1 = max(0, round(center * image.width - left * image.height))
                x2 = min(image.width, round(center * image.width + right * image.height))
                if x2 - x1 < .5 * image.height:
                    return {}
                regions.append([x1, x2])
                with closing(image.crop((x1, 0, x2, image.height))) as crop, closing(crop.convert('L')) as gray:
                    with closing(ImageOps.autocontrast(gray)) as contrast:
                        scale = min(3, 3400 / contrast.height)
                        with closing(contrast.resize((round(contrast.width * scale), round(contrast.height * scale)),
                                                     Image.Resampling.BICUBIC)) as raster:
                            paths.append(directory / f'page-{i}.png')
                            raster.save(paths[-1])
            texts = run('text', *paths, frames=[(x1 / image.width, 0, x2 / image.width, 1) for x1, x2 in regions])
            if len(texts) != 2 or not all(texts):
                return {}
            return {"protocol": PARTY_RESCAN_PROTOCOL, "engine": "macOS Vision", "platform": platform.mac_ver()[0],
                    "photo_width": image.width, "completed_reads": 3,
                    "crops": [{"x": region, "text": text} for region, text in zip(regions, texts)]}
    except (OSError, ValueError, subprocess.SubprocessError, ocr.OcrProcessingTimeout):
        return {}


def _filing_header(page, budget, directory, *, include_tesseract=False, bounds=None):
    """Read the upper text block of one already isolated physical page."""
    from PIL import Image, ImageOps
    from . import ocr

    with page.copy() as bounded:
        bounded.thumbnail((2600, 2600))
        with bounded.crop((0, 0, bounded.width, int(.63 * bounded.height))) as top:
            scale = min(2.5, 3400 / top.width, 4000 / top.height)
            size = tuple(max(1, round(edge * scale)) for edge in top.size)
            with top.resize(size, Image.Resampling.BICUBIC) as large, large.convert("L") as gray:
                with ImageOps.autocontrast(gray) as view:
                    path = Path(directory) / "filing-header.png"
                    view.save(path)
                    reads = []
                    frame = (bounds[0], 0, bounds[1], top.height / bounded.height) if bounds else None
                    command = _vision_command()
                    if sys.platform == "darwin" and (len(command) == 1 or Path(command[0]).is_file()):
                        reads.extend(_vision_readings(command, "text", (path,), budget, "filing header",
                                                       [frame] if frame else None))
                        reads = [text for text in reads if text]
                    if include_tesseract:
                        for mode in ((6,) if reads else (4, 6)):
                            reads.append(ocr.read_photo_crop(view, mode, budget, frame))
                    return [t for t in reads if t]


def read_spread_biography(path, budget, max_pixels, cut, inset):
    from . import ocr
    with ocr.oriented_photo_page(path, budget, max_pixels) as image:
        if not 0 <= inset < cut < image.width:
            return []
        with image.crop((inset, 0, cut, image.height)) as page, tempfile.TemporaryDirectory() as tmp:
            return _filing_header(page, budget, tmp, include_tesseract=True,
                                  bounds=(inset / image.width, cut / image.width))


def read_event_detail(path, budget, max_pixels, cut, inset, *, hearing_needed, party_needed):
    """Read the printed caption date and, when needed, the entire event page."""
    from PIL import Image, ImageOps
    from . import ocr
    from .appointment_extract import _DATE, _date_value

    result = {}
    with closing(ocr.oriented_photo_page(path, budget, max_pixels)) as image:
        if not 0 <= inset < (cut or image.width) <= image.width:
            return result
        with image.crop((inset, 0, cut or image.width, image.height)) as page, tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'page.png'
            page.save(source)
            rows = _read_vision(_vision_command(), 'caption-date', (source,), budget, 'caption date').strip().splitlines()
            if len(rows) == 1:
                coords = [float(x) for x in rows[0].split()]
                if len(coords) == 4 and all(0 <= n <= 1 for n in coords):
                    x, y, right, bottom = coords
                    if 0 < right - x <= .95 and 0 < bottom - y < .12:
                        box = (int(page.width * max(0, x-.005)), int(page.height * max(0, y-.005)),
                               math.ceil(page.width * min(1, right+.005)), math.ceil(page.height * min(1, bottom+.005)))
                        with page.crop(box) as line:
                            scale = min(3, 3400 / line.width)
                            with line.resize((max(1, round(line.width * scale)), max(1, round(line.height * scale))),
                                             Image.Resampling.BICUBIC) as enlarged, enlarged.convert("L") as gray:
                                with ImageOps.autocontrast(gray) as view:
                                    texts = [ocr._tesseract(view, f"--psm {mode}", budget).strip() for mode in (6, 7)]
                        matches = [re.fullmatch(r'\s*(?P<date>' + _DATE.pattern + r')\s*(?:г(?:ода)?\.?)?\s*',
                                                text, re.I) for text in texts]
                        if all(matches) and (value := _date_value(matches[0])) and value == _date_value(matches[1]):
                            result['doc_date'] = {'source': 'appointment:photo-date', 'value': value, 'source_page': 1,
                                                  'source_variant': 0, 'source_start': matches[0].start('date'),
                                                  'source_end': matches[0].end('date'), 'source_excerpt': texts[0],
                                                  'crop': list(box), 'left_inset': inset}
            if party_needed and (header := _filing_header(page, budget, tmp)):
                result["caption"] = header[0]
            if hearing_needed:
                page.thumbnail((2600, 2600))
                scale = min(2.5, 3400/page.width, 4000/page.height)
                size = tuple(max(1, round(edge * scale)) for edge in page.size)
                with page.resize(size, Image.Resampling.BICUBIC) as large, large.convert("L") as gray:
                    with ImageOps.autocontrast(gray) as view:
                        result['reading'] = ocr._tesseract(view, '--psm 6', budget)
    return result
