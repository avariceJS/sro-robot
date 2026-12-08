"""Synthetic review-only attributes in a caller-bounded person span."""

from __future__ import annotations

import unittest

from sro_robot.core.person_attributes import detect_person_attributes, join_wrapped_administrative_words
from sro_robot.core.validators import valid_inn, valid_snils


def _inn(stem: str = "7723456789") -> str:
    digits = [int(value) for value in stem]
    first = sum(a * b for a, b in zip(digits, (7, 2, 4, 10, 3, 5, 9, 4, 6, 8))) % 11 % 10
    second = sum(a * b for a, b in zip(digits + [first], (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8))) % 11 % 10
    value = stem + str(first) + str(second)
    assert valid_inn(value)
    return value


def _snils(number: str = "123456789") -> str:
    total = sum(int(digit) * (9 - index) for index, digit in enumerate(number))
    control = total if total < 100 else 0 if total in (100, 101) else total % 101
    if control in (100, 101):
        control = 0
    value = number + f"{control:02d}"
    assert valid_snils(value)
    return f"{number[:3]}-{number[3:6]}-{number[6:]} {control:02d}"


class PersonAttributeTests(unittest.TestCase):
    def test_unlabeled_valid_identifiers_and_address_have_exact_source_spans(self):
        inn, snils = _inn(), _snils()
        text = (
            "Иванов Иван Иванович\n"
            f"{inn}; {snils}; г. Москва, ул. Садовая, д. 7, кв. 1\n"
            "Заявитель: Петров Петр Петрович\n"
            f"{_inn('7700000001')}"
        )
        start = text.index("\n") + 1
        end = text.index("Заявитель")
        found = detect_person_attributes(text, start, end)
        self.assertEqual(found.inn, inn)
        self.assertEqual(found.snils, snils)
        self.assertEqual(found.address, "г. Москва, ул. Садовая, д. 7, кв. 1")
        self.assertIsNone(found.address_kind)
        self.assertFalse(found.address_partial)
        for value, location in ((inn, found.inn_location), (snils, found.snils_location), (found.address, found.address_location)):
            self.assertEqual(text[location[0]:location[1]], value)
        self.assertEqual(found.ambiguous_fields, ())

    def test_conflicting_values_are_withheld_independently(self):
        text = (
            f"{_inn()} {_inn('7700000001')}\n"
            f"{_snils()} {_snils('987654321')}\n"
            "г. Москва, ул. Садовая, д. 7; г. Тверь, ул. Лесная, д. 8"
        )
        found = detect_person_attributes(text, 0, len(text))
        self.assertIsNone(found.inn)
        self.assertIsNone(found.snils)
        self.assertIsNone(found.address)
        self.assertEqual(found.ambiguous_fields, ("inn", "snils", "address"))

    def test_organization_and_document_numbers_do_not_become_person_ids(self):
        text = (
            f"ООО Условное ИНН 7700000001; дело А40-{_inn()}/2026; "
            f"кадастровый номер {_inn()}; 77:{_inn()}; 12.10.2026; "
            "12345678901"
        )
        found = detect_person_attributes(text, 0, len(text))
        self.assertIsNone(found.inn)
        self.assertIsNone(found.snils)
        self.assertIsNone(found.address)

    def test_registered_compound_number_is_preserved_in_the_address(self):
        address = "Россия 123456, г. Учебный, Учебный край, ул. Синтетическая 12-84"
        for label in ("адрес регистрации ", "адрес регистрации: "):
            text = label + address + ")"
            found = detect_person_attributes(text, 0, len(text))
            self.assertEqual(found.address, address)
            self.assertEqual(found.address_kind, "registration")
            self.assertEqual(text[slice(*found.address_location)], address)
            self.assertFalse(found.address_partial)
        for text in (
            "адрес: " + address,
            "прежний адрес регистрации " + address,
            "не зарегистрирован по адресу " + address,
            "адрес регистрации " + address + " либо ул. Другая",
            "адрес регистрации г. Учебный, представитель должника, ул. Синтетическая 12-84",
            "адрес регистрации " + address.replace("12-84", "1234567-82"),
        ):
            result = detect_person_attributes(text, 0, len(text))
            self.assertTrue(not result.address or result.address_partial)

    def test_city_only_is_partial_and_kind_comes_only_from_label(self):
        for label, kind in (("Адрес: ", "actual"), ("Адрес регистрации: ", "registration")):
            with self.subTest(label=label):
                text = f"{label}г. Москва; место рождения: г. Тверь"
                found = detect_person_attributes(text, 0, len(text))
                self.assertEqual(found.address, "г. Москва")
                self.assertEqual(found.address_kind, kind)
                self.assertTrue(found.address_partial)
                self.assertEqual(text[slice(*found.address_location)], "г. Москва")
                self.assertEqual(found.birth_place, "г. Тверь")
        unlabeled = detect_person_attributes("г. Москва", 0, len("г. Москва"))
        self.assertIsNone(unlabeled.address)
        self.assertIsNone(unlabeled.address_kind)

    def test_wrapped_region_type_keeps_the_literal_full_registration_address(self):
        source = "Учебная Северная Республи-\nка, г. Учебный, ул. Макетная, д. 7, кв. 21"
        text = f"место рождения: г. Тверь, адрес регистрации: {source}, СНИЛС {_snils()}"
        found = detect_person_attributes(text, 0, len(text))
        self.assertEqual(found.address, source.replace("-\n", ""))
        self.assertEqual(found.address_kind, "registration")
        self.assertEqual(text[slice(*found.address_location)], source)
        self.assertEqual(found.birth_place, "г. Тверь")
        self.assertEqual(found.snils, _snils())
        for component in ("Респ. Рай-\nон", "Республика Рай-\nон", "ул. Рай-\nон"):
            self.assertEqual(join_wrapped_administrative_words(component), component)

    def test_invalid_context_span_is_rejected(self):
        with self.assertRaises(ValueError):
            detect_person_attributes("abc", 2, 4)

    def test_sentence_punctuation_after_inn_is_allowed(self):
        text = f"Иванов Иван Иванович, ИНН {_inn()}."
        found = detect_person_attributes(text, text.index("ИНН"), len(text))
        self.assertEqual(found.inn, _inn())
        self.assertEqual(text[slice(*found.inn_location)], _inn())

    def test_wrapped_numbered_prose_does_not_become_an_apartment(self):
        for separator in (".", ")", " .", ",", "\n"):
            text = (
                "Адрес: г. Учебный, ул. Макетная, д. 7, кв.\n"
                f"1{separator} Обязать заявителя представить документы."
            )
            with self.subTest(separator=separator):
                found = detect_person_attributes(text, 0, len(text))
                self.assertEqual(found.address, "г. Учебный, ул. Макетная, д. 7")
                self.assertTrue(found.address_partial)
                self.assertEqual(text[slice(*found.address_location)], found.address)

    def test_wrapped_number_before_next_field_and_inline_sentence_keep_apartment(self):
        for suffix in (f"кв.\n42\nИНН {_inn()}", f"кв.\n42, ИНН {_inn()}",
                       f"кв.\n42 ИНН {_inn()}", "кв. 42. Документ содержит описание дела."):
            text = f"Адрес: г. Учебный, ул. Макетная, д. 7, {suffix}"
            found = detect_person_attributes(text, 0, len(text))
            self.assertEqual(found.address, "г. Учебный, ул. Макетная, д. 7, кв. 42")
            self.assertFalse(found.address_partial)

    def test_compound_unit_numbers_keep_every_literal_segment_and_source(self):
        prefix = "г. Учебный, ул. Макетная, д. 7"
        for unit in ("42/2а", "42-2б", "42а/2б", "42/2B"):
            for marker in ("кв.", "корп.", "стр.", "пом."):
                with self.subTest(unit=unit, marker=marker):
                    address = f"{prefix}, {marker} {unit}"
                    text = f"Адрес регистрации: {address}; ИНН {_inn()}"
                    found = detect_person_attributes(text, 0, len(text))
                    self.assertEqual(found.address, address)
                    self.assertFalse(found.address_partial)
                    self.assertEqual(text[slice(*found.address_location)], address)
                    self.assertEqual(found.inn, _inn())

    def test_unsupported_unit_continuation_withholds_the_whole_unit(self):
        prefix = "г. Учебный, ул. Макетная, д. 7"
        for unit in ("42/AB", "42/2/3", "42/", "42аб", "42.1", "42–2",
                     "42\u20112", "42\u20102", "42\u22122", "42\u20442", "42\u22152"):
            with self.subTest(unit=unit):
                text = f"Адрес регистрации: {prefix}, кв. {unit}"
                found = detect_person_attributes(text, 0, len(text))
                self.assertEqual(found.address, prefix)
                self.assertTrue(found.address_partial)
                self.assertEqual(text[slice(*found.address_location)], prefix)

    def test_wrapped_compound_unit_keeps_existing_termination_guard(self):
        prefix = "г. Учебный, ул. Макетная, д. 7"
        for suffix, complete in ((f"\nИНН {_inn()}", True), ("", True),
                                 (". Обязать заявителя представить документы.", False)):
            with self.subTest(suffix=suffix):
                text = f"Адрес регистрации: {prefix}, кв.\n42/2а{suffix}"
                found = detect_person_attributes(text, 0, len(text))
                expected = prefix + ", кв. 42/2а" if complete else prefix
                self.assertEqual(found.address, expected)
                self.assertEqual(found.address_partial, not complete)

    def test_unfinished_unit_marker_is_not_a_complete_address(self):
        text = "Адрес: г. Учебный, ул. Макетная, д. 7, кв."
        found = detect_person_attributes(text, 0, len(text))
        self.assertEqual(found.address, "г. Учебный, ул. Макетная, д. 7")
        self.assertTrue(found.address_partial)

    def test_balanced_biography_keeps_wrapped_unit_but_unopened_list_does_not(self):
        for opening, has_unit in (("(дата рождения: 01.01.1980; ", True), ("", False)):
            text = f"{opening}Адрес: г. Учебный, ул. Макетная, д. 7, кв.\n42) о признании банкротом."
            found = detect_person_attributes(text, 0, len(text))
            self.assertEqual("кв. 42" in found.address, has_unit)

    def test_labeled_address_keeps_typed_administrative_prefix_and_source(self):
        for prefix in ("123456, Учебная область, ", "Республика Учебная, Макетный район, ",
                       "Россия, 123456 Учебная область, "):
            text = f"Адрес регистрации: {prefix}г. Учебный, ул. Макетная, д. 7, кв. 42"
            found = detect_person_attributes(text, 0, len(text))
            self.assertEqual(found.address, text.removeprefix("Адрес регистрации: "))
            self.assertEqual(text[slice(*found.address_location)], found.address)
            self.assertEqual(found.address_kind, "registration")

    def test_administrative_prefix_does_not_cross_prose_or_another_field(self):
        for prefix in ("Область спора неизвестна, ", "ИНН 772881234508, ", "место рождения: Учебная область, ",
                       "согласно справке Учебная область, ", "выписка суда Учебная область, ",
                       "Суд указал Учебная область, ", "СУД УКАЗАЛ УЧЕБНАЯ ОБЛАСТЬ, "):
            text = f"Адрес: {prefix}г. Учебный, ул. Макетная, д. 7"
            found = detect_person_attributes(text, 0, len(text))
            self.assertFalse(found.address and found.address.startswith(prefix))

    def test_birthplace_address_is_not_a_residential_address(self):
        for separator in (" ", "\n", "\n\n"):
            text = f"Место рождения: г. Учебный,{separator}ул. Ранняя, д. 1; ИНН {_inn()}"
            found = detect_person_attributes(text, 0, len(text))
            self.assertIsNone(found.address)
            self.assertIsNone(found.address_kind)
            self.assertEqual(found.birth_place, "г. Учебный")
            self.assertEqual(found.inn, _inn())

    def test_explicit_address_after_birthplace_keeps_its_own_field_and_source(self):
        text = (
            "Место рождения: г. Учебный, ул. Ранняя, д. 1; "
            "Адрес регистрации: г. Учебный, ул. Текущая, д. 2"
        )
        found = detect_person_attributes(text, 0, len(text))
        self.assertEqual(found.address, "г. Учебный, ул. Текущая, д. 2")
        self.assertEqual(found.address_kind, "registration")
        self.assertEqual(text[slice(*found.address_location)], found.address)

    def test_identifier_or_semicolon_ends_birthplace_before_an_unlabeled_address(self):
        for separator in (f"; ИНН {_inn()}; ", f" ИНН {_inn()} "):
            text = f"Место рождения: г. Учебный{separator}г. Макетный, ул. Текущая, д. 2"
            found = detect_person_attributes(text, 0, len(text))
            self.assertEqual(found.address, "г. Макетный, ул. Текущая, д. 2")
            self.assertIsNone(found.address_kind)


if __name__ == "__main__":
    unittest.main()
