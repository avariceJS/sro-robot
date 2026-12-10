"""Read a private office catalogue for internal appointment lookups."""
from __future__ import annotations

from datetime import date, datetime
import json
import os
import re
import stat

from sro_robot.core.validators import normalize_case_number


# Docket court indices from the catalogued sources in docs/APPOINTMENTS.md.
_COURTS = {
    'А01': 'Арбитражный суд Республики Адыгея',
    'А02': 'Арбитражный суд Республики Алтай',
    'А03': 'Арбитражный суд Алтайского края',
    'А04': 'Арбитражный суд Амурской области',
    'А05': 'Арбитражный суд Архангельской области',
    'А06': 'Арбитражный суд Астраханской области',
    'А07': 'Арбитражный суд Республики Башкортостан',
    'А08': 'Арбитражный суд Белгородской области',
    'А09': 'Арбитражный суд Брянской области',
    'А10': 'Арбитражный суд Республики Бурятия',
    'А11': 'Арбитражный суд Владимирской области',
    'А12': 'Арбитражный суд Волгоградской области',
    'А13': 'Арбитражный суд Вологодской области',
    'А14': 'Арбитражный суд Воронежской области',
    'А15': 'Арбитражный суд Республики Дагестан',
    'А16': 'Арбитражный суд Еврейской автономной области',
    'А17': 'Арбитражный суд Ивановской области',
    'А18': 'Арбитражный суд Республики Ингушетия',
    'А19': 'Арбитражный суд Иркутской области',
    'А20': 'Арбитражный суд Кабардино-Балкарской Республики',
    'А21': 'Арбитражный суд Калининградской области',
    'А22': 'Арбитражный суд Республики Калмыкия',
    'А23': 'Арбитражный суд Калужской области',
    'А24': 'Арбитражный суд Камчатского края',
    'А25': 'Арбитражный суд Карачаево-Черкесской Республики',
    'А26': 'Арбитражный суд Республики Карелия',
    'А27': 'Арбитражный суд Кемеровской области',
    'А28': 'Арбитражный суд Кировской области',
    'А29': 'Арбитражный суд Республики Коми',
    'А31': 'Арбитражный суд Костромской области',
    'А32': 'Арбитражный суд Краснодарского края',
    'А33': 'Арбитражный суд Красноярского края',
    'А34': 'Арбитражный суд Курганской области',
    'А35': 'Арбитражный суд Курской области',
    'А36': 'Арбитражный суд Липецкой области',
    'А37': 'Арбитражный суд Магаданской области',
    'А38': 'Арбитражный суд Республики Марий Эл',
    'А39': 'Арбитражный суд Республики Мордовия',
    'А40': 'Арбитражный суд города Москвы',
    'А41': 'Арбитражный суд Московской области',
    'А42': 'Арбитражный суд Мурманской области',
    'А43': 'Арбитражный суд Нижегородской области',
    'А44': 'Арбитражный суд Новгородской области',
    'А45': 'Арбитражный суд Новосибирской области',
    'А46': 'Арбитражный суд Омской области',
    'А47': 'Арбитражный суд Оренбургской области',
    'А48': 'Арбитражный суд Орловской области',
    'А49': 'Арбитражный суд Пензенской области',
    'А50': 'Арбитражный суд Пермского края',
    'А51': 'Арбитражный суд Приморского края',
    'А52': 'Арбитражный суд Псковской области',
    'А53': 'Арбитражный суд Ростовской области',
    'А54': 'Арбитражный суд Рязанской области',
    'А55': 'Арбитражный суд Самарской области',
    'А56': 'Арбитражный суд города Санкт-Петербурга и Ленинградской области',
    'А57': 'Арбитражный суд Саратовской области',
    'А58': 'Арбитражный суд Республики Саха (Якутия)',
    'А59': 'Арбитражный суд Сахалинской области',
    'А60': 'Арбитражный суд Свердловской области',
    'А61': 'Арбитражный суд Республики Северная Осетия - Алания',
    'А62': 'Арбитражный суд Смоленской области',
    'А63': 'Арбитражный суд Ставропольского края',
    'А64': 'Арбитражный суд Тамбовской области',
    'А65': 'Арбитражный суд Республики Татарстан',
    'А66': 'Арбитражный суд Тверской области',
    'А67': 'Арбитражный суд Томской области',
    'А68': 'Арбитражный суд Тульской области',
    'А69': 'Арбитражный суд Республики Тыва',
    'А70': 'Арбитражный суд Тюменской области',
    'А71': 'Арбитражный суд Удмуртской Республики',
    'А72': 'Арбитражный суд Ульяновской области',
    'А73': 'Арбитражный суд Хабаровского края',
    'А74': 'Арбитражный суд Республики Хакасия',
    'А75': 'Арбитражный суд Ханты-Мансийского автономного округа - Югры',
    'А76': 'Арбитражный суд Челябинской области',
    'А77': 'Арбитражный суд Чеченской Республики',
    'А78': 'Арбитражный суд Забайкальского края',
    'А79': 'Арбитражный суд Чувашской Республики - Чувашии',
    'А80': 'Арбитражный суд Чукотского автономного округа',
    'А81': 'Арбитражный суд Ямало-Ненецкого автономного округа',
    'А82': 'Арбитражный суд Ярославской области',
    'А83': 'Арбитражный суд Республики Крым',
    'А84': 'Арбитражный суд города Севастополя',
    'А85': 'Арбитражный суд Донецкой Народной Республики',
    'А86': 'Арбитражный суд Запорожской области',
    'А87': 'Арбитражный суд Луганской Народной Республики',
    'А88': 'Арбитражный суд Херсонской области',
    'СИП': 'Суд по интеллектуальным правам',
}
_LIMIT_BYTES = 2 * 1024 * 1024
_REFERENCE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,119}')
_REGISTRY_NUMBER = re.compile(r'[0-9]{1,16}')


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
    if not isinstance(act_date, str):
        return None
    act_date = act_date.strip()
    try:
        if re.fullmatch(r'\d{1,2}\.\d{1,2}\.\d{4}', act_date):
            return datetime.strptime(act_date, '%d.%m.%Y').strftime('%d.%m.%Y')
        return date.fromisoformat(act_date).strftime('%d.%m.%Y')
    except ValueError:
        return None


def resolve_court(case_number: str, act_date: str) -> str | None:
    number = re.fullmatch(r'(А\d{1,2}|СИП)-\d{1,8}/\d{4}', normalize_case_number(case_number))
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
        record = {'id': reference, 'name': ' '.join(name.split())}
        registry_number = row.get('registry_number')
        if isinstance(registry_number, str) and _REGISTRY_NUMBER.fullmatch(registry_number):
            record['registry_number'] = registry_number
        identities[reference] = record
    return {key: row for key, row in identities.items() if key not in repeated}


def resolve_practitioner(reference: str) -> dict[str, str] | None:
    return _practitioners().get(reference)


def practitioner_options(query: str) -> list[dict[str, str]] | None:
    lookup = ' '.join(query.casefold().replace('ё', 'е').split())
    number = lookup.removeprefix('№').strip()
    is_registry_number = bool(_REGISTRY_NUMBER.fullmatch(number))
    if len(lookup) < 2 and not is_registry_number:
        return []
    practitioners = _practitioners()
    if not practitioners:
        return None
    if is_registry_number:
        options = [row for key, row in practitioners.items()
                   if number == key or number == row.get('registry_number')]
    else:
        words = lookup.split()
        options = [row for key, row in practitioners.items()
                   if lookup == key.casefold() or all(word in row['name'].casefold().replace('ё', 'е') for word in words)]
    return sorted(options, key=lambda row: (row['name'].casefold(), row['id']))[:25]
