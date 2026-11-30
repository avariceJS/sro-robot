"""Приведение ФИО из родительного падежа в именительный.

В определении должник упомянут как «заявление Бурцева Егора Анатольевича»,
а в карточку СРО нужно «Бурцев Егор Анатольевич».
"""

from __future__ import annotations

import functools
from typing import NamedTuple, Optional

import pymorphy3

NAME_GRAMMEMES = ("Surn", "Name", "Patr")
_ORTHOGRAPHIC_HYPHENS = str.maketrans("‐‑", "--")

# Отчества склоняются по жёстким правилам, морфология тут не нужна.
PATRONYMIC_ENDINGS = {
    "овича": "ович",
    "евича": "евич",
    "ьевича": "ьевич",
    "ича": "ич",
    "овны": "овна",
    "евны": "евна",
    "ьевны": "ьевна",
    "ичны": "ична",
    "ovna": "ovna",
}


@functools.lru_cache(maxsize=1)
def _analyzer() -> pymorphy3.MorphAnalyzer:
    return pymorphy3.MorphAnalyzer()


def _titlecase(word: str) -> str:
    word = word.translate(_ORTHOGRAPHIC_HYPHENS)
    return "-".join(part[:1].upper() + part[1:].lower() for part in word.split("-"))


def normalize_word(word: str, grammeme: Optional[str] = None) -> str:
    """Ставит одно слово в именительный падеж единственного числа."""
    if not word:
        return word
    word = word.translate(_ORTHOGRAPHIC_HYPHENS)

    morph = _analyzer()
    parses = morph.parse(word)

    preferred = [p for p in parses if grammeme and grammeme in p.tag]
    if not preferred:
        preferred = [p for p in parses if any(g in p.tag for g in NAME_GRAMMEMES)]
    if not preferred:
        preferred = parses

    for parse in preferred:
        if "nomn" in parse.tag and "sing" in parse.tag:
            return _titlecase(parse.word)
        inflected = parse.inflect({"nomn", "sing"})
        if inflected:
            return _titlecase(inflected.word)

    return _titlecase(word)


def normalize_patronymic(word: str) -> str:
    low = word.lower()
    for genitive, nominative in PATRONYMIC_ENDINGS.items():
        if low.endswith(genitive):
            return _titlecase(low[: -len(genitive)] + nominative)
    return normalize_word(word, "Patr")


def normalize_fio(raw: str) -> tuple[str, str, str]:
    """«Бурцева Егора Анатольевича» -> («Бурцев», «Егор», «Анатольевич»)."""
    parts = [p for p in raw.replace("\u00a0", " ").split() if p]
    if not parts:
        return "", "", ""
    if len(parts) == 3 and (agreed := person_triplet(tuple(parts))):
        return agreed

    last = normalize_word(parts[0], "Surn")
    first = normalize_word(parts[1], "Name") if len(parts) > 1 else ""
    middle = normalize_patronymic(parts[2]) if len(parts) > 2 else ""
    return last, first, middle


@functools.lru_cache(maxsize=2048)
def person_pair(parts: tuple[str, str]) -> tuple[str, str, str] | None:
    """Keep a labeled surname/name pair literal when its given name is known.

    Two components do not establish grammatical gender/case agreement. Avoid
    inventing a patronymic or choosing a nominative surname from this evidence.
    """
    if any(p.is_known and "Name" in p.tag for p in _analyzer().parse(parts[1])):
        return *parts, ""
    return None


@functools.lru_cache(maxsize=2048)
def person_triplet(
    parts: tuple[str, str, str], *, allow_literal_surname: bool = False,
) -> tuple[str, str, str] | None:
    """Recognize an ordered surname, given name and patronymic for review.

    The given name and patronymic must agree in gender and grammatical case.
    A surname parse is selected using that gender: a feminine oblique surname
    must not silently become its masculine dictionary lemma. A known
    indeclinable surname without grammatical gender can agree with either.
    """
    surname, given, patronymic = (part.translate(_ORTHOGRAPHIC_HYPHENS) for part in parts)
    analyzer = _analyzer()
    name_parses = [p for p in analyzer.parse(given) if "Name" in p.tag and "sing" in p.tag]
    patronymic_parses = [p for p in analyzer.parse(patronymic) if "Patr" in p.tag and "sing" in p.tag]
    if not name_parses or not patronymic_parses:
        return None
    pairs = [
        (name, patr) for name in name_parses for patr in patronymic_parses
        if name.tag.gender == patr.tag.gender
        and name.tag.case == patr.tag.case
    ]
    if not pairs:
        return None
    name, patr = max(pairs, key=lambda pair: pair[0].score * pair[1].score)
    surname_parses = [
        p for p in analyzer.parse(surname)
        if "Surn" in p.tag and "sing" in p.tag
        and (p.tag.gender == name.tag.gender
             or (p.tag.gender is None and "Fixd" in p.tag and p.is_known))
    ]
    if not surname_parses:
        if allow_literal_surname:
            given_nominative = name.inflect({"nomn", "sing"})
            patronymic_nominative = patr.inflect({"nomn", "sing"})
            if given_nominative and patronymic_nominative:
                return _titlecase(surname), _titlecase(given_nominative.word), _titlecase(patronymic_nominative.word)
        return None
    # Prefer agreement in case where morphology can identify it. Name spelling
    # may itself be ambiguous across nominative/genitive (e.g. female surnames).
    matching = [p for p in surname_parses if p.tag.case == name.tag.case]
    selected = max(matching or surname_parses, key=lambda p: p.score)
    nominative = [p.inflect({"nomn", "sing"}) for p in (selected, name, patr)]
    if any(value is None for value in nominative):
        return None
    return tuple(_titlecase(value.word) for value in nominative)


_MASC_PATRONYMIC = {
    "ич": ("nomn",), "ича": ("gent", "accs"), "ичу": ("datv",),
    "ичем": ("ablt",), "ичом": ("ablt",), "иче": ("loct",),
}
_FEMN_PATRONYMIC = {
    "а": ("nomn",), "ы": ("gent",), "е": ("datv", "loct"), "у": ("accs",),
    "ой": ("ablt",), "ою": ("ablt",),
}
_CONSONANTS = "бвгджзйклмнпрстфхцчшщь"
_POSSESSIVE = ("ов", "ев", "ёв", "ин", "ын")
_NOUN_ENDINGS = {
    "gent": ("а", "я"), "datv": ("у", "ю"), "accs": ("а", "я"),
    "ablt": ("ом", "ем", "ём"), "loct": ("е", "и"),
}


class ReviewName(NamedTuple):
    parts: tuple[str, str, str]
    uncertain: bool = False


def _patronymic_case(word: str):
    lower = word.lower()
    for ending, cases in _MASC_PATRONYMIC.items():
        if lower.endswith(ending) and len(lower) > len(ending):
            return "masc", set(cases), _titlecase(lower.removesuffix(ending) + "ич")
    for ending, cases in _FEMN_PATRONYMIC.items():
        stem = lower.removesuffix(ending)
        if lower != stem and stem.endswith(("овн", "евн", "ёвн", "чн")):
            return "femn", set(cases), _titlecase(stem + "а")
    return None


def _nominatives(parses):
    return {_titlecase(form.word) for item in parses if (form := item.inflect({"nomn", "sing"}))}


def _regular_given_name(word, gender, cases):
    if gender != "femn":
        return set()
    lower = word.lower()
    # Short names on -ия can keep -е in the dative/prepositional.
    # A longer form on -ие needs dictionary or explicit source evidence.
    if len(lower) > 3 or not lower.endswith("ие") or not cases & {"datv", "loct"}:
        return set()
    lemma = lower[:-1] + "я"
    return {_titlecase(lemma)} if any(
        p.is_known and {"Name", "femn", "sing", "nomn"} <= p.tag.grammemes for p in _analyzer().parse(lemma)
    ) else set()


def _review_surname(word, gender, cases):
    if "-" in word:
        parts = [_review_surname(part, gender, cases) for part in word.split("-")]
        if not parts[0] and all(parts[1:]):
            first = word.split("-", 1)[0]
            if any(p.tag.POS == "NOUN" and p.tag.number == "sing" and p.tag.case == "nomn"
                   and p.word == first.lower() for p in _analyzer().parse(first)):
                parts[0] = first
        return "-".join(parts) if all(parts) else None
    lower = word.lower()
    if lower.endswith(("ых", "их")):
        return word
    parsed = _analyzer().parse(word)
    parses = [p for p in parsed if p.tag.number == "sing" and p.tag.case in cases]
    proper = [p for p in parses if "Surn" in p.tag and (p.tag.gender in (gender, None)
              or any(n.lower().endswith(("а", "я")) and not n.lower()[:-1].endswith(_POSSESSIVE + ("ск", "цк"))
                     for n in _nominatives([p])))]
    if known := _nominatives(p for p in proper if p.is_known):
        return known.pop() if len(known) == 1 else None
    predicted = _nominatives(p for p in proper if "Fixd" not in p.tag)
    if "ё" not in lower:
        predicted = {word.replace("ё", "е").replace("Ё", "Е") for word in predicted}
    if predicted:
        return predicted.pop() if len(predicted) == 1 else None
    if gender == "masc" and "loct" in cases and lower.endswith(("ове", "еве", "ёве", "ине", "ыне")):
        # Possessive surnames take -е in the prepositional despite their
        # adjectival instrumental. Require a compatible parsed stem.
        stem = lower[:-1]
        if _titlecase(stem) in _nominatives(p for p in parses if p.tag.gender == gender and p.tag.POS == "NOUN"):
            return _titlecase(stem)
    candidates = set()
    for p in parses:
        if p.tag.POS == "ADJF" and p.tag.gender == gender:
            candidates.update(_nominatives([p]))
        if (p.tag.POS != "NOUN" or (p.is_known and ("Geox" in p.tag or "Orgn" in p.tag))
                or not (form := p.inflect({"nomn", "sing"}))):
            continue
        if "Name" in p.tag and (p.is_known or not form.word.endswith(("ова", "ева", "ёва", "ина", "ына"))):
            continue
        if p.tag.gender != gender and form.word.endswith("а") and form.word[:-1].endswith(_POSSESSIVE):
            continue
        # The gender of a noun-like surname does not determine its owner's
        # gender. A consonant-ending noun can decline for a male surname.
        simple_noun = form.word.endswith("а") or (
            form.word.endswith("я") and (p.is_known or "Geox" not in p.tag)
        )
        masculine_noun = (gender == "masc" and p.tag.gender == "masc" and form.word[-1] in _CONSONANTS
                          and (p.is_known or any(
                              lower in (form.word + ending, form.word.rstrip("йь") + ending)
                              for ending in _NOUN_ENDINGS.get(p.tag.case, ())
                          )))
        if form.word != lower and (simple_noun or masculine_noun):
            candidates.add(_titlecase(form.word))
    if "ё" not in lower:
        candidates = {candidate.replace("ё", "е").replace("Ё", "Е") for candidate in candidates}
    if (gender == "femn" and lower.endswith("ой") and lower[:-2].endswith(_POSSESSIVE)
            and candidates == {_titlecase(lower[:-2] + "ая")}):
        # The same literal can be the inflection of a possessive surname.
        return None
    if len(candidates) == 1:
        return candidates.pop()
    if not candidates and gender == "femn" and lower[-1] in _CONSONANTS and any(
            p.tag.number == "sing" and p.tag.case == "nomn" and p.word == lower for p in parsed):
        return word
    if not candidates and any(p.is_known and p.tag.POS == "NOUN" and p.tag.number == "sing"
                              and p.tag.case != "nomn" and "Fixd" not in p.tag
                              and (p.tag.case not in cases or "Geox" in p.tag) for p in parsed):
        return None
    if not candidates and lower[-1] in "оыэю":
        return word
    return None


@functools.lru_cache(maxsize=2048)
def review_person_triplet(parts: tuple[str, str, str]) -> ReviewName | None:
    """Normalize a person already selected for display; leave role comparison to strict parses."""
    surname, given, patronymic = (part.translate(_ORTHOGRAPHIC_HYPHENS) for part in parts)
    if not (pattern := _patronymic_case(patronymic)):
        return ReviewName(agreed) if (agreed := person_triplet(parts)) else None
    gender, cases, normalized_patronymic = pattern
    if not any({"Patr", gender, "sing"} <= p.tag.grammemes and p.tag.case in cases
               for p in _analyzer().parse(patronymic)):
        return None
    names = [p for p in _analyzer().parse(given) if "Name" in p.tag and p.tag.number == "sing"]
    compatible_gender = [p for p in names if p.tag.gender == gender]
    compatible = [p for p in compatible_gender if p.tag.case in cases]
    normalized_names = _nominatives([p for p in compatible if p.is_known] or compatible)
    if not normalized_names and not any(p.is_known for p in names):
        normalized_names = _regular_given_name(given, gender, cases)
        if (not normalized_names and gender == "femn" and given and given[-1].lower() in _CONSONANTS
                and any(p.tag.case == "nomn" and p.word == given.lower() for p in names)):
            # A predicted masculine parse does not establish the gender of an
            # unlisted consonant-ending given name in an already bound triplet.
            normalized_names = {given}
    if not normalized_names:
        return None if names else ReviewName((surname, given, normalized_patronymic), True)
    if compatible:
        cases &= {p.tag.case for p in compatible}
    normalized_surname = surname if cases == {"nomn"} else _review_surname(surname, gender, cases)
    if len(normalized_names) == 1:
        normalized_given = normalized_names.pop()
        ambiguous_given = False
    else:
        # Preserve an existing dictionary spelling when it already resolved
        # this triplet, while flagging the competing readings for the reviewer.
        agreed = person_triplet(parts)
        normalized_given = agreed[1] if agreed and agreed[1] in normalized_names else given
        ambiguous_given = True
    ambiguous_surname = normalized_surname is None
    if normalized_surname and normalized_surname != surname:
        ambiguous_surname = not any(
            p.is_known and "Surn" in p.tag and p.tag.case in cases
            and (form := p.inflect({"nomn", "sing"})) and _titlecase(form.word) == normalized_surname
            for p in _analyzer().parse(surname)
        )
    if gender == "masc" and normalized_surname and normalized_surname.lower().endswith("ской"):
        alternative = normalized_surname.lower()[:-2] + "ий"
        ambiguous_surname = ambiguous_surname or any(p.tag.case == "nomn" and "Surn" in p.tag and any(
            form.tag.case in cases and form.tag.number == "sing" and form.word == surname.lower()
            for form in p.lexeme
        ) for p in _analyzer().parse(alternative))
    return ReviewName((normalized_surname or surname, normalized_given, normalized_patronymic),
                      ambiguous_surname or ambiguous_given or not compatible)


def guess_sex(middle_name: str, first_name: str = "") -> str:
    """Возвращает значение для списка «Пол» в СРО: «M», «Ж» или пустую строку."""
    mid = (middle_name or "").lower()
    if mid.endswith(("ович", "евич", "ич")):
        return "M"
    if mid.endswith(("овна", "евна", "ична", "чна")):
        return "Ж"

    if first_name:
        for parse in _analyzer().parse(first_name):
            if "Name" in parse.tag:
                if "masc" in parse.tag:
                    return "M"
                if "femn" in parse.tag:
                    return "Ж"
    return ""
