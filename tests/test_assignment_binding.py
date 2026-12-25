"""Offline WebForms transport. No credentials, real records or network access."""

from collections import Counter
from dataclasses import replace
from datetime import timedelta
from html import escape
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote, urlencode

from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import AssignmentSroEffect
from app.services import assignment_submission as submission
from app.services.assignment_documents import DocumentError
from sro_robot.platform import assignment_binding as native, eligibility_print as printing
from sro_robot.platform.assignment_print import _form_fields
from sro_robot.platform.errors import SroError


DOCKET = "А99-123/2099"
VALUES = dict(workflow_mode="normal", protocol_number="17", protocol_item_number="2",
              protocol_date="08.01.2099", case_date="06.01.2099", comments="Тест\nстрока")
GUID = "11111111-2222-3333-4444-555555555555"
ADD = native._ORIGIN + native._CARD
URL = ADD + "?id=" + GUID
PERSON = URL.replace("assignment_card", "person_card")
FIRM = dict(url=URL.replace("assignment_card", "firm_card"), inn="1000000002", ogrn="",
            short_name="ООО Северный Тестовый Завод",
            full_name="Общество с ограниченной ответственностью «Северный Тестовый Завод»")
COMPANY = "ООО «СТЗ»"
OGRN = "1000000000000"


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.bindings = tuple(
            native.Binding(control, f"q{idx}", f"Участник {idx}", str(idx) + GUID[1:])
            for idx, control in enumerate(native._CONTEXTS, 2) if control != "ctrl_selector1"
        )
        self.fields = native.assignment_fields(DOCKET, VALUES)

    def test_only_authorized_read_interruptions_are_recoverable(self):
        from playwright.sync_api import TimeoutError as BrowserTimeout

        for method, url, status, retryable in (
            ("GET", URL, 503, True), ("POST", native._LOOKUP, 502, True),
            ("GET", URL, None, True), ("GET", URL, 403, False),
            ("GET", ADD, 503, False), ("POST", URL, 503, False),
        ):
            client = native.AssignmentBindingClient(b"{}")
            route = Mock(request=SimpleNamespace(method=method, url=url))
            if status:
                route.fetch.return_value = SimpleNamespace(status=status, headers={})
            else:
                route.fetch.side_effect = BrowserTimeout("connection lost")
            client._deliver(route, add=url == ADD, save=method == "POST" and url == URL)
            self.assertEqual(client.interrupted_read, retryable)
            route.fetch.assert_called_once()
            route.abort.assert_called_once()

    def test_unpublished_assignment_rejects_checked_blank_and_changed_save(self):
        key = native._PANEL + "cb_as_visible"
        for mode in ("normal", "refusal"):
            fields = native.assignment_fields(DOCKET, dict(VALUES, workflow_mode=mode, publication="0"))
            self.assertIs(fields[key], False)
            expected = native._expected(self.bindings, fields)
            self.assertIsNone(expected[key])
            posted = {k: [v] for k, v in expected.items() if v is not None}
            self.assertTrue(native._selected(posted, expected))
            self.assertFalse(native._selected({**posted, key: ["on"]}, expected))
            client = native.AssignmentBindingClient(b"{}")
            client._form_values = Mock(return_value={
                **{k: [""] for k, v in fields.items() if isinstance(v, str)},
                **{k: [v] for k, v in native.assignment_selector_fields(()).items()}, key: ["on"]})
            client._choose = Mock()
            with self.assertRaises(SroError):
                client._fill_blank(self.bindings, fields)
            client._choose.assert_not_called()

    def test_exact_identity_and_document_evidence(self):
        self.assertEqual(native._rows([json.dumps(dict(First="Суд", Second=GUID))]), [("Суд", GUID)])
        for rows in ([dict(First="text", Second=GUID)] * 20, [{}], ["{}"], [dict(First="x", Second=native._EMPTY)]):
            with self.assertRaises(SroError):
                native._rows(rows)
        valid = "Должник: Тестов Иван\r\nДело " + DOCKET
        for text in (valid, "Тестов Иван, дело № " + DOCKET, "Должник — Тестов Иван; " + DOCKET,
                     "Должник Тестов Иван\nДело № А99-123-7/2099"):
            self.assertEqual(native._document_evidence(text, "Тестов Иван", "0", DOCKET), ("verified", "Тестов Иван"))
        self.assertEqual(native._document_evidence("Должник: Тестов Иван\nИНН: 111 111 111 111",
                                                   "Тестов Иван", "111111111111", DOCKET), ("verified", "Тестов Иван"))
        for missing in ("", "Должник:", "Должник: Тестов Иван", DOCKET):
            self.assertEqual(native._document_evidence(missing, "Тестов Иван", "0", DOCKET)[0], "incomplete")
        for bad in (valid + "\nИНН:\u00a0111111111111", valid + "\nИНН — 111111111111",
                    valid + "\nИНН:\n111111111111", "Должник:\nДругой", valid + "\nИНН: 111 111 111 111", valid + "\nИНН: 111111111111", valid + "\nА99-999/2099", valid + "\nДолжник: Другой",
                    "Должник: Другой", "Должник: Тестов Иван Иванович"):
            self.assertEqual(native._document_evidence(bad, "Тестов Иван", "0", DOCKET), ("conflict", ""), bad)
        self.assertEqual(native._number("№ 0012"), "0012")
        self.assertNotEqual(native._number("№ 0012"), "12")
        self.assertEqual(native._registration("12\xa0345,00"), native._registration("12345.00"))
        self.assertNotEqual(native._registration("12 345,01"), native._registration("12345.00"))
        self.assertNotEqual(native._number("№ 12.00"), native._number("12"))

    def test_partial_document_results_allow_a_full_page_but_no_duplicate_ids(self):
        rows = [dict(First=f"№:{i}/02.01.2099; В:; И:{i}", Second=f"{i:08x}" + GUID[8:])
                for i in range(1, 22)]
        self.assertEqual(len(native._rows(rows[:20], suggestions=True)), 20)
        with self.assertRaises(SroError):
            native._rows(rows[:20])
        for invalid in (rows, [rows[9], dict(First="other", Second=rows[9]["Second"].upper())]):
            with self.assertRaises(SroError):
                native._rows(invalid, suggestions=True)

    def test_pasted_labels_cannot_hide_a_second_debtor_or_conflicting_act_date(self):
        def check(annotation):
            return native._document_evidence(annotation, "Тестов Иван", "0", DOCKET, act_date="01.01.2099")[0]

        base = "Должник\u00a0— Тестов Иван\r\nДело " + DOCKET
        self.assertEqual(check(base + "\nДата акта: 1.1.2099"), "verified")
        self.assertEqual(check(base + "\nДата акта: 2.1.2099"), "conflict")
        self.assertEqual(check(base + "\u2028Должник=Другой Человек"), "conflict")
        self.assertEqual(check("Должник: Тестов Иван\u2028Петрович\nДело " + DOCKET), "conflict")
        self.assertEqual(check("Должник: Тестов\nИван\nДело " + DOCKET), "verified")
        for separator in ("=", "\u2010", "\u00a0— ", "\u202f:\u202f", "\n", "\r", "\r\n", "\u2028"):
            with self.subTest(separator=separator):
                self.assertEqual(check(base + "\nДолжник" + separator + "Другой Человек"), "conflict")

    def test_outgoing_requires_explicit_act_or_matching_debtor_without_conflicts(self):
        def check(text):
            return native._document_evidence(text, "Тестов Иван", "111111111111", DOCKET,
                                             outgoing=True, act_date="06.01.2099")[0]

        act = f"Дело № {DOCKET}\nДата судебного акта: 6.1.2099"
        debtor = "Должник: Тестов Иван"
        for text in (act, f"Определение от 06.01.2099 по делу № {DOCKET}",
                     f"Дата определения: 06.01.2099, {DOCKET}", debtor + "\n" + act):
            self.assertEqual(check(text), "act", text)
        for text in (debtor + "\nИНН: 111111111111", debtor + ", " + DOCKET):
            self.assertEqual(check(text), "verified", text)
        for text in (debtor, "ИНН должника: 111111111111"):
            self.assertEqual(check(text), "incomplete", text)
        for text in ("", "Должник:", DOCKET, "Дата определения: 6.1.2099"):
            self.assertEqual(check(text), "unlinked", text)
        for extra in ("Должник: Другой Иван", "ИНН 222222222222", "А99-124/2099",
                      "Определение от 7.1.2099", "Дата акта: 31.2.2099", "Дата определения:"):
            self.assertEqual(check(act + "\n" + extra), "conflict", extra)

    def test_unresolved_or_conflicting_case_cannot_hide_behind_confirmed_identity(self):
        for reference in ("А99-456-7/2099", "A99–456/99", "А99-123/99", "А99-456-7/99", "А99-123/2099-7",
                          "СИП-123/99", "Дело № 456/2099", "А99-123-7-6/2099", "А99‑456/2099",
                          "Дело № А99 456/2099"):
            text = f"Должник Тестов Иван\nИНН 111111111111\nДело № {DOCKET}\n{reference}"
            with self.subTest(reference=reference):
                self.assertEqual(native._document_evidence(text, "Тестов Иван", "111111111111", DOCKET),
                                 ("conflict", ""))

    def test_debtor_lookup_reads_unique_exact_inn_and_only_requested_fields(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open_registry = Mock()
        client._open = Mock()
        inn = "123456789047"
        values = dict(inn=inn, last_name="Тестов", first_name="Иван", middle_name="")
        fields = {native.PERSON_SELECTORS[k]: v for k, v in values.items()}
        client.page.locator.side_effect = lambda key: SimpleNamespace(input_value=lambda: fields[key])
        client._lookup = Mock(return_value=[("9" + inn, "2" + GUID[1:]), ("ИНН " + inn, GUID)])
        self.assertEqual(client.lookup_debtor(inn, "person"), {"values": values, "url": PERSON})
        client._lookup.assert_called_once_with("ctrl_select_debtor", inn)
        client._open.assert_called_once_with(PERSON)
        self.assertEqual(client.lookup_debtor(inn, "sole_proprietor"),
                         {"values": {"inn": inn, "debtor_name": "Тестов Иван"}, "url": PERSON})
        fields = {native.FIRM_SELECTORS["firm_" + k]: v for k, v in dict(FIRM, kpp="").items()
                  if k != "url"}
        client._lookup.return_value = [(FIRM["inn"], GUID)]
        self.assertEqual(client.lookup_debtor(FIRM["inn"], "legal_entity"), {
            "values": dict(inn=FIRM["inn"], legal_name=FIRM["full_name"], short_name=FIRM["short_name"],
                           ogrn="", kpp=""), "url": FIRM["url"],
        })
        fields[native.FIRM_SELECTORS["firm_inn"]] = "2000000004"
        with self.assertRaises(SroError):
            client.lookup_debtor(FIRM["inn"], "legal_entity")
        client._open.reset_mock()
        for rows in ([], [(inn + "9", GUID)], [(inn, GUID), (inn, "2" + GUID[1:])]):
            client._lookup.return_value = rows
            with self.assertRaises(SroError):
                client.lookup_debtor(inn, "person")
        client._open.assert_not_called()

    def test_receipt_guid_distinguishes_namesakes_without_an_inn(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open = Mock()
        name = "Тестов Иван"
        client._lookup = Mock(return_value=[(name, "2" + GUID[1:]), (name, GUID)])
        values = {native.PERSON_SELECTORS[k]: v for k, v in
                  dict(last_name="Тестов", first_name="Иван", middle_name="", inn="").items()}
        client.page.locator.side_effect = lambda key: SimpleNamespace(input_value=lambda: values[key])
        binding, _ = client._participant(name, "", person_url=PERSON)
        self.assertEqual(binding.guid, GUID)
        client._open.assert_called_once_with(PERSON)
        for url in ("", URL, PERSON.replace(GUID, "3" + GUID[1:])):
            with self.assertRaises(SroError):
                client._participant(name, "", person_url=url)
        with self.assertRaises(SroError):
            client._participant("Другой Иван", "", person_url=PERSON)
        values[native.PERSON_SELECTORS["inn"]] = "111111111111"
        with self.assertRaises(SroError):
            client._participant(name, "", person_url=PERSON)

    def test_only_proprietor_may_have_an_ip_prefix_on_reviewed_name_and_document(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open = Mock()
        inn = "111111111111"
        client._lookup = Mock(return_value=[(inn, GUID), ("9" + inn, "2" + GUID[1:])])
        values = {native.PERSON_SELECTORS[k]: v for k, v in
                  dict(last_name="Тестов", first_name="Иван", middle_name="", inn=inn).items()}
        client.page.locator.side_effect = lambda key: SimpleNamespace(input_value=lambda: values[key])
        name = "ИП Тестов Иван"
        self.assertEqual(client._participant(name, inn, sole_proprietor=True)[0].guid, GUID)
        with self.assertRaises(SroError):
            client._participant(name, inn)
        text = "Должник: Индивидуальный предприниматель Тестов Иван, " + DOCKET
        self.assertEqual(native._document_evidence(text, name, inn, DOCKET, sole_proprietor=True)[0], "verified")
        self.assertEqual(native._document_evidence(text, name, inn, DOCKET)[0], "conflict")
        self.assertEqual(native._document_evidence(text, "ИП Другой Иван", inn, DOCKET, sole_proprietor=True)[0],
                         "conflict")

    def test_firm_confirmation_is_specific_to_the_exact_registry_card_and_identifiers(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._lookup = Mock(return_value=[(FIRM["inn"], GUID)])
        client._open = Mock()
        live = dict(FIRM)
        controls = {native.FIRM_SELECTORS["firm_" + k]: k for k in ("inn", "ogrn", "short_name", "full_name")}
        client.page.locator.side_effect = lambda key: SimpleNamespace(input_value=lambda: live[controls[key]])

        def identify(binding):
            return client._participant(COMPANY, FIRM["inn"], ogrn=OGRN, firm_binding=binding)

        with self.assertRaisesRegex(SroError, "подтвердите"):
            identify(None)
        participant, aliases = identify(FIRM)
        self.assertEqual(participant.guid, GUID)
        self.assertEqual(aliases, (FIRM["short_name"], FIRM["full_name"]))
        for url in (PERSON, FIRM["url"].replace(GUID, "2" + GUID[1:])):
            with self.assertRaises(SroError):
                identify(dict(FIRM, url=url))
        for change in (dict(inn="2000000004"), dict(ogrn="5000000000017"),
                       dict(short_name=COMPANY), dict(full_name="Другая организация")):
            with self.subTest(change=change), self.assertRaises(SroError):
                live.update(FIRM, **change)
                identify(FIRM)
        live.update(FIRM, ogrn="5000000000017")
        with self.assertRaises(SroError):
            identify(dict(live))
        live.update(FIRM, ogrn=OGRN)
        self.assertEqual(identify(None)[0].guid, GUID)
        self.assertEqual(identify(FIRM)[0].guid, GUID)
        with self.assertRaises(SroError):
            identify(dict(FIRM, full_name="Другая организация"))
        client._lookup.return_value = [(FIRM["inn"], GUID), (FIRM["inn"], "2" + GUID[1:])]
        with self.assertRaises(SroError):
            identify(dict(live))

    def test_practitioner_namesakes_require_one_matching_registration(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open = Mock()
        name = "Тестов Иван"
        other = "2" + GUID[1:]
        client._lookup = Mock(return_value=[(name, GUID), (name, other)])
        values = {native.PERSON_SELECTORS[k]: v for k, v in
                  dict(last_name="Тестов", first_name="Иван", middle_name="").items()}
        client.page.locator.side_effect = lambda key: SimpleNamespace(input_value=lambda: values[key])
        heading = client.page.get_by_role.return_value.locator.return_value
        heading.inner_text.side_effect = ["Номер в реестре 47", "Номер в реестре 42"]
        self.assertEqual(client._practitioner(name, "0042").guid, other)
        for numbers in (("42", "0042"), ("47", "48"), ("", "42")):
            heading.inner_text.side_effect = ["Номер в реестре " + n for n in numbers]
            with self.assertRaises(SroError):
                client._practitioner(name, "42")

    def test_firm_registry_aliases_apply_to_both_documents_without_weakening_ownership(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client.inspect_docket = Mock(return_value="not_found")
        client._check_add_link = Mock()
        client._open = Mock()
        records = {"ctrl_select_court": ("Суд", "2" + GUID[1:]), "ctrl_select_debtor": (FIRM["inn"], GUID),
                   "ctrl_selector1": ("№:31.00/04.01.2099; В:№ 13; И:№ 15", "3" + GUID[1:]),
                   "ctrl_selector2": ("№:32.00/05.01.2099; В:; И:№ 14", "4" + GUID[1:])}
        client._lookup = lambda control, query: [records[control]]
        fields = {native.FIRM_SELECTORS["firm_" + k]: FIRM[k] for k in ("inn", "ogrn", "short_name", "full_name")}
        annotation = ("Должник: " + FIRM["full_name"] + ", ИНН " + FIRM["inn"]
                      + "\nДата судебного акта: 6.1.2099")

        def locate(selector):
            if selector in fields:
                return SimpleNamespace(input_value=lambda: fields[selector])
            incoming = client._open.call_args.args[0].endswith(records["ctrl_selector1"][1])
            if selector.endswith("dd_doc_direct option:checked"):
                return SimpleNamespace(text_content=lambda: "Входящий" if incoming else "Исходящий")
            if selector.endswith("txt_doc_comment"):
                return SimpleNamespace(input_value=lambda: annotation if incoming else COMPANY + ", " + DOCKET)
            if selector.endswith("txt_doc_id2"):
                return SimpleNamespace(input_value=lambda: "31" if incoming else "32")
            if selector.endswith("ctrl_doc_date_txt_date"):
                return SimpleNamespace(input_value=lambda: "04.01.2099" if incoming else "05.01.2099")
            if selector.endswith("ctrl_doc_date_create_txt_date"):
                return SimpleNamespace(input_value=lambda: "")
            return SimpleNamespace(input_value=lambda: "13" if incoming else "14")

        client.page.locator.side_effect = locate
        data = dict(docket=DOCKET, debtor=COMPANY, inn=FIRM["inn"], ogrn=OGRN, registration=None, firm_binding=FIRM,
                    values=dict(VALUES, workflow_mode="refusal", arbitration_court="Суд",
                                incoming_number="13", outgoing_number="14"))
        bindings = client.resolve(**data)
        self.assertEqual(len(bindings), 4)
        self.assertEqual([(b.query, b.registration, b.date, b.debtor) for b in bindings[-2:]],
                         [("13", "31", "04.01.2099", FIRM["full_name"]), ("14", "32", "05.01.2099", COMPANY)])
        incoming, outgoing = bindings[-2:]
        for choice in (incoming, outgoing):
            options = [(replace(b, registration_only=True, incomplete=True) if b is choice else b,)
                       for b in (incoming, outgoing)]
            with patch.object(client, "_documents", side_effect=options), self.assertRaisesRegex(SroError, "Уточните"):
                client.resolve(**data)
            self.assertIsNone(client._resolved)
        for annotation in (COMPANY, "Другая организация, " + DOCKET, COMPANY + ", А99-999/2099",
                           COMPANY + ", " + DOCKET + "\nДата судебного акта: 04.01.2099",
                           COMPANY + ", " + DOCKET + "\nДата судебного акта: 30.02.2099",
                           FIRM["short_name"] + ", ИНН 2000000004"):
            with self.subTest(annotation=annotation), self.assertRaises(SroError):
                client.resolve(**data)
            self.assertIsNone(client._resolved)

    def test_claim_and_choice_are_not_replayable_for_changed_bindings_or_staff(self):
        scope = "a" * 64
        token = submission.choice_token(scope, 1, 2, self.bindings, "")
        with patch("app.services.assignment_submission.time.time", return_value=9999999999):
            with self.assertRaises(DocumentError):
                submission.choice_token(scope, 1, 2, self.bindings, "", token)
        changed = (replace(self.bindings[0], guid=GUID), *self.bindings[1:])
        self.assertNotEqual(submission.effect_scope(scope, self.bindings), submission.effect_scope(scope, changed))
        for user, session, bindings in [(2, 2, self.bindings), (1, 3, self.bindings), (1, 2, changed)]:
            with self.assertRaises(DocumentError):
                submission.choice_token(scope, user, session, bindings, "", token)
        with self.assertRaises(DocumentError):
            submission.choice_token(scope, 1, 2, self.bindings, "Должник:", token)
        first = submission.print_keys(1, 41, 3)
        self.assertTrue(set(first) & set(submission.print_keys(2, 43, 2)))
        self.assertFalse(set(first) & set(submission.print_keys(2, 44, 2)))
        db = Mock()
        db.commit.side_effect = IntegrityError(None, None, Exception())
        with self.assertRaises(DocumentError):
            submission.claim(db, first, "eligibility", 1, 2, scope)
        db.rollback.assert_called_once()

    def test_similar_and_opposite_direction_numbers_do_not_open_cards(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open = Mock()
        client._lookup = Mock(return_value=[
            ("№:150.00/04.01.2099; В:; И:", GUID),
            ("№:301.00/04.01.2099; В:№ 15; И:№ 015", "2" + GUID[1:]),
            ("№:302.00/04.01.2099; В:; И:№ 150", "3" + GUID[1:]),
        ])
        with self.assertRaises(SroError):
            client._documents("№ 15", COMPANY, FIRM["inn"], DOCKET, outgoing=True)
        client._lookup.return_value = client._lookup.return_value[:1]
        with self.assertRaises(SroError):
            client._documents("№ 15", COMPANY, FIRM["inn"], DOCKET, outgoing=True)
        client._lookup.return_value = [("№:15.00/04.01.2099; В:; И:", GUID)]
        for query in ("150", "0015", "15-2"):
            with self.assertRaises(SroError):
                client._documents(query, COMPANY, FIRM["inn"], DOCKET, outgoing=True)
        client._open.assert_not_called()

    def test_incoming_court_order_requires_matching_initials_and_one_exact_case_for_review(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open = Mock()
        client._lookup = Mock(return_value=[("№:131.00/; В:131; И:", "2" + GUID[1:]),
                                            ("№:31.00/2.1.2099; В:13; И:", GUID)])
        order = ("о принятии заявления о признании должника банкротом, №дела А99-123/99, "
                 "Тестовая обл., должник: Тестов И.П., АУ: __")
        values = dict(txt_doc_id2="31", ctrl_doc_date_txt_date="02.01.2099",
                      ctrl_doc_date_create_txt_date="__.__.____", txt_doc_num_in="13", txt_doc_comment=order)

        def locate(selector):
            if selector.endswith("dd_doc_direct option:checked"):
                return SimpleNamespace(text_content=lambda: "Входящий")
            return SimpleNamespace(input_value=lambda: values[selector.removeprefix("#" + native._PREFIX)])

        client.page.locator.side_effect = locate

        def search():
            return client._documents("13", "Тестов Иван Петрович", "111111111111", DOCKET, outgoing=False)

        item, = search()
        client._open.assert_called_once_with(native._ORIGIN + native._DOC + "?id=" + GUID)
        self.assertEqual((item.debtor, item.incomplete, item.registration_only), ("Тестов И.П.", True, False))
        self.assertEqual((item.date, item.document_date), ("02.01.2099", ""))
        values.update(ctrl_doc_date_txt_date="2.1.2099", ctrl_doc_date_create_txt_date="1.1.2099",
                      txt_doc_comment=order.replace("/99", "/2099").replace("И.П.", "И. П."))
        self.assertEqual(search()[0].document_date, "1.1.2099")
        for field in ("ctrl_doc_date_txt_date", "ctrl_doc_date_create_txt_date"):
            with patch.dict(values, {field: "31.2.2099"}), self.assertRaisesRegex(SroError, "даты"):
                search()
        for bad in ("", "Тестов Иван Петрович", order.replace("И.П.", "И.К."), order.replace("Тестов", "Другой"),
                    order.replace("/99", "/98"), order.replace("/99", "/1999"), order.replace("123", "124"),
                    order.replace("А99", "А98"), order + "\nДолжник: Другой", order + "\nИНН 222222222222",
                    order + "\nДата акта: 1.1.2099", order + "\n" + DOCKET, order.replace("АУ: __", "АУ: Другой")):
            with self.subTest(bad=bad), patch.dict(values, txt_doc_comment=bad), self.assertRaisesRegex(
                    SroError, "Входящий документ найден"):
                search()

    def test_empty_suggestion_requires_exact_registration_and_live_document_verification(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open = Mock()
        client._lookup = Mock()
        values = dict(ctrl_doc_date_txt_date="04.01.2099", ctrl_doc_date_create_txt_date="03.01.2099",
                      txt_doc_id2="1\u00a0234,00", txt_doc_comment="Должник Тестов Иван")

        def locate(selector):
            if selector.endswith("dd_doc_direct option:checked"):
                return SimpleNamespace(text_content=lambda: "Исходящие" if outgoing else "Входящие")
            return SimpleNamespace(input_value=lambda: values[selector.removeprefix("#" + native._PREFIX)])

        client.page.locator.side_effect = locate
        for outgoing, field in ((True, "txt_doc_num_out"), (False, "txt_doc_num_in")):
            def search():
                return client._documents("1234", "Тестов Иван", "0", DOCKET, outgoing=outgoing,
                                         act_date="06.01.2099")

            client._lookup.return_value = [("№:1234.00/04.01.2099; В:; И:; Ассоциация «Тест»", GUID)]
            values[field] = "№ 1234"
            values["txt_doc_comment"] = "Должник Тестов Иван"
            if outgoing:
                item, = search()
                self.assertTrue(item.incomplete)
                self.assertFalse(item.registration_only)
                self.assertEqual(item.debtor, "Тестов Иван")
            else:
                with self.assertRaises(SroError):
                    search()
            values["txt_doc_comment"] += "\nДело № " + DOCKET
            item, = search()
            self.assertFalse(item.incomplete)
            self.assertFalse(item.registration_only)
            self.assertEqual((item.date, item.document_date), ("04.01.2099", "03.01.2099"))
            values[field] = ""
            missing, = search()
            self.assertTrue(missing.registration_only)
            self.assertTrue(missing.incomplete)
            self.assertNotEqual(submission.effect_scope("scope", [item]), submission.effect_scope("scope", [missing]))
            values[field] = "№ 12340"
            with self.assertRaises(SroError):
                search()
            values[field] = "№ 1234"
            reference = "В:; И:№ 1234" if outgoing else "В:№ 1234; И:"
            client._lookup.return_value = [(f'№:1 234.00 / 04.01.2099; {reference}; Ассоциация "Тест"', GUID)]
            self.assertEqual(search()[0].guid, GUID)
            values[field] = ""
            with self.assertRaises(SroError):
                search()
            client._lookup.return_value = [("№:9876.00/04.01.2099; В:; И:", GUID)]
            with patch.dict(values, txt_doc_id2="9876"):
                for actual in ("", "01234", "12340"):
                    values[field] = actual
                    with self.assertRaises(SroError):
                        search()
                values[field] = "№ 1234"
                self.assertEqual(search()[0].registration, "9876")

    def test_document_candidates_check_live_date_number_direction_and_ownership(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open = Mock()
        client._lookup = Mock(return_value=[
            (f"№:{idx}01.00/0{idx}.01.2099; В:; И:№ 15", str(idx) + GUID[1:]) for idx in (3, 2, 1)
        ])
        annotations = {"1": "Должник: Тестов Иван, " + DOCKET, "2": "", "3": "Должник: Другая организация"}
        changes = {}

        def locate(selector):
            idx = client._open.call_args.args[0].split("?id=")[1][0]
            if selector.endswith("dd_doc_direct option:checked"):
                return SimpleNamespace(text_content=lambda: changes.get("direction", "Исходящий"))
            values = dict(txt_doc_id2=idx + "01", ctrl_doc_date_txt_date=f"0{idx}.01.2099", ctrl_doc_date_create_txt_date="",
                          txt_doc_num_out="№ 15", txt_doc_comment=annotations[idx])
            values.update(changes)
            return SimpleNamespace(input_value=lambda: values[selector.removeprefix("#" + native._PREFIX)])

        client.page.locator.side_effect = locate

        def search():
            return client._documents("15", "Тестов Иван", "0", DOCKET, outgoing=True, act_date="02.01.2099")

        matches = search()
        self.assertEqual([b.guid for b in matches], [GUID])
        self.assertEqual((matches[0].date, matches[0].debtor, matches[0].incomplete),
                         ("01.01.2099", "Тестов Иван", False))
        changes["ctrl_doc_date_create_txt_date"] = "02.01.2099"
        with patch.dict(annotations, {"1": "", "2": DOCKET}), self.assertRaisesRegex(SroError, "Исходящий"):
            search()
        act = f"Дело № {DOCKET}, дата акта 02.01.2099"
        with patch.dict(annotations, {"2": act}):
            choices = search()
            self.assertEqual([(b.guid, b.act_match) for b in choices], [("2" + GUID[1:], True), (GUID, False)])
            self.assertEqual(native.preferred_outgoing(choices), choices[:1])
            with patch.dict(annotations, {"3": act}):
                tied = search()
                self.assertEqual(native.preferred_outgoing(tied), tied[:2])
        for changes in (dict(txt_doc_id2="15"), dict(txt_doc_num_out="015"), dict(direction="Входящие"),
                        dict(ctrl_doc_date_txt_date="29.02.2099"), dict(ctrl_doc_date_txt_date="14.02.2099")):
            with self.subTest(changes=changes), self.assertRaises(SroError):
                search()

    def test_preferred_act_never_overrides_explicit_choice_or_verified_saved_id(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock(url=URL)
        client._candidate_url = URL
        client.inspect_docket = Mock(return_value="not_found")
        client._check_add_link = Mock()
        client._open = Mock()
        participant = native.Binding("ctrl_select_debtor", "0", "Тестов Иван", "4" + GUID[1:])
        client._participant = Mock(return_value=(participant, ()))
        act_id, debtor_id = "3" + GUID[1:], "2" + GUID[1:]
        suggestions = [("№:32/03.01.2099; В:; И:15", debtor_id), ("№:15/03.01.2099; В:; И:", act_id)]
        client._lookup = lambda control, query, **kwargs: (
            [("Суд", "5" + GUID[1:])] if control == "ctrl_select_court" else suggestions
        )
        data = dict(docket=DOCKET, debtor="Тестов Иван", inn="0", registration=None,
                    values=dict(VALUES, workflow_mode="refusal", arbitration_court="Суд", outgoing_number="15"))
        act = f"Определение от 06.01.2099 по делу № {DOCKET}"
        by_act = dict(txt_doc_id2="15", txt_doc_comment=act, txt_doc_num_out="15")
        by_debtor = dict(txt_doc_id2="32", txt_doc_comment="Тестов Иван, " + DOCKET, txt_doc_num_out="15")

        def locate(selector):
            if selector.endswith("dd_doc_direct option:checked"):
                return SimpleNamespace(text_content=lambda: "Исходящий")
            card = by_act if client._open.call_args.args[0].endswith(act_id) else by_debtor
            values = dict(card, ctrl_doc_date_txt_date="03.01.2099", ctrl_doc_date_create_txt_date="04.01.2099")
            return SimpleNamespace(input_value=lambda: values[selector.removeprefix("#" + native._PREFIX)])

        client.page.locator.side_effect = locate
        self.assertEqual(client.resolve(**data)[-1].guid, act_id)
        for card, change in ((by_act, dict(txt_doc_num_out="")), (by_debtor, dict(txt_doc_comment=act))):
            with patch.dict(card, change), self.assertRaisesRegex(SroError, "Уточните"):
                client.resolve(**data)
        selected = client.resolve(**data, choose=lambda courts, linked, incoming, sent: (courts[0], None, sent[1]))
        self.assertEqual(selected[-1].guid, debtor_id)
        pin = dict(guid=debtor_id, number="15", registration="32,00", date="3.1.2099")
        with patch.dict(data["values"], _outgoing_document=pin):
            self.assertEqual(client.resolve(**data)[-1].guid, debtor_id)
            for changes in (dict(guid=GUID), dict(registration="31"), dict(date="4.1.2099"),
                            dict(number="015"), dict(date="31.2.2099")):
                with patch.dict(pin, changes), self.assertRaises(SroError):
                    client.resolve(**data)
                self.assertIsNone(client._resolved)
            with patch.dict(by_debtor, txt_doc_comment="Должник: Другой"), self.assertRaises(SroError):
                client.resolve(**data)
        client.inspect_docket.return_value = "candidate"
        expected = native._expected(selected, native.assignment_fields(DOCKET, data["values"]))
        client._form_values = Mock(return_value={k: [v] for k, v in expected.items() if v is not None})
        self.assertEqual(client.resolve(**data), selected)
        different = dict(guid=act_id, number="15", registration="15", date="03.01.2099")
        with patch.dict(data["values"], _outgoing_document=different), self.assertRaises(
                native.ExistingAssignmentConflict):
            client.resolve(**data)
        with patch.dict(by_debtor, txt_doc_comment=""):
            self.assertEqual(client.resolve(**data)[-1].guid, debtor_id)
            client.verify_saved(owned=URL)
            choose = Mock(return_value=None)
            client.resolve(**data, choose=choose, recheck_choice=True)
            self.assertEqual([b.guid for b in choose.call_args.args[-1]], [act_id])
        with patch.dict(by_debtor, txt_doc_comment="Должник: Другой"), self.assertRaises(
                native.ExistingAssignmentConflict):
            client.resolve(**data)

    def test_selected_incoming_checks_card_even_when_suggestion_has_no_directional_number(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._open = Mock()
        client._lookup = Mock(return_value=[("№:1234/04.01.2099; В:; И:", GUID),
                                            ("№:1235/04.01.2099; В:15; И:", "2" + GUID[1:])])
        fields = dict(txt_doc_id2="1 234,00", txt_doc_num_in="№ 15", ctrl_doc_date_txt_date="04.01.2099",
                      ctrl_doc_date_create_txt_date="", txt_doc_comment="Должник: Тестов Иван, " + DOCKET)

        def locate(selector):
            if selector.endswith("dd_doc_direct option:checked"):
                return SimpleNamespace(text_content=lambda: "Входящие")
            return SimpleNamespace(input_value=lambda: fields[selector.removeprefix("#" + native._PREFIX)])

        client.page.locator.side_effect = locate
        pin = dict(guid=GUID, number="15", registration="1234.00", date="04.01.2099")

        def search():
            return client._documents(pin["number"], "Тестов Иван", "0", DOCKET, outgoing=False, selection=pin)

        self.assertEqual(search()[0].guid, GUID)
        client._open.assert_called_once_with(native._ORIGIN + native._DOC + "?id=" + GUID)
        for changed in ("", "015"):
            with patch.dict(fields, txt_doc_num_in=changed), self.assertRaises(SroError):
                search()
        with patch.dict(fields, txt_doc_num_in=""), patch.dict(pin, number="1234"):
            item, = search()
            self.assertTrue(item.registration_only and item.incomplete)

    def test_clean_database_respects_print_numbers_from_the_previous_office(self):
        db = Mock()
        archived = submission.print_keys(1, 42, 1)[1]
        for unavailable in (archived, "malformed"):
            with patch.dict("os.environ", SRO_ARCHIVED_PRINT_KEYS=unavailable), self.assertRaises(DocumentError):
                submission.claim(db, submission.print_keys(2, 41, 2), "eligibility", 2, 1, "b" * 64)
        db.add.assert_not_called()
        with patch.dict("os.environ", SRO_ARCHIVED_PRINT_KEYS=archived):
            submission.claim(db, submission.print_keys(2, 43, 1), "eligibility", 2, 1, "b" * 64)
        db.commit.assert_called_once()

    def test_incomplete_or_denied_resolution_never_opens_add(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        client._result, client.candidate = "not_found", None
        with self.assertRaises(SroError):
            client._open(ADD)
        with self.assertRaises(SroError):
            client.prepare_new(lambda step: True)
        client._resolved = self.bindings, self.fields
        with self.assertRaises(SroError):
            client.prepare_new(lambda step: False)
        with self.assertRaises(SroError):
            client.prepare_new(lambda step: True)
        client.page.goto.assert_not_called()

    def test_save_rejects_mismatched_hidden_id_wrong_target_and_replay(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = SimpleNamespace(url=URL, main_frame=object())
        client._owned = URL
        expected = native._expected(self.bindings, self.fields)
        client._action = native._SAVE, expected
        fields = {k: v for k, v in expected.items() if v is not None}
        fields["__EVENTTARGET"] = native._SAVE
        for changes in ({"__EVENTTARGET": "other"}, {self.bindings[0].hidden: GUID},
                        {"ctl00$BtnAdd": "1"}, {"__EVENTTARGET": [native._SAVE, native._SAVE]}, {}, {}):
            route = Mock()
            route.request = SimpleNamespace(
                url=URL, frame=client.page.main_frame, is_navigation_request=lambda: True, method="POST",
                headers={"content-type": "application/x-www-form-urlencoded"},
                post_data_buffer=urlencode({**fields, **changes}, doseq=True).encode(),
            )
            route.fetch.return_value = SimpleNamespace(status=200, headers={})
            pending = client._action
            client._guard_prepare_only_request(route)
            self.assertEqual(route.fetch.call_count, int(not changes and bool(pending)))

    def _html(self, posted):
        html = ['<meta charset="utf-8"><link rel="stylesheet" href="/form.css">',
                '<script src="/form.js"></script><script src="/private.js"></script>',
                'Вы вошли как Тест<form method="post" enctype="multipart/form-data"><div>',
                '<input type="hidden" name="__EVENTTARGET">']
        for k, value in self.fields.items():
            if isinstance(value, bool):
                html.append(f'<input type="checkbox" name="{k}">')
            else:
                html.append(f'<textarea name="{k}"></textarea>')
        for control, context in native._CONTEXTS.items():
            base = native._PREFIX + control
            k = native._PANEL + control + "$h_in_doc"
            guid = posted.get(k, [native._EMPTY])[0]
            display = next((b.label for b in self.bindings if b.control == control and b.guid == guid), "")
            html.append(f'''<input id="{base}_txt_in_doc" value="{escape(display)}" oninput="lookup('{base}','{context}',this.value)">
            <input id="{base}_h_in_doc" name="{k}" type="hidden" value="{escape(guid)}">
            <div id="{base}_xDiv"></div>''')
        html.append(f"""<a id="ctl00_pContent_BtnItemAssignmentOk"
          href="javascript:__doPostBack('{native._SAVE}','')">Сохранить</a></div></form>""")
        html.append("""<script>async function lookup(base,contextKey,prefixText){
          const res=await fetch('/register/webservice.asmx/GetCompletionList',{
            method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({prefixText,count:20,contextKey})});
          for (const row of (await res.json()).d) {
          const item=document.createElement('li');
          item.textContent=row.First;
          item.onclick=()=>{document.getElementById(base+'_h_in_doc').value=row.Second;
                            __doPostBack(base+'_h_in_doc')};
          document.getElementById(base+'_xDiv').append(item); }
        }</script>""")
        return "".join(html)

    def test_offline_browser_selects_second_identical_court_and_saves_owned_id_once(self):
        sent = self.bindings[-1]
        self.assertEqual(sent.control, "ctrl_selector2")
        self.bindings = (*self.bindings[:-1], native.DocumentBinding(
            sent.control, "15", "№:15/07.01.2099; В:; И:15", sent.guid, "15", "07.01.2099",
            "Тестов Иван", "Должник: Тестов Иван, " + DOCKET, False, pinned=True))
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.set_default_timeout(3000)
            client = native.AssignmentBindingClient(b"{}")
            client.page = page
            client._result, client.candidate = "not_found", None
            client._resolved = self.bindings, self.fields
            events = []
            assets = Counter()

            def handle(route):
                req = route.request

                def fetch(**kwargs):
                    headers, status, body = {}, 200, ""
                    if req.url == ADD:
                        events.append("GET Add")
                        status, headers = 302, {"location": URL}
                    elif req.url == native._LOOKUP:
                        row = next(b for b in self.bindings if b.query == req.post_data_json["prefixText"])
                        rows = [dict(First=row.label, Second=row.guid)]
                        if row.control == "ctrl_select_court":
                            rows.insert(0, dict(First=row.label, Second=GUID))
                        if row.control == "ctrl_selector2":
                            # A fresh full page may place the exact document last with identical labels.
                            rows[:0] = [dict(First=row.label, Second=f"{i:08x}" + GUID[8:]) for i in range(1, 20)]
                        body = json.dumps(dict(d=rows))
                    elif req.url == URL:
                        fields = _form_fields(req.headers.get("content-type", ""), req.post_data_buffer)
                        if fields:
                            events.append(fields["__EVENTTARGET"][0])
                        body = self._html(fields)
                    elif req.resource_type in ("script", "stylesheet"):
                        name = req.url.rsplit("/", 1)[-1]
                        assets[name] += 1
                        headers = {"cache-control": "private" if name == "private.js" else "public",
                                   "expires": "Thu, 01 Jan 2099 00:00:00 GMT",
                                   "content-type": "text/css" if name == "form.css" else "text/javascript"}
                        if name == "form.js":
                            body = """function __doPostBack(target){
                              document.forms[0].elements.__EVENTTARGET.value=target;document.forms[0].submit()
                            }"""
                    return SimpleNamespace(url=req.url, status=status, headers=headers, body=body,
                                           json=lambda: json.loads(body))

                def deliver(response=None, **kwargs):
                    if response:
                        route.fulfill(content_type=response.headers.get("content-type", "text/html"), body=response.body)
                    else:
                        route.fulfill(**kwargs)
                client._guard_prepare_only_request(SimpleNamespace(
                    request=req, abort=route.abort, fetch=fetch, fulfill=deliver,
                ))

            page.route("**/*", handle)
            self.assertEqual(client.prepare_new(lambda step: events.append(step) is None,
                                                lambda owned: events.append(("owned", owned))), URL)
            self.assertFalse(client._choosing_pinned)
            selector_posts = [native._PREFIX + b.control + "_h_in_doc" for b in self.bindings]
            self.assertEqual(assets, {"form.js": 1, "form.css": 1, "private.js": 1 + len(selector_posts)})
            display = page.locator("#" + native._PREFIX + self.bindings[0].control + "_txt_in_doc")
            display.evaluate("(el) => { el.value = ''; }")
            with self.assertRaisesRegex(SroError, "не показывает выбранную запись"):
                client.save_prepared(lambda step: self.fail("Unexpected save"))
            display.evaluate("(el) => { el.value = 'Другой суд'; }")
            with self.assertRaisesRegex(SroError, "другие суд или управляющий"):
                client.save_prepared(lambda step: self.fail("Unexpected save"))
            display.evaluate("(el, label) => { el.value = label; }", self.bindings[0].label)
            self.assertEqual(events, ["add", "GET Add", ("owned", URL), *selector_posts])
            with self.assertRaises(SroError):
                client.prepare_new(lambda step: True)
            with self.assertRaises(SroError):
                client.prepare_owned(PERSON)
            self.assertEqual(client.save_prepared(lambda step: events.append(step) is None), URL)
            self.assertEqual(assets, {"form.js": 2, "form.css": 2, "private.js": 2 + len(selector_posts)})
            self.assertEqual(events, ["add", "GET Add", ("owned", URL), *selector_posts,
                                      "save", native._SAVE])
            with self.assertRaises(SroError):
                client.save_prepared(lambda step: True)
            browser.close()

    def test_failed_preparation_discards_assets(self):
        client = native.AssignmentBindingClient(b"{}")
        client._owned, client.candidate = URL, None
        client._open = Mock()
        client._fill_blank = Mock(side_effect=SroError("offline"))
        with self.assertRaisesRegex(SroError, "offline"):
            client._prepare(self.bindings, self.fields)
        self.assertIsNone(client._registry_assets)

    def test_only_related_reads_skip_subresources_and_reset_after_navigation_error(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock()
        route = Mock()
        route.request.frame = client.page.main_frame
        route.request.is_navigation_request.return_value = False

        def open_page(url, **options):
            self.assertEqual(client._reading_related, url == PERSON)
            if url == PERSON:
                client._guard_prepare_only_request(route)
                route.abort.assert_called_once_with("blockedbyclient")
            raise OSError("offline")

        client.page.goto.side_effect = open_page
        for address in (PERSON, URL):
            with self.assertRaises(OSError):
                client._open(address)
            self.assertFalse(client._reading_related)

    def test_only_read_address_cells_from_native_court_contacts(self):
        client = native.AssignmentBindingClient(b"{}")
        courts = [self.bindings[0], replace(self.bindings[0], guid=GUID)]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            client.page = browser.new_page(offline=True)
            panel = "ctl00_pContent_TabContainer1_TabPanel6"

            def open_card(url):
                text = "Почтовый адрес" if url == courts[0].review_url else "Телефон"
                client.page.set_content(f"""<div id="{panel}"><table><tr><td>{text}</td><td>Тестовая</td>
                  <td><a id="{panel}_ctrl_contact1_r1_ctl01_BtnEditAddr">Изменить</a></td></tr></table></div>""")

            client._open = Mock(side_effect=open_card)
            self.assertEqual(client.court_addresses(courts[:1]), ())
            self.assertEqual(client.court_addresses(courts), ("Тестовая", ""))
            self.assertEqual(client._open.call_count, 2)
            browser.close()

    def test_registration_number_must_be_in_the_reviewed_column(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            client = printing.EligibilityPrintClient(b"{}")
            client.page = page
            link = (f'<a id="{printing._ROOT}lvRegister_ctrl0_BtnPrint" '
                    f'href="javascript:__doPostBack(\'{printing._ROW}\',\'\')">Печать</a>')
            cells = ["", "", "", "77", "42", "", "", "", "", "", "", link]
            page.set_content("<table><tr><th>№</th></tr><tr><td></td><td></td><td></td>"
                             "<td>Номер в реестре</td></tr><tr><td>" + "</td><td>".join(cells) + "</td></tr></table>")
            client._registration_row("42")
            with self.assertRaises(SroError):
                client._registration_row("77")
            browser.close()

    def test_delayed_print_postback_preserves_the_single_authorization(self):
        root, form = printing._ROOT, printing._FORM
        html = f"""<form id="{root}pPrintReg" method="post">
            <input name="__EVENTTARGET">
            <input id="{root}hidden_PrintReg_id" name="{form}hidden_PrintReg_id" value="{GUID}">
            <select id="{root}dd_doc_type" name="{form}dd_doc_type">
              <option value="t">{printing._TEMPLATE}</option>
            </select>
            <input id="{root}txt_start_num" name="{form}txt_start_num">
            <input id="{root}txt_qty" name="{form}txt_qty">
            <a id="{root}BtnOkItemPrintReg"
               href="javascript:__doPostBack('{printing._TARGET}','')">Печатать</a>
            </form><script>function __doPostBack(target) {{
              setTimeout(() => {{
                const form = document.forms[0];
                form.elements.__EVENTTARGET.value = target;
                form.submit();
              }}, 200);
            }}</script>"""
        client = printing.EligibilityPrintClient(b"{}")
        authorize = Mock(return_value=True)
        fetch = Mock(return_value=SimpleNamespace(status=200, headers={}, body=lambda: b"%PDF-1.6"))

        def handle(route):
            if route.request.url != PERSON:
                return route.abort()
            if route.request.method == "GET":
                return route.fulfill(content_type="text/html; charset=utf-8", body=html)
            client._guard_prepare_only_request(SimpleNamespace(
                request=route.request, abort=route.abort, fetch=fetch, fulfill=route.fulfill,
            ))

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            client.page = browser.new_page(offline=True, service_workers="block")
            client.page.route("**/*", handle)
            client.page.goto(PERSON)
            with patch.object(client, "_dialog", return_value=(PERSON, GUID)):
                _, content = client.download_numbered("Тест", "42", 45, 1, authorize, 100)
            self.assertEqual(content, b"%PDF-1.6")
            self.assertIsNone(client._print)
            authorize.assert_called_once_with(45, 1)
            fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=30_000)
            authorize.reset_mock()
            fetch.reset_mock()
            client.page.close()
            client.page = browser.new_page(offline=True, service_workers="block")
            client.page.route("**/*", handle)
            client.page.goto(PERSON)
            start = client.page.locator("#" + root + "txt_start_num")
            qty = client.page.locator("#" + root + "txt_qty")
            with patch.object(client, "_dialog", return_value=(PERSON, GUID)):
                for number, copies in [("", "1"), ("0", "1"), ("1.5", "1"), ("1000000000", "1"),
                                       ("23", "2"), ("23", ""), ("23", "1,01")]:
                    start.fill(number)
                    qty.fill(copies)
                    with self.assertRaises(SroError):
                        client.download_numbered("Тест", "42", None, None, authorize, 100)
                authorize.assert_not_called()
                fetch.assert_not_called()
                start.fill("123,00")
                qty.fill("1.00")
                _, content = client.download_numbered("Тест", "42", None, None, authorize, 100)
                self.assertEqual(content, b"%PDF-1.6")
                authorize.assert_called_once_with(123, 1)
                fetch.assert_called_once()
            browser.close()

    def test_printer_only_claims_the_mapped_numbered_post_once(self):
        client = printing.EligibilityPrintClient(b"{}")
        client.page = SimpleNamespace(url=PERSON, main_frame=object())
        authorize = Mock(return_value=True)
        expected = {printing._FORM + key: value for key, value in dict(
            txt_start_num="45", txt_qty="1", hidden_PrintReg_id=GUID, dd_doc_type="template",
        ).items()}
        client._print = (PERSON, expected, authorize, 100)
        fields = {**expected, "__EVENTTARGET": printing._TARGET}
        for change in ({printing._FORM + "txt_qty": "2"}, {printing._FORM + "txt_start_num": "46"},
                       {printing._FORM + "hidden_PrintReg_id": native._EMPTY}, {"__EVENTTARGET": native._SAVE},
                       {}, {}):
            route = Mock()
            route.request = SimpleNamespace(
                url=PERSON, frame=client.page.main_frame, method="POST",
                headers={"content-type": "application/x-www-form-urlencoded"},
                post_data_buffer=urlencode({**fields, **change}).encode(),
            )
            route.fetch.return_value = SimpleNamespace(status=200, headers={}, body=lambda: b"%PDF-1.6")
            client._guard_prepare_only_request(route)
            if change:
                route.fetch.assert_not_called()
                authorize.assert_not_called()
        authorize.assert_called_once()
        self.assertEqual(client._file[1], b"%PDF-1.6")
        route.abort.assert_called_once()

    def test_print_redirect_follows_only_the_returned_file_and_no_further_redirect(self):
        client = printing.EligibilityPrintClient(b"{}")
        client.page = Mock()
        export = native._ORIGIN + "/register/gf.ashx?file=synthetic.docx&delete=y"
        for unsafe in (ADD, "", export.replace("https://", "https://other.invalid/"), export + "&other=y"):
            with self.assertRaises(SroError):
                client._receive(SimpleNamespace(status=302, headers={"location": unsafe}), PERSON, 100)
        fetch = client.page.context.request.get
        fetch.assert_not_called()
        fetch.return_value = SimpleNamespace(status=302, url=export, headers={"location": ADD})
        with self.assertRaises(SroError):
            client._receive(SimpleNamespace(status=302, headers={"location": export}), PERSON, 100)
        fetch.assert_called_once_with(export, max_redirects=0, max_retries=0, timeout=20_000)

    def test_print_export_accepts_browser_encoding_only_for_the_exact_file(self):
        client = printing.EligibilityPrintClient(b"{}")
        client.page = Mock()
        prefix = native._ORIGIN + "/register/gf.ashx?file="
        filename = "Сведения о соответствии № 45.docx"
        destination = prefix + filename + "&delete=y"
        encoded = prefix + quote(filename) + "&delete=y"
        reply = SimpleNamespace(status=302, headers={"location": destination})
        fetch = client.page.context.request.get
        fetch.return_value = SimpleNamespace(status=200, url=encoded, body=lambda: b"PK\x03\x04test")
        self.assertEqual(client._receive(reply, PERSON, 100)[1], b"PK\x03\x04test")
        for changed in (encoded.replace("45.docx", "46.docx"), encoded + "&extra=1",
                        encoded.replace("%20", "%2F"), encoded.replace(".ru/", ".invalid/")):
            fetch.return_value.url = changed
            with self.assertRaises(SroError):
                client._receive(reply, PERSON, 100)


class AssignmentEffectTests(unittest.TestCase):
    def test_refresh_and_save_share_one_owned_blank_and_reject_a_second_save(self):
        engine = create_engine("sqlite://")
        try:
            AssignmentSroEffect.__table__.create(engine)
            keys = ["a" * 64, "b" * 64, "c" * 64]
            original, changed = "d" * 64, "e" * 64
            with Session(engine) as db:
                submission.claim(db, keys, "assignment", 1, 2, original)
                submission.record_prepared(db, keys[0], 1, 2, original, URL)
                self.assertEqual(submission.prepared_effect(db, keys, 1, 2, original), URL)
                with self.assertRaises(DocumentError):
                    submission.prepared_effect(db, keys, 1, 3, changed, refresh=True)
                submission.refresh_prepared_scope(db, keys, 1, 2, changed, URL)
                with self.assertRaises(DocumentError):
                    submission.start_prepared_save(db, keys, 1, 2, original, URL)
                submission.start_prepared_save(db, keys, 1, 2, changed, URL)
                with self.assertRaises(DocumentError):
                    submission.start_prepared_save(db, keys, 1, 2, changed, URL)
                with self.assertRaises(DocumentError):
                    submission.prepared_effect(db, keys, 1, 2, changed, refresh=True)
                self.assertFalse(submission.confirm_readback(db, keys, 1, 3, changed, URL))
                for scope, address in ((original, URL), (changed, PERSON)):
                    with self.assertRaises(DocumentError):
                        submission.confirm_readback(db, keys, 1, 2, scope, address)
                self.assertTrue(submission.confirm_readback(db, keys, 1, 2, changed, URL))
                self.assertTrue(all(db.get(AssignmentSroEffect, key).confirmed_at for key in keys))
                self.assertFalse(submission.confirm_readback(db, keys, 1, 2, changed, URL))
                with self.assertRaises(DocumentError):
                    submission.start_prepared_save(db, keys, 1, 2, changed, URL)
        finally:
            engine.dispose()


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        from app.api import routes_assignment_documents as routes
        self.routes = routes
        self.background = routes.BackgroundTasks()
        self.db = Mock()
        self.user = SimpleNamespace(id=1, sro_login="synthetic", is_active=True)

        def confirmed_rows():
            if not self.db.execute.called:
                return []
            bindings = self.reader.resolve.return_value
            keys = submission.create_keys(1, {"docket": DOCKET}, bindings)
            return [SimpleNamespace(key=key, operation="assignment", assignment_id=1, user_id=1,
                                    **submission._document_ids(bindings),
                                    prepared_url=URL if key == keys[0] else None, confirmed_at=True,
                                    save_started_at=True if key == keys[0] else None,
                                    scope=submission.effect_scope(self.scope, bindings)) for key in keys]

        self.db.scalars.return_value.all.side_effect = confirmed_rows
        self.db.get.side_effect = lambda model, *args, **kwargs: self.user if model == routes.User else None
        self.db.scalar.return_value = None
        self.db.execute.return_value.rowcount = 3
        self.scope = "a" * 64
        self.manager = {"name": "Управляющий Тест", "registry_number": "1"}
        self.draft = SimpleNamespace(
            id=1, version=1, debtor_card_id=2,
            status="ready_for_review", values=dict(VALUES, practitioner=self.manager["name"],
            practitioner_reference="synthetic", arbitration_court="Суд", outgoing_number="15"),
            debtor_card=SimpleNamespace(display_name="Должник", inn="123456789047", entity_kind="person", version=1),
        )
        self.patch(routes, "sro_account_lease")
        self.patch(routes.person_submission, "enabled").return_value = True
        self.patch(routes.auth, "active_external_state").return_value = (1, b"synthetic")
        self.patch(routes, "_require_assignment").return_value = self.draft
        self.patch(routes.documents, "registry_preparation").return_value = SimpleNamespace(
            scope=self.scope, docket=DOCKET)
        self.patch(submission, "resolve_practitioner").return_value = self.manager
        self.patch(submission, "valid_inn").return_value = True
        self.browser = self.patch(routes, "AssignmentBindingClient")
        self.writer, self.reader = Mock(), Mock(candidate=URL)
        self.writer.candidate = None
        self.writer.resolve.return_value = self.reader.resolve.return_value = (
            native.Binding("ctrl_selector2", "15", "№ 15", GUID),
        )
        self.browser.return_value.__enter__.return_value = self.writer

    def patch(self, obj, key):
        helper = patch.object(obj, key)
        self.addCleanup(helper.stop)
        return helper.start()

    def submit(self, action, token="", **options):
        request = self.routes.BindingRequest(scope=self.scope, action=action, token=token, employee=self.user.id, **options)
        return self.routes.assignment_bindings(1, request, self.background, self.user, self.db)

    def test_company_binding_is_read_from_the_locked_card_and_rechecked_before_add(self):
        self.draft.debtor_card = SimpleNamespace(version=1, entity_kind="legal_entity", inn=FIRM["inn"],
                                                 ogrn=OGRN, display_name=COMPANY)
        binding = self.patch(submission.assignments, "firm_registry_binding")
        binding.return_value = FIRM
        self.assertEqual(self.submit("check")["result"], "ready")
        binding.assert_called_with(self.db, self.draft.debtor_card)
        self.assertEqual(self.writer.resolve.call_args.kwargs["firm_binding"], FIRM)
        self.assertEqual(self.writer.resolve.call_args.kwargs["ogrn"], OGRN)

        self.patch(submission, "prepared_effect").return_value = None
        claim = self.patch(submission, "claim")
        self.writer.prepare_new.side_effect = lambda authorize, on_owned: authorize("add")
        binding.side_effect = [FIRM, dict(FIRM, short_name="Другая организация")]
        with self.assertRaisesRegex(self.routes.HTTPException, "Изменились реквизиты"):
            self.submit("submit")
        binding.side_effect = submission.assignments.DraftNotReady("Сверьте организацию")
        with self.assertRaisesRegex(self.routes.HTTPException, "Сверьте организацию"):
            self.submit("submit")
        claim.assert_not_called()
        self.writer.save_prepared.assert_not_called()

    def test_direct_submission_requires_one_add_save_and_fresh_readback(self):
        prepared = self.patch(submission, "prepared_effect")
        record = self.patch(submission, "record_prepared")
        save_claim = self.patch(submission, "start_prepared_save")
        prepared.return_value = None
        self.assertEqual(self.submit("check")["result"], "ready")
        self.writer.prepare_new.assert_not_called()
        for obsolete in ("save", "prepare", "auto"):
            with self.assertRaises(ValueError):
                self.submit(obsolete)

        def prepare(authorize, on_owned):
            self.assertTrue(authorize("add"))
            self.assertFalse(authorize("add"))
            self.assertFalse(authorize("save"))
            on_owned(URL)
            return URL

        def save(authorize):
            self.assertFalse(authorize("add"))
            self.assertTrue(authorize("save"))
            self.assertFalse(authorize("save"))
            return URL

        self.writer.prepare_new.side_effect = prepare
        self.browser.return_value.__enter__.side_effect = [self.writer, self.reader]
        self.writer.save_prepared.side_effect = save
        self.assertEqual(self.submit("submit"), {"result": "saved", "url": URL})
        self.assertEqual(len(self.background.tasks), 1)
        self.assertEqual(self.background.tasks[0].args, (1, 1, 1, self.scope, URL))
        self.assertTrue(self.background.tasks[0].kwargs["confirmed_save"])
        self.assertEqual(self.background.tasks[0].kwargs["bindings"], self.writer.resolve.return_value)
        self.writer.prepare_owned.assert_not_called()
        self.writer.prepare_new.assert_called_once()
        record.assert_called_once()
        save_claim.assert_called_once()
        self.reader.verify_saved.assert_called_once_with(owned=URL)
        self.assertEqual(self.db.commit.call_count, 2)

    def test_two_courts_and_name_only_outgoing_are_resolved_together_before_add(self):
        client = native.AssignmentBindingClient(b"{}")
        self.browser.return_value.__enter__.return_value = client
        client.page = Mock()
        client.court_addresses = Mock(return_value=("Тестовая улица", ""))
        client.inspect_docket = Mock(return_value="not_found")
        client._check_add_link = Mock()
        court = ("Суд", "2" + GUID[1:])
        other = ("Суд", "3" + GUID[1:])
        client._lookup = Mock(return_value=[other, court, court])
        client._participant = Mock(return_value=(native.Binding("ctrl_select_debtor", "0", "Должник", GUID), ()))
        document = native.DocumentBinding("ctrl_selector2", "15", "15", "4" + GUID[1:],
                                          "101", "07.01.2099", "Тестов Иван", "Должник: Тестов Иван", True)
        client._documents = Mock(return_value=(document,))
        self.draft.values.update(workflow_mode="refusal", practitioner="", practitioner_reference="")
        client.prepare_new = Mock(side_effect=SroError("stop"))
        self.patch(submission, "prepared_effect").return_value = None
        preview = json.loads(self.submit("check").body)
        self.assertEqual(preview["result"], "choose")
        self.assertEqual(len(preview["courts"]), 2)
        self.assertTrue(preview["outgoing"][0]["incomplete"])
        client.prepare_new.assert_not_called()
        with self.assertRaisesRegex(self.routes.HTTPException, "заново"):
            self.submit("check", preview["token"])
        result = json.loads(self.submit("submit").body)
        self.assertEqual(result["result"], "choose")
        self.assertEqual(len(result["courts"]), 2)
        self.assertTrue(result["courts"][1].endswith(other[1]))
        self.assertEqual(result["outgoing"], [dict(url=document.review_url, number="15", registration="101",
                                                   date="07.01.2099", document_date="", debtor="Тестов Иван",
                                                   link_basis="debtor", incomplete=True)])
        token = result["token"]
        for options in (dict(court=1), dict(confirm_outgoing=True), dict(court=2, confirm_outgoing=True)):
            with self.assertRaises(self.routes.HTTPException):
                self.submit("submit", token, **options)
        client.court_addresses.return_value = ("Другой адрес", "")
        with self.assertRaises(self.routes.HTTPException):
            self.submit("submit", token, court=1, confirm_outgoing=True)
        client.court_addresses.return_value = ("Тестовая улица", "")
        client._lookup.return_value = [court]
        with self.assertRaises(self.routes.HTTPException):
            self.submit("submit", token, court=1, confirm_outgoing=True)
        client.prepare_new.assert_not_called()
        self.assertIsNone(client._resolved)
        self.db.commit.assert_not_called()
        client._lookup.return_value = [court, other]
        with self.assertRaisesRegex(self.routes.HTTPException, "stop"):
            self.submit("submit", token, court=1, confirm_outgoing=True)
        self.assertEqual(client._resolved[0][0].guid, other[1])
        client.prepare_new.assert_called_once()

        # Another employee registers the other court while our prompt is open.
        client.prepare_new.reset_mock()
        client.inspect_docket.return_value = "candidate"
        client._candidate_url = URL
        client._open = Mock()
        registered = (replace(client._resolved[0][0], guid=court[1]), *client._resolved[0][1:])
        fields = native._expected(registered, client._resolved[1])
        client._form_values = Mock(return_value={k: [v] for k, v in fields.items() if v is not None})
        with self.assertRaisesRegex(self.routes.HTTPException, "поля и связи"):
            self.submit("submit", token, court=1, confirm_outgoing=True)
        client.prepare_new.assert_not_called()
        self.assertFalse(self.background.tasks)

    def test_different_prior_save_identity_blocks_existing_result_and_all_prints(self):
        self.writer.candidate = URL
        effect = SimpleNamespace(operation="assignment", assignment_id=1, user_id=1, scope="b" * 64,
                                 prepared_url=URL, save_started_at=True, confirmed_at=None)
        self.db.get.side_effect = lambda model, *args, **kwargs: self.user if model == self.routes.User else effect
        with self.assertRaisesRegex(self.routes.HTTPException, "отличается от отправленного"):
            self.submit("check")
        self.assertFalse(self.background.tasks)
        self.writer.prepare_new.assert_not_called()
        self.db.commit.assert_not_called()

    def test_existing_document_conflict_only_links_the_same_debtor_court_case_and_act(self):
        client = native.AssignmentBindingClient(b"{}")
        self.browser.return_value.__enter__.return_value = client
        client.page = Mock(url=URL)
        client.inspect_docket = Mock(return_value="candidate")
        client._candidate_url = URL
        client._open = Mock()
        court = native.Binding("ctrl_select_court", "Суд", "Суд", "2" + GUID[1:])
        participant = native.Binding("ctrl_select_debtor", "0", "Должник", "3" + GUID[1:])
        client._lookup = Mock(return_value=[("Суд", court.guid)])
        client._participant = Mock(return_value=(participant, ()))
        client._practitioner = Mock()
        client._documents = Mock(side_effect=SroError("private", code="document_missing"))
        client.prepare_new = Mock()
        client.save_prepared = Mock()
        data = submission.snapshot(self.draft, DOCKET, db=self.db)
        expected = native._expected((court, participant), native.assignment_fields(DOCKET, data["values"]))
        posted = {k: [value] for k, value in expected.items() if value is not None}
        for field in ("txt_as_protocol_num_1", "txt_as_protocol_pt_1", "dt_as_protocol_date_1"):
            posted[native._PANEL + field] = ["other"]
        client._form_values = Mock(return_value=posted)
        for action in ("check", "submit"):
            result = self.submit(action)
            self.assertEqual(result.status_code, 409)
            self.assertEqual(result.headers["X-Assignment-Outcome"], "conflict")
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            body = json.loads(result.body)
            self.assertEqual(body["url"], URL)
            for label in ("исходящий документ", "номер протокола", "пункт протокола", "дату протокола"):
                self.assertIn(label, body["detail"])
            self.assertNotIn("private", body["detail"])
        # A fresh candidate could belong to the other court while a staff choice is pending.
        with self.assertRaises(self.routes.HTTPException):
            self.submit("submit", "previous-choice", court=1)
        for key in (court.hidden, participant.hidden, native._PANEL + "dt_as_file_date",
                    native._PANEL + "txt_as_file_num_px", native._PANEL + "txt_as_file_num"):
            client._form_values.return_value = {**posted, key: ["different"]}
            with self.assertRaisesRegex(self.routes.HTTPException, "Сверьте должника") as failed:
                self.submit("check")
            self.assertNotIn(URL, str(failed.exception))
        client.prepare_new.assert_not_called()
        client.save_prepared.assert_not_called()
        self.assertFalse(self.background.tasks)
        self.db.commit.assert_not_called()

    def test_one_exact_act_wins_over_debtor_but_tied_acts_need_a_signed_choice(self):
        client = native.AssignmentBindingClient(b"{}")
        self.browser.return_value.__enter__.return_value = client
        client.inspect_docket = Mock(return_value="not_found")
        client._check_add_link = Mock()
        client._lookup = Mock(return_value=[("Суд", "2" + GUID[1:])])
        client._participant = Mock(return_value=(native.Binding("ctrl_select_debtor", "0", "Должник", GUID), ()))
        debtor = native.DocumentBinding("ctrl_selector2", "15", "15", "3" + GUID[1:],
                                        "101", "07.01.2099", "Должник", f"Должник, {DOCKET}", False)
        act = replace(debtor, guid="4" + GUID[1:], registration="102", debtor="", act_match=True,
                      annotation=f"Определение от 06.01.2099 по делу № {DOCKET}")
        client._documents = Mock(return_value=(act, debtor))
        self.draft.values.update(workflow_mode="refusal", practitioner="", practitioner_reference="")
        client.prepare_new = Mock(side_effect=SroError("stop"))
        self.patch(submission, "prepared_effect").return_value = None
        available = self.patch(submission, "check_available")
        self.assertEqual(json.loads(self.submit("check").body), {"result": "ready"})
        self.assertIn(submission.digest("outgoing", act.guid), available.call_args.args[1])
        with self.assertRaisesRegex(self.routes.HTTPException, "stop"):
            self.submit("submit")
        self.assertEqual(client._resolved[0][-1], act)
        client.prepare_new.reset_mock()
        other = replace(act, guid="5" + GUID[1:], registration="103")
        client._documents.return_value = (act, other, debtor)
        review = json.loads(self.submit("submit").body)
        self.assertEqual([b["link_basis"] for b in review["outgoing"]], ["act", "act", "debtor"])
        with self.assertRaisesRegex(self.routes.HTTPException, "Выберите"):
            self.submit("submit", review["token"])
        client._documents.return_value = (act, other, replace(debtor, annotation="Другая запись"))
        with self.assertRaisesRegex(self.routes.HTTPException, "изменились"):
            self.submit("submit", review["token"], outgoing=0)
        client.prepare_new.assert_not_called()

    def test_each_selected_document_is_signed_and_bound_through_registry_readback(self):
        client = native.AssignmentBindingClient(b"{}")
        self.browser.return_value.__enter__.return_value = client
        client.page = Mock(url=URL)
        client._candidate_url = URL
        client.inspect_docket = Mock(return_value="not_found")
        client._check_add_link = Mock()
        client._lookup = Mock(return_value=[("Суд", "2" + GUID[1:])])
        client._participant = Mock(return_value=(native.Binding("ctrl_select_debtor", "0", "Должник", GUID), ()))
        first = native.DocumentBinding("ctrl_selector2", "15", "15", "3" + GUID[1:],
                                       "101", "07.01.2099", "Должник", DOCKET, False)
        sent = (first, replace(first, guid="4" + GUID[1:], registration="102", date="08.01.2099"))
        received = tuple(replace(first, control="ctrl_selector1", query="13", guid=str(idx) + GUID[1:],
                                 registration=str(idx + 100)) for idx in (5, 6))
        client._documents = lambda number, outgoing, **options: sent if outgoing else received
        self.draft.values.update(workflow_mode="refusal", practitioner="", practitioner_reference="", incoming_number="13")
        client.prepare_new = Mock(side_effect=SroError("stop"))
        self.patch(submission, "prepared_effect").return_value = None
        all_received, all_sent = received, sent
        received = (replace(received[0], registration_only=True, incomplete=True, registration="13"),)
        sent = sent[:1]
        single = json.loads(self.submit("submit").body)
        self.assertEqual(single["incoming"][0]["number"], "")
        with self.assertRaisesRegex(self.routes.HTTPException, "номеру регистрации"):
            self.submit("submit", single["token"])
        received = (replace(all_received[0], incomplete=True, debtor="Тестов И.П."),)
        short = json.loads(self.submit("check").body)
        self.assertEqual(short["result"], "choose")
        self.assertTrue(short["incoming"][0]["incomplete"])
        with self.assertRaisesRegex(self.routes.HTTPException, "инициалы"):
            self.submit("submit", short["token"])
        received = (replace(received[0], annotation="Другая аннотация"),)
        with self.assertRaisesRegex(self.routes.HTTPException, "изменились"):
            self.submit("submit", short["token"], incoming=0)
        client.prepare_new.assert_not_called()
        received, sent = all_received, all_sent
        result = json.loads(self.submit("submit").body)
        self.assertEqual([b["registration"] for b in result["incoming"]], ["105", "106"])
        self.assertEqual([b["date"] for b in result["outgoing"]], ["07.01.2099", "08.01.2099"])
        for options in (dict(incoming=0), dict(outgoing=1), dict(incoming=2, outgoing=1)):
            with self.assertRaises(self.routes.HTTPException):
                self.submit("submit", result["token"], **options)
        original = sent
        for change in (dict(date="09.01.2099"), dict(annotation=""), dict(guid="7" + GUID[1:]),
                       dict(registration="202"), dict(query="015"), dict(document_date="03.01.2099"),
                       dict(registration_only=True)):
            sent = first, replace(original[1], **change)
            self.assertNotEqual(submission.effect_scope(self.scope, (original[1],)),
                                submission.effect_scope(self.scope, (sent[1],)))
            with self.assertRaisesRegex(self.routes.HTTPException, "изменились"):
                self.submit("submit", result["token"], incoming=0, outgoing=1)
        client.prepare_new.assert_not_called()
        sent = original
        with self.assertRaisesRegex(self.routes.HTTPException, "stop"):
            self.submit("submit", result["token"], incoming=0, outgoing=1)
        bindings, fields = client._resolved
        self.assertEqual(bindings[-2:], (received[0], sent[1]))
        client.inspect_docket.return_value = "candidate"
        client._open = Mock()
        posted = {k: [v] for k, v in native._expected(bindings, fields).items() if v is not None}
        client._form_values = Mock(return_value=posted)
        data = submission.snapshot(self.draft, DOCKET, db=self.db)
        self.assertEqual(client.resolve(**data), bindings)
        client.verify_saved(owned=URL)
        for chosen, other in ((received[0], received[1]), (sent[1], sent[0])):
            posted[chosen.hidden] = [other.guid]
            with self.assertRaisesRegex(self.routes.HTTPException, "поля и связи"):
                self.submit("submit", result["token"], incoming=0, outgoing=1)
            posted[chosen.hidden] = [chosen.guid]
        client.prepare_new.assert_called_once()
        self.assertFalse(self.background.tasks)

    def test_readback_uses_saved_court_and_checks_the_same_outgoing_identity(self):
        client = native.AssignmentBindingClient(b"{}")
        client.page = Mock(url=URL)
        client._candidate_url = URL
        client.inspect_docket = Mock(return_value="candidate")
        client._open = Mock()
        court = native.Binding("ctrl_select_court", "Суд", "Суд", "2" + GUID[1:])
        client._lookup = Mock(return_value=[("Суд", GUID), ("Суд", court.guid)])
        participant = native.Binding("ctrl_select_debtor", "0", "Должник", "3" + GUID[1:])
        document = native.DocumentBinding("ctrl_selector2", "15", "15", "c" + GUID[1:],
                                          "101", "07.01.2099", "", "Должник:", True)
        client._participant = Mock(return_value=(participant, ()))
        client._documents = Mock(return_value=(replace(document, guid="5" + GUID[1:]), document))
        self.draft.values.update(workflow_mode="refusal", practitioner="", practitioner_reference="")
        data = submission.snapshot(self.draft, DOCKET, db=self.db)
        bindings = (court, participant, document)
        expected = native._expected(bindings, native.assignment_fields(DOCKET, data["values"]))
        posted = {k: [value] for k, value in expected.items() if value is not None}
        posted[document.hidden] = [document.guid.upper()]
        self.assertEqual(native._rows([dict(First="15", Second=document.guid.upper())]), [("15", document.guid)])
        client._form_values = Mock(return_value=posted)
        self.assertEqual(client.resolve(**data), bindings)
        client.verify_saved(owned=URL)
        posted[document.hidden].append(document.guid)
        with self.assertRaises(SroError):
            client.verify_saved(owned=URL)
        posted[document.hidden] = [GUID]
        with self.assertRaises(SroError):
            client.verify_saved(owned=URL)
        with self.assertRaises(SroError):
            client.resolve(**data)
        posted[document.hidden] = [document.guid]
        posted[court.hidden] = [native._EMPTY]
        with self.assertRaises(SroError):
            client.resolve(**data)

    def test_recover_assignment_across_transport_interruptions(self):
        from playwright.sync_api import TimeoutError as BrowserTimeout

        self.patch(submission, "prepared_effect").side_effect = [None, URL]
        self.patch(submission, "record_prepared")
        self.patch(submission, "refresh_prepared_scope")
        claim = self.patch(submission, "start_prepared_save")
        interrupted = Mock(candidate=None, interrupted_read=True)
        interrupted.resolve.side_effect = native.BrowserError("Failed to fetch")
        resumed = Mock(candidate=None)
        resumed.resolve.return_value = self.writer.resolve.return_value

        def allocate(authorize, on_owned):
            self.assertTrue(authorize("add"))
            on_owned(URL)
            raise BrowserTimeout("disconnected during fill")

        def lost(authorize):
            self.assertTrue(authorize("save"))
            raise BrowserTimeout("response lost after dispatch")

        self.writer.prepare_new.side_effect = allocate
        resumed.save_prepared.side_effect = lost
        unavailable = Mock(candidate=None)
        unavailable.resolve.return_value = self.writer.resolve.return_value
        self.browser.return_value.__enter__.side_effect = [interrupted, self.writer, resumed, unavailable, self.reader]
        self.assertEqual(self.submit("submit"), {"result": "saved", "url": URL})
        self.writer.prepare_new.assert_called_once()
        self.writer.save_prepared.assert_not_called()
        resumed.prepare_new.assert_not_called()
        resumed.prepare_owned.assert_called_once_with(URL)
        resumed.save_prepared.assert_called_once()
        claim.assert_called_once()
        self.reader.verify_saved.assert_called_once_with(owned=URL)
        self.reader.save_prepared.assert_not_called()
        self.assertEqual(len(self.background.tasks), 1)

    def test_refused_lookup_and_changed_session_never_start_creation(self):
        from playwright.sync_api import TimeoutError as BrowserTimeout

        self.writer.resolve.side_effect = BrowserTimeout("lookup")
        self.writer.refused_read = True
        with self.assertRaises(self.routes.HTTPException):
            self.submit("submit")
        self.writer.resolve.assert_called_once()
        self.writer.refused_read = False
        self.routes.auth.active_external_state.side_effect = [(1, b"first"), (1, b"first"), (2, b"next")]
        with self.assertRaises(self.routes.HTTPException) as changed:
            self.submit("submit")
        self.assertEqual(changed.exception.status_code, 409)
        self.assertEqual(self.writer.resolve.call_count, 2)
        self.writer.prepare_new.assert_not_called()

    def test_partial_archive_hit_prevents_restart_that_could_grant_add(self):
        self.writer.registry_match_seen = True
        self.writer.resolve.side_effect = SroError("interrupted", code="registry_timeout")
        with self.assertRaises(self.routes.HTTPException):
            self.submit("submit")
        self.writer.resolve.assert_called_once()
        self.writer.prepare_new.assert_not_called()

    def test_interrupted_blank_never_reuses_changed_bindings(self):
        from playwright.sync_api import TimeoutError as BrowserTimeout

        self.patch(submission, "prepared_effect").return_value = URL
        self.writer.prepare_owned.side_effect = BrowserTimeout("disconnected")
        self.reader.candidate = None
        self.reader.resolve.return_value = ()
        self.browser.return_value.__enter__.side_effect = [self.writer, self.reader]
        with self.assertRaises(self.routes.HTTPException):
            self.submit("submit")
        self.reader.prepare_new.assert_not_called()
        self.reader.prepare_owned.assert_not_called()
        self.reader.save_prepared.assert_not_called()
        self.assertFalse(self.background.tasks)

    def test_lost_save_does_not_repeat_add_or_trigger_numbered_print(self):
        self.patch(submission, "prepared_effect").return_value = URL
        self.patch(submission, "refresh_prepared_scope")
        save_claim = self.patch(submission, "start_prepared_save")

        def lost(authorize):
            self.assertTrue(authorize("save"))
            raise SroError("private")

        self.writer.save_prepared.side_effect = lost
        with self.assertRaisesRegex(self.routes.HTTPException, "Сверить сохранение"):
            self.submit("submit")
        self.writer.prepare_new.assert_not_called()
        self.writer.prepare_owned.assert_called_once_with(URL)
        save_claim.assert_called_once()
        self.assertFalse(self.background.tasks)
        self.db.execute.assert_not_called()

    def test_assignment_binding_rejects_a_tab_from_another_employee(self):
        request = self.routes.BindingRequest(scope=self.scope, action="submit", employee=self.user.id + 1)
        with self.assertRaises(self.routes.HTTPException) as stopped:
            self.routes.assignment_bindings(1, request, self.background, self.user, self.db)
        self.assertEqual(stopped.exception.status_code, 409)
        self.browser.assert_not_called()
        self.db.commit.assert_not_called()

    def test_outgoing_lookup_failure_allows_a_corrected_draft_to_prepare(self):
        prepared = self.patch(submission, "prepared_effect")
        prepared.return_value = None
        self.patch(submission, "record_prepared")
        claim = self.patch(submission, "claim")
        error = "Не найден исходящий документ с этим номером."
        corrected_binding = native.Binding("ctrl_selector2", "16", "№ 16", GUID)
        self.writer.resolve.side_effect = [SroError(error), (corrected_binding,)]

        with self.assertRaises(self.routes.HTTPException) as stopped:
            self.submit("submit")
        self.assertEqual(stopped.exception.detail, error)
        claim.assert_not_called()
        self.writer.prepare_new.assert_not_called()
        self.writer.save_prepared.assert_not_called()

        def prepare(authorize, on_owned):
            self.assertTrue(authorize("add"))
            on_owned(URL)

        self.draft.values["outgoing_number"] = "16"
        self.writer.prepare_new.side_effect = prepare
        self.patch(submission, "start_prepared_save")
        self.writer.save_prepared.side_effect = lambda authorize: URL if authorize("save") else None
        self.reader.resolve.return_value = (corrected_binding,)
        self.browser.return_value.__enter__.side_effect = [self.writer, self.reader]
        self.assertEqual(self.submit("submit")["result"], "saved")
        self.assertEqual(self.writer.resolve.call_args.kwargs["values"]["outgoing_number"], "16")
        claim.assert_called_once()
        self.writer.save_prepared.assert_called_once()

    def test_existing_or_inactive_never_adds_and_lost_save_does_not_confirm(self):
        with self.assertRaises(ValueError):
            self.submit("auto")
        self.patch(submission, "prepared_effect").return_value = None
        self.user.is_active = False
        with self.assertRaises(self.routes.HTTPException):
            self.submit("submit")
        self.browser.assert_not_called()
        self.user.is_active = True
        self.writer.candidate = URL
        self.assertEqual(self.submit("submit"), {"result": "existing", "url": URL})
        self.writer.prepare_new.assert_not_called()
        self.writer.save_prepared.assert_not_called()
        self.assertEqual(len(self.background.tasks), 1)
        self.assertFalse(self.background.tasks[0].kwargs["confirmed_save"])
        self.db.commit.assert_called_once()
        self.db.commit.reset_mock()
        self.background.tasks.clear()
        self.writer.candidate = None

        def lost(authorize, on_owned):
            self.assertTrue(authorize("add"))
            raise SroError("sensitive")

        self.writer.prepare_new.side_effect = lost
        with self.assertRaises(self.routes.HTTPException) as stopped:
            self.submit("submit")
        self.assertNotIn("sensitive", stopped.exception.detail)
        self.assertFalse(self.background.tasks)
        self.db.commit.assert_called_once()
        self.db.execute.assert_not_called()
        self.db.scalar.return_value = "reserved"
        with self.assertRaises(self.routes.HTTPException):
            self.submit("check")

    def test_prepare_records_allocated_form_even_if_draft_changes_during_add(self):
        self.patch(submission, "prepared_effect").return_value = None
        record = self.patch(submission, "record_prepared")

        def prepare(authorize, on_owned):
            self.assertTrue(authorize("add"))
            self.draft.values["comments"] = "Из другой вкладки"
            on_owned(URL)
            self.fail("Changed draft must stop before filling the form")

        self.writer.prepare_new.side_effect = prepare
        with self.assertRaises(self.routes.HTTPException):
            self.submit("submit")

        record.assert_called_once()
        self.assertEqual(record.call_args.args[-1], URL)
        self.writer.save_prepared.assert_not_called()

    def test_check_after_save_lost_reply_confirms_only_a_verified_registry_match(self):
        self.writer.candidate = URL
        effect = SimpleNamespace(operation="assignment", assignment_id=1, user_id=self.user.id,
                                 scope=submission.effect_scope(self.scope, self.writer.resolve.return_value),
                                 prepared_url=URL, save_started_at=True, confirmed_at=None)

        def current(model, key, **options):
            if model is self.routes.User:
                return self.user
            return effect if key == submission.digest("assignment", 1) else None

        self.db.get.side_effect = current
        self.assertEqual(self.submit("check"), {"result": "saved", "url": URL})
        self.assertTrue(self.background.tasks[0].kwargs["confirmed_save"])
        self.writer.verify_saved.assert_called_once_with(owned=URL)
        self.db.execute.assert_called_once()
        self.db.commit.assert_called_once()
        self.writer.prepare_new.assert_not_called()
        self.writer.save_prepared.assert_not_called()

    def test_recheck_can_complete_a_recent_partial_save_until_the_first_number_claim(self):
        routes = self.routes
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        AssignmentSroEffect.__table__.create(engine)
        self.db = self.enterContext(Session(engine))
        get = self.db.get
        self.patch(self.db, "get").side_effect = lambda model, *args, **opts: (
            self.user if model == routes.User else get(model, *args, **opts))
        self.patch(routes, "SessionLocal").return_value.__enter__.return_value = self.db
        self.patch(routes.training, "active").return_value = False
        self.patch(routes, "_require_current")
        self.patch(routes, "resolve_practitioner").return_value = self.manager
        self.patch(routes.documents, "document_scope").return_value = "b" * 64
        self.writer.prepare_new.side_effect = lambda authorize, on_owned: authorize("add") and on_owned(URL)
        self.writer.save_prepared.side_effect = lambda authorize: authorize("save") and URL
        self.reader.candidate = URL
        self.browser.return_value.__enter__.side_effect = [self.writer, self.reader, self.reader, self.reader]
        files = {}
        self.patch(routes, "_file").side_effect = lambda db, aid, kind: files.get(kind)

        def receive(db, user, aid, docket, forms, *args, **kwargs):
            slot = "cover" if files else "extract"
            self.assertEqual([form.kind for form in forms], [slot] if files else ["extract", "cover"])
            files[slot] = SimpleNamespace(version=1, scope_digest="b" * 64, reviewed_at=None, valid_through=None,
                                          case_check="matched", uploaded_at=1, filename=slot, pdf=b"pdf", original_docx=None)
            return {"loaded": [slot], "errors": {} if slot == "cover" else {"cover": "timeout"}}, 200

        def issue(*args):
            self.assertTrue(args[4](175, 1))
            raise SroError("lost")

        self.patch(routes, "_receive_forms").side_effect = receive
        download = self.patch(routes, "EligibilityPrintClient").return_value.__enter__.return_value.download_numbered
        download.side_effect = issue

        def collect(action):
            self.assertEqual(self.submit(action), {"result": "saved", "url": URL})
            task = self.background.tasks.pop()
            task.func(*task.args, **task.kwargs)

        collect("submit")
        self.assertEqual(set(files), {"extract"})
        download.assert_not_called()
        scope = submission.effect_scope(self.scope, self.reader.resolve.return_value)

        def permitted(actor=1, session=1, effect=scope, address=URL):
            return submission.can_resume_collection(self.db, self.draft, actor, session, effect, address)

        self.assertTrue(permitted())
        self.assertFalse(permitted(actor=2))
        self.assertFalse(permitted(session=2))
        self.assertFalse(permitted(effect="c" * 64))
        self.assertFalse(permitted(address=PERSON))
        with patch.object(self.draft, "version", 2):
            self.assertFalse(permitted())
        key = submission.digest("assignment-forms", submission._readback_key(self.draft))
        self.db.get(AssignmentSroEffect, key).confirmed_at -= timedelta(minutes=11)
        self.db.flush()
        self.assertFalse(permitted())
        self.db.rollback()
        collect("check")
        self.assertEqual(set(files), {"extract", "cover"})
        download.assert_called_once()
        self.assertFalse(permitted())
        collect("check")
        download.assert_called_once()
        self.writer.save_prepared.assert_called_once()

    def test_confirmed_collection_claims_proposed_number_once_even_when_response_is_lost(self):
        routes = self.routes
        self.patch(submission, "assignment_receipts").return_value = {
            aid: {"state": "saved", "url": URL} for aid in (1, 2, 3)
        }
        self.patch(routes, "SessionLocal").return_value.__enter__.return_value = self.db
        self.patch(routes.training, "active").return_value = False
        current = SimpleNamespace(version=1, scope_digest="b" * 64, reviewed_at=None, valid_through=None,
                                  case_check="matched", uploaded_at=1, filename="form.docx",
                                  original_docx=b"source", pdf=b"converted")
        self.patch(routes, "_file").side_effect = lambda db, aid, kind: None if kind == "eligibility" else current
        self.patch(routes.documents, "document_scope").return_value = "b" * 64
        self.patch(routes, "_require_current")
        self.patch(routes, "resolve_practitioner").return_value = self.manager
        self.patch(routes, "_start_upload").return_value = (DOCKET, 1, {})
        prepare = self.patch(routes.documents, "prepare_document")
        store = self.patch(routes, "_save_upload")
        receive = self.patch(routes, "_receive_forms")
        browser = self.patch(routes, "EligibilityPrintClient")
        download = browser.return_value.__enter__.return_value.download_numbered
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        AssignmentSroEffect.__table__.create(engine)
        with Session(engine) as receipts:
            self.db.scalar.side_effect = receipts.scalar
            self.db.add.side_effect = receipts.add
            self.db.execute.side_effect = receipts.execute
            self.db.commit.side_effect = receipts.commit
            self.db.rollback.side_effect = receipts.rollback
            store.side_effect = lambda *args: receipts.commit()

            def collect(aid):
                routes._collect_verified_forms(aid, 1, 1, self.scope, URL, confirmed_save=True)

            def issue(name, registration, first, copies, authorize, limit):
                self.assertEqual((name, registration, first, copies), (self.manager["name"], "1", None, None))
                self.assertFalse(authorize(123, 2))
                self.assertTrue(authorize(123, 1))
                self.assertFalse(authorize(123, 1))
                raise SroError("lost")

            download.side_effect = issue
            collect(1)
            collect(1)
            download.assert_called_once()
            for key in submission.print_keys(1, 123, 1):
                self.assertIsNone(receipts.get(AssignmentSroEffect, key).confirmed_at)
            receipts.expunge_all()
            collect(2)  # Same number is blocked across assignments.
            self.assertFalse(submission.print_requested(receipts, 2))
            store.assert_not_called()

            def success(name, registration, first, copies, authorize, limit):
                self.assertTrue(authorize(124, 1))
                current.version += 1
                current.reviewed_at = True
                return "official.pdf", b"official"

            download.side_effect = success
            collect(2)
            receive.assert_not_called()
            prepare.assert_called_once_with("official.pdf", b"official", "eligibility", DOCKET)
            store.assert_called_once_with(self.db, 1, 2, "eligibility", "b" * 64, "0", prepare.return_value)
            for key in submission.print_keys(2, 124, 1):
                self.assertIsNotNone(receipts.get(AssignmentSroEffect, key).confirmed_at)

            def swapped(*args):
                self.assertTrue(args[4](125, 1))
                current.original_docx = b"changed"
                current.version += 1
                current.reviewed_at = True
                return "official.pdf", b"official"

            current.reviewed_at = None
            download.side_effect = swapped
            collect(3)
            store.assert_called_once()
            self.assertTrue(submission.print_requested(receipts, 3))

    def test_numbered_receipt_and_file_share_commit_and_refuse_stale_catalogue(self):
        routes = self.routes
        browser = self.patch(routes, "EligibilityPrintClient")
        self.patch(routes, "_require_current")
        self.patch(routes, "_file").return_value = None
        manager = self.patch(routes, "resolve_practitioner")
        manager.return_value = self.manager
        self.patch(routes, "_start_upload").return_value = (DOCKET, 1, {})
        self.patch(routes.documents, "prepare_document").return_value = SimpleNamespace(
            original_docx=None, pdf=b"test", filename="test.pdf", case_check="manual")
        request = routes.NumberedRequest(scope=self.scope, first=41, copies=2, version="0")

        def issue(*args):
            self.assertFalse(args[4](42, 2))
            self.assertTrue(args[4](41, 2))
            self.db.commit.assert_called_once()
            return "test.pdf", b"test"

        browser.return_value.__enter__.return_value.download_numbered.side_effect = issue
        self.assertEqual(routes.receive_eligibility(1, request, self.user, self.db), {"result": "received"})
        self.db.execute.assert_called_once()
        self.assertEqual(self.db.commit.call_count, 2)
        self.db.reset_mock()
        manager.side_effect = [self.manager, None]
        with self.assertRaises(routes.HTTPException):
            routes.receive_eligibility(1, request, self.user, self.db)
        self.db.commit.assert_not_called()
