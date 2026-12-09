"""Deterministic checks for core normalization and field extraction."""

from __future__ import annotations

import unittest
import unicodedata

from hypothesis import given, settings, strategies as st

from sro_robot.core.address import split_address
from sro_robot.core.extract import _petition_biographies, find_court, find_doc_date, parse
from sro_robot.core.models import Field, card_to_fields, confidence_at_least
from sro_robot.scenarios.person_card import PersonCardScenario
from sro_robot.core.validators import (
    normalize_case_number,
    digits,
    is_digit_presentation,
    valid_inn,
    valid_ogrn,
    valid_ogrnip,
    valid_snils,
)


class CoreNormalizationTests(unittest.TestCase):
    @settings(max_examples=300, derandomize=True, deadline=None)
    @given(value=st.floats(allow_nan=False, allow_infinity=False))
    def test_confidence_threshold_property_over_finite_float_domain(self, value: float) -> None:
        expected = 0.7 <= value <= 1.0
        self.assertEqual(confidence_at_least(value), expected)

    def test_confidence_requires_finite_value_in_unit_interval(self) -> None:
        for value, expected in (
            (0.7, True), (1.0, True), (0.69, False), (-0.1, False),
            (1.01, False), (float("inf"), False), (float("nan"), False),
            ("not-a-number", False), (True, False),
        ):
            with self.subTest(value=value):
                self.assertEqual(confidence_at_least(value), expected)

        self.assertTrue(Field("value", float("inf")).uncertain)

    @settings(max_examples=250, derandomize=True, deadline=None)
    @given(value=st.text(
        alphabet=st.characters(
            categories=("Nd",), exclude_characters="0123456789",
        ),
        min_size=1,
        max_size=40,
    ))
    def test_unicode_decimal_digits_normalize_to_ascii(self, value: str) -> None:
        self.assertEqual(
            digits(value),
            "".join(str(unicodedata.decimal(character)) for character in value),
        )

    def test_case_number_normalization_is_idempotent(self) -> None:
        for separator in ("-", "–", "—"):
            with self.subTest(separator=separator):
                normalized = normalize_case_number(f" № a41 {separator} 61776 / 2026 ")
                self.assertEqual(normalized, "А41-61776/2026")
                self.assertEqual(normalize_case_number(normalized), normalized)

    def test_inn_checksum_accepts_fictional_valid_value_and_rejects_changed_check_digit(self) -> None:
        self.assertTrue(valid_inn("772881234508"))
        self.assertFalse(valid_inn("772881234509"))

    @settings(max_examples=4, derandomize=True, deadline=None)
    @given(length=st.sampled_from((10, 12)))
    def test_all_zero_inn_is_rejected_for_each_supported_length(self, length: int) -> None:
        self.assertFalse(valid_inn("0" * length))

    def test_registry_identifiers_reject_all_zero_and_non_ip_ogrnip_type(self) -> None:
        self.assertFalse(valid_ogrn("0" * 13))
        # Check digit matches, but 2 is not a valid first digit for an OGRN.
        self.assertFalse(valid_ogrn("2027700132194"))
        self.assertTrue(valid_ogrn("5027700132191"))
        self.assertFalse(valid_ogrnip("0" * 15))
        # This number's last digit satisfies the OGRNIP checksum formula, but
        # FNS defines the first digit 3 as the individual-entrepreneur type.
        self.assertFalse(valid_ogrnip("119500100000007"))

    def test_digit_presentation_allows_only_digits_spaces_and_hyphens(self) -> None:
        self.assertTrue(is_digit_presentation("1 027-700 132195"))
        self.assertFalse(is_digit_presentation("1027X00132195"))
        self.assertFalse(is_digit_presentation("1027.001.32195"))

    def test_snils_rejects_invalid_length_and_zero_number(self) -> None:
        self.assertFalse(valid_snils("1234567890"))
        self.assertFalse(valid_snils("00000000000"))


class ExtractionTests(unittest.TestCase):
    def test_case_separator_does_not_split_the_readings_or_edit_evidence(self) -> None:
        raw = "Дело № А99—1234/2099"
        field = parse([raw, raw.replace("—", "-")]).case_number
        self.assertEqual(field.value, "А99-1234/2099")
        self.assertIsNone(field.warning)
        self.assertEqual(raw[field.source_start:field.source_end], "А99—1234/2099")
        disagree = parse([raw, raw.replace("1234", "1235")]).case_number
        self.assertIsNotNone(disagree.warning)

    def test_court_extraction_keeps_multiword_jurisdiction(self) -> None:
        cases = (
            ("Арбитражный суд города Москвы", "Арбитражный суд города Москвы"),
            ("Арбитражный суд г. Москвы", "Арбитражный суд г. Москвы"),
            (
                "Арбитражный суд города Санкт-Петербурга и Ленинградской области",
                "Арбитражный суд города Санкт-Петербурга и Ленинградской области",
            ),
            ("Арбитражный суд Республики Татарстан", "Арбитражный суд Республики Татарстан"),
            (
                "Арбитражный суд Северо-Кавказского округа",
                "Арбитражный суд Северо-Кавказского округа",
            ),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(find_court(text), expected)

    def test_court_extraction_stops_before_case_and_date_on_same_line(self) -> None:
        text = (
            "Арбитражный суд г. Москвы. РЕШЕНИЕ 14 октября 2026 года "
            "по делу А40-12345/2026"
        )

        self.assertEqual(find_court(text), "Арбитражный суд г. Москвы")

    def test_court_letter_case_keeps_literal_value_and_does_not_create_conflict(self) -> None:
        from sro_robot.core.entity_extract import parse_entity

        upper = "АРБИТРАЖНЫЙ СУД УЧЕБНОЙ ОБЛАСТИ"
        title = "Арбитражный суд Учебной области"
        first = "РЕШЕНИЕ\n" + upper + "\n"
        second = "РЕШЕНИЕ\n" + title + "\n"
        for parser in (parse, parse_entity):
            with self.subTest(parser=parser.__name__):
                for readings in ([first + title], [first, second]):
                    field = parser(readings).court
                    self.assertEqual(field.value, upper)
                    self.assertIsNone(field.warning)
                    self.assertEqual(field.source_variant, 0)
                    self.assertEqual(readings[0][field.source_start:field.source_end], upper)
                for other in ("РЕШЕНИЕ\n", second.replace("Учебной", "Другой")):
                    self.assertIsNotNone(parser([first, other]).court.warning)

    def test_conflicting_court_mentions_require_manual_review(self) -> None:
        text = (
            "РЕШЕНИЕ\nАрбитражный суд г. Москвы\n"
            "Дело передано для рассмотрения в Арбитражный суд Московской области."
        )

        card = parse([text])

        self.assertEqual(card.court.value, "Арбитражный суд г. Москвы")
        self.assertIn("расходится", card.court.warning)
        self.assertEqual(card.court.source_variant, 0)
        self.assertEqual(text[card.court.source_start:card.court.source_end], card.court.value)

    def test_court_field_keeps_source_span_and_excerpt(self) -> None:
        text = "ОПРЕДЕЛЕНИЕ\nАрбитражный суд г. Москвы. РЕШЕНИЕ от 14 октября 2026 года"

        field = parse([text]).court

        self.assertEqual(field.source_variant, 0)
        self.assertEqual(text[field.source_start:field.source_end], field.value)
        self.assertIn(field.value, field.source_excerpt)

    def test_document_metadata_fields_keep_their_ocr_source_spans(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026.\n"
            "Должник: Иванов Иван Иванович"
        )

        card = parse([text, text])

        for field in (card.doc_type, card.doc_date, card.case_number):
            with self.subTest(field=field.value):
                self.assertEqual(field.source_variant, 0)
                self.assertLess(field.source_start, field.source_end)
        self.assertEqual(text[card.doc_type.source_start:card.doc_type.source_end], "ОПРЕДЕЛЕНИЕ")
        self.assertEqual(text[card.case_number.source_start:card.case_number.source_end], "А41-61776/2026")
        self.assertEqual(text[card.doc_date.source_start:card.doc_date.source_end], "14 августа 2026")

    def test_repeated_same_court_mention_does_not_add_conflict_warning(self) -> None:
        text = (
            "Арбитражный суд города Москвы. РЕШЕНИЕ. "
            "Дело рассматривается Арбитражный суд города Москвы."
        )

        self.assertIsNone(parse([text]).court.warning)

    def test_document_date_comes_from_header(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года\n"
            "УСТАНОВИЛ: Заседание назначено на 22 сентября 2026 года"
        )

        self.assertEqual(find_doc_date(text), "14.08.2026")

    def test_document_date_keeps_the_quoted_day_from_the_caption(self) -> None:
        text = "ОПРЕДЕЛЕНИЕ\nДело № А99-123/2099\n«14» АВГУСТА 2099 г.\nУСТАНОВИЛ:\n"
        card = parse([text])
        self.assertEqual(card.doc_date.value, "14.08.2099")
        self.assertEqual(text[card.doc_date.source_start:card.doc_date.source_end], "«14» АВГУСТА 2099")
        self.assertIsNone(card.doc_date.warning)

    def test_quoted_day_cannot_establish_a_date_in_a_quote_or_across_pages(self) -> None:
        text = "ОПРЕДЕЛЕНИЕ\nДело № А99-123/2099\n«14» августа 2099 г."
        for altered in (
            "«" + text + "»",
            text.replace("» августа", "»\fавгуста"),
            text.replace("«14»", "«14"),
            "Первая страница\f" + text,
            "В другом деле суд указал:\n" + text,
            text.replace("«14»", "В другом деле суд указал:\n«14»"),
        ):
            card = parse([altered])
            self.assertTrue(not card.doc_date.value or card.doc_date.warning)

    def test_decision_date_prefers_the_caption_date_to_an_announcement_subtitle(self) -> None:
        text = (
            "Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
            "(резолютивная часть объявлена 24.11.2099 г.)\n\n"
            "г. Учебный             Дело № А99-433/2099\n"
            "                       25 ноября 2099 года\n"
            "Арбитражный суд, рассмотрев заявление гражданина.\nУСТАНОВИЛ:\n"
        )
        card = parse([text])
        self.assertEqual(card.doc_date.value, "25.11.2099")
        self.assertIsNone(card.doc_date.warning)
        self.assertEqual(text[card.doc_date.source_start:card.doc_date.source_end], "25 ноября 2099")
        compact = text.replace("24.11.2099 г.", "24.11.2099г.").replace("25 ноября 2099 года", "«25» ноября 2099г.")
        compact_card = parse([compact])
        self.assertEqual(compact_card.doc_date.value, "25.11.2099")
        self.assertIsNone(compact_card.doc_date.warning)
        self.assertEqual(compact[compact_card.doc_date.source_start:compact_card.doc_date.source_end],
                         "«25» ноября 2099")
        for changed in (
            text.replace("25 ноября", "23 ноября"),
            text.replace("влена 24", "влена 27"),
            text.replace("25 ноября", "\f25 ноября"),
            text.replace("РЕШЕНИЕ", "ОПРЕДЕЛЕНИЕ"),
            text.replace("рассмотрев", "не рассматривая"),
            text.replace("резолютивная часть", "предыдущее решение"),
            "В другом деле суд указал:\n" + text,
            "Первая страница\f" + text,
        ):
            self.assertTrue(parse([changed]).doc_date.warning)

    def test_date_of_a_previously_cited_act_requires_review(self) -> None:
        text = (
            "РЕШЕНИЕ. Ранее принятое решение от 14 августа 2025 года упомянуто в споре. "
            + "Текст обстоятельств без указания даты самого акта. " * 6
            + "УСТАНОВИЛ: Иванов обратился в суд."
        )

        card = parse([text])
        self.assertEqual(card.doc_date.value, "14.08.2025")
        self.assertIn("неоднозначна", card.doc_date.warning)

    def test_determination_caption_date_is_distinct_from_dates_in_the_reasoning(self) -> None:
        court = "Арбитражный суд Учебной области\n"
        case = "Дело № А99-123/2099\n"
        title = "ОПРЕДЕЛЕНИЕ\n"
        stamp = "«7» ноября 2099"
        body = (
            "Арбитражный суд Учебной области в составе судьи.\n"
            "Ранее по тому же делу вынесено определение от 06.08.2099.\n"
        )
        text = f"{court}{case}{title}{stamp} года\n{body}"
        for source in (
            text,
            f"{court}{title}{case}{stamp} года\n{body}",
            f"{court}{title}г. Учебный {stamp} года {case}{body}",
            text.replace(f"{stamp} года", f"{stamp} года г. Учебный"),
        ):
            field = parse([source]).doc_date
            self.assertEqual(field.value, "07.11.2099")
            self.assertIsNone(field.warning)
            self.assertEqual(source[field.source_start:field.source_end], stamp)
        for source in (
            text.replace(f"{stamp} года\n", f"{stamp} года\n08.11.2099\n"),
            text.replace(case, case + "Дело № А99-124/2099\n"),
            text.replace(case, "В жалобе цитируется " + case.lower()),
            text.replace(case, case.rstrip() + " из предыдущего определения\n"),
            text.replace(case, ""),
            text.replace(stamp, "«7» ноября 2098"),
            text.replace(stamp, f"Дата рождения {stamp}"),
            text.replace(stamp, f"г. Сведения из жалобы {stamp}"),
            text.replace(stamp, "Дата обжалуемого определения\n" + stamp),
            text.replace(f"{stamp} года", f"{stamp} года — дата вступления в законную силу"),
            text.replace(title, "Предыдущее решение приведено ниже.\n" + title),
            "Выписка из определения:\n" + text,
            "Обжалуемое определение:\n" + text,
            text.replace(title, title + "РЕШЕНИЕ\n"),
            text + "\f" + text.replace(stamp, "«8» ноября 2099"),
            "«\n" + text + "»",
            text.replace(body, "Первая страница\f" + body),
        ):
            with self.subTest(source=source):
                self.assertIsNotNone(parse([source]).doc_date.warning)

    def test_determination_keeps_printed_date_when_earlier_operative_part_was_announced(self) -> None:
        title = 'Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
        case = 'г. Учебный Дело № А99-123/2099-18-Б/4\n'
        issue = '7 ноября 2099'
        announcement = 'Резолютивная часть оглашена 05.11.2099'
        body = 'Арбитражный суд Учебной области в составе судьи.\nРассмотрев заявление.\n'
        source = title + case + issue + ' года\n' + announcement + '\n' + body
        field = parse([source]).doc_date
        self.assertEqual(field.value, '07.11.2099')
        self.assertEqual(source[field.source_start:field.source_end], issue)
        self.assertIsNone(field.warning)
        joint = title + issue + ' года ' + case.replace('г. Учебный ', '') + announcement + '\n' + body
        self.assertIsNone(parse([joint]).doc_date.warning)
        for altered in (
            source.replace(announcement, 'Ранее вынесено определение от 05.11.2099'),
            source.replace(announcement, 'Резолютивная часть определения оглашена 08.11.2099'),
            source.replace('05.11.2099', '05.11.1999'),
            source.replace(announcement, '«\n' + announcement + '\n»'),
            source.replace(announcement, 'Суд приводит содержание приложенного судебного акта:\n' + announcement),
            source.replace(announcement, announcement + '\nДата вступления: 05.11.2099'),
            source.replace('-18-Б/4', ' согласно предыдущему определению'),
        ):
            with self.subTest(altered=altered):
                self.assertIsNotNone(parse([altered]).doc_date.warning)

    def test_opening_subtitle_roles_do_not_make_a_joint_docket_and_act_date_ambiguous(self) -> None:
        title = 'Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
        subject = ('о принятии заявления должника о признании себя несостоятельным (банкротом),\n'
                   'о подготовке дела к судебному разбирательству и назначении судебного заседания\n'
                   'по рассмотрению обоснованности заявления заявителя\n')
        metadata = '«7» ноября 2099 года    Дело № А99-123/2099\n'
        body = ('Арбитражный суд Учебной области в составе судьи.\n'
                'Ранее по тому же делу вынесено определение от 06.08.2099.\n')
        for subtitle in (subject + '\nс. Учебное\n',
                         'о принятии к производству заявления кредитора\n'):
            source = title + subtitle + metadata + body
            with self.subTest(subtitle=subtitle):
                field = parse([source]).doc_date
                self.assertEqual(field.value, '07.11.2099')
                self.assertEqual(source[field.source_start:field.source_end], '«7» ноября 2099')
                self.assertIsNone(field.warning)

        for reference in (subject + 'Кредитор просил принять заявление.\n',
                          subject.replace('о подготовке', 'в предыдущем определении указано о подготовке'),
                          '«\n' + subject + '»\n',
                          subject + 'Дата рождения: 15.05.1980\n'):
            with self.subTest(reference=reference):
                self.assertIsNotNone(parse([title + reference + metadata + body]).doc_date.warning)
        separated_case = metadata.replace('    Дело', '\nДело')
        self.assertIsNotNone(parse([title + subject + separated_case + body]).doc_date.warning)
        for reported in ('К апелляционной жалобе приложена копия определения:\n',
                         'В апелляционной жалобе заявитель указал следующее:\n'):
            with self.subTest(reported=reported):
                source = reported + title + subject + metadata + body
                self.assertIsNotNone(parse([source]).doc_date.warning)

    def test_explicit_decision_caption_pair_uses_full_text_date_and_span(self) -> None:
        for announced in ('оглашена', 'объявлена'):
            for column in ('', '«25» ноября 2099 года    '):
                with self.subTest(announced=announced, column=column):
                    text = (f'РЕШЕНИЕ\n{column}Дело № А99-123/2099\n'
                            f'Резолютивная часть решения {announced} 24 ноября 2099 года.\n'
                            'Полный текст решения изготовлен 25.11.2099.\n'
                            'Рассмотрев заявление гражданина.\nУСТАНОВИЛ:\n')
                    card = parse([text, text])
                    self.assertEqual(card.doc_date.value, '25.11.2099')
                    self.assertIsNone(card.doc_date.warning)
                    self.assertEqual(text[card.doc_date.source_start:card.doc_date.source_end], '25.11.2099')

    def test_supervision_order_requires_its_announced_and_repeated_issue_dates(self) -> None:
        text = (
            'Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
            'о признании требований заявителя обоснованными и введении наблюдения\n'
            'в отношении юридического лица, об утверждении временного управляющего\n'
            'город Учебный\n25 ноября 2099 года Дело № А99-123/2099\n'
            'Резолютивная часть определения объявлена 24.11.2099.\n'
            'Полный текст определения изготовлен 25.11.2099.\n'
            'Арбитражный суд Учебной области в составе судьи.\n'
            'Рассмотрев заявление, УСТАНОВИЛ:\n\f'
        )
        card = parse([text])
        self.assertEqual(card.doc_date.value, '25.11.2099')
        self.assertEqual(card.doc_date.source, 'act_caption_date')
        self.assertIsNone(card.doc_date.warning)
        self.assertEqual(text[card.doc_date.source_start:card.doc_date.source_end], '25 ноября 2099')
        for unsafe in (
            text.replace('изготовлен 25.11.', 'изготовлен 26.11.'),
            text.replace('объявлена 24.11.', 'объявлена 26.11.'),
            text.replace('Полный текст определения', 'Выдержка из другого определения'),
            text.replace('город Учебный', 'Дополнительная дата 21.11.2099'),
            'Приобщена копия судебного акта.\n' + text,
        ):
            with self.subTest(unsafe=unsafe):
                self.assertIsNotNone(parse([unsafe]).doc_date.warning)

    def test_unqualified_decision_date_pair_does_not_displace_uncertain_first_date(self) -> None:
        raw = ('РЕШЕНИЕ\nДело № А99-123/2099\n'
               'Резолютивная часть решения оглашена 24.11.2099.\n'
               'Полный текст решения изготовлен 25.11.2099.\n'
               'Рассмотрев заявление гражданина.\nУСТАНОВИЛ:\n')
        for altered in (
            raw.replace('РЕШЕНИЕ\n', 'ОПРЕДЕЛЕНИЕ\n'),
            raw.replace('изготовлен 25.11.2099.', 'изготовлен 25.11.2099 согласно материалам.'),
            raw.replace('Полный текст', 'Промежуточные сведения.\nПолный текст'),
            raw.replace('Рассмотрев', 'Полный текст решения изготовлен 26.11.2099.\nРассмотрев'),
            raw.replace('Дело №', '«24» ноября 2099 года    Дело №'),
        ):
            with self.subTest(altered=altered):
                card = parse([altered])
                self.assertEqual(card.doc_date.value, '24.11.2099')
                self.assertIsNotNone(card.doc_date.warning)

    def test_header_date_order_is_independent_of_numeric_or_written_format(self) -> None:
        for header, reference, expected, source in (
            ("03.11.2099", "15 октября 2098", "03.11.2099", "03.11.2099"),
            ("3 ноября 2099", "15.10.2098", "03.11.2099", "3 ноября 2099"),
            ("03/11/2099", "15 октября 2098", "03.11.2099", "03/11/2099"),
        ):
            with self.subTest(header=header):
                text = f"ОПРЕДЕЛЕНИЕ\n{header}\nРанее принятое определение от {reference} упомянуто в деле."
                field = parse([text]).doc_date
                self.assertEqual(field.value, expected)
                self.assertEqual(text[field.source_start:field.source_end], source)
                self.assertIn("неоднозначна", field.warning)

    def test_contact_date_before_heading_does_not_displace_existing_uncertain_date(self) -> None:
        text = (
            "Контактная информация 01.01.2090\nОПРЕДЕЛЕНИЕ\n"
            "Заявитель: Иванов Иван Иванович\n3 ноября 2099 года"
        )
        field = parse([text]).doc_date
        self.assertEqual(field.value, "03.11.2099")
        self.assertIn("неоднозначна", field.warning)

    def test_equal_contact_and_caption_dates_keep_caption_provenance(self) -> None:
        text = (
            "Контакт: 03.11.2099\nОПРЕДЕЛЕНИЕ\n03.11.2099\n"
            "Должник: Иванов Иван Иванович"
        )
        field = parse([text]).doc_date
        self.assertEqual(field.value, "03.11.2099")
        self.assertEqual(field.source_start, text.rindex("03.11.2099"))
        self.assertEqual(text[field.source_start:field.source_end], field.value)
        self.assertIn("неоднозначна", field.warning)

    def test_document_type_uses_earliest_act_heading_before_later_citations(self) -> None:
        cases = (
            (
                "РЕШЕНИЕ\nпо делу А99-123/2099. Ранее вынесенное ОПРЕДЕЛЕНИЕ "
                "обжаловалось в ПОСТАНОВЛЕНИИ.",
                "решение",
            ),
            (
                "ПОСТАНОВЛЕНИЕ\nпроверяет решение суда и определение первой инстанции.",
                "постановление",
            ),
            (
                "ОПРЕДЕЛЕНИЕ\nпо делу А99-456/2099. Суд сослался на прежнее РЕШЕНИЕ.",
                "определение",
            ),
        )

        for text, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(parse([text]).doc_type.value, expected)

    def test_case_and_act_date_collisions_require_review(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года по делу № А41-61776/2026. "
            "Заявитель родился 01.01.1980; упомянуто дело № А40-12345/2025. "
            "Должник: Иванов Иван Иванович, ИНН 772881234508"
        )
        card = parse([text])
        self.assertIsNotNone(card.case_number.warning)
        self.assertIsNotNone(card.doc_date.warning)

    def test_date_without_act_heading_is_not_auto_evidence(self) -> None:
        card = parse([
            "Заявитель родился 01.01.1980. Дело № А41-61776/2026. "
            "Должник: Иванов Иван Иванович, ИНН 772881234508"
        ])
        self.assertEqual(card.doc_date.value, "01.01.1980")
        self.assertIsNotNone(card.doc_date.warning)

    def test_birth_date_near_act_heading_is_not_auto_evidence(self) -> None:
        card = parse([
            "ОПРЕДЕЛЕНИЕ. Заявитель Иванов Иван Иванович, дата рождения 01.01.1980. "
            "Должник: Петров Петр Петрович, ИНН 772881234508"
        ])
        self.assertEqual(card.doc_date.value, "01.01.1980")
        self.assertIsNotNone(card.doc_date.warning)

    def test_unambiguous_act_heading_date_needs_no_warning(self) -> None:
        card = parse([
            "ОПРЕДЕЛЕНИЕ 14 августа 2026 года. Дело № А41-61776/2026. "
            "Должник: Иванов Иван Иванович, ИНН 772881234508"
        ])
        self.assertEqual(card.doc_date.value, "14.08.2026")
        self.assertIsNone(card.doc_date.warning)
        self.assertIsNone(card.case_number.warning)

    def test_unlabeled_application_is_not_a_debtor_role(self) -> None:
        text = "Суд рассмотрев заявление Бурцева Егора Анатольевича установил следующее"

        self.assertIsNone(parse([text]).fio_raw.value)

    def test_application_identity_is_suggested_for_review_without_debtor_role(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ 1 января 2099 года, дело № А99-12345/2099. "
            "Рассмотрев заявление гражданки Макетовой (Синтетической) Анны Петровны, "
            "ИНН 772881234508, СНИЛС 112-233-445 95, "
            "адрес регистрации: 123456, вымышленный город, улица Учебная, дом 7, "
            "суд установил обстоятельства дела."
        )

        card = parse([text, text])

        self.assertFalse(card.fio_raw.value)
        self.assertFalse(card.last_name.value)
        self.assertFalse(card.inn.value)
        self.assertFalse(card.address.value)
        self.assertEqual(len(card.review_suggestions), 1)
        suggestion = card.review_suggestions[0]
        self.assertEqual(suggestion["kind"], "application_person")
        self.assertIn("связь с должником", suggestion["warning"])
        self.assertEqual(suggestion["fields"]["last_name"]["value"], "Макетова")
        self.assertEqual(suggestion["fields"]["first_name"]["value"], "Анна")
        self.assertEqual(suggestion["fields"]["middle_name"]["value"], "Петровна")
        self.assertEqual(suggestion["fields"]["inn"]["value"], "772881234508")
        self.assertEqual(suggestion["fields"]["snils"]["value"], "112-233-445 95")
        self.assertEqual(suggestion["fields"]["address"]["value"], "123456, вымышленный город, улица Учебная, дом 7")
        for item in suggestion["fields"].values():
            with self.subTest(field=item["value"][:3]):
                self.assertIsNotNone(item["source_variant"])
                self.assertIsNotNone(item["source_start"])
                self.assertIsNotNone(item["source_end"])
                self.assertTrue(item["source_excerpt"])
        self.assertNotIn("_review_suggestions_v1", card_to_fields(card))

    def test_hearing_application_keeps_labeled_person_details_for_review(self) -> None:
        text = (
            "Рассмотрев в открытом судебном заседании без участия представителей\n"
            "сторон, заявление Макетовой Анны Петровны (01.01.1980 г.р., место\n"
            "рождения: Учебноград Вымышленной ССР, адрес проживания: 123456, "
            "г. Учебный, ул. Тестовая, д. 7, кв. 1, ИНН 772881234508, "
            "СНИЛС 112-233-445 95) о признании ее несостоятельной (банкротом)."
        )
        card = parse([text])
        self.assertFalse(card.fio_raw.value)
        self.assertEqual(len(card.review_suggestions), 1)
        fields = card.review_suggestions[0]["fields"]
        self.assertEqual(fields["last_name"]["value"], "Макетова")
        self.assertEqual(fields["inn"]["value"], "772881234508")
        self.assertEqual(fields["snils"]["value"], "112-233-445 95")
        self.assertIn("кв. 1", fields["address"]["value"])

    def test_hearing_candidate_still_stops_before_another_person(self) -> None:
        text = (
            "Рассмотрев в закрытом судебном заседании заявление Макетовой Анны Петровны, "
            "место рождения: Учебноград Вымышленной ССР, "
            "Другов Иван Петрович, ИНН 772881234508, СНИЛС 112-233-445 95."
        )
        card = parse([text])
        self.assertEqual(len(card.review_suggestions), 1)
        fields = card.review_suggestions[0]["fields"]
        self.assertNotIn("inn", fields)
        self.assertNotIn("snils", fields)

    def test_application_review_suggestion_does_not_use_document_wide_identifiers(self) -> None:
        text = (
            "Рассмотрев заявление гражданки Макетовой Анны Петровны, "
            "суд установил обстоятельства. "
            "Позднее упомянуты ИНН 772881234508 и адрес регистрации: "
            "123456, вымышленный город, улица Учебная, дом 7."
        )

        card = parse([text])

        self.assertFalse(card.fio_raw.value)
        self.assertIsNone(card.inn.value)
        self.assertIsNone(card.address.value)
        suggestion = card.review_suggestions[0]
        self.assertEqual(suggestion["fields"]["fio"]["value"], "Макетовой Анны Петровны")
        self.assertNotIn("inn", suggestion["fields"])
        self.assertNotIn("address", suggestion["fields"])

    def test_insolvency_case_heading_produces_a_separate_review_candidate(self) -> None:
        text = (
            "Дело о несостоятельности (банкротстве) Макетовой Анны Петровны, "
            "дата рождения: 01.02.1980, место рождения: вымышленное село, "
            "ИНН 772881234508, "
            "СНИЛС 112-233-445 95, адрес регистрации: "
            "123456, вымышленный город, улица Учебная, дом 7."
        )

        card = parse([text, text])

        self.assertFalse(card.fio_raw.value)
        self.assertFalse(card.inn.value)
        self.assertEqual(len(card.review_suggestions), 1)
        fields = card.review_suggestions[0]["fields"]
        self.assertEqual(fields["fio"]["value"], "Макетовой Анны Петровны")
        self.assertEqual(fields["birth_date"]["value"], "01.02.1980")
        self.assertEqual(fields["birth_place"]["value"], "вымышленное село")
        self.assertEqual(fields["inn"]["value"], "772881234508")
        self.assertEqual(fields["snils"]["value"], "112-233-445 95")
        self.assertEqual(fields["address"]["value"], "123456, вымышленный город, улица Учебная, дом 7")

    def test_dative_registration_requires_a_closed_owned_review_biography(self) -> None:
        case = "А99-1512/2099"
        literal = "Учебная Северная Республи-\nка, г. Учебный, ул. Садовая, д. 7, кв. 21"
        biography = (" (12.01.1980 года рождения, место рождения: г. Тверь, по адресу регистрации: "
                     f"{literal}, СНИЛС: 123-456-789 64, ИНН: 772881234508)")
        expected = literal.replace("-\n", "")
        prefix = (f"Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\nДело № {case}\n"
                  "Установил:\nПоступило заявление гражданина Иванова Ивана Ивановича")
        suffix = " о признании его несостоятельным (банкротом)."
        act = prefix + biography + suffix
        (without_case,) = _petition_biographies(act)
        self.assertIsNone(without_case.address)
        (with_case,) = _petition_biographies(act, confirmed_case=case)
        self.assertEqual((with_case.address, with_case.address_kind), (expected, "registration"))
        self.assertEqual(act[slice(*with_case.address_location)], literal)
        self.assertEqual(with_case.address_case_number, case)
        wrapped_caption = act.replace("Установил:\nПоступило ",
                                      "О признании его не-\nсостоятельным (банкротом),\nУстановил:\n"
                                      "14 января 2099 года в Арбитражный суд Учебной области по-\nступило ", 1)
        (wrapped_candidate,) = _petition_biographies(wrapped_caption, confirmed_case=case)
        self.assertEqual(wrapped_candidate.address, expected)
        uncommon_name = wrapped_caption.replace("Иванова Ивана Ивановича", "Макетенко Ивана Ивановича")
        (uncommon_candidate,) = _petition_biographies(uncommon_name, confirmed_case=case)
        self.assertEqual(uncommon_candidate.normalized_name, ("Макетенко", "Иван", "Иванович"))
        self.assertEqual(uncommon_candidate.address, expected)
        for unsafe in (
            act.replace("по адресу", "не зарегистрирован по адресу"),
            act.replace("по адресу", "копия: «по адресу").replace("кв. 21", "кв. 21»"),
            act.replace("ИНН: 772881234508", "ИНН: 123456789012"),
            act.replace("признании его", "признании другого гражданина"),
            act.replace("его несостоятельным", "её несостоятельной"),
            act.replace("Поступило ", "Не поступило "),
            act.replace("Дело №", "В другом деле №"),
            act.replace("Поступило ", "В апелляционной жалобе заявитель указал следующее.\nПоступило "),
            act.replace("Поступило ", "Суд приводит содержание ранее поданного заявления.\nПоступило "),
            act.replace("ОПРЕДЕЛЕНИЕ\n", "ОПРЕДЕЛЕНИЕ\nОПРЕДЕЛЕНИЕ\n"),
            act.replace("Учебная Северная", "Петров Петр"),
            act.replace("г. Тверь,", "г. Тверь Петров Петр,"),
            act.replace("772881234508)", "772881234508, по адресу регистрации: г. Тверь)"),
            act.replace("772881234508)", "772881234508, адрес регистрации: г. Тверь)"),
        ):
            self.assertFalse(any(person.address for person in _petition_biographies(unsafe, confirmed_case=case)))
        for prefix in ("как указано в материалах: «суд направлял корреспонденцию ", "не зарегистрирована "):
            card = parse([f"Должник: Иванова Анна Сергеевна, ИНН 772881234508, {prefix}"
                          f"по адресу регистрации: {literal}"])
            self.assertFalse(card.address.value)
            self.assertFalse(card.address_kind.value)

    def test_explicit_debtor_alias_binds_a_closed_caption_biography_for_review(self) -> None:
        case = "А99-1512/2099"
        address = "Учебная Республика, г. Учебный, ул. Садовая, д. 27"
        act = (
            f"Арбитражный суд Учебной Республики\nОПРЕДЕЛЕНИЕ\n"
            f"г. Учебный Дело № {case}\n25 ноября 2099 года\n"
            "Ознакомившись с заявлением Ивановой (Образцовой) Анны Петровны "
            "(12.01.1980 года рождения, место рождения: пос. Остров Северный Учебного района, "
            f"место регистрации: {address}, ИНН 772881234508, СНИЛС 123-456-789 64) "
            "(далее — Должник) о признании её несостоятельной (банкротом),\n"
            "установил: заявление соответствует требованиям.\n"
            "ОПРЕДЕЛИЛ:\nЗаявление принять к производству.\n"
        )
        card = parse([act])
        self.assertFalse(card.last_name.value)
        self.assertFalse(card.address.value)
        (suggestion,) = card.review_suggestions
        fields = suggestion["fields"]
        self.assertEqual(fields["last_name"]["value"], "Иванова")
        self.assertEqual(fields["address"]["value"], address)
        self.assertEqual(fields["address"]["source_case_number"], case)
        self.assertEqual(fields["address_kind"]["value"], "registration")
        self.assertEqual(fields["inn"]["value"], "772881234508")
        self.assertIn("snils", suggestion["copyable_fields"])
        self.assertEqual(act[fields["address"]["source_start"]:fields["address"]["source_end"]], address)
        for unsafe in (
            act.replace("далее — Должник", "далее — Кредитор"),
            act.replace("её несостоятельной", "его несостоятельным"),
            act.replace("г. Учебный Дело №", "В другом деле №"),
            act.replace("Ознакомившись ", "Как следует из апелляционной жалобы, ознакомившись "),
            act.replace("Остров Северный Учебного района", "Остров Северный Петров Пётр"),
            act.replace("Остров Северный Учебного района", "Остров Северный Чжоу Вэй Цзюнь"),
            act.replace("ИНН 772881234508", "ИНН 123456789012"),
            act.replace("Заявление принять к производству.", "Заявление возвратить."),
            act + "Заявление оставить без движения.\n",
            act.replace("заявление соответствует требованиям", "заявление подано кредитором"),
            act.replace("заявление соответствует требованиям", "заявление подано в интересах иного лица"),
            act.replace("ОПРЕДЕЛИЛ:", "Должник: Петров Пётр Петрович.\n"
                        "Должник: Макетов Иван Иванович.\nОПРЕДЕЛИЛ:"),
            act.replace("ОПРЕДЕЛЕНИЕ\n", f"РЕШЕНИЕ\nДело № {case}\nОПРЕДЕЛЕНИЕ\n"),
        ):
            self.assertFalse(any(
                item["fields"].get("address", {}).get("source_case_number")
                for item in parse([unsafe]).review_suggestions
            ))

    def test_direct_own_filing_finding_binds_an_implicit_caption_subject_for_review(self) -> None:
        address = "123456, Учебная Республика, г. Учебный, ул. Садовая, д. 27, кв. 6"
        act = (
            "Арбитражный суд Учебной Республики\nОПРЕДЕЛЕНИЕ\n"
            "г. Учебный Дело № А99-1512/2099\n25 ноября 2099 года\n"
            "Ознакомившись с заявлением Иванова Ивана Ивановича (12.01.1980 года рождения, "
            "уроженца г.Учебный\nУчебная Республика, зарегистрированного по адресу: "
            f"{address}, ИНН 772881234508, СНИЛС 123-456-789-\n64) "
            "о признании несостоятельным (банкротом),\n"
            "установил: заявление подано с соблюдением требований статей 6, 33, 213.3, 213.4 "
            "Федерального закона «О несостоятельности (банкротстве)».\n"
            "ОПРЕДЕЛИЛ:\nЗаявление принять к рассмотрению.\n"
        )
        card = parse([act])
        self.assertFalse(card.last_name.value)
        self.assertFalse(card.address.value)
        (suggestion,) = card.review_suggestions
        fields = suggestion["fields"]
        self.assertEqual(fields["last_name"]["value"], "Иванов")
        self.assertEqual(fields["address"]["value"], address)
        self.assertEqual(fields["address_kind"]["value"], "registration")
        self.assertEqual(fields["address"]["source_case_number"], "А99-1512/2099")
        self.assertIn("snils", suggestion["copyable_fields"])
        for unsafe in (
            act.replace("213.4", "213.5"),
            act.replace("213.4", "213.4, 213.5"),
            act.replace("заявление подано с соблюдением", "кредитор указал, что заявление подано с соблюдением"),
            act.replace("Учебный\nУчебная Республика, зарегистрированного", "Чжоу Вэй Цзюнь, зарегистрированного"),
            act.replace("о признании несостоятельным", "о признании несостоятельной"),
            act.replace("зарегистрированного", "зарегистрированной"),
            act.replace("зарегистрированного", "реквизиты его отца, зарегистрированного"),
            act.replace("зарегистрированного", "адрес по месту регистрации: г. Другой, зарегистрированного"),
            act.replace("64) ", "64, адрес по месту регистрации: г. Другой) "),
            act.replace("64) ", "64, зарегистрированного по адресу: г. Другой) "),
            act.replace("(банкротстве)».", "(банкротстве)», если подано самим должником."),
            act.replace("(банкротстве)».", "(банкротстве)», как полагает заявитель."),
            act.replace("ОПРЕДЕЛИЛ:", "Установил: рассматривается иное заявление.\nОПРЕДЕЛИЛ:"),
        ):
            self.assertFalse(any(
                item["fields"].get("address", {}).get("source_case_number")
                for item in parse([unsafe]).review_suggestions
            ))
        with_procedure = act.replace("(банкротстве)».", "(банкротстве)», статей 125, 126 АПК РФ.")
        self.assertTrue(any("address" in item["copyable_fields"] for item in parse([with_procedure]).review_suggestions))

    def test_review_candidate_keeps_birth_date_and_partial_registration_address_as_review_only(self) -> None:
        text = (
            "Рассмотрев заявление гражданки Макетовой (Синтетической) Анны Петровны "
            "(21.08.1993 г.р.), ИНН 772881234508, адрес регистрации: "
            "вымышленный город, улица Учебная, место рождения: вымышленный край."
        )

        card = parse([text])
        fields = card.review_suggestions[0]["fields"]

        self.assertEqual(fields["birth_date"]["value"], "21.08.1993")
        self.assertEqual(fields["address"]["value"], "вымышленный город, улица Учебная")
        self.assertEqual(fields["address_kind"]["value"], "registration")
        self.assertNotIn("address", card.review_suggestions[0]["copyable_fields"])
        self.assertNotIn("address_kind", card.review_suggestions[0]["copyable_fields"])
        self.assertIsNone(card.address.value)
        self.assertEqual(card.fio_raw.source, "role_ambiguous")
        self.assertTrue(card.fio_raw.warning)

    def test_unlabeled_parenthesized_date_is_not_birth_date_candidate(self) -> None:
        for suffix in ("поступило в суд", "гражданин подал документы"):
            with self.subTest(suffix=suffix):
                card = parse([f"Рассмотрев заявление гражданки Макетовой Анны Петровны (14.10.2099 {suffix})."])
                fields = card.review_suggestions[0]["fields"]

                self.assertNotIn("birth_date", fields)

    def test_oversized_candidate_name_is_rejected_before_normalization(self) -> None:
        long_name = "А" + "а" * 1200
        card = parse([f"Рассмотрев заявление гражданки {long_name} Анны Петровны."])

        self.assertEqual(card.review_suggestions, [])
        self.assertFalse(card.fio_raw.value)
        self.assertEqual(card.fio_raw.source, "role_ambiguous")

    def test_repeated_same_name_anchors_do_not_merge_identifiers_or_addresses(self) -> None:
        text = (
            "Рассмотрев заявление гражданки Макетовой Анны Петровны, ИНН 772881234508. "
            "Позже, рассмотрев заявление гражданки Макетовой Анны Петровны, "
            "адрес регистрации: вымышленный город, улица Учебная, дом 8."
        )

        card = parse([text])
        suggestions = card.review_suggestions

        self.assertEqual(len(suggestions), 2)
        fields = [item["fields"] for item in suggestions]
        self.assertTrue(any("inn" in item and "address" not in item for item in fields))
        self.assertTrue(any("address" in item and "inn" not in item for item in fields))
        self.assertEqual(card.fio_raw.source, "role_ambiguous")
        self.assertTrue(card.fio_raw.warning)

    def test_application_candidate_stays_review_only_when_debtor_role_is_ambiguous(self) -> None:
        text = (
            "Рассмотрев заявление гражданки Макетовой Анны Петровны. "
            "Должник: Иванова Анна Сергеевна; должник Петров Петр Петрович."
        )

        card = parse([text])

        self.assertIsNone(card.fio_raw.value)
        self.assertEqual(card.fio_raw.source, "role_ambiguous")
        self.assertTrue(card.review_suggestions)

    def test_parser_handles_previous_surname_in_parentheses(self) -> None:
        text = "Должник Сидоровой (Петровой) Анны Сергеевны дата рождения: 01.02.1980"

        self.assertEqual(parse([text]).fio_raw.value, "Сидоровой Анны Сергеевны")

    def test_parser_matches_capitalized_debtor_label_without_loosening_name_shape(self) -> None:
        capitalized = parse(["Должник: Ладоберегова Анна Петровна"])
        lowercase = parse(["ДОЛЖНИК: ладоберегова анна петровна"])
        self.assertEqual(capitalized.fio_raw.value, "Ладоберегова Анна Петровна")
        self.assertIsNone(lowercase.fio_raw.value)

    def test_explicit_nominative_female_surname_is_not_masculinized(self) -> None:
        for surname in ("Иванова", "Ладоберегова"):
            with self.subTest(surname=surname):
                card = parse([f"Должник: {surname} Анна Петровна"])
                self.assertEqual(card.last_name.value, surname)
                self.assertEqual(card.first_name.value, "Анна")
                self.assertIsNone(card.last_name.warning)

    def test_debtor_label_with_oblique_name_requires_morphology_review(self) -> None:
        card = parse(["Должник: Сидоровой Анны Сергеевны, ИНН 772881234508"])
        self.assertEqual(card.fio_raw.source, "debtor_role:v1")
        self.assertEqual(card.fio, "Сидорова Анна Сергеевна")
        for field in (card.last_name, card.first_name, card.middle_name):
            self.assertIsNotNone(field.warning)

    def test_male_genitive_surname_after_debtor_label_requires_review(self) -> None:
        card = parse(["Должник: Петрова Петр Петрович, ИНН 772881234508"])
        self.assertEqual(card.fio, "Петров Пётр Петрович")
        self.assertIsNotNone(card.last_name.warning)

    def test_debtor_identity_wins_over_applicant_mentioned_earlier(self) -> None:
        text = (
            "Рассмотрев заявление Петровой Марии Ивановны. "
            "Заявитель Петрова Мария Ивановна. "
            "Должник: Сидоров Алексей Петрович, ИНН 772881234508"
        )
        card = parse([text])
        self.assertEqual(card.fio_raw.value, "Сидоров Алексей Петрович")
        self.assertEqual(card.inn.value, "772881234508")

    def test_does_not_use_applicant_identity_or_inn_when_debtor_is_not_a_person(self) -> None:
        text = (
            "Заявитель Петрова Мария Ивановна, ИНН 772881234508. "
            "Должник: ООО Ромашка"
        )
        card = parse([text])
        self.assertIsNone(card.fio_raw.value)
        self.assertIsNone(card.inn.value)

    def test_does_not_treat_debtor_representative_as_the_debtor(self) -> None:
        for text in (
            "Заявитель Петрова Мария Ивановна. Представитель должника: Сидоров Алексей Петрович",
            "Представитель гражданина-должника: Иванов Иван Иванович",
        ):
            with self.subTest(text=text):
                card = parse([text])
                self.assertIsNone(card.fio_raw.value)
                self.assertNotEqual(card.fio_raw.source, "debtor_role:v1")

    def test_ambiguous_debtor_people_are_left_for_employee_review(self) -> None:
        text = "Должник: Сидоров Алексей Петрович; должник Иванова Анна Сергеевна"
        card = parse([text])
        self.assertIsNone(card.fio_raw.value)
        self.assertEqual(card.fio_raw.source, "role_ambiguous")

    def test_parser_after_citizen_reference_skips_grammatical_prefix(self) -> None:
        cases = (
            ("В отношении гражданки Ивановой Анны Сергеевны введена процедура",
             "Ивановой Анны Сергеевны"),
            ("Должник: гражданка Иванова Анна Сергеевна, дата рождения 01.01.1980",
             "Иванова Анна Сергеевна"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(parse([text]).fio_raw.value, expected)

    def test_self_bankruptcy_application_has_explicit_debtor_role(self) -> None:
        text = "Суд рассмотрел заявление Бурцева Егора Анатольевича о признании себя банкротом"
        card = parse([text])
        self.assertEqual(card.fio_raw.value, "Бурцева Егора Анатольевича")
        self.assertEqual(card.fio_raw.source, "debtor_role:v1")

    def test_competing_party_fields_never_fill_debtor_card(self) -> None:
        text = (
            "Заявитель: Иванова Анна Сергеевна, СНИЛС 112-233-445 95, "
            "адрес регистрации: 123456, г. Примерск, ул. Тестовая, д. 7. "
            "Должник: Петров Петр Петрович, ИНН 772881234508. "
            "Кредитора Сидорова Мария Ивановна, ИНН 500100732259, "
            "СНИЛС 123-456-789 64, адрес регистрации: 654321, г. Тестоград."
        )
        card = parse([text, text])
        self.assertEqual(card.fio_raw.value, "Петров Петр Петрович")
        self.assertEqual(card.fio_raw.source, "debtor_role:v1")
        self.assertEqual(card.inn.value, "772881234508")
        self.assertEqual(card.inn.source, "debtor_role:v1")
        self.assertIsNone(card.snils.value)
        self.assertIsNone(card.address.value)

    def test_scoped_debtor_identifiers_and_address_keep_role_marker(self) -> None:
        text = (
            "Должника: Иванова Анна Сергеевна, ИНН 772881234508, "
            "СНИЛС 112-233-445 95, адрес регистрации: 123456, г. Примерск, ул. Макетная, д. 7\n\n"
            "Заявителя: Петров Петр Петрович, ИНН 500100732259"
        )
        card = parse([text])
        self.assertEqual(card.fio_raw.value, "Иванова Анна Сергеевна")
        self.assertEqual(card.snils.value, "112-233-445 95")
        self.assertEqual(card.address.value, "123456, г. Примерск, ул. Макетная, д. 7")
        for field in (card.fio_raw, card.inn, card.snils, card.address):
            self.assertEqual(field.source, "debtor_role:v1")
            self.assertIsNone(field.warning)

    def test_scoped_address_stops_at_end_of_line_after_house(self) -> None:
        text = (
            "ОПРЕДЕЛЕНИЕ\n1 января 2099 года\nДело № А99-900001/2099\n"
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508\n"
            "Адрес регистрации: 101000, вымышленный город Макетный, улица Учебная, дом 1\n"
            "Документ сформирован для проверки. Следующее предложение не является адресом."
        )
        card = parse([text])
        self.assertEqual(
            card.address.value,
            "101000, вымышленный город Макетный, улица Учебная, дом 1",
        )
        self.assertEqual(card.address.source, "debtor_role:v1")
        self.assertIsNone(card.address.warning)

    def test_scoped_address_consumes_the_compound_label_without_guessing_a_type(self) -> None:
        address = "123456, г. Примерск, ул. Макетная, д. 7"
        for label, kind in (("адрес регистрации (проживания)", None),
                            ("адрес регистрации (\nпроживания)", None),
                            ("адрес проживания", "actual"), ("адрес регистрации", "registration")):
            with self.subTest(label=label):
                card = parse([f"Должник: Иванова Анна Сергеевна, ИНН 772881234508, {label}: {address}"])
                self.assertEqual(card.address.value, address)
                self.assertEqual(card.address_kind.value, kind)

    def test_scoped_address_stops_before_same_line_prose_and_keeps_room(self) -> None:
        text = (
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508, "
            "адрес регистрации: 123456, г. Примерск, ул. Макетная, д. 7, кв. 42. "
            "Документ содержит описание дела."
        )
        self.assertEqual(
            parse([text]).address.value,
            "123456, г. Примерск, ул. Макетная, д. 7, кв. 42",
        )

    def test_compound_address_units_keep_full_literal_value_and_source(self) -> None:
        prefix = "г. Учебный, ул. Макетная, д. 7"
        for unit in ("42/2а", "42-2б", "42а/2б", "42/2B"):
            for layout in (f"кв. {unit}", f"\nкв. {unit}", f"кв.\n{unit}"):
                with self.subTest(unit=unit, layout=layout):
                    text = (f"Должник: Иванов Иван Иванович\nАдрес регистрации: {prefix}, {layout}\n"
                            "СНИЛС 112-233-445 95")
                    card = parse([text])
                    self.assertEqual(card.address.value, f"{prefix}, кв. {unit}")
                    self.assertEqual(card.address.source, "debtor_role:v1")
                    self.assertIsNone(card.address.warning)
                    self.assertEqual(" ".join(text[card.address.source_start:card.address.source_end].split()),
                                     card.address.value)
                    self.assertEqual(card.snils.value, "112-233-445 95")

    def test_unsupported_unit_continuations_retain_partial_review_hold(self) -> None:
        prefix = "г. Учебный, ул. Макетная, д. 7"
        for unit in ("42/AB", "42/2/3", "42/", "42аб", "42.1", "42–2",
                     "42\u20112", "42\u20102", "42\u22122", "42\u20442", "42\u22152"):
            for layout in (f"кв. {unit}", f"\nкв. {unit}", f"кв.\n{unit}"):
                with self.subTest(unit=unit, layout=layout):
                    text = f"Должник: Иванов Иван Иванович\nАдрес регистрации: {prefix}, {layout}"
                    card = parse([text])
                    self.assertEqual(card.address.value, prefix)
                    self.assertEqual(card.address.source, "role_partial")
                    self.assertIsNotNone(card.address.warning)
                    self.assertEqual(text[card.address.source_start:card.address.source_end], prefix)
                    for suggestion in card.review_suggestions:
                        if "address" in suggestion["fields"]:
                            self.assertNotIn("address", suggestion["copyable_fields"])

    def test_wrapped_compound_unit_closing_biography_stays_review_only(self) -> None:
        prefix = "г. Учебный, ул. Макетная, д. 7"
        text = ("Рассмотрев заявление Макетова Ивана Ивановича (01.01.1980 г.р., "
                f"адрес регистрации: {prefix}, кв.\n42/2а) о признании банкротом.")
        card = parse([text])
        addresses = [item["fields"]["address"] for item in card.review_suggestions if "address" in item["fields"]]
        self.assertEqual(len(addresses), 1)
        self.assertEqual(addresses[0]["value"], f"{prefix}, кв. 42/2а")
        self.assertTrue(text[addresses[0]["source_start"]:addresses[0]["source_end"]].endswith("кв.\n42/2а"))
        self.assertIsNone(card.address.value)

    def test_scoped_multiline_address_keeps_house_and_room(self) -> None:
        text = (
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508\n"
            "Адрес регистрации: 123456, г. Примерск,\n"
            "ул. Макетная, д. 7,\nкв. 42\n"
            "Документ содержит описание дела."
        )
        card = parse([text])
        self.assertEqual(card.address.value, "123456, г. Примерск, ул. Макетная, д. 7, кв. 42")
        self.assertIsNone(card.address.warning)

    def test_review_address_keeps_wrapped_apartment_closing_biography(self) -> None:
        text = (
            "Рассмотрев заявление Макетова Ивана Ивановича (01.01.1980 г.р., "
            "адрес регистрации: 123456, г. Примерск, ул. Макетная, д. 7, кв.\n"
            "1) о признании его несостоятельным (банкротом)."
        )
        card = parse([text])
        addresses = [item["fields"]["address"] for item in card.review_suggestions if "address" in item["fields"]]
        self.assertEqual(len(addresses), 1)
        self.assertEqual(addresses[0]["value"], "123456, г. Примерск, ул. Макетная, д. 7, кв. 1")
        self.assertTrue(text[addresses[0]["source_start"]:addresses[0]["source_end"]].endswith("кв.\n1"))
        self.assertIsNone(card.address.value, "review suggestion must not become an authoritative debtor address")

    def test_isolated_wrapped_apartment_before_field_keeps_exact_source(self) -> None:
        for unit in ("кв.\n42", "\nкв.\n42"):
            text = (
                "Должник: Иванов Иван Иванович\n"
                f"Адрес регистрации: г. Учебный, ул. Макетная, д. 7, {unit}\n"
                "СНИЛС 112-233-445 95"
            )
            with self.subTest(unit=unit):
                card = parse([text])
                self.assertEqual(card.address.value, "г. Учебный, ул. Макетная, д. 7, кв. 42")
                self.assertIsNone(card.address.warning)
                self.assertEqual(card.address.source, "debtor_role:v1")
                self.assertTrue(text[card.address.source_start:card.address.source_end].endswith("кв.\n42"))
                self.assertEqual(card.snils.value, "112-233-445 95")

    def test_incomplete_wrapped_unit_holds_card_and_keeps_review_prefix(self) -> None:
        for unit in ("кв.\n1. Обязать заявителя представить документы.", "\nкв.", "кв. неразборчиво"):
            text = (
                "Должник: Иванов Иван Иванович\n"
                f"Адрес регистрации: г. Учебный, ул. Макетная, д. 7, {unit}"
            )
            with self.subTest(unit=unit):
                card = parse([text])
                self.assertEqual(card.address.value, "г. Учебный, ул. Макетная, д. 7")
                self.assertIsNotNone(card.address.warning)
                self.assertEqual(card.address.source, "role_partial")
                self.assertEqual(text[card.address.source_start:card.address.source_end], card.address.value)
                for item in card.review_suggestions:
                    if "address" in item["fields"]:
                        self.assertNotIn("address", item["copyable_fields"])
                        self.assertNotIn("кв. 1", item["fields"]["address"]["value"])

    def test_review_address_does_not_take_numbered_item_without_biography(self) -> None:
        text = (
            "Рассмотрев заявление Макетова Ивана Ивановича, "
            "адрес регистрации: 123456, г. Примерск, ул. Макетная, д. 7, кв.\n"
            "1) о признании его несостоятельным (банкротом)."
        )
        card = parse([text])
        addresses = [item["fields"]["address"] for item in card.review_suggestions if "address" in item["fields"]]
        self.assertTrue(addresses)
        self.assertTrue(all("кв. 1" not in item["value"] for item in addresses))

    def test_equal_birthplace_and_address_keep_address_label_provenance(self) -> None:
        address = "г. Учебный, ул. Макетная, д. 7"
        for prefix in ("Должник: Иванов Иван Иванович, ", "Рассмотрев заявление Макетова Ивана Ивановича ("):
            # A repeated caption supplies a new bound occurrence on page 2.
            # An unlabeled field alone cannot inherit the identity across pages.
            for separator in ("; ", ";\f" + prefix):
                text = f"{prefix}место рождения: {address}{separator}адрес регистрации: {address}) о признании банкротом."
                card = parse([text])
                fields = [card.address] if card.address.value else [
                    item["fields"]["address"] for item in card.review_suggestions if "address" in item["fields"]
                ]
                self.assertTrue(fields)
                for field in fields:
                    start = field.source_start if isinstance(field, Field) else field["source_start"]
                    self.assertEqual(start, text.rindex(address))
                    if isinstance(field, Field) and "\f" in text:
                        from sro_robot.core.ocr import OcrBudget
                        from sro_robot.core.extract import _retain_ocr_review_gate
                        self.assertEqual(field.source_page, 2)
                        budget = OcrBudget()
                        budget.text_layer_pages.add(1)
                        budget.ocr_pages.add(2)
                        _retain_ocr_review_gate(card, budget)
                        self.assertTrue(card.address.warning)
                        self.assertNotEqual(card.address.source, "debtor_role:v1")

    def test_staff_copyability_only_names_present_fields(self) -> None:
        card = parse(["Рассмотрев заявление Макетова Ивана Ивановича о признании банкротом."])
        self.assertTrue(card.review_suggestions)
        for item in card.review_suggestions:
            self.assertLessEqual(set(item["copyable_fields"]), item["fields"].keys())

    def test_birthplace_keeps_person_hint_without_creating_a_residential_address(self) -> None:
        card = parse(["Иванов Иван Иванович; место рождения: г. Учебный, ул. Ранняя, д. 1"])
        self.assertIsNone(card.fio_raw.value)
        self.assertIsNone(card.address.value)
        self.assertTrue(card.review_suggestions)
        fields = card.review_suggestions[0]["fields"]
        self.assertEqual(fields["fio"]["value"], "Иванов Иван Иванович")
        self.assertEqual(fields["birth_place"]["value"], "г. Учебный")
        self.assertNotIn("address", fields)
        self.assertTrue(card.review_suggestions[0]["warning"])

    def test_scoped_address_without_clear_house_boundary_requires_review(self) -> None:
        text = (
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508\n"
            "Адрес регистрации: 123456, г. Примерск, ул. Макетная,\n"
            "Документ содержит дом 99 и иные сведения."
        )
        card = parse([text])
        self.assertIsNone(card.address.value)
        self.assertIsNotNone(card.address.warning)

    def test_conflicting_ocr_debtor_identities_fail_closed(self) -> None:
        first = "Должник: Иванова Анна Сергеевна, ИНН 772881234508"
        second = "Должник: Петров Петр Петрович, ИНН 500100732259"
        card = parse([first, second])
        for field in (card.fio_raw, card.inn, card.snils, card.address):
            self.assertIsNone(field.value)
            self.assertIsNotNone(field.warning)

    def test_conflicting_ocr_identifier_does_not_splice_person_fields(self) -> None:
        first = "Должник: Иванова Анна Сергеевна, ИНН 772881234508"
        second = "Должник: Иванова Анна Сергеевна, ИНН 500100732259"
        card = parse([first, second])
        self.assertEqual(card.fio_raw.source, "debtor_role:v1")
        self.assertIsNone(card.inn.value)
        self.assertIsNotNone(card.inn.warning)

    def test_one_valid_inn_survives_damaged_ocr_only_as_review_suggestion(self) -> None:
        valid = "Должник: Иванова Анна Сергеевна, ИНН 772881234508"
        damaged = "Должник: Иванова Анна Сергеевна, ИНН 7728812345089"
        card = parse([valid, valid, valid, damaged])

        self.assertEqual(card.inn.value, "772881234508")
        self.assertEqual(card.inn.source, "role_partial")
        self.assertIsNotNone(card.inn.warning)

    def test_multiple_valid_inns_never_collapse_to_a_single_suggestion(self) -> None:
        first = "Должник: Иванова Анна Сергеевна, ИНН 772881234508"
        second = "Должник: Иванова Анна Сергеевна, ИНН 500100732259"
        damaged = "Должник: Иванова Анна Сергеевна, ИНН 7728812345089"
        card = parse([first, first, second, damaged])

        self.assertIsNone(card.inn.value)
        self.assertEqual(card.inn.source, "role_ambiguous")
        self.assertIsNotNone(card.inn.warning)

    def test_inn_absent_from_all_debtor_sections_stays_empty(self) -> None:
        card = parse([
            "ОПРЕДЕЛЕНИЕ 14 октября 2099 года\nДело № А99-12345/2099\n"
            "Заявитель: Петров Петр Петрович, ИНН 500100732259\n"
            "Должник: Иванова Анна Сергеевна"
        ])

        self.assertIsNone(card.inn.value)

    @given(
        surname=st.sampled_from(("Петров", "Сидоров", "Макетова", "Вымышленная")),
        first=st.sampled_from(("Петр", "Егор", "Лидия", "Ольга")),
        middle=st.sampled_from(("Петрович", "Алексеевич", "Ивановна", "Сергеевна")),
        applicant_inn=st.sampled_from(("500100732259", "781108041773")),
        applicant_first=st.booleans(),
    )
    def test_applicant_fields_never_replace_debtor_when_party_order_changes(
        self, surname, first, middle, applicant_inn, applicant_first
    ) -> None:
        applicant = f"Заявитель: {surname} {first} {middle}, ИНН {applicant_inn}"
        debtor = "Должник: Иванова Анна Сергеевна, ИНН 772881234508"
        parties = (applicant, debtor) if applicant_first else (debtor, applicant)
        card = parse([". ".join(parties)])

        self.assertEqual(card.fio, "Иванова Анна Сергеевна")
        self.assertEqual(card.inn.value, "772881234508")

    def test_blank_line_field_continuation_needs_direct_ocr_corroboration(self) -> None:
        inline = "Должник: Иванова Анна Сергеевна, ИНН 772881234508"
        split = "Должник: Иванова Анна Сергеевна\n\nИНН 772881234508"
        card = parse([inline, split])
        self.assertEqual(card.inn.value, "772881234508")
        self.assertEqual(card.inn.source, "debtor_role:v1")
        self.assertIsNone(card.inn.warning)

        uncorroborated = parse([split, split])
        self.assertEqual(uncorroborated.inn.value, "772881234508")
        self.assertEqual(uncorroborated.inn.source, "role_partial")
        self.assertIsNotNone(uncorroborated.inn.warning)

    def test_blank_line_continuation_never_crosses_new_applicant_or_representative(self) -> None:
        for later in (
            "Заявитель: Петров Петр Петрович, ИНН 772881234508",
            "Представитель должника: Петров Петр Петрович, ИНН 772881234508",
        ):
            with self.subTest(later=later.split(":")[0]):
                card = parse(["Должник: Иванова Анна Сергеевна\n\n" + later])
                self.assertEqual(card.fio_raw.value, "Иванова Анна Сергеевна")
                self.assertIsNone(card.inn.value)

    def test_blank_line_continuation_stops_at_unlabeled_other_person(self) -> None:
        card = parse([
            "Должник: Иванова Анна Сергеевна\n\n"
            "Петров Петр Петрович\nИНН 772881234508"
        ])
        self.assertEqual(card.fio_raw.value, "Иванова Анна Сергеевна")
        self.assertIsNone(card.inn.value)

        same_line = parse([
            "Должник: Иванова Анна Сергеевна\n\n"
            "ИНН 772881234508, Петров Петр Петрович"
        ])
        self.assertIsNone(same_line.fio_raw.value)
        self.assertIsNone(same_line.inn.value)

        bare_identifier = parse([
            "Должник: Иванова Анна Сергеевна\n\n772881234508"
        ])
        self.assertIsNone(bare_identifier.inn.value)

    def test_genuine_ocr_absence_remains_partial_after_blank_line_fix(self) -> None:
        card = parse([
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508",
            "Должник: Иванова Анна Сергеевна",
        ])
        self.assertEqual(card.inn.value, "772881234508")
        self.assertEqual(card.inn.source, "role_partial")
        self.assertIsNotNone(card.inn.warning)

    def test_blank_line_identifier_conflict_remains_review_only(self) -> None:
        card = parse([
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508",
            "Должник: Иванова Анна Сергеевна\n\nИНН 500100732259",
        ])
        self.assertIsNone(card.inn.value)
        self.assertEqual(card.inn.source, "role_ambiguous")

    def test_mentioned_but_undelimited_address_after_blank_requires_review(self) -> None:
        card = parse([
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508\n\n"
            "Адрес регистрации: 123456, город Примерск"
        ])
        self.assertIsNone(card.address.value)
        self.assertEqual(card.address.source, "role_ambiguous")
        self.assertIsNotNone(card.address.warning)

    def test_valid_address_after_blank_needs_direct_ocr_corroboration(self) -> None:
        address = "Адрес регистрации: 123456, г. Примерск, ул. Макетная, д. 7"
        card = parse([
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508, " + address,
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508\n\n" + address,
        ])
        self.assertEqual(card.address.value, "123456, г. Примерск, ул. Макетная, д. 7")
        self.assertEqual(card.address.source, "debtor_role:v1")
        self.assertEqual(card.address_kind.value, "registration")

    def test_ocr_wrapped_city_fragment_and_street_remain_one_address(self) -> None:
        for separator in ("\n", "\n\n"):
            with self.subTest(separator=repr(separator)):
                card = parse([
                    "Должник: Иванова Анна Сергеевна, ИНН 772881234508\n\n"
                    "Адрес регистрации: 101000, вымышленный город Макетны"
                    + separator + "й, улица Учебная, дом 1"
                ])
                self.assertEqual(
                    card.address.value,
                    "101000, вымышленный город Макетный, улица Учебная, дом 1",
                )
                self.assertEqual(card.address.source, "role_partial")
                self.assertIsNotNone(card.address.warning)

    def test_ocr_wrapped_address_does_not_absorb_prose_or_other_person(self) -> None:
        prose = parse([
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508\n\n"
            "Адрес регистрации: 101000, вымышленный город Макетны\n"
            "Документ содержит улицу Учебную и дом 1"
        ])
        self.assertIsNone(prose.address.value)
        self.assertIsNotNone(prose.address.warning)

        other_person = parse([
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508\n\n"
            "Адрес регистрации: 101000, вымышленный город Макетны\n"
            "й, улица Петров Петр Петрович, дом 1"
        ])
        self.assertIsNone(other_person.fio_raw.value)
        self.assertIsNone(other_person.address.value)

    def test_unlabeled_ocr_variant_prevents_auto_role_marker(self) -> None:
        card = parse([
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508",
            "Заявитель: Иванова Анна Сергеевна, ИНН 772881234508",
        ])
        self.assertEqual(card.fio_raw.value, "Иванова Анна Сергеевна")
        self.assertEqual(card.fio_raw.source, "role_partial")
        self.assertIsNotNone(card.fio_raw.warning)
        self.assertEqual(card.inn.source, "role_partial")
        self.assertIsNotNone(card.inn.warning)

    def test_sole_proprietor_and_multiple_debtors_require_review(self) -> None:
        for text in (
            "Должник: ИП Иванова Анна Сергеевна, ИНН 772881234508",
            "Должник: Иванова Анна Сергеевна; должник Петров Петр Петрович",
        ):
            with self.subTest(text=text):
                card = parse([text])
                self.assertIsNone(card.fio_raw.value)
                self.assertIsNotNone(card.fio_raw.warning)

    def test_unlabeled_second_person_inside_debtor_section_requires_review(self) -> None:
        text = (
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508; "
            "Петров Петр Петрович, СНИЛС 112-233-445 95"
        )
        card = parse([text])
        self.assertIsNone(card.fio_raw.value)
        self.assertIsNone(card.snils.value)
        self.assertIsNotNone(card.fio_raw.warning)

    def test_review_fields_omit_birth_date_and_birth_place(self) -> None:
        attrs = [spec.attr for spec in PersonCardScenario.fields]
        titles = [spec.title for spec in PersonCardScenario.fields]

        self.assertNotIn("birth_date", attrs)
        self.assertNotIn("birth_place", attrs)
        self.assertNotIn("Дата рождения", titles)
        self.assertNotIn("Место рождения", titles)

        card = parse([
            "Должник Сидоровой Анны Сергеевны, дата рождения: 01.02.1980, "
            "место рождения: г. Синтетический, адрес регистрации: 123456, "
            "Тестовая область, г. Примерск, ул. Макетная, д. 7"
        ])
        self.assertFalse(hasattr(card, "birth_date"))
        self.assertFalse(hasattr(card, "birth_place"))
        self.assertEqual(card.address.value, "123456, Тестовая область, г. Примерск, ул. Макетная, д. 7")

    def test_registration_address_ends_before_birth_place(self) -> None:
        text = (
            "адрес регистрации: 123456, Тестовая область, г. Примерск, ул. Макетная, д. 7, "
            "место рождения: г. Синтетический"
        )

        card = parse([
            "Должник: Иванова Анна Сергеевна, ИНН 772881234508, " + text,
        ])
        self.assertEqual(card.address.value, "123456, Тестовая область, г. Примерск, ул. Макетная, д. 7")
        self.assertEqual(card.address_kind.value, "registration")

    def test_address_parts_keep_index_city_street_building_and_room(self) -> None:
        address = "123456, Северная область, г. Тестоград, ул. Примерная, д. 8, кв. 42"

        self.assertEqual(
            split_address(address),
            {
                "index": "123456",
                "area": "Северная область",
                "city": "г. Тестоград",
                "street": "ул. Примерная",
                "build": "д. 8",
                "room": "кв. 42",
            },
        )


if __name__ == "__main__":
    unittest.main()
