"""PostgreSQL-backed ownership and fencing for retryable local OCR jobs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import uuid

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from ..db.models import JobOutbox, OcrRetryRun, Task, TaskLease, TaskStatus
from . import tasks as task_service
from .ocr_provenance import ocr_worker_task_eligibility

OCR_JOB_KIND = "ocr"
OCR_JOB_TIMEOUT_SECONDS = 600
OCR_LEASE_RECOVERY_GRACE_SECONDS = 300
OCR_LEASE_SECONDS = OCR_JOB_TIMEOUT_SECONDS + OCR_LEASE_RECOVERY_GRACE_SECONDS
OCR_MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class OcrClaim:
    task_id: int
    owner_token: str
    attempt: int
    generation: int
    lease_until: datetime


def claim_ocr(db: Session, task_id: int) -> OcrClaim | None:
    """Claim receipt-proven local upload or current KAD helper OCR work."""
    task = db.scalar(
        select(Task)
        .where(Task.id == task_id)
        .where(ocr_worker_task_eligibility())
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if task is None:
        return None
    if task.status not in (TaskStatus.new, TaskStatus.recognizing):
        return None

    now = db.scalar(select(func.clock_timestamp()))
    lease = db.scalar(
        select(TaskLease)
        .where(TaskLease.task_id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if lease is not None and lease.job_kind != OCR_JOB_KIND:
        return None
    if lease is not None and lease.lease_until > now:
        return None
    if task.status == TaskStatus.recognizing and lease is None:
        # Legacy recognizing tasks have no fenced owner and require reconciliation.
        return None

    previous_attempts = lease.attempt if lease is not None else 0
    if previous_attempts >= OCR_MAX_ATTEMPTS:
        task_service.transition_task_status(task, TaskStatus.failed)
        task.error = "OCR worker attempts exhausted; operator review required"
        if lease is not None:
            lease.lease_until = now
        task_service.log(
            db,
            task,
            "ocr_attempts_exhausted",
            "Лимит попыток локального распознавания исчерпан; требуется проверка оператора",
            payload={"attempts": previous_attempts},
        )
        db.flush()
        return None

    attempt = previous_attempts + 1
    generation = (lease.generation + 1) if lease is not None else 1
    owner_token = str(uuid.uuid4())
    lease_until = now + timedelta(seconds=OCR_LEASE_SECONDS)
    if lease is None:
        lease = TaskLease(
            task_id=task_id,
            owner_token=owner_token,
            job_kind=OCR_JOB_KIND,
            attempt=attempt,
            generation=generation,
            lease_until=lease_until,
        )
        db.add(lease)
    else:
        lease.owner_token = owner_token
        lease.attempt = attempt
        lease.generation = generation
        lease.lease_until = lease_until
    task_service.transition_task_status(task, TaskStatus.recognizing)
    task.error = ""
    task_service.log(
        db,
        task,
        "ocr_claimed",
        "Локальное распознавание захвачено воркером",
        payload={"attempt": attempt, "generation": generation},
    )
    db.flush()
    return OcrClaim(task_id, owner_token, attempt, generation, lease_until)


def _locked_current_claim(db: Session, claim: OcrClaim) -> tuple[Task, TaskLease] | None:
    task = db.scalar(
        select(Task)
        .where(Task.id == claim.task_id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if task is None:
        return None
    lease = db.scalar(
        select(TaskLease)
        .where(TaskLease.task_id == claim.task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if lease is None:
        return None
    now = db.scalar(select(func.clock_timestamp()))
    if (
        task.status != TaskStatus.recognizing
        or lease.job_kind != OCR_JOB_KIND
        or lease.owner_token != claim.owner_token
        or lease.attempt != claim.attempt
        or lease.generation != claim.generation
        or lease.lease_until <= now
    ):
        return None
    return task, lease


def complete_ocr(db: Session, claim: OcrClaim, card) -> bool:
    """Persist recognized facts only while this generation still owns the lease."""
    current = _locked_current_claim(db, claim)
    if current is None:
        return False
    task, lease = current
    if not task_service.save_recognized(db, task, card):
        return False
    lease.lease_until = db.scalar(select(func.clock_timestamp()))
    task_service.log(
        db,
        task,
        "ocr_claim_completed",
        "Результат распознавания сохранён владельцем актуальной аренды",
        payload={"attempt": claim.attempt, "generation": claim.generation},
    )
    db.flush()
    return True


def fail_ocr(
    db: Session,
    claim: OcrClaim,
    error_type: str,
    *,
    employee_message: str | None = None,
) -> bool:
    """Record terminal local OCR failure only for the current unexpired owner."""
    current = _locked_current_claim(db, claim)
    if current is None:
        return False
    task, lease = current
    task_service.fail(
        db, task, employee_message or f"Document recognition failed ({error_type})"
    )
    lease.lease_until = db.scalar(select(func.clock_timestamp()))
    task_service.log(
        db,
        task,
        "ocr_claim_failed",
        "Локальное распознавание завершилось ошибкой",
        payload={"attempt": claim.attempt, "generation": claim.generation},
    )
    db.flush()
    return True


def reconcilable_ocr_task_ids(db: Session, *, limit: int | None = None) -> list[int]:
    """Return oldest eligible local OCR tasks for bounded queue reconciliation."""
    if limit is not None and not 1 <= limit <= 1001:
        raise ValueError("OCR reconciliation query limit must be between 1 and 1001")
    now = db.scalar(select(func.clock_timestamp()))
    statement = _reconcilable(now).order_by(Task.created_at, Task.id)
    if limit is not None:
        statement = statement.limit(limit)
    return list(db.scalars(statement))


def _reconcilable(now):
    return (
        select(Task.id)
        .outerjoin(TaskLease, TaskLease.task_id == Task.id)
        .where(
            ocr_worker_task_eligibility(),
            or_(
                Task.status == TaskStatus.new,
                (Task.status == TaskStatus.recognizing)
                & (TaskLease.job_kind == OCR_JOB_KIND)
                & (TaskLease.lease_until <= now),
            ),
        )
    )


def recover_deliveries(db: Session, after_id: int = 0) -> int:
    """Reconcile one page of stranded, receipt-backed OCR work between RQ jobs."""
    from ..workers.queues import active_ocr_task_ids, enqueue_recognize
    from . import outbox

    # One scan per database. No task locks while checking or publishing to Redis.
    if not db.scalar(select(func.pg_try_advisory_xact_lock(74026, 1))):
        return after_id
    now = db.scalar(select(func.clock_timestamp()))
    receipt = or_(Task.intake_item_id.is_not(None),
                  exists(select(OcrRetryRun.id).where(OcrRetryRun.child_task_id == Task.id)))
    pending = db.execute(
        _reconcilable(now).add_columns(Task.status, JobOutbox.id)
        .outerjoin(JobOutbox, (JobOutbox.task_id == Task.id) & (JobOutbox.job_kind == OCR_JOB_KIND))
        .where(receipt, Task.id > after_id, Task.created_at <= now - timedelta(seconds=60),
               or_(TaskLease.task_id.is_(None),
                   (TaskLease.job_kind == OCR_JOB_KIND) & (TaskLease.lease_until <= now)),
               or_(JobOutbox.id.is_(None),
                   (JobOutbox.available_at <= now)
                   & (JobOutbox.lease_until.is_(None) | (JobOutbox.lease_until <= now))))
        .order_by(Task.id).limit(50)
    ).all()
    # A delivery can finish before the dispatcher clears its intent. Only
    # retire terminal/superseded deliveries; running tasks need their lease.
    obsolete = db.scalars(
        select(JobOutbox).join(Task, Task.id == JobOutbox.task_id)
        .where(JobOutbox.job_kind == OCR_JOB_KIND,
               Task.status.not_in((TaskStatus.new, TaskStatus.recognizing)),
               JobOutbox.available_at <= now,
               JobOutbox.lease_until.is_(None) | (JobOutbox.lease_until <= now))
        .order_by(JobOutbox.id).limit(50).with_for_update(of=JobOutbox, skip_locked=True)
    )
    for intent in obsolete:
        db.delete(intent)
    if not pending:
        return 0
    active = active_ocr_task_ids({row[0] for row in pending})
    intents = []
    for task_id, status, intent in pending:
        if intent is not None:
            intents.append(intent)
        # A lease can outlive the original outbox intent. claim_ocr checks the
        # current owner, generation and attempt limit again on delivery.
        if task_id not in active and (intent is None or status == TaskStatus.recognizing):
            enqueue_recognize(task_id)
            active.add(task_id)
    db.commit()
    for intent in intents:
        outbox.dispatch_intent(db, intent, active_ocr_ids=active)
    return pending[-1][0] if len(pending) == 50 else 0
