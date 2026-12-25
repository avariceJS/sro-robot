"""Cloud worker routing and evidence trust boundaries using synthetic data."""

from io import BytesIO
import json
from urllib.error import HTTPError
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.db.models import Task, TaskStatus
from app.services import kad_import, person_submission, tasks
from app.services.assignments import automatic_preparation_reason
from app.services.fields import review_fields
from app.workers import jobs
from sro_robot.core import deepseek, ocr
from sro_robot.core.extract import ACT_CAPTION_DATE_SOURCE
from sro_robot.core.models import DebtorCard, card_to_fields
from tests.test_kad_browser_import import CASE_NUMBER, PDF_URL, source_payload

LIMITS = dict(max_pdf_pages=80, max_image_pixels=12_000_000, max_tiff_frames=80)
TEXT = (
    "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
    f"Дело № {CASE_NUMBER}\n10.02.2026\n"
    "Арбитражный суд Учебной области в составе судьи.\n"
    "Должник: Тестов (Пробный) Иван Иванович (ИНН 990000000041).\n"
    "УСТАНОВИЛ:\n"
)


def fields(**values):
    return {name: {"value": values[name][0], "quote": values[name][1], "page": 1}
            if name in values else {"value": None}
            for name in deepseek.REQUEST_FIELDS}


class DeepSeekRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.remote = deepseek.DeepSeek("synthetic-key", ocr.OcrBudget())
        self.fields = fields(
            last_name=("Тестов (Пробный)", "Тестов (Пробный) Иван Иванович"),
            first_name=("Иван", "Тестов (Пробный) Иван Иванович"),
            middle_name=("Иванович", "Тестов (Пробный) Иван Иванович"),
            case_number=(CASE_NUMBER, f"Дело № {CASE_NUMBER}"),
            doc_date=("10.02.2026", "10.02.2026"),
            doc_type=("Определение", "ОПРЕДЕЛЕНИЕ"),
            inn=("990000000041", "ИНН 990000000041"),
        )

    def test_repeated_name_uses_only_the_matching_bankruptcy_subject_on_claimed_page(self):
        quote = "Иванова Ивана Ивановича"
        name = fields(last_name=("Иванов", quote), first_name=("Иван", quote), middle_name=("Иванович", quote))
        header = "В деле о несостоятельности (банкротстве) гражданина " + quote
        page = header + ", город Учебный. Установил: по ходатайству " + quote
        card = deepseek._to_card(name, [page])
        for key in deepseek.NAME_FIELDS:
            field = getattr(card, key)
            self.assertEqual(field.source_start, page.index(quote))
            self.assertEqual(page[field.source_start:field.source_end], quote)
            self.assertTrue(field.warning)
        self.assertFalse(card.inn.value)
        self.assertIsNone(deepseek._to_card(name, [page + ". " + header]).last_name.source_start)
        self.assertIsNone(deepseek._to_card(name, ["Титул", page]).first_name.source_start)
        name["last_name"]["value"] = "Сидоров"
        self.assertIsNone(deepseek._to_card(name, [page]).first_name.source_start)

    def test_petition_registration_after_judge_is_a_bounded_review_suggestion(self):
        address = "123456, Учебный край, район Примерный, село Тестовое, ул. Садовая, д. 4"
        name = "Тестов Иван Иванович"
        page = ("В составе судьи Примерова А.А., рассмотрев заявление Тестова Ивана Ивановича "
                "(дата рождения: 01.01.1990, место рождения: город Учебный, адрес регистрации: "
                + address.replace("район", "\nрайон") + ", ИНН 990000000041) "
                "о признании его несостоятельным (банкротом). " + name + " (далее - должник) обратился в суд. "
                "Регистрационный номер в реестре управляющих.")
        data = fields(last_name=("Тестов", name), first_name=("Иван", name), middle_name=("Иванович", name),
                      inn=("990000000041", "ИНН 990000000041"))
        self.assertFalse(deepseek._to_card(data, [page]).address.value)
        data["address"] = {"value": address, "quote": address, "page": 1}
        data["address_kind"] = {"value": "registration", "quote": "адрес регистрации: " + address, "page": 1}
        card = deepseek._to_card(data, [page])
        self.assertEqual((card.address.value, card.address_kind.value), (address, "registration"))
        self.assertTrue(card.address.warning)
        self.assertTrue(automatic_preparation_reason(card))
        start, end = card.address.source_start, card.address.source_end
        self.assertEqual(" ".join(page[start:end].split()), address)
        data["address"] = {"value": None}
        for changed in (
            page.replace("регистрации", "проживания"), page.replace("Тестова", "Иванова"),
            page.replace("его", "другого лица"), page.replace("123456,", "123456, созаемщик Иванов,"),
            page + "\fАдрес регистрации: г. Иной, д. 2", page + "\fПрописан по адресу: г. Иной, д. 2",
            page + "\nДолжник: Тестов Иван Иванович ИНН 990000000115",
            page + "\nДолжник: Тестов Иван Иванович инн № 990000000115",
            page.replace("адрес регистрации", "представитель, адрес регистрации"),
        ):
            with self.subTest(changed=changed):
                self.assertFalse(deepseek._to_card(data, changed.split("\f")).address.value)

    def assert_review_only(self, card, address):
        self.assertEqual(card.address.value, address)
        self.assertTrue(card.address.warning)
        task = Task(scenario="person_card", status=TaskStatus.needs_review,
                    recognized=card_to_fields(card), values={})
        self.assertFalse(person_submission._allowed_address(task, card))
        row = next(row for row in review_fields(task) if row.attr == "address")
        self.assertEqual(row.value, address)
        self.assertTrue(row.warning)
        self.assertFalse(row.omission_note)

    def test_unfamiliar_wording_survives_review_and_employee_edits_win(self):
        value = "г. Учебный, д. 4"
        label = "Постоянная прописка гражданина по месту жительства — " + value
        data = fields(address=(value, value), address_kind=("registration", label))
        card = deepseek._to_card(data, [label])
        self.assert_review_only(card, value)
        task = Task(scenario="person_card", status=TaskStatus.needs_review,
                    recognized=card_to_fields(card), values={})
        for edit in (value, "г. Учебный, д. 7", ""):
            task.values = tasks._review_values(task, {"address": edit, "address_kind": "registration"})
            self.assertEqual(task.values["address"], edit)
            self.assertEqual(next(row.value for row in review_fields(task) if row.attr == "address"), edit)

    def test_registration_proposal_can_be_reviewed_even_when_not_located(self):
        value = "г. Учебный, д. 4"
        label = "Адрес регистрации: " + value
        data = fields(address=(value, value), address_kind=("registration", label))
        card = deepseek._to_card(data, ["Другой текст", label])
        self.assert_review_only(card, value)
        self.assertIsNone(card.address.source_start)
        self.assertFalse(card.address.source_boxes)
        card = deepseek._to_card(data, [label])
        self.assertFalse(card.address.warning)
        task = Task(scenario="person_card", recognized=card_to_fields(card))
        self.assertTrue(person_submission._allowed_address(task, card))

    def test_staff_registration_survives_recognition_warnings_only_for_the_approved_values(self):
        value = "г. Учебный, д. 4"
        label = "Адрес регистрации: " + value
        data = fields(address=(value, value), address_kind=("registration", label))
        for page in ("В составе судьи Примерова, рассмотрев заявление Тестова (" + label + ")",
                     "Не удалось найти цитату на странице"):
            with self.subTest(page=page):
                card = deepseek._to_card(data, [page])
                self.assert_review_only(card, value)
                task = Task(scenario="person_card", status=TaskStatus.needs_review,
                            recognized=card_to_fields(card), values={})
                shown = {row.attr: row.value for row in review_fields(task)}
                task.values = tasks._review_values(task, shown)
                self.assertFalse(person_submission._allowed_address(task, card))
                task.approved_by_id = 1
                task.status = TaskStatus.approved
                self.assertTrue(person_submission._allowed_address(task, card))
                self.assertTrue(automatic_preparation_reason(card))
                task.values["address_kind"] = "postal"
                self.assertFalse(person_submission._allowed_address(task, card))
                task.values.update(address=value + "А", address_kind="registration")
                self.assertFalse(person_submission._allowed_address(task, card))

    def test_proposed_registration_is_bound_to_the_petitioner_before_review(self):
        address = "123456, Учебный край, г. Примерный, ул. Садовая, д. 4А"
        label = "адрес регистрации: " + address
        for repeated in (False, True):
            name = "Тестова Ивана Ивановича" if repeated else "Малина Алексея Ивановича"
            data = fields(
                last_name=("Тестов" if repeated else "Малин", name),
                first_name=("Иван" if repeated else "Алексей", name),
                middle_name=("Иванович", name), address=(address, address),
                address_kind=("registration", label),
            )
            bio = "дата рождения: 01.01.1990, "
            if repeated:
                data["inn"] = {"value": "990000000041", "quote": "ИНН 990000000041", "page": 1}
                bio = "01.01.1990 г.р., место рождения: г. Учебный, ИНН 990000000041, СНИЛС 000-000-000 00, "
            intro = "заявление " if repeated else "вопрос о принятии к производству заявления "
            petition = (intro + name + " (" + bio + label.replace("ул.", "\nул.") + ") о признании "
                        + ("его " if repeated else "") + "несостоятельным (банкротом)")
            page = "В составе судьи Примерова А.А., рассмотрев " + petition + ". УСТАНОВИЛ:"
            pages = [page + " " + petition, petition] if repeated else [page]
            card = deepseek._to_card(data, pages)
            task = Task(scenario="person_card", status=TaskStatus.needs_review,
                        recognized=card_to_fields(card), values={})
            row = next(row for row in review_fields(task) if row.attr == "address")
            self.assertEqual(row.value, address)
            self.assertEqual(row.source_page, 1)
            self.assertEqual(row.source_start, page.index("123456"))
            self.assertEqual(" ".join(page[row.source_start:row.source_end].split()), address)
            self.assertTrue(row.warning)
            self.assertTrue(automatic_preparation_reason(card))
            for changed in (
                page.replace(name, "Петрова Петра Петровича"),
                page.replace("адрес регистрации", "адрес проживания"),
                page.replace("адрес регистрации", "поручитель, адрес регистрации"),
                page.replace("4А)", "4А, кв. 6)"),
                page.replace("о признании", "о признании другого лица"),
                page + "\fАдрес регистрации: г. Иной, дом 1",
                page + "\fВ отношении Петрова Петра Петровича",
                page + "\fКредитор Петров Пётр Петрович",
            ):
                with self.subTest(repeated=repeated, changed=changed):
                    self.assert_review_only(deepseek._to_card(data, changed.split("\f")), address)
            for key, update in (
                ("address_kind", {"page": 2}),
                ("address", {"quote": "другой адрес"}),
                ("last_name", {"value": "Петров"}),
                ("inn", {"value": "990000000115"}),
            ):
                with self.subTest(repeated=repeated, key=key):
                    changed = {**data, key: {**data[key], **update}}
                    self.assert_review_only(deepseek._to_card(changed, pages), address)

    def test_repeated_registration_keeps_its_boundary_when_personal_facts_move(self):
        name = "Ивановой Анны Петровны"
        address = "г. Учебный, ул. Садовая, д. 18, кв. 21"
        born, inn = "дата рождения: 03.04.1980", "ИНН 990000000041"
        for separator, punctuation in ((", ", ": "), ("; ", " — "), (", ", " ")):
            label = "адрес регистрации" + punctuation + address
            data = fields(
                last_name=("Иванова", name), first_name=("Анна", name), middle_name=("Петровна", name),
                inn=("990000000041", inn), address=(address, address), address_kind=("registration", label),
            )
            for parts in ((born, label, inn), (inn, born, label), (label, born, inn)):
                with self.subTest(separator=separator, punctuation=punctuation, parts=parts):
                    petition = (f"заявление {name} ({separator.join(parts)}) "
                                "о признании её несостоятельной (банкротом)")
                    page = f"В составе судьи Примерова А.А., рассмотрев {petition}. УСТАНОВИЛ: {petition}"
                    card = deepseek._to_card(data, [page])
                    self.assertEqual(card.address.value, address)
                    self.assertEqual(page[card.address.source_start:card.address.source_end], address)
                    self.assertTrue(card.address.warning)
                    for changed in (
                        page.replace(inn, inn + ", ИНН 990000000115"),
                        page.replace(inn, "представитель, " + inn),
                        page.replace(label, label + ", строение 2"),
                        page.replace(label, label + ", кв. 22", 1),
                    ):
                        self.assert_review_only(deepseek._to_card(data, [changed]), address)

    def test_only_explicit_debtor_registration_is_kept(self):
        address = "г. Примерный, ул. Садовая, д. 1"
        for label in ("Адрес регистрации", "Место регистрации", "зарегистрирована по адресу",
                      "прописан по адресу", "регистрация по месту жительства", "адрес регистрации и проживания",
                      "Адрес регистрации должника", "зарегистрирован и проживает по адресу"):
            with self.subTest(label=label):
                page = (TEXT + "Кредитор, адрес регистрации: г. Иной, д. 2.\n"
                        "Должник, проживает по адресу: г. Другой, д. 3, " + label + ":\n"
                        + address.replace(" ул.", "\nул.") + ". Почтовый адрес суда: г. Судебный.")
                data = fields(address=(address, address), address_kind=("registration", label + ": " + address))
                card = deepseek._to_card(data, [page])
                self.assertEqual((card.address.value, card.address_kind.value), (address, "registration"))

    def test_omission_explanation_uses_verified_identity_when_both_quotes_are_null(self):
        for gap in (", ", ", СНИЛС 112-233-445 95,\n"):
            page = "Должник, ИНН 990000000041" + gap + "место жительства: г. Учебный, д. 2"
            card = deepseek._to_card(self.fields, [page])
            self.assertIn("Фактический адрес", card.address.warning)
            self.assertFalse(card.address.value or card.address_kind.value)
        quoted = {**self.fields, "address_kind": {"value": None, "quote": "Почтовый адрес"}}
        card = deepseek._to_card(quoted, [page + ". Почтовый адрес: г. Учебный, д. 4"])
        self.assertIn("Почтовый адрес", card.address.warning)
        for gap in (", Кредитор, ", "\f", ", представитель должника, "):
            page = "Должник, ИНН 990000000041" + gap + "место жительства: г. Учебный, д. 2"
            card = deepseek._to_card(self.fields, page.split("\f"))
            self.assertNotIn("Фактический адрес", card.address.warning)

    def test_registration_in_reasoning_does_not_inherit_caption_role(self):
        address = "г. Учебный, д. 5"
        caption = "Арбитражный суд в составе судьи Примерова А.А.\nУСТАНОВИЛ:\n"
        biography = ("Макетова Анна Ивановна (место рождения: г. Учебный, "
                     "зарегистрирована по адресу: " + address + ")")
        data = fields(address=(address, address), address_kind=("registration", "зарегистрирована по адресу: " + address))
        person = deepseek._to_card(data, [caption + biography])
        self.assertEqual((person.address.value, person.address_kind.value), (address, "registration"))
        creditor = deepseek._to_card(data, [caption + "Представитель кредитора " + biography])
        self.assert_review_only(creditor, address)

    def test_generic_and_residence_labels_cannot_be_promoted_by_model(self):
        address = "г. Примерный, ул. Садовая, д. 1"
        for label in ("Адрес", "Место жительства", "место рождения", "Фактический адрес",
                      "Проживает по адресу", "Почтовый адрес", "ранее зарегистрирован по адресу",
                      "не зарегистрирован по адресу", "Кредитор, адрес регистрации",
                      "Кредитор Примеров Иван Петрович, адрес регистрации", "Заявитель, адрес регистрации",
                      "снят с регистрации", "Кредитор должника, адрес регистрации",
                      "Поручитель, адрес регистрации", "Созаемщик, адрес регистрации", "Директор, адрес регистрации",
                      "Представитель должника Примеров Иван Петрович, адрес регистрации"):
            with self.subTest(label=label):
                page = TEXT + "Должник, " + label + ": " + address
                data = fields(address=(address, address), address_kind=("registration", "Адрес регистрации: " + address))
                card = deepseek._to_card(data, [page])
                self.assert_review_only(card, address)
                self.assertNotIn(address, card.address.warning)
        omitted = fields(address_kind=(None, "Место жительства"))
        card = deepseek._to_card(omitted, [TEXT + "Место жительства: " + address])
        self.assertIn("Фактический адрес", card.address.warning)
        company = fields(entity_kind=("legal_entity", "ООО"), address=(address, address))
        self.assertEqual(deepseek._to_card(company, [page]).address.value, address)

    def test_other_address_and_unverified_quotation_do_not_establish_registration(self):
        address = "г. Примерный, ул. Садовая, д. 1"
        for suffix in ("0", "/2", "-Б", "А"):
            quote = "Адрес регистрации: " + address + suffix
            data = fields(address=(address, address), address_kind=("registration", quote))
            self.assert_review_only(deepseek._to_card(data, [TEXT + quote]), address)
        for kind in ("actual", "postal", None):
            photo = fields(address=(address, address), address_kind=(kind, "Проживает по адресу: " + address))
            card = deepseek._to_card(photo, [])
            self.assertEqual(card.address.value, address)
            task = Task(scenario="person_card", status=TaskStatus.needs_review,
                        recognized=card_to_fields(card), values={})
            row = next(row for row in review_fields(task) if row.attr == "address")
            self.assertFalse(row.value)
            self.assertIn(address, row.omission_note)
            self.assertFalse(person_submission._allowed_address(task, card))
        photo = fields(address=(address, address), address_kind=("registration", "Адрес регистрации: " + address))
        self.assertEqual(deepseek._to_card(photo, []).address.value, address)

    def test_native_pdf_is_sent_as_text_and_proves_caption(self):
        source = source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        )
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=TEXT + "\f"),
            patch.object(ocr, "_record_pdf_source_locations"),
            patch.object(self.remote, "_extract", return_value=self.fields) as request,
            patch.object(self.remote, "_read_pages") as cloud_ocr,
        ):
            card = self.remote.parse(Path("synthetic.pdf"), **LIMITS, expected_kad_case=CASE_NUMBER)
        cloud_ocr.assert_not_called()
        request.assert_called_once()
        self.assertIn(TEXT.rstrip(), request.call_args.args[0][0]["text"])
        self.assertEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        self.assertEqual(card.last_name.value, "Тестов")
        self.assertIn("Пробный", card.last_name.source_excerpt)
        self.assertEqual(automatic_preparation_reason(card), "debtor_role_uncertain")
        self.assertIsNone(kad_import.check_case(source, card))

    def test_model_can_request_a_second_read_for_uncertain_kad_fields(self):
        self.fields["inn"]["uncertain"] = True
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=TEXT + "\f"),
            patch.object(ocr, "_record_pdf_source_locations"),
            patch.object(self.remote, "_extract", return_value=self.fields) as request,
        ):
            card = self.remote.parse(Path("synthetic.pdf"), **LIMITS, expected_kad_case=CASE_NUMBER)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(card.review_check["second"], "same")
        self.assertTrue(card.inn.warning)

    def test_model_cannot_certify_a_different_date_or_missing_first_page_text(self):
        self.fields["doc_date"]["value"] = "11.02.2026"
        card = deepseek._to_card(self.fields, [TEXT])
        deepseek._bind_native_caption(card, card.raw_text, {1}, CASE_NUMBER)
        self.assertEqual(card.doc_date.value, "11.02.2026")
        self.assertNotEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        unbound = deepseek._to_card(self.fields, [])
        self.assertIsNone(unbound.doc_date.source_page)
        self.assertIsNone(unbound.doc_date.source_start)

    def test_numeric_docket_suffix_keeps_literal_caption_evidence(self):
        printed = "А40-1234-5/2026"
        expected = "А40-1234/2026"
        text = TEXT.replace(CASE_NUMBER, printed)
        self.fields["case_number"] = {"value": printed, "quote": f"Дело № {printed}", "page": 1}
        card = deepseek._to_card(self.fields, [text])
        deepseek._bind_native_caption(card, card.raw_text, {1}, expected)
        case = card.case_number
        self.assertEqual(case.value, expected)
        self.assertEqual(card.raw_text[case.source_start:case.source_end], printed)
        self.assertEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        for lower in ("а40-1234/2026", "a40-1234-5/2026"):
            self.fields["case_number"] = {"value": lower, "quote": lower, "page": 1}
            self.assertEqual(deepseek._to_card(self.fields, [text.replace(printed, lower)]).case_number.value, expected)
        for invalid in (printed + "/7", "А41-1234-5/2026"):
            self.fields["case_number"] = {"value": printed, "quote": "Дело № " + invalid.removesuffix("/7"), "page": 1}
            reading = text.replace(printed, invalid) + "Ссылка на дело А40-1234-6/2026"
            self.assertIsNone(deepseek._to_card(self.fields, [reading]).case_number.value)

    def test_short_case_year_requires_native_caption_agreement(self):
        expected = CASE_NUMBER[:-4] + "2025"
        short = expected[:-4] + "25"
        text = (
            "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
            f"10 февраля 2026 года          Дело № {short}\n"
            "Арбитражный суд Учебной области в составе судьи.\n"
            "УСТАНОВИЛ:\n"
        )
        self.fields["case_number"] = {"value": short, "quote": short, "page": 1}
        self.fields["doc_date"]["quote"] = "10 февраля 2026 года"
        card = deepseek._to_card(self.fields, [text])
        deepseek._bind_native_caption(card, card.raw_text, {1}, expected)
        self.assertEqual(card.case_number.value, expected)
        self.assertEqual(card.raw_text[card.case_number.source_start:card.case_number.source_end], short)

    def test_signed_kad_notice_stops_before_remote_or_raster_work(self):
        notice = ("100_9999\nСудебный акт принят в закрытом судебном заседании\n"
                  "Электронная подпись действительна. Учебный сертификат. " + "Учебное поле. " * 6)
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=notice + "\f"),
            patch.object(self.remote, "_post") as post,
            self.assertRaises(deepseek.ClosedHearingNotice) as error,
        ):
            self.remote.parse(Path("synthetic.pdf"), **LIMITS, expected_kad_case=CASE_NUMBER)
        post.assert_not_called()
        self.assertEqual(kad_import.failure_message(error.exception.employee_message), kad_import.CLOSED_NOTICE)
        for page in (TEXT + notice, notice + " Дело № " + CASE_NUMBER, notice + " ОПРЕДЕЛИЛ:", TEXT):
            self.assertFalse(deepseek._signed_notice(page))

    def test_indexed_short_kad_caption_is_bound_only_to_the_selected_native_act(self):
        short = CASE_NUMBER[:-4] + "26"
        printed = short + "-125-307 «Ф»"
        text = TEXT.replace("Дело № " + CASE_NUMBER, "г. Учебный         Дело № " + printed)
        source = source_payload(selectionReason=kad_import.OFFICE_INSPECTION)

        def read(page, proposal, claimed_page=1):
            self.fields["case_number"] = {"value": proposal, "quote": printed, "page": claimed_page}
            with (
                patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
                patch.object(ocr, "pdf_text_layer", return_value=page + "\f"),
                patch.object(ocr, "_record_pdf_source_locations"),
                patch.object(self.remote, "_extract", return_value=self.fields) as request,
            ):
                card = self.remote.parse(Path("synthetic.pdf"), **LIMITS, expected_kad_case=CASE_NUMBER)
            request.assert_called_once()
            return card

        for value in (short, printed, printed.split()[0], CASE_NUMBER, None):
            with self.subTest(value=value):
                card = read(text, value)
                kad_import.check_case(source, card)
                self.assertEqual(card.case_number.source, "kad_abbreviated_case_caption")
                self.assertEqual(card.raw_text[card.case_number.source_start:card.case_number.source_end], short)
                self.assertEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
                self.assertEqual(automatic_preparation_reason(card), "debtor_role_uncertain")
                self.assertNotIn("case", card.review_check["issues"])
        for page, value in (
            (text, "А40-12345/26"), (text, printed.replace("307", "308")),
            (text.replace(short, "А40-12345/26"), short),
            (text.replace(short, "А40-12345/26"), CASE_NUMBER),
            (text.replace(printed, printed + "/1"), short),
            (text.replace(printed, printed + " А40-987/26"), None),
            (text.replace("ОПРЕДЕЛЕНИЕ", "Приложение"), None),
            (text.replace("10.02.2026", "10.02.2024"), short),
            (text.replace("10.02.2026", "Дата получения:\n10.02.2026"), None),
            (text.replace("г. Учебный", "Дело № А123-174/2026\nг. Учебный"), short),
            (text.replace("10.02.2026", "10.02.2026 11.02.2026"), short),
        ):
            with self.subTest(page=page, value=value), self.assertRaises(kad_import.KadDocumentMismatch):
                kad_import.check_case(source, read(page, value))

        for invalid_page in (True, 2):
            with self.subTest(claimed_page=invalid_page):
                self.assertFalse(read(text, printed, invalid_page).case_number.value)

    def test_nonstandard_values_remain_visible_without_certifying_identifiers(self):
        data = fields(last_name=("Де Тест", "Де Тест"), inn=("990000000041?", "990000000041?"),
                      doc_date=("май 2026", "май 2026"))
        card = deepseek._to_card(data, ["Де Тест 990000000041? май 2026"])
        self.assertFalse(card.form_inn)
        for key in ("last_name", "inn", "doc_date"):
            self.assertEqual(getattr(card, key).value, data[key]["value"])
            self.assertTrue(getattr(card, key).warning)

    def test_pdf_padding_is_removed_only_from_request(self):
        page = TEXT.replace("Должник:", "     Должник:        ")
        compact = deepseek._compact_page(page)
        self.assertLess(len(compact), len(page))
        self.assertEqual(compact.split(), page.split())
        card = deepseek._to_card(self.fields, [page])
        self.assertEqual(card.last_name.source_start, page.index("Тестов"))

    def test_wrong_identifier_is_flagged_even_with_a_citation(self):
        self.fields["inn"] = {"value": "990000000040", "quote": "ИНН 990000000041", "page": 1}
        card = deepseek._to_card(self.fields, [TEXT])
        self.assertTrue(card.inn.warning)
        self.assertFalse(card.form_inn)

    def test_partial_or_empty_model_response_is_invalid(self):
        for content in (" ", json.dumps({"fields": {"case_number": {"value": "incomplete"}}})):
            with (
                self.subTest(content=content),
                patch.object(self.remote, "_post", return_value={
                    "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                }),
                self.assertRaisesRegex(deepseek.DeepSeekError, "invalid_extraction") as failure,
            ):
                self.remote._extract([])
            self.assertNotIsInstance(failure.exception, deepseek.DeepSeekUnavailable)

    def test_transport_retry_recovers_and_honors_service_cooldown(self):
        with patch("urllib.request.build_opener") as opener, patch.object(deepseek.time, "sleep") as sleep:
            send = opener.return_value.open
            reply = Mock()
            reply.__enter__ = Mock(return_value=BytesIO(b'{"ok":true}'))
            reply.__exit__ = Mock(return_value=False)
            send.side_effect = [TimeoutError(), reply]
            self.assertTrue(self.remote._post("/test", b"{}", "application/json", 45)["ok"])
            self.assertEqual(send.call_count, 2)
            sleep.assert_called_once_with(1)
            send.reset_mock()
            send.side_effect = HTTPError("https://example.invalid", 429, "", {"Retry-After": "120"}, None)
            with self.assertRaisesRegex(deepseek.DeepSeekUnavailable, "http_429"):
                self.remote._post("/test", b"{}", "application/json", 45)
            send.assert_called_once()

    def test_native_second_page_keeps_component_boxes_after_scanned_caption(self):
        quote = "гражданина Тестова Ивана Ивановича"
        for key in ("last_name", "first_name", "middle_name"):
            self.fields[key].update(quote=quote, page=2)
        words = "".join(f'<word xMin="{i*20}" yMin="5" xMax="{i*20+15}" yMax="10">{word}</word>'
                        for i, word in enumerate(quote.split()))
        xml = f'<html><body><page width="100" height="100"/><page width="100" height="100">{words}</page></body></html>'
        with tempfile.TemporaryDirectory() as parent:
            path = Path(parent) / "mixed.pdf"
            path.write_bytes(b"synthetic pdf")
            with (
                patch.object(ocr, "_pdf_page_metadata", return_value=(2, [(600, 800)] * 2)),
                patch.object(ocr, "pdf_text_layer", return_value="\f" + quote + " судебный акт" * 10 + "\f"),
                patch.object(ocr, "_check_pdf_page_pixel_limits"),
                patch.object(self.remote, "_read_pages", return_value=[TEXT, "ignored"]),
                patch.object(self.remote, "_extract", return_value=self.fields),
                patch.object(ocr.subprocess, "run", return_value=Mock(returncode=0, stdout=xml)),
            ):
                card = self.remote.parse(path, **LIMITS)
        self.assertNotEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        for i, field in enumerate((card.last_name, card.first_name, card.middle_name), 1):
            self.assertEqual([(b["page"], b["x"]) for b in field.source_boxes], [(2, i / 5)])

    def test_scanned_pdf_uses_cloud_ocr_without_native_caption_privilege(self):
        with tempfile.TemporaryDirectory() as parent:
            path = Path(parent) / "scan.pdf"
            path.write_bytes(b"synthetic scan")
            with (
                patch.object(ocr, "_pdf_page_metadata", return_value=(1, [(600, 800)])),
                patch.object(ocr, "pdf_text_layer", return_value=""),
                patch.object(ocr, "_check_pdf_page_pixel_limits"),
                patch.object(self.remote, "_read_pages", return_value=[TEXT]) as cloud_ocr,
                patch.object(self.remote, "_extract", return_value=self.fields),
            ):
                card = self.remote.parse(path, **LIMITS)
        cloud_ocr.assert_called_once_with(b"synthetic scan", filename="document.pdf",
                                           mime="application/pdf", page_count=1)
        self.assertNotEqual(card.doc_date.source, ACT_CAPTION_DATE_SOURCE)
        self.assertEqual(card.case_number.source_page, 1)


class WorkerEngineTests(unittest.TestCase):
    def test_success_and_availability_failure_use_distinct_engines(self):
        profile = Mock()
        profile.parse.return_value = DebtorCard()
        profile.parse.return_value.address.value = "Примерск"
        profile.parse.return_value.address.source_excerpt = "Адрес: Примерск"
        cloud_card = DebtorCard()
        with (
            patch.dict("os.environ", {"DEEPSEEK_API_KEY_FILE": "/synthetic/key"}),
            patch.object(jobs, "_read_private_env", return_value="synthetic-key"),
            patch.object(jobs, "DeepSeek") as provider,
        ):
            provider.return_value.parse.side_effect = [cloud_card, deepseek.DeepSeekUnavailable("http_429")]
            card = jobs._recognize_document(profile, "fake.png", ocr.OcrBudget(), kad_source=None)
            self.assertIs(card, cloud_card)
            self.assertEqual(card.recognition_engine, "deepseek-flash")
            profile.parse.assert_not_called()
            with self.assertLogs(jobs.logger, level="WARNING") as logs:
                card = jobs._recognize_document(profile, "fake.png", ocr.OcrBudget(), kad_source=None)
            self.assertIn("http_429", logs.output[0])
            self.assertNotIn("synthetic-key", logs.output[0])
        self.assertEqual(card.recognition_engine, "local_fallback")
        profile.parse.assert_called_once()
        self.assertFalse(card.address.value)
        self.assertFalse(card.address_kind.value)

    def test_missing_or_unreadable_credentials_do_not_activate_local_parser(self):
        for path, error in (("", None), ("/synthetic", None), ("/synthetic", PermissionError())):
            profile = Mock()
            with (
                self.subTest(path=path, error=error),
                patch.dict("os.environ", {"DEEPSEEK_API_KEY_FILE": path}),
                patch.object(jobs, "_read_private_env", return_value="", side_effect=error),
                self.assertLogs(jobs.logger, level="ERROR"),
                self.assertRaisesRegex(deepseek.DeepSeekError, "credential_unavailable"),
            ):
                jobs._recognize_document(profile, "fake.pdf", ocr.OcrBudget(), kad_source=None)
            profile.parse.assert_not_called()

    def test_only_persistent_outage_activates_local_parser(self):
        for status in (400, 401, 402, 403, 413, 422, 429, 503):
            profile = Mock()
            with (
                self.subTest(status=status),
                patch.dict("os.environ", {"DEEPSEEK_API_KEY_FILE": "/synthetic/key"}),
                patch.object(jobs, "_read_private_env", return_value="synthetic-key"),
                patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
                patch.object(ocr, "pdf_text_layer", return_value=TEXT + "\f"),
                patch("urllib.request.build_opener") as opener,
                patch.object(deepseek.time, "sleep"),
                self.assertLogs(jobs.logger, level="WARNING"),
            ):
                send = opener.return_value.open
                send.side_effect = HTTPError("https://example.invalid", status, "", {}, None)
                if status in (429, 503):
                    card = jobs._recognize_document(profile, "fake.pdf", ocr.OcrBudget(), kad_source=None)
                    self.assertEqual(card.recognition_engine, "local_fallback")
                    self.assertEqual(send.call_count, 2)
                    profile.parse.assert_called_once()
                else:
                    with self.assertRaisesRegex(deepseek.DeepSeekError, f"http_{status}"):
                        jobs._recognize_document(profile, "fake.pdf", ocr.OcrBudget(), kad_source=None)
                    send.assert_called_once()
                    profile.parse.assert_not_called()

    def test_unproven_or_conflicting_caption_never_uses_local_parser(self):
        source = source_payload(
            actDate="2026-02-10", selectionReason=kad_import.PDF_DATE_CHECK,
            candidates=[{"url": PDF_URL, "label": "Synthetic act", "actDate": "2026-02-12"}],
        )
        cloud_card = deepseek._to_card(fields(
            case_number=(CASE_NUMBER, CASE_NUMBER), doc_date=("10.02.2026", "10.02.2026"),
        ), [])
        profile = Mock()
        profile.parse.return_value = DebtorCard()
        with (
            patch.dict("os.environ", {"DEEPSEEK_API_KEY_FILE": "/synthetic/key"}),
            patch.object(jobs, "_read_private_env", return_value="synthetic-key"),
            patch.object(jobs, "DeepSeek") as provider,
        ):
            provider.return_value.parse.return_value = cloud_card
            with self.assertRaises(kad_import.KadDocumentMismatch) as mismatch:
                jobs._recognize_document(profile, "fake.pdf", ocr.OcrBudget(), kad_source=source)
            self.assertEqual(mismatch.exception.field, "act date caption")
            profile.parse.assert_not_called()
            cloud_card.doc_date.value = "11.02.2026"
            with self.assertRaises(kad_import.KadDocumentMismatch):
                jobs._recognize_document(profile, "fake.pdf", ocr.OcrBudget(), kad_source=source)
            profile.parse.assert_not_called()

    def test_document_admission_error_does_not_repeat_with_fallback(self):
        profile = Mock()
        with (
            patch.dict("os.environ", {"DEEPSEEK_API_KEY_FILE": "/synthetic/key"}),
            patch.object(jobs, "_read_private_env", return_value="synthetic-key"),
            patch.object(jobs, "DeepSeek") as provider,
            self.assertRaises(ocr.PdfPageLimitExceeded),
        ):
            provider.return_value.parse.side_effect = ocr.PdfPageLimitExceeded(81, 80)
            jobs._recognize_document(profile, "fake.pdf", ocr.OcrBudget(), kad_source=None)
        profile.parse.assert_not_called()
