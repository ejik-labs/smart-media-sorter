"""Ядро сортировки фотографий.

Основные шаги:
    scan_and_plan() -> Plan        сканирование, фильтры, анализ, дубликаты, план
    apply_plan()                   копирование/перемещение по плану + журнал
    undo_last()                    откат последнего применения по журналу
    build_report()                 текстовый отчёт
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional

from . import ocr as ocr_mod
from . import visual as visual_mod
from .metadata import (
    ALL_EXTS,
    MONTHS_RU,
    RAW_EXTS,
    VIDEO_EXTS,
    FileInfo,
    analyze_file,
    file_kind,
)
from .visual import VisualInfo

# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------

DUP_DIR = "_Дубликаты"
SIMILAR_DIR = "_Похожие"
SHOT_DIR = "Скриншоты"
DOC_DIR = "Документы"
RECEIPT_DIR = "Чеки"
METER_DIR = "Счётчики"
LOW_DIR = "Неважное"
JOURNAL_DIR = "_Журнал"
REPORT_PREFIX = "Отчёт"
METER_REGISTRY_NAME = "Показания_счётчиков.csv"

CAT_PHOTO = "Фото"
CAT_SHOT = "Скриншот"
CAT_DOC = "Документ"
CAT_RECEIPT = "Чек"
CAT_METER = "Счётчик"
CAT_LOW = "Неважное"
CAT_VIDEO = "Видео"
CAT_DUP = "Дубликат"
CAT_SIMILAR = "Похожий"
CAT_PROBLEM = "Проблемный"
CATEGORIES = (
    CAT_PHOTO, CAT_SHOT, CAT_DOC, CAT_RECEIPT, CAT_METER, CAT_LOW,
    CAT_VIDEO, CAT_DUP, CAT_SIMILAR, CAT_PROBLEM,
)

# Порог расстояния Хэмминга между перцептивными хешами (0..64), при котором
# два обычных фото считаются похожими кадрами (см. _find_similar_photos).
SIMILAR_HASH_DISTANCE = 6

LAYOUT_YEAR_MONTH = "year-month"
LAYOUT_YEAR = "year"
LAYOUT_YEAR_DATE = "year-date"
LAYOUT_YEAR_MONTH_DAY = "year-month-day"
LAYOUT_CATEGORY_DATE = "category-date"
LAYOUTS = (
    LAYOUT_YEAR_MONTH, LAYOUT_YEAR, LAYOUT_YEAR_DATE,
    LAYOUT_YEAR_MONTH_DAY, LAYOUT_CATEGORY_DATE,
)
LAYOUT_TITLES = {
    LAYOUT_YEAR_MONTH: "Год / месяц",
    LAYOUT_YEAR: "Только год",
    LAYOUT_YEAR_DATE: "Год / дата",
    LAYOUT_YEAR_MONTH_DAY: "Год / месяц / день",
    LAYOUT_CATEGORY_DATE: "Категория / год / месяц",
}

# Подпапки для счётчиков и «неважного»
METER_FOLDERS = {
    "electricity": "Электричество",
    "water": "Вода",
    "gas": "Газ",
    "other": "Другое",
}
METER_TITLES = {
    "electricity": "электричество",
    "water": "вода",
    "gas": "газ",
    "other": "прочее",
}
LOW_FOLDERS = {
    "blurry": "Размытые",
    "dark": "Тёмные",
    "overexposed": "Засвеченные",
    "blank": "Однотонные",
}

MODE_COPY = "copy"
MODE_MOVE = "move"

HASH_CHUNK = 1024 * 1024
SKIP_DIR_NAMES = {"$recycle.bin", "system volume information", "__pycache__"}

# progress(этап, сделано, всего, текущий_файл)
ProgressCB = Callable[[str, int, int, str], None]


def _noop(*_args) -> None:
    pass


# ---------------------------------------------------------------------------
# Параметры и структуры данных
# ---------------------------------------------------------------------------

@dataclass
class Options:
    # --- основные параметры (как раньше) ---
    detect_duplicates: bool = True
    separate_screenshots: bool = True
    include_videos: bool = True
    report_problems: bool = True
    mode: str = MODE_COPY  # "copy" | "move"

    # --- фильтры отбора файлов ---
    include_photos: bool = True       # обычные фото и изображения
    include_raw: bool = True          # RAW-файлы
    include_screenshots: bool = True  # скриншоты и картинки из мессенджеров
    date_from: Optional[str] = None   # "ДД.ММ.ГГГГ" или "ГГГГ-ММ-ДД"; пусто — без границы
    date_to: Optional[str] = None
    min_size_mb: float = 0.0          # 0 — без ограничения
    max_size_mb: float = 0.0          # 0 — без ограничения
    camera_filter: str = ""           # подстроки через запятую: Samsung, iPhone
    name_filter: str = ""             # включать, если имя/путь содержит одну из подстрок
    exclude_filter: str = ""          # исключать, если имя/путь содержит подстроку

    # --- визуальный анализ ---
    visual_analysis: bool = True      # анализ изображения: качество, документы, счётчики
    use_ocr: bool = True              # распознавание текста (если доступен OCR)
    detect_documents: bool = True     # документы, счётчики и чеки — в отдельные папки
    separate_low_value: bool = True   # размытые/тёмные/засвеченные — в «Неважное»
    find_similar: bool = True         # похожие кадры (pHash) — в «_Похожие»
    separate_documents: Optional[bool] = None  # None — значение detect_documents
    separate_receipts: Optional[bool] = None
    separate_meters: Optional[bool] = None
    separate_blurry: Optional[bool] = None      # None — separate_low_value
    separate_dark: Optional[bool] = None
    separate_overexposed: Optional[bool] = None
    separate_blank: Optional[bool] = None
    folder_layout: str = LAYOUT_YEAR_MONTH

    # --- история показаний ---
    meter_address: str = ""           # адрес объекта (подпись в истории показаний)


@dataclass
class PlanItem:
    source: Path
    rel_source: Path
    dest_rel: Optional[Path]
    category: str
    info: FileInfo
    reason: str = ""
    duplicate_of: str = ""
    visual: Optional[VisualInfo] = None

    @property
    def size(self) -> int:
        return self.info.size

    @property
    def name(self) -> str:
        return self.source.name

    def dest_path(self, dest_root: Path) -> Optional[Path]:
        if self.dest_rel is None:
            return None
        return Path(dest_root) / self.dest_rel


@dataclass
class Plan:
    source_root: Path
    dest_root: Path
    options: Options
    items: list[PlanItem] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    cancelled: bool = False
    filtered_out: int = 0
    filter_reasons: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    # --- выборки -----------------------------------------------------------
    def by_category(self, category: str) -> list[PlanItem]:
        return [it for it in self.items if it.category == category]

    def problems(self) -> list[PlanItem]:
        return self.by_category(CAT_PROBLEM)

    def duplicates(self) -> list[PlanItem]:
        return self.by_category(CAT_DUP)

    def meters(self) -> list[PlanItem]:
        return [it for it in self.items if it.category == CAT_METER and it.visual]

    def receipts(self) -> list[PlanItem]:
        return [it for it in self.items if it.category == CAT_RECEIPT and it.visual]

    def similars(self) -> list[PlanItem]:
        return self.by_category(CAT_SIMILAR)

    def to_apply(self) -> list[PlanItem]:
        return [it for it in self.items if it.dest_rel is not None]

    def counts(self) -> dict[str, int]:
        result = {c: 0 for c in CATEGORIES}
        for it in self.items:
            result[it.category] = result.get(it.category, 0) + 1
        return result

    def total_bytes(self) -> int:
        return sum(it.size for it in self.to_apply())


# ---------------------------------------------------------------------------
# Фильтры отбора: разбор дат, размеров, описание параметров
# ---------------------------------------------------------------------------

_FILTER_DATE_FORMATS = ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y", "%d/%m/%Y", "%Y/%m/%d")


def parse_filter_date(value) -> Optional[date]:
    """Разбирает дату фильтра. Поддерживает ДД.ММ.ГГГГ и ГГГГ-ММ-ДД.

    Пустое значение означает «без ограничения». При ошибке — ValueError.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in _FILTER_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(
        f"Не удалось разобрать дату «{value}». Укажите её в формате ДД.ММ.ГГГГ, "
        "например 17.05.2024."
    )


def _split_terms(text: str) -> list[str]:
    """Разбивает строку фильтра на подстроки через запятую или точку с запятой."""
    return [part.strip().casefold() for part in re.split(r"[,;]", text or "") if part.strip()]


def _format_filter_date(value) -> str:
    try:
        d = parse_filter_date(value)
    except ValueError:
        return str(value or "")
    return d.strftime("%d.%m.%Y") if d else ""


def describe_options(opts: Options) -> str:
    """Краткое описание параметров сортировки для журнала и отчёта."""
    parts = [
        "дубликаты — да" if opts.detect_duplicates else "дубликаты — нет",
        "скриншоты отдельно — да" if opts.separate_screenshots else "скриншоты отдельно — нет",
        "видео — да" if opts.include_videos else "видео — нет",
        "отчёт о проблемных — да" if opts.report_problems else "отчёт о проблемных — нет",
        "режим — " + ("перемещение" if opts.mode == MODE_MOVE else "копирование"),
    ]
    if opts.visual_analysis:
        parts.append("визуальный анализ — да")
        parts.append("OCR — " + ("да" if opts.use_ocr else "нет"))
        parts.append("документы отдельно — " + ("да" if _option_enabled(
            opts.separate_documents, opts.detect_documents) else "нет"))
        parts.append("чеки отдельно — " + ("да" if _option_enabled(
            opts.separate_receipts, opts.detect_documents) else "нет"))
        parts.append("счётчики отдельно — " + ("да" if _option_enabled(
            opts.separate_meters, opts.detect_documents) else "нет"))
        low_names = []
        for field, name in ((opts.separate_blurry, "размытые"),
                            (opts.separate_dark, "тёмные"),
                            (opts.separate_overexposed, "засвеченные"),
                            (opts.separate_blank, "однотонные")):
            if _option_enabled(field, opts.separate_low_value):
                low_names.append(name)
        parts.append("«Неважное» — " + (", ".join(low_names) if low_names else "нет"))
        parts.append("похожие кадры (pHash) — " + ("да" if opts.find_similar else "нет"))
    else:
        parts.append("визуальный анализ — нет")
    if (opts.meter_address or "").strip():
        parts.append("адрес: " + opts.meter_address.strip())
    parts.append("схема папок — " + LAYOUT_TITLES.get(
        opts.folder_layout, LAYOUT_TITLES[LAYOUT_YEAR_MONTH]))
    return ", ".join(parts)


def describe_filters(opts: Options) -> str:
    """Описание активных фильтров отбора (пустая строка, если фильтров нет)."""
    parts: list[str] = []
    d_from = _format_filter_date(opts.date_from)
    d_to = _format_filter_date(opts.date_to)
    if d_from or d_to:
        parts.append(f"период: с {d_from or 'начала'} по {d_to or 'наши дни'}")
    if opts.min_size_mb and opts.min_size_mb > 0:
        parts.append(f"размер от {opts.min_size_mb:g} МБ")
    if opts.max_size_mb and opts.max_size_mb > 0:
        parts.append(f"размер до {opts.max_size_mb:g} МБ")
    if (opts.camera_filter or "").strip():
        parts.append(f"камера содержит: {opts.camera_filter.strip()}")
    if (opts.name_filter or "").strip():
        parts.append(f"имя/папка содержит: {opts.name_filter.strip()}")
    if (opts.exclude_filter or "").strip():
        parts.append(f"исключить по имени: {opts.exclude_filter.strip()}")
    excluded_types = []
    if not opts.include_photos:
        excluded_types.append("фото")
    if not opts.include_raw:
        excluded_types.append("RAW")
    if not opts.include_videos:
        excluded_types.append("видео")
    if not opts.include_screenshots:
        excluded_types.append("скриншоты и мессенджеры")
    if excluded_types:
        parts.append("не включать: " + ", ".join(excluded_types))
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def format_size(num: float) -> str:
    """Человекочитаемый размер файла."""
    num = float(num)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(num) < 1024.0 or unit == "ТБ":
            if unit == "Б":
                return f"{int(num)} {unit}"
            return f"{num:.1f} {unit}".replace(".", ",")
        num /= 1024.0
    return f"{num:.1f} ТБ"


def _norm(path: Path) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(path)))


def _is_within(child: Path, parent: Path) -> bool:
    c, p = _norm(child), _norm(parent)
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


def date_folder(dt: datetime) -> Path:
    """Папка вида 2024\\2024-05 Май."""
    return Path(f"{dt.year:04d}") / f"{dt.year:04d}-{dt.month:02d} {MONTHS_RU[dt.month - 1]}"


def layout_date_folder(dt: datetime, layout: str = LAYOUT_YEAR_MONTH) -> Path:
    """Папка даты по выбранной пользователем схеме хранения."""
    year = f"{dt.year:04d}"
    if layout == LAYOUT_YEAR:
        return Path(year)
    if layout == LAYOUT_YEAR_DATE:
        return Path(year) / dt.strftime("%Y-%m-%d")
    if layout == LAYOUT_YEAR_MONTH_DAY:
        return Path(year) / f"{dt.month:02d} {MONTHS_RU[dt.month - 1]}" / f"{dt.day:02d}"
    return date_folder(dt)


def _category_folder(category: str) -> str:
    return {
        CAT_PHOTO: "Фото", CAT_VIDEO: "Видео", CAT_SHOT: SHOT_DIR,
        CAT_DOC: DOC_DIR, CAT_RECEIPT: RECEIPT_DIR, CAT_METER: METER_DIR,
        CAT_LOW: LOW_DIR, CAT_SIMILAR: SIMILAR_DIR,
    }.get(category, category)


def category_date_folder(dt: datetime, category: str, options: Options) -> Path:
    """База для фото/видео, включая схему «Категория / год / месяц»."""
    if options.folder_layout == LAYOUT_CATEGORY_DATE:
        return Path(_category_folder(category)) / date_folder(dt)
    return layout_date_folder(dt, options.folder_layout)


def _option_enabled(value: Optional[bool], legacy: bool) -> bool:
    """Новое раздельное поле либо совместимое значение старой общей галочки."""
    return legacy if value is None else bool(value)


def _unique_rel(dest_root: Path, rel: Path, used: set[str]) -> Path:
    """Подбирает свободное имя, никогда не перезаписывая существующие файлы."""
    key = str(rel).casefold()
    if key not in used and not (dest_root / rel).exists():
        used.add(key)
        return rel
    n = 1
    while True:
        candidate = rel.with_name(f"{rel.stem} ({n}){rel.suffix}")
        key = str(candidate).casefold()
        if key not in used and not (dest_root / candidate).exists():
            used.add(key)
            return candidate
        n += 1


def _iter_source_files(source_root: Path, dest_root: Optional[Path], include_videos: bool):
    """Обходит папку-источник, пропуская папку назначения и служебные каталоги."""
    dest_norm = _norm(dest_root) if dest_root is not None else None
    for dirpath, dirnames, filenames in os.walk(source_root):
        current = Path(dirpath)
        kept = []
        for d in dirnames:
            full = current / d
            low = d.casefold()
            if low in SKIP_DIR_NAMES or d.startswith("."):
                continue
            if dest_norm is not None and _norm(full) == dest_norm:
                continue
            kept.append(d)
        dirnames[:] = sorted(kept, key=str.casefold)
        for fname in sorted(filenames, key=str.casefold):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in ALL_EXTS:
                continue
            if not include_videos and ext in VIDEO_EXTS:
                continue
            yield current / fname


def _iter_dest_files(dest_root: Path, exclude_root: Optional[Path] = None):
    """Обходит уже существующие файлы в папке назначения (кроме журнала).

    exclude_root — исходная папка, если она сама лежит внутри назначения:
    её содержимое не считается «уже существующим» в назначении.
    """
    if not dest_root.is_dir():
        return
    journal_norm = _norm(dest_root / JOURNAL_DIR)
    exclude_norm = _norm(exclude_root) if exclude_root is not None else None
    for dirpath, dirnames, filenames in os.walk(dest_root):
        current = Path(dirpath)
        current_norm = _norm(current)
        if current_norm == journal_norm:
            dirnames[:] = []
            continue
        if exclude_norm is not None and current_norm == exclude_norm:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fname in filenames:
            yield current / fname


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(HASH_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Построение плана
# ---------------------------------------------------------------------------

def _info_datetime(info: FileInfo) -> datetime:
    """Дата съёмки файла, а если её нет — дата изменения (без исключений)."""
    if info.taken_at is not None:
        return info.taken_at
    try:
        return datetime.fromtimestamp(info.mtime)
    except (OSError, OverflowError, ValueError):
        return datetime(1970, 1, 1)


def _validate_options(options: Options) -> tuple[Optional[date], Optional[date]]:
    """Проверяет параметры-фильтры и возвращает (дата от, дата до)."""
    d_from = parse_filter_date(options.date_from)
    d_to = parse_filter_date(options.date_to)
    if d_from is not None and d_to is not None and d_from > d_to:
        raise ValueError("Дата начала периода позже даты окончания.")
    try:
        min_mb = float(options.min_size_mb or 0)
        max_mb = float(options.max_size_mb or 0)
    except (TypeError, ValueError):
        raise ValueError("Размер файла в фильтре должен быть числом.")
    if not math.isfinite(min_mb) or not math.isfinite(max_mb):
        raise ValueError("Размер файла в фильтре указан неверно.")
    if min_mb < 0 or max_mb < 0:
        raise ValueError("Размер в фильтре не может быть отрицательным.")
    if min_mb > 0 and max_mb > 0 and min_mb > max_mb:
        raise ValueError("Минимальный размер больше максимального.")
    return d_from, d_to


def _filter_file(
    info: FileInfo,
    rel: Path,
    options: Options,
    d_from: Optional[date],
    d_to: Optional[date],
) -> tuple[str, str]:
    """Проверяет файл на соответствие фильтрам отбора.

    Возвращает ("", "") для подходящего файла или (краткая причина, подробность).
    """
    # --- тип файла ---
    if info.kind == "video":
        if not options.include_videos:
            return "видео не включены", str(rel)
    elif info.kind == "raw":
        if not options.include_raw:
            return "RAW не включены", str(rel)
    elif info.kind == "image":
        if info.is_screenshot:
            if not options.include_screenshots:
                return "скриншоты не включены", str(rel)
        elif not options.include_photos:
            return "фото не включены", str(rel)

    # --- период дат (включительно, по дате съёмки) ---
    if d_from is not None or d_to is not None:
        d = _info_datetime(info).date()
        if d_from is not None and d < d_from:
            return "вне периода дат", f"{d:%d.%m.%Y} раньше {d_from:%d.%m.%Y}"
        if d_to is not None and d > d_to:
            return "вне периода дат", f"{d:%d.%m.%Y} позже {d_to:%d.%m.%Y}"

    # --- размер ---
    mb = info.size / (1024 * 1024)
    if options.min_size_mb and options.min_size_mb > 0 and mb < options.min_size_mb:
        return "меньше минимального размера", f"{format_size(info.size)} < {options.min_size_mb:g} МБ"
    if options.max_size_mb and options.max_size_mb > 0 and mb > options.max_size_mb:
        return "больше максимального размера", f"{format_size(info.size)} > {options.max_size_mb:g} МБ"

    # --- камера ---
    cam_terms = _split_terms(options.camera_filter)
    if cam_terms:
        cam = (info.camera or "").casefold()
        if not cam or not any(term in cam for term in cam_terms):
            return "не подходит камера", (info.camera or "нет данных о камере")

    # --- имя и путь ---
    rel_text = str(rel).replace("\\", "/").casefold()
    name_terms = _split_terms(options.name_filter)
    if name_terms and not any(term in rel_text for term in name_terms):
        return "не подходит имя или папка", str(rel)
    for term in _split_terms(options.exclude_filter):
        if term in rel_text:
            return "исключено по имени", f"«{term}»: {rel}"

    return "", ""


def _visual_candidates(
    infos: list[FileInfo],
    duplicate_of: dict[int, str],
) -> list[int]:
    """Индексы файлов, для которых имеет смысл визуальный анализ.

    Анализируются изображения (фото и скриншоты): не проблемные, не дубликаты,
    не видео и не RAW. Качество снимка оценивается только у обычных фото;
    на скриншотах ищется текст (OCR) и считается хеш, но «Неважным» они не
    становятся.
    """
    result: list[int] = []
    for i, info in enumerate(infos):
        if i in duplicate_of or info.problem:
            continue
        if info.kind != "image":
            continue
        result.append(i)
    return result


def _hash_bands(value: int, bands: int = 7):
    """Значения 7 непересекающихся полос 64-битного хеша (индекс -> биты)."""
    bounds = (0, 9, 18, 27, 36, 45, 54, 64)
    return tuple((value >> bounds[k]) & ((1 << (bounds[k + 1] - bounds[k])) - 1)
                 for k in range(bands))


def _find_similar_photos(
    infos: list[FileInfo],
    visuals: dict[int, VisualInfo],
    duplicate_of: dict[int, str],
    threshold: int = SIMILAR_HASH_DISTANCE,
) -> dict[int, tuple[int, int]]:
    """Ищет похожие обычные фото по перцептивному хешу (pHash).

    Возвращает {индекс похожего: (индекс лучшего кадра, расстояние)}.
    Лучший кадр в группе остаётся в обычной папке, остальные получают категорию
    «Похожий». Кандидаты — только обычные фото (не дубликаты, не скриншоты, не
    документы/счётчики/чеки и не «Неважное»). Лучший выбирается по размеру файла
    и резкости. Для ускорения сравнение идёт только с кадрами, совпадающими
    хотя бы в одной из 7 полос хеша: при расстоянии <= 6 такая полоса есть
    всегда (иначе различались бы все 7 полос, т. е. минимум 7 бит).
    """
    if threshold < 0:
        return {}
    candidates: list[int] = []
    for i, info in enumerate(infos):
        if i in duplicate_of or info.problem:
            continue
        if info.kind != "image" or info.is_screenshot:
            continue
        vis = visuals.get(i)
        if vis is None or not vis.analyzed or not vis.phash:
            continue
        if vis.low_kind or vis.is_meter or vis.is_receipt or vis.is_document:
            continue
        if not all(ch in "0123456789abcdefABCDEF" for ch in vis.phash):
            continue
        candidates.append(i)
    candidates.sort(key=lambda i: (
        -infos[i].size,
        -(visuals[i].sharpness or 0.0),
        str(infos[i].path).casefold(),
    ))

    bands_count = 7
    band_maps: list[dict[int, list[int]]] = [{} for _ in range(bands_count)]
    rep_hashes: dict[int, int] = {}
    result: dict[int, tuple[int, int]] = {}
    for i in candidates:
        vis = visuals[i]
        try:
            h = int(vis.phash, 16)
        except ValueError:
            continue
        band_values = _hash_bands(h, bands_count)
        checked: set[int] = set()
        best: Optional[tuple[int, int]] = None
        for bi, bv in enumerate(band_values):
            for rep in band_maps[bi].get(bv, ()):
                if rep in checked:
                    continue
                checked.add(rep)
                dist = (h ^ rep_hashes[rep]).bit_count()
                if dist <= threshold and (best is None or dist < best[1]):
                    best = (rep, dist)
        if best is not None:
            result[i] = best
            continue
        rep_hashes[i] = h
        for bi, bv in enumerate(band_values):
            band_maps[bi].setdefault(bv, []).append(i)
    return result


def scan_and_plan(
    source_root,
    dest_root,
    options: Optional[Options] = None,
    progress: Optional[ProgressCB] = None,
    cancel: Optional[threading.Event] = None,
) -> Optional[Plan]:
    """Сканирует источник и строит план. При отмене возвращает None."""
    source_root = Path(source_root)
    dest_root = Path(dest_root)
    options = options or Options()
    progress = progress or _noop

    if options.folder_layout not in LAYOUTS:
        raise ValueError(f"Неизвестная схема папок: {options.folder_layout}")

    if not source_root.is_dir():
        raise ValueError(f"Исходная папка не найдена: {source_root}")
    if dest_root.exists() and not dest_root.is_dir():
        raise ValueError(f"Путь назначения не является папкой: {dest_root}")
    if _norm(source_root) == _norm(dest_root):
        raise ValueError("Исходная папка и папка назначения не должны совпадать.")

    d_from, d_to = _validate_options(options)

    def is_cancelled() -> bool:
        return cancel is not None and cancel.is_set()

    plan = Plan(source_root=source_root, dest_root=dest_root, options=options)

    # 1. Сбор списка файлов -------------------------------------------------
    progress("Сканирование", 0, 0, str(source_root))
    files: list[Path] = []
    for path in _iter_source_files(source_root, dest_root, True):
        if is_cancelled():
            return None
        files.append(path)
    total = len(files)

    # 2. Анализ метаданных --------------------------------------------------
    infos: list[FileInfo] = []
    for idx, path in enumerate(files, start=1):
        if is_cancelled():
            return None
        rel = path.relative_to(source_root)
        progress("Анализ файлов", idx, total, str(rel))
        infos.append(analyze_file(path))

    # 3. Фильтры отбора -----------------------------------------------------
    kept: list[FileInfo] = []
    reasons: dict[str, int] = {}
    filtered = 0
    for idx, info in enumerate(infos, start=1):
        if is_cancelled():
            return None
        rel = info.path.relative_to(source_root)
        progress("Фильтрация", idx, total, str(rel))
        code, _detail = _filter_file(info, rel, options, d_from, d_to)
        if code:
            filtered += 1
            reasons[code] = reasons.get(code, 0) + 1
        else:
            kept.append(info)
    plan.filtered_out = filtered
    plan.filter_reasons = reasons
    infos = kept

    # 4. Поиск дубликатов ---------------------------------------------------
    duplicate_of: dict[int, str] = {}  # индекс в infos -> описание оригинала
    if options.detect_duplicates:
        # Индекс размеров уже существующих файлов в папке назначения.
        dest_by_size: dict[int, list[tuple[str, Path]]] = {}
        for full in _iter_dest_files(dest_root, exclude_root=source_root):
            try:
                size = full.stat().st_size
            except OSError:
                continue
            try:
                rel_d = str(full.relative_to(dest_root))
            except ValueError:
                rel_d = full.name
            dest_by_size.setdefault(size, []).append((rel_d, full))

        src_nonproblem = [
            i for i, inf in enumerate(infos)
            if not (inf.problem and options.report_problems)
        ]
        effective_sizes = {infos[i].size for i in src_nonproblem}
        dest_candidates = sum(
            len(dest_by_size.get(s, ())) for s in effective_sizes
        )
        hash_total = len(src_nonproblem) + dest_candidates
        hash_done = 0
        dest_hash_cache: dict[Path, Optional[str]] = {}
        seen: dict[tuple[int, str], str] = {}

        for i in src_nonproblem:
            if is_cancelled():
                return None
            info = infos[i]
            rel = info.path.relative_to(source_root)
            progress("Поиск дубликатов", hash_done, hash_total, str(rel))
            try:
                digest = _sha256_file(info.path)
            except OSError as exc:
                info.problem = f"не удаётся прочитать файл для проверки дубликатов ({exc})"
                hash_done += 1
                continue
            hash_done += 1
            key = (info.size, digest)
            if key in seen:
                duplicate_of[i] = seen[key]
                continue
            # Сравнение с уже существующими файлами в папке назначения.
            found_in_dest = False
            for drel, dpath in dest_by_size.get(info.size, ()):
                if dpath not in dest_hash_cache:
                    if is_cancelled():
                        return None
                    try:
                        dest_hash_cache[dpath] = _sha256_file(dpath)
                    except OSError:
                        dest_hash_cache[dpath] = None
                    hash_done += 1
                    progress("Поиск дубликатов", min(hash_done, hash_total), hash_total, str(rel))
                if dest_hash_cache[dpath] == digest:
                    seen[key] = f"папка назначения: {drel}"
                    found_in_dest = True
                    break
            if found_in_dest:
                duplicate_of[i] = seen[key]
            else:
                seen[key] = f"источник: {rel}"

    # 5. Визуальный анализ --------------------------------------------------
    visuals: dict[int, VisualInfo] = {}
    use_ocr = bool(options.use_ocr and ocr_mod.available())
    if options.visual_analysis:
        if not visual_mod.available():
            plan.warnings.append(
                "Визуальный анализ недоступен: не установлены Pillow и/или numpy."
            )
        else:
            if options.use_ocr and not ocr_mod.available():
                plan.warnings.append(
                    "OCR недоступен: текст на фото и скриншотах не распознаётся, "
                    "поэтому поиск по тексту недоступен, а документы, чеки и показания "
                    "счётчиков по тексту не определяются (счётчик может определиться "
                    "только по имени файла)."
                )
            candidates = _visual_candidates(infos, duplicate_of)
            run_ocr = bool(use_ocr)
            for done, i in enumerate(candidates, start=1):
                if is_cancelled():
                    return None
                info = infos[i]
                rel = info.path.relative_to(source_root)
                progress("Визуальный анализ", done, len(candidates), str(rel))
                try:
                    visuals[i] = visual_mod.analyze_photo(
                        info.path, use_ocr=use_ocr, run_ocr=run_ocr,
                        is_screenshot=info.is_screenshot,
                    )
                except Exception:
                    visuals[i] = VisualInfo()

    # 5б. Похожие кадры (перцептивный хеш) ---------------------------------
    similar_of: dict[int, tuple[int, int]] = {}
    if options.visual_analysis and options.find_similar and visuals:
        similar_of = _find_similar_photos(infos, visuals, duplicate_of)

    # 6. Формирование плана -------------------------------------------------
    used: set[str] = set()
    plan_total = len(infos)
    for idx, info in enumerate(infos):
        if is_cancelled():
            return None
        rel = info.path.relative_to(source_root)
        if idx % 50 == 0 or idx + 1 == plan_total:
            progress("Построение плана", idx + 1, plan_total, str(rel))

        problem = info.problem if options.report_problems else ""
        if problem:
            plan.items.append(PlanItem(
                source=info.path, rel_source=rel, dest_rel=None,
                category=CAT_PROBLEM, info=info, reason=problem,
            ))
            continue

        if idx in duplicate_of:
            original = duplicate_of[idx]
            dup_rel = Path(DUP_DIR) / rel
            dup_rel = _unique_rel(dest_root, dup_rel, used)
            plan.items.append(PlanItem(
                source=info.path, rel_source=rel, dest_rel=dup_rel,
                category=CAT_DUP, info=info,
                reason=f"совпадает с: {original}", duplicate_of=original,
            ))
            continue

        visual = visuals.get(idx) if options.visual_analysis else None
        v_ok = visual is not None and visual.analyzed
        dt = _info_datetime(info)
        separate_meter = _option_enabled(options.separate_meters, options.detect_documents)
        separate_receipt = _option_enabled(options.separate_receipts, options.detect_documents)
        separate_document = _option_enabled(options.separate_documents, options.detect_documents)
        separate_low = {
            "blurry": _option_enabled(options.separate_blurry, options.separate_low_value),
            "dark": _option_enabled(options.separate_dark, options.separate_low_value),
            "overexposed": _option_enabled(options.separate_overexposed, options.separate_low_value),
            "blank": _option_enabled(options.separate_blank, options.separate_low_value),
        }
        if idx in similar_of:
            # Похожие кадры (pHash) — только среди обычных фото; категория
            # проверяется раньше видео/документов, но там similar_of пуст.
            rep_idx, distance = similar_of[idx]
            rep_rel = infos[rep_idx].path.relative_to(source_root)
            category = CAT_SIMILAR
            base = Path(SIMILAR_DIR) / layout_date_folder(dt, options.folder_layout)
            reason = (f"дата: {info.date_source}; похож на: {rep_rel} "
                      f"(pHash: {distance} из 64)")
        elif info.kind == "video":
            category = CAT_VIDEO
            base = category_date_folder(dt, CAT_VIDEO, options)
            reason = f"дата: {info.date_source}"
        elif v_ok and separate_meter and visual.is_meter:
            category = CAT_METER
            base = (Path(METER_DIR)
                    / METER_FOLDERS.get(visual.meter_kind, "Другое")
                    / layout_date_folder(dt, options.folder_layout))
            reason = (f"дата: {info.date_source}; счётчик: "
                      f"{METER_TITLES.get(visual.meter_kind, 'прочее')}")
            if visual.readings:
                reason += "; показания: " + ", ".join(visual.readings[:4])
            if visual.meter_labels:
                reason += "; признаки: " + ", ".join(visual.meter_labels[:3])
        elif v_ok and separate_receipt and visual.is_receipt:
            category = CAT_RECEIPT
            base = Path(RECEIPT_DIR) / layout_date_folder(dt, options.folder_layout)
            reason = (f"дата: {info.date_source}; чек: сумма "
                      f"{visual.receipt_total or '—'}")
            if visual.receipt_shop:
                reason += f"; магазин: {visual.receipt_shop}"
            if visual.receipt_date:
                reason += f"; дата в чеке: {visual.receipt_date}"
        elif v_ok and separate_document and visual.is_document:
            category = CAT_DOC
            base = Path(DOC_DIR) / layout_date_folder(dt, options.folder_layout)
            reason = f"дата: {info.date_source}; документ: {visual.doc_reason}"
        elif v_ok and visual.low_kind and separate_low.get(visual.low_kind, False):
            category = CAT_LOW
            base = (Path(LOW_DIR)
                    / LOW_FOLDERS.get(visual.low_kind, "Другое")
                    / layout_date_folder(dt, options.folder_layout))
            reason = f"дата: {info.date_source}; {visual.low_reason}"
        elif options.separate_screenshots and info.is_screenshot:
            category = CAT_SHOT
            base = Path(SHOT_DIR) / layout_date_folder(dt, options.folder_layout)
            reason = f"дата: {info.date_source}; признак: {info.screenshot_reason}"
            if v_ok and visual.has_text:
                reason += f"; распознан текст: {visual.text_words} сл."
        else:
            category = CAT_PHOTO
            category = CAT_VIDEO if info.kind == "video" else CAT_PHOTO
            base = category_date_folder(dt, category, options)
            reason = f"дата: {info.date_source}"
            if info.camera:
                reason += f"; камера: {info.camera}"

        dest_rel = _unique_rel(dest_root, base / rel.name, used)
        plan.items.append(PlanItem(
            source=info.path, rel_source=rel, dest_rel=dest_rel,
            category=category, info=info, reason=reason, visual=visual,
        ))

    return plan


# ---------------------------------------------------------------------------
# Применение плана
# ---------------------------------------------------------------------------

@dataclass
class ApplyResult:
    journal_path: Optional[Path] = None
    report_path: Optional[Path] = None
    meter_registry_path: Optional[Path] = None
    copied: int = 0
    moved: int = 0
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False

    @property
    def processed(self) -> int:
        return self.copied + self.moved


METER_CSV_HEADER = [
    "Дата применения", "Дата съёмки", "Тип", "Показания",
    "Файл", "Исходный файл", "Текст OCR", "Адрес",
]


def _default_address(options: Optional[Options] = None,
                     source_root: Optional[Path] = None) -> str:
    """Адрес объекта для истории показаний.

    Берётся из параметра «Адрес для истории показаний»; если он пуст — имя
    исходной папки (понятная подпись по умолчанию).
    """
    if options is not None and (options.meter_address or "").strip():
        return options.meter_address.strip()
    if source_root is not None:
        try:
            name = Path(source_root).name
        except (TypeError, ValueError):
            name = ""
        if name:
            return name
    return "Без адреса"


def _append_meter_registry(dest_root: Path, item: PlanItem, dest: Path,
                           address: str = "") -> Optional[Path]:
    """Дописывает строку о показаниях счётчика в общий CSV в папке журнала.

    Файл «Показания_счётчиков.csv» (разделитель «;», кодировка UTF-8 с BOM, чтобы
    Excel открывал русский текст без настроек) создаётся при первой записи и
    только дополняется. Возвращает путь к CSV или None, если это не счётчик.
    """
    visual = item.visual
    if visual is None or not visual.is_meter:
        return None
    journal_dir = Path(dest_root) / JOURNAL_DIR
    journal_dir.mkdir(parents=True, exist_ok=True)
    csv_path = journal_dir / METER_REGISTRY_NAME
    dt = _info_datetime(item.info)
    try:
        rel_dest = str(dest.relative_to(dest_root))
    except ValueError:
        rel_dest = str(dest)
    ocr_text = visual.ocr_text or ""
    if len(ocr_text) > 1000:
        ocr_text = ocr_text[:1000] + "…"
    row = [
        datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
        dt.strftime("%d.%m.%Y %H:%M"),
        METER_FOLDERS.get(visual.meter_kind, "Другое"),
        ", ".join(visual.readings) if visual.readings else "",
        rel_dest,
        str(item.source),
        ocr_text,
        address or "",
    ]
    new_file = not csv_path.exists() or csv_path.stat().st_size == 0
    if new_file:
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow(METER_CSV_HEADER)
            writer.writerow(row)
    else:
        with open(csv_path, "a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow(row)
    return csv_path


def _copy_file_new(src: Path, dest: Path) -> None:
    """Копирует файл, гарантированно не перезаписывая существующий."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with open(src, "rb") as fs, open(dest, "xb") as fd:
            created = True
            shutil.copyfileobj(fs, fd, HASH_CHUNK)
        shutil.copystat(src, dest)
    except Exception:
        if created:
            try:
                dest.unlink()
            except OSError:
                pass
        raise


def _move_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(f"Файл уже существует: {dest}")
    shutil.move(str(src), str(dest))


def apply_plan(
    plan: Plan,
    progress: Optional[ProgressCB] = None,
    cancel: Optional[threading.Event] = None,
) -> ApplyResult:
    """Выполняет план: копирует или перемещает файлы, ведёт журнал."""
    progress = progress or _noop
    result = ApplyResult()
    dest_root = Path(plan.dest_root)
    source_root = Path(plan.source_root)
    mode = plan.options.mode if plan.options.mode in (MODE_COPY, MODE_MOVE) else MODE_COPY
    journal_dir = dest_root / JOURNAL_DIR

    items = plan.to_apply()
    total = len(items)
    if total == 0:
        return result

    try:
        journal_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result.errors.append(f"Не удалось создать папку журнала {journal_dir}: {exc}")
        return result

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    journal_path = journal_dir / f"journal_{stamp}.jsonl"
    n = 1
    while journal_path.exists():
        journal_path = journal_dir / f"journal_{stamp}-{n}.jsonl"
        n += 1
    result.journal_path = journal_path

    def write_record(record: dict) -> None:
        with open(journal_path, "a", encoding="utf-8") as jf:
            jf.write(json.dumps(record, ensure_ascii=False) + "\n")

    try:
        write_record({
            "type": "header",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "source_root": str(source_root),
            "dest_root": str(dest_root),
            "mode": mode,
            "planned": total,
        })
    except OSError as exc:
        result.errors.append(f"Не удалось записать журнал: {exc}")
        return result

    used: set[str] = set()
    for idx, item in enumerate(items, start=1):
        if cancel is not None and cancel.is_set():
            result.cancelled = True
            break
        progress("Применение плана", idx, total, str(item.rel_source))

        src = Path(item.source)
        rel = item.dest_rel
        if rel is None:
            continue
        # Страховка от гонок: имя не должно существовать на диске.
        rel = _unique_rel(dest_root, rel, used)
        dest = dest_root / rel

        try:
            if mode == MODE_MOVE:
                if not src.exists():
                    raise FileNotFoundError(f"исходный файл не найден: {src}")
                _move_file(src, dest)
                result.moved += 1
                action = "move"
            else:
                if not src.exists():
                    raise FileNotFoundError(f"исходный файл не найден: {src}")
                _copy_file_new(src, dest)
                result.copied += 1
                action = "copy"
            write_record({
                "type": "op",
                "action": action,
                "source": str(src),
                "dest": str(dest),
                "size": item.size,
                "category": item.category,
            })
            # Показания счётчиков попадают в отдельный CSV-реестр.
            if item.category == CAT_METER and item.visual is not None and item.visual.is_meter:
                try:
                    address = _default_address(options=plan.options,
                                               source_root=source_root)
                    reg = _append_meter_registry(dest_root, item, dest, address)
                    if reg is not None:
                        result.meter_registry_path = reg
                except OSError as exc:
                    result.errors.append(
                        f"Не удалось записать показания счётчика ({item.rel_source}): {exc}"
                    )
        except Exception as exc:  # noqa: BLE001 - продолжаем обработку остальных
            message = f"{item.rel_source}: {exc}"
            result.errors.append(message)
            try:
                write_record({"type": "error", "source": str(src), "dest": str(dest),
                              "error": str(exc)})
            except OSError:
                pass

    try:
        write_record({
            "type": "footer",
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "copied": result.copied,
            "moved": result.moved,
            "errors": len(result.errors),
            "cancelled": result.cancelled,
        })
    except OSError as exc:
        result.errors.append(f"Не удалось дописать журнал: {exc}")

    # Автоматически сохраняем отчёт рядом с журналом.
    try:
        report_path = journal_dir / f"{REPORT_PREFIX}_{stamp}.txt"
        suffix = 1
        while report_path.exists():
            report_path = journal_dir / f"{REPORT_PREFIX}_{stamp}-{suffix}.txt"
            suffix += 1
        report_path.write_text(
            build_report(plan, applied=result, mode=mode), encoding="utf-8"
        )
        result.report_path = report_path
    except OSError:
        pass

    return result


# ---------------------------------------------------------------------------
# Отмена последнего применения
# ---------------------------------------------------------------------------

@dataclass
class UndoResult:
    journal_path: Optional[Path] = None
    deleted: int = 0
    restored: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    ok: bool = False


def _prune_empty_dirs(folder: Path, stop_root: Path) -> None:
    """Удаляет пустые папки, поднимаясь вверх до stop_root (не включая его)."""
    stop = stop_root.resolve()
    current = folder
    while True:
        try:
            current_res = current.resolve()
        except OSError:
            break
        if current_res == stop or stop not in current_res.parents:
            break
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def find_last_journal(dest_root) -> Optional[Path]:
    journal_dir = Path(dest_root) / JOURNAL_DIR
    if not journal_dir.is_dir():
        return None
    journals = [p for p in journal_dir.glob("journal_*.jsonl") if p.is_file()]
    if not journals:
        return None
    journals.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return journals[0]


def undo_last(
    dest_root,
    progress: Optional[ProgressCB] = None,
) -> UndoResult:
    """Откатывает последнее применение: удаляет созданные копии или возвращает файлы."""
    progress = progress or _noop
    dest_root = Path(dest_root)
    res = UndoResult()
    journal = find_last_journal(dest_root)
    if journal is None:
        return res
    res.journal_path = journal

    ops: list[dict] = []
    try:
        for line in journal.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue  # например, оборванная последняя строка
            if rec.get("type") == "op":
                ops.append(rec)
    except OSError as exc:
        res.errors.append(f"Не удалось прочитать журнал: {exc}")
        return res

    total = len(ops)
    for idx, rec in enumerate(reversed(ops), start=1):
        progress("Отмена изменений", idx, total, Path(rec.get("dest", "")).name)
        src = Path(rec["source"])
        dst = Path(rec["dest"])
        action = rec.get("action")
        try:
            if action == "copy":
                if not dst.exists():
                    res.skipped.append(f"файл уже отсутствует: {dst}")
                    continue
                dst.unlink()
                res.deleted += 1
                _prune_empty_dirs(dst.parent, dest_root)
            elif action == "move":
                if dst.exists() and not src.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(src))
                    res.restored += 1
                    _prune_empty_dirs(dst.parent, dest_root)
                elif not dst.exists() and src.exists():
                    res.skipped.append(f"файл уже возвращён: {src}")
                elif src.exists():
                    res.skipped.append(f"по исходному пути уже есть файл: {src}")
                else:
                    res.skipped.append(f"файл не найден: {dst}")
            else:
                res.skipped.append(f"неизвестное действие «{action}»: {dst}")
        except OSError as exc:
            res.errors.append(f"{dst}: {exc}")

    # Помечаем журнал как отменённый, чтобы повторная отмена взяла предыдущий.
    # Имя должно быть уникальным: за одну секунду может быть несколько отмен.
    try:
        target = journal.with_name(journal.name + ".undone")
        suffix = 1
        while target.exists():
            target = journal.with_name(f"{journal.name}.undone-{suffix}")
            suffix += 1
        journal.rename(target)
        res.ok = True
    except OSError as exc:
        res.errors.append(f"Не удалось пометить журнал как отменённый: {exc}")

    return res


# ---------------------------------------------------------------------------
# История показаний счётчиков (по CSV-реестру) и поиск по плану
# ---------------------------------------------------------------------------

@dataclass
class MeterRecord:
    """Одна строка реестра показаний счётчиков."""
    address: str
    kind: str                       # «Электричество» / «Вода» / «Газ» / «Другое»
    taken_at: Optional[datetime]
    applied_at: Optional[datetime]
    readings: list[str]
    numbers: list[float]
    file: str = ""
    source: str = ""
    ocr_text: str = ""


@dataclass
class MeterMonth:
    """Сводка показаний за месяц по адресу и типу счётчика."""
    address: str
    kind: str
    month: str                      # «ГГГГ-ММ»
    readings: list[str]
    value: Optional[float]          # первое числовое показание последней записи месяца
    delta: Optional[float] = None   # расход к предыдущему месяцу с показанием
    count: int = 1                  # сколько записей за месяц
    taken_at: Optional[datetime] = None


@dataclass
class MeterSummary:
    """Итог по адресу и типу счётчика: первое/последнее показание и расход."""
    address: str
    kind: str
    records: int
    points: int
    first_value: Optional[float]
    last_value: Optional[float]
    change: Optional[float]
    first_month: str
    last_month: str


_HISTORY_DATE_FORMATS = (
    "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y",
    "%d.%m.%y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
)


def parse_history_date(text) -> Optional[datetime]:
    """Разбирает дату из реестра показаний; при ошибке возвращает None."""
    s = str(text or "").strip()
    if not s:
        return None
    for fmt in _HISTORY_DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def meter_history_path(dest_root) -> Path:
    """Путь к CSV-реестру показаний в папке назначения."""
    return Path(dest_root) / JOURNAL_DIR / METER_REGISTRY_NAME


def meter_kind_label(label: str) -> str:
    """Нормализует тип счётчика из реестра в название папки."""
    text = (label or "").strip()
    if not text:
        return "Другое"
    low = text.casefold().replace("ё", "е")
    for kind, title in METER_FOLDERS.items():
        if low in (title.casefold().replace("ё", "е"), kind.casefold(),
                   METER_TITLES[kind].casefold().replace("ё", "е")):
            return title
    if "электр" in low or "квт" in low or "kw" in low:
        return "Электричество"
    if "вод" in low or "хвс" in low or "гвс" in low:
        return "Вода"
    if "газ" in low:
        return "Газ"
    return "Другое"


def parse_reading_numbers(readings) -> list[float]:
    """Числовые значения из списка показаний (строки вида «00123», «123,5»)."""
    numbers: list[float] = []
    for token in readings or ():
        cleaned = str(token).replace(" ", "").replace("\u00a0", "").replace(",", ".")
        if not cleaned:
            continue
        try:
            value = float(cleaned)
        except ValueError:
            continue
        if math.isfinite(value):
            numbers.append(value)
    return numbers


def _split_registry_readings(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[,;]", text or "") if part.strip()]


def load_meter_history(dest_root) -> list[MeterRecord]:
    """Читает CSV-реестр показаний из _Журнал папки назначения.

    Поддерживает и старый формат из 7 колонок (без «Адрес»), и новый с адресом.
    При отсутствии/повреждении файла возвращает пустой список (без исключений).
    """
    path = meter_history_path(dest_root)
    records: list[MeterRecord] = []
    if not path.is_file():
        return records
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f, delimiter=";"))
    except (OSError, csv.Error, UnicodeError):
        return records
    if not rows:
        return records
    col = {"applied": 0, "taken": 1, "kind": 2, "readings": 3,
           "file": 4, "source": 5, "ocr": 6, "address": 7}
    names = {
        "дата применения": "applied", "дата съёмки": "taken", "тип": "kind",
        "показания": "readings", "файл": "file", "исходный файл": "source",
        "текст ocr": "ocr", "адрес": "address",
    }
    start = 0
    header = [c.strip().casefold() for c in rows[0]]
    if header and header[0].startswith("дата применения"):
        for idx, name in enumerate(header):
            if name in names:
                col[names[name]] = idx
        start = 1

    def cell(row: list[str], key: str) -> str:
        idx = col[key]
        return row[idx].strip() if idx < len(row) else ""

    for row in rows[start:]:
        if not row or not any(c.strip() for c in row):
            continue
        readings = _split_registry_readings(cell(row, "readings"))
        numbers = parse_reading_numbers(readings)
        taken = parse_history_date(cell(row, "taken"))
        applied = parse_history_date(cell(row, "applied"))
        source = cell(row, "source")
        address = cell(row, "address")
        if not address:
            # Старые записи без колонки «Адрес»: подпись по папке исходного файла.
            if source:
                try:
                    address = Path(source).parent.name or Path(source).stem
                except (TypeError, ValueError):
                    address = ""
            address = address or "Без адреса"
        records.append(MeterRecord(
            address=address,
            kind=meter_kind_label(cell(row, "kind")),
            taken_at=taken,
            applied_at=applied,
            readings=readings,
            numbers=numbers,
            file=cell(row, "file"),
            source=source,
            ocr_text=cell(row, "ocr"),
        ))
    return records


def _record_month(record: MeterRecord) -> str:
    dt = record.taken_at or record.applied_at
    return dt.strftime("%Y-%m") if dt else "—"


def summarize_meter_history(records: list[MeterRecord]) -> list[MeterMonth]:
    """Сводит записи реестра по месяцам (адрес + тип + месяц).

    За месяц берётся последняя по дате съёмки запись; её первое числовое
    показание считается показанием месяца. Расход (delta) — разница с предыдущим
    месяцем того же адреса и типа; если показание уменьшилось (сброс/замена
    счётчика), расход не считается.
    """
    groups: dict[tuple[str, str, str], list[MeterRecord]] = {}
    for rec in records:
        key = (rec.address, rec.kind, _record_month(rec))
        groups.setdefault(key, []).append(rec)

    months: list[MeterMonth] = []
    for (address, kind, month), recs in groups.items():
        ordered = sorted(recs, key=lambda r: (
            r.taken_at or r.applied_at or datetime.min,
            r.applied_at or datetime.min,
        ))
        latest = ordered[-1]
        value = latest.numbers[0] if latest.numbers else None
        months.append(MeterMonth(
            address=address, kind=kind, month=month,
            readings=list(latest.readings), value=value,
            count=len(recs), taken_at=latest.taken_at or latest.applied_at,
        ))
    months.sort(key=lambda m: (m.address.casefold(), m.kind, m.month))

    previous: dict[tuple[str, str], Optional[float]] = {}
    for m in months:
        key = (m.address, m.kind)
        prev_value = previous.get(key)
        if m.value is not None and prev_value is not None and m.value >= prev_value:
            m.delta = round(m.value - prev_value, 3)
        else:
            m.delta = None
        if m.value is not None:
            previous[key] = m.value
    return months


def meter_summaries(records: list[MeterRecord],
                    months: Optional[list[MeterMonth]] = None) -> list[MeterSummary]:
    """Сводка по адресам и типам счётчиков: первое/последнее показание, расход."""
    if months is None:
        months = summarize_meter_history(records)
    counts: dict[tuple[str, str], int] = {}
    for rec in records:
        key = (rec.address, rec.kind)
        counts[key] = counts.get(key, 0) + 1
    grouped: dict[tuple[str, str], list[MeterMonth]] = {}
    for m in months:
        grouped.setdefault((m.address, m.kind), []).append(m)
    result: list[MeterSummary] = []
    for (address, kind), items in grouped.items():
        items.sort(key=lambda m: m.month)
        values = [m.value for m in items if m.value is not None]
        first = values[0] if values else None
        last = values[-1] if values else None
        change = (round(last - first, 3)
                  if first is not None and last is not None and last >= first else None)
        result.append(MeterSummary(
            address=address, kind=kind,
            records=counts.get((address, kind), 0),
            points=len(values), first_value=first, last_value=last, change=change,
            first_month=items[0].month, last_month=items[-1].month,
        ))
    result.sort(key=lambda s: (s.address.casefold(), s.kind))
    return result


def format_number(value: Optional[float]) -> str:
    """Число для интерфейса/отчёта: целое без дробной части, дробное — с запятой."""
    if value is None:
        return "—"
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.3f}".rstrip("0").rstrip(".").replace(".", ",")


def format_month(month: str) -> str:
    """«2024-05» → «Май 2024» (для таблиц истории и отчётов)."""
    match = re.fullmatch(r"(\d{4})-(\d{2})", str(month or "").strip())
    if match:
        number = int(match.group(2))
        if 1 <= number <= 12:
            return f"{MONTHS_RU[number - 1]} {match.group(1)}"
    return str(month or "—")


# --- поиск по плану ---------------------------------------------------------

SEARCH_ALL_CATEGORIES = "Все категории"


def _search_norm(value) -> str:
    return str(value or "").casefold().replace("ё", "е")


def item_search_text(item: PlanItem) -> str:
    """Текст, по которому ищется файл в плане (имя, путь, причина, OCR и т. п.)."""
    parts = [
        str(item.rel_source), str(item.dest_rel or ""), item.category,
        item.reason, item.duplicate_of,
    ]
    vis = item.visual
    if vis is not None:
        parts.extend([
            vis.ocr_text, vis.receipt_shop, vis.receipt_total, vis.receipt_date,
            vis.doc_reason, vis.low_reason, vis.meter_kind,
            " ".join(vis.readings), " ".join(vis.meter_labels),
        ])
    return _search_norm(" ".join(parts))


def prepare_search_terms(query) -> list[str]:
    """Разбивает поисковый запрос на слова (регистр и «ё» не важны)."""
    return [term for term in _search_norm(query).split() if term]


def item_matches(item: PlanItem, terms: list[str],
                 category: Optional[str] = None) -> bool:
    """Подходит ли файл плана под слова поиска (все слова) и категорию."""
    if category and category != SEARCH_ALL_CATEGORIES and item.category != category:
        return False
    if not terms:
        return True
    haystack = item_search_text(item)
    return all(term in haystack for term in terms)


def search_plan(plan: Plan, query: str = "",
                category: Optional[str] = None) -> list[PlanItem]:
    """Ищет файлы плана по имени/пути/причине/распознанному тексту и категории."""
    terms = prepare_search_terms(query)
    return [it for it in plan.items if item_matches(it, terms, category)]


# ---------------------------------------------------------------------------
# Отчёт
# ---------------------------------------------------------------------------

def build_report(plan: Plan, applied: Optional[ApplyResult] = None,
                 mode: Optional[str] = None) -> str:
    """Формирует текстовый отчёт по плану (и результату применения)."""
    opts = plan.options
    mode = mode or opts.mode
    counts = plan.counts()
    lines: list[str] = []
    lines.append("ОТЧЁТ СОРТИРОВКИ ФОТОГРАФИЙ")
    lines.append("=" * 60)
    lines.append(f"Дата формирования: {datetime.now():%d.%m.%Y %H:%M:%S}")
    lines.append(f"Источник: {plan.source_root}")
    lines.append(f"Назначение: {plan.dest_root}")
    lines.append("Режим: " + ("перемещение" if mode == MODE_MOVE else "копирование"))
    lines.append("Параметры: " + describe_options(opts))
    filters_desc = describe_filters(opts)
    if filters_desc:
        lines.append("Фильтры отбора: " + filters_desc)
    lines.append("")
    total_found = len(plan.items) + plan.filtered_out
    lines.append(f"Всего найдено файлов: {total_found}")
    if plan.filtered_out:
        lines.append(f"Отфильтровано при отборе: {plan.filtered_out}")
        for reason, cnt in sorted(plan.filter_reasons.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  {reason}: {cnt}")
    lines.append(f"  Фото:          {counts.get(CAT_PHOTO, 0)}")
    lines.append(f"  Скриншоты:     {counts.get(CAT_SHOT, 0)}")
    lines.append(f"  Документы:     {counts.get(CAT_DOC, 0)}")
    lines.append(f"  Чеки:          {counts.get(CAT_RECEIPT, 0)}")
    lines.append(f"  Счётчики:      {counts.get(CAT_METER, 0)}")
    lines.append(f"  Неважное:      {counts.get(CAT_LOW, 0)}")
    lines.append(f"  Видео:         {counts.get(CAT_VIDEO, 0)}")
    lines.append(f"  Дубликаты:     {counts.get(CAT_DUP, 0)}")
    lines.append(f"  Похожие:       {counts.get(CAT_SIMILAR, 0)}")
    lines.append(f"  Проблемные:    {counts.get(CAT_PROBLEM, 0)}")
    lines.append(f"  Объём к обработке: {format_size(plan.total_bytes())}")
    if plan.warnings:
        lines.append("")
        lines.append("ПРЕДУПРЕЖДЕНИЯ")
        for warning in plan.warnings:
            lines.append(f"  - {warning}")

    if applied is not None:
        lines.append("")
        lines.append("РЕЗУЛЬТАТ ПРИМЕНЕНИЯ")
        lines.append(f"  Скопировано: {applied.copied}")
        lines.append(f"  Перемещено:  {applied.moved}")
        lines.append(f"  Ошибок:      {len(applied.errors)}")
        if applied.cancelled:
            lines.append("  Операция была прервана пользователем.")
        for err in applied.errors:
            lines.append(f"  ОШИБКА: {err}")

    # --- План -------------------------------------------------------------
    lines.append("")
    lines.append("ПЛАН ПЕРЕМЕЩЕНИЯ ФАЙЛОВ")
    lines.append("-" * 60)
    for it in plan.to_apply():
        lines.append(f"[{it.category}] {it.rel_source}  ->  {it.dest_rel}")
        if it.reason:
            lines.append(f"    причина: {it.reason}")

    # --- Счётчики ---------------------------------------------------------
    meters = plan.meters()
    lines.append("")
    lines.append(f"ПОКАЗАНИЯ СЧЁТЧИКОВ ({len(meters)})")
    lines.append("-" * 60)
    if not meters:
        lines.append("Счётчики не найдены.")
    for it in meters:
        vis = it.visual
        lines.append(f"{it.rel_source}  ->  {it.dest_rel}")
        lines.append(f"    тип: {METER_FOLDERS.get(vis.meter_kind, 'Другое')}")
        readings = ", ".join(vis.readings) if vis.readings else "не распознаны"
        lines.append(f"    показания (кандидаты): {readings}")
        if vis.ocr_text:
            snippet = vis.ocr_text
            if len(snippet) > 300:
                snippet = snippet[:300] + "…"
            lines.append(f"    текст OCR: {snippet}")

    # --- Чеки -------------------------------------------------------------
    receipts = plan.receipts()
    lines.append("")
    lines.append(f"ЧЕКИ ({len(receipts)})")
    lines.append("-" * 60)
    if not receipts:
        lines.append("Чеки не найдены.")
    for it in receipts:
        vis = it.visual
        lines.append(f"{it.rel_source}  ->  {it.dest_rel}")
        lines.append(
            f"    сумма: {vis.receipt_total or '—'}; магазин: {vis.receipt_shop or '—'}; "
            f"дата в чеке: {vis.receipt_date or '—'}"
        )
        if vis.ocr_text:
            snippet = vis.ocr_text
            if len(snippet) > 300:
                snippet = snippet[:300] + "…"
            lines.append(f"    текст OCR: {snippet}")

    # --- Похожие фото (pHash) ---------------------------------------------
    similars = plan.similars()
    lines.append("")
    lines.append(f"ПОХОЖИЕ ФОТО ({len(similars)})")
    lines.append("-" * 60)
    if not similars:
        lines.append("Похожих кадров не найдено.")
    for it in similars:
        lines.append(f"{it.rel_source}  ->  {it.dest_rel}")
        lines.append(f"    {it.reason}")

    # --- Дубликаты --------------------------------------------------------
    dups = plan.duplicates()
    lines.append("")
    lines.append(f"ДУБЛИКАТЫ ({len(dups)})")
    lines.append("-" * 60)
    if not dups:
        lines.append("Дубликатов не найдено.")
    for it in dups:
        lines.append(f"{it.rel_source}  ->  {it.dest_rel}")
        lines.append(f"    {it.reason}")
        lines.append(f"    размер: {format_size(it.size)}")

    # --- Проблемные -------------------------------------------------------
    probs = plan.problems()
    lines.append("")
    lines.append(f"ПРОБЛЕМНЫЕ ФАЙЛЫ ({len(probs)})")
    lines.append("-" * 60)
    if not probs:
        lines.append("Проблемных файлов не найдено.")
    for it in probs:
        lines.append(f"{it.rel_source} — {it.reason}")
        lines.append(f"    полный путь: {it.source}")
        lines.append(f"    размер: {format_size(it.size)}")

    lines.append("")
    return "\n".join(lines)
