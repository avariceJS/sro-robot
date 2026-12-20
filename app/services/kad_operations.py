"""Shared identity and replay rules for employee-selected KAD source PDFs."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Literal

from sqlalchemy import and_, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, aliased, selectinload
from sro_robot.core.models import DebtorCard, card_from_fields

from ..db.models import (
    AssignmentDraft,
    DebtorCardDraft,
    IntakeOperation,
    IntakeSource,
    KadImportRequestReceipt,
    KadSourceRun,
    Task,
    TaskStatus,
)
from . import kad_import, tasks


class KadSourceConflict(ValueError):
    """A request changes its identity or has an ambiguous legacy history."""


@dataclass(frozen=True)
class KadImportDecision:
    operation: IntakeOperation
    task: Task | None
    is_new: bool
    source_identity_sha256: str
    generation: int
    parent_run_id: int | None
    parent_task_id: int | None
    request_receipt: KadImportRequestReceipt
    run_reason: Literal["changed_pdf", "requested_reprocess", "corrected_pdf_date"] | None = None


def source_identity(source: dict) -> str:
    """Identify the selected KAD PDF occurrence, never its case number or bytes."""
    material = (
        "sro-robot/kad-selected-pdf/v1\0"
        + source["cardUrl"]
        + "\0"
        + source["selectedUrl"]
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def latest_completed_run_clause():
    """Keep the current review visible until a later run of this PDF has finished."""
    newer = aliased(KadSourceRun)
    next_task = aliased(Task)
    return ~select(newer.id).join(next_task, next_task.id == newer.task_id).where(
        next_task.status.not_in((TaskStatus.new, TaskStatus.recognizing, TaskStatus.failed)),
        newer.source_identity_sha256 == KadSourceRun.source_identity_sha256,
        newer.generation > KadSourceRun.generation,
    ).exists()


REUSABLE_STATUSES = (TaskStatus.needs_review, TaskStatus.approved, TaskStatus.done)


def saved_acts(db: Session, user_id: int, number: str, act_date: str | None):
    """Offer only this employee's completed imports, never a docket-only replay."""
    receipt = KadImportRequestReceipt
    owned = select(receipt.request_hash).where(
        receipt.user_id == user_id, receipt.operation_id == Task.intake_operation_id,
    ).exists()
    # A newer pending or failed version also prevents reuse of an old PDF.
    newer = aliased(KadSourceRun)
    replaced = select(newer.id).where(
        newer.source_identity_sha256 == KadSourceRun.source_identity_sha256,
        newer.generation > KadSourceRun.generation,
    ).exists()
    query = (select(Task, KadSourceRun).join(KadSourceRun, KadSourceRun.task_id == Task.id)
             .options(selectinload(Task.document))
             .where(owned, Task.case_number == number,
                    Task.status.in_(REUSABLE_STATUSES), ~replaced)
             .order_by(Task.id.desc()).limit(10))
    for task, run in db.execute(query):
        prior = (task.recognized or {}).get(kad_import.SOURCE_KEY) or {}
        try:
            source = kad_import.validate_source(prior, allow_stored_pdf=True)
        except ValueError:
            continue
        if (source["caseNumber"] != number or source.get("actDate") != act_date
                or source_identity(source) != run.source_identity_sha256
                or run.operation_id != task.intake_operation_id
                or prior.get("sha256") != task.document.content_hash):
            continue
        selected = next(c for c in source["candidates"] if c["url"] == source["selectedUrl"])
        yield task, source, {"task": task.id, "label": selected["label"],
                             "date": act_date or selected.get("actDate")}


def newer_review_for_run(db: Session, task_id: int) -> int | None:
    newer = aliased(KadSourceRun)
    return db.scalar(
        select(newer.task_id)
        .select_from(KadSourceRun)
        .join(newer, and_(
            newer.source_identity_sha256 == KadSourceRun.source_identity_sha256,
            newer.generation > KadSourceRun.generation,
        ))
        .where(KadSourceRun.task_id == task_id)
        .order_by(newer.generation.desc())
        .limit(1)
    )


def previous_assignment_for_run(db: Session, task_id: int, case_number: str) -> int | None:
    """Find one reviewed debtor's assignment from an older version of this PDF."""
    earlier = aliased(KadSourceRun)
    matches = list(db.scalars(
        select(AssignmentDraft.id)
        .select_from(KadSourceRun)
        .join(earlier, and_(
            earlier.source_identity_sha256 == KadSourceRun.source_identity_sha256,
            earlier.generation < KadSourceRun.generation,
        ))
        .join(AssignmentDraft, AssignmentDraft.source_task_id == earlier.task_id)
        .join(DebtorCardDraft, DebtorCardDraft.id == AssignmentDraft.debtor_card_id)
        .where(
            KadSourceRun.task_id == task_id,
            AssignmentDraft.source_role == "debtor",
            AssignmentDraft.case_number == case_number,
            or_(
                DebtorCardDraft.source_task_id == earlier.task_id,
                AssignmentDraft.values.contains({"_office_handoff": True}),
            ),
            DebtorCardDraft.preparation_state == "reviewed",
        )
        .limit(2)
    ))
    return matches[0] if len(matches) == 1 else None


def kad_request_hash(request_key: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{48}", request_key or ""):
        raise KadSourceConflict("Некорректный ключ приёма")
    return hashlib.sha256(bytes.fromhex(request_key)).hexdigest()


def _task_for_operation(db: Session, operation_id: int) -> Task:
    linked = list(db.scalars(
        select(Task).where(Task.intake_operation_id == operation_id).order_by(Task.id)
    ))
    if len(linked) != 1:
        raise KadSourceConflict("Не удалось однозначно восстановить задание этого источника")
    return linked[0]


def _legacy_runs(db: Session, source: dict) -> list[tuple[IntakeOperation, Task]]:
    source_json = Task.recognized["_kad_source_v1"]
    rows = db.execute(
        select(IntakeOperation, Task)
        .join(Task, Task.intake_operation_id == IntakeOperation.id)
        .where(
            source_json["cardUrl"].astext == source["cardUrl"],
            source_json["selectedUrl"].astext == source["selectedUrl"],
        )
        .order_by(Task.id)
    ).all()
    return list(rows)


def _assert_source_claim_matches(task: Task, source: dict) -> None:
    prior = (task.recognized or {}).get(kad_import.SOURCE_KEY)
    if not isinstance(prior, dict):
        raise KadSourceConflict("У выбранного PDF отсутствует подтверждённая история источника")
    if (
        prior.get("caseNumber") != source.get("caseNumber")
        or prior.get("actDate") != source.get("actDate")
    ):
        raise KadSourceConflict(
            "Для того же PDF указаны другие дело или дата акта. Сверьте выбранный документ."
        )
    if kad_import.requires_pdf_date_check(prior) != kad_import.requires_pdf_date_check(source):
        raise KadSourceConflict("Для выбранного PDF уже есть задание с другим способом сверки даты.")


def _inspection_replay(task: Task, source: dict, same_bytes: bool) -> bool:
    """Reconcile only an identical PDF. A new search never rewrites the original claim."""
    prior = (task.recognized or {}).get(kad_import.SOURCE_KEY) or {}
    if source.get("selectionReason") == kad_import.OFFICE_INSPECTION:
        if not same_bytes:
            raise KadSourceConflict(
                "Файл в КАД изменился. В параметрах поиска включите «Выбрать PDF вручную» и сверьте документ."
            )
        return prior.get("caseNumber") == source.get("caseNumber")
    if (not same_bytes or prior.get("selectionReason") != kad_import.OFFICE_INSPECTION
            or prior.get("caseNumber") != source.get("caseNumber") or not source.get("actDate")):
        return False
    # Check the immutable OCR fields, never an employee's possibly edited date.
    card = card_from_fields(DebtorCard, task.recognized)
    try:
        kad_import.check_case(source, card)
    except kad_import.KadDocumentMismatch:
        raise KadSourceConflict(
            "По этому PDF дата не подтверждена. Найдите дело без даты и сверьте исходный документ."
        ) from None
    return True


def stored_failure_source(task: Task) -> dict | None:
    """Only an unreviewed KAD intake that failed before producing fields."""
    if (task.status != TaskStatus.failed or getattr(task, "approved_by_id", None) is not None
            or getattr(task, "browser_decision", None) or getattr(task, "record_url", None)
            or getattr(task, "values", None)):
        return None
    recognized = task.recognized or {}
    source = recognized.get(kad_import.SOURCE_KEY)
    if set(recognized) != {kad_import.SOURCE_KEY} or not isinstance(source, dict):
        return None
    document = task.document
    item = task.intake_item
    if (document is None or item is None or item.source != IntakeSource.kad
            or item.document_id != document.id or source.get("sha256") != document.content_hash):
        return None
    try:
        return kad_import.validate_source(source, allow_stored_pdf=True)
    except ValueError:
        return None


def stored_date_retry_source(task: Task) -> dict | None:
    if task.status != TaskStatus.failed or task.error not in (
        kad_import.ACT_DATE_MISMATCH, kad_import.ACT_DATE_CAPTION_UNVERIFIED,
    ):
        return None
    validated = stored_failure_source(task)
    if not validated:
        return None
    if task.error == kad_import.ACT_DATE_CAPTION_UNVERIFIED and not kad_import.requires_pdf_date_check(validated):
        return None
    return validated if validated.get("actDate") else None


def _corrects_unrecognized_date_claim(task: Task, source: dict) -> bool:
    recognized = task.recognized or {}
    prior = recognized.get(kad_import.SOURCE_KEY)
    if (task.status != TaskStatus.failed or set(recognized) != {kad_import.SOURCE_KEY}
            or not isinstance(prior, dict) or prior.get("caseNumber") != source.get("caseNumber")):
        return False
    prior_check = kad_import.requires_pdf_date_check(prior)
    new_check = kad_import.requires_pdf_date_check(source)
    date_changed = prior.get("actDate") != source.get("actDate")
    if prior_check:
        return date_changed or not new_check
    # An ordinary import rejected by OCR for its chronology date can be
    # followed by an explicit first-page check of the printed date.
    return (
        new_check and date_changed and bool(prior.get("actDate"))
        and task.error == kad_import.ACT_DATE_MISMATCH
    )


def _lock_source(db: Session, identity: str) -> None:
    lock_id = int.from_bytes(bytes.fromhex(identity)[:8], "big", signed=True)
    db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})


def begin_import(
    db: Session,
    *,
    user_id: int,
    request_key: str,
    manifest_sha256: str,
    source: dict,
    reprocess: bool,
    correction_of: int | None = None,
) -> KadImportDecision:
    """Reserve a request and resolve its canonical selected-source run.

    Same-source, same-byte imports reuse the canonical task. Explicitly selected
    changed bytes create a linked source version, as does an explicit reprocess. The
    source-identity advisory lock serializes two employees arriving together.
    A failed date-check attempt can be superseded without changing its receipt.
    """
    if db.get_bind().dialect.name != "postgresql":
        raise RuntimeError("Cross-employee KAD operation identity requires PostgreSQL")
    if source.get("selectionReason") == kad_import.OFFICE_INSPECTION and reprocess and correction_of is None:
        raise KadSourceConflict("Для повторного разбора выберите документ вручную")
    identity = source_identity(source)
    metadata_sha256 = kad_import.source_digest(source)
    request_hash = kad_request_hash(request_key)
    request = db.execute(
        pg_insert(KadImportRequestReceipt)
        .values(
            request_hash=request_hash,
            user_id=user_id,
            manifest_sha256=manifest_sha256,
            source_metadata_sha256=metadata_sha256,
            source_metadata=source,
            reprocess=reprocess,
        )
        .on_conflict_do_nothing(index_elements=[KadImportRequestReceipt.request_hash])
        .returning(KadImportRequestReceipt.request_hash)
    ).scalar_one_or_none()
    if request is None:
        receipt = db.scalar(
            select(KadImportRequestReceipt)
            .where(KadImportRequestReceipt.request_hash == request_hash)
            .with_for_update()
        )
        if (
            receipt is None
            or receipt.user_id != user_id
            or receipt.manifest_sha256 != manifest_sha256
            or receipt.source_metadata_sha256 != metadata_sha256
            or receipt.reprocess != reprocess
            or receipt.operation_id is None
        ):
            raise KadSourceConflict("Ключ приёма уже связан с другим действием")
        operation = db.get(IntakeOperation, receipt.operation_id)
        if operation is None:
            raise KadSourceConflict("Операция предыдущего приёма недоступна")
        task = _task_for_operation(db, operation.id)
        run = db.scalar(select(KadSourceRun).where(KadSourceRun.operation_id == operation.id))
        if run is None:
            raise KadSourceConflict("Не найдена история запуска выбранного источника")
        parent_task_id = None
        if run.parent_run_id is not None:
            parent = db.get(KadSourceRun, run.parent_run_id)
            parent_task_id = parent.task_id if parent else None
        return KadImportDecision(
            operation, task, False, identity, run.generation, run.parent_run_id,
            parent_task_id, receipt,
        )

    # Preserve compatibility with KAD requests accepted before source-level
    # receipts existed. The old per-user form key remains replay-safe.
    legacy_request = db.scalar(
        select(IntakeOperation).where(
            IntakeOperation.user_id == user_id,
            IntakeOperation.idempotency_key == request_key,
        ).with_for_update()
    )
    if legacy_request is not None:
        if (
            legacy_request.manifest_sha256 != manifest_sha256
            or legacy_request.source_metadata_sha256 != metadata_sha256
        ):
            raise KadSourceConflict("Ключ приёма уже использован для другого PDF")
        task = _task_for_operation(db, legacy_request.id)
        source_value = (task.recognized or {}).get(kad_import.SOURCE_KEY) or {}
        if source_value.get("selectedUrl") != source["selectedUrl"]:
            raise KadSourceConflict("Ключ приёма относится к другому выбранному PDF")
        _assert_source_claim_matches(task, source)
        _lock_source(db, identity)
        run = db.scalar(select(KadSourceRun).where(KadSourceRun.operation_id == legacy_request.id))
        if run is None:
            prior = _legacy_runs(db, source)
            if len(prior) != 1 or prior[0][0].id != legacy_request.id:
                raise KadSourceConflict("История повторной обработки источника неоднозначна")
            run = KadSourceRun(
                source_identity_sha256=identity,
                generation=1,
                operation_id=legacy_request.id,
                task_id=task.id,
                parent_run_id=None,
                created_by_id=legacy_request.user_id,
            )
            db.add(run)
            db.flush()
        receipt = db.get(KadImportRequestReceipt, request_hash)
        receipt.operation_id = legacy_request.id
        return KadImportDecision(
            legacy_request, task, False, identity, run.generation, run.parent_run_id,
            None, receipt,
        )

    _lock_source(db, identity)
    runs = list(db.scalars(
        select(KadSourceRun)
        .where(KadSourceRun.source_identity_sha256 == identity)
        .order_by(KadSourceRun.generation.desc())
        .with_for_update()
    ))
    if not runs:
        legacy = _legacy_runs(db, source)
        if len(legacy) > 1:
            raise KadSourceConflict(
                "Для выбранного PDF уже есть несколько заданий без однозначной связи. "
                "Проверьте их перед новым запуском."
            )
        if legacy:
            prior_operation, prior_task = legacy[0]
            run = KadSourceRun(
                source_identity_sha256=identity,
                generation=1,
                operation_id=prior_operation.id,
                task_id=prior_task.id,
                parent_run_id=None,
                created_by_id=prior_operation.user_id,
            )
            db.add(run)
            db.flush()
            runs = [run]

    latest = runs[0] if runs else None
    latest_task = None
    corrected_date_check = False
    if latest is not None:
        latest_task = _task_for_operation(db, latest.operation_id)
        tasks.lock_task_for_update(db, latest_task)
        operation = db.get(IntakeOperation, latest.operation_id)
        if operation is None:
            raise KadSourceConflict("Операция выбранного PDF недоступна")
        replay = not reprocess and _inspection_replay(
            latest_task, source, operation.manifest_sha256 == manifest_sha256,
        )
        corrected_date_check = not replay and _corrects_unrecognized_date_claim(latest_task, source)
        if not replay and not corrected_date_check:
            _assert_source_claim_matches(latest_task, source)
    if latest is not None and not reprocess and not corrected_date_check:
        if operation.manifest_sha256 == manifest_sha256:
            task = latest_task
            assert task is not None
            receipt = db.get(KadImportRequestReceipt, request_hash)
            receipt.operation_id = operation.id
            return KadImportDecision(
                operation, task, False, identity, latest.generation, latest.parent_run_id,
                None, receipt,
            )
        # KAD can regenerate a stamped PDF at the same selected URL. The employee
        # selected these actual bytes in a fresh request, so retain them as a new
        # linked version rather than discard them or overwrite the earlier file.
        # Existing request-key replay checks above still require exact bytes.

    caption_retry = (reprocess and source.get("selectionReason") == kad_import.STORED_PDF_DATE_CHECK
                     and latest_task is not None and latest_task.error == kad_import.ACT_DATE_CAPTION_UNVERIFIED)
    if correction_of is not None:
        prior = stored_failure_source(latest_task) if latest_task is not None else None
        repeat = (reprocess and prior and latest_task.error not in
                  (kad_import.ACT_DATE_MISMATCH, kad_import.ACT_DATE_CAPTION_UNVERIFIED)
                  and source == {**prior, "requestId": source["requestId"]})
        date_check = (corrected_date_check or caption_retry) and stored_date_retry_source(latest_task)
        if (not prior or latest_task.id != correction_of or not (repeat or date_check)
                or manifest_sha256 != tasks.intake_manifest("kad_browser", [latest_task.document.content_hash])):
            raise KadSourceConflict("Для этого PDF уже открыта другая проверка. Обновите задание.")

    if reprocess and latest is None:
        raise KadSourceConflict(
            "Для выбранного PDF ещё нет завершённого приёма; сначала запустите обычную обработку."
        )

    operation, created = tasks.begin_intake_operation(
        db,
        user_id=user_id,
        idempotency_key=request_key,
        manifest_sha256=manifest_sha256,
        source_metadata_sha256=metadata_sha256,
    )
    if not created:
        # A matching generic receipt can only be a pre-migration KAD request;
        # newer requests are handled by the request receipt above.
        task = _task_for_operation(db, operation.id)
        run = db.scalar(select(KadSourceRun).where(KadSourceRun.operation_id == operation.id))
        if run is None:
            raise KadSourceConflict("Не удалось восстановить повтор предыдущего запуска")
        receipt = db.get(KadImportRequestReceipt, request_hash)
        receipt.operation_id = operation.id
        return KadImportDecision(
            operation, task, False, identity, run.generation, run.parent_run_id,
            None, receipt,
        )

    run_reason = None
    if corrected_date_check:
        run_reason = "corrected_pdf_date"
    elif reprocess:
        run_reason = "requested_reprocess"
    elif latest is not None:
        run_reason = "changed_pdf"
    return KadImportDecision(
        operation,
        None,
        True,
        identity,
        latest.generation + 1 if latest is not None else 1,
        latest.id if latest is not None else None,
        latest.task_id if latest is not None else None,
        db.get(KadImportRequestReceipt, request_hash),
        run_reason,
    )


def complete_import(db: Session, decision: KadImportDecision, task: Task, user_id: int) -> None:
    if not decision.is_new or decision.request_receipt.operation_id is not None:
        raise RuntimeError("KAD import reservation is not awaiting task completion")
    decision.request_receipt.operation_id = decision.operation.id
    db.add(KadSourceRun(
        source_identity_sha256=decision.source_identity_sha256,
        generation=decision.generation,
        operation_id=decision.operation.id,
        task_id=task.id,
        parent_run_id=decision.parent_run_id,
        created_by_id=user_id,
    ))
    db.flush()


def receipt_operation(db: Session, user_id: int, request_key: str) -> IntakeOperation | None:
    request_hash = kad_request_hash(request_key)
    receipt = db.scalar(select(KadImportRequestReceipt).where(
        KadImportRequestReceipt.request_hash == request_hash,
        KadImportRequestReceipt.user_id == user_id,
    ))
    if receipt is None or receipt.operation_id is None:
        return None
    return db.get(IntakeOperation, receipt.operation_id)
