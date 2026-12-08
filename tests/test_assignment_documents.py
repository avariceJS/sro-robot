from datetime import date
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.services import assignment_documents as documents


class AssignmentDocumentTests(unittest.TestCase):
    def setUp(self):
        self.draft = SimpleNamespace(
            case_number="А99-123/2026",
            source_task_id=7,
            debtor_card_id=5,
            debtor_card=SimpleNamespace(version=1, preparation_state="reviewed"),
            values={"workflow_mode": "normal", "workflow_region": "krasnodar",
                    "practitioner_reference": "staff-1", "practitioner": "Тестовый Управляющий"},
        )
        self.today = date(2026, 12, 9)

    def test_existing_print_plan_selects_regional_and_refusal_files(self):
        self.assertEqual(list(documents.document_plan(self.draft)),
                         ["extract", "cover_krasnodar", "eligibility", "consent"])
        self.draft.values["workflow_mode"] = "refusal"
        self.assertEqual(list(documents.document_plan(self.draft)), ["refusal_extract", "refusal_cover"])

    def test_pdf_review_tracks_saved_fields_and_consent_tracks_the_case_and_manager(self):
        extract = documents.document_scope(self.draft, "extract")
        consent = documents.document_scope(self.draft, "consent")
        self.draft.debtor_card.version += 1
        self.draft.values["outgoing_number"] = "new-1"
        self.assertNotEqual(documents.document_scope(self.draft, "extract"), extract)
        self.assertEqual(documents.document_scope(self.draft, "consent"), consent)
        self.draft.values["practitioner"] = "Другой Управляющий"
        self.assertNotEqual(documents.document_scope(self.draft, "consent"), consent)
        self.draft.values["practitioner"] = "Тестовый Управляющий"
        self.draft.case_number = "А99-124/2026"
        self.assertNotEqual(documents.document_scope(self.draft, "consent"), consent)

    def test_consent_does_not_count_after_expiry(self):
        signed, expires = documents.consent_dates("2026-12-01", "2026-12-09", self.today)
        attachment = SimpleNamespace(
            scope_digest=documents.document_scope(self.draft, "consent"),
            signed_on=signed, valid_through=expires, reviewed_at=self.today,
        )
        self.assertEqual(documents.document_state(self.draft, "consent", attachment, self.today), "reviewed")
        self.assertEqual(documents.document_state(
            self.draft, "consent", attachment, date(2026, 12, 10)), "expired")
        with self.assertRaises(documents.DocumentError):
            documents.consent_dates("2026-12-01", "2026-12-08", self.today)
        with self.assertRaises(documents.DocumentError):
            documents.consent_dates("2026-12-10", "", self.today)

    @patch.object(documents, "pdfinfo_from_path", return_value={"Pages": 1})
    @patch.object(documents, "pdf_text_layer")
    def test_only_exact_case_can_match_and_the_original_pdf_is_preserved(self, read_text, _pdfinfo):
        pdf = b"%PDF-1.6\nsynthetic formats are covered by the browser drill\n"
        read_text.return_value = "Согласие по делу A99-123/2026"
        result = documents.prepare_document("consent.pdf", pdf, "consent", self.draft.case_number)
        self.assertEqual(result.case_check, "matched")
        self.assertIs(result.pdf, pdf)
        self.assertIsNone(result.original_docx)
        read_text.return_value += " Сведения по А99-124/2026"
        self.assertEqual(documents.prepare_document(
            "consent.pdf", pdf, "consent", self.draft.case_number).case_check, "manual")
        read_text.return_value = "Согласие по делу А99-124/2026"
        with self.assertRaisesRegex(documents.DocumentError, "другой номер дела"):
            documents.prepare_document("consent.pdf", pdf, "consent", self.draft.case_number)
        self.assertFalse(Path(read_text.call_args.args[0]).exists())

    def test_consent_keeps_the_pdf_original_and_documents_reject_other_file_types(self):
        with self.assertRaisesRegex(documents.DocumentError, "оригинал PDF"):
            documents.prepare_document("consent.docx", b"word", "consent", self.draft.case_number)
        with self.assertRaisesRegex(documents.DocumentError, "не является PDF"):
            documents.prepare_document("cover.pdf", b"word", "cover", self.draft.case_number)


if __name__ == "__main__":
    unittest.main()
