#!/usr/bin/env python3
"""One isolated local dataset capture; private payloads never go to stdout.

The caller owns process/resource supervision. This helper accesses no app/DB or
external service and does not adjudicate recognized values or PDF text layers.
"""
from __future__ import annotations

import argparse
from contextlib import closing, redirect_stdout, redirect_stderr
import dataclasses
import hashlib
import importlib.metadata
import json
import logging
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from sro_robot.research.review_schema import (
    APPOINTMENT_PHOTO_EXTENSIONS, APPOINTMENT_REQUIRED, CAPTION_RESCAN_PROTOCOL, HEARING_RESCAN_PROTOCOL,
    FILING_CAPTION_PROTOCOL, MARGIN_RESCAN_PROTOCOL, PAGE_RESCAN_PROTOCOL, PARTY_RESCAN_PROTOCOL, SPREAD_RESCAN_PROTOCOL,
)

SOURCE_SCOPE = ("sro_robot", "scripts/dev/quality", "requirements.in", "requirements.txt", "pyproject.toml")
STANDARD_PROTOCOL = "standard"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_identity() -> dict:
    """Hash relevant tracked changes and untracked source, without exposing diff."""
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, timeout=5).decode().strip()
    patch = subprocess.check_output(["git", "diff", "--binary", "HEAD", "--", *SOURCE_SCOPE], cwd=ROOT, timeout=5)
    untracked = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", *SOURCE_SCOPE], cwd=ROOT, timeout=5,
    )
    state = hashlib.sha256(patch)
    for name in sorted(name for name in untracked.split(b"\0") if name):
        path = ROOT / os.fsdecode(name)
        if path.is_file():
            state.update(name + b"\0" + bytes.fromhex(digest(path)))
    return {"revision": revision, "source_dirty": bool(patch or untracked), "dirty_sha256": state.hexdigest()}


def runtime_identity(commands: list[str], *, model_names=("rus", "osd")) -> dict:
    """Identify invoked CLIs and the models used by this capture."""
    executables = []
    for command in dict.fromkeys(commands):
        resolved = shutil.which(command)
        if resolved is None:
            raise ValueError("capture_runtime_unavailable")
        executable = Path(resolved).resolve()
        entry = {"sha256": digest(executable), "models": {}, "models_identified": False}
        try:
            response = subprocess.run([str(executable), "--list-langs"], capture_output=True, text=True,
                                      timeout=2, check=True)
            match = re.search(r'List of available languages in "([^"]+)"', response.stdout + response.stderr)
            if match:
                directory = Path(match.group(1))
                entry["models"] = {name: digest(directory / (name + ".traineddata"))
                                   for name in model_names if (directory / (name + ".traineddata")).is_file()}
                entry["models_identified"] = set(entry["models"]) == set(model_names)
        except (OSError, subprocess.SubprocessError):
            pass
        executables.append(entry)
    versions = {}
    for package in ("Pillow", "pillow-heif", "pytesseract", "pdf2image"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "unavailable"
    tools = {}
    for name in ("pdftotext", "pdfinfo", "pdftoppm"):
        executable = shutil.which(name)
        tools[name] = digest(Path(executable)) if executable else None
    return {"reader_executables": tools, "platform": platform.system(), "machine": platform.machine(),
            "python": platform.python_version(), "packages": versions,
            "ocr_executables": executables,
            "native_optout": os.environ.get("SRO_TESSERACT_NATIVE") == "0"}


def capture_document(
    path: Path, *, appointment_photo_hearing: bool = False, appointment_photo_caption: bool = False,
) -> dict:
    """Capture one file in a disposable process, with a 50-second OCR budget.

    Accepting useful embedded PDF text with zero OCR calls is deliberate. That
    source remains a weak label, never independently verified ground truth.
    Primary pages come from the first returned variant, without best-of scoring.
    """
    from sro_robot.core import extract, entity_extract, ocr
    import pytesseract

    path = Path(path)
    if appointment_photo_caption and appointment_photo_hearing:
        raise ValueError("capture_appointment_modes_conflict")
    if appointment_photo_caption and path.suffix.lower() not in APPOINTMENT_PHOTO_EXTENSIONS:
        raise ValueError("appointment_caption_requires_photo")
    original_hash = digest(path)
    identity = source_identity()
    attempts, readings, commands = [], [], []
    used_models = {"rus", "osd"}
    completed = 0
    api = pytesseract.pytesseract
    original_run = api.run_tesseract
    originals = [(extract, "parse", extract.parse), (entity_extract, "parse_entity", entity_extract.parse_entity),
                 (ocr, "_tesseract", ocr._tesseract), (ocr, "_tesseract_with_source", ocr._tesseract_with_source)]

    def counted(*args, **kwargs):
        nonlocal completed
        command = str(api.tesseract_cmd)
        language = kwargs.get("lang") or (args[3] if len(args) > 3 else "")
        if language == "eng":
            used_models.add("eng")
        result = original_run(*args, **kwargs)
        completed += 1
        commands.append(command)
        return result

    def parser_wrapper(function):
        def wrapped(texts):
            card = function(texts)
            attempts.append((card, list(texts)))
            return card
        return wrapped

    def reader_wrapper(function, with_source):
        def wrapped(image, config, budget):
            result = function(image, config, budget)
            text, tsv = result if with_source else (result, None)
            readings.append({"config": config, "size": list(image.size), "text": text, "tsv": tsv})
            return result
        return wrapped

    budget = ocr.OcrBudget(deadline_seconds=50, tesseract_timeout_seconds=20, allow_native_tesseract=True)
    started = time.perf_counter()
    api.run_tesseract = counted
    for module, name, original in originals:
        setattr(module, name, parser_wrapper(original) if name in {"parse", "parse_entity"}
                else reader_wrapper(original, name == "_tesseract_with_source"))
    try:
        card = extract.parse_file(path, budget=budget)
        accepted = [texts for result, texts in attempts if result is card]
        if len(accepted) != 1 or not accepted[0]:
            raise ValueError("capture_parser_identity_failed")
        caption_start = len(readings)
        caption_readings = (capture_appointment_caption(path, budget=budget, variants=accepted[0])
                            if appointment_photo_caption else [])
        for reading in readings[caption_start:]:
            reading.update(purpose="appointment-caption", crop="top-three-fifths", transform="grayscale-autocontrast")
        party_readings = (capture_appointment_party(path, accepted[0], budget)
                          if appointment_photo_caption else [])
        hearing_readings = capture_appointment_hearing(path, accepted[0], budget) if appointment_photo_hearing else []
    finally:
        api.run_tesseract = original_run
        for module, name, original in originals:
            setattr(module, name, original)
    extract.add_review_candidates(card, accepted[0])
    seconds = time.perf_counter() - started
    primary = accepted[0][0]
    pages = primary.split("\f")
    if primary.endswith("\f"):
        pages.pop()
    text_pages = set(budget.text_layer_pages)
    # The reader's all-text fast path returns before populating its budget
    # page set. Reproduce only its explicit usability test, never correctness.
    if (path.suffix.lower() == ".pdf" and not completed and not budget.ocr_pages
            and len(primary.strip()) > 400 and all(len(page.strip()) >= 120 for page in pages)):
        text_pages.update(range(1, len(pages) + 1))
    text_pdf = path.suffix.lower() == ".pdf" and bool(text_pages) and not budget.ocr_pages
    if not completed and not text_pdf:
        raise ValueError("capture_ocr_liveness_failed")
    if original_hash != digest(path) or identity != source_identity():
        raise ValueError("capture_input_or_source_changed")
    snapshot = dataclasses.asdict(card)
    snapshot.pop("raw_text", None)
    hearing_evidence = {"appointment_hearing_readings": hearing_readings,
                        "appointment_hearing_source_sha256": original_hash} if hearing_readings else {}
    caption_evidence = {"appointment_caption_readings": caption_readings,
                        "appointment_caption_source_sha256": original_hash} if caption_readings else {}
    protocol = (CAPTION_RESCAN_PROTOCOL if appointment_photo_caption else
                HEARING_RESCAN_PROTOCOL if appointment_photo_hearing else STANDARD_PROTOCOL)
    return {"input_sha256": original_hash, "variants": accepted[0], "observed_pipeline": snapshot,
            **hearing_evidence, **caption_evidence,
            **({("appointment_spread" if party_readings.get("protocol") == SPREAD_RESCAN_PROTOCOL
                 else "appointment_party_rescan"): {**party_readings, "source_sha256": original_hash}}
               if party_readings else {}),
            "primary_pages": [{"page": i + 1, "text": text,
                               "origin": "ocr" if i + 1 in budget.ocr_pages else
                                         "embedded-text-weak" if i + 1 in text_pages else "unknown"}
                              for i, text in enumerate(pages)],
            "readings": readings,
            "capture": {"seconds": seconds, "completed_ocr": completed,
                        "protocol": protocol,
                        "parser_attempts": len(attempts), "accepted_parser_identity": True,
                        "ocr_pages": sorted(budget.ocr_pages), "text_layer_pages": sorted(text_pages),
                        "recovery_reasons": list(budget.recovery_reasons), "reference": "unverified",
                        **identity, "runtime": runtime_identity(commands, model_names=tuple(sorted(used_models)))}}


def capture_appointment_caption(path: Path, budget=None, *, variants: list[str] | None = None) -> list[str]:
    """Read the upper portion of an appointment photo separately from its main capture."""
    from sro_robot.core import ocr
    from sro_robot.core.appointment_extract import extract_appointment_fields

    path = Path(path)
    if path.suffix.lower() not in APPOINTMENT_PHOTO_EXTENSIONS:
        raise ValueError("appointment_caption_requires_photo")
    if variants is not None:
        fields = extract_appointment_fields(variants)
        if 'case_number' not in fields or 'applicant' in fields or 'judge_name' in fields:
            return []
    budget = budget or ocr.OcrBudget(deadline_seconds=50, tesseract_timeout_seconds=20, allow_native_tesseract=True)
    return ocr.read_appointment_photo_caption(path, budget, ocr.DEFAULT_MAX_IMAGE_PIXELS)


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


def capture_appointment_party(path: Path, variants: list[str], budget) -> dict:
    """Use two bounded page reads when Tesseract leaves required appointment data missing."""
    from PIL import Image, ImageEnhance, ImageOps
    from sro_robot.core import ocr
    from sro_robot.core.appointment_extract import appointment_caption_subject, extract_appointment_fields
    from sro_robot.research.review_photo_layout import photo_spread

    swift = Path('/usr/bin/swift')
    if sys.platform != 'darwin' or not swift.is_file():
        return {}
    fields = extract_appointment_fields(variants)

    def run(mode, *inputs):
        output = subprocess.run([str(swift), str(Path(__file__).with_name('appointment_vision.swift')),
                                 mode, *map(str, inputs)], check=True, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True,
                                timeout=budget.timeout(12, 'appointment party rescan')).stdout
        return [text.strip() for text in output.split('\f')[:-1]]

    try:
        budget.timeout(1, 'appointment party rescan')
        image, = ocr.load_pages(path, max_image_pixels=ocr.DEFAULT_MAX_IMAGE_PIXELS)
        with closing(image), tempfile.TemporaryDirectory(prefix='appointment-party-') as directory:
            directory = Path(directory)
            full = directory / 'spread.png'
            if image.width >= 1.25 * image.height:
                image.save(full)
                layout, = run('layout', full)
                gutter = spread_gutter(layout)
                visual = photo_spread(path) if gutter is None and image.width >= 1.8 * image.height else None
                if gutter is not None or (visual and visual[0] == image.size):
                    cut = round(gutter * image.width) if gutter is not None else visual[1]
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
                        texts = run('text', *inputs)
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
                                extra = run('text', *inputs)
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
                                    filing = run('text', color, gray)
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
                texts = run('page', plain, enhanced, gray_file)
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
                        captions = run('text', color_path, gray_path)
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
            texts = run('text', *paths)
            if len(texts) != 2 or not all(texts):
                return {}
            return {"protocol": PARTY_RESCAN_PROTOCOL, "engine": "macOS Vision", "platform": platform.mac_ver()[0],
                    "photo_width": image.width, "completed_reads": 3,
                    "crops": [{"x": region, "text": text} for region, text in zip(regions, texts)]}
    except (OSError, ValueError, subprocess.SubprocessError, ocr.OcrProcessingTimeout):
        return {}


def capture_appointment_hearing(path: Path, variants: list[str], budget) -> list[str]:
    """One oriented full-frame rescan when the primary hearing pair is partial."""
    from PIL import ImageOps
    import pytesseract
    from sro_robot.core import ocr
    from sro_robot.core.appointment_extract import extract_appointment_fields

    if path.suffix.lower() not in APPOINTMENT_PHOTO_EXTENSIONS:
        return []
    fields = extract_appointment_fields(variants)
    if 'case_number' not in fields or len({'hearing_date', 'hearing_time'} & fields.keys()) != 1:
        return []
    try:
        budget.timeout(1, "appointment hearing rescan")
        image, = ocr.load_pages(path, max_image_pixels=ocr.DEFAULT_MAX_IMAGE_PIXELS)
        with closing(image), closing(image.convert("L")) as grayscale, closing(ImageOps.autocontrast(grayscale)) as frame:
            text = ocr._tesseract(frame, "--psm 4", budget).strip()
    except (ocr.OcrProcessingTimeout, pytesseract.TesseractError):
        return []
    return [text] if text else []


class PrivateArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("capture_arguments_invalid")


def main(argv=None) -> int:
    parser = PrivateArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--private-root", type=Path, required=True)
    appointment_mode = parser.add_mutually_exclusive_group()
    appointment_mode.add_argument("--appointment-photo-hearing", action="store_true")
    appointment_mode.add_argument("--appointment-photo-caption", action="store_true")
    temporary = None
    previous_logging_disable = logging.root.manager.disable
    try:
        args = parser.parse_args(argv)
        root = args.private_root.resolve(strict=True)
        source, output = args.input.resolve(strict=True), args.output.resolve()
        if (root.is_relative_to(ROOT.resolve()) or ROOT.resolve().is_relative_to(root) or root == Path(root.anchor)
                or not root.is_dir() or source == output
                or not source.is_relative_to(root) or not output.is_relative_to(root)):
            raise ValueError("capture_private_boundary")
        # Library warnings may contain private paths; the isolated helper emits
        # only its fixed failure token. The payload is an atomic mode-0600 file.
        logging.disable(logging.CRITICAL)
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            options = {"appointment_photo_hearing": True} if args.appointment_photo_hearing else {}
            if args.appointment_photo_caption:
                options["appointment_photo_caption"] = True
            result = capture_document(source, **options)
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile("w", dir=output.parent, encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(result, stream, ensure_ascii=False)
        os.replace(temporary, output)
        return 0
    except Exception:
        print("dataset_capture_failed", file=sys.stderr)
        return 1
    finally:
        logging.disable(previous_logging_disable)
        if temporary is not None:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
