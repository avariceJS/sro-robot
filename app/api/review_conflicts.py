"""Display-only task review responses for rejected stale submissions."""

from __future__ import annotations

from pathlib import Path
import time

from fastapi import Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from sro_robot.core.appointment_extract import APPOINTMENT_EVIDENCE_KEY

from .. import training
from ..db.models import AssignmentDraft, DebtorCardDraft, Task, TaskStatus, User
from ..services import case_packages, fields, kad_import, kad_operations, ocr_retries, tasks
from ..services.assignments import (
    ENTITY_CARD_FIELDS,
    PREPARATION_KEY,
    DraftConflict,
    appointment_source_fields,
    assignment_from_other_intake,
    compatible_appointment_fields,
    kad_work_for_review,
)
from ..settings import settings
from ..web.templates import templates


_PERSON_PREVIEW_INTENT = "person_preview_intent"


def remember_person_preview(request: Request, task: Task, user_id: int) -> None:
    session = request.scope.get("session")
    if session is not None:
        session[_PERSON_PREVIEW_INTENT] = {
            "task": task.id,
            "user": user_id,
            "review": tasks.review_token(task),
            "expires": time.time() + 120,
        }


def person_preview_autostart(request: Request, task: Task, user_id: int) -> str:
    if request.query_params.get("chrome_preview") != "1" or task.approved_by_id != user_id:
        return ""
    session = request.scope.get("session", {})
    intent = session.get(_PERSON_PREVIEW_INTENT)
    if isinstance(intent, dict) and intent.get("task") == task.id:
        session.pop(_PERSON_PREVIEW_INTENT)
        if (intent.get("user") == user_id and intent.get("expires", 0) > time.time()
                and intent.get("review") == tasks.review_token(task)):
            return "start"
    if task.browser_decision in ("open_sro_form", "opening_sro_form", "chrome_ready"):
        return "poll"
    return ""


def review_conflict_response(
    request: Request,
    task: Task,
    user: User,
    db: Session,
    submitted_values: dict[str, str],
    *,
    operation_ids: list[int] | None = None,
    ocr_review_operation_id: int | None = None,
    message: str = "Задание изменилось, введённые значения не сохранены.",
) -> HTMLResponse:
    """Keep unsaved operator input visible after a stale review submission."""
    current_fields = fields.review_fields(task)
    current_values = {field.attr: field.value or "" for field in current_fields}
    submitted = {name: value or "" for name, value in submitted_values.items()}
    response = templates.TemplateResponse(
        request,
        "review.html",
        {
            **_review_context(
                request, task, user, db, current_fields, operation_ids,
                ocr_review_operation_id,
            ),
            # A stale value must never be paired with a token that could
            # authorize overwriting a concurrent update.
            "review_token": "",
            "review_conflict": True,
            "review_recovery": False,
            "review_conflict_message": message,
            "submitted_review_values": submitted,
            "current_review_values": current_values,
            "review_conflict_dirty": any(
                current_values.get(name, "") != value for name, value in submitted.items()
            ),
        },
        status_code=409,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def review_recovery_response(
    request: Request,
    task: Task,
    user: User,
    db: Session,
    submitted_values: dict[str, str],
    *,
    operation_ids: list[int] | None = None,
    ocr_review_operation_id: int | None = None,
) -> HTMLResponse:
    """Show current saved fields and let the operator transfer proposals one by one."""
    current_fields = fields.review_fields(task)
    current_values = {field.attr: field.value or "" for field in current_fields}
    submitted = {
        field.attr: str(submitted_values.get(field.attr, "") or "")
        for field in current_fields
        if field.attr in submitted_values
    }
    copyable = {}
    for field in current_fields:
        value = submitted.get(field.attr)
        if value is None or value == current_values.get(field.attr, ""):
            continue
        if field.choices:
            allowed = {choice for choice, _label in field.choices}
            if field.attr in {"entity_kind", "address_kind"}:
                allowed.add("")
            if value not in allowed:
                continue
        if field.attr == "case_number" and len(value) > 64:
            continue
        copyable[field.attr] = value
    editable = task.status in (TaskStatus.needs_review, TaskStatus.approved)
    response = templates.TemplateResponse(
        request,
        "review.html",
        {
            **_review_context(
                request, task, user, db, current_fields, operation_ids,
                ocr_review_operation_id,
            ),
            "fields": current_fields,
            "review_token": tasks.review_token(task) if editable else "",
            "review_conflict": False,
            "review_recovery": True,
            "submitted_review_values": submitted,
            "current_review_values": current_values,
            "copyable_review_values": copyable,
            "review_conflict_dirty": any(
                current_values.get(name, "") != value for name, value in submitted.items()
            ),
        },
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def person_window_available(task: Task) -> bool:
    return (getattr(task, "scenario", None) == "person_card" and getattr(task, "preview_mode", "live_session") == "live_session"
            and not training.active() and getattr(settings, "sro_local_person_window", False)
            and not settings.sro_recognition_only and not settings.sro_existing_card_test_mode)


def review_assignment_context(db, task, current_fields, matching_debtor=None):
    """Keep assignment actions consistent across the normal and restored review."""
    assignment = db.query(AssignmentDraft).filter_by(source_task_id=task.id).one_or_none()
    kad_source = (task.recognized or {}).get(kad_import.SOURCE_KEY)
    appointment = (task.recognized or {}).get(APPOINTMENT_EVIDENCE_KEY)
    shown_case = next((row.value for row in current_fields if row.attr == "case_number"), "")
    previous_assignment = (
        kad_operations.previous_assignment_for_run(db, task.id, task.case_number)
        if assignment is None and task.status in (TaskStatus.needs_review, TaskStatus.approved)
        and isinstance(kad_source, dict) and kad_source.get("reprocessed_from_task_id") and task.case_number
        and fields.matches_source_case(task, shown_case, task.case_number)
        else None
    )
    appointment_source_available = task.status == TaskStatus.needs_review and bool(appointment_source_fields(task))
    matching_assignment = None
    matching_assignment_conflict = ""
    matching_act_check = False
    related_kad_task = None
    if (isinstance(kad_source, dict) and assignment is None and previous_assignment is None
            and matching_debtor is None and task.status in (TaskStatus.needs_review, TaskStatus.approved)):
        related_kad_task = kad_work_for_review(db, task)
    if matching_debtor is not None and assignment is None and previous_assignment is None:
        if isinstance(kad_source, dict):
            matching_act_check = not compatible_appointment_fields(
                task, matching_debtor, (task.values or {}).get("doc_date", ""),
            )
        try:
            matching_assignment = assignment_from_other_intake(db, task, matching_debtor.id)
        except DraftConflict as exc:
            matching_assignment_conflict = str(exc)
    return {
        "open_sro_form_available": person_window_available(task),
        "internal_assignment": assignment,
        "previous_kad_assignment": previous_assignment,
        "related_kad_task": related_kad_task,
        "matching_assignment": matching_assignment,
        "matching_act_check": matching_act_check,
        "matching_assignment_conflict": matching_assignment_conflict,
        "appointment_source_available": appointment_source_available,
        "hearing_before_act": (appointment_source_available and isinstance(appointment, dict)
                               and appointment.get("schedule_issue") == "hearing_before_act"),
    }


def _review_context(
    request, task, user, db, current_fields, operation_ids, ocr_review_operation_id,
):
    return {
        "user": user,
        "task": task,
        "case_packages": case_packages.active_case_packages_for_task(db, task.id),
        "document_preview_kind": (
            Path(str(getattr(task.document, "stored_path", ""))).suffix.lower()
            if task.document is not None else ""
        ),
        "fields": current_fields,
        "entity_card_fields": ENTITY_CARD_FIELDS,
        "review_suggestions": fields.review_suggestions(task),
        "TaskStatus": TaskStatus,
        "status_ru": tasks.status_label(db, task),
        "internal_card": db.query(DebtorCardDraft).filter_by(source_task_id=task.id).one_or_none(),
        **review_assignment_context(db, task, current_fields),
        "approval_current": bool(
            task.status == TaskStatus.approved and tasks.approval_matches(db, task)
        ),
        "preparation_reason": ((task.recognized or {}).get(PREPARATION_KEY) or {}).get("reason", ""),
        "internal_card_error": "",
        "ocr_retry_context": ocr_retries.context_for_task(db, task),
        "ocr_retry_notice": "",
        "review_operation_ids": operation_ids or [],
        "review_intake_query": ",".join(str(value) for value in operation_ids or []),
        "ocr_review_operation_id": ocr_review_operation_id,
    }
