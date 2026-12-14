"""Read-only distribution of the employee's ordinary-browser KAD helper."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from .deps import current_user
from ..db.models import User
from ..public_origin import public_app_origin
from ..kad_helper_package import development_archive
from ..settings import settings
from ..web.templates import templates

router = APIRouter(tags=["kad-helper"])


@router.get("/kad-helper", name="kad_helper_page")
def kad_helper_page(request: Request, user: User = Depends(current_user)):
    return RedirectResponse(request.url_for("tasks_page").path, status_code=303)


@router.get("/kad-helper/privacy", name="kad_helper_privacy")
def kad_helper_privacy(request: Request):
    return templates.TemplateResponse(request, "kad_helper_privacy.html", {})


@router.get("/kad-helper/download", name="kad_helper_download")
def kad_helper_download(user: User = Depends(current_user)):
    # Unpacked archives are a controlled development path, never the staff install path.
    if not settings.debug:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="KAD helper is distributed through its official browser store")
    return Response(
        development_archive(public_app_origin(settings.public_app_origin)), media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="sro-kad-helper.zip"'},
    )
