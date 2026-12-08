from __future__ import annotations

import unittest
import json
from hypothesis import given, settings, strategies as st
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from sro_robot.core.entity_extract import EntityDebtorCard, detect_entity_kind, parse_entity
from sro_robot.core.appointment_extract import appointment_task_proposal, extract_appointment_fields
from sro_robot.core.extract import parse_file, parse_variants_for_review
from sro_robot.core.models import DebtorCard
from sro_robot.core.validators import valid_inn, valid_ogrn, valid_ogrnip


def make_inn(prefix: str, length: int) -> str:
    """Create a checksum-valid synthetic identifier for parser tests."""
    weights10 = (2, 4, 10, 3, 5, 9, 4, 6, 8)
    weights11 = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
    weights12 = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
    stem = prefix.ljust(length - (2 if length == 12 else 1), "1")[:length - (2 if length == 12 else 1)]
    digits = [int(digit) for digit in stem]
    first = sum(a * b for a, b in zip(digits, weights10)) % 11 % 10
    if length == 10:
        value = stem + str(first)
    else:
        second = sum(a * b for a, b in zip(digits + [first], weights12)) % 11 % 10
        # Recompute the first control digit with the 12-digit INN weights.
        first12 = sum(a * b for a, b in zip(digits, weights11)) % 11 % 10
        second = sum(a * b for a, b in zip(digits + [first12], weights12)) % 11 % 10
        value = stem + str(first12) + str(second)
    assert valid_inn(value)
    return value


class EntityExtractionTests(unittest.TestCase):
    def test_supervision_order_recovers_company_ids_from_the_corresponding_caption(self):
        inn = make_inn("9988", 10)
        ogrn = "1999900000010"
        company = 'общества с ограниченной ответственностью «Учебный причал»'
        ids = f'(ИНН {inn}, ОГРН {ogrn})'
        caption = (
            'Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
            'о признании требований заявителя обоснованными и введении наблюдения\n'
            'в отношении юридического лица, об утверждении временного управляющего\n'
            'город Учебный\n25 ноября 2099 года Дело № А91-68/2099\n'
            'Резолютивная часть определения объявлена 24.11.2099.\n'
            'Полный текст определения изготовлен 25.11.2099.\n'
            'Арбитражный суд Учебной области в составе судьи.\n'
            f'Рассмотрев заявление о признании {company} {ids} несостоятельным (банкротом),\n'
            'Установил:\n'
            f'В суд поступило заявление о признании {company} (далее — должник, ООО «Учебный причал») банкротом.\n'
            'Заявитель просит рассмотреть кандидатуру члена ассоциации «СРО «Пример».\n\f\n'
        )
        order = f'ОПРЕДЕЛИЛ:\n2. Ввести в отношении {company} {ids} процедуру наблюдения сроком до 25.02.2100.\n'
        raw = caption + order
        card = parse_variants_for_review([raw, raw.replace('ограниченной ответственностью', 'ограниченной\nответственностью')])
        self.assertIsInstance(card, EntityDebtorCard)
        self.assertEqual(card.legal_name.value, company)
        self.assertEqual(card.doc_date.source, 'act_caption_date')
        for key, value in (('inn', inn), ('ogrn', ogrn)):
            field = getattr(card, key)
            self.assertEqual((field.value, field.source_page, field.source), (value, 1, 'debtor_entity_candidate:v1'))
            self.assertEqual(raw[field.source_start:field.source_end], value)

        for unsafe in (
            caption.replace(inn, make_inn('9977', 10), 1) + order,
            caption + order.replace('Учебный причал', 'Другая организация'),
            caption + order.replace('процедуру наблюдения', 'процедуру финансового оздоровления'),
            caption.replace('должник, ООО «Учебный причал»', 'должник, ООО «Другая организация»') + order,
            caption + 'Приложена копия судебного акта.\n' + order,
            caption + 'Приложена копия судебного акта.\n' + 'Описание приложения.\n' * 24 + order,
            caption.replace('Заявитель просит рассмотреть кандидатуру члена ассоциации «СРО «Пример».\n',
                            '«Текст приложения\n') + order + '»',
            raw + 'Признать ООО «Другая организация» несостоятельным (банкротом).\n',
            raw + f'Отказать во введении наблюдения в отношении {company}.\n',
            raw + 'Ввести в отношении ООО «Другая организация» процедуру наблюдения.\n',
            raw + 'Дело № А91-69/2099\n',
        ):
            with self.subTest(unsafe=unsafe):
                result = parse_entity([unsafe])
                self.assertIsNone(result.inn.value)
                self.assertIsNone(result.ogrn.value)

    def test_company_decision_binds_missing_registry_ids_to_the_same_debtor(self):
        inn = make_inn("9966", 10)
        ogrn = "1999900000010"
        ids = f"(ИНН {inn}, ОГРН {ogrn})"
        name = "общества с ограниченной ответственностью «Учебный причал»"
        sro = "Союза арбитражных управляющих «Саморегулируемая организация «Пример»"
        caption = (
            "Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
            "о признании должника банкротом и об открытии конкурсного производства\nгород Учебный\n"
            "15 ноября 2099 года Дело № А91-68/2099\n"
            "Резолютивная часть решения принята 05.11.2099.\n"
            "Решение в полном объеме изготовлено 15.11.2099.\n"
            f"Рассмотрев материалы о признании {name} {ids} несостоятельным (банкротом),\n"
            "УСТАНОВИЛ:\n"
            f"Поступило заявление о признании {name} (далее — должник, ООО «Учебный причал») банкротом.\n"
            f"Следует утвердить члена {sro} Петрова Петра Петровича.\n\f\n"
        )
        order = (
            f"РЕШИЛ:\nПризнать {name.replace('общества', 'общество')} {ids} "
            "несостоятельным (банкротом) и открыть конкурсное производство.\n"
            f"Исполняющим обязанности конкурсного управляющего должника — {name} {ids} "
            f"утвердить члена {sro} Петрова Петра Петровича.\n"
            "Рассмотреть вопрос об утверждении конкурсного управляющего без проведения судебного заседания "
            "в срок 25.11.2099.\n"
        )
        raw = caption + order
        card = parse_variants_for_review([raw, raw.replace("ограниченной ответственностью", "ограниченной\nответственностью")])
        self.assertIsInstance(card, EntityDebtorCard)
        self.assertEqual(card.legal_name.value, name)
        self.assertEqual(card.doc_date.value, "15.11.2099")
        self.assertIsNone(card.doc_date.warning)
        for key, value in (("inn", inn), ("ogrn", ogrn)):
            field = getattr(card, key)
            self.assertEqual((field.value, field.source_page, field.source), (value, 2, "debtor_entity_candidate:v1"))
            self.assertEqual(raw[field.source_start:field.source_end], value)
        self.assertNotIn("hearing_date", extract_appointment_fields([raw]))
        for unsafe in (
            caption.replace(inn, make_inn("9977", 10), 1) + order,
            caption.replace("15 ноября", "14 ноября") + order,
            raw + "Признать ООО «Другое» банкротом.\n",
            raw.replace("производство.\n", "производство. 2. Признать ООО «Другое» банкротом.\n", 1),
            raw.replace("производство.\n", "производство в отношении ООО «Другое».\n", 1),
            caption + order.replace("общество с ограниченной ответственностью", "акционерное общество", 1),
            caption + order.replace(sro, sro.replace("Пример", "Другое")),
            caption + order + "Дело № А91-69/2099\n",
            caption + "Приобщена копия судебного акта.\n" + order,
            caption + "Приобщена копия судебного акта.\nПриложение № 4\n" + order,
            caption + order.replace("утвердить члена", "направить письмо. Заседание не проводилось. Утвердить члена"),
            caption + order.replace(f"должника — {name}", f"должника — {name.replace('Учебный причал', 'Другое')}"),
            caption + order.replace(f"должника — {name} {ids}", f"должника — {name} {ids.replace(inn, make_inn('9977', 10))}"),
            raw.replace("должник, ООО «Учебный причал»", "должник, ООО «Другое»"),
        ):
            with self.subTest(unsafe=unsafe):
                result = parse_entity([unsafe])
                self.assertIsNone(result.inn.value)
                self.assertIsNone(result.ogrn.value)
        for unsafe in (
            "Приобщена копия судебного акта.\n" + raw,
            raw.replace("Рассмотрев", "Цитата из акта другого суда: «Рассмотрев", 1),
        ):
            self.assertIsNotNone(parse_entity([unsafe]).doc_date.warning)

    def test_decision_binds_ip_identity_and_results_hearing_to_the_current_act(self):
        inn = make_inn("9944", 12)
        ogrnip = "319500100000001"
        subject = ("индивидуального предпринимателя Ивановой Анны Петровны, г. Учебный "
                   f"(дата рождения: 12.01.1980, место рождения: с. Учебное, ИНН {inn}, "
                   f"ОГРНИП {ogrnip}, СНИЛС 123-456-789 64) несостоятельной (банкротом)")
        sro = "Союза арбитражных управляющих «Саморегулируемая организация «Пример»"
        caption = (
            "Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
            "г. Учебный Дело № А91 – 14/2099\n28 апреля 2099 года\n"
            "Резолютивная часть объявлена 14 апреля 2099 года\n"
            "Решение изготовлено в полном объеме 28 апреля 2099 года\n"
            f"Арбитражный суд, рассмотрев материалы по заявлению уполномоченного органа о признании {subject},\n"
            "УСТАНОВИЛ:\nМатериалы поступили в суд.\n"
            f"Получено письмо {sro}.\n\f\n"
        )
        order = (
            f"РЕШИЛ:\nПризнать {subject}.\n"
            "Утвердить финансовым управляющим должника арбитражного управляющего Петрова Петра Петровича, "
            f"являющегося членом {sro}.\n"
            "Назначить рассмотрение результатов проведения процедуры реализации имущества должника "
            "в судебное заседание арбитражного суда на 12 октября 2099 года в 11 часов 00 минут."
        )
        card = parse_variants_for_review([caption + order])
        self.assertIsInstance(card, EntityDebtorCard)
        self.assertEqual(card.entity_kind.value, "sole_proprietor")
        self.assertEqual(card.debtor_name.value, "Иванова Анна Петровна")
        self.assertEqual(card.debtor_name.source, "debtor_entity_candidate:v1")
        self.assertEqual(card.inn.value, inn)
        self.assertEqual(card.ogrnip.value, ogrnip)
        self.assertIsNone(card.address.value)
        schedule = extract_appointment_fields([caption + order])
        self.assertEqual(schedule["doc_date"]["value"], "28.04.2099")
        self.assertEqual(schedule["hearing_date"]["value"], "12.10.2099")
        self.assertEqual(schedule["hearing_time"]["value"], "11:00")
        for unsafe in (
            caption + order.replace("Ивановой Анны", "Петровой Анны"),
            caption + order.replace(inn, make_inn("9955", 12)),
            caption + order.replace(ogrnip, "319500100000002"),
            caption.replace(" 28 апреля", " 27 апреля", 1) + order,
            caption + order.replace(sro, sro.replace("Пример", "Другое")),
            caption + order.replace(f", ИНН {inn}", f", реквизиты её сестры, ИНН {inn}"),
            caption + order.replace("Признать индивидуального", "Заявитель просит:\nПризнать индивидуального"),
            caption + order.replace("РЕШИЛ:\n", "РЕШИЛ:\nПризнать гражданина Петрова Петра Петровича банкротом.\n"),
            caption + order.replace("Утвердить финансовым", "Ввести в отношении ИП Петрова Петра Петровича процедуру.\nУтвердить финансовым"),
            caption.replace("УСТАНОВИЛ:", "Должник: Петров Пётр Петрович\nУСТАНОВИЛ:") + order,
            caption + order + "\nДело № А91-73/2099",
        ):
            self.assertNotIsInstance(parse_variants_for_review([unsafe]), EntityDebtorCard)
        for unsafe in (
            caption.replace(" 28 апреля", " 27 апреля", 1) + order,
            caption + order.replace(sro, sro.replace("Пример", "Другое")),
            caption + order + "\nДело № А91-73/2099",
            caption + order + "\nНазначенное судебное заседание отменить.",
            caption + order + "\nОтменить рассмотрение результатов проведения процедуры реализации имущества должника.",
            caption + order + "\nРассмотрение результатов проведения процедуры реализации имущества должника отменить.",
            caption + order.replace("РЕШИЛ:\n", "РЕШИЛ:\nПризнать гражданина Петрова Петра Петровича банкротом.\n"),
            caption + order.replace("Назначить рассмотрение", "Заявитель предлагает:\nНазначить рассмотрение"),
        ):
            self.assertNotIn("hearing_date", extract_appointment_fields([unsafe]))

    def test_company_opening_order_repairs_repeated_missing_quote_for_review(self):
        inn = make_inn("9944", 10)
        creditor_inn = make_inn("9955", 10)
        name = "общества с ограниченной ответственностью «Учебный-центр «Север»"
        wrapped = name.replace("Учебный-центр", "Учебный-\nцентр")
        identifiers = f"(ИНН {inn}, ОГРН 1999900000010)"
        applicant_ids = f"(ИНН {creditor_inn}, ОГРН 1999900000021)"
        caption = (
            "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
            "Дело № А91-14/2099\n07 февраля 2099 года\n"
            f"ознакомившись с заявлением инспекции №24 {applicant_ids} "
            f"о признании {name} {identifiers} несостоятельным (банкротом),\n"
            "Установил:\nМатериалы поступили в суд.\n"
        )
        order = (
            "ОПРЕДЕЛИЛ:\n"
            f"1. Заявление инспекции № 24 {applicant_ids} от 04 февраля 2099 года "
            f"принять и возбудить производство по делу о несостоятельности (банкротстве) {wrapped} {identifiers}.\n"
            "2. Назначить судебное заседание по проверке обоснованности заявления на 28 февраля 2099 года "
            "в 10 часов 25 минут."
        )
        result = parse_variants_for_review([caption + order])
        self.assertIsInstance(result, EntityDebtorCard)
        self.assertEqual(result.legal_name.value, name)
        self.assertEqual(result.legal_name.source, "debtor_entity_candidate:v1")
        self.assertEqual(result.inn.value, inn)
        self.assertEqual(result.ogrn.value, "1999900000010")
        self.assertIsNone(result.address.value)
        fields = extract_appointment_fields([caption + order])
        self.assertEqual(fields["hearing_date"]["value"], "28.02.2099")
        self.assertEqual(fields["hearing_time"]["value"], "10:25")
        for unsafe in (
            caption + order.replace("Учебный-\nцентр", "Учебный центр"),
            caption + order.replace("Север", "Юг"),
            caption + order.replace(identifiers, f"(ИНН {creditor_inn}, ОГРН 1999900000010)"),
            caption + order.replace(identifiers, ""),
            caption + order.replace("Заявление инспекции", "Заявление об отзыве ходатайства инспекции"),
            caption + order.replace("инспекции № 24", "инспекции № 25"),
            caption + order.replace("04 февраля", "08 февраля"),
            caption + order.replace("и возбудить", "и не возбудить"),
            caption + order + "\nДело № А91-15/2099\n",
        ):
            self.assertNotIsInstance(parse_variants_for_review([unsafe]), EntityDebtorCard)
            self.assertNotIn("hearing_date", extract_appointment_fields([unsafe]))
        erroneous = caption + order.replace("28 февраля", "28 января")
        contradictory = extract_appointment_fields([erroneous])
        self.assertEqual(contradictory["doc_date"]["value"], "07.02.2099")
        self.assertNotIn("hearing_date", contradictory)
        self.assertNotIn("hearing_time", contradictory)
        proposal = appointment_task_proposal([erroneous])
        self.assertEqual(proposal["schedule_issue"], "hearing_before_act")
        self.assertNotIn("hearing_date", proposal["fields"])
        header = caption.split("ознакомившись")[0] + "Дело о банкротстве.\n"
        orphan = ("ОПРЕДЕЛЕНИЕ\nДело о банкротстве.\nОПРЕДЕЛИЛ:\n"
                  "Назначить судебное заседание на 28.01.2099 в 10:25.")
        for unsafe in ([header, orphan], [header + "\fПо делу ранее суд постановил.\n" + orphan.split("ОПРЕДЕЛЕНИЕ\n")[1]]):
            proposal = appointment_task_proposal(unsafe)
            self.assertNotIn("schedule_issue", proposal or {})

    def test_company_target_repeated_in_caption_and_accepted_petition_is_review_only(self):
        inn = make_inn("9944", 10)
        creditor_inn = make_inn("9955", 10)
        target = "общества с ограниченной ответственностью «Учебное предприятие «Север»"
        caption = (
            "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
            "Дело № А91-14/2099\n07 февраля 2099 года\n"
            f"рассмотрев вопрос о принятии заявления уполномоченного органа (ИНН {creditor_inn}) "
            f"о признании {target} (ОГРН 1999900000010, ИНН {inn}) несостоятельным (банкротом),\n"
            "Установил:\nМатериалы поступили в суд.\n\f\n"
        )
        order = (
            "ОПРЕДЕЛИЛ:\n"
            f"1. Принять заявление уполномоченного органа о признании {target} несостоятельным (банкротом).\n"
            "2. Назначить судебное заседание на 28.02.2099."
        )
        repeated_filing = caption.replace(
            "Материалы поступили в суд.",
            "05.02.2099 в Арбитражный суд Учебной области поступило заявление уполномоченного органа "
            f"о признании {target} несостоятельным (банкротом).",
        )
        for text, expected_name in (
            (caption + order, target), (repeated_filing + order, target),
            ((caption + order).replace(target, target + "»"), target + "»"),
        ):
            with self.subTest(expected_name=expected_name):
                result = parse_variants_for_review([text])
                self.assertIsInstance(result, EntityDebtorCard)
                self.assertEqual(result.legal_name.value, expected_name)
                self.assertEqual(result.inn.value, inn)
                self.assertEqual(result.ogrn.value, "1999900000010")
                self.assertEqual(text[result.inn.source_start:result.inn.source_end], inn)
                self.assertEqual(result.legal_name.source, "debtor_entity_candidate:v1")
                self.assertTrue(result.legal_name.warning)
                self.assertIsNone(result.address.value)
                proposed = appointment_task_proposal([text])["fields"]["hearing_date"]
                self.assertEqual(proposed["value"], "28.02.2099")
                self.assertEqual(text[proposed["source_start"]:proposed["source_end"]], "28.02.2099")
        quoted_hearing = order.replace("2. Назначить", "«\n2. Назначить") + "»"
        self.assertNotIn("hearing_date", extract_appointment_fields([caption + quoted_hearing]))
        revised = order + "\n3. Отменить проверку обоснованности заявления."
        self.assertNotIn("hearing_date", extract_appointment_fields([caption + revised]))
        for first_order in (order, order.replace(target, target + "»")):
            two_hearings = first_order + "\n3. Назначить судебное заседание в 14:25."
            fields = extract_appointment_fields([caption + two_hearings])
            self.assertNotIn("hearing_date", fields)
            self.assertNotIn("hearing_time", fields)
        timed = order.replace("28.02.2099.", "28.02.2099, 10:25.")
        for alternate in (
            timed + "\n3. Назначить судебное заседание в 14:25.",
            timed.replace("на 28.02.2099, 10:25", "в 14:25"),
            timed.replace("10:25", "14:25"),
        ):
            for readings in ([caption + timed, caption + alternate], [caption + alternate, caption + timed]):
                fields = extract_appointment_fields(readings)
                self.assertNotIn("hearing_date", fields)
                self.assertNotIn("hearing_time", fields)
        for extra in (
            "2. Приобщить следующее изложение ранее вынесенного определения: дело рассмотрено.\n",
            "Заявитель просит: удовлетворить ходатайство.\n",
        ):
            reported = order.replace("2. Назначить", extra + "3. Назначить")
            self.assertNotIn("hearing_date", extract_appointment_fields([caption + reported]))
        opposed = order.replace(" на 28.02.2099.",
                                ", не согласившись с предложением представителя «на 28.02.2099 в 10:25».")
        self.assertNotIn("hearing_date", extract_appointment_fields([caption + opposed]))
        attached_quote = (
            "\nВ приложении приведен фрагмент «Заявление принято к производству.\n\f\n"
            "2. Назначить судебное заседание на 03.03.2099.»"
        )
        self.assertEqual(
            extract_appointment_fields([caption + order + attached_quote])["hearing_date"]["value"],
            "28.02.2099",
        )
        without_current_hearing = (caption + order.split("\n2.")[0] + attached_quote)
        for text in (without_current_hearing, without_current_hearing.replace(target, target + "»")):
            self.assertNotIn("hearing_date", extract_appointment_fields([text]))
        for text in (
            caption + order.replace(target, "общества с ограниченной ответственностью «Иной завод»"),
            caption + order.replace("1. Принять заявление уполномоченного органа",
                                    "1. Принять заявление в материалы дела.\n2. Отказать"),
            caption + order.replace("1. Принять заявление уполномоченного органа",
                                    "1. Принять заявление об отзыве заявления уполномоченного органа"),
            caption + order.replace("1. Принять заявление уполномоченного органа",
                                    "1. Принять заявление в материалы дела.\n2.\nУказать сведения"),
            caption + order.replace("1. Принять заявление уполномоченного органа",
                                    "1. Принять заявление в материалы дела. 2. Указать сведения"),
            caption + order.replace("1. Принять заявление уполномоченного органа",
                                    "1. Принять заявление в материалы дела. Указать сведения"),
            caption + order.replace("(банкротом).", "(банкротом) к сведению; в принятии к производству отказать."),
            caption + order.replace(target, f"{target} (ОГРН 1999900000010, ИНН {creditor_inn})"),
            caption.replace(f"ИНН {creditor_inn}", f"ОГРН 1999900000010, ИНН {inn}") + order,
            caption.replace("рассмотрев", f"Источник из реестра: {target}\nрассмотрев") + order,
            "Приведена копия другого судебного акта «\n\f" + caption + order + "\n»",
            caption + "ОПРЕДЕЛЕНИЕ\nДело № А91-14/2099\n14 февраля 2099 года\n" + order,
            caption.replace("Дело № А91-14/2099\n", "") + order + "\nДело № А91-14/2099.",
            caption.replace("ОГРН 1999900000010", "ОГРН 1999900000011") + order,
            (caption + order).replace(target, "общества с ограниченной ответственностью ««»"),
            (caption + order).replace(target, "общества с ограниченной ответственностью ««» Лишние сведения"),
        ):
            with self.subTest(text=text):
                self.assertIsInstance(parse_variants_for_review([text]), DebtorCard)
        text = caption + order
        self.assertIsInstance(
            parse_variants_for_review([text, text.replace("А91-14/2099", "А91-15/2099")]), DebtorCard
        )

    def test_company_opening_order_binds_a_persons_petition_to_the_same_company(self):
        inn = make_inn("9944", 10)
        applicant_inn = make_inn("9966", 12)
        applicant = "Образцова Марка Львовича"
        name = "общества с ограниченной ответственностью «Учебный завод»"
        address = "990001, г. Учебный, ул. Садовая, д. 7"
        heading = (
            "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
            "Дело № А91-14/2099\n07 февраля 2099 года\n"
            f"Судья, ознакомившись с заявлением {applicant} (ИНН {applicant_inn}) "
            f"о признании несостоятельным (банкротом) {name} (ИНН {inn}, ОГРН 1999900000010),\n"
            "Установил: заявление принято по правилам подсудности.\n"
        )
        order = (
            "ОПРЕДЕЛИЛ:\n"
            f"1. Заявление {applicant} от 5 февраля 2099 года № УЧ/2 принять и "
            f"возбудить производство по делу о несостоятельности (банкротстве) {name} "
            f"(ИНН {inn}, ОГРН 1999900000010, юридический адрес: {address}).\n"
            "2. Назначить судебное заседание на 21.02.2099."
        )
        text = heading + order
        card = parse_variants_for_review([text])
        self.assertIsInstance(card, EntityDebtorCard)
        self.assertEqual((card.legal_name.value, card.inn.value, card.ogrn.value, card.address.value),
                         (name, inn, "1999900000010", address))
        self.assertIsNone(card.address_kind.value)
        self.assertEqual(text[card.address.source_start:card.address.source_end], address)
        for unsafe_address in ("г. Учебный", address.replace("д. 7", "\nЧжоу Вэй Цзюнь, д. 7")):
            partial = parse_variants_for_review([heading + order.replace(address, unsafe_address)])
            self.assertIsInstance(partial, EntityDebtorCard)
            self.assertEqual(partial.inn.value, inn)
            self.assertIsNone(partial.address.value)
        for ambiguous in (
            heading + order.replace(applicant, "Примерова Ивана Сергеевича"),
            heading + order.replace(applicant, f"{applicant} (ИНН {make_inn('9977', 12)})"),
            heading + order.replace(applicant, f"{applicant} (ИНН {inn})"),
            heading + order.replace("Учебный завод", "Другой завод"),
            heading + order.replace("общества с ограниченной ответственностью", "акционерного общества"),
            heading + order.replace(inn, make_inn("9933", 10)),
            heading + order.replace("5 февраля", "31 февраля"),
            heading + order.replace("5 февраля", "8 февраля"),
            heading.replace("07 февраля 2099 года\n", "07 февраля 2099 года\nДата вынесения определения: 04.02.2099\n") + order,
            heading.replace("Дело №", "В жалобе цитируется дело №") + order,
            heading + "«\n" + order + "\n»",
            "В апелляционной жалобе заявитель указал следующее:\n" + text,
            text + "\nДело № А91-15/2099\n",
        ):
            with self.subTest(ambiguous=ambiguous):
                self.assertIsInstance(parse_variants_for_review([ambiguous]), DebtorCard)

    def test_company_opening_order_uses_debtor_requisites_instead_of_applicant(self):
        inn = make_inn("9944", 10)
        name = "открытого акционерного общества «Учебный завод»"
        heading = "ОПРЕДЕЛЕНИЕ\nДело № А91-14/2099\n07 февраля 2099 года\n"
        order = ("О П Р Е Д Е Л И Л:\n1. Принять заявление ООО «Учебный кредитор» "
                 f"и возбудить производство по делу о несостоятельности (банкротстве) {name} "
                 f"(ИНН {inn}, ОГРН 1999900000010).")
        postal = "990001\nг. Учебный, ул. Садовая, д. 7"
        for clause in (
            order,
            order.replace("Принять заявление ООО «Учебный кредитор» и в", "В"),
            order.replace("(ИНН", f"({postal}, ИНН"),
        ):
            with self.subTest(clause=clause):
                source = heading + clause
                card = parse_variants_for_review([source])
                self.assertIsInstance(card, EntityDebtorCard)
                self.assertEqual(card.legal_name.value, name)
                self.assertEqual(card.inn.value, inn)
                self.assertEqual(card.ogrn.value, "1999900000010")
                self.assertEqual(source[card.inn.source_start:card.inn.source_end], inn)
                self.assertIsNone(card.address_kind.value)
                if postal in clause:
                    self.assertEqual(card.address.value, " ".join(postal.split()))
                    self.assertEqual(source[card.address.source_start:card.address.source_end], postal)
                    self.assertIsNotNone(card.address_kind.warning)
        for foreign in (
            "В другом деле суд указал:\n" + order,
            "«" + order + "»",
            order.replace("и возбудить", "и не возбудить"),
            order.replace("и возбудить", "который просит суд возобновить рассмотрение и возбудить"),
            order.replace("(ИНН", "\f(ИНН"),
            order.replace("ОГРН 1999900000010", "ОГРН 1999900000011"),
            order + "\n2. Возбудить производство по делу о несостоятельности (банкротстве) ООО «Другой должник».",
            "Суд сослался на определение:\n«\f" + order + "»",
            "ОПРЕДЕЛЕНИЕ\nДело № А91-15/2099\f" + order,
            "ОПРЕДЕЛИЛ:\nВ удовлетворении заявления отказать.\n" + order,
            order.replace("Учебный завод", ""),
            order.replace("(ИНН", "(сведения предоставил директор Иванов Иван Иванович, ИНН"),
            order.replace("(ИНН", "(990001, г. Учебный, ИНН"),
            order.replace("(ИНН", f"({postal}, адрес на конверте, ИНН"),
            "К апелляционной жалобе приложена копия определения:\n" + heading
            + order.replace("ОГРН 1999900000010).", f"ОГРН 1999900000010, юридический адрес: {postal})."),
            "В апелляционной жалобе заявитель указал следующее:\n" + heading
            + order.replace("ОГРН 1999900000010).", f"ОГРН 1999900000010, юридический адрес: {postal})."),
        ):
            with self.subTest(foreign=foreign):
                self.assertIsInstance(parse_variants_for_review([heading + foreign]), DebtorCard)

        for lead in (
            "990001, г. Учебный ул. Садовая, д. 7",
            "990001, г. Учебный, д. 7",
        ):
            card = parse_variants_for_review([heading + order.replace("(ИНН", f"({lead}, ИНН")])
            self.assertIsInstance(card, EntityDebtorCard)
            self.assertEqual(card.inn.value, inn)
            self.assertEqual(card.ogrn.value, "1999900000010")
            self.assertIsNone(card.address.value)
        reported = "990001, сведения предоставил директор, д. 7"
        card = parse_variants_for_review([heading + order.replace("(ИНН", f"({reported}, ИНН")])
        self.assertIsNone(card.address.value)

        person = "Иванов Иван Иванович (далее — должник) обратился в суд.\n"
        for variants in ([heading + person + order], [heading + order, heading + person]):
            card = parse_variants_for_review(variants)
            self.assertIsInstance(card, DebtorCard)
            self.assertEqual(card.fio_raw.value, "Иванов Иван Иванович")
        for caption in (
            "«\n" + heading + "»\n",
            heading.replace("Дело № А91-14/2099", "«Дело № А91-14/2099»"),
            heading + "Предыдущее решение приведено ниже.\n",
        ):
            self.assertIsInstance(parse_variants_for_review([caption + order]), DebtorCard)

    def test_reverse_debtor_keeps_outer_nested_joint_stock_name(self):
        name = ('закрытого акционерного общества «Учебное предприятие '
                'открытого акционерного общества «Синтетический трест»»')
        inn = make_inn("7744", 10)
        for dash in ("-", "–", "—"):
            with self.subTest(dash=dash):
                text = (f'По делу о банкротстве {name} (далее {dash} должник, '
                        f'ЗАО «Учебный трест», ОГРН 1027700132195, ИНН {inn}). '
                        'Кредитор: ООО «Другой участник» ИНН 7700000017')
                card = parse_entity([text])
                self.assertEqual(detect_entity_kind(text), "legal_entity")
                self.assertEqual(card.legal_name.value, name)
                self.assertEqual(card.legal_form.value, "закрытого акционерного общества")
                self.assertEqual(card.inn.value, inn)
                self.assertEqual(card.ogrn.value, "1027700132195")
                self.assertEqual(text[card.legal_name.source_start:card.legal_name.source_end], name)

    def test_long_wrapped_reverse_debtor_name_preserves_source(self):
        name = 'открытое акционерное общество «' + 'Синтетическая организация ' * 9 + '»'
        wrapped = name.replace('организация ', 'организация\n')
        inn = make_inn('7755', 10)
        text = wrapped + ' (далее – должник) ИНН ' + inn
        card = parse_entity([text])
        self.assertEqual(card.legal_name.value, ' '.join(name.split()))
        self.assertEqual(card.inn.value, inn)
        self.assertTrue(card.legal_name.source_end > card.legal_name.source_start)

    def test_entity_scenario_is_fake_platform_fail_closed(self):
        from unittest.mock import MagicMock
        from sro_robot.scenarios.entity_review import EntityReviewScenario
        from sro_robot.platform import SroError

        client = MagicMock()
        card = parse_entity(["Должник: ООО «Учебная организация»"])
        scenario = EntityReviewScenario()
        self.assertFalse(scenario.preflight(client, card).ok)
        with self.assertRaises(SroError):
            scenario.run(client, card)
        client.assert_not_called()

    def test_independent_synthetic_corpus_matches_field_level_expected_values(self):
        corpus_path = Path(__file__).parent / "fixtures" / "entity_parser_cases.json"
        corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
        field_names = (
            "entity_kind", "legal_name", "debtor_name", "inn", "ogrn", "ogrnip",
            "kpp", "address", "address_kind",
        )
        compared = 0
        mismatches = []
        for item in corpus["cases"]:
            card = parse_entity(item["variants"])
            for name in field_names:
                compared += 1
                actual = getattr(card, name).value
                expected = item["expected"][name]
                if actual != expected:
                    mismatches.append(f"{item['id']}:{name}")
        self.assertEqual(len(corpus["cases"]), 8)
        self.assertEqual(compared, 72)
        self.assertEqual(mismatches, [], f"Synthetic field mismatch categories: {mismatches}")

    def test_detects_organization_and_extracts_debtor_requisites(self):
        inn = make_inn("770000001", 10)
        text = (
            "ОПРЕДЕЛЕНИЕ\n10 октября 2026 года\nДело А40-12345/2026\n"
            f"Должник: Общество с ограниченной ответственностью «Синтетика»\n"
            f"Сокращённое наименование: «Синтетика» ИНН {inn} "
            "ОГРН 1027700132195 КПП 770001001\n"
            "Адрес: 101000, Россия,\nг. Москва, ул. Садовая, д. 10\n"
            "Заявитель: Индивидуальный предприниматель Петров Пётр Петрович"
        )
        card = parse_entity([text, text])
        self.assertEqual(detect_entity_kind(text), "legal_entity")
        self.assertEqual(card.entity_kind.value, "legal_entity")
        self.assertEqual(card.legal_name.value, "Общество с ограниченной ответственностью «Синтетика»")
        self.assertEqual(card.legal_form.value, "Общество с ограниченной ответственностью")
        self.assertEqual(card.short_name.value, "«Синтетика»")
        self.assertEqual(card.inn.value, inn)
        self.assertEqual(card.ogrn.value, "1027700132195")
        self.assertEqual(card.kpp.value, "770001001")
        self.assertEqual(card.case_number.value, "А40-12345/2026")
        self.assertEqual(card.address.value, "101000, Россия, г. Москва, ул. Садовая, д. 10")
        for field in (card.entity_kind, card.legal_name, card.inn, card.ogrn, card.kpp, card.address):
            self.assertEqual(field.source_variant, 0)
            self.assertLess(field.source_start, field.source_end)
            self.assertTrue(field.source_excerpt)

    def test_full_unitary_enterprise_names_use_the_supported_entity_path(self):
        cases = (
            (
                "МУНИЦИПАЛЬНОЕ УНИТАРНОЕ ПРЕДПРИЯТИЕ «СИНТЕТИЧЕСКАЯ СЕТЬ»",
                "МУНИЦИПАЛЬНОЕ УНИТАРНОЕ ПРЕДПРИЯТИЕ",
            ),
            (
                "Федеральное государственное унитарное предприятие «Учебная организация»",
                "Федеральное государственное унитарное предприятие",
            ),
        )
        for legal_name, legal_form in cases:
            text = (
                f"Должник: {legal_name} ИНН 7700000016 "
                "ОГРН 1027700132195 КПП 770001001"
            )
            with self.subTest(legal_form=legal_form):
                card = parse_entity([text])
                self.assertEqual(card.entity_kind.value, "legal_entity")
                self.assertEqual(card.legal_name.value, legal_name)
                self.assertEqual(card.legal_form.value, legal_form)
                self.assertEqual(card.inn.value, "7700000016")
                self.assertEqual(card.ogrn.value, "1027700132195")

        with TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.pdf"
            path.write_bytes(b"synthetic test placeholder")
            with patch(
                "sro_robot.core.ocr.recognize",
                return_value=["Должник: МУНИЦИПАЛЬНОЕ УНИТАРНОЕ ПРЕДПРИЯТИЕ «СЕТЬ»"],
            ):
                routed = parse_file(path)
        self.assertIsInstance(routed, EntityDebtorCard)

    def test_address_kind_is_assigned_only_from_an_explicit_label(self):
        registered = parse_entity(["Должник: ООО «Синтетика»\nАдрес регистрации: 101000, Москва, ул. Тестовая, д. 1"])
        postal = parse_entity(["Должник: ООО «Синтетика»\nПочтовый адрес: 101000, Москва, ул. Тестовая, д. 2"])
        untyped = parse_entity(["Должник: ООО «Синтетика»\nАдрес: 101000, Москва, ул. Тестовая, д. 3"])
        multiple = parse_entity(["Должник: ООО «Синтетика»\nАдрес регистрации: 101000, Москва, д. 1\nФактический адрес: 101000, Москва, д. 2"])
        self.assertEqual(registered.address_kind.value, "registration")
        self.assertEqual(postal.address_kind.value, "postal")
        self.assertIsNone(untyped.address_kind.value)
        self.assertIn("явно не указан", untyped.address_kind.warning)
        self.assertIsNone(multiple.address_kind.value)
        self.assertIn("несколько типов адреса", multiple.address_kind.warning)
        self.assertIsNone(multiple.address.value)
        self.assertIn("несколько адресов", multiple.address.warning)

    def test_identifier_conflict_across_ocr_variants_is_not_resolved_by_first_or_longest(self):
        first = "Должник: ООО «Синтетика» ИНН 7700000017 ОГРН 1027700132195"
        second = "Должник: ООО «Синтетика» ИНН 7700000017 ОГРН 1037700132194"
        card = parse_entity([first, second])
        self.assertEqual(card.legal_name.value, "ООО «Синтетика»")
        self.assertIsNone(card.ogrn.value)
        self.assertIn("расходятся", card.ogrn.warning)
        self.assertIsNone(card.ogrn.source_variant)

    def test_damaged_identifier_variant_keeps_valid_suggestion_flagged_in_either_order(self):
        valid = (
            "Должник: ООО «Синтетика» ИНН 7700000016 "
            "ОГРН 1027700132195"
        )
        damaged = (
            "Должник: ООО «Синтетика» ИНН 7700000018 "
            "ОГРН 1027700132194"
        )
        for variants in ((valid, damaged), (damaged, valid)):
            with self.subTest(first=variants[0] == valid):
                card = parse_entity(list(variants))
                self.assertEqual(card.inn.value, "7700000016")
                self.assertIsNotNone(card.inn.warning)
                self.assertEqual(card.ogrn.value, "1027700132195")
                self.assertIsNotNone(card.ogrn.warning)

    def test_damaged_ogrnip_variant_keeps_valid_suggestion_flagged_in_either_order(self):
        valid = (
            "Должник: ИП Иванов Иван Иванович ИНН 500100001146 "
            "ОГРНИП 319500100000001"
        )
        damaged = (
            "Должник: ИП Иванов Иван Иванович ИНН 500100001146 "
            "ОГРНИП 319500100000002"
        )
        for variants in ((valid, damaged), (damaged, valid)):
            with self.subTest(first=variants[0] == valid):
                card = parse_entity(list(variants))
                self.assertEqual(card.ogrnip.value, "319500100000001")
                self.assertIsNotNone(card.ogrnip.warning)

    @given(prefix=st.integers(min_value=100_000_000, max_value=999_999_999))
    @settings(max_examples=60, deadline=None)
    def test_company_inn_warning_merge_is_order_independent(self, prefix):
        valid = make_inn(str(prefix), 10)
        damaged = valid[:-1] + str((int(valid[-1]) + 1) % 10)
        head = "Должник: ООО «Учебная организация» ИНН "
        forward = parse_entity([head + valid, head + damaged]).inn
        reverse = parse_entity([head + damaged, head + valid]).inn

        self.assertEqual(forward.value, valid)
        self.assertTrue(forward.warning)
        self.assertEqual((forward.value, forward.warning), (reverse.value, reverse.warning))

    def test_grouped_ocr_digits_keep_an_exact_source_range_after_normalization(self):
        text = "Должник: ООО «Пробелы» ИНН 7700 000016"
        card = parse_entity([text])
        self.assertEqual(card.inn.value, "7700000016")
        self.assertEqual(text[card.inn.source_start:card.inn.source_end], "7700 000016")

    def test_deterministic_role_invariants_fail_closed_for_non_debtor_mentions(self):
        # A small generated suite varies other participant roles and noise
        # around a debtor marker. These are synthetic parser invariants only.
        labels = ("Заявитель", "Кредитор", "Представитель должника", "Третье лицо")
        for label in labels:
            text = f"{label}: ООО «Сторонняя организация»\nДолжник: гражданин Иванов Иван Иванович"
            with self.subTest(label=label):
                self.assertEqual(detect_entity_kind(text), "person")

    def test_company_short_name_is_never_guessed_from_full_name(self):
        card = parse_entity(["Должник: ООО «Синтетическая компания» ИНН 7700000017"])
        self.assertEqual(card.legal_name.value, "ООО «Синтетическая компания»")
        self.assertIsNone(card.short_name.value)

    def test_overlong_legal_name_is_truncated_with_warning_and_full_identity_check(self):
        shared = "ООО " + "А" * 510
        first = "Должник: " + shared + "Б"
        second = "Должник: " + shared + "В"

        card = parse_entity([first])
        self.assertEqual(len(card.legal_name.value), 512)
        self.assertIn("обрезано", card.legal_name.warning)
        self.assertTrue(card.legal_name.source_excerpt)

        conflict = parse_entity([first, second])
        self.assertIsNone(conflict.legal_name.value)
        self.assertIn("не установлены однозначно", conflict.legal_name.warning)

    @given(suffix=st.text(
        alphabet="БВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЭЮЯ",
        min_size=1,
        max_size=20,
    ))
    @settings(max_examples=80, derandomize=True, deadline=None)
    def test_long_name_suffix_conflicts_are_never_hidden_by_display_truncation(self, suffix):
        shared_prefix = "ООО " + "А" * 510
        first = "Должник: " + shared_prefix + suffix
        second = "Должник: " + shared_prefix + suffix + "Б"

        card = parse_entity([first, second])

        self.assertIsNone(card.legal_name.value)
        self.assertIn("не установлены однозначно", card.legal_name.warning)

    def test_long_entity_address_and_short_name_are_not_silently_truncated(self):
        address = "ул. " + "А" * 520
        short_name = "«" + "Б" * 520 + "»"
        short_card = parse_entity([
            "Должник: ООО «Учебная организация»\n"
            f"Сокращённое наименование: {short_name}"
        ])
        address_card = parse_entity([
            "Должник: ООО «Учебная организация»\n"
            f"Адрес: {address}"
        ])

        self.assertEqual(short_card.short_name.value, short_name)
        self.assertEqual(address_card.address.value, address)
        self.assertIsNone(address_card.address.warning)

    def test_debtor_section_boundary_warns_that_later_fields_need_review(self):
        text = (
            "Должник: ООО «Учебная организация»\n"
            + "Описание обстоятельств. " * 40
            + "ИНН 7700000016 ОГРН 1027700132195"
        )

        card = parse_entity([text])

        self.assertEqual(card.legal_name.value, "ООО «Учебная организация»")
        self.assertIn("длиннее 800 символов", card.legal_name.warning)
        self.assertIn("длиннее 800 символов", card.inn.warning)

    def test_company_representative_is_not_appended_to_legal_name(self):
        card = parse_entity([
            "Должник: ООО «Учебная организация» в лице директора Иванова Ивана Ивановича\n"
            "ИНН 7700000016 ОГРН 1027700132195"
        ])
        self.assertEqual(card.legal_name.value, "ООО «Учебная организация»")
        self.assertEqual(card.inn.value, "7700000016")
        self.assertEqual(card.ogrn.value, "1027700132195")

    def test_unreadable_tax_number_label_does_not_extend_the_legal_name(self):
        card = parse_entity([
            "Должник: ООО «Учебная организация» ИНН не распознан "
            "ОГРН 1027700132195"
        ])

        self.assertEqual(card.legal_name.value, "ООО «Учебная организация»")
        self.assertIsNone(card.inn.value)
        self.assertIsNotNone(card.inn.warning)
        self.assertEqual(card.ogrn.value, "1027700132195")

    def test_ogrn_control_digits_are_checked_and_failures_remain_visible(self):
        self.assertTrue(valid_ogrn("1027700132195"))
        self.assertTrue(valid_ogrn("5027700132191"))
        self.assertFalse(valid_ogrn("1027700132194"))
        self.assertFalse(valid_ogrn("2027700132194"))
        self.assertTrue(valid_ogrnip("319500100000001"))
        self.assertFalse(valid_ogrnip("319500100000002"))
        company = parse_entity(["Должник: ООО «Синтетика» ОГРН 1027700132194"])
        ip = parse_entity(["Должник: ИП Иванов Иван Иванович ОГРНИП 319500100000002"])
        self.assertIsNone(company.ogrn.value)
        self.assertIn("контроль", company.ogrn.warning)
        self.assertIsNone(ip.ogrnip.value)
        self.assertIn("контроль", ip.ogrnip.warning)
        wrong_type = parse_entity(["Должник: ООО «Неверный ОГРН» ОГРН 2027700132194"])
        self.assertIsNone(wrong_type.ogrn.value)
        self.assertIn("структуры", wrong_type.ogrn.warning)

    def test_detects_sole_proprietor_without_running_person_normalizer(self):
        inn = make_inn("500100001", 12)
        text = (
            "Дело А41-3333/2026\nДолжник: ИП Иванов Иван Иванович ИНН "
            f"{inn} ОГРНИП 319500100000001\n"
            "Адрес регистрации: 140000, Московская область, г. Люберцы, ул. Тестовая, д. 4"
        )
        card = parse_entity([text, text])
        self.assertEqual(detect_entity_kind(text), "sole_proprietor")
        self.assertEqual(card.entity_kind.value, "sole_proprietor")
        self.assertEqual(card.debtor_name.value, "Иванов Иван Иванович")
        self.assertEqual(card.inn.value, inn)
        self.assertEqual(card.ogrnip.value, "319500100000001")
        self.assertIsNone(card.legal_name.value)

    def test_business_entity_mentioned_outside_debtor_role_is_not_selected(self):
        text = (
            "Заявитель: ООО «Кредитор»\nДолжник: гражданин Иванов Иван Иванович\n"
            "Заявитель действует в интересах ООО «Кредитор»"
        )
        self.assertEqual(detect_entity_kind(text), "person")

    def test_business_entity_as_debtor_representative_is_not_misclassified(self):
        text = "Представитель должника: ООО «Представитель»\nЗаявитель: ИП Иванов Иван Иванович"
        self.assertIsNone(detect_entity_kind(text))

    def test_conflicting_ocr_variants_are_held_for_manual_type_review(self):
        company = "Должник: ООО «Синтетика» ИНН 7700000017"
        entrepreneur = "Должник: ИП Иванов Иван Иванович ИНН 500100001234"
        card = parse_entity([company, entrepreneur])
        self.assertIsNone(card.entity_kind.value)
        self.assertIn("не установлены однозначно", card.entity_kind.warning)
        self.assertIsNone(card.inn.value)

    def test_all_zero_tax_and_registry_numbers_remain_warnings(self):
        card = parse_entity([
            "Должник: ООО «Синтетическая организация» "
            "ИНН 0000000000 ОГРН 0000000000000"
        ])
        self.assertIsNone(card.inn.value)
        self.assertIsNone(card.ogrn.value)
        self.assertIn("контрольной суммы", card.inn.warning)
        self.assertIn("контрольной цифры", card.ogrn.warning)

    def test_checksum_failure_is_visible_as_warning_not_accepted(self):
        card = parse_entity(["Должник: ООО «Синтетика» ИНН 7700000018"])
        self.assertIsNone(card.inn.value)
        self.assertIn("контрольной суммы", card.inn.warning)

    def test_local_file_parser_routes_mixed_intake_to_typed_card(self):
        company = "Должник: ООО «Синтетика» ИНН 7700000017"
        person = "Должник: гражданин Иванов Иван Иванович ИНН 500100001234"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.pdf"
            path.write_bytes(b"synthetic test placeholder")
            with patch("sro_robot.core.ocr.recognize", return_value=[company]):
                entity_card = parse_file(path)
            with patch("sro_robot.core.ocr.recognize", return_value=[person]):
                person_card = parse_file(path)
        self.assertIsInstance(entity_card, EntityDebtorCard)
        self.assertIsInstance(person_card, DebtorCard)




class CivilEntityParticipantTests(unittest.TestCase):
    def parties(self, text):
        from sro_robot.core.extract import parse_variants_for_review
        card = parse_variants_for_review([text])
        return card, [item for item in card.review_suggestions if item['kind'] == 'entity_participant']

    def test_inflected_claim_preserves_two_own_ogrns_and_unsupported_defendant_form(self):
        text = ('По иску общества с ограниченной ответственностью «Учебный истец» '
                '(ОГРН 1027700132195) к Учебному бюджетному учреждению «Ответчик» '
                '(ОГРН 1027700132195) о взыскании задолженности.\f')
        card, items = self.parties(text)
        self.assertIsInstance(card, EntityDebtorCard)
        self.assertEqual(card.entity_kind.value, 'legal_entity')
        self.assertIsNone(card.legal_name.value)
        self.assertIsNone(card.ogrn.value)
        self.assertEqual([x['role'] for x in items], ['plaintiff', 'defendant'])
        self.assertEqual(items[0]['fields']['legal_name']['value'], 'общества с ограниченной ответственностью «Учебный истец»')
        self.assertEqual(items[1]['fields']['legal_name']['value'], 'Учебному бюджетному учреждению «Ответчик»')
        for item in items:
            self.assertTrue(item['review_only'])
            self.assertIn('ogrn', item['copyable_fields'])
            for field in item['fields'].values():
                actual = text[field['source_start']:field['source_end']]
                if field['value'] != 'legal_entity':
                    self.assertEqual(actual, field['value'])
            self.assertEqual(item['fields']['ogrn']['value'], '1027700132195')
            self.assertEqual(item['fields']['ogrn']['source_page'], 1)

    def test_claim_does_not_mix_different_organization_identifiers(self):
        stem = '103770013219'
        second_ogrn = stem + str(int(stem) % 11 % 10)
        self.assertTrue(valid_ogrn(second_ogrn))
        inn_a, inn_b = make_inn('7712', 10), make_inn('7723', 10)
        text = (f'По иску ООО «Истец» (ОГРН 1027700132195, ИНН {inn_a}) '
                f'к АНО «Ответчик» (ОГРН {second_ogrn}, ИНН {inn_b}) о взыскании долга.')
        _, items = self.parties(text)
        self.assertEqual(len(items), 2)
        self.assertEqual([(x['fields']['ogrn']['value'], x['fields']['inn']['value']) for x in items],
                         [('1027700132195', inn_a), (second_ogrn, inn_b)])

    def test_explicit_reverse_roles_preserve_whole_participant_bundle(self):
        for role, expected in (('истец', 'plaintiff'), ('ответчик', 'defendant'), ('заявитель', 'applicant')):
            with self.subTest(role=role):
                text = f'ООО «Учебный участник» (далее — {role}, ОГРН 1027700132195).'
                card, items = self.parties(text)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]['role'], expected)
                self.assertEqual(items[0]['fields']['legal_name']['value'], 'ООО «Учебный участник»')
                self.assertEqual(items[0]['fields']['ogrn']['value'], '1027700132195')
                self.assertIsNone(card.legal_name.value)

    def test_generic_direct_role_supports_form_without_a_wordlist(self):
        text = ('Ответчик: Учебное казённое учреждение «Пример» '
                '(ОГРН 1027700132195).')
        _, items = self.parties(text)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['role'], 'defendant')
        self.assertEqual(items[0]['fields']['legal_name']['value'], 'Учебное казённое учреждение «Пример»')
        self.assertNotIn('legal_form', items[0]['fields'])
        self.assertEqual(items[0]['fields']['entity_kind']['source_start'], items[0]['fields']['ogrn']['source_start'])

    def test_role_alone_never_supplies_unknown_organization_type(self):
        from sro_robot.core.entity_extract import has_entity_participant
        for text in ('Ответчик: Учебное учреждение.',
                     'Ответчик: Учебное учреждение (ОГРН 1027700132190).',
                     'Учебное учреждение ОГРН 1027700132195.',
                     'Представитель истца ООО «Учебный кредитор» ОГРН 1027700132195',
                     'Конкурсный управляющий ООО «Участник» ОГРН 1027700132195',
                     'Кредитор: ООО «Участник» ОГРН 1027700132195'):
            with self.subTest(text=text):
                self.assertFalse(has_entity_participant(text))

    def test_reverse_role_cannot_attach_to_distant_earlier_organization(self):
        from sro_robot.core.entity_extract import has_entity_participant
        text = ('ООО «Учебный участник» направило документы в суд. '
                'Суд установил иные обстоятельства (ответчик не явился).')
        self.assertFalse(has_entity_participant(text))

    def test_exact_person_debtor_remains_person_when_civil_organization_is_present(self):
        from sro_robot.core.extract import parse_variants_for_review
        text = ('Должник: Иванов Иван Иванович\n'
                'Истец: ООО «Учебный истец» ОГРН 1027700132195')
        card = parse_variants_for_review([text])
        self.assertIsInstance(card, DebtorCard)
        self.assertEqual(card.fio_raw.value, 'Иванов Иван Иванович')

    def test_partial_person_debtor_is_not_replaced_by_corporate_civil_party(self):
        from sro_robot.core.extract import parse, parse_variants_for_review
        corporate = '\nИстец: ООО «Учебная организация» ОГРН 1027700132195'
        variants = ['Должник: Иванова Анна Сергеевна' + corporate,
                    'Заявитель: Иванова Анна Сергеевна' + corporate]
        before, card = parse(variants), parse_variants_for_review(variants)
        self.assertEqual(before.fio_raw.source, 'role_partial')
        self.assertIsInstance(card, DebtorCard)
        self.assertEqual(card.fio_raw.value, before.fio_raw.value)
        self.assertEqual(card.fio_raw.source, 'role_partial')
        self.assertIsNotNone(card.fio_raw.warning)

    def test_new_bankruptcy_anchor_cannot_replace_established_person_debtor(self):
        from sro_robot.core.extract import parse_variants_for_review
        text = ('Должник: Иванов Иван Иванович\n' + 'Синтетическое изложение. ' * 60 +
                'Справочная практика: о признании ООО «Синтетическая ссылка» банкротом.')
        card = parse_variants_for_review([text])
        self.assertIsInstance(card, DebtorCard)
        self.assertEqual(card.fio_raw.value, 'Иванов Иван Иванович')
        self.assertEqual(card.fio_raw.source, 'debtor_role:v1')

    def test_company_plaintiff_or_applicant_does_not_hide_person_address_candidates(self):
        from sro_robot.core.extract import parse, parse_variants_for_review
        details = ('Анкетные сведения: Иванова Анна Сергеевна; личный номер 772881234508; '
                   '112-233-445 95; г. Макетный, ул. Учебная, д. 7, кв. 1.\n')
        for role in ('Истец', 'Заявитель'):
            with self.subTest(role=role):
                text = details + f'{role}: ООО «Учебный кредитор» ОГРН 1027700132195'
                original = [item for item in parse([text]).review_suggestions if item['kind'] == 'application_person']
                card = parse_variants_for_review([text])
                people = [item for item in card.review_suggestions if item['kind'] == 'application_person']
                parties = [item for item in card.review_suggestions if item['kind'] == 'entity_participant']
                self.assertIsInstance(card, DebtorCard)
                self.assertTrue(original)
                self.assertEqual(people, original)
                self.assertEqual(len(parties), 1)
                address = people[0]['fields']['address']
                self.assertEqual(address['value'], 'г. Макетный, ул. Учебная, д. 7, кв. 1')
                self.assertEqual(text[address['source_start']:address['source_end']], address['value'])
                self.assertIsNone(card.fio_raw.value)
                self.assertIsNone(card.address.value)

    def test_entity_defendant_route_retains_all_person_occurrences_without_field_merge(self):
        from sro_robot.core.extract import parse, parse_variants_for_review
        text = ('Анкетные сведения: Иванова Анна Сергеевна; личный номер 772881234508; '
                'г. Макетный, ул. Учебная, д. 7, кв. 1.\n'
                'Ответчик: АНО «Учебное учреждение» (ОГРН 1027700132195)')
        original = [item for item in parse([text]).review_suggestions if item['kind'] == 'application_person']
        card = parse_variants_for_review([text])
        self.assertIsInstance(card, EntityDebtorCard)
        self.assertTrue(original)
        self.assertEqual([item for item in card.review_suggestions if item['kind'] == 'application_person'], original)
        self.assertEqual(card.review_suggestions[:len(original)], original)
        self.assertTrue(any(item['kind'] == 'entity_participant' and item['role'] == 'defendant' for item in card.review_suggestions))
        self.assertIsNone(card.legal_name.value)
        self.assertIsNone(card.inn.value)
        self.assertIsNone(card.address.value)
        entity = next(item for item in card.review_suggestions if item['kind'] == 'entity_participant')
        self.assertNotIn('address', entity['fields'])
        self.assertNotIn('inn', entity['fields'])

    def test_strict_entity_debtor_route_preserves_person_review_candidates(self):
        from sro_robot.core.extract import parse, parse_variants_for_review
        text = ('Анкетные сведения: Иванова Анна Сергеевна; личный номер 772881234508; '
                'г. Макетный, ул. Учебная, д. 7, кв. 1.\n'
                'Должник: ООО «Учебная организация» ОГРН 1027700132195')
        original = [item for item in parse([text]).review_suggestions if item['kind'] == 'application_person']
        card = parse_variants_for_review([text])
        self.assertIsInstance(card, EntityDebtorCard)
        self.assertTrue(original)
        self.assertEqual([item for item in card.review_suggestions if item['kind'] == 'application_person'], original)
        self.assertEqual(card.legal_name.value, 'ООО «Учебная организация»')
        self.assertEqual(card.legal_name.source, 'debtor_entity_role:v1')
        self.assertIsNone(card.address.value)

    def test_role_bound_fields_include_address_and_sources_on_second_page(self):
        text = ('Синтетическая первая страница\fОтветчик: АНО «Пример» '
                'ОГРН 1027700132195, Адрес: 101000, г. Москва, ул. Учебная, д. 5')
        _, items = self.parties(text)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['fields']['address']['value'], '101000, г. Москва, ул. Учебная, д. 5')
        self.assertEqual(items[0]['fields']['address']['source_page'], 2)
        self.assertEqual(items[0]['role_location']['source_page'], 2)

    def test_generic_ogrn_cannot_bind_to_a_narrative_role_mention(self):
        from sro_robot.core.entity_extract import has_entity_participant
        for text in ('Ответчик не явился. В деле упоминается Учебное учреждение (ОГРН 1027700132195).',
                     'Ответчик ссылается на Учебное учреждение (ОГРН 1027700132195).',
                     'Ответчик: не явился. В деле упоминается Учебное учреждение (ОГРН 1027700132195).'):
            self.assertFalse(has_entity_participant(text))

    def test_generic_section_with_multiple_identifiers_stays_unresolved(self):
        from sro_robot.core.entity_extract import has_entity_participant
        stem = '103770013219'; other = stem + str(int(stem) % 11 % 10)
        self.assertFalse(has_entity_participant(f'Ответчик: Учреждение (ОГРН 1027700132195, ОГРН {other})'))

    def test_quoted_claim_words_cannot_invent_participants(self):
        from sro_robot.core.entity_extract import has_entity_participant
        for text in ('ООО «По иску ООО Истец к ООО Ответчик»',
                     'ООО «Учебный бренд по иску ООО Пример к Учебному учреждению (ОГРН 1027700132195)»'):
            self.assertFalse(has_entity_participant(text))

    def test_narrative_recipient_after_claim_purpose_is_not_a_defendant(self):
        for purpose in ('о взыскании долга', 'об обязании передать вещи', 'об истребовании имущества',
                        'о защите исключительных прав', ''):
            with self.subTest(purpose=purpose):
                text = (f'По иску ООО «Учебная сторона» {purpose}. '
                        'Суд указал на письмо к ООО «Иное лицо» (ОГРН 1027700132195).')
                _, items = self.parties(text)
                self.assertEqual([item['role'] for item in items], ['plaintiff'])
                self.assertNotIn('ogrn', items[0]['fields'])
                self.assertEqual(items[0]['fields']['legal_name']['value'], 'ООО «Учебная сторона»')

    def test_claim_header_retains_short_abbreviations_and_quoted_name_punctuation(self):
        text = ('По иску ООО «Истец г. Пример. Учебный» к Учебному учреждению им. А. Б. Макетова '
                '(ОГРН 1027700132195, Адрес: г. Москва, ул. Учебная, д. 1, кв. 2) о защите прав.')
        _, items = self.parties(text)
        self.assertEqual([item['role'] for item in items], ['plaintiff', 'defendant'])
        self.assertEqual(items[1]['fields']['legal_name']['value'], 'Учебному учреждению им. А. Б. Макетова')
        self.assertEqual(items[1]['fields']['ogrn']['value'], '1027700132195')

    def test_organization_mention_and_creditor_claim_are_not_bankruptcy_debtor(self):
        from sro_robot.core.entity_extract import has_explicit_entity_marker
        for text in ('В отношении ООО «Учебная организация» рассмотрен спор.',
                     'О признании требований ООО «Учебный кредитор» обоснованными.',
                     'В отношении ООО «Кредитор» как кредитора по делу о банкротстве гражданина.',
                     'В отношении ООО «Синтетическое банкротство» рассмотрен гражданский спор.',
                     'Название ООО «О банкротстве ООО Пример» не является ролью.'):
            self.assertFalse(has_explicit_entity_marker(text))


if __name__ == "__main__":
    unittest.main()
