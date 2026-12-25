"""Validate browser-acquired sources and bind them to one local task occurrence."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from urllib.parse import urlsplit

from sro_robot.core.deepseek import ClosedHearingNotice, DeepSeekError
from sro_robot.core.extract import ACT_CAPTION_DATE_SOURCE, normalize_document_case_number

SOURCE_KEY = "_kad_source_v1"
OFFICE_INSPECTION = "office_pdf_inspection"
PDF_DATE_CHECK = "employee_selected_for_pdf_date_check"
STORED_PDF_DATE_CHECK = "employee_rechecked_stored_pdf"
ACT_DATE_MISMATCH = "Дата акта в PDF не совпала с запросом КАД. Проверьте дату акта и выбранный документ."
ACT_DATE_CAPTION_UNVERIFIED = "Не удалось подтвердить номер дела и дату по заголовку на первой странице PDF."
CLOSED_NOTICE = ClosedHearingNotice.employee_message
LEGACY_CASE_MESSAGE = "Номер дела в PDF не совпал с запросом КАД. Проверьте выбранный судебный акт."
MISMATCH_MESSAGES = {
    "case": "В акте распознан другой номер дела. Сверьте его с номером из КАД.",
    "case missing": "Не удалось прочитать номер дела на первой странице.",
    "act date": ACT_DATE_MISMATCH,
    "act date caption": ACT_DATE_CAPTION_UNVERIFIED,
}
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def failure_message(error: str | None) -> str:
    """Only operator-safe explanations can reach the queue and review."""
    if error == LEGACY_CASE_MESSAGE:
        return "Номер дела не подтверждён. Сверьте первую страницу с номером из КАД."
    if error in (CLOSED_NOTICE, DeepSeekError.employee_message):
        return error
    if error and error.startswith("DeepSeek не смог обработать документ"):
        return "Сервис распознавания не вернул данные. Проверьте, есть ли в файле текст акта."
    if error in MISMATCH_MESSAGES.values():
        return error
    if error and ("Timeout" in error or "Deadline" in error or "ограничение времени" in error):
        return "Не хватило времени на распознавание PDF. Попробуйте ещё раз."
    return "Не удалось извлечь данные из PDF. Проверьте, что документ открывается и текст читается."


class KadDocumentMismatch(ValueError):
    """The local parser did not confirm the requested case or act date."""

    def __init__(self, field: str):
        self.field = field
        self.employee_message = MISMATCH_MESSAGES[field]
        super().__init__(f"KAD document {field} mismatch")


def requires_pdf_date_check(source: dict) -> bool:
    return source.get("selectionReason") in (PDF_DATE_CHECK, STORED_PDF_DATE_CHECK)


def validate_source(value: dict, *, allow_stored_pdf: bool = False) -> dict:
    if not isinstance(value, dict):
        raise ValueError("invalid_source")
    if value.get("candidateInventoryComplete") is not False:
        raise ValueError("inventory_not_confirmed")
    number = value.get("caseNumber")
    if not isinstance(number, str) or not re.fullmatch(r"А\d{1,3}-\d+/\d{4}", number) or len(number) > 64:
        raise ValueError("invalid_case")
    run = value.get("requestId")
    if not isinstance(run, str) or not re.fullmatch(UUID, run, re.I):
        raise ValueError("invalid_run")

    def url(raw: str, pattern: str) -> str:
        if not isinstance(raw, str) or len(raw) > 2048 or re.search(r"[\s\\]", raw):
            raise ValueError("invalid_url")
        parsed = urlsplit(raw)
        if (parsed.scheme != "https" or parsed.netloc != "kad.arbitr.ru"
                or parsed.query or parsed.fragment or not re.fullmatch(pattern, parsed.path, re.I)):
            raise ValueError("invalid_url")
        return raw

    card = url(value.get("cardUrl"), rf"/Card/{UUID}")
    card_id = card.rsplit("/", 1)[1]
    pattern = rf"/Kad/PdfDocument/{re.escape(card_id)}/{UUID}/[^/]+\.pdf"
    candidates = value.get("candidates")
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= 100:
        raise ValueError("ambiguous_documents")

    def act_date(raw):
        if raw is None or raw == "":
            return None
        if not isinstance(raw, str) or not re.fullmatch(r"[1-9]\d{3}-\d{2}-\d{2}", raw):
            raise ValueError("invalid_act_date")
        try:
            date.fromisoformat(raw)
        except ValueError:
            raise ValueError("invalid_act_date") from None
        return raw

    requested_date = act_date(value.get("actDate"))
    selected = url(value.get("selectedUrl"), pattern)
    normalized = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            raise ValueError("invalid_candidate")
        candidate_url = url(candidate.get("url"), pattern)
        label = candidate.get("label")
        if not isinstance(label, str) or not label.strip() or len(label) > 2000:
            raise ValueError("invalid_label")
        candidate_date = act_date(candidate.get("actDate"))
        normalized.append({"url": candidate_url, "label": label,
                           **({"actDate": candidate_date} if candidate_date else {})})
    if len({item["url"] for item in normalized}) != len(normalized):
        raise ValueError("invalid_candidates")
    reason = value.get("selectionReason")
    selected_candidate = next((item for item in normalized if item["url"] == selected), None)
    if not selected_candidate:
        raise ValueError("invalid_selection")
    # A single visible PDF can enter local inspection. Its legal type and
    # debtor are unknown until recognition, even if its title looks suitable.
    if reason == OFFICE_INSPECTION:
        if requested_date or len(normalized) != 1:
            raise ValueError("invalid_inspection")
    elif reason == STORED_PDF_DATE_CHECK and allow_stored_pdf:
        if not requested_date or any(
            item["url"] != selected and item.get("actDate") == requested_date for item in normalized
        ):
            raise ValueError("invalid_selection")
    elif reason == PDF_DATE_CHECK:
        if not requested_date or any(item.get("actDate") == requested_date for item in normalized):
            raise ValueError("invalid_selection")
    elif reason == "employee_selected_visible_document":
        if requested_date and selected_candidate.get("actDate") != requested_date:
            raise ValueError("invalid_selection")
    else:
        raise ValueError("invalid_reason")
    return {"provider": "kad.arbitr.ru", "requestId": run, "caseNumber": number,
            "candidateInventoryComplete": False,
            "cardUrl": card, "selectedUrl": selected, "candidates": normalized,
            "selectionReason": reason, **({"actDate": requested_date} if requested_date else {})}


def source_digest(source: dict) -> str:
    return hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _literal_on_first_page(field) -> bool:
    start = getattr(field, "source_start", None)
    end = getattr(field, "source_end", None)
    variant = getattr(field, "source_variant", None)
    return (
        getattr(field, "source_page", None) == 1
        and not getattr(field, "warning", None)
        and type(variant) is int and variant >= 0
        and type(start) is int and type(end) is int and 0 <= start < end
    )


def inspection_caption_matches(source: dict, card) -> bool:
    """Use only after check_case. Chronology dates never supply a missing PDF date."""
    caption = (card.doc_type, card.case_number, card.doc_date)
    if not all(_literal_on_first_page(field) for field in caption):
        return False
    if len({field.source_variant for field in caption}) != 1:
        return False
    if card.doc_type.value != "определение" or card.doc_date.source != ACT_CAPTION_DATE_SOURCE:
        return False
    try:
        printed = datetime.strptime(card.doc_date.value, "%d.%m.%Y").date().isoformat()
    except (ValueError, TypeError):
        return False
    listed = source["candidates"][0].get("actDate")
    return not listed or listed == printed


def check_case(source: dict | None, card) -> None:
    if source is None:
        return
    validated = validate_source(source, allow_stored_pdf=True)
    expected = validated["caseNumber"]
    verify_pdf_date = requires_pdf_date_check(validated)
    case = getattr(card, "case_number", None)
    actual = getattr(case, "value", None)
    if not actual:
        raise KadDocumentMismatch("case missing")
    if normalize_document_case_number(str(actual)) != expected:
        raise KadDocumentMismatch("case")

    requested_date = validated.get("actDate")
    if requested_date:
        document_date = getattr(card, "doc_date", None)
        actual_date = getattr(document_date, "value", None)
        try:
            parsed_date = datetime.strptime(str(actual_date), "%d.%m.%Y").date().isoformat()
        except (ValueError, TypeError):
            parsed_date = None
        if parsed_date != requested_date:
            raise KadDocumentMismatch("act date")
        if verify_pdf_date and (
            not _literal_on_first_page(case) or not _literal_on_first_page(document_date)
            or getattr(document_date, "source", None) != ACT_CAPTION_DATE_SOURCE
        ):
            raise KadDocumentMismatch("act date caption")
