"""Synthetic typed captions outrank body mentions without losing provenance."""

import unittest
from pathlib import Path
from unittest.mock import patch

from sro_robot.core import ocr
from sro_robot.core.extract import DOC_TYPES, _locate_doc_type, find_doc_type, parse, parse_file


class DocumentTypeCaptionTests(unittest.TestCase):
    def test_same_line_spaced_captions_outrank_earlier_body_words(self):
        for marker, expected in DOC_TYPES.items():
            for separator in (' ', '  ', '\t'):
                with self.subTest(marker=marker, separator=repr(separator)):
                    title = separator.join(marker)
                    text = f'Ранее поступило заявление в суд.\n{title}\nРассмотрев заявление стороны.'
                    self.assertEqual(find_doc_type(text), expected)
                    self.assertEqual(_locate_doc_type(text, expected), (text.index(title), text.index(title) + len(title)))

    def test_product_fields_bind_to_exact_caption_in_the_selected_reading(self):
        for title, expected in (('Р Е Ш Е Н И Е', 'решение'),
                                ('О П Р Е Д Е Л Е Н И Е', 'определение'),
                                ('З А Я В Л Е Н И Е', 'заявление')):
            with self.subTest(title=title):
                text = ('Арбитражный суд\n  ' + title
                        + '  \nРассмотрев заявление стороны.\fСинтетическая вторая страница')
                card = parse([text])
                self.assertEqual(card.doc_type.value, expected)
                self.assertEqual(card.raw_text[card.doc_type.source_start:card.doc_type.source_end], title)
                self.assertEqual(card.doc_type.source_page, 1)
                self.assertEqual(card.doc_type.source_variant, 0)

    def test_quoted_or_reproduced_caption_cannot_outrank_the_current_caption(self):
        for reference in ('Суд цитирует:\n«\nР Е Ш Е Н И Е\n»\n',
                          'Суд цитирует:\n“\nР Е Ш Е Н И Е\n”\n',
                          'Текст решения:\nР Е Ш Е Н И Е\n',
                          'Суд цитирует:\nР Е Ш Е Н И Е\n',
                          'Суд приводит:\nР Е Ш Е Н И Е\n'):
            with self.subTest(reference=reference):
                title = 'О П Р Е Д Е Л Е Н И Е'
                text = reference + title + '\nРассмотрев заявление стороны.'
                self.assertEqual(find_doc_type(text), 'определение')
                start, end = _locate_doc_type(text, 'определение')
                self.assertEqual(text[start:end], title)

    def test_later_page_and_cross_page_letters_do_not_establish_current_caption(self):
        for text in ('Поступило заявление стороны.\fР Е Ш Е Н И Е\n',
                     'Р Е Ш Е\fН И Е\nРассмотрев заявление стороны.'):
            with self.subTest(text=text):
                self.assertEqual(find_doc_type(text), 'заявление')

    def test_first_nonempty_page_has_its_own_quote_state_and_provenance(self):
        text = ' \n\fР Е Ш Е Н И Е\nРассмотрев заявление стороны.'
        card = parse([text])
        self.assertEqual(card.doc_type.value, 'решение')
        self.assertEqual(card.doc_type.source_page, 2)
        self.assertEqual(text[card.doc_type.source_start:card.doc_type.source_end], 'Р Е Ш Е Н И Е')

    def test_exact_caption_does_not_consume_prose_or_other_lines(self):
        cases = (
            ('Р Е Ш Е Н И Е суда ранее цитировалось.\nПоступило заявление.', 'заявление'),
            ('Р Е Ш Е\nН И Е\nПоступило заявление.', 'заявление'),
            ('ОПРЕДЕЛЕНИЕ\nР Е Ш Е Н И Е\nПоступило заявление.', 'определение'),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(find_doc_type(text), expected)

    def test_no_qualified_caption_retains_the_earliest_word_fallback(self):
        text = 'Ранее вынесенное определение содержит заявление стороны и решение по другому делу.'
        self.assertEqual(find_doc_type(text), 'определение')
        start, end = _locate_doc_type(text, 'определение')
        self.assertEqual(text[start:end], 'определение')

    def test_artificial_scan_limit_cannot_complete_a_title_line(self):
        prefix = 'Заявление стороны.\n' + ' ' * (1500 - len('Заявление стороны.\n') - len('РЕШЕНИЕ'))
        text = prefix + 'РЕШЕНИЕ суда процитировано далее.'
        self.assertEqual(find_doc_type(text), 'заявление')

    def test_native_regional_court_confirms_the_printed_issuer_after_act_date_verification(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        composition = f"{issuer} в составе судьи Тестов И. И.,\n"
        reasoning = (
            "рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "УСТАНОВИЛ:\nВ ранее открытом споре арбитражный суд Другой области "
            "направил заявителю полный текст решения 15 января 2026 года.\n"
            + "Стороны извещены о судебном заседании. " * 9 + "\f"
        )
        path = Path("synthetic-regional-issuer.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer") as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            for act in ("РЕШЕНИЕ", "ОПРЕДЕЛЕНИЕ"):
                heading = f"{issuer}\n{act}\nг. Учебный      Дело № {case}\n10 февраля 2026 года\n"
                reading = heading + composition + reasoning
                text_layer.return_value = reading
                card = parse_file(path, expected_kad_case=case)
                self.assertEqual(card.doc_date.source, "act_caption_date")
                self.assertEqual((card.court.value, card.court.source, card.court.warning),
                                 (issuer, "act_caption_court", None))
                self.assertEqual(reading[card.court.source_start:card.court.source_end], issuer)
                self.assertEqual(card.court.source_page, 1)
                for other in (
                    reading.replace("10 февраля", "Дата получения: 10 февраля"),
                    reading.replace("Тестов И. И.", "в судебном заседании"),
                    heading + composition.replace("Учебной области", "Другой области") + reasoning,
                    heading + composition + "Приложение\n" + reasoning,
                    heading + composition + "Дело № А42-4321/2026\n" + reasoning,
                    heading + composition + "Арбитражный суд Другой области в составе судьи.\n" + reasoning,
                    heading + composition + "Суд интеллектуальным правам в составе судьи Другов А. А.\n" + reasoning,
                    heading + composition + "Дата судебного акта: 11.02.2026\n" + reasoning,
                    heading + composition + "Полный текст решения изготовлен 11.02.2026\n" + reasoning,
                    heading + composition + f"Ниже воспроизводится {act.lower()}.\n" + reasoning,
                    heading + composition + f"Ниже приведено {act.lower()}.\n" + reasoning,
                    heading + composition + ("Копия решения.\n" if act == "РЕШЕНИЕ" else "Копия определения.\n") + reasoning,
                    reading.replace(issuer + "\n", issuer + f"\nНиже приведено {act.lower()}.\n", 1),
                    f"Ниже воспроизводится {act.lower()}.\n" + reading,
                ):
                    with self.subTest(act=act, reading=other[:300]):
                        text_layer.return_value = other
                        self.assertNotEqual(parse_file(path, expected_kad_case=case).court.source, "act_caption_court")
                sip = "СИП-999/2026"
                text_layer.return_value = reading.replace(case, sip)
                self.assertNotEqual(parse_file(path, expected_kad_case=sip).court.source, "act_caption_court")
        raster.assert_not_called()


    def test_native_regional_caption_distinguishes_printed_date_from_short_announcement(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        body = (
            f"{issuer} в составе судьи Тестов И. И.,\n"
            "рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "УСТАНОВИЛ:\nСтороны извещены о судебном заседании. " + "Материалы изучены судом. " * 8 + "\f"
        )
        path = Path("synthetic-native-announcement.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer") as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            for title, phrase in (("РЕШЕНИЕ", "Резолютивная часть решения принята"),
                                  ("ОПРЕДЕЛЕНИЕ", "Резолютивная часть от")):
                heading = f"{issuer}\n{title}\nг. Учебный      Дело № {case}\n10 февраля 2026 года\n"
                opening = f"{phrase} 9 февраля 2026 года.\n"
                filing = (
                    "Заявитель ранее обратился в\n\n"
                    f"{issuer} с заявлением о признании несостоятельным\n"
                    "(банкротом) и представил подтверждающие документы.\n"
                )
                text = heading + opening + body.replace("УСТАНОВИЛ:\n", "УСТАНОВИЛ:\n" + filing)
                text_layer.return_value = text
                card = parse_file(path, expected_kad_case=case)
                self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.source_page),
                                 ("10.02.2026", "act_caption_date", 1))
                self.assertEqual(text[card.doc_date.source_start:card.doc_date.source_end], "10 февраля 2026")
                self.assertEqual((card.court.value, card.court.source), (issuer, "act_caption_court"))
                for other in (
                    text.replace("9 февраля", "11 февраля"),
                    text.replace("9 февраля", "31 февраля"),
                    text.replace("9 февраля 2026", "9 февраля 2025"),
                    text.replace("10 февраля 2026", "10.02/2026").replace("9 февраля 2026", "09-02.2026"),
                    text.replace(phrase, "Цитата прежней резолютивной части от"),
                    text.replace(phrase, "Резолютивная часть постановления от"),
                    "Приложение\n" + text,
                    f"Ниже приведено {title.lower()}.\n" + text,
                    text.replace(f"\n{title}\n", f"\nПРОЕКТ {title}\n{title}\n"),
                    text.replace(f"\n{title}\n", f"\nПРОЕКТ\n{title}\n"),
                    text.replace("10 февраля", "Ниже приведена резолютивная часть прежнего акта.\n10 февраля"),
                    heading + opening + "Дата судебного акта: 11.02.2026\n" + body,
                    heading + opening + body.replace("рассмотрев", f"{title.title()} вынесено 11 февраля 2026 года.\nрассмотрев"),
                    heading + opening + body.replace("в составе судьи Тестов И. И.", "в составе судьи"),
                    heading + opening + body.replace(issuer + " в составе", "Арбитражный суд Другой области в составе"),
                    text.replace(issuer + " с заявлением", "Арбитражный суд Другой области с заявлением"),
                    text.replace("обратился в", "представил документы"),
                    text.replace("УСТАНОВИЛ:\n" + filing, filing + "УСТАНОВИЛ:\n"),
                    text.replace(filing, "«" + filing + "»\n"),
                    text.replace(filing, filing + f"Настоящее {title.lower()} принято судом 11 февраля 2026 года.\n"),
                    text.replace(filing, filing + f"11 февраля 2026 года    Дело № {case}\n"),
                    text.replace(filing, filing + f"11.02.2026    Дело № {case}\n"),
                    text + "Дата судебного акта: 11 февраля 2026 года\n" + "Продолжение документа. " * 12 + "\f",
                ):
                    with self.subTest(title=title, reading=other[:280]):
                        text_layer.return_value = other
                        self.assertNotEqual(parse_file(path, expected_kad_case=case).doc_date.source, "act_caption_date")
        raster.assert_not_called()

    def test_native_sip_masthead_outranks_a_court_mentioned_in_the_act_body(self):
        case = "СИП-123/2026"
        issuer = "Суд по интеллектуальным правам"
        heading = f"{issuer}\nОПРЕДЕЛЕНИЕ\nДело № {case}\n10 февраля 2026 года\n"
        decision = (
            f"{issuer}\nРЕШЕНИЕ\n10 февраля 2026 года     Дело № {case}\n"
            "Резолютивная часть решения оглашена 9 февраля 2026 года.\n"
            "Полный текст решения изготовлен 10 февраля 2026 года.\n"
        )
        composition = "Суд интеллектуальным правам в составе судьи Тестов И. И.\n"
        body = (
            "Рассмотрев заявление, суд установил.\n"
            "Ранее по другому вопросу решение вынес Арбитражный суд Учебной области.\n"
            + "Стороны извещены о судебном заседании. " * 7 + "\f"
        )
        path = Path("synthetic-sip-order.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer") as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            for caption, act in ((heading, "определение"), (decision, "решение")):
                reading = caption + composition + body
                text_layer.return_value = reading
                card = parse_file(path, expected_kad_case=case)
                self.assertEqual(card.court.value, issuer)
                self.assertEqual(card.court.source, "act_caption_court")
                self.assertEqual(reading[card.court.source_start:card.court.source_end], issuer)
                self.assertEqual(card.court.source_page, 1)
                if act == "решение":
                    self.assertEqual((card.doc_date.value, card.doc_date.source), ("10.02.2026", "act_caption_date"))
                for other in (
                    "Приложение 2\n" + reading,
                    "Приведена копия определения\n" + reading,
                    f"Ниже воспроизводится {act}.\n" + reading,
                    caption + composition.replace("Суд интеллектуальным правам", "Арбитражный суд Другой области") + body,
                    caption + "Дело № А42-4321/26\n" + composition + body,
                    caption + "Арбитражный суд Другой области в составе судьи.\n" + composition + body,
                    caption.replace(issuer, "«\n" + issuer + "\n»") + composition + body,
                    caption + composition + "Дело № а42-4321/2026\n" + body,
                    caption + composition + "Дело № А42-4321/26\n" + body,
                    caption + composition + "Арбитражный суд Другой области в лице судьи.\n" + body,
                    caption + composition + composition + body,
                    caption + composition + "Приложение 3\n" + body,
                    caption + composition + '«Рассмотрел заявление.»\n' + body,
                    caption + composition + "Заявитель рассмотрел документы.\nПриложение 3\n" + body,
                    caption + composition + "Заявитель рассмотрел документы.\n"
                    "Арбитражный суд Другой области в составе судьи.\n" + body,
                    caption + composition + "Как следует из письма, заявитель\nрассмотрел документы.\n"
                    "Приложение 3\n" + body,
                    caption + composition + "Как следует из письма, заявитель\nрассмотрел документы.\n"
                    "Арбитражный суд Другой области в составе судьи.\n" + body,
                    caption + composition + "Как следует из письма, заявитель Петров А. А.\nрассмотрел документы.\n"
                    "Приложение 3\n" + body,
                    caption + composition + "Представитель заявителя Петров А. А.\nрассмотрел документы.\n"
                    "Арбитражный суд Другой области в составе судьи.\n" + body,
                ):
                    with self.subTest(act=act, reading=other[:300]):
                        text_layer.return_value = other
                        self.assertNotEqual(parse_file(path, expected_kad_case=case).court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_sip_return_order_confirms_date_from_the_current_docket_row(self):
        case = "СИП-999/2026"
        issuer = "Суд по интеллектуальным правам"
        title = "ОПРЕДЕЛЕНИЕ\nо возвращении искового заявления\nМосква\n"
        row = f"10 февраля 2026 года     Дело № {case}\n"
        officer = "Судья Суда по интеллектуальным правам Тестов И. И.,\n"
        reasoning = (
            "рассмотрев вопрос о возвращении искового заявления,\n"
            "Установил:\nЗаявитель ранее обращался в Арбитражный суд Учебной области.\n"
            "Исследованы доказательства и письменные пояснения по текущему делу.\n"
            "Определил:\nВозвратить исковое заявление.\n"
        )
        heading = issuer + "\n" + title
        reading = heading + row + officer + reasoning + "\f"
        path = Path("synthetic-sip-return-order.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(path)
            self.assertEqual((card.case_number.value, card.doc_type.value), (case, "определение"))
            self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                             ("10.02.2026", "act_caption_date", None))
            self.assertEqual((card.court.value, card.court.source, card.court.warning),
                             (issuer, "act_caption_court", None))
            for field, printed in ((card.doc_date, "10 февраля 2026"), (card.court, issuer)):
                self.assertEqual(field.source_page, 1)
                self.assertEqual(reading[field.source_start:field.source_end], printed)
            following_page = "Синтетическое продолжение. " * 12
            for other in (
                "Копия определения\n" + reading,
                "Приложение\n" + reading,
                "«\n" + reading.replace("\f", "\n»\f"),
                reading.replace("Москва\n", "Москва\n1 февраля 2026 года\n"),
                reading.replace("10 февраля", "30 февраля"),
                reading.replace("10 февраля 2026", "10 февраля 2025"),
                reading.replace("Судья Суда по интеллектуальным правам", "Судья Арбитражного суда Учебной области"),
                reading.replace("Тестов И. И.", ""),
                reading.replace("рассмотрев вопрос", "заявитель, рассмотрев вопрос"),
                reading.replace("рассмотрев вопрос", "«рассмотрев вопрос"),
                reading.replace(issuer + "\n", issuer + "\nАрбитражный суд Учебной области в составе судьи.\n"),
                reading.replace("Установил:", "Судья Арбитражного суда Учебной области Другов А. А.,\nУстановил:"),
                reading.replace("Установил:", "Судья Суда по интеллектуальным правам Другов А. А.,\nУстановил:"),
                reading.replace("Установил:", "Копия определения\nУстановил:"),
                reading.replace("Установил:", "Приложение\nУстановил:"),
                reading.replace("Установил:", row.replace("10 февраля", "11 февраля") + "Установил:"),
                reading.replace("Определил:", "Судья Арбитражного суда Учебной области Другов А. А.\nОпределил:"),
                reading.replace("Определил:", "Судья Суда по интеллектуальным правам Другов А. А.\nОпределил:"),
                reading.replace("Установил:", "Установил: Настоящее определение вынесено 11 февраля 2026 года."),
                reading + "Дело № А42-4321/26\n" + following_page + "\f",
                reading + "Дата судебного акта: 11 февраля 2026 года\n" + following_page + "\f",
                reading + "Настоящее определение вынесено 11 февраля 2026 года.\n" + following_page + "\f",
                reading + "Определение вынесено судом 11 февраля 2026 года.\n" + following_page + "\f",
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_wrapped_decision_requires_the_selected_docket_and_named_court(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        docket = f"г. Учебный     Дело № {case}-17"
        composition = f"{issuer}\n\nв составе судьи Тестов И. И.,\n"
        reading = (
            f"{issuer}\nРЕШЕНИЕ\n{docket}\n10.02.2026 года\n"
            + composition +
            "рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "Установил:\nЗаявление и документы ранее поступили 15 января 2026 года.\n"
            + "Стороны извещены о судебном заседании. " * 7 + "\f"
        )
        path = Path("synthetic-wrapped-decision.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(path, expected_kad_case=case)
            self.assertEqual((card.case_number.value, card.doc_type.value), (case, "решение"))
            self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                             ("10.02.2026", "act_caption_date", None))
            self.assertEqual((card.court.value, card.court.source, card.court.warning),
                             (issuer, "act_caption_court", None))
            for field, printed in ((card.doc_date, "10.02.2026"), (card.court, issuer)):
                self.assertEqual(field.source_page, 1)
                self.assertEqual(reading[field.source_start:field.source_end], printed)
            for expected_case in (None, "А99-124/2026"):
                self.assertNotEqual(parse_file(path, expected_kad_case=expected_case).doc_date.source, "act_caption_date")
            continuation = "\n" + "Продолжение документа. " * 12 + "\f"
            text_layer.return_value = reading + f"Дело № {case}-17" + continuation
            self.assertEqual(parse_file(path, expected_kad_case=case).doc_date.source, "act_caption_date")
            for other in (
                "Копия решения\n" + reading,
                reading.replace(docket, docket + "\nДело № А42-4321/26"),
                reading.replace(docket, docket.replace("-17", "-17-П")),
                reading.replace(composition, composition.replace(issuer, "Арбитражный суд Другой области")),
                reading.replace(composition, composition.replace("Тестов И. И.", "")),
                reading.replace("рассмотрев заявление", "заявитель, рассмотрев заявление"),
                reading.replace("Установил:", "«\nУстановил:") + "Синтетическое продолжение. " * 12 + "»\f",
                reading.replace("Установил:", "11.02.2026 года     Дело № " + case + "-18\nУстановил:"),
                reading.replace("Установил:", f"Дело № {case}-18\nУстановил:"),
                reading + f"Дело № {case}-18" + continuation,
                reading + "Дело № А42-4321/26" + continuation,
                reading + "Судья Арбитражного суда Другой области Образцов А. А." + continuation,
                reading + f"Арбитражный суд Другой области\nДело № {case}-17" + continuation,
                reading + "Дата судебного акта: 11 февраля 2026 года" + continuation,
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path, expected_kad_case=case)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_decision_distinguishes_prepared_disposition_from_the_full_text_date(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        title = f"{issuer}\nРЕШЕНИЕ\nг. Учебный      Дело № {case}\n"
        heading = (
            "10 февраля 2026 года\n"
            "Резолютивная часть решения изготовлена 9 февраля 2026 года.\n"
            "Полный текст решения изготовлен 10 февраля 2026 года.\n"
        )
        body = (
            f"{issuer} в составе судьи Тестов И. И.,\n"
            "рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "Установил:\nСтороны извещены о судебном заседании. "
            + "Участники представили письменные пояснения по делу. " * 7 + "\f"
        )
        reading = title + heading + body
        path = Path("synthetic-prepared-disposition.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(path, expected_kad_case=case)
            self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                             ("10.02.2026", "act_caption_date", None))
            self.assertEqual((card.court.value, card.court.source), (issuer, "act_caption_court"))
            self.assertEqual(reading[card.doc_date.source_start:card.doc_date.source_end], "10 февраля 2026")
            self.assertEqual(card.doc_date.source_page, 1)
            self.assertNotEqual(parse([reading]).doc_date.source, "act_caption_date")
            continuation = "\n" + "Продолжение документа. " * 12 + "\f"
            for other in (
                "Копия решения\n" + reading,
                title + heading.replace(" 9 февраля", " 10 февраля") + body,
                title + heading.replace(" 9 февраля", " 11 февраля") + body,
                title + heading.replace("Полный текст решения изготовлен 10", "Полный текст решения изготовлен 11") + body,
                title + heading.replace("10 февраля 2026 года\n", "") + body,
                title + heading.replace("10 февраля 2026 года\n", "10.02/2026 года\n") + body,
                title + heading + body.replace("Тестов И. И.", ""),
                title + heading + body.replace(issuer + " в составе", "Арбитражный суд Другой области в составе"),
                reading.replace("Установил:", f"{issuer}\nв составе судьи Примерова П. П.,\nУстановил:"),
                reading.replace("Установил:", f"Установил:\n{issuer}\nв составе судьи Примерова П. П.,\n"),
                reading + "Дата судебного акта: 11 февраля 2026 года" + continuation,
                reading + f"11.02.2026   Дело № {case}" + continuation,
                reading + "Дело № А42-4321/26" + continuation,
                reading + "дело № а42-4321/2026" + continuation,
                reading + f"Арбитражный суд Другой области\nДело № {case}" + continuation,
                reading + "Арбитражный суд Другой области\nв составе судьи Примерова П. П.," + continuation,
                reading + f"{issuer}\nв составе судьи Примерова П. П.," + continuation,
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path, expected_kad_case=case)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_sip_termination_confirms_date_with_a_named_panel_and_inline_clerk(self):
        case = "СИП-999/2026"
        issuer = "Суд по интеллектуальным правам"
        heading = (
            f"{issuer}\nОПРЕДЕЛЕНИЕ\nо прекращении производства по делу\n"
            "в связи с принятием отказа от иска\nМосква\n"
            f"10 февраля 2026 года    Дело № {case}\n"
        )
        panel = (
            f"{issuer} в составе:\nпредседательствующего – судьи Тестов И. И.,\n"
            "судей – Провернов П. П., Синтетиков С. С.\n"
            "при ведении протокола судебного заседания секретарем судебного заседания\n"
            "Образцова А. А. рассмотрел в открытом судебном заседании исковое заявление.\n"
        )
        body = (
            "Установил:\nЗаявитель ранее обращался в Арбитражный суд Учебной области.\n"
            + "Материалы изучены судом. " * 7 + "\f"
        )
        reading = heading + panel + body
        path = Path("synthetic-sip-termination-order.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(path)
            self.assertEqual((card.case_number.value, card.doc_type.value), (case, "определение"))
            self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                             ("10.02.2026", "act_caption_date", None))
            self.assertEqual((card.court.value, card.court.source, card.court.warning),
                             (issuer, "act_caption_court", None))
            for field, printed in ((card.doc_date, "10 февраля 2026"), (card.court, issuer)):
                self.assertEqual(reading[field.source_start:field.source_end], printed)
                self.assertEqual(field.source_page, 1)
            continuation = "\n" + "Продолжение документа. " * 12 + "\f"
            text_layer.return_value = reading + "Судья Суда по интеллектуальным правам И. И. Тестов" + continuation
            self.assertEqual(parse_file(path).doc_date.source, "act_caption_date")
            for other in (
                "Копия определения\n" + reading,
                reading.replace("председательствующего – судьи Тестов И. И.,\n", ""),
                reading.replace("Провернов П. П.", "И. И. Тестов"),
                reading.replace("Образцова А. А.", "Тестов И. И."),
                reading.replace("Образцова А. А. рассмотрел", "Образцова А. А., а заявитель рассмотрел"),
                reading.replace("Образцова А. А. рассмотрел", "Образцова А. А. «рассмотрел"),
                reading.replace("Москва\n", "Москва\nДругие реквизиты: 9 февраля 2026 года\n"),
                reading.replace("Установил:", "Заявление принято к рассмотрению."),
                reading.replace("Установил:", "Судья Арбитражного суда Учебной области Другов А. А.,\nУстановил:"),
                reading.replace("Установил:", f"{issuer} в составе судьи Другов А. А.,\nУстановил:"),
                reading.replace("Установил:", f"{issuer}\nв составе судьи Другов А. А.,\nУстановил:"),
                reading + "Дело № А42-4321/26" + continuation,
                reading + f"Арбитражный суд Другой области\nДело № {case}" + continuation,
                reading + f"{issuer}\nв составе судьи Другов А. А." + continuation,
                reading + "Судья Суда по интеллектуальным правам Другов А. А." + continuation,
                reading + f"{issuer}\nОПРЕДЕЛЕНИЕ\nДело № {case}" + continuation,
                reading + "Дата судебного акта: 11 февраля 2026 года" + continuation,
                reading + "По настоящему делу определение вынесено 11 февраля 2026 года." + continuation,
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_wrapped_decision_confirms_date_from_the_separate_short_disposition_statement(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        title = f"{issuer}\nРЕШЕНИЕ\nг. Учебный      Дело № {case}\n"
        heading = (
            "10 февраля 2026 года\n"
            "Решение в виде резолютивной части принято 9 февраля 2026 года.\n"
        )
        body = (
            f"{issuer}\nв составе судьи Тестов И. И.,\n"
            "рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "Установил:\nСтороны извещены о судебном заседании. "
            + "Участники представили письменные пояснения по делу. " * 7 + "\f"
        )
        reading = title + heading + body
        path = Path("synthetic-wrapped-short-disposition.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(path, expected_kad_case=case)
            self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                             ("10.02.2026", "act_caption_date", None))
            self.assertEqual((card.court.value, card.court.source), (issuer, "act_caption_court"))
            self.assertEqual(reading[card.doc_date.source_start:card.doc_date.source_end], "10 февраля 2026")
            self.assertEqual(card.doc_date.source_page, 1)
            self.assertNotEqual(parse_file(path).doc_date.source, "act_caption_date")
            self.assertNotEqual(parse([reading]).doc_date.source, "act_caption_date")
            continuation = "\n" + "Продолжение документа. " * 12 + "\f"
            same_line = reading.replace(issuer + "\nв составе", issuer + " в составе")
            conflicting_disposition = "Решение в виде резолютивной части принято 11 февраля 2026 года."
            text_layer.return_value = same_line.replace("Установил:", "Заявление принято к рассмотрению.")
            self.assertNotEqual(parse_file(path).doc_date.source, "act_caption_date")
            for other in (
                "Копия решения\n" + reading,
                title + heading.replace(" 9 февраля", " 10 февраля") + body,
                title + heading.replace(" 9 февраля", " 11 февраля") + body,
                title + heading.replace("Решение в виде", "Обжалуемое решение в виде") + body,
                title + heading + body.replace("Тестов И. И.", ""),
                title + heading + body.replace(issuer + "\nв составе", "Арбитражный суд Другой области\nв составе"),
                reading.replace("\nРЕШЕНИЕ\n", "\nОПРЕДЕЛЕНИЕ\n"),
                reading.replace(case, case + "-17"),
                reading.replace("Установил:", f"{conflicting_disposition}\nУстановил:"),
                reading.replace("Установил:\n", f"Установил:\n{conflicting_disposition}\n"),
                reading + conflicting_disposition + continuation,
                reading + "Дело № А42-4321/26" + continuation,
                reading + "Дата судебного акта: 11 февраля 2026 года" + continuation,
                same_line,
                same_line + "Дело № А42-4321/26" + continuation,
                same_line + "Дата судебного акта: 11 февраля 2026 года" + continuation,
                same_line + f"Арбитражный суд Другой области\nДело № {case}" + continuation,
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path, expected_kad_case=case)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_selected_decision_confirms_issue_date_with_the_full_locality_label(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        date_text = "10 февраля 2026"
        title = f"{issuer}\nРЕШЕНИЕ\n"
        standalone_case = f"Дело № {case}\nгород Учебный    {date_text} года\n"
        standalone_city = f"город Учебный\n{date_text} года    Дело № {case}\n"
        body = (
            f"{issuer} в составе судьи Тестов И. И.,\n"
            "при ведении протокола судебного заседания секретарем Тестовой А. А.,\n"
            "Рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "УСТАНОВИЛ:\nСтороны извещены о судебном заседании. "
            + "Участники представили письменные пояснения по делу. " * 7 + "\f"
        )
        reading = title + standalone_case + body
        path = Path("synthetic-native-full-city.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(2, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            for caption in (standalone_case, standalone_city):
                with self.subTest(caption=caption):
                    opening = body if caption == standalone_case else body.replace("УСТАНОВИЛ:", "У С Т А Н О В И Л:")
                    native = title + caption + opening
                    text_layer.return_value = native
                    card = parse_file(path, expected_kad_case=case)
                    self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                                     ("10.02.2026", "act_caption_date", None))
                    self.assertEqual((card.court.value, card.court.source), (issuer, "act_caption_court"))
                    self.assertEqual(native[card.doc_date.source_start:card.doc_date.source_end], date_text)
                    self.assertEqual(card.doc_date.source_page, 1)
                    self.assertNotEqual(parse_file(path).doc_date.source, "act_caption_date")
                    wrong_kad = parse_file(path, expected_kad_case="А42-111/2026")
                    self.assertNotEqual(wrong_kad.doc_date.source, "act_caption_date")
            self.assertNotEqual(parse([reading]).doc_date.source, "act_caption_date")
            continuation = "\n" + "Продолжение документа. " * 12 + "\f"
            for other in (
                "Копия решения\n" + reading,
                reading.replace("город Учебный", "Адрес должника: город Учебный"),
                reading.replace("город Учебный    ", "город Учебный\n"),
                title + standalone_city.replace(" года    Дело", " года\nДело") + body,
                title + f"город Учебный\nДело № {case}\n{date_text} года\n" + body,
                reading.replace(date_text, "30 февраля 2026"),
                reading.replace(date_text, "10.02-2026"),
                reading.replace(case, case + "-17"),
                reading.replace("УСТАНОВИЛ:", "Заявление принято к рассмотрению."),
                reading.replace("Рассмотрев заявление", "По словам заявителя рассматривалось заявление"),
                title + standalone_case + body.replace(issuer + " в составе", "Арбитражный суд Другой области в составе"),
                reading + "город Другой    11 февраля 2026 года" + continuation,
                reading + "город Другой\n11 февраля 2026 года" + continuation,
                reading + "город Другой\n\n11 февраля 2026 года" + continuation,
                reading + f"{issuer}\nДело № {case}\nг. Учебный    11 февраля 2026 года" + continuation,
                reading + "Решение в виде резолютивной части принято 11 февраля 2026 года." + continuation,
                reading + "Дело № А42-4321/26" + continuation,
                reading + "Дата судебного акта: 11 февраля 2026 года" + continuation,
                reading + "Арбитражный суд Другой области" + continuation,
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path, expected_kad_case=case)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_selected_personal_bankruptcy_subtitle_confirms_the_printed_date(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        date_text = "10 февраля 2026"
        title = f"{issuer}\nРЕШЕНИЕ\n"
        abbreviated = (
            "о признании гражданина несостоятельным\n"
            "(банкротом) и введении процедуры реализации его имущества\n"
            f"г. Учебный    Дело № {case}\n{date_text} года\n"
        )
        written = (
            "о признании должника – гражданина банкротом\n"
            f"Дело № {case}\nгород Учебный    {date_text} года\n"
        )
        hearing = (
            "Рассмотрев в судебном заседании дело по заявлению Тестова Ивана Ивановича "
            "(ИНН: 990000000041, СНИЛС: 112-233-445 95)\n"
            "о признании его несостоятельным (банкротом),\n"
        )
        body = (
            f"{issuer} в составе судьи Тестов И. И.,\n"
            "при ведении протокола судебного заседания помощником судьи Тестовой А. А.,\n"
            + hearing + "УСТАНОВИЛ:\nСтороны извещены о судебном заседании. "
            + "Участники представили письменные пояснения по делу. " * 7 + "\f"
        )
        reading = title + abbreviated + body
        path = Path("synthetic-native-personal-bankruptcy-subtitle.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(2, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            for caption in (abbreviated, written):
                with self.subTest(caption=caption):
                    if caption == abbreviated:
                        opening = body.replace(" 95)", " 95, дата\nрождения: 01.01.1980)")
                    else:
                        opening = body.replace(
                            "(ИНН:", "(1 января 1980 года рождения, место рождения: г. Учебный, ИНН:",
                        ).replace(
                            ")\nо признании его",
                            "), зарегистрированный по адресу (по учетным данным): г. Учебный, дом 10,\nо признании его",
                        )
                    native = title + caption + opening
                    text_layer.return_value = native
                    card = parse_file(path, expected_kad_case=case)
                    self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                                     ("10.02.2026", "act_caption_date", None))
                    self.assertEqual((card.court.value, card.court.source), (issuer, "act_caption_court"))
                    self.assertEqual(native[card.doc_date.source_start:card.doc_date.source_end], date_text)
                    self.assertNotEqual(parse_file(path).doc_date.source, "act_caption_date")
                    self.assertNotEqual(parse_file(path, expected_kad_case="А42-111/2026").doc_date.source,
                                        "act_caption_date")
            self.assertNotEqual(parse([reading]).doc_date.source, "act_caption_date")
            continuation = "\n" + "Продолжение документа. " * 12 + "\f"
            split_subtitle = reading.replace(
                "РЕШЕНИЕ\n", "г. Учебный, улица Учебная, дом 10. Телефон канцелярии: 000-00-00.\nРЕШЕНИЕ\n",
            ).replace("несостоятельным\n", "несостоятельным\f")
            for other in (
                "Копия решения\n" + reading,
                reading.replace("о признании гражданина", "По заявлению гражданина"),
                reading.replace("его имущества\n", "его имущества по сведениям заявителя\n"),
                reading.replace("РЕШЕНИЕ\n", "РЕШЕНИЕ\nПрежняя выписка:\n"),
                split_subtitle,
                reading.replace(date_text, "30 февраля 2026"),
                reading.replace(case, case + "-17"),
                reading.replace("УСТАНОВИЛ:", "Заявление принято к рассмотрению."),
                reading.replace(hearing, "Рассмотрев иск о взыскании задолженности за поставку товара,\n"),
                reading.replace(hearing, "Рассмотрев заявление о признании общества несостоятельным (банкротом),\n"),
                reading.replace("о признании его", "о признании общества с ограниченной ответственностью"),
                reading.replace("ИНН:", "ИНН представителя:"),
                reading.replace("ИНН:", "ИНН помощника Образцова Петра Петровича:"),
                reading.replace("ИНН:", "представитель Образцов Пётр Петрович, ИНН:"),
                reading.replace("ИНН: ", ""),
                reading.replace("(ИНН:", "(третье лицо: ИНН:"),
                reading.replace("(ИНН:", "(указаны чужие реквизиты: ИНН:"),
                reading.replace(", СНИЛС:", ", реквизиты третьего лица, СНИЛС:"),
                reading.replace(" 95)", " 95, реквизиты другого лица)"),
                reading.replace("(ИНН:", "(1 января 1980 года рождения, место рождения: г. Учебный, "
                                         "далее указаны чужие реквизиты, ИНН:"),
                reading.replace(" 95)", " 95, адрес: г. Учебный, д. 10; приведены чужие реквизиты)"),
                reading.replace(" 95)", " 95, адрес: г. Учебный, д. 10; данные другого лица)"),
                reading.replace("112-233-445 95", "112-233-445 94"),
                title + abbreviated + body.replace(issuer + " в составе", "Арбитражный суд Другой области в составе"),
                title + written.replace("Дело №", "г. Другой Дело №") + body,
                reading + "г. Учебный\n\n11 февраля 2026 года" + continuation,
                reading + "Дело № А42-4321/26" + continuation,
                reading + "Арбитражный суд Другой области" + continuation,
                reading + f"{issuer}\nДело № {case}\n11 февраля 2026 года" + continuation,
                reading + "о признании должника – гражданина банкротом\n"
                          f"Дело № {case}\n\n11 февраля 2026 года" + continuation,
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path, expected_kad_case=case)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_selected_regional_decision_accepts_a_directly_named_single_judge(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        date_text = "10 февраля 2026"
        reading = (
            f"{issuer}\nРЕШЕНИЕ\nДело № {case}\nгород Учебный    {date_text} года\n"
            f"{issuer} в лице судьи Тестов И. И.,\n"
            "при ведении протокола судебного заседания секретарем Тестовой А. А.,\n"
            "Рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "УСТАНОВИЛ:\nСтороны извещены о судебном заседании. "
            + "Участники представили письменные пояснения по делу. " * 7 + "\f"
        )
        path = Path("synthetic-native-single-judge.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(2, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(path, expected_kad_case=case)
            self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                             ("10.02.2026", "act_caption_date", None))
            self.assertEqual((card.court.value, card.court.source), (issuer, "act_caption_court"))
            self.assertEqual(reading[card.doc_date.source_start:card.doc_date.source_end], date_text)
            self.assertEqual(card.doc_date.source_page, 1)
            self.assertNotEqual(parse_file(path).doc_date.source, "act_caption_date")
            self.assertNotEqual(parse_file(path, expected_kad_case="А42-111/2026").doc_date.source, "act_caption_date")
            self.assertNotEqual(parse([reading]).doc_date.source, "act_caption_date")
            continuation = "\n" + "Продолжение документа. " * 12 + "\f"
            rival = f"{issuer}\nв лице судьи Проверкин П. П."
            for other in (
                reading.replace("в лице судьи", "в лице представителя"),
                reading.replace("Тестов И. И.", ""),
                reading.replace(issuer + " в лице", "Арбитражный суд Другой области в лице"),
                reading.replace("УСТАНОВИЛ:", "Заявление принято к рассмотрению."),
                reading.replace("Рассмотрев заявление", "По словам заявителя рассматривалось заявление"),
                "Копия решения\n" + reading,
                reading + "Арбитражный суд Учебной области в лице судьи Проверкин П. П." + continuation,
                reading.replace("УСТАНОВИЛ:", f"{rival}\nУСТАНОВИЛ:"),
                reading + rival + continuation,
                reading + rival.replace("\nв лице судьи", " в лице\nсудьи") + continuation,
                reading + "Следующая страница.\n" + rival.replace(issuer, "Арбитражный суд Другой области") + continuation,
                reading + "Дата судебного акта: 11 февраля 2026 года" + continuation,
                reading + f"{issuer}\nДело № {case}\n11 февраля 2026 года" + continuation,
                reading + "Дело № А42-4321/26" + continuation,
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path, expected_kad_case=case)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_selected_regional_decision_pairs_a_city_date_with_the_full_text_date(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        date_text = "10 февраля 2026"
        reading = (
            f"{issuer}\nРЕШЕНИЕ\nДело № {case}\nгород Учебный    {date_text} года\n"
            "Резолютивная часть решения объявлена 9 февраля 2026 года.\n"
            f"Решение в полном объеме изготовлено {date_text} года.\n"
            f"{issuer} в составе судьи Тестов И. И.,\n"
            "при ведении протокола судебного заседания секретарем Тестовой А. А.,\n"
            "Рассмотрев заявление о признании несостоятельным (банкротом),\n"
            "УСТАНОВИЛ:\nСтороны извещены о судебном заседании. "
            + "Участники представили письменные пояснения по делу. " * 7 + "\f"
        )
        path = Path("synthetic-native-city-full-text.pdf")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(2, [])),
            patch.object(ocr, "pdf_text_layer", return_value=reading) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            card = parse_file(path, expected_kad_case=case)
            self.assertEqual((card.doc_date.value, card.doc_date.source, card.doc_date.warning),
                             ("10.02.2026", "act_caption_date", None))
            self.assertEqual((card.court.value, card.court.source), (issuer, "act_caption_court"))
            self.assertEqual(card.doc_date.source_start, reading.rindex(date_text))
            self.assertEqual(reading[card.doc_date.source_start:card.doc_date.source_end], date_text)
            self.assertEqual(card.doc_date.source_page, 1)
            self.assertNotEqual(parse_file(path).doc_date.source, "act_caption_date")
            self.assertNotEqual(parse_file(path, expected_kad_case="А42-111/2026").doc_date.source, "act_caption_date")
            self.assertNotEqual(parse([reading]).doc_date.source, "act_caption_date")
            text_layer.return_value = reading.replace("объявлена 9 февраля", "объявлена 10 февраля")
            same_day = parse_file(path, expected_kad_case=case)
            self.assertEqual((same_day.doc_date.value, same_day.doc_date.source, same_day.court.source),
                             ("10.02.2026", "act_caption_date", "act_caption_court"))
            continuation = "\n" + "Продолжение документа. " * 12 + "\f"
            for other in (
                reading.replace("Дело №", "г. Другой Дело №"),
                reading.replace("Дело №", "г. Другой\nДело №"),
                reading.replace("Дело №", "город Другой\nДело №"),
                reading.replace("город Учебный    ", "город Учебный\n"),
                reading.replace("объявлена 9 февраля", "объявлена 11 февраля"),
                reading.replace("изготовлено 10 февраля", "изготовлено 11 февраля"),
                reading.replace("Резолютивная часть решения", "Резолютивная часть определения"),
                reading.replace("Резолютивная часть", "«Резолютивная часть"),
                reading.replace("УСТАНОВИЛ:", "Заявление принято к рассмотрению."),
                reading.replace(issuer + " в составе", "Арбитражный суд Другой области в составе"),
                "Копия решения\n" + reading,
                reading + f"{issuer}\nДело № {case}\n11 февраля 2026 года" + continuation,
                reading + f"{issuer}\nв лице судьи Проверкин П. П." + continuation,
                reading + "Дело № А42-4321/26" + continuation,
            ):
                with self.subTest(reading=other):
                    text_layer.return_value = other
                    result = parse_file(path, expected_kad_case=case)
                    self.assertNotEqual(result.doc_date.source, "act_caption_date")
                    self.assertNotEqual(result.court.source, "act_caption_court")
        raster.assert_not_called()

    def test_native_decision_pairs_numeric_case_row_with_the_declared_full_text_date(self):
        case = "А99-123/2026"
        issuer = "Арбитражный суд Учебной области"
        text = (
            f"{issuer}\nРЕШЕНИЕ\n10.02.2026    Дело № {case}\n"
            "Резолютивная часть решения объявлена 9 февраля 2026 года.\n"
            "Полный текст решения изготовлен 10 февраля 2026 года.\n"
            f"{issuer} в составе судьи Тестов И. И.,\n"
            "Рассмотрев заявление взыскателя, суд установил.\n"
            + "Стороны извещены о судебном заседании. " * 7 + "\f"
        )
        path = Path("synthetic-native-numeric-case.pdf")
        self.assertNotEqual(parse(text).doc_date.source, "act_caption_date")
        with (
            patch.object(ocr, "_pdf_page_metadata", return_value=(1, [])),
            patch.object(ocr, "pdf_text_layer", return_value=text) as text_layer,
            patch.object(ocr, "_load_pdf_pages") as raster,
        ):
            date_field = parse_file(path, expected_kad_case=case).doc_date
            self.assertEqual((date_field.value, date_field.source, date_field.source_page),
                             ("10.02.2026", "act_caption_date", 1))
            self.assertEqual(text[date_field.source_start:date_field.source_end], "10 февраля 2026")
            self.assertIn("Полный текст решения изготовлен", date_field.source_excerpt)
            for other in (
                text.replace("10.02.2026", "11.02.2026"),
                text.replace("10.02.2026", "10.02/2026"),
                text.replace("9 февраля 2026 года", "09.02/2026"),
                text.replace("10 февраля 2026 года", "10-02.2026"),
                text.replace("9 февраля", "11 февраля"),
                text.replace(f"Дело № {case}", "Дело № А42-4321/2026"),
                text.replace("в составе судьи Тестов И. И.", "в составе судьи"),
                text.replace("Рассмотрев", "Приложение\nРассмотрев"),
                text.replace("РЕШЕНИЕ\n", "ПРОЕКТ\nРЕШЕНИЕ\n", 1),
            ):
                with self.subTest(reading=other[:280]):
                    text_layer.return_value = other
                    self.assertNotEqual(parse_file(path, expected_kad_case=case).doc_date.source, "act_caption_date")
        raster.assert_not_called()


if __name__ == '__main__':
    unittest.main()
