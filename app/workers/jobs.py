"""Фоновые задания. Выполняются в процессе воркера, не в веб-процессе."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import time
from urllib.parse import urljoin

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from sro_robot.config import _read_private_env
from sro_robot.core.deepseek import DeepSeek, DeepSeekError, DeepSeekUnavailable, ENGINE
from sro_robot.documents import get_profile
from sro_robot.core.ocr import OcrBudget
from sro_robot.core.models import DebtorCard
from sro_robot.core.person_attributes import keep_registration
from sro_robot.core.native_tesseract import configure_native_tesseract
from sro_robot.platform import SroClient
from sro_robot.platform.client import interrupted_navigation
from sro_robot.platform.errors import SroError
from sro_robot.scenarios import get_scenario

from .. import training
from ..db.base import engine, session_scope
from ..db.models import Task, TaskStatus, User
from ..db.schema import require_current_schema_revision
from ..services.kad_import import SOURCE_KEY, check_case
from ..services import runner
from ..services import leases
from ..services import tasks as task_service
from ..services import auth as auth_service
from ..services import assignments, person_submission, sro_person_preview
from ..services.sro_account_lock import SroAccountBusy, sro_account_lease
from ..services.browser_gate import DbReviewGate
from ..services.fields import card_of
from ..settings import settings

logger = logging.getLogger(__name__)


class SroJobExecutionError(RuntimeError):
    """Safe RQ failure marker; the external operation result may be unknown."""


class WorkerSchemaUnavailable(RuntimeError):
    """A job was withheld because the runtime database is not at the exact head."""


def _require_current_worker_schema(task_id: int) -> None:
    try:
        with engine.connect() as connection:
            require_current_schema_revision(connection)
    except Exception as exc:
        logger.error(
            "Worker job withheld because database schema is unavailable task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )
        raise WorkerSchemaUnavailable("Worker database schema is not current") from None


def _office_deepseek(budget: OcrBudget) -> DeepSeek:
    key_path = os.environ.get("DEEPSEEK_API_KEY_FILE")
    try:
        key = (_read_private_env(Path(key_path)) or "").strip() if key_path else ""
    except (ValueError, OSError):
        key = ""
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise DeepSeekError("credential_unavailable")
    return DeepSeek(key, budget)


def _recognize_document(profile, path, budget, *, kad_source: dict | None):
    limits = dict(max_pdf_pages=settings.ocr_max_pdf_pages,
                  max_image_pixels=settings.ocr_max_image_pixels,
                  max_tiff_frames=settings.ocr_max_tiff_frames)
    expected_case = kad_source.get("caseNumber") if isinstance(kad_source, dict) else None
    kad_dates = ()
    if expected_case:
        selected = next((item for item in kad_source.get("candidates", [])
                         if item.get("url") == kad_source.get("selectedUrl")), {})
        kad_dates = tuple(filter(None, (kad_source.get("actDate"), selected.get("actDate"))))
    try:
        card = _office_deepseek(budget).parse(
            path, **limits, expected_kad_case=expected_case, kad_dates=kad_dates,
        )
    except DeepSeekUnavailable as exc:
        logger.warning("DeepSeek recognition unavailable reason=%s; using local recognition", exc)
    except DeepSeekError as exc:
        logger.error("DeepSeek recognition rejected reason=%s", exc)
        raise
    else:
        check_case(kad_source, card)
        card.recognition_engine = ENGINE
        return card
    card = profile.parse(
        path, **limits, budget=budget, appointment_caption=True, expected_kad_case=expected_case,
    )
    if isinstance(card, DebtorCard):
        keep_registration(card, card.address.source_excerpt)
    card.recognition_engine = "local_fallback"
    return card


def recognize_training(task_id: int) -> None:
    if task_id <= training.OFFSET:
        raise ValueError("Invalid training task")
    with training.workspace():
        _recognize(task_id, training.session)


def recognize(task_id: int) -> None:
    _require_current_worker_schema(task_id)
    _recognize(task_id, session_scope)


def _recognize(task_id, open_session):
    claim = None
    lease_mode = settings.ocr_task_leases_enabled
    content_hash = None
    try:
        with open_session() as db:
            task = db.get(Task, task_id)
            if task is None:
                return
            if lease_mode:
                claim = leases.claim_ocr(db, task_id)
                if claim is None:
                    return
            else:
                if not task_service.claim_unleased_task(db, task):
                    return
            kad_source = (task.recognized or {}).get(SOURCE_KEY)
            intake_actor = getattr(task, "assignee_id", None)
            path = task.document.stored_path
            content_hash = task.document.content_hash
            profile_name = task.profile
    except Exception as exc:
        logger.error(
            "Document recognition claim or setup failed task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )
        return

    try:
        profile = get_profile(profile_name)
        task_service.validate_stored_document_file(path, content_hash)
        ocr_budget = OcrBudget(
            deadline_seconds=settings.ocr_deadline_seconds,
            pdfinfo_timeout_seconds=settings.ocr_pdfinfo_timeout_seconds,
            pdftext_timeout_seconds=settings.ocr_pdftext_timeout_seconds,
            tesseract_timeout_seconds=settings.ocr_tesseract_timeout_seconds,
        )
        if hasattr(ocr_budget, "allow_native_tesseract"):
            # Pure text-layer PDFs need no model preflight.
            # The shared budget selects once immediately before real OCR.
            ocr_budget.allow_native_tesseract = True
        else:
            # A long-lived dev worker may still hold an older budget class.
            configure_native_tesseract()
        card = _recognize_document(
            profile, path, ocr_budget,
            kad_source=kad_source,
        )
        check_case(kad_source, card)
    except Exception as exc:
        logger.error(
            "Document recognition failed task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )
        try:
            with open_session() as db:
                task = db.get(Task, task_id)
                if task is not None:
                    if lease_mode:
                        if claim is None:
                            return
                        if not leases.fail_ocr(
                            db, claim, type(exc).__name__,
                            employee_message=getattr(exc, "employee_message", None),
                        ):
                            logger.warning(
                                "Ignored stale OCR failure task_id=%s attempt=%s generation=%s",
                                task_id,
                                claim.attempt,
                                claim.generation,
                            )
                    else:
                        failed = task_service.fail(
                            db, task, getattr(exc, "employee_message", None)
                            or f"Document recognition failed ({type(exc).__name__})"
                        )
                        if not failed:
                            logger.warning(
                                "Ignored stale document recognition failure task_id=%s",
                                task_id,
                            )
        except Exception as persist_exc:
            logger.error(
                "Document recognition failure persistence failed task_id=%s error_type=%s",
                task_id,
                type(persist_exc).__name__,
            )
        return

    try:
        recognized_saved = False
        with open_session() as db:
            task = db.get(Task, task_id)
            if task is not None and claim is None:
                if not task_service.save_recognized(db, task, card):
                    logger.warning(
                        "Discarded stale OCR result task_id=%s",
                        task_id,
                    )
                else:
                    recognized_saved = True
            elif task is not None and not leases.complete_ocr(db, claim, card):
                logger.warning(
                    "Discarded stale OCR result task_id=%s attempt=%s generation=%s",
                    task_id,
                    claim.attempt,
                    claim.generation,
                )
            elif task is not None:
                recognized_saved = True
    except Exception as exc:
        # The commit may have succeeded even if its acknowledgement was lost.
        # Never turn a result-persistence error into a parse failure or retry state.
        logger.error(
            "Document recognition result persistence failed task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )
        return

    if recognized_saved and not training.active():
        if kad_source and type(intake_actor) is int and person_submission.enabled():
            from ..services import kad_review
            from .queues import _enqueue, sro_preview_queue, QueueUnavailable
            try:
                _enqueue(sro_preview_queue, kad_review.lookup, task_id, intake_actor)
            except QueueUnavailable:
                logger.warning("Read-only duplicate check could not be queued")
        try:
            _resolve_and_enqueue_mixed_preview(task_id)
        except Exception as exc:
            # OCR is already committed. The batch intent remains durable and
            # is reconciled separately; never relabel a good parse as failed.
            logger.error(
                "Mixed preview delivery uncertain task_id=%s error_type=%s",
                task_id, type(exc).__name__,
            )


def _resolve_and_enqueue_mixed_preview(task_id: int) -> None:
    """Resolve a pending batch intent after committed OCR, then queue safely.

    The intent is durable before Redis delivery. A missing acknowledgement is
    handled by batch replay reconciliation; the task claim prevents a second
    external Add after a worker began the first attempt.
    """
    from ..services import batch_actions
    from .queues import enqueue_sro_form_preview

    with session_scope() as db:
        task = db.get(Task, task_id)
        if task is None:
            return
        admitted = batch_actions.resolve_prepare_intent(db, task)
    if admitted is None:
        return
    admitted_task_id, actor_id = admitted
    enqueue_sro_form_preview(admitted_task_id, actor_id)


def write_to_sro(task_id: int, live: bool = False, force: bool = False,
                 preview: bool = True, user_id: int | None = None) -> None:
    _require_current_worker_schema(task_id)
    if settings.sro_recognition_only and live:
        raise SroJobExecutionError("SRO write is disabled in recognition-only mode")
    try:
        with session_scope() as db:
            task = db.get(Task, task_id)
            if task is None:
                return
            try:
                runner.run_task(db, task, live=live, force=force, preview=preview, user_id=user_id)
            except runner.NotApproved as exc:
                task_service.log(db, task, "not_approved", str(exc), user_id)
    except Exception as exc:
        # RQ stores uncaught exception messages and tracebacks in Redis. Do not
        # let driver/platform errors there disclose credentials or document data.
        # A failed job is not permission to retry: a future external write may
        # have crossed its side-effect boundary before the failure was observed.
        logger.error(
            "SRO job failed; outcome requires reconciliation task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )
        raise SroJobExecutionError(
            "SRO job failed; outcome requires read-only reconciliation before retry"
        ) from None


def preparation_error_text(exc: Exception) -> str:
    """Operator-facing preparation failure without credentials or document text."""
    fallback = "Подготовка формы не завершилась; проверьте состояние перед повтором"
    if type(exc).__name__ == "Error" and (
        "Executable doesn't exist" in str(exc) or "Failed to launch" in str(exc)
    ):
        return "Не удалось открыть окно СРО: браузер робота не найден."
    if not isinstance(exc, SroError):
        return fallback
    text = " ".join(str(exc).split())
    lowered = text.casefold()
    if (
        not text
        or len(text) > 240
        or "://" in text
        or "sro_" in lowered
        or "password" in lowered
    ):
        return fallback
    return text


def _existing_submission_target(client, scenario, card, *, firm: bool, direct: bool) -> tuple[str | None, dict | None]:
    """Resolve duplicates while Add is disarmed. Only search may be repeated."""
    for attempt in range(2):
        try:
            if not firm:
                return sro_person_preview.existing_target(client, card, before_add=True), None
            report = scenario.preflight(client, card, direct=True)
            break
        except (BrowserError, SroError) as exc:
            if not direct or not (interrupted_navigation(exc)
                                  or isinstance(exc, SroError) and exc.code == "search_interrupted"):
                raise
            if client.registry_match_seen is True:
                code = "firm_card_possible_duplicate" if firm else "person_card_possible_duplicate"
                raise SroError("Interrupted verification of a registry match", code=code) from exc
            if attempt:
                code = "firm_lookup_invalid" if firm else "person_lookup_timeout"
                raise SroError("Registry lookup interrupted", code=code) from exc
            time.sleep(0.5)
    if not report.ok:
        raise SroError("Firm search was incomplete", code="firm_lookup_invalid")
    if not report.duplicates and not report.duplicate_identity_confirmed and report.firm_identity is None:
        return None, None
    if len(report.duplicates) != 1 or not isinstance(report.firm_identity, dict):
        raise SroError("Ambiguous firm identity", code="firm_card_possible_duplicate")
    registry = urljoin(client.cfg.base_url, scenario.list_path)
    target = urljoin(registry, report.duplicates[0].card_url)
    if not task_service._verified_direct_firm_url(target) or report.firm_identity.get("url") != target:
        raise SroError("Invalid firm registry target", code="firm_lookup_invalid")
    return target, report.firm_identity


def _prepare_sro_form_locked(task_id: int, user_id: int, *, open_sro_form: bool = False,
                             blank_request: str | None = None, submission: str | None = None) -> None:
    """Prepare a reviewed card in its admitted preview or submission mode.

    Durable previews publish the screenshot only after the fresh blank form has
    been read back and closed. Only a separate live submission may authorize Save.
    """
    external_state = None
    external_session_id = None
    claimed = False
    owned_add_claimed = False
    test_mode = settings.sro_existing_card_test_mode
    durable_preview = False
    try:
        with session_scope() as db:
            task = db.get(Task, task_id)
            if task is not None and submission:
                task_service.lock_task_for_update(db, task)
            resuming = bool(task is not None and submission and person_submission.resume_pending(task))
            if (
                task is None
                or (task.status != TaskStatus.writing and not (
                    resuming or (open_sro_form and task_service.person_window_in_progress(task))))
                or not task.dry_run
                or (not resuming and task.browser_decision not in
                    (("open_sro_form",) if open_sro_form else ("", "retry")))
                or task.scenario not in ("person_card", "entity_review")
            ):
                return
            destination = getattr(task, "preview_destination", None) or {}
            direct_firm = bool(submission and task.scenario == "entity_review"
                               and destination.get("mode") == "direct")
            if submission != destination.get("submission") or (submission and (
                    open_sro_form or not person_submission.enabled() or task.approved_by_id != user_id
                    or task.preview_mode != "live_session")):
                return
            durable_preview = getattr(task, "preview_mode", "live_session") == "durable_closed"
            if open_sro_form and (durable_preview or test_mode or settings.sro_recognition_only
                                  or not getattr(settings, "sro_local_person_window", False)
                                  or task.approved_by_id != user_id
                                  or task_service.person_blank_request(task) != blank_request):
                return
            if settings.sro_recognition_only and (
                not settings.sro_manual_preview_enabled or durable_preview
            ):
                return
            if durable_preview and getattr(task, "preview_purpose", "") != "new_record_review":
                return
            if not durable_preview and task.scenario != "person_card" and not direct_firm:
                return
            if not durable_preview and not task_service.approval_matches(db, task):
                logger.warning("SRO form preview withheld task_id=%s reason=approval_mismatch", task_id)
                return
            scenario = get_scenario(task.scenario)
            if durable_preview and not getattr(scenario, "supports_prepare", False):
                return
            card = card_of(task)
            if direct_firm and (card.entity_kind.value != "legal_entity" or test_mode
                                or task.owned_add_state != "not_started"
                                or any(key in destination for key in (
                                    "add_started", "form", "resume", "prepare_address", "address_write",
                                    "native_address_preview", "address_receipt", "prior_address_attempt"))):
                return
            if (not durable_preview and not direct_firm and not test_mode and not settings.sro_recognition_only
                    and (blockers := scenario.live_save_blockers(card))):
                task.error = blockers[0]
                db.commit()
                return
            missing = (
                scenario.validate_prepare(card) if durable_preview
                else scenario.validate(card)
            )
            if missing:
                task.error = "Заполните обязательные поля перед подготовкой формы СРО"
                db.commit()
                return
            active_external = auth_service.active_external_state(
                db, user_id, settings.secret_key
            )
            if active_external is None:
                if submission and destination.get("mode") == "direct":
                    task_service.fail_sro_preview(db, task, user_id, failure_code="external_session_expired")
                    return
                task.error = "Сессия СРО истекла или отсутствует; войдите в приложение снова"
                db.commit()
                return
            external_session_id, external_state = active_external
            actor = db.get(User, user_id)
            principal = actor.sro_login.strip() if actor is not None and actor.sro_login else ""
            if not principal:
                raise RuntimeError("verified SRO account identity is missing")
            save_options = {"open_sro_form": True} if open_sro_form else {}
            if blank_request:
                save_options["blank_request"] = blank_request
            did_claim = (person_submission.claim_resume(db, task, user_id, submission) if resuming
                         else task_service.claim_sro_preview(db, task, user_id, **save_options))
            if not did_claim:
                return
            claimed = True
            destination = getattr(task, "preview_destination", None) or {}
            prepare_address = destination.get("prepare_address") is True
            if submission and (
                    time.time() >= destination["expires"]
                    or (scenario.save_blockers(card_of(task)) if direct_firm
                        else scenario.submission_blockers(card_of(task)))
                    or destination.get("address_write") == "unknown"
                    or (prepare_address and (
                        resuming or destination.get("mode") != "manual" or destination.get("form")
                        or destination.get("resume") or destination.get("address_write")
                        or destination.get("address_receipt") or destination.get("prior_address_attempt")
                        or not person_submission.prepare_address_on_create(task, card_of(task))))
                    or (destination.get("native_address_preview") is True
                        and not (resuming and person_submission.native_address_preview_allowed(task)))
                    or (destination.get("address_write") == "requested"
                        and not (resuming and person_submission.address_only_save_allowed(task)))
                    or (destination.get("prior_address_attempt") and not (
                        resuming and destination.get("mode") == "manual"
                        and destination.get("address_kind") == "registration"
                        and destination.get("address_write") in ("requested", "started", "verified")
                        and destination.get("native_address_preview") is True
                        and card_of(task).address_kind.value == "actual"))
                    or (destination.get("address_write") == "started"
                        and not (resuming and destination.get("address_review_only") is True
                                 and destination.get("native_address_preview") is True
                                 and person_submission.native_address_preview_allowed(task)))
                    or ((destination.get("address_write") == "verified")
                        != bool(destination.get("address_receipt")))
                    or not person_submission.matches(db, task, actor, submission, external_session_id)):
                task_service.fail_sro_preview(db, task, user_id)
                return
            fresh = open_sro_form and bool(blank_request)
            if (open_sro_form and (not fresh or task_service.person_window_debtor_id(task))
                    and assignments.person_window_bound_card(db, task, lock=True) is None):
                task_service.fail_sro_preview(db, task, user_id, failure_code="person_window_local_card_changed")
                return
            # The row lock refreshes task values. Build the browser input from
            # that locked approval snapshot, not the pre-claim ORM contents.
            card = card_of(task)
            if (task.scenario not in ("person_card", "entity_review")
                    or (direct_firm and card.entity_kind.value != "legal_entity")
                    or (durable_preview and not getattr(scenario, "supports_prepare", False))
                    or (scenario.validate_prepare(card) if durable_preview
                        else scenario.validate(card))):
                raise RuntimeError("claimed SRO preview input is invalid")

        client = SroClient(
            dry_run=True,
            prepare_only=True,
            session_state=external_state,
            operator_save_enabled=False,
            owned_add_required=durable_preview or open_sro_form or bool(submission),
        )
        try:
            with client:
                if open_sro_form:
                    existing_url = None if fresh else sro_person_preview.existing_target(client, card)
                    target = existing_url or sro_person_preview.new_target(client, card, scenario, fresh=fresh)
                    with session_scope() as db:
                        current = db.get(Task, task_id)
                        task_service.complete_person_window_target(
                            db, current, user_id, target, blank=existing_url is None,
                            blank_request=blank_request,
                        )
                    return
                if submission:
                    existing, identity = _existing_submission_target(
                        client, scenario, card, firm=direct_firm, direct=destination.get("mode") == "direct",
                    )
                    if direct_firm and not existing and destination.get("lookup_only"):
                        raise SroError("No company to link", code="firm_lookup_changed")
                    if existing:
                        with session_scope() as db:
                            current = db.get(Task, task_id, with_for_update=True)
                            session = auth_service.active_external_state(db, user_id, settings.secret_key)
                            if (not session or session[0] != external_session_id
                                    or current.browser_decision != "preparing" or not person_submission.matches(
                                    db, current, db.get(User, user_id), submission, external_session_id)):
                                raise RuntimeError("Debtor identity changed during lookup")
                            dest = current.preview_destination
                            if direct_firm:
                                debtor = assignments.firm_submission_card(db, current)
                                result = assignments.firm_comparison(debtor, identity) if debtor else "conflict"
                                if result == "conflict":
                                    raise SroError("Invalid company evidence", code="firm_lookup_invalid")
                                accepted = dest.get("confirm_digest")
                                if accepted and (not dest.get("lookup_only")
                                                 or accepted != task_service.values_digest(identity)):
                                    raise SroError("Changed company evidence", code="firm_lookup_changed")
                                if result == "confirm" and not accepted:
                                    task_service.fail_sro_preview(db, current, user_id, failure_code="firm_name_choice")
                                    current.preview_destination = {**dest, "pending_firm": identity}
                                    return
                                dest = {**dest, "firm_identity": identity, "firm_confirmed": bool(accepted)}
                            current.preview_destination = {**dest, "existing": existing}
                            current.browser_decision = "existing_found"
                            current.error = ""
                            if not resuming:
                                task_service.transition_task_status(current, TaskStatus.awaiting_preview)
                        return
                elif durable_preview or not test_mode:
                    report = (
                        scenario.preflight(client, card, allow_partial=True)
                        if durable_preview else scenario.preflight(client, card)
                    )
                    if report.duplicates:
                        registry = "firm" if task.scenario == "entity_review" else "person"
                        code = (
                            f"{registry}_card_exists" if report.duplicate_identity_confirmed
                            else f"{registry}_card_possible_duplicate"
                        )
                        raise SroError("SRO registry match found", code=code)
                if durable_preview:
                    with session_scope() as db:
                        current = db.get(Task, task_id)
                        if (current is None or not task_service.claim_owned_sro_add(
                                db, current, user_id, principal)):
                            raise RuntimeError("owned SRO Add claim was refused")
                    owned_add_claimed = True
                    if task.scenario == "entity_review":
                        client.arm_owned_firm_add()
                    else:
                        client.arm_owned_person_add()
                    def record_owned_add(record_url: str, baseline: dict[str, str]) -> None:
                        with session_scope() as db:
                            current = db.get(Task, task_id)
                            if (current is None or not task_service.complete_owned_sro_add(
                                    db, current, user_id, principal, record_url, baseline)):
                                raise RuntimeError("owned SRO Add receipt was not recorded")
                    result = scenario.run(client, card, on_add=record_owned_add)
                    if not owned_add_claimed:
                        raise RuntimeError("owned SRO Add was not claimed")
                    with session_scope() as db:
                        current = db.get(Task, task_id)
                        if current is None or current.owned_add_state != "bound":
                            raise RuntimeError("owned SRO Add receipt is missing")
                        bound_url = current.owned_draft_url
                        bound_baseline = dict(current.owned_baseline or {})
                    scenario.verify_owned_blank_after_close(
                        client, bound_url, bound_baseline,
                    )
                elif direct_firm:
                    gate = person_submission.FirmSubmissionGate(task_id, user_id, submission, client)
                    def claim_firm_add() -> None:
                        nonlocal owned_add_claimed
                        gate.claim_direct_add()
                        owned_add_claimed = True
                        client.arm_owned_firm_add()

                    result = scenario.run(client, card, gate=gate, before_add=claim_firm_add,
                                          on_add=gate.record_new_form, direct=True)
                elif submission:
                    gate = person_submission.SubmissionGate(task_id, user_id, submission, client)
                    if resuming:
                        address_options = {}
                        if destination.get("prior_address_attempt"):
                            # The explicit correction belongs only to this SRO submission.
                            card.address_kind.value = destination["address_kind"]
                        if destination.get("address_write") == "requested":
                            address_options["save_address_only"] = True
                        elif destination.get("address_write") == "verified":
                            address_options["saved_address_receipt"] = destination["address_receipt"]
                        elif destination.get("address_write") == "started":
                            address_options["address_review_only"] = True
                        result = scenario.run(
                            client, card, gate=gate, submission=True,
                            resume_record_url=destination["form"],
                            native_address_preview=destination.get("native_address_preview") is True,
                            **address_options,
                        )
                    else:
                        if destination.get("mode") == "direct":
                            gate.claim_direct_add()
                        client.arm_owned_person_add()
                        result = scenario.run(
                            client, card, gate=gate, submission=True,
                            on_submission_form=gate.record_new_form,
                            **({"direct_save": True} if destination.get("mode") == "direct" else {}),
                            **({"prepare_address": True} if prepare_address else {}),
                        )
                else:
                    gate = DbReviewGate(task_id, user_id=user_id)
                    result = scenario.run(client, card, gate=gate)
            if submission and prepare_address:
                # The Add client cannot bind a resumed form. Keep the same account
                # lease, but use a fresh guarded client for the persisted GUID.
                form = gate.bound_address_form
                if not form or result.saved:
                    raise RuntimeError("Address preparation requires a committed blank")
                with SroClient(dry_run=True, prepare_only=True, session_state=external_state,
                               operator_save_enabled=False, owned_add_required=True) as resumed_client:
                    gate = person_submission.SubmissionGate(task_id, user_id, submission, resumed_client)
                    result = scenario.run(
                        resumed_client, card, gate=gate, submission=True, resume_record_url=form,
                        native_address_preview=True, save_address_only=True,
                    )
        finally:
            # Drop the worker's decrypted copy as soon as the ephemeral browser closes.
            external_state = None
        if not result.ok or (direct_firm and not result.saved):
            raise RuntimeError("SRO card outcome was not verified")
        if durable_preview and result.saved:
            raise RuntimeError("durable preparation unexpectedly saved a record")
        with session_scope() as db:
            task = db.get(Task, task_id)
            if task is None:
                raise RuntimeError("SRO card task disappeared")
            if durable_preview:
                task_service.begin_durable_sro_preview(
                    db, task, result.screenshots, user_id,
                    destination_snapshot=(
                        result.destination_snapshot if task.scenario == "entity_review" else None
                    ),
                )
            elif not task_service.complete_sro_preview(db, task, result, user_id):
                raise RuntimeError("SRO card outcome could not be recorded")
    except Exception as exc:
        # Never requeue an uncertain Save. Durable save_started survives a
        # crash, and failure handling requires read-only reconciliation.
        failure_code = getattr(exc, "code", None) if isinstance(exc, SroError) else None
        if failure_code not in task_service.SRO_PREVIEW_FAILURE_MESSAGES:
            failure_code = None
        try:
            with session_scope() as db:
                if external_session_id is not None and failure_code == "external_session_expired":
                    auth_service.expire_external_login_session(
                        db, user_id, external_session_id
                    )
                task = db.get(Task, task_id)
                if task is not None and claimed and submission:
                    task_service.lock_task_for_update(db, task)
                    claimed = (task.preview_destination or {}).get("submission") == submission
                if task is not None and claimed and open_sro_form:
                    task_service.lock_task_for_update(db, task)
                    claimed = (task_service.person_blank_request(task) == blank_request
                               and task.browser_decision == "opening_sro_form")
                if task is not None and claimed:
                    if owned_add_claimed:
                        task_service.fail_owned_sro_add(db, task, user_id)
                    if failure_code:
                        task_service.fail_sro_preview(db, task, user_id, failure_code=failure_code)
                    else:
                        task_service.fail_sro_preview(db, task, user_id)
        except Exception as persist_exc:
            logger.error(
                "SRO form preparation failure state could not be stored task_id=%s error_type=%s",
                task_id,
                type(persist_exc).__name__,
            )
        logger.error(
            "SRO form preparation failed task_id=%s error_type=%s failure_code=%s",
            task_id,
            type(exc).__name__,
            failure_code or "unclassified",
        )
        raise SroJobExecutionError(
            "SRO form preparation failed; read-only reconciliation is required"
        ) from None


class _CommittedSaveGate:
    """Return Save only inside a worker that has committed the one-shot claim."""

    def ask(self, screenshots: list[str]) -> str:
        if not screenshots:
            raise RuntimeError("fresh SRO form has no screenshot")
        return "save"


def _save_prepared_sro_form_locked(task_id: int, user_id: int, expected_token: str) -> None:
    """Rebuild an approved durable preview, then perform one employee-requested Save.

    The one-shot database marker is committed before opening SRO. A crash or
    ambiguous external response leaves the task requiring read-only
    reconciliation; this job never retries the Save.
    """
    external_state = None
    external_session_id = None
    claimed = False
    try:
        with session_scope() as db:
            task = db.get(Task, task_id)
            if (
                task is None
                or task.status != TaskStatus.awaiting_preview
                or getattr(task, "preview_mode", "live_session") != "durable_closed"
                or getattr(task, "preview_purpose", "") != "new_record_review"
                or not getattr(task, "preview_save_enabled", False)
                or task.browser_decision != "save_requested"
                or task.scenario != "entity_review"
            ):
                return
            active_external = auth_service.active_external_state(
                db, user_id, settings.secret_key
            )
            if active_external is None:
                # No external operation has begun; keep the durable request for
                # explicit session recovery instead of fabricating a Save result.
                logger.warning(
                    "Durable SRO Save withheld task_id=%s reason=no_external_session", task_id
                )
                return
            external_session_id, external_state = active_external
            actor = db.get(User, user_id)
            principal = actor.sro_login.strip() if actor is not None and actor.sro_login else ""
            if not principal:
                return
            scenario = get_scenario(task.scenario)
            if not getattr(scenario, "supports_prepare", False):
                return
            card = card_of(task)
            blockers = list(scenario.validate(card))
            save_blockers = getattr(scenario, "save_blockers", None)
            if callable(save_blockers):
                blockers.extend(save_blockers(card))
            if blockers:
                logger.warning(
                    "Durable SRO Save withheld task_id=%s reason=required_fields_or_mapping_missing",
                    task_id,
                )
                return
            if not task_service.claim_durable_sro_save(db, task, user_id, expected_token):
                return
            claimed = True
            card = card_of(task)
            expected_destination = dict(task.preview_destination or {})
            owned_record_url = task.owned_draft_url
            expected_baseline = dict(task.owned_baseline or {})
            if task.owned_add_state != "bound" or not owned_record_url or not expected_baseline:
                raise RuntimeError("owned SRO draft receipt is missing")

        client = SroClient(
            dry_run=True,
            prepare_only=True,
            session_state=external_state,
            operator_save_enabled=True,
            owned_add_required=True,
        )
        try:
            with client:
                report = scenario.preflight(
                    client, card,
                    owned_record_url=owned_record_url,
                    expected_baseline=expected_baseline,
                )
                if report.duplicates:
                    code = "firm_card_exists" if report.duplicate_identity_confirmed else "firm_card_possible_duplicate"
                    raise SroError("SRO registry match found", code=code)
                result = scenario.run(
                    client, card, gate=_CommittedSaveGate(),
                    owned_record_url=owned_record_url,
                    expected_baseline=expected_baseline,
                    expected_destination=expected_destination,
                )
        finally:
            external_state = None
        if not (result.ok and result.saved):
            raise RuntimeError("SRO Save result was not verified")
        with session_scope() as db:
            task = db.get(Task, task_id)
            if task is None or not task_service.complete_sro_preview(db, task, result, user_id):
                raise RuntimeError("SRO Save receipt could not be recorded")
    except Exception as exc:
        failure_code = getattr(exc, "code", None) if isinstance(exc, SroError) else None
        if failure_code not in task_service.SRO_PREVIEW_FAILURE_MESSAGES:
            failure_code = None
        try:
            with session_scope() as db:
                if (external_session_id is not None and isinstance(exc, SroError)
                        and exc.code == "external_session_expired"):
                    auth_service.expire_external_login_session(
                        db, user_id, external_session_id
                    )
                task = db.get(Task, task_id)
                if task is not None and claimed:
                    # The durable save_started marker cannot be cleared by a
                    # failure, even if a local step appears to have failed.
                    task_service.fail_sro_preview(db, task, user_id)
        except Exception as persist_exc:
            logger.error(
                "SRO Save uncertainty could not be stored task_id=%s error_type=%s",
                task_id, type(persist_exc).__name__,
            )
        logger.error(
            "SRO Save failed task_id=%s error_type=%s failure_code=%s",
            task_id, type(exc).__name__, failure_code or "unclassified",
        )
        raise SroJobExecutionError(
            "SRO Save outcome requires read-only reconciliation before any retry"
        ) from None


def prepare_sro_form(task_id: int, user_id: int, save_reviewed: bool = False) -> None:
    """Prepare screenshots. Retired direct-save jobs cannot open a browser."""
    if not save_reviewed:
        _run_sro_preview(task_id, user_id, open_sro_form=False)


def open_person_window(task_id: int, user_id: int, blank_request: str | None = None) -> None:
    """Open the filled form on the local desktop for the reviewing employee."""
    _run_sro_preview(task_id, user_id, open_sro_form=True, blank_request=blank_request)


def submit_person(task_id: int, user_id: int, nonce: str) -> None:
    if nonce and person_submission.enabled():
        _run_sro_preview(task_id, user_id, open_sro_form=False, submission=nonce)


def _run_sro_preview(task_id: int, user_id: int, *, open_sro_form: bool, blank_request: str | None = None,
                     submission: str | None = None) -> None:
    _require_current_worker_schema(task_id)
    try:
        with sro_account_lease(user_id, shared=not (open_sro_form or submission)):
            if submission:
                _prepare_sro_form_locked(task_id, user_id, submission=submission)
            elif open_sro_form:
                _prepare_sro_form_locked(task_id, user_id, open_sro_form=True, blank_request=blank_request)
            else:
                _prepare_sro_form_locked(task_id, user_id)
    except SroAccountBusy:
        # No task claim or external Add occurred; replay can safely redeliver.
        if submission:
            with session_scope() as db:
                task = db.get(Task, task_id, with_for_update=True)
                if (task and person_submission.can_redeliver(task, user_id)
                        and task.preview_destination["submission"] == submission):
                    task.error = "СРОАрбитр занят. Повторите доставку команды после завершения другого задания."
        if open_sro_form:
            with session_scope() as db:
                task = db.get(Task, task_id)
                if task is not None:
                    task_service.lock_task_for_update(db, task)
                    if (task_service.person_window_in_progress(task) and task.browser_decision == "open_sro_form"
                            and task.approved_by_id == user_id
                            and task_service.person_blank_request(task) == blank_request):
                        task.error = "СРОАрбитр уже используется вашим заданием. Повторите доставку после его завершения."
        logger.warning("SRO preview waiting for account gate task_id=%s", task_id)
        raise SroJobExecutionError("SRO preview account is busy; redelivery required") from None
    except SroJobExecutionError:
        raise
    except Exception as exc:
        logger.error(
            "SRO preview account gate failed task_id=%s error_type=%s",
            task_id, type(exc).__name__,
        )
        raise SroJobExecutionError("SRO preview account gate unavailable") from None


def save_prepared_sro_form(task_id: int, user_id: int, expected_token: str) -> None:
    """Serialize Save against same-account previews and other Saves."""
    _require_current_worker_schema(task_id)
    if settings.sro_recognition_only:
        raise SroJobExecutionError("SRO Save is disabled in recognition-only mode")
    try:
        with sro_account_lease(user_id, shared=False):
            _save_prepared_sro_form_locked(task_id, user_id, expected_token)
    except SroAccountBusy:
        # The durable save_requested state remains unconsumed. A reconciled
        # redelivery may try again; no external Save attempt was made.
        logger.warning("SRO Save waiting for account gate task_id=%s", task_id)
        raise SroJobExecutionError("SRO Save account is busy; redelivery required") from None
    except SroJobExecutionError:
        raise
    except Exception as exc:
        logger.error(
            "SRO Save account gate failed task_id=%s error_type=%s",
            task_id, type(exc).__name__,
        )
        raise SroJobExecutionError("SRO Save account gate unavailable") from None


def _refresh_owned_sro_preview_locked(task_id: int, user_id: int, request_id: str) -> None:
    """Refresh the screenshot of one already-owned technical blank GUID."""
    external_state = None
    external_session_id = None
    claimed = False
    try:
        with session_scope() as db:
            task = db.get(Task, task_id)
            if (
                task is None or task.status != TaskStatus.awaiting_preview
                or task.preview_mode != "durable_closed"
                or task.preview_purpose != "new_record_review"
                or task.preview_refresh_state != "requested"
                or task.owned_add_state != "bound"
                or task.scenario not in ("person_card", "entity_review")
            ):
                return
            active_external = auth_service.active_external_state(
                db, user_id, settings.secret_key
            )
            if active_external is None:
                logger.warning(
                    "Owned SRO preview refresh withheld task_id=%s reason=no_external_session",
                    task_id,
                )
                return
            external_session_id, external_state = active_external
            if not task_service.claim_owned_preview_refresh(db, task, user_id, request_id):
                return
            claimed = True
            scenario = get_scenario(task.scenario)
            if not getattr(scenario, "supports_prepare", False):
                raise RuntimeError("owned SRO refresh scenario is unsupported")
            card = card_of(task)
            if scenario.validate_prepare(card):
                raise RuntimeError("owned SRO refresh identity is incomplete")
            owned_record_url = task.owned_draft_url
            expected_baseline = dict(task.owned_baseline or {})
            expected_destination = (
                dict(task.preview_destination or {}) if task.scenario == "entity_review"
                else None
            )
            if not owned_record_url or not expected_baseline:
                raise RuntimeError("owned SRO refresh receipt is incomplete")

        client = SroClient(
            dry_run=True, prepare_only=True, session_state=external_state,
            operator_save_enabled=False, owned_add_required=True,
        )
        try:
            with client:
                if task.scenario == "entity_review":
                    report = scenario.preflight(
                        client, card, allow_partial=True,
                        owned_record_url=owned_record_url,
                        expected_baseline=expected_baseline,
                    )
                else:
                    report = scenario.preflight(client, card, allow_partial=True)
                if report.duplicates:
                    raise SroError("SRO registry match found", code="owned_preview_duplicate")
                kwargs = {
                    "gate": None,
                    "owned_record_url": owned_record_url,
                    "expected_baseline": expected_baseline,
                }
                if expected_destination is not None:
                    kwargs["expected_destination"] = expected_destination
                result = scenario.run(client, card, **kwargs)
                if not result.ok or result.saved or not result.screenshots:
                    raise RuntimeError("owned SRO refresh did not close safely")
                scenario.verify_owned_blank_after_close(
                    client, owned_record_url, expected_baseline,
                )
        finally:
            external_state = None
        with session_scope() as db:
            task = db.get(Task, task_id)
            if task is None or not task_service.complete_owned_preview_refresh(
                db, task, user_id, result.screenshots,
                destination_snapshot=(
                    result.destination_snapshot if task.scenario == "entity_review" else None
                ),
            ):
                raise RuntimeError("owned SRO refresh snapshot was not stored")
    except Exception as exc:
        try:
            with session_scope() as db:
                if (external_session_id is not None and isinstance(exc, SroError)
                        and exc.code == "external_session_expired"):
                    auth_service.expire_external_login_session(
                        db, user_id, external_session_id,
                    )
                task = db.get(Task, task_id)
                if task is not None and claimed:
                    task_service.fail_owned_preview_refresh(db, task, user_id)
        except Exception as persist_exc:
            logger.error(
                "Owned SRO refresh failure could not be stored task_id=%s error_type=%s",
                task_id, type(persist_exc).__name__,
            )
        logger.error(
            "Owned SRO preview refresh failed task_id=%s error_type=%s",
            task_id, type(exc).__name__,
        )
        raise SroJobExecutionError(
            "Owned SRO preview refresh requires read-only reconciliation"
        ) from None


def refresh_owned_sro_preview(task_id: int, user_id: int, request_id: str) -> None:
    """Use a shared account gate; never create a second technical SRO draft."""
    _require_current_worker_schema(task_id)
    if settings.sro_recognition_only:
        raise SroJobExecutionError("SRO draft refresh is disabled in recognition-only mode")
    try:
        with sro_account_lease(user_id, shared=True):
            _refresh_owned_sro_preview_locked(task_id, user_id, request_id)
    except SroAccountBusy:
        logger.warning("Owned SRO refresh waiting for account gate task_id=%s", task_id)
        raise SroJobExecutionError("Owned SRO refresh account is busy; redelivery required") from None
    except SroJobExecutionError:
        raise
    except Exception as exc:
        logger.error(
            "Owned SRO refresh account gate failed task_id=%s error_type=%s",
            task_id, type(exc).__name__,
        )
        raise SroJobExecutionError("Owned SRO refresh account gate unavailable") from None
