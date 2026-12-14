from datetime import date
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from zipfile import ZipFile

from app.services.assignment_workday import DayEntry, day_protocols, protocol_docx, write_day_archive


DAY = date(2026, 12, 11)
FORMS = {"extract": "Выписка", "cover": "Сопроводительное письмо", "eligibility": "Сведения о соответствии"}


def entry(identifier, number, item, *, consent_ready=False, pending_extract=False):
    draft = SimpleNamespace(
        id=identifier, case_number=f"А99-{identifier}/2026",
        debtor_card=SimpleNamespace(display_name="Должник & партнёр"),
        values={"case_date": "11.12.2026", "workflow_mode": "normal",
                "protocol_number": number, "protocol_item_number": item, "practitioner": "Учебный А. У."},
    )
    ready = {kind: object() for kind in FORMS if not pending_extract or kind != "extract"}
    return DayEntry(draft, FORMS, ready, consent_ready)


class AssignmentWorkdayTests(unittest.TestCase):
    def test_protocol_contains_all_82_checked_items_in_number_order(self):
        entries = [entry(i, "2131", i) for i in range(82, 0, -1)]
        protocol = day_protocols(entries)["2131"]
        self.assertFalse(protocol.error)
        with ZipFile(BytesIO(protocol_docx(DAY, protocol))) as output:
            body = output.read("word/document.xml").decode()
        self.assertEqual(body.count("<w:tr>"), 83)
        self.assertLess(body.index("А99-2/2026"), body.index("А99-10/2026"))
        self.assertIn("Должник &amp; партнёр", body)

    def test_incomplete_or_duplicate_protocol_items_do_not_produce_a_partial_document(self):
        self.assertIn("ещё не сверены", day_protocols([entry(1, "10", "1", pending_extract=True)])["10"].error)
        self.assertIn("уникальны", day_protocols([entry(1, "10", "1"), entry(2, "10", "1")])["10"].error)

    def test_flat_archive_has_unique_protocols_and_one_original_per_checked_form(self):
        entries = [entry(1, "7/1", "1", consent_ready=True), entry(2, "7-1", "1")]
        db = Mock()
        db.execute.return_value = [(i, kind, b"source" if kind == "extract" else None, b"pdf")
                                   for i in (1, 2) for kind in FORMS]
        data = BytesIO()
        write_day_archive(db, data, DAY, entries)
        with ZipFile(data) as archive:
            paths = archive.namelist()
            self.assertEqual(len(paths), 8)
            self.assertEqual(len(paths), len(set(paths)))
            self.assertTrue(all("/" not in name for name in paths))
            self.assertEqual(len([name for name in paths if "ПРОТОКОЛ" in name]), 2)
            for i in (1, 2):
                self.assertEqual(archive.read(f"А99-{i}-2026 - {i} - Выписка.docx"), b"source")
                self.assertEqual(archive.read(f"А99-{i}-2026 - {i} - Сведения о соответствии.pdf"), b"pdf")
