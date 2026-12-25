from __future__ import annotations

import unittest
import html
from collections import namedtuple
from datetime import datetime
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from fastapi.responses import JSONResponse, PlainTextResponse
from hypothesis import given, settings, strategies as st
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, select
from sqlalchemy.orm import Bundle, Session
from starlette.requests import Request

from app.api import routes_assignments
from app.api import routes_tasks
from app.api.deps import current_user
from app.api.review_conflicts import person_preview_autostart, remember_person_preview
from app.db.base import get_session
from app.db.models import IntakeSource, TaskStatus
from app.services import assignments
from sro_robot.core.models import DebtorCard, Field
from sro_robot.core.entity_extract import EntityDebtorCard


class WorklistCursorTests(unittest.TestCase):
    def test_existing_cursor_remains_navigable_when_earlier_rows_leave_the_filter(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        metadata = MetaData()
        entries = Table("entries", metadata, Column("id", Integer, primary_key=True))
        metadata.create_all(engine)
        with Session(engine) as db:
            db.execute(entries.insert(), [{"id": row_id} for row_id in range(1, 121)])
            base = select(Bundle("entry", entries.c.id)).where(entries.c.id.not_in([85, 88, 91]))

            def page(cursor):
                request = Request({"type": "http", "query_string": cursor.encode()})
                return routes_assignments._worklist_page(request, db, base, entries.c, "/assignments", {})

            rows, _, _, _, previous, next_page = page("before=71")
            self.assertEqual([row.id for row in rows], list(range(70, 20, -1)))
            self.assertEqual(previous, "/assignments?after=70")
            self.assertEqual(next_page, "/assignments?before=21")
            rows, _, _, _, previous, next_page = page("before=21")
            self.assertEqual([row.id for row in rows], list(range(20, 0, -1)))
            self.assertEqual(previous, "/assignments?after=20")
            self.assertEqual(next_page, "")
            rows, _, _, _, previous, next_page = page("after=120")
            self.assertEqual(rows[0].id, 120)
            self.assertEqual(previous, "")
            self.assertTrue(next_page)


class AssignmentDraftServiceTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.task = SimpleNamespace(
            id=41,
            scenario="person_card",
            status=TaskStatus.approved,
            values={"case_number": "А40-123/2026"},
        )
        self.card = DebtorCard(
            last_name=Field(value="Иванов"),
            first_name=Field(value="Иван"),
            middle_name=Field(value="Иванович"),
            case_number=Field(value="А40-123/2026"),
            court=Field(value="Арбитражный суд города Москвы"),
        )

    def test_creates_internal_card_only_from_approved_person_task(self):
        self.db.scalar.side_effect = [self.task, None, None]
        with (
            patch.object(assignments.task_service, "approval_matches", return_value=True),
            patch.object(assignments, "card_of", return_value=self.card),
            patch("app.services.assignments.card_to_fields", return_value={"case_number": {"value": "А40-123/2026"}}),
            patch.object(assignments, "create_assignment_draft") as create_assignment,
        ):
            created = assignments.create_debtor_card_from_task(self.db, 41, 7)

        self.assertEqual(created.display_name, "Иванов Иван Иванович")
        self.assertIsNone(created.inn)
        self.assertEqual(created.source_task_id, 41)
        self.assertEqual(created.created_by_id, 7)
        self.db.add.assert_called_once_with(created)
        self.db.flush.assert_called_once()
        create_assignment.assert_not_called()

    def test_task_to_card_creation_excludes_person_snils(self):
        self.db.scalar.side_effect = [self.task, None]
        self.card.snils = Field(value="11223344596")
        with (
            patch.object(assignments.task_service, "approval_matches", return_value=True),
            patch.object(assignments, "card_of", return_value=self.card),
        ):
            created = assignments.create_debtor_card_from_task(self.db, 41, 7)
        self.assertNotIn("snils", created.values)
        self.assertEqual(self.card.snils.value, "11223344596")

    def test_confirming_a_prepared_card_reevaluates_the_applicant_prefill(self):
        self.card.doc_date = Field("20.11.2026")
        for applicant, displayed in (
            ("Иванов Иван Иванович", ""),
            ("Иванов Иван Петрович", "Иванов Иван Петрович"),
        ):
            with self.subTest(applicant=applicant):
                debtor = SimpleNamespace(
                    id=9, preparation_state="prepared", version=1, display_name="Иванов Иван Петрович",
                    values={"snils": {"value": "112-233-445 95"}},
                )
                draft = SimpleNamespace(debtor_card_id=9, version=1, case_number="А40-123/2026", values={
                    assignments._KAD_PREPARED: True,
                    "case_date": "20.11.2026",
                    "applicant": applicant if not displayed else "",
                    "_appointment_source_values": {"applicant": applicant},
                })
                self.db.scalar.side_effect = [self.task, debtor, draft]
                with (
                    patch.object(assignments.task_service, "approval_matches", return_value=True),
                    patch.object(assignments, "card_of", return_value=self.card),
                ):
                    self.assertIs(assignments.create_debtor_card_from_task(self.db, 41, 7), debtor)
                self.assertEqual(debtor.values["snils"]["value"], "112-233-445 95")
                self.assertEqual(draft.values["applicant"], displayed)
                self.assertEqual(draft.values["_appointment_source_values"]["applicant"], applicant)
                self.assertNotIn(assignments._KAD_PREPARED, draft.values)

    def test_corrected_debtor_does_not_inherit_the_original_participants_or_hearing(self):
        self.card.doc_date = Field("20.11.2026")
        debtor = SimpleNamespace(id=9, preparation_state="prepared", version=1,
                                 display_name="Петров Пётр Петрович", values={})
        draft = SimpleNamespace(debtor_card_id=9, version=1, case_number="А40-123/2026", values={
            assignments._KAD_PREPARED: True, "case_date": "20.11.2026",
            "applicant": "Заявитель", "next_hearing": "10.12.2026",
            "_appointment_source_values": {"debtor_name": debtor.display_name, "applicant": "Заявитель"},
        })
        self.db.scalar.side_effect = [self.task, debtor, draft]
        with (patch.object(assignments.task_service, "approval_matches", return_value=True),
              patch.object(assignments, "card_of", return_value=self.card)):
            assignments.create_debtor_card_from_task(self.db, 41, 7)
        for key in ("applicant", "next_hearing", "_appointment_source_values"):
            self.assertNotIn(key, draft.values)

    def test_refuses_unapproved_or_unverified_source(self):
        self.task.status = TaskStatus.needs_review
        self.db.scalar.side_effect = [self.task, None]
        with patch.object(assignments.task_service, "approval_matches", return_value=False):
            with self.assertRaises(assignments.DraftNotReady):
                assignments.create_debtor_card_from_task(self.db, 41, 7)
        self.db.add.assert_not_called()

    def test_existing_source_card_is_idempotent(self):
        from sro_robot.core.models import card_to_fields
        existing = SimpleNamespace(id=9, preparation_state="reviewed", values=card_to_fields(self.card))
        self.db.scalar.side_effect = [self.task, existing]
        with (patch.object(assignments.task_service, "approval_matches", return_value=True),
              patch.object(assignments, "card_of", return_value=self.card),
              patch.object(assignments, "create_assignment_draft") as create_assignment):
            self.assertIs(assignments.create_debtor_card_from_task(self.db, 41, 8), existing)
        self.db.add.assert_not_called()
        create_assignment.assert_not_called()

    def test_creates_reviewed_organization_card_from_approved_entity_task(self):
        self.task.scenario = "entity_review"
        self.db.scalar.side_effect = [self.task, None, None, None]
        card = EntityDebtorCard(
            entity_kind=Field("legal_entity", 1, "operator"),
            legal_name=Field("ООО Синтетика", 1, "operator"),
            inn=Field("7707083893", 1, "operator"),
            ogrn=Field("1027700132195", 0.65, "debtor_entity_role:v1"),
            case_number=Field("А40-123/2026", 0.8, "ocr"),
        )
        with (
            patch.object(assignments.task_service, "approval_matches", return_value=True),
            patch.object(assignments, "card_of", return_value=card),
            patch.object(assignments, "_lock_inn"),
            patch("app.services.assignments.card_to_fields", return_value={
                "legal_name": {"value": "ООО Синтетика"},
                "inn": {"value": "7707083893"},
                "ogrn": {"value": "1027700132195"},
                "case_number": {"value": "А40-123/2026"},
            }),
        ):
            created = assignments.create_debtor_card_from_task(self.db, 41, 7)

        self.assertEqual(created.entity_kind, "legal_entity")
        self.assertEqual(created.display_name, "ООО Синтетика")
        self.assertEqual(created.inn, "7707083893")
        self.assertEqual(created.ogrn, "1027700132195")
        self.assertEqual(created.source_task_id, 41)
        self.db.add.assert_called_once_with(created)

    def test_manual_organization_card_validates_and_normalizes_registry_ids(self):
        debtor = SimpleNamespace(
            id=29, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.side_effect = [debtor, None]
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values.update(
            legal_name="ООО Синтетика", inn="", ogrn="1 0277 0013 2195",
            kpp="770 001 001",
        )
        with patch.object(assignments, "_lock_inn"):
            updated = assignments.update_debtor_card(self.db, 29, 7, 1, values, confirm=True)
        self.assertEqual(updated.values["ogrn"]["value"], "1027700132195")
        self.assertEqual(updated.values["kpp"]["value"], "770001001")

    def test_manual_organization_rejects_duplicate_ogrn_even_without_matching_inn(self):
        debtor = SimpleNamespace(
            id=29, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.side_effect = [debtor, SimpleNamespace(id=40)]
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values.update(legal_name="ООО Синтетика", ogrn="1027700132195")

        with patch.object(assignments, "_lock_inn"):
            with self.assertRaises(assignments.DuplicateDraft):
                assignments.update_debtor_card(self.db, 29, 7, 1, values)

        query = self.db.scalar.call_args_list[1].args[0]
        self.assertIn("1027700132195", query.compile().params.values())
        self.assertEqual(debtor.version, 1)
        self.db.flush.assert_not_called()

    def test_card_display_name_limit_fails_before_database_write(self):
        debtor = SimpleNamespace(
            id=36, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.return_value = debtor
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values["legal_name"] = "А" * (assignments.MAX_DISPLAY_NAME_CHARACTERS + 1)

        with self.assertRaisesRegex(assignments.DraftNotReady, "512 символов"):
            assignments.update_debtor_card(self.db, debtor.id, 7, 1, values)

        self.assertEqual(debtor.display_name, "Новая карточка")
        self.assertEqual(debtor.version, 1)
        self.db.flush.assert_not_called()

    def test_card_case_number_limit_matches_assignment_storage_before_write(self):
        debtor = SimpleNamespace(
            id=38, entity_kind="person", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.return_value = debtor
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["person"]}
        values.update(last_name="Иванов", first_name="Иван",
                      case_number="А" * (assignments.MAX_CASE_NUMBER_CHARACTERS + 1))

        with self.assertRaisesRegex(assignments.DraftNotReady, "64 символа"):
            assignments.update_debtor_card(self.db, debtor.id, 7, 1, values)

        self.assertEqual(debtor.version, 1)
        self.db.flush.assert_not_called()

    def test_approved_entity_task_rejects_oversized_name_before_card_creation(self):
        self.task.scenario = "entity_review"
        self.db.scalar.side_effect = [self.task, None]
        card = EntityDebtorCard(
            entity_kind=Field("legal_entity", 1, "operator"),
            legal_name=Field("О" * (assignments.MAX_DISPLAY_NAME_CHARACTERS + 1), 1, "operator"),
            inn=Field("7707083893", 1, "operator"),
        )

        with (
            patch.object(assignments.task_service, "approval_matches", return_value=True),
            patch.object(assignments, "card_of", return_value=card),
        ):
            with self.assertRaisesRegex(assignments.DraftNotReady, "512 символов"):
                assignments.create_debtor_card_from_task(self.db, 41, 7)

        self.db.add.assert_not_called()
        self.db.flush.assert_not_called()

    def test_approved_entity_task_rejects_case_number_that_cannot_fit_assignment(self):
        self.task.scenario = "entity_review"
        self.db.scalar.side_effect = [self.task, None]
        card = EntityDebtorCard(
            entity_kind=Field("legal_entity", 1, "operator"),
            legal_name=Field("ООО Синтетика", 1, "operator"),
            case_number=Field("А" * (assignments.MAX_CASE_NUMBER_CHARACTERS + 1), 1, "operator"),
        )

        with (
            patch.object(assignments.task_service, "approval_matches", return_value=True),
            patch.object(assignments, "card_of", return_value=card),
        ):
            with self.assertRaisesRegex(assignments.DraftNotReady, "64 символа"):
                assignments.create_debtor_card_from_task(self.db, 41, 7)

        self.db.add.assert_not_called()
        self.db.flush.assert_not_called()

    def test_creating_assignment_refuses_legacy_overlong_card_case_number(self):
        debtor = SimpleNamespace(
            id=37, preparation_state="reviewed", values={
                "case_number": {"value": "А" * (assignments.MAX_CASE_NUMBER_CHARACTERS + 1), "source": "employee"},
            },
        )
        self.db.scalar.return_value = debtor

        with self.assertRaisesRegex(assignments.DraftNotReady, "64 символа"):
            assignments.create_assignment_draft(self.db, debtor.id, 7)

        self.db.add.assert_not_called()

    def test_address_type_is_saved_and_corrected_text_loses_stale_ocr_location(self):
        debtor = SimpleNamespace(
            id=31, entity_kind="legal_entity", version=1,
            values={
                "address": {"value": "101000, синтетический адрес", "source": "debtor_entity_role:v1",
                            "source_variant": 0, "source_start": 30, "source_end": 55,
                            "source_excerpt": "Адрес регистрации: 101000, синтетический адрес"},
                "address_kind": {"value": "registration", "source": "debtor_entity_role:v1"},
            },
            inn=None, display_name="ООО Учебное дело", preparation_state="draft",
        )
        self.db.scalar.side_effect = [debtor, None]
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values.update(legal_name="ООО Учебное дело", address="Исправленный синтетический адрес",
                      address_kind="actual")

        assignments.update_debtor_card(self.db, debtor.id, 7, 1, values, confirm=True)

        self.assertEqual(debtor.values["address"]["source"], "employee")
        self.assertNotIn("source_start", debtor.values["address"])
        self.assertEqual(debtor.values["address_kind"]["value"], "actual")

    def test_manual_organization_card_rejects_bad_ogrn_control_digit(self):
        debtor = SimpleNamespace(
            id=30, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.return_value = debtor
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values.update(legal_name="ООО Синтетика", ogrn="1027700132194")
        with self.assertRaisesRegex(assignments.DraftNotReady, "контрольную цифру"):
            assignments.update_debtor_card(self.db, 30, 7, 1, values, confirm=True)
        self.db.flush.assert_not_called()

    def test_manual_organization_card_rejects_checksum_valid_non_ogrn_type(self):
        debtor = SimpleNamespace(
            id=32, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.return_value = debtor
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values.update(legal_name="ООО Синтетика", ogrn="2027700132194")
        with self.assertRaisesRegex(assignments.DraftNotReady, "длину и контрольную цифру"):
            assignments.update_debtor_card(self.db, 32, 7, 1, values, confirm=True)
        self.db.flush.assert_not_called()

    def test_manual_registry_ids_reject_letters_instead_of_silently_dropping_them(self):
        debtor = SimpleNamespace(
            id=33, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.return_value = debtor
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values.update(legal_name="ООО Синтетика", ogrn="1027700132195X")
        with self.assertRaisesRegex(assignments.DraftNotReady, "формат ОГРН"):
            assignments.update_debtor_card(self.db, 33, 7, 1, values, confirm=True)
        self.db.flush.assert_not_called()

    def test_manual_person_inn_rejects_letter_instead_of_silently_dropping_it(self):
        debtor = SimpleNamespace(
            id=34, entity_kind="person", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.return_value = debtor
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["person"]}
        values.update(last_name="Иванов", first_name="Иван", inn="50010000114X6")
        with self.assertRaisesRegex(assignments.DraftNotReady, "только цифрами"):
            assignments.update_debtor_card(self.db, 34, 7, 1, values, confirm=True)
        self.db.flush.assert_not_called()

    def test_creates_separate_assignment_and_prefills_only_case_and_court(self):
        debtor = SimpleNamespace(
            id=9,
            preparation_state="reviewed",
            values={
                "case_number": {"value": "А40-123/2026", "confidence": 0.9},
                "court": {"value": "Арбитражный суд города Москвы", "confidence": 0.9},
                "inn": {"value": "synthetic"},
            },
        )
        self.db.scalar.return_value = debtor
        created = assignments.create_assignment_draft(self.db, 9, 7)

        self.assertEqual(created.debtor_card_id, 9)
        self.assertEqual(created.case_number, "А40-123/2026")
        self.assertEqual(created.values["arbitration_court"], "Арбитражный суд города Москвы")
        self.assertEqual(created.values["practitioner"], "")
        self.assertEqual(created.status, "draft")
        self.assertEqual(created.created_by_id, 7)
        self.db.add.assert_called_once_with(created)

    def test_unresolved_court_conflict_is_not_copied_to_assignment(self):
        debtor = SimpleNamespace(
            id=9,
            preparation_state="reviewed",
            values={
                "case_number": {"value": "А40-123/2026", "confidence": 0.9},
                "court": {
                    "value": "Арбитражный суд города Москвы",
                    "confidence": 0.9,
                    "warning": "Название суда расходится между страницами или вариантами OCR",
                },
            },
        )
        self.db.scalar.return_value = debtor

        created = assignments.create_assignment_draft(self.db, 9, 7)

        self.assertEqual(created.case_number, "А40-123/2026")
        self.assertEqual(created.values["arbitration_court"], "")

    def test_assignment_prefill_preview_matches_creation_reliability_gate(self):
        cases = (
            ({"value": "А40-1/2026", "source": "employee", "warning": None},
             {"value": "А40-1/2026", "state": "confirmed"}),
            ({"value": "А40-2/2026", "source": "ocr", "confidence": 0.69},
             {"value": "", "state": "review"}),
            ({"value": "Арбитражный суд города Москвы", "source": "ocr", "confidence": 0.9,
              "warning": "Название суда расходится между вариантами OCR"},
             {"value": "", "state": "review"}),
            ({}, {"value": "", "state": "missing"}),
            ({"value": "А40-3/2026", "source": "ocr", "confidence": 1.01},
             {"value": "", "state": "review"}),
            ({"value": "А40-4/2026", "source": "ocr", "confidence": float("inf")},
             {"value": "", "state": "review"}),
            ({"value": "А40-5/2026", "source": "ocr", "confidence": float("nan")},
             {"value": "", "state": "review"}),
        )
        for source, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(assignments.assignment_prefill_preview(source), expected)

    def test_source_task_assignment_is_idempotent(self):
        debtor = SimpleNamespace(
            id=9, source_task_id=41, preparation_state="reviewed",
            values={"case_number": {"value": "А40-123/2026", "confidence": 0.9}, "court": {"value": "Суд", "confidence": 0.9}},
        )
        task = SimpleNamespace(id=41, status=TaskStatus.approved, values={})
        existing = SimpleNamespace(id=18, debtor_card_id=9, source_task_id=41)
        self.db.scalar.side_effect = [task, debtor, None, task, debtor, existing]
        with patch.object(assignments.task_service, "approval_matches", return_value=True):
            first = assignments.create_assignment_draft(self.db, 9, 7, source_task_id=41)
            replay = assignments.create_assignment_draft(self.db, 9, 8, source_task_id=41)
        self.assertEqual(first.source_task_id, 41)
        self.assertIs(replay, existing)
        self.db.add.assert_called_once_with(first)

    def test_same_debtor_and_case_can_have_distinct_task_assignments(self):
        debtor = SimpleNamespace(
            id=9, source_task_id=41, preparation_state="reviewed",
            values={"case_number": {"value": "А40-123/2026", "confidence": 0.9}, "court": {"value": "Суд", "confidence": 0.9}},
        )
        self.db.scalar.side_effect = [
            SimpleNamespace(id=41, status=TaskStatus.approved, values={}), debtor, None,
            SimpleNamespace(id=42, status=TaskStatus.approved, values={}), debtor, None,
        ]
        with patch.object(assignments.task_service, "approval_matches", return_value=True):
            first = assignments.create_assignment_draft(self.db, 9, 7, source_task_id=41)
            debtor.source_task_id = 42
            second = assignments.create_assignment_draft(self.db, 9, 7, source_task_id=42)
        self.assertIsNot(first, second)
        self.assertEqual(first.case_number, second.case_number)
        self.assertEqual(first.debtor_card_id, second.debtor_card_id)
        self.assertEqual([first.source_task_id, second.source_task_id], [41, 42])
        self.assertEqual(self.db.add.call_count, 2)

    def test_existing_assignment_from_same_pdf_requires_a_unique_current_act(self):
        case = "А40-123/2026"
        values = {"case_number": case, "doc_date": "10.02.2026"}
        self.task.values = values
        self.task.intake_item = SimpleNamespace(source=IntakeSource.kad)
        self.task.document_id = 62
        prior = SimpleNamespace(status=TaskStatus.approved, values=values)
        draft = SimpleNamespace(case_number=case, values={"case_date": "10.02.2026"})
        rows = self.db.execute.return_value.all
        rows.return_value = [(draft, prior)]
        with patch.object(assignments.task_service, "approval_matches", return_value=True):
            self.assertIs(assignments.assignment_from_other_intake(self.db, self.task, 9), draft)
            draft.values = {"case_date": "11.02.2026"}
            with self.assertRaisesRegex(assignments.DraftConflict, "Сверьте прежнее назначение"):
                assignments.assignment_from_other_intake(self.db, self.task, 9)
            self.task.status = TaskStatus.needs_review
            with self.assertRaisesRegex(assignments.DraftConflict, "Подтвердите реквизиты"):
                assignments.assignment_from_other_intake(self.db, self.task, 9)
            rows.return_value = [(draft, prior), (draft, prior)]
            with self.assertRaisesRegex(assignments.DraftConflict, "несколько назначений"):
                assignments.assignment_from_other_intake(self.db, self.task, 9)

    def test_assignment_requires_an_employee_reviewed_debtor_card(self):
        self.db.scalar.return_value = SimpleNamespace(id=9, preparation_state="prepared", values={})
        with self.assertRaisesRegex(assignments.DraftNotReady, "проверьте и сохраните"):
            assignments.create_assignment_draft(self.db, 9, 7)
        self.db.add.assert_not_called()

    def test_manual_card_starts_as_unlinked_draft_without_a_source_task(self):
        card = assignments.create_manual_debtor_card(self.db, 17)
        self.assertEqual(card.preparation_state, "draft")
        self.assertIsNone(card.source_task_id)
        self.assertEqual(card.display_name, "Новая карточка")
        self.assertEqual(card.created_by_id, 17)
        self.db.add.assert_called_once_with(card)
        self.db.flush.assert_called_once()

    def test_optimistic_version_rejects_overwrite_by_parallel_editor(self):
        current = SimpleNamespace(id=5, version=3, values={}, case_number="A", status="draft")
        self.db.scalar.return_value = current
        with self.assertRaises(assignments.DraftConflict):
            assignments.update_assignment_draft(
                self.db, 5, 12, 2, "А40-123/2026", {}, "draft"
            )
        self.assertEqual(current.version, 3)
        self.db.flush.assert_not_called()

    def test_stale_replay_of_already_applied_assignment_edit_is_idempotent(self):
        saved_values = {name: "" for name, _label in assignments.ASSIGNMENT_FIELDS}
        saved_values["practitioner"] = "Иванов"
        current = SimpleNamespace(
            id=5,
            version=3,
            values=saved_values,
            case_number="А40-123/2026",
            status="awaiting_information",
        )
        self.db.scalar.return_value = current
        updated = assignments.update_assignment_draft(
            self.db,
            5,
            12,
            2,
            "А40-123/2026",
            saved_values,
            "awaiting_information",
        )
        self.assertIs(updated, current)
        self.assertEqual(current.version, 3)
        self.db.flush.assert_not_called()

    def test_stale_replay_of_existing_sole_proprietor_link_is_idempotent(self):
        debtor = SimpleNamespace(
            id=31,
            entity_kind="sole_proprietor",
            preparation_state="reviewed",
            version=3,
            values={"related_person_card_id": {"value": "42"}},
        )
        person = SimpleNamespace(id=42, entity_kind="person", preparation_state="reviewed")
        another_person = SimpleNamespace(id=43, entity_kind="person", preparation_state="reviewed")
        self.db.scalar.side_effect = [debtor, person, debtor, another_person]

        replay = assignments.set_sole_proprietor_person_link(self.db, 31, 12, 2, 42)

        self.assertIs(replay, debtor)
        self.assertEqual(debtor.version, 3)
        with self.assertRaises(assignments.DraftConflict):
            assignments.set_sole_proprietor_person_link(self.db, 31, 12, 2, 43)
        self.db.flush.assert_not_called()

    def test_incomplete_draft_can_be_saved_without_case_or_practitioner(self):
        current = SimpleNamespace(id=6, version=1, values={}, case_number="", status="draft")
        self.db.scalar.return_value = current
        updated = assignments.update_assignment_draft(self.db, 6, 13, 1, "", {}, "awaiting_information")
        self.assertIs(updated, current)
        self.assertEqual(updated.case_number, "")
        self.assertEqual(updated.values["practitioner"], "")
        self.assertEqual(updated.status, "awaiting_information")
        self.assertEqual(updated.updated_by_id, 13)
        self.assertEqual(updated.version, 2)
        self.db.flush.assert_called_once()

    def test_refusal_clears_saved_schedule_and_forged_practitioner(self):
        current = SimpleNamespace(
            id=6, debtor_card_id=19, version=2, case_number="А40-123/2026", status="draft",
            values={"next_hearing": "20.12.2026", "practitioner": "Old name",
                    "_appointment_source_values": {"hearing_date": "20.12.2026"}},
        )
        self.db.scalar.return_value = current
        payload = {"workflow_mode": "refusal", "comments": "Forged", "practitioner": "Forged",
                   "practitioner_reference": "forged", "next_hearing": "01.01.2027",
                   "practitioner_appointment_date": "31.02.2027",
                   "archive": "", "publication": "", "outgoing_number": "77"}
        result = assignments.update_assignment_draft(self.db, 6, 13, 2, current.case_number, payload, "draft")
        self.assertEqual(result.values["comments"], "Отказ")
        for name in ("practitioner", "practitioner_reference", "practitioner_appointment_date", "next_hearing"):
            self.assertEqual(result.values[name], "")
        for name in ("archive", "publication", "refusal"):
            self.assertEqual(result.values[name], "1")
        self.assertEqual(result.values["outgoing_debtor_card_id"], "19")
        self.assertEqual(result.values["_appointment_source_values"], {"hearing_date": "20.12.2026"})
        assignments.update_assignment_draft(self.db, 6, 13, 2, current.case_number, payload, "draft")
        self.assertEqual(result.version, 3)
        self.assertEqual(self.db.flush.call_count, 1)

    def test_normal_draft_uses_explicit_canonical_practitioner_reference(self):
        self.db.scalar.return_value = SimpleNamespace(id=6, version=1, values={}, case_number="", status="draft")
        with patch("app.services.assignment_catalog.resolve_practitioner", return_value={"id": "local-7", "name": "Synthetic practitioner"}):
            result = assignments.update_assignment_draft(
                self.db, 6, 13, 1, "", {"workflow_mode": "normal", "practitioner_reference": "local-7",
                                      "practitioner": "Forged display name",
                                      "practitioner_appointment_date": "2026-12-10", "case_date": "09.12.2026"}, "draft")
        self.assertEqual(result.values["practitioner"], "Synthetic practitioner")
        self.assertEqual(result.values["practitioner_reference"], "local-7")
        self.assertEqual(result.values["publication"], "1")
        self.assertEqual(result.values["refusal"], "")
        self.assertEqual(result.values["archive"], "")
        self.assertEqual(result.values["practitioner_appointment_date"], "10.12.2026")
        self.assertEqual(result.values["case_date"], "09.12.2026")

    def test_publication_opt_out_survives_mode_change_and_older_editor(self):
        draft = SimpleNamespace(id=6, version=1, values={}, case_number="", status="draft")
        self.db.scalar.return_value = draft
        for values in (dict(workflow_mode="normal", publication="0"), dict(workflow_mode="refusal")):
            assignments.update_assignment_draft(self.db, 6, 13, draft.version, "", values, "draft")
            self.assertEqual(draft.values["publication"], "0")
        with self.assertRaisesRegex(assignments.DraftNotReady, "публикации"):
            assignments.update_assignment_draft(self.db, 6, 13, draft.version, "",
                                                dict(workflow_mode="normal", publication="other"), "draft")

    def test_bad_appointment_date_does_not_change_draft(self):
        draft = SimpleNamespace(id=6, version=1, values={}, case_number="", status="draft")
        self.db.scalar.return_value = draft
        with self.assertRaisesRegex(assignments.DraftNotReady, "дату назначения АУ"):
            assignments.update_assignment_draft(
                self.db, 6, 13, 1, "", {"practitioner_appointment_date": "31.02.2026"}, "draft")
        self.assertEqual(draft.values, {})
        self.db.flush.assert_not_called()

    def test_saving_date_preserves_a_historical_practitioner_missing_from_the_roster(self):
        draft = SimpleNamespace(
            id=6, version=1, case_number="", status="draft",
            values={"workflow_mode": "normal", "practitioner_reference": "former", "practitioner": "Прежний АУ"},
        )
        self.db.scalar.return_value = draft
        values = {**draft.values, "practitioner_appointment_date": "10.12.2026", "practitioner": "Подменённое имя"}
        with (
            patch("app.services.assignment_catalog.resolve_practitioner", return_value=None),
            patch("app.services.assignments.lock_assignment_completion_source", return_value=None),
        ):
            assignments.update_assignment_draft(self.db, 6, 13, 1, "", values, "draft")
            with self.assertRaisesRegex(assignments.DraftNotReady, "действующего справочника"):
                assignments.update_assignment_draft(self.db, 6, 13, 2, "", values, "ready_for_review")
        self.assertEqual(draft.values["practitioner"], "Прежний АУ")
        self.assertEqual(draft.values["practitioner_appointment_date"], "10.12.2026")

    def test_legacy_practitioner_text_can_be_edited_without_creating_a_reference(self):
        draft = SimpleNamespace(id=6, version=1, values={"workflow_mode": "normal"}, case_number="", status="draft")
        self.db.scalar.return_value = draft
        with patch("app.services.assignment_catalog.resolve_practitioner") as lookup:
            result = assignments.update_assignment_draft(
                self.db, 6, 13, 1, "", {"practitioner": "Synthetic legacy name"}, "draft")
        lookup.assert_not_called()
        self.assertEqual(result.values["practitioner"], "Synthetic legacy name")
        self.assertEqual(result.values["practitioner_reference"], "")

    def test_unbound_assignment_cannot_record_outgoing_debtor_association(self):
        self.db.scalar.return_value = SimpleNamespace(id=6, version=1, debtor_card_id=None, values={}, case_number="", status="draft")
        with self.assertRaisesRegex(assignments.DraftNotReady, "карточкой должника"):
            assignments.update_assignment_draft(self.db, 6, 13, 1, "", {"workflow_mode": "normal", "outgoing_number": "7"}, "draft")
        self.db.flush.assert_not_called()

    def test_outgoing_number_requires_confirmation_for_the_specific_changed_act(self):
        case = "А40-123/2026"
        draft = SimpleNamespace(
            id=6, version=2, debtor_card_id=19, case_number=case, status="draft",
            values={"case_date": " 1.12.2026 ", "outgoing_number": 77, "outgoing_debtor_card_id": "19"},
        )
        self.db.scalar.return_value = draft
        values = {"case_date": "08.12.2026", "outgoing_number": "77"}
        earlier_confirmation = assignments.outgoing_reuse_confirmation(draft, case, values)
        later = {**values, "case_date": "9.12.2026"}
        with self.assertRaisesRegex(assignments.DraftNotReady, "связан с прежним актом"):
            assignments.update_assignment_draft(
                self.db, 6, 13, 2, case, later, "draft", outgoing_confirmation=earlier_confirmation,
            )
        with self.assertRaisesRegex(assignments.DraftNotReady, "Укажите дело и дату"):
            assignments.update_assignment_draft(self.db, 6, 13, 2, case, {**values, "case_date": ""}, "draft")
        with self.assertRaises(assignments.DraftConflict):
            assignments.update_assignment_draft(self.db, 6, 13, 1, case, later, "draft")
        self.db.flush.assert_not_called()
        self.assertEqual(draft.values["case_date"], " 1.12.2026 ")
        self.assertIsNone(assignments.outgoing_reuse_confirmation(
            draft, "A40-123/2026", {**later, "case_date": "2026-12-01"},
        ))
        draft.values["outgoing_number"] = "ИСХ 77"
        self.assertTrue(assignments.outgoing_reuse_confirmation(draft, case, {**later, "outgoing_number": "исх  77"}))
        draft.values["outgoing_number"] = "77"
        confirmation = assignments.outgoing_reuse_confirmation(draft, case, later)
        assignments.update_assignment_draft(
            self.db, 6, 13, 2, case, later, "draft", outgoing_confirmation=confirmation,
        )
        self.assertEqual((draft.values["case_date"], draft.values["outgoing_debtor_card_id"]), ("9.12.2026", "19"))
        self.assertNotIn("outgoing_confirmation", draft.values)
        assignments.update_assignment_draft(self.db, 6, 13, 2, case, later, "draft")
        self.db.flush.assert_called_once()

    def test_protocol_validation_allows_partial_but_rejects_invalid_values(self):
        for values in ({"protocol_item_number": "0"}, {"protocol_item_number": "1.2"}, {"protocol_date": "31.02.2026"}):
            with self.subTest(values=values):
                self.db.scalar.return_value = SimpleNamespace(id=6, version=1, values={}, case_number="", status="draft")
                with self.assertRaises(assignments.DraftNotReady):
                    assignments.update_assignment_draft(self.db, 6, 13, 1, "", {"workflow_mode": "normal", **values}, "draft")
        self.db.scalar.return_value = SimpleNamespace(id=6, version=1, values={}, case_number="", status="draft")
        result = assignments.update_assignment_draft(self.db, 6, 13, 1, "", {"workflow_mode": "normal", "protocol_number": "7"}, "draft")
        self.assertEqual(result.values["protocol_number"], "7")

    def test_source_hearing_draft_needs_case_date_and_explicit_reviewed_debtor(self):
        def field(value):
            return {"value": value, "source": "appointment:text", "source_variant": 0,
                    "source_start": 1, "source_end": 10}
        task = SimpleNamespace(id=41, status=TaskStatus.needs_review, case_number="А40-123/2026",
                               values={}, approved_by_id=None, updated_at="synthetic", recognized={
            assignments.APPOINTMENT_EVIDENCE_KEY: {"source": "appointment-ocr:v1", "fields": {
                "case_number": field("А40-123/2026"), "doc_date": field("20.11.2026"),
                "court": field("Арбитражный суд Республики Дагестан"),
                "hearing_date": field("20.12.2026"), "practitioner": field("Unselected name"),
                "debtor_name": {**field("Образцов Пётр Сергеевич"), "source": "appointment:self-filing"},
                "applicant": field("Образцова Петра Сергеевича"),
            }},
        })
        debtor = SimpleNamespace(id=9, preparation_state="reviewed", display_name="Образцов Пётр Сергеевич", values={})
        self.db.scalar.side_effect = [task, debtor, None]
        created = assignments.create_assignment_draft(
            self.db, 9, 7, source_task_id=41, source_review_token=assignments.task_service.review_token(task),
        )
        self.assertEqual(created.debtor_card_id, 9)
        self.assertEqual(created.case_number, "А40-123/2026")
        self.assertEqual(created.values["case_date"], "20.11.2026")
        self.assertEqual(created.values["next_hearing"], "20.12.2026")
        self.assertEqual(created.values["applicant"], "")
        self.assertNotIn("applicant", created.values["_appointment_source_values"])
        task.recognized[assignments.APPOINTMENT_EVIDENCE_KEY]["fields"]["applicant"].update(
            value="Образцов Пётр Сергеевич", source_start=20, source_end=50,
        )
        self.assertEqual(assignments.appointment_source_fields(task)["applicant"], "Образцов Пётр Сергеевич")
        for applicant, displayed in (
            ("Образцов Пётр Сергеевич", ""),
            ("Дубов Павел Иванович", "Дубов Павел Иванович"),
        ):
            with self.subTest(applicant=applicant):
                task.recognized[assignments.APPOINTMENT_EVIDENCE_KEY]["fields"]["applicant"]["value"] = applicant
                self.db.scalar.side_effect = [task, debtor, None]
                result = assignments.create_assignment_draft(
                    self.db, 9, 7, source_task_id=41, source_review_token=assignments.task_service.review_token(task),
                )
                self.assertEqual(result.values["applicant"], displayed)
                self.assertEqual(result.values["_appointment_source_values"]["applicant"], applicant)
        self.assertEqual(created.values["practitioner_reference"], "")
        self.assertEqual(created.values["practitioner"], "")
        self.assertEqual(created.values["workflow_region"], "dagestan")
        self.db.scalar.side_effect = [task, debtor, None]
        with self.assertRaisesRegex(assignments.DraftConflict, "Исходное задание изменилось"):
            assignments.create_assignment_draft(self.db, 9, 7, source_task_id=41,
                                                source_review_token="stale")
        task.case_number = "А40-999/2026"
        self.assertEqual(assignments.appointment_source_fields(task), {})
        task.case_number = "А40-123/2026"
        task.recognized[assignments.APPOINTMENT_EVIDENCE_KEY]["fields"]["doc_date"]["source_start"] = -1
        self.assertEqual(assignments.appointment_source_fields(task), {})

    def test_source_page_locations_require_current_evidence_matching_the_captured_value(self):
        def field(value, page):
            return {"value": value, "source": "appointment:text", "source_variant": 0,
                    "source_start": 1, "source_end": 10, "source_page": page}

        fields = {
            "case_number": field("А40-123/2026", True),
            "doc_date": field("20.11.2026", 1),
            "hearing_date": field("20.12.2026", 2),
            "applicant": field("Примеров Иван Иванович", 2),
        }
        task = SimpleNamespace(case_number="А40-123/2026", values={}, recognized={
            assignments.APPOINTMENT_EVIDENCE_KEY: {"source": "appointment-ocr:v1", "fields": fields},
        })
        captured = {name: field["value"] for name, field in fields.items()}
        captured["applicant"] = "Другой Иван Иванович"
        self.assertEqual(assignments.appointment_source_pages(task, captured), {"doc_date": 1, "hearing_date": 2})
        task.values["case_number"] = "А40-124/2026"
        self.assertEqual(assignments.appointment_source_pages(task, captured), {})

    def test_printing_plan_selects_mode_and_region_without_generating_documents(self):
        self.assertEqual([item["id"] for item in assignments.assignment_printing_plan({"workflow_region": "krasnodar"})],
                         ["extract", "cover_krasnodar", "eligibility"])
        self.assertEqual([item["id"] for item in assignments.assignment_printing_plan({"workflow_mode": "refusal", "workflow_region": "dagestan"})],
                         ["extract", "refusal_cover"])

    def test_assignment_creation_rejects_missing_action_key(self):
        with self.assertRaises(assignments.AssignmentRequestConflict):
            assignments.create_assignment_draft_once(self.db, 88, 7, "")
        self.db.execute.assert_not_called()


class AssignmentDraftRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(routes_assignments.router)
        self.app.mount("/static", StaticFiles(directory="app/web/static"), name="static")
        self.app.add_api_route("/", lambda: {}, name="tasks_page")
        self.app.add_api_route("/upload", lambda: {}, name="upload_documents")
        self.app.add_api_route("/debtors/intake", lambda: {}, name="debtor_intake_page")
        self.app.add_api_route("/intake-history", lambda: {}, name="intake_history_page")
        self.app.add_api_route("/logout", lambda: {}, name="logout")
        self.app.add_api_route("/tasks/{task_id}", lambda task_id: {}, name="task_page")
        self.app.add_api_route("/tasks/{task_id}/prepare-sro-form", lambda task_id: {}, methods=["POST"], name="task_prepare_sro_form")
        self.app.add_api_route("/tasks/{task_id}/document", lambda task_id: {}, name="task_document")
        self.app.add_api_route("/tasks/{task_id}/document/preview", lambda task_id: {}, name="task_document_preview")
        self.db = MagicMock()
        self.db.scalars.return_value.all.return_value = []
        self.db.scalar.return_value = 0
        self.app.dependency_overrides[current_user] = lambda: SimpleNamespace(
            id=7, login="synthetic", full_name="Synthetic employee"
        )
        self.app.dependency_overrides[get_session] = lambda: self.db
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()

    def test_sro_lookup_rejects_invalid_identity_and_disabled_modes_before_search(self):
        api = routes_assignments
        path = "/debtors/lookup-sro"
        query = dict(employee=7, entity_kind="person", inn="123456789047")
        with patch.object(api.person_submission, "enabled", return_value=True) as enabled:
            for change, status in ((dict(employee=8), 409), (dict(employee=True), 422),
                                   (dict(inn="123456789048"), 422), (dict(inn="1000000002"), 422),
                                   (dict(entity_kind="other"), 422), (dict(url="https://invalid"), 422)):
                self.assertEqual(self.client.post(path, json=dict(query, **change)).status_code, status)
            with patch.object(api.training, "active", return_value=True):
                self.assertEqual(self.client.post(path, json=query).status_code, 403)
            enabled.return_value = False
            self.assertEqual(self.client.post(path, json=query).status_code, 403)
            self.assertNotIn("data-sro-lookup", self.client.get("/debtors/new").text)
        self.db.scalar.assert_not_called()

    def test_sro_lookup_checks_same_session_and_local_card_before_and_after_read(self):
        api = routes_assignments
        docs = api.routes_assignment_documents
        query = dict(employee=7, entity_kind="person", inn="123456789047")
        current = MagicMock()
        with (patch.object(api.person_submission, "enabled", return_value=True),
              patch.object(docs, "_exclusive_sro") as lease,
              patch.object(docs, "AssignmentBindingClient") as browser):
            self.assertIn("data-sro-lookup", self.client.get("/debtors/new").text)
            lease.return_value.__enter__.return_value = (7, 8, b"{}", current)
            lookup = browser.return_value.__enter__.return_value.lookup_debtor
            lookup.return_value = {"values": {"inn": query["inn"]}, "url": "native"}
            def search(*ids):
                self.db.scalar.side_effect = ids
                return self.client.post("/debtors/lookup-sro", json=query)
            self.assertEqual(search(12).json(), {"existing": "/debtors/12"})
            lease.assert_not_called()
            self.assertEqual(search(None, 13).json(), {"existing": "/debtors/13"})
            lookup.assert_called_once_with(query["inn"], "person")
            current.assert_called_once()
            response = search(None, None)
            self.assertEqual(response.json(), lookup.return_value)
            self.assertEqual(response.headers["cache-control"], "no-store")
            current.side_effect = HTTPException(409, "session changed")
            self.assertEqual(search(None).status_code, 409)
            lookup.side_effect = api.BrowserError("private")
            response = search(None)
            self.assertEqual(response.status_code, 502)
            self.assertNotIn("private", response.text)
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()

    def test_staff_switch_rejects_stale_card_and_assignment_mutations(self):
        for path in ("/debtors/new", "/debtors/5", "/debtors/5/related-person",
                     "/debtors/5/assignments", "/tasks/41/debtors/5/assignments",
                     "/tasks/41/approve-internal-card", "/tasks/41/saved-person-assignment",
                     "/assignments/new", "/assignments/21", "/assignments/21/bind-debtor"):
            with self.subTest(path=path):
                response = self.client.post(path, data={"employee": "8", "action": "draft"})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("другой профиль", response.json()["detail"])
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()

        with patch.object(assignments, "create_manual_debtor_card_once", return_value=SimpleNamespace(id=5)) as create:
            response = self.client.post("/debtors/new", data={"employee": "7", "action": "draft"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(create.call_args.args[1], 7)

    def test_preview_link_starts_work_once_only_after_an_explicit_combined_save(self):
        task = SimpleNamespace(
            id=41, approved_by_id=7, status=TaskStatus.approved, browser_decision="",
            recognized={}, values={"case_number": "А99-1/2099"}, updated_at=datetime(2099, 1, 1),
        )
        request = Request({"type": "http", "query_string": b"chrome_preview=1", "session": {}})
        self.assertEqual(person_preview_autostart(request, task, 7), "")
        remember_person_preview(request, task, 7)
        self.assertEqual(person_preview_autostart(request, task, 7), "start")
        self.assertEqual(person_preview_autostart(request, task, 7), "")
        remember_person_preview(request, task, 7)
        task.values = {"case_number": "А99-2/2099"}
        self.assertEqual(person_preview_autostart(request, task, 7), "")
        task.browser_decision = "open_sro_form"
        self.assertEqual(person_preview_autostart(request, task, 7), "poll")

    def test_save_and_exit_returns_to_the_requested_destination_without_starting_more_work(self):
        task = self.db.get.return_value = SimpleNamespace(id=41, scenario="person_card")
        card = SimpleNamespace(id=5, preparation_state="reviewed")
        self.db.scalar.return_value = card
        with (
            patch.object(routes_assignments.tasks, "assert_review_token", side_effect=[None, ValueError(), None] * 2),
            patch.object(routes_assignments.tasks, "approved_review_replay_matches", return_value=True),
            patch.object(routes_assignments.tasks, "save_values") as save,
            patch.object(routes_assignments.tasks, "approve") as approve,
            patch.object(assignments, "create_debtor_card_from_task", side_effect=[card, assignments.DuplicateDraft()] * 2) as create,
            patch.object(assignments, "create_assignment_draft") as assignment,
            patch.object(routes_assignments, "remember_person_preview") as preview,
        ):
            for suffix in ("", "?return_to=card"):
                for case in ("saved", "replay", "duplicate"):
                    with self.subTest(case=case, suffix=suffix):
                        response = self.client.post(
                            f"/tasks/{task.id}/approve-internal-card{suffix}",
                            data={"review_token": "checked", "save_and_exit": "1"}, follow_redirects=False,
                        )
                        self.assertEqual(response.status_code, 303)
                        target = "/tasks/41?internal_card=duplicate" if case == "duplicate" else "/debtors/5?created=1"
                        self.assertEqual(response.headers["location"], target if suffix else "/debtors/intake")
        self.assertEqual(self.db.commit.call_count, 6)
        self.assertEqual(save.call_count, 4)
        self.assertEqual(approve.call_count, 4)
        self.assertEqual(create.call_count, 4)
        assignment.assert_not_called()
        preview.assert_not_called()

    def test_save_and_exit_rejects_mixed_actions_before_saving(self):
        self.db.get.return_value = SimpleNamespace(id=41, scenario="person_card")
        for action in ("open_sro_form", "prepare_assignment"):
            with self.subTest(action=action):
                response = self.client.post(
                    "/tasks/41/approve-internal-card", data={"save_and_exit": "1", action: "1"},
                )
                self.assertEqual(response.status_code, 409)
        self.db.commit.assert_not_called()

    def test_opening_from_review_commits_the_card_without_admitting_vendor_work(self):
        order = []
        task = self.db.get.return_value = SimpleNamespace(id=41, scenario="person_card", preview_mode="live_session")
        self.db.commit.side_effect = lambda: order.append("commit")
        with (
            patch.object(routes_assignments, "person_window_available", return_value=True),
            patch.object(routes_assignments.tasks, "assert_review_token"),
            patch.object(routes_assignments.tasks, "save_values"),
            patch.object(routes_assignments.tasks, "approve"),
            patch.object(assignments, "reviewed_debtor_match", return_value=None),
            patch.object(assignments, "admit_person_window") as admit,
            patch.object(assignments, "create_debtor_card_from_task", return_value=SimpleNamespace(id=5)),
            patch.object(assignments, "create_assignment_draft") as create_assignment,
            patch.object(routes_assignments.fields, "scenario_of", return_value=SimpleNamespace(
                fields=[],
            )),
            patch.object(routes_assignments, "enqueue_sro_form_preview", side_effect=lambda *a, **k: order.append("enqueue")) as enqueue,
        ):
            result = self.client.post("/tasks/41/approve-internal-card",
                                      data={"review_token": "checked", "open_sro_form": "1"}, follow_redirects=False)
        self.assertEqual(result.status_code, 303)
        self.assertEqual(result.headers["location"], "/tasks/41?chrome_preview=1")
        self.assertEqual(order, ["commit"])
        admit.assert_not_called()
        enqueue.assert_not_called()
        create_assignment.assert_not_called()

    def test_unknown_save_cannot_be_requeued_or_offer_an_assignment(self):
        self.db.get.return_value = SimpleNamespace(id=41, scenario="person_card", status=TaskStatus.awaiting_preview,
                                                    browser_decision="save_unknown", approved_by_id=7)
        with patch.object(routes_assignments.tasks, "lock_task_for_update"), patch.object(routes_assignments, "enqueue_sro_form_preview") as enqueue:
            self.assertEqual(self.client.post("/tasks/41/retry-person-window").status_code, 409)
            self.assertEqual(self.client.post("/tasks/41/saved-person-assignment").status_code, 409)
        enqueue.assert_not_called()

    def test_assignment_preview_uses_selected_debtor_in_applicant_workflow(self):
        debtor = SimpleNamespace(id=5)
        draft = SimpleNamespace(
            debtor_card=debtor, source_role="applicant",
            source_task=SimpleNamespace(id=41, scenario="person_card"),
            case_number="А99-1/2099",
        )
        self.db.get.return_value = draft
        with (
            patch.object(routes_assignments, "_existing_debtor_preview", return_value=JSONResponse({"ok": True})) as preview,
            patch("app.api.routes_tasks._person_preview_for_source") as task_preview,
        ):
            response = self.client.post("/assignments/6/sro-person-preview")
        self.assertEqual(response.status_code, 200)
        self.assertIs(preview.call_args.args[2], debtor)
        self.assertEqual(preview.call_args.kwargs["case_number"], draft.case_number)
        task_preview.assert_not_called()

    def test_court_lookup_uses_same_source_fallback_only_for_exact_case_and_act_date(self):
        self.db.get.return_value = SimpleNamespace(values={"_appointment_source_values": {
            "case_number": "А99-123/2026", "doc_date": "20.11.2026", "court": "Synthetic source court",
        }})
        with patch("app.services.assignment_catalog.resolve_court", return_value=None):
            response = self.client.get("/assignments/6/court-lookup", params={
                "case_number": "А99-123/2026", "case_date": "20.11.2026"})
            mismatch = self.client.get("/assignments/6/court-lookup", params={
                "case_number": "А99-124/2026", "case_date": "20.11.2026"})
        self.assertEqual(response.json(), {"name": "Synthetic source court", "region": "standard"})
        self.assertEqual(mismatch.json(), {"name": None, "region": None})
        self.assertEqual(response.headers["cache-control"], "private, no-store")

    def test_practitioner_search_returns_only_catalogue_options(self):
        self.db.get.return_value = SimpleNamespace(id=6)
        with patch("app.services.assignment_catalog.practitioner_options", return_value=[{"id": "local-7", "name": "Synthetic practitioner"}]) as search:
            response = self.client.get("/assignments/6/practitioner-options?q=Synthetic")
        self.assertEqual(response.json()["options"], [{"id": "local-7", "name": "Synthetic practitioner"}])
        search.assert_called_once_with("Synthetic")

    def test_practitioner_search_distinguishes_unavailable_catalogue_from_no_match(self):
        self.db.get.return_value = SimpleNamespace(id=6)
        for options, status in ((None, 503), ([], 200)):
            with self.subTest(status=status):
                with patch("app.services.assignment_catalog.practitioner_options", return_value=options):
                    response = self.client.get("/assignments/6/practitioner-options?q=Synthetic")
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json(), {"query": "Synthetic", "options": []})
                self.assertEqual(response.headers["cache-control"], "private, no-store")

    def test_source_creation_submission_passes_snapshot_and_explicit_debtor_only(self):
        self.db.get.return_value = SimpleNamespace(id=41)
        with patch.object(assignments, "create_assignment_draft", return_value=SimpleNamespace(id=21)) as create:
            response = self.client.post("/assignments/new", data={
                "debtor_id": "9", "source_task_id": "41", "source_review_token": "snapshot",
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        create.assert_called_once_with(self.db, 9, 7, source_task_id=41, source_review_token="snapshot", require_appointment_source=True)

    def test_rendered_source_choice_preserves_search_and_posts_explicit_reviewed_debtor(self):
        def field(value):
            return {"value": value, "source": "appointment:text", "source_variant": 0,
                    "source_start": 1, "source_end": 10}
        task = SimpleNamespace(
            id=41, status=TaskStatus.needs_review, case_number="А40-123/2026",
            values={}, approved_by_id=None, updated_at="synthetic",
            recognized={assignments.APPOINTMENT_EVIDENCE_KEY: {
                "source": "appointment-ocr:v1", "fields": {
                    "case_number": field("А40-123/2026"), "doc_date": field("20.11.2026"),
                    "hearing_date": field("20.12.2026"), "debtor_name": field("Unlinked source name"),
                },
            }},
        )
        debtor = SimpleNamespace(id=9, preparation_state="reviewed", display_name="Synthetic selected debtor",
                                 inn=None, values={})
        self.db.get.return_value = task
        self.db.scalar.return_value = 51
        self.db.scalars.return_value.all.return_value = [debtor]
        response = self.client.get("/assignments/new", params={"task_id": "41", "q": "Synthetic"})
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="task_id" value="41"', response.text)
        self.assertIn('name="q" value="Synthetic"', response.text)
        following = re.search(r'rel="next" href="([^"]+)"', response.text)
        self.assertIsNotNone(following)
        self.assertEqual(parse_qs(urlsplit(html.unescape(following[1])).query)["task_id"], ["41"])
        self.assertEqual(parse_qs(urlsplit(html.unescape(following[1])).query)["q"], ["Synthetic"])
        query = str(self.db.scalars.call_args.args[0].compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("preparation_state = 'reviewed'", query)
        self.assertIn("%Synthetic%", query)

        form = re.search(r'<form method="post" action="([^"]+)">(.*?)</form>', response.text, re.S)
        self.assertIsNotNone(form)
        submitted = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form[2]))
        self.assertEqual(submitted["source_task_id"], "41")
        self.assertEqual(submitted["source_review_token"], assignments.task_service.review_token(task))
        self.assertEqual(submitted["debtor_id"], "9")
        self.db.scalar.side_effect = [task, debtor, None]
        self.db.flush.side_effect = lambda: setattr(self.db.add.call_args.args[0], "id", 21)
        posted = self.client.post(html.unescape(form[1]), data=submitted, follow_redirects=False)
        self.assertEqual(posted.status_code, 303)
        self.assertEqual(posted.headers["location"], "/assignments/21?created=1")
        created = self.db.add.call_args.args[0]
        self.assertEqual(created.debtor_card_id, 9)
        self.assertEqual(created.source_task_id, 41)
        self.assertEqual(created.values["case_date"], "20.11.2026")
        self.assertEqual(created.values["next_hearing"], "20.12.2026")
        self.assertEqual(created.values["applicant"], "")
        self.assertEqual(created.created_by_id, 7)
        self.db.commit.assert_called_once()

    def test_exact_source_court_issuer_takes_precedence_over_docket_prefix(self):
        self.db.get.return_value = SimpleNamespace(values={"_appointment_source_values": {
            "case_number": "А40-123/2026", "doc_date": "20.11.2026", "court": "Synthetic appeal issuer",
        }})
        with patch("app.services.assignment_catalog.resolve_court", return_value="Synthetic docket court") as resolve:
            exact = self.client.get("/assignments/6/court-lookup", params={
                "case_number": "А40-123/2026", "case_date": "2026-11-20"})
            self.assertEqual(exact.json(), {"name": "Synthetic appeal issuer", "region": "standard"})
            resolve.assert_not_called()
            different_act = self.client.get("/assignments/6/court-lookup", params={
                "case_number": "А40-123/2026", "case_date": "21.11.2026"})
            self.assertEqual(different_act.json(), {"name": "Synthetic docket court", "region": "standard"})
            resolve.assert_called_once_with("А40-123/2026", "21.11.2026")

    def test_database_integer_cursors_reject_out_of_range_and_non_ascii_digits(self):
        self.assertEqual(routes_assignments._positive_int("2147483647"), 2_147_483_647)
        for value in ("0", "2147483648", "99999999999", "１２３", "-1"):
            with self.subTest(value=value):
                self.assertIsNone(routes_assignments._positive_int(value))

    @settings(max_examples=250, derandomize=True, deadline=None, database=None)
    @given(value=st.integers(min_value=-(10**100), max_value=10**100))
    def test_integer_cursor_parser_matches_the_full_database_id_domain(self, value: int):
        expected = value if 0 < value <= routes_assignments.MAX_DATABASE_ID else None
        self.assertEqual(routes_assignments._positive_int(str(value)), expected)

    def test_assignment_creation_key_is_random_hidden_form_data(self):
        card = SimpleNamespace(
            id=88, display_name="Synthetic Debtor", inn="990000000000",
            values={"case_number": {"value": "А99-1/2099"}, "court": {"value": "Синтетический суд"}},
        )
        self.db.scalars.return_value.all.return_value = [card]
        first = self.client.get("/assignments/new")
        second = self.client.get("/assignments/new")
        self.assertEqual(first.status_code, 200)
        first_keys = re.findall(r'name="request_key" value="([0-9a-f]{64})"', first.text)
        second_keys = re.findall(r'name="request_key" value="([0-9a-f]{64})"', second.text)
        self.assertEqual(len(first_keys), 1)
        self.assertEqual(len(second_keys), 1)
        self.assertNotEqual(first_keys[0], second_keys[0])
        self.assertNotIn(first_keys[0], str(first.url))
        self.assertIn('name="debtor_id" value="88"', first.text)

    def test_each_assignment_choice_form_has_its_own_idempotency_key(self):
        self.db.scalars.return_value.all.return_value = [
            SimpleNamespace(
                id=88, display_name="Synthetic Debtor A", inn="990000000000",
                values={"case_number": {"value": "А99-1/2099"}, "court": {"value": "Синтетический суд"}},
            ),
            SimpleNamespace(
                id=89, display_name="Synthetic Debtor B", inn="990000000001",
                values={"case_number": {"value": "А99-2/2099"}, "court": {"value": "Другой суд"}},
            ),
        ]
        response = self.client.get("/assignments/new")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            re.findall(r'name="debtor_id" value="(\d+)"', response.text), ["88", "89"],
        )
        keys = re.findall(r'name="request_key" value="([0-9a-f]{64})"', response.text)
        self.assertEqual(len(keys), 2)
        self.assertEqual(len(set(keys)), 2)

    def test_internal_cards_page_renders_for_authenticated_employee(self):
        response = self.client.get("/debtors")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Физические лица", response.text)
        self.assertIn("Создать карточку вручную", response.text)
        self.assertIn('data-inline-registry="persons"', response.text)

    def test_registry_starts_ocr_from_paste_drop_or_picker_without_leaving_the_list(self):
        from playwright.sync_api import expect, sync_playwright

        from app.services.upload_transport import request_key_sha256

        base = "http://127.0.0.1"
        url = base + "/debtors?registry=organizations"
        sent = []
        batch = "a" * 32

        def local_only(route):
            request = route.request
            path = request.url.removeprefix(base)
            if request.method == "POST":
                sent.append(path)
            if path == "/upload-batches":
                payload = request.post_data_json
                manifest.update(id=batch, file_count=1, files_per_chunk=2, files=payload["files"],
                                request_key_sha256=request_key_sha256(payload["request_key"]),
                                chunks=[{"index": 0, "accepted": False, "operation_id": None}])
                if method == "drop":
                    route.abort()
                else:
                    route.fulfill(json=manifest)
            elif path.startswith("/upload-batches?request_key="):
                route.fulfill(json={"batches": [manifest] if manifest else []})
            elif path == f"/upload-batches/{batch}/chunks/0":
                chunk_requests.append(route)
            elif path == f"/upload-batches/{batch}/recognition":
                route.fulfill(json=progress)
            elif path == f"/upload-batches/{'b' * 32}/recognition":
                route.fulfill(json=[{"filename": "other.png", "task_id": 9, "status": "needs_review"}])
            elif request.url == url or path.startswith("/static/"):
                response = self.client.get(request.url)
                route.fulfill(body=response.content, content_type=response.headers["content-type"])
            else:
                route.abort()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for method in ("paste", "drop", "picker", "dismiss"):
                with self.subTest(method=method):
                    sent.clear()
                    manifest = {}
                    chunk_requests = []
                    progress = [{"filename": "test.png", "task_id": None, "status": None}]
                    context = browser.new_context()
                    page = context.new_page()
                    page.route("**/*", local_only)
                    page.goto(url)
                    watching = context.new_page()
                    watching.route("**/*", local_only)
                    watching.goto(url)
                    page.evaluate("""() => {
                        const files = new DataTransfer();
                        files.items.add(new File(['test'], 'test.png', {type:'image/png'}));
                        window.paste = target => target.dispatchEvent(new ClipboardEvent('paste',
                            {bubbles:true, cancelable:true, clipboardData:files}));
                        window.drop = () => document.querySelector('#document-drop-zone')
                            .dispatchEvent(new DragEvent('drop', {bubbles:true, cancelable:true, dataTransfer:files}));
                    }""")
                    self.assertTrue(page.locator('input[type="search"]').evaluate("el => window.paste(el)"))
                    if method == "paste":
                        self.assertFalse(page.evaluate("window.paste(document.body)"))
                    elif method == "drop":
                        page.evaluate("window.drop()")
                    else:
                        page.locator("#document-files").set_input_files(
                            {"name": "test.png", "mimeType": "image/png", "buffer": b"test"})
                    expect(watching.get_by_role("button", name="Выбрать те же файлы и продолжить")).to_be_visible()
                    self.assertEqual(len(chunk_requests), 1)
                    if method == "dismiss":
                        watching.evaluate("""() => window.addEventListener('storage', event => {
                            if (event.key?.endsWith('-updated')) window.uploadFinished = true;
                        })""")
                        watching.get_by_role("button", name="Скрыть результаты загрузки").click()
                    progress[0].update(task_id=7, status="needs_review")
                    chunk_requests[0].fulfill(json={"batch_id": batch, "chunk_index": 0,
                                                    "operation_id": 1, "task_ids": [7]})
                    if method == "dismiss":
                        watching.wait_for_function("window.uploadFinished === true")
                        expect(page.locator("#document-upload-status")).to_be_empty()
                        expect(page.locator(".registry-results")).to_have_count(0)
                        expect(watching.locator(".registry-results")).to_have_count(0)
                        context.close()
                        continue
                    expect(watching.get_by_role("link", name="Проверить данные")).to_be_visible()
                    link = page.get_by_role("link", name="Проверить данные")
                    expect(link).to_have_attribute("href", "/tasks/7?registry=organizations")
                    self.assertEqual(page.url, url)
                    progress.extend({"filename": "test.png", "task_id": n, "status": "needs_review"}
                                    for n in (8, 10, 11))
                    progress[0].update(status="awaiting_preview", card_reviewed=True)
                    progress[2].update(status="approved", card_reviewed=True)
                    copied = page.context.new_page()
                    copied.route("**/*", local_only)
                    copied.goto(url)
                    expect(copied.locator(".registry-results li a")).to_have_count(2, timeout=1500)
                    self.assertEqual(copied.locator(".registry-results li a").evaluate_all(
                        "links => links.map(link => link.getAttribute('href'))"),
                        ["/tasks/8?registry=organizations", "/tasks/11?registry=organizations"])
                    expect(copied.get_by_role("link", name="История загрузок")).to_have_count(0)
                    expect(copied.get_by_role("link", name="Сверка", exact=True)).to_have_attribute(
                        "href", "/intake-history?source=kad")

                    if method == "paste":
                        progress.extend({"filename": f"more-{n}.png", "task_id": n, "status": "needs_review"}
                                        for n in range(12, 40))
                        progress[-1]["status"] = "failed"
                        copied.reload()
                        results = copied.locator(".registry-results")
                        expect(results.locator("li")).to_have_count(1)
                        expect(results).to_contain_text("К сверке: 29 · Требуют внимания: 1")
                        expect(results.get_by_role("link", name="Открыть результаты")).to_have_attribute(
                            "href", f"/upload-batches/{batch}/work")
                        for item in progress[4:]:
                            item["status"] = "rejected"
                        copied.reload()
                        expect(results.locator("li a")).to_have_count(2)
                        expect(results).not_to_contain_text("more-")

                    # Legacy IDs are imported when an old tab next loads this page.
                    slot = "sro-registry-uploads:7:organizations"
                    page.evaluate("key => sessionStorage.setItem(key, 'b'.repeat(32))", slot)
                    page.reload()
                    expect(page.get_by_text("other.png")).to_be_visible(timeout=1500)

                    progress[1].update(status="approved", card_reviewed=True)
                    progress[3].update(status="approved", card_reviewed=True)
                    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
                    expect(page.locator(".registry-results li")).to_have_count(1, timeout=1500)
                    expect(page.get_by_role("link", name="Проверить данные")).to_have_attribute(
                        "href", "/tasks/9?registry=organizations")
                    copied.reload()
                    expect(copied.locator(".registry-results li")).to_have_count(1, timeout=1500)
                    expect(copied.get_by_text("other.png")).to_be_visible()
                    expect(page.locator("#document-upload-status")).to_be_empty()
                    self.assertEqual(sent, ["/upload-batches", f"/upload-batches/{batch}/chunks/0"])
                    context.close()
            browser.close()

    def test_staff_pages_use_the_section_menu_for_general_navigation(self):
        for path in ("/debtors", "/debtors?registry=organizations", "/debtors/new",
                     "/debtors/new?entity_kind=legal_entity", "/assignments", "/assignments/new"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                header, main = response.text.split('<main id="main-content"', 1)
                self.assertEqual(header.count('href="/debtors/intake"'), 1)
                self.assertIn('aria-label="Поиск в КАД"', header)
                self.assertNotIn("Найти дело в КАД", main)
                self.assertNotIn("#kad-search", main)
                self.assertNotIn("← Назначения", main)
                self.assertNotIn("← Физические лица", main)
                self.assertNotIn("← Юридические лица, ИП", main)

    def test_registry_filters_card_types_and_retains_navigation(self):
        for registry, kinds in (("persons", ("person",)), ("organizations", ("legal_entity", "sole_proprietor"))):
            self.db.reset_mock()
            response = self.client.get("/debtors", params={"registry": registry, "q": "Synthetic"})
            self.assertEqual(response.status_code, 200)
            statements = [call.args[0] for call in self.db.scalars.call_args_list]
            sql = str(statements[-1].compile(compile_kwargs={"literal_binds": True}))
            self.assertIn("entity_kind IN", sql)
            for kind in kinds:
                self.assertIn("'" + kind + "'", sql)
            self.assertNotIn("#document-upload", response.text.split('<main id="main-content"')[1])
            self.assertIn(f'data-inline-registry="{registry}"', response.text)
            self.assertIn('data-recognition-only="true"', response.text)
            self.assertEqual(response.text.count('id="document-drop-zone"'), 1)
            self.assertIn('id="document-files" type="file" name="files" multiple', response.text)
            self.assertIn('upload-batch.js?v=', response.text)
            self.assertNotIn("mixed-batches.js", response.text)
            navigation = response.text.split('aria-label="Разделы"')[1].split('</nav>')[0]
            self.assertIn('href="/case-packages"', navigation)
            self.assertNotIn("Документы и распознавание", navigation)

    def test_manual_card_form_stays_focused_on_three_explicit_actions(self):
        response = self.client.get("/debtors/new")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("#document-upload", response.text.split('<main id="main-content"')[1])
        self.assertIn('<option value="" selected>Не установлен</option>', response.text)
        self.assertIn('value="draft"', response.text)
        self.assertIn('value="confirm"', response.text)
        self.assertIn('value="cancel"', response.text)

    def test_debtor_page_previews_supported_source_photos(self):
        card = SimpleNamespace(
            id=5, display_name="Synthetic Debtor", inn="", values={}, version=1,
            preparation_state="prepared", source_task_id=55,
            created_by=SimpleNamespace(full_name="Synthetic employee", login="synthetic"),
            updated_by=SimpleNamespace(full_name="Synthetic employee", login="synthetic"),
        )
        for filename, expected in (
            ("synthetic.jpg", "source-image"),
            ("synthetic.jpeg", "source-image"),
            ("synthetic.png", "source-image"),
            ("synthetic.pdf", 'id="debtor-source-preview"'),
            ("synthetic.gif", "Встроенный просмотр поддерживает PDF, JPEG и PNG"),
        ):
            with self.subTest(filename=filename):
                task = SimpleNamespace(
                    id=55, status=TaskStatus.needs_review, scenario="person_card",
                    recognized={}, values={}, approved_by_id=None, updated_at=datetime(2026, 11, 5),
                    browser_decision="", record_url="", dry_run=True,
                    document=SimpleNamespace(
                        filename=filename, stored_path=f"/private/{filename}",
                    ),
                )
                self.db.get.side_effect = [card, task]
                self.db.scalars.return_value.all.return_value = []
                self.db.scalar.return_value = None
                self.db.execute.return_value.all.return_value = []

                response = self.client.get("/debtors/5")

                self.assertEqual(response.status_code, 200)
                self.assertIn(expected, response.text)
                if expected == "source-image":
                    self.assertIn('src="http://testserver/tasks/55/document/preview"', response.text)
                    self.assertIn("staff-controls.js", response.text)

    def test_person_card_has_three_actions_and_source_preview_button(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        for status, reviewed, overrides, approval_matches, expected_label in (
            (TaskStatus.approved, "reviewed", {}, True, "Открыть заполненную форму СРОАрбитра"),
            (TaskStatus.approved, "reviewed", {"last_name": "Другой"}, True, "Открыть заполненную форму СРОАрбитра"),
            (TaskStatus.approved, "reviewed", {"inn": "123456789012"}, True, "Открыть заполненную форму СРОАрбитра"),
            (TaskStatus.approved, "reviewed", {"case_number": "А99-2/2099"}, True, "Открыть заполненную форму СРОАрбитра"),
            (TaskStatus.approved, "reviewed", {"last_name": " Макетов "}, True, "Открыть заполненную форму СРОАрбитра"),
            (TaskStatus.approved, "reviewed", {"address": "Другой адрес"}, True, "Открыть заполненную форму СРОАрбитра"),
            (TaskStatus.approved, "prepared", {}, True, "Открыть заполненную форму СРОАрбитра"),
            (TaskStatus.needs_review, "reviewed", {}, False, "Сверить с заданием"),
        ):
            with self.subTest(status=status, reviewed=reviewed, overrides=overrides, approval_matches=approval_matches):
                values = {"last_name": "Макетов", "first_name": "Иван", "case_number": "А99-1/2099", **overrides}
                card = SimpleNamespace(id=5, entity_kind="person", display_name="Synthetic debtor", inn="",
                                       values={name: {"value": value} for name, value in values.items()},
                                       version=1, preparation_state=reviewed, source_task_id=55,
                                       created_by=employee, updated_by=employee)
                task = SimpleNamespace(id=55, scenario="person_card", status=status, values={},
                                       recognized={"last_name": {"value": "Макетов"}, "first_name": {"value": "Иван"},
                                                   "middle_name": {"value": ""}, "inn": {"value": ""},
                                                   "case_number": {"value": "А99-1/2099"}},
                                       approved_by_id=7 if status == TaskStatus.approved else None,
                                       updated_at=datetime(2026, 11, 5), browser_decision="", record_url="", dry_run=True,
                                       document=SimpleNamespace(filename="synthetic.jpg", stored_path="/synthetic.jpg"))
                self.db.get.side_effect = [card, task]
                self.db.scalar.return_value = None
                self.db.execute.return_value.all.return_value = []
                with (
                    patch.object(routes_assignments.settings, "sro_local_person_window", True),
                    patch.object(routes_assignments.tasks, "approval_matches", return_value=approval_matches),
                ):
                    response = self.client.get("/debtors/5")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text.count('name="action" value="'), 3)
                for action in ("close", "assignment", "preview"):
                    self.assertIn(f'name="action" value="{action}"', response.text)
                self.assertIn(expected_label, response.text)
                self.assertNotIn('action="http://testserver/tasks/55/prepare-sro-form"', response.text)
                self.db.commit.assert_not_called()

    def test_combined_confirmation_retains_submitted_values_on_existing_card_conflict(self):
        task = SimpleNamespace(id=41, scenario="person_card")
        self.db.get.return_value = task
        with (patch.object(routes_assignments.tasks, "assert_review_token"),
              patch.object(routes_assignments.tasks, "save_values"),
              patch.object(routes_assignments.tasks, "approve"),
              patch.object(routes_assignments.tasks, "log_operator_action_not_applied"),
              patch.object(assignments, "create_debtor_card_from_task", side_effect=assignments.DraftConflict("Existing reviewed card differs")),
              patch.object(routes_assignments, "review_conflict_response", return_value=PlainTextResponse("conflict", status_code=409)) as conflict):
            response = self.client.post("/tasks/41/approve-internal-card", data={"review_token": "synthetic", "last_name": "Исправленный"})
        self.assertEqual(response.status_code, 409)
        self.db.rollback.assert_called_once()
        self.assertEqual(conflict.call_args.args[4]["last_name"], "Исправленный")
        self.assertIn("не изменена", conflict.call_args.kwargs["message"])

    def test_assignment_history_query_omits_personal_snapshot_payload(self):
        self.db.get.return_value = SimpleNamespace(
            id=5, debtor_card_id=9, source_task_id=None, case_number="А99-5/2099",
            status="draft", version=1, values={},
            debtor_card=SimpleNamespace(id=9, display_name="Synthetic debtor", source_task_id=None),
        )
        batch_rows = MagicMock()
        batch_rows.all.return_value = []
        history_rows = MagicMock()
        history_rows.all.return_value = [(
            3, "ready_for_review", datetime(2026, 10, 18, 12, 0),
            "Synthetic reviewer", "synthetic",
        )]
        self.db.execute.side_effect = [batch_rows, history_rows]
        self.db.scalar.return_value = 1

        response = self.client.get("/assignments/5")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Версия 3</a> · Готово к проверке", response.text)
        self.assertIn('target="_blank" rel="noopener"', response.text)
        self.assertIn("Synthetic reviewer", response.text)
        query = str(self.db.execute.call_args.args[0])
        self.assertIn("assignment_draft_revision.revision", query)
        self.assertIn("assignment_draft_revision.status", query)
        self.assertNotIn("assignment_draft_revision.snapshot", query)

    def test_assignment_revision_history_is_bounded_and_keyset_paginated(self):
        RevisionRow = namedtuple(
            "RevisionRow", ("revision", "status", "created_at", "full_name", "login")
        )
        employee = SimpleNamespace(full_name="Synthetic reviewer", login="synthetic")
        self.db.get.return_value = SimpleNamespace(
            id=5, debtor_card_id=9, source_task_id=None, case_number="А99-5/2099",
            status="draft", version=101, values={},
            debtor_card=SimpleNamespace(id=9, display_name="Synthetic debtor", source_task_id=None),
        )
        self.db.scalar.side_effect = [101]
        batch_rows = MagicMock()
        batch_rows.all.return_value = []
        history_rows = MagicMock()
        history_rows.all.return_value = [
            RevisionRow(revision, "draft", datetime.now(), employee.full_name, employee.login)
            for revision in range(101, 51, -1)
        ]
        self.db.execute.side_effect = [batch_rows, history_rows]

        first = self.client.get("/assignments/5")

        self.assertEqual(first.status_code, 200)
        self.assertIn("50 из 101 версий", first.text)
        self.assertIn("Версия 101", first.text)
        self.assertIn("Версия 52", first.text)
        self.assertNotIn("Версия 51", first.text)
        self.assertIn('href="/assignments/5?revision_before=52"', first.text)

        self.db.reset_mock()
        self.db.get.return_value = SimpleNamespace(
            id=5, debtor_card_id=9, source_task_id=None, case_number="А99-5/2099",
            status="draft", version=101, values={},
            debtor_card=SimpleNamespace(id=9, display_name="Synthetic debtor", source_task_id=None),
        )
        self.db.scalar.side_effect = [101, 50]
        batch_rows = MagicMock()
        batch_rows.all.return_value = []
        history_rows = MagicMock()
        history_rows.all.return_value = [
            RevisionRow(revision, "draft", datetime.now(), employee.full_name, employee.login)
            for revision in range(51, 1, -1)
        ]
        self.db.execute.side_effect = [batch_rows, history_rows]

        second = self.client.get("/assignments/5?revision_before=52")

        self.assertEqual(second.status_code, 200)
        self.assertIn("Страница 2 из 3", second.text)
        self.assertIn('href="/assignments/5?revision_after=51"', second.text)
        self.assertIn('href="/assignments/5?revision_before=2"', second.text)

    def test_debtor_history_query_selects_only_displayed_snapshot_metadata(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        self.db.get.return_value = SimpleNamespace(
            id=91, display_name="Synthetic company", inn="", source_task_id=None,
            preparation_state="reviewed", version=1, values={}, entity_kind="legal_entity",
            created_by=employee, updated_by=employee,
        )
        self.db.execute.return_value.all.return_value = [(
            4, datetime(2026, 10, 18, 12, 0), "prepared", None,
            "Synthetic reviewer", "synthetic",
        )]
        self.db.scalars.return_value.all.return_value = []

        response = self.client.get("/debtors/91")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Версия 4", response.text)
        self.assertIn("автоматическая подготовка", response.text)
        self.assertIn("Synthetic reviewer", response.text)
        query = str(self.db.execute.call_args.args[0])
        self.assertIn("debtor_card_draft_revision.snapshot ->>", query)
        self.assertIn("AS preparation_state", query)
        self.assertNotIn("debtor_card_draft_revision.snapshot,", query)

    def test_debtor_card_shows_persisted_ocr_warning_next_to_its_field(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        warning = "Название суда расходится между страницами или вариантами OCR"
        self.db.get.return_value = SimpleNamespace(
            id=91, display_name="Synthetic debtor", inn="", source_task_id=None,
            preparation_state="reviewed", version=2,
            values={"court": {"value": "Арбитражный суд города Москвы", "warning": warning}},
            entity_kind="person", created_by=employee, updated_by=employee,
        )
        self.db.scalar.return_value = 0
        self.db.scalars.return_value.all.return_value = []
        self.db.execute.return_value.all.return_value = []

        response = self.client.get("/debtors/91")

        self.assertEqual(response.status_code, 200)
        self.assertIn(f'role="note">{warning}</small>', response.text)
        self.assertEqual(response.text.count(warning), 1)
        self.assertIn('id="debtor-edit-form"', response.text)
        self.assertIn("data-unsaved-guard", response.text)

    def test_ip_link_to_person_draft_is_not_presented_as_confirmed(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        ip_card = SimpleNamespace(
            id=91, display_name="ИП Синтетический", inn="", source_task_id=None,
            preparation_state="reviewed", version=2,
            values={"related_person_card_id": {"value": "92"}},
            entity_kind="sole_proprietor", created_by=employee, updated_by=employee,
        )
        person_draft = SimpleNamespace(
            id=92, display_name="Синтетический Иван Иванович", inn="123456789012",
            entity_kind="person", preparation_state="draft",
        )
        self.db.get.side_effect = [ip_card, person_draft]
        self.db.scalar.return_value = 0
        self.db.scalars.return_value.all.return_value = []
        self.db.execute.return_value.all.return_value = []

        response = self.client.get("/debtors/91")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Связанная карточка физлица", response.text)
        self.assertIn("сейчас не подтверждена", response.text)
        self.assertIn("№92", response.text)
        self.assertNotIn("Связано с:", response.text)

    def test_empty_assignment_fields_are_informational_not_validation_errors(self):
        self.db.get.return_value = SimpleNamespace(
            id=1, debtor_card_id=2, case_number="", status="draft", values={},
            source_task_id=None,
            debtor_card=SimpleNamespace(id=2, display_name="Synthetic Debtor", source_task_id=None),
            created_by=SimpleNamespace(full_name="Synthetic employee", login="synthetic"),
            updated_by=SimpleNamespace(full_name="Synthetic employee", login="synthetic"),
        )
        self.db.scalars.return_value.all.return_value = []

        response = self.client.get("/assignments/1")

        self.assertEqual(response.status_code, 200)
        self.assertIn('<details class="missing-field-list office-disclosure">', response.text)
        self.assertRegex(response.text, r"<summary>Незаполненные поля \([1-9][0-9]*\)</summary>")
        missing = response.text.split('class="missing-field-list', 1)[1].split('</details>', 1)[0]
        self.assertIn("Черновик можно сохранить без этих данных.", missing)
        self.assertIn("Арбитражный управляющий", missing)
        self.assertNotIn("Дата следующего заседания", missing)
        self.assertIn('name="finish" value="1">Завершить назначение', response.text)
        self.assertNotIn('class="field-warning"><strong>Не заполнено', response.text)

    def test_office_draft_opens_missing_required_fields_directly(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        values = {"_office_handoff": True, "case_date": "12.06.2099", "arbitration_court": "Учебный суд"}
        self.db.get.return_value = SimpleNamespace(
            id=1, debtor_card_id=2, case_number="А99-34/2099", status="awaiting_information", values=values,
            source_task_id=None, debtor_card=SimpleNamespace(id=2, display_name="Synthetic Debtor", source_task_id=None),
            created_by=employee, updated_by=employee,
        )
        self.db.scalars.return_value.all.return_value = []

        for mode in ("normal", "refusal"):
            with self.subTest(mode=mode):
                values["workflow_mode"] = mode
                response = self.client.get("/assignments/1")
                self.assertEqual(response.status_code, 200)
                self.assertIn("Осталось заполнить", response.text)
                self.assertRegex(response.text, r'/static/assignment-evidence\.js\?v=[0-9a-f]{16}"')
                for target in ("outgoing-number", "protocol-number", "protocol-item", "protocol-date"):
                    self.assertIn(f'href="#assignment-{target}"', response.text)
                    self.assertIn(f'id="assignment-{target}"', response.text)
                practitioner_visibility = ' hidden' if mode == "refusal" else ''
                self.assertIn(f'data-completion-field="practitioner_reference"{practitioner_visibility}><a href="#assignment-practitioner-query"', response.text)
                self.assertNotIn('href="#assignment-next-hearing"', response.text)
                self.assertIn('data-completion-field="case_date" hidden><a href="#assignment-case-date"', response.text)
                self.assertNotIn("Незаполненные поля (", response.text)
        values["_kad_prepared"] = True
        locked = self.client.get("/assignments/1")
        self.assertIn("подтвердите должника и дату акта", locked.text)
        self.assertNotIn("Осталось заполнить", locked.text)

    def test_cancelled_manual_card_does_not_create_database_row(self):
        response = self.client.post("/debtors/new", data={"action": "cancel"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/debtors?registry=persons")
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()

    def test_manual_draft_creation_is_internal_and_resumable(self):
        created = SimpleNamespace(id=42, version=1)
        with patch.object(assignments, "create_manual_debtor_card_once", return_value=created) as create:
            response = self.client.post("/debtors/new", data={
                "action": "draft", "first_name": "Иван", "request_key": "a" * 64,
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/debtors/42?saved=1")
        self.assertEqual(create.call_args.args[:3], (self.db, 7, "person"))
        self.assertFalse(create.call_args.args[4])
        self.assertEqual(create.call_args.args[5], "a" * 64)
        self.db.commit.assert_called_once()

    def test_new_manual_card_form_exposes_distinct_person_company_and_ip_fields(self):
        response = self.client.get("/debtors/new")
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.text, r'name="request_key" value="[0-9a-f]{64}"')
        self.assertIn('data-entity-kind-form', response.text)
        self.assertIn('data-unsaved-guard', response.text)
        for kind in assignments.ENTITY_CARD_FIELDS:
            self.assertIn(f'data-entity-kind-fields="{kind}"', response.text)
        self.assertIn('name="legal_name"', response.text)
        self.assertIn('name="legal_form"', response.text)
        self.assertIn('name="debtor_name"', response.text)
        self.assertIn('src="http://testserver/static/debtor-entity-kind.js"', response.text)

    def test_legal_entity_manual_draft_uses_organization_specific_fields(self):
        created = SimpleNamespace(id=44, version=1)
        form_values = {
            "action": "draft", "entity_kind": "legal_entity",
            "legal_name": "ООО Учебное дело", "legal_form": "ООО", "inn": "7707083893",
            "request_key": "b" * 64,
        }
        with patch.object(assignments, "create_manual_debtor_card_once", return_value=created) as create:
            response = self.client.post("/debtors/new", data=form_values, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/debtors/44?saved=1")
        create.assert_called_once()
        submitted = create.call_args.args[3]
        self.assertEqual(submitted["legal_name"], "ООО Учебное дело")
        self.assertEqual(submitted["legal_form"], "ООО")
        self.assertNotIn("snils", submitted)

    def test_incomplete_manual_confirmation_shows_error_without_saving_and_keeps_values(self):
        created = SimpleNamespace(id=43, version=1)
        with patch.object(assignments, "create_manual_debtor_card_once", side_effect=assignments.DraftNotReady("Фамилия и имя обязательны")):
            response = self.client.post("/debtors/new", data={
                "action": "confirm", "first_name": "Анна", "request_key": "c" * 64,
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 422)
        self.assertIn("Фамилия и имя обязательны", response.text)
        self.assertIn('data-unsaved-initially-dirty="true"', response.text)
        self.assertIn('name="first_name" maxlength="512" value="Анна"', response.text)
        self.assertIn('name="case_number" rows="2" maxlength="64"', response.text)
        self.assertIn('name="request_key" value="', response.text)
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_new_assignment_starts_with_reviewed_card_selection(self):
        self.db.scalars.return_value.all.return_value = [SimpleNamespace(
            id=9, display_name="Synthetic debtor", inn="123456789012", updated_at=None,
            values={"case_number": {"value": "А00-1/2026"}, "court": {"value": "Суд"}},
        )]
        response = self.client.get("/assignments/new")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Выберите карточку должника", response.text)
        self.assertIn("Импортировать данные и создать", response.text)
        self.assertIn("Арбитражный управляющий", response.text)
        self.assertIn("Арбитражный управляющий выбирается отдельно", response.text)
        self.assertIn("preparation_state", str(self.db.scalars.call_args.args[0]))

    def test_new_assignment_chooser_marks_unreliable_values_as_not_imported(self):
        self.db.scalars.return_value.all.return_value = [SimpleNamespace(
            id=9, display_name="Synthetic debtor", inn="123456789012", updated_at=None,
            values={
                "case_number": {"value": "А40-1/2026", "source": "employee"},
                "court": {
                    "value": "Wrong OCR court", "source": "ocr", "confidence": 0.95,
                    "warning": "Название суда расходится между вариантами OCR",
                },
            },
        )]
        response = self.client.get("/assignments/new")

        self.assertEqual(response.status_code, 200)
        self.assertIn("А40-1/2026", response.text)
        self.assertIn("Не перенесётся: проверьте в карточке", response.text)
        self.assertNotIn("Wrong OCR court", response.text)

    def test_source_task_selection_lists_only_reviewed_debtor_cards(self):
        self.db.get.return_value = SimpleNamespace(id=41, status=TaskStatus.approved)
        with patch.object(routes_assignments.tasks, "approval_matches", return_value=True):
            response = self.client.get("/debtors?source_task_id=41")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Выберите проверенную карточку", response.text)
        self.assertNotIn("document-drop-zone", response.text)
        self.assertIn("preparation_state", str(self.db.scalars.call_args.args[0]))

    def test_out_of_range_source_task_id_is_not_sent_to_database(self):
        response = self.client.get("/debtors?source_task_id=2147483648")

        self.assertEqual(response.status_code, 200)
        self.db.get.assert_not_called()

    def test_out_of_range_path_ids_are_rejected_before_database_lookup(self):
        card_response = self.client.get("/debtors/2147483648")
        self.assertEqual(card_response.status_code, 422)
        self.db.get.assert_not_called()

        task_app = FastAPI()
        task_app.include_router(routes_tasks.router)
        task_db = MagicMock()
        task_app.dependency_overrides[current_user] = lambda: SimpleNamespace(
            id=7, login="synthetic", full_name="Synthetic employee"
        )
        task_app.dependency_overrides[get_session] = lambda: task_db
        with TestClient(task_app) as task_client:
            task_response = task_client.get("/tasks/2147483648")

        self.assertEqual(task_response.status_code, 422)
        task_db.get.assert_not_called()

    def test_out_of_range_selected_debtor_id_is_rejected_before_service_call(self):
        with patch.object(assignments, "create_assignment_draft_once") as create_assignment:
            response = self.client.post("/assignments/new", data={
                "debtor_id": "2147483648", "request_key": "a" * 64,
            })

        self.assertEqual(response.status_code, 422)
        create_assignment.assert_not_called()
        self.db.get.assert_not_called()

    def test_assignment_list_has_shared_search_and_status_filters(self):
        response = self.client.get("/assignments?status=awaiting_information&q=Иванов")
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="status"', response.text)
        self.assertIn('value="Иванов"', response.text)
        self.assertIn("Все", response.text)

    def test_assignment_list_search_includes_practitioner_and_outgoing_number(self):
        response = self.client.get("/assignments", params={"q": "Синтетический управляющий"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("управляющему", response.text)
        self.assertIn("исходящему номеру", response.text)
        compiled = self.db.scalar.call_args.args[0].compile()
        parameters = set(map(str, compiled.params.values()))
        self.assertIn("practitioner", parameters)
        self.assertIn("outgoing_number", parameters)
        self.assertIn("%Синтетический управляющий%", parameters)

    def test_exact_outgoing_search_matches_the_saved_number_instead_of_other_fields(self):
        outgoing = "А" * 120 + r"ТЕСТ%_\123"
        response = self.client.get("/assignments", params={"q": f"  {outgoing}  ", "exact_outgoing": "1"})

        self.assertEqual(response.status_code, 200)
        self.assertIn('name="exact_outgoing" value="1" checked', response.text)
        compiled = self.db.scalar.call_args.args[0].compile()
        self.assertIn("btrim", str(compiled).lower())
        self.assertNotIn("like", str(compiled).lower())
        self.assertEqual(set(compiled.params.values()), {"outgoing_number", outgoing})

        self.db.reset_mock()
        overlong = "А" * (assignments.MAX_FIELD_CHARACTERS + 1)
        response = self.client.get("/assignments", params={"q": overlong, "exact_outgoing": "1"})
        self.assertEqual(response.status_code, 422)
        self.db.scalar.assert_not_called()

    def test_worklist_search_treats_like_metacharacters_as_literal_text(self):
        query = r"A%_\B"
        expected = r"%A\%\_\\B%"
        self.assertEqual(routes_assignments._literal_contains_pattern(query), expected)

        response = self.client.get("/assignments", params={"q": query})

        self.assertEqual(response.status_code, 200)
        statement = self.db.scalar.call_args.args[0]
        compiled = statement.compile()
        self.assertIn("ESCAPE", str(compiled).upper())
        self.assertIn(expected, compiled.params.values())

    def test_company_registration_ids_are_searchable_across_card_and_assignment_worklists(self):
        self.db.scalars.return_value.all.return_value = []
        cases = (
            ("/debtors", "ОГРН/ОГРНИП"),
            ("/assignments/new", "ОГРН/ОГРНИП"),
            ("/assignments", "ОГРН/ОГРНИП"),
        )

        for path, label in cases:
            with self.subTest(path=path):
                self.db.reset_mock()
                response = self.client.get(path, params={"q": "1027700132195"})

                self.assertEqual(response.status_code, 200)
                self.assertIn(label, response.text)
                compiled = self.db.scalar.call_args.args[0].compile()
                parameters = set(map(str, compiled.params.values()))
                for field_name in ("ogrn", "ogrnip", "kpp"):
                    self.assertIn(field_name, parameters)
                self.assertIn("%1027700132195%", parameters)

    def test_sole_proprietor_person_search_treats_like_metacharacters_as_literal_text(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        card = SimpleNamespace(
            id=5, entity_kind="sole_proprietor", version=1, values={}, inn=None,
            display_name="Синтетический ИП", preparation_state="reviewed", source_task_id=None,
            created_by=employee, updated_by=employee,
        )
        self.db.get.return_value = card
        self.db.scalar.return_value = 0
        self.db.scalars.return_value.all.return_value = []
        self.db.execute.return_value.all.return_value = []
        query = r"Иван_%"
        expected = routes_assignments._literal_contains_pattern(query)

        response = self.client.post(
            "/debtors/5/related-person/search", data={"person_q": query},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("Подтверждённых карточек с таким поиском не найдено", response.text)
        statement = self.db.scalars.call_args_list[0].args[0]
        compiled = statement.compile()
        self.assertIn("ESCAPE", str(compiled).upper())
        self.assertIn(expected, compiled.params.values())

    def test_assignment_editor_explains_internal_only_and_unfilled_fields(self):
        self.db.get.return_value = SimpleNamespace(
            id=5, debtor_card_id=9, source_task_id=41, case_number="А40-123/2026",
            status="draft", version=1, values={},
            debtor_card=SimpleNamespace(id=9, display_name="Synthetic debtor", source_task_id=41),
        )
        self.db.scalars.return_value.all.return_value = []
        with patch.object(routes_assignments, "_assignment_source_documents", return_value=[]):
            response = self.client.get("/assignments/5")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Задание по акту №41", response.text)
        self.assertEqual(response.text.count('href="http://testserver/debtors/9"'), 1)
        self.assertNotIn("Задание по должнику №41", response.text)
        self.assertIn("Исходный документ недоступен", response.text)
        self.assertIn("Черновик в Office", response.text)
        self.assertNotIn('id="assignment-sro-record"', response.text)
        self.assertIn("Арбитражный управляющий", response.text)
        self.assertIn("Черновик можно сохранить без этих данных.", response.text)
        self.assertIn('id="assignment-edit-form"', response.text)
        self.assertIn("data-unsaved-guard", response.text)
        self.db.get.return_value.debtor_card.source_task_id = 42
        with patch.object(routes_assignments, "_assignment_source_documents", return_value=[]):
            separate_source = self.client.get("/assignments/5")
        self.assertEqual(separate_source.status_code, 200)
        self.assertIn('href="http://testserver/tasks/42">Задание по должнику №42', separate_source.text)

    def test_completed_assignment_can_open_the_external_list_without_creating_a_record(self):
        self.db.get.return_value = SimpleNamespace(
            id=5, debtor_card_id=9, source_task_id=None, source_role="debtor", case_number="А99-123/2026",
            status="ready_for_review", version=1, values={
                "workflow_mode": "normal", "practitioner": "Макетов А. Б.", "outgoing_number": "17/99",
                "practitioner_reference": "chosen", "outgoing_debtor_card_id": "9",
                "case_date": "01.01.2026", "arbitration_court": "Тестовый суд",
                "protocol_number": "12", "protocol_item_number": "3", "protocol_date": "03.01.2026",
                "practitioner_appointment_date": "04.01.2026", "next_hearing": "15.02.2026",
                "applicant": "Заявитель", "applicant_address": "Адрес заявителя в акте",
            },
            debtor_card=SimpleNamespace(display_name="Synthetic debtor", source_task_id=None, inn="0000000000",
                                        version=2, preparation_state="reviewed"),
        )
        expected = 'href="https://sroarbitr.sro-service.ru/register/assignment_list.aspx"'
        practitioner = {"id": "chosen", "name": "Макетов А. Б.", "registry_number": "99123"}
        with patch.object(routes_assignments.assignment_documents, "resolve_practitioner", return_value=practitioner):
            response = self.client.get("/assignments/5")
            self.assertEqual(response.status_code, 200)
            self.assertIn(expected, response.text)
            self.assertNotIn("/register/assignment_card.aspx", response.text)
            table = response.text.split('id="assignment-transfer"')[1].split('</section>')[0]
            self.assertIn("/assignments/5/documents/registry-check", table)
            for value in ("А99-123/2026", "Synthetic debtor", "Макетов А. Б.", "17/99",
                          "99123", "Адрес заявителя в акте", "04.01.2026", "15.02.2026"):
                self.assertIn(f'data-transfer-value>{value}</td>', table)
            self.db.get.return_value.values["workflow_mode"] = "refusal"
            refusal = self.client.get("/assignments/5").text.split('id="assignment-transfer"')[1].split('</section>')[0]
            self.assertIn("Отказ", refusal)
            for value in ("Макетов", "99123", "04.01.2026", "15.02.2026"):
                self.assertNotIn(value, refusal)
            with patch.object(routes_assignments.settings, "sro_recognition_only", True):
                blocked = self.client.get("/assignments/5").text
                self.assertNotIn(expected, blocked)
                self.assertNotIn('id="assignment-transfer"', blocked)
            self.db.get.return_value.values["workflow_mode"] = "normal"
            practitioner["name"] = "Другой управляющий"
            changed = self.client.get("/assignments/5").text
            self.assertIn(expected, changed)
            self.assertNotIn("assignment-registry-check", changed)
            self.assertNotIn("data-transfer-value", changed)
            self.db.get.return_value.values.pop("outgoing_debtor_card_id")
            legacy = self.client.get("/assignments/5").text
            self.assertIn(expected, legacy)
            self.assertIn("Сверьте исходящий номер", legacy)
            self.assertNotIn("assignment-registry-check", legacy)
            self.db.get.return_value.debtor_card.preparation_state = "draft"
            incomplete = self.client.get("/assignments/5").text
            self.assertNotIn(expected, incomplete)
            self.assertIn("Подтвердите связанную карточку должника", incomplete)
            self.assertIn('data-state="needs_review">Требует заполнения', incomplete)

    def test_assignment_list_and_editor_show_verified_receipts_and_withhold_uncertain_save(self):
        draft = SimpleNamespace(
            id=5, debtor_card_id=9, source_task_id=None, source_role="debtor", case_number="А99-123/2099",
            status="ready_for_review", version=1, values={"workflow_mode": "refusal"},
            debtor_card=SimpleNamespace(id=9, version=2, source_task_id=None, display_name="Тестовый должник"),
            updated_at=datetime(2026, 10, 21, 10, 30), updated_by=SimpleNamespace(full_name="Оператор"),
        )
        self.db.get.return_value = draft
        prepared = SimpleNamespace(scope="a" * 64, docket=draft.case_number, groups={})
        address = "https://sroarbitr.sro-service.ru/register/assignment_card.aspx?id=11111111-1111-1111-1111-111111111111"
        with (patch.object(routes_assignments.assignment_documents, "registry_preparation", return_value=prepared),
              patch.object(routes_assignments.assignment_submission, "assignment_receipts") as receipts):
            for state, label in (("saved", "Сохранено в СРО"), ("existing", "Уже есть в СРО"),
                                 ("reconcile", "Требует сверки"), ("prepared", "Бланк создан, сохранение не отправлено")):
                with self.subTest(state=state):
                    verified = state in ("saved", "existing")
                    receipts.return_value = {draft.id: {"state": state, "url": address if verified else ""}}
                    with patch.object(routes_assignments, "_worklist_page", return_value=([draft], 1, 1, 1, "", "")):
                        listing = self.client.get("/assignments").text
                    editor = self.client.get("/assignments/5").text
                    self.assertIn(f">{label}</span>", listing)
                    self.assertIn(f">{label}</span>", editor)
                    self.assertEqual(address in editor, verified)
                    self.assertEqual(f'data-state="{state}" hidden' in editor, state != "prepared")
                    receipts.assert_called_with(self.db, [draft], user_id=7)

    def test_manual_assignment_does_not_use_debtor_card_source_as_evidence(self):
        self.db.get.return_value = SimpleNamespace(
            id=6, debtor_card_id=9, source_task_id=None, case_number="",
            status="draft", version=1, values={},
            debtor_card=SimpleNamespace(id=9, display_name="Synthetic debtor", source_task_id=41),
        )
        self.db.scalars.return_value.all.return_value = []
        response = self.client.get("/assignments/6")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Задание по должнику №41", response.text)
        self.assertIn("К назначению не привязан судебный акт", response.text)
        self.assertNotIn('id="assignment-source-select"', response.text)

    def test_debtor_card_assignment_history_is_bounded_and_keyset_paginated(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        card = SimpleNamespace(
            id=6, entity_kind="person", version=1, values={}, inn=None,
            display_name="Synthetic debtor", preparation_state="reviewed", source_task_id=None,
            created_by=employee, updated_by=employee,
        )
        self.db.get.return_value = card
        self.db.scalar.return_value = 101
        self.db.scalars.return_value.all.return_value = [
            SimpleNamespace(id=item_id, case_number=f"A99-{item_id}/2099", status="draft")
            for item_id in range(101, 51, -1)
        ]
        self.db.execute.return_value.all.return_value = []

        first = self.client.get("/debtors/6")

        self.assertEqual(first.status_code, 200)
        self.assertIn("50 из 101", first.text)
        self.assertIn('href="/debtors/6?before=52"', first.text)
        first_query = self.db.scalars.call_args.args[0]
        self.assertIn("LIMIT", str(first_query).upper())
        self.assertIn("debtor_card_id", str(first_query))

        self.db.reset_mock()
        self.db.get.return_value = card
        self.db.scalar.side_effect = [101, 50, 0]
        self.db.scalars.return_value.all.return_value = [
            SimpleNamespace(id=item_id, case_number=f"A99-{item_id}/2099", status="draft")
            for item_id in range(51, 1, -1)
        ]
        self.db.execute.return_value.all.return_value = []

        second = self.client.get("/debtors/6?before=52")

        self.assertEqual(second.status_code, 200)
        self.assertIn("Страница 2 из 3", second.text)
        self.assertIn('href="/debtors/6?after=51"', second.text)
        self.assertIn('href="/debtors/6?before=2"', second.text)

    def test_debtor_card_revision_history_is_bounded_and_keyset_paginated(self):
        RevisionRow = namedtuple(
            "RevisionRow", ("revision", "created_at", "preparation_state", "origin", "full_name", "login")
        )
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        card = SimpleNamespace(
            id=6, entity_kind="person", version=101, values={}, inn=None,
            display_name="Synthetic debtor", preparation_state="reviewed", source_task_id=None,
            created_by=employee, updated_by=employee,
        )
        self.db.get.return_value = card
        self.db.scalar.side_effect = [101, 101]
        self.db.scalars.return_value.all.return_value = [
            SimpleNamespace(id=item_id, case_number="", status="draft")
            for item_id in range(101, 51, -1)
        ]
        self.db.execute.return_value.all.return_value = [
            RevisionRow(
                revision, datetime.now(), "reviewed",
                "migration_baseline" if revision == 101 else None,
                employee.full_name, employee.login,
            )
            for revision in range(101, 51, -1)
        ]

        first = self.client.get("/debtors/6")

        self.assertEqual(first.status_code, 200)
        self.assertIn("50 из 101 версий", first.text)
        self.assertIn("Версия 101", first.text)
        self.assertIn("Версия 52", first.text)
        self.assertNotIn("Версия 51", first.text)
        self.assertIn("базовый снимок миграции · последний известный редактор: Synthetic employee", first.text)
        self.assertRegex(
            first.text,
            r'href="[^"]*/debtors/6/revisions/101" target="_blank" rel="noopener"',
        )
        self.assertIn('href="/debtors/6?revision_before=52"', first.text)

        self.db.reset_mock()
        self.db.get.return_value = card
        self.db.scalar.side_effect = [101, 101, 50]
        self.db.scalars.return_value.all.return_value = [
            SimpleNamespace(id=item_id, case_number="", status="draft")
            for item_id in range(51, 1, -1)
        ]
        self.db.execute.return_value.all.return_value = [
            RevisionRow(revision, datetime.now(), "reviewed", None, employee.full_name, employee.login)
            for revision in range(51, 1, -1)
        ]

        second = self.client.get("/debtors/6?revision_before=52")

        self.assertEqual(second.status_code, 200)
        self.assertIn("Страница 2 из 3", second.text)
        self.assertIn('href="/debtors/6?revision_after=51"', second.text)
        self.assertIn('href="/debtors/6?revision_before=2"', second.text)

    def test_debtor_card_revision_page_shows_exact_field_changes_without_writing(self):
        employee = SimpleNamespace(full_name="Synthetic <reviewer>", login="synthetic-reviewer")
        card = SimpleNamespace(id=6, entity_kind="person", display_name="Тестовая карточка")
        previous = SimpleNamespace(
            revision=4,
            snapshot={"values": {
                "address": {"value": "Старая <улица>"},
                "court": {"value": "Старый суд"},
                "related_person_card_id": {"value": "77", "secret": "must-not-render"},
            }},
        )
        selected = SimpleNamespace(
            revision=9,
            changed_by_id=7,
            created_at=datetime(2026, 10, 21, 10, 30),
            snapshot={"entity_kind": "person", "preparation_state": "reviewed", "values": {
                "address": {"value": ""},
                "court": {"value": "Новый & точный суд"},
                "first_name": {"value": "Иван"},
                "related_person_card_id": {"value": "88", "secret": "must-not-render"},
                "private_metadata": {"value": "must-not-render"},
            }},
        )
        self.db.get.side_effect = [card, employee]
        self.db.scalar.side_effect = [selected, previous]

        response = self.client.get("/debtors/6/revisions/9")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertIn("Сравнение с непосредственно предыдущей сохранённой версией 4", response.text)
        self.assertIn("Адрес", response.text)
        self.assertIn("Старая &lt;улица&gt;", response.text)
        self.assertIn("Новый &amp; точный суд", response.text)
        self.assertIn("пусто", response.text)
        self.assertIn("Иван", response.text)
        self.assertNotIn("related_person_card_id", response.text)
        self.assertNotIn("private_metadata", response.text)
        self.assertNotIn("must-not-render", response.text)
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()
        self.db.delete.assert_not_called()

    def test_first_debtor_card_revision_shows_initial_values_and_no_previous_snapshot(self):
        card = SimpleNamespace(id=6, entity_kind="person", display_name="Тестовая карточка")
        employee = SimpleNamespace(full_name="Синтетический сотрудник", login="synthetic")
        selected = SimpleNamespace(
            revision=1,
            changed_by_id=7,
            created_at=datetime(2026, 10, 21, 10, 30),
            snapshot={"entity_kind": "person", "preparation_state": "prepared", "values": {
                "last_name": {"value": "Сидорова"},
                "first_name": {"value": "Анна"},
            }},
        )
        self.db.get.side_effect = [card, employee]
        self.db.scalar.side_effect = [selected, None]

        response = self.client.get("/debtors/6/revisions/1")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Это начальный снимок карточки: предыдущей версии нет", response.text)
        self.assertIn("Сидорова", response.text)
        self.assertIn("Анна", response.text)
        self.assertIn("автоматическая подготовка", response.text)
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()

    def test_migration_baseline_is_not_presented_as_creation_or_employee_edit(self):
        card = SimpleNamespace(id=6, entity_kind="person", display_name="Текущая карточка")
        employee = SimpleNamespace(full_name="Последний известный редактор", login="legacy-editor")

        for revision_number in (1, 41):
            with self.subTest(revision=revision_number):
                self.db.reset_mock()
                selected = SimpleNamespace(
                    revision=revision_number,
                    changed_by_id=7,
                    created_at=datetime(2026, 10, 21, 10, 30),
                    snapshot={
                        "origin": "migration_baseline",
                        "entity_kind": "person",
                        "preparation_state": "reviewed",
                        "display_name": "Историческое имя",
                        "values": {"last_name": {"value": "Историческое"}},
                    },
                )
                self.db.get.side_effect = [card, employee]
                self.db.scalar.side_effect = [selected, None]

                response = self.client.get(f"/debtors/6/revisions/{revision_number}")

                self.assertEqual(response.status_code, 200)
                self.assertIn("Это первый доступный снимок после миграции", response.text)
                self.assertIn("Более ранняя история карточки неизвестна", response.text)
                self.assertIn("Время записи базового снимка", response.text)
                self.assertIn("последний известный редактор: Последний известный редактор", response.text)
                self.assertIn("Значение первого доступного снимка", response.text)
                self.assertNotIn("Значение при создании", response.text)
                self.assertNotIn("Последний известный редактор · проверка / исправление", response.text)
                self.db.add.assert_not_called()
                self.db.commit.assert_not_called()

    def test_debtor_card_revision_page_hides_revision_from_another_card(self):
        card = SimpleNamespace(id=6, entity_kind="person", display_name="Тестовая карточка")
        self.db.get.return_value = card
        self.db.scalar.return_value = None

        response = self.client.get("/debtors/6/revisions/9")

        self.assertEqual(response.status_code, 404)
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()

    def test_assignment_revision_page_shows_only_exact_allowlisted_changes_without_writing(self):
        employee = SimpleNamespace(full_name="Synthetic <reviewer>", login="synthetic-reviewer")
        card = SimpleNamespace(display_name="Synthetic debtor")
        draft = SimpleNamespace(id=5, debtor_card=card)
        previous = SimpleNamespace(
            revision=4,
            status="draft",
            snapshot={"case_number": "А40-старая/2026", "values": {
                "applicant": "Старый <заявитель>",
                "practitioner": "Старый управляющий",
                "unrecognized_private_key": "must-not-render",
            }},
        )
        selected = SimpleNamespace(
            revision=9,
            changed_by_id=7,
            status="ready_for_review",
            created_at=datetime(2026, 10, 21, 10, 30),
            snapshot={"case_number": "А40-новая/2026", "values": {
                "applicant": "Новый & точный заявитель",
                "practitioner": "",
                "protocols": "Протокол № 1\nПродолжение",
                "unrecognized_private_key": "secret value",
            }},
        )
        self.db.get.side_effect = [draft, employee]
        self.db.scalar.side_effect = [selected, previous]

        response = self.client.get("/assignments/5/revisions/9")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertIn("Сравнение с непосредственно предыдущей сохранённой версией 4", response.text)
        self.assertIn("Заявитель", response.text)
        self.assertIn("Старый &lt;заявитель&gt;", response.text)
        self.assertIn("Новый &amp; точный заявитель", response.text)
        self.assertIn("Арбитражный управляющий", response.text)
        self.assertIn("Протоколы", response.text)
        self.assertIn('class="revision-value"', response.text)
        self.assertRegex(self.client.get("/static/app.css").text, r"\.revision-value[^{]*\{[^}]*white-space: pre-wrap")
        self.assertIn("Протокол № 1\nПродолжение", response.text)
        self.assertIn("Готово к проверке", response.text)
        self.assertIn("пусто", response.text)
        self.assertNotIn("unrecognized_private_key", response.text)
        self.assertNotIn("secret value", response.text)
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()
        self.db.delete.assert_not_called()

    def test_first_assignment_revision_shows_initial_snapshot_and_no_previous_version(self):
        employee = SimpleNamespace(full_name="Синтетический сотрудник", login="synthetic")
        draft = SimpleNamespace(id=5, debtor_card=SimpleNamespace(display_name="Synthetic debtor"))
        selected = SimpleNamespace(
            revision=1,
            changed_by_id=7,
            status="draft",
            created_at=datetime(2026, 10, 21, 10, 30),
            snapshot={"case_number": "А99-5/2099", "values": {
                "applicant": "Синтетический заявитель",
            }},
        )
        self.db.get.side_effect = [draft, employee]
        self.db.scalar.side_effect = [selected, None]

        response = self.client.get("/assignments/5/revisions/1")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Это начальный снимок назначения: предыдущей версии нет", response.text)
        self.assertIn("Значение при создании", response.text)
        self.assertIn("А99-5/2099", response.text)
        self.assertIn("Синтетический заявитель", response.text)
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()

    def test_assignment_revision_page_hides_other_assignment_revision(self):
        self.db.get.return_value = SimpleNamespace(id=5)
        self.db.scalar.return_value = None

        response = self.client.get("/assignments/5/revisions/9")

        self.assertEqual(response.status_code, 404)
        self.db.add.assert_not_called()
        self.db.commit.assert_not_called()

    def test_save_from_kad_returns_to_search_but_finish_keeps_the_review_open(self):
        draft = SimpleNamespace(source_task_id=17)
        with patch.object(assignments, "update_assignment_draft", return_value=draft):
            self.db.scalar.return_value = 22
            saved = self.client.post("/assignments/5", data={
                "version": "1", "status": "awaiting_information",
            }, follow_redirects=False)
            self.assertEqual((saved.status_code, saved.headers["location"]), (303, "/debtors/intake"))
            finished = self.client.post("/assignments/5", data={
                "version": "2", "status": "awaiting_information", "finish": "1",
            }, follow_redirects=False)
            self.assertEqual(finished.headers["location"], "/assignments/5?saved=1")
            self.db.scalar.return_value = None
            manual = self.client.post("/assignments/5", data={
                "version": "3", "status": "ready_for_review", "from_kad": "1",
            }, follow_redirects=False)
            self.assertEqual(manual.headers["location"], "/assignments?saved=5")

    def test_saving_an_incomplete_assignment_returns_to_the_worklist(self):
        with patch.object(assignments, "update_assignment_draft") as update:
            response = self.client.post("/assignments/5", data={
                "version": "1", "status": "awaiting_information", "comments": "Нужны сведения",
            }, follow_redirects=False)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/assignments?saved=5")
        args = update.call_args.args
        self.assertEqual((args[1], args[4], args[6]), (5, "", "awaiting_information"))
        self.assertEqual(args[5]["comments"], "Нужны сведения")
        self.db.commit.assert_called_once()

    def test_assignment_worklist_confirms_save_with_direct_resume_link(self):
        self.db.get.return_value = SimpleNamespace(id=5, status="awaiting_information")

        response = self.client.get("/assignments?saved=5")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Черновик сохранён", response.text)
        self.assertRegex(response.text, r'href="[^"]*/assignments/5">Продолжить заполнение</a>')

    def test_empty_assignment_chooser_offers_a_way_to_get_the_first_card(self):
        response = self.client.get("/assignments/new")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Проверенных карточек пока нет", response.text)
        self.assertRegex(response.text, r'/debtors/new">Добавить карточку вручную')

        filtered = self.client.get("/assignments/new?q=missing")
        self.assertIn("Показать все карточки", filtered.text)
        self.assertNotIn("Проверенных карточек пока нет", filtered.text)

    def test_invalid_assignment_save_keeps_submitted_values_for_correction(self):
        draft = SimpleNamespace(
            id=5, debtor_card_id=9, source_task_id=None, case_number="А40-1/2026",
            status="draft", version=2, values={"practitioner": ""},
            debtor_card=SimpleNamespace(id=9, display_name="Synthetic debtor", source_task_id=None),
        )
        self.db.get.return_value = draft
        self.db.scalars.return_value.all.return_value = []
        with patch.object(assignments, "update_assignment_draft", side_effect=assignments.DraftNotReady("Поле слишком длинное")):
            response = self.client.post("/assignments/5", data={
                "version": "1", "case_number": "А40-исправить/2026", "status": "awaiting_information",
                "practitioner": "Синтетический управляющий", "applicant_address": "Синтетический адрес",
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="version" value="1"', response.text)
        self.assertIn('value="А40-исправить/2026"', response.text)
        self.assertIn('value="awaiting_information" selected', response.text)
        self.assertIn("Синтетический управляющий", response.text)
        self.assertIn("Синтетический адрес", response.text)
        self.assertIn('data-unsaved-initially-dirty="true"', response.text)
        self.assertIn("Поле слишком длинное", response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_stale_assignment_save_marks_conflict_comparison_as_unsaved(self):
        draft = SimpleNamespace(
            id=5, debtor_card_id=9, source_task_id=None, case_number="А40-1/2026",
            status="draft", version=2, values={"practitioner": "Сохранённый управляющий"},
            debtor_card=SimpleNamespace(id=9, display_name="Synthetic debtor", source_task_id=None),
        )
        self.db.get.return_value = draft
        self.db.scalars.return_value.all.return_value = []
        with patch.object(assignments, "update_assignment_draft", side_effect=assignments.DraftConflict("stale")):
            response = self.client.post("/assignments/5", data={
                "version": "1", "case_number": "А40-исправить/2026", "status": "draft",
                "practitioner": "Введённый управляющий",
            })

        self.assertEqual(response.status_code, 200)
        self.assertIn("Назначение успело измениться", response.text)
        self.assertIn('data-unsaved-initially-dirty="true"', response.text)
        self.assertIn("Сохранённый управляющий", response.text)
        self.assertIn("Введённый управляющий", response.text)
        self.assertIn("data-conflict-copy", response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_invalid_debtor_card_save_keeps_submitted_values_for_correction(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        card = SimpleNamespace(
            id=5, entity_kind="legal_entity", version=2, values={
                "legal_name": {"value": "ООО Сохранённое"}, "inn": {"value": ""},
            }, inn=None, display_name="ООО Сохранённое", preparation_state="draft",
            source_task_id=None, created_by=employee, updated_by=employee,
        )
        self.db.get.return_value = card
        self.db.scalars.return_value.all.return_value = []
        self.db.execute.return_value.all.return_value = []
        with patch.object(assignments, "update_debtor_card", side_effect=assignments.DraftNotReady("ИНН не прошёл контрольную сумму")):
            response = self.client.post("/debtors/5", data={
                "version": "1", "action": "confirm", "legal_name": "ООО Исправляемое",
                "inn": "7700000018", "ogrn": "1027700132194", "address": "Синтетический адрес",
                "address_kind": "registration", "case_number": "А99-5/2099", "court": "Синтетический суд",
                "doc_date": "14.10.2099", "doc_type": "определение", "short_name": "ООО Испр.",
                "legal_form": "ООО", "kpp": "770001001",
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="version" value="1"', response.text)
        self.assertIn('value="ООО Исправляемое"', response.text)
        self.assertIn('value="7700000018"', response.text)
        self.assertIn("Синтетический адрес", response.text)
        self.assertIn("Синтетический суд", response.text)
        self.assertIn('data-unsaved-initially-dirty="true"', response.text)
        self.assertIn("ИНН не прошёл контрольную сумму", response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_stale_debtor_card_save_marks_conflict_comparison_as_unsaved(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        card = SimpleNamespace(
            id=5, entity_kind="legal_entity", version=2, values={
                "legal_name": {"value": "ООО Сохранённое"}, "inn": {"value": ""},
            }, inn=None, display_name="ООО Сохранённое", preparation_state="draft",
            source_task_id=None, created_by=employee, updated_by=employee,
        )
        self.db.get.return_value = card
        self.db.scalars.return_value.all.return_value = []
        self.db.execute.return_value.all.return_value = []
        with patch.object(assignments, "update_debtor_card", side_effect=assignments.DraftConflict("stale")):
            response = self.client.post("/debtors/5", data={
                "version": "1", "action": "confirm", "legal_name": "ООО Введённое",
                "inn": "7700000018", "ogrn": "1027700132194", "kpp": "770001001",
                "short_name": "ООО Введ.", "legal_form": "ООО", "address": "Синтетический адрес",
                "address_kind": "registration", "case_number": "А99-5/2099",
                "court": "Синтетический суд", "doc_date": "14.10.2099", "doc_type": "определение",
            })

        self.assertEqual(response.status_code, 200)
        self.assertIn("Карточка успела измениться", response.text)
        self.assertIn('data-unsaved-initially-dirty="true"', response.text)
        self.assertIn("ООО Сохранённое", response.text)
        self.assertIn("ООО Введённое", response.text)
        self.assertIn("data-conflict-copy", response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_oversized_card_name_is_rendered_with_a_correctable_validation_error(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        card = SimpleNamespace(
            id=12, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft", source_task_id=None,
            created_by=employee, updated_by=employee,
        )
        self.db.get.return_value = card
        self.db.scalars.return_value.all.return_value = []
        self.db.execute.return_value.all.return_value = []
        submitted_name = "О" * (assignments.MAX_DISPLAY_NAME_CHARACTERS + 1)
        message = "Наименование карточки не должно превышать 512 символов"
        with patch.object(assignments, "update_debtor_card", side_effect=assignments.DraftNotReady(message)):
            response = self.client.post("/debtors/12", data={
                "version": "1", "action": "confirm", "legal_name": submitted_name,
            })

        self.assertEqual(response.status_code, 200)
        self.assertIn(message, response.text)
        self.assertIn(f'value="{submitted_name}"', response.text)
        self.assertIn('name="legal_name" maxlength="512"', response.text)
        self.assertIn('name="case_number" rows="2" maxlength="64"', response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_invalid_manual_inn_stays_visible_for_correction(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        card = SimpleNamespace(
            id=6, entity_kind="person", version=2, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft", source_task_id=None,
            created_by=employee, updated_by=employee,
        )
        self.db.get.return_value = card
        self.db.scalars.return_value.all.return_value = []
        self.db.execute.return_value.all.return_value = []
        with patch.object(
            assignments, "update_debtor_card",
            side_effect=assignments.DraftNotReady("ИНН должен пройти проверку контрольной суммы"),
        ):
            response = self.client.post("/debtors/6", data={
                "version": "2", "action": "confirm", "last_name": "Синтетический",
                "first_name": "Должник", "inn": "112233445966",
            })

        self.assertEqual(response.status_code, 200)
        self.assertIn('name="inn" maxlength="2000" value="112233445966"', response.text)
        self.assertIn("ИНН должен пройти проверку", response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_absent_optional_fields_render_empty_instead_of_literal_none(self):
        employee = SimpleNamespace(full_name="Synthetic employee", login="synthetic")
        self.db.get.return_value = SimpleNamespace(
            id=91, display_name="Synthetic person", inn=None, source_task_id=None,
            preparation_state="prepared", version=1,
            created_by=employee, updated_by=employee,
            values={"snils": {"value": None}, "court": {"value": None}},
        )
        self.db.execute.return_value.all.return_value = []
        response = self.client.get("/debtors/91")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('name="snils"', response.text)
        self.assertIn('name="court" rows="2" maxlength="2000"></textarea>', response.text)
        self.assertNotIn('value="None"', response.text)

    def test_card_creation_route_only_redirects_to_internal_record(self):
        created = SimpleNamespace(id=91)
        with patch.object(assignments, "create_debtor_card_from_task", return_value=created) as create:
            response = self.client.post("/tasks/55/internal-debtor-card", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/debtors/91?created=1")
        create.assert_called_once_with(self.db, 55, 7)
        self.db.commit.assert_called_once()

    def test_confirmed_task_can_be_explicitly_linked_to_a_chosen_debtor(self):
        task = SimpleNamespace(
            id=41, status=TaskStatus.approved, case_number="А40-123/2026",
            values={"case_number": "А40-123/2026"},
            recognized={"court": {"value": "Синтетический арбитражный суд", "confidence": 0.9}},
        )
        self.db.get.return_value = task
        created = SimpleNamespace(id=21, source_task_id=41)
        with (patch.object(assignments.task_service, "approval_matches", return_value=True),
              patch.object(assignments, "create_assignment_draft", return_value=created) as create):
            response = self.client.post("/tasks/41/debtors/9/assignments", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/assignments/21?created=1")
        create.assert_called_once_with(
            self.db, 9, 7, source_task_id=41,
            source_case_number="А40-123/2026", source_court="Синтетический арбитражный суд",
        )
        self.db.commit.assert_called_once()

    def test_unconfirmed_task_cannot_be_linked_to_an_existing_debtor(self):
        self.db.get.return_value = SimpleNamespace(id=41, status=TaskStatus.needs_review)
        with patch.object(assignments, "create_assignment_draft") as create:
            response = self.client.post("/tasks/41/debtors/9/assignments")
        self.assertEqual(response.status_code, 409)
        create.assert_not_called()

    def test_updates_record_editor_and_advance_version(self):
        current = SimpleNamespace(id=5, version=3, values={}, case_number="A", status="draft")
        self.db.scalar.return_value = current
        updated = assignments.update_assignment_draft(
            self.db, 5, 12, 3, " А40-123/2026 ", {"practitioner": "Петров"}, "awaiting_information"
        )
        self.assertIs(updated, current)
        self.assertEqual(current.version, 4)
        self.assertEqual(current.updated_by_id, 12)
        self.assertEqual(current.case_number, "А40-123/2026")
        self.assertEqual(current.values["practitioner"], "Петров")
        self.assertEqual(current.status, "awaiting_information")
        self.db.flush.assert_called_once()

    def test_debtor_card_correction_validates_inn_and_preserves_operator_attribution(self):
        card = SimpleNamespace(
            id=9,
            version=2,
            values={
                "last_name": {"value": "Иванов", "source": "ocr"},
                "first_name": {"value": "Иван", "source": "ocr"},
                "middle_name": {"value": "Иванович", "source": "ocr"},
                "inn": {"value": "", "source": "not_found"},
            },
            inn=None,
            display_name="Иванов Иван Иванович",
        )
        self.db.scalar.side_effect = [card, None]
        corrected_values = {name: "" for name in assignments.DEBTOR_CARD_FIELDS}
        corrected_values.update(
            last_name="Петров", first_name="Иван", middle_name="Иванович",
            inn="772881234508".translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")),
        )
        updated = assignments.update_debtor_card(self.db, 9, 22, 2, corrected_values)
        self.assertIs(updated, card)
        self.assertEqual(card.display_name, "Петров Иван Иванович")
        self.assertEqual(card.inn, "772881234508")
        self.assertEqual(card.values["inn"]["value"], "772881234508")
        self.assertEqual(card.values["last_name"]["source"], "employee")
        self.assertEqual(card.updated_by_id, 22)
        self.assertEqual(card.version, 3)
        self.db.flush.assert_called_once()

    def test_stale_replay_of_already_applied_debtor_card_edit_is_idempotent(self):
        card = SimpleNamespace(
            id=9,
            version=3,
            values={
                "last_name": {
                    "value": "Петров", "source": "employee",
                    "warning": None, "confidence": 1.0,
                },
                "first_name": {
                    "value": "Иван", "source": "employee",
                    "warning": None, "confidence": 1.0,
                },
            },
            inn=None,
            display_name="Петров Иван",
            preparation_state="reviewed",
        )
        self.db.scalar.return_value = card
        values = {name: "" for name in assignments.DEBTOR_CARD_FIELDS}
        values.update(last_name="Петров", first_name="Иван")

        replay = assignments.update_debtor_card(self.db, 9, 22, 2, values)

        self.assertIs(replay, card)
        self.assertEqual(card.version, 3)
        self.db.flush.assert_not_called()
        changed = dict(values, first_name="Мария")
        with self.assertRaises(assignments.DraftConflict):
            assignments.update_debtor_card(self.db, 9, 22, 2, changed)
        self.assertEqual(card.version, 3)
        self.db.flush.assert_not_called()

    def test_debtor_card_rejects_invalid_inn_without_mutation(self):
        card = SimpleNamespace(
            id=9,
            version=2,
            values={"last_name": {"value": "Иванов"}, "first_name": {"value": "Иван"}},
            inn=None,
            display_name="Иванов Иван",
        )
        self.db.scalar.return_value = card
        values = {name: "" for name in assignments.DEBTOR_CARD_FIELDS}
        values.update(last_name="Петров", first_name="Иван", inn="772881234509")
        with self.assertRaises(assignments.DraftNotReady):
            assignments.update_debtor_card(self.db, 9, 22, 2, values)
        self.assertEqual(card.display_name, "Иванов Иван")
        self.assertEqual(card.version, 2)
        self.db.flush.assert_not_called()

    def test_obsolete_person_field_cannot_be_added_or_overwritten_by_stale_forms(self):
        for old in ({}, {"snils": {"value": "112-233-445 95"}}):
            with self.subTest(legacy=bool(old)):
                card = SimpleNamespace(
                    id=25, entity_kind="person", version=1, values=old.copy(), inn=None,
                    display_name="Новая карточка", preparation_state="draft",
                )
                self.db.scalar.return_value = card
                values = dict(last_name="Синтетический", first_name="Должник", snils="11223344596")
                assignments.update_debtor_card(self.db, card.id, 7, 1, values)
                self.assertEqual(card.values.get("snils"), old.get("snils"))
                self.assertEqual(card.preparation_state, "reviewed")
                self.assertEqual(card.version, 2)

    def test_manual_cards_reject_all_zero_inn_for_person_and_organization(self):
        for entity_kind, value_field, inn in (
            ("person", "last_name", "000000000000"),
            ("legal_entity", "legal_name", "0000000000"),
        ):
            with self.subTest(entity_kind=entity_kind):
                card = SimpleNamespace(
                    id=24, entity_kind=entity_kind, version=1, values={}, inn=None,
                    display_name="Новая карточка", preparation_state="draft",
                )
                self.db.scalar.return_value = card
                field_names = assignments.ENTITY_CARD_FIELDS[entity_kind]
                values = {name: "" for name in field_names}
                values.update({value_field: "Синтетическое имя", "inn": inn})

                with self.assertRaises(assignments.DraftNotReady):
                    assignments.update_debtor_card(self.db, card.id, 7, 1, values)

                self.assertEqual(card.display_name, "Новая карточка")
                self.assertEqual(card.version, 1)
                self.db.flush.assert_not_called()
                self.db.reset_mock()

    def test_legal_entity_card_accepts_ten_digit_inn_and_uses_organization_name(self):
        card = SimpleNamespace(
            id=21, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.side_effect = [card, None]
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values.update(legal_name="ООО Учебное дело", legal_form="ООО", inn="7707083893")

        updated = assignments.update_debtor_card(self.db, 21, 7, 1, values)

        self.assertIs(updated, card)
        self.assertEqual(card.entity_kind, "legal_entity")
        self.assertEqual(card.display_name, "ООО Учебное дело")
        self.assertEqual(card.inn, "7707083893")
        self.assertEqual(card.values["legal_form"]["value"], "ООО")
        self.assertEqual(card.preparation_state, "reviewed")

    def test_legal_entity_card_rejects_person_length_inn(self):
        card = SimpleNamespace(
            id=22, entity_kind="legal_entity", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.return_value = card
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["legal_entity"]}
        values.update(legal_name="ООО Учебное дело", inn="772881234508")

        with self.assertRaisesRegex(assignments.DraftNotReady, "10 цифр"):
            assignments.update_debtor_card(self.db, 22, 7, 1, values)

        self.assertEqual(card.display_name, "Новая карточка")
        self.assertEqual(card.version, 1)
        self.db.flush.assert_not_called()

    def test_sole_proprietor_card_uses_its_own_name_field_and_twelve_digit_inn(self):
        card = SimpleNamespace(
            id=23, entity_kind="sole_proprietor", version=1, values={}, inn=None,
            display_name="Новая карточка", preparation_state="draft",
        )
        self.db.scalar.side_effect = [card, None]
        values = {name: "" for name in assignments.ENTITY_CARD_FIELDS["sole_proprietor"]}
        values.update(debtor_name="Иванов Иван Иванович", inn="772881234508")

        assignments.update_debtor_card(self.db, 23, 7, 1, values)

        self.assertEqual(card.display_name, "Иванов Иван Иванович")
        self.assertEqual(card.inn, "772881234508")
        self.assertNotIn("snils", card.values)

    def test_incomplete_card_can_be_saved_as_draft_but_not_confirmed(self):
        card = SimpleNamespace(
            id=10, version=1, values={}, inn=None, display_name="Новая карточка",
            preparation_state="draft",
        )
        self.db.scalar.return_value = card
        values = {name: "" for name in assignments.DEBTOR_CARD_FIELDS}
        values["first_name"] = "Иван"
        updated = assignments.update_debtor_card(self.db, 10, 18, 1, values, confirm=False)
        self.assertIs(updated, card)
        self.assertEqual(card.preparation_state, "draft")
        self.assertEqual(card.display_name, "Иван")
        self.assertEqual(card.version, 2)
        self.db.flush.assert_called_once()

        card.version = 2
        with self.assertRaisesRegex(assignments.DraftNotReady, "Фамилия и имя"):
            assignments.update_debtor_card(self.db, 10, 18, 2, values, confirm=True)

    def test_debtor_card_rejects_existing_inn_as_possible_duplicate(self):
        card = SimpleNamespace(
            id=9,
            version=2,
            values={"last_name": {"value": "Иванов"}, "first_name": {"value": "Иван"}},
            inn=None,
            display_name="Иванов Иван",
        )
        existing = SimpleNamespace(id=10)
        self.db.scalar.side_effect = [card, existing]
        values = {name: "" for name in assignments.DEBTOR_CARD_FIELDS}
        localized_inn = "772881234508".translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
        values.update(last_name="Петров", first_name="Иван", inn=localized_inn)
        with self.assertRaises(assignments.DuplicateDraft):
            assignments.update_debtor_card(self.db, 9, 22, 2, values)
        self.assertEqual(card.display_name, "Иванов Иван")
        self.assertEqual(card.version, 2)
        duplicate_query = self.db.scalar.call_args_list[1].args[0]
        self.assertIn("772881234508", duplicate_query.compile().params.values())
        self.db.flush.assert_not_called()

    def test_rejects_oversized_values_without_mutating(self):
        current = SimpleNamespace(id=5, version=3, values={}, case_number="A", status="draft")
        self.db.scalar.return_value = current
        with self.assertRaises(assignments.DraftNotReady):
            assignments.update_assignment_draft(
                self.db, 5, 12, 3, "А40-123/2026", {"practitioner": "x" * 2001}, "draft"
            )
        self.assertEqual(current.version, 3)
        self.db.flush.assert_not_called()


if __name__ == "__main__":
    unittest.main()
