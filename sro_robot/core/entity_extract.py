"""Bounded organization debtor and explicit civil-participant extraction.

Debtor fields require explicit debtor-role evidence. Civil parties retain their
actual role as separate source-located review suggestions, never debtor authority.
No entity result is auto-approved.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime

from . import morph, validators
from .extract import (
    normalize_document_case_number,
    NAME_TRIPLE,
    MONTHS_RE,
    ROLE_BOUNDARY,
    _CAPTION_DATE,
    _CAPTION_REPORT,
    _COPIED_ACT_INTRO,
    _DETERMINATION_SUPERVISION_SUBTITLE,
    _SIGNATORY_BOUNDARY,
    _DECISION_TITLE,
    _OTHER_ACT_TITLE,
    _APPEAL_ARGUMENT_INTRO,
    _DETERMINATION_DATE_REFERENCE,
    _DETERMINATION_DATE_SUFFIX,
    _QUOTE_PAIRS,
    _QUOTE_MARK,
    _advance_quote,
    _case_candidates,
    _candidate_postal_address,
    _date_candidates,
    _decision_full_text_date,
    _FOREIGN_BIOGRAPHY_PERSON,
    _includes_non_geographic_name,
    _outside_quotes,
    _party_context_current,
    _inside_operative_quote,
    _court_field,
    _attach_field_source,
    _clean,
    _locate_case_number,
    _locate_doc_date,
    _locate_doc_type,
    _operative_postal_address,
    _page_window_end,
    _printed_issue_caption,
    _personal_section_end,
    _role_evidence,
    _scoped_address,
    _vote,
    _metadata_warnings,
    _source_page_at,
    extract_applicant_evidence,
    find_case_number,
    find_doc_date,
    find_doc_type,
)
from .models import Field

ENTITY_ROLE_SOURCE = "debtor_entity_role:v1"
ENTITY_CANDIDATE_SOURCE = "debtor_entity_candidate:v1"
IP_PREFIX = re.compile(
    r"^\s*(?:(?:индивидуальн\w*\s+предпринимател\w*)|ИП)\b\s*[:№-]?\s*",
    re.I,
)
LEGAL_PREFIX = re.compile(
    r"^\s*(?:(?:обществ(?:о|а|у|ом|е)\s+с\s+ограниченной\s+ответственностью)|"
    r"(?:федеральн\w*\s+)?государственн\w*\s+унитарн\w*\s+предприят\w*|"
    r"муниципальн\w*\s+унитарн\w*\s+предприят\w*|"
    r"(?:(?:публичн|непубличн|открыт|закрыт)\w*\s+)?акционерн\w*\s+обществ\w*|"
    r"ООО|ПАО|АО|ЗАО|ОАО|ГУП|МУП)\b",
    re.I,
)
PERSON_PREFIX = re.compile(r"^\s*(?:гражданин\w*|гражданк\w*|физическ\w*\s+лиц\w*)\b", re.I)
FIO = re.compile(r"[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+(?:\s+[А-ЯЁ][а-яё-]+)?")
_DECISION_IP_SUBJECT = re.compile(
    rf"(?P<form>(?i:индивидуальн[а-яё]+[ \t\r\n]+предпринимател[а-яё]+|ИП))[ \t\r\n]+"
    rf"(?P<name>{NAME_TRIPLE.pattern})"
    r"(?:[ \t]*,[ \t\r\n]*(?i:г\.|с\.|пос\.|дер\.)[ \t]*"
    r"[А-ЯЁ][а-яё-]*(?:[ \t\r\n]+[А-ЯЁ][а-яё-]*){0,3}"
    r"(?:[ \t\r\n]+(?i:края|области|республики|округа))?)?"
    r"[ \t\r\n]*\((?P<details>[^()\f«»\"]{5,400})\)[ \t\r\n]+"
    r"(?i:несостоятельн(?P<gender>ым|ой)[ \t\r\n]*\([ \t\r\n]*банкротом[ \t\r\n]*\))",
)
_CAPTION_IP_TARGET = re.compile(r"\bо[ \t\r\n]+признании[ \t\r\n]+", re.I)
_DECISION_RECOGNITION_ORDER = re.compile(r"^[ \t]*(?:\d{1,2}[.)][ \t]*)?признать[ \t\r\n]+", re.I | re.M)
_DECISION_PERSON_PREFIX = re.compile(
    r"(?:индивидуальн[а-яё]+[ \t\r\n]+предпринимател[а-яё]+|ИП|граждан(?:ина|ки))\b[ \t\r\n]+", re.I,
)
_DECISION_PROCEDURE_ORDER = re.compile(
    r"^[ \t]*(?:\d{1,2}[.)][ \t]*)?ввести[ \t\r\n]+в[ \t\r\n]+отношении[ \t\r\n]+", re.I | re.M,
)
_CORPORATE_PROCEDURE_END = (
    rf"(?:[ \t\r\n]+сроком[ \t\r\n]+(?:до[ \t\r\n]+{_CAPTION_DATE}(?:[ \t]+(?:года|г))?"
    r"|на[ \t\r\n]+\d{1,2}[ \t]+(?:месяц(?:а|ев)?|дн(?:я|ей))))?[ \t\r\n]*[.;]"
)
_CORPORATE_BANKRUPTCY_DISPOSITION = re.compile(
    r"[ \t\r\n]+несостоятельным[ \t\r\n]+\([ \t\r\n]*банкротом[ \t\r\n]*\)"
    r"[ \t\r\n]+и[ \t\r\n]+открыть[ \t\r\n]+конкурсное[ \t\r\n]+производство"
    + _CORPORATE_PROCEDURE_END, re.I,
)
_CORPORATE_SUPERVISION = re.compile(r"[ \t\r\n]+процедуру[ \t\r\n]+наблюдения" + _CORPORATE_PROCEDURE_END, re.I)
_SUPERVISION_ORDER = re.compile(r"\bввести[ \t\r\n]+в[ \t\r\n]+отношении[ \t\r\n]+", re.I)
_SUPERVISION_RECOGNITION = re.compile(r"\bпризнать[ \t\r\n]+", re.I)
_SUPERVISION_FILING = re.compile(
    r"\b(?:обратил(?:ся|ась|ось|ись)[ \t\r\n]+в[ \t\r\n]+(?:арбитражный[ \t\r\n]+)?суд"
    r"[ \t\r\n]+с[ \t\r\n]+заявлением|поступил[оа][ \t\r\n]+заявление)"
    r"[ \t\r\n]+о[ \t\r\n]+признании[ \t\r\n]+", re.I,
)
_SUPERVISION_REFUSAL = re.compile(
    r"\b(?:отказать[ \t\r\n]+(?:в|во)[ \t\r\n]+введении[ \t\r\n]+(?:процедуры[ \t\r\n]+)?наблюдения"
    r"|наблюдение[ \t\r\n]+не[ \t\r\n]+вводить)\b", re.I,
)
_CORPORATE_COMPETING_DISPOSITION = re.compile(
    r"\b(?:признать|ввести[ \t\r\n]+в[ \t\r\n]+отношении|открыть[ \t\r\n]+в[ \t\r\n]+отношении)\b", re.I,
)
_CORPORATE_BANKRUPTCY_SUBJECT = re.compile(
    r"[ \t\r\n]+несостоятельным[ \t\r\n]+\([ \t\r\n]*банкротом[ \t\r\n]*\)", re.I,
)
_IP_BIRTH_LOCALITY = (
    r"(?:г\.|с\.|пос\.|дер\.)\s*(?-i:[А-ЯЁ][а-яё-]*(?:[ \t\r\n]+[А-ЯЁ][а-яё-]*){0,3})"
    r"(?:\s+(?:края|области|республики|округа))?"
)
_IP_REGISTRY_FIELD = (
    r"(?:ИНН\s*[:№]?\s*(?:\d[ \t]*){12}|ОГРНИП\s*[:№]?\s*(?:\d[ \t]*){15}"
    r"|СНИЛС\s*[:№]?\s*\d{3}[ \t\r\n-]*\d{3}[ \t\r\n-]*\d{3}[ \t\r\n-]*\d{2})"
)
_IP_DECISION_REQUISITES = re.compile(
    rf"\s*(?:дата\s+рождения\s*:\s*\d{{2}}[./-]\d{{2}}[./-]\d{{4}}\s*,\s*)?"
    rf"(?:место\s+рождения\s*:\s*{_IP_BIRTH_LOCALITY}\s*,\s*)?"
    rf"{_IP_REGISTRY_FIELD}(?:\s*,\s*{_IP_REGISTRY_FIELD}){{1,2}}\s*", re.I,
)
STOP = re.compile(
    r"\b(?:ИНН|ОГРН(?:ИП)?|КПП)\s*[:№-]?|"
    r"адрес(?:\s+(?:регистрации|почтовый|фактический))?\s*[:№-]|место нахождения\s*[:№-]",
    re.I,
)
REPRESENTATION = re.compile(r"\bв\s+лице\b", re.I)
ADDRESS = re.compile(
    r"\b(?:(?:почтовый|фактический)\s+адрес|адрес(?:\s+(?:регистрации|почтовый|фактический))?|место нахождения)\s*[:№-]\s*",
    re.I,
)
TYPED_ADDRESS_LABELS = {
    "registration": re.compile(r"\bадрес(?:\s+регистрации)\s*[:№-]", re.I),
    "postal": re.compile(r"\bпочтовый\s+адрес\s*[:№-]", re.I),
    "actual": re.compile(r"\bфактический\s+адрес\s*[:№-]", re.I),
}
SHORT_NAME = re.compile(r"\b(?:краткое|сокращ[её]нное)\s+наименован\w*\s*[:№-]?\s*", re.I)
ADDRESS_NEXT_FIELD = re.compile(
    r"\b(?:ИНН|ОГРН(?:ИП)?|КПП|ОКПО|ОКВЭД|корреспондентский\s+сч[её]т|"
    r"расч[её]тный\s+сч[её]т|краткое\s+наименование|сокращ[её]нное\s+наименование|"
    r"(?:почтовый|фактический)\s+адрес|адрес(?:\s+регистрации)?)\b\s*[:№-]?",
    re.I,
)
LEGAL_FORM = re.compile(
    r"^(обществ(?:о|а|у|ом|е)\s+с\s+ограниченной\s+ответственностью|"
    r"(?:федеральн\w*\s+)?государственн\w*\s+унитарн\w*\s+предприят\w*|"
    r"муниципальн\w*\s+унитарн\w*\s+предприят\w*|"
    r"(?:(?:публичн|непубличн|открыт|закрыт)\w*\s+)?акционерн\w*\s+обществ\w*|ООО|ПАО|АО|ЗАО|ОАО|ГУП|МУП)\b",
    re.I,
)
REVERSE_DEBTOR_ROLE = re.compile(
    r"(?:\(\s*(?:далее\s*[-–—]\s*)?должник\s*[,)]|"
    r"далее\s*[-–—]\s*должник\b(?:\s*[,)]|$))",
    re.I,
)
LEGAL_ANYWHERE = re.compile(LEGAL_PREFIX.pattern.replace(r"^\s*", "", 1), re.I)

CIVIL_ROLE = re.compile(
    r"\b(?P<role>истец|истца|истцу|истцом|ответчик(?:а|у|ом|е|и|ов)?|"
    r"заявител(?:ь|я|ю|ем|е|и|ей))\b\s*[:—–-]?\s*", re.I,
)
CLAIM_BY = re.compile(r"\bпо\s+(?:иску|исковому\s+заявлению)\s+", re.I)
_REVIEW_CLAIM_BY = re.compile(r"\bпо\s+(?:заявлению|иску|исковому\s+заявлению)\s+", re.I)
_HEARING = re.compile(r"\bрассмотрев\b", re.I)
_FINDINGS = re.compile(r"(?im)^[ \t]*у[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л[ао]?[ \t]*:")
_ACT_SECTION_HEADING = re.compile(
    r"(?im)^[ \t]*(?:у[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л|"
    r"о[ \t]*п[ \t]*р[ \t]*е[ \t]*д[ \t]*е[ \t]*л[ \t]*и[ \t]*л|"
    r"р[ \t]*е[ \t]*ш[ \t]*и[ \t]*л|"
    r"п[ \t]*о[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л)[ \t]*[ао]?[ \t]*:",
)
_COMPLETE_BANKRUPTCY = r"завершить\s+конкурсное\s+производство\s+в\s+отношении\s+"
_COMPLETION = re.compile(
    r"(?im)^[ \t]*о[ \t]*п[ \t]*р[ \t]*е[ \t]*д[ \t]*е[ \t]*л[ \t]*и[ \t]*л[ао]?[ \t]*:"
    r"[ \t\r\n]*(?:\d{1,2}[.)][ \t]*)?" + _COMPLETE_BANKRUPTCY,
)
_OTHER_COMPLETION = re.compile(_COMPLETE_BANKRUPTCY, re.I)
_COMPLETION_TAX_OFFICE = re.compile(
    r"[ \t\r\n]*состоит[ \t\r\n]+на[ \t\r\n]+уч[её]те[ \t\r\n]+в[ \t\r\n]+"
    r"межрайонной[ \t\r\n]+инспекции[ \t\r\n]+федеральной[ \t\r\n]+налоговой[ \t\r\n]+службы"
    r"[ \t\r\n]*№[ \t\r\n]*\d{1,4}[ \t\r\n]+по[ \t\r\n]+[а-яё. \t\r\n–-]{1,80}[ \t\r\n]+по[ \t\r\n]*",
    re.I,
)
_COMPLETION_REGISTERED_ADDRESS = re.compile(
    r"[ \t\r\n]*юридическому[ \t\r\n]+адресу[ \t\r\n]*:[ \t\r\n]*"
    r"(?P<address>\d{6}\b[^\f()«»\"“”;]{5,250})\)[ \t]*[.;]", re.I,
)
_OPEN_BANKRUPTCY = r"возбудить\s+производство\s+по\s+делу\s+о\s+несостоятельности\s*\(\s*банкротстве\s*\)\s+"
_OPENING_ORDER = re.compile(
    r"(?im)^[ \t]*о[ \t]*п[ \t]*р[ \t]*е[ \t]*д[ \t]*е[ \t]*л[ \t]*и[ \t]*л[ао]?[ \t]*:"
    r"[ \t\r\n]*(?:\d{1,2}[.)][ \t]*)?"
    r"(?:(?:принять\s+(?:к\s+производству\s+)?заявление\b(?P<accepted>[^;\f]{1,420}?)\s+и\s+)"
    r"|заявление\b(?P<petition>[^;\f]{1,420}?)\s+принять(?:\s+к\s+производству)?\s+и\s+)?"
    r"(?P<opening>" + _OPEN_BANKRUPTCY + ")",
)
_OTHER_OPENING = re.compile(_OPEN_BANKRUPTCY, re.I)
_CORPORATE_DETAILS = re.compile(r"[ \t\r\n]*\((?P<details>[^()\f]{4,360})\)")
_JUDICIAL_ORDER_DEBTOR = re.compile(r"\bк[ \t\r\n]+должнику\b[ \t\r\n]*[:–—-]?[ \t\r\n]*", re.I)
_JUDICIAL_ORDER_RECOVERY = re.compile(
    r"[ \t]*взыскать[ \t\r\n]+со?[ \t\r\n]+(?:должника\b[ \t\r\n]*[:–—-]?[ \t\r\n]*)?", re.I,
)
_JUDICIAL_ORDER_REQUEST = re.compile(r"\s+о\s+выдаче\s+судебного\s+приказа\b", re.I)
_JUDICIAL_ORDER_BENEFICIARY = re.compile(r"\s+в\s+пользу\b", re.I)
_JUDICIAL_ORDER_ADDITIONAL_LEGAL_FORM = re.compile(
    r"товариществ(?:о|а|у|ом|е)\s+собственников\s+(?:недвижимости|жилья)", re.I,
)
_JUDICIAL_ORDER_REPRESENTATION = re.compile(r"\b(?:в\s+лице|директор\w*|ликвидатор\w*)\b", re.I)
_REGISTERED_APPLICANT_NAME = re.compile(r"[А-ЯЁа-яё][А-ЯЁа-яё0-9№., \t\r\n–—-]{3,255}(?=\()")
_ACCEPTANCE_CAPTION = re.compile(
    r"\b(?:рассмотрев\s+(?:вопрос\s+о\s+принятии\s+)?заявлени[ея]|"
    r"ознакомившись\s+с\s+заявлением)\s+", re.I,
)
_ACCEPTANCE_ORDER = re.compile(
    r"[ \t\r\n]*(?:1[.)][ \t]*)?принять\s+(?:к\s+производству\s+)?заявление\b", re.I,
)
_NEXT_ORDER_ITEM = re.compile(r"^[ \t]*\d{1,2}[.)](?=[ \t\r\n]|$)", re.M)
_ACCEPTANCE_SUBJECT = re.compile(r"\bо[ \t\r\n]+признании[ \t\r\n]+", re.I)
_CORPORATE_FILING = re.compile(r"\bпоступил[оа][ \t\r\n]+заявление\b", re.I)
_CONTRARY_ACCEPTANCE = re.compile(
    r"\b(?:к\s+сведению|отказать|возвратить|оставить\s+без\s+(?:движения|рассмотрения))\b", re.I,
)
_OTHER_REQUEST = re.compile(
    r"\b(?:заявлени[а-яё]*|ходатайств[а-яё]*|жалоб[а-яё]*|отказ[а-яё]*|возврат[а-яё]*|отзыв[а-яё]*)\b", re.I,
)
_BANKRUPTCY_PREDICATE = re.compile(r"\s+несостоятельн(?:ым|ой)\s*\(\s*банкротом\s*\)", re.I)
_CORPORATE_ID_LABEL = re.compile(r"\b(?:ИНН|ОГРН|КПП)\b", re.I)
_CORPORATE_ID_LIST = re.compile(
    r"\s*(?:(?:ИНН|ОГРН|КПП)\s*[:№-]?\s*\d{9,13}\s*(?:,\s*|(?=\Z))){2,3}", re.I,
)
_SOLE_APPLICANT_INN = re.compile(r"\s*ИНН\s*[:№-]?\s*\d{10,12}\s*", re.I)
_APPLICANT_REGISTRY_ID = re.compile(r"\b(ИНН|ОГРН|КПП)\s*[:№-]?\s*(\d{9,13})", re.I)
_CORPORATE_ADDRESS_TAIL = re.compile(rf",\s*(?:юридический\s+)?{ADDRESS.pattern}", re.I)
_CAPTION_COMPANY_TARGET = re.compile(
    r"\bо\s+признании\s+несостоятельн(?:ым|ой)\s*\(\s*банкротом\s*\)\s+", re.I,
)
_ACCEPTED_PETITION_TAIL = re.compile(
    r"(?:[ \t\r\n]+от[ \t\r\n]+\d{1,2}[./-]\d{1,2}[./-]\d{4})?"
    r"(?:[ \t\r\n]+№[ \t]*[А-ЯЁа-яёA-Za-z0-9][А-ЯЁа-яёA-Za-z0-9/–—-]{0,40})?"
    r"(?:[ \t\r\n]+к[ \t]+производству)?",
    re.I,
)
_DATED_PETITION_TAIL = re.compile(
    rf"\s+от\s+(?P<date>\d{{1,2}}[./-]\d{{2}}[./-]\d{{4}}|"
    rf"\d{{1,2}}\s+(?:{MONTHS_RE})\s+\d{{4}})(?:\s+г(?:ода|\.))?"
    r"(?:\s+№\s*[А-ЯЁа-яёA-Za-z0-9][А-ЯЁа-яёA-Za-z0-9/–—-]{0,40})?",
    re.I,
)
_REPRODUCED_ORDER = re.compile(
    r"\b(?:(?:(?:ранее|предыдущ[а-яё]+|обжалуем[а-яё]+)\s+"
    r"(?:судебн[а-яё]+\s+акт[а-яё]*|определени[а-яё]+|решени[а-яё]+|постановлени[а-яё]+))"
    r"[^\r\n\f.!?]{0,100}\b(?:привед[её]н[а-яё]*|воспроизвед[её]н[а-яё]*|цитир[а-яё]+)"
    r"[^\r\n\f.!?]{0,60}|(?:ниже|далее)\s+(?:приводится|воспроизводится|цитируется)\s+"
    r"(?:судебный\s+акт|определение|решение|постановление)[^\r\n\f.!?]{0,60})"
    r"[.!?:]?[ \t\r\n]*\Z",
    re.I,
)
_REGISTRY_BLOCK = re.compile(
    r"[ \t\r\n]*\(\s*(?:(?:ИНН|ОГРН|КПП)\s*[:№-]?\s*\d{9,13}\s*(?:,\s*|(?=\)))){2,3}",
    re.I,
)
PARTICIPANT_END = re.compile(
    r"\b(?:(?:о|об)\s+[а-яё]+|"
    r"при\s+участии|установил|решил|определил)\b", re.I,
)
def _first_outside(pattern, text: str, start: int = 0):
    return next((match for match in pattern.finditer(text, start)
                 if _outside_quotes(text, match.start())), None)


def _entity_section_end(text: str, start: int, end: int) -> int:
    """Keep literal corporate titles inside one page and ownership clause."""
    end = _page_window_end(text, start, end)
    section = text[start:end]
    for boundary in (ROLE_BOUNDARY, _SIGNATORY_BOUNDARY, _ACT_SECTION_HEADING):
        if marker := _first_outside(boundary, section):
            end = min(end, start + marker.start())
    return end


def _sentence_end(text: str):
    """End an ownership clause without splitting quoted names or metadata."""
    for match in re.finditer(r"[.!?](?=\s|$)", text):
        prefix = text[:match.start()]
        if not _outside_quotes(text, match.start()) or prefix.count("(") != prefix.count(")"):
            continue
        # These are ordinary typed-address/name abbreviations, not claim
        # subjects. Other ambiguous punctuation fails closed at this boundary.
        if match.group(0) == "." and re.search(
            r"(?:\b[А-ЯЁA-Z]|\b(?:г|д|ул|кв|им|обл|пер|корп|стр))$", prefix,
        ):
            continue
        return match
    return None


def _quoted_name_end(section: str) -> int | None:
    opening = next((i for i, char in enumerate(section) if char in _QUOTE_PAIRS), None)
    if opening is None:
        return None
    stack: list[str] = []
    for match in _QUOTE_MARK.finditer(section, opening):
        _advance_quote(stack, match[0])
        if not stack:
            return match.end()
    return None


def _role_name(value: str) -> str:
    word = value.casefold()
    return "plaintiff" if word.startswith("ист") else "defendant" if word.startswith("ответчик") else "applicant"


def _role_tail_has_entity(text: str, start: int, *, include_ip: bool = False) -> bool:
    tail = text[start:_page_window_end(text, start, start + 800)]
    if LEGAL_PREFIX.match(tail) or include_ip and IP_PREFIX.match(tail):
        return True
    stops = [m.start() for pattern in (ROLE_BOUNDARY, PARTICIPANT_END) if (m := _first_outside(pattern, tail))]
    recipient = next((m for m in re.finditer(r"\bк\s+", tail, re.I) if _outside_quotes(tail, m.start())), None)
    if recipient:
        stops.append(recipient.start())
    if stops:
        tail = tail[:min(stops)]
    sentence = _sentence_end(tail)
    if sentence:
        tail = tail[:sentence.start()]
    # Labelled valid company OGRN + explicit civil role supports legal type
    # without maintaining an exhaustive legal-form name list.
    ogrn, warning = _single_token(tail, r"ОГРН(?!ИП)", 13)
    name = re.split(r"\(|\bОГРН\b", tail, maxsplit=1, flags=re.I)[0].strip(" ,;:.\t\r\n")
    return bool(ogrn and not warning and validators.valid_ogrn(ogrn) and name
                and len(name) <= 512 and re.match(r"[А-ЯЁа-яё]", name) and not re.search(r"\b(?:представител\w*|управляющ\w*)\b", name, re.I))


def _participant_sections(text: str, *, claim_caption: bool = False):
    """Explicit civil roles remain participants, never inferred debtor roles."""
    found = []
    for marker in (() if claim_caption else CIVIL_ROLE.finditer(text)):
        if "\f" in marker[0] or not _outside_quotes(text, marker.start()):
            continue
        before = text[max(0, marker.start() - 100):marker.start()].rsplit("\f", 1)[-1]
        if re.search(r"(?:представител\w*|управляющ\w*)\s+$", before, re.I):
            continue
        start = marker.end()
        tail = text[start:_page_window_end(text, start, start + 800)]
        immediate_legal_form = bool(LEGAL_PREFIX.match(tail))
        explicit_label = ":" in marker.group(0)
        if (immediate_legal_form or explicit_label) and _role_tail_has_entity(text, start):
            found.append((start, marker.start(), start, _role_name(marker.group('role')), None))
        # Reverse roles must be explicit parenthetical labels immediately after
        # a bounded organization occurrence, not a later narrative mention.
        reverse = re.search(r"\(\s*(?:далее\s*[-–—]\s*)?$", before, re.I)
        if reverse:
            prefix_start = max(0, marker.start() - 650)
            prefix_start = max(prefix_start, text.rfind("\f", prefix_start, marker.start()) + 1)
            prefix = text[prefix_start:marker.start()]
            legal = [m for m in LEGAL_ANYWHERE.finditer(prefix) if _outside_quotes(prefix, m.start())]
            if legal:
                start = prefix_start + legal[-1].start()
                between = text[start:marker.start()]
                opening = marker.start() - len(before) + reverse.start()
                name_chunk = text[start:opening].rstrip()
                last_quote = max(name_chunk.rfind(mark) for mark in _QUOTE_PAIRS.values())
                trailing_prose = last_quote >= 0 and bool(name_chunk[last_quote + 1:].strip(" ,;"))
                if (not trailing_prose and not re.search(r"\b(?:кредитор\w*|представител\w*|управляющ\w*)\b", between, re.I)):
                    found.append((start, marker.start(), marker.end(), _role_name(marker.group('role')), marker.start() - len(before) + reverse.start()))
    claims = CLAIM_BY.finditer(text)
    if claim_caption:
        hearing = _HEARING.search(text, 0, 5500)
        findings = _FINDINGS.search(text, hearing.end(), 5500) if hearing else None
        claims = _REVIEW_CLAIM_BY.finditer(text, hearing.end(), findings.start()) if findings else iter(())
    for marker in claims:
        if "\f" in marker[0] or not _outside_quotes(text, marker.start()):
            continue
        if not claim_caption and _role_tail_has_entity(text, marker.end()):
            found.append((marker.end(), marker.start(), marker.end(), "plaintiff", None))
        # `к` identifies a defendant only inside this bounded explicit claim.
        tail = text[marker.end():_page_window_end(text, marker.end(), marker.end() + 1000)]
        if claim_caption:
            tail = tail[:findings.start() - marker.end()]
        sentence = _sentence_end(tail)
        if sentence:
            tail = tail[:sentence.start()]
        procedure = _first_outside(PARTICIPANT_END, tail)
        if procedure:
            tail = tail[:procedure.start()]
        recipients = re.finditer(r"\bк\s+", tail, re.I)
        if claim_caption:
            recipients = [
                match for match in recipients
                if _outside_quotes(tail, match.start()) and not _inside_operative_quote(tail[:match.start()])
                and tail.count("(", 0, match.start()) == tail.count(")", 0, match.start())
            ]
            if not procedure or len(recipients) != 1:
                continue
        for recipient in recipients:
            start = marker.end() + recipient.end()
            if _role_tail_has_entity(text, start, include_ip=claim_caption) and _outside_quotes(tail, recipient.start()):
                found.append((start, marker.end() + recipient.start(), start, "defendant", None))
    result, seen = [], set()
    for start, role_start, role_end, role, reverse_end in sorted(found):
        # A repeated narrative role may bind the same organization occurrence;
        # preserve one bundle and never combine fields across occurrences.
        if (start, role) in seen:
            continue
        seen.add((start, role))
        page_limit = _page_window_end(text, start, min(len(text), start + 800))
        limit = min(findings.start(), page_limit) if claim_caption else page_limit
        boundary = _first_outside(ROLE_BOUNDARY, text, start)
        if boundary:
            limit = min(limit, boundary.start())
        procedure = _first_outside(PARTICIPANT_END, text, start)
        if procedure:
            limit = min(limit, procedure.start())
        if reverse_end is not None:
            # Keep the identifying parenthesis and requisites after its role,
            # but stop before the next independent legal organization below.
            limit = page_limit
            boundary = _first_outside(ROLE_BOUNDARY, text, role_end)
            if boundary:
                limit = min(limit, boundary.start())
            if procedure:
                limit = min(limit, procedure.start())
        section = text[start:limit]
        sentence = _sentence_end(section)
        if sentence:
            limit = start + sentence.start()
            section = text[start:limit]
        if role == "plaintiff":
            # A claim's `к` switches ownership even when the defendant has no
            # recognized legal prefix (public agency, person, abbreviation).
            recipient = next((m for m in re.finditer(r"\bк\s+", section, re.I)
                              if _outside_quotes(section, m.start())), None)
            if recipient:
                limit = start + recipient.start()
                section = text[start:limit]
        legal = list(LEGAL_ANYWHERE.finditer(section))
        for another in legal[1:]:
            if _outside_quotes(section, another.start()):
                limit = start + another.start()
                section = text[start:limit]
                break
        # The reverse role marker is itself a name stop. It is retained in
        # section so subsequent IDs in the same parenthesis stay available.
        name_end = reverse_end - start if reverse_end is not None else _quoted_name_end(section)
        if section.strip():
            result.append((section.rstrip(" ,;:.\t\r\n"), start, limit == start + 800,
                           role, role_start, role_end, name_end))
    return result


def has_entity_participant(text: str) -> bool:
    return bool(_participant_sections(_clean(text)))


@dataclass
class EntityDebtorCard:
    entity_kind: Field = field(default_factory=Field)
    legal_name: Field = field(default_factory=Field)
    short_name: Field = field(default_factory=Field)
    legal_form: Field = field(default_factory=Field)
    debtor_name: Field = field(default_factory=Field)
    inn: Field = field(default_factory=Field)
    ogrn: Field = field(default_factory=Field)
    ogrnip: Field = field(default_factory=Field)
    kpp: Field = field(default_factory=Field)
    address: Field = field(default_factory=Field)
    address_kind: Field = field(default_factory=Field)
    case_number: Field = field(default_factory=Field)
    court: Field = field(default_factory=Field)
    doc_date: Field = field(default_factory=Field)
    doc_type: Field = field(default_factory=Field)
    review_suggestions: list[dict] = field(default_factory=list)
    review_suggestions_complete: bool = True
    applicant_evidence: dict | None = None
    appointment_evidence: dict | None = None
    raw_text: str = ""


def _corporate_requisites(
    details: str, *, allow_labeled_address: bool,
) -> tuple[str, str, tuple[int, int] | None, int] | None:
    """Validate owned identifiers and delimit any independently readable address."""
    address_label = _CORPORATE_ADDRESS_TAIL.search(details) if allow_labeled_address else None
    identity_end = address_label.start() if address_label else len(details)
    label = _CORPORATE_ID_LABEL.search(details)
    if (not label or not _CORPORATE_ID_LIST.fullmatch(details[label.start():identity_end])
            or ROLE_BOUNDARY.search(details) or LEGAL_ANYWHERE.search(details)):
        return None
    lead = details[:label.start()]
    postal_span = None
    if lead.strip():
        if not lead.rstrip().endswith(","):
            return None
        start = len(lead) - len(lead.lstrip())
        end = len(lead.rstrip(" ,\t\r\n"))
        raw_postal = lead[start:end]
        if not re.match(r"^\d{6}(?=[, \t\r\n])", raw_postal):
            return None
        postal = " ".join(raw_postal.split())
        address, _, warning = _scoped_address("адрес регистрации: " + postal)
        if address != postal or warning:
            return None
        # A distinct, stricter check governs which address reaches the form.
        # The corporate source provides no address type.
        parsed = _operative_postal_address("адрес регистрации: " + raw_postal)
        if parsed and not parsed[3] and parsed[0] == postal:
            postal_span = start, end
    identifiers = details[label.start():identity_end]
    inn, _ = _single_token(identifiers, "ИНН", 10)
    ogrn, _ = _single_token(identifiers, r"ОГРН(?!ИП)", 13)
    if not (inn and validators.valid_inn(inn) and ogrn and validators.valid_ogrn(ogrn)):
        return None
    details_end = len(details)
    if address_label:
        if lead.strip():
            return None
        postal_text = "адрес регистрации: " + details[address_label.end():]
        postal = _candidate_postal_address(postal_text)
        if not postal or postal[3] or _includes_non_geographic_name(postal_text, postal[2]):
            details_end = identity_end
    return inn, ogrn, postal_span, details_end


def _opening_company(tail, *, allow_labeled_address):
    form = LEGAL_PREFIX.match(tail)
    name_end = _quoted_name_end(tail) if form else None
    if not form or not name_end:
        return None
    name = tail[form.end():name_end].lstrip()
    if name[:1] not in _QUOTE_PAIRS or not re.search(r"[А-ЯЁа-яёA-Za-z0-9]", name[1:-1]):
        return None
    block = _CORPORATE_DETAILS.match(tail, name_end)
    if not block or not (requisites := _corporate_requisites(
        block["details"], allow_labeled_address=allow_labeled_address,
    )):
        return None
    return " ".join(tail[:name_end].casefold().split()), block, requisites


def _opening_applicant(text, *, allow_registered_name=False):
    text = text.lstrip()
    form = LEGAL_PREFIX.match(text)
    registered_name = None
    if form:
        end = _quoted_name_end(text)
        if not end or text[form.end():end].lstrip()[:1] not in _QUOTE_PAIRS:
            return None
    elif name := NAME_TRIPLE.match(text):
        end = name.end()
    elif allow_registered_name and (registered_name := _REGISTERED_APPLICANT_NAME.match(text)):
        end = registered_name.end()
    else:
        return None
    block = _CORPORATE_DETAILS.match(text, end)
    ids = {}
    if block:
        details = block["details"]
        if not (_SOLE_APPLICANT_INN.fullmatch(details)
                or ((form or registered_name) and _CORPORATE_ID_LIST.fullmatch(details))):
            return None
        lengths = {"ИНН": 10 if form or registered_name else 12, "ОГРН": 13, "КПП": 9}
        for field in _APPLICANT_REGISTRY_ID.finditer(details):
            label, value = field[1].upper(), field[2]
            if (label in ids or len(value) != lengths[label]
                    or (label == "ИНН" and not validators.valid_inn(value))
                    or (label == "ОГРН" and not validators.valid_ogrn(value))):
                return None
            ids[label] = value
    name = " ".join(text[:end].casefold().split())
    return name, ids, text[block.end() if block else end:]


def _caption_matches_opening_company(text, title, order, company, requisites):
    from .appointment_extract import _CASE_LINE, _DATE, _appointment_caption_dates, _date_value

    petition = _opening_applicant(order["petition"])
    if not petition:
        return False
    applicant, applicant_ids, reference = petition
    filed = None
    if reference.strip():
        dated = _DATED_PETITION_TAIL.fullmatch(reference)
        if not dated or not (filed := _date_value(_DATE.fullmatch(dated["date"]))):
            return False
    findings = _FINDINGS.search(text, title.end(), order.start())
    if not findings or len(_case_candidates(text)) != 1:
        return False
    header = text[title.end():findings.start()]
    applicants = list(re.finditer(r"\b(?:ознакомившись\s+с\s+заявлением|рассмотрев\s+заявление)\s+", header, re.I))
    targets = list(_CAPTION_COMPANY_TARGET.finditer(header))
    if len(applicants) != 1 or len(targets) != 1:
        return False
    intro, target = applicants[0], targets[0]
    if intro.end() > target.start() or not _outside_quotes(text, title.end() + intro.start()):
        return False
    caption = text[:title.end() + intro.start()]
    dockets = list(_CASE_LINE.finditer(caption))
    dates = list(_appointment_caption_dates(caption, title))
    if len(dockets) != 1 or len(dates) != 1 or dates != _date_candidates(caption):
        return False
    docket, = dockets
    (issued, date_start, date_end), = dates
    left = caption.rfind("\n", 0, docket.start()) + 1
    right = caption.find("\n", docket.end())
    prefix = caption[left:docket.start()]
    if left <= date_start < date_end <= docket.start():
        prefix = caption[left:date_start] + caption[date_end:docket.start()]
    suffix = caption[docket.end():right if right >= 0 else len(caption)]
    if (not _DETERMINATION_DATE_SUFFIX.fullmatch(prefix) or not _DETERMINATION_DATE_SUFFIX.fullmatch(suffix)
            or not _outside_quotes(caption, docket.start()) or not _outside_quotes(caption, date_start)
            or (filed and datetime.strptime(filed, "%d.%m.%Y") > datetime.strptime(issued, "%d.%m.%Y"))):
        return False
    source = _opening_applicant(header[intro.end():target.start()])
    named_company = _opening_company(header[target.end():], allow_labeled_address=True)
    return bool(source and source[0] == applicant and not source[2].strip()
                and all(source[1][label] == applicant_ids[label] for label in source[1].keys() & applicant_ids.keys())
                and named_company and named_company[0] == company and named_company[2][:2] == requisites[:2])


def _opening_debtor_section(text: str) -> tuple[str, int, tuple[int, int] | None] | None:
    """Read the named company in a current first-operative bankruptcy order."""
    if "возбудить" not in text.casefold():
        return None
    from .appointment_extract import _CASE_LINE, _operative
    page_end = _page_window_end(text, 0, len(text))
    title = _OTHER_ACT_TITLE.search(text, 0, min(page_end, 2000))
    if (not title or not title["determination"] or not _outside_quotes(text, title.start())
            or _DECISION_TITLE.search(text, 0, title.start())):
        return None
    heading = _operative(text)
    if (not heading or not title.end() <= heading.start() < page_end
            or _DETERMINATION_DATE_REFERENCE.search(text, 0, heading.start())
            or _APPEAL_ARGUMENT_INTRO.search(text, 0, heading.start())
            or _REPRODUCED_ORDER.search(text, title.end(), heading.start())):
        return None
    order = _OPENING_ORDER.match(text, heading.start(), page_end)
    if (not order or _OTHER_OPENING.search(text, order.end())
            or not _outside_quotes(text, order.start("opening"))
            or not _party_context_current(text, order.start())
            or len(_case_candidates(text[:order.start()])) != 1
            or not any(_outside_quotes(text, case.start())
                       for case in _CASE_LINE.finditer(text, 0, heading.start()))
            or _role_evidence(text).fio):
        return None
    if accepted := order["accepted"]:
        applicant = LEGAL_PREFIX.match(accepted)
        name_end = _quoted_name_end(accepted) if applicant else None
        if not applicant or not name_end or accepted[applicant.end():name_end].lstrip()[:1] not in _QUOTE_PAIRS:
            return None
        applicant_block = _CORPORATE_DETAILS.match(accepted, name_end)
        if not _ACCEPTED_PETITION_TAIL.fullmatch(accepted[(applicant_block.end() if applicant_block else name_end):]):
            return None
    start = order.end()
    tail = text[start:_page_window_end(text, start, start + 550)]
    company = _opening_company(tail, allow_labeled_address=bool(order["petition"]))
    if not company:
        return None
    name, block, requisites = company
    if order["petition"] and not _caption_matches_opening_company(text, title, order, name, requisites):
        return None
    address_span = None
    if requisites[2]:
        begin, end = requisites[2]
        address_span = block.start("details") + begin, block.start("details") + end
    details_end = block.start("details") + requisites[3]
    return tail[:details_end], start, address_span


def _company_acceptance_target(text, start, end, *, opening=False):
    if opening:
        subject = _OTHER_OPENING.match(text, start, end)
        if not subject:
            return None
    else:
        subjects = list(_ACCEPTANCE_SUBJECT.finditer(text, start, min(end, start + 650)))
        if len(subjects) != 1:
            return None
        subject, = subjects
        lead = text[start:subject.start()]
        if _sentence_end(lead) or any(_outside_quotes(lead, marker.start()) for marker in _OTHER_REQUEST.finditer(lead)):
            return None
    tail = text[subject.end():min(end, subject.end() + 450)]
    form = LEGAL_PREFIX.match(tail)
    if not form:
        return None
    if opening:
        details = _CORPORATE_DETAILS.search(tail, form.end())
        if not details or not re.match(r"[ \t\r\n]*[.;]", tail[details.end():]):
            return None
        before = tail[:details.end()]
    else:
        predicate = _BANKRUPTCY_PREDICATE.search(tail)
        if not predicate:
            return None
        before = tail[:predicate.start()]
    block = next((
        match for match in _CORPORATE_DETAILS.finditer(before, form.end())
        if not before[match.end():].strip() and _CORPORATE_ID_LABEL.search(match["details"])
    ), None)
    name = before[:block.start() if block else len(before)].rstrip()
    quoted = name[form.end():].lstrip()
    marks = "".join(_QUOTE_MARK.findall(quoted))
    if not quoted or quoted[0] not in _QUOTE_PAIRS or not re.search(r"[А-ЯЁа-яёA-Za-z0-9]", quoted[1:-1]) or (
        _quoted_name_end(quoted) != len(quoted) and not (marks == '««»' and quoted.endswith('»'))
    ):
        return None
    return subject, name, form, block, marks == '««»'


def _accepted_company_evidence(text, variant):
    from .appointment_extract import (
        _appointment_caption_dates, _DATE, _date_value, _direct_act_context, _filed_with_court,
        _findings_caption_cases, _operative,
    )

    first_page = _page_window_end(text, 0, len(text))
    if "огрн" not in text[:min(first_page, 6000)].casefold():
        return None
    title = _OTHER_ACT_TITLE.search(text, 0, min(first_page, 1600))
    order = _operative(text)
    if (not title or not title["determination"] or not order or not title.end() <= order.start()
            or _OTHER_ACT_TITLE.search(text, title.end(), order.start())
            or _DECISION_TITLE.search(text, 0, order.start())
            or _APPEAL_ARGUMENT_INTRO.search(text, 0, order.start())
            or _REPRODUCED_ORDER.search(text, 0, order.start())):
        return None
    findings = _FINDINGS.search(text, title.end(), first_page)
    intro = _ACCEPTANCE_CAPTION.search(text, title.end(), findings.start()) if findings else None
    acceptance = _ACCEPTANCE_ORDER.match(text, order.end())
    opening = _OPENING_ORDER.match(text, order.start(), first_page) if not acceptance else None
    if not intro or (not acceptance and not (opening and opening["petition"])) or (acceptance and '\f' in acceptance[0]):
        return None
    header = text[:intro.start()]
    cases = _findings_caption_cases(header)
    if len(cases) != 1 or _case_candidates(text) != cases:
        return None
    caption = _company_acceptance_target(text, intro.end(), findings.start())
    disposition_start = opening.start("opening") if opening else acceptance.end()
    order_end = _page_window_end(text, order.start(), len(text))
    if next_item := _NEXT_ORDER_ITEM.search(text, disposition_start, order_end):
        order_end = next_item.start()
    applicant_start = opening.start("petition") if opening else acceptance.end()
    if (_CONTRARY_ACCEPTANCE.search(text, applicant_start, order_end)
            or opening and _OTHER_OPENING.search(text, opening.end())):
        return None
    disposition = _company_acceptance_target(text, disposition_start, order_end, opening=bool(opening))
    if not caption or not disposition:
        return None
    subject, name, form, block, malformed = caption
    order_subject, ordered_name, _, order_block, order_malformed = disposition
    def comparable_name(raw):
        if opening:
            raw = re.sub(r"(?<=[А-ЯЁа-яёA-Za-z])(-)[ \t]*\r?\n[ \t]*(?=[А-ЯЁа-яёA-Za-z])", r"\1", raw)
        return " ".join(raw.split())

    identity = comparable_name(name).casefold()
    if (not block or identity != comparable_name(ordered_name).casefold()
            or opening and not (order_block and malformed and order_malformed)):
        return None
    requisites = _corporate_requisites(block["details"], allow_labeled_address=True)
    if not requisites:
        return None
    inn, ogrn, _, _ = requisites
    if order_block:
        confirmed = _corporate_requisites(order_block["details"], allow_labeled_address=True)
        if not confirmed or confirmed[:2] != requisites[:2]:
            return None
    applicant_ranges = [(intro.end(), subject.start()), (applicant_start, order_subject.start())]
    if opening:
        dates = list(_appointment_caption_dates(header, title))
        caption_applicant = _opening_applicant(text[intro.end():subject.start()], allow_registered_name=True)
        order_applicant = _opening_applicant(opening["petition"], allow_registered_name=True)
        if len(dates) != 1 or not caption_applicant or not order_applicant:
            return None
        caption_name, caption_ids, caption_tail = caption_applicant
        order_name, order_ids, order_tail = order_applicant
        if (caption_tail.strip() or re.sub(r"№ +", "№", caption_name) != re.sub(r"№ +", "№", order_name)
                or not {"ИНН", "ОГРН"} <= caption_ids.keys() or caption_ids != order_ids):
            return None
        if order_tail.strip():
            filed = _DATED_PETITION_TAIL.fullmatch(order_tail)
            filing_date = _date_value(_DATE.fullmatch(filed["date"])) if filed else None
            if not filing_date or datetime.strptime(filing_date, "%d.%m.%Y") > datetime.strptime(dates[0][0], "%d.%m.%Y"):
                return None
    contexts = [intro.start(), subject.start(), order.start(), order_subject.start()]
    quote_check = text
    if malformed and order_malformed:
        # Preserve source offsets and unrelated quotes. A literal repetition in
        # the court's opening filing sentence can carry the same missing closer.
        openers = [subject.end() + name.index('«'), order_subject.end() + ordered_name.index('«')]
        if (filing := _CORPORATE_FILING.search(text, findings.end(), first_page)) and _filed_with_court(
            text[findings.end():filing.start()]
        ):
            repeated = _company_acceptance_target(text, filing.end(), first_page)
            if repeated and repeated[4] and comparable_name(repeated[1]).casefold() == identity:
                if repeated[3]:
                    repeated_ids = _corporate_requisites(repeated[3]["details"], allow_labeled_address=True)
                    if not repeated_ids or repeated_ids[:2] != requisites[:2]:
                        return None
                openers.append(repeated[0].end() + repeated[1].index('«'))
                contexts.append(filing.start())
                applicant_ranges.append((filing.end(), repeated[0].start()))
        quote_chars = list(text)
        for opener in openers:
            quote_chars[opener] = ' '
        quote_check = "".join(quote_chars)
    if any(not _outside_quotes(quote_check, pos, across_pages=True)
           or not _party_context_current(quote_check, pos) for pos in contexts):
        return None
    if opening:
        petition_text = quote_check[slice(*opening.span("petition"))]
        if (not _direct_act_context(quote_check, order_end)
                or any(_outside_quotes(petition_text, marker.start())
                       for marker in _OTHER_REQUEST.finditer(petition_text))):
            return None
    for left, right in applicant_ranges:
        lead = quote_check[left:right]
        if (_identifier_span(lead, left, "ИНН", inn, 10, variant, text)
                or _identifier_span(lead, left, "ОГРН", ogrn, 13, variant, text)):
            return None
    start = subject.end()
    details = block["details"]
    details_start = start + block.start("details")
    warning = "Сверьте наименование и реквизиты должника в заявлении с оригиналом"
    legal_form = form[0].strip()
    legal_form_span = _literal_span(name, start, legal_form, variant, text)
    fields = {
        "entity_kind": _field("legal_entity", warning, ENTITY_CANDIDATE_SOURCE, legal_form_span),
        "legal_form": _field(legal_form, warning, ENTITY_CANDIDATE_SOURCE, legal_form_span),
        "legal_name": _field(comparable_name(name), warning, ENTITY_CANDIDATE_SOURCE,
                             _literal_span(name, start, name, variant, text)),
        "inn": _field(inn, warning, ENTITY_CANDIDATE_SOURCE,
                      _identifier_span(details, details_start, "ИНН", inn, 10, variant, text)),
        "ogrn": _field(ogrn, warning, ENTITY_CANDIDATE_SOURCE,
                       _identifier_span(details, details_start, "ОГРН", ogrn, 13, variant, text)),
    }
    return next(iter(cases)), fields, quote_check


def review_company_acceptance(variants):
    evidence = [_accepted_company_evidence(_clean(text), index) for index, text in enumerate(variants)]
    if not all(evidence) or len({
        (docket, fields["legal_name"].value, fields["inn"].value, fields["ogrn"].value)
        for docket, fields, _ in evidence
    }) != 1:
        return None
    docket, fields, _ = evidence[0]
    card = parse_entity(variants)
    if (card.case_number.value != docket or card.case_number.warning
            or any(getattr(card, attr).value for attr in ("legal_name", "debtor_name", "inn", "ogrn", "ogrnip", "address", "kpp"))):
        return None
    for attr, item in fields.items():
        setattr(card, attr, item)
    return card


def _corporate_name_key(name):
    form = LEGAL_PREFIX.match(name)
    if not form or _quoted_name_end(name) != len(name):
        return None
    title = " ".join(name[form.end():].casefold().split())
    kind = " ".join(form[0].casefold().split())
    if kind == "ооо" or kind.endswith("с ограниченной ответственностью"):
        kind = "ооо"
    return kind, title


def _company_registry_fields(text, variant, details, offset, inn, ogrn, warning):
    fields = {
        key: _field(value, warning, ENTITY_CANDIDATE_SOURCE,
                    _identifier_span(details, offset, label, value, length, variant, text))
        for key, label, value, length in (("inn", "ИНН", inn, 10), ("ogrn", "ОГРН", ogrn, 13))
    }
    return fields if all(field.source_start is not None for field in fields.values()) else None


def _judicial_order_company_subject(text: str, offset: int, end: int, suffix):
    tail = text[offset:end]
    quoted_start = next((index for index, character in enumerate(tail[:320]) if character in _QUOTE_PAIRS), None)
    if quoted_start is None:
        return None
    prefix = tail[:quoted_start].strip()
    name_end = _quoted_name_end(tail[:430])
    block = _CORPORATE_DETAILS.match(tail, name_end) if name_end else None
    trailing = suffix.match(tail, block.end()) if block else None
    if not trailing:
        return None
    title = " ".join(tail[quoted_start + 1:name_end - 1].casefold().split())
    raw_name = tail[:name_end]
    if LEGAL_PREFIX.fullmatch(prefix) and (known_form := _corporate_name_key(raw_name)):
        form = known_form[0]
    elif _JUDICIAL_ORDER_ADDITIONAL_LEGAL_FORM.fullmatch(prefix):
        form = "товарищество " + " ".join(prefix.casefold().split()[1:])
    else:
        return None
    details = block['details']
    if any(pattern.search(details) for pattern in (
        ROLE_BOUNDARY, _JUDICIAL_ORDER_REPRESENTATION, LEGAL_ANYWHERE, _JUDICIAL_ORDER_ADDITIONAL_LEGAL_FORM, _QUOTE_MARK,
    )):
        return None
    inn, inn_warning = _single_token(details, "ИНН", 10)
    ogrn, ogrn_warning = _single_token(details, r"ОГРН(?!ИП)", 13)
    if not title or inn_warning or ogrn_warning or not inn or not ogrn:
        return None
    if not validators.valid_inn(inn) or not validators.valid_ogrn(ogrn):
        return None
    return (form, title, inn, ogrn), raw_name, block, offset, offset + trailing.end()


def review_judicial_order_company(card, text: str, opening_end: int) -> EntityDebtorCard | None:
    """Offer a corporation for review when both parts of the order name it."""
    normalized = _clean(text)
    result_start = len(_clean(text[:opening_end]))
    title_end = len(_clean(text[:card.doc_type.source_end]))
    page_end = _page_window_end(normalized, 0, len(normalized))
    roles = [role for role in _JUDICIAL_ORDER_DEBTOR.finditer(normalized, title_end, result_start)
             if _outside_quotes(normalized, role.start()) and _party_context_current(normalized, role.start())]
    recovery = _JUDICIAL_ORDER_RECOVERY.match(normalized, result_start, page_end)
    if len(roles) != 1 or not recovery:
        return None
    role = roles[0]
    opening = _judicial_order_company_subject(normalized, role.end(), result_start, _JUDICIAL_ORDER_REQUEST)
    result = _judicial_order_company_subject(normalized, recovery.end(), page_end, _JUDICIAL_ORDER_BENEFICIARY)
    if not opening or not result or opening[0] != result[0]:
        return None
    (_, _, inn, ogrn), raw_name, details, offset, _ = opening
    beneficiary_start = result[-1]
    claimant_sections = (normalized[title_end:role.start()], normalized[beneficiary_start:min(page_end, beneficiary_start + 800)])
    number_pattern = "|".join(r"\s*".join(number) for number in (inn, ogrn))
    reused_number = re.compile(rf"(?<!\d)(?:{number_pattern})(?!\d)")
    if any(reused_number.search(section) for section in claimant_sections):
        return None
    warning = "Сверьте наименование и реквизиты должника в судебном приказе"
    fields = _company_registry_fields(normalized, 0, details['details'], offset + details.start('details'),
                                      inn, ogrn, warning)
    if not fields:
        return None
    location = _literal_span(raw_name, role.end(), raw_name, 0, normalized)
    fields['entity_kind'] = _field("legal_entity", warning, ENTITY_CANDIDATE_SOURCE, location)
    fields['legal_name'] = _field(" ".join(raw_name.split()), warning, ENTITY_CANDIDATE_SOURCE, location)
    suggestion = {"kind": "entity_candidate", "warning": warning,
                  "copyable_fields": ["legal_name", "inn", "ogrn"],
                  "fields": {name: asdict(value) for name, value in fields.items()}}
    return EntityDebtorCard(
        **fields, case_number=card.case_number, court=card.court, doc_type=card.doc_type, doc_date=card.doc_date,
        raw_text=card.raw_text, review_suggestions=[suggestion],
    )


def _company_alias_conflicts(text, start, end, entity_key, current):
    for role in REVERSE_DEBTOR_ROLE.finditer(text, start, end):
        if not role[0].endswith(',') or not current(role):
            continue
        alias = text[role.end():end].lstrip()
        if LEGAL_PREFIX.match(alias) and (
            (name_end := _quoted_name_end(alias)) is None or _corporate_name_key(alias[:name_end]) != entity_key
        ):
            return True
    return False


def _company_decision_requisites(text, variant, docket, entity_key):
    from .appointment_extract import _direct_act_context, _decision_quote_scope, _operative

    if not _decision_full_text_date(text, docket) or _case_candidates(text) != {docket}:
        return None
    heading = _operative(text)
    if not heading or not re.match(r"[ \t]*р[ \t]*е[ \t]*ш", heading[0], re.I):
        return None
    quote_scope = _decision_quote_scope(text, heading.end())
    if not _direct_act_context(quote_scope, heading.end()) or not _party_context_current(quote_scope, heading.start()):
        return None
    first_page = _page_window_end(text, 0, len(text))
    findings = _FINDINGS.search(text, 0, first_page)
    if not findings or findings.start() >= heading.start():
        return None

    def current(lead):
        return (_outside_quotes(quote_scope, lead.start(), across_pages=True)
                and _party_context_current(quote_scope, lead.start()))

    orders = [lead for lead in _DECISION_RECOGNITION_ORDER.finditer(text, heading.end()) if current(lead)]
    if (len(orders) != 1 or not re.fullmatch(r"[ \t\r\n]*", text[heading.end():orders[0].start()])
            or any(current(lead) for lead in _CORPORATE_COMPETING_DISPOSITION.finditer(text, orders[0].end()))):
        return None
    order = orders[0]
    caption_offsets = [lead.end() for lead in _ACCEPTANCE_SUBJECT.finditer(text, 0, findings.start())
                       if current(lead) and LEGAL_PREFIX.match(text[lead.end():findings.start()])]
    if len(caption_offsets) != 1 or _company_alias_conflicts(text, findings.end(), first_page, entity_key, current):
        return None
    identities = []
    for offset, stop, end_pattern in (
        (caption_offsets[0], findings.start(), _CORPORATE_BANKRUPTCY_SUBJECT),
        (order.end(), _page_window_end(text, order.end(), len(text)), _CORPORATE_BANKRUPTCY_DISPOSITION),
    ):
        clause = text[offset:stop]
        company = _opening_company(clause, allow_labeled_address=True)
        if not company or not end_pattern.match(clause, company[1].end()):
            return None
        name, block, (inn, ogrn, _, _) = company
        if _corporate_name_key(name) != entity_key:
            return None
        identities.append((inn, ogrn))
    if identities[0] != identities[1]:
        return None
    return _company_registry_fields(text, variant, block["details"], offset + block.start("details"), inn, ogrn,
                                    "Сверьте реквизиты должника по резолютивной части решения")


def _company_supervision_requisites(text, variant, docket, entity_key):
    from .appointment_extract import _operative, _REPORTED_DRAFT_ACT, _REPORTS_PREVIOUS_ACT

    title = _OTHER_ACT_TITLE.search(text, 0, 550)
    if not title or not title["determination"] or _case_candidates(text) != {docket}:
        return None
    printed = _printed_issue_caption(text, docket)
    date_line = text.rfind("\n", 0, printed[1]) + 1 if printed else None
    if not printed or not _DETERMINATION_SUPERVISION_SUBTITLE.fullmatch(text, title.end(), date_line):
        return None
    heading = _operative(text)
    first_page = _page_window_end(text, 0, len(text))
    findings = _FINDINGS.search(text, title.end(), first_page)
    if (not heading or not re.match(r"[ \t]*[о0][ \t]*п[ \t]*р", heading[0], re.I)
            or not findings or findings.end() >= heading.start()
            or not _outside_quotes(text, heading.start()) or _inside_operative_quote(text[:heading.start()])
            or not _party_context_current(text, heading.start())
            or any(pattern.search(text, 0, heading.start()) for pattern in (
                _CAPTION_REPORT, _COPIED_ACT_INTRO, _APPEAL_ARGUMENT_INTRO,
                _REPRODUCED_ORDER, _REPORTED_DRAFT_ACT, _REPORTS_PREVIOUS_ACT,
            ))):
        return None

    # A complete quotation can span physical pages. Orphaned citation marks
    # in the narrative cannot supply the positive identity below: both the
    # named caption and explicit debtor statement must read on page one.
    stack = []
    for mark in _QUOTE_MARK.finditer(text):
        if stack and mark[0] == stack[-1][1]:
            start, _ = stack.pop()
            if start < heading.start() < mark.start():
                return None
        elif mark[0] in _QUOTE_PAIRS:
            stack.append((mark.start(), _QUOTE_PAIRS[mark[0]]))

    def current(lead):
        return _outside_quotes(text, lead.start()) and _party_context_current(text, lead.start())

    caption = [lead for lead in _ACCEPTANCE_SUBJECT.finditer(text, printed[2], findings.start())
               if current(lead) and LEGAL_PREFIX.match(text[lead.end():findings.start()])]
    filings = [lead for lead in _SUPERVISION_FILING.finditer(text, findings.end(), first_page)
               if current(lead) and LEGAL_PREFIX.match(text[lead.end():first_page])]
    orders = [lead for lead in _SUPERVISION_ORDER.finditer(text, heading.end()) if current(lead)]
    page_end = _page_window_end(text, heading.end(), len(text))
    if (len(caption) != 1 or len(filings) != 1 or len(orders) != 1 or orders[0].start() >= page_end
            or _SUPERVISION_REFUSAL.search(text, heading.end())
            or any(LEGAL_PREFIX.match(text[lead.end():]) for lead in _SUPERVISION_RECOGNITION.finditer(text, heading.end()))
            or _company_alias_conflicts(text, findings.end(), first_page, entity_key, current)):
        return None
    filed = text[filings[0].end():first_page]
    filed_end = _quoted_name_end(filed)
    role_tail = filed[filed_end:].lstrip() if filed_end else ""
    role = REVERSE_DEBTOR_ROLE.match(role_tail)
    if not role or _corporate_name_key(filed[:filed_end]) != entity_key:
        return None
    if role[0].endswith(','):
        alias = role_tail[role.end():].lstrip()
        alias_end = _quoted_name_end(alias)
        if not alias_end or not alias[alias_end:].lstrip().startswith(')') or _corporate_name_key(alias[:alias_end]) != entity_key:
            return None
    order_line = text.rfind("\n", heading.end(), orders[0].start()) + 1
    if not re.fullmatch(r"[ \t]*(?:\d{1,2}[.)][ \t]+)?", text[order_line:orders[0].start()]):
        return None
    caption_tail = text[caption[0].end():findings.start()]
    order_tail = text[orders[0].end():page_end]
    primary = _opening_company(caption_tail, allow_labeled_address=True)
    operative = _opening_company(order_tail, allow_labeled_address=True)
    if (not primary or not _CORPORATE_BANKRUPTCY_SUBJECT.match(caption_tail, primary[1].end())
            or not operative or not _CORPORATE_SUPERVISION.match(order_tail, operative[1].end())
            or _corporate_name_key(primary[0]) != entity_key or _corporate_name_key(operative[0]) != entity_key
            or primary[2][:2] != operative[2][:2]):
        return None
    block = primary[1]
    return _company_registry_fields(text, variant, block["details"], caption[0].end() + block.start("details"),
                                    *primary[2][:2], "Сверьте реквизиты должника в определении о введении наблюдения")


def _complete_company_requisites(variants, card, party_readings):
    if (card.entity_kind.value != "legal_entity" or card.entity_kind.warning or card.legal_name.warning
            or not card.case_number.value or card.case_number.warning or (card.inn.value and card.ogrn.value)):
        return
    entity_key = _corporate_name_key(card.legal_name.value or "")
    if not entity_key:
        return
    readings = [(_company_decision_requisites(text, index, card.case_number.value, entity_key)
                 or _company_supervision_requisites(text, index, card.case_number.value, entity_key))
                for index, text in enumerate(variants)]
    if not all(readings) or len({(fields["inn"].value, fields["ogrn"].value) for fields in readings}) != 1:
        return
    first = readings[0]
    if any(inn not in (None, first["inn"].value) or extra.get("ogrn") not in (None, first["ogrn"].value)
           or extra.get("inn_warning") or extra.get("ogrn_warning") for _, _, inn, _, extra in party_readings):
        return
    for key, field in first.items():
        if not getattr(card, key).value:
            setattr(card, key, field)


def _decision_entrepreneur_evidence(text, variant):
    from .appointment_extract import _direct_act_context, _decision_quote_scope, _operative

    cases = _case_candidates(text)
    if len(cases) != 1 or not _decision_full_text_date(text, next(iter(cases))):
        return None
    heading = _operative(text)
    if not heading or not re.match(r"[ \t]*р[ \t]*е[ \t]*ш", heading[0], re.I):
        return None
    quote_scope = _decision_quote_scope(text, heading.end())
    if not _direct_act_context(quote_scope, heading.end()) or not _party_context_current(quote_scope, heading.start()):
        return None
    first_page = _page_window_end(text, 0, len(text))
    findings = _FINDINGS.search(text, 0, first_page)
    if not findings or findings.start() >= heading.start():
        return None
    def current_leads(pattern, left, right):
        return (lead for lead in pattern.finditer(text, left, right)
                if _outside_quotes(quote_scope, lead.start(), across_pages=True)
                and _party_context_current(quote_scope, lead.start()))

    orders = [lead for lead in current_leads(_DECISION_RECOGNITION_ORDER, heading.end(), len(text))
              if _DECISION_PERSON_PREFIX.match(text, lead.end())]
    if len(orders) != 1:
        return None
    subjects = []
    for leads, right in ((current_leads(_CAPTION_IP_TARGET, 0, findings.start()), findings.start()), (orders, len(text))):
        matches = [subject for lead in leads
                   if (subject := _DECISION_IP_SUBJECT.match(text, lead.end(), right))]
        if len(matches) != 1:
            return None
        subjects.append(matches[0])

    identities = []
    uncertain_name = False
    for subject in subjects:
        name = NAME_TRIPLE.fullmatch(subject['name'])
        reviewed = morph.review_person_triplet(name.groups()) if name else None
        details = subject['details']
        left, right = subject.span('details')
        inn, _ = _single_token(details, 'ИНН', 12)
        ogrnip, _ = _single_token(details, 'ОГРНИП', 15)
        if (not reviewed or not inn or not validators.valid_inn(inn)
                or not ogrnip or not validators.valid_ogrnip(ogrnip)
                or not _IP_DECISION_REQUISITES.fullmatch(details)
                or (subject['gender'].casefold() == 'ой') != reviewed.parts[2].casefold().endswith('а')
                or _personal_section_end(text, left, right, after_name=True) != right
                or _FOREIGN_BIOGRAPHY_PERSON.search(details)):
            return None
        uncertain_name |= reviewed.uncertain
        identities.append((reviewed.parts, inn, ogrnip, " ".join(subject['name'].casefold().split())))
    if identities[0][:3] != identities[1][:3] or (uncertain_name and identities[0][3] != identities[1][3]):
        return None
    name, inn, ogrnip, _ = identities[1]
    for lead in current_leads(_DECISION_PROCEDURE_ORDER, heading.end(), len(text)):
        if prefix := _DECISION_PERSON_PREFIX.match(text, lead.end()):
            related = NAME_TRIPLE.match(text, prefix.end())
            compared = morph.review_person_triplet(related.groups()) if related else None
            if not compared or compared.parts != name:
                return None
    chosen = subjects[1]
    position = chosen.start()
    details, details_start = chosen['details'], chosen.start('details')
    warning = "Сверьте реквизиты ИП по резолютивной части решения"
    fields = {
        "entity_kind": _field("sole_proprietor", warning, ENTITY_CANDIDATE_SOURCE,
                              _literal_span(chosen[0], position, chosen['form'], variant, text)),
        "debtor_name": _field(" ".join(name), "Сверьте ФИО ИП в именительном падеже" if uncertain_name else warning,
                              ENTITY_CANDIDATE_SOURCE,
                              _literal_span(chosen[0], position, chosen['name'], variant, text)),
        "inn": _field(inn, warning, ENTITY_CANDIDATE_SOURCE,
                      _identifier_span(details, details_start, 'ИНН', inn, 12, variant, text)),
        "ogrnip": _field(ogrnip, warning, ENTITY_CANDIDATE_SOURCE,
                         _identifier_span(details, details_start, 'ОГРНИП', ogrnip, 15, variant, text)),
    }
    return next(iter(cases)), fields


def review_entrepreneur_decision(variants):
    evidence = [_decision_entrepreneur_evidence(_clean(text), index) for index, text in enumerate(variants)]
    if not all(evidence) or len({
        (docket, fields["debtor_name"].value, fields["inn"].value, fields["ogrnip"].value)
        for docket, fields in evidence
    }) != 1:
        return None
    docket, fields = evidence[0]
    card = parse_entity(variants)
    if (card.case_number.value != docket or card.case_number.warning
            or any(getattr(card, attr).value for attr in ("entity_kind", "legal_name", "debtor_name", "inn", "ogrn", "ogrnip", "address"))):
        return None
    for attr, item in fields.items():
        setattr(card, attr, item)
    return card


def _debtor_sections_with_offsets_and_truncation(
    text: str, *, allow_opening: bool = True,
) -> list[tuple[str, int, bool, tuple[int, int] | None]]:
    sections: list[tuple[str, int, bool, tuple[int, int] | None]] = []
    for marker in re.finditer(r"\bдолжник(?:а|у|ом|е|и|ов|ами|ах)?\b\s*[:—-]?", text, re.I):
        if ("\f" in marker[0] or not _outside_quotes(text, marker.start())
                or not _party_context_current(text, marker.start())):
            continue
        prefix = text[max(0, marker.start() - 100):marker.start()].rsplit("\f", 1)[-1]
        if re.search(
            r"(?:представител\w*|управляющ\w*|кредитор\w*|заявител\w*)"
            r"(?:\s+[а-яё]+){0,2}[\s-]+$",
            prefix,
            re.I,
        ):
            continue
        start = marker.end()
        section_limit = start + 800
        end = _entity_section_end(text, start, min(len(text), section_limit))
        truncated = end == section_limit and end < len(text) and text[end] != "\f"
        raw_section = text[start:end]
        leading = len(raw_section) - len(raw_section.lstrip(" :—-\t\r\n"))
        section = raw_section.strip(" :—-\t\r\n")
        if section:
            sections.append((section, start + leading, truncated, None))
    # Some court acts identify an organization before a parenthetical debtor
    # role: "ООО «... » (далее — должник)". The exact role is explicit evidence;
    # later OCR disagreement can still limit the result to a review candidate.
    for marker in REVERSE_DEBTOR_ROLE.finditer(text):
        if ("\f" in marker[0] or not _outside_quotes(text, marker.start())
                or not _party_context_current(text, marker.start())):
            continue
        window_start = max(0, marker.start() - 650)
        window_start = max(window_start, text.rfind("\f", window_start, marker.start()) + 1)
        prefix = text[window_start:marker.start()]
        # A legal form inside a quoted name belongs to that name, not to a
        # second debtor. Keep the outer legal form in nested corporate titles.
        legal = [match for match in LEGAL_ANYWHERE.finditer(prefix)
                 if _outside_quotes(prefix, match.start())]
        if not legal:
            continue
        nearest = legal[-1]
        if marker.start() - (window_start + nearest.start()) > 600:
            continue
        between = text[window_start + nearest.end():marker.start()]
        if re.search(r"\b(?:представител\w*|кредитор\w*|заявител\w*)\b", between, re.I):
            continue
        start = window_start + nearest.start()
        if any(offset <= start < offset + len(section) for section, offset, _, _ in sections):
            continue
        end = _entity_section_end(text, marker.end(), min(len(text), start + 800))
        raw_section = text[start:end]
        section = raw_section.strip(" :—-\t\r\n")
        if section:
            sections.append((section, start, end == start + 800 and end < len(text) and text[end] != "\f", None))
    if allow_opening and not any(
        LEGAL_PREFIX.match(section) or IP_PREFIX.match(section) or PERSON_PREFIX.match(section)
        or NAME_TRIPLE.match(section)
        for section, _, _, _ in sections
    ):
        if opening := _opening_debtor_section(text):
            section, offset, address_span = opening
            sections.append((section, offset, False, address_span))
    return sections


def _debtor_sections_with_offsets(text: str) -> list[tuple[str, int]]:
    return [
        (section, offset)
        for section, offset, _, _ in _debtor_sections_with_offsets_and_truncation(text)
    ]


def _debtor_sections(text: str) -> list[str]:
    return [section for section, _offset in _debtor_sections_with_offsets(text)]


def detect_entity_kind(text: str) -> str | None:
    """Return a kind only when one explicit legal/IP prefix is in debtor context."""
    kinds: set[str] = set()
    for section in _debtor_sections(_clean(text)):
        if IP_PREFIX.match(section):
            kinds.add("sole_proprietor")
        elif LEGAL_PREFIX.match(section):
            kinds.add("legal_entity")
        elif PERSON_PREFIX.match(section):
            kinds.add("person")
    return next(iter(kinds)) if len(kinds) == 1 else None


def has_explicit_entity_marker(text: str, *, allow_opening: bool = True) -> bool:
    return any(
        IP_PREFIX.match(section) or LEGAL_PREFIX.match(section)
        for section, _, _, _ in _debtor_sections_with_offsets_and_truncation(_clean(text), allow_opening=allow_opening)
    )


def _field(
    value: str | None,
    warning: str | None = None,
    source: str = ENTITY_ROLE_SOURCE,
    location: tuple[int, int, int, str, int | None] | None = None,
) -> Field:
    variant, start, end, excerpt, page = location or (None, None, None, None, None)
    return Field(value, 0.65 if value else 0.0, source if value else "not_found", warning,
                 variant, start, end, excerpt, page)


def _literal_span(
    section: str, section_start: int, value: str | None, variant: int, source_text: str,
):
    if not value:
        return None
    # OCR whitespace is normalized by _clean; retain exact offsets in that text.
    start = section.find(value)
    end = start + len(value)
    if start < 0:
        # A legal name may wrap across OCR lines. Its displayed value uses
        # spaces, while the source span still covers the original line break.
        pattern = re.compile(r"\s+".join(re.escape(part) for part in value.split()))
        match = pattern.search(section)
        if match is None:
            return None
        start, end = match.span()
    absolute_start = section_start + start
    absolute_end = section_start + end
    return (
        variant, absolute_start, absolute_end,
        section[max(0, start - 50):min(len(section), end + 50)],
        _source_page_at(source_text, absolute_start),
    )


def _identifier_span(section: str, section_start: int, label: str, value: str | None,
                     length: int, variant: int, source_text: str):
    if not value:
        return None
    for match in re.finditer(
        rf"\b{label}\s*[:№-]?\s*([\d\s]{{{length},{length + 5}}})", section, re.I,
    ):
        if _outside_quotes(section, match.start()) and validators.digits(match.group(1)) == value:
            start, end = match.span(1)
            excerpt = section[max(0, start - 50):min(len(section), end + 50)]
            absolute_start = section_start + start
            return (
                variant, absolute_start, section_start + end, excerpt,
                _source_page_at(source_text, absolute_start),
            )
    return None


def _single_token(section: str, label: str, length: int) -> tuple[str | None, str | None]:
    values = {
        validators.digits(match.group(1))
        for match in re.finditer(rf"\b{label}\s*[:№-]?\s*([\d\s]{{{length},{length + 5}}})", section, re.I)
        if _outside_quotes(section, match.start())
    }
    values.discard("")
    if not values:
        return None, None
    exact = {value for value in values if len(value) == length}
    if len(exact) == 1 and len(values) == 1:
        return next(iter(exact)), None
    return None, "Реквизит неоднозначен или имеет неверную длину"


def _section_candidate(section: str, section_start: int, section_truncated: bool,
                       variant_index: int, text: str, name_end: int | None = None,
                       generic_legal: bool = False, *, opening_address: tuple[int, int] | None = None):
    if IP_PREFIX.match(section):
        kind = "sole_proprietor"
        rest = IP_PREFIX.sub("", section, count=1)
        # The entrepreneur's name must follow its type marker. A later
        # narrative person cannot repair a missing debtor identity.
        name_match = FIO.match(rest.lstrip(" :—–-\t\r\n"))
        name = name_match.group(0) if name_match else None
    elif LEGAL_PREFIX.match(section) or generic_legal:
        kind = "legal_entity"
        name_stops = [match.start() for pattern in (STOP, SHORT_NAME, REPRESENTATION, REVERSE_DEBTOR_ROLE)
                      if (match := _first_outside(pattern, section))]
        form = LEGAL_PREFIX.match(section)
        if form and section[form.end():].lstrip()[:1] in _QUOTE_PAIRS:
            if quoted_end := _quoted_name_end(section):
                name_stops.append(quoted_end)
        if name_end is not None:
            name_stops.append(name_end)
        if generic_legal and "(" in section:
            name_stops.append(section.index("("))
        identity_name = section[:min(name_stops)] if name_stops else section.splitlines()[0]
        identity_name = re.sub(r"\s+", " ", identity_name.strip(" ,;:.(\t\r\n"))
        name_warning = (
            "Полное наименование превышает лимит 512 символов и обрезано; проверьте по оригиналу"
            if len(identity_name) > 512 else None
        )
        name = identity_name[:512] or None
    else:
        return None
    if kind != "legal_entity":
        identity_name = name or ""
        name_warning = None
    inn, inn_warning = _single_token(section, "ИНН", 10 if kind == "legal_entity" else 12)
    if inn and not validators.valid_inn(inn):
        inn = None
        inn_warning = "ИНН не прошёл проверку контрольной суммы"
    form_match = LEGAL_FORM.match(section) if kind == "legal_entity" else None
    legal_form = form_match.group(0).strip() if form_match else None
    ogrn, ogrn_warning = _single_token(section, r"ОГРН(?!ИП)", 13) if kind == "legal_entity" else (None, None)
    if ogrn and not validators.valid_ogrn(ogrn):
        ogrn, ogrn_warning = None, "ОГРН не прошёл проверку структуры или контрольной цифры"
    ogrnip, ogrnip_warning = _single_token(section, "ОГРНИП", 15) if kind == "sole_proprietor" else (None, None)
    if ogrnip and not validators.valid_ogrnip(ogrnip):
        ogrnip, ogrnip_warning = None, "ОГРНИП не прошёл проверку контрольной цифры"
    kpp, kpp_warning = _single_token(section, "КПП", 9) if kind == "legal_entity" else (None, None)
    address_matches = [match for match in ADDRESS.finditer(section)
                       if _outside_quotes(section, match.start())]
    address_match = address_matches[0] if address_matches else None
    address = None
    address_warning = None
    address_kind_warning = None
    address_location = None
    address_kind = None
    if len(address_matches) > 1:
        address_warning = "В разделе должника несколько адресов; проверьте адреса отдельно"
    if address_match:
        address_tail = section[address_match.end():]
        following_field = ADDRESS_NEXT_FIELD.search(address_tail)
        if following_field:
            address_tail = address_tail[:following_field.start()]
        raw_address = address_tail.strip(" ,;:.\t\r\n")
        address_text = re.sub(r"\s+", " ", raw_address)
        address = address_text or None
        if address:
            address_start = section_start + address_match.end() + len(address_tail) - len(address_tail.lstrip(" ,;:.\t\r\n"))
            address_end = address_start + len(raw_address)
            address_location = (
                variant_index, address_start, address_end,
                section[max(0, address_start - section_start - 50):min(len(section), address_end - section_start + 50)],
                _source_page_at(text, address_start),
            )
        typed = {kind for kind, pattern in TYPED_ADDRESS_LABELS.items()
                 if _first_outside(pattern, section)}
        if len(typed) == 1:
            address_kind = next(iter(typed))
        elif len(typed) > 1:
            address_kind_warning = "В документе указано несколько типов адреса; проверьте адреса отдельно"
        elif address and not address_warning:
            address_kind_warning = "Тип адреса явно не указан в документе; выберите после проверки"
        if len(address_matches) > 1:
            address = None
            address_location = None
    elif opening_address:
        start, end = opening_address
        address = " ".join(section[start:end].split())
        address_location = (
            variant_index, section_start + start, section_start + end,
            section[max(0, start - 50):min(len(section), end + 50)],
            _source_page_at(text, section_start + start),
        )
        address_kind_warning = "Тип адреса явно не указан в документе; выберите после проверки"
    short_name_match = _first_outside(SHORT_NAME, section)
    short_name = None
    if short_name_match:
        short_name_tail = section[short_name_match.end():]
        following_field = ADDRESS_NEXT_FIELD.search(short_name_tail)
        if following_field:
            short_name_tail = short_name_tail[:following_field.start()]
        short_name = re.sub(r"\s+", " ", short_name_tail).strip(" ,;:.\t") or None
    return (kind, name, inn, legal_form, {
        "ogrn": ogrn, "ogrnip": ogrnip, "kpp": kpp, "address": address,
        "short_name": short_name,
        "identity_name": identity_name,
        "name_warning": name_warning,
        "section_truncated": section_truncated,
        "spans": {
            "entity_kind": (
                (variant_index, section_start,
                 section_start + (IP_PREFIX.match(section) or LEGAL_PREFIX.match(section)).end(),
                 section[:(IP_PREFIX.match(section) or LEGAL_PREFIX.match(section)).end()],
                 _source_page_at(text, section_start))
                if IP_PREFIX.match(section) or LEGAL_PREFIX.match(section) else _identifier_span(
                    section, section_start, r"ОГРН(?!ИП)", ogrn, 13, variant_index, text,
                ) if generic_legal else None
            ),
            "legal_name" if kind == "legal_entity" else "debtor_name": _literal_span(
                section, section_start, name, variant_index, text,
            ),
            "legal_form": _literal_span(section, section_start, legal_form, variant_index, text),
            "inn": _identifier_span(section, section_start, "ИНН", inn,
                                    10 if kind == "legal_entity" else 12, variant_index, text),
            "ogrn": _identifier_span(
                section, section_start, r"ОГРН(?!ИП)", ogrn, 13, variant_index, text,
            ),
            "ogrnip": _identifier_span(
                section, section_start, "ОГРНИП", ogrnip, 15, variant_index, text,
            ),
            "kpp": _identifier_span(
                section, section_start, "КПП", kpp, 9, variant_index, text,
            ),
            "address": address_location,
            "address_kind": (
                (variant_index, section_start + match.start(), section_start + match.end(), match.group(0),
                 _source_page_at(text, section_start + match.start()))
                if address_kind and (match := _first_outside(TYPED_ADDRESS_LABELS[address_kind], section))
                else None
            ),
            "short_name": _literal_span(
                section, section_start, short_name, variant_index, text,
            ),
        },
        "ogrn_warning": ogrn_warning,
        "ogrnip_warning": ogrnip_warning,
        "kpp_warning": kpp_warning,
        "address_kind": address_kind,
        "address_kind_warning": address_kind_warning,
        "address_warning": address_warning,
        "inn_warning": inn_warning,
        "inn_present": bool(_first_outside(re.compile(r"\bИНН\b", re.I), section)),
    })


def _participant_suggestion(text, variant_index, section, start, truncated, role, role_start, role_end, name_end):
    candidate = _section_candidate(section, start, truncated, variant_index, text, name_end,
                                   generic_legal=not bool(LEGAL_PREFIX.match(section)))
    if not candidate:
        return None
    kind, name, inn, legal_form, extra = candidate
    target = "legal_name" if kind == "legal_entity" else "debtor_name"
    values = {"entity_kind": kind, target: name, "legal_form": legal_form, "inn": inn,
              **{key: extra.get(key) for key in ("short_name", "ogrn", "ogrnip", "kpp", "address", "address_kind")}}
    fields = {}
    for attr, value in values.items():
        location = extra["spans"].get(attr)
        if value and location:
            field = _field(value, "Проверьте реквизиты участника по оригиналу", "entity_participant:v1", location)
            fields[attr] = vars(field)
    if target not in fields:
        return None
    return {
        "kind": "entity_candidate" if role == "debtor" else "entity_participant",
        "role": role, "review_only": True,
        "warning": "Проверьте роль участника и принадлежность реквизитов по оригиналу",
        "copyable_fields": list(fields), "fields": fields,
        "role_location": {"source_variant": variant_index, "source_start": role_start,
                          "source_end": role_end, "source_page": _source_page_at(text, role_start),
                          "source_excerpt": text[role_start:role_end]},
    }


def _completion_annotation_continues(text: str, start: int, case: str) -> bool:
    from .appointment_extract import _RUNNING_CASE_HEADER

    tax_office, page_break, next_page = text[start:start + 360].partition("\f")
    if not page_break or not _COMPLETION_TAX_OFFICE.fullmatch(tax_office):
        return False
    next_page = next_page.split("\f", 1)[0]
    row = re.match(r"[ \t\r\n]*(?P<header>[^\r\n]+)\r?\n", next_page)
    header = _RUNNING_CASE_HEADER.fullmatch(row['header']) if row else None
    if not header or normalize_document_case_number(header['value']) != case:
        return False
    address = _COMPLETION_REGISTERED_ADDRESS.match(next_page, row.end())
    return bool(address and not any(pattern.search(address['address']) for pattern in (ROLE_BOUNDARY, LEGAL_ANYWHERE, STOP)))


def _completion_suggestion(text: str, index: int, *, native_continuation_case: str | None = None) -> dict | None:
    title = _OTHER_ACT_TITLE.search(text, 0, 2000)
    disposition = _COMPLETION.search(text)
    if (not title or not title["determination"]
            or _DECISION_TITLE.search(text, 0, 2000) or not disposition
            or disposition.start() < title.end()
            or "\f" in disposition[0]
            or _OTHER_COMPLETION.search(text, disposition.end())
            or _inside_operative_quote(text[:disposition.start()])):
        return None
    start = disposition.end()
    tail = text[start:_page_window_end(text, start, start + 450)]
    form = LEGAL_PREFIX.match(tail)
    name_end = _quoted_name_end(tail) if form else None
    if not form or not name_end or tail[form.end():name_end].lstrip()[:1] not in _QUOTE_PAIRS:
        return None
    registry = _REGISTRY_BLOCK.match(tail, name_end)
    if not registry:
        return None
    closes_on_page = re.match(r"[^()]{0,360}\)", tail[registry.end():])
    if native_continuation_case:
        from .appointment_extract import _operative

        heading = _operative(text)
        introduction = text[max(0, disposition.start() - 340):disposition.start()]
        if (closes_on_page or not heading or heading.start() != disposition.start()
                or not _party_context_current(text, disposition.start())
                or _CAPTION_REPORT.search(introduction) or _REPRODUCED_ORDER.search(introduction)
                or not _completion_annotation_continues(text, start + registry.end(), native_continuation_case)):
            return None
    elif not closes_on_page:
        return None
    suggestion = _participant_suggestion(
        text, index, tail[:registry.end()].rstrip(" ,\t\r\n"), start, False, "debtor",
        disposition.start(), disposition.end(), name_end,
    )
    return suggestion if suggestion and {"inn", "ogrn"} <= suggestion["fields"].keys() else None


def review_native_company_completion(card, text: str) -> EntityDebtorCard | None:
    suggestion = _completion_suggestion(_clean(text), 0, native_continuation_case=card.case_number.value)
    if not suggestion:
        return None
    fields = suggestion['fields']
    for candidate in fields.values():
        candidate['source'] = ENTITY_CANDIDATE_SOURCE
    return EntityDebtorCard(
        **{attr: Field(**candidate) for attr, candidate in fields.items()},
        case_number=card.case_number, court=card.court, doc_type=card.doc_type, doc_date=card.doc_date,
        raw_text=card.raw_text, review_suggestions=[suggestion],
    )


def isolated_review_candidates(variants: list[str]) -> list[dict]:
    """Prefer a bounded explicit disposition or an addressed claim caption."""
    completion = [_completion_suggestion(text, index) for index, text in enumerate(variants)]
    if all(completion):
        return completion
    captions = []
    for index, text in enumerate(variants):
        sections = _participant_sections(text, claim_caption=True)
        if len(sections) != 1:
            return []
        section, start, truncated, role, role_start, role_end, name_end = sections[0]
        if IP_PREFIX.match(section):
            match = FIO.match(IP_PREFIX.sub("", section, count=1))
            if match is None or len(parts := tuple(match.group().split())) != 3 or not morph.person_triplet(parts):
                return []
            subject_end = IP_PREFIX.match(section).end() + match.end()
        elif LEGAL_PREFIX.match(section) and name_end is None:
            return []
        else:
            subject_end = name_end if name_end is not None else section.find("(")
        if subject_end < 0 or not re.fullmatch(r"\s*(?:\([^()]*\))?\s*", section[subject_end:]):
            return []
        suggestion = _participant_suggestion(
            text, index, section, start, truncated, role, role_start, role_end, name_end,
        )
        if not suggestion:
            return []
        suggestion["kind"] = "caption_participant"
        captions.append(suggestion)
    return captions


def parse_entity(variants: list[str]) -> EntityDebtorCard:
    variants = [_clean(value) for value in variants if value and value.strip()]
    if not variants:
        raise ValueError("Нет текста для разбора")
    card = EntityDebtorCard(raw_text=max(variants, key=len))
    card.case_number = _vote(variants, find_case_number)
    card.court = _court_field(variants)
    card.doc_date = _vote(variants, find_doc_date)
    card.doc_type = _vote(variants, find_doc_type)
    _attach_field_source(card.case_number, variants, _locate_case_number)
    _attach_field_source(card.doc_date, variants, _locate_doc_date)
    _attach_field_source(card.doc_type, variants, _locate_doc_type)
    _metadata_warnings(card, variants)
    card.applicant_evidence = extract_applicant_evidence(variants, card.case_number)
    per_variant: list[tuple[str | None, str | None, str | None, str | None, dict]] = []
    multi_candidate_variant = False
    for variant_index, text in enumerate(variants):
        sections = _debtor_sections_with_offsets_and_truncation(text)
        candidates: list[tuple[str, str | None, str | None, str | None]] = []
        for section, section_start, section_truncated, opening_address in sections:
            candidate = _section_candidate(
                section, section_start, section_truncated, variant_index, text, opening_address=opening_address,
            )
            if candidate:
                candidates.append(candidate)
        if len(candidates) == 1:
            per_variant.append(candidates[0])
        elif candidates:
            multi_candidate_variant = True
            per_variant.append((None, None, None, None, {}))
        else:
            per_variant.append((None, None, None, None, {}))

    # Preserve bounded, occurrence-level alternatives for employee review.
    # Exact agreement is still required for the authoritative entity fields
    # below; OCR variants with different legal names must never be merged.
    card.review_suggestions_complete = len(variants) <= 5 and all(
        kind and name for kind, name, *_rest in per_variant
    )
    for kind, name, inn, _form, extra in per_variant[:5]:
        if not kind or not name:
            continue
        target = "legal_name" if kind == "legal_entity" else "debtor_name"
        candidate_fields: dict[str, dict] = {}
        for attr, value in (("entity_kind", kind), (target, name), ("inn", inn)):
            location = extra.get("spans", {}).get(attr)
            if value and location:
                variant, start, end, excerpt, page = location
                candidate_fields[attr] = {
                    "value": value,
                    "confidence": 0.35,
                    "source_variant": variant,
                    "source_start": start,
                    "source_end": end,
                    "source_excerpt": excerpt[:180],
                    "source_page": page,
                }
        card.review_suggestions.append({
            "kind": "entity_candidate",
            "warning": "OCR-варианты наименования или роли расходятся; проверьте оригинал",
            "copyable_fields": [target, "inn"],
            "fields": candidate_fields,
        })
    identities = {
        (kind, str(extra.get("identity_name") or name).casefold())
        for kind, name, _inn, _form, extra in per_variant if kind and name
    }
    if len(identities) == 1 and all(kind for kind, *_ in per_variant):
        kind, _normalized_name = next(iter(identities))
        chosen = next((item for item in per_variant if item[0] == kind and item[1]), None)
        if chosen:
            card.entity_kind = _field(kind, location=chosen[4]["spans"].get("entity_kind"))
            target = "legal_name" if kind == "legal_entity" else "debtor_name"
            name_warnings = {
                item[4].get("name_warning")
                for item in per_variant if item[0] == kind and item[4].get("name_warning")
            }
            name_warning = next(iter(name_warnings)) if len(name_warnings) == 1 else (
                "Варианты OCR содержат слишком длинные или разные наименования; проверьте оригинал"
                if name_warnings else None
            )
            setattr(card, target, _field(
                chosen[1], name_warning, location=chosen[4]["spans"].get(target),
            ))
            if kind == "legal_entity":
                card.legal_form = _field(chosen[3], location=chosen[4]["spans"].get("legal_form"))
            inn_values = {item[2] for item in per_variant if item[2]}
            agreed_inn = next(iter(inn_values)) if len(inn_values) == 1 else None
            inn_location = next((item[4]["spans"].get("inn") for item in per_variant
                                 if item[2] == agreed_inn and item[4]["spans"].get("inn")), None)
            inn_warnings = {
                item[4].get("inn_warning") for item in per_variant
                if item[0] == kind and item[4].get("inn_warning")
            }
            if len(inn_values) > 1:
                inn_warning = "Варианты OCR расходятся по ИНН"
            elif inn_warnings:
                inn_warning = (
                    next(iter(inn_warnings)) if len(inn_warnings) == 1
                    else "Варианты OCR содержат неоднозначные данные ИНН"
                )
            elif agreed_inn:
                inn_warning = None
            elif any(item[4].get("inn_present") for item in per_variant if item[0] == kind):
                inn_warning = "ИНН указан, но его значение не распознано"
            else:
                inn_warning = "ИНН не указан"
            card.inn = _field(
                agreed_inn,
                inn_warning,
                location=inn_location,
            )
            def agreed_extra(key: str) -> Field:
                found = {item[4].get(key) for item in per_variant if item[0] == kind and item[4].get(key)}
                if len(found) > 1:
                    return _field(None, "Варианты OCR расходятся по реквизиту")
                warning_key = f"{key}_warning"
                warnings = {
                    item[4].get(warning_key)
                    for item in per_variant if item[0] == kind and item[4].get(warning_key)
                }
                if found:
                    agreed = next(iter(found))
                    location = next((item[4]["spans"].get(key) for item in per_variant
                                     if item[0] == kind and item[4].get(key) == agreed
                                     and item[4]["spans"].get(key)), None)
                    warning = next(iter(warnings)) if warnings else None
                    return _field(agreed, warning, location=location)
                if len(warnings) > 1:
                    return _field(None, "Варианты OCR расходятся по реквизиту")
                return _field(None, next(iter(warnings)) if warnings else None)

            card.ogrn = agreed_extra("ogrn")
            card.ogrnip = agreed_extra("ogrnip")
            card.kpp = agreed_extra("kpp")
            card.address = agreed_extra("address")
            card.address_kind = agreed_extra("address_kind")
            card.short_name = agreed_extra("short_name")
            extra = chosen[4]
            if any(item[4].get("section_truncated") for item in per_variant if item[0] == kind):
                boundary_warning = (
                    "Раздел должника длиннее 800 символов; проверьте остальные реквизиты по оригиналу"
                )
                for name in (
                    "entity_kind", "legal_name" if kind == "legal_entity" else "debtor_name",
                    "inn", "ogrn", "ogrnip", "kpp", "address", "address_kind", "short_name",
                ):
                    field = getattr(card, name)
                    field.warning = (
                        f"{field.warning}; {boundary_warning}" if field.warning
                        else boundary_warning
                    )
            if kind == "legal_entity" and not card.ogrn.value and not card.ogrn.warning:
                card.ogrn.warning = "ОГРН не извлечён; поле можно проверить вручную"
            if kind == "sole_proprietor" and not card.ogrnip.value and not card.ogrnip.warning:
                card.ogrnip.warning = "ОГРНИП не извлечён; поле можно проверить вручную"
    else:
        warning = "Тип или наименование должника не установлены однозначно; проверьте документ"
        card.entity_kind = _field(None, warning, "role_ambiguous")
        for name in ("legal_name", "short_name", "debtor_name", "inn", "ogrn", "ogrnip", "kpp", "address"):
            setattr(card, name, _field(None, warning, "role_ambiguous"))
        # A repeated checksum-valid identifier can support one review-only
        # occurrence despite noisy legal-name readings. Never attach an ID
        # from a different occurrence to the chosen name.
        candidates = [item for item in per_variant if item[0] and item[1]]
        kinds = {item[0] for item in candidates}
        all_ids = {item[2] for item in candidates if item[2]}
        agreed_inn = next(iter(all_ids)) if len(all_ids) == 1 else None
        cohort = [
            item for item in candidates
            if item[2] == agreed_inn
            and all(item[4]["spans"].get(key) for key in (
                "entity_kind", "legal_name" if item[0] == "legal_entity" else "debtor_name", "inn",
            ))
        ] if agreed_inn else []
        if (
            len(cohort) >= 2 and len(kinds) == 1 and not multi_candidate_variant
        ):
            kind = next(iter(kinds))
            name_counts = Counter(
                str(item[4].get("identity_name") or item[1]).casefold()
                for item in cohort
            )
            chosen = max(cohort, key=lambda item: (
                name_counts[str(item[4].get("identity_name") or item[1]).casefold()],
                not item[4].get("section_truncated"),
                sum(bool(item[4].get(key)) for key in ("ogrn", "ogrnip", "kpp", "address")),
            ))
            target = "legal_name" if kind == "legal_entity" else "debtor_name"
            role_warning = "Роль и ИНН повторяются, но наименование расходится между OCR; проверьте оригинал"
            card.entity_kind = _field(
                kind, role_warning, ENTITY_CANDIDATE_SOURCE,
                chosen[4]["spans"].get("entity_kind"),
            )
            setattr(card, target, _field(
                chosen[1], role_warning, ENTITY_CANDIDATE_SOURCE,
                chosen[4]["spans"].get(target),
            ))
            card.inn = _field(
                agreed_inn, "ИНН согласуется между проходами OCR; проверьте принадлежность по оригиналу",
                ENTITY_CANDIDATE_SOURCE, chosen[4]["spans"].get("inn"),
            )
    _complete_company_requisites(variants, card, per_variant)
    participant_kinds = set()
    for variant_index, text in enumerate(variants[:5]):
        for section, start, truncated, role, role_start, role_end, name_end in _participant_sections(text)[:16]:
            candidate = _section_candidate(section, start, truncated, variant_index, text, name_end,
                                           generic_legal=not bool(LEGAL_PREFIX.match(section)))
            if not candidate:
                continue
            kind, name, inn, legal_form, extra = candidate
            if not name:
                continue
            fields = {}
            target = "legal_name" if kind == "legal_entity" else "debtor_name"
            values = {"entity_kind": kind, target: name, "legal_form": legal_form, "inn": inn,
                      **{key: extra.get(key) for key in ("short_name", "ogrn", "ogrnip", "kpp", "address", "address_kind")}}
            for attr, value in values.items():
                location = extra["spans"].get(attr)
                if value and location:
                    field = _field(value, "Участник дела; роль должника не установлена", "entity_participant:v1", location)
                    fields[attr] = {key: getattr(field, key) for key in field.__dataclass_fields__}
            if target not in fields:
                continue
            participant_kinds.add(kind)
            card.review_suggestions.append({"kind": "entity_participant", "role": role, "review_only": True,
                "warning": "Участник дела; выберите явно. Участие не подтверждает роль должника",
                "copyable_fields": list(fields), "fields": fields,
                "role_location": {"source_variant": variant_index, "source_start": role_start,
                    "source_end": role_end, "source_page": _source_page_at(text, role_start),
                    "source_excerpt": text[role_start:role_end]}})
    if not card.entity_kind.value and len(participant_kinds) == 1:
        kind = next(iter(participant_kinds))
        sample = next(item for item in card.review_suggestions if item.get("kind") == "entity_participant")
        loc = sample["fields"]["entity_kind"]
        card.entity_kind = _field(kind, "Тип участника дела; должник не установлен", ENTITY_CANDIDATE_SOURCE,
            (loc["source_variant"], loc["source_start"], loc["source_end"], loc["source_excerpt"], loc["source_page"]))
    return card
