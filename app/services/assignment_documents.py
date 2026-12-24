"""Private preparation of court packages from employee-supplied official files."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from pdf2image import pdfinfo_from_path
from pdf2image.exceptions import PDFInfoNotInstalledError, PDFPageCountError, PDFPopplerTimeoutError
from sqlalchemy.orm import Session

from sro_robot.core.extract import (
    CASE_NUMBER_TOKEN, DOCUMENT_CASE_NUMBER_TOKEN, _outside_quotes, document_dockets, normalize_document_case_number,
)
from sro_robot.core.morph import person_triplet
from sro_robot.core.ocr import OcrProcessingTimeout, pdf_text_layer
from sro_robot.core.validators import normalize_case_number

from ..db.models import AssignmentDocument, AssignmentDraft, Task
from . import assignments
from .assignment_catalog import canonical_act_date, resolve_practitioner

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 30
MAX_DOCX_EXPANDED_BYTES = 64 * 1024 * 1024
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_DOCX_MAIN = DOCX_MIME + ".main+xml"
_CASE = re.compile(rf"\b{CASE_NUMBER_TOKEN}\b", re.I)
_PROTOCOL_EXTRACT_HEADER = re.compile(
    r"[ \t\r\n]*выписка[ \t]+из[ \t]+протокола[ \t]+№[ \t]*(?P<number>[0-9]{1,12})"
    r"[ \t]+от[ \t]+(?P<date>[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{4})"
    r"[ \t]*(?:года|г\.?)?\.?[ \t]*(?=\r?\n|\f|\Z)", re.I,
)
_EXTRACT_ACT_DATE = re.compile(
    rf"^[ \t]*номер[ \t]+дела[ \t]+о[ \t]+банкротстве[ \t]{{2,}}(?P<case>{DOCUMENT_CASE_NUMBER_TOKEN})[ \t]*\r?\n"
    r"[ \t]*основание[ \t]+проведения[ \t]+процедуры[ \t]+выбора[ \t]{2,}"
    r"определение[ \t]+арбитражного[ \t]+суда[ \t]+[а-яё][а-яё \t–—-]{1,120}[ \t]+от[ \t]*\r?\n"
    r"[ \t]*кандидатуры[ \t]+члена[ \t]+ассоциации[ \t]+для[ \t]+утверждения[ \t]+в[ \t]{2,}"
    r"(?P<date>[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{4})[ \t]*(?:года|г\.?)?[ \t]*\.?[ \t]*\r?\n"
    r"[ \t]*деле[ \t]+о[ \t]+банкротстве[ \t]*\r?$", re.I | re.M,
)
_EXTRACT_DEBTOR_FIELD = re.compile(
    r"^[ \t]*наименование[ \t]+\([ \t]*фио[ \t]*\)[ \t]+должника\b(?P<value>[^\r\n]*)", re.I | re.M,
)
_EXTRACT_COURT_ROW = re.compile(
    r"[ \t\r\n]+арбитражный[ \t]+суд[ \t]*,[ \t]+в[ \t]+производстве[ \t]+которого[ \t]+находится"
    r"[ \t]+арбитражный[ \t]+суд[^\r\n]*\r?\n"
    r"[ \t]*дело[ \t]+о[ \t]+банкротстве(?:[ \t]{2,}[^\r\n]*)?[ \t\r\n]*\Z", re.I,
)
_EXTRACT_PRACTITIONER_LABEL = re.compile(
    r"^[ \t]*фио[ \t]+члена[ \t]+ассоциации\b", re.I | re.M,
)
_EXTRACT_PRACTITIONER_FIELD = re.compile(
    r"[ \t]*,[ \t]+в[ \t]+отношении[ \t]+которого[ \t]+по[ \t]*\r?\n"
    r"[ \t]*результатам[ \t]+провед[её]нной[ \t]+процедуры[ \t]+выбора[ \t]*\r?\n"
    r"[ \t]*комитетом[ \t]+принято[ \t]+решение[ \t]+о[ \t]+представлении[ \t]+его"
    r"[ \t]{2,}(?P<value>[^\r\n]*)\r?\n"
    r"[ \t]*кандидатуры[ \t]+в[ \t]+целях[ \t]+утверждения[ \t]+в[ \t]+деле[ \t]+о[ \t]*\r?\n"
    r"[ \t]*банкротстве[ \t]*\r?$", re.I | re.M,
)
_EXTRACT_CANDIDATE_CONTEXT = re.compile(
    r"[ \t\r\n]*дата[ \t]+судебного[ \t]+заседания"
    r"(?:[ \t]{2,}[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{4}(?:[ \t]+г\.?)?[ \t\r\n]*"
    r"|,[ \t]+к[ \t]+которой[ \t]+необходимо[^\f]*\n[ \t]*порядок[ \t]+информирования"
    r"[ \t]+членов[ \t]+ассоциации[^\f]*\n[ \t]*критерии[ \t]*,[ \t]+в[ \t]+соответствии[^\f]*)", re.I,
)
_EXTRACT_OTHER_SCOPE = re.compile(
    r"\b(?:друг(?:ом|ого|ому)[ \t]+(?:деле|дела|делу|должнике)"
    r"|(?:другой|отдельной|иной)[ \t]+процедур[еы])\b", re.I,
)
_ELIGIBILITY_HEADER = re.compile(
    r"^[ \t]*информация[ \t\r\n]+об[ \t\r\n]+арбитражном[ \t\r\n]+управляющем[ \t\r\n]+"
    r"и[ \t\r\n]+его[ \t\r\n]+соответствии[ \t\r\n]+установленным[ \t\r\n]+требованиям[ \t]*:[ \t]*\r?$",
    re.I | re.M,
)
_ELIGIBILITY_PRACTITIONER = re.compile(
    r"^[ \t]*фио[ \t]+арбитражного[ \t]+управляющего\b(?P<value>[^\r\n]*)", re.I | re.M,
)
_ELIGIBILITY_REGISTRY = re.compile(
    r"[ \t\r\n]+регистрационный[ \t]+номер[ \t]+по[ \t]+реестру[ \t]+членов[ \t]+ассоциации"
    r"[ \t]{2,}[0-9]{1,12}[ \t]*\r?$", re.I | re.M,
)
_REPRODUCED_FORM = re.compile(
    r"^[ \t]*(?:приложение|образец|копия|(?:ниже|далее)[ \t]+(?:привед[её]н[ао]?|представлен[ао]?)"
    r"|сведения[ \t]+о[ \t]+другом[ \t]+должнике)\b", re.I | re.M,
)
_PERSON_NAME_PART = r"[а-яё]+(?:-[а-яё]+)*"
_FULL_PERSON_NAME = re.compile(rf"{_PERSON_NAME_PART}(?: {_PERSON_NAME_PART}){{2}}")
_MOSCOW = ZoneInfo("Europe/Moscow")
_DOCUMENT_FIELDS = (
    "case_date", "arbitration_court", "next_hearing", "applicant", "practitioner",
    "practitioner_reference", "outgoing_number", "protocol_number", "protocol_item_number",
    "protocol_date", "workflow_mode", "workflow_region", "comments",
)


class DocumentError(ValueError):
    """An issue the employee can resolve without losing a saved document."""


class DocumentUnavailable(DocumentError):
    pass


@dataclass(frozen=True)
class PreparedDocument:
    filename: str
    original_docx: bytes | None
    pdf: bytes
    case_check: str


def office_date() -> date:
    return datetime.now(_MOSCOW).date()


def document_plan(draft: AssignmentDraft) -> dict[str, str]:
    plan = {item["id"]: item["label"] for item in assignments.assignment_printing_plan(draft.values)}
    if draft.values.get("workflow_mode") == "refusal":
        plan = {"refusal_extract": "Выписка из протокола об отказе", "refusal_cover": plan["refusal_cover"]}
    else:
        plan["consent"] = "Согласие управляющего по делу"
    return plan


def package_filename(draft: AssignmentDraft) -> str:
    docket = normalize_case_number(draft.case_number or "")
    act_date = canonical_act_date(draft.values.get("case_date", ""))
    if act_date and _CASE.fullmatch(docket):
        return f"Дело {docket.replace('/', '-')} - акт {act_date} - комплект {draft.id}.zip"
    return f"Комплект назначения {draft.id}.zip"


def package_missing(db: Session, draft: AssignmentDraft) -> list[str]:
    values = draft.values
    missing = [label for _, label in assignments.missing_office_completion_fields(
        draft.case_number, values, values.get("workflow_mode"),
    )]
    if values.get("_kad_prepared"):
        missing.append("Подтверждение исходного задания КАД")
    if values.get("case_date") and not canonical_act_date(values["case_date"]):
        missing.append("Корректная дата судебного акта")
    staged_kad_review = values.get("_kad_source_review") is True
    source = db.get(Task, draft.source_task_id, populate_existing=True) if draft.source_task_id else None
    try:
        assignments.check_assignment_source(db, source, draft.case_number, values)
        debtor_source = source if values.get("_office_handoff") or staged_kad_review else None
        assignments.check_assignment_debtor(db, debtor_source, draft.debtor_card, staged_kad_review)
    except assignments.DraftNotReady as exc:
        missing.append(str(exc))
    return missing


class ManualRegistryOnly(DocumentError):
    """The reviewed package can open the list, but lacks a current transfer binding."""


@dataclass(frozen=True)
class RegistryPreparation:
    docket: str
    groups: dict[str, list[tuple[str, str]]]
    scope: str


def registry_preparation(db: Session, draft: AssignmentDraft) -> RegistryPreparation:
    """Prepare local values only. A selector label is never an external record ID."""
    docket = normalize_case_number(draft.case_number)
    if draft.status != "ready_for_review":
        raise DocumentError("Завершите назначение.")
    missing = package_missing(db, draft)
    if missing:
        raise DocumentError("Проверьте данные назначения. " + ", ".join(missing))
    if not _CASE.fullmatch(docket):
        raise ManualRegistryOnly("Проверьте номер дела.")
    values, card = draft.values, draft.debtor_card
    mode = values.get("workflow_mode")
    if mode not in {"normal", "refusal"}:
        raise ManualRegistryOnly("Выберите решение по назначению.")
    if values.get("outgoing_debtor_card_id") != str(draft.debtor_card_id):
        raise ManualRegistryOnly("Сверьте исходящий номер с карточкой должника и сохраните назначение.")
    decision = [("Решение", "Отказ" if mode == "refusal" else "Представить кандидатуру")]
    if mode == "normal":
        practitioner = resolve_practitioner(values["practitioner_reference"])
        if not practitioner or practitioner["name"] != values.get("practitioner"):
            raise ManualRegistryOnly("Не удалось подтвердить управляющего. Сверьте выбор со справочником СРО.")
        decision.extend([
            ("Арбитражный управляющий", practitioner["name"]),
            ("Номер в реестре АУ", practitioner.get("registry_number")),
            ("Дата назначения АУ", values.get("practitioner_appointment_date")),
            ("Следующее заседание", values.get("next_hearing")),
        ])
    groups = {
        "Дело и участники": [
            ("Номер дела", docket), ("Дата акта", values.get("case_date")),
            ("Суд", values.get("arbitration_court")), ("Судья", values.get("judge_name")),
            ("Шифр судьи", values.get("judge_code")),
            ("Должник", card.display_name), ("ИНН должника", card.inn),
            ("Заявитель", values.get("applicant")), ("Адрес заявителя", values.get("applicant_address")),
        ],
        "Решение и протокол": decision + [
            ("Номер протокола", values.get("protocol_number")),
            ("Пункт протокола", values.get("protocol_item_number")),
            ("Дата протокола", values.get("protocol_date")),
            ("Публикация", "Нет" if values.get("publication") == "0" else "Да"),
            ("Архив", "Да" if mode == "refusal" else "Нет"),
            ("Комментарий", values.get("comments")), ("Аннотация", values.get("annotation")),
            ("Кредиторы", values.get("creditors")),
        ],
        "Делопроизводство": [
            ("Входящий номер", values.get("incoming_number")),
            ("Исходящий номер", values.get("outgoing_number")),
        ],
    }
    groups = {title: [(key, value) for key, value in rows if value] for title, rows in groups.items()}
    snapshot = [draft.id, draft.version, draft.source_task_id, draft.source_role, draft.debtor_card_id,
                card.version, values.get("practitioner_reference"), groups]
    return RegistryPreparation(docket, groups, sha256(json.dumps(snapshot, ensure_ascii=False).encode()).hexdigest())


def document_scope(draft: AssignmentDraft, kind: str) -> str:
    values = draft.values
    scope = [kind, normalize_case_number(draft.case_number)]
    if kind == "consent":
        scope.extend((values.get("practitioner_reference") or "", values.get("practitioner") or ""))
    else:
        card = draft.debtor_card
        scope.extend((draft.source_task_id, draft.debtor_card_id, card.version if card else None))
        scope.extend(values.get(key) or "" for key in _DOCUMENT_FIELDS)
        # Older drafts without picker choices retain their existing digests.
        for key in ("_incoming_document", "_outgoing_document"):
            if values.get(key):
                scope.append((key, values[key]["guid"]))
        scope.extend((key, values[key]) for key in ("incoming_number", "practitioner_appointment_date")
                     if values.get(key))
    return sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()


def document_state(
    draft: AssignmentDraft, kind: str, file: AssignmentDocument | None, today: date,
) -> str:
    if file is None:
        return "missing"
    if file.scope_digest != document_scope(draft, kind):
        return "stale"
    if file.valid_through and file.valid_through < today:
        return "expired"
    return "reviewed" if file.reviewed_at else "pending"


def consent_dates(signed: str, expires: str, today: date) -> tuple[date, date | None]:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", signed):
            raise ValueError
        if expires and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", expires):
            raise ValueError
        signed_on = date.fromisoformat(signed)
        valid_through = date.fromisoformat(expires) if expires else None
    except ValueError:
        raise DocumentError("Укажите дату подписания и, если указан в согласии, срок действия.") from None
    if signed_on > today or (valid_through and valid_through < today):
        raise DocumentError("Для комплекта требуется согласие, действующее на сегодня.")
    return signed_on, valid_through


def clear_review(file: AssignmentDocument) -> None:
    file.reviewed_at = None
    file.reviewed_by_id = None
    file.signed_on = None
    file.valid_through = None


def _check_docx(content: bytes) -> None:
    try:
        with ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            if len(members) > 1024 or sum(part.file_size for part in members) > MAX_DOCX_EXPANDED_BYTES:
                raise DocumentError("Слишком большой документ Word.")
            types = ET.fromstring(archive.read("[Content_Types].xml"))
            if not any(node.get("PartName") == "/word/document.xml"
                       and node.get("ContentType") == _DOCX_MAIN
                       for node in types):
                raise DocumentError("Загрузите обычный документ DOCX или PDF.")
            for part in members:
                name = part.filename
                if name.startswith(("word/embeddings/", "word/activeX/", "word/vba")):
                    raise DocumentError("Сохраните Word-файл с вложенными объектами в PDF и загрузите PDF.")
                if name.endswith(".rels"):
                    relationships = ET.fromstring(archive.read(part))
                    if any(node.get("TargetMode") == "External"
                           and not node.get("Type", "").endswith("/hyperlink") for node in relationships):
                        raise DocumentError("Word-файл использует внешние данные. Загрузите готовый PDF.")
                if name.startswith("word/") and name.endswith(".xml"):
                    root = ET.fromstring(archive.read(part))
                    fields = [
                        node.text or "" for node in root.iter()
                        if node.tag.rsplit("}", 1)[-1] == "instrText"
                    ]
                    fields.extend(value for node in root.iter() for key, value in node.attrib.items()
                                  if key.rsplit("}", 1)[-1] == "instr")
                    if re.search(r"\b(?:DDE(?:AUTO)?|INCLUDETEXT|INCLUDEPICTURE|LINK|DATABASE)\b",
                                 " ".join(fields), re.I):
                        raise DocumentError("Word-файл использует внешние данные. Загрузите готовый PDF.")
            archive.getinfo("word/document.xml")
    except (BadZipFile, ET.ParseError, KeyError, OSError, RuntimeError, NotImplementedError):
        raise DocumentError("Файл DOCX повреждён или защищён паролем.") from None


def _soffice() -> str | None:
    configured = os.environ.get("SRO_SOFFICE")
    if configured:
        return which(configured)
    mac = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
    return which("soffice") or which(mac)


def _convert_docx(work: Path, content: bytes) -> Path:
    executable = _soffice()
    if executable is None:
        raise DocumentUnavailable("Конвертер LibreOffice недоступен. Загрузите готовый PDF.")
    _check_docx(content)
    source = work / "document.docx"
    source.write_bytes(content)
    try:
        subprocess.run(
            [executable, f"-env:UserInstallation={(work / 'profile').as_uri()}", "--headless",
             "--convert-to", "pdf:writer_pdf_Export", "--outdir", str(work), str(source)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise DocumentError("Не удалось преобразовать DOCX. Загрузите готовый PDF.") from None
    output = work / "document.pdf"
    if not output.is_file():
        raise DocumentError("Не удалось преобразовать DOCX. Загрузите готовый PDF.")
    return output


def checked_upload_filename(filename: str, content: bytes, kind: str) -> str:
    filename = re.split(r"[/\\]", filename)[-1].strip()
    suffix = Path(filename).suffix.casefold()
    if not filename or len(filename) > 255 or any(ord(char) < 32 for char in filename):
        raise DocumentError("Проверьте имя файла.")
    if suffix not in ((".pdf",) if kind == "consent" else (".pdf", ".docx")):
        raise DocumentError("Для согласия нужен оригинал PDF." if kind == "consent"
                            else "Загрузите официальный файл DOCX или PDF.")
    if not 0 < len(content) <= MAX_FILE_BYTES:
        raise DocumentError("Размер файла должен быть от 1 байта до 10 МБ.")
    return filename


def _check_extract_protocol(heading: re.Match[str], protocol_number: str, protocol_date: str) -> None:
    if not re.fullmatch(r"[0-9]{1,12}", protocol_number):
        return
    printed_on = canonical_act_date(heading['date'])
    saved_on = canonical_act_date(protocol_date)
    if int(heading['number']) != int(protocol_number) or (printed_on and saved_on and printed_on != saved_on):
        raise DocumentError("Другие реквизиты протокола. Выберите выписку с номером и датой из назначения.")


def _check_extract_act_date(text: str, case_number: str, case_date: str) -> re.Match[str] | None:
    first_page = text.split("\f", 1)[0]
    matches = list(_EXTRACT_ACT_DATE.finditer(first_page))
    if len(matches) != 1 or normalize_document_case_number(matches[0]['case']) != case_number:
        return None
    printed, saved = canonical_act_date(matches[0]['date']), canonical_act_date(case_date)
    if not printed or not saved:
        return None
    if printed != saved:
        raise DocumentError("Другие реквизиты судебного акта. Выберите выписку для даты акта из назначения.")
    return matches[0]


def _person_name_key(value: str) -> str | None:
    name = " ".join(value.casefold().replace("ё", "е").split())
    if not _FULL_PERSON_NAME.fullmatch(name):
        return None
    family, given, patronymic = name.split()
    parts = person_triplet((family, given, patronymic), allow_literal_surname=True)
    return " ".join(parts).casefold().replace("ё", "е") if parts else None


def _extract_debtor_name(page: str, heading: re.Match[str], case_row: re.Match[str]) -> str | None:
    fields = list(_EXTRACT_DEBTOR_FIELD.finditer(page))
    if len(fields) != 1:
        return None
    field = fields[0]
    if (field.start() < heading.end() or field.end() >= case_row.start()
            or _REPRODUCED_FORM.search(page, heading.end(), field.start())
            or not re.match(r"[ \t]{2,}\S", field['value'])
            or not _EXTRACT_COURT_ROW.fullmatch(page[field.end():case_row.start()])
            or not _outside_quotes(page, field.start()) or not _outside_quotes(page, case_row.start())):
        return None
    return _person_name_key(field['value'])


def _extract_practitioner_name(page: str, heading: re.Match[str], case_row: re.Match[str]) -> str | None:
    labels = list(_EXTRACT_PRACTITIONER_LABEL.finditer(page))
    if len(labels) != 1:
        return None
    label = labels[0]
    if (label.start() <= case_row.end() or _REPRODUCED_FORM.search(page, heading.end(), label.start())
            or not _outside_quotes(page, case_row.start()) or not _outside_quotes(page, label.start())):
        return None
    context = page[case_row.end():label.start()]
    if context.strip() and (
        not _EXTRACT_CANDIDATE_CONTEXT.fullmatch(context) or _EXTRACT_OTHER_SCOPE.search(context)
    ):
        return None
    field = _EXTRACT_PRACTITIONER_FIELD.match(page, label.end())
    return _person_name_key(field['value']) if field else None


def _check_extract_person(
    text: str, heading: re.Match[str], case_row: re.Match[str], selected_name: str,
    read_field: Callable[[str, re.Match[str], re.Match[str]], str | None], message: str, *,
    compare_debtors: bool = False,
) -> None:
    if not (saved_name := _person_name_key(selected_name)):
        return
    first_page, *later_pages = text.split("\f")
    printed_name = read_field(first_page, heading, case_row)
    if not printed_name or printed_name == saved_name:
        return
    case = normalize_document_case_number(case_row['case'])
    act_date = canonical_act_date(case_row['date'])
    first_debtor = _extract_debtor_name(first_page, heading, case_row) if compare_debtors else None
    protocol_number = int(heading['number'])
    protocol_date = canonical_act_date(heading['date'])
    page_start = len(first_page) + 1
    for page in later_pages:
        later_heading = _PROTOCOL_EXTRACT_HEADER.match(page)
        if (later_heading and protocol_date and int(later_heading['number']) == protocol_number
                and canonical_act_date(later_heading['date']) == protocol_date
                and _outside_quotes(text, page_start, across_pages=True)):
            rows = list(_EXTRACT_ACT_DATE.finditer(page))
            if (len(rows) == 1 and normalize_document_case_number(rows[0]['case']) == case
                    and canonical_act_date(rows[0]['date']) == act_date
                    and (later_name := read_field(page, later_heading, rows[0]))
                    and later_name != printed_name):
                later_debtor = _extract_debtor_name(page, later_heading, rows[0]) if first_debtor else None
                if not later_debtor or later_debtor == first_debtor:
                    return
        page_start += len(page) + 1
    raise DocumentError(message)


def _check_eligibility_practitioner(text: str, practitioner: str) -> None:
    if not (saved_name := _person_name_key(practitioner)):
        return
    first_page = text.split("\f", 1)[0].replace("\u00a0", " ").replace("\u202f", " ")
    heading = _ELIGIBILITY_HEADER.search(first_page)
    if (not heading or _REPRODUCED_FORM.search(first_page, 0, heading.start())
            or not _outside_quotes(first_page, heading.start())):
        return
    fields = list(_ELIGIBILITY_PRACTITIONER.finditer(first_page))
    if len(fields) != 1:
        return
    field = fields[0]
    if (field.start() < heading.end() or first_page[heading.end():field.start()].strip()
            or not re.match(r"[ \t]{2,}\S", field['value'])
            or not _ELIGIBILITY_REGISTRY.match(first_page, field.end())
            or not _outside_quotes(first_page, field.start())):
        return
    if (printed_name := _person_name_key(field['value'])) and printed_name != saved_name:
        raise DocumentError(
            "В документе указан другой арбитражный управляющий. Выберите сведения для управляющего из назначения."
        )


def prepare_document(
    filename: str, content: bytes, kind: str, case_number: str, *,
    protocol_number: str = "", protocol_date: str = "", case_date: str = "",
    practitioner: str = "", debtor_name: str = "",
) -> PreparedDocument:
    filename = checked_upload_filename(filename, content, kind)
    original = content if Path(filename).suffix.casefold() == ".docx" else None
    with TemporaryDirectory(prefix="sro-court-document-") as directory:
        work = Path(directory)
        if original is None:
            path = work / "document.pdf"
            path.write_bytes(content)
        else:
            path = _convert_docx(work, original)
        if path.stat().st_size > MAX_FILE_BYTES:
            raise DocumentError("После преобразования PDF превышает 10 МБ.")
        pdf = content if original is None else path.read_bytes()
        if not pdf.startswith(b"%PDF-"):
            raise DocumentError("Файл не является PDF.")
        try:
            info = pdfinfo_from_path(path, timeout=10)
        except (PDFInfoNotInstalledError, PDFPopplerTimeoutError):
            raise DocumentUnavailable("Проверка PDF временно недоступна. Повторите загрузку.") from None
        except PDFPageCountError:
            raise DocumentError("PDF повреждён или защищён паролем.") from None
        if not 1 <= info["Pages"] <= MAX_PDF_PAGES or str(info.get("Encrypted", "")).startswith("yes"):
            raise DocumentError("Загрузите PDF без пароля, не более 30 страниц.")
        try:
            pages = pdf_text_layer(path)
        except (OcrProcessingTimeout, UnicodeError):
            pages = ""
    found, _, unresolved = document_dockets(pages)
    expected = normalize_case_number(case_number)
    if found == {expected} and not unresolved:
        case_check = "matched"
    elif found and expected not in found:
        raise DocumentError("В тексте указан другой номер дела. Выберите документ для текущего дела.")
    else:
        case_check = "manual"
    if kind in {"extract", "refusal_extract"}:
        layout = pages.replace("\u00a0", " ")
        if heading := _PROTOCOL_EXTRACT_HEADER.match(layout):
            _check_extract_protocol(heading, protocol_number, protocol_date)
            case_row = _check_extract_act_date(layout, expected, case_date)
            if case_row and debtor_name:
                _check_extract_person(
                    layout, heading, case_row, debtor_name, _extract_debtor_name,
                    "В выписке указан другой должник. Выберите выписку для должника из назначения.",
                )
            if case_row and kind == "extract" and practitioner:
                _check_extract_person(
                    layout, heading, case_row, practitioner, _extract_practitioner_name,
                    "В выписке указан другой арбитражный управляющий. Выберите выписку для управляющего из назначения.",
                    compare_debtors=True,
                )
    elif kind == "eligibility" and practitioner:
        _check_eligibility_practitioner(pages, practitioner)
    return PreparedDocument(filename, original, pdf, case_check)
