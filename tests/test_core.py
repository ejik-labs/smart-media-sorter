"""Тесты ядра сортировки фотографий (запуск: python -m unittest discover -s tests -v)."""

from __future__ import annotations

import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from photosort import core  # noqa: E402
from photosort.core import (  # noqa: E402
    CAT_DOC,
    CAT_DUP,
    CAT_LOW,
    CAT_METER,
    CAT_PHOTO,
    CAT_PROBLEM,
    CAT_RECEIPT,
    CAT_SHOT,
    CAT_SIMILAR,
    CAT_VIDEO,
    DUP_DIR,
    JOURNAL_DIR,
    MODE_MOVE,
    SHOT_DIR,
    Options,
)
from photosort.metadata import date_from_filename, mp4_creation_time  # noqa: E402


# ---------------------------------------------------------------------------
# Генераторы тестовых файлов
# ---------------------------------------------------------------------------

def textured_image(size=(320, 240), color=(120, 140, 160)):
    """Цветное изображение с шумовой текстурой.

    Подходит для проверок визуального анализа: не однотонное (контраст есть),
    не тёмное, не засвеченное и достаточно «резкое».
    """
    noise = Image.effect_noise(size, 35.0)
    channels = []
    for c in color:
        lut = [max(0, min(255, c + v - 128)) for v in range(256)]
        channels.append(noise.point(lut))
    return Image.merge("RGB", channels)


def make_jpeg(path: Path, size=(320, 240), color=(120, 140, 160),
              dt="2024:05:17 12:30:00", make="TestCam", model="Model X") -> Path:
    img = textured_image(size, color)
    exif = img.getexif()
    if make:
        exif[271] = make
    if model:
        exif[272] = model
    if dt:
        ifd = exif.get_ifd(0x8769)
        ifd[36867] = dt
        ifd[36868] = dt
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "JPEG", exif=exif)
    return path


def make_png(path: Path, size=(320, 240), color=(10, 200, 30)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    textured_image(size, color).save(path, "PNG")
    return path


def make_mp4(path: Path, created: datetime | None) -> Path:
    def atom(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), kind) + payload

    ftyp = atom(b"ftyp", b"isom" + struct.pack(">I", 0x200) + b"isommp42")
    if created is None:
        creation = 0
    else:
        creation = int((created - datetime(1904, 1, 1)).total_seconds())
    mvhd = struct.pack(">B3sIIII", 0, b"\0\0\0", creation, creation, 1000, 0) + b"\0" * 80
    moov = atom(b"moov", atom(b"mvhd", mvhd))
    mdat = atom(b"mdat", b"\0" * 32)
    path.parent.mkdir(parents=True, exist_ok=True)
    # moov в конце файла — как у многих камер и телефонов.
    path.write_bytes(ftyp + mdat + moov)
    return path


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="photosort_test_"))
        self.src = self.tmp / "src"
        self.dst = self.tmp / "dst"
        self.src.mkdir()
        self.dst.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def plan(self, **kwargs):
        # Старые тесты проверяют базовую раскладку и используют однотонные
        # картинки; визуальный анализ по умолчанию выключен, для него есть
        # отдельные тесты в test_features.py.
        kwargs.setdefault("visual_analysis", False)
        options = Options(**kwargs)
        return core.scan_and_plan(self.src, self.dst, options)

    @staticmethod
    def by_rel(plan) -> dict[str, object]:
        return {str(it.rel_source).replace("\\", "/"): it for it in plan.items}


# ---------------------------------------------------------------------------
# Тесты
# ---------------------------------------------------------------------------

class MetadataTests(BaseCase):
    def test_date_from_filename(self):
        dt = datetime
        cases = {
            "IMG_20240517_123456.jpg": dt(2024, 5, 17, 12, 34, 56),
            "PXL_20240517_123456789.jpg": dt(2024, 5, 17, 12, 34, 56),
            "Screenshot 2024-05-17 at 12.34.56.png": dt(2024, 5, 17, 12, 34, 56),
            "Screenshot_2024-05-17-12-34-56.png": dt(2024, 5, 17, 12, 34, 56),
            "photo_2024-05-17_12-34-56.jpg": dt(2024, 5, 17, 12, 34, 56),
            "VID_20240517_123456.mp4": dt(2024, 5, 17, 12, 34, 56),
            "20240517123456.jpg": dt(2024, 5, 17, 12, 34, 56),
            "IMG_2024-05-17.jpg": dt(2024, 5, 17),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(date_from_filename(name), expected)
        for name in ("IMG_1234.jpg", "DSC0001.JPG", "IMG_20241399_123456.jpg", "photo.jpg"):
            with self.subTest(name=name):
                self.assertIsNone(date_from_filename(name))

    def test_mp4_creation_time(self):
        created = datetime(2024, 5, 17, 12, 0, 0)
        path = make_mp4(self.src / "clip.mp4", created)
        self.assertEqual(mp4_creation_time(path), created)
        zero = make_mp4(self.src / "zero.mp4", None)
        self.assertIsNone(mp4_creation_time(zero))

    def test_mp4_without_creation_uses_fallback(self):
        path = make_mp4(self.src / "clip.mp4", None)
        os.utime(path, (datetime(2022, 3, 10, 8, 0).timestamp(),) * 2)
        from photosort.metadata import analyze_file
        info = analyze_file(path)
        self.assertEqual(info.taken_at.replace(microsecond=0), datetime(2022, 3, 10, 8, 0))
        self.assertEqual(info.date_source, "дата файла")
        self.assertEqual(info.problem, "")


class PlanTests(BaseCase):
    def build_source(self):
        make_jpeg(self.src / "camera.jpg", color=(200, 50, 50), dt="2024:05:17 12:30:00")
        (self.src / "sub").mkdir()
        shutil.copy2(self.src / "camera.jpg", self.src / "sub" / "camera_copy.jpg")
        make_png(self.src / "Screenshot_2024-06-01_10-20-30.png")
        picture = make_png(self.src / "picture.png", color=(10, 20, 30))
        os.utime(picture, (datetime(2023, 3, 15, 9, 0).timestamp(),) * 2)
        make_jpeg(self.src / "IMG_20240102_101112.jpg", make=None, model=None, dt=None)
        make_mp4(self.src / "clip.mp4", datetime(2024, 5, 17, 12, 0, 0))
        (self.src / "broken.jpg").write_bytes(b"this is not a jpeg")
        (self.src / "empty.jpg").write_bytes(b"")
        make_jpeg(self.src / "tiny.jpg", size=(60, 60), make=None, model=None, dt=None)
        (self.src / "notes.txt").write_text("не медиафайл", encoding="utf-8")
        (self.src / "clip_copy.mp4").write_bytes((self.src / "clip.mp4").read_bytes())

    def test_plan_categories_and_destinations(self):
        self.build_source()
        plan = self.plan()
        items = self.by_rel(plan)

        # 10 медиафайлов (txt игнорируется), из них 2 проблемных и 2 дубликата.
        self.assertEqual(len(plan.items), 10)
        self.assertEqual(plan.counts(), {
            CAT_PHOTO: 2, CAT_SHOT: 2, CAT_DOC: 0, CAT_RECEIPT: 0,
            CAT_METER: 0, CAT_LOW: 0, CAT_VIDEO: 1, CAT_DUP: 2,
            CAT_SIMILAR: 0, CAT_PROBLEM: 3,
        })

        cam = items["camera.jpg"]
        self.assertEqual(cam.category, CAT_PHOTO)
        self.assertEqual(str(cam.dest_rel), r"2024\2024-05 Май\camera.jpg")
        self.assertEqual(cam.info.date_source, "EXIF")
        self.assertIn("TestCam", cam.reason)

        shot = items["Screenshot_2024-06-01_10-20-30.png"]
        self.assertEqual(shot.category, CAT_SHOT)
        self.assertEqual(str(shot.dest_rel),
                         r"Скриншоты\2024\2024-06 Июнь\Screenshot_2024-06-01_10-20-30.png")
        self.assertEqual(shot.info.date_source, "имя файла")

        pic = items["picture.png"]
        self.assertEqual(pic.category, CAT_SHOT)
        self.assertEqual(str(pic.dest_rel), r"Скриншоты\2023\2023-03 Март\picture.png")
        self.assertIn("PNG", pic.reason)

        named = items["IMG_20240102_101112.jpg"]
        self.assertEqual(named.category, CAT_PHOTO)
        self.assertEqual(str(named.dest_rel), r"2024\2024-01 Январь\IMG_20240102_101112.jpg")
        self.assertEqual(named.info.date_source, "имя файла")

        video = items["clip.mp4"]
        self.assertEqual(video.category, CAT_VIDEO)
        self.assertEqual(str(video.dest_rel), r"2024\2024-05 Май\clip.mp4")
        self.assertEqual(video.info.date_source, "метаданные видео")

        # Первый по порядку файл остаётся, второй — дубликат.
        self.assertEqual(items["camera.jpg"].category, CAT_PHOTO)
        copy_item = items["sub/camera_copy.jpg"]
        self.assertEqual(copy_item.category, CAT_DUP)
        self.assertEqual(str(copy_item.dest_rel).replace("\\", "/"),
                         "_Дубликаты/sub/camera_copy.jpg")
        self.assertIn("camera.jpg", copy_item.reason)

        # Видео-дубликат: clip.mp4 идёт раньше clip_copy.mp4 по алфавиту.
        self.assertEqual(items["clip_copy.mp4"].category, CAT_DUP)

        for rel in ("broken.jpg", "empty.jpg", "tiny.jpg"):
            self.assertEqual(items[rel].category, CAT_PROBLEM, rel)
            self.assertIsNone(items[rel].dest_rel)
        self.assertIn("0 байт", items["empty.jpg"].reason)
        self.assertIn("маленькое", items["tiny.jpg"].reason)

    def test_existing_destination_conflict_and_duplicate(self):
        make_jpeg(self.src / "holiday.jpg", color=(1, 2, 3), dt="2024:07:04 10:00:00")
        existing = self.dst / "2024" / "2024-07 Июль" / "holiday.jpg"
        existing.parent.mkdir(parents=True)
        Image.new("RGB", (300, 200), (9, 9, 9)).save(existing)
        original_existing = existing.read_bytes()

        make_jpeg(self.src / "beach.jpg", color=(5, 50, 60), dt="2024:08:01 09:00:00")
        dup_in_dest = self.dst / "2024" / "2024-08 Август" / "beach.jpg"
        dup_in_dest.parent.mkdir(parents=True)
        shutil.copy2(self.src / "beach.jpg", dup_in_dest)

        plan = self.plan()
        items = self.by_rel(plan)
        self.assertEqual(str(items["holiday.jpg"].dest_rel),
                         r"2024\2024-07 Июль\holiday (1).jpg")
        self.assertEqual(items["beach.jpg"].category, CAT_DUP)
        self.assertEqual(str(items["beach.jpg"].dest_rel), r"_Дубликаты\beach.jpg")
        self.assertIn("папка назначения", items["beach.jpg"].reason)

        res = core.apply_plan(plan)
        self.assertEqual(res.errors, [])
        self.assertEqual(res.copied, 2)
        # Существующий файл не перезаписан.
        self.assertEqual(existing.read_bytes(), original_existing)
        self.assertTrue((self.dst / "2024" / "2024-07 Июль" / "holiday (1).jpg").is_file())
        self.assertTrue((self.dst / "_Дубликаты" / "beach.jpg").is_file())

    def test_options_off(self):
        self.build_source()
        plan = self.plan(include_videos=False, separate_screenshots=False,
                         report_problems=False, detect_duplicates=False)
        self.assertEqual(plan.counts()[CAT_VIDEO], 0)
        self.assertEqual(plan.counts()[CAT_DUP], 0)
        self.assertEqual(plan.counts()[CAT_PROBLEM], 0)
        items = self.by_rel(plan)
        shot = items["Screenshot_2024-06-01_10-20-30.png"]
        self.assertEqual(shot.category, CAT_PHOTO)
        self.assertEqual(str(shot.dest_rel),
                         r"2024\2024-06 Июнь\Screenshot_2024-06-01_10-20-30.png")
        # Без отчёта о проблемных файлы не исключаются, а сортируются по дате.
        self.assertIsNotNone(items["broken.jpg"].dest_rel)
        self.assertIsNotNone(items["tiny.jpg"].dest_rel)

    def test_destination_inside_source_is_skipped(self):
        make_jpeg(self.src / "a.jpg", color=(10, 10, 10))
        nested_dst = self.src / "Sorted"
        plan = core.scan_and_plan(self.src, nested_dst, Options())
        self.assertEqual(len(plan.items), 1)
        res = core.apply_plan(plan)
        self.assertEqual(res.copied, 1)
        # Повторное сканирование не должно находить результат сортировки.
        plan2 = core.scan_and_plan(self.src, nested_dst, Options())
        self.assertEqual(len(plan2.items), 1)
        self.assertEqual(str(plan2.items[0].rel_source), "a.jpg")

    def test_source_inside_destination_not_treated_as_existing_duplicate(self):
        archive = self.tmp / "archive"
        self.dst = archive
        self.src = archive / "new"
        self.src.mkdir(parents=True)
        make_jpeg(self.src / "a.jpg", color=(1, 100, 200), dt="2024:05:17 12:30:00")
        make_png(self.src / "Screenshot_2024-06-01_10-20-30.png")
        plan = self.plan()
        self.assertEqual(len(plan.items), 2)
        self.assertEqual(plan.counts()[CAT_DUP], 0)
        self.assertEqual(plan.counts()[CAT_PHOTO], 1)
        self.assertEqual(plan.counts()[CAT_SHOT], 1)
        res = core.apply_plan(plan)
        self.assertEqual(res.copied, 2)

    def test_source_equals_destination_rejected(self):
        with self.assertRaises(ValueError):
            core.scan_and_plan(self.src, self.src, Options())

    def test_cancel_returns_none(self):
        self.build_source()
        cancel = threading.Event()
        cancel.set()
        self.assertIsNone(core.scan_and_plan(self.src, self.dst, Options(), cancel=cancel))


class ApplyUndoTests(BaseCase):
    def build_source(self):
        make_jpeg(self.src / "camera.jpg", color=(200, 50, 50), dt="2024:05:17 12:30:00")
        make_png(self.src / "Screenshot_2024-06-01_10-20-30.png")
        make_jpeg(self.src / "IMG_20240102_101112.jpg", make=None, model=None, dt=None)
        make_mp4(self.src / "clip.mp4", datetime(2024, 5, 17, 12, 0, 0))
        (self.src / "broken.jpg").write_bytes(b"broken")

    def test_copy_apply_and_undo(self):
        self.build_source()
        plan = self.plan()
        res = core.apply_plan(plan)
        self.assertEqual(res.copied, 4)
        self.assertEqual(res.moved, 0)
        self.assertEqual(res.errors, [])
        self.assertTrue(res.journal_path.is_file())
        self.assertTrue(res.report_path.is_file())

        self.assertTrue((self.dst / "2024" / "2024-05 Май" / "camera.jpg").is_file())
        self.assertTrue((self.dst / "2024" / "2024-05 Май" / "clip.mp4").is_file())
        self.assertTrue((self.dst / "2024" / "2024-01 Январь" / "IMG_20240102_101112.jpg").is_file())
        self.assertTrue((self.dst / "Скриншоты" / "2024" / "2024-06 Июнь"
                         / "Screenshot_2024-06-01_10-20-30.png").is_file())
        # Оригиналы на месте.
        self.assertTrue((self.src / "camera.jpg").is_file())

        records = [json.loads(line) for line in
                   res.journal_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[0]["type"], "header")
        self.assertEqual(sum(1 for r in records if r["type"] == "op"), 4)
        self.assertEqual(records[-1]["type"], "footer")

        report = res.report_path.read_text(encoding="utf-8")
        self.assertIn("ПРОБЛЕМНЫЕ ФАЙЛЫ (1)", report)
        self.assertIn("broken.jpg", report)

        # Отмена: созданные копии удаляются, пустые папки подчищаются.
        undo = core.undo_last(self.dst)
        self.assertTrue(undo.ok)
        self.assertEqual(undo.deleted, 4)
        self.assertEqual(undo.restored, 0)
        self.assertEqual(undo.errors, [])
        self.assertFalse((self.dst / "2024").exists())
        self.assertFalse((self.dst / "Скриншоты").exists())
        self.assertTrue((self.src / "camera.jpg").is_file())
        self.assertFalse(res.journal_path.exists())
        self.assertTrue(Path(str(res.journal_path) + ".undone").is_file())

        # Повторная отмена — журналов больше нет.
        undo2 = core.undo_last(self.dst)
        self.assertFalse(undo2.ok)
        self.assertIsNone(undo2.journal_path)

    def test_move_apply_and_undo(self):
        self.build_source()
        plan = self.plan(mode=MODE_MOVE)
        res = core.apply_plan(plan)
        self.assertEqual(res.moved, 4)
        self.assertEqual(res.copied, 0)
        self.assertFalse((self.src / "camera.jpg").exists())
        self.assertTrue((self.dst / "2024" / "2024-05 Май" / "camera.jpg").is_file())
        # Проблемный файл не перемещается.
        self.assertTrue((self.src / "broken.jpg").is_file())

        undo = core.undo_last(self.dst)
        self.assertTrue(undo.ok)
        self.assertEqual(undo.restored, 4)
        self.assertEqual(undo.deleted, 0)
        self.assertTrue((self.src / "camera.jpg").is_file())
        self.assertTrue((self.src / "clip.mp4").is_file())
        self.assertFalse((self.dst / "2024").exists())

    def test_undo_skips_modified_copy(self):
        self.build_source()
        plan = self.plan()
        core.apply_plan(plan)
        dest_copy = self.dst / "2024" / "2024-05 Май" / "camera.jpg"
        dest_copy.unlink()
        undo = core.undo_last(self.dst)
        self.assertTrue(undo.ok)
        self.assertEqual(undo.deleted, 3)
        self.assertTrue(any("отсутствует" in s for s in undo.skipped))

    def test_repeated_apply_undo_cycles(self):
        # Несколько циклов подряд (в т.ч. в пределах одной секунды):
        # имена журналов и отчётов не должны конфликтовать.
        self.build_source()
        for _ in range(3):
            plan = self.plan()
            res = core.apply_plan(plan)
            self.assertEqual(res.copied, 4)
            undo = core.undo_last(self.dst)
            self.assertTrue(undo.ok)
            self.assertEqual(undo.deleted, 4)
            self.assertEqual(undo.errors, [])
            self.assertFalse((self.dst / "2024").exists())
        journals = list((self.dst / JOURNAL_DIR).glob("journal_*.jsonl.undone*"))
        reports = list((self.dst / JOURNAL_DIR).glob("Отчёт_*.txt"))
        self.assertEqual(len(journals), 3)
        self.assertEqual(len(reports), 3)

    def test_report_saving(self):
        self.build_source()
        plan = self.plan()
        text = core.build_report(plan)
        self.assertIn("ОТЧЁТ СОРТИРОВКИ ФОТОГРАФИЙ", text)
        self.assertIn("camera.jpg", text)
        self.assertIn(r"2024\2024-05 Май\camera.jpg", text)
        self.assertIn("ДУБЛИКАТЫ (0)", text)


if __name__ == "__main__":
    unittest.main()
