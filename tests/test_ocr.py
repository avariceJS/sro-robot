from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zlib

from PIL import Image, ImageDraw, ImageFont

from sro_robot.core import ocr
from sro_robot.core import native_tesseract
from sro_robot.core.source_locations import SourceLocationCollector


def pdfinfo_with_pages(page_count: int) -> dict[str, object]:
    info: dict[str, object] = {"Pages": str(page_count)}
    for page in range(1, page_count + 1):
        info[f"Page {page} size"] = "72 x 72 pts"
    return info


class OCRPathTests(unittest.TestCase):
    def test_photo_deskew_recovers_oblique_rows_and_holds_blank_or_single_line(self) -> None:
        with Image.new("L", (900, 1100), 255) as page:
            draw = ImageDraw.Draw(page)
            font = ImageFont.load_default(size=22)
            for row in range(20):
                line = ("Inspection: the sample has no real record. "
                        "Different line lengths avoid a regular grid.")
                draw.text((100 + row % 3 * 6, 140 + row * 38), line[:45 + row % 19], font=font, fill=0)
            self.assertEqual(ocr._photo_deskew_angle(page), 0)
            for tilt in (4, -12, 27, -42, 63, -72):
                with self.subTest(tilt=tilt), page.rotate(tilt, expand=True, fillcolor=255) as photo:
                    estimate = ocr._photo_deskew_angle(photo)
                    self.assertLessEqual(abs(estimate + tilt), 2)
                    with ocr._deskew_photo(photo, estimate) as corrected:
                        self.assertLessEqual(corrected.width * corrected.height, photo.width * photo.height)
                        self.assertEqual(ocr._photo_deskew_angle(corrected), 0)
        with Image.new("L", (900, 1100), 255) as plain:
            self.assertEqual(ocr._photo_deskew_angle(plain), 0)
            ImageDraw.Draw(plain).rectangle((100, 200, 710, 208), fill=0)
            with plain.rotate(32, expand=True, fillcolor=255) as banner:
                self.assertEqual(ocr._photo_deskew_angle(banner), 0)

    def test_arbitrary_photo_recovery_keeps_original_and_does_not_attach_wrong_boxes(self) -> None:
        page = Image.new("L", (500, 700), 255)
        budget = ocr.OcrBudget()
        collector = unittest.mock.Mock()
        primary = "Синтетическое исходное чтение, содержащее текст."
        alternate = "Синтетическое чтение после коррекции наклона."
        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr, "_photo_deskew_angle", return_value=-30),
            patch.object(ocr, "_tesseract_with_source", return_value=(primary, "primary-tsv")) as first,
            patch.object(ocr, "_tesseract", return_value=alternate) as reread,
            patch.object(ocr, "_photo_rotation") as right_angle,
        ):
            variants = ocr.recognize(Path("synthetic.jpg"), budget=budget, source_location_collector=collector)
            first.assert_called_once()
            reread.assert_called_once()
            right_angle.assert_not_called()
        self.assertEqual(variants, [primary, alternate])
        self.assertEqual(budget.recovery_reasons, ["photo_skew"])
        self.assertEqual(collector.record_variant.call_args_list[0].args[1][0][1], "primary-tsv")
        self.assertEqual(collector.record_variant.call_args_list[1].args[1][0][1], "")

    def test_sparse_photo_corrects_orientation_before_estimate_of_residual_tilt(self) -> None:
        page = Image.new("L", (700, 500), 255)
        estimated_shapes = []

        def estimate(image):
            estimated_shapes.append(image.size)
            return 5

        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr, "_photo_rotation", return_value=90) as orientation,
            patch.object(ocr, "_photo_deskew_angle", side_effect=estimate),
            patch.object(ocr, "_tesseract", side_effect=["", "Синтетическое исправленное чтение"]) as ocr_call,
        ):
            self.assertEqual(ocr.recognize(Path("synthetic.jpg")), ["Синтетическое исправленное чтение"])
        orientation.assert_called_once()
        self.assertEqual(estimated_shapes, [(1000, 1400)])
        self.assertEqual(ocr_call.call_count, 2)

    def test_aligned_photo_leaves_original_detail_recovery_in_place(self) -> None:
        page = Image.new("L", (500, 700), 255)
        baseline = "Достаточно длинный текст исходного чтения."
        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr, "_photo_deskew_angle", return_value=0) as estimate,
            patch.object(ocr, "_deskew_photo") as deskew,
            patch.object(ocr, "_tesseract", side_effect=[baseline, "Деталь"]) as reading,
        ):
            variants = ocr.recognize(
                Path("synthetic.jpg"), recovery_decider=lambda _: (6, True, "labelled_identifier_not_extracted"),
            )
            estimate.assert_called_once_with(page)
            deskew.assert_not_called()
            self.assertIs(reading.call_args.args[0], page)
            self.assertEqual(reading.call_args.args[1], "--psm 6")
        self.assertEqual(variants, [baseline, "Деталь"])

    def test_skewed_photo_combines_original_detail_and_deskew_in_one_alternate(self) -> None:
        baseline = "Достаточно длинный текст исходного чтения."
        for reason in ("labelled_identifier_not_extracted", "apartment_token_without_number"):
            with self.subTest(reason=reason), Image.new("L", (500, 700), 255) as page, \
                    Image.new("L", (1000, 1400), 255) as original:
                budget = ocr.OcrBudget()
                collector = unittest.mock.Mock()
                # Keep the real bounded rotation: the alternate must be drawn
                # from the original, while its TSV must never label the preview.
                with (
                    patch.object(ocr, "_photo_deskew_angle", return_value=-5) as estimate,
                    patch.object(ocr, "_deskew_photo", wraps=ocr._deskew_photo) as deskew,
                    patch.object(ocr, "_tesseract_with_source", return_value=(baseline, "primary-tsv")) as primary,
                    patch.object(ocr, "_tesseract", return_value="Исправленная деталь") as alternate,
                    patch.object(ocr, "_photo_rotation") as orientation,
                ):
                    variants = ocr._recognize_pages(
                        Path("synthetic.jpg"), [page], budget, photo=True,
                        original_pages=[original], source_location_collector=collector,
                        recovery_decider=lambda _: (6, True, reason),
                    )
                    estimate.assert_called_once_with(page)
                    deskew.assert_called_once_with(original, -5)
                    orientation.assert_not_called()
                    primary.assert_called_once()
                    alternate.assert_called_once()
                    self.assertEqual(alternate.call_args.args[1], "--psm 6")
                    corrected = alternate.call_args.args[0]
                    self.assertLessEqual(corrected.width * corrected.height, original.width * original.height)
                self.assertEqual(variants, [baseline, "Исправленная деталь"])
                self.assertEqual(budget.recovery_reasons, ["photo_skew"])
                self.assertEqual(collector.record_variant.call_args_list[0].args[1][0][1], "primary-tsv")
                self.assertEqual(collector.record_variant.call_args_list[1].args[1][0][1], "")

    def test_photo_detail_fallback_retains_skew_evidence_and_original_frame_boxes(self) -> None:
        primary = "Исходное синтетическое чтение с повреждённым номером дела."
        corrected = "Исправленное синтетическое чтение с полезным текстом без номера дела."
        detail = "Исходная деталь: Дело № А99-12345/2099, синтетический пример."
        for reason in ("labelled_identifier_not_extracted", "apartment_token_without_number"):
            with self.subTest(reason=reason), Image.new("L", (500, 700), 255) as page, \
                    Image.new("L", (1000, 1400), 255) as original:
                collector = unittest.mock.Mock()
                budget = ocr.OcrBudget()
                with (
                    patch.object(ocr, "_photo_deskew_angle", return_value=-5),
                    patch.object(ocr, "_tesseract_with_source", side_effect=[(primary, "primary-tsv"), (detail, "detail-tsv")]) as framed,
                    patch.object(ocr, "_tesseract", return_value=corrected) as deskewed,
                ):
                    variants = ocr._recognize_pages(
                        Path("synthetic.jpg"), [page], budget, photo=True, original_pages=[original],
                        source_location_collector=collector, recovery_decider=lambda _: (6, True, reason),
                    )
                self.assertEqual(variants, [primary, corrected, detail])
                self.assertEqual(framed.call_count, 2)
                self.assertIs(framed.call_args.args[0], original)
                self.assertEqual(framed.call_args.args[1], "--psm 6")
                deskewed.assert_called_once()
                self.assertEqual(budget.recovery_reasons, ["photo_skew", "photo_original_detail_case_missing"])
                frames = collector.record_variant.call_args_list
                self.assertEqual([call.args[1][0][1] for call in frames], ["primary-tsv", "", "detail-tsv"])
                self.assertEqual(frames[2].args[1][0][2], original.size)

    def test_photo_detail_fallback_requires_missing_case_useful_text_and_budget(self) -> None:
        plain = "Достаточно длинное синтетическое чтение без номера дела."
        numbered = plain + " Дело № А99-12345/2099."
        examples = [(numbered, plain, True, 5), (plain, numbered, True, 5),
                    (plain, "Короткое чтение", True, 5), (plain, plain, False, 5),
                    (plain, plain, True, 1)]
        for primary, corrected, use_original, remaining in examples:
            with self.subTest(primary=primary, corrected=corrected, detail=use_original, remaining=remaining), \
                    Image.new("L", (500, 700), 255) as page:
                budget = ocr.OcrBudget()
                with (
                    patch.object(ocr, "_photo_deskew_angle", return_value=-5),
                    patch.object(ocr, "_tesseract", side_effect=[primary, corrected]) as reading,
                    patch.object(budget, "timeout", return_value=remaining),
                ):
                    self.assertEqual(ocr._recognize_pages(
                        Path("synthetic.jpg"), [page], budget, photo=True,
                        recovery_decider=lambda _: (6, use_original, "labelled_identifier_not_extracted"),
                    ), [primary, corrected])
                self.assertEqual(reading.call_count, 2)

    def test_photo_detail_fallback_is_single_page_only_and_timeout_preserves_prior_reads(self) -> None:
        primary = "Исходное синтетическое чтение без распознанного номера дела."
        corrected = "Исправленное синтетическое чтение без распознанного номера дела."
        with Image.new("L", (500, 700), 255) as page:
            with patch.object(ocr, "_photo_deskew_angle", return_value=-5), \
                    patch.object(ocr, "_tesseract", side_effect=[primary, corrected] * 2) as reading:
                result = ocr._recognize_pages(
                    Path("synthetic.jpg"), [page, page], photo=True,
                    recovery_decider=lambda _: (6, True, "labelled_identifier_not_extracted"),
                )
                self.assertEqual(reading.call_count, 4)
                self.assertEqual(result, [primary + "\n\f\n" + primary, corrected + "\n\f\n" + corrected])
            with patch.object(ocr, "_photo_deskew_angle", return_value=-5), \
                    patch.object(ocr, "_tesseract", side_effect=[primary, corrected, ocr.OcrProcessingTimeout("Tesseract OCR")]) as reading:
                result = ocr._recognize_pages(
                    Path("synthetic.jpg"), [page], photo=True,
                    recovery_decider=lambda _: (6, True, "labelled_identifier_not_extracted"),
                )
                self.assertEqual(reading.call_count, 3)
                self.assertEqual(result, [primary, corrected])
            with patch.object(ocr, "_photo_deskew_angle", return_value=-5), \
                    patch.object(ocr, "_tesseract", side_effect=[primary, corrected, primary + " Дополнение."]):
                self.assertEqual(ocr._recognize_pages(
                    Path("synthetic.jpg"), [page], photo=True,
                    recovery_decider=lambda _: (6, True, "labelled_identifier_not_extracted"),
                ), [primary, corrected])
            budget = ocr.OcrBudget()
            with patch.object(ocr, "_photo_deskew_angle", return_value=-5), \
                    patch.object(ocr, "_tesseract", side_effect=[primary, corrected]) as reading, \
                    patch.object(budget, "timeout", side_effect=[2, ocr.OcrProcessingTimeout("overall OCR")]):
                self.assertEqual(ocr._recognize_pages(
                    Path("synthetic.jpg"), [page], budget, photo=True,
                    recovery_decider=lambda _: (6, True, "labelled_identifier_not_extracted"),
                ), [primary, corrected])
                self.assertEqual(reading.call_count, 2)

    def test_tesseract_openmp_limit_defaults_to_one_and_preserves_override(self) -> None:
        code = "import os; import sro_robot.core.ocr; print(os.environ['OMP_THREAD_LIMIT'])"
        for configured, expected in ((None, "1"), ("4", "4")):
            env = os.environ.copy()
            if configured is None:
                env.pop("OMP_THREAD_LIMIT", None)
            else:
                env["OMP_THREAD_LIMIT"] = configured
            result = subprocess.run(
                [sys.executable, "-c", code],
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(result.stdout.strip(), expected)

    @staticmethod
    def write_tiff(path: Path, dimensions: list[tuple[int, int, int]]) -> bytes:
        pages = [
            Image.new("L", (width, height), value)
            for width, height, value in dimensions
        ]
        try:
            pages[0].save(
                path,
                format="TIFF",
                save_all=True,
                append_images=pages[1:],
                compression="tiff_deflate",
            )
        finally:
            for page in pages:
                page.close()
        return path.read_bytes()

    def test_text_layer_pdf_skips_rasterization_and_ocr(self) -> None:
        path = Path("synthetic-text.pdf")
        embedded = "synthetic text layer " * 30
        with (
            patch.object(ocr, "pdf_text_layer", return_value=embedded),
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(1)),
            patch.object(ocr, "load_pages") as load_pages,
            patch.object(ocr.pytesseract, "image_to_string") as image_to_string,
            patch.object(native_tesseract, "configure_native_tesseract") as native,
        ):
            self.assertEqual(ocr.recognize(path, budget=ocr.OcrBudget(allow_native_tesseract=True)), [embedded])
        load_pages.assert_not_called()
        image_to_string.assert_not_called()
        native.assert_not_called()

    def test_short_searchable_pdf_keeps_the_same_text_and_returns_word_locations(self) -> None:
        path = Path("synthetic-short-text.pdf")
        first_page = "   Заголовок\n" + "Достаточный буквенный текст страницы. " * 4
        second_page = "   Источник\n" + "Дополнительные реквизиты для сверки. " * 4
        embedded = first_page + "\f" + second_page + "\f"
        boxes = (
            '<html><page width="100" height="100">'
            '<word xMin="10" yMin="5" xMax="35" yMax="10">Заголовок</word></page>'
            '<page width="100" height="100">'
            '<word xMin="15" yMin="7" xMax="40" yMax="12">Источник</word></page></html>'
        )
        collector = SourceLocationCollector()
        with (
            patch.object(ocr, "pdf_text_layer", return_value=embedded),
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(2)),
            patch.object(ocr.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=boxes)) as command,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            variants = ocr.recognize(path, source_location_collector=collector)
        self.assertEqual(variants, [first_page.strip() + "\n\f\n" + second_page.strip()])
        self.assertEqual(command.call_args.args[0], ["pdftotext", "-bbox", str(path), "-"])
        raster.assert_not_called()
        second_title = variants[0].index("Источник")
        self.assertEqual(collector.boxes_for_span(0, second_title, second_title + len("Источник")), [
            {"page": 2, "x": 0.15, "y": 0.07, "width": 0.25, "height": 0.05},
        ])

    def test_mixed_pdf_ocr_recovers_a_blank_text_layer_page(self) -> None:
        cover = "synthetic searchable cover " * 28
        text_layer = cover + "\f\f"
        with (
            patch.object(ocr, "pdf_text_layer", return_value=text_layer),
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(2)),
            patch.object(ocr, "_load_pdf_pages", return_value=[Image.new("L", (100, 100))]) as raster,
            patch.object(ocr.pytesseract, "image_to_string", return_value="Должник: Иванова Анна Сергеевна, данные синтетического примера") as recognize,
        ):
            variants = ocr.recognize(Path("synthetic-mixed.pdf"))

        self.assertEqual(len(variants), 1)
        self.assertTrue(all(cover.strip() in variant for variant in variants))
        self.assertTrue(all("Должник: Иванова Анна Сергеевна" in variant for variant in variants))
        self.assertEqual(raster.call_args.args[:4], (Path("synthetic-mixed.pdf"), 2, 2, 300))
        self.assertEqual(recognize.call_count, 1)

    def test_pdf_source_words_keep_blank_page_offsets_and_ignore_scan_hidden_text(self) -> None:
        cover = "Источник " + "синтетический текст страницы. " * 7
        scanned = "Должник: Иванова Анна Сергеевна, данные синтетического примера"
        embedded = "\f" + cover + "\fДолжник:\f"
        boxes = (
            '<html><page width="100" height="100"/>'
            '<page width="100" height="200">'
            '<word xMin="10" yMin="5" xMax="35" yMax="10">Источник</word></page>'
            '<page width="100" height="100">'
            '<word xMin="1" yMin="1" xMax="2" yMax="2">Должник:</word></page></html>'
        )
        tsv = "left\ttop\twidth\theight\tconf\ttext\n20\t30\t40\t10\t95\tДолжник:\n"
        collector = SourceLocationCollector()
        with (
            patch.object(ocr, "pdf_text_layer", return_value=embedded),
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(3)),
            patch.object(ocr, "_load_pdf_pages", side_effect=[
                [Image.new("L", (100, 100), 255)], [Image.new("L", (100, 100), 0)],
            ]),
            patch.object(ocr, "_tesseract_with_source", return_value=(scanned, tsv)) as recognize,
            patch.object(ocr.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=boxes)),
        ):
            variants = ocr.recognize(Path("synthetic-layout-and-scan.pdf"), source_location_collector=collector)
        self.assertEqual(variants, ["\n\f\n" + cover.strip() + "\n\f\n" + scanned])
        recognize.assert_called_once()
        for value, expected_page, xpos in (("Источник", 2, .1), ("Должник:", 3, .2)):
            start = variants[0].index(value)
            matches = collector.boxes_for_span(0, start, start + len(value))
            self.assertEqual([(box["page"], box["x"]) for box in matches], [(expected_page, xpos)])

    def test_searchable_multipage_pdf_keeps_fast_path(self) -> None:
        embedded = ("synthetic searchable page " * 12) + "\f" + ("second searchable page " * 12)
        with (
            patch.object(ocr, "pdf_text_layer", return_value=embedded),
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(2)),
            patch.object(ocr, "_load_pdf_pages") as raster,
            patch.object(ocr.pytesseract, "image_to_string") as image_to_string,
        ):
            self.assertEqual(ocr.recognize(Path("synthetic-text.pdf")), [embedded])
        raster.assert_not_called()
        image_to_string.assert_not_called()

    def test_low_resolution_header_recovery_rasters_only_page_one_at_200_dpi(self) -> None:
        path = Path("synthetic-low-resolution.pdf")
        listing = "page num type width height color comp bpc enc interp object ID x-ppi y-ppi size ratio\n1 0 image 1156 1496 gray 1 8 image no 3 0 136 136 69.7K 4.1%\n"
        image = Image.new("L", (100, 100), 255)
        with (
            patch.object(
                ocr.subprocess,
                "run",
                return_value=ocr.subprocess.CompletedProcess([], 0, listing, ""),
            ) as pdfimages,
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [(612, 792)])),
            patch.object(ocr, "_load_pdf_pages", return_value=[image]) as raster,
            patch.object(ocr, "_tesseract", return_value="ОПРЕДЕЛЕНИЕ 7 июля 2099 года") as recognize,
        ):
            variants = ocr.recover_low_resolution_header(path)

        self.assertEqual(variants, ["ОПРЕДЕЛЕНИЕ 7 июля 2099 года"] * 4)
        pdfimages.assert_called_once()
        raster.assert_called_once()
        self.assertEqual(raster.call_args.args[:4], (path, 1, 1, 200))
        self.assertEqual(recognize.call_count, 4)

    def test_low_resolution_header_recovery_skips_images_over_ppi_threshold(self) -> None:
        path = Path("synthetic-standard-scan.pdf")
        listing = "1 0 image 1530 1980 gray 1 8 image no 3 0 180 180 101K 3.4%\n"
        with (
            patch.object(
                ocr.subprocess,
                "run",
                return_value=ocr.subprocess.CompletedProcess([], 0, listing, ""),
            ),
            patch.object(ocr, "_pdf_page_metadata") as metadata,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            self.assertEqual(ocr.recover_low_resolution_header(path), [])

        metadata.assert_not_called()
        raster.assert_not_called()

    def test_blank_page_in_mixed_pdf_does_not_run_tesseract(self) -> None:
        cover = "synthetic searchable cover " * 28
        with (
            patch.object(ocr, "pdf_text_layer", return_value=cover + "\f\f"),
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(2)),
            patch.object(ocr, "_load_pdf_pages", return_value=[Image.new("L", (20, 20), 255)]),
            patch.object(ocr.pytesseract, "image_to_string") as image_to_string,
        ):
            variants = ocr.recognize(Path("synthetic-mixed.pdf"))

        self.assertTrue(variants)
        image_to_string.assert_not_called()

    def test_multipage_pdf_rasterization_is_bounded_to_two_page_batches(self) -> None:
        text_pages = ["searchable text " * 10] + [""] * 9
        calls = []

        def raster(_path, first_page, last_page, _dpi, _budget=None):
            calls.append((first_page, last_page))
            return [Image.new("L", (20, 20), 255) for _ in range(last_page - first_page + 1)]

        with patch.object(ocr, "_load_pdf_pages", side_effect=raster):
            variants = ocr._recognize_pdf_pages(Path("synthetic-long.pdf"), text_pages, 300)

        self.assertEqual(calls, [(2, 3), (4, 5), (6, 7), (8, 9), (10, 10)])
        self.assertEqual(len(variants), 1)

    def test_scanned_pdf_uses_one_binary_primary_pass(self) -> None:
        page = Image.new("L", (100, 100), 255)
        for x in range(30):
            page.putpixel((x, 0), 210)
        with (
            patch.object(ocr, "pdf_text_layer", return_value=""),
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(1)),
            patch.object(ocr, "_load_pdf_pages", return_value=[page]),
            patch.object(ocr, "_tesseract", return_value="synthetic readable OCR text " * 3) as run,
        ):
            variants = ocr.recognize(Path("synthetic-scan.pdf"))
        self.assertEqual(len(variants), 1)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[1], "--psm 3")

    def test_pdf_recovery_preserves_pages_without_copying_primary_votes(self) -> None:
        pages = [Image.new("L", (100, 100), 0), Image.new("L", (100, 100), 0)]
        with (
            patch.object(ocr, "_load_pdf_pages", return_value=pages),
            patch.object(ocr, "_tesseract", side_effect=["first page text " * 5, "", "recovered second page"]),
        ):
            variants = ocr._recognize_pdf_pages(Path("synthetic.pdf"), ["", ""], 300)
        self.assertEqual(len(variants), 2)
        self.assertEqual(variants[1].split("\f"), ["\n", "\nrecovered second page"])

    def test_readable_photo_uses_one_primary_without_orientation_or_retry(self) -> None:
        page = Image.new("L", (100, 100), 255)
        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr, "preprocess", return_value=page) as preprocess,
            patch.object(ocr, "_photo_rotation") as rotation,
            patch.object(ocr, "_tesseract", return_value="synthetic readable photo text " * 3) as run,
        ):
            variants = ocr.recognize(Path("synthetic-photo.png"))
        self.assertEqual(len(variants), 1)
        preprocess.assert_called_once()
        rotation.assert_not_called()
        self.assertEqual(run.call_args.args[1], "--psm 3")
        self.assertEqual(run.call_count, 1)

    def test_photo_primary_timeout_uses_one_recovery_with_correct_source_index(self) -> None:
        page = Image.new("L", (100, 100), 255)
        collector = unittest.mock.Mock()
        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr, "preprocess", return_value=page),
            patch.object(ocr, "_photo_rotation", return_value=0),
            patch.object(ocr, "_tesseract_with_source", side_effect=[ocr.OcrProcessingTimeout("Tesseract OCR"), ("synthetic recovered text", "tsv")]) as run,
        ):
            variants = ocr.recognize(Path("synthetic.heic"), source_location_collector=collector)
        self.assertEqual(variants, ["synthetic recovered text"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(collector.record_variant.call_args.args[0], 0)

    def test_photo_overall_budget_timeout_is_not_downgraded(self) -> None:
        page = Image.new("L", (100, 100), 255)
        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr, "preprocess", return_value=page),
            patch.object(ocr, "_tesseract", side_effect=ocr.OcrProcessingTimeout("overall OCR")),
        ):
            with self.assertRaisesRegex(ocr.OcrProcessingTimeout, "overall OCR"):
                ocr.recognize(Path("synthetic-overall-timeout.heic"))

    def test_photo_all_tesseract_attempts_timed_out_still_fails(self) -> None:
        page = Image.new("L", (100, 100), 255)
        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr, "preprocess", return_value=page),
            patch.object(ocr, "_photo_rotation", return_value=0),
            patch.object(ocr, "_tesseract", side_effect=ocr.OcrProcessingTimeout("Tesseract OCR")) as run,
        ):
            with self.assertRaisesRegex(ocr.OcrProcessingTimeout, "Tesseract OCR"):
                ocr.recognize(Path("synthetic-all-timeouts.heic"))
        self.assertEqual(run.call_count, 2)

    def test_sparse_photo_uses_confident_rotation_with_mapped_source_boxes(self) -> None:
        page = Image.new("RGB", (2000, 2200), "white")
        collector = unittest.mock.Mock()
        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr.pytesseract, "image_to_osd", return_value="Rotate: 90\nOrientation confidence: 30.0\n") as osd,
            patch.object(ocr, "_tesseract_with_source", side_effect=[("", ""), ("synthetic recovered text", "tsv")]) as run,
        ):
            variants = ocr.recognize(Path("synthetic.jpg"), source_location_collector=collector)
        self.assertEqual(variants, ["synthetic recovered text"])
        self.assertEqual([c.args[0].size for c in run.call_args_list], [(2000, 2200), (2200, 2000)])
        self.assertEqual(collector.record_variant.call_args.kwargs["rotations"], [90])
        osd.assert_called_once()

    def test_uncertain_photo_orientation_keeps_original_frame(self) -> None:
        page = Image.new("RGB", (2000, 2200), "white")
        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr.pytesseract, "image_to_osd", return_value="Rotate: 90\nOrientation confidence: 3.0\n"),
            patch.object(ocr, "_tesseract", side_effect=["", "synthetic recovered text"]) as run,
        ):
            ocr.recognize(Path("synthetic.jpg"))
        self.assertEqual([c.args[0].size for c in run.call_args_list], [(2000, 2200)] * 2)

    def test_heic_ocr_downsamples_after_decode_without_changing_original_page(self) -> None:
        page = Image.new("L", (3000, 4000), 255)
        seen = []

        def recognize_page(image, _config, _budget):
            seen.append(image.size)
            return "synthetic text"

        with (
            patch.object(ocr, "load_pages", return_value=[page]),
            patch.object(ocr, "_photo_rotation", return_value=0),
            patch.object(ocr, "preprocess", side_effect=lambda image, scale: image),
            patch.object(ocr, "_tesseract", side_effect=recognize_page),
        ):
            self.assertEqual(ocr.recognize(Path("synthetic-phone.heic")), ["synthetic text"] * 2)

        self.assertEqual(page.size, (3000, 4000))
        self.assertEqual(seen, [(2550, 3400)] * 2)

    def test_image_upload_applies_exif_orientation_before_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "synthetic-phone-photo.jpg"
            image = Image.new("RGB", (40, 20), "white")
            exif = Image.Exif()
            exif[274] = 6
            image.save(path, "JPEG", exif=exif)

            transposed_images = []
            exif_transpose = ocr.ImageOps.exif_transpose

            def track_transpose(source):
                transposed = exif_transpose(source)
                transposed_images.append(transposed)
                return transposed

            with patch.object(ocr.ImageOps, "exif_transpose", side_effect=track_transpose):
                pages = ocr.load_pages(path)

        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].size, (20, 40))
        self.assertIs(pages[0], transposed_images[0])

    def test_image_without_exif_remains_readable_after_source_context_closes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "synthetic-plain-photo.png"
            Image.new("RGB", (12, 8), (18, 36, 54)).save(path, "PNG")

            pages = ocr.load_pages(path)

        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].size, (12, 8))
        self.assertEqual(pages[0].getpixel((4, 3)), (18, 36, 54))

    def test_failed_binary_pass_gets_only_one_sparse_recovery(self) -> None:
        page = Image.new("L", (100, 100), 0)
        budget = ocr.OcrBudget()
        with (
            patch.object(ocr, "_load_pdf_pages", return_value=[page]),
            patch.object(ocr, "_tesseract", side_effect=["", "recovered text"]) as run,
        ):
            variants = ocr._recognize_pdf_pages(Path("synthetic.pdf"), [""], 300, budget)
        self.assertEqual(variants, ["recovered text"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(budget.recovery_reasons, ["sparse_or_empty_text"])

    def test_empty_text_layer_uses_pdf_page_count_for_all_scan_pages(self) -> None:
        calls = []

        def raster(_path, first_page, last_page, _dpi, _budget=None):
            calls.append((first_page, last_page))
            return [Image.new("L", (100, 100), 0) for _ in range(last_page - first_page + 1)]

        with (
            patch.object(ocr, "pdf_text_layer", return_value=""),
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(2)),
            patch.object(ocr, "_load_pdf_pages", side_effect=raster),
            patch.object(ocr.pytesseract, "image_to_string", return_value="synthetic readable OCR text " * 3),
        ):
            variants = ocr.recognize(Path("synthetic-empty-layer-multipage.pdf"))

        self.assertEqual(calls, [(1, 2)])
        self.assertEqual(len(variants), 1)
        self.assertTrue(all("synthetic readable OCR text" in variant for variant in variants))

    def test_page_limit_is_checked_before_text_extraction_even_for_searchable_pdfs(self) -> None:
        with (
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(81)),
            patch.object(ocr, "pdf_text_layer") as text_layer,
        ):
            with self.assertRaises(ocr.PdfPageLimitExceeded) as raised:
                ocr.recognize(Path("synthetic-searchable-oversize.pdf"))
        self.assertEqual((raised.exception.pages, raised.exception.maximum), (81, 80))
        self.assertIn("OCR_MAX_PDF_PAGES", raised.exception.employee_message)
        text_layer.assert_not_called()

    def test_pdf_page_limit_is_configurable(self) -> None:
        with (
            patch.object(ocr, "pdfinfo_from_path", return_value=pdfinfo_with_pages(3)),
            patch.object(ocr, "pdf_text_layer", return_value="x" * 300),
            patch.object(ocr, "_recognize_pdf_pages", return_value=["ok"]) as parse,
        ):
            result = ocr.recognize(Path("synthetic-searchable.pdf"), max_pdf_pages=3)
        self.assertEqual(result, ["ok"])
        parse.assert_called_once()

    def test_pdfinfo_call_uses_configured_timeout_and_rejects_invalid_count(self) -> None:
        budget = ocr.OcrBudget(pdfinfo_timeout_seconds=7)
        with patch.object(ocr, "pdfinfo_from_path", return_value={"Pages": "0"}) as info:
            with self.assertRaisesRegex(RuntimeError, "page count is invalid"):
                ocr._pdf_page_count(Path("synthetic-invalid.pdf"), budget)
        self.assertEqual(info.call_args.kwargs["timeout"], 7.0)

    def test_pdfinfo_reads_page_dimensions_for_the_raster_range(self) -> None:
        info = pdfinfo_with_pages(2)
        info["Page    1 size"] = "612 x 792 pts (letter)"
        info["Page    2 size"] = "21600 x 21600 pts"
        with patch.object(ocr, "pdfinfo_from_path", return_value=info) as query:
            page_count, sizes = ocr._pdf_page_metadata(
                Path("synthetic-mixed-size.pdf"), ocr.OcrBudget(), 80,
            )
        self.assertEqual(page_count, 2)
        self.assertEqual(sizes, [(612.0, 792.0), (21600.0, 21600.0)])
        self.assertEqual(query.call_args.kwargs["first_page"], 1)
        self.assertEqual(query.call_args.kwargs["last_page"], 80)

    def test_oversized_scanned_pdf_page_is_rejected_before_rasterization(self) -> None:
        info = {"Pages": "1", "Page    1 size": "21600 x 21600 pts"}
        with (
            patch.object(ocr, "pdfinfo_from_path", return_value=info),
            patch.object(ocr, "pdf_text_layer", return_value="short scan page"),
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            with self.assertRaises(ocr.PdfPagePixelLimitExceeded) as raised:
                ocr.recognize(Path("synthetic-oversized-page.pdf"))
        self.assertEqual(raised.exception.page, 1)
        self.assertGreater(raised.exception.pixels, ocr.DEFAULT_MAX_IMAGE_PIXELS)
        self.assertIn("странице PDF 1", raised.exception.employee_message)
        self.assertNotIn("synthetic-oversized-page.pdf", raised.exception.employee_message)
        raster.assert_not_called()

    def test_scanned_pdf_with_unknown_page_size_fails_closed_before_rasterization(self) -> None:
        with (
            patch.object(ocr, "pdfinfo_from_path", return_value={"Pages": "1"}),
            patch.object(ocr, "pdf_text_layer", return_value="short scan page"),
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            with self.assertRaises(ocr.PdfPageSizeUnavailable):
                ocr.recognize(Path("synthetic-unknown-page-size.pdf"))
        raster.assert_not_called()

    def test_pdfinfo_timeout_becomes_an_actionable_bounded_ocr_failure(self) -> None:
        with patch.object(ocr, "pdfinfo_from_path", side_effect=ocr.PDFPopplerTimeoutError("timed out")):
            with self.assertRaises(ocr.OcrProcessingTimeout) as raised:
                ocr._pdf_page_count(Path("synthetic-slow-metadata.pdf"), ocr.OcrBudget())
        self.assertIn("чтении свойств PDF", raised.exception.employee_message)

    def test_pdf_raster_timeout_is_bounded_and_reported_without_path(self) -> None:
        with patch.object(ocr, "convert_from_path", side_effect=ocr.PDFPopplerTimeoutError("timeout")) as convert:
            with self.assertRaises(ocr.OcrProcessingTimeout) as raised:
                ocr._load_pdf_pages(Path("private.pdf"), 1, 2, 300)
        self.assertIn("подготовке изображений страниц", raised.exception.employee_message)
        self.assertNotIn("private.pdf", raised.exception.employee_message)
        self.assertLessEqual(convert.call_args.kwargs["timeout"], ocr.DEFAULT_PDFINFO_TIMEOUT_SECONDS)

    def test_tesseract_timeout_is_reported_as_a_bounded_ocr_failure(self) -> None:
        page = Image.new("L", (10, 10), 255)
        with patch.object(ocr.pytesseract, "image_to_string", side_effect=RuntimeError("Tesseract process timeout")):
            with self.assertRaises(ocr.OcrProcessingTimeout) as raised:
                ocr._tesseract(page, "--psm 3", ocr.OcrBudget(tesseract_timeout_seconds=2))
        self.assertIn("распознавании страницы", raised.exception.employee_message)

    def test_expired_document_budget_prevents_starting_another_subprocess(self) -> None:
        budget = ocr.OcrBudget()
        budget._deadline = 0
        with patch.object(ocr.pytesseract, "image_to_string") as recognize:
            with self.assertRaises(ocr.OcrProcessingTimeout):
                ocr._tesseract(Image.new("L", (10, 10)), "--psm 3", budget)
        recognize.assert_not_called()

    def test_image_pixel_limit_is_checked_from_headers_before_copy(self) -> None:
        source = unittest.mock.MagicMock()
        source.__enter__.return_value = source
        source.width = 4001
        source.height = 3000
        source.n_frames = 1
        with (
            patch.object(ocr.Image, "open", return_value=source),
            patch.object(ocr.ImageOps, "exif_transpose") as transpose,
        ):
            with self.assertRaises(ocr.ImagePixelLimitExceeded) as raised:
                ocr.load_pages(Path("synthetic-large.png"))
        self.assertEqual((raised.exception.pixels, raised.exception.maximum), (12_003_000, 12_000_000))
        source.copy.assert_not_called()
        transpose.assert_not_called()

    def test_pillow_hard_image_limit_has_an_actionable_failure_state(self) -> None:
        def png_chunk(kind: bytes, payload: bytes) -> bytes:
            return (
                struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
            )

        header_only_png = (
            b"\x89PNG\r\n\x1a\n"
            + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 20_000, 10_000, 8, 2, 0, 0, 0))
            + png_chunk(b"IEND", b"")
        )
        with tempfile.TemporaryDirectory(prefix="sro-ocr-image-limit-") as directory:
            path = Path(directory) / "synthetic-oversized.png"
            path.write_bytes(header_only_png)
            with self.assertRaises(ocr.ImageDecompressionLimitExceeded) as raised:
                ocr.load_pages(path)
        self.assertIn("предел безопасного чтения", raised.exception.employee_message)
        self.assertNotIn("synthetic-oversized.png", raised.exception.employee_message)

    def test_multiframe_tiff_fails_closed_instead_of_ignoring_later_pages(self) -> None:
        source = unittest.mock.MagicMock()
        source.__enter__.return_value = source
        source.width = 100
        source.height = 100
        source.n_frames = 2
        with patch.object(ocr.Image, "open", return_value=source):
            with self.assertRaises(ocr.UnsupportedMultiFrameImage):
                ocr.load_pages(Path("synthetic-multipage.tiff"))
        source.copy.assert_not_called()

    def test_multipage_tiff_builds_complete_variants_with_blank_page_and_provenance(self) -> None:
        from sro_robot.core.extract import parse

        with tempfile.TemporaryDirectory(prefix="sro-multipage-tiff-") as directory:
            path = Path(directory) / "synthetic-act.tiff"
            self.write_tiff(path, [(32, 24, 10), (24, 32, 20), (32, 24, 30)])

            def recognize_page(image, config: str, budget: ocr.OcrBudget) -> str:
                del budget
                shade = image.getpixel((0, 0))
                if shade == 10 and config == "--psm 3":
                    return "Сопроводительный лист"
                if shade == 30 and config in {"--psm 3", "--psm 6"}:
                    return "Должник: Иванов Иван Иванович, ИНН 772881234508"
                return ""

            with (
                patch.object(ocr, "preprocess", side_effect=lambda image, scale=2: image.copy()),
                patch.object(ocr, "_tesseract", side_effect=recognize_page),
            ):
                variants = ocr.recognize(path)

            page_texts = [variant.split("\f") for variant in variants]
            self.assertTrue(all(len(pages) == 3 for pages in page_texts))
            self.assertTrue(any(pages[0].strip() == "Сопроводительный лист" for pages in page_texts))
            self.assertTrue(any(pages[1].strip() == "" for pages in page_texts))
            self.assertTrue(any("Иванов Иван Иванович" in pages[2] for pages in page_texts))
            card = parse(variants)
            self.assertEqual(card.fio_raw.value, "Иванов Иван Иванович")
            self.assertEqual(card.inn.value, "772881234508")
            self.assertEqual(card.inn.source_page, 3)

    def test_tiff_page_with_only_failed_ocr_modes_fails_without_partial_document(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sro-tiff-page-ocr-failure-") as directory:
            path = Path(directory) / "synthetic-late-ocr-failure.tiff"
            self.write_tiff(path, [(20, 20, 10), (20, 20, 20)])

            def recognize_page(image, config: str, budget: ocr.OcrBudget) -> str:
                del budget
                if image.getpixel((0, 0)) == 10:
                    return "ОПРЕДЕЛЕНИЕ Дело А99-12345/2099"
                raise ocr.pytesseract.TesseractError(1, "synthetic OCR failure")

            with (
                patch.object(ocr, "preprocess", side_effect=lambda image, scale=2: image.copy()),
                patch.object(ocr, "_tesseract", side_effect=recognize_page) as recognize,
            ):
                with self.assertRaises(ocr.TiffPageOcrFailed) as raised:
                    ocr.recognize(path)

            self.assertEqual(raised.exception.page, 2)
            self.assertIn("страницу документа 2 TIFF", raised.exception.employee_message)
            self.assertEqual(recognize.call_count, 4)

    def test_tiff_frame_limit_stops_before_processing_the_first_excess_page(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sro-tiff-frame-limit-") as directory:
            path = Path(directory) / "synthetic-over-limit.tif"
            original = self.write_tiff(path, [(12, 12, 10), (12, 12, 20), (12, 12, 30)])
            with (
                patch.object(ocr, "preprocess", side_effect=lambda image, scale=2: image.copy()),
                patch.object(ocr, "_tesseract", return_value="synthetic page") as recognize,
            ):
                with self.assertRaises(ocr.TiffFrameLimitExceeded) as raised:
                    ocr.recognize(path, max_tiff_frames=2)
            self.assertEqual((raised.exception.frames, raised.exception.maximum), (3, 2))
            self.assertIn("OCR_MAX_TIFF_FRAMES", raised.exception.employee_message)
            self.assertEqual(recognize.call_count, 4)
            self.assertEqual(path.read_bytes(), original)

    def test_blank_first_and_last_tiff_pages_remain_in_every_document_variant(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sro-tiff-blank-edges-") as directory:
            path = Path(directory) / "synthetic-blank-edges.tif"
            self.write_tiff(path, [(12, 12, 10), (12, 12, 20), (12, 12, 30)])

            def recognize_middle(image, config: str, budget: ocr.OcrBudget) -> str:
                del config, budget
                return "middle page marker" if image.getpixel((0, 0)) == 20 else ""

            with (
                patch.object(ocr, "preprocess", side_effect=lambda image, scale=2: image.copy()),
                patch.object(ocr, "_tesseract", side_effect=recognize_middle),
            ):
                variants = ocr.recognize(path)

            self.assertTrue(variants)
            self.assertTrue(all(len(variant.split("\f")) == 3 for variant in variants))
            self.assertTrue(all(not variant.split("\f")[0].strip() for variant in variants))
            self.assertTrue(all(not variant.split("\f")[2].strip() for variant in variants))

    def test_tiff_orientation_is_applied_once_and_page_size_can_change(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sro-tiff-orientation-") as directory:
            path = Path(directory) / "synthetic-oriented.tif"
            image = Image.new("L", (20, 40), 127)
            exif = Image.Exif()
            exif[274] = 6
            image.save(path, format="TIFF", exif=exif)
            image.close()
            observed_sizes = []

            def observe_page(page, budget, *, page_number, recovery_decider=None):
                del budget
                self.assertEqual(page_number, 1)
                observed_sizes.append(page.size)
                return ["synthetic oriented page"]

            with patch.object(ocr, "_recognize_tiff_page_variants", side_effect=observe_page):
                variants = ocr.recognize(path)
            self.assertEqual(observed_sizes, [(20, 40)])
            self.assertEqual(variants, ["synthetic oriented page"])

    def test_oversized_late_tiff_page_is_rejected_before_its_decode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sro-tiff-pixel-limit-") as directory:
            path = Path(directory) / "synthetic-large-late-page.tiff"
            self.write_tiff(path, [(12, 12, 10), (40, 40, 20)])
            actual_transpose = ocr.ImageOps.exif_transpose
            decoded_frames = []

            def track_decode(source, **kwargs):
                if kwargs.get("in_place"):
                    return actual_transpose(source, **kwargs)
                decoded_frames.append(source.tell())
                return actual_transpose(source, **kwargs)

            with (
                patch.object(ocr.ImageOps, "exif_transpose", side_effect=track_decode),
                patch.object(ocr, "preprocess", side_effect=lambda image, scale=2: image.copy()),
                patch.object(ocr, "_tesseract", return_value="synthetic page") as recognize,
            ):
                with self.assertRaises(ocr.TiffPagePixelLimitExceeded) as raised:
                    ocr.recognize(path, max_image_pixels=12 * 12)
            self.assertEqual((raised.exception.page, raised.exception.pixels), (2, 1600))
            self.assertIn("странице документа 2 TIFF", raised.exception.employee_message)
            self.assertEqual(decoded_frames, [0])
            self.assertEqual(recognize.call_count, 2)

    def test_tiff_inn_recovery_keeps_the_late_page_number_and_budget(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sro-tiff-inn-recovery-") as directory:
            path = Path(directory) / "synthetic-inn-late-page.tif"
            self.write_tiff(path, [(12, 12, 10), (12, 12, 20), (12, 12, 30)])
            seen = []

            def recover(image, config: str, budget: ocr.OcrBudget) -> str:
                seen.append((image.getpixel((0, 0)), config, budget))
                return "ИНН 772881234508" if image.getpixel((0, 0)) == 30 else "wrong page"

            budget = ocr.OcrBudget()
            with patch.object(ocr, "_tesseract", side_effect=recover):
                variants = ocr.recover_role_bound_inn(
                    path,
                    ["Сопроводительное письмо\f\fДолжник: Иванов Иван Иванович, ИНН 77288123450"],
                    budget=budget,
                )

            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][0:2], (30, "--psm 6"))
            self.assertIs(seen[0][2], budget)
            self.assertEqual(len(variants[0].split("\f")), 3)
            self.assertIn("ИНН 772881234508", variants[0].split("\f")[2])

    def test_tiff_timeout_and_corrupt_later_frame_return_no_partial_document(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sro-tiff-incomplete-") as directory:
            path = Path(directory) / "synthetic-late-corruption.tiff"
            original = self.write_tiff(path, [(12, 12, 10), (12, 12, 20)])
            expired = ocr.OcrBudget()
            expired._deadline = 0
            with patch.object(ocr, "_tesseract") as recognize:
                with self.assertRaises(ocr.OcrProcessingTimeout):
                    ocr.recognize(path, budget=expired)
            recognize.assert_not_called()
            self.assertEqual(path.read_bytes(), original)

            actual_transpose = ocr.ImageOps.exif_transpose

            def fail_second_frame(source, **kwargs):
                if kwargs.get("in_place"):
                    return actual_transpose(source, **kwargs)
                if source.tell() == 1:
                    raise OSError("synthetic corrupt frame")
                return actual_transpose(source, **kwargs)

            with (
                patch.object(ocr.ImageOps, "exif_transpose", side_effect=fail_second_frame),
                patch.object(ocr, "preprocess", side_effect=lambda image, scale=2: image.copy()),
                patch.object(ocr, "_tesseract", return_value="first page"),
            ):
                with self.assertRaisesRegex(OSError, "synthetic corrupt frame"):
                    ocr.recognize(path)
            self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
