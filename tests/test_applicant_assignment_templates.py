from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

from playwright.sync_api import expect, sync_playwright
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
        self.assertIn('href="http://testserver/assignments/91"', rendered)
        self.assertIn('aria-hidden="true">Управляющий</span>Не указан</td>', rendered)
        self.assertIn('href="/upload-batches/abc/work?registry=assignments"', rendered)

    def test_name_and_row_open_the_exact_assignment_even_for_the_same_debtor(self):
        first, second = _draft(), _draft()
        second.id = 92
        for draft in (first, second):
            draft.debtor_card = SimpleNamespace(display_name="Один должник")
            draft.debtor_card_id = 45
            draft.values["case_date"] = f"{draft.id - 90:02}.11.2026"
        rendered = templates.env.get_template("assignments.html").render(
            **self.staff, drafts=[first, second], statuses={"draft": "Черновик"},
            total=2, query="", selected_status="", page=1, pages=1,
            source_batch_work_urls={91: "/batch"}, saved_assignment=second,
        )
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.route("**/*", lambda route: route.abort())
            page.set_content(rendered)
            page.add_script_tag(path=Path("app/web/static/staff-controls.js"))
            page.evaluate("""() => document.addEventListener('click', event => {
                const link = event.target.closest("a");
                if (link) { event.preventDefault(); window.clicked = link.getAttribute("href"); }
            })""")
            rows = page.locator(".assignment-worklist tbody tr")
            expect(rows.locator("a.primary-link")).to_have_count(2)
            expect(rows.locator('a[href*="/debtors/"]')).to_have_count(0)
            rows.first.get_by_text("Один должник").click()
            self.assertEqual(page.evaluate("window.clicked"), "http://testserver/assignments/91")
            rows.last.get_by_text("Акт от 02.11.2026").click()
            self.assertEqual(page.evaluate("window.clicked"), "http://testserver/assignments/92")
            rows.first.get_by_text("Папка этой партии").click()
            self.assertEqual(page.evaluate("window.clicked"), "/batch")
            rows.last.get_by_text("Продолжить заполнение").click()
            self.assertEqual(page.evaluate("window.clicked"), "http://testserver/assignments/92")
            browser.close()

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
        self.assertIn("Заявитель (источник назначения)", rendered)
        self.assertIn(">Иванов Иван</textarea>", rendered)
        self.assertIn("Выберите должника", rendered)
        self.assertIn('id="assignment-practitioner-query"', rendered)
        self.assertNotIn("Ожидает выбора должника", rendered)
        self.assertIn('data-options-url="/assignments/91/debtor-options"', rendered)
        self.assertIn('action="/assignments/91/bind-debtor"', rendered)
        self.assertIn('name="version" value="1"', rendered)
        self.assertIn("Папка этой партии", rendered)

        bound_draft = _draft()
        bound_draft.debtor_card_id = 23
        bound_draft.debtor_card = SimpleNamespace(
            id=23, display_name="Проверенный должник", entity_kind="person", source_task_id=None,
        )
        bound = detail.render(**context, draft=bound_draft)
        self.assertIn("Проверенный должник", bound)
        self.assertEqual(bound.count("Иванов Иван"), 1)
        self.assertNotIn("applicant-debtor-picker", bound)

        revision = templates.env.get_template("assignment_revision.html")
        historical = revision.render(
            **self.staff, draft=_draft(), revision=SimpleNamespace(
                revision=1, created_at=datetime(2026, 11, 5, 12, 30),
            ), actor_name="Оператор", initial=True, previous_revision=None, changes=[],
        )
        self.assertIn("Заявитель: Иванов Иван", historical)
        self.assertIn("должник не выбран", historical)
