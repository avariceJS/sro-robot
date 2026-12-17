"""Review-only personal attributes within an already bounded person context.

The caller establishes whose context ``[start, end)`` is and where that context
ends. These suggestions never establish debtor identity or authorize a card.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from . import validators
from .models import Field
from .address import COMBINED_ADDRESS_LABEL, UNIT_NUMBER_PATTERN, closes_personal_data_parenthesis


Span = tuple[int, int]


@dataclass(frozen=True)
class PersonAttributes:
    inn: str | None = None
    snils: str | None = None
    address: str | None = None
    address_kind: str | None = None
    address_partial: bool = False
    birth_date: str | None = None
    birth_place: str | None = None
    inn_location: Span | None = None
    snils_location: Span | None = None
    address_location: Span | None = None
    birth_date_location: Span | None = None
    birth_place_location: Span | None = None
    ambiguous_fields: tuple[str, ...] = ()


# A standalone number must be exactly twelve digits. The checksum protects
# against case numbers, ordinary dates and unrelated numerical identifiers.
_INN = re.compile(r"(?<![\d/:-])(?<!\d\.)\d{12}(?!\d|[/:.-]\d)")
_SNILS_SEPARATOR = r"(?:[ \t]*-[ \t]*(?:\r?\n[ \t]*)?|[ \t]+)"
_SNILS = re.compile(rf"(?<!\d)\d{{3}}{_SNILS_SEPARATOR}\d{{3}}{_SNILS_SEPARATOR}\d{{3}}{_SNILS_SEPARATOR}\d{{2}}(?!\d)")
_LABELED_SNILS = re.compile(r"\bСНИЛС\s*[:-]?\s*№?\s*(\d{11})(?!\d)", re.I)

REGISTRATION_LABEL = (r"(?:(?:адрес(?:а)?|место)\s+регистрации|"
                      r"место\s+жительств[ао]\s+по\s+регистрации|"
                      r"зарегистрирован(?:а)?\s+по\s+адресу)")
_LABEL = re.compile(
    rf"(?P<combined>{COMBINED_ADDRESS_LABEL})[ \t\r\n]*"
    rf"|\b(?P<registration>{REGISTRATION_LABEL})\s*[:—-]?\s*"
    r"|\b(?P<actual>место\s+(?:жительства|проживания)|адрес(?:\s+проживания)?|"
    r"прожива\w*\s*(?:по\s+адресу)?|фактическ\w*\s+адрес)\s*[:—-]\s*",
    re.I,
)

# Only a label directly adjoining the selected person's complete address is relevant.
_ADDRESS_PREFIX = re.compile(
    rf"\b(?:(?P<registration>{REGISTRATION_LABEL}|адрес регистрации \(проживания\)|"
    r"зарегистрирован\w* по адресу|по месту регистрации|адрес прописки|прописан\w* по адресу|"
    r"(?:адрес )?регистраци\w* по месту жительства|адрес регистрации и проживания)|"
    r"(?P<postal>почтовый адрес|адрес для (?:направления )?(?:почтовой )?корреспонденции)|"
    r"(?P<actual>(?:мест[оауе]|адрес(?:у|а)?) (?:фактического )?(?:жительства|проживания)|"
    r"фактический адрес|прожива\w*(?: по адресу)?)|(?P<generic>адрес))\s*[:–—-]?\s*$",
    re.I,
)
DEFAULT_KIND_WARNING = "Тип адреса не уточнён. По умолчанию выбран адрес регистрации."


def _address_prefix(excerpt: str | None, value: str) -> str | None:
    prefix, found, tail = " ".join((excerpt or "").split()).casefold().partition(value)
    if not found or value in tail or re.match(r"[\w/⁄∕‐‑–—−-]|[.]\d", tail):
        return None
    return prefix


def person_address_kind(address: Field, kind: Field) -> Field:
    """Classify only the supplied debtor address, never another address on the page."""
    value = " ".join((address.value or "").split()).casefold()
    if not value:
        return kind
    prefix = _address_prefix(address.source_excerpt, value)
    label = _ADDRESS_PREFIX.search(prefix or "")
    kind_prefix = _address_prefix(kind.source_excerpt, value)
    if not label and kind.source == "deepseek-flash":
        label = _ADDRESS_PREFIX.search(kind_prefix or "")
    if label and label.lastgroup != "generic":
        if kind.value == label.lastgroup:
            return kind
        return Field(label.lastgroup, 0.8, source="address_label",
                     source_excerpt=label[0].strip(), source_page=address.source_page)
    if not label and kind.source == "address_label":
        return kind
    if not label and kind.value == "registration":
        return kind
    if not label and kind_prefix is not None and kind.source == "deepseek-flash":
        # The model can also recognize less common residence wording, but
        # only in evidence adjoining the complete selected address.
        if kind.value == "actual" and re.search(r"(?:жительств|прожива|фактическ)[^,;:.]{0,32}[:—-]?\s*$", kind_prefix):
            return kind
        if kind.value == "postal" and re.search(r"(?:почтов|корреспонденц)[^,;:.]{0,32}[:—-]?\s*$", kind_prefix):
            return kind
    return Field("registration", 0.55, source="address_default", warning=DEFAULT_KIND_WARNING)


_CITY = re.compile(r"\b(?:г\.|город|пос\.|поселок|посёлок|с\.|село|дер\.|деревня)\s*[А-ЯЁа-яё][^,;\n()]{1,55}", re.I)
_STREET = re.compile(r"\b(?:ул\.|улица|проспект|пр\.|пер\.|переулок|ш\.|шоссе|наб\.|набережная)\s*[А-ЯЁа-яё0-9][^,;\n()]{1,65}", re.I)
_HOUSE = re.compile(r"\b(?:д\.|дом|домовладение)\s*№?\s*\d+[а-яёa-z]?(?:[/\-]\d+[а-яёa-z]?)?\b", re.I)
# Some source acts end a registered address with a literal compound number.
# It identifies the address as printed without resolving house versus unit.
_COMPACT_STREET_NUMBER = re.compile(
    r"(?i:\b(?:ул\.|улица|проспект|пр\.|пер\.|переулок|ш\.|шоссе|наб\.|набережная))"
    r"[ \t]+[А-ЯЁа-яё][А-ЯЁа-яё-]*(?:[ \t]+[А-ЯЁа-яё][А-ЯЁа-яё-]*){0,6}"
    r"[ \t\r\n]+(?P<number>\d{1,4}[а-яёА-ЯЁ]?[-–]\d{1,4}[а-яёА-ЯЁ]?)"
    r"(?=[ \t\r\n,.]*\Z)"
)
_UNIT_MARKER = r"(?:кв\.(?:[ \t]*:)?|квартира(?:[ \t]*:)?|корп\.|корпус|стр\.|строение|пом\.|помещение)"
_UNIT_LABEL = re.compile(rf"\s*,?\s*{_UNIT_MARKER}", re.I)
_UNIT = re.compile(rf"\s*,?\s*(?P<label>{_UNIT_MARKER})\s*№?\s*(?P<number>{UNIT_NUMBER_PATTERN})", re.I)
_ADMIN_NAME = r"[А-ЯЁ][А-ЯЁа-яё]+(?:[-–—][А-ЯЁа-яё]+)*"
_ADMINISTRATIVE = re.compile(
    rf"(?:{_ADMIN_NAME}\s+(?:(?i:автономная|автономный|федеральный)\s+)?"
    rf"(?i:область|обл\.?|край|район|р-н|округ)|"
    rf"{_ADMIN_NAME}(?:\s+{_ADMIN_NAME}){{0,2}}\s+(?i:республика)|"
    rf"(?i:республика|респ\.?)\s+{_ADMIN_NAME}(?:\s+{_ADMIN_NAME}){{0,2}})",
)
_WRAPPED_POSTAL_WORD = re.compile(r"(?<![\w-])([а-яё]+)-[ \t]*\r?\n[ \t]*([а-яё]+)(?![\w-])", re.I)
_ADMINISTRATIVE_TERMS = {"республика", "область", "край", "район", "округ"}
_ADMINISTRATIVE_PREFIX = _ADMINISTRATIVE_TERMS | {"респ", "респ."}
_ADDRESS_STOP = re.compile(
    r"\b(?:ИНН|СНИЛС|дата\s+рождения|место\s+рождения|должник\w*|заявител\w*)\b|[;)]|"
    r"\b(?:телефон|тел\.)[ \t]*[:—-][ \t]*(?:\+[ \t]*)?\d", re.I,
)
_BIRTH_DATE = re.compile(r"\bдата\s+рождения\s*[:—-]?\s*(\d{2}[./-]\d{2}[./-]\d{4})", re.I)
_BIRTH_PLACE = re.compile(r"\bместо\s+рождения\s*[:—-]?\s*([^,;\n()]{2,100})", re.I)
_PERSONAL_LABEL = re.compile(r"\b(?:(?P<birth_place>место\s+рождения)|дата\s+рождения|ИНН|СНИЛС)\b", re.I)
_PHONE_LINE = re.compile(r"[ \t]*\r?\n[ \t]*(?:телефон|тел\.)[ \t]*[:—-]?[ \t]*(?:\+[ \t]*)?\d", re.I)


def _choose(candidates: list[tuple[str, Span]]) -> tuple[str | None, Span | None, bool]:
    """Withhold distinct values; repeated identical values keep the first span."""
    unique: dict[str, Span] = {}
    for value, span in candidates:
        unique.setdefault(value, span)
    if len(unique) != 1:
        return None, None, len(unique) > 1
    value, span = next(iter(unique.items()))
    return value, span, False


def join_wrapped_administrative_words(text: str) -> str:
    """Unwrap typed administrative terms while leaving the source offsets alone."""
    parts = text.split(",")
    for index, part in enumerate(parts):
        if not (match := _WRAPPED_POSTAL_WORD.search(part)):
            continue
        word = match[1] + match[2]
        before, after = part[:match.start()], part[match.end():]
        lead = re.sub(r"^\d{6}\b\s*", "", before.strip())
        words = lead.casefold().split()
        is_suffix = not after.strip() and words and words[0] not in _ADMINISTRATIVE_PREFIX
        is_prefix = not lead and word.casefold() == "республика"
        component = before + word + after
        if (word.casefold() in _ADMINISTRATIVE_TERMS and (is_suffix or is_prefix)
                and _ADMINISTRATIVE.fullmatch(re.sub(r"^\d{6}\b\s*", "", " ".join(component.split())))):
            parts[index] = component
    return ",".join(parts)


def _administrative_start(raw: str, city_start: int) -> int:
    """Keep only contiguous typed administrative parts of a labeled address.

    Never consume biography/prose or an earlier field merely because it occurs
    before a city. The caller already established the address/person boundary.
    """
    start = city_start
    for part in reversed(list(re.finditer(r"[^,]+", raw[:city_start]))):
        value = " ".join(join_wrapped_administrative_words(part[0]).split())
        if not value:
            continue
        without_postcode = re.sub(r"^\d{6}\b\s*", "", value)
        valid = (
            not without_postcode
            or (start < city_start and re.fullmatch(r"[А-ЯЁ]{2,5}", without_postcode) is not None)
            or re.fullmatch(r"(?:россия|рф|российская федерация)(?:[ \t]+\d{6})?", without_postcode, re.I) is not None
            or _ADMINISTRATIVE.fullmatch(without_postcode) is not None
        )
        if not valid:
            break
        start = part.start()
    return start


def _address_candidates(section: str, offset: int) -> list[tuple[str, str | None, bool, Span]]:
    candidates: list[tuple[str, str | None, bool, Span]] = []
    labels = list(_LABEL.finditer(section))
    typed = sorted(
        [(m.start(), bool(m.group("birth_place"))) for m in _PERSONAL_LABEL.finditer(section)]
        + [(m.start(), False) for m in labels]
    )
    birthplace_spans = []
    for index, (beginning, is_birthplace) in enumerate(typed):
        if not is_birthplace:
            continue
        ending = typed[index + 1][0] if index + 1 < len(typed) else len(section)
        separator = re.search(r";", section[beginning:ending])
        if separator:
            ending = beginning + separator.start()
        birthplace_spans.append((beginning, ending))
    anchors: list[tuple[int, str | None, int | None]] = [
        (m.end(), None if m["combined"] else "registration" if m["registration"] else "actual", m.start())
        for m in labels
    ]
    # A strong address syntax also works when the address label is absent.
    ranges = []
    beginning = 0
    for left, right in birthplace_spans:
        ranges.append((beginning, left))
        beginning = right
    ranges.append((beginning, len(section)))
    for pattern in (_CITY, _STREET):
        anchors.extend(
            (m.start(), None, None) for left, right in ranges
            for m in pattern.finditer(section, left, right)
        )
    seen_spans: set[Span] = set()
    for anchor, kind, label_start in sorted(anchors, key=lambda item: item[0]):
        limit = min(len(section), anchor + 250)
        next_label = next((m.start() for m in labels if m.start() > anchor), None)
        if next_label is not None:
            limit = min(limit, next_label)
        stop = _ADDRESS_STOP.search(section, anchor, limit)
        if stop:
            limit = stop.start()
        if limit <= anchor:
            continue
        raw = section[anchor:limit]
        city = _CITY.search(raw)
        street = _STREET.search(raw)
        house = _HOUSE.search(raw)
        if street and house and street.start() < house.start() and house.start() - street.end() < 40:
            if city and city.start() < street.start() and street.start() - city.end() < 75:
                local_start = city.start()
            else:
                local_start = street.start()
            if label_start is not None:
                local_start = _administrative_start(raw, local_start)
            local_end = house.end()
            while unit := _UNIT.match(raw, local_end):
                gap = raw[unit.end("label"):unit.start("number")]
                if "\n" in gap:
                    suffix = section[anchor + unit.end():]
                    next_field = re.match(
                        r"[ \t]*,?[ \t]*(?:\r?\n[ \t]*)?(?:ИНН|СНИЛС|дата\s+рождения|"
                        r"место\s+рождения|должник\w*|заявител\w*)\b", suffix, re.I,
                    )
                    if (suffix.strip() and next_field is None
                            and not (unit["label"].casefold().startswith("кв") and _PHONE_LINE.match(suffix))
                            and not closes_personal_data_parenthesis(section, anchor + unit.end())):
                        # Only a terminated value/next personal field proves
                        # this wrapped number is a unit, rather than prose.
                        break
                local_end = unit.end()
            partial = city is None or _UNIT_LABEL.match(raw, local_end) is not None
        elif kind == "registration" and city and not house and (compact := _COMPACT_STREET_NUMBER.search(raw)):
            prefix = section[:label_start].rstrip()
            if prefix and prefix[-1] not in ",;(":
                continue
            if not 0 <= compact.start() - city.end() <= 75:
                continue
            between = raw[city.end():compact.start()]
            if any(not _ADMINISTRATIVE.fullmatch(part.strip()) for part in between.split(",") if part.strip()):
                continue
            local_start = _administrative_start(raw, city.start())
            local_end, partial = compact.end("number"), False
        elif label_start is not None and city and not street and not house:
            local_start, local_end, partial = city.start(), city.end(), True
        else:
            continue
        beginning = anchor + local_start
        ending = anchor + local_end
        while beginning < ending and section[beginning].isspace():
            beginning += 1
        while ending > beginning and section[ending - 1].isspace():
            ending -= 1
        span = (offset + beginning, offset + ending)
        if span in seen_spans:
            continue
        seen_spans.add(span)
        address = section[beginning:ending]
        if label_start is not None:
            address = join_wrapped_administrative_words(address)
        value = re.sub(r"\s+", " ", address).strip(" ,.;:")
        if value:
            candidates.append((value, kind, partial, span))
    return candidates


def detect_person_attributes(text: str, start: int, end: int) -> PersonAttributes:
    """Suggest fields from a caller-established same-person ``[start, end)``.

    All locations are absolute source offsets. Conflicting values are withheld
    independently per field. Unlabeled addresses never imply registration.
    """
    if not 0 <= start <= end <= len(text):
        raise ValueError("invalid person context span")
    section = text[start:end]
    inns = [
        (m.group(), (start + m.start(), start + m.end()))
        for m in _INN.finditer(section)
        if validators.valid_inn(m.group())
        and not re.search(r"\bкадастров\w*\b", re.split(r"[,;\n]", section[max(0, m.start() - 50):m.start()])[-1], re.I)
    ]
    inn, inn_location, inn_ambiguous = _choose(inns)
    snils_candidates: list[tuple[str, Span]] = []
    for pattern, group in ((_SNILS, 0), (_LABELED_SNILS, 1)):
        for match in pattern.finditer(section):
            raw = match.group(group)
            if validators.valid_snils(raw):
                snils_candidates.append((validators.format_snils(raw), (start + match.start(group), start + match.end(group))))
    snils, snils_location, snils_ambiguous = _choose(snils_candidates)

    addresses = _address_candidates(section, start)
    # Street-only anchors inside a longer city/street/house candidate are the
    # same address, not contradictory addresses.
    addresses = [
        item for item in addresses
        if not any(
            other[3] != item[3]
            and other[3][0] <= item[3][0]
            and item[3][1] <= other[3][1]
            for other in addresses
        )
    ]
    distinct_addresses: dict[str, tuple[str | None, bool, Span]] = {}
    for value, kind, partial, span in addresses:
        previous = distinct_addresses.get(value)
        if previous is None or (previous[0] is None and kind is not None):
            distinct_addresses[value] = (kind, partial, span)
    address_ambiguous = len(distinct_addresses) > 1
    address = address_kind = address_location = None
    address_partial = False
    if len(distinct_addresses) == 1:
        address, (address_kind, address_partial, address_location) = next(iter(distinct_addresses.items()))

    dates: list[tuple[str, Span]] = []
    for match in _BIRTH_DATE.finditer(section):
        raw = match.group(1)
        day, month, year = (int(part) for part in re.split(r"[./-]", raw))
        try:
            date(year, month, day)
        except ValueError:
            continue
        dates.append((raw, (start + match.start(1), start + match.end(1))))
    birth_date, birth_date_location, date_ambiguous = _choose(dates)
    places = [
        (match.group(1).strip(), (start + match.start(1), start + match.end(1) - len(match.group(1)) + len(match.group(1).rstrip())))
        for match in _BIRTH_PLACE.finditer(section)
    ]
    birth_place, birth_place_location, place_ambiguous = _choose(places)
    ambiguous_fields = tuple(
        name for name, ambiguous in (
            ("inn", inn_ambiguous), ("snils", snils_ambiguous),
            ("address", address_ambiguous), ("birth_date", date_ambiguous),
            ("birth_place", place_ambiguous),
        ) if ambiguous
    )
    return PersonAttributes(
        inn=inn, snils=snils, address=address, address_kind=address_kind,
        address_partial=address_partial, birth_date=birth_date, birth_place=birth_place,
        inn_location=inn_location, snils_location=snils_location,
        address_location=address_location, birth_date_location=birth_date_location,
        birth_place_location=birth_place_location, ambiguous_fields=ambiguous_fields,
    )
