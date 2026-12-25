"""Read-only office measurements. One first-received KAD PDF occurrence per cohort."""

from collections import Counter
from datetime import timedelta
from itertools import groupby
from statistics import median
from types import SimpleNamespace

from sqlalchemy import case, func, select, true
from sqlalchemy.orm import Session, aliased

from ..db.models import (
    AssignmentDraft, AssignmentDraftRevision, Event, KadSourceRun, Task, TaskStatus, TaskStatusHistory,
)
from . import fields, kad_import, tasks
from .assignments import PREPARATION_KEY


def _runs(db: Session, days: int):
    # Resolve all milestones in one database snapshot. First task time also
    # covers acts whose source-run linkage was established after their intake.
    first, initial = aliased(KadSourceRun), aliased(Task)
    approval = (select(Event.created_at.label("approved_at"),
                       Event.payload["values_sha256"].astext.label("approved_digest"))
                .where(Event.task_id == Task.id, Event.kind == "approved", Event.user_id.is_not(None))
                .order_by(Event.id).limit(1).lateral())
    recognized_at = (select(func.min(TaskStatusHistory.changed_at)).where(
        TaskStatusHistory.task_id == Task.id,
        TaskStatusHistory.from_status == TaskStatus.recognizing.value,
        TaskStatusHistory.to_status == TaskStatus.needs_review.value,
    ).scalar_subquery())
    ready_at = (select(func.min(AssignmentDraftRevision.created_at)).where(
        AssignmentDraftRevision.assignment_draft_id == AssignmentDraft.id,
        AssignmentDraftRevision.status == "ready_for_review",
    ).scalar_subquery())
    source = Task.recognized[kad_import.SOURCE_KEY]
    preparation = Task.recognized[PREPARATION_KEY]
    query = (
        select(
            first.id.label("source_id"), initial.created_at.label("received_at"),
            Task.status, Task.scenario,
            case((Task.error == kad_import.CLOSED_NOTICE, "closed_notice"),
                 (Task.error.in_([kad_import.LEGACY_CASE_MESSAGE, kad_import.MISMATCH_MESSAGES["case missing"]]),
                  "unverified"),
                 (Task.error == kad_import.MISMATCH_MESSAGES["case"], "case"),
                 (Task.error.in_([kad_import.ACT_DATE_MISMATCH, kad_import.ACT_DATE_CAPTION_UNVERIFIED]),
                  "date")).label("mismatch"),
            source["selectionReason"].astext.label("selection"),
            preparation["reason"].astext.label("reason"),
            preparation["state"].astext.label("preparation"),
            recognized_at.label("recognized_at"), approval.c.approved_at, approval.c.approved_digest,
            case((approval.c.approved_at.is_not(None), Task.recognized)).label("evidence"),
            case((approval.c.approved_at.is_not(None), Task.values)).label("submitted"),
            AssignmentDraft.status.label("assignment_status"), ready_at.label("ready_at"),
        )
        .select_from(first)
        .join(initial, initial.id == first.task_id)
        .join(KadSourceRun, KadSourceRun.source_identity_sha256 == first.source_identity_sha256)
        .join(Task, Task.id == KadSourceRun.task_id)
        .outerjoin(approval, true())
        .outerjoin(AssignmentDraft, AssignmentDraft.source_task_id == Task.id)
        .where(first.generation == 1, initial.created_at >= func.now() - timedelta(days=days),
               initial.created_at <= func.now())
        .order_by(first.id, KadSourceRun.generation)
        .execution_options(yield_per=25)
    )
    return db.execute(query)


def _edits(run) -> list[str] | None:
    """Compare the first signed-off values to a fresh rendering of stored OCR."""
    if (not run.recognized_at or not isinstance(run.submitted, dict)
            or not isinstance(run.evidence, dict) or run.scenario not in ("entity_review", "person_card")
            or tasks.values_digest(run.submitted) != run.approved_digest):
        return None
    original = SimpleNamespace(scenario=run.scenario, recognized=run.evidence, values={})
    try:
        rows = fields.review_fields(original)
        if not rows or any(not isinstance(run.submitted.get(row.attr), str)
                           or not isinstance(run.evidence.get(row.attr), dict)
                           or "value" not in run.evidence[row.attr]
                           or (row.choices and row.value and row.value not in dict(row.choices))
                           for row in rows):
            return None
        return [row.title for row in rows if row.value.strip() != run.submitted[row.attr].strip()]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        # A partial legacy snapshot cannot establish a zero-correction review.
        return None


def _pending_reason(run) -> str:
    if run.status in (TaskStatus.new, TaskStatus.recognizing):
        return "В очереди или на распознавании"
    if run.status == TaskStatus.failed:
        if run.mismatch == "closed_notice":
            return "Закрытое заседание, нужен полный акт"
        if run.mismatch == "unverified":
            return "Номер дела не подтверждён"
        if run.mismatch == "case":
            return "Не совпал номер дела"
        if run.mismatch == "date":
            return "Дата или заголовок не подтверждены"
        return "Обработка остановлена"
    if run.status == TaskStatus.rejected:
        return "Отклонено сотрудником"
    if run.status == TaskStatus.duplicate or run.reason == "possible_duplicate":
        return "Возможное совпадение с карточкой"
    if run.reason in ("debtor_role_uncertain", "field_role_uncertain"):
        return "Неясно, кому принадлежат данные"
    if run.reason in ("required_fields_uncertain", "person_inn_uncertain", "case_uncertain",
                      "date_uncertain", "field_uncertain", "display_name_too_long"):
        return "Неполные или спорные реквизиты"
    if run.preparation == "prepared":
        return "Черновик ждёт подтверждения"
    if run.scenario == "entity_review":
        return "Проверка организации или ИП"
    return "Проверка судебного акта"


def _duration(seconds: float) -> str:
    if seconds < 1:
        return "Менее 1 с"
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{minutes} мин {seconds} с" if minutes else f"{seconds} с"


def _summarize(runs) -> dict:
    counts, reasons, changes = Counter(), Counter(), Counter()
    times = {"До распознавания": [], "До подтверждения данных": [], "До готовности назначения": []}
    for _, group in groupby(runs, key=lambda row: row.source_id):
        attempts = list(group)
        first = attempts[0]
        counts["total"] += 1
        counts["reruns"] += len(attempts) - 1
        if first.selection in (kad_import.OFFICE_INSPECTION, "only_visible_document", "unique_act_date"):
            counts["automatic"] += 1
        elif first.selection in ("employee_selected_visible_document", kad_import.PDF_DATE_CHECK,
                                kad_import.STORED_PDF_DATE_CHECK):
            counts["manual"] += 1
        else:
            counts["selection_unknown"] += 1

        recognized = min((row.recognized_at for row in attempts if row.recognized_at), default=None)
        review = min((row for row in attempts if row.approved_at), key=lambda row: row.approved_at, default=None)
        ready = min((row.ready_at for row in attempts if row.ready_at), default=None)
        if any(row.assignment_status == "ready_for_review" for row in attempts):
            counts["ready_now"] += 1
        if any(row.assignment_status for row in attempts):
            counts["drafts"] += 1
        if recognized:
            counts["recognized"] += 1
        if ready:
            counts["ready"] += 1
        if review:
            counts["reviewed"] += 1
            edits = _edits(review)
            if edits is None:
                counts["unmeasured"] += 1
            elif edits:
                counts["edited"] += 1
                counts["fields_changed"] += len(edits)
                changes.update(edits)
            else:
                counts["unchanged"] += 1
        else:
            reasons[_pending_reason(attempts[-1])] += 1

        for samples, end in zip(times.values(), (recognized, review and review.approved_at, ready), strict=True):
            if end and end >= first.received_at:
                samples.append((end - first.received_at).total_seconds())

    counts["compared"] = counts["edited"] + counts["unchanged"]
    counts["pending"] = counts["total"] - counts["reviewed"]
    return {
        "counts": counts,
        "times": [(label, _duration(median(samples)) if samples else "—", len(samples))
                  for label, samples in times.items()],
        "reasons": reasons.most_common(),
        "changes": changes.most_common(),
    }


def office_metrics(db: Session, days: int) -> dict:
    return _summarize(_runs(db, days))
