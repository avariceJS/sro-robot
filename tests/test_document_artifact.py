from __future__ import annotations

import hashlib
from io import BytesIO
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import BoundedSemaphore
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from PIL import Image
from pdf2image.exceptions import PDFPopplerTimeoutError
from pillow_heif import HeifImagePlugin  # noqa: F401 - register the synthetic HEIF encoder

from app.api.routes_tasks import task_document, task_document_preview
from app.services.artifacts import image_within_inline_preview_limit, read_document


class DocumentArtifactTests(unittest.TestCase):
    @staticmethod
    def png_bytes(size: tuple[int, int]) -> bytes:
        image = Image.new("1", size, color=1)
        output = BytesIO()
        image.save(output, format="PNG")
        return output.getvalue()

    def make_document(self, root: Path, content: bytes, suffix: str = ".pdf") -> tuple[Path, str]:
        content_hash = hashlib.sha256(content).hexdigest()
        path = root / f"{content_hash}{suffix}"
        path.write_bytes(content)
        path.chmod(0o600)
        return path, content_hash

    def test_reads_exact_private_content_and_returns_fixed_media_type(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            content = b"%PDF synthetic only"
            path, content_hash = self.make_document(root, content)

            self.assertEqual(
                read_document(str(path), content_hash, root, 4096),
                (content, "application/pdf", ".pdf"),
            )

    def test_heic_source_is_preserved_and_preview_is_oriented_jpeg(self) -> None:
        image = Image.new("RGB", (40, 20), "white")
        exif = Image.Exif()
        exif[274] = 6
        source = BytesIO()
        image.save(source, format="HEIF", quality=100, exif=exif)
        image.close()
        content = source.getvalue()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            path, content_hash = self.make_document(root, content, ".heic")
            task = SimpleNamespace(document=SimpleNamespace(stored_path=str(path), content_hash=content_hash))
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.settings.upload_max_file_bytes", 4096),
            ):
                response = task_document_preview(91, page=1, user=SimpleNamespace(id=7), db=MagicMock())

            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(
                read_document(str(path), content_hash, root, 4096),
                (content, "image/heic", ".heic"),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, "image/jpeg")
        self.assertEqual(response.headers["content-disposition"], 'inline; filename="source-document.jpg"')
        self.assertEqual(response.headers["x-document-image-width"], "20")
        self.assertEqual(response.headers["x-document-image-height"], "40")
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        with Image.open(BytesIO(response.body)) as preview:
            self.assertEqual(preview.format, "JPEG")
            self.assertEqual(preview.size, (20, 40))
            self.assertIsNone(preview.getexif().get(274))

    def test_rejects_wrong_hash_oversize_and_non_document_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            content = b"synthetic bounded image"
            path, content_hash = self.make_document(root, content, ".png")

            with self.assertRaises(FileNotFoundError):
                read_document(str(path), "0" * 64, root, 4096)
            with self.assertRaises(FileNotFoundError):
                read_document(str(path), content_hash, root, len(content) - 1)

            path.write_bytes(b"tampered synthetic image")
            path.chmod(0o600)
            with self.assertRaises(FileNotFoundError):
                read_document(str(path), content_hash, root, 4096)

            text_path, text_hash = self.make_document(root, b"synthetic text", ".txt")
            with self.assertRaises(FileNotFoundError):
                read_document(str(text_path), text_hash, root, 4096)

    def test_rejects_path_escape_symlinks_and_insecure_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root = parent / "private"
            root.mkdir(mode=0o700)
            root.chmod(0o700)
            outside = parent / "outside.pdf"
            content = b"synthetic outside file"
            outside.write_bytes(content)
            outside.chmod(0o600)
            content_hash = hashlib.sha256(content).hexdigest()

            with self.assertRaises(FileNotFoundError):
                read_document(str(outside), content_hash, root, 4096)

            link = root / f"{content_hash}.pdf"
            link.symlink_to(outside)
            with self.assertRaises(FileNotFoundError):
                read_document(str(link), content_hash, root, 4096)
            link.unlink()

            private_path, private_hash = self.make_document(root, b"synthetic private", ".pdf")
            private_path.chmod(0o644)
            with self.assertRaises(FileNotFoundError):
                read_document(str(private_path), private_hash, root, 4096)

            root_link = parent / "storage-link"
            root_link.symlink_to(root, target_is_directory=True)
            linked_path = root_link / private_path.name
            private_path.chmod(0o600)
            with self.assertRaises(FileNotFoundError):
                read_document(str(linked_path), private_hash, root_link, 4096)

    def test_authenticated_task_endpoint_returns_attachment_with_private_headers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            content = b"%PDF synthetic attachment"
            path, content_hash = self.make_document(root, content)
            task = SimpleNamespace(
                id=91,
                document=SimpleNamespace(stored_path=str(path), content_hash=content_hash),
            )
            db = MagicMock()
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.settings.upload_max_file_bytes", 4096),
            ):
                response = task_document(91, SimpleNamespace(id=7), db)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, content)
        self.assertEqual(response.media_type, "application/pdf")
        self.assertEqual(response.headers["content-disposition"], 'attachment; filename="source-document.pdf"')
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["content-security-policy"], "default-src 'none'; sandbox")

    def test_missing_document_is_redacted_as_not_found(self) -> None:
        with (
            patch("app.api.routes_tasks._require_task", return_value=SimpleNamespace(document=None)),
            self.assertRaises(HTTPException) as raised,
        ):
            task_document(91, SimpleNamespace(id=7), MagicMock())
        self.assertEqual(raised.exception.status_code, 404)
        self.assertEqual(raised.exception.detail, "Исходный документ не найден")

    def test_pdf_preview_is_inline_and_sandboxed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            content = b"%PDF synthetic preview"
            path, content_hash = self.make_document(root, content)
            task = SimpleNamespace(document=SimpleNamespace(stored_path=str(path), content_hash=content_hash))
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.settings.upload_max_file_bytes", 4096),
            ):
                response = task_document_preview(91, SimpleNamespace(id=7), MagicMock())
        self.assertEqual(response.body, content)
        self.assertEqual(response.headers["content-disposition"], 'inline; filename="source-document.pdf"')
        self.assertEqual(response.headers["content-security-policy"], "default-src 'none'; sandbox")

    def test_pdf_preview_renderer_timeout_allows_the_same_page_to_be_retried(self) -> None:
        page_info = {"Pages": 2}
        rendered = subprocess.CompletedProcess("pdftoppm", returncode=0, stdout=self.png_bytes((16, 20)))
        for stage, metadata_results, raster_results in (
            ("metadata", [PDFPopplerTimeoutError("timeout"), page_info], [rendered]),
            ("page", [page_info, page_info], [subprocess.TimeoutExpired("pdftoppm", 15), rendered]),
        ):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                root.chmod(0o700)
                path, content_hash = self.make_document(root, b"%PDF-1.4\nsynthetic preview source\n%%EOF\n")
                task = SimpleNamespace(document=SimpleNamespace(stored_path=str(path), content_hash=content_hash))
                user = SimpleNamespace(id=7)
                db = MagicMock()
                with (
                    patch("app.api.routes_tasks._require_task", return_value=task),
                    patch("app.api.routes_tasks.settings.upload_dir", root),
                    patch("app.api.routes_tasks.TIFF_PREVIEW_SLOTS", BoundedSemaphore(1)),
                    patch("app.services.pdf_preview.pdfinfo_from_path", side_effect=metadata_results),
                    patch("app.services.pdf_preview.subprocess.run", side_effect=raster_results),
                ):
                    with self.assertRaises(HTTPException) as raised:
                        task_document_preview(91, user, db, page=2, raster=True)
                    self.assertEqual(raised.exception.status_code, 504)
                    response = task_document_preview(91, user, db, page=2, raster=True)

                self.assertEqual(db.rollback.call_count, 2)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.body, rendered.stdout)
                self.assertEqual(response.headers["x-document-page"], "2")
                self.assertEqual(response.headers["cache-control"], "private, no-store")

    def test_selectable_text_is_bound_to_the_displayed_photo_raster(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            content = self.png_bytes((160, 200))
            path, content_hash = self.make_document(root, content, ".png")
            task = SimpleNamespace(
                document=SimpleNamespace(stored_path=str(path), content_hash=content_hash),
                recognized={},
            )
            user = SimpleNamespace(id=7)
            db = MagicMock()
            lines = [[{"text": "Иванов", "x": .1, "y": .2, "width": .3, "height": .1}]]
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.TIFF_PREVIEW_SLOTS", BoundedSemaphore(1)) as image_slot,
                patch("app.api.routes_tasks.selectable_page_lines", return_value=(lines, 0)) as read_text,
            ):
                preview = task_document_preview(91, user, db, page=1, raster=True)
                frame = preview.headers["x-document-frame"]
                self.assertTrue(image_slot.acquire(blocking=False))
                try:
                    result = task_document_preview(91, user, db, page=1, raster=True, frame=frame)
                finally:
                    image_slot.release()
                self.assertEqual(json.loads(result.body), {"lines": lines, "rotation": 0})
                self.assertEqual(result.headers["cache-control"], "private, no-store")

                task.recognized["_photo_turn_v1"] = 90
                with self.assertRaises(HTTPException) as stale:
                    task_document_preview(91, user, db, page=1, raster=True, frame=frame)
                self.assertEqual(stale.exception.status_code, 409)
                read_text.assert_called_once_with(content, pdf=None, page=1)
            db.commit.assert_not_called()
            self.assertEqual(path.read_bytes(), content)

    def test_recovered_marks_require_the_same_review_and_raster(self):
        image = self.png_bytes((120, 120))
        task = SimpleNamespace(document=SimpleNamespace(stored_path="photo.png", content_hash="test"),
                               recognized={"case_number": {"value": "А99-123/2099"}})
        lines = [[dict(text="А99-123/2099", x=.1, y=.1, width=.2, height=.1)]]
        db = MagicMock()
        with (
            patch("app.api.routes_tasks._require_task", return_value=task),
            patch("app.api.routes_tasks.read_document", return_value=(image, "image/png", ".png")),
            patch("app.api.routes_tasks.tasks.review_token", return_value="current"),
            patch("app.api.routes_tasks.selectable_page_lines", return_value=(lines, 0)),
        ):
            frame = task_document_preview(91, None, db, page=1, raster=True).headers["x-document-frame"]
            for token in ("current", "old", None):
                result = task_document_preview(91, None, db, page=1, raster=True, frame=frame, review_snapshot=token)
                self.assertEqual("case_number" in json.loads(result.body).get("marks", {}), token == "current")
        db.commit.assert_not_called()

    def test_jpeg_and_png_previews_are_inline_and_sandboxed(self) -> None:
        for suffix, mime in ((".jpg", "image/jpeg"), (".jpeg", "image/jpeg"), (".png", "image/png")):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                root.chmod(0o700)
                image = Image.new("RGB", (8, 8), color="white")
                output = BytesIO()
                image.save(output, format="JPEG" if mime == "image/jpeg" else "PNG")
                content = output.getvalue()
                path, content_hash = self.make_document(root, content, suffix=suffix)
                task = SimpleNamespace(document=SimpleNamespace(stored_path=str(path), content_hash=content_hash))
                with (
                    patch("app.api.routes_tasks._require_task", return_value=task),
                    patch("app.api.routes_tasks.settings.upload_dir", root),
                    patch("app.api.routes_tasks.settings.upload_max_file_bytes", 4096),
                ):
                    response = task_document_preview(91, SimpleNamespace(id=7), MagicMock())
                self.assertEqual(response.body, content)
                self.assertEqual(response.media_type, mime)
                self.assertEqual(response.headers["content-disposition"], f'inline; filename="source-document{suffix}"')
                self.assertEqual(response.headers["cache-control"], "private, no-store")
                self.assertEqual(response.headers["content-security-policy"], "default-src 'none'; sandbox")
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")

    def test_tiff_preview_returns_sandboxed_page_image_without_changing_original(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            pages = [Image.new("L", (8, 8), color=shade) for shade in (10, 20, 30)]
            output = BytesIO()
            try:
                pages[0].save(output, format="TIFF", save_all=True, append_images=pages[1:])
            finally:
                for page_image in pages:
                    page_image.close()
            content = output.getvalue()
            path, content_hash = self.make_document(root, content, ".tiff")
            task = SimpleNamespace(document=SimpleNamespace(stored_path=str(path), content_hash=content_hash))
            preview = self.png_bytes((8, 8))
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.settings.upload_max_file_bytes", 4096),
                patch("app.api.routes_tasks.render_tiff_preview", return_value=(preview, 3)) as render,
            ):
                response = task_document_preview(91, page=3, user=SimpleNamespace(id=7), db=MagicMock())

            self.assertEqual(path.read_bytes(), content)

        render.assert_called_once_with(
            content,
            page_number=3,
            max_frames=unittest.mock.ANY,
            max_image_pixels=unittest.mock.ANY,
        )
        self.assertEqual(response.body, preview)
        self.assertEqual(response.media_type, "image/png")
        self.assertEqual(response.headers["content-disposition"], 'inline; filename="source-document-page.png"')
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(response.headers["x-document-page"], "3")
        self.assertEqual(response.headers["x-document-page-count"], "3")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["content-security-policy"], "default-src 'none'; sandbox")

    def test_tiff_preview_fails_fast_when_the_local_renderer_slot_is_busy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            path, content_hash = self.make_document(root, b"synthetic TIFF bytes", ".tif")
            task = SimpleNamespace(document=SimpleNamespace(stored_path=str(path), content_hash=content_hash))
            slots = MagicMock()
            slots.acquire.return_value = False
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.settings.upload_max_file_bytes", 4096),
                patch("app.api.routes_tasks.TIFF_PREVIEW_SLOTS", slots),
                patch("app.api.routes_tasks.render_tiff_preview") as render,
                self.assertRaises(HTTPException) as raised,
            ):
                task_document_preview(91, page=1, user=SimpleNamespace(id=7), db=MagicMock())

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.headers["Retry-After"], "2")
        render.assert_not_called()
        slots.release.assert_not_called()

    def test_image_preview_rejects_large_pixel_budgets_before_decode(self) -> None:
        oversized = self.png_bytes((4000, 4000))
        self.assertFalse(image_within_inline_preview_limit(oversized, "image/png"))
        self.assertTrue(image_within_inline_preview_limit(self.png_bytes((100, 100)), "image/png"))
        self.assertFalse(image_within_inline_preview_limit(oversized, "image/jpeg"))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            path, content_hash = self.make_document(root, oversized, suffix=".png")
            task = SimpleNamespace(
                document=SimpleNamespace(stored_path=str(path), content_hash=content_hash),
            )
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.settings.upload_max_file_bytes", 1_000_000),
                self.assertRaises(HTTPException) as raised,
            ):
                task_document_preview(91, SimpleNamespace(id=7), MagicMock())
        self.assertEqual(raised.exception.status_code, 415)
        self.assertIn("12 Мп", raised.exception.detail)

    def test_unsupported_inline_type_and_corrupt_file_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            content = b"synthetic image bytes"
            path, content_hash = self.make_document(root, content, suffix=".gif")
            task = SimpleNamespace(document=SimpleNamespace(stored_path=str(path), content_hash=content_hash))
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.settings.upload_max_file_bytes", 4096),
                self.assertRaises(HTTPException) as raised,
            ):
                task_document_preview(91, SimpleNamespace(id=7), MagicMock())
        self.assertEqual(raised.exception.status_code, 415)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            path, content_hash = self.make_document(root, b"original", suffix=".png")
            path.write_bytes(b"tampered")
            path.chmod(0o600)
            task = SimpleNamespace(document=SimpleNamespace(stored_path=str(path), content_hash=content_hash))
            with (
                patch("app.api.routes_tasks._require_task", return_value=task),
                patch("app.api.routes_tasks.settings.upload_dir", root),
                patch("app.api.routes_tasks.settings.upload_max_file_bytes", 4096),
                self.assertRaises(HTTPException) as raised,
            ):
                task_document_preview(91, SimpleNamespace(id=7), MagicMock())
            self.assertEqual(raised.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
