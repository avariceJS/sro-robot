"""Bind parser source spans to OCR and PDF word geometry."""

from __future__ import annotations

import csv
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Collection
from dataclasses import dataclass
from io import StringIO
from operator import itemgetter
from typing import Any


@dataclass(frozen=True)
class SourceWord:
    start: int
    end: int
    page: int
    x: float
    y: float
    width: float
    height: float

    def as_dict(self) -> dict[str, int | float]:
        return {
            "page": self.page, "x": self.x, "y": self.y,
            "width": self.width, "height": self.height,
        }


_SPACING = re.compile(r"[ \t]+")


def _clean(text: str) -> str:
    return _SPACING.sub(" ", text.replace("\u00a0", " "))


def words_from_tsv(
    tsv: str, recognized_text: str, *, page: int = 1,
    page_size: tuple[int, int] | None = None,
) -> list[SourceWord]:
    """Align valid TSV words to the exact parser-normalized OCR text.

    A word is omitted when its spelling cannot be found in order or its box is
    invalid. This deliberately prefers missing evidence over a guessed box.
    Coordinates are fractions of page dimensions in the 0..1 range.
    """
    normalized = _clean(recognized_text)
    cursor = 0
    result: list[SourceWord] = []
    try:
        rows = csv.DictReader(StringIO(tsv), delimiter="\t")
        for row in rows:
            value = (row.get("text") or "").strip()
            if not value:
                continue
            start = normalized.find(value, cursor)
            if start < 0:
                # Tesseract's text output may differ in spacing, but not in
                # token order. Case folding is safe for locating a token.
                match = re.search(re.escape(value), normalized[cursor:], re.IGNORECASE)
                if match is None:
                    continue
                start = cursor + match.start()
                end = cursor + match.end()
            else:
                end = start + len(value)
            if start < cursor or end <= start:
                continue
            # Consume a matched token even if its own geometry is unusable.
            # A later occurrence of the same word belongs to a different span.
            cursor = end
            try:
                left, top = int(row["left"]), int(row["top"])
                width, height = int(row["width"]), int(row["height"])
                page_width = int(row.get("page_width") or (page_size or (0, 0))[0])
                page_height = int(row.get("page_height") or (page_size or (0, 0))[1])
                confidence = float(row.get("conf", "-1"))
            except (KeyError, TypeError, ValueError):
                continue
            if (confidence < 0 or page_width <= 0 or page_height <= 0 or
                    left < 0 or top < 0 or width <= 0 or height <= 0 or
                    left + width > page_width or top + height > page_height):
                continue
            result.append(SourceWord(
                start, end, page, left / page_width, top / page_height,
                width / page_width, height / page_height,
            ))
    except (csv.Error, TypeError):
        return []
    return result


def vision_words(text: str, tokens: list) -> list[SourceWord]:
    """Bind the same Vision reading in order. Never search ahead for repeats."""
    spans = list(re.finditer(r"\S+", _clean(text)))
    if not isinstance(tokens, list) or len(spans) != len(tokens):
        return []
    words = []
    for span, token in zip(spans, tokens):
        if not isinstance(token, list) or not token or token[0] != span.group():
            return []
        if len(token) != 5 or not all(type(v) in (float, int) and 0 <= v <= 1 for v in token[1:]):
            continue
        _, x, y, w, h = token
        if w and h and x + w <= 1.000001 and y + h <= 1.000001:
            words.append(SourceWord(span.start(), span.end(), 1, x, y, w, h))
    return words


def _unrotate_word(word: SourceWord, clockwise: int) -> SourceWord:
    """Map an OCR box back into the decoded photo's normalized preview frame."""
    x, y, width, height = word.x, word.y, word.width, word.height
    if clockwise == 90:
        return SourceWord(word.start, word.end, word.page,
                          y, 1 - x - width, height, width)
    if clockwise == 180:
        return SourceWord(word.start, word.end, word.page,
                          1 - x - width, 1 - y - height, width, height)
    if clockwise == 270:
        return SourceWord(word.start, word.end, word.page,
                          1 - y - height, x, height, width)
    raise ValueError("Unsupported OCR photo rotation")


class SourceLocationCollector:
    """Per-recognition word boxes, indexed by returned OCR variant."""

    def __init__(self) -> None:
        self._variants: dict[int, list[SourceWord]] = {}
        self._texts: dict[int, str] = {}
        self._photo_reads: list[tuple[str, list[SourceWord]]] = []

    def record_photo_read(
        self, text: str, words: list[SourceWord], crop: tuple[float, float, float, float],
    ) -> None:
        """Map a possibly resized crop to its oriented full-frame preview."""
        left, top, right, bottom = crop
        if not words or not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
            return
        w, h = right - left, bottom - top
        self._photo_reads.append((text, [
            SourceWord(word.start, word.end, 1, left + w * word.x, top + h * word.y,
                       w * word.width, h * word.height) for word in words
        ]))

    def photo_scope(self, readings: list[str], offset: int = 0) -> SourceLocationCollector:
        """Isolate local variant indices, including identical text in distinct crops."""
        scope = SourceLocationCollector()
        for index, reading in enumerate(readings, start=offset):
            for text, words in self._photo_reads:
                if reading is text:
                    scope._texts[index] = _clean(text)
                    scope._variants[index] = words
                    break
        return scope

    def retain_photo_variants(self, variants: list[str]) -> None:
        # Without a separate caption, office review may reuse the original
        # readings at a new offset. Keep only the exact, unchanged reads.
        for index, text in enumerate(variants):
            if self._texts.get(index) == _clean(text) and self._variants.get(index):
                self._photo_reads.append((text, self._variants[index]))

    def record_pdf_text(
        self, index: int, text: str, bbox_xml: str, *,
        pages_to_add: Collection[int] | None = None, page_rotations: dict[int, int] | None = None,
    ) -> None:
        """Align Poppler words to the unchanged layout text, page by page."""
        normalized = _clean(text)
        pages = normalized.split("\f")
        root = ET.fromstring(bbox_xml)
        words = list(self._variants.get(index, ())) if pages_to_add is not None else []
        offset = 0
        for page_number, page in enumerate(root.findall(".//{*}page"), 1):
            if page_number > len(pages):
                break
            page_text = pages[page_number - 1]
            page_offset = offset
            offset += len(page_text) + 1
            if pages_to_add is not None and page_number not in pages_to_add:
                continue
            cursor = 0
            pw, ph = float(page.attrib["width"]), float(page.attrib["height"])
            # Poppler reports the PDF box dimensions with word positions in
            # the rotated page frame used by the raster preview.
            rotation = (page_rotations or {}).get(page_number, 0)
            if rotation in (90, 270):
                pw, ph = ph, pw
            if not (math.isfinite(pw) and math.isfinite(ph) and pw > 0 and ph > 0):
                raise ValueError("Invalid PDF dimensions")
            # Poppler can group words by text flow; -layout interleaves flows
            # by physical line. Restore physical reading order first.
            positioned = []
            for node in page.iterfind(".//{*}word"):
                left, top, right, bottom = (float(node.attrib[k]) for k in ("xMin", "yMin", "xMax", "yMax"))
                # Sort in the reading frame. Keep the original display-frame
                # dimensions for the highlights.
                if rotation == 90:
                    reading = (top, pw - right, pw - left)
                elif rotation == 180:
                    reading = (pw - right, ph - bottom, ph - top)
                elif rotation == 270:
                    reading = (ph - bottom, left, right)
                else:
                    reading = (left, top, bottom)
                positioned.append((*reading, node))
            positioned.sort(key=itemgetter(1, 0))
            lines: list[list[tuple[float, float, float, ET.Element]]] = []
            for word in positioned:
                _, top, bottom, _ = word
                if lines and abs(top - lines[-1][0][1]) < (bottom - top) * 0.45:
                    lines[-1].append(word)
                else:
                    lines.append([word])
            ordered = [word[3] for line in lines for word in sorted(line, key=itemgetter(0))]
            if rotation and " ".join(page_text.split()) != " ".join(
                " ".join("".join(node.itertext()).split()) for node in ordered
            ):
                # A rotated page can contain text drawn in several orientations.
                # Without an exact order, matching a repeated word is unsafe.
                continue
            for node in ordered:
                left, top, right, bottom = (float(node.attrib[k]) for k in ("xMin", "yMin", "xMax", "yMax"))
                token = _clean("".join(node.itertext())).strip()
                if not token:
                    continue
                start = page_text.find(token, cursor)
                if start < 0:
                    continue
                cursor = start + len(token)
                if not (0 <= left < right <= pw and 0 <= top < bottom <= ph):
                    continue
                words.append(SourceWord(page_offset + start, page_offset + start + len(token), page_number,
                                        left / pw, top / ph, (right - left) / pw, (bottom - top) / ph))
        self._texts[index] = normalized
        self._variants[index] = sorted(words, key=lambda word: word.start)

    def record_variant(
        self, index: int, pages: list[tuple[str, str, tuple[int, int]]],
        *, rotations: list[int] | None = None, pdf: bool = False,
    ) -> None:
        """Record (recognized page text, TSV) pairs for one output variant."""
        if index < 0:
            return
        chunks: list[str] = []
        words: list[SourceWord] = []
        offset = 0
        separator = "\n\f\n" if pdf else "\n"
        for page_number, (text, tsv, page_size) in enumerate(pages, start=1):
            if page_number > 1:
                chunks.append(separator)
                offset += len(separator)
            normalized_page = _clean(text)
            chunks.append(normalized_page)
            page_words = words_from_tsv(tsv, text, page=page_number, page_size=page_size)
            rotation = rotations[page_number - 1] if rotations is not None else 0
            if rotation:
                page_words = [_unrotate_word(word, rotation) for word in page_words]
            words.extend(SourceWord(
                word.start + offset, word.end + offset, word.page,
                word.x, word.y, word.width, word.height,
            ) for word in page_words)
            offset += len(normalized_page)
        raw = "".join(chunks)
        # Keep PDF separators and blank pages at the offsets used by the parser.
        # Photo variants are stripped when assembled.
        whole = raw if pdf else raw.strip()
        leading = 0 if pdf else len(raw) - len(raw.lstrip())
        words = [SourceWord(w.start - leading, w.end - leading, w.page,
                            w.x, w.y, w.width, w.height)
                 for w in words if w.start >= leading]
        self._variants[index] = words if whole else []
        self._texts[index] = whole

    def boxes_for_span(self, variant: int | None, start: int | None, end: int | None) -> list[dict[str, int | float]]:
        if variant is None or start is None or end is None or end <= start:
            return []
        return [word.as_dict() for word in self._variants.get(variant, ())
                if word.start < end and word.end > start]

    def boxes_for_field(self, attr: str, variant: int | None, start: int | None, end: int | None) -> list[dict[str, int | float]]:
        # Name fields share the parser's full FIO span. Reuse its exact name
        # grammar to locate each component, including a parenthesized old surname.
        component = {"last_name": 1, "first_name": 2, "middle_name": 3}.get(attr)
        if component is not None and variant is not None and start is not None and end is not None:
            from .extract import NAME_TRIPLE
            source = self._texts.get(variant, "")
            # A quoted name can include its grammatical prefix. Only strip
            # the prefix when the remaining span is the entire identity.
            prefix = re.match(r"граждан(?:ина|ки|ин|ка|ину|ке)\s+", source[start:end], re.I)
            if prefix and re.fullmatch(NAME_TRIPLE.pattern, source[start + prefix.end():end], re.I):
                start += prefix.end()
            match = re.fullmatch(NAME_TRIPLE.pattern, source[start:end], re.IGNORECASE)
            if match is not None:
                return self.boxes_for_span(variant, start + match.start(component), start + match.end(component))
            # A parser may already give a single component's exact span. Keep
            # that location, but never substitute a whole ambiguous name block.
            from .extract import WORD
            if re.fullmatch(WORD, source[start:end], re.IGNORECASE) is None:
                return []
        return self.boxes_for_span(variant, start, end)

    def bind_card(self, card: Any, *, layout_fields: Collection[str] = (), layout_text: str = "") -> None:
        for attr, value in vars(card).items():
            if hasattr(value, "source_start") and hasattr(value, "source_end"):
                start, end = value.source_start, value.source_end
                if attr in layout_fields and start is not None and end is not None:
                    # The stored field keeps its original Poppler layout span.
                    # Word coordinates use the same text with spacing collapsed.
                    start, end = len(_clean(layout_text[:start])), len(_clean(layout_text[:end]))
                value.source_boxes = self.boxes_for_field(
                    attr, getattr(value, "source_variant", None), start, end,
                )
        for suggestion in getattr(card, "review_suggestions", ()):
            self.bind_suggestion(suggestion)

    def bind_suggestion(self, suggestion: dict) -> None:
        for attr, field in suggestion.get("fields", {}).items():
            field["source_boxes"] = self.boxes_for_field(
                attr, field.get("source_variant"), field.get("source_start"), field.get("source_end"),
            )
