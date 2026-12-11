"""Dated exports of checked court files and editable protocol drafts."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from io import BytesIO
import re
from typing import BinaryIO
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from sro_robot.platform.assignment_print import PRINT_FORMS

from ..db.models import AssignmentDocument, AssignmentDraft
from . import assignment_documents as documents

FOLDERS = ("выписки", "сопроводительные", "информация", "отправка", "протоколы")
_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_ORDINAL = re.compile(r"[1-9][0-9]{0,8}")
_CT = '''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>'''
_RELS = '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>'''


@dataclass(frozen=True)
class DayEntry:
    draft: AssignmentDraft
    expected: dict[str, str]
    verified: dict[str, AssignmentDocument]
    consent_ready: bool = False
    sro_forms: list[dict[str, str]] = field(default_factory=list)

    @property
    def extract(self) -> str:
        return "refusal_extract" if self.draft.values.get("workflow_mode") == "refusal" else "extract"

    @property
    def ready_to_send(self) -> bool:
        return self.expected.keys() == self.verified.keys() and (
            self.extract == "refusal_extract" or self.consent_ready
        )


@dataclass(frozen=True)
class Protocol:
    number: str
    entries: list[DayEntry]
    error: str


def load_day(db: Session, day: date, *, offer_sro_forms: bool = False) -> list[DayEntry]:
    # Older saved forms can contain one-digit days or months.
    dates = {day.isoformat(), *(f"{dd}.{mm}.{day.year:04d}"
                               for dd in (str(day.day), f"{day.day:02d}")
                               for mm in (str(day.month), f"{day.month:02d}"))}
    drafts = list(db.scalars(
        select(AssignmentDraft)
        .options(joinedload(AssignmentDraft.debtor_card), joinedload(AssignmentDraft.source_task))
        .where(AssignmentDraft.values["protocol_date"].astext.in_(dates))
        .order_by(AssignmentDraft.id)
    ))
    if not drafts:
        return []
    files = defaultdict(dict)
    for file in db.scalars(select(AssignmentDocument).where(
        AssignmentDocument.assignment_id.in_(draft.id for draft in drafts),
    )):
        files[file.assignment_id][file.kind] = file
    repeated_dockets = set()
    if offer_sro_forms:
        repeated_dockets = set(db.scalars(
            select(AssignmentDraft.case_number)
            .where(AssignmentDraft.case_number.in_({draft.case_number for draft in drafts}))
            .group_by(AssignmentDraft.case_number)
            .having(func.count() > 1)
        ))
    today = documents.office_date()
    result = []
    for draft in drafts:
        expected = {kind: label for kind, label in documents.document_plan(draft).items() if kind != "consent"}
        candidates = files[draft.id]
        verified = {
            kind: candidates[kind] for kind in expected
            if documents.document_state(draft, kind, candidates.get(kind), today) == "reviewed"
        }
        sro_forms = []
        if offer_sro_forms and draft.case_number not in repeated_dockets:
            for kind in expected:
                if kind not in PRINT_FORMS:
                    continue
                candidate = candidates.get(kind)
                scope = documents.document_scope(draft, kind)
                if candidate is None or candidate.scope_digest != scope:
                    sro_forms.append({"kind": kind, "scope": scope, "version": str(candidate.version) if candidate else "0"})
        if (verified or sro_forms) and documents.package_missing(db, draft):
            verified = {}
            sro_forms = []
        consent_ready = documents.document_state(draft, "consent", candidates.get("consent"), today) == "reviewed"
        result.append(DayEntry(draft, expected, verified, consent_ready, sro_forms))
    return result


def day_protocols(entries: list[DayEntry]) -> dict[str, Protocol]:
    by_number = defaultdict(list)
    for entry in entries:
        number = str(entry.draft.values.get("protocol_number") or "").strip()
        if number:
            by_number[number].append(entry)
    result = {}
    for number, group in by_number.items():
        items = [str(entry.draft.values.get("protocol_item_number") or "") for entry in group]
        if not all(_ORDINAL.fullmatch(item) for item in items) or len(set(items)) != len(items):
            error = "Проверьте номера пунктов протокола. Они должны быть заполнены и уникальны."
        elif missing := sum(entry.extract not in entry.verified for entry in group):
            error = f"Выписки ещё не сверены по {missing} назначениям."
        else:
            group.sort(key=lambda entry: int(entry.draft.values["protocol_item_number"]))
            error = ""
        result[number] = Protocol(number, group, error)
    return result


def _safe_name(value: str) -> str:
    name = re.sub(r'[^\w .-]', "-", value).strip(" .")
    return name.encode("utf-8")[:150].decode("utf-8", errors="ignore").rstrip(" .") or "без номера"


def protocol_filename(day: date, number: str) -> str:
    return f"ПРОТОКОЛ № {_safe_name(number)} от {day:%d.%m.%Y}.docx"


def _paragraph(value: str, *, size: int = 22, bold: bool = False, centered: bool = False) -> str:
    value = escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", value))
    alignment = '<w:jc w:val="center"/>' if centered else ""
    emphasis = "<w:b/>" if bold else ""
    return (
        f'<w:p><w:pPr><w:spacing w:after="80"/>{alignment}</w:pPr><w:r><w:rPr>'
        f'<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman"/>{emphasis}<w:sz w:val="{size}"/>'
        f'</w:rPr><w:t xml:space="preserve">{value}</w:t></w:r></w:p>'
    )


def protocol_docx(day: date, protocol: Protocol) -> bytes:
    if protocol.error:
        raise documents.DocumentError(protocol.error)
    widths = (530, 2200, 2480, 2250, 1750)
    rows = [("№", "Дело и дата акта", "Должник", "Арбитражный управляющий", "Решение")]
    for entry in protocol.entries:
        draft = entry.draft
        values = draft.values
        refusal = values.get("workflow_mode") == "refusal"
        rows.append((
            str(values["protocol_item_number"]), f"{draft.case_number}, {values['case_date']}",
            draft.debtor_card.display_name, "—" if refusal else values["practitioner"],
            "Отказ" if refusal else "Представить кандидатуру",
        ))
    table_rows = []
    for index, row in enumerate(rows):
        repeat = "<w:tblHeader/>" if not index else ""
        cells = "".join(
            f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/></w:tcPr>'
            f'{_paragraph(value, bold=not index)}</w:tc>'
            for value, width in zip(row, widths, strict=True)
        )
        table_rows.append(f"<w:tr><w:trPr><w:cantSplit/>{repeat}</w:trPr>{cells}</w:tr>")
    grid = "".join(f'<w:gridCol w:w="{width}"/>' for width in widths)
    borders = "".join(
        f'<w:{side} w:val="single" w:sz="4" w:color="B0B0B0"/>'
        for side in ("top", "left", "bottom", "right", "insideH", "insideV")
    )
    xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        + _paragraph("ПРОЕКТ ПРОТОКОЛА", size=32, bold=True, centered=True)
        + _paragraph(f"№ {protocol.number} от {day:%d.%m.%Y}", size=26, bold=True, centered=True)
        + _paragraph(f"По сверенным выпискам. Всего пунктов: {len(protocol.entries)}.")
        + f'<w:tbl><w:tblPr><w:tblW w:w="9210" w:type="dxa"/><w:tblBorders>{borders}</w:tblBorders>'
          f'<w:tblLayout w:type="fixed"/></w:tblPr><w:tblGrid>{grid}</w:tblGrid>'
        + "".join(table_rows)
        + '</w:tbl><w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
          '<w:pgMar w:top="1134" w:right="1348" w:bottom="1134" w:left="1348"/></w:sectPr></w:body></w:document>'
    )
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CT)
        archive.writestr("_rels/.rels", _RELS)
        archive.writestr("word/document.xml", xml.encode("utf-8"))
    return out.getvalue()


def write_day_archive(
    db: Session, output: BinaryIO, day: date, entries: list[DayEntry], *, for_folder: bool = False,
) -> None:
    root = day.strftime("%d.%m.%Y")
    included = {entry.draft.id: entry for entry in entries if entry.verified}
    total = 0
    with ZipFile(output, "w", ZIP_STORED if for_folder else ZIP_DEFLATED) as archive:
        for folder in FOLDERS:
            archive.mkdir(f"{root}/{folder}")
        if included:
            files = db.execute(select(
                AssignmentDocument.assignment_id, AssignmentDocument.kind, AssignmentDocument.original_docx,
                AssignmentDocument.pdf,
            ).where(
                AssignmentDocument.assignment_id.in_(included),
                AssignmentDocument.reviewed_at.is_not(None),
                AssignmentDocument.kind != "consent",
            ).order_by(AssignmentDocument.assignment_id, AssignmentDocument.kind).execution_options(yield_per=4))
            for assignment_id, kind, original, pdf in files:
                entry = included[assignment_id]
                if kind not in entry.verified:
                    continue
                folder = "выписки" if kind == entry.extract else "информация" if kind == "eligibility" else "сопроводительные"
                stem = f"{_safe_name(entry.draft.case_number)} - {assignment_id}"
                total += len(original or pdf) + (len(pdf) if entry.ready_to_send else 0)
                if total > _MAX_ARCHIVE_BYTES:
                    raise documents.DocumentError("Архив за день превышает 512 МБ.")
                original_suffix = ".docx" if original is not None else ".pdf"
                archive.writestr(f"{root}/{folder}/{stem}{original_suffix}", original or pdf)
                if entry.ready_to_send:
                    archive.writestr(f"{root}/отправка/{stem}/{entry.expected[kind]}.pdf", pdf)
        names = set()
        for protocol in day_protocols(entries).values():
            if protocol.error:
                continue
            name = protocol_filename(day, protocol.number)
            if name.casefold() in names:
                name = f"Назначение {protocol.entries[0].draft.id} - {name}"
            names.add(name.casefold())
            archive.writestr(f"{root}/протоколы/{name}", protocol_docx(day, protocol))
