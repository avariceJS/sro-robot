"""Owner-review projection of existing results, never authoritative extraction.

The maintained office occurrence projector supplies person candidates. This
adapter adds the research card schema and refuses conflicting identity bundles.
No OCR, application settings, database engine or external record is used.
"""
from __future__ import annotations
from copy import deepcopy
from dataclasses import asdict
from datetime import date
from difflib import SequenceMatcher
import hashlib
import json
import math
import re
from types import SimpleNamespace

from app.services.fields import review_fields_with_occurrence
from sro_robot.core.extract import (
    BANKRUPTCY_PERSON_NAME, CASE_NUMBER_TOKEN, INSOLVENCY_CASE_NAME, NAME_TRIPLE, _DECISION_DATE_PAIR, _DECISION_TITLE,
    _OPERATIVE_NAME, _OPERATIVE_RESIDENCE_LABEL, _OTHER_ACT_TITLE, _date_candidates, _decision_full_text_date,
    _outside_quotes, _page_window_end, _role_identity_key,
)
from sro_robot.core.validators import digits, normalize_case_number, valid_inn, valid_ogrn, valid_ogrnip, valid_snils
from .review_schema import (FIELDS, NAME_PARTS, APPOINTMENT_FIELDS, APPOINTMENT_REQUIRED,
                            CAPTION_RESCAN_PROTOCOL, FILING_CAPTION_PROTOCOL, HEARING_RESCAN_PROTOCOL, MARGIN_RESCAN_PROTOCOL,
                            PAGE_RESCAN_PROTOCOL, PARTY_RESCAN_PROTOCOL, SPREAD_RESCAN_PROTOCOL,
                            PRACTITIONER_APPOINTMENT_REQUIRED)

PROJECTION_VERSION = 'owner-review-card:v3'
KINDS = {'person', 'legal_entity', 'sole_proprietor'}
COMMON = ('entity_kind', 'case_number', 'doc_date', 'court', 'doc_type')
PERSON = NAME_PARTS + ('inn', 'snils', 'address', 'address_kind')
LEGAL = ('legal_name', 'short_name', 'legal_form', 'inn', 'ogrn', 'kpp', 'address', 'address_kind')
IP = ('debtor_name', 'inn', 'ogrnip', 'address', 'address_kind')
PARTY = set(FIELDS) - set(COMMON)
WARNING = 'Кандидат OCR для проверки; роль и принадлежность выбранному участнику подтвердите по оригиналу.'
ROLES = {'debtor', 'defendant', 'plaintiff', 'applicant', 'interested_party'}
PARTICIPANTS = {'entity_participant', 'caption_participant'}
EXPERT_VERSION = 'expert-verdict:v3'
EXPERT_FIELDS = {
    'person': ('fio_raw', 'inn', 'snils', 'address', 'case_number', 'doc_date'),
    'legal_entity': ('legal_name', 'inn', 'ogrn', 'address', 'case_number', 'doc_date'),
    'sole_proprietor': ('debtor_name', 'inn', 'ogrnip', 'address', 'case_number', 'doc_date'),
}
_BANKRUPTCY_TERMS = re.compile(r"банкрот|несостоятельност|конкурсн\w+\s+производств", re.I)
_EXPERT_RESIDENCE_LABEL = re.compile(rf"[(,;]\s*{_OPERATIVE_RESIDENCE_LABEL}\s*:\s*\Z", re.I)
_EXPERT_CASE_LINE = re.compile(rf"\bдело[ \t]*[№N]?[ \t]*(?P<number>{CASE_NUMBER_TOKEN})[ \t]*\r?\n", re.I)
_CASE_DATE_GAP = re.compile(r"[ \t]+(?:(?:г\.?|года)[ \t]+)?", re.I)
_CITY_DATE_GAP = re.compile(
    r"[ \t]*(?:\r?\n[ \t]*)?город[ \t]+"
    r"[А-ЯЁ][а-яё-]{1,30}(?:[ \t][А-ЯЁ][а-яё-]{1,30}){0,2}[ \t]{2,}"
)
_CITY_DATE_END = re.compile(r"[ \t]*(?:г\.?|года)?[ \t]*\.?[ \t]*\r?\n", re.I)
_EXPERT_HEARING = re.compile(r"\bрассмотрев\b", re.I)
_EXPERT_DECISION_DATE_PAIR = re.compile(rf"^{_DECISION_DATE_PAIR.pattern}", _DECISION_DATE_PAIR.flags | re.M)
_EXPERT_FINDINGS = re.compile(r"(?im)^[ \t]*у[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л[ао]?[ \t]*:")
_BANKRUPTCY_CAPTION = re.compile(
    r"\b(?:дел[оеу]\s+о\s+(?:несостоятельности|банкротстве)|"
    r"о\s+признании\s+[^.;:!\f]{1,180}несостоятельн(?:ым|ой)\s*\(\s*банкротом\s*\))", re.I,
)
_CIVIL_CAPTION = re.compile(r"\bиск\w*\s+о\s+взыскании\b|\bисков\w*\s+заявлени\w*", re.I)
_REFERENCED_DISPOSITION = re.compile(r"\b(?:цитир\w*|выдержк\w*|воспроизвод\w*|выписк\w*)\b", re.I)
_CAPTION_SUBJECT = re.compile(
    r"\b(?:дел[оеу]\s+о\s+(?:банкротстве|несостоятельности)(?:\s*\(\s*банкротстве\s*\))?|"
    r"о\s+признании)\s+", re.I,
)
_CAPTION_PERSON = re.compile(
    rf"\bо\s+признании\s+(?:гражданина\s+|гражданки\s+)?(?P<name>{_OPERATIVE_NAME})\s+"
    r"(?:\([^()\f«»\"“”]{1,500}\)\s+)?несостоятельн(?:ым|ой)\s*\(\s*банкротом\s*\)", re.I,
)
_CAPTION_SELF_APPLICATION = re.compile(
    rf"\bзаявлени[ея]\s+(?:гражданина\s+|гражданки\s+)?(?P<name>{_OPERATIVE_NAME})\s*"
    r"(?:\([^()\f]{1,160}\)\s*)?о\s+признании\s+(?:его|е[её]|себя)\s+"
    r"несостоятельн(?:ым|ой)\s*\(\s*банкротом\s*\)", re.I,
)
_EXPLICIT_DEBTOR_LINE = re.compile(r"(?im)^[ \t]*должник[ \t]*[:—–][ \t]*")
_EXPERT_ROLE_SOURCES = {
    'person': 'debtor_role:v1',
    'legal_entity': 'debtor_entity_role:v1',
    'sole_proprietor': 'debtor_entity_role:v1',
}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def value(field):
    result = field.get('value') if isinstance(field, dict) else field
    return result if isinstance(result, str) and result.strip() else None


def normalized(text):
    return ' '.join((text or '').split()).casefold()


def applicable_fields(kind):
    extra = {'person': PERSON, 'legal_entity': LEGAL, 'sole_proprietor': IP}.get(kind)
    return list(COMMON + extra) if extra is not None else list(COMMON)


def uncertain(field, kind):
    item = deepcopy(field)
    try:
        confidence = float(item.get('confidence') or 0)
    except (ValueError, TypeError, OverflowError):
        confidence = 0.
    confidence = confidence if math.isfinite(confidence) and 0 <= confidence <= 1 else 0.
    item.update(source='review-candidate:' + kind, confidence=min(confidence, .69),
                warning=WARNING, review_only=True)
    return item


def person_rows(items):
    candidates = [{**item, 'kind': 'application_person'} if item.get('kind') == 'operative_person' else item
                  for item in items]
    task = SimpleNamespace(scenario='person_card', recognized={'_review_suggestions_v1': candidates}, values={})
    return review_fields_with_occurrence(task)


def person_fields(item):
    rows, _ = person_rows([item])
    kind = item['kind']
    result = {}
    for row in rows:
        if row.attr in FIELDS and row.value:
            result[row.attr] = uncertain({k: v for k, v in asdict(row).items() if k not in {'attr','title','choices','required','evidence_status'}}, kind)
    parts = {row.attr: row for row in rows if row.attr in {'last_name','first_name','middle_name'} and row.value}
    raw = item.get('fields', {}).get('fio') or item.get('fields', {}).get('fio_raw')
    if len(parts) == 3:
        name = ' '.join(parts[k].value for k in ('last_name','first_name','middle_name'))
        source = raw if isinstance(raw, dict) else asdict(parts['last_name'])
        result['fio_raw'] = uncertain({**source, 'value': name}, kind)
    elif value(raw):
        result['fio_raw'] = uncertain(raw, kind)
    # Research review must expose the observed incomplete address as incomplete,
    # rather than hiding the evidence needed to report a missing apartment.
    for name in ('address', 'address_kind'):
        candidate = item.get('fields', {}).get(name)
        if name not in result and isinstance(candidate, dict) and value(candidate):
            result[name] = uncertain(candidate, kind)
            result[name].update(warning='Неполный адрес кандидата OCR; проверьте все компоненты по оригиналу.', address_partial=True)
    return result


def options(observed):
    result = []
    seen = set()
    suggestions = observed.get('review_suggestions', [])
    if not isinstance(suggestions, list):
        return result
    for item in suggestions[:32]:
        if not isinstance(item, dict) or not isinstance(item.get('fields'), dict):
            continue
        kind = item.get('kind')
        if kind in {'application_person', 'operative_person'}:
            fields = person_fields(item)
            entity = 'person'
            identity = normalized(value(fields.get('fio_raw')))
        elif kind == 'entity_candidate' or kind in PARTICIPANTS:
            entity = value(item['fields'].get('entity_kind'))
            if entity not in {'legal_entity', 'sole_proprietor'}:
                continue
            target = 'legal_name' if entity == 'legal_entity' else 'debtor_name'
            copyable = item.get('copyable_fields', [])
            allowed = set(copyable if isinstance(copyable, list) else []) | {'entity_kind', target}
            fields = {name: uncertain(field, kind) for name, field in item['fields'].items()
                      if name in FIELDS and name in allowed and isinstance(field, dict) and value(field)}
            identity = normalized(value(fields.get(target)))
        else:
            continue
        if not identity:
            continue
        identifier = digest(item)
        if identifier in seen:
            continue
        seen.add(identifier)
        result.append({'id': identifier, 'kind': kind, 'entity_kind': entity, 'fields': fields,
                       'role': (item.get('role') if item.get('role') in ROLES else ('debtor' if kind == 'entity_candidate' else None)),
                       'role_location': deepcopy(item.get('role_location')),
                       'role_warning': 'Роль должника не установлена; показаны сведения об участнике дела.' if kind in PARTICIPANTS else WARNING,
                       'warning': WARNING, '_identity': identity, '_source': item})
    return result


def weak_party_type(fields):
    """A type inferred solely from a civil counterparty is not a debtor anchor."""
    return (fields.get('entity_kind', {}).get('source') == 'debtor_entity_candidate:v1'
            and not any(value(fields.get(name)) for name in ('fio_raw','legal_name','debtor_name')))


def compatible_with_current(option, fields):
    kind = value(fields.get('entity_kind'))
    if weak_party_type(fields):
        kind = None
    if kind in KINDS and kind != option['entity_kind']:
        return False
    target = {'person': 'fio_raw', 'legal_entity': 'legal_name', 'sole_proprietor': 'debtor_name'}[option['entity_kind']]
    if value(fields.get(target)) and normalized(value(fields[target])) != option['_identity']:
        return False
    relevant = set(applicable_fields(option['entity_kind'])) if kind in KINDS else set(FIELDS)
    for other_name in ('fio_raw', 'legal_name', 'debtor_name'):
        if other_name in relevant and other_name != target and value(fields.get(other_name)):
            return False
    for name in ('inn', 'snils', 'ogrn', 'ogrnip', 'kpp', 'address', 'address_kind', *NAME_PARTS):
        if name not in relevant:
            continue
        current = value(fields.get(name))
        proposed = value(option['fields'].get(name))
        if current and (not proposed or normalized(current) != normalized(proposed)):
            return False
    return True


def choose(items):
    if not items or len({(x['entity_kind'], x['_identity'], x.get('role')) for x in items}) != 1:
        return None
    if items[0]['entity_kind'] == 'person':
        _rows, occurrence = person_rows([item['_source'] for item in items])
        chosen = items[occurrence[0]] if occurrence else None
    else:
        # Equivalent occurrences can share values; conflicting ones require
        # explicit owner selection. This order never resolves conflicting data.
        chosen = max(items, key=lambda x: len(x['fields']))
    if chosen is None:
        return None
    for item in items:
        for name, field in item['fields'].items():
            proposed = value(chosen['fields'].get(name))
            other = value(field)
            if name == 'address' and proposed and other and proposed != other:
                a, b = normalized(proposed), normalized(other)
                if a.startswith(b) and re.fullmatch(r'\s*,?\s*кв(?:артира)?\.?\s*№?\s*\d+[а-яёa-z]?(?:[/\-]\d+)?', a[len(b):], re.I):
                    continue
            if other and proposed and normalized(other) != normalized(proposed):
                return None
            if other and not proposed:
                return None
    return chosen


def project(observed, effective, *, pending=True):
    fields = deepcopy(effective)
    owned_fio = fields.get('fio_raw', {})
    if owned_fio.get('source') == 'owner-feedback' and not owned_fio.get('derived_from_fields'):
        parts = (value(owned_fio) or '').split()
        for index, name in enumerate(NAME_PARTS):
            fields[name] = {'value': parts[index] if len(parts) == 3 else None, 'source': 'owner-feedback',
                            'confidence': 0., 'warning': 'Разнесение проверенного ФИО; проверьте компоненты.', 'source_start': None, 'source_end': None, 'source_page': None, 'source_boxes': []}
    candidates = options(observed) if pending else []
    eligible = [x for x in candidates if compatible_with_current(x, fields)]
    explicit_debtor = any(value(fields.get(name)) and fields[name].get('source') in {'debtor_role:v1', 'role_partial', 'debtor_entity_role:v1'}
                          for name in ('fio_raw','legal_name','debtor_name'))
    automatic = [x for x in eligible if x['kind'] != 'caption_participant'
                 and (not explicit_debtor or x['kind'] not in PARTICIPANTS)]
    debtors = [x for x in automatic if x.get('role') == 'debtor']
    defendants = [x for x in automatic if x.get('role') == 'defendant']
    persons = [x for x in automatic if x['kind'] == 'application_person']
    civil = [x for x in automatic if x['kind'] == 'entity_participant']
    # Preserve the existing coherent person review subject when the additional
    # companies are only petitioning/plaintiff parties, not candidate debtors or
    # defendants. All corporate occurrences remain visible/selectable.
    person_preference = persons and civil and all(x.get('role') in {'plaintiff','applicant'} for x in civil)
    selected = choose(debtors or defendants or (persons if person_preference else automatic))
    if selected is None and not explicit_debtor and not debtors and not defendants:
        selected = choose([x for x in eligible if x['kind'] == 'caption_participant'])
    if selected and selected['entity_kind'] == 'person' and weak_party_type(fields):
        fields['entity_kind'] = uncertain({'value': 'person'}, selected['kind'])
    elif selected is None and weak_party_type(fields) and len({x['entity_kind'] for x in eligible}) > 1:
        fields['entity_kind'] = {'value': None, 'source': 'review-derived:mixed-subject-types',
                                 'confidence': 0., 'warning': 'Тип зависит от выбора участника; выберите явно.', 'review_only': True}
    if selected:
        for name, candidate in selected['fields'].items():
            if not value(fields.get(name)) and fields.get(name, {}).get('source') != 'owner-feedback':
                fields[name] = deepcopy(candidate)
    kind = value(fields.get('entity_kind'))
    if kind not in KINDS:
        kind = None
        owner_cleared = fields.get('entity_kind', {}).get('source') == 'owner-feedback'
        if selected and not owner_cleared:
            kind = selected['entity_kind']
            fields['entity_kind'] = uncertain({'value': kind}, selected['kind'])
        elif not owner_cleared and value(fields.get('fio_raw')) and fields['fio_raw'].get('source') in {'debtor_role:v1', 'role_partial', 'owner-feedback'}:
            kind = 'person'
            fields['entity_kind'] = {'value': kind, 'source': 'review-derived:debtor-person', 'confidence': 0.,
                                     'warning': 'Тип определён из сведений о физическом лице; проверьте по оригиналу.', 'review_only': True}
        elif not owner_cleared and candidates and {x['entity_kind'] for x in candidates} == {'legal_entity'}:
            kind = 'legal_entity'
            fields['entity_kind'] = uncertain({'value': kind}, 'entity_participant')
    subject_role = 'debtor' if explicit_debtor else selected.get('role') if selected else None
    subject_warning = (selected.get('role_warning') if selected else None) or (WARNING if selected else 'Выберите участника дела; должник не установлен.' if candidates and not explicit_debtor else None)
    public = [{k: v for k, v in item.items() if not k.startswith('_')} for item in candidates]
    return {'version': PROJECTION_VERSION, 'entity_kind': kind, 'applicable_fields': applicable_fields(kind),
            'fields': fields, 'candidates': public, 'selected_candidate_id': selected['id'] if selected else None,
            'selection_required': bool(eligible and not selected and not explicit_debtor),
            'subject_role': subject_role, 'subject_is_debtor': subject_role == 'debtor',
            'subject_role_location': deepcopy(selected.get('role_location')) if selected else None,
            'subject_warning': subject_warning,
            'warning': WARNING if selected else ('Есть неоднозначные кандидаты; выберите участника явно.' if eligible else None)}


def _expert_evidence(field, variants, *, variant=None):
    if not value(field):
        return False
    index, start, end = (field.get(key) for key in ('source_variant', 'source_start', 'source_end'))
    return (type(index) is int and 0 <= index < len(variants) and (variant is None or index == variant)
            and type(start) is int and type(end) is int and 0 <= start < end <= len(variants[index]))


def _appointment_caption_readings(captured, variants, baseline):
    """Admit recorded same-original crops without changing their evidence slots."""
    from sro_robot.core.appointment_extract import _readings, extract_appointment_fields
    from sro_robot.core.extract import _case_candidate_locations

    captions = _readings(captured.get('appointment_caption_readings'))
    source_hash = captured.get('appointment_caption_source_sha256')
    records = captured.get('readings')
    if (not 1 <= len(captions) <= 2 or not all(text.strip() == text and text for text in captions)
            or not isinstance(source_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', source_hash)
            or source_hash != captured.get('input_sha256')
            or captured.get('appointment_hearing_readings')
            or not isinstance(records, list)):
        return []
    tail = []
    for record in reversed(records):
        if not isinstance(record, dict) or record.get('purpose') != 'appointment-caption':
            break
        tail.append(record)
    tail.reverse()
    configs = [record.get('config') for record in tail]
    if (configs not in (['--psm 6'], ['--psm 6', '--psm 11'])
            or any(record.get('crop') != 'top-three-fifths'
                   or record.get('transform') != 'grayscale-autocontrast'
                   or not isinstance(record.get('text'), str) for record in tail)
            or [record['text'].strip() for record in tail if record['text'].strip()] != captions):
        return []
    primary_case = value(baseline.get('case_number'))
    cases = lambda texts: {case for text in texts for case, *_ in _case_candidate_locations(text)}
    if not primary_case or cases(variants) != {primary_case}:
        return []
    # Rejected crops leave an empty slot so later accepted spans still index the
    # original capture's supplemental reading, including partial OCR successes.
    return [text if (cases([text]) == {primary_case}
                     and value(extract_appointment_fields([text]).get('case_number')) == primary_case)
            else '' for text in captions]


def _appointment_party_identity(text):
    """Keep automatic party additions tied to a complete person or company."""
    from sro_robot.core.entity_extract import IP_PREFIX, LEGAL_PREFIX, _quoted_name_end
    from sro_robot.core import morph
    from sro_robot.core.extract import ROLE_BOUNDARY, _FOREIGN_BIOGRAPHY_PERSON, _PATRONYMIC_SHAPE

    if not text:
        return False
    if LEGAL_PREFIX.match(text):
        return _quoted_name_end(text) == len(text)
    if prefix := IP_PREFIX.match(text):
        text = text[prefix.end():].strip()
    name = NAME_TRIPLE.fullmatch(text)
    return bool(name and (morph.person_triplet(name.groups()) or _PATRONYMIC_SHAPE.fullmatch(name[3]))
                and not ROLE_BOUNDARY.search(text) and not _FOREIGN_BIOGRAPHY_PERSON.search(text))


def _former_surname(text, field):
    from sro_robot.core.appointment_extract import appointment_former_surname

    if not _expert_evidence(field, [text], variant=0):
        return None
    return appointment_former_surname(text[field['source_start']:field['source_end']])


def _appointment_page_fields(readings, proposed, evidence_variants, primary):
    """Only add values supported by both same-page reads and compatible with the stored act."""
    from sro_robot.core.appointment_extract import (
        APPOINTMENT_SELF_FILING_SOURCES, _CASE_LINE, _HEARING, _HEARING_REVISION, _PARTY_LABEL,
        _SHORT_CAPTION_CASE, _operative, _operative_instructions,
        _party_label_identity,
        appointment_repeated_filer, appointment_repeated_role_conflict, citizen_filing_conflicts,
        extract_appointment_fields, same_appointment_name,
    )
    from sro_robot.core.extract import _case_candidate_locations

    def cases(text, fields=None):
        found = ({key for key, *_ in _case_candidate_locations(text)} |
                 {normalize_case_number(match['value']) for match in _CASE_LINE.finditer(text)})
        evidence = (fields or {}).get('case_number', {})
        if evidence.get('source') == 'appointment:case-year':
            found.add(evidence['value'])
        return found

    left, right = [extract_appointment_fields([text]) for text in readings]
    case = value(left.get('case_number'))
    if (not case or value(right.get('case_number')) != case
            or any(cases(text, fields) != {case} for text, fields in zip(readings, (left, right)))
            or any(cases(text, extract_appointment_fields([text])) - {case} for text in primary)
            or any(normalize_case_number(m['value']) != case[:-4] + case[-2:]
                   for text in (*primary, *readings) for m in _SHORT_CAPTION_CASE.finditer(text))
            or ('case_number' in proposed and value(proposed['case_number']) != case)):
        return {}, False
    repeated = False
    if (all('debtor_name' not in fields for fields in (proposed, left, right))
            and 'hearing_date' in proposed and value(proposed.get('applicant'))):
        proposals = [appointment_repeated_filer(text) for text in readings]
        if (all(proposals)
                and not any(appointment_repeated_role_conflict(text) or (
                    (heading := _operative(text)) and (_HEARING_REVISION.search(text, heading.end())
                    or len(list(_HEARING.finditer(text, heading.end()))) > 1))
                    for text in dict.fromkeys((*primary, *evidence_variants, *readings)))
                and any('birth_date' in proof['identity'] and {'inn', 'snils'} & proof['identity'].keys()
                        for proof in proposals)
                and all(len({val for proof in proposals if (val := proof['identity'].get(field))}) <= 1
                        for field in ('birth_date', 'inn', 'snils'))
                and len({alias for proof in proposals if (alias := proof['former_surname'])}) <= 1
                and all(same_appointment_name(proof['value'], value(proposed['applicant']))
                        for proof in proposals)
                and all(same_appointment_name(proof['value'], value(fields.get('applicant')))
                        for proof, fields in zip(proposals, (left, right)))):
            repeated = True
            for proof, fields in zip(proposals, (left, right)):
                fields.pop('applicant')
                fields['debtor_name'] = {'value': proof['value'], 'source': 'appointment:repeated-filer',
                                         'source_variant': 0, 'source_page': 1,
                                         'source_start': proof['source_start'], 'source_end': proof['source_end']}
    for name in ('doc_date', 'hearing_date', 'debtor_name', 'applicant', 'practitioner'):
        values = {val for fields in (proposed, left, right) if (val := value(fields.get(name)))}
        if len(values) > 1:
            return {}, False
    existing = [extract_appointment_fields([text]) for text in evidence_variants if text]
    debtor = value(left.get('debtor_name'))
    replace_applicant = (
        'debtor_name' not in proposed and debtor and debtor == value(right.get('debtor_name'))
        and same_appointment_name(debtor, value(proposed.get('applicant')))
        and all('applicant' not in fields and (repeated or fields['debtor_name'].get('source') in APPOINTMENT_SELF_FILING_SOURCES)
                for fields in (left, right))
        and all(not _PARTY_LABEL.search(text) for text in evidence_variants)
        and all(value(fields.get('applicant')) in (None, value(proposed.get('applicant'))) for fields in existing)
    )
    result = {}
    for name in APPOINTMENT_FIELDS:
        field = left.get(name)
        val = value(field)
        if (name in proposed or not val or val != value(right.get(name))
                or not _expert_evidence(field, readings, variant=0)
                or not _expert_evidence(right[name], readings[1:], variant=0)):
            continue
        if name in ('debtor_name', 'applicant', 'practitioner'):
            aliases = {alias for text, evidence in zip(readings, (left[name], right[name]))
                       if (alias := _former_surname(text, evidence))}
            other_roles = {'debtor_name', 'applicant', 'practitioner'} - {name}
            labels = {'должник': 'debtor_name', 'заявитель': 'applicant'}
            if name == 'debtor_name' and replace_applicant:
                other_roles.remove('applicant')
            if (len(aliases) > 1 or not _appointment_party_identity(val)
                    or any(field.get('source') != 'appointment:citizen-own-filing'
                           and not _outside_quotes(text, field['source_start'])
                           for field, text in ((left[name], readings[0]), (right[name], readings[1])))
                    or any(same_appointment_name(val, value(fields.get(other)))
                           for fields in (proposed, left, right, *existing) for other in other_roles)
                    or any(value(fields.get(name)) not in (None, val) for fields in existing)
                    or any(labels[match['label'].casefold()] == name
                           and not same_appointment_name(val, _party_label_identity(match['value'].strip(' \t,.'))[0])
                           for text in evidence_variants for match in _PARTY_LABEL.finditer(text))
                    or (name == 'debtor_name' and not replace_applicant and 'applicant' in proposed and 'applicant' not in left)
                    or (name == 'debtor_name' and citizen_filing_conflicts(evidence_variants, val))):
                continue
        if name in ('doc_date', 'hearing_date') and any(value(fields.get(name)) not in (None, val) for fields in existing):
            continue
        if name == 'hearing_date':
            if (any(not (heading := _operative(text))
                    or not _outside_quotes(text[heading.end():], field['source_start'] - heading.end())
                    for field, text in ((left[name], readings[0]), (right[name], readings[1])))
                    or any((heading := _operative(text))
                   and (next(_operative_instructions(_HEARING_REVISION, text, heading.end()), None)
                        or len(list(_operative_instructions(_HEARING, text, heading.end()))) > 1)
                   for text in primary)):
                continue
        result[name] = {**field, 'source_variant': len(evidence_variants)}
    merged = proposed | result
    if all(value(merged.get(key)) for key in ('doc_date', 'hearing_date')):
        act, hearing = (tuple(reversed(merged[k]['value'].split('.'))) for k in ('doc_date', 'hearing_date'))
        if hearing < act:
            return {}, False
    return result, bool(replace_applicant and 'debtor_name' in result)


def _appointment_party_rescan(captured, proposed, evidence_variants, primary):
    """Recover a missing debtor from two agreeing, original-bound page reads."""
    from sro_robot.core.appointment_extract import (
        APPOINTMENT_SELF_FILING_SOURCES, _APPLICATION, _HEARING_REVISION, _PARTY_LABEL, _operative,
        _operative_instructions, _readings, citizen_filing_conflicts, extract_appointment_fields, same_appointment_name,
    )
    from sro_robot.core.extract import _case_candidate_locations

    proof = captured.get('appointment_party_rescan')
    if not isinstance(proof, dict):
        return {}, []
    protocol = proof.get('protocol')
    if (protocol not in (PAGE_RESCAN_PROTOCOL, PARTY_RESCAN_PROTOCOL)
            or proof.get('engine') != 'macOS Vision'
            or proof.get('completed_reads') != (2 if protocol == PAGE_RESCAN_PROTOCOL else 3)
            or not isinstance(proof.get('platform'), str) or not proof['platform']):
        return {}, []
    width, crops = proof.get('photo_width'), proof.get('crops')
    if type(width) is not int or not isinstance(crops, list) or len(crops) != 2:
        return {}, []
    regions, texts = [], []
    for crop in crops:
        region = crop.get('x') if isinstance(crop, dict) else None
        if (not isinstance(region, list) or len(region) != 2 or any(type(x) is not int for x in region)
                or not 0 <= region[0] < region[1] <= width):
            return {}, []
        regions.append(region)
        texts.append(crop.get('text'))
    readings = _readings(texts)
    source = proof.get('source_sha256')
    if (len(readings) != 2
            or not isinstance(source, str) or not re.fullmatch(r'[0-9a-f]{64}', source)
            or source != captured.get('input_sha256') or regions[0] == regions[1]):
        return {}, []
    if protocol == PAGE_RESCAN_PROTOCOL:
        if regions[0] != [0, width] or not 0 < regions[1][0] == width - regions[1][1] <= width // 20:
            return {}, []
        result, replace_applicant = _appointment_page_fields(readings, proposed, evidence_variants, primary)
        if replace_applicant:
            proposed.pop('applicant')
        margin = proof.get('margin_rescan')
        if (isinstance(margin, dict) and margin.get('protocol') == MARGIN_RESCAN_PROTOCOL
                and type(margin.get('additional_reads')) is int and margin['additional_reads'] == 1
                and (margin_readings := _readings([margin.get('color'), margin.get('grayscale')]))
                and all(margin_readings)):
            supplement, replace_with_margin = _appointment_page_fields(
                margin_readings, proposed | result, evidence_variants, [*primary, *readings])
            # Unapproved field guesses from a single earlier reading should not
            # overrule this pair, but explicit conflicts are still material.
            old_reads = [extract_appointment_fields([text]) for text in readings]
            combined = proposed | result | supplement
            if any(value(combined.get(name)) and value(old.get(name)) not in (None, value(combined[name]))
                   for old in old_reads for name in ('doc_date', 'hearing_date')):
                return result, readings
            if 'hearing_date' in combined and any(
                (heading := _operative(text))
                and next(_operative_instructions(_HEARING_REVISION, text, heading.end()), None)
                for text in readings
            ):
                return result, readings
            roles = {'debtor_name', 'applicant', 'practitioner'}
            proven_self = (bool(supplement.get('debtor_name'))
                           and all(extract_appointment_fields([text]).get('debtor_name', {}).get('source')
                                   in APPOINTMENT_SELF_FILING_SOURCES for text in margin_readings)
                           and not any(_PARTY_LABEL.search(text) for text in readings))
            for name in tuple(supplement):
                val = value(supplement[name])
                if (name in ('case_number', 'doc_date', 'hearing_date', 'debtor_name', 'applicant', 'practitioner')
                        and any(value(old.get(name)) not in (None, val) for old in old_reads)):
                    supplement.pop(name)
                elif name in roles and any(
                    same_appointment_name(val, value(old.get(other)))
                    for other in roles - {name}
                    if not (name == 'debtor_name' and other == 'applicant' and proven_self)
                    for old in old_reads
                ):
                    supplement.pop(name)
                elif name == 'debtor_name' and (
                    citizen_filing_conflicts(readings, val)
                    or any(value(old.get('applicant')) and not same_appointment_name(value(old['applicant']), val)
                           and 'applicant' not in (proposed | result) for old in old_reads)
                ):
                    supplement.pop(name)
            if supplement:
                if replace_with_margin and 'debtor_name' in supplement:
                    proposed.pop('applicant', None)
                    result.pop('applicant', None)
                result.update({name: {**field, 'source_variant': len(evidence_variants) + len(readings)}
                               for name, field in supplement.items()})
                readings = [*readings, *margin_readings]
        return result, readings
    if 'debtor_name' in proposed or 'applicant' in proposed:
        return {}, []
    left, right = [extract_appointment_fields([text]) for text in readings]
    case = value(left.get('case_number'))
    if (not case or ('case_number' in proposed and value(proposed['case_number']) != case)
            or any(key != case for text in evidence_variants for key, *_ in _case_candidate_locations(text))
            or any({key for key, *_ in _case_candidate_locations(text)} != {case} for text in readings)):
        return {}, []
    # Missing combined output can mean contradictory primary identities.
    if any(_PARTY_LABEL.search(text)
           or any(match['debtor'] for match in _APPLICATION.finditer(text))
           or {'debtor_name', 'applicant'} & extract_appointment_fields([text]).keys()
           for text in evidence_variants if text):
        return {}, []
    for fields, text in zip((left, right), readings):
        candidate = fields.get('debtor_name', {})
        if (value(fields.get('case_number')) != case or 'applicant' in fields
                or candidate.get('source') != 'appointment:citizen-own-filing'
                or not _appointment_party_identity(value(candidate))
                or not _expert_evidence(candidate, [text], variant=0)
                or any(name in proposed and name in fields and value(fields[name]) != value(proposed[name])
                       for name in ('doc_date', 'hearing_date'))):
            return {}, []
    debtor = left['debtor_name']
    if (not same_appointment_name(debtor['value'], right['debtor_name']['value'])
            or citizen_filing_conflicts(evidence_variants, debtor['value'])
            or any(name in left and name in right and value(left[name]) != value(right[name])
                   for name in ('doc_date', 'hearing_date'))):
        return {}, []
    return ({name: {**left[name], 'source_variant': len(evidence_variants)}
             for name in ('case_number', 'debtor_name') if name not in proposed}, readings)


def appointment_spread(captured):
    """Validate the same-original physical layout and its two independent reads."""
    if not captured or not isinstance(proof := captured.get('appointment_spread'), dict):
        return None
    source = proof.get('source_sha256')
    if (proof.get('protocol') != SPREAD_RESCAN_PROTOCOL or proof.get('engine') != 'macOS Vision'
            or proof.get('completed_reads') != 5 or not isinstance(proof.get('platform'), str)
            or not proof['platform'] or not isinstance(source, str)
            or not re.fullmatch(r'[0-9a-f]{64}', source) or source != captured.get('input_sha256')):
        return None
    size = proof.get('size')
    pages = proof.get('pages')
    if (not isinstance(size, list) or len(size) != 2 or any(type(v) is not int or v < 1 for v in size)
            or not 1.25 * size[1] <= size[0] or size[0] * size[1] > 12_000_000
            or not isinstance(pages, list) or len(pages) != 2 or not all(isinstance(p, dict) for p in pages)):
        return None
    left, right = (page.get('x') for page in pages)
    if (not isinstance(left, list) or not isinstance(right, list) or len(left) != 2 or len(right) != 2
            or any(type(x) is not int for x in left + right) or left[0] != 0
            or left[1] != right[0] or right[1] != size[0] or not .27 <= left[1] / size[0] <= .73):
        return None
    reads = [page.get('readings') for page in pages]
    if any(not isinstance(pair, list) or len(pair) != 2 or any(
           not isinstance(t, str) or not t.strip() or len(t) > 100_000 or '\f' in t for t in pair) for pair in reads):
        return None
    return tuple(size), left[1], reads


def _continuation_hearings(text):
    from sro_robot.core.appointment_extract import _HEARING, _HEARING_DATE, _date_value

    for match in _HEARING.finditer(text):
        date = _HEARING_DATE.search(text, match.end(), min(len(text), match.end() + 140))
        if (date and _outside_quotes(text, match.start()) and _outside_quotes(text, date.start())
                and re.fullmatch(r'\s*,?\s*(?:по\s+рассмотрению\s+обоснованности\s+заявления\s+)?'
                                 r'(?:о\s+признании\s+должника\s+банкротом\s+)?'
                                 r'(?:с\s+уч[её]том\s+графика\s+(?:судебных\s+)?заседаний\s+)?на\s*',
                                 text[match.end():date.start()], re.I)
                and (when := _date_value(date))):
            yield when, date.span()


def _spread_caption(text):
    from sro_robot.core.appointment_extract import _DATE, _DATE_CAPTION_PREFIX, _DOTTED_CAPTION_DATE, _TITLE

    return bool(any(_DATE_CAPTION_PREFIX.fullmatch(line[:date.start()])
                    and re.fullmatch(r'[ \t]*(?:года|г\.)?[ \t.]*', line[date.end():], re.I)
                    for line in text[:600].splitlines() for pattern in (_DATE, _DOTTED_CAPTION_DATE)
                    for date in pattern.finditer(line))
                or _TITLE.search(text, 0, 1200) or _OTHER_ACT_TITLE.search(text, 0, 750)
                or _DECISION_TITLE.search(text, 0, 750))


def _spread_fields(reads, *, evidence_variant=0, recovered_docket=None):
    """Keep each page separate and admit a continuation only on matching case evidence."""
    from sro_robot.core.appointment_extract import (
        _CAPTION_CASE_ROW, _CASE_LINE,
        _HEADING, _HEARING, _HEARING_REVISION, _NAME, _TITLE,
        _case_candidate_locations, _debtor_filing_decision, _operative,
        extract_appointment_fields, has_hearing_appointment, same_appointment_name,
    )

    def cases(text):
        return ({key for key, *_ in _case_candidate_locations(text)} |
                {normalize_case_number(m['value']) for m in _CASE_LINE.finditer(text)})

    left, right = reads
    left_values = [extract_appointment_fields([text]) for text in left]
    case = value(left_values[0].get('case_number'))
    case_bound = bool(case and value(left_values[1].get('case_number')) == case
                      and all(cases(text) == {case} for text in left))
    if recovered_docket:
        case = recovered_docket['value']
        case_bound = True
    def header_cases(text):
        heading = _operative(text)
        end = min(600, heading.start()) if heading else 600
        return {normalize_case_number(match['value']) for match in _CAPTION_CASE_ROW.finditer(text, 0, end)
                if _outside_quotes(text, match.start())}

    linked = case_bound and all(not _spread_caption(text) and cases(text) == header_cases(text)
                                and bool(header_cases(text)) and (recovered_docket or cases(text) == {case})
                                for text in right)
    continuation = False
    if case_bound and not linked and all(not cases(text) and not _spread_caption(text) and not _HEADING.search(text) for text in right):
        filing_names = []
        for text, fields in zip(left, left_values):
            heading = _operative(text)
            if (not heading or text[heading.end():].strip() or 'applicant' in fields
                    or not any(_outside_quotes(text, row.start())
                               for row in _CAPTION_CASE_ROW.finditer(text, 0, 1800))
                    or fields.get('debtor_name', {}).get('source') != 'appointment:citizen-own-filing'):
                break
            filing = _debtor_filing_decision(text, _TITLE.search(text, 0, heading.start()), heading.start())
            if not filing:
                break
            filing_names.append(' '.join(filing['name'].casefold().split()))
        acceptance = re.compile(
            rf"\A\s*(?:(?i:[а-яё]{{1,7}})[ \t]*\r?\n)?(?i:принять\s+заявление)\s+"
            rf"(?P<name>{_NAME})(?i:\s+(?P<prep>[ос])\s+(?P<recognition>[а-яё]{{7,10}})\s+"
            r"(?P<pronoun>(?!не)[а-яё]{2,4})\s+(?:несостоятельн(?:ым|ой)\s*\(\s*)?банкротом\)?\s+к\s+производству\b)",
        )
        acceptances = [acceptance.match(text, 0, 230) for text in right]
        continuation = (len(filing_names) == 2 and filing_names[0] == filing_names[1]
                        and all(match and ' '.join(match['name'].casefold().split()) == filing_names[0]
                                and SequenceMatcher(None, 'признании', match['recognition'].casefold()).ratio() >= .70
                                for match in acceptances)
                        and any(match['prep'].casefold() == 'о' and
                                re.fullmatch(r'признани[а-яё]', match['recognition'], re.I)
                                and match['pronoun'].casefold() in ('ее', 'её', 'его', 'себя')
                                for match in acceptances))
        linked = continuation
    texts = ['\n\f\n'.join(pair) for pair in zip(left, right if linked else ('', ''))]
    parsed = [extract_appointment_fields([text]) for text in texts]
    evidence_keys = {'value', 'source', 'source_variant', 'source_start', 'source_end', 'source_page'}
    fields = {}
    for name in APPOINTMENT_FIELDS:
        first, second = (reading.get(name) for reading in parsed)
        if (not _expert_evidence(first or {}, texts, variant=0)
                or not _expert_evidence(second or {}, texts[1:], variant=0)
                or first['value'] != second['value'] or first['source_page'] != second['source_page']):
            continue
        if name in ('case_number', 'doc_date', 'court', 'debtor_name', 'applicant') and first['source_page'] != 1:
            continue
        if continuation and first['source_page'] == 2 and name != 'hearing_date':
            continue
        if name in ('applicant', 'debtor_name', 'practitioner') and not _appointment_party_identity(first['value']):
            continue
        if name in ('applicant', 'debtor_name', 'practitioner') and len({alias for text, field in zip(texts, (first, second))
                                                                        if (alias := _former_surname(text, field))}) > 1:
            continue
        if name == 'hearing_date' and any(
            not (heading := _operative(text)) or field['source_start'] < heading.end()
            or not _outside_quotes(text[heading.end():field['source_start']], field['source_start'] - heading.end())
            for field, text in zip((first, second), texts)
        ):
            continue
        if continuation and name == 'hearing_date':
            # Commit only a single direct schedule on the proven continuation.
            schedules_ok = True
            for field, initial, following, match in zip((first, second), left, right, acceptances):
                offset = len(initial) + len('\n\f\n')
                span = (field['source_start'] - offset, field['source_end'] - offset)
                if (len(list(_HEARING.finditer(following))) != 1 or _HEARING_REVISION.search(following)
                        or list(_continuation_hearings(following)) != [(field['value'], span)]
                        or re.search(r'(?im)(?:^[ \t]*|(?<=[.;])[ \t]+)(?:\d{1,2}[.)][ \t]*)?(?:заявител[ья]\s*[:—-]'
                                     r'|должник\s*[:—-]|возвратить\b|отказать\b|оставить\s+без\b|принять\s+заявление\b)',
                                     following[match.end():span[0]])):
                    schedules_ok = False
                    break
            if not schedules_ok:
                continue
        if recovered_docket and name == 'hearing_date' and any(
                field['source_page'] != 2 or _HEARING_REVISION.search(following)
                or list(_continuation_hearings(following)) != [(field['value'], (
                    field['source_start'] - len(initial) - 3, field['source_end'] - len(initial) - 3))]
                for field, initial, following in zip((first, second), left, right)):
            continue
        # Spread spans address the split evidence stream, never the original full-frame OCR.
        fields[name] = {**{key: val for key, val in first.items() if key in evidence_keys},
                        'source_variant': evidence_variant,
                        'source': 'appointment:spread-continuation' if continuation and name == 'hearing_date'
                        else 'appointment:spread-rescan' if evidence_variant else 'appointment:spread'}
    for a, b in (('debtor_name', 'applicant'), ('debtor_name', 'practitioner'), ('applicant', 'practitioner')):
        if same_appointment_name(value(fields.get(a)), value(fields.get(b))):
            fields.pop(b, None)
    # An unverified right side can still revise a left-side schedule.
    if not linked:
        fields.pop('hearing_date', None)
        fields.pop('practitioner', None)
    elif recovered_docket:
        fields['case_number'] = recovered_docket
    return fields, 'hearing_date' in fields or has_hearing_appointment(texts), linked


def _spread_docket(captured, spread):
    """Admit a clarified serial only with corroboration on both physical pages."""
    from sro_robot.core.appointment_extract import (
        APPOINTMENT_SELF_FILING_SOURCES, _CAPTION_CASE_ROW, _CASE_LINE, _COURT_FINDINGS, _HEARING, _HEARING_REVISION,
        _PARTY_LABEL, _SHORT_CAPTION_CASE, _case_candidate_locations, _operative, _party_label_identity,
        debtor_filing_contradicts, extract_appointment_fields, same_appointment_name, _readings,
    )

    proof = captured['appointment_spread'].get('docket_rescan')
    if (not isinstance(proof, dict) or proof.get('protocol') != 'appointment-spread-docket-v1'
            or (proof.get('vision_reads'), proof.get('tesseract_reads'), proof.get('completed_reads')) != (3, 2, 5)
            or proof.get('quad_frame') != 'right-page-top-origin' or proof.get('right_language') != 'eng'
            or proof.get('right_psm') != [8, 13] or proof.get('right_whitelist') != 'A0123456789-/'
            or proof.get('quad_order') != ['top-left', 'bottom-left', 'bottom-right', 'top-right']
            or proof.get('left_transforms') != ['resize-1.25-contrast-1.10', 'resize-1.5-grayscale-autocontrast']
            or proof.get('right_transform') != 'quad-4x-grayscale-autocontrast-padding-16'
            or proof.get('right_padding_fill') != 220 or not isinstance(proof.get('right_vision_case'), str)):
        return None
    quad = proof.get('right_quad')
    if (not isinstance(quad, list) or len(quad) != 4 or any(
            not isinstance(point, list) or len(point) != 2 or any(type(v) not in (int, float) for v in point)
            or not (0 <= point[0] <= 1 and 0 <= point[1] <= .40) for point in quad)):
        return None
    tl, bl, br, tr = quad
    if (tl[0] >= tr[0] or bl[0] >= br[0] or tl[1] >= bl[1] or tr[1] >= br[1]
            or any((b[0]-a[0]) * (c[1]-b[1]) - (b[1]-a[1]) * (c[0]-b[0]) >= 0
                   for a, b, c in zip(quad, quad[1:] + quad[:1], quad[2:] + quad[:2]))):
        return None
    (width, height), cut, _ = spread
    corners = [(x * (width - cut), y * height) for x, y in quad]
    crop_size = [round(math.dist(corners[0], corners[i]) * 4) for i in (1, 3)]
    if min(crop_size) < 4 or (crop_size[0] + 32) * (crop_size[1] + 32) > 12_000_000:
        return None
    left_readings = _readings(proof.get('left_readings'))
    right_readings = _readings(proof.get('right_readings'))
    if (len(left_readings) != 2 or left_readings[0] == left_readings[1] or len(right_readings) != 2
            or any(not t.strip() or '\f' in t for t in left_readings)
            or any(not re.fullmatch(r'A[0-9]{1,2}-[0-9]{1,7}/[0-9]{4}', t) for t in right_readings)):
        return None
    _, _, (left, right) = spread
    native_left = [extract_appointment_fields([text]) for text in left]
    scaled_left = [extract_appointment_fields([text]) for text in left_readings]
    candidate = scaled_left[0].get('case_number')
    if not candidate or not _expert_evidence(candidate, left_readings, variant=0):
        return None
    case = candidate['value']
    district, _, serial = case.partition('-')
    if (value(scaled_left[1].get('case_number')) != case or not serial
            or any({k for k, *_ in _case_candidate_locations(text)} != {case} for text in left_readings)
            or any(_case_candidate_locations(text) for text in left)
            or any(not any(match.span('value') == (fields['case_number']['source_start'], fields['case_number']['source_end'])
                           and _outside_quotes(text, match.start()) for match in _CAPTION_CASE_ROW.finditer(text))
                   for text, fields in zip(left_readings, scaled_left))
            or any(normalize_case_number(text).partition('-')[2] != serial for text in right_readings)
            or any(len({value(fields.get(key)) for fields in (*native_left, *scaled_left)}) != 1
                   or not value(native_left[0].get(key)) for key in ('court', 'doc_date'))):
        return None
    debtor = value(native_left[0].get('debtor_name'))
    if (not _appointment_party_identity(debtor) or value(native_left[1].get('debtor_name')) != debtor
            or not all(fields['debtor_name']['source'] in APPOINTMENT_SELF_FILING_SOURCES for fields in native_left)
            or any((person := value(fields.get(role))) and not same_appointment_name(person, debtor)
                   for fields in scaled_left for role in ('debtor_name', 'applicant'))
            or any(not (finding := _COURT_FINDINGS.search(text, 0, 1800))
                   or not _outside_quotes(text, finding.start())
                   or not re.match(re.escape(debtor.casefold()) + r'(?!\w)',
                                   ' '.join(text[finding.end():finding.end()+300].casefold().split()))
                   for text in left_readings)):
        return None
    right_cases = [list(_case_candidate_locations(text[:600])) for text in right]
    if any(len(candidates) != 1 for candidates in right_cases):
        return None
    right_values = {candidates[0][0] for candidates in right_cases}
    if case not in right_values or len(right_values) != 2 or proof.get('right_vision_case') not in right_values:
        return None
    other = next(iter(right_values - {case}))
    if (other.partition('-')[0] != district or other.rsplit('/', 1)[-1] != case.rsplit('/', 1)[-1]
            or len(other) != len(case) or sum(a != b for a, b in zip(other, case)) != 1):
        return None
    hearing = {value(extract_appointment_fields(['\n\f\n'.join(pair)]).get('hearing_date'))
               for pair in zip(left, right)} - {None}
    primary = _readings(captured.get('variants'))
    if any(debtor_filing_contradicts(text) or re.search(r'\bдолжником\s+является\b', text, re.I)
           or any(not same_appointment_name(_party_label_identity(m['value'].strip(' \t,.'))[0], debtor)
                  for m in _PARTY_LABEL.finditer(text)) for text in (*primary, *left, *left_readings, *right)):
        return None
    if any(re.search(r'(?im)^[ \t]*(?:\d{1,2}[.)][ \t]*)?(?:возвратить\s+заявление|'
                     r'отказать\s+в\s+принятии\s+заявления|оставить\s+заявление\s+без)\b', text) for text in right):
        return None
    for raw in (*primary, *left):
        fields = extract_appointment_fields([raw])
        if (any(normalize_case_number(m['value']) != case
                for pattern in (_CASE_LINE, _CAPTION_CASE_ROW) for m in pattern.finditer(raw))
                or any(normalize_case_number(m['value']) != case[:-4] + case[-2:] for m in _SHORT_CAPTION_CASE.finditer(raw))
                or (value(fields.get('doc_date')) and value(fields['doc_date']) != value(native_left[0]['doc_date']))
                or (value(fields.get('hearing_date')) and value(fields['hearing_date']) not in hearing)
                or any((person := value(fields.get(role))) and not same_appointment_name(person, debtor)
                       for role in ('debtor_name', 'applicant'))
                or ((heading := _operative(raw)) and (_HEARING_REVISION.search(raw, heading.end())
                    or len(list(_HEARING.finditer(raw, heading.end()))) > 1))):
            return None
    return {**candidate, 'source_variant': 2, 'source_page': 1, 'source': 'appointment:spread-docket'}


def _spread_conflicts(fields, primary_left, prior_texts):
    from sro_robot.core.appointment_extract import (
        _APPLICATION, _case_candidate_locations, _HEARING, _HEARING_REVISION, debtor_filing_contradicts,
        extract_appointment_fields, same_appointment_name,
    )

    case = value(fields.get('case_number'))
    debtor = value(fields.get('debtor_name'))
    name = fields['debtor_name']
    filed_as = ' '.join(primary_left[name['source_start']:name['source_end']].casefold().split())
    date = fields['hearing_date']['value']
    for text in prior_texts:
        if ({number for number, *_ in _case_candidate_locations(text)} - {case}
                or debtor_filing_contradicts(text) or _HEARING_REVISION.search(text) or len(list(_HEARING.finditer(text))) > 1
                or any(when != date for when, _ in _continuation_hearings(text))):
            return True
        if any(match['pronoun'] and ' '.join(match['name'].casefold().split()) != filed_as
               for match in _APPLICATION.finditer(text)):
            return True
        parsed = extract_appointment_fields([text])
        if any((person := value(parsed.get(role))) and not same_appointment_name(person, debtor)
               for role in ('debtor_name', 'applicant')):
            return True
        if any(value(parsed.get(field)) not in (None, value(fields.get(field))) for field in ('hearing_date', 'doc_date')):
            return True
    return False


def _spread_rescan(captured, spread, baseline):
    from sro_robot.core.appointment_extract import same_appointment_name, _readings

    (width, height), cut, native = spread
    proof = captured['appointment_spread'].get('wide_rescan')
    if not (isinstance(proof, dict) and width >= 1.8 * height and width * height <= 4_000_000
            and type(proof.get('left_inset')) is int and 0 < proof['left_inset'] < cut * .8):
        return None
    reads = proof.get('readings')
    if not isinstance(reads, list) or len(reads) != 2 or any(
        not isinstance(pair, list) or len(pair) != 2 or pair[0] == pair[1] or any(
            not isinstance(text, str) or not text.strip() or len(text) > 100_000 or '\f' in text for text in pair)
        for pair in reads
    ):
        return None
    fields, hearing, linked = _spread_fields(reads, evidence_variant=2)
    if not (linked and fields.get('hearing_date', {}).get('source') == 'appointment:spread-continuation'):
        return None
    debtor = value(fields.get('debtor_name'))
    if not debtor or any(value(fields.get(name)) != field['value']
                         and not (name == 'applicant' and 'applicant' not in fields
                                  and same_appointment_name(field['value'], debtor))
                         for name, field in baseline.items()):
        return None
    if _spread_conflicts(fields, reads[0][0], [*_readings(captured.get('variants')), *native[0], *native[1]]):
        return None
    return fields, hearing, linked


def _wide_filing_fields(captured, spread, baseline):
    """Use a complete order and an explicitly named petition subject on the left page."""
    from sro_robot.core.appointment_extract import (
        _CAPTION_CASE_ROW, _CASE_LINE, _COMPANY_PETITION, _FILING_REJECTED, _HEADING, _HEARING,
        _HEARING_REVISION, _PARTY_LABEL, _SHORT_CAPTION_CASE, _operative,
        _party_label_identity, _readings, appointment_requested_filer,
        appointment_repeated_role_conflict, extract_appointment_fields, same_appointment_name,
    )

    (width, height), cut, (native_left, right) = spread
    regions = captured['appointment_spread']
    proof = regions.get('wide_filing_rescan')
    if (not isinstance(proof, dict) or width < 1.8 * height or width * height > 4_000_000
            or proof.get('protocol') != 'appointment-wide-filing-v1' or proof.get('completed_reads') != 2
            or proof.get('transforms') != ['resize-1.5-contrast-1.12', 'resize-1.5-grayscale-autocontrast']
            or type(proof.get('principal_inset')) is not int or not .30 * cut <= proof['principal_inset'] <= .65 * cut
            or type(proof.get('left_inset')) is not int
            or proof['left_inset'] != proof['principal_inset'] - round(.08 * cut)):
        return None
    principal = regions.get('wide_rescan')
    if isinstance(principal, dict) and principal.get('left_inset') != proof['principal_inset']:
        return None
    readings = _readings(proof.get('readings'))
    if len(readings) != 2 or readings[0] == readings[1] or any(not text or '\f' in text for text in readings):
        return None
    applicants = [appointment_requested_filer(text) for text in readings]
    if not all(applicants):
        return None
    filer, other = applicants
    case, name = filer['case'], filer['value']
    if (case != other['case'] or not _appointment_party_identity(name)
            or not same_appointment_name(name, other['value'])
            or any(filer['identity'][key] != other['identity'][key]
                   for key in filer['identity'].keys() & other['identity'].keys())
            or len({p['former_surname'] for p in applicants if p['former_surname']}) > 1):
        return None
    values = [extract_appointment_fields([text]) for text in readings]
    required = ('case_number', 'doc_date', 'court', 'hearing_date')
    if any(not value(values[0].get(key)) or value(values[0].get(key)) != value(values[1].get(key)) for key in required):
        return None
    if value(values[0]['case_number']) != case or any(
            not (heading := _operative(text)) or _HEARING_REVISION.search(text, heading.end())
            or (_date := fields['hearing_date'])['source_start'] < heading.end()
            or not _outside_quotes(text[heading.end():_date['source_start']], _date['source_start'] - heading.end())
            or list(_continuation_hearings(text[heading.end():])) != [(_date['value'], (
                _date['source_start'] - heading.end(), _date['source_end'] - heading.end()))]
            for text, fields in zip(readings, values)):
        return None
    # Everything used for this card is on the left. The second crop must be
    # readable and contain no conflicting act, participant or schedule.
    if any(len(set(re.findall(r'\b[а-яё]{3,}\b', text.casefold()))) < 25
           or _spread_caption(text) or _COMPANY_PETITION.search(text, 0, 750)
           or _FILING_REJECTED.search(text) or _HEADING.search(text) or _HEARING.search(text)
           or _HEARING_REVISION.search(text)
           or {normalize_case_number(m[0].upper()) for m in re.finditer(rf'\b{CASE_NUMBER_TOKEN}\b', text, re.I)} - {case}
           for text in right):
        return None
    prior = dict.fromkeys((*_readings(captured.get('variants')), *native_left, *right))
    for text in prior:
        existing = extract_appointment_fields([text])
        if (appointment_repeated_role_conflict(text)
                or any(normalize_case_number(match['value']) != case for pattern in (_CASE_LINE, _CAPTION_CASE_ROW)
                       for match in pattern.finditer(text))
                or any(normalize_case_number(match['value']) != case[:-4] + case[-2:]
                       for match in _SHORT_CAPTION_CASE.finditer(text))
                or any(value(existing.get(key)) not in (None, value(values[0].get(key))) for key in ('doc_date', 'hearing_date'))
                or any((person := value(existing.get(role))) and not same_appointment_name(name, person)
                       for role in ('debtor_name', 'applicant', 'practitioner'))
                or any(not same_appointment_name(name, _party_label_identity(match['value'].strip(' \t,.'))[0])
                       for match in _PARTY_LABEL.finditer(text))
                or ((heading := _operative(text)) and (_HEARING_REVISION.search(text, heading.end())
                    or _FILING_REJECTED.search(text, heading.end())
                    or len(list(_HEARING.finditer(text, heading.end()))) > 1))):
            return None
    if any((person := value(baseline.get(role))) and not same_appointment_name(name, person)
           for role in ('debtor_name', 'applicant', 'practitioner')):
        return None
    if any(key in baseline and value(baseline[key]) != value(values[0][key]) for key in required):
        return None
    return {**{key: {**values[0][key], 'source_variant': 2, 'source_page': 1, 'source': 'appointment:wide-filing'}
               for key in required},
            'debtor_name': {'value': name, 'source_variant': 2, 'source_page': 1, 'source': 'appointment:wide-filing',
                            'source_start': filer['source_start'], 'source_end': filer['source_end']}}


def _appointment_result(fields, hearing, *, linked=True, name_readings=None):
    from sro_robot.core.appointment_extract import _NAME, _PARTY_DETAILS
    from sro_robot.core.morph import review_person_triplet

    fields = fields.copy()
    for role in ('debtor_name', 'applicant', 'practitioner'):
        if (field := fields.get(role)) and name_readings:
            evidence = name_readings.get(field['source_variant'], '')
            spelling = evidence[field['source_start']:field['source_end']]
            if not (name := NAME_TRIPLE.fullmatch(spelling)) or not re.fullmatch(_NAME, spelling):
                continue
            annotation = spelling[name.end(1):name.start(2)]
            if _PARTY_DETAILS.match(annotation) or re.fullmatch(
                    r'\s*\(\s*(?:должник|заявитель|кредитор|представитель|управляющий|судья|гражданин|гражданка)\s*\)\s*',
                    annotation, re.I):
                continue
            nominative = review_person_triplet(name.groups())
            if not nominative and '(' not in spelling:
                continue
            fields[role] = {**field, 'value': ' '.join(nominative.parts if nominative else name.groups())}
            if not nominative or nominative.uncertain:
                fields[role]['name_case_uncertain'] = True
    event = 'hearing' if hearing else 'practitioner' if 'practitioner' in fields else 'unknown'
    required = PRACTITIONER_APPOINTMENT_REQUIRED if event == 'practitioner' else APPOINTMENT_REQUIRED
    missing = [name for name in required if name not in fields]
    repeated_filer = fields.get('debtor_name', {}).get('source') == 'appointment:repeated-filer'
    return {'version': 'expert-appointment:v4', 'review_kind': 'appointment', 'entity_kind': None,
            'subject_role': None, 'subject_is_debtor': False, 'applicable_fields': list(fields),
            'fields': fields, 'appointment_event': event,
            'approval_allowed': linked and not missing and not repeated_filer,
            'missing_required_fields': missing,
            **({'manual_debtor_confirmation_allowed': True}
               if linked and not missing and repeated_filer and event == 'hearing' else {})}


def _filing_caption_candidate(captured, proposed, evidence, *, page_readings):
    """Offer the implicit caption subject for human review, never for draft automation."""
    from sro_robot.core.appointment_extract import (
        _PARTY_LABEL, _readings, appointment_caption_subject, appointment_caption_subject_conflicts,
        extract_appointment_fields,
    )
    if (not page_readings or {'applicant', 'debtor_name', 'practitioner'} & proposed.keys()
            or not {'case_number', 'doc_date', 'hearing_date'} <= proposed.keys()):
        return None, []
    parent = captured.get('appointment_party_rescan')
    if (not isinstance(parent, dict) or parent.get('protocol') != PAGE_RESCAN_PROTOCOL
            or parent.get('engine') != 'macOS Vision' or not parent.get('platform')
            or not isinstance(source := parent.get('source_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', source) or source != captured.get('input_sha256')):
        return None, []
    crop = parent.get('filing_caption')
    if (not isinstance(crop, dict) or crop.get('protocol') != FILING_CAPTION_PROTOCOL
            or crop.get('completed_reads') != 2):
        return None, []
    width, height, bottom = parent.get('photo_width'), crop.get('height'), crop.get('bottom')
    if (any(type(v) is not int or v <= 0 for v in (width, height, bottom))
            or height < width or width * height > 12_000_000 or bottom != height * 3 // 5):
        return None, []
    reads = _readings(crop.get('readings'))
    if len(reads) != 2 or any('\f' in text for text in reads):
        return None, []
    left, right = [appointment_caption_subject(text) for text in reads]
    case = value(proposed['case_number'])
    if (not left or not right or left['case'] != case or right['case'] != case
            or left['value'] != right['value'] or not _appointment_party_identity(left['value'])):
        return None, []
    # No explicit role or other case from a full reading may be overridden.
    blocked = {'applicant', 'debtor_name', 'practitioner'}
    for text in [*evidence, *reads]:
        fields = extract_appointment_fields([text])
        if (_PARTY_LABEL.search(text) or blocked & fields.keys()
                or appointment_caption_subject_conflicts(text, left['value'], case)
                or any(value(fields[field]) != value(proposed[field])
                       for field in ('case_number', 'doc_date', 'hearing_date') if field in fields)):
            return None, []
    return {'value': left['value'], 'source': 'appointment:caption-inferred',
            'source_variant': len(evidence), 'source_page': 1,
            'source_start': left['source_start'], 'source_end': left['source_end']}, reads


def _appointment_actor_candidate(captured, proposed, variants, evidence):
    from sro_robot.core.appointment_extract import (
        _SHORT_CAPTION_CASE, appointment_filing_actor, appointment_repeated_role_conflict,
        extract_appointment_fields, same_appointment_name,
    )

    name, case = value(proposed.get('applicant')), value(proposed.get('case_number'))
    metadata = captured.get('capture')
    if (not case or not value(proposed.get('doc_date')) or not _appointment_party_identity(name)
            or {'debtor_name', 'hearing_date', 'practitioner'} & proposed.keys()
            or len(variants) < 2 or variants[0] == variants[1]
            or not isinstance(metadata, dict) or metadata.get('protocol') != CAPTION_RESCAN_PROTOCOL):
        return None
    reads = captured.get('readings', [])
    if not isinstance(reads, list) or len(reads) < 2 or any(
            not isinstance(item, dict) or item.get('config') != config
            or not isinstance(item.get('text'), str) or item['text'].strip() != text.strip()
            for item, config, text in zip(reads, ('--psm 3', '--psm 6'), variants)):
        return None
    def raw_cases(text):
        return {normalize_case_number(match[0].upper())
                for match in re.finditer(rf'\b{CASE_NUMBER_TOKEN}\b', text, re.I)}

    if any(raw_cases(text) != {case} for text in variants[:2]):
        return None
    proofs = [appointment_filing_actor(text, name, case) for text in variants[:2]]
    if (not all(proofs) or proofs[0]['court_filing'] != proofs[1]['court_filing']
            or len({p['former_surname'] for p in proofs if p['former_surname']}) > 1
            or not any(p['unquoted'] for p in proofs)):
        return None
    for text in dict.fromkeys(evidence):
        fields = extract_appointment_fields([text])
        if (appointment_repeated_role_conflict(text)
                or value(fields.get('case_number')) not in (None, case)
                or raw_cases(text) - {case}
                or any(normalize_case_number(m['value'].upper()) != case[:-4] + case[-2:]
                       for m in _SHORT_CAPTION_CASE.finditer(text))
                or any((person := value(fields.get(role))) and not same_appointment_name(name, person)
                       for role in ('applicant', 'debtor_name', 'practitioner'))):
            return None
    index = 0 if proofs[0]['unquoted'] else 1
    start, end = proofs[index]['span']
    return {'value': proofs[index]['value'], 'source': 'appointment:repeated-filer',
            'source_variant': index, 'source_page': 1, 'source_start': start, 'source_end': end}


def appointment_projection(captured):
    """Project an explicitly classified intake, including visible extraction failure."""
    from sro_robot.core.appointment_extract import (
        appointment_preserves_fields, extract_appointment_fields, has_hearing_appointment, _readings,
    )
    if spread := appointment_spread(captured):
        docket = _spread_docket(captured, spread)
        fields, hearing, linked = _spread_fields(spread[2], recovered_docket=docket)
        if (fields.get('hearing_date', {}).get('source') == 'appointment:spread-continuation'
                and _spread_conflicts(fields, spread[2][0][0], _readings(captured.get('variants')))):
            fields.pop('hearing_date')
            linked = False
        name_readings = {0: '\n\f\n'.join(page[0] for page in spread[2])}
        details = captured['appointment_spread']
        if not linked and (rescanned := _spread_rescan(captured, spread, fields)):
            fields, hearing, linked = rescanned
            name_readings = {2: '\n\f\n'.join(page[0] for page in details['wide_rescan']['readings'])}
        if not linked and (filing := _wide_filing_fields(captured, spread, fields)):
            fields, hearing, linked = filing, True, True
            name_readings = {2: details['wide_filing_rescan']['readings'][0]}
        result = _appointment_result(fields, hearing, linked=linked, name_readings=name_readings)
        if not linked:
            result['appointment_block_reason'] = 'spread_case_unverified'
        return result
    if captured and 'appointment_spread' in captured:
        result = _appointment_result({}, False, linked=False)
        result['appointment_block_reason'] = 'spread_layout_unverified'
        return result

    variants = _readings(captured.get('variants')) if captured else []
    caption_readings = _readings(captured.get('appointment_caption_readings'))[:2] if captured else []
    hearing_readings = _readings(captured.get('appointment_hearing_readings')) if captured else []
    source_hash = captured.get('appointment_hearing_source_sha256') if captured else None
    metadata = captured.get('capture') if captured else None
    automated_caption = isinstance(metadata, dict) and metadata.get('protocol') == CAPTION_RESCAN_PROTOCOL
    baseline = extract_appointment_fields(variants) if automated_caption else None
    if automated_caption:
        caption_readings = _appointment_caption_readings(captured, variants, baseline)
    readings = captured.get('readings', []) if captured else []
    modern_caption = captured and ('appointment_caption_source_sha256' in captured
                                   or isinstance(readings, list) and any(
                                       isinstance(item, dict) and item.get('purpose') == 'appointment-caption'
                                       for item in readings))
    if modern_caption and not automated_caption:
        caption_readings = []
    last_reading = readings[-1] if isinstance(readings, list) and readings else None
    if not (len(hearing_readings) == 1 and isinstance(metadata, dict)
            and metadata.get('protocol') == HEARING_RESCAN_PROTOCOL and isinstance(source_hash, str)
            and re.fullmatch(r'[0-9a-f]{64}', source_hash) and source_hash == captured.get('input_sha256')
            and isinstance(last_reading, dict) and last_reading.get('config') == '--psm 4'
            and isinstance(last_reading.get('text'), str)
            and last_reading['text'].strip() == hearing_readings[0].strip()):
        hearing_readings = []
    if hearing_readings:
        proposed = extract_appointment_fields(variants, caption_readings, hearing_readings=hearing_readings)
    else:
        proposed = extract_appointment_fields(variants, caption_readings) if caption_readings else extract_appointment_fields(variants)
    evidence_variants = [*variants, *caption_readings, *hearing_readings]
    if automated_caption:
        for name in tuple(proposed):
            field = proposed[name]
            if name not in baseline and (not _expert_evidence(field, evidence_variants)
                    or not _outside_quotes(evidence_variants[field['source_variant']], field['source_start'])):
                del proposed[name]
        for name in ('applicant', 'debtor_name'):
            if name not in baseline and not _appointment_party_identity(value(proposed.get(name))):
                proposed.pop(name, None)
        if not _appointment_party_identity(value(proposed.get('debtor_name'))):
            for name in tuple(proposed):
                if name.startswith('debtor_') and name not in baseline:
                    del proposed[name]
        if not appointment_preserves_fields(baseline, proposed):
            proposed = baseline
    if captured:
        party, party_readings = _appointment_party_rescan(captured, proposed, evidence_variants, variants)
        proposed.update(party)
        evidence_variants.extend(party_readings)
        inferred, filing_readings = _filing_caption_candidate(
            captured, proposed, evidence_variants, page_readings=party_readings,
        )
        if inferred:
            proposed['debtor_name'] = inferred
            evidence_variants.extend(filing_readings)
        if actor := _appointment_actor_candidate(captured, proposed, variants, evidence_variants):
            proposed.pop('applicant')
            proposed['debtor_name'] = actor
    evidence_keys = {'value', 'source', 'source_variant', 'source_start', 'source_end', 'source_page'}
    fields = {name: {key: val for key, val in proposed[name].items() if key in evidence_keys}
              for name in APPOINTMENT_FIELDS
              if isinstance(proposed.get(name), dict) and _expert_evidence(proposed[name], evidence_variants)}
    # A partial hearing must never be approved through the practitioner path.
    hearing = 'hearing_date' in fields or has_hearing_appointment(variants)
    return _appointment_result(fields, hearing, name_readings=dict(enumerate(evidence_variants)))


def _expert_caption_metadata(variants, case_field, date_field):
    """Verify the parsed metadata and bind it to spans in the saved readings."""
    case_value = normalize_case_number(value(case_field))
    date_value = value(date_field)
    case_span = date_span = None
    for index, text in enumerate(variants):
        decision_heading = _DECISION_TITLE.search(text, 0, 650)
        other_heading = _OTHER_ACT_TITLE.search(text, 0, 650)
        heading = decision_heading or other_heading
        case = _EXPERT_CASE_LINE.search(text, heading.end(), heading.end() + 250) if heading else None
        if not case or normalize_case_number(case['number']) != case_value:
            return None
        full_text = _decision_full_text_date(text, case_value)
        current_decision = (decision_heading and (not other_heading or decision_heading.start() < other_heading.start())
                            and _outside_quotes(text, decision_heading.start()))
        if current_decision and not full_text:
            caption_end = _page_window_end(text, heading.end(), min(len(text), heading.end() + 650))
            hearing = _EXPERT_HEARING.search(text, case.end(), caption_end)
            if hearing:
                caption_end = hearing.start()
            # A rejected exact current-decision pair cannot become a generic row date.
            if any(_outside_quotes(text, pair.start()) for pair in
                   _EXPERT_DECISION_DATE_PAIR.finditer(text, case.end(), caption_end)):
                return None
        row_start = text.rfind('\n', 0, case.start()) + 1
        anchored = [full_text] if full_text else []
        for candidate, start, end in (() if full_text else _date_candidates(text)):
            before_case = (row_start <= start < end <= case.start()
                           and not text[row_start:start].strip(' \t')
                           and _CASE_DATE_GAP.fullmatch(text[end:case.start()]))
            gap = text[case.end():start] if 0 <= start - case.end() <= 180 else None
            after_case = gap is not None and (
                not gap.strip(' \t') or (
                    _CITY_DATE_GAP.fullmatch(gap) is not None
                    and _CITY_DATE_END.match(text, end) is not None
                )
            )
            if before_case or after_case:
                anchored.append((candidate, start, end))
        if len(anchored) != 1 or anchored[0][0] != date_value:
            return None
        if index == case_field['source_variant']:
            case_span = case.span('number')
        if index == date_field['source_variant']:
            date_span = anchored[0][1:]
    return {
        'case_number': {**case_field, 'source_start': case_span[0], 'source_end': case_span[1]},
        'doc_date': {**date_field, 'source_start': date_span[0], 'source_end': date_span[1]},
    }


def _expert_address_evidence(kind, fields, variants, *, variant):
    address = fields.get('address')
    address_kind = fields.get('address_kind')
    address_types = {'registration', 'actual'} if kind == 'person' else {'registration', 'postal', 'actual'}
    return (isinstance(address, dict) and _expert_evidence(address, variants, variant=variant)
            and (kind == 'person' or not address.get('address_partial'))
            and isinstance(address_kind, dict) and _expert_evidence(address_kind, variants, variant=variant)
            and value(address_kind) in address_types)


def _complete_expert_fields(kind, fields, required, variants, *, variant=None):
    if not all(isinstance(fields.get(name), dict) and _expert_evidence(
            fields[name], variants, variant=variant if name not in {'case_number', 'doc_date'} else None,
    ) for name in required):
        return False
    if kind != 'person' and not _expert_address_evidence(kind, fields, variants, variant=variant):
        return False
    inn = value(fields['inn'])
    return (valid_inn(inn) and len(digits(inn)) == (10 if kind == 'legal_entity' else 12)
            and {'person': valid_snils, 'legal_entity': valid_ogrn, 'sole_proprietor': valid_ogrnip}[kind](
                value(fields[required[2]]),
            ))


def _expert_card(kind, fields):
    primary = {name: {k: v for k, v in fields[name].items()
                      if k in {'value', 'source', 'source_variant', 'source_start', 'source_end', 'source_page',
                               'address_partial', 'address_kind'}}
               for name in EXPERT_FIELDS[kind] if name in fields}
    return {'version': EXPERT_VERSION, 'entity_kind': kind, 'subject_role': 'debtor', 'subject_is_debtor': True,
            'applicable_fields': list(primary), 'fields': primary}


def _expert_bankruptcy_caption(text, kind, subject, disposition_start):
    from sro_robot.core.entity_extract import IP_PREFIX, LEGAL_PREFIX, _quoted_name_end

    title = _DECISION_TITLE.search(text, 0, 650) or _OTHER_ACT_TITLE.search(text, 0, 650)
    hearing = _EXPERT_HEARING.search(text, title.end(), 2500) if title else None
    findings = _EXPERT_FINDINGS.search(text, hearing.end(), min(3000, disposition_start)) if hearing else None
    if not findings:
        return False
    caption = text[hearing.end():findings.start()]
    if ('\f' in caption or _CIVIL_CAPTION.search(caption) or _REFERENCED_DISPOSITION.search(caption)
            or not (_BANKRUPTCY_CAPTION.search(caption) or (kind == 'person' and _CAPTION_PERSON.search(caption)))):
        return False
    for pattern in (INSOLVENCY_CASE_NAME, BANKRUPTCY_PERSON_NAME, _CAPTION_PERSON, _CAPTION_SELF_APPLICATION):
        for named in pattern.finditer(caption):
            name = NAME_TRIPLE.fullmatch(named['name'])
            if kind != 'person' or not name or _role_identity_key(' '.join(name.groups())) != _role_identity_key(subject):
                return False
    tails = [caption[marker.end():] for marker in _CAPTION_SUBJECT.finditer(caption)]
    for marker in _EXPLICIT_DEBTOR_LINE.finditer(text, title.end(), disposition_start):
        tail = text[marker.end():disposition_start].partition('\n')[0].rstrip('\r')
        if named := NAME_TRIPLE.match(tail):
            if kind != 'person' or _role_identity_key(' '.join(named.groups())) != _role_identity_key(subject):
                return False
        tails.append(tail)
    for tail in tails:
        if IP_PREFIX.match(tail) and kind != 'sole_proprietor':
            return False
        if LEGAL_PREFIX.match(tail):
            end = _quoted_name_end(tail)
            if kind != 'legal_entity' or end is None or normalized(tail[:end]) != normalized(subject):
                return False
    return True


def expert_projection(captured):
    """Admit an evidenced operative debtor and the fields available for review."""
    if not captured:
        return None, 'needs_extraction'
    variants = captured.get('variants', [])
    if (not isinstance(variants, list) or not 1 <= len(variants) <= 5
            or not all(isinstance(text, str) and text.strip() for text in variants)):
        return None, 'needs_extraction'
    if not any(_BANKRUPTCY_TERMS.search(text) for text in variants):
        return None, 'outside_scope'
    observed = captured['observed_pipeline']
    suggestions = observed.get('review_suggestions', [])
    if not isinstance(suggestions, list):
        return None, 'needs_extraction'
    decisions = [item for item in suggestions if isinstance(item, dict)
                 and item.get('kind') in {'operative_person', 'entity_candidate'}
                 and item.get('role') == 'debtor' and isinstance(item.get('role_location'), dict)]
    case_fields = {name: observed.get(name) for name in ('case_number', 'doc_date')}
    if not all(isinstance(field, dict) and _expert_evidence(field, variants) for field in case_fields.values()):
        return None, 'needs_extraction'
    try:
        date(*reversed([int(part) for part in value(case_fields['doc_date']).split('.')]))
    except (TypeError, ValueError):
        return None, 'needs_extraction'
    if case_fields['case_number'].get('warning') and not all(
        _decision_full_text_date(text, value(case_fields['case_number'])) for text in variants
    ):
        return None, 'needs_extraction'
    case_fields = _expert_caption_metadata(variants, case_fields['case_number'], case_fields['doc_date'])
    if not case_fields:
        return None, 'needs_extraction'
    if not decisions:
        return None, 'needs_extraction'
    candidates = options({'review_suggestions': decisions})
    if len(candidates) != len(variants) or len({item['entity_kind'] for item in candidates}) != 1:
        return None, 'needs_extraction'
    kind = candidates[0]['entity_kind']
    required = tuple(name for name in EXPERT_FIELDS[kind] if kind != 'person' or name != 'address')
    actual = {}
    personal_addresses = {}
    for item in candidates:
        role = item['role_location']
        index = role.get('source_variant')
        if not _expert_evidence({**role, 'value': 'debtor'}, variants) or index in actual:
            return None, 'needs_extraction'
        opening = role['source_start']
        if _REFERENCED_DISPOSITION.search(variants[index], max(0, opening - 250), opening):
            return None, 'needs_extraction'
        fields = {**item['fields'], **case_fields}
        if not _complete_expert_fields(kind, fields, required, variants, variant=index):
            return None, 'needs_extraction'
        if not _expert_bankruptcy_caption(variants[index], kind, value(fields[required[0]]), opening):
            return None, 'needs_extraction'
        for name in required[:-2]:
            field = fields[name]
            if item['kind'] == 'operative_person':
                bound = role['source_start'] <= field['source_start'] < field['source_end'] <= role['source_end']
            else:
                bound = role['source_end'] <= field['source_start'] < field['source_end'] <= role['source_end'] + 450
            if not bound:
                return None, 'needs_extraction'
            if name in {required[1], required[2]} and digits(
                variants[index][field['source_start']:field['source_end']]
            ) != digits(value(field)):
                return None, 'needs_extraction'
        actual[index] = {name: fields[name] for name in required}
        if kind == 'person' and _expert_address_evidence(kind, fields, variants, variant=index):
            address = fields['address']
            start, end = address['source_start'], address['source_end']
            if opening <= start < end <= role['source_end']:
                address_type = value(fields['address_kind'])
                if address_type == 'actual' and (
                    address.get('address_partial')
                    or not _EXPERT_RESIDENCE_LABEL.search(variants[index], opening, start)
                    or ' '.join(variants[index][start:end].split()) != value(address)
                ):
                    continue
                personal_addresses[index] = {**address, 'address_kind': address_type}
    if len({tuple(normalized(value(fields[name])) for name in required) for fields in actual.values()}) != 1:
        return None, 'needs_extraction'
    for native_kind, scope in EXPERT_FIELDS.items():
        native_name = observed.get(scope[0])
        if (isinstance(native_name, dict) and native_name.get('source') == _EXPERT_ROLE_SOURCES[native_kind]
                and value(native_name)):
            identity = _role_identity_key if native_kind == kind == 'person' else normalized
            if native_kind != kind or identity(value(native_name)) != identity(value(actual[0][required[0]])):
                return None, 'needs_extraction'
    output = actual[0]
    if (len(personal_addresses) == len(variants)
            and len({(normalized(value(field)), field['address_kind']) for field in personal_addresses.values()}) == 1):
        output['address'] = {
            **personal_addresses[0],
            'address_partial': any(field.get('address_partial') for field in personal_addresses.values()),
        }
    return _expert_card(kind, output), 'ready'
