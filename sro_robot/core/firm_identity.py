"""Compare reviewed company fields with one read-only registry observation."""

import re
from typing import Literal

from .validators import valid_inn, valid_ogrn


LEGAL_FORMS = {
    "общество с ограниченной ответственностью": "ООО",
    "акционерное общество": "АО",
    "публичное акционерное общество": "ПАО",
    "закрытое акционерное общество": "ЗАО",
    "открытое акционерное общество": "ОАО",
    "муниципальное унитарное предприятие": "МУП",
    "федеральное государственное унитарное предприятие": "ФГУП",
}


def company_name(name: str) -> str:
    """Compare the same registered name with its full or abbreviated legal form."""
    normalized = " ".join(re.sub(r'[«»„“”"]', " ", name.casefold().replace("ё", "е")).split())
    for long, short in LEGAL_FORMS.items():
        if normalized.startswith(long + " "):
            return short.casefold() + normalized[len(long):]
    return normalized


def compare_firm(
    identity: dict[str, str], *, inn: str, ogrn: str, full_name: str, short_name: str = "",
) -> Literal["match", "confirm", "conflict"]:
    """Require exact identifiers. Only a name difference can be resolved by staff.

    Callers check the record URL against the registry origin and GUID.
    Both inputs use canonical identifiers, never digits extracted from arbitrary text.
    """
    if (not isinstance(identity, dict)
            or identity.keys() != {"url", "inn", "ogrn", "full_name", "short_name"}
            or any(not isinstance(v, str) or v != v.strip() for v in identity.values())
            or not identity["url"] or inn != identity["inn"]
            or not re.fullmatch("[0-9]{10}", inn) or not valid_inn(inn)):
        return "conflict"
    observed = identity["ogrn"]
    for value in (ogrn, observed):
        if value and (not re.fullmatch("[0-9]{13}", value) or not valid_ogrn(value)):
            return "conflict"
    reviewed = {company_name(full_name), company_name(short_name)} - {""}
    registered = {company_name(identity["full_name"]), company_name(identity["short_name"])} - {""}
    if not reviewed or not registered:
        return "conflict"
    if ogrn and observed:
        return "match" if ogrn == observed else "conflict"
    return "confirm" if reviewed.isdisjoint(registered) else "match"
