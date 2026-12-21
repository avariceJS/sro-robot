from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from app.services.fields import disposition_review_requisites, partial_address_hint, review_fields, review_fields_with_occurrence, summary
from app.db.models import TaskStatus
from app.services import assignments, fields as office_fields, tasks
from sro_robot.core.extract import parse, parse_file
from sro_robot.core.entity_extract import parse_entity
from sro_robot.core.models import card_to_fields
from app.services.assignments import automatic_preparation_reason
from sro_robot.core.models import Field


class ReviewFieldEvidenceTests(unittest.TestCase):
    def test_only_explicit_registration_is_shown_on_editable_person_tasks(self):
        address = "г. Учебный, д. 12"
        task = SimpleNamespace(scenario="person_card", status=TaskStatus.needs_review, values={},
                               recognized={"address": {"value": address, "source_excerpt": "Адрес: " + address},
                                           "address_kind": {"value": "registration"}})

        def shown():
            return {row.attr: row for row in review_fields(task)}

        self.assertEqual(shown()["address"].value, "")
        self.assertEqual(shown()["address_kind"].value, "")
        self.assertTrue(shown()["address"].omission_note)
        self.assertEqual(task.values, {})
        task.recognized["address"]["source_excerpt"] = "Адрес регистрации: " + address
        self.assertEqual(shown()["address"].value, address)
        task.recognized["address"]["source_excerpt"] = "Место жительства: " + address
        self.assertIn("Фактический адрес", shown()["address"].omission_note)
        task.status = TaskStatus.awaiting_preview
        self.assertEqual(shown()["address"].value, address)

    def test_staff_can_enter_a_registration_that_was_only_an_unclassified_hint(self):
        value = "г. Учебный, д. 12"
        task = SimpleNamespace(scenario="person_card", status=TaskStatus.needs_review, values={},
                               recognized={"address": {"value": value, "source_excerpt": "Адрес: " + value}})
        def shown():
            return next(row.value for row in review_fields(task) if row.attr == "address")

        self.assertEqual(shown(), "")
        for kind in ("actual", "postal"):
            self.assertFalse(tasks._review_values(task, {"address": value, "address_kind": kind})["address"])
        task.values = tasks._review_values(task, {"address": value, "address_kind": "registration"})
        self.assertEqual(shown(), value)
        task.values = tasks._review_values(task, {"address": "", "address_kind": "registration"})
        self.assertEqual((shown(), task.values["address_kind"]), ("", ""))

    def test_worklist_participant_uses_names_without_repeating_other_document_fields(self) -> None:
        person = SimpleNamespace(
            scenario="person_card",
            recognized={"case_number": {"value": "А99-123/2099"}, "doc_date": {"value": "21.05.2099"}},
            values={},
        )
        self.assertEqual(summary(person), "")
        person.values = {"last_name": "Иванов", "first_name": "Иван", "middle_name": "Иванович"}
        self.assertEqual(summary(person), "Иванов Иван Иванович")

        organization = SimpleNamespace(
            scenario="entity_review",
            recognized={"entity_kind": {"value": "legal_entity"}, "legal_name": {"value": "ООО «Пример»"}},
            values={},
        )
        self.assertEqual(summary(organization), "ООО «Пример»")
        organization.recognized.pop("legal_name")
        self.assertEqual(summary(organization), "")

    def test_worklist_participant_skips_an_unsupported_stored_scenario(self) -> None:
        task = SimpleNamespace(scenario="person", recognized={}, values={"last_name": "Тестов"})
        self.assertEqual(summary(task), "")

    @staticmethod
    def person_suggestion(*, variant: int, start: int, confidence: float = 0.8,
                          last_name: str = "Макетов", first_name: str = "Иван",
                          middle_name: str = "Иванович", **values: str) -> dict:
        fields = {}
        for attr, value in {
            "last_name": last_name,
            "first_name": first_name,
            "middle_name": middle_name,
            **values,
        }.items():
            fields[attr] = {
                "value": value,
                "confidence": confidence,
                "source_variant": variant,
                "source_start": start,
                "source_end": start + len(value),
                "source_excerpt": value,
                "source_boxes": [{"page": 1, "x": start / 1000, "y": 0.1,
                                  "width": 0.1, "height": 0.02}],
            }
        return {
            "kind": "application_person",
            "copyable_fields": list(fields),
            "fields": fields,
        }

    def test_old_wrapped_manager_is_not_offered_or_renumbered_as_debtor(self):
        manager = self.person_suggestion(variant=0, start=80, inn="772881234508")
        manager["fields"]["fio"] = {
            "source_start": 80,
            "source_excerpt": "Арбитражного управляющего\n".rjust(45) + "Макетов Иван Иванович",
        }
        stored = [manager]
        task = SimpleNamespace(scenario="person_card", recognized={"_review_suggestions_v1": stored}, values={})
        rows, selected = review_fields_with_occurrence(task)
        self.assertIsNone(selected)
        self.assertFalse(any(row.value for row in rows))
        task.values = {"last_name": "Макетов", "first_name": "Иван", "middle_name": "Иванович"}
        rows = review_fields(task)
        self.assertIsNone(office_fields.alternate_person_inn(task, rows))
        self.assertEqual(next(row.value for row in rows if row.attr == "first_name"), "Иван")
        task.values = {}
        debtor = self.person_suggestion(variant=0, start=150, last_name="Петров")
        stored.append(debtor)
        self.assertEqual(review_fields_with_occurrence(task)[1], (1, debtor))

    def test_partial_address_hint_keeps_a_matched_identity_and_rejects_conflicts(self) -> None:
        candidate = self.person_suggestion(
            variant=0, start=30, inn="990014232035", snils="112-233-445 95",
            address="г. Учебный, Учебная область",
        )
        candidate["fields"]["address"]["review_only"] = True
        candidate["fields"]["address"]["source_page"] = 1
        candidate["copyable_fields"].remove("address")
        task = SimpleNamespace(
            scenario="person_card",
            recognized={"_review_suggestions_v1": [candidate]},
            values={},
        )
        hint = {"value": "г. Учебный, Учебная область", "page": 1}
        self.assertEqual(partial_address_hint(task, *review_fields_with_occurrence(task)), hint)
        for key, value in (("inn", "990004321007"), ("snils", "112-233-465 01")):
            task.values = {key: value}
            self.assertIsNone(partial_address_hint(task, *review_fields_with_occurrence(task)))
        task.values = {}
        candidate["fields"]["address"].pop("review_only")
        self.assertIsNone(partial_address_hint(task, *review_fields_with_occurrence(task)))
        candidate["fields"]["address"]["review_only"] = True
        task.recognized["case_number"] = {"value": "А99-123/2026", "confidence": 0.9}
        task.values = {"case_number": "А99-456/2026"}
        self.assertIsNone(partial_address_hint(task, *review_fields_with_occurrence(task)))
        task.values = {"case_number": "A99-123/2026"}
        self.assertEqual(partial_address_hint(task, *review_fields_with_occurrence(task)), hint)
        candidate["fields"]["address"]["source_page"] = 2
        self.assertEqual(partial_address_hint(task, *review_fields_with_occurrence(task)), {**hint, "page": None})
        task.recognized["case_number"]["warning"] = "Номер дела расходится между страницами или вариантами OCR"
        self.assertIsNone(partial_address_hint(task, *review_fields_with_occurrence(task)))
        for malformed in ("А99-123/2026", {"value": 123}):
            task.recognized["case_number"] = malformed
            self.assertIsNone(partial_address_hint(task, *review_fields_with_occurrence(task)))

    def test_selected_identity_evidence_blocks_a_different_address_and_card_without_form_input(self):
        inn = "990000000041"
        case = "А99-123/2099"
        def occurrence(start, snils, address):
            item = self.person_suggestion(variant=0, start=start, inn=inn, snils=snils, address=address)
            item["fields"]["address"]["source_case_number"] = case
            return item

        first = occurrence(10, "112-233-445 95", "г. Макетный, дом 1")
        other = occurrence(100, "123-456-789 64", "г. Макетный, дом 2")
        def source(items):
            return SimpleNamespace(
                scenario="person_card", values={"case_number": case, "inn": inn},
                recognized={"case_number": {"value": case}, "_review_suggestions_v1": items},
            )

        task = source([first, other])
        self.assertNotIn("snils", {field.attr for field in review_fields(task)})
        self.assertEqual(office_fields.source_snils(task), "11223344595")
        office_fields.assert_bound_address_matches(task, {**task.values, "address": "г. Макетный, дом 1"})
        with self.assertRaises(office_fields.BoundAddressConflict):
            office_fields.assert_bound_address_matches(task, {**task.values, "address": "г. Макетный, дом 2"})
        debtor = SimpleNamespace(values={}, source_task=source([other]))
        self.assertTrue(assignments._conflicting_identity_evidence(task, debtor))
        task.values["first_name"] = "Другой"
        self.assertEqual(office_fields.source_snils(task), "")

    def test_partial_address_in_closed_person_biography_remains_visible_under_review(self) -> None:
        address = "123456, Учебная область, Учебно-Опытный район, с. Ясная Поляна"
        wrapped_address = address.replace("Ясная Поляна", "Ясная\nПоляна")
        source = (
            "Рассмотрев дело по заявлению\n"
            "Макетова Ивана Ивановича (01.01.1980 года рождения, место рождения: г. Учебный, "
            "ИНН 990000000041, СНИЛС 112-233-445 95, адрес регистрации: "
            + wrapped_address
            + ") о признании гражданина несостоятельным (банкротом) и введении процедуры "
              "реализации имущества должника, суд установил:\n"
        )
        card = parse([source])
        task = SimpleNamespace(
            scenario="person_card",
            recognized={**card_to_fields(card), "_review_suggestions_v1": card.review_suggestions},
            values={},
        )
        rows, occurrence = review_fields_with_occurrence(task)
        fields = {row.attr: row.value for row in rows}
        self.assertEqual(fields["inn"], "990000000041")
        self.assertEqual(fields["snils"], "112-233-445 95")
        self.assertFalse(fields["address"])
        self.assertFalse(fields["address_kind"])
        self.assertEqual(partial_address_hint(task, rows, occurrence), {"value": address, "page": None})
        field = occurrence[1]["fields"]["address"]
        self.assertEqual(source[field["source_start"]:field["source_end"]], wrapped_address)
        self.assertIsNotNone(automatic_preparation_reason(card))
        for altered in (
            source.replace(wrapped_address, wrapped_address + ", дом 5"),
            source.replace("ИНН 990000000041, СНИЛС 112-233-445 95, ", "").replace(
                ") о признании", "), ИНН 990004321007, СНИЛС 112-233-465 01, о признании",
            ),
            source.replace(") о признании", "), ИНН 990004321007, о признании"),
            source.replace("ИНН 990000000041", "ИНН 990000000041, ИНН 990014232035"),
            source.replace("ИНН 990000000041, СНИЛС 112-233-445 95", "исходящий технический номер 990014232035"),
            (
                "Арбитражный суд Учебной области\nРЕШЕНИЕ\nДело № А99-123/2026\n10.02.2026\n\f"
                "Арбитражный суд Учебной области\nРЕШЕНИЕ\nДело № А99-456/2026\n10.02.2026\n" + source
            ),
        ):
            with self.subTest(altered=altered):
                other = parse([altered])
                task.recognized = {**card_to_fields(other), "_review_suggestions_v1": other.review_suggestions}
                other_rows, other_occurrence = review_fields_with_occurrence(task)
                self.assertIsNone(partial_address_hint(task, other_rows, other_occurrence))
                self.assertFalse(any(row.value for row in other_rows if row.attr in ("address", "address_kind")))

    def test_complete_labelled_address_from_closed_biography_is_bound_to_the_recognized_case(self) -> None:
        address = "123456, Северная Учебная Республика, г. Учебный, ул. Садовая, д. 17, кв. 8"
        source = (
            "Арбитражный суд Учебной области\nРЕШЕНИЕ\nДело № А99-123/2026\n10.02.2026\n"
            "Рассмотрев дело по заявлению\n"
            "Макетова Ивана Ивановича (01.01.1980 года рождения, место рождения: г. Учебный, "
            "ИНН 990000000041, СНИЛС 112-233-445 95, адрес регистрации: "
            + address
            + ") о признании гражданина несостоятельным (банкротом), суд установил:\n"
        )
        card = parse([source])
        task = SimpleNamespace(
            id=34,
            scenario="person_card",
            recognized={**card_to_fields(card), "_review_suggestions_v1": card.review_suggestions},
            status=TaskStatus.needs_review,
            values={},
        )
        rows = {row.attr: row for row in review_fields(task)}
        self.assertEqual(rows["address"].value, address)
        self.assertEqual(rows["address_kind"].value, "registration")
        self.assertEqual(source[rows["address"].source_start:rows["address"].source_end], address)
        self.assertTrue(rows["address"].warning)
        self.assertIsNotNone(automatic_preparation_reason(card))
        submission = {name: row.value for name, row in rows.items()}
        task.recognized["case_number"]["warning"] = "Сверьте номер дела"
        office_fields.assert_bound_address_matches(task, submission)
        for changed in (
            {"case_number": "А99-456/2026"},
            {"inn": "990014232035"},
            {"snils": "112-233-465 01"},
        ):
            with self.subTest(changed=changed):
                task.values = changed
                self.assertFalse(any(row.value for row in review_fields(task) if row.attr in ("address", "address_kind")))
                # Only a previously stored correction can override the source SNILS.
                prior = {"snils": changed["snils"]} if "snils" in changed else {}
                task.values = prior.copy()
                with patch.object(tasks, "lock_task_for_update"), self.assertRaisesRegex(ValueError, "Адрес из OCR"):
                    tasks.save_values(MagicMock(), task, {**submission, **changed}, 7)
                self.assertEqual(task.values, prior)
        task.values = {}
        with patch.object(tasks, "lock_task_for_update"), patch.object(tasks, "log"):
            tasks.save_values(MagicMock(), task, submission, 7)
        self.assertEqual(task.values["address"], address)
        task.values = {}
        with patch.object(tasks, "lock_task_for_update"), self.assertRaisesRegex(ValueError, "Адрес из OCR"):
            tasks.save_values(MagicMock(), task, {
                **submission, "case_number": "А99-456/2026", "address": address.replace(", ", ","),
            }, 7)
        for altered in (
            source.replace("адрес регистрации:", "адрес:"),
            source.replace("СНИЛС 112-233-445 95, ", ""),
            source.replace("ИНН 990000000041", "ИНН 990000000041, ИНН 990014232035"),
            source + "\fДело № А99-456/2026\n",
            source.replace("Дело № А99-123/2026", "В материалах дела А99-123/2026 находится обращение."),
            source.replace("Дело № А99-123/2026", "В приложении указывается дело № А99-123/2026."),
            source.replace("Дело № А99-123/2026", "Дело № А99-123/2026 направлено на архивное хранение."),
            source.replace("Рассмотрев дело", "Суд приводит содержание предыдущего решения:\n«\n\fРассмотрев дело") + "»\n",
            source.replace("Рассмотрев дело", "Арбитражный суд приводит текст предыдущего решения:\nРассмотрев дело"),
            source.replace("Рассмотрев дело", "Суд установил:\nРассмотрев дело"),
            source.replace("Рассмотрев дело", "Арбитражный суд установил:\nРассмотрев дело"),
            source.replace("ИНН 990000000041", "бывший супруг, ИНН 990000000041"),
            source + "РЕШИЛ:\nУтвердить финансовым управляющим Петрова Петра Петровича (ИНН 990000000041)\n",
        ):
            with self.subTest(altered=altered):
                other = parse([altered])
                task.recognized = {**card_to_fields(other), "_review_suggestions_v1": other.review_suggestions}
                task.values = {}
                self.assertFalse(any(row.value for row in review_fields(task) if row.attr in ("address", "address_kind")))

    def test_image_locations_survive_storage_and_unchanged_review_values(self) -> None:
        card = parse(["РЕШЕНИЕ. Дело № А41-61776/2026."])
        boxes = [{"page": 1, "x": 0.1, "y": 0.2, "width": 0.3, "height": 0.04}]
        card.case_number.source_boxes = boxes
        task = SimpleNamespace(scenario="person_card", recognized=card_to_fields(card),
                               values={"case_number": card.case_number.value})
        row = {item.attr: item for item in review_fields(task)}["case_number"]
        self.assertEqual(row.source_boxes, boxes)
        self.assertEqual(row.source_value, card.case_number.value)
        task.values["case_number"] = "А99-999/2099"
        changed = {item.attr: item for item in review_fields(task)}["case_number"]
        self.assertEqual(changed.source_boxes, [])

    def test_review_candidate_keeps_its_own_image_locations(self) -> None:
        boxes = [{"page": 1, "x": 0.1, "y": 0.2, "width": 0.3, "height": 0.04}]
        task = SimpleNamespace(scenario="person_card", values={}, recognized={
            "_review_suggestions_v1": [{
                "kind": "application_person", "copyable_fields": ["last_name"],
                "fields": {"last_name": {"value": "Макетов", "confidence": 0.6,
                    "source_variant": 0, "source_start": 20, "source_end": 27,
                    "source_boxes": boxes, "source_page": 1}},
            }],
        })
        row = {item.attr: item for item in review_fields(task)}["last_name"]
        self.assertEqual(row.source_boxes, boxes)
        self.assertEqual(row.source_value, "Макетов")
        self.assertEqual(row.evidence_status, "uncertain")

    def test_pdf_disposition_completes_matching_person_for_office_review(self) -> None:
        text = (
            "Арбитражный суд Учебной области\nРЕШЕНИЕ\nДело № А99-123/2099\n14 октября 2099 года\n"
            "Рассмотрев дело по заявлению Макетовой Анны Петровны (01.01.1980 года рождения, "
            "место рождения: г. Учебный) о признании гражданина несостоятельным (банкротом), "
            "суд установил:\n\fРЕШИЛ:\n"
            "Признать Макетову\nАнну\nПетровну (ИНН: 990000000041; СНИЛС: 11223344595; "
            "адрес регистрации: г. Учебный, ул. Тестовая, д. 7) несостоятельной (банкротом).\n"
            "Утвердить финансового управляющего Тестова Ивана Петровича (ИНН 990000000115)."
        )
        with patch("sro_robot.core.ocr.recognize", return_value=[text]):
            card = parse_file("synthetic-decision.pdf", appointment_caption=True)
        self.assertTrue(any(item["kind"] == "operative_person" for item in card.review_suggestions))
        self.assertIsNotNone(automatic_preparation_reason(card))
        task = SimpleNamespace(scenario="person_card", values={}, recognized={
            **card_to_fields(card), "_review_suggestions_v1": card.review_suggestions,
        })
        rows = review_fields(task)
        self.assertEqual(next(row.value for row in rows if row.attr == "inn"), "")
        proposal = disposition_review_requisites(task, rows)
        self.assertEqual(proposal["page"], 2)
        self.assertNotIn("snils", proposal["expected"])
        self.assertNotIn("address_kind", proposal["expected"])
        self.assertEqual(proposal["updates"], {
            "inn": "990000000041",
            "address": "г. Учебный, ул. Тестовая, д. 7",
        })
        approved = {**proposal["expected"], **proposal["updates"]}
        task.values = approved
        self.assertEqual(office_fields.source_snils(task), "11223344595")
        task.values = {**approved, "address": "г. Учебный, д. 9", "address_kind": "postal"}
        self.assertEqual(office_fields.source_snils(task), "11223344595")
        self.assertIsNone(disposition_review_requisites(task, review_fields(task)))
        for changed in ({"case_number": "А99-124/2099"}, {"first_name": "Ирина"}, {"inn": "990000000115"}):
            task.values = {**approved, **changed}
            self.assertEqual(office_fields.source_snils(task), "")
        for attr, value in (("case_number", "А99-124/2099"), ("first_name", "Ирина"), ("inn", "990000000115")):
            with self.subTest(attr=attr):
                task.values = {attr: value}
                self.assertIsNone(disposition_review_requisites(task, review_fields(task)))
        task.values = {"inn": ""}
        self.assertNotIn("inn", disposition_review_requisites(task, review_fields(task))["updates"])

        for filename, readings in (
            ("synthetic-photo.jpg", [text]),
            ("synthetic-conflict.pdf", [text, text.replace("11223344595", "11223346501")]),
        ):
            with self.subTest(filename=filename), patch("sro_robot.core.ocr.recognize", return_value=readings):
                rejected = parse_file(filename, appointment_caption=True)
                self.assertFalse(any(item["kind"] == "operative_person" for item in rejected.review_suggestions))

    def test_manager_report_keeps_the_debtors_enclosed_requisites_with_the_debtor(self) -> None:
        address = "123456, г. Учебный, ул. Макетная, д. 7, кв. 42"
        debtor = "Иванова Анна Петровна"
        declined = "Ивановой Анны Петровны"
        manager = "Макетова Ивана Петровича"
        inn, snils = "990000000041", "112-233-445 95"
        caption = "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\nДело № А99-123/2099\n"
        report = (
            f"ознакомившись с отчётом финансового управляющего {declined}\n"
            f"(дата рождения: 01.01.1980, место рождения: г. Учебный, "
            f"адрес регистрации (проживания): {address}, ИНН {inn}, СНИЛС {snils}) {manager}\n"
            "о результатах процедуры реализации имущества гражданина,\n"
        )
        finding = f"УСТАНОВИЛ:\nРешением суда {debtor} признана несостоятельной (банкротом)."
        source = caption + report + finding + "\f"
        card = parse([source])
        self.assertIsNotNone(automatic_preparation_reason(card))
        self.assertIsNone(card.inn.value)
        task = SimpleNamespace(
            scenario="person_card", values={},
            recognized={**card_to_fields(card), "_review_suggestions_v1": card.review_suggestions},
        )
        rows, occurrence = review_fields_with_occurrence(task)
        self.assertIsNotNone(occurrence)
        self.assertEqual(occurrence[1]["fields"]["fio"]["value"], declined)
        fields = {row.attr: row for row in rows}
        self.assertEqual(fields["last_name"].value, "Иванова")
        for key, value in (("inn", inn), ("snils", snils), ("address", address)):
            self.assertEqual(fields[key].value, value)
            self.assertEqual(fields[key].source_page, 1)
            self.assertEqual(source[fields[key].source_start:fields[key].source_end], value)
        self.assertEqual(fields["address_kind"].value, "")

        wrapped = parse([source.replace(f"управляющего {declined}", f"управляющего\n{declined}")])
        task.recognized = {**card_to_fields(wrapped), "_review_suggestions_v1": wrapped.review_suggestions}
        self.assertEqual(next(row.value for row in review_fields(task) if row.attr == "inn"), inn)

        for changed in (
            caption + report + finding.replace(debtor, "Петрова Анна Ивановна"),
            caption + report + finding.replace(f"{debtor} признана", f"«{debtor} признана") + "»",
            caption + report + finding + "\fДело № А99-124/2099",
            caption + report + "УСТАНОВИЛ:\nИзучены обстоятельства дела.",
        ):
            with self.subTest(changed=changed):
                result = parse([changed])
                self.assertFalse(any(
                    field.get("value") == inn
                    for suggestion in result.review_suggestions
                    for field in suggestion["fields"].values()
                ))

    def test_same_fio_split_blocks_copy_one_coherent_occurrence(self) -> None:
        first = self.person_suggestion(
            variant=0, start=10, confidence=0.8,
            inn="111111111111", snils="111-111-111 11",
            address="123456, город Первый, улица Первая, дом 1",
            address_kind="registration",
        )
        second = self.person_suggestion(
            variant=0, start=120, confidence=0.8,
            inn="222222222222", snils="222-222-222 22",
            address="654321, город Второй, улица Вторая, дом 2",
            address_kind="actual",
        )
        task = SimpleNamespace(
            scenario="person_card", values={},
            recognized={"_review_suggestions_v1": [first, second]},
        )

        fields = {row.attr: row for row in review_fields(task)}

        self.assertEqual(fields["inn"].value, "111111111111")
        self.assertNotIn("snils", fields)
        self.assertEqual(fields["address"].value, "123456, город Первый, улица Первая, дом 1")
        for attr in ("inn", "address", "address_kind"):
            self.assertEqual(fields[attr].source_variant, 0)
            self.assertEqual(fields[attr].source_start, 10)
            self.assertEqual(fields[attr].source_boxes[0]["x"], 0.01)
            self.assertEqual(fields[attr].evidence_status, "uncertain")

    def test_complementary_fields_from_same_fio_occurrences_are_not_combined(self) -> None:
        inn_occurrence = self.person_suggestion(variant=0, start=10, inn="111111111111")
        address_occurrence = self.person_suggestion(
            variant=0, start=120,
            address="123456, город Первый, улица Первая, дом 1",
            address_kind="registration",
        )
        task = SimpleNamespace(
            scenario="person_card", values={},
            recognized={"_review_suggestions_v1": [inn_occurrence, address_occurrence]},
        )

        fields = {row.attr: row for row in review_fields(task)}

        self.assertEqual(fields["inn"].value, "111111111111")
        self.assertEqual(fields["address"].value, "")
        self.assertEqual(fields["address_kind"].value, "")
        self.assertIsNone(fields["address"].source_variant)

    def test_distinct_name_group_keeps_existing_cross_variant_support_ranking(self) -> None:
        weaker = self.person_suggestion(variant=0, start=10, inn="111111111111")
        stronger_first = self.person_suggestion(
            variant=1, start=30, last_name="Петров", first_name="Пётр",
            middle_name="Иванович", inn="222222222222",
        )
        stronger_second = self.person_suggestion(
            variant=2, start=30, last_name="Петров", first_name="Пётр",
            middle_name="Иванович", inn="222222222222",
        )
        task = SimpleNamespace(
            scenario="person_card", values={},
            recognized={"_review_suggestions_v1": [weaker, stronger_first, stronger_second]},
        )

        fields = {row.attr: row for row in review_fields(task)}

        self.assertEqual(fields["last_name"].value, "Петров")
        self.assertEqual(fields["first_name"].value, "Пётр")
        self.assertEqual(fields["inn"].value, "222222222222")
        self.assertEqual(fields["inn"].source_variant, 1)

    def test_operator_inn_is_not_replaced_by_another_same_fio_occurrence(self) -> None:
        full_occurrence = self.person_suggestion(
            variant=0, start=10, confidence=0.9,
            inn="111111111111", address="город Первый", address_kind="actual",
            snils="111-111-111 11",
        )
        operator_match = self.person_suggestion(
            variant=1, start=200, confidence=0.5, inn="222222222222",
        )
        values = {
            "last_name": "Макетов", "first_name": "Иван", "middle_name": "Иванович",
            "inn": "222222222222",
        }
        task = SimpleNamespace(
            scenario="person_card", values=values,
            recognized={"_review_suggestions_v1": [full_occurrence, operator_match]},
        )

        fields = {row.attr: row for row in review_fields(task)}

        self.assertEqual(fields["inn"].value, "222222222222")
        self.assertIsNone(fields["inn"].source_variant)
        self.assertEqual(fields["inn"].source_boxes, [])

    def test_saved_operator_value_restores_source_only_when_occurrences_agree(self) -> None:
        first = self.person_suggestion(variant=0, start=10, inn="111111111111")
        second = self.person_suggestion(variant=1, start=120, inn="111111111111")
        values = {
            "last_name": "Макетов", "first_name": "Иван", "middle_name": "Иванович",
            "inn": "111111111111",
        }
        task = SimpleNamespace(
            scenario="person_card", values=values,
            recognized={"_review_suggestions_v1": [first, second]},
        )

        fields = {row.attr: row for row in review_fields(task)}

        self.assertEqual(fields["inn"].value, "111111111111")
        self.assertEqual(fields["inn"].source_variant, 0)
        self.assertEqual(fields["inn"].source_start, 10)
        self.assertEqual(fields["inn"].source_boxes[0]["x"], 0.01)
        self.assertEqual(fields["inn"].evidence_status, "recognized")

    def test_saved_operator_address_restores_matching_source_outside_selected_occurrence(self) -> None:
        selected_occurrence = self.person_suggestion(
            variant=0, start=10, inn="111111111111",
        )
        address_occurrence = self.person_suggestion(
            variant=1, start=120,
            address="123456, город Первый, улица Первая, дом 1",
            address_kind="registration",
        )
        address = "123456, город Первый, улица Первая, дом 1"
        values = {
            "last_name": "Макетов", "first_name": "Иван", "middle_name": "Иванович",
            "address": address,
        }
        task = SimpleNamespace(
            scenario="person_card", values=values,
            recognized={"_review_suggestions_v1": [selected_occurrence, address_occurrence]},
        )

        fields = {row.attr: row for row in review_fields(task)}

        self.assertEqual(fields["address"].value, address)
        self.assertEqual(fields["address"].source_variant, 1)
        self.assertEqual(fields["address"].source_start, 120)
        self.assertEqual(fields["address"].source_boxes[0]["x"], 0.12)
        self.assertEqual(fields["address"].evidence_status, "recognized")

    def test_saved_unchanged_candidate_values_keep_geometry_without_changing_operator_evidence(self) -> None:
        boxes = [{"page": 1, "x": 0.1, "y": 0.2, "width": 0.2, "height": 0.03}]
        values = {"last_name": "Макетов", "first_name": "Иван", "middle_name": "Иванович",
                  "inn": "123456789012", "snils": "123-456-789 00", "address": "город Примерск",
                  "address_kind": "registration"}
        fields = {attr: {"value": value, "confidence": 0.5, "source_variant": 1,
                         "source_start": 20, "source_end": 40, "source_boxes": boxes}
                  for attr, value in values.items()}
        task = SimpleNamespace(scenario="person_card", values=values.copy(), recognized={
            "_review_suggestions_v1": [{"kind": "application_person", "copyable_fields": list(fields),
                                        "fields": fields}]})
        for row in review_fields(task):
            if row.attr in values:
                with self.subTest(attr=row.attr):
                    self.assertEqual(row.value, values[row.attr])
                    self.assertEqual(row.source_boxes, boxes)
                    self.assertEqual(row.source_value, row.value)
                    self.assertEqual(row.confidence, 1.0)
                    self.assertEqual(row.evidence_status, "recognized")
                    self.assertEqual(row.warning, "")
        task.recognized["inn"] = {"value": values["inn"], "confidence": 0.9, "source": "debtor_role",
                                  "source_variant": 0, "source_start": 50, "source_end": 62}
        original_span = {row.attr: row for row in review_fields(task)}["inn"]
        self.assertEqual((original_span.source_variant, original_span.source_start, original_span.source_end),
                         (0, 50, 62), "an existing authoritative span must not be replaced by a suggestion")
        self.assertEqual(original_span.source_boxes, [])
        del task.recognized["inn"]
        task.values["inn"] = "999999999999"
        task.values["address"] = ""
        changed = {row.attr: row for row in review_fields(task)}
        self.assertEqual(changed["inn"].source_boxes, [])
        self.assertEqual(changed["address"].value, "")
        self.assertEqual(changed["address"].source_boxes, [])
        task.values["last_name"] = "Другой"
        self.assertTrue(all(not row.source_boxes for row in review_fields(task)),
                        "another identity cannot inherit the prior person's sources")

    def test_review_prefers_unique_apartment_extension_but_keeps_conflicts_uncertain(self) -> None:
        base = "123456, г. Макетный, ул. Учебная, д. 7"
        for apartment_values, expected_variant in (([base + ", кв. 1"], 4),
                                                   ([base + ", кв. 1", base + ", кв. 2"], 0)):
            with self.subTest(apartments=len(apartment_values)):
                values = [base] * 4 + apartment_values
                suggestions = []
                for variant, value in enumerate(values):
                    fields = {attr: {"value": part, "confidence": 0.7, "source_variant": variant}
                              for attr, part in (("last_name", "Макетов"), ("first_name", "Иван"), ("middle_name", "Иванович"))}
                    fields["address"] = {"value": value, "confidence": 0.8 if variant < 4 else 0.4,
                                         "source_variant": variant, "source_start": 10, "source_end": 50,
                                         "source_boxes": [{"page": 1, "x": variant / 10, "y": 0.2, "width": 0.1, "height": 0.02}]}
                    suggestions.append({"kind": "application_person", "copyable_fields": [*fields], "fields": fields})
                task = SimpleNamespace(scenario="person_card", values={},
                                       recognized={"_review_suggestions_v1": suggestions})
                row = {item.attr: item for item in review_fields(task)}["address"]
                self.assertEqual(row.value, values[expected_variant])
                self.assertEqual(row.source_variant, expected_variant)
                self.assertEqual(row.source_boxes[0]["x"], expected_variant / 10)
                self.assertLess(row.confidence, 0.7)
                self.assertEqual(row.evidence_status, "uncertain")

    def test_city_only_labeled_address_populates_review_with_its_exact_source(self) -> None:
        for city in ("город Примерск", "г. Нижний Макетный", "город Макет-на-Реке"):
            with self.subTest(city=city):
                text = ("Рассмотрев заявление Макетова Ивана Ивановича, "
                        f"адрес регистрации: {city}, место рождения: город Другой.")
                card = parse([text])
                recognized = card_to_fields(card)
                recognized["_review_suggestions_v1"] = card.review_suggestions
                task = SimpleNamespace(scenario="person_card", recognized=recognized, values={})
                fields = {row.attr: row for row in review_fields(task)}
                self.assertEqual(fields["address"].value, city)
                self.assertEqual(fields["address_kind"].value, "registration")
                self.assertEqual(fields["address"].evidence_status, "uncertain")
                self.assertEqual(text[fields["address"].source_start:fields["address"].source_end], city)
                self.assertIsNone(card.address.value)
                task.values["address"] = "Введённый сотрудником адрес"
                self.assertEqual({row.attr: row for row in review_fields(task)}["address"].value,
                                 "Введённый сотрудником адрес")

    def test_city_review_fallback_does_not_use_birthplace_or_unbounded_prose(self) -> None:
        for suffix in ("место рождения: город Примерск.",
                       "адрес регистрации: город Примерск рассматривает заявление."):
            with self.subTest(suffix=suffix):
                card = parse(["Рассмотрев заявление Макетова Ивана Ивановича, " + suffix])
                recognized = card_to_fields(card)
                recognized["_review_suggestions_v1"] = card.review_suggestions
                task = SimpleNamespace(scenario="person_card", recognized=recognized, values={})
                self.assertEqual({row.attr: row for row in review_fields(task)}["address"].value, "")

    def test_person_name_and_inn_keep_role_bound_ocr_spans(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026.\n"
            "Заявитель: Петров Пётр Иванович, ИНН 500100001146\n"
            "Должник: Иванов Иван Иванович, ИНН 772881234508, СНИЛС 112-233-445 95\n\n"
            "Адрес регистрации: 123456, г. Макетный,\nулица Учебная, дом 7"
        )
        card = parse([text])
        task = SimpleNamespace(scenario="person_card", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        self.assertNotIn("snils", fields)
        for name in ("last_name", "first_name", "middle_name", "inn", "address"):
            with self.subTest(field=name):
                self.assertEqual(fields[name].source_variant, 0)
                self.assertLess(fields[name].source_start, fields[name].source_end)
                excerpt = " ".join(fields[name].source_excerpt.split())
                self.assertIn(fields[name].value, excerpt)
        for name in ("last_name", "first_name", "middle_name"):
            self.assertEqual(
                text[fields[name].source_start:fields[name].source_end],
                "Иванов Иван Иванович",
            )
        self.assertEqual(text[fields["inn"].source_start:fields["inn"].source_end], "772881234508")
        self.assertEqual(
            text[card.snils.source_start:card.snils.source_end],
            "112-233-445 95",
        )
        self.assertEqual(
            " ".join(text[fields["address"].source_start:fields["address"].source_end].split()),
            fields["address"].value,
        )

    def test_source_offsets_survive_multiple_bounded_personal_continuations(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 октября 2099 года. Дело № А99-12345/2099.\n"
            "Должник: Иванов Иван Иванович\n\n"
            "ИНН 772881234508, СНИЛС 112-233-445 95\n\n"
            "Адрес регистрации: 101000, г. Макетный,\nулица Учебная, дом 7"
        )
        card = parse([text])
        task = SimpleNamespace(scenario="person_card", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        self.assertEqual(text[fields["inn"].source_start:fields["inn"].source_end], "772881234508")
        self.assertEqual(
            text[card.snils.source_start:card.snils.source_end],
            "112-233-445 95",
        )
        address_source = text[fields["address"].source_start:fields["address"].source_end]
        self.assertEqual(" ".join(address_source.split()), fields["address"].value)
        self.assertTrue(fields["inn"].warning)
        self.assertTrue(card.snils.warning)
        self.assertTrue(fields["address"].warning)

    def test_entity_review_fields_expose_metadata_and_court_source_spans(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026.\n"
            "Арбитражный суд города Москвы.\n"
            "Должник: ООО «Учебная организация» ИНН 7700000016"
        )
        card = parse_entity([text])
        task = SimpleNamespace(scenario="entity_review", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        for name in ("doc_type", "doc_date", "case_number", "court"):
            with self.subTest(field=name):
                self.assertEqual(fields[name].source_variant, 0)
                self.assertLess(fields[name].source_start, fields[name].source_end)
                expected_text = "14 августа 2026" if name == "doc_date" else fields[name].value
                self.assertIn(expected_text.casefold(), fields[name].source_excerpt.casefold())

    def test_multipage_pdf_spans_identify_the_page_with_each_value(self) -> None:
        cover = "Письмо о направлении документов. Сопроводительный лист без реквизитов."
        act = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026.\n"
            "Арбитражный суд города Москвы.\n"
            "Должник: ООО «Учебная организация» ИНН 7700000016"
        )
        text = f"{cover}\f\n{act}"
        with patch("sro_robot.core.ocr.recognize", return_value=[text]):
            card = parse_file("synthetic-multipage.pdf")
        task = SimpleNamespace(scenario="entity_review", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        for name in ("doc_type", "doc_date", "case_number", "court", "legal_name", "inn"):
            with self.subTest(field=name):
                self.assertEqual(fields[name].source_page, 2)
                source = text[fields[name].source_start:fields[name].source_end]
                self.assertTrue(source)
                expected = "14 августа 2026" if name == "doc_date" else fields[name].value
                self.assertIn(expected.casefold(), source.casefold())

    def test_non_paginated_recognizer_variant_does_not_claim_a_page_number(self) -> None:
        card = parse(["РЕШЕНИЕ. Дело № А41-61776/2026."])
        task = SimpleNamespace(scenario="person_card", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        self.assertIsNone(fields["case_number"].source_page)

    def test_person_role_spans_keep_pdf_page_after_a_cover(self) -> None:
        text = (
            "Сопроводительное письмо о направлении приложений.\f\n"
            "Должник: Иванов Иван Иванович, ИНН 772881234508"
        )
        card = parse([text])
        task = SimpleNamespace(scenario="person_card", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        for name in ("last_name", "first_name", "middle_name", "inn"):
            with self.subTest(field=name):
                field = fields[name]
                self.assertEqual(field.source_page, 2)
                self.assertIn(field.value, text[field.source_start:field.source_end])

    def test_court_review_shows_variant_span_for_conflicting_captions(self) -> None:
        text = (
            "РЕШЕНИЕ\nАрбитражный суд г. Москвы\n"
            "Дело передано для рассмотрения в Арбитражный суд Московской области."
        )
        card = parse_entity([text])
        task = SimpleNamespace(scenario="entity_review", recognized=card_to_fields(card), values={})

        court = {item.attr: item for item in review_fields(task)}["court"]

        self.assertIn("расходится", court.warning)
        self.assertEqual(court.evidence_status, "uncertain")
        self.assertEqual(court.source_variant, 0)
        self.assertEqual(text[court.source_start:court.source_end], court.value)
        self.assertIn(court.value, court.source_excerpt)

    def test_entity_review_fields_show_ocr_variant_offsets_and_address_review_state(self) -> None:
        card = parse_entity([
            "Должник: ООО «Учебная организация»\nАдрес: 101000, вымышленный город, дом 1"
        ])
        task = SimpleNamespace(scenario="entity_review", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        self.assertEqual(fields["legal_name"].source_variant, 0)
        self.assertIn("ООО «Учебная организация»", fields["legal_name"].source_excerpt)
        self.assertEqual(fields["address"].evidence_status, "uncertain")
        self.assertEqual(fields["address_kind"].evidence_status, "missing")
        self.assertIn("явно не указан", fields["address_kind"].warning)

    def test_truncated_entity_name_warning_is_visible_in_review_fields(self) -> None:
        card = parse_entity(["Должник: ООО " + "А" * 520])
        task = SimpleNamespace(scenario="entity_review", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        self.assertEqual(len(fields["legal_name"].value), 512)
        self.assertIn("обрезано", fields["legal_name"].warning)
        self.assertEqual(fields["legal_name"].evidence_status, "uncertain")

    def test_missing_and_warning_fields_are_distinguished_for_staff(self) -> None:
        card = parse([
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026. "
            "Должник: Иванов Иван Иванович"
        ])
        task = SimpleNamespace(scenario="person_card", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        self.assertEqual(fields["inn"].evidence_status, "missing")
        self.assertEqual(fields["last_name"].evidence_status, "recognized")
        self.assertIn("ИНН", {item.title for item in fields.values()})

    def test_invalid_confidence_is_presented_as_uncertain(self) -> None:
        card = parse([
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026. "
            "Должник: Иванов Иван Иванович"
        ])
        card.doc_date.confidence = 1.2
        task = SimpleNamespace(scenario="person_card", recognized=card_to_fields(card), values={})

        fields = {item.attr: item for item in review_fields(task)}

        self.assertEqual(fields["doc_date"].evidence_status, "uncertain")
        self.assertTrue(fields["doc_date"].uncertain)

    def test_recovered_inn_stays_a_warning_only_suggestion(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026. "
            "Должник: Иванов Иван Иванович, ИНН 77288123450"
        )
        recovered = text.replace("77288123450", "772881234508")
        with (
            patch("sro_robot.core.ocr.recognize", return_value=[text, text, text]),
            patch("sro_robot.core.ocr.recover_role_bound_inn", return_value=[recovered]),
        ):
            card = parse_file("synthetic-scan.pdf")

        self.assertEqual(card.inn.value, "772881234508")
        self.assertEqual(card.inn.source, "role_partial")
        self.assertIsNotNone(card.inn.warning)
        self.assertNotEqual(automatic_preparation_reason(card), None)

    def test_pdf_retries_damaged_role_bound_inn_at_lower_dpi_without_auto_preparing(self) -> None:
        text = (
            "РЕШЕНИЕ 14 октября 2098 года. Дело № А98-740008/2098. "
            "Должник: Смирнова Наталья Владимировна, ИНН 7810000100850"
        )
        high_dpi = text.replace("7810000100850", "7810000010850")
        lower_dpi = text.replace("7810000100850", "781000010850")
        with (
            patch("sro_robot.core.ocr.recognize", return_value=[text, text, text]),
            patch(
                "sro_robot.core.ocr.recover_role_bound_inn",
                side_effect=[[high_dpi], [lower_dpi]],
            ) as recovery,
        ):
            card = parse_file("synthetic-scan.pdf")

        self.assertEqual(card.inn.value, "781000010850")
        self.assertEqual(card.inn.source, "role_partial")
        self.assertIsNotNone(card.inn.warning)
        self.assertNotEqual(automatic_preparation_reason(card), None)
        self.assertEqual([call.kwargs["dpi"] for call in recovery.call_args_list], [300, 200])

    def test_low_resolution_date_crosscheck_keeps_alternate_as_manual_review_evidence(self) -> None:
        high_resolution = (
            "ОПРЕДЕЛЕНИЕ 1 июля 2099 года. Дело № А99-900091/2099. "
            "Должник: Гранитберегова Анна Петровна, ИНН 990000009037"
        )
        low_resolution = high_resolution.replace("1 июля", "7 июля")

        def primary_reading(_path, *, budget, **_kwargs):
            budget.ocr_pages.add(1)
            return [high_resolution]

        with (
            patch("sro_robot.core.ocr.recognize", side_effect=primary_reading),
            patch(
                "sro_robot.core.ocr.recover_low_resolution_header",
                return_value=[low_resolution] * 4,
            ) as crosscheck,
            patch("sro_robot.core.ocr.recover_role_bound_inn") as inn_recovery,
        ):
            card = parse_file("synthetic-low-resolution.pdf")

        self.assertEqual(card.doc_date.value, "07.07.2099")
        self.assertEqual(card.doc_date.source, "ocr_scale_crosscheck")
        self.assertIsNotNone(card.doc_date.warning)
        self.assertEqual(card.doc_date.source_page, 1)
        self.assertIn("7 июля", card.doc_date.source_excerpt)
        self.assertIsNone(card.doc_date.source_variant)
        self.assertIsNone(card.doc_date.source_start)
        self.assertIsNone(card.doc_date.source_end)
        self.assertFalse(card.doc_date.source_boxes)
        self.assertEqual(card.fio_raw.value, "Гранитберегова Анна Петровна")
        self.assertEqual(card.inn.value, "990000009037")
        self.assertNotEqual(automatic_preparation_reason(card), None)
        crosscheck.assert_called_once()
        inn_recovery.assert_not_called()

    def test_date_crosscheck_is_skipped_if_pdf_header_used_embedded_text(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026. "
            "Должник: Иванов Иван Иванович, ИНН 772881234508"
        )
        for scanned_pages in (set(), {2}):
            def recognized(_path, *, budget, **_kwargs):
                budget.text_layer_pages.add(1)
                budget.ocr_pages.update(scanned_pages)
                return [text + "\f" if scanned_pages else text]

            with (
                self.subTest(scanned_pages=scanned_pages),
                patch("sro_robot.core.ocr.recognize", side_effect=recognized),
                patch("sro_robot.core.ocr.recover_low_resolution_header") as crosscheck,
            ):
                card = parse_file("synthetic-searchable.pdf")

                self.assertEqual(card.doc_date.value, "14.08.2026")
                crosscheck.assert_not_called()

    def test_inn_retry_is_not_run_when_document_has_no_inn_token(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026. "
            "Должник: Иванов Иван Иванович"
        )
        ambiguous_card = SimpleNamespace(
            fio_raw=Field("Иванов Иван Иванович", 0.75, "debtor_role:v1"),
            inn=Field(source="role_ambiguous", warning="Повреждённый реквизит"),
            doc_date=Field("14.08.2026", 0.8, "ocr"),
        )
        with (
            patch("sro_robot.core.ocr.recognize", return_value=[text, text, text]),
            patch("sro_robot.core.extract.parse", return_value=ambiguous_card),
            patch("sro_robot.core.ocr.recover_role_bound_inn", return_value=[]) as recovery,
            patch("sro_robot.core.ocr.recover_low_resolution_header", return_value=[]),
        ):
            card = parse_file("synthetic-scan.pdf")

        recovery.assert_not_called()
        self.assertIsNone(card.inn.value)


if __name__ == "__main__":
    unittest.main()
