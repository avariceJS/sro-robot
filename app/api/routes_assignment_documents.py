"""Authenticated court document preparation for one internal assignment."""

from contextlib import ExitStack, contextmanager
import time
from typing import Annotated, Literal
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import quote
from zipfile import ZipFile

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from itsdangerous import BadData
from pdf2image.exceptions import PDFInfoNotInstalledError, PDFPageCountError
from playwright.sync_api import Error as BrowserError
from pydantic import BaseModel, Field
from sqlalchemy import func, literal, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from .. import training
from ..db.base import SessionLocal, get_session
from ..db.models import AssignmentDocument, AssignmentDraft, DebtorCardDraft, User
from sro_robot.core.validators import normalize_case_number
from sro_robot.platform import document_suggestions as journal
from sro_robot.platform.client import interrupted_navigation
from sro_robot.platform.assignment_print import (
    PRINT_FORMS, AssignmentPrintClient, AssignmentRegistryClient, PractitionerCardClient,
)
from sro_robot.platform.assignment_binding import (
    AssignmentBindingClient, ExistingAssignmentConflict, assignment_selector_fields, preferred_outgoing,
)
from sro_robot.platform.eligibility_print import EligibilityPrintClient
from sro_robot.platform.errors import SroError

from ..services import assignment_choices, assignments, assignment_documents as documents, auth
from ..services import assignment_submission as submission, person_submission
from ..services.sro_account_lock import SroAccountBusy, sro_account_lease
from ..services.assignment_catalog import canonical_act_date, resolve_practitioner
from ..services.assignments import lock_assignment_completion_source
from ..services.pdf_preview import render_pdf_preview
from ..settings import settings
from ..web.templates import templates
from .deps import current_user, require_form_employee
from .params import DatabaseId

router = APIRouter(prefix="/assignments/{assignment_id}/documents", tags=["internal-work"])
_preview_slots = BoundedSemaphore(2)
_sro_print_slots = BoundedSemaphore(2)


class JournalSearch(BaseModel):
    employee: int = Field(strict=True, ge=1)
    version: int = Field(strict=True, ge=1)
    card_version: int = Field(strict=True, ge=1)
    direction: Literal["incoming", "outgoing"]
    query: str = Field(min_length=2, max_length=120)
    docket: str = Field(max_length=64)
    act_date: str = Field(max_length=32)
    tickets: list[Annotated[str, Field(min_length=1, max_length=2048)]] = Field(default_factory=list, max_length=5)


_journal_slots = BoundedSemaphore(3)


@router.post("/suggestions", name="assignment_document_suggestions")
def assignment_document_suggestions(
    assignment_id: DatabaseId, search: JournalSearch,
    user: User = Depends(current_user), db: Session = Depends(get_session),
):
    require_form_employee(search.employee, user.id)
    if training.active() or not person_submission.enabled():
        raise HTTPException(403, "Поиск документов СРОАрбитра отключён.")
    query = search.query.strip().removeprefix("№").strip()
    if len(query) < 2 or not query.isprintable() or len(set(search.tickets)) != len(search.tickets):
        raise HTTPException(422, "Введите не менее двух символов номера.")
    draft = _require_assignment(db, assignment_id)
    card = draft.debtor_card
    if (not card or draft.version != search.version or card.version != search.card_version
            or draft.values.get("_kad_prepared")):
        raise HTTPException(409, "Карточка изменилась. Обновите страницу назначения.")
    actor, login = user.id, user.sro_login
    session, state = _active_staff(db, actor, login)
    scope = (actor, draft, draft.version, search.direction, search.docket, search.act_date)
    ticket = assignment_choices.signer(*scope, search=[session, query])
    choice = assignment_choices.signer(*scope)
    selected = []
    if search.tickets:
        try:
            selected = [ticket.loads(t, max_age=600) for t in search.tickets]
        except BadData:
            raise HTTPException(409, "Повторите поиск документа.") from None
        aliases = ()
        if card.entity_kind == "legal_entity":
            try:
                identity = assignments.firm_registry_binding(db, card)
            except assignments.DraftNotReady:
                identity = None
            if identity:
                aliases = (identity["full_name"], identity["short_name"])
        owner = dict(debtor=card.display_name, inn=card.inn or "", docket=normalize_case_number(search.docket),
                     act_date=canonical_act_date(search.act_date) or "", firm_names=aliases,
                     sole_proprietor=card.entity_kind == "sole_proprietor")
    db.rollback()
    if not _journal_slots.acquire(blocking=False):
        raise HTTPException(503, "Поиск занят. Повторите через несколько секунд.")
    try:
        with sro_account_lease(actor, shared=True, wait_s=1):
            if selected:
                rows = journal.document_details(state, search.direction, selected, **owner)
            else:
                rows = journal.suggest_documents(state, search.direction, query)
    except SroAccountBusy:
        raise HTTPException(409, "Дождитесь завершения сохранения в СРОАрбитре.") from None
    except SroError as exc:
        raise HTTPException(409, str(exc)) from None
    except (BrowserError, OSError, ValueError, TypeError, KeyError):
        raise HTTPException(502, "Не удалось получить документы из СРОАрбитра.") from None
    finally:
        _journal_slots.release()
    if _active_staff(db, actor, login)[0] != session:
        raise HTTPException(409, "Сеанс СРОАрбитра изменился. Повторите поиск.")
    fresh = _require_assignment(db, assignment_id)
    if (fresh.version != search.version or not fresh.debtor_card
            or fresh.debtor_card.version != search.card_version):
        raise HTTPException(409, "Карточка изменилась. Обновите страницу назначения.")
    options = []
    for i, row in enumerate(rows):
        option = {key: row[key] for key in ("number", "registration", "date")}
        option["url"] = journal.document_url(row["guid"])
        if selected:
            reference = dict(selected[i], number=row["number"])
            can_choose = row["match"] in ("act", "verified", "incomplete")
            option.update(ticket=search.tickets[i], debtor=row["debtor"], match=row["match"],
                          token=choice.dumps(reference) if can_choose else "")
        else:
            option["ticket"] = ticket.dumps(row)
        options.append(option)
    return JSONResponse(dict(options=options, limited=len(rows) == 20), headers={"Cache-Control": "private, no-store"})


class SroFormSelection(BaseModel):
    kind: str = Field(max_length=32)
    scope: str = Field(min_length=64, max_length=64)
    version: str = Field(max_length=20)


class SroFormRequest(BaseModel):
    forms: list[SroFormSelection] = Field(min_length=1, max_length=2)
    employee: int | None = Field(default=None, strict=True, ge=1)


def _require_assignment(db: Session, assignment_id: int, *, lock: bool = False) -> AssignmentDraft:
    query = select(AssignmentDraft).where(AssignmentDraft.id == assignment_id)
    if lock:
        lock_assignment_completion_source(db, assignment_id, include_legacy=True)
        query = query.with_for_update()
    else:
        query = query.options(joinedload(AssignmentDraft.debtor_card))
    draft = db.scalar(query.execution_options(populate_existing=True))
    if draft is None:
        raise HTTPException(404, "Назначение не найдено")
    if lock and draft.debtor_card_id:
        db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.id == draft.debtor_card_id)
                  .with_for_update(read=True).execution_options(populate_existing=True))
        db.refresh(draft, ["debtor_card"])
    return draft


def _document_label(draft: AssignmentDraft, kind: str) -> str:
    label = documents.document_plan(draft).get(kind)
    if label is None:
        raise HTTPException(404, "Форма не входит в текущий комплект документов")
    return label


def _file(db: Session, assignment_id: int, kind: str) -> AssignmentDocument | None:
    return db.get(AssignmentDocument, (assignment_id, kind), populate_existing=True)


def _package_files(db: Session, assignment_id: int, plan: dict[str, str]) -> dict[str, AssignmentDocument]:
    return {file.kind: file for file in db.scalars(select(AssignmentDocument).where(
        AssignmentDocument.assignment_id == assignment_id,
        AssignmentDocument.kind.in_(plan),
    ))}


def _version(file: AssignmentDocument | None) -> str:
    return str(file.version) if file else "0"


def _require_current(db: Session, draft: AssignmentDraft, kind: str, scope: str, version: str, file) -> None:
    _document_label(draft, kind)
    if scope != documents.document_scope(draft, kind) or version != _version(file):
        raise HTTPException(409, "Назначение или файл изменились. Обновите страницу.")
    if missing := documents.package_missing(db, draft):
        raise HTTPException(409, "Проверьте данные назначения. " + " · ".join(missing))


def _commit(db: Session) -> None:
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        # A database diagnostic can contain private filenames and uploaded bytes.
        raise HTTPException(503, "Файл или отметку не удалось сохранить. Обновите страницу и проверьте состояние.") from None


def _attachment(content: bytes, mime: str, filename: str) -> Response:
    return Response(content, media_type=mime, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
        "Cache-Control": "private, no-store",
    })


def _detail_redirect(request: Request, assignment_id: int, kind: str) -> RedirectResponse:
    return RedirectResponse(str(request.url_for(
        "assignment_document_page", assignment_id=assignment_id, kind=kind,
    )), status_code=303)


def _pair_revision(draft, files):
    return submission.digest("assignment-pairs", draft.id, draft.version, {
        kind: (file.version, file.scope_digest) for kind, file in files.items() if kind != "consent"
    })


@router.get("", name="assignment_documents_page")
def assignment_documents_page(
    request: Request,
    assignment_id: DatabaseId,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    draft = _require_assignment(db, assignment_id)
    plan = documents.document_plan(draft)
    files = _package_files(db, assignment_id, plan)
    today = documents.office_date()
    rows = [(kind, label, documents.document_state(draft, kind, files.get(kind), today))
            for kind, label in plan.items()]
    originals = set(db.scalars(select(AssignmentDocument.kind).where(
        AssignmentDocument.assignment_id == assignment_id, AssignmentDocument.kind.in_(plan),
        func.length(AssignmentDocument.original_docx) > 0,
    )))
    forms = [(kind, label, state) for kind, label, state in rows if kind != "consent"]
    forms_current = all(state in {"pending", "reviewed"} for _, _, state in forms)
    consent = files.get("consent")
    missing = documents.package_missing(db, draft)
    upload_slots = [{
        "kind": kind, "label": label, "scope": documents.document_scope(draft, kind),
        "version": _version(files.get(kind)),
        "uploadUrl": str(request.url_for(
            "upload_assignment_document", assignment_id=assignment_id, kind=kind,
        )),
        "documentUrl": str(request.url_for(
            "assignment_document_page", assignment_id=assignment_id, kind=kind,
        )),
    } for kind, label in plan.items()] if not missing else []
    return templates.TemplateResponse(request, "assignment_documents.html", {
        "user": user, "draft": draft, "rows": rows, "missing": missing,
        "upload_slots": upload_slots,
        "files": files,
        "originals": originals,
        "pair_count": len(forms) if forms_current and not missing else 0,
        "pair_revision": _pair_revision(draft, files) if forms_current and not missing else None,
        "missing_originals": [label for kind, label, _ in forms if kind not in originals],
        "forms_ready": "consent" in plan and all(state == "reviewed" for kind, _, state in rows if kind != "consent"),
        "print_requested": "eligibility" in plan and not training.active() and submission.print_requested(db, assignment_id),
        "numbered_enabled": not training.active() and person_submission.enabled() and draft.status == "ready_for_review",
        "eligibility_scope": None if training.active() else next((slot["scope"] for slot in upload_slots if slot["kind"] == "eligibility"), None),
        "sro_slots": [] if training.active() else [
            slot for slot in upload_slots if slot["kind"] in PRINT_FORMS
            and (slot["kind"] not in files or files[slot["kind"]].scope_digest != slot["scope"])
        ],
        "consent_valid_through": consent.valid_through if consent else None,
        "reviewed_count": sum(state == "reviewed" for _, _, state in rows),
    })


@router.get("/progress", name="assignment_forms_progress")
def assignment_forms_progress(
    assignment_id: DatabaseId, employee: Annotated[int, Query(gt=0)], version: Annotated[int, Query(gt=0)],
    user: User = Depends(current_user), db: Session = Depends(get_session),
    card_version: Annotated[int | None, Query(gt=0)] = None,
):
    """Read only local receipts or slots for the verified revision. Never dispatch."""
    require_form_employee(employee, user.id)
    draft = _require_assignment(db, assignment_id)
    if training.active() or draft.version != version:
        raise HTTPException(409, "Назначение изменилось. Обновите комплект.")
    receipt = submission.assignment_receipts(db, [draft], user_id=user.id).get(assignment_id)
    if not receipt or not receipt["url"]:
        raise HTTPException(409, "Сверьте сохранение назначения в СРОАрбитре.")
    if card_version is not None:
        if (not draft.debtor_card or draft.debtor_card.version != card_version
                or receipt["state"] not in ("saved", "existing")
                or settings.sro_recognition_only or settings.sro_existing_card_test_mode):
            raise HTTPException(409, "Откройте актуальное назначение для сверки.")
        return JSONResponse({"result": receipt["state"], "url": receipt["url"]},
                            headers={"Cache-Control": "private, no-store"})
    forms = documents.document_plan(draft)
    forms.pop("consent", None)
    if receipt["state"] != "saved":
        forms.pop("eligibility", None)
    files = _package_files(db, assignment_id, forms)
    today = documents.office_date()
    received = [kind for kind in forms if documents.document_state(draft, kind, files.get(kind), today)
                in {"pending", "reviewed"}]
    return JSONResponse({"received": received, "total": len(forms)}, headers={"Cache-Control": "private, no-store"})


class RegistryCheck(BaseModel):
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")


@router.post("/registry-check", name="check_assignment_registry")
def check_assignment_registry(
    assignment_id: DatabaseId,
    selection: RegistryCheck,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    def checked_docket() -> str:
        if settings.sro_recognition_only or settings.sro_existing_card_test_mode:
            raise HTTPException(403, "Проверка реестра в этом режиме недоступна.")
        draft = _require_assignment(db, assignment_id, lock=True)
        try:
            prepared = documents.registry_preparation(db, draft)
        except documents.DocumentError as exc:
            raise HTTPException(409, str(exc)) from None
        if selection.scope != prepared.scope:
            raise HTTPException(409, "Данные назначения изменились. Обновите страницу.")
        return prepared.docket

    if not _sro_print_slots.acquire(blocking=False):
        raise HTTPException(503, "СРОАрбитр занят. Повторите проверку позже.")
    try:
        docket = checked_docket()
        external = auth.active_external_state(db, user.id, settings.secret_key)
        db.rollback()
        if external is None:
            raise HTTPException(401, "Войдите заново для подключения к СРОАрбитру.")
        try:
            with AssignmentRegistryClient(external[1]) as client:
                result = client.inspect_docket(docket)
        except (SroError, BrowserError, OSError) as exc:
            if isinstance(exc, SroError) and exc.code == "registry_timeout":
                raise HTTPException(504, "Реестр СРОАрбитра долго не отвечает. Повторите сверку позже.") from None
            raise HTTPException(502, "Не удалось проверить дело. Сверьте номер в реестре СРОАрбитра.") from None
        checked_docket()
        return JSONResponse({"result": result}, headers={"Cache-Control": "no-store"})
    finally:
        _sro_print_slots.release()


class BindingRequest(RegistryCheck):
    action: Literal["check", "submit"]
    token: str = Field(default="", max_length=75)
    court: int | None = Field(default=None, strict=True, ge=0, lt=19)
    incoming: int | None = Field(default=None, strict=True, ge=0, lt=19)
    outgoing: int | None = Field(default=None, strict=True, ge=0, lt=19)
    confirm_outgoing: bool = Field(default=False, strict=True)
    employee: int = Field(strict=True, ge=1)


class NumberedRequest(RegistryCheck):
    version: str = Field(pattern=r"^[0-9]{1,10}$")
    first: int = Field(strict=True, ge=1, le=999999999)
    copies: int = Field(strict=True, ge=1, le=50)
    employee: int | None = Field(default=None, strict=True, ge=1)


def _active_staff(db, user_id, login):
    staff = db.get(User, user_id, populate_existing=True)
    if (not person_submission.enabled() or not staff or not staff.is_active or not login.strip()
            or staff.sro_login != login):
        raise HTTPException(403, "Недоступно сохранение в СРОАрбитре.")
    external = auth.active_external_state(db, user_id, settings.secret_key)
    if not external:
        raise HTTPException(401, "Войдите заново для подключения к СРОАрбитру.")
    return external


@contextmanager
def _exclusive_sro(db, user):
    user_id, login = user.id, user.sro_login
    session_id, state = _active_staff(db, user_id, login)
    db.rollback()
    if not _sro_print_slots.acquire(blocking=False):
        raise HTTPException(503, "СРОАрбитр занят. Повторите позже.")
    try:
        def current():
            if _active_staff(db, user_id, login)[0] != session_id:
                raise HTTPException(409, "Сеанс СРОАрбитра изменился. Обновите страницу.")
        with sro_account_lease(user_id, shared=False, wait_s=3):
            yield user_id, session_id, state, current
    except SroAccountBusy:
        raise HTTPException(503, "Идёт другая операция СРОАрбитра. Дождитесь её завершения.") from None
    finally:
        _sro_print_slots.release()


@router.post("/bindings", name="assignment_bindings")
def assignment_bindings(
    assignment_id: DatabaseId,
    selection: BindingRequest,
    background: BackgroundTasks,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    require_form_employee(selection.employee, user.id)
    with _exclusive_sro(db, user) as (actor, session, state, current):
        added = saving = False
        # Leave time for the final readback within the employee request.
        retry_until = time.monotonic() + 160
        prepared_url = None
        review = draft = None

        def verified(address, *, confirmed_save):
            normal = draft.values.get("workflow_mode") == "normal"
            result = submission.record_readback(
                db, draft, actor, address, effect_scope, keys, bindings=bindings,
                collection_session=session if normal and saving and confirmed_save else None,
            )
            if confirmed_save and result != "saved":
                raise submission.ReconciliationRequired("Не удалось подтвердить сохранение назначения.")
            resume = normal and result == "saved" and not confirmed_save and selection.action == "check"
            db.commit()
            # Run after closing the binding browser and releasing its account lease.
            background.add_task(_collect_verified_forms, assignment_id, actor, session, selection.scope, address,
                                confirmed_save=confirmed_save, bindings=bindings, resume=resume)
            return {"result": result, "url": address}

        def snapshot():
            nonlocal draft
            draft = _require_assignment(db, assignment_id, lock=True)
            current()
            prepared = documents.registry_preparation(db, draft)
            if prepared.scope != selection.scope:
                raise documents.DocumentError("Данные назначения изменились. Обновите страницу.")
            return submission.snapshot(draft, prepared.docket, db=db)

        def check_snapshot():
            if snapshot() != data:
                raise documents.DocumentError("Изменились реквизиты назначения. Обновите страницу.")

        def retry_read(exc, browser):
            transient = (interrupted_navigation(exc) or isinstance(exc, (ConnectionError, TimeoutError))
                         or isinstance(exc, SroError) and exc.code in {"registry_timeout", "pending_readback", "search_interrupted"}
                         or isinstance(exc, BrowserError) and browser.interrupted_read is True)
            if not transient or browser.refused_read is True or time.monotonic() >= retry_until:
                return False
            db.rollback()
            time.sleep(0.5)
            check_snapshot()
            db.rollback()
            return True

        def choose(courts, linked, incoming, outgoing):
            nonlocal review
            if not selection.token and any(value is not None for value in (
                    selection.court, selection.incoming, selection.outgoing)):
                raise documents.DocumentError("Повторите выбор записей в СРОАрбитре.")
            preferred = preferred_outgoing(outgoing)
            clear = (len(courts) == 1 and len(incoming) <= 1 and len(preferred) == 1
                     and not (incoming and incoming[0].incomplete) and not preferred[0].incomplete)
            addresses = () if clear else client.court_addresses(courts)
            if selection.action == "check":
                check_snapshot()
                keys = submission.create_keys(assignment_id, data, preferred if clear else outgoing)
                # A reserved alternative cannot rule out a different document.
                submission.check_available(db, keys if clear or len(outgoing) == 1 else keys[:2])
                if clear:
                    review = {"result": "ready"}
                    return None
            if not selection.token and clear:
                return courts[0], incoming[0] if incoming else None, preferred[0]
            token = submission.choice_token(selection.scope, actor, session, courts + linked + incoming + outgoing, None,
                                            selection.token, addresses=addresses)
            if not selection.token:
                def rows(options, *, sent=False):
                    return [dict(url=b.review_url, number="" if b.registration_only else b.query,
                                 registration=b.registration, date=b.date, document_date=b.document_date,
                                 debtor=b.debtor, incomplete=b.incomplete,
                                 link_basis=("act" if b.act_match else "debtor") if sent else "") for b in options]

                review = {
                    "result": "choose", "token": token,
                    "courts": [b.review_url for b in courts] if len(courts) > 1 else [],
                    "addresses": addresses, "incoming": rows(incoming), "outgoing": rows(outgoing, sent=True),
                }
                return None

            def selected(options, index, label):
                if index is None and len(options) <= 1:
                    return options[0] if options else None
                if index is None or index >= len(options):
                    raise documents.DocumentError(f"Выберите {label}.")
                return options[index]

            court = selected(courts, selection.court, "запись суда")
            received = selected(incoming, selection.incoming, "входящий документ")
            sent = selected(outgoing, selection.outgoing, "исходящий документ")
            if received and received.registration_only and selection.incoming is None:
                raise documents.DocumentError("Подтвердите входящий документ по номеру регистрации.")
            if received and received.incomplete and selection.incoming is None:
                raise documents.DocumentError("Сверьте инициалы должника и выберите входящий документ.")
            if sent.incomplete and not selection.confirm_outgoing:
                raise documents.DocumentError("Подтвердите исходящий документ.")
            return court, received, sent

        try:
            data = snapshot()
            if selection.action == "check":
                if selection.token:
                    raise documents.DocumentError("Начните сверку заново без предыдущего выбора.")
                submission.begin_recheck(db, draft)
            db.rollback()
            with ExitStack() as browsers:
                try:
                    for attempt in range(2):
                        client = browsers.enter_context(AssignmentBindingClient(state))
                        try:
                            bindings = client.resolve(**data, choose=choose, recheck_choice=bool(selection.token))
                            break
                        except (BrowserError, SroError, OSError) as exc:
                            if (attempt or review is not None or client.registry_match_seen is True
                                    or not retry_read(exc, client)):
                                raise
                            browsers.close()
                except ExistingAssignmentConflict as exc:
                    check_snapshot()
                    submission.begin_recheck(db, draft)
                    return JSONResponse({"detail": str(exc), "url": exc.address}, status_code=409,
                                        headers={"X-Assignment-Outcome": "conflict", "Cache-Control": "no-store"})
                if bindings is None:
                    if review is None:
                        raise documents.DocumentError("Не удалось проверить связи назначения.")
                    return JSONResponse(review, headers={"Cache-Control": "no-store"})
                keys = submission.create_keys(assignment_id, data, bindings)
                effect_scope = submission.effect_scope(selection.scope, bindings)
                if client.candidate:
                    client.verify_saved(owned=client.candidate)
                    check_snapshot()
                    confirmed = submission.confirm_readback(db, keys, assignment_id, actor, effect_scope,
                                                            client.candidate)
                    return verified(client.candidate, confirmed_save=confirmed)
                if selection.action == "check":
                    check_snapshot()
                    submission.check_available(db, keys)
                    return {"result": "ready"}

                check_snapshot()
                prepared_url = submission.prepared_effect(db, keys, assignment_id, actor, effect_scope,
                                                          refresh=True)
                db.rollback()

                def authorize(step):
                    nonlocal added, saving
                    if step == "add" and not added and not prepared_url and not saving:
                        check_snapshot()
                        submission.claim(db, keys, "assignment", assignment_id, actor, effect_scope, bindings=bindings)
                        added = True
                        return True
                    if step == "save" and prepared_url and not saving:
                        check_snapshot()
                        submission.start_prepared_save(db, keys, assignment_id, actor, effect_scope, prepared_url)
                        saving = True
                        return True
                    return False

                def record_owned(url):
                    nonlocal prepared_url
                    # Keep the allocated ID even if the draft changed during Add.
                    submission.record_prepared(db, keys[0], assignment_id, actor, effect_scope, url)
                    prepared_url = url
                    check_snapshot()
                    db.rollback()

                def resume_blank():
                    client.prepare_owned(prepared_url)
                    check_snapshot()
                    submission.refresh_prepared_scope(db, keys, assignment_id, actor, effect_scope, prepared_url,
                                                      bindings=bindings)

                try:
                    if prepared_url:
                        resume_blank()
                    else:
                        client.prepare_new(authorize, on_owned=record_owned)
                except (BrowserError, SroError, OSError) as exc:
                    # Never repeat Add. Resume only a committed blank with the
                    # same identity, selected bindings and unchanged decision.
                    if not prepared_url or not retry_read(exc, client):
                        raise
                    browsers.close()
                    client = browsers.enter_context(AssignmentBindingClient(state))
                    if (client.resolve(**data, choose=choose, recheck_choice=bool(selection.token)) != bindings
                            or client.candidate):
                        raise SroError("Изменились связи назначения.")
                    check_snapshot()
                    if submission.prepared_effect(db, keys, assignment_id, actor, effect_scope,
                                                  refresh=True) != prepared_url:
                        raise submission.ReconciliationRequired("Сверьте назначение в СРОАрбитре.")
                    db.rollback()
                    resume_blank()

                try:
                    owned = client.save_prepared(authorize)
                except (BrowserError, OSError, SroError):
                    if not saving:
                        raise
                    # The durable Save claim was consumed. Only read the exact
                    # allocated record from a new session, never call Save again.
                    owned = prepared_url
                    check_snapshot()
                if not saving or owned != prepared_url:
                    raise SroError("Не подтверждён адрес назначения.")
                db.rollback()
            for attempt in range(2):
                reader = None
                try:
                    with AssignmentBindingClient(state) as reader:
                        if bindings != reader.resolve(**data):
                            raise SroError("Изменились связи назначения.")
                        if reader.candidate is None:
                            raise SroError("Назначение пока не видно в реестре.", code="pending_readback")
                        if reader.candidate != owned:
                            raise SroError("Не подтверждён адрес сохранённого назначения.")
                        reader.verify_saved(owned=owned)
                    break
                except (BrowserError, SroError, OSError) as exc:
                    if attempt or reader is None or not retry_read(exc, reader):
                        raise
            check_snapshot()
            submission.confirm(db, keys, "assignment", assignment_id, actor, effect_scope)
            return verified(owned, confirmed_save=True)
        except (SroError, BrowserError, OSError, documents.DocumentError, SQLAlchemyError, HTTPException) as exc:
            db.rollback()
            if isinstance(exc, submission.ReconciliationRequired):
                raise HTTPException(409, str(exc), headers={"X-Assignment-Outcome": "uncertain"}) from None
            if saving or (added and not prepared_url):
                raise HTTPException(409, "Результат не подтверждён. Нажмите «Сверить сохранение». "
                                    "Не создавайте назначение повторно.",
                                    headers={"X-Assignment-Outcome": "uncertain"}) from None
            if prepared_url and not isinstance(exc, (HTTPException, documents.DocumentError)):
                reason = str(exc) if isinstance(exc, SroError) else "Не удалось заполнить бланк."
                raise HTTPException(409, f"{reason} Сохранение не отправлено. Office сохранил ссылку на бланк.") from None
            if isinstance(exc, HTTPException):
                raise
            if isinstance(exc, (SroError, documents.DocumentError)):
                raise HTTPException(409, str(exc)) from None
            raise HTTPException(502, "Не удалось сверить назначение с СРОАрбитром.") from None


@router.post("/eligibility/print", name="receive_eligibility")
def receive_eligibility(
    assignment_id: DatabaseId,
    selection: NumberedRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    require_form_employee(selection.employee, user.id)
    if selection.first + selection.copies - 1 > 999999999:
        raise HTTPException(422, "Проверьте последний номер экземпляра.")
    with _exclusive_sro(db, user) as (actor, _, state, current):
        return _receive_eligibility(db, user, assignment_id, actor, state, current, selection.scope,
                                    selection.version, first=selection.first, copies=selection.copies)


def _receive_eligibility(db, user, assignment_id, actor, state, current, scope, version, *,
                         first=None, copies=None, registry_scope=None, form_versions=None, verified_address=None,
                         continuation=None):
    kind = "eligibility"
    keys = None
    dispatched = {}

    def checked_manager(*, dispatch=False, received=False):
        draft = _require_assignment(db, assignment_id, lock=True)
        current()
        if registry_scope is not None:
            if documents.registry_preparation(db, draft).scope != registry_scope:
                raise HTTPException(409, "Назначение изменилось.")
            receipt = submission.assignment_receipts(db, [draft]).get(assignment_id)
            if not verified_address or receipt != {"state": "saved", "url": verified_address}:
                raise HTTPException(409, "Сначала сверьте сохранение назначения в СРОАрбитре.")
            if continuation and keys is None and not submission.can_resume_collection(
                    db, draft, actor, *continuation, verified_address):
                raise HTTPException(409, "Завершите получение сведений вручную.")
            # Recheck under the draft lock, including immediately before and after the number claim.
            required = documents.document_plan(draft).keys() & PRINT_FORMS.keys()
            if not form_versions or required != form_versions.keys():
                raise HTTPException(409, "Изменился состав комплекта.")
            today = documents.office_date()
            for slot in required:
                attachment = _file(db, assignment_id, slot)
                state = documents.document_state(draft, slot, attachment, today)
                if not (state == "reviewed" or (state == "pending" and attachment.case_check == "matched")):
                    raise HTTPException(409, "Сначала сверьте выписку и сопроводительное письмо.")
                if _version(attachment) != form_versions[slot] and not (
                        received and state == "reviewed" and str(attachment.version - 1) == form_versions[slot]):
                    raise HTTPException(409, "Изменился состав комплекта.")
                if dispatch or received:
                    # Reviewing a file during printing increments its version without changing its source.
                    identity = (attachment.uploaded_at, attachment.filename, attachment.case_check,
                                sha256(attachment.pdf).digest(),
                                sha256(attachment.original_docx).digest() if attachment.original_docx is not None else None)
                    if dispatch:
                        dispatched[slot] = identity
                    elif dispatched.get(slot) != identity:
                        raise HTTPException(409, "Изменился состав комплекта.")
        file = _file(db, assignment_id, kind)
        _require_current(db, draft, kind, scope, version, file)
        if file and file.scope_digest == scope:
            raise HTTPException(409, "Сведения уже есть в комплекте.")
        manager = resolve_practitioner(draft.values.get("practitioner_reference", ""))
        if (draft.status != "ready_for_review" or draft.values.get("workflow_mode") != "normal"
                or not manager or not (manager.get("registry_number") or "").strip("0")
                or manager["name"] != draft.values.get("practitioner")):
            raise HTTPException(409, "Завершите назначение с проверенным управляющим.")
        return manager

    manager = checked_manager()
    if submission.print_requested(db, assignment_id):
        raise HTTPException(409, "Печать уже запрашивали. Сверьте результат в СРОАрбитре.")
    db.rollback()

    def authorize(number, count):
        nonlocal keys
        if registry_scope is not None:
            if count != 1 or not 1 <= number <= 999999999:
                return False
        elif (number, count) != (first, copies):
            return False
        if keys is not None or checked_manager() != manager:
            return False
        reserved = submission.print_keys(assignment_id, number, count)
        submission.claim(db, reserved, "eligibility", assignment_id, actor, scope)
        keys = reserved
        valid = checked_manager(dispatch=True) == manager
        db.rollback()
        return valid

    try:
        with EligibilityPrintClient(state) as client:
            filename, content = client.download_numbered(
                manager["name"], manager["registry_number"], first, copies,
                authorize, documents.MAX_FILE_BYTES,
            )
        db.rollback()
        if keys is None:
            raise SroError("Печать не подтверждена.")
        start = _start_upload(db, user, assignment_id, kind, scope, version, filename, content)
        if not start:
            raise documents.DocumentError("Состав комплекта изменился.")
        case_number, _, particulars = start
        prepared = documents.prepare_document(filename, content, kind, case_number, **particulars)
        if checked_manager(received=True) != manager:
            raise documents.DocumentError("Изменился управляющий.")
        submission.confirm(db, keys, "eligibility", assignment_id, actor, scope)
        _save_upload(db, actor, assignment_id, kind, scope, version, prepared)
        return {"result": "received"}
    except (SroError, BrowserError, OSError, documents.DocumentError, SQLAlchemyError, HTTPException) as exc:
        db.rollback()
        if keys is not None:
            raise HTTPException(409, "Проверьте комплект и результат печати в СРОАрбитре. "
                                "Не запрашивайте номера повторно. Если файла нет, загрузите его вручную.") from None
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, (SroError, documents.DocumentError)):
            raise HTTPException(409, str(exc)) from None
        raise HTTPException(502, "Не удалось открыть форму печати в СРОАрбитре.") from None


@router.post("/from-sro", name="receive_assignment_forms")
def receive_assignment_forms(
    assignment_id: DatabaseId,
    selection: SroFormRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    workday: bool = False,
):
    require_form_employee(selection.employee, user.id)
    kinds = {form.kind for form in selection.forms}
    if len(kinds) != len(selection.forms) or not kinds <= PRINT_FORMS.keys():
        raise HTTPException(422, "Выберите доступные формы из СРОАрбитр.")
    if not _sro_print_slots.acquire(blocking=False):
        raise HTTPException(503, "СРО-робот уже получает документы. Повторите через минуту.")
    try:
        draft = _require_assignment(db, assignment_id)
        docket = normalize_case_number(draft.case_number)
        if workday and db.scalar(select(AssignmentDraft.id).where(
            AssignmentDraft.case_number == draft.case_number, AssignmentDraft.id != assignment_id,
        ).limit(1)) is not None:
            raise HTTPException(409, "По этому делу есть несколько назначений. Откройте нужный комплект.")
        for form in selection.forms:
            file = _file(db, assignment_id, form.kind)
            _require_current(db, draft, form.kind, form.scope, form.version, file)
            if file and file.scope_digest == form.scope:
                raise HTTPException(409, "Файл уже есть в комплекте. Обновите страницу.")
        receipt = submission.assignment_receipts(db, [draft], user_id=user.id).get(assignment_id)
        if receipt and not receipt["url"]:
            raise HTTPException(409, "Сначала сверьте сохранение назначения в СРОАрбитре.")
        actor = user.id
        external = auth.active_external_state(db, actor, settings.secret_key)
        prepared = documents.registry_preparation(db, draft)
        data = submission.snapshot(draft, docket, db=db)
        db.rollback()
        if external is None:
            raise HTTPException(409, "Войдите в СРО-робот заново, чтобы подключить СРОАрбитр.")

        # A stored URL identifies the card, but not the current records behind its selectors.
        with AssignmentBindingClient(external[1]) as reader:
            bindings = reader.resolve(**data)
            address = reader.candidate
            if not bindings or not address or (receipt and address != receipt["url"]):
                raise HTTPException(409, "Не найдено проверенное назначение. Сверьте сохранение в СРОАрбитре.")
            reader.verify_saved(owned=address)
        scope = submission.effect_scope(prepared.scope, bindings)
        keys = submission.create_keys(assignment_id, data, bindings)

        def current():
            fresh = _require_assignment(db, assignment_id, lock=True)
            session = auth.active_external_state(db, actor, settings.secret_key)
            if not session or session[0] != external[0]:
                raise HTTPException(409, "Сеанс СРОАрбитра изменился. Войдите заново.")
            if (documents.registry_preparation(db, fresh).scope != prepared.scope
                    or submission.snapshot(fresh, docket, db=db) != data):
                raise HTTPException(409, "Назначение изменилось. Обновите комплект.")
            if receipt:
                submission.verify_readback(db, fresh, address, scope, keys, bindings=bindings)
            else:
                # A historical appointment may predate Office. Never bypass a conflicting claim.
                submission.check_available(db, keys)

        result, status = _receive_forms(db, user, assignment_id, docket, selection.forms, external[1],
                                        values=data["values"], bindings=bindings, verified_address=address,
                                        current=current)
        return JSONResponse(result, status_code=status)
    except (SroError, documents.DocumentError) as exc:
        raise HTTPException(409, str(exc)) from None
    except (BrowserError, OSError):
        raise HTTPException(502, "Не удалось сверить назначение в СРОАрбитре. Повторите получение форм позже.") from None
    finally:
        _sro_print_slots.release()


def _collect_verified_forms(assignment_id: int, actor: int, session: int, scope: str, address: str,
                            *, confirmed_save: bool = False, bindings=(), resume=False) -> None:
    """A historical match alone must never initiate numbered printing."""
    if training.active() or not address:
        return
    try:
        with SessionLocal() as db:
            user = db.get(User, actor)
            if not user or not user.is_active:
                return
            with _exclusive_sro(db, user) as (_, active_session, state, current):
                if active_session != session:
                    return
                draft = _require_assignment(db, assignment_id, lock=True)
                prepared = documents.registry_preparation(db, draft)
                if prepared.scope != scope:
                    return
                plan = documents.document_plan(draft)
                eligibility = None
                if (confirmed_save or resume) and "eligibility" in plan and _file(db, assignment_id, "eligibility") is None:
                    eligibility = documents.document_scope(draft, "eligibility")
                forms = []
                versions = {}
                for kind in plan:
                    if kind in PRINT_FORMS:
                        file = _file(db, assignment_id, kind)
                        if file is None:
                            forms.append(SroFormSelection(kind=kind, scope=documents.document_scope(draft, kind),
                                                          version="0"))
                        versions[kind] = _version(file) if file else "1"
                values = dict(draft.values)
                db.rollback()
                if forms:
                    result, status = _receive_forms(db, user, assignment_id, prepared.docket, forms, state,
                                                    values=values, bindings=bindings,
                                                    verified_address=address, current=current)
                    if status != 200 or result["errors"] or result["loaded"] != [form.kind for form in forms]:
                        return
                if eligibility:
                    _receive_eligibility(db, user, assignment_id, actor, state, current, eligibility, "0",
                                         registry_scope=scope, form_versions=versions, verified_address=address,
                                         continuation=(session, submission.effect_scope(scope, bindings)) if resume else None)
    except (HTTPException, SQLAlchemyError, documents.DocumentError, OSError):
        # The assignment is already confirmed. Missing forms can be requested separately.
        return


def _receive_forms(db, user, assignment_id, docket, forms, state, *, values, bindings, verified_address, current):
    loaded: list[str] = []
    errors: dict[str, str] = {}
    values = dict(values)
    for key in ("case_date", "protocol_date", "practitioner_appointment_date"):
        values[key] = canonical_act_date(values.get(key, "")) or ""
    try:
        with AssignmentPrintClient(state) as client:
            for form in forms:
                current()
                db.rollback()
                try:
                    filename, content = client.download(
                        verified_address, docket, PRINT_FORMS[form.kind], byte_limit=documents.MAX_FILE_BYTES,
                        values=values, selectors=assignment_selector_fields(bindings),
                    )
                except SroError as exc:
                    errors[form.kind] = str(exc)
                    break
                try:
                    current()
                    start = _start_upload(
                        db, user, assignment_id, form.kind, form.scope, form.version, filename, content,
                    )
                    if start is not None:
                        case_number, user_id, particulars = start
                        prepared = documents.prepare_document(
                            filename, content, form.kind, case_number, **particulars,
                        )
                        current()
                        _save_upload(db, user_id, assignment_id, form.kind, form.scope, form.version, prepared)
                    loaded.append(form.kind)
                except (documents.DocumentError, HTTPException) as exc:
                    db.rollback()
                    errors[form.kind] = exc.detail if isinstance(exc, HTTPException) else str(exc)
    except (SroError, BrowserError) as exc:
        message = str(exc) if isinstance(exc, SroError) else "СРОАрбитр не ответил на запрос печати."
        return {"loaded": loaded, "errors": errors, "detail": message}, 502
    return {"loaded": loaded, "errors": errors}, 200



@router.get("/eligibility/source", name="open_eligibility_source")
def open_eligibility_source(
    request: Request,
    assignment_id: DatabaseId,
    scope: str = Query(min_length=64, max_length=64),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    draft = _require_assignment(db, assignment_id)
    _document_label(draft, "eligibility")
    if scope != documents.document_scope(draft, "eligibility"):
        raise HTTPException(409, "Назначение изменилось. Откройте сведения заново.")
    reference = draft.values.get("practitioner_reference", "")
    manager = resolve_practitioner(reference)
    if not manager or not manager.get("registry_number") or manager["name"] != draft.values.get("practitioner"):
        return _detail(request, user, db, assignment_id, "eligibility",
                       error="Выберите управляющего с номером в реестре и сохраните назначение.", status_code=409)
    state = auth.active_external_state(db, user.id, settings.secret_key)
    db.rollback()
    if state is None:
        return _detail(request, user, db, assignment_id, "eligibility",
                       error="Войдите в СРО-робот заново, чтобы подключить СРОАрбитр.", status_code=409)
    if not _sro_print_slots.acquire(blocking=False):
        raise HTTPException(503, "СРО-робот уже получает документы. Повторите через минуту.")
    try:
        with PractitionerCardClient(state[1]) as client:
            address = client.find_practitioner(manager["name"], manager["registry_number"])
    except (SroError, BrowserError) as exc:
        message = str(exc) if isinstance(exc, SroError) else "СРОАрбитр не ответил на поиск карточки управляющего."
        return _detail(request, user, db, assignment_id, "eligibility", error=message, status_code=502)
    finally:
        _sro_print_slots.release()
    draft = _require_assignment(db, assignment_id)
    if scope != documents.document_scope(draft, "eligibility") or resolve_practitioner(reference) != manager:
        raise HTTPException(409, "Данные назначения или управляющего изменились. Откройте сведения заново.")
    return RedirectResponse(address, status_code=303, headers={"Cache-Control": "private, no-store"})


@router.get("/download", name="download_assignment_package")
def download_assignment_package(
    assignment_id: DatabaseId,
    forms_only: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    pairs: bool = False,
    revision: str = "",
):
    draft = _require_assignment(db, assignment_id, lock=True)
    plan = documents.document_plan(draft)
    if forms_only or pairs:
        plan.pop("consent", None)
    files = _package_files(db, assignment_id, plan)
    today = documents.office_date()
    # Paired working copies follow the individual download rules. Court PDFs still require review.
    allowed = {"pending", "reviewed"} if pairs else {"reviewed"}
    if documents.package_missing(db, draft) or any(
        documents.document_state(draft, kind, files.get(kind), today) not in allowed for kind in plan
    ):
        raise HTTPException(409, "Проверьте все документы по текущему назначению.")
    if pairs and revision != _pair_revision(draft, files):
        raise HTTPException(409, "Назначение или файлы изменились. Обновите комплект перед скачиванием.")
    document = AssignmentDocument
    original = document.original_docx if pairs else literal(None)
    contents = {kind: (pdf, docx) for kind, pdf, docx in db.execute(select(
        document.kind, document.pdf, original,
    ).where(document.assignment_id == assignment_id, document.kind.in_(plan)))}
    if contents.keys() != plan.keys() or any(not pdf for pdf, _ in contents.values()):
        raise HTTPException(409, "Обновите комплект и проверьте доступность PDF.")
    if pairs and any(not docx for _, docx in contents.values()):
        raise HTTPException(409, "Не для всех форм есть исходный DOCX. Загрузите оригиналы Word.")
    prefix = "Формы СРО PDF и Word - " if pairs else "Формы СРО - " if forms_only else ""
    filename = prefix + documents.package_filename(draft)
    db.rollback()  # Release read locks before constructing and sending the download.
    with BytesIO() as data:
        with ZipFile(data, "w") as archive:
            for index, (kind, label) in enumerate(plan.items(), start=1):
                pdf, docx = contents[kind]
                name = f"{index:02d} {label}"
                archive.writestr(("PDF/" if pairs else "") + name + ".pdf", pdf)
                if pairs:
                    archive.writestr(f"Word/{name}.docx", docx)
        return _attachment(data.getvalue(), "application/zip", filename)


def _detail(
    request: Request, user: User, db: Session, assignment_id: int, kind: str,
    *, error: str = "", status_code: int = 200, consent_retry: dict[str, str] | None = None,
):
    draft = _require_assignment(db, assignment_id)
    plan = documents.document_plan(draft)
    if kind not in plan:
        raise HTTPException(404, "Форма не входит в текущий комплект документов")
    files = _package_files(db, assignment_id, plan)
    file = files.get(kind)
    today = documents.office_date()
    state = documents.document_state(draft, kind, file, today)
    missing = documents.package_missing(db, draft)
    next_kind = None
    ready = False
    if state == "reviewed" and not missing:
        states = {item: documents.document_state(draft, item, files.get(item), today) for item in plan}
        order = list(plan)
        position = order.index(kind)
        next_kind = next((item for item in order[position + 1:] + order[:position]
                          if states[item] == "pending"), None)
        ready = all(value == "reviewed" for value in states.values())
    return templates.TemplateResponse(request, "assignment_document.html", {
        "user": user, "draft": draft, "kind": kind, "label": plan[kind], "file": file,
        "has_original": bool(file and Path(file.filename).suffix.casefold() == ".docx"),
        "version": _version(file), "scope": documents.document_scope(draft, kind),
        "state": state, "missing": missing, "error": error,
        "next_kind": next_kind, "package_ready": ready,
        "consent_retry": consent_retry or {},
    }, status_code=status_code)


@router.get("/{kind}", name="assignment_document_page")
def assignment_document_page(
    request: Request,
    assignment_id: DatabaseId,
    kind: str,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    return _detail(request, user, db, assignment_id, kind)


@router.post("/{kind}/upload", name="upload_assignment_document")
async def upload_assignment_document(
    request: Request,
    assignment_id: DatabaseId,
    kind: str,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    async with request.form(max_files=1, max_fields=3, max_part_size=256) as form:
        require_form_employee(form.get("employee"), user.id)
        scope, version = form.get("scope"), form.get("version")
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            return await run_in_threadpool(
                _detail, request, user, db, assignment_id, kind,
                error="Выберите файл для загрузки.", status_code=422,
            )
        try:
            content = await upload.read(documents.MAX_FILE_BYTES + 1)
            start = await run_in_threadpool(
                _start_upload, db, user, assignment_id, kind, scope, version, upload.filename, content,
            )
            if start is None:
                return _detail_redirect(request, assignment_id, kind)
            case_number, user_id, particulars = start
            prepared = await run_in_threadpool(
                documents.prepare_document, upload.filename, content, kind, case_number, **particulars,
            )
        except documents.DocumentError as exc:
            status = 503 if isinstance(exc, documents.DocumentUnavailable) else 422
            return await run_in_threadpool(
                _detail, request, user, db, assignment_id, kind, error=str(exc), status_code=status,
            )
    await run_in_threadpool(_save_upload, db, user_id, assignment_id, kind, scope, version, prepared)
    return _detail_redirect(request, assignment_id, kind)


def _same_reviewed_upload(draft, kind, file, content: bytes, *, docx: bool) -> bool:
    if file is None or documents.document_state(draft, kind, file, documents.office_date()) != "reviewed":
        return False
    if docx:
        return file.original_docx == content
    return file.original_docx is None and file.pdf == content


def _start_upload(
    db, user, assignment_id, kind, scope, version, filename, content,
) -> tuple[str, int, dict[str, str]] | None:
    draft = _require_assignment(db, assignment_id)
    file = _file(db, assignment_id, kind)
    _require_current(db, draft, kind, scope, version, file)
    filename = documents.checked_upload_filename(filename, content, kind)
    user_id = user.id
    if documents.document_state(draft, kind, file, documents.office_date()) == "reviewed":
        db.rollback()
        draft = _require_assignment(db, assignment_id, lock=True)
        file = _file(db, assignment_id, kind)
        _require_current(db, draft, kind, scope, version, file)
        docx = Path(filename).suffix.casefold() == ".docx"
        if _same_reviewed_upload(draft, kind, file, content, docx=docx):
            db.rollback()
            return None
    case_number = draft.case_number
    particulars = {key: str(draft.values.get(key) or "") for key in ("protocol_number", "protocol_date", "case_date")}
    if kind in {"eligibility", "extract"} and draft.values.get("practitioner_reference"):
        particulars["practitioner"] = str(draft.values.get("practitioner") or "")
    if kind in {"extract", "refusal_extract"}:
        debtor = draft.debtor_card
        if debtor and debtor.entity_kind == "person" and debtor.preparation_state == "reviewed":
            particulars["debtor_name"] = debtor.display_name
    db.rollback()
    return case_number, user_id, particulars


def _save_upload(db, user_id, assignment_id, kind, scope, version, prepared: documents.PreparedDocument) -> None:
    draft = _require_assignment(db, assignment_id, lock=True)
    file = _file(db, assignment_id, kind)
    _require_current(db, draft, kind, scope, version, file)
    original = prepared.original_docx if prepared.original_docx is not None else prepared.pdf
    if _same_reviewed_upload(draft, kind, file, original, docx=prepared.original_docx is not None):
        db.rollback()
        return
    if file is None:
        file = AssignmentDocument(assignment_id=assignment_id, kind=kind, version=0)
        db.add(file)
    file.version += 1
    file.scope_digest = scope
    file.filename = prepared.filename
    file.original_docx = prepared.original_docx
    file.pdf = prepared.pdf
    file.case_check = prepared.case_check
    file.uploaded_by_id = user_id
    file.uploaded_at = datetime.now(timezone.utc)
    documents.clear_review(file)
    _commit(db)


@router.post("/{kind}/review", name="review_assignment_document")
def review_assignment_document(
    request: Request,
    assignment_id: DatabaseId,
    kind: str,
    version: str = Form(),
    scope: str = Form(),
    action: str = Form(),
    checked: str = Form(""),
    signed_on: str = Form(""),
    valid_through: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    employee: Annotated[str | None, Form()] = None,
):
    require_form_employee(employee, user.id)
    draft = _require_assignment(db, assignment_id, lock=True)
    file = _file(db, assignment_id, kind)
    _require_current(db, draft, kind, scope, version, file)
    today = documents.office_date()
    state = documents.document_state(draft, kind, file, today)
    if file is None or state in {"stale", "expired"}:
        raise HTTPException(409, "Загрузите файл для текущего назначения.")
    if action == "clear" and state == "reviewed":
        documents.clear_review(file)
    elif action == "confirm" and state == "pending" and checked == "1":
        if kind == "consent":
            try:
                file.signed_on, file.valid_through = documents.consent_dates(signed_on, valid_through, today)
            except documents.DocumentError as exc:
                return _detail(
                    request, user, db, assignment_id, kind, error=str(exc), status_code=422,
                    consent_retry={"signed_on": signed_on, "valid_through": valid_through},
                )
        file.reviewed_by_id = user.id
        file.reviewed_at = datetime.now(timezone.utc)
    else:
        raise HTTPException(422, "Подтвердите сверку документа.")
    file.version += 1
    _commit(db)
    return _detail_redirect(request, assignment_id, kind)


def _read_document_file(
    db: Session, assignment_id: int, kind: str, version: int, *, original: bool = False,
) -> tuple[str, bytes, bool]:
    draft = _require_assignment(db, assignment_id)
    _document_label(draft, kind)
    document = AssignmentDocument
    contents = func.coalesce(document.original_docx, document.pdf) if original else document.pdf
    is_docx = document.original_docx.is_not(None) if original else literal(False)
    file = db.execute(select(document.filename, contents.label("contents"), is_docx.label("is_docx")).where(
        document.assignment_id == assignment_id,
        document.kind == kind,
        document.version == version,
    )).one_or_none()
    if file is None:
        raise HTTPException(404, "Откройте актуальную версию файла.")
    return file.filename, file.contents, file.is_docx


@router.get("/{kind}/file/{version}", name="download_assignment_document")
def download_assignment_document(
    assignment_id: DatabaseId,
    kind: str,
    version: DatabaseId,
    original: bool = False,
    current: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    if current:
        draft = _require_assignment(db, assignment_id, lock=True)
        _document_label(draft, kind)
        file = _file(db, assignment_id, kind)
        if (documents.package_missing(db, draft) or _version(file) != str(version)
                or documents.document_state(draft, kind, file, documents.office_date()) not in ("pending", "reviewed")):
            raise HTTPException(409, "Файл или назначение изменились. Обновите комплект.")
    filename, contents, is_docx = _read_document_file(db, assignment_id, kind, version, original=original)
    if is_docx:
        return _attachment(contents, documents.DOCX_MIME, filename)
    return _attachment(contents, "application/pdf", Path(filename).with_suffix(".pdf").name)


@router.get("/{kind}/preview/{version}", name="preview_assignment_document")
def preview_assignment_document(
    assignment_id: DatabaseId,
    kind: str,
    version: DatabaseId,
    page: int = Query(1, ge=1, le=documents.MAX_PDF_PAGES),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    _, contents, _ = _read_document_file(db, assignment_id, kind, version)
    db.rollback()  # Poppler only needs the PDF bytes from the completed read.
    if not _preview_slots.acquire(blocking=False):
        raise HTTPException(503, "Предпросмотр занят. Повторите попытку.")
    try:
        preview, count = render_pdf_preview(contents, page_number=page, max_pages=documents.MAX_PDF_PAGES)
    except IndexError:
        raise HTTPException(416, "Страница не найдена.") from None
    except TimeoutError:
        raise HTTPException(504, "Предпросмотр занял слишком много времени. Повторите попытку.") from None
    except (OSError, ValueError, PDFInfoNotInstalledError, PDFPageCountError):
        raise HTTPException(422, "Не удалось показать PDF. Скачайте его для сверки.") from None
    finally:
        _preview_slots.release()
    return Response(preview, media_type="image/png", headers={
        "X-Document-Page": str(page), "X-Document-Page-Count": str(count),
    })
