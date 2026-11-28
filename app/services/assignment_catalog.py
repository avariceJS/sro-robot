"""Read a private office catalogue for internal appointment lookups."""
from __future__ import annotations

from datetime import date, datetime
import json
import os
import re
import stat

from sro_robot.core.validators import normalize_case_number


_COURTS = {
    'А05': 'Арбитражный суд Архангельской области',
    'А15': 'Арбитражный суд Республики Дагестан',
    'А32': 'Арбитражный суд Краснодарского края',
    'А40': 'Арбитражный суд города Москвы',
    'А41': 'Арбитражный суд Московской области',
}
_LIMIT_BYTES = 2 * 1024 * 1024
_REFERENCE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,119}')


def _catalogue():
    path = os.environ.get('SRO_ASSIGNMENT_CATALOG', '').strip()
    if not path:
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or not 0 < info.st_size <= _LIMIT_BYTES):
                return {}
            raw = file.read(_LIMIT_BYTES + 1)
        if len(raw) <= _LIMIT_BYTES and isinstance(value := json.loads(raw), dict):
            return value
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def canonical_act_date(act_date: str) -> str | None:
    try:
        if re.fullmatch(r'\d{2}\.\d{2}\.\d{4}', act_date):
            return datetime.strptime(act_date, '%d.%m.%Y').strftime('%d.%m.%Y')
        return date.fromisoformat(act_date).strftime('%d.%m.%Y')
    except (TypeError, ValueError):
        return None


def resolve_court(case_number: str, act_date: str) -> str | None:
    number = re.fullmatch(r'(А\d{1,2})-\d{1,8}/\d{4}', normalize_case_number(case_number))
    if not number or not canonical_act_date(act_date):
        return None
    prefix = number[1]
    supplied = _catalogue().get('courts')
    if isinstance(supplied, dict):
        name = supplied.get(prefix)
        if isinstance(name, str) and 2 <= len(name.strip()) <= 200 and name.isprintable():
            return name.strip()
    return _COURTS.get(prefix)


def _practitioners():
    rows = _catalogue().get('practitioners')
    if not isinstance(rows, list):
        return {}
    identities = {}
    repeated = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        reference, name = row.get('id'), row.get('name')
        if (not isinstance(reference, str) or not _REFERENCE.fullmatch(reference)
                or not isinstance(name, str) or not 2 <= len(name.strip()) <= 200 or not name.isprintable()):
            continue
        if reference in identities:
            repeated.add(reference)
        identities[reference] = {'id': reference, 'name': ' '.join(name.split())}
    return {key: row for key, row in identities.items() if key not in repeated}


def resolve_practitioner(reference: str) -> dict[str, str] | None:
    return _practitioners().get(reference)


def practitioner_options(query: str) -> list[dict[str, str]]:
    lookup = ' '.join(query.casefold().split())
    if len(lookup) < 2:
        return []
    options = [row for key, row in _practitioners().items()
               if lookup == key.casefold() or lookup in row['name'].casefold()]
    return sorted(options, key=lambda row: (row['name'].casefold(), row['id']))[:25]
