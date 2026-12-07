"""Synthetic parser-to-staff-form checks for the general fallback."""
from dataclasses import asdict
from types import SimpleNamespace
import unittest

from app.services.fields import review_fields
from sro_robot.core.extract import _clean, _recover_photo_petition_fields, add_review_candidates, parse
from sro_robot.core.models import card_to_fields
from sro_robot.research.review_projection import expert_projection, project
from sro_robot.research.review_store import field_map


class PersonDetectionReviewTests(unittest.TestCase):
    def test_photo_petition_recovers_one_bounded_biography_for_staff_review(self):
        prefix = (
            'ОПРЕДЕЛЕНИЕ\nДело № А99-123/2099\n'
            'заявление Иванова _Ивана Ивановича_ (01.02.1990 г. р., место рождения: г. Тестоград,\n'
            'адрес проживания: 101000, г. Макетный,\n'
        )
        suffix = 'д. 7, кв. 8, ИНН 772881234508, СНИЛС 112-233-445 95) о признании его банкротом.'
        original = prefix + 'помеха ул. Учебная, ' + suffix
        recovered = prefix + 'ул. Учебная, ' + suffix

        def verify(text, readings, expected_address):
            card = parse([text])
            _recover_photo_petition_fields(card, [text], lambda: readings)
            recognized = card_to_fields(card)
            recognized['_review_suggestions_v1'] = card.review_suggestions
            task = SimpleNamespace(scenario='person_card', recognized=recognized, values={})
            fields = {row.attr: row for row in review_fields(task)}
            self.assertEqual(fields['address'].value, expected_address)
            self.assertEqual(fields['address_kind'].value, 'actual' if expected_address else '')
            self.assertIsNone(card.fio_raw.value)
            self.assertIsNone(card.address.value)
            self.assertIsNone(card.snils.value)
            return fields

        address = '101000, г. Макетный, ул. Учебная, д. 7, кв. 8'
        fields = verify(original, [recovered, recovered], address)
        self.assertEqual(fields['snils'].value, '112-233-445 95')
        self.assertEqual(fields['last_name'].value, 'Иванов')
        for attr in ('snils', 'address', 'address_kind'):
            row = fields[attr]
            self.assertEqual(row.evidence_status, 'uncertain')
            self.assertEqual(row.source_variant, 1)
            self.assertEqual(row.source_page, 1)
        span = slice(fields['address'].source_start, fields['address'].source_end)
        self.assertEqual(' '.join(_clean(recovered)[span].split()), address)

        for contradiction in (
            recovered.replace('А99-123', 'А99-124'),
            recovered.replace('Иванова _Ивана Ивановича_', 'Петрова _Петра Петровича_'),
            recovered.replace('д. 7', 'д. 9'),
            recovered.replace('заявление', '«заявление') + '»',
            recovered.replace('адрес проживания', '\fадрес проживания'),
            recovered.replace('адрес проживания', 'представитель, адрес проживания'),
        ):
            with self.subTest(contradiction=contradiction):
                verify(original, [recovered, contradiction], '')

    def test_literal_operative_name_keeps_exact_span_without_assigning_components(self):
        name = 'Фальштестенко Анну Петровну'
        text = (
            'РЕШЕНИЕ\nДело № А99-123/2099\n25.11.2099\n'
            'Рассмотрев дело о банкротстве гражданина, суд\nРЕШИЛ:\n'
            f'Признать {name} (СНИЛС: 112-233-445-95; адрес регистрации: г. Тестоград) '
            'несостоятельной (банкротом).'
        )
        card = parse([text])
        add_review_candidates(card, [text])
        suggestion, = [i for i in card.review_suggestions if i.get('role') == 'debtor']
        field = suggestion['fields']['fio']
        self.assertEqual(field['value'], name)
        self.assertEqual(text[field['source_start']:field['source_end']], name)
        self.assertEqual(suggestion['copyable_fields'], [])
        self.assertEqual(set(suggestion['fields']), {'fio'})
        observed = asdict(card)
        projection = project(observed, field_map(observed))
        self.assertEqual(projection['fields']['fio_raw']['value'], name)
        self.assertIsNone(projection['fields']['inn']['value'])
        self.assertIsNone(card.fio_raw.value)
        self.assertEqual(expert_projection({'variants': [text], 'observed_pipeline': observed}),
                         (None, 'needs_extraction'))

    def test_unanchored_details_reach_editable_review_with_source_and_warning(self):
        text = (
            'Анкетные сведения: Иванова Анна Сергеевна; личный номер 772881234508; '
            '112-233-445 95; г. Макетный, ул. Учебная, д. 7, кв. 1.'
        )
        card = parse([text])
        recognized = card_to_fields(card)
        recognized['_review_suggestions_v1'] = card.review_suggestions
        task = SimpleNamespace(scenario='person_card', recognized=recognized, values={})
        rows = {row.attr: row for row in review_fields(task)}
        expected = {'last_name':'Иванова', 'first_name':'Анна', 'middle_name':'Сергеевна',
                    'inn':'772881234508', 'snils':'112-233-445 95',
                    'address':'г. Макетный, ул. Учебная, д. 7, кв. 1'}
        for attr, value in expected.items():
            with self.subTest(attr=attr):
                self.assertEqual(rows[attr].value, value)
                self.assertEqual(rows[attr].evidence_status, 'uncertain')
                self.assertTrue(rows[attr].warning)
                self.assertIsNotNone(rows[attr].source_start)
                self.assertIsNotNone(rows[attr].source_end)
                self.assertTrue(text[rows[attr].source_start:rows[attr].source_end])
        self.assertFalse(rows['address_kind'].value)
        self.assertIsNone(card.fio_raw.value)
        self.assertIsNone(card.inn.value)
