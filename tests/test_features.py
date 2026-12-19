"""Тесты новых возможностей: фильтры отбора, визуальный анализ, счётчики, OCR.

Запуск вместе со всеми тестами:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import csv
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from PIL import Image, ImageDraw, ImageEnhance, ImageFont  # noqa: E402

from photosort import core, docscan, metadata, ocr, visual  # noqa: E402
from photosort.core import (  # noqa: E402
    CAT_DOC,
    CAT_DUP,
    CAT_LOW,
    CAT_METER,
    CAT_PHOTO,
    CAT_RECEIPT,
    CAT_SHOT,
    CAT_SIMILAR,
    DOC_DIR,
    JOURNAL_DIR,
    LOW_DIR,
    METER_DIR,
    METER_REGISTRY_NAME,
    Options,
)
from test_core import (  # noqa: E402
    BaseCase,
    make_jpeg,
    make_mp4,
    make_png,
    textured_image,
)


def save_jpeg(path: Path, image, dt: str = "2024:05:17 12:30:00",
              make: str | None = "TestCam", model: str | None = "Model X") -> Path:
    """Сохраняет готовое изображение в JPEG с EXIF камеры и датой."""
    exif = image.getexif()
    if make:
        exif[271] = make
    if model:
        exif[272] = model
    if dt:
        ifd = exif.get_ifd(0x8769)
        ifd[36867] = dt
        ifd[36868] = dt
    path.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(path, "JPEG", exif=exif, quality=92)
    return path


# Тексты для проверки классификации (по мотивам реальных снимков).
EL_TEXT = ("Показания счетчика электроэнергии кВт·ч день: 12345 ночь: 06789 "
           "тариф Т1 дата 17.05.2024")
WATER_TEXT = ("Показания счетчика холодной воды ХВС Т1: 00123 м3 "
              "ГВС Т2: 00456 м3 дата 17.05.2024")
GAS_TEXT = "Счётчик газа показания 00234 м3"
ANNOUNCE_TEXT = ("УВАЖАЕМЫЕ ЖИЛЬЦЫ ! с 8:00 02.06.2025 г. до 17.00 06.06.2025 г. "
                 "будет прекращена подача горячей воды, в связи с техническим "
                 "обслуживанием теплотрассы. Правление ТСЖ «Уютный дом»")
# Похожий на реальный мусор OCR с приборной панели (не счётчик и не документ).
GAUGE_TEXT = ("мпа мпа мпа мпа TlSA_1Q01 Меню 19 з 1 пс 'р е “ ' 1 50 п гл мпа "
              "-70,31 ис а Р! пап 2.44 МПа пдо 4 ш.7ГЈ НПа TISA. Под_з_ 2.3.91 ес "
              "10 1107 41 7 рт 1190 1 2.44 мпа 1190 З Р-1ЧОЗД ТЕА 1101 1 20,вв ес Tt")
DOC_TEXT = ("Договор оказания коммунальных услуг между собственником жилого "
            "помещения и управляющей компанией города")


# ---------------------------------------------------------------------------
# Фильтры отбора
# ---------------------------------------------------------------------------

class FilterTests(BaseCase):
    def test_parse_filter_date(self):
        self.assertEqual(core.parse_filter_date("17.05.2024"), date(2024, 5, 17))
        self.assertEqual(core.parse_filter_date("2024-05-17"), date(2024, 5, 17))
        self.assertEqual(core.parse_filter_date(" 17.05.2024 "), date(2024, 5, 17))
        self.assertIsNone(core.parse_filter_date(""))
        self.assertIsNone(core.parse_filter_date(None))
        for bad in ("32.13.2024", "2024/13/01", "не дата", "17 мая"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    core.parse_filter_date(bad)

    def test_date_filter_inclusive(self):
        make_jpeg(self.src / "may.jpg", dt="2024:05:17 12:30:00")
        make_jpeg(self.src / "june.jpg", dt="2024:06:01 10:00:00")
        make_jpeg(self.src / "old.jpg", dt="2023:05:17 10:00:00")
        plan = self.plan(date_from="17.05.2024", date_to="2024-05-17")
        items = self.by_rel(plan)
        self.assertEqual(set(items), {"may.jpg"})
        self.assertEqual(items["may.jpg"].category, CAT_PHOTO)
        self.assertEqual(plan.filtered_out, 2)
        self.assertEqual(plan.filter_reasons.get("вне периода дат"), 2)
        self.assertEqual(plan.counts()[CAT_PHOTO], 1)

        report = core.build_report(plan)
        self.assertIn("Фильтры отбора:", report)
        self.assertIn("Отфильтровано при отборе: 2", report)
        self.assertIn("вне периода дат: 2", report)

        plan_to = self.plan(date_to="31.12.2023")
        self.assertEqual(set(self.by_rel(plan_to)), {"old.jpg"})
        plan_from = self.plan(date_from="2024-05-18")
        self.assertEqual(set(self.by_rel(plan_from)), {"june.jpg"})

    def test_size_filter(self):
        first = make_jpeg(self.src / "small1.jpg")
        make_jpeg(self.src / "small2.jpg", color=(130, 150, 170))
        half_mb = first.stat().st_size / (1024 * 1024) / 2

        plan_max = self.plan(max_size_mb=half_mb)
        self.assertEqual(len(plan_max.items), 0)
        self.assertEqual(plan_max.filtered_out, 2)
        self.assertEqual(plan_max.filter_reasons.get("больше максимального размера"), 2)

        plan_min = self.plan(min_size_mb=half_mb)
        self.assertEqual(len(plan_min.items), 2)
        self.assertEqual(plan_min.filtered_out, 0)

        plan_mid = self.plan(min_size_mb=half_mb, max_size_mb=half_mb * 100)
        self.assertEqual(len(plan_mid.items), 2)

    def test_camera_filter(self):
        make_jpeg(self.src / "cam1.jpg", make="Samsung", model="Galaxy S21")
        make_jpeg(self.src / "cam2.jpg", make="Canon", model="EOS")
        make_jpeg(self.src / "nocam.jpg", make=None, model=None, dt=None)
        plan = self.plan(camera_filter="samsung, iphone")
        self.assertEqual(set(self.by_rel(plan)), {"cam1.jpg"})
        self.assertEqual(plan.filter_reasons.get("не подходит камера"), 2)
        plan2 = self.plan(camera_filter="Canon")
        self.assertEqual(set(self.by_rel(plan2)), {"cam2.jpg"})
        self.assertNotIn("nocam.jpg", self.by_rel(plan2))
        plan3 = self.plan(camera_filter="Samsung,Canon")
        self.assertEqual(set(self.by_rel(plan3)), {"cam1.jpg", "cam2.jpg"})

    def test_name_include_and_exclude(self):
        make_jpeg(self.src / "Отпуск_море.jpg")
        make_jpeg(self.src / "Работа_отчёт.jpg")
        make_jpeg(self.src / "sub" / "Море_зимой.jpg")
        plan = self.plan(name_filter="отпуск, море")
        self.assertEqual(set(self.by_rel(plan)), {"Отпуск_море.jpg", "sub/Море_зимой.jpg"})
        self.assertEqual(plan.filter_reasons.get("не подходит имя или папка"), 1)

        plan2 = self.plan(exclude_filter="РАБОТА")
        self.assertEqual(set(self.by_rel(plan2)), {"Отпуск_море.jpg", "sub/Море_зимой.jpg"})
        self.assertEqual(plan2.filter_reasons.get("исключено по имени"), 1)

        # Путь (папка) тоже участвует в проверке.
        plan3 = self.plan(name_filter="sub")
        self.assertEqual(set(self.by_rel(plan3)), {"sub/Море_зимой.jpg"})

    def test_type_filters(self):
        make_jpeg(self.src / "photo.jpg")
        make_png(self.src / "Screenshot_2024-06-01_10-20-30.png")
        make_mp4(self.src / "clip.mp4", datetime(2024, 5, 17, 12, 0, 0))
        (self.src / "raw.cr2").write_bytes(b"rawdata" * 10)

        plan = self.plan(include_photos=False, include_raw=False,
                         include_videos=False, include_screenshots=False)
        self.assertEqual(len(plan.items), 0)
        self.assertEqual(plan.filtered_out, 4)
        self.assertEqual(plan.filter_reasons.get("фото не включены"), 1)
        self.assertEqual(plan.filter_reasons.get("скриншоты не включены"), 1)
        self.assertEqual(plan.filter_reasons.get("видео не включены"), 1)
        self.assertEqual(plan.filter_reasons.get("RAW не включены"), 1)

        only_shots = self.plan(include_photos=False, include_raw=False,
                               include_videos=False, include_screenshots=True)
        self.assertEqual(set(self.by_rel(only_shots)),
                         {"Screenshot_2024-06-01_10-20-30.png"})

        only_raw = self.plan(include_photos=False, include_raw=True,
                             include_videos=False, include_screenshots=False)
        self.assertEqual(set(self.by_rel(only_raw)), {"raw.cr2"})
        self.assertEqual(only_raw.counts()[CAT_PHOTO], 1)

    def test_filters_applied_before_duplicates(self):
        make_jpeg(self.src / "a_keep.jpg")
        shutil.copy2(self.src / "a_keep.jpg", self.src / "z_skip.jpg")

        plan = self.plan(exclude_filter="z_skip")
        self.assertEqual(set(self.by_rel(plan)), {"a_keep.jpg"})
        self.assertEqual(plan.counts()[CAT_DUP], 0)
        self.assertEqual(plan.filtered_out, 1)

        # Исключён первый по алфавиту — оставшийся файл не становится дубликатом.
        plan2 = self.plan(exclude_filter="a_keep")
        items2 = self.by_rel(plan2)
        self.assertEqual(set(items2), {"z_skip.jpg"})
        self.assertEqual(items2["z_skip.jpg"].category, CAT_PHOTO)
        self.assertEqual(plan2.counts()[CAT_DUP], 0)

    def test_invalid_filters_raise(self):
        make_jpeg(self.src / "a.jpg")
        with self.assertRaises(ValueError):
            self.plan(date_from="не дата")
        with self.assertRaises(ValueError):
            self.plan(date_from="01.06.2024", date_to="01.05.2024")
        with self.assertRaises(ValueError):
            self.plan(min_size_mb=-1)
        with self.assertRaises(ValueError):
            self.plan(min_size_mb=5, max_size_mb=1)

    def test_describe_filters(self):
        self.assertEqual(core.describe_filters(Options()), "")
        opts = Options(include_photos=False, date_from="2024-05-01",
                       date_to="31.05.2024", min_size_mb=1, max_size_mb=10,
                       camera_filter="Samsung", name_filter="отпуск",
                       exclude_filter="tmp")
        text = core.describe_filters(opts)
        for part in ("с 01.05.2024", "по 31.05.2024", "от 1 МБ", "до 10 МБ",
                     "Samsung", "отпуск", "tmp", "не включать: фото"):
            self.assertIn(part, text)


# ---------------------------------------------------------------------------
# Визуальный анализ: качество снимков
# ---------------------------------------------------------------------------

class VisualQualityTests(BaseCase):
    def build_quality_source(self):
        save_jpeg(self.src / "dark.jpg", Image.new("RGB", (320, 240), (5, 5, 5)))
        save_jpeg(self.src / "white.jpg", Image.new("RGB", (320, 240), (250, 250, 250)))
        save_jpeg(self.src / "blank.jpg", Image.new("RGB", (320, 240), (128, 128, 128)))
        gradient = Image.linear_gradient("L").resize((320, 240)).convert("RGB")
        save_jpeg(self.src / "blurry.jpg", gradient)
        make_jpeg(self.src / "normal.jpg", color=(120, 140, 160))
        make_png(self.src / "Screenshot_2024-06-01_10-20-30.png", color=(5, 5, 5))

    def test_quality_functions(self):
        def kind_of(image):
            return visual.quality_issue(visual.features_from_image(image))[0]

        self.assertEqual(kind_of(Image.new("RGB", (320, 240), (5, 5, 5))), "dark")
        self.assertEqual(kind_of(Image.new("RGB", (320, 240), (250, 250, 250))), "overexposed")
        self.assertEqual(kind_of(Image.new("RGB", (320, 240), (128, 128, 128))), "blank")
        gradient = Image.linear_gradient("L").resize((320, 240)).convert("RGB")
        self.assertEqual(kind_of(gradient), "blurry")
        self.assertEqual(kind_of(textured_image()), "")

    def test_low_value_plan_and_folders(self):
        self.build_quality_source()
        plan = self.plan(visual_analysis=True, use_ocr=False)
        items = self.by_rel(plan)

        normal = items["normal.jpg"]
        self.assertEqual(normal.category, CAT_PHOTO)
        self.assertEqual(str(normal.dest_rel), r"2024\2024-05 Май\normal.jpg")
        self.assertIsNotNone(normal.visual)
        self.assertTrue(normal.visual.analyzed)
        self.assertEqual(normal.visual.low_kind, "")

        expected = {
            "dark.jpg": ("dark", "Тёмные"),
            "white.jpg": ("overexposed", "Засвеченные"),
            "blank.jpg": ("blank", "Однотонные"),
            "blurry.jpg": ("blurry", "Размытые"),
        }
        for name, (kind, folder) in expected.items():
            with self.subTest(name=name):
                it = items[name]
                self.assertEqual(it.category, CAT_LOW)
                self.assertIsNotNone(it.visual)
                self.assertEqual(it.visual.low_kind, kind)
                self.assertTrue(it.reason)
                self.assertEqual(
                    str(it.dest_rel),
                    str(Path(LOW_DIR) / folder / "2024" / "2024-05 Май" / name),
                )

        # Скриншот анализируется для OCR/pHash, но качество не переводит его в
        # «Неважное»: тёмная тема и однотонные окна для скриншотов нормальны.
        shot = items["Screenshot_2024-06-01_10-20-30.png"]
        self.assertEqual(shot.category, CAT_SHOT)
        self.assertIsNotNone(shot.visual)
        self.assertEqual(shot.visual.low_kind, "")
        self.assertTrue(shot.visual.phash)
        self.assertEqual(plan.counts()[CAT_LOW], 4)
        self.assertEqual(plan.counts()[CAT_SHOT], 1)

        report = core.build_report(plan)
        self.assertIn("Неважное:", report)
        self.assertIn("Неважное\\Тёмные", report)

    def test_low_value_can_be_disabled(self):
        self.build_quality_source()
        plan = self.plan(visual_analysis=True, use_ocr=False, separate_low_value=False)
        items = self.by_rel(plan)
        for name in ("dark.jpg", "white.jpg", "blank.jpg", "blurry.jpg"):
            with self.subTest(name=name):
                self.assertEqual(items[name].category, CAT_PHOTO)
                self.assertIsNotNone(items[name].visual)
                self.assertEqual(str(items[name].dest_rel),
                                 str(Path("2024") / "2024-05 Май" / name))
        self.assertEqual(plan.counts()[CAT_LOW], 0)

        plan_off = self.plan(visual_analysis=False)
        self.assertEqual(plan_off.counts()[CAT_LOW], 0)
        self.assertIsNone(self.by_rel(plan_off)["dark.jpg"].visual)

    def test_blurry_file_is_low_only_when_enabled(self):
        # Полный проход по файлу: размытый градиент действительно попадает в «Неважное».
        gradient = Image.linear_gradient("L").resize((320, 240)).convert("RGB")
        save_jpeg(self.src / "gradient.jpg", gradient)
        plan = self.plan(visual_analysis=True, use_ocr=False)
        it = self.by_rel(plan)["gradient.jpg"]
        self.assertEqual(it.category, CAT_LOW)
        self.assertEqual(it.visual.low_kind, "blurry")


# ---------------------------------------------------------------------------
# Классификация текста: счётчики и документы (без OCR-движка)
# ---------------------------------------------------------------------------

class VisualUnitTests(unittest.TestCase):
    def test_meter_classification_texts(self):
        kind, score, readings, labels = visual.classify_meter(EL_TEXT)
        self.assertEqual(kind, "electricity")
        self.assertGreaterEqual(score, visual.METER_MIN_SCORE)
        self.assertIn("12345", readings)
        self.assertIn("06789", readings)
        self.assertNotIn("17.05.2024", readings)
        self.assertIn("кВт", labels)

        kind, _score, readings, _labels = visual.classify_meter(WATER_TEXT)
        self.assertEqual(kind, "water")
        self.assertEqual(readings[:2], ["00123", "00456"])

        kind, _score, readings, _labels = visual.classify_meter(GAS_TEXT)
        self.assertEqual(kind, "gas")
        self.assertIn("00234", readings)

    def test_meter_false_positives(self):
        # Объявление про отключение горячей воды — не показания счётчика.
        self.assertEqual(visual.classify_meter(ANNOUNCE_TEXT)[0], "")
        # Приборная панель с «МПа» — не счётчик.
        self.assertEqual(visual.classify_meter(GAUGE_TEXT)[0], "")
        # Договор с упоминанием электроэнергетики — не счётчик.
        self.assertEqual(visual.classify_meter(
            "согласие на обработку персональных данных в целях аттестации по "
            "вопросам промышленной безопасности и безопасности в сфере "
            "электроэнергетики, а также внесения сведений в единый портал"
        )[0], "")

    def test_meter_by_filename(self):
        kind, _score, readings, labels = visual.classify_meter("", "счетчик_воды_2024")
        self.assertEqual(kind, "water")
        self.assertEqual(readings, [])
        self.assertIn("имя файла", labels)
        self.assertEqual(visual.classify_meter("", "показания_электро_2024")[0], "electricity")
        self.assertEqual(visual.classify_meter("", "IMG_1234")[0], "")
        # Текст с явным электросчётчиком сильнее подсказки в имени файла.
        kind, _score, _readings, labels = visual.classify_meter(
            "Показания счетчика электроэнергии кВт 12345 тариф Т1", "счетчик_воды")
        self.assertEqual(kind, "electricity")
        self.assertNotIn("имя файла", labels)

    def test_readings_skip_dates_times_years(self):
        norm = visual.normalize_text(
            "дата 17.05.2024 время 08:30 показания 1990 2024 12345 12345678901 12 345")
        readings = visual.extract_readings(norm)
        self.assertIn("12345", readings)
        self.assertNotIn("1990", readings)
        self.assertNotIn("2024", readings)
        self.assertNotIn("12345678901", readings)
        self.assertNotIn("17.05.2024", readings)

    def test_document_classification(self):
        self.assertTrue(visual.classify_document(DOC_TEXT)[0])
        self.assertTrue(visual.classify_document(ANNOUNCE_TEXT)[0])
        # Мусорный текст приборной панели документом не считается.
        self.assertFalse(visual.classify_document(GAUGE_TEXT)[0])
        self.assertFalse(visual.classify_document("")[0])
        self.assertFalse(visual.classify_document("короткая надпись 123")[0])


# ---------------------------------------------------------------------------
# Полный конвейер с подменённым OCR: счётчики, документы, реестр показаний
# ---------------------------------------------------------------------------

class OcrPipelineTests(BaseCase):
    TEXTS = {
        "el.jpg": EL_TEXT,
        "water.jpg": WATER_TEXT,
        "doc.jpg": DOC_TEXT,
        "announce.jpg": ANNOUNCE_TEXT,
        "gauge.jpg": GAUGE_TEXT,
    }

    def build_source(self):
        make_jpeg(self.src / "el.jpg", dt="2024:05:17 12:30:00")
        make_jpeg(self.src / "water.jpg", dt="2024:06:02 09:15:00")
        make_jpeg(self.src / "doc.jpg", dt="2024:05:20 10:00:00")
        make_jpeg(self.src / "announce.jpg", dt="2024:06:01 20:12:00")
        make_jpeg(self.src / "gauge.jpg", dt="2024:07:01 11:18:00")

    def run_mocked(self, **kwargs):
        calls: list[str] = []

        def fake_recognize(path, max_side=1800):
            name = Path(path).name
            calls.append(name)
            return ocr.OcrResult(text=self.TEXTS.get(name, ""), engine="FakeOCR")

        options = Options(visual_analysis=True, use_ocr=True)
        for key, value in kwargs.items():
            setattr(options, key, value)
        with mock.patch.object(visual.ocr_mod, "available", return_value=True), \
                mock.patch.object(visual.ocr_mod, "recognize", side_effect=fake_recognize):
            plan = core.scan_and_plan(self.src, self.dst, options)
        return plan, calls

    def test_meter_and_document_plan(self):
        self.build_source()
        plan, calls = self.run_mocked()
        items = self.by_rel(plan)

        el = items["el.jpg"]
        self.assertEqual(el.category, CAT_METER)
        self.assertEqual(el.visual.meter_kind, "electricity")
        self.assertIn("12345", el.visual.readings)
        self.assertIn("06789", el.visual.readings)
        self.assertNotIn("17.05.2024", el.visual.readings)
        self.assertEqual(el.visual.ocr_engine, "FakeOCR")
        self.assertEqual(
            str(el.dest_rel),
            str(Path(METER_DIR) / "Электричество" / "2024" / "2024-05 Май" / "el.jpg"),
        )
        self.assertIn("электричество", el.reason)
        self.assertIn("12345", el.reason)

        water = items["water.jpg"]
        self.assertEqual(water.category, CAT_METER)
        self.assertEqual(water.visual.meter_kind, "water")
        self.assertEqual(water.visual.readings[:2], ["00123", "00456"])
        self.assertEqual(
            str(water.dest_rel),
            str(Path(METER_DIR) / "Вода" / "2024" / "2024-06 Июнь" / "water.jpg"),
        )

        doc = items["doc.jpg"]
        self.assertEqual(doc.category, CAT_DOC)
        self.assertEqual(
            str(doc.dest_rel),
            str(Path(DOC_DIR) / "2024" / "2024-05 Май" / "doc.jpg"),
        )
        self.assertEqual(doc.visual.ocr_text, DOC_TEXT)
        self.assertIn("распознан текст", doc.reason)

        # Объявление про горячую воду — не счётчик; длинный текст → документ.
        ann = items["announce.jpg"]
        self.assertNotEqual(ann.category, CAT_METER)
        self.assertFalse(ann.visual.is_meter)
        self.assertEqual(ann.category, CAT_DOC)

        # Приборная панель — не счётчик и не документ, обычное фото.
        gauge = items["gauge.jpg"]
        self.assertEqual(gauge.category, CAT_PHOTO)
        self.assertEqual(gauge.visual.ocr_text, GAUGE_TEXT)
        self.assertFalse(gauge.visual.is_meter)
        self.assertFalse(gauge.visual.is_document)
        self.assertEqual(str(gauge.dest_rel), r"2024\2024-07 Июль\gauge.jpg")

        counts = plan.counts()
        self.assertEqual(counts[CAT_METER], 2)
        self.assertEqual(counts[CAT_DOC], 2)
        self.assertEqual(counts[CAT_PHOTO], 1)
        self.assertEqual(set(calls), set(self.TEXTS))

        report = core.build_report(plan)
        self.assertIn("ПОКАЗАНИЯ СЧЁТЧИКОВ (2)", report)
        self.assertIn("Счётчики:      2", report)
        self.assertIn("Документы:     2", report)
        self.assertIn("визуальный анализ — да", report)
        self.assertIn("12345", report)

    def test_duplicates_not_analyzed_by_ocr(self):
        self.build_source()
        shutil.copy2(self.src / "el.jpg", self.src / "el_copy.jpg")
        plan, calls = self.run_mocked()
        items = self.by_rel(plan)
        self.assertEqual(items["el_copy.jpg"].category, CAT_DUP)
        self.assertNotIn("el_copy.jpg", calls)
        self.assertEqual(len(calls), 5)

    def test_without_ocr_and_documents_off(self):
        self.build_source()

        # OCR выключен пользователем: распознавание не вызывается.
        plan, calls = self.run_mocked(use_ocr=False)
        self.assertEqual(calls, [])
        self.assertEqual(plan.counts()[CAT_METER], 0)
        self.assertEqual(plan.counts()[CAT_DOC], 0)
        for name in self.TEXTS:
            self.assertEqual(self.by_rel(plan)[name].category, CAT_PHOTO, name)

        # При выключенном выделении документов OCR всё равно сохраняет текст
        # для поиска по плану, но категории документов/счётчиков не назначаются.
        plan2, calls2 = self.run_mocked(detect_documents=False)
        self.assertEqual(set(calls2), set(self.TEXTS))
        self.assertEqual(plan2.counts()[CAT_METER], 0)
        self.assertEqual(plan2.counts()[CAT_DOC], 0)
        for name in self.TEXTS:
            self.assertEqual(self.by_rel(plan2)[name].category, CAT_PHOTO, name)

    def test_meter_registry_csv_on_apply(self):
        self.build_source()
        plan, _calls = self.run_mocked()
        res = core.apply_plan(plan)
        self.assertEqual(res.errors, [])
        self.assertEqual(res.copied, 5)
        reg = self.dst / JOURNAL_DIR / METER_REGISTRY_NAME
        self.assertEqual(res.meter_registry_path, reg)
        self.assertTrue(reg.is_file())
        raw = reg.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))

        with open(reg, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f, delimiter=";"))
        self.assertEqual(rows[0], core.METER_CSV_HEADER)
        self.assertEqual(len(rows), 3)  # заголовок + 2 счётчика
        by_file = {row[4]: row for row in rows[1:]}
        el_rel = str(Path(METER_DIR) / "Электричество" / "2024" / "2024-05 Май" / "el.jpg")
        self.assertIn(el_rel, by_file)
        row = by_file[el_rel]
        self.assertEqual(row[1], "17.05.2024 12:30")
        self.assertEqual(row[2], "Электричество")
        self.assertIn("12345", row[3])
        self.assertIn("06789", row[3])
        self.assertEqual(row[5], str(self.src / "el.jpg"))
        self.assertIn("электроэнергии", row[6])
        files_in_registry = {row[4] for row in rows[1:]}
        self.assertTrue(all("Счётчики" in rel for rel in files_in_registry))

        # Повторное применение (без поиска дубликатов, чтобы файлы скопировались
        # с суффиксом «(1)») дописывает строки и не дублирует заголовок.
        plan2, _calls2 = self.run_mocked(detect_duplicates=False)
        res2 = core.apply_plan(plan2)
        self.assertEqual(res2.errors, [])
        self.assertEqual(res2.meter_registry_path, reg)
        with open(reg, encoding="utf-8-sig", newline="") as f:
            rows2 = list(csv.reader(f, delimiter=";"))
        self.assertEqual(len(rows2), 5)
        self.assertEqual(rows2[0], core.METER_CSV_HEADER)
        self.assertEqual(reg.read_bytes().count(b"\xef\xbb\xbf"), 1)

    def test_meter_registry_created_even_without_documents_flag_false(self):
        # Если счётчики не выделялись, реестр не создаётся.
        self.build_source()
        plan, _calls = self.run_mocked(detect_documents=False)
        res = core.apply_plan(plan)
        self.assertEqual(res.errors, [])
        self.assertIsNone(res.meter_registry_path)
        self.assertFalse((self.dst / JOURNAL_DIR / METER_REGISTRY_NAME).exists())


class FilenameMeterTests(BaseCase):
    def test_meter_by_filename_without_ocr(self):
        make_jpeg(self.src / "счётчик_воды_2024.jpg", dt="2024:05:17 12:30:00")
        make_jpeg(self.src / "IMG_0001.jpg", dt="2024:05:17 12:30:00")
        plan = self.plan(visual_analysis=True, use_ocr=False)
        items = self.by_rel(plan)
        meter = items["счётчик_воды_2024.jpg"]
        self.assertEqual(meter.category, CAT_METER)
        self.assertEqual(meter.visual.meter_kind, "water")
        self.assertIn("имя файла", meter.visual.meter_labels)
        self.assertEqual(
            str(meter.dest_rel),
            str(Path(METER_DIR) / "Вода" / "2024" / "2024-05 Май" / "счётчик_воды_2024.jpg"),
        )
        self.assertEqual(items["IMG_0001.jpg"].category, CAT_PHOTO)


# ---------------------------------------------------------------------------
# Версия 1.2: чеки, похожие кадры, поиск, история и подготовка документов
# ---------------------------------------------------------------------------

RECEIPT_TEXT = (
    "ООО «Ромашка»\nКассовый чек № 12\nКассир: Иванова\n"
    "Хлеб 100.00\nИТОГО 1234.56\nНаличные 2000.00\n"
    "Сдача 765.44\n17.05.2024 12:30"
)


class ReceiptAndSimilarTests(BaseCase):
    def test_receipt_fields_plan_folder_and_search(self):
        make_jpeg(self.src / "receipt.jpg", dt="2024:05:18 10:00:00")
        make_jpeg(self.src / "ordinary.jpg", color=(80, 140, 180))

        def fake_recognize(path):
            text = RECEIPT_TEXT if Path(path).name == "receipt.jpg" else ""
            return ocr.OcrResult(text=text, engine="FakeOCR")

        opts = Options(visual_analysis=True, use_ocr=True, find_similar=False)
        with mock.patch.object(visual.ocr_mod, "available", return_value=True), \
                mock.patch.object(visual.ocr_mod, "recognize", side_effect=fake_recognize):
            plan = core.scan_and_plan(self.src, self.dst, opts)

        receipt = self.by_rel(plan)["receipt.jpg"]
        self.assertEqual(receipt.category, CAT_RECEIPT)
        self.assertEqual(receipt.visual.receipt_total, "1234.56")
        self.assertEqual(receipt.visual.receipt_date, "17.05.2024")
        self.assertEqual(receipt.visual.receipt_shop, "ООО Ромашка")
        self.assertEqual(str(receipt.dest_rel),
                         str(Path("Чеки") / "2024" / "2024-05 Май" / "receipt.jpg"))
        self.assertEqual(core.search_plan(plan, "ромашка 1234"), [receipt])
        self.assertEqual(core.search_plan(plan, category=CAT_RECEIPT), [receipt])
        self.assertEqual(core.search_plan(plan, "не найдено"), [])
        self.assertIn("ЧЕКИ (1)", core.build_report(plan))

    def test_receipt_rejects_regular_document(self):
        text = ("Договор оказания услуг. Итоговая сумма к оплате 1200.00. "
                "Ответственный кассир подписывает настоящий акт выполненных работ.")
        self.assertFalse(visual.classify_receipt(text)[0])

    def test_phash_and_similar_category(self):
        base = textured_image((640, 480))
        save_jpeg(self.src / "best.jpg", base, dt="2024:05:20 09:00:00")
        save_jpeg(self.src / "similar.jpg",
                  ImageEnhance.Brightness(base).enhance(1.03),
                  dt="2024:05:20 09:05:00")
        plan = self.plan(visual_analysis=True, use_ocr=False, find_similar=True)
        items = self.by_rel(plan)
        categories = {items["best.jpg"].category, items["similar.jpg"].category}
        self.assertEqual(categories, {CAT_PHOTO, CAT_SIMILAR})
        similar = next(it for it in plan.items if it.category == CAT_SIMILAR)
        self.assertIn("pHash", similar.reason)
        self.assertTrue(str(similar.dest_rel).startswith("_Похожие"))
        self.assertLessEqual(
            visual.phash_distance(items["best.jpg"].visual.phash,
                                  items["similar.jpg"].visual.phash),
            core.SIMILAR_HASH_DISTANCE,
        )

        plan_off = self.plan(visual_analysis=True, use_ocr=False, find_similar=False)
        self.assertEqual(plan_off.counts()[CAT_SIMILAR], 0)
        self.assertEqual(plan_off.counts()[CAT_PHOTO], 2)


class MeterHistoryTests(BaseCase):
    def _write_registry(self, header, rows):
        path = self.dst / JOURNAL_DIR / METER_REGISTRY_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow(header)
            writer.writerows(rows)
        return path

    def test_history_load_months_deltas_and_address(self):
        self._write_registry(core.METER_CSV_HEADER, [
            ["01.05.2024 12:00:00", "01.05.2024 10:00", "Электричество", "100",
             "a.jpg", r"C:\Фото\a.jpg", "", "Квартира 42"],
            ["20.05.2024 12:00:00", "20.05.2024 10:00", "Электричество", "110",
             "b.jpg", r"C:\Фото\b.jpg", "", "Квартира 42"],
            ["01.06.2024 12:00:00", "01.06.2024 10:00", "Электричество", "135",
             "c.jpg", r"C:\Фото\c.jpg", "", "Квартира 42"],
            ["01.06.2024 12:00:00", "01.06.2024 10:00", "Вода", "00123, 00456",
             "w.jpg", r"C:\Фото\w.jpg", "", "Дом"],
        ])
        records = core.load_meter_history(self.dst)
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0].address, "Квартира 42")
        months = core.summarize_meter_history(records)
        electric = [m for m in months if m.kind == "Электричество"]
        self.assertEqual([(m.month, m.value, m.delta, m.count) for m in electric], [
            ("2024-05", 110.0, None, 2),
            ("2024-06", 135.0, 25.0, 1),
        ])
        summary = next(s for s in core.meter_summaries(records, months)
                       if s.address == "Квартира 42")
        self.assertEqual((summary.first_value, summary.last_value, summary.change),
                         (110.0, 135.0, 25.0))
        self.assertEqual(core.format_month("2024-05"), "Май 2024")
        self.assertEqual(core.format_number(25.5), "25,5")

    def test_legacy_registry_without_address(self):
        old_header = core.METER_CSV_HEADER[:7]
        self._write_registry(old_header, [[
            "01.05.2024 12:00:00", "01.05.2024 10:00", "Вода", "00123",
            "water.jpg", r"C:\Объекты\Дом 7\water.jpg", "текст",
        ]])
        records = core.load_meter_history(self.dst)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].address, "Дом 7")
        self.assertEqual(records[0].numbers, [123.0])


class DocumentPreparationTests(unittest.TestCase):
    def test_perspective_warp_and_rotation_variants(self):
        if not docscan.available():
            self.skipTest("Pillow/numpy недоступны")
        image = Image.new("RGB", (700, 500), (55, 75, 95))
        draw = ImageDraw.Draw(image)
        quad = [(100, 60), (610, 95), (570, 440), (130, 410)]
        draw.polygon(quad, fill=(245, 245, 238))
        for y in range(130, 380, 38):
            draw.line((165, y, 535, y + 10), fill=(25, 25, 25), width=7)
        found = docscan.find_document_quad(image)
        self.assertIsNotNone(found)
        warped = docscan.warp_quad(image, found)
        self.assertIsNotNone(warped)
        self.assertGreater(warped.width, warped.height)
        variants = docscan.ocr_variants(image)
        self.assertEqual(len(variants), 3)
        self.assertIn("180°", variants[1][0])
        self.assertEqual(variants[0][1].mode, "RGB")

        rotated = image.rotate(90, expand=True)
        rotated_variants = docscan.ocr_variants(rotated)
        self.assertEqual(len(rotated_variants), 3)
        self.assertTrue(all(max(im.size) <= docscan.DOC_MAX_SIDE for _, im in rotated_variants))


class LayoutAndCategoryChoiceTests(BaseCase):
    def test_all_folder_layouts(self):
        make_jpeg(self.src / "photo.jpg", dt="2024:05:17 12:30:00")
        expected = {
            core.LAYOUT_YEAR_MONTH: r"2024\2024-05 Май\photo.jpg",
            core.LAYOUT_YEAR: r"2024\photo.jpg",
            core.LAYOUT_YEAR_DATE: r"2024\2024-05-17\photo.jpg",
            core.LAYOUT_YEAR_MONTH_DAY: r"2024\05 Май\17\photo.jpg",
            core.LAYOUT_CATEGORY_DATE: r"Фото\2024\2024-05 Май\photo.jpg",
        }
        for layout, destination in expected.items():
            with self.subTest(layout=layout):
                plan = self.plan(folder_layout=layout)
                self.assertEqual(str(plan.items[0].dest_rel), destination)

    def test_quality_categories_are_independent(self):
        save_jpeg(self.src / "dark.jpg", Image.new("RGB", (320, 240), (5, 5, 5)))
        gradient = Image.linear_gradient("L").resize((320, 240)).convert("RGB")
        save_jpeg(self.src / "blurry.jpg", gradient)
        plan = self.plan(
            visual_analysis=True, use_ocr=False,
            separate_dark=False, separate_blurry=True,
            separate_overexposed=False, separate_blank=False,
        )
        items = self.by_rel(plan)
        self.assertEqual(items["dark.jpg"].category, CAT_PHOTO)
        self.assertEqual(items["blurry.jpg"].category, CAT_LOW)

    def test_document_receipt_meter_choices_are_independent(self):
        for name in ("doc.jpg", "receipt.jpg", "meter.jpg"):
            make_jpeg(self.src / name)
        texts = {"doc.jpg": DOC_TEXT, "receipt.jpg": RECEIPT_TEXT, "meter.jpg": EL_TEXT}

        def fake_recognize(path):
            return ocr.OcrResult(text=texts[Path(path).name], engine="FakeOCR")

        opts = Options(
            visual_analysis=True, use_ocr=True, find_similar=False,
            separate_documents=False, separate_receipts=True, separate_meters=False,
        )
        with mock.patch.object(visual.ocr_mod, "available", return_value=True), \
                mock.patch.object(visual.ocr_mod, "recognize", side_effect=fake_recognize):
            plan = core.scan_and_plan(self.src, self.dst, opts)
        items = self.by_rel(plan)
        self.assertEqual(items["doc.jpg"].category, CAT_PHOTO)
        self.assertEqual(items["receipt.jpg"].category, CAT_RECEIPT)
        self.assertEqual(items["meter.jpg"].category, CAT_PHOTO)


# ---------------------------------------------------------------------------
# HEIC/HEIF/AVIF без плагина pillow-heif
# ---------------------------------------------------------------------------

class HeifFallbackTests(unittest.TestCase):
    def test_heic_without_plugin_is_not_broken(self):
        tmp = Path(tempfile.mkdtemp(prefix="photosort_heif_"))
        try:
            heic = tmp / "IMG_20240517_123456.heic"
            heic.write_bytes(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 32)
            avif = tmp / "20240601_101112.avif"
            avif.write_bytes(b"\x00\x00\x00\x18ftypavif" + b"\x00" * 32)
            with mock.patch.object(metadata, "HEIF_OK", False):
                info = metadata.analyze_file(heic)
                self.assertEqual(info.problem, "")
                self.assertEqual(info.image_format, "HEIF")
                self.assertEqual(info.date_source, "имя файла")
                self.assertEqual(info.taken_at, datetime(2024, 5, 17, 12, 34, 56))
                self.assertFalse(info.is_screenshot)

                info2 = metadata.analyze_file(avif)
                self.assertEqual(info2.problem, "")
                self.assertEqual(info2.image_format, "AVIF")
                self.assertEqual(info2.date_source, "имя файла")
                self.assertEqual(info2.taken_at, datetime(2024, 6, 1, 10, 11, 12))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Реальный OCR (если движок доступен в системе)
# ---------------------------------------------------------------------------

@unittest.skipUnless(ocr.available(), "OCR-движок недоступен (нет winrt-* и Tesseract)")
@unittest.skipIf(os.environ.get("CI") == "true",
                 "реальный OCR зависит от языков и шрифтов конкретной ОС")
class OcrSmokeTests(unittest.TestCase):
    def test_recognize_synthetic_meter(self):
        tmp = Path(tempfile.mkdtemp(prefix="photosort_ocr_"))
        try:
            img = Image.new("RGB", (1000, 420), (205, 200, 190))
            draw = ImageDraw.Draw(img)
            font = None
            for name in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
                try:
                    font = ImageFont.truetype(name, 54)
                    break
                except OSError:
                    continue
            if font is None:
                try:
                    font = ImageFont.load_default(size=54)
                except TypeError:  # Pillow < 10.1
                    font = ImageFont.load_default()
            draw.rectangle([20, 20, 980, 400], outline=(40, 40, 40), width=4)
            draw.text((50, 55), "Счетчик воды ХВС", fill=(10, 10, 10), font=font)
            draw.text((50, 155), "Показания 00123", fill=(10, 10, 10), font=font)
            draw.text((50, 255), "Дата 17.05.2024", fill=(10, 10, 10), font=font)
            path = tmp / "meter.png"
            img.save(path, "PNG")

            res = ocr.recognize(path)
            self.assertEqual(res.error, "")
            self.assertTrue(res.engine)
            text = visual.normalize_text(res.text)
            digits = "".join(ch for ch in text if ch.isdigit())
            self.assertTrue(text.strip(), "OCR не распознал ни одного слова")
            self.assertIn("00123", digits.replace(" ", ""))

            info = visual.analyze_photo(path, use_ocr=True)
            self.assertTrue(info.analyzed)
            self.assertEqual(info.low_kind, "")
            self.assertEqual(info.meter_kind, "water")
            self.assertIn("00123", info.readings)
            self.assertEqual(info.ocr_engine, res.engine)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_recognize_broken_file_is_safe(self):
        tmp = Path(tempfile.mkdtemp(prefix="photosort_ocr_"))
        try:
            bad = tmp / "bad.jpg"
            bad.write_bytes(b"not an image")
            res = ocr.recognize(bad)
            self.assertEqual(res.text, "")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
