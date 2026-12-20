from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest import TestCase

from starlette.requests import Request

from app.main import app
from app.web.templates import templates


def _draft() -> SimpleNamespace:
    return SimpleNamespace(
        id=91,
        status="draft",
        source_role="applicant",
        source_task_id=77,
        debtor_card_id=None,
        debtor_card=None,
        case_number="А40-123/2026",
        values={"applicant": "Иванов Иван", "practitioner": ""},
        version=1,
        updated_at=datetime(2026, 11, 5, 12, 30),
        updated_by=SimpleNamespace(full_name="Оператор", login="operator"),
    )


class ApplicantAssignmentTemplateTests(TestCase):
    def setUp(self):
        self.staff = dict(
            request=Request({"type": "http", "path": "/assignments/91", "router": app, "headers": [(b"host", b"testserver")], "query_string": b""}),
            user=SimpleNamespace(id=1, full_name="Оператор"),
        )

    def test_applicant_assignment_list_shows_applicant_and_missing_debtor_and_manager(self):
        template = templates.env.get_template("assignments.html")
        rendered = template.render(
            **self.staff, drafts=[_draft()], statuses={"draft": "Черновик"},
            total=1, query="", selected_status="", page=1, pages=1,
            previous_url="", next_url="", source_batch_work_urls={91: "/upload-batches/abc/work?registry=assignments"},
        )
        self.assertIn("Заявитель: Иванов Иван", rendered)
        self.assertIn("Должник не выбран", rendered)
        self.assertIn('aria-hidden="true">Управляющий</span>Не указан</td>', rendered)
        self.assertIn('href="/upload-batches/abc/work?registry=assignments"', rendered)

    def test_applicant_assignment_detail_and_revision_render_without_debtor_card(self):
        detail = templates.env.get_template("assignment.html")
        context = dict(
            **self.staff, statuses={"draft": "Черновик"}, entity_kinds={"person": "Физическое лицо"},
            debtor_options_url="/assignments/91/debtor-options",
            bind_debtor_url="/assignments/91/bind-debtor",
            source_batch_work_url="/upload-batches/abc/work?registry=assignments",
            source_documents=[], membership_packages=[], fields=[], revisions=[], revision_total=0,
            revision_page=1, revision_pages=1, revision_previous_url="", revision_next_url="",
            error="", notice="", conflict_rows=[], form_values={}, form_initially_dirty=False,
            validation_message="",
        )
        rendered = detail.render(**context, draft=_draft())
        self.assertIn("Заявитель: <strong>Иванов Иван</strong>", rendered)
        self.assertIn("Должник: не выбран", rendered)
        self.assertIn("Заявитель сохранён как источник назначения", rendered)
        self.assertIn("Сведения об арбитражном управляющем пока не указаны", rendered)
        self.assertIn('data-options-url="/assignments/91/debtor-options"', rendered)
        self.assertIn('action="/assignments/91/bind-debtor"', rendered)
        self.assertIn('name="version" value="1"', rendered)
        self.assertIn("Открыть папку назначений исходной партии", rendered)

        bound_draft = _draft()
        bound_draft.debtor_card_id = 23
        bound_draft.debtor_card = SimpleNamespace(
            id=23, display_name="Проверенный должник", entity_kind="person", source_task_id=None,
        )
        bound = detail.render(**context, draft=bound_draft)
        self.assertIn("Проверенный должник", bound)
        self.assertIn("Заявитель: <strong>Иванов Иван</strong>", bound)
        self.assertNotIn("applicant-debtor-picker", bound)

        revision = templates.env.get_template("assignment_revision.html")
        historical = revision.render(
            **self.staff, draft=_draft(), revision=SimpleNamespace(
                revision=1, created_at=datetime(2026, 11, 5, 12, 30),
            ), actor_name="Оператор", initial=True, previous_revision=None, changes=[],
        )
        self.assertIn("Заявитель: Иванов Иван", historical)
        self.assertIn("должник не выбран", historical)
