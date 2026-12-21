"""Мост между контрактом сценария и экраном проверки.

Интерфейс не знает названий полей: он спрашивает их у сценария. Поэтому
карточка организации отрисуется тем же шаблоном, что и карточка физлица.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING

from sro_robot.core.address import COMBINED_ADDRESS_LABEL
from sro_robot.core.models import Field, card_from_fields, confidence_at_least
from sro_robot.core.person_attributes import (
    DEEPSEEK_ADDRESS, NO_REGISTRATION, POSTAL_ONLY, RESIDENCE_ONLY, registration_note,
)
from sro_robot.core.validators import digits, normalize_case_number, valid_inn
from sro_robot.scenarios import SCENARIOS, Scenario, get_scenario

if TYPE_CHECKING:
    from ..db.models import Task

# Ниже этого порога значение подсвечивается: оператору стоит глянуть на скан.
LOW_CONFIDENCE = 0.7


@dataclass
class ReviewField:
    """Строка экрана проверки."""

    attr: str
    title: str
    value: str
    confidence: float
    warning: str
    evidence_status: str
    required: bool
    choices: tuple[tuple[str, str], ...]
    source_variant: int | None = None
    source_start: int | None = None
    source_end: int | None = None
    source_excerpt: str = ""
    source_page: int | None = None
    source_boxes: list[dict] = field(default_factory=list)
    source_value: str = ""
    omission_note: str = ""

    @property
    def uncertain(self) -> bool:
        return not confidence_at_least(self.confidence, LOW_CONFIDENCE)


def scenario_of(task: Task) -> Scenario:
    return get_scenario(task.scenario)


def card_of(task: Task):
    """Карточка задания: распознанное плюс правки оператора поверх."""
    scenario = scenario_of(task)
    card = card_from_fields(scenario.card_class, task.recognized or {})
    return scenario.card_from_values(task.values or {}, base=card)


def source_snils(task: Task | None) -> str:
    """Use existing document evidence only to veto conflicting identities."""
    values = getattr(task, "values", None) or {}
    if "snils" in values:
        return digits(str(values["snils"] or ""))
    recognized = getattr(task, "recognized", None) or {}
    field = recognized.get("snils")
    if isinstance(field, dict) and field.get("value"):
        return digits(str(field["value"]))
    if getattr(task, "scenario", None) != "person_card" or not recognized.get("_review_suggestions_v1"):
        return ""
    # Do not search other occurrences of a repeated name for identifiers.
    rows, selected = review_fields_with_occurrence(task)
    if selected is not None:
        candidate = selected[1].get("fields") or {}
        if not values.get("inn") or _matches_address_identifiers(candidate, {"inn": values["inn"]}):
            number = next((digits(row.value) for row in rows if row.attr == "snils"), "")
            if number:
                return number
    # A decision may supply all identifiers only in its operative clause.
    identity = {key: values.get(key, "") for key in ("case_number", "last_name", "first_name", "middle_name", "inn")}
    if identity["inn"] and (operative := _matching_disposition(task, identity)):
        if "snils" in operative["copyable_fields"]:
            return digits(operative["fields"]["snils"]["value"])
    return ""


def review_suggestions(task: Task) -> list[dict]:
    """Repair the old compound-label suggestion using its saved source excerpt."""
    suggestions = []
    for item in (getattr(task, "recognized", None) or {}).get("_review_suggestions_v1") or []:
        if not isinstance(item, dict):
            continue
        fields = item.get("fields") or {}
        address = (fields.get("address") or {}) if isinstance(fields, dict) else {}
        value = address.get("value") if isinstance(address, dict) else None
        excerpt = address.get("source_excerpt") if isinstance(address, dict) else None
        if isinstance(value, str) and value and isinstance(excerpt, str):
            label = re.search(COMBINED_ADDRESS_LABEL, excerpt, re.I)
            clean = re.sub(r"^проживания\s*\)\s*:\s*", "", value, count=1, flags=re.I)
            if label and clean and " ".join(excerpt[label.end():].split()).startswith(" ".join(clean.split())):
                fields = {key: field for key, field in fields.items() if key != "address_kind"}
                if clean != value:
                    # The saved geometry covers the label fragment as well as the address.
                    fields["address"] = dict(address, value=clean, source_start=None, source_end=None, source_boxes=[])
                item = dict(item, fields=fields, copyable_fields=[
                    attr for attr in (item.get("copyable_fields") or []) if attr != "address_kind"
                ])
        suggestions.append(item)
    return suggestions


def _has_foreign_role(item: dict) -> bool:
    """Veto old fallback proposals with an explicit role across a line wrap."""
    if item.get("role") == "debtor" and item.get("role_location"):
        return False
    fields = item.get("fields")
    fio = fields.get("fio") if isinstance(fields, dict) else None
    if not isinstance(fio, dict):
        return False
    start, excerpt = fio.get("source_start"), fio.get("source_excerpt")
    if type(start) is not int or start < 0 or not isinstance(excerpt, str):
        return False
    # _person_review_suggestion retains at most 45 characters before the
    # exact name. Never search for a different occurrence of the same name.
    from sro_robot.core.extract import wrapped_foreign_role
    return wrapped_foreign_role(excerpt[:min(45, start)])


def review_fields_with_occurrence(task: Task) -> tuple[list[ReviewField], tuple[int, dict] | None]:
    """Select one coherent OCR occurrence, including non-editable evidence."""
    scenario = scenario_of(task)
    card = card_of(task)
    rows: list[ReviewField] = []
    for spec in getattr(scenario, "evidence_fields", scenario.fields):
        field = getattr(card, spec.attr, None)
        if not isinstance(field, Field):
            continue
        rows.append(ReviewField(
            attr=spec.attr,
            title=spec.title,
            value=field.value or "",
            confidence=field.confidence,
            warning=field.warning or "",
            evidence_status=(
                "missing" if not field.value
                else "uncertain" if field.warning or field.uncertain
                else "recognized"
            ),
            required=spec.required,
            choices=spec.choices,
            source_variant=field.source_variant,
            source_page=field.source_page,
            source_start=field.source_start,
            source_end=field.source_end,
            source_excerpt=field.source_excerpt or "",
            source_boxes=field.source_boxes,
            source_value=field.value or "",
        ))
        if spec.attr == "snils" and "snils" in (task.values or {}):
            rows[-1].value = task.values["snils"] or ""

    # Role-unbound OCR candidates stay separate from authoritative OCR fields
    # and card preparation. The editable form should still show the best OCR
    # candidate so an employee can correct it. Choose the person candidate
    # supported by the most distinct OCR variants, breaking ties by confidence
    # and then by document order. Every copied field remains explicitly
    # uncertain and requires the normal employee confirmation.
    person_suggestions = [
        item for item in review_suggestions(task) if item.get("kind") == "application_person"
    ]
    rows_by_attr = {row.attr: row for row in rows}
    operator_values = task.values or {}

    def candidate_field(item: dict, attr: str) -> dict | None:
        fields = item.get("fields", {})
        candidate = fields.get(attr) if isinstance(fields, dict) else None
        if not isinstance(candidate, dict):
            return None
        value = candidate.get("value")
        return candidate if isinstance(value, str) and value.strip() else None

    def candidate_score(candidate: dict | None) -> float:
        if candidate is None:
            return 0.0
        try:
            score = float(candidate.get("confidence", 0))
        except (TypeError, ValueError):
            return 0.0
        return score if 0 <= score <= 1 else 0.0

    def reviewable_attrs(item: dict) -> set[str]:
        copyable = item.get("copyable_fields", [])
        attrs = {attr for attr in copyable if isinstance(attr, str)} if isinstance(copyable, list) else set()
        address = candidate_field(item, "address")
        kind = candidate_field(item, "address_kind")
        # The parser already retains short, explicitly labeled city addresses.
        # Show these in employee review even in previously processed documents;
        # keep authoritative extraction and automatic preparation unchanged.
        if (address and address.get("review_only") is not True
                and kind and kind["value"] in {"registration", "actual"} and re.fullmatch(
            r"(?i:город|г\.)\s+[А-ЯЁ][А-ЯЁа-яё-]*(?:\s+[А-ЯЁ][А-ЯЁа-яё-]*)*\.?",
            address["value"].strip(),
        )):
            attrs.update(("address", "address_kind"))
        address_case = address.get("source_case_number") if address else None
        if address_case:
            case_row = rows_by_attr.get("case_number")
            displayed_ids = {
                key: rows_by_attr[key].value for key in ("inn", "snils")
                if key in rows_by_attr and (rows_by_attr[key].value or key in operator_values)
            }
            if (not matches_source_case(task, case_row.value if case_row else "", address_case)
                    or not _matches_address_identifiers(item["fields"], displayed_ids)):
                attrs.difference_update(("address", "address_kind"))
        return attrs

    selected_occurrence_ref: tuple[int, dict] | None = None
    if person_suggestions:
        groups: dict[tuple[str, ...], list[tuple[int, dict]]] = {}
        for index, item in enumerate(person_suggestions):
            if _has_foreign_role(item):
                continue
            name = tuple(
                (candidate_field(item, attr) or {}).get("value", "").strip().casefold()
                for attr in ("last_name", "first_name", "middle_name")
            )
            # Keep candidates without a complete normalized FIO separate.
            key = name if all(name) else (f"_candidate_{index}",)
            groups.setdefault(key, []).append((index, item))

        if not groups:
            return rows, None
        identity_attrs = ("last_name", "first_name", "middle_name")
        identity_constraints = {
            attr: rows_by_attr[attr].value.strip().casefold()
            for attr in identity_attrs
            if attr in rows_by_attr and rows_by_attr[attr].value.strip()
        }
        if identity_constraints:
            matching_groups = {
                key: group for key, group in groups.items()
                if len(key) == len(identity_attrs)
                and all(key[identity_attrs.index(attr)] == value
                        for attr, value in identity_constraints.items())
            }
            # Never use a role-unbound person's identifiers to fill gaps beside
            # an already recognized or operator-entered different FIO.
            if not matching_groups:
                return rows, None
            groups = matching_groups

        def group_score(group: list[tuple[int, dict]]) -> tuple[int, float]:
            per_variant: dict[int | str, float] = {}
            for index, item in group:
                name_field = next(
                    (candidate_field(item, attr) for attr in ("last_name", "first_name", "middle_name")
                     if candidate_field(item, attr)),
                    None,
                )
                variant = name_field.get("source_variant") if name_field else None
                if not isinstance(variant, int) or isinstance(variant, bool):
                    variant = f"candidate_{index}"
                per_variant[variant] = max(
                    per_variant.get(variant, 0.0), candidate_score(name_field)
                )
            return len(per_variant), sum(per_variant.values())

        # Keep the existing cross-variant identity ranking, then choose one
        # coherent occurrence. A repeated FIO can refer to different people;
        # field-by-field selection across that group can combine their IDs and
        # addresses into a record that never appeared in the source.
        selected_group = max(groups.values(), key=group_score)

        def normalized_address(value: str) -> str:
            return " ".join(value.split()).casefold()

        # Preserve the existing uniquely compatible apartment completion only
        # when every other available person attribute agrees. The chosen row
        # still comes from one occurrence; this preference never merges fields.
        other_values: dict[str, set[str]] = {}
        for _index, item in selected_group:
            for attr in reviewable_attrs(item):
                if attr == "address":
                    continue
                candidate = candidate_field(item, attr)
                if candidate:
                    other_values.setdefault(attr, set()).add(candidate["value"].strip().casefold())
        compatible_address_values: set[str] = set()
        if all(len(values) <= 1 for values in other_values.values()):
            address_candidates = [
                (index, candidate_field(item, "address"))
                for index, item in selected_group
                if "address" in reviewable_attrs(item) and candidate_field(item, "address")
            ]
            values = {
                normalized_address(candidate["value"])
                for _index, candidate in address_candidates
            }
            complete = {
                value for value in values
                if all(other == value or (
                    value.startswith(other)
                    and re.fullmatch(
                        r"\s*,?\s*кв(?:артира)?\.?\s*№?\s*\d+[а-яёa-z]?(?:[/\-]\d+)?",
                        value[len(other):], re.I,
                    ) is not None
                ) for other in values)
            }
            if len(values) > 1 and len(complete) == 1:
                compatible_address_values = complete

        candidate_occurrences = selected_group
        if compatible_address_values:
            preferred_occurrences = [
                (index, item) for index, item in selected_group
                if (candidate := candidate_field(item, "address")) is not None
                and normalized_address(candidate["value"]) in compatible_address_values
            ]
            if preferred_occurrences:
                candidate_occurrences = preferred_occurrences

        def occurrence_score(pair: tuple[int, dict]) -> tuple[int, float, int, int, int]:
            index, item = pair
            available = [
                candidate_field(item, attr)
                for attr in sorted(reviewable_attrs(item))
                if attr in rows_by_attr and candidate_field(item, attr)
            ]
            available_attrs = {
                attr for attr in reviewable_attrs(item)
                if attr in rows_by_attr and candidate_field(item, attr)
            }
            completeness = len(available_attrs)
            if "address" in available_attrs and "address_kind" in available_attrs:
                # Address kind describes the address occurrence; it is not
                # independent person evidence when comparing candidates.
                completeness -= 1
            confidence = (
                sum(candidate_score(candidate) for candidate in available) / len(available)
                if available else 0.0
            )
            name_field = next(
                (candidate_field(item, attr) for attr in identity_attrs
                 if candidate_field(item, attr)),
                {},
            )
            variant = name_field.get("source_variant")
            variant = variant if isinstance(variant, int) and not isinstance(variant, bool) else 10**9
            start = name_field.get("source_start")
            start = start if isinstance(start, int) and not isinstance(start, bool) else index
            # Prefer more complete occurrences, then stronger evidence, then
            # earlier OCR variant/document position and stable parser order.
            return completeness, confidence, -variant, -start, -index

        _selected_index, selected_occurrence = max(candidate_occurrences, key=occurrence_score)
        selected_occurrence_ref = (_selected_index, selected_occurrence)
        attrs = set(reviewable_attrs(selected_occurrence))
        # A previously saved operator value may have come from another OCR
        # variant. Include its attr only for the exact-value provenance path
        # below; new or blank fields still come solely from the selected item.
        for attr, row in rows_by_attr.items():
            saved_candidate = (
                bool(row.value) and attr in operator_values and not row.source_boxes
                and row.source_variant is None and row.source_start is None and row.source_end is None
            )
            if saved_candidate and any(
                attr in reviewable_attrs(item) for _index, item in selected_group
            ):
                attrs.add(attr)
        for attr in attrs:
            row = rows_by_attr.get(attr)
            if row is None:
                continue
            saved_candidate = (
                bool(row.value) and attr in operator_values and not row.source_boxes
                and row.source_variant is None and row.source_start is None and row.source_end is None
            )
            if (row.value and not saved_candidate) or (not row.value and attr in operator_values):
                continue
            source = candidate_field(selected_occurrence, attr)
            if saved_candidate:
                # Restoring provenance for a saved employee value is safe
                # only when every occurrence carrying this attr agrees on the
                # exact value. This retains matching source arrows across OCR
                # variants without assigning geometry from a conflicting
                # same-name person.
                values_for_attr = {
                    candidate["value"].strip()
                    for _index, item in selected_group
                    if attr in reviewable_attrs(item)
                    and (candidate := candidate_field(item, attr)) is not None
                }
                matches = [
                    candidate for _index, item in selected_group
                    if attr in reviewable_attrs(item)
                    and (candidate := candidate_field(item, attr)) is not None
                    and candidate["value"].strip() == row.value
                ]
                if len(values_for_attr) == 1 and row.value in values_for_attr and matches:
                    source = max(matches, key=candidate_score)
                else:
                    source = None
            if source is None or (saved_candidate and source["value"].strip() != row.value):
                continue
            # Saving an unchanged review candidate creates an operator field.
            # Restore its matching source only, preserving the employee's value
            # and review status instead of treating it as a new OCR suggestion.
            if not saved_candidate:
                row.value = source["value"].strip()
                row.confidence = min(candidate_score(source), LOW_CONFIDENCE - 0.01)
                row.warning = "Кандидат OCR; проверьте по оригиналу перед подтверждением."
                row.evidence_status = "uncertain"
            row.source_variant = source.get("source_variant")
            row.source_start = source.get("source_start")
            row.source_end = source.get("source_end")
            row.source_excerpt = source.get("source_excerpt", "") or ""
            row.source_page = source.get("source_page")
            row.source_boxes = source.get("source_boxes", [])
            row.source_value = row.value
    return rows, selected_occurrence_ref


def person_address_note(task, value, kind, excerpt="", *, internal=False) -> str:
    """Check prior OCR evidence too, including submissions from stale browser tabs."""
    recognized = getattr(task, "recognized", None) or {}
    original = recognized.get("address") or {}
    if not value:
        reason = (registration_note(original["value"], original.get("source_excerpt"))
                  if original.get("value") else original.get("warning"))
        return reason if reason in (RESIDENCE_ONLY, POSTAL_ONLY) else NO_REGISTRATION
    saved = getattr(task, "values", None) or {}
    if internal and kind == "registration" and saved.get("address_kind") == kind and saved.get("address") == value:
        return ""
    if _address_comparison_key(original.get("value") or "") == _address_comparison_key(value):
        if original.get("source") == DEEPSEEK_ADDRESS:
            proposed_kind = (recognized.get("address_kind") or {}).get("value")
            if proposed_kind != "registration":
                return {"actual": RESIDENCE_ONLY, "postal": POSTAL_ONLY}.get(proposed_kind, NO_REGISTRATION)
            # Show the proposal for review. Unreviewed and recovery paths
            # still require independent evidence.
            if internal:
                return ""
            if original.get("warning"):
                return NO_REGISTRATION
        return registration_note(original["value"], original.get("source_excerpt"))
    if excerpt:
        return registration_note(value, excerpt)
    for candidate in review_suggestions(task):
        evidence = (candidate.get("fields") or {}).get("address") or {}
        if _address_comparison_key(evidence.get("value") or "") == _address_comparison_key(value):
            return registration_note(evidence["value"], evidence.get("source_excerpt"))
    # A new employee correction is entered in the registration-only control.
    return "" if kind == "registration" else NO_REGISTRATION


def office_review_with_occurrence(task: Task) -> tuple[list[ReviewField], tuple[int, dict] | None]:
    rows, occurrence = review_fields_with_occurrence(task)
    if task.scenario == "person_card" and getattr(task, "status", None) in ("needs_review", "approved"):
        controls = {row.attr: row for row in rows}
        address, kind = controls.get("address"), controls.get("address_kind")
        if address and kind:
            address.title = "Адрес регистрации"
            note = person_address_note(task, address.value, kind.value, address.source_excerpt, internal=True)
            if note:
                original = ((task.recognized or {}).get("address") or {})
                if original.get("source") == DEEPSEEK_ADDRESS and address.value == original.get("value"):
                    note += f" DeepSeek указал другой тип адреса или не определил его. Проверьте «{address.value}»."
                address.value = address.source_value = address.source_excerpt = ""
                address.source_page = address.source_variant = address.source_start = address.source_end = None
                address.source_boxes = []
                address.omission_note = note
                address.warning = ""
                address.evidence_status = "omitted"
            kind.value = "" if note else "registration"
    return [row for row in rows if row.attr != "snils"], occurrence


def review_fields(task: Task) -> list[ReviewField]:
    return office_review_with_occurrence(task)[0]


def matches_source_case(task: Task, shown_number: str, expected: str | None = None, *, reviewed: bool = False) -> bool:
    recorded_case = (task.recognized or {}).get("case_number")
    if recorded_case is None:
        recorded_case = {}
    if not isinstance(recorded_case, dict):
        return False
    source_number = recorded_case.get("value")
    if source_number is not None and not isinstance(source_number, str):
        return False
    if not reviewed and source_number and recorded_case.get("warning"):
        return False
    source_number = normalize_case_number(source_number or "")
    if expected is not None and (not isinstance(expected, str) or normalize_case_number(expected) != source_number):
        return False
    return isinstance(shown_number, str) and normalize_case_number(shown_number) == source_number


def _matches_address_identifiers(source_fields: dict, supplied: dict[str, str]) -> bool:
    for key, value in supplied.items():
        field = source_fields.get(key)
        expected = field.get("value") if isinstance(field, dict) else None
        if not isinstance(expected, str) or digits(value) != digits(expected):
            return False
    return True


class BoundAddressConflict(ValueError):
    """An unchanged OCR address was submitted under a different identity."""


def _address_comparison_key(value: str) -> str:
    return " ".join(re.sub(r"[,.;]", " ", value.casefold()).split())


def assert_bound_address_matches(task: Task, values: dict[str, str]) -> None:
    """Do not save an unchanged suggestion under another case or identity."""
    address = _address_comparison_key(values.get("address", ""))
    if not address:
        return
    supplied = {"inn": values.get("inn", ""), "snils": source_snils(task)}
    matches_bound_address = False
    stored = (task.recognized or {}).get("_review_suggestions_v1") or []
    for suggestion in (*stored, *review_suggestions(task)):
        fields = suggestion.get("fields") if isinstance(suggestion, dict) else None
        evidence = fields.get("address") if isinstance(fields, dict) else None
        if not isinstance(evidence, dict) or not evidence.get("source_case_number"):
            continue
        original = evidence.get("value")
        if not isinstance(original, str) or _address_comparison_key(original) != address:
            continue
        matches_bound_address = True
        if (matches_source_case(task, values.get("case_number", ""), evidence["source_case_number"], reviewed=True)
                and _matches_address_identifiers(fields, supplied)):
            return
    if matches_bound_address:
        raise BoundAddressConflict(
            "Адрес из OCR относится к исходному делу и реквизитам. Проверьте адрес после их изменения."
        )


def partial_address_hint(task: Task, rows: list[ReviewField], occurrence: tuple[int, dict] | None) -> dict | None:
    """Display the address hint alongside its selected identity and evidenced page."""
    if occurrence is None:
        return None
    shown = {row.attr: row.value for row in rows}
    if shown.get("address") or any(row.omission_note for row in rows):
        return None
    if not matches_source_case(task, shown.get("case_number") or ""):
        return None
    attributes = occurrence[1].get("fields")
    address = attributes.get("address") if isinstance(attributes, dict) else None
    if not isinstance(address, dict) or address.get("review_only") is not True:
        return None
    shown.setdefault("snils", source_snils(task))
    for key in ("inn", "snils"):
        candidate = attributes.get(key)
        candidate_value = candidate.get("value") if isinstance(candidate, dict) else None
        if shown.get(key) and isinstance(candidate_value, str) and candidate_value:
            if digits(shown[key]) != digits(candidate_value):
                return None
    value = address.get("value")
    if not isinstance(value, str) or not value:
        return None
    page = address.get("source_page")
    boxes = address.get("source_boxes")
    if (type(page) is not int or page < 1 or not isinstance(boxes, list)
            or not any(isinstance(box, dict) and box.get("page") == page for box in boxes)):
        page = None
    return {"value": value, "page": page}


def _matching_disposition(task: Task, shown: dict[str, str]) -> dict | None:
    """Require one operative debtor matching the same case, full name and supplied INN."""
    if task.scenario != "person_card":
        return None
    candidates = [
        item for item in review_suggestions(task)
        if item.get("kind") == "operative_person" and item.get("role") == "debtor"
    ]
    if len(candidates) != 1:
        return None
    candidate = candidates[0]
    names = ("last_name", "first_name", "middle_name")
    if not shown.get("case_number") or not matches_source_case(task, shown["case_number"]):
        return None
    source = candidate["fields"]
    copyable = candidate["copyable_fields"]

    def comparable(attr: str, value: str) -> str:
        return digits(value) if attr == "inn" else " ".join(value.casefold().split())

    for attr in (*names, "inn", "address", "address_kind"):
        if attr in names and not shown.get(attr):
            return None
        if shown.get(attr) and (
            attr not in copyable or comparable(attr, shown[attr]) != comparable(attr, source[attr]["value"])
        ):
            return None
    return candidate


def disposition_review_requisites(task: Task, rows: list[ReviewField]) -> dict | None:
    """Offer an explicit office copy from one PDF occurrence for the person shown."""
    requisites = ("inn", "address")
    by_attr = {row.attr: row for row in rows}
    shown = {attr: row.value for attr, row in by_attr.items() if attr != "snils"}
    candidate = _matching_disposition(task, shown)
    if candidate is None:
        return None
    source = candidate["fields"]
    copyable = candidate["copyable_fields"]
    if (identifier := source_snils(task)) and not _matches_address_identifiers(source, {"snils": identifier}):
        return None
    updates = {
        attr: source[attr]["value"] for attr in requisites
        if attr in copyable and not shown[attr] and attr not in (task.values or {})
    }
    if "address" in updates and registration_note(updates["address"], source["address"].get("source_excerpt")):
        updates.pop("address")
    shown.pop("address_kind", None)
    if not updates:
        return None
    return {
        "expected": shown,
        "updates": updates,
        "labels": {attr: by_attr[attr].title for attr in updates},
        "page": (candidate.get("role_location") or {}).get("source_page"),
    }


def alternate_person_inn(task: Task, rows: list[ReviewField]) -> dict | None:
    """Expose an OCR INN for explicit employee copy, never merge occurrences."""
    if task.scenario != "person_card":
        return None
    by_attr = {row.attr: row for row in rows}
    if by_attr.get("inn") is None or by_attr["inn"].value:
        return None
    identity = tuple((by_attr.get(attr).value if by_attr.get(attr) else "").strip().casefold()
                     for attr in ("last_name", "first_name", "middle_name"))
    if not all(identity):
        return None
    candidates = []
    foreign_inn = False
    for suggestion in (task.recognized or {}).get("_review_suggestions_v1", []):
        if not isinstance(suggestion, dict) or suggestion.get("kind") != "application_person":
            continue
        if _has_foreign_role(suggestion):
            continue
        fields = suggestion.get("fields") or {}
        if not isinstance(fields, dict):
            continue
        inn = fields.get("inn") or {}
        value = inn.get("value") if isinstance(inn, dict) else None
        if not isinstance(value, str) or not value or not valid_inn(value) or len(value) != 12:
            continue
        name = tuple(str((fields.get(attr) or {}).get("value") or "").strip().casefold()
                     for attr in ("last_name", "first_name", "middle_name"))
        if name != identity:
            foreign_inn = True
            continue
        if "inn" not in (suggestion.get("copyable_fields") or []):
            continue
        if not isinstance(inn.get("source_variant"), int) or not isinstance(inn.get("source_start"), int):
            continue
        if not isinstance(inn.get("source_end"), int) or inn["source_start"] >= inn["source_end"]:
            continue
        candidates.append(inn)
    if foreign_inn or len({item["value"] for item in candidates}) != 1:
        return None
    return next((item for item in candidates if item.get("source_boxes")), candidates[0])


def summary(task: Task) -> str:
    """Return a participant name for the worklist, when one is available."""
    if task.scenario not in SCENARIOS:
        return ""
    card = card_of(task)
    fio = getattr(card, "fio", "")
    if fio:
        return fio
    for attr in ("legal_name", "debtor_name"):
        field = getattr(card, attr, None)
        if isinstance(field, Field) and field.value:
            return field.value
    return ""
