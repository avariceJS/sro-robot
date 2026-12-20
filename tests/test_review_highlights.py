"""Synthetic source ownership and geometry for review-only marks."""
from copy import deepcopy
import unittest

from app.services.review_highlights import page_highlights


def fields(**values):
    return {key: {"value": value} for key, value in values.items()}


def lines(text):
    return [[dict(text=word, x=i / 100, y=j / 100, width=.009, height=.008)
             for i, word in enumerate(line.split())] for j, line in enumerate(text.splitlines())]


class ReviewHighlightTests(unittest.TestCase):
    def setUp(self):
        self.name = "Иванов Иван Иванович"
        self.card = fields(last_name="Иванов", first_name="Иван", middle_name="Иванович",
                           inn="123456789012", address="г. Макет, ул. Садовая, д. 5")

    def test_self_petition_three_oblique_quotes_and_one_mark_per_component(self):
        quote = "Модельной (Учебной) Анны Ивановны"
        card = fields(last_name="Модельная", first_name="Анна", middle_name="Ивановна",
                      inn="123456789012", snils="12345678901", address="г. Макет, ул. Садовая, д. 5")
        for key in ("last_name", "first_name", "middle_name"):
            card[key]["source_excerpt"] = quote
        before = deepcopy(card)
        marks = page_highlights(lines(
            f"С заявлением {quote} (адрес регистрации: город Макет,\n"
            "улица Садовая, дом 5, ИНН 1234 5678 9012, СНИЛС 123-456-789 01)\n"
            f"о признании её несостоятельной (банкротом).\nДолжник {quote}\nДолжник {quote}"
        ), card, 1)
        self.assertEqual(card, before)
        self.assertEqual(set(marks), set(card) - {"snils"})
        for key, index in zip(("last_name", "first_name", "middle_name"), (2, 4, 5)):
            self.assertEqual([b["x"] for b in marks[key]["boxes"]], [index / 100])
            self.assertEqual(marks[key]["boxes"][0]["y"], 0)
        self.assertEqual(len(marks["inn"]["boxes"]), 3)
        self.assertEqual(len(marks["address"]["boxes"]), 6)

    def test_petition_without_pronoun_needs_matching_identity_and_contiguous_clause(self):
        quote = "гражданина Иванова Ивана Ивановича"
        for key in ("first_name", "last_name", "middle_name"):
            self.card[key]["source_excerpt"] = quote
        prefix = f"По заявлению {quote} (ИНН 123456789012)"
        suffix = "о признании несостоятельным (банкротом)"
        marks = page_highlights(lines(f"{prefix} {suffix}"), self.card, 1)
        self.assertEqual(set(marks), {"first_name", "last_name", "middle_name", "inn"})
        for wrong in (prefix.replace("123456789012", "222222222222"), prefix.split(" (")[0],
                      prefix + " к Петрову Петру Петровичу", prefix + " в отношении иного лица"):
            self.assertFalse(page_highlights(lines(f"{wrong} {suffix}"), self.card, 1))

    def test_skip_same_name_foreign_roles_and_conflicting_ids(self):
        for role in ("Кредитор должника — ИП", "По заявлению", "Заявитель:", "Кредитор:",
                     "Представитель должника —", "Финансовый управляющий:", "Судья", "Должник:"):
            with self.subTest(role=role):
                number = "222222222222" if role == "Должник:" else "123456789012"
                marks = page_highlights(lines(
                    f"{role}\n{self.name}, ИНН {number}, г. Макет, ул. Садовая, д. 5\n"
                    f"Должник: {self.name}, ИНН 123456789012, г. Макет, ул. Садовая, д. 5\n"
                    f"Должник: {self.name}, ИНН 123456789012"
                ), self.card, 2)
                self.assertEqual(set(marks), set(self.card))
                self.assertEqual({(b["page"], b["y"]) for m in marks.values() for b in m["boxes"]}, {(2, .02)})

    def test_no_borrowing_address_or_id_from_another_person(self):
        for other in ("Заявитель:", "Кредитор", "Судья", "Сидоров Петр Сергеевич", "о признании Петрова"):
            with self.subTest(other=other):
                marks = page_highlights(lines(
                    f"Должник {self.name},\n{other} ИНН 123456789012, г. Макет, ул. Садовая, д. 5"
                ), self.card, 1)
                self.assertEqual(set(marks), {"last_name", "first_name", "middle_name"})

    def test_possessive_debtor_reference_does_not_identify_a_representative(self):
        for prefix in ("Представитель интересов должника —", "Кредитор по обязательствам должника —",
                       "Кредитор должника — ИП", "Представитель должника — ИП"):
            with self.subTest(prefix=prefix):
                marks = page_highlights(lines(
                    f"{prefix} {self.name}.\nДолжник {self.name}, ИНН 123456789012"
                ), self.card, 1)
                self.assertEqual(marks["last_name"]["boxes"][0]["y"], .01)

    def test_no_partial_address_or_unbound_names(self):
        for text in (f"О\nпризнании {self.name} сделки недействительной", f"Свидетель {self.name}",
                     "Должник Иванов Иван Петрович", f"Должник {self.name} ИНН 111111111111"):
            self.assertFalse(page_highlights(lines(text), self.card, 1))
        marks = page_highlights(lines(f"Должник {self.name} г. Макет, ул. Садовая, д. 5/1"), self.card, 1)
        self.assertNotIn("address", marks)

    def test_address_kind_uses_its_own_label_and_skips_a_different_kind(self):
        self.card["address_kind"] = {"value": "registration"}
        address = self.card["address"]["value"]
        marks = page_highlights(lines(
            f"Должник: {self.name}, почтовый адрес: {address}\n"
            f"адрес регистрации: {address}"
        ), self.card, 1)
        self.assertEqual(len(marks["address_kind"]["boxes"]), 2)
        self.assertEqual(marks["address"]["boxes"][0]["y"], .01)
        self.assertEqual(marks["address"]["boxes"][0]["x"], .02)

    def test_proprietor_type_is_located_separately_from_the_debtor_name(self):
        card = fields(entity_kind="sole_proprietor", debtor_name=self.name, ogrnip="123456789012345")
        marks = page_highlights(lines(f"Должник: ИП {self.name}, ОГРНИП 123456789012345"), card, 1)
        self.assertEqual(set(marks), set(card))
        self.assertEqual(marks["entity_kind"]["boxes"][0]["x"], .01)
        self.assertEqual(marks["debtor_name"]["boxes"][0]["x"], .02)

    def test_company_repeated_in_different_roles(self):
        card = fields(legal_name="ООО «Макет»", legal_form="ООО", inn="1234567890",
                      ogrn="1234567890123", kpp="123456789")
        company = "ООО «Макет» ИНН 1234567890 ОГРН 1234567890123 КПП 123456789"
        marks = page_highlights(lines(f"Кредитор: {company}\nДолжник: {company}"), card, 1)
        self.assertEqual(set(marks), set(card))
        self.assertEqual({b["y"] for m in marks.values() for b in m["boxes"]}, {.01})

    def test_caption_only_non_unique_court_and_cited_case(self):
        card = fields(court="Арбитражный суд Учебной области", doc_type="определение",
                      case_number="А99-123/2099", doc_date="07.05.2099")
        header = "Арбитражный суд Учебной области\nО П Р Е Д Е Л Е Н И Е\n7 мая 2099 года Дело № А99-123/2099"
        text = lines(header + "\nАрбитражный суд Учебной области в составе судьи\n" + header)
        marks = page_highlights(text, card, 1)
        self.assertEqual(set(marks), set(card))
        self.assertEqual(len(marks["doc_date"]["boxes"]), 3)
        self.assertEqual({b["y"] for b in marks["court"]["boxes"]}, {0})
        self.assertFalse(page_highlights(text, card, 2))
        self.assertFalse(page_highlights(lines("Дело № А99-987/2099\n" + header), card, 1))
