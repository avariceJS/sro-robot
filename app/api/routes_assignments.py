"""Internal debtor cards and resumable appointment drafts."""

from __future__ import annotations

from hashlib import sha256
import secrets
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import urlencode, urljoin

from sro_robot.config import Config
from .. import training
from ..settings import settings

from sro_robot.core.models import confidence_at_least

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from playwright.sync_api import Error as BrowserError
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, String, and_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Bundle, Session, aliased, joinedload, load_only, selectinload

from sro_robot.core.validators import valid_inn
from sro_robot.platform.errors import SroError
from sro_robot.platform.pages import ASSIGNMENT_LIST_PATH

from ..db.base import get_session
from ..db.models import (
    AssignmentCreateRequest, AssignmentDraft, AssignmentDraftRevision, CasePackage, CasePackageTaskEvent,
    DebtorCardCreateRequest, DebtorCardDraft, DebtorCardDraftRevision, Document, IntakeItem, KadSourceRun, Task,
    TaskStatus, UploadTransportBatch, UploadTransportBatchItem,
    UploadTransportChunkReceipt, User,
)
from ..services import assignment_choices, assignment_documents, assignment_submission, assignments, training_registry
from ..services import case_packages
from ..services import bulk, tasks, fields, kad_import, kad_operations, kad_review, person_submission
from ..observability import request_id_from_scope
from ..web.templates import templates
from ..workers.queues import QueueUnavailable, enqueue_sro_form_preview
from . import routes_assignment_documents, routes_assignment_workday
from .deps import current_user, require_form_employee
from .params import DatabaseId, MAX_DATABASE_ID
from .review_conflicts import person_window_available, remember_person_preview, review_conflict_response


def _assignment_source_documents(db: Session, source_task_id: int | None) -> list[dict[str, str | int]]:
    """List the explicit source and acts in its currently active case packages."""
    if source_task_id is None:
        return []
    latest_source_membership = (
        select(
            CasePackageTaskEvent.case_package_id,
            func.max(CasePackageTaskEvent.id).label("event_id"),
        )
        .where(CasePackageTaskEvent.task_id == source_task_id)
        .group_by(CasePackageTaskEvent.case_package_id)
        .cte("latest_source_case_membership")
    )
    source_packages = (
        select(CasePackageTaskEvent.case_package_id.label("package_id"))
        .join(latest_source_membership, latest_source_membership.c.event_id == CasePackageTaskEvent.id)
        .where(
            CasePackageTaskEvent.action == "added",
        )
        .cte("active_source_case_packages")
    )
    latest_package_membership = (
        select(
            CasePackageTaskEvent.case_package_id,
            CasePackageTaskEvent.task_id,
            func.max(CasePackageTaskEvent.id).label("event_id"),
        )
        .where(CasePackageTaskEvent.case_package_id.in_(select(source_packages.c.package_id)))
        .group_by(CasePackageTaskEvent.case_package_id, CasePackageTaskEvent.task_id)
        .cte("latest_active_package_membership")
    )
    package_members = (
        select(
            CasePackage.title.label("package_title"),
            Task.id.label("task_id"),
            IntakeItem.filename.label("filename"),
        )
        .select_from(source_packages)
        .join(CasePackage, CasePackage.id == source_packages.c.package_id)
        .join(latest_package_membership, latest_package_membership.c.case_package_id == CasePackage.id)
        .join(CasePackageTaskEvent, CasePackageTaskEvent.id == latest_package_membership.c.event_id)
        .join(Task, Task.id == CasePackageTaskEvent.task_id)
        .join(Document, Document.id == Task.document_id)
        .outerjoin(IntakeItem, IntakeItem.id == Task.intake_item_id)
        .where(CasePackageTaskEvent.action == "added")
    )
    source_task = (
        select(
            literal("Исходное задание").label("package_title"),
            Task.id.label("task_id"),
            IntakeItem.filename.label("filename"),
        )
        .select_from(Task)
        .join(Document, Document.id == Task.document_id)
        .outerjoin(IntakeItem, IntakeItem.id == Task.intake_item_id)
        .where(Task.id == source_task_id)
    )
    rows = db.execute(source_task.union_all(package_members).order_by("task_id", "package_title")).all()
    if not rows:
        return []
    titles_by_task: dict[int, set[str]] = {}
    filenames: dict[int, str] = {}
    for package_title, task_id, filename in rows:
        titles_by_task.setdefault(task_id, set()).add(package_title)
        if filename:
            filenames[task_id] = filename
    return [
        {
            "task_id": task_id,
            "label": (
                f"Задание {task_id} · {', '.join(sorted(titles))} · "
                f"{filenames.get(task_id) or 'имя поступления недоступно'}"
            ),
            "preview_url": f"/tasks/{task_id}/document/preview",
            "download_url": f"/tasks/{task_id}/document",
        }
        for task_id, titles in sorted(titles_by_task.items(), key=lambda item: (item[0] != source_task_id, item[0]))
    ]


def _applicant_source_batch_work_urls(db: Session, draft_ids: list[int]) -> dict[int, str]:
    """Link only exact applicant source receipts back to their mixed batch folder."""
    if not draft_ids:
        return {}
    rows = db.execute(
        select(AssignmentDraft.id, UploadTransportBatch.id)
        .join(Task, Task.id == AssignmentDraft.source_task_id)
        .join(IntakeItem, and_(
            IntakeItem.id == Task.intake_item_id,
            IntakeItem.operation_id == Task.intake_operation_id,
            IntakeItem.document_id == Task.document_id,
        ))
        .join(UploadTransportChunkReceipt,
              UploadTransportChunkReceipt.operation_id == Task.intake_operation_id)
        .join(UploadTransportBatch,
              UploadTransportBatch.id == UploadTransportChunkReceipt.batch_id)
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
            Document.id == Task.document_id,
            Document.content_hash == UploadTransportBatchItem.content_sha256,
        ))
        .where(AssignmentDraft.id.in_(draft_ids), AssignmentDraft.source_role == "applicant")
    ).all()
    return {draft_id: f"/upload-batches/{batch_id}/work?registry=assignments"
            for draft_id, batch_id in rows}

router = APIRouter(tags=["internal-work"])
router.include_router(routes_assignment_documents.router)
router.include_router(routes_assignment_workday.router)
WORKLIST_PAGE_SIZE = 50


def _positive_int(value: str, *, maximum: int = MAX_DATABASE_ID) -> int | None:
    if not value.isascii() or not value.isdigit() or len(value) > 10:
        return None
    parsed = int(value)
    return parsed if 0 < parsed <= maximum else None


def _literal_contains_pattern(value: str) -> str:
    """Build a literal substring pattern for SQL LIKE/ILIKE."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _debtor_identity_search_predicates(pattern: str):
    """Match names and identifiers shared by person, company, and IP cards."""
    return (
        DebtorCardDraft.display_name.ilike(pattern, escape="\\"),
        DebtorCardDraft.inn.ilike(pattern, escape="\\"),
        DebtorCardDraft.values["legal_name"]["value"].astext.ilike(pattern, escape="\\"),
        DebtorCardDraft.values["short_name"]["value"].astext.ilike(pattern, escape="\\"),
        DebtorCardDraft.values["debtor_name"]["value"].astext.ilike(pattern, escape="\\"),
        DebtorCardDraft.values["ogrn"]["value"].astext.ilike(pattern, escape="\\"),
        DebtorCardDraft.values["ogrnip"]["value"].astext.ilike(pattern, escape="\\"),
        DebtorCardDraft.values["kpp"]["value"].astext.ilike(pattern, escape="\\"),
    )


def _worklist_page(request, db, statement, entity, path, filters):
    """Return a stable ID-keyset page; inserts cannot shift the next-page boundary."""
    base = statement.order_by(None)
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    pages = max(1, (total + WORKLIST_PAGE_SIZE - 1) // WORKLIST_PAGE_SIZE)
    maximum = 2 * MAX_DATABASE_ID if path == "/debtors" else MAX_DATABASE_ID
    before_id = after_id = None
    if pages > 1:
        before_id = _positive_int(request.query_params.get("before", ""), maximum=maximum)
        after_id = _positive_int(request.query_params.get("after", ""), maximum=maximum)
    rows = []
    if before_id:
        rows = db.scalars(
            statement.where(entity.id < before_id)
            .order_by(entity.id.desc()).limit(WORKLIST_PAGE_SIZE)
        ).all()
    elif after_id:
        rows = list(db.scalars(
            statement.where(entity.id > after_id)
            .order_by(entity.id.asc()).limit(WORKLIST_PAGE_SIZE)
        ).all())
        rows.reverse()
    if rows:
        base_rows = base.subquery()
        preceding = db.scalar(
            select(func.count()).select_from(base_rows).where(base_rows.c.id > rows[0].id)
        ) or 0
        page = min(pages, preceding // WORKLIST_PAGE_SIZE + 1)
    else:
        page = min(_positive_int(request.query_params.get("page", "1")) or 1, pages)
        if before_id:
            page = pages
        elif after_id:
            page = 1
        preceding = (page - 1) * WORKLIST_PAGE_SIZE
        rows = db.scalars(
            statement.order_by(entity.id.desc())
            .offset(preceding).limit(WORKLIST_PAGE_SIZE)
        ).all()

    previous_url = next_url = ""
    if rows and preceding:
        previous_url = f"{path}?{urlencode({**filters, 'after': rows[0].id})}"
    if rows and preceding + len(rows) < total:
        next_url = f"{path}?{urlencode({**filters, 'before': rows[-1].id})}"
    return rows, total, page, pages, previous_url, next_url


def _revision_history_page(
    request, db, *, base, id_column, revision_column, parent_column, parent_id, path,
):
    """Load one immutable revision page, separate from worklist cursors."""
    statement = base.where(parent_column == parent_id)
    total = db.scalar(
        select(func.count(id_column)).where(parent_column == parent_id)
    ) or 0
    pages = max(1, (total + WORKLIST_PAGE_SIZE - 1) // WORKLIST_PAGE_SIZE)
    before = _positive_int(request.query_params.get("revision_before", ""))
    after = _positive_int(request.query_params.get("revision_after", ""))
    if before:
        rows = db.execute(
            statement.where(revision_column < before)
            .order_by(revision_column.desc()).limit(WORKLIST_PAGE_SIZE)
        ).all()
    elif after:
        rows = list(db.execute(
            statement.where(revision_column > after)
            .order_by(revision_column.asc()).limit(WORKLIST_PAGE_SIZE)
        ).all())
        rows.reverse()
    else:
        rows = db.execute(
            statement.order_by(revision_column.desc()).limit(WORKLIST_PAGE_SIZE)
        ).all()

    page = 1
    if (before or after) and rows:
        preceding = db.scalar(
            select(func.count(id_column)).where(
                parent_column == parent_id,
                revision_column > rows[0].revision,
            )
        ) or 0
        page = min(pages, preceding // WORKLIST_PAGE_SIZE + 1)

    previous_url = next_url = ""
    if rows and page > 1:
        previous_url = f"{path}?{urlencode({'revision_after': max(row.revision for row in rows)})}"
    if rows and page < pages:
        next_url = f"{path}?{urlencode({'revision_before': min(row.revision for row in rows)})}"
    return rows, total, page, pages, previous_url, next_url


def _card_revision_page(request, db, card_id):
    base = select(
        DebtorCardDraftRevision.revision,
        DebtorCardDraftRevision.created_at,
        DebtorCardDraftRevision.snapshot["preparation_state"].astext.label("preparation_state"),
        DebtorCardDraftRevision.snapshot["origin"].astext.label("origin"),
        User.full_name,
        User.login,
    ).join(User, User.id == DebtorCardDraftRevision.changed_by_id)
    return _revision_history_page(
        request,
        db,
        base=base,
        id_column=DebtorCardDraftRevision.id,
        revision_column=DebtorCardDraftRevision.revision,
        parent_column=DebtorCardDraftRevision.debtor_card_id,
        parent_id=card_id,
        path=f"/debtors/{card_id}",
    )


def _assignment_revision_page(request, db, assignment_id):
    base = select(
        AssignmentDraftRevision.revision,
        AssignmentDraftRevision.status,
        AssignmentDraftRevision.created_at,
        User.full_name,
        User.login,
    ).join(User, User.id == AssignmentDraftRevision.changed_by_id)
    return _revision_history_page(
        request,
        db,
        base=base,
        id_column=AssignmentDraftRevision.id,
        revision_column=AssignmentDraftRevision.revision,
        parent_column=AssignmentDraftRevision.assignment_draft_id,
        parent_id=assignment_id,
        path=f"/assignments/{assignment_id}",
    )


def _confidence_at_least(field: dict, threshold: float) -> bool:
    return confidence_at_least(field.get("confidence"), threshold)


def _assignment_from_kad(db: Session, draft: AssignmentDraft) -> bool:
    # Only the assignment's own source can determine where saving returns.
    # An unrelated KAD act on the debtor card does not change manual work.
    return bool(draft.source_task_id and db.scalar(
        select(KadSourceRun.id).where(KadSourceRun.task_id == draft.source_task_id)
    ))


def _return_to_kad(request: Request, *, duplicate: bool = False) -> RedirectResponse:
    if not duplicate and request.query_params.get("return_to") == "next":
        return RedirectResponse("/kad-review/next?result=local", status_code=303)
    if not duplicate and request.query_params.get("return_to") == "queue":
        return RedirectResponse("/intake-history?source=kad&ready=1&local=saved", status_code=303)
    # One-shot feedback for the next search. Never put case or debtor data in the cookie.
    request.scope.get("session", {})["local_review_result"] = "duplicate" if duplicate else "saved"
    return RedirectResponse("/debtors/intake", status_code=303)


@router.post("/tasks/{task_id}/approve-internal-card", name="approve_internal_debtor_card")
async def approve_internal_debtor_card(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    """Save corrections, attribute approval and persist an internal card atomically."""
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Задание не найдено")
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    values = {spec.attr: str(form.get(spec.attr, "") or "") for spec in fields.scenario_of(task).fields}
    prepare_assignment = form.get("prepare_assignment") == "1"
    open_sro_form = form.get("open_sro_form") == "1"
    save_and_exit = form.get("save_and_exit") == "1"
    simulated = form.get("save_to_test") == "1"
    direct = form.get("save_to_sro") == "1"
    if (simulated and not training.active()) or (training.active() and (direct or open_sro_form)):
        raise HTTPException(409, "Режим изменился. Откройте дело заново.")
    defer = form.get("defer_kad") == "1"
    if sum((defer, direct, simulated, save_and_exit, prepare_assignment, open_sro_form)) > 1:
        raise HTTPException(409, "Выберите одно действие.")
    destination = request.query_params.get("return_to")

    def saved_response(card_id):
        if save_and_exit and destination != "card":
            if destination in ("next", "queue"):
                kad_review.remember_result(request, user.id, task_id, "local")
            return _return_to_kad(request)
        return RedirectResponse(f"/debtors/{card_id}?created=1", status_code=303)

    def duplicate_response():
        if save_and_exit and not destination:
            return _return_to_kad(request, duplicate=True)
        return RedirectResponse(f"/tasks/{task_id}?internal_card=duplicate", status_code=303)

    if form.get("save_reviewed") == "1":
        raise HTTPException(409, "Обновите страницу для открытия формы СРОАрбитра")
    if open_sro_form and (prepare_assignment or not person_window_available(task)):
        raise HTTPException(409, "Открытие окна СРОАрбитра недоступно для этого задания")
    try:
        tasks.assert_review_token(db, task, str(form.get("review_token", "")))
    except ValueError as exc:
        if not defer and not direct and not simulated and not open_sro_form and tasks.approved_review_replay_matches(db, task, values, user.id):
            existing_card = db.scalar(
                select(DebtorCardDraft)
                .where(DebtorCardDraft.source_task_id == task_id)
                .with_for_update()
            )
            if existing_card is not None and existing_card.preparation_state == "reviewed":
                if not prepare_assignment:
                    db.commit()
                    return saved_response(existing_card.id)
                existing_assignment = db.scalar(select(AssignmentDraft).where(
                    AssignmentDraft.source_task_id == task_id,
                    AssignmentDraft.debtor_card_id == existing_card.id,
                    AssignmentDraft.source_role == "debtor",
                ))
                if existing_assignment is not None:
                    db.commit()
                    return RedirectResponse(f"/assignments/{existing_assignment.id}", status_code=303)
            elif save_and_exit and assignments.debtor_duplicate_on_replay(db, task):
                db.commit()
                return duplicate_response()
        db.rollback()
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="approve",
            user_id=user.id,
            request_id=request_id_from_scope(request.scope),
        )
        db.commit()
        return review_conflict_response(request, task, user, db, values)
    if (direct and task.scenario == "entity_review" and task.status == TaskStatus.approved
            and not person_submission.available(task, user)):
        raise HTTPException(409, "Сохранение недоступно. Проверьте сотрудника и состояние карточки.")
    try:
        advance = request.query_params.get("return_to") == "next"
        if defer or advance:
            if not bulk.can_review_kad(db, user.id, task_id):
                raise HTTPException(409, "Задание недоступно в вашей очереди сверки.")
        elif direct and not destination:
            advance = bulk.can_review_kad(db, user.id, task_id)
        tasks.save_values(db, task, values, user.id, request_id=request_id_from_scope(request.scope))
        if defer:
            db.commit()
            previous = kad_review.held(request, user.id)
            request.session["kad_hold"] = {"employee": user.id, "tasks": [task_id, *[i for i in previous if i != task_id]][:100]}
            kad_review.remember_result(request, user.id, task_id, "held")
            return RedirectResponse("/kad-review/next?result=held", status_code=303)
        tasks.approve(db, task, user.id, request_id=request_id_from_scope(request.scope))
        if direct:
            from .routes_tasks import _deliver_submission
            try:
                nonce = person_submission.admit(db, task, user, "direct", tasks.review_token(task))
            except (assignments.DuplicateDraft, assignments.DraftNotReady, assignments.DraftConflict):
                raise
            except ValueError as exc:
                raise assignments.DraftNotReady(str(exc)) from exc
            db.commit()
            return _deliver_submission(task_id, user.id, nonce, advance=request if advance else None)
        matching = assignments.reviewed_debtor_match(db, task) if open_sro_form else None
        if matching is not None and matching.source_task_id != task.id:
            # A fresh SRO blank uses the approved act. Never overwrite another
            # act's internal card or silently attach a conflicting identity.
            card = assignments.person_window_card(db, task, matching.id, lock=True)
        else:
            card = assignments.create_debtor_card_from_task(db, task_id, user.id)
        if simulated:
            record_id = training_registry.save_card(db, user, card, task)
            db.commit()
            if advance:
                kad_review.remember_result(request, user.id, task_id, "test", record_id=record_id)
                return RedirectResponse("/kad-review/next?result=test", status_code=303)
            return RedirectResponse(f"/test-registry/{record_id}", status_code=303)
        draft = assignments.create_assignment_draft(
            db, card.id, user.id, source_task_id=task.id,
            initial_status="awaiting_information", office_handoff=True,
        ) if prepare_assignment else None
        db.commit()
    except assignments.DuplicateDraft:
        # This domain conflict occurs before insertion and leaves the transaction
        # usable. Preserve the employee's corrections and approval for review.
        db.commit()
        if open_sro_form:
            remember_person_preview(request, task, user.id)
            return RedirectResponse(f"/tasks/{task_id}?chrome_preview=1", status_code=303)
        return duplicate_response()
    except (assignments.DraftNotReady, assignments.DraftConflict, fields.BoundAddressConflict) as exc:
        db.rollback()
        tasks.log_operator_action_not_applied(
            db,
            task,
            action="approve",
            user_id=user.id,
            request_id=request_id_from_scope(request.scope),
        )
        db.commit()
        if (isinstance(exc, assignments.DraftNotReady) and (simulated or direct)
                and task.scenario in ("person_card", "entity_review")
                and task.status in (TaskStatus.needs_review, TaskStatus.approved)
                and tasks.review_token(task) == form.get("review_token")):
            # Only put unsaved edits back on the exact snapshot they came from.
            from .routes_tasks import render_task_page
            return render_task_page(request, task, user, db, submission_error=str(exc), submitted=values)
        outcome = "не изменена" if isinstance(exc, assignments.DraftConflict) else "не создана"
        return review_conflict_response(
            request, task, user, db, values,
            message=f"Внутренняя карточка {outcome}: {exc}. Введённые значения не сохранены.",
        )
    except (ValueError, IntegrityError) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Данные изменились или не готовы. Обновите страницу и проверьте поля") from exc
    if draft is not None:
        return RedirectResponse(f"/assignments/{draft.id}?created=1", status_code=303)
    if open_sro_form:
        # The Chrome helper requests the vendor preview after the local
        # transaction has committed. An unresolved vendor attempt cannot roll
        # back the reviewed document or the internal card.
        remember_person_preview(request, task, user.id)
        return RedirectResponse(f"/tasks/{task_id}?chrome_preview=1", status_code=303)
    return saved_response(card.id)


def _deliver_person_window(task_id: int, user_id: int, blank_request: str | None) -> RedirectResponse:
    try:
        enqueue_sro_form_preview(task_id, user_id, open_sro_form=True, blank_request=blank_request)
    except QueueUnavailable:
        return RedirectResponse(f"/tasks/{task_id}?sro_delivery=unknown", status_code=303)
    return RedirectResponse(f"/tasks/{task_id}?chrome_preview=1", status_code=303)


@router.post("/tasks/{task_id}/retry-person-window", name="retry_person_window")
def retry_person_window(
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "Задание не найдено")
    tasks.lock_task_for_update(db, task)
    if (not tasks.person_window_in_progress(task) or task.browser_decision != "open_sro_form"
            or task.approved_by_id != user.id or not task.dry_run or not person_window_available(task)
            or not tasks.approval_matches(db, task)):
        raise HTTPException(409, "Повторная доставка для этого задания недоступна")
    task.error = ""
    db.commit()
    return _deliver_person_window(task_id, user.id, tasks.person_blank_request(task))


@router.post("/tasks/{task_id}/saved-person-assignment", name="create_assignment_after_sro_save")
def create_assignment_after_sro_save(
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    employee: Annotated[str | None, Form()] = None,
):
    require_form_employee(employee, user.id)
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "Задание не найдено")
    tasks.lock_task_for_update(db, task)
    firm_source = assignments.submitted_firm_source(task)
    saved = bool(task.scenario == "person_card" and tasks.saved_sro_record_url(task))
    reviewed = (
        assignments.verified_firm_submission(task)
        or (assignments.submitted_person_source(task)
            and task.browser_decision in ("existing_found", "closed", "expired", "preview_failed"))
    )
    if not (saved or reviewed):
        raise HTTPException(409, "Сохранение карточки в СРОАрбитре ещё не подтверждено")
    card_id = task.preview_destination["debtor_card_id"] if firm_source else tasks.person_window_debtor_id(task)
    if card_id is None:
        card_id = db.scalar(select(DebtorCardDraft.id).where(DebtorCardDraft.source_task_id == task_id))
    if card_id is None:
        raise HTTPException(409, "Внутренняя карточка должника недоступна")
    try:
        draft = assignments.create_assignment_draft(
            db, card_id, user.id, source_task_id=task.id,
            initial_status="awaiting_information", office_handoff=True,
        )
        db.commit()
    except (assignments.DraftNotReady, assignments.DraftConflict) as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    return RedirectResponse(f"/assignments/{draft.id}", status_code=303)



def _existing_debtor_preview(db: Session, user: User, debtor: DebtorCardDraft, *, case_number: str | None = None):
    from sro_robot.core.models import DebtorCard, card_from_fields
    from sro_robot.platform import SroError
    from ..services import sro_person_preview

    if (not settings.sro_local_person_window or settings.sro_recognition_only
            or settings.sro_existing_card_test_mode or debtor.entity_kind != "person"
            or debtor.preparation_state != "reviewed"):
        raise HTTPException(409, "Для просмотра нужна проверенная карточка физлица.")
    person = card_from_fields(DebtorCard, debtor.values)
    if case_number is not None:
        person.case_number.value = case_number
    try:
        data = sro_person_preview.read_existing_form(db, user.id, person)
    except SroError as exc:
        raise HTTPException(409, tasks.SRO_PREVIEW_FAILURE_MESSAGES.get(
            exc.code, "Не удалось подтвердить карточку в реестре СРОАрбитра.",
        )) from exc
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


@router.api_route("/debtors/{debtor_id}/sro-person-preview", methods=["GET", "POST"])
def preview_existing_debtor(
    request: Request, debtor_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    debtor = db.get(DebtorCardDraft, debtor_id)
    if debtor is None:
        raise HTTPException(404, "Карточка не найдена")
    if debtor.source_task_id:
        from .routes_tasks import _person_preview_for_source
        return _person_preview_for_source(request, debtor.source_task_id, user, db)
    return _existing_debtor_preview(db, user, debtor)


@router.api_route("/assignments/{assignment_id}/sro-person-preview", methods=["GET", "POST"])
def preview_assignment_debtor(
    request: Request,
    assignment_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    from .routes_tasks import _person_preview_for_source

    draft = db.get(AssignmentDraft, assignment_id)
    if draft is None or draft.debtor_card is None:
        raise HTTPException(404, "Карточка должника не найдена")
    source = draft.source_task if draft.source_role == "debtor" else None
    if (source is not None and source.scenario == "person_card" and source.approved_by_id is not None
            and source.status != TaskStatus.rejected and tasks.approval_matches(db, source)
            and draft.case_number == (source.values or {}).get("case_number")
            and assignments._person_matches_window(source, draft.debtor_card)):
        return _person_preview_for_source(request, source.id, user, db)
    return _existing_debtor_preview(db, user, draft.debtor_card, case_number=draft.case_number)


def _kad_registry_reviews(db, registry: str, query: str):
    """Use the persisted OCR destination until the source has its own internal card."""
    person = registry == "persons"
    route = Task.recognized[tasks.MIXED_ROUTE_KEY]
    reviews = select(Task).outerjoin(KadSourceRun, KadSourceRun.task_id == Task.id).where(
        Task.status == TaskStatus.needs_review,
        Task.scenario == ("person_card" if person else "entity_review"),
        Task.recognized[kad_import.SOURCE_KEY]["provider"].astext == "kad.arbitr.ru",
        route["registry"].astext == registry,
        route["subject_kind"].astext.in_(("person",) if person else ("legal_entity", "sole_proprietor")),
        ~select(DebtorCardDraft.id).where(DebtorCardDraft.source_task_id == Task.id).exists(),
        kad_operations.latest_completed_run_clause(),
    )
    if not query:
        return reviews

    pattern = _literal_contains_pattern(query)
    names = ("last_name", "first_name", "middle_name") if person else (
        "legal_name", "short_name", "debtor_name", "ogrn", "ogrnip", "kpp",
    )
    attrs = (*names, "inn", "address")

    def shown(key):
        return func.coalesce(Task.values[key].astext, Task.recognized[key]["value"].astext, "")

    direct = or_(
        shown("case_number").ilike(pattern, escape="\\"),
        func.concat_ws(" ", *(shown(key) for key in attrs)).ilike(pattern, escape="\\"),
    )
    if not person:
        return reviews.where(direct)

    # SQL can narrow the candidates, but only review_fields knows which OCR
    # occurrence won. A different participant's INN must never match this row.
    suggestion = func.jsonb_array_elements(
        Task.recognized[tasks.REVIEW_SUGGESTIONS_KEY], type_=JSONB,
    ).column_valued("suggestion")
    possible = select(1).where(
        suggestion["kind"].astext == "application_person",
        func.concat_ws(" ", *(suggestion["fields"][key]["value"].astext for key in attrs))
        .ilike(pattern, escape="\\"),
    ).exists()
    candidates = reviews.where(~direct, possible).options(load_only(
        Task.id, Task.scenario, Task.recognized, Task.values,
    )).execution_options(yield_per=100)
    matches = []
    for task in db.scalars(candidates):
        values = {row.attr: row.value for row in fields.review_fields(task)}
        if query.casefold() in " ".join(values.get(key, "") for key in attrs).casefold():
            matches.append(task.id)
    return reviews.where(or_(direct, Task.id.in_(matches)))


def _earlier_prepared_card():
    # Keep a way to review the existing draft when reprocessing the same
    # selected PDF. Never hide a reviewed card or link across separate acts.
    earlier = aliased(KadSourceRun)
    card = aliased(DebtorCardDraft)
    return select(card.id).join(earlier, earlier.task_id == card.source_task_id).where(
        earlier.source_identity_sha256 == KadSourceRun.source_identity_sha256,
        earlier.generation < KadSourceRun.generation,
        card.preparation_state == "prepared",
        card.inn == func.coalesce(Task.values["inn"].astext, Task.recognized["inn"]["value"].astext),
        Task.recognized[assignments.PREPARATION_KEY]["possible_card_id"].astext == card.id.cast(String),
    ).correlate(Task, KadSourceRun).scalar_subquery()


def _kad_registry_row(task: Task, earlier_card_id):
    # Reuse the exact candidate and operator edits shown when opening the link.
    values = {row.attr: row.value for row in fields.review_fields(task)}
    kind = task.recognized[tasks.MIXED_ROUTE_KEY]["subject_kind"]
    if kind == "person":
        name = " ".join(values.get(key, "") for key in ("last_name", "first_name", "middle_name")).strip()
    else:
        name = values.get("legal_name" if kind == "legal_entity" else "debtor_name")
    return SimpleNamespace(
        id=MAX_DATABASE_ID + task.id, review_task_id=task.id, entity_kind=kind,
        display_name=name or "Проверить данные", inn=values.get("inn"),
        values={"case_number": {"value": values.get("case_number")}}, updated_at=task.updated_at,
        earlier_card_id=earlier_card_id,
        preparation_state="prepared",
    )


def _registry_page(request, db, statement, filters, registry, query):
    # Keep KAD reviews first and existing card cursors intact. Only hydrate one page.
    reviews = _kad_registry_reviews(db, registry, query)
    pending = reviews.with_only_columns(
        (Task.id.cast(BigInteger) + MAX_DATABASE_ID).label("id"), Task.updated_at,
        _earlier_prepared_card().label("earlier_card_id"),
    ).cte("pending_kad")
    existing = statement.with_only_columns(DebtorCardDraft.id, DebtorCardDraft.updated_at, literal(None)).where(
        ~select(pending.c.id).where(pending.c.earlier_card_id == DebtorCardDraft.id).exists()
    )
    entries = select(pending).union_all(existing).subquery()
    index = select(Bundle("entry", *entries.c))
    rows, *pagination = _worklist_page(request, db, index, entries.c, "/debtors", filters)
    task_ids = {row.id - MAX_DATABASE_ID: row.earlier_card_id for row in rows if row.id > MAX_DATABASE_ID}
    card_ids = [row.id for row in rows if row.id <= MAX_DATABASE_ID]
    cards = []
    if task_ids:
        pending = reviews.where(Task.id.in_(list(task_ids))).options(load_only(
            Task.id, Task.scenario, Task.recognized, Task.values, Task.case_number, Task.updated_at,
        )).order_by(Task.id.desc())
        cards.extend(_kad_registry_row(task, task_ids[task.id]) for task in db.scalars(pending))
    if card_ids:
        cards.extend(db.scalars(statement.where(DebtorCardDraft.id.in_(card_ids)).order_by(DebtorCardDraft.id.desc())))
    return cards, *pagination


@router.get("/debtors", name="debtor_cards_page")
def debtor_cards_page(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    query = request.query_params.get("q", "").strip()[:120]
    state = request.query_params.get("status", "").strip()
    source_task = None
    raw_source_task_id = request.query_params.get("source_task_id", "")
    source_task_id = _positive_int(raw_source_task_id)
    if source_task_id is not None:
        source_task = db.get(Task, source_task_id)
        if source_task is not None and (
            source_task.status != TaskStatus.approved or not tasks.approval_matches(db, source_task)
        ):
            source_task = None
    registry = request.query_params.get("registry", "persons")
    registry = "organizations" if registry == "organizations" else "persons"
    statement = select(DebtorCardDraft).options(selectinload(DebtorCardDraft.source_task).load_only(
        Task.id, Task.browser_decision, Task.record_url, Task.dry_run, Task.preview_mode,
        Task.scenario, Task.status, Task.approved_by_id, Task.preview_destination, *tasks.RECORD_BINDING_FIELDS,
    ))
    if source_task is None:
        kinds = ("legal_entity", "sole_proprietor") if registry == "organizations" else ("person",)
        statement = statement.where(DebtorCardDraft.entity_kind.in_(kinds))
    saved_source = DebtorCardDraft.source_task.has(tasks.saved_record_clause())
    uncertain_source = DebtorCardDraft.source_task.has(
        Task.browser_decision.in_(("save_unknown", "save_started", "save_requested", "preparing", "preview_failed", "saved", "existing_found"))
    )
    if training.active():
        saved_source = DebtorCardDraft.id.in_(training_registry.saved_cards())
        uncertain_source = saved_source
    if registry == "persons" and state == "draft":
        statement = statement.where(DebtorCardDraft.preparation_state != "prepared", ~uncertain_source)
    elif state in {"draft", "prepared", "reviewed"}:
        statement = statement.where(DebtorCardDraft.preparation_state == state)
    if state == "created":
        statement = statement.where(saved_source)
    if source_task is not None:
        statement = statement.where(DebtorCardDraft.preparation_state == "reviewed")
    elif registry == "persons" and state not in {"draft", "reviewed", "created"}:
        statement = statement.where(~(
            (DebtorCardDraft.preparation_state == "prepared")
            & DebtorCardDraft.source_task.has(Task.status == TaskStatus.rejected)
        ))
    if query:
        pattern = _literal_contains_pattern(query)
        statement = statement.where(or_(
            *_debtor_identity_search_predicates(pattern),
            DebtorCardDraft.values["case_number"]["value"].astext.ilike(pattern, escape="\\"),
            DebtorCardDraft.values["address"]["value"].astext.ilike(pattern, escape="\\"),
        ))
    filters = {"q": query, "status": state, "registry": registry}
    if source_task is not None:
        filters["source_task_id"] = str(source_task.id)
    filters = {key: value for key, value in filters.items() if value}
    if source_task is None and state in ("", "prepared"):
        result = _registry_page(request, db, statement, filters, registry, query)
    else:
        result = _worklist_page(request, db, statement, DebtorCardDraft, "/debtors", filters)
    cards, total, page, pages, previous_url, next_url = result
    return templates.TemplateResponse(
        request,
        "debtors.html",
        {"user": user, "cards": cards, "query": query, "selected_state": state, "source_task": source_task,
         "test_records": training_registry.links(db, "card", [card.id for card in cards if card.id <= MAX_DATABASE_ID]),
         "card_progress_by_id": {card.id: assignments.debtor_card_progress(card, getattr(card, "source_task", None)) for card in cards},
         "entity_kinds": assignments.ENTITY_KINDS, "registry": registry,
         "upload_idempotency_key": secrets.token_hex(24),
         "upload_max_files": settings.upload_max_files,
         "upload_max_batch_files": settings.upload_max_batch_files,
         "upload_max_file_bytes": settings.upload_max_file_bytes,
         "upload_max_batch_bytes": settings.upload_max_batch_bytes,
         "notice": "Карточка сохранена" if request.query_params.get("created") else "",
         "total": total, "page": page, "pages": pages,
         "previous_url": previous_url, "next_url": next_url},
    )


def _sro_lookup_enabled():
    return not training.active() and person_submission.enabled()


class DebtorLookup(BaseModel, extra="forbid"):
    employee: int = Field(strict=True, ge=1)
    entity_kind: str = Field(max_length=32)
    inn: str = Field(pattern=r"^[0-9]{10}(?:[0-9]{2})?$")


@router.post("/debtors/lookup-sro", name="lookup_sro_debtor")
def lookup_sro_debtor(
    query: DebtorLookup,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    require_form_employee(query.employee, user.id)
    if not _sro_lookup_enabled():
        raise HTTPException(403, "В этом режиме поиск в СРОАрбитре отключён.")
    kind, inn = query.entity_kind, query.inn
    if (kind not in assignments.ENTITY_CARD_FIELDS or len(inn) != (10 if kind == "legal_entity" else 12)
            or len(set(inn)) < 2 or not valid_inn(inn)):
        raise HTTPException(422, "Проверьте тип должника и контрольные цифры ИНН.")
    local = select(DebtorCardDraft.id).where(
        DebtorCardDraft.entity_kind == kind, DebtorCardDraft.inn == inn,
    )
    existing = db.scalar(local)
    if existing is None:
        with routes_assignment_documents._exclusive_sro(db, user) as (_, _, state, current):
            try:
                with routes_assignment_documents.AssignmentBindingClient(state) as client:
                    result = client.lookup_debtor(inn, kind)
            except SroError as exc:
                raise HTTPException(409, str(exc)) from None
            except BrowserError:
                raise HTTPException(502, "СРОАрбитр не ответил. Повторите поиск позже.") from None
            current()
            existing = db.scalar(local)
    if existing is not None:
        result = {"existing": f"/debtors/{existing}"}
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/debtors/new", name="new_debtor_card_page")
def new_debtor_card_page(request: Request, user: User = Depends(current_user)):
    entity_kind = request.query_params.get("entity_kind", "person")
    if entity_kind not in assignments.ENTITY_CARD_FIELDS:
        entity_kind = "person"
    return templates.TemplateResponse(request, "debtor_card_new.html", {
        "sro_lookup_enabled": _sro_lookup_enabled(),
        "user": user, "fields_by_kind": assignments.ENTITY_CARD_FIELDS,
        "entity_kinds": assignments.ENTITY_KINDS, "entity_kind": entity_kind,
        "values": {}, "error": "", "has_pending_values": False,
        "request_key": secrets.token_hex(32),
    })


def _create_local_once(request, db, actor_id, key, *, debtor_id=None, manual=None):
    """Only standalone internal creates have a receipt and no registry effects."""
    for attempt in range(2):
        try:
            if debtor_id is None:
                result = assignments.create_manual_debtor_card_once(db, actor_id, *manual, key)
            else:
                result = assignments.create_assignment_draft_once(db, debtor_id, actor_id, key)
            db.commit()
            return result
        except DBAPIError as exc:
            aborted = getattr(exc.orig, "sqlstate", None) in {"40001", "40P01"}
            if (attempt or training.active() or isinstance(exc, IntegrityError)
                    or not (aborted or exc.connection_invalidated)
                    or not re.fullmatch(r"[0-9a-f]{64}", key)):
                raise
            db.rollback()
            if current_user(request, db).id != actor_id:
                raise HTTPException(409, "Сотрудник изменился. Откройте список заново.") from None
            if not aborted:
                model = DebtorCardCreateRequest if debtor_id is None else AssignmentCreateRequest
                receipt = db.get(model, sha256(bytes.fromhex(key)).hexdigest())
                if receipt is not None:
                    # Reuse the service's payload and ownership checks. A
                    # committed receipt is immutable and returns the same ID.
                    if receipt.user_id != actor_id or (debtor_id is not None and receipt.debtor_card_id != debtor_id):
                        raise HTTPException(409, "Проверьте результат предыдущего действия.") from None
            # A competing commit still serializes on the original unique key.


@router.post("/debtors/new", name="create_manual_debtor_card")
async def create_manual_debtor_card(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    action = str(form.get("action", "cancel"))
    if action == "cancel":
        return RedirectResponse("/debtors?registry=" + ("persons" if form.get("entity_kind", "person") == "person" else "organizations"), status_code=303)
    if action not in {"draft", "confirm"}:
        raise HTTPException(status_code=422, detail="Неизвестное действие")
    entity_kind = str(form.get("entity_kind", "person"))
    field_names = assignments.ENTITY_CARD_FIELDS.get(entity_kind)
    if field_names is None:
        raise HTTPException(status_code=422, detail="Неизвестный тип должника")
    values = {name: str(form.get(name, "") or "") for name in field_names}
    has_pending_values = any(value.strip() for value in values.values())
    try:
        card = _create_local_once(request, db, user.id, str(form.get("request_key", "")),
                                  manual=(entity_kind, values, action == "confirm"))
    except assignments.DebtorCardRequestConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except assignments.DuplicateDraft:
        db.rollback()
        return templates.TemplateResponse(request, "debtor_card_new.html", {
            "sro_lookup_enabled": _sro_lookup_enabled(),
            "user": user, "fields_by_kind": assignments.ENTITY_CARD_FIELDS,
            "entity_kinds": assignments.ENTITY_KINDS, "entity_kind": entity_kind, "values": values,
            "has_pending_values": has_pending_values,
            "error": "Карточка с таким ИНН уже существует. Проверьте возможный дубль.",
            "request_key": secrets.token_hex(32),
        }, status_code=409)
    except assignments.DraftNotReady as exc:
        db.rollback()
        return templates.TemplateResponse(request, "debtor_card_new.html", {
            "sro_lookup_enabled": _sro_lookup_enabled(),
            "user": user, "fields_by_kind": assignments.ENTITY_CARD_FIELDS,
            "entity_kinds": assignments.ENTITY_KINDS, "entity_kind": entity_kind, "values": values,
            "error": str(exc), "has_pending_values": has_pending_values,
            "request_key": secrets.token_hex(32),
        }, status_code=422)
    except IntegrityError as exc:
        db.rollback()
        return templates.TemplateResponse(request, "debtor_card_new.html", {
            "sro_lookup_enabled": _sro_lookup_enabled(),
            "user": user, "fields_by_kind": assignments.ENTITY_CARD_FIELDS,
            "entity_kinds": assignments.ENTITY_KINDS, "entity_kind": entity_kind, "values": values,
            "has_pending_values": has_pending_values,
            "error": "Карточка с таким ИНН уже существует. Проверьте возможный дубль.",
            "request_key": secrets.token_hex(32),
        }, status_code=409)
    return RedirectResponse(f"/debtors/{card.id}?saved=1", status_code=303)


@router.post("/tasks/{task_id}/internal-debtor-card", name="create_internal_debtor_card")
def create_internal_debtor_card(
    request: Request,
    task_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    try:
        card = assignments.create_debtor_card_from_task(db, task_id, user.id)
        db.commit()
    except assignments.DuplicateDraft:
        db.rollback()
        return RedirectResponse(f"/tasks/{task_id}?internal_card=duplicate", status_code=303)
    except assignments.DraftConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except assignments.DraftNotReady as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Такая карточка уже создана другим сотрудником") from exc
    return RedirectResponse(f"/debtors/{card.id}?created=1", status_code=303)


@router.get("/debtors/{debtor_id}", name="debtor_card_page")
def debtor_card_page(
    request: Request,
    debtor_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    return _render_debtor_card_page(
        request, debtor_id, user, db,
        error=request.query_params.get("error", ""),
        notice=request.query_params.get("saved", ""),
    )


CARD_REVISION_LABELS = {
    "last_name": "Фамилия",
    "first_name": "Имя",
    "middle_name": "Отчество",
    "inn": "ИНН",
    "address": "Адрес",
    "address_kind": "Тип адреса",
    "case_number": "Номер дела",
    "court": "Суд",
    "doc_date": "Дата документа",
    "doc_type": "Тип документа",
    "legal_name": "Полное наименование",
    "short_name": "Сокращённое наименование",
    "legal_form": "Организационная форма",
    "debtor_name": "ФИО предпринимателя",
    "ogrn": "ОГРН",
    "ogrnip": "ОГРНИП",
    "kpp": "КПП",
}


def _revision_field_value(snapshot: dict, field_name: str) -> str:
    values = snapshot.get("values")
    if not isinstance(values, dict):
        return ""
    entry = values.get(field_name)
    if not isinstance(entry, dict):
        return ""
    value = entry.get("value")
    return str(value) if isinstance(value, (str, int, float)) else ""


def _assignment_revision_field_value(snapshot: dict, field_name: str) -> str:
    values = snapshot.get("values")
    if not isinstance(values, dict):
        return ""
    value = values.get(field_name)
    return value if isinstance(value, str) else ""


@router.get(
    "/debtors/{debtor_id}/revisions/{revision}",
    name="debtor_card_revision_page",
)
def debtor_card_revision_page(
    request: Request,
    debtor_id: DatabaseId,
    revision: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    card = db.get(DebtorCardDraft, debtor_id)
    if card is None:
        raise HTTPException(status_code=404, detail="Внутренняя карточка не найдена")
    selected = db.scalar(select(DebtorCardDraftRevision).where(
        DebtorCardDraftRevision.debtor_card_id == debtor_id,
        DebtorCardDraftRevision.revision == revision,
    ))
    if selected is None:
        raise HTTPException(status_code=404, detail="Версия карточки не найдена")
    actor = db.get(User, selected.changed_by_id)
    previous = db.scalar(
        select(DebtorCardDraftRevision)
        .where(
            DebtorCardDraftRevision.debtor_card_id == debtor_id,
            DebtorCardDraftRevision.revision < revision,
        )
        .order_by(DebtorCardDraftRevision.revision.desc())
        .limit(1)
    )
    snapshot = selected.snapshot if isinstance(selected.snapshot, dict) else {}
    previous_snapshot = (
        previous.snapshot if previous is not None and isinstance(previous.snapshot, dict) else {}
    )
    entity_kind = snapshot.get("entity_kind")
    if not isinstance(entity_kind, str) or entity_kind not in assignments.ENTITY_CARD_FIELDS:
        entity_kind = getattr(card, "entity_kind", "person")
    field_names = tuple(
        name for name in assignments.ENTITY_CARD_FIELDS.get(entity_kind, ())
        if name in CARD_REVISION_LABELS
    )
    initial = previous is None
    migration_baseline = snapshot.get("origin") == "migration_baseline"
    changes = []
    for name in field_names:
        current_value = _revision_field_value(snapshot, name)
        previous_value = _revision_field_value(previous_snapshot, name)
        if initial or current_value != previous_value:
            changes.append((CARD_REVISION_LABELS.get(name, name), previous_value, current_value))
    response = templates.TemplateResponse(request, "debtor_card_revision.html", {
        "user": user,
        "card": card,
        "snapshot_display_name": snapshot.get("display_name") or card.display_name,
        "revision": selected,
        "actor": actor,
        "actor_name": (actor.full_name or actor.login) if actor is not None else "Сотрудник не найден",
        "previous_revision": previous,
        "initial": initial,
        "migration_baseline": migration_baseline,
        "changes": changes,
        "preparation_state": snapshot.get("preparation_state", ""),
        "entity_kind_label": assignments.ENTITY_KINDS.get(entity_kind, "Неизвестный тип"),
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.get(
    "/assignments/{assignment_id}/revisions/{revision}",
    name="assignment_revision_page",
)
def assignment_revision_page(
    request: Request,
    assignment_id: DatabaseId,
    revision: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    draft = db.get(AssignmentDraft, assignment_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="Черновик назначения не найден")
    selected = db.scalar(select(AssignmentDraftRevision).where(
        AssignmentDraftRevision.assignment_draft_id == assignment_id,
        AssignmentDraftRevision.revision == revision,
    ))
    if selected is None:
        raise HTTPException(status_code=404, detail="Версия назначения не найдена")
    actor = db.get(User, selected.changed_by_id)
    previous = db.scalar(
        select(AssignmentDraftRevision)
        .where(
            AssignmentDraftRevision.assignment_draft_id == assignment_id,
            AssignmentDraftRevision.revision < revision,
        )
        .order_by(AssignmentDraftRevision.revision.desc())
        .limit(1)
    )
    snapshot = selected.snapshot if isinstance(selected.snapshot, dict) else {}
    previous_snapshot = (
        previous.snapshot if previous is not None and isinstance(previous.snapshot, dict) else {}
    )
    initial = previous is None
    changes = []
    previous_case_number = previous_snapshot.get("case_number", "")
    current_case_number = snapshot.get("case_number", "")
    if not isinstance(previous_case_number, str):
        previous_case_number = ""
    if not isinstance(current_case_number, str):
        current_case_number = ""
    if initial or previous_case_number != current_case_number:
        changes.append(("Номер дела", previous_case_number, current_case_number))
    status_labels = assignments.ASSIGNMENT_STATUSES
    previous_status = previous.status if previous is not None else ""
    if initial or previous_status != selected.status:
        changes.append((
            "Состояние внутренней работы",
            status_labels.get(previous_status, previous_status),
            status_labels.get(selected.status, selected.status),
        ))
    for name, label in assignments.ASSIGNMENT_FIELDS:
        current_value = _assignment_revision_field_value(snapshot, name)
        previous_value = _assignment_revision_field_value(previous_snapshot, name)
        if initial or current_value != previous_value:
            changes.append((label, previous_value, current_value))
    response = templates.TemplateResponse(request, "assignment_revision.html", {
        "user": user,
        "draft": draft,
        "revision": selected,
        "actor_name": (actor.full_name or actor.login) if actor is not None else "Сотрудник не найден",
        "previous_revision": previous,
        "initial": initial,
        "changes": changes,
        "statuses": assignments.ASSIGNMENT_STATUSES,
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _render_debtor_card_page(
    request: Request,
    debtor_id: DatabaseId,
    user: User,
    db: Session,
    *,
    error: str = "",
    notice: str = "",
    conflict_values: dict[str, str] | None = None,
    form_values: dict[str, str] | None = None,
    validation_message: str = "",
    person_card_query: str = "",
):
    card = db.get(DebtorCardDraft, debtor_id)
    if card is None:
        raise HTTPException(status_code=404, detail="Внутренняя карточка не найдена")
    card_entity_kind = getattr(card, "entity_kind", "person")
    related_person_card = None
    person_card_choices = []
    person_card_query = person_card_query.strip()[:120]
    if card_entity_kind == "sole_proprietor":
        relation_value = str((card.values.get("related_person_card_id") or {}).get("value") or "")
        related_person_id = _positive_int(relation_value)
        if related_person_id:
            related_person_card = db.get(DebtorCardDraft, related_person_id)
        choices = select(DebtorCardDraft).where(
            DebtorCardDraft.entity_kind == "person",
            DebtorCardDraft.preparation_state == "reviewed",
        )
        if person_card_query:
            pattern = _literal_contains_pattern(person_card_query)
            choices = choices.where(or_(
                DebtorCardDraft.display_name.ilike(pattern, escape="\\"),
                DebtorCardDraft.inn.ilike(pattern, escape="\\"),
            ))
        person_card_choices = db.scalars(
            choices.order_by(DebtorCardDraft.display_name, DebtorCardDraft.id).limit(50)
        ).all()
    (
        assignments_for_card,
        assignment_total,
        assignment_page,
        assignment_pages,
        assignment_previous_url,
        assignment_next_url,
    ) = _worklist_page(
        request,
        db,
        select(AssignmentDraft).where(AssignmentDraft.debtor_card_id == card.id),
        AssignmentDraft,
        f"/debtors/{debtor_id}",
        {},
    )
    (
        revisions,
        revision_total,
        revision_page,
        revision_pages,
        revision_previous_url,
        revision_next_url,
    ) = _card_revision_page(request, db, card.id)
    source_task = db.get(Task, card.source_task_id) if card.source_task_id is not None else None
    source_task_approved = bool(
        source_task is not None and source_task.status == TaskStatus.approved
        and tasks.approval_matches(db, source_task)
    )
    card_progress = assignments.debtor_card_progress(card, source_task)
    direct_sro_review = (
        source_task_approved and (
            (card_entity_kind == "person" and (training.active() or person_submission.available(source_task, user)))
            or (card_entity_kind == "legal_entity" and source_task.scenario == "entity_review"
                and not training.active() and person_submission.available(source_task, user))
        )
    )
    source_card = (fields.card_of(source_task) if card_entity_kind == "person" and source_task_approved
                   and source_task.scenario == "person_card" else None)
    address_note = ""
    if direct_sro_review and source_card and form_values is None:
        address = (card.values.get("address") or {}).get("value") or ""
        kind = (card.values.get("address_kind") or {}).get("value") or source_card.address_kind.value
        address_note = fields.person_address_note(source_task, address, kind, internal=True)
    sro_source_matches_card = False
    if source_card is not None and card.preparation_state == "reviewed":
        source_values = {
            name: str(getattr(source_card, name).value or "").strip()
            for name in ("last_name", "first_name", "middle_name", "inn", "case_number")
        }
        card_values = {
            name: str((card.values.get(name) or {}).get("value") or "").strip()
            for name in source_values
        }
        sro_source_matches_card = source_values == card_values
    source_assignment = (
        db.scalar(select(AssignmentDraft).where(AssignmentDraft.source_task_id == card.source_task_id))
        if card.source_task_id is not None else None
    )
    conflict_rows = []
    if conflict_values is not None:
        labels = {
            "last_name": "Фамилия", "first_name": "Имя", "middle_name": "Отчество",
            "inn": "ИНН", "address": "Адрес",
            "case_number": "Номер дела", "court": "Суд", "doc_date": "Дата документа",
            "doc_type": "Тип документа", "legal_name": "Полное наименование",
            "short_name": "Сокращённое наименование", "ogrn": "ОГРН",
            "ogrnip": "ОГРНИП", "kpp": "КПП",
            "legal_form": "Организационная форма", "debtor_name": "ФИО предпринимателя",
            "address_kind": "Тип адреса",
        }
        for name in assignments.ENTITY_CARD_FIELDS.get(card_entity_kind, ()):
            current = str((card.values.get(name, {}) or {}).get("value") or "")
            submitted = str(conflict_values.get(name, "") or "")
            if current != submitted:
                conflict_rows.append((name, labels.get(name, name), current, submitted))
    return templates.TemplateResponse(
        request,
        "debtor_card.html",
        {
            "user": user,
            "card": card,
            "test_record": training_registry.links(db, "card", [card.id]).get(card.id),
            "related_person_card": related_person_card,
            "person_card_choices": person_card_choices,
            "person_card_query": person_card_query,
            "assignments": assignments_for_card,
            "assignment_total": assignment_total,
            "assignment_page": assignment_page,
            "assignment_pages": assignment_pages,
            "assignment_status_labels": assignments.ASSIGNMENT_STATUSES,
            "assignment_previous_url": assignment_previous_url,
            "assignment_next_url": assignment_next_url,
            "revision_total": revision_total,
            "revision_page": revision_page,
            "revision_pages": revision_pages,
            "revision_previous_url": revision_previous_url,
            "revision_next_url": revision_next_url,
            "source_task": source_task,
            "source_document_available": bool(source_task is not None and source_task.document is not None),
            "source_document_preview_kind": (
                Path(str(source_task.document.stored_path)).suffix.lower()
                if source_task is not None and source_task.document is not None else ""
            ),
            "source_task_approved": source_task_approved,
            "firm_submission": card_entity_kind == "legal_entity" and assignments.submitted_firm_source(source_task),
            "firm_lookup": (card_entity_kind == "legal_entity" and assignments.submitted_firm_source(source_task)
                            and card_progress["state"] == "reconcile" and not source_assignment
                            and tasks.needs_firm_lookup(source_task)),
            "direct_sro_review": direct_sro_review,
            "address_note": address_note,
            "source_review_token": tasks.review_token(source_task) if source_task is not None else "",
            "card_progress": card_progress,
            "sro_source_matches_card": sro_source_matches_card,
            "source_assignment": source_assignment,
            "revisions": revisions,
            "fields": assignments.ENTITY_CARD_FIELDS.get(card_entity_kind, ()),
            "entity_fields": assignments.ENTITY_CARD_FIELDS.get(card_entity_kind, ()),
            "entity_kind_label": assignments.ENTITY_KINDS.get(card_entity_kind, "Неизвестный тип"),
            "error": error,
            "notice": notice,
            "conflict_values": conflict_values,
            "conflict_rows": conflict_rows,
            "form_values": form_values or {},
            "form_initially_dirty": form_values is not None or bool(conflict_rows),
            "validation_message": validation_message,
            "assignment_request_key": secrets.token_hex(32),
            "sro_existing_card_test_mode": settings.sro_existing_card_test_mode,
            "recognition_only": settings.sro_recognition_only,
            "local_person_window": not training.active() and getattr(settings, "sro_local_person_window", False) and not settings.sro_recognition_only and not settings.sro_existing_card_test_mode,
            "manual_sro_preview_enabled": bool(
                settings.sro_manual_preview_enabled
                and card_entity_kind == "person"
                and card.preparation_state == "reviewed"
                and source_task_approved
                and source_task.preview_mode == "live_session"
            ),
        },
    )


@router.post("/debtors/{debtor_id}", name="save_debtor_card")
async def save_debtor_card(
    request: Request,
    debtor_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    try:
        version = int(str(form.get("version", "")))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Обновите страницу и повторите сохранение") from exc
    card = db.get(DebtorCardDraft, debtor_id)
    field_names = assignments.ENTITY_CARD_FIELDS.get(card.entity_kind, ()) if card is not None else ()
    values = {name: str(form.get(name, "") or "") for name in field_names}
    if card and card.entity_kind == "person" and form.get("sro_address_kind"):
        if form["sro_address_kind"] != "registration":
            raise HTTPException(409, "Обновите карточку. Для физлица нужен только адрес регистрации.")
        values["address_kind"] = "registration" if values.get("address", "").strip() else ""
    action = str(form.get("action", "confirm"))
    if (action == "test_save" and not training.active()) or (training.active() and action in {"sro_save", "sro_review", "preview"}):
        raise HTTPException(409, "Режим изменился. Откройте карточку заново.")
    if action not in {"draft", "confirm", "close", "assignment", "preview", "sro_review", "sro_save", "test_save"}:
        raise HTTPException(status_code=422, detail="Неизвестное действие")
    try:
        if action in {"close", "assignment", "preview", "sro_review", "sro_save"}:
            if card is None or not (card.entity_kind == "person" or (
                    card.entity_kind == "legal_entity" and action == "sro_save")):
                raise assignments.DraftNotReady("Действие недоступно для этой карточки")
            return _perform_source_card_action(request, db, user, card, version, values, action, form)
        if action == "test_save":
            source = db.get(Task, card.source_task_id) if card and card.source_task_id else None
            if source:
                tasks.lock_task_for_update(db, source)
            updated = assignments.update_debtor_card(db, debtor_id, user.id, version, values, confirm=True)
            if source and source.status == TaskStatus.approved:
                assignments.sync_card_to_approved_task(db, updated, source, user.id, request_id_from_scope(request.scope))
            record_id = training_registry.save_card(db, user, updated, source)
            db.commit()
            return RedirectResponse(f"/test-registry/{record_id}", status_code=303)
        assignments.update_debtor_card(db, debtor_id, user.id, version, values, confirm=action == "confirm")
        db.commit()
    except assignments.DuplicateDraft:
        db.rollback()
        response = _render_debtor_card_page(
            request, debtor_id, user, db, error="duplicate", form_values=values,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except assignments.DraftConflict as exc:
        db.rollback()
        response = _render_debtor_card_page(
            request, debtor_id, user, db, error="conflict", conflict_values=values,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except assignments.DraftNotReady as exc:
        db.rollback()
        response = _render_debtor_card_page(
            request, debtor_id, user, db, error="invalid",
            form_values={**values, "version": str(version)},
            validation_message=str(exc),
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except IntegrityError:
        db.rollback()
        response = _render_debtor_card_page(
            request, debtor_id, user, db, error="duplicate", form_values=values,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    return RedirectResponse(f"/debtors/{debtor_id}?saved=1", status_code=303)


def _perform_source_card_action(request, db, user, card, version, values, action, form):
    """Save once as part of the selected office action; never repeat an external attempt."""
    direct = action == "sro_save"
    if direct:
        action = "sro_review"
    keep_reviewed = card.preparation_state == "reviewed" and bool(
        values.get("last_name", "").strip() and values.get("first_name", "").strip()
    )
    if action == "close":
        assignments.update_debtor_card(db, card.id, user.id, version, values, confirm=keep_reviewed)
        db.commit()
        return RedirectResponse("/debtors?registry=persons", status_code=303)

    # All source-aware writes use the established task -> receipt -> card order.
    source_task = db.get(Task, card.source_task_id) if card.source_task_id else None
    if source_task is not None:
        tasks.lock_task_for_update(db, source_task)
    approved_source = bool(source_task is not None and source_task.status == TaskStatus.approved
                           and tasks.approval_matches(db, source_task))
    if action == "assignment":
        # A verified SRO save keeps its dedicated handoff. Never sync that record as an editable approval.
        local_kad = assignments.is_kad_person_source(source_task) and not tasks.saved_sro_record_url(source_task)
        linked_task = source_task if (
            approved_source or local_kad or assignments.submitted_person_source(source_task)
        ) else None
        if linked_task is not None and db.scalar(
            select(AssignmentDraft).where(AssignmentDraft.source_task_id == linked_task.id)
        ) is not None:
            linked_task = None  # Preserve the existing separate-additional-assignment behavior.
        draft = assignments.create_assignment_draft_once(
            db, card.id, user.id, str(form.get("request_key", "")),
            expected_version=version, values=values, source_task=linked_task,
            source_review_token=str(form.get("source_review_token", "")),
            request_id=request_id_from_scope(request.scope),
        )
        db.commit()
        return RedirectResponse(f"/assignments/{draft.id}", status_code=303)

    expected_scenario = "entity_review" if card.entity_kind == "legal_entity" else "person_card"
    if source_task is None or source_task.scenario != expected_scenario:
        raise assignments.DraftNotReady("Для заполнения СРО требуется исходное судебное задание должника")
    if action == "sro_review" and not (approved_source and person_submission.available(source_task, user)):
        raise assignments.DraftConflict("Задание изменилось. Откройте актуальную карточку")
    if not approved_source:
        assignments.update_debtor_card(db, card.id, user.id, version, values, confirm=keep_reviewed)
        db.commit()
        target = assignments.debtor_card_progress(card, source_task)["record_url"] or f"/tasks/{source_task.id}#sro-preview"
        return RedirectResponse(target, status_code=303)
    try:
        tasks.assert_review_token(db, source_task, str(form.get("source_review_token", "")))
    except ValueError as exc:
        raise assignments.DraftConflict("Исходное задание изменилось. Проверьте актуальные данные") from exc
    updated = assignments.update_debtor_card(db, card.id, user.id, version, values, confirm=True)
    assignments.sync_card_to_approved_task(db, updated, source_task, user.id, request_id_from_scope(request.scope))
    if action == "sro_review":
        from .routes_tasks import _deliver_submission
        try:
            nonce = person_submission.admit(
                db, source_task, user, "direct" if direct else "manual", tasks.review_token(source_task),
                prepare_address=form.get("prepare_address") == "true",
            )
        except (assignments.DraftConflict, assignments.DraftNotReady):
            raise
        except ValueError as exc:
            raise assignments.DraftNotReady(str(exc)) from exc
        bound_id = (source_task.preview_destination.get("debtor_card_id") if card.entity_kind == "legal_entity"
                    else tasks.person_window_debtor_id(source_task))
        if bound_id != updated.id:
            raise assignments.DraftConflict("Изменилась привязка карточки")
        db.commit()
        return _deliver_submission(source_task.id, user.id, nonce)
    if person_submission.enabled():
        db.commit()
        return RedirectResponse(f"/tasks/{source_task.id}#sro-submission", status_code=303)
    # Reuse admission, transaction commit, queue uncertainty and screenshot handoff.
    from .routes_tasks import task_prepare_sro_form
    return task_prepare_sro_form(request, source_task.id, user, db)


@router.post("/debtors/{debtor_id}/related-person", name="set_sole_proprietor_person_link")
async def set_sole_proprietor_person_link(
    request: Request,
    debtor_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    try:
        version = int(str(form.get("version", "")))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Обновите страницу и повторите выбор") from exc
    raw_person_id = str(form.get("person_card_id", "")).strip()
    person_card_id = None
    if raw_person_id:
        person_card_id = _positive_int(raw_person_id)
        if person_card_id is None:
            raise HTTPException(status_code=422, detail="Выберите карточку из списка")
    try:
        assignments.set_sole_proprietor_person_link(
            db, debtor_id, user.id, version, person_card_id,
        )
        db.commit()
    except assignments.DraftConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except assignments.DraftNotReady as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RedirectResponse(f"/debtors/{debtor_id}?saved=1", status_code=303)


@router.post("/debtors/{debtor_id}/related-person/search", name="search_sole_proprietor_person_cards")
async def search_sole_proprietor_person_cards(
    request: Request,
    debtor_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    form = await request.form()
    response = _render_debtor_card_page(
        request, debtor_id, user, db,
        person_card_query=str(form.get("person_q", "") or ""),
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("/debtors/{debtor_id}/assignments", name="create_assignment_draft")
async def create_assignment_draft(
    request: Request,
    debtor_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    try:
        draft = _create_local_once(request, db, user.id, str(form.get("request_key", "")), debtor_id=debtor_id)
    except assignments.AssignmentRequestConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except assignments.DraftNotReady as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return RedirectResponse(f"/assignments/{draft.id}", status_code=303)


@router.post("/tasks/{task_id}/debtors/{debtor_id}/assignments", name="link_assignment_to_debtor")
async def link_assignment_to_debtor(
    request: Request,
    task_id: DatabaseId,
    debtor_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    """Create an assignment from an employee-confirmed task and chosen debtor card."""
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Задание не найдено")
    form = await request.form(max_files=0, max_fields=3)
    require_form_employee(form.get("employee"), user.id)
    if "kad_blank_token" in form:
        try:
            draft = assignments.assignment_after_blank(db, task, debtor_id, user.id, str(form["kad_blank_token"]))
            db.commit()
        except (assignments.DraftConflict, assignments.DraftNotReady, IntegrityError):
            db.rollback()
            return RedirectResponse(f"/tasks/{task_id}?assignment_review=refresh", status_code=303)
        return RedirectResponse(f"/assignments/{draft.id}", status_code=303)
    appointment_review = task.status == TaskStatus.needs_review and bool(assignments.appointment_source_fields(task))
    if not appointment_review and (task.status != TaskStatus.approved or not tasks.approval_matches(db, task)):
        raise HTTPException(status_code=409, detail="Сначала проверьте и подтвердите исходное задание")
    recognized = task.recognized or {}
    case_field = recognized.get("case_number") or {}
    court_field = recognized.get("court") or {}
    reviewed_values = task.values or {}
    if "case_number" in reviewed_values:
        source_case = str(reviewed_values.get("case_number") or "").strip()
    else:
        source_case = str(case_field.get("value") or "").strip()
        if case_field.get("warning") or not _confidence_at_least(case_field, 0.7):
            source_case = ""
    source_court = str((task.values or {}).get("court") or "").strip()
    if not source_court and court_field.get("value") and not court_field.get("warning"):
        if _confidence_at_least(court_field, 0.7):
            source_court = str(court_field["value"]).strip()
    try:
        reuse_reviewed_debtor = form.get("reuse_reviewed_debtor") == "1"
        source_options = {}
        if appointment_review or reuse_reviewed_debtor:
            source_options["source_review_token"] = str(form.get("source_review_token", ""))
        if reuse_reviewed_debtor:
            source_options.update(initial_status="awaiting_information", office_handoff=True)
        draft = assignments.create_assignment_draft(
            db, debtor_id, user.id, source_task_id=task.id,
            source_case_number=source_case, source_court=source_court,
            **source_options,
        )
        db.commit()
    except assignments.DraftConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except assignments.DraftNotReady as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Исходное задание уже связано с другим назначением") from exc
    created_query = "?created=1" if draft.source_task_id == task_id else ""
    return RedirectResponse(f"/assignments/{draft.id}{created_query}", status_code=303)


_ASSIGNMENT_STAGES = {
    "draft": "Черновик", "awaiting_information": "Требует заполнения",
    "ready_for_review": "Готово к сохранению",
}
_PROGRESS_LABELS = {
    **_ASSIGNMENT_STAGES,
    "error": "Проверьте данные",
    "saved": "Сохранено в СРО", "existing": "Уже есть в СРО",
    "prepared": "Бланк создан, сохранение не отправлено", "reconcile": "Требует сверки",
}


def _assignment_progress(draft, receipt, *, error="", registry_error="", registry_incomplete=""):
    state = draft.status
    if error:
        state = "error"
    elif receipt:
        state = receipt["state"]
    elif registry_error:
        state = "reconcile"
    elif registry_incomplete or (state == "ready_for_review" and (
        not draft.debtor_card_id or assignments.missing_office_completion_fields(
            draft.case_number, draft.values, draft.values.get("workflow_mode")
        )
    )):
        state = "awaiting_information"
    tone = {
        "error": "failed", "prepared": "failed", "reconcile": "needs_review",
        "awaiting_information": "needs_review", "saved": "done", "existing": "done",
    }.get(state, "")
    return {"label": _PROGRESS_LABELS[state], "tone": tone}


def _assignment_receipts(db, drafts, user_id):
    if not drafts or training.active() or settings.sro_recognition_only or settings.sro_existing_card_test_mode:
        return {}
    return assignment_submission.assignment_receipts(db, drafts, user_id=user_id)


@router.get("/assignments", name="assignments_page")
def assignments_page(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    status = request.query_params.get("status", "").strip()
    query = request.query_params.get("q", "").strip()
    exact_outgoing = request.query_params.get("exact_outgoing") == "1"
    if exact_outgoing and len(query) > assignments.MAX_FIELD_CHARACTERS:
        raise HTTPException(422, "Введите исходящий номер целиком в пределах допустимой длины.")
    query = query[:assignments.MAX_FIELD_CHARACTERS]
    statement = select(AssignmentDraft).options(
        joinedload(AssignmentDraft.debtor_card),
        joinedload(AssignmentDraft.updated_by),
    )
    if status in assignments.ASSIGNMENT_STATUSES:
        statement = statement.where(AssignmentDraft.status == status)
    if query and exact_outgoing:
        outgoing_number = AssignmentDraft.values["outgoing_number"].astext
        statement = statement.where(func.lower(func.btrim(outgoing_number)) == func.lower(query))
    elif query:
        pattern = _literal_contains_pattern(query)
        statement = statement.outerjoin(AssignmentDraft.debtor_card).where(
            or_(AssignmentDraft.case_number.ilike(pattern, escape="\\"),
                AssignmentDraft.values["outgoing_number"].astext.ilike(pattern, escape="\\"),
                AssignmentDraft.values["practitioner"].astext.ilike(pattern, escape="\\"),
                AssignmentDraft.values["applicant"].astext.ilike(pattern, escape="\\"),
                *_debtor_identity_search_predicates(pattern))
        )
    filters = {key: value for key, value in {"q": query, "status": status}.items() if value}
    if exact_outgoing:
        filters["exact_outgoing"] = "1"
    drafts, total, page, pages, previous_url, next_url = _worklist_page(
        request, db, statement, AssignmentDraft, "/assignments", filters,
    )
    source_batch_work_urls = _applicant_source_batch_work_urls(
        db, [draft.id for draft in drafts if draft.source_role == "applicant"]
    )
    saved_id = _positive_int(request.query_params.get("saved", ""))
    saved_assignment = db.get(AssignmentDraft, saved_id) if saved_id is not None else None
    receipts = _assignment_receipts(db, drafts, user.id)
    return templates.TemplateResponse(
        request,
        "assignments.html",
        {"user": user, "drafts": drafts, "statuses": _ASSIGNMENT_STAGES,
         "progress": {item.id: _assignment_progress(item, receipts.get(item.id)) for item in drafts},
         "selected_status": status, "query": query, "exact_outgoing": exact_outgoing,
         "search_max_length": assignments.MAX_FIELD_CHARACTERS, "total": total,
         "page": page, "pages": pages, "previous_url": previous_url, "next_url": next_url,
         "source_batch_work_urls": source_batch_work_urls, "saved_assignment": saved_assignment},
    )


@router.get("/assignments/new", name="new_assignment_page")
def new_assignment_page(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    source_task = None
    proposal = {}
    evidence = {}
    source_id_raw = request.query_params.get("task_id", "")
    if source_id_raw:
        source_id = _positive_int(source_id_raw)
        if source_id is None or source_id > MAX_DATABASE_ID:
            raise HTTPException(status_code=422, detail="Недопустимое исходное задание")
        source_task = db.get(Task, source_id)
        if source_task is None:
            raise HTTPException(status_code=404, detail="Исходное задание не найдено")
        proposal = assignments.appointment_source_fields(source_task)
        if source_task.status != TaskStatus.needs_review or not proposal:
            raise HTTPException(status_code=409, detail="Нужен текущий акт с номером дела и датой")
        evidence = source_task.recognized[assignments.APPOINTMENT_EVIDENCE_KEY]
    uncertain_debtor_name = evidence.get("fields", {}).get("debtor_name", {}).get("name_case_uncertain")
    debtor_name = proposal.get("debtor_name", "")
    suggested_query = debtor_name if len(debtor_name) <= 120 and not uncertain_debtor_name else ""
    query = request.query_params.get("q", suggested_query).strip()[:120]
    statement = select(DebtorCardDraft).where(DebtorCardDraft.preparation_state == "reviewed")
    if query:
        pattern = _literal_contains_pattern(query)
        statement = statement.where(or_(
            *_debtor_identity_search_predicates(pattern),
            DebtorCardDraft.values["case_number"]["value"].astext.ilike(pattern, escape="\\"),
        ))
    filters = {"q": query} if query else {}
    if source_task is not None:
        filters.update(task_id=str(source_task.id), q=query)
    cards, total, page, pages, previous_url, next_url = _worklist_page(
        request, db, statement, DebtorCardDraft, "/assignments/new", filters,
    )
    return templates.TemplateResponse(request, "assignment_new.html", {
        "sro_lookup_enabled": _sro_lookup_enabled(),
        "user": user, "cards": cards, "query": query,
        "source_task": source_task,
        "source_task_id": source_task.id if source_task is not None else None,
        "source_review_token": tasks.review_token(source_task) if source_task is not None else "",
        "appointment_source_values": proposal,
        "filing_actor_for_review": evidence.get("filing_actor_for_review", {}).get("value", ""),
        "uncertain_debtor_name": uncertain_debtor_name,
        "assignment_prefill_previews": {
            card.id: {
                name: assignments.assignment_prefill_preview((card.values or {}).get(name) or {})
                for name in ("case_number", "court")
            }
            for card in cards
        },
        "assignment_request_keys": {card.id: secrets.token_hex(32) for card in cards},
        "total": total, "page": page, "pages": pages,
        "previous_url": previous_url, "next_url": next_url,
    })


@router.post("/assignments/new", name="create_assignment_from_card")
async def create_assignment_from_card(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    debtor_id = _positive_int(str(form.get("debtor_id", "")))
    if debtor_id is None:
        raise HTTPException(status_code=422, detail="Выберите карточку должника")
    source_id_raw = str(form.get("source_task_id", "") or "")
    if source_id_raw:
        source_id = _positive_int(source_id_raw)
        if source_id is None or source_id > MAX_DATABASE_ID:
            raise HTTPException(status_code=422, detail="Недопустимое исходное задание")
        source_task = db.get(Task, source_id)
        if source_task is None:
            raise HTTPException(status_code=404, detail="Исходное задание не найдено")
        try:
            draft = assignments.create_assignment_draft(
                db, debtor_id, user.id, source_task_id=source_id,
                source_review_token=str(form.get("source_review_token", "")),
                require_appointment_source=True,
            )
            db.commit()
        except (assignments.DraftNotReady, assignments.DraftConflict) as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="Исходное задание уже связано с назначением") from exc
        return RedirectResponse(f"/assignments/{draft.id}?created=1", status_code=303)
    try:
        draft = _create_local_once(request, db, user.id, str(form.get("request_key", "")), debtor_id=debtor_id)
    except assignments.AssignmentRequestConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except assignments.DraftNotReady as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Не удалось создать назначение; обновите список карточек") from exc
    return RedirectResponse(f"/assignments/{draft.id}?created=1", status_code=303)


@router.get("/assignments/{assignment_id}", name="assignment_page")
def assignment_page(
    request: Request,
    assignment_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    return _render_assignment_page(
        request, assignment_id, user, db,
        error=request.query_params.get("error", ""),
        notice=request.query_params.get("saved", ""),
    )


@router.get(
    "/assignments/{assignment_id}/case-packages/{package_id}/documents",
    name="assignment_case_package_documents",
)
def assignment_case_package_documents(
    request: Request,
    assignment_id: DatabaseId,
    package_id: DatabaseId,
    task_id: int | None = Query(default=None, gt=0, le=MAX_DATABASE_ID),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    """Return current exact task membership for an explicitly included package."""
    page_value = _positive_int(request.query_params.get("page", "1")) or 1
    if page_value > 100_000:
        raise HTTPException(status_code=422, detail="Страница списка документов вне допустимых границ")
    result = case_packages.assignment_package_document_page(
        db,
        assignment_id=assignment_id,
        package_id=package_id,
        page=page_value,
        page_size=50,
    )
    if not result["package_exists"]:
        raise HTTPException(status_code=404, detail="Папка дела не найдена")
    if not result["assignment_active"]:
        raise HTTPException(
            status_code=409,
            detail="Назначение больше не включено в эту папку. Обновите карточку назначения.",
        )
    if task_id is not None and not any(item["task_id"] == task_id for item in result["rows"]):
        raise HTTPException(
            status_code=409,
            detail="Задание больше не состоит в выбранной папке или список изменился. Обновите список.",
        )
    documents = [
        {
            **item,
            "label": (
                f"Задание {item['task_id']} · {item['filename']}"
                + (f" · дело {item['case_number']}" if item["case_number"] else "")
            ),
            "preview_supported": item["preview_supported"],
            "preview_url": f"/tasks/{item['task_id']}/document/preview",
            "download_url": f"/tasks/{item['task_id']}/document",
        }
        for item in result["rows"]
    ]
    response = JSONResponse({
        "package_title": result["package_title"],
        "total": result["total"],
        "page": result["page"],
        "page_count": result["page_count"],
        "documents": documents,
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _render_assignment_page(
    request: Request,
    assignment_id: DatabaseId,
    user: User,
    db: Session,
    *,
    error: str = "",
    notice: str = "",
    conflict_values: dict[str, str] | None = None,
    form_values: dict[str, str] | None = None,
    validation_message: str = "",
):
    draft = db.get(AssignmentDraft, assignment_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="Черновик назначения не найден")
    source_documents = _assignment_source_documents(db, draft.source_task_id)
    source_values = (draft.values or {}).get("_appointment_source_values") or {}
    source_pages = {}
    if source_values and source_documents:
        source = db.get(Task, draft.source_task_id)
        document = source.document if source else None
        if document and Path(document.stored_path).suffix.casefold() == ".pdf":
            source_pages = assignments.appointment_source_pages(source, source_values)
    source_batch_work_url = _applicant_source_batch_work_urls(db, [draft.id]).get(draft.id)
    membership_packages = case_packages.active_case_packages_for_assignment(db, draft.id)
    (
        revisions,
        revision_total,
        revision_page,
        revision_pages,
        revision_previous_url,
        revision_next_url,
    ) = _assignment_revision_page(request, db, draft.id)
    conflict_rows = []
    if conflict_values is not None:
        current_values = {
            "case_number": draft.case_number,
            "status": draft.status,
            **{name: str(draft.values.get(name, "") or "") for name, _label in assignments.ASSIGNMENT_FIELDS},
        }
        labels = {"case_number": "Номер дела", "status": "Состояние внутренней работы"}
        labels.update(dict(assignments.ASSIGNMENT_FIELDS))
        for name, current in current_values.items():
            submitted = str(conflict_values.get(name, "") or "")
            if name == "practitioner_reference":
                continue
            if name == "practitioner":
                current_reference = current_values["practitioner_reference"]
                submitted_reference = conflict_values.get("practitioner_reference", "") or ""
                if current_reference != submitted_reference and current == submitted:
                    from ..services.assignment_catalog import resolve_practitioner

                    stored = resolve_practitioner(current_reference) or {}
                    sent = resolve_practitioner(submitted_reference) or {}
                    current_number, submitted_number = stored.get("registry_number"), sent.get("registry_number")
                    if current_number and current_number != submitted_number:
                        current = f"{current} · № {current_number}"
                    elif current_reference:
                        current = f"{current} · {current_reference}"
                    if submitted_number and current_number != submitted_number:
                        submitted = f"{submitted} · № {submitted_number}"
                    elif submitted_reference:
                        submitted = f"{submitted} · {submitted_reference}"
            if current != submitted:
                conflict_rows.append((name, labels[name], current, submitted))
    completion_fields = ()
    missing_completion_fields = set()
    if draft.values.get("_office_handoff") is True and not draft.values.get("_kad_prepared"):
        completion_fields = assignments.office_completion_fields()
        displayed_values = draft.values if form_values is None else form_values
        displayed_case = draft.case_number if form_values is None else form_values["case_number"]
        missing_completion_fields = {key for key, _label in assignments.missing_office_completion_fields(
            displayed_case, displayed_values, displayed_values.get("workflow_mode"),
        )}
    registry = None
    registry_error = ""
    registry_incomplete = ""
    if (not training.active() and draft.status == "ready_for_review" and form_values is None and not error
            and not settings.sro_recognition_only and not settings.sro_existing_card_test_mode):
        try:
            registry = assignment_documents.registry_preparation(db, draft)
        except assignment_documents.ManualRegistryOnly as exc:
            registry_error = str(exc)
        except assignment_documents.DocumentError as exc:
            registry_incomplete = str(exc)
    receipt = _assignment_receipts(db, [draft], user.id).get(draft.id)
    lookup = (draft.debtor_card and not training.active() and person_submission.enabled()
              and not draft.values.get("_kad_prepared"))
    return templates.TemplateResponse(
        request,
        "assignment.html",
        {
            "user": user,
            "draft": draft,
            "test_record": training_registry.links(db, "assignment", [draft.id]).get(draft.id),
            "local_person_window": not training.active() and getattr(settings, "sro_local_person_window", False) and not settings.sro_recognition_only and not settings.sro_existing_card_test_mode,
            "source_documents": source_documents,
            "source_batch_work_url": source_batch_work_url,
            "membership_packages": membership_packages,
            "fields": assignments.ASSIGNMENT_FIELDS,
            "statuses": _ASSIGNMENT_STAGES,
            "history_statuses": assignments.ASSIGNMENT_STATUSES,
            "receipt": receipt,
            "progress": _assignment_progress(draft, receipt, error=error, registry_error=registry_error,
                                             registry_incomplete=registry_incomplete),
            "revisions": revisions,
            "revision_total": revision_total,
            "revision_page": revision_page,
            "revision_pages": revision_pages,
            "revision_previous_url": revision_previous_url,
            "revision_next_url": revision_next_url,
            "error": error,
            "notice": notice,
            "conflict_values": conflict_values,
            "conflict_rows": conflict_rows,
            "form_values": form_values or {},
            "form_initially_dirty": form_values is not None or bool(conflict_rows),
            "validation_message": validation_message,
            "outgoing_confirmation_target": (
                assignments.outgoing_reuse_confirmation(draft, form_values["case_number"], form_values)
                if form_values is not None else None
            ),
            "debtor_options_url": str(request.url_for("applicant_debtor_options", assignment_id=draft.id)),
            "bind_debtor_url": str(request.url_for("bind_applicant_debtor", assignment_id=draft.id)),
            "document_lookup_url": (str(request.url_for("assignment_document_suggestions", assignment_id=draft.id))
                                    if lookup else ""),
            "document_choices": assignment_choices.editor_choices(draft, user.id, form_values) if lookup else {},
            "practitioner_options_url": str(request.url_for("assignment_practitioner_options", assignment_id=draft.id)),
            "court_lookup_url": str(request.url_for("assignment_court_lookup", assignment_id=draft.id)),
            "workflow_regions": assignments.WORKFLOW_REGIONS,
            "appointment_source_values": source_values,
            "appointment_source_pages": source_pages,
            "completion_fields": completion_fields,
            "missing_completion_fields": missing_completion_fields,
            "registry": registry,
            "from_kad": _assignment_from_kad(db, draft),
            "registry_error": registry_error,
            "registry_incomplete": registry_incomplete,
            "sro_assignment_list_url": urljoin(Config.base_url, ASSIGNMENT_LIST_PATH) if registry or registry_error else "",
        },
    )


@router.get("/assignments/{assignment_id}/practitioner-options", name="assignment_practitioner_options")
def assignment_practitioner_options(
    assignment_id: DatabaseId,
    q: str = Query(default="", max_length=120),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> JSONResponse:
    del user
    if db.get(AssignmentDraft, assignment_id) is None:
        raise HTTPException(status_code=404, detail="Черновик назначения не найден")
    from ..services.assignment_catalog import practitioner_options
    query = " ".join(q.split())
    options = practitioner_options(query)
    return JSONResponse({"query": query, "options": options or []},
                        status_code=503 if options is None else 200,
                        headers={"Cache-Control": "private, no-store"})


@router.get("/assignments/{assignment_id}/court-lookup", name="assignment_court_lookup")
def assignment_court_lookup(
    assignment_id: DatabaseId,
    case_number: str = Query(default="", max_length=64),
    case_date: str = Query(default="", max_length=32),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> JSONResponse:
    del user
    draft = db.get(AssignmentDraft, assignment_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="Черновик назначения не найден")
    from ..services.assignment_catalog import canonical_act_date, resolve_court
    from sro_robot.core.validators import normalize_case_number
    number = normalize_case_number(case_number.strip())
    act_date = canonical_act_date(case_date.strip())
    source = (draft.values or {}).get("_appointment_source_values", {})
    if (number and act_date and isinstance(source, dict)
            and normalize_case_number(source.get("case_number", "")) == number
            and source.get("doc_date") == act_date and source.get("court")):
        name = source["court"]
    else:
        name = resolve_court(number, case_date.strip())
    region = assignments.appointment_court_region(name) if name else None
    return JSONResponse({"name": name, "region": region}, headers={"Cache-Control": "private, no-store"})


@router.get("/assignments/{assignment_id}/debtor-options", name="applicant_debtor_options")
def applicant_debtor_options(
    assignment_id: DatabaseId,
    q: str = Query(default="", max_length=120),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> JSONResponse:
    """Offer only reviewed internal cards for an applicant's explicit choice."""
    del user
    draft = db.get(AssignmentDraft, assignment_id)
    if draft is None or draft.source_role != "applicant":
        raise HTTPException(status_code=404, detail="Черновик заявителя не найден")
    query = " ".join(q.split())
    statement = select(DebtorCardDraft).where(DebtorCardDraft.preparation_state == "reviewed")
    if query:
        pattern = _literal_contains_pattern(query)
        statement = statement.where(or_(
            DebtorCardDraft.display_name.ilike(pattern, escape="\\"),
            DebtorCardDraft.inn.ilike(pattern, escape="\\"),
        ))
    cards = list(db.scalars(statement.order_by(DebtorCardDraft.display_name, DebtorCardDraft.id).limit(25)))
    return JSONResponse({"query": query, "options": [{
        "id": card.id, "display_name": card.display_name,
        "entity_kind": card.entity_kind, "inn": card.inn or "",
    } for card in cards]}, headers={"Cache-Control": "private, no-store"})


@router.post("/assignments/{assignment_id}/bind-debtor", name="bind_applicant_debtor")
async def bind_applicant_debtor(
    assignment_id: DatabaseId,
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
) -> RedirectResponse:
    """Bind an operator-selected reviewed debtor; no external operation."""
    form = await request.form(max_files=0, max_fields=3)
    require_form_employee(form.get("employee"), user.id)
    debtor_id = _positive_int(str(form.get("debtor_card_id", "")))
    version = _positive_int(str(form.get("version", "")))
    if debtor_id is None or debtor_id > MAX_DATABASE_ID or version is None:
        raise HTTPException(status_code=422, detail="Выберите проверенную карточку должника")
    try:
        assignments.bind_applicant_assignment_debtor(
            db, assignment_id, debtor_id, user.id, version,
        )
        db.commit()
    except assignments.DraftNotReady as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except assignments.DraftConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Не удалось подтвердить выбранного должника") from exc
    return RedirectResponse(f"/assignments/{assignment_id}?saved=1", status_code=303)


@router.post("/assignments/{assignment_id}", name="save_assignment_draft")
async def save_assignment_draft(
    request: Request,
    assignment_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    form = await request.form()
    require_form_employee(form.get("employee"), user.id)
    try:
        version = int(str(form.get("version", "")))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Обновите страницу и повторите сохранение") from exc
    values = {name: str(form.get(name, "") or "") for name, _label in assignments.ASSIGNMENT_FIELDS}
    if not training.active() and person_submission.enabled():
        for direction in assignment_choices.DIRECTIONS:
            key = direction + "_choice"
            if key in form:
                values[key] = str(form[key])
    form_status = str(form.get("status", "draft"))
    simulated = form.get("save_to_test") == "1"
    if simulated and not training.active():
        raise HTTPException(409, "Режим изменился. Откройте назначение заново.")
    finish = form.get("finish") == "1" or simulated
    status = "ready_for_review" if finish else form_status
    try:
        saved = assignments.update_assignment_draft(
            db,
            assignment_id,
            user.id,
            version,
            str(form.get("case_number", "")),
            values,
            status,
            outgoing_confirmation=str(form.get("outgoing_confirmation", "")),
        )
        if simulated:
            record_id = training_registry.save_assignment(db, user, saved)
            db.commit()
            return RedirectResponse(f"/test-registry/{record_id}", status_code=303)
        return_to_search = not finish and _assignment_from_kad(db, saved)
        db.commit()
    except assignments.DraftConflict as exc:
        db.rollback()
        submitted_values = {
            **values,
            "case_number": str(form.get("case_number", "")),
            "status": status,
        }
        response = _render_assignment_page(
            request, assignment_id, user, db,
            error="conflict", conflict_values=submitted_values,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except assignments.DraftNotReady as exc:
        db.rollback()
        submitted_values = {
            **values,
            "case_number": str(form.get("case_number", "")),
            "status": form_status,
            "version": str(version),
        }
        response = _render_assignment_page(
            request, assignment_id, user, db,
            error="invalid", form_values=submitted_values,
            validation_message=str(exc),
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    if return_to_search:
        return _return_to_kad(request)
    target = f"/assignments/{assignment_id}?saved=1" if finish else f"/assignments?saved={assignment_id}"
    return RedirectResponse(target, status_code=303)
