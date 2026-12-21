from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase

from starlette.requests import Request

from app.main import app
from app.web.templates import templates


def _staff(path, query=b""):
    return dict(
        request=Request({"type": "http", "path": path, "router": app, "headers": [(b"host", b"testserver")], "query_string": query}),
        user=SimpleNamespace(id=1, full_name="Оператор"),
    )


class CommonMixedIntakeTemplateTests(TestCase):
    def test_mixed_registry_entry_renders_upload_only_page(self):
        template = templates.env.get_template("tasks.html")
        rendered = template.render(
            **_staff("/debtors/intake", b"registry=mixed"),
            upload_idempotency_key="0" * 48,
            upload_max_files=20,
            upload_max_batch_files=100,
            upload_max_file_bytes=10_000,
            upload_max_batch_bytes=100_000,
        )
        self.assertIn('id="document-upload-form"', rendered)
        self.assertNotIn('id="kad-browser-search"', rendered)
        self.assertIn('id="document-folder" type="file" webkitdirectory hidden', rendered)
        self.assertIn("Перетащите файлы или папки сюда", rendered)
        self.assertIn("Выбрать папку", rendered)
        self.assertIn("data-mixed-batch=\"true\"", rendered)
        self.assertIn("Общая загрузка", rendered)
        self.assertIn("Загрузить документы", rendered)
        self.assertNotIn("технические карточки с фотографиями", rendered)
        self.assertNotIn('id="mixed-batch"', rendered)
        self.assertIn("История загрузок", rendered)
        self.assertIn("Незавершённые загрузки", rendered)
        self.assertNotIn('id="kad-receipts"', rendered)
        self.assertNotIn("Найти судебное дело", rendered)
        self.assertNotIn("Обработка документов", rendered)

    def test_primary_navigation_exposes_common_upload_entry(self):
        template = templates.env.get_template("base.html")
        rendered = template.render(**_staff("/debtors/intake", b"registry=mixed"))
        self.assertIn('href="/debtors/intake?registry=mixed#document-upload"', rendered)
        self.assertIn("Общая загрузка", rendered)
        self.assertIn('aria-current="page"', rendered)

    def test_batch_work_exposes_exact_same_batch_registry_folders(self):
        template = templates.env.get_template("upload_batch_work.html")
        batch_id = "a" * 32
        operation = SimpleNamespace(
            index=0, accepted_at=datetime(2026, 11, 5, 10, 13, tzinfo=timezone.utc), accepted_by="Оператор", files=["sample.pdf"],
            operation_id=612, tasks_url="/debtors/intake?intake=612", parent_tasks_url=None,
            parent_operation_id=None,
        )
        context = dict(
            **_staff(f"/upload-batches/{batch_id}/work"),
            batch=SimpleNamespace(id=batch_id, chunk_count=1),
            parent_batch=None, child_batches=[], operations=[operation], missing_chunks=[],
            mixed={"batch_id": batch_id},
            mixed_all_counts={"persons": 2, "organizations": 1, "assignments": 1},
            selected_registry=None,
            mixed_api_url=f"/upload-batches/{batch_id}/mixed",
            mixed_prepare_url=f"/upload-batches/{batch_id}/mixed/prepare",
            mixed_save_url=f"/upload-batches/{batch_id}/mixed/save",
            mixed_reconcile_url=f"/upload-batches/{batch_id}/mixed/reconcile-local",
        )
        rendered = template.render(**context)
        self.assertIn(f"/upload-batches/{batch_id}/work?registry=persons", rendered)
        self.assertIn(f"/upload-batches/{batch_id}/work?registry=organizations", rendered)
        self.assertIn(f"/upload-batches/{batch_id}/work?registry=assignments", rendered)
        self.assertIn("Физические лица · 2", rendered)
        self.assertIn("Назначения · 1", rendered)
        self.assertIn("sample.pdf", rendered)
        self.assertIn("Квитанции загрузки", rendered)
        self.assertIn("05.11.2026 10:13", rendered)
        self.assertNotIn("2026-11-05T", rendered)
        self.assertIn("Результаты загрузки", rendered)
        self.assertIn("Все документы", rendered)
        self.assertIn('data-recognition-only="false"', rendered)
        self.assertIn("registry=mixed#document-upload", rendered)

        self.assertNotIn("data-batch-query", rendered)
        recognition = template.render(**context, recognition_only=True)
        self.assertIn('data-recognition-only="true"', recognition)
        self.assertIn("data-batch-query", recognition)
        self.assertIn("data-batch-filter", recognition)

        filtered = template.render(**{**context, "selected_registry": "persons"})
        self.assertIn('aria-current="page">Физические лица · 2', filtered)
        self.assertIn("Все документы", filtered)
        self.assertNotIn("sample.pdf", filtered)

    def test_batch_uses_initial_state_and_keeps_a_focused_row_when_another_document_finishes(self):
        import json
        from pathlib import Path
        from urllib.parse import urlsplit

        from playwright.sync_api import expect, sync_playwright

        static = Path(__file__).parents[1] / "app/web/static"
        batch_id = "a" * 32
        work = f"/upload-batches/{batch_id}/work"
        api = f"/upload-batches/{batch_id}/mixed"
        rows = [dict(filename=f"synthetic-{i}.pdf", file_index=i, task_id=i + 1,
                     task_url=f"/tasks/{i + 1}", status="needs_review") for i in range(8)]
        rows[0]["filename"] = 'Пример "<b>документ</b>".pdf'
        rows[1]["status"] = "rejected"
        state = dict(batch_id=batch_id, registry="persons", recognition_only=True, total=8,
                     groups={"persons": rows}, counts={"persons": 8},
                     all_counts={"persons": 8, "assignments": 1, "organizations": 0, "pending": 1})
        html = templates.env.get_template("upload_batch_work.html").render(
            **_staff(work, b"registry=persons"), batch=SimpleNamespace(id=batch_id, chunk_count=1),
            operations=[], missing_chunks=[], mixed=state, initial_state=json.dumps(state, ensure_ascii=False),
            mixed_all_counts=state["all_counts"], recognition_only=True, selected_registry="persons",
            mixed_api_url=api + "?registry=persons",
        )
        polls = []

        def respond(route):
            loc = urlsplit(route.request.url)
            if loc.path == work:
                route.fulfill(content_type="text/html; charset=utf-8", body=html)
            elif loc.path == api:
                polls.append(loc.query)
                route.fulfill(json=state)
            elif loc.path.startswith("/static/") and (static / loc.path[8:]).is_file():
                route.fulfill(path=static / loc.path[8:])
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.clock.install()
            page.route("**/*", respond)
            page.goto("http://testserver" + work + "?registry=persons")
            first = page.locator('[data-file-index="0"]')
            expect(first.locator("strong")).to_have_text(rows[0]["filename"])
            self.assertEqual(polls, [])
            rejected = page.locator('[data-file-index="1"]')
            expect(rejected).to_contain_text("Отклонено")
            expect(rejected).not_to_contain_text("Сверить")
            expect(page.locator("[data-folder=organizations]")).to_be_hidden()
            first.locator("a").focus()
            page.evaluate("window.firstRow = document.querySelector('[data-file-index]')")
            rows[2]["status"] = "approved"
            state["all_counts"].update(organizations=1, pending=0)
            page.clock.fast_forward(3100)
            expect(page.locator("[data-folder=organizations]")).to_be_visible()
            expect(page.locator('[data-file-index="2"]')).to_contain_text("Данные проверены")
            self.assertTrue(first.evaluate("node => node === window.firstRow"))
            expect(first.locator("a")).to_be_focused()
            page.locator("[data-batch-filter]").select_option("rejected")
            expect(page.locator(".mixed-batch-row:visible")).to_have_count(1)
            page.clock.fast_forward(12000)
            self.assertEqual(polls, ["registry=persons"])
            browser.close()

    def test_common_upload_sidebar_is_active_on_batch_work_page(self):
        template = templates.env.get_template("base.html")
        rendered = template.render(**_staff("/upload-batches/" + "a" * 32 + "/work"))
        self.assertIn('href="/debtors/intake?registry=mixed#document-upload" class="app-nav-link is-current current"', rendered)
