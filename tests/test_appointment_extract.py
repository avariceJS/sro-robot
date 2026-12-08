import unittest
from unittest.mock import patch

from sro_robot.core.appointment_extract import (
    appointment_requested_filer, appointment_task_proposal, extract_appointment_fields, has_hearing_appointment,
)
from sro_robot.core.extract import parse_file


CAPTION = ('Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
           'Дело № А99-4321/2099\n5 мая 2099 г.\n')
RECITAL = ('Рассмотрев заявление гражданки Примеровой Елены Максовны '
           'о признании себя несостоятельной (банкротом), суд установил:\n')
OPERATIVE = '\nОПРЕДЕЛИЛ:\n'


class AppointmentExtractionTests(unittest.TestCase):
    def test_text_pdf_recovers_a_report_hearing_after_registered_manager_membership(self):
        from sro_robot.core import ocr

        caption = (
            'Арбитражный суд Учебной области\nРЕШЕНИЕ\n'
            'г. Учебный                         Дело № А99-4321/2099\n'
            '                                   5 мая 2099 года\n'
            'Арбитражный суд Учебной области в составе судьи.\n'
            'Рассмотрев заявление о признании несостоятельным (банкротом), суд установил:\n'
            'Материалы дела исследованы в судебном заседании.\n'
        )
        membership = (
            'Утвердить финансовым управляющим Примерова Ивана Ивановича, ИНН 990000000041, '
            'являющегося членом Ассоциации «Саморегулируемая организация арбитражных управляющих '
            '«Учебная», регистрационный номер в сводном государственном реестре арбитражных '
            'управляющих 12345, почтовый адрес для направления корреспонденции.\n'
        )
        hearing = ('Назначить судебное заседание по рассмотрению отчета арбитражного управляющего '
                   'на 21 июня 2099 года в 10 часов 10 минут.\n')
        text = caption + '\f\nРЕШИЛ:\n' + membership + hearing + '\f'
        with (
            patch.object(ocr, '_pdf_page_metadata', return_value=(2, [])),
            patch.object(ocr, 'pdf_text_layer', return_value=text) as text_layer,
            patch.object(ocr, '_load_pdf_pages') as raster,
        ):
            card = parse_file('synthetic-report-hearing.pdf')
            fields = card.appointment_evidence['fields']
            self.assertEqual(fields['doc_date']['value'], '05.05.2099')
            self.assertEqual(fields['practitioner']['value'], 'Примеров Иван Иванович')
            schedule = fields['hearing_date']
            self.assertEqual(schedule['value'], '21.06.2099')
            self.assertEqual(schedule['source_page'], 2)
            self.assertEqual(text[schedule['source_start']:schedule['source_end']], '21 июня 2099')
            self.assertNotIn('hearing_date', extract_appointment_fields([text]))
            for unsafe in (
                text.replace('регистрационный номер', 'контактный телефон'),
                text.replace(hearing, 'В выписке из прежнего акта указано: «\n' + hearing + '»'),
                text.replace('21 июня', '21 апреля'),
                text.replace(hearing, hearing + hearing.replace('21 июня', '22 июня')),
                text.replace(hearing, hearing.rstrip() + '»\n'),
                text.replace(caption, caption + '«Документ со сведениями сторон. ' * 14),
                text.replace(hearing, 'Дело № А99-7654/99\n' + hearing),
                text.replace(' по рассмотрению отчета арбитражного управляющего', ''),
                text.replace('«Учебная»,', '«Учебная»»,').replace(
                    'на 21 июня 2099 года в 10 часов 10 минут.',
                    '\nФинансовому управляющему представить материалы не позднее 21 июня 2099 года.',
                ),
            ):
                text_layer.return_value = unsafe
                withheld = parse_file('synthetic-report-hearing.pdf').appointment_evidence
                self.assertNotIn('hearing_date', (withheld or {}).get('fields', {}))
            text_layer.return_value = text.replace(hearing, '')
            self.assertIsNone(parse_file('synthetic-report-hearing.pdf').appointment_evidence)
        raster.assert_not_called()

    def test_running_case_header_does_not_hide_a_schedule_on_the_next_page(self):
        order = 'Назначить судебное заседание по проверке обоснованности заявления на 09 час. 20 мин. 21 июня 2099 года.'
        prefix = CAPTION + RECITAL + OPERATIVE + 'Заявление принять к производству.\n'
        text = prefix + '\f  2 А99-4321/2099\n\n' + order
        fields = extract_appointment_fields([text])
        date = fields['hearing_date']
        self.assertEqual(date['value'], '21.06.2099')
        self.assertEqual(date['source_page'], 2)
        self.assertEqual(text[date['source_start']:date['source_end']], '21 июня 2099')
        self.assertEqual(fields['hearing_time']['value'], '09:20')
        for unsafe in (
            text.replace('2 А99-4321/2099', '2 А99-4322/2099'),
            text.replace('2 А99-4321/2099', '3 А99-4321/2099'),
            text.replace('2 А99-4321/2099', '2 А99-4321/2099\nКопия предыдущего акта:'),
            text.replace('к производству.', 'к производству'),
            text.replace('производству.', 'производству.\nВ прежнем акте указано: «') + '»',
            text.replace(OPERATIVE, '\nВ приобщённом документе приведён фрагмент «Заявление принято.\n'
                         + OPERATIVE) + '»',
            text.replace('\f', 'Суд приводит содержание прежнего определения: текст оглашён.\n\f'),
            text.replace('\f', 'Ранее по этому же делу вынесено определение: текст оглашён.\n\f'),
            text.replace('\f', 'Заявитель ссылается на прежний судебный акт: текст оглашён.\n\f'),
            text.replace('\f', 'Из дела № А99-4327/2099 приложена выписка.\n\f'),
            text.replace('ОПРЕДЕЛЕНИЕ\n', 'РЕШЕНИЕ\nОПРЕДЕЛЕНИЕ\n'),
        ):
            self.assertNotIn('hearing_date', extract_appointment_fields([unsafe]))

    def test_hearing_for_review_of_bankruptcy_petition_requires_a_direct_dated_order(self):
        prefix = CAPTION + RECITAL + OPERATIVE + 'Заявление принять к рассмотрению.\n'
        clause = ('Назначить дело к слушанию для проверки обоснованности заявления о признании '
                  'должника банкротом на 21 июня 2099 года на 10 час. 50 мин.')
        fields = extract_appointment_fields([prefix + clause])
        self.assertEqual(fields['hearing_date']['value'], '21.06.2099')
        self.assertEqual(fields['hearing_time']['value'], '10:50')
        for unsafe in (
            prefix + clause.replace('на 21 июня', 'после 21 июня'),
            prefix + 'Ранее по этому же делу вынесено определение: текст оглашён.\n' + clause,
            prefix + 'Из дела № А99-4327/2099 приложена выписка.\n' + clause,
            prefix + '«\n' + clause + '»',
            prefix + 'Заявитель просит удовлетворить ходатайство, в котором предлагает\n1. ' + clause,
            prefix + 'Дословно воспроизводится проект судебного акта.\n' + clause,
            prefix + clause.replace('дело к слушанию', 'дело\f к слушанию'),
            prefix + clause + '\nНазначенное судебное заседание отменить.',
            prefix + clause + '\nДело № А99-4327/2099\n',
        ):
            self.assertNotIn('hearing_date', extract_appointment_fields([unsafe]))
        for competing in (
            prefix + clause + '\n' + clause.replace('21 июня', '22 июня'),
            prefix + clause.split('21 июня')[0] + '11 час. 20 мин.',
            prefix + clause + '\nДело № А99-4327/2099\n',
        ):
            disputed = extract_appointment_fields([prefix + clause, competing])
            self.assertNotIn('hearing_date', disputed)
            self.assertNotIn('hearing_time', disputed)

    def test_hearing_takes_the_date_after_an_owned_identifier_in_the_order(self):
        order = ('2. Рассмотрение ‘ обоснованности заявления Примеровой Елены Максовны '
                 '(ИНН: 990014232035) о признании её несостоятельной (банкротом) '
                 'назначить на 21 июня 2099 года на 09 час. 20 мин.')
        prefix = CAPTION + RECITAL + OPERATIVE
        fields = extract_appointment_fields([prefix + order])
        self.assertEqual(fields['hearing_date']['value'], '21.06.2099')
        for invalid in (order.replace('ИНН:', 'Срок:'), order.replace('назначить на', 'назначить после'),
                        'В прежнем определении указано:\n«\n' + order + '\n»'):
            self.assertNotIn('hearing_date', extract_appointment_fields([prefix + invalid]))

    def test_court_identifies_the_self_filer_as_both_applicant_and_debtor(self):
        name = 'Примерова Елена Максовна'
        clause = (f'{name} (далее по тексту заявитель, должник) обратилась в Арбитражный суд '
                  'Учебной области с заявлением о признании её несостоятельным должником (банкротом).')
        schedule = OPERATIVE + 'Назначить судебное заседание на 21.06.2099 в 09:20.'
        text = CAPTION + 'УСТАНОВИЛ:\n' + clause + schedule
        result = extract_appointment_fields([text])
        self.assertEqual(result['hearing_date']['value'], '21.06.2099')
        debtor = result['debtor_name']
        self.assertEqual(debtor['value'], name)
        self.assertEqual(text[debtor['source_start']:debtor['source_end']], name)
        self.assertNotIn('applicant', result)
        for modified in (clause.replace('заявитель, должник', 'заявитель, кредитор'),
                         clause.replace('о признании её', 'о признании другого лица'),
                         clause.replace('с заявлением', 'в интересах Образцова Ивана Олеговича с заявлением'),
                         'В другом деле ранее имели место следующие обстоятельства:\n' + clause,
                         'Дело № А99-7777/2099\n' + clause,
                         '«Сведения из другого дела:\n' + clause + '»',
                         '\f' + clause):
            self.assertNotIn('debtor_name', extract_appointment_fields([CAPTION + 'УСТАНОВИЛ:\n' + modified + schedule]))
        for preface in ('В предыдущем определении суд указал:\n',
                        f'Кредитор {name} подал заявление по настоящему делу.\n',
                        'В другом деле № А99-7777/2099 ранее установлены обстоятельства.\n'):
            self.assertNotIn('debtor_name', extract_appointment_fields([CAPTION + preface + 'УСТАНОВИЛ:\n' + clause + schedule]))
        adverse = text.replace(schedule, '\nЗаявление кредитора соответствует требованиям ст. 213.5 '
                               'Федерального закона от 26.10.2002 № 127-ФЗ.' + schedule)
        self.assertNotIn('debtor_name', extract_appointment_fields([text, adverse]))

    def test_reported_party_statements_do_not_supply_current_appointment_roles(self):
        petition = ('Рассмотрев заявление Образцова Марка Львовича о признании гражданки '
                    'Примеровой Елены Максовны несостоятельной (банкротом).')
        own = ('Примерова Елена Максовна (должник) обратилась в арбитражный суд '
               'с заявлением о признании себя банкротом.')
        labels = 'Должник: Примерова Елена Максовна\nЗаявитель: ООО «Учебный банк»\n'
        hearing = OPERATIVE + 'Назначить судебное заседание на 21.06.2099 в 09:20.'
        for report in ('«' + petition + '»', '«' + own + '»', '«\n' + labels + '»',
                       'В другом деле ранее суд указал:\n' + petition,
                       'Суд цитирует сведения из другого дела:\n' + labels):
            with self.subTest(report=report):
                fields = extract_appointment_fields([CAPTION + 'Дело о банкротстве.\n' + report + hearing])
                self.assertFalse({'debtor_name', 'applicant'} & fields.keys())
                self.assertEqual(fields['hearing_date']['value'], '21.06.2099')
        acceptance = ('принять заявление Примеровой Елены Максовны '
                      'о признании себя несостоятельной (банкротом).')
        for report in ('Заявитель просит ' + acceptance, 'Не ' + acceptance, '«' + acceptance.rstrip('.') + '».'):
            with self.subTest(report=report):
                fields = extract_appointment_fields([CAPTION + 'Дело о банкротстве.\n' + OPERATIVE
                                                     + report + '\nНазначить судебное заседание на 21.06.2099.'])
                self.assertFalse({'debtor_name', 'applicant'} & fields.keys())
                self.assertEqual(fields['hearing_date']['value'], '21.06.2099')

    def test_first_current_finding_identifies_a_direct_reflexive_self_filer(self):
        name = 'Примерова Елена Максовна'
        clause = (name + ' обратилась в арбитражный суд Учебной области '
                  'с заявлением о признании себя несостоятельной (банкротом).')
        hearing = OPERATIVE + 'Назначить судебное заседание на 21.06.2099.'
        for heading in ('УСТАНОВИЛ:', 'У С Т А Н О В И Л :', 'суд у с т а н о в и л а:'):
            for prefix in ('', 'Должник ', 'Гражданка '):
                with self.subTest(heading=heading, prefix=prefix):
                    text = CAPTION + heading + '\n' + prefix + clause + hearing
                    fields = extract_appointment_fields([text])
                    debtor = fields['debtor_name']
                    self.assertEqual(debtor['value'], name)
                    self.assertEqual(text[debtor['source_start']:debtor['source_end']], name)
                    self.assertNotIn('applicant', fields)
        for heading in ('«У С Т А Н О В И Л:', 'У С Т А Н\fО В И Л:', 'У С Т А Н О В И Л\f:'):
            with self.subTest(heading=heading):
                text = CAPTION + heading + '\n' + clause + hearing
                self.assertNotIn('debtor_name', extract_appointment_fields([text]))
        quoted_copy = ('Приведена копия судебного акта «\n\f' + CAPTION
                       + 'У С Т А Н О В И Л :\n' + clause + hearing + '»')
        self.assertNotIn('debtor_name', extract_appointment_fields([quoted_copy]))
        quoted_context = '«\nУ С Т А Н О В И Л :\nЗдесь приведён другой фрагмент.\n»\n'
        text = CAPTION + quoted_context + 'УСТАНОВИЛ:\n' + clause + hearing
        self.assertEqual(extract_appointment_fields([text])['debtor_name']['value'], name)
        for conflict in ('Кредитор Образцов Иван Олегович.\n', 'Иное дело № А99-7777/2099.\n'):
            with self.subTest(conflict=conflict):
                text = CAPTION + conflict + 'У С Т А Н О В И Л :\n' + clause + hearing
                self.assertNotIn('debtor_name', extract_appointment_fields([text]))
        mention = CAPTION.replace('Дело № А99-4321/2099\n', '') + 'У С Т А Н О В И Л :\n' + clause
        mention += '\nВ материалах дела упоминается А99-4321/2099.\n' + hearing
        self.assertNotIn('debtor_name', extract_appointment_fields([mention]))
        self.assertNotIn('debtor_name', extract_appointment_fields([CAPTION + hearing, mention]))
        late_short_docket = CAPTION.split('Дело №', 1)[0] + 'У С Т А Н О В И Л :\n' + clause
        late_short_docket += '\nДело № А99-4321/99\n5 мая 2099 г.\n' + hearing
        fields = extract_appointment_fields([late_short_docket])
        self.assertNotIn('case_number', fields)
        self.assertNotIn('debtor_name', fields)
        for header in ('5 мая 2099 года Дело № А99-4321/2099\n',
                       'г. Учебный Дело № А99-4321/2099\n5 мая 2099 г.\n'):
            with self.subTest(header=header):
                docket = CAPTION.replace('Дело № А99-4321/2099\n5 мая 2099 г.\n', header)
                text = docket + 'У С Т А Н О В И Л :\n' + clause + hearing
                self.assertEqual(extract_appointment_fields([text])['debtor_name']['value'], name)
        for report in ('«' + clause + '»', 'В другом деле ранее суд указал:\n' + clause,
                       clause.replace('себя', 'её'), clause.replace('с заявлением', 'в интересах другого лица с заявлением'),
                       '\f' + clause):
            with self.subTest(report=report):
                fields = extract_appointment_fields([CAPTION + 'УСТАНОВИЛ:\n' + report + hearing])
                self.assertNotIn('debtor_name', fields)

    def test_current_finding_binds_single_debtor_role_and_optional_filing_date(self):
        name = 'Примерова Елена Максовна'
        clause = (name + ' (далее — должник) обратилась в арбитражный суд Учебной области '
                  'с заявлением{date} о признании её несостоятельной (банкротом).')
        for date in ('', ' от 01.05.2099'):
            text = CAPTION + 'УСТАНОВИЛ:\n' + clause.format(date=date) + OPERATIVE
            fields = extract_appointment_fields([text])
            debtor = fields['debtor_name']
            self.assertEqual(debtor['value'], name)
            self.assertEqual(text[debtor['source_start']:debtor['source_end']], name)
            self.assertNotIn('applicant', fields)
        valid = clause.format(date=' от 01.05.2099')
        for changed in (valid.replace('должник', 'кредитор'), valid.replace('01.05.2099', '31.02.2099'),
                        valid.replace(' (далее — должник)', ''), '«' + valid + '»',
                        'В другом деле ранее суд указал:\n' + valid, '\f\n' + valid,
                        valid.replace('с заявлением', 'в интересах Образцова Марка Львовича с заявлением')):
            with self.subTest(changed=changed):
                self.assertNotIn('debtor_name', extract_appointment_fields([
                    CAPTION + 'УСТАНОВИЛ:\n' + changed + OPERATIVE]))

    def test_positive_debtor_submission_finding_binds_the_named_pronoun_filer(self):
        title = CAPTION.replace('ОПРЕДЕЛЕНИЕ\n',
                                'ОПРЕДЕЛЕНИЕ\nо принятии заявления о признании должника банкротом\n')
        opening = ('УСТАНОВИЛ:\nВ Арбитражный суд Учебной области поступило заявление '
                   'Примеровой Елены Максовны о признании её несостоятельной (банкротом).\n')
        finding = ('Заявление подано должником в порядке {point}статьи 213.4 '
                   'Федерального закона “О несостоятельности (банкротстве)”.\n')
        for point in ('', 'пункта 1 ', 'п.1 '):
            text = title + opening + finding.format(point=point) + OPERATIVE
            fields = extract_appointment_fields([text])
            debtor = fields['debtor_name']
            self.assertEqual(debtor['value'], 'Примерова Елена Максовна')
            self.assertEqual(text[debtor['source_start']:debtor['source_end']], 'Примеровой Елены Максовны')
            self.assertNotIn('applicant', fields)
        positive = finding.format(point='пункта 1 ')
        for changed in (positive.replace('должником', 'кредитором'), positive.replace('213.4', '213.5'),
                        positive.replace('213.4', '213.4, 213.5'), positive.replace('213.4', '213.45'),
                        positive.replace('подано', 'не подано'), '«' + positive + '»',
                        '\f' + positive, 'В другом деле ранее суд указал:\n' + positive,
                        'Кредитор Образцов Марк Львович подал другое заявление.\n' + positive):
            with self.subTest(changed=changed):
                self.assertNotIn('debtor_name', extract_appointment_fields([title + opening + changed + OPERATIVE]))
        good = title + opening + positive + OPERATIVE
        adverse = good.replace('подано должником', 'подано кредитором')
        self.assertNotIn('debtor_name', extract_appointment_fields([good, adverse]))
        self.assertNotIn('debtor_name', extract_appointment_fields([title + opening + OPERATIVE]))

    def test_debtor_submission_proof_allows_one_filing_date_and_standalone_page_marker(self):
        lead = ('УСТАНОВИЛ:\n{date}В Арбитражный суд Учебной области{trailing} поступило заявление '
                'Примеровой Елены Максовны о признании её несостоятельной (банкротом).\n')
        proof = ('Заявление подано должником в порядке пункта 1 статьи 213.4 '
                 'Федерального закона{gap}«О несостоятельности (банкротстве)».\n')
        for date, trailing in (('', ''), ('01.05.2099 ', ''), ('01.05.2099 г. ', ''),
                               ('', ' 01.05.2099')):
            for gap in (' ', '\n1\n', '\r\n 12 \r\n'):
                with self.subTest(date=date, trailing=trailing, gap=gap):
                    text = CAPTION + lead.format(date=date, trailing=trailing) + proof.format(gap=gap) + OPERATIVE
                    fields = extract_appointment_fields([text])
                    self.assertEqual(fields['debtor_name']['value'], 'Примерова Елена Максовна')
                    self.assertNotIn('applicant', fields)
        for date, trailing in (('31.02.2099 ', ''), ('01.05.2099 ', ' 02.05.2099'),
                               ('Дата обращения 01.05.2099 ', ''), ('01.05.2099\f\n', '')):
            with self.subTest(date=date, trailing=trailing):
                text = CAPTION + lead.format(date=date, trailing=trailing) + proof.format(gap='\n1\n') + OPERATIVE
                self.assertNotIn('debtor_name', extract_appointment_fields([text]))
        for gap in (' 1 ', '\n123\n', '\n1.\n', '\n1\nКредитор: иной заявитель\n', '\n1\f\n'):
            with self.subTest(gap=gap):
                text = CAPTION + lead.format(date='01.05.2099 ', trailing='') + proof.format(gap=gap) + OPERATIVE
                self.assertNotIn('debtor_name', extract_appointment_fields([text]))
        valid = CAPTION + lead.format(date='01.05.2099 ', trailing='') + proof.format(gap='\n1\n') + OPERATIVE
        for changed in (valid.replace('подано должником', 'подано кредитором'),
                        valid.replace('213.4', '213.5'), valid.replace('банкротстве)', 'банковстве)'),
                        valid.replace('подано должником', 'не подано должником')):
            with self.subTest(changed=changed):
                self.assertNotIn('debtor_name', extract_appointment_fields([changed]))

    def test_filing_proof_cannot_cross_another_petition_or_reported_applicant_assertion(self):
        opening = ('УСТАНОВИЛ:\nВ Арбитражный суд Учебной области поступило заявление '
                   'Примеровой Елены Максовны о признании её несостоятельной (банкротом).\n')
        proof = ('Заявление подано должником в порядке статьи 213.4 '
                 'Федерального закона «О несостоятельности (банкротстве)».\n')
        for context in ('', 'Заявителем приложены необходимые документы.\n',
                        'К заявлению приложены копии документов.\n',
                        'Суд проверил доводы заявителя.\n'):
            with self.subTest(context=context):
                fields = extract_appointment_fields([CAPTION + opening + context + proof + OPERATIVE])
                self.assertEqual(fields['debtor_name']['value'], 'Примерова Елена Максовна')
        for context in ('Суд перешёл к другому заявлению.\n',
                        'Суд рассмотрел обстоятельства иного заявления.\n',
                        'Заявитель изложил своё утверждение.\n',
                        'Заявитель ранее указывал на следующие обстоятельства.\n',
                        'По мнению заявителя имелись следующие основания.\n'):
            with self.subTest(context=context):
                fields = extract_appointment_fields([CAPTION + opening + context + proof + OPERATIVE])
                self.assertNotIn('debtor_name', fields)

    def test_named_current_relief_request_exposes_only_a_source_bound_review_candidate(self):
        filing = ('УСТАНОВИЛ:\n01.05.2099 в Арбитражный суд Учебной области поступило заявление '
                  'Примеровой Елены Максовны о признании её несостоятельной (банкротом).\n')
        for number in ('1.', '1)'):
            request = ('Заявитель просит:\n' + number
                       + ' Признать Примерову Елену Максовну несостоятельной (банкротом).\n')
            text = CAPTION + filing + request + OPERATIVE + 'Назначить судебное заседание на 21.06.2099.'
            before = extract_appointment_fields([text])
            candidate = appointment_requested_filer(text)
            self.assertEqual(candidate['value'], 'Примерова Елена Максовна')
            self.assertEqual(candidate['case'], 'А99-4321/2099')
            self.assertEqual(text[candidate['source_start']:candidate['source_end']], 'Примерову Елену Максовну')
            self.assertEqual(text[candidate['role_source_start']:candidate['role_source_end']], request.strip().rstrip('.'))
            self.assertEqual(extract_appointment_fields([text]), before)
            self.assertNotIn('debtor_name', before)
            self.assertEqual(before['applicant']['value'], candidate['value'])

    def test_named_relief_review_candidate_rejects_foreign_reported_and_unowned_requests(self):
        filing = ('УСТАНОВИЛ:\nВ Арбитражный суд Учебной области поступило заявление '
                  'Примеровой Елены Максовны о признании её несостоятельной (банкротом).\n')
        request = ('Заявитель просит:\n1. Признать Примерову Елену Максовну '
                   'несостоятельной (банкротом).\n')
        text = CAPTION + filing + request + OPERATIVE + 'Назначить судебное заседание на 21.06.2099.'
        for changed in (
            text.replace('Примерову Елену Максовну', 'Образцову Анну Петровну'),
            text.replace('Примерову Елену Максовну', 'её'),
            text.replace('Заявитель просит:', 'Кредитор просит:'),
            text.replace('1. Признать', '1. Не признать'),
            text.replace('1. Признать', '2. Признать'),
            text.replace(request, '«' + request + '»'),
            text.replace(request, 'В другом деле ранее суд указал:\n' + request),
            text.replace(request, 'Суд перешёл к другому заявлению.\n' + request),
            text.replace(request, '\f' + request),
            text.replace(request, request + 'Представитель Образцов Марк Львович представил документы.\n'),
            text.replace(request, request + 'Дело № А99-7777/2099.\n'),
            text.replace(filing, 'Заявитель: ООО «Учебный банк»\n' + filing),
            text.replace(filing, 'Рассмотрев заявление ПАО «Учебный банк» о банкротстве.\n' + filing),
            text.replace('поступило заявление', 'не поступило заявление'),
            text.replace('о признании её', 'в интересах другого лица о признании её'),
            text + '\nВозвратить заявление должнику.',
        ):
            with self.subTest(changed=changed):
                self.assertIsNone(appointment_requested_filer(changed))

    def test_explicit_creditor_caption_keeps_both_named_parties(self):
        text = (CAPTION + 'Рассмотрев заявление кредитора Образцова Марка Львовича '
                'о признании гражданки Примеровой Елены Максовны несостоятельной (банкротом).'
                + OPERATIVE + 'Назначить судебное заседание на 21.06.2099.')
        fields = extract_appointment_fields([text])
        self.assertEqual(fields['applicant']['value'], 'Образцов Марк Львович')
        self.assertEqual(fields['debtor_name']['value'], 'Примерова Елена Максовна')
        contradictory = text.replace('о признании гражданки Примеровой Елены Максовны', 'о признании себя')
        self.assertNotIn('debtor_name', extract_appointment_fields([contradictory]))

    def test_court_requires_a_complete_literal_caption_and_respects_page_breaks(self):
        for clipped in ('Арбитражный суд Учебного к.',
                        'Арбитражный суд Учебного ка',
                        'Арбитражный суд Учебной',
                        'Арбитражный суд Республики',
                        '«\nАрбитражный суд Учебной Республики\n»',
                        '«Цитируемый старый акт\f\nАрбитражный суд Учебной Республики\n»',
                        'В предыдущем определении указано:\nАрбитражный суд Учебной Республики',
                        'Арбитражный суд Учебного\fкрая',
                        'Арбитражный суд\nОПРЕДЕЛЕНИЕ'):
            with self.subTest(clipped=clipped):
                caption = CAPTION.replace('Арбитражный суд Учебной области', clipped) + RECITAL
                self.assertNotIn('court', extract_appointment_fields([caption]))
        for raw, expected in (('Арбитражный суд Учебного\nкрая', 'Арбитражный суд Учебного края'),
                              ('Арбитражный суд\nУчебной Народной Республики',
                               'Арбитражный суд Учебной Народной Республики'),
                              ('Арбитражный суд Учебной\nРеспублики', 'Арбитражный суд Учебной Республики'),
                              ('Арбитражный суд Учебной области', 'Арбитражный суд Учебной области')):
            text = CAPTION.replace('Арбитражный суд Учебной области', raw) + RECITAL
            field = extract_appointment_fields([text])['court']
            self.assertEqual(field['value'], expected)
            self.assertEqual(text[field['source_start']:field['source_end']], raw)

    def test_dated_masthead_takes_precedence_over_a_later_incomplete_court_line(self):
        fragment = 'Арбитражный суд Учебно\n'
        text = CAPTION + fragment + RECITAL
        field = extract_appointment_fields([text])['court']
        self.assertEqual(field['value'], 'Арбитражный суд Учебной области')
        self.assertEqual(field['source'], 'appointment:text')
        self.assertEqual(text[field['source_start']:field['source_end']], field['value'])

        for uncertain in (CAPTION + 'Арбитражный суд Второго края\n' + RECITAL,
                          CAPTION + 'Арбитражный суд Москвы\n' + RECITAL,
                          CAPTION + fragment.rstrip() + ' в составе судьи.\n' + RECITAL,
                          CAPTION + '\f' + fragment + RECITAL,
                          CAPTION.replace('5 мая 2099 г.\n', fragment + '5 мая 2099 г.\n') + RECITAL,
                          CAPTION.replace('5 мая 2099 г.\n', '') + fragment + RECITAL,
                          '«\n' + CAPTION + '»\n' + fragment + RECITAL):
            with self.subTest(uncertain=uncertain):
                self.assertNotIn('court', extract_appointment_fields([uncertain]))

    def test_initial_named_petition_separates_explicit_debtor_from_filer(self):
        opening = ('Ознакомившись с заявлением Образцова Петра Сергеевича '
                   '(дата рождения: 01.01.1980) о признании ')
        explicit = opening + 'гражданки Примеровой Елены Максовны несостоятельной (банкротом).'
        fields = extract_appointment_fields([CAPTION + explicit])
        self.assertEqual(fields['debtor_name']['value'], 'Примерова Елена Максовна')
        self.assertEqual(fields['applicant']['value'], 'Образцов Пётр Сергеевич')
        for paragraph in (opening + 'гражданина несостоятельным (банкротом).', '«' + explicit + '»'):
            fields = extract_appointment_fields([CAPTION + paragraph])
            self.assertNotIn('debtor_name', fields)
            self.assertNotIn('applicant', fields)

    def test_unpunctuated_acceptance_order_does_not_promote_a_request_to_a_hearing(self):
        schedule = 'Назначить судебное заседание на 21.06.2099.'
        prefix = CAPTION + RECITAL + OPERATIVE
        self.assertIn('hearing_date', extract_appointment_fields([
            prefix + 'Принять к производству\n' + schedule]))
        self.assertNotIn('hearing_date', extract_appointment_fields([
            prefix + 'Принять к производству заявление, в котором заявитель просит\n' + schedule]))
        self.assertNotIn('hearing_date', extract_appointment_fields([
            prefix + '«Принять к производству\n' + schedule + '»']))

    def test_court_applies_self_filing_provision_to_the_named_citizens_petition(self):
        literal = 'Примеровой Елены Максовны'
        heading = 'ознакомившись с заявлением гражданки ' + literal
        bio = ' (01.01.1980 года рождения, место рождения: г. Учебный)'
        request = ' о признании гражданки несостоятельной (банкротом),\nУСТАНОВИЛ:\n'
        finding = ('Заявление соответствует требованиям, предусмотренным статьями 125, 126\n'
                   'Арбитражного процессуального кодекса Российской Федерации и ст. 37, 213.4\n'
                   'Федерального закона о несостоятельности (банкротстве).\n')
        text = CAPTION + heading + bio + request + finding
        fields = extract_appointment_fields([text])
        debtor = fields['debtor_name']
        self.assertEqual(debtor['value'], 'Примерова Елена Максовна')
        self.assertEqual(text[debtor['source_start']:debtor['source_end']], literal)
        self.assertNotIn('applicant', fields)
        for mutation in (
            text.replace('213.4', '213.5'),
            text.replace('213.4', '213.4, 213.5'),
            text.replace('213.4', '213.45'),
            text.replace('ОПРЕДЕЛЕНИЕ\n', 'ОПРЕДЕЛЕНИЕ\nо принятии заявления должника\n')
                .replace('ознакомившись с заявлением гражданки', 'Рассмотрев заявление')
                .replace('о признании гражданки', 'о признании её').replace('213.4', '213.5'),
            text.replace('Заявление соответствует', 'Заявление не соответствует'),
            text.replace(finding, 'Суд сослался на статью 213.4 Федерального закона.'),
            text.replace(finding, 'Кредитор подал заявление.\n' + finding),
            text.replace(finding, '\f' + finding),
            text.replace(heading, '«\n' + heading) + '»',
            text.replace('место рождения: г. Учебный', 'представитель Макетов Пётр Олегович'),
        ):
            with self.subTest(mutation=mutation):
                self.assertNotIn('debtor_name', extract_appointment_fields([mutation]))

    def test_ocr_punctuation_in_act_caption_date_does_not_borrow_filing_or_birth_date(self):
        header = CAPTION.replace('5 мая 2099 г.', '24 октября.2099 года.')
        clause = ('Ознакомившись с заявлением\nПАО «Учебный банк»\n'
                  'к Примеровой Елене Максовне, дата рождения: 11.08.1980\n'
                  'о несостоятельности (банкротстве), суд установил:\n')
        fields = extract_appointment_fields([header + clause])
        self.assertEqual(fields['doc_date']['value'], '24.10.2099')
        date = fields['doc_date']
        self.assertEqual(header[date['source_start']:date['source_end']], '24 октября.2099')
        for caption in ('24 октября.2099 года. Дата поступления заявления',
                        'Дата подачи заявления: 24 октября.2099', '32 октября.2099', '\f24 октября.2099', ''):
            with self.subTest(caption=caption):
                self.assertNotIn('doc_date', extract_appointment_fields([CAPTION.replace('5 мая 2099 г.', caption) + clause]))

    def test_company_petition_names_applicant_and_distinct_debtor(self):
        company = 'ПАО «Учебный банк»'
        literal = 'Примеровой Елене Максовне'
        clause = ('Ознакомившись с заявлением\n' + company + '\nк ' + literal
                  + ', дата рождения: 11.08. 1980, место рождения: г. Учебный, '
                  'место жительства: г. Учебный, ул. Тестовая, д. 1, '
                  'ИНН: 990014232035\nо несостоятельности (банкротстве), суд установил:\n')
        text = CAPTION + clause
        fields = extract_appointment_fields([text])
        for key, value, span in (('applicant', company, company),
                                 ('debtor_name', 'Примерова Елена Максовна', literal)):
            field = fields[key]
            self.assertEqual(field['value'], value)
            self.assertEqual(text[field['source_start']:field['source_end']], span)
        self.assertNotIn('debtor_inn', fields)
        for bad in ('«' + clause + '»', clause.replace('»', ''), clause.replace('\nк ', '\fк '),
                    clause.replace('\nк ', ' в лице Макетова Петра Олеговича к '),
                    clause.replace(', дата рождения', ' и Макетову Петру Олеговичу, дата рождения'),
                    clause.replace('несостоятельности (банкротстве)', 'банкротстве другого гражданина'),
                    'В предыдущем определении суд указал: ' + clause,
                    'Суд установил, что ранее подано заявление.\n' + clause):
            with self.subTest(clause=bad):
                rejected = extract_appointment_fields([CAPTION + bad])
                self.assertNotIn('debtor_name', rejected)
                self.assertNotIn('applicant', rejected)

    def test_operative_petition_check_sets_the_next_hearing(self):
        prefix = CAPTION + RECITAL + OPERATIVE
        clause = 'Назначить проверку обоснованности заявления на 21.06.2099 в 09:20.'
        fields = appointment_task_proposal([prefix + clause])['fields']
        hearing = fields['hearing_date']
        self.assertEqual(hearing['value'], '21.06.2099')
        self.assertEqual((prefix + clause)[hearing['source_start']:hearing['source_end']], '21.06.2099')
        unclosed_caption_quote = CAPTION + '«Описание источника.\n' + RECITAL + OPERATIVE
        self.assertEqual(extract_appointment_fields([unclosed_caption_quote + clause])['hearing_date']['value'], '21.06.2099')
        for text in (clause + '\n2. Отменить проверку обоснованности заявления.',
                     'Принять заявление. Указать: «Ранее заявление принято.\n2. ' + clause + '»',
                     'Не ' + clause.lower()):
            with self.subTest(text=text):
                self.assertNotIn('hearing_date', extract_appointment_fields([prefix + text]))

    def test_orders_setting_the_creditors_claim_review_have_a_source_bound_date(self):
        prefix = CAPTION + RECITAL + OPERATIVE
        review = 'дело по рассмотрению обоснованности требований кредитора к должнику'
        clause = f'2. Назначить {review}\nв судебном заседании на 21 июня 2099 года на 09 час. 20 мин.'
        for order in (
            clause,
            clause.replace('к должнику\nв судебном заседании', 'к судебному разбирательству'),
        ):
            fields = extract_appointment_fields([prefix + order])
            self.assertEqual(fields['hearing_date']['value'], '21.06.2099')
            self.assertEqual(fields['hearing_time']['value'], '09:20')
            self.assertEqual((prefix + order)[fields['hearing_date']['source_start']:
                                             fields['hearing_date']['source_end']], '21 июня 2099')
        for order in (
            '«\n' + clause + '»',
            'Предыдущее решение приведено ниже.\n' + clause,
            clause.replace('Назначить', 'Не назначить'),
            clause.replace('в судебном заседании', 'после окончания срока представления доказательств'),
            clause.replace('на 21 июня', 'на дату из определения от 21 июня'),
            clause.replace('21 июня', '31 июня 2099 года либо 22 июня'),
            clause.replace('в судебном заседании', '\fв судебном заседании'),
            clause + f'\n3. Отменить {review}.',
            clause + f'\n3. {review} отменить.',
            clause + f'\n3. {review} перенести на 23 июня 2099 года.',
            clause + '\n3. Назначить предварительное судебное заседание на 23 июня 2099 года.',
            '\fДело № А91-73/2099\n' + clause,
        ):
            with self.subTest(order=order):
                fields = extract_appointment_fields([prefix + order])
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)
        for variants in (
            [CAPTION + '«Цитата предыдущего акта\f' + OPERATIVE + clause + '»'],
            [prefix + clause, prefix + clause.replace('21 июня', '22 июня')],
        ):
            fields = extract_appointment_fields(variants)
            self.assertNotIn('hearing_date', fields)
            self.assertNotIn('hearing_time', fields)

    def test_appointment_evidence_reaches_the_office_parser_with_date_only(self):
        text = (CAPTION + RECITAL + OPERATIVE
                + 'Назначить судебное заседание на 21 июня 2099 года.\n')
        with patch('sro_robot.core.ocr.recognize', return_value=[text]):
            card = parse_file('synthetic-assignment.png')
        evidence = card.appointment_evidence
        self.assertEqual(evidence['source'], 'appointment-ocr:v1')
        fields = evidence['fields']
        self.assertEqual(fields['case_number']['value'], 'А99-4321/2099')
        self.assertEqual(fields['doc_date']['value'], '05.05.2099')
        self.assertEqual(fields['hearing_date']['value'], '21.06.2099')
        self.assertEqual(fields['debtor_name']['value'], 'Примерова Елена Максовна')
        self.assertNotIn('applicant', fields)
        self.assertNotIn('hearing_time', fields)
        self.assertNotIn('debtor_inn', fields)

    def test_source_type_does_not_infer_staff_refusal_or_generic_disposition(self):
        base = CAPTION + RECITAL + OPERATIVE
        self.assertIsNone(appointment_task_proposal([base + 'Отказать в удовлетворении требования.']))
        proposed = appointment_task_proposal([base + 'Отказать в утверждении финансового управляющего.'])
        self.assertEqual(proposed['fields']['case_number']['value'], 'А99-4321/2099')
        self.assertNotIn('refusal', proposed['fields'])
        self.assertNotIn('practitioner', proposed['fields'])

    def test_same_case_photo_caption_recovers_act_date_and_named_debtor(self):
        main = (CAPTION.replace('5 мая 2099 г.\n', '') + 'Рассмотрев дело о банкротстве.\n' + OPERATIVE
                + 'Назначить судебное заседание на 21 июня 2099 года.\n')
        caption = CAPTION + 'Должник: Примерова Елена Максовна.\nРассмотрев дело о банкротстве.\n'
        self.assertIsNone(appointment_task_proposal([main], lambda: [caption.replace('4321', '7654')]))
        with patch('sro_robot.core.ocr.recognize', return_value=[main]), patch(
            'sro_robot.core.ocr.read_appointment_photo_caption', return_value=[caption],
        ) as rescan:
            card = parse_file('synthetic-assignment.png', appointment_caption=True)
        rescan.assert_called_once()
        fields = card.appointment_evidence['fields']
        self.assertEqual(fields['doc_date']['value'], '05.05.2099')
        self.assertEqual(fields['debtor_name']['value'], 'Примерова Елена Максовна')
        self.assertEqual(fields['debtor_name']['source_variant'], 1)
        self.assertEqual(fields['hearing_date']['source_variant'], 0)

    def test_photo_caption_read_failure_keeps_the_primary_proposal(self):
        main = (CAPTION + 'Рассмотрев дело о банкротстве.\n' + OPERATIVE
                + 'Назначить судебное заседание на 21 июня 2099 года.\n')
        primary = appointment_task_proposal([main])
        with patch('sro_robot.core.ocr.read_appointment_photo_caption', side_effect=OSError) as rescan:
            self.assertEqual(appointment_task_proposal([main], rescan), primary)
        rescan.assert_called_once()
        self.assertEqual(primary['fields']['hearing_date']['value'], '21.06.2099')

    def test_live_hearing_distinct_from_past_hearing_and_deadline(self):
        text = (CAPTION + RECITAL + 'Ранее просила утвердить управляющего. '
                'Прошлое судебное заседание состоялось 02.05.2099 в 16:30.\n' + OPERATIVE
                + 'Назначить судебное заседание на 10:45 мск 31.05.2099 в помещении суда.\n'
                '2. Предложить представить документы до 24.05.2099.\n\f')
        fields = extract_appointment_fields([text, text])
        self.assertEqual({k: v['value'] for k, v in fields.items()}, {
            'case_number': 'А99-4321/2099', 'court': 'Арбитражный суд Учебной области',
            'doc_date': '05.05.2099',
            'debtor_name': 'Примерова Елена Максовна',
            'hearing_date': '31.05.2099', 'hearing_time': '10:45',
        })
        for item in fields.values():
            self.assertEqual(item['source_variant'], 0)
            self.assertEqual(item['source_page'], 1)
            self.assertTrue(text[item['source_start']:item['source_end']])
        hearing = fields['hearing_date']
        self.assertEqual(text[hearing['source_start']:hearing['source_end']], '31.05.2099')

    def test_hearing_as_review_of_application_and_ocr_punctuation(self):
        text = (CAPTION + RECITAL + OPERATIVE
                + '2. Рассмотрение «обоснованности заявления должника о признании банкротом '
                'назначить на 21 июня 2099 г. на 09 час, 20\n| мин. в зале суда.\n')
        fields = extract_appointment_fields([text])
        self.assertEqual(fields['hearing_date']['value'], '21.06.2099')
        self.assertEqual(fields['hearing_time']['value'], '09:20')

    def test_reverse_operative_hearing_keeps_exact_schedule_spans(self):
        for subject in ('Судебное заседание', 'Предварительное судебное заседание',
                        'Судебное заседание по рассмотрению заявления',
                        'Судебное заседание по рассмотрению обоснованности заявления должника'):
            text = CAPTION + RECITAL + OPERATIVE + subject + ' назначить на 21 июня 2099 г. в 09:20.'
            with self.subTest(subject=subject):
                fields = extract_appointment_fields([text])
                self.assertTrue(has_hearing_appointment([text]))
                for key, value, literal in (('hearing_date', '21.06.2099', '21 июня 2099'),
                                            ('hearing_time', '09:20', '09:20')):
                    source = fields[key]
                    self.assertEqual(source['value'], value)
                    self.assertEqual(source['source_variant'], 0)
                    self.assertEqual(text[source['source_start']:source['source_end']], literal)

    def test_reverse_hearing_request_quote_and_negation_are_not_current_instructions(self):
        for clause in (
            'Ранее судебное заседание назначить на 21.06.2099 в 09:20.',
            'Судебное заседание не назначить на 21.06.2099 в 09:20.',
            'Отказать в просьбе судебное заседание назначить на 21.06.2099 в 09:20.',
            'Указать, что ранее было определено:\nСудебное заседание назначить на 21.06.2099 в 09:20.',
            'Указать, что ранее было определено:\n2. Судебное заседание назначить на 21.06.2099 в 09:20.',
            '«Судебное заседание назначить на 21.06.2099 в 09:20».',
        ):
            text = CAPTION + RECITAL + OPERATIVE + clause
            with self.subTest(clause=clause):
                self.assertFalse(has_hearing_appointment([text]))
                fields = extract_appointment_fields([text])
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)

    def test_reverse_hearing_conflict_revision_and_past_date_stay_incomplete(self):
        first = 'Судебное заседание назначить на 21.06.2099 в 09:20.'
        for clause in (
            first + '\n2. Судебное заседание назначить на 22.06.2099 в 10:30.',
            first + '\n2. Отменить назначенное судебное заседание.',
            first + '\n2. Дату судебного заседания исправить на 22.06.2099.',
            first.replace('21.06.2099', '03.05.2099'),
        ):
            text = CAPTION + RECITAL + OPERATIVE + clause
            with self.subTest(clause=clause):
                self.assertTrue(has_hearing_appointment([text]))
                fields = extract_appointment_fields([text])
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)

    def test_reverse_hearing_cancellation_is_distinct_from_a_denied_request_or_quote(self):
        first = 'Судебное заседание назначить на 21.06.2099 в 09:20.\n'
        cancellations = (
            'Отменить назначение судебного заседания.',
            'Назначенное судебное заседание отменить.',
            'Отменить ранее назначенное судебное заседание.',
        )
        for cancellation in cancellations:
            with self.subTest(cancellation=cancellation):
                text = CAPTION + RECITAL + OPERATIVE + first + '2. ' + cancellation
                fields = extract_appointment_fields([text])
                self.assertTrue(has_hearing_appointment([text]))
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)
        for mention in (
            '2. Отказать в отмене назначения судебного заседания.',
            '2. Отказать в удовлетворении просьбы отменить ранее назначенное судебное заседание.',
            'Указать, что ранее было определено:\n2. Отменить назначение судебного заседания.',
            'Указать, что ранее было определено:\nНазначенное судебное заседание отменить.',
            '«Отменить ранее назначенное судебное заседание».',
        ):
            with self.subTest(mention=mention):
                fields = extract_appointment_fields([CAPTION + RECITAL + OPERATIVE + first + mention])
                self.assertEqual(fields['hearing_date']['value'], '21.06.2099')
                self.assertEqual(fields['hearing_time']['value'], '09:20')

    def test_named_practitioner_and_applicant_are_different_roles(self):
        text = (CAPTION + 'Рассмотрев заявление Образцова Марка Львовича о признании '
                'иного гражданина банкротом.' + OPERATIVE
                + '1. Утвердить Макетову Лидию Семёновну финансовым управляющим.\n')
        fields = extract_appointment_fields([text])
        self.assertEqual(fields['applicant']['value'], 'Образцов Марк Львович')
        self.assertEqual(fields['practitioner']['value'], 'Макетова Лидия Семёновна')
        self.assertNotIn('debtor_name', fields)
        self.assertNotIn('hearing_date', fields)

    def test_third_party_petition_names_both_participants(self):
        text = (CAPTION + 'Рассмотрев заявление Образцова Марка Львовича о признании гражданки '
                'Примеровой Елены Максовны несостоятельной (банкротом).' + OPERATIVE
                + 'Назначить судебное заседание на 21.06.2099.')
        fields = appointment_task_proposal([text])['fields']
        for key, value, literal in (
            ('applicant', 'Образцов Марк Львович', 'Образцова Марка Львовича'),
            ('debtor_name', 'Примерова Елена Максовна', 'Примеровой Елены Максовны'),
        ):
            field = fields[key]
            self.assertEqual(field['value'], value)
            self.assertEqual(text[field['source_start']:field['source_end']], literal)

    def test_self_filer_is_not_copied_from_an_applicant_label(self):
        for wording in ('о признании себя несостоятельным (банкротом)', 'о собственном банкротстве'):
            with self.subTest(wording=wording):
                text = (CAPTION + 'Заявитель: Образцов Петр Сергеевич.\n'
                        f'Рассмотрев заявление Образцова Петра Сергеевича {wording}.\n'
                        + OPERATIVE + 'Назначить судебное заседание на 21.06.2099.')
                fields = appointment_task_proposal([text])['fields']
                self.assertEqual(fields['debtor_name']['value'], 'Образцов Пётр Сергеевич')
                self.assertNotIn('applicant', fields)

    def test_same_name_in_two_explicit_roles_does_not_establish_self_filing(self):
        text = (CAPTION + 'Заявитель: Образцов Пётр Сергеевич (ИНН 990004321007).\n'
                'Должник: Образцов Пётр Сергеевич (ИНН 990014232035).\n'
                'Рассмотрев заявление Образцова Петра Сергеевича о признании гражданина '
                'Образцова Петра Сергеевича банкротом.' + OPERATIVE
                + 'Назначить судебное заседание на 21.06.2099.')
        fields = appointment_task_proposal([text])['fields']
        self.assertEqual(fields['applicant']['value'], fields['debtor_name']['value'])
        self.assertNotEqual(fields['applicant']['source_start'], fields['debtor_name']['source_start'])

    def test_caption_declaring_debtor_petition_can_resolve_third_person_pronoun(self):
        text = ('Рассмотрев заявление Образцовой Елены Максовны '
                'о признании её несостоятельной (банкротом).' + OPERATIVE
                + 'Назначить судебное заседание на 21.06.2099.')
        title = CAPTION.replace('ОПРЕДЕЛЕНИЕ\n', 'ОПРЕДЕЛЕНИЕ\nо принятии заявления должника к производству\n')
        self.assertIn('applicant', appointment_task_proposal([CAPTION + text])['fields'])
        fields = appointment_task_proposal([title + text])['fields']
        self.assertEqual(fields['debtor_name']['value'], 'Образцова Елена Максовна')
        self.assertNotIn('applicant', fields)
        direct_debtor = 'Должник: Образцова Элина Максовна.\n'
        fields = appointment_task_proposal([title + direct_debtor + text])['fields']
        self.assertEqual(fields['debtor_name']['value'], 'Образцова Элина Максовна')
        self.assertNotIn('applicant', fields)

    def test_debtor_label_after_personal_details_links_the_filer(self):
        name = 'Образцова Елена Максовна'
        bio = ', 01.01.1980 года рождения, место рождения: г. Учебный,\nИНН: 990014232035 '
        petition = ('(далее — должник) обратилась в Арбитражный суд Учебной области\n'
                    'с заявлением о несостоятельности (банкротстве).')
        hearing = OPERATIVE + 'Назначить судебное заседание на 21.06.2099.'
        text = CAPTION + 'Суд установил:\n' + name + bio + petition + hearing
        fields = appointment_task_proposal([text])['fields']
        debtor = fields['debtor_name']
        self.assertEqual(debtor['value'], name)
        self.assertEqual(text[debtor['source_start']:debtor['source_end']], name)
        self.assertNotIn('applicant', fields)
        self.assertNotIn('debtor_inn', fields)

        clause = name + bio + petition
        for uncertain in (
            '«' + clause + '»',
            name + bio + '\f' + petition,
            name + bio + 'её представитель ' + petition,
            name + bio + 'Макетов Пётр Олегович ' + petition,
            name + ', 01.01.1980 года рождения. Макетов П. О. ' + petition,
            name + ', 01.01.1980 года рождения. Макетов Пётр ' + petition,
            name + ', 01.01.1980 года рождения, место рождения: г. Учебный\nМакетов Пётр ' + petition,
            name + ', 01.01.1980 года рождения, место рождения:\nМакетов Пётр ' + petition,
            clause.replace('о несостоятельности (банкротстве)', 'о банкротстве другого гражданина'),
        ):
            with self.subTest(clause=uncertain):
                fields = appointment_task_proposal([CAPTION + 'Суд установил:\n' + uncertain + hearing])['fields']
                self.assertNotIn('debtor_name', fields)

    def test_embedded_hearing_request_is_not_an_operative_appointment(self):
        for request in (
            'Отказать в удовлетворении ходатайства назначить судебное заседание',
            'Не назначить судебное заседание',
            'Указать, что ранее было определено назначить судебное заседание',
            'Отказать в удовлетворении ходатайства\nназначить судебное заседание',
            'Указать, что ранее было определено:\nназначить судебное заседание',
            'Указать, что ранее было определено:\n1. Назначить судебное заседание',
        ):
            text = (CAPTION + RECITAL + OPERATIVE + request + ' на 31.05.2099 в 12:30.\n'
                    'Утвердить финансовым управляющим Макетова Марка Львовича.')
            with self.subTest(request=request):
                fields = extract_appointment_fields([text])
                self.assertFalse(has_hearing_appointment([text]))
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)
                self.assertEqual(fields['practitioner']['value'], 'Макетов Марк Львович')

    def test_direct_hearing_clause_can_follow_another_operative_sentence(self):
        for separator in ('. ', '; ', '.\n2. ', '.\n2) '):
            text = (CAPTION + RECITAL + OPERATIVE + 'Принять заявление к производству' + separator
                    + 'Назначить судебное заседание на 31.05.2099 в 12:30.')
            with self.subTest(separator=separator):
                fields = extract_appointment_fields([text])
                self.assertTrue(has_hearing_appointment([text]))
                self.assertEqual(fields['hearing_date']['value'], '31.05.2099')
                self.assertEqual(fields['hearing_time']['value'], '12:30')

    def test_acceptance_and_hearing_can_share_one_operative_clause(self):
        hearing = 'назначить судебное заседание на 31.05.2099 в 12:30.'
        for acceptance in ('Принять заявление к производству, ', '1. Принять заявление к производству, ',
                           'Принять заявление к производству,\n'):
            text = CAPTION + RECITAL + OPERATIVE + acceptance + hearing
            with self.subTest(acceptance=acceptance):
                fields = extract_appointment_fields([text])
                self.assertTrue(has_hearing_appointment([text]))
                self.assertEqual(fields['hearing_date']['value'], '31.05.2099')
                self.assertEqual(fields['hearing_time']['value'], '12:30')
                date = fields['hearing_date']
                self.assertEqual(text[date['source_start']:date['source_end']], '31.05.2099')
        for introduction in (
            'Принять заявление к производству, предложить ',
            'Принять заявление к производству, но не ',
            'Отказать в ходатайстве принять заявление к производству, ',
            'Указать, что ранее было постановлено:\nПринять заявление к производству, ',
            'Предложить представить документы\n',
        ):
            text = CAPTION + RECITAL + OPERATIVE + introduction + hearing
            with self.subTest(introduction=introduction):
                fields = extract_appointment_fields([text])
                self.assertFalse(has_hearing_appointment([text]))
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)

    def test_practitioner_approval_requires_a_direct_operative_instruction(self):
        approval = 'Утвердить финансовым управляющим Макетова Марка Львовича.'
        for introduction in (
            'Отказать в удовлетворении ходатайства\n',
            'Указать, что прежним определением было предписано:\n',
            'Указать, что прежним определением было предписано:\n1. ',
        ):
            with self.subTest(introduction=introduction):
                fields = extract_appointment_fields([CAPTION + RECITAL + OPERATIVE + introduction + approval])
                self.assertNotIn('practitioner', fields)
        for introduction in ('', '1. ', 'Принять заявление к производству. ',
                             'Принять заявление к производству; ', 'Принять заявление к производству.\n2) '):
            with self.subTest(introduction=introduction):
                text = CAPTION + RECITAL + OPERATIVE + introduction + approval
                fields = extract_appointment_fields([text])
                practitioner = fields['practitioner']
                self.assertEqual(practitioner['value'], 'Макетов Марк Львович')
                self.assertEqual(text[practitioner['source_start']:practitioner['source_end']],
                                 'Макетова Марка Львовича')

    def test_revised_or_cancelled_hearing_does_not_keep_the_original_schedule(self):
        for revision in (
            'Исправить дату судебного заседания: вместо 31.05.2099 читать 01.06.2099.',
            'Исправить в определении от 05.05.2099 дату судебного заседания: '
            'вместо 31.05.2099 читать 01.06.2099.',
            'Изменить время судебного заседания на 13:30.',
            'Дату судебного заседания исправить на 01.06.2099.',
            'Время судебного заседания изменить на 13:30.',
            'Место проведения судебного заседания уточнить: зал 4.',
            'Внести исправления в дату судебного заседания: '
            'вместо 31.05.2099 читать 01.06.2099.',
            'Внести изменение во время судебного заседания: вместо 12:30 читать 13:30.',
            'Перенести судебное заседание на 01.06.2099 в 13:30.',
            'Отменить назначенное судебное заседание.',
        ):
            text = (CAPTION + RECITAL + OPERATIVE
                    + 'Назначить судебное заседание на 31.05.2099 в 12:30.\n2. ' + revision)
            with self.subTest(revision=revision):
                fields = extract_appointment_fields([text])
                self.assertTrue(has_hearing_appointment([text]))
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)

    def test_standalone_postponement_reads_the_new_schedule_from_the_order(self):
        prefix = CAPTION + RECITAL + OPERATIVE
        postponement = ('Отложить судебное заседание на 21.06.2099 года на 09 часов 20 минут, '
                        'которое состоится в помещении суда.')
        raw = prefix + postponement
        fields = extract_appointment_fields([raw])
        for key, value, literal in (
            ('hearing_date', '21.06.2099', '21.06.2099'),
            ('hearing_time', '09:20', '09 часов 20 минут'),
        ):
            field = fields[key]
            self.assertEqual(field['value'], value)
            self.assertEqual(raw[field['source_start']:field['source_end']], literal)
        original = prefix + 'Назначить судебное заседание на 15.06.2099 в 10:30.'
        for variants in (
            [original + '\n2. ' + postponement],
            [original, raw],
            [raw, original, original],
            [raw + '\nОтменить судебное заседание.'],
            [raw + '\nСудебное заседание на 21 июня 2099 года отменить.'],
            [raw + '\n2. ' + postponement.replace('21.06.2099', '22.06.2099')],
            [raw, prefix + 'Судебное заседание отложить на 22.06.2099 в 10:30.'],
            [raw, raw.replace('21.06.2099', '22.06.2099')],
            [prefix + f'В предыдущем акте указано: «{postponement}»'],
            [CAPTION + RECITAL + 'В другом деле суд указал:' + OPERATIVE + postponement],
            [CAPTION + RECITAL + 'В другом деле суд указал:\f' + OPERATIVE + postponement],
            [CAPTION + RECITAL + '«Здесь воспроизводится представленный акт.\f' + OPERATIVE + postponement + '»'],
            [CAPTION + RECITAL + '«Здесь воспроизводится акт с названием «Ассоциация членов «Макет» проходила проверку.'
             '\f' + OPERATIVE + postponement + '»'],
            [CAPTION + RECITAL + '«Ассоциация подала заявление к обществу «Макет» о принятии документов.'
             '\f' + OPERATIVE + postponement + '»'],
            [CAPTION + RECITAL + '«Союз представил документы об обществе «Макет» и получил копию.'
             '\f' + OPERATIVE + postponement + '»'],
            [prefix + 'Заявитель просит:\n1. Изучить документы.\n2. ' + postponement],
            [prefix + 'В другом деле суд указал:\n1. Изучить документы.\n2. ' + postponement],
            [prefix + '\fДело № А91-14/2099\n2. ' + postponement],
            [prefix + postponement.replace('на 21.06', 'на\f21.06')],
            [prefix + postponement.replace('21.06.2099', '03.05.2099')],
            [prefix + postponement.replace('21.06.2099', '31.06.2099')],
            [prefix + postponement.replace('на 21.06.2099', 'до 21.06.2099')],
        ):
            with self.subTest(variants=variants):
                result = extract_appointment_fields(variants)
                self.assertNotIn('hearing_date', result)
                self.assertNotIn('hearing_time', result)
        next_page = extract_appointment_fields([CAPTION + RECITAL + '\f' + OPERATIVE + postponement])
        self.assertEqual(next_page['hearing_date']['source_page'], 2)
        self.assertEqual(next_page['hearing_date']['value'], '21.06.2099')
        nested_org = (CAPTION + RECITAL + 'Указана саморегулируемая организация арбитражных управляющих '
                      '«Ассоциация арбитражных управляющих «Макет».\f')
        for heading_prefix in (nested_org, nested_org.replace('«Макет».', '«Макет» России».')):
            schedule = extract_appointment_fields([heading_prefix + OPERATIVE + postponement])
            self.assertEqual(schedule['hearing_date']['value'], '21.06.2099')
        postponed_date_only = prefix + 'Отложить судебное заседание на 21.06.2099.'
        initial_date_only = prefix + 'Назначить судебное заседание на 21.06.2099.'
        for primary, supplemental in (
            (postponed_date_only, prefix + 'Назначить судебное заседание на 21.06.2099 в 09:20.'),
            (initial_date_only, raw),
        ):
            result = extract_appointment_fields([primary], hearing_readings=[supplemental])
            self.assertEqual(result['hearing_date']['value'], '21.06.2099')
            self.assertNotIn('hearing_time', result)

    def test_unrelated_corrections_do_not_remove_an_explicit_schedule(self):
        for correction in (
            'Изменить порядок рассмотрения заявления.',
            'Исправить дату рождения должника на 17.04.1970.',
            'Исправить запись в протоколе судебного заседания об адресе должника.',
            'Дату протокола судебного заседания исправить на 06.05.2099.',
            'Внести исправления в дату составления протокола судебного заседания.',
            'Внести изменения в запись протокола судебного заседания об адресе должника.',
        ):
            text = (CAPTION + RECITAL + OPERATIVE
                    + 'Назначить судебное заседание на 31.05.2099 в 12:30.\n' + correction)
            with self.subTest(correction=correction):
                fields = extract_appointment_fields([text])
                self.assertEqual(fields['hearing_date']['value'], '31.05.2099')
                self.assertEqual(fields['hearing_time']['value'], '12:30')

    def test_a_revision_reading_blocks_old_schedule_from_another_reading(self):
        prefix = CAPTION + RECITAL + OPERATIVE
        original = prefix + 'Назначить судебное заседание на 31.05.2099 в 12:30.'
        revised = original + '\nИзменить время судебного заседания на 13:30.'
        revision_only = prefix + 'Перенести судебное заседание на 01.06.2099 в 13:30.'
        for variants in ([original, revised], [revised, original], [revision_only]):
            with self.subTest(variants=variants):
                self.assertTrue(has_hearing_appointment(variants))
                fields = extract_appointment_fields(variants)
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)

    def test_caption_reading_adds_debtor_details_without_overriding_case_or_schedule(self):
        primary = CAPTION + RECITAL + OPERATIVE + 'Назначить судебное заседание на 21.06.2099 в 09:20.'
        caption = (CAPTION
                   + 'Судья Арбитражного суда Учебной области Макетов А. Б., рассмотрев заявление о банкротстве.\n'
                   + 'Должник Примерова Елена Максовна (ИНН 990014232035, СНИЛС 112-233-445 95, '
                   'дата рождения: 17.04.1970, адрес регистрации: г. Учебный, ул. Макетная, д. 7, кв. 12).\n'
                   + OPERATIVE + 'Назначить судебное заседание на 23.06.2099 в 10:20.')
        fields = extract_appointment_fields([primary], [caption])
        self.assertEqual(fields['case_number']['value'], 'А99-4321/2099')
        self.assertEqual(fields['hearing_date']['value'], '21.06.2099')
        self.assertEqual(fields['hearing_time']['value'], '09:20')
        self.assertEqual(fields['judge_name']['value'], 'Макетов А. Б.')
        self.assertEqual(fields['debtor_inn']['value'], '990014232035')
        self.assertEqual(fields['debtor_snils']['value'], '112-233-445 95')
        self.assertEqual(fields['debtor_birth_date']['value'], '17.04.1970')
        address = fields['debtor_registration_address']
        self.assertEqual(address['value'], 'г. Учебный, ул. Макетная, д. 7, кв. 12')
        self.assertEqual(address['source_variant'], 1)
        self.assertEqual(caption[address['source_start']:address['source_end']], address['value'])
        different_case = caption.replace('А99-4321', 'А99-1234')
        self.assertNotIn('debtor_inn', extract_appointment_fields([primary], [different_case]))

    def test_debtor_biography_does_not_inherit_unlabelled_or_foreign_attributes(self):
        first = (CAPTION + RECITAL
                 + 'Должник Примерова Елена Максовна (СНИЛС 112-233-445 95, 990014232035).\n')
        different = first.replace('Примерова Елена Максовна (', 'Макетова Анна Олеговна (')
        quoted = first.replace('СНИЛС ', 'представитель СНИЛС ')
        self.assertNotIn('debtor_inn', extract_appointment_fields([first]))
        self.assertNotIn('debtor_snils', extract_appointment_fields([first, different]))
        self.assertNotIn('debtor_snils', extract_appointment_fields([quoted]))

    def test_debtor_id_conflicts_across_readings_or_roles_are_withheld(self):
        primary = CAPTION + RECITAL + 'Должник: Примерова Елена Максовна (ИНН 990014232035).\n'
        conflicting_id = primary.replace('990014232035', '990004321007')
        result = extract_appointment_fields([primary], [conflicting_id])
        self.assertEqual(result['debtor_name']['value'], 'Примерова Елена Максовна')
        self.assertNotIn('debtor_inn', result)
        appointment = primary + OPERATIVE + (
            'Утвердить финансовым управляющим Макетова Марка Львовича (Инн: 990014232035).'
        )
        self.assertNotIn('debtor_inn', extract_appointment_fields([appointment]))

    def test_debtor_scope_excludes_a_relatives_address(self):
        text = (CAPTION + RECITAL + 'Должник: Примерова Елена Максовна '
                '(адрес регистрации супруга: г. Учебный, ул. Макетная, д. 7, кв. 12).')
        fields = extract_appointment_fields([text])
        self.assertIn('debtor_name', fields)
        self.assertNotIn('debtor_registration_address', fields)

    def test_explicit_citizen_prefix_does_not_conflict_with_the_same_debtor_biography(self):
        for prefix, name in (('гражданин', 'Примеров Марк Львович'), ('гражданка', 'Примерова Елена Максовна')):
            text = (CAPTION + f'Должник: {prefix} {name} (ИНН 990014232035).\n'
                    'Рассмотрев заявление о банкротстве.\n' + OPERATIVE)
            with self.subTest(prefix=prefix):
                fields = extract_appointment_fields([text])
                self.assertEqual(fields['debtor_name']['value'], name)
                self.assertEqual(fields['debtor_inn']['value'], '990014232035')
                source = fields['debtor_name']
                self.assertEqual(text[source['source_start']:source['source_end']], name)

    def test_explicit_party_identities_stop_at_labeled_biography_with_exact_spans(self):
        applicant = 'Образцов Петр Сергеевич'
        debtor = 'общество с ограниченной ответственностью «Учебная Компания (Север)»'
        text = (CAPTION + f'Заявитель: {applicant} (ИНН 990004321007).\n'
                + f'Должник: {debtor} (ИНН 9900142320, ОГРН 1099900000000).\n'
                'Рассмотрев заявление о банкротстве.\n' + OPERATIVE)
        fields = extract_appointment_fields([text])
        self.assertEqual(fields['applicant']['value'], 'Образцов Пётр Сергеевич')
        self.assertEqual(fields['debtor_name']['value'], debtor)
        for key, literal in (('applicant', applicant), ('debtor_name', debtor)):
            source = fields[key]
            self.assertEqual(text[source['source_start']:source['source_end']], literal)
        self.assertNotIn('debtor_inn', fields)

    def test_organization_parentheses_are_not_automatically_a_biography(self):
        for name in ('ООО «Учебная Компания» (Северный филиал)',
                     'ООО «Учебная Компания (ИНН)»', 'ООО «Незакрытое название (ИНН 9900142320)'):
            text = CAPTION + 'Должник: ' + name + '\nРассмотрев заявление о банкротстве.\n' + OPERATIVE
            with self.subTest(name=name):
                fields = extract_appointment_fields([text])
                self.assertEqual(fields['debtor_name']['value'], name)
                source = fields['debtor_name']
                self.assertEqual(text[source['source_start']:source['source_end']], name)

    def test_foreign_notary_identifier_does_not_become_a_debtor_identifier(self):
        text = (CAPTION + 'Должник: Примеров Марк Львович (дата рождения: 17.04.1970, '
                'нотариус: Макетов М. Л., ИНН 990004321007).\n'
                'Рассмотрев заявление о банкротстве.\n' + OPERATIVE)
        fields = extract_appointment_fields([text])
        self.assertEqual(fields['debtor_name']['value'], 'Примеров Марк Львович')
        self.assertEqual(fields['debtor_birth_date']['value'], '17.04.1970')
        self.assertNotIn('debtor_inn', fields)

    def test_explicit_debtor_identifier_before_another_party_stays_source_bound(self):
        for role in ('нотариус', 'представитель', 'супруг'):
            text = (CAPTION + 'Должник: Примеров Марк Львович (ИНН 990014232035, '
                    + role + ': Макетов М. Л., ИНН 990004321007).\n'
                    'Рассмотрев заявление о банкротстве.\n' + OPERATIVE)
            with self.subTest(role=role):
                fields = extract_appointment_fields([text])
                source = fields['debtor_inn']
                self.assertEqual(source['value'], '990014232035')
                self.assertEqual(text[source['source_start']:source['source_end']], '990014232035')

    def test_incomplete_or_conflicting_readings_do_not_make_a_complete_hearing(self):
        prefix = CAPTION + RECITAL + OPERATIVE + 'Назначить судебное заседание '
        date_only = prefix + 'на 21 июня 2099 г. в зале суда.'
        time_only = prefix + 'на 09:20 в зале суда.'
        fields = extract_appointment_fields([date_only, time_only])
        self.assertIn('hearing_date', fields)
        self.assertNotIn('hearing_time', fields)
        self.assertTrue(has_hearing_appointment([date_only, time_only]))
        complete = prefix + 'на 21.06.2099 в 09:20 в зале суда.'
        different = prefix + 'на 22.06.2099 в 09:20 в зале суда.'
        self.assertNotIn('hearing_date', extract_appointment_fields([complete, different]))

    def test_preface_does_not_override_conflicting_explicit_party_labels(self):
        labels = 'Заявитель: Образцов Марк Львович\nДолжник: Макетова Лидия Семёновна\n'
        fields = extract_appointment_fields([CAPTION + labels + RECITAL])
        self.assertNotIn('applicant', fields)
        self.assertNotIn('debtor_name', fields)

    def test_old_or_missing_schedule_and_no_operative_heading(self):
        prefix = CAPTION + RECITAL
        for text in (
            prefix + 'Назначить судебное заседание на 31.05.2099 в 12:30.',
            prefix + OPERATIVE + 'Назначить судебное заседание на 03.05.2099 в 12:30.',
            prefix + OPERATIVE + 'Назначить судебное заседание; подготовить к 21.05.2099.',
            prefix + OPERATIVE + 'Назначить судебное заседание на 31.02.2099 в 64:90.',
        ):
            with self.subTest(text=text):
                fields = extract_appointment_fields([text])
                self.assertNotIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)

    def test_following_sentence_does_not_supply_hearing_time(self):
        for deadline in ('. Сведения необходимо представить до 10 часов 30 минут.',
                         ', обязав заявителя представить сведения до 10 часов 30 минут.',
                         ' и установить срок представления сведений до 10 часов 30 минут.'):
            text = CAPTION + RECITAL + OPERATIVE + 'Назначить судебное заседание на 31.05.2099' + deadline
            with self.subTest(deadline=deadline):
                fields = extract_appointment_fields([text])
                self.assertIn('hearing_date', fields)
                self.assertNotIn('hearing_time', fields)

    def test_quoted_old_heading_does_not_supply_current_hearing(self):
        for quote in ('Ранее суд принял следующее определение:', 'Определением суда постановлено:'):
            text = (CAPTION + RECITAL + quote + OPERATIVE
                    + 'Назначить судебное заседание на 31.05.2099 в 12:30.\n'
                    'Суд отменяет приведенное определение. В назначении заседания отказать.')
            self.assertFalse(has_hearing_appointment([text]))
            self.assertNotIn('hearing_date', extract_appointment_fields([text]))

    def test_incoming_application_date_is_not_the_act_date(self):
        for incoming in ('Входящее заявление от 15.10.2099', '15.10.2099 — дата поступления заявления'):
            text = ('ОПРЕДЕЛЕНИЕ\nДело № А99-4321/2099\n' + incoming + '\n'
                    + RECITAL + OPERATIVE + 'Утвердить временным управляющим Макетову Лидию Семёновну.')
            fields = extract_appointment_fields([text])
            self.assertIn('practitioner', fields)
            self.assertNotIn('doc_date', fields)

    def test_capture_reader_bounds(self):
        self.assertEqual(extract_appointment_fields([]), {})
        self.assertEqual(extract_appointment_fields(['банкротство'] * 6), {})
        self.assertEqual(extract_appointment_fields([None]), {})

    def test_supplemental_hearing_fills_only_missing_values_with_exact_spans(self):
        primary = CAPTION + RECITAL + OPERATIVE + 'Назначить судебное заседание в 09:20.'
        supplemental = (CAPTION + RECITAL.replace('Елены', 'Анны') + '\f' + OPERATIVE
                        + 'Назначить судебное заседание на 21 июня 2099 г. в 09 часов 20 минут.\n'
                        'Утвердить финансовым управляющим Макетова Марка Львовича.')
        baseline = extract_appointment_fields([primary, primary], [CAPTION, CAPTION])
        fields = extract_appointment_fields([primary, primary], [CAPTION, CAPTION], hearing_readings=[supplemental])
        self.assertEqual(set(fields) - set(baseline), {'hearing_date'})
        self.assertEqual({key: fields[key] for key in baseline}, baseline)
        recovered = fields['hearing_date']
        self.assertEqual(recovered['value'], '21.06.2099')
        self.assertEqual(recovered['source_variant'], 4)
        self.assertEqual(recovered['source_page'], 2)
        self.assertEqual(supplemental[recovered['source_start']:recovered['source_end']], '21 июня 2099')
        date_only = primary.replace('в 09:20', 'на 21.06.2099')
        fields = extract_appointment_fields([date_only], hearing_readings=[supplemental])
        self.assertEqual(fields['hearing_date']['source_variant'], 0)
        time = fields['hearing_time']
        self.assertEqual(time['source_variant'], 1)
        self.assertEqual(supplemental[time['source_start']:time['source_end']], '09 часов 20 минут')

    def test_complete_primary_schedule_ignores_supplemental_conflicts(self):
        primary = CAPTION + RECITAL + OPERATIVE + 'Назначить судебное заседание на 21.06.2099 в 09:20.'
        conflict = primary.replace('21.06.2099', '22.06.2099').replace('09:20', '10:30')
        self.assertEqual(extract_appointment_fields([primary], hearing_readings=[conflict]),
                         extract_appointment_fields([primary]))

    def test_supplemental_hearing_cannot_use_another_act_in_the_same_case(self):
        primary = CAPTION + RECITAL + OPERATIVE + 'Назначить судебное заседание в 09:20.'
        full = primary.replace('в 09:20', 'на 21.06.2099 в 09:20')
        different_act = full.replace('5 мая 2099', '6 мая 2099')
        self.assertEqual(extract_appointment_fields([primary], hearing_readings=[different_act]),
                         extract_appointment_fields([primary]))
        self.assertIn('hearing_date', extract_appointment_fields([primary], hearing_readings=[full]))

    def test_supplemental_hearing_requires_a_matching_primary_case(self):
        primary = CAPTION + RECITAL + OPERATIVE + 'Назначить судебное заседание в 09:20.'
        full = primary.replace('в 09:20', 'на 21.06.2099 в 09:20')
        for variants, supplemental in (
            ([primary], full.replace('А99-4321', 'А99-1234')),
            ([primary], full.replace('Дело № А99-4321/2099\n', '')),
            ([primary.replace('Дело № А99-4321/2099\n', '')], full),
            ([primary, primary.replace('А99-4321', 'А99-1234')], full),
        ):
            with self.subTest(variants=variants, supplemental=supplemental):
                self.assertEqual(extract_appointment_fields(variants, hearing_readings=[supplemental]),
                                 extract_appointment_fields(variants))

    def test_supplemental_hearing_cannot_resolve_primary_conflicts_or_revisions(self):
        prefix = CAPTION + RECITAL + OPERATIVE
        full = prefix + 'Назначить судебное заседание на 21.06.2099 в 09:20.'
        for variants in (
            [full.replace('в 09:20', ''), full.replace('21.06.2099 в 09:20', '22.06.2099')],
            [prefix + 'Назначить судебное заседание на 21.06.2099 или 22.06.2099 в 09:20.'],
            [prefix + 'Назначить судебное заседание на 21.06.2099 в 09:20 или 10:30.'],
            [full.replace('в 09:20', '') + '\n2. Назначить судебное заседание на 22.06.2099.'],
            [full.replace('в 09:20', '') + '\nИзменить время судебного заседания на 10:30.'],
            [prefix + 'Назначить судебное заседание в 10:30.'],
            [prefix + 'Утвердить финансовым управляющим Макетова Марка Львовича.'],
        ):
            with self.subTest(variants=variants):
                self.assertEqual(extract_appointment_fields(variants, hearing_readings=[full]),
                                 extract_appointment_fields(variants))

    def test_supplemental_hearing_requires_one_complete_current_pair(self):
        primary = CAPTION + RECITAL + OPERATIVE + 'Назначить судебное заседание в 09:20.'
        full = primary.replace('в 09:20', 'на 21.06.2099 в 09:20')
        for supplemental in (
            [full.replace('в 09:20', '')], [primary], [full.replace('21.06.2099', '03.05.2099')],
            [full.replace('5 мая 2099 г.\n', '').replace('21.06.2099', '03.05.2099')],
            [full.replace('Назначить судебное заседание', 'Отказать в просьбе назначить судебное заседание')],
            [full + '\nИзменить время судебного заседания на 10:30.'],
            [full, full], [], [None], ['x' * 200_001],
        ):
            with self.subTest(readings=len(supplemental)):
                self.assertEqual(extract_appointment_fields([primary], hearing_readings=supplemental),
                                 extract_appointment_fields([primary]))


if __name__ == '__main__':
    unittest.main()
