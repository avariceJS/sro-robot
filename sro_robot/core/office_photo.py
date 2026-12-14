"""Recover review evidence from separate readings of the same original photograph."""
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import re
import subprocess

from . import extract, morph, ocr
from .appointment_extract import (APPOINTMENT_SOURCE_FIELDS, _direct_act_context, _findings_caption_cases,
                                 _HEARING, _HEARING_REVISION, _TITLE, appointment_task_proposal,
                                 extract_appointment_fields, operative_hearing_dates, same_appointment_name)
from .models import DebtorCard, Field
from .person_attributes import REGISTRATION_LABEL, detect_person_attributes
from .photo_layout import spread_cut
from .photo_rescan import capture_appointment_party, read_event_detail, read_spread_biography
from sro_robot.research.review_schema import CAPTION_RESCAN_PROTOCOL, SPREAD_RESCAN_PROTOCOL

# A named filing and its own closed biography. Physical page and role boundaries
# must survive OCR before any identifier or address can belong to this occurrence.
_NAME = (rf"(?P<name>{extract.WORD}(?:[ \t]*\([А-ЯЁа-яё-]{{2,40}}(?:, [А-ЯЁа-яё-]{{2,40}})?\))?"
         rf"[ \t\r\n]+{extract.WORD}[ \t\r\n]+{extract.WORD})")
_BIO = re.compile(_NAME + r"[ \t\r\n]*\((?P<bio>(?:[^()\f«»\"“”]|\((?:ИНН|СНИЛС)\)){5,550})\)")
_INLINE_BIO = re.compile(_NAME + r"[,.;][ \t\r\n]*(?P<bio>\d{2}\.\d{2}\.\d{4}"
                         r"[^()\f«»\"“”]{1,540}?)(?=[, \t\r\n]+(?i:о[ \t\r\n]+(?:признании"
                         r"|(?P<own_filing>несостоятельности[ \t\r\n]*\([ \t\r\n]*банкротстве[ \t\r\n]*\)"
                         r"[ \t\r\n]+граждан(?P<feminine>ки|ина))))\b)")
_DEBTOR_PETITION_LEAD = re.compile(
    r"(?im)^[ \t]*(?:ознакомившись[ \t\r\n]+с[ \t\r\n]+заявлением|"
    r"рассмотрев[ \t\r\n]+заявление)[ \t\r\n]+должника[ \t\r\n]*\Z",
)
_DEBTOR_PETITION_FINDINGS = re.compile(
    r"[, \t\r\n]*(?:и[ \t\r\n]+приложенными[ \t\r\n]+к[ \t\r\n]+заявлению"
    r"[ \t\r\n]+(?:документами|материалами)[, \t\r\n]*)?"
    r"\r?\n[ \t]*(?:суд[ \t]+)?установил[ао]?[ \t]*[.:]", re.I,
)
_PHOTO_SECTION_WORDS = ("установил", "определил", "решил", "постановил")
_PHOTO_SECTION_HEADING = re.compile(
    r"^[ \t]*(?:(?:арбитражный[ \t]+)?суд[ \t]+)?(?:"
    + "|".join(r"[ \t]*".join(word) for word in _PHOTO_SECTION_WORDS)
    + r")[ \t]*[ао]?[ \t]*[.:]", re.I | re.M,
)
_INLINE_DEBTOR_PARTICULARS = re.compile(
    r"\d{2}\.\d{2}\.\d{4}[ \t]*(?:года[ \t]+рождения|г\.[ \t]*р\.)\s*[,;]\s*"
    r"(?:место\s+рождения\s*:\s*(?:г\.|с\.|пгт\.?|пос\.|дер\.)\s*"
    r"(?-i:[А-ЯЁ][а-яё-]*(?:[ \t]+[А-ЯЁ][а-яё-]*){0,3})[ \t]*[,;]\s*)?"
    r"(?:ИНН\s*[:№]?\s*(?:\d[ \t]*){12}\s*[,;]\s*"
    r"|СНИЛС\s*[:№]?\s*\d{3}[ \t-]*\d{3}[ \t-]*\d{3}[ \t-]*\d{2}\s*[,;]\s*){2}", re.I,
)
_FILING = re.compile(r"\b(?:заявлени[яею]|заявлением|должник[ау]?|граждан(?:ина|ки))"
                     r"(?:\s+(?:должника|гражданина|гражданки))*\s*$", re.I)
_BIRTH = re.compile(r"\s*(?:дата\s+рождения\s*[:–—-]?\s*)?\d{2}\.\d{2}\.\d{4}\b", re.I)
_RESIDENCE = re.compile(
    rf"\b(?P<registration>{REGISTRATION_LABEL})\s*[:–—-]?\s*"
    r"|\b(?P<actual>место\s+(?:жительства|проживания)|фактический\s+адрес|адрес\s+проживания)\s*[:–—-]\s*"
    r"|\b(?P<untyped>адрес)\s*[:–—-]\s*", re.I,
)


_PETITION_SUBJECT = re.compile(
    r"\bпросит[ \t]*:[ \t\r\n]*(?:[-–—•][ \t]*)?признать\s+"
    r"(?:несостоятельн[а-яё]*\s*\(\s*банкрот[а-яё]*\s*\)|банкрот[а-яё]*)\s+$", re.I,
)


_SELF_PETITION_CAPTION = re.compile(
    r"(?i:\b(?:при\s+рассмотрении(?:\s+вопроса\s+о\s+принятии)?|рассмотрев)\s+заявлени[ея]\s+)"
    + _NAME + r"(?i:[ \t\r\n]+ИНН[ \t:№]*(?P<inn>\d{12})\s*,\s*о\s+признании\s+"
    r"(?:его\s+несостоятельным|е[её]\s+несостоятельной|себя\s+несостоятельн(?:ым|ой))"
    r"\s*\(\s*банкротом\s*\))",
)


def _self_petition_identity(variants, case):
    identities = set()
    for text in variants:
        header = text[:4000].split("\f", 1)[0]
        header = re.split(r"(?im)^[ \t]*(?:суд[ \t]+)?(?:установил[ао]?|определил[ао]?|решил[ао]?)\s*:",
                          header, maxsplit=1)[0]
        if extract._case_candidates(header) != {case}:
            continue
        for match in _SELF_PETITION_CAPTION.finditer(header):
            if (extract.valid_person_inn(match["inn"]) and extract._outside_quotes(header, match.start())
                    and extract._party_context_current(header, match.start())):
                identities.add((" ".join(match["name"].split()).casefold(), match["inn"]))
    return identities.pop() if len(identities) == 1 else None


@dataclass(frozen=True)
class _PhotoBiography(extract._ApplicationCandidate):
    requested: bool = False
    conflicting_ids: bool = False


def biographies(text, *, petition_identity=None):
    from itertools import chain
    page = text[:40_000].replace("_", " ")
    for match in chain(_BIO.finditer(page), _INLINE_BIO.finditer(page)):
        if "\f" in match[0] or not extract._outside_quotes(text, match.start()):
            continue
        name = extract.NAME_TRIPLE.fullmatch(match["name"])
        normalized = morph.review_person_triplet(name.groups()) if name else None
        requested = not extract._party_context_current(text, match.start(), filing_order=True)
        if requested:
            # A request to declare the already identified debtor bankrupt may
            # describe that same person's biography. It cannot establish a role.
            petition = _PETITION_SUBJECT.search(text, max(0, match.start() - 150), match.start())
            if (not petition or not petition_identity or not normalized
                    or not same_appointment_name(petition_identity[0], match["name"])
                    or not extract._party_context_current(text, petition.start())):
                continue
        start, end = match.span("bio")
        bio = text[start:end]
        if (not normalized
                or extract._personal_section_end(text, start, end, after_name=True) != end
                or extract._FOREIGN_BIOGRAPHY_PERSON.search(bio)
                or any(extract._PATRONYMIC_SHAPE.fullmatch(m[3]) for m in extract.NAME_TRIPLE.finditer(bio))):
            continue
        prefix = text[max(0, match.start() - 150):match.start()]
        inline_debtor_filing = match.re is _INLINE_BIO and bool(match["own_filing"])
        if inline_debtor_filing:
            intro = max(0, match.start() - 150)
            lead = _DEBTOR_PETITION_LEAD.search(prefix)
            cases = _findings_caption_cases(text[:match.start()])
            title = _TITLE.search(text, 0, intro + lead.start()) if lead else None
            findings = _DEBTOR_PETITION_FINDINGS.match(text, match.end("own_filing"))
            if (not lead or requested or "\f" in text[:match.start()]
                    or not title or _PHOTO_SECTION_HEADING.search(text, title.end(), intro + lead.start())
                    or not findings
                    or (match["feminine"] == "ки") != normalized.parts[2].casefold().endswith("а")
                    or len(cases) != 1 or extract._case_candidates(text) != cases
                    or not _direct_act_context(text, match.end("own_filing"))):
                continue
        self_filer = re.match(r"\s*обратил(?:ся|ась)\s+в\s+арбитражный\s+суд", text[match.end():], re.I)
        if not _FILING.search(prefix) and not (_BIRTH.match(bio) and (extract._BIRTHPLACE_SPAN.search(bio) or self_filer)):
            continue
        if extract._OTHER_PERSON_CONTEXT.search(re.split(r"[,.;\f]", prefix.rstrip(" ,:\t\r\n–—-"))[-1]):
            continue
        facts = detect_person_attributes(text, start, end)
        candidate = _PhotoBiography(
            name=" ".join(name.groups()), name_location=match.span("name"), normalized_name=normalized.parts,
            anchor_kind="inline_debtor_filing" if inline_debtor_filing else "petition_biography", requested=requested,
        )
        if facts.ambiguous_fields:
            if (requested or inline_debtor_filing) and {"inn", "snils"}.intersection(facts.ambiguous_fields):
                yield replace(candidate, conflicting_ids=True)
            continue
        if inline_debtor_filing:
            birth_and_ids = _INLINE_DEBTOR_PARTICULARS.match(bio)
            if not birth_and_ids or not (facts.inn and facts.snils):
                continue
            remainder = bio[birth_and_ids.end():]
            if remainder.strip(" ,;\t\r\n"):
                label = _RESIDENCE.match(remainder)
                if (not label or not facts.address_location
                        or facts.address_location != (start + birth_and_ids.end() + label.end(),
                                                     start + len(bio.rstrip(" ,;\t\r\n")))):
                    continue
        attrs = {}
        for attr, label in (("inn", extract._PETITION_INN_LABEL), ("snils", extract._PETITION_SNILS_LABEL)):
            loc = getattr(facts, attr + "_location")
            if loc and label.search(text, start, loc[0]):
                attrs[attr] = getattr(facts, attr)
                attrs[attr + "_location"] = loc
        if requested and "inn" not in attrs:
            continue
        labels = list(_RESIDENCE.finditer(bio))
        if len(labels) == 1 and not extract._COMPETING_ADDRESS_LABEL.search(bio, labels[0].end()):
            label = labels[0]
            kind = "registration" if label["registration"] else "actual" if label["actual"] else None
            stop = extract._REVIEW_ADDRESS_STOP.search(bio, label.end())
            # No intervening clause or second actor may be absorbed into the address.
            tail = bio[label.end():stop.start() if stop else len(bio)].rstrip(" ,;.\r\n")
            left = start + label.end()
            if (facts.address and not facts.address_partial and facts.address_location == (left, left + len(tail))):
                attrs.update(address=facts.address, address_location=facts.address_location,
                             address_kind=kind)
            elif re.fullmatch(r"[\w., /–—-]{5,250}", " ".join(tail.split())):
                # A comma-delimited street followed by a bare building number
                # is common in postal addresses. Require the complete locality
                # and every preceding component to be recognizable.
                parts = [part.strip() for part in " ".join(tail.split()).split(",")]
                if (len(parts) >= 3 and re.fullmatch(extract.UNIT_NUMBER_PATTERN, parts[-1])
                        and extract._POSTAL_STREET.fullmatch(parts[-2])
                        and any(extract._POSTAL_SETTLEMENT.fullmatch(part) for part in parts[:-2])
                        and all(re.fullmatch(r"\d{6}", part) or extract._OPERATIVE_ADMIN_COMPONENT.fullmatch(part)
                                or extract._POSTAL_SETTLEMENT.fullmatch(part) for part in parts[:-2])):
                    attrs.update(address=" ".join(tail.split()), address_location=(left, left + len(tail)),
                                 address_kind=kind)
        postal = extract._operative_postal_address(bio)
        if postal and not postal[3] and len(labels) == 1:
            address, kind, (left, right), _ = postal
            attrs.update(address=address, address_kind=None if labels[0]["untyped"] else kind, address_location=(start + left, start + right))
        if attrs:
            yield replace(candidate, **attrs)


def _field_key(attr, value):
    if attr == "address" and value:
        # Spaces beside printed punctuation do not change a postal component.
        return re.sub(r"[.,:\s]+", " ", value.casefold()).strip()
    return value


def _conflicting_debtor_label(readings, name):
    from .appointment_extract import _PARTY_LABEL, _party_evidence_current, _party_label_identity
    for text in dict.fromkeys(readings):
        for match in _PARTY_LABEL.finditer(text):
            if match["label"].casefold() == "должник" and _party_evidence_current(text, match.start(), match.end()):
                literal = _party_label_identity(match["value"].strip(" ,."))[0]
                if not same_appointment_name(literal, name):
                    return True
    return False


def _review_person(card, variants, readings, locations=None):
    if (not isinstance(card, DebtorCard) or not card.case_number.value
            or not card.review_suggestions_complete or len(card.review_suggestions) >= 8):
        return
    case = card.case_number.value
    from .appointment_extract import _CASE_LINE
    if any(any(extract.validators.normalize_case_number(m["value"]) != case for m in _CASE_LINE.finditer(text))
           or extract_appointment_fields([text]).get("case_number", {}).get("value", case) != case
           for text in variants):
        return
    original = readings
    readings = [extract._clean(text) for text in readings]
    petition_identity = _self_petition_identity(variants, case) if any("просит" in t.casefold() for t in readings) else None
    occurrences = []
    for index, text in enumerate(readings):
        if "\f" in text:
            continue
        cases = extract._case_candidates(text) or {extract_appointment_fields([text]).get("case_number", {}).get("value")}
        if cases == {case}:
            occurrences.extend((index, option) for option in biographies(text, petition_identity=petition_identity))

    if any(option.conflicting_ids for _, option in occurrences):
        return
    if (any(option.anchor_kind == "inline_debtor_filing" for _, option in occurrences)
            and any(extract._case_candidates(text) - {case} for text in variants)):
        return
    names = {option.normalized_name for _, option in occurrences}
    if len(names) != 1 or len({index for index, _ in occurrences}) < 2:
        return
    name, = names
    if _conflicting_debtor_label([*variants, *readings], " ".join(name)):
        return
    bound = (card.appointment_evidence or {}).get("fields", {}).get("debtor_name", {}).get("value")
    if bound and not any(same_appointment_name(bound, spelling) for spelling in
                         (" ".join(name), *(item.name for _, item in occurrences))):
        return
    if card.fio and name != tuple(card.fio.split()):
        return

    # A homonym or conflicting identifier invalidates the entire supplemental
    # bundle, including an otherwise plausible address.
    for attr in ("inn", "snils"):
        known = {extract.validators.digits(getattr(card, attr).value or "")}
        if attr == "inn" and petition_identity and same_appointment_name(petition_identity[0], " ".join(name)):
            known.add(petition_identity[1])
        for item in card.review_suggestions:
            fields = item.get("fields", {})
            old_name = tuple(fields.get(key, {}).get("value", "").casefold()
                             for key in ("last_name", "first_name", "middle_name"))
            if old_name == tuple(part.casefold() for part in name):
                known.add(extract.validators.digits(fields.get(attr, {}).get("value", "")))
        observed = {extract.validators.digits(getattr(option, attr) or "") for _, option in occurrences}
        if len((known | observed) - {""}) > 1:
            return

    if any(option.requested for _, option in occurrences):
        id_votes = {index for index, option in occurrences if option.inn == petition_identity[1]}
        if len(id_votes) < 2:
            occurrences = [(index, option) for index, option in occurrences if not option.requested]

    agreed = {}
    for attr in ("inn", "snils", "address", "address_kind"):
        votes = {}
        for index, option in occurrences:
            if value := getattr(option, attr):
                votes.setdefault(_field_key(attr, value), set()).add(index)
        if len(votes) == 1:
            value, voters = next(iter(votes.items()))
            if len(voters) >= 2:
                agreed[attr] = value
    if card.address.value and _field_key("address", card.address.value) != agreed.get("address"):
        agreed.pop("address", None)
    if card.address_kind.value and card.address_kind.value != agreed.get("address_kind"):
        agreed.pop("address", None)
    if "address_kind" not in agreed and any(option.address_kind for _, option in occurrences):
        agreed.pop("address", None)
    if "address" not in agreed:
        agreed.pop("address_kind", None)
    if not agreed:
        return
    # Select an actual occurrence with the most corroborated facts. Never
    # assemble an identity by copying different rows' individual fields.
    index, candidate = max(occurrences, key=lambda row: sum(
        _field_key(attr, getattr(row[1], attr)) == value for attr, value in agreed.items()))
    candidate = replace(candidate, **{attr: None for attr in ("inn", "snils", "address", "address_kind")
                                      if attr not in agreed})
    if not candidate.address:
        candidate = replace(candidate, address_kind=None)
    reads = [*variants, *readings]
    suggestion = extract._person_review_suggestion(reads, len(variants) + index, candidate, .65,
                                                   practitioner_ids=extract._practitioner_identifiers(reads))
    if not set(suggestion["copyable_fields"]) & {"inn", "snils", "address"}:
        return
    for field in suggestion["fields"].values():
        field["source_page"] = 1
    if locations is not None:
        locations.photo_scope([original[index]], len(variants) + index).bind_suggestion(suggestion)
    card.review_suggestions.append(suggestion)


def _review_event_name(card, primary, readings):
    """Show an explicitly identified hearing debtor in an otherwise empty person form."""
    if (card.review_suggestions or not card.review_suggestions_complete or card.fio
            or any(getattr(card, k).value for k in ("inn", "snils", "address", "last_name", "first_name", "middle_name"))):
        return
    evidence = card.appointment_evidence or {}
    fields = evidence.get("fields", {})
    name = fields.get("debtor_name", {})
    if (evidence.get("source") != "appointment-photo:v1" or not name
            or fields.get("case_number", {}).get("value") != card.case_number.value):
        return
    supplemental = list({" ".join(text.split()): extract._clean(text)
                         for text in readings if "\f" not in text and text.strip()}.values())
    if _conflicting_debtor_label([*primary, *supplemental], name["value"]):
        return
    occurrences = []
    for index, text in enumerate(supplemental):
        if extract._case_candidates(text) - {card.case_number.value}:
            return
        observed = extract_appointment_fields([text])
        field = observed.get("debtor_name")
        if not field or observed.get("case_number", {}).get("value") != card.case_number.value:
            continue
        start, end = field["source_start"], field["source_end"]
        parts = extract.NAME_TRIPLE.fullmatch(text[start:end])
        normalized = morph.review_person_triplet(parts.groups()) if parts else None
        if not normalized or not (same_appointment_name(name["value"], field["value"]) or
                                  name["value"].casefold() == " ".join(normalized.parts).casefold()):
            return
        occurrences.append((index, extract._ApplicationCandidate(
            name=text[start:end], name_location=(start, end), normalized_name=normalized.parts)))
    if len(occurrences) < 2:
        return
    if len({item.normalized_name for _, item in occurrences}) != 1:
        return
    index, candidate = occurrences[0]
    suggestion = extract._person_review_suggestion(
        [*primary, *supplemental], len(primary) + index, candidate, .65, practitioner_ids={})
    for field in suggestion["fields"].values():
        field["source_page"] = 1
    card.review_suggestions.append(suggestion)


_COMPANY_CASE = re.compile(
    r"(?im)^[ \t]*по[ \t]+делу[ \t]+о[ \t]+(?:несостоятельности\s*\(банкротстве\)|банкротстве)[ \t]+"
)


def _corporate_case_caption(card, primary, pair):
    """Choose the company review form even when its quoted name cannot be read."""
    from .appointment_extract import _party_evidence_current
    from .entity_extract import EntityDebtorCard, LEGAL_PREFIX

    if (len(pair) != 2 or not card.case_number.value or card.fio or card.review_suggestions
            or card.applicant_evidence or card.appointment_evidence):
        return card
    case = card.case_number.value
    if any(extract._case_candidates(t) - {case} for t in [*primary, *pair]):
        return card
    matches = []
    for text in pair:
        fields = extract_appointment_fields([text])
        if fields.get("case_number", {}).get("value") != case or "debtor_name" in fields:
            return card
        # The opening case caption precedes the findings and operative order.
        first = text[:4000].split("\f", 1)[0]
        heading = re.search(r"(?im)^[ \t]*(?:установил[ао]?|определил[ао]?|решил[ао]?)\s*:", first)
        first = first[:heading.start()] if heading else first
        lines = list(_COMPANY_CASE.finditer(first))
        if len(lines) != 1 or not _party_evidence_current(first, lines[0].start(), lines[0].end()):
            return card
        form = LEGAL_PREFIX.match(first[lines[0].end():])
        if not form:
            return card
        matches.append((form[0].strip().casefold(), lines[0].start(), lines[0].end() + form.end()))
    if matches[0][0] != matches[1][0]:
        return card
    form_text, start, end = matches[0]
    form_start = end - len(form_text)
    return EntityDebtorCard(
        case_number=card.case_number, court=card.court, doc_type=card.doc_type, doc_date=card.doc_date,
        entity_kind=Field("legal_entity", .65, "photo_caption", "Сверьте наименование организации по акту",
                          len(primary), start, end, pair[0][start:end], 1),
        legal_form=Field(pair[0][form_start:end], .65, "photo_caption", "Сверьте форму по фотографии",
                         len(primary), form_start, end, pair[0][form_start:end], 1),
        review_suggestions_complete=False,
    )


def _left_page_readings(path, budget, max_pixels):
    """Portable same-page recovery for a visual gutter without native OCR proof."""
    image = ocr.oriented_photo_page(path, budget, max_pixels)
    with image:
        cut = spread_cut(image)
        if not cut:
            return []
        with image.crop((0, 0, cut, image.height)) as left:
            left.thumbnail((3000, 3000))
            with closing(ocr.preprocess(left, scale=1 if max(left.size) > 1800 else 2)) as prepared:
                frame = (0, 0, cut / image.width, 1)
                return [ocr.read_photo_crop(prepared, psm, budget, frame, strip=False) for psm in (3, 6)]


def _recover_caption_metadata(card, primary, pair):
    if len(pair) != 2:
        return
    captions = [extract_appointment_fields([text]) for text in pair]
    cases = [item.get("case_number", {}).get("value") for item in captions]
    if not cases[0] or cases[0] != cases[1] or any(
        extract._case_candidates(text) - {cases[0]} for text in [*primary, *pair]
    ) or card.case_number.value not in (None, cases[0]):
        return
    for attr in ("case_number", "doc_date", "court"):
        first = captions[0].get(attr, {})
        value = first.get("value")
        if value and not getattr(card, attr).value and value == captions[1].get(attr, {}).get("value"):
            start, end = first["source_start"], first["source_end"]
            setattr(card, attr, Field(value, .65, "photo_caption", "Сверьте значение по фотографии",
                                      len(primary), start, end, pair[0][start:end], 1))


def _recover_spread_date(card, primary, layout):
    """Recheck a tentative act date on the two reads of its physical first page."""
    from sro_robot.research.review_projection import _spread_caption

    case = card.case_number.value
    if not layout or not case or not card.doc_date.warning:
        return
    left, right = layout[2]
    if any(_spread_caption(text) or extract._case_candidates(text)
           or re.search(r"(?im)^[ \t]*дело[ \t\r\n]+(?:[№NМ]|\d)", text)
           for text in right):
        return
    primary_cases = [extract._case_candidates(text) for text in primary]
    if ({case} not in primary_cases or any(values - {case} for values in primary_cases)
            or any(extract._case_candidates(text) != {case} for text in left)):
        return
    captions = [extract_appointment_fields([text]) for text in left]
    fields = captions[0]
    if any(not (first := fields.get(key)) or first["source_page"] not in (None, 1)
           or first["value"] != captions[1].get(key, {}).get("value")
           for key in ("case_number", "doc_date", "court")):
        return
    source = fields["doc_date"]
    value = source["value"]
    if (fields["case_number"]["value"] != case or value == card.doc_date.value or value[-4:] < case[-4:]
            or (card.court.value and not card.court.warning
                and card.court.value.casefold() != fields["court"]["value"].casefold())):
        return
    printed_dates = [extract._printed_issue_caption(text, case) or extract._decision_full_text_date(text, case)
                     for text in left]
    if any(not date or date[0] != value for date in printed_dates):
        return
    event = (card.appointment_evidence or {}).get("fields", {})
    if (event.get("case_number", {}).get("value", case) != case
            or event.get("doc_date", {}).get("value", value) != value
            or not _event_dates_agree({**event, "doc_date": source})):
        return
    for text in primary:
        evidence = extract._printed_issue_caption(text, case) or extract._decision_full_text_date(text, case)
        if evidence and evidence[0] != value:
            return
    for text in [*left, *primary]:
        caption = extract_appointment_fields([text])
        if (caption.get("case_number", {}).get("value") == case
                and caption.get("doc_date", {}).get("value", value) != value):
            return
        if any(not _event_dates_agree({"hearing_date": {"value": day}, "doc_date": source})
               for day in operative_hearing_dates(text)):
            return
    _, start, end = printed_dates[0]
    card.doc_date = Field(value, .65, "photo_caption", "Сверьте дату судебного акта по первой странице",
                          source_excerpt=left[0][start:end], source_page=1)


def _event_dates_agree(fields: dict) -> bool:
    if "doc_date" not in fields or "hearing_date" not in fields:
        return True
    try:
        act, hearing = (datetime.strptime(fields[key]["value"], "%d.%m.%Y")
                        for key in ("doc_date", "hearing_date"))
    except (KeyError, TypeError, ValueError):
        return False
    return act <= hearing


def _recover_pre_docket_photo_date(card: DebtorCard, event: dict) -> None:
    """Prefer a qualified caption over a tentative date predating the case."""
    fields = event.get("fields") or {}
    docket = fields.get("case_number", {}).get("value")
    evidence = fields.get("doc_date") or {}
    source = evidence.get("source")
    if (event.get("source") != "appointment-photo:v1" or not docket
            or card.case_number.value != docket or not card.doc_date.warning
            or not source or evidence.get("source_page") != 1 or not _event_dates_agree(fields)):
        return
    try:
        docket_year = int(docket.rsplit("/", 1)[1])
        original_year = datetime.strptime(card.doc_date.value or "", "%d.%m.%Y").year
        caption_year = datetime.strptime(evidence.get("value", ""), "%d.%m.%Y").year
    except (ValueError, IndexError, TypeError):
        return
    if original_year < docket_year <= caption_year:
        # Caption reread offsets may refer to a crop rather than the primary
        # OCR text. Keep its literal evidence without binding those offsets.
        card.doc_date = Field(
            evidence["value"], .65, source,
            "Сверьте дату судебного акта по первой странице",
            source_excerpt=evidence.get("source_excerpt"), source_page=1,
        )


def _event_conflicts(fields, readings):
    for text in readings:
        if _HEARING_REVISION.search(text):
            return True
        other = extract_appointment_fields([text])
        for key in ("hearing_date", "practitioner"):
            if key in other and other[key]["value"] != fields.get(key, {}).get("value"):
                return True
    return False


def _left_page_event(reads, right_reads):
    """Use a complete event from one page when the facing page cannot be linked."""
    if len(right_reads) != 2 or any(not text.strip() or _HEARING_REVISION.search(text) or _HEARING.search(text)
                                    for text in right_reads):
        return None
    proposals = [appointment_task_proposal([text]) for text in reads]
    if len(proposals) != 2 or not all(proposals):
        return None
    left, right = (proposal["fields"] for proposal in proposals)
    fields = {key: {**field, "source": "appointment:spread", "source_page": 1,
                    "source_excerpt": reads[0][field["source_start"]:field["source_end"]][:180]}
              for key, field in left.items() if right.get(key, {}).get("value") == field["value"]}
    if _event_conflicts(fields, reads):
        return None
    if {"case_number", "doc_date"} <= fields.keys() and ("hearing_date" in fields or "practitioner" in fields):
        return {"source": "appointment-photo:v1", "fields": fields}
    return None


def _wide_left_event(layout, proof):
    """Check that the enlarged caption independently identifies the same first page."""
    wide = proof.get("wide_rescan", {})
    reads = wide.get("readings", [])
    if not layout or len(reads) != 2 or not all(isinstance(pair, list) and len(pair) == 2 for pair in reads):
        return None
    original_left, original_right = layout[2]
    pending = _left_page_event(reads[0], [*reads[1]])
    if not pending or any(_HEARING.search(t) or _HEARING_REVISION.search(t) for t in original_right):
        return None
    fields = pending["fields"]
    if _event_conflicts(fields, original_left):
        return None
    for field in fields.values():
        field["source"] = "appointment:spread-rescan"
        field["left_inset"] = wide.get("left_inset", 0)
    for text in [*original_left, *reads[0]]:
        evidence = extract_appointment_fields([text])
        if (extract._case_candidates(text) != {fields["case_number"]["value"]}
                or any(not fields.get(key) or evidence.get(key, {}).get("value") != fields[key]["value"]
                       for key in ("case_number", "doc_date", "court"))):
            return None
    if any(extract._case_candidates(text) - {fields["case_number"]["value"]} for text in [*original_right, *reads[1]]):
        return None
    return pending, reads[0]


def _page_event_detail(path, card, variants, proof, layout, budget, max_pixels, *, completed_readings=None):
    """Corroborate an incomplete hearing from different readings of one physical page."""
    from .appointment_extract import has_hearing_appointment
    from sro_robot.research.review_schema import PAGE_RESCAN_PROTOCOL

    if layout:
        pair, right = layout[2]
        if any(_HEARING_REVISION.search(text) or _HEARING.search(text) for text in right):
            return None
        wide = proof.get("wide_rescan", {})
        extra_pages = wide.get("readings", [])
        if extra_pages and any(_HEARING_REVISION.search(text) or _HEARING.search(text) for text in extra_pages[1]):
            return None
        readings = [*pair, *(extra_pages[0] if extra_pages else []),
                    *proof.get("wide_filing_rescan", {}).get("readings", [])]
        inset, cut = wide.get("left_inset", 0), layout[1]
    elif proof.get("protocol") == PAGE_RESCAN_PROTOCOL:
        pair = [crop["text"] for crop in proof["crops"]]
        margin = proof.get("margin_rescan", {})
        readings = [*pair, *variants, *[margin[k] for k in ("color", "grayscale") if margin.get(k)]]
        inset, cut = 0, None
    else:
        return None
    if not any(has_hearing_appointment([text]) for text in readings) or any(
            _HEARING_REVISION.search(t) for t in [*variants, *readings]):
        return None
    scanned = [extract_appointment_fields([text]) for text in readings]
    case = scanned[0].get("case_number", {}).get("value")
    if (not case or scanned[1].get("case_number", {}).get("value") != case or card.case_number.value not in (None, case)
            or any(extract._case_candidates(text) - {case} for text in [*variants, *readings])
            or layout and any(extract._case_candidates(text) - {case} for text in right)):
        return None
    if not any("hearing_date" in fields and fields.get("case_number", {}).get("value") == case
               for fields in scanned):
        return None
    detail = read_event_detail(path, budget, max_pixels, cut, inset,
                               hearing_needed=sum("hearing_date" in fields for fields in scanned) < 2,
                               party_needed=sum("debtor_name" in fields for fields in scanned) < 2)
    for extra in filter(None, (detail.get("reading"), detail.get("caption"))):
        if _HEARING_REVISION.search(extra) or extract._case_candidates(extra) - {case}:
            return None
        readings.append(extra)
        scanned.append(extract_appointment_fields([extra]))
    fields = {}
    for key in APPOINTMENT_SOURCE_FIELDS:
        observations = [(i, reading[key]) for i, reading in enumerate(scanned) if key in reading]
        values = {f["value"] for _, f in observations}
        if key == "doc_date" and (date_field := detail.get(key)) and not values - {date_field["value"]}:
            fields[key] = date_field
        elif len(values) == 1 and len(observations) >= 2:
            index, field = observations[0]
            text = readings[index]
            fields[key] = {**field, "source": "appointment:photo-page", "source_variant": index, "source_page": 1,
                           "source_excerpt": text[field["source_start"]:field["source_end"]][:180]}
    if (_event_conflicts(fields, variants) or not {"case_number", "doc_date", "court", "hearing_date"} <= fields.keys()
            or not _event_dates_agree(fields)):
        return None
    if completed_readings is not None:
        completed_readings.extend(t for t in (detail.get("reading"), detail.get("caption")) if t)
    return {"source": "appointment-photo:v1", "fields": fields}


def recover_office_photo(path, card, variants, budget, max_pixels, captions):
    from sro_robot.research.review_projection import appointment_projection, appointment_spread

    with path.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    packet = {"input_sha256": sha, "variants": variants, "readings": budget.photo_records or [],
              "capture": {"protocol": CAPTION_RESCAN_PROTOCOL},
              "appointment_caption_readings": captions, "appointment_caption_source_sha256": sha}
    proof = capture_appointment_party(path, variants, budget, max_pixels=max_pixels, office=True)
    spread = proof.get("protocol") == SPREAD_RESCAN_PROTOCOL
    if proof:
        packet["appointment_spread" if spread else "appointment_party_rescan"] = {**proof, "source_sha256": sha}
    projection = appointment_projection(packet)
    layout = appointment_spread(packet)
    if spread and projection.get("appointment_block_reason"):
        card.appointment_evidence = _left_page_event(*layout[2]) if layout else None
        if (card.appointment_evidence and
                (card.appointment_evidence["fields"]["case_number"]["value"] != card.case_number.value
                 or _event_conflicts(card.appointment_evidence["fields"], variants))):
            card.appointment_evidence = None
        if card.appointment_evidence is None and (qualified := _wide_left_event(layout, proof)) and not _event_conflicts(qualified[0]["fields"], variants):
            pending, first_page = qualified
            if card.case_number.value != pending["fields"]["case_number"]["value"]:
                # Re-parse the qualified page in full; other identities, fields
                # and word rectangles from the mixed frame cannot follow it.
                first_card = extract.parse_variants_for_review(first_page)
                if first_card.case_number.value != pending["fields"]["case_number"]["value"]:
                    return card
                card, variants = first_card, first_page
                if budget.photo_locations is not None:
                    budget.photo_locations.photo_scope(variants).bind_card(card)
            card.appointment_evidence = pending
    fields = projection["fields"]
    if card.appointment_evidence and _event_conflicts(card.appointment_evidence["fields"], variants):
        card.appointment_evidence = None
    if (not projection.get("appointment_block_reason") and projection["appointment_event"] in {"hearing", "practitioner"}
            and {"case_number", "doc_date"} <= fields.keys()
            and ("hearing_date" in fields or "practitioner" in fields) and not _event_conflicts(fields, variants)):
        case = fields["case_number"]
        # The calibrated spread-docket proof rectifies the same docket on both
        # physical pages. Other conflicting case readings stay unresolved.
        if (not card.case_number.value or case["value"] == card.case_number.value
                or case["source"] == "appointment:spread-docket"):
            if case["source"] == "appointment:spread-docket" and case["value"] != card.case_number.value:
                scoped = proof["docket_rescan"]["left_readings"]
                card = extract.parse_variants_for_review(scoped)
                variants = scoped
                if budget.photo_locations is not None:
                    budget.photo_locations.photo_scope(variants).bind_card(card)
            if case["value"] != card.case_number.value:
                card.case_number = Field(case["value"], .65, case["source"],
                                         "Сверьте номер дела по фотографии")
            card.appointment_evidence = {"source": "appointment-photo:v1", "fields": {
                key: field for key, field in fields.items() if key in APPOINTMENT_SOURCE_FIELDS
                and field["source"] not in {"appointment:caption-inferred", "appointment:repeated-filer"}
            }}
            actor = fields.get("debtor_name", {})
            if actor.get("source") in {"appointment:caption-inferred", "appointment:repeated-filer"}:
                card.appointment_evidence["filing_actor_for_review"] = actor

    event_readings = []
    if not card.appointment_evidence and proof:
        try:
            event = _page_event_detail(path, card, variants, proof, layout, budget, max_pixels,
                                       completed_readings=event_readings)
        except (OSError, ValueError, subprocess.SubprocessError, ocr.OcrProcessingTimeout, ocr.pytesseract.TesseractError):
            event = None
        if event:
            card.appointment_evidence = event
            for key in ("case_number", "doc_date", "court"):
                if not getattr(card, key).value:
                    evidence = event["fields"][key]
                    setattr(card, key, Field(evidence["value"], .65, evidence["source"], "Сверьте значение по фотографии",
                                            evidence["source_variant"], evidence["source_start"], evidence["source_end"],
                                            evidence.get("source_excerpt"), 1))
    if card.appointment_evidence and card.appointment_evidence.get("source") == "appointment-photo:v1":
        card.appointment_evidence["source_sha256"] = sha
        card.appointment_evidence["protocol"] = proof.get("protocol", CAPTION_RESCAN_PROTOCOL)
        if layout:
            card.appointment_evidence["first_page_crop"] = [0, layout[1]]
        _recover_pre_docket_photo_date(card, card.appointment_evidence)
    if not isinstance(card, DebtorCard):
        return card
    _recover_spread_date(card, variants, layout)
    pair = []
    if layout:
        pair = layout[2][0]
    elif not spread:
        pair = [crop["text"] for crop in proof.get("crops", [])]
    if pair:
        card = _corporate_case_caption(card, variants, pair)
        if not isinstance(card, DebtorCard):
            return card
        _recover_caption_metadata(card, variants, pair)
    readings = list(pair)
    margin = proof.get("margin_rescan", {})
    if margin.get("color") and margin.get("grayscale"):
        readings.extend([margin["color"], margin["grayscale"]])
    if layout:
        wide = proof.get("wide_rescan", {}).get("readings", [])
        if wide:
            readings.extend(wide[0])
        readings.extend(proof.get("wide_filing_rescan", {}).get("readings", []))
    else:
        readings.extend(proof.get("filing_caption", {}).get("readings", []))
        if pair and not spread:
            readings.extend(captions)
    if not pair or spread:
        portable = _left_page_readings(path, budget, max_pixels)
        if portable:
            _recover_caption_metadata(card, variants, portable)
            readings.extend(portable)
        elif not pair and not spread:
            readings.extend(variants)
    _review_person(card, variants, readings, budget.photo_locations)
    if (layout and not card.fio and not card.review_suggestions and card.review_suggestions_complete
            and all(re.search(r"\bИНН\b", t, re.I) and re.search(r"\bСНИЛС\b", t, re.I)
                    and re.search(r"\bзаявлен", t, re.I) for t in pair)):
        # Labels on the first page justify a bounded reread; they do not prove
        # ownership. Both engines must independently produce the named biography.
        try:
            headers = read_spread_biography(path, budget, max_pixels, layout[1],
                                            proof.get("wide_rescan", {}).get("left_inset", 0))
        except (OSError, ValueError, subprocess.SubprocessError, ocr.OcrProcessingTimeout, ocr.pytesseract.TesseractError):
            headers = []
        if len(headers) == 2 and all(next(biographies(extract._clean(t)), None) for t in headers):
            _review_person(card, variants, [*readings, *headers], budget.photo_locations)
    name_readings = readings if spread or readings == variants else [*variants, *readings]
    _review_event_name(card, variants, [*name_readings, *event_readings])
    return card
