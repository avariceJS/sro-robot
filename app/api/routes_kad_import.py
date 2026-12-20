"""Authenticated same-origin import of an ordinary-browser KAD PDF."""
import hashlib
import json
import re
from urllib.parse import urlencode
from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from .deps import current_user
from .params import DatabaseId
from .. import training
from ..db.base import get_session
from ..db.models import IntakeOperation, IntakeSource, KadFailureClosure, Task, User
from ..observability import request_id_from_scope
from ..services import outbox, tasks
from ..services.artifacts import read_document
from ..services.kad_import import ACT_DATE_CAPTION_UNVERIFIED, OFFICE_INSPECTION, SOURCE_KEY, STORED_PDF_DATE_CHECK, validate_source
from ..services import bulk, kad_excel, kad_operations, kad_queue, kad_review
from ..settings import settings
from ..web.templates import templates
from ..workers.queues import QueueUnavailable

router = APIRouter(tags=["tasks"])


def _excel_response(rows=None):
    name = "kad-template" if rows is None else "kad-results"
    return Response(kad_excel.workbook(rows), media_type=kad_excel.MIME, headers={
        "Content-Disposition": f'attachment; filename="{name}.xlsx"', "Cache-Control": "private, no-store",
    })


@router.get("/kad-review/template.xlsx")
def template_excel(user: User = Depends(current_user)):
    return _excel_response()


@router.post("/kad-review/import.xlsx")
async def read_excel(request: Request, employee: int, user: User = Depends(current_user)):
    from starlette.concurrency import run_in_threadpool
    if employee != user.id:
        raise HTTPException(409, "Учётная запись изменилась.")
    try:
        raw = await run_in_threadpool(kad_excel.read, await request.body())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse({"dockets": raw}, headers={"Cache-Control": "no-store"})


@router.get("/kad-review/results.xlsx")
def results_excel(request: Request, page: int = 1, ready: bool = False,
                  user: User = Depends(current_user), db: Session = Depends(get_session)):
    history = bulk.personal_kad_history_page(db, user.id, min(max(page, 1), 100000),
                                              ready=ready, held=kad_review.held(request, user.id),
                                              view=request.query_params.get("view"))
    return _excel_response(history["acts"])


@router.post("/kad-review/results.xlsx")
def queue_excel(request: Request, employee: int = Form(...), token: str = Form(..., max_length=16384),
                user: User = Depends(current_user), db: Session = Depends(get_session)):
    if employee != user.id:
        raise HTTPException(409, "Учётная запись изменилась.")
    try:
        rows = kad_queue.queue_state(db, user.id, settings.secret_key, raw="", token=token)["items"]
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    ids = [int(row["task_url"].split("/")[-1]) for row in rows if row.get("task_url")]
    history = bulk.personal_kad_history_page(db, user.id, 1, task_ids=ids, held=kad_review.held(request, user.id))
    by_url = {f'/tasks/{act["task_id"]}': act for act in history["acts"]}
    return _excel_response([by_url.get(row.get("task_url"), {
        "case_number": row["caseNumber"], "act_date": row.get("actDate"), "status": "Приём PDF не подтверждён",
    }) for row in rows])


@router.get("/kad-review/summary")
def review_summary(request: Request, user: User = Depends(current_user), db: Session = Depends(get_session)):
    overview = bulk.kad_overview(db, user.id, kad_review.held(request, user.id))
    return templates.TemplateResponse(request, "_kad_summary.html", overview,
                                      headers={"Cache-Control": "private, no-store"})


@router.get("/kad-review/next")
def next_review(request: Request, user: User = Depends(current_user), db: Session = Depends(get_session)):
    task_id = bulk.next_kad_review(db, user.id, kad_review.held(request, user.id))
    target = f"/tasks/{task_id}?pipeline=1" if task_id else "/intake-history?source=kad"
    result = request.query_params.get("result")
    if result in ("local", "queued", "held", "test"):
        target += "&result=" + result
    return RedirectResponse(target, status_code=303)


@router.post("/kad-helper/queue")
def docket_queue(
    employee: int = Form(...),
    dated_queue: bool = Form(False),
    dockets: str = Form("", max_length=4096),
    token: str = Form("", max_length=16384),
    append_token: str = Form("", max_length=16384),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    if employee != user.id:
        raise HTTPException(409, "Учётная запись изменилась. Обновите страницу.")
    try:
        state = kad_queue.queue_state(db, user.id, settings.secret_key, raw=dockets, token=token,
                                      append_token=append_token)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if not dated_queue and any(row.get("actDate") for row in state["items"]):
        raise HTTPException(422, "Для списка с датами обновите помощник КАД до версии 0.3.10.")
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@router.post("/kad-helper/saved")
def saved_acts(employee: int = Form(...), case_number: str = Form(..., max_length=64),
               act_date: str = Form("", max_length=10), reprocess: bool = Form(False),
               user: User = Depends(current_user), db: Session = Depends(get_session)):
    if employee != user.id:
        raise HTTPException(409, "Учётная запись изменилась.")
    offers = [offer for _, source, offer in kad_operations.saved_acts(db, user.id, case_number, act_date or None)
              if not reprocess or source["selectionReason"] != OFFICE_INSPECTION]
    return JSONResponse({"acts": offers}, headers={"Cache-Control": "no-store"})


@router.post("/kad-helper/reuse")
def reuse_act(request: Request, employee: int = Form(...), case_number: str = Form(..., max_length=64),
              task_id: int = Form(..., gt=0, le=9223372036854775807), run: str = Form(..., max_length=36),
              act_date: str = Form("", max_length=10), reprocess: bool = Form(False),
              user: User = Depends(current_user), db: Session = Depends(get_session)):
    """Reuse only the selected local version. Fresh OCR requires explicit reprocessing."""
    if employee != user.id:
        raise HTTPException(409, "Учётная запись изменилась.")
    for task, source, _ in kad_operations.saved_acts(db, user.id, case_number, act_date or None):
        if task.id != task_id:
            continue
        document = task.document
        try:
            content, _, suffix = read_document(document.stored_path, document.content_hash,
                                               training.upload_dir(), settings.upload_max_file_bytes)
            if suffix != ".pdf" or not content.startswith(b"%PDF-") or b"%%EOF" not in content[-4096:]:
                raise ValueError
            source = validate_source({**source, "requestId": run}, allow_stored_pdf=True)
        except (OSError, ValueError):
            break
        return _accept_pdf(db, user.id, run.replace("-", "").lower() + "0" * 16,
                           source, content, request_id_from_scope(request.scope),
                           reprocess=reprocess, saved_parent=task)
    raise HTTPException(409, "Сохранённый акт недоступен или изменился. Откройте поиск заново.")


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
    *, reprocess: bool = False, stored_task: Task | None = None, saved_parent: Task | None = None,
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
    if saved_parent is not None:
        # A concurrent import may have replaced the selected version under
        # the same public URL. Never turn a local choice into a fresh import.
        if reprocess:
            matches = decision.parent_task_id == saved_parent.id
        else:
            matches = not decision.is_new and decision.task is not None and decision.task.id == saved_parent.id
        if (not matches or saved_parent.status not in kad_operations.REUSABLE_STATUSES
                or saved_parent.document.content_hash != digest or saved_parent.case_number != source["caseNumber"]):
            db.rollback()
            raise HTTPException(409, "Версия документа изменилась. Выберите акт заново.")
    if decision.is_new:
        operation = decision.operation
        try:
            local = saved_parent or stored_task
            document = (local.document if local is not None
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
        if saved_parent is not None:
            db.commit()
            return {"task_url": f"/tasks/{task.id}", "reused": True}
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


def _failure_actor(employee: int = Form(...), user: User = Depends(current_user)) -> User:
    if employee != user.id:
        raise HTTPException(409, "Учётная запись изменилась. Откройте очередь заново.")
    return user


def _stored_retry_task(db: Session, user: User, task_id: int) -> Task:
    task = db.get(Task, task_id)
    if task is None or bulk.personal_kad_stage(db, user.id, task_id) not in ("problem", "closed", "previous"):
        raise HTTPException(404, "Задание не найдено в вашей очереди")
    return task


@router.post("/tasks/{task_id}/close-kad-error", name="close_kad_error")
def close_kad_error(request: Request, task_id: DatabaseId, user: User = Depends(_failure_actor),
                    db: Session = Depends(get_session)):
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "Задание не найдено")
    tasks.lock_task_for_update(db, task)
    stage = bulk.personal_kad_stage(db, user.id, task_id)
    if stage not in ("problem", "closed") or not kad_operations.stored_failure_source(task):
        raise HTTPException(409, "Обновите очередь и проверьте состояние задания.")
    if stage != "closed":
        db.add(KadFailureClosure(task_id=task.id, user_id=user.id))
        db.commit()
    kad_review.remember_result(request, user.id, task.id, "closed")
    return RedirectResponse("/intake-history?source=kad&view=problem&result=closed", status_code=303)


@router.post("/tasks/{task_id}/retry-kad-pdf", name="retry_kad_pdf")
def retry_kad_pdf(request: Request, task_id: DatabaseId, user: User = Depends(_failure_actor),
                  db: Session = Depends(get_session)):
    task = _stored_retry_task(db, user, task_id)
    prior = kad_operations.stored_failure_source(task)
    if not prior or kad_operations.stored_date_retry_source(task):
        return RedirectResponse(f"/tasks/{task_id}?kad_date_retry=unavailable", status_code=303)
    material = f"sro-robot/stored-kad-retry/v1:{user.id}:{task.id}"
    source = {**prior, "requestId": str(uuid5(NAMESPACE_URL, material))}
    return _submit_stored_pdf(request, db, user, task, source, material, True)


def _stored_redirect(path: str, registry, **flags: str) -> RedirectResponse:
    if registry in {"persons", "organizations", "assignments"}:
        flags["registry"] = registry
    return RedirectResponse(path + ("?" + urlencode(flags) if flags else ""), status_code=303)


@router.post("/tasks/{task_id}/check-stored-kad-date", name="check_stored_kad_date")
def check_stored_kad_date(
    request: Request,
    task_id: DatabaseId,
    act_date: str = Form(max_length=10),
    registry: str | None = None,
    user: User = Depends(_failure_actor),
    db: Session = Depends(get_session),
) -> RedirectResponse:
    review_url = f"/tasks/{task_id}"
    task = _stored_retry_task(db, user, task_id)
    prior = kad_operations.stored_date_retry_source(task)
    if prior is None:
        return _stored_redirect(review_url, registry, kad_date_retry="unavailable")
    same_date = act_date == prior["actDate"]
    if same_date and task.error != ACT_DATE_CAPTION_UNVERIFIED:
        return _stored_redirect(review_url, registry, kad_date_retry="invalid_date")
    if any(item.get("actDate") == act_date and item["url"] != prior["selectedUrl"] for item in prior["candidates"]):
        return _stored_redirect(review_url, registry, kad_date_retry="other_document")

    # A repeat of the same form action resolves its durable receipt, even if
    # the first response was lost or the OCR worker already finished.
    material = f"sro-robot/stored-kad-date/v1:{user.id}:{task.id}:{act_date}"
    try:
        source = validate_source({
            **prior, "requestId": str(uuid5(NAMESPACE_URL, material)),
            "selectionReason": STORED_PDF_DATE_CHECK, "actDate": act_date,
        }, allow_stored_pdf=True)
    except ValueError:
        return _stored_redirect(review_url, registry, kad_date_retry="invalid_date")

    return _submit_stored_pdf(request, db, user, task, source, material, same_date, registry)


def _submit_stored_pdf(request, db, user, task, source, material, reprocess, registry=None):
    review_url = f"/tasks/{task.id}"
    key = hashlib.sha256(material.encode()).hexdigest()[:48]
    document = task.document
    try:
        content, _, suffix = read_document(document.stored_path, document.content_hash,
                                           training.upload_dir(), settings.upload_max_file_bytes)
    except (OSError, ValueError, TypeError):
        return _stored_redirect(review_url, registry, kad_date_retry="missing_pdf")
    if suffix != ".pdf":
        return _stored_redirect(review_url, registry, kad_date_retry="missing_pdf")
    try:
        result = _accept_pdf(db, user.id, key, source, content, request_id_from_scope(request.scope),
                             reprocess=reprocess, stored_task=task)
    except HTTPException as exc:
        db.rollback()
        return _stored_redirect(review_url, registry, kad_date_retry="conflict" if exc.status_code == 409 else "missing_pdf")
    if not result["queued"]:
        return _stored_redirect(result["task_url"], registry, ocr_retry="pending")
    return _stored_redirect(result["task_url"], registry)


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
