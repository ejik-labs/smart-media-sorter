"""Интеграционный прогон GUI без участия пользователя.

Запуск: python tests/gui_smoke.py
Диалоги подтверждения подменяются, окно скрыто.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_core import make_jpeg, make_mp4, make_png  # noqa: E402
from test_features import EL_TEXT  # noqa: E402

import photosort.gui as gui  # noqa: E402
from photosort import ocr as ocr_mod  # noqa: E402
from photosort.core import METER_REGISTRY_NAME  # noqa: E402

messages: list[tuple[str, str]] = []


def _fake(kind):
    def inner(title, text="", **_kwargs):
        messages.append((kind, f"{title}: {text}"))
        return True
    return inner


def pump(app, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.update()
        if not app.busy:
            # Дать шанс обработать оставшиеся события after().
            app.update()
            return
        time.sleep(0.02)
    raise TimeoutError("GUI не завершил фоновую операцию вовремя")


def main() -> None:
    gui.messagebox.askyesno = _fake("askyesno")
    gui.messagebox.showinfo = _fake("showinfo")
    gui.messagebox.showwarning = _fake("showwarning")
    gui.messagebox.showerror = _fake("showerror")

    tmp = Path(tempfile.mkdtemp(prefix="photosort_gui_"))
    # Не трогаем реальные пользовательские настройки рядом с sorter.py.
    gui.SETTINGS_FILE = tmp / "settings.json"
    src = tmp / "src"
    dst = tmp / "dst"
    src.mkdir()
    dst.mkdir()
    try:
        make_jpeg(src / "camera.jpg", color=(200, 50, 50), dt="2024:05:17 12:30:00")
        make_png(src / "Screenshot_2024-06-01_10-20-30.png")
        make_jpeg(src / "IMG_20240102_101112.jpg", make=None, model=None, dt=None)
        make_mp4(src / "clip.mp4", datetime(2024, 5, 17, 12, 0, 0))
        shutil.copy2(src / "camera.jpg", src / "camera_dup.jpg")
        (src / "broken.jpg").write_bytes(b"broken")

        app = gui.PhotoSorterApp()
        app.withdraw()
        app.update()
        app.update_idletasks()
        print("Окно создано:", app.title())
        assert "1.3.0" in app.title(), app.title()
        print("Вкладки:", [app.notebook.tab(t, "text") for t in app.notebook.tabs()])
        assert app.winfo_reqwidth() <= 1240, app.winfo_reqwidth()
        assert app.winfo_reqheight() <= 850, app.winfo_reqheight()
        assert app.progress.master is not app.progress_info_label.master
        assert app.progress_info_label.master is app.progress.master.master
        assert set(app.folder_layout_combo["values"]) == set(gui.core.LAYOUT_TITLES.values())
        app.opt_docs.set(False)
        app.opt_receipts.set(True)
        app.opt_meters.set(False)
        app.opt_dark.set(False)
        app.opt_blurry.set(True)
        options = app._gather_options()
        assert not options.separate_documents and options.separate_receipts
        assert not options.separate_meters and not options.separate_dark
        assert options.separate_blurry
        app.opt_docs.set(True)
        app.opt_meters.set(True)
        app.opt_dark.set(True)
        app._handle_progress("Проверка", 2, 4, "photo.jpg")
        app.update_idletasks()
        assert app.progress_percent_var.get() == "50% (2 из 4)"
        assert "photo.jpg" in app.progress_text.get()
        progress_row = app.progress.master
        # Строка сведений упакована после отдельного контейнера шкалы и
        # процентов, поэтому не может наложиться на него.
        packed = app.progress_info_label.master.pack_slaves()
        assert packed.index(progress_row) < packed.index(app.progress_info_label)
        app._reset_progress()

        app.source_var.set(str(src))
        app.dest_var.set(str(dst))
        app.update()
        app._on_scan()
        pump(app)

        assert app.plan is not None, "План не построен"
        counts = app.plan.counts()
        print("План:", counts)
        assert len(app.tree_plan.get_children()) == len(app.plan.items)
        assert len(app.tree_dup.get_children()) == counts["Дубликат"]
        assert len(app.tree_prob.get_children()) == counts["Проблемный"]
        assert app._plan_valid(), "План должен быть актуален"
        assert app.btn_apply.instate(["!disabled"]), "Кнопка «Применить» должна быть активна"
        print("Сводка:", app.summary_var.get())

        # Поиск и фильтр категорий меняют только видимые строки, не сам план.
        total_rows = len(app.plan.items)
        app.search_var.set("camera")
        app._apply_plan_filter()
        assert 0 < len(app.tree_plan.get_children()) < total_rows
        app.search_var.set("")
        app.filter_cat_var.set("Скриншот")
        app._apply_plan_filter()
        shown = app.tree_plan.get_children()
        assert len(shown) == counts["Скриншот"]
        assert all(app.tree_plan.item(iid, "values")[2] == "Скриншот" for iid in shown)
        app._clear_plan_filter()
        assert len(app.tree_plan.get_children()) == total_rows

        # Миниатюры загружаются пакетно и сохраняются после фильтрации.
        if gui.THUMB_OK:
            app.opt_thumbs.set(True)
            deadline = time.time() + 5
            while time.time() < deadline and len(app._thumb_cache) < total_rows:
                app.update()
                time.sleep(0.01)
            assert len(app._thumb_cache) == total_rows, app._thumb_cache

        # Справка открывается по тому же обработчику, что и F1.
        assert app._on_help_key() == "break"
        app.update()
        assert app._help_window is not None and app._help_window.winfo_exists()
        assert "Порядок работы" in app._help_text_widget.get("1.0", "end-1c")
        app._close_help()

        # Изменение параметров делает план неактуальным.
        app.opt_video.set(False)
        app.update()
        assert not app._plan_valid()
        assert app.btn_apply.instate(["disabled"])
        app.opt_video.set(True)
        app.update()
        assert app._plan_valid()

        # --- Новые фильтры и визуальный анализ в интерфейсе ---------------
        # Неверная дата: сканирование не запускается, показывается предупреждение.
        app.date_from_var.set("не дата")
        app.update()
        before = len(messages)
        app._on_scan()
        app.update()
        assert not app.busy, "При неверной дате сканирование не должно запускаться"
        assert any(k == "showwarning" and "дата" in m.lower() for k, m in messages[before:]), \
            messages[before:]
        messages[:] = [item for item in messages if not (
            item[0] == "showwarning" and "Неверная дата" in item[1])]
        app.date_from_var.set("")
        app.update()
        assert app._plan_valid()

        # Фильтр «исключить по имени» реально сокращает план и попадает в сводку.
        app.exclude_var.set("Screenshot")
        app.update()
        assert not app._plan_valid()
        app._on_scan()
        pump(app)
        assert app.plan is not None and app.plan.filtered_out == 1, app.plan.filtered_out
        assert app.plan.counts()["Скриншот"] == 0
        assert "отфильтровано 1" in app.summary_var.get()
        assert len(app.tree_plan.get_children()) == len(app.plan.items)
        app.exclude_var.set("")
        app.update()
        app._on_scan()
        pump(app)
        assert app.plan is not None and app.plan.filtered_out == 0
        assert len(app.plan.items) == 6
        assert app._plan_valid()

        # Переключатели визуального анализа блокируют зависимые галочки.
        if app._visual_ok:
            app.opt_visual.set(False)
            app.update()
            assert app.chk_ocr.instate(["disabled"])
            assert app.chk_docs.instate(["disabled"])
            assert app.chk_low.instate(["disabled"])
            assert not app._plan_valid()
            app.opt_visual.set(True)
            app.update()
            assert app.chk_docs.instate(["!disabled"])
            assert app._plan_valid()
            if app._ocr_ok:
                assert app.chk_ocr.instate(["!disabled"])
        print("Фильтры и визуальный анализ в GUI: OK")

        # Применение (копирование).
        app._on_apply()
        pump(app)
        res = app.apply_result
        assert res is not None and res.copied == 5 and not res.errors, res
        assert (dst / "2024" / "2024-05 Май" / "camera.jpg").is_file()
        assert (dst / "_Дубликаты" / "camera_dup.jpg").is_file()
        assert src.joinpath("camera.jpg").is_file()
        app.update()
        assert not app._plan_valid(), "После применения план должен считаться устаревшим"
        assert app.btn_apply.instate(["disabled"])
        assert app.btn_undo.instate(["!disabled"]), "Отмена должна быть доступна после применения"
        print("После применения: скопировано", res.copied)

        # Отмена.
        app._on_undo()
        pump(app)
        assert not (dst / "2024").exists(), "Копии должны быть удалены"
        assert not (dst / "_Дубликаты").exists()
        assert not (dst / "Скриншоты").exists()
        assert src.joinpath("camera.jpg").is_file()
        app.update()
        assert app.btn_undo.instate(["disabled"]), "Журналов больше нет — отмена недоступна"
        print("После отмены: копии удалены, оригиналы на месте")

        # Перемещение и отмена.
        app._on_scan()
        pump(app)
        app.mode_var.set(gui.MODE_MOVE)
        app.update()
        assert not app._plan_valid()
        app._on_scan()
        pump(app)
        app._on_apply()
        pump(app)
        res = app.apply_result
        assert res.moved == 5, res
        assert not src.joinpath("camera.jpg").exists()
        app._on_undo()
        pump(app)
        assert src.joinpath("camera.jpg").is_file(), "Файл должен вернуться на место"
        print("Перемещение и отмена: OK")

        # --- Вкладка «Счётчики» и реестр показаний (OCR подменён) ----------
        if app._ocr_ok:
            m_src = tmp / "meter_src"
            m_dst = tmp / "meter_dst"
            m_src.mkdir()
            m_dst.mkdir()
            make_jpeg(m_src / "el.jpg", dt="2024:05:17 12:30:00")
            app.source_var.set(str(m_src))
            app.dest_var.set(str(m_dst))
            app.meter_address_var.set("Квартира 42")
            app.mode_var.set(gui.MODE_COPY)
            app.update()
            with mock.patch.object(gui.visual_mod.ocr_mod, "available", return_value=True), \
                    mock.patch.object(gui.visual_mod.ocr_mod, "recognize",
                                      return_value=ocr_mod.OcrResult(text=EL_TEXT,
                                                                     engine="FakeOCR")):
                app._on_scan()
                pump(app)
            assert app.plan is not None and app.plan.counts()["Счётчик"] == 1
            assert app.notebook.tab(app.tab_meters, "text") == "Счётчики (1)"
            meter_rows = app.tree_meters.get_children()
            assert len(meter_rows) == 1
            values = app.tree_meters.item(meter_rows[0], "values")
            assert values[2] == "Электричество", values
            assert "12345" in values[3] and "06789" in values[3], values
            assert "электроэнергии" in values[6], values
            app._on_apply()
            pump(app)
            res = app.apply_result
            assert res is not None and res.copied == 1 and not res.errors, res
            assert res.meter_registry_path is not None
            assert res.meter_registry_path.name == METER_REGISTRY_NAME
            assert res.meter_registry_path.is_file()
            assert len(app._history_records) == 1
            assert app._history_records[0].address == "Квартира 42"
            assert len(app.tree_history.get_children()) == 1
            assert "Квартира 42" in app.hist_summary_var.get()
            assert app.hist_chart.find_all(), "График истории не нарисован"
            assert "Квартира 42" in app.cb_hist_address["values"]
            print("Вкладка «Счётчики» и CSV показаний: OK")
        else:
            print("OCR недоступен — секция счётчиков в GUI пропущена")

        app.destroy()
        problems = [(k, m) for k, m in messages if k in ("showwarning", "showerror")]
        assert not problems, f"Неожиданные предупреждения/ошибки: {problems}"
        print("GUI SMOKE OK")
    finally:
        try:
            gui.SETTINGS_FILE.unlink()
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)
        for kind, msg in messages:
            print(f"  [{kind}] " + msg.replace("\n", " | ")[:150])


if __name__ == "__main__":
    main()
