"""Извлечение полей карточки должника из распознанного текста.

OCR даёт несколько вариантов текста одного документа. Каждый вариант парсится
отдельно, а итоговое значение поля выбирается голосованием с приоритетом
значений, прошедших контрольную сумму.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Iterator, Optional

from . import morph, person_attributes, validators
from .address import COMBINED_ADDRESS_LABEL, STREET_RE, UNIT_NUMBER_PATTERN
from .person_attributes import (
    REGISTRATION_LABEL, detect_person_attributes, join_wrapped_administrative_words,
)
from .models import DebtorCard, Field

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
MONTHS_RE = "|".join(MONTHS)

DOC_TYPES = {
    "ОПРЕДЕЛЕНИЕ": "определение",
    "РЕШЕНИЕ": "решение",
    "ЗАЯВЛЕНИЕ": "заявление",
    "ПОСТАНОВЛЕНИЕ": "постановление",
    "УВЕДОМЛЕНИЕ": "уведомление",
}

# Match whole Cyrillic tokens. Orthographic hyphens join parts; an uncertain
# dash must not expose the remainder as another person's surname.
WORD = (
    r"(?<![\w‐‑‒–—−-])[А-ЯЁ][а-яёА-ЯЁ]+"
    r"(?:[-‐‑][а-яёА-ЯЁ]+)*(?![\w‐‑‒–—−-])"
)
DEBTOR_LABEL = re.compile(r"\bдолжник(?:а|у|ом|е|и|ов|ами|ах)?\b\s*[:—-]?", re.I)
IN_RELATION = re.compile(r"\bв\s+отношении\s+(?:гражданина|гражданки)\s+", re.I)
SELF_BANKRUPTCY = re.compile(
    rf"\bзаявлени[ея]\s+(?:гражданина\s+|гражданки\s+)?"
    rf"(?P<name>{WORD}\s+{WORD}\s+{WORD})\s+"
    r"о\s+признании\s+себя\s+"
    r"(?:несостоятельн(?:ым|ой)\s*\(\s*)?банкротом",
    re.I,
)
ROLE_BOUNDARY = re.compile(
    r"\b(?:должник\w*|заявител\w*|кредитор\w*|представител\w*|"
    r"(?:финансов\w*|арбитражн\w*|конкурсн\w*)\s+управляющ\w*|"
    r"управляющ\w*|истец\w*|ответчик\w*|взыскател\w*|"
    r"заинтересованн\w*\s+лиц\w*)\b",
    re.I,
)
_SIGNATORY_BOUNDARY = re.compile(
    r"(?:^|(?<=\f))[ \t]*(?:судья\b|сведения[ \t]+об[ \t]+электронной[ \t]+подписи\b|"
    r"(?:документ[ \t]+)?подписан[ао]?[ \t]+(?:усиленной[ \t]+квалифицированной[ \t]+)?"
    r"электронной[ \t]+подписью\b|владелец[ \t]+сертификата\b)",
    re.I | re.M,
)
NON_PERSON_PREFIX = re.compile(
    r"^\s*(?:ООО|АО|ПАО|ЗАО|ОАО|ИП\b|индивидуальн\w*\s+предпринимател\w*|"
    r"(?:федеральн\w*\s+)?государственн\w*\s+унитарн\w*\s+предприят\w*|"
    r"муниципальн\w*\s+унитарн\w*\s+предприят\w*|"
    r"юридическ\w*\s+лиц\w*|организаци\w*)\b",
    re.I,
)
PERSON_PREFIX = re.compile(
    r"^\s*(?:(?:гражданин\w*|гражданк\w*|физическ\w*\s+лиц\w*)\s+)+",
    re.I,
)
# Name components need whitespace or an explicit former-surname parenthesis.
NAME_TRIPLE = re.compile(rf"({WORD})(?:\s*\([^)]*\)\s*|\s+)({WORD})\s+({WORD})")
_OVERLAPPING_NAME_TRIPLE = re.compile(rf"(?={NAME_TRIPLE.pattern})")
NAME_PAIR = re.compile(rf"({WORD})[ \t\r\n]+({WORD})")
_LABELED_TWO_PART_PERSON = re.compile(
    r"\b(?i:граждан(?:ин(?:а|у|ом|е)?|к(?:а|и|е|у|ой))|"
    r"должник(?:а|у|ом|е)?|заявител(?:ь|я|ю|ем|е))\b[ \t]*[:—-]?[ \t]*"
    rf"(?P<name>{WORD}[ \t\r\n]{{1,3}}{WORD})"
    r"(?=[ \t]*(?:[,;(:.]|\r?$|\f))",
    re.M,
)
_PAIR_INN_GAP = r"[ \t]{0,5}(?:\r?\n[ \t]{0,5})?"
_PAIR_INN_LABEL = re.compile(r"ИНН", re.I)
_PAIR_INN_CONTINUATION = re.compile(rf"{_PAIR_INN_GAP}\d")
_UNLABELED_TWO_PART_PERSON_ID = re.compile(
    rf"(?:^|(?<=[;,\n]))[ \t]*(?P<name>{WORD}[ \t]+{WORD})"
    r"[ \t]*,?[ \t]*(?i:ИНН)[ \t]*[:№-]?[ \t]*"
    rf"(?P<inn>\d(?:{_PAIR_INN_GAP}\d){{11}})",
)
ROLE_SOURCE = "debtor_role:v1"
APPLICANT_ROLE_SOURCE = "applicant_role:v1"
_APPLICANT_LABEL = re.compile(r"(?im)^[ \t]*заявитель[ \t]*[:—-][ \t]*")
_APPLICANT_NON_IDENTITY_PREFIX = re.compile(
    r"^(?:по\s+делу|просит|обратил\w*|не\s+явил\w*|судья|секретарь|"
    r"председательствующ\w*|помощник\s+судьи)\b",
    re.I,
)
_PETITIONING_COMPANY = re.compile(
    r"\bпо\s+заявлению\s+"
    r"(?P<name>(?:ООО|ПАО|АО|ЗАО|ОАО)\s*"
    r"(?:«[^»\n]{2,120}»|\"[^\"\n]{2,120}\"))"
    r"(?=\s*(?:\(|,|;|\n|о\s+признании|$))",
    re.I,
)
_APPLICANT_STOP = re.compile(
    r"\b(?:ИНН|ОГРН(?:ИП)?|КПП|СНИЛС|адрес|должник|кредитор|"
    r"представитель|управляющий)\b\s*[:—-]?",
    re.I,
)
APPLICATION_NAME = re.compile(
    rf"\bрассмотрев\s+"
    r"(?:в\s+(?:открытом|закрытом)\s+судебном\s+заседании\s+)?"
    r"(?:без\s+участия\s+представителей\s+сторон\s*,?\s*)?"
    rf"заявлени[ея]\s+(?:гражданина\s+|гражданки\s+)?"
    rf"(?P<name>{WORD}(?:\s*\([^)]*\))?\s+{WORD}\s+{WORD})\b",
    re.I,
)
INSOLVENCY_CASE_NAME = re.compile(
    rf"\bдел\w*\s+о\s+несостоятельности(?:\s*\(\s*банкротств\w*\s*\))?\s+"
    rf"(?P<name>{WORD}(?:\s*\([^)]*\))?\s+{WORD}\s+{WORD})\b",
    re.I,
)
BANKRUPTCY_PERSON_NAME = re.compile(
    rf"\bо\s+(?:банкротстве|признании)\s+(?:гражданина|гражданки)\s+"
    rf"(?P<name>{WORD}(?:\s*\([^)]*\))?\s+{WORD}\s+{WORD})\b",
    re.I,
)
REVERSE_PERSON_DEBTOR_NAME = re.compile(
    rf"(?P<name>{WORD}\s+{WORD}\s+{WORD})\s*"
    r"\(\s*(?:далее\s*[-—]\s*)?должник\s*\)",
    re.I,
)
_REVERSE_PERSON_DEBTOR_SUFFIX = re.compile(
    r"\(\s*(?:далее\s*[-—]\s*)?должник\s*\)", re.I,
)
_SELF_FILING_DEBTOR_ALIAS = re.compile(
    r"\([ \t\r\n]*далее[ \t\r\n]*[-–—:][ \t\r\n]*"
    r"(?:«должник»|„должник“|“должник”|\"должник\"|должник)"
    r"(?:[ \t\r\n]*,[ \t\r\n]*(?:«заявитель»|„заявитель“|“заявитель”|\"заявитель\"|заявитель))?"
    r"[ \t\r\n]*\)[ \t\r\n]+обратил(?:ся|ась)[ \t\r\n]+в[ \t\r\n]+"
    r"(?:арбитражный[ \t\r\n]+)?суд(?:[ \t\r\n]+[а-яё-]+){0,8}?"
    r"[ \t\r\n]+с[ \t\r\n]+заявлением[ \t\r\n]+о[ \t\r\n]+"
    r"(?:сво[её]м[ \t\r\n]+банкротстве|признании[ \t\r\n]+себя[ \t\r\n]+"
    r"(?:несостоятельн(?:ым|ой)[ \t\r\n]*\([ \t\r\n]*)?банкротом)\b",
    re.I,
)
_SELF_FILING_COURT_FINDING = re.compile(
    r"(?im)^[ \t]*(?:(?:арбитражный[ \t]+)?суд[ \t]+)?"
    r"установил[ао]?[ \t]*:[ \t]*\r?\n[ \t\r\n]*\Z",
)


def _reverse_person_debtor_matches(text: str) -> Iterator[re.Match[str]]:
    # The suffix is necessary for every full match. Avoid the unanchored
    # three-word scan when absent; otherwise retain exact matches and offsets.
    if _REVERSE_PERSON_DEBTOR_SUFFIX.search(text) is None:
        return iter(())
    return REVERSE_PERSON_DEBTOR_NAME.finditer(text)


ROLE_CANDIDATE_WARNING = (
    "ФИО и реквизиты найдены в тексте документа; связь с должником проверьте по оригиналу"
)
_PERSON_CONTEXT = re.compile(
    r"(?:гражданин\w*|гражданк\w*|заявител\w*|должник\w*|физическ\w*\s+лиц\w*)",
    re.I,
)
_PERSON_BIOGRAPHY_BOUNDARY = re.compile(
    r"(?:^|(?<=[.;]))[ \t]*(?i:гражданин\w*|гражданк\w*|физическ\w*\s+лиц\w*)"
    r"\b[ \t]*(?:[:—-][ \t]*)?(?=\w)",
    re.M,
)
_OTHER_PERSON_CONTEXT = re.compile(
    r"(?:судь\w*|представител\w*|управляющ\w*|кредитор\w*|истец\w*|"
    r"ответчик\w*|взыскател\w*)",
    re.I,
)
_PRACTITIONER_TYPE = r"(?i:(?:финансовым|конкурсным|временным|внешним|арбитражным)[ \t\r\n]+управляющим)"
_PRACTITIONER_CASE_CONTEXT = r"(?i:в[ \t\r\n]+деле[ \t\r\n]+о[ \t\r\n]+банкротстве)[ \t\r\n]+"
_PRACTITIONER_BEFORE_DEBTOR_LABEL = re.compile(
    rf"\b(?i:утвердить)[ \t\r\n]+{_PRACTITIONER_TYPE}[ \t\r\n]+{_PRACTITIONER_CASE_CONTEXT}\Z",
)
_PATRONYMIC_SHAPE = re.compile(r"(?i:.*(?:ович|евич|ьевич|ич|овна|евна|ьевна|ична|"
                                r"овича|евича|ьевича|ича|овны|евны|ьевны|ичны|"
                                r"овичу|евичу|ичу|овной|евной|ьевной|ичной|"
                                r"овне|евне|ьевне|овну|евну|ьевну|"
                                r"овичем|евичем|ичем|овиче|евиче))$")
_BIRTHPLACE_SPAN = re.compile(r"\bместо\s+рождения\s*[:—-]?\s*[^,;\n]{2,100}", re.I)
logger = logging.getLogger(__name__)
_QUOTE_PAIRS = {"«": "»", '"': '"', "„": "“", "“": "”", "‘": "’"}
_QUOTE_MARK = re.compile('[«»"„“”‘’]')


def _advance_quote(stack: list[str], mark: str) -> None:
    # The curly double mark closes a low-opening quote before it can open an
    # English-style quote. Different nested quote styles retain their pairing.
    if stack and mark == stack[-1]:
        stack.pop()
    elif mark in _QUOTE_PAIRS:
        stack.append(_QUOTE_PAIRS[mark])
    elif not stack:
        # An unmatched closing mark leaves this page's ownership uncertain.
        stack.append("")


def _outside_quotes(text: str, position: int, *, across_pages: bool = False) -> bool:
    prefix = text[:position]
    if not across_pages:
        prefix = prefix.rsplit("\f", 1)[-1]
    stack: list[str] = []
    for match in _QUOTE_MARK.finditer(prefix):
        _advance_quote(stack, match[0])
    return not stack


@dataclass(frozen=True)
class _RoleEvidence:
    fio: str | None = None
    sections: tuple[str, ...] = ()
    section_maps: tuple[tuple[int, ...], ...] = ()
    direct_sections: tuple[str, ...] = ()
    fio_location: tuple[int, int] | None = None
    warning: str | None = None
    nominative: bool = False


def _role_identity_key(name: str) -> tuple[str, ...]:
    parts = tuple(name.split())
    # Only a grammatically valid triplet may unify an oblique occurrence with
    # its nominative form. Unknown or damaged names retain exact separation.
    normalized = morph.person_triplet(parts) if len(parts) == 3 else None
    return tuple(part.casefold() for part in (normalized or parts))


_BLANK_BREAK = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)*")
_PERSONAL_FIELD_LINE = re.compile(
    r"^(?:ИНН\b|СНИЛС\b|адрес(?:а)?\b|проживающ\w*\s+по\s+адресу\b)",
    re.I,
)


def _page_window_end(text: str, start: int, end: int) -> int:
    page_end = text.find("\f", start, end)
    return end if page_end < 0 else page_end


def _unlabeled_pair_id_clauses(text: str, start: int, end: int) -> Iterator[re.Match[str]]:
    if _PAIR_INN_LABEL.search(text, start, end) is None:
        return
    for match in _UNLABELED_TWO_PART_PERSON_ID.finditer(text, start, end):
        # Use the existing grouped INN reader's character budget. A caller's
        # scan edge cannot turn a longer number into a valid 12-digit prefix.
        if len(match['inn']) > 17 or _PAIR_INN_CONTINUATION.match(text, match.end('inn')):
            continue
        if (morph.person_pair(tuple(match.group("name").split()))
                and valid_person_inn(validators.digits(match.group("inn")))
                and _outside_quotes(text, match.start("name"))):
            yield match


def _personal_section_end(text: str, start: int, end: int, *, after_name: bool = False) -> int:
    end = _page_window_end(text, start, end)
    for boundary in (ROLE_BOUNDARY, _SIGNATORY_BOUNDARY):
        if marker := boundary.search(text, start, end):
            end = marker.start()
    if next_person := _LABELED_TWO_PART_PERSON.search(text, start, end):
        end = next_person.start()
    if after_name and (next_person := _PERSON_BIOGRAPHY_BOUNDARY.search(text, start, end)):
        # A malformed next name still ends this occurrence's field ownership.
        end = next_person.start()
    for next_person in _unlabeled_pair_id_clauses(text, start, end):
        # A clause containing a literal surname/name pair and its valid INN
        # closes earlier ownership without establishing a new debtor role.
        end = next_person.start("name")
        break
    return end


def _bounded_personal_continuation(
    candidate: str,
) -> tuple[str, str, str | None, tuple[int, ...]]:
    """Cross formatting blanks only into immediate debtor-field lines.

    The direct pre-blank section is retained separately: a field found only
    after a blank cannot establish its own debtor provenance for automation.
    """
    block_spans = []
    cursor = 0
    for separator in _BLANK_BREAK.finditer(candidate):
        if len(block_spans) == 4:
            break
        block_spans.append((cursor, separator.start()))
        cursor = separator.end()
    block_spans.append((cursor, len(candidate)))
    direct_start, direct_end = block_spans[0]
    direct = candidate[direct_start:direct_end]
    extended = direct
    source_map = list(range(direct_start, direct_end))

    def nonempty_lines(block_start: int, block_end: int) -> list[tuple[str, int, int]]:
        found = []
        line_start = block_start
        for raw_line in candidate[block_start:block_end].splitlines(keepends=True):
            line = raw_line.rstrip("\r\n")
            stripped = line.strip()
            if stripped:
                leading = len(line) - len(line.lstrip())
                found.append((stripped, line_start + leading, line_start + leading + len(stripped)))
            line_start += len(raw_line)
        return found

    for block_start, block_end in block_spans[1:4]:
        line_spans = nonempty_lines(block_start, block_end)
        if not line_spans:
            break
        lines = [line for line, _start, _end in line_spans]
        wrapped_address = (
            bool(_ADDRESS_WRAPPED_STREET.match(lines[0]))
            and bool(_ADDRESS_LABEL.search(extended))
            and not _ADDRESS_HOUSE.search(extended)
        )
        if not _PERSONAL_FIELD_LINE.match(lines[0]) and not wrapped_address:
            break
        selected: list[tuple[str, int, int]] = []
        for (line, line_start, line_end) in line_spans:
            if ROLE_BOUNDARY.search(line) or NAME_TRIPLE.search(line):
                return extended, direct, "Другое лицо или роль после полей должника", tuple(source_map)
            address_wrap = False
            if selected and (
                wrapped_address or any(_ADDRESS_LABEL.match(previous[0]) for previous in selected)
            ):
                address_wrap = bool(
                    _ADDRESS_CONTINUATION.match(line)
                    or _ADDRESS_WRAPPED_STREET.match(line)
                    or (selected[-1][0].endswith(("ул.", "улица")) and _ADDRESS_HOUSE.search(line))
                )
            elif wrapped_address:
                address_wrap = bool(_ADDRESS_WRAPPED_STREET.match(line))
            if _PERSONAL_FIELD_LINE.match(line) or address_wrap:
                selected.append((line, line_start, line_end))
            else:
                break
        extended += "\n" + "\n".join(line for line, _start, _end in selected)
        source_map.append(selected[0][1])
        for index, (_line, line_start, line_end) in enumerate(selected):
            if index:
                source_map.append(line_start)
            source_map.extend(range(line_start, line_end))
        if len(selected) != len(lines):
            break
    return extended, direct, None, tuple(source_map)


def _role_evidence(text: str) -> _RoleEvidence:
    """Find one named person in explicit debtor context, never an applicant fallback."""
    # start, first position eligible for a later role boundary, nominative,
    # name-only, decisive role position. A bankruptcy subject names the debtor,
    # but narrative after that name cannot establish ownership of an identifier.
    anchors: list[tuple[int, int, bool, bool, int]] = []
    for marker in DEBTOR_LABEL.finditer(text):
        if "\f" in marker[0]:
            continue
        prefix = text[max(0, marker.start() - 80) : marker.start()].rsplit("\f", 1)[-1]
        if _PRACTITIONER_BEFORE_DEBTOR_LABEL.search(prefix) or re.search(
            r"(?:представител\w*|управляющ\w*|кредитор\w*)"
            r"(?:\s+[а-яё]+){0,2}[\s-]+$",
            prefix,
            re.I,
        ):
            continue
        anchors.append((marker.end(), marker.end(), marker.group().strip(" :—-").casefold() == "должник", False, marker.start()))
    anchors.extend((marker.end(), marker.end(), False, False, marker.start())
                   for marker in IN_RELATION.finditer(text) if "\f" not in marker[0])
    anchors.extend((marker.start("name"), marker.start("name"), False, False, marker.start())
                   for marker in SELF_BANKRUPTCY.finditer(text) if "\f" not in marker[0])
    for marker in _reverse_person_debtor_matches(text):
        if "\f" in marker[0]:
            continue
        prefix = re.split(r"[\n\f.;,]", text[max(0, marker.start() - 100):marker.start()])[-1]
        if _OTHER_PERSON_CONTEXT.search(prefix):
            continue
        role_start = marker.start() + marker[0].casefold().rfind("должник")
        anchors.append((marker.start("name"), marker.end(), True, False, role_start))
    for marker in BANKRUPTCY_PERSON_NAME.finditer(text):
        # "О признании гражданина X" alone can describe a claim whose
        # disposition is elsewhere. Require the bankruptcy predicate.
        if "\f" in marker[0]:
            continue
        if "банкротстве" not in marker.group().casefold() and not re.match(
            r"\s+(?:несостоятельным\s*\(\s*)?банкротом\b",
            text[marker.end():_page_window_end(text, marker.end(), marker.end() + 80)], re.I,
        ):
            continue
        anchors.append((marker.start("name"), marker.end(), False, True, marker.start()))
    if not anchors:
        return _RoleEvidence(warning="Не установлена явная роль должника-физлица")

    named_sections: list[tuple[str, str, tuple[int, ...], str, tuple[int, int] | None, bool]] = []
    for start, search_from, nominative_label, name_only, role_start in sorted(set(anchors)):
        # Literal quoted text can name a person without establishing a current
        # debtor role. Check the role, not quotation inside the person's name.
        if not _outside_quotes(text, role_start) or not _party_context_current(text, role_start):
            continue
        end = search_from if name_only else _personal_section_end(text, search_from, min(len(text), start + 500))
        section, direct, boundary_warning, relative_map = _bounded_personal_continuation(text[start:end])
        if boundary_warning:
            return _RoleEvidence(warning=boundary_warning)
        if NON_PERSON_PREFIX.match(section):
            return _RoleEvidence(warning="Указан должник другого типа")
        without_prefix = PERSON_PREFIX.sub("", section, count=1)
        name_section = without_prefix.lstrip(" :—-\t\n")
        first = NAME_TRIPLE.match(name_section)
        if first is None:
            # Court acts often mention an unnamed "должник/должнику" before a
            # later explicit debtor card. That generic mention cannot defeat
            # the directly labelled identity found later in the same text.
            # A capitalized but damaged identity after a debtor label is
            # different: it may be a second debtor and must block promotion.
            if re.match(WORD, without_prefix.lstrip(" :—-\t\n")):
                return _RoleEvidence(warning="ФИО должника неполное или повреждено")
            continue
        # A three-token prefix cannot establish a longer personal name. Keep
        # same-line multipart names out of the authoritative triplet path;
        # recognized field/role labels still close the name normally.
        tail = name_section[first.end():]
        if re.match(rf"[ \t]+(?:{WORD}|(?i:оглы|кызы)\b)", tail):
            remainder = tail.lstrip(" \t")
            if not (
                _PERSONAL_FIELD_LINE.match(remainder)
                or person_attributes._PERSONAL_LABEL.match(remainder)
                or _ADDRESS_LABEL.match(remainder)
                or ROLE_BOUNDARY.match(remainder)
                or _OTHER_PERSON_CONTEXT.match(remainder)
            ):
                return _RoleEvidence(warning="ФИО должника содержит больше трёх компонентов")
        name = " ".join(first.groups())
        if any(stop in name.lower() for stop in ("суд", "кодекс", "закон", "ассоциаци")):
            return _RoleEvidence(warning="Неоднозначное ФИО должника")
        # Another person can appear after the debtor's INN or address without
        # a fresh role label. Do not attach those fields to the first name.
        other_names = {" ".join(match.groups()) for match in NAME_TRIPLE.finditer(without_prefix)}
        if other_names - {name}:
            return _RoleEvidence(warning="Несколько лиц в секции должника")
        direct_name_start = direct.find(first.group(0))
        name_location = (
            (start + direct_name_start, start + direct_name_start + len(first.group(0)))
            if direct_name_start >= 0 else None
        )
        named_sections.append((
            name, section, tuple(start + offset for offset in relative_map), direct, name_location,
            nominative_label and "(" not in first.group(0),
        ))

    if not named_sections:
        return _RoleEvidence(warning="ФИО должника не связано с ролью")
    if len({_role_identity_key(item[0]) for item in named_sections}) != 1:
        return _RoleEvidence(warning="Несколько разных должников")
    selected = next((item for item in named_sections if item[5]), named_sections[0])
    return _RoleEvidence(
        selected[0],
        tuple(item[1] for item in named_sections),
        section_maps=tuple(item[2] for item in named_sections),
        direct_sections=tuple(item[3] for item in named_sections),
        fio_location=next((item[4] for item in named_sections if item[4] is not None), None),
        nominative=selected[5],
    )


@dataclass(frozen=True)
class _ApplicationCandidate:
    name: str
    name_location: tuple[int, int]
    anchor_kind: str = "application"
    inn: str | None = None
    snils: str | None = None
    address: str | None = None
    address_kind: str | None = None
    address_partial: bool = False
    address_display_only: bool = False
    birth_date: str | None = None
    birth_place: str | None = None
    inn_location: tuple[int, int] | None = None
    snils_location: tuple[int, int] | None = None
    address_location: tuple[int, int] | None = None
    birth_date_location: tuple[int, int] | None = None
    birth_place_location: tuple[int, int] | None = None
    role_location: tuple[int, int] | None = None
    normalized_name: tuple[str, str, str] | None = None
    address_case_number: str | None = None


_DECISION_HEADING = re.compile(r"(?:^|(?<=\f))[ \t]*р[ \t]*е[ \t]*ш[ \t]*и[ \t]*л[ао]?[ \t]*:[ \t]*\r?$", re.I | re.M)
_DECISION_TITLE = re.compile(
    r"(?:^|(?<=\f))[ \t]*р[ \t]*е[ \t]*ш[ \t]*е[ \t]*н[ \t]*и[ \t]*е[ \t]*\r?$",
    re.I | re.M,
)
_OTHER_ACT_TITLE = re.compile(
    r"(?:^|(?<=\f))[ \t]*(?:(?P<determination>о[ \t]*п[ \t]*р[ \t]*е[ \t]*д[ \t]*е[ \t]*л[ \t]*е[ \t]*н[ \t]*и[ \t]*е)|"
    r"п[ \t]*о[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*л[ \t]*е[ \t]*н[ \t]*и[ \t]*е)[ \t]*\r?$",
    re.I | re.M,
)
_OPERATIVE_NAME = rf"{WORD}(?:[ \t]*\({WORD}\))?[ \t\r\n]+{WORD}[ \t\r\n]+{WORD}"
_REGISTRATION_RESIDENCE_LABEL = r"\bадрес[ \t]+регистрации[ \t]*(?P<adjunct>\([ \t]*проживания[ \t]*\))(?=[ \t]*:)"
_REGISTRATION_RESIDENCE_ADJUNCT = re.compile(_REGISTRATION_RESIDENCE_LABEL, re.I)
_COMBINED_ADDRESS_BEFORE_VALUE = re.compile(rf"{COMBINED_ADDRESS_LABEL}[ \t\r\n]*\Z", re.I)
_OPERATIVE_BIOGRAPHY = rf"(?:[^()\f«»\"“”]|\([ \t]*(?:ИНН|СНИЛС)[ \t]*\)|{_REGISTRATION_RESIDENCE_LABEL}){{1,500}}"
_PARENTHESIZED_POSTAL_BIOGRAPHY = re.compile(rf"\((?P<body>{_OPERATIVE_BIOGRAPHY})\)", re.I)
_ATTACHED_PERSONAL_BIOGRAPHY = re.compile(rf"[ \t\r\n]*{_PARENTHESIZED_POSTAL_BIOGRAPHY.pattern}", re.I)
_FINANCIAL_REPORT_SUBJECT = re.compile(
    r"\b(?:ознакомившись\s+с\s+отч[её]том|рассмотрев\s+отч[её]т)"
    r"\s+финансового\s+управляющего\s+"
    rf"(?P<name>{_OPERATIVE_NAME})\s*\((?P<bio>{_OPERATIVE_BIOGRAPHY})\)\s+"
    rf"(?P<manager>{_OPERATIVE_NAME})\s+о\s+результатах\s+(?:процедуры\s+)?"
    r"реализации\s+имущества\s+граждан(?:ина|ки)\b",
    re.I,
)
_BANKRUPTCY_FINDING_SUBJECT = re.compile(
    rf"(?P<name>{_OPERATIVE_NAME})\s+признан[а]?\s+несостоятельн(?:ым|ой)"
    r"\s*\(\s*банкротом\s*\)",
    re.I,
)
_PETITION_BIOGRAPHY = re.compile(
    rf"\bзаявлени[ея][ \t]+(?:граждан(?:ина|ки)[ \t]+)?"
    rf"(?P<name>{WORD}[ \t]+{WORD}[ \t]+{WORD})[ \t]*"
    r"\((?P<bio>[ \t]*\d{2}\.\d{2}\.\d{4}[^()\f«»\"“”]{1,460})\)",
    re.I,
)
_PETITION_INN_LABEL = re.compile(r"\bИНН\s*[:№–—-]?\s*$", re.I)
_PETITION_SNILS_LABEL = re.compile(r"\bСНИЛС\s*[:–—-]?\s*№?\s*$", re.I)
_OPERATIVE_APPLICATION_RULING = re.compile(
    rf"[ \t\r\n]*(?:\d{{1,2}}[.)][ \t]*)?заявление\s+"
    rf"(?:(?P<person_kind>гражданки|гражданина)\s+)?(?P<name>{_OPERATIVE_NAME})\s+"
    rf"(?:\((?P<bio>{_OPERATIVE_BIOGRAPHY})\)[ \t\r\n]+)?"
    r"о\s+признании\s+(?P<pronoun>его|е[её]|себя)\s+несостоятельн(?P<ending>ым|ой)\s*"
    r"\(\s*банкротом\s*\)\s+(?:признать\s+обоснованным|удовлетворить)[ \t]*\.[ \t]*\r?\n",
    re.I,
)
_OPERATIVE_NUMBERED_APPLICATION = re.compile(
    r"[ \t\r\n]*1\.[ \t]*заявление[ \t]+удовлетворить[ \t]*\.[ \t]*\r?\n(?=[ \t]*2\.[ \t]*признать\b)", re.I,
)
_OPERATIVE_PERSON = re.compile(
    rf"[ \t\r\n]*(?:\d{{1,2}}[.)][ \t]*)?(?P<verb>признать)[ \t\r\n]+"
    rf"(?:гражданин[ау][ \t\r\n]+)?"
    rf"(?P<name>{_OPERATIVE_NAME})"
    rf"[ \t\r\n]*\((?P<bio>{_OPERATIVE_BIOGRAPHY})\)"
    r"[ \t\r\n]+несостоятельн(?P<ending>ым|ой)[ \t\r\n]*"
    r"\([ \t\r\n]*банкротом[ \t\r\n]*\)[ \t]*",
    re.I,
)
_OTHER_OPERATIVE_PERSON = re.compile(r"\bпризнать\b", re.I)
_OPERATIVE_END = re.compile(r"(?:[.;]|\f|\Z|\r?\n(?![ \t\r\n]*и\b))", re.I)
_PROCEDURE_CONTINUATION = re.compile(
    rf"[ \t\r\n]*и\s+ввести\s+(?:в\s+отношении\s+(?:граждан(?:ина|ки)|(?P<pronoun>не[её]|него))\s+)?"
    rf"процедуру\s+реализации\s+имущества"
    rf"(?:\s+(?:гражданина|гражданки)(?:\s+(?P<duration>сроком\s+на\s+"
    r"(?:\d{1,2}|один|два|три|четыре|пять|шесть|семь|восемь|девять|десять|одиннадцать|двенадцать)"
    r"\s+месяц(?:а|ев)?)(?=[ \t]*(?:[,—–-]|до\b|[.;]|\r?\n|\f|\Z))"
    rf"|\s+(?P<name>{_OPERATIVE_NAME}))|\s+сроком\s+до\s+"
    rf"(?P<until_date>\d{{2}}\.\d{{2}}\.\d{{4}}|(?P<until_day>\d{{1,2}})[ \t]+"
    rf"(?P<until_month>{MONTHS_RE})[ \t]+(?P<until_year>\d{{4}})[ \t]+года\b))?[ \t]*",
    re.I,
)
_PROCEDURE_UNTIL = re.compile(r"(?:[,—–-]\s*)?до\b", re.I)
_FOREIGN_BIOGRAPHY_PERSON = re.compile(
    r"\b(?:супруг\w*|родител\w*|опекун\w*|нотариус\w*|доверенност\w*|соза[её]мщик\w*)\b",
    re.I,
)
_OPERATIVE_FIELD_SEPARATOR = r"(?:^|[,;])\s*"
_OPERATIVE_INN_LABEL = re.compile(
    _OPERATIVE_FIELD_SEPARATOR + r"(?:\(\s*ИНН\s*\)|ИНН)\s*[:№–—-]?\s*$", re.I,
)
_OPERATIVE_SNILS_LABEL = re.compile(
    _OPERATIVE_FIELD_SEPARATOR
    + r"(?:страховой\s+номер\s+индивидуального\s+лицевого\s+сч[её]та\s+)?"
    r"(?:\(\s*СНИЛС\s*\)|СНИЛС)\s*[:–—-]?\s*№?\s*$", re.I,
)
_OPERATIVE_BIRTH_DATE_LABEL = re.compile(
    _OPERATIVE_FIELD_SEPARATOR + r"дата\s+рождения\s*[:—-]?\s*$", re.I,
)
_OPERATIVE_RESIDENCE_LABEL = (
    r"(?:фактический\s+адрес(?:\s+проживания)?|адрес\s+проживания|"
    r"место\s+(?:жительства|проживания)|проживающ\w+\s+по\s+адресу)"
)
_OPERATIVE_ADDRESS_LABEL = re.compile(
    _OPERATIVE_FIELD_SEPARATOR
    + rf"(?:(?P<registration>{REGISTRATION_LABEL})|"
    rf"(?P<residence>{_OPERATIVE_RESIDENCE_LABEL})|адрес)"
    r"\s*:\s*", re.I,
)
_DATIVE_REGISTRATION_FIELD = re.compile(
    _OPERATIVE_FIELD_SEPARATOR + r"(?P<registration>(?:по[ \t]+)?адресу\s+регистрации)\s*:\s*", re.I,
)
_REVIEW_PARTICIPLE_REGISTRATION = re.compile(
    _OPERATIVE_FIELD_SEPARATOR
    + r"(?P<registration>зарегистрированн(?:ого|(?P<feminine>ой))\s+по\s+адресу)\s*:\s*", re.I,
)
_DATIVE_BIOGRAPHY_PREFIX = re.compile(
    r"\s*\d{2}[./-]\d{2}[./-]\d{4}\s*(?:года\s+рождения|г\.\s*р\.)\s*,\s*"
    r"место\s+рождения\s*:\s*(?P<place>[^,;()\f]{2,100})", re.I,
)
_FINDINGS_PETITION_INTRO = re.compile(
    rf"\s*(?:(?:\d{{1,2}}\s+(?:{MONTHS_RE})\s+\d{{4}}\s+(?:года|г\.)"
    r"|\d{2}\.\d{2}\.\d{4})\s+в\s+арбитражный\s+суд"
    r"(?:\s+[А-ЯЁа-яё-]+){0,7}\s+)?по(?:-[ \t]*\r?\n[ \t]*)?ступило\s+",
    re.I,
)
_PETITION_SELF_REQUEST = re.compile(
    r"\s+о\s+признании\s+(?:(?:его|себя)\s+(?P<male>несостоятельным)|"
    r"(?:е[её]|себя)\s+(?P<female>несостоятельной))\s*\(банкротом\)",
    re.I,
)
_WRAPPED_INSOLVENCY = re.compile(r"\b(не)-[ \t]*\r?\n[ \t]*(?=состоятельн[а-яё]*\b)", re.I)
_PARENTHESIZED_PERSONAL_LABEL = re.compile(r"\(([ \t]*(?:ИНН|СНИЛС)[ \t]*)\)", re.I)
_OPERATIVE_ADDRESS_END = re.compile(
    r"\s*(?:[.;]?\s*\Z|[,;]\s*"
    r"(?:(?:страховой\s+номер\s+индивидуального\s+лицевого\s+сч[её]та\s+)?"
    r"(?:\(\s*СНИЛС\s*\)|СНИЛС)|(?:\(\s*ИНН\s*\)|ИНН))"
    r"\s*[:–—-]?\s*№?\s*\d)",
    re.I,
)
_OPERATIVE_POSTAL_PREFIX = re.compile(r"\d{6}\b\s*,?\s*")
_REPEATED_POSTAL_COMMAS = re.compile(r",(?:[ \t]*,)+")
_RURAL_PLACE_NAME = r"(?-i:[А-ЯЁ][А-ЯЁа-яё]+(?:[-–][А-ЯЁа-яё]+)*)"
_POSTAL_LOCALITY = rf"{_RURAL_PLACE_NAME}(?:[ \t\r\n]+{_RURAL_PLACE_NAME}){{0,2}}"
_POSTAL_AREA_TYPE = (
    r"(?:область|обл\.?|край|республика|респ\.?|район|р-(?:н|он)\.?|округ|улус|"
    r"с\.?п\.|сельсовет|сельское\s+поселение)"
)
_POSTAL_RURAL_TYPE = r"(?:(?:д\.|дер\.|с\.|х\.)\s*|(?:деревня|с|село|хутор|аул)\s+)"
_OPERATIVE_ADMIN_COMPONENT = re.compile(
    rf"(?:россия|рф|российская\s+федерация|"
    rf"{_POSTAL_LOCALITY}\s+(?:(?:муниципальн\w+|автономн\w+|городск\w+)\s+)?{_POSTAL_AREA_TYPE}|"
    rf"{_POSTAL_AREA_TYPE}\s+{_POSTAL_LOCALITY})",
    re.I,
)
_POSTAL_RURAL_LOCALITY = re.compile(
    rf"{_POSTAL_RURAL_TYPE}{_POSTAL_LOCALITY}", re.I,
)
_POSTAL_CITY_TYPE = r"(?:(?:г\.|гор\.)\s*|город(?:-(?:курорт|герой))?\s+)"
_POSTAL_CITY = re.compile(rf"{_POSTAL_CITY_TYPE}{_POSTAL_LOCALITY}", re.I)
_POSTAL_TERRITORY_TYPE = r"(?:тер\.\s*|территория\s+)(?:СНТ|ТСН|ДНТ|ОНТ|ДНП)\s+(?:ст\.?\s+)?"
_POSTAL_TERRITORY = re.compile(rf"{_POSTAL_TERRITORY_TYPE}{_POSTAL_LOCALITY}", re.I)
_POSTAL_SETTLEMENT = re.compile(
    rf"(?:{_POSTAL_RURAL_TYPE}|{_POSTAL_CITY_TYPE}|{_POSTAL_TERRITORY_TYPE}|(?:пгт\.|р\.?п\.|п\.|пос\.|ст\.)\s*|"
    rf"(?:пгт|рп|пос[её]лок)\s+)(?P<name>{_POSTAL_LOCALITY})", re.I,
)
_POSTAL_UNMARKED_LOCALITY = re.compile(_POSTAL_LOCALITY)
_POSTAL_STREET_MARKER = rf"(?:{STREET_RE.pattern}|\b(?:пл\.|площадь\b|пр-д\b|б-р\b))"
_POSTAL_STREET_WORD = rf"(?:{_RURAL_PLACE_NAME}|(?-i:[А-ЯЁ]\.)|\d{{1,4}}(?:-[а-яё]{{1,3}})?)"
_POSTAL_STREET_NAME = rf"(?:(?:им\.|имени)\s+)?{_POSTAL_STREET_WORD}(?:\s+(?:лет\s+)?{_POSTAL_STREET_WORD}){{0,4}}"
_POSTAL_STREET = re.compile(
    rf"(?:{_POSTAL_STREET_MARKER}(?:(?<=\.)\s*|\s+){_POSTAL_STREET_NAME}|"
    rf"{_POSTAL_STREET_NAME}\s+{_POSTAL_STREET_MARKER})", re.I,
)
_OPERATIVE_BUILDING = re.compile(
    rf"(?<![\w.])(?:д(?:\.[ \t]*\.?)?|дом|домовл\.?|домовладение|двлд\.?|вл\.|владение|"
    rf"уч(?:асток|-к\.?)?|общ\.|общежитие)\s*№?\s*{UNIT_NUMBER_PATTERN}", re.I,
)
_OPERATIVE_CORPUS = re.compile(rf"\s*,?\s*(?:к\.|к\s+|кор\.)\s*№?\s*{UNIT_NUMBER_PATTERN}", re.I)
_OPERATIVE_ROOM = re.compile(rf"\s*,\s*комн(?:ата)?\.?\s*№?\s*{UNIT_NUMBER_PATTERN}", re.I)
_DETACHED_HOUSE_LETTER = re.compile(r"[ \t]+[А-ЯЁA-Z](?=[ \t]*(?:[,;]|\Z))")
_OPERATIVE_LITERA = re.compile(r"\s*,?\s*лит(?:ера|\.)\s*[А-ЯЁа-яёA-Za-z](?!\w)", re.I)
_TEMPORARY_REGISTRATION = re.compile(r"адрес\s+регистрации\s+по\s+месту\s+пребывания\s*:", re.I)
_REGISTRATION_AND_STAY_BIOGRAPHY = re.compile(
    r"\s*дата\s+рождения\s*:\s*\d{2}\.\d{2}\.\d{4}\s*[,;]"
    r"\s*место\s+рождения\s*:\s*[^,;:\f]{2,100}\s*[,;]"
    r"\s*(?P<registration>адрес\s+регистрации\s*:\s*[^;\f]+?)\s*[,;]"
    r"\s*регистрация\s+по\s+месту\s+пребывания\s*:\s*(?P<stay>[^;\f]+?)\s*[,;]"
    r"\s*ИНН\s*[:№]?\s*(?P<inn>\d{12})\s*[,;]"
    r"\s*СНИЛС\s*[:№]?\s*(?P<snils>\d{3}[-\s]+\d{3}[-\s]+\d{3}[-\s]+\d{2})\s*", re.I,
)


def _operative_postal_address(
    biography: str, *, review_label: re.Match[str] | None = None,
) -> tuple[str, str, tuple[int, int], bool] | None:
    """Read a single explicitly typed address in the debtor's operative biography."""
    labels = list(_OPERATIVE_ADDRESS_LABEL.finditer(biography))
    if review_label:
        labels.append(review_label)
    if len(labels) != 1:
        return None
    label = labels[0]
    extra = [m for m in _ADDRESS_LABEL.finditer(biography) if not label.start() <= m.start() < label.end()]
    limit = len(biography)
    if extra:
        temporary = extra[0].start()
        if (len(extra) != 1 or not label["registration"] or temporary <= label.end()
                or not _TEMPORARY_REGISTRATION.match(biography, temporary)
                or not biography[:temporary].rstrip().endswith((',', ';'))):
            return None
        limit = len(biography[:temporary].rstrip(' ,;\t\r\n'))
    start = label.end()
    stop = _OPERATIVE_ADDRESS_END.search(biography, start, limit)
    end = stop.start() if stop else limit
    if not 0 < end - start <= 260:
        return None
    raw = biography[start:end]
    house = _OPERATIVE_BUILDING.search(raw)
    prefix = raw[:house.start()].rstrip().removesuffix(",") if house else raw
    prefix = _OPERATIVE_POSTAL_PREFIX.sub("", prefix, count=1)
    parts = [component.strip() for component in re.split(r",(?:[ \t]*,)*", join_wrapped_administrative_words(prefix))]
    street = bool(parts and _POSTAL_STREET.fullmatch(parts[-1]))
    if not parts or any(ROLE_BOUNDARY.search(part) or _REVIEW_ADDRESS_STOP.search(part) for part in parts):
        return None
    if street:
        parts.pop()
    if not parts:
        return None
    settlements = [match for part in parts if (match := _POSTAL_SETTLEMENT.fullmatch(part))]
    for settlement in settlements:
        words = settlement["name"].split()
        if any(morph.person_pair(pair) for pair in zip(words, words[1:])):
            return None
    locality = [match.group(0) for match in settlements]
    if len(locality) > 1:
        if len(locality) != 2:
            return None
        parent, child = locality
        if not (_POSTAL_CITY.fullmatch(parent) and not _POSTAL_CITY.fullmatch(child)
                or not _POSTAL_TERRITORY.fullmatch(parent) and _POSTAL_TERRITORY.fullmatch(child)):
            return None
    unknown = [part for part in parts if not (
        _OPERATIVE_ADMIN_COMPONENT.fullmatch(part) or _POSTAL_SETTLEMENT.fullmatch(part)
    )]
    unmarked_rural_part = False
    if unknown:
        if len(unknown) != 1 or len(parts) < 2 or unknown[0] != parts[-1]:
            return None
        # Retain a literal unmarked locality before a street, or one name
        # between an explicit rural settlement and a numbered building.
        unmarked_locality = street and not locality and _POSTAL_UNMARKED_LOCALITY.fullmatch(parts[-1])
        unmarked_rural_part = bool(house and not street and _POSTAL_RURAL_LOCALITY.fullmatch(parts[-2])
                                   and re.fullmatch(_RURAL_PLACE_NAME, parts[-1]))
        if not (unmarked_locality or unmarked_rural_part):
            return None
    elif not locality or (house and not street and not (
        _POSTAL_RURAL_LOCALITY.fullmatch(parts[-1]) or _POSTAL_TERRITORY.fullmatch(parts[-1])
    )):
        return None
    kind = "registration" if label["registration"] else "actual"
    address = _REPEATED_POSTAL_COMMAS.sub(",", " ".join(join_wrapped_administrative_words(raw).split()))
    if not house:
        if street:
            return None
        return address, kind, (start, end), True
    current = house.end()
    if letter := _DETACHED_HOUSE_LETTER.match(raw, current):
        current = letter.end()
    seen_units = set()
    while unit := (_ADDRESS_UNIT.match(raw, current) or _OPERATIVE_CORPUS.match(raw, current)
                   or _OPERATIVE_ROOM.match(raw, current) or _OPERATIVE_LITERA.match(raw, current)):
        if unit.re is _OPERATIVE_CORPUS:
            unit_kind = "ко"  # Same duplicate key as "корпус" and "корп.".
        else:
            unit_kind = unit["label"][:2].casefold() if unit.re is _ADDRESS_UNIT else unit.re
        if unit_kind in seen_units:
            return None
        seen_units.add(unit_kind)
        current = unit.end()
    if raw[current:].strip():
        return None
    return address, kind, (start, end), unmarked_rural_part


_ADDRESS_CAPTION_END = re.compile(
    r"(?im)^[ \t]*(?:(?:арбитражный[ \t]+)?суд(?:[ \t]*,[^\r\n:]{1,150},)?[ \t]+)?"
    r"(?:у[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л[ао]?"
    r"|решил[ао]?|определил[ао]?)[ \t]*:",
)


def _address_caption_title(text: str, offset: int, case_number: str) -> re.Match[str] | None:
    limit = min(650, offset)
    title = _DECISION_TITLE.search(text, 0, limit) or _OTHER_ACT_TITLE.search(text, 0, limit)
    docket = _DECISION_CASE_LINE.search(text, 0, limit)
    if (title and docket and re.search(r"\bарбитражный[ \t]+суд\b", text[:title.start()], re.I)
            and _outside_quotes(text, docket.start())
            and normalize_document_case_number(docket["number"]) == case_number):
        return title
    return None


def _address_caption_case(text: str, offset: int, case_number: str | None) -> str | None:
    if not case_number or offset > 2200 or "\f" in text[:offset]:
        return None
    if ((title := _address_caption_title(text, offset, case_number))
            and _outside_quotes(text, offset) and _party_context_current(text, offset)
            and not _CAPTION_REPORT.search(text, 0, offset)
            and not _ADDRESS_CAPTION_END.search(text, title.end(), offset)):
        return case_number
    return None


def _candidate_postal_address(
    section: str, *, confirmed_case: str | None = None, review_label: re.Match[str] | None = None,
) -> tuple[str, str, tuple[int, int], bool, str | None] | None:
    # Reuse the postal grammar within the candidate's existing person boundary.
    offset = len(section) - len(section.lstrip(" \t\r\n"))
    opening = offset
    if section[offset:offset + 1] == "(":
        offset += 1
    postal = (_operative_postal_address(section, review_label=review_label) if review_label
              else _operative_postal_address(section[offset:].rstrip(" \t\r\n)")))
    address_case_number = None
    if review_label:
        offset = 0
    elif not postal and (biography := _PARENTHESIZED_POSTAL_BIOGRAPHY.match(section, opening)):
        # A closed biography may be followed by the petition text. Recover
        # an incomplete locality or explicitly typed address with valid
        # identifiers inside the biography and no competing outside labels.
        body = biography["body"]
        fragment = _operative_postal_address(body)
        explicitly_typed = any(label["registration"] or label["residence"]
                               for label in _OPERATIVE_ADDRESS_LABEL.finditer(body))
        if (fragment and (fragment[3] or (confirmed_case and explicitly_typed
                                         and not _FOREIGN_BIOGRAPHY_PERSON.search(body)))
                and not re.search(r"\b(?:ИНН|СНИЛС)\b", section[biography.end():], re.I)):
            personal = detect_person_attributes(body, 0, len(body))
            labelled_inn = (
                personal.inn_location and personal.inn and valid_person_inn(personal.inn)
                and _OPERATIVE_INN_LABEL.search(body, 0, personal.inn_location[0])
            )
            labelled_snils = (
                personal.snils_location and personal.snils and validators.valid_snils(personal.snils)
                and _OPERATIVE_SNILS_LABEL.search(body, 0, personal.snils_location[0])
            )
            identifiers_agree = (labelled_inn or labelled_snils) if fragment[3] else (labelled_inn and labelled_snils)
            if {"inn", "snils"}.isdisjoint(personal.ambiguous_fields) and identifiers_agree:
                offset, postal = biography.start("body"), fragment
                if not fragment[3]:
                    address_case_number = confirmed_case
    if not postal:
        return None
    value, kind, (start, end), partial = postal
    start += offset
    end += offset
    # A likely second person cannot become a postal component. Check every
    # possible start so a street word cannot consume the next person's surname.
    if any(_PATRONYMIC_SHAPE.fullmatch(name[i])
           for name in _OVERLAPPING_NAME_TRIPLE.finditer(section, start, end) for i in (2, 3)):
        return None
    if _has_person_pair(section[start:end]):
        return None
    return value, kind, (start, end), partial, address_case_number


def _has_person_pair(text: str) -> bool:
    names = list(re.finditer(WORD, text))
    for left, right in zip(names, names[1:]):
        if (text[left.end():right.start()].isspace()
                and (morph.person_pair((left[0], right[0])) or morph.person_pair((right[0], left[0])))):
            return True
    return False


def _prefer_candidate_postal_address(postal: tuple[str, str, tuple[int, int], bool, str | None],
                                     value: str | None, partial: bool) -> bool:
    if not value:
        return True
    address, _, _, incomplete, _ = postal
    existing = _REPEATED_POSTAL_COMMAS.sub(",", value)
    if incomplete:
        # A structured fragment can complete an earlier truncated reading
        # inside the same postal component. It stays review-only.
        return partial and bool(re.search(rf"(?:^|, ){re.escape(existing)}(?=[ ,]|$)", address))
    return partial or address == existing or address.endswith(", " + existing)


def _biography_identifier_is_bound(
    text: str, offset: int, field: dict, biography: re.Match[str], field_name: str, repetitions: int,
) -> bool:
    value = validators.digits(field["value"])
    source_start, source_end = field["source_start"], field["source_end"]
    start, end = biography.span(field_name)
    if not (offset + start <= source_start < source_end <= offset + end
            and validators.digits(text[source_start:source_end]) == value):
        return False
    printed = r"(?:[^\S\f]|[-\u2010-\u2015\u2212])*".join(value)
    return len(re.findall(rf"(?<!\d){printed}(?!\d)", text)) == repetitions


def _registration_biography_repetitions(text: str, start: int, end: int, case: str) -> int:
    literal = r"[ \t\r\n]+".join(re.escape(token) for token in text[start:end].split())
    repetitions = 0
    selected = False
    for match in re.finditer(rf"(?<!\w){literal}(?!\w)", text, re.I):
        page_start = text.rfind("\f", 0, match.start()) + 1
        page_end = _page_window_end(text, match.start(), len(text))
        if (not _outside_quotes(text, match.start(), across_pages=True)
                or not _native_pdf_caption_docket_matches(text[page_start:page_end], case, allow_missing=True)):
            return 0
        repetitions += 1
        selected |= match.start() == start
    return repetitions if selected else 0


def _retain_native_registration_address_hint(card: DebtorCard, case: str, text_pages: set[int]) -> None:
    """Keep the explicitly labeled registration address in one PDF biography for staff review."""
    text = card.raw_text
    for suggestion in card.review_suggestions:
        fields = suggestion["fields"]
        if (suggestion["kind"] != "application_person" or "address" in fields
                or not {"fio", "inn", "snils"}.issubset(fields)):
            continue
        name = fields["fio"]
        start, end = name["source_start"], name["source_end"]
        if " ".join(text[start:end].split()) != " ".join(name["value"].split()):
            continue
        tail = text[end:]
        opening = end + len(tail) - len(tail.lstrip(" \t\r\n"))
        biography = _PARENTHESIZED_POSTAL_BIOGRAPHY.match(text, opening)
        if not biography:
            continue
        body = biography["body"]
        typed = _REGISTRATION_AND_STAY_BIOGRAPHY.fullmatch(body)
        if (not typed or _QUOTE_MARK.search(body) or ROLE_BOUNDARY.search(body) or _FOREIGN_BIOGRAPHY_PERSON.search(body)
                or any(_PATRONYMIC_SHAPE.fullmatch(match[3]) for match in NAME_TRIPLE.finditer(body))):
            continue
        page = _source_page_at(text, start)
        repetitions = _registration_biography_repetitions(text, start, biography.end(), case)
        if page not in text_pages or not repetitions:
            continue
        offset = biography.start("body")
        if not all(
            _biography_identifier_is_bound(text, offset, fields[key], typed, key, repetitions)
            for key in ("inn", "snils")
        ):
            continue
        address = _operative_postal_address(typed["registration"])
        stay = _operative_postal_address("адрес регистрации: " + typed["stay"])
        if not address or address[3] or not stay or stay[3]:
            continue
        value, kind, (first, last), _ = address
        start = offset + typed.start("registration")
        first, last = start + first, start + last
        hint = {
            "value": value, "confidence": name["confidence"], "review_only": True, "source_variant": 0,
            "source_start": first, "source_end": last, "source_page": page,
            "source_excerpt": text[max(0, first - 45):last + 45][:180],
        }
        fields["address"] = hint
        fields["address_kind"] = {**hint, "value": kind}


def _is_postal_jurisdiction(text: str, span: tuple[int, int], words: re.Match[str]) -> bool:
    start, end = span
    if not start <= words.start() < words.end() <= end:
        return False
    left = max(start, text.rfind(",", start, words.start()) + 1)
    comma = text.find(",", words.end(), end)
    right = end if comma < 0 else comma
    prefix = text[left:words.start()]
    literal = text[left:right].strip()
    unwrapped = join_wrapped_administrative_words(literal)
    if unwrapped != literal and _OPERATIVE_ADMIN_COMPONENT.fullmatch(_OPERATIVE_POSTAL_PREFIX.sub("", unwrapped)):
        return True
    # Require the whole administrative component, so a person's name
    # adjacent to a district or street cannot be exempted as geography.
    return (_OPERATIVE_ADMIN_COMPONENT.fullmatch(words[0]) is not None and not text[words.end():right].strip()
            and (not prefix.strip() or (left == start and _OPERATIVE_POSTAL_PREFIX.fullmatch(prefix))))


_BIRTHPLACE_DISTRICT = re.compile(
    r"[А-ЯЁ][а-яё-]*(?:ского|цкого|ного|него|ового)\s+(?:района|округа)\b",
)
_BIRTHPLACE_REGION = re.compile(
    r"[А-ЯЁ][а-яё-]*(?:ская|цкая|ная|ской|цкой|ной|ней|ского|цкого|ного)"
    r"\s+(?i:республик[аи]|област[ьи]|кра[йя])\b",
)
_REVIEW_NATIVE_OF = re.compile(
    r"\bурожен(?:ца|ки)\s+(?P<place>(?:г\.|город[а]?|с\.|пос\.|дер\.)\s*"
    r"[А-ЯЁа-яё \t\r\n-]{2,100})\s*(?=,)", re.I,
)
_REVIEW_BIRTH_DATE_BEFORE_ADDRESS = re.compile(
    r"\s*(?:(?:дата\s+рождения\s*:\s*)?\d{2}[./-]\d{2}[./-]\d{4}"
    r"\s*(?:года\s+рождения|г\.\s*р\.)?\s*(?:,\s*|$))?", re.I,
)
_REVIEW_COMPETING_REGISTRATION = re.compile(r"\bадрес\s+по\s+месту\s+регистрации\b", re.I)


def _includes_non_geographic_name(
    text: str, postal_span: tuple[int, int] | None, *, birthplace_span: tuple[int, int] | None = None,
) -> bool:
    for match in _OVERLAPPING_NAME_TRIPLE.finditer(text):
        name = NAME_TRIPLE.match(text, match.start())
        if (birthplace_span and birthplace_span[0] <= name.start() < name.end() <= birthplace_span[1]
                and (_BIRTHPLACE_DISTRICT.match(text, name.start(3), birthplace_span[1])
                     or _BIRTHPLACE_REGION.fullmatch(text, name.start(2), name.end(3)))
                and not morph.person_triplet(name.groups())):
            continue
        if not postal_span or not _is_postal_jurisdiction(text, postal_span, name):
            return True
    return False


def _inside_operative_quote(prefix: str) -> bool:
    if prefix.rfind("«") > prefix.rfind("»") or prefix.rfind("“") > prefix.rfind("”"):
        return True
    if prefix.count('"') % 2 == 0:
        return False
    quote = prefix.rfind('"')
    opening_position = quote == 0 or prefix[quote - 1].isspace() or prefix[quote - 1] in ":("
    return opening_position and not re.match(r"[ \t]*[,.;)]", prefix[quote + 1:])


def _operative_person_candidate(text: str) -> _ApplicationCandidate | None:
    """Read the biography enclosed in a direct bankruptcy disposition."""
    title = _DECISION_TITLE.search(text, 0, 2000)
    if not title or _OTHER_ACT_TITLE.search(text, 0, 2000):
        return None
    headings = _DECISION_HEADING.finditer(text)
    heading = next(headings, None)
    if heading is None or heading.start() < title.end() or next(headings, None) is not None:
        return None
    if _inside_operative_quote(text[:heading.start()]):
        return None
    ruling = _OPERATIVE_APPLICATION_RULING.match(text, heading.end(), heading.end() + 900)
    numbered = _OPERATIVE_NUMBERED_APPLICATION.match(text, heading.end(), heading.end() + 100) if not ruling else None
    clause_start = ruling.end() if ruling else numbered.end() if numbered else heading.end()
    match = _OPERATIVE_PERSON.match(text, clause_start, clause_start + 900)
    if not match or _OTHER_OPERATIVE_PERSON.search(text, match.end()):
        return None
    biography = match.group("bio")
    for section in (biography, ruling['bio'] if ruling else None):
        if section and (ROLE_BOUNDARY.search(section) or _OTHER_OPERATIVE_PERSON.search(section)
                or _FOREIGN_BIOGRAPHY_PERSON.search(section)
                or any(_PATRONYMIC_SHAPE.fullmatch(other.group(3)) for other in NAME_TRIPLE.finditer(section))):
            return None
    name = NAME_TRIPLE.fullmatch(match.group("name"))
    if name is None:
        return None
    normalized_name = morph.person_triplet(name.groups())
    if ruling:
        applicant = NAME_TRIPLE.fullmatch(ruling.group("name"))
        pronoun = ruling["pronoun"].casefold()
        ending = ruling["ending"].casefold()
        if (not normalized_name or not applicant or morph.person_triplet(applicant.groups()) != normalized_name
                or ending != match['ending'].casefold()
                or (pronoun != "себя" and (pronoun == "его") != (ending == "ым"))
                or (ruling['person_kind'] and (ruling['person_kind'].casefold() == 'гражданина') != (ending == 'ым'))):
            return None
    # Treat parentheses around the label as spacing while preserving offsets
    # in the original biography. Only the exact registration-label adjunct is
    # additionally masked; other nested parentheticals remain disallowed.
    attributes = _PARENTHESIZED_PERSONAL_LABEL.sub(r" \1 ", biography)
    attributes = _REGISTRATION_RESIDENCE_ADJUNCT.sub(
        lambda item: item[0].replace(item['adjunct'], ' ' * len(item['adjunct']), 1), attributes,
    )
    fields = detect_person_attributes(attributes, 0, len(attributes))
    bio_start = match.start("bio")

    def absolute(location):
        return (bio_start + location[0], bio_start + location[1]) if location else None

    inn_location = fields.inn_location
    if inn_location and not _OPERATIVE_INN_LABEL.search(biography, 0, inn_location[0]):
        inn_location = None
    snils_location = fields.snils_location
    if snils_location and not _OPERATIVE_SNILS_LABEL.search(biography, 0, snils_location[0]):
        snils_location = None
    if ruling and ruling['bio']:
        prelude = ruling['bio']
        prelude_attributes = _PARENTHESIZED_PERSONAL_LABEL.sub(r" \1 ", prelude)
        prelude_attributes = _REGISTRATION_RESIDENCE_ADJUNCT.sub(
            lambda item: item[0].replace(item['adjunct'], ' ' * len(item['adjunct']), 1), prelude_attributes,
        )
        prelude_attributes = prelude_attributes.replace('–', '-').replace('—', '-')
        # An explicit label supplies the left boundary, including "ИНН:123…".
        identity_inn = re.compile(person_attributes._INN.pattern.removeprefix(r'(?<![\d/:-])(?<!\d\.)'),
                                 person_attributes._INN.flags)
        for attr, label, patterns in (
            ('inn', _OPERATIVE_INN_LABEL, ((identity_inn, 0),)),
            ('snils', _OPERATIVE_SNILS_LABEL,
             ((person_attributes._SNILS, 0), (person_attributes._LABELED_SNILS, 1))),
            ('birth_date', _OPERATIVE_BIRTH_DATE_LABEL, ((person_attributes._BIRTH_DATE, 1),)),
        ):
            identity_label = re.compile(label.pattern.replace(_OPERATIVE_FIELD_SEPARATOR, r'(?:^|[,;\r\n])\s*', 1), label.flags)
            owned = []
            for section in (prelude_attributes, attributes.replace('–', '-').replace('—', '-')):
                values = set()
                for pattern, group in patterns:
                    for candidate in pattern.finditer(section):
                        if not identity_label.search(section, 0, candidate.start(group)):
                            continue
                        raw = candidate[group]
                        if attr == 'birth_date':
                            value = tuple(int(part) for part in re.split(r'[./-]', raw))
                            try:
                                date(*reversed(value))
                            except ValueError:
                                continue
                        else:
                            if not (validators.valid_inn(raw) if attr == 'inn' else validators.valid_snils(raw)):
                                continue
                            value = validators.digits(raw)
                        values.add(value)
                if len(values) > 1:
                    return None
                owned.append(values)
            if all(owned) and owned[0] != owned[1]:
                return None
    if normalized_name is None and "(" in match.group("name") and inn_location and snils_location:
        normalized_name = morph.person_triplet(name.groups(), allow_literal_surname=True)
    if normalized_name is None and not morph.person_triplet(name.groups(), allow_literal_surname=True):
        return None
    if not _OPERATIVE_END.match(text, match.end()):
        procedure = _PROCEDURE_CONTINUATION.match(text, match.end(), match.end() + 240)
        if not procedure or not (
            _OPERATIVE_END.match(text, procedure.end())
            or (procedure["duration"] and _PROCEDURE_UNTIL.match(text, procedure.end()))
        ):
            return None
        if procedure['pronoun'] and ((procedure['pronoun'].casefold() == 'него') != (match['ending'].casefold() == 'ым')):
            return None
        if procedure['until_date']:
            try:
                if procedure['until_day']:
                    date(int(procedure['until_year']), MONTHS[procedure['until_month'].lower()], int(procedure['until_day']))
                else:
                    date(*reversed([int(part) for part in procedure['until_date'].split('.')]))
            except ValueError:
                return None
        if procedure["name"]:
            subject = NAME_TRIPLE.fullmatch(procedure["name"])
            if subject is None:
                return None
            same_spelling = tuple(part.casefold() for part in subject.groups()) == tuple(
                part.casefold() for part in name.groups()
            )
            if not same_spelling and (normalized_name is None or morph.person_triplet(subject.groups()) != normalized_name):
                return None
    identity = dict(name=" ".join(name.groups()), name_location=match.span("name"),
                    role_location=(match.start("verb"), match.end()))
    if normalized_name is None:
        return _ApplicationCandidate(**identity, anchor_kind="operative_literal")
    address = fields.address
    address_kind = fields.address_kind
    address_partial = fields.address_partial
    address_location = fields.address_location if address_kind else None
    if address_location and not any(
        label.end() == address_location[0] for label in _OPERATIVE_ADDRESS_LABEL.finditer(attributes)
    ):
        address_location = None
    if address_location and not _OPERATIVE_ADDRESS_END.match(biography, address_location[1]):
        address_partial = True
    if "address" not in fields.ambiguous_fields:
        if postal := _operative_postal_address(attributes):
            address, address_kind, address_location, address_partial = postal
        elif address_location and _OPERATIVE_POSTAL_PREFIX.match(biography, address_location[0]):
            address_partial = True
    if address_location and _COMBINED_ADDRESS_BEFORE_VALUE.search(biography[:address_location[0]]):
        address_kind = None
    return _ApplicationCandidate(
        **identity, anchor_kind="operative_person",
        inn=fields.inn if inn_location else None, inn_location=absolute(inn_location),
        snils=fields.snils if snils_location else None, snils_location=absolute(snils_location),
        address=address if address_location else None,
        address_kind=address_kind if address_location else None,
        address_partial=address_partial, address_location=absolute(address_location),
        birth_date=fields.birth_date, birth_date_location=absolute(fields.birth_date_location),
        birth_place=fields.birth_place, birth_place_location=absolute(fields.birth_place_location),
        normalized_name=normalized_name,
    )


def _petition_registration(text: str, petition: re.Match[str], biography: str, case: str):
    offset = petition.start()
    title = _address_caption_title(text, offset, case)
    if (not title or not _outside_quotes(text, title.start()) or "\f" in text[:offset]
            or sum(1 for pattern in (_DECISION_TITLE, _OTHER_ACT_TITLE)
                   for _ in pattern.finditer(text, 0, offset)) != 1
            or _CAPTION_REPORT.search(text, 0, offset) or _APPEAL_ARGUMENT_INTRO.search(text, 0, offset)):
        return None
    finding = _ADDRESS_CAPTION_END.search(text, title.end(), offset)
    if (not finding or not finding[0].lstrip().casefold().startswith("у")
            or not _FINDINGS_PETITION_INTRO.fullmatch(text, finding.end(), offset)):
        return None
    # A wrapped “несостоятельным” in the caption is not a negated filing.
    prefix = _WRAPPED_INSOLVENCY.sub(r"\1", text[:offset])
    if not _party_context_current(prefix, len(prefix)):
        return None
    labels = list(_DATIVE_REGISTRATION_FIELD.finditer(biography))
    if len(labels) != 1 or _OPERATIVE_ADDRESS_LABEL.search(biography):
        return None
    (label,) = labels
    if (not (birth := _DATIVE_BIOGRAPHY_PREFIX.fullmatch(biography, 0, label.start()))
            or _has_person_pair(birth["place"])
            or re.search(r"\b(?:не\s+зарегистрирован\w*|прежн\w*|ранее|опроверг\w*)\b", biography, re.I)):
        return None
    request = _PETITION_SELF_REQUEST.match(text, petition.end())
    if not request:
        return None
    name = morph.review_person_triplet(tuple(petition["name"].split()))
    if not name or name.uncertain:
        return None
    feminine = name.parts[2].casefold().endswith("а")
    if (feminine and request["male"]) or (not feminine and request["female"]):
        return None
    postal = _candidate_postal_address(biography, review_label=label)
    if not postal or postal[3]:
        return None
    return name.parts, postal


def _petition_biographies(text: str, *, confirmed_case: str | None = None) -> Iterator[_ApplicationCandidate]:
    # Underlined form text can introduce underscores beside name components.
    # Match on a same-length copy so every source span still addresses the OCR.
    for match in _PETITION_BIOGRAPHY.finditer(text[:40_000].replace("_", " ")):
        if not _outside_quotes(text, match.start()):
            continue
        parts = tuple(match["name"].split())
        normalized = morph.person_triplet(parts)
        start, end = match.span("bio")
        biography = text[start:end]
        if (not _BIRTHPLACE_SPAN.search(biography)
                or _personal_section_end(text, start, end, after_name=True) != end
                or _FOREIGN_BIOGRAPHY_PERSON.search(biography)
                or any(_PATRONYMIC_SHAPE.fullmatch(name[3]) for name in NAME_TRIPLE.finditer(biography))):
            continue
        attrs = detect_person_attributes(text, start, end)
        if (not attrs.inn_location or not attrs.snils_location
                or not _PETITION_INN_LABEL.search(text, start, attrs.inn_location[0])
                or not _PETITION_SNILS_LABEL.search(text, start, attrs.snils_location[0])):
            continue
        address, kind, warning = _scoped_address(biography)
        address_agrees = bool(address and kind and not warning and not attrs.address_partial
                              and kind == attrs.address_kind and address == attrs.address)
        location = attrs.address_location if address_agrees else None
        bound_case = None
        if (not address_agrees and confirmed_case
                and {"inn", "snils", "address"}.isdisjoint(attrs.ambiguous_fields)
                and (registration := _petition_registration(text, match, biography, confirmed_case))):
            normalized, (address, kind, span, _, _) = registration
            location = (start + span[0], start + span[1])
            bound_case = confirmed_case
        if not normalized:
            continue
        yield _ApplicationCandidate(
            name=" ".join(parts), name_location=match.span("name"), anchor_kind="petition_biography",
            normalized_name=normalized, inn=attrs.inn, snils=attrs.snils,
            inn_location=attrs.inn_location, snils_location=attrs.snils_location,
            address=address if location else None, address_kind=kind if location else None,
            address_location=location, address_case_number=bound_case,
        )


def _opening_filer_review_candidate(text: str, confirmed_case: str | None) -> _ApplicationCandidate | None:
    from .appointment_extract import appointment_filing_biography, appointment_review_debtor_biography

    evidence = appointment_filing_biography(text)
    address_case_number = None
    if evidence:
        filing, (start, end) = evidence
        name = tuple(filing['name'].split())
    elif confirmed_case and (labelled := appointment_review_debtor_biography(text, confirmed_case)):
        filing, name = labelled
        start, end = filing.span('details')
        address_case_number = confirmed_case
    else:
        return None
    biography = text[start:end]
    labels = list(_REVIEW_PARTICIPLE_REGISTRATION.finditer(biography)) if address_case_number else []
    postal = None
    if not labels:
        postal = _candidate_postal_address(biography)
    elif len(labels) == 1 and bool(labels[0]["feminine"]) == name[2].casefold().endswith("а"):
        before_registration = biography[:labels[0].start()]
        metadata_end = _REVIEW_BIRTH_DATE_BEFORE_ADDRESS.match(before_registration).end()
        native_of = _REVIEW_NATIVE_OF.match(biography, metadata_end)
        if native_of and native_of.end() == len(before_registration):
            metadata_end = native_of.end()
        if metadata_end == len(before_registration) and not _REVIEW_COMPETING_REGISTRATION.search(biography):
            postal = _candidate_postal_address(biography, review_label=labels[0])
    attrs = detect_person_attributes(text, start, end)
    birthplace_span = None
    if address_case_number:
        if attrs.birth_place_location:
            birthplace_span = tuple(position - start for position in attrs.birth_place_location)
        elif native_of := _REVIEW_NATIVE_OF.search(biography):
            birthplace_span = native_of.span("place")
        if birthplace_span and _has_person_pair(biography[slice(*birthplace_span)]):
            return None
    if (_personal_section_end(text, start, end, after_name=True) != end
            or _FOREIGN_BIOGRAPHY_PERSON.search(biography)
            or _includes_non_geographic_name(biography, postal[2] if postal else None, birthplace_span=birthplace_span)):
        return None
    if (not attrs.inn_location or not attrs.snils_location
            or {"birth_date", "birth_place"} & set(attrs.ambiguous_fields)
            or not _PETITION_INN_LABEL.search(text, start, attrs.inn_location[0])
            or not _PETITION_SNILS_LABEL.search(text, start, attrs.snils_location[0])):
        return None
    address, kind, span, partial, _ = postal if postal else (None, None, None, False, None)
    if address_case_number and (partial or {"address", "inn", "snils"} & set(attrs.ambiguous_fields)):
        address, kind, span, partial = None, None, None, False
    if kind == "actual" and not any(label["residence"] for label in _OPERATIVE_ADDRESS_LABEL.finditer(biography)):
        kind = None
    return _ApplicationCandidate(
        name=" ".join(name), name_location=filing.span("name"), normalized_name=name,
        anchor_kind="petition_biography", role_location=filing.span(),
        inn=attrs.inn, snils=attrs.snils, inn_location=attrs.inn_location, snils_location=attrs.snils_location,
        address=address, address_kind=kind, address_partial=partial, address_display_only=partial,
        address_location=(start + span[0], start + span[1]) if span else None,
        address_case_number=address_case_number if span else None,
        birth_date=attrs.birth_date, birth_date_location=attrs.birth_date_location,
        birth_place=attrs.birth_place, birth_place_location=attrs.birth_place_location,
    )


_PROCEEDING_EXTENSION = re.compile(
    rf"[ \t\r\n]*(?:\d{{1,2}}[.)][ \t]*)?продлить[ \t\r\n]+срок[ \t\r\n]+процедуры"
    rf"[ \t\r\n]+реализации[ \t\r\n]+имущества[ \t\r\n]+граждан(?:ина|ки)"
    rf"[ \t\r\n]+(?P<name>{_OPERATIVE_NAME})[ \t\r\n]+(?:на|до)\b",
    re.I,
)
_SRO_NAME_DUPLICATED_QUOTE = re.compile(
    r"(?P<member>\bчлен(?:ом)?[ \t\r\n]+(?:ассоциации|союза|некоммерческого[ \t]+партн[её]рства)"
    r"[ \t\r\n]+)«(?P<name>саморегулируемая[ \t\r\n]+организация[ \t\r\n]+"
    r"арбитражных[ \t\r\n]+управляющих[ \t\r\n]+«[^«»\f.;:]{1,120}»)"
    r"(?![ \t\r\n]*»)",
    re.I,
)
_FINANCIAL_MANAGER_ROLE = (
    r"финансовым[ \t\r\n]+управляющим"
    r"(?:[ \t\r\n]+(?:имуществом[ \t\r\n]+)?должника)?"
)
_HISTORICAL_FINANCIAL_MANAGER = re.compile(
    rf"\b(?:{_FINANCIAL_MANAGER_ROLE}[ \t\r\n]+утвержд[её]н[а]?"
    rf"|утвержд[её]н[а]?[ \t\r\n]+{_FINANCIAL_MANAGER_ROLE})[ \t\r\n]+"
    rf"{_OPERATIVE_NAME}[ \t\r\n–—-]*\((?P<bio>{_OPERATIVE_BIOGRAPHY})\)",
    re.I,
)
_HISTORICAL_MANAGER_TRANSITION = re.compile(
    r"[ \t\r\n]*[.,][ \t\r\n]*(?:(?:введена|продлена)[ \t\r\n]+процедура"
    r"[ \t\r\n]+реализации[ \t\r\n]+имущества(?:[ \t\r\n]+(?:гражданина|гражданки|должника))?"
    r"(?:[ \t\r\n]+(?:сроком[ \t\r\n]+)?до[ \t\r\n]+\d{1,2}\.\d{1,2}\.\d{4})?"
    r"[ \t\r\n]*,[ \t\r\n]*)?"
    r"(?=(?:финансовым|утвержд[её]н[а]?)\b)",
    re.I,
)
_APPEAL_ARGUMENT_INTRO = re.compile(
    r"\b(?:(?:в[ \t]+(?:обоснование[ \t]+)?(?:(?:апелляционной|кассационной)[ \t]+)?жалоб[еуы]"
    r"|заявител[а-яё]*[ \t]+жалобы)\b[^:\f.!?]{1,140}"
    r"\b(?:указал[ао]?|указывает|прив[её]л[ао]?|приводит|полагает|считает)\b[^:\f.!?]{0,80}"
    r"|доводы[ \t]+(?:(?:апелляционной|кассационной)[ \t]+)?жалобы[ \t]*)\s*:",
    re.I,
)
_HISTORY_COURT_FINDING = re.compile(
    r"(?im)^[ \t]*у[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л[ао]?[ \t]*:",
)
_JUDGMENT_REVOCATION = re.compile(
    r"\bрешение\b(?:[ \t\r\n]+(?:арбитражного[ \t\r\n]+)?суда"
    r"(?:[ \t\r\n]+[А-ЯЁа-яё-]+){0,7}?)?"
    r"(?:[ \t\r\n]+от[ \t\r\n]+\d{1,2}\.\d{1,2}\.\d{4})?"
    r"[ \t\r\n]+(?:было[ \t\r\n]+)?отменен[оа]\b",
    re.I,
)


def _court_finding_precedes(text: str, position: int) -> bool:
    findings = list(_HISTORY_COURT_FINDING.finditer(text, 0, position))
    if len(findings) != 1:
        return False
    finding = findings[0]
    return (_outside_quotes(text, finding.start())
            and not _APPEAL_ARGUMENT_INTRO.search(text, 0, position))


def _continued_proceeding_person(text: str) -> _ApplicationCandidate | None:
    """Propose an earlier judgment's biography corroborated by the current order."""
    if "продлить" not in text.casefold() or len(text) > 40_000:
        return None
    from .appointment_extract import _CASE_LINE, _REPRODUCED_ORDER, _appointment_caption_dates, _operative

    heading = _operative(text)
    if not heading or not heading[0].lstrip().casefold().startswith("о"):
        return None
    title = _OTHER_ACT_TITLE.search(text, 0, min(2000, _page_window_end(text, 0, heading.start())))
    if (not title or not title["determination"] or not _outside_quotes(text, title.start())
            or _OTHER_ACT_TITLE.search(text, title.end()) or _DECISION_TITLE.search(text)):
        return None
    order = _PROCEEDING_EXTENSION.match(text, heading.end())
    if (not order or _PROCEEDING_EXTENSION.search(text, order.end())
            or _REPRODUCED_ORDER.search(text, title.end(), heading.start())):
        return None
    before_order = text[:heading.start()]
    quotation_context = before_order.replace("\f", "\n")
    if not _outside_quotes(quotation_context, len(quotation_context)):
        older, page_break, current = before_order.rpartition("\f")
        # A known inline SRO membership label can carry a redundant opening
        # mark in earlier pages. Preserve offsets and leave balanced text alone.
        older = _SRO_NAME_DUPLICATED_QUOTE.sub(r"\g<member> \g<name>", older)
        quotation_context = (older + page_break + current).replace("\f", "\n")
    if (not _outside_quotes(quotation_context, len(quotation_context))
            or not _party_context_current(quotation_context, len(quotation_context))):
        return None
    caption = _CASE_LINE.search(text, 0, min(1300, _page_window_end(text, 0, heading.start())))
    if not caption or not _outside_quotes(text, caption.start()):
        return None
    case = normalize_document_case_number(caption["value"])
    if _case_candidates(text) != {case}:
        return None
    history = list(_PRIOR_BANKRUPTCY_JUDGMENT.finditer(text, caption.end(), heading.start()))
    if len(history) != 1:
        return None
    judgment = history[0]
    normalized = morph.person_triplet(tuple(judgment["name"].split()))
    if (not normalized or _role_identity_key(judgment["name"]) != _role_identity_key(order["name"])
            or normalize_document_case_number(judgment["case"]) != case
            or not _outside_quotes(quotation_context, judgment.start())
            or not _court_finding_precedes(quotation_context, judgment.start())
            or not _outside_quotes(text, judgment.start()) or not _party_context_current(text, judgment.start())
            or _JUDGMENT_REVOCATION.search(text, judgment.end(), heading.start())):
        return None
    caption_end = min(1300, _page_window_end(text, 0, judgment.start()))
    dates = {value for value, _, _ in _appointment_caption_dates(text[:caption_end], title)}
    if len(dates) != 1:
        return None
    try:
        prior_date = date(*reversed(tuple(map(int, judgment["date"].split(".")))))
        act_date = date(*reversed(tuple(map(int, next(iter(dates)).split(".")))))
    except ValueError:
        return None
    if prior_date >= act_date:
        return None
    biography = judgment["bio"]
    if (ROLE_BOUNDARY.search(biography) or _FOREIGN_BIOGRAPHY_PERSON.search(biography)
            or any(_PATRONYMIC_SHAPE.fullmatch(name[3]) for name in NAME_TRIPLE.finditer(biography))):
        return None
    attributes = _PARENTHESIZED_PERSONAL_LABEL.sub(r" \1 ", biography)
    fields = detect_person_attributes(attributes, 0, len(attributes))
    if (not fields.inn_location or not fields.snils_location
            or not _PETITION_INN_LABEL.search(attributes, 0, fields.inn_location[0])
            or not _PETITION_SNILS_LABEL.search(attributes, 0, fields.snils_location[0])):
        return None
    start = judgment.start("bio")
    postal = _operative_postal_address(biography)
    return _ApplicationCandidate(
        name=" ".join(judgment["name"].split()), name_location=judgment.span("name"),
        role_location=order.span(), anchor_kind="continued_proceeding", normalized_name=normalized,
        inn=fields.inn, snils=fields.snils,
        inn_location=tuple(start + offset for offset in fields.inn_location),
        snils_location=tuple(start + offset for offset in fields.snils_location),
        address=postal[0] if postal else None, address_kind=postal[1] if postal else None,
        address_location=tuple(start + offset for offset in postal[2]) if postal else None,
        address_partial=postal[3] if postal else False,
    )


def _financial_report_subject(text: str, case: str | None) -> _ApplicationCandidate | None:
    """Keep the debtor's enclosed fields separate from the report author's name."""
    if not case:
        return None
    front_end = _page_window_end(text, 0, min(len(text), 3000))
    finding = _HISTORY_COURT_FINDING.search(text, 0, front_end)
    if not finding:
        return None
    reports = list(_FINANCIAL_REPORT_SUBJECT.finditer(text, 0, finding.start()))
    if len(reports) != 1:
        return None
    report = reports[0]
    title = _address_caption_title(text, report.start(), case)
    if (not title or title.re is not _OTHER_ACT_TITLE or not title["determination"] or report.start() <= title.end()
            or not _outside_quotes(text, report.start())
            or not _court_finding_precedes(text, finding.end())
            or _CAPTION_REPORT.search(text, 0, report.start())
            or _case_candidates(text) != {case}):
        return None
    parts = NAME_TRIPLE.fullmatch(report["name"])
    name = morph.person_triplet(parts.groups()) if parts else None
    if not name or _role_identity_key(report["manager"]) == tuple(part.casefold() for part in name):
        return None
    # The grammar of "financial manager of X" alone does not establish X's
    # role. Require the court's own finding naming the same person in this act.
    next_heading = _ADDRESS_CAPTION_END.search(text, finding.end(), front_end)
    earlier = list(_BANKRUPTCY_FINDING_SUBJECT.finditer(
        text, finding.end(), next_heading.start() if next_heading else front_end,
    ))
    if (len(earlier) != 1 or _role_identity_key(earlier[0]["name"]) != tuple(part.casefold() for part in name)
            or not _outside_quotes(text, earlier[0].start()) or not _party_context_current(text, earlier[0].start())):
        return None
    start, end = report.span("bio")
    biography = report["bio"]
    if (_FOREIGN_BIOGRAPHY_PERSON.search(biography) or _PDF_FOREIGN_PETITION_DATA.search(biography)
            or any(_PATRONYMIC_SHAPE.fullmatch(match[3]) for match in NAME_TRIPLE.finditer(biography))):
        return None
    fields = detect_person_attributes(text, start, end)
    if (not fields.inn_location or not fields.snils_location
            or not _OPERATIVE_INN_LABEL.search(biography, 0, fields.inn_location[0] - start)
            or not _OPERATIVE_SNILS_LABEL.search(biography, 0, fields.snils_location[0] - start)):
        return None
    address_kind = fields.address_kind
    if address_kind == "actual" and not any(
        label["residence"] and start + label.end() == fields.address_location[0]
        for label in _OPERATIVE_ADDRESS_LABEL.finditer(biography)
    ):
        address_kind = None
    return _ApplicationCandidate(
        name=" ".join(parts.groups()), name_location=report.span("name"),
        role_location=earlier[0].span(), anchor_kind="financial_report", normalized_name=name,
        inn=fields.inn, snils=fields.snils, inn_location=fields.inn_location, snils_location=fields.snils_location,
        address=fields.address, address_kind=address_kind, address_location=fields.address_location,
        address_partial=fields.address_partial, address_display_only=fields.address_partial,
    )


def _application_candidates(
    text: str, *, confirmed_case: str | None = None,
) -> tuple[list[_ApplicationCandidate], bool]:
    candidates: list[_ApplicationCandidate] = []
    for anchor_kind, pattern in (
        ("application", APPLICATION_NAME),
        ("insolvency_case", INSOLVENCY_CASE_NAME),
        ("bankruptcy_person", BANKRUPTCY_PERSON_NAME),
        ("reverse_person_debtor", REVERSE_PERSON_DEBTOR_NAME),
    ):
        matches = (
            _reverse_person_debtor_matches(text)
            if pattern is REVERSE_PERSON_DEBTOR_NAME else pattern.finditer(text)
        )
        for match in matches:
            candidate = _application_candidate(text, match, anchor_kind=anchor_kind,
                                               confirmed_case=confirmed_case)
            if candidate is not None:
                candidates.append(candidate)
    pairs = []
    pair_scan_truncated = len(text) > 40_000
    for match in _LABELED_TWO_PART_PERSON.finditer(text, 0, min(len(text), 40_000)):
        if candidate := _application_candidate(text, match, anchor_kind="two_part_person"):
            pairs.append(candidate)
            if len(pairs) > 8:
                pair_scan_truncated = True
                break
    ordered = sorted(candidates + pairs, key=lambda item: item.name_location)
    if candidates:
        return ordered[:8], len(ordered) > 8 or pair_scan_truncated
    morphological, truncated = _morphological_person_candidates(text, confirmed_case=confirmed_case)
    if morphological or pairs:
        ordered = sorted(morphological + pairs, key=lambda item: item.name_location)
        return ordered[:8], truncated or pair_scan_truncated or len(ordered) > 8
    blocks, block_truncated = _identifier_block_person_candidates(text)
    return blocks, truncated or block_truncated


_WRAPPED_FOREIGN_ROLE = re.compile(
    rf"\b{_OTHER_PERSON_CONTEXT.pattern}(?:[ \t]+должника)?[ \t]*[:–—-]?[ \t]*\r?\n[ \t]*\Z", re.I,
)


def wrapped_foreign_role(prefix: str) -> bool:
    """A line wrap immediately after an occupational role does not end it."""
    return bool(_WRAPPED_FOREIGN_ROLE.search(prefix))


_FORMER_SURNAME_GAP = re.compile(rf"[ \t]*\(({WORD})\)[ \t]*(?:\r?\n[ \t]*)?")


def _former_surname_gap(text: str, start: int, end: int) -> bool:
    match = _FORMER_SURNAME_GAP.fullmatch(text, start, end)
    return bool(match and len(match[1]) <= 40 and not ROLE_BOUNDARY.search(match[1])
                and not _OTHER_PERSON_CONTEXT.search(match[1]))


def _identifier_block_person_candidates(text: str) -> tuple[list[_ApplicationCandidate], bool]:
    """Expose one occurrence's FIO and valid personal ID for employee review.

    This fallback is deliberately unbound to debtor or applicant. It helps when
    OCR damages a surname enough for morphology to reject it, but a nearby
    checksum-valid personal INN and a person/context label remain legible.
    """
    scan_end = min(len(text), 40_000)
    truncated = len(text) > scan_end
    identifiers = []
    pair_ids = tuple(match.span("inn") for match in _unlabeled_pair_id_clauses(text, 0, scan_end))
    for match in re.compile(r"\bИНН[ \t\r\n]*[:№-]?[ \t\r\n]*([\d \t\r\n]{10,17})", re.I).finditer(text, 0, scan_end):
        value = validators.digits(match.group(1))
        if valid_person_inn(value) and not any(
            match.start(1) <= first < last <= match.end(1) for first, last in pair_ids
        ):
            identifiers.append((match, value))
    candidates: list[_ApplicationCandidate] = []
    tokens = list(re.compile(WORD).finditer(text, 0, scan_end))
    triples: dict[tuple[int, int], tuple[str, str, str]] = {}
    boundary_name_spans: set[tuple[int, int]] = set()
    for first, second, third in zip(tokens, tokens[1:], tokens[2:]):
        if (
            "\f" in text[first.end():third.start()]
            or not text[first.end():second.start()].isspace()
            or not text[second.end():third.start()].isspace()
        ):
            continue
        span = (first.start(), third.end())
        boundary_name_spans.add(span)
        if _PATRONYMIC_SHAPE.fullmatch(third.group()):
            triples[span] = (first.group(), second.group(), third.group())
    # Parenthetical former surnames are common in personal data blocks; the
    # plain token pass above intentionally cannot span their punctuation.
    parenthetical = [match for match in NAME_TRIPLE.finditer(text, 0, scan_end) if "\f" not in match[0]]
    for match in parenthetical:
        if "(" in match[0] and not _former_surname_gap(text, match.end(1), match.start(2)):
            continue
        if _PATRONYMIC_SHAPE.fullmatch(match.group(3)):
            triples.setdefault(match.span(), match.groups())
    # A second name can have a damaged patronymic and still delimit the first
    # person's fields, even though it cannot itself become a candidate.
    name_spans = tuple(boundary_name_spans | {match.span() for match in parenthetical})
    biographies = [
        match.span("body") for _, name_end in triples
        if (match := _ATTACHED_PERSONAL_BIOGRAPHY.match(text, name_end, scan_end))
    ]

    def same_person_block(name_start: int, name_end: int, identifier: re.Match[str]) -> bool:
        if any(start <= identifier.start() < end <= name_start for start, end in biographies):
            return False
        between_start = min(name_end, identifier.end())
        between_end = max(name_start, identifier.start())
        if between_start >= between_end:
            return True
        # A following pair/INN boundary needs the identifier token in view,
        # even though only the intervening region establishes ownership.
        ownership_end = max(between_end, identifier.end())
        if _personal_section_end(text, between_start, ownership_end) < between_end:
            return False
        if _OTHER_PERSON_CONTEXT.search(text, between_start, between_end):
            return False
        return not any(
            (other_start, other_end) != (name_start, name_end)
            and between_start <= other_start < other_end <= between_end
            for other_start, other_end in name_spans
        )

    for (name_start, name_end), parts in sorted(triples.items()):
        if any(len(part) > 40 for part in parts):
            continue
        prefix = text[max(0, name_start - 100):name_start]
        if wrapped_foreign_role(prefix) or _OTHER_PERSON_CONTEXT.search(re.split(r"[\n\f.;,]", prefix)[-1]):
            continue
        adjacent = [
            (match, value) for match, value in identifiers
            if abs(name_start - match.start()) <= 250
            and same_person_block(name_start, name_end, match)
        ]
        if len({value for _match, value in adjacent}) != 1:
            continue
        if not _outside_quotes(text, name_start):
            continue
        nearest, inn = min(adjacent, key=lambda item: abs(name_start - item[0].start()))
        first_position = min(name_start, nearest.start())
        block_start = max(first_position - 250, text.rfind("\f", max(0, first_position - 250), first_position) + 1)
        last_position = max(name_end, nearest.end())
        block_end = _page_window_end(text, last_position, min(len(text), last_position + 250))
        context = text[block_start:block_end]
        if not re.search(r"\b(?:СНИЛС|должник\w*|гражданин\w*)\b|\bо\s+признании\b", context, re.I):
            continue
        end = _personal_section_end(text, name_end, min(scan_end, name_end + 500), after_name=True)
        next_name = NAME_TRIPLE.search(text, name_end, end)
        if next_name:
            end = next_name.start()
        attributes = detect_person_attributes(text, name_end, end)
        candidates.append(_ApplicationCandidate(
            name=" ".join(parts),
            name_location=(name_start, name_end),
            anchor_kind="identifier_block",
            inn=inn,
            snils=attributes.snils,
            address=attributes.address,
            address_kind=attributes.address_kind,
            address_partial=attributes.address_partial,
            birth_date=attributes.birth_date,
            birth_place=attributes.birth_place,
            inn_location=nearest.span(1),
            snils_location=attributes.snils_location,
            address_location=attributes.address_location,
            birth_date_location=attributes.birth_date_location,
            birth_place_location=attributes.birth_place_location,
        ))
        if len(candidates) > 8:
            truncated = True
            break
    return candidates[:8], truncated


def _morphological_person_candidates(
    text: str, *, confirmed_case: str | None = None,
) -> tuple[list[_ApplicationCandidate], bool]:
    """Find bounded, review-only persons when exact application wording is absent.

    Morphology validates name roles and agreement; nearby personal evidence or
    an explicit person context is still required. Every occurrence keeps its
    own fields and offsets. The scan and candidate count are bounded for OCR.
    """
    scan_end = min(len(text), 40_000)
    found: list[tuple[int, int, tuple[str, str, str], str]] = []
    truncated = len(text) > scan_end
    tokens = list(re.compile(WORD).finditer(text, 0, scan_end))
    birthplace_spans = [item.span() for item in _BIRTHPLACE_SPAN.finditer(text, 0, scan_end)]
    pair_starts = tuple(match.start("name") for match in _unlabeled_pair_id_clauses(text, 0, scan_end))
    for index, (first, second, third) in enumerate(zip(tokens, tokens[1:], tokens[2:])):
        if any(start <= first.start() < end for start, end in birthplace_spans):
            continue
        # Keep the current surname and the full source span, skipping one
        # parenthesized former surname only in a surname-first reading.
        former = index + 3 < len(tokens) and _former_surname_gap(text, first.end(), third.start())
        surname_end = first.end()
        if former:
            surname_end = second.end() + 1  # closing parenthesis
            second, third = third, tokens[index + 3]
        separator_a = text[surname_end:second.start()]
        separator_b = text[second.end():third.start()]
        if (not separator_a.isspace() or not separator_b.isspace() or "\f" in separator_a + separator_b
                or "\n\n" in separator_a + separator_b
                or len(separator_a) > 3 or len(separator_b) > 3):
            continue
        parts = (first.group(), second.group(), third.group())
        if any(len(part) > 40 for part in parts):
            continue
        if not (_PATRONYMIC_SHAPE.fullmatch(parts[2]) or _PATRONYMIC_SHAPE.fullmatch(parts[1])):
            continue
        if pair_starts and any(first.start() < position < third.end() for position in pair_starts):
            # A surname-last reading cannot inherit a qualified pair's INN.
            continue
        if len(found) >= 64:
            truncated = True
            break
        normalized = morph.person_triplet(parts)
        order = "surname_first"
        if normalized is None and not former:
            normalized = morph.person_triplet((parts[2], parts[0], parts[1]))
            order = "surname_last"
        if normalized is not None:
            found.append((first.start(), third.end(), parts, order))

    candidates: list[_ApplicationCandidate] = []
    for position, (name_start, name_end, parts, order) in enumerate(found):
        if position and name_start < found[position - 1][1]:
            # A surname-last reading can reuse the preceding triplet's given
            # name/patronymic plus the next person's surname. That suffix is
            # not an independent occurrence and cannot own later fields.
            continue
        if not _outside_quotes(text, name_start):
            continue
        prefix = text[max(0, name_start - 100):name_start]
        clause_prefix = re.split(r"[\n\f.;,]", prefix)[-1]
        if wrapped_foreign_role(prefix) or _OTHER_PERSON_CONTEXT.search(clause_prefix):
            continue
        if re.search(r"\b(?:место\s+рождения|урожен\w*|суд\w*|город\w*)\s*[:—-]?\s*$", clause_prefix, re.I):
            continue
        end = _personal_section_end(text, name_end, min(len(text), name_end + 500), after_name=True)
        next_occupation = _OTHER_PERSON_CONTEXT.search(text, name_end, end)
        if next_occupation:
            end = min(end, next_occupation.start())
        if position + 1 < len(found):
            end = min(end, found[position + 1][0])
        # Overlapping alternative readings may stop ownership inside this
        # name. Retain an empty continuation rather than an invalid span.
        end = max(name_end, end)
        postal = _candidate_postal_address(
            text[name_end:end], confirmed_case=_address_caption_case(text, name_start, confirmed_case),
        )
        # A second capitalized triple with an unfamiliar surname may still be
        # another person. Keep proven postal components within their own span.
        for possible_next in NAME_TRIPLE.finditer(text, name_end, end):
            if any(start <= possible_next.start() < stop for start, stop in birthplace_spans):
                continue
            if postal and _is_postal_jurisdiction(
                text, (name_end + postal[2][0], name_end + postal[2][1]), possible_next,
            ):
                continue
            end = possible_next.start()
            break
        # The field detector receives only this person's bounded continuation.
        attributes = detect_person_attributes(text, name_end, end)
        has_attribute = any((
            attributes.inn, attributes.snils, attributes.address,
            attributes.birth_date, attributes.birth_place,
        ))
        has_context = bool(_PERSON_CONTEXT.search(clause_prefix))
        if not has_attribute and not has_context:
            continue
        address = attributes.address
        address_kind = attributes.address_kind
        address_location = attributes.address_location
        address_partial = attributes.address_partial
        address_display_only = False
        address_case_number = None
        if (postal and name_end + postal[2][1] <= end
                and _prefer_candidate_postal_address(postal, address, address_partial)):
            address, address_kind, (left, right), address_partial, address_case_number = postal
            address_location = name_end + left, name_end + right
            address_display_only = address_partial
        name = " ".join(parts if order == "surname_first" else (parts[2], parts[0], parts[1]))
        candidate = _ApplicationCandidate(
            name=name,
            name_location=(name_start, name_end),
            anchor_kind="morphological",
            inn=attributes.inn,
            snils=attributes.snils,
            address=address,
            address_kind=address_kind,
            address_partial=address_partial,
            address_display_only=address_display_only,
            address_case_number=address_case_number,
            birth_date=attributes.birth_date,
            birth_place=attributes.birth_place,
            inn_location=attributes.inn_location,
            snils_location=attributes.snils_location,
            address_location=address_location,
            birth_date_location=attributes.birth_date_location,
            birth_place_location=attributes.birth_place_location,
        )
        candidates.append(candidate)
        if len(candidates) > 8:
            truncated = True
            break
    return candidates[:8], truncated


def _application_candidate(
    text: str, match: re.Match[str] | None = None, *, anchor_kind: str = "application",
    confirmed_case: str | None = None,
) -> _ApplicationCandidate | None:
    """Find one review-only name and nearby labeled fields in an application.

    Application authorship is not proof of debtor identity. Callers must keep
    these values behind the employee review path; this source is deliberately
    distinct from ROLE_SOURCE, which is the only source accepted for automatic
    internal debtor-card preparation.
    """
    if match is None:
        matches, truncated = _application_candidates(text, confirmed_case=confirmed_case)
        return matches[0] if not truncated and len(matches) == 1 else None
    if "\f" in match[0]:
        return None
    name_match = NAME_TRIPLE.fullmatch(match.group("name"))
    normalized_pair = None
    if name_match is None and anchor_kind == "two_part_person":
        name_match = NAME_PAIR.fullmatch(match.group("name"))
        normalized_pair = morph.person_pair(name_match.groups()) if name_match else None
        # A soft OCR line break does not close "representative of debtor".
        # Hard clauses, pages and paragraphs still bound the role modifier.
        prefix = re.split(r"[\f.;,]|\n[ \t]*\n", text[max(0, match.start() - 100):match.start()])[-1]
        if (normalized_pair is None or _OTHER_PERSON_CONTEXT.search(prefix)
                or not _outside_quotes(text, match.start())):
            return None
    if name_match is None:
        return None
    raw_name = match.group("name")
    previous_surname = re.search(r"\(([^)]*)\)", raw_name)
    if (
        len(raw_name) > 180
        or any(len(part) > 40 for part in name_match.groups())
        or (previous_surname and len(previous_surname.group(1)) > 40)
    ):
        return None
    name = " ".join(name_match.groups())
    end = _personal_section_end(text, match.end(), min(len(text), match.end() + 500), after_name=True)
    if anchor_kind == "two_part_person":
        # Quoted narrative cannot establish this literal pair's attributes.
        if quotation := _QUOTE_MARK.search(text, match.end(), end):
            end = quotation.start()
    section = text[match.end():end]
    narrative = re.search(
        r"(?:[.,;]\s+|^)(?=(?:суд\w*\s+установ|судья\b|установил\b|"
        r"в\s+соответствии\b|руководствуясь\b|судебн\w*\s+заседан|"
        r"рассмотрев\b|позднее\b))",
        section,
        re.I,
    )
    if narrative:
        section = section[:narrative.start()]
    # A labeled birthplace may look like three capitalized name tokens.
    # Keep its bounded comma-delimited span; another person outside it still
    # closes the candidate before any subsequent identifiers can be attached.
    birthplace = re.search(r"\bместо\s+рождения\s*[:—-]?\s*[^,;]{2,100}", section, re.I)
    postal = _candidate_postal_address(
        section, confirmed_case=_address_caption_case(text, match.start("name"), confirmed_case),
    )
    next_name = next((
        item for item in NAME_TRIPLE.finditer(section)
        if not (birthplace and birthplace.start() <= item.start() and item.end() <= birthplace.end())
        and not (postal and _is_postal_jurisdiction(section, postal[2], item))
    ), None)
    if next_name:
        section = section[:next_name.start()]

    inn_matches = {
        validators.digits(item.group(1)): item
        for item in re.finditer(r"ИНН[:\s]*([\d\s]{10,17})", section)
    }
    valid_inns = [value for value in inn_matches if valid_person_inn(value)]
    # Keep one unique 12-digit reading for the editable review form even when
    # its checksum is damaged. The form marks it uncertain; authoritative
    # extraction and automatic card preparation still require validation.
    inn = (
        valid_inns[0] if len(valid_inns) == 1
        else next(iter(inn_matches))
        if len(inn_matches) == 1 and len(next(iter(inn_matches))) == 12
        else None
    )
    inn_match = inn_matches.get(inn) if inn else None

    snils_matches = {
        validators.digits(item.group(1)): item
        for item in re.finditer(r"СНИЛС[:\s]*([\d\s\-]{11,20})", section)
    }
    valid_snils = [value for value in snils_matches if validators.valid_snils(value)]
    # As with INN, preserve a unique checksum-damaged reading as a review-only
    # candidate; do not promote it to the authoritative card fields here.
    snils_digits = (
        valid_snils[0] if len(valid_snils) == 1
        else next(iter(snils_matches))
        if len(snils_matches) == 1 and len(next(iter(snils_matches))) == 11
        else None
    )
    snils_match = snils_matches.get(snils_digits) if snils_digits else None
    snils = validators.format_snils(snils_digits) if snils_digits else None

    address, address_kind, address_warning = _scoped_address(section, allow_glued_locality=True)
    address_display_only = False
    if address_warning and not address:
        address, address_kind, fallback_span = _review_address_fragment(section)
    else:
        fallback_span = None
    address_match = None
    if address:
        address_match = _scoped_address_match(section, address)
        if address_match:
            completed = _parenthetical_wrapped_room(section, address, address_match)
            if completed:
                address = completed
                address_warning = None
                address_match = _scoped_address_match(section, address)

    address_partial = fallback_span is not None or bool(address_warning)
    address_location = address_match.span() if address_match else fallback_span
    address_case_number = None
    if (postal and postal[2][1] <= len(section)
            and _prefer_candidate_postal_address(postal, address, address_partial)):
        address, address_kind, address_location, address_partial, address_case_number = postal
        address_display_only = address_partial

    birth_date_match = re.search(
        r"(?:\bдата\s+рождения\s*[:—-]?\s*(?P<label_date>\d{2}[./-]\d{2}[./-]\d{4})"
        r"|\(\s*(?P<birthmark_date>\d{2}[./-]\d{2}[./-]\d{4})\s*[гg]\s*\.?\s*[рp](?![а-яёa-z])\s*\.?\s*\)?)",
        section,
        re.I,
    )
    birth_place_match = re.search(
        r"\bместо\s+рождения\s*[:—-]?\s*([^,;\n]{2,100})",
        section,
        re.I,
    )

    return _ApplicationCandidate(
        name=name,
        name_location=(match.start("name"), match.end("name")),
        anchor_kind=anchor_kind,
        # A two-part source establishes neither a patronymic nor a safe
        # nominative transformation. Keep both literal components for review.
        normalized_name=normalized_pair,
        inn=inn,
        snils=snils,
        address=address,
        address_kind=address_kind,
        address_partial=address_partial,
        address_display_only=address_display_only,
        address_case_number=address_case_number,
        birth_date=(birth_date_match.group("label_date") or birth_date_match.group("birthmark_date")) if birth_date_match else None,
        birth_place=birth_place_match.group(1).strip() if birth_place_match else None,
        inn_location=(match.end() + inn_match.start(1), match.end() + inn_match.end(1)) if inn_match else None,
        snils_location=(match.end() + snils_match.start(1), match.end() + snils_match.end(1)) if snils_match else None,
        address_location=(match.end() + address_location[0], match.end() + address_location[1])
        if address_location else None,
        birth_date_location=(
            match.end() + birth_date_match.start("label_date" if birth_date_match.group("label_date") else "birthmark_date"),
            match.end() + birth_date_match.end("label_date" if birth_date_match.group("label_date") else "birthmark_date"),
        ) if birth_date_match else None,
        birth_place_location=(match.end() + birth_place_match.start(1), match.end() + birth_place_match.end(1)) if birth_place_match else None,
    )

_PARTY_REPORTED_CONTEXT = re.compile(
    r"\b(?:(?:в|из|по)\s+(?:другом|другого|иному|иного)\s+дел[еау]\b"
    r"|(?:ранее|предыдущ[а-яё]+|цитир[а-яё]*)\b[^:\f]{0,220}:"
    r"|(?:определением|решением)\s+(?:арбитражного\s+)?суда[^:\f]{0,150}"
    r"\b(?:постановлено|решено|определено)\s*:"
    r"|(?P<request>просит|просил[ао]?|просили|предлагает|ходатайствует)\b(?:[^:.;\r\n\f]{0,120}:|[ \t]*\r?\n\s*(?=\d{1,2}[.)]\s|[-–—•]\s)))", re.I,
)
_PARTY_REQUEST_CONTEXT = re.compile(
    r"\b(?:не|просит|просил[ао]?|просили|предлагает|ходатайствует)\b[^.;\f]{0,180}\Z", re.I,
)
_REPORTED_QUOTE = re.compile(r'[^:.;«„“"\f]{0,220}:\s*(?P<opening>[«„“"])')
_CURRENT_PARTY_RESUMPTION = re.compile(
    r"\s*\.?[ \t]*\r?\n\s*(?:(?:суд[ \t]+)?(?:установил[ао]?|определил[ао]?|решил[ао]?)\s*:|в\s+настоящем\s+деле\b)", re.I,
)


_COURT_ORDER_AFTER_REQUEST = re.compile(
    r"(?im)^[ \t]*руководствуясь\s+(?:стать[а-яё]*|ст\.)\s*\d"
    r"[^:;\f]{0,450}?,\s*арбитражный\s+суд\s+"
    r"(?:определил[ао]?|решил[ао]?)\s*:[ \t]*\r?$"
)
_PROPOSED_ORDER = re.compile(r"\b(?:проект[а-яё]*|следующего\s+содержания|в\s+редакции)\b", re.I)


def _party_context_current(text: str, start: int, *, filing_order: bool = False) -> bool:
    page = text.rfind("\f", 0, start) + 1
    prefix = text[page:start]
    for request in _PARTY_REQUEST_CONTEXT.finditer(prefix):
        if _outside_quotes(prefix, request.start()):
            return False
    for marker in _PARTY_REPORTED_CONTEXT.finditer(prefix):
        if not _outside_quotes(prefix, marker.start()):
            continue
        if filing_order and marker["request"]:
            from .appointment_extract import _FILING_OWNER_SUBMISSION, _FILING_COMPLIANCE
            order = _COURT_ORDER_AFTER_REQUEST.search(prefix, marker.end())
            if (order and _outside_quotes(prefix, order.start()) and _outside_quotes(prefix, order.end())
                    and not _PROPOSED_ORDER.search(prefix, 0, order.end())):
                findings = (found for pattern in (_FILING_OWNER_SUBMISSION, _FILING_COMPLIANCE)
                            for found in pattern.finditer(prefix, marker.end(), order.start()))
                # Discard "просит признать, что заявление подано ..." and
                # reported or negated arguments. The court finding starts its
                # own unnumbered sentence on a new line after completed prose.
                if any("\n" in found[0][:len(found[0]) - len(found[0].lstrip())]
                       and re.search(r"(?<!\d)[.!?]\s*$", prefix[:found.start()].rstrip())
                       and _outside_quotes(prefix, found.start()) for found in findings):
                    continue
        # A heading inside an unquoted reported act cannot prove a return to
        # the current court. Require closure of the report's own opening quote.
        lead = marker.end() - 1 if marker[0].endswith(":") else marker.end()
        quote = _REPORTED_QUOTE.match(prefix, lead)
        if not quote:
            return False
        stack = [_QUOTE_PAIRS[quote["opening"]]]
        for mark in _QUOTE_MARK.finditer(prefix, quote.end()):
            _advance_quote(stack, mark[0])
            if not stack:
                break
        if stack or not _CURRENT_PARTY_RESUMPTION.match(prefix, mark.end()):
            return False
    return True


def _clean(text: str) -> str:
    text = text.replace("\u00a0", " ")
    return re.sub(r"[ \t]+", " ", text)


def _header(text: str) -> str:
    """Шапка документа до резолютивной части: там стоит дата самого документа."""
    for marker in ("УСТАНОВИЛ", "ОПРЕДЕЛИЛ", "РЕШИЛ", "ПОСТАНОВИЛ"):
        idx = text.find(marker)
        if idx > 200:
            return text[:idx]
    return text[:1800]


# --- отдельные поля ---------------------------------------------------------

# Keep the canonical docket separate from its printed form with a numeric sub-index.
CASE_NUMBER_TOKEN = r"(?:[АA]\s?\d{1,2}|СИП)\s?[-–—]\s?\d{1,7}\s?/\s?\d{4}"
_INDEXED_CASE_TOKEN = (
    r"[АA][ \t]?\d{1,2}[ \t]?[-–—][ \t]?\d{1,7}[ \t]?[-–—][ \t]?\d{1,7}[ \t]?/[ \t]?\d{4}"
    r"(?![-–—/]\w|[ \t]*[-–—/][ \t]*\d)"
)
DOCUMENT_CASE_NUMBER_TOKEN = rf"(?:{CASE_NUMBER_TOKEN}|{_INDEXED_CASE_TOKEN})"
_PRIOR_BANKRUPTCY_JUDGMENT = re.compile(
    r"(?im)^[ \t]*решением[ \t\r\n]+арбитражного[ \t\r\n]+суда"
    r"[ \t\r\n]+[А-ЯЁа-яё \t\r\n-]{2,100}?[ \t\r\n]+от[ \t\r\n]+"
    r"(?P<date>\d{1,2}\.\d{1,2}\.\d{4})"
    r"(?:[ \t\r\n]+\(резолютивная[ \t\r\n]+[А-ЯЁа-яё \t\r\n]{1,60}"
    r"[ \t\r\n]+от[ \t\r\n]+\d{1,2}\.\d{1,2}\.\d{4}\))?"
    rf"[ \t\r\n]+по[ \t\r\n]+делу[ \t\r\n]+(?:[№N][ \t]*)?(?P<case>{DOCUMENT_CASE_NUMBER_TOKEN})"
    rf"[ \t\r\n]+(?P<name>{_OPERATIVE_NAME})[ \t\r\n]*\((?P<bio>{_OPERATIVE_BIOGRAPHY})\)"
    r"[ \t\r\n]+признан[а]?[ \t\r\n]+несостоятельн(?:ым|ой)[ \t\r\n]*\([ \t]*банкротом[ \t]*\)",
)
# Preserve the existing compact-only unlabelled fallback; labelled occurrences
# and the all-occurrence integrity scan retain optional single whitespace.
CASE_NUMBER_COMPACT_TOKEN = DOCUMENT_CASE_NUMBER_TOKEN.replace(r"\s?", "").replace(r"[ \t]?", "")


def normalize_document_case_number(value: str) -> str:
    """Strip a numeric sub-index only from a complete printed arbitration docket."""
    cleaned = validators.normalize_case_number(value)
    if cleaned and "\f" not in value and re.fullmatch(_INDEXED_CASE_TOKEN, cleaned):
        return re.sub(r"-\d+(?=/)", "", cleaned)
    return cleaned


_DOCUMENT_DOCKET = re.compile(rf"\b{DOCUMENT_CASE_NUMBER_TOKEN}\b(?!\s*[-‐‑–—−/]\s*\d)", re.I)
_UNRESOLVED_DOCKET = re.compile(
    r"\b(?:[АA]\s*\d+|СИП)\s*[-‐‑–—−/]|"
    r"\bдел[аоу]\s*[:№N]*\s*(?:[АA]\s*\d|СИП|\d)", re.I,
)


def document_dockets(text: str) -> tuple[set[str], str, bool]:
    """Return complete printed cases and flag any remaining ambiguous references."""
    cases = {normalize_document_case_number(m[0]) for m in _DOCUMENT_DOCKET.finditer(text)}
    remaining = _DOCUMENT_DOCKET.sub("", text)
    return cases, remaining, bool(_UNRESOLVED_DOCKET.search(remaining))


def find_case_number(text: str) -> Optional[str]:
    patterns = (
        rf"[Дд]ело\s*[№N]?\s*({DOCUMENT_CASE_NUMBER_TOKEN})\b",
        rf"[№N]\s*({DOCUMENT_CASE_NUMBER_TOKEN})\b",
        rf"\b({CASE_NUMBER_COMPACT_TOKEN})\b",
    )
    for pattern in patterns:
        m = re.search(pattern, text, re.I)
        if m:
            return normalize_document_case_number(m.group(1))
    return None


def find_doc_date(text: str) -> Optional[str]:
    chosen = _chosen_doc_date(text)
    return chosen[0] if chosen else None


def _chosen_doc_date(text: str) -> tuple[str, int, int] | None:
    full_text = _decision_full_text_date(text)
    if full_text:
        return full_text
    candidates = _date_candidates(text)
    if not candidates:
        return None
    # In a decision's two-date caption the date printed beside the case is
    # supporting evidence. If the caption failed validation, retain the
    # original tentative reading from the explicit date statements.
    decision = _DECISION_TITLE.search(text, 0, 650)
    column = (_DECISION_CASE_LINE.search(text, decision.end(),
                                         _page_window_end(text, decision.end(), decision.end() + 250))
              if decision else None)
    if column and column["column_quote"]:
        column_span = column.span("column_date")
        candidates = [item for item in candidates if item[1:] != column_span] or candidates
    heading = re.search(r"\b(?:ОПРЕДЕЛЕНИЕ|РЕШЕНИЕ|ПОСТАНОВЛЕНИЕ)\b", text[:600], re.I)
    if heading is not None:
        boundary = ROLE_BOUNDARY.search(text, heading.end())
        end = min(heading.end() + 250, boundary.start() if boundary else len(text))
        anchored = [item for item in candidates if heading.end() <= item[1] < end]
        if anchored:
            # Only the bounded act caption displaces the old fallback. A
            # numeric address/contact date before the heading is not evidence.
            return anchored[0]
    # Keep the existing uncertain suggestion outside an established caption;
    # metadata review still holds ambiguous/reference/participant dates.
    return min(candidates, key=lambda item: (
        not bool(re.search(r"[а-яё]", text[item[1]:item[2]])), item[1],
    ))


def _case_candidates(text: str) -> set[str]:
    return {value for value, _start, _end in _case_candidate_locations(text)}


def _case_candidate_locations(text: str) -> tuple[tuple[str, int, int], ...]:
    return tuple(
        (normalize_document_case_number(match.group(0)), match.start(), match.end())
        for match in re.finditer(
            rf"\b{DOCUMENT_CASE_NUMBER_TOKEN}\b", text, re.I
        )
    )


def _date_candidates(text: str) -> list[tuple[str, int, int]]:
    header = _header(text)
    found: list[tuple[str, int, int]] = []
    for match in re.finditer(
        rf"(?<![\d«])(?P<quote>«)?(?P<day>\d{{1,2}})(?(quote)»)[ \t\r\n]+"
        rf"(?P<month>{MONTHS_RE})[ \t\r\n]+(?P<year>\d{{4}})",
        header, re.I,
    ):
        stamp = f"{int(match['day']):02d}.{MONTHS[match['month'].lower()]:02d}.{match['year']}"
        found.append((stamp, match.start(), match.end()))
    for match in re.finditer(r"\b(\d{2})[.\-/](\d{2})[.\-/](\d{4})(?=\b|г(?:\.|ода\b))", header, re.I):
        found.append((f"{match.group(1)}.{match.group(2)}.{match.group(3)}", match.start(), match.end()))
    return sorted(found, key=lambda item: item[1])


_CAPTION_DATE = rf"(?:\d{{2}}[./-]\d{{2}}[./-]\d{{4}}|(?:«\d{{1,2}}»|\d{{1,2}})[ \t]+(?:{MONTHS_RE})[ \t]+\d{{4}})"
_CAPTION_DATE_END = r"(?:[ \t]*(?:г\.?|года))?[ \t]*\.?[ \t]*\r?\n"
_MIXED_NUMERIC_DATE = re.compile(r"\d{2}([./-])\d{2}(?!\1)[./-]\d{4}")
_DECISION_DATE_PAIR = re.compile(
    r"(?:[ \t]*\r?\n)*"
    rf"(?:[ \t]*(?P<printed>{_CAPTION_DATE}){_CAPTION_DATE_END}(?:[ \t]*\r?\n)*)?"
    r"[ \t]*резолютивная[ \t]+часть(?:[ \t]+(?P<decision>решения))?[ \t]+"
    r"(?:(?:оглашена|объявлена)[ \t]+(?:в[ \t]+(?:открытом[ \t]+)?судебном[ \t]+заседании[ \t]+)?"
    r"|(?P<adopted>принята)[ \t]+|(?P<prepared>изготовлена)[ \t]+)"
    rf"(?P<announced>{_CAPTION_DATE}){_CAPTION_DATE_END}"
    r"(?:[ \t]*\r?\n)*"
    r"[ \t]*(?:полный[ \t]+текст[ \t]+решения[ \t]+изготовлен|"
    r"решение[ \t]+изготовлено[ \t]+в[ \t]+полном[ \t]+объ[её]ме|"
    r"(?P<reordered>решение[ \t]+в[ \t]+полном[ \t]+объ[её]ме[ \t]+изготовлено))[ \t]+"
    rf"(?P<full>{_CAPTION_DATE}){_CAPTION_DATE_END}", re.I,
)
_DECISION_CASE_LINE = re.compile(
    rf"(?im)^[ \t]*(?:(?P<column_date>(?P<column_quote>«)?\d{{1,2}}(?(column_quote)»)"
    rf"[ \t]+(?:{MONTHS_RE})[ \t]+\d{{4}})[ \t]+(?:года|г\.?)[ \t]+)?"
    r"(?:г\.[ \t]*[а-яё-]+(?:[ \t]+[а-яё-]+){0,3}[ \t]+)?"
    rf"дело[ \t]+[№N][ \t]*(?P<number>{DOCUMENT_CASE_NUMBER_TOKEN})[ \t]*\r?\n",
)
_PDF_NUMERIC_DECISION_CASE_LINE = re.compile(
    rf"^[ \t]*(?P<column_date>\d{{2}}\.\d{{2}}\.\d{{4}})[ \t]+"
    rf"дело[ \t]+№[ \t]*(?P<number>{DOCUMENT_CASE_NUMBER_TOKEN})[ \t]*\r?\n", re.I | re.M,
)
_BANKRUPTCY_DECISION_SUBTITLE = re.compile(
    r"[ \t\r\n]*о[ \t]+признании[ \t]+должника[ \t]+банкротом[ \t]+и[ \t]+об[ \t]+"
    r"открытии[ \t]+конкурсного[ \t]+производства[ \t]*\r?\n"
    r"[ \t\r\n]*(?:(?:город|г\.)[ \t]+[а-яё-]+(?:[ \t]+[а-яё-]+){0,3}[ \t]*\r?\n[ \t\r\n]*)?",
    re.I,
)
_PDF_PERSONAL_DECISION_SUBTITLE = re.compile(
    r"[ \t\r\n]*о[ \t]+признании[ \t]+(?:должника[ \t]+[–—-][ \t]+гражданина[ \t]+банкротом"
    r"|гражданина[ \t\r\n]+несостоятельным[ \t\r\n]+\([ \t]*банкротом[ \t]*\)[ \t\r\n]+"
    r"и[ \t\r\n]+введении[ \t\r\n]+процедуры[ \t\r\n]+реализации[ \t\r\n]+его[ \t\r\n]+имущества)"
    r"[ \t]*\r?\n", re.I,
)
_PDF_FOREIGN_PETITION_DATA = re.compile(
    r"\b(?:чуж[а-яё]*[ \t\r\n]+(?:реквизит[а-яё]*|данн[а-яё]*|инн|снилс)"
    r"|(?:треть[а-яё]*|друг[а-яё]*|ин(?:ое|ого|ому|ым))[ \t\r\n]+лиц[а-яё]*)\b", re.I,
)
_COPIED_ACT_INTRO = re.compile(
    r"\b(?:(?:приобщен[аоы]?|приложен[аоы]?|представлен[аоы]?)[ \t]+"
    r"(?:к[ \t]+материалам[ \t]+дела[ \t]+)?копи[яию][ \t]+"
    r"|(?:копия|выдержка|цитата)[ \t]+(?:из[ \t]+)?)"
    r"(?:(?:судебного[ \t]+)?акта|решения|определения|постановления)\b",
    re.I,
)
_CAPTION_ACT_NAME = r"(?:решени[ея]|определени[ея]|постановлени[ея]|судебн[а-яё]*[ \t]+акт[а-яё]*)"
_REPORTED_CAPTION_INTRO = (
    rf"\b(?:(?:ранее|предыдущ[а-яё]+|обжалуем[а-яё]+|цитир[а-яё]+)\b"
    rf"[^\r\n\f:]{{0,120}}\b{_CAPTION_ACT_NAME}"
    rf"|(?:текст|цитата|выдержка|выписка)[ \t]+(?:из[ \t]+)?{_CAPTION_ACT_NAME}"
    r"|(?P<direct>суд[ \t]+(?:цитирует|приводит)|судом[ \t]+(?:цитируется|приводится)"
    r"|(?:цитируется|приводится)[ \t]+(?:судом|содержание|текст|копия|выписка|выдержка))"
    r"|(?:решением|определением|постановлением)[ \t]+(?:арбитражного[ \t]+)?суда"
    r"[^\r\n\f:]{0,120}\b(?:постановлено|решено|определено))"
    r"[^\r\n\f:]{0,120}:[ \t]*\r?\n"
)
_CAPTION_REPORT = re.compile(_REPORTED_CAPTION_INTRO, re.I)
_CAPTION_ATTACHMENT = r"приложение[ \t]+(?:№[ \t]*)?\d{1,3}[ \t]*\r?$"
_CAPTION_ATTACHMENT_LINE = re.compile(r"^[ \t]*" + _CAPTION_ATTACHMENT, re.I | re.M)
_CAPTION_REPORTED_ATTACHMENT = re.compile(
    _REPORTED_CAPTION_INTRO + r"[ \t\r\n\f]*" + _CAPTION_ATTACHMENT, re.I | re.M,
)
_REFERENCED_DECISION_TITLE = re.compile(
    _REPORTED_CAPTION_INTRO + r"(?:[ \t]*\r?\n)*"
    r"(?:[ \t]*арбитражный[ \t]+суд[^\r\n\f]{0,160}\r?\n)?[ \t\r\n]*\Z",
    re.I,
)


_DECISION_ANNOUNCEMENT_CAPTION = re.compile(
    r"[ \t\r\n]*\([ \t]*резолютивная[ \t]+часть(?:[ \t]+решения)?[ \t]+"
    rf"(?:объявлена|оглашена)[ \t]+(?P<announced>{_CAPTION_DATE})[ \t]*(?:г\.?|года)?[ \t]*\)"
    r"[ \t]*\r?\n(?:[ \t]*\r?\n)*"
    r"[ \t]*(?:г\.[ \t]*[а-яё-]+(?:[ \t]+[а-яё-]+){0,3}[ \t]+)?"
    rf"дело[ \t]+[№N][ \t]*(?P<case>{DOCUMENT_CASE_NUMBER_TOKEN})[ \t]*\r?\n"
    rf"[ \t]*(?P<issued>{_CAPTION_DATE}){_CAPTION_DATE_END}", re.I,
)


def _decision_subtitle_date(text, title, caption_limit, expected_case):
    if "\f" in text[:title.start()] or not _party_context_current(text, title.start()):
        return None
    pair = _DECISION_ANNOUNCEMENT_CAPTION.match(text, title.end(), caption_limit)
    if not pair or (expected_case
                    and normalize_document_case_number(pair["case"]) != normalize_document_case_number(expected_case)):
        return None
    if not re.search(r"\bарбитражный[ \t]+суд\b", text[:title.start()], re.I):
        return None
    following = text[pair.end():caption_limit]
    body = re.search(r"\bрассмотрев\b", following, re.I)
    if not body:
        return None
    caption_end = pair.end() + body.start()
    observed = [item for item in _date_candidates(text) if title.end() <= item[1] < caption_end]
    spans = [pair.span("announced"), pair.span("issued")]
    if [item[1:] for item in observed] != spans or len(_case_candidates(text[title.end():caption_end])) != 1:
        return None
    try:
        announced, issued = (date(*reversed([int(part) for part in item[0].split(".")])) for item in observed)
    except ValueError:
        return None
    return observed[1] if announced <= issued else None


def _decision_full_text_date(
    text: str, expected_case: str | None = None, *, composition_start: int | None = None,
    numeric_case_row: re.Match[str] | None = None, separate_production: bool = False, printed_city: bool = False,
) -> tuple[str, int, int] | None:
    """Read exact decision-caption statements across formatting-only blanks."""
    title = _DECISION_TITLE.search(text, 0, 650)
    if not title or _OTHER_ACT_TITLE.search(text, 0, 650) or not _outside_quotes(text, title.start(), across_pages=True):
        return None
    # A colon-ended reference introduction scopes the following reproduced
    # caption, even when OCR has omitted its surrounding quotation marks.
    prefix_start = max(text.rfind("\f", 0, title.start()) + 1, title.start() - 270)
    if (_REFERENCED_DECISION_TITLE.search(text[prefix_start:title.start()])
            or _CAPTION_REPORTED_ATTACHMENT.search(text, 0, title.start())
            or any(report["direct"] for report in _CAPTION_REPORT.finditer(text, 0, title.start()))):
        return None
    caption_limit = _page_window_end(text, title.end(), min(len(text), title.end() + 650))
    if composition_start is None:
        if subtitle_date := _decision_subtitle_date(text, title, caption_limit, expected_case):
            return subtitle_date
    case = numeric_case_row or _DECISION_CASE_LINE.search(text, title.end(), min(title.end() + 250, caption_limit))
    if not case or (
        expected_case and normalize_document_case_number(case['number']) != normalize_document_case_number(expected_case)
    ):
        return None
    if (not _outside_quotes(text, case.start())
            or _CAPTION_REPORT.search(text, title.end(), case.start())):
        return None
    if composition_start is None:
        hearing = re.search(r"\bрассмотрев\b", text[case.end():caption_limit], re.I)
        if not hearing:
            return None
        caption_end = case.end() + hearing.start()
    else:
        if ((not case['column_date'] and not (separate_production or printed_city))
                or not case.end() <= composition_start <= caption_limit):
            return None
        caption_end = composition_start
    pair_start = case.end()
    if printed_city:
        locality = re.compile(rf"(?:[ \t]*\r?\n)*[ \t]*{_FULL_CITY}[ \t]+").match(text, pair_start, caption_end)
        docket_prefix = text[case.start():case.start('number')]
        if (not locality or case['column_date'] or composition_start is None
                or text[title.end():case.start()].strip()
                or not re.fullmatch(r"[ \t]*дело[ \t]+[№N][ \t]*", docket_prefix, re.I)):
            return None
        pair_start = locality.end()
    pair = _DECISION_DATE_PAIR.match(text, pair_start, caption_end)
    if (not pair or (not pair['decision'] and not pair['printed'])
            or len(_case_candidates(text[title.end():caption_end])) != 1
            or bool(pair['prepared']) != separate_production
            or (separate_production and (composition_start is None or case['column_date'] or not pair['printed']))):
        return None
    if printed_city and (not pair['printed'] or not pair['decision'] or pair['adopted']):
        return None
    if (numeric_case_row or separate_production or printed_city) and any(
        _MIXED_NUMERIC_DATE.fullmatch(pair[name] or "") for name in ("printed", "announced", "full")
    ):
        return None
    if composition_start is not None and text[pair.end():caption_end].strip():
        return None
    has_role_subtitle = ROLE_BOUNDARY.search(text, title.end(), case.start())
    if has_role_subtitle and not (
        (case['column_date'] or pair['printed'])
        and _BANKRUPTCY_DECISION_SUBTITLE.fullmatch(text, title.end(), case.start())
    ):
        return None
    if (pair['adopted'] or pair['reordered'] or pair['prepared']) and not (
        pair['decision'] and (case['column_date'] or pair['printed'])
        and re.search(r"\bарбитражный[ \t]+суд\b", text[:title.start()], re.I)
        and _party_context_current(text, title.start())
    ):
        return None
    if (has_role_subtitle or pair['adopted'] or pair['reordered'] or pair['prepared']) and (
        _COPIED_ACT_INTRO.search(text, 0, caption_end)
        or _CAPTION_REPORT.search(text, case.end(), caption_end)
        or not _outside_quotes(text, caption_end, across_pages=True)
    ):
        return None
    dates = _date_candidates(text)
    selected = [next((item for item in dates if item[1:] == pair.span(name)), None)
                for name in ('announced', 'full')]
    allowed_spans = {pair.span('announced'), pair.span('full')}
    if pair['printed']:
        printed = next((item for item in dates if item[1:] == pair.span('printed')), None)
        if (not printed or not selected[1] or printed[0] != selected[1][0]
                or not re.search(r"\bарбитражный[ \t]+суд\b", text[:title.start()], re.I)
                or not _party_context_current(text, title.start())):
            return None
        allowed_spans.add(pair.span('printed'))
    if case['column_date']:
        # A dated case row may repeat the full-text date in a separate span.
        column_span = case.span('column_date')
        if not selected[1] or not any(item[1:] == column_span and item[0] == selected[1][0] for item in dates):
            return None
        allowed_spans.add(column_span)
    if any(item is None for item in selected) or any(
        title.end() <= start < caption_end and (start, end) not in allowed_spans
        for _value, start, end in dates
    ):
        return None
    try:
        parsed = [date(*reversed([int(part) for part in item[0].split('.')])) for item in selected]
    except ValueError:
        return None
    if parsed[0] > parsed[1] or (separate_production and parsed[0] == parsed[1]):
        return None
    return selected[1]


_PDF_FINDINGS_OPENING = r"у[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л[ао]?[ \t]*:"
_DETERMINATION_BODY_START = re.compile(
    r"(?im)^[ \t]*(?:арбитражный[ \t]+суд\b[^\f:.]{0,130}?\bв\s+составе\b"
    r"|судья[ \t]+арбитражного[ \t]+суда\b|(?:рассмотрев|при[ \t]+ведении[ \t]+протокола)\b"
    rf"|{_PDF_FINDINGS_OPENING})",
)
_DETERMINATION_DATE_REFERENCE = re.compile(
    rf"\b(?:(?:выписка|выдержка|цитата|текст|копия)[ \t]+(?:из[ \t]+)?{_CAPTION_ACT_NAME}"
    rf"|(?:обжалуем[а-яё]*|предыдущ[а-яё]*|цитируем[а-яё]*)[ \t]+{_CAPTION_ACT_NAME})\b",
    re.I,
)
_CAPTION_PLACE_NAME = r"[А-ЯЁ][а-яёА-ЯЁ]+(?:[- ][А-ЯЁ][а-яёА-ЯЁ]+){0,3}"
_DETERMINATION_CITY = rf"(?i:г\.)[ \t]*{_CAPTION_PLACE_NAME}"
_FULL_CITY = rf"(?i:город)[ \t]+{_CAPTION_PLACE_NAME}"
_PDF_LOCALITY_DATE = re.compile(
    rf"(?:^|(?<=\f))[ \t]*(?:{_FULL_CITY}|{_DETERMINATION_CITY})"
    rf"(?:[ \t]+|[ \t]*\r?\n[ \t\r\n]*){_CAPTION_DATE}\b",
    re.I | re.M,
)
_DETERMINATION_DATE_PREFIX = re.compile(
    rf"[ \t]*(?:(?i:дата[ \t]+судебного[ \t]+акта)[ \t]*:|{_DETERMINATION_CITY})?[ \t]*",
)
_DETERMINATION_DATE_SUFFIX = re.compile(
    rf"[ \t]*(?i:год(?:а)?|г\.?)?[ \t]*[.,]?[ \t]*(?:{_DETERMINATION_CITY})?[ \t\r]*",
)
_DETERMINATION_DOCKET_SUFFIX = re.compile(r"[ \t]*-\d{1,3}-Б/\d{1,4}[ \t\r]*", re.I)
_DECISION_DOCKET_SUFFIX = re.compile(r"[ \t]*-\d{1,3}[ \t\r]*")
_CAPTION_ANNOUNCEMENT = re.compile(
    r"^[ \t]*резолютивная[ \t]+часть(?:[ \t]+(?P<act>определения|решения))?[ \t]+(?:оглашена|объявлена)[ \t]+"
    rf"(?P<announced>{_CAPTION_DATE}){_CAPTION_DATE_END}", re.I | re.M,
)
_CAPTION_SHORT_ANNOUNCEMENT = re.compile(
    r"^[ \t]*резолютивная[ \t]+часть(?:[ \t]+(?P<act>определения|решения))?[ \t]+(?:от|принята)[ \t]+"
    rf"(?P<announced>{_CAPTION_DATE}){_CAPTION_DATE_END}", re.I | re.M,
)
_CAPTION_SEPARATE_DISPOSITION = re.compile(
    r"(?:^|(?<=\f))[ \t]*решение[ \t]+в[ \t]+виде[ \t]+резолютивной[ \t]+части[ \t]+принято[ \t]+"
    rf"(?P<announced>{_CAPTION_DATE}){_CAPTION_DATE_END}", re.I | re.M,
)
_DETERMINATION_FULL_TEXT = re.compile(
    rf"[ \t\r\n]*полный[ \t]+текст[ \t]+определения[ \t]+изготовлен[ \t]+"
    rf"(?P<issued>{_CAPTION_DATE}){_CAPTION_DATE_END}[ \t\r\n]*\Z", re.I,
)
_DETERMINATION_SUPERVISION_SUBTITLE = re.compile(
    r"[ \t\r\n]*о[ \t]+признании[ \t]+требований[ \t\r\n]+(?:заявителя|уполномоченного[ \t]+органа)"
    r"[ \t\r\n]+обоснованными[ \t\r\n]+и[ \t\r\n]+введении[ \t\r\n]+наблюдения"
    r"(?:[ \t\r\n]+в[ \t]+отношении[ \t]+юридического[ \t]+лица)?"
    r"(?:[ \t]*,[ \t\r\n]*об[ \t]+утверждении[ \t]+временного[ \t]+управляющего)?"
    rf"[ \t]*\r?\n[ \t\r\n]*(?:(?i:город|г\.)[ \t]+{_CAPTION_PLACE_NAME}[ \t]*\r?\n[ \t\r\n]*)?", re.I,
)
_DETERMINATION_OPENING_SUBTITLE = re.compile(
    r"[ \t]*\r?\n\s*(?i:о\s+принятии\s+(?:к\s+производству\s+)?заявления\s+(?:должника|кредитора)"
    r"(?:\s+о\s+признании\s+(?:(?:его|е[её]|себя|должника)\s+)?несостоятельн(?:ым|ой)"
    r"(?:\s*\(\s*банкротом\s*\))?)?"
    r"(?:\s*,\s*(?:о\s+)?подготовке\s+дела\s+к\s+судебному\s+разбирательству)?"
    r"(?:\s*,?\s*и\s+(?:о\s+)?назначении\s+судебного\s+заседания"
    r"(?:\s+по\s+(?:проверке|рассмотрению)\s+обоснованности"
    r"\s+(?:(?:заявления|требований)\s+заявителя|заявления))?)?)"
    rf"[ \t]*(?:\r?\n\s*(?i:г\.|с\.|п\.|пос\.)[ \t]*{_CAPTION_PLACE_NAME})?[ \t\r\n]*",
)
_KAD_ABBREVIATED_CASE_TOKEN = r"[АA][ \t]?\d{1,2}[ \t]?[-–—][ \t]?\d{1,7}[ \t]?/[ \t]?\d{2}"
_KAD_SHORT_DOCKET_SUFFIX = re.compile(r"-[0-9]{1,3}-[0-9]{1,3}[ \t]*«[А-ЯЁ]»[ \t\r]*")
_KAD_ABBREVIATED_CASE_LABEL = re.compile(
    rf"\bдело[ \t]+[№N][ \t]*(?P<value>{_KAD_ABBREVIATED_CASE_TOKEN})\b", re.I,
)
_DECISION_DATE_REFERENCE = re.compile(
    r"\b(?:резолютивная\s+часть|полный\s+текст\s+решения"
    r"|решение\s+(?:изготовлено\s+в\s+полном\s+объ[её]ме"
    r"|в\s+полном\s+объ[её]ме\s+изготовлено))\b", re.I,
)
_SIP_COURT_NAME = r"суд[ \t]+по[ \t]+интеллектуальным[ \t]+правам"
_PDF_COURT_NAME = rf"(?P<court>(?P<sip>{_SIP_COURT_NAME})|арбитражный[ \t]+суд[ \t]+[а-яё][а-яё \t-]{{1,100}}?)"
_PDF_COURT_MASTHEAD = re.compile(rf"^[ \t]*{_PDF_COURT_NAME}[ \t]*\r?$", re.I | re.M)
_PDF_MASTHEAD_PREFIX = re.compile(r"\s*(?:\d[\d()/_.–—-]*\s*)?")
_PDF_REPRODUCED_ACT_NOTICE = re.compile(
    rf"^[ \t]*проект[ \t]*[.:]?[ \t]*\r?$"
    rf"|^[ \t]*(?:(?:ниже|далее)[ \t]+привед[её]н[ао]?[ \t]+(?:{_CAPTION_ACT_NAME}|резолютивная[ \t]+часть)"
    rf"|(?:копия|выписка|выдержка|цитата|проект)[ \t]+(?:из[ \t]+)?{_CAPTION_ACT_NAME})\b", re.I | re.M,
)
_PDF_LATER_CAPTION_DATE = re.compile(
    rf"(?:^|(?<=\f))[ \t]*(?:{_DECISION_DATE_REFERENCE.pattern}"
    r"|дата[ \t]+(?:(?:вынесения|принятия)[ \t]+)?(?:судебного[ \t]+акта|решения|определения)"
    rf"|полный[ \t]+текст[ \t]+определения|(?:решение|определение)[ \t]+(?:принято|вынесено)"
    rf"[ \t]+(?:судом[ \t]+)?{_CAPTION_DATE})\b",
    re.I | re.M,
)
_PDF_CURRENT_DETERMINATION_DATE = re.compile(
    r"\b(?:(?:настоящее\s+определение|определение\s+по\s+настоящему\s+делу|по\s+настоящему\s+делу\s+определение)"
    r"\s+(?:принято|вынесено|изготовлено)"
    r"|дат(?:а|ой)\s+(?:(?:вынесения|принятия|изготовления)\s+)?настоящего\s+определения)\b",
    re.I,
)
_PDF_PRIOR_PROCEEDINGS_DOCKET = re.compile(
    rf"^[ \t]*определением[ \t\r\n]+арбитражного[ \t\r\n]+суда[а-яё \t\r\n–—-]{{1,120}}?"
    rf"[ \t\r\n]+от[ \t\r\n]+(?P<issued>{_CAPTION_DATE})(?:[ \t]+(?:года|г\.))?"
    r"(?:[ \t\r\n]+(?:исковое[ \t\r\n]+)?заявление[ \t\r\n]+"
    r"принято[ \t\r\n]+к[ \t\r\n]+производству[ \t\r\n]+суда[ \t]*,)?"
    r"[ \t\r\n]+возбуждено[ \t\r\n]+производство[ \t\r\n]+по[ \t\r\n]+делу[ \t\r\n]*(?:№[ \t]*)?"
    rf"(?P<case>{DOCUMENT_CASE_NUMBER_TOKEN})\b"
    r"(?:[ \t]*/[ \t]*л\.[ \t]*д\.[ \t]*\d{1,4}(?:[ \t]*[-–—][ \t]*\d{1,4})?[ \t]*/)?"
    r"[ \t]*\.[ \t]*\r?$", re.I | re.M,
)
_PDF_PRIOR_PROCEEDINGS_SECTION = re.compile(
    r"^[ \t]*(?:(?:суд[ \t]+)?установил[ао]?|обстоятельства[ \t]+дела)[ \t]*:[ \t]*\r?$", re.I | re.M,
)
_PDF_EXPLICIT_CURRENT_DECISION_DATE = re.compile(
    r"\b(?:(?:настоящее\s+решение|решение\s+по\s+настоящему\s+делу"
    r"|по\s+настоящему\s+делу\s+решение)\s+(?:принято|изготовлено|вынесено)\b"
    r"|дат(?:а|ой)\s+(?:(?:вынесения|принятия|изготовления)\s+)?настоящего\s+решения\b)", re.I,
)
_SIP_COMPOSITION = re.compile(
    r"^[ \t]*суд[ \t]+(?:по[ \t]+)?интеллектуальным[ \t]+правам[ \t]+в[ \t]+составе\b", re.I | re.M,
)
_SIP_REASONING = re.compile(
    rf"^[ \t]*(?:{_QUOTE_MARK.pattern}[ \t]*)?(?:суд[ \t]+)?(?P<verb>рассмотрев|рассмотрел[ао]?)\b", re.I | re.M,
)
_HEARING_MINUTES_PREAMBLE = r"при\s+ведении\s+протокола\s+(?:судебного\s+)?заседания\s+"
_HEARING_MINUTES_OFFICER = (
    _HEARING_MINUTES_PREAMBLE +
    r"(?:помощником\s+судьи|секретар[её]м\s+(?:судебного\s+)?заседания)"
)
_PDF_DECISION_COMPOSITION = re.compile(
    rf"^[ \t]*{_PDF_COURT_NAME}[ \t]+в[ \t]+составе\b", re.I | re.M,
)
_PDF_SINGLE_JUDGE_COMPOSITION = re.compile(
    rf"^[ \t]*{_PDF_COURT_NAME}[ \t]+в[ \t]+лице(?=[ \t]+судьи\b)", re.I | re.M,
)
_PDF_WRAPPED_DECISION_COMPOSITION = re.compile(
    rf"(?:^|(?<=\f))[ \t]*{_PDF_COURT_NAME}[ \t]*\r?\n[ \t\r\n]*в[ \t]+составе\b", re.I | re.M,
)
_PDF_LATER_SINGLE_JUDGE_COMPOSITION = re.compile(
    rf"(?:^|(?<=\f))[ \t]*{_PDF_COURT_NAME}[ \t\r\n]+в[ \t\r\n]+лице[ \t\r\n]+судьи\b", re.I | re.M,
)
_PDF_DOCKET_LINE = re.compile(
    rf"(?:^|(?<=\f))[ \t]*(?:(?P<date>{_CAPTION_DATE})(?:[ \t]+(?:года|г\.?))?[ \t]+)?"
    rf"(?:{_DETERMINATION_CITY}[ \t]+)?дело[ \t]+[№N][ \t]*(?P<case>"
    + rf"{_INDEXED_CASE_TOKEN}|"
    + CASE_NUMBER_TOKEN.replace(r"\d{4}", r"(?:\d{4}|\d{2})")
    + r")(?:[ \t]*-[ \t]*(?P<suffix>\d{1,3}))?[ \t]*\r?$", re.I | re.M,
)
_PDF_DATE_BELOW_DOCKET = re.compile(
    rf"[ \t]*\r?\n[ \t\r\n]*{_CAPTION_DATE}(?:[ \t]*(?:г\.?|года))?[ \t]*\.?[ \t]*(?:\r?\n|(?=\f|\Z))",
    re.I,
)
_PDF_COURT_AND_DOCKET = re.compile(
    rf"(?:^|(?<=\f))[ \t]*{_PDF_COURT_NAME}[ \t]*\r?\n[ \t\r\n]*" + _PDF_DOCKET_LINE.pattern, re.I | re.M,
)
_JUDICIAL_ORDER_WORDS = tuple(r"[ \t]*".join(word) for word in ("судебный", "приказ"))
_JUDICIAL_ORDER_GENITIVE = r"\s+".join(r"[ \t]*".join(word) for word in ("судебного", "приказа"))
_JUDICIAL_ORDER_TITLE = re.compile(
    r"^[ \t]*(?P<title>" + r"[ \t]+".join(_JUDICIAL_ORDER_WORDS) + r")[ \t]*\r?$", re.I | re.M,
)
_JUDICIAL_ORDER_COPY = re.compile(
    r"^[ \t]*приложение[ \t]*\r?$"
    rf"|\b(?:(?:копия|текст|выдержка|цитата|выписка)\s+(?:из\s+)?{_JUDICIAL_ORDER_GENITIVE}"
    r"|(?:воспроизводится|воспроизвед[её]н|приводится|привед[её]н|цитируется|процитирован"
    rf"|приложен(?:\s+к\s+материалам\s+дела)?)\s+{r'\s+'.join(_JUDICIAL_ORDER_WORDS)})\b", re.I | re.M,
)
_JUDICIAL_ORDER_RESULT = re.compile(r"^[ \t]*взыскать\b", re.I | re.M)
_DECISION_DISPOSITION_TITLE = re.compile(
    r"^[ \t]*(?P<title>резолютивная[ \t]+часть[ \t]+решения[ \t]+суда)[ \t]*\r?$", re.I | re.M,
)
_DECISION_DISPOSITION_RULING = re.compile(r"^[ \t]*решил[ \t]*:[ \t]*\r?$", re.I | re.M)
_DECISION_DISPOSITION_COPY = re.compile(
    r"^[ \t]*приложение[ \t]*\r?$"
    r"|\b(?:(?:копия|текст|выдержка|цитата|выписка)\s+(?:из\s+)?резолютивной\s+части\s+решения"
    r"|(?:воспроизводится|воспроизведена|приводится|приведена|цитируется|приложена)"
    r"\s+резолютивная\s+часть\s+решения)\b", re.I | re.M,
)
_DECISION_DISPOSITION_RESULT = re.compile(
    r"(?:\d{1,2}[.)][ \t]+)?(?:(?P<claim>исковые\s+требования\b.{1,900}?)\b(?P<claim_verb>удовлетворить)"
    r"|(?P<verb>признать|удовлетворить|отказать|взыскать))\b", re.I | re.S,
)
_PDF_ACT_COURT_LINE = re.compile(
    rf"(?:^|(?<=\f))[ \t]*(?:судья[ \t]+арбитражного[ \t]+суда\b|{_PDF_COURT_NAME}"
    r"(?:(?P<composition>[ \t]+в[ \t]+(?:составе|лице[ \t]+судьи))\b|[ \t]*\r?$))", re.I | re.M,
)
_JUDICIAL_ORDER_LATER_ISSUE_DATE = re.compile(
    rf"\bдата\s+(?:(?:вынесения|принятия)\s+)?судебного\s+(?:акта|приказа)"
    rf"\s*[:—-]?\s*{_CAPTION_DATE}", re.I,
)
_RETURN_ORDER_SUBTITLE = r"[ \t\r\n]*о[ \t]+возвращении[ \t]+(?:искового[ \t]+)?заявления[ \t]*\r?\n"
_RETURN_ORDER_CAPTION = re.compile(
    _RETURN_ORDER_SUBTITLE +
    r"(?:[ \t]*\r?\n)*"
    rf"[ \t]*(?-i:{_DETERMINATION_CITY})[ \t]+№[ \t]*(?P<case>{DOCUMENT_CASE_NUMBER_TOKEN})"
    r"(?:[ \t]*-\d{1,3}[ \t]*-\d{1,3}|[ \t]*\r?\n[ \t]*\d{1,3}[ \t]*-[ \t]*\d{1,3})?"
    rf"[ \t]*\r?\n(?:[ \t]*\r?\n)*[ \t]*(?P<date>{_CAPTION_DATE}){_CAPTION_DATE_END}",
    re.I,
)
_SIP_DATED_DOCKET = (
    rf"[ \t]*(?P<date>{_CAPTION_DATE})[ \t]+(?:года|г\.)[ \t]+"
    rf"дело[ \t]+№[ \t]*(?P<case>{DOCUMENT_CASE_NUMBER_TOKEN})[ \t]*\r?$"
)
_SIP_RETURN_ORDER_CAPTION = re.compile(
    _RETURN_ORDER_SUBTITLE +
    rf"[ \t\r\n]*(?:(?:г\.|город)[ \t]+)?(?-i:{_CAPTION_PLACE_NAME})[ \t]*\r?\n"
    rf"[ \t\r\n]*{_SIP_DATED_DOCKET}\n", re.I | re.M,
)
_SIP_RETURN_ORDER_LATER_DOCKET = re.compile(r"(?:^|(?<=\f))" + _SIP_DATED_DOCKET, re.I | re.M)
_SIP_TERMINATION_CAPTION = re.compile(
    r"[ \t\r\n]*о[ \t]+прекращении[ \t]+производства[ \t]+по[ \t]+делу[ \t]*\r?\n"
    r"[ \t]*в[ \t]+связи[ \t]+с[ \t]+принятием[ \t]+отказа[ \t]+от[ \t]+иска[ \t]*\r?\n"
    rf"[ \t\r\n]*(?:(?:г\.|город)[ \t]+)?(?-i:{_CAPTION_PLACE_NAME})[ \t]*\r?\n"
    rf"[ \t\r\n]*{_SIP_DATED_DOCKET}\n", re.I | re.M,
)
_SIP_JUDGE_PREFIX = r"судья[ \t]+суда[ \t]+по[ \t]+интеллектуальным[ \t]+правам"
_RETURN_ORDER_JUDGE_PREFIX = re.compile(
    rf"[ \t\r\n]*(?:судья|{_PDF_COURT_NAME}[ \t\r\n]+в[ \t]+(?:составе|лице)[ \t]+судьи)\b",
    re.I,
)


def _printed_issue_caption(
    text: str, expected_case: str, *, abbreviated_case: bool = False,
    standalone_decision_date: bool = False, short_announcement: bool = False,
    require_docket_suffix: bool = False, separate_disposition: bool = False, full_city_name: bool = False,
    personal_case_subtitle: bool = False,
) -> tuple[str, int, int] | None:
    """Confirm a regional court's printed issue date bound to the current docket."""
    from .appointment_extract import _CASE_LINE, _REPRODUCED_ORDER, _appointment_caption_dates

    if expected_case.startswith('СИП-'):
        return None
    page_end = _page_window_end(text, 0, min(len(text), 1100))
    decision = _DECISION_TITLE.search(text, 0, min(page_end, 550))
    determination = _OTHER_ACT_TITLE.search(text, 0, min(page_end, 550))
    title = decision or determination
    if not title:
        return None
    subtitle = _PDF_PERSONAL_DECISION_SUBTITLE.match(text, title.end(), page_end) if personal_case_subtitle else None
    if ((personal_case_subtitle and not subtitle) or (determination and (decision or not determination["determination"]))
            or not _outside_quotes(text, title.start())
            or _DECISION_TITLE.search(text, title.end()) or _OTHER_ACT_TITLE.search(text, title.end())
            or _REPRODUCED_ORDER.search(text, 0, title.start())
            or _CAPTION_ATTACHMENT_LINE.search(text, 0, title.start())
            or not _party_context_current(text, title.start())
            or not re.search(r"\bарбитражный[ \t]+суд\b", text[:title.start()], re.I)):
        return None
    body = _DETERMINATION_BODY_START.search(text, title.end(), page_end)
    if not body:
        return None
    header = text[:body.start()]
    if _APPEAL_ARGUMENT_INTRO.search(header) or _CAPTION_REPORT.search(header):
        return None
    case_scope = header
    if standalone_decision_date:
        # A composition line ends the layout caption. Check any separately
        # stated announcement or full-text date before the court starts reasoning.
        composition = text[body.start():page_end]
        reasoning = re.search(r"\b(?:рассмотрев|установил[ао]?)\b", composition, re.I)
        composition_end = reasoning.start() if reasoning else len(composition)
        if _DECISION_DATE_REFERENCE.search(composition, 0, composition_end):
            return None
        case_scope = text[:body.start() + composition_end]
    if abbreviated_case or standalone_decision_date:
        short_case = expected_case[:-4] + expected_case[-2:]
        short_candidates = {normalize_document_case_number(match[0]) for match in
                            re.finditer(rf"\b{_KAD_ABBREVIATED_CASE_TOKEN}\b", case_scope, re.I)}
        if short_candidates - {short_case}:
            return None
    if abbreviated_case:
        cases = list(_KAD_ABBREVIATED_CASE_LABEL.finditer(header))
        case_matches = (len(cases) == 1 and cases[0].start() >= title.end()
                        and normalize_document_case_number(cases[0]["value"]) == short_case
                        and not _case_candidates(header))
    else:
        cases = list(_CASE_LINE.finditer(header))
        case_matches = len(cases) == 1 and _case_candidates(header) == {expected_case}
    if not case_matches or not _outside_quotes(header, cases[0].start()):
        return None
    observed_dates = _date_candidates(header)
    if decision and not standalone_decision_date and (full_text := _decision_full_text_date(text, expected_case)):
        # A dated announcement and a verified full text can establish the
        # source date even when the caption has no separate printed date row.
        if (full_text in observed_dates and all(stamp[-4:] >= expected_case[-4:]
                                                for stamp, start, _ in observed_dates if start >= title.end())):
            return full_text
    exact_native_caption = full_city_name or personal_case_subtitle
    dates = ([row for row in observed_dates if row[1] >= title.end()] if exact_native_caption
             else list(_appointment_caption_dates(header, title)))
    if len(dates) != 1 or dates[0] not in observed_dates:
        return None
    value, start, end = dates[0]
    line_end = header.find("\n", end)
    if line_end < 0:
        line_end = len(header)
    additional_dates = [row for row in observed_dates if row != dates[0]]
    supervision_caption = False
    full = None
    has_short_announcement = short_announcement or separate_disposition
    if standalone_decision_date and (not decision or (additional_dates and not has_short_announcement)):
        return None
    if has_short_announcement and len(additional_dates) != 1:
        return None
    if decision and not additional_dates and not standalone_decision_date:
        return None
    if additional_dates:
        announcement = _CAPTION_ANNOUNCEMENT
        if separate_disposition:
            announcement = _CAPTION_SEPARATE_DISPOSITION
        elif short_announcement:
            announcement = _CAPTION_SHORT_ANNOUNCEMENT
        announced = list(announcement.finditer(header, end))
        if len(announced) != 1 or len(additional_dates) not in (1, 2):
            return None
        earlier, left, right = additional_dates[0]
        act = None if separate_disposition else announced[0]["act"]
        if (announced[0].span("announced") != (left, right)
                or (act and act.lower() != ("решения" if decision else "определения"))
                or header[line_end:announced[0].start()].strip()
                or not _outside_quotes(header, left)
                or not _party_context_current(header, left)):
            return None
        if has_short_announcement and any(_MIXED_NUMERIC_DATE.fullmatch(raw)
                                          for raw in (header[start:end], header[left:right])):
            return None
        try:
            announced_day, issued_day = (date(*reversed(tuple(map(int, stamp.split(".")))))
                                         for stamp in (earlier, value))
        except ValueError:
            return None
        if announced_day.year < int(expected_case[-4:]) or announced_day > issued_day:
            return None
        if separate_disposition and (announced_day == issued_day or announcement.search(text, announced[0].end())):
            return None
        if len(additional_dates) == 2:
            full = _DETERMINATION_FULL_TEXT.match(header, announced[0].end())
            supervision_caption = bool(
                not decision and act and act.casefold() == "определения" and full
                and additional_dates[1] == (value, *full.span("issued"))
                and not _COPIED_ACT_INTRO.search(header)
            )
            if not supervision_caption:
                return None
    if any(not full or not full.start() <= reference.start() <= reference.end() <= full.end()
           for reference in _DETERMINATION_DATE_REFERENCE.finditer(header)):
        return None
    date_line_start = header.rfind("\n", 0, start) + 1
    date_prefix = header[date_line_start:start]
    city_on_date_row = exact_native_caption and re.fullmatch(rf"[ \t]*{_FULL_CITY}[ \t]+", date_prefix)
    if (start - title.end() > 250 or int(value[-4:]) < int(expected_case[-4:])
            or not (city_on_date_row or _DETERMINATION_DATE_PREFIX.fullmatch(date_prefix))
            or not _outside_quotes(header, start) or not _party_context_current(header, start)):
        return None
    if exact_native_caption:
        raw_date = header[start:end]
        if not re.fullmatch(_CAPTION_DATE, raw_date, re.I) or _MIXED_NUMERIC_DATE.fullmatch(raw_date):
            return None
        try:
            date(*reversed(tuple(map(int, value.split('.')))))
        except ValueError:
            return None
    case = cases[0]
    case_line_start = header.rfind("\n", 0, case.start()) + 1
    case_line_end = header.find("\n", case.end())
    if case_line_end < 0:
        case_line_end = len(header)
    joint_row = case_line_start <= start and end <= case.start()
    if joint_row:
        # The date and its allowed locality prefix already cover the left column.
        case_line_start = end
    caption_start = title.end()
    if subtitle:
        if subtitle.end() > min(case_line_start, date_line_start):
            return None
        caption_start = subtitle.end()
    if decision:
        # A quotation or a reported heading can follow the decision title.
        # Permit only formatting, a locality, and the same literal docket row.
        preface = header[caption_start:date_line_start]
        if case_line_end < date_line_start:
            preface = header[caption_start:case_line_start] + header[case_line_end:date_line_start]
        if full_city_name or city_on_date_row:
            if not (
                (city_on_date_row and case_line_end < date_line_start and not preface.strip()
                 and not header[case_line_start:case.start()].strip())
                or (joint_row and not date_prefix.strip() and re.fullmatch(rf"\s*{_FULL_CITY}\s*", preface))
            ):
                return None
        elif not re.fullmatch(rf"\s*(?:{_DETERMINATION_CITY}\s*)?", preface):
            return None
    preface = header[title.end():date_line_start]
    if supervision_caption and (not joint_row or not _DETERMINATION_SUPERVISION_SUBTITLE.fullmatch(preface)):
        return None
    if ROLE_BOUNDARY.search(header, caption_start, start) and not (
        joint_row and (supervision_caption or _DETERMINATION_OPENING_SUBTITLE.fullmatch(preface))
    ):
        return None
    case_suffix = header[case.end():case_line_end]
    docket_suffix = _DECISION_DOCKET_SUFFIX if decision else _DETERMINATION_DOCKET_SUFFIX
    has_sub_docket = (additional_dates or require_docket_suffix) and docket_suffix.fullmatch(case_suffix)
    if (abbreviated_case and determination and not additional_dates and not joint_row
            and case_line_end < date_line_start):
        # The two registry indices and quoted letter are not part of the KAD number.
        # Never strip them globally or accept an arbitrary trailing reference.
        has_sub_docket = (not header[title.end():case_line_start].strip()
                          and not header[case_line_end:date_line_start].strip()
                          and _KAD_SHORT_DOCKET_SUFFIX.fullmatch(case_suffix))
    if separate_disposition and has_sub_docket:
        return None
    if require_docket_suffix and (not decision or not standalone_decision_date or not has_sub_docket):
        return None
    if (not _DETERMINATION_DATE_SUFFIX.fullmatch(header[case_line_start:case.start()])
            or not (_DETERMINATION_DATE_SUFFIX.fullmatch(case_suffix) or has_sub_docket)):
        return None
    suffix = header[end:line_end]
    if end <= case.start() < case.end() <= line_end:
        suffix = header[end:case.start()] + ("" if has_sub_docket else header[case.end():line_end])
    if not _DETERMINATION_DATE_SUFFIX.fullmatch(suffix):
        return None
    return dates[0]


ACT_CAPTION_DATE_SOURCE = "act_caption_date"


def _native_paired_decision_caption(
    text: str, case: str, *, native_text_only: bool = False, shown_kad_date: str | None = None,
) -> tuple[tuple[str, int, int], re.Match[str]] | None:
    """Return the issue date and matching court masthead of a native PDF decision."""
    from .appointment_extract import _REPRODUCED_ORDER, _direct_act_context

    page_end = _page_window_end(text, 0, min(len(text), 1100))
    title = _DECISION_TITLE.search(text, 0, min(page_end, 550))
    if (not title or _OTHER_ACT_TITLE.search(text)
            or _DECISION_TITLE.search(text, title.end())
            or _CAPTION_ATTACHMENT_LINE.search(text, 0, title.start())
            or not _party_context_current(text, title.start())):
        return None
    masthead = text[:title.start()]
    if any(_REPRODUCED_ORDER.search(masthead, 0, line.end()) for line in re.finditer(r"\n", masthead)):
        return None
    sip = case.startswith('СИП-')
    body = _PDF_DECISION_COMPOSITION.search(text, title.end(), page_end)
    sip_alias = not body and sip
    if sip_alias:
        body = _SIP_COMPOSITION.search(text, title.end(), page_end)
    courts = list(_PDF_COURT_MASTHEAD.finditer(masthead))
    if (not body or len(courts) != 1 or bool(courts[0]['sip']) != sip
            or (not sip_alias and body['court'].casefold().split() != courts[0]['court'].casefold().split())
            or not _outside_quotes(text, courts[0].start())):
        return None
    if sip_alias:
        hearing = _SIP_REASONING.search(text, body.end(), page_end)
        if not hearing:
            return None
        reasoning = hearing.start('verb')
    else:
        hearing = re.search(r"\b(?:рассмотрев|рассмотрел[ао]?)\b", text[body.end():page_end], re.I)
        if not hearing:
            return None
        reasoning = body.end() + hearing.start()
    short_case_token = CASE_NUMBER_TOKEN.replace(r"\d{4}", r"\d{2}")
    if (not _direct_act_context(text, reasoning) or _COPIED_ACT_INTRO.search(text, 0, reasoning)
            or _PDF_DECISION_COMPOSITION.search(text, body.end(), reasoning)
            or _DECISION_DATE_REFERENCE.search(text, body.end(), reasoning)
            or any(body.end() <= start < reasoning or stamp[-4:] < case[-4:]
                   for stamp, start, _ in _date_candidates(text) if title.end() <= start < reasoning)
            or re.search(rf"\b{short_case_token}\b", text[:reasoning], re.I)
            or (sip_alias and not _native_sip_caption_context(text, case, title, body, reasoning))):
        return None
    issue = _decision_full_text_date(text, case, composition_start=body.start())
    if not issue and native_text_only and not sip:
        numeric_row = _PDF_NUMERIC_DECISION_CASE_LINE.search(text, title.end(), min(body.start(), title.end() + 250))
        issuer = " ".join(courts[0]['court'].split())
        issuer_key = issuer.casefold().split()
        same_case = {case, case[:-4] + case[-2:]}
        if numeric_row and _native_regional_issuer(text, case, "решение", issuer):
            issue = _decision_full_text_date(text, case, composition_start=body.start(), numeric_case_row=numeric_row)
        if (not issue and not numeric_row
                and (prepared := _decision_full_text_date(
                    text, case, composition_start=body.start(), separate_production=True,
                ))
                and _native_regional_issuer(text, case, "решение", issuer)
                and not _PDF_LATER_CAPTION_DATE.search(text, body.end())
                and not _PDF_EXPLICIT_CURRENT_DECISION_DATE.search(text, body.end())
                and not any(row['date'] or normalize_document_case_number(row['case']) not in same_case
                            for row in _PDF_DOCKET_LINE.finditer(text, body.end()))
                and not any(line['composition'] or not line['court']
                            for line in _PDF_ACT_COURT_LINE.finditer(text, page_end))
                and not _PDF_WRAPPED_DECISION_COMPOSITION.search(text, body.end())
                and not any(caption['court'].casefold().split() != issuer_key
                            for caption in _PDF_COURT_AND_DOCKET.finditer(text, page_end))):
            issue = prepared
        if (not issue and shown_kad_date and not numeric_row
                and (city_issue := _decision_full_text_date(text, case, composition_start=body.start(), printed_city=True))
                and city_issue[0] == shown_kad_date
                and _native_regional_issuer(text, case, "решение", issuer, require_named_opening=True)):
            issue = city_issue
    return (issue, courts[0]) if issue else None


def _native_return_order_date(text: str, case: str) -> tuple[str, int, int] | None:
    """Verify the issue date when a return order labels the full docket only with №."""
    from .appointment_extract import _JUDGE_NAME, _REPRODUCED_ORDER, _direct_act_context

    page_end = _page_window_end(text, 0, min(len(text), 1100))
    title = _OTHER_ACT_TITLE.search(text, 0, min(page_end, 550))
    if (not title or not title['determination'] or _DECISION_TITLE.search(text)
            or _OTHER_ACT_TITLE.search(text, title.end()) or _CAPTION_ATTACHMENT_LINE.search(text, 0, title.start())):
        return None
    caption = _RETURN_ORDER_CAPTION.match(text, title.end(), page_end)
    if not caption or not case.startswith('А') or normalize_document_case_number(caption['case']) != case:
        return None
    masthead = text[:title.start()]
    courts = list(_PDF_COURT_MASTHEAD.finditer(masthead))
    judge = _RETURN_ORDER_JUDGE_PREFIX.match(text, caption.end(), page_end)
    if (len(courts) != 1 or courts[0]['sip'] or not _outside_quotes(text, courts[0].start())
            or any(_REPRODUCED_ORDER.search(masthead, 0, line.end()) for line in re.finditer(r"\n", masthead))
            or not judge or (judge['court'] and judge['court'].casefold().split() != courts[0]['court'].casefold().split())):
        return None
    name = re.compile(rf"[ \t\r\n]+{_JUDGE_NAME}").match(text, judge.end(), page_end)
    if not name:
        return None
    opening = text[name.end():page_end]
    reasoning = re.search(r"\b(?:рассмотрев|рассмотрел[ао]?|ознакомившись|изучив|установил[ао]?)\b", opening, re.I)
    if not reasoning:
        return None
    header_end = name.end() + reasoning.start()
    if (not _direct_act_context(text, header_end) or _COPIED_ACT_INTRO.search(text, 0, header_end)
            or _RETURN_ORDER_JUDGE_PREFIX.search(text, name.end(), header_end)):
        return None
    header = text[:header_end]
    short_case_token = CASE_NUMBER_TOKEN.replace(r"\d{4}", r"\d{2}")
    dates = _date_candidates(header)
    if (len(dates) != 1 or dates[0][1:] != caption.span('date') or dates[0][0][-4:] < case[-4:]
            or _case_candidates(header) != {case} or re.search(rf"\b{short_case_token}\b", header, re.I)):
        return None
    try:
        date(*reversed(tuple(map(int, dates[0][0].split('.')))))
    except ValueError:
        return None
    return dates[0]


def _native_pdf_caption_docket_matches(text: str, case: str, *, allow_missing: bool = False) -> bool:
    cases = {normalize_document_case_number(match[0])
             for match in re.finditer(rf"\b{DOCUMENT_CASE_NUMBER_TOKEN}\b", text, re.I)}
    short_case_token = CASE_NUMBER_TOKEN.replace(r"\d{4}", r"\d{2}")
    short_case = case[:-4] + case[-2:]
    return (cases == {case} or (allow_missing and not cases)) and all(
        normalize_document_case_number(match[0]) == short_case
        for match in re.finditer(rf"\b{short_case_token}\b", text, re.I)
    )


def _native_sip_return_order_caption(
    text: str, case: str, shown_date: str | None,
) -> tuple[tuple[str, int, int], re.Match[str]] | None:
    """Confirm the date on the docket row of a single-judge SIP return order."""
    from .appointment_extract import _COURT_FINDINGS, _JUDGE_NAME, _direct_act_context

    page_end = _page_window_end(text, 0, min(len(text), 1100))
    title = _OTHER_ACT_TITLE.search(text, 0, min(page_end, 550))
    if (not title or not title['determination'] or _DECISION_TITLE.search(text)
            or _OTHER_ACT_TITLE.search(text, title.end())):
        return None
    caption = _SIP_RETURN_ORDER_CAPTION.match(text, title.end(), page_end)
    if not caption or normalize_document_case_number(caption['case']) != case:
        return None
    officer = re.compile(
        rf"[ \t\r\n]*{_SIP_JUDGE_PREFIX}"
        rf"[ \t\r\n]+(?P<name>{_JUDGE_NAME})[ \t]*,[ \t\r\n]*(?:рассмотрев|ознакомившись|изучив)\b", re.I,
    ).match(text, caption.end(), page_end)
    if not officer:
        return None
    findings = _COURT_FINDINGS.search(text, officer.end(), page_end)
    if not findings:
        return None
    header_end = findings.start()
    mastheads = list(_PDF_COURT_MASTHEAD.finditer(text, 0, title.start()))
    if len(mastheads) != 1 or not mastheads[0]['sip']:
        return None
    court = mastheads[0]
    dates = _date_candidates(text[:header_end])
    named_judges = re.compile(
        rf"(?:^|(?<=\f))[ \t]*{_SIP_JUDGE_PREFIX}[ \t\r\n]+(?P<name>{_JUDGE_NAME})", re.I | re.M,
    )
    own_judge = re.sub(r"[ \t]+", "", officer['name']).casefold()
    if (not _PDF_MASTHEAD_PREFIX.fullmatch(text[:court.start()])
            or not _direct_act_context(text, header_end)
            or _PDF_ACT_COURT_LINE.search(text, court.end(), title.start())
            or any(line['composition'] or not line['sip']
                   for line in _PDF_ACT_COURT_LINE.finditer(text, officer.end()))
            or any(re.sub(r"[ \t]+", "", judge['name']).casefold() != own_judge
                   for judge in named_judges.finditer(text, officer.end()))
            or re.compile(r"^[ \t]*приложение[ \t]*\r?$", re.I | re.M).search(text, officer.end(), header_end)
            or _CAPTION_ATTACHMENT_LINE.search(text, 0, header_end)
            or _PDF_REPRODUCED_ACT_NOTICE.search(text, 0, header_end)
            or _COPIED_ACT_INTRO.search(text, 0, header_end)
            or _PDF_LATER_CAPTION_DATE.search(text, officer.end())
            or _PDF_CURRENT_DETERMINATION_DATE.search(text, officer.end())
            or _SIP_RETURN_ORDER_LATER_DOCKET.search(text, officer.end())
            or not _native_pdf_caption_docket_matches(text, case)
            or len(dates) != 1 or dates[0][1:] != caption.span('date')
            or dates[0][0] != shown_date or dates[0][0][-4:] < case[-4:]
            or _MIXED_NUMERIC_DATE.fullmatch(caption['date'])):
        return None
    try:
        date(*reversed(tuple(map(int, dates[0][0].split('.')))))
    except ValueError:
        return None
    return dates[0], court


def _native_personal_decision_hearing(text: str, start: int, end: int) -> bool:
    petition = re.compile(
        r"(?i:[ \t\r\n]+(?:в[ \t\r\n]+(?:открытом[ \t\r\n]+)?судебном[ \t\r\n]+заседании[ \t\r\n]+)?"
        r"(?:дело[ \t\r\n]+по[ \t\r\n]+заявлению|обоснованность[ \t\r\n]+заявления|заявление)"
        r"[ \t\r\n]+(?:граждан(?:ина|ки)[ \t\r\n]+)?)"
        rf"{WORD}[ \t\r\n]+{WORD}[ \t\r\n]+{WORD}[ \t\r\n]*\((?P<bio>[^()\f«»\"“”]{{1,500}})\)",
    ).match(text, start, end)
    if not petition:
        return False
    address = re.compile(
        r"[ \t\r\n]*,[ \t\r\n]*зарегистрированн(?:ый|ая|ого|ой)[ \t\r\n]+по[ \t\r\n]+адресу"
        r"(?:[ \t\r\n]*\([^()\f]{1,60}\))?[ \t\r\n]*:[^;\f«»\"“”]{1,220}?"
        r"(?=[ \t\r\n]+о[ \t\r\n]+признании\b)", re.I,
    ).match(text, petition.end(), end)
    request_start = address.end() if address else petition.end()
    request = _PETITION_SELF_REQUEST.match(text, request_start, end)
    if not request or (address and ROLE_BOUNDARY.search(address[0])):
        return False
    bio_start, bio_end = petition.span('bio')
    biography = petition['bio']
    if (_personal_section_end(text, bio_start, bio_end, after_name=True) != bio_end
            or _FOREIGN_BIOGRAPHY_PERSON.search(biography)
            or _PDF_FOREIGN_PETITION_DATA.search(biography)
            or any(_PATRONYMIC_SHAPE.fullmatch(name[3]) for name in NAME_TRIPLE.finditer(biography))):
        return False
    attributes = detect_person_attributes(text, bio_start, bio_end)
    inn, snils = attributes.inn_location, attributes.snils_location
    if not (inn and snils
            and (inn_label := _PETITION_INN_LABEL.search(text, bio_start, inn[0]))
            and (snils_label := _PETITION_SNILS_LABEL.search(text, bio_start, snils[0]))):
        return False
    (first, first_label), (second, second_label) = sorted(((inn, inn_label.start()), (snils, snils_label.start())))
    # The caption prints both identifiers together, either first or after the birthplace.
    preface = text[bio_start:first_label].strip()
    if preface and not re.fullmatch(
        rf"{_CAPTION_DATE}[ \t\r\n]+года[ \t\r\n]+рождения[ \t\r\n]*,"
        r"[ \t\r\n]*место[ \t\r\n]+рождения[ \t\r\n]*:?[ \t\r\n]+[а-яё., \t\r\n–—-]{2,130}",
        preface, re.I,
    ):
        return False
    if text[first[1]:second_label].strip(" \t\r\n,;"):
        return False
    tail = text[second[1]:bio_end].lstrip(" \t\r\n,;.")
    return not tail or bool(re.match(
        r"(?:дата[ \t\r\n]+рождения|адрес(?:[ \t\r\n]+регистрации)?)[ \t\r\n]*:", tail, re.I,
    ))


def _native_regional_issuer(
    text: str, case: str, act: str, shown_court: str | None, *, wrapped_composition: bool = False,
    require_named_opening: bool = False, personal_case_subtitle: bool = False,
) -> re.Match[str] | None:
    from .appointment_extract import _CASE_LINE, _COURT_FINDINGS, _JUDGE_NAME, _REPRODUCED_ORDER, _direct_act_context

    if not case.startswith('А'):
        return None
    first_page = text.split("\f", 1)[0]
    title = (_DECISION_TITLE if act == "решение" else _OTHER_ACT_TITLE).search(first_page, 0, 550)
    if not title or (act == "определение" and not title['determination']):
        return None
    mastheads = list(_PDF_COURT_MASTHEAD.finditer(first_page, 0, title.start()))
    pattern = _PDF_WRAPPED_DECISION_COMPOSITION if wrapped_composition else _PDF_DECISION_COMPOSITION
    composition = pattern.search(first_page, title.end(), title.end() + 550)
    if not composition and require_named_opening and not wrapped_composition:
        composition = _PDF_SINGLE_JUDGE_COMPOSITION.search(first_page, title.end(), title.end() + 550)
    if len(mastheads) != 1 or not composition:
        return None
    court = mastheads[0]
    issuer = " ".join(court['court'].split())
    issuer_key = issuer.casefold().split()
    if (court['sip'] or issuer != shown_court or issuer_key != composition['court'].casefold().split()
            or not _PDF_MASTHEAD_PREFIX.fullmatch(first_page[:court.start()])):
        return None
    judge = re.match(rf"[ \t\r\n:]*(?:председательствующего[ \t\r\n–—:-]+)?судьи[ \t\r\n–—:-]+{_JUDGE_NAME}",
                     first_page[composition.end():composition.end() + 160], re.I)
    dockets = list(_CASE_LINE.finditer(first_page, title.end(), composition.start()))
    findings_pattern = (re.compile(rf"^[ \t]*(?:суд[ \t]+)?{_PDF_FINDINGS_OPENING}", re.I | re.M)
                        if require_named_opening else _COURT_FINDINGS)
    findings = findings_pattern.search(first_page, composition.end())
    opening_end = findings.start() if findings and _outside_quotes(first_page, findings.start()) else len(first_page)
    if (not judge or len(dockets) != 1 or normalize_document_case_number(dockets[0]['value']) != case
            or not _direct_act_context(first_page, composition.end() + judge.end())
            or any(_REPRODUCED_ORDER.search(line) for line in first_page.splitlines())
            or _PDF_REPRODUCED_ACT_NOTICE.search(first_page)
            or not _native_pdf_caption_docket_matches(first_page, case)
            or _CAPTION_ATTACHMENT_LINE.search(first_page)
            or re.search(r"^[ \t]*приложение[ \t]*\r?$", first_page, re.I | re.M)
            or _COPIED_ACT_INTRO.search(first_page, 0, opening_end)
            or _DECISION_DATE_REFERENCE.search(first_page, composition.end(), opening_end)
            or _PDF_LATER_CAPTION_DATE.search(first_page, composition.end())
            or _SIP_COMPOSITION.search(first_page, title.end())
            or _PDF_ACT_COURT_LINE.search(first_page, title.end(), composition.start())):
        return None
    wrapped_filing = False
    for line in _PDF_ACT_COURT_LINE.finditer(first_page, composition.end()):
        name = (line['court'] or '').casefold().split()
        if line['composition']:
            return None
        if name == issuer_key:
            continue
        # A filing sentence can wrap between "обратился в" and the name of
        # the same court. Poppler prints the continuation as a court line.
        if (line.start() < opening_end
                or name[:len(issuer_key) + 4] != issuer_key + ['с', 'заявлением', 'о', 'признании']
                or not re.search(r"\bобратил(?:ся|ась|ись)[ \t]+в[ \t]*\r?\n[ \t\r\n]*\Z",
                                 first_page[max(opening_end, line.start() - 160):line.start()], re.I)
                or not _outside_quotes(first_page, line.start())):
            return None
        wrapped_filing = True
    qualifier = None
    exact_caption = wrapped_composition or require_named_opening
    if exact_caption:
        docket_line = _PDF_DOCKET_LINE.search(first_page, title.end(), composition.start())
        officer = _HEARING_MINUTES_OFFICER
        if require_named_opening:
            officer = rf"(?:{officer}|{_HEARING_MINUTES_PREAMBLE}секретар[её]м)"
        reasoning = re.compile(
            rf"[ \t\r\n]*[,;]?[ \t\r\n]*(?:{officer}[ \t\r\n]+{_JUDGE_NAME}"
            r"[ \t\r\n]*[,;]?[ \t\r\n]*)?рассмотрев\b", re.I,
        )
        if (not docket_line
                or opening_end == len(first_page) or not _direct_act_context(first_page, opening_end)
                or not (hearing := reasoning.match(first_page, composition.end() + judge.end(), opening_end))
                or (personal_case_subtitle and not _native_personal_decision_hearing(first_page, hearing.end(), opening_end))
                or _PDF_WRAPPED_DECISION_COMPOSITION.search(text, composition.end())
                or (require_named_opening and _PDF_LATER_SINGLE_JUDGE_COMPOSITION.search(text, composition.end()))
                or any(line['composition'] or not line['court']
                       or (require_named_opening and line['court'].casefold().split() != issuer_key
                           and _PDF_MASTHEAD_PREFIX.fullmatch(text[text.rfind('\f', 0, line.start()) + 1:line.start()]))
                       for line in _PDF_ACT_COURT_LINE.finditer(text, len(first_page)))
                or any(caption['court'].casefold().split() != issuer_key
                       for caption in _PDF_COURT_AND_DOCKET.finditer(text, len(first_page)))):
            return None
        qualifier = docket_line['suffix']
    if wrapped_filing or exact_caption:
        body = text[composition.end():]
        same_case = {case, case[:-4] + case[-2:]}
        if (_PDF_LATER_CAPTION_DATE.search(body)
                or _PDF_EXPLICIT_CURRENT_DECISION_DATE.search(body) or _PDF_CURRENT_DETERMINATION_DATE.search(body)
                or (require_named_opening and (_PDF_LOCALITY_DATE.search(body)
                                               or _CAPTION_SEPARATE_DISPOSITION.search(body)))
                or any(row['date'] or (exact_caption and (
                    normalize_document_case_number(row['case']) not in same_case
                    or (row['suffix'] and row['suffix'] != qualifier)
                    or (require_named_opening and _PDF_DATE_BELOW_DOCKET.match(body, row.end()))
                )) for row in _PDF_DOCKET_LINE.finditer(body))):
            return None
    return court


def _native_sip_caption_context(
    text: str, case: str, title: re.Match[str], body: re.Match[str], reasoning: int,
) -> bool:
    from .appointment_extract import _JUDGE_NAME, _REPRODUCED_ORDER, _direct_act_context

    # Poppler can start a physical line inside a participant's sentence. The
    # court's reasoning follows the last named judge or hearing secretary.
    last_officer = re.search(
        rf"^[ \t]*(?::[ \t]*)?(?:(?:председательствующего[ \t–—-]+)?(?:судьи|судей)|{_HEARING_MINUTES_OFFICER})"
        rf"[ \t\r\n–—-]+{_JUDGE_NAME}(?:[ \t]*[,;][ \t\r\n]*{_JUDGE_NAME})*"
        r"[ \t\r\n]*[,;–—-]?[ \t\r\n]*(?:суд[ \t]+)?\Z",
        text[body.end():reasoning], re.I | re.M,
    )
    return (last_officer is not None and _direct_act_context(text, reasoning)
            and _native_pdf_caption_docket_matches(text[:reasoning], case)
            and not _CAPTION_ATTACHMENT_LINE.search(text, 0, reasoning)
            and not _COPIED_ACT_INTRO.search(text, 0, reasoning)
            and not any(_REPRODUCED_ORDER.search(text, 0, line.end())
                        for line in re.finditer(r"\n", text[:reasoning]))
            and not _PDF_ACT_COURT_LINE.search(text, title.end(), body.start())
            and not _PDF_ACT_COURT_LINE.search(text, body.end(), reasoning)
            and not _SIP_COMPOSITION.search(text, body.end(), reasoning))


def _judge_name_key(name: str) -> tuple[str, ...]:
    parts = tuple(re.findall(r"[а-яё-]+", name.casefold().replace("ё", "е")))
    return (parts[-1], *parts[:2]) if len(parts) == 3 and all(len(part) == 1 for part in parts[:2]) else parts


def _native_sip_court_caption(text: str, case: str, *, named_panel: bool = False) -> re.Match[str] | None:
    from .appointment_extract import _CASE_LINE, _COURT_FINDINGS, _JUDGE_NAME, _direct_act_context

    first_page = text.split("\f", 1)[0]
    title = _OTHER_ACT_TITLE.search(first_page, 0, 550)
    if (not title or not title['determination'] or _OTHER_ACT_TITLE.search(first_page, title.end())
            or _DECISION_TITLE.search(first_page)):
        return None
    body = _SIP_COMPOSITION.search(first_page, title.end(), min(len(first_page), title.end() + 550))
    if not body:
        return None
    if named_panel:
        inline = re.compile(
            rf"^[ \t]*{_HEARING_MINUTES_OFFICER}[ \t\r\n]+(?P<clerk>{_JUDGE_NAME})"
            r"[ \t]+(?P<verb>рассмотрев|рассмотрел[ао]?)\b", re.I | re.M,
        )
        panel = re.compile(
            rf"[ \t\r\n:]*председательствующего[ \t–—-]+судьи[ \t\r\n]+(?P<chair>{_JUDGE_NAME})[ \t]*,"
            rf"[ \t\r\n]+судей[ \t–—-]+(?P<first>{_JUDGE_NAME})[ \t]*,[ \t\r\n]+"
            rf"(?P<second>{_JUDGE_NAME})[ \t\r\n,;]*", re.I,
        )
        hearing = inline.search(first_page, body.end(), 1100)
        if (not hearing or not (composition := panel.fullmatch(first_page, body.end(), hearing.start()))
                or not (findings := _COURT_FINDINGS.search(first_page, hearing.end()))
                or not _direct_act_context(first_page, findings.start())):
            return None
        judges = {_judge_name_key(composition[role]) for role in ("chair", "first", "second")}
        named_judges = re.compile(
            rf"(?:^|(?<=\f))[ \t]*{_SIP_JUDGE_PREFIX}[ \t\r\n]+(?P<name>{_JUDGE_NAME})", re.I | re.M,
        )
        if (len(judges) != 3 or _judge_name_key(hearing['clerk']) in judges
                or _OTHER_ACT_TITLE.search(text, title.end()) or _DECISION_TITLE.search(text, title.end())
                or _SIP_COMPOSITION.search(text, body.end())
                or _PDF_WRAPPED_DECISION_COMPOSITION.search(text, body.end())
                or any(line['composition'] or not line['sip']
                       for line in _PDF_ACT_COURT_LINE.finditer(text, hearing.end()))
                or any(_judge_name_key(line['name']) not in judges
                       for line in named_judges.finditer(text, hearing.end()))
                or any(not row['sip'] for row in _PDF_COURT_AND_DOCKET.finditer(text, hearing.end()))):
            return None
    else:
        hearing = _SIP_REASONING.search(first_page, body.end(), 1100)
    if not hearing or not _native_sip_caption_context(first_page, case, title, body, hearing.start('verb')):
        return None
    header = first_page[:body.start()]
    courts = list(_PDF_COURT_MASTHEAD.finditer(header))
    if len(courts) != 1 or not courts[0]['sip'] or courts[0].start() >= title.start():
        return None
    dockets = list(_CASE_LINE.finditer(header, title.end()))
    if (len(dockets) != 1 or normalize_document_case_number(dockets[0]['value']) != case
            or not all(_outside_quotes(header, position) for position in (
                courts[0].start(), title.start(), dockets[0].start(), len(header),
            )) or not _party_context_current(header, title.start())):
        return None
    return courts[0]


def _native_sip_termination_caption(
    text: str, case: str, shown_date: str | None,
) -> tuple[tuple[str, int, int], re.Match[str]] | None:
    """Confirm the separate dated docket of a panel order accepting withdrawal."""
    page_end = _page_window_end(text, 0, min(len(text), 1100))
    title = _OTHER_ACT_TITLE.search(text, 0, min(page_end, 550))
    if not title or not title['determination']:
        return None
    caption = _SIP_TERMINATION_CAPTION.match(text, title.end(), page_end)
    if (not caption or normalize_document_case_number(caption['case']) != case
            or not (court := _native_sip_court_caption(text, case, named_panel=True))
            or not _PDF_MASTHEAD_PREFIX.fullmatch(text[:court.start()])
            or _PDF_REPRODUCED_ACT_NOTICE.search(text, 0, caption.end())
            or not _native_pdf_caption_docket_matches(text, case)
            or _PDF_LATER_CAPTION_DATE.search(text, caption.end())
            or _PDF_CURRENT_DETERMINATION_DATE.search(text, caption.end())
            or any(row['date'] for row in _PDF_DOCKET_LINE.finditer(text, caption.end()))):
        return None
    dates = _date_candidates(text[:caption.end()])
    if (len(dates) != 1 or dates[0][1:] != caption.span('date') or dates[0][0] != shown_date
            or dates[0][0][-4:] < case[-4:] or _MIXED_NUMERIC_DATE.fullmatch(caption['date'])):
        return None
    try:
        date(*reversed(tuple(map(int, dates[0][0].split('.')))))
    except ValueError:
        return None
    return dates[0], court


def _native_first_page_without_prior_proceedings(
    first_page: str, title: re.Match[str], case: str, issue_value: str | None,
) -> str | None:
    composition = _PDF_DECISION_COMPOSITION.search(first_page, title.end(), title.end() + 550)
    if not issue_value or not composition:
        return None
    hearing = re.search(r"\b(?:рассмотрев|рассмотрел[ао]?)\b", first_page[composition.end():1100], re.I)
    if not hearing:
        return None
    hearing_end = composition.end() + hearing.end()
    findings = _PDF_PRIOR_PROCEEDINGS_SECTION.search(first_page, hearing_end)
    if (not findings or not _outside_quotes(first_page, findings.start())
            or _PDF_EXPLICIT_CURRENT_DECISION_DATE.search(first_page, hearing_end)):
        return None
    reference = _PDF_PRIOR_PROCEEDINGS_DOCKET.search(first_page, findings.end())
    if (not reference or not _outside_quotes(first_page, reference.start())
            or normalize_document_case_number(reference['case']) == case):
        return None
    before_reference = first_page[findings.end():reference.start()].strip()
    if before_reference and not before_reference.endswith("."):
        return None
    printed = reference['issued']
    dates = _date_candidates(printed)
    if not dates or _MIXED_NUMERIC_DATE.fullmatch(printed):
        return None
    try:
        issued = date(*reversed(tuple(map(int, issue_value.split('.')))))
        earlier = date(*reversed(tuple(map(int, dates[0][0].split('.')))))
    except ValueError:
        return None
    if earlier >= issued:
        return None
    # Keep offsets intact and remove only the historical docket from the
    # issuer check. Evidence always comes from the original page.
    start, end = reference.span('case')
    return first_page[:start] + " " * (end - start) + first_page[end:]


def _native_decision_docket_with_later_references(
    text: str, case: str, shown_court: str | None, issue_value: str | None,
) -> re.Match[str] | None:
    from .appointment_extract import _CASE_LINE

    first_page, *later_pages = text.split("\f")
    title = _DECISION_TITLE.search(first_page, 0, 550)
    if not title:
        return None
    labelled = list(_CASE_LINE.finditer(first_page, title.end(), min(title.end() + 250, len(first_page))))
    if len(labelled) != 1 or normalize_document_case_number(labelled[0]['value']) != case:
        return None
    if not _native_pdf_caption_docket_matches(first_page, case):
        check_text = _native_first_page_without_prior_proceedings(first_page, title, case, issue_value)
        if not check_text or not _native_regional_issuer(check_text, case, "решение", shown_court):
            return None
    for page in later_pages:
        caption = page[:550]
        attachment = _CAPTION_ATTACHMENT_LINE.search(caption)
        if not (attachment or _PDF_COURT_MASTHEAD.search(caption)):
            continue
        if any(normalize_document_case_number(match['number']) != case
               for pattern in (_DECISION_CASE_LINE, _PDF_NUMERIC_DECISION_CASE_LINE)
               for match in pattern.finditer(caption)):
            return None
        if attachment and any(normalize_document_case_number(match['value']) != case[:-4] + case[-2:]
                              for match in _KAD_ABBREVIATED_CASE_LABEL.finditer(caption)):
            return None
    return labelled[0]


def _native_judicial_order_caption(text: str, case: str) -> tuple[re.Match[str], str, str, re.Match[str]] | None:
    from .appointment_extract import _CASE_LINE

    title_limit = _page_window_end(text, 0, 550)
    title = _JUDICIAL_ORDER_TITLE.search(text, 0, title_limit)
    if not title or (title.end() == title_limit and not text.startswith(("\n", "\r\n", "\f"), title_limit)):
        return None
    first_page = text.split("\f", 1)[0]
    if _JUDICIAL_ORDER_TITLE.search(first_page, title.end()) or _DOC_TYPE_CAPTION.search(first_page):
        return None
    courts = list(_PDF_COURT_MASTHEAD.finditer(first_page, 0, title.start()))
    body = _PDF_DECISION_COMPOSITION.search(first_page, title.end(), min(len(first_page), title.end() + 550))
    if not body or len(courts) != 1:
        return None
    court = body['court'].casefold().split()
    if court != courts[0]['court'].casefold().split():
        return None
    header = first_page[:body.start()]
    dockets = list(_CASE_LINE.finditer(header, title.end()))
    order = _JUDICIAL_ORDER_RESULT.search(first_page, body.end())
    if not order:
        return None
    opening = first_page[:order.start()]
    if (len(dockets) != 1 or not _native_pdf_caption_docket_matches(opening, case)
            or bool(body['sip']) != case.startswith('СИП-')
            or not all(_outside_quotes(header, position) for position in (
                courts[0].start(), title.start(), dockets[0].start(), len(header),
            ))
            or not _party_context_current(header, title.start())
            or any(pattern.search(opening) for pattern in (
                _CAPTION_ATTACHMENT_LINE, _CAPTION_REPORT, _COPIED_ACT_INTRO, _JUDICIAL_ORDER_COPY,
            )) or not _outside_quotes(first_page, order.start())
            or not _party_context_current(first_page, order.start())
            or any(line['composition'] or (line['court'] or '').casefold().split() != court
                   for line in _PDF_ACT_COURT_LINE.finditer(opening, body.end()))):
        return None
    return title, header, opening, courts[0]


def _native_decision_disposition_title(text: str, case: str) -> re.Match[str] | None:
    first_page = text.split("\f", 1)[0]
    title = _DECISION_DISPOSITION_TITLE.search(first_page, 0, 550)
    if not title or not case.startswith("А") or _DECISION_DISPOSITION_TITLE.search(first_page, title.end()):
        return None
    rulings = list(_DECISION_DISPOSITION_RULING.finditer(first_page, title.end()))
    mastheads = list(_PDF_COURT_MASTHEAD.finditer(first_page, 0, title.start()))
    if len(rulings) != 1 or len(mastheads) != 1 or mastheads[0]["sip"]:
        return None
    court = mastheads[0]
    ruling = rulings[0]
    issuer = court["court"].casefold().split()
    after_ruling = first_page[ruling.end():]
    body = after_ruling.lstrip()
    statement = re.split(r"\r?\n[ \t]*\r?\n", body, maxsplit=1)[0]
    result = _DECISION_DISPOSITION_RESULT.match(statement)
    if not result:
        return None
    verb = ruling.end() + len(after_ruling) - len(body) + result.start("claim_verb" if result["claim"] else "verb")
    if (not _PDF_MASTHEAD_PREFIX.fullmatch(first_page[:court.start()])
            or not re.search(r"^[ \t]*именем[ \t]+российской[ \t]+федерации[ \t]*\r?$",
                             first_page[court.end():title.start()], re.I | re.M)
            or not _outside_quotes(first_page, title.start())
            or not _outside_quotes(first_page, ruling.start())
            or not _party_context_current(first_page, verb)
            or not _outside_quotes(first_page, verb)
            or re.search(r"[!?]|\.(?=\s+[А-ЯЁA-Z])|(?i:\b(?:ранее|постановил[ао]?|решил[ао]?|определил[ао]?)\b)",
                         result["claim"] or "")
            or _DECISION_TITLE.search(text)
            or any(pattern.search(first_page) for pattern in (
                _OTHER_ACT_TITLE, _JUDICIAL_ORDER_TITLE, _CAPTION_ATTACHMENT_LINE,
                _PDF_REPRODUCED_ACT_NOTICE,
            ))
            or _DECISION_DISPOSITION_COPY.search(first_page, 0, ruling.start())
            or _COPIED_ACT_INTRO.search(first_page, 0, ruling.start())
            or _CAPTION_REPORT.search(first_page, 0, ruling.start())
            or any((line["court"] or "").casefold().split() != issuer
                   for line in _PDF_ACT_COURT_LINE.finditer(first_page, title.end(), ruling.start()))
            or not _native_pdf_caption_docket_matches(first_page, case)):
        return None
    dockets = list(_DECISION_CASE_LINE.finditer(first_page, title.end(), ruling.start()))
    return title if len(dockets) == 1 and normalize_document_case_number(dockets[0]["number"]) == case else None


def _retain_pdf_caption_metadata(card, variants: list[str], budget, expected_kad_case: str | None) -> set[str]:
    """Keep caption evidence supported by the first PDF text-layer page."""
    if len(variants) != 1 or 1 not in budget.text_layer_pages or 1 in budget.ocr_pages:
        return set()
    text = variants[0]
    if "\f" not in text:
        return set()
    layout_fields = set()
    date_field = card.doc_date
    # The person parser can retain the original layout for a decision's explicit full-text date.
    if (isinstance(card, DebtorCard) and card.doc_type.value == "решение"
            and _decision_full_text_date(text) == (date_field.value, date_field.source_start, date_field.source_end)):
        layout_fields.add("doc_date")
    current_case = card.case_number.value
    docket = court = None
    if current_case:
        if expected_kad_case and current_case != expected_kad_case:
            return layout_fields
        if (card.doc_type.value in {None, "заявление"} and not card.case_number.warning and not budget.ocr_pages
                and (disposition := _native_decision_disposition_title(text, current_case))):
            card.doc_type = Field("резолютивная часть решения", 1.0, "act_caption_type")
            _set_field_location(card.doc_type, text, 0, *disposition.span("title"))
            return layout_fields | {"doc_type"}
        if (current_case.startswith('СИП-') and not card.case_number.warning
                and ' '.join((card.court.value or '').casefold().split()) != 'суд по интеллектуальным правам'
                and (sip_court := _native_sip_court_caption(text, current_case))):
            card.court = _caption_court_field(text, sip_court)
            layout_fields.add("court")
        if not card.case_number.warning and (order := _native_judicial_order_caption(text, current_case)):
            from .appointment_extract import _appointment_caption_dates

            title, header, opening, order_court = order
            card.doc_type = Field("судебный приказ", 1.0, "act_caption_type")
            _set_field_location(card.doc_type, text, 0, *title.span("title"))
            layout_fields.add("doc_type")
            # The masthead may follow a numeric print reference. Other
            # introductory text can belong to a document reproducing the order.
            if _PDF_MASTHEAD_PREFIX.fullmatch(text[:order_court.start()]):
                card.court = _caption_court_field(text, order_court)
                layout_fields.add("court")
            dates = [item for item in _date_candidates(header) if item[1] >= title.end()]
            if (len(dates) == 1 and dates == list(_appointment_caption_dates(header, title))
                    and dates[0][0] == date_field.value and dates[0][0][-4:] >= current_case[-4:]
                    and _outside_quotes(header, dates[0][1])
                    and not _JUDICIAL_ORDER_LATER_ISSUE_DATE.search(opening, len(header))):
                value, start, end = dates[0]
                card.doc_date = Field(value, 1.0, ACT_CAPTION_DATE_SOURCE)
                _set_field_location(card.doc_date, text, 0, start, end)
                layout_fields.add("doc_date")
            return layout_fields
        if card.case_number.warning:
            if (current_case == expected_kad_case and card.doc_type.value == "решение" and not budget.ocr_pages):
                docket = _native_decision_docket_with_later_references(
                    text, current_case, card.court.value, date_field.value,
                )
            if docket is None:
                return layout_fields
        elif date_field.source == ACT_CAPTION_DATE_SOURCE:
            return layout_fields
        if card.doc_type.value == "определение":
            if current_case.startswith('СИП-') and not budget.ocr_pages:
                caption = (_native_sip_return_order_caption(text, current_case, date_field.value)
                           or _native_sip_termination_caption(text, current_case, date_field.value))
                printed_date, court = caption if caption else (None, None)
            else:
                printed_date = _native_return_order_date(text, current_case)
        elif card.doc_type.value == "решение":
            # A later foreign docket needs the matching court composition and
            # paired dates, beyond the proof used for ordinary standalone dates.
            printed_date = None if docket else _printed_issue_caption(text, current_case, standalone_decision_date=True)
            shown_kad_date = date_field.value if current_case == expected_kad_case and not docket else None
            if not printed_date and (caption := _native_paired_decision_caption(
                    text, current_case, native_text_only=not budget.ocr_pages, shown_kad_date=shown_kad_date)):
                printed_date, court = caption
            if not printed_date and docket is None and not budget.ocr_pages and current_case == expected_kad_case:
                candidate = _printed_issue_caption(text, current_case, standalone_decision_date=True,
                                                   require_docket_suffix=True)
                wrapped = candidate is not None
                if not wrapped:
                    candidate = _printed_issue_caption(text, current_case, standalone_decision_date=True,
                                                       full_city_name=True)
                personal_subtitle = candidate is None
                if personal_subtitle:
                    candidate = _printed_issue_caption(text, current_case, standalone_decision_date=True,
                                                       personal_case_subtitle=True)
                if (candidate and candidate[0] == date_field.value
                        and (issuer := _native_regional_issuer(text, current_case, "решение", card.court.value,
                                                              wrapped_composition=wrapped, require_named_opening=not wrapped,
                                                              personal_case_subtitle=personal_subtitle))):
                    printed_date, court = candidate, issuer
        else:
            return layout_fields
        if not printed_date and docket is None and not budget.ocr_pages and date_field.warning:
            printed = _printed_issue_caption(text, current_case,
                                             standalone_decision_date=card.doc_type.value == "решение",
                                             short_announcement=True)
            wrapped_disposition = (printed is None and card.doc_type.value == "решение"
                                   and current_case == expected_kad_case)
            if wrapped_disposition:
                printed = _printed_issue_caption(text, current_case, standalone_decision_date=True,
                                                 separate_disposition=True)
            if printed and printed[0] == date_field.value:
                court = _native_regional_issuer(text, current_case, card.doc_type.value, card.court.value,
                                               wrapped_composition=wrapped_disposition)
                if court:
                    printed_date = printed
    else:
        if not expected_kad_case or not re.fullmatch(r"А\d{1,2}-\d{1,7}/\d{4}", expected_kad_case):
            return layout_fields
        printed_date = _printed_issue_caption(text, expected_kad_case, abbreviated_case=True)
    if not printed_date or (docket and printed_date[0] != date_field.value):
        return layout_fields
    if court:
        card.court = _caption_court_field(text, court)
        layout_fields.add("court")
    if docket:
        card.case_number = Field(current_case, 1.0, "kad_verified_case_caption")
        _set_field_location(card.case_number, text, 0, *docket.span("value"))
        layout_fields.add("case_number")
    elif not current_case:
        # The caption validator accepted exactly one bounded labelled occurrence.
        case = _KAD_ABBREVIATED_CASE_LABEL.search(text, 0, 1100)
        card.case_number = Field(expected_kad_case, 1.0, "kad_abbreviated_case_caption")
        _set_field_location(card.case_number, text, 0, *case.span("value"))
        layout_fields.add("case_number")
    value, start, end = printed_date
    card.doc_date = Field(value, 1.0, ACT_CAPTION_DATE_SOURCE)
    _set_field_location(card.doc_date, text, 0, start, end)
    layout_fields.add("doc_date")
    return layout_fields


def _metadata_warnings(card: DebtorCard, variants: list[str], *, date_variants: list[str] | None = None) -> None:
    """Flag reference collisions and dates without an act heading for review."""
    cases = [_case_candidates(text) for text in variants]
    if card.case_number.value and (
        any(len(values) != 1 for values in cases)
        or any(values != {card.case_number.value} for values in cases)
    ):
        card.case_number.warning = "Номер дела расходится между страницами или вариантами OCR"

    date_variants = date_variants if date_variants is not None else variants
    dates = [_date_candidates(text) for text in date_variants]
    chosen = card.doc_date.value
    if not chosen:
        return
    try:
        day, month, year = (int(part) for part in chosen.split("."))
        date(year, month, day)
    except ValueError:
        card.doc_date.warning = "Недопустимая дата документа"
        return
    printed_dates = []
    for text, candidates in zip(date_variants, dates):
        if card.case_number.value:
            printed = _printed_issue_caption(text, card.case_number.value)
            if printed and printed[0] == chosen:
                printed_dates.append(printed)
                continue
        full_text = _decision_full_text_date(text)
        if full_text and full_text[0] == chosen:
            continue
        heading = re.search(r"\b(?:ОПРЕДЕЛЕНИЕ|РЕШЕНИЕ|ПОСТАНОВЛЕНИЕ)\b", text[:600], re.I)
        date_offset = candidates[0][1] if len(candidates) == 1 else -1
        preceding = text[max(0, date_offset - 80) : date_offset] if date_offset >= 0 else ""
        referenced_act = bool(re.search(
            r"\b(?:ранее|предыдущ\w*|обжалуем\w*)\b.{0,40}"
            r"\b(?:решение|определение|постановление|судебн\w*\s+акт)\b",
            preceding,
            re.I | re.S,
        ))
        role_before_date = bool(
            heading is not None
            and date_offset >= 0
            and ROLE_BOUNDARY.search(text[heading.end() : date_offset])
        )
        if (
            len(candidates) != 1
            or candidates[0][0] != chosen
            or heading is None
            or abs(candidates[0][1] - heading.start()) > 250
            or role_before_date
            or (text.startswith("«", date_offset) and "\f" in text[:date_offset])
            or not _outside_quotes(text, heading.start())
            or not _outside_quotes(text, date_offset)
            or not _party_context_current(text, date_offset)
            or referenced_act
            or re.search(r"дата\s+рождения|заседани\w*\s+назначено", preceding, re.I)
        ):
            card.doc_date.warning = "Дата судебного акта неоднозначна; проверьте заголовок"
            return
    field = card.doc_date
    # Bind the actual selected span to the same current caption in every reading.
    if (card.case_number.value and not card.case_number.warning
            and len(printed_dates) == len(date_variants)
            and type(field.source_variant) is int and field.source_page == 1
            and printed_dates[field.source_variant] == (chosen, field.source_start, field.source_end)):
        field.source = ACT_CAPTION_DATE_SOURCE


def valid_person_inn(value: str) -> bool:
    return len(value) == 12 and validators.valid_inn(value)


# Слова, которые OCR приклеивает к адресу из следующей фразы документа.
# Корни обрезаны, потому что Tesseract искажает окончания: «призиации», «банкротом».
ADDRESS_TAIL = re.compile(
    r"\s*(?:[оОа0]?\s*призна|[оОа0]?\s*призиа|несостоятел|несостоятсл|банкрот|баикрот"
    r"|УСТАНОВИЛ|заявление\s+подано)",
    re.I,
)


def _tidy_address(raw: str) -> str:
    addr = re.sub(r"\s+", " ", raw).strip(" ,.;:)(")
    addr = ADDRESS_TAIL.split(addr)[0]
    return addr.strip(" ,.;:)(")


def _court_caption(match: re.Match[str]) -> tuple[str, int, int]:
    name = match.group(0)
    # Court captions may include a city, republic, or multiword federal
    # district. Stop before case/date/judge details when they share the line.
    name = re.split(
        r"\s+(?=(?:дело\b|по\s+делу\b|№|в\s+составе\b|судь[яе]\b|"
        r"ОПРЕДЕЛЕНИЕ\b|РЕШЕНИЕ\b|ПОСТАНОВЛЕНИЕ\b|"
        rf"\d{{1,2}}\s+(?:{MONTHS_RE})\s+\d{{4}}\b|"
        r"\d{2}[.\-/]\d{2}[.\-/]\d{4}\b))",
        name,
        maxsplit=1,
        flags=re.I,
    )[0]
    trimmed = name.strip(" :—-.")
    leading = len(name) - len(name.lstrip(" :—- ."))
    start = match.start() + leading
    end = start + len(trimmed)
    return re.sub(r"\s+", " ", trimmed), start, end


def _court_candidates(text: str) -> tuple[tuple[str, int, int], ...]:
    candidates: dict[str, tuple[str, int, int]] = {}
    for match in re.finditer(r"\bАрбитражный[ \t\r\n]+суд[ \t\r\n]+([^\r\n\f,;]{1,180})", text, re.I):
        caption = _court_caption(match)
        if caption[0] and caption[0].casefold() != 'арбитражный суд':
            candidates.setdefault(caption[0], caption)
    return tuple(candidates.values())


def find_court(text: str) -> Optional[str]:
    candidates = _court_candidates(text)
    return candidates[0][0] if candidates else None


def _court_field(variants: list[str]) -> Field:
    """Select the same literal court and use its occurrences for source and consistency."""
    candidates = [_court_candidates(text) for text in variants]
    field = _vote([items[0][0] if items else "" for items in candidates], lambda name: name)
    if not field.value:
        return field
    expected = {field.value.casefold()}
    field.warning = (
        None if all({name.casefold() for name, _, _ in items} == expected for items in candidates)
        else "Название суда расходится между страницами или вариантами OCR"
    )
    for variant_index, items in enumerate(candidates):
        location = next(
            (candidate for candidate in items if candidate[0] == field.value),
            None,
        )
        if location is not None:
            _name, start, end = location
            _set_field_location(field, variants[variant_index], variant_index, start, end)
            break
    return field


def _attach_field_source(
    field: Field,
    variants: list[str],
    locator: Callable[[str, str], tuple[int, int] | None],
) -> None:
    if not field.value:
        return
    for variant_index, text in enumerate(variants):
        location = locator(text, field.value)
        if location is None:
            continue
        start, end = location
        _set_field_location(field, text, variant_index, start, end)
        return


def _set_field_location(field: Field, text: str, variant_index: int, start: int, end: int) -> None:
    field.source_variant = variant_index
    field.source_page = _source_page_at(text, start)
    field.source_start = start
    field.source_end = end
    field.source_excerpt = text[max(0, start - 50):min(len(text), end + 50)]


def _caption_court_field(text: str, court: re.Match[str]) -> Field:
    field = Field(" ".join(court['court'].split()), 1.0, "act_caption_court")
    _set_field_location(field, text, 0, *court.span('court'))
    return field


def _source_page_at(text: str, offset: int) -> int | None:
    """Return a one-based page only when OCR retained explicit page breaks."""
    return text.count("\f", 0, offset) + 1 if "\f" in text else None


def _attach_role_name_source(
    fields: tuple[Field, ...], variants: list[str], evidence: list[_RoleEvidence],
) -> None:
    selected_raw = fields[0].value
    if not selected_raw:
        return
    for variant_index, item in enumerate(evidence):
        if item.fio_location is None:
            continue
        text = variants[variant_index]
        start, end = item.fio_location
        if text[start:end] != selected_raw:
            continue
        for field in fields:
            if field.value:
                _set_field_location(field, text, variant_index, start, end)
        return


def _attach_role_identifier_source(
    field: Field,
    variants: list[str],
    evidence: list[_RoleEvidence],
    pattern: re.Pattern[str],
    normalize: Callable[[str], str],
) -> None:
    if not field.value:
        return
    expected = normalize(field.value)
    for variant_index, item in enumerate(evidence):
        for section, source_map in zip(item.sections, item.section_maps):
            for match in pattern.finditer(section):
                raw_value = match.group(1)
                trimmed_value = raw_value.strip()
                if normalize(trimmed_value) == expected:
                    leading = len(raw_value) - len(raw_value.lstrip())
                    start_index = match.start(1) + leading
                    end_index = start_index + len(trimmed_value)
                    _set_field_location(
                        field,
                        variants[variant_index],
                        variant_index,
                        source_map[start_index],
                        source_map[end_index - 1] + 1,
                    )
                    return


def _attach_role_text_source(
    field: Field,
    variants: list[str],
    evidence: list[_RoleEvidence],
) -> None:
    """Locate normalized free text only inside direct, role-bound OCR sections."""
    if not field.value:
        return
    for variant_index, item in enumerate(evidence):
        for section, source_map in zip(item.sections, item.section_maps):
            match = _scoped_address_match(section, field.value)
            if match:
                start = source_map[match.start()]
                end = source_map[match.end() - 1] + 1
                _set_field_location(
                    field,
                    variants[variant_index],
                    variant_index,
                    start,
                    end,
                )
                return


_DOC_TYPE_CAPTION = re.compile(
    r"(?:^|(?<=\f))[ \t]*(?P<title>"
    + "|".join(r"[ \t]*".join(marker) for marker in DOC_TYPES)
    + r")[ \t]*\r?(?=$|\f)",
    re.I | re.M,
)


def _chosen_doc_type(text: str) -> tuple[str, int, int] | None:
    """Prefer an exact caption on the first nonempty physical page."""
    limit = min(len(text), 1500)
    page_start = 0
    for page in text[:limit].split("\f"):
        if page.strip():
            break
        page_start += len(page) + 1
    page_end = _page_window_end(text, page_start, limit)
    for match in _DOC_TYPE_CAPTION.finditer(text, page_start, page_end):
        # An artificial 1500-character boundary cannot end a real title line.
        if (match.end() == page_end < len(text)
                and not text.startswith(("\n", "\r\n", "\f"), page_end)):
            continue
        if not _outside_quotes(text, match.start()):
            continue
        prefix_start = max(page_start, match.start() - 270)
        if _REFERENCED_DECISION_TITLE.search(text[prefix_start:match.start()]):
            continue
        marker = re.sub(r"[ \t]", "", match["title"]).upper()
        return DOC_TYPES[marker], *match.span("title")

    # Retain the old uncertain earliest-word suggestion when no caption is
    # qualified. Body mentions and quoted references do not gain caption rank.
    head = text[:1500].upper()
    matches = [
        (position, name, len(marker))
        for marker, name in DOC_TYPES.items()
        if (position := head.find(marker)) >= 0
    ]
    if not matches:
        return None
    position, name, length = min(matches)
    return name, position, position + length


def _locate_doc_type(text: str, expected: str) -> tuple[int, int] | None:
    chosen = _chosen_doc_type(text)
    return (chosen[1], chosen[2]) if chosen and chosen[0] == expected else None


def _locate_doc_date(text: str, expected: str) -> tuple[int, int] | None:
    chosen = _chosen_doc_date(text)
    return (chosen[1], chosen[2]) if chosen and chosen[0] == expected else None


def _locate_case_number(text: str, expected: str) -> tuple[int, int] | None:
    return next(
        ((start, end) for value, start, end in _case_candidate_locations(text) if value == expected),
        None,
    )


def find_doc_type(text: str) -> Optional[str]:
    chosen = _chosen_doc_type(text)
    return chosen[0] if chosen else None


# --- голосование ------------------------------------------------------------

def _address_score(value: str) -> tuple:
    """Чистый адрес начинается индексом, кончается номером и не тащит хвостов."""
    has_index = bool(re.match(r"^\d{6}\b", value))
    ends_clean = bool(re.search(r"\d\s*$", value))
    no_garbage = not re.search(r"призна|призиа|банкрот|несостоятел", value, re.I)
    # Короткий вариант при прочих равных почти всегда точнее.
    return (no_garbage, has_index, ends_clean, -len(value))


def _vote(
    variants: list[str],
    finder: Callable[[str], Optional[str]],
    is_valid: Optional[Callable[[str], bool]] = None,
    score: Optional[Callable[[str], tuple]] = None,
) -> Field:
    found = [v for v in (finder(t) for t in variants) if v]
    if not found:
        return Field(source="not_found", warning="поле не найдено")

    counter = Counter(found)

    if score is not None:
        best = max(counter, key=lambda v: (score(v), counter[v]))
        agreement = counter[best] / len(variants)
        warning = None if agreement >= 0.5 else "варианты OCR разошлись, проверьте вручную"
        return Field(best, round(0.4 + 0.5 * agreement, 2), "ocr+heuristic", warning)

    valid = [v for v in counter if is_valid(v)] if is_valid else []

    if valid:
        best = max(valid, key=lambda v: counter[v])
        agreement = counter[best] / len(variants)
        return Field(best, min(1.0, 0.7 + 0.3 * agreement), "ocr+checksum")

    best, hits = counter.most_common(1)[0]
    confidence = 0.35 + 0.4 * (hits / len(variants))
    warning = None
    if is_valid:
        warning = "не прошло проверку контрольной суммы"
    elif hits == 1 and len(variants) > 1:
        warning = "варианты OCR разошлись, проверьте вручную"
    return Field(best, round(confidence, 2), "ocr", warning)


def _section_inn(section: str) -> tuple[str | None, str | None]:
    values = {
        validators.digits(match.group(1))
        for match in re.finditer(r"ИНН[:\s]*([\d\s]{10,17})", section)
    }
    if not values:
        return None, None
    valid_values = {value for value in values if valid_person_inn(value)}
    if len(valid_values) > 1:
        return None, "Несколько корректных ИНН в секции должника"
    if len(valid_values) == 1:
        candidate = next(iter(valid_values))
        if len(values) > 1:
            return candidate, "Есть повреждённые варианты распознавания ИНН"
        return candidate, None
    if len(values) != 1 or not valid_person_inn(next(iter(values))):
        return None, "ИНН должника-физлица неоднозначен или не прошёл проверку"
    return next(iter(values)), None


def _section_snils(section: str) -> tuple[str | None, str | None]:
    values = {
        validators.digits(match.group(1))
        for match in re.finditer(r"СНИЛС[:\s]*([\d\s\-]{11,20})", section)
    }
    if not values:
        return None, None
    if len(values) != 1 or not validators.valid_snils(next(iter(values))):
        return None, "СНИЛС должника неоднозначен или не прошёл проверку"
    return validators.format_snils(next(iter(values))), None


def _section_address(section: str) -> tuple[str | None, str | None]:
    address, _kind, warning = _scoped_address(section)
    return address, warning


def _section_address_kind(section: str) -> tuple[str | None, str | None]:
    _address, kind, warning = _scoped_address(section)
    return kind, warning


_ADDRESS_LABEL = re.compile(
    rf"(?P<combined>{COMBINED_ADDRESS_LABEL})[ \t\r\n]*|"
    r"\b(?:(?P<registration>адрес(?:а)?\s+регистрации)\b\s*:?[ \t]*|"
    r"(?:адрес(?:\s+проживания)?|проживающ\w+\s+по\s+адресу)\s*:\s*)",
    re.I,
)
_REVIEW_ADDRESS_STOP = re.compile(
    r"\b(?:место\s+рождения|дата\s+рождения|инн|снилс|должник\w*|заявител\w*)\b",
    re.I,
)
_COMPETING_ADDRESS_LABEL = re.compile(
    r"\b(?:место\s+(?:проживания|жительства)|адрес\s+для\s+корреспонденции|"
    r"почтовый\s+адрес|фактическ\w*\s+адрес|фактически\s+прожива\w*)\s*[:—-]",
    re.I,
)
_ADDRESS_CONTACT_FIELD = re.compile(
    r"\b(?:телефон|тел\.)[ \t]*[:—-][ \t]*(?:\+[ \t]*)?\d", re.I,
)
_ADDRESS_HOUSE = re.compile(r"\b(?:д\.?|дом|домовладение)\s*№?\s*\d+[а-яёa-z]?(?:[/\-]\d+[а-яёa-z]?)?\b", re.I)
_ADDRESS_UNIT_MARKER = (
    r"(?:корп(?:ус)?\.?|стр(?:оение)?\.?|кв(?:артира)?\.?(?:[ \t]*:)?|пом(?:ещение)?\.?|офис)"
)
_ADDRESS_UNIT = re.compile(
    rf"\s*,?\s*(?P<label>{_ADDRESS_UNIT_MARKER})\s*№?\s*{UNIT_NUMBER_PATTERN}",
    re.I,
)
_ADDRESS_PENDING_UNIT = re.compile(rf"\s*,?\s*{_ADDRESS_UNIT_MARKER}\s*№?\s*$", re.I)
_ADDRESS_PENDING_APARTMENT = re.compile(r"\bкв(?:артира)?\.?(?:[ \t]*:)?\s*№?\s*$", re.I)
_PHONE_FIELD = re.compile(r"(?:телефон|тел\.)[ \t]*[:—-]?[ \t]*(?:\+[ \t]*)?\d", re.I)
_ADDRESS_UNIT_START = re.compile(rf"\s*,?\s*{_ADDRESS_UNIT_MARKER}(?![а-яёa-z])", re.I)
_ADDRESS_WRAPPED_NUMBER = re.compile(UNIT_NUMBER_PATTERN, re.I)
_ADDRESS_CONTINUATION = re.compile(
    r"^(?:\d{6}\b|(?:г\.|город|ул\.|улица|пр\.?|проспект|пер\.|переулок|"
    r"ш\.|шоссе|обл\.?|область|р-н|район|пос\.?|поселок|с\.|село|"
    r"д\.|дом|корп\.?|стр\.?|кв\.|квартира)(?=\s|$))",
    re.I,
)
_ADDRESS_WRAPPED_STREET = re.compile(
    r"^(?P<fragment>[а-яё]{1,3}),\s+(?P<street>(?:ул\.|улица)\s+.+)$",
    re.I,
)
_ADDRESS_GLUED_LOCALITY = re.compile(
    r"^(?i:г\.|пос\.|с\.)(?P<locality>[А-ЯЁ][а-яёА-ЯЁ-]{1,39}"
    r"(?:[ \t]+[А-ЯЁ][а-яёА-ЯЁ-]{1,39}){0,2}),[ \t]*(?P<tail>.*)$",
)
_ADDRESS_ABBREVIATION_END = re.compile(
    r"\b(?:[А-ЯЁ]|(?i:г|пос|с|ул|пр|пер|ш|наб|б-р|обл|р-н|им))\.$",
)
_PARENTHETICAL_WRAPPED_ROOM = re.compile(
    r"[ \t]*,?[ \t]*(?P<label>кв(?:артира)?\.?(?:[ \t]*:)?)[ \t]*\r?\n"
    rf"[ \t]*(?P<number>{UNIT_NUMBER_PATTERN})",
    re.I,
)


def _scoped_address_match(section: str, address: str) -> re.Match[str] | None:
    """Bind the value to its selected label, never an earlier equal birthplace."""
    labels = list(_ADDRESS_LABEL.finditer(section))
    if len(labels) != 1:
        return None
    start = labels[0].end()
    pattern = re.compile(r"\s+".join(re.escape(part) for part in address.split()), re.I)
    # Normal and partial suggestions trim different decoration characters.
    # Search only that leading decoration, never later substantive text.
    while start < len(section):
        match = pattern.match(section, start)
        if match:
            return match
        if section[start] not in " \t\r\n,.;:)(—-":
            break
        start += 1
    return None


def _parenthetical_wrapped_room(
    section: str, address: str, address_match: re.Match[str],
) -> str | None:
    """Complete a review-only room marker wrapped before a biography's closing parenthesis."""
    house = _ADDRESS_HOUSE.search(address)
    if house is None or address[house.end():].strip(" ,."):
        return None
    tail = section[address_match.end():]
    unit = _PARENTHETICAL_WRAPPED_ROOM.match(tail)
    if unit is None:
        return None
    close_index = address_match.end() + unit.end("number")
    from .address import closes_personal_data_parenthesis
    if not closes_personal_data_parenthesis(section, close_index):
        return None
    return _tidy_address(section[address_match.start():close_index])


def _scoped_address(
    section: str, *, allow_glued_locality: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Accept only a delimited debtor address; prose after it is not evidence."""
    labels = list(_ADDRESS_LABEL.finditer(section))
    if not labels:
        if re.search(r"\b(?:адрес\w*|проживающ\w*)\b", section, re.I):
            return None, None, "Адрес должника упомянут без распознаваемой границы"
        return None, None, None
    if len(labels) != 1:
        return None, None, "Несколько адресов в секции должника; проверьте вручную"
    label = labels[0]
    if _COMPETING_ADDRESS_LABEL.search(section, label.end()):
        return None, None, "Несколько адресов в секции должника; проверьте вручную"
    kind = None if label["combined"] else "registration" if label["registration"] else "actual"
    tail = section[label.end():]
    # A phone field cannot bridge a locality-only proposal to a later house.
    # Keep the existing wrapped-unit termination checks after an owned house.
    contact = _ADDRESS_CONTACT_FIELD.search(tail)
    house = _ADDRESS_HOUSE.search(tail)
    if contact and (house is None or contact.start() < house.start()):
        tail = tail[:contact.start()]
    lines = tail.splitlines()
    if not lines:
        return None, None, "Граница адреса должника не установлена"
    chunks = [lines[0].strip()]
    incomplete_unit = False
    glued_locality = False
    for index, line in enumerate(lines[1:4], 1):
        line = line.strip()
        if not line:
            break
        wrapped_street = _ADDRESS_WRAPPED_STREET.match(line)
        compact_line = bool(
            allow_glued_locality and re.fullmatch(r"\d{6}[ \t]*,?", chunks[-1])
            and _glued_locality_continuation(line)
        )
        if _ADDRESS_HOUSE.search(" ".join(chunks)):
            # An isolated number can complete a wrapped unit only at the end
            # of the bounded section or immediately before another field.
            # Numbered prose ("1. Обязать...") never meets this shape.
            if _ADDRESS_PENDING_UNIT.search(chunks[-1]) and _ADDRESS_WRAPPED_NUMBER.fullmatch(line):
                following = "\n".join(lines[index + 1:]).strip()
                if (not following or _REVIEW_ADDRESS_STOP.match(following)
                        or (_ADDRESS_PENDING_APARTMENT.search(chunks[-1]) and _PHONE_FIELD.match(following))):
                    chunks.append(line)
                    continue
            if not _ADDRESS_UNIT.match(line):
                if _ADDRESS_PENDING_UNIT.fullmatch(line) and index < 3:
                    next_line = lines[index + 1].strip() if index + 1 < len(lines) else ""
                    following = "\n".join(lines[index + 2:]).strip()
                    if _ADDRESS_WRAPPED_NUMBER.fullmatch(next_line) and (
                        not following or _REVIEW_ADDRESS_STOP.match(following)
                        or (_ADDRESS_PENDING_APARTMENT.search(line) and _PHONE_FIELD.match(following))
                    ):
                        chunks.append(line)
                        continue
                if _ADDRESS_UNIT_START.match(line):
                    incomplete_unit = True
                break
        elif not (
            _ADDRESS_CONTINUATION.match(line)
            or compact_line
            or (wrapped_street and _ADDRESS_HOUSE.search(wrapped_street.group("street"))
                and re.search(r"[а-яё]$", chunks[-1], re.I))
            or (chunks[-1].endswith(("ул.", "улица"))
                and _ADDRESS_HOUSE.search(line))
        ):
            break
        if wrapped_street:
            chunks[-1] += wrapped_street.group("fragment") + ","
            chunks.append(wrapped_street.group("street"))
        else:
            chunks.append(line)
        glued_locality |= compact_line
    raw = " ".join(chunks)
    house = _ADDRESS_HOUSE.search(raw)
    if not house or house.start() > 250 or (glued_locality and _address_sentence_interrupted(raw[:house.start()])):
        return None, None, "Граница адреса должника не установлена"
    end = house.end()
    while unit := _ADDRESS_UNIT.match(raw, end):
        end = unit.end()
    address = _tidy_address(raw[:end])
    if not address:
        return None, None, "Граница адреса должника не установлена"
    if incomplete_unit or _ADDRESS_UNIT_START.match(raw[end:]):
        return address, kind, "Номер помещения или корпуса в адресе не установлен"
    return address, kind, None


def _glued_locality_continuation(line: str) -> bool:
    match = _ADDRESS_GLUED_LOCALITY.fullmatch(line)
    if not match or (match["tail"] and not person_attributes._STREET.match(match["tail"])):
        return False
    words = match["locality"].split()
    return not any(morph.person_pair(pair) for pair in zip(words, words[1:]))


def _address_sentence_interrupted(prefix: str) -> bool:
    return bool(re.search(r"[;!?()]", prefix)) or any(
        not _ADDRESS_ABBREVIATION_END.search(prefix, 0, dot.end())
        for dot in re.finditer(r"\.(?=[ \t]*(?:[А-ЯЁа-яё]|$))", prefix)
    )


def _review_address_fragment(section: str) -> tuple[str | None, str | None, tuple[int, int] | None]:
    """Return a short labeled address fragment for employee review only."""
    labels = list(_ADDRESS_LABEL.finditer(section))
    if len(labels) != 1:
        return None, None, None
    label = labels[0]
    if _COMPETING_ADDRESS_LABEL.search(section, label.end()):
        return None, None, None
    tail = section[label.end():]
    stop = _REVIEW_ADDRESS_STOP.search(tail)
    end = stop.start() if stop else len(tail)
    if contact := _ADDRESS_CONTACT_FIELD.search(tail, 0, end):
        end = contact.start()
    # A sentence boundary can also close an address fragment. Keep the
    # fragment bounded and never use this path for role-bound card fields.
    punctuation = re.search(r"[;\n]", tail[:end])
    if punctuation:
        end = min(end, punctuation.start())
    end = min(end, 250)
    raw = tail[:end].strip(" \t,;:—-")
    raw = re.sub(r"\s+", " ", raw)
    if len(raw) < 3:
        return None, None, None
    left = len(tail[:end]) - len(tail[:end].lstrip(" \t,;:—-"))
    kind = None if label["combined"] else "registration" if label["registration"] else "actual"
    return raw, kind, (label.end() + left, label.end() + left + len(raw))


_PRACTITIONER_NAME = rf"{WORD}[ \t\r\n]+{WORD}[ \t\r\n]+{WORD}"
_PRACTITIONER_ID_BLOCK = re.compile(
    rf"(?im:(?:^|(?<=\f))[ \t]*(?:\d{{1,2}}[.)][ \t]*)?утвердить[ \t\r\n]+)(?:"
    rf"{_PRACTITIONER_TYPE}[ \t\r\n]+(?:{_PRACTITIONER_CASE_CONTEXT}(?i:должника)[ \t\r\n]+)?"
    rf"{_PRACTITIONER_NAME}[ \t\r\n]*\((?P<after_role>[^()\f]{{1,320}})\)"
    rf"|{_PRACTITIONER_NAME}[ \t\r\n]*\((?P<before_role>[^()\f]{{1,320}})\)[ \t\r\n]+{_PRACTITIONER_TYPE}\b)",
)
_PRACTITIONER_ID_WARNING = "Принадлежность реквизита противоречива: он указан у назначенного управляющего"


def _historical_practitioner_biographies(reading: str) -> Iterator[str]:
    if "решением" not in reading.casefold() or "утвержд" not in reading.casefold():
        return
    from .appointment_extract import _CASE_LINE, _operative
    heading = _operative(reading)
    if not heading:
        return
    history = list(_PRIOR_BANKRUPTCY_JUDGMENT.finditer(reading, 0, heading.start()))
    case = find_case_number(reading)
    if not history or not case or _case_candidates(reading) != {case}:
        return
    caption = _CASE_LINE.search(reading, 0, min(1300, _page_window_end(reading, 0, history[0].start())))
    if not caption or not _outside_quotes(reading, caption.start()):
        return

    continuous = reading.replace("\f", "\n")
    for judgment in history:
        # A reported appointment must continue an identified court history.
        transition = _HISTORICAL_MANAGER_TRANSITION.match(reading, judgment.end(), heading.start())
        match = _HISTORICAL_FINANCIAL_MANAGER.match(reading, transition.end(), heading.start()) if transition else None
        if (not match or normalize_document_case_number(judgment["case"]) != case
                or not _outside_quotes(continuous, judgment.start())
                or not _outside_quotes(continuous, match.start())
                or not _party_context_current(continuous, judgment.start())
                or not _court_finding_precedes(continuous, judgment.start())):
            continue
        body = match["bio"]
        boundaries = [item.start() for pattern in (ROLE_BOUNDARY, _FOREIGN_BIOGRAPHY_PERSON)
                      if (item := pattern.search(body))]
        boundaries.extend(
            item.start() for item in NAME_TRIPLE.finditer(body) if _PATRONYMIC_SHAPE.fullmatch(item[3])
        )
        owned = body[:min(boundaries, default=len(body))]
        yield _PARENTHESIZED_PERSONAL_LABEL.sub(r" \1 ", owned)


def _practitioner_identifiers(variants: list[str]) -> dict[str, set[str]]:
    """An explicit named appointment can contradict a debtor identifier elsewhere in the act."""
    known = {"inn": set(), "snils": set()}
    for reading in variants:
        biographies = [
            match["after_role"] or match["before_role"]
            for match in _PRACTITIONER_ID_BLOCK.finditer(reading)
            if not _inside_operative_quote(reading[:match.start()])
        ]
        biographies.extend(_historical_practitioner_biographies(reading))
        for biography in biographies:
            bio = biography.upper()
            for key, finder in (("inn", _section_inn), ("snils", _section_snils)):
                value, warning = finder(bio)
                if value and not warning:
                    known[key].add(validators.digits(value))
    return known


def _role_field(
    evidence: list[_RoleEvidence],
    finder: Callable[[str], tuple[str | None, str | None]],
    *,
    recoverable_warnings: tuple[str, ...] = (),
) -> Field:
    """Vote only within the single agreed debtor identity, rejecting contradictions."""
    per_variant: list[str | None] = []
    invalid_warnings: list[str] = []
    for item in evidence:
        values: set[str] = set()
        for section in item.sections:
            value, warning = finder(section)
            if warning:
                if warning not in recoverable_warnings:
                    return Field(source="role_ambiguous", warning=warning)
                invalid_warnings.append(warning)
            if value:
                values.add(value)
        if len(values) > 1:
            return Field(source="role_ambiguous", warning="Разные значения в секциях должника")
        per_variant.append(next(iter(values)) if values else None)

    observed = {value for value in per_variant if value}
    if not observed:
        if invalid_warnings:
            return Field(source="role_ambiguous", warning=invalid_warnings[0])
        return Field(source="not_found")
    if len(observed) > 1:
        return Field(source="role_ambiguous", warning="Варианты OCR расходятся по полю должника")
    value = next(iter(observed))
    if invalid_warnings:
        return Field(
            value,
            round(0.35 + 0.4 * (sum(candidate == value for candidate in per_variant) / len(evidence)), 2),
            "role_partial",
            "Есть повреждённые варианты распознавания; проверьте реквизит по оригиналу",
        )
    agreement = sum(candidate == value for candidate in per_variant) / len(evidence)
    direct_confirmation = any(
        finder(section)[0] == value
        for item in evidence for section in item.direct_sections
    )
    complete = (
        agreement == 1.0 and direct_confirmation
        and all(item.fio and not item.warning for item in evidence)
    )
    return Field(
        value,
        round(0.35 + 0.4 * agreement, 2),
        ROLE_SOURCE if complete else "role_partial",
        None if complete else (
            "Поле после разрыва секции не подтверждено без разрыва; проверьте принадлежность"
            if agreement == 1.0 else "Поле должника подтверждено не всеми вариантами OCR"
        ),
    )


def _collect_application_candidate(
    card: DebtorCard, variants: list[str], *, suppress_morphological: bool = True,
    practitioner_ids: dict[str, set[str]], role_evidence: list[_RoleEvidence],
) -> bool:
    # Only dedupe an identical anchored occurrence at the same offsets in
    # another OCR variant. Never merge field values across separate anchors.
    occurrence_map: dict[tuple, tuple[int, _ApplicationCandidate, int]] = {}
    confirmed_case = card.case_number.value if not card.case_number.warning else None
    if len(variants) > 4:
        card.review_suggestions_complete = False
    # The original-photo pass is the fifth variant for image OCR. Keep its
    # candidates visible for employee review. More than four variants still
    # marks the bounded candidate scan incomplete; every suggestion remains
    # uncertain and outside authoritative card fields.
    for index, text in enumerate(variants[:5]):
        variant_candidates, truncated = _application_candidates(text, confirmed_case=confirmed_case)
        if not role_evidence[index].fio:
            if report := _financial_report_subject(text, confirmed_case):
                variant_candidates = [
                    candidate for candidate in variant_candidates
                    if candidate.name_location != report.name_location
                ]
                variant_candidates.insert(0, report)
            if opening := _opening_filer_review_candidate(text, confirmed_case):
                # The matched biography owns this exact occurrence of the INN.
                # Prefer its address limits over duplicate suggestions from the same spans.
                variant_candidates = [
                    candidate for candidate in variant_candidates
                    if not (candidate.inn_location == opening.inn_location
                            and (candidate.anchor_kind == "identifier_block" or (
                                candidate.snils_location == opening.snils_location
                                and _role_identity_key(candidate.name) == _role_identity_key(opening.name)
                            )))
                ]
                variant_candidates.insert(0, opening)
            if (continued := _continued_proceeding_person(text)) and not any(
                validators.digits(getattr(continued, name) or "") in practitioner_ids[name]
                for name in ("inn", "snils")
            ):
                variant_candidates.insert(0, continued)
            for candidate in _petition_biographies(text, confirmed_case=confirmed_case):
                already_covered = any(
                    existing.name_location == candidate.name_location
                    and existing.inn == candidate.inn and existing.snils == candidate.snils
                    and (existing.address or not candidate.address)
                    for existing in variant_candidates
                )
                if not already_covered:
                    variant_candidates.append(candidate)
        if truncated:
            card.review_suggestions_complete = False
        for candidate in variant_candidates:
            if candidate.anchor_kind == "morphological" and suppress_morphological and role_evidence[index].fio:
                continue
            signature = (
                candidate.anchor_kind,
                candidate.name_location,
                candidate.name,
                candidate.inn,
                candidate.snils,
                candidate.address,
                candidate.address_kind,
                candidate.address_partial,
                candidate.address_display_only,
                candidate.address_case_number,
                candidate.birth_date,
                candidate.birth_place,
                candidate.inn_location,
                candidate.snils_location,
                candidate.address_location,
                candidate.birth_date_location,
                candidate.birth_place_location,
            )
            if signature in occurrence_map:
                prior_index, prior_candidate, count = occurrence_map[signature]
                occurrence_map[signature] = (prior_index, prior_candidate, count + 1)
            else:
                occurrence_map[signature] = (index, candidate, 1)
    if not occurrence_map:
        return False

    if len(occurrence_map) > 8:
        card.review_suggestions_complete = False
    for source_index, source_candidate, confirmations in list(occurrence_map.values())[:8]:
        confidence = round(0.35 + 0.4 * (confirmations / min(len(variants), 5)), 2)
        card.review_suggestions.append(_person_review_suggestion(
            variants, source_index, source_candidate, confidence, practitioner_ids=practitioner_ids,
        ))
    return True


def _person_review_suggestion(
    variants: list[str], source_index: int, source_candidate: _ApplicationCandidate, confidence: float,
    *, practitioner_ids: dict[str, set[str]],
) -> dict:
    suggestion_fields: dict[str, dict] = {}

    def add(attr: str, value: str | None, index: int, location: tuple[int, int] | None) -> None:
        if not value or location is None:
            return
        source = variants[index]
        start, end = location
        suggestion_fields[attr] = {
            "value": value,
            "confidence": confidence,
            "source_variant": index,
            "source_start": start,
            "source_end": end,
            "source_excerpt": source[max(0, start - 45):min(len(source), end + 45)][:180],
        }
        if source_candidate.anchor_kind == "petition_biography":
            suggestion_fields[attr]["source_page"] = _source_page_at(source, start)

    add("fio", source_candidate.name, source_index, source_candidate.name_location)
    literal_only = source_candidate.anchor_kind == "operative_literal"
    normalized_name = () if literal_only else (
        source_candidate.normalized_name
        or _literal_self_filing_name(variants[source_index], source_candidate)
        or morph.normalize_fio(source_candidate.name)
    )
    for attr, value in zip(
        ("last_name", "first_name", "middle_name"),
        normalized_name,
    ):
        add(attr, value, source_index, source_candidate.name_location)

    for attr, location_attr in (
        ("inn", "inn_location"),
        ("snils", "snils_location"),
        ("address", "address_location"),
        ("address_kind", "address_location"),
        ("birth_date", "birth_date_location"),
        ("birth_place", "birth_place_location"),
    ):
        value = getattr(source_candidate, attr)
        if attr in practitioner_ids and value and validators.digits(value) in practitioner_ids[attr]:
            continue
        add(attr, value, source_index, getattr(source_candidate, location_attr))

    warning = ROLE_CANDIDATE_WARNING
    if source_candidate.address_case_number and "address" in suggestion_fields:
        if {"inn", "snils"}.issubset(suggestion_fields):
            suggestion_fields["address"]["source_case_number"] = source_candidate.address_case_number
        else:
            suggestion_fields.pop("address", None)
            suggestion_fields.pop("address_kind", None)
    if source_candidate.address_display_only and "address" in suggestion_fields:
        suggestion_fields["address"]["review_only"] = True
    if source_candidate.anchor_kind == "two_part_person":
        warning = "Двухкомпонентное имя сохранено буквально; проверьте порядок и падеж по оригиналу. " + warning
    elif literal_only:
        warning = "Имя сохранено как в акте; падеж фамилии требует проверки. " + warning
    suggestion = {
        "kind": "operative_person" if source_candidate.anchor_kind == "operative_person" else "application_person",
        "warning": warning,
        "copyable_fields": [] if literal_only else [attr for attr in (
            "last_name", "first_name", "middle_name", "inn", "snils",
            *([] if source_candidate.address_partial else ["address", "address_kind"]),
        ) if attr in suggestion_fields],
        "fields": suggestion_fields,
    }
    if source_candidate.role_location:
        start, end = source_candidate.role_location
        for field in suggestion_fields.values():
            field["source_page"] = _source_page_at(variants[source_index], field["source_start"])
        suggestion.update(role="debtor", role_location={
            "source_variant": source_index, "source_start": start, "source_end": end,
            "source_page": _source_page_at(variants[source_index], start),
        })
    return suggestion


def _literal_self_filing_name(text: str, candidate: _ApplicationCandidate) -> tuple[str, ...] | None:
    """Keep the spelling of an explicitly named grammatical subject in review."""
    name_start, name_end = candidate.name_location
    page_start = text.rfind("\f", 0, name_start) + 1
    page_end = _page_window_end(text, name_start, min(len(text), page_start + 12_000))
    if name_end > page_end:
        return None
    page = text[page_start:page_end]
    matches = []
    for alias in _SELF_FILING_DEBTOR_ALIAS.finditer(page):
        begin = max(0, alias.start() - 180)
        before = page[begin:alias.start()].rstrip()
        occurrence = next((name for name in NAME_TRIPLE.finditer(before) if name.end() == len(before)), None)
        if occurrence is None:
            continue
        parts = occurrence.groups()
        if " ".join(parts).casefold() != candidate.name.casefold():
            return None
        start = begin + occurrence.start()
        if _SELF_FILING_COURT_FINDING.search(page, 0, start):
            matches.append((start, parts))
        if len(matches) > 8:
            return None
    if matches and len({
        normalize_document_case_number(label[1])
        for label in re.finditer(rf"\bдело\s*(?:№|N[оoº°]?|Мº)?\s*({DOCUMENT_CASE_NUMBER_TOKEN})\b", page, re.I)
    }) > 1:
        return None
    for start, parts in matches:
        if _outside_quotes(page, start) and _party_context_current(page, start):
            return parts
    return None


def _operative_person_suggestions(variants: list[str]) -> list[dict]:
    if not variants or len(variants) > 5:
        return []
    candidates = [_operative_person_candidate(text) for text in variants]
    # A reading without a unique operative clause cannot be ignored in favor
    # of another reading. Preserve the existing ambiguous review candidates.
    if any(candidate is None for candidate in candidates):
        return []
    practitioner_ids = _practitioner_identifiers(variants)
    return [
        _person_review_suggestion(variants, index, candidate, .6, practitioner_ids=practitioner_ids)
        for index, candidate in enumerate(candidates) if candidate is not None
    ]


def add_review_candidates(card, variants: list[str]) -> None:
    """Add evidence for the isolated reviewer without changing office extraction."""
    if not variants or len(variants) > 5:
        return
    if suggestions := _operative_person_suggestions(variants):
        card.review_suggestions[:0] = suggestions
    else:
        from .entity_extract import isolated_review_candidates
        card.review_suggestions[:0] = isolated_review_candidates(variants)



def _retain_pdf_disposition(card: DebtorCard, variants: list[str]) -> None:
    if (not card.case_number.value or card.case_number.warning or not card.review_suggestions_complete
            or not card.review_suggestions or len(card.review_suggestions) >= 8):
        return
    suggestions = _operative_person_suggestions(variants)
    readings = {
        tuple((attr, item["fields"][attr]["value"]) for attr in item["copyable_fields"])
        for item in suggestions
    }
    if len(readings) == 1 and {"inn", "snils", "address"}.intersection(suggestions[0]["copyable_fields"]):
        card.review_suggestions.append(suggestions[0])


def extract_applicant_evidence(variants: list[str], case_number: Field) -> dict | None:
    """Return one explicitly labelled applicant for human-reviewed assignment use.

    Application authorship, a bare occurrence of ``заявитель``, and an
    unlabelled person name cannot establish this role. A matching case number
    must be present in the same OCR variant as the labelled party.
    """
    if not case_number.value or case_number.warning:
        return None
    observed: dict[str, tuple[int, int, int, str]] = {}
    petition_confirmations: dict[str, set[int]] = {}
    labelled: set[str] = set()
    unresolved_label = False
    for index, text in enumerate(variants):
        if find_case_number(text) != case_number.value:
            continue
        for label in _APPLICANT_LABEL.finditer(text):
            if label.end() >= len(text):
                unresolved_label = True
                continue
            # An empty label cannot borrow the next OCR line or page.
            tail = text[label.end(): min(len(text), label.end() + 200)]
            line = tail.splitlines()[0].split(";", 1)[0].strip(" \t,;:.—-")
            stop = _APPLICANT_STOP.search(line)
            if stop:
                line = line[:stop.start()].rstrip(" \t,;:.—-")
            # A role label with an empty, overly long, or obviously procedural
            # continuation is not a usable party identity.
            if not 5 <= len(line) <= 160 or len(re.findall(r"[А-ЯЁа-яё]+", line)) < 2:
                unresolved_label = True
                continue
            if _APPLICANT_NON_IDENTITY_PREFIX.match(line):
                unresolved_label = True
                continue
            # The stripped identity can be shorter than the line after a field
            # label. Locate its exact source span rather than guessing offsets.
            actual = text.find(line, label.end(), min(len(text), label.end() + 200))
            if actual < 0:
                unresolved_label = True
                continue
            normalized = re.sub(r"\s+", " ", line).casefold()
            observed.setdefault(normalized, (index, actual, actual + len(line), line))
            labelled.add(normalized)
        for petition in _PETITIONING_COMPANY.finditer(text):
            if "\f" in petition[0]:
                continue
            name = re.sub(r"\s+", " ", petition.group("name")).strip()
            normalized = name.casefold()
            observed.setdefault(
                normalized,
                (index, petition.start("name"), petition.end("name"), name),
            )
            petition_confirmations.setdefault(normalized, set()).add(index)
    if unresolved_label or len(observed) != 1:
        return None
    normalized = next(iter(observed))
    if normalized not in labelled and len(petition_confirmations.get(normalized, ())) < 2:
        return None
    index, start, end, name = next(iter(observed.values()))
    return {
        "role_source": APPLICANT_ROLE_SOURCE,
        "name": name,
        "case_number": case_number.value,
        "source_variant": index,
        "source_start": start,
        "source_end": end,
        "source_page": _source_page_at(variants[index], start),
    }


def parse(variants: list[str]) -> DebtorCard:
    original_variants = [v for v in variants if v and v.strip()]
    variants = [_clean(v) for v in original_variants]
    if not variants:
        raise ValueError("Нет текста для разбора")

    card = DebtorCard(raw_text=max(variants, key=len))
    # Caption layout is source evidence; whitespace cleanup must not shift the
    # selected date's offsets in the original OCR reading.
    date_variants = [original if _decision_full_text_date(original) else cleaned
                     for original, cleaned in zip(original_variants, variants)]

    card.doc_type = _vote(variants, find_doc_type)
    card.doc_date = _vote(date_variants, find_doc_date)
    card.case_number = _vote(variants, find_case_number)
    card.court = _court_field(variants)
    _attach_field_source(card.doc_type, variants, _locate_doc_type)
    _attach_field_source(card.doc_date, date_variants, _locate_doc_date)
    _attach_field_source(card.case_number, variants, _locate_case_number)
    _metadata_warnings(card, variants, date_variants=date_variants)
    card.applicant_evidence = extract_applicant_evidence(variants, card.case_number)
    role_evidence = [_role_evidence(text) for text in variants]
    practitioner_ids = _practitioner_identifiers(variants)
    names = {_role_identity_key(item.fio) for item in role_evidence if item.fio}
    ambiguity = next(
        (
            item.warning for item in role_evidence
            if item.warning and item.warning not in (
                "Не установлена явная роль должника-физлица",
                "ФИО должника не связано с ролью",
            )
        ),
        None,
    )
    # Retain review-only candidates even if another OCR variant found an
    # explicit but conflicting debtor role. The human review form can show the
    # strongest candidate with a warning; authoritative fields stay gated below.
    has_review_candidate = _collect_application_candidate(
        card, variants,
        suppress_morphological=len(names) == 1 and not ambiguity,
        practitioner_ids=practitioner_ids,
        role_evidence=role_evidence,
    )
    candidate_applied = (
        not names
        and all(item.warning in (
            "Не установлена явная роль должника-физлица",
            "ФИО должника не связано с ролью",
        ) for item in role_evidence)
        and has_review_candidate
    )
    if len(names) != 1 or ambiguity:
        warning = ambiguity or (
            "Варианты OCR называют разных должников" if names else "Не установлена явная роль должника-физлица"
        )
        card.fio_raw = Field(source="role_ambiguous", warning=warning)
        for name in ("inn", "snils", "address", "address_kind"):
            setattr(card, name, Field(source="role_ambiguous", warning=warning))
    else:
        named = [item for item in role_evidence if item.fio]
        preferred = next((item for item in named if item.nominative), named[0])
        fio = preferred.fio
        agreement = len(named) / len(role_evidence)
        complete = agreement == 1.0 and all(not item.warning for item in role_evidence)
        card.fio_raw = Field(
            fio,
            round(0.35 + 0.4 * agreement, 2),
            ROLE_SOURCE if complete else "role_partial",
            None if complete else "ФИО должника подтверждено не всеми вариантами OCR",
        )
        # A lone checksum-valid INN remains a manual-review suggestion when
        # another OCR pass mangles the token; it cannot meet the automatic card
        # gate because its source is role_partial and carries a warning.
        card.inn = _role_field(
            role_evidence, _section_inn,
            recoverable_warnings=(
                "Есть повреждённые варианты распознавания ИНН",
                "ИНН должника-физлица неоднозначен или не прошёл проверку",
            ),
        )
        card.snils = _role_field(role_evidence, _section_snils)
        for attr in ("inn", "snils"):
            field = getattr(card, attr)
            if field.value and validators.digits(field.value) in practitioner_ids[attr]:
                setattr(card, attr, Field(source="role_ambiguous", warning=_PRACTITIONER_ID_WARNING))
        # Birth date and birthplace remain excluded from authoritative card
        # fields; review-only candidate hints are kept in separate metadata.
        recoverable_address_warnings = (
            "Граница адреса должника не установлена",
            "Адрес должника упомянут без распознаваемой границы",
            "Номер помещения или корпуса в адресе не установлен",
        )
        card.address = _role_field(
            role_evidence, _section_address,
            recoverable_warnings=recoverable_address_warnings,
        )
        card.address_kind = _role_field(
            role_evidence, _section_address_kind,
            recoverable_warnings=recoverable_address_warnings,
        )

    if card.fio_raw.value and not candidate_applied:
        raw_parts = tuple(card.fio_raw.value.split())
        normalized = morph.normalize_fio(card.fio_raw.value)
        explicit_nominative = all(item.nominative for item in named)
        # The word "Должник" does not prove the following name is nominative:
        # "Должник Сидоровой Анны Сергеевны" occurs in source documents.
        oblique_given_name = normalized[1:] != raw_parts[1:]
        masculine_patronymic = raw_parts[2].endswith(("ович", "евич", "ьич"))
        masculine_genitive_surname = masculine_patronymic and raw_parts[0].endswith(("ова", "ева"))
        if explicit_nominative and not oblique_given_name and not masculine_genitive_surname:
            last, first, middle = raw_parts
        else:
            last, first, middle = normalized
        conf = card.fio_raw.confidence
        name_warning = card.fio_raw.warning
        if oblique_given_name or masculine_genitive_surname or (not explicit_nominative and normalized != raw_parts):
            name_warning = "Склонённое ФИО нормализовано; проверьте написание"
        name_source = ROLE_SOURCE if not name_warning and explicit_nominative else "morph"
        card.last_name = Field(last, conf, name_source, name_warning)
        card.first_name = Field(first, conf, name_source, name_warning)
        card.middle_name = Field(middle, conf, name_source, name_warning)

    _attach_role_name_source(
        (card.fio_raw, card.last_name, card.first_name, card.middle_name),
        variants,
        role_evidence,
    )
    _attach_role_identifier_source(
        card.inn, variants, role_evidence,
        re.compile(r"ИНН[:\s]*([\d\s]{10,17})"), validators.digits,
    )
    _attach_role_identifier_source(
        card.snils, variants, role_evidence,
        re.compile(r"СНИЛС[:\s]*([\d\s\-]{11,20})"), validators.digits,
    )
    _attach_role_text_source(card.address, variants, role_evidence)

    if not card.inn.value and card.case_number.value and not card.inn.warning:
        card.inn.warning = "ИНН не найден; проверьте исходный документ"

    return card


def _field_recovery_choice(variants: list[str]):
    """Select one alternate reading for an observable defect, not an absent fact."""
    from .entity_extract import has_explicit_entity_marker, parse_entity
    text = "\n".join(variants)
    entity = any(has_explicit_entity_marker(v) for v in variants)
    card = parse_entity(variants) if entity else parse(variants)
    for label, name in ((r"\bИНН\b", "inn"), (r"\bСНИЛС\b", "snils")):
        field = getattr(card, name, None)
        if (re.search(label, text, re.I) and field is not None and not field.value
                and field.warning != _PRACTITIONER_ID_WARNING):
            return (6, name == "inn", "labelled_identifier_not_extracted")
    for apartment in re.finditer(r"\b(?:квартира|кв|офис)(?!\w)\.?[ \t]*[:№-]?[ \t]*([^\n]*)", text, re.I):
        if not apartment.group(1)[:1].isdigit():
            return (6, True, "apartment_token_without_number")
    identity = getattr(card, "fio_raw", None) or getattr(card, "legal_name", None)
    if identity and identity.value and not card.address.value and re.search(
        r"мест[оауе]\s+жительства|адрес(?:у|а)?\s+(?:регистрации|проживания)", text, re.I,
    ):
        return (6, False, "labelled_address_not_extracted")
    if not card.case_number.value and re.search(r"\bдел[оа]\b\s*(?:№|N)", text, re.I):
        return (4, False, "case_header_not_extracted")
    if not card.doc_date.value and re.search(r"ОПРЕДЕЛЕНИЕ|РЕШЕНИЕ|ПОСТАНОВЛЕНИЕ", text):
        return (4, False, "act_date_not_extracted")
    if not entity and not card.fio_raw.value and re.search(
        r"\b(?:должник(?:а|ом)?|гражданин(?:а|у)?|гражданк[аи])\b", text, re.I,
    ):
        return (11, False, "person_role_without_name")
    return None


def _retain_ocr_review_gate(card, budget) -> None:
    """Fewer readings must not manufacture unanimous multi-pass authority.

    Values, source spans, alternatives and checksum checks remain intact. Only
    critical OCR-derived fields lose any automatic promotion implied by fewer
    voters. Fully searchable PDFs retain their existing policy. Mixed PDFs do
    too only when every populated field is bound to a usable text page;
    OCR/unknown-origin values keep the card-wide review and preview gate.
    """
    if not budget.ocr_pages:
        return
    from .models import Field
    from .entity_extract import ENTITY_ROLE_SOURCE, ENTITY_CANDIDATE_SOURCE
    critical = {"fio_raw", "last_name", "first_name", "middle_name", "inn", "snils",
                "address", "address_kind", "legal_name", "short_name", "legal_form",
                "entity_kind", "debtor_name", "ogrn", "ogrnip", "kpp"}
    populated = [item for item in vars(card).values()
                 if isinstance(item, Field) and item.value]
    text_pages = getattr(budget, "text_layer_pages", set()) - budget.ocr_pages
    # Do not penalize a searchable debtor page merely because an unrelated
    # attachment needed OCR. All populated values must have proven text-layer
    # provenance: unknown or mixed-origin cards retain the conservative gate.
    # This card-wide condition also protects explicit-role preview admission.
    if populated and all(type(item.source_page) is int and item.source_page in text_pages
                         for item in populated):
        return
    for name in critical:
        field = getattr(card, name, None)
        if not isinstance(field, Field) or not field.value:
            continue
        if not field.warning:
            field.warning = "Сверьте значение с оригиналом"
        if field.source == ROLE_SOURCE:
            field.source = "role_partial"
        elif field.source == ENTITY_ROLE_SOURCE:
            field.source = ENTITY_CANDIDATE_SOURCE


def parse_variants_for_review(variants: list[str]):
    """Select a primary review shape without losing other participant evidence.

    Civil plaintiffs/applicants cannot displace existing person candidates.
    Entity-primary results retain those exact person occurrences for selection;
    fields from different people or organizations are never merged.
    """
    from .entity_extract import (
        has_explicit_entity_marker, has_entity_participant, parse_entity, review_company_acceptance,
        review_entrepreneur_decision,
    )
    person = parse(variants)
    established_person = bool(person.fio_raw.value and person.fio_raw.source in {ROLE_SOURCE, "role_partial"})
    strict_entity = any(has_explicit_entity_marker(text, allow_opening=False) for text in variants)
    if not strict_entity and not established_person and (entrepreneur := review_entrepreneur_decision(variants)):
        return entrepreneur
    if not strict_entity and not established_person:
        strict_entity = all(has_explicit_entity_marker(text) for text in variants)
        if not strict_entity and not person.review_suggestions and (company := review_company_acceptance(variants)):
            return company
    if not strict_entity and not any(has_entity_participant(text) for text in variants):
        return person
    entity = parse_entity(variants)
    people = [item for item in person.review_suggestions if item.get("kind") == "application_person"]
    parties = [item for item in entity.review_suggestions if item.get("kind") == "entity_participant"]
    only_nondefendant_companies = bool(parties) and all(item.get("role") in {"plaintiff", "applicant"} for item in parties)
    if not strict_entity and (established_person or (people and only_nondefendant_companies)):
        person.review_suggestions.extend(deepcopy(parties))
        person.review_suggestions_complete &= entity.review_suggestions_complete
        return person
    # Put preserved person occurrences before bounded UI candidate inventories
    # can hide them. Main entity fields keep their independent source evidence.
    entity.review_suggestions = deepcopy(people) + entity.review_suggestions
    entity.review_suggestions_complete &= person.review_suggestions_complete
    return entity


def parse_file(
    path,
    dpi: int = 300,
    *,
    max_pdf_pages: int = 80,
    max_image_pixels: int = 12_000_000,
    max_tiff_frames: int = 80,
    budget=None,
    appointment_caption: bool = False,
    expected_kad_case: str | None = None,
) -> DebtorCard:
    path = Path(path)
    from .ocr import (
        OFFICE_PHOTO_FORMATS,
        OcrBudget,
        read_appointment_photo_caption,
        read_person_biography_caption,
        recognize,
        recover_role_bound_inn,
    )

    budget = budget or OcrBudget()
    office_photo = appointment_caption and path.suffix.lower() in OFFICE_PHOTO_FORMATS and path.is_file()
    if office_photo:
        budget.photo_records = []
    from .source_locations import SourceLocationCollector
    locations = SourceLocationCollector() if path.suffix.lower() in {*OFFICE_PHOTO_FORMATS, ".pdf"} else None
    budget.photo_locations = locations if path.suffix.lower() in OFFICE_PHOTO_FORMATS else None
    location_options = {"source_location_collector": locations} if locations is not None else {}
    variants = recognize(
        path,
        dpi=dpi,
        max_pdf_pages=max_pdf_pages,
        max_image_pixels=max_image_pixels,
        max_tiff_frames=max_tiff_frames,
        budget=budget,
        recovery_decider=_field_recovery_choice,
        **location_options,
    )
    # Business debtors use a separate, conservative parser. Do not run the
    # person-name normalizer over a company or an entrepreneur name.
    from .appointment_extract import appointment_preserves_fields, appointment_task_proposal
    from .entity_extract import EntityDebtorCard, review_judicial_order_company, review_native_company_completion
    card = parse_variants_for_review(variants)
    caption_reader = None
    if appointment_caption and path.suffix.lower() in OFFICE_PHOTO_FORMATS:
        caption_reader = lambda: read_appointment_photo_caption(path, budget, max_image_pixels)
    caption_readings = []
    if office_photo:
        from .appointment_extract import extract_appointment_fields
        baseline = extract_appointment_fields(variants)
        if "case_number" in baseline and not {"applicant", "judge_name"} & baseline.keys():
            try:
                caption_readings = read_appointment_photo_caption(path, budget, max_image_pixels)
            except (OSError, ValueError):
                pass
        caption_reader = lambda: caption_readings
    appointment = appointment_task_proposal(variants, caption_reader)

    def finish(card):
        layout_fields = set()
        if budget.photo_locations is not None:
            # Bind before supplemental reads reuse variant numbers locally.
            locations.bind_card(card)
            if isinstance(card, DebtorCard):
                _recover_photo_petition_fields(
                    card, variants, lambda: read_person_biography_caption(path, budget, max_image_pixels), locations,
                )
        card.appointment_evidence = appointment
        if office_photo:
            from .office_photo import recover_office_photo
            import pytesseract
            from .ocr import OcrProcessingTimeout
            locations.retain_photo_variants(variants)
            try:
                card = recover_office_photo(path, card, variants, budget, max_image_pixels, caption_readings)
            except (OSError, ValueError, OcrProcessingTimeout, pytesseract.TesseractError) as exc:
                logger.warning("Optional photo evidence unavailable error_type=%s", type(exc).__name__)
            card.photo_turn = budget.photo_turn
        if path.suffix.lower() == ".pdf":
            if isinstance(card, DebtorCard):
                _retain_pdf_disposition(card, variants)
            layout_fields = _retain_pdf_caption_metadata(card, variants, budget, expected_kad_case)
            if (isinstance(card, DebtorCard) and len(variants) == 1 and not budget.ocr_pages
                    and expected_kad_case and card.case_number.value == expected_kad_case
                    and not card.case_number.warning):
                _retain_native_registration_address_hint(card, expected_kad_case, budget.text_layer_pages)
            if (isinstance(card, DebtorCard) and card.doc_type.value == "судебный приказ"
                    and card.doc_type.source == "act_caption_type" and not budget.ocr_pages
                    and not card.review_suggestions and not card.applicant_evidence and not appointment
                    and not any(getattr(card, name).value for name in (
                        "fio_raw", "last_name", "first_name", "middle_name", "inn", "snils", "address", "address_kind",
                    ))
                    and (order := _native_judicial_order_caption(variants[0], card.case_number.value))):
                entity = review_judicial_order_company(card, variants[0], len(order[2]))
                if entity is not None:
                    card = entity
            date_field = card.doc_date
            verified_native_date = (len(variants) == 1 and not card.case_number.warning and 1 in budget.text_layer_pages
                                    and not budget.ocr_pages and date_field.source == ACT_CAPTION_DATE_SOURCE
                                    and date_field.source_page == 1)
            if (verified_native_date and card.doc_type.value in {"решение", "определение"}
                    and card.case_number.value and card.court.warning
                    and (not expected_kad_case or card.case_number.value == expected_kad_case)
                    and (issuer := _native_regional_issuer(variants[0], card.case_number.value, card.doc_type.value,
                                                          card.court.value))):
                card.court = _caption_court_field(variants[0], issuer)
                layout_fields.add("court")
            if (verified_native_date and isinstance(card, DebtorCard) and card.doc_type.value == "определение"
                    and card.case_number.value and (not expected_kad_case or card.case_number.value == expected_kad_case)
                    and not card.review_suggestions and not card.applicant_evidence and not appointment
                    and not any(getattr(card, name).value for name in (
                        "fio_raw", "last_name", "first_name", "middle_name", "inn", "snils", "address", "address_kind",
                    ))
                    and (completion := review_native_company_completion(card, variants[0]))):
                card = completion
            if (verified_native_date and card.doc_type.value == "решение"
                    and not (appointment and ("hearing_date" in appointment["fields"] or "schedule_issue" in appointment))):
                projected = appointment_task_proposal(
                    variants, verified_decision_date=(date_field.value, date_field.source_start, date_field.source_end),
                )
                if (projected and "hearing_date" in projected["fields"] and
                        (not appointment or appointment_preserves_fields(appointment["fields"], projected["fields"]))):
                    card.appointment_evidence = projected
            locations.bind_card(card, layout_fields=layout_fields, layout_text=variants[0] if layout_fields else "")
        _retain_ocr_review_gate(card, budget)
        return card

    if isinstance(card, EntityDebtorCard):
        _cross_check_low_resolution_date(
            path, card, budget, max_pdf_pages, max_image_pixels,
        )
        return finish(card)
    if (
        card.fio_raw.value
        and not card.inn.value
        and card.inn.source == "role_ambiguous"
        and card.inn.warning
        and card.inn.warning != _PRACTITIONER_ID_WARNING
        and any(re.search(r"\bИНН\b", variant, re.I) for variant in variants)
    ):
        try:
            recovery = recover_role_bound_inn(
                path, variants, dpi=dpi, budget=budget, source_location_collector=locations,
                max_image_pixels=max_image_pixels,
                max_tiff_frames=max_tiff_frames,
            )
        except Exception as exc:
            # Optional recovery must not turn a usable OCR result into a failed task.
            logger.warning(
                "Optional debtor INN recovery failed; original OCR retained error_type=%s",
                type(exc).__name__,
            )
            recovery = []
        if recovery:
            card = parse([*variants, *recovery])
        if path.suffix.lower() == ".pdf" and dpi > 200 and not card.inn.value:
            # A damaged token can remain checksum-invalid at the normal and
            # high-resolution recovery passes. A smaller, still bounded raster
            # can avoid duplicated glyphs on sparse scans; it stays partial
            # evidence and therefore cannot bypass the employee review gate.
            try:
                lower_dpi_recovery = recover_role_bound_inn(
                    path, variants, dpi=200, budget=budget, source_location_collector=locations,
                    output_index=len(variants) + len(recovery), max_image_pixels=max_image_pixels,
                )
            except Exception as exc:
                logger.warning(
                    "Lower-resolution debtor INN recovery failed; original OCR retained error_type=%s",
                    type(exc).__name__,
                )
                lower_dpi_recovery = []
            if lower_dpi_recovery:
                candidate = parse([*variants, *recovery, *lower_dpi_recovery])
                if candidate.inn.value:
                    card = candidate
    _cross_check_low_resolution_date(
        path, card, budget, max_pdf_pages, max_image_pixels,
    )
    return finish(card)


def _recover_photo_petition_fields(card: DebtorCard, variants: list[str], read_caption, locations=None) -> None:
    """Keep the original OCR and add a single corroborated review occurrence."""
    case = card.case_number.value
    if (not case or card.case_number.warning or card.address.value or card.fio_raw.value
            or card.fio_raw.warning != "Не установлена явная роль должника-физлица"
            or not card.review_suggestions_complete or len(card.review_suggestions) >= 8):
        return
    if any("address" in suggestion["copyable_fields"] for suggestion in card.review_suggestions):
        return
    primary = [_clean(text) for text in variants]
    candidates = [candidate for text in primary if _case_candidates(text) == {case}
                  for candidate in _petition_biographies(text)]
    identities = {(candidate.normalized_name, candidate.inn, candidate.snils) for candidate in candidates}
    if len(identities) != 1:
        return
    principal, inn, snils = next(iter(identities))
    original = read_caption()
    readings = [_clean(text) for text in original]
    if len(readings) != 2 or any(_case_candidates(text) != {case} for text in readings):
        return
    occurrences = [list(_petition_biographies(text)) for text in readings]
    if any(len(options) != 1 for options in occurrences):
        return
    first, second = (options[0] for options in occurrences)
    if (not first.address or first.address != second.address or first.address_kind != second.address_kind
            or any((item.normalized_name, item.inn, item.snils) != (principal, inn, snils)
                   for item in (first, second))):
        return
    practitioner_ids = _practitioner_identifiers([*primary, *readings])
    if inn in practitioner_ids["inn"] or validators.digits(snils) in practitioner_ids["snils"]:
        return
    suggestion = _person_review_suggestion(
        [*primary, readings[0]], len(primary), first, 0.65, practitioner_ids=practitioner_ids,
    )
    for field in suggestion["fields"].values():
        field["source_page"] = 1
    if locations is not None:
        locations.photo_scope([original[0]], len(primary)).bind_suggestion(suggestion)
    card.review_suggestions.append(suggestion)


def _cross_check_low_resolution_date(
    path: Path,
    card: DebtorCard,
    budget,
    max_pdf_pages: int,
    max_image_pixels: int,
) -> None:
    """Offer alternate header evidence without letting it bypass manual review."""
    if (
        path.suffix.lower() != ".pdf"
        or 1 not in budget.ocr_pages
        or not card.doc_date.value
        or card.doc_date.warning
    ):
        return
    from .ocr import recover_low_resolution_header

    try:
        variants = recover_low_resolution_header(
            path,
            budget=budget,
            max_pdf_pages=max_pdf_pages,
            max_image_pixels=max_image_pixels,
        )
    except Exception as exc:
        logger.warning(
            "Low-resolution date cross-check failed; original OCR retained error_type=%s",
            type(exc).__name__,
        )
        return
    if not variants:
        return
    lower_resolution = parse(variants).doc_date
    if (
        not lower_resolution.value
        or lower_resolution.warning
        or lower_resolution.value == card.doc_date.value
    ):
        return
    # The secondary reading has no TSV coordinates in the primary OCR variants.
    card.doc_date = Field(
        value=lower_resolution.value,
        source="ocr_scale_crosscheck",
        confidence=min(card.doc_date.confidence, lower_resolution.confidence, 0.69),
        warning="Распознавание даты расходится при другом масштабе; проверьте заголовок",
        source_page=1,
        source_excerpt=lower_resolution.source_excerpt,
    )
