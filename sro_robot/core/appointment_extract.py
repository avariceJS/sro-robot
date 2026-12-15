"""Read source-bound fields for review of bankruptcy hearing appointments."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
import re

from . import morph
from .extract import (
    normalize_document_case_number,
    DOCUMENT_CASE_NUMBER_TOKEN, _KAD_ABBREVIATED_CASE_TOKEN, MONTHS, MONTHS_RE, NAME_TRIPLE, WORD,
    ROLE_BOUNDARY, _FOREIGN_BIOGRAPHY_PERSON, _PATRONYMIC_SHAPE, _QUOTE_PAIRS,
    _APPEAL_ARGUMENT_INTRO, _CAPTION_ACT_NAME, _CAPTION_REPORT, _COPIED_ACT_INTRO, _DECISION_CASE_LINE, _DECISION_TITLE,
    _DETERMINATION_DATE_REFERENCE, _OTHER_ACT_TITLE, _PETITION_SELF_REQUEST, _REFERENCED_DECISION_TITLE,
    _case_candidate_locations, _case_candidates, _court_candidates, _decision_full_text_date,
    _operative_postal_address, _outside_quotes, _practitioner_identifiers, _role_evidence, _role_identity_key, _source_page_at,
    extract_applicant_evidence, _party_context_current,
)
from .entity_extract import (
    LEGAL_PREFIX, _DECISION_RECOGNITION_ORDER, _REPRODUCED_ORDER,
    _corporate_name_key, _opening_company, _quoted_name_end,
)
from .models import Field
from .person_attributes import detect_person_attributes
from .validators import digits

_TITLE = re.compile(
    r"^[ \t]*(?:о[ \t]*п[ \t]*р[ \t]*е[ \t]*д[ \t]*е[ \t]*л[ \t]*е[ \t]*н[ \t]*и[ \t]*е"
    r"|о\s+принятии\s+(?:к\s+производству\s+)?заявления)\b",
    re.I | re.M,
)
_HEADING = re.compile(
    r"^[ \t]*(?:[о0][ \t]*п[ \t]*р[ \t]*е[ \t]*д[ \t]*е[ \t]*л[ \t]*и[ \t]*л[ао]?"
    r"|р[ \t]*е[ \t]*ш[ \t]*и[ \t]*л[ао]?)\s*:",
    re.I | re.M,
)
_QUOTED_HEADING = re.compile(
    r"\b(?:(?:ранее|предыдущ[а-яё]+|цитиру[а-яё]+)\b[^:\f]{0,220}"
    r"\b(?:определени[ея]|решени[ея])|(?:определением|решением)\s+(?:арбитражного\s+)?суда"
    r"[^:\f]{0,150}\b(?:постановлено|решено|определено))\s*:[ \t\r\n«„\"']*\Z",
    re.I,
)
_CASE_LINE = re.compile(rf"\bдело\s*(?:№|N[оoº°]?|Мº)?\s*(?P<value>{DOCUMENT_CASE_NUMBER_TOKEN})\b", re.I)
_CAPTION_CASE_ROW = re.compile(
    rf"^[ \t]*(?:(?:дело[ \t]+(?:№|N[оoº°]?|М[оoº°]?)?[ \t]*)|(?:№[ \t]*))?"
    rf"(?P<value>{DOCUMENT_CASE_NUMBER_TOKEN})[ \t]*\r?$", re.I | re.M,
)
_RUNNING_CASE_HEADER = re.compile(
    rf"[ \t\r\n]*(?:(?P<page>\d{{1,3}})[ \t]+)?(?P<value>{DOCUMENT_CASE_NUMBER_TOKEN})[ \t\r\n]*",
    re.I,
)
_CITY_DOCKET_ROW = re.compile(
    rf"^[ \t]*(?i:г\.)[ \t]+[А-ЯЁ][а-яё-]{{1,48}}"
    rf"(?:[ \t]+[А-ЯЁ][а-яё-]{{1,48}}){{0,2}}[ \t]+(?i:дело)[ \t]+[№N][ \t]*"
    rf"(?P<value>{DOCUMENT_CASE_NUMBER_TOKEN})[ \t]*\r?$", re.M,
)
_SHORT_CAPTION_CASE = re.compile(
    r"^[ \t]*дело[ \t]*(?:№|N[оoº°]?|М[оoº°]?)[ \t]*"
    r"(?P<value>[АA][ \t]?\d{1,2}[ \t]?[-–—][ \t]?\d{1,7}[ \t]?/[ \t]?(?P<year>\d{2}))[ \t]*\r?$",
    re.I | re.M,
)
_BODY = re.compile(r"\b(?:рассмотрев|ознакомившись|установил[ао]?|поступил[оа]?\s+заявление)\b", re.I)
_BANKRUPTCY = re.compile(r"банкрот\w*|несостоятельн\w*", re.I)
_DATE = re.compile(
    rf"(?<!\d)(?:(?P<d>\d{{1,2}})[./-](?P<m>\d{{2}})[./-](?P<y>\d{{4}})"
    rf"|[«\"]?(?P<day>\d{{1,2}})[»\"]?\s+(?P<month>{MONTHS_RE})\s+(?P<year>\d{{4}}))(?!\d)",
    re.I,
)
_DOTTED_CAPTION_DATE = re.compile(
    rf"(?<!\d)(?P<day>\d{{1,2}})[ \t]+(?P<month>{MONTHS_RE})[ \t]*\.[ \t]*(?P<year>\d{{4}})(?!\d)",
    re.I,
)
_DATE_CAPTION_PREFIX = re.compile(r"\s*(?:дата\s+судебного\s+акта\s*:\s*|г\.\s*[А-ЯЁа-яё -]+\s+)?", re.I)
_FILING_DATE_SUFFIX = re.compile(
    r"^[\s.,:—–-]*(?:(?:года|г\.)[\s.,:—–-]*)?(?:дата\s+(?:поступления|получения|регистрации|подачи)|"
    r"(?:входящ[а-яё]+|поступивш[а-яё]+|зарегистрирован[а-яё]*)\b)", re.I,
)
_CLAUSE_START = r"(?:^[ \t]*(?P<clause_number>\d{1,2}[.)][ \t]*)?|(?<=[.;])[ \t]+)"
_CLAIM_REVIEW = (
    r"дело[ \t\r\n]+по[ \t\r\n]+(?:рассмотрению|проверке)[ \t\r\n]+обоснованности"
    r"[ \t\r\n]+требований[ \t\r\n]+(?:заявителя|кредитора)"
    r"(?:[ \t\r\n]+к[ \t\r\n]+должнику)?"
)
_RESULTS_REVIEW = (
    r"рассмотрение[ \t\r\n]+результатов[ \t\r\n]+(?:проведения[ \t\r\n]+)?процедуры[ \t\r\n]+"
    r"реализации[ \t\r\n]+имущества[ \t\r\n]+(?:гражданина|гражданки|должника)"
)
_HEARING = re.compile(
    rf"{_CLAUSE_START}(?:(?:принять\s+заявление\s+к\s+производству\s*,\s*)?"
    r"назначить\s+(?:(?:предварительное\s+)?судебное\s+заседание"
    r"|(?:рассмотрение|(?P<petition_check>проверку))\s+обоснованности\s+заявления)\b"
    rf"|назначить[ \t\r\n]+(?P<claim_review>{_CLAIM_REVIEW}"
    r"[ \t\r\n]+(?:в[ \t\r\n]+судебном[ \t\r\n]+заседании"
    r"|к[ \t\r\n]+судебному[ \t\r\n]+разбирательству))\b"
    r"|назначить\s+(?P<case_hearing>дело\s+к\s+слушанию\s+для\s+проверки\s+"
    r"обоснованности\s+заявления\s+о\s+признании\s+должника\s+банкротом)\b"
    rf"|назначить[ \t\r\n]+(?P<results_hearing>{_RESULTS_REVIEW}[ \t\r\n]+в[ \t\r\n]+судебное[ \t\r\n]+"
    r"заседание(?:[ \t\r\n]+арбитражного[ \t\r\n]+суда)?)\b"
    r"|рассмотрение\s+[«\"‘]?[ \t]*обоснованности\s+заявления"
    r"(?:[^:;\f()]|\([^:;\f()]{1,100}\)|"
    r"\([ \t]*(?:ИНН|СНИЛС)[ \t]*:[ \t]*\d[\d \t\r\n-]{4,28}\)){0,300}?\s+назначить\s+(?=на\b)"
    r"|(?:предварительное\s+)?судебное\s+заседание"
    r"(?:\s+по\s+рассмотрению\s+(?:обоснованности\s+)?заявления(?:\s+должника)?)?"
    r"\s+назначить\s+(?=на\b))",
    re.I | re.M,
)
_SCHEDULE_SUBJECT = (r"(?:дат[аыуе]|врем(?:я|ени)|мест[оае])\s+(?:проведения\s+)?"
                     r"(?:судебного\s+)?заседания\b")
_HEARING_REVISION = re.compile(
    rf"{_CLAUSE_START}(?:(?:перенести|(?P<postpone>отложить)|отменить)\s+(?:ранее\s+)?(?:"
    r"(?:(?:назначенное|предварительное|судебное)\s+)*заседание"
    rf"|(?:рассмотрение|(?P<petition_check>проверку))\s+обоснованности\s+заявления|{_CLAIM_REVIEW}|{_RESULTS_REVIEW})\b"
    rf"|(?:{_CLAIM_REVIEW}|{_RESULTS_REVIEW})[ \t\r\n]+(?:отменить|отложить|перенести)\b"
    r"|отменить\s+назначение\s+(?:судебного\s+)?заседания\b"
    r"|(?:назначенное\s+)?(?:предварительное\s+)?судебное\s+заседание"
    rf"(?:[ \t]+на[ \t]+{_DATE.pattern}(?:[ \t]+(?:года|г\.))?)?"
    r"\s+(?:отменить|отложить|перенести)\b"
    rf"|(?:изменить|исправить|уточнить)\b(?:(?<=\d)\.(?=\d)|[^.;:\f]){{0,200}}\b{_SCHEDULE_SUBJECT}"
    rf"|{_SCHEDULE_SUBJECT}\s+(?:изменить|исправить|уточнить)\b"
    rf"|внести\s+(?:исправлени[ея]|изменени[ея]|уточнени[ея])\s+во?\s+{_SCHEDULE_SUBJECT})",
    re.I | re.M,
)
_HEARING_STOP = re.compile(
    r";|\f|\b(?:в\s+(?:помещении|здании|зале)|по\s+адресу|заседание\s+состоится)\b"
    r"|[.!?]\s+(?=(?:заседание|лицам|копию|судебный\s+акт)\b)"
    r"|(?<!\bг)(?<!\bчас)(?<!\bмин)\.(?=\s+(?-i:[А-ЯЁ]))"
    r"|[,]\s*(?:обязав|предложив|поручив|установив|представить|направить)\b"
    r"|\n[ \t]*(?:\d{1,2}[.)][ \t]+|"
    r"(?:обязать|направить|предложить|истребовать|судья)\b)",
    re.I,
)
_HEARING_DATE = re.compile(_DATE.pattern.replace(
    r'\s+(?P<year>', r'(?:[ \t\r\n]+|[ \t]*\r?\n[ \t]*[•·][ \t]+)(?P<year>',
).replace(r'\s+(?P<month>', r'[ \t\r\n]+(?P<month>'), re.I)
_SCHEDULE_DATE_PREFIX = re.compile(r"[ \t\r\n]+на[ \t\r\n]+", re.I)
_COMPANY_SCHEDULE_DATE_PREFIX = re.compile(
    r"[ \t\r\n]+(?:по[ \t\r\n]+(?:рассмотрению[ \t\r\n]+(?:обоснованности[ \t\r\n]+)?"
    r"|проверке[ \t\r\n]+обоснованности[ \t\r\n]+)заявления[ \t\r\n]+)?на[ \t\r\n]+", re.I,
)
_POSTPONED_ORGANIZATION_QUOTE = re.compile(
    r"(?P<label>\bсаморегулируем[а-яё]+[ \t\r\n]+организаци[а-яё]+"
    r"[ \t\r\n]+арбитражных[ \t\r\n]+управляющих[ \t\r\n]+)«"
    r"(?P<name>(?:ассоциаци[яию]|союз|некоммерческое[ \t]+партн[её]рство)"
    r"[ \t\r\n]+арбитражных[ \t\r\n]+управляющих[ \t\r\n]+"
    r"«[^«»\f.;:]{1,180}»)(?![ \t\r\n]*»)",
    re.I,
)
_DECISION_SRO_QUOTE = re.compile(
    r"\bсоюза[ \t\r\n]+арбитражных[ \t\r\n]+управляющих[ \t\r\n]*"
    r"(?P<opening>«)(?P<name>саморегулируемая[ \t\r\n]+организация[ \t\r\n]+"
    r"«[^«»\f.;:]{1,120}»)(?![ \t\r\n]*»)", re.I,
)
_PDF_SRO_QUOTE = re.compile(
    r"\b(?:ассоциации|союза)[ \t\r\n]+(?P<opening>«)(?P<name>"
    r"саморегулируемая[ \t\r\n]+организация[ \t\r\n]+арбитражных[ \t\r\n]+управляющих[ \t\r\n]+"
    r"«[^«»\f.;:]{1,140}»)", re.I,
)
_PDF_MANAGER_MEMBERSHIP_QUOTE = re.compile(
    r"[ \t\r\n]*,[ \t\r\n]*(?:ИНН[ \t\r\n]+\d{10,12}[ \t\r\n]*,[ \t\r\n]*)?"
    r"являющ[а-яё]+[ \t\r\n]+членом[ \t\r\n]+" + _PDF_SRO_QUOTE.pattern +
    r"[ \t\r\n]*,[ \t\r\n]*регистрационный[ \t\r\n]+номер"
    r"[ \t\r\n]+в[ \t\r\n]+(?:сводном|едином)[ \t\r\n]+государственном[ \t\r\n]+реестре"
    r"[ \t\r\n]+арбитражных[ \t\r\n]+управляющих[ \t\r\n]+(?:№[ \t]*)?\d{1,8}\b", re.I,
)
_PDF_MANAGER_REPORT_DATE_PREFIX = re.compile(
    r"[ \t\r\n]+по[ \t\r\n]+рассмотрению[ \t\r\n]+отч[её]та[ \t\r\n]+"
    r"(?:финансового|арбитражного)[ \t\r\n]+управляющего[ \t\r\n]+на[ \t\r\n]+", re.I,
)
_CURRENT_MANAGER_MEMBERSHIP = re.compile(
    r"(?im)^[ \t]*(?:\d{1,2}[.)][ \t]*)?утвердить[ \t\r\n]+финансовым[ \t\r\n]+"
    r"управляющим[ \t\r\n]+должника[ \t\r\n]+[^;\f]{15,420}?"
    r"являющ[а-яё]+[ \t\r\n]+членом[ \t\r\n]+\Z",
)
_ACTING_COMPANY_MEMBERSHIP = re.compile(
    r"(?im)^[ \t]*(?:\d{1,2}[.)][ \t]*)?исполняющим[ \t\r\n]+обязанности[ \t\r\n]+"
    r"конкурсного[ \t\r\n]+управляющего[ \t\r\n]+должника[ \t]*[-–—][ \t\r\n]*"
    r"(?P<company>[^;\f]{15,420}?)[ \t\r\n]+утвердить[ \t\r\n]+члена[ \t\r\n]+\Z",
)
_SCHEDULE_CONNECTOR = re.compile(r"\s*(?:(?:г\.?|года|мск)\s*)?,?\s*(?:(?:на|в)\s+)?", re.I)
_TIME = re.compile(
    r"(?<![\d.])(?P<hour>\d{1,2})(?:[ \t]*:[ \t]*(?P<minute>\d{2})"
    r"|[\s'’]*(?:час(?:а|ов)?[.,]?|ч\.)\s*(?P<minutes>\d{1,2})[\s,|)]*"
    r"(?:мин(?:ут(?:а|ы)?)?\b\.?|м\.))"
    r"(?!\d)",
    re.I,
)
_FORMER_SURNAME = r"[А-ЯЁ][а-яёА-ЯЁ]+(?:[ \t]*[-‐‑][ \t]*[А-ЯЁа-яё]+)*"
_FORMER_NAME_SUFFIX = rf"\([ \t]*(?:(?i:ранее)[ \t]*[-–—:][ \t]*)?{_FORMER_SURNAME}[ \t]*\)"
_NAME = rf"{WORD}(?:[ \t]*{_FORMER_NAME_SUFFIX})?\s+{WORD}\s+{WORD}"
_PARTY_BIO = r"(?:\s*\([^\f()]{1,450}\))?"
_BANKRUPT_STATE = r"(?:несостоятельн(?:ым|ой)(?:\s*\(?\s*банкротом)?|банкротом)\b"
_SELF_END = rf"о\s+(?:признании\s+себя\s+{_BANKRUPT_STATE}|собственном\s+банкротстве\b)"
_INSOLVENCY_PETITION = r"о\s+несостоятельности\s*\(\s*банкротстве\s*\)(?=[ \t]*(?:[.;]|\r?\n|\Z))"
_DEBTOR_PETITION_TITLE = re.compile(
    r"^[ \t]*о\s+принятии\s+заявления\s+должника"
    r"(?=[ \t]*(?:$|\r?\n)|\s+(?:к\s+производству|о\s+(?:признании|несостоятельности)|и\s+назначении)\b)",
    re.I | re.M,
)
_DEBTOR_TARGET_TITLE = re.compile(
    rf"^[ \t]*о\s+принятии\s+заявления\s+о\s+признании\s+должника\s+{_BANKRUPT_STATE}\b", re.I | re.M,
)
_SELF_CAPTION_PERSON = re.compile(
    rf"(?i:(?:ознакомившись\s+с\s+заявлением|рассмотрев\s+заявление)\s+"
    rf"(?:(?P<role>должника)\s+|граждан(?:ина|ки)\s+)?)(?P<name>{_NAME})"
    rf"(?i:(?:\s*\((?P<details>[^()\f]{{1,450}})\))?\s*,?\s*(?:"
    rf"(?P<self>{_SELF_END})|о\s+признании\s+(?:е[её]|его)\s+{_BANKRUPT_STATE}))",
)
_CAPTION_REVIEW_DEBTOR = re.compile(
    rf"(?i:(?:ознакомившись\s+с\s+заявлением|рассмотрев\s+заявление)\s+"
    rf"(?:граждан(?:ина|ки)\s+)?)(?P<name>{_NAME})"
    r"(?i:\s*\((?P<details>[^()\f«»\"“”]{1,450})\)"
    r"(?P<label>\s*\(\s*далее\s*[-–—:]\s*(?:должник|«должник»)\s*\))?)",
)
_CAPTION_UNNAMED_REQUEST = re.compile(
    r"\s+о\s+признании\s+(?:(?P<male>несостоятельным)|(?P<female>несостоятельной))\s*\(банкротом\)",
    re.I,
)
_DIRECT_CITIZEN_COMPLIANCE = re.compile(
    r"\s*заявление\s+подано\s+с\s+соблюдением\s+требований\s+стат(?:ьи|ей)\s+"
    r"(?P<articles>\d+(?:[ \t]*\.[ \t]*\d+)*(?:\s*[,и]\s*\d+(?:[ \t]*\.[ \t]*\d+)*)*)"
    r"\s+федерального\s+закона\s+[«\"]о\s+несостоятельности\s*\(банкротстве\)[»\"]"
    r"(?:\s*,\s*стат(?:ьи|ей)\s+\d+(?:\s*,\s*\d+)*\s+"
    r"(?:арбитражного\s+процессуального\s+кодекса\s+российской\s+федерации|апк\s+рф))?\s*\.",
    re.I,
)
_ACCEPT_REFERRED_PETITION = re.compile(
    r"\s*(?:\d{1,2}[.)]\s*)?(?:заявление\s+принять|принять\s+заявление)"
    r"\s+к\s+(?:производству|рассмотрению)\s*\.", re.I,
)
_REJECT_REFERRED_PETITION = re.compile(
    rf"{_CLAUSE_START}заявление\s+оставить\s+без\s+(?:движения|рассмотрения)\b", re.I | re.M,
)
_REPORTS_PREVIOUS_ACT = re.compile(
    rf"\b(?:суд\s+(?:цитирует|приводит)|судом\s+(?:цитируется|приводится))"
    rf"[^\r\n\f.]{{0,90}}\b{_CAPTION_ACT_NAME}\b"
    rf"|\b(?:ранее|прежн[а-яё]+|предыдущ[а-яё]+|обжалуем[а-яё]+)\b"
    rf"[^\r\n\f.:]{{0,100}}\b{_CAPTION_ACT_NAME}\b[^\r\n\f.:]{{0,55}}:", re.I,
)
_REPORTED_DRAFT_ACT = re.compile(
    r"\b(?:приводится|воспроизводится|цитируется)[ \t\r\n]+проект[ \t\r\n]+"
    r"(?:судебного[ \t\r\n]+акта|определения|решения|постановления)\b", re.I,
)
_APPLICATION = re.compile(
    rf"(?im:(?:(?P<intro>\bознакомившись\s+с\s+заявлением)|"
    rf"(?:\b(?:рассмотрев\s+|принять\s+|поступил[оа]\s+)|^[ \t]*\d{{1,2}}[.)][ \t]*)заявлени[ея])"
    r"\s+(?:(?:граждан(?:ина|ки)|(?P<creditor>кредитора))\s+)?)"
    rf"(?P<name>{_NAME}){_PARTY_BIO}(?i:\s*,?\s*(?:"
    rf"(?P<self>{_SELF_END})|(?P<pronoun>о\s+признании\s+(?:е[её]|его)\s+{_BANKRUPT_STATE})"
    r"|о\s+признании\s+(?:граждан(?:ина|ки)\s+)?"
    rf"(?P<debtor>(?-i:{_NAME}))\s+{_BANKRUPT_STATE}"
    r"|(?=о\s+признании\b|к\s+производству\b)))",
)
_COMPANY_PETITION = re.compile(r"\b(?:ознакомившись\s+с\s+заявлением|рассмотрев\s+заявление)\b", re.I)
_COMPANY_DEBTOR = re.compile(rf"(?i:\s+к\s+(?:гражданину\s+|гражданке\s+)?)(?P<name>{_NAME})")
_DEBTOR_CAPTION_DOB = re.compile(
    r"\s*,\s*дата\s+рождения\s*[:—-]\s*(?P<d>\d{1,2})[ \t]*[./-][ \t]*"
    r"(?P<m>\d{2})[ \t]*[./-][ \t]*(?P<y>\d{4})(?!\d)", re.I,
)
_DEBTOR_DETAIL_LABEL = (r"(?:место\s+рождения|(?:почтовый\s+)?адрес(?:\s+(?:регистрации|проживания))?|"
                        r"место\s+жительства|ИНН|СНИЛС)\s*[:—-]")
_DEBTOR_CAPTION_DETAIL = re.compile(
    rf"\s*[,;]\s*{_DEBTOR_DETAIL_LABEL}\s*[^;\f()]{{2,200}}?"
    rf"(?=\s*(?:[,;]\s*{_DEBTOR_DETAIL_LABEL}|,?\s*о\s+(?:несостоятельности|банкротстве)\b))", re.I,
)
_COMPANY_PETITION_END = re.compile(
    r"\s*,?\s*о\s+(?:несостоятельности\s*\(\s*банкротстве\s*\)|банкротстве\b)(?=[ \t]*(?:[,.;]|\r?\n|\Z))", re.I,
)
_CITIZEN_FILING = re.compile(
    rf"(?i:(?:ознакомившись\s+с\s+заявлением|рассмотрев\s+заявление)\s+(?:граждан(?:ина|ки)\s+)?)(?P<name>{_NAME})"
    rf"(?i:\s*\((?P<bio>{_DATE.pattern}\s+(?:года|г\.)\s+рождения\b[^()\f]{{0,430}})\)"
    rf"\s+о\s+признании\s+(?:граждан(?:ина|ки)|его|е[её]|себя)\s+{_BANKRUPT_STATE}[ \t]*\)?"
    rf"(?:\s+и\s+приложенные\s+к\s+н(?:ему|ей)\s+документы)?[ \t]*[,\n]\s*установил[ао]?\s*:)"
)
_CAPTION_CITIZEN_REFERENT = re.compile(
    rf"(?i:(?:ознакомившись\s+с\s+заявлением|рассмотрев\s+заявление)\s+(?:граждан(?:ина|ки)\s+)?)(?P<name>{_NAME})"
    rf"(?i:\s*\((?P<bio>[^()\f]{{1,500}})\)\s*,?\s*о\s+признании\s+граждан(?:ина|ки)\s+{_BANKRUPT_STATE}[ \t]*\)?)",
)
_CAPTION_CITIZEN_CONFLICT = re.compile(
    r"\b(?:кредитор[а-яё]*|представител[а-яё]*|уполномоченн[а-яё]+\s+орган[а-яё]*|"
    r"от\s+имени|в\s+интересах)\b", re.I,
)
_CAPTION_NAMED_ADVERSE_ROLE = re.compile(
    rf"(?i:\b(?:кредитор[а-яё]*|представител[а-яё]*|управляющ[а-яё]+)\s+)(?P<name>{_NAME})"
)
_CAPTION_OTHER_SUBJECT = re.compile(
    rf"(?i:\b(?:заявлени(?:ем|я|е)|в\s+отношении|о\s+признании)\s+(?:граждан(?:ина|ки)\s+)?)(?P<name>{_NAME})"
)
_FILING_COMPLIANCE = re.compile(
    r"\s*заявление(?:\s+(?P<owner>должника|кредитора))?\s+(?:соответствует\s+требованиям"
    r"(?(owner)(?:\s*,?\s*предусмотренным)?|\s*,?\s*предусмотренным)"
    r"|подано\s+с\s+соблюдением\s+требований\s*,?\s*предусмотренных)\s+"
    r"(?P<articles>(?:ст\.|[\w, \t\r\n]|(?<=\d)\.(?=[ \t]*\d)){1,230}?)\s+федерального\s+закона"
    r"(?:\s+от\s+(?:26[._ \t]+10[._ \t]+2002|26\s+октября\s+2002\s+(?:г\.|года))\s*(?:№|N[ºo]?)?\s*127\s*[-–]\s*ф[з3]\b"
    r"|\s+[«\"]?о\s+несостоятельности\b)", re.I,
)
_FILING_OWNER_SUBMISSION = re.compile(
    r"\s*заявление\s+подано\s+(?P<owner>должником|кредитором)\s+в\s+порядке\s+"
    r"(?:(?:пункта|п\.)\s*\d+\s+)?(?:статьи|ст\.)\s*"
    r"(?P<articles>\d+(?:\s*\.\s*\d+)*(?:\s*[,и]\s*(?:ст\.\s*)?\d+(?:\s*\.\s*\d+)*)*)"
    r"\s+федерального\s+закона(?:[ \t]*\r?\n[ \t]*\d{1,2}[ \t]*\r?\n[ \t]*|[ \t\r\n]+)"
    r"[«\"“]?о\s+несостоятельности\s*\(\s*банкротстве\s*\)", re.I,
)
_CAPTION_DAY_QUOTE = re.compile(rf"^([ \t]*[(<]?\d{{1,2}})»(?=[ \t]+(?:{MONTHS_RE})[ \t]+\d{{4}}\b)", re.I | re.M)
_SELF_FILING_ARTICLE = re.compile(r"(?<![\d.])213\s*\.\s*4(?!\d|\.\s*\d)")
_CREDITOR_FILING_ARTICLE = re.compile(r"(?<![\d.])213\s*\.\s*5(?!\d|\.\s*\d)")
_COURT_FINDINGS = re.compile(r"^[ \t]*(?:суд\s+)?установил[ао]?\s*:", re.I | re.M)
_DIRECT_COURT_FINDINGS = re.compile(
    r"^[ \t]*(?:суд[ \t]+)?у[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л"
    r"(?:[ \t]*[ао])?[ \t]*:", re.I | re.M,
)
_FILED_WITH_COURT = re.compile(
    rf"\s*в\s+(?:данный\s+)?арбитражный\s+суд\b(?:[ \t\r\n]+[а-яё-]{{2,32}}){{0,5}}"
    rf"(?:[ \t\r\n]+{_DATE.pattern}(?:[ \t]+(?:г\.|года))?)?[ \t\r\n]*\Z", re.I,
)
_ARTICLE_LIST = re.compile(r"(?:ст\.\s*)?\d+(?:\s*\.\s*\d+)*(?:\s*[,и]\s*(?:ст\.\s*)?\d+(?:\s*\.\s*\d+)*)*\s*", re.I)
_SELF_APPLICANT = re.compile(
    rf"(?P<name>{_NAME})\s*\([^\f()]{{0,65}}\b(?i:должник)\s*\)"
    rf"(?i:\s+обратил(?:ся|ась)\s+в\s+арбитражный\s+суд[^;.\f]{{0,100}}?\bс\s+заявлением\s+{_SELF_END})",
)
_NAMED_DEBTOR_FILER = re.compile(
    rf"(?m:^[ \t]*)(?P<name>{_NAME})"
    r"(?i:[ \t]*\([ \t]*(?:(?:далее|дале[а-яё]\s+по\s+тексту)\s*[-–—:]?\s*)?"
    r"(?:заявитель\s*[,/–—-]\s*должник|должник(?:\s*[,/–—-]\s*заявитель)?)\s*\)"
    r"(?:\s+(?P<receipt_date>\d{1,2}[./-]\d{2}[./-]\d{4})"
    r"(?:\s*\([ \t]*через\s+систему\s+«Мой\s+Арбитр»[ \t]*\))?)?"
    r"\s+обратил(?:ся|ась)\s+в\s+арбитражный\s+суд(?:[ \t\r\n]+[а-яё-]{2,32}){0,5}?\s+с\s+заявлением\s+"
    rf"(?:от\s+(?P<filing_date>\d{{1,2}}[./-]\d{{2}}[./-]\d{{4}})\s+)?"
    r"о\s+признании\s+(?:себя|его|е[её])\s+(?:несостоятельн(?:ым|ой)\s+(?:должником\s+)?)?"
    r"\(?\s*банкротом\b)",
)
_DIRECT_SELF_FILER = re.compile(
    rf"(?m:^[ \t]*)(?i:(?:должник\s+|граждан(?:ин|ка)\s+)?)(?P<name>{_NAME})"
    rf"(?i:\s+обратил(?:ся|ась)\s+в\s+арбитражный\s+суд"
    rf"(?:[ \t\r\n]+[а-яё-]{{2,32}}){{0,5}}?\s+с\s+заявлением\s+{_SELF_END})",
)
_SELF_BIO_FIELD = (r"(?:место\s+рождения\s*[:—-][ \t]*(?:(?:г|с|п|пос|д)\.[ \t]*)?[^.,;\r\n\f()]{2,100}"
                   r"|(?:ИНН|СНИЛС)\s*[:№]?\s*\d[\d \t\r\n-]{8,22}\d)")
_SELF_APPLICANT_WITH_BIO = re.compile(
    rf"(?P<name>{_NAME})(?i:\s*,\s*(?:{_DATE.pattern})\s+года\s+рождения\b"
    rf"(?P<bio>(?:\s*,\s*{_SELF_BIO_FIELD}){{0,4}})\s*\(\s*(?:далее\s*[-–—]\s*)?должник\s*\)"
    rf"\s+обратил(?:ся|ась)\s+в\s+арбитражный\s+суд[^;.\f]{{0,100}}?\bс\s+заявлением\s+"
    rf"(?:{_SELF_END}|{_INSOLVENCY_PETITION}))",
)
_PARTY_LABEL = re.compile(
    r"(?im)^[ \t]*(?P<label>заявитель|должник)[ \t]*[:—-][ \t]*(?P<value>[^\r\n\f;]{0,160})"
)
_PARTY_DETAILS = re.compile(
    r"^[ \t]*\([ \t]*(?:ИНН|ОГРН(?:ИП)?|КПП|СНИЛС|дата\s+рождения|адрес)\b", re.I,
)
_CITIZEN_PREFIX = re.compile(r"граждан(?:ин|ка)[ \t]+", re.I)
_DEBTOR_BIOGRAPHY = re.compile(
    rf"(?im:^[ \t]*должник\b[ \t]*(?:[:—-][ \t\r\n]*|[ \t\r\n]+)(?:граждан(?:ин|ка)[ \t]+)?)"
    rf"(?P<name>{_NAME})[ \t\r\n]*\((?P<bio>[^\f()]{{1,500}})\)",
)
_BIOGRAPHY_LABELS = {
    'inn': re.compile(r"\bинн[ \t\r\n]*[:№]?[ \t\r\n]*$", re.I),
    'snils': re.compile(r"\bснилс[ \t\r\n]*[:№]?[ \t\r\n]*$", re.I),
    'birth_date': re.compile(r"\bдата\s+рождения\s*[:—-]?\s*$", re.I),
}
_REGISTRATION_LABEL = re.compile(r"\bадрес\s+регистрации\s*:\s*$", re.I)
_JUDGE_NAME = rf"(?:{WORD}[ \t]+[А-ЯЁ]\.[ \t]*[А-ЯЁ]\.|[А-ЯЁ]\.[ \t]*[А-ЯЁ]\.[ \t]+{WORD})"
_JUDGE = re.compile(
    rf"(?i:\b(?:в[ \t]+составе[ \t]+)?судь[яие][ \t]*[:—-]?[ \t]+"
    rf"(?:арбитражного[ \t]+суда[ \t]+(?:[а-яё-]+[ \t]+){{1,6}}?)?)(?P<name>{_JUDGE_NAME})"
)
_ISSUING_JUDGE_COURT = re.compile(
    rf"^[ \t]*судья[ \t\r\n]+(?P<court>арбитражного[ \t\r\n]+суда[ \t\r\n]+"
    rf"(?P<region>(?:[а-яё-]+[ \t\r\n]+){{1,4}}(?:области|края|республики|округа)))"
    rf"[ \t\r\n]+{_JUDGE_NAME}[ \t\r\n]*,", re.I | re.M,
)
_PRACTITIONER_ROLE = r"(?:(?:финансовым|конкурсным|временным|внешним|арбитражным)\s+)?управляющим"
_PRACTITIONER = re.compile(
    rf"(?im:{_CLAUSE_START}утвердить\s+)(?:"
    rf"(?i:{_PRACTITIONER_ROLE}\s+)(?P<after_role>{_NAME})(?=[ \t]*(?:[,.(;]|\r?\n|\Z))"
    rf"|(?P<before_role>{_NAME})(?i:\s+{_PRACTITIONER_ROLE}\b))",
)
_REFUSED_PRACTITIONER = re.compile(
    rf"{_CLAUSE_START}отказать\s+в\s+(?:утверждении|назначении)\s+"
    r"(?:кандидатуры\s+)?(?:финансового|арбитражного|конкурсного|внешнего|временного)\s+управляющего\b",
    re.I | re.M,
)
APPOINTMENT_EVIDENCE_KEY = '_appointment_evidence_v1'
APPOINTMENT_SOURCE_FIELDS = frozenset({
    'case_number', 'court', 'doc_date', 'hearing_date', 'debtor_name', 'applicant', 'practitioner',
})
APPOINTMENT_SELF_FILING_SOURCES = frozenset({'appointment:citizen-own-filing', 'appointment:self-filing'})


def _date_value(match: re.Match) -> str | None:
    try:
        if 'y' in match.re.groupindex and match['y']:
            value = date(int(match['y']), int(match['m']), int(match['d']))
        else:
            value = date(int(match['year']), MONTHS[match['month'].casefold()], int(match['day']))
    except ValueError:
        return None
    return value.strftime('%d.%m.%Y')


def _time_value(match: re.Match) -> str | None:
    hour, minute = int(match['hour']), int(match['minute'] or match['minutes'])
    return f'{hour:02d}:{minute:02d}' if hour < 24 and minute < 60 else None


def _named_debtor_filing_dates_agree(match: re.Match) -> bool:
    dates = {_date_value(_DATE.fullmatch(value)) for value in (match['receipt_date'], match['filing_date']) if value}
    return None not in dates and len(dates) <= 1


def _name_value(raw: str) -> str:
    name = NAME_TRIPLE.fullmatch(raw)
    normalized = morph.person_triplet(name.groups()) if name else None
    return ' '.join(normalized or raw.split())


def appointment_former_surname(raw: str) -> str | None:
    if match := re.search(_FORMER_NAME_SUFFIX, raw):
        name = re.sub(r'^[ \t]*ранее[ \t]*[-–—:]', '', match[0][1:-1], flags=re.I)
        return re.sub(r'\s+', '', name).casefold().replace('ё', 'е').translate(str.maketrans('‐‑', '--'))
    return None


def same_appointment_name(left: str, right: str) -> bool:
    return bool(left and right and ' '.join(_role_identity_key(left)).replace('ё', 'е')
                == ' '.join(_role_identity_key(right)).replace('ё', 'е'))


def appointment_preserves_fields(baseline: dict, combined: dict) -> bool:
    """Allow only a same-party applicant duplicate to disappear after a caption read."""
    debtor = combined.get('debtor_name', {}).get('value', '')
    return all(combined.get(name) == field or (
        name == 'applicant' and name not in combined and same_appointment_name(field['value'], debtor)
    ) for name, field in baseline.items())


def _party_evidence_current(text, start, end):
    """Keep roles in the court's own statement, outside reported requests/acts."""
    quote_check = _CAPTION_DAY_QUOTE.sub(r'\1 ', text)
    if not _outside_quotes(quote_check, start) or not _outside_quotes(quote_check, end):
        return False
    return _party_context_current(quote_check, start)


def _direct_court_findings(text, start, end):
    quote_check = _CAPTION_DAY_QUOTE.sub(r'\1 ', text)
    return next((
        match for match in _DIRECT_COURT_FINDINGS.finditer(text, start, end)
        if _outside_quotes(quote_check, match.start(), across_pages=True)
    ), None)


def _findings_caption_cases(header):
    header = header.split('\f', 1)[0]
    return {
        normalize_document_case_number(match[group])
        for pattern, group in (
            (_CAPTION_CASE_ROW, 'value'), (_DECISION_CASE_LINE, 'number'), (_CITY_DOCKET_ROW, 'value'),
        )
        for match in pattern.finditer(header)
        if _party_evidence_current(header, match.start(), match.end())
    }


def _party_label_identity(raw):
    citizen = _CITIZEN_PREFIX.match(raw)
    name = NAME_TRIPLE.match(raw, citizen.end() if citizen else 0)
    if name and (not raw[name.end():].strip(' \t,.') or _PARTY_DETAILS.match(raw[name.end():])):
        return _name_value(name[0]), name.start(), name.end()
    legal = LEGAL_PREFIX.match(raw)
    if legal and raw[legal.end():].lstrip()[:1] in _QUOTE_PAIRS:
        end = _quoted_name_end(raw)
        if end and _PARTY_DETAILS.match(raw[end:]):
            return ' '.join(raw[:end].split()), 0, end
    return _name_value(raw), 0, len(raw)


def _company_petition_parties(text, title, body, end):
    if not title or not body or not (match := _COMPANY_PETITION.match(text, body.start(), end)):
        return
    preface = text[title.end():body.start()]
    if ('\f' in preface + match[0] or preface.rsplit('\n', 1)[-1].strip()
            or preface.rstrip().endswith(':') or not _outside_quotes(text, match.start())):
        return
    start = match.end()
    rest = text[start:min(end, start + 700)].split('\f', 1)[0]
    company = LEGAL_PREFIX.match(rest)
    if not company or rest[company.end():].lstrip()[:1] not in _QUOTE_PAIRS:
        return
    company_end = _quoted_name_end(rest[:180])
    if company_end is None or not (debtor := _COMPANY_DEBTOR.match(rest, company_end)):
        return
    tail = debtor.end()
    if (dob := _DEBTOR_CAPTION_DOB.match(rest, tail)) and _date_value(dob):
        tail = dob.end()
        for _ in range(5):
            if _COMPANY_PETITION_END.match(rest, tail) or not (detail := _DEBTOR_CAPTION_DETAIL.match(rest, tail)):
                break
            if (ROLE_BOUNDARY.search(detail[0]) or _FOREIGN_BIOGRAPHY_PERSON.search(detail[0])
                    or any(_PATRONYMIC_SHAPE.fullmatch(name[3]) for name in NAME_TRIPLE.finditer(detail[0]))):
                break
            tail = detail.end()
    if _COMPANY_PETITION_END.match(rest, tail):
        company_start = start + len(rest) - len(rest.lstrip())
        yield 'applicant', ' '.join(rest[:company_end].split()), (company_start, start + company_end)
        yield 'debtor_name', _name_value(debtor['name']), (start + debtor.start('name'), start + debtor.end('name'))


def _citizen_own_filing(text, title, body, end):
    """Bind the named filer to the court's finding about this same petition."""
    if not title or not body or not (filing := _CITIZEN_FILING.match(text, body.start(), end)):
        return None
    preface = text[title.end():body.start()]
    # Some photographed captions read «12» as (12». Ignore only a stray
    # closing day quote on the caption's own date line, never in party text.
    quote_check = text[:title.end()] + _CAPTION_DAY_QUOTE.sub(r'\1 ', preface) + text[body.start():]
    if ('\f' in preface + filing[0] or preface.rsplit('\n', 1)[-1].strip()
            or preface.rstrip().endswith(':') or not _outside_quotes(quote_check, filing.start())
            or not _date_value(filing) or ROLE_BOUNDARY.search(filing['bio'])
            or _FOREIGN_BIOGRAPHY_PERSON.search(filing['bio'])
            or any(_PATRONYMIC_SHAPE.fullmatch(name[3]) for name in NAME_TRIPLE.finditer(filing['bio']))):
        return None
    finding = _FILING_COMPLIANCE.match(text, filing.end(), end)
    if not finding or '\f' in finding[0] or not _outside_quotes(quote_check, finding.end('articles')):
        return None
    # An explicit finding under the citizen's filing provision is required.
    # A generic citation, later discussion, or a joint recital with 213.5 is insufficient.
    articles = finding['articles']
    if ((finding['owner'] or '').casefold() != 'кредитора' and _SELF_FILING_ARTICLE.search(articles)
            and not _CREDITOR_FILING_ARTICLE.search(articles)):
        return filing
    return None


def _filed_with_court(prefix):
    """Accept a direct court-filing lead with one valid date on either side."""
    if '\f' in prefix:
        return False
    prefix = prefix.strip()
    leading = _DATE.match(prefix)
    if leading:
        if not _date_value(leading):
            return False
        prefix = re.sub(r'^\s*(?:г\.|года)\s+', '', prefix[leading.end():], count=1, flags=re.I)
    court = _FILED_WITH_COURT.fullmatch(prefix)
    if not court:
        return False
    trailing_date = court['d'] or court['day']
    return not (leading and trailing_date) and (not trailing_date or bool(_date_value(court)))


def _debtor_filing_decision(text, title, end):
    """Bind the court's finding about the debtor's own application to its named filer."""
    if not title or not (narrative := _COURT_FINDINGS.search(text, title.end(), end)):
        return None
    limit = min(end, narrative.end() + 1400)
    match = _APPLICATION.search(text, narrative.end(), limit)
    if not (match and match['pronoun'] and re.match(r'поступил[оа]\s+заявление\b', match[0], re.I)
            and _filed_with_court(text[narrative.end():match.start()])
            and not re.search(r'\b(?:не|от\s+имени|в\s+интересах|кредитор[а-яё]*)\b',
                              text[narrative.end():match.start()], re.I)
            and _outside_quotes(text, narrative.start()) and _outside_quotes(text, match.start())):
        return None
    for start in re.finditer(r'^[ \t]*заявление\b', text[match.end():limit], re.I | re.M):
        position = match.end() + start.start()
        context = text[match.end():position]
        finding = (_FILING_COMPLIANCE.match(text, position, limit)
                   or _FILING_OWNER_SUBMISSION.match(text, position, limit))
        diverted = re.search(
            r"\b(?:друг[а-яё]*|ин(?:ое|ого|ому|ом|ые|ых))\s+заявлени[а-яё]*\b"
            r"|\bзаявител[а-яё]*\b[^.;\f]{0,80}\b(?:утвержда[а-яё]*|полага[а-яё]*|"
            r"указал[а-яё]*|указыва[а-яё]*|изложил[а-яё]*)\b"
            r"|\b(?:по\s+(?:утверждению|мнению|словам)|со\s+слов)\s+заявител[а-яё]*\b",
            context, re.I,
        )
        if (len(context) > 350 or '\f' in context or _CAPTION_CITIZEN_CONFLICT.search(context)
                or _APPLICATION.search(context) or diverted):
            return None
        if (context.rstrip().endswith('.') and finding
                and (finding['owner'] or '').casefold() in {'должника', 'должником'}
                and '\f' not in finding[0]
                and _party_evidence_current(text, position, finding.end('articles'))
                and _ARTICLE_LIST.fullmatch(finding['articles'])
                and _SELF_FILING_ARTICLE.search(finding['articles'])
                and not _CREDITOR_FILING_ARTICLE.search(finding['articles'])):
            return match
    return None


def debtor_filing_contradicts(text):
    """Recognize adverse filing findings even when no complete role was parsed."""
    end = min(len(text), 5000)
    heading = _operative(text)
    if heading:
        end = min(end, heading.start())
    for start in re.finditer(r'(?im)^[ \t]*заявление\b', text[:end]):
        match = (_FILING_COMPLIANCE.match(text, start.start(), end)
                 or _FILING_OWNER_SUBMISSION.match(text, start.start(), end))
        if match and ((match['owner'] or '').casefold() in {'кредитора', 'кредитором'} or _CREDITOR_FILING_ARTICLE.search(match['articles'])):
            return True
    return False


def appointment_repeated_role_conflict(text):
    return bool(re.search(r'\b(?:от\s+(?:имени|представителя)|в\s+интересах|по\s+доверенности|'
                          r'должником\s+является|заявление\s+подано\s+(?:конкурсным\s+)?кредитором|'
                          r'заявление\s+подписано\s+уполномоченным\s+органом|'
                          r'заявление\s+касается\s+банкротства\s+(?:ооо|пао|ао|ип))\b', text, re.I)
                or debtor_filing_contradicts(text))


_FILING_REJECTED = re.compile(
    r'\b(?:в\s+принятии\s+(?:этого\s+)?заявления\s+отказать|отказать\s+в\s+принятии|'
    r'возвратить\s+заявление|заявление\b[^.;\f]{0,150}\bвозвратить|'
    r'оставить\s+заявление\s+без\s+(?:движения|рассмотрения))\b', re.I,
)
_OPENING_ACCEPTANCE_END = re.compile(
    r"[ \t\r\n]*\)?[ \t\r\n]+(?:к\s+производству(?:\s+арбитражного\s+суда)?"
    r"|и\s+возбудить\s+производство\s+по\s+делу\s+о\s+банкротстве)"
    r"[ \t]*(?:[.;]|(?=\r?\n|\Z))", re.I,
)


def appointment_repeated_filer(text):
    """Locate a possible self-filer for comparison of independent review reads."""
    heading = _operative(text)
    if not heading or '\f' in text[:heading.start()]:
        return None
    title = _TITLE.search(text, 0, min(1600, heading.start()))
    subtitle = (_DEBTOR_TARGET_TITLE.search(text, title.end(), min(title.end() + 220, heading.start()))
                if title else None)
    if not subtitle or not _party_evidence_current(text, subtitle.start(), subtitle.end()):
        return None
    findings = _COURT_FINDINGS.search(text, title.end(), heading.start())
    body = _BODY.search(text, title.end(), findings.start()) if findings else None
    filing = _APPLICATION.search(text, findings.end(), heading.start()) if findings else None
    if not (body and filing and filing['pronoun'] and not filing['creditor']
            and re.match(r'поступил[оа]\s+заявление\b', filing[0], re.I)
            and _FILED_WITH_COURT.fullmatch(text[findings.end():filing.start()])
            and _party_evidence_current(text, filing.start(), filing.end())
            and _party_evidence_current(text, body.start(), body.end())
            and not _CAPTION_NAMED_ADVERSE_ROLE.search(text[title.end():heading.start()])):
        return None
    named = re.compile(
        rf"(?i:\s*(?:\d{{1,2}}[.)]\s*)?принять\s+заявление\s+)(?P<name>{_NAME})"
        r"(?i:\s+о\s+признании\s+(?P<pronoun>его|е[её])\s+(?:несост[а-яё]{5,13}\s*\(\s*)?"
        r"банкротом\)?\s+к\s+производству(?:\s+арбитражного\s+суда)?[ \t]*(?:[.;]|(?=\r?\n|\Z)))",
    ).match(text, heading.end(), min(len(text), heading.end() + 350))
    name = _name_value(filing['name'])
    if (not named or not same_appointment_name(name, _name_value(named['name']))
            or '\f' in text[:named.end()] or not _party_evidence_current(text, named.start('name'), named.end())
            or named['pronoun'].casefold().replace('ё', 'е') != filing['pronoun'].casefold().split()[2].replace('ё', 'е')
            or appointment_caption_subject_conflicts(text[filing.start():heading.start()], name, '')):
        return None
    if appointment_repeated_role_conflict(text):
        return None
    if _FILING_REJECTED.search(text, named.end()):
        return None
    if opening_intro := _COMPANY_PETITION.match(text, body.start(), findings.start()):
        opening_tail = text[opening_intro.end():findings.start()].lstrip()
        if LEGAL_PREFIX.match(opening_tail) or re.match(
                r'(?:кредитор[а-яё]*|представител[а-яё]*|индивидуальн[а-яё]+\s+предпринимател[а-яё]*)\b', opening_tail, re.I):
            return None
        if (opening_name := re.match(_NAME, opening_tail)) and not same_appointment_name(
                name, _name_value(opening_name[0])):
            return None
    opening = _SELF_CAPTION_PERSON.match(text, body.start(), findings.start())
    identity = {}
    names = [filing['name'], named['name']]
    if opening:
        if (not same_appointment_name(name, _name_value(opening['name']))
                or not _party_evidence_current(text, opening.start(), opening.end())):
            return None
        names.append(opening['name'])
        details = opening['details'] or ''
        facts = detect_person_attributes(details, 0, len(details))
        if (_CAPTION_CITIZEN_CONFLICT.search(opening[0]) or _FOREIGN_BIOGRAPHY_PERSON.search(details)
                or any(_PATRONYMIC_SHAPE.fullmatch(m[3]) for m in NAME_TRIPLE.finditer(details))
                or any(field in facts.ambiguous_fields for field in ('birth_date', 'inn', 'snils'))):
            return None
        identity = {field: value for field in ('birth_date', 'inn', 'snils') if (value := getattr(facts, field))}
    aliases = {value for raw in names if (value := appointment_former_surname(raw))}
    if len(aliases) > 1:
        return None
    return {'value': name, 'source_start': named.start('name'), 'source_end': named.end('name'),
            'identity': identity, 'former_surname': next(iter(aliases), None)}


_DATED_PETITION = r"\d{1,2}[./-]\d{2}[./-]\d{4}"
_NAMED_FILING_ACTOR = re.compile(
    rf"(?im:\s*[|*_]*\s*заявитель\s*,\s*)(?P<name>{_NAME})"
    rf"(?i:\s*,\s*(?P<received>{_DATED_PETITION})\s+обратил(?:ся|ась)\s+в\s+арбитражный\s+суд"
    rf"(?:\s+[а-яё-]{{2,32}}){{0,5}}?\s+с\s+заявлением\s+от\s+(?P<filed>{_DATED_PETITION})"
    rf"\s+о\s+признании\s+(?P<pronoun>его|е[её])\s+{_BANKRUPT_STATE})",
)
_DEBTOR_PETITION_GROUNDS = re.compile(
    r'^[ \t]*в\s+обоснование\s+заявленных\s+требований\s+должник\s+'
    r'(?:сослал(?:ся|ась)|ссылается)\s+на\s+(?P<articles>[^«"\f]{0,170}?)'
    r'федерального\s+закона\s+(?:№?\s*127\s*[-–]\s*ф[з3]\b|[«"]?о\s+несостоятельности\b)', re.I | re.M,
)


def appointment_filing_actor(text, name, case):
    """Trace the initial applicant to the court's description of the same debtor's petition."""
    if '\f' in text or _operative(text) or appointment_repeated_role_conflict(text):
        return None
    title = _TITLE.search(text, 0, 1600)
    findings = _COURT_FINDINGS.search(text, title.end(), min(len(text), title.end() + 1400)) if title else None
    actor = _NAMED_FILING_ACTOR.match(text, findings.end()) if findings else None
    if (not actor or not _outside_quotes(text, title.start())
            or not same_appointment_name(name, _name_value(actor['name']))
            or appointment_caption_subject_conflicts(text, name, case)):
        return None
    dates = tuple(_DATE.fullmatch(actor[key]) for key in ('received', 'filed'))
    values = tuple(_date_value(match) if match else None for match in dates)
    if not all(values) or values[1].split('.')[::-1] > values[0].split('.')[::-1]:
        return None
    grounds = _DEBTOR_PETITION_GROUNDS.search(text, actor.end(), actor.end() + 650)
    if not grounds or not (_SELF_FILING_ARTICLE.search(grounds['articles'])
                           and not _CREDITOR_FILING_ARTICLE.search(grounds['articles'])):
        return None
    between = text[actor.end():grounds.start()]
    narrative = text[findings.start():grounds.end()]
    if (_CAPTION_CITIZEN_CONFLICT.search(narrative) or _APPLICATION.search(between)
            or re.search(r'\b(?:друг[а-яё]*|ин(?:ое|ого|ому|ом))\s+заявлени[а-яё]*\b', between, re.I)
            or not _party_evidence_current(narrative, actor.start('name') - findings.start(),
                                           grounds.end() - findings.start())):
        return None
    for label in _PARTY_LABEL.finditer(text):
        if not same_appointment_name(name, _party_label_identity(label['value'].strip(' \t,.'))[0]):
            return None
    # The scan can insert one unmatched closing curly quote at the end of the
    # caption petition. Only repair that isolated mark after an unquoted title.
    caption = text[title.end():findings.start()]
    quote_check = text
    if caption.count('”') == 1:
        clean = re.sub(r'(банкротом\)?[,.]?\s*)”', r'\1 ', caption, count=1, flags=re.I)
        quote_check = text[:title.end()] + clean + text[findings.start():]
    if not _party_evidence_current(quote_check, findings.start(), grounds.start()):
        return None
    return {'value': _name_value(actor['name']), 'span': actor.span('name'),
            'court_filing': (values[0], actor['pronoun'].casefold().replace('ё', 'е')),
            'former_surname': appointment_former_surname(actor['name']),
            'unquoted': _party_evidence_current(text, findings.start(), grounds.start())}


def appointment_requested_filer(text):
    """Locate a review-only filer explicitly named in their immediate relief request.

    The caller must qualify agreement between independent saved readings. This
    helper neither interprets the request as an order nor changes extraction.
    """
    heading = _operative(text)
    if not heading or '\f' in text:
        return None
    title = _TITLE.search(text, 0, min(1600, heading.start()))
    findings = _COURT_FINDINGS.search(text, title.end(), heading.start()) if title else None
    filing = _APPLICATION.search(text, findings.end(), heading.start()) if findings else None
    cases = ({case for case, *_ in _case_candidate_locations(text)}
             | {normalize_document_case_number(match['value']) for match in _CASE_LINE.finditer(text)})
    if (len(cases) != 1 or not filing or not _outside_quotes(text, title.start())
            or not filing['pronoun'] or filing['creditor']
            or not re.match(r'поступил[оа]\s+заявление\b', filing[0], re.I)
            or not _filed_with_court(text[findings.end():filing.start()])
            or not _party_evidence_current(text, findings.start(), findings.end())
            or not _party_evidence_current(text, filing.start(), filing.end())):
        return None
    request = re.compile(
        rf"(?i:\s*\)?\s*\.\s*)(?P<role>(?i:заявитель\s+просит\s*:\s*1[.)]\s*признать\s+)"
        rf"(?P<name>{_NAME})(?i:(?:\s*\(\s*ИНН\s*[:№]?\s*(?P<inn>\d{{12}})\s*\))?"
        rf"\s+(?:несостоятельн(?:ым|ой)\s*\(\s*банкротом\s*\)|банкротом))"
        rf")(?=[ \t]*(?:[.;,]|\r?\n|\Z|\s+и\b))",
    ).match(text, filing.end(), heading.start())
    name = _name_value(filing['name'])
    if (not request or not same_appointment_name(name, _name_value(request['name']))
            or not _outside_quotes(text, request.start('role')) or not _outside_quotes(text, request.end('role'))
            or _CAPTION_CITIZEN_CONFLICT.search(text[:request.end()])
            or _CAPTION_NAMED_ADVERSE_ROLE.search(text) or appointment_repeated_role_conflict(text)
            or appointment_caption_subject_conflicts(text, name, next(iter(cases)))):
        return None
    opening = _BODY.search(text, title.end(), findings.start())
    if opening and (intro := _COMPANY_PETITION.match(text, opening.start(), findings.start())):
        if LEGAL_PREFIX.match(text[intro.end():findings.start()]):
            return None
    facts = detect_person_attributes(text, filing.end('name'), filing.end())
    identity_fields = ('inn', 'snils', 'birth_date')
    if ((request['inn'] and request['inn'] != facts.inn)
            or any(field in facts.ambiguous_fields for field in identity_fields)):
        return None
    for label in _PARTY_LABEL.finditer(text):
        value, *_ = _party_label_identity(label['value'].strip(' \t,.'))
        if not same_appointment_name(name, value):
            return None
    for person in NAME_TRIPLE.finditer(text):
        if _PATRONYMIC_SHAPE.fullmatch(person[3]) and not same_appointment_name(name, _name_value(person[0])):
            return None
    if _FILING_REJECTED.search(text, request.end()):
        return None
    for acceptance in re.finditer(
            r'\bпринять\s+(?:к\s+производству\s+)?заявление\s+([^.;\n]+)', text[heading.end():], re.I):
        subject = acceptance[1]
        if re.match(r'(?:к\s+производству|о\s+признании\s+(?:е[её]|его)\b)', subject, re.I):
            continue
        named = re.match(_NAME, subject)
        if not named or not same_appointment_name(name, _name_value(named[0])):
            return None
    aliases = {value for raw in (filing['name'], request['name']) if (value := appointment_former_surname(raw))}
    if len(aliases) > 1:
        return None
    return {'value': name, 'case': next(iter(cases)), 'source_start': request.start('name'),
            'source_end': request.end('name'), 'role_source_start': request.start('role'),
            'role_source_end': request.end('role'), 'former_surname': next(iter(aliases), None),
            'identity': {field: getattr(facts, field) for field in identity_fields if getattr(facts, field)}}


def appointment_caption_subject(text):
    """Return only a review candidate for the implicit person in an opening petition."""
    first = text.split('\f', 1)[0]
    title = _TITLE.search(first, 0, 1600)
    if not title:
        return None
    body = _BODY.search(first, title.end(), min(len(first), title.end() + 1000))
    if not body or not (filing := _CAPTION_CITIZEN_REFERENT.match(first, body.start())):
        return None
    preface = first[title.end():body.start()]
    same_line = preface.rsplit('\n', 1)[-1]
    if (same_line.strip() and not _JUDGE.search(same_line)) or preface.rstrip().endswith(':'):
        return None
    quote_check = first[:title.end()] + _CAPTION_DAY_QUOTE.sub(r'\1 ', preface) + first[body.start():]
    if not _outside_quotes(quote_check, filing.start()) or not _outside_quotes(quote_check, filing.end()):
        return None
    bio = filing['bio']
    born = _DATE.search(bio, 0, 75)
    identity_details = sum(bool(re.search(pattern, bio, re.I)) for pattern in (
        r"\bместо\s+рождения\b", r"\bинн\s*[:№]?\s*\d", r"\bснилс\s*[:№]?\s*\d",
        r"\bадрес\s+(?:регистрации|проживания)\b",
    ))
    if (not born or not _date_value(born) or identity_details < 2
            or not re.fullmatch(r"\s*(?:дата\s+рождения\s*[:—-]\s*)?", bio[:born.start()], re.I)
            or _CAPTION_CITIZEN_CONFLICT.search(same_line + filing[0])
            or _FOREIGN_BIOGRAPHY_PERSON.search(bio)
            or any(_PATRONYMIC_SHAPE.fullmatch(name[3]) for name in NAME_TRIPLE.finditer(bio))):
        return None
    tail = first[filing.end():min(len(first), filing.end() + 620)]
    if re.search(r"\bзаявлени[а-яё]+\s+(?:(?:конкурсного|финансового)\s+)?"
                 r"(?:кредитор[а-яё]*|уполномоченного\s+органа|представител[а-яё]*)\b", preface + tail, re.I):
        return None
    cases = {case for case, *_ in _case_candidate_locations(text)}
    field = extract_appointment_fields([text]).get('case_number', {})
    if len(cases) != 1 or field.get('value') not in cases:
        return None
    return {'value': _name_value(filing['name']), 'case': field['value'],
            'source_start': filing.start('name'), 'source_end': filing.end('name')}


def appointment_caption_subject_conflicts(text, candidate, case):
    """Do not turn an inferred role into a substitute for competing evidence."""
    if ({value for value, *_ in _case_candidate_locations(text)}
            | {normalize_document_case_number(match['value']) for match in _CASE_LINE.finditer(text)}) - {case}:
        return True
    return bool(_CAPTION_NAMED_ADVERSE_ROLE.search(text) or any(
        not same_appointment_name(candidate, _name_value(match['name']))
        for match in _CAPTION_OTHER_SUBJECT.finditer(text)
    ))


def citizen_filing_conflicts(texts, candidate):
    """An incomplete role result can still contain a conflicting named filing."""
    for text in texts:
        for filing in _CITIZEN_FILING.finditer(text, 0, min(len(text), 5000)):
            if '\f' in filing[0]:
                continue
            finding = _FILING_COMPLIANCE.match(text, filing.end())
            if not same_appointment_name(_name_value(filing['name']), candidate) or (
                    finding and '\f' not in finding[0] and _CREDITOR_FILING_ARTICLE.search(finding['articles'])):
                return True
    return False


def appointment_filing_biography(text: str):
    """Link an opening caption biography to the court's literal self-filer."""
    first_page = text.split('\f', 1)[0]
    title = _TITLE.search(first_page, 0, 1600)
    if not title or not _party_evidence_current(first_page, title.start(), title.end()):
        return None
    body = _BODY.search(first_page, title.end(), min(len(first_page), title.end() + 1000))
    caption = _SELF_CAPTION_PERSON.match(first_page, body.start()) if body else None
    if not caption or not caption['details'] or _CAPTION_CITIZEN_CONFLICT.search(caption[0]):
        return None
    if (_REFERENCED_DECISION_TITLE.search(first_page, 0, title.start())
            or _DETERMINATION_DATE_REFERENCE.search(first_page, 0, title.start())
            or _APPEAL_ARGUMENT_INTRO.search(first_page, 0, caption.end())
            or _REPRODUCED_ORDER.search(first_page, 0, caption.end())
            or not _party_evidence_current(first_page, caption.start(), caption.end())):
        return None

    findings = _COURT_FINDINGS.search(first_page, caption.end())
    if not findings or not re.fullmatch(r'[ \t\r\n,.)]*', first_page[caption.end():findings.start()]):
        return None
    filing = _NAMED_DEBTOR_FILER.search(first_page, findings.end())
    if (not filing or first_page[findings.end():filing.start()].strip()
            or not _named_debtor_filing_dates_agree(filing)
            or not _party_evidence_current(text, filing.start(), filing.end())):
        return None
    literal_name = tuple(filing['name'].split())
    caption_name = morph.review_person_triplet(tuple(caption['name'].split()))
    if not caption_name or caption_name.parts != literal_name:
        return None

    heading = _operative(text)
    if not heading or heading.start() < filing.end() or _FILING_REJECTED.search(text, heading.end()):
        return None
    before_order = text[:heading.start()].replace('\f', '\n')
    if (not _outside_quotes(before_order, len(before_order))
            or _APPEAL_ARGUMENT_INTRO.search(before_order)
            or _REPRODUCED_ORDER.search(before_order)):
        return None
    dockets = [match for match in _CASE_LINE.finditer(text, 0, body.start())
               if _party_evidence_current(text, match.start(), match.end())]
    if len(dockets) != 1:
        return None
    docket = normalize_document_case_number(dockets[0]['value'])
    if (_case_candidates(text) != {docket}
            or appointment_caption_subject_conflicts(text[filing.start():heading.start()], filing['name'], docket)
            or debtor_filing_contradicts(text)):
        return None
    acceptance = _APPLICATION.search(text, heading.end(), min(len(text), heading.end() + 500))
    completion = _OPENING_ACCEPTANCE_END.match(text, acceptance.end()) if acceptance else None
    if (not acceptance or not completion or acceptance['creditor']
            or not re.match(r'принять\s+заявление\b', acceptance[0], re.I)
            or not re.fullmatch(r'\s*(?:\d{1,2}[.)]\s*)?', text[heading.end():acceptance.start()])
            or not (acceptance['pronoun'] or acceptance['self'])
            or acceptance['name'].split() != caption['name'].split()
            or '\f' in text[heading.end():completion.end()]
            or not _outside_quotes(text[heading.end():completion.end()], completion.end() - heading.end())):
        return None
    return filing, caption.span('details')


def _direct_act_context(text, end):
    return (_outside_quotes(text, end, across_pages=True)
            and sum(1 for pattern in (_DECISION_TITLE, _OTHER_ACT_TITLE)
                    for _ in pattern.finditer(text, 0, end)) == 1
            and not any(pattern.search(text, 0, end) for pattern in (
                _CAPTION_REPORT, _APPEAL_ARGUMENT_INTRO, _REPRODUCED_ORDER,
                _REPORTS_PREVIOUS_ACT, _REPORTED_DRAFT_ACT,
            )))


def appointment_review_debtor_biography(text: str, case: str):
    """Find an opening order's debtor caption with an explicit role or direct filing finding."""
    first = text.split('\f', 1)[0]
    title = _TITLE.search(first, 0, 1600)
    if not title or not _party_evidence_current(first, title.start(), title.end()):
        return None
    body = _BODY.search(first, title.end(), min(len(first), title.end() + 1000))
    caption = _CAPTION_REVIEW_DEBTOR.match(first, body.start()) if body else None
    if (not caption or first[first.rfind('\n', title.end(), caption.start()) + 1:caption.start()].strip()
            or _findings_caption_cases(first[:body.start()]) != {case}
            or _case_candidates(text) != {case}
            or len(list(_appointment_caption_dates(first[:body.start()], title))) != 1
            or _CAPTION_CITIZEN_CONFLICT.search(caption[0])):
        return None
    request_pattern = _PETITION_SELF_REQUEST if caption['label'] else _CAPTION_UNNAMED_REQUEST
    request = request_pattern.match(first, caption.end())
    if not request or not _party_evidence_current(first, caption.start(), request.end()):
        return None
    name = NAME_TRIPLE.fullmatch(caption['name'])
    reviewed = morph.review_person_triplet(name.groups()) if name else None
    if not reviewed or reviewed.uncertain:
        return None
    feminine = reviewed.parts[2].casefold().endswith('а')
    if (feminine and request['male']) or (not feminine and request['female']):
        return None
    findings = _COURT_FINDINGS.search(first, request.end())
    heading = _operative(text)
    if (not findings or not re.fullmatch(r'[ \t\r\n,.)]*', first[request.end():findings.start()])
            or not heading or heading.start() < findings.end()
            or _COURT_FINDINGS.search(text, findings.end(), heading.start())
            or not (order := _ACCEPT_REFERRED_PETITION.match(text, heading.end()))
            or '\f' in text[heading.end():order.end()] or _FILING_REJECTED.search(text, order.end())
            or _REJECT_REFERRED_PETITION.search(text, order.end())
            or not _direct_act_context(text, order.end())
            or appointment_repeated_role_conflict(text[:heading.start()])
            or _CAPTION_CITIZEN_CONFLICT.search(text, findings.end(), heading.start())):
        return None
    if not caption['label']:
        filing = _DIRECT_CITIZEN_COMPLIANCE.match(first, findings.end())
        if (not filing or filing.end() > heading.start()
                or not _SELF_FILING_ARTICLE.search(filing['articles'])
                or _CREDITOR_FILING_ARTICLE.search(filing['articles'])):
            return None
    expected = ' '.join(reviewed.parts)
    if (appointment_caption_subject_conflicts(text[request.end():], expected, case)
            or any(not same_appointment_name(_party_label_identity(label['value'])[0], expected)
                   for label in _PARTY_LABEL.finditer(text))):
        return None
    return caption, reviewed.parts


def _debtor_biography_fields(text: str, start: int, end: int):
    bio = text[start:end]
    boundaries = [match.start() for pattern in (ROLE_BOUNDARY, _FOREIGN_BIOGRAPHY_PERSON)
                  if (match := pattern.search(bio))]
    boundaries.extend(match.start() for match in NAME_TRIPLE.finditer(bio) if _PATRONYMIC_SHAPE.fullmatch(match[3]))
    if boundaries:
        end = start + min(boundaries)
        bio = text[start:end]
    fields = detect_person_attributes(text, start, end)
    for field, label in _BIOGRAPHY_LABELS.items():
        span = getattr(fields, field + '_location')
        if span and label.search(text[start:span[0]]):
            yield 'debtor_' + field, getattr(fields, field), span
    postal = _operative_postal_address(bio)
    if postal:
        value, kind, (left, right), partial = postal
        if kind == 'registration' and not partial:
            yield 'debtor_registration_address', value, (start + left, start + right)
    elif (fields.address_kind == 'registration' and not fields.address_partial and fields.address_location
          and _REGISTRATION_LABEL.search(text[start:fields.address_location[0]])):
        yield 'debtor_registration_address', fields.address, fields.address_location


def _readings(variants):
    if not isinstance(variants, list) or not 1 <= len(variants) <= 5:
        return []
    return variants if all(isinstance(text, str) and len(text) <= 200_000 for text in variants) else []


_JURISDICTION_SUFFIX = re.compile(
    r"[ \t]*\r?\n[ \t]*(?:области|края|республики|(?:автономного[ \t]+)?округа)\b"
    r"(?=[ \t]*(?:[.,;]|\r?\n|\Z))", re.I,
)
_REGION_ADJECTIVE_END = re.compile(r"(?:ского|ской|ного|ной|ового|овой)$", re.I)
_CLIPPED_COURT_END = re.compile(
    r"(?:^|\s)(?:[а-яё]|обл|респ|окр|кра|города)$"
    r"|(?:ского|ской|ного|ной|ового|овой)\s+[а-яё]{1,3}$", re.I,
)
_NAMED_JURISDICTION = re.compile(
    r"Арбитражный суд (?:(?:Республики|города) [а-яё-]+(?: [а-яё-]+){0,3}"
    r"|[а-яё-]+(?: [а-яё-]+){0,3} (?:области|края|округа)"
    r"|(?:[а-яё-]+ ){0,3}[а-яё-]+(?:ской|ной|овой) Республики)", re.I,
)


def _appointment_courts(header):
    """Withhold recognizable fragments and complete wrapped literal issuers."""
    for name, start, end in _court_candidates(header):
        if _CLIPPED_COURT_END.search(name):
            continue
        if _REGION_ADJECTIVE_END.search(name):
            # Expand only from the physical next line and only a literal
            # administrative ending. Corrupted one-letter tokens never qualify.
            if not (suffix := _JURISDICTION_SUFFIX.match(header, end)):
                continue
            end = suffix.end()
            name = ' '.join(header[start:end].split())
        if name.casefold().endswith(' республики'):
            if ('\f' in header[:end] or not _NAMED_JURISDICTION.fullmatch(name)
                    or not _outside_quotes(header, start)
                    or not _outside_quotes(header, end) or not _party_context_current(header, start)
                    or _REFERENCED_DECISION_TITLE.search(header, 0, start)):
                continue
        if re.fullmatch(r"Арбитражный суд(?: [А-ЯЁа-яё-]+){1,6}", name, re.I) and not re.search(
            r"\b(?:суд\s+суд|заявление|официальн\w*\s+сайт)\b", name, re.I
        ):
            yield name, start, end


def _discard_court_fragments(header, courts, title, cases, act_dates):
    """Keep a dated masthead when only incomplete lines recur after its metadata."""
    if len(courts) < 2 or not title or len(cases) != 1 or len(act_dates) != 1:
        return courts
    _, case_start, case_end = cases[0]
    _, date_start, date_end = act_dates[0]
    metadata_end = max(case_end, date_end)
    if ('\f' in header[:metadata_end] or min(case_start, date_start) < title.end()
            or not _outside_quotes(_CAPTION_DAY_QUOTE.sub(r'\1 ', header), date_start)
            or not _outside_quotes(header, case_start)):
        return courts

    masthead, *later = courts
    name, start, end = masthead
    if (end > title.start() or not _NAMED_JURISDICTION.fullmatch(name)
            or header[header.rfind('\n', 0, start) + 1:start].strip()
            or not _outside_quotes(header, start) or not _outside_quotes(header, title.start())
            or _REFERENCED_DECISION_TITLE.search(header, 0, title.start())
            or _REPRODUCED_ORDER.search(header, 0, metadata_end)
            or not _party_context_current(header, metadata_end)):
        return courts
    for value, left, right in later:
        line_start = header.rfind('\n', 0, left) + 1
        line_end = header.find('\n', right)
        if (left < metadata_end or '\f' in header[:right] or len(value.split()) != 3
                or not name.casefold().startswith(value.casefold())
                or header[line_start:left].strip()
                or header[right:line_end if line_end != -1 else len(header)].strip()):
            return courts
    return [masthead]


def _appointment_caption_dates(header, title):
    for pattern in (_DATE, _DOTTED_CAPTION_DATE):
        for match in pattern.finditer(header, title.end()):
            line_start = max(title.end(), header.rfind('\n', title.end(), match.start()) + 1)
            suffix = header[match.end():].split('\n', 1)[0]
            if ((pattern is _DATE or ('\f' not in header[title.start():match.end()]
                                      and _outside_quotes(header, match.start())))
                    and _DATE_CAPTION_PREFIX.fullmatch(header[line_start:match.start()])
                    and not _FILING_DATE_SUFFIX.search(suffix) and (day := _date_value(match))):
                yield day, *match.span()


def _operative(text):
    headings = list(_HEADING.finditer(text))
    if len(headings) != 1:
        return None
    (heading,) = headings
    prefix = text[max(0, heading.start() - 270):heading.start()]
    return None if _QUOTED_HEADING.search(prefix) or _COPIED_ACT_INTRO.search(prefix) else heading


def _outside_operative_quotes(text, start, position):
    return _outside_quotes(text[start:position], position - start, across_pages=True)


def _decision_quote_scope(text, start):
    """Keep offsets while repairing a repeated SRO name in one printed decision."""
    matches = list(_DECISION_SRO_QUOTE.finditer(text))
    if len(matches) != 2 or not _decision_full_text_date(text):
        return text
    before, after = matches
    if (not before.end() < start < after.start()
            or " ".join(before['name'].casefold().split()) != " ".join(after['name'].casefold().split())
            or not _outside_quotes(text, before.start(), across_pages=True)):
        return text
    if not _CURRENT_MANAGER_MEMBERSHIP.search(text, start, after.start()):
        acting = _ACTING_COMPANY_MEMBERSHIP.search(text, start, after.start())
        company = _opening_company(acting['company'], allow_labeled_address=True) if acting else None
        if not company or acting['company'][company[1].end():].strip():
            return text
        recognition = _DECISION_RECOGNITION_ORDER.search(text, start, acting.start())
        recognized = (_opening_company(text[recognition.end():acting.start()], allow_labeled_address=True)
                      if recognition and not text[start:recognition.start()].strip() else None)
        if (not recognized or _corporate_name_key(recognized[0]) != _corporate_name_key(company[0])
                or recognized[2][:2] != company[2][:2]):
            return text
    chars = list(text)
    for match in matches:
        chars[match.start('opening')] = ' '
    repaired = ''.join(chars)
    return repaired if _direct_act_context(repaired, after.end()) else text


def _pdf_manager_quote_scope(text: str, start: int) -> str:
    managers = list(_operative_instructions(_PRACTITIONER, text, start))
    if len(managers) != 1 or not _outside_operative_quotes(text, start, managers[0].start()):
        return text
    manager = managers[0]
    membership = _PDF_MANAGER_MEMBERSHIP_QUOTE.match(text, manager.end(), manager.end() + 520)
    if not membership or "\f" in text[manager.start():membership.end()]:
        return text
    cases = _case_candidates(text)
    if len(cases) != 1:
        return text
    (case,) = cases
    short_case = case[:-4] + case[-2:]
    if any(normalize_document_case_number(match[0]) != short_case for match in
           re.finditer(rf"\b{_KAD_ABBREVIATED_CASE_TOKEN}\b", text, re.I)):
        return text
    unmatched = []
    for mark in re.finditer(r"[«»]", text):
        if mark[0] == "«":
            unmatched.append(mark.start())
        elif unmatched:
            unmatched.pop()
    openings = [membership.start("opening")]
    if openings[0] not in unmatched:
        return text
    if not _direct_act_context(text, manager.start()):
        previous = [
            match for match in _PDF_SRO_QUOTE.finditer(text, 0, start)
            if match.start("opening") in unmatched
            and " ".join(match["name"].casefold().split()) == " ".join(membership["name"].casefold().split())
        ]
        if len(previous) != 1:
            return text
        openings.append(previous[0].start("opening"))
    chars = list(text)
    for opening in openings:
        chars[opening] = " "
    repaired = "".join(chars)
    return repaired if _direct_act_context(repaired, manager.start()) else text


def _preceding_instruction_character(text, start, position, *, check_running_header):
    previous = position - 1
    while previous >= start and text[previous].isspace():
        previous -= 1
    if not check_running_header or previous < start or text[previous] in '.;':
        return previous
    page_break = text.rfind('\f', max(start, position - 180), position)
    if page_break < 0:
        return previous
    header = _RUNNING_CASE_HEADER.fullmatch(text, page_break + 1, position)
    title = _TITLE.search(text, 0, min(start, 1600))
    if (not header or not title or '\f' in text[:title.start()]
            or (header['page'] and int(header['page']) != _source_page_at(text, position))
            or not _direct_act_context(text, position)):
        return previous
    case = normalize_document_case_number(header['value'])
    if _findings_caption_cases(text[:start]) != {case} or _case_candidates(text[:position]) != {case}:
        return previous
    before_page = page_break - 1
    while before_page >= start and text[before_page].isspace():
        before_page -= 1
    return before_page if before_page >= start and text[before_page] in '.;' else previous


def _operative_instructions(pattern, text, start, *, decision_quotes=None):
    quote_check = decision_quotes if decision_quotes is not None else text
    checked_acceptance = False
    for match in pattern.finditer(text, start):
        # The added petition-check wording is also common in quoted requests.
        if ((pattern is _HEARING or match.groupdict().get('petition_check'))
                and not _outside_operative_quotes(quote_check, start, match.start())):
            if not checked_acceptance:
                # Only a verified company's own name can have its unmatched
                # opener ignored. Leave quotation marks in the source intact.
                from .entity_extract import _accepted_company_evidence
                evidence = _accepted_company_evidence(text, 0)
                if evidence:
                    _, _, quote_check = evidence
                checked_acceptance = True
            if not _outside_operative_quotes(quote_check, start, match.start()):
                continue
        if quote_check is not text and not _party_context_current(quote_check, match.start()):
            continue
        if match.groupdict().get('claim_review'):
            preceding = text[:match.start()].replace('\f', '\n')
            cases = {case for case, _, _ in _case_candidate_locations(preceding)}
            if ('\f' in text[start:match.start()] or len(cases) != 1
                    or not _outside_quotes(preceding, len(preceding))
                    or not any(_outside_quotes(preceding, case.start())
                               for case in _CASE_LINE.finditer(preceding, 0, start))
                    or not _party_context_current(text, match.start())
                    or _REPRODUCED_ORDER.search(text, start, match.start())):
                continue
        if match.groupdict().get('case_hearing') or match.groupdict().get('results_hearing'):
            caption_cases = _findings_caption_cases(text[:start])
            if (len(caption_cases) != 1 or _case_candidates(text) != caption_cases
                    or '\f' in match[0] or not _direct_act_context(quote_check, match.start())
                    or not _party_context_current(quote_check, match.start())
                    or (match.groupdict().get('results_hearing')
                        and not _decision_full_text_date(text, next(iter(caption_cases))))):
                continue
        if match.groupdict().get('results_hearing'):
            from .entity_extract import IP_PREFIX, _DECISION_PERSON_PREFIX, _decision_entrepreneur_evidence

            if any((role := _DECISION_PERSON_PREFIX.match(text, lead.end())) and IP_PREFIX.match(role[0])
                   for lead in _DECISION_RECOGNITION_ORDER.finditer(text, start)):
                entrepreneur = _decision_entrepreneur_evidence(text, 0)
                person = _role_evidence(text).fio
                if not entrepreneur or (person and not same_appointment_name(person, entrepreneur[1]['debtor_name'].value)):
                    continue
        previous = _preceding_instruction_character(
            text, start, match.start(), check_running_header=pattern in (_HEARING, _HEARING_REVISION),
        )
        numbered = match['clause_number'] and (previous < start or text[previous] not in ':«„"\'')
        if numbered or previous < start or text[previous] in '.;':
            yield match
        elif pattern is _HEARING and text[previous] not in ':«„"\'' and '\n' in text[previous:match.start()]:
            # A new imperative can follow the end of an acceptance order whose
            # punctuation OCR lost. Do not promote arbitrary continuation lines.
            line_start = max(start, text.rfind('\n', start, previous) + 1)
            tail = text[line_start:previous + 1]
            acceptance = re.fullmatch(
                rf"(?:{_BANKRUPT_STATE}\)?\s+)?принять\s+к\s+(?:рассмотрению|производству)"
                r"(?:\s+арбитражного\s+суда)?(?:\s*,\s*(?P<opening>возбудить))?", tail.strip(), re.I,
            )
            if not acceptance:
                continue
            end = min(len(text), match.end() + 420)
            stop = _HEARING_STOP.search(text, match.end(), end)
            end = stop.start() if stop else end
            if acceptance['opening'] and not re.search(
                r"^[ \t]*производство\s+по\s+делу\s+о\s+банкротстве\b", text[match.end():end], re.I | re.M
            ):
                continue
            if (_outside_operative_quotes(quote_check, start, match.start())
                    and any(re.search(r'\bна\s*$', text[match.end():date.start()], re.I)
                            for date in _DATE.finditer(text, match.end(), end))):
                yield match


def _explicit_postponement_date(text, heading, revision):
    preface = text[heading.end():revision.start()]
    if not revision['postpone'] or preface.strip() or '\f' in preface + revision[0]:
        return None
    preamble = text[:heading.start()]
    before_heading = preamble.replace('\f', '\n')
    if not _outside_quotes(before_heading, len(before_heading)):
        older_pages, page_break, current_page = preamble.rpartition('\f')
        # A misread nested SRO name can leave a spurious opening mark.
        # Repair bounded quote pairs on earlier pages only.
        older_pages = _POSTPONED_ORGANIZATION_QUOTE.sub(r'\g<label> \g<name>', older_pages)
        before_heading = (older_pages + page_break + current_page).replace('\f', '\n')
        if not _outside_quotes(before_heading, len(before_heading)):
            return None
    if not _party_context_current(before_heading, len(before_heading)):
        return None
    limit = min(len(text), revision.end() + 120)
    prefix = _SCHEDULE_DATE_PREFIX.match(text, revision.end(), limit)
    date = _HEARING_DATE.match(text, prefix.end(), limit) if prefix else None
    return _date_value(date) if date else None


def has_hearing_appointment(variants: list[str]) -> bool:
    """Check whether an operative clause identifies a hearing even if its schedule is unreadable."""
    return any(
        _BANKRUPTCY.search(text) and (heading := _operative(text))
        and any(next(_operative_instructions(pattern, text, heading.end()), None)
                for pattern in (_HEARING, _HEARING_REVISION))
        for text in _readings(variants)
    )


def _hearing_clause_end(text, start):
    limit = min(len(text), start + 420)
    boundary = _HEARING_STOP.search(text, start, limit)
    return boundary.start() if boundary else limit


def operative_hearing_dates(text):
    """Keep literal dates from unresolved operative clauses for conflict checks."""
    if not _readings([text]) or not _BANKRUPTCY.search(text) or not (heading := _operative(text)):
        return
    hearings = list(_operative_instructions(_HEARING, text, heading.end()))
    if not hearings:
        revisions = list(_operative_instructions(_HEARING_REVISION, text, heading.end()))
        if len(revisions) == 1 and (day := _explicit_postponement_date(text, heading, revisions[0])):
            yield day
    for hearing in hearings:
        start = hearing.end()
        for match in _HEARING_DATE.finditer(text, start, _hearing_clause_end(text, start)):
            if _outside_operative_quotes(text, start, match.start()) and (value := _date_value(match)):
                yield value


def appointment_task_proposal(
    variants: list[str], read_caption=None, *, verified_decision_date: tuple[str, int, int] | None = None,
) -> dict | None:
    """Provide source-bound OCR evidence for an explicit internal draft action."""
    readings = _readings(variants)
    patterns = (_HEARING, _HEARING_REVISION, _PRACTITIONER, _REFUSED_PRACTITIONER)
    for text in readings:
        if not _BANKRUPTCY.search(text) or not (heading := _operative(text)):
            continue
        quote_scope = _decision_quote_scope(text, heading.end())
        if any(next(_operative_instructions(pattern, text, heading.end(), decision_quotes=quote_scope), None)
               for pattern in patterns):
            break
    else:
        return None
    proposed = extract_appointment_fields(
        readings, include_withheld=True, verified_decision_date=verified_decision_date,
    )
    cases = {case for text in readings for case, *_ in _case_candidate_locations(text)}
    if read_caption is not None and len(cases) == 1 and not {'case_number', 'doc_date', 'debtor_name'} <= proposed.keys():
        try:
            captions = read_caption()
        except (OSError, ValueError):
            captions = []
        supplemental = [text for text in _readings(captions)[:2]
                        if {case for case, *_ in _case_candidate_locations(text)} == cases]
        if supplemental:
            combined = extract_appointment_fields(readings, supplemental, include_withheld=True)
            if appointment_preserves_fields({name: proposed[name] for name in APPOINTMENT_SOURCE_FIELDS & proposed.keys()}, combined):
                proposed = combined
    if not {'case_number', 'doc_date'} <= proposed.keys():
        return None
    proposal = {'source': 'appointment-ocr:v1',
                'fields': {name: evidence for name, evidence in proposed.items() if name in APPOINTMENT_SOURCE_FIELDS}}
    if '_withheld_hearing_date' in proposed:
        proposal['schedule_issue'] = 'hearing_before_act'
    return proposal


def extract_appointment_fields(
    variants: list[str], caption_readings: list[str] | None = None, *, hearing_readings: list[str] | None = None,
    include_withheld: bool = False, verified_decision_date: tuple[str, int, int] | None = None,
) -> dict[str, dict]:
    """Return source-bound fields; one optional full rescan may fill a missing schedule.

    Evidence slots are primary readings, up to two captions, then the hearing rescan.
    """
    variants = _readings(variants)
    if not variants:
        return {}
    captions = _readings(caption_readings)[:2]
    proposals = defaultdict(list)
    paired_readings = set()
    revised_hearing = False
    schedule_types = set()
    claim_review_hearing = False
    current_hearing = False
    ambiguous_hearing = False
    recovered_company_hearing = False
    guarded_case_hearing = False
    repaired_schedule_readings = set()
    hearing_values = defaultdict(set)
    primary_cases = set()
    self_filers = set()
    for index, text in enumerate([*variants, *captions]):
        if index == len(variants):
            primary_cases = {item['value'] for item in proposals.get('case_number', ())}
        if not _BANKRUPTCY.search(text):
            continue
        heading = _operative(text)
        initial_end = min(heading.start() if heading else len(text), 5000)
        title = _TITLE.search(text, 0, initial_end)
        body = _BODY.search(text, title.end() if title else 0, initial_end)
        narrative = _direct_court_findings(text, title.end(), initial_end) if title else None
        header_end = min(body.start() if body else initial_end, (title.end() + 440) if title else 1900)
        if narrative:
            header_end = min(header_end, narrative.start())
        header = text[:header_end]
        title_petition = title and _DEBTOR_PETITION_TITLE.search(text, title.end(), header_end)

        def add(key, value, start, end, *, source='appointment:text'):
            if value:
                proposals[key].append({
                    'value': value, 'source': source, 'source_variant': index,
                    'source_start': start, 'source_end': end, 'source_page': _source_page_at(text, start),
                })

        cases = [(normalize_document_case_number(m['value']), *m.span('value')) for m in _CASE_LINE.finditer(header)]
        pdf_decision_date = verified_decision_date if not title and len(variants) == 1 and index == 0 else None
        decision_date = (pdf_decision_date or _decision_full_text_date(text)) if not title else None
        act_dates = list(_appointment_caption_dates(header, title)) if title else [decision_date] if decision_date else []
        short_case = False
        abbreviated = list(_SHORT_CAPTION_CASE.finditer(header))
        rows = [m for m in _CAPTION_CASE_ROW.finditer(header)
                if title and abs(m.start() - title.start()) <= 350 and '\f' not in header[:m.end()]
                and _outside_quotes(header, m.start())]
        if not cases and title:
            if rows:
                cases = [(normalize_document_case_number(m['value']), *m.span('value')) for m in rows]
            if not cases and len(abbreviated) == 1 and len({day for day, *_ in act_dates}) == 1:
                year = act_dates[0][0][-4:]
                row = abbreviated[0]
                if (row['year'] == year[-2:] and abs(row.start() - act_dates[0][1]) <= 150
                        and '\f' not in header[:max(title.end(), row.end(), act_dates[0][2])]
                        and _outside_quotes(_CAPTION_DAY_QUOTE.sub(r'\1 ', header), act_dates[0][1])
                        and _outside_quotes(header, row.start())):
                    number = normalize_document_case_number(row['value'])[:-2] + year
                    cases = [(number, *row.span('value'))]
                    short_case = True
            if not cases and not abbreviated:
                cases = [(v, start + title.end(), end + title.end())
                         for v, start, end in _case_candidate_locations(header[title.end():])]
        if abbreviated and cases:
            known = {case for case, *_ in cases} | {normalize_document_case_number(m['value']) for m in rows}
            if len(known) != 1 or any(normalize_document_case_number(m['value']) not in
                                      {case[:-4] + case[-2:] for case in known} for m in abbreviated):
                cases = []
        if index >= len(variants) and primary_cases:
            identified = {value for value, *_ in cases} or {
                normalize_document_case_number(match['value']) for match in _CASE_LINE.finditer(text)
            }
            if identified - primary_cases:
                continue
        if index < len(variants) or not primary_cases:
            for value, start, end in cases:
                add('case_number', value, start, end,
                    source='appointment:case-year' if short_case else 'appointment:text')
        courts = _discard_court_fragments(header, list(_appointment_courts(header)), title, cases, act_dates)
        for value, start, end in courts:
            add('court', value, start, end)
        if not courts and title and body and cases and len(act_dates) == 1:
            issuers = [m for m in _ISSUING_JUDGE_COURT.finditer(text, title.end(), body.start())
                       if '\f' not in text[:body.start()] and _outside_quotes(text, m.start())]
            if len(issuers) == 1 and not text[issuers[0].end():body.start()].strip():
                metadata_end = max(act_dates[0][2], *(stop for _, _, stop in cases))
                if re.fullmatch(r'[ \t\r\n.\u00a0]*(?:г\.?|года)?[ \t\r\n.\u00a0]*',
                                text[metadata_end:issuers[0].start()], re.I):
                    add('court', 'Арбитражный суд ' + ' '.join(issuers[0]['region'].split()),
                        *issuers[0].span('court'), source='appointment:issuing-judge')
        for match in _JUDGE.finditer(text, 0, min(initial_end, header_end + 280)):
            add('judge_name', ' '.join(match['name'].split()), *match.span('name'))
        for value, start, end in act_dates:
            add('doc_date', value, start, end)
        matches = list(_APPLICATION.finditer(text, 0, min(len(text), initial_end + 800)))
        matches.extend(_SELF_APPLICANT.finditer(text, 0, initial_end))
        matches.extend(_SELF_APPLICANT_WITH_BIO.finditer(text, 0, initial_end))
        case_tokens = ({case for case, *_ in cases}
                       | {case for case, *_ in _case_candidate_locations(text[:initial_end])}) if narrative else set()
        if (narrative and len(case_tokens) == 1
                and (short_case or case_tokens == _findings_caption_cases(header))
                and not _CAPTION_NAMED_ADVERSE_ROLE.search(text[title.end():narrative.start()])):
            current_case = next(iter(case_tokens))
            narrative_tail = text[narrative.end():initial_end]
            direct_start = narrative.end() + len(narrative_tail) - len(narrative_tail.lstrip())
            direct = _DIRECT_SELF_FILER.match(text, direct_start, initial_end)
            if (direct and not text[narrative.end():direct.start()].strip()
                    and '\f' not in text[title.start():direct.end()]
                    and not appointment_caption_subject_conflicts(text[direct.start():initial_end],
                                                                  _name_value(direct['name']), current_case)
                    and not any(debtor_filing_contradicts(reading) for reading in (*variants, *captions))):
                matches.append(direct)
            if not text[title.end():narrative.start()].rstrip().endswith(':'):
                for match in _NAMED_DEBTOR_FILER.finditer(text, narrative.end(), initial_end):
                    if (not text[narrative.end():match.start()].strip()
                            and '\f' not in text[title.start():match.end()] and _outside_quotes(text, match.start())
                            and _outside_quotes(text, match.end())
                            and not _CAPTION_CITIZEN_CONFLICT.search(match[0])
                            and _named_debtor_filing_dates_agree(match)
                            and not any(debtor_filing_contradicts(reading) for reading in (*variants, *captions))
                            and not appointment_caption_subject_conflicts(text[match.start():initial_end],
                                                                         _name_value(match['name']), current_case)):
                        matches.append(match)
        for match in matches:
            if '\f' in match[0] or not _party_evidence_current(text, match.start(), match.end()):
                continue
            if match.re is _APPLICATION and match['creditor'] and (match['self'] or match['pronoun']):
                continue
            if match.re is _APPLICATION and match['intro'] and (
                    not (match['self'] or match['debtor']) or not _outside_quotes(text, match.start())):
                continue
            if match.re is _SELF_APPLICANT_WITH_BIO:
                bio = match['bio']
                if (not _outside_quotes(text, match.start('name'))
                    or not _outside_quotes(text, match.end('bio')) or ROLE_BOUNDARY.search(bio)
                    or _FOREIGN_BIOGRAPHY_PERSON.search(bio)
                    or any(_PATRONYMIC_SHAPE.fullmatch(name[3]) for name in NAME_TRIPLE.finditer(bio))
                ):
                    continue
            name = _name_value(match['name'])
            if match.re is not _APPLICATION or match['self']:
                self_filers.add(name)
                source = 'appointment:self-filing' if _outside_quotes(text, match.start()) else 'appointment:text'
                add('debtor_name', name, *match.span('name'), source=source)
            elif (title_petition and match['pronoun'] and '\f' not in title_petition[0]
                  and not citizen_filing_conflicts([*variants, *captions], name)):
                self_filers.add(name)
                source = 'appointment:self-filing' if _outside_quotes(text, match.start()) else 'appointment:text'
                add('_debtor_petition_author', name, *match.span('name'), source=source)
            else:
                add('applicant', name, *match.span('name'))
                if match['debtor']:
                    add('debtor_name', _name_value(match['debtor']), *match.span('debtor'))
        for field, name, span in _company_petition_parties(text, title, body, initial_end):
            add(field, name, *span)
        if title and body and (own := _SELF_CAPTION_PERSON.match(text, body.start(), initial_end)):
            preface = text[title.end():body.start()]
            details = own['details'] or ''
            if ((own['self'] or own['role'] or title_petition)
                    and '\f' not in preface + own[0] and not preface.rsplit('\n', 1)[-1].strip()
                    and not preface.rstrip().endswith(':') and _party_evidence_current(text, own.start(), own.end())
                    and not ROLE_BOUNDARY.search(details) and not _FOREIGN_BIOGRAPHY_PERSON.search(details)
                    and not any(_PATRONYMIC_SHAPE.fullmatch(n[3]) for n in NAME_TRIPLE.finditer(details))):
                name = _name_value(own['name'])
                add('_caption_self_filing', name, *own.span('name'), source='appointment:self-filing')
        if (filing := _citizen_own_filing(text, title, body, initial_end)):
            name = _name_value(filing['name'])
            add('_citizen_own_filing', name, *filing.span('name'), source='appointment:citizen-own-filing')
        if (filing := _debtor_filing_decision(text, title, initial_end)):
            name = _name_value(filing['name'])
            if (not appointment_caption_subject_conflicts(text[:initial_end], name, cases[0][0] if len(cases) == 1 else '')
                    and not any(debtor_filing_contradicts(candidate) for candidate in (*variants, *captions))):
                add('_citizen_own_filing', name, *filing.span('name'), source='appointment:citizen-own-filing')
        for match in _PARTY_LABEL.finditer(text, 0, initial_end):
            if not _party_evidence_current(text, match.start(), match.start()):
                continue
            raw = match['value'].strip(' \t,.')
            field = 'applicant' if match['label'].casefold() == 'заявитель' else 'debtor_name'
            if not raw:
                continue
            start = text.index(raw, *match.span('value'))
            value, left, right = _party_label_identity(raw)
            add(field, value, start + left, start + right)
        for match in _DEBTOR_BIOGRAPHY.finditer(text, 0, initial_end):
            if '\f' in match[0] or not _party_evidence_current(text, match.start(), match.end()):
                continue
            add('debtor_name', _name_value(match['name']), *match.span('name'))
            for key, value, offsets in _debtor_biography_fields(text, *match.span('bio')):
                add(key, value, *offsets)
        if not heading or index >= len(variants):
            continue
        if pdf_decision_date:
            decision_quotes = _pdf_manager_quote_scope(text, heading.end())
            if decision_quotes is text:
                continue
        else:
            decision_quotes = _decision_quote_scope(text, heading.end()) if decision_date else text
        hearings = list(_operative_instructions(_HEARING, text, heading.end(), decision_quotes=decision_quotes))
        guarded_case_hearing = guarded_case_hearing or any(
            match.groupdict().get('case_hearing') or match.groupdict().get('results_hearing') for match in hearings
        )
        repaired_quote = any(
            not _outside_operative_quotes(text, heading.end(), match.start()) for match in hearings
        )
        recovered_company_hearing = recovered_company_hearing or repaired_quote
        revisions = list(_operative_instructions(_HEARING_REVISION, text, heading.end(), decision_quotes=decision_quotes))
        # A standalone postponement can directly state the new date. An older
        # scheduling clause or a second revision makes that interpretation unsafe.
        postponed = (not hearings and len(revisions) == 1
                     and bool(_explicit_postponement_date(text, heading, revisions[0])))
        if postponed:
            hearings = revisions
            schedule_types.add('postponement')
        elif hearings:
            schedule_types.add('initial')
        revised = bool(revisions) and not postponed
        revised_hearing = revised_hearing or revised
        ambiguous_hearing = ambiguous_hearing or len(hearings) > 1
        current_hearing = current_hearing or len(hearings) == 1
        if len(hearings) == 1 and not revised:
            start = hearings[0].end()
            limit = _hearing_clause_end(text, start)
            dates = [(value, m) for m in _HEARING_DATE.finditer(text, start, limit) if (value := _date_value(m))]
            times = [(value, m) for m in _TIME.finditer(text, start, limit) if (value := _time_value(m))]
            claim_review = hearings[0].groupdict().get('claim_review')
            case_hearing = hearings[0].groupdict().get('case_hearing') or hearings[0].groupdict().get('results_hearing')
            if claim_review or case_hearing or repaired_quote or pdf_decision_date:
                # Count every structural order before requiring a date. A
                # second order that states only a time still creates ambiguity.
                claim_review_hearing = claim_review_hearing or bool(claim_review)
                date_prefix = _SCHEDULE_DATE_PREFIX if claim_review or case_hearing else _COMPANY_SCHEDULE_DATE_PREFIX
                if pdf_decision_date:
                    prefix = (_PDF_MANAGER_REPORT_DATE_PREFIX.match(text, start, limit)
                              if repaired_quote and _direct_act_context(decision_quotes, hearings[0].start()) else None)
                else:
                    prefix = date_prefix.match(text, start, limit)
                if len(dates) != 1 or not prefix or dates[0][1].start() != prefix.end():
                    ambiguous_hearing = True
                    dates = []
                    times = []
            hearing_values['hearing_date'].update(value for value, _ in dates)
            hearing_values['hearing_time'].update(value for value, _ in times)
            ambiguous_hearing = ambiguous_hearing or len(dates) > 1 or len(times) > 1
            if len(dates) == 1:
                add('hearing_date', dates[0][0], *dates[0][1].span())
                if repaired_quote:
                    repaired_schedule_readings.add(index)
            if len(times) == 1:
                time_value, time_match = times[0]
                if not dates:
                    add('hearing_time', time_value, *time_match.span())
                elif len(dates) == 1:
                    date_value, date_match = dates[0]
                    earlier, later = sorted((date_match, time_match), key=lambda match: match.start())
                    if _SCHEDULE_CONNECTOR.fullmatch(text[earlier.end():later.start()]):
                        add('hearing_time', time_value, *time_match.span())
                        paired_readings.add((date_value, time_value))
        for match in _operative_instructions(_PRACTITIONER, text, heading.end()):
            name = 'after_role' if match['after_role'] else 'before_role'
            add('practitioner', _name_value(match[name]), *match.span(name))

    title_authors = proposals.pop('_debtor_petition_author', [])
    if title_authors and 'debtor_name' not in proposals:
        proposals['debtor_name'] = title_authors
    citizen_filings = [*proposals.pop('_citizen_own_filing', []), *proposals.pop('_caption_self_filing', [])]
    if (citizen_filings and 'debtor_name' not in proposals
            and all(any(same_appointment_name(applicant['value'], filing['value']) for filing in citizen_filings)
                    for applicant in proposals.get('applicant', ()))
            and not citizen_filing_conflicts([*variants, *captions], citizen_filings[0]['value'])):
        proposals['debtor_name'] = citizen_filings
        self_filers.update(row['value'] for row in citizen_filings)
    result = {}
    evidence = [*variants, *captions]
    for key, rows in proposals.items():
        primary = [row for row in rows if row['source_variant'] < len(variants)]
        choices = rows if key.startswith('debtor_') and key != 'debtor_name' else primary or rows
        if key in ('debtor_name', 'applicant', 'practitioner'):
            aliases = {name for row in rows if (name := appointment_former_surname(
                evidence[row['source_variant']][row['source_start']:row['source_end']]))}
            if len(aliases) > 1:
                continue
        if len({row['value'].casefold().replace('ё', 'е') for row in choices}) == 1:
            result[key] = choices[0]
    all_debtor_names = {row['value'].casefold().replace('ё', 'е') for row in proposals.get('debtor_name', ())}
    if len(all_debtor_names) > 1 or 'debtor_name' not in result:
        for key in tuple(result):
            if key.startswith('debtor_') and key != 'debtor_name':
                del result[key]
    if 'debtor_inn' in result or 'debtor_snils' in result:
        for field, numbers in _practitioner_identifiers(variants).items():
            key = 'debtor_' + field
            if key in result and digits(result[key]['value']) in numbers:
                del result[key]
    if 'applicant' not in proposals and 'case_number' in result:
        evidence = extract_applicant_evidence(variants, Field(value=result['case_number']['value']))
        if evidence and _party_evidence_current(variants[evidence['source_variant']],
                                                 evidence['source_start'], evidence['source_end']):
            result['applicant'] = {
                'value': evidence['name'], 'source': 'appointment:text',
                **{key: evidence[key] for key in ('source_variant', 'source_start', 'source_end', 'source_page')},
            }
    debtor = result.get('debtor_name', {}).get('value', '')
    applicant = result.get('applicant', {}).get('value', '')
    if self_filers and (not debtor or any(same_appointment_name(applicant, name) for name in self_filers)):
        result.pop('applicant', None)
    if 'hearing_date' in result and 'hearing_time' in result:
        pair = result['hearing_date']['value'], result['hearing_time']['value']
        if pair not in paired_readings:
            del result['hearing_time']
    revised_hearing = revised_hearing or len(schedule_types) > 1
    if recovered_company_hearing or guarded_case_hearing:
        ambiguous_hearing = ambiguous_hearing or any(len(values) > 1 for values in hearing_values.values())
    if guarded_case_hearing and len({case for text in variants for case in _case_candidates(text)}) != 1:
        ambiguous_hearing = True
    if revised_hearing or ((recovered_company_hearing or guarded_case_hearing) and ambiguous_hearing):
        result.pop('hearing_date', None)
        result.pop('hearing_time', None)
    if ('postponement' in schedule_types or claim_review_hearing) and 'hearing_date' not in result:
        result.pop('hearing_time', None)
    supplemental = _readings(hearing_readings)
    keys = ('hearing_date', 'hearing_time')
    cases = {row['value'] for row in proposals.get('case_number', ())
             if row['source_variant'] < len(variants)}
    if (len(supplemental) == 1 and current_hearing and not revised_hearing and not ambiguous_hearing
            and 'postponement' not in schedule_types and not _HEARING_REVISION.search(supplemental[0])
            and len(cases) == 1 and not all(key in result for key in keys)):
        # A full rescan supplies only a complete, case-bound schedule. It cannot
        # repair primary disagreements or introduce any other participant/field.
        recovered = extract_appointment_fields(supplemental)
        if (recovered.get('case_number', {}).get('value') in cases and all(key in recovered for key in keys)
                and all(not hearing_values[key] or hearing_values[key] == {recovered[key]['value']} for key in keys)
                and ('doc_date' not in result or 'doc_date' not in recovered
                     or result['doc_date']['value'] == recovered['doc_date']['value'])
                and ('doc_date' not in result or
                     tuple(map(int, reversed(recovered['hearing_date']['value'].split('.')))) >=
                     tuple(map(int, reversed(result['doc_date']['value'].split('.')))))):
            for key in keys:
                result.setdefault(key, {**recovered[key], 'source_variant': len(variants) + len(captions)})
    if 'doc_date' in result and 'hearing_date' in result:
        act = tuple(map(int, reversed(result['doc_date']['value'].split('.'))))
        hearing = tuple(map(int, reversed(result['hearing_date']['value'].split('.'))))
        if hearing < act:
            if result['doc_date']['source_variant'] >= len(variants):
                result.pop('doc_date')
            else:
                withheld = result.pop('hearing_date')
                reading = withheld['source_variant']
                if (include_withheld and reading in repaired_schedule_readings
                        and reading == result['doc_date']['source_variant']
                        and withheld['source_page'] == result['doc_date']['source_page']):
                    result['_withheld_hearing_date'] = withheld
                result.pop('hearing_time', None)
    return result
