import json
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

from app.services.artifacts import render_photo_page
from app.services.fields import review_fields
from sro_robot.core import ocr, photo_rescan
from sro_robot.core.models import DebtorCard, Field, card_to_fields
from sro_robot.core.office_photo import _review_person
from sro_robot.core.source_locations import SourceLocationCollector, vision_words
from sro_robot.core.validators import valid_inn


class PhotoPersonReviewTests(unittest.TestCase):
    case = "А99-1111/2025"
    address = "г. Учебный, ул. Синтетическая, д. 4"
    identities = [f"{i:012d}" for i in range(100, 999) if valid_inn(f"{i:012d}")]

    def reading(self, identifier, role="заявление гражданина", address=None):
        return (f"Дело № {self.case}\n{role} Иванова Ивана Ивановича "
                f"(12.01.1980 года рождения, ИНН {identifier}, "
                f"адрес регистрации: {address or self.address})")

    def form(self, readings, **known):
        card = DebtorCard(case_number=Field(self.case, .9), **{k: Field(v, .9) for k, v in known.items()})
        _review_person(card, [], readings)
        data = card_to_fields(card)
        data["_review_suggestions_v1"] = card.review_suggestions
        task = SimpleNamespace(recognized=data, values={}, scenario="person_card")
        return {f.attr: f.value for f in review_fields(task)}

    def test_reads_suggest_the_whole_address_and_its_kind(self):
        reading = self.reading(self.identities[0])
        form = self.form([reading, reading + "."])
        self.assertEqual(form["address"], self.address)
        self.assertEqual(form["address_kind"], "registration")
        self.assertEqual(form["inn"], self.identities[0])
        self.assertNotIn("snils", form)

    def test_review_uses_only_the_selected_photo_read_for_inn_and_wrapped_address(self):
        reading = self.reading(self.identities[0], address=self.address.replace(" ул.", "\nул."))
        budget = ocr.OcrBudget()
        budget.photo_locations = locations = SourceLocationCollector()
        # The same biography appears in both reading orders and in two crops.
        # The earlier text-only variant must never supply offsets for them.
        parts = []
        for y in (.2, .3, .4, .5):
            tokens = [[word, .2, y + .1 * line, .06, .02]
                      for line, text in enumerate(reading.splitlines()) for word in text.split()]
            parts.extend([reading, json.dumps(tokens)])
        with patch.object(photo_rescan, "_read_vision", return_value="\f".join(parts) + "\f") as read:
            readings = photo_rescan._vision_readings(
                ("helper",), "page", ("left", "right"), budget, "test",
                [(0, 0, .4, 1), (.4, 0, 1, .6)],
            )
        self.assertEqual(read.call_count, 1)
        self.assertEqual(read.call_args.args[1], "page-words")
        for index in (0, 1, 2, 3):
            card = DebtorCard(case_number=Field(self.case, .9))
            _review_person(card, [f"Дело № {self.case}"], [readings[index], readings[(index + 1) % 4]], locations)
            data = card_to_fields(card)
            data["_review_suggestions_v1"] = card.review_suggestions
            task = SimpleNamespace(recognized=json.loads(json.dumps(data)), values={}, scenario="person_card")
            fields = {f.attr: f for f in review_fields(task)}
            self.assertEqual(fields["inn"].value, self.identities[0])
            self.assertEqual(fields["address"].value, self.address)
            self.assertEqual(fields["address"].evidence_status, "uncertain")
            inn, = fields["inn"].source_boxes
            self.assertAlmostEqual(inn["x"], .08 if index < 2 else .52)
            self.assertAlmostEqual(inn["y"], (.3 + index * .1) * (1 if index < 2 else .6))
            address = fields["address"].source_boxes
            self.assertEqual(len(address), len(self.address.split()))
            self.assertEqual(len({word["y"] for word in address}), 2)
            self.assertTrue(all(word["x"] == inn["x"] for word in address))

    def test_incomplete_vision_geometry_preserves_text_without_borrowing_a_repeat(self):
        self.assertEqual(vision_words("дом дом", [["дом", .1, .2, .3, .1]]), [])
        self.assertEqual(vision_words("дом", [["дом", .9, .2, .3, .1]]), [])
        word, = vision_words("дом дом", [["дом"], ["дом", .1, .2, .3, .1]])
        self.assertEqual((word.start, word.end), (4, 7))
        text = self.reading(self.identities[0])
        budget = ocr.OcrBudget()
        budget.photo_locations = locations = SourceLocationCollector()
        with patch.object(photo_rescan, "_read_vision", return_value=text + "\f{\f"):
            readings = photo_rescan._vision_readings(("helper",), "text", ("photo",), budget,
                                                     "test", [(0, 0, 1, 1)])
        self.assertEqual(readings, [text])
        card = DebtorCard(case_number=Field(self.case, .9))
        _review_person(card, [], [*readings, text + "."], locations)
        fields = card.review_suggestions[0]["fields"]
        self.assertEqual(fields["inn"]["value"], self.identities[0])
        self.assertEqual(fields["inn"]["source_boxes"], [])
        self.assertEqual(fields["address"]["source_boxes"], [])

    def test_explicit_debtor_filing_can_close_an_inline_biography(self):
        identifier = self.identities[0]
        reading = ("Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
                   f"Дело № {self.case}\n03 декабря 2025 года\n"
                   "Ознакомившись с заявлением должника Иванова Ивана Ивановича, 12.01.1980 г. р., "
                   f"место рождения: г. Учебный, ИНН {identifier}, СНИЛС 123-456-789-64, "
                   f"адрес регистрации: {self.address}, о несостоятельности (банкротстве) гражданина,\n"
                   "Установил:\nЗаявление принято.")
        expected = self.form([reading, reading + "."])
        self.assertEqual(expected["last_name"], "Иванов")
        self.assertEqual(expected["inn"], identifier)
        self.assertNotIn("snils", expected)
        self.assertEqual(expected["address"], self.address)
        for unsafe in (
            reading.replace("с заявлением должника", "с заявлением кредитора"),
            reading.replace("Ознакомившись", "Ранее по другому делу приводится решение:\nОзнакомившись"),
            reading.replace("Ознакомившись", "Установил:\nВ приложении изложены обстоятельства.\nОзнакомившись"),
            reading.replace("Ознакомившись", "Определил:\nПриложить к акту материалы.\nОзнакомившись"),
            reading.replace("Ознакомившись", "У С Т А Н О В И Л:\nСуд рассмотрел иное заявление.\nОзнакомившись"),
            reading.replace("Ознакомившись", "О П Р Е Д Е Л И Л:\nСуд приобщил материалы.\nОзнакомившись"),
            reading.replace("\nОзнакомившись", "\f\nОзнакомившись"),
            reading.replace("банкротстве) гражданина,", "банкротстве) гражданина Петрова Петра Петровича,"),
            reading.replace("банкротстве) гражданина,", "банкротстве) гражданки,"),
            reading.replace(", ИНН", ", реквизиты его отца, ИНН"),
            reading.replace("г. Учебный, ИНН", "г. Учебный сведения об отце, ИНН"),
            reading.replace(", адрес регистрации", ", сведения об отце, адрес регистрации"),
            reading + "\nДело № А99-2222/2025",
        ):
            self.assertFalse(self.form([unsafe, unsafe + "."])["last_name"])
        disputed = reading.replace(f"ИНН {identifier}", f"ИНН {identifier}, ИНН {self.identities[1]}")
        self.assertFalse(self.form([reading, reading + ".", disputed])["last_name"])
        card = DebtorCard(case_number=Field(self.case, .9))
        _review_person(card, ["А99-2222/2025\nБез текста."], [reading, reading + "."])
        self.assertFalse(card.review_suggestions)

    def test_untyped_address_does_not_imply_residence_or_registration(self):
        reading = self.reading(self.identities[0]).replace("адрес регистрации:", "адрес:")
        form = self.form([reading, reading + "."])
        self.assertEqual(form["address"], self.address)
        self.assertFalse(form["address_kind"])

    def test_single_read_or_other_actor_cannot_supply_a_person(self):
        reading = self.reading(self.identities[0])
        manager = self.reading(self.identities[0], role="финансового управляющего")
        punctuated_manager = self.reading(self.identities[0], role="от финансового управляющего,").replace(
            "года рождения, ИНН", "года рождения, место рождения: г. Учебный, ИНН")
        for reads in ([reading], [manager, manager], [punctuated_manager] * 2, ['«' + reading + '»'] * 2):
            with self.subTest(count=len(reads)):
                self.assertFalse(self.form(reads)["address"])

    def test_biography_cannot_cross_a_page_case_or_explicit_debtor(self):
        reading = self.reading(self.identities[0])
        for primary, candidate in (
            (["Должник: Петров Петр Петрович"], reading),
            ([f"Дело № {self.case} и дело № А99-2222/2025"], reading),
            ([], reading.replace("\n", "\f", 1)),
            ([], reading.replace("\n", "\nВ другом деле ранее суд указал:\n", 1)),
        ):
            card = DebtorCard(case_number=Field(self.case, .9))
            _review_person(card, primary, [candidate, candidate + "."])
            self.assertFalse(card.review_suggestions)

    def test_bankruptcy_request_requires_the_same_named_filer_and_full_tax_id_in_the_court_caption(self):
        identifier, other = self.identities[:2]
        case = f"Дело № {self.case}\n"
        caption = (case + f"Рассмотрев заявление Иванова Ивана Ивановича ИНН {identifier}, "
                   "о признании его несостоятельным (банкротом),\nУСТАНОВИЛ:\n")
        reading = (case + "Заявитель просит:\n- признать несостоятельным (банкротом) Иванова Ивана Ивановича "
                   f"(12.01.1980 года рождения, место рождения: г. Учебный, ИНН {identifier}, "
                   f"адрес регистрации: {self.address})")
        for primary, candidate, allowed in (
            (caption, reading, True),
            (caption + "Упомянут также А99-2222/2025.", reading, True),
            (caption.replace("Рассмотрев", "Суд установил:\nРассмотрев"), reading, False),
            (caption.replace("Рассмотрев", "Суд определил:\nРассмотрев"), reading, False),
            (caption.replace(identifier, other), reading, False),
            (caption.replace("Иванова Ивана", "Петрова Петра"), reading, False),
            (caption, reading.replace("Заявитель просит", "В другом деле ранее суд указал:\nЗаявитель просит"), False),
            (caption, reading.replace("признать несостоятельным (банкротом)", "считать участником"), False),
        ):
            card = DebtorCard(case_number=Field(self.case, .9))
            _review_person(card, [primary], [candidate, candidate + "."])
            self.assertEqual(bool(card.review_suggestions), allowed)

        card = DebtorCard(case_number=Field(self.case, .9))
        for disputed in (reading.replace(identifier, other),
                         reading.replace(identifier, f"{identifier}, ИНН {other}")):
            _review_person(card, [caption], [reading, reading + ".", disputed])
            self.assertFalse(card.review_suggestions)
        ordinary = self.reading(identifier).replace(f"ИНН {identifier}, ", "")
        _review_person(card, [caption], [reading, ordinary])
        self.assertFalse(card.review_suggestions)

    def test_conflicting_homonym_ids_withhold_even_the_shared_address(self):
        reads = [self.reading(identifier) for identifier in self.identities[:2]]
        self.assertFalse(self.form(reads)["address"])
        self.assertFalse(self.form([reads[0]] * 2, inn=self.identities[1])["address"])

    def test_conflicting_postal_components_cannot_supply_the_kind(self):
        reads = [self.reading(self.identities[0], address=self.address + suffix) for suffix in ("/1", "/2")]
        form = self.form(reads)
        self.assertFalse(form["address"])
        self.assertFalse(form["address_kind"])


class PhotoPreviewTests(unittest.TestCase):
    def test_rotated_spread_returns_two_different_pages(self):
        with Image.new("RGB", (1000, 640), "white") as photo, BytesIO() as raw:
            draw = ImageDraw.Draw(photo)
            for x0, y0, step in ((95, 75, 27), (555, 86, 29)):
                for y in range(y0, 560, step):
                    for x in range(x0, x0 + 365, 18):
                        draw.rectangle((x, y, x + 13, y + 8), fill="#252525")
            with photo.transpose(Image.Transpose.ROTATE_90) as sideways:
                sideways.save(raw, format="PNG")
            content = raw.getvalue()
        pages = [render_photo_page(content, ".png", n, 2_000_000, turn=90) for n in (1, 2)]
        self.assertNotEqual(pages[0][0], pages[1][0])
        widths = []
        for data, mime, count, split in pages:
            self.assertEqual((mime, count), ("image/jpeg", 2))
            with Image.open(BytesIO(data)) as page:
                self.assertEqual(page.height, 640)
                widths.append(page.width)
        self.assertEqual(sum(widths), 1000)
        self.assertEqual([page[3] for page in pages], [widths[0] / 1000] * 2)
        with self.assertRaises(IndexError):
            render_photo_page(content, ".png", 3, 2_000_000, turn=90)

    def test_single_photo_keeps_original_and_has_no_second_page(self):
        with Image.new("RGB", (300, 450), "white") as image, BytesIO() as raw:
            image.save(raw, format="PNG")
            content = raw.getvalue()
        self.assertEqual(render_photo_page(content, ".png", 1, 200_000), (content, "image/png", 1, None))
        with self.assertRaises(IndexError):
            render_photo_page(content, ".png", 2, 200_000)


class CorporatePhotoReviewTests(unittest.TestCase):
    caption = ("Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\nДело № А99-1111/2025\n"
               "5 мая 2025 года\nпо делу о банкротстве закрытого акционерного общества «Учебное»\n")

    def test_company_case_selects_review_form_without_assigning_name_or_identifiers(self):
        from sro_robot.core.entity_extract import EntityDebtorCard
        from sro_robot.core.office_photo import _corporate_case_caption

        card = DebtorCard(case_number=Field("А99-1111/2025", .8))
        result = _corporate_case_caption(card, [], [self.caption, self.caption + "."])
        self.assertIsInstance(result, EntityDebtorCard)
        self.assertEqual(result.entity_kind.value, "legal_entity")
        self.assertEqual(result.legal_form.value, "закрытого акционерного общества")
        self.assertEqual(self.caption[result.legal_form.source_start:result.legal_form.source_end],
                         result.legal_form.value)
        self.assertFalse(result.legal_name.value)
        self.assertFalse(result.inn.value)
        self.assertFalse(result.ogrn.value)
        for other in (self.caption.replace("закрытого акционерного общества", "гражданина"),
                      self.caption.replace("по делу", "УСТАНОВИЛ:\nпо делу"),
                      self.caption.replace("по делу", "«\nпо делу"),
                      self.caption.replace("1111", "1112")):
            self.assertIs(_corporate_case_caption(card, [], [self.caption, other]), card)


class AppointmentNameReviewTests(unittest.TestCase):
    def test_explicit_debtor_fills_only_empty_name_fields(self):
        from sro_robot.core.office_photo import _review_event_name

        case = "А99-1111/2025"
        text = (f"Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\nДело № {case}\n"
                "5 мая 2025 года\nДело о банкротстве.\nДолжник: Иванов Иван Иванович\n")
        card = DebtorCard(case_number=Field(case, .8))
        card.appointment_evidence = {"source": "appointment-photo:v1", "fields": {
            "case_number": {"value": case}, "debtor_name": {"source": "appointment:spread",
                                                            "value": "Иванов Иван Иванович"}}}
        _review_event_name(card, [], [text])
        self.assertFalse(card.review_suggestions)
        _review_event_name(card, [], [text, text.replace("Иванов Иван", "Петров Петр")])
        self.assertFalse(card.review_suggestions)
        foreign = text.replace("Иванов Иван", "Петров Петр")
        _review_event_name(card, [foreign], [text, text + "."])
        self.assertFalse(card.review_suggestions)
        _review_event_name(card, [], [text, text + ".", text + "Должник: Петров Петр Петрович"])
        self.assertFalse(card.review_suggestions)
        _review_event_name(card, [], [text, text + "\n"])
        self.assertFalse(card.review_suggestions)
        second_page = text.replace("Должник:", "\fДолжник:")
        _review_event_name(card, [], [second_page, second_page + "."])
        self.assertFalse(card.review_suggestions)
        _review_event_name(card, [], [text, text + "."])
        self.assertEqual(len(card.review_suggestions), 1)
        fields = card.review_suggestions[0]["fields"]
        self.assertEqual(fields["last_name"]["value"], "Иванов")
        self.assertNotIn("inn", fields)
        self.assertFalse(card.last_name.value)


class FilingHeaderReadTests(unittest.TestCase):
    def test_reads_use_the_left_page_only_and_keep_the_same_crop(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from sro_robot.core import ocr, photo_rescan

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "spread.png"
            with Image.new("RGB", (800, 500), "red") as image:
                ImageDraw.Draw(image).rectangle((400, 0, 799, 499), fill="blue")
                image.save(path)
            seen = []
            def read(view, config, budget):
                seen.append((config, view.size, view.getextrema()))
                return config

            with patch.object(photo_rescan.sys, "platform", "linux"), patch.object(ocr, "_tesseract", side_effect=read):
                budget = ocr.OcrBudget()
                self.assertEqual(photo_rescan.read_spread_biography(path, budget, 1_000_000, 400, 0),
                                 ["--psm 4", "--psm 6"])
                self.assertEqual(seen[0][1:], seen[1][1:])
                low, high = seen[0][2]
                self.assertEqual(low, high)
                self.assertEqual(photo_rescan.read_spread_biography(path, budget, 1_000_000, 900, 0), [])
                self.assertEqual(len(seen), 2)


class OfficePhotoOrientationTests(unittest.TestCase):
    def test_reduced_photo_requires_two_different_sizes_and_agreeing_votes(self):
        from unittest.mock import patch
        from sro_robot.core import ocr

        with Image.new("RGB", (850, 1200)) as image:
            for angles, expected in (((270, 270), 270), ((90, 270), 0)):
                sizes = []
                def orientation(view, **kwargs):
                    sizes.append(view.size)
                    return f"Rotate: {angles[len(sizes) - 1]}\nOrientation confidence: 12"
                with patch.object(ocr.pytesseract, "image_to_osd", side_effect=orientation):
                    self.assertEqual(ocr._office_photo_turn(image, ocr.OcrBudget()), expected)
                self.assertEqual(len(set(sizes)), 2)
                self.assertTrue(all(max(size) <= 1200 for size in sizes))

    def test_larger_view_confirms_one_sideways_vote_without_overriding_disagreement(self):
        from unittest.mock import patch
        from sro_robot.core import ocr

        with Image.new("RGB", (1950, 3000)) as image:
            for readings, expected, sizes in (
                (((90, .8), (270, 11), (270, 10)), 270, [1900, 2400, 2800]),
                (((270, 12), (90, .8), (90, 12)), 0, [1900, 2400, 2800]),
                (((90, 12), (270, 11)), 0, [1900, 2400]),
                (((270, 12), (0, 12)), 0, [1900, 2400]),
                (((90, 1), (270, 2)), 0, [1900, 2400]),
                (((0, 2),), 0, [1900]),
            ):
                with self.subTest(readings=readings):
                    observed = []
                    def orientation(view, **kwargs):
                        turn, confidence = readings[len(observed)]
                        observed.append(max(view.size))
                        return f"Rotate: {turn}\nOrientation confidence: {confidence}"

                    with patch.object(ocr.pytesseract, "image_to_osd", side_effect=orientation):
                        self.assertEqual(ocr._office_photo_turn(image, ocr.OcrBudget()), expected)
                    self.assertEqual(observed, sizes)

    def test_static_bmp_and_webp_share_oriented_preview_and_input_checks(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from sro_robot.core.ocr import load_pages, UnsupportedMultiFrameImage

        with TemporaryDirectory() as directory, Image.new("RGB", (880, 540), "white") as page:
            for fmt in ("BMP", "WEBP"):
                path = Path(directory) / ("page." + fmt.lower())
                page.save(path, format=fmt)
                with load_pages(path)[0] as decoded:
                    self.assertEqual(decoded.size, page.size)
                preview, mime, count, split = render_photo_page(path.read_bytes(), path.suffix, 1, 500000, 90)
                self.assertIsNone(split)
                with Image.open(BytesIO(preview)) as decoded:
                    self.assertEqual((mime, count, decoded.size), ("image/jpeg", 1, (540, 880)))
                page.save(path, format="PNG")
                with self.assertRaises(ValueError):
                    load_pages(path)
                with self.assertRaises(ValueError):
                    render_photo_page(path.read_bytes(), path.suffix, 1, 500000)
            with Image.new("RGB", page.size, "black") as second:
                page.save(path, format="WEBP", save_all=True, append_images=[second])
            with self.assertRaises(UnsupportedMultiFrameImage):
                load_pages(path)
            with self.assertRaises(ValueError):
                render_photo_page(path.read_bytes(), path.suffix, 1, 500000)
