"""Locate existing review values on the displayed page. Never change evidence or approval."""
from __future__ import annotations

import re

from sro_robot.core import extract

_NAMES = ("last_name", "first_name", "middle_name")
_IDS = {"inn": "инн", "snils": "снилс", "ogrn": "огрн", "ogrnip": "огрнип", "kpp": "кпп"}
_ENTITIES = ("legal_name", "short_name", "debtor_name")
_PREFIX = r"[\s:–—-]*(?:(?:граждан\w*|индивидуальн\w*\s+предпринимател\w*|ип)\s+)?$"
_TARGET = re.compile(r"\b(?:должник(?:а|у|ом|е)?|о банкротстве|(?P<context>о признании|признать|в отношении))" + _PREFIX)
_FOREIGN_ROLE = re.compile(
    r"\b(?:представител\w*|управляющ\w*|адвокат\w*|руководител\w*|директор\w*|"
    r"судь\w*|кредитор\w*|заявител\w*|взыскател\w*|истец\w*)\b"
)
_FOREIGN = re.compile(_FOREIGN_ROLE.pattern + _PREFIX)
_SELF = re.compile(r"\bо\s+признании\s+(?:себя|его|ее)\s+(?:несостоятельн\w*|банкротом)")
_PETITIONER = re.compile(r"\bпо заявлению граждан(?:ина|ки) $")
_PETITION = re.compile(r"\s*о\s+признании\s+несостоятельн\w*\s*\(банкротом\)")
_BANKRUPT = re.compile(r"\b(?:несостоятельн\w*|банкротом)\b")
_OTHER = re.compile(
    r"\b(?:судья|директор\w*|руководител\w*|адвокат\w*|по\s+заявлению|"
    r"о\s+признании(?!\s+(?:себя|его|ее)\b))\b"
)
_ADDRESS_WORDS = {
    "город": "г", "улица": "ул", "квартира": "кв", "дом": "д", "область": "обл",
    "корпус": "корп", "строение": "стр", "поселок": "пос", "переулок": "пер",
}
_ADDRESS_KIND = re.compile(
    r"\b(?:(?P<registration>адрес\s+регистрации|место\s+регистрации)|"
    r"(?P<actual>адрес\s+проживания|фактический\s+адрес)|"
    r"(?P<postal>почтовый\s+адрес|адрес\s+для\s+корреспонденции))[\s:—-]*$"
)
Span = tuple[int, int]


def _fold(text: str) -> str:
    return text.lower().replace("ё", "е").replace("‑", "-").replace("–", "-")


def _literal(value: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, value.split())) + r"(?!\w)")


def _address(block: str, expected: str, kind: str) -> dict[str, Span]:
    def tokens(text):
        for part in re.finditer(r"\w+|[/\-]", text):
            yield _ADDRESS_WORDS.get(part[0], part[0]), part.span()

    wanted = [token for token, _ in tokens(expected)]
    if not wanted:
        return {}
    parts = list(tokens(block))
    words = [token for token, _ in parts]
    for i, word in enumerate(words):
        if word == wanted[0] and words[i:i + len(wanted)] == wanted:
            end = parts[i + len(wanted) - 1][1][1]
            if re.match(r"\s*[/\-]\s*\d", block[end:]):
                continue
            start = parts[i][1][0]
            label = _ADDRESS_KIND.search(block, 0, start)
            if label and kind and kind != label.lastgroup:
                continue
            spans = {"address": (start, end)}
            if label and kind:
                spans["address_kind"] = label.span(kind)
            return spans
    return {}


def _identifier(block: str, label: str, value: str) -> tuple[Span | None, bool]:
    """A different labelled number vetoes attribution to a namesake."""
    found = None
    for match in re.finditer(rf"\b{label}\b[\s:№-]*(\d(?:[\s-]*\d){{8,14}})(?!\d)", block):
        if re.sub(r"\D", "", match[1]) != value:
            return None, True
        found = found or match.span(1)
    return found, False


def _name_pattern(values, recognized):
    # The model can return nominative values and quote the printed oblique
    # forms. Only accept those variants as part of the complete printed name.
    parts = []
    for key in _NAMES:
        value = values.get(key)
        if not value:
            break
        forms = {value}
        excerpt = recognized[key].get("source_excerpt")
        if isinstance(excerpt, str):
            for word in re.findall(r"[а-я-]+", _fold(excerpt[:1500])):
                if len(value) >= 4 and (
                    word in {value + ending for ending in ("а", "у", "ом", "е", "ем")}
                    or (value[-1] in "аяйь" and word[:-1] == value[:-1] and word[-1] in "ыиеуюя")
                    or (value.endswith(("ая", "ий", "ый")) and word in {
                        value[:-2] + ending for ending in ("ой", "ей", "ого", "его", "ому", "ему", "ую")
                    })
                    or (value.endswith("а") and word == value[:-1] + "ой")
                ):
                    forms.add(word)
        parts.append("(" + "|".join(map(re.escape, sorted(forms))) + ")")
    if len(parts) < 2:
        return None
    return re.compile(r"(?<![\w-])" + parts[0] + r"(?:\s*\([^()]{1,80}\)\s*|\s+)"
                      + r"\s+".join(parts[1:]) + r"(?![\w-])")


def _debtor_spans(original, values, recognized):
    text = _fold(original)
    pattern = _name_pattern(values, recognized)
    identities = []
    if pattern:
        identities = [(m.start(), m.end(), {key: m.span(i) for i, key in enumerate(_NAMES, 1)
                                            if i <= pattern.groups}) for m in pattern.finditer(text)]
    else:
        for key in _ENTITIES:
            if key in values:
                identities.extend((m.start(), m.end(), {key: m.span()})
                                  for m in _literal(values[key]).finditer(text))
        identities.sort(key=lambda hit: hit[:2])
    result = {}
    for start, end, spans in identities:
        before = re.sub(r"\s+", " ", text[max(0, start - 150):start])
        if _FOREIGN.search(before):
            continue
        target = _TARGET.search(before)
        if target and target[0].startswith("должника"):
            # A possessive reference can describe the creditor or representative
            # of the debtor, even with intervening words and a wrapped name.
            clause = re.split(r"[.;,]", before[:target.start()])[-1]
            if _FOREIGN_ROLE.search(clause):
                continue
        limit = extract._personal_section_end(original, end, min(end + 900, len(text)), after_name=True)
        if boundary := _OTHER.search(text, end, limit):
            limit = boundary.start()
        for person in extract._OVERLAPPING_NAME_TRIPLE.finditer(original, end, limit):
            if extract._PATRONYMIC_SHAPE.fullmatch(person[3]):
                limit = person.start()
                break
        block = text[end:limit]
        for key, label in _IDS.items():
            if key not in values:
                continue
            span, conflict = _identifier(block, label, values[key])
            if conflict:
                break
            if span:
                spans[key] = (end + span[0], end + span[1])
        else:
            supported = any(k in spans for k in ("inn", "snils", "ogrn", "ogrnip"))
            if not (target or supported or _SELF.search(block)):
                continue
            # Some captions omit "себя". Require the applicant's matching
            # identifier inside the parenthesis immediately before the petition.
            own_petition = (supported and pattern and _PETITIONER.search(before)
                            and re.fullmatch(r"\s*\([^()]*\)\s*", block)
                            and _PETITION.match(text, limit))
            if not target and not _SELF.search(block) and not own_petition and re.search(
                r"\b(?:заявлени\w*|кредитор\w*|заявител\w*)[^.;]{0,80}$", before
            ):
                continue
            if target and target["context"]:
                if not supported and not _BANKRUPT.search(block):
                    continue
            if "address" in values and "address" not in result:
                for key, (a, b) in _address(block, values["address"], values.get("address_kind", "")).items():
                    spans[key] = (end + a, end + b)
            if not pattern:
                if values.get("entity_kind") == "sole_proprietor":
                    if label := re.search(r"\b(индивидуальн\w*\s+предпринимател\w*|ип)\s*$", text[max(0, start - 80):start]):
                        spans["entity_kind"] = (max(0, start - 80) + label.start(1), start)
                for key in (*_ENTITIES, "legal_form"):
                    if key in values and (part := _literal(values[key]).search(text, start, end)):
                        spans[key] = part.span()
            for key, span in spans.items():
                result.setdefault(key, span)
    return result


def _caption_spans(text, values):
    header = re.split(r"\b(?:рассмотрев|в\s+составе|судья|установил\w*|по\s+заявлению|должник\w*)\b",
                      text[:1800], maxsplit=1, flags=re.I)[0]
    cases = extract._case_candidate_locations(header)
    if cases and cases[0][0].lower() != values.get("case_number", cases[0][0].lower()):
        return {}
    spans = {}
    if cases and "case_number" in values:
        spans["case_number"] = cases[0][1:]
    if "court" in values and (match := _literal(values["court"]).search(_fold(header))):
        spans["court"] = match.span()
    for key, locate in (("doc_type", extract._locate_doc_type), ("doc_date", extract._locate_doc_date)):
        if key in values and (span := locate(header, values[key])):
            spans[key] = span
    return spans


def page_highlights(lines: list[list[dict]], recognized: dict, page: int) -> dict:
    """Map one occurrence per field to the same words used for selection."""
    values = {key: _fold(item["value"].strip()) for key, item in recognized.items()
              if isinstance(item, dict) and isinstance(item.get("value"), str)
              and 0 < len(item["value"]) <= 1500 and item["value"].strip()}
    if not lines or not values:
        return {}
    text = "\n".join(" ".join(w["text"] for w in line) for line in lines)
    if len(text) > 100_000 or len(text.lower()) != len(text):
        return {}
    spans = _debtor_spans(text, values, recognized)
    if page == 1:
        spans.update(_caption_spans(text, values))
    words = []
    offset = 0
    for line in lines:
        for word in line:
            end = offset + len(word["text"])
            words.append((offset, end, word))
            offset = end + 1
    marks = {}
    for key, (a, b) in spans.items():
        if key == "snils":  # Internal identity check only.
            continue
        boxes = [dict(page=page, x=w["x"], y=w["y"], width=w["width"], height=w["height"])
                 for start, end, w in words if start < b and end > a]
        if boxes:
            marks[key] = {"value": recognized[key]["value"], "boxes": boxes}
    return marks
