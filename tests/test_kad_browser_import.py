"""Synthetic contracts for authenticated browser-acquired PDF import."""
from __future__ import annotations

import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

from app.api.deps import current_user
from app.db.base import get_session
from app.db.models import IntakeOperation, IntakeSource, TaskStatus, User
from app.main import app
from app.services import kad_import, kad_operations, tasks
from app.workers.queues import QueueUnavailable
from sro_robot.core.extract import ACT_CAPTION_DATE_SOURCE, parse_file


RUN_ID = "12345678-1234-1234-1234-123456789abc"
CARD_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
PDF_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
CASE_NUMBER = "А41-12345/2026"
CARD_URL = f"https://kad.arbitr.ru/Card/{CARD_ID}"
PDF_URL = f"https://kad.arbitr.ru/Kad/PdfDocument/{CARD_ID}/{PDF_ID}/act.pdf"
PDF_BYTES = b"%PDF-1.4\nsynthetic local fixture\n%%EOF\n"


def source_payload(**changes) -> dict:
    source = {
        "requestId": RUN_ID,
        "caseNumber": CASE_NUMBER,
        "cardUrl": CARD_URL,
        "candidateInventoryComplete": False,
        "selectedUrl": PDF_URL,
        "candidates": [{"url": PDF_URL, "label": "Synthetic court act"}],
        "selectionReason": "employee_selected_visible_document",
    }
    source.update(changes)
    return source


class KadImportProvenanceTests(unittest.TestCase):
    def test_source_accepts_only_one_selected_candidate_bound_to_card(self) -> None:
        result = kad_import.validate_source(source_payload())

        self.assertEqual(result["provider"], "kad.arbitr.ru")
        self.assertEqual(result["caseNumber"], CASE_NUMBER)
        self.assertEqual(result["cardUrl"], CARD_URL)
        self.assertEqual(result["selectedUrl"], PDF_URL)
        self.assertEqual(result["selectionReason"], "employee_selected_visible_document")
        self.assertEqual(result["candidates"], [{"url": PDF_URL, "label": "Synthetic court act"}])

    def test_source_rejects_multiple_candidates_or_selection_mismatch(self) -> None:
        inventory = kad_import.validate_source(source_payload(candidates=[
            {"url": PDF_URL, "label": "A"},
            {"url": PDF_URL.replace("act.pdf", "other.pdf"), "label": "B"},
        ]))
        self.assertEqual(len(inventory["candidates"]), 2)

        with self.assertRaisesRegex(ValueError, "invalid_selection"):
            kad_import.validate_source(
                source_payload(selectedUrl=PDF_URL.replace("act.pdf", "other.pdf"))
            )

    def test_source_rejects_pdf_outside_the_claimed_card_and_untrusted_hosts(self) -> None:
        wrong_card_pdf = PDF_URL.replace(CARD_ID, "cccccccc-cccc-cccc-cccc-cccccccccccc")
        with self.assertRaisesRegex(ValueError, "invalid_url"):
            kad_import.validate_source(
                source_payload(selectedUrl=wrong_card_pdf, candidates=[{"url": wrong_card_pdf, "label": "Act"}])
            )

        other_host = PDF_URL.replace("kad.arbitr.ru", "example.invalid")
        with self.assertRaisesRegex(ValueError, "invalid_url"):
            kad_import.validate_source(
                source_payload(selectedUrl=other_host, candidates=[{"url": other_host, "label": "Act"}])
            )

    def test_single_pdf_inspection_is_distinct_from_verified_selection(self) -> None:
        source = source_payload(selectionReason=kad_import.OFFICE_INSPECTION)
        self.assertEqual(kad_import.validate_source(source)["selectionReason"], kad_import.OFFICE_INSPECTION)
        another = {"url": PDF_URL.replace("act.pdf", "other.pdf"), "label": "Another act"}
        for changes in ({"actDate": "2026-02-10"}, {"candidates": [*source["candidates"], another]},
                        {"candidateInventoryComplete": True}):
            with self.assertRaises(ValueError):
                kad_import.validate_source({**source, **changes})

    def test_employee_can_explicitly_confirm_a_single_visible_candidate(self) -> None:
        source = kad_import.validate_source(source_payload(selectionReason="employee_selected_visible_document"))
        self.assertEqual(source["selectionReason"], "employee_selected_visible_document")

    def test_service_import_rejects_automatic_selection_reasons(self) -> None:
        for reason in ("only_visible_document", "unique_act_date"):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, "invalid_reason"):
                kad_import.validate_source(source_payload(selectionReason=reason))

    def test_employee_can_select_exactly_one_of_multiple_visible_pdfs(self) -> None:
        other_url = PDF_URL.replace("act.pdf", "other.pdf")
        source = kad_import.validate_source(source_payload(
            selectedUrl=other_url,
            selectionReason="employee_selected_visible_document",
            candidates=[
                {"url": PDF_URL, "label": "Synthetic decision", "actDate": "2024-02-29"},
                {"url": other_url, "label": "Synthetic definition", "actDate": "2024-03-01"},
            ],
        ))
        self.assertEqual(source["selectedUrl"], other_url)
        self.assertEqual(source["selectionReason"], "employee_selected_visible_document")
        self.assertEqual(len(source["candidates"]), 2)

    def test_manual_selection_respects_requested_date_and_can_resolve_missing_other_dates(self) -> None:
        other_url = PDF_URL.replace("act.pdf", "other.pdf")
        selected = kad_import.validate_source(source_payload(
            actDate="2024-02-29",
            selectedUrl=PDF_URL,
            selectionReason="employee_selected_visible_document",
            candidates=[
                {"url": PDF_URL, "label": "Synthetic matching act", "actDate": "2024-02-29"},
                {"url": other_url, "label": "Synthetic item with no date"},
            ],
        ))
        self.assertEqual(selected["selectedUrl"], PDF_URL)
        with self.assertRaisesRegex(ValueError, "invalid_selection"):
            kad_import.validate_source({**selected, "selectedUrl": other_url})

    def test_employee_date_selection_preserves_the_full_candidate_inventory(self) -> None:
        requested_date = "2024-02-29"
        other_url = PDF_URL.replace("act.pdf", "other.pdf")
        source = kad_import.validate_source(source_payload(
            actDate=requested_date,
            selectedUrl=PDF_URL,
            selectionReason="employee_selected_visible_document",
            candidates=[
                {"url": PDF_URL, "label": "Synthetic matching act", "actDate": requested_date},
                {"url": other_url, "label": "Synthetic other event", "actDate": "2024-03-01"},
            ],
        ))

        self.assertEqual(source["actDate"], requested_date)
        self.assertEqual(source["selectedUrl"], PDF_URL)
        self.assertEqual(source["selectionReason"], "employee_selected_visible_document")
        self.assertEqual(len(source["candidates"]), 2)
        self.assertEqual([item["actDate"] for item in source["candidates"]], [requested_date, "2024-03-01"])

    def test_check_case_rejects_missing_or_mismatched_parsed_case(self) -> None:
        source = kad_import.validate_source(source_payload())
        matching = SimpleNamespace(case_number=SimpleNamespace(value=CASE_NUMBER))
        missing = SimpleNamespace(case_number=SimpleNamespace(value=""))
        mismatched = SimpleNamespace(case_number=SimpleNamespace(value="А40-98765/2026"))

        self.assertIsNone(kad_import.check_case(source, matching))
        for separator in ("–", "—"):
            parsed = SimpleNamespace(case_number=SimpleNamespace(value=CASE_NUMBER.replace("-", separator)))
            self.assertIsNone(kad_import.check_case(source, parsed))
        for card in (missing, mismatched, SimpleNamespace()):
            with self.subTest(card=card), self.assertRaises(kad_import.KadDocumentMismatch):
                kad_import.check_case(source, card)

    def test_numeric_pdf_suffix_keeps_the_docket_and_full_source_span(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr
        from sro_robot.core.validators import normalize_case_number

        expected = "А40-1234/2026"
        source = source_payload(caseNumber=expected, actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
                                candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}])
        for printed in ("А40-1234-5/2026", "A40–1234 — 15/2026"):
            text = ("Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
                    f"Дело № {printed}\n10.02.2026\n"
                    "Арбитражный суд Учебной области в составе судьи.\n"
                    "Должник: Иванов Иван Иванович (ИНН 990000000041).\nУСТАНОВИЛ:\n\f")
            with (self.subTest(printed=printed), patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
                  patch.object(ocr, "pdf_text_layer", return_value=text)):
                card = parse_file(Path("synthetic.pdf"), appointment_caption=True, expected_kad_case=expected)
                case = card.case_number
                self.assertEqual(case.value, expected)
                self.assertEqual(card.raw_text[case.source_start:case.source_end], printed)
                self.assertEqual(case.source_page, 1)
                self.assertIsNone(kad_import.check_case(source, card))
                self.assertNotEqual(normalize_case_number(printed), expected)

    def test_numeric_pdf_suffix_does_not_override_other_case_components(self) -> None:
        source = source_payload(caseNumber="А40-1234/2026")
        for value in ("А41-1234-5/2026", "А40-12345-5/2026", "А40-1234-5/2025", "А40-1234-X/2026",
                      "А40-1234-5", "А40-1234-5-6/2026", "А40-1234-5/2026/7"):
            with self.subTest(value=value), self.assertRaises(kad_import.KadDocumentMismatch):
                kad_import.check_case(source, SimpleNamespace(case_number=SimpleNamespace(value=value)))

    def test_indexed_docket_must_be_complete_on_one_page(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr
        from sro_robot.core.extract import find_case_number

        source = source_payload(caseNumber="А40-1234/2026")
        for printed in ("А40-1234-5/2026/7", "А40-1234-5/2026-7", "А40-1234-5/2026 - 7",
                        "А40-1234-\f5/2026", "А40-1234-5/\f2026"):
            with self.subTest(printed=printed):
                self.assertIsNone(find_case_number(f"Дело № {printed}"))
        for tail in ("/7", "-7"):
            text = ("Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
                    f"Дело № А40-1234-5/2026{tail}\n10.02.2026\n"
                    "Арбитражный суд Учебной области в составе судьи.\n"
                    "Должник: Иванов Иван Иванович (ИНН 990000000041).\nУСТАНОВИЛ:\n\f")
            with (self.subTest(tail=tail), patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
                  patch.object(ocr, "pdf_text_layer", return_value=text)):
                card = parse_file(Path("synthetic.pdf"), appointment_caption=True, expected_kad_case=source["caseNumber"])
                with self.assertRaises(kad_import.KadDocumentMismatch):
                    kad_import.check_case(source, card)

    def test_check_case_rejects_parsed_document_date_mismatch(self) -> None:
        source = kad_import.validate_source(source_payload(actDate="2024-02-29", selectionReason="employee_selected_visible_document",
            candidates=[{"url": PDF_URL, "label": "Synthetic leap-day act", "actDate": "2024-02-29"}]))
        matching = SimpleNamespace(
            case_number=SimpleNamespace(value=CASE_NUMBER),
            doc_date=SimpleNamespace(value="29.02.2024"),
        )
        mismatch = SimpleNamespace(
            case_number=SimpleNamespace(value=CASE_NUMBER),
            doc_date=SimpleNamespace(value="01.03.2024"),
        )

        self.assertIsNone(kad_import.check_case(source, matching))
        with self.assertRaisesRegex(kad_import.KadDocumentMismatch, "act date"):
            kad_import.check_case(source, mismatch)

    def test_pdf_date_check_requires_both_literal_fields_and_no_exact_visible_date(self) -> None:
        date = "2026-02-10"
        candidates = [{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}]
        payload = source_payload(actDate=date, selectionReason=kad_import.PDF_DATE_CHECK, candidates=candidates)
        source = kad_import.validate_source(payload)
        occurrence = dict(source_page=1, source_start=5, source_end=10, source_variant=0, warning=None)
        card = SimpleNamespace(
            case_number=SimpleNamespace(value=CASE_NUMBER, **occurrence),
            doc_date=SimpleNamespace(value="10.02.2026", source=ACT_CAPTION_DATE_SOURCE, **occurrence),
        )
        self.assertIsNone(kad_import.check_case(source, card))
        for field, attr, value in (
            ("case_number", "source_page", 2),
            ("case_number", "value", "А99-999/2026"),
            ("doc_date", "source_start", None),
            ("doc_date", "source", "regex_vote"),
            ("doc_date", "warning", "uncertain"),
            ("doc_date", "value", "12.02.2026"),
        ):
            checked = getattr(card, field)
            original = getattr(checked, attr)
            setattr(checked, attr, value)
            with self.subTest(field=field, attr=attr), self.assertRaises(kad_import.KadDocumentMismatch):
                kad_import.check_case(source, card)
            setattr(checked, attr, original)
        for changes in (
            {"actDate": None},
            {"candidates": [*candidates, {"url": PDF_URL.replace("act.pdf", "other.pdf"),
                                         "label": "Exact visible act", "actDate": date}]},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "invalid_selection"):
                kad_import.validate_source({**payload, **changes})

    def test_pdf_date_check_accepts_a_short_single_page_text_layer(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr

        text = (
            "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
            f"Дело № {CASE_NUMBER}\n10.02.2026\n"
            "Арбитражный суд Учебной области в составе судьи.\n"
            "Должник: Иванов Иван Иванович (ИНН 990000000041).\n"
            "УСТАНОВИЛ:\n\f"
        )
        source = source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        )
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=text),
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(Path("synthetic-date-caption.pdf"), appointment_caption=True)
        raster.assert_not_called()
        self.assertEqual(card.case_number.source_page, 1)
        self.assertEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        self.assertIsNone(kad_import.check_case(source, card))

    def test_selected_kad_case_binds_the_short_caption_year_of_an_earlier_case(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr

        selected_case = CASE_NUMBER.rsplit("/", 1)[0] + "/2025"
        short_case = selected_case[:-4] + "25"
        text = (
            "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
            f"10 февраля 2026 года          Дело № {short_case}\n"
            "Арбитражный суд Учебной области в составе судьи.\n"
            "Должник: Тестов Иван Иванович (ИНН 990000000041).\n"
            "УСТАНОВИЛ:\n" + "Стороны извещены о судебном заседании. " * 9 + "\f"
        )
        source = source_payload(
            caseNumber=selected_case, actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        )

        def parse_caption(content, expected):
            with (
                patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
                patch.object(ocr, "pdf_text_layer", return_value=content),
                patch.object(ocr, "_load_pdf_pages") as raster,
            ):
                card = parse_file(Path("synthetic-date-caption.pdf"), expected_kad_case=expected)
            raster.assert_not_called()
            return card

        card = parse_caption(text, selected_case)
        self.assertIsNone(kad_import.check_case(source, card))
        self.assertEqual(card.case_number.source, "kad_abbreviated_case_caption")
        self.assertEqual(card.case_number.source_page, 1)
        self.assertEqual(text[card.case_number.source_start:card.case_number.source_end], short_case)
        self.assertEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        self.assertEqual(card.doc_date.value, "10.02.2026")
        self.assertIsNone(parse_caption(text, None).case_number.value)
        self.assertIsNone(parse_caption(text, CASE_NUMBER).case_number.value)
        self.assertIsNone(parse_caption(text, selected_case[:-4] + "2125").case_number.value)
        for competing in ("Дело № А99-4321/25", "Дело А99-4321/25", "А99-4321/25"):
            with self.subTest(competing=competing):
                self.assertIsNone(parse_caption(
                    text.replace("10 февраля", f"{competing}\n10 февраля"), selected_case,
                ).case_number.value)

    def test_decision_date_from_a_single_printed_caption_in_the_pdf_text_layer(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr

        caption = (
            "Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
            f"г. Учебный                             Дело № {CASE_NUMBER}\n"
            "                                      10 февраля 2026 года\n"
            "Арбитражный суд Учебной области в составе судьи.\n"
            "рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "УСТАНОВИЛ:\n" + "Стороны извещены о судебном заседании. " * 9 + "\f"
        )
        source = source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        )
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=caption) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(Path("synthetic-decision.pdf"), expected_kad_case=CASE_NUMBER)
            self.assertIsNone(kad_import.check_case(source, card))
            self.assertEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
            self.assertEqual(caption[card.doc_date.source_start:card.doc_date.source_end], "10 февраля 2026")
            for old, replacement in (
                ("10 февраля 2026", "Дата получения: 10 февраля 2026"),
                ("10 февраля 2026", "Решение вступило в силу 10 февраля 2026"),
                ("рассмотрев", "Полный текст решения изготовлен 11.02.2026.\nрассмотрев"),
                ("рассмотрев", "Резолютивная часть решения объявлена 11.02.2026.\nрассмотрев"),
                ("10 февраля 2026 года", "10 февраля 2026 года\nДело № А99-4321/26"),
                ("рассмотрев", "Дело № А99-4321/26\nрассмотрев"),
            ):
                with self.subTest(replacement=replacement):
                    text_layer.return_value = caption.replace(old, replacement)
                    other = parse_file(Path("synthetic-decision.pdf"), expected_kad_case=CASE_NUMBER)
                    with self.assertRaises(kad_import.KadDocumentMismatch):
                        kad_import.check_case(source, other)
        raster.assert_not_called()

    def test_native_decision_pairs_can_end_at_the_same_printed_court_composition(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr
        from sro_robot.core.extract import parse

        for case, court in ((CASE_NUMBER, "Арбитражный суд Учебной области"),
                            ("СИП-999/2026", "Суд по интеллектуальным правам")):
            with self.subTest(case=case):
                heading = f"{court.upper()}\nРЕШЕНИЕ\n"
                docket = f"10 февраля 2026 года     Дело № {case}\n"
                pair = ("Резолютивная часть решения объявлена 9 февраля 2026 года.\n"
                        "Полный текст решения изготовлен 10 февраля 2026 года.\n")
                body = f"{court} в составе: судьи.\nРассмотрел заявление.\nУСТАНОВИЛ:\n"
                trailer = ("Ранее дело рассмотрел Арбитражный суд Другой области.\n"
                           + "Стороны извещены о судебном заседании. " * 9 + "\f")
                caption = heading + docket + pair + body + trailer
                plain = parse([caption])
                self.assertNotEqual(plain.doc_date.source, ACT_CAPTION_DATE_SOURCE)
                self.assertNotEqual(plain.court.source, "act_caption_court")
                with (
                    patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
                    patch.object(ocr, "pdf_text_layer", return_value=caption) as text_layer,
                    patch.object(ocr, "_load_pdf_pages") as raster,
                ):
                    path = Path("synthetic-composition.pdf")
                    card = parse_file(path, expected_kad_case=case)
                    date = card.doc_date
                    self.assertEqual(date.value, "10.02.2026")
                    self.assertEqual(date.source, ACT_CAPTION_DATE_SOURCE)
                    self.assertEqual(date.source_page, 1)
                    self.assertEqual(caption[date.source_start:date.source_end], "10 февраля 2026")
                    self.assertGreaterEqual(date.source_start, len(heading + docket))
                    issuer = card.court
                    self.assertEqual(issuer.source, "act_caption_court")
                    self.assertEqual(issuer.source_page, 1)
                    self.assertIsNone(issuer.warning)
                    self.assertEqual(issuer.value, court.upper())
                    self.assertEqual(caption[issuer.source_start:issuer.source_end], issuer.value)
                    for altered in (
                        caption.replace("текст решения изготовлен 10", "текст решения изготовлен 11"),
                        caption.replace("объявлена 9", "объявлена 12"),
                        caption.replace("объявлена 9 февраля 2026", "объявлена 9 февраля 2025"),
                        caption.replace(court.upper(), "Другой суд"),
                        caption.replace("Рассмотрел заявление.", "«Рассмотрел заявление.»"),
                        "Доводы апелляционной жалобы:\n" + caption,
                        "Ниже воспроизводится решение.\n" + caption,
                        "Ниже воспроизводится решение.\nИМЕНЕМ РОССИЙСКОЙ ФЕДЕРАЦИИ\n" + caption,
                        caption.replace("РЕШЕНИЕ\n", "Дело № А42-4321/26\nРЕШЕНИЕ\n"),
                        "Приложение 3\n" + caption,
                        f"Арбитражный суд Другой области\n{caption}",
                        caption.replace(court.upper(), f"«\n{court.upper()}\n»\nДругой суд"),
                        caption + caption.replace("10 февраля", "11 февраля"),
                        heading + "Суд приводит содержание приложенного судебного акта:\n" + docket + pair + body + trailer,
                        caption.replace("Рассмотрел", "Дата акта: 11.02.2026.\nРассмотрел"),
                        caption.replace("Рассмотрел", "Дело № А42-4321/26\nРассмотрел"),
                        caption.replace("Рассмотрел", "Арбитражный суд Другой области в составе судьи.\nРассмотрел"),
                    ):
                        text_layer.return_value = altered
                        with self.subTest(altered=altered.splitlines()[:3]):
                            rejected = parse_file(path, expected_kad_case=case)
                            self.assertNotEqual(rejected.doc_date.source, ACT_CAPTION_DATE_SOURCE)
                            self.assertNotEqual(rejected.court.source, "act_caption_court")
                raster.assert_not_called()

    def test_native_decision_docket_can_be_verified_despite_a_reference_on_a_later_page(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr

        selected = kad_import.validate_source(source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        ))
        first_page = (
            "Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
            f"10 февраля 2026 года     Дело № {CASE_NUMBER}\n"
            "Резолютивная часть решения объявлена 9 февраля 2026 года.\n"
            "Полный текст решения изготовлен 10 февраля 2026 года.\n"
            "Арбитражный суд Учебной области в составе судьи.\n"
            "Рассмотрел заявление о признании несостоятельным (банкротом).\n"
            "УСТАНОВИЛ:\n" + "Стороны извещены о судебном заседании. " * 8 + "\n"
        )
        referenced = "Ранее рассматривалось дело № А42-4321/2026.\n"
        second_page = referenced + "Представлены документы в подтверждение обстоятельств. " * 6 + "\f"
        text = first_page + "\f" + second_page
        path = Path("synthetic-decision-reference.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(2, [])),
            patch.object(ocr, "pdf_text_layer", return_value=text) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            verified = parse_file(path, expected_kad_case=CASE_NUMBER)
            self.assertIsNone(kad_import.check_case(selected, verified))
            self.assertEqual(verified.case_number.source, "kad_verified_case_caption")
            self.assertEqual(text[verified.case_number.source_start:verified.case_number.source_end], CASE_NUMBER)
            self.assertEqual(verified.case_number.source_page, 1)
            self.assertTrue(parse_file(path).case_number.warning)
            self.assertTrue(parse_file(path, expected_kad_case="А42-4321/2026").case_number.warning)
            text_layer.return_value = (first_page + f"\fАрбитражный суд Учебной области\nДело № {CASE_NUMBER}\n"
                                       + second_page)
            self.assertIsNone(kad_import.check_case(selected, parse_file(path, expected_kad_case=CASE_NUMBER)))
            for ambiguous in (
                first_page + referenced + "\f" + second_page,
                first_page + "По делу № а42-4321/2026 представлен ответ.\n\f" + second_page,
                first_page + "\fРЕШЕНИЕ\n" + second_page,
                first_page + "\fПриложение 3\nАрбитражный суд Другой области\n"
                "Дело № А42-4321/2026\n11 февраля 2026 года\nСудья Синтетиков А.А.\n" + second_page,
                "Приложение 3\n" + text,
                "Ниже воспроизводится решение.\n" + text,
                text.replace("Арбитражный суд Учебной области в составе", "Арбитражный суд Другой области в составе"),
                text.replace("Рассмотрел заявление", "Арбитражный суд Другой области в составе судьи.\nРассмотрел заявление"),
                text.replace("Рассмотрел заявление", "Дата судебного акта: 11.02.2026.\nРассмотрел заявление"),
                text.replace("УСТАНОВИЛ:\n", "УСТАНОВИЛ:\nДело № А42-4321/26\n"),
                text.replace("Полный текст решения изготовлен 10 февраля 2026 года.\n", ""),
            ):
                with self.subTest(ambiguity=ambiguous[:40]):
                    text_layer.return_value = ambiguous
                    self.assertTrue(parse_file(path, expected_kad_case=CASE_NUMBER).case_number.warning)
        raster.assert_not_called()

    def test_native_decision_docket_with_a_dated_prior_proceeding_on_the_first_page(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr

        source = kad_import.validate_source(source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        ))
        caption = (
            "Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
            f"10 февраля 2026 года     Дело № {CASE_NUMBER}\n"
            "Резолютивная часть решения объявлена 9 февраля 2026 года.\n"
            "Полный текст решения изготовлен 10 февраля 2026 года.\n"
            "Арбитражный суд Учебной области в составе судьи Тестов И. И.,\n"
            "Рассмотрел заявление о признании несостоятельным (банкротом).\n"
        )
        earlier_case = "А42-4321/2026"
        earlier_date = "1 февраля 2026 года"
        findings = "УСТАНОВИЛ:\n"
        reference = (
            f"Определением арбитражного суда Учебной области от {earlier_date}\n"
            f"заявление принято к производству суда, возбуждено производство по делу {earlier_case}.\n"
        )
        appendix = "Стороны извещены о судебном заседании. " * 8 + "\f"
        text = caption + findings + reference + appendix
        path = Path("synthetic-decision-prior-proceeding.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=text) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            for verified in (
                text,
                text.replace(findings, "Обстоятельства дела:\nСуд изучил материалы.\n")
                .replace("заявление принято", "исковое заявление принято")
                .replace(f"{earlier_case}.", f"{earlier_case} /л.д. 10-12/."),
            ):
                text_layer.return_value = verified
                card = parse_file(path, expected_kad_case=CASE_NUMBER)
                self.assertIsNone(kad_import.check_case(source, card))
                self.assertEqual(card.case_number.source, "kad_verified_case_caption")
                self.assertEqual(verified[card.case_number.source_start:card.case_number.source_end], CASE_NUMBER)
                self.assertEqual(card.case_number.source_page, 1)
                self.assertEqual(verified[card.doc_date.source_start:card.doc_date.source_end], "10 февраля 2026")
            self.assertTrue(parse_file(path).case_number.warning)
            self.assertTrue(parse_file(path, expected_kad_case=earlier_case).case_number.warning)
            for index, ambiguous in enumerate((
                "Ниже воспроизводится решение.\n" + text,
                "Приложение 3\n" + text,
                text.replace(reference, "«" + reference + "»\n"),
                text.replace(earlier_date, "10 февраля 2026 года"),
                text.replace(earlier_date, "11 февраля 2026 года"),
                text.replace(earlier_date, "31 февраля 2026 года"),
                text.replace(earlier_date, "01.02/2026"),
                text.replace(reference, f"В другом документе указано дело {earlier_case}.\n"),
                text.replace(reference, "").replace("Рассмотрел ", reference + "Рассмотрел "),
                text.replace(findings, ""),
                text.replace(findings, reference + findings).replace(reference + appendix, appendix),
                text.replace(reference, "Заявитель утверждает, что " + reference),
                text.replace(reference, "Заявитель указал следующее:\n" + reference),
                text.replace("заявление принято", "отказано, но сегодня по новому заявлению принято"),
                text.replace("заявление принято", "по распоряжению от 10 февраля 2026 года заявление принято"),
                text.replace(f"{earlier_case}.", f"{earlier_case}, по которому принято настоящее решение."),
                text.replace(f"{earlier_case}.", f"{earlier_case} (настоящее дело)."),
                text.replace("в составе судьи Тестов И. И.,", "в составе судьи."),
                text.replace("Рассмотрел", "Арбитражный суд Другой области в составе судьи.\nРассмотрел"),
                text.replace(findings, "Дата судебного акта: 11.02.2026.\n" + findings),
                text.replace(reference, reference + "Настоящее решение принято 11 февраля 2026 года.\n"),
                text.replace(reference, reference + "Настоящее решение принято судом 11 февраля 2026 года.\n"),
                text.replace(reference, reference + "Настоящее решение принято: 11 февраля 2026 года.\n"),
                text.replace(reference, reference + "Решение по настоящему делу принято 11 февраля 2026 года.\n"),
                text.replace(reference, reference + "По настоящему делу решение принято 11 февраля 2026 года.\n"),
                text.replace(reference, reference + "Как следует из материалов дела, датой вынесения настоящего "
                             "решения является 11 февраля 2026 года.\n"),
                text.replace(findings, findings + f"Дело № {earlier_case}\n"),
                text.replace(findings, findings + "Сравнить с делом А43-1234/26.\n"),
                text.replace(findings, findings + "Сравнить с делом А43-1234/2026.\n"),
                text.replace(findings, findings + reference),
                text.replace("Полный текст решения изготовлен 10 февраля 2026 года.\n", ""),
            )):
                with self.subTest(counterexample=index):
                    text_layer.return_value = ambiguous
                    rejected = parse_file(path, expected_kad_case=CASE_NUMBER)
                    self.assertTrue(rejected.case_number.warning)
                    with self.assertRaises(kad_import.KadDocumentMismatch):
                        kad_import.check_case(source, rejected)
            for printed, attached_case in (
                ("11 февраля 2026 года", "А44-1234/2026"), ("11.02.2026", "А44-1234/2026"), ("", "А44-1234/26"),
            ):
                with self.subTest(attachment_date=printed, attachment_case=attached_case):
                    with patch.object(ocr, "_pdf_page_metadata", return_value=(2, [])):
                        text_layer.return_value = (text + "Приложение 1\nАрбитражный суд Другой области\n"
                                                   f"{printed} Дело № {attached_case}\n" + appendix)
                        self.assertTrue(parse_file(path, expected_kad_case=CASE_NUMBER).case_number.warning)
        raster.assert_not_called()

    def test_pdf_date_check_rejects_other_first_page_dates(self) -> None:
        from sro_robot.core.extract import parse

        source = kad_import.validate_source(source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        ))
        for label in (
            "Дата вступления в законную силу:",
            "Резолютивная часть оглашена",
            "Дата обжалуемого судебного акта:",
            "Подписано электронной подписью:",
        ):
            card = parse(["Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
                          f"Дело № {CASE_NUMBER}\n{label} 10.02.2026\n"
                          "Арбитражный суд Учебной области в составе судьи.\n\f"])
            self.assertEqual(card.doc_date.value, "10.02.2026")
            with self.subTest(label=label), self.assertRaisesRegex(kad_import.KadDocumentMismatch, "act date"):
                kad_import.check_case(source, card)
        pair = (f"Дело № {CASE_NUMBER}\n"
                "Резолютивная часть решения оглашена 09.02.2026\n"
                "Полный текст решения изготовлен 10.02.2026\n")
        for quoted in ("«\n" + pair + "»\n", "Суд приводит содержание приложенного судебного акта:\n" + pair):
            card = parse(["Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
                          + quoted + "Рассмотрев заявление.\n\f"])
            self.assertNotEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
            with self.assertRaises(kad_import.KadDocumentMismatch):
                kad_import.check_case(source, card)

    def test_return_order_date_is_bound_to_the_numbered_pdf_caption(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr

        source = source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic court act", "actDate": "2026-02-12"}],
        )
        title = "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\nо возвращении искового заявления\n\n"
        docket = f"г. Учебный                       № {CASE_NUMBER}"
        body = ("10 февраля 2026 года\n\nСудья Тестов И.И.\n"
                "УСТАНОВИЛ:\n" + "В суд поступило заявление. " * 12 + "\f")
        path = Path("synthetic-return-order.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer") as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            for suffix in ("", "-12-34", "\n               12-34"):
                with self.subTest(suffix=suffix):
                    caption = title + docket + suffix + "\n\n" + body
                    text_layer.return_value = caption
                    card = parse_file(path, expected_kad_case=CASE_NUMBER)
                    self.assertIsNone(kad_import.check_case(source, card))
                    self.assertEqual(caption[card.doc_date.source_start:card.doc_date.source_end], "10 февраля 2026")
                    self.assertIsNone(card.appointment_evidence)
            for index, changed in enumerate((
                caption.replace("10 февраля", "31 февраля"),
                caption.replace("10 февраля 2026", "10 февраля 2025"),
                caption.replace("Учебный", "Письмо из города Учебного"),
                caption.replace("№ ", "Номер протокола "),
                caption.replace("Судья Тестов И.И.", "Арбитражный суд Другой области в составе судьи."),
                caption.replace("Судья Тестов И.И.", "Судья Арбитражного суда Другой области Тестов И.И."),
                caption.replace("Судья Тестов И.И.", "Судья не назначен."),
                caption.replace("Судья Тестов И.И.", "Ожидается ответ сотрудника."),
                caption.replace("УСТАНОВИЛ:", "Дата судебного акта: 11.02.2026.\nУСТАНОВИЛ:"),
                caption.replace("УСТАНОВИЛ:", "Дело № А42-4321/26.\nУСТАНОВИЛ:"),
                caption.replace("УСТАНОВИЛ:", "Арбитражный суд Другой области в составе судьи.\nУСТАНОВИЛ:"),
                caption.replace("УСТАНОВИЛ:", "Арбитражный суд Другой области в лице судьи Синтетикова А.А.\nУСТАНОВИЛ:"),
                "Ниже воспроизводится определение.\nИМЕНЕМ РОССИЙСКОЙ ФЕДЕРАЦИИ\n" + caption,
                "Приложение 3\n" + caption,
                "А41-4321/26\n" + caption,
                caption + caption,
            )):
                text_layer.return_value = changed
                with self.subTest(counterexample=index), self.assertRaises(kad_import.KadDocumentMismatch):
                    kad_import.check_case(source, parse_file(path, expected_kad_case=CASE_NUMBER))
            special_case = "СИП-999/2026"
            text_layer.return_value = caption.replace(CASE_NUMBER, special_case)
            self.assertNotEqual(parse_file(path, expected_kad_case=special_case).doc_date.source, ACT_CAPTION_DATE_SOURCE)
        raster.assert_not_called()

    def test_native_disposition_is_identified_from_its_own_first_page(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr

        title = "РЕЗОЛЮТИВНАЯ ЧАСТЬ РЕШЕНИЯ СУДА"
        text = (
            "Арбитражный суд Учебной области\nИменем Российской Федерации\n"
            f"{title}\nо признании гражданина несостоятельным\nг. Учебный\n"
            f"10 февраля 2026 года           Дело № {CASE_NUMBER}\n"
            "Арбитражный суд рассмотрел заявление кредитора по материалам дела.\n"
            "Руководствуясь статьями закона, арбитражный суд\nРЕШИЛ:\n"
            "Признать заявление обоснованным. Порядок обжалования разъяснён участникам.\n\f"
        )
        path = Path("synthetic-disposition.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=text) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(path, expected_kad_case=CASE_NUMBER)
            self.assertEqual(card.doc_type.value, "резолютивная часть решения")
            self.assertEqual(text[card.doc_type.source_start:card.doc_type.source_end], title)
            self.assertEqual(card.doc_type.source_page, 1)
            self.assertEqual(card.doc_date.value, "10.02.2026")
            self.assertNotEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
            self.assertIsNone(card.appointment_evidence)
            text_layer.return_value = text.replace("Признать заявление обоснованным.",
                                                   "Исковые требования по спорному договору удовлетворить.")
            self.assertEqual(parse_file(path, expected_kad_case=CASE_NUMBER).doc_type.value,
                             "резолютивная часть решения")
            for other in (
                "Приложение 3\n" + text,
                "Ниже приведено решение.\n" + text,
                text.replace(title, f"Приложение\n{title}"),
                text.replace(title, f"Копия резолютивной части решения\n{title}"),
                text.replace(title, f"Выписка из резолютивной части решения\n{title}"),
                text.replace(title, f"«\n{title}\n»"),
                text.replace("Именем Российской Федерации\n", ""),
                text.replace("РЕШИЛ:", "Взыскатель просит:"),
                text.split("Признать заявление", 1)[0] + "\f",
                text.replace("Признать заявление обоснованным.",
                             "Исковые требования истец просит удовлетворить."),
                text.replace("Признать заявление обоснованным.",
                             "Исковые требования истец предлагает удовлетворить."),
                text.replace("Признать заявление обоснованным.",
                             "Исковые требования изложены следующим образом: «удовлетворить заявление»."),
                text.replace("Признать заявление обоснованным.",
                             "Исковые требования приведены в заявлении.\n"
                             "Ранее другой суд постановил: удовлетворить требования."),
                text.replace("РЕШИЛ:", "Дело № а42-4321/26\nРЕШИЛ:"),
                text.replace("РЕШИЛ:", "Дело № а42-4321/2026\nРЕШИЛ:"),
                text.replace("РЕШИЛ:", "РЕШЕНИЕ\nРЕШИЛ:"),
                text.replace("РЕШИЛ:", "СУДЕБНЫЙ ПРИКАЗ\nРЕШИЛ:"),
                text.replace("РЕШИЛ:", "Арбитражный суд Другой области\nРЕШИЛ:"),
            ):
                text_layer.return_value = other
                self.assertNotEqual(parse_file(path, expected_kad_case=CASE_NUMBER).doc_type.value,
                                    "резолютивная часть решения")
            text_layer.return_value = text.replace(CASE_NUMBER, "СИП-123/2026")
            self.assertNotEqual(parse_file(path, expected_kad_case="СИП-123/2026").doc_type.value,
                                "резолютивная часть решения")
            with patch.object(ocr, "_pdf_page_metadata", return_value=(2, [])):
                text_layer.return_value = text + text.replace(title, "РЕШЕНИЕ")
                self.assertNotEqual(parse_file(path, expected_kad_case=CASE_NUMBER).doc_type.value,
                                    "резолютивная часть решения")
        raster.assert_not_called()

    def test_native_judicial_order_uses_its_own_title_issuing_court_and_printed_date(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr

        selected = kad_import.validate_source(source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic judicial order", "actDate": "2026-02-12"}],
        ))
        heading = "Арбитражный суд Учебной области\nИменем Российской Федерации\n"
        title = "СУДЕБНЫЙ ПРИКАЗ"
        particulars = f"\nг. Учебный                    Дело № {CASE_NUMBER}\n10 февраля 2026 года\n"
        body = ("Арбитражный суд Учебной области в составе судьи.\n"
                "Рассмотрев заявление взыскателя о выдаче судебного приказа.\n"
                "Взыскать с должника задолженность по договору.\n\f")
        text = heading + title + particulars + body
        path = Path("synthetic-judicial-order.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=text) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            spaced_title = "С У Д Е Б Н Ы Й П РИ К А З"
            for printed in (title, spaced_title):
                document = text.replace(title, printed)
                text_layer.return_value = document
                verified = parse_file(path, expected_kad_case=CASE_NUMBER)
                self.assertIsNone(kad_import.check_case(selected, verified))
                self.assertEqual(verified.doc_type.value, "судебный приказ")
                self.assertEqual(document[verified.doc_type.source_start:verified.doc_type.source_end], printed)
                self.assertEqual(document[verified.doc_date.source_start:verified.doc_date.source_end], "10 февраля 2026")
                self.assertIsNone(verified.appointment_evidence)
            text_layer.return_value = text.replace("договору.", "договору.\nРанее спор рассмотрел арбитражный суд Другой области.")
            court = parse_file(path, expected_kad_case=CASE_NUMBER).court
            self.assertEqual(court.value, "Арбитражный суд Учебной области")
            self.assertEqual((court.source, court.source_page, court.warning), ("act_caption_court", 1, None))
            self.assertEqual(text[court.source_start:court.source_end], court.value)
            for prefix in ("101/62-73(3)\n\n", "123_45678\n"):
                text_layer.return_value = prefix + text
                self.assertEqual(parse_file(path, expected_kad_case=CASE_NUMBER).court.source, "act_caption_court")
            text_layer.return_value = "Перечень приложенных материалов.\n" + text
            self.assertNotEqual(parse_file(path, expected_kad_case=CASE_NUMBER).court.source, "act_caption_court")
            text_layer.return_value = text.replace("Взыскать", "Арбитражный суд Учебной области\nПРИКАЗАЛ:\nВзыскать")
            self.assertIsNone(kad_import.check_case(selected, parse_file(path, expected_kad_case=CASE_NUMBER)))
            for other in (
                heading + "«\n" + title + particulars + "»\n" + body,
                "Копия судебного приказа\n" + text.replace(title, spaced_title),
                text.replace(title, "Копия С У Д Е Б Н О Г О П Р И К А З А\n" + spaced_title),
                text.replace(title, spaced_title.replace("Й П", "ЙП")),
                heading + "Приложение 3\n" + title + particulars + body,
                "Приложение\n" + text,
                "Выписка из судебного приказа\n" + text,
                "Ниже воспроизводится судебный приказ.\n" + text,
                "Арбитражный суд Другой области рассмотрел заявление.\n"
                "Ниже приводится судебный приказ.\n" + text,
                "Ниже цитируется судебный приказ.\n" + text,
                "Ниже приведён судебный приказ.\n" + text,
                "Приложен судебный приказ.\n" + text,
                heading + title + particulars + body.replace("Учебной", "Другой"),
                text.replace("Рассмотрев заявление", "Арбитражный суд Другой области в составе судьи.\nРассмотрев заявление"),
                text.replace("Взыскать с должника", "«\nВзыскать с должника").replace("договору.", "договору.»"),
                text.replace("10 февраля", "Дело № а42-4321/2026\n10 февраля"),
                text.replace("10 февраля", "Дело № А42-4321/26\n10 февраля"),
                *(text.replace("Взыскать", insertion + "\nВзыскать") for insertion in (
                    "Дело № а42-4321/2026", "Дело № А42-4321/26", "Арбитражный суд Другой области",
                    "Арбитражный суд Другой области в лице судьи Синтетикова А.А.",
                    "Приложение 3", "Ниже воспроизводится судебный приказ.",
                    "Судья Арбитражного суда Другой области Синтетиков А.А.",
                    "Взыскатель просит суд", "Взыскатель просит:", "Ранее по этому делу постановлено:",
                )),
            ):
                with self.subTest(other=other[:50]):
                    text_layer.return_value = other
                    unverified = parse_file(path, expected_kad_case=CASE_NUMBER)
                    self.assertNotEqual(unverified.doc_type.value, "судебный приказ")
                    self.assertNotEqual(unverified.court.source, "act_caption_court")
                    with self.assertRaises(kad_import.KadDocumentMismatch):
                        kad_import.check_case(selected, unverified)
            for ambiguous_date in (
                text.replace("10 февраля 2026 года", "31 февраля 2026 года"),
                text.replace("Рассмотрев", "Дата судебного акта: 11.02.2026\nРассмотрев"),
                text.replace("Взыскать", "Дата судебного приказа: 11.02.2026\nВзыскать"),
                text.replace("Взыскать", "Дата вынесения судебного приказа: 11.02.2026\nВзыскать"),
            ):
                text_layer.return_value = ambiguous_date
                unverified = parse_file(path, expected_kad_case=CASE_NUMBER)
                self.assertEqual(unverified.doc_type.value, "судебный приказ")
                self.assertNotEqual(unverified.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        raster.assert_not_called()

    def test_judicial_order_company_requisites_are_a_source_bound_review_candidate(self) -> None:
        from pathlib import Path

        from sro_robot.core import ocr
        from sro_robot.core.extract import _clean
        from sro_robot.core.mixed_classification import classify_card

        debtor = "ИНН 9900000218, ОГРН 1269900000215"
        claimant = "ИНН 9900000225, ОГРН 1269900000226"
        title = "Арбитражный суд Учебной области\nСУДЕБНЫЙ ПРИКАЗ\n"
        opening = (
            f"г. Учебный               Дело № {CASE_NUMBER}\n10 февраля 2026 года\n"
            "Арбитражный суд Учебной области в составе судьи.\n"
            f"Рассмотрев заявление взыскателя ООО «Пример» ({claimant})\n"
            "к должнику – Обществу с ограниченной ответственностью «Учебный долг»\n"
            f"({debtor}) о выдаче судебного приказа.\n"
        )
        result = (
            "Взыскать с должника – Общества с ограниченной ответственностью «Учебный долг» "
            f"(123456, г. Учебный; {debtor}) в пользу ООО «Пример» ({claimant}) задолженность.\n\f"
        )
        path = Path("synthetic-judicial-company.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=title + opening + result) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            reviewed = parse_file(path, expected_kad_case=CASE_NUMBER)
            self.assertEqual(classify_card(reviewed).reason, "review_entity_candidate")
            self.assertEqual(reviewed.inn.value, "9900000218")
            self.assertEqual(reviewed.ogrn.value, "1269900000215")
            self.assertIn("Учебный долг", reviewed.legal_name.value)
            self.assertTrue(reviewed.legal_name.warning)
            self.assertFalse(reviewed.address.value)
            self.assertIsNone(reviewed.appointment_evidence)
            self.assertEqual(reviewed.review_suggestions[0]["fields"]["inn"]["value"], "9900000218")
            self.assertEqual(reviewed.inn.source_page, 1)
            contents = "\n" * 12 + title + opening + result
            text_layer.return_value = contents
            centered = parse_file(path, expected_kad_case=CASE_NUMBER)
            self.assertEqual(_clean(contents)[centered.inn.source_start:centered.inn.source_end].strip(), "9900000218")
            text_layer.return_value = (title + opening.replace("Обществу с ограниченной ответственностью", "Товариществу собственников недвижимости")
                                       + result.replace("Общества с ограниченной ответственностью", "Товарищества собственников недвижимости"))
            self.assertEqual(classify_card(parse_file(path, expected_kad_case=CASE_NUMBER)).reason, "review_entity_candidate")
            for other in (
                opening + result.replace("Учебный долг", "Иная компания"),
                opening + result.replace("Общества с ограниченной ответственностью", "Акционерного общества"),
                opening + result.replace(debtor, claimant, 1),
                opening + result.replace(claimant, debtor),
                opening + result.replace(f"({claimant})", f", {debtor},"),
                opening + result.replace(f"({claimant})", f"(г. Учебный) ({debtor})"),
                opening + result.replace(claimant, "ИНН/КПП 9900000218/990001001, ОГРН 1269900000226"),
                opening + result.replace(claimant, "ИНН/КПП 990000 0218/990001001, ОГРН 1269900000226"),
                opening.replace(claimant, "ИНН 9900000225, ОГРН 12699000\n00215") + result,
                opening.replace(claimant, debtor) + result,
                opening.replace("к должнику", "к свидетелю") + result,
                opening.replace(debtor, "представитель: " + debtor) + result.replace(debtor, "представитель: " + debtor),
                opening.replace(debtor, "ООО «Иной субъект», " + debtor) + result.replace(debtor, "ООО «Иной субъект», " + debtor),
                opening.replace(debtor, "АНО «Иной субъект», " + debtor) + result.replace(debtor, "АНО «Иной субъект», " + debtor),
                opening.replace("Обществу", "гражданину в лице Общества") + result.replace("Общества", "гражданина в лице Общества"),
                opening.replace("Обществу", "не к Обществу") + result.replace("Общества", "не с Общества"),
            ):
                with self.subTest(other=other[-130:]):
                    text_layer.return_value = title + other
                    unverified = parse_file(path, expected_kad_case=CASE_NUMBER)
                    self.assertNotEqual(classify_card(unverified).reason, "review_entity_candidate")
                    self.assertFalse(unverified.inn.value)
        raster.assert_not_called()

    def test_pdf_date_check_verifies_the_printed_decision_date_before_the_announcement(self) -> None:
        from sro_robot.core.extract import parse

        source = kad_import.validate_source(source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        ))
        title = "Арбитражный суд Учебной области\nР Е Ш Е Н И Е\n"
        issue = "10.02.2026года\n"
        announcement = "Резолютивная часть решения оглашена 09.02.2026года\n"
        docket = f"г. Учебный Дело № {CASE_NUMBER}-21\n"
        body = "Арбитражный суд Учебной области\nв составе судьи.\nрассмотрев заявление.\n\f"
        good = title + docket + issue + announcement + body
        card = parse([good])
        self.assertEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        self.assertEqual(good[card.doc_date.source_start:card.doc_date.source_end], "10.02.2026")
        self.assertIsNone(kad_import.check_case(source, card))
        for altered in (
            good.replace(docket, "Ранее по делу приводится следующий текст:\n" + docket),
            good.replace(docket, "«\n" + docket).replace(body, "»\n" + body),
            "Суд приводит содержание приложенного судебного акта:\nПриложение 1\n" + good,
            "Судом цитируется содержание приложенного судебного акта:\nПриложение № 3\n" + good,
            "Приложение № 3\n" + good,
            good.replace(docket, docket + "Дело № А42-4321/2026\n"),
            good.replace(docket, docket.replace("-21", "-21 по предыдущему делу")),
            good.replace(announcement, ""),
            good.replace("часть решения", "часть определения"),
            good.replace("09.02.2026", "11.02.2026"),
        ):
            with self.subTest(altered=altered), self.assertRaises(kad_import.KadDocumentMismatch):
                kad_import.check_case(source, parse([altered]))

    def test_pdf_date_check_verifies_the_explicit_full_text_date(self) -> None:
        from sro_robot.core.extract import parse

        source = source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-09"}],
        )
        heading = "Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
        docket = f"Дело № {CASE_NUMBER}\n"
        announcement = "Резолютивная часть решения объявлена 09.02.2026.\n"
        full_date = "Полный текст решения изготовлен 10.02.2026.\n"
        body = "Арбитражный суд Учебной области в составе судьи.\nРассмотрев заявление.\n\f"
        good = heading + docket + announcement + full_date + body
        for wording in ("объявлена", "объявлена в судебном заседании", "оглашена в открытом судебном заседании"):
            with self.subTest(wording=wording):
                reading = good.replace("объявлена", wording)
                card = parse([reading, reading])
                self.assertEqual(card.doc_date.value, "10.02.2026")
                self.assertEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
                self.assertEqual(card.doc_date.source_page, 1)
                self.assertEqual(reading[card.doc_date.source_start:card.doc_date.source_end], "10.02.2026")
                self.assertIsNone(kad_import.check_case(source, card))

        for readings in (
            [good.replace(announcement, "")],
            [good.replace(heading, "РЕШЕНИЕ\n")],
            [good.replace("09.02.2026", "09.02.2025")],
            [good.replace(heading, "Суд цитирует:\n" + heading)],
            [good.replace(docket, "«\n" + docket).replace(body, "»\n" + body)],
            [good.replace(full_date, "\f" + full_date)],
            [good + "РЕШЕНИЕ\n" + docket + "13.02.2026\n"],
            [good, good.replace("10.02.2026", "11.02.2026")],
            [good.replace(docket, "Дело № А42-4321/2026\n")],
            [good.replace(announcement, "Резолютивная часть решения объявлена в другом судебном заседании 09.02.2026.\n")],
        ):
            with self.subTest(readings=readings), self.assertRaises(kad_import.KadDocumentMismatch):
                kad_import.check_case(source, parse(readings))

    def test_source_digest_is_stable_and_binds_selection_metadata(self) -> None:
        source = kad_import.validate_source(source_payload())
        reordered = dict(reversed(list(source.items())))
        altered = {**source, "selectionReason": "different"}

        self.assertEqual(kad_import.source_digest(source), kad_import.source_digest(reordered))
        self.assertNotEqual(kad_import.source_digest(source), kad_import.source_digest(altered))


class KadBrowserImportHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.user = User(
            id=91,
            login="synthetic-kad-import-user",
            full_name="Synthetic KAD Import User",
            password_hash="unused-synthetic-hash",
            sro_login="",
            is_active=True,
        )
        self.db = MagicMock()
        self.operation = SimpleNamespace(id=801)
        self.document = SimpleNamespace(id=901, source_metadata=None)
        self.item = SimpleNamespace(id=1001)
        self.task = SimpleNamespace(id=1101, recognized={}, document=self.document)
        self.decision = SimpleNamespace(
            operation=self.operation,
            task=None,
            is_new=True,
            source_identity_sha256="b" * 64,
            generation=1,
            parent_run_id=None,
            parent_task_id=None,
            request_receipt=SimpleNamespace(operation_id=None),
            run_reason=None,
        )
        app.dependency_overrides[current_user] = lambda: self.user
        app.dependency_overrides[get_session] = lambda: self.db
        self.client = TestClient(app)
        sro_preview_patch = patch("app.workers.queues.enqueue_sro_form_preview")
        task_route_sro_preview_patch = patch("app.api.routes_tasks.enqueue_sro_form_preview")
        self.patches = [
            patch("app.api.routes_kad_import.kad_operations.begin_import", return_value=self.decision),
            patch("app.api.routes_kad_import.kad_operations.complete_import"),
            patch("app.api.routes_kad_import.kad_operations.receipt_operation", return_value=None),
            patch("app.api.routes_kad_import.tasks.operation_tasks", return_value=[self.task]),
            patch("app.api.routes_kad_import.tasks.intake_manifest", return_value="a" * 64),
            patch("app.api.routes_kad_import.tasks.store_document", return_value=self.document),
            patch("app.api.routes_kad_import.tasks.create_intake_item", return_value=self.item),
            patch("app.api.routes_kad_import.tasks.create_task", return_value=self.task),
            patch("app.api.routes_kad_import.outbox.create_intake_intent", return_value=1201),
            patch("app.api.routes_kad_import.outbox.dispatch_required"),
            patch("app.api.routes_kad_import.tasks.log_intake_replay"),
            sro_preview_patch,
            task_route_sro_preview_patch,
        ]
        self.mocks = [item.start() for item in self.patches]
        (
            self.begin_import,
            self.complete_import,
            self.receipt_operation,
            self.operation_tasks,
            self.intake_manifest,
            self.store_document,
            self.create_item,
            self.create_task,
            self.create_intent,
            self.dispatch,
            self.log_replay,
            self.sro_preview_enqueue,
            self.task_route_sro_preview_enqueue,
        ) = self.mocks

    def tearDown(self) -> None:
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        app.dependency_overrides.pop(current_user, None)
        app.dependency_overrides.pop(get_session, None)

    @staticmethod
    def form_data(source: dict | None = None, key: str = "1" * 48, filename: str = "ignored.pdf"):
        return {
            "idempotency_key": key,
            "source": json.dumps(source if source is not None else source_payload(), ensure_ascii=False),
            "file": (filename, PDF_BYTES, "application/pdf"),
        }

    def post(self, *, source: dict | None = None, key: str = "1" * 48,
             file: bytes = PDF_BYTES, reprocess: str = "false", employee: str | None = None):
        return self.client.post(
            "/kad-helper/import",
            data={
                "idempotency_key": key,
                "source": json.dumps(source if source is not None else source_payload(), ensure_ascii=False),
                "reprocess": reprocess,
                **({"employee": employee} if employee is not None else {}),
            },
            files={"file": ("ignored.pdf", file, "application/pdf")},
            headers={"Origin": "http://testserver"},
        )

    def test_inspection_requires_current_employee_and_disallows_automatic_reprocessing(self):
        source = source_payload(selectionReason=kad_import.OFFICE_INSPECTION)
        self.assertEqual(self.post(source=source).status_code, 422)
        self.assertEqual(self.post(source=source, employee=str(self.user.id), reprocess="true").status_code, 422)
        self.begin_import.assert_not_called()
        self.assertEqual(self.post(source=source, employee=str(self.user.id)).status_code, 200)

    def test_authenticated_import_creates_occurrence_task_and_ocr_intent_only(self) -> None:
        response = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "task_url": "/tasks/1101", "queued": True, "reused": False, "run_generation": 1,
        })
        self.begin_import.assert_called_once()
        args = self.begin_import.call_args.kwargs
        self.assertEqual(args["user_id"], self.user.id)
        self.assertEqual(args["request_key"], "1" * 48)
        self.assertEqual(args["source"], kad_import.validate_source(source_payload()))
        self.assertFalse(args["reprocess"])
        self.store_document.assert_called_once_with(self.db, "kad-document.pdf", PDF_BYTES, IntakeSource.kad, self.user.id)
        self.create_item.assert_called_once()
        self.create_task.assert_called_once()
        self.assertEqual(self.task.recognized[kad_import.SOURCE_KEY]["sha256"], hashlib.sha256(PDF_BYTES).hexdigest())
        self.assertEqual(self.task.recognized[kad_import.SOURCE_KEY]["run_generation"], 1)
        self.complete_import.assert_called_once_with(self.db, self.decision, self.task, self.user.id)
        self.create_intent.assert_called_once_with(self.db, task_id=1101, operation_id=801, job_kind="ocr")
        self.dispatch.assert_called_once_with(self.db, 1201)
        self.assertTrue(self.db.commit.called)
        self.sro_preview_enqueue.assert_not_called()
        self.task_route_sro_preview_enqueue.assert_not_called()

    def test_import_requires_the_original_employee_when_the_helper_supplies_its_owner(self) -> None:
        rejected = self.post(employee=str(self.user.id + 1))
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["detail"]["code"], "kad_employee_changed")
        self.begin_import.assert_not_called()
        self.store_document.assert_not_called()
        self.dispatch.assert_not_called()
        accepted = self.post(employee=str(self.user.id))
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(self.begin_import.call_args.kwargs["user_id"], self.user.id)

    def failed_date_check(self, candidates=None):
        self.document.content_hash = hashlib.sha256(PDF_BYTES).hexdigest()
        self.document.stored_path = f"/synthetic/{self.document.content_hash}.pdf"
        source = source_payload(
            actDate="2026-02-09", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=candidates or [{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-10"}],
        )
        failed = SimpleNamespace(
            id=1100, status=TaskStatus.failed, error=kad_import.ACT_DATE_MISMATCH,
            recognized={kad_import.SOURCE_KEY: {**source, "sha256": self.document.content_hash}},
            document=self.document,
            intake_item=SimpleNamespace(source=IntakeSource.kad, document_id=self.document.id),
        )
        self.db.scalar.return_value = "problem"
        self.db.get.return_value = failed
        return failed

    def test_staff_can_correct_date_using_the_already_stored_pdf(self) -> None:
        failed = self.failed_date_check()
        self.decision.generation = 2
        self.decision.parent_task_id = failed.id
        self.decision.run_reason = "corrected_pdf_date"
        with patch("app.api.routes_kad_import.read_document", return_value=(PDF_BYTES, "application/pdf", ".pdf")):
            response = self.client.post(
                "/tasks/1100/check-stored-kad-date?registry=assignments",
                data={"employee": self.user.id, "act_date": "2026-02-10"}, headers={"Origin": "http://testserver"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/tasks/1101?registry=assignments")
        self.store_document.assert_not_called()
        self.assertEqual(self.begin_import.call_args.kwargs["correction_of"], failed.id)
        source = self.task.recognized[kad_import.SOURCE_KEY]
        self.assertEqual(source["selectionReason"], "employee_rechecked_stored_pdf")
        self.assertEqual(source["actDate"], "2026-02-10")
        self.assertEqual(source["candidates"], failed.recognized[kad_import.SOURCE_KEY]["candidates"])
        self.assertEqual(source["reprocessed_from_task_id"], failed.id)
        self.assertEqual(failed.recognized[kad_import.SOURCE_KEY]["actDate"], "2026-02-09")
        self.create_intent.assert_called_once_with(self.db, task_id=1101, operation_id=801, job_kind="ocr")
        self.sro_preview_enqueue.assert_not_called()

    def test_staff_can_recheck_an_unverified_caption_on_the_original_requested_date(self) -> None:
        failed = self.failed_date_check()
        form = {"employee": self.user.id, "act_date": "2026-02-09"}
        url = "/tasks/1100/check-stored-kad-date"
        with patch("app.api.routes_kad_import.read_document", return_value=(PDF_BYTES, "application/pdf", ".pdf")) as read:
            rejected = self.client.post(url, data=form, headers={"Origin": "http://testserver"}, follow_redirects=False)
            self.assertEqual(rejected.headers["location"], "/tasks/1100?kad_date_retry=invalid_date")
            read.assert_not_called()
            failed.error = kad_import.ACT_DATE_CAPTION_UNVERIFIED
            response = self.client.post(url, data=form, headers={"Origin": "http://testserver"}, follow_redirects=False)
        self.assertEqual(response.headers["location"], "/tasks/1101")
        self.assertEqual(self.begin_import.call_args.kwargs["correction_of"], failed.id)
        self.assertTrue(self.begin_import.call_args.kwargs["reprocess"])
        self.assertFalse(self.store_document.called)
        source = self.task.recognized[kad_import.SOURCE_KEY]
        self.assertEqual(source["actDate"], form["act_date"])
        self.assertEqual(source["selectionReason"], kad_import.STORED_PDF_DATE_CHECK)
        self.sro_preview_enqueue.assert_not_called()

    def test_browser_import_cannot_claim_a_stored_pdf_correction(self) -> None:
        source = source_payload(actDate="2026-02-11", selectionReason=kad_import.STORED_PDF_DATE_CHECK)
        self.assertEqual(self.post(source=source).status_code, 422)
        self.begin_import.assert_not_called()

    def test_stored_date_check_requires_the_office_origin(self) -> None:
        self.failed_date_check()
        response = self.client.post(
            "/tasks/1100/check-stored-kad-date", data={"employee": self.user.id, "act_date": "2026-02-10"},
            headers={"Origin": "https://unrelated.example"}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)
        self.begin_import.assert_not_called()

    def test_stored_date_check_cannot_select_another_visible_act(self) -> None:
        self.failed_date_check([
            {"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-10"},
            {"url": PDF_URL.replace("act.pdf", "other.pdf"), "label": "Another act", "actDate": "2026-02-11"},
        ])
        with patch("app.api.routes_kad_import.read_document") as read:
            response = self.client.post(
                "/tasks/1100/check-stored-kad-date", data={"employee": self.user.id, "act_date": "2026-02-11"},
                headers={"Origin": "http://testserver"}, follow_redirects=False,
            )
        self.assertEqual(response.headers["location"], "/tasks/1100?kad_date_retry=other_document")
        read.assert_not_called()
        self.begin_import.assert_not_called()

    def test_stored_date_check_rejects_an_unverified_original(self) -> None:
        failed = self.failed_date_check()
        with patch("app.api.routes_kad_import.read_document", side_effect=FileNotFoundError) as read:
            response = self.client.post(
                "/tasks/1100/check-stored-kad-date", data={"employee": self.user.id, "act_date": "2026-02-10"},
                headers={"Origin": "http://testserver"}, follow_redirects=False,
            )
        self.assertEqual(response.headers["location"], "/tasks/1100?kad_date_retry=missing_pdf")
        self.assertEqual(read.call_args.args[:2], (failed.document.stored_path, failed.document.content_hash))
        self.begin_import.assert_not_called()
        self.create_intent.assert_not_called()

    def test_stored_date_check_opens_the_durable_task_when_queue_delivery_is_uncertain(self) -> None:
        self.failed_date_check()
        self.dispatch.side_effect = QueueUnavailable("synthetic queue failure")
        with patch("app.api.routes_kad_import.read_document", return_value=(PDF_BYTES, "application/pdf", ".pdf")):
            response = self.client.post(
                "/tasks/1100/check-stored-kad-date", data={"employee": self.user.id, "act_date": "2026-02-10"},
                headers={"Origin": "http://testserver"}, follow_redirects=False,
            )
        self.assertEqual(response.headers["location"], "/tasks/1101?ocr_retry=pending")
        self.db.commit.assert_called_once()
        self.dispatch.assert_called_once_with(self.db, 1201)

    def test_import_persists_the_server_run_reason_with_its_source_parent(self) -> None:
        self.decision.generation = 2
        self.decision.parent_task_id = 990
        self.decision.run_reason = "changed_pdf"

        response = self.post(source=source_payload(run_reason="requested_reprocess"))

        self.assertEqual(response.status_code, 200)
        retained = self.task.recognized[kad_import.SOURCE_KEY]
        self.assertEqual(retained["run_reason"], "changed_pdf")
        self.assertEqual(retained["run_generation"], 2)
        self.assertEqual(retained["reprocessed_from_task_id"], 990)

    def test_employee_selected_pdf_import_keeps_the_full_case_candidate_inventory(self) -> None:
        other_url = PDF_URL.replace("act.pdf", "other.pdf")
        source = source_payload(
            selectedUrl=other_url,
            selectionReason="employee_selected_visible_document",
            candidates=[
                {"url": PDF_URL, "label": "Synthetic decision", "actDate": "2024-02-29"},
                {"url": other_url, "label": "Synthetic definition", "actDate": "2024-03-01"},
            ],
        )
        response = self.post(source=source)

        self.assertEqual(response.status_code, 200)
        retained = self.task.recognized[kad_import.SOURCE_KEY]
        self.assertEqual(retained["selectedUrl"], other_url)
        self.assertEqual(retained["selectionReason"], "employee_selected_visible_document")
        self.assertEqual(retained["candidates"], source["candidates"])
        self.assertEqual(retained["sha256"], hashlib.sha256(PDF_BYTES).hexdigest())
        self.assertEqual(self.begin_import.call_args.kwargs["source"], kad_import.validate_source(source))

    def test_duplicate_replay_returns_same_task_without_storing_new_blob(self) -> None:
        self.decision.is_new = False
        self.decision.task = self.task

        response = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "task_url": "/tasks/1101", "queued": True, "reused": True, "run_generation": 1,
        })
        self.log_replay.assert_called_once_with(self.db, [self.task], self.user.id, unittest.mock.ANY)
        self.store_document.assert_not_called()
        self.create_item.assert_not_called()
        self.create_task.assert_not_called()
        self.create_intent.assert_called_once_with(self.db, task_id=1101, operation_id=801, job_kind="ocr")

    def test_explicit_reprocess_intent_is_bound_to_server_operation(self) -> None:
        response = self.post(key="a" * 48, reprocess="true")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.begin_import.call_args.kwargs["reprocess"])
        self.complete_import.assert_called_once_with(self.db, self.decision, self.task, self.user.id)

    def test_invalid_reprocess_mode_is_rejected_before_intake(self) -> None:
        response = self.post(key="b" * 48, reprocess="yes")

        self.assertEqual(response.status_code, 422)
        self.begin_import.assert_not_called()
        self.store_document.assert_not_called()

    def test_idempotency_conflict_returns_409_before_document_or_queue_work(self) -> None:
        self.begin_import.side_effect = kad_operations.KadSourceConflict("conflict")

        response = self.post()

        self.assertEqual(response.status_code, 409)
        self.store_document.assert_not_called()
        self.create_task.assert_not_called()
        self.create_intent.assert_not_called()
        self.dispatch.assert_not_called()

    def test_invalid_pdf_or_provenance_is_rejected_before_intake(self) -> None:
        for source, content, expected in (
            (source_payload(), b"not a PDF", 422),
            (source_payload(candidates=[]), PDF_BYTES, 422),
            (source_payload(selectionReason="only_visible_document"), PDF_BYTES, 422),
        ):
            with self.subTest(expected=expected, content=content[:8]):
                self.begin_import.reset_mock()
                self.store_document.reset_mock()
                response = self.post(source=source, file=content)
                self.assertEqual(response.status_code, expected)
                self.begin_import.assert_not_called()
                self.store_document.assert_not_called()

    def test_oversize_pdf_is_rejected_before_intake(self) -> None:
        oversized = b"%PDF-1.4\n" + b"x" * 40 + b"\n%%EOF"
        with patch("app.api.routes_kad_import.settings.upload_max_file_bytes", len(PDF_BYTES)):
            response = self.post(file=oversized)

        self.assertEqual(response.status_code, 413)
        self.begin_import.assert_not_called()
        self.store_document.assert_not_called()

    def test_cross_origin_import_is_rejected_before_auth_or_intake(self) -> None:
        response = self.client.post(
            "/kad-helper/import",
            data={
                "idempotency_key": "1" * 48,
                "source": json.dumps(source_payload(), ensure_ascii=False),
            },
            files={"file": ("ignored.pdf", PDF_BYTES, "application/pdf")},
            headers={"Origin": "https://attacker.invalid"},
        )

        self.assertEqual(response.status_code, 403)
        self.begin_import.assert_not_called()
        self.store_document.assert_not_called()

    def test_queue_unavailable_returns_durable_receipt_without_claiming_queued(self) -> None:
        self.dispatch.side_effect = QueueUnavailable("SyntheticQueueUnavailable")

        response = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "task_url": "/tasks/1101", "queued": False, "reused": False, "run_generation": 1,
        })
        self.db.commit.assert_called_once()
        self.dispatch.assert_called_once_with(self.db, 1201)
        self.sro_preview_enqueue.assert_not_called()

    def test_receipt_returns_task_for_owned_import_key(self) -> None:
        key = "2" * 48
        self.db.scalar.return_value = self.operation
        self.task.recognized = {kad_import.SOURCE_KEY: {"provider": "kad.arbitr.ru"}}

        response = self.client.get(f"/kad-helper/receipt/{key}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"task_url": "/tasks/1101"})
        self.db.scalar.assert_called_once()
        statement = self.db.scalar.call_args.args[0]
        compiled = statement.compile()
        self.assertIn("intake_operation.user_id", str(statement))
        self.assertIn("intake_operation.idempotency_key", str(statement))
        self.assertIn(self.user.id, compiled.params.values())
        self.assertIn(key, compiled.params.values())
        self.operation_tasks.assert_called_once_with(self.db, self.operation.id)
        self.dispatch.assert_not_called()
        self.create_intent.assert_not_called()
        self.db.commit.assert_not_called()
        self.store_document.assert_not_called()

    def test_receipt_rejects_invalid_key_before_database_lookup(self) -> None:
        response = self.client.get("/kad-helper/receipt/not-a-hex-key")

        self.assertEqual(response.status_code, 422)
        self.db.scalar.assert_not_called()
        self.operation_tasks.assert_not_called()
        self.dispatch.assert_not_called()
        self.db.commit.assert_not_called()
        self.store_document.assert_not_called()

    def test_receipt_returns_not_found_for_unknown_owned_key(self) -> None:
        self.db.scalar.return_value = None

        response = self.client.get(f"/kad-helper/receipt/{'3' * 48}")

        self.assertEqual(response.status_code, 404)
        self.db.scalar.assert_called_once()
        self.operation_tasks.assert_not_called()
        self.dispatch.assert_not_called()
        self.db.commit.assert_not_called()
        self.store_document.assert_not_called()

    def test_receipt_rejects_operation_without_kad_task_provenance(self) -> None:
        self.db.scalar.return_value = self.operation
        self.task.recognized = {"some_other_source": {"provider": "synthetic"}}

        response = self.client.get(f"/kad-helper/receipt/{'4' * 48}")

        self.assertEqual(response.status_code, 409)
        self.operation_tasks.assert_called_once_with(self.db, self.operation.id)
        self.dispatch.assert_not_called()
        self.create_intent.assert_not_called()
        self.db.commit.assert_not_called()
        self.store_document.assert_not_called()


class KadTaskProvenanceTests(unittest.TestCase):
    def test_pdf_date_check_retains_recognition_for_review_without_automatic_drafts(self):
        from app.services import assignments
        from sro_robot.core.extract import parse

        card = parse(["Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
                      f"Дело № {CASE_NUMBER}\n10 февраля 2026 г.\n"
                      "Арбитражный суд Учебной области в составе судьи.\n"
                      "Должник: Иванов Иван Иванович (ИНН 990000000041)\nУСТАНОВИЛ:\n\f"])
        self.assertIsNone(assignments.automatic_preparation_reason(card))
        for reason in (kad_import.PDF_DATE_CHECK, kad_import.STORED_PDF_DATE_CHECK):
            with self.subTest(reason=reason):
                provenance = kad_import.validate_source(source_payload(
                    actDate="2026-02-10", selectionReason=reason,
                    candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
                ), allow_stored_pdf=True)
                task = SimpleNamespace(id=70, status=TaskStatus.recognizing,
                                       recognized={kad_import.SOURCE_KEY: provenance},
                                       assignee_id=4, scenario="person_card")
                db = MagicMock()
                with (patch.object(tasks, "lock_task_for_update"),
                      patch.object(assignments, "prepare_debtor_card_from_ocr") as prepare,
                      patch.object(assignments, "prepare_kad_assignment") as create):
                    self.assertTrue(tasks.save_recognized(db, task, card))
                prepare.assert_not_called()
                create.assert_not_called()
                self.assertEqual(task.status, TaskStatus.needs_review)
                self.assertEqual(task.recognized[kad_import.SOURCE_KEY], provenance)

    def test_dated_kad_recognition_stages_assignment_only_from_qualified_debtor(self):
        from app.services import assignments
        from sro_robot.core.extract import parse

        date = "2026-02-10"
        provenance = kad_import.validate_source(source_payload(
            actDate=date, candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": date}],
        ))
        card = parse(["Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
                      f"Дело № {CASE_NUMBER}\n10 февраля 2026 г.\n"
                      "Должник: Иванов Иван Иванович (ИНН 990000000041)\nУСТАНОВИЛ:\n"])
        self.assertIsNone(assignments.automatic_preparation_reason(card))
        for prepared in (None, SimpleNamespace(id=1)):
            task = SimpleNamespace(id=70, status=TaskStatus.recognizing,
                                   recognized={kad_import.SOURCE_KEY: provenance},
                                   assignee_id=4, scenario="person_card")
            db = MagicMock()
            with (patch.object(tasks, "lock_task_for_update"),
                  patch.object(assignments, "prepare_debtor_card_from_ocr", return_value=prepared),
                  patch.object(assignments, "prepare_kad_assignment") as create):
                self.assertTrue(tasks.save_recognized(db, task, card))
            if prepared is None:
                create.assert_not_called()
            else:
                create.assert_called_once_with(db, task, prepared)
            self.assertEqual(task.status, TaskStatus.needs_review)

    def test_draft_does_not_copy_appointment_hints_for_different_dates_or_people(self):
        from app.services import assignments

        task = SimpleNamespace(id=61, case_number=CASE_NUMBER, assignee_id=7)
        debtor = SimpleNamespace(id=62, display_name="Иванов Иван Иванович",
                                 values={"doc_date": {"value": "10.02.2026"}})
        for date, name, hearing in (
            ("10.02.2026", debtor.display_name, "21.03.2026"),
            ("09.02.2026", debtor.display_name, ""),
            ("10.02.2026", "Петров Пётр Петрович", ""),
        ):
            db = MagicMock()
            db.scalar.return_value = None
            with patch.object(assignments, "appointment_source_fields", return_value={
                "case_number": CASE_NUMBER, "doc_date": date, "debtor_name": name, "hearing_date": "21.03.2026",
            }):
                draft = assignments.prepare_kad_assignment(db, task, debtor)
            self.assertEqual(draft.values["next_hearing"], hearing)
            self.assertFalse(draft.values.get("practitioner"))
            self.assertEqual(draft.status, "awaiting_information")
            self.assertTrue(draft.values[assignments._KAD_PREPARED])
            db.add.assert_called_once_with(draft)

    def test_prepared_draft_keeps_same_name_applicant_in_source_evidence_only(self):
        from app.services import assignments

        task = SimpleNamespace(id=61, case_number=CASE_NUMBER, assignee_id=7)
        debtor = SimpleNamespace(id=62, display_name="Иванов Иван Иванович",
                                 values={"doc_date": {"value": "10.02.2026"}})
        for applicant, displayed in (
            ("Иванова Ивана Ивановича", ""),
            ("Петров Пётр Петрович", "Петров Пётр Петрович"),
        ):
            with self.subTest(applicant=applicant):
                db = MagicMock()
                db.scalar.return_value = None
                with patch.object(assignments, "appointment_source_fields", return_value={
                    "case_number": CASE_NUMBER, "doc_date": "10.02.2026", "applicant": applicant,
                }):
                    draft = assignments.prepare_kad_assignment(db, task, debtor)
                self.assertEqual(draft.values["applicant"], displayed)
                self.assertEqual(draft.values["_appointment_source_values"]["applicant"], applicant)

    def test_rejected_unreviewed_pair_keeps_evidence_and_releases_reserved_inn(self):
        from app.services import assignments

        db = MagicMock()
        debtor = SimpleNamespace(id=12, inn="990000000041", values={"inn": {"value": "990000000041"}},
                                 version=1)
        draft = SimpleNamespace(id=13, debtor_card_id=debtor.id, version=1, status="awaiting_information",
                                values={assignments._KAD_PREPARED: True, "case_date": "10.02.2026"})
        db.scalar.side_effect = [debtor, draft]
        assignments.retire_unreviewed_debtor_preparation(db, SimpleNamespace(id=9), 23)
        self.assertIsNone(debtor.inn)
        self.assertEqual(debtor.values["inn"]["value"], "990000000041")
        self.assertEqual(draft.status, "draft")
        self.assertTrue(draft.values[assignments._KAD_PREPARED])
        self.assertTrue(draft.values["_kad_source_rejected"])
        self.assertEqual((debtor.version, draft.version), (2, 2))

    def test_recognition_preserves_import_provenance_on_task_not_shared_document(self) -> None:
        from sro_robot.core.models import DebtorCard, Field

        document = SimpleNamespace(source_metadata=None)
        first_source = {**kad_import.validate_source(source_payload()), "sha256": hashlib.sha256(PDF_BYTES).hexdigest()}
        second_source = {**kad_import.validate_source(source_payload(requestId="87654321-4321-4321-4321-cba987654321")), "sha256": hashlib.sha256(PDF_BYTES).hexdigest()}
        first = SimpleNamespace(id=201, status=TaskStatus.recognizing, recognized={kad_import.SOURCE_KEY: first_source}, document=document)
        second = SimpleNamespace(id=202, status=TaskStatus.recognizing, recognized={kad_import.SOURCE_KEY: second_source}, document=document)
        db = MagicMock()
        card = DebtorCard(case_number=Field(value=CASE_NUMBER, confidence=1.0, source="synthetic"))

        with patch.object(tasks, "lock_task_for_update"):
            self.assertTrue(tasks.save_recognized(db, first, card))
            self.assertTrue(tasks.save_recognized(db, second, card))

        self.assertEqual(first.recognized[kad_import.SOURCE_KEY], first_source)
        self.assertEqual(second.recognized[kad_import.SOURCE_KEY], second_source)
        self.assertIsNone(document.source_metadata)
        self.assertEqual(first.status, TaskStatus.needs_review)
        self.assertEqual(second.status, TaskStatus.needs_review)


if __name__ == "__main__":
    unittest.main()
