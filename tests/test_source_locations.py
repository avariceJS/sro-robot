from __future__ import annotations

import unittest
from contextlib import nullcontext
from unittest.mock import patch
from PIL import Image
from sro_robot.core import ocr
from sro_robot.core.extract import parse_file

from sro_robot.core.source_locations import SourceLocationCollector, words_from_tsv


TSV = """level\tpage_num\tleft\ttop\twidth\theight\tconf\ttext
1\t1\t0\t0\t100\t30\t-1\t
5\t1\t20\t10\t30\t10\t96\tДело
5\t1\t55\t10\t25\t10\t90\t123
"""


class SourceLocationTests(unittest.TestCase):
    def test_tesseract_caption_binds_selected_inset_without_another_pass(self):
        budget = ocr.OcrBudget()
        budget.photo_locations = locations = SourceLocationCollector()
        with Image.new("L", (125, 50)) as image, patch.object(
            ocr, "_tesseract_with_source", side_effect=[("Дело 123\n", TSV), ("Дело 123\n", "")],
        ) as read:
            first, second = ocr._caption_layouts(image, budget, left=25, layouts=(4, 6))
        self.assertEqual(read.call_count, 2)
        self.assertEqual(first, second)
        scope = locations.photo_scope([first, second], offset=2)
        box, = scope.boxes_for_span(2, 5, 8)
        self.assertAlmostEqual(box["x"], (25 + 55) / 125)
        self.assertAlmostEqual(box["y"], 10 / 50)
        self.assertAlmostEqual(box["width"], 25 / 125)
        self.assertAlmostEqual(box["height"], 10 / 50)
        self.assertEqual(scope.boxes_for_span(3, 5, 8), [])

    def test_recovered_identifier_preserves_oriented_photo_and_late_pdf_page(self):
        budget = ocr.OcrBudget()
        budget.photo_turn = 90
        locations = SourceLocationCollector()
        tsv = TSV.replace("Дело", "ИНН")
        with patch.object(ocr, "load_pages", return_value=[Image.new("L", (100, 30))]), \
                patch.object(ocr, "_tesseract_with_source", return_value=("ИНН 123", tsv)) as read:
            self.assertEqual(ocr.recover_role_bound_inn(
                "test.png", ["ИНН"], budget=budget, source_location_collector=locations,
            ), ["ИНН 123"])
        read.assert_called_once()
        box, = locations.boxes_for_span(1, 4, 7)
        self.assertAlmostEqual(box["x"], 1 - 20 / 30)
        self.assertAlmostEqual(box["y"], .55)
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(2, [(72, 72)] * 2)),
            patch.object(ocr, "pdf_text_layer", return_value="\f\f"),
            patch.object(ocr, "_load_pdf_pages", return_value=[Image.new("L", (100, 30))]),
            patch.object(ocr, "_tesseract_with_source", return_value=("ИНН 123", tsv)) as read,
        ):
            text, = ocr.recover_role_bound_inn(
                "scan.pdf", ["титул\fИНН"], dpi=200, source_location_collector=locations, output_index=2,
            )
        read.assert_called_once()
        start = text.index("123")
        result, = locations.boxes_for_span(2, start, start + 3)
        self.assertEqual(result["page"], 2)
        self.assertAlmostEqual(result["x"], .55)
        self.assertEqual(locations.boxes_for_span(1, 4, 7), [box])

    def test_pdf_layout_keeps_leading_space_page_offsets_and_physical_line_order(self):
        collector = SourceLocationCollector()
        text = "  Header\nLeft Right\n\f\nSecond"
        xml = '''<html><body><page width="100" height="100">
          <word xMin="5" yMin="5" xMax="40" yMax="10">Header</word>
          <word xMin="55" yMin="20" xMax="85" yMax="25">Right</word>
          <word xMin="5" yMin="20" xMax="30" yMax="25">Left</word>
          </page><page width="100" height="100">
          <word xMin="5" yMin="5" xMax="40" yMax="10">Second</word>
          </page></body></html>'''
        collector.record_pdf_text(0, text, xml)
        normalized = text.replace("  ", " ")
        for value, page in (("Header", 1), ("Left", 1), ("Right", 1), ("Second", 2)):
            start = normalized.index(value)
            boxes = collector.boxes_for_span(0, start, start + len(value))
            self.assertEqual(len(boxes), 1)
            self.assertEqual(boxes[0]["page"], page)

    def test_rotated_pdf_matches_repeated_words_in_reading_order(self):
        collector = SourceLocationCollector()
        text = "Repeat First\nRepeat Second"
        xml = """<html><page width="300" height="200">
          <word xMin="119" yMin="35" xMax="130" yMax="90">Second</word>
          <word xMin="159" yMin="35" xMax="170" yMax="80">First</word>
          <word xMin="119" yMin="5" xMax="130" yMax="30">Repeat</word>
          <word xMin="159" yMin="5" xMax="170" yMax="30">Repeat</word>
          </page></html>"""
        collector.record_pdf_text(0, text, xml, page_rotations={1: 90})
        self.assertEqual(collector.boxes_for_span(0, 0, 6)[0]["x"], 159 / 200)
        second = text.rindex("Repeat")
        self.assertEqual(collector.boxes_for_span(0, second, second + 6)[0]["x"], 119 / 200)
        collector.record_pdf_text(1, "Repeat Second\nRepeat First", xml, page_rotations={1: 90})
        self.assertEqual(collector.boxes_for_span(1, 0, 6), [])

    def test_word_without_usable_geometry_does_not_take_later_repeated_word(self):
        collector = SourceLocationCollector()
        text = "Repeat Repeat"
        xml = """<html><page width="300" height="200">
          <word xMin="130" yMin="-1" xMax="137" yMax="15">Repeat</word>
          <word xMin="130" yMin="25" xMax="137" yMax="40">Repeat</word>
          </page></html>"""
        collector.record_pdf_text(0, text, xml, page_rotations={1: 90})
        self.assertEqual(collector.boxes_for_span(0, 0, 6), [])
        self.assertEqual(collector.boxes_for_span(0, 7, 13)[0]["y"], 25 / 300)
        tsv = ("left\ttop\twidth\theight\tconf\ttext\n"
               "-1\t10\t12\t10\t90\tRepeat\n"
               "25\t10\t12\t10\t90\tRepeat\n")
        word, = words_from_tsv(tsv, text, page_size=(100, 100))
        self.assertEqual((word.start, word.end), (7, 13))

    def test_maps_tsv_words_to_parser_normalized_text_and_unit_boxes(self):
        words = words_from_tsv(TSV, "\tДело\u00a0 123\n", page_size=(100, 50))
        self.assertEqual([(word.start, word.end) for word in words], [(1, 5), (6, 9)])
        self.assertEqual(words[0].as_dict(), {
            "page": 1, "x": 0.2, "y": 0.2, "width": 0.3, "height": 0.2,
        })

    def test_binds_only_words_overlapping_exact_source_span(self):
        collector = SourceLocationCollector()
        collector.record_variant(2, [("Дело 123", TSV, (100, 50))])
        self.assertEqual(collector.boxes_for_span(2, 5, 8), [{
            "page": 1, "x": 0.55, "y": 0.2, "width": 0.25, "height": 0.2,
        }])
        self.assertEqual(collector.boxes_for_span(1, 0, 9), [])

    def test_native_decision_highlights_keep_the_masthead_and_declared_issue_date(self):
        court = "Суд по интеллектуальным правам"
        lines = (
            " " * 24 + court, "РЕШЕНИЕ",
            "10 февраля 2026 года              Дело № СИП-999/2026",
            "Резолютивная часть решения объявлена 9 февраля 2026 года.",
            "Полный текст решения изготовлен 10 февраля 2026 года.",
            f"{court} в составе судьи.", "Рассмотрел заявление.", "УСТАНОВИЛ:",
            "В другом споре решение вынес Арбитражный суд Учебной области.",
        )
        card, text = self._native_layout_card(lines)
        for field, literal, count, y in ((card.court, court, 4, .1),
                                         (card.doc_date, "10 февраля 2026", 3, .5)):
            self.assertEqual(text[field.source_start:field.source_end], literal)
            self.assertEqual(len(field.source_boxes), count)
            self.assertEqual({box["y"] for box in field.source_boxes}, {y})

    def test_existing_full_text_decision_date_uses_original_layout_for_boxes(self):
        court = "Арбитражный суд Учебной области"
        lines = (
            " " * 24 + court, "РЕШЕНИЕ",
            "10 февраля 2026 года              Дело № А99-999/2026",
            "Резолютивная часть решения объявлена 9 февраля 2026 года.",
            "Полный текст решения изготовлен 10 февраля 2026 года.",
            f"{court} в составе судьи.", "Рассмотрев заявление.", "УСТАНОВИЛ:",
            "Должник: Тестов Иван Иванович (ИНН 990000000041).",
        )
        card, text = self._native_layout_card(lines)
        date = card.doc_date
        self.assertEqual((date.value, date.source), ("10.02.2026", "act_caption_date"))
        self.assertNotEqual(card.court.source, "act_caption_court")
        self.assertEqual(text[date.source_start:date.source_end], "10 февраля 2026")
        self.assertEqual(len(date.source_boxes), 3)
        self.assertEqual({box["y"] for box in date.source_boxes}, {.5})

    def test_former_surname_and_wrapped_practitioner_keep_debtor_sources_together(self):
        card, _ = self._native_layout_card((
            "РЕШЕНИЕ", "Дело № А99-999/2026",
            "Иванова (Петрова) Анна Сергеевна (ИНН 772881234508,",
            "СНИЛС 112-233-445 95, адрес регистрации: г. Тула,",
            "ул. Лесная, д. 12/3, кв.4)",
            "Утвердить финансовым управляющим должника арбитражного управляющего",
            "Сидорова Ивана Петровича (ИНН 500100732259).",
        ))
        self.assertIsNone(card.fio_raw.value)
        suggestion, = card.review_suggestions
        fields = suggestion["fields"]
        for key, value, x in (
            ("last_name", "Иванова", .1), ("first_name", "Анна", .3),
            ("middle_name", "Сергеевна", .4), ("inn", "772881234508", .6),
        ):
            self.assertEqual(fields[key]["value"], value)
            box, = fields[key]["source_boxes"]
            self.assertEqual((box["page"], box["x"], box["y"]), (1, x, .3))
        self.assertIn("address", suggestion["copyable_fields"])
        self.assertEqual(fields["address"]["value"], "г. Тула, ул. Лесная, д. 12/3, кв.4")
        self.assertEqual([box["y"] for box in fields["address"]["source_boxes"]], [.4] * 2 + [.5] * 5)

    def _native_layout_card(self, lines):
        text = "\n".join(lines) + "\n\f"
        words = []
        for line_index, line in enumerate(lines, start=1):
            y = line_index * 10
            for column, word in enumerate(line.split(), start=1):
                x = column * 10
                words.append(f'<word xMin="{x}" yMin="{y}" xMax="{x + 5}" yMax="{y + 3}">{word}</word>')
        xml = '<page width="100" height="100">' + ''.join(words) + '</page>'

        def recognize(_path, **options):
            options["budget"].text_layer_pages.add(1)
            options["source_location_collector"].record_pdf_text(0, text, f"<html>{xml}</html>")
            return [text]

        with patch("sro_robot.core.ocr.recognize", side_effect=recognize):
            return parse_file("synthetic-composition.pdf"), text

    def test_rotated_ocr_boxes_map_back_to_decoded_photo(self):
        tsv = "level\tleft\ttop\twidth\theight\tconf\ttext\n5\t70\t10\t20\t20\t96\tДело\n"
        for rotation, expected in (
            (90, (0.1, 0.1, 0.2, 0.2)),
            (180, (0.1, 0.7, 0.2, 0.2)),
            (270, (0.7, 0.7, 0.2, 0.2)),
        ):
            collector = SourceLocationCollector()
            collector.record_variant(0, [("Дело", tsv, (100, 100))], rotations=[rotation])
            box = collector.boxes_for_span(0, 0, 4)[0]
            for key, value in zip(("x", "y", "width", "height"), expected):
                self.assertAlmostEqual(box[key], value)

    def test_parse_file_attaches_geometry_from_same_recognition_result(self):
        text = "Дело № А99-123/2099"
        tsv = "level\tleft\ttop\twidth\theight\tconf\ttext\n5\t20\t10\t50\t10\t96\tА99-123/2099\n"
        def recognize(_path, **options):
            options["source_location_collector"].record_variant(0, [(text, tsv, (100, 50))])
            return [text]
        with patch("sro_robot.core.ocr.recognize", side_effect=recognize):
            card = parse_file("synthetic.png")
        self.assertEqual(card.case_number.value, "А99-123/2099")
        self.assertEqual(card.case_number.source_boxes, [{
            "page": 1, "x": 0.2, "y": 0.2, "width": 0.5, "height": 0.2,
        }])

    def test_scratch_png_preserves_pixels_dpi_and_options_then_cleans_up(self):
        from pathlib import Path
        image = Image.linear_gradient("L").resize((40, 60))
        options = {"dpi": (300, 300), "compress_level": 6}
        image.encoderinfo = options
        seen = []
        def run(input_filename, output, *_args, **_kwargs):
            seen.extend((Path(input_filename), Path(output)))
            with Image.open(input_filename) as decoded:
                self.assertEqual(decoded.format, "PNG")
                self.assertEqual(decoded.tobytes(), image.tobytes())
                self.assertEqual(decoded.mode, image.mode)
                self.assertEqual(decoded.size, image.size)
                self.assertAlmostEqual(decoded.info["dpi"][0], 300, places=1)
            self.assertEqual(image.encoderinfo["compress_level"], 0)
        try:
            with (
                patch("sro_robot.core.ocr.pytesseract.pytesseract.run_tesseract", side_effect=run) as invoke,
                patch("sro_robot.core.ocr.pytesseract.pytesseract._read_output", side_effect=["synthetic text", "synthetic TSV"]),
            ):
                self.assertEqual(ocr._tesseract_with_source(image, "--psm 3", None),
                                 ("synthetic text", "synthetic TSV"))
            invoke.assert_called_once()
            self.assertIs(image.encoderinfo, options)
            self.assertTrue(seen)
            self.assertTrue(all(not path.exists() for path in seen))
        finally:
            image.close()

    def test_timed_out_scratch_encoding_restores_caller_and_removes_files(self):
        from pathlib import Path
        image = Image.new("L", (40, 60), 255)
        seen = []
        def fail(input_filename, *_args, **_kwargs):
            seen.append(Path(input_filename))
            raise RuntimeError("Tesseract process timeout")
        try:
            with patch("sro_robot.core.ocr.pytesseract.pytesseract.run_tesseract", side_effect=fail):
                with self.assertRaises(ocr.OcrProcessingTimeout):
                    ocr._tesseract_with_source(image, "--psm 3", None)
            self.assertFalse(hasattr(image, "encoderinfo"))
            self.assertTrue(all(not path.exists() for path in seen))
        finally:
            image.close()

    def test_text_only_scratch_encoder_restores_options_after_failure(self):
        image = Image.new("L", (8, 8), 255)
        options = {"compress_level": 6}
        image.encoderinfo = options
        def fail(_image, **_kwargs):
            self.assertEqual(_image.encoderinfo["compress_level"], 0)
            raise RuntimeError("Tesseract process timeout")
        try:
            with patch.object(ocr.pytesseract, "image_to_string", side_effect=fail):
                with self.assertRaises(ocr.OcrProcessingTimeout):
                    ocr._tesseract(image, "--psm 3", None)
            self.assertIs(image.encoderinfo, options)
        finally:
            image.close()

    def test_scratch_encoder_keeps_non_png_and_alpha_behavior(self):
        original = Image.new("RGB", (8, 8), "black")
        original.format = "JPEG"
        options = {"quality": 95}
        original.encoderinfo = options
        try:
            with ocr._temporary_ocr_encoder(original):
                self.assertIs(original.encoderinfo, options)
            self.assertIs(original.encoderinfo, options)
        finally:
            original.close()
        image = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
        def run(input_filename, *_args, **_kwargs):
            with Image.open(input_filename) as decoded:
                self.assertEqual(decoded.mode, "RGB")
                self.assertEqual(decoded.getpixel((0, 0)), (255, 255, 255))
        try:
            with (
                patch("sro_robot.core.ocr.pytesseract.pytesseract.run_tesseract", side_effect=run),
                patch("sro_robot.core.ocr.pytesseract.pytesseract._read_output", return_value="synthetic"),
            ):
                self.assertEqual(ocr._tesseract_with_source(image, "--psm 3", None),
                                 ("synthetic", "synthetic"))
            self.assertFalse(hasattr(image, "encoderinfo"))
        finally:
            image.close()

    def test_bitmap_scratch_preserves_pixels_zero_dpi_and_caller_state(self):
        for mode in ("L", "RGB"):
            with self.subTest(mode=mode):
                image = Image.linear_gradient("L").resize((41, 63)).convert(mode)
                def run(input_filename, *_args, **_kwargs):
                    with Image.open(input_filename) as decoded:
                        self.assertEqual(decoded.format, "BMP")
                        self.assertEqual(decoded.convert(mode).tobytes(), image.tobytes())
                        self.assertEqual(decoded.size, image.size)
                        from pathlib import Path
                        import struct
                        self.assertEqual(struct.unpack_from("<ii", Path(input_filename).read_bytes(), 38), (0, 0))
                try:
                    with (
                        patch("sro_robot.core.ocr.pytesseract.pytesseract.run_tesseract", side_effect=run),
                        patch("sro_robot.core.ocr.pytesseract.pytesseract._read_output", return_value="synthetic"),
                    ):
                        ocr._tesseract_with_source(image, "--psm 3", None)
                    self.assertIsNone(image.format)
                    self.assertFalse(hasattr(image, "encoderinfo"))
                finally:
                    image.close()

    def test_color_key_transparency_keeps_png_transport(self):
        for mode, transparent in (("L", 0), ("RGB", (0, 0, 0))):
            with self.subTest(mode=mode):
                image = Image.new(mode, (8, 8), "black")
                image.info["transparency"] = transparent
                def run(input_filename, *_args, **_kwargs):
                    with Image.open(input_filename) as decoded:
                        self.assertEqual(decoded.format, "PNG")
                        self.assertEqual(decoded.info["transparency"], transparent)
                try:
                    with (
                        patch("sro_robot.core.ocr.pytesseract.pytesseract.run_tesseract", side_effect=run),
                        patch("sro_robot.core.ocr.pytesseract.pytesseract._read_output", return_value="synthetic"),
                    ):
                        ocr._tesseract_with_source(image, "--psm 3", None)
                    self.assertFalse(hasattr(image, "encoderinfo"))
                finally:
                    image.close()

    def test_missing_tsv_keeps_text_without_second_tesseract_process(self):
        with (
            patch("sro_robot.core.ocr.pytesseract.pytesseract.save", return_value=nullcontext(("/synthetic", "/synthetic.png"))),
            patch("sro_robot.core.ocr.pytesseract.pytesseract.run_tesseract") as run,
            patch("sro_robot.core.ocr.pytesseract.pytesseract._read_output", side_effect=["Дело 123", OSError("missing tsv")]),
        ):
            self.assertEqual(ocr._tesseract_with_source(Image.new("L", (1, 1)), "--psm 3", None), ("Дело 123", ""))
        run.assert_called_once()
        self.assertIn("txt tsv", run.call_args.args)
        self.assertIn("--psm 3", run.call_args.kwargs["config"])

    def test_name_component_boxes_do_not_include_other_names_or_old_surname(self):
        text = "Ивановой (Петровой) Анны Сергеевны"
        tsv = "level\tleft\ttop\twidth\theight\tconf\ttext\n" + "".join(
            f"5\t{index * 20}\t10\t18\t10\t96\t{word}\n"
            for index, word in enumerate(text.split())
        )
        collector = SourceLocationCollector()
        collector.record_variant(0, [(text, tsv, (100, 50))])
        full = collector.boxes_for_span(0, 0, len(text))
        self.assertEqual(len(full), 4)
        for attr, word_index in (("last_name", 0), ("first_name", 2), ("middle_name", 3)):
            self.assertEqual(collector.boxes_for_field(attr, 0, 0, len(text)), [full[word_index]])
        self.assertEqual(collector.boxes_for_field("fio_raw", 0, 0, len(text)), full)
        self.assertEqual(collector.boxes_for_field("last_name", 0, 0, len("Ивановой")), [full[0]])
        self.assertEqual(collector.boxes_for_field("last_name", 0, 0, len("Ивановой (Петровой)")), [])


    def test_invalid_or_unmatched_tsv_does_not_invent_locations(self):
        self.assertEqual(words_from_tsv(TSV, "unrelated text", page_size=(100, 50)), [])
        self.assertEqual(words_from_tsv(TSV, "Дело 123", page_size=(0, 50)), [])


if __name__ == "__main__":
    unittest.main()
