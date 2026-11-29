"""Real, small synthetic OCR equivalence on the installed system libraries.

CI installs Tesseract/rus and DejaVu. No original samples or application services
are used; unsupported local tool/font installations skip this integration check.
"""
from pathlib import Path
import csv
from io import StringIO
import shutil
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont, ImageCms
import pytesseract

from sro_robot.core import ocr
from sro_robot.core.appointment_extract import extract_appointment_fields


class ScratchTransportIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which(pytesseract.pytesseract.tesseract_cmd):
            raise unittest.SkipTest("Tesseract is not installed")
        if "rus" not in pytesseract.get_languages():
            raise unittest.SkipTest("Russian Tesseract model is not installed")
        fonts = (
            Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        )
        font = next((path for path in fonts if path.is_file()), None)
        if font is None:
            raise unittest.SkipTest("A local Cyrillic test font is unavailable")
        cls.font = ImageFont.truetype(str(font), 40)

    def test_real_ocr_reads_appointment_fields_after_large_photo_rotation(self):
        text = (
            "Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n"
            "Дело № А99-4321/2099\n5 мая 2099 года\n"
            "Должник: Примерова Елена Максовна.\n"
            "Рассмотрев дело о признании гражданина банкротом,\nсуд установил:\n"
            "Заявление поступило в арбитражный суд.\n"
            "Представленные документы подтверждают обращение.\n"
            "Обстоятельства обращения подлежат проверке.\n"
            "Суд оценивает документы в судебном заседании.\n"
            "ОПРЕДЕЛИЛ:\nПринять заявление к производству.\n"
            "Назначить судебное заседание на 21.06.2099 в 09:20.\n"
            "Направить определения участникам дела.\nСудья: Макетова М. Л."
        )
        expected = {"case_number": "А99-4321/2099", "doc_date": "05.05.2099",
                    "debtor_name": "Примерова Елена Максовна", "hearing_date": "21.06.2099"}
        with tempfile.TemporaryDirectory(prefix="sro-synthetic-tilt-") as directory:
            with Image.new("L", (1600, 1800), 255) as page:
                ImageDraw.Draw(page).multiline_text((100, 100), text, font=self.font, fill=0, spacing=28)
                for tilt in (-42, 58):
                    with self.subTest(tilt=tilt), page.rotate(tilt, expand=True, fillcolor=255) as photo:
                        path = Path(directory) / "photo.png"
                        photo.save(path)
                        budget = ocr.OcrBudget(deadline_seconds=30, tesseract_timeout_seconds=12)
                        fields = extract_appointment_fields(ocr.recognize(path, budget=budget))
                        self.assertIn("photo_skew", budget.recovery_reasons)
                        self.assertEqual({key: fields.get(key, {}).get("value") for key in expected}, expected)

    def test_text_tsv_and_coordinates_match_png_for_gray_color_and_transparency(self):
        for mode, transparency in (("L", None), ("RGB", None), ("L", 0), ("RGB", (255, 0, 0))):
            with self.subTest(mode=mode, transparency=transparency):
                image = Image.new(mode, (1100, 280), "white")
                ImageDraw.Draw(image).multiline_text(
                    (30, 20), "СИНТЕТИЧЕСКИЙ АКТ\nДело А99-12345/2099\nИНН 772881234508",
                    font=self.font, fill="black", spacing=12,
                )
                if mode == "RGB":
                    image.info["icc_profile"] = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
                if transparency is not None:
                    image.info["transparency"] = transparency
                try:
                    with tempfile.TemporaryDirectory(prefix="sro-synthetic-ocr-") as directory:
                        root = Path(directory)
                        reference = root / "reference.png"
                        image.save(reference, format="PNG", compress_level=0)
                        output = str(root / "expected")
                        invoke = pytesseract.pytesseract.run_tesseract
                        invoke(str(reference), output, "txt tsv", "rus",
                               config="--psm 6 -c tessedit_create_tsv=1", timeout=10)
                        expected = tuple(pytesseract.pytesseract._read_output(output + suffix, False)
                                         for suffix in (".txt", ".tsv"))
                        formats = []
                        def checked_input(input_filename, *args, **kwargs):
                            with Image.open(input_filename) as encoded:
                                formats.append(encoded.format)
                            return invoke(input_filename, *args, **kwargs)
                        with patch.object(pytesseract.pytesseract, "run_tesseract", side_effect=checked_input):
                            actual = ocr._tesseract_with_source(image, "--psm 6", None)
                        self.assertEqual(actual, expected)
                        self.assertEqual(formats, ["BMP" if transparency is None else "PNG"])
                        if transparency is None:
                            # Liveness, not a cross-font/model accuracy promise.
                            # Exact PNG/BMP text and TSV equality above remains
                            # the transport contract, including every digit.
                            self.assertTrue(expected[0].strip())
                            words = csv.DictReader(StringIO(expected[1]), delimiter="\t")
                            self.assertTrue(any(row.get("level") == "5" and (row.get("text") or "").strip()
                                                for row in words))
                finally:
                    image.close()


if __name__ == "__main__":
    unittest.main()
