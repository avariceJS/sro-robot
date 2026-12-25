"""Conservative source checks for Office suggestions. Never grant write authority."""
import re

from .extract import (
    ACT_CAPTION_DATE_SOURCE, _date_candidates, _locate_case_number,
    _role_evidence, _role_identity_key, _scoped_address,
)
from .models import DebtorCard

LABELS = {
    "name": "Проверьте полное ФИО без прежней фамилии",
    "role": "Нет однозначной привязки ФИО к должнику",
    "inn": "Проверьте ИНН должника и контрольные цифры",
    "address": "Сверьте адрес целиком, включая дом и квартиру",
    "kind": "Проверьте тип адреса",
    "case": "Сверьте номер дела с первой страницей",
    "date": "Сверьте дату акта с первой страницей и КАД",
    "source": "Нужна сверка с оригиналом",
    "changed": "После распознавания поля изменились",
    "conflict": "Повторный разбор дал другие значения",
}
CHECKED = ("case_number", "doc_date", "last_name", "first_name", "middle_name", "inn", "address", "address_kind")


def normalized(text):
    return " ".join((text or "").casefold().replace("ё", "е").split())


def issues(card: DebtorCard, expected_case: str | None) -> list[str]:
    text = card.raw_text or ""
    first = text.partition("\f")[0]
    problems = []
    if not text.strip():
        problems.append("source")
    if any(field.warning or not re.fullmatch(r"[а-яё]+(?:[-‑][а-яё]+)*", field.value or "", re.I)
           for field in (card.last_name, card.first_name, card.middle_name)):
        problems.append("name")
    role = _role_evidence(text) if text else None
    if not role or role.warning or not role.fio or _role_identity_key(role.fio) != _role_identity_key(card.fio):
        problems.append("role")
        direct = []
    else:
        direct = role.direct_sections
    sections = [normalized(section) for section in direct]
    inn = card.form_inn
    if (not inn or card.inn.warning or not any(
            re.search(r"\bинн\s*[:№]?\s*" + re.escape(inn) + r"(?!\d)", section) for section in sections)):
        problems.append("inn")
    address = normalized(card.address.value)
    # A literal substring can silently omit the postcode or apartment. Compare
    # the whole delimited debtor address and its label, including wrapped lines.
    scoped = [_scoped_address(section) for section in direct]
    addresses = {normalized(value) for value, _, _ in scoped if value}
    kinds = {kind for _, kind, _ in scoped if kind}
    if address or "registration" in kinds or card.address.source != "registration_omitted":
        if (not address or card.address.warning or addresses != {address}
                or any(warning for _, _, warning in scoped)
                or not re.search(r"\b(?:дом|д|вл|владение)\.?\s*\d", address)
                or not any(address in section for section in sections)):
            problems.append("address")
        if not card.address_kind.value or card.address_kind.warning or kinds != {card.address_kind.value}:
            problems.append("kind")
    case = card.case_number.value
    verified_short = (case == expected_case and card.case_number.source == "kad_abbreviated_case_caption"
                      and card.case_number.source_page == 1)
    if (not case or card.case_number.warning or (expected_case and case != expected_case)
            or not (verified_short or _locate_case_number(first, case))):
        problems.append("case")
    dates = {entry[0] for entry in _date_candidates(first)}
    if (not card.doc_date.value or card.doc_date.warning or card.doc_date.value not in dates
            or (card.doc_date.source != ACT_CAPTION_DATE_SOURCE and len(dates) != 1)):
        problems.append("date")
    return problems
