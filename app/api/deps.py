"""Общие зависимости роутов: сессия базы и текущий сотрудник."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .. import training
from ..db.base import SessionLocal, get_session
from ..db.models import User
from ..services import auth

SESSION_USER_KEY = "user_id"
SESSION_TOKEN_KEY = "session_token"


class NotAuthenticated(Exception):
    """Перехватывается в main.py и уводит на страницу входа."""


def require_form_employee(employee: object, user_id: int) -> None:
    """Reject actions from a tab rendered for a different employee."""
    if employee is not None and str(employee) != str(user_id):
        raise HTTPException(409, "В этой вкладке открыт другой профиль. Откройте форму заново под своей учётной записью.")


def current_user(request: Request, db: Session = Depends(get_session)) -> User:
    if training.active() or training.available(request.session.get(SESSION_USER_KEY)):
        for key in ("task_id", "debtor_id", "assignment_id", "operation_id"):
            value = request.path_params.get(key)
            if (value and str(value).isdecimal()
                    and (len(str(value)) > 10 or (int(value) > training.OFFSET) != training.active())):
                raise HTTPException(409, "Режим изменился. Откройте дело заново из очереди.")
    if training.active():
        if request.scope["route"].name in {
            "task_refresh_owned_preview", "task_retry_owned_preview_refresh", "task_run", "submit_person_card",
            "resume_person_card", "redeliver_person_card", "retry_direct_person", "task_prepare_sro_form", "task_decision",
            "check_assignment_registry", "assignment_bindings", "assignment_document_suggestions", "lookup_sro_debtor",
            "receive_eligibility", "receive_assignment_forms",
            "open_eligibility_source", "prepare_mixed_upload_batch", "save_mixed_upload_batch",
            "reconcile_mixed_local_finalization", "create_assignment_after_sro_save",
        } or request.url.path.endswith("/sro-person-preview"):
            raise HTTPException(403, "В TEST доступ к СРОАрбитру отключён.")
        with SessionLocal() as office:
            return training.employee(db, _authenticated(request, office))
    return _authenticated(request, db)


def _authenticated(request, db):
    user_id = request.session.get(SESSION_USER_KEY)
    token = request.session.get(SESSION_TOKEN_KEY)
    if (
        type(user_id) is not int
        or not isinstance(token, str)
        or not auth.login_session_is_active(db, user_id, token)
    ):
        request.session.clear()
        raise NotAuthenticated()
    user = auth.get_user(db, user_id)
    if user is None or not user.is_active:
        request.session.clear()
        raise NotAuthenticated()
    return user
