"""Local, on-demand text selection for one rasterized review page."""

from io import BytesIO
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET

from PIL import Image, ImageOps
from pdf2image import pdfinfo_from_path
from pdf2image.exceptions import PDFInfoNotInstalledError, PDFPageCountError, PDFPopplerTimeoutError

from sro_robot.core.ocr import OcrBudget, _tesseract_with_source
from sro_robot.core.source_locations import _clean, words_from_tsv


PAGE_TEXT_SLOTS = threading.BoundedSemaphore(1)
MAX_PAGE_WORDS = 6000
MAX_WORD_LENGTH = 256


def _embedded_lines(pdf: bytes, page: int, size: tuple[int, int]) -> tuple[list[list[dict]], int]:
    with tempfile.TemporaryDirectory(prefix="sro-page-text-") as directory:
        source = Path(directory) / "source.pdf"
        source.write_bytes(pdf)
        with tempfile.TemporaryFile(dir=directory) as output:
            subprocess.run(
                ["pdftotext", "-f", str(page), "-l", str(page), "-bbox-layout", str(source), "-"],
                stdout=output, stderr=subprocess.DEVNULL, check=True, timeout=4,
            )
            output.seek(0)
            maximum = 4 * 1024 * 1024
            xml = output.read(maximum + 1)
            if len(xml) > maximum:
                return [], 0
        sheet = ET.fromstring(xml).find(".//{*}page")
        if sheet is None or sheet.find(".//{*}word") is None:
            return [], 0
        info = pdfinfo_from_path(str(source), first_page=page, last_page=page, timeout=3)
    rotation = next((int(value) % 360 for key, value in info.items()
                     if key.split() in (["Page", str(page), "rot"], ["Page", "rot"])), 0)
    width, height = float(sheet.attrib["width"]), float(sheet.attrib["height"])
    if not (0 < width < float("inf") and 0 < height < float("inf")):
        return [], 0
    # Poppler reports the unrotated dimensions with already rotated boxes.
    # Match the aspect ratio of the actual raster, including landscape pages.
    raster_ratio = size[0] / size[1]
    if rotation in (90, 270):
        width, height = height, width
    if abs(width / height - raster_ratio) > 0.01 * raster_ratio:
        return [], 0
    lines = []
    count = 0
    for source_line in sheet.iterfind(".//{*}line"):
        line = []
        for node in source_line.iterfind("{*}word"):
            word = "".join(node.itertext()).strip()
            x, y, right, bottom = (float(node.attrib[key]) for key in ("xMin", "yMin", "xMax", "yMax"))
            if (0 < len(word) <= MAX_WORD_LENGTH and "\ufffd" not in word
                    and 0 <= x < right <= width and 0 <= y < bottom <= height):
                line.append({
                    "text": word, "x": x / width, "y": y / height,
                    "width": (right - x) / width, "height": (bottom - y) / height,
                })
                count += 1
                if count >= MAX_PAGE_WORDS:
                    return [*lines, line], rotation
        if line:
            lines.append(line)
    return lines, rotation


def selectable_page_lines(raster: bytes, *, pdf: bytes | None, page: int) -> tuple[list[list[dict]], int]:
    embedded: list[list[dict]] = []
    rotation = 0
    with Image.open(BytesIO(raster)) as source:
        if pdf is not None:
            try:
                embedded, rotation = _embedded_lines(pdf, page, source.size)
                if sum(len(word["text"]) for line in embedded for word in line) >= 120:
                    return embedded, rotation
            except (OSError, ValueError, KeyError, ET.ParseError, subprocess.SubprocessError,
                    PDFInfoNotInstalledError, PDFPageCountError, PDFPopplerTimeoutError):
                pass  # The same page raster can still be read locally.
        with ImageOps.exif_transpose(source) as image:
            image.thumbnail((2600, 2600))
            try:
                text, tsv = _tesseract_with_source(
                    image, "--psm 3", OcrBudget(deadline_seconds=8, tesseract_timeout_seconds=8),
                )
            except (OSError, RuntimeError, TimeoutError):
                if embedded:
                    return embedded, rotation
                raise
            words = words_from_tsv(tsv, text, page_size=image.size)

    # A digital header or signature can be the only text over a scanned body.
    # Keep exact native text when OCR adds little or nothing to the page.
    if embedded and len(words) < sum(map(len, embedded)) + 3:
        return embedded, rotation
    normalized = _clean(text)
    lines: list[list[dict]] = []
    end = 0
    for word in words[:MAX_PAGE_WORDS]:
        value = normalized[word.start:word.end]
        if len(value) > MAX_WORD_LENGTH:
            continue
        if not lines or re.search(r"[\r\n\f]", normalized[end:word.start]):
            lines.append([])
        box = word.as_dict()
        del box["page"]
        lines[-1].append({"text": value, **box})
        end = word.end
    return lines, 0
