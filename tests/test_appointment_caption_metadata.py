"""Synthetic appointment caption and same-original evidence checks."""

import unittest

from sro_robot.core.appointment_extract import extract_appointment_fields
from sro_robot.research.review_projection import appointment_projection
from sro_robot.research.review_schema import PAGE_RESCAN_PROTOCOL


TITLE = 'ОПРЕДЕЛЕНИЕ\n'
FULL_CASE = 'Дело № А99-4321/2099\n'
SHORT_CASE = 'Дело № А99-4321/99\n'
ACT_DATE = '5 мая 2099 года\n'
BODY = 'Рассмотрев заявление о признании гражданина банкротом.\n'
HEARING = 'ОПРЕДЕЛИЛ:\nНазначить судебное заседание на 21.06.2099.'
ISSUER = 'Арбитражного суда Учебной области'
JUDGE = f'Судья {ISSUER} Макетова М. Л.,\n'
SOURCE_SHA = 'a' * 64


def self_filing(name):
    return f'Рассмотрев заявление {name} о признании себя банкротом.\n'


def photo_capture(primary, first, second):
    return {'variants': [primary], 'input_sha256': SOURCE_SHA, 'appointment_party_rescan': {
        'protocol': PAGE_RESCAN_PROTOCOL, 'source_sha256': SOURCE_SHA,
        'engine': 'macOS Vision', 'platform': 'test', 'completed_reads': 2, 'photo_width': 1000,
        'crops': [{'x': [0, 1000], 'text': first}, {'x': [10, 990], 'text': second}],
    }}


class AppointmentCaptionMetadataTests(unittest.TestCase):
    def test_short_case_uses_the_caption_year_and_retains_the_literal_span(self):
        for date in (ACT_DATE, '«5» мая 2099 года\n'):
            for line_break in ('\n', '\r\n'):
                with self.subTest(date=date, line_break=line_break):
                    text = (TITLE + SHORT_CASE + date + BODY + HEARING).replace('\n', line_break)
                    fields = extract_appointment_fields([text])
                    case = fields['case_number']
                    self.assertEqual(case['value'], 'А99-4321/2099')
                    self.assertEqual(case['source'], 'appointment:case-year')
                    self.assertEqual(text[case['source_start']:case['source_end']], 'А99-4321/99')
                    self.assertEqual(fields['doc_date']['value'], '05.05.2099')

    def test_short_case_requires_a_matching_unquoted_same_page_date(self):
        for date in ('', ACT_DATE.replace('2099', '2098'), '\f\n' + ACT_DATE,
                     'Цитата из другого акта:\n«\n' + ACT_DATE + '»\n'):
            with self.subTest(date=date):
                text = TITLE + SHORT_CASE + date + BODY + HEARING
                fields = extract_appointment_fields([text])
                self.assertNotIn('case_number', fields)
                self.assertEqual(fields['hearing_date']['value'], '21.06.2099')

    def test_competing_full_caption_case_cannot_replace_short_case(self):
        for other_case in ('А99-9876/2099\n', 'Дело № А99-4321/2098\n'):
            with self.subTest(other_case=other_case):
                text = TITLE + SHORT_CASE + other_case + ACT_DATE + BODY + HEARING
                self.assertNotIn('case_number', extract_appointment_fields([text]))
        text = TITLE + SHORT_CASE + FULL_CASE + ACT_DATE + BODY + HEARING
        self.assertEqual(extract_appointment_fields([text])['case_number']['value'], 'А99-4321/2099')

    def test_page_rescan_holds_conflicting_raw_case_evidence(self):
        extra = TITLE + FULL_CASE + ACT_DATE + self_filing('Примеровой Елены Максовны') + HEARING
        correct = appointment_projection(photo_capture(TITLE + SHORT_CASE + ACT_DATE + BODY, extra, extra))
        self.assertTrue(correct['approval_allowed'])
        for case_rows in ('Дело № А99-1111/98\n', SHORT_CASE + 'А99-7654/2098\n'):
            with self.subTest(case_rows=case_rows):
                primary = TITLE + case_rows + ACT_DATE + BODY
                disputed = appointment_projection(photo_capture(primary, extra, extra))
                self.assertFalse(disputed['approval_allowed'])
                self.assertNotIn('case_number', disputed['fields'])
                self.assertNotIn('debtor_name', disputed['fields'])

    def test_issuing_judge_supplies_a_sourced_court_only_in_its_caption(self):
        prefix = TITLE + FULL_CASE + ACT_DATE
        text = prefix + JUDGE + BODY + HEARING
        court = extract_appointment_fields([text])['court']
        self.assertEqual(court['value'], 'Арбитражный суд Учебной области')
        self.assertEqual(court['source'], 'appointment:issuing-judge')
        self.assertEqual(text[court['source_start']:court['source_end']], ISSUER)
        other_judge = JUDGE.replace('Учебной', 'Другой')
        for misleading in ('Согласно постановлению другого дела.\n' + other_judge,
                           '«\n' + other_judge + '»\n', '\f\n' + other_judge, JUDGE + other_judge):
            with self.subTest(misleading=misleading):
                text = prefix + misleading + BODY + HEARING
                fields = extract_appointment_fields([text])
                self.assertNotIn('court', fields)
                self.assertEqual(fields['hearing_date']['value'], '21.06.2099')

    def test_conflicting_explicit_former_surnames_hold_the_debtor(self):
        prefix = TITLE + FULL_CASE + ACT_DATE
        former_name = 'Примеровой (ранее — Макетовой) Елены Максовны'
        first = prefix + self_filing(former_name) + HEARING
        equivalent = first.replace('ранее — ', 'ранее: ')
        different = first.replace('Макетовой', 'Образцовой')
        agreed = extract_appointment_fields([first, equivalent])['debtor_name']
        self.assertEqual(agreed['value'], 'Примерова Елена Максовна')
        self.assertEqual(first[agreed['source_start']:agreed['source_end']], former_name)

        for capture in ({'variants': [first, different]}, photo_capture(prefix + BODY, first, different)):
            with self.subTest(readings=len(capture['variants'])):
                disputed = appointment_projection(capture)
                self.assertNotIn('debtor_name', disputed['fields'])
                self.assertFalse(disputed['approval_allowed'])
                self.assertEqual(disputed['fields']['hearing_date']['value'], '21.06.2099')
