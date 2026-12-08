import errno
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from sro_robot.core import ocr, photo_rescan
from sro_robot.core.models import DebtorCard, Field
from sro_robot.core.office_photo import (
    _page_event_detail, _recover_pre_docket_photo_date, _recover_spread_date, _wide_left_event, recover_office_photo,
)
from sro_robot.research.review_schema import SPREAD_RESCAN_PROTOCOL


CASE = 'А99-4321/2099'
HEARING = (
    'Арбитражный суд Учебной области\nОПРЕДЕЛЕНИЕ\n'
    f'Дело № {CASE}\n5 мая 2099 г.\nДело о банкротстве.\nОПРЕДЕЛИЛ:\n'
    'Назначить судебное заседание на 21.06.2099.\n'
)
CANCELLATION = HEARING + 'Назначенное судебное заседание отменить.\n'
DIFFERENT_HEARING = HEARING.replace('21.06.2099', '22.06.2099')
CONTINUATION = 'Копию определения направить лицам, участвующим в деле.\n'
SWIFT = Path('/usr/bin/swift')
CYRILLIC_FONT = Path('/System/Library/Fonts/Supplemental/Arial.ttf')


def spread(left):
    return (1800, 1000), 900, [left, [CONTINUATION, CONTINUATION]]


class OfficePhotoEventTests(unittest.TestCase):
    def test_native_vision_command_requires_a_private_executable_for_the_current_build(self):
        fallback = (str(SWIFT), str(photo_rescan._VISION_SWIFT))
        with tempfile.TemporaryDirectory() as tmp, patch.object(photo_rescan.sys, "platform", "darwin"):
            directory = Path(tmp) / "vision"
            directory.mkdir(mode=0o700)
            binary = directory / "current"
            previous = binary.with_name("previous")
            previous.touch(mode=0o700)
            with (
                patch.object(photo_rescan, "vision_binary_path", return_value=binary),
                patch.dict(os.environ, {"SRO_APPOINTMENT_VISION_NATIVE": "1"}),
            ):
                self.assertEqual(photo_rescan._vision_command(), fallback)
                binary.touch(mode=0o700)
                self.assertEqual(photo_rescan._vision_command(), (str(binary),))
                with patch.dict(os.environ, {"SRO_APPOINTMENT_VISION_NATIVE": "0"}):
                    self.assertEqual(photo_rescan._vision_command(), fallback)
                binary.chmod(0o755)
                self.assertEqual(photo_rescan._vision_command(), fallback)
                binary.chmod(0o700)
                Path(tmp).chmod(0o775)
                self.assertEqual(photo_rescan._vision_command(), fallback)

    def test_native_vision_falls_back_only_when_the_executable_cannot_launch(self):
        command = ("/synthetic/compiled-vision",)
        path = Path("/synthetic/photo.png")
        budget = ocr.OcrBudget()
        for code in (errno.ENOENT, errno.ENOEXEC, getattr(errno, "EBADMACHO", 88)):
            with patch.object(photo_rescan.subprocess, "run", side_effect=[
                OSError(code, os.strerror(code)), SimpleNamespace(stdout="synthetic result"),
            ]) as run:
                self.assertEqual(photo_rescan._read_vision(command, "text", (path,), budget, "caption"), "synthetic result")
            self.assertEqual(run.call_args.args[0], [str(SWIFT), str(photo_rescan._VISION_SWIFT), "text", str(path)])
        for error in (subprocess.TimeoutExpired(command, 12), subprocess.CalledProcessError(1, command)):
            with patch.object(photo_rescan.subprocess, "run", side_effect=error) as run:
                with self.assertRaises(type(error)):
                    photo_rescan._read_vision(command, "text", (path,), budget, "caption")
            run.assert_called_once()

    def test_selected_vision_helper_can_disappear_before_the_filing_header_read(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            Image.new("RGB", (200, 300)) as page,
            patch.object(photo_rescan.sys, "platform", "darwin"),
            patch.object(photo_rescan, "_vision_command", return_value=(str(Path(tmp) / "missing"),)),
            patch.object(photo_rescan.subprocess, "run", side_effect=[
                FileNotFoundError(errno.ENOENT, "synthetic no executable"), SimpleNamespace(stdout="synthetic header\f"),
            ]) as run,
        ):
            result = photo_rescan._filing_header(page, ocr.OcrBudget(), tmp)
        self.assertEqual(result, ["synthetic header"])
        self.assertEqual(run.call_count, 2)

    def test_spread_corroborates_worn_caption_without_qualifying_a_second_act(self):
        wrong_case = CASE.replace("4321", "4327")
        left = HEARING.replace("Дело о банкротстве.", "рассмотрев заявление о банкротстве,")
        read_again = left + CONTINUATION
        old_date = "08.05.2099"
        dated_act = left.replace("5 мая 2099", "8 мая 2099")
        for label, primary, pages, event, expected in (
            ("same case with warned date", [left], spread([left, read_again]), {}, "05.05.2099"),
            ("undated hearing", [left.replace(" на 21.06.2099", "")],
             spread([left, read_again]), {}, "05.05.2099"),
            ("different docket in full reading", [left, left.replace(CASE, wrong_case)],
             spread([left, read_again]), {}, old_date),
            ("left readings disagree", [left], spread([left, dated_act]), {}, old_date),
            ("primary prints another issue date", [dated_act], spread([left, read_again]), {}, old_date),
            ("date bound to the existing proposal", [left], spread([left, read_again]),
             {"doc_date": {"value": old_date}}, old_date),
            ("schedule predates the new caption date", [left], spread([left, read_again]),
             {"hearing_date": {"value": "01.05.2099"}}, old_date),
            ("printed schedule predates the recovered date", [left.replace("21.06.2099", "01.05.2099")],
             spread([left, read_again]), {}, old_date),
            ("alternative dates include an earlier schedule", [left.replace("21.06.2099", "01.05.2099 или 21.06.2099")],
             spread([left, read_again]), {}, old_date),
            ("separate clauses include an earlier schedule", [left + "Назначить судебное заседание на 01.05.2099."],
             spread([left, read_again]), {}, old_date),
            ("earlier standalone postponement date", [left.replace("Назначить", "Отложить").replace("21.06.2099", "01.05.2099")],
             spread([left, read_again]), {}, old_date),
            ("quoted act", [left], spread(['Представитель приложил копию: «\n' + left + '»'] * 2), {}, old_date),
            ("printed filing deadline", [left],
             spread([left.replace("5 мая 2099 г.", "5 мая 2099 срок подачи истёк.")] * 2), {}, old_date),
        ):
            with self.subTest(label=label):
                card = DebtorCard(case_number=Field(CASE, .65), doc_date=Field(old_date, .65, "ocr", "Проверьте дату"),
                                  appointment_evidence={"fields": event} if event else None)
                _recover_spread_date(card, primary, pages)
                self.assertEqual(card.case_number.value, CASE)
                self.assertEqual(card.doc_date.value, expected)
                self.assertTrue(card.doc_date.warning)
                if expected != old_date:
                    self.assertEqual(card.doc_date.source_excerpt, "5 мая 2099")
                    self.assertIsNone(card.doc_date.source_start)
        for right in (left.replace(CASE, wrong_case), wrong_case, "Дело № А99-4327/99", "Дело\n№ 99-4327/2099"):
            card = DebtorCard(case_number=Field(CASE, .65), doc_date=Field(old_date, .65, "ocr", "Проверьте дату"))
            _recover_spread_date(card, [left], (None, None, [[left, read_again], [right, right]]))
            self.assertEqual(card.doc_date.value, old_date)

    def test_qualified_photo_caption_replaces_only_a_tentative_pre_case_date(self):
        evidence = {
            "source": "appointment-photo:v1",
            "fields": {
                "case_number": {"value": CASE},
                "doc_date": {"value": "05.05.2099", "source": "appointment:photo-page", "source_page": 1,
                             "source_excerpt": "5 мая 2099", "source_variant": 0, "source_start": 75, "source_end": 86},
            },
        }
        tentative = Field("20.06.1980", .62, "ocr", "Проверьте дату")
        for original, event, expected in (
            (tentative, evidence, "05.05.2099"),
            (Field("20.06.1980", .9, "ocr"), evidence, "20.06.1980"),
            (Field("20.06.2099", .62, "ocr", "Проверьте дату"), evidence, "20.06.2099"),
            (tentative, {**evidence, "source": "generic"}, "20.06.1980"),
            (tentative, {**evidence, "fields": {**evidence["fields"],
                                               "case_number": {"value": "А99-9876/2099"}}}, "20.06.1980"),
            (tentative, {**evidence, "fields": {**evidence["fields"],
                                               "doc_date": {**evidence["fields"]["doc_date"], "source_page": 2}}},
             "20.06.1980"),
            (tentative, {**evidence, "fields": {**evidence["fields"],
                                               "hearing_date": {"value": "04.05.2099"}}},
             "20.06.1980"),
        ):
            with self.subTest(original=original.value, event=event):
                card = DebtorCard(case_number=Field(CASE, .9), doc_date=original)
                _recover_pre_docket_photo_date(card, event)
                self.assertEqual(card.doc_date.value, expected)
                if expected == "05.05.2099":
                    self.assertTrue(card.doc_date.warning)
                    self.assertEqual(card.doc_date.source_excerpt, "5 мая 2099")
                    self.assertIsNone(card.doc_date.source_start)
                    self.assertIsNone(card.doc_date.source_variant)

    def test_detail_does_not_combine_a_caption_date_after_the_hearing(self):
        reading = HEARING.replace("5 мая 2099 г.\n", "")
        layout = spread([reading, reading])
        card = DebtorCard(case_number=Field(CASE, .9))
        proof = {"doc_date": {"value": "05.07.2099", "source": "appointment:photo-date", "source_page": 1}}
        with patch("sro_robot.core.office_photo.read_event_detail", return_value=proof):
            self.assertIsNone(_page_event_detail(Path("synthetic.png"), card, [reading], {}, layout,
                                                 ocr.OcrBudget(), 12_000_000))

    def test_detail_rejects_cancellation_or_different_hearing_in_full_frame(self):
        card = DebtorCard(case_number=Field(CASE, .9))
        layout = spread([HEARING, HEARING])
        with patch('sro_robot.core.office_photo.read_event_detail', return_value={}) as detail:
            proposal = _page_event_detail(Path('synthetic.png'), card, [HEARING], {}, layout,
                                          ocr.OcrBudget(), 12_000_000)
            self.assertEqual(proposal['fields']['hearing_date']['value'], '21.06.2099')
            detail.reset_mock()
            self.assertIsNone(_page_event_detail(Path('synthetic.png'), card, [CANCELLATION], {}, layout,
                                                 ocr.OcrBudget(), 12_000_000))
            detail.assert_not_called()
            self.assertIsNone(_page_event_detail(Path('synthetic.png'), card, [DIFFERENT_HEARING], {}, layout,
                                                 ocr.OcrBudget(), 12_000_000))

    def test_wide_event_rejects_cancellation_or_different_hearing_on_original_left(self):
        wide = {'wide_rescan': {'left_inset': 240, 'readings': spread([HEARING, HEARING])[2]}}
        proposal, _ = _wide_left_event(spread([HEARING, HEARING]), wide)
        hearing = proposal['fields']['hearing_date']
        self.assertEqual(hearing['value'], '21.06.2099')
        self.assertEqual(hearing['source'], 'appointment:spread-rescan')
        self.assertEqual(hearing['left_inset'], 240)
        self.assertEqual(hearing['source_excerpt'], '21.06.2099')
        for conflict in (CANCELLATION, DIFFERENT_HEARING):
            with self.subTest(case='cancellation' if conflict == CANCELLATION else 'different hearing'):
                self.assertIsNone(_wide_left_event(spread([HEARING, conflict]), wide))

    def test_linked_spread_does_not_override_full_frame_event_conflict(self):
        right = CASE + '\n' + CONTINUATION
        proof = {
            'protocol': SPREAD_RESCAN_PROTOCOL,
            'engine': 'macOS Vision',
            'platform': 'test',
            'size': [1800, 1000],
            'completed_reads': 5,
            'pages': [{'x': [0, 900], 'readings': [HEARING, HEARING]},
                      {'x': [900, 1800], 'readings': [right, right]}],
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch('sro_robot.core.office_photo.capture_appointment_party', return_value=proof),
            patch('sro_robot.core.office_photo._left_page_readings', return_value=[]),
            patch('sro_robot.core.office_photo.read_event_detail', return_value={}),
        ):
            photo = Path(directory) / 'synthetic.png'
            photo.write_bytes(b'synthetic photo bytes')
            for reading, should_offer in ((HEARING, True), (CANCELLATION, False), (DIFFERENT_HEARING, False)):
                card = DebtorCard(case_number=Field(CASE, .9))
                recovered = recover_office_photo(photo, card, [reading], ocr.OcrBudget(), 12_000_000, [])
                evidence = (recovered.appointment_evidence or {}).get('fields', {})
                self.assertEqual('hearing_date' in evidence, should_offer)

    def test_date_detail_requires_one_valid_crop_and_agreeing_literal_reads(self):
        row = '0.10 0.20 0.40 0.25'
        cases = (
            ('agreeing', row, ['5 мая 2099 г.', '5 мая 2099 г.'], True),
            ('disagreement', row, ['5 мая 2099 г.', '6 мая 2099 г.'], False),
            ('prose in crop', row, ['Назначено на 5 мая 2099 г.'] * 2, False),
            ('ambiguous crop', row + '\n0.10 0.32 0.40 0.36', [], False),
            ('missing crop', '', [], False),
            ('out of bounds crop', '0.10 0.20 1.10 0.25', [], False),
        )
        for label, rows, readings, expected in cases:
            with (
                self.subTest(label=label),
                patch.object(ocr, 'oriented_photo_page', return_value=Image.new('RGB', (600, 800))),
                patch.object(photo_rescan.subprocess, 'run', return_value=SimpleNamespace(stdout=rows)),
                patch.object(ocr, '_tesseract', side_effect=readings) as tesseract,
            ):
                detail = photo_rescan.read_event_detail(Path('synthetic.png'), ocr.OcrBudget(),
                                                       12_000_000, 420, 50, hearing_needed=False,
                                                       party_needed=False)
                self.assertEqual(tesseract.call_count, len(readings))
                if expected:
                    date = detail['doc_date']
                    self.assertEqual(date['value'], '05.05.2099')
                    self.assertEqual(date['source'], 'appointment:photo-date')
                    self.assertEqual(date['left_inset'], 50)
                    self.assertEqual(date['source_excerpt'][date['source_start']:date['source_end']],
                                     '5 мая 2099')
                else:
                    self.assertNotIn('doc_date', detail)

    @unittest.skipUnless(sys.platform == 'darwin' and SWIFT.is_file() and CYRILLIC_FONT.is_file(),
                         'Apple Vision and a Cyrillic system font are required')
    def test_vision_selects_only_the_date_above_a_detected_body_clause(self):
        script = Path(photo_rescan.__file__).with_name('appointment_vision.swift')
        font = ImageFont.truetype(str(CYRILLIC_FONT), 36)
        with tempfile.TemporaryDirectory() as directory:
            page = Path(directory) / 'synthetic.png'
            for label, include_body, include_other_case in (
                ('unique caption', True, False), ('body missing', False, False),
                ('multiple dockets', True, True),
            ):
                with self.subTest(label=label), Image.new('RGB', (1100, 1300), 'white') as image:
                    draw = ImageDraw.Draw(image)
                    draw.text((90, 120), 'ОПРЕДЕЛЕНИЕ', fill='black', font=font)
                    draw.text((550, 240), f'Дело № {CASE}', fill='black', font=font)
                    draw.text((90, 260), '5 мая 2099 г.', fill='black', font=font)
                    if include_body:
                        draw.text((90, 320), 'Судья Учебного суда', fill='black', font=font)
                    draw.text((90, 365), '7 мая 2099 г.', fill='black', font=font)
                    if include_other_case:
                        draw.text((550, 185), 'Дело № А99-8888/2099', fill='black', font=font)
                    image.save(page)
                    result = subprocess.run([str(SWIFT), str(script), 'caption-date', str(page)],
                                            capture_output=True, check=True, text=True, timeout=30)
                    rows = result.stdout.splitlines()
                    if include_body and not include_other_case:
                        self.assertEqual(len(rows), 1)
                        coordinates = [float(value) for value in rows[0].split()]
                        self.assertEqual(len(coordinates), 4)
                        self.assertGreater(coordinates[1], .19)
                        self.assertLess(coordinates[3], .25)
                    else:
                        self.assertEqual(rows, [])
