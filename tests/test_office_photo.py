import unittest
from io import BytesIO
from types import SimpleNamespace

from PIL import Image, ImageDraw

from app.services.artifacts import render_photo_page
from app.services.fields import review_fields
from sro_robot.core.models import DebtorCard, Field, card_to_fields
from sro_robot.core.office_photo import _review_person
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
        self.assertFalse(form["snils"])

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
        for data, mime, count in pages:
            self.assertEqual((mime, count), ("image/jpeg", 2))
            with Image.open(BytesIO(data)) as page:
                self.assertEqual(page.height, 640)
                widths.append(page.width)
        self.assertEqual(sum(widths), 1000)
        with self.assertRaises(IndexError):
            render_photo_page(content, ".png", 3, 2_000_000, turn=90)

    def test_single_photo_keeps_original_and_has_no_second_page(self):
        with Image.new("RGB", (300, 450), "white") as image, BytesIO() as raw:
            image.save(raw, format="PNG")
            content = raw.getvalue()
        self.assertEqual(render_photo_page(content, ".png", 1, 200_000), (content, "image/png", 1))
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
