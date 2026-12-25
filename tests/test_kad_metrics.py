from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from starlette.datastructures import URL

from app.db.models import TaskStatus
from app.services import fields, kad_import, kad_metrics, tasks
from app.web.templates import templates
from sro_robot.core.models import DebtorCard, Field, card_to_fields

START = datetime(2099, 1, 1, tzinfo=timezone.utc)


def run(source_id=1, **overrides):
    data = dict(source_id=source_id, received_at=START, recognized_at=START + timedelta(seconds=4),
                scenario="person_card", selection=kad_import.OFFICE_INSPECTION, approved_at=None,
                assignment_status=None, ready_at=None, status=TaskStatus.needs_review,
                preparation=None, reason=None, mismatch=None)
    return SimpleNamespace(**{**data, **overrides})


def reviewed(source_id=1, **edits):
    card = DebtorCard()
    card.last_name = Field("Макетов")
    card.snils = Field("synthetic-private")
    evidence = card_to_fields(card)
    initial = SimpleNamespace(scenario="person_card", values={}, recognized=evidence)
    submitted = {row.attr: row.value for row in fields.review_fields(initial)}
    submitted.update(edits)
    return run(source_id, status=TaskStatus.approved, evidence=evidence, submitted=submitted,
               approved_at=START + timedelta(minutes=3), approved_digest=tasks.values_digest(submitted))


class KadMetricsTests(unittest.TestCase):
    def test_missing_and_changed_snapshots_never_count_as_unchanged(self):
        missing = reviewed(2)
        del missing.evidence['address']
        stale = reviewed(3)
        stale.submitted['first_name'] = 'updated later'
        report = kad_metrics._summarize([reviewed(), missing, stale,
                                         reviewed(4, last_name='Другая', address='Адрес'),
                                         reviewed(5, snils='old hidden value')])
        self.assertEqual((report['counts']['compared'], report['counts']['unchanged'],
                          report['counts']['unmeasured'], report['counts']['edited']), (3, 2, 2, 1))
        self.assertEqual(report['counts']['fields_changed'], 2)
        self.assertEqual(dict(report['changes']), {'Фамилия': 1, 'Адрес': 1})
        self.assertNotIn('Макетов', str(report))
        self.assertNotIn('synthetic-private', str(report))

    def test_distinct_acts_first_milestones_and_current_status(self):
        first = reviewed()
        first.ready_at = START + timedelta(seconds=420)
        first.assignment_status = 'draft'
        rerun = reviewed(address='changed only on repeat')
        rerun.selection = "employee_selected_visible_document"
        rerun.approved_at += timedelta(minutes=5)
        rerun.ready_at = START + timedelta(seconds=650)
        report = kad_metrics._summarize([
            first, rerun,
            run(2, recognized_at=START + timedelta(seconds=10), selection="employee_selected_visible_document",
                reason="possible_duplicate"),
            run(3, recognized_at=None, selection=None, status=TaskStatus.failed),
        ])
        counts = report['counts']
        self.assertEqual((counts['total'], counts['reruns'], counts['automatic'], counts['manual'],
                          counts['selection_unknown']), (3, 1, 1, 1, 1))
        self.assertEqual((counts['reviewed'], counts['unchanged'], counts['ready'], counts['ready_now']), (1, 1, 1, 0))
        self.assertEqual([item[1:] for item in report['times']], [('7 с', 2), ('3 мин 0 с', 1), ('7 мин 0 с', 1)])
        self.assertEqual(dict(report['reasons']), {'Возможное совпадение с карточкой': 1, 'Обработка остановлена': 1})

    def test_verified_date_mode_is_not_a_date_error(self):
        report = kad_metrics._summarize([
            run(1, selection=kad_import.PDF_DATE_CHECK),
            run(2, status=TaskStatus.failed, mismatch="date", recognized_at=None),
            run(3, status=TaskStatus.failed, mismatch="case", recognized_at=None),
        ])
        self.assertEqual(dict(report["reasons"]), {
            "Проверка судебного акта": 1, "Дата или заголовок не подтверждены": 1,
            "Не совпал номер дела": 1,
        })

    def test_screen_handles_empty_report_and_counter_attribute_names(self):
        def render(rows):
            return templates.env.get_template('kad_metrics.html').render(
                request=SimpleNamespace(url=URL('/debtors/intake/metrics'), query_params={}),
                user=SimpleNamespace(full_name='Макет'), days=7, url_for=lambda *args, **kw: URL('/synthetic'),
                **kad_metrics._summarize(rows))
        self.assertIn('За этот период нет актов с подтверждённым источником', render([]))
        html = render([run()])
        self.assertNotIn('bound method', html)
        self.assertIn('Поступило актов</dt><dd>1</dd>', html)
        self.assertIn('max="1" value="1"', html)
        self.assertNotIn('Макетов', html)
