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

    def test_common_upload_sidebar_is_active_on_batch_work_page(self):
        template = templates.env.get_template("base.html")
        rendered = template.render(**_staff("/upload-batches/" + "a" * 32 + "/work"))
        self.assertIn('href="/debtors/intake?registry=mixed#document-upload" class="app-nav-link is-current current"', rendered)
