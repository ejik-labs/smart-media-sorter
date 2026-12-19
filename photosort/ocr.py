"""Распознавание текста на изображениях (OCR).

Основной движок — встроенный Windows OCR (``Windows.Media.Ocr``) через пакеты
``winrt-*``: работает быстро, не требует скачивания моделей и распознаёт русский
язык, если в Windows установлен языковой пакет (обычно уже есть).

Запасной вариант — консольный Tesseract (``tesseract.exe`` в PATH или в стандартной
папке установки) с языками ``rus+eng``.

Если ни один движок недоступен, модуль не падает: :func:`engine_info` возвращает
пустую строку, а :func:`recognize` — пустой результат с описанием ошибки.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from . import docscan

try:
    from PIL import Image, ImageOps

    PIL_OK = True
except Exception:  # pragma: no cover - зависит от окружения
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    PIL_OK = False

# ---------------------------------------------------------------------------
# Windows OCR (winrt)
# ---------------------------------------------------------------------------

WINRT_OK = False
WINRT_ERROR = ""

try:
    from winrt.windows.globalization import Language as _WinLanguage
    from winrt.windows.graphics.imaging import BitmapDecoder as _WinBitmapDecoder
    from winrt.windows.media.ocr import OcrEngine as _WinOcrEngine
    from winrt.windows.storage.streams import (
        DataWriter as _WinDataWriter,
        InMemoryRandomAccessStream as _WinStream,
    )

    WINRT_OK = True
except Exception as exc:  # пакеты winrt-* не установлены или недоступны
    WINRT_ERROR = str(exc)

_thread_local = threading.local()
_engine_lock = threading.Lock()
_engine_checked = False
_engine_desc: str = ""
_engine_kind: str = ""          # "windows" | "tesseract" | ""
_tess_path: str = ""
_tess_langs: str = ""

OCR_MAX_SIDE = 1800


def _winrt_language_tag() -> str:
    """Выбирает язык для Windows OCR: русский, иначе английский, иначе любой."""
    if not WINRT_OK:
        return ""
    try:
        tags = [str(lang.language_tag) for lang in _WinOcrEngine.available_recognizer_languages]
    except Exception:
        return ""
    for tag in tags:
        if tag.lower() == "ru" or tag.lower().startswith("ru-"):
            return tag
    for tag in tags:
        if tag.lower().startswith("en"):
            return tag
    return tags[0] if tags else ""


def _get_winrt_engine():
    engine = getattr(_thread_local, "winrt_engine", None)
    if engine is not None:
        return engine
    tag = _winrt_language_tag()
    engine = None
    if tag:
        try:
            engine = _WinOcrEngine.try_create_from_language(_WinLanguage(tag))
        except Exception:
            engine = None
    if engine is None:
        try:
            engine = _WinOcrEngine.try_create_from_user_profile_languages()
        except Exception:
            engine = None
    _thread_local.winrt_engine = engine
    return engine


# ---------------------------------------------------------------------------
# Tesseract (запасной вариант)
# ---------------------------------------------------------------------------

def _tesseract_candidates() -> list[str]:
    result: list[str] = []
    env_cmd = os.environ.get("TESSERACT_CMD", "").strip()
    if env_cmd:
        result.append(env_cmd)
    which = shutil.which("tesseract")
    if which:
        result.append(which)
    for base in (
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ):
        if base:
            result.append(os.path.join(base, "Tesseract-OCR", "tesseract.exe"))
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        result.append(os.path.join(local, "Programs", "Tesseract-OCR", "tesseract.exe"))
    return result


def _tesseract_probe() -> tuple[str, str]:
    """Возвращает (путь к tesseract.exe, строку языков) или ("", "")."""
    for path in _tesseract_candidates():
        if not path or not os.path.isfile(path):
            continue
        try:
            flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
            proc = subprocess.run(
                [path, "--list-langs"], capture_output=True, timeout=15, creationflags=flags
            )
        except Exception:
            continue
        out = (proc.stdout or b"") + b"\n" + (proc.stderr or b"")
        langs = []
        for line in out.decode("utf-8", "ignore").splitlines():
            token = line.strip()
            if token and " " not in token and token.lower() not in ("list", "of", "available"):
                langs.append(token)
        if not langs:
            continue
        chosen = []
        if "rus" in langs:
            chosen.append("rus")
        if "eng" in langs:
            chosen.append("eng")
        if not chosen:
            chosen.append(langs[0])
        return path, "+".join(chosen)
    return "", ""


def _detect_engine() -> tuple[str, str, str, str, str]:
    """Возвращает (вид, описание, tess_path, tess_langs, winrt_tag)."""
    tag = _winrt_language_tag()
    if tag:
        return "windows", f"Windows OCR ({tag})", "", "", tag
    tess_path, tess_langs = _tesseract_probe()
    if tess_path:
        return "tesseract", f"Tesseract ({tess_langs})", tess_path, tess_langs, ""
    return "", "", "", "", ""


def engine_info() -> str:
    """Название доступного OCR-движка или пустая строка, если OCR недоступен."""
    global _engine_checked, _engine_desc, _engine_kind, _tess_path, _tess_langs
    with _engine_lock:
        if not _engine_checked:
            kind, desc, tess_path, tess_langs, _tag = _detect_engine()
            _engine_kind, _engine_desc = kind, desc
            _tess_path, _tess_langs = tess_path, tess_langs
            _engine_checked = True
        return _engine_desc


def available() -> bool:
    return bool(engine_info())


def reset_cache() -> None:
    """Сбрасывает кэш движка (нужно тестам и после смены окружения)."""
    global _engine_checked, _engine_desc, _engine_kind, _tess_path, _tess_langs
    with _engine_lock:
        _engine_checked = False
        _engine_desc = ""
        _engine_kind = ""
        _tess_path = ""
        _tess_langs = ""


# ---------------------------------------------------------------------------
# Распознавание
# ---------------------------------------------------------------------------

@dataclass
class OcrResult:
    text: str = ""
    engine: str = ""
    error: str = ""


def _jpeg_bytes(image, quality: int = 90) -> bytes:
    """Кодирует RGB-изображение Pillow в JPEG-байты."""
    buf = io.BytesIO()
    image.convert("RGB").save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _open_rgb(path: Path, max_side: int) -> "Image.Image":
    """Открывает изображение, учитывая EXIF-поворот, прозрачность и draft."""
    with Image.open(path) as im:
        try:
            im.draft("RGB", (max_side * 2, max_side * 2))
        except Exception:
            pass
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            im = background
        else:
            im = im.convert("RGB")
        im.load()
        return im.copy()


def _prepare_jpeg(path: Path, max_side: int) -> bytes:
    """Открывает изображение, учитывает EXIF-поворот, уменьшает и кодирует в JPEG."""
    im = _open_rgb(path, max_side)
    if docscan.available():
        im = docscan.fit_side(im, max_side)
    else:
        w, h = im.size
        scale = max_side / max(w, h) if max(w, h) else 1.0
        if scale < 1:
            im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    return _jpeg_bytes(im, 90)


def _normalize_ocr_text(text: str) -> str:
    """Убирает лишние пробелы в строках, сохраняя разбиение на строки.

    Разбиение на строки важно для распознавания чеков (магазин в начале чека
    обычно занимает отдельную строку), а для поиска текста пробелы/переводы
    строк взаимозаменяемы.
    """
    lines: list[str] = []
    for line in (text or "").splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


# Частые слова (служебные и типичные для документов/чеков/счётчиков) — помогают
# отличить правильный текст от «перевёрнутого» распознавания (OCR умеет читать
# вверх ногами, выдавая похожий по длине набор букв).
_COMMON_WORDS = {
    # русские служебные и частые
    "и", "в", "во", "не", "что", "он", "на", "я", "с", "со", "как", "а", "то",
    "все", "она", "так", "его", "но", "да", "ты", "к", "у", "же", "вы", "за",
    "бы", "по", "только", "ее", "мне", "было", "вот", "от", "меня", "еще",
    "нет", "о", "из", "ему", "теперь", "когда", "даже", "ну", "вдруг", "ли",
    "если", "уже", "или", "ни", "быть", "был", "него", "до", "вас", "вам",
    "ведь", "там", "потом", "себя", "ничего", "ей", "может", "они", "тут",
    "где", "есть", "надо", "ней", "для", "мы", "тебя", "их", "чем", "была",
    "сам", "чтоб", "без", "будто", "чего", "раз", "тоже", "себе", "под",
    "будет", "тогда", "кто", "этот", "того", "потому", "этого", "какой",
    "совсем", "ним", "здесь", "всего", "можно", "при", "про", "над", "об",
    "также", "который", "которая", "которое", "которые", "которых", "если",
    "чтобы", "это", "эта", "эти", "этом", "этой", "свой", "свои", "свою",
    "ваш", "ваша", "ваши", "наш", "наша", "наши", "их", "ним", "ней", "нее",
    "него", "нему", "ими", "кем", "ком", "чему", "котором", "которой",
    "день", "дня", "год", "года", "году", "лет", "месяц", "месяца", "мая",
    "июня", "июля", "января", "февраля", "марта", "апреля", "августа",
    "сентября", "октября", "ноября", "декабря", "январь", "февраль",
    "март", "апрель", "май", "июнь", "июль", "август", "сентябрь",
    "октябрь", "ноябрь", "декабрь", "россия", "россии", "российской",
    "федерации", "город", "улица", "дом", "квартира", "офис", "телефон",
    # документы, счета, чеки, счётчики
    "договор", "оказания", "услуг", "акт", "счет", "счёт", "квитанция",
    "документ", "заявление", "соглашение", "приложение", "стороны", "сторона",
    "подпись", "подписи", "сторон", "итог", "итого", "сумма", "суммы",
    "оплата", "оплате", "оплаты", "наличные", "безналичные", "карта", "банк",
    "чек", "кассовый", "касса", "кассир", "продавец", "покупатель", "товар",
    "товары", "магазин", "цена", "количество", "ндс", "инн", "кпп", "смена",
    "сдача", "фискальный", "номер", "дата", "время", "адрес", "получатель",
    "плательщик", "банк", "счет", "бик", "назначение", "платеж", "платёж",
    "показания", "показание", "счетчик", "счётчик", "счетчика", "счётчика",
    "электроэнергия", "электроэнергии", "электричество", "вода", "воды",
    "горячая", "холодная", "газ", "газа", "тариф", "день", "ночь", "квт",
    "кВт".lower(), "м3", "м³", "хвс", "гвс", "прибор", "учета", "учёта",
    "управляющая", "компания", "компанией", "собственник", "собственником",
    "помещение", "помещения", "жилое", "жилого", "многоквартирный",
    "многоквартирного", "ресурс", "ресурсов", "поставка", "поставки",
    "энергия", "энергии", "тепловая", "тепловой", "обращение", "гражданин",
    "гражданина", "паспорт", "выдан", "отделом", "управлением", "район",
    "область", "край", "республика", "улица", "проспект", "переулок",
    # английские служебные/типичные
    "the", "and", "for", "with", "from", "this", "that", "are", "was", "were",
    "date", "time", "total", "amount", "price", "receipt", "invoice", "cash",
    "card", "tax", "shop", "store", "market", "address", "phone", "number",
    "item", "items", "qty", "paid", "change", "thank", "you", "welcome",
}


def _word_plausibility(word: str) -> float:
    """Оценка правдоподобности одного слова (без словаря, по структуре)."""
    low = word.lower().replace("ё", "е")
    if low in _COMMON_WORDS:
        return 9.0
    if len(low) <= 2:
        return 0.5 if low.isalpha() else 0.0
    cyr = bool(re.search(r"[а-я]", low))
    lat = bool(re.search(r"[a-z]", low))
    if cyr and lat:
        return -6.0
    vowels = len(re.findall(r"[аеёиоуыэюяaeiouy]", low))
    letters = len(re.findall(r"[а-яёa-z]", low))
    if letters == 0:
        return 0.0
    if low.isdigit():
        return 0.0
    ratio = vowels / letters
    score = 2.0 if len(low) >= 4 else 1.0
    if 0.2 <= ratio <= 0.65:
        score += 2.0
    else:
        score -= 3.0
    # Серии гласных/согласных: в нормальных словах 3+ гласных подряд почти
    # не встречаются, 5+ согласных — редко (иностранные имена — исключение).
    if re.search(r"[аеёиоуыэюяaeiouy]{3,}", low):
        score -= 4.0
    if re.search(r"[^аеёиоуыэюяaeiouy0-9]{5,}", low):
        score -= 2.0
    return score


def _text_quality(text: str) -> float:
    """Оценка «осмысленности» распознанного текста для выбора лучшего варианта."""
    if not text:
        return 0.0
    tokens = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", text)
    score = 0.0
    letters = 0
    for token in tokens:
        if re.fullmatch(r"\d+", token):
            # Длинные числа — признак показаний/сумм/дат; короткие не мешают.
            score += 0.4 if len(token) >= 3 else 0.0
            continue
        score += _word_plausibility(token)
        letters += len(token)
    score += min(letters, 400) * 0.02
    return score


_GOOD_ENOUGH_SCORE = 66.0  # если вариант дал явно осмысленный текст, дальше не проверяем


def _candidate_images(img, max_side: int, enhance: bool = True):
    """Готовит варианты кадра для OCR: [(метка, изображение), ...].

    Для документов/чеков (светлый лист на фоне) — выравнивание перспективы,
    улучшение контраста и поворот по ориентации строк, затем поворот на 180°
    и исходный кадр как запасной вариант. Для остальных снимков — один
    исходный кадр (уменьшенный до max_side).
    """
    fit = docscan.fit_side if docscan.available() else None
    if fit is not None:
        original = fit(img, max_side)
    else:
        w, h = img.size
        scale = max_side / max(w, h) if max(w, h) else 1.0
        original = (img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
                    if scale < 1 else img)
    if enhance and docscan.available():
        try:
            if docscan.looks_like_document(img):
                variants = docscan.ocr_variants(img, max_side)
                if variants:
                    return variants
        except Exception:
            pass
    return [("оригинал", original)]


async def _winrt_recognize(engine, data: bytes) -> str:
    stream = _WinStream()
    writer = _WinDataWriter(stream.get_output_stream_at(0))
    writer.write_bytes(data)
    await writer.store_async()
    stream.seek(0)
    decoder = await _WinBitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()
    result = await engine.recognize_async(bitmap)
    return result.text or ""


def _tesseract_recognize(data: bytes) -> str:
    if not _tess_path:
        raise RuntimeError("Tesseract не найден")
    with tempfile.TemporaryDirectory(prefix="photosort_ocr_") as tmp:
        img_path = Path(tmp) / "input.jpg"
        img_path.write_bytes(data)
        args = [_tess_path, str(img_path), "stdout", "-l", _tess_langs or "eng", "--psm", "3"]
        flags = 0x08000000 if os.name == "nt" else 0
        proc = subprocess.run(args, capture_output=True, timeout=90, creationflags=flags)
        text = (proc.stdout or b"").decode("utf-8", "ignore")
        if proc.returncode != 0 and not text.strip():
            err = (proc.stderr or b"").decode("utf-8", "ignore").strip()
            raise RuntimeError(err[:200] or f"tesseract завершился с кодом {proc.returncode}")
        return text


def _run_engine(data: bytes, desc: str) -> tuple[str, str]:
    """Распознаёт JPEG-байты выбранным движком. Возвращает (текст, движок)."""
    global _tess_path, _tess_langs, _engine_kind, _engine_desc
    if _engine_kind == "windows":
        engine = _get_winrt_engine()
        if engine is not None:
            text = asyncio.run(_winrt_recognize(engine, data))
            return text, desc
        # Windows OCR неожиданно не создался — пробуем Tesseract.
        tess_path, tess_langs = _tesseract_probe()
        if tess_path:
            with _engine_lock:
                _tess_path, _tess_langs = tess_path, tess_langs
                _engine_kind = "tesseract"
                _engine_desc = f"Tesseract ({tess_langs})"
            return _tesseract_recognize(data), _engine_desc
        raise RuntimeError("Windows OCR не смог создать движок")
    return _tesseract_recognize(data), desc


def recognize(path, max_side: int = OCR_MAX_SIDE, enhance: bool = True) -> OcrResult:
    """Распознаёт текст на изображении. Никогда не бросает исключений.

    Для документов и чеков (светлый лист) перед распознаванием автоматически
    выравнивается перспектива, повышается контраст и подбирается поворот
    (0/90/180/270°): сначала основной вариант, при слабом результате —
    поворот на 180°, затем исходный кадр. Выбирается вариант с лучшим текстом.
    """
    desc = engine_info()
    if not desc:
        return OcrResult(error="OCR-движок недоступен")
    if not PIL_OK:
        return OcrResult(error="Pillow не установлен")
    try:
        img = _open_rgb(Path(path), max_side)
    except Exception as exc:
        return OcrResult(error=f"не удалось подготовить изображение: {type(exc).__name__}: {exc}")

    candidates = _candidate_images(img, max_side, enhance=enhance)
    best_text = ""
    best_score = -1.0
    best_engine = desc
    errors: list[str] = []
    for _label, candidate in candidates:
        try:
            data = _jpeg_bytes(candidate, 90)
            text, engine = _run_engine(data, desc)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        normalized = _normalize_ocr_text(text)
        score = _text_quality(normalized)
        if score > best_score:
            best_score = score
            best_text = normalized
            best_engine = engine
        if best_score >= _GOOD_ENOUGH_SCORE:
            break
    if best_score < 0 and errors:
        return OcrResult(error="ошибка OCR: " + errors[-1])
    return OcrResult(text=best_text, engine=best_engine)
