"""Immutable, versioned practice receipts. Never create an SRO effect or a vendor URL."""
from __future__ import annotations

import json

from sqlalchemy import text

from .. import training
from . import assignments, fields


def _check(db):
    if not training.active() or db.info.get("training") is not True:
        raise RuntimeError("Training database required")


def _save(db, actor, kind, source, title, values):
    _check(db)
    if min(actor.id, source.id) <= training.OFFSET:
        raise RuntimeError("Training identities required")
    params = dict(actor=actor.id, kind=kind, source=source.id, version=source.version,
                  title=title, data=json.dumps(values, ensure_ascii=False))
    record_id = db.scalar(text("""
        INSERT INTO training_record(kind,source_id,version,actor,title,data)
        VALUES (:kind,:source,:version,:actor,:title,CAST(:data AS jsonb))
        ON CONFLICT (kind,source_id,version) DO NOTHING RETURNING id
    """), params)
    return record_id or db.execute(text("""
        SELECT id FROM training_record WHERE kind=:kind AND source_id=:source AND version=:version
    """), params).scalar_one()


def save_card(db, actor, card, task=None):
    if card.preparation_state != "reviewed":
        raise assignments.DraftNotReady("Сначала подтвердите карточку.")
    person = None
    if task and task.scenario == "person_card":
        scenario = fields.scenario_of(task)
        person = fields.card_of(task)
        missing = scenario.validate(person) + scenario.submission_blockers(person)
        if missing:
            raise assignments.DraftNotReady("Проверьте поля для СРОАрбитра. " + ", ".join(missing))
    values = {name: (card.values.get(name) or {}).get("value") or ""
              for name in assignments.ENTITY_CARD_FIELDS[card.entity_kind]}
    if card.entity_kind == "person":
        values["address_kind"] = (card.values.get("address_kind") or {}).get("value") or (
            person.address_kind.value if person else "")
        # Two simultaneous test submissions must not both see an empty register.
        _check(db)
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('training:person'))"))
        if db.scalar(text("""
            SELECT 1 FROM training_record
            WHERE kind='card' AND source_id<>:source AND data ? 'first_name'
              AND (:no_inn OR coalesce(data->>'inn','')='')
              AND lower(regexp_replace(title, '[[:space:]]+', ' ', 'g'))=lower(:name)
            LIMIT 1
        """), dict(source=card.id, no_inn=not values["inn"], name=" ".join(card.display_name.split()))):
            raise assignments.DraftNotReady(
                "В тестовом реестре уже есть такое ФИО. Проверьте совпадение. Новая запись не создана."
            )
    return _save(db, actor, "card", card, card.display_name, values)


def save_assignment(db, actor, draft):
    if draft.status != "ready_for_review" or not draft.debtor_card_id:
        raise assignments.DraftNotReady("Завершите назначение и выберите должника.")
    values = {"case_number": draft.case_number, "debtor": draft.debtor_card.display_name,
              **{name: draft.values.get(name) or "" for name, _ in assignments.ASSIGNMENT_FIELDS}}
    return _save(db, actor, "assignment", draft, draft.case_number, values)


def saved_cards():
    return text("SELECT source_id FROM training_record WHERE kind='card'")


def links(db, kind, ids):
    if not training.active() or not ids:
        return {}
    _check(db)
    rows = db.execute(text("""
        SELECT source_id,max(id) FROM training_record
        WHERE kind=:kind AND source_id=ANY(:ids) GROUP BY source_id
    """), {"kind": kind, "ids": list(ids)})
    return {source: f"/test-registry/{record}" for source, record in rows}


def records(db, record_id=None, page=1):
    _check(db)
    if record_id is not None:
        return db.execute(text("SELECT * FROM training_record WHERE id=:id"), {"id": record_id}).mappings().one_or_none()
    return db.execute(text("""
        SELECT id,kind,title,saved_at FROM training_record ORDER BY id DESC LIMIT 51 OFFSET :skip
    """), {"skip": (page-1)*50}).mappings().all()
