"""Employee-bound docket list. Only exact KAD receipts establish progress."""

from base64 import urlsafe_b64encode
from datetime import datetime
import json
import re
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.orm import Session

from sro_robot.core.validators import normalize_case_number

from ..db.models import KadImportRequestReceipt, Task
from . import kad_operations

MAX_DOCKETS = 50


def parse_dockets(raw: str) -> list[str]:
    dockets = []
    for line, text in enumerate(raw.splitlines(), start=1):
        for part in re.split(r"[,;\t]|(?<=\d) +(?=(?:№ *)?[AaАа] *\d)", text):
            if not part.strip():
                continue
            number = normalize_case_number(part.translate(str.maketrans("‐‑‒−", "----")))
            if len(number) > 64 or not re.fullmatch(r"А[0-9]{1,3}-[0-9]+/[0-9]{4}", number):
                raise ValueError(f"Строка {line} — проверьте номер дела.")
            if number in dockets:
                raise ValueError(f"Строка {line} — это дело уже есть в списке.")
            if len(dockets) >= MAX_DOCKETS:
                raise ValueError(f"За один раз можно добавить до {MAX_DOCKETS} дел.")
            dockets.append(number)
    if not dockets:
        raise ValueError("Введите номера дел.")
    return dockets


def parse_rows(raw: str) -> list[dict]:
    rows = []
    for line, text in enumerate(raw.splitlines(), 1):
        if not text.strip():
            continue
        value, sep, date = text.partition("|")
        numbers = parse_dockets(value)
        try:
            if sep and len(numbers) != 1:
                raise ValueError
            stamp = datetime.strptime(date.strip(), "%d.%m.%Y").date().isoformat() if sep else ""
        except ValueError:
            raise ValueError(f"Строка {line} — проверьте дело и дату акта.") from None
        for number in numbers:
            row = {"caseNumber": number, **({"actDate": stamp} if stamp else {})}
            if row in rows:
                raise ValueError(f"Строка {line} — дело уже есть в списке.")
            rows.append(row)
            if len(rows) > MAX_DOCKETS:
                raise ValueError("За один раз можно добавить до 50 дел.")
    if not rows:
        raise ValueError("Введите номера дел.")
    return rows


def _cipher(secret: str, user_id: int) -> Fernet:
    if len(secret) < 32:
        raise ValueError("Для списка дел нужно настроить ключ приложения.")
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=f"sro-robot/kad-queue/v1/{user_id}".encode()).derive(secret.encode())
    return Fernet(urlsafe_b64encode(key))


def queue_state(db: Session, user_id: int, secret: str, *, raw: str, token: str,
                append_token: str = "") -> dict:
    if bool(raw) == bool(token) or (append_token and not token):
        raise ValueError("Укажите один список дел.")
    cipher = _cipher(secret, user_id)
    if raw:
        items = [{**row, "requestId": str(uuid4())} for row in parse_rows(raw)]
        token = cipher.encrypt(json.dumps(items, ensure_ascii=False).encode()).decode()
    else:
        try:
            items = json.loads(cipher.decrypt(token.encode()))
            if append_token:
                incoming = json.loads(cipher.decrypt(append_token.encode()))
                combined = items + incoming
                if len(combined) > MAX_DOCKETS:
                    raise ValueError(f"За один раз можно добавить до {MAX_DOCKETS} дел.")
                if len({(row["caseNumber"], row.get("actDate")) for row in combined}) != len(combined):
                    raise ValueError("Дело уже есть в списке.")
                items = combined
                token = cipher.encrypt(json.dumps(items, ensure_ascii=False).encode()).decode()
        except InvalidToken:
            raise ValueError("Не удалось восстановить список. Проверьте учётную запись.") from None

    # Match the extension's keyFor(requestId). One receipt can point to an
    # operation from another employee who previously selected this exact PDF.
    by_hash = {kad_operations.kad_request_hash(item["requestId"].replace("-", "") + "0" * 16): item
               for item in items}
    receipt = KadImportRequestReceipt
    rows = db.execute(select(
        receipt.request_hash, receipt.source_metadata["caseNumber"].astext,
        receipt.source_metadata["requestId"].astext, receipt.source_metadata["actDate"].astext, Task.id,
    ).outerjoin(Task, Task.intake_operation_id == receipt.operation_id)
        .where(receipt.user_id == user_id, receipt.request_hash.in_(by_hash)))
    for key, number, run, stamp, task_id in rows:
        item = by_hash[key]
        if (not task_id or item["caseNumber"] != number or item["requestId"] != run
                or item.get("actDate") != stamp or "task_url" in item):
            raise ValueError("Не удалось сверить квитанцию. Проверьте поступления из КАД.")
        item["task_url"] = f"/tasks/{task_id}"
    return {"token": token, "items": items}
