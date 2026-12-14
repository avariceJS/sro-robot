"""Authenticated same-origin import of an ordinary-browser KAD PDF."""
import hashlib
import json
import re
from urllib.parse import urlencode
from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from .deps import current_user
from .params import DatabaseId
from ..db.base import get_session
from ..db.models import IntakeOperation, IntakeSource, Task, User
from ..observability import request_id_from_scope
from ..services import outbox, tasks
from ..services.artifacts import read_document
from ..services.kad_import import ACT_DATE_CAPTION_UNVERIFIED, OFFICE_INSPECTION, SOURCE_KEY, STORED_PDF_DATE_CHECK, validate_source
from ..services import kad_operations, kad_queue
from ..settings import settings
from ..workers.queues import QueueUnavailable

router = APIRouter(tags=["tasks"])


@router.post("/kad-helper/queue")
def docket_queue(
    employee: int = Form(...),
    dockets: str = Form("", max_length=4096),
    token: str = Form("", max_length=16384),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    if employee != user.id:
        raise HTTPException(409, "Учётная запись изменилась. Обновите страницу.")
    try:
        state = kad_queue.queue_state(db, user.id, settings.secret_key, raw=dockets, token=token)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@router.post("/kad-helper/import", name="kad_import")
async def import_pdf(request: Request, user: User = Depends(current_user), db: Session = Depends(get_session)):
    async with request.form(max_files=1, max_fields=4, max_part_size=16384) as form:
        required = {"file", "idempotency_key", "source"}
        if not required.issubset(form.keys()) or set(form.keys()) - (required | {"reprocess", "employee"}) or any(len(form.getlist(k)) != 1 for k in form):
            raise HTTPException(422, "Некорректная передача документа")
        # A browser tab may outlive the session under which this search began.
        if "employee" in form and form["employee"] != str(user.id):
            raise HTTPException(409, {"code": "kad_employee_changed"})
        key = form.get("idempotency_key")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{48}", key):
            raise HTTPException(422, "Некорректный ключ запуска")
        try:
            source = validate_source(json.loads(form["source"]))
        except (ValueError, TypeError, KeyError):
            raise HTTPException(422, "Не подтверждён источник документа") from None
        raw_reprocess = str(form.get("reprocess", "false"))
        if raw_reprocess not in {"true", "false"}:
            raise HTTPException(422, "Некорректный режим повторной обработки")
        reprocess = raw_reprocess == "true"
        if source["selectionReason"] == OFFICE_INSPECTION and (reprocess or "employee" not in form):
            raise HTTPException(422, "Для повторного разбора выберите документ вручную")
        upload = form["file"]
        if not isinstance(upload, UploadFile):
            raise HTTPException(422, "Нужен PDF")
        content = await upload.read(settings.upload_max_file_bytes + 1)
        if len(content) > settings.upload_max_file_bytes:
            raise HTTPException(413, "PDF превышает допустимый размер")

    return _accept_pdf(db, user.id, key, source, content, request_id_from_scope(request.scope), reprocess=reprocess)


def _accept_pdf(
    db: Session, user_id: int, key: str, source: dict, content: bytes, request_id: str | None,
    *, reprocess: bool = False, stored_task: Task | None = None,
) -> dict:
    if not content.startswith(b"%PDF-") or b"%%EOF" not in content[-4096:]:
        raise HTTPException(422, "КАД не вернул целый PDF-документ")
    digest = hashlib.sha256(content).hexdigest()
    try:
        decision = kad_operations.begin_import(
            db,
            user_id=user_id,
            request_key=key,
            manifest_sha256=tasks.intake_manifest("kad_browser", [digest]),
            source=source,
            reprocess=reprocess,
            correction_of=stored_task.id if stored_task is not None else None,
        )
    except (tasks.IntakeOperationConflict, kad_operations.KadSourceConflict) as exc:
        raise HTTPException(
            409,
            {"code": "kad_source_conflict", "message": str(exc)},
        ) from None
    if decision.is_new:
        operation = decision.operation
        try:
            document = (stored_task.document if stored_task is not None
                        else tasks.store_document(db, "kad-document.pdf", content, IntakeSource.kad, user_id))
        except (OSError, tasks.ExistingDocumentUnavailable):
            raise HTTPException(503, "Хранилище документа недоступно") from None
        item = tasks.create_intake_item(db, operation_id=operation.id, item_index=0,
                                       document=document, filename="kad-document.pdf",
                                       source=IntakeSource.kad, received_by_id=user_id)
        task = tasks.create_task(db, document, user_id=user_id, request_id=request_id,
                                 intake_operation_id=operation.id, intake_item_id=item.id)
        # Keep source and explicit run lineage per task, not on a content-shared Document.
        task_source = {
            **source,
            "sha256": digest,
            "run_generation": decision.generation,
        }
        if decision.parent_task_id is not None:
            task_source["reprocessed_from_task_id"] = decision.parent_task_id
        if decision.run_reason:
            task_source["run_reason"] = decision.run_reason
        task.recognized = {SOURCE_KEY: task_source}
        task.case_number = source["caseNumber"]
        kad_operations.complete_import(db, decision, task, user_id)
    else:
        operation = decision.operation
        task = decision.task
        if task is None:
            raise HTTPException(409, "Не удалось подтвердить результат предыдущего приёма")
        tasks.log_intake_replay(db, [task], user_id, request_id)
    intent = outbox.create_intake_intent(db, task_id=task.id, operation_id=operation.id, job_kind="ocr")
    db.commit()
    queued = True
    try:
        outbox.dispatch_required(db, intent)
    except QueueUnavailable:
        queued = False  # Durable receipt is known; do not report it as a failed import.
    return {
        "task_url": f"/tasks/{task.id}",
        "queued": queued,
        "reused": not decision.is_new,
        "run_generation": decision.generation,
    }


@router.post("/tasks/{task_id}/check-stored-kad-date", name="check_stored_kad_date")
def check_stored_kad_date(
    request: Request,
    task_id: DatabaseId,
    act_date: str = Form(max_length=10),
    registry: str | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> RedirectResponse:
    def redirect(path: str, **flags: str) -> RedirectResponse:
        if registry in {"persons", "organizations", "assignments"}:
            flags["registry"] = registry
        return RedirectResponse(path + ("?" + urlencode(flags) if flags else ""), status_code=303)

    review_url = f"/tasks/{task_id}"
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "Задание не найдено")
    prior = kad_operations.stored_date_retry_source(task)
    if prior is None:
        return redirect(review_url, kad_date_retry="unavailable")
    same_date = act_date == prior["actDate"]
    if same_date and task.error != ACT_DATE_CAPTION_UNVERIFIED:
        return redirect(review_url, kad_date_retry="invalid_date")
    if any(item.get("actDate") == act_date and item["url"] != prior["selectedUrl"] for item in prior["candidates"]):
        return redirect(review_url, kad_date_retry="other_document")

    # A repeat of the same form action resolves its durable receipt, even if
    # the first response was lost or the OCR worker already finished.
    material = f"sro-robot/stored-kad-date/v1:{user.id}:{task.id}:{act_date}"
    key = hashlib.sha256(material.encode()).hexdigest()[:48]
    try:
        source = validate_source({
            **prior, "requestId": str(uuid5(NAMESPACE_URL, material)),
            "selectionReason": STORED_PDF_DATE_CHECK, "actDate": act_date,
        }, allow_stored_pdf=True)
    except ValueError:
        return redirect(review_url, kad_date_retry="invalid_date")

    document = task.document
    try:
        content, _, suffix = read_document(document.stored_path, document.content_hash,
                                           settings.upload_dir, settings.upload_max_file_bytes)
    except (OSError, ValueError, TypeError):
        return redirect(review_url, kad_date_retry="missing_pdf")
    if suffix != ".pdf":
        return redirect(review_url, kad_date_retry="missing_pdf")
    try:
        result = _accept_pdf(db, user.id, key, source, content, request_id_from_scope(request.scope),
                             reprocess=same_date, stored_task=task)
    except HTTPException as exc:
        db.rollback()
        return redirect(review_url, kad_date_retry="conflict" if exc.status_code == 409 else "missing_pdf")
    if not result["queued"]:
        return redirect(result["task_url"], ocr_retry="pending")
    return redirect(result["task_url"])


@router.get("/kad-helper/receipt/{key}", name="kad_import_receipt")
def import_receipt(key: str, user: User = Depends(current_user), db: Session = Depends(get_session)):
    """Resolve an uncertain local receipt without starting/retrying any work."""
    if not re.fullmatch(r"[0-9a-f]{48}", key):
        raise HTTPException(422, "Некорректный ключ запуска")
    operation = kad_operations.receipt_operation(db, user.id, key)
    if operation is not None:
        linked = tasks.operation_tasks(db, operation.id)
        if len(linked) != 1 or SOURCE_KEY not in (linked[0].recognized or {}):
            raise HTTPException(409, "Не удалось восстановить результат предыдущего приёма")
        return {"task_url": f"/tasks/{linked[0].id}"}
    operation = db.scalar(select(IntakeOperation).where(
        IntakeOperation.user_id == user.id, IntakeOperation.idempotency_key == key))
    if operation is None:
        raise HTTPException(404, "Приём пока не подтверждён")
    linked = tasks.operation_tasks(db, operation.id)
    if len(linked) != 1 or SOURCE_KEY not in (linked[0].recognized or {}):
        raise HTTPException(409, "Ключ относится к другому приёму")
    return {"task_url": f"/tasks/{linked[0].id}"}
