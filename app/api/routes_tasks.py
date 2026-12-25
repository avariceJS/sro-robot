"""Задания: список, загрузка, проверка полей."""

from __future__ import annotations

import hashlib
import html
import logging
import re
import secrets
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request
from PIL import Image
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.datastructures import UploadFile as StarletteUploadFile
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from sro_robot.scenarios import SCENARIOS

from .. import training
from ..db.base import get_session
from ..db.models import (
    MAX_INTAKE_FILENAME_CHARACTERS,
    DebtorCardDraft,
    Document,
    IntakeItem,
    IntakeSource,
    OcrRetryRun,
    Task,
    TaskStatus,
    UploadTransportBatch,
    UploadTransportBatchItem,
    UploadTransportChunkReceipt,
    User,
)
from ..settings import settings
from ..services import bulk, case_packages, fields, kad_import, kad_metrics, kad_operations, mixed_intake, ocr_retries, outbox, tasks
from ..services.artifacts import (
    image_within_inline_preview_limit,
    read_document,
    read_screenshot,
    render_heic_preview,
    render_photo_page,
)
from ..services.tiff_preview import (
    TIFF_PREVIEW_MAX_INPUT_BYTES,
    TIFF_PREVIEW_SLOTS,
    TiffPreviewError,
    TiffPreviewLimitError,
    TiffPreviewPageError,
    TiffPreviewTimeout,
    render_tiff_preview,
)
from ..services.fields import scenario_of
from ..services.page_text import PAGE_TEXT_SLOTS, selectable_page_lines
from ..services.review_highlights import page_highlights
from ..services import assignments, kad_review, person_submission, sro_person_preview, training_registry
from ..services.assignments import ENTITY_CARD_FIELDS, PREPARATION_KEY, reviewed_debtor_match
from ..observability import request_id_from_scope
from ..web.templates import templates
from sro_robot.core.validators import normalize_case_number
from sro_robot.core.ocr import (
    OFFICE_PHOTO_FORMATS,
    IMAGE_SUFFIXES,
    ImagePixelLimitExceeded,
    MAX_CONFIGURED_TIFF_FRAMES,
    UnsupportedMultiFrameImage,
)
from ..workers.queues import (
    QueueUnavailable,
    enqueue_person_submission,
    enqueue_sro_form_preview,
    enqueue_sro_preview_refresh,
)
from .deps import current_user, require_form_employee
from .params import DatabaseId, MAX_DATABASE_ID
from .review_conflicts import (
    person_preview_autostart, person_window_available, review_assignment_context,
    review_conflict_response, review_recovery_response,
)

router = APIRouter(tags=["tasks"])
logger = logging.getLogger(__name__)
BULK_STATUS_FILTERS = frozenset({
    "queued", "processing", "prepared", "needs_review", "failed", "other",
})
ACTIVE_TASK_STATUSES = frozenset({
    TaskStatus.new,
    TaskStatus.recognizing,
    TaskStatus.writing,
    TaskStatus.awaiting_preview,
})
MAX_INTAKE_OPERATION_IDS = 100
MAX_PAGE_NUMBER = 1_000_000
SUPPORTED_UPLOAD_SUFFIXES = frozenset((*IMAGE_SUFFIXES, ".pdf"))


def _supported_upload_filename(filename: str) -> bool:
    return Path(filename).suffix.casefold() in SUPPORTED_UPLOAD_SUFFIXES


def _dashboard_filters(
    request: Request,
) -> tuple[list[int] | None, str | None, int, tuple[str, datetime, int] | None]:
    operation_ids = _parse_operation_ids(request.query_params.get("intake"))
    status = request.query_params.get("status") or None
    if status is not None and status not in BULK_STATUS_FILTERS:
        raise HTTPException(status_code=422, detail="Некорректный фильтр статуса")
    raw_page = request.query_params.get("page", "1")
    if not re.fullmatch(r"[1-9][0-9]{0,5}", raw_page):
        raise HTTPException(status_code=422, detail="Некорректная страница")
    page = int(raw_page)
    if page > MAX_PAGE_NUMBER:
        raise HTTPException(status_code=422, detail="Некорректная страница")
    cursor = None
    cursor_values = []
    for direction in ("before", "after"):
        raw_created = request.query_params.get(f"{direction}_created_at")
        raw_id = request.query_params.get(f"{direction}_id")
        if (raw_created is None) != (raw_id is None):
            raise HTTPException(status_code=422, detail="Некорректный курсор страницы")
        if raw_created is not None:
            if len(raw_created) > 64:
                raise HTTPException(status_code=422, detail="Некорректный курсор страницы")
            try:
                created_at = datetime.fromisoformat(raw_created)
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail="Некорректный курсор страницы") from exc
            task_id = _positive_dashboard_id(raw_id)
            if created_at.tzinfo is None or task_id is None:
                raise HTTPException(status_code=422, detail="Некорректный курсор страницы")
            cursor_values.append((direction, created_at, task_id))
    if len(cursor_values) > 1:
        raise HTTPException(status_code=422, detail="Некорректный курсор страницы")
    if cursor_values:
        if page != 1:
            raise HTTPException(status_code=422, detail="Некорректный курсор страницы")
        cursor = cursor_values[0]
    return operation_ids, status, page, cursor


def _parse_operation_ids(raw_intake: str | None) -> list[int] | None:
    operation_ids: list[int] | None = None
    if raw_intake is not None:
        parts = raw_intake.split(",")
        if not parts or len(parts) > MAX_INTAKE_OPERATION_IDS or any(
            _positive_dashboard_id(part) is None for part in parts
        ):
            raise HTTPException(status_code=422, detail="Некорректный список пакетов")
        operation_ids = [int(part) for part in parts]
        if len(set(operation_ids)) != len(operation_ids):
            raise HTTPException(status_code=422, detail="Некорректный список пакетов")
    return operation_ids


def _review_operation_scope(db: Session, task: Task, raw_intake: str | None) -> list[int] | None:
    operation_ids = _parse_operation_ids(raw_intake)
    if (
        not operation_ids
        or task.intake_operation_id not in operation_ids
        or task.intake_item_id is None
    ):
        return None
    item = db.get(IntakeItem, task.intake_item_id)
    if (
        item is None
        or item.operation_id != task.intake_operation_id
        or item.source not in bulk.UPLOAD_INTAKE_SOURCES
    ):
        return None
    return operation_ids


def _ocr_retry_review_scope(db: Session, task: Task, raw_operation_id: str | None) -> int | None:
    operation_id = _positive_dashboard_id(raw_operation_id)
    if (
        operation_id is None
        or task.intake_item_id is not None
        or task.intake_operation_id is not None
    ):
        return None
    if db.scalar(
        select(IntakeItem.id)
        .where(
            IntakeItem.operation_id == operation_id,
            ~IntakeItem.source.in_(bulk.UPLOAD_INTAKE_SOURCES),
        )
        .limit(1)
    ) is not None:
        return None
    item_id = db.scalar(
        select(IntakeItem.id)
        .join(OcrRetryRun, OcrRetryRun.source_intake_item_id == IntakeItem.id)
        .where(
            OcrRetryRun.child_task_id == task.id,
            OcrRetryRun.source_operation_id == operation_id,
            OcrRetryRun.document_id == task.document_id,
            IntakeItem.operation_id == OcrRetryRun.source_operation_id,
            IntakeItem.document_id == OcrRetryRun.document_id,
            IntakeItem.source.in_(bulk.UPLOAD_INTAKE_SOURCES),
        )
        .limit(1)
    )
    return operation_id if item_id is not None else None


def _scope_task_url(task_id: int, operation_ids: list[int] | None) -> str:
    url = f"/tasks/{task_id}"
    if operation_ids:
        url += "?" + urlencode({"intake": ",".join(str(value) for value in operation_ids)})
    return url


def _review_continuation_base_url(
    db: Session, task: Task, operation_ids: list[int] | None, continue_review: bool,
    ocr_review_operation_id: int | None = None,
) -> str:
    if ocr_review_operation_id is not None:
        if continue_review:
            next_task_id = bulk.next_ocr_retry_review_task_id(
                db, ocr_review_operation_id, task
            )
            if next_task_id is not None:
                return f"/tasks/{next_task_id}?" + urlencode({
                    "ocr_review_operation": ocr_review_operation_id,
                })
            return f"/intake-history/{ocr_review_operation_id}/ocr-attempts"
        return f"/tasks/{task.id}?" + urlencode({
            "ocr_review_operation": ocr_review_operation_id,
        })
    if not operation_ids:
        return f"/tasks/{task.id}"
    intake_query = ",".join(str(value) for value in operation_ids)
    if continue_review:
        next_task_id = bulk.next_upload_review_task_id(db, operation_ids, task)
        if next_task_id is not None:
            return _scope_task_url(next_task_id, operation_ids)
        return "/debtors/intake?" + urlencode({"intake": intake_query, "status": "needs_review"})
    return _scope_task_url(task.id, operation_ids)


def _review_continuation_url(db, task, operation_ids, continue_review,
                             ocr_review_operation_id=None, registry=None):
    url = _review_continuation_base_url(db, task, operation_ids, continue_review, ocr_review_operation_id)
    if registry in {"persons", "organizations", "assignments"}:
        url += ("&" if "?" in url else "?") + urlencode({"registry": registry})
    return url


def _positive_dashboard_id(value: str | None) -> int | None:
    if value is None or not re.fullmatch(r"[1-9][0-9]{0,9}", value):
        return None
    parsed = int(value)
    return parsed if parsed <= MAX_DATABASE_ID else None


def _dashboard_context(db: Session, request: Request) -> dict[str, object]:
    operation_ids, status, page, cursor = _dashboard_filters(request)
    context = bulk.bulk_task_context(
        db,
        operation_ids=operation_ids,
        status=status,
        page=page,
        cursor=cursor,
    )
    pages = max(1, int(context["pages"]))
    page = min(int(context["page"]), pages)
    filters = {}
    if operation_ids:
        filters["intake"] = ",".join(str(value) for value in operation_ids)
    if status:
        filters["status"] = status
    registry = request.query_params.get("registry")
    if registry in {"persons", "organizations", "assignments"}:
        filters["registry"] = registry
    poll_filters = dict(filters)
    if cursor:
        poll_filters[f"{cursor[0]}_created_at"] = cursor[1].isoformat()
        poll_filters[f"{cursor[0]}_id"] = str(cursor[2])
    elif page > 1:
        poll_filters["page"] = str(page)
    def cursor_url(name: str) -> str:
        cursor_value = context.get(f"{name}_cursor")
        if not cursor_value:
            return ""
        direction = "after" if name == "previous" else "before"
        return str(request.url_for("tasks_page")) + "?" + urlencode({
            **filters,
            f"{direction}_created_at": cursor_value[0].isoformat(),
            f"{direction}_id": cursor_value[1],
        })
    context.update({
        "operation_ids": operation_ids or [],
        "intake_query": ",".join(str(value) for value in operation_ids or []),
        "status_filter": status or "",
        "page": page,
        "pages": pages,
        "worklist_query": poll_filters,
        "poll_url": str(request.url_for("refresh_task_rows")) +
                    ("?" + urlencode(poll_filters) if poll_filters else ""),
        "previous_url": cursor_url("previous"),
        "next_url": cursor_url("next"),
    })
    return context


def _queue_unavailable(exc: QueueUnavailable, request_id: str | None) -> HTTPException:
    logger.warning(
        "Background queue admission unavailable request_id=%s error_type=%s",
        request_id or "unavailable",
        exc.error_type,
    )
    return HTTPException(
        status_code=503,
        detail="Ответ не получен, но задача могла быть поставлена в очередь. Проверьте её состояние перед повтором.",
        headers={"Retry-After": "5"},
    )


def _require_task(db: Session, task_id: int) -> Task:
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Задание не найдено")
    return task


def _task_source_batch_work_url(db: Session, task: Task) -> str | None:
    """Link only the exact accepted manifest occurrence that created this task."""
    if task.intake_item_id is None or task.intake_operation_id is None:
        return None
    batch_id = db.scalar(
        select(UploadTransportBatch.id)
        .join(UploadTransportChunkReceipt,
              UploadTransportChunkReceipt.batch_id == UploadTransportBatch.id)
        .join(IntakeItem, and_(
            IntakeItem.operation_id == UploadTransportChunkReceipt.operation_id,
            IntakeItem.id == task.intake_item_id,
            IntakeItem.document_id == task.document_id,
        ))
        .join(UploadTransportBatchItem, and_(
            UploadTransportBatchItem.batch_id == UploadTransportBatch.id,
            UploadTransportBatchItem.chunk_index == UploadTransportChunkReceipt.chunk_index,
            UploadTransportBatchItem.file_index == (
                UploadTransportChunkReceipt.chunk_index * UploadTransportBatch.files_per_chunk
                + IntakeItem.item_index
            ),
            UploadTransportBatchItem.filename == IntakeItem.filename,
        ))
        .join(Document, and_(
            Document.id == task.document_id,
            Document.content_hash == UploadTransportBatchItem.content_sha256,
        ))
        .where(UploadTransportChunkReceipt.operation_id == task.intake_operation_id)
    )
    if batch_id is None:
        return None
    registry = mixed_intake.route_for_task(task).registry
    if registry not in mixed_intake.FOLDERS:
        return None
    return f"/upload-batches/{batch_id}/work?registry={registry}"


async def _values_from_form(request: Request, task: Task) -> dict[str, str]:
    form = await request.form()
    scenario = scenario_of(task)
    return {spec.attr: str(form.get(spec.attr, "") or "") for spec in scenario.fields}


@router.post("/tasks/{task_id}/review-recovery", name="task_restore_review_proposals")
async def task_restore_review_proposals(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    """Reopen current review values and show stale proposals without saving them."""
    task = _require_task(db, task_id)
    form = await request.form()
    submitted_values = await _values_from_form(request, task)
    operation_ids = _review_operation_scope(
        db, task, str(form.get("intake", "")) or None
    )
    ocr_review_operation_id = _ocr_retry_review_scope(
        db, task, str(form.get("ocr_review_operation", "")) or None
    )
    return review_recovery_response(
        request, task, user, db, submitted_values,
        operation_ids=operation_ids,
        ocr_review_operation_id=ocr_review_operation_id,
    )


@router.post("/debtors/intake/case-work")
def kad_case_work(
    case_number: str = Form(..., max_length=64),
    employee: int = Form(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    if employee != user.id:
        raise HTTPException(409, "Учётная запись изменилась")
    number = normalize_case_number(case_number)
    if not re.fullmatch(r"А[0-9]{1,3}-[0-9]+/[0-9]{4}", number):
        raise HTTPException(422, "Проверьте номер дела")
    return JSONResponse(bulk.kad_case_work(db, number), headers={"Cache-Control": "no-store"})


@router.get("/debtors/intake", name="tasks_page")
def tasks_page(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    # The dedicated mixed entry is upload-only; its exact folders are created
    # from batch receipts after intake, so no unrelated task worklist is read.
    mixed_upload = request.query_params.get("registry") == "mixed"
    if "resume_batch" in request.query_params and not mixed_upload:
        return RedirectResponse(str(request.url_for("tasks_page").include_query_params(
            registry="mixed", resume_batch=request.query_params["resume_batch"],
        )) + "#document-upload", status_code=303)
    if not mixed_upload and "intake" in request.query_params:
        dashboard = _dashboard_context(db, request)
    else:
        _dashboard_filters(request)
        dashboard = {}
    if not request.query_params:
        dashboard["local_review_result"] = request.scope.get("session", {}).pop("local_review_result", None)
    rejected_id = _positive_dashboard_id(request.query_params.get("rejected")) if dashboard.get("operation_ids") else None
    if rejected_id is not None and db.scalar(select(Task.status).where(Task.id == rejected_id)) == TaskStatus.rejected:
        dashboard["rejected_task_id"] = rejected_id
        if not any(row["task"].id == rejected_id for row in dashboard["task_rows"]):
            dashboard["rejected_task_url"] = request.url_for("task_page", task_id=rejected_id).include_query_params(
                **{key: value for key, value in dashboard["worklist_query"].items() if key in {"registry", "intake"}},
            )
    choose_another = "choose_act_for" in request.query_params
    retry_source = {} if mixed_upload or dashboard.get("operation_ids") else _kad_search_retry_source(
        db, request.query_params.get("choose_act_for" if choose_another else "retry_kad_task"),
        review_owner=user.id if choose_another else None,
    )
    return templates.TemplateResponse(
        request,
        "tasks.html",
        {
            "user": user,
            **dashboard,
            "kad_retry_case": retry_source.get("caseNumber", ""),
            "kad_retry_date": "" if choose_another else retry_source.get("actDate", ""),
            "kad_choose_another": choose_another and bool(retry_source),
            "kad_store_listings": [
                (browser, url) for browser, url in (
                    ("Chrome", settings.kad_chrome_store_url),
                    ("Edge", settings.kad_edge_store_url),
                    ("Firefox", settings.kad_firefox_store_url),
                ) if url
            ],
            "kad_local_download": (
                settings.debug
                and request.url.scheme == "http"
                and request.url.hostname in {"127.0.0.1", "localhost"}
                and request.url.port == 8000
            ),
            "upload_idempotency_key": secrets.token_hex(24) if mixed_upload else None,
            "upload_max_files": settings.upload_max_files,
            "upload_max_batch_files": settings.upload_max_batch_files,
            "upload_max_file_bytes": settings.upload_max_file_bytes,
            "upload_max_batch_bytes": settings.upload_max_batch_bytes,
            "recognition_only": settings.sro_recognition_only,
        },
    )


def _kad_search_retry_source(db: Session, value: str | None, *, review_owner: int | None = None) -> dict:
    task_id = _positive_dashboard_id(value)
    if task_id is None:
        return {}
    task = db.get(Task, task_id)
    if task is None:
        return {}
    if review_owner is not None:
        if task.status not in (TaskStatus.needs_review, TaskStatus.failed):
            return {}
        if bulk.personal_kad_stage(db, review_owner, task_id) not in ("review", "problem", "closed"):
            return {}
    elif task.status != TaskStatus.failed:
        return {}
    source = task.recognized.get(kad_import.SOURCE_KEY) if isinstance(task.recognized, dict) else None
    try:
        return kad_import.validate_source(source, allow_stored_pdf=True)
    except ValueError:
        return {}


@router.get("/debtors/intake/metrics", name="kad_metrics_page")
def kad_metrics_page(
    request: Request,
    days: int = 7,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    if days not in (1, 7, 30, 90):
        raise HTTPException(422, "Выберите период отчёта")
    return templates.TemplateResponse(
        request, "kad_metrics.html", {"user": user, "days": days, **kad_metrics.office_metrics(db, days)},
        headers={"Cache-Control": "no-store"},
    )


@router.api_route("/intake-history", methods=["GET", "POST"], name="intake_history_page")
def intake_history_page_route(
    request: Request,
    filename_form: str = Form(default="", alias="filename"),
    kad_search: str = Form(default="", max_length=120),
    page_form: str = Form(default="1", alias="page"),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    filename_query = ""
    if request.method == "POST":
        filename_query = filename_form.strip()
        if len(filename_query) > MAX_INTAKE_FILENAME_CHARACTERS:
            raise HTTPException(status_code=422, detail="Поисковая строка слишком длинная")
        raw_page = page_form
    else:
        raw_page = request.query_params.get("page", "1")
    page = _positive_dashboard_id(raw_page)
    if page is None or page > MAX_PAGE_NUMBER:
        raise HTTPException(status_code=422, detail="Некорректная страница журнала загрузок")
    if request.query_params.get("source") == "kad":
        history = bulk.personal_kad_history_page(
            db, user.id, page, ready=request.query_params.get("ready") == "1",
            held=kad_review.held(request, user.id), view=request.query_params.get("view"),
            query=kad_search.strip() if request.method == "POST" else "",
        )
        headers = {"Cache-Control": "private, no-store"}
        fragment = request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "kad-receipts"
        revision = ""
        if history["totals"]["processing"]:
            revision = hashlib.sha256(repr((user.id, training.active(), history)).encode()).hexdigest()
        if fragment and revision and request.headers.get("X-Queue-Version") == revision:
            return Response(status_code=204, headers=headers)
        return templates.TemplateResponse(
            request, "_kad_receipts.html" if fragment else "kad_intake_history.html",
            {"user": user, **history, "revision": revision,
             "kad_notice": None if fragment else kad_review.take_result(request, user.id)},
            headers=headers,
        )
    history = bulk.intake_history_page(db, page, filename_query)
    recovery_state = request.query_params.get("recovery", "")
    if recovery_state not in {"", "none", "queued", "pending", "started", "mixed"}:
        recovery_state = ""
    try:
        recovery_queued = max(0, min(100, int(request.query_params.get("queued", "0"))))
        recovery_pending = max(0, min(100, int(request.query_params.get("pending", "0"))))
        recovery_started = max(0, min(100, int(request.query_params.get("started", "0"))))
    except ValueError:
        recovery_queued = recovery_pending = recovery_started = 0
    return templates.TemplateResponse(
        request,
        "intake_history.html",
        {
            "user": user,
            **history,
            "recovery_state": recovery_state,
            "recovery_queued": recovery_queued,
            "recovery_pending": recovery_pending,
            "recovery_started": recovery_started,
        },
    )


@router.get(
    "/intake-history/{operation_id}/ocr-attempts",
    name="intake_ocr_attempts_page",
)
def intake_ocr_attempts_page_route(
    operation_id: DatabaseId,
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    try:
        context = bulk.intake_ocr_attempts(db, operation_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Загрузка не найдена") from None
    return templates.TemplateResponse(
        request,
        "intake_ocr_attempts.html",
        {"user": user, **context},
    )


@router.get(
    "/intake-history/{operation_id}/ocr-reviews",
    name="intake_ocr_retry_reviews_page",
)
def intake_ocr_retry_reviews_page_route(
    operation_id: DatabaseId,
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    raw_page = request.query_params.get("page", "1")
    page = _positive_dashboard_id(raw_page)
    if page is None or page > MAX_PAGE_NUMBER:
        raise HTTPException(status_code=422, detail="Некорректная страница проверки OCR")
    try:
        context = bulk.intake_ocr_retry_review_queue(db, operation_id, page)
    except LookupError:
        raise HTTPException(status_code=404, detail="Загрузка OCR не найдена") from None
    return templates.TemplateResponse(
        request,
        "intake_ocr_retry_reviews.html",
        {"user": user, **context},
    )


@router.get(
    "/intake-history/{operation_id}/ocr-attempts/{item_id}",
    name="intake_ocr_attempt_chain_page",
)
def intake_ocr_attempt_chain_page_route(
    operation_id: DatabaseId,
    item_id: DatabaseId,
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    raw_after = request.query_params.get("after")
    after_task_id = None
    if raw_after is not None:
        after_task_id = _positive_dashboard_id(raw_after)
        if after_task_id is None:
            raise HTTPException(status_code=422, detail="Некорректная страница истории OCR")
    try:
        context = bulk.intake_ocr_attempt_chain(
            db,
            operation_id=operation_id,
            item_id=item_id,
            after_task_id=after_task_id,
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Поступление или попытка не найдены") from None
    return templates.TemplateResponse(
        request,
        "intake_ocr_attempt_chain.html",
        {"user": user, **context},
    )


@router.post("/intake-history/{operation_id}/recover", name="recover_intake_operation")
def recover_intake_operation_route(
    request: Request,
    operation_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    try:
        intent_ids = bulk.prepare_intake_recovery(
            db,
            operation_id=operation_id,
            user_id=user.id,
            request_id=request_id_from_scope(request.scope),
        )
        db.commit()
    except LookupError:
        db.rollback()
        raise HTTPException(status_code=404, detail="Загрузка не найдена") from None
    except Exception:
        db.rollback()
        raise

    if not intent_ids:
        return RedirectResponse("/intake-history?recovery=none", status_code=303)

    confirmed = 0
    pending = 0
    already_started = 0
    for intent_id in intent_ids:
        try:
            outcome = outbox.dispatch_intent(db, intent_id)
            if outcome == outbox.DispatchOutcome.CONFIRMED:
                confirmed += 1
            elif outcome == outbox.DispatchOutcome.ALREADY_STARTED:
                already_started += 1
            else:
                pending += 1
        except QueueUnavailable:
            # The durable outbox retains uncertain/unavailable work. Never
            # report it as confirmed until Redis accepted the delivery.
            pending += 1
    nonzero_outcomes = sum(bool(count) for count in (confirmed, pending, already_started))
    if nonzero_outcomes > 1:
        state = "mixed"
    elif confirmed:
        state = "queued"
    elif already_started:
        state = "started"
    else:
        state = "pending"
    return RedirectResponse(
        f"/intake-history?recovery={state}&queued={confirmed}&pending={pending}&started={already_started}",
        status_code=303,
    )


@router.get("/", name="home_page")
def home_page(user: User = Depends(current_user)):
    """Open the court act search after sign-in."""
    return RedirectResponse("/debtors/intake", status_code=303)


@router.get("/tasks/{task_id}/document", name="task_document")
def task_document(
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> Response:
    """Return the original source as a bounded, hash-verified attachment."""
    task = _require_task(db, task_id)
    document = task.document
    if document is None:
        raise HTTPException(status_code=404, detail="Исходный документ не найден")
    try:
        content, media_type, suffix = read_document(
            str(document.stored_path),
            str(document.content_hash),
            training.upload_dir(),
            settings.upload_max_file_bytes,
        )
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=404, detail="Исходный документ недоступен") from None
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="source-document{suffix}"',
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _document_text_frame(
    frame: Annotated[str | None, Header(alias="X-Document-Frame", pattern=r"^[a-f0-9]{64}$")] = None,
) -> Iterator[str | None]:
    if frame is None:
        yield None
        return
    if not PAGE_TEXT_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="Распознавание занято", headers={"Retry-After": "2"})
    try:
        yield frame
    finally:
        PAGE_TEXT_SLOTS.release()


def _raster_page_response(
    preview: bytes, mime: str, page: int, count: int, frame: str | None,
    *, headers: dict[str, str], pdf: bytes | None = None, recognized: dict | None = None,
) -> Response:
    digest = hashlib.sha256(preview).hexdigest()
    headers = {
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "X-Document-Page": str(page), "X-Document-Page-Count": str(count),
        "X-Document-Frame": digest, **headers,
    }
    if frame is None:
        return Response(preview, media_type=mime, headers=headers)
    if frame != digest:
        raise HTTPException(status_code=409, detail="Страница изменилась. Обновите просмотр.")
    try:
        lines, rotation = selectable_page_lines(preview, pdf=pdf, page=page)
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Распознавание страницы заняло слишком много времени.") from None
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(status_code=422, detail="Текст страницы недоступен.") from None
    marks = page_highlights(lines, recognized or {}, page)
    return JSONResponse(
        {"lines": lines, "rotation": rotation, **({"marks": marks} if marks else {})},
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/tasks/{task_id}/document/preview", name="task_document_preview")
def task_document_preview(
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    page: int = Query(1, ge=1, le=MAX_CONFIGURED_TIFF_FRAMES),
    raster: bool = Query(False),
    frame: Annotated[str | None, Depends(_document_text_frame)] = None,
    review_snapshot: Annotated[str | None, Header(alias="X-Review-Token")] = None,
) -> Response:
    """Render supported source documents inline after private hash verification."""
    task = _require_task(db, task_id)
    document = task.document
    if document is None:
        raise HTTPException(status_code=404, detail="Исходный документ не найден")
    document_suffix = Path(str(document.stored_path)).suffix.casefold()
    read_limit = settings.upload_max_file_bytes
    if document_suffix in {".tif", ".tiff"}:
        read_limit = min(read_limit, TIFF_PREVIEW_MAX_INPUT_BYTES)
    try:
        content, media_type, suffix = read_document(
            str(document.stored_path),
            str(document.content_hash),
            training.upload_dir(),
            read_limit,
        )
    except (OSError, ValueError, TypeError):
        if document_suffix in {".tif", ".tiff"}:
            raise HTTPException(
                status_code=415,
                detail="Предпросмотр TIFF недоступен из-за формата или размера. Скачайте оригинал.",
            ) from None
        raise HTTPException(status_code=404, detail="Исходный документ недоступен") from None
    # The same page pixels can survive a new recognition or employee edit.
    recognized = None
    if frame and review_snapshot and review_snapshot == tasks.review_token(task):
        recognized = task.recognized
    # Text requests already hold their own slot. They must leave the image
    # slot available when the employee switches pages during recognition.
    if suffix in OFFICE_PHOTO_FORMATS and (raster is True or suffix in {".bmp", ".webp"}):
        turn = (task.recognized or {}).get("_photo_turn_v1", 0)
        db.rollback()
        if frame is None and not TIFF_PREVIEW_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=503, detail="Предпросмотр занят", headers={"Retry-After": "2"})
        try:
            preview, mime, count, split = render_photo_page(
                content, suffix.casefold(), page, settings.ocr_max_image_pixels,
                turn,
            )
        except IndexError:
            raise HTTPException(status_code=416, detail="Страница фотографии не найдена") from None
        except (OSError, ValueError, ImagePixelLimitExceeded, UnsupportedMultiFrameImage,
                Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise HTTPException(status_code=415, detail="Предпросмотр фотографии недоступен") from None
        finally:
            if frame is None:
                TIFF_PREVIEW_SLOTS.release()
        return _raster_page_response(preview, mime, page, count, frame, recognized=recognized, headers={
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Photo-Spread": "1" if count == 2 else "0",
            **({"X-Photo-Split": str(split)} if split is not None else {}),
        })
    if suffix.casefold() == ".pdf" and raster is True:
        from ..services.pdf_preview import render_pdf_preview

        db.rollback()  # Poppler only needs the PDF bytes from the completed read.
        if frame is None and not TIFF_PREVIEW_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=503, detail="Предпросмотр занят", headers={"Retry-After": "2"})
        try:
            try:
                preview, page_count = render_pdf_preview(content, page_number=page, max_pages=settings.ocr_max_pdf_pages)
            except IndexError:
                raise HTTPException(status_code=416, detail="Страница документа не найдена") from None
            except TimeoutError:
                raise HTTPException(status_code=504, detail="Предпросмотр PDF занял слишком много времени. Повторите просмотр.") from None
            except Exception:
                raise HTTPException(status_code=422, detail="Предпросмотр PDF недоступен. Скачайте оригинал.") from None
        finally:
            if frame is None:
                TIFF_PREVIEW_SLOTS.release()
        return _raster_page_response(
            preview, "image/png", page, page_count, frame, pdf=content, recognized=recognized,
            headers={"Content-Disposition": 'inline; filename="source-document-page.png"'},
        )
    if suffix.casefold() in {".tif", ".tiff"}:
        db.rollback()
        if frame is None and not TIFF_PREVIEW_SLOTS.acquire(blocking=False):
            raise HTTPException(
                status_code=503,
                detail="Предпросмотр страницы временно занят. Повторите попытку через несколько секунд.",
                headers={"Retry-After": "2"},
            )
        try:
            try:
                preview, page_count = render_tiff_preview(
                    content,
                    page_number=page,
                    max_frames=settings.ocr_max_tiff_frames,
                    max_image_pixels=settings.ocr_max_image_pixels,
                )
            except TiffPreviewPageError:
                raise HTTPException(status_code=416, detail="Страница документа не найдена") from None
            except TiffPreviewLimitError:
                raise HTTPException(
                    status_code=415,
                    detail="Предпросмотр TIFF превышает ограничения безопасного декодирования. Скачайте оригинал.",
                ) from None
            except TiffPreviewTimeout:
                raise HTTPException(
                    status_code=504,
                    detail="Предпросмотр страницы TIFF занял слишком много времени. Скачайте оригинал.",
                ) from None
            except TiffPreviewError:
                raise HTTPException(
                    status_code=422,
                    detail="Предпросмотр этой страницы TIFF недоступен. Скачайте оригинал.",
                ) from None
        finally:
            if frame is None:
                TIFF_PREVIEW_SLOTS.release()
        return _raster_page_response(
            preview, "image/png", page, page_count, frame, recognized=recognized,
            headers={
                "Content-Disposition": 'inline; filename="source-document-page.png"',
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )
    if frame is not None:
        raise HTTPException(status_code=415, detail="Выделение текста доступно в постраничном просмотре.")
    if suffix.casefold() == ".heic":
        if page != 1:
            raise HTTPException(status_code=416, detail="Страница HEIC не найдена")
        try:
            preview, dimensions = render_heic_preview(
                content, max_image_pixels=settings.ocr_max_image_pixels,
            )
        except (ImagePixelLimitExceeded, UnsupportedMultiFrameImage):
            raise HTTPException(
                status_code=415,
                detail="Предпросмотр HEIC превышает ограничения безопасного декодирования. Скачайте оригинал.",
            ) from None
        except (OSError, ValueError, TypeError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise HTTPException(
                status_code=422,
                detail="Предпросмотр HEIC недоступен для этого файла. Скачайте оригинал.",
            ) from None
        return Response(
            preview,
            media_type="image/jpeg",
            headers={
                "Content-Disposition": 'inline; filename="source-document.jpg"',
                "Cache-Control": "private, no-store",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "X-Content-Type-Options": "nosniff",
                "X-Document-Page": "1",
                "X-Document-Page-Count": "1",
                "X-Document-Image-Width": str(dimensions[0]),
                "X-Document-Image-Height": str(dimensions[1]),
            },
        )
    supported = {
        ("application/pdf", ".pdf"),
        ("image/jpeg", ".jpg"),
        ("image/jpeg", ".jpeg"),
        ("image/png", ".png"),
    }
    if (media_type, suffix.casefold()) not in supported:
        raise HTTPException(status_code=415, detail="Предпросмотр поддерживает только PDF, JPEG и PNG")
    if media_type.startswith("image/") and not image_within_inline_preview_limit(content, media_type):
        raise HTTPException(
            status_code=415,
            detail="Предпросмотр фото ограничен 12 Мп. Скачайте оригинал для полного просмотра.",
        )
    filename = "source-document" + suffix.casefold()
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/tasks/status-list", name="refresh_task_rows")
def refresh_task_rows(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> Response:
    if "intake" not in request.query_params:
        return Response(status_code=286)
    dashboard = _dashboard_context(db, request)
    response = templates.TemplateResponse(
        request,
        "task_rows.html",
        {"user": user, **dashboard},
    )
    if not dashboard["should_poll"] and request.headers.get("HX-Request", "").lower() == "true":
        # htmx 2.x swaps this final response and stops the polling trigger.
        response.status_code = 286
    return response


@router.post("/upload", name="upload_documents")
async def upload_documents(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> Response:
    request_id = _server_request_id(request)
    async with request.form(max_files=settings.upload_max_files + 1, max_fields=2) as form:
        require_form_employee(form.get("employee"), user.id)
        idempotency_key = str(form.get("idempotency_key", ""))
        if not re.fullmatch(r"[0-9a-f]{48}", idempotency_key):
            raise HTTPException(status_code=422, detail="Обновите страницу перед загрузкой")
        uploads = form.getlist("files")
        if not uploads or any(not isinstance(upload, StarletteUploadFile) for upload in uploads):
            raise HTTPException(status_code=422, detail="Нужен хотя бы один файл")
        if len(uploads) > settings.upload_max_files:
            raise HTTPException(status_code=413, detail="Слишком много файлов")

        accepted: list[tuple[str, tasks.HashedDocumentContent]] = []
        batch_bytes = 0
        for upload in uploads:
            filename = upload.filename or "document"
            if len(filename) > MAX_INTAKE_FILENAME_CHARACTERS:
                raise HTTPException(
                    status_code=422,
                    detail="Имя файла превышает допустимую длину",
                )
            if "\x00" in filename:
                raise HTTPException(
                    status_code=422,
                    detail="Имя файла содержит недопустимые символы",
                )
            if not _supported_upload_filename(filename):
                raise HTTPException(
                    status_code=422,
                    detail="Поддерживаются PDF, JPEG, PNG, HEIC, TIFF, BMP и WebP",
                )
            remaining_batch_bytes = settings.upload_max_batch_bytes - batch_bytes
            read_limit = min(settings.upload_max_file_bytes, remaining_batch_bytes)
            content = await upload.read(read_limit + 1)
            if not content:
                raise HTTPException(status_code=422, detail="Пустые файлы не принимаются")
            if len(content) > settings.upload_max_file_bytes:
                raise HTTPException(status_code=413, detail="Файл превышает допустимый размер")
            if len(content) > remaining_batch_bytes:
                raise HTTPException(status_code=413, detail="Пакет превышает допустимый размер")
            batch_bytes += len(content)
            accepted.append((filename, tasks.HashedDocumentContent(content)))

    source = IntakeSource.upload if len(accepted) == 1 else IntakeSource.batch
    manifest = tasks.intake_manifest(
        source.value,
        [content.sha256 for _filename, content in accepted],
    )
    source_metadata_manifest = tasks.intake_source_metadata_manifest(
        [filename for filename, _content in accepted]
    )
    try:
        operation, is_new = tasks.begin_intake_operation(
            db,
            user_id=user.id,
            idempotency_key=idempotency_key,
            manifest_sha256=manifest,
            source_metadata_sha256=source_metadata_manifest,
        )
    except tasks.IntakeOperationConflict as exc:
        raise HTTPException(status_code=409, detail="Ключ запроса уже использован для другого ввода") from exc

    if is_new:
        operation_tasks = []
        for item_index, (filename, content) in enumerate(accepted):
            try:
                document = tasks.store_document(db, filename, content, source, user.id)
            except tasks.ExistingDocumentUnavailable as exc:
                raise HTTPException(
                    status_code=503,
                    detail="Хранилище документа недоступно; повторите запрос после проверки",
                ) from exc
            except OSError as exc:
                logger.warning(
                    "Document intake storage unavailable request_id=%s error_type=%s",
                    request_id or "unavailable",
                    type(exc).__name__,
                )
                raise HTTPException(
                    status_code=503,
                    detail="Не удалось сохранить документ; проверьте хранилище перед повтором",
                ) from None
            intake_item = tasks.create_intake_item(
                db,
                operation_id=operation.id,
                item_index=item_index,
                document=document,
                filename=filename,
                source=source,
                received_by_id=user.id,
            )
            task = tasks.create_task(
                db,
                document,
                user_id=user.id,
                request_id=request_id,
                intake_operation_id=operation.id,
                intake_item_id=intake_item.id,
            )
            operation_tasks.append(task)
        intent_ids = [
            outbox.create_intake_intent(
                db,
                task_id=task.id,
                operation_id=operation.id,
                job_kind="ocr",
            )
            for task in operation_tasks
        ]
    else:
        operation_tasks = tasks.operation_tasks(db, operation.id)
        if not operation_tasks:
            raise RuntimeError("Accepted intake operation has no linked tasks")
        tasks.log_intake_replay(db, operation_tasks, user.id, request_id)
        # An accepted operation with no pending outbox row has already had its
        # enqueue acknowledged. Replays must not enqueue a duplicate while a
        # worker is still showing the task as new. Queue-admission failures keep
        # their durable outbox row and can safely retry that exact intent.
        intent_ids = outbox.pending_intake_intents(
            db,
            operation_id=operation.id,
            task_ids=[task.id for task in operation_tasks],
        )

    db.commit()
    try:
        for intent_id in intent_ids:
            outbox.dispatch_required(db, intent_id)
    except QueueUnavailable as exc:
        raise _queue_unavailable(exc, request_id) from exc
    task_ids = [task.id for task in operation_tasks]
    if "application/json" in request.headers.get("accept", "").lower():
        return JSONResponse(
            {"operation_id": operation.id, "task_ids": task_ids},
            status_code=200,
        )
    return RedirectResponse("/", status_code=303)


def _server_request_id(request: Request) -> str | None:
    """Return only the opaque request ID generated by RequestIdMiddleware."""
    return request_id_from_scope(request.scope)


@router.get("/tasks/{task_id}", name="task_page")
def task_page(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    task = _require_task(db, task_id)
    if task.scenario not in SCENARIOS:
        return templates.TemplateResponse(request, "error.html", {
            "user": user, "status": 409, "unsupported_task_id": task_id,
        }, status_code=409)
    return render_task_page(request, task, user, db)


def render_task_page(request, task, user, db, *, submission_error="", submitted=None):
    review_operation_ids = _review_operation_scope(
        db, task, request.query_params.get("intake")
    )
    ocr_review_operation_id = _ocr_retry_review_scope(
        db, task, request.query_params.get("ocr_review_operation")
    )
    internal_card = db.query(DebtorCardDraft).filter_by(source_task_id=task.id).one_or_none()
    bound_card_id = None
    if task.scenario == "person_card" and task.preview_mode == "live_session" and (
        task.status in (TaskStatus.writing, TaskStatus.awaiting_preview)
    ):
        bound_card_id = tasks.person_window_debtor_id(task)
        if bound_card_id is not None:
            internal_card = assignments.person_window_card(db, task, bound_card_id)
    internal_card_error = request.query_params.get("internal_card", "")
    matching_debtor = reviewed_debtor_match(db, task) if internal_card is None else None
    review_fields, selected_occurrence = fields.office_review_with_occurrence(task)
    disposition = fields.disposition_review_requisites(task, review_fields)
    preparation = (task.recognized or {}).get(PREPARATION_KEY) or {}
    alternate_inn = None if disposition and "inn" in disposition["updates"] else fields.alternate_person_inn(task, review_fields)
    refresh_eligibility = (
        tasks.mixed_refresh_eligibility(db, task, user.id)
        if task.preview_mode == "durable_closed" and not settings.sro_recognition_only
        else {"eligible": False, "reason": "preview_not_ready"}
    )
    kad_date_retry_available = kad_operations.stored_date_retry_source(task) is not None
    kad_ocr_failure = kad_operations.stored_failure_source(task) is not None
    failure_stage = bulk.personal_kad_stage(db, user.id, task.id) if kad_ocr_failure else None
    check_newer_run = kad_ocr_failure or (
        task.status == TaskStatus.needs_review and kad_import.SOURCE_KEY in (task.recognized or {})
    )
    newer_kad_review = kad_operations.newer_review_for_run(db, task.id) if check_newer_run else None
    can_defer = (task.status == TaskStatus.needs_review and kad_import.SOURCE_KEY in (task.recognized or {})
                 and bulk.can_review_kad(db, user.id, task.id))
    address_hint = fields.partial_address_hint(task, review_fields, selected_occurrence) or {}
    saved_sro_url = tasks.saved_sro_record_url(task) if internal_card else None
    existing_sro_url = None
    if internal_card and (saved_sro_url or task.browser_decision == "existing_found"):
        record_url = assignments.debtor_card_progress(internal_card, task)["record_url"]
        if saved_sro_url:
            saved_sro_url = record_url
        else:
            existing_sro_url = record_url
    autostart = person_preview_autostart(request, task, user.id) if person_window_available(task) else ""
    submission_card = fields.card_of(task) if (
        not matching_debtor and person_submission.available(task, user)
    ) else None
    direct_retry = person_submission.direct_retry(db, task, user)
    if submitted is not None:
        for field in review_fields:
            if field.attr in submitted and (not field.choices or not submitted[field.attr]
                                            or submitted[field.attr] in dict(field.choices)):
                field.value = submitted[field.attr]
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "user": user,
            "task": task,
            "case_packages": case_packages.active_case_packages_for_task(db, task.id),
            "document_preview_kind": (
                Path(str(getattr(task.document, "stored_path", ""))).suffix.lower()
                if task.document is not None else ""
            ),
            "fields": review_fields,
            "submission_error": submission_error,
            "review_conflict_dirty": submitted is not None,
            "entity_card_fields": ENTITY_CARD_FIELDS,
            "disposition_review": disposition,
            "alternate_inn": alternate_inn,
            "partial_address": address_hint.get("value", ""),
            "partial_address_page": address_hint.get("page"),
            "review_suggestions": fields.review_suggestions(task),
            "TaskStatus": TaskStatus,
            "status_ru": tasks.status_label(db, task),
            "internal_card": internal_card,
            **review_assignment_context(db, task, review_fields, matching_debtor),
            "approval_current": bool(
                task.status == TaskStatus.approved and tasks.approval_matches(db, task)
            ),
            "preparation_reason": preparation.get("reason", ""),
            "review_token": tasks.review_token(task),
            "preview_token": tasks.preview_token(task) if task.status == TaskStatus.awaiting_preview else "",
            "saved_sro_url": saved_sro_url,
            "existing_sro_url": existing_sro_url,
            "can_request_blank": (person_window_available(task) and getattr(task, "approved_by_id", None) == user.id
                                  and tasks.can_request_person_blank(task, user.id)),
            "person_chrome_autostart": autostart,
            "kad_blank_token": (assignments.kad_blank_assignment_token(task, internal_card)
                                if autostart or getattr(task, "browser_decision", "") == "chrome_ready" else ""),
            "submission_retry": person_submission.can_redeliver(task, user.id),
            "direct_retry": direct_retry,
            "firm_choice": person_submission.firm_choice(db, task, user) if direct_retry == "lookup" else None,
            "submission_resume": person_submission.can_resume(task, user),
            "registration_correction": (
                fields.card_of(task).address.value if person_submission.can_correct_registration(task, user) else None
            ),
            "resume_prepare_address": (
                person_submission.native_address_preview_allowed(task)
                and person_submission.can_save_address_only(task, user)
            ),
            "submission_has_address": bool(
                (getattr(task, "preview_destination", None) or {}).get("submission")
                and (fields.card_of(task).address.value or "").strip()
            ),
            "submission_card": submission_card,
            "test_record": training_registry.links(db, "card", [internal_card.id]).get(internal_card.id)
                           if training.active() and internal_card else None,
            "kad_notice": kad_review.take_result(request, user.id),
            "pipeline": can_defer and (request.query_params.get("pipeline") == "1"
                                      or (submitted is not None and request.query_params.get("return_to") == "next")),
            "can_defer": can_defer,
            "kad_check": kad_review.report(task) if (task.recognized or {}).get(kad_import.SOURCE_KEY) else None,
            "kad_hint": kad_review.hints(db, user.id, [task]).get(task.id)
                        if (task.recognized or {}).get(kad_import.SOURCE_KEY) else None,
            "direct_save_available": (training.active() and task.scenario in ("person_card", "entity_review")
                                      and task.status in (TaskStatus.needs_review, TaskStatus.approved)) or (
                person_submission.enabled() and person_submission.supports_direct(task)
                and getattr(task, "preview_mode", None) == "live_session"
                and getattr(user, "is_active", False) and bool((getattr(user, "sro_login", "") or "").strip())
                and (task.status == TaskStatus.needs_review or submission_card is not None)
                and not (task.browser_decision or task.screenshots or getattr(task, "preview_destination", None) or getattr(task, "record_url", None))
            ),
            "preview_can_save": (
                (getattr(task, "preview_destination", None) or {}).get("mode") == "manual"
                and bool(task.preview_destination.get("submission")) and person_submission.enabled()
                and task.approved_by_id == user.id and tasks.can_save_preview(db, task, user.id)
            ),
            "person_window_active": (
                getattr(settings, "sro_local_person_window", False) and
                task.preview_mode == "live_session" and task.scenario == "person_card" and
                not settings.sro_recognition_only and not settings.sro_existing_card_test_mode
            ),
            "preview_can_refresh": bool(refresh_eligibility["eligible"]),
            "preview_refresh_reason": refresh_eligibility["reason"],
            "preview_refresh_key": secrets.token_hex(24),
            "preview_refresh_state": getattr(task, "preview_refresh_state", "idle") or "idle",
            "preview_can_retry_refresh": bool(
                not settings.sro_recognition_only
                and
                task.preview_mode == "durable_closed"
                and task.status == TaskStatus.awaiting_preview
                and task.preview_refresh_state == "requested"
                and task.preview_refresh_actor_id == user.id
                and task.preview_refresh_request_id
                and not task.browser_decision and not task.preview_save_enabled
            ),
            "preview_refresh_notice": request.query_params.get("refresh", ""),
            "recognition_only": settings.sro_recognition_only,
            "manual_sro_preview_enabled": bool(
                settings.sro_manual_preview_enabled
                and task.scenario == "person_card"
                and task.preview_mode == "live_session"
            ),
            "mixed_batch_work_url": _task_source_batch_work_url(db, task),
            "existing_card_test_mode": settings.sro_existing_card_test_mode,
            "internal_card_error": internal_card_error,
            "matching_debtor": matching_debtor,
            "kad_failure_message": kad_import.failure_message(task.error) if kad_ocr_failure else None,
            "kad_notice_only": kad_ocr_failure and task.error == kad_import.CLOSED_NOTICE,
            "person_duplicate": (direct_retry == "retry" and getattr(task, "browser_decision", "") == "preview_failed" and
                                 task.error == tasks.SRO_PREVIEW_FAILURE_MESSAGES["person_card_possible_duplicate"]),
            "kad_failure_stage": failure_stage,
            "kad_date_retry_available": kad_date_retry_available and failure_stage in ("problem", "closed"),
            "kad_caption_retry": kad_date_retry_available and task.error == kad_import.ACT_DATE_CAPTION_UNVERIFIED,
            "newer_kad_review": newer_kad_review,
            "kad_date_retry_notice": request.query_params.get("kad_date_retry"),
            "ocr_retry_context": ocr_retries.context_for_task(db, task),
            "ocr_retry_notice": request.query_params.get("ocr_retry", ""),
            "review_operation_ids": review_operation_ids or [],
            "review_intake_query": ",".join(str(value) for value in review_operation_ids or []),
            "ocr_review_operation_id": ocr_review_operation_id,
        },
        status_code=409 if submission_error else 200,
        headers={"Cache-Control": "private, no-store"} if submission_error else None,
    )


@router.post("/tasks/{task_id}/refresh-owned-preview", name="task_refresh_owned_preview")
async def task_refresh_owned_preview(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> RedirectResponse:
    """Employee edits one bound draft; only same-GUID preview work is queued."""
    if settings.sro_recognition_only:
        raise HTTPException(status_code=409, detail="Локальный режим: только распознавание")
    task = _require_task(db, task_id)
    form = await request.form()
    refresh_key = str(form.get("refresh_key", ""))
    if re.fullmatch(r"[0-9a-f]{48}", refresh_key) is None:
        raise HTTPException(status_code=422, detail="Обновите задание перед изменением полей")
    expected_token = str(form.get("preview_token", ""))
    values = await _values_from_form(request, task)
    request_id = hashlib.sha256(
        f"sro-robot/owned-preview-refresh/v1:{task.id}:{user.id}:{refresh_key}".encode()
    ).hexdigest()[:32]
    try:
        requested = tasks.request_owned_preview_refresh(
            db, task, user.id, expected_token, values, request_id,
        )
        if not requested:
            db.rollback()
            raise HTTPException(status_code=409, detail="Снимки или поля изменились; обновите задание")
        db.commit()
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        raise
    try:
        enqueue_sro_preview_refresh(task.id, user.id, request_id)
    except QueueUnavailable:
        return RedirectResponse(f"/tasks/{task.id}?refresh=queue_uncertain", status_code=303)
    return RedirectResponse(f"/tasks/{task.id}?refresh=requested", status_code=303)


@router.post("/tasks/{task_id}/retry-owned-preview-refresh", name="task_retry_owned_preview_refresh")
async def task_retry_owned_preview_refresh(
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> RedirectResponse:
    """Redeliver only an unclaimed refresh intent; never start a second Add."""
    if settings.sro_recognition_only:
        raise HTTPException(status_code=409, detail="Локальный режим: только распознавание")
    task = _require_task(db, task_id)
    if (task.preview_mode != "durable_closed" or task.status != TaskStatus.awaiting_preview
            or task.preview_refresh_state != "requested"
            or task.preview_refresh_actor_id != user.id
            or not task.preview_refresh_request_id
            or task.browser_decision or task.preview_save_enabled):
        raise HTTPException(status_code=409, detail="Повтор обновления снимков недоступен")
    try:
        enqueue_sro_preview_refresh(task.id, user.id, task.preview_refresh_request_id)
    except QueueUnavailable:
        return RedirectResponse(f"/tasks/{task.id}?refresh=queue_uncertain", status_code=303)
    return RedirectResponse(f"/tasks/{task.id}?refresh=requested", status_code=303)


@router.post("/tasks/{task_id}/retry-ocr", name="task_retry_ocr")
async def task_retry_ocr(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    form = await request.form()
    raw_witness = str(form.get("failure_history_id", ""))
    if not re.fullmatch(r"[1-9][0-9]{0,9}", raw_witness):
        raise HTTPException(status_code=422, detail="Не удалось подтвердить предыдущую попытку распознавания")
    witness_id = int(raw_witness)
    if witness_id > MAX_DATABASE_ID:
        raise HTTPException(status_code=422, detail="Обновите задание перед повтором распознавания")
    try:
        run, child, intent_id, created = ocr_retries.request_retry(
            db,
            parent_task_id=task_id,
            failure_history_id=witness_id,
            user_id=user.id,
            request_id=_server_request_id(request),
        )
        db.commit()
    except ocr_retries.OcrRetrySourceUnavailable:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Оригинал недоступен или не совпадает с сохранённой контрольной суммой; новая попытка не создана.",
        ) from None
    except ocr_retries.OcrRetryConflict:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Задание изменилось. Откройте актуальную версию перед повтором.",
        ) from None
    except ocr_retries.OcrRetryNotEligible:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Для этого задания нельзя безопасно запустить повтор OCR.",
        ) from None
    except LookupError:
        db.rollback()
        raise HTTPException(status_code=404, detail="Задание не найдено") from None
    except Exception:
        db.rollback()
        raise

    if not created and intent_id is None:
        intent_id = outbox.restore_ocr_retry_intent(db, run)
        db.commit()
    outcome = outbox.DispatchOutcome.DEFERRED
    if intent_id is not None:
        try:
            outcome = outbox.dispatch_intent(db, intent_id)
        except QueueUnavailable:
            outcome = outbox.DispatchOutcome.DEFERRED
    state = (
        "queued"
        if outcome == outbox.DispatchOutcome.CONFIRMED
        else "started"
        if outcome == outbox.DispatchOutcome.ALREADY_STARTED
        else "pending"
    )
    if not created and child.status != TaskStatus.new:
        state = "existing"
    target = f"/tasks/{child.id}?ocr_retry={state}"
    registry = request.query_params.get("registry")
    if registry in {"persons", "organizations", "assignments"}:
        target += "&" + urlencode({"registry": registry})
    return RedirectResponse(target, status_code=303)


@router.post("/tasks/{task_id}/save", name="task_save")
async def task_save(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    task = _require_task(db, task_id)
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    values = await _values_from_form(request, task)
    review_operation_ids = _review_operation_scope(
        db, task, str(form.get("intake", "")) or None
    )
    ocr_review_operation_id = _ocr_retry_review_scope(
        db, task, str(form.get("ocr_review_operation", "")) or None
    )
    continue_review = str(form.get("continue_review", "")) == "1"
    request_id = _server_request_id(request)
    try:
        tasks.assert_review_token(db, task, str(form.get("review_token", "")))
    except ValueError:
        if tasks.saved_review_replay_matches(db, task, values, user.id):
            db.commit()
            return RedirectResponse(
                _review_continuation_url(
                    db, task, review_operation_ids, continue_review, ocr_review_operation_id,
                    registry=request.query_params.get("registry"),
                ),
                status_code=303,
            )
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="save_fields",
            user_id=user.id,
            request_id=request_id,
        )
        db.commit()
        return review_conflict_response(
            request, task, user, db, values, operation_ids=review_operation_ids,
            ocr_review_operation_id=ocr_review_operation_id,
        )
    try:
        tasks.save_values(
            db,
            task,
            values,
            user.id,
            request_id=request_id,
        )
    except ValueError as exc:
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="save_fields",
            user_id=user.id,
            request_id=request_id,
        )
        db.commit()
        return review_conflict_response(
            request, task, user, db, values, operation_ids=review_operation_ids,
            ocr_review_operation_id=ocr_review_operation_id,
            **({"message": str(exc)} if isinstance(exc, fields.BoundAddressConflict) else {}),
        )
    db.commit()
    return RedirectResponse(
        _review_continuation_url(
            db, task, review_operation_ids, continue_review, ocr_review_operation_id,
                    registry=request.query_params.get("registry"),
        ),
        status_code=303,
    )


@router.post("/tasks/{task_id}/approve", name="task_approve")
async def task_approve(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    task = _require_task(db, task_id)
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    values = await _values_from_form(request, task)
    review_operation_ids = _review_operation_scope(
        db, task, str(form.get("intake", "")) or None
    )
    ocr_review_operation_id = _ocr_retry_review_scope(
        db, task, str(form.get("ocr_review_operation", "")) or None
    )
    continue_review = str(form.get("continue_review", "")) == "1"
    request_id = _server_request_id(request)
    try:
        tasks.assert_review_token(db, task, str(form.get("review_token", "")))
    except ValueError:
        if tasks.approved_review_replay_matches(db, task, values, user.id):
            db.commit()
            return RedirectResponse(
                _review_continuation_url(
                    db, task, review_operation_ids, continue_review, ocr_review_operation_id,
                    registry=request.query_params.get("registry"),
                ),
                status_code=303,
            )
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="approve",
            user_id=user.id,
            request_id=request_id,
        )
        db.commit()
        return review_conflict_response(
            request, task, user, db, values, operation_ids=review_operation_ids,
            ocr_review_operation_id=ocr_review_operation_id,
        )
    try:
        tasks.save_values(db, task, values, user.id, request_id=request_id)
        tasks.approve(db, task, user.id, request_id=request_id)
    except ValueError as exc:
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="approve",
            user_id=user.id,
            request_id=request_id,
        )
        db.commit()
        return review_conflict_response(
            request, task, user, db, values, operation_ids=review_operation_ids,
            ocr_review_operation_id=ocr_review_operation_id,
            **({"message": str(exc)} if isinstance(exc, fields.BoundAddressConflict) else {}),
        )
    db.commit()
    return RedirectResponse(
        _review_continuation_url(
            db, task, review_operation_ids, continue_review, ocr_review_operation_id,
                    registry=request.query_params.get("registry"),
        ),
        status_code=303,
    )


def _rejection_worklist_query(request: Request) -> dict[str, str]:
    _dashboard_filters(request)
    keys = ("registry", "intake", "status", "page", "before_created_at", "before_id", "after_created_at", "after_id")
    return {key: request.query_params[key] for key in keys if key in request.query_params}


@router.get("/tasks/{task_id}/confirm-reject", name="task_confirm_reject")
def task_confirm_reject(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    registry: str | None = None,
    from_list: bool = False,
):
    task = _require_task(db, task_id)
    query = _rejection_worklist_query(request) if from_list else None
    source = (getattr(task, "recognized", None) or {}).get(kad_import.SOURCE_KEY)
    if source:
        back_url = request.url_for("task_page", task_id=task_id)
        if not bulk.can_review_kad(db, user.id, task_id):
            return RedirectResponse(back_url, status_code=303)
        if request.query_params.get("pipeline") == "1":
            back_url = back_url.include_query_params(pipeline=1)
        form_query = {}
    elif query is None:
        back_url = _review_continuation_url(db, task, [], False, registry=registry)
        form_query = {"registry": registry} if registry in {"persons", "organizations", "assignments"} else {}
    else:
        back_url = request.url_for("tasks_page").include_query_params(**query)
        form_query = {**query, "from_list": "1"}
    if task.status not in tasks.REJECTABLE_TASK_STATUSES:
        return RedirectResponse(back_url, status_code=303)
    return templates.TemplateResponse(
        request,
        "confirm_reject.html",
        {"user": user, "task": task, "back_url": back_url, "kad_source": source,
         "review_token": tasks.review_token(task) if source else None,
         "reject_url": request.url_for("task_reject", task_id=task_id).include_query_params(**form_query)},
    )


@router.post("/tasks/{task_id}/reject", name="task_reject")
def task_reject(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    registry: str | None = None,
    from_list: bool = False,
    employee: Annotated[str | None, Form()] = None,
    review_token: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    require_form_employee(employee, user.id)
    task = _require_task(db, task_id)
    query = _rejection_worklist_query(request) if from_list else None
    kad = (getattr(task, "recognized", None) or {}).get(kad_import.SOURCE_KEY)
    if kad:
        result_url = "/intake-history?source=kad&result=rejected"
    elif query is None:
        result_url = _review_continuation_url(db, task, [], False, registry=registry)
    else:
        result_url = request.url_for("tasks_page").include_query_params(**query, rejected=task_id)
    try:
        if kad:
            # A colleague may have approved or corrected a shared task since
            # confirmation opened. Recheck the personal receipt under the lock.
            tasks.lock_task_for_update(db, task)
            if review_token != tasks.review_token(task) or not bulk.can_review_kad(db, user.id, task_id):
                raise tasks.InvalidTaskTransition("KAD review no longer current")
        tasks.reject(db, task, user.id, request_id=_server_request_id(request))
    except tasks.InvalidTaskTransition as exc:
        if tasks.rejected_action_replay_matches(db, task, user.id):
            db.commit()
            return RedirectResponse(result_url, status_code=303)
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="reject",
            user_id=user.id,
            request_id=_server_request_id(request),
        )
        db.commit()
        raise HTTPException(
            status_code=409,
            detail="Дело изменилось. Откройте его заново из сверки." if kad else "Задание уже обрабатывается или завершено",
        ) from exc
    db.commit()
    if kad:
        kad_review.remember_result(request, user.id, task_id, "rejected")
    return RedirectResponse(result_url, status_code=303)


@router.post("/tasks/{task_id}/run", name="task_run")
def task_run(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> RedirectResponse:
    task = _require_task(db, task_id)
    if getattr(task, "scenario", "person_card") != "person_card":
        raise HTTPException(status_code=409, detail="Локальная проверка для этого типа должника пока не настроена")
    intent_id = tasks.request_local_validation(
        db, task, user.id, _server_request_id(request)
    )
    if intent_id is not None:
        # Persist the attributable request before handing it to Redis. If queue
        # admission fails, the audit trail still records what the operator asked.
        db.commit()
        try:
            outbox.dispatch_required(db, intent_id)
        except QueueUnavailable as exc:
            raise _queue_unavailable(exc, _server_request_id(request)) from exc
    else:
        if tasks.local_validation_request_replay_matches(db, task, user.id):
            db.commit()
            return RedirectResponse(f"/tasks/{task_id}", status_code=303)
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="local_validation",
            user_id=user.id,
            request_id=_server_request_id(request),
        )
        db.commit()
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/submit-person", name="submit_person_card")
def submit_person_card(
    task_id: DatabaseId,
    mode: str = Form(),
    review_token: str = Form(),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    prepare_address: Annotated[bool, Form()] = False,
    sro_address_kind: Annotated[str, Form()] = "",
):
    task = _require_task(db, task_id)
    if mode != "manual":
        raise HTTPException(409, "Сохранение доступно только после сверки полей.")
    try:
        nonce = person_submission.admit(
            db, task, user, mode, review_token, prepare_address=prepare_address and mode == "manual",
            address_kind=sro_address_kind,
        )
    except assignments.DuplicateDraft:
        raise HTTPException(409, "Внутренняя карточка уже есть. Сверьте её перед переносом.") from None
    except tasks.InvalidTaskTransition:
        raise HTTPException(409, "Задание изменилось. Обновите страницу.") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    db.commit()
    return _deliver_submission(task_id, user.id, nonce)


def _deliver_submission(task_id: int, user_id: int, nonce: str, *, advance: Request | None = None) -> RedirectResponse:
    try:
        enqueue_person_submission(task_id, user_id, nonce)
    except QueueUnavailable:
        return RedirectResponse(f"/tasks/{task_id}?sro_delivery=unknown", status_code=303)
    if advance is not None:
        kad_review.remember_result(advance, user_id, task_id, "queued")
        return RedirectResponse("/kad-review/next?result=queued", status_code=303)
    return RedirectResponse(f"/tasks/{task_id}#sro-preview", status_code=303)


@router.post("/tasks/{task_id}/submit-person/retry", name="retry_direct_person")
def retry_direct_person(
    request: Request,
    task_id: DatabaseId,
    nonce: str = Form(),
    review_token: str = Form(),
    employee: int = Form(),
    reconciled: Annotated[bool, Form()] = False,
    firm_token: Annotated[str, Form()] = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    if user.id != employee:
        raise HTTPException(409, "Сотрудник изменился. Откройте карточку заново.")
    task = _require_task(db, task_id)
    try:
        fresh = person_submission.retry_direct(
            db, task, user, nonce, review_token, reconciled, **({"firm_token": firm_token} if firm_token else {}),
        )
    except ValueError as exc:
        if task.scenario == "entity_review" and "text/html" in request.headers.get("accept", ""):
            db.rollback()
            page = render_task_page(request, _require_task(db, task_id), user, db, submission_error=str(exc))
            page.status_code = 409
            return page
        raise HTTPException(409, str(exc)) from None
    advance = task.scenario != "entity_review" and bulk.personal_kad_stage(db, user.id, task_id) is not None
    db.commit()
    return _deliver_submission(task_id, user.id, fresh, advance=request if advance else None)


@router.post("/tasks/{task_id}/submit-person/resume", name="resume_person_card")
def resume_person_card(
    task_id: DatabaseId,
    preview_token: str = Form(),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    save_address_only: Annotated[bool, Form()] = False,
    correct_registration: Annotated[bool, Form()] = False,
):
    task = _require_task(db, task_id)
    try:
        nonce = person_submission.resume(
            db, task, user, preview_token, save_address_only=save_address_only,
            correct_registration=correct_registration,
        )
    except tasks.InvalidTaskTransition:
        raise HTTPException(409, "Задание изменилось. Обновите страницу.") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    db.commit()
    return _deliver_submission(task_id, user.id, nonce)


@router.post("/tasks/{task_id}/submit-person/redeliver", name="redeliver_person_card")
def redeliver_person_card(
    request: Request,
    task_id: DatabaseId,
    nonce: str = Form(),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    task = _require_task(db, task_id)
    tasks.lock_task_for_update(db, task)
    if not person_submission.can_redeliver(task, user.id) or nonce != task.preview_destination["submission"]:
        raise HTTPException(409, "Команда уже принята или устарела. Обновите страницу.")
    task.error = ""
    advance = (task.preview_destination.get("mode") == "direct"
               and not task.preview_destination.get("lookup_only")
               and bulk.personal_kad_stage(db, user.id, task_id) is not None)
    db.commit()
    return _deliver_submission(task_id, user.id, nonce, advance=request if advance else None)


@router.post("/tasks/{task_id}/prepare-sro-form", name="task_prepare_sro_form")
def task_prepare_sro_form(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> RedirectResponse:
    """Queue form filling for the local browser or screenshot review."""
    if settings.sro_recognition_only and not settings.sro_manual_preview_enabled:
        raise HTTPException(status_code=409, detail="Локальный режим: только распознавание")
    task = _require_task(db, task_id)
    if settings.sro_recognition_only and task.preview_mode != "live_session":
        raise HTTPException(status_code=409, detail="Ручная подготовка доступна только для отдельной карточки физического лица")
    if getattr(task, "scenario", "person_card") != "person_card":
        raise HTTPException(status_code=409, detail="Подготовка формы СРО доступна только для поддержанного сценария физического лица")
    open_window = bool(
        getattr(settings, "sro_local_person_window", False) and not settings.sro_recognition_only
        and not getattr(settings, "sro_existing_card_test_mode", False)
        and task.status == TaskStatus.approved and task.preview_mode == "live_session"
        and task.approved_by_id == user.id
    )
    if task.status == TaskStatus.approved and tasks.approval_matches(db, task):
        try:
            if open_window:
                # The editor has already synced the source-linked internal card.
                card = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == task_id))
                if card is None:
                    card = assignments.create_debtor_card_from_task(db, task_id, user.id)
                assignments.admit_person_window(db, task, card.id, user.id)
            else:
                tasks.mark_writing(db, task, dry_run=True)
        except (assignments.DraftConflict, assignments.DraftNotReady, assignments.DuplicateDraft) as exc:
            db.rollback()
            message = (
                "Карточка уже есть у нас. Откройте СРОАрбитр из сверки документа."
                if isinstance(exc, assignments.DuplicateDraft) else str(exc)
            )
            raise HTTPException(status_code=409, detail=message) from exc
        except tasks.InvalidTaskTransition as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="Задание уже обрабатывается или завершено") from exc
    elif (getattr(task, "preview_destination", None) or {}).get("submission") or not tasks.retry_sro_preview_after_reconciliation(db, task):
        raise HTTPException(
            status_code=409,
            detail="Подтверждение устарело или предыдущую попытку нельзя безопасно повторить",
        )
    db.commit()
    try:
        enqueue_sro_form_preview(task_id, user.id, **({"open_sro_form": True} if open_window else {}))
    except QueueUnavailable as exc:
        if open_window:
            return RedirectResponse(f"/tasks/{task_id}?sro_delivery=unknown", status_code=303)
        # Do not reset an ambiguous queue submission: inspect task/queue state
        # before any retry so that Add cannot be invoked twice unknowingly.
        logger.warning(
            "SRO form preview enqueue uncertain request_id=%s error_type=%s",
            _server_request_id(request) or "unavailable",
            exc.error_type,
        )
        raise _queue_unavailable(exc, _server_request_id(request)) from exc
    suffix = "?chrome_preview=1" if open_window else ""
    return RedirectResponse(f"/tasks/{task_id}{suffix}", status_code=303)



def _person_preview_response(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "private, no-store"})


@router.api_route("/tasks/{task_id}/sro-person-preview", methods=["GET", "POST"])
def task_chrome_person_preview(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    return _person_preview_for_source(request, task_id, user, db, new_blank=True)


def _person_preview_for_source(
    request: Request, task_id: int, user: User, db: Session, *, new_blank: bool = False,
):
    from sro_robot.platform import SroError

    task = _require_task(db, task_id)
    if new_blank and request.method == "POST":
        tasks.lock_task_for_update(db, task)
    if (task.scenario != "person_card" or not settings.sro_local_person_window
            or settings.sro_recognition_only or settings.sro_existing_card_test_mode
            or task.approved_by_id is None or task.status == TaskStatus.rejected
            or not tasks.approval_matches(db, task)):
        raise HTTPException(409, "Сначала проверьте данные физлица в задании.")
    if request.method == "GET" and (expected := request.headers.get("X-SRO-Blank-Request")):
        if expected != tasks.person_blank_request(task):
            raise HTTPException(409, "В другой вкладке уже запрошен новый бланк. Проверьте её.")
    person = fields.card_of(task)
    if saved_url := tasks.saved_sro_record_url(task):
        return _person_preview_response(sro_person_preview.payload(person, saved_url, blank=False))
    if tasks.person_window_in_progress(task):
        if task.error:
            raise HTTPException(409, task.error)
        return _person_preview_response({"pending": True, "blank_request": tasks.person_blank_request(task)}, 202)
    if new_blank and request.method == "POST" and tasks.can_request_person_blank(task, user.id):
        scenario = fields.scenario_of(task)
        missing = scenario.validate(person) + scenario.live_save_blockers(person)
        if missing:
            raise HTTPException(409, "Проверьте поля физлица: " + ", ".join(missing))
        if task.status == TaskStatus.approved:
            debtor = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == task_id))
            if debtor is None or debtor.preparation_state != "reviewed":
                debtor = assignments.reviewed_debtor_match(db, task)
            # Duplicate internal cards are never merged. The checked act can
            # supply a new blank independently of an unconfirmed local match.
            debtor_id = (debtor.id if debtor is not None
                         and assignments.person_window_card(db, task, debtor.id, lock=True) else None)
        else:
            debtor_id = tasks.person_window_debtor_id(task)
            if debtor_id and assignments.person_window_card(db, task, debtor_id, lock=True) is None:
                raise HTTPException(409, "Карточка у нас изменилась. Сначала сверьте её с актом.")
        tasks.request_person_blank(db, task, user.id, debtor_id)
        blank_request = tasks.person_blank_request(task)
        db.commit()
        try:
            enqueue_sro_form_preview(task_id, user.id, open_sro_form=True, blank_request=blank_request)
        except QueueUnavailable as exc:
            tasks.lock_task_for_update(db, task)
            if task.browser_decision == "open_sro_form" and tasks.person_blank_request(task) == blank_request:
                task.error = "Доставка не подтверждена. Обновите страницу и повторите доставку запроса."
                db.commit()
                raise HTTPException(503, task.error) from exc
        return _person_preview_response({"pending": True, "blank_request": blank_request}, 202)
    if task.browser_decision == "chrome_ready" and task.approved_by_id == user.id:
        if ((not tasks.person_blank_request(task) or tasks.person_window_debtor_id(task))
                and assignments.person_window_bound_card(db, task) is None):
            raise HTTPException(409, "Карточка у нас изменилась. Сначала сверьте её с актом.")
        target = task.preview_destination
        return _person_preview_response(sro_person_preview.payload(
            person, target["person_url"], blank=target["blank"],
        ))
    if request.method == "GET":
        raise HTTPException(409, task.error or "Подготовка формы остановлена. Проверьте задание.")
    if not new_blank and task.status == TaskStatus.approved and task.approved_by_id == user.id and task.preview_mode == "live_session":
        debtor = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == task_id))
        if debtor is None or debtor.preparation_state != "reviewed":
            debtor = assignments.reviewed_debtor_match(db, task)
        if debtor is not None and debtor.preparation_state == "reviewed":
            prior = db.scalar(select(Task).where(
                Task.scenario == "person_card", Task.preview_mode == "live_session",
                Task.browser_decision == "chrome_ready", Task.approved_by_id == user.id,
                Task.preview_destination["debtor_card_id"].as_integer() == debtor.id,
            ).order_by(Task.id.desc()).limit(1))
            if prior is not None and assignments.person_window_card(db, task, debtor.id) is not None:
                target = prior.preview_destination
                return _person_preview_response(sro_person_preview.payload(
                    person, target["person_url"], blank=target["blank"],
                ))
            scenario = fields.scenario_of(task)
            missing = scenario.validate(person) + scenario.live_save_blockers(person)
            if not missing:
                try:
                    assignments.admit_person_window(db, task, debtor.id, user.id)
                    db.commit()
                except assignments.DraftNotReady:
                    # The unresolved attempt blocks Add; lookup can still show
                    # an exact existing card without changing the saved act.
                    db.rollback()
                except (assignments.DraftConflict, tasks.InvalidTaskTransition) as exc:
                    db.rollback()
                    raise HTTPException(409, str(exc)) from exc
                else:
                    try:
                        enqueue_sro_form_preview(task_id, user.id, open_sro_form=True)
                    except QueueUnavailable as exc:
                        raise HTTPException(503, "Доставка запроса не подтверждена. Проверьте статус задания.") from exc
                    return _person_preview_response({"pending": True}, 202)
    try:
        # Other employees and non-desktop flows retain exact read-only lookup.
        data = sro_person_preview.read_existing_form(db, user.id, person)
    except SroError as exc:
        raise HTTPException(409, tasks.SRO_PREVIEW_FAILURE_MESSAGES.get(
            exc.code, "Не удалось подтвердить карточку в реестре СРОАрбитра.",
        )) from exc
    return _person_preview_response(data)

@router.post("/tasks/{task_id}/decision", name="task_decision")
async def task_decision(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> RedirectResponse:
    """Ответ оператора роботу, который стоит на заполненной форме."""
    if settings.sro_recognition_only and not settings.sro_manual_preview_enabled:
        raise HTTPException(status_code=409, detail="Локальный режим: только распознавание")
    task = _require_task(db, task_id)
    form = await request.form()
    decision = str(form.get("decision", "close"))
    if settings.sro_recognition_only and (
        decision != "close" or task.preview_mode != "live_session" or task.scenario != "person_card"
    ):
        raise HTTPException(status_code=409, detail="В ручном режиме можно только закрыть форму без сохранения")
    if decision not in {"save", "close"}:
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="preview_decision",
            user_id=user.id,
            request_id=_server_request_id(request),
        )
        db.commit()
        raise HTTPException(status_code=409, detail="Выберите сохранить карточку или закрыть форму")
    destination = getattr(task, "preview_destination", None) or {}
    if destination.get("submission") and not (
        destination.get("mode") == "manual" and task.approved_by_id == user.id
        and task.scenario == "person_card" and task.preview_mode == "live_session"
        and tasks.preview_token(task) == str(form.get("preview_token", ""))
    ):
        raise HTTPException(409, "Откройте актуальную форму под своей учётной записью.")
    if decision == "save" and not (destination.get("submission") and person_submission.enabled()):
        message = (
            "Тестовый режим: сохранение в СРОАрбитре недоступно."
            if settings.sro_existing_card_test_mode
            else "Нажмите «Сохранить» в открытом окне СРОАрбитра."
        )
        raise HTTPException(status_code=409, detail=message)
    request_id = _server_request_id(request)
    if tasks.decide_preview(db, task, decision, user.id, request_id,
                            expected_token=str(form.get("preview_token", ""))):
        db.commit()
    elif destination.get("submission"):
        raise HTTPException(409, "Время сверки истекло или решение уже принято. Обновите страницу.")
    else:
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="preview_decision",
            user_id=user.id,
            request_id=request_id,
        )
        db.commit()
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.get("/tasks/{task_id}/shot/{index}", name="task_shot")
def task_shot(
    task_id: DatabaseId,
    index: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> Response:
    """Снимок заполненной формы. Отдаются только пути, записанные в задание."""
    task = _require_task(db, task_id)
    shots = task.screenshots or []
    if index < 0 or index >= len(shots):
        raise HTTPException(status_code=404, detail="Снимок не найден")
    try:
        content = read_screenshot(str(shots[index]))
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=404, detail="Снимок не найден") from None
    return Response(content, media_type="image/png", headers={
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    })


@router.get("/tasks/{task_id}/status", name="task_status")
def task_status(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> HTMLResponse:
    task = _require_task(db, task_id)
    parts = [f'<span class="status" data-task-state="{task.status.value}">{html.escape(tasks.status_label(db, task))}</span>']
    if task.error:
        error = (
            "Закрытие прежнего бланка не подтверждено."
            if task.error == tasks.SRO_PREVIEW_FAILURE_MESSAGES["person_close_unverified"]
            and person_submission.can_resume(task, user)
            else task.error
        )
        parts.append(f'<div class="msg-error">{html.escape(error)}</div>')
    if saved_url := tasks.saved_sro_record_url(task):
        url = html.escape(saved_url, quote=True)
        parts.append(f'<div><a href="{url}" target="_blank" rel="noopener">Запись в СРО</a></div>')
    response = HTMLResponse("".join(parts))
    try:
        previous_status = TaskStatus(request.query_params.get("since", ""))
    except ValueError:
        previous_status = None
    polling = request.headers.get("HX-Request", "").lower() == "true"
    ocr_pending = (TaskStatus.new, TaskStatus.recognizing)
    if polling and previous_status in ocr_pending and task.status in ocr_pending:
        # The document viewer and locked fields are identical in both states.
        return response
    if polling and previous_status is not None and previous_status != task.status:
        # The status fragment alone cannot reveal controls/panels that are
        # rendered for the new state (notably the unsaved SRO preview gate).
        response.headers["HX-Refresh"] = "true"
    if (polling and "decision" in request.query_params
            and request.query_params["decision"] != (task.browser_decision or "")):
        response.headers["HX-Refresh"] = "true"
    if (polling and request.query_params.get("sro_pending") == "1"
            and (task.error or (person_submission.delivery_expired(task) and person_submission.direct_retry(db, task, user))
                 or (task.browser_decision == "resume_requested" and person_submission.can_resume(task, user)))):
        response.headers["HX-Refresh"] = "true"
    if polling and task.status not in ACTIVE_TASK_STATUSES:
        response.status_code = 286
    return response
