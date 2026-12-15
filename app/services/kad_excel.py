"""Small, data-only Excel sheets for the authenticated KAD worklist."""
from datetime import date, datetime
from io import BytesIO
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from . import kad_queue

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _date(value):
    if value in ("", None):
        return ""
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(value).strip(), fmt).strftime("%d.%m.%Y")
        except ValueError:
            pass
    raise ValueError("Проверьте дату акта. Используйте ДД.ММ.ГГГГ.")


def read(data: bytes):
    if len(data) > 1024 * 1024:
        raise ValueError("Размер книги не должен превышать 1 МБ.")
    stream = BytesIO(data)
    try:
        with ZipFile(stream) as archive:
            parts = archive.infolist()
            if (len(parts) > 128 or sum(item.file_size for item in parts) > 4_000_000
                    or any(item.filename.lower().endswith("vbaproject.bin") for item in parts)):
                raise ValueError
        book = load_workbook(stream, read_only=True, keep_links=False, data_only=False)
        try:
            sheet = book.worksheets[0]
            sheet.reset_dimensions()
            rows = list(sheet.iter_rows(max_col=32, max_row=1001))
        finally:
            book.close()
    except Exception:
        raise ValueError("Не удалось прочитать книгу. Загрузите обычный файл XLSX без макросов.") from None
    if not rows or len(rows) > 1000:
        raise ValueError("Проверьте первый лист. Используйте до 50 дел без пустых строк в начале.")
    header = [str(c.value or "").strip().lower() for c in rows[0]]
    number = next((i for i, label in enumerate(header) if label in ("дело", "номер дела", "№ дела", "номер дела кад")), None)
    when = next((i for i, label in enumerate(header) if label in ("дата акта", "дата документа", "дата судебного акта")), None)
    start = 1 if number is not None else 0
    if not start and len(rows[0]) > 1:
        when = 1
    number = number or 0
    entries = []
    for line, row in enumerate(rows[start:], start+1):
        if all(c.value in (None, "") for c in row):
            continue
        if row[number].data_type == "f" or (when is not None and row[when].data_type == "f"):
            raise ValueError(f"Строка {line} — замените формулу значением.")
        try:
            cases = kad_queue.parse_dockets(str(row[number].value or ""))
            stamp = _date(row[when].value) if when is not None else ""
        except ValueError:
            raise ValueError(f"Строка {line} — проверьте номер дела и дату акта.") from None
        if len(cases) != 1:
            raise ValueError(f"Строка {line} — нужно одно дело в строке.")
        entries.append(cases[0] + (" | " + stamp if stamp else ""))
    raw = "\n".join(entries)
    kad_queue.parse_rows(raw)
    return raw


def workbook(rows=None):
    book = Workbook()
    sheet = book.active
    sheet.title = "Дела КАД"
    headers = ["Номер дела", "Дата акта"]
    if rows is not None:
        headers += ["Статус", "Сверка", "Проверка полей", "Карточка СРОАрбитра"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="3949AB")
    for i, width in enumerate((25, 18, 38, 30, 52, 33)[:len(headers)], 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    for act in rows or []:
        url = act.get("saved_url") or act.get("existing_url")
        values = [act["case_number"], act.get("act_date") or "", act["status"], act.get("group_title", ""),
                  " · ".join(act.get("reasons", [])), url or ""]
        idx = sheet.max_row + 1
        for col, value in enumerate(values, 1):
            cell = sheet.cell(idx, col, str(value))
            cell.data_type = "s"
        if url:
            link = sheet.cell(idx, 6)
            link.hyperlink = url
            link.style = "Hyperlink"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    result = BytesIO()
    book.save(result)
    return result.getvalue()
