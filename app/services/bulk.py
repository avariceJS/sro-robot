"""Shared bulk-work view; transport chunks are grouped by shareable intake IDs."""

from __future__ import annotations

import math
import re
from datetime import date

from sqlalchemy import and_, case, func, literal, select, tuple_, union_all
from sqlalchemy.orm import Session, aliased, joinedload, load_only

from ..db.models import (
    TASK_STATUS_RU,
    AssignmentDraft,
    DebtorCardDraft,
    Document,
    KadFailureClosure,
    IntakeItem,
    IntakeOperation,
    IntakeSource,
    KadImportRequestReceipt,
    KadSourceRun,
    OcrRetryRun,
    Task,
    TaskStatus,
    UploadTransportChunkReceipt,
    User,
)
from .. import training
from . import fields, kad_import, kad_operations, ocr_retries, outbox, tasks
from .assignments import ASSIGNMENT_STATUSES, PREPARATION_KEY
from .ocr_provenance import local_ocr_task_eligibility

PAGE_SIZE = 50
ACTIVE = (TaskStatus.new, TaskStatus.recognizing, TaskStatus.writing, TaskStatus.awaiting_preview)
GROUPS = ("queued", "processing", "prepared", "needs_review", "failed", "other")
INTAKE_HISTORY_PAGE_SIZE = 50
UPLOAD_INTAKE_SOURCES = (IntakeSource.upload, IntakeSource.batch)
OCR_ATTEMPTS_PER_PAGE = 20
OCR_RETRY_REVIEW_PAGE_SIZE = 25


def _act_date(task: Task) -> str:
    if "doc_date" in (task.values or {}):
        return task.values["doc_date"] or ""
    date_field = (task.recognized or {}).get("doc_date")
    return (date_field.get("value") or "") if isinstance(date_field, dict) else ""


def bulk_task_context(
    db: Session, operation_ids=None, status=None, page=1, *, cursor=None,
) -> dict:
    # One card per source task is enforced by PostgreSQL; this join cannot
    # multiply documents or counts. Counters cover the whole selection/page set.
    category = case(
        (Task.status == TaskStatus.new, "queued"),
        (Task.browser_decision.in_(("save_unknown", "preview_failed")), "failed"),
        (Task.browser_decision.in_(("saved", "existing_found")), "prepared"),
        (Task.status.in_(ACTIVE[1:]), "processing"),
        (Task.status == TaskStatus.failed, "failed"),
        (Task.status == TaskStatus.needs_review, "needs_review"),
        (DebtorCardDraft.preparation_state == "reviewed", "prepared"),
        (Task.status == TaskStatus.approved, "needs_review"),
        else_="other",
    )
    conditions = [Task.intake_operation_id.in_(operation_ids)] if operation_ids else []
    counts = dict.fromkeys(GROUPS, 0)
    oldest_queued_timestamp = func.min(
        case((Task.status == TaskStatus.new, Task.created_at), else_=None)
    )
    oldest_queued_age = func.extract("epoch", func.now() - oldest_queued_timestamp)
    statement = (select(category.label("category"), func.count(Task.id))
                 .add_columns(oldest_queued_age.label("oldest_queued_age"))
                 .outerjoin(DebtorCardDraft, DebtorCardDraft.source_task_id == Task.id)
                 .where(*conditions).group_by(category))
    oldest_queued_age_seconds = None
    for key, count, age_seconds in db.execute(statement):
        counts[key] = count
        if key == "queued" and age_seconds is not None:
            oldest_queued_age_seconds = max(0, int(age_seconds))
    counts["total"] = sum(counts.values())
    selected_count = counts.get(status, counts["total"]) if status else counts["total"]
    pages = max(1, math.ceil(selected_count / PAGE_SIZE))
    page = max(1, min(page, pages))
    if status:
        conditions.append(category == status)
    task_rows = (
        select(Task, DebtorCardDraft.id, DebtorCardDraft.preparation_state, AssignmentDraft.id)
        .outerjoin(DebtorCardDraft, DebtorCardDraft.source_task_id == Task.id)
        .outerjoin(AssignmentDraft, AssignmentDraft.source_task_id == Task.id)
        .options(joinedload(Task.document), joinedload(Task.intake_item))
        .where(*conditions)
    )
    cursor_direction = cursor[0] if cursor else None
    cursor_created_at = cursor[1] if cursor else None
    cursor_id = cursor[2] if cursor else None
    if cursor_direction == "before":
        rows = db.execute(
            task_rows.where(tuple_(Task.created_at, Task.id) < (cursor_created_at, cursor_id))
            .order_by(Task.created_at.desc(), Task.id.desc()).limit(PAGE_SIZE)
        ).all()
    elif cursor_direction == "after":
        # Fetch the nearest newer page, so newly inserted head rows do not
        # shift records across an already traversed page boundary.
        rows = list(db.execute(
            task_rows.where(tuple_(Task.created_at, Task.id) > (cursor_created_at, cursor_id))
            .order_by(Task.created_at.asc(), Task.id.asc()).limit(PAGE_SIZE)
        ).all())
        rows.reverse()
    else:
        rows = db.execute(
            task_rows.order_by(Task.created_at.desc(), Task.id.desc())
            .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)
        ).all()
    if cursor_direction and not rows:
        # A moving status filter may remove every row beyond an old cursor.
        # Recover at the current head instead of rendering a misleading empty page.
        rows = db.execute(
            task_rows.order_by(Task.created_at.desc(), Task.id.desc()).limit(PAGE_SIZE)
        ).all()
        page = 1
    preceding = (page - 1) * PAGE_SIZE
    if cursor_direction and rows:
        first_task = rows[0][0]
        preceding = int(db.scalar(
            select(func.count(Task.id)).select_from(Task)
            .outerjoin(DebtorCardDraft, DebtorCardDraft.source_task_id == Task.id)
            .outerjoin(AssignmentDraft, AssignmentDraft.source_task_id == Task.id)
            .where(*conditions, tuple_(Task.created_at, Task.id) >
                   (first_task.created_at, first_task.id))
        ) or 0)
        page = min(pages, preceding // PAGE_SIZE + 1)
    labels = tasks.status_labels(db, [row[0] for row in rows])
    task_rows = []
    for task, card_id, card_state, assignment_id in rows:
        preparation = (task.recognized or {}).get(PREPARATION_KEY) or {}
        task_rows.append({
            "task": task, "summary": fields.summary(task), "status_ru": labels[task.id],
            "act_date": _act_date(task),
            "can_reject": task.status in tasks.REJECTABLE_TASK_STATUSES,
            "internal_card_id": card_id, "internal_card_state": card_state,
            "assignment_id": assignment_id,
            "preparation_reason": preparation.get("reason", ""),
            "possible_card_id": preparation.get("possible_card_id"),
        })
    previous_cursor = None
    next_cursor = None
    if task_rows and preceding > 0:
        first_task = task_rows[0]["task"]
        previous_cursor = (first_task.created_at, first_task.id)
    if task_rows and preceding + len(task_rows) < selected_count:
        last_task = task_rows[-1]["task"]
        next_cursor = (last_task.created_at, last_task.id)
    return {"task_rows": task_rows, "counts": counts,
            "oldest_queued_age_seconds": oldest_queued_age_seconds,
            "should_poll": counts["queued"] + counts["processing"] > 0,
            "page": page, "pages": pages,
            "previous_cursor": previous_cursor, "next_cursor": next_cursor}


def next_upload_review_task_id(
    db: Session, operation_ids: list[int], current_task: Task,
) -> int | None:
    """Find the next unresolved upload task inside the exact selected operations.

    Continue older-first from the current task, then wrap to the newest
    outstanding task. Retry children without their own intake receipt are
    intentionally excluded from this receipt-scoped workflow.
    """
    if not operation_ids or current_task.intake_operation_id not in operation_ids:
        return None
    base = (
        select(Task.id)
        .join(IntakeItem, IntakeItem.id == Task.intake_item_id)
        .where(
            Task.intake_operation_id.in_(operation_ids),
            Task.status == TaskStatus.needs_review,
            IntakeItem.operation_id == Task.intake_operation_id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
        )
    )
    older_id = db.scalar(
        base.where(tuple_(Task.created_at, Task.id) < (current_task.created_at, current_task.id))
        .order_by(Task.created_at.desc(), Task.id.desc())
        .limit(1)
    )
    if older_id is not None:
        return int(older_id)
    return db.scalar(
        base.where(Task.id != current_task.id)
        .order_by(Task.created_at.desc(), Task.id.desc())
        .limit(1)
    )


def intake_history_page(db: Session, page: int = 1, filename_query: str = "") -> dict:
    """List exact accepted upload operations and their current task outcomes."""
    filename_query = filename_query.strip()
    escaped_query = (
        filename_query.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    filename_pattern = f"%{escaped_query}%" if filename_query else None

    def operation_has_items():
        item_query = select(IntakeItem.id).where(
            IntakeItem.operation_id == IntakeOperation.id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
        )
        if filename_pattern is not None:
            item_query = item_query.where(IntakeItem.filename.ilike(filename_pattern, escape="\\"))
        return item_query.exists()

    total = int(db.scalar(
        select(func.count()).select_from(IntakeOperation).where(operation_has_items())
    ) or 0)
    pages = max(1, math.ceil(total / INTAKE_HISTORY_PAGE_SIZE))
    page = max(1, min(page, pages))
    operation_rows = db.execute(
        select(
            IntakeOperation.id,
            IntakeOperation.created_at,
            User.full_name,
            User.login,
            UploadTransportChunkReceipt.batch_id,
        )
        .join(User, User.id == IntakeOperation.user_id)
        .outerjoin(UploadTransportChunkReceipt, UploadTransportChunkReceipt.operation_id == IntakeOperation.id)
        .where(operation_has_items())
        .order_by(IntakeOperation.created_at.desc(), IntakeOperation.id.desc())
        .offset((page - 1) * INTAKE_HISTORY_PAGE_SIZE)
        .limit(INTAKE_HISTORY_PAGE_SIZE)
    ).all()
    operation_ids = [row.id for row in operation_rows]
    rows_by_operation = {
        row.id: {
            "operation_id": row.id,
            "batch_id": row.batch_id,
            "created_at": row.created_at,
            "operator": row.full_name.strip() or row.login,
            "item_count": 0,
            "task_count": 0,
            "single_task_id": None,
            "failed_count": 0,
            "recoverable_count": 0,
            "recovery_withheld_count": 0,
            "filenames": [],
            "matching_filenames": [],
            "matching_filename_count": 0,
            "status_counts": {},
        }
        for row in operation_rows
    }
    if operation_ids:
        item_rows = db.execute(
            select(
                IntakeItem.operation_id,
                IntakeItem.filename,
                (
                    IntakeItem.filename.ilike(filename_pattern, escape="\\")
                    if filename_pattern is not None
                    else literal(False)
                ).label("filename_matches"),
                Task.id,
                Task.status,
                local_ocr_task_eligibility().label("verified_upload"),
            )
            .outerjoin(
                Task,
                and_(
                    Task.intake_item_id == IntakeItem.id,
                    Task.intake_operation_id == IntakeItem.operation_id,
                ),
            )
            .outerjoin(Document, Document.id == Task.document_id)
            .where(
                IntakeItem.operation_id.in_(operation_ids),
                IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
            )
            .order_by(IntakeItem.operation_id, IntakeItem.item_index)
        ).all()
        for operation_id, filename, filename_matches, task_id, status, verified_upload in item_rows:
            row = rows_by_operation[operation_id]
            row["item_count"] += 1
            row["single_task_id"] = task_id if row["item_count"] == 1 and verified_upload else None
            if filename_matches:
                row["matching_filename_count"] += 1
            if filename_matches and len(row["matching_filenames"]) < 3:
                row["matching_filenames"].append(filename)
            if len(row["filenames"]) < 3:
                row["filenames"].append(filename)
            if status is not None:
                row["task_count"] += 1
                if status == TaskStatus.failed:
                    row["failed_count"] += 1
                if status == TaskStatus.new and verified_upload:
                    row["recoverable_count"] += 1
                elif status == TaskStatus.new:
                    row["recovery_withheld_count"] += 1
                label = TASK_STATUS_RU[status]
                row["status_counts"][label] = row["status_counts"].get(label, 0) + 1
    for row in rows_by_operation.values():
        row["omitted_filename_count"] = max(0, row["item_count"] - len(row["filenames"]))
        row["omitted_matching_filename_count"] = max(
            0, row["matching_filename_count"] - len(row["matching_filenames"]),
        ) if filename_pattern is not None else 0
        row["status_counts"] = [
            {"label": label, "count": count}
            for label, count in row["status_counts"].items()
        ]
    return {
        "operations": list(rows_by_operation.values()),
        "page": page,
        "pages": pages,
        "total": total,
        "filename_query": filename_query,
    }


def kad_case_work(db: Session, number: str) -> dict:
    """Navigation to shared office work only. Never infer identity from a docket."""
    limit = 5
    source = Task.recognized[kad_import.SOURCE_KEY]

    def normalized(column):
        compact = func.regexp_replace(column, r"\s+", "", "g")
        return func.translate(func.ltrim(compact, "№"), "aAа–—", "ААА--")

    current = kad_operations.latest_completed_run_clause().label("current_run")
    # Older OCR attempts are not additional acts. Retain links to work that
    # was already reviewed, without attaching those records to the new PDF.
    reviewed = DebtorCardDraft.preparation_state == "reviewed"
    reused = AssignmentDraft.debtor_card_id.is_not(None) & DebtorCardDraft.id.is_(None)
    rows = db.execute(
        select(Task, DebtorCardDraft.id, AssignmentDraft.id, AssignmentDraft.status, current)
        .outerjoin(KadSourceRun, KadSourceRun.task_id == Task.id)
        .outerjoin(DebtorCardDraft, DebtorCardDraft.source_task_id == Task.id)
        .outerjoin(AssignmentDraft, and_(
            AssignmentDraft.source_task_id == Task.id, normalized(AssignmentDraft.case_number) == number,
        ))
        .where(
            Task.case_number == number,
            Task.status.not_in((TaskStatus.new, TaskStatus.recognizing, TaskStatus.rejected, TaskStatus.failed)),
            current | reviewed | reused,
            source["provider"].astext == "kad.arbitr.ru", source["caseNumber"].astext == number,
            normalized(func.coalesce(Task.values["case_number"].astext, Task.case_number)) == number,
        )
        .order_by(current.desc(), Task.created_at.desc(), Task.id.desc()).limit(limit + 1)
    ).all()
    labels = tasks.status_labels(db, [row[0] for row in rows[:limit]])
    matches = []
    for task, card_id, assignment_id, state, is_current in rows[:limit]:
        matches.append({
            "task": task.id, "date": _act_date(task), "previous": not is_current,
            "participant": fields.summary(task), "status": labels[task.id],
            "card": card_id, "assignment": assignment_id,
            "assignment_status": ASSIGNMENT_STATUSES.get(state, ""),
        })
    return {"matches": matches, "more": len(rows) > limit}


def _personal_kad_scope(user_id: int):
    """List the employee's exact accepted KAD acts, including acknowledged replays."""
    # Older owned imports may predate the separate KAD request receipt table.
    activity = union_all(
        select(IntakeOperation.id.label("operation_id"), IntakeOperation.created_at.label("received_at"))
        .where(IntakeOperation.user_id == user_id),
        select(KadImportRequestReceipt.operation_id, KadImportRequestReceipt.created_at)
        .where(KadImportRequestReceipt.user_id == user_id, KadImportRequestReceipt.operation_id.is_not(None)),
    ).subquery()
    latest = (
        select(activity.c.operation_id, func.max(activity.c.received_at).label("received_at"))
        .group_by(activity.c.operation_id)
        .subquery()
    )
    other_task = aliased(Task)
    scope = (
        select(Task, latest.c.received_at)
        .join(latest, latest.c.operation_id == Task.intake_operation_id)
        .join(IntakeItem, and_(
            IntakeItem.id == Task.intake_item_id,
            IntakeItem.operation_id == Task.intake_operation_id,
            IntakeItem.document_id == Task.document_id,
        ))
        .where(
            IntakeItem.source == IntakeSource.kad,
            Task.recognized[kad_import.SOURCE_KEY]["provider"].astext == "kad.arbitr.ru",
            ~select(other_task.id).where(
                other_task.intake_operation_id == Task.intake_operation_id, other_task.id != Task.id,
            ).exists(),
        )
    )
    return scope, latest.c.received_at


KAD_STAGES = {
    "review": "К сверке", "local": "Сохранено у нас", "saved": "Сохранено в СРО",
    "existing": "Найдено в СРО", "held": "Отложены", "processing": "В работе",
    "problem": "Требуют внимания", "closed": "Закрыты", "other": "Прочие",
}


def _kad_work(user_id, held, task_ids=None):
    """Use one receipt and eligibility rule for navigation, totals and filters."""
    scope, received = _personal_kad_scope(user_id)
    if task_ids is not None:
        scope = scope.where(Task.id.in_(task_ids))
    scope = scope.outerjoin(KadSourceRun, KadSourceRun.task_id == Task.id)
    current = kad_operations.latest_completed_run_clause()
    newer = aliased(KadSourceRun)
    superseded = select(newer.id).where(
        newer.source_identity_sha256 == KadSourceRun.source_identity_sha256,
        newer.generation > KadSourceRun.generation,
        (newer.created_by_id == user_id) | select(KadImportRequestReceipt.request_hash).where(
            KadImportRequestReceipt.operation_id == newer.operation_id,
            KadImportRequestReceipt.user_id == user_id,
        ).exists(),
    ).exists()
    closed = select(KadFailureClosure.task_id).where(
        KadFailureClosure.task_id == Task.id, KadFailureClosure.user_id == user_id,
    ).exists()
    review = and_(Task.status == TaskStatus.needs_review,
                  Task.scenario.in_(("person_card", "entity_review")), current)
    saved_here = select(DebtorCardDraft.id).where(
        DebtorCardDraft.source_task_id == Task.id, DebtorCardDraft.preparation_state == "reviewed",
    ).exists()
    if training.active():
        from . import training_registry
        saved = select(DebtorCardDraft.id).where(
            DebtorCardDraft.source_task_id == Task.id, DebtorCardDraft.preparation_state == "reviewed",
            DebtorCardDraft.id.in_(training_registry.saved_cards()),
        ).exists()
    else:
        saved = tasks.saved_record_clause()
    stage = case(
        (and_(review, Task.id.in_(held)), "held"),
        (review, "review"),
        (and_(Task.status == TaskStatus.needs_review, ~current), "previous"),
        (Task.browser_decision.in_(("preview_failed", "save_unknown")), "problem"),
        (and_(Task.status == TaskStatus.failed, closed), "closed"),
        (and_(Task.status == TaskStatus.failed, Task.approved_by_id.is_(None),
              func.coalesce(Task.browser_decision, "") == "", superseded), "previous"),
        (Task.status == TaskStatus.failed, "problem"),
        (saved, "saved"),
        (Task.browser_decision == "saved", "problem"),
        (Task.browser_decision == "existing_found", "existing"),
        (Task.status == TaskStatus.rejected, "closed"),
        (Task.status.in_((TaskStatus.new, TaskStatus.recognizing, TaskStatus.writing)), "processing"),
        (Task.browser_decision.in_(("preparing", "save_requested", "save_started")), "processing"),
        (and_(Task.status == TaskStatus.approved, saved_here), "local"),
        else_="other",
    )
    return scope.with_only_columns(Task.id.label("task_id"), received, stage.label("stage")).subquery()


def _kad_totals(db, work):
    totals = dict.fromkeys(KAD_STAGES, 0)
    for stage, count in db.execute(select(work.c.stage, func.count()).group_by(work.c.stage)):
        totals["other" if stage == "previous" else stage] += count
    totals["all"] = sum(totals.values())
    return totals


def _first_review(work):
    return select(work.c.task_id).where(work.c.stage == "review").order_by(
        work.c.received_at, work.c.task_id).limit(1)


def personal_kad_stage(db, user_id, task_id):
    work = _kad_work(user_id, (), [task_id])
    return db.scalar(select(work.c.stage))


def can_review_kad(db, user_id, task_id):
    return personal_kad_stage(db, user_id, task_id) == "review"


def next_kad_review(db, user_id, held):
    work = _kad_work(user_id, held)
    return db.scalar(_first_review(work))


def _kad_row_matches(query):
    """Search only the docket and participant displayed in the employee's queue."""
    def value(key):
        return func.coalesce(Task.values[key].astext, Task.recognized[key]["value"].astext, "")

    docket = func.coalesce(func.nullif(Task.recognized[kad_import.SOURCE_KEY]["caseNumber"].astext, ""),
                           Task.case_number, "")
    participant = case(
        (Task.status.in_((TaskStatus.new, TaskStatus.recognizing)), ""),
        (Task.scenario == "person_card", func.concat(value("last_name"), value("first_name"), value("middle_name"))),
        (Task.scenario == "entity_review", func.coalesce(func.nullif(value("legal_name"), ""), value("debtor_name"))),
        else_="",
    )
    # Keep docket matching independent of keyboard layout and pasted punctuation.
    original = "ёa‐‑‒–—−"
    replacement = "еа------"
    term = re.sub(r"[\s№]", "", query.lower().translate(str.maketrans(original, replacement)))

    def matches(field):
        text = func.translate(func.lower(field), original, replacement)
        return func.regexp_replace(text, "[[:space:]№]", "", "g").contains(term, autoescape=True)

    return matches(docket) | matches(participant)


def _kad_next_step(task: Task, firm_lookup: bool) -> str:
    if firm_lookup:
        return "Сверьте организацию"
    if task.browser_decision in ("saved", "save_unknown"):
        return "Проверить запись в СРО"
    if task.browser_decision:
        if task.error == tasks.SRO_PREVIEW_FAILURE_MESSAGES["person_card_possible_duplicate"]:
            return "Сверьте совпадения в СРО"
        return "Сверьте карточку в СРО"
    if task.error == kad_import.CLOSED_NOTICE:
        return "Закрытое заседание · нужен полный акт"
    if task.error in (kad_import.LEGACY_CASE_MESSAGE, kad_import.MISMATCH_MESSAGES["case"],
                      kad_import.MISMATCH_MESSAGES["case missing"]):
        return "Сверьте номер дела"
    if task.error in (kad_import.ACT_DATE_MISMATCH, kad_import.ACT_DATE_CAPTION_UNVERIFIED):
        return "Сверьте дату акта"
    return "Документ не распознан"


def personal_kad_history_page(db: Session, user_id: int, page: int, *, ready: bool = False,
                              held=(), task_ids=None, view="all", export=False, query="") -> dict:
    from . import kad_review, training_registry
    view = "review" if ready else view if view in KAD_STAGES else "all"
    work = _kad_work(user_id, held, task_ids)
    totals = _kad_totals(db, work)
    scope = select(Task, work.c.received_at, work.c.stage).join(work, work.c.task_id == Task.id)
    if view != "all":
        scope = scope.where(work.c.stage.in_(("other", "previous")) if view == "other" else work.c.stage == view)
    total = totals[view]
    if query:
        scope = scope.where(_kad_row_matches(query))
        total = db.scalar(scope.with_only_columns(func.count(), maintain_column_froms=True))
    pages = max(1, math.ceil(total / INTAKE_HISTORY_PAGE_SIZE))
    page = max(1, min(page, pages))
    order = (work.c.received_at, Task.id) if view == "review" else (work.c.received_at.desc(), Task.id.desc())
    rows = db.execute(
        scope.options(load_only(Task.id, Task.case_number, Task.recognized, Task.status, Task.dry_run, Task.error,
                                Task.browser_decision, Task.record_url, Task.preview_mode, Task.scenario,
                                Task.preview_destination, Task.values, Task.approved_by_id, Task.updated_at,
                                *tasks.RECORD_BINDING_FIELDS))
        .order_by(*order).offset((page - 1) * INTAKE_HISTORY_PAGE_SIZE).limit(INTAKE_HISTORY_PAGE_SIZE)
    ).all()
    batch = [task for task, _, _ in rows]
    labels = tasks.status_labels(db, batch)
    hints = kad_review.hints(db, user_id, batch) if export else {}
    ids = [t.id for t in batch]
    cards = dict(db.execute(select(DebtorCardDraft.source_task_id, DebtorCardDraft.id).where(
        DebtorCardDraft.source_task_id.in_(ids), DebtorCardDraft.preparation_state == "reviewed",
    )).all()) if ids else {}
    assignments = dict(db.execute(select(AssignmentDraft.source_task_id, func.min(AssignmentDraft.id)).where(
        AssignmentDraft.source_task_id.in_(ids),
    ).group_by(AssignmentDraft.source_task_id).having(func.count() == 1)).all()) if ids else {}
    practice = training_registry.links(db, "card", cards.values())
    acts = []
    for task, received_at, stage in rows:
        source = task.recognized[kad_import.SOURCE_KEY]
        card_url = source.get("cardUrl")
        if not isinstance(card_url, str) or not re.fullmatch(rf"https://kad[.]arbitr[.]ru/Card/{kad_import.UUID}", card_url, re.I):
            card_url = None
        saved_url = tasks.saved_sro_record_url(task) if stage == "saved" and not training.active() else None
        test_record = practice.get(cards.get(task.id))
        existing = (task.preview_destination or {}).get("existing") if stage == "existing" else None
        if stage == "saved" and not (saved_url or test_record):
            stage = "problem"
        firm_lookup = stage == "problem" and tasks.needs_firm_lookup(task)
        status = {
            "review": "К сверке", "held": "Отложено", "local": "Сохранено у нас",
            "saved": "Сохранено в СРО · TEST" if test_record else "Сохранено в СРО",
            "existing": "Найдено в СРО", "previous": "Предыдущая версия",
            "closed": "Отклонено" if task.status == TaskStatus.rejected else "Закрыто сотрудником",
            "problem": _kad_next_step(task, firm_lookup) if stage == "problem" else "",
        }.get(stage, labels[task.id])
        details = kad_review.describe(task, hints.get(task.id), stage == "held", local=task.id in cards) if export else {}
        try:
            requested_date = date.fromisoformat(source.get("actDate") or "")
        except (TypeError, ValueError):
            requested_date = None
        acts.append({
            "task_id": task.id,
            "case_number": source.get("caseNumber") or task.case_number,
            "card_url": card_url,
            "received_at": received_at,
            "status": status,
            "participant": fields.summary(task) if task.status not in (TaskStatus.new, TaskStatus.recognizing) else "",
            "stage": stage,
            "firm_lookup": firm_lookup,
            "card_id": cards.get(task.id),
            "test_record": test_record,
            "existing_url": tasks.verified_existing_url(task, existing),
            "assignment_id": assignments.get(task.id),
            **details,
            "group_title": kad_review.GROUPS[details["group"]] if details and stage in ("review", "held") else status,
            "review": stage in ("review", "held"),
            "act_date": _act_date(task) or (requested_date.strftime("%d.%m.%Y") if requested_date else ""),
            "saved_url": saved_url,
        })
    stages = {**KAD_STAGES, "saved": "Сохранено в СРО · TEST"} if training.active() else KAD_STAGES
    return {"acts": acts, "page": page, "pages": pages, "view": view, "total": total,
            "totals": totals, "stages": stages, "query": query}


def intake_ocr_attempts(db: Session, operation_id: int) -> dict:
    """List receipt roots for one operation without expanding retry chains."""
    operation = db.scalar(
        select(IntakeOperation)
        .join(IntakeItem, IntakeItem.operation_id == IntakeOperation.id)
        .where(
            IntakeOperation.id == operation_id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
        )
        .limit(1)
    )
    if operation is None:
        raise LookupError("Upload operation not found")

    items = db.execute(
        select(IntakeItem, Task)
        .outerjoin(
            Task,
            and_(
                Task.intake_item_id == IntakeItem.id,
                Task.intake_operation_id == IntakeItem.operation_id,
            ),
        )
        .where(
            IntakeItem.operation_id == operation_id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
        )
        .order_by(IntakeItem.item_index)
    ).all()
    task_objects = [task for _item, task in items if task is not None]
    labels = tasks.status_labels(db, task_objects) if task_objects else {}
    receipts = []
    for item, root in items:
        receipts.append({
            "item": item,
            "root": root,
            "root_status_ru": labels[root.id] if root is not None else None,
        })

    retry_review_count = int(db.scalar(
        select(func.count()).select_from(_ocr_retry_review_rows(operation_id).subquery())
    ) or 0)
    return {
        "operation": operation,
        "receipts": receipts,
        "retry_review_count": retry_review_count,
    }


def intake_ocr_attempt_chain(
    db: Session,
    *,
    operation_id: int,
    item_id: int,
    after_task_id: int | None = None,
) -> dict:
    """Read at most one bounded page of attempts for one exact receipt."""
    item = db.scalar(
        select(IntakeItem)
        .where(
            IntakeItem.id == item_id,
            IntakeItem.operation_id == operation_id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
        )
    )
    if item is None:
        raise LookupError("Upload receipt not found")
    operation = db.get(IntakeOperation, operation_id)
    root = db.scalar(
        select(Task)
        .where(
            Task.intake_item_id == item.id,
            Task.intake_operation_id == operation_id,
        )
        .limit(1)
    )
    if root is None:
        raise LookupError("Upload task not found")

    requester = None
    if after_task_id is None:
        current = root
    else:
        cursor_run = db.execute(
            select(OcrRetryRun, Task, User)
            .join(Task, Task.id == OcrRetryRun.child_task_id)
            .join(User, User.id == OcrRetryRun.requested_by_id)
            .where(
                OcrRetryRun.parent_task_id == after_task_id,
                OcrRetryRun.source_operation_id == operation_id,
                OcrRetryRun.source_intake_item_id == item.id,
                OcrRetryRun.document_id == item.document_id,
                Task.document_id == item.document_id,
            )
        ).one_or_none()
        if cursor_run is None:
            raise LookupError("Invalid OCR attempt cursor")
        _run, current, requester = cursor_run

    attempts = []
    next_after_task_id = None
    for _index in range(OCR_ATTEMPTS_PER_PAGE):
        if current is None:
            break
        attempt = {
            "task": current,
            "requested_by": requester,
            "retry_context": (
                ocr_retries.context_for_task(db, current)
                if current.status == TaskStatus.failed else None
            ),
        }
        attempts.append(attempt)
        outgoing = db.execute(
            select(OcrRetryRun, Task, User)
            .join(Task, Task.id == OcrRetryRun.child_task_id)
            .join(User, User.id == OcrRetryRun.requested_by_id)
            .where(
                OcrRetryRun.parent_task_id == current.id,
                OcrRetryRun.source_operation_id == operation_id,
                OcrRetryRun.source_intake_item_id == item.id,
                OcrRetryRun.document_id == item.document_id,
                Task.document_id == item.document_id,
            )
        ).one_or_none()
        if outgoing is None:
            current = None
            break
        run, child, requester = outgoing
        if run.document_id != child.document_id:
            current = None
            break
        attempt["outgoing_child_id"] = child.id
        if len(attempts) == OCR_ATTEMPTS_PER_PAGE:
            next_after_task_id = attempt["task"].id
            current = None
            break
        current = child

    task_rows = [attempt["task"] for attempt in attempts]
    labels = tasks.status_labels(db, task_rows) if task_rows else {}
    for attempt in attempts:
        attempt["status_ru"] = labels[attempt["task"].id]
    return {
        "operation": operation,
        "item": item,
        "attempts": attempts,
        "next_after_task_id": next_after_task_id,
    }


def _ocr_retry_review_rows(operation_id: int):
    """Exact source-receipt lineage for retry children currently awaiting review."""
    return (
        select(OcrRetryRun, Task, IntakeItem, User)
        .join(Task, Task.id == OcrRetryRun.child_task_id)
        .join(IntakeItem, IntakeItem.id == OcrRetryRun.source_intake_item_id)
        .join(User, User.id == OcrRetryRun.requested_by_id)
        .where(
            OcrRetryRun.source_operation_id == operation_id,
            IntakeItem.operation_id == OcrRetryRun.source_operation_id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
            IntakeItem.document_id == OcrRetryRun.document_id,
            Task.document_id == OcrRetryRun.document_id,
            Task.intake_item_id.is_(None),
            Task.intake_operation_id.is_(None),
            Task.status == TaskStatus.needs_review,
        )
    )


def _require_upload_retry_operation(db: Session, operation_id: int) -> IntakeOperation:
    operation = db.scalar(
        select(IntakeOperation)
        .join(IntakeItem, IntakeItem.operation_id == IntakeOperation.id)
        .where(
            IntakeOperation.id == operation_id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
        )
        .limit(1)
    )
    if operation is None:
        raise LookupError("Upload operation not found")
    sources = set(db.scalars(
        select(IntakeItem.source).where(IntakeItem.operation_id == operation_id)
    ))
    if not sources or not sources.issubset(UPLOAD_INTAKE_SOURCES):
        raise LookupError("Operation is not an upload retry-review scope")
    return operation


def intake_ocr_retry_review_queue(
    db: Session, operation_id: int, page: int = 1,
) -> dict:
    """Show only exact retry children that are still awaiting employee review."""
    operation = _require_upload_retry_operation(db, operation_id)
    base = _ocr_retry_review_rows(operation_id)
    total = int(db.scalar(select(func.count()).select_from(base.subquery())) or 0)
    pages = max(1, math.ceil(total / OCR_RETRY_REVIEW_PAGE_SIZE))
    page = max(1, min(page, pages))
    rows = db.execute(
        base.order_by(Task.created_at, Task.id)
        .offset((page - 1) * OCR_RETRY_REVIEW_PAGE_SIZE)
        .limit(OCR_RETRY_REVIEW_PAGE_SIZE)
    ).all()
    reviews = [
        {
            "run": run,
            "task": task,
            "item": item,
            "requested_by": requester,
        }
        for run, task, item, requester in rows
    ]
    return {
        "operation": operation,
        "reviews": reviews,
        "page": page,
        "pages": pages,
        "total": total,
    }


def next_ocr_retry_review_task_id(
    db: Session, operation_id: int, current_task: Task,
) -> int | None:
    """Continue within one exact upload's retry children awaiting review."""
    if current_task.intake_item_id is not None or current_task.intake_operation_id is not None:
        return None
    member = db.scalar(
        select(OcrRetryRun.id)
        .join(Task, Task.id == OcrRetryRun.child_task_id)
        .join(IntakeItem, IntakeItem.id == OcrRetryRun.source_intake_item_id)
        .where(
            OcrRetryRun.child_task_id == current_task.id,
            OcrRetryRun.source_operation_id == operation_id,
            IntakeItem.operation_id == OcrRetryRun.source_operation_id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
            IntakeItem.document_id == OcrRetryRun.document_id,
            Task.document_id == OcrRetryRun.document_id,
            Task.intake_item_id.is_(None),
            Task.intake_operation_id.is_(None),
        )
        .limit(1)
    )
    base = _ocr_retry_review_rows(operation_id).with_only_columns(Task.id)
    if member is None:
        return None
    following = db.scalar(
        base.where(tuple_(Task.created_at, Task.id) >
                   (current_task.created_at, current_task.id))
        .order_by(Task.created_at, Task.id)
        .limit(1)
    )
    if following is not None:
        return int(following)
    first = db.scalar(base.order_by(Task.created_at, Task.id).limit(1))
    return int(first) if first is not None and first != current_task.id else None


def prepare_intake_recovery(
    db: Session,
    *,
    operation_id: int,
    user_id: int,
    request_id: str | None,
) -> list[int]:
    """Persist recovery intents for only queued tasks in one upload operation.

    The operation lock serializes retries for this request. Task rows are read
    without explicit FOR UPDATE locks; foreign-key validation may still take
    short key-share locks. Dispatch happens after those intents and
    actor-attributed audit entries commit, and active deliveries keep a durable
    delayed intent so an SKIP LOCKED worker cannot lose its delivery.
    """
    operation = db.scalar(
        select(IntakeOperation)
        .where(IntakeOperation.id == operation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if operation is None:
        raise LookupError("Intake operation not found")

    source_values = list(db.scalars(
        select(IntakeItem.source).where(IntakeItem.operation_id == operation_id)
    ))
    if not source_values or any(source not in UPLOAD_INTAKE_SOURCES for source in source_values):
        raise LookupError("Intake operation is not a recoverable upload")

    queued_tasks = list(db.scalars(
        select(Task)
        .join(IntakeItem, IntakeItem.id == Task.intake_item_id)
        .where(
            Task.intake_operation_id == operation_id,
            IntakeItem.operation_id == operation_id,
            IntakeItem.source.in_(UPLOAD_INTAKE_SOURCES),
            Task.status == TaskStatus.new,
            local_ocr_task_eligibility(),
        )
        .order_by(Task.id)
        .execution_options(populate_existing=True)
    ))
    intent_ids = []
    for task in queued_tasks:
        intent_ids.append(outbox.create_intake_intent(
            db,
            task_id=task.id,
            operation_id=operation_id,
            job_kind="ocr",
        ))
        tasks.log(
            db,
            task,
            "intake_recovery_requested",
            user_id=user_id,
            payload={"request_id": request_id} if request_id else None,
        )
    db.flush()
    return intent_ids
