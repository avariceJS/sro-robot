import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.services.assignment_catalog import canonical_act_date, practitioner_options, resolve_court, resolve_practitioner


class AssignmentCatalogTests(unittest.TestCase):
    def test_calendar_date_normalizes_existing_accepted_input_formats(self):
        for date in ("1.12.2026", " 01.12.2026 ", "2026-12-01"):
            self.assertEqual(canonical_act_date(date), "01.12.2026")
        self.assertIsNone(canonical_act_date("29.02.2026"))

    def test_prefix_requires_valid_act_date_and_uses_supported_registry(self):
        with patch.dict(os.environ, {'SRO_ASSIGNMENT_CATALOG': ''}):
            self.assertEqual(resolve_court('A41-9999/2099', '2099-06-01'), 'Арбитражный суд Московской области')
            self.assertIsNone(resolve_court('А41-9999/2099', '31.02.2099'))
            self.assertIsNone(resolve_court('А41', '01.06.2099'))
            self.assertIsNone(practitioner_options('Пример'))

    def test_public_docket_prefixes_cover_regions_and_intellectual_property(self):
        with patch.dict(os.environ, {'SRO_ASSIGNMENT_CATALOG': ''}):
            for prefix, court in (
                ('А01', 'Арбитражный суд Республики Адыгея'),
                ('А45', 'Арбитражный суд Новосибирской области'),
                ('А56', 'Арбитражный суд города Санкт-Петербурга и Ленинградской области'),
                ('А80', 'Арбитражный суд Чукотского автономного округа'),
                ('А83', 'Арбитражный суд Республики Крым'),
                ('А86', 'Арбитражный суд Запорожской области'),
                ('А87', 'Арбитражный суд Луганской Народной Республики'),
                ('СИП', 'Суд по интеллектуальным правам'),
            ):
                with self.subTest(prefix=prefix):
                    self.assertEqual(resolve_court(f'{prefix}-9999/2099', '01.06.2099'), court)
            self.assertIsNone(resolve_court('А30-9999/2099', '01.06.2099'))

    def test_explicit_reference_must_match_one_private_catalogue_record(self):
        with tempfile.TemporaryDirectory() as directory:
            entries = Path(directory) / 'catalogue.json'
            entries.write_text(json.dumps({'courts': {'А99': 'Арбитражный суд Учебной области'}, 'practitioners': [
                {'id': 'exercise-a', 'name': 'Синтетический Аркадий Семёнович', 'registry_number': '7'},
                {'id': 'duplicate', 'name': 'Синтетический Борис Олегович'},
                {'id': 'duplicate', 'name': 'Синтетический Виктор Олегович'},
            ]}), encoding='utf-8')
            entries.chmod(0o600)
            with patch.dict(os.environ, {'SRO_ASSIGNMENT_CATALOG': str(entries)}):
                self.assertEqual(practitioner_options('аркАДИЙ'), [resolve_practitioner('exercise-a')])
                self.assertEqual(practitioner_options('семенович синтет'), [resolve_practitioner('exercise-a')])
                self.assertEqual(practitioner_options('7'), [resolve_practitioner('exercise-a')])
                self.assertEqual(practitioner_options('Неизвестный управляющий'), [])
                self.assertIsNone(resolve_practitioner('duplicate'))
                self.assertEqual(resolve_court('А99-9999/2099', '01.06.2099'), 'Арбитражный суд Учебной области')
                entries.chmod(0o644)
                self.assertIsNone(resolve_practitioner('exercise-a'))
                self.assertIsNone(practitioner_options('аркАДИЙ'))
                self.assertIsNone(resolve_court('А99-9999/2099', '01.06.2099'))
