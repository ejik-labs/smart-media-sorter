"""Чтение метаданных фотографий и видео.

Модуль не бросает исключений наружу: любая проблема с файлом
возвращается в поле ``FileInfo.problem``.
"""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Подключение Pillow (необязательно на этапе импорта)
# ---------------------------------------------------------------------------

PIL_OK = False
PIL_ERROR = ""
HEIF_OK = False

try:
    from PIL import Image, UnidentifiedImageError

    PIL_OK = True
    # Очень большие панорамы не должны считаться «бомбой декомпрессии».
    try:
        Image.MAX_IMAGE_PIXELS = 400_000_000
    except Exception:
        pass
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
        HEIF_OK = True
    except Exception:
        HEIF_OK = False
except Exception as exc:  # pragma: no cover - зависит от окружения
    Image = None  # type: ignore[assignment]
    UnidentifiedImageError = Exception  # type: ignore[assignment,misc]
    PIL_ERROR = str(exc)


# ---------------------------------------------------------------------------
# Расширения файлов
# ---------------------------------------------------------------------------

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".jpe", ".png", ".gif", ".bmp", ".webp",
    ".tif", ".tiff", ".heic", ".heif", ".avif",
}
RAW_EXTS = {
    ".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".raf", ".rw2", ".srw", ".pef",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".avi", ".mkv", ".wmv",
    ".webm", ".mpg", ".mpeg", ".mts", ".m2ts",
}
ALL_EXTS = IMAGE_EXTS | RAW_EXTS | VIDEO_EXTS

MONTHS_RU = [
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]

# Разрешения, типичные для мониторов и экранов телефонов (портрет и ландшафт).
SCREEN_RESOLUTIONS = {
    (1024, 768), (1280, 720), (1280, 800), (1280, 1024), (1366, 768),
    (1440, 900), (1536, 864), (1600, 900), (1680, 1050), (1920, 1080),
    (1920, 1200), (2048, 1152), (2560, 1440), (2560, 1600), (2880, 1800),
    (3440, 1440), (3840, 2160), (5120, 2880),
    # телефоны
    (750, 1334), (828, 1792), (1080, 1920), (1080, 2160), (1080, 2340),
    (1080, 2400), (1125, 2436), (1170, 2532), (1179, 2556), (1200, 1920),
    (1242, 2688), (1260, 2800), (1284, 2778), (1290, 2796), (1320, 2868),
    (1440, 2960), (1440, 3040), (1440, 3088), (1440, 3120), (1440, 3200),
    (1800, 2880), (2160, 3840), (2340, 1080), (2400, 1080), (2532, 1170),
    (2556, 1179), (2688, 1242), (2778, 1284), (2796, 1290),
    (2800, 1260), (2868, 1320), (3088, 1440), (3120, 1440), (3200, 1440),
    (3840, 2160), (1920, 1080),
}
# Добавляем зеркальные (портретные) варианты всех разрешений.
SCREEN_RESOLUTIONS |= {(h, w) for (w, h) in list(SCREEN_RESOLUTIONS)}


# ---------------------------------------------------------------------------
# Модель результата анализа
# ---------------------------------------------------------------------------

@dataclass
class FileInfo:
    path: Path
    size: int
    mtime: float
    kind: str                      # "image" | "raw" | "video"
    taken_at: datetime | None = None
    date_source: str = ""          # "EXIF", "метаданные видео", "имя файла", "дата файла"
    width: int | None = None
    height: int | None = None
    camera: str = ""
    image_format: str = ""
    is_screenshot: bool = False
    screenshot_reason: str = ""
    problem: str = ""              # непустая строка => проблемный файл


# ---------------------------------------------------------------------------
# Вспомогательные функции даты
# ---------------------------------------------------------------------------

def _valid_year(year: int) -> bool:
    return 1990 <= year <= datetime.now().year + 1


def _safe_datetime(year, month, day, hour=0, minute=0, second=0) -> datetime | None:
    try:
        year, month, day, hour, minute, second = (
            int(year), int(month), int(day), int(hour), int(minute), int(second))
        if not _valid_year(year):
            return None
        return datetime(year, month, day, hour, minute, second)
    except (TypeError, ValueError):
        return None


def _parse_exif_datetime(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, bytes):
        value = value.decode("ascii", "ignore")
    text = str(value).strip().strip("\x00").strip()
    if not text:
        return None
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M", "%Y:%m:%d"):
        try:
            dt = datetime.strptime(text[:19].strip(), fmt)
        except ValueError:
            continue
        if _valid_year(dt.year):
            return dt
    return None


# Шаблоны дат в имени файла ------------------------------------------------

# 20240517_123456, 2024-05-17 12-34-56, Screenshot 2024-05-17 at 12.34.56,
# IMG_20240517_123456, PXL_20240517_123456789, VID_20240517_123456
_FN_DATETIME_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:[ _T.-]*at[ _.-]*|[ _T.-]+)"
    r"([01]\d|2[0-3])[-_.:]?([0-5]\d)[-_.:]?([0-5]\d)"
)
# 20240517123456 (14 цифр подряд)
_FN_DATETIME_COMPACT_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])"
    r"([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?!\d)"
)
# 2024-05-17 / 2024_05_17 / 2024.05.17
_FN_DATE_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.](0[1-9]|1[0-2])[-_.](0[1-9]|[12]\d|3[01])(?!\d)"
)


def date_from_filename(name: str) -> datetime | None:
    for rx in (_FN_DATETIME_RE, _FN_DATETIME_COMPACT_RE):
        m = rx.search(name)
        if m:
            dt = _safe_datetime(*m.groups()[:6])
            if dt:
                return dt
    m = _FN_DATE_RE.search(name)
    if m:
        dt = _safe_datetime(m.group(1), m.group(2), m.group(3))
        if dt:
            return dt
    return None


def _fallback_date(info: FileInfo) -> None:
    """Заполняет дату съёмки по имени файла или дате изменения."""
    dt = date_from_filename(info.path.name)
    if dt:
        info.taken_at = dt
        info.date_source = "имя файла"
        return
    try:
        info.taken_at = datetime.fromtimestamp(info.mtime)
        info.date_source = "дата файла"
    except (OSError, OverflowError, ValueError):
        info.taken_at = datetime(1970, 1, 1)
        info.date_source = "дата файла"


# ---------------------------------------------------------------------------
# Скриншоты и картинки из мессенджеров
# ---------------------------------------------------------------------------

_SCREENSHOT_NAME_RE = re.compile(
    r"("
    r"screenshot|screen[\s_-]?shot|скриншот|снимок[\s_-]?экрана|"
    r"snipping|snip_|cleanshot|monosnap|flameshot|sharex|bandicam|lightshot|"
    r"kxshot|spectacle|"
    r"whatsapp[\s_-]?(image|photo|video)|img-\d{8}-wa\d+|"
    r"telegram|photo_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}|"
    r"viber|signal[\s_-]?attachment|messenger"
    r")",
    re.IGNORECASE,
)


def screenshot_by_name(name: str) -> bool:
    return bool(_SCREENSHOT_NAME_RE.search(name))


# ---------------------------------------------------------------------------
# Анализ изображений
# ---------------------------------------------------------------------------

def _clean(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    return str(value).strip().strip("\x00").strip()


def _detect_screenshot(info: FileInfo, exif_camera: bool, exif_date: bool) -> None:
    """Эвристика: имя файла, затем отсутствие данных камеры + формат/размер."""
    if screenshot_by_name(info.path.name):
        info.is_screenshot = True
        info.screenshot_reason = "имя файла"
        return
    if exif_camera or exif_date:
        return
    w, h = info.width or 0, info.height or 0
    if (w, h) in SCREEN_RESOLUTIONS:
        info.is_screenshot = True
        info.screenshot_reason = "разрешение экрана без данных камеры"
        return
    if info.image_format in ("PNG", "BMP", "GIF"):
        info.is_screenshot = True
        info.screenshot_reason = f"{info.image_format} без данных камеры"


def analyze_image(path: Path) -> FileInfo:
    try:
        st = path.stat()
    except OSError as exc:
        return FileInfo(path=path, size=0, mtime=0.0, kind="image",
                        problem=f"нет доступа к файлу: {exc}", date_source="дата файла",
                        taken_at=datetime(1970, 1, 1))

    ext = path.suffix.lower()
    info = FileInfo(path=path, size=st.st_size, mtime=st.st_mtime,
                    kind="raw" if ext in RAW_EXTS else "image")

    if st.st_size == 0:
        info.problem = "пустой файл (0 байт)"
        _fallback_date(info)
        if screenshot_by_name(path.name):
            info.is_screenshot = True
            info.screenshot_reason = "имя файла"
        return info

    if info.kind == "raw" or not PIL_OK:
        _fallback_date(info)
        return info

    # HEIC/HEIF/AVIF читаются только с плагином pillow-heif. Если его нет,
    # не объявляем файл повреждённым — просто берём дату из имени/файла.
    if ext in {".heic", ".heif", ".avif"} and not HEIF_OK:
        info.image_format = "HEIF" if ext != ".avif" else "AVIF"
        _fallback_date(info)
        return info

    width = height = None
    fmt = ""
    exif_camera = False
    exif_date = False
    camera = ""
    try:
        with Image.open(path) as im:
            width, height = im.size
            fmt = (im.format or "").upper()
            info.image_format = fmt
            info.width, info.height = width, height
            try:
                exif = im.getexif()
            except Exception:
                exif = None
            if exif:
                exif_ifd = {}
                try:
                    exif_ifd = exif.get_ifd(0x8769) or {}
                except Exception:
                    exif_ifd = {}
                make = _clean(exif.get(271))
                model = _clean(exif.get(272))
                if make or model:
                    exif_camera = True
                    camera = " ".join(p for p in (make, model) if p)
                dto = _parse_exif_datetime(exif_ifd.get(36867) or exif.get(36867))
                dtd = _parse_exif_datetime(exif_ifd.get(36868) or exif.get(36868))
                dt0 = _parse_exif_datetime(exif.get(306))
                dt = dto or dtd or dt0
                if dt:
                    info.taken_at = dt
                    info.date_source = "EXIF"
                    exif_date = True
                info.camera = camera
    except UnidentifiedImageError:
        info.problem = "файл повреждён или не является изображением"
    except Image.DecompressionBombError:  # type: ignore[union-attr]
        info.problem = "слишком большое изображение"
    except MemoryError:
        info.problem = "недостаточно памяти для чтения изображения"
    except Exception as exc:
        info.problem = f"файл повреждён или не читается ({type(exc).__name__})"

    if not info.problem:
        # Проверка целостности: verify() ловит обрезанные JPEG/PNG.
        # Для некоторых форматов (HEIF/AVIF) проверка может быть не реализована.
        try:
            with Image.open(path) as im2:
                im2.verify()
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
            info.problem = f"файл повреждён или обрезан ({type(exc).__name__})"
        except Exception:
            pass

    if info.problem:
        _fallback_date(info)
        return info

    if not width or not height:
        info.problem = "не удалось определить размеры изображения"
        _fallback_date(info)
        return info
    if max(width, height) < 200:
        info.problem = f"слишком маленькое изображение ({width}×{height})"
        _fallback_date(info)
        return info

    _detect_screenshot(info, exif_camera, exif_date)

    if info.taken_at is None:
        _fallback_date(info)
    return info


# ---------------------------------------------------------------------------
# Анализ видео
# ---------------------------------------------------------------------------

def _mp4_timestamp_to_datetime(seconds: int) -> datetime | None:
    """Время в MP4/MOV хранится в секундах с 1904-01-01."""
    # Некоторые устройства пишут 0 вместо даты — отсекаем.
    # (В версии 0 счётчик 32-битный и переполнится только в 2040 году.)
    if seconds <= 0:
        return None
    try:
        dt = datetime(1904, 1, 1) + timedelta(seconds=seconds)
    except (OverflowError, ValueError):
        return None
    if not _valid_year(dt.year) or dt.year < 1990:
        return None
    return dt


def _parse_mvhd(f, start: int, end: int) -> int | None:
    """Ищет атом mvhd внутри moov и возвращает время создания."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        header = f.read(8)
        if len(header) < 8:
            break
        size, kind = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size:
            break
        if kind == b"mvhd":
            f.seek(pos + header_size)
            payload = f.read(min(32, size - header_size))
            if payload:
                version = payload[0]
                if version == 1 and len(payload) >= 12:
                    return struct.unpack(">Q", payload[4:12])[0]
                if version == 0 and len(payload) >= 8:
                    return struct.unpack(">I", payload[4:8])[0]
            return None
        pos += size
    return None


def mp4_creation_time(path: Path) -> datetime | None:
    """Достаёт дату съёмки из MP4/MOV (атом moov/mvhd)."""
    try:
        file_size = path.stat().st_size
        with open(path, "rb") as f:
            pos = 0
            while pos + 8 <= file_size:
                f.seek(pos)
                header = f.read(8)
                if len(header) < 8:
                    break
                size, kind = struct.unpack(">I4s", header)
                header_size = 8
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                    header_size = 16
                elif size == 0:
                    size = file_size - pos
                if size < header_size:
                    break
                if kind == b"moov":
                    created = _parse_mvhd(f, pos + header_size, min(pos + size, file_size))
                    return _mp4_timestamp_to_datetime(created) if created else None
                pos += size
    except (OSError, struct.error, ValueError):
        return None
    return None


def analyze_video(path: Path) -> FileInfo:
    try:
        st = path.stat()
    except OSError as exc:
        return FileInfo(path=path, size=0, mtime=0.0, kind="video",
                        problem=f"нет доступа к файлу: {exc}", date_source="дата файла",
                        taken_at=datetime(1970, 1, 1))

    info = FileInfo(path=path, size=st.st_size, mtime=st.st_mtime, kind="video")
    ext = path.suffix.lower()

    if st.st_size == 0:
        info.problem = "пустой файл (0 байт)"
        _fallback_date(info)
        return info

    if ext in {".mp4", ".mov", ".m4v", ".3gp", ".3g2"}:
        dt = mp4_creation_time(path)
        if dt:
            info.taken_at = dt
            info.date_source = "метаданные видео"

    if info.taken_at is None:
        _fallback_date(info)
    return info


# ---------------------------------------------------------------------------
# Общая точка входа
# ---------------------------------------------------------------------------

def file_kind(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in RAW_EXTS:
        return "raw"
    if ext in VIDEO_EXTS:
        return "video"
    return None


def analyze_file(path: Path) -> FileInfo:
    """Анализирует один файл. Никогда не бросает исключений."""
    kind = file_kind(path)
    try:
        if kind == "video":
            return analyze_video(path)
        if kind in ("image", "raw"):
            return analyze_image(path)
    except Exception as exc:  # последний рубеж
        try:
            st = path.stat()
            size, mtime = st.st_size, st.st_mtime
        except OSError:
            size, mtime = 0, 0.0
        info = FileInfo(path=path, size=size, mtime=mtime, kind=kind or "image",
                        problem=f"ошибка анализа: {type(exc).__name__}: {exc}")
        _fallback_date(info)
        return info
    raise ValueError(f"Неподдерживаемый тип файла: {path}")
