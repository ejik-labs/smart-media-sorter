"""Графический интерфейс сортировщика фотографий (tkinter)."""

from __future__ import annotations

import dataclasses
import json
import math
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk

from . import __version__, batch as batch_mod, core, ocr as ocr_mod, visual as visual_mod
from .core import (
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
    CATEGORIES,
    METER_FOLDERS,
    METER_REGISTRY_NAME,
    MODE_COPY,
    MODE_MOVE,
    SEARCH_ALL_CATEGORIES,
    ApplyResult,
    Options,
    Plan,
    UndoResult,
    format_month,
    format_number,
    format_size,
)
from .help_text import HELP_SECTIONS, HELP_TEXT
from .metadata import HEIF_OK, PIL_OK
from .project_info import (
    APP_NAME, AUTHOR, COPYRIGHT, HOMEPAGE, LICENSE, PYPI_URL, RELEASE_DATE,
)

try:
    from PIL import Image as _PILImage, ImageTk as _PILImageTk

    THUMB_OK = True
except Exception:  # pragma: no cover - зависит от окружения
    _PILImage = None  # type: ignore[assignment]
    _PILImageTk = None  # type: ignore[assignment]
    THUMB_OK = False

APP_TITLE = APP_NAME
def _default_settings_file() -> Path:
    """Настройки: рядом с исходниками при разработке, в AppData — у EXE."""
    if getattr(sys, "frozen", False):
        base = Path(os.environ.get("APPDATA") or Path.home()) / "Smart Media Sorter"
        return base / "settings.json"
    return Path(__file__).resolve().parent.parent / "settings.json"


SETTINGS_FILE = _default_settings_file()

THUMB_SIZE = (56, 40)       # размер миниатюры в таблице плана
THUMB_SYNC_ROWS = 24        # сколько миниатюр загрузить сразу при показе плана
THUMB_BATCH_ROWS = 24       # сколько миниатюр догружать за один шаг в фоне
HIST_ALL_ADDRESSES = "Все адреса"
HIST_ALL_KINDS = "Все типы"


def _norm(path: str | Path) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(path)))


class PhotoSorterApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"{APP_TITLE} {__version__}")
        # Размер окна подстраивается под экран (на ноутбуках 1366×768 не вылезает
        # за его пределы); список вкладок сжимается, окно остаётся рабочим.
        win_w, win_h = 1240, 850
        try:
            scr_w, scr_h = self.winfo_screenwidth(), self.winfo_screenheight()
            win_w = max(900, min(win_w, scr_w - 40))
            win_h = max(600, min(win_h, scr_h - 80))
        except tk.TclError:
            pass
        self.geometry(f"{win_w}x{win_h}")
        self.minsize(min(1000, win_w), min(620, win_h))

        # Доступность необязательных модулей
        self._visual_ok = visual_mod.available()
        self._ocr_ok = ocr_mod.available()

        # Состояние
        self.plan: Plan | None = None
        self.plan_signature: tuple | None = None
        self.apply_result: ApplyResult | None = None
        self.busy = False
        self._queue: queue.Queue = queue.Queue()
        self._cancel_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._polling = False
        self._pending_scan: Plan | None | str = "__none__"
        self._pending_apply: ApplyResult | None = None
        self._pending_undo: UndoResult | None = None
        self._pending_batch = None
        self._pending_error: str | None = None
        self._help_window: tk.Toplevel | None = None
        self._help_text_widget: tk.Text | None = None
        self._menu_file: tk.Menu | None = None
        self._menu_help: tk.Menu | None = None
        self._thumb_cache: dict[int, object] = {}
        self._thumb_job: str | None = None
        self._thumb_gen = 0
        self._thumb_work: list[int] = []
        self._filter_job: str | None = None
        self._history_job: str | None = None
        self._history_loading = False
        self._history_series: list = []
        self.batch_sources: list[Path] = []

        self.source_var = tk.StringVar()
        self.dest_var = tk.StringVar()
        self.opt_dup = tk.BooleanVar(value=True)
        self.opt_shots = tk.BooleanVar(value=True)
        self.opt_video = tk.BooleanVar(value=True)
        self.opt_problems = tk.BooleanVar(value=True)
        self.mode_var = tk.StringVar(value=MODE_COPY)
        # Фильтры отбора
        self.opt_photos = tk.BooleanVar(value=True)
        self.opt_raw = tk.BooleanVar(value=True)
        self.opt_include_shots = tk.BooleanVar(value=True)
        self.date_from_var = tk.StringVar(value="")
        self.date_to_var = tk.StringVar(value="")
        self.min_size_var = tk.StringVar(value="")
        self.max_size_var = tk.StringVar(value="")
        self.camera_var = tk.StringVar(value="")
        self.name_filter_var = tk.StringVar(value="")
        self.exclude_var = tk.StringVar(value="")
        # Визуальный анализ
        self.opt_visual = tk.BooleanVar(value=bool(self._visual_ok))
        self.opt_ocr = tk.BooleanVar(value=bool(self._ocr_ok))
        self.opt_docs = tk.BooleanVar(value=True)
        self.opt_receipts = tk.BooleanVar(value=True)
        self.opt_meters = tk.BooleanVar(value=True)
        self.opt_low = tk.BooleanVar(value=True)
        self.opt_blurry = tk.BooleanVar(value=True)
        self.opt_dark = tk.BooleanVar(value=True)
        self.opt_overexposed = tk.BooleanVar(value=True)
        self.opt_blank = tk.BooleanVar(value=True)
        self.opt_similar = tk.BooleanVar(value=True)
        self.folder_layout_var = tk.StringVar(value=core.LAYOUT_TITLES[core.LAYOUT_YEAR_MONTH])
        # История показаний
        self.meter_address_var = tk.StringVar(value="")
        # Поиск, фильтр категорий и миниатюры в таблице плана
        self.search_var = tk.StringVar(value="")
        self.filter_cat_var = tk.StringVar(value=SEARCH_ALL_CATEGORIES)
        self.plan_shown_var = tk.StringVar(value="")
        self.opt_thumbs = tk.BooleanVar(value=bool(THUMB_OK))
        # История на вкладке «История»
        self.hist_address_var = tk.StringVar(value=HIST_ALL_ADDRESSES)
        self.hist_kind_var = tk.StringVar(value=HIST_ALL_KINDS)
        self.hist_summary_var = tk.StringVar(value="")
        self._history_records: list = []
        self._history_months: list = []

        self.status_var = tk.StringVar(value="Выберите папки и нажмите «Сканировать и построить план».")
        self.summary_var = tk.StringVar(value="")
        self.progress_text = tk.StringVar(value="")
        self.progress_percent_var = tk.StringVar(value="")

        self._setup_style()
        self._build_ui()
        self._load_settings()
        for var in (
            self.source_var, self.dest_var, self.opt_dup, self.opt_shots,
            self.opt_video, self.opt_problems, self.mode_var,
            self.opt_photos, self.opt_raw, self.opt_include_shots,
            self.date_from_var, self.date_to_var, self.min_size_var, self.max_size_var,
            self.camera_var, self.name_filter_var, self.exclude_var,
            self.opt_visual, self.opt_ocr, self.opt_docs, self.opt_receipts,
            self.opt_meters, self.opt_low, self.opt_blurry, self.opt_dark,
            self.opt_overexposed, self.opt_blank, self.opt_similar,
            self.folder_layout_var, self.meter_address_var,
        ):
            var.trace_add("write", self._on_form_changed)
        self.search_var.trace_add("write", self._on_plan_filter_changed)
        self.filter_cat_var.trace_add("write", self._on_plan_filter_changed)
        self.opt_thumbs.trace_add("write", self._on_thumbs_toggled)
        self.hist_address_var.trace_add("write", self._on_history_filter_changed)
        self.hist_kind_var.trace_add("write", self._on_history_filter_changed)
        self.dest_var.trace_add("write", self._on_dest_changed)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self._update_visual_controls()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<F1>", self._on_help_key)
        self._build_menu()
        self._log("Программа запущена.")
        if PIL_OK:
            self._log("Pillow: подключён" + (", HEIC/HEIF поддерживается." if HEIF_OK else "."))
        else:
            self._log("Внимание: Pillow не установлен — метаданные не читаются, "
                      "дата определяется по имени и дате файла.")
        self._log("Визуальный анализ: " + (
            "доступен (качество снимков, документы, чеки, счётчики, похожие кадры)."
            if self._visual_ok
            else "недоступен — установите numpy и Pillow (pip install -r requirements.txt)."
        ))
        engine = ocr_mod.engine_info()
        if engine:
            self._log(f"OCR: {engine}.")
        else:
            self._log("OCR недоступен: документы, чеки и показания счётчиков по тексту не "
                      "распознаются (нужны пакеты winrt-* из requirements.txt или Tesseract).")
        self._refresh_history()

    # ------------------------------------------------------------------
    # Построение интерфейса
    # ------------------------------------------------------------------
    def _setup_style(self) -> None:
        style = ttk.Style(self)
        if os.name == "nt" and "vista" in style.theme_names():
            try:
                style.theme_use("vista")
            except tk.TclError:
                pass
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            try:
                tkfont.nametofont(name).configure(family="Segoe UI", size=10)
            except tk.TclError:
                pass
        try:
            tkfont.nametofont("TkHeadingFont").configure(family="Segoe UI", size=10, weight="bold")
        except tk.TclError:
            pass
        style.configure("Treeview", rowheight=24)
        # В таблице плана показываются миниатюры — строка выше, чем в остальных.
        style.configure("Plan.Treeview",
                        rowheight=THUMB_SIZE[1] + 6 if THUMB_OK else 24)
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=6)
        outer.pack(fill="both", expand=True)

        # --- Папки ---------------------------------------------------------
        paths = ttk.Frame(outer)
        paths.pack(fill="x")
        paths.columnconfigure(1, weight=1)

        ttk.Label(paths, text="Исходная папка:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=1)
        ttk.Entry(paths, textvariable=self.source_var).grid(row=0, column=1, sticky="ew", pady=1)
        ttk.Button(paths, text="Обзор…", width=11, command=self._browse_source).grid(
            row=0, column=2, padx=(8, 0), pady=1)
        ttk.Button(paths, text="Пакет…", width=11, command=self._choose_batch_sources).grid(
            row=0, column=3, padx=(6, 0), pady=1)

        ttk.Label(paths, text="Папка назначения:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=1)
        ttk.Entry(paths, textvariable=self.dest_var).grid(row=1, column=1, sticky="ew", pady=1)
        ttk.Button(paths, text="Обзор…", width=11, command=self._browse_dest).grid(
            row=1, column=2, padx=(8, 0), pady=1)

        # --- Параметры -----------------------------------------------------
        opts = ttk.LabelFrame(outer, text="Параметры", padding=(10, 2))
        opts.pack(fill="x", pady=(4, 0))
        opts.columnconfigure(1, weight=1)

        ttk.Checkbutton(opts, text="Искать дубликаты (по содержимому файла)",
                        variable=self.opt_dup).grid(row=0, column=0, sticky="w", padx=(0, 24), pady=1)
        ttk.Checkbutton(opts, text="Скриншоты и картинки из мессенджеров — в отдельную папку",
                        variable=self.opt_shots).grid(row=0, column=1, sticky="w", padx=(0, 24), pady=1)
        ttk.Checkbutton(opts, text="Отчёт о проблемных файлах (битые, пустые, слишком маленькие)",
                        variable=self.opt_problems).grid(row=1, column=0, sticky="w", padx=(0, 24), pady=1)
        self.chk_similar = ttk.Checkbutton(
            opts, text="Похожие кадры (pHash) — в отдельную папку",
            variable=self.opt_similar)
        self.chk_similar.grid(row=1, column=1, sticky="w", padx=(0, 24), pady=1)

        action_row = ttk.Frame(opts)
        action_row.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        ttk.Label(action_row, text="Действие:").pack(side="left", padx=(0, 6))
        ttk.Radiobutton(action_row, text="Копировать (оригиналы остаются на месте)",
                        variable=self.mode_var, value=MODE_COPY).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(action_row, text="Переместить",
                        variable=self.mode_var, value=MODE_MOVE).pack(side="left", padx=(0, 16))
        ttk.Label(action_row, text="Адрес для истории показаний:").pack(side="left")
        ttk.Entry(action_row, textvariable=self.meter_address_var, width=26).pack(
            side="left", padx=(4, 6))
        ttk.Label(action_row, text="пусто — имя исходной папки",
                  foreground="#666666").pack(side="left")

        layout_row = ttk.Frame(opts)
        layout_row.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        ttk.Label(layout_row, text="Структура папок:").pack(side="left", padx=(0, 6))
        self.folder_layout_combo = ttk.Combobox(
            layout_row, state="readonly", width=27, textvariable=self.folder_layout_var,
            values=tuple(core.LAYOUT_TITLES[code] for code in core.LAYOUTS))
        self.folder_layout_combo.pack(side="left")
        self.folder_layout_combo.bind("<<ComboboxSelected>>", self._on_form_changed)
        ttk.Label(layout_row, text="структуру всегда видно в плане до применения",
                  foreground="#666666").pack(side="left", padx=(8, 0))

        # --- Фильтры отбора и визуальный анализ ----------------------------
        filt = ttk.LabelFrame(outer, text="Фильтры отбора и визуальный анализ", padding=(10, 2))
        filt.pack(fill="x", pady=(4, 0))

        row_types = ttk.Frame(filt)
        row_types.pack(fill="x")
        ttk.Label(row_types, text="Включать:").pack(side="left", padx=(0, 8))
        ttk.Checkbutton(row_types, text="Фото", variable=self.opt_photos).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(row_types, text="RAW", variable=self.opt_raw).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(row_types, text="Видео", variable=self.opt_video).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(row_types, text="Скриншоты и мессенджеры",
                        variable=self.opt_include_shots).pack(side="left", padx=(0, 14))
        ttk.Label(row_types, text="(выключенные типы не попадают в план)",
                  foreground="#666666").pack(side="left")

        row_dates = ttk.Frame(filt)
        row_dates.pack(fill="x")
        ttk.Label(row_dates, text="Дата съёмки с:").pack(side="left")
        ttk.Entry(row_dates, textvariable=self.date_from_var, width=12).pack(side="left", padx=(4, 6))
        ttk.Label(row_dates, text="по:").pack(side="left")
        ttk.Entry(row_dates, textvariable=self.date_to_var, width=12).pack(side="left", padx=(4, 6))
        ttk.Label(row_dates, text="ДД.ММ.ГГГГ", foreground="#666666").pack(side="left", padx=(0, 18))
        ttk.Label(row_dates, text="Размер от:").pack(side="left")
        ttk.Entry(row_dates, textvariable=self.min_size_var, width=8).pack(side="left", padx=(4, 6))
        ttk.Label(row_dates, text="до:").pack(side="left")
        ttk.Entry(row_dates, textvariable=self.max_size_var, width=8).pack(side="left", padx=(4, 6))
        ttk.Label(row_dates, text="МБ (пусто или 0 — без ограничения)",
                  foreground="#666666").pack(side="left")

        row_text = ttk.Frame(filt)
        row_text.pack(fill="x")
        ttk.Label(row_text, text="Камера содержит:").pack(side="left")
        ttk.Entry(row_text, textvariable=self.camera_var, width=16).pack(side="left", padx=(4, 16))
        ttk.Label(row_text, text="В имени или пути есть:").pack(side="left")
        ttk.Entry(row_text, textvariable=self.name_filter_var, width=16).pack(side="left", padx=(4, 16))
        ttk.Label(row_text, text="Исключить, если есть:").pack(side="left")
        ttk.Entry(row_text, textvariable=self.exclude_var, width=16).pack(side="left", padx=(4, 6))
        ttk.Label(row_text, text="(подстроки через запятую)", foreground="#666666").pack(side="left")

        row_visual = ttk.Frame(filt)
        row_visual.pack(fill="x", pady=(2, 0))
        self.chk_visual = ttk.Checkbutton(
            row_visual, text="Визуальный анализ изображений", variable=self.opt_visual)
        self.chk_visual.pack(side="left", padx=(0, 14))
        self.chk_ocr = ttk.Checkbutton(
            row_visual, text="распознавать текст (OCR)", variable=self.opt_ocr)
        self.chk_ocr.pack(side="left", padx=(0, 14))
        self.chk_docs = ttk.Checkbutton(
            row_visual, text="документы отдельно", variable=self.opt_docs)
        self.chk_docs.pack(side="left", padx=(0, 14))
        self.chk_receipts = ttk.Checkbutton(
            row_visual, text="чеки отдельно", variable=self.opt_receipts)
        self.chk_receipts.pack(side="left", padx=(0, 14))
        self.chk_meters = ttk.Checkbutton(
            row_visual, text="счётчики отдельно", variable=self.opt_meters)
        self.chk_meters.pack(side="left", padx=(0, 14))
        self.chk_low = ttk.Checkbutton(
            row_visual, text="категории «Неважное»", variable=self.opt_low)
        # Сохранённое общее поле совместимости; выбор теперь задаётся четырьмя
        # независимыми галочками ниже, поэтому отдельный общий переключатель не нужен.
        row_low = ttk.Frame(filt)
        row_low.pack(fill="x")
        ttk.Label(row_low, text="В «Неважное»:").pack(side="left", padx=(0, 8))
        self.chk_blurry = ttk.Checkbutton(row_low, text="размытые", variable=self.opt_blurry)
        self.chk_blurry.pack(side="left", padx=(0, 12))
        self.chk_dark = ttk.Checkbutton(row_low, text="тёмные", variable=self.opt_dark)
        self.chk_dark.pack(side="left", padx=(0, 12))
        self.chk_overexposed = ttk.Checkbutton(
            row_low, text="засвеченные", variable=self.opt_overexposed)
        self.chk_overexposed.pack(side="left", padx=(0, 12))
        self.chk_blank = ttk.Checkbutton(row_low, text="однотонные", variable=self.opt_blank)
        self.chk_blank.pack(side="left")
        self.visual_hint = ttk.Label(filt, text="", foreground="#666666")
        self.visual_hint.pack(fill="x")

        # --- Кнопки и прогресс --------------------------------------------
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(4, 0))

        btn_row = ttk.Frame(bar)
        btn_row.pack(fill="x")
        self.btn_scan = ttk.Button(btn_row, text="Сканировать и построить план",
                                   style="Accent.TButton", command=self._on_scan)
        self.btn_scan.pack(side="left")
        self.btn_apply = ttk.Button(btn_row, text="Применить план",
                                    command=self._on_apply, state="disabled")
        self.btn_apply.pack(side="left", padx=(8, 0))
        self.btn_undo = ttk.Button(btn_row, text="Отменить последнее применение",
                                   command=self._on_undo, state="disabled")
        self.btn_undo.pack(side="left", padx=(8, 0))
        self.btn_report = ttk.Button(btn_row, text="Сохранить отчёт…",
                                     command=self._on_save_report, state="disabled")
        self.btn_report.pack(side="left", padx=(8, 0))
        self.btn_help = ttk.Button(btn_row, text="Справка (F1)", command=self._open_help)
        self.btn_help.pack(side="right")
        self.btn_about = ttk.Button(btn_row, text="О программе", command=self._show_about)
        self.btn_about.pack(side="right", padx=(8, 0))
        self.btn_cancel = ttk.Button(btn_row, text="Отмена", command=self._on_cancel,
                                     state="disabled")
        self.btn_cancel.pack(side="right", padx=(8, 0))

        # Строка 2: полоса прогресса и процент. Строка 3 (ниже): текст этапа и
        # текущий файл — отдельная строка, чтобы ничего не перекрывалось.
        prog_row = ttk.Frame(bar)
        prog_row.pack(fill="x", pady=(2, 0))
        self.progress = ttk.Progressbar(prog_row, mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True)
        self.progress_percent_label = ttk.Label(
            prog_row, textvariable=self.progress_percent_var, width=18, anchor="e")
        self.progress_percent_label.pack(side="left", padx=(8, 0))
        self.progress_info_label = ttk.Label(
            bar, textvariable=self.progress_text, anchor="w", foreground="#555555")
        self.progress_info_label.pack(fill="x", pady=(2, 0))

        # --- Вкладки -------------------------------------------------------
        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill="both", expand=True, pady=(2, 0))

        self.tab_plan = ttk.Frame(self.notebook)
        self.tab_meters = ttk.Frame(self.notebook)
        self.tab_history = ttk.Frame(self.notebook)
        self.tab_dup = ttk.Frame(self.notebook)
        self.tab_prob = ttk.Frame(self.notebook)
        self.tab_log = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_plan, text="План")
        self.notebook.add(self.tab_meters, text="Счётчики")
        self.notebook.add(self.tab_history, text="История")
        self.notebook.add(self.tab_dup, text="Дубликаты")
        self.notebook.add(self.tab_prob, text="Проблемные")
        self.notebook.add(self.tab_log, text="Журнал")

        # --- Вкладка «План»: поиск, фильтр категорий, миниатюры ------------
        plan_tools = ttk.Frame(self.tab_plan)
        plan_tools.pack(fill="x", padx=4, pady=(4, 2))
        ttk.Label(plan_tools, text="Поиск:").pack(side="left")
        self.search_entry = ttk.Entry(plan_tools, textvariable=self.search_var, width=34)
        self.search_entry.pack(side="left", padx=(4, 10))
        ttk.Label(plan_tools, text="Категория:").pack(side="left")
        self.filter_cat_combo = ttk.Combobox(
            plan_tools, textvariable=self.filter_cat_var, state="readonly", width=15,
            values=(SEARCH_ALL_CATEGORIES, *CATEGORIES))
        self.filter_cat_combo.pack(side="left", padx=(4, 8))
        self.btn_clear_filter = ttk.Button(plan_tools, text="Очистить",
                                           command=self._clear_plan_filter)
        self.btn_clear_filter.pack(side="left")
        self.chk_thumbs = ttk.Checkbutton(
            plan_tools, text="Миниатюры", variable=self.opt_thumbs,
            state="normal" if THUMB_OK else "disabled")
        self.chk_thumbs.pack(side="left", padx=(12, 0))
        ttk.Label(plan_tools, textvariable=self.plan_shown_var,
                  foreground="#555555").pack(side="right")

        self.tree_plan = self._make_tree(
            self.tab_plan,
            columns=("source", "dest", "category", "date", "date_source", "size", "reason"),
            headings=(
                ("Файл в исходной папке", 195, "w"),
                ("Куда будет скопирован / перемещён", 235, "w"),
                ("Категория", 80, "w"),
                ("Дата съёмки", 112, "center"),
                ("Откуда дата", 95, "center"),
                ("Размер", 65, "e"),
                ("Примечание", 235, "w"),
            ),
            thumbnails=True,
        )
        self.tree_plan.bind("<Double-1>", self._on_plan_double_click)
        self.tree_plan.tag_configure(CAT_SHOT, foreground="#1a5fb4")
        self.tree_plan.tag_configure(CAT_VIDEO, foreground="#6a1b9a")
        self.tree_plan.tag_configure(CAT_DUP, foreground="#9a5b00")
        self.tree_plan.tag_configure(CAT_SIMILAR, foreground="#006b7a")
        self.tree_plan.tag_configure(CAT_PROBLEM, foreground="#b00020")
        self.tree_plan.tag_configure(CAT_METER, foreground="#0b6e4f")
        self.tree_plan.tag_configure(CAT_RECEIPT, foreground="#8a4b00")
        self.tree_plan.tag_configure(CAT_DOC, foreground="#5b3a8c")
        self.tree_plan.tag_configure(CAT_LOW, foreground="#777777")

        self.tree_meters = self._make_tree(
            self.tab_meters,
            columns=("source", "dest", "kind", "readings", "score", "signs", "ocr"),
            headings=(
                ("Файл", 160, "w"),
                ("Куда", 210, "w"),
                ("Тип", 85, "w"),
                ("Показания (кандидаты)", 120, "w"),
                ("Балл", 45, "e"),
                ("Признаки", 150, "w"),
                ("Распознанный текст (OCR)", 300, "w"),
            ),
        )
        self.tree_meters.bind("<Double-1>", self._on_meter_double_click)
        self.tree_meters.tag_configure("meter", foreground="#0b6e4f")

        self.tree_dup = self._make_tree(
            self.tab_dup,
            columns=("source", "dest", "reason", "size"),
            headings=(
                ("Файл в исходной папке", 230, "w"),
                ("Куда: _Дубликаты\\…", 270, "w"),
                ("Совпадает с", 360, "w"),
                ("Размер", 80, "e"),
            ),
        )
        self.tree_prob = self._make_tree(
            self.tab_prob,
            columns=("source", "full", "problem", "size"),
            headings=(
                ("Файл", 240, "w"),
                ("Полный путь", 400, "w"),
                ("Проблема", 240, "w"),
                ("Размер", 80, "e"),
            ),
        )
        self.tree_prob.tag_configure("problem", foreground="#b00020")

        # --- Вкладка «История»: показания счётчиков по месяцам -------------
        hist_top = ttk.Frame(self.tab_history)
        hist_top.pack(fill="x", padx=6, pady=(6, 2))
        ttk.Label(hist_top, text="Адрес:").pack(side="left")
        self.cb_hist_address = ttk.Combobox(
            hist_top, textvariable=self.hist_address_var, state="readonly",
            width=30, values=(HIST_ALL_ADDRESSES,))
        self.cb_hist_address.pack(side="left", padx=(4, 12))
        ttk.Label(hist_top, text="Тип счётчика:").pack(side="left")
        self.cb_hist_kind = ttk.Combobox(
            hist_top, textvariable=self.hist_kind_var, state="readonly",
            width=16, values=(HIST_ALL_KINDS,))
        self.cb_hist_kind.pack(side="left", padx=(4, 12))
        self.btn_hist_refresh = ttk.Button(hist_top, text="Обновить",
                                           command=self._refresh_history)
        self.btn_hist_refresh.pack(side="left")
        ttk.Label(hist_top,
                  text="CSV: _Журнал\\" + METER_REGISTRY_NAME,
                  foreground="#666666").pack(side="right")

        self.hist_summary_label = ttk.Label(
            self.tab_history, textvariable=self.hist_summary_var, anchor="w",
            justify="left", wraplength=1140, foreground="#333333")
        self.hist_summary_label.pack(fill="x", padx=6, pady=(2, 4))

        self.hist_chart = tk.Canvas(
            self.tab_history, height=118, background="#ffffff",
            highlightthickness=1, highlightbackground="#d0d0d0")
        self.hist_chart.pack(fill="x", padx=6, pady=(0, 4))
        self.hist_chart.bind("<Configure>", self._on_history_canvas_configure)

        self.tree_history = self._make_tree(
            self.tab_history,
            columns=("month", "address", "kind", "readings", "delta", "value", "count"),
            headings=(
                ("Месяц", 100, "w"),
                ("Адрес", 180, "w"),
                ("Тип", 85, "w"),
                ("Показания (последняя запись месяца)", 190, "w"),
                ("Расход к пред. месяцу", 120, "e"),
                ("Значение", 75, "e"),
                ("Записей", 55, "center"),
            ),
            height=3,
        )

        log_frame = ttk.Frame(self.tab_log)
        log_frame.pack(fill="both", expand=True)
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, wrap="word", state="disabled", height=8,
                                font=("Consolas", 10), relief="flat", padx=8, pady=6)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

        # --- Строка состояния ---------------------------------------------
        status = ttk.Frame(outer)
        status.pack(fill="x", pady=(2, 0))
        ttk.Label(status, textvariable=self.summary_var).pack(anchor="w")
        ttk.Label(status, textvariable=self.status_var, foreground="#555555").pack(anchor="w")

    def _make_tree(self, parent, columns, headings, thumbnails: bool = False,
                   height: int = 4) -> ttk.Treeview:
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(
            frame, columns=columns,
            show="tree headings" if thumbnails else "headings",
            selectmode="browse",
            height=height,
            **({"style": "Plan.Treeview"} if thumbnails else {}),
        )
        if thumbnails:
            tree.heading("#0", text="Фото", anchor="center")
            tree.column("#0", width=THUMB_SIZE[0] + 10, minwidth=THUMB_SIZE[0] + 10,
                        stretch=False, anchor="center")
        for col, (title, width, anchor) in zip(columns, headings):
            tree.heading(col, text=title, anchor=anchor)
            tree.column(col, width=width, minwidth=60, anchor=anchor, stretch=True)
        vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        return tree

    # ------------------------------------------------------------------
    # Настройки
    # ------------------------------------------------------------------
    @staticmethod
    def _num_to_text(value) -> str:
        """Число из настроек → текст поля ввода (0 и пустое значение — пусто)."""
        try:
            number = float(value or 0)
        except (TypeError, ValueError):
            return ""
        if not number or number < 0 or not math.isfinite(number):
            return ""
        return f"{number:g}"

    @staticmethod
    def _safe_float(text: str) -> float:
        """Безопасный разбор поля размера: при ошибке возвращает 0 (проверка — в _on_scan)."""
        text = (text or "").strip().replace(",", ".")
        if not text:
            return 0.0
        try:
            value = float(text)
        except ValueError:
            return 0.0
        if not math.isfinite(value) or value < 0:
            return 0.0
        return value

    def _load_settings(self) -> None:
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        self.source_var.set(str(data.get("source", "")))
        self.dest_var.set(str(data.get("dest", "")))
        self.opt_dup.set(bool(data.get("detect_duplicates", True)))
        self.opt_shots.set(bool(data.get("separate_screenshots", True)))
        self.opt_video.set(bool(data.get("include_videos", True)))
        self.opt_problems.set(bool(data.get("report_problems", True)))
        mode = data.get("mode", MODE_COPY)
        self.mode_var.set(mode if mode in (MODE_COPY, MODE_MOVE) else MODE_COPY)
        # Новые поля: старые settings.json без них читаются со значениями по умолчанию.
        self.opt_photos.set(bool(data.get("include_photos", True)))
        self.opt_raw.set(bool(data.get("include_raw", True)))
        self.opt_include_shots.set(bool(data.get("include_screenshots", True)))
        self.date_from_var.set(str(data.get("date_from") or ""))
        self.date_to_var.set(str(data.get("date_to") or ""))
        self.min_size_var.set(self._num_to_text(data.get("min_size_mb", 0)))
        self.max_size_var.set(self._num_to_text(data.get("max_size_mb", 0)))
        self.camera_var.set(str(data.get("camera_filter") or ""))
        self.name_filter_var.set(str(data.get("name_filter") or ""))
        self.exclude_var.set(str(data.get("exclude_filter") or ""))
        self.opt_visual.set(bool(data.get("visual_analysis", True)) and self._visual_ok)
        self.opt_ocr.set(bool(data.get("use_ocr", True)))
        self.opt_docs.set(bool(data.get("detect_documents", True)))
        self.opt_low.set(bool(data.get("separate_low_value", True)))
        self.opt_receipts.set(bool(data.get("separate_receipts", self.opt_docs.get())))
        self.opt_meters.set(bool(data.get("separate_meters", self.opt_docs.get())))
        self.opt_blurry.set(bool(data.get("separate_blurry", self.opt_low.get())))
        self.opt_dark.set(bool(data.get("separate_dark", self.opt_low.get())))
        self.opt_overexposed.set(bool(data.get("separate_overexposed", self.opt_low.get())))
        self.opt_blank.set(bool(data.get("separate_blank", self.opt_low.get())))
        self.opt_similar.set(bool(data.get("find_similar", True)))
        layout = str(data.get("folder_layout") or core.LAYOUT_YEAR_MONTH)
        if layout not in core.LAYOUTS:
            layout = core.LAYOUT_YEAR_MONTH
        self.folder_layout_var.set(core.LAYOUT_TITLES[layout])
        self.meter_address_var.set(str(data.get("meter_address") or ""))
        self.opt_thumbs.set(bool(data.get("show_thumbnails", True)) and bool(THUMB_OK))

    def _save_settings(self) -> None:
        data = {
            "source": self.source_var.get().strip(),
            "dest": self.dest_var.get().strip(),
            "detect_duplicates": bool(self.opt_dup.get()),
            "separate_screenshots": bool(self.opt_shots.get()),
            "include_videos": bool(self.opt_video.get()),
            "report_problems": bool(self.opt_problems.get()),
            "mode": self.mode_var.get(),
            "include_photos": bool(self.opt_photos.get()),
            "include_raw": bool(self.opt_raw.get()),
            "include_screenshots": bool(self.opt_include_shots.get()),
            "date_from": self.date_from_var.get().strip(),
            "date_to": self.date_to_var.get().strip(),
            "min_size_mb": self._safe_float(self.min_size_var.get()),
            "max_size_mb": self._safe_float(self.max_size_var.get()),
            "camera_filter": self.camera_var.get().strip(),
            "name_filter": self.name_filter_var.get().strip(),
            "exclude_filter": self.exclude_var.get().strip(),
            "visual_analysis": bool(self.opt_visual.get()),
            "use_ocr": bool(self.opt_ocr.get()),
            "detect_documents": bool(self.opt_docs.get()),
            "separate_low_value": bool(self.opt_blurry.get() or self.opt_dark.get()
                                       or self.opt_overexposed.get() or self.opt_blank.get()),
            "separate_documents": bool(self.opt_docs.get()),
            "separate_receipts": bool(self.opt_receipts.get()),
            "separate_meters": bool(self.opt_meters.get()),
            "separate_blurry": bool(self.opt_blurry.get()),
            "separate_dark": bool(self.opt_dark.get()),
            "separate_overexposed": bool(self.opt_overexposed.get()),
            "separate_blank": bool(self.opt_blank.get()),
            "find_similar": bool(self.opt_similar.get()),
            "folder_layout": self._folder_layout_code(),
            "meter_address": self.meter_address_var.get().strip(),
            "show_thumbnails": bool(self.opt_thumbs.get()),
        }
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Журнал (вкладка)
    # ------------------------------------------------------------------
    def _log(self, message: str) -> None:
        line = f"[{datetime.now():%H:%M:%S}] {message}\n"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------------
    # Меню и справка
    # ------------------------------------------------------------------
    def _build_menu(self) -> None:
        menubar = tk.Menu(self)
        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Сканировать и построить план…",
                              command=self._on_scan)
        file_menu.add_command(label="Пакетная обработка папок…",
                              command=self._choose_batch_sources)
        file_menu.add_separator()
        file_menu.add_command(label="Выход", command=self._on_close)
        menubar.add_cascade(label="Файл", menu=file_menu)
        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="Руководство пользователя", accelerator="F1",
                              command=self._open_help)
        help_menu.add_command(label="О программе", command=self._show_about)
        menubar.add_cascade(label="Справка", menu=help_menu)
        self.configure(menu=menubar)
        self._menubar = menubar
        self._menu_file = file_menu
        self._menu_help = help_menu

    def _show_about(self) -> None:
        win = tk.Toplevel(self)
        win.title("О программе")
        win.resizable(False, False)
        win.transient(self)
        body = ttk.Frame(win, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=APP_TITLE, font=("Segoe UI", 15, "bold")).pack(anchor="w")
        ttk.Label(body, text=f"Версия {__version__} · выпуск {RELEASE_DATE}").pack(
            anchor="w", pady=(2, 12))
        ttk.Label(
            body, justify="left",
            text="Безопасная сортировка фотографий и видео с предварительным планом,\n"
                 "OCR, поиском точных дубликатов и похожих кадров, отчётами и отменой."
        ).pack(anchor="w")
        ttk.Separator(body).pack(fill="x", pady=12)
        ttk.Label(body, text=f"Автор: {AUTHOR}").pack(anchor="w")
        ttk.Label(body, text=COPYRIGHT).pack(anchor="w")
        ttk.Label(body, text=f"Лицензия: {LICENSE}").pack(anchor="w")
        ttk.Label(body, text="Официальная страница и новые версии:").pack(
            anchor="w", pady=(10, 0))
        link = tk.Label(body, text=HOMEPAGE, fg="#0563c1", cursor="hand2",
                        font=("Segoe UI", 10, "underline"))
        link.pack(anchor="w")
        link.bind("<Button-1>", lambda _e: webbrowser.open(HOMEPAGE))
        pypi_link = tk.Label(body, text=PYPI_URL, fg="#0563c1", cursor="hand2",
                             font=("Segoe UI", 10, "underline"))
        pypi_link.pack(anchor="w", pady=(3, 0))
        pypi_link.bind("<Button-1>", lambda _e: webbrowser.open(PYPI_URL))
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(16, 0))
        ttk.Button(buttons, text="Открыть страницу",
                   command=lambda: webbrowser.open(HOMEPAGE)).pack(side="left")
        ttk.Button(buttons, text="Открыть PyPI",
                   command=lambda: webbrowser.open(PYPI_URL)).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Копировать ссылку",
                   command=lambda: (self.clipboard_clear(),
                                    self.clipboard_append(HOMEPAGE))).pack(side="left", padx=8)
        ttk.Button(buttons, text="Закрыть", command=win.destroy).pack(side="right")
        win.bind("<Escape>", lambda _e: win.destroy())
        win.update_idletasks()
        try:
            x = self.winfo_rootx() + (self.winfo_width() - win.winfo_reqwidth()) // 2
            y = self.winfo_rooty() + (self.winfo_height() - win.winfo_reqheight()) // 2
            win.geometry(f"+{max(0, x)}+{max(0, y)}")
        except tk.TclError:
            pass
        win.grab_set()

    def _on_help_key(self, _event=None):
        self._open_help()
        return "break"

    def _open_help(self) -> None:
        if self._help_window is not None:
            try:
                if self._help_window.winfo_exists():
                    self._help_window.deiconify()
                    self._help_window.lift()
                    self._help_window.focus_set()
                    return
            except tk.TclError:
                pass
            self._help_window = None
            self._help_text_widget = None
        win = tk.Toplevel(self)
        win.title(f"Справка — {APP_TITLE} {__version__}")
        win.geometry("920x700")
        win.minsize(640, 420)
        outer = ttk.Frame(win, padding=10)
        outer.pack(fill="both", expand=True)
        outer.rowconfigure(0, weight=1)
        outer.columnconfigure(0, weight=1)
        text = tk.Text(outer, wrap="word", state="normal", relief="flat",
                       padx=12, pady=10, font=("Segoe UI", 10),
                       background="#fbfbfb")
        text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(outer, orient="vertical", command=text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        text.configure(yscrollcommand=scroll.set)
        text.insert("1.0", HELP_TEXT)
        text.mark_set("insert", "1.0")
        text.configure(state="disabled")
        text.tag_configure("h1", font=("Segoe UI", 12, "bold"), spacing1=10, spacing3=4)
        text.tag_configure("h2", font=("Segoe UI", 10, "bold"), spacing1=6, spacing3=2)
        # Подсвечиваем заголовки разделов для навигации по руководству.
        for kind, title in HELP_SECTIONS:
            if kind not in ("h1", "h2") or not title:
                continue
            start = text.search(title, "1.0", stopindex="end")
            if start:
                end = f"{start}+{len(title)}c"
                text.tag_add(kind, start, end)
        bottom = ttk.Frame(outer)
        bottom.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(bottom, text="В начало", command=lambda: text.yview_moveto(0.0)).pack(side="left")
        ttk.Button(bottom, text="Закрыть", command=self._close_help).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", self._close_help)
        win.bind("<Escape>", lambda _e: self._close_help())
        self._help_window = win
        self._help_text_widget = text

    def _close_help(self) -> None:
        win = self._help_window
        self._help_window = None
        self._help_text_widget = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    # ------------------------------------------------------------------
    # Выбор папок и параметры
    # ------------------------------------------------------------------
    def _browse_source(self) -> None:
        initial = self.source_var.get().strip()
        initial = initial if os.path.isdir(initial) else str(Path.home())
        folder = filedialog.askdirectory(title="Выберите исходную папку с фотографиями",
                                         initialdir=initial, mustexist=True)
        if not folder:
            return
        folder = os.path.normpath(folder)
        self.source_var.set(folder)
        if not self.dest_var.get().strip():
            src = Path(folder)
            if src.parent != src:
                self.dest_var.set(str(src.parent / f"{src.name} (отсортировано)"))

    def _browse_dest(self) -> None:
        initial = self.dest_var.get().strip()
        if not initial or not os.path.isdir(initial):
            src = self.source_var.get().strip()
            initial = os.path.dirname(src) if src and os.path.isdir(os.path.dirname(src)) else str(Path.home())
        folder = filedialog.askdirectory(title="Выберите папку для отсортированных файлов",
                                         initialdir=initial, mustexist=False)
        if folder:
            self.dest_var.set(os.path.normpath(folder))

    def _choose_batch_sources(self) -> None:
        """Выбирает несколько папок последовательно и запускает пакетный диалог."""
        selected: list[Path] = []
        initial = self.source_var.get().strip() or str(Path.home())
        while True:
            folder = filedialog.askdirectory(
                title="Выберите исходную папку (Отмена — закончить выбор)",
                initialdir=initial, mustexist=True, parent=self)
            if not folder:
                break
            path = Path(folder)
            if path not in selected:
                selected.append(path)
            initial = str(path.parent)
            if not messagebox.askyesno(
                    "Пакетная обработка", "Добавить ещё одну исходную папку?",
                    parent=self):
                break
        if not selected:
            return
        self.batch_sources = selected
        dest = filedialog.askdirectory(
            title="Общая папка для результатов пакетной обработки",
            initialdir=self.dest_var.get().strip() or str(selected[0].parent),
            mustexist=False, parent=self)
        if not dest:
            return
        self.dest_var.set(os.path.normpath(dest))
        lines = [f"• {src} → {batch_mod.destination_for(src, dest)}" for src in selected]
        apply_now = messagebox.askyesno(
            "Пакетная обработка",
            f"Выбрано папок: {len(selected)}\n\n" + "\n".join(lines[:8])
            + ("\n…" if len(lines) > 8 else "")
            + "\n\nДа — построить и сразу применить планы.\n"
              "Нет — только построить планы и сохранить отчёты.",
            parent=self)
        options = self._gather_options()
        if apply_now and not messagebox.askyesno(
                "Подтверждение", "Начать пакетную обработку?", parent=self):
            return

        def work(q: queue.Queue, cancel: threading.Event) -> None:
            result = batch_mod.run_batch(
                selected, Path(dest), options, apply=apply_now,
                progress=lambda *a: q.put(("progress", a)), cancel=cancel)
            q.put(("batch_done", result))

        self._start_worker(work)

    def _gather_options(self) -> Options:
        mode = self.mode_var.get()
        return Options(
            detect_duplicates=bool(self.opt_dup.get()),
            separate_screenshots=bool(self.opt_shots.get()),
            include_videos=bool(self.opt_video.get()),
            report_problems=bool(self.opt_problems.get()),
            mode=mode if mode in (MODE_COPY, MODE_MOVE) else MODE_COPY,
            include_photos=bool(self.opt_photos.get()),
            include_raw=bool(self.opt_raw.get()),
            include_screenshots=bool(self.opt_include_shots.get()),
            date_from=self.date_from_var.get().strip(),
            date_to=self.date_to_var.get().strip(),
            min_size_mb=self._safe_float(self.min_size_var.get()),
            max_size_mb=self._safe_float(self.max_size_var.get()),
            camera_filter=self.camera_var.get().strip(),
            name_filter=self.name_filter_var.get().strip(),
            exclude_filter=self.exclude_var.get().strip(),
            visual_analysis=bool(self.opt_visual.get() and self._visual_ok),
            use_ocr=bool(self.opt_ocr.get() and self._ocr_ok),
            detect_documents=bool(self.opt_docs.get()),
            separate_low_value=bool(self.opt_blurry.get() or self.opt_dark.get()
                                    or self.opt_overexposed.get() or self.opt_blank.get()),
            separate_documents=bool(self.opt_docs.get()),
            separate_receipts=bool(self.opt_receipts.get()),
            separate_meters=bool(self.opt_meters.get()),
            separate_blurry=bool(self.opt_blurry.get()),
            separate_dark=bool(self.opt_dark.get()),
            separate_overexposed=bool(self.opt_overexposed.get()),
            separate_blank=bool(self.opt_blank.get()),
            find_similar=bool(self.opt_similar.get()),
            folder_layout=self._folder_layout_code(),
            meter_address=self.meter_address_var.get().strip(),
        )

    def _folder_layout_code(self) -> str:
        selected = self.folder_layout_var.get()
        for code, title in core.LAYOUT_TITLES.items():
            if selected in (code, title):
                return code
        return core.LAYOUT_YEAR_MONTH

    def _signature(self) -> tuple:
        o = self._gather_options()
        option_values = tuple(getattr(o, f.name) for f in dataclasses.fields(Options))
        return (
            os.path.normcase(self.source_var.get().strip()),
            os.path.normcase(self.dest_var.get().strip()),
            option_values,
        )

    def _plan_valid(self) -> bool:
        return (self.plan is not None and self.plan_signature is not None
                and self.plan_signature == self._signature())

    def _on_form_changed(self, *_args) -> None:
        if not self.busy:
            self._update_visual_controls()
            self._refresh_buttons()

    def _update_visual_controls(self) -> None:
        """Включает/выключает зависимые галочки и обновляет подсказку про анализ."""
        self.chk_visual.configure(state="normal" if self._visual_ok else "disabled")
        visual_on = bool(self.opt_visual.get() and self._visual_ok)
        self.chk_ocr.configure(state="normal" if (visual_on and self._ocr_ok) else "disabled")
        for chk in (self.chk_docs, self.chk_receipts, self.chk_meters,
                    self.chk_low, self.chk_blurry, self.chk_dark,
                    self.chk_overexposed, self.chk_blank, self.chk_similar):
            chk.configure(state="normal" if visual_on else "disabled")
        if not self._visual_ok:
            hint = ("Визуальный анализ недоступен: не установлены numpy и/или Pillow "
                    "(pip install -r requirements.txt).")
        elif not visual_on:
            hint = ("Визуальный анализ выключен — подходящие изображения попадут в обычные "
                    "папки по дате.")
        else:
            engine = ocr_mod.engine_info()
            if engine:
                hint = (f"OCR: {engine}. Текст ищется на обычных фото, документах и "
                        "скриншотах; чеки, счётчики и похожие кадры (pHash) определяются "
                        "по изображению.")
            else:
                hint = ("OCR недоступен (нужны пакеты winrt-* из requirements.txt или Tesseract): "
                        "документы, чеки и показания счётчиков по тексту не распознаются; "
                        "качество снимков и похожие кадры определяются по пикселям.")
        try:
            self.visual_hint.configure(text=hint)
        except tk.TclError:
            pass

    def _validate_filters(self) -> bool:
        """Проверяет поля фильтров; при ошибке показывает сообщение и возвращает False."""
        try:
            d_from = core.parse_filter_date(self.date_from_var.get())
            d_to = core.parse_filter_date(self.date_to_var.get())
        except ValueError as exc:
            messagebox.showwarning("Неверная дата", str(exc), parent=self)
            return False
        if d_from is not None and d_to is not None and d_from > d_to:
            messagebox.showwarning("Неверный период",
                                   "Дата начала периода позже даты окончания.", parent=self)
            return False
        sizes: list[float] = []
        for title, var in (("минимальный размер", self.min_size_var),
                           ("максимальный размер", self.max_size_var)):
            text = var.get().strip().replace(",", ".")
            if not text:
                sizes.append(0.0)
                continue
            try:
                value = float(text)
            except ValueError:
                messagebox.showwarning(
                    "Неверный размер",
                    f"Поле «{title}» должно быть числом в мегабайтах, например 2 или 0,5.",
                    parent=self)
                return False
            if not math.isfinite(value) or value < 0:
                messagebox.showwarning(
                    "Неверный размер",
                    f"Поле «{title}» должно быть неотрицательным числом.", parent=self)
                return False
            sizes.append(value)
        if sizes[0] > 0 and sizes[1] > 0 and sizes[0] > sizes[1]:
            messagebox.showwarning("Неверный размер",
                                   "Минимальный размер больше максимального.", parent=self)
            return False
        return True

    def _refresh_buttons(self) -> None:
        if self.busy:
            self.btn_scan.configure(state="disabled")
            self.btn_apply.configure(state="disabled")
            self.btn_undo.configure(state="disabled")
            self.btn_report.configure(state="disabled")
            self.btn_cancel.configure(state="normal")
            return
        self.btn_scan.configure(state="normal")
        self.btn_cancel.configure(state="disabled")
        self.btn_apply.configure(state="normal" if self._plan_valid() else "disabled")
        self.btn_report.configure(state="normal" if self.plan is not None else "disabled")
        has_journal = False
        dest = self.dest_var.get().strip()
        if dest and os.path.isdir(dest):
            try:
                has_journal = core.find_last_journal(Path(dest)) is not None
            except OSError:
                has_journal = False
        self.btn_undo.configure(state="normal" if has_journal else "disabled")

    # ------------------------------------------------------------------
    # Фоновый воркер
    # ------------------------------------------------------------------
    def _start_worker(self, work) -> None:
        if self.busy:
            return
        self.busy = True
        self._cancel_event = threading.Event()
        self._queue = queue.Queue()
        self._pending_scan = "__none__"
        self._pending_apply = None
        self._pending_undo = None
        self._pending_batch = None
        self._pending_error = None
        self._reset_progress()
        self._refresh_buttons()

        def runner() -> None:
            try:
                work(self._queue, self._cancel_event)
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))
            finally:
                self._queue.put(("finished", None))

        self._worker = threading.Thread(target=runner, daemon=True)
        self._worker.start()
        if not self._polling:
            self._polling = True
            self.after(60, self._poll_queue)

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "progress":
                    self._handle_progress(*payload)
                elif kind == "scan_done":
                    self._pending_scan = payload
                elif kind == "apply_done":
                    self._pending_apply = payload
                elif kind == "undo_done":
                    self._pending_undo = payload
                elif kind == "batch_done":
                    self._pending_batch = payload
                elif kind == "error":
                    self._pending_error = payload
                elif kind == "finished":
                    self._finish_worker()
        except queue.Empty:
            pass
        if self._polling:
            self.after(60, self._poll_queue)

    def _reset_progress(self) -> None:
        self.progress.configure(mode="determinate", maximum=100, value=0)
        self.progress_percent_var.set("")
        self.progress_text.set("")

    def _handle_progress(self, stage: str, done: int, total: int, current: str) -> None:
        if total > 0:
            value = min(done, total)
            self.progress.configure(mode="determinate", maximum=total, value=value)
            percent = int(round(value * 100 / total))
            self.progress_percent_var.set(f"{percent}% ({done} из {total})")
            info = f"{stage}: {done} / {total}"
        else:
            self.progress.configure(mode="determinate", maximum=100, value=0)
            self.progress_percent_var.set("")
            info = stage
        short = current if len(current) <= 90 else "…" + current[-89:]
        if short:
            info += f" — {short}"
        self.progress_text.set(info)
        self.status_var.set(f"{stage}: {short}" if short else stage)

    def _finish_worker(self) -> None:
        self.busy = False
        self._polling = False
        self._reset_progress()
        error = self._pending_error
        scan_result = self._pending_scan
        apply_result = self._pending_apply
        undo_result = self._pending_undo
        batch_result = self._pending_batch
        self._pending_error = None
        self._pending_scan = "__none__"
        self._pending_apply = None
        self._pending_undo = None
        self._pending_batch = None

        if error:
            self._log(f"ОШИБКА: {error}")
            self.status_var.set("Произошла ошибка.")
            self._refresh_buttons()
            messagebox.showerror("Ошибка", error, parent=self)
            return

        if scan_result != "__none__":
            if scan_result is None:
                self._log("Сканирование отменено пользователем.")
                self.status_var.set("Сканирование отменено.")
                self._refresh_buttons()
            else:
                self._show_plan(scan_result)
            return

        if apply_result is not None:
            self._after_apply(apply_result)
            return

        if undo_result is not None:
            self._after_undo(undo_result)
            return

        if batch_result is not None:
            ok = [item for item in batch_result.items if not item.error]
            errors = [item for item in batch_result.items if item.error]
            for item in batch_result.items:
                if item.error:
                    self._log(f"Пакет: ОШИБКА {item.source}: {item.error}")
                else:
                    action = "применён" if item.result else "план построен"
                    self._log(f"Пакет: {item.source} → {item.destination}: {action}")
                    if item.plan:
                        report = item.destination / core.JOURNAL_DIR / "Пакетный_план.txt"
                        try:
                            report.parent.mkdir(parents=True, exist_ok=True)
                            report.write_text(core.build_report(item.plan, item.result), encoding="utf-8")
                        except OSError as exc:
                            self._log(f"Не удалось сохранить пакетный отчёт: {exc}")
            self.status_var.set(f"Пакет завершён: успешно {len(ok)}, ошибок {len(errors)}.")
            messagebox.showinfo(
                "Пакетная обработка завершена",
                f"Обработано папок: {len(batch_result.items)}\n"
                f"Успешно: {len(ok)}\nОшибок: {len(errors)}",
                parent=self)
            self._refresh_buttons()
            return

        self._refresh_buttons()

    # ------------------------------------------------------------------
    # Сканирование и отображение плана
    # ------------------------------------------------------------------
    def _on_scan(self) -> None:
        if self.busy:
            return
        source = self.source_var.get().strip()
        dest = self.dest_var.get().strip()
        if not source:
            messagebox.showwarning("Не выбрана папка", "Укажите исходную папку с фотографиями.", parent=self)
            return
        if not dest:
            messagebox.showwarning("Не выбрана папка", "Укажите папку назначения.", parent=self)
            return
        source_p, dest_p = Path(source), Path(dest)
        if not source_p.is_dir():
            messagebox.showerror("Ошибка", f"Исходная папка не найдена:\n{source}", parent=self)
            return
        if _norm(source_p) == _norm(dest_p):
            messagebox.showerror("Ошибка", "Исходная папка и папка назначения не должны совпадать.\n"
                                          "Выберите для результата отдельную папку.", parent=self)
            return
        if dest_p.exists() and not dest_p.is_dir():
            messagebox.showerror("Ошибка", f"Путь назначения не является папкой:\n{dest}", parent=self)
            return
        if not self._validate_filters():
            return

        options = self._gather_options()
        signature = self._signature()
        self._save_settings()

        self.plan = None
        self.plan_signature = None
        self.apply_result = None
        self._clear_trees()
        self.summary_var.set("")
        self.status_var.set("Сканирование…")
        self._log(f"Сканирование: «{source_p}» → «{dest_p}»")
        self._log("Параметры: " + core.describe_options(options))
        filters_text = core.describe_filters(options)
        if filters_text:
            self._log("Фильтры отбора: " + filters_text)

        def work(q: queue.Queue, cancel: threading.Event) -> None:
            plan = core.scan_and_plan(
                source_p, dest_p, options,
                progress=lambda *a: q.put(("progress", a)),
                cancel=cancel,
            )
            q.put(("scan_done", plan))

        # Подменяем сигнатуру на момент запуска: пользователь может менять поля,
        # пока идёт сканирование — план будет относиться к старым параметрам.
        self._scan_signature = signature
        self._start_worker(work)

    def _cancel_job(self, attr: str) -> None:
        job = getattr(self, attr, None)
        if job is not None:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
            setattr(self, attr, None)

    def _clear_trees(self) -> None:
        self._cancel_job("_filter_job")
        self._cancel_thumb_job()
        self._clear_thumb_cache()
        for tree in (self.tree_plan, self.tree_meters, self.tree_dup, self.tree_prob):
            tree.delete(*tree.get_children())
        self.plan_shown_var.set("")
        self.notebook.tab(self.tab_plan, text="План")
        self.notebook.tab(self.tab_meters, text="Счётчики")
        self.notebook.tab(self.tab_dup, text="Дубликаты")
        self.notebook.tab(self.tab_prob, text="Проблемные")

    def _clear_thumb_cache(self) -> None:
        self._thumb_cache.clear()
        self._thumb_work = []

    def _cancel_thumb_job(self) -> None:
        self._thumb_gen += 1
        self._cancel_job("_thumb_job")

    # ------------------------------------------------------------------
    # Миниатюры, поиск и фильтр категорий в таблице плана
    # ------------------------------------------------------------------
    @staticmethod
    def _make_thumb(path: Path):
        """Создаёт миниатюру PhotoImage для файла; при ошибке возвращает None."""
        if not THUMB_OK or _PILImage is None or _PILImageTk is None:
            return None
        try:
            with _PILImage.open(path) as img:
                try:
                    img.draft("RGB", (THUMB_SIZE[0] * 4, THUMB_SIZE[1] * 4))
                except Exception:
                    pass
                rgb = img.convert("RGB")
                rgb.thumbnail(THUMB_SIZE, getattr(_PILImage, "Resampling",
                                                  _PILImage).LANCZOS)
                return _PILImageTk.PhotoImage(rgb)
        except Exception:
            return None

    def _schedule_thumb_load(self, indices: list[int] | None = None) -> None:
        self._cancel_thumb_job()
        if (not THUMB_OK or not self.opt_thumbs.get() or self.plan is None):
            self._thumb_work = []
            return
        if indices is None:
            indices = [int(iid) for iid in self.tree_plan.get_children("")
                       if str(iid).isdigit()]
        pending: list[int] = []
        for idx in indices:
            if 0 <= idx < len(self.plan.items) and idx not in self._thumb_cache:
                pending.append(idx)
        self._thumb_work = pending
        if not pending:
            return
        gen = self._thumb_gen
        try:
            self._thumb_job = self.after(10, lambda: self._thumb_batch(gen))
        except tk.TclError:
            self._thumb_job = None

    def _thumb_batch(self, gen: int) -> None:
        self._thumb_job = None
        if (gen != self._thumb_gen or not THUMB_OK or not self.opt_thumbs.get()
                or self.plan is None):
            return
        try:
            visible = set(self.tree_plan.get_children(""))
        except tk.TclError:
            return
        processed = 0
        while self._thumb_work and processed < THUMB_BATCH_ROWS:
            idx = self._thumb_work.pop(0)
            iid = str(idx)
            if iid not in visible:
                continue
            processed += 1
            if idx in self._thumb_cache:
                continue
            try:
                item = self.plan.items[idx]
            except IndexError:
                continue
            image = self._make_thumb(item.source)
            if image is None:
                self._thumb_cache[idx] = None  # type: ignore[assignment]
                continue
            self._thumb_cache[idx] = image
            try:
                self.tree_plan.item(iid, image=image)
            except tk.TclError:
                return
        if self._thumb_work and gen == self._thumb_gen:
            try:
                self._thumb_job = self.after(1, lambda: self._thumb_batch(gen))
            except tk.TclError:
                self._thumb_job = None

    def _on_thumbs_toggled(self, *_args) -> None:
        if not THUMB_OK:
            return
        if self.plan is None:
            return
        if self.opt_thumbs.get():
            self._schedule_thumb_load()
        else:
            self._cancel_thumb_job()
            for iid in self.tree_plan.get_children(""):
                try:
                    self.tree_plan.item(iid, image="")
                except tk.TclError:
                    pass

    def _on_plan_filter_changed(self, *_args) -> None:
        if self._filter_job is not None:
            try:
                self.after_cancel(self._filter_job)
            except tk.TclError:
                pass
        try:
            self._filter_job = self.after(120, self._apply_plan_filter)
        except tk.TclError:
            self._filter_job = None

    def _clear_plan_filter(self) -> None:
        if self.search_var.get():
            self.search_var.set("")
        if self.filter_cat_var.get() != SEARCH_ALL_CATEGORIES:
            self.filter_cat_var.set(SEARCH_ALL_CATEGORIES)
        self._apply_plan_filter()

    def _apply_plan_filter(self) -> None:
        self._cancel_job("_filter_job")
        if self.plan is None:
            self.plan_shown_var.set("")
            return
        query = self.search_var.get()
        category = self.filter_cat_var.get()
        terms = core.prepare_search_terms(query)
        shown: list[int] = []
        for idx, item in enumerate(self.plan.items):
            if core.item_matches(item, terms, category):
                shown.append(idx)
        total = len(self.plan.items)
        active = bool(terms) or (bool(category) and category != SEARCH_ALL_CATEGORIES)
        thumbs_on = bool(THUMB_OK and self.opt_thumbs.get())
        # Отсоединяем все строки и заново присоединяем подходящие в исходном
        # порядке (iid = индекс в plan.items, поэтому открытие по двойному
        # щелчку и миниатюры продолжают работать).
        for iid in list(self.tree_plan.get_children("")):
            self.tree_plan.detach(iid)
        for idx in shown:
            iid = str(idx)
            try:
                self.tree_plan.move(iid, "", "end")
                if thumbs_on:
                    image = self._thumb_cache.get(idx)
                    self.tree_plan.item(iid, image=image if image is not None else "")
                else:
                    self.tree_plan.item(iid, image="")
            except tk.TclError:
                continue
        if active:
            self.plan_shown_var.set(f"Показано: {len(shown)} из {total} (фильтр активен)")
            self.notebook.tab(self.tab_plan, text=f"План ({len(shown)} из {total})")
        else:
            self.plan_shown_var.set(f"Показано: {total} из {total}")
            self.notebook.tab(self.tab_plan, text=f"План ({total})")
        if thumbs_on and shown:
            self._schedule_thumb_load(shown)
        else:
            self._cancel_thumb_job()

    def _show_plan(self, plan: Plan) -> None:
        self._clear_trees()
        self.plan = plan
        # Сигнатура на момент запуска сканирования.
        self.plan_signature = getattr(self, "_scan_signature", self._signature())

        counts = plan.counts()
        to_apply = plan.to_apply()

        for i, it in enumerate(plan.items):
            dt = it.info.taken_at
            values = (
                str(it.rel_source),
                str(it.dest_rel) if it.dest_rel is not None else "— не копируется —",
                it.category,
                f"{dt:%d.%m.%Y %H:%M}" if dt else "",
                it.info.date_source,
                format_size(it.size),
                it.reason,
            )
            self.tree_plan.insert("", "end", iid=str(i), values=values, tags=(it.category,))
            if it.category == CAT_METER and it.visual is not None:
                vis = it.visual
                self.tree_meters.insert("", "end", iid=str(i), tags=("meter",), values=(
                    str(it.rel_source),
                    str(it.dest_rel) if it.dest_rel is not None else "—",
                    METER_FOLDERS.get(vis.meter_kind, "Другое"),
                    ", ".join(vis.readings) if vis.readings else "—",
                    f"{vis.meter_score:g}",
                    ", ".join(vis.meter_labels),
                    vis.ocr_text,
                ))

        for it in plan.duplicates():
            self.tree_dup.insert("", "end", values=(
                str(it.rel_source), str(it.dest_rel), it.reason, format_size(it.size)))
        for it in plan.problems():
            self.tree_prob.insert("", "end", tags=("problem",), values=(
                str(it.rel_source), str(it.source), it.reason, format_size(it.size)))

        meters_count = len(plan.meters())
        self.notebook.tab(self.tab_plan, text=f"План ({len(plan.items)})")
        self.notebook.tab(self.tab_meters, text=f"Счётчики ({meters_count})")
        self.notebook.tab(self.tab_dup, text=f"Дубликаты ({counts.get(CAT_DUP, 0)})")
        self.notebook.tab(self.tab_prob, text=f"Проблемные ({counts.get(CAT_PROBLEM, 0)})")
        self._apply_plan_filter()

        filtered = f" (отфильтровано {plan.filtered_out})" if plan.filtered_out else ""
        summary = (
            f"Найдено: {len(plan.items)}{filtered}  ·  фото {counts.get(CAT_PHOTO, 0)}  ·  "
            f"скриншоты {counts.get(CAT_SHOT, 0)}  ·  документы {counts.get(CAT_DOC, 0)}  ·  "
            f"чеки {counts.get(CAT_RECEIPT, 0)}  ·  счётчики {counts.get(CAT_METER, 0)}  ·  "
            f"неважное {counts.get(CAT_LOW, 0)}  ·  видео {counts.get(CAT_VIDEO, 0)}  ·  "
            f"похожие {counts.get(CAT_SIMILAR, 0)}  ·  дубликаты {counts.get(CAT_DUP, 0)}  ·  "
            f"проблемные {counts.get(CAT_PROBLEM, 0)}  ·  "
            f"к обработке {len(to_apply)} ({format_size(plan.total_bytes())})"
        )
        self.summary_var.set(summary)
        self._log("План построен. " + summary)
        if plan.filtered_out:
            details = ", ".join(
                f"{reason} — {cnt}" for reason, cnt in sorted(
                    plan.filter_reasons.items(), key=lambda kv: (-kv[1], kv[0]))
            )
            self._log(f"Отфильтровано файлов: {plan.filtered_out} ({details}).")
        for warning in plan.warnings:
            self._log("Внимание: " + warning)
        if len(plan.items) == 0:
            self.status_var.set("Подходящих файлов не найдено.")
        elif to_apply:
            self.status_var.set("План готов. Проверьте таблицу и нажмите «Применить план».")
        else:
            self.status_var.set("В плане нет файлов для копирования (только проблемные).")
        self._refresh_buttons()

    def _open_plan_item(self, iid: str) -> None:
        if self.plan is None:
            return
        try:
            item = self.plan.items[int(iid)]
        except (ValueError, IndexError):
            return
        try:
            if os.name == "nt":
                os.startfile(str(item.source))  # type: ignore[attr-defined]
        except OSError:
            pass

    def _on_plan_double_click(self, _event) -> None:
        selection = self.tree_plan.selection()
        if selection:
            self._open_plan_item(selection[0])

    def _on_meter_double_click(self, _event) -> None:
        selection = self.tree_meters.selection()
        if selection:
            self._open_plan_item(selection[0])

    # ------------------------------------------------------------------
    # Вкладка «История» показаний счётчиков
    # ------------------------------------------------------------------
    def _on_dest_changed(self, *_args) -> None:
        """При смене папки назначения перечитывает CSV показаний (с задержкой)."""
        if self._history_job is not None:
            try:
                self.after_cancel(self._history_job)
            except tk.TclError:
                pass
        try:
            self._history_job = self.after(250, self._refresh_history)
        except tk.TclError:
            self._history_job = None

    def _on_tab_changed(self, _event=None) -> None:
        try:
            current = self.notebook.select()
        except tk.TclError:
            return
        if current == str(self.tab_history):
            self._draw_history_chart()

    def _on_history_filter_changed(self, *_args) -> None:
        if not self._history_loading:
            self._render_history()

    def _on_history_canvas_configure(self, _event=None) -> None:
        self._draw_history_chart()

    def _refresh_history(self) -> None:
        self._cancel_job("_history_job")
        dest = self.dest_var.get().strip()
        records: list = []
        if dest:
            try:
                records = core.load_meter_history(dest)
            except Exception:
                records = []
        self._history_records = records
        addresses = sorted({r.address for r in records if r.address},
                           key=lambda s: str(s).casefold())
        present = {r.kind for r in records if r.kind}
        ordered: list[str] = []
        for title in ("Электричество", "Вода", "Газ", "Другое"):
            if title in present:
                ordered.append(title)
        ordered.extend(sorted(present - set(ordered), key=lambda s: str(s).casefold()))
        address_values = (HIST_ALL_ADDRESSES, *addresses)
        kind_values = (HIST_ALL_KINDS, *ordered)
        self.cb_hist_address.configure(values=address_values)
        self.cb_hist_kind.configure(values=kind_values)
        self._history_loading = True
        try:
            if self.hist_address_var.get() not in address_values:
                self.hist_address_var.set(HIST_ALL_ADDRESSES)
            if self.hist_kind_var.get() not in kind_values:
                self.hist_kind_var.set(HIST_ALL_KINDS)
        finally:
            self._history_loading = False
        self._render_history()

    def _render_history(self) -> None:
        address = self.hist_address_var.get() or HIST_ALL_ADDRESSES
        kind = self.hist_kind_var.get() or HIST_ALL_KINDS
        records = self._history_records
        selected = [
            r for r in records
            if (address == HIST_ALL_ADDRESSES or r.address == address)
            and (kind == HIST_ALL_KINDS or r.kind == kind)
        ]
        try:
            months = core.summarize_meter_history(selected)
        except Exception:
            months = []
        self._history_months = months
        self.tree_history.delete(*self.tree_history.get_children())
        for m in months:
            try:
                self.tree_history.insert("", "end", values=(
                    format_month(m.month),
                    m.address,
                    m.kind,
                    ", ".join(m.readings) if m.readings else "—",
                    format_number(m.delta),
                    format_number(m.value),
                    str(m.count),
                ))
            except tk.TclError:
                break
        # Ряды для графика: по каждому адресу и типу — значения по месяцам.
        groups: dict[tuple[str, str], list[tuple[str, float]]] = {}
        for m in months:
            if m.value is not None:
                groups.setdefault((m.address, m.kind), []).append((m.month, m.value))
        palette = ("#1a5fb4", "#0b6e4f", "#b00020", "#9a5b00",
                   "#6a1b9a", "#006b7a", "#8a4b00", "#444444")
        self._history_series = [
            (f"{addr} · {knd}", sorted(points, key=lambda p: p[0]),
             palette[i % len(palette)])
            for i, ((addr, knd), points) in enumerate(sorted(
                groups.items(), key=lambda kv: (kv[0][0].casefold(), kv[0][1])))
        ]

        if not records:
            summary = ("Показаний счётчиков пока нет. Они появятся здесь после применения "
                       "плана с файлами категории «Счётчик» (реестр _Журнал\\"
                       f"{METER_REGISTRY_NAME}).")
        elif not selected:
            summary = "По выбранному адресу и типу счётчика записей нет."
        else:
            try:
                sums = core.meter_summaries(selected, months)
            except Exception:
                sums = []
            pieces: list[str] = []
            for s in sums:
                text = (f"{s.address} · {s.kind}: "
                        f"{format_number(s.first_value)} → {format_number(s.last_value)}")
                if s.first_month or s.last_month:
                    text += (f" ({format_month(s.first_month)} – "
                             f"{format_month(s.last_month)})")
                text += (f", расход {format_number(s.change)}, "
                         f"записей {s.records}")
                pieces.append(text)
            if len(pieces) > 8:
                hidden = len(pieces) - 8
                pieces = pieces[:8] + [f"… и ещё {hidden} (выберите адрес/тип в списке)"]
            summary = "  |  ".join(pieces) if pieces else "Записи есть, но числовых показаний нет."
        self.hist_summary_var.set(summary)
        try:
            self.notebook.tab(self.tab_history,
                              text=f"История ({len(months)})" if months else "История")
        except tk.TclError:
            pass
        self._draw_history_chart()

    def _draw_history_chart(self) -> None:
        canvas = getattr(self, "hist_chart", None)
        if canvas is None:
            return
        try:
            canvas.delete("all")
            width = int(canvas.winfo_width())
            height = int(canvas.winfo_height())
        except tk.TclError:
            return
        # Пока вкладка не открыта, холст ещё не разложен (1×1). Рисуем на
        # запасной ширине, чтобы график был готов; при показе вкладки
        # <Configure> перерисует его под реальный размер.
        if width <= 10:
            width = max(int(canvas.winfo_reqwidth()), 600)
        if height <= 10:
            height = 132
        series = [s for s in self._history_series if s[1]]
        if not series:
            canvas.create_text(width // 2, height // 2,
                               text="Нет числовых показаний для графика",
                               fill="#777777")
            return
        months = sorted({month for _label, points, _color in series
                         for month, _value in points})
        if not months:
            canvas.create_text(width // 2, height // 2,
                               text="Нет числовых показаний для графика",
                               fill="#777777")
            return
        values = [value for _label, points, _color in series for _m, value in points]
        v_min, v_max = min(values), max(values)
        if v_max - v_min < 1e-9:
            pad = max(abs(v_max) * 0.01, 1.0)
            v_min -= pad
            v_max += pad
        else:
            pad = (v_max - v_min) * 0.08
            v_min -= pad
            v_max += pad
        left, right, top, bottom = 82, 22, 30 if len(series) > 1 else 16, 44
        plot_w = max(20, width - left - right)
        plot_h = max(20, height - top - bottom)

        def x_of(month: str) -> float:
            if len(months) == 1:
                return left + plot_w / 2
            return left + plot_w * months.index(month) / (len(months) - 1)

        def y_of(value: float) -> float:
            return top + plot_h * (v_max - value) / (v_max - v_min)

        # Сетка и подписи оси Y.
        for i in range(5):
            frac = i / 4
            y = top + plot_h * frac
            val = v_max - (v_max - v_min) * frac
            canvas.create_line(left, y, left + plot_w, y, fill="#e6e6e6")
            canvas.create_text(left - 6, y, text=format_number(val),
                               anchor="e", fill="#555555", font=("Segoe UI", 8))
        canvas.create_line(left, top, left, top + plot_h, fill="#999999")
        canvas.create_line(left, top + plot_h, left + plot_w, top + plot_h, fill="#999999")
        # Подписи месяцев по оси X (прореживаются, чтобы не наезжали).
        max_labels = max(1, plot_w // 80)
        step = max(1, (len(months) + max_labels - 1) // max_labels)
        for i, month in enumerate(months):
            if i % step and i != len(months) - 1:
                continue
            x = x_of(month)
            canvas.create_line(x, top + plot_h, x, top + plot_h + 4, fill="#999999")
            canvas.create_text(x, top + plot_h + 16, text=format_month(month),
                               anchor="n", fill="#555555", font=("Segoe UI", 8))
        # Линии рядов.
        for label, points, color in series:
            coords: list[float] = []
            for month, value in points:
                coords.extend((x_of(month), y_of(value)))
            if len(coords) >= 4:
                canvas.create_line(*coords, fill=color, width=2, smooth=False)
            for j in range(0, len(coords), 2):
                x, y = coords[j], coords[j + 1]
                canvas.create_oval(x - 3, y - 3, x + 3, y + 3,
                                   fill=color, outline="#ffffff")
        # Легенда (если рядов несколько) в верхней части холста.
        if len(series) > 1:
            x = left
            for i, (label, _points, color) in enumerate(series):
                if i >= 4:
                    canvas.create_text(x, 12, text=f"+ ещё {len(series) - 4}",
                                       anchor="w", fill="#555555",
                                       font=("Segoe UI", 8))
                    break
                short = label if len(label) <= 32 else label[:31] + "…"
                canvas.create_line(x, 12, x + 16, 12, fill=color, width=3)
                text_x = x + 20
                item = canvas.create_text(text_x, 12, text=short, anchor="w",
                                          fill="#333333", font=("Segoe UI", 8))
                bbox = canvas.bbox(item)
                x = (bbox[2] if bbox else text_x + 80) + 18

    # ------------------------------------------------------------------
    # Применение плана
    # ------------------------------------------------------------------
    def _on_apply(self) -> None:
        if self.busy or self.plan is None:
            return
        if not self._plan_valid():
            messagebox.showwarning("План устарел",
                                   "Папки или параметры изменились. Постройте план заново.",
                                   parent=self)
            self._refresh_buttons()
            return
        plan = self.plan
        items = plan.to_apply()
        if not items:
            messagebox.showinfo("Нечего применять",
                                "В плане нет файлов для копирования или перемещения.", parent=self)
            return
        mode = plan.options.mode
        if mode == MODE_MOVE:
            text = (f"Будет ПЕРЕМЕЩЕНО файлов: {len(items)}\n"
                    f"Общий объём: {format_size(plan.total_bytes())}\n"
                    f"Куда: {plan.dest_root}\n\n"
                    "Внимание: исходные файлы будут перенесены из исходной папки!\n"
                    "При необходимости операцию можно отменить кнопкой «Отменить последнее применение».\n\n"
                    "Продолжить?")
        else:
            text = (f"Будет скопировано файлов: {len(items)}\n"
                    f"Общий объём: {format_size(plan.total_bytes())}\n"
                    f"Куда: {plan.dest_root}\n\n"
                    "Существующие файлы не перезаписываются.\n"
                    "Продолжить?")
        if not messagebox.askyesno("Подтверждение", text, parent=self):
            return

        self._save_settings()
        self.status_var.set("Применение плана…")
        self._log(f"Применение плана: файлов к обработке — {len(items)}.")

        def work(q: queue.Queue, cancel: threading.Event) -> None:
            res = core.apply_plan(
                plan,
                progress=lambda *a: q.put(("progress", a)),
                cancel=cancel,
            )
            q.put(("apply_done", res))

        self._start_worker(work)

    def _after_apply(self, res: ApplyResult) -> None:
        self.apply_result = res
        # После применения план устарел: для повторного запуска нужно сканирование.
        self.plan_signature = None
        self._log(f"Применение завершено: скопировано {res.copied}, перемещено {res.moved}, "
                  f"ошибок {len(res.errors)}" + (", прервано пользователем." if res.cancelled else "."))
        if res.journal_path:
            self._log(f"Журнал: {res.journal_path}")
        if res.report_path:
            self._log(f"Отчёт: {res.report_path}")
        if res.meter_registry_path:
            self._log(f"Показания счётчиков: {res.meter_registry_path}")
        for err in res.errors[:50]:
            self._log(f"  ошибка: {err}")

        lines = []
        if res.copied:
            lines.append(f"Скопировано файлов: {res.copied}")
        if res.moved:
            lines.append(f"Перемещено файлов: {res.moved}")
        if res.cancelled:
            lines.append("Операция прервана пользователем (часть файлов уже обработана).")
        if res.journal_path:
            lines.append(f"\nЖурнал: {res.journal_path}")
        if res.meter_registry_path:
            lines.append(f"Показания счётчиков: {res.meter_registry_path}")
        if not lines:
            lines.append("Ни один файл не был обработан.")
        if res.errors:
            lines.append(f"\nОшибок: {len(res.errors)}")
            lines.append("\n".join(res.errors[:10]))
            if len(res.errors) > 10:
                lines.append(f"… и ещё {len(res.errors) - 10} (см. вкладку «Журнал»).")
            messagebox.showwarning("Применение завершено с ошибками", "\n".join(lines), parent=self)
            self.status_var.set(f"Завершено с ошибками: обработано {res.processed}, ошибок {len(res.errors)}.")
        else:
            messagebox.showinfo("Готово", "\n".join(lines), parent=self)
            self.status_var.set(f"Готово: обработано файлов — {res.processed}.")
        self._refresh_history()
        self._refresh_buttons()

    # ------------------------------------------------------------------
    # Отмена последнего применения
    # ------------------------------------------------------------------
    def _on_undo(self) -> None:
        if self.busy:
            return
        dest = self.dest_var.get().strip()
        if not dest or not os.path.isdir(dest):
            messagebox.showwarning("Не выбрана папка", "Укажите папку назначения, где выполнялась сортировка.",
                                   parent=self)
            return
        dest_p = Path(dest)
        try:
            journal = core.find_last_journal(dest_p)
        except OSError as exc:
            messagebox.showerror("Ошибка", str(exc), parent=self)
            return
        if journal is None:
            messagebox.showinfo("Отмена невозможна",
                                "В папке назначения не найден журнал применённых операций.", parent=self)
            return
        if not messagebox.askyesno(
            "Отмена последнего применения",
            f"Отменить последнее применение по журналу:\n{journal.name}\n\n"
            "Созданные копии будут удалены из папки назначения,\n"
            "а перемещённые файлы вернутся на свои места.\n"
            "Продолжить?",
            parent=self,
        ):
            return
        self.status_var.set("Отмена изменений…")
        self._log(f"Отмена по журналу {journal.name}…")

        def work(q: queue.Queue, cancel: threading.Event) -> None:
            res = core.undo_last(dest_p, progress=lambda *a: q.put(("progress", a)))
            q.put(("undo_done", res))

        self._start_worker(work)

    def _after_undo(self, res: UndoResult) -> None:
        if res.journal_path is None:
            messagebox.showinfo("Отмена невозможна", "Журнал не найден.", parent=self)
            self.status_var.set("Отмена невозможна.")
            self._refresh_buttons()
            return
        lines = [f"Удалено созданных копий: {res.deleted}",
                 f"Возвращено перемещённых файлов: {res.restored}"]
        if res.skipped:
            lines.append(f"Пропущено: {len(res.skipped)}")
            lines.extend("  " + s for s in res.skipped[:10])
            if len(res.skipped) > 10:
                lines.append(f"  … и ещё {len(res.skipped) - 10}")
        if res.errors:
            lines.append(f"Ошибок: {len(res.errors)}")
            lines.extend("  " + e for e in res.errors[:10])
        self._log("Отмена завершена: " + "; ".join(lines[:2])
                  + (f"; пропущено {len(res.skipped)}" if res.skipped else "")
                  + (f"; ошибок {len(res.errors)}" if res.errors else "") + ".")
        for msg in res.skipped[:50]:
            self._log(f"  пропущено: {msg}")
        for err in res.errors[:50]:
            self._log(f"  ошибка: {err}")
        if res.errors:
            messagebox.showwarning("Отмена завершена с ошибками", "\n".join(lines), parent=self)
            self.status_var.set("Отмена завершена с ошибками.")
        else:
            messagebox.showinfo("Отмена выполнена", "\n".join(lines), parent=self)
            self.status_var.set("Изменения отменены. При необходимости постройте план заново.")
        # Содержимое папки назначения изменилось — старый план больше не актуален.
        self.plan_signature = None
        self._refresh_history()
        self._refresh_buttons()

    # ------------------------------------------------------------------
    # Отчёт
    # ------------------------------------------------------------------
    def _on_save_report(self) -> None:
        if self.plan is None:
            return
        plan = self.plan
        initial_dir = str(plan.dest_root) if plan.dest_root.is_dir() else str(plan.source_root)
        path = filedialog.asksaveasfilename(
            parent=self,
            title="Сохранить отчёт",
            initialdir=initial_dir,
            initialfile=f"Отчёт_сортировки_{datetime.now():%Y%m%d-%H%M}.txt",
            defaultextension=".txt",
            filetypes=[("Текстовый файл", "*.txt"), ("Все файлы", "*.*")],
        )
        if not path:
            return
        try:
            text = core.build_report(plan, applied=self.apply_result)
            Path(path).write_text(text, encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Ошибка", f"Не удалось сохранить отчёт:\n{exc}", parent=self)
            return
        self._log(f"Отчёт сохранён: {path}")
        messagebox.showinfo("Отчёт сохранён", path, parent=self)

    # ------------------------------------------------------------------
    # Отмена операции и закрытие
    # ------------------------------------------------------------------
    def _on_cancel(self) -> None:
        if self.busy:
            self._cancel_event.set()
            self.status_var.set("Отмена… (текущий файл будет завершён)")
            self.btn_cancel.configure(state="disabled")
            self._log("Запрошена отмена операции.")

    def _on_close(self) -> None:
        if self.busy:
            messagebox.showinfo("Идёт операция",
                                "Дождитесь завершения операции или нажмите «Отмена», затем закройте окно.",
                                parent=self)
            return
        self._save_settings()
        self._close_help()
        self._cancel_job("_thumb_job")
        self._cancel_job("_filter_job")
        self._cancel_job("_history_job")
        self.destroy()


def main() -> None:
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    app = PhotoSorterApp()
    app.mainloop()


if __name__ == "__main__":
    main()
