#!/usr/bin/env python3
"""Exercise explicit case-package work in loopback Chromium and disposable PostgreSQL."""

from __future__ import annotations

import argparse
from datetime import timedelta
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import urlopen
import uuid
from zipfile import ZipFile

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect, sync_playwright
from rq import Worker
from sqlalchemy import func, select
from rq.job import Job

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.db.base import SessionLocal
from app.db.models import (
    AssignmentDraft,
    AssignmentDraftRevision,
    CasePackageAssignmentEvent,
    CasePackageTaskEvent,
    DebtorCardDraft,
    DebtorCardDraftRevision,
    Document,
    Event,
    IntakeItem,
    IntakeOperation,
    IntakeSource,
    JobOutbox,
    OcrRetryRun,
    Task,
    TaskStatus,
    TaskStatusHistory,
    UploadTransportBatch,
    UploadTransportBatchItem,
    UploadTransportChunkReceipt,
    User,
)
from app.services import case_packages
from app.services import assignments
from app.services.assignment_documents import DOCX_MIME, _soffice, office_date
from app.services import outbox
from app.services import upload_transport
from app.services import leases, tasks
from app.settings import settings
from app.workers import jobs
from app.workers.queues import ocr_queue
from scripts.dev.bulk_benchmark import make_signed_cookie
from scripts.dev.lease_claim_load_safety import verify_disposable_redis
from scripts.dev.quality.entity_scan_smoke import font_path as synthetic_cyrillic_font_path
from tests.postgres_safety import assert_disposable_postgres


def allow_loopback(route) -> None:
    target = urlsplit(route.request.url)
    if target.scheme != "http" or target.hostname not in {"127.0.0.1", "localhost", "::1"}:
        route.abort("blockedbyclient")
        return
    route.continue_()


def expect_tiff_page_loaded(image, label, page_number: int) -> None:
    """Assert the selected TIFF page decoded under the app's production CSP."""
    expect(label).to_have_text(f"Страница {page_number} из 3")
    expect(image).to_have_attribute("data-loaded-page", str(page_number))
    if image.evaluate("(element) => element.naturalWidth") != 1500:
        raise AssertionError(f"TIFF page {page_number} did not decode at its expected width")


def submit_legacy_review_route(page, task_id: int, action: str, *, continue_review: bool = False) -> None:
    """Exercise retained save/approve route contracts without restoring removed UI buttons."""
    if action not in {"save", "approve"}:
        raise ValueError("Unsupported legacy review action")
    with page.expect_navigation(wait_until="load"):
        page.locator("#review-form").evaluate(
            """(form, options) => {
              form.method = "post";
              form.action = `/tasks/${options.taskId}/${options.action}`;
              let continuation = form.elements.namedItem("continue_review");
              if (options.continueReview) {
                if (!continuation) {
                  continuation = document.createElement("input");
                  continuation.type = "hidden";
                  continuation.name = "continue_review";
                  form.appendChild(continuation);
                }
                continuation.value = "1";
              } else if (continuation) {
                continuation.remove();
              }
              form.requestSubmit();
            }""",
            {"taskId": task_id, "action": action, "continueReview": continue_review},
        )


def start_app(base_url: str, log_path: Path) -> subprocess.Popen:
    target = urlsplit(base_url)
    with socket.socket() as probe:
        if probe.connect_ex((target.hostname or "", target.port or 0)) == 0:
            raise SystemExit("Refusing to use a loopback port owned by another process")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = log_path.open("wb")
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(target.port), "--log-level", "warning"],
        cwd=ROOT,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            log_file.close()
            raise RuntimeError(f"Owned local web process exited ({process.returncode})")
        try:
            with urlopen(base_url + "/healthz", timeout=1) as response:
                if response.status == 200:
                    log_file.close()
                    return process
        except (OSError, URLError):
            time.sleep(0.2)
    stop_app(process)
    log_file.close()
    raise TimeoutError("Owned loopback web process did not become ready")


def stop_app(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def seed_browser_inputs(user_id: int) -> tuple[int, int, int]:
    suffix = uuid.uuid4().hex
    payload = f"synthetic browser case act {suffix}".encode()
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if user is None:
            raise RuntimeError("Synthetic browser user was not persisted")
        document = Document(
            filename=f"browser-document-{suffix}.pdf",
            stored_path=f"/tmp/{suffix}.pdf",
            content_hash=hashlib.sha256(payload).hexdigest(),
            source=IntakeSource.upload,
            uploaded_by_id=user_id,
        )
        db.add(document)
        db.flush()
        operation = IntakeOperation(
            user_id=user_id,
            idempotency_key=uuid.uuid4().hex * 2,
            manifest_sha256=hashlib.sha256(f"manifest-{suffix}".encode()).hexdigest(),
            source_metadata_sha256=None,
        )
        db.add(operation)
        db.flush()
        operation_id = operation.id
        occurrence = IntakeItem(
            operation_id=operation.id,
            item_index=0,
            document_id=document.id,
            filename=f"browser-source-occurrence-{suffix}.pdf",
            source=IntakeSource.upload,
            received_by_id=user_id,
        )
        db.add(occurrence)
        db.flush()
        task = Task(
            document_id=document.id,
            scenario="person_card",
            profile="default",
            status=TaskStatus.needs_review,
            recognized={},
            values={},
            case_number=f"А00-{suffix[:8]}/2026",
            intake_operation_id=operation.id,
            intake_item_id=occurrence.id,
        )
        db.add(task)
        db.flush()
        task_id = task.id
        next_document = Document(
            filename=f"browser-next-document-{suffix}.pdf",
            stored_path=f"/tmp/{suffix}-next.pdf",
            content_hash=hashlib.sha256(f"next-{suffix}".encode()).hexdigest(),
            source=IntakeSource.upload,
            uploaded_by_id=user_id,
        )
        db.add(next_document)
        db.flush()
        next_occurrence = IntakeItem(
            operation_id=operation.id,
            item_index=1,
            document_id=next_document.id,
            filename=f"browser-next-source-{suffix}.pdf",
            source=IntakeSource.upload,
            received_by_id=user_id,
        )
        db.add(next_occurrence)
        db.flush()
        next_task = Task(
            document_id=next_document.id,
            scenario="person_card",
            profile="default",
            status=TaskStatus.needs_review,
            recognized={
                "case_number": {"value": f"А00-{suffix[:8]}/2026", "confidence": 1.0},
                "doc_date": {"value": "21.10.2026", "confidence": 1.0},
                "last_name": {"value": "Синтетическая", "confidence": 1.0},
                "first_name": {"value": "Проверка", "confidence": 1.0},
            },
            values={},
            case_number=f"А00-{suffix[:8]}/2026",
            intake_operation_id=operation.id,
            intake_item_id=next_occurrence.id,
        )
        db.add(next_task)
        db.flush()
        next_task_id = next_task.id
        for index in range(26):
            similar_document = Document(
                filename=f"court-act-{index:02d}-{suffix}.pdf",
                stored_path=f"/tmp/{suffix}-{index:02d}.pdf",
                content_hash=hashlib.sha256(f"similar-{suffix}-{index}".encode()).hexdigest(),
                source=IntakeSource.upload,
                uploaded_by_id=user_id,
            )
            db.add(similar_document)
            db.flush()
            db.add(Task(
                document_id=similar_document.id,
                scenario="person_card",
                profile="default",
                status=TaskStatus.needs_review,
                recognized={},
                values={},
                case_number="А77-1/2026",
            ))
        for index in range(46):
            case_packages.create_once(
                db,
                user_id=user_id,
                request_key=uuid.uuid4().hex * 2,
                title=f"Synthetic browser paging {suffix[:8]} {index:02d}",
                case_number="",
            )
        db.commit()
    return task_id, next_task_id, operation_id


def seed_failed_ocr_retry_parent(
    user_id: int, operation_id: int | None = None,
) -> tuple[int, int, str, int]:
    """Create a real synthetic upload receipt and a fenced local OCR failure."""
    suffix = uuid.uuid4().hex
    filename = f"synthetic-retry-source-{suffix[:8]}.pdf"
    content = _synthetic_pdf(f"Synthetic OCR retry source {suffix}")
    with SessionLocal() as db:
        if operation_id is None:
            operation = IntakeOperation(
                user_id=user_id,
                idempotency_key=uuid.uuid4().hex * 2,
                manifest_sha256=tasks.intake_manifest(
                    IntakeSource.upload.value, [hashlib.sha256(content).hexdigest()]
                ),
                source_metadata_sha256=tasks.intake_source_metadata_manifest([filename]),
            )
            db.add(operation)
            db.flush()
            item_index = 0
        else:
            operation = db.get(IntakeOperation, operation_id)
            if operation is None:
                raise AssertionError("Synthetic retry parent operation disappeared")
            max_item_index = db.scalar(
                select(func.max(IntakeItem.item_index)).where(
                    IntakeItem.operation_id == operation_id,
                )
            )
            item_index = 0 if max_item_index is None else int(max_item_index) + 1
        document = tasks.store_document(
            db, filename, content, IntakeSource.upload, user_id
        )
        item = tasks.create_intake_item(
            db,
            operation_id=operation.id,
            item_index=item_index,
            document=document,
            filename=filename,
            source=IntakeSource.upload,
            received_by_id=user_id,
        )
        task = tasks.create_task(
            db,
            document,
            user_id=user_id,
            scenario="person_card",
            intake_operation_id=operation.id,
            intake_item_id=item.id,
        )
        claim = leases.claim_ocr(db, task.id)
        if claim is None or not leases.fail_ocr(
            db,
            claim,
            "SyntheticTransientOCRFailure",
            employee_message="Synthetic OCR failure for retry browser check",
        ):
            raise AssertionError("Synthetic OCR lease did not reach its confirmed failure state")
        witness_id = db.scalar(
            select(TaskStatusHistory.id)
            .where(TaskStatusHistory.task_id == task.id)
            .order_by(TaskStatusHistory.id.desc())
            .limit(1)
        )
        task_id = task.id
        db.commit()
    return task_id, int(witness_id), filename, operation.id


def _synthetic_pdf(label: str) -> bytes:
    safe_label = label.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 18 Tf 72 720 Td ({safe_label}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    result = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, body in enumerate(objects, 1):
        offsets.append(len(result))
        result.extend(f"{index} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_offset = len(result)
    result.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    result.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(result)


def _synthetic_extract_docx() -> bytes:
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""")
        archive.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>""")
        archive.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>Выписка из протокола № 3 от 11.02.2026 г.</w:t></w:r></w:p>
    <w:p><w:r><w:t>Синтетическое дело А99-321/2026</w:t></w:r></w:p>
  </w:body>
</w:document>""")
    return output.getvalue()


def verify_court_document_package(page, base: str, user_id: int, debtor_card_id: int) -> bool:
    with SessionLocal() as db:
        draft = AssignmentDraft(
            debtor_card_id=debtor_card_id, case_number="А99-321/2026",
            values={"case_date": "10.02.2026", "arbitration_court": "Арбитражный суд Учебной области",
                    "outgoing_number": "synthetic-outgoing", "protocol_number": "3",
                    "protocol_item_number": "2", "protocol_date": "11.02.2026",
                    "practitioner": "Синтетический Управляющий", "practitioner_reference": "synthetic-practitioner",
                    "workflow_mode": "normal", "workflow_region": "krasnodar"},
            created_by_id=user_id, updated_by_id=user_id,
        )
        db.add(draft)
        db.flush()
        assignment_id = draft.id
        db.commit()
    page.goto(f"{base}/assignments/{assignment_id}")
    package_link = page.get_by_role("link", name="Открыть комплект")
    expect(package_link).to_be_in_viewport(ratio=1)
    package_link.click()
    package_url = page.url
    expect(page.get_by_role("heading", name="Комплект для суда")).to_be_visible()
    assert page.request.get(package_url + "/download").status == 409
    page.goto(f"{base}/assignment-workdays?day=2026-02-11")
    requested = []

    def receive_day_forms(route):
        forms = route.request.post_data_json["forms"]
        requested.extend(form["kind"] for form in forms)
        route.fulfill(json={"loaded": requested, "errors": {}})

    daily_sro_url = package_url + "/from-sro?workday=1"
    page.route(daily_sro_url, receive_day_forms)
    page.get_by_role("checkbox", name="Получить документы по делу А99-321/2026").check()
    page.get_by_role("button", name="Получить выписки и письма из СРОАрбитр").click()
    expect(page.get_by_text("Получено файлов: 2.", exact=False)).to_be_visible()
    assert requested == ["extract", "cover_krasnodar"]
    page.unroute(daily_sro_url, receive_day_forms)
    page.goto(package_url)
    file_picker = page.locator("#court-package-files")
    file_picker.set_input_files({
        "name": "Выписка из протокола_ОТКАЗ.pdf", "mimeType": "application/pdf",
        "buffer": _synthetic_pdf("Refusal extract A99-321/2026"),
    })
    expect(page.locator("#court-package-type-0")).to_have_value("")
    expect(page.get_by_role("button", name="Загрузить выбранные файлы")).to_be_disabled()
    names = ("Выписка из протокола_Кандидатура",
             "Сопроводительное письмо_КРАСНОДАР+ДАГЕСТАН+АРХАНГЕЛЬСК",
             "Информация о соответствии", "согласие")
    checked_pdfs = [_synthetic_pdf(f"Synthetic court document {index} A99-321/2026") for index in range(len(names))]
    uploads = [{"name": f"{name}.pdf", "mimeType": "application/pdf", "buffer": pdf}
               for name, pdf in zip(names, checked_pdfs)]
    writer = _soffice()
    if not writer and os.environ.get("GITHUB_ACTIONS") == "true":
        raise RuntimeError("The GitHub verification workflow requires LibreOffice Writer for DOCX review.")
    docx = _synthetic_extract_docx() if writer else None
    if docx:
        uploads[0] = {"name": f"{names[0]}.docx", "mimeType": DOCX_MIME, "buffer": docx}
    file_picker.set_input_files(uploads)
    page.get_by_role("button", name="Загрузить выбранные файлы").click()
    expect(page.get_by_text("На сверке", exact=True)).to_have_count(4)
    expect(page.get_by_role("link", name="Скачать PDF", exact=True)).to_have_count(4)
    assert page.request.get(package_url + "/download?forms_only=1").status == 409
    if docx:
        with page.expect_download() as downloaded:
            page.get_by_role("link", name="Скачать DOCX", exact=True).click()
        assert downloaded.value.path().read_bytes() == docx
    page.get_by_role("link", name="Выписка из протокола").click()
    for kind in ("extract", "cover_krasnodar", "eligibility", "consent"):
        page.wait_for_url(f"**/documents/{kind}")
        expect(page.get_by_text("Страница 1 из 1", exact=True)).to_be_visible()
        if kind == "extract" and docx:
            expect(page.get_by_text("Текст PDF содержит номер текущего дела.", exact=False)).to_be_visible()
        if kind == "consent":
            today = office_date()
            future_signature = (today + timedelta(days=2)).isoformat()
            expiry = (today + timedelta(days=30)).isoformat()
            page.get_by_label("Дата подписания").fill(future_signature)
            page.get_by_label("Действует по, если срок указан").fill(expiry)
            page.get_by_role("checkbox").check()
            with page.expect_navigation() as failure:
                page.get_by_role("button", name="Подтвердить сверку").click()
            assert failure.value.status == 422
            expect(page.get_by_role("alert")).to_contain_text("согласие, действующее на сегодня")
            expect(page.get_by_label("Дата подписания")).to_have_value(future_signature)
            expect(page.get_by_label("Действует по, если срок указан")).to_have_value(expiry)
            expect(page.get_by_role("checkbox")).to_be_checked()
            assert page.request.get(package_url + "/download").status == 409
            assert page.request.get(package_url + "/download?forms_only=1").status == 200
            page.get_by_label("Дата подписания").fill(today.isoformat())
        page.get_by_role("checkbox").check()
        page.get_by_role("button", name="Подтвердить сверку").click()
        expect(page.get_by_text("Документ проверен", exact=False)).to_be_visible()
        if kind == "extract" and docx:
            original_url = page.get_by_role("link", name="Скачать исходный DOCX").get_attribute("href")
            pdf_url = page.get_by_role("link", name="Скачать PDF", exact=True).get_attribute("href")
            assert page.request.get(original_url).body() == docx
            checked_pdfs[0] = page.request.get(pdf_url).body()
            assert checked_pdfs[0].startswith(b"%PDF-")
        if kind != "consent":
            page.get_by_role("link", name="Сверить следующий PDF").click()
    original_link = page.get_by_role("link", name="Скачать PDF", exact=True)
    reviewed_href = original_link.get_attribute("href")
    page.get_by_label("Файл документа").set_input_files({
        "name": "Тот же оригинал.pdf", "mimeType": "application/pdf", "buffer": checked_pdfs[-1],
    })
    page.get_by_role("button", name="Загрузить и открыть PDF").click()
    expect(page.get_by_text("Документ проверен", exact=False)).to_be_visible()
    expect(original_link).to_have_attribute("href", reviewed_href)
    with page.expect_download() as downloaded:
        page.get_by_role("link", name="Скачать комплект ZIP").click()
    assert downloaded.value.suggested_filename == f"Дело А99-321-2026 - акт 10.02.2026 - комплект {assignment_id}.zip"
    with ZipFile(downloaded.value.path()) as archive:
        assert [archive.read(name) for name in archive.namelist()] == checked_pdfs

    page.goto(package_url)
    with page.expect_download() as downloaded:
        page.get_by_role("link", name="Скачать три формы СРО в ZIP").click()
    with ZipFile(downloaded.value.path()) as archive:
        assert [archive.read(name) for name in archive.namelist()] == checked_pdfs[:3]
    page.goto(f"{base}/assignment-workdays?day=2026-02-11")
    expect(page.get_by_role("heading", name="Документы за день")).to_be_visible()
    expect(page.locator("#save-workday-folder")).to_have_count(0)
    with page.expect_download() as downloaded:
        page.get_by_role("link", name="Создать протокол DOCX").click()
    with ZipFile(downloaded.value.path()) as protocol:
        body = protocol.read("word/document.xml").decode("utf-8")
        assert "ПРОЕКТ ПРОТОКОЛА" in body and "А99-321/2026" in body
    with page.expect_download() as downloaded:
        page.get_by_role("link", name="Скачать документы за день в ZIP").click()
    with ZipFile(downloaded.value.path()) as archive:
        paths = archive.namelist()
        assert len(paths) == 4 and all("/" not in path for path in paths)
        assert len([path for path in paths if path.startswith("ПРОТОКОЛ")]) == 1
        assert sorted(archive.read(path) for path in paths if not path.startswith("ПРОТОКОЛ")) == sorted(
            [docx or checked_pdfs[0], *checked_pdfs[1:3]]
        )

    page.get_by_label("Дата протокола").fill("2026-02-12")
    page.get_by_role("button", name="Открыть день").click()
    expect(page.get_by_role("link", name="Создать протокол DOCX")).to_have_count(0)
    expect(page.get_by_role("link", name="Скачать документы за день в ZIP")).to_have_count(0)

    page.goto(package_url)
    upload_requests = []

    def drop_upload_response(route):
        upload_requests.append(urlsplit(route.request.url).path)
        response = route.fetch(max_redirects=0)
        assert response.status == 303
        route.abort("failed")

    upload_urls = f"**/assignments/{assignment_id}/documents/*/upload"
    page.route(upload_urls, drop_upload_response)
    file_picker.set_input_files(uploads[:2])
    page.locator("#court-package-type-0").select_option("extract")
    page.locator("#court-package-type-1").select_option("cover_krasnodar")
    page.get_by_role("button", name="Загрузить выбранные файлы").click()
    reopen = page.get_by_role("link", name="Обновить комплект")
    expect(reopen).to_be_visible()
    assert upload_requests == [f"/assignments/{assignment_id}/documents/extract/upload"]
    expect(page.get_by_text("Не удалось подтвердить загрузку.", exact=False)).to_be_visible()
    reopen.click()
    expect(page.get_by_text("4 из 4 проверено")).to_be_visible()
    page.unroute(upload_urls, drop_upload_response)
    return bool(docx)


def _write_synthetic_stored_pdf(content: bytes) -> Path:
    digest = hashlib.sha256(content).hexdigest()
    path = settings.upload_dir / f"{digest}.pdf"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)
    return path


def seed_assignment_evidence(
    user_id: int, source_task_id: int, package_id: int, created_paths: list[Path]
) -> tuple[int, int, int]:
    """Create two safe, readable synthetic acts and linked internal drafts."""
    source_bytes = _synthetic_pdf(f"synthetic original court act {uuid.uuid4().hex}")
    second_bytes = _synthetic_pdf(f"synthetic later court act {uuid.uuid4().hex}")
    source_path = _write_synthetic_stored_pdf(source_bytes)
    created_paths.append(source_path)
    second_path = _write_synthetic_stored_pdf(second_bytes)
    created_paths.append(second_path)
    with SessionLocal() as db:
        source_task = db.get(Task, source_task_id)
        source_item = db.get(IntakeItem, source_task.intake_item_id)
        source_document = db.get(Document, source_task.document_id)
        source_document.stored_path = str(source_path)
        source_document.content_hash = hashlib.sha256(source_bytes).hexdigest()

        suffix = uuid.uuid4().hex
        operation = IntakeOperation(
            user_id=user_id,
            idempotency_key=uuid.uuid4().hex * 2,
            manifest_sha256=hashlib.sha256(f"assignment-evidence-{suffix}".encode()).hexdigest(),
        )
        db.add(operation)
        db.flush()
        later_filename = f"renamed-later-act-{suffix[:8]}.pdf"
        later_document = Document(
            filename="synthetic-later-act.pdf",
            stored_path=str(second_path),
            content_hash=hashlib.sha256(second_bytes).hexdigest(),
            source=IntakeSource.upload,
            uploaded_by_id=user_id,
        )
        db.add(later_document)
        db.flush()
        later_item = IntakeItem(
            operation_id=operation.id,
            item_index=0,
            document_id=later_document.id,
            filename=later_filename,
            source=IntakeSource.upload,
            received_by_id=user_id,
        )
        db.add(later_item)
        db.flush()
        later_task = Task(
            document_id=later_document.id,
            scenario="person_card",
            profile="default",
            status=TaskStatus.needs_review,
            recognized={},
            values={},
            case_number=source_task.case_number,
            intake_operation_id=operation.id,
            intake_item_id=later_item.id,
        )
        db.add(later_task)
        db.flush()
        later_task_id = later_task.id
        case_packages.set_task_membership(
            db, package_id=package_id, task_id=later_task_id,
            actor_id=user_id, included=True, expected_event_id=0,
        )
        card = DebtorCardDraft(
            entity_kind="person",
            display_name="Синтетический Должник Для Сверки",
            preparation_state="reviewed",
            values={},
            source_task_id=source_task_id,
            created_by_id=user_id,
            updated_by_id=user_id,
        )
        db.add(card)
        db.flush()
        assignment = AssignmentDraft(
            debtor_card_id=card.id,
            source_task_id=source_task_id,
            case_number=source_task.case_number,
            status="draft",
            values={"comments": "Сохранённый комментарий"},
            created_by_id=user_id,
            updated_by_id=user_id,
        )
        manual_assignment = AssignmentDraft(
            debtor_card_id=card.id,
            source_task_id=None,
            case_number=source_task.case_number,
            status="draft",
            values={},
            created_by_id=user_id,
            updated_by_id=user_id,
        )
        db.add_all([assignment, manual_assignment])
        db.flush()
        assignment_id, manual_assignment_id = assignment.id, manual_assignment.id
        db.commit()
    return assignment_id, manual_assignment_id, later_task_id


def seed_revision_history_card(user_id: int) -> int:
    suffix = uuid.uuid4().hex[:8]
    values = {
        name: {"value": "", "source": "employee", "confidence": 1.0}
        for name in assignments.ENTITY_CARD_FIELDS["person"]
    }
    values.update({
        "last_name": {"value": f"Историческая{suffix}", "source": "employee", "confidence": 1.0},
        "first_name": {"value": "Анна", "source": "employee", "confidence": 1.0},
        "address": {"value": "Первоначальный адрес", "source": "employee", "confidence": 1.0},
    })
    with SessionLocal() as db:
        card = DebtorCardDraft(
            entity_kind="person",
            display_name=f"Историческая{suffix} Анна",
            inn=None,
            preparation_state="draft",
            values=values,
            source_task_id=None,
            created_by_id=user_id,
            updated_by_id=user_id,
        )
        db.add(card)
        db.flush()
        card_id = card.id
        db.commit()
    return card_id


def seed_history_operations(user_id: int, count: int = 50) -> list[tuple[int, int]]:
    operations = []
    with SessionLocal() as db:
        for index in range(count):
            suffix = uuid.uuid4().hex
            operation = IntakeOperation(
                user_id=user_id,
                idempotency_key=uuid.uuid4().hex * 2,
                manifest_sha256=hashlib.sha256(f"history-{suffix}".encode()).hexdigest(),
            )
            db.add(operation)
            db.flush()
            filename = f"synthetic-recovery-{index:02d}.pdf"
            document = Document(
                filename=filename,
                stored_path=f"/tmp/{suffix}.pdf",
                content_hash=hashlib.sha256(f"history-document-{suffix}".encode()).hexdigest(),
                # Exercise both source orders in the same paginated UI fixture:
                # the first row has a KAD receipt; the newest row has a batch
                # receipt for bytes whose canonical document source is KAD.
                source=(
                    IntakeSource.kad
                    if index in (0, count - 1)
                    else IntakeSource.batch
                ),
                uploaded_by_id=user_id,
            )
            db.add(document)
            db.flush()
            occurrence = IntakeItem(
                operation_id=operation.id,
                item_index=0,
                document_id=document.id,
                filename=filename,
                source=IntakeSource.kad if index == 0 else IntakeSource.batch,
                received_by_id=user_id,
            )
            db.add(occurrence)
            db.flush()
            task = Task(
                document_id=document.id,
                scenario="person_card",
                profile="default",
                status=(TaskStatus.new if index == count - 1 else
                        (TaskStatus.failed if index % 2 else TaskStatus.needs_review)),
                recognized={},
                values={},
                intake_operation_id=operation.id,
                intake_item_id=occurrence.id,
            )
            db.add(task)
            db.flush()
            operations.append((operation.id, task.id))
        db.commit()
    return operations


def simulate_lost_ocr_delivery(task_id: int, operation_id: int) -> None:
    """Enqueue a synthetic OCR job, then remove only that job as a Redis-loss drill."""
    verify_disposable_redis(settings.redis_url)
    with SessionLocal() as db:
        intent_id = outbox.create_intake_intent(
            db, task_id=task_id, operation_id=operation_id, job_kind="ocr"
        )
        db.commit()
    with SessionLocal() as db:
        outbox.dispatch_required(db, intent_id)

    matching = [
        job for job in Job.fetch_many(ocr_queue.get_job_ids(), connection=ocr_queue.connection)
        if job is not None
        and job.func_name == "app.workers.jobs.recognize"
        and job.args == (task_id,)
    ]
    if len(matching) != 1:
        raise AssertionError("Expected exactly one synthetic OCR delivery before Redis-loss drill")
    matching[0].delete(remove_from_queue=True)
    with SessionLocal() as db:
        if db.get(Task, task_id).status != TaskStatus.new:
            raise AssertionError("Redis-loss drill changed the accepted task state")
        if db.get(JobOutbox, intent_id) is not None:
            raise AssertionError("Redis-loss drill unexpectedly retained the confirmed delivery intent")


def seed_browser_membership_history(package_id: int, task_id: int, user_id: int) -> None:
    with SessionLocal() as db:
        expected_event_id = 0
        for _ in range(26):
            case_packages.set_task_membership(
                db,
                package_id=package_id,
                task_id=task_id,
                actor_id=user_id,
                included=True,
                expected_event_id=expected_event_id,
            )
            expected_event_id = db.scalar(
                select(func.max(CasePackageTaskEvent.id)).where(
                    CasePackageTaskEvent.case_package_id == package_id,
                    CasePackageTaskEvent.task_id == task_id,
                )
            ) or 0
            case_packages.set_task_membership(
                db,
                package_id=package_id,
                task_id=task_id,
                actor_id=user_id,
                included=False,
                expected_event_id=expected_event_id,
            )
            expected_event_id = db.scalar(
                select(func.max(CasePackageTaskEvent.id)).where(
                    CasePackageTaskEvent.case_package_id == package_id,
                    CasePackageTaskEvent.task_id == task_id,
                )
            ) or 0
        db.commit()


def create_package_through_ui(page, title: str, case_number: str) -> int:
    page.goto(page.url.split("/case-packages")[0] + "/case-packages", wait_until="networkidle")
    page.get_by_role("link", name="Создать папку").click()
    page.wait_for_url("**/case-packages/new")
    page.locator('input[name="title"]').fill(title)
    page.locator('input[name="case_number"]').fill(case_number)
    page.get_by_role("button", name="Создать папку").click()
    page.wait_for_url("**/case-packages/*?created=1")
    return int(urlsplit(page.url).path.rsplit("/", 1)[1])


def write_synthetic_multipage_tiff(path: Path) -> None:
    face = ImageFont.truetype(str(synthetic_cyrillic_font_path()), 58)
    cover = Image.new("L", (1500, 2000), "white")
    ImageDraw.Draw(cover).text((90, 180), "Сопроводительное письмо", font=face, fill="black")
    blank = Image.new("L", (1500, 2000), "white")
    act = Image.new("L", (1500, 2000), "white")
    draw = ImageDraw.Draw(act)
    for y, line in enumerate((
        "ОПРЕДЕЛЕНИЕ 14 августа 2026 года",
        "Дело № А41-61776/2026",
        "Должник: Иванов Иван Иванович",
        "ИНН 772881234508",
    )):
        draw.text((90, 180 + y * 110), line, font=face, fill="black")
    try:
        cover.save(
            path,
            format="TIFF",
            save_all=True,
            append_images=[blank, act],
            compression="tiff_deflate",
        )
    finally:
        cover.close()
        blank.close()
        act.close()


def run_offline_worker(worker: Worker) -> None:
    # Exercise real local OCR in the forked worker without using live credentials.
    with patch.object(jobs, "_office_deepseek", side_effect=jobs.DeepSeekUnavailable("transport")):
        worker.work(burst=True, with_scheduler=False, logging_level="WARNING")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()

    assert_disposable_postgres()
    if (
        os.environ.get("SRO_CASE_PACKAGE_TEST_DATABASE") != "1"
        or os.environ.get("APP_DEBUG") != "1"
    ):
        raise SystemExit("Refusing browser check outside the marked case-package test database")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    cookie, user_id = make_signed_cookie()
    revision_editor_cookie, revision_editor_id = make_signed_cookie(
        login=f"synthetic-revision-editor-{uuid.uuid4().hex}",
        full_name="Synthetic Revision Editor Two",
    )
    revision_card_id = seed_revision_history_card(user_id)
    observer_cookie, observer_id = make_signed_cookie(
        login=f"synthetic-intake-history-observer-{uuid.uuid4().hex}",
        full_name="Synthetic Intake History Observer",
    )
    task_id, next_review_task_id, review_operation_id = seed_browser_inputs(user_id)
    retry_parent_id, retry_failure_id, retry_filename, retry_operation_id = seed_failed_ocr_retry_parent(user_id)
    retry_parent_2_id, retry_failure_2_id, retry_filename_2, retry_operation_2_id = (
        seed_failed_ocr_retry_parent(user_id, retry_operation_id)
    )
    if retry_operation_2_id != retry_operation_id:
        raise AssertionError("Synthetic OCR retry receipts were not grouped in one upload operation")
    # Fifty upload/batch operations plus one KAD-only occurrence and the
    # original upload exercise both history pages and source filtering.
    recovery_operations = seed_history_operations(user_id, count=51)
    latest_recovery_operation_id, latest_recovery_task_id = recovery_operations[-1]
    simulate_lost_ocr_delivery(latest_recovery_task_id, latest_recovery_operation_id)
    with SessionLocal() as db:
        recovered_operation_id = db.get(Task, task_id).intake_operation_id
    process = start_app(base, args.log)
    evidence_paths: list[Path] = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
            context.route("**/*", allow_loopback)
            context.add_cookies([{"name": "session", "value": cookie, "url": base}])
            page = context.new_page()
            tiff_path = args.output.parent / f"synthetic-multipage-{uuid.uuid4().hex}.tiff"
            evidence_paths.append(tiff_path)
            write_synthetic_multipage_tiff(tiff_path)
            page.goto(base + "/debtors/intake", wait_until="networkidle")
            expect(page.locator("#kad-browser-status")).to_have_attribute("data-state", "unavailable")
            expect(page.locator("#document-files")).to_have_count(0)
            page.get_by_role("link", name="Общая загрузка", exact=True).click()
            page.locator("#document-files").set_input_files(str(tiff_path))
            page.get_by_role("button", name="Загрузить").click()
            results_link = page.locator(
                "#document-upload-status a[href*='open_document=1']"
            )
            try:
                results_link.click(timeout=30000)
            except PlaywrightTimeoutError as exc:
                status = page.locator("#document-upload-status").inner_text()[:240]
                raise AssertionError(f"Synthetic TIFF upload produced no results link: {status}") from exc
            page.wait_for_url("**/tasks/*?intake=*", timeout=30000)
            tiff_operation_id = int(parse_qs(urlsplit(page.url).query)["intake"][0])
            with SessionLocal() as db:
                if db.scalar(select(UploadTransportChunkReceipt.operation_id).where(
                    UploadTransportChunkReceipt.operation_id == tiff_operation_id,
                )) != tiff_operation_id:
                    raise AssertionError("Browser TIFF upload has no accepted chunk receipt")
                tiff_task_id = db.scalar(
                    select(Task.id)
                    .where(Task.intake_operation_id == tiff_operation_id)
                    .limit(1)
                )
            if tiff_task_id is None:
                raise AssertionError("Browser TIFF upload did not create its exact intake task")
            initial_tiff_preview_responses: list[tuple[int, str | None]] = []
            page.on(
                "response",
                lambda response: initial_tiff_preview_responses.append((
                    response.status,
                    response.headers.get("content-type"),
                )) if "/document/preview?page=1" in response.url else None,
            )
            page.goto(f"{base}/tasks/{tiff_task_id}", wait_until="domcontentloaded")
            progress_note = page.get_by_text("Поля появятся автоматически после распознавания.")
            review_case_input = page.locator('#review-form [name="case_number"]')
            expect(progress_note).to_be_visible()
            expect(review_case_input).to_be_disabled()
            tiff_worker = Worker(
                [ocr_queue],
                name="synthetic-multipage-tiff-browser-worker",
                connection=ocr_queue.connection,
            )
            run_offline_worker(tiff_worker)
            with SessionLocal() as db:
                tiff_task = db.get(Task, tiff_task_id)
                tiff_values = dict(tiff_task.recognized or {})
                tiff_status = tiff_task.status
            if (tiff_status != TaskStatus.needs_review
                    or tiff_values.get("_recognition_engine") != "local_fallback"
                    or (tiff_values.get("case_number") or {}).get("value") != "А41-61776/2026"
                    or (tiff_values.get("case_number") or {}).get("source_page") != 3
                    or (tiff_values.get("fio_raw") or {}).get("value") != "Иванов Иван Иванович"
                    or (tiff_values.get("inn") or {}).get("value") != "772881234508"):
                raise AssertionError(
                    "Uploaded TIFF did not produce the expected full-document review result: "
                    f"status={tiff_status.value}, "
                    f"case={(tiff_values.get('case_number') or {}).get('value')!r}, "
                    f"case_page={(tiff_values.get('case_number') or {}).get('source_page')!r}, "
                    f"fio={(tiff_values.get('fio_raw') or {}).get('value')!r}, "
                    f"inn={(tiff_values.get('inn') or {}).get('value')!r}"
                )
            expect(progress_note).to_be_hidden(timeout=15000)
            expect(review_case_input).to_be_enabled()
            expect(review_case_input).to_have_value("А41-61776/2026")
            tiff_source_hash = hashlib.sha256(tiff_path.read_bytes()).hexdigest()
            with SessionLocal() as db:
                tiff_task_before_preview = db.get(Task, tiff_task_id)
                tiff_preview_state_before = (
                    tiff_task_before_preview.status,
                    tiff_task_before_preview.updated_at,
                    dict(tiff_task_before_preview.values or {}),
                    int(db.scalar(select(func.count()).select_from(Event).where(
                        Event.task_id == tiff_task_id,
                    )) or 0),
                )
            unsaved_tiff_case = "А41-99999/2026"
            review_case_input.fill(unsaved_tiff_case)
            tiff_viewer = page.locator("[data-tiff-preview]")
            tiff_page_label = tiff_viewer.locator("[data-tiff-page-label]")
            tiff_image = tiff_viewer.locator("#source-image")
            tiff_text = tiff_viewer.locator("[data-source-text-layer]")
            tiff_page_label.wait_for(state="visible")
            try:
                expect_tiff_page_loaded(tiff_image, tiff_page_label, 1)
            except AssertionError as exc:
                raise AssertionError(
                    "Initial TIFF preview did not load; response status/media types: "
                    f"{initial_tiff_preview_responses}"
                ) from exc
            cover_word = tiff_text.get_by_text("письмо", exact=True)
            expect(cover_word).to_be_visible(timeout=20000)
            tiff_response_pages: list[str | None] = []
            page.on(
                "response",
                lambda response: tiff_response_pages.append(
                    response.headers.get("x-document-page")
                ) if ("/document/preview?page=" in response.url
                      and "x-document-frame" not in response.request.headers) else None,
            )
            next_tiff_page = tiff_viewer.locator('[data-tiff-page-step="1"]')
            second_page_url = f"{base}/tasks/{tiff_task_id}/document/preview?page=2"
            first_image_url = tiff_image.get_attribute("src")
            page.route(second_page_url, lambda route: route.fulfill(
                status=200,
                headers={"Content-Type": "image/png", "X-Document-Page-Count": "3"},
                body=b"invalid synthetic preview image",
            ), times=1)
            next_tiff_page.click()
            expect(tiff_viewer.locator("[data-tiff-page-notice]")).to_be_visible()
            expect_tiff_page_loaded(tiff_image, tiff_page_label, 1)
            expect(tiff_image).to_have_attribute("src", first_image_url)
            expect(cover_word).to_be_visible()
            retry_tiff = tiff_viewer.get_by_role("button", name="Повторить просмотр")
            retry_tiff.click()
            expect_tiff_page_loaded(tiff_image, tiff_page_label, 2)
            expect(retry_tiff).to_be_hidden()
            next_tiff_page.click()
            expect_tiff_page_loaded(tiff_image, tiff_page_label, 3)
            inn_word = tiff_text.get_by_text("772881234508", exact=True)
            expect(inn_word).to_be_visible(timeout=20000)
            expect(cover_word).to_have_count(0)
            inn_word.dblclick()
            page.keyboard.press("ControlOrMeta+C")
            if page.evaluate("navigator.clipboard.readText()") != "772881234508":
                raise AssertionError("Browser did not copy the selected source TIFF text")
            if (review_case_input.input_value() != unsaved_tiff_case
                    or tiff_viewer.locator('[data-tiff-page-step="-1"]').is_disabled()
                    or not next_tiff_page.is_disabled()):
                raise AssertionError("TIFF page navigation lost form input or exposed an invalid page")
            tiff_viewer.locator('[data-tiff-page-step="-1"]').click()
            expect_tiff_page_loaded(tiff_image, tiff_page_label, 2)
            expect(tiff_viewer.locator("[data-source-text-status]")).to_contain_text(
                "не удалось распознать текст для копирования", timeout=20000,
            )
            tiff_viewer.locator('[data-image-zoom="in"]').click()
            if ("scale(1.25)" not in tiff_viewer.locator('[data-source-image-stage]').get_attribute("style")
                    or tiff_viewer.locator('[data-image-zoom="reset"]').inner_text() != "125%"):
                raise AssertionError("TIFF viewer did not apply the existing zoom control")
            with SessionLocal() as db:
                tiff_task_after_preview = db.get(Task, tiff_task_id)
                tiff_preview_state_after = (
                    tiff_task_after_preview.status,
                    tiff_task_after_preview.updated_at,
                    dict(tiff_task_after_preview.values or {}),
                    int(db.scalar(select(func.count()).select_from(Event).where(
                        Event.task_id == tiff_task_id,
                    )) or 0),
                )
            if tiff_preview_state_after != tiff_preview_state_before:
                raise AssertionError("TIFF page viewing changed the task or its audit history")
            if tiff_response_pages[-3:] != ["2", "3", "2"]:
                raise AssertionError(f"Unexpected TIFF raster navigation: {tiff_response_pages}")
            if hashlib.sha256(tiff_path.read_bytes()).hexdigest() != tiff_source_hash:
                raise AssertionError("TIFF page viewing changed the original file")

            # Exercise the same viewer on both stale-save and explicit recovery
            # responses. Save remains a backend protocol regression path; the
            # staff UI exposes only Confirm for the review action.
            review_case_input.fill("А41-UNSAVED/2026")
            recovery_context = browser.new_context()
            recovery_context.route("**/*", allow_loopback)
            recovery_context.add_cookies([{"name": "session", "value": observer_cookie, "url": base}])
            recovery_page = recovery_context.new_page()
            recovery_page.goto(base + f"/tasks/{tiff_task_id}", wait_until="domcontentloaded")
            recovery_page.locator('#review-form [name="case_number"]').wait_for(state="visible")
            recovery_page.locator('#review-form [name="case_number"]').fill("А41-CURRENT/2026")
            with recovery_page.expect_response(
                lambda response: response.request.method == "POST"
                and urlsplit(response.url).path.endswith(f"/tasks/{tiff_task_id}/save")
            ) as current_tiff_save:
                submit_legacy_review_route(recovery_page, tiff_task_id, "save")
            if current_tiff_save.value.status != 303:
                raise AssertionError("Current employee did not save the TIFF task before stale recovery")
            recovery_page.wait_for_url(lambda url: urlsplit(url).path == f"/tasks/{tiff_task_id}")
            if recovery_page.locator('#review-form [name="case_number"]').input_value() != "А41-CURRENT/2026":
                raise AssertionError("Current TIFF task value was not saved before stale recovery")

            with page.expect_response(lambda response: response.status == 409) as stale_tiff_response:
                submit_legacy_review_route(page, tiff_task_id, "save")
            stale_response = stale_tiff_response.value
            stale_csp = stale_response.headers.get("content-security-policy", "")
            if "img-src 'self' blob:" not in stale_csp:
                raise AssertionError("Stale TIFF review response did not permit its local preview blob")
            stale_tiff_preview_responses: list[tuple[int, str | None]] = []
            page.on(
                "response",
                lambda response: stale_tiff_preview_responses.append((
                    response.status,
                    response.headers.get("content-type"),
                )) if "/document/preview?page=1" in response.url else None,
            )
            try:
                expect_tiff_page_loaded(
                    page.locator('[data-tiff-preview] #source-image'),
                    page.locator('[data-tiff-preview] [data-tiff-page-label]'),
                    1,
                )
            except AssertionError as exc:
                raise AssertionError(
                    "Stale TIFF preview did not load; response status/media types: "
                    f"{stale_tiff_preview_responses}"
                ) from exc

            with page.expect_response(
                lambda response: urlsplit(response.url).path.endswith(f"/tasks/{tiff_task_id}/review-recovery")
            ) as tiff_recovery_response:
                page.get_by_role("button", name="Сверить исправления с текущей версией").click()
            recovered_response = tiff_recovery_response.value
            recovery_csp = recovered_response.headers.get("content-security-policy", "")
            if "img-src 'self' blob:" not in recovery_csp:
                raise AssertionError("TIFF recovery response did not permit its local preview blob")
            page.wait_for_url(f"**/tasks/{tiff_task_id}/review-recovery")
            expect_tiff_page_loaded(
                page.locator('[data-tiff-preview] #source-image'),
                page.locator('[data-tiff-preview] [data-tiff-page-label]'),
                1,
            )
            if page.locator('#review-form [name="case_number"]').input_value() != "А41-CURRENT/2026":
                raise AssertionError("TIFF preview recovery changed the current saved case number")

            # Verify the current employee action on the OCR review form: the
            # one visible Confirm button creates the internal card.
            recovery_page.goto(base + f"/tasks/{tiff_task_id}", wait_until="domcontentloaded")
            recovery_page.locator('#review-form [name="case_number"]').wait_for(state="visible")
            with recovery_page.expect_response(
                lambda response: response.request.method == "POST"
                and urlsplit(response.url).path.endswith(
                    f"/tasks/{tiff_task_id}/approve-internal-card"
                )
            ) as tiff_confirm_response:
                recovery_page.get_by_role("button", name="Подтвердить только карточку", exact=True).click()
            if tiff_confirm_response.value.status != 303:
                raise AssertionError("Current review Confirm did not create the synthetic internal card")
            recovery_page.wait_for_url(re.compile(r".*/debtors/[0-9]+\?created=1$"))
            with SessionLocal() as db:
                confirmed_tiff_task = db.get(Task, tiff_task_id)
                confirmed_tiff_card = db.scalar(select(DebtorCardDraft).where(
                    DebtorCardDraft.source_task_id == tiff_task_id,
                ))
                if (confirmed_tiff_task.status != TaskStatus.approved
                        or confirmed_tiff_card is None
                        or confirmed_tiff_card.preparation_state != "reviewed"):
                    raise AssertionError("Current review Confirm did not persist task approval and its internal card")
            recovery_context.close()

            intentional_navigation_dialogs = []
            page.once("dialog", lambda dialog: (
                intentional_navigation_dialogs.append(dialog.type), dialog.accept()
            ))
            page.goto(base + f"/debtors/{revision_card_id}", wait_until="networkidle")
            if intentional_navigation_dialogs != ["beforeunload"]:
                raise AssertionError("Dirty TIFF recovery proposals were not explicitly guarded on navigation")
            page.locator('#debtor-edit-form [name="first_name"]').fill("Анна после правки первого сотрудника")
            if page.locator('#debtor-edit-form button[type="submit"]').all_text_contents() != [
                "Сохранить и выйти", "Создать назначение"
            ]:
                raise AssertionError("A manual draft without a source must expose only save and assignment")
            expect(page.locator('[data-sro-person-preview], #debtor-edit-form [value="preview"]')).to_have_count(0)
            page.get_by_role("button", name="Сохранить и выйти", exact=True).click()
            page.wait_for_url("**/debtors?registry=persons")
            page.goto(base + f"/debtors/{revision_card_id}", wait_until="networkidle")
            if page.locator('#debtor-edit-form [name="first_name"]').input_value() != "Анна после правки первого сотрудника":
                raise AssertionError("Closing the card did not autosave the first employee edit")

            revision_context = browser.new_context()
            revision_context.route("**/*", allow_loopback)
            revision_context.add_cookies([{
                "name": "session", "value": revision_editor_cookie, "url": base,
            }])
            revision_page = revision_context.new_page()
            revision_page.goto(base + f"/debtors/{revision_card_id}", wait_until="networkidle")
            revision_page.locator('#debtor-edit-form [name="address"]').fill(
                "Адрес после правки второго сотрудника"
            )
            revision_page.get_by_role("button", name="Сохранить и выйти", exact=True).click()
            revision_page.wait_for_url("**/debtors?registry=persons")
            revision_context.close()

            page.goto(base + f"/debtors/{revision_card_id}", wait_until="networkidle")
            page.locator('#debtor-edit-form [name="middle_name"]').fill("Несохранённое значение сотрудника")
            with SessionLocal() as db:
                revision_card_before_view = db.get(DebtorCardDraft, revision_card_id)
                revision_state_before_view = (
                    revision_card_before_view.version,
                    dict(revision_card_before_view.values),
                    int(db.scalar(select(func.count()).select_from(DebtorCardDraftRevision).where(
                        DebtorCardDraftRevision.debtor_card_id == revision_card_id,
                    )) or 0),
                    int(db.scalar(select(func.count()).select_from(Event)) or 0),
                )
            page.locator("summary").filter(has_text="История карточки").click()
            revision_two_link = page.locator(
                f'a[href$="/debtors/{revision_card_id}/revisions/2"]'
            )
            if revision_two_link.count() != 1:
                raise AssertionError("Shared debtor-card history omitted the first employee revision")
            with page.expect_popup() as revision_popup_info:
                revision_two_link.click()
            revision_two_page = revision_popup_info.value
            revision_two_page.wait_for_load_state("networkidle")
            revision_two_text = revision_two_page.locator("body").inner_text()
            if "Имя" not in revision_two_text or "Анна после правки первого сотрудника" not in revision_two_text:
                raise AssertionError("Revision detail omitted the exact first employee field change")
            if "Synthetic Bulk Benchmark" not in revision_two_page.locator(".revision-attribution").inner_text():
                raise AssertionError("Revision detail omitted the first employee's name")
            if page.locator('#debtor-edit-form [name="middle_name"]').input_value() != "Несохранённое значение сотрудника":
                raise AssertionError("Viewing a revision discarded the original tab's unsaved field")
            revision_two_page.close()

            revision_three_link = page.locator(
                f'a[href$="/debtors/{revision_card_id}/revisions/3"]'
            )
            with page.expect_popup() as revision_popup_info:
                revision_three_link.click()
            revision_three_page = revision_popup_info.value
            revision_three_page.wait_for_load_state("networkidle")
            revision_three_text = revision_three_page.locator("body").inner_text()
            if "Адрес" not in revision_three_text or "Адрес после правки второго сотрудника" not in revision_three_text:
                raise AssertionError("Revision detail omitted the exact second employee address change")
            if "Synthetic Revision Editor Two" not in revision_three_page.locator(".revision-attribution").inner_text():
                raise AssertionError("Revision detail omitted the second employee's name")
            revision_three_page.close()
            with SessionLocal() as db:
                revision_card_after_view = db.get(DebtorCardDraft, revision_card_id)
                revision_state_after_view = (
                    revision_card_after_view.version,
                    dict(revision_card_after_view.values),
                    int(db.scalar(select(func.count()).select_from(DebtorCardDraftRevision).where(
                        DebtorCardDraftRevision.debtor_card_id == revision_card_id,
                    )) or 0),
                    int(db.scalar(select(func.count()).select_from(Event)) or 0),
                )
                revision_two_row = db.scalar(select(DebtorCardDraftRevision).where(
                    DebtorCardDraftRevision.debtor_card_id == revision_card_id,
                    DebtorCardDraftRevision.revision == 2,
                ))
                revision_three_row = db.scalar(select(DebtorCardDraftRevision).where(
                    DebtorCardDraftRevision.debtor_card_id == revision_card_id,
                    DebtorCardDraftRevision.revision == 3,
                ))
                if revision_two_row.changed_by_id != user_id or revision_three_row.changed_by_id != revision_editor_id:
                    raise AssertionError("Revision actors did not match the two authenticated employees")
            if revision_state_after_view != revision_state_before_view:
                raise AssertionError("Viewing card history mutated the card, revision log, or audit events")
            page.goto(base + f"/debtors/{revision_card_id}/revisions/1", wait_until="networkidle")
            if "начальный снимок карточки: предыдущей версии нет" not in page.locator("body").inner_text():
                raise AssertionError("Initial card revision did not explain the missing previous snapshot")
            page.goto(
                f"{base}/intake-history/{retry_operation_id}/ocr-attempts",
                wait_until="networkidle",
            )
            if (retry_filename not in page.locator("body").inner_text()
                    or retry_filename_2 not in page.locator("body").inner_text()):
                raise AssertionError("OCR attempt history did not identify both exact source receipts")
            first_receipt = page.locator(f'section[aria-label="Поступление {retry_filename}"]')
            first_receipt.get_by_role("link", name="Открыть цепочку попыток OCR").click()
            page.wait_for_url("**/ocr-attempts/*")
            retry_button = page.get_by_role(
                "button", name=f"Повторить OCR для задания №{retry_parent_id}"
            )
            if retry_button.count() != 1:
                raise AssertionError("Shared OCR history did not expose one exact explicit retry action")
            retry_button.click()
            page.wait_for_url("**/tasks/*?ocr_retry=queued", timeout=30000)
            retry_child_id = int(urlsplit(page.url).path.rsplit("/", 1)[1])
            if retry_child_id == retry_parent_id:
                raise AssertionError("OCR retry reused the failed parent task")
            child_form = page.locator("#review-form")
            if child_form.count() != 1:
                raise AssertionError("OCR retry child did not open as an independent review task")

            repeated = page.request.post(
                f"{base}/tasks/{retry_parent_id}/retry-ocr",
                form={"failure_history_id": str(retry_failure_id)},
                headers={"Origin": base, "Referer": page.url},
                max_redirects=0,
            )
            repeated_location = repeated.headers.get("location", "")
            if repeated.status != 303 or f"/tasks/{retry_child_id}?" not in repeated_location:
                raise AssertionError(
                    "Retry replay did not return the same durable child task "
                    f"(status={repeated.status}, location={repeated_location!r})"
                )
            with SessionLocal() as db:
                retry_run = db.scalar(
                    select(OcrRetryRun).where(OcrRetryRun.parent_task_id == retry_parent_id)
                )
                parent_after_request = db.get(Task, retry_parent_id)
                retry_child = db.get(Task, retry_child_id)
                retry_child_events = int(db.scalar(
                    select(func.count()).select_from(Event).where(
                        Event.task_id == retry_child_id,
                        Event.kind == "created",
                    )
                ) or 0)
                retry_child_outbox = int(db.scalar(
                    select(func.count()).select_from(JobOutbox).where(
                        JobOutbox.task_id == retry_child_id,
                        JobOutbox.job_kind == "ocr",
                    )
                ) or 0)
            if (retry_run is None or retry_run.child_task_id != retry_child_id
                    or parent_after_request.status != TaskStatus.failed
                    or retry_child.status != TaskStatus.new
                    or retry_child.intake_item_id is not None
                    or retry_child.intake_operation_id is not None
                    or retry_child.recognized or retry_child.values
                    or retry_child.approved_by_id is not None
                    or retry_child_events != 1 or retry_child_outbox != 0):
                raise AssertionError("Retry child or parent changed outside the immutable lineage contract")
            queued_retry_jobs = [
                job for job in Job.fetch_many(ocr_queue.get_job_ids(), connection=ocr_queue.connection)
                if job is not None
                and job.func_name == "app.workers.jobs.recognize"
                and job.args == (retry_child_id,)
            ]
            if len(queued_retry_jobs) != 1:
                raise AssertionError("Retry did not produce exactly one confirmed OCR delivery")
            worker = Worker(
                [ocr_queue],
                name="synthetic-ocr-retry-browser-worker",
                connection=ocr_queue.connection,
            )
            run_offline_worker(worker)
            with SessionLocal() as db:
                completed_retry_child = db.get(Task, retry_child_id)
                parent_after_ocr = db.get(Task, retry_parent_id)
                retry_history = list(db.scalars(
                    select(TaskStatusHistory)
                    .where(TaskStatusHistory.task_id == retry_parent_id)
                    .order_by(TaskStatusHistory.id)
                ))
                completed_events = list(db.scalars(
                    select(Event.kind).where(Event.task_id == retry_child_id)
                ))
            if (completed_retry_child.status != TaskStatus.needs_review
                    or parent_after_ocr.status != TaskStatus.failed
                    or len(retry_history) != 2
                    or "ocr_claim_completed" not in completed_events):
                raise AssertionError("Fresh OCR worker did not successfully parse the original source")
            page.goto(f"{base}/tasks/{retry_child_id}", wait_until="domcontentloaded")
            page.locator("#review-form").wait_for(state="visible")
            if page.locator("#review-form").count() != 1:
                raise AssertionError("Successful OCR retry did not open the normal employee review form")
            receipt_history_link = page.get_by_role(
                "link", name="Открыть общую историю попыток OCR этого поступления"
            )
            if receipt_history_link.count() != 1:
                raise AssertionError("Retry review did not link back to its exact receipt history")
            receipt_history_url = urlsplit(receipt_history_link.get_attribute("href"))
            if (receipt_history_url.path !=
                    f"/intake-history/{retry_operation_id}/ocr-attempts/{retry_run.source_intake_item_id}"
                    or parse_qs(receipt_history_url.query).get("after")):
                raise AssertionError("Retry review history link did not preserve the exact source receipt")
            page.goto(
                f"{base}/intake-history/{retry_operation_id}/ocr-attempts",
                wait_until="networkidle",
            )
            page.locator(f'section[aria-label="Поступление {retry_filename}"]').get_by_role(
                "link", name="Открыть цепочку попыток OCR"
            ).click()
            page.wait_for_url("**/ocr-attempts/*")
            attempt_history = page.locator("body").inner_text()
            if (str(retry_parent_id) not in attempt_history
                    or str(retry_child_id) not in attempt_history
                    or "Попытки OCR" not in attempt_history):
                raise AssertionError("Shared OCR history did not retain the parent and child attempts")
            if page.get_by_role(
                "button", name=f"Повторить OCR для задания №{retry_parent_id}"
            ).count() != 0:
                raise AssertionError("History offered a duplicate retry from a parent with an existing child")
            if "повтор запросил Synthetic Bulk Benchmark" not in attempt_history:
                raise AssertionError("OCR history omitted the retry actor attribution")
            retry_observer_context = browser.new_context()
            retry_observer_context.route("**/*", allow_loopback)
            retry_observer_context.add_cookies([{"name": "session", "value": observer_cookie, "url": base}])
            retry_observer_page = retry_observer_context.new_page()
            retry_observer_page.goto(
                f"{base}/intake-history/{retry_operation_id}/ocr-attempts",
                wait_until="networkidle",
            )
            retry_observer_page.locator(
                f'section[aria-label="Поступление {retry_filename}"]'
            ).get_by_role("link", name="Открыть цепочку попыток OCR").click()
            retry_observer_page.wait_for_url("**/ocr-attempts/*")
            observer_attempt_history = retry_observer_page.locator("body").inner_text()
            if (retry_filename not in observer_attempt_history
                    or str(retry_child_id) not in observer_attempt_history
                    or "повтор запросил Synthetic Bulk Benchmark" not in observer_attempt_history):
                raise AssertionError("A second employee could not inspect the attributed retry chain")
            retry_observer_context.close()

            page.goto(
                f"{base}/intake-history/{retry_operation_id}/ocr-attempts",
                wait_until="networkidle",
            )
            second_receipt = page.locator(f'section[aria-label="Поступление {retry_filename_2}"]')
            second_receipt.get_by_role("link", name="Открыть цепочку попыток OCR").click()
            page.wait_for_url("**/ocr-attempts/*")
            retry_button_2 = page.get_by_role(
                "button", name=f"Повторить OCR для задания №{retry_parent_2_id}"
            )
            if retry_button_2.count() != 1:
                raise AssertionError("Second exact receipt did not expose its own explicit OCR retry")
            retry_button_2.click()
            page.wait_for_url("**/tasks/*?ocr_retry=queued", timeout=30000)
            retry_child_2_id = int(urlsplit(page.url).path.rsplit("/", 1)[1])
            worker = Worker(
                [ocr_queue],
                name="synthetic-ocr-retry-browser-worker-two",
                connection=ocr_queue.connection,
            )
            run_offline_worker(worker)
            with SessionLocal() as db:
                second_retry_run = db.scalar(
                    select(OcrRetryRun).where(OcrRetryRun.parent_task_id == retry_parent_2_id)
                )
                second_retry_child = db.get(Task, retry_child_2_id)
                second_retry_parent = db.get(Task, retry_parent_2_id)
            if (second_retry_run is None or second_retry_run.child_task_id != retry_child_2_id
                    or second_retry_child.status != TaskStatus.needs_review
                    or second_retry_parent.status != TaskStatus.failed):
                raise AssertionError("Second retry result did not preserve its own failed parent and review state")

            page.goto(
                f"{base}/intake-history/{retry_operation_id}/ocr-reviews",
                wait_until="networkidle",
            )
            retry_review_body = page.locator("body").inner_text()
            if (retry_filename not in retry_review_body
                    or retry_filename_2 not in retry_review_body
                    or "ожидают проверки: 2" not in retry_review_body.casefold()):
                raise AssertionError(
                    "Exact upload retry-review queue did not list both current results: "
                    f"{retry_review_body!r}"
                )
            retry_review_links = page.get_by_role("link", name="Открыть результат на проверку")
            if retry_review_links.count() != 2:
                raise AssertionError("Retry-review queue did not expose both review links")
            first_retry_review = retry_review_links.nth(0)
            first_retry_review_url = urlsplit(first_retry_review.get_attribute("href"))
            if (first_retry_review_url.path != f"/tasks/{retry_child_id}"
                    or parse_qs(first_retry_review_url.query) != {
                        "ocr_review_operation": [str(retry_operation_id)],
                    }):
                raise AssertionError("Retry-review queue did not link the first child to its exact operation")
            first_retry_review.click()
            page.wait_for_url(f"**/tasks/{retry_child_id}?ocr_review_operation={retry_operation_id}")

            retry_conflict_context = browser.new_context()
            retry_conflict_context.route("**/*", allow_loopback)
            retry_conflict_context.add_cookies([
                {"name": "session", "value": observer_cookie, "url": base},
            ])
            retry_conflict_page = retry_conflict_context.new_page()
            retry_conflict_page.goto(
                f"{base}/tasks/{retry_child_id}?ocr_review_operation={retry_operation_id}",
                wait_until="domcontentloaded",
            )
            retry_conflict_page.locator('#review-form [name="first_name"]').wait_for(state="visible")
            retry_conflict_page.locator('#review-form [name="first_name"]').fill(
                "Synthetic second employee retry review"
            )
            submit_legacy_review_route(retry_conflict_page, retry_child_id, "save")
            retry_conflict_page.wait_for_url(
                f"**/tasks/{retry_child_id}?ocr_review_operation={retry_operation_id}"
            )

            with page.expect_response(lambda response: response.status == 409):
                submit_legacy_review_route(
                    page, retry_child_id, "approve", continue_review=True,
                )
            if page.locator('input[name="ocr_review_operation"][value="' + str(retry_operation_id) + '"]').count() != 2:
                raise AssertionError("OCR review operation context was lost from the 409 recovery forms")
            page.get_by_role("button", name="Сверить исправления с текущей версией").click()
            page.wait_for_url(f"**/tasks/{retry_child_id}/review-recovery")
            expect(page.get_by_text("Актуальная версия загружена.", exact=False)).to_be_visible()
            if page.locator(
                '#review-form input[name="ocr_review_operation"][value="' + str(retry_operation_id) + '"]'
            ).count() != 1:
                raise AssertionError("Fresh review form dropped the exact OCR operation scope")
            if page.locator("#review-form").get_attribute("data-unsaved-initially-dirty") != "true":
                raise AssertionError("Stale retry-review proposals were not guarded after recovery")
            retry_recovery_dialogs = []
            page.on("dialog", lambda dialog: (
                retry_recovery_dialogs.append(dialog.type), dialog.accept()
            ))
            submit_legacy_review_route(
                page, retry_child_id, "approve", continue_review=True,
            )
            page.wait_for_url(f"**/tasks/{retry_child_2_id}?ocr_review_operation={retry_operation_id}")
            if page.locator('input[name="ocr_review_operation"][value="' + str(retry_operation_id) + '"]').count() != 1:
                raise AssertionError("Next retry result was opened outside its exact operation scope")
            submit_legacy_review_route(
                page, retry_child_2_id, "save", continue_review=True,
            )
            page.wait_for_url(f"**/intake-history/{retry_operation_id}/ocr-attempts")
            with SessionLocal() as db:
                first_parent_final = db.get(Task, retry_parent_id)
                second_parent_final = db.get(Task, retry_parent_2_id)
                first_child_final = db.get(Task, retry_child_id)
                second_child_final = db.get(Task, retry_child_2_id)
            if (first_parent_final.status != TaskStatus.failed
                    or second_parent_final.status != TaskStatus.failed
                    or first_child_final.status != TaskStatus.approved
                    or second_child_final.status != TaskStatus.needs_review):
                raise AssertionError("Retry review sequence changed a parent or skipped a remaining child")
            retry_conflict_page.close()
            retry_conflict_context.close()

            page.goto(base + "/debtors/intake", wait_until="domcontentloaded")
            page.get_by_role("navigation", name="Разделы").get_by_role("link", name="Папки дел", exact=True).click()
            page.wait_for_url("**/case-packages")
            page.get_by_role("link", name="Создать папку").click()
            page.wait_for_url("**/case-packages/new")
            page.locator('input[name="title"]').fill("Синтетическая папка Chromium")
            page.locator('input[name="case_number"]').fill("А00-SYNTHETIC/2026")
            page.get_by_role("button", name="Создать папку").click()
            page.wait_for_url("**/case-packages/*?created=1")
            package_id = int(urlsplit(page.url).path.rsplit("/", 1)[1])
            seed_browser_membership_history(package_id, task_id, user_id)
            page.goto(base + "/case-packages", wait_until="networkidle")
            page.locator('input[type="search"][name="q"]').fill("А00-SYNTHETIC/2026")
            page.get_by_role("button", name="Найти").click()
            page.wait_for_load_state("networkidle")
            package_link = page.get_by_role("link", name="Синтетическая папка Chromium")
            if package_link.count() != 1:
                raise AssertionError("Case package search did not find the title/number match")
            package_link.click()
            page.wait_for_url(f"**/case-packages/{package_id}")

            with SessionLocal() as db:
                task = db.get(Task, task_id)
                query = task.case_number
                source_filename = task.intake_item.filename
            page.locator('input[type="search"][name="q"]').fill(query)
            page.locator('section[aria-labelledby="add-package-document-heading"]').get_by_role(
                "button", name="Найти"
            ).click()
            page.wait_for_load_state("networkidle")
            candidate_section = page.locator('section[aria-labelledby="add-package-document-heading"]')
            row = candidate_section.locator("tbody tr").filter(has_text=source_filename)
            if row.count() != 1:
                raise AssertionError("Case-package search did not show the synthetic source occurrence")
            stale_add_url = row.locator("form").get_attribute("action")
            if not stale_add_url or source_filename not in row.inner_text():
                raise AssertionError("Candidate row omitted its occurrence filename or add action")
            row.get_by_role("button", name="Добавить").click()
            page.wait_for_load_state("networkidle")
            members_section = page.locator('section[aria-labelledby="package-documents-heading"]')
            if source_filename not in members_section.inner_text():
                raise AssertionError("Explicitly added source did not appear in the package")

            member = members_section.locator("tbody tr").filter(has_text=source_filename)
            member.locator("button", has_text="Убрать").click()
            page.wait_for_load_state("networkidle")
            history_section = page.locator('section[aria-labelledby="package-history-heading"]')
            history_text = history_section.inner_text()
            if "Удалён" not in history_text or source_filename not in history_text:
                raise AssertionError("Package membership history omitted its removal or source filename")
            page.goto(
                f"{base}/case-packages/{package_id}?{urlencode({'q': query, 'aq': 'synthetic-assignment'})}",
                wait_until="networkidle",
            )
            older_history = page.get_by_role("navigation", name="История состава папки").get_by_role(
                "link", name="Следующие события →"
            )
            if older_history.count() != 1:
                raise AssertionError("More than 50 membership events did not expose history pagination")
            preserved_history_query = parse_qs(urlsplit(older_history.get_attribute("href") or "").query)
            if preserved_history_query.get("q") != [query] or preserved_history_query.get("aq") != ["synthetic-assignment"]:
                raise AssertionError("Package history pagination dropped a concurrent document or assignment search")
            older_history.click()
            page.wait_for_url(
                lambda url: parse_qs(urlsplit(url).query).get("history_page") == ["2"]
            )
            if history_section.locator("tbody tr").count() < 1:
                raise AssertionError("The older membership-history page was empty")
            stale_response = page.request.post(
                urljoin(base + "/", stale_add_url),
                headers={"Origin": base, "Referer": page.url},
                max_redirects=0,
            )
            if stale_response.status != 303:
                raise AssertionError("A stale add replay was not redirected as a rejected transition")
            location = stale_response.headers.get("location", "")
            stale_notice = parse_qs(urlsplit(location).query).get("notice", [""])[0]
            if "Состав папки изменился" not in stale_notice:
                raise AssertionError("Stale replay did not explain that the package had changed")
            with SessionLocal() as db:
                if case_packages.current_membership_events(db, package_id):
                    raise AssertionError("Stale replay restored a removed package member")

            # Restore the explicit membership, then add the same task to a
            # second folder. A third folder deliberately keeps the same case
            # number without an explicit membership event.
            page.goto(base + f"/case-packages/{package_id}", wait_until="networkidle")
            with SessionLocal() as db:
                task = db.get(Task, task_id)
                query = task.case_number
            page.locator('input[type="search"][name="q"]').fill(query)
            page.locator('section[aria-labelledby="add-package-document-heading"]').get_by_role(
                "button", name="Найти"
            ).click()
            page.wait_for_load_state("networkidle")
            candidate_section = page.locator('section[aria-labelledby="add-package-document-heading"]')
            row = candidate_section.locator("tbody tr").filter(has_text=source_filename)
            row.get_by_role("button", name="Добавить").click()
            page.wait_for_load_state("networkidle")
            with SessionLocal() as db:
                if package_id not in {
                    package.id for package in case_packages.active_case_packages_for_task(db, task_id)
                }:
                    raise AssertionError("Re-adding the first package did not persist active membership")
            second_package_id = create_package_through_ui(
                page, "Вторая синтетическая папка Chromium", query
            )
            page.locator('input[type="search"][name="q"]').fill(query)
            page.locator('section[aria-labelledby="add-package-document-heading"]').get_by_role(
                "button", name="Найти"
            ).click()
            page.wait_for_load_state("networkidle")
            second_candidate_section = page.locator('section[aria-labelledby="add-package-document-heading"]')
            second_candidate_row = second_candidate_section.locator("tbody tr").filter(has_text=source_filename)
            second_candidate_row.get_by_role("button", name="Добавить").click()
            page.wait_for_load_state("networkidle")
            with SessionLocal() as db:
                active_ids = {
                    package.id for package in case_packages.active_case_packages_for_task(db, task_id)
                }
                if {package_id, second_package_id} - active_ids:
                    raise AssertionError(
                        "Adding the second package did not persist both active memberships: "
                        f"observed {sorted(active_ids)!r}"
                    )
            unlinked_package_id = create_package_through_ui(
                page, "Совпадающий номер без связи Chromium", query
            )

            assignment_id, manual_assignment_id, later_task_id = seed_assignment_evidence(
                user_id, task_id, second_package_id, evidence_paths
            )
            with SessionLocal() as db:
                manual_before_link = db.get(AssignmentDraft, manual_assignment_id)
                manual_revision_count_before = int(db.scalar(
                    select(func.count()).select_from(AssignmentDraftRevision).where(
                        AssignmentDraftRevision.assignment_draft_id == manual_assignment_id,
                    )
                ) or 0)
                manual_snapshot = (
                    manual_before_link.debtor_card_id,
                    manual_before_link.source_task_id,
                    manual_before_link.case_number,
                    manual_before_link.status,
                    dict(manual_before_link.values or {}),
                    manual_before_link.version,
                )
            page.goto(
                f"{base}/case-packages/{second_package_id}?{urlencode({'q': 'synthetic-task-filter'})}",
                wait_until="networkidle",
            )
            assignment_search = page.locator('input[type="search"][name="aq"]')
            if assignment_search.count() != 1:
                raise AssertionError("Case package did not expose an explicit existing-assignment search")
            assignment_search.fill(f"#{manual_assignment_id}")
            page.locator('section[aria-labelledby="add-package-assignment-heading"]').get_by_role(
                "button", name="Найти"
            ).click()
            page.wait_for_load_state("networkidle")
            assignment_search_state = parse_qs(urlsplit(page.url).query)
            if assignment_search_state.get("q") != ["synthetic-task-filter"] or assignment_search_state.get("aq") != [f"#{manual_assignment_id}"]:
                raise AssertionError("Assignment search discarded the parallel task filter")
            page.locator('section[aria-labelledby="add-package-document-heading"] input[name="q"]').fill(query)
            page.locator('section[aria-labelledby="add-package-document-heading"]').get_by_role(
                "button", name="Найти"
            ).click()
            page.wait_for_load_state("networkidle")
            task_search_state = parse_qs(urlsplit(page.url).query)
            if task_search_state.get("q") != [query] or task_search_state.get("aq") != [f"#{manual_assignment_id}"]:
                raise AssertionError("Document search discarded the parallel assignment filter")
            candidate_rows = page.locator(
                'section[aria-labelledby="add-package-assignment-heading"] tbody tr'
            )
            if candidate_rows.count() != 1 or f"Назначение {manual_assignment_id}" not in candidate_rows.inner_text():
                raise AssertionError("Exact assignment ID search did not isolate the selected draft")
            candidate_rows.get_by_role("button", name="Добавить").click()
            page.wait_for_url(
                lambda url: urlsplit(url).path == f"/case-packages/{second_package_id}"
                and bool(parse_qs(urlsplit(url).query).get("notice"))
            )
            add_state = parse_qs(urlsplit(page.url).query)
            if add_state.get("q") != [query] or add_state.get("aq") != [f"#{manual_assignment_id}"]:
                raise AssertionError("Adding an assignment discarded package search state")
            explicit_assignment_rows = page.locator(
                'section[aria-labelledby="package-assignments-heading"] tbody tr'
            )
            if (explicit_assignment_rows.count() != 1
                    or f"Назначение {manual_assignment_id}" not in explicit_assignment_rows.inner_text()):
                raise AssertionError("Explicit assignment membership was not shown independently")
            assignment_row_text = explicit_assignment_rows.inner_text()
            if "Черновик" not in assignment_row_text or "draft" in assignment_row_text:
                raise AssertionError("Assignment membership displayed an untranslated internal status")
            if f"Назначение {assignment_id}" in explicit_assignment_rows.inner_text():
                raise AssertionError("A task-linked assignment was inferred into explicit membership")
            with SessionLocal() as db:
                manual_after_link = db.get(AssignmentDraft, manual_assignment_id)
                explicit_event = db.scalar(select(CasePackageAssignmentEvent).where(
                    CasePackageAssignmentEvent.case_package_id == second_package_id,
                    CasePackageAssignmentEvent.assignment_draft_id == manual_assignment_id,
                ))
                source_assignment_events = int(db.scalar(
                    select(func.count()).select_from(CasePackageAssignmentEvent).where(
                        CasePackageAssignmentEvent.case_package_id == second_package_id,
                        CasePackageAssignmentEvent.assignment_draft_id == assignment_id,
                    )
                ) or 0)
                current_snapshot = (
                    manual_after_link.debtor_card_id,
                    manual_after_link.source_task_id,
                    manual_after_link.case_number,
                    manual_after_link.status,
                    dict(manual_after_link.values or {}),
                    manual_after_link.version,
                )
                if (explicit_event is None or explicit_event.action != "added"
                        or source_assignment_events != 0 or current_snapshot != manual_snapshot):
                    raise AssertionError("Assignment membership mutated the draft or inferred a source link")
            remove_assignment = explicit_assignment_rows.locator(
                f'form[action*="/assignments/{manual_assignment_id}/remove"]'
            )
            if remove_assignment.count() != 1:
                raise AssertionError("Explicit assignment member did not expose its remove action")
            remove_assignment.get_by_role("button", name="Убрать").click()
            page.wait_for_url(
                lambda url: urlsplit(url).path == f"/case-packages/{second_package_id}"
                and bool(parse_qs(urlsplit(url).query).get("notice"))
            )
            remove_state = parse_qs(urlsplit(page.url).query)
            if remove_state.get("q") != [query] or remove_state.get("aq") != [f"#{manual_assignment_id}"]:
                raise AssertionError("Removing an assignment discarded package search state")
            if page.locator(
                'section[aria-labelledby="package-assignments-heading"] tbody tr'
            ).count() != 0:
                raise AssertionError("Removed assignment remained in current package membership")
            with SessionLocal() as db:
                assignment_events = db.scalars(
                    select(CasePackageAssignmentEvent)
                    .where(
                        CasePackageAssignmentEvent.case_package_id == second_package_id,
                        CasePackageAssignmentEvent.assignment_draft_id == manual_assignment_id,
                    )
                    .order_by(CasePackageAssignmentEvent.id)
                ).all()
                if [(event.action, event.actor_id) for event in assignment_events] != [
                    ("added", user_id), ("removed", user_id)
                ]:
                    raise AssertionError("Assignment membership did not retain actor-attributed history")
            page.goto(base + f"/assignments/{manual_assignment_id}", wait_until="networkidle")
            expect(page.locator("#assignment-edit-form")).to_be_visible()
            if page.locator('.assignment-package-evidence, #assignment-package-select').count():
                raise AssertionError("Removed assignment remained linked to a case package")
            page.goto(base + f"/case-packages/{second_package_id}", wait_until="networkidle")
            page.locator('input[type="search"][name="aq"]').fill(f"#{manual_assignment_id}")
            page.locator('section[aria-labelledby="add-package-assignment-heading"]').get_by_role(
                "button", name="Найти"
            ).click()
            page.wait_for_load_state("networkidle")
            page.locator(
                'section[aria-labelledby="add-package-assignment-heading"] tbody tr'
            ).get_by_role("button", name="Добавить").click()
            page.wait_for_url(
                lambda url: urlsplit(url).path == f"/case-packages/{second_package_id}"
                and bool(parse_qs(urlsplit(url).query).get("notice"))
            )
            if page.locator(
                'section[aria-labelledby="package-assignments-heading"] tbody tr'
            ).count() != 1:
                raise AssertionError("Re-adding the assignment did not restore one active explicit link")
            with SessionLocal() as db:
                assignment_event_count = int(db.scalar(
                    select(func.count()).select_from(CasePackageAssignmentEvent).where(
                        CasePackageAssignmentEvent.case_package_id == second_package_id,
                        CasePackageAssignmentEvent.assignment_draft_id == manual_assignment_id,
                    )
                ) or 0)
            if assignment_event_count != 3:
                raise AssertionError("Assignment membership history did not retain re-add as a separate event")
            page.goto(base + f"/assignments/{manual_assignment_id}", wait_until="networkidle")
            expect(page.locator("#assignment-package-select")).to_be_hidden()
            page.get_by_text("Задания и папки дела", exact=True).click()
            package_selector = page.locator("#assignment-package-select")
            if package_selector.count() != 1:
                raise AssertionError("Explicitly included manual assignment did not expose package document review")
            package_selector.select_option(str(second_package_id))
            task_selector = page.locator("#assignment-package-task-select")
            expect(task_selector.locator(f'option[value="{task_id}"]')).to_have_count(1)
            task_selector.select_option(str(task_id))
            page.locator('#assignment-edit-form [name="case_number"]').fill(
                "UNSAVED-MANUAL-PACKAGE-CHECK"
            )
            page.locator("#assignment-package-show-document").click()
            expect(page.locator("#assignment-package-preview")).to_be_visible()
            if page.locator('#assignment-edit-form [name="case_number"]').input_value() != "UNSAVED-MANUAL-PACKAGE-CHECK":
                raise AssertionError("Reviewing a package document discarded unsaved manual assignment input")
            package_preview_path = page.locator("#assignment-package-preview").get_attribute("src")
            package_download_path = page.locator("#assignment-package-download").get_attribute("href")
            if package_preview_path != f"/tasks/{task_id}/document/preview" or package_download_path != f"/tasks/{task_id}/document":
                raise AssertionError("Manual assignment did not open the exact selected task through private document routes")
            package_preview_response = page.request.get(base + package_preview_path)
            if package_preview_response.status != 200 or not package_preview_response.body().startswith(b"%PDF-"):
                raise AssertionError("Selected package document did not load through the existing private preview route")
            with SessionLocal() as db:
                package_assignment = db.get(AssignmentDraft, manual_assignment_id)
                package_revision_count = int(db.scalar(
                    select(func.count()).select_from(AssignmentDraftRevision).where(
                        AssignmentDraftRevision.assignment_draft_id == manual_assignment_id,
                    )
                ) or 0)
                if package_assignment.version != manual_snapshot[-1] or package_revision_count != manual_revision_count_before:
                    raise AssertionError("Read-only package document review mutated the manual assignment")
                task_membership_event = db.scalar(select(func.max(CasePackageTaskEvent.id)).where(
                    CasePackageTaskEvent.case_package_id == second_package_id,
                    CasePackageTaskEvent.task_id == task_id,
                )) or 0
                case_packages.set_task_membership(
                    db, package_id=second_package_id, task_id=task_id,
                    actor_id=user_id, included=False, expected_event_id=task_membership_event,
                )
                db.commit()
            with page.expect_response(
                lambda response: f"task_id={task_id}" in response.url
                and "/case-packages/" in response.url
            ) as stale_task_response_info:
                page.locator("#assignment-package-show-document").click()
            stale_task_response = stale_task_response_info.value
            if stale_task_response.status != 409:
                raise AssertionError("Removed task membership was not rejected before document open")
            expect(page.locator("#assignment-package-evidence-status")).to_contain_text("больше не состоит")
            if not page.locator("#assignment-package-preview").is_hidden():
                raise AssertionError("Stale package task membership left the removed document open")
            if "больше не состоит" not in page.locator("#assignment-package-evidence-status").inner_text():
                raise AssertionError("Stale package membership did not explain why the document was withheld")
            with SessionLocal() as db:
                task_membership_event = db.scalar(select(func.max(CasePackageTaskEvent.id)).where(
                    CasePackageTaskEvent.case_package_id == second_package_id,
                    CasePackageTaskEvent.task_id == task_id,
                )) or 0
                case_packages.set_task_membership(
                    db, package_id=second_package_id, task_id=task_id,
                    actor_id=user_id, included=True, expected_event_id=task_membership_event,
                )
                current_assignment_event = db.scalar(select(func.max(CasePackageAssignmentEvent.id)).where(
                    CasePackageAssignmentEvent.case_package_id == second_package_id,
                    CasePackageAssignmentEvent.assignment_draft_id == manual_assignment_id,
                )) or 0
                case_packages.set_assignment_membership(
                    db, package_id=second_package_id, assignment_id=manual_assignment_id,
                    actor_id=user_id, included=False, expected_event_id=current_assignment_event,
                )
                db.commit()
            package_selector.select_option("")
            package_selector.select_option(str(second_package_id))
            expect(page.locator("#assignment-package-evidence-status")).to_contain_text("больше не включено")
            if "больше не включено" not in page.locator("#assignment-package-evidence-status").inner_text():
                raise AssertionError("Removed assignment membership was not rejected for package evidence")
            with SessionLocal() as db:
                current_assignment_event = db.scalar(select(func.max(CasePackageAssignmentEvent.id)).where(
                    CasePackageAssignmentEvent.case_package_id == second_package_id,
                    CasePackageAssignmentEvent.assignment_draft_id == manual_assignment_id,
                )) or 0
                case_packages.set_assignment_membership(
                    db, package_id=second_package_id, assignment_id=manual_assignment_id,
                    actor_id=user_id, included=True, expected_event_id=current_assignment_event,
                )
                db.commit()
            observer_context = browser.new_context()
            observer_context.route("**/*", allow_loopback)
            observer_context.add_cookies([{"name": "session", "value": observer_cookie, "url": base}])
            observer_assignment_page = observer_context.new_page()
            observer_assignment_page.goto(
                f"{base}/case-packages/{second_package_id}", wait_until="networkidle"
            )
            if observer_assignment_page.locator(
                'section[aria-labelledby="package-assignments-heading"] tbody tr'
            ).count() != 1:
                raise AssertionError("A second employee did not see the explicit assignment link")
            observer_context.close()
            page.goto(base + f"/assignments/{manual_assignment_id}", wait_until="networkidle")
            page.get_by_text("Задания и папки дела", exact=True).click()
            assignment_package_link = page.locator(
                f'a[href$="/case-packages/{second_package_id}"]'
            )
            if assignment_package_link.count() != 1:
                raise AssertionError("Assignment page did not link back to its explicitly selected package")
            page.locator('#assignment-edit-form [name="comments"]').fill(
                "Несохранённое значение при переходе к папке"
            )
            with page.expect_popup() as package_popup_info:
                assignment_package_link.click()
            package_popup = package_popup_info.value
            package_popup.wait_for_load_state("networkidle")
            if package_popup.locator(
                'section[aria-labelledby="package-assignments-heading"] tbody tr'
            ).count() != 1:
                raise AssertionError("Assignment backlink opened the wrong case workspace")
            if page.locator('#assignment-edit-form [name="comments"]').input_value() != (
                "Несохранённое значение при переходе к папке"
            ):
                raise AssertionError("Opening a case package discarded unsaved assignment input")
            package_popup.close()
            page.goto(base + f"/assignments/{assignment_id}", wait_until="networkidle")
            expect(page.locator("#assignment-edit-form")).to_be_visible()
            if page.locator('.assignment-package-evidence, #assignment-package-select').count():
                raise AssertionError("Source task membership was misreported as direct assignment membership")

            # Exercise the new read-only assignment revision view with two
            # authenticated employees, keeping a different unsaved value in
            # the first employee's editor while inspecting both saved changes.
            page.goto(base + f"/assignments/{assignment_id}", wait_until="domcontentloaded")
            page.locator('#assignment-edit-form [name="applicant"]').fill(
                "Первый синтетический заявитель"
            )
            page.locator("#assignment-save").click()
            page.wait_for_url(f"**/assignments?saved={assignment_id}")
            saved_assignment = page.get_by_role("status").filter(has_text="Черновик сохранён")
            expect(saved_assignment).to_be_visible()
            expect(saved_assignment.get_by_role("link")).to_have_count(0)
            page.locator("tbody").get_by_role("link", name="Продолжить заполнение").click()
            expect(page.locator('#assignment-edit-form [name="applicant"]')).to_have_value(
                "Первый синтетический заявитель"
            )

            assignment_revision_context = browser.new_context()
            assignment_revision_context.route("**/*", allow_loopback)
            assignment_revision_context.add_cookies([{
                "name": "session", "value": revision_editor_cookie, "url": base,
            }])
            assignment_revision_page = assignment_revision_context.new_page()
            assignment_revision_page.goto(base + f"/assignments/{assignment_id}", wait_until="domcontentloaded")
            assignment_revision_page.locator('#assignment-edit-form [name="comments"]').fill(
                "Второй синтетический комментарий\nВторая строка комментария"
            )
            assignment_revision_page.locator("#assignment-save").click()
            assignment_revision_page.wait_for_url(f"**/assignments?saved={assignment_id}")
            assignment_revision_context.close()

            page.goto(base + f"/assignments/{assignment_id}", wait_until="domcontentloaded")
            page.locator("#assignment-edit-form summary").filter(has_text="Дополнительные сведения назначения").click()
            page.locator('#assignment-edit-form [name="judge_name"]').fill(
                "Несохранённое значение сотрудника"
            )
            with SessionLocal() as db:
                assignment_before = db.get(AssignmentDraft, assignment_id)
                assignment_version_before = assignment_before.version
                assignment_comments_before = assignment_before.values.get("comments")
                assignment_source_occurrence_filename = db.get(Task, task_id).intake_item.filename
                assignment_applicant_before = assignment_before.values.get("applicant")
                revision_count_before = int(db.scalar(
                    select(func.count()).select_from(AssignmentDraftRevision).where(
                        AssignmentDraftRevision.assignment_draft_id == assignment_id,
                    )
                ) or 0)
                assignment_event_count_before = int(db.scalar(
                    select(func.count()).select_from(Event)
                ) or 0)
            page.locator("summary").filter(has_text="История изменений").click()
            first_assignment_revision = page.locator(
                f'a[href$="/assignments/{assignment_id}/revisions/2"]'
            )
            if first_assignment_revision.count() != 1:
                raise AssertionError("Assignment history omitted the first employee's saved revision")
            with page.expect_popup() as assignment_revision_popup_info:
                first_assignment_revision.click()
            first_assignment_revision_page = assignment_revision_popup_info.value
            first_assignment_revision_page.wait_for_load_state("networkidle")
            first_assignment_revision_text = first_assignment_revision_page.locator("body").inner_text()
            if "Заявитель" not in first_assignment_revision_text or "Первый синтетический заявитель" not in first_assignment_revision_text:
                raise AssertionError("Assignment revision detail omitted the first employee's exact change")
            if "Synthetic Bulk Benchmark" not in first_assignment_revision_page.locator(".revision-attribution").inner_text():
                raise AssertionError("Assignment revision detail omitted the first employee's attribution")
            first_assignment_revision_page.close()

            second_assignment_revision = page.locator(
                f'a[href$="/assignments/{assignment_id}/revisions/3"]'
            )
            if second_assignment_revision.count() != 1:
                raise AssertionError("Assignment history omitted the second employee's saved revision")
            with page.expect_popup() as assignment_revision_popup_info:
                second_assignment_revision.click()
            second_assignment_revision_page = assignment_revision_popup_info.value
            second_assignment_revision_page.wait_for_load_state("networkidle")
            second_assignment_revision_text = second_assignment_revision_page.locator("body").inner_text()
            if ("Комментарии" not in second_assignment_revision_text
                    or "Второй синтетический комментарий\nВторая строка комментария" not in second_assignment_revision_text):
                raise AssertionError("Assignment revision detail omitted the second employee's exact change")
            if second_assignment_revision_page.locator(".revision-value").last.evaluate(
                    "element => getComputedStyle(element).whiteSpace") != "pre-wrap":
                raise AssertionError("Assignment revision detail did not preserve multiline value formatting")
            if "Synthetic Revision Editor Two" not in second_assignment_revision_page.locator(".revision-attribution").inner_text():
                raise AssertionError("Assignment revision detail omitted the second employee's attribution")
            second_assignment_revision_page.close()
            if page.locator('#assignment-edit-form [name="judge_name"]').input_value() != "Несохранённое значение сотрудника":
                raise AssertionError("Viewing assignment history discarded the original tab's unsaved value")
            with SessionLocal() as db:
                assignment_after_view = db.get(AssignmentDraft, assignment_id)
                revision_count_after_view = int(db.scalar(
                    select(func.count()).select_from(AssignmentDraftRevision).where(
                        AssignmentDraftRevision.assignment_draft_id == assignment_id,
                    )
                ) or 0)
                assignment_event_count_after_view = int(db.scalar(
                    select(func.count()).select_from(Event)
                ) or 0)
                revision_two_actor = db.scalar(select(AssignmentDraftRevision).where(
                    AssignmentDraftRevision.assignment_draft_id == assignment_id,
                    AssignmentDraftRevision.revision == 2,
                ))
                revision_three_actor = db.scalar(select(AssignmentDraftRevision).where(
                    AssignmentDraftRevision.assignment_draft_id == assignment_id,
                    AssignmentDraftRevision.revision == 3,
                ))
                if revision_two_actor.changed_by_id != user_id or revision_three_actor.changed_by_id != revision_editor_id:
                    raise AssertionError("Assignment revision actors did not match the two authenticated employees")
                if (assignment_after_view.version != assignment_version_before
                        or assignment_after_view.values.get("applicant") != assignment_applicant_before
                        or assignment_after_view.values.get("comments") != assignment_comments_before
                        or revision_count_after_view != revision_count_before
                        or assignment_event_count_after_view != assignment_event_count_before):
                    raise AssertionError("Viewing assignment revisions mutated the assignment, history, or audit events")

            page.goto(base + f"/assignments/{assignment_id}", wait_until="domcontentloaded")
            evidence_select = page.locator("#assignment-source-select")
            expect(evidence_select).to_be_visible()
            source_option_text = evidence_select.locator("option").all_text_contents()
            assignment_source_filename = next(text for text in source_option_text if source_filename in text)
            assignment_later_filename = next(text for text in source_option_text if "renamed-later-act-" in text)
            if len(source_option_text) != 2:
                raise AssertionError(f"Expected exactly two distinct acts in active case packages: {source_option_text!r}")
            assignment_form = page.locator("#assignment-edit-form")
            assignment_form.locator('[name="case_number"]').fill("UNSAVED-CASE-CHECK")
            assignment_form.locator('[name="comments"]').fill("Несохранённая сверка сохраняется при переключении")
            selected_preview_url = f"/tasks/{later_task_id}/document/preview?raster=1"
            selected_page_url = f"{base}{selected_preview_url}&page=1"
            page.route(selected_page_url, lambda route: route.fulfill(status=504), times=1)
            evidence_select.select_option(str(later_task_id))
            preview = page.locator("#assignment-source-preview")
            expect(preview.locator("[data-tiff-page-notice]")).to_be_visible()
            expect(preview.locator("[data-tiff-page-image]")).to_be_hidden()
            expect(preview.locator('img[data-loaded-page="0"]')).to_have_count(1)
            with page.expect_response(
                lambda response: response.status == 200 and response.url == selected_page_url
            ) as preview_response:
                preview.get_by_role("button", name="Повторить просмотр").click()
            if page.locator("#assignment-source-current").inner_text() != assignment_later_filename:
                raise AssertionError("Assignment evidence label did not preserve the exact renamed intake filename")
            if assignment_form.locator('[name="case_number"]').input_value() != "UNSAVED-CASE-CHECK":
                raise AssertionError("Switching evidence discarded an unsaved assignment field")
            if "Несохранённая сверка" not in assignment_form.locator('[name="comments"]').input_value():
                raise AssertionError("Switching evidence discarded unsaved assignment comments")
            preview_path = preview.get_attribute("data-preview-url")
            download_path = page.locator("#assignment-source-download").get_attribute("href")
            if preview_path != selected_preview_url or download_path != f"/tasks/{later_task_id}/document":
                raise AssertionError("Evidence switching did not select the exact act preview and download")
            expect(preview.locator('img[data-loaded-page="1"]')).to_be_visible()
            if preview_response.value.headers["content-type"] != "image/png":
                raise AssertionError("Selected synthetic act did not load through the safe preview endpoint")
            with SessionLocal() as db:
                unchanged_assignment = db.get(AssignmentDraft, assignment_id)
                revision_count_after_preview = int(db.scalar(
                    select(func.count()).select_from(AssignmentDraftRevision).where(
                        AssignmentDraftRevision.assignment_draft_id == assignment_id,
                    )
                ) or 0)
                if (unchanged_assignment.version != assignment_version_before
                        or unchanged_assignment.values.get("comments") != assignment_comments_before
                        or revision_count_after_preview != revision_count_before):
                    raise AssertionError("Viewing or switching acts mutated the saved assignment or its history")
                expected_event_id = db.scalar(
                    select(func.max(CasePackageTaskEvent.id)).where(
                        CasePackageTaskEvent.case_package_id == second_package_id,
                        CasePackageTaskEvent.task_id == later_task_id,
                    )
                ) or 0
                case_packages.set_task_membership(
                    db, package_id=second_package_id, task_id=later_task_id,
                    actor_id=user_id, included=False, expected_event_id=expected_event_id,
                )
                db.commit()
            page.goto(base + f"/assignments/{assignment_id}", wait_until="networkidle")
            if page.locator("#assignment-source-select").count() != 0:
                raise AssertionError("Single remaining source should not show a selector")
            if (
                page.locator("#assignment-source-current").inner_text() != assignment_source_filename
                or page.locator("#assignment-source-download").get_attribute("href") != f"/tasks/{task_id}/document"
            ):
                raise AssertionError("Assignment source act disappeared when another package member was removed")
            page.goto(base + f"/assignments/{manual_assignment_id}", wait_until="networkidle")
            if page.locator("#assignment-source-select, #assignment-source-preview, #assignment-source-download").count() != 0:
                raise AssertionError("Manual assignment borrowed evidence from its debtor card's source task")
            if "Документ из карточки должника не подставляется" not in page.locator("body").inner_text():
                raise AssertionError("Manual assignment did not explain that its debtor-card source is not evidence")

            task_url = base + f"/tasks/{task_id}"
            page.goto(base + f"/case-packages/{package_id}", wait_until="networkidle")
            active_members = page.locator('section[aria-labelledby="package-documents-heading"]')
            active_row = active_members.locator("tbody tr").filter(has_text=assignment_source_occurrence_filename)
            if active_row.count() != 1:
                raise AssertionError("First active membership was missing before removal")
            active_row.get_by_role("button", name="Убрать").click()
            page.wait_for_load_state("networkidle")
            with SessionLocal() as db:
                remaining_ids = {
                    package.id for package in case_packages.active_case_packages_for_task(db, task_id)
                }
                if remaining_ids != {second_package_id}:
                    raise AssertionError(
                        "Removing the first package did not leave exactly the second active membership: "
                        f"observed {sorted(remaining_ids)!r}; expected {[second_package_id]!r}"
                    )
            task_response = page.goto(task_url, wait_until="domcontentloaded")
            if task_response is None or task_response.status != 200:
                server_log = args.log.read_text(encoding="utf-8", errors="replace")[-6000:]
                raise AssertionError(
                    "Task review did not load after membership removal: "
                    f"url={page.url!r}, status={task_response.status if task_response else None}; "
                    f"server log tail: {server_log}"
                )
            page.locator('section[aria-labelledby="task-case-packages-heading"]').wait_for(state="visible")
            backlink_section = page.locator('section[aria-labelledby="task-case-packages-heading"]')
            links = backlink_section.locator("a")
            link_targets = links.evaluate_all(
                "anchors => anchors.map(anchor => { const url = new URL(anchor.href); return `${url.origin}${url.pathname}`; })"
            )
            if link_targets != [base + f"/case-packages/{second_package_id}"]:
                raise AssertionError(
                    "Removing one membership did not hide only that task backlink: "
                    f"expected {[base + f'/case-packages/{second_package_id}']!r}, "
                    f"observed {link_targets!r}, url={page.url!r}, "
                    f"section={backlink_section.inner_text()!r}"
                )

            page.goto(base + f"/case-packages/{package_id}", wait_until="networkidle")
            page.locator('input[type="search"][name="q"]').fill(query)
            page.locator('section[aria-labelledby="add-package-document-heading"]').get_by_role(
                "button", name="Найти"
            ).click()
            page.wait_for_load_state("networkidle")
            candidate_section = page.locator('section[aria-labelledby="add-package-document-heading"]')
            row = candidate_section.locator("tbody tr").filter(has_text=assignment_source_occurrence_filename)
            row.get_by_role("button", name="Добавить").click()
            page.wait_for_load_state("networkidle")
            page.goto(task_url, wait_until="domcontentloaded")
            page.locator('section[aria-labelledby="task-case-packages-heading"]').wait_for(state="visible")
            backlink_section = page.locator('section[aria-labelledby="task-case-packages-heading"]')
            links = backlink_section.locator("a")
            link_targets = links.evaluate_all(
                "anchors => anchors.map(anchor => { const url = new URL(anchor.href); return `${url.origin}${url.pathname}`; })"
            )
            expected_targets = {
                base + f"/case-packages/{package_id}",
                base + f"/case-packages/{second_package_id}",
            }
            if len(link_targets) != 2 or set(link_targets) != expected_targets:
                raise AssertionError("Task review did not show exactly its two active explicit package memberships")
            if f"/case-packages/{unlinked_package_id}" in link_targets:
                raise AssertionError("Case-number coincidence created a task-to-package link")

            observer_context = browser.new_context()
            observer_context.route("**/*", allow_loopback)
            observer_context.add_cookies([{"name": "session", "value": observer_cookie, "url": base}])
            observer_page = observer_context.new_page()
            observer_page.goto(task_url, wait_until="domcontentloaded")
            observer_page.locator('section[aria-labelledby="task-case-packages-heading"]').wait_for(state="visible")
            observer_section = observer_page.locator('section[aria-labelledby="task-case-packages-heading"]')
            observer_targets = observer_section.locator("a").evaluate_all(
                "anchors => anchors.map(anchor => { const url = new URL(anchor.href); return `${url.origin}${url.pathname}`; })"
            )
            if len(observer_targets) != 2 or set(observer_targets) != expected_targets:
                raise AssertionError("A second employee did not see the same active package links")
            observer_context.close()

            # Keep the exact upload scope for the retained review save/approve
            # continuation protocol. The visible page has no next-task buttons.
            page.goto(f"{base}/debtors/intake?intake={review_operation_id}", wait_until="networkidle")
            scoped_task_link = page.locator(
                f'a[href$="/tasks/{task_id}?intake={review_operation_id}"]'
            )
            if scoped_task_link.count() != 1:
                raise AssertionError("The selected upload scope was not retained on the review link")
            scoped_task_link.click()
            page.wait_for_url(f"**/tasks/{task_id}?intake={review_operation_id}")
            if page.get_by_role("link", name="К проверке выбранной загрузки").count() != 1:
                raise AssertionError("Task review omitted its selected-upload return link")
            page.locator("#case_number").fill("А00-12345/2026")
            page.locator("#doc_date").fill("21.10.2026")
            page.locator("#last_name").fill("Макетова")
            page.locator("#first_name").fill("Анна")
            submit_legacy_review_route(
                page, task_id, "save", continue_review=True,
            )
            page.wait_for_url(f"**/tasks/{next_review_task_id}?intake={review_operation_id}")
            if page.locator('#review-form input[name="intake"]').input_value() != str(review_operation_id):
                raise AssertionError("Review continuation lost the selected operation ID")
            conflict_context = browser.new_context()
            conflict_context.route("**/*", allow_loopback)
            conflict_context.add_cookies([{"name": "session", "value": observer_cookie, "url": base}])
            conflict_page = conflict_context.new_page()
            conflict_page.goto(
                f"{base}/tasks/{next_review_task_id}?intake={review_operation_id}",
                wait_until="domcontentloaded",
            )
            conflict_page.locator("#review-form").wait_for(state="visible")
            submit_legacy_review_route(
                page, next_review_task_id, "approve", continue_review=True,
            )
            page.wait_for_url(f"**/tasks/{task_id}?intake={review_operation_id}")
            conflict_page.locator("#case_number").fill("А00-STALE/2026")
            submit_legacy_review_route(conflict_page, next_review_task_id, "save")
            current_version_link = conflict_page.locator(
                'div.panel.field-warning[role="alert"] a',
            ).filter(has_text="Открыть актуальную версию")
            current_version_link.wait_for(state="visible")
            if current_version_link.count() != 1:
                raise AssertionError("Stale review did not show one current-version recovery link")
            recovery_form = conflict_page.locator(
                f'form[action$="/tasks/{next_review_task_id}/review-recovery"]'
            )
            recovery_submit_dialogs = []
            conflict_page.on("dialog", lambda dialog: (
                recovery_submit_dialogs.append(dialog.type), dialog.dismiss()
            ))
            recovery_form.get_by_role(
                "button", name="Сверить исправления с текущей версией"
            ).click()
            conflict_page.wait_for_url(f"**/tasks/{next_review_task_id}/review-recovery")
            if recovery_submit_dialogs:
                raise AssertionError("The explicit review recovery POST triggered a false unsaved-leave warning")
            if conflict_page.locator('#review-form input[name="intake"]').input_value() != str(review_operation_id):
                raise AssertionError("Stale-conflict recovery dropped the selected upload scope")
            if conflict_page.locator("#review-form").get_attribute("data-unsaved-initially-dirty") != "true":
                raise AssertionError("Recovered unsaved proposals were not protected before field transfer")
            warns_before_transfer = conflict_page.evaluate("""() => {
              const event = new Event("beforeunload", { cancelable: true });
              window.dispatchEvent(event);
              return event.defaultPrevented;
            }""")
            if not warns_before_transfer:
                raise AssertionError("Leaving review recovery before transfer did not warn about unsaved proposals")
            fresh_review_token = conflict_page.locator(
                '#review-form input[name="review_token"]'
            ).input_value()
            if not fresh_review_token:
                raise AssertionError("Explicit review recovery did not bind a fresh token to current values")
            if conflict_page.locator("[data-conflict-copy][data-target=case_number]").count() != 1:
                raise AssertionError("Review recovery did not offer an explicit per-field transfer action")
            with SessionLocal() as db:
                recovered_task = db.get(Task, next_review_task_id)
                recovery_snapshot_before = (
                    dict(recovered_task.values or {}),
                    recovered_task.status,
                    recovered_task.approved_by_id,
                    int(db.scalar(select(func.count()).select_from(Event)) or 0),
                )
                current_case_before = (recovered_task.values or {}).get("case_number", "")
            if conflict_page.locator("#case_number").input_value() != current_case_before:
                raise AssertionError("Review recovery did not populate the form from current database values")
            conflict_page.locator(
                "[data-conflict-copy][data-target=case_number]"
            ).click()
            if conflict_page.locator("#case_number").input_value() != "А00-STALE/2026":
                raise AssertionError("Explicit proposal transfer did not target only the selected current field")
            with SessionLocal() as db:
                recovered_task = db.get(Task, next_review_task_id)
                recovery_snapshot_after = (
                    dict(recovered_task.values or {}),
                    recovered_task.status,
                    recovered_task.approved_by_id,
                    int(db.scalar(select(func.count()).select_from(Event)) or 0),
                )
                if recovery_snapshot_after != recovery_snapshot_before:
                    raise AssertionError("Displaying/transferring review proposals wrote task values or audit events")

            # A third employee update after token issuance must still win; the
            # restored proposal cannot be silently saved against the fresh token.
            page.goto(
                f"{base}/tasks/{next_review_task_id}?intake={review_operation_id}",
                wait_until="domcontentloaded",
            )
            page.locator("#review-form").wait_for(state="visible")
            page.locator("#case_number").fill("А00-CONCURRENT/2026")
            submit_legacy_review_route(page, next_review_task_id, "save")
            page.wait_for_url(f"**/tasks/{next_review_task_id}?intake={review_operation_id}")
            submit_legacy_review_route(conflict_page, next_review_task_id, "save")
            second_conflict = conflict_page.locator('div.panel.field-warning[role="alert"]')
            second_conflict.wait_for(state="visible")
            if "А00-CONCURRENT/2026" not in second_conflict.inner_text():
                raise AssertionError("A second concurrent edit was not preserved after explicit review recovery")
            with SessionLocal() as db:
                if (db.get(Task, next_review_task_id).values or {}).get("case_number") != "А00-CONCURRENT/2026":
                    raise AssertionError("A stale restored submission overwrote a later employee edit")
            conflict_context.close()
            with SessionLocal() as db:
                recovered_next = db.get(Task, next_review_task_id)
                if recovered_next.status != TaskStatus.needs_review:
                    raise AssertionError("The later concurrent edit did not return the task to review")
                if (recovered_next.values or {}).get("case_number") != "А00-CONCURRENT/2026":
                    raise AssertionError("Review recovery changed the newer employee value")
                if recovered_next.intake_operation_id != review_operation_id:
                    raise AssertionError("Review continuation crossed the accepted upload boundary")

            page.goto(base + "/case-packages", wait_until="networkidle")
            older = page.get_by_role("link", name="Старее →")
            if older.count() != 1:
                raise AssertionError("More than 50 packages did not expose the next list page")
            older.click()
            page.wait_for_url("**/case-packages?page=2")
            if page.locator("tbody tr").count() < 1:
                raise AssertionError("The second case-package list page was empty")
            page.goto(
                f"{base}/case-packages/{package_id}?{urlencode({'q': 'А77-1/2026', 'aq': 'synthetic-assignment'})}",
                wait_until="networkidle",
            )
            task_pages = page.get_by_role("navigation", name="Страницы судебных заданий")
            next_tasks = task_pages.get_by_role("link", name="Следующие задания →")
            if next_tasks.count() != 1:
                raise AssertionError("More than 25 same-case tasks did not expose candidate pagination")
            preserved_candidate_query = parse_qs(urlsplit(next_tasks.get_attribute("href") or "").query)
            if preserved_candidate_query.get("q") != ["А77-1/2026"] or preserved_candidate_query.get("aq") != ["synthetic-assignment"]:
                raise AssertionError("Document candidate pagination dropped a concurrent assignment search")
            next_tasks.click()
            page.wait_for_url(
                lambda url: parse_qs(urlsplit(url).query).get("tasks_page") == ["2"]
            )
            older_act = (
                page.locator('section[aria-labelledby="add-package-document-heading"]')
                .locator("tbody tr")
                .filter(has_text="court-act-00-")
            )
            if older_act.count() != 1:
                raise AssertionError("The older same-case source act was inaccessible on candidate page 2")
            with SessionLocal() as db:
                debtor_card_id = db.get(AssignmentDraft, manual_assignment_id).debtor_card_id
            court_document_docx_roundtrip = verify_court_document_package(page, base, user_id, debtor_card_id)
            browser.close()

            # Restart the owned app and recover an exact accepted upload as
            # another employee in a fresh browser context with no local state.
            with SessionLocal() as db:
                counts_before_recovery = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                )
            stop_app(process)
            process = start_app(base, args.log)
            recovery_browser = playwright.chromium.launch(headless=True)
            recovery_context = recovery_browser.new_context()
            recovery_context.route("**/*", allow_loopback)
            recovery_context.add_cookies([{"name": "session", "value": observer_cookie, "url": base}])
            recovery_page = recovery_context.new_page()
            recovery_page.goto(base + "/intake-history", wait_until="networkidle")
            if recovery_page.evaluate("window.localStorage.length") != 0:
                raise AssertionError("Recovery browser unexpectedly retained local storage")
            if recovery_page.locator("tbody tr").count() != 50:
                raise AssertionError("Intake history did not render the first 50-operation page")
            latest_operation_id, latest_task_id = recovery_operations[-1]
            latest_filename = f"synthetic-recovery-{len(recovery_operations) - 1:02d}.pdf"
            latest_row = recovery_page.locator("tbody tr").filter(has_text=latest_filename)
            latest_link = latest_row.get_by_role("link", name="Открыть документ", exact=True)
            expect(latest_link).to_have_count(1)
            expect(latest_row.get_by_role("link", name="Открыть задания")).to_have_count(0)
            expect(latest_row.get_by_text("Если обработка не началась")).to_be_visible()
            expect(latest_row.locator("form button")).to_be_hidden()
            if recovery_page.locator(
                "tbody tr", has_text="synthetic-recovery-00.pdf"
            ).count() != 0:
                raise AssertionError("A KAD-only occurrence appeared in upload history")
            latest_link.click()
            recovery_page.wait_for_url(f"**/tasks/{latest_task_id}?intake={latest_operation_id}&from_history=1")
            expect(recovery_page.get_by_role("link", name="← История загрузок")).to_be_visible()
            recovery_page.get_by_role("link", name="← История загрузок").click()
            recovery_page.wait_for_url(base + "/intake-history")

            # Recover the selected queued task after the Redis job was removed;
            # this must reuse the existing task and must not repeat the upload.
            recovery_row = recovery_page.locator("tbody tr").filter(has_text=latest_filename)
            recovery_row.get_by_text("Если обработка не началась").click()
            recovery_row.get_by_role("button", name="Вернуть в очередь (1)").click()
            recovery_page.wait_for_url("**recovery=queued&queued=1&pending=0&started=0")
            if "Возвращено в очередь · 1" not in recovery_page.locator('[role="status"]').inner_text():
                raise AssertionError("Recovery UI did not distinguish a confirmed queue delivery")
            with SessionLocal() as db:
                self_recovered_task = db.get(Task, latest_recovery_task_id)
                if self_recovered_task.status != TaskStatus.new:
                    raise AssertionError("Queue recovery changed task status before the OCR worker claimed it")
                recovery_events = db.query(Event).filter(
                    Event.task_id == latest_recovery_task_id,
                    Event.kind == "intake_recovery_requested",
                ).count()
                if recovery_events != 1:
                    raise AssertionError("Queue recovery did not record one actor-attributed request")
            active_recovery_jobs = [
                job for job in Job.fetch_many(ocr_queue.get_job_ids(), connection=ocr_queue.connection)
                if job is not None
                and job.func_name == "app.workers.jobs.recognize"
                and job.args == (latest_recovery_task_id,)
            ]
            if len(active_recovery_jobs) != 1:
                raise AssertionError("Lost OCR delivery was not restored exactly once")

            # A second employee's near-immediate retry sees the active Redis
            # job and leaves one delayed outbox intent instead of enqueuing a
            # duplicate delivery or claiming success twice.
            owner_context = recovery_browser.new_context()
            owner_context.route("**/*", allow_loopback)
            owner_context.add_cookies([{"name": "session", "value": cookie, "url": base}])
            owner_page = owner_context.new_page()
            owner_page.goto(base + "/intake-history", wait_until="networkidle")
            owner_row = owner_page.locator("tbody tr").filter(has_text=latest_filename)
            owner_row.get_by_text("Если обработка не началась").click()
            owner_row.get_by_role("button", name="Вернуть в очередь (1)").click()
            owner_page.wait_for_url("**recovery=pending&queued=0&pending=1&started=0")
            expect(owner_page.get_by_role("status")).to_contain_text("Ждут подтверждения · 1")
            expect(owner_page.get_by_role("status")).not_to_contain_text("Возвращено в очередь")
            with SessionLocal() as db:
                queued_recovery_intents = db.query(JobOutbox).filter(
                    JobOutbox.task_id == latest_recovery_task_id,
                    JobOutbox.job_kind == "ocr",
                ).count()
                recovery_actor_ids = [user_id for (user_id,) in db.query(Event.user_id).filter(
                    Event.task_id == latest_recovery_task_id,
                    Event.kind == "intake_recovery_requested",
                ).order_by(Event.id).all()]
            if queued_recovery_intents != 1 or recovery_actor_ids[-2:] != [observer_id, user_id]:
                raise AssertionError("Concurrent employee recovery was not deduplicated and attributed")
            active_recovery_jobs = [
                job for job in Job.fetch_many(ocr_queue.get_job_ids(), connection=ocr_queue.connection)
                if job is not None
                and job.func_name == "app.workers.jobs.recognize"
                and job.args == (latest_recovery_task_id,)
            ]
            if len(active_recovery_jobs) != 1:
                raise AssertionError("Second employee recovery created a duplicate active OCR delivery")
            owner_context.close()

            recovery_page.goto(base + "/intake-history", wait_until="networkidle")
            older_operations = recovery_page.get_by_role("navigation", name="Страницы истории загрузок").get_by_role(
                "button", name="Старее →"
            )
            if older_operations.count() != 1:
                raise AssertionError("More than 50 accepted operations did not expose history pagination")
            older_operations.click()
            recovery_page.wait_for_load_state("networkidle")
            if urlsplit(recovery_page.url).path != "/intake-history" or urlsplit(recovery_page.url).query:
                raise AssertionError("Private POST pagination exposed search state in the URL")
            history_search = recovery_page.get_by_label("Найти загрузку по имени файла")
            history_search.fill(source_filename)
            recovery_page.get_by_role("button", name="Найти").click()
            recovery_page.wait_for_load_state("networkidle")
            if urlsplit(recovery_page.url).query:
                raise AssertionError("Intake filename search was exposed in the URL")
            if recovery_page.locator("tbody tr").count() != 1:
                raise AssertionError("Filename search did not isolate the exact accepted operation")
            searched_row = recovery_page.locator("tbody tr").filter(has_text=source_filename)
            if searched_row.count() != 1:
                raise AssertionError("Filename search omitted the matching accepted receipt")
            original_row = recovery_page.locator("tbody tr").filter(has_text=source_filename)
            expect(original_row.get_by_role("link", name="Открыть документ")).to_have_count(0)
            original_link = original_row.get_by_role("link", name="Открыть задания")
            if original_link.count() != 1:
                raise AssertionError("Second history page omitted the original accepted upload occurrence")
            original_link.click()
            recovery_page.wait_for_url("**/debtors/intake?intake=*")
            if parse_qs(urlsplit(recovery_page.url).query).get("intake") != [str(recovered_operation_id)]:
                raise AssertionError("Second-page recovery did not open the original exact upload operation")
            if recovery_page.locator(
                f'a[href$="/tasks/{task_id}?intake={recovered_operation_id}"]'
            ).count() != 1:
                raise AssertionError("Recovered original operation dashboard omitted its original task")
            if recovery_page.locator(
                f'a[href$="/tasks/{latest_task_id}?intake={recovered_operation_id}"]'
            ).count() != 0:
                raise AssertionError("Opening the original upload accidentally merged another operation")
            recovery_context.close()
            recovery_browser.close()
            with SessionLocal() as db:
                counts_after_recovery = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                )
            if counts_after_recovery != counts_before_recovery:
                raise AssertionError("Opening intake history created new tasks or upload operations")

            shared_browser = playwright.chromium.launch(headless=True)
            context = shared_browser.new_context()
            context.route("**/*", allow_loopback)
            context.add_cookies([{"name": "session", "value": cookie, "url": base}])
            page = context.new_page()
            shared_files = [
                args.output.parent / f"synthetic-shared-resume-{uuid.uuid4().hex}-{index}.pdf"
                for index in range(2)
            ]
            for index, file_path in enumerate(shared_files):
                file_path.write_bytes(
                    f"%PDF-1.4\nSynthetic shared upload part {index + 1}\n%%EOF\n".encode()
                )
            page.goto(base + f"/debtors/intake?resume_batch={'f' * 32}", wait_until="domcontentloaded")
            expect(page.locator("#document-upload-status")).to_contain_text("Отправка заблокирована")
            page.locator("#document-files").set_input_files(str(shared_files[0]))
            blocked_resume_posts = []
            def record_blocked_resume_post(request) -> None:
                if request.method == "POST":
                    blocked_resume_posts.append(request.url)

            page.on("request", record_blocked_resume_post)
            with SessionLocal() as db:
                before_blocked_resume = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                    db.scalar(select(func.count()).select_from(UploadTransportChunkReceipt)),
                )
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text("Файлы не отправлены")
            page.remove_listener("request", record_blocked_resume_post)
            if blocked_resume_posts:
                raise AssertionError("A failed linked batch lookup fell back to a legacy upload POST")
            with SessionLocal() as db:
                after_blocked_resume = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                    db.scalar(select(func.count()).select_from(UploadTransportChunkReceipt)),
                )
            if after_blocked_resume != before_blocked_resume:
                raise AssertionError("A failed linked batch lookup changed intake records")

            interrupted_chunk_path = ""

            def interrupt_second_shared_chunk(route) -> None:
                nonlocal interrupted_chunk_path
                if urlsplit(route.request.url).path.endswith("/chunks/1"):
                    interrupted_chunk_path = urlsplit(route.request.url).path
                    route.abort("failed")
                    return
                allow_loopback(route)

            page.goto(base + "/debtors/intake", wait_until="networkidle")
            page.get_by_role("link", name="Общая загрузка", exact=True).click()
            page.locator("#document-upload-form").evaluate(
                "form => { form.dataset.filesPerRequest = '1'; }"
            )
            page.locator("#document-files").set_input_files([str(path) for path in shared_files])
            context.route("**/upload-batches/*/chunks/1", interrupt_second_shared_chunk)
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text("Ответ на часть 2 не подтверждён")
            context.unroute("**/upload-batches/*/chunks/1", interrupt_second_shared_chunk)
            if not interrupted_chunk_path.endswith("/chunks/1"):
                raise AssertionError("Browser interruption did not stop the planned second upload chunk")
            with SessionLocal() as db:
                shared_batch = db.scalar(
                    select(UploadTransportBatch)
                    .where(UploadTransportBatch.created_by_id == user_id)
                    .order_by(UploadTransportBatch.created_at.desc())
                    .limit(1)
                )
                if shared_batch is None or shared_batch.file_count != 2 or shared_batch.files_per_chunk != 1:
                    raise AssertionError("Chromium did not persist the exact two-part shared upload plan")
                shared_batch_id = shared_batch.id
                first_chunk_receipt = db.get(UploadTransportChunkReceipt, (shared_batch_id, 0))
                second_chunk_receipt = db.get(UploadTransportChunkReceipt, (shared_batch_id, 1))
                if (first_chunk_receipt is None or second_chunk_receipt is not None
                        or first_chunk_receipt.accepted_by_id != user_id):
                    raise AssertionError("Interrupted Chromium upload did not leave exactly the first employee's receipt")
                first_operation_id = first_chunk_receipt.operation_id

            recovery_context = shared_browser.new_context()
            recovery_context.route("**/*", allow_loopback)
            recovery_context.add_cookies([{"name": "session", "value": observer_cookie, "url": base}])
            recovery_page = recovery_context.new_page()
            recovery_page.goto(base + "/debtors/intake", wait_until="networkidle")
            with SessionLocal() as db:
                counts_before_batch_work = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                    db.scalar(select(func.count()).select_from(UploadTransportChunkReceipt)),
                )
            recovery_page.goto(base + f"/upload-batches/{shared_batch_id}/work", wait_until="networkidle")
            work_links = recovery_page.locator("a[data-operation-id]")
            expect(work_links).to_have_count(1)
            expect(work_links).to_have_attribute("data-operation-id", str(first_operation_id))
            expect(work_links).to_have_attribute("href", re.compile(rf"[?&]intake={first_operation_id}(?:&|$)"))
            expect(recovery_page.locator('div.panel[role="status"]')).to_contain_text("Часть 2")
            with SessionLocal() as db:
                counts_after_partial_batch_work = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                    db.scalar(select(func.count()).select_from(UploadTransportChunkReceipt)),
                )
            if counts_after_partial_batch_work != counts_before_batch_work:
                raise AssertionError("Opening shared batch work created tasks, operations, or receipts")

            recovery_page.get_by_role("link", name="Продолжить эту партию").click()
            recovery_page.wait_for_url(re.compile(rf"resume_batch={shared_batch_id}(?:#|$)"))
            expect(recovery_page.locator("#document-upload-status")).to_contain_text("Партия выбрана")
            expect(recovery_page.locator("#upload-batch-recovery")).to_be_visible()
            if parse_qs(urlsplit(recovery_page.url).query) != {"registry": ["mixed"], "resume_batch": [shared_batch_id]}:
                raise AssertionError("Batch work continuation did not retain the exact batch ID")
            with SessionLocal() as db:
                counts_after_batch_selection = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                    db.scalar(select(func.count()).select_from(UploadTransportChunkReceipt)),
                )
            if counts_after_batch_selection != counts_before_batch_work:
                raise AssertionError("Selecting a batch for continuation changed tasks, operations, or receipts")
            recovery_page.locator("#document-upload-form").evaluate(
                "form => { form.dataset.filesPerRequest = '1'; }"
            )
            recovery_page.locator("#document-files").set_input_files([str(path) for path in shared_files])
            recovery_page.get_by_role("button", name="Загрузить").click()
            expect(recovery_page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            with SessionLocal() as db:
                completed_receipts = list(db.scalars(
                    select(UploadTransportChunkReceipt)
                    .where(UploadTransportChunkReceipt.batch_id == shared_batch_id)
                    .order_by(UploadTransportChunkReceipt.chunk_index)
                ))
                if len(completed_receipts) != 2 or completed_receipts[0].operation_id != first_operation_id:
                    raise AssertionError("Completed batch receipts do not retain each exact accepted operation")
                completed_operation_ids = [receipt.operation_id for receipt in completed_receipts]
                if completed_receipts[1].accepted_by_id != observer_id:
                    raise AssertionError("Second employee was not retained as the accepter of the resumed part")
            recovery_page.goto(base + f"/upload-batches/{shared_batch_id}/work", wait_until="networkidle")
            completed_work_links = recovery_page.locator("a[data-operation-id]")
            expect(completed_work_links).to_have_count(2)
            rendered_operation_ids = [
                int(value) for value in completed_work_links.evaluate_all(
                    "links => links.map(link => link.dataset.operationId)"
                )
            ]
            if rendered_operation_ids != completed_operation_ids:
                raise AssertionError("Batch work page did not preserve the exact receipt-to-operation scope")
            expect(recovery_page.get_by_text("Принято частей: 2 из 2.", exact=True)).to_be_visible()
            expect(recovery_page.get_by_role("link", name="Продолжить эту партию")).to_have_count(0)

            with SessionLocal() as db:
                before_reprocess_plan = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                    db.scalar(select(func.count()).select_from(UploadTransportChunkReceipt)),
                )
            lost_reprocess_ack = {}

            def commit_then_lose_reprocess_ack(route) -> None:
                response = route.fetch()
                lost_reprocess_ack["status"] = response.status
                route.abort("failed")

            reprocess_route = f"**/upload-batches/{shared_batch_id}/reprocess"
            recovery_page.locator("details:has(#batch-reprocess-form) > summary").click()
            recovery_page.route(reprocess_route, commit_then_lose_reprocess_ack)
            recovery_page.get_by_role("button", name="Повторить обработку").click()
            expect(recovery_page.locator("#batch-reprocess-status")).to_contain_text(
                "Повторите действие"
            )
            if lost_reprocess_ack.get("status") != 201:
                raise AssertionError("Synthetic reprocessing ACK loss did not follow a committed 201 response")
            first_reprocess_key = recovery_page.evaluate(
                "key => sessionStorage.getItem(key)", f"sro-upload-reprocess:{shared_batch_id}"
            )
            recovery_page.unroute(reprocess_route, commit_then_lose_reprocess_ack)
            if (not first_reprocess_key
                    or recovery_page.locator("#batch-reprocess-key").input_value() != first_reprocess_key
                    or recovery_page.locator("#batch-reprocess-form").get_attribute("data-parent-id") != shared_batch_id):
                raise AssertionError("Reprocessing retry did not retain its tab-scoped idempotency key")
            with recovery_page.expect_response(
                lambda response: response.url.endswith(
                    f"/upload-batches/{shared_batch_id}/reprocess"
                )
            ) as reprocess_response_info:
                recovery_page.get_by_role("button", name="Повторить обработку").click()
            reprocess_response = reprocess_response_info.value
            if reprocess_response.status != 200:
                raise AssertionError("Explicit reprocessing retry did not recover its existing child plan")
            reprocess_key_hash = upload_transport.reprocess_key_sha256(first_reprocess_key)
            with SessionLocal() as db:
                matching_reprocess_children = list(db.scalars(select(UploadTransportBatch).where(
                    UploadTransportBatch.reprocess_parent_id == shared_batch_id,
                    UploadTransportBatch.reprocess_request_key_sha256 == reprocess_key_hash,
                )))
            if len(matching_reprocess_children) != 1:
                raise AssertionError("Lost-ACK retry did not recover exactly one idempotent child plan")
            reprocess_child_id = matching_reprocess_children[0].id
            recovery_page.wait_for_url(
                re.compile(rf"/upload-batches/{reprocess_child_id}/work$")
            )
            with SessionLocal() as db:
                reprocess_child = db.get(UploadTransportBatch, reprocess_child_id)
                if reprocess_child is None:
                    raise AssertionError("Explicit reprocessing did not create a linked child plan")
                child_plan_items = list(db.scalars(
                    select(UploadTransportBatchItem)
                    .where(UploadTransportBatchItem.batch_id == reprocess_child_id)
                    .order_by(UploadTransportBatchItem.file_index)
                ))
                child_plan_receipts = list(db.scalars(
                    select(UploadTransportChunkReceipt).where(
                        UploadTransportChunkReceipt.batch_id == reprocess_child_id
                    )
                ))
                after_reprocess_plan = (
                    db.scalar(select(func.count()).select_from(Task)),
                    db.scalar(select(func.count()).select_from(IntakeOperation)),
                    db.scalar(select(func.count()).select_from(UploadTransportChunkReceipt)),
                )
            if (reprocess_child.created_by_id != observer_id
                    or len(child_plan_items) != len(shared_files)
                    or child_plan_receipts
                    or after_reprocess_plan != before_reprocess_plan):
                raise AssertionError("Explicit reprocessing plan changed intake effects or lost exact lineage")
            expect(recovery_page.get_by_text("Исходная история сохранена", exact=False)).to_be_visible()
            expect(recovery_page.locator("a[data-operation-id]")).to_have_count(0)
            recovery_page.goto(base + f"/upload-batches/{shared_batch_id}/work", wait_until="networkidle")
            expect(recovery_page.get_by_role("link", name=re.compile(reprocess_child_id[:8]))).to_be_visible()
            recovery_page.goto(base + f"/upload-batches/{reprocess_child_id}/work", wait_until="networkidle")
            recovery_page.get_by_role("link", name="Продолжить эту партию").click()
            recovery_page.wait_for_url(re.compile(rf"resume_batch={reprocess_child_id}(?:#|$)"))
            recovery_page.locator("#document-upload-form").evaluate(
                "form => { form.dataset.filesPerRequest = '1'; }"
            )
            recovery_page.locator("#document-files").set_input_files([str(path) for path in shared_files])
            recovery_page.get_by_role("button", name="Загрузить").click()
            expect(recovery_page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            recovery_page.goto(base + f"/upload-batches/{reprocess_child_id}/work", wait_until="networkidle")
            expect(recovery_page.locator("a[data-operation-id]")).to_have_count(2)
            parent_operation_links = recovery_page.locator("a[data-parent-operation-id]")
            expect(parent_operation_links).to_have_count(2)
            rendered_parent_operation_ids = [
                int(value) for value in parent_operation_links.evaluate_all(
                    "links => links.map(link => link.dataset.parentOperationId)"
                )
            ]
            if rendered_parent_operation_ids != completed_operation_ids:
                raise AssertionError("Child operation did not point to its exact same-index parent operation")
            with SessionLocal() as db:
                child_receipts_after_upload = list(db.scalars(
                    select(UploadTransportChunkReceipt)
                    .where(UploadTransportChunkReceipt.batch_id == reprocess_child_id)
                    .order_by(UploadTransportChunkReceipt.chunk_index)
                ))
                parent_receipts_after_upload = list(db.scalars(
                    select(UploadTransportChunkReceipt)
                    .where(UploadTransportChunkReceipt.batch_id == shared_batch_id)
                    .order_by(UploadTransportChunkReceipt.chunk_index)
                ))
                tasks_after_reprocess_upload = db.scalar(select(func.count()).select_from(Task))
            if ([row.operation_id for row in parent_receipts_after_upload] != completed_operation_ids
                    or len(child_receipts_after_upload) != 2
                    or [row.operation_id for row in child_receipts_after_upload]
                    == completed_operation_ids
                    or tasks_after_reprocess_upload != before_reprocess_plan[0] + len(shared_files)):
                raise AssertionError("Repeated processing failed to create distinct tasks while preserving the parent run")

            race_content = shared_files[0].read_bytes()
            race_descriptor = {
                "filename": shared_files[0].name,
                "size": len(race_content),
                "sha256": hashlib.sha256(race_content).hexdigest(),
            }
            registered_batches = page.evaluate(
                """async ({raceFile}) => {
                  const ids = [];
                  for (let index = 0; index < 51; index += 1) {
                    const key = index.toString(16).padStart(48, "0");
                    const file = {
                      filename: `synthetic-pagination-${index}.pdf`,
                      size: 1,
                      sha256: index.toString(16).padStart(64, "0"),
                    };
                    const response = await fetch("/upload-batches", {
                      method: "POST",
                      headers: { "Content-Type": "application/json", Accept: "application/json" },
                      body: JSON.stringify({ request_key: key, files_per_chunk: 1, files: [file] }),
                    });
                    if (!response.ok) throw new Error(`Pagination fixture registration failed: ${response.status}`);
                    ids.push((await response.json()).id);
                  }
                  const raceIds = [];
                  for (const key of ["e".repeat(48), "f".repeat(48)]) {
                    const response = await fetch("/upload-batches", {
                      method: "POST",
                      headers: { "Content-Type": "application/json", Accept: "application/json" },
                      body: JSON.stringify({ request_key: key, files_per_chunk: 1, files: [raceFile] }),
                    });
                    if (!response.ok) throw new Error(`Race fixture registration failed: ${response.status}`);
                    raceIds.push((await response.json()).id);
                  }
                  return { ids, raceIds };
                }""",
                {"raceFile": race_descriptor},
            )
            page.goto(base + "/debtors/intake", wait_until="networkidle")
            first_page = page.evaluate("""async () => (await (await fetch("/upload-batches?page=0")).json())""")
            second_page = page.evaluate("""async () => (await (await fetch("/upload-batches?page=1")).json())""")
            with SessionLocal() as db:
                expected_batch_ids = list(db.scalars(
                    select(UploadTransportBatch.id)
                    .order_by(UploadTransportBatch.created_at.desc(), UploadTransportBatch.id.desc())
                ))
            if ([batch["id"] for batch in first_page["batches"]] != expected_batch_ids[:50]
                    or not first_page["has_more"]):
                raise AssertionError("Shared upload batch list did not expose a stable first page")
            if ([batch["id"] for batch in second_page["batches"]] != expected_batch_ids[50:]
                    or second_page["has_more"]):
                raise AssertionError("Shared upload batch pagination did not expose every older batch")
            pending_batches = page.evaluate("""async () => {
                const load = async page => (await (await fetch("/upload-batches?unfinished=true&page=" + page)).json()).batches;
                return [...await load(0), ...await load(1)];
            }""")
            if [b["id"] for b in pending_batches] != [
                b["id"] for b in first_page["batches"] + second_page["batches"]
                if any(not c["accepted"] for c in b["chunks"])
            ]:
                raise AssertionError("Recovery must include only incomplete plans, filtered before pagination")
            empty_batch_id = registered_batches["raceIds"][0]
            page.goto(base + f"/upload-batches/{empty_batch_id}/work", wait_until="networkidle")
            expect(page.locator("a[data-operation-id]")).to_have_count(0)
            expect(page.get_by_text("В этой партии пока нет принятых частей", exact=False)).to_be_visible()
            page.goto(base + "/debtors/intake", wait_until="networkidle")
            page.get_by_role("link", name="Общая загрузка", exact=True).click()
            older_batches = page.locator("#upload-batch-recovery").get_by_role(
                "button", name="Старее →", include_hidden=True
            )
            expect(older_batches).to_have_count(1)
            expect(older_batches).to_be_visible()
            older_batches.click()
            oldest_visible_id = pending_batches[50]["id"]
            expect(
                page.locator("#upload-batch-recovery tr").filter(has_text=oldest_visible_id[:8])
            ).to_have_count(1)
            page.locator("#upload-batch-recovery").get_by_role("button", name="Новее →").click()

            first_race_id, second_race_id = registered_batches["raceIds"]
            page.evaluate(
                """(id) => {
                  const originalFetch = window.fetch.bind(window);
                  window.fetch = (input, init) => {
                    const url = new URL(typeof input === "string" ? input : input.url, location.href);
                    if (url.pathname === `/upload-batches/${id}`) {
                      return new Promise((resolve, reject) => setTimeout(
                        () => originalFetch(input, init).then(resolve, reject), 800,
                      ));
                    }
                    return originalFetch(input, init);
                  };
                }""",
                first_race_id,
            )
            page.locator(f'button[data-resume-batch="{first_race_id}"]').click()
            page.locator(f'button[data-resume-batch="{second_race_id}"]').click()
            expect(page.locator("#document-upload-status")).to_contain_text("Партия выбрана")
            page.wait_for_timeout(1000)
            page.locator("#document-upload-form").evaluate(
                "form => { form.dataset.filesPerRequest = '1'; }"
            )
            page.locator("#document-files").set_input_files(str(shared_files[0]))
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            with SessionLocal() as db:
                selected_race_receipts = int(db.scalar(
                    select(func.count()).select_from(UploadTransportChunkReceipt).where(
                        UploadTransportChunkReceipt.batch_id == second_race_id
                    )
                ) or 0)
                stale_race_receipts = int(db.scalar(
                    select(func.count()).select_from(UploadTransportChunkReceipt).where(
                        UploadTransportChunkReceipt.batch_id == first_race_id
                    )
                ) or 0)
            if selected_race_receipts != 1 or stale_race_receipts != 0:
                raise AssertionError("A late batch-detail response replaced the employee's newer explicit selection")

            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            upload_results = page.locator("#document-upload-status").get_by_role(
                "link", name="Открыть документ", exact=True
            )

            def receipt_location():
                target = upload_results.get_attribute("href") or ""
                if not target.startswith(base + "/upload-batches/") or "open_document=1" not in target:
                    raise AssertionError("Single file did not link to its receipt")
                response = page.request.get(target, max_redirects=0)
                if response.status != 303:
                    raise AssertionError("Single-file receipt did not resolve to one task")
                return response.headers["location"]

            ordinary_repeat_href = receipt_location()
            ordinary_repeat_operation_ids = [
                int(operation_id)
                for operation_id in parse_qs(urlsplit(ordinary_repeat_href).query).get("intake", [""])[0].split(",")
            ]
            with SessionLocal() as db:
                ordinary_repeat_batch_ids = set(db.scalars(
                    select(UploadTransportChunkReceipt.batch_id).where(
                        UploadTransportChunkReceipt.operation_id.in_(ordinary_repeat_operation_ids)
                    ).distinct()
                ))
                ordinary_repeat_receipt_count = int(db.scalar(
                    select(func.count()).select_from(UploadTransportChunkReceipt).where(
                        UploadTransportChunkReceipt.batch_id.in_(ordinary_repeat_batch_ids)
                    )
                ) or 0)
                ordinary_repeat_task_count = int(db.scalar(
                    select(func.count()).select_from(Task).where(
                        Task.intake_operation_id.in_(ordinary_repeat_operation_ids)
                    )
                ) or 0)
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            replay_href = receipt_location()
            replay_operation_ids = [
                int(operation_id)
                for operation_id in parse_qs(urlsplit(replay_href).query).get("intake", [""])[0].split(",")
            ]
            with SessionLocal() as db:
                replay_receipt_count = int(db.scalar(
                    select(func.count()).select_from(UploadTransportChunkReceipt).where(
                        UploadTransportChunkReceipt.batch_id.in_(ordinary_repeat_batch_ids)
                    )
                ) or 0)
                replay_task_count = int(db.scalar(
                    select(func.count()).select_from(Task).where(
                        Task.intake_operation_id.in_(ordinary_repeat_operation_ids)
                    )
                ) or 0)
            if (len(ordinary_repeat_operation_ids) != 1 or len(ordinary_repeat_batch_ids) != 1
                    or replay_operation_ids != ordinary_repeat_operation_ids
                    or replay_receipt_count != ordinary_repeat_receipt_count
                    or replay_task_count != ordinary_repeat_task_count):
                raise AssertionError("An ordinary shared upload repeat created duplicate batches, receipts, or tasks")

            upload_options = page.locator("#upload-options summary")
            new_run = page.locator('input[name="new_processing_run"]')
            expect(new_run).to_be_hidden()
            upload_options.click()
            expect(new_run).to_have_css("border-top-style", "solid")
            expect(new_run).to_have_css("border-top-width", "1px")
            new_run.press("Space")
            expect(new_run).to_be_checked()
            if "/ui-icons/" not in new_run.evaluate("checkbox => getComputedStyle(checkbox, '::after').maskImage"):
                raise AssertionError("The checked reprocessing control did not render its local checkmark")
            upload_options.click()
            expect(new_run).to_be_hidden()
            expect(upload_options.locator(".upload-reprocess-active")).to_be_visible()
            page.evaluate("""() => {
              const originalFetch = window.fetch.bind(window);
              window.__loseNextRegistration = true;
              window.fetch = (input, init) => {
                const url = new URL(typeof input === "string" ? input : input.url, location.href);
                // Force the manual fallback only when the automatic read also fails.
                if (window.__lostUploadRegistration && !window.__registrationReadBack &&
                    url.pathname === "/upload-batches" && url.searchParams.has("request_key")) {
                  window.__registrationReadBack = url.searchParams.get("request_key");
                  return Promise.resolve(new Response("", {status: 503, headers: {"Retry-After": "30"}}));
                }
                if (window.__loseNextRegistration && url.pathname === "/upload-batches" && init?.method === "POST") {
                  window.__loseNextRegistration = false;
                  window.__registrationKey = JSON.parse(init.body).request_key;
                  return originalFetch(input, init).then(async (response) => {
                    window.__lostUploadRegistration = await response.clone().json();
                    throw new Error("synthetic lost registration acknowledgement");
                  });
                }
                return originalFetch(input, init);
              };
            }""")
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text(
                "Не удалось подтвердить загрузку", timeout=30000
            )
            if not page.evaluate("!!window.__registrationKey && window.__registrationKey === window.__registrationReadBack"):
                raise AssertionError("The interrupted registration did not check its original key")
            lost_registration_id = page.evaluate("window.__lostUploadRegistration.id")
            lost_registration_button = page.locator(f'button[data-resume-batch="{lost_registration_id}"]')
            expect(lost_registration_button).to_be_visible()
            lost_registration_button.click()
            expect(page.locator("#document-upload-status")).to_contain_text("Партия выбрана")
            upload_options.click()
            new_run.uncheck()
            expect(upload_options.locator(".upload-reprocess-active")).to_be_hidden()
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            new_run_href = receipt_location()
            new_run_operation_ids = [
                int(operation_id)
                for operation_id in parse_qs(urlsplit(new_run_href).query).get("intake", [""])[0].split(",")
            ]
            with SessionLocal() as db:
                fresh_batch_ids = set(db.scalars(
                    select(UploadTransportChunkReceipt.batch_id).where(
                        UploadTransportChunkReceipt.operation_id.in_(new_run_operation_ids)
                    ).distinct()
                ))
                fresh_receipt_count = int(db.scalar(
                    select(func.count()).select_from(UploadTransportChunkReceipt).where(
                        UploadTransportChunkReceipt.batch_id.in_(fresh_batch_ids)
                    )
                ) or 0)
            if (len(new_run_operation_ids) != 1 or fresh_batch_ids != {lost_registration_id}
                    or fresh_batch_ids.intersection(registered_batches["raceIds"])
                    or fresh_receipt_count != 1):
                raise AssertionError("Resuming an interrupted explicit run did not preserve its exact batch receipt")
            page.locator('input[name="new_processing_run"]').uncheck()
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            post_new_run_href = receipt_location()
            post_new_run_operation_ids = [
                int(operation_id)
                for operation_id in parse_qs(urlsplit(post_new_run_href).query).get("intake", [""])[0].split(",")
            ]
            with SessionLocal() as db:
                post_new_run_receipt_count = int(db.scalar(
                    select(func.count()).select_from(UploadTransportChunkReceipt).where(
                        UploadTransportChunkReceipt.batch_id.in_(fresh_batch_ids)
                    )
                ) or 0)
                post_new_run_task_count = int(db.scalar(
                    select(func.count()).select_from(Task).where(
                        Task.intake_operation_id.in_(new_run_operation_ids)
                    )
                ) or 0)
            if (post_new_run_operation_ids != new_run_operation_ids
                    or post_new_run_receipt_count != fresh_receipt_count
                    or post_new_run_task_count != 1):
                raise AssertionError("An ordinary repeat after explicit-run recovery did not replay the recovered batch")
            # Lose only the POST response this time. The read should recover
            # the new registration and finish the transfer without another click.
            page.evaluate("window.__loseNextRegistration = true")
            page.locator('input[name="new_processing_run"]').check()
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            next_new_run_href = receipt_location()
            next_new_run_operation_ids = [
                int(operation_id)
                for operation_id in parse_qs(urlsplit(next_new_run_href).query).get("intake", [""])[0].split(",")
            ]
            with SessionLocal() as db:
                next_new_run_batch_ids = set(db.scalars(
                    select(UploadTransportChunkReceipt.batch_id).where(
                        UploadTransportChunkReceipt.operation_id.in_(next_new_run_operation_ids)
                    ).distinct()
                ))
            automatic_id = page.evaluate("window.__lostUploadRegistration.id")
            if (next_new_run_batch_ids != {automatic_id} or next_new_run_batch_ids == fresh_batch_ids
                    or next_new_run_operation_ids == new_run_operation_ids):
                raise AssertionError("A later intentional new run reused the recovered completed batch")
            page.locator('input[name="new_processing_run"]').uncheck()
            page.get_by_role("button", name="Загрузить").click()
            expect(page.locator("#document-upload-status")).to_contain_text(
                "Все части приняты", timeout=30000
            )
            latest_repeat_href = receipt_location()
            latest_repeat_ids = [
                int(operation_id)
                for operation_id in parse_qs(urlsplit(latest_repeat_href).query).get("intake", [""])[0].split(",")
            ]
            if latest_repeat_ids != next_new_run_operation_ids:
                raise AssertionError("An ordinary repeat did not replay the latest intentional run")

            operation_id, = latest_repeat_ids
            with SessionLocal() as db:
                queued = db.scalars(select(Task).where(Task.intake_operation_id == operation_id)).one()
                queued_id, queued_document_id = queued.id, queued.document_id
            page.goto(f"{base}/debtors/intake?registry=assignments&intake={operation_id}&status=queued")
            queued_row = page.locator("tbody tr").filter(has=page.locator(f"#task-dashboard-open-{queued_id}"))
            reject = queued_row.get_by_role("link", name="Отклонить…", exact=True)
            reject.click()
            page.get_by_role("link", name="Отмена", exact=True).click()
            expect(reject).to_be_visible()
            with SessionLocal() as db:
                if db.get(Task, queued_id).status != TaskStatus.new:
                    raise AssertionError("Cancelling rejection changed a queued document")
            reject.click()
            page.get_by_role("button", name="Подтвердить отклонение", exact=True).click()
            rejected_notice = page.get_by_role("status").filter(has_text=f"Задание №{queued_id} отклонено.")
            expect(rejected_notice).to_be_visible()
            expect(queued_row).to_have_count(0)
            result_query = parse_qs(urlsplit(page.url).query)
            if result_query != {"registry": ["assignments"], "intake": [str(operation_id)],
                                "status": ["queued"], "rejected": [str(queued_id)]}:
                raise AssertionError("Rejection lost the active document list filters")
            rejected_notice.get_by_role("link", name="Открыть задание", exact=True).click()
            expect(page.locator("#task-status")).to_contain_text("отклонён")
            expect(page.get_by_role("link", name="Отклонить…", exact=True)).to_have_count(0)
            with SessionLocal() as db:
                rejected_task = db.get(Task, queued_id)
                if rejected_task.status != TaskStatus.rejected or rejected_task.document_id != queued_document_id:
                    raise AssertionError("Rejection lost the original document association")
            common_upload = context.new_page()
            common_upload.goto(base + "/debtors/intake?registry=mixed")
            submit = common_upload.get_by_role("button", name="Загрузить документы", exact=True)
            expect(submit).to_be_hidden()
            expect(common_upload.locator("#upload-options")).to_be_hidden()
            common_upload.evaluate("""bytes => {
              const clipboardData = new DataTransfer();
              clipboardData.items.add(new File([Uint8Array.from(bytes)], "synthetic-clipboard.pdf", {
                type: "application/pdf",
              }));
              document.body.dispatchEvent(new ClipboardEvent("paste", {
                clipboardData, bubbles: true, cancelable: true,
              }));
            }""", list(_synthetic_pdf("Synthetic common upload from clipboard")))
            expect(common_upload.locator("#drop-selection")).to_have_text("Выбрано файлов: 1")
            expect(common_upload.locator("#upload-options summary")).to_be_visible()
            expect(common_upload.get_by_role("link", name="Открыть результаты", exact=True)).to_have_count(0)
            submit.click()
            document_link = common_upload.locator("#document-upload-status").get_by_role(
                "link", name="Открыть документ", exact=True
            )
            target = document_link.get_attribute("href", timeout=15000)
            document_link.click()
            common_upload.wait_for_url("**/tasks/*?intake=*")
            common_upload.goto(base + "/intake-history")
            clipboard_row = common_upload.get_by_role("row").filter(has_text="synthetic-clipboard.pdf")
            whole_batch = clipboard_row.get_by_role("link", name="Вся партия", exact=True)
            expect(whole_batch).to_have_attribute("href", target.partition("?")[0])
            whole_batch.click()
            expect(common_upload.get_by_role("heading", name="Результаты загрузки")).to_be_visible()
            common_upload.close()

            recovery_context.close()
            context.close()
            shared_browser.close()
            with SessionLocal() as db:
                receipts = list(
                    db.scalars(
                        select(UploadTransportChunkReceipt)
                        .where(UploadTransportChunkReceipt.batch_id == shared_batch_id)
                        .order_by(UploadTransportChunkReceipt.chunk_index)
                    )
                )
                task_count = int(db.scalar(
                    select(func.count()).select_from(Task).where(
                        Task.intake_operation_id.in_([receipt.operation_id for receipt in receipts])
                    )
                ) or 0)
            if (len(receipts) != 2 or receipts[0].operation_id != first_operation_id
                    or [receipt.accepted_by_id for receipt in receipts] != [user_id, observer_id]
                    or task_count != 2):
                raise AssertionError("Second employee did not resume only the missing chunk with original receipt identity preserved")
            for file_path in shared_files:
                file_path.unlink(missing_ok=True)

            result = {
                "synthetic_only": True,
                "chromium": "pass",
                "common_upload_clipboard_waits_for_explicit_submission": True,
                "shared_upload_batch_resumed_by_second_employee": True,
                "failed_batch_resume_lookup_blocks_legacy_upload": True,
                "shared_batch_work_page_empty_batch_is_explicit": True,
                "shared_batch_work_page_partial_receipt_scope_is_read_only": True,
                "shared_batch_work_cta_preselects_exact_batch_without_upload": True,
                "shared_batch_work_page_completed_operations_match_receipts": True,
                "explicit_reprocessing_plan_has_no_intake_effects": True,
                "explicit_reprocessing_upload_preserves_parent_and_links_operations": True,
                "shared_batch_reprocess_lost_ack_replayed_same_child": True,
                "shared_upload_batch_list_pagination": True,
                "late_batch_selection_response_fenced": True,
                "shared_upload_ordinary_repeat_replays_without_duplicate_tasks": True,
                "shared_upload_new_processing_run_is_distinct": True,
                "shared_upload_ordinary_repeat_after_new_run_replays_latest_batch": True,
                "shared_upload_interrupted_explicit_run_resumes_without_rotating_identity": True,
                "shared_upload_next_explicit_run_rotates_completed_identity": True,
                "package_created_through_ui": True,
                "package_search": True,
                "explicit_task_add_remove": True,
                "explicit_assignment_membership_add_remove_history": True,
                "same_debtor_assignments_stay_separate": True,
                "assignment_membership_visible_to_second_employee": True,
                "assignment_backlink_preserves_unsaved_input": True,
                "court_document_zip_and_review_survive_exact_reupload": True,
                "court_document_docx_roundtrip": court_document_docx_roundtrip,
                "stale_replay_rejected": True,
                "membership_history_visible": True,
                "membership_history_pagination": True,
                "source_occurrence_filename_visible": True,
                "package_list_pagination": True,
                "candidate_pagination": True,
                "task_review_active_package_links": True,
                "task_review_links_follow_remove_readd": True,
                "task_review_case_number_does_not_auto_link": True,
                "task_review_links_visible_to_second_employee": True,
                "upload_scoped_review_return_and_continue": True,
                "review_continuation_keeps_exact_operation_and_confirms_explicitly": True,
                "stale_review_conflict_recovery_keeps_exact_operation": True,
                "review_conflict_restores_only_explicit_proposals": True,
                "review_conflict_fresh_token_refuses_a_third_concurrent_edit": True,
                "assignment_source_acts_switch_without_losing_unsaved_values": True,
                "assignment_preview_timeout_retries_the_selected_act": True,
                "assignment_source_occurrence_names_are_exact": True,
                "removed_assignment_evidence_membership_hides_after_refresh": True,
                "manual_assignment_does_not_borrow_debtor_card_source": True,
                "manual_assignment_package_documents_review_preserves_unsaved_input": True,
                "package_evidence_revalidates_task_membership_before_open": True,
                "package_evidence_revalidates_assignment_membership": True,
                "assignment_evidence_view_is_read_only": True,
                "assignment_revision_diffs_and_two_employee_attribution": True,
                "assignment_revision_view_preserves_unsaved_form_and_is_read_only": True,
                "debtor_card_revision_diffs_and_two_employee_attribution": True,
                "debtor_card_revision_view_preserves_unsaved_form_and_is_read_only": True,
                "debtor_card_initial_revision_has_no_previous_snapshot": True,
                "confirmed_ocr_retry_creates_one_clean_linked_child": True,
                "ocr_retry_replay_returns_same_child": True,
                "ocr_retry_review_queue_and_sequential_review": True,
                "multipage_tiff_upload_to_review": True,
                "multipage_tiff_page_preview_navigation_no_review_mutation": True,
                "corrupt_raster_keeps_last_page_and_can_be_retried": True,
                "multipage_tiff_preview_on_stale_and_recovery_views": True,
                "shared_intake_history_follows_exact_ocr_retry_chain": True,
                "retried_original_pdf_reaches_review_after_local_ocr": True,
                "intake_history_visible_after_app_restart": True,
                "intake_history_visible_to_second_employee_without_local_storage": True,
                "intake_history_operation_identity_and_pagination": True,
                "intake_history_filename_search_private_post": True,
                "intake_history_navigation_created_no_tasks": True,
                "lost_redis_ocr_delivery_recovered_in_chromium": True,
                "recovery_preserved_task_identity_and_audit": True,
                "second_employee_recovery_deduplicated_active_delivery": True,
                "external_sro_accessed": False,
            }
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, sort_keys=True) + "\n", encoding="utf-8")
            print(json.dumps(result, sort_keys=True))
            return 0
    finally:
        stop_app(process)
        for evidence_path in evidence_paths:
            evidence_path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
