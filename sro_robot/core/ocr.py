"""Bounded local document reading with one primary and selective recovery OCR.

Useful PDF text bypasses OCR. Alternative readings are requested only for an
observable defect and remain distinct evidence for the existing parsers.
"""

from __future__ import annotations

import os
import re
import logging
import subprocess
import time
from dataclasses import dataclass, field
from contextlib import closing, contextmanager, nullcontext
from math import ceil, cos, radians, sin, sqrt
from pathlib import Path
from statistics import median

import pytesseract
from PIL import Image, ImageChops, ImageFilter, ImageOps
from pillow_heif import HeifImagePlugin as _HeifImagePlugin  # register Pillow's HEIF decoder
from pdf2image import convert_from_path, pdfinfo_from_path
from pdf2image.exceptions import (
    PDFInfoNotInstalledError,
    PDFPageCountError,
    PDFPopplerTimeoutError,
)

from .source_locations import SourceLocationCollector, words_from_tsv

# Tesseract's OpenMP pool is slower than a single thread for these small local
# OCR jobs and multiplies contention across concurrent worker processes. Set
# the process-wide default inherited by Tesseract children, preserving overrides.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

# PSM 3 is primary; other segmentation modes are problem-driven recovery.
PRIMARY_PSM = 3
LOW_RESOLUTION_SCAN_PPI = 150
HEIC_OCR_MAX_SIDE = 3400
OFFICE_PHOTO_FORMATS = {
    ".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".heic": "HEIF", ".bmp": "BMP", ".webp": "WEBP",
}
IMAGE_SUFFIXES = {*OFFICE_PHOTO_FORMATS, ".tif", ".tiff"}

# The defaults are tied to the current worker envelope, not to legal document
# semantics: a four-page synthetic 300-DPI scan took 17.1s locally, so 80 pages
# reserve roughly 43% of the 600s RQ timeout for variance, extraction and commit.
DEFAULT_MAX_PDF_PAGES = 80
DEFAULT_OCR_DEADLINE_SECONDS = 540
DEFAULT_PDFINFO_TIMEOUT_SECONDS = 20
DEFAULT_PDFTEXT_TIMEOUT_SECONDS = 60
DEFAULT_TESSERACT_TIMEOUT_SECONDS = 45
DEFAULT_MAX_IMAGE_PIXELS = 12_000_000
# Native phone photographs may exceed the OCR target by a small sensor-size
# rounding margin (for example 4032x3024). Keep that bounded excess and resize
# proportionally; larger images retain the existing fail-closed pixel limit.
HEIC_RESIZE_ALLOWANCE_PIXELS = 1_000_000
DEFAULT_MAX_TIFF_FRAMES = 80
MAX_CONFIGURED_TIFF_FRAMES = 1_000
PDF_RASTER_BATCH_SIZE = 2
logger = logging.getLogger(__name__)


class PdfPageLimitExceeded(RuntimeError):
    """A PDF exceeds the configured per-document OCR admission bound."""

    def __init__(self, pages: int, maximum: int) -> None:
        super().__init__(f"PDF has {pages} pages; configured maximum is {maximum}")
        self.pages = pages
        self.maximum = maximum

    @property
    def employee_message(self) -> str:
        return (
            f"В PDF {self.pages} стр., текущий предел распознавания — "
            f"{self.maximum}. Разделите документ или попросите администратора "
            "изменить OCR_MAX_PDF_PAGES. Исходный файл сохранён."
        )


class PdfPagePixelLimitExceeded(RuntimeError):
    """A PDF page would exceed the configured raster-memory admission bound."""

    def __init__(self, page: int, pixels: int, maximum: int) -> None:
        super().__init__(f"PDF page {page} raster has {pixels} pixels; configured maximum is {maximum}")
        self.page = page
        self.pixels = pixels
        self.maximum = maximum

    @property
    def employee_message(self) -> str:
        return (
            f"В странице PDF {self.page} после подготовки будет {self.pixels:,} пикс., "
            f"предел — {self.maximum:,}. Уменьшите страницу или попросите "
            "администратора изменить OCR_MAX_IMAGE_PIXELS. Исходный файл сохранён."
        ).replace(",", " ")


class PdfPageSizeUnavailable(RuntimeError):
    """Page dimensions could not be established before a PDF raster pass."""

    def __init__(self, page: int) -> None:
        super().__init__(f"PDF page {page} size is unavailable")
        self.page = page

    @property
    def employee_message(self) -> str:
        return (
            f"Не удалось безопасно определить размер страницы PDF {self.page}. "
            "Проверьте файл или сохраните его заново; исходный документ сохранён."
        )


class ImagePixelLimitExceeded(RuntimeError):
    """A raster image exceeds the configured per-image memory admission bound."""

    def __init__(self, pixels: int, maximum: int) -> None:
        super().__init__(f"Image has {pixels} pixels; configured maximum is {maximum}")
        self.pixels = pixels
        self.maximum = maximum

    @property
    def employee_message(self) -> str:
        return (
            f"В изображении {self.pixels:,} пикс., предел — {self.maximum:,}. "
            "Уменьшите разрешение или попросите администратора изменить "
            "OCR_MAX_IMAGE_PIXELS. Исходный файл сохранён."
        ).replace(",", " ")


class ImageDecompressionLimitExceeded(RuntimeError):
    """Pillow's hard decompression-bomb guard rejected the image header."""

    employee_message = (
        "Разрешение изображения превышает предел безопасного чтения. "
        "Уменьшите разрешение или сохраните страницы в PDF; исходный файл сохранён."
    )


class UnsupportedMultiFrameImage(RuntimeError):
    """A multi-frame raster must be split or supplied as a bounded PDF."""

    employee_message = (
        "Многостраничное изображение пока не поддерживается. Сохраните его "
        "страницы в PDF или загрузите отдельными изображениями. Исходный файл сохранён."
    )


class TiffFrameLimitExceeded(RuntimeError):
    """A TIFF contains more frames than the configured OCR admission bound."""

    def __init__(self, frames: int, maximum: int) -> None:
        super().__init__(f"TIFF has at least {frames} frames; configured maximum is {maximum}")
        self.frames = frames
        self.maximum = maximum

    @property
    def employee_message(self) -> str:
        return (
            f"В TIFF не менее {self.frames} страниц, текущий предел распознавания — "
            f"{self.maximum}. Разделите документ или попросите администратора "
            "изменить OCR_MAX_TIFF_FRAMES. Исходный файл сохранён."
        )


class TiffPagePixelLimitExceeded(RuntimeError):
    """A TIFF frame exceeds the configured per-page raster memory bound."""

    def __init__(self, page: int, pixels: int, maximum: int) -> None:
        super().__init__(f"TIFF page {page} has {pixels} pixels; configured maximum is {maximum}")
        self.page = page
        self.pixels = pixels
        self.maximum = maximum

    @property
    def employee_message(self) -> str:
        return (
            f"В странице документа {self.page} TIFF {self.pixels:,} пикс., "
            f"предел — {self.maximum:,}. Уменьшите страницу или попросите "
            "администратора изменить OCR_MAX_IMAGE_PIXELS. Исходный файл сохранён."
        ).replace(",", " ")


class TiffPageOcrFailed(RuntimeError):
    """Every Tesseract attempt failed for one TIFF page."""

    def __init__(self, page: int) -> None:
        super().__init__(f"Tesseract failed for every OCR mode on TIFF page {page}")
        self.page = page

    @property
    def employee_message(self) -> str:
        return (
            f"Не удалось распознать страницу документа {self.page} TIFF. "
            "Проверьте страницу и повторите обработку; исходный файл сохранён."
        )


class OcrProcessingTimeout(TimeoutError):
    """A bounded local PDF/OCR subprocess or total OCR budget expired."""

    def __init__(self, stage: str) -> None:
        super().__init__(f"OCR time limit exceeded during {stage}")
        self.stage = stage

    @property
    def employee_message(self) -> str:
        stages = {
            "PDF metadata": "чтении свойств PDF",
            "PDF text extraction": "извлечении текстового слоя PDF",
            "page rasterization": "подготовке изображений страниц",
            "TIFF frame decoding": "чтении страницы TIFF",
            "Tesseract OCR": "распознавании страницы",
            "overall OCR": "обработке документа",
        }
        return f"Превышено ограничение времени при {stages.get(self.stage, 'обработке документа')}. Исходный файл сохранён; проверьте его и повторите обработку."


@dataclass
class OcrBudget:
    deadline_seconds: int = DEFAULT_OCR_DEADLINE_SECONDS
    pdfinfo_timeout_seconds: int = DEFAULT_PDFINFO_TIMEOUT_SECONDS
    pdftext_timeout_seconds: int = DEFAULT_PDFTEXT_TIMEOUT_SECONDS
    tesseract_timeout_seconds: int = DEFAULT_TESSERACT_TIMEOUT_SECONDS
    allow_native_tesseract: bool = False
    ocr_pages: set[int] = field(default_factory=set, init=False)
    text_layer_pages: set[int] = field(default_factory=set, init=False)
    recovery_reasons: list[str] = field(default_factory=list, init=False)
    photo_turn: int = field(default=0, init=False)
    photo_records: list[dict] | None = field(default=None, repr=False)
    photo_locations: SourceLocationCollector | None = field(default=None, init=False, repr=False)
    _native_tesseract_ready: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._deadline = time.monotonic() + self.deadline_seconds

    def timeout(self, maximum: int, stage: str) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise OcrProcessingTimeout("overall OCR")
        return min(float(maximum), remaining)


def _prepare_tesseract(budget: OcrBudget) -> None:
    """Validate a worker's optional CLI once, only if recognition is needed."""
    if (not getattr(budget, "allow_native_tesseract", False)
            or getattr(budget, "_native_tesseract_ready", False)):
        return
    budget.timeout(1, "native preflight")
    from .native_tesseract import configure_native_tesseract

    configure_native_tesseract()
    budget.timeout(1, "native preflight")
    budget._native_tesseract_ready = True


def preprocess(image: Image.Image, scale: int = 2) -> Image.Image:
    """Серый, увеличенный и подрезанный по контрасту кадр читается точнее."""
    g = ImageOps.grayscale(image)
    if scale != 1:
        g = g.resize((g.width * scale, g.height * scale), Image.LANCZOS)
    # Default autocontrast has no clipping/mask and depends only on extrema.
    # Avoid its full histogram and skip the identity lookup on grayscale pages.
    extrema = g.getextrema()
    if extrema is not None:
        low, high = extrema
        if low < high and (low > 0 or high < 255):
            contrast_scale = 255.0 / (high - low)
            offset = -low * contrast_scale
            g = g.point([max(0, min(255, int(value * contrast_scale + offset))) for value in range(256)])
    return g.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))


def _photo_rotation(image: Image.Image, budget: OcrBudget | None) -> int:
    """Return a confident clockwise correction when photo EXIF is insufficient."""
    if min(image.size) < 1600:
        return 0
    budget = budget or OcrBudget()
    _prepare_tesseract(budget)
    try:
        osd = pytesseract.image_to_osd(
            image, config="--psm 0", timeout=budget.timeout(8, "photo orientation"),
        )
    except (pytesseract.TesseractError, RuntimeError):
        return 0
    rotation = re.search(r"(?m)^Rotate:\s*(0|90|180|270)\s*$", osd)
    confidence = re.search(r"(?m)^Orientation confidence:\s*([\d.]+)\s*$", osd)
    if rotation is None or confidence is None or float(confidence.group(1)) < 15:
        return 0
    return int(rotation.group(1))


def _photo_deskew_angle(image: Image.Image) -> int:
    """Estimate in-plane correction from aligned dark strokes on a bounded thumbnail."""
    if min(image.size) < 256:
        return 0
    # Resize before converting/blur so even the analysis never allocates a
    # second full-page pixel buffer.
    factor = min(1, 448 / max(image.size))
    size = tuple(max(1, round(edge * factor)) for edge in image.size)
    if min(size) < 100:
        return 0
    with closing(image.resize(size, Image.Resampling.LANCZOS)) as small:
        with closing(ImageOps.grayscale(small)) as gray, closing(gray.filter(ImageFilter.BoxBlur(5))) as background:
            with closing(ImageChops.subtract(background, gray)) as contrast:
                border = round(min(size) * .07)
                with closing(contrast.crop((border, border, size[0] - border, size[1] - border))) as interior:
                    mask = interior.point([255 if value >= 24 else 0 for value in range(256)])

    with closing(mask):
        ink = mask.histogram()[255]
        if not 250 <= ink <= mask.width * mask.height * .20:
            return 0

        def row_counts(angle: int) -> list[int]:
            with closing(mask.rotate(angle, expand=True)) as rotated:
                pixels = rotated.tobytes()
                width = rotated.width
            return [pixels.count(b"\xff", start, start + width) for start in range(0, len(pixels), width)]

        def score(angle: int) -> int:
            rows = row_counts(angle)
            return sum((a - b) ** 2 for a, b in zip(rows, rows[1:]))

        scores = {angle: score(angle) for angle in range(-75, 76, 3)}
        coarse = max(scores, key=scores.__getitem__)
        for angle in range(max(-75, coarse - 2), min(75, coarse + 2) + 1):
            if angle not in scores:
                scores[angle] = score(angle)
        best = max(scores, key=scores.__getitem__)
        remote = [value for angle, value in scores.items() if abs(angle - best) >= 7]
        if (abs(best) < 2 or scores[best] < scores[0] * 1.14
                or scores[best] < median(remote) * 1.35 or scores[best] < max(remote) * 1.05):
            return 0
        rows = row_counts(best)
        active = [index for index, count in enumerate(rows) if count >= 4]
        # One line, a dark edge, or a localized logo is not page orientation.
        return best if len(active) >= 12 and active[-1] - active[0] >= len(rows) * .23 else 0


def _deskew_photo(image: Image.Image, angle: int) -> Image.Image:
    """Rotate a copy without clipping and cap expanded area at the input area."""
    w, h = image.size
    sine, cosine = abs(sin(radians(angle))), abs(cos(radians(angle)))
    width, height = w * cosine + h * sine + 2, w * sine + h * cosine + 2
    factor = min(1, sqrt((w * h) / (width * height)))
    if factor < 1:
        with closing(image.resize((max(1, int(w * factor)), max(1, int(h * factor))),
                                  Image.Resampling.LANCZOS)) as bounded:
            return bounded.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)
    return image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)


def pdf_text_layer(path: Path, budget: OcrBudget | None = None) -> str:
    """У PDF из «Мой арбитр» есть текстовый слой — OCR тогда не нужен."""
    budget = budget or OcrBudget()
    try:
        res = subprocess.run(
            ["pdftotext", "-layout", str(path), "-"],
            capture_output=True,
            text=True,
            timeout=budget.timeout(
                budget.pdftext_timeout_seconds,
                "PDF text extraction",
            ),
        )
    except (subprocess.TimeoutExpired, PDFPopplerTimeoutError):
        raise OcrProcessingTimeout("PDF text extraction") from None
    except OSError:
        return ""
    return res.stdout if res.returncode == 0 else ""


def load_pages(
    path: Path, dpi: int = 300, *, max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS
) -> list[Image.Image]:
    if path.suffix.lower() == ".pdf":
        return convert_from_path(str(path), dpi=dpi)
    if path.suffix.lower() in IMAGE_SUFFIXES:
        try:
            with Image.open(path) as source:
                if path.suffix.lower() == ".heic":
                    return [decode_heic_page(source, max_image_pixels=max_image_pixels)]
                frame_count = getattr(source, "n_frames", 1)
                if frame_count > 1:
                    raise UnsupportedMultiFrameImage(f"Image contains {frame_count} frames")
                # Orientation changes shape but not pixel count; enforce the
                # memory bound before Pillow creates a transformed copy.
                pixels = source.width * source.height
                if pixels > max_image_pixels:
                    raise ImagePixelLimitExceeded(pixels, max_image_pixels)
                expected = OFFICE_PHOTO_FORMATS.get(path.suffix.lower())
                if expected and source.format != expected:
                    raise ValueError("Photograph does not match its format")
                oriented = ImageOps.exif_transpose(source)
                return [oriented]
        except Image.DecompressionBombError:
            raise ImageDecompressionLimitExceeded(
                "Image dimensions exceed Pillow's hard safety limit"
            ) from None
    raise ValueError(f"Неподдерживаемый формат файла: {path.suffix}")


def decode_heic_page(source: Image.Image, *, max_image_pixels: int) -> Image.Image:
    """Decode one HEIC primary image, apply its orientation, and bound OCR pixels.

    pillow-heif retains the stripped EXIF/XMP orientation as
    ``original_orientation`` but does not expose it through Pillow's EXIF
    object. ISO-BMFF rotation/mirroring properties are already applied by
    libheif; apply EXIF orientation only when the header has no such transform.
    OCR boxes and browser preview therefore share one oriented pixel frame.
    """
    if source.format != "HEIF":
        raise OSError("HEIC filename does not contain a HEIF image")
    if getattr(source, "n_frames", 1) > 1:
        raise UnsupportedMultiFrameImage("HEIC contains multiple images")
    source_pixels = source.width * source.height
    if source_pixels > max_image_pixels + HEIC_RESIZE_ALLOWANCE_PIXELS:
        raise ImagePixelLimitExceeded(source_pixels, max_image_pixels)

    orientation = source.info.get("original_orientation")
    # libheif has already applied ISO-BMFF irot/imir properties to the pixels
    # it gives Pillow. pillow-heif records EXIF separately as
    # ``original_orientation``, so blindly applying that tag would rotate real
    # iPhone images twice. Its pinned Pillow adapter exposes the native
    # transformation tuple on the current HEIF frame.
    heif_file = getattr(source, "_heif_file", None)
    frame = None
    if heif_file is not None:
        try:
            frame = heif_file[source.tell()]
        except (IndexError, TypeError, ValueError):
            frame = None
    native = getattr(frame, "_c_image", None)
    transformations = getattr(native, "transformations", None)
    if transformations is None and orientation in range(2, 9):
        raise OSError("HEIC header orientation could not be verified")
    header_orientation_applied = False
    for transformation in transformations or ():
        if not transformation:
            continue
        kind, *values = transformation
        if kind == "irot" and values and values[0] not in (None, 0):
            header_orientation_applied = True
            break
        if kind == "imir":
            header_orientation_applied = True
            break
    transpose = {
        2: Image.Transpose.FLIP_LEFT_RIGHT,
        3: Image.Transpose.ROTATE_180,
        4: Image.Transpose.FLIP_TOP_BOTTOM,
        5: Image.Transpose.TRANSPOSE,
        6: Image.Transpose.ROTATE_270,
        7: Image.Transpose.TRANSVERSE,
        8: Image.Transpose.ROTATE_90,
    }
    if header_orientation_applied:
        oriented = source.copy()
    else:
        oriented = source.transpose(transpose[orientation]) if orientation in transpose else source.copy()
    oriented_pixels = oriented.width * oriented.height
    if oriented_pixels > max_image_pixels:
        scale = (max_image_pixels / oriented_pixels) ** 0.5
        width = max(1, int(oriented.width * scale))
        height = max(1, int(oriented.height * scale))
        while width * height > max_image_pixels:
            if width >= height:
                width -= 1
            else:
                height -= 1
        resized = oriented.resize((width, height), Image.Resampling.LANCZOS)
        oriented.close()
        return resized
    return oriented


def _iter_tiff_pages(
    path: Path,
    *,
    max_frames: int,
    max_image_pixels: int,
    budget: OcrBudget,
):
    """Yield one oriented TIFF page at a time after checking its header bounds."""
    if max_frames < 1:
        raise ValueError("Maximum TIFF frame count must be positive")
    if max_image_pixels < 1:
        raise ValueError("Maximum image pixel count must be positive")
    try:
        source_context = Image.open(path)
    except Image.DecompressionBombError:
        raise ImageDecompressionLimitExceeded(
            "TIFF dimensions exceed Pillow's hard safety limit"
        ) from None

    with source_context as source:
        if source.format != "TIFF":
            raise RuntimeError("TIFF file format could not be verified")
        for frame_index in range(max_frames + 1):
            budget.timeout(1, "TIFF frame decoding")
            try:
                source.seek(frame_index)
            except EOFError:
                return
            if frame_index >= max_frames:
                raise TiffFrameLimitExceeded(frame_index + 1, max_frames)
            width, height = source.size
            pixels = width * height
            if pixels > max_image_pixels:
                raise TiffPagePixelLimitExceeded(frame_index + 1, pixels, max_image_pixels)
            try:
                oriented = ImageOps.exif_transpose(source)
            except Image.DecompressionBombError:
                raise ImageDecompressionLimitExceeded(
                    "TIFF dimensions exceed Pillow's hard safety limit"
                ) from None
            try:
                yield frame_index + 1, oriented
            finally:
                oriented.close()


def _load_pdf_pages(
    path: Path,
    first_page: int,
    last_page: int,
    dpi: int,
    budget: OcrBudget | None = None,
) -> list[Image.Image]:
    """Rasterize a bounded 1-based page range to cap per-worker image memory."""
    budget = budget or OcrBudget()
    try:
        return convert_from_path(
            str(path), dpi=dpi, first_page=first_page, last_page=last_page,
            timeout=budget.timeout(
                budget.pdfinfo_timeout_seconds,
                "page rasterization",
            ),
        )
    except PDFPopplerTimeoutError:
        raise OcrProcessingTimeout("page rasterization") from None


def _recovery_choice(text: str, decider=None) -> tuple[int, bool, str] | None:
    if len(text.strip()) < 32:
        return (11, False, "sparse_or_empty_text")
    return decider([text]) if decider is not None else None


def _recognize_pages(
    path: Path, pages: list[Image.Image], budget: OcrBudget | None = None,
    source_location_collector=None, *, photo: bool = False,
    original_pages: list[Image.Image] | None = None, recovery_decider=None, allow_empty=False,
) -> list[str]:
    """One primary and a selective secondary, with a narrow photo-detail fallback.

    No copied primary text is introduced as an independent corroborating vote.
    Original detail is read only for an identified damaged identifier/apartment.
    TIFF keeps both per-page slots, including empty text, until page assembly.
    """
    budget = budget or OcrBudget()
    prepared = []
    outputs = []
    secondary = []
    original_detail = []
    rotations = []
    successes = 0
    timeouts = 0
    try:
        for index, page in enumerate(pages):
            scale = 1 if photo and min(page.size) >= 2000 else 2
            processed = preprocess(page, scale=scale)
            prepared.append(processed)
            def run(image, psm, *, boxes=True):
                nonlocal successes, timeouts
                try:
                    if source_location_collector is not None and boxes:
                        result = _tesseract_with_source(image, f"--psm {psm}", budget)
                    else:
                        result = _tesseract(image, f"--psm {psm}", budget), ""
                    successes += 1
                    if budget.photo_records is not None:
                        budget.photo_records.append({"config": f"--psm {psm}", "text": result[0]})
                    return result
                except pytesseract.TesseractError:
                    return "", ""
                except OcrProcessingTimeout as exc:
                    if exc.stage != "Tesseract OCR":
                        raise
                    timeouts += 1
                    return "", ""
            text, tsv = run(processed, PRIMARY_PSM)
            outputs.append((text, tsv, processed.size))
            choice = _recovery_choice(text, recovery_decider)
            recovery_text, recovery_tsv, recovery_size = "", "", processed.size
            # A confident right-angle correction on sparse OCR comes first.
            # Otherwise a sideways page's vertical strokes can masquerade as a
            # small tilt and consume the only retry.
            rotation = (_photo_rotation(page, budget)
                        if photo and choice and choice[2] == "sparse_or_empty_text" else 0)
            context = closing(processed.rotate(-rotation, expand=True)) if rotation else nullcontext(processed)
            with context as oriented:
                use_original = choice is not None and choice[1]
                tilt = _photo_deskew_angle(oriented if rotation else page) if photo else 0
                if tilt:
                    budget.timeout(1, "photo deskew")
                    budget.recovery_reasons.append("photo_skew")
                    # An unread identifier/apartment must not suppress a clear
                    # geometric defect. Combine both repairs in the one alternate:
                    # retain original detail and its requested segmentation mode.
                    detail = (original_pages or pages)[index] if use_original else oriented
                    psm = choice[0] if use_original else PRIMARY_PSM
                    with closing(_deskew_photo(detail, tilt)) as corrected:
                        # These boxes cannot be mapped to the unchanged preview.
                        recovery_text, recovery_tsv = run(corrected, psm, boxes=False)
                        recovery_size = corrected.size
                    if use_original and len(pages) == 1 and len(recovery_text.strip()) >= 32:
                        from .extract import _case_candidate_locations

                        # Resampling can erase a district glyph even when the
                        # corrected body is useful. Keep that evidence and spend
                        # one bounded original-detail read only if neither frame
                        # contains any supported full case number.
                        if (not _case_candidate_locations(text)
                                and not _case_candidate_locations(recovery_text)):
                            try:
                                if budget.timeout(2, "photo original detail") >= 2:
                                    budget.recovery_reasons.append("photo_original_detail_case_missing")
                                    detail_text, detail_tsv = run(detail, psm)
                                    if _case_candidate_locations(detail_text):
                                        original_detail.append((detail_text, detail_tsv, detail.size))
                            except OcrProcessingTimeout:
                                # Two completed views remain useful when this optional read expires.
                                pass
                    rotation = 0
                elif choice is not None:
                    psm, _, reason = choice
                    budget.recovery_reasons.append(reason)
                    image = (original_pages or pages)[index] if use_original else oriented
                    recovery_text, recovery_tsv = run(image, PRIMARY_PSM if rotation else psm)
                    recovery_size = image.size
            secondary.append((recovery_text, recovery_tsv, recovery_size))
            rotations.append(rotation)
        variants = []
        readings = [(outputs, [0] * len(pages)), (secondary, rotations)]
        if original_detail:
            readings.append((original_detail, [0]))
        for page_outputs, angles in readings:
            text = "\n\f\n".join(output[0] for output in page_outputs).strip()
            if not text:
                if allow_empty:
                    variants.append("")
                continue
            if source_location_collector is not None:
                # A photograph is one page. Multi-page raster source alignment
                # retains its existing page/line limitation rather than faking boxes.
                if len(pages) == 1:
                    source_location_collector.record_variant(len(variants), page_outputs, rotations=angles)
            variants.append(text)
        if not any(variant.strip() for variant in variants):
            if allow_empty and successes:
                return ["", ""]
            if timeouts:
                raise OcrProcessingTimeout("Tesseract OCR")
            raise RuntimeError("No usable OCR text")
        return variants
    finally:
        for image in prepared:
            # Test doubles may return the original; caller owns that image.
            if all(image is not page for page in pages):
                image.close()


@contextmanager
def _temporary_ocr_encoder(image: Image.Image):
    """Use lossless scratch encoding without changing caller pixels/options."""
    previous = getattr(image, "encoderinfo", None)
    previous_format = image.format
    bitmap = (
        image.mode in ("L", "RGB") and previous_format in (None, "PNG")
        and not previous and image.info.get("transparency") is None
    )
    if bitmap:
        # BMP otherwise defaults to 96 DPI. Match the no-DPI scratch PNG;
        # explicit encoder metadata, alpha and palette modes stay on PNG.
        image.format = "BMP"
        image.encoderinfo = {"dpi": (0, 0)}
    elif previous_format in (None, "PNG"):
        image.encoderinfo = {**(previous or {}), "compress_level": 0}
    else:
        yield
        return
    try:
        yield
    finally:
        if bitmap:
            image.format = previous_format
        if previous is None:
            del image.encoderinfo
        else:
            image.encoderinfo = previous


def _tesseract_with_source(image: Image.Image, config: str, budget: OcrBudget | None) -> tuple[str, str]:
    """Return text and word TSV from one Tesseract invocation."""
    budget = budget or OcrBudget()
    _prepare_tesseract(budget)
    try:
        with _temporary_ocr_encoder(image), pytesseract.pytesseract.save(image) as (temp_name, input_filename):
            pytesseract.pytesseract.run_tesseract(
                input_filename, temp_name, "txt tsv", "rus",
                config=f"{config} -c tessedit_create_tsv=1",
                timeout=budget.timeout(budget.tesseract_timeout_seconds, "Tesseract OCR"),
            )
            text = pytesseract.pytesseract._read_output(f"{temp_name}.txt", False)
            try:
                tsv = pytesseract.pytesseract._read_output(f"{temp_name}.tsv", False)
            except (OSError, UnicodeError):
                tsv = ""
            return text, tsv
    except RuntimeError as exc:
        if "timeout" in str(exc).lower():
            raise OcrProcessingTimeout("Tesseract OCR") from None
        raise


def _recognize_tiff_page_variants(
    page: Image.Image, budget: OcrBudget, *, page_number: int, recovery_decider=None,
) -> list[str]:
    try:
        return _recognize_pages(Path("page.tiff"), [page], budget,
                                recovery_decider=recovery_decider, allow_empty=True)
    except OcrProcessingTimeout:
        raise
    except RuntimeError as exc:
        raise TiffPageOcrFailed(page_number) from exc


def _recognize_tiff(
    path: Path,
    *,
    max_tiff_frames: int,
    max_image_pixels: int,
    budget: OcrBudget, recovery_decider=None,
) -> list[str]:
    """Recognize every TIFF page sequentially into complete document variants."""
    variant_pages: list[list[str]] = [[], []]
    page_count = 0
    pages = _iter_tiff_pages(
        path,
        max_frames=max_tiff_frames,
        max_image_pixels=max_image_pixels,
        budget=budget,
    )
    try:
        for page_number, page in pages:
            page_count += 1
            try:
                recognized = _recognize_tiff_page_variants(
                    page, budget, page_number=page_number, recovery_decider=recovery_decider,
                )
            finally:
                page.close()
            budget.ocr_pages.add(page_number)
            for variant_index, document_variant in enumerate(variant_pages):
                document_variant.append(recognized[variant_index] if variant_index < len(recognized) else "")
    finally:
        pages.close()
    if page_count == 0:
        raise RuntimeError("TIFF contains no readable pages")

    variants = [
        "\n\f\n".join(page_texts)
        for page_texts in variant_pages
        if any(page_text.strip() for page_text in page_texts)
    ]
    if not variants:
        raise RuntimeError(f"Не удалось распознать текст в {path}")
    return variants


def read_appointment_photo_caption(path: Path, budget: OcrBudget, max_image_pixels: int) -> list[str]:
    """Read the upper part of the same photo within the existing OCR budget."""
    return _read_photo_caption(path, budget, max_image_pixels, inset=False)


def read_person_biography_caption(path: Path, budget: OcrBudget, max_image_pixels: int) -> list[str]:
    """Re-read biography lines without outer margin text joining wrapped fields."""
    try:
        return _read_photo_caption(path, budget, max_image_pixels, inset=True)
    except OSError:
        # An optional reread cannot discard the already captured full photo.
        return []


def _read_photo_caption(path: Path, budget: OcrBudget, max_image_pixels: int, *, inset: bool) -> list[str]:
    try:
        budget.timeout(1, "photo caption rescan")
        image = oriented_photo_page(path, budget, max_image_pixels)
    except (OcrProcessingTimeout, pytesseract.TesseractError):
        return []
    with closing(image):
        if inset:
            if max(image.size) <= HEIC_OCR_MAX_SIDE:
                return _caption_layouts(image, budget, left=image.width // 10, layouts=(4, 6))
            fit = (HEIC_OCR_MAX_SIDE, HEIC_OCR_MAX_SIDE)
            with closing(ImageOps.contain(image, fit, Image.Resampling.LANCZOS)) as scaled:
                return _caption_layouts(scaled, budget, left=scaled.width // 10, layouts=(4, 6))
        return _caption_layouts(image, budget, left=0, layouts=(6, 11))


def read_photo_crop(image, psm, budget, frame, *, strip=True):
    """Keep the text and TSV from one call in the same oriented photo frame."""
    config = f"--psm {psm}"
    if budget.photo_locations is None or frame is None:
        text = _tesseract(image, config, budget)
        return text.strip() if strip else text
    raw, tsv = _tesseract_with_source(image, config, budget)
    reading = raw.strip() if strip else raw
    words = words_from_tsv(tsv, reading, page_size=image.size)
    budget.photo_locations.record_photo_read(reading, words, frame)
    return reading


def _caption_layouts(image: Image.Image, budget: OcrBudget, *, left: int, layouts: tuple[int, int]) -> list[str]:
    readings = []
    with closing(image.crop((left, 0, image.width, max(1, image.height * 3 // 5)))) as top:
        with closing(top.convert("L")) as grayscale, closing(ImageOps.autocontrast(grayscale)) as caption:
            for psm in layouts:
                try:
                    budget.timeout(1, "photo caption rescan")
                    reading = read_photo_crop(caption, psm, budget,
                                              (left / image.width, 0, 1, top.height / image.height))
                except (OcrProcessingTimeout, pytesseract.TesseractError):
                    break
                if budget.photo_records is not None and layouts == (6, 11):
                    budget.photo_records.append({"config": f"--psm {psm}", "text": reading,
                                                "purpose": "appointment-caption", "crop": "top-three-fifths",
                                                "transform": "grayscale-autocontrast"})
                if reading:
                    readings.append(reading)
    return readings


def _tesseract(image: Image.Image, config: str, budget: OcrBudget | None) -> str:
    budget = budget or OcrBudget()
    _prepare_tesseract(budget)
    try:
        with _temporary_ocr_encoder(image):
            return pytesseract.image_to_string(
                image, lang="rus", config=config,
                timeout=budget.timeout(budget.tesseract_timeout_seconds, "Tesseract OCR"),
            )
    except RuntimeError as exc:
        if "timeout" in str(exc).lower():
            raise OcrProcessingTimeout("Tesseract OCR") from None
        raise



def _pdf_text_pages(text: str) -> list[str]:
    pages = text.split("\f")
    # pdftotext normally emits one form feed per page, including a trailing
    # separator. Drop only that sentinel: an empty preceding page is an image
    # page and must remain available for OCR.
    if text.endswith("\f") and len(pages) > 1:
        pages.pop()
    return pages or [text]


def _recognize_pdf_pages(
    path: Path, text_pages: list[str], dpi: int, budget: OcrBudget | None = None,
    recovery_decider=None, source_location_collector=None,
) -> list[str]:
    """Keep usable PDF text and OCR other pages in bounded raster batches."""
    # A short hidden layer often contains only stray glyphs from a scanned page.
    # Prefer a complete OCR rendering for that page, falling back to the text
    # layer only when a Tesseract mode returns no content.
    page_text = [page.strip() for page in text_pages]
    budget = budget or OcrBudget()
    budget.text_layer_pages.update(
        index + 1 for index, text in enumerate(page_text) if len(text) >= 120
    )
    scan_pages = [index for index, page in enumerate(page_text) if len(page) < 120]
    if not scan_pages:
        return ["\n\f\n".join(page_text)]

    by_mode: dict[int, list[str]] = {3: list(page_text), 6: ["" for _ in page_text]}
    geometry: dict[tuple[int, int], tuple[str, tuple[int, int]]] = {}

    def read(image, psm, mode, page_index):
        config = f"--psm {psm}"
        if source_location_collector is None:
            return _tesseract(image, config, budget).strip()
        text, tsv = _tesseract_with_source(image, config, budget)
        if text.strip() and tsv:
            geometry[mode, page_index] = tsv, image.size
        return text.strip()
    # Peak RSS measured about 574 MiB for a four-page synthetic scan at 300 DPI.
    # Two pages reduce retained raster memory while avoiding per-page Poppler runs.
    batch_size = PDF_RASTER_BATCH_SIZE
    batch_start = 0
    while batch_start < len(scan_pages):
        batch = [scan_pages[batch_start]]
        while (
            batch_start + len(batch) < len(scan_pages)
            and len(batch) < batch_size
            and scan_pages[batch_start + len(batch)] == batch[-1] + 1
        ):
            batch.append(scan_pages[batch_start + len(batch)])
        images = _load_pdf_pages(path, batch[0] + 1, batch[-1] + 1, dpi, budget)
        if len(images) != len(batch):
            raise RuntimeError(f"Не удалось прочитать страницы {batch[0] + 1}–{batch[-1] + 1} в {path}")
        for index, image in zip(batch, images, strict=True):
            gray = ImageOps.autocontrast(ImageOps.grayscale(image))
            histogram = gray.histogram()
            # A genuinely blank separator page does not need Tesseract
            # calls. The threshold is tiny so faint text still reaches OCR.
            if sum(histogram[:245]) > 25:
                binary = gray.point(lambda pixel: 255 if pixel >= 215 else 0)
                budget.ocr_pages.add(index + 1)
                try:
                    recognized = read(binary, 3, 3, index)
                except pytesseract.TesseractError:
                    recognized = ""
                by_mode[3][index] = recognized or page_text[index]
                choice = _recovery_choice(recognized, recovery_decider)
                if choice is not None:
                    psm, original, reason = choice
                    budget.recovery_reasons.append(reason)
                    try:
                        by_mode[6][index] = read(image if original else binary, psm, 6, index)
                    except pytesseract.TesseractError:
                        by_mode[6][index] = ""
                    except OcrProcessingTimeout as exc:
                        if exc.stage != "Tesseract OCR":
                            raise
                        by_mode[6][index] = ""
            image.close()
        batch_start += len(batch)

    variants = []
    for mode, pages in by_mode.items():
        text = "\n\f\n".join(pages)
        if not text.strip():
            continue
        if source_location_collector is not None:
            source_location_collector.record_variant(len(variants), [
                (page, *geometry.get((mode, index), ("", (0, 0))))
                for index, page in enumerate(pages)
            ], pdf=True)
        variants.append(text)
    if variants:
        return variants
    # Preserve embedded text when the scanned pages yield no OCR output. The
    # parser will mark missing debtor evidence for employee review.
    embedded = "\n\f\n".join(page_text).strip()
    if embedded:
        return [embedded]
    raise RuntimeError(f"Не удалось распознать текст в {path}")


def _record_pdf_source_locations(
    path: Path, text: str, budget: OcrBudget, collector, *,
    page_rotations: dict[int, int], pages_to_add: set[int] | None = None,
) -> None:
    try:
        boxes = subprocess.run(
            ["pdftotext", "-bbox", str(path), "-"],
            capture_output=True, text=True,
            timeout=budget.timeout(budget.pdftext_timeout_seconds, "PDF source locations"),
        )
        if boxes.returncode == 0:
            collector.record_pdf_text(
                0, text, boxes.stdout, pages_to_add=pages_to_add, page_rotations=page_rotations,
            )
    except Exception as exc:
        logger.warning("Optional PDF source locations unavailable error_type=%s", type(exc).__name__)


def recognize(
    path: Path,
    dpi: int = 300,
    *,
    max_pdf_pages: int = DEFAULT_MAX_PDF_PAGES,
    max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
    max_tiff_frames: int = DEFAULT_MAX_TIFF_FRAMES,
    budget: OcrBudget | None = None,
    source_location_collector=None, recovery_decider=None,
) -> list[str]:
    """Return OCR variants, keeping text-layer PDFs and photo OCR local."""
    path = Path(path)
    budget = budget or OcrBudget()

    if path.suffix.lower() == ".pdf":
        page_rotations: dict[int, int] = {}
        page_count, page_sizes = _pdf_page_metadata(path, budget, max_pdf_pages, page_rotations=page_rotations)
        if page_count > max_pdf_pages:
            raise PdfPageLimitExceeded(page_count, max_pdf_pages)
        embedded = pdf_text_layer(path, budget)
        text_pages = _pdf_text_pages(embedded)
        # A failed/empty text extraction has no page separators. Ask Poppler
        # for the authoritative page count so an all-scan PDF is not truncated
        # to its first page by the fallback OCR path.
        if "\f" not in embedded and len(embedded.strip()) <= 400:
            if page_count > len(text_pages):
                text_pages.extend("" for _ in range(page_count - len(text_pages)))
        # Fast path for ordinary text PDFs. In multi-page files, a blank or
        # fragmentary page can be a scan even when the document has a long text
        # layer elsewhere, so recover those pages independently.
        if len(embedded.strip()) > 400 and all(len(page.strip()) >= 120 for page in text_pages):
            budget.text_layer_pages.update(range(1, len(text_pages) + 1))
            if source_location_collector is not None:
                _record_pdf_source_locations(
                    path, embedded, budget, source_location_collector, page_rotations=page_rotations,
                )
            return [embedded]
        scan_pages = [index for index, page in enumerate(text_pages) if len(page.strip()) < 120]
        if scan_pages:
            _check_pdf_page_pixel_limits(page_sizes, scan_pages, dpi, max_image_pixels)
        variants = _recognize_pdf_pages(
            path, text_pages, dpi, budget, recovery_decider=recovery_decider,
            source_location_collector=source_location_collector,
        )
        if page_count == 1:
            # A single page has no separator between pages. Preserve its known
            # boundary so literal first-page evidence can still be verified.
            variants = [variant if "\f" in variant else variant + "\f" for variant in variants]
        if source_location_collector is not None and len(text_pages) == page_count:
            native_pages = set(range(1, page_count + 1)) - {index + 1 for index in scan_pages}
            if native_pages:
                _record_pdf_source_locations(
                    path, variants[0], budget, source_location_collector,
                    page_rotations=page_rotations, pages_to_add=native_pages if scan_pages else None,
                )
        return variants

    if path.suffix.lower() in {".tif", ".tiff"}:
        return _recognize_tiff(
            path,
            max_tiff_frames=max_tiff_frames,
            max_image_pixels=max_image_pixels,
            budget=budget, recovery_decider=recovery_decider,
        )

    pages = load_pages(path, dpi=dpi, max_image_pixels=max_image_pixels)
    if budget.photo_records is not None:
        budget.photo_turn = _office_photo_turn(pages[0], budget)
        if budget.photo_turn:
            with pages[0] as original:
                pages = [original.rotate(-budget.photo_turn, expand=True)]
    ocr_pages = pages
    if path.suffix.lower() == ".heic":
        # The bounded 12-MP decoder retains detail for previews. The current
        # Tesseract pass is more stable on phone documents at this smaller
        # raster size; proportional scaling preserves normalized word boxes.
        ocr_pages = [
            page.resize(
                (max(1, round(page.width * HEIC_OCR_MAX_SIDE / max(page.size))),
                 max(1, round(page.height * HEIC_OCR_MAX_SIDE / max(page.size)))),
                Image.Resampling.LANCZOS,
            ) if max(page.size) > HEIC_OCR_MAX_SIDE else page
            for page in pages
        ]
    try:
        budget.ocr_pages.add(1)
        return _recognize_pages(
            path, ocr_pages, budget,
            source_location_collector=(source_location_collector
                                       if path.suffix.lower() in OFFICE_PHOTO_FORMATS
                                       else None),
            photo=True,
            original_pages=pages if ocr_pages is not pages else None,
            recovery_decider=recovery_decider,
        )
    finally:
        for original, resized in zip(pages, ocr_pages, strict=True):
            if resized is not original:
                resized.close()
            original.close()


def _pdf_page_metadata(
    path: Path, budget: OcrBudget, max_pages: int, *, page_rotations: dict[int, int] | None = None,
) -> tuple[int, list[tuple[float, float] | None]]:
    try:
        info = pdfinfo_from_path(
            str(path), timeout=budget.timeout(budget.pdfinfo_timeout_seconds, "PDF metadata"),
            first_page=1, last_page=max_pages,
        )
        count = int(info["Pages"])
    except (subprocess.TimeoutExpired, PDFPopplerTimeoutError):
        raise OcrProcessingTimeout("PDF metadata") from None
    except (PDFInfoNotInstalledError, PDFPageCountError):
        raise RuntimeError("Unable to read PDF page count") from None
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("PDF page count is unavailable") from exc
    if count < 1:
        raise RuntimeError("PDF page count is invalid")
    normalized_info = {re.sub(r"\s+", " ", key.strip()): value for key, value in info.items()}
    sizes: list[tuple[float, float] | None] = []
    for page in range(1, min(count, max_pages) + 1):
        if page_rotations is not None:
            raw_rotation = normalized_info.get(f"Page {page} rot", normalized_info.get("Page rot", 0) if page == 1 else 0)
            try:
                rotation = int(raw_rotation) % 360
                if rotation in (90, 180, 270):
                    page_rotations[page] = rotation
            except (TypeError, ValueError):
                pass
        raw_size = normalized_info.get(f"Page {page} size")
        if raw_size is None and page == 1:
            raw_size = normalized_info.get("Page size")
        match = re.match(r"\s*([\d.]+)\s+x\s+([\d.]+)\s+pts\b", str(raw_size or ""))
        if match is None:
            sizes.append(None)
            continue
        try:
            width, height = float(match.group(1)), float(match.group(2))
        except ValueError:
            sizes.append(None)
            continue
        sizes.append((width, height) if width > 0 and height > 0 else None)
    return count, sizes


def _pdf_page_count(path: Path, budget: OcrBudget) -> int:
    return _pdf_page_metadata(path, budget, DEFAULT_MAX_PDF_PAGES)[0]


def _check_pdf_page_pixel_limits(
    page_sizes: list[tuple[float, float] | None],
    page_indices: list[int],
    dpi: int,
    max_image_pixels: int,
) -> None:
    for index in page_indices:
        if index >= len(page_sizes) or page_sizes[index] is None:
            raise PdfPageSizeUnavailable(index + 1)
        width_points, height_points = page_sizes[index]
        pixels = ceil(width_points * dpi / 72) * ceil(height_points * dpi / 72)
        if pixels > max_image_pixels:
            raise PdfPagePixelLimitExceeded(index + 1, pixels, max_image_pixels)


def _first_page_has_low_resolution_image(path: Path, budget: OcrBudget) -> bool:
    """Use Poppler's embedded-image geometry to gate a page-one date cross-check."""
    try:
        result = subprocess.run(
            ["pdfimages", "-list", "-f", "1", "-l", "1", str(path)],
            capture_output=True,
            text=True,
            timeout=budget.timeout(budget.pdfinfo_timeout_seconds, "PDF image metadata"),
        )
    except (OcrProcessingTimeout, subprocess.TimeoutExpired, OSError):
        return False
    if result.returncode != 0:
        return False
    for line in result.stdout.splitlines():
        columns = line.split()
        if len(columns) < 14 or columns[0] != "1" or columns[2] != "image":
            continue
        try:
            x_ppi, y_ppi = float(columns[12]), float(columns[13])
        except ValueError:
            continue
        if 0 < x_ppi <= LOW_RESOLUTION_SCAN_PPI and 0 < y_ppi <= LOW_RESOLUTION_SCAN_PPI:
            return True
    return False


def recover_low_resolution_header(
    path: Path,
    *,
    budget: OcrBudget | None = None,
    max_pdf_pages: int = DEFAULT_MAX_PDF_PAGES,
    max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
) -> list[str]:
    """Return first-page 200-DPI OCR only for scans with a low embedded PPI."""
    path = Path(path)
    if path.suffix.lower() != ".pdf":
        return []
    budget = budget or OcrBudget()
    if not _first_page_has_low_resolution_image(path, budget):
        return []
    page_count, page_sizes = _pdf_page_metadata(path, budget, max_pdf_pages)
    if page_count > max_pdf_pages:
        raise PdfPageLimitExceeded(page_count, max_pdf_pages)
    if page_count < 1:
        return []
    _check_pdf_page_pixel_limits(page_sizes, [0], 200, max_image_pixels)
    images = _load_pdf_pages(path, 1, 1, 200, budget)
    if not images:
        return []
    image = images[0]
    gray = ImageOps.autocontrast(ImageOps.grayscale(image))
    binary = gray.point(lambda pixel: 255 if pixel >= 215 else 0)
    variants: list[str] = []
    try:
        for psm in (3, 4, 6, 11):
            try:
                text = _tesseract(binary, f"--psm {psm}", budget).strip()
            except pytesseract.TesseractError:
                text = ""
            if text:
                variants.append(text)
    finally:
        binary.close()
        gray.close()
        image.close()
    return variants


def recover_role_bound_inn(
    path: Path,
    variants: list[str],
    dpi: int = 300,
    *,
    budget: OcrBudget | None = None,
    max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
    max_tiff_frames: int = DEFAULT_MAX_TIFF_FRAMES,
    source_location_collector: SourceLocationCollector | None = None,
    output_index: int | None = None,
) -> list[str]:
    """Offer one cautious grayscale OCR suggestion when a labeled INN was damaged.

    This pass is called only after extraction finds a debtor role and a damaged
    INN token. It remains a separate OCR variant so the parser retains the
    candidate as partial evidence and the automatic-card gate stays closed.
    """
    path = Path(path)
    budget = budget or OcrBudget()
    recovered: list[str] = []
    variant_index = len(variants) if output_index is None else output_index
    if path.suffix.lower() == ".pdf":
        page_count, page_sizes = _pdf_page_metadata(path, budget, DEFAULT_MAX_PDF_PAGES)
        if page_count > DEFAULT_MAX_PDF_PAGES:
            raise PdfPageLimitExceeded(page_count, DEFAULT_MAX_PDF_PAGES)
        embedded = pdf_text_layer(path, budget)
        text_pages = _pdf_text_pages(embedded)
        if "\f" not in embedded and len(embedded.strip()) <= 400:
            text_pages.extend("" for _ in range(max(0, page_count - len(text_pages))))
        variant_pages = [variant.split("\f") for variant in variants]
        candidate_pages = []
        for index, page in enumerate(text_pages):
            if len(page.strip()) >= 120:
                continue
            page_text = "\n".join(
                pages[index] for pages in variant_pages if index < len(pages)
            )
            if re.search(r"ИНН", page_text, re.I):
                candidate_pages.append(index)
        _check_pdf_page_pixel_limits(page_sizes, candidate_pages, dpi, max_image_pixels)
        recovered_pages = [""] * len(text_pages)
        geometry = [("", (0, 0))] * len(text_pages)
        for index in candidate_pages:
            images = _load_pdf_pages(path, index + 1, index + 1, dpi, budget)
            if not images:
                continue
            image = images[0]
            gray = None
            try:
                gray = ImageOps.autocontrast(ImageOps.grayscale(image))
                if source_location_collector is None:
                    recovered_pages[index] = _tesseract(gray, "--psm 6", budget).strip()
                else:
                    raw, tsv = _tesseract_with_source(gray, "--psm 6", budget)
                    recovered_pages[index] = raw.strip()
                    geometry[index] = tsv, gray.size
            except pytesseract.TesseractError:
                recovered_pages[index] = ""
            finally:
                if gray is not None:
                    gray.close()
                image.close()
        if any(recovered_pages):
            if source_location_collector is not None:
                source_location_collector.record_variant(variant_index, [
                    (text, *geometry[i]) for i, text in enumerate(recovered_pages)
                ], pdf=True)
            recovered.append("\n\f\n".join(recovered_pages))
        return recovered

    if path.suffix.lower() in IMAGE_SUFFIXES:
        if path.suffix.lower() in {".tif", ".tiff"}:
            variant_pages = [variant.split("\f") for variant in variants]
            recovered_pages: list[str] = []
            any_recovered = False
            pages = _iter_tiff_pages(
                path,
                max_frames=max_tiff_frames,
                max_image_pixels=max_image_pixels,
                budget=budget,
            )
            try:
                for page_number, image in pages:
                    try:
                        page_index = page_number - 1
                        page_text = "\n".join(
                            page_variants[page_index]
                            for page_variants in variant_pages
                            if page_index < len(page_variants)
                        )
                        text = ""
                        if re.search(r"ИНН", page_text, re.I):
                            gray = None
                            try:
                                gray = ImageOps.autocontrast(ImageOps.grayscale(image))
                                text = _tesseract(gray, "--psm 6", budget).strip()
                            except pytesseract.TesseractError:
                                text = ""
                            finally:
                                if gray is not None:
                                    gray.close()
                        recovered_pages.append(text)
                        any_recovered = any_recovered or bool(text)
                    finally:
                        image.close()
            finally:
                pages.close()
            if any_recovered:
                return ["\n\f\n".join(recovered_pages)]
            return []

        pages = load_pages(path, dpi=dpi, max_image_pixels=max_image_pixels)
        for image in pages:
            gray = None
            try:
                gray = ImageOps.autocontrast(ImageOps.grayscale(image))
                if source_location_collector is not None and len(pages) == 1:
                    raw, tsv = _tesseract_with_source(gray, "--psm 6", budget)
                    text = raw.strip()
                    if text:
                        source_location_collector.record_variant(
                            variant_index, [(raw, tsv, gray.size)], rotations=[(-budget.photo_turn) % 360],
                        )
                else:
                    text = _tesseract(gray, "--psm 6", budget).strip()
                if text:
                    recovered.append(text)
            except pytesseract.TesseractError:
                continue
            finally:
                if gray is not None:
                    gray.close()
                image.close()
    return ["\n".join(recovered)] if recovered else []


def _office_photo_turn(image: Image.Image, budget: OcrBudget) -> int:
    """Confirm a sideways text direction on two independently scaled views."""
    if min(image.size) < 300:
        return 0
    large = min(2400, max(image.size))
    wider = min(2800, max(image.size))
    sizes = [round(large * 19 / 24), large]
    if wider >= large * 1.12:
        sizes.append(wider)
    confirmed_turn = 0
    for index, side in enumerate(sizes):
        if index == 2 and not confirmed_turn:
            break
        with closing(ImageOps.contain(image, (side, side))) as view:
            try:
                result = pytesseract.image_to_osd(view, timeout=budget.timeout(6, "photo orientation"))
            except (OSError, RuntimeError, pytesseract.TesseractError):
                return 0
        angle = re.search(r"(?m)^Rotate:\s*(0|90|180|270)\s*$", result)
        confidence = re.search(r"(?m)^Orientation confidence:\s*(\d+(?:\.\d+)?)\s*$", result)
        if not angle or not confidence:
            return 0
        turn = int(angle[1])
        strength = float(confidence[1])
        if not turn and (index == 0 or strength >= 6):
            return 0
        if strength < 6:
            continue
        if confirmed_turn:
            return turn if turn == confirmed_turn else 0
        confirmed_turn = turn
    return 0


def oriented_photo_page(path, budget, max_image_pixels):
    image, = load_pages(path, max_image_pixels=max_image_pixels)
    if getattr(budget, "photo_turn", 0):
        with image:
            return image.rotate(-budget.photo_turn, expand=True)
    return image
