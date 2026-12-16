"""Authenticated workspace selector and local-only receipt viewer."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .. import training
from ..db.base import get_session
from ..db.models import User
from ..services import assignments, training_registry
from ..settings import settings
from ..web.templates import templates
from .deps import current_user, require_form_employee
from .params import MAX_DATABASE_ID

router = APIRouter()


@router.post("/workspace-mode")
def switch_workspace(
    request: Request,
    mode: str = Form(),
    user: User = Depends(current_user),
    employee: Annotated[str | None, Form()] = None,
):
    require_form_employee(employee, user.id)
    if mode not in ("test", "office") or (mode == "test" and not training.available(user.id)):
        raise HTTPException(403, "Режим TEST недоступен.")
    response = RedirectResponse("/debtors/intake", status_code=303, headers={"Cache-Control": "no-store"})
    if mode == "test":
        cookie = training.mode_cookie(request.session)
        if not cookie:
            raise HTTPException(403, "Режим TEST недоступен.")
        with training.session() as db:
            training.employee(db, user)
        response.set_cookie(training.COOKIE, cookie, secure=not settings.debug, httponly=True, samesite="lax")
    else:
        response.delete_cookie(training.COOKIE)
    for key in ("kad_feedback", "local_review_result"):
        request.session.pop(key, None)
    return response


@router.get("/test-registry")
@router.get("/test-registry/{record_id}")
def test_registry(request: Request, record_id: int | None = None, page: int = Query(1, ge=1, le=100000),
                  user: User = Depends(current_user), db: Session = Depends(get_session)):
    if not training.active():
        raise HTTPException(404, "Тестовый реестр доступен только в режиме TEST.")
    if record_id is not None and not 0 < record_id <= MAX_DATABASE_ID:
        raise HTTPException(404, "Запись не найдена.")
    result = training_registry.records(db, record_id, page)
    if result is None:
        raise HTTPException(404, "Запись не найдена.")
    labels = dict(assignments.ASSIGNMENT_FIELDS)
    labels.update(workflow_mode="Решение сотрудника", archive="В архиве", publication="Публикация")
    if record_id:
        data = result["data"]
        if result["kind"] == "assignment":
            data["workflow_region"] = assignments.WORKFLOW_REGIONS.get(data.get("workflow_region"), "")
            data["workflow_mode"] = {"normal": "Назначение", "refusal": "Отказ"}.get(data.get("workflow_mode"), "")
            for name in ("archive", "publication", "refusal"):
                if data.get(name) in ("1", "0"):
                    data[name] = "Да" if data[name] == "1" else "Нет"
        else:
            data["address_kind"] = {"registration": "По месту регистрации", "actual": "Фактический",
                                    "postal": "Почтовый"}.get(data.get("address_kind"), "")
    return templates.TemplateResponse(request, "training_registry.html", {
        "user": user, "record": result if record_id else None, "rows": [] if record_id else result,
        "page": page, "assignment_labels": labels,
        "test_registry": True,
    }, headers={"Cache-Control": "private, no-store"})
