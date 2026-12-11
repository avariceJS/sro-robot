"""Staff view and downloads for one protocol date."""

from contextlib import contextmanager
from datetime import date
from tempfile import TemporaryFile
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db.base import get_session
from ..db.models import User
from ..db.schema import configure_postgresql_transaction_timeouts
from ..services import assignment_workday as workday
from ..services.assignment_documents import DOCX_MIME, DocumentError, office_date
from ..web.templates import templates
from .deps import current_user


router = APIRouter(prefix="/assignment-workdays", tags=["internal-work"])


@router.get("", name="assignment_workday_page")
def assignment_workday_page(
    request: Request,
    day: date | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    day = day or office_date()
    entries = workday.load_day(db, day, offer_sro_forms=True)
    return templates.TemplateResponse(request, "assignment_workday.html", {
        "user": user, "day": day, "entries": entries, "protocols": workday.day_protocols(entries).values(),
        "ready_to_send": sum(entry.ready_to_send for entry in entries),
        "can_receive": any(entry.sro_forms for entry in entries),
    })


@contextmanager
def _read_snapshot(db: Session):
    # Authentication already read from the request session; release it before the export.
    db.rollback()
    with db.get_bind().connect() as connection:
        # Pool checkout runs schema/role checks with psycopg before SQLAlchemy's transaction.
        connection.connection.rollback()
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        connection.execute(text("SET LOCAL search_path TO public, pg_temp"))
        configure_postgresql_transaction_timeouts(connection)
        with Session(bind=connection) as snapshot:
            yield snapshot


def _download_headers(filename: str) -> dict[str, str]:
    return {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
        "Cache-Control": "private, no-store",
    }


@router.get("/protocol", name="download_workday_protocol")
def download_workday_protocol(
    day: date,
    number: str = Query(min_length=1, max_length=2000),
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    with _read_snapshot(db) as snapshot:
        protocol = workday.day_protocols(workday.load_day(snapshot, day)).get(number)
        if protocol is None:
            raise HTTPException(404, "Протокол на эту дату не найден.")
        if protocol.error:
            raise HTTPException(409, protocol.error)
        content = workday.protocol_docx(day, protocol)
    return Response(content, media_type=DOCX_MIME, headers=_download_headers(workday.protocol_filename(day, number)))


@router.get("/archive", name="download_workday_archive")
def download_workday_archive(
    day: date,
    folder: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    output = TemporaryFile(mode="w+b")
    try:
        with _read_snapshot(db) as snapshot:
            workday.write_day_archive(snapshot, output, day, workday.load_day(snapshot, day), for_folder=folder)
        size = output.tell()
        output.seek(0)
    except DocumentError as exc:
        output.close()
        raise HTTPException(422, str(exc)) from None
    except BaseException:
        output.close()
        raise

    def chunks():
        with output:
            while chunk := output.read(256 * 1024):
                yield chunk

    headers = _download_headers(f"Документы за {day:%d.%m.%Y}.zip")
    headers["Content-Length"] = str(size)
    return StreamingResponse(chunks(), media_type="application/zip", headers=headers)
