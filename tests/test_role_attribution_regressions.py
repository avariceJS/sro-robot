"""Synthetic role and field boundaries for multi-page parse and office review."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.services.fields import BoundAddressConflict, assert_bound_address_matches, review_fields, review_suggestions
from app.services.tasks import REVIEW_SUGGESTIONS_KEY
from sro_robot.core.entity_extract import isolated_review_candidates, parse_entity, review_native_company_completion
from sro_robot.core.extract import parse, parse_file, parse_variants_for_review
from sro_robot.core.mixed_classification import classify_card
from sro_robot.core.models import card_to_fields


CAPTION = (
    "Арбитражный суд Учебной области\nРЕШЕНИЕ\n"
    "Дело № А99-1234/2099\n18.12.2099\n"
)
NAME = "Примерова Елена Максовна"
DEBTOR_INN = "990014232035"
MANAGER_INN = "990004321007"
MANAGER_PAGE = (
    f"ИНН: {MANAGER_INN}\nСНИЛС: 112-233-445 95\n"
    "Адрес регистрации: г. Учебный, ул. Макетная, д. 8\n"
    "Финансовый управляющий приступает к исполнению обязанностей."
)
COMPANY = 'ООО «Учебное предприятие»'
COMPANY_INN = "9900142325"
COMPANY_OGRN = "1999900000010"
OTHER_COMPANY_PAGE = (
    "ИНН: 9900243122, ОГРН: 1999900000021, КПП: 999901999\n"
    "Адрес регистрации: г. Учебный, ул. Макетная, д. 12\n"
    "Конкурсный управляющий приступает к исполнению обязанностей."
)


def office_fields(card):
    task = SimpleNamespace(scenario="person_card", recognized=card_to_fields(card), values={})
    return {field.attr: field for field in review_fields(task)}


class RoleAttributionRegressions(unittest.TestCase):
    def test_saved_compound_address_suggestion_is_cleaned_for_review_only(self):
        address = "г. Учебный, ул. Макетная, д. 8"
        old_value = f"проживания): {address}"
        fields = {
            "last_name": {"value": "Макетова"},
            "first_name": {"value": "Анна"},
            "middle_name": {"value": "Петровна"},
            "address": {"value": old_value, "confidence": 0.6, "source_boxes": [{"page": 1}],
                        "source_excerpt": f"адрес регистрации (проживания): {address}; ИНН:"},
            "address_kind": {"value": "registration"},
        }
        saved = {"kind": "application_person", "fields": fields, "copyable_fields": list(fields)}
        task = SimpleNamespace(scenario="person_card", recognized={REVIEW_SUGGESTIONS_KEY: [saved]}, values={})

        shown = {field.attr: field.value for field in review_fields(task)}
        self.assertEqual((shown["address"], shown["address_kind"]), (address, ""))
        proposal = review_suggestions(task)[0]
        self.assertEqual(proposal["fields"]["address"]["source_boxes"], [])
        self.assertNotIn("address_kind", proposal["copyable_fields"])
        self.assertEqual(fields["address"]["value"], old_value)
        self.assertEqual(fields["address_kind"]["value"], "registration")

        fields["address"]["source_case_number"] = "А99-1234/2099"
        task.recognized["case_number"] = {"value": "А99-1234/2099"}
        for value in (address, old_value):
            with self.assertRaises(BoundAddressConflict):
                assert_bound_address_matches(task, {"address": value, "case_number": "А99-9876/2099"})

        task.values = {"address": "Введённый сотрудником адрес", "address_kind": "actual"}
        shown = {field.attr: field.value for field in review_fields(task)}
        self.assertEqual((shown["address"], shown["address_kind"]), (task.values["address"], "actual"))

    def test_opening_filer_uses_literal_name_and_the_linked_caption_biography(self):
        nominative = "Примеров Иван Сергеевич"
        genitive = "Примерова Ивана Сергеевича"
        address = "123456, Учебная область, с. Примерное, ул. Садовая, д. 17"
        caption = (
            CAPTION.replace("РЕШЕНИЕ", "ОПРЕДЕЛЕНИЕ")
            + f"Судья, ознакомившись с заявлением {genitive} "
              f"(дата рождения: 09.09.1980; место рождения: с. Учебное; "
              f"адрес регистрации: {address}; ИНН {DEBTOR_INN}, СНИЛС 112-233-445 95) "
              "о признании его несостоятельным (банкротом),\n"
        )
        findings = (
            f"УСТАНОВИЛ:\n{nominative} (далее – должник) 01.12.2099 "
            "(через систему «Мой Арбитр») обратился в Арбитражный суд Учебной области "
            "с заявлением о признании себя несостоятельным (банкротом).\n"
        )
        order = (
            "\f\nОПРЕДЕЛИЛ:\n"
            f"1. Принять заявление {genitive} о признании его несостоятельным (банкротом) к производству.\n"
            "2. Назначить судебное заседание на 21.12.2099."
        )
        source = caption + findings + order
        card = parse([source])
        self.assertIsNone(card.fio_raw.value)
        candidate, = [item for item in card.review_suggestions if item.get("role") == "debtor"]
        fields = candidate["fields"]
        self.assertEqual(fields["fio"]["value"], nominative)
        for key, value in (("inn", DEBTOR_INN), ("snils", "112-233-445 95"),
                           ("address", address), ("address_kind", "registration")):
            with self.subTest(key=key):
                self.assertEqual(fields[key]["value"], value)
                self.assertEqual(fields[key]["source_page"], 1)
                self.assertIn(key, candidate["copyable_fields"])
        linked = SimpleNamespace(
            scenario="person_card",
            recognized={**card_to_fields(card), REVIEW_SUGGESTIONS_KEY: card.review_suggestions}, values={},
        )
        shown = {field.attr: field.value for field in review_fields(linked)}
        self.assertEqual((shown["last_name"], shown["inn"], shown["snils"], shown["address"], shown["address_kind"]),
                         ("Примеров", DEBTOR_INN, "112-233-445 95", address, "registration"))

        for label, place, shown_address in (("адрес регистрации", "г. Учебный", ""),
                                             ("адрес", address, address)):
            variant = source.replace("к производству.", "и возбудить производство по делу о банкротстве.")
            variant = variant.replace(f"адрес регистрации: {address}", f"{label}: {place}")
            parsed = parse([variant])
            linked.recognized = {**card_to_fields(parsed), REVIEW_SUGGESTIONS_KEY: parsed.review_suggestions}
            values = {field.attr: field.value for field in review_fields(linked)}
            self.assertEqual((values["inn"], values["snils"], values["address"], values["address_kind"]),
                             (DEBTOR_INN, "112-233-445 95", shown_address, ""))

        for unsafe in (
            source.replace("(далее – должник)", "(далее – кредитор)"),
            source.replace("01.12.2099 (через", "31.11.2099 (через"),
            caption + findings + order.replace(genitive, "Образцова Марка Львовича"),
            caption + findings + order.replace("Принять заявление", "Отказать в принятии заявления"),
            caption + findings + order.replace("Принять заявление", "Принять заявление кредитора"),
            caption + findings + order.replace("к производству", "к сведению"),
            caption + findings + order.replace("к производству", "и передать по подсудности"),
            source.replace("место рождения: с. Учебное;", "место рождения: с. Учебное\nМакетов Марк Львович;"),
            source.replace("место рождения: с. Учебное;", "место рождения: с. Учебное; место рождения: с. Макетное;"),
            source.replace("место рождения: с. Учебное;", "место рождения: с. Учебное\nЧжоу Вэй Цзюнь;"),
            source.replace("ул. Садовая, д. 17", "ул. Садовая\nМакетов Марк Львович, д. 17"),
            source.replace("ул. Садовая, д. 17", "ул. Садовая\nЧжоу Вэй Цзюнь, д. 17"),
            "В апелляционной жалобе заявитель указал следующее:\n" + source,
            caption + findings + order.replace("1. Принять", "1. «Принять").replace("производству.", "производству.»"),
            caption + findings + "«\n" + order + "»",
            source + "\nДело № А99-4321/2099\n",
        ):
            with self.subTest(unsafe=unsafe):
                self.assertFalse(any(item.get("role") == "debtor" and "snils" in item["fields"]
                                     for item in parse([unsafe]).review_suggestions))

    def test_geographical_name_does_not_close_the_persons_requisites(self):
        raw_address = "Северная Учебная Республика, Учебный район,, г. Примерный, ул. Садовая,\nд. 17А"
        address = " ".join(raw_address.replace(",,", ",").split())
        for prefix in ("Рассмотрев заявление", "В судебном заседании рассматривались сведения о гражданке"):
            text = (
                f"{CAPTION}{prefix} {NAME} (дата рождения: 09.09.1980; "
                f"адрес регистрации: {raw_address}; ИНН {DEBTOR_INN}; СНИЛС 112-233-445 95)."
            )
            card = parse([text])
            task = SimpleNamespace(
                scenario="person_card",
                recognized={**card_to_fields(card), REVIEW_SUGGESTIONS_KEY: card.review_suggestions},
                values={},
            )
            fields = {field.attr: field for field in review_fields(task)}
            self.assertEqual(fields["inn"].value, DEBTOR_INN)
            self.assertEqual(fields["snils"].value, "112-233-445 95")
            self.assertEqual(fields["address_kind"].value, "registration")
            self.assertEqual(fields["address"].value, address)
            self.assertEqual(text[fields["address"].source_start:fields["address"].source_end], raw_address)
            self.assertIsNone(card.inn.value)
            self.assertIsNone(card.address.value)
            for other in (
                text.replace("Северная Учебная Республика", "Макетов Марк Львович"),
                text.replace("Учебный район", "Макетов Марк Львович район"),
                text.replace("ул. Садовая,", "ул. Садовая\nМакетов Марк Львович,"),
                text.replace("ул. Садовая,", "ул. Садовая\nМакетов Марк,"),
                text.replace("ул. Садовая,", "ул. Садовая\nЧжоу Вэй Цзюнь,"),
                text.replace("ул. Садовая,", "ул. Садовая\nНуриддин Журабек Шодмонзода,"),
                text.replace("Учебный район", "Чжоу Вэй Цзюнь район"),
                text.replace("Учебный район", "Хасан Магомед Мусаевич район"),
                text.replace(f"; ИНН {DEBTOR_INN}", f"; представитель Макетов Марк Львович, ИНН {DEBTOR_INN}"),
                text.replace(f"; ИНН {DEBTOR_INN}", f"\fИНН {DEBTOR_INN}"),
            ):
                for item in parse([other]).review_suggestions:
                    if item["fields"]["fio"]["value"] == NAME:
                        self.assertNotIn("inn", item["fields"])
                        self.assertNotIn("snils", item["fields"])

    def test_registration_locality_without_building_remains_a_literal_review_suggestion(self):
        locality = "г. Учебный, Учебный район, Учебная область"
        text = f"{CAPTION}Рассмотрев заявление {NAME} (адрес регистрации:\n{locality}; СНИЛС 112-233-445 95)"
        card = parse([text])
        suggestion = next(item for item in card.review_suggestions if "address" in item["fields"])
        address = suggestion["fields"]["address"]
        self.assertEqual(address["value"], locality)
        self.assertEqual(text[address["source_start"]:address["source_end"]], locality)
        self.assertEqual(suggestion["fields"]["address_kind"]["value"], "registration")
        self.assertNotIn("address", suggestion["copyable_fields"])
        self.assertNotIn("address_kind", suggestion["copyable_fields"])
        self.assertIsNone(card.address.value)
        city_card = parse([text.replace(locality, "г. Учебный")])
        city_task = SimpleNamespace(
            scenario="person_card",
            recognized={**card_to_fields(city_card), REVIEW_SUGGESTIONS_KEY: city_card.review_suggestions},
            values={},
        )
        self.assertTrue(city_card.review_suggestions[0]["fields"]["address"]["review_only"])
        visible_fields = {field.attr: field.value for field in review_fields(city_task)}
        self.assertEqual(visible_fields["address"], "")
        self.assertEqual(visible_fields["address_kind"], "")
        self.assertFalse(any("address" in item["fields"] for item in parse([
            text.replace(locality, "в материалах указана только Учебная область"),
        ]).review_suggestions))

    def test_explicit_extension_corroborates_same_case_judgment_for_review_only(self):
        caption = CAPTION.replace("РЕШЕНИЕ", "ОПРЕДЕЛЕНИЕ") + "УСТАНОВИЛ:\n"
        address = "654321, г. Учебный, ул. Макетная, д. 8, кв. 21"
        judgment = (
            "Решением Арбитражного суда Учебной области от 01.08.2099 "
            "(резолютивная часть объявлена от 29.07.2099) по делу А99-1234/2099 "
            f"{NAME} (дата рождения: 09.09.1980; место рождения: г. Учебный; "
            f"адрес регистрации: {address}; страховой номер (СНИЛС): 112-233-445 95; "
            f"ИНН {DEBTOR_INN}) признана несостоятельной (банкротом).\n"
            f"Финансовым управляющим утверждён Макетов Марк Львович (ИНН {MANAGER_INN}).\n"
        )
        order = ("ОПРЕДЕЛИЛ:\nПродлить срок процедуры реализации имущества гражданки "
                 "Примеровой Елены Максовны на один месяц.\n")
        for boundary in (
            "\n",
            'Член ассоциации «Саморегулируемая организация арбитражных управляющих «Учебная»\n\f',
            '«Саморегулируемая организация арбитражных управляющих «Учебная» России».\n\f',
        ):
            source = caption + judgment + boundary + order
            card = parse([source])
            self.assertIsNone(card.fio_raw.value)
            self.assertIsNone(card.inn.value)
            task = SimpleNamespace(
                scenario="person_card",
                recognized={**card_to_fields(card), REVIEW_SUGGESTIONS_KEY: card.review_suggestions},
                values={},
            )
            fields = {field.attr: field for field in review_fields(task)}
            self.assertEqual(fields["inn"].value, DEBTOR_INN)
            self.assertEqual(fields["snils"].value, "112-233-445 95")
            self.assertEqual(fields["address_kind"].value, "registration")
            self.assertEqual(fields["address"].value, address)
            self.assertEqual(fields["address"].evidence_status, "uncertain")
            self.assertEqual(source[fields["address"].source_start:fields["address"].source_end], address)
        for source in (
            caption + judgment.replace("А99-1234", "А99-9800") + order,
            caption + judgment.replace("01.08.2099", "19.12.2099") + order,
            caption + judgment + order.replace("Примеровой Елены Максовны", "Макетова Марка Львовича"),
            caption + judgment + "«Цитата предыдущего акта\f" + order + "»",
            caption + judgment + order + order.split("\n", 1)[1],
            caption + "«\n" + judgment + "»\n" + order,
            caption + "«Цитата старого решения\f" + judgment + "»\n" + order,
            caption + judgment + "Предыдущее решение приведено ниже.\n" + order,
            caption + judgment + "В другом деле суд указал:\f\n" + order,
            caption.replace("УСТАНОВИЛ:", "Доводы апелляционной жалобы:\f\nУСТАНОВИЛ:") + judgment + order,
            caption + judgment + '«Саморегулируемая организация арбитражных управляющих «Учебная» '
                                 'высказалась об ином акте.\f\n' + order + "»",
            caption + judgment + "Указанное решение отменено.\n" + order,
            caption + judgment + "Решение Арбитражного суда Учебной области от 01.08.2099 отменено.\n" + order,
            caption + judgment.replace(MANAGER_INN, DEBTOR_INN) + order,
            caption + judgment.replace(MANAGER_INN, DEBTOR_INN).replace(
                "Финансовым управляющим утверждён", "Утверждён финансовым управляющим",
            ) + order,
            caption + "19.12.2099\n" + judgment + order,
            caption + judgment + "\fОПРЕДЕЛЕНИЕ\n" + order,
            caption + judgment.replace("112-233-445 95", "112-233-445 96") + order,
        ):
            self.assertFalse(any(item.get("role_location") for item in parse([source]).review_suggestions))

    def test_past_appointment_excludes_shared_practitioner_identifiers(self):
        debtor = CAPTION + f"УСТАНОВИЛ:\nДолжник: {NAME}, ИНН {DEBTOR_INN}, СНИЛС 112-233-445 95.\n"
        judgment = (
            "Решением Арбитражного суда Учебной области от 01.08.2099 по делу А99-1234/2099 "
            f"{NAME} (дата рождения: 09.09.1980; ИНН {DEBTOR_INN}) признана несостоятельной (банкротом)"
        )
        order = "\nОПРЕДЕЛИЛ:\nНазначить судебное заседание."

        def read(recital):
            return parse([debtor + recital + order])

        for wording in ("Финансовым управляющим утверждён", "Утверждён финансовым управляющим"):
            manager = (
                f"{judgment}, введена процедура реализации имущества сроком до 31.12.2099, "
                f"{wording} Макетов Марк Львович (ИНН {DEBTOR_INN}; страховой номер (СНИЛС): 112-233-445 95)."
            )
            card = read(manager)
            self.assertEqual(card.fio_raw.value, NAME)
            self.assertIsNone(card.inn.value)
            self.assertIsNone(card.snils.value)
            self.assertIn("назначенного управляющего", card.inn.warning)
            self.assertIn("назначенного управляющего", card.snils.warning)
            self.assertEqual(read(f"«{manager}»").inn.value, DEBTOR_INN)
            self.assertEqual(read(f"«Цитата\f{manager}»").inn.value, DEBTOR_INN)
            for context in (
                "Определением по делу № А99-9800/2099 ",
                "Суд отклонил довод жалобы о том, что ",
                "В апелляционной жалобе заявитель ошибочно указал, что ",
                "В апелляционной жалобе заявитель указал следующее: Срок процедуры истёк.\n",
                "В обоснование жалобы заявитель приводит следующие доводы:\nСрок процедуры истёк.\n\f",
                "Заявитель в апелляционной жалобе указывает следующее:\n",
                "Доводы апелляционной жалобы:\n\f\n",
            ):
                unrelated = read(context + manager)
                self.assertEqual(unrelated.inn.value, DEBTOR_INN)
                self.assertEqual(unrelated.snils.value, "112-233-445 95")
            mixed = read(manager.replace("(ИНН", f"(должник {NAME}, ИНН"))
            self.assertEqual(mixed.inn.value, DEBTOR_INN)
            self.assertEqual(mixed.snils.value, "112-233-445 95")
            with_registry = manager.replace("95).", "95; номер в реестре арбитражных управляющих 42).")
            self.assertIsNone(read(with_registry).inn.value)
            opinion = manager.replace("до 31.12.2099, ", "до 31.12.2099, по мнению заявителя, ")
            self.assertEqual(read(opinion).inn.value, DEBTOR_INN)
            reported_finding = debtor.replace("УСТАНОВИЛ:", "Доводы апелляционной жалобы:\f\nУСТАНОВИЛ:")
            self.assertEqual(parse([reported_finding + manager + order]).inn.value, DEBTOR_INN)
            attachment = parse([debtor + order + "\nСудья.\f\nПриложение.\n" + manager])
            self.assertEqual(attachment.inn.value, DEBTOR_INN)
            self.assertEqual(attachment.snils.value, "112-233-445 95")

    def test_wrapped_address_with_glued_locality_reaches_the_review_form(self):
        for locality in ("г.Макетный", "пос.Учебный", "с.Примерное", "г.Нижний Новгород"):
            with self.subTest(locality=locality):
                tail = f"{locality}, ул. С. Тестовая, д. 123/2, кв. 105"
                raw = f"{CAPTION}Рассмотрев заявление {NAME} (адрес проживания: 654321,\n{tail}, ИНН {DEBTOR_INN})"
                card = parse([raw])
                task = SimpleNamespace(
                    scenario="person_card",
                    recognized={**card_to_fields(card), REVIEW_SUGGESTIONS_KEY: card.review_suggestions},
                    values={},
                )
                fields = {field.attr: field for field in review_fields(task)}
                self.assertIsNone(card.address.value)
                self.assertEqual(fields["address"].value, f"654321, {tail}")
                self.assertEqual(fields["address_kind"].value, "actual")
                self.assertEqual(fields["address"].evidence_status, "uncertain")
                self.assertEqual(raw[fields["address"].source_start:fields["address"].source_end], f"654321,\n{tail}")

    def test_glued_locality_does_not_consume_a_foreign_person_or_sentential_address(self):
        prefix = f"{CAPTION}Должник: {NAME}, ИНН {DEBTOR_INN}\nАдрес проживания: 654321,\n"
        for line in (
            "г.Макетов Марк, ул. С. Тестовая, д. 123/2",
            "г.Копия направлена по адресу ул. С. Тестовая, д. 123/2",
            "г.Макетный. Корреспонденция направлена по адресу ул. С. Тестовая, д. 123/2",
            "г.Макетный, ул. С. Тестовая. Корреспонденция направлена по адресу ул. Примерная, д. 123/2",
            "г.Макетный,\nул. С. Тестовая. Корреспонденция направлена по адресу ул. Примерная, д. 123/2",
            "г.Макетный, ул. С. Тестовая. Д. 123/2 — реквизит иного адреса",
        ):
            with self.subTest(line=line):
                card = parse([prefix + line])
                self.assertIsNone(card.address.value)
                self.assertIsNone(card.address_kind.value)
                review = parse([f"{CAPTION}Рассмотрев заявление {NAME} (адрес проживания: 654321,\n{line}, ИНН {DEBTOR_INN})"])
                self.assertFalse(any("address" in item["copyable_fields"] for item in review.review_suggestions))

    def test_prior_page_practitioner_does_not_obscure_explicit_debtor(self):
        text = CAPTION + f"Финансовый управляющий\fДолжник: {NAME}, ИНН: {DEBTOR_INN}"

        card = parse([text])

        self.assertEqual(card.inn.value, DEBTOR_INN)
        self.assertEqual(card.inn.source_page, 2)

    def test_judge_or_certificate_closes_requisites_on_same_page(self):
        for boundary in ("Судья А.Б. Макетов", "Подписано электронной подписью."):
            with self.subTest(boundary=boundary):
                card = parse([CAPTION + f"Должник: {NAME}\n{boundary}\nИНН: {MANAGER_INN}"])

                self.assertEqual(card.fio_raw.value, NAME)
                self.assertIsNone(card.inn.value)

    def test_named_practitioner_requisites_are_withheld_even_if_repeated_under_debtor(self):
        appointment = ("РЕШИЛ:\n2. Утвердить финансовым управляющим Макетова Марка Львовича "
                       f"(ИНН {MANAGER_INN}, СНИЛС 112-233-445 95).")
        for debtor_inn in (MANAGER_INN, DEBTOR_INN):
            text = (CAPTION + f"рассмотрев заявление Примеровой Елены Максовны (ИНН {debtor_inn}).\n"
                    f"Должник: {NAME} (ИНН {debtor_inn}, СНИЛС 112-233-445 95).\f{appointment}")
            with self.subTest(debtor_inn=debtor_inn):
                card = parse([text])

                self.assertEqual(card.fio_raw.value, NAME)
                self.assertIsNotNone(card.snils.warning)
                self.assertIsNone(card.snils.value)
                self.assertNotEqual(office_fields(card)["inn"].value, MANAGER_INN)
                self.assertEqual(card.inn.value, None if debtor_inn == MANAGER_INN else DEBTOR_INN)
                for occurrence in card.review_suggestions:
                    self.assertNotEqual(occurrence["fields"].get("inn", {}).get("value"), MANAGER_INN)

    def test_practitioner_role_order_and_mixed_case_ocr_labels(self):
        person = f"Макетова Марка Львовича (Инн: {MANAGER_INN})"
        debtor = CAPTION + f"Должник: {NAME} (ИНН {MANAGER_INN}).\n"
        for clause in (f"Утвердить конкурсным управляющим {person}.",
                       f"Утвердить {person} конкурсным управляющим."):
            with self.subTest(clause=clause):
                self.assertIsNone(parse([debtor + "\f" + clause]).inn.value)
                self.assertEqual(parse([debtor + "\fЦитата: «\n" + clause + "\n»"]).inn.value, MANAGER_INN)

    def test_appointment_context_does_not_turn_the_manager_into_the_debtor(self):
        for gap in (' ', '\n'):
            with self.subTest(gap=gap):
                clause = ('2. Утвердить финансовым управляющим в деле о банкротстве' + gap
                          + f'должника Макетова Марка Львовича (ИНН {MANAGER_INN}).')
                no_debtor_inn = parse([CAPTION + clause])
                self.assertIsNone(no_debtor_inn.fio_raw.value)
                self.assertIsNone(no_debtor_inn.inn.value)
                with_debtor = parse([CAPTION + f'Должник: {NAME}, ИНН {DEBTOR_INN}.\n' + clause])
                self.assertEqual(with_debtor.fio_raw.value, NAME)
                self.assertEqual(with_debtor.inn.value, DEBTOR_INN)
                self.assertTrue(all(x['fields'].get('inn', {}).get('value') != MANAGER_INN
                                    for x in with_debtor.review_suggestions))

    def test_only_self_reference_makes_the_applicant_the_debtor(self):
        for pronoun, is_self in (("себя", True), ("его", False), ("её", False), ("ее", False)):
            with self.subTest(pronoun=pronoun):
                card = parse([CAPTION + f"заявление Примеровой Елены Максовны о признании {pronoun} банкротом."])

                self.assertEqual(bool(card.fio_raw.value), is_self)

    def test_later_page_does_not_supply_unbound_debtor_attributes(self):
        text = CAPTION + f"Должник: {NAME}\f" + MANAGER_PAGE

        card = parse([text])

        self.assertEqual(card.fio_raw.value, NAME)
        self.assertEqual(card.fio_raw.source_page, 1)
        for attr in ("inn", "snils", "address", "address_kind"):
            with self.subTest(attr=attr):
                self.assertIsNone(getattr(card, attr).value)

    def test_raster_worker_entrypoint_and_office_form_do_not_inherit_later_page_inn(self):
        text = CAPTION + f"Должник: {NAME}\f" + MANAGER_PAGE

        def two_ocr_pages(_path, *, budget, **_kwargs):
            budget.ocr_pages.update({1, 2})
            return [text]

        with patch("sro_robot.core.ocr.recognize", side_effect=two_ocr_pages):
            card = parse_file("synthetic-two-page-scan.pdf")

        self.assertEqual(card.fio_raw.source, "role_partial")
        fields = office_fields(card)
        self.assertEqual(fields["first_name"].value, "Елена")
        for attr in ("inn", "snils", "address"):
            with self.subTest(attr=attr):
                self.assertEqual(fields[attr].value, "")
                self.assertIsNone(fields[attr].source_page)

    def test_repeated_debtor_with_attributes_preserves_same_page_evidence(self):
        text = CAPTION + (
            f"Должник: {NAME}\nДолжник: {NAME}, ИНН: {DEBTOR_INN}\f" + MANAGER_PAGE
        )

        card = parse([text])

        self.assertEqual(card.fio_raw.value, NAME)
        self.assertEqual(card.inn.value, DEBTOR_INN)
        self.assertEqual(card.inn.source, "debtor_role:v1")
        self.assertEqual(card.inn.source_page, 1)
        self.assertEqual(text[card.inn.source_start:card.inn.source_end], DEBTOR_INN)

    def test_debtor_label_or_name_cannot_join_across_the_page_break(self):
        for split in (f"Должник:\f{NAME}", "Должник: Примерова\fЕлена Максовна",
                      f"{NAME}\f(далее — должник)"):
            with self.subTest(split=split):
                card = parse([CAPTION + split + f", ИНН: {MANAGER_INN}"])

                self.assertIsNone(card.fio_raw.value)
                self.assertIsNone(card.inn.value)

    def test_same_page_judicial_signatory_cannot_supply_debtor_inn(self):
        sections = ("Судья А.Б. Макетов", "Подписано электронной подписью.")
        for section in sections:
            with self.subTest(section=section):
                card = parse([CAPTION + f"Должник: {NAME}\n{section}\nИНН: {MANAGER_INN}"])

                self.assertEqual(card.fio_raw.value, NAME)
                self.assertIsNone(card.inn.value)

    def test_review_candidate_never_copies_other_page_identifier(self):
        for context in ("рассмотрев заявление Примеровой Елены Максовны",
                        f"Физическое лицо: {NAME}"):
            with self.subTest(context=context):
                card = parse([CAPTION + context + "\f" + MANAGER_PAGE])

                self.assertTrue(card.review_suggestions)
                for occurrence in card.review_suggestions:
                    for attr in ("inn", "snils", "address", "address_kind"):
                        self.assertNotIn(attr, occurrence["fields"])
                        self.assertNotIn(attr, occurrence["copyable_fields"])
                self.assertEqual(office_fields(card)["inn"].value, "")


class EntityPageAttributionRegressions(unittest.TestCase):
    def test_court_signature_closes_company_registry_section(self):
        text = CAPTION + f"Должник: {COMPANY}\nСудья А.Б. Макетов\nИНН: {COMPANY_INN}"

        card = parse_entity([text])

        self.assertEqual(card.legal_name.value, COMPANY)
        self.assertIsNone(card.inn.value)

    def test_other_page_cannot_supply_company_or_entrepreneur_identifiers(self):
        subjects = (
            (COMPANY, "legal_entity", "legal_name", OTHER_COMPANY_PAGE),
            (f"ИП {NAME}", "sole_proprietor", "debtor_name", MANAGER_PAGE),
        )
        for subject, kind, field, following_page in subjects:
            with self.subTest(kind=kind):
                card = parse_variants_for_review([CAPTION + f"Должник: {subject}\f" + following_page])

                self.assertEqual(card.entity_kind.value, kind)
                self.assertEqual(getattr(card, field).source_page, 1)
                self.assertIsNone(card.inn.value)
                self.assertIsNone(card.ogrn.value)
                self.assertIsNone(card.address.value)
                self.assertTrue(card.review_suggestions)
                for occurrence in card.review_suggestions:
                    self.assertNotIn("inn", occurrence["fields"])

    def test_same_page_registry_values_survive_conflicting_later_page(self):
        text = CAPTION + (
            f"Должник: {COMPANY}\nИНН: {COMPANY_INN}\nОГРН: {COMPANY_OGRN}\f"
            + OTHER_COMPANY_PAGE
        )

        card = parse_entity([text])

        self.assertEqual(card.legal_name.value, COMPANY)
        for field, expected in ((card.inn, COMPANY_INN), (card.ogrn, COMPANY_OGRN)):
            self.assertEqual(field.value, expected)
            self.assertEqual(field.source, "debtor_entity_role:v1")
            self.assertEqual(field.source_page, 1)
            self.assertEqual(text[field.source_start:field.source_end].strip(), expected)
        self.assertIsNone(card.kpp.value)
        self.assertIsNone(card.address.value)

    def test_civil_organization_preserves_role_without_later_page_fields(self):
        text = CAPTION + f"Ответчик: {COMPANY}\f" + OTHER_COMPANY_PAGE

        card = parse_variants_for_review([text])

        self.assertIsNone(card.legal_name.value)
        participants = [item for item in card.review_suggestions if item["kind"] == "entity_participant"]
        self.assertEqual(len(participants), 1)
        item = participants[0]
        self.assertEqual(item["role"], "defendant")
        self.assertEqual(item["fields"]["legal_name"]["value"], COMPANY)
        for attr in ("inn", "ogrn", "kpp", "address"):
            self.assertNotIn(attr, item["fields"])
            self.assertNotIn(attr, item["copyable_fields"])

    def test_entity_role_and_organization_cannot_join_across_page_break(self):
        fragments = (f"Должник:\f{COMPANY}", f"{COMPANY}\f(далее — должник)")
        for fragment in fragments:
            with self.subTest(fragment=fragment):
                card = parse_entity([CAPTION + fragment + f" ИНН: {COMPANY_INN}"])

                self.assertIsNone(card.entity_kind.value)
                self.assertIsNone(card.inn.value)

    def test_completion_clause_cannot_borrow_registry_block_from_next_page(self):
        text = (
            f"ОПРЕДЕЛЕНИЕ\nОПРЕДЕЛИЛ:\nЗавершить конкурсное производство в отношении {COMPANY}"
            f"\f(ИНН {COMPANY_INN}, ОГРН {COMPANY_OGRN})."
        )

        self.assertEqual(isolated_review_candidates([text]), [])
        self.assertEqual(len(isolated_review_candidates([text.replace("\f", " ")])), 1)

    def test_native_company_completion_keeps_the_registry_pair_before_the_page_break(self):
        case = "А99-1234/2099"
        running_header = f"2 {case}\n"
        text = (
            CAPTION.replace("РЕШЕНИЕ", "ОПРЕДЕЛЕНИЕ")
            + "Судья Арбитражного суда Учебной области Тестов И. И.,\n"
              "рассмотрев отчёт управляющего о завершении конкурсного производства,\nУСТАНОВИЛ:\n"
            + "Участники представили письменные пояснения по делу. " * 7
            + "\nОПРЕДЕЛИЛ:\n"
              f"Завершить конкурсное производство в отношении {COMPANY} (ИНН {COMPANY_INN}, ОГРН {COMPANY_OGRN}, "
              "состоит на учете в Межрайонной инспекции Федеральной налоговой службы № 9 по Учебной области по\f"
            + running_header
            + "юридическому адресу: 100001, Учебная область, г. Учебный, ул. Учебная, дом 10).\n"
            + "Участники представили письменные пояснения по делу. " * 4
            + "\f"
        )
        with (
            patch("sro_robot.core.ocr._pdf_page_metadata", return_value=(2, [])),
            patch("sro_robot.core.ocr.pdf_text_layer", return_value=text) as text_layer,
            patch("sro_robot.core.ocr._load_pdf_pages") as raster,
        ):
            card = parse_file("synthetic-native-company-completion.pdf", expected_kad_case=case)
            self.assertEqual(classify_card(card).reason, "review_entity_candidate")
            self.assertEqual((card.legal_name.value, card.inn.value, card.ogrn.value),
                             (COMPANY, COMPANY_INN, COMPANY_OGRN))
            self.assertIsNone(card.address.value)
            candidate, = card.review_suggestions
            self.assertEqual((candidate["role"], candidate["review_only"]), ("debtor", True))
            for name in ("legal_name", "inn", "ogrn"):
                self.assertEqual(candidate["fields"][name]["source_page"], 1)
                self.assertTrue(candidate["fields"][name]["warning"])
            self.assertEqual(isolated_review_candidates([text]), [])
            split_docket = text.replace(running_header, "2 А99-1234/\f2099\n")
            self.assertIsNone(review_native_company_completion(card, split_docket))
            wrong_case = parse_file("synthetic-native-company-completion.pdf", expected_kad_case="А42-111/2099")
            self.assertFalse(any(item["kind"] == "entity_candidate" for item in wrong_case.review_suggestions))
            moved_registry = text.replace("по\f" + running_header, "по\n", 1).replace(
                "ОГРН ", "\f" + running_header + "ОГРН ", 1,
            )
            for other in (
                moved_registry,
                text.replace(running_header, "2 А42-4321/2099\n"),
                text.replace(running_header, f"2 {case}"),
                text.replace("состоит на учете", "представитель указал"),
                text.replace("ОПРЕДЕЛИЛ:", "Конкурсный управляющий просит утвердить проект определения следующего содержания:\nОПРЕДЕЛИЛ:"),
                text.replace("ОПРЕДЕЛИЛ:", "Суд приводит содержание резолютивной части определения:\nОПРЕДЕЛИЛ:"),
                text.replace("ОПРЕДЕЛИЛ:", "Ниже приводится определение в части вывода суда.\nОПРЕДЕЛИЛ:"),
                text.replace("дом 10).", "дом 10."),
                text.replace("ул. Учебная", "представитель ООО «Другая сторона»"),
                text.replace("юридическому адресу:", "место судебного заседания:"),
                text.replace(").\nУчастники", f").\nЗавершить конкурсное производство в отношении {COMPANY}.\nУчастники"),
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    held = parse_file("synthetic-native-company-completion.pdf", expected_kad_case=case)
                    self.assertFalse(any(item["kind"] == "entity_candidate" for item in held.review_suggestions))
        raster.assert_not_called()




class ReportedCompanyDebtorTests(unittest.TestCase):
    def test_reported_and_requested_roles_do_not_replace_current_person(self):
        header = "ОПРЕДЕЛЕНИЕ\nДело № А99-1234/2099\nДолжник: Иванов Иван Иванович\n"
        for context in ("В другом деле ранее суд указал:", "Заявитель просит считать следующим участником:",
                        "Заявитель просит:\n1. Назначить рассмотрение вопроса.",
                        "Заявитель просит\n1. Назначить рассмотрение вопроса.",
                        "В другом деле ранее суд указал:\nТекст продолжается. В настоящем деле",
                        "В другом деле ранее суд указал:\nООО «Другая фирма»\nУСТАНОВИЛ:"):
            for role in ("Должник: ООО «Учебное общество»", "ООО «Учебное общество» (далее — должник)"):
                text = header + context + "\n" + role
                card = parse_variants_for_review([text, text])
                self.assertEqual(card.fio, "Иванов Иван Иванович")

    def test_return_to_court_order_after_numbered_request(self):
        from sro_robot.core.extract import _party_context_current

        request = "Заявитель просит:\n1. Назначить заседание.\n2. Направить документы.\n"
        finding = "Заявление подано должником в порядке пункта 1 статьи 213.4 Федерального закона «О несостоятельности (банкротстве)».\n"
        heading = "Руководствуясь статьями 120, 185 Кодекса, арбитражный суд\nОПРЕДЕЛИЛ:\n"
        order = finding + heading
        for text, expected in ((request + order, True), (request + heading, False), (request + "ОПРЕДЕЛИЛ:\n", False),
                               (request + "3. Признать, что " + order, False),
                               (request + "Суд отклонил довод о том, что\n" + order, False),
                               (request + "3.\n" + order, False),
                               (request + "Приложен проект определения.\n" + order, False),
                               ("В другом деле ранее суд указал:\n" + request + order, False),
                               (request + "«" + order + "»\n", False),
                               (request + order + "Заявитель повторно просит:\n", False)):
            self.assertEqual(_party_context_current(text, len(text), filing_order=True), expected)

    def test_current_finding_after_closed_quote_retains_organization(self):
        for resumption in ("УСТАНОВИЛ:", "Суд установил:", "В настоящем деле"):
            text = ('Дело № А99-1234/2099\nВ другом деле ранее суд указал:\n«Приведена выдержка.»\n\n'
                    + resumption + '\nДолжник: ООО «Учебное общество»\n')
            card = parse_variants_for_review([text, text])
            self.assertEqual(card.entity_kind.value, "legal_entity")
            self.assertIn("Учебное", card.legal_name.value)


if __name__ == "__main__":
    unittest.main()
