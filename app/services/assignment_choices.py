"""Bind journal options to one editor. Only verified document metadata enters a draft."""

from hashlib import sha256
import json

from itsdangerous import BadData, URLSafeTimedSerializer

from sro_robot.platform.document_suggestions import document_url
from ..settings import settings


DIRECTIONS = ("outgoing", "incoming")


def signer(user_id, draft, version, direction, docket, act_date, *, search=None):
    context = ["journal-v1", user_id, draft.id, version, draft.debtor_card_id,
               draft.debtor_card.version, direction, docket.strip(), act_date.strip(), search]
    return URLSafeTimedSerializer(settings.secret_key, salt=json.dumps(context),
                                  signer_kwargs={"digest_method": sha256})


def read_choice(token, number, signature):
    try:
        row = signature.loads(token, max_age=8 * 3600)
    except BadData:
        raise ValueError("Выберите документ в СРОАрбитре заново.") from None
    if not number or row["number"] != number:
        raise ValueError("Номер изменился. Выберите документ заново.")
    return row


def editor_choices(draft, user_id, submitted=None):
    choices = {}
    values = submitted if submitted is not None else draft.values
    for direction in DIRECTIONS:
        key = f"_{direction}_document" if submitted is None else f"{direction}_choice"
        if not values.get(key):
            continue
        signature = signer(user_id, draft, draft.version, direction,
                           values.get("case_number", draft.case_number), values.get("case_date", ""))
        if submitted is None:
            row = values[key]
        else:
            try:
                row = read_choice(values[key], values.get(f"{direction}_number", "").strip(), signature)
            except ValueError:
                # A second submit must not silently change a stale pick into a number-only search.
                choices[direction] = {"token": "expired"}
                continue
        if row and row["number"] == values.get(f"{direction}_number", "").strip():
            choices[direction] = dict(row, url=document_url(row["guid"]), token=signature.dumps(row))
    return choices
