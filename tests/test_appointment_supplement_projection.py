"""Optional appointment schedule evidence, using synthetic readings only."""
import unittest
from copy import deepcopy
from unittest.mock import patch

from sro_robot.core.appointment_extract import extract_appointment_fields
from sro_robot.research.review_projection import appointment_projection
from sro_robot.research.review_schema import (
    CAPTION_RESCAN_PROTOCOL, FILING_CAPTION_PROTOCOL, HEARING_RESCAN_PROTOCOL, MARGIN_RESCAN_PROTOCOL, PAGE_RESCAN_PROTOCOL,
    PARTY_RESCAN_PROTOCOL, SPREAD_RESCAN_PROTOCOL,
)


PREFIX = ('ОПРЕДЕЛЕНИЕ\nДело № А99-4321/2099\n5 мая 2099 г.\n'
          'Должник: Примерова Елена Максовна.\n'
          'Рассмотрев заявление о признании гражданина банкротом.\n')
PARTIAL = PREFIX + 'ОПРЕДЕЛИЛ:\nНазначить судебное заседание в 09:20.'
FULL = PREFIX + '\f\nОПРЕДЕЛИЛ:\nНазначить судебное заседание на 21.06.2099 в 09:20.'
SOURCE_SHA = 'a' * 64
CAPTION = ('Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
           'Дело № А99-4321/2099\n5 мая 2099 г.\n'
           'Судья: Макетова М. Л.\n'
           'Должник: Примерова Елена Максовна (ИНН 990014232035, '
           'СНИЛС 112-233-445 95, дата рождения: 17.04.1970).\n'
           'Рассмотрев заявление Примеровой Елены Максовны '
           'о признании себя несостоятельной (банкротом).\n')


def capture(reading=FULL, **changes):
    return {'variants': [PARTIAL], 'input_sha256': SOURCE_SHA,
            'capture': {'protocol': HEARING_RESCAN_PROTOCOL},
            'appointment_hearing_readings': [reading], 'appointment_hearing_source_sha256': SOURCE_SHA,
            'readings': [{'config': '--psm 4', 'text': reading}], **changes}


def caption_capture(captions=(CAPTION, CAPTION), **changes):
    return {'variants': [PARTIAL], 'input_sha256': SOURCE_SHA,
            'capture': {'protocol': CAPTION_RESCAN_PROTOCOL},
            'appointment_caption_readings': [text.strip() for text in captions], 'appointment_caption_source_sha256': SOURCE_SHA,
            'readings': [{'config': config, 'text': text, 'purpose': 'appointment-caption',
                          'crop': 'top-three-fifths', 'transform': 'grayscale-autocontrast'}
                         for config, text in zip(('--psm 6', '--psm 11'), captions)], **changes}


class AutomatedAppointmentCaptionProjectionTests(unittest.TestCase):
    def setUp(self):
        self.baseline = appointment_projection({'variants': [PARTIAL]})

    def test_debtor_display_declines_given_name_without_changing_role_or_source(self):
        raw = 'Зоривник Алины Петровны'
        text = ('Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\nДело № А99-4321/2099\n5 мая 2099 года\n'
                f'Рассмотрев заявление гражданки {raw} о признании себя несостоятельной (банкротом).\n'
                'ОПРЕДЕЛИЛ:\nНазначить судебное заседание на 21.06.2099 в 09:20.')
        literal = extract_appointment_fields([text])['debtor_name']
        self.assertEqual(literal['value'], raw)
        review = appointment_projection({'variants': [text]})
        self.assertTrue(review['approval_allowed'])
        self.assertEqual(review['fields']['debtor_name'], {**literal, 'value': 'Зоривник Алина Петровна'})
        self.assertEqual(text[literal['source_start']:literal['source_end']], raw)
        self.assertNotIn('applicant', review['fields'])
        for conflicting in ('Тестовчик Алины Петровны', 'Зоривник Алина Петровна'):
            variants = [text, text.replace(raw, conflicting)]
            self.assertNotIn('debtor_name', appointment_projection({'variants': variants})['fields'])
        for name, expected in (
            ('Кочерги Алины Петровны', 'Кочерга Алина Петровна'),
            ('Зоривником Алины Петровны', 'Зоривником Алина Петровна'),
            ('Зоривник-Пробник Алины Петровны', 'Зоривник-Пробник Алина Петровна'),
            ('Зоривник Алины Петровича', 'Зоривник Алины Петровича'),
            ('Зоривник Алину Петровны', 'Зоривник Алину Петровны'),
            ('Зоривник (ранее — Макетова) Алины Петровны', 'Зоривник Алина Петровна'),
            ('Пробниковой (ранее - Макетова) Лорзат Петровны', 'Пробникова Лорзат Петровна'),
            ('Зоривник (Макетова) Алины Петровны', 'Зоривник Алина Петровна'),
            ('Зоривник (ранее: Макетова) Алину Петровны', 'Зоривник Алину Петровны'),
        ):
            with self.subTest(name=name):
                modified = text.replace(raw, name)
                fields = appointment_projection({'variants': [modified]})['fields']
                field = fields['debtor_name']
                self.assertEqual(field['value'], expected)
                self.assertEqual(modified[field['source_start']:field['source_end']], name)
        former = text.replace(raw, 'Зоривник (ранее — Макетова) Алины Петровны')
        other_former = former.replace('Макетова)', 'Примерова)')
        self.assertNotIn('debtor_name', appointment_projection({'variants': [former, other_former]})['fields'])
        for annotation in ('Должник', 'ИНН', 'представитель кредитора'):
            with self.subTest(annotation=annotation):
                literal = f'Зоривник ({annotation}) Алины Петровны'
                labeled = (PREFIX.replace('Примерова Елена Максовна', literal)
                           + 'ОПРЕДЕЛИЛ:\nНазначить судебное заседание на 21.06.2099.')
                result = appointment_projection({'variants': [labeled]})
                self.assertEqual(result['fields']['debtor_name']['value'], literal)

    def test_initial_filing_grounds_show_a_debtor_candidate_without_an_order(self):
        first = ('Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\nДело № А99-4321/2099\n5 мая 2099 года\n'
                 'Рассмотрев заявление Примеровой Елены Максовны о признании её несостоятельной (банкротом),\n'
                 'УСТАНОВИЛ:\nЗаявитель, Примерова Елена Максовна, 18.04.2099 обратилась в Арбитражный суд '
                 'Учебной области с заявлением от 15.04.2099 о признании её несостоятельной (банкротом).\n'
                 'В обоснование заявленных требований должник сослался на пункт 1 статьи 213.4 '
                 'Федерального закона о несостоятельности (банкротстве).')
        second = first.replace('пункт 1 статьи', 'пункты 1, 2 статьи')

        def pair(a, b):
            return {'variants': [a, b], 'input_sha256': SOURCE_SHA,
                    'capture': {'protocol': CAPTION_RESCAN_PROTOCOL},
                    'readings': [{'config': config, 'text': text + '\n'}
                                 for config, text in zip(('--psm 3', '--psm 6'), (a, b))]}

        review = appointment_projection(pair(first, second))
        debtor = review['fields']['debtor_name']
        self.assertEqual(first[debtor['source_start']:debtor['source_end']], 'Примерова Елена Максовна')
        self.assertEqual(debtor['source'], 'appointment:repeated-filer')
        self.assertNotIn('applicant', review['fields'])
        self.assertNotIn('hearing_date', review['fields'])
        self.assertFalse(review['approval_allowed'])
        self.assertFalse(review.get('manual_debtor_confirmation_allowed'))
        for changed in (second.replace('213.4', '213.5'),
                        second.replace('должник сослался', 'кредитор сослался'),
                        second.replace('18.04.2099', '19.04.2099'),
                        second.replace('15.04.2099', '31.04.2099'),
                        second.replace('15.04.2099', '19.04.2099'),
                        second.replace('о несостоятельности (банкротстве).', 'о другой тематике.'),
                        second.replace('Заявитель, Примерова Елена Максовна', 'Заявитель, Макетова Лидия Семёновна'),
                        second.replace('В обоснование', 'В интересах кредитора.\nВ обоснование'),
                        second.replace('В обоснование', 'Рассмотрев заявление Макетовой Лидии Семёновны.\nВ обоснование'),
                        second.replace('В обоснование', '\f\nВ обоснование'),
                        second + '\nДело № А99-4567/99',
                        second + '\nМатериалы по делу а99-4567/2099.'):
            with self.subTest(changed=changed):
                self.assertNotIn('debtor_name', appointment_projection(pair(first, changed))['fields'])
        quoted = first.replace('ОПРЕДЕЛЕНИЕ', '«Цитата:\nОПРЕДЕЛЕНИЕ')
        self.assertNotIn('debtor_name', appointment_projection(pair(first, quoted + '\n»'))['fields'])
        self.assertNotIn('debtor_name', appointment_projection(pair(quoted, quoted + '\n»'))['fields'])
        conflicting_aliases = pair(
            first.replace('Примерова Елена', 'Примерова (ранее — Макетова) Елена'),
            second.replace('Примерова Елена', 'Примерова (ранее — Учебная) Елена'),
        )
        self.assertNotIn('debtor_name', appointment_projection(conflicting_aliases)['fields'])

    def test_repeated_person_is_a_debtor_suggestion_only_with_scoped_photo_agreement(self):
        name = 'Примеровой Елены Максовны'
        photo = ('Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
                 'о принятии заявления о признании должника банкротом\n'
                 'Дело № А99-4321/2099\n5 мая 2099 года\n'
                 f'Рассмотрев заявление {name} (дата рождения: 17.04.1970, ИНН 990014232035) '
                 'о признании её несостоятельной (банкротом),\nУСТАНОВИЛ:\n'
                 f'В Арбитражный суд Учебной области поступило заявление {name} '
                 'о признании её несостоятельной (банкротом).\nОПРЕДЕЛИЛ:\n'
                 f'Принять заявление {name} о признании её несостоятельной (банкротом) к производству.\n'
                 'Назначить судебное заседание на 21 июня 2099 года в 09:20.')
        self.assertNotIn('debtor_name', extract_appointment_fields([photo]))
        proof = {
            'protocol': PAGE_RESCAN_PROTOCOL, 'source_sha256': SOURCE_SHA, 'engine': 'macOS Vision',
            'platform': 'test', 'photo_width': 1000, 'completed_reads': 2,
            'crops': [{'x': [0, 1000], 'text': photo}, {'x': [10, 990], 'text': photo}],
        }
        captured = {'variants': [photo], 'input_sha256': SOURCE_SHA, 'appointment_party_rescan': proof}
        review = appointment_projection(captured)
        fields = review['fields']
        self.assertFalse(review['approval_allowed'])
        self.assertTrue(review['manual_debtor_confirmation_allowed'])
        self.assertEqual(fields['debtor_name']['source'], 'appointment:repeated-filer')
        self.assertEqual(photo[fields['debtor_name']['source_start']:fields['debtor_name']['source_end']], name)
        self.assertNotIn('applicant', fields)
        for alternate in (photo.replace('Принять заявление ' + name, 'Принять заявление Макетовой Лидии Семёновны'),
                          photo.replace('Принять заявление', 'Не принять заявление'),
                          photo.replace('поступило заявление', 'поступило заявление кредитора'),
                          photo.replace('Учебной области поступило', 'Учебной области от представителя должника поступило'),
                          photo.replace('к производству.', 'к производству отказать.'),
                          photo.replace('ОПРЕДЕЛИЛ:', 'ОПРЕДЕЛИЛ:\n\f'),
                          photo + '\nОтложить судебное заседание.',
                          photo.replace('А99-4321/2099', 'А99-7777/2099'),
                          photo.replace('ОПРЕДЕЛИЛ:', 'Цитата из прежнего акта:\n«ОПРЕДЕЛИЛ:') + '»'):
            changed = deepcopy(captured)
            changed['appointment_party_rescan']['crops'][1]['text'] = alternate
            self.assertNotIn('debtor_name', appointment_projection(changed)['fields'])

    def test_biographical_filer_is_offered_only_in_review_with_two_same_act_reads(self):
        primary = FULL.replace('Должник: Примерова Елена Максовна.\n', '')
        caption = (
            'ОПРЕДЕЛЕНИЕ\nДело № А99-4321/2099\n5 мая 2099 года\n'
            'Ознакомившись с заявлением Примеровой Елены Максовны '
            '(дата рождения: 01.01.1980, место рождения: г. Учебный, ИНН: 990014232035) '
            'о признании гражданина несостоятельным (банкротом), установил следующее.'
        )
        captured = {'variants': [primary], 'input_sha256': SOURCE_SHA, 'appointment_party_rescan': {
            'protocol': PAGE_RESCAN_PROTOCOL, 'source_sha256': SOURCE_SHA, 'engine': 'macOS Vision',
            'platform': 'test', 'photo_width': 1000, 'completed_reads': 2,
            'crops': [{'x': [0, 1000], 'text': primary}, {'x': [10, 990], 'text': primary}],
            'filing_caption': {'protocol': FILING_CAPTION_PROTOCOL, 'completed_reads': 2, 'height': 2000,
                               'bottom': 1200, 'readings': [caption, caption]},
        }}
        result = appointment_projection(captured)
        self.assertTrue(result['approval_allowed'])
        debtor = result['fields']['debtor_name']
        self.assertEqual(debtor['source'], 'appointment:caption-inferred')
        self.assertEqual(debtor['value'], 'Примерова Елена Максовна')
        self.assertEqual(caption[debtor['source_start']:debtor['source_end']], 'Примеровой Елены Максовны')
        self.assertNotIn('applicant', result['fields'])
        self.assertFalse(result['subject_is_debtor'])
        self.assertNotIn('debtor_name', extract_appointment_fields([caption]))
        for other in (
            caption.replace('4321', '8765'),
            caption.replace('Примеровой Елены Максовны', 'Макетовой Лидии Семёновны'),
            caption.replace('с заявлением', 'с заявлением кредитора'),
            caption + '\nЗаявление конкурсного кредитора принято к производству.',
            caption.replace('о признании гражданина', 'о признании гражданина Макетова Петра Олеговича'),
            caption.replace('Ознакомившись', '«Ознакомившись') + '»',
            caption.replace('01.01.1980', '32.01.1980'),
            caption.replace('о признании гражданина', '\fо признании гражданина'),
        ):
            with self.subTest(other=other):
                altered = deepcopy(captured)
                altered['appointment_party_rescan']['filing_caption']['readings'][1] = other
                self.assertNotIn('debtor_name', appointment_projection(altered)['fields'])
        official = deepcopy(captured)
        official['variants'][0] = primary.replace('Рассмотрев', 'Должник: Макетов Пётр Олегович.\nРассмотрев')
        self.assertEqual(appointment_projection(official)['fields']['debtor_name']['value'], 'Макетов Пётр Олегович')
        for conflict in ('Дело № А99-8765/2099', 'Кредитор Макетов Пётр Олегович обратился в суд.',
                         'Подано заявление Макетова Петра Олеговича.',
                         'Производство в отношении Макетова Петра Олеговича.'):
            altered = deepcopy(captured)
            altered['appointment_party_rescan']['crops'][1]['text'] += '\n' + conflict
            self.assertNotIn('debtor_name', appointment_projection(altered)['fields'])
        unbound = deepcopy(captured)
        unbound['appointment_party_rescan'].update(completed_reads=0, crops=[])
        self.assertNotIn('debtor_name', appointment_projection(unbound)['fields'])

    def test_complete_agreeing_court_recovers_from_a_clipped_primary(self):
        clipped = 'Арбитражный суд Учебного к.\n' + PARTIAL
        full = clipped.replace('Учебного к.', 'Учебного края')
        captured = {'variants': [clipped], 'input_sha256': SOURCE_SHA, 'appointment_party_rescan': {
            'protocol': PAGE_RESCAN_PROTOCOL, 'source_sha256': SOURCE_SHA,
            'engine': 'macOS Vision', 'platform': 'test', 'completed_reads': 2, 'photo_width': 1000,
            'crops': [{'x': [0, 1000], 'text': full}, {'x': [10, 990], 'text': full}],
        }}
        self.assertEqual(appointment_projection(captured)['fields']['court']['value'], 'Арбитражный суд Учебного края')
        different = deepcopy(captured)
        different['appointment_party_rescan']['crops'][1]['text'] = full.replace('Учебного', 'Другого')
        self.assertNotIn('court', appointment_projection(different)['fields'])

    def test_spread_links_the_case_and_keeps_physical_evidence_separate(self):
        right = ('А99-4321/2099\nПо делу о банкротстве.\nОПРЕДЕЛИЛ:\n'
                 'Назначить судебное заседание на 21.06.2099.')
        proof = {'protocol': SPREAD_RESCAN_PROTOCOL, 'engine': 'macOS Vision', 'platform': 'test',
                 'source_sha256': SOURCE_SHA, 'completed_reads': 5, 'size': [2000, 1200],
                 'pages': [{'x': [0, 1070], 'readings': [PREFIX, PREFIX]},
                           {'x': [1070, 2000], 'readings': [right, right]}]}
        capture = {'input_sha256': SOURCE_SHA, 'variants': [FULL], 'appointment_spread': proof}
        result = appointment_projection(capture)
        self.assertTrue(result['approval_allowed'])
        self.assertEqual(result['fields']['debtor_name']['source_page'], 1)
        hearing = result['fields']['hearing_date']
        self.assertEqual(hearing['source_page'], 2)
        self.assertEqual(hearing['source'], 'appointment:spread')
        joined = PREFIX + '\n\f\n' + right
        self.assertEqual(joined[hearing['source_start']:hearing['source_end']], '21.06.2099')
        for bad_right in (right.replace('4321', '1111'),
                          right.replace('А99-4321/2099\n', ''),
                          right.replace('А99-4321/2099', 'Суд ранее рассматривал дело № А99-4321/2099.'),
                          '7 мая 2099 года\n' + right,
                          'ОПРЕДЕЛЕНИЕ\n7 мая 2099 года\n' + right,
                          right + '\nОтложить судебное заседание.'):
            with self.subTest(bad_right=bad_right):
                altered = deepcopy(capture)
                altered['appointment_spread']['pages'][1]['readings'][1] = bad_right
                result = appointment_projection(altered)
                self.assertFalse(result['approval_allowed'])
                self.assertNotIn('hearing_date', result['fields'])
                self.assertEqual(result['fields']['debtor_name']['source_page'], 1)
        for bad_proof in ({**proof, 'source_sha256': 'b' * 64}, {**proof, 'completed_reads': 1}):
            result = appointment_projection({**capture, 'appointment_spread': bad_proof})
            self.assertFalse(result['approval_allowed'])
            self.assertFalse(result['fields'])

    def test_rectified_docket_serial_can_resolve_one_ambiguous_ocr_digit(self):
        left = ('Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n5 мая 2099 года\n'
                'Рассмотрев заявление Примеровой Елены Максовны о признании себя несостоятельной (банкротом),\n'
                'УСТАНОВИЛ:\nПримерова Елена Максовна (должник) обратилась в Арбитражный суд Учебной области '
                'с заявлением о признании себя несостоятельной (банкротом).')
        right = 'А99-4321/2099\nОПРЕДЕЛИЛ:\nНазначить судебное заседание на 21.06.2099 в 09:20.'
        repaired_header = left.replace('5 мая', 'Дело № А99-4321/2099\n5 мая')
        proof = {'protocol': SPREAD_RESCAN_PROTOCOL, 'engine': 'macOS Vision', 'platform': 'test',
                 'source_sha256': SOURCE_SHA, 'completed_reads': 5, 'size': [2200, 1200],
                 'pages': [{'x': [0, 1100], 'readings': [left, left]},
                           {'x': [1100, 2200], 'readings': [right, right.replace('4321', '4371')]}],
                 'docket_rescan': {'protocol': 'appointment-spread-docket-v1', 'completed_reads': 5,
                                   'vision_reads': 3, 'tesseract_reads': 2,
                                   'right_quad': [[.6, .1], [.6, .12], [.85, .12], [.85, .1]],
                                   'quad_frame': 'right-page-top-origin', 'right_language': 'eng', 'right_psm': [8, 13],
                                   'right_vision_case': 'А99-4321/2099', 'right_whitelist': 'A0123456789-/',
                                   'quad_order': ['top-left', 'bottom-left', 'bottom-right', 'top-right'],
                                   'left_transforms': ['resize-1.25-contrast-1.10', 'resize-1.5-grayscale-autocontrast'],
                                   'right_transform': 'quad-4x-grayscale-autocontrast-padding-16', 'right_padding_fill': 220,
                                   'left_readings': [repaired_header, repaired_header + '\n\n'],
                                   'right_readings': ['A98-4321/2099', 'A98-4321/2099']}}
        capture = {'input_sha256': SOURCE_SHA, 'variants': [left], 'appointment_spread': proof}
        review = appointment_projection(capture)
        self.assertTrue(review['approval_allowed'])
        case = review['fields']['case_number']
        self.assertEqual(case['source'], 'appointment:spread-docket')
        self.assertEqual(case['source_variant'], 2)
        self.assertEqual(repaired_header[case['source_start']:case['source_end']], 'А99-4321/2099')
        self.assertEqual(review['fields']['hearing_date']['source_page'], 2)
        for change in ('other_serial', 'foreign_district', 'other_act', 'revision', 'wrong_abbreviation',
                       'degenerate_quad', 'relative_date', 'other_debtor', 'multiple_prior_hearings'):
            rejected = deepcopy(capture)
            parts = rejected['appointment_spread']['pages']
            if change == 'other_serial':
                rejected['appointment_spread']['docket_rescan']['right_readings'][1] = 'A98-4371/2099'
            elif change == 'foreign_district':
                parts[1]['readings'][1] = parts[1]['readings'][1].replace('А99', 'А98')
            elif change == 'other_act':
                parts[1]['readings'][1] = 'РЕШЕНИЕ\n' + parts[1]['readings'][1]
            elif change == 'wrong_abbreviation':
                parts[0]['readings'] = [left.replace('5 мая', 'Дело № А99-4455/99\n5 мая')] * 2
            elif change == 'degenerate_quad':
                rejected['appointment_spread']['docket_rescan']['right_quad'] = [[.1, .1]] * 4
            elif change == 'relative_date':
                parts[1]['readings'] = [text.replace('на 21.06', 'не ранее 21.06') for text in parts[1]['readings']]
            elif change == 'other_debtor':
                parts[1]['readings'][0] += '\nДолжник: Макетов Пётр Олегович.'
            elif change == 'multiple_prior_hearings':
                rejected['variants'][0] += ('\nОПРЕДЕЛИЛ:\nНазначить судебное заседание на 21.06.2099.\n'
                                            'Назначить судебное заседание на 23.06.2099.')
            else:
                rejected['variants'][0] += '\nОПРЕДЕЛИЛ:\nОтложить судебное заседание.'
            self.assertFalse(appointment_projection(rejected)['approval_allowed'])

    def test_wide_photo_reads_the_complete_left_order_and_the_named_debtor(self):
        name = 'Примеровой Елены Максовны'
        left = ('Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
                'Дело № А99-4321/2099\n5 мая 2099 года\nУСТАНОВИЛ:\n'
                f'В Арбитражный суд Учебной области поступило заявление {name} (ИНН: 990014232035) '
                'о признании её несостоятельной (банкротом).\nЗаявитель просит:\n'
                '1. Признать Примерову Елену Максовну (ИНН: 990014232035) несостоятельной (банкротом).\n'
                'ОПРЕДЕЛИЛ:\nНазначить судебное заседание на 21.06.2099 в 09:20.')
        right = ('Разъяснить участникам дела право представлять доказательства и знакомиться с материалами.\n'
                 'Лицам, участвующим в деле, надлежит заблаговременно уведомлять суд об изменении адреса.\n'
                 'Представление документов осуществляется через электронную систему либо в канцелярию суда.\n'
                 'Заявления, ходатайства и письменные пояснения подаются в порядке, установленном законом.')
        capture = {'input_sha256': SOURCE_SHA, 'variants': [left], 'appointment_spread': {
            'protocol': SPREAD_RESCAN_PROTOCOL, 'engine': 'macOS Vision', 'platform': 'test',
            'source_sha256': SOURCE_SHA, 'completed_reads': 5, 'size': [2560, 1120],
            'pages': [{'x': [0, 1380], 'readings': [left, left]},
                      {'x': [1380, 2560], 'readings': [right, right]}],
            'wide_filing_rescan': {'protocol': 'appointment-wide-filing-v1', 'completed_reads': 2,
                                   'transforms': ['resize-1.5-contrast-1.12', 'resize-1.5-grayscale-autocontrast'],
                                   'left_inset': 400, 'principal_inset': 510, 'readings': [left, left + '\n\n']},
        }}
        review = appointment_projection(capture)
        self.assertTrue(review['approval_allowed'])
        self.assertNotIn('applicant', review['fields'])
        debtor = review['fields']['debtor_name']
        self.assertEqual(debtor['source_variant'], 2)
        self.assertEqual(left[debtor['source_start']:debtor['source_end']], 'Примерову Елену Максовну')
        self.assertEqual(review['fields']['hearing_date']['source_page'], 1)
        for change in ('foreign_inn', 'conflicting_inns', 'indirect_date', 'different_act', 'different_applicant',
                       'wrong_profile', 'wrong_inset', 'other_date', 'company_petition', 'company_acceptance',
                       'right_rejection', 'right_noise', 'dotted_date', 'lowercase_case', 'quoted_title'):
            rejected = deepcopy(capture)
            spread = rejected['appointment_spread']
            proof = spread['wide_filing_rescan']
            if change == 'foreign_inn':
                proof['readings'][1] = proof['readings'][1].replace(
                    'Признать Примерову Елену Максовну (ИНН: 990014232035)',
                    'Признать Примерову Елену Максовну (ИНН: 990014232037)')
            elif change == 'conflicting_inns':
                proof['readings'][1] = proof['readings'][1].replace('990014232035', '123456789047')
            elif change == 'indirect_date':
                proof['readings'] = [text.replace('на 21.06', 'не ранее 21.06') for text in proof['readings']]
            elif change == 'different_act':
                spread['pages'][1]['readings'][0] = 'Дело № А99-5555/2099\n' + right
            elif change == 'different_applicant':
                rejected['variants'][0] = left.replace(name, 'Макетовой Лидии Семёновны')
            elif change == 'wrong_profile':
                proof['transforms'][0] = 'unknown'
            elif change == 'wrong_inset':
                proof['left_inset'] = 275
            elif change == 'other_date':
                spread['pages'][1]['readings'][0] = 'г. Учебный 6 мая 2099 года\n' + right
            elif change == 'company_petition':
                spread['pages'][1]['readings'][0] = 'Рассмотрев заявление о банкротстве ООО «Пример».\n' + right
            elif change == 'company_acceptance':
                proof['readings'] = [text.replace(
                    'ОПРЕДЕЛИЛ:\n', 'ОПРЕДЕЛИЛ:\nПринять заявление о банкротстве ООО «Пример».\n',
                ) for text in proof['readings']]
            elif change == 'right_rejection':
                spread['pages'][1]['readings'][0] += '\nЗаявление о признании банкротом возвратить должнику.'
            elif change == 'right_noise':
                spread['pages'][1]['readings'][0] = 'Кириллица ' * 40
            elif change == 'dotted_date':
                spread['pages'][1]['readings'][0] = 'Дата судебного акта: 6 мая. 2099 года\n' + right
            elif change == 'lowercase_case':
                spread['pages'][1]['readings'][0] = 'По делу а99-5555/2099.\n' + right
            elif change == 'quoted_title':
                proof['readings'] = [text.replace('ОПРЕДЕЛЕНИЕ', '«ОПРЕДЕЛЕНИЕ»') for text in proof['readings']]
            with self.subTest(change=change):
                self.assertFalse(appointment_projection(rejected)['approval_allowed'])

    def test_spread_recovers_hearing_on_unnumbered_operative_continuation(self):
        filer = 'Примеровой (Макетовой) Елены Максовны'
        left = ('Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\nДело № А99-4321/2099\n5 мая 2099 года\n'
                'Суд установил:\nВ Арбитражный суд Учебной области поступило заявление '
                f'{filer} о признании её несостоятельной (банкротом).\n'
                'Заявление должника соответствует требованиям ст. 213.4 Федерального закона '
                'от 26.10.2002 № 127-ФЗ.\nОПРЕДЕЛИЛ:')
        right = (f'Принять заявление {filer} о признании её несостоятельной (банкротом) к производству.\n'
                 'Назначить рассмотрение обоснованности заявления на 21 июня 2099 года с 09 часов 20 минут.')
        native_left = left.replace('Заявление должника', 'Это заявление')
        capture = {'variants': [native_left], 'input_sha256': SOURCE_SHA, 'appointment_spread': {
            'protocol': SPREAD_RESCAN_PROTOCOL, 'engine': 'macOS Vision', 'platform': 'test',
            'source_sha256': SOURCE_SHA, 'completed_reads': 5, 'size': [2520, 1200],
            'pages': [{'x': [0, 1320], 'readings': [native_left] * 2},
                      {'x': [1320, 2520], 'readings': ['Должнику представить документы.'] * 2}],
            'wide_rescan': {'left_inset': 440, 'readings': [
                [left, left.replace('26.10.2002', '26.10_2002')],
                [right, right.replace('июня 2099', 'июня\n• 2099')],
            ]},
        }}
        # Production parses the named filing from the same page. The two-page
        # schedule remains specific to the review projection.
        self.assertIn('debtor_name', extract_appointment_fields([left]))
        projected = appointment_projection(capture)
        self.assertTrue(projected['approval_allowed'])
        fields = projected['fields']
        self.assertNotIn('applicant', fields)
        self.assertEqual(fields['debtor_name']['source_page'], 1)
        self.assertEqual(fields['debtor_name']['source_variant'], 2)
        self.assertEqual(left[fields['debtor_name']['source_start']:fields['debtor_name']['source_end']], filer)
        date = fields['hearing_date']
        self.assertEqual(date['source'], 'appointment:spread-continuation')
        self.assertEqual(date['source_page'], 2)
        evidence = left + '\n\f\n' + right
        self.assertEqual(evidence[date['source_start']:date['source_end']], '21 июня 2099')
        for page, old, new in (
            (0, '213.4', '213.4, 213.5'), (0, 'ОПРЕДЕЛИЛ:', 'ОПРЕДЕЛИЛ:\nПродолжение.'),
            (0, 'ст. 213.4', 'не ст. 213.4'), (0, 'поступило заявление', 'не доказано, что поступило заявление'),
            (0, 'Дело №', 'Для справки дело №'),
            (0, 'Заявление должника', 'Заявление кредитора'), (1, '(Макетовой)', '(Образцовой)'),
            (1, 'к производству', 'направить кредитору'), (1, 'на 21 июня', 'от 21 июня'),
            (1, 'на 21 июня', 'Макетова Петра Олеговича на 21 июня'),
            (1, 'на 21 июня', 'не ранее 21 июня'), (1, '21 июня', '22 июня'),
            (1, 'о признании её', 'о непризнании её'),
            (1, 'Назначить', 'Заявитель: Макетов Пётр Олегович.\nНазначить'),
            (1, 'производству.\n', 'производству. Возвратить заявление должнику.\n'),
            (1, '20 минут.', '20 минут\nОтменить судебное заседание.'),
            (1, 'Принять', 'Дело № А99-8765/2099\nПринять'),
            (1, 'Принять', 'ОПРЕДЕЛЕНИЕ\nПринять'),
        ):
            with self.subTest(old=old, new=new):
                altered = deepcopy(capture)
                readings = altered['appointment_spread']['wide_rescan']['readings'][page]
                readings[1] = readings[1].replace(old, new)
                result = appointment_projection(altered)
                self.assertFalse(result['approval_allowed'])
                self.assertNotIn('hearing_date', result['fields'])
        revised = deepcopy(capture)
        revised['appointment_spread']['pages'][1]['readings'][0] += '\nОтложить судебное заседание.'
        self.assertNotIn('hearing_date', appointment_projection(revised)['fields'])
        different_native = deepcopy(capture)
        different_native['appointment_spread']['pages'][1]['readings'][0] = right.replace('21 июня', '22 июня')
        self.assertNotIn('hearing_date', appointment_projection(different_native)['fields'])
        different_native['appointment_spread']['pages'][1]['readings'][0] = right
        different_native['variants'][0] = native_left.replace('(Макетовой)', '(Образцовой)')
        self.assertNotIn('hearing_date', appointment_projection(different_native)['fields'])
        different_native['variants'][0] = left.replace('должника', 'кредитора').replace('213.4', '213.5')
        self.assertNotIn('hearing_date', appointment_projection(different_native)['fields'])
        self.assertNotIn('debtor_name', extract_appointment_fields([left, different_native['variants'][0]]))
        different_native['variants'][0] = native_left.replace('5 мая', '6 июля')
        self.assertNotIn('hearing_date', appointment_projection(different_native)['fields'])


    def test_oriented_page_read_preserves_two_read_and_conflict_guards(self):
        partial = PREFIX.replace('Должник: Примерова Елена Максовна.\n', '')
        full = FULL.replace('\f\n', '')
        capture = {'variants': [partial], 'input_sha256': SOURCE_SHA, 'appointment_party_rescan': {
            'protocol': PAGE_RESCAN_PROTOCOL, 'source_sha256': SOURCE_SHA, 'engine': 'macOS Vision',
            'platform': 'test', 'completed_reads': 2, 'photo_width': 1000,
            'crops': [{'x': [0, 1000], 'text': partial}, {'x': [10, 990], 'text': partial}],
            'margin_rescan': {'protocol': MARGIN_RESCAN_PROTOCOL, 'additional_reads': 1,
                              'color': full, 'grayscale': full},
        }}
        projection = appointment_projection(capture)
        self.assertTrue(projection['approval_allowed'])
        name = projection['fields']['debtor_name']
        self.assertEqual(name['source_variant'], 3)
        self.assertEqual(full[name['source_start']:name['source_end']], 'Примерова Елена Максовна')
        self.assertEqual(projection['fields']['doc_date']['source_variant'], 0)
        conflict = deepcopy(capture)
        conflict['appointment_party_rescan']['crops'][1]['text'] = partial + '\nДолжник: Макетов Пётр Олегович.'
        self.assertNotIn('debtor_name', appointment_projection(conflict)['fields'])
        conflict = deepcopy(capture)
        conflict['appointment_party_rescan']['crops'][1]['text'] = partial + '\nОПРЕДЕЛИЛ:\nОтложить судебное заседание.'
        self.assertNotIn('hearing_date', appointment_projection(conflict)['fields'])
        conflict['variants'] = [partial + '\nОПРЕДЕЛИЛ:\nНазначить судебное заседание на 21.06.2099.']
        self.assertFalse(appointment_projection(conflict)['approval_allowed'])
        conflict = deepcopy(capture)
        conflict['appointment_party_rescan']['crops'][1]['text'] = partial.replace('5 мая', '6 мая')
        self.assertFalse(appointment_projection(conflict)['approval_allowed'])
        conflict = deepcopy(capture)
        conflict['appointment_party_rescan']['crops'][1]['text'] = (
            partial + '\nОПРЕДЕЛИЛ:\nУтвердить финансовым управляющим Примерову Елену Максовну.')
        self.assertNotIn('debtor_name', appointment_projection(conflict)['fields'])
        mismatch = deepcopy(capture)
        pair = mismatch['appointment_party_rescan']['margin_rescan']
        pair['grayscale'] = full.replace('4321', '1234')
        self.assertNotIn('debtor_name', appointment_projection(mismatch)['fields'])

    def test_whole_page_recovers_case_date_and_debtor_with_same_act_evidence(self):
        case = FULL.replace('№ А99', 'NºA99').replace('\f\n', '')
        base = {'variants': ['ОПРЕДЕЛЕНИЕ\n5 мая 2099 г.\nРассмотрев дело о банкротстве.'],
                'input_sha256': SOURCE_SHA, 'appointment_party_rescan': {
                    'protocol': PAGE_RESCAN_PROTOCOL, 'source_sha256': SOURCE_SHA,
                    'engine': 'macOS Vision', 'platform': 'test', 'completed_reads': 2, 'photo_width': 1000,
                    'crops': [{'x': [0, 1000], 'text': case}, {'x': [10, 990], 'text': case}],
                }}
        result = appointment_projection(base)
        self.assertTrue(result['approval_allowed'])
        self.assertEqual(result['fields']['case_number']['value'], 'А99-4321/2099')
        self.assertEqual(result['fields']['hearing_date']['value'], '21.06.2099')
        self.assertEqual(result['fields']['debtor_name']['value'], 'Примерова Елена Максовна')
        for prior in (
            'Дело № А99-8765/2099',
            'ОПРЕДЕЛИЛ:\nОтложить судебное заседание.',
            'Должник: Макетов Пётр Олегович.',
        ):
            candidate = deepcopy(base)
            candidate['variants'][0] += '\n' + prior
            self.assertFalse(appointment_projection(candidate)['approval_allowed'])
        wrong_roles = deepcopy(base)
        for crop in wrong_roles['appointment_party_rescan']['crops']:
            crop['text'] += '\nУтвердить финансовым управляющим Примерову Елену Максовну.'
        self.assertNotIn('practitioner', appointment_projection(wrong_roles)['fields'])

    def test_whole_page_reassigns_only_a_demonstrated_self_filer(self):
        prefix = ('ОПРЕДЕЛЕНИЕ\nДело № А99-4321/2099\n5 мая 2099 г.\n'
                  'Рассмотрев заявление Примеровой Елены Максовны ')
        old = prefix + 'о признании её несостоятельной (банкротом).'
        own = prefix.replace('ОПРЕДЕЛЕНИЕ\n', 'ОПРЕДЕЛЕНИЕ\nо принятии заявления должника\n')
        own += 'о признании её несостоятельной (банкротом).'
        capture = {'variants': [old], 'input_sha256': SOURCE_SHA, 'appointment_party_rescan': {
            'protocol': PAGE_RESCAN_PROTOCOL, 'source_sha256': SOURCE_SHA, 'engine': 'macOS Vision',
            'platform': 'test', 'completed_reads': 2, 'photo_width': 1000,
            'crops': [{'x': [0, 1000], 'text': own}, {'x': [10, 990], 'text': own}],
        }}
        self.assertIn('applicant', appointment_projection({'variants': [old]})['fields'])
        fields = appointment_projection(capture)['fields']
        self.assertEqual(fields['debtor_name']['value'], 'Примерова Елена Максовна')
        self.assertNotIn('applicant', fields)
        different = old.replace('Примеровой Елены Максовны', 'Макетовой Лидии Семёновны')
        self.assertNotIn('debtor_name', appointment_projection({**capture, 'variants': [different]})['fields'])

    def test_layout_rescan_recovers_same_case_debtor_without_overriding_primary_conflicts(self):
        missing = FULL.replace('Должник: Примерова Елена Максовна.\n', '')
        caption = ('ОПРЕДЕЛЕНИЕ\nДело № А99-4321/2099\n<5» мая 2099 года\n'
                   'ознакомившись с заявлением гражданки Примеровой Елены Максовны '
                   '(01.01.1980 года рождения) о признании гражданки несостоятельной (банкротом),\n'
                   'УСТАНОВИЛ:\nЗаявление соответствует требованиям, предусмотренным ст. 213.4 '
                   'Федерального закона от 26.10.2002 Nº 127-Ф3 «О несостоятельности (банкротстве)».')
        capture = {'variants': [missing], 'input_sha256': SOURCE_SHA, 'appointment_party_rescan': {
            'source_sha256': SOURCE_SHA, 'protocol': PARTY_RESCAN_PROTOCOL, 'engine': 'macOS Vision',
            'platform': 'test', 'completed_reads': 3, 'photo_width': 2000,
            'crops': [{'x': [250, 1000], 'text': caption}, {'x': [240, 1010], 'text': caption}],
        }}
        result = appointment_projection(capture)
        self.assertTrue(result['approval_allowed'])
        field = result['fields']['debtor_name']
        self.assertEqual(field['value'], 'Примерова Елена Максовна')
        self.assertEqual(field['source_variant'], 1)
        self.assertEqual(caption[field['source_start']:field['source_end']], 'Примеровой Елены Максовны')
        for change in (
            {'variants': [FULL, FULL.replace('Примерова Елена Максовна', 'Макетов Пётр Олегович')]},
            {'variants': [caption.replace('Примеровой Елены Максовны', 'Макетовой Лидии Семёновны')
                          .replace('213.4', '213.5')]},
            {'variants': [caption.replace('213.4', '213.5')]},
            {'variants': [missing.replace('4321', '7654')]},
            {'variants': [missing.replace('Рассмотрев', 'Заявитель: Макетов Пётр Олегович.\nРассмотрев')]},
            {'input_sha256': 'b' * 64},
            {'appointment_party_rescan': None},
        ):
            with self.subTest(change=change):
                self.assertNotIn('debtor_name', appointment_projection({**capture, **change})['fields'])
        conflict = deepcopy(capture)
        conflict['appointment_party_rescan']['crops'][1]['text'] = caption.replace('213.4', '213.5')
        self.assertNotIn('debtor_name', appointment_projection(conflict)['fields'])

    def test_same_original_matching_crops_add_fields_and_preserve_every_prior_span(self):
        captured = caption_capture()
        actual = appointment_projection(captured)
        self.assertGreater(len(actual['fields']), len(self.baseline['fields']))
        for name, field in self.baseline['fields'].items():
            self.assertEqual(actual['fields'][name], field)
        court = actual['fields']['court']
        self.assertEqual(court['source_variant'], 1)
        self.assertTrue(CAPTION[court['source_start']:court['source_end']])
        self.assertNotIn('applicant', actual['fields'])
        self.assertEqual(actual['fields']['debtor_name'], self.baseline['fields']['debtor_name'])
        for name in ('judge_name', 'debtor_inn', 'debtor_snils', 'debtor_birth_date', 'debtor_registration_address'):
            self.assertNotIn(name, actual['fields'])
        self.assertEqual(actual['appointment_event'], self.baseline['appointment_event'])
        self.assertFalse(actual['approval_allowed'])

    def test_same_original_crop_recovers_self_filing_without_duplicate_applicant(self):
        primary = PARTIAL.replace('Должник: Примерова Елена Максовна.', 'Заявитель: Примерова Елена Максовна.')
        baseline = appointment_projection({'variants': [primary]})
        self.assertIn('applicant', baseline['fields'])
        actual = appointment_projection(caption_capture((CAPTION,), variants=[primary]))
        self.assertEqual(actual['fields']['debtor_name']['value'], 'Примерова Елена Максовна')
        self.assertNotIn('applicant', actual['fields'])

    def test_missing_malformed_or_mismatched_original_hash_rejects_automatic_crops(self):
        for changes in ({'appointment_caption_source_sha256': None}, {'input_sha256': None},
                        {'appointment_caption_source_sha256': 'b' * 64},
                        {'appointment_caption_source_sha256': 'g' * 64, 'input_sha256': 'g' * 64},
                        {'appointment_caption_source_sha256': 'A' * 64, 'input_sha256': 'A' * 64},
                        {'appointment_caption_source_sha256': 'a' * 63, 'input_sha256': 'a' * 63}):
            with self.subTest(changes=changes):
                self.assertEqual(appointment_projection(caption_capture(**changes)), self.baseline)

    def test_protocol_cannot_downgrade_modern_crop_metadata_to_legacy(self):
        for metadata in (None, {}, {'protocol': 'standard'}, {'protocol': HEARING_RESCAN_PROTOCOL}):
            with self.subTest(metadata=metadata):
                self.assertEqual(appointment_projection(caption_capture(capture=metadata)), self.baseline)

    def test_only_recorded_crop_tail_with_matching_config_transform_and_text_is_used(self):
        normal = caption_capture()['readings']
        altered_text = deepcopy(normal)
        altered_text[-1]['text'] += '\nAdditional synthetic OCR'
        for records in (None, [], [None], normal[:-1], list(reversed(normal)),
                        [{**normal[0], 'config': '--psm 4'}, normal[1]],
                        [{**normal[0], 'purpose': 'full-reading'}, normal[1]],
                        [{**normal[0], 'crop': 'full-image'}, normal[1]],
                        [{**normal[0], 'transform': None}, normal[1]], altered_text,
                        [{**normal[0], 'config': '--psm 11'}],
                        [*normal, {'config': '--psm 3', 'text': CAPTION}]):
            with self.subTest(records=records):
                self.assertEqual(appointment_projection(caption_capture(readings=records)), self.baseline)
        self.assertEqual(appointment_projection(caption_capture(appointment_hearing_readings=[FULL])), self.baseline)
        for captions in (None, 'invalid', [None], [CAPTION.strip()] * 3, [''], [' ' + CAPTION.strip()]):
            with self.subTest(captions=captions):
                self.assertEqual(appointment_projection(caption_capture(appointment_caption_readings=captions)), self.baseline)

    def test_primary_and_each_accepted_crop_need_a_unique_parsed_common_case(self):
        for text in (CAPTION.replace('А99-4321', 'А99-1234'),
                     CAPTION.replace('Дело № А99-4321/2099\n', ''),
                     CAPTION + '\nДело № А99-1234/2099',
                     CAPTION.replace('Дело № А99-4321/2099\n', '') + '\nСсылка на дело А99-4321/2099.'):
            with self.subTest(text=text):
                self.assertEqual(appointment_projection(caption_capture((text,))), self.baseline)
        for primary in (PARTIAL.replace('Дело № А99-4321/2099\n', ''),
                        PARTIAL + '\nСсылка на дело А99-1234/2099.'):
            with self.subTest(primary=primary):
                baseline = appointment_projection({'variants': [primary]})
                self.assertEqual(appointment_projection(caption_capture(variants=[primary])), baseline)

    def test_partial_ocr_success_and_individually_rejected_crop_preserve_evidence_slots(self):
        captured = caption_capture((CAPTION,))
        self.assertIn('court', appointment_projection(captured)['fields'])
        blank = {**captured['readings'][0], 'text': '\n\f'}
        captured['readings'][0]['config'] = '--psm 11'
        captured['readings'].insert(0, blank)
        self.assertIn('court', appointment_projection(captured)['fields'])
        captured = caption_capture((CAPTION,))
        blank = {**captured['readings'][0], 'config': '--psm 11', 'text': '\n\f'}
        captured['readings'].append(blank)
        captured['readings'][0]['text'] = '\n' + CAPTION + '\n\f'
        self.assertIn('court', appointment_projection(captured)['fields'])
        wrong = CAPTION.replace('А99-4321', 'А99-1234')
        actual = appointment_projection(caption_capture((wrong, CAPTION)))
        self.assertEqual(actual['fields']['court']['source_variant'], 2)
        actual = appointment_projection(caption_capture((CAPTION,), variants=['', PARTIAL]))
        self.assertEqual(actual['fields']['court']['source_variant'], 2)
        self.assertEqual(actual['fields']['debtor_name']['source_variant'], 1)

    def test_conflicting_ownership_or_prior_fields_retains_baseline(self):
        primary = PARTIAL.replace('Рассмотрев', 'Должник: Примерова Елена Максовна (ИНН 990014232035).\nРассмотрев')
        baseline = appointment_projection({'variants': [primary]})
        for text in (CAPTION.replace('Примерова Елена Максовна', 'Макетова Лидия Семёновна'),
                     CAPTION.replace('990014232035', '990004321007')):
            with self.subTest(text=text):
                self.assertEqual(appointment_projection(caption_capture((text,), variants=[primary])), baseline)

    def test_supplement_cannot_change_schedule_or_any_existing_field_metadata(self):
        from sro_robot.core.appointment_extract import extract_appointment_fields
        baseline = extract_appointment_fields([PARTIAL])
        for name, key, change in (('hearing_time', 'value', '10:30'),
                                  ('case_number', 'source_variant', 1),
                                  ('debtor_name', 'source_start', 1)):
            proposed = deepcopy(baseline)
            proposed[name][key] = change
            with self.subTest(name=name, key=key), patch(
                    'sro_robot.core.appointment_extract.extract_appointment_fields',
                    side_effect=[baseline, extract_appointment_fields([CAPTION]),
                                 extract_appointment_fields([CAPTION]), proposed]):
                self.assertEqual(appointment_projection(caption_capture()), self.baseline)

    def test_automatic_name_additions_need_complete_party_identity(self):
        for label in ('Заявитель: конкурсный управляющий', 'Заявитель: Арбитражный конкурсный управляющий',
                      'Должник: ИНН 990014232035', 'Должник: Дата Подачи Заявления',
                      'Должник: Дата Подачи Заявления (ИНН 990014232035)',
                      '«\nДолжник: Примерова Елена Максовна (ИНН 990014232035).\n»'):
            text = PREFIX + label + '\n'
            with self.subTest(label=label):
                self.assertEqual(appointment_projection(caption_capture((text,))), self.baseline)
        for name in ('ООО «Синтетический заявитель»', 'ИП Примеров Марк Львович', 'Примеров Марк Львович'):
            text = PREFIX + 'Заявитель: ' + name + '\n'
            with self.subTest(name=name):
                self.assertEqual(appointment_projection(caption_capture((text,)))['fields']['applicant']['value'], name)

    def test_legacy_manual_captions_retain_their_existing_behavior(self):
        text = PREFIX + 'Заявитель: конкурсный управляющий\n'
        actual = appointment_projection({'variants': [PARTIAL], 'appointment_caption_readings': [text]})
        self.assertEqual(actual['fields']['applicant']['value'], 'конкурсный управляющий')


class AppointmentSupplementProjectionTests(unittest.TestCase):
    def test_schedule_supplement_uses_its_own_evidence_slot_after_captions(self):
        captured = capture(appointment_caption_readings=[PREFIX, PREFIX])
        projection = appointment_projection(captured)
        self.assertTrue(projection['approval_allowed'])
        self.assertEqual(projection['appointment_event'], 'hearing')
        self.assertEqual(projection['missing_required_fields'], [])
        date = projection['fields']['hearing_date']
        self.assertEqual(date['source_variant'], 3)
        self.assertEqual(date['source_page'], 2)
        self.assertEqual(FULL[date['source_start']:date['source_end']], '21.06.2099')
        self.assertNotIn('hearing_time', projection['fields'])
        self.assertEqual(projection['fields']['debtor_name']['source_variant'], 0)

    def test_blank_primary_slots_are_preserved_before_supplemental_offsets(self):
        projection = appointment_projection(capture(variants=['', PARTIAL], appointment_caption_readings=[PREFIX]))
        self.assertTrue(projection['approval_allowed'])
        self.assertNotIn('hearing_time', projection['fields'])
        self.assertEqual(projection['fields']['debtor_name']['source_variant'], 1)
        date = projection['fields']['hearing_date']
        self.assertEqual(date['source_variant'], 3)
        self.assertEqual(FULL[date['source_start']:date['source_end']], '21.06.2099')

    def test_invalid_primary_container_cannot_shift_supplemental_evidence(self):
        for variants in ([PARTIAL] * 6, [None, PARTIAL], ['x' * 200_001, PARTIAL]):
            with self.subTest(slots=len(variants)):
                projection = appointment_projection(capture(variants=variants))
                self.assertEqual(projection['fields'], {})
                self.assertFalse(projection['approval_allowed'])

    def test_wrong_case_incomplete_or_conflicting_supplement_cannot_allow_approval(self):
        baseline = appointment_projection({'variants': [PARTIAL]})
        for readings in (
            [FULL.replace('А99-4321', 'А99-1234')],
            [FULL.replace('Дело № А99-4321/2099\n', '')],
            [FULL.replace('09:20', '10:30')],
            [FULL.replace('в 09:20', '')],
            [FULL.replace('5 мая 2099', '6 мая 2099')],
            [FULL, FULL], [None], 'invalid',
        ):
            with self.subTest(readings=readings):
                reading = readings[0] if isinstance(readings, list) and len(readings) == 1 and isinstance(readings[0], str) else FULL
                actual = appointment_projection(capture(reading, appointment_hearing_readings=readings))
                self.assertEqual(actual, baseline)
                self.assertFalse(actual['approval_allowed'])

    def test_complete_primary_and_practitioner_event_stay_unchanged(self):
        practitioner = PREFIX + 'ОПРЕДЕЛИЛ:\nУтвердить финансовым управляющим Макетова Марка Львовича.'
        for primary in (FULL, practitioner):
            with self.subTest(primary=primary):
                baseline = appointment_projection({'variants': [primary]})
                supplemented = appointment_projection(capture(FULL.replace('09:20', '10:30'), variants=[primary]))
                self.assertEqual(supplemented, baseline)

    def test_supplement_requires_same_original_and_final_psm4_capture_record(self):
        baseline = appointment_projection({'variants': [PARTIAL]})
        for changes in (
            {'capture': None}, {'capture': {'protocol': 'standard'}},
            {'appointment_hearing_source_sha256': None}, {'input_sha256': None},
            {'appointment_hearing_source_sha256': 'b' * 64},
            {'appointment_hearing_source_sha256': 'A' * 64, 'input_sha256': 'A' * 64},
            {'appointment_hearing_source_sha256': 'g' * 64, 'input_sha256': 'g' * 64},
            {'appointment_hearing_source_sha256': 'a' * 63, 'input_sha256': 'a' * 63},
            {'readings': []}, {'readings': None}, {'readings': [None]},
            {'readings': [{'config': '--psm 6', 'text': FULL}]},
            {'readings': [{'config': '--psm 4', 'text': 'different synthetic reading'}]},
            {'readings': [{'config': '--psm 4', 'text': FULL}, {'config': '--psm 6', 'text': FULL}]},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(appointment_projection(capture(**changes)), baseline)

    def test_psm4_record_may_retain_outer_whitespace_without_shifting_saved_spans(self):
        projection = appointment_projection(capture(readings=[{'config': '--psm 4', 'text': '\n' + FULL + '\n\f'}]))
        self.assertTrue(projection['approval_allowed'])
        date = projection['fields']['hearing_date']
        self.assertEqual(FULL[date['source_start']:date['source_end']], '21.06.2099')


if __name__ == '__main__':
    unittest.main()
