"""Визуальный анализ фотографий: качество, документы, счётчики.

Модуль работает на Pillow + numpy (без OpenCV). Если установлен OCR-движок
(см. :mod:`photosort.ocr`), дополнительно распознаётся текст: по нему отличаются
фотографии показаний счётчиков (электро-, водо-, газовых) и документов.

Все функции безопасны: при любой ошибке возвращается пустой результат, а не
исключение. Основная точка входа — :func:`analyze_photo`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import ocr as ocr_mod

try:
    import numpy as np

    NP_OK = True
except Exception:  # pragma: no cover - зависит от окружения
    np = None  # type: ignore[assignment]
    NP_OK = False

try:
    from PIL import Image, ImageOps

    PIL_OK = True
except Exception:  # pragma: no cover - зависит от окружения
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    PIL_OK = False

# ---------------------------------------------------------------------------
# Пороговые значения (подобраны на реальных фотографиях; при желании меняются)
# ---------------------------------------------------------------------------

ANALYZE_SIDE = 512            # до какого размера уменьшается кадр для расчёта признаков

# Качество снимка («Неважное»)
DARK_MEAN = 28.0              # средняя яркость (0..255)
DARK_RATIO = 0.50             # доля очень тёмных пикселей
BRIGHT_MEAN = 225.0           # средняя яркость для засветки
WHITE_RATIO = 0.55            # доля почти белых пикселей
BLANK_CONTRAST = 8.0          # контраст (СКО яркости) однотонного кадра
BLUR_THRESHOLD = 35.0         # дисперсия лапласиана; меньше — размытое фото

# Документ с OCR: сколько слов/букв должно распознаться и сколько среди них
# различных «нормальных» слов (длина от 4 букв, только буквы, есть гласная).
# Порог отсекает приборные панели и этикетки, где OCR выдаёт набор обрывков.
DOC_MIN_WORDS = 7
DOC_MIN_LETTERS = 35
DOC_MIN_GOOD_WORDS = 6

# Счётчики
METER_MIN_SCORE = 5.0
METER_MIN_MARGIN = 2.0
METER_STRONG_SCORE = 9.0      # при большом счёте допускается меньший отрыв от второго места
METER_NAME_HINT_SCORE = 5.0   # подсказка в имени файла (работает и без OCR)

METER_KINDS = ("electricity", "water", "gas", "other")


# ---------------------------------------------------------------------------
# Результат визуального анализа
# ---------------------------------------------------------------------------

@dataclass
class VisualInfo:
    analyzed: bool = False
    # признаки изображения
    sharpness: float = 0.0
    brightness: float = 0.0
    contrast: float = 0.0
    colorfulness: float = 0.0
    white_ratio: float = 0.0
    dark_ratio: float = 0.0
    edge_density: float = 0.0
    # неважное (низкое качество)
    low_kind: str = ""            # "blurry" | "dark" | "overexposed" | "blank"
    low_reason: str = ""
    # документ
    is_document: bool = False
    doc_reason: str = ""
    # OCR
    ocr_engine: str = ""
    ocr_text: str = ""
    # перцептивный хеш (16 hex-цифр, 64 бита) для поиска похожих фото
    phash: str = ""
    # счётчик
    meter_kind: str = ""          # "electricity" | "water" | "gas" | "other"
    meter_score: float = 0.0
    meter_labels: list[str] = field(default_factory=list)
    readings: list[str] = field(default_factory=list)
    # чек
    is_receipt: bool = False
    receipt_total: str = ""       # сумма, например "1234.56" (пусто — не найдена)
    receipt_date: str = ""        # дата чека "ДД.ММ.ГГГГ"
    receipt_shop: str = ""        # название магазина / продавца
    receipt_reason: str = ""

    @property
    def is_meter(self) -> bool:
        return bool(self.meter_kind)

    @property
    def has_text(self) -> bool:
        """Есть ли в распознанном тексте хоть один буквенно-цифровой знак."""
        return bool(re.search(r"[A-Za-zА-Яа-яЁё0-9]", self.ocr_text or ""))

    @property
    def text_words(self) -> int:
        """Количество слов (длиной от 2 знаков) в распознанном тексте."""
        return text_word_count(self.ocr_text)


# ---------------------------------------------------------------------------
# Признаки изображения
# ---------------------------------------------------------------------------

def _load_rgb(path: Path, max_side: int = ANALYZE_SIDE):
    """Открывает изображение, учитывая EXIF-поворот и прозрачность."""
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
        w, h = im.size
        scale = max_side / max(w, h) if max(w, h) else 1.0
        if scale < 1:
            im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.BILINEAR)
        return im


_DCT_SIZE = 32
_DCT_LOW = 8
_DCT_MATRIX = None


def _dct_matrix():
    global _DCT_MATRIX
    if _DCT_MATRIX is None and NP_OK:
        n = _DCT_SIZE
        idx = np.arange(n, dtype=np.float64)
        # DCT-II: строка k — коэффициент частоты k, столбец n — отсчёт сигнала.
        mat = np.cos(np.pi * (2 * idx[None, :] + 1) * idx[:, None] / (2.0 * n))
        scale = np.full(n, np.sqrt(2.0 / n), dtype=np.float64)
        scale[0] = np.sqrt(1.0 / n)
        mat = mat * scale[:, None]
        _DCT_MATRIX = mat
    return _DCT_MATRIX


def perceptual_hash(im) -> str:
    """Перцептивный хеш изображения (pHash, 64 бита) в виде 16 hex-цифр.

    Кадр уменьшается до 32×32 в оттенках серого, считается DCT, берутся
    8×8 низкочастотных коэффициентов и сравниваются с медианой. Устойчив к
    изменению размера, пережатию JPEG и небольшой смене яркости. При ошибке
    возвращается пустая строка.
    """
    if not (PIL_OK and NP_OK) or im is None:
        return ""
    try:
        gray = im.convert("L").resize((_DCT_SIZE, _DCT_SIZE), Image.LANCZOS)
        arr = np.asarray(gray, dtype=np.float64)
        mat = _dct_matrix()
        dct = mat @ arr @ mat.T
        low = dct[:_DCT_LOW, :_DCT_LOW].ravel()
        med = float(np.median(low[1:]))
        bits = 0
        for i, value in enumerate(low):
            if float(value) > med:
                bits |= 1 << i
        return f"{bits:016x}"
    except Exception:
        return ""


def phash_distance(first: str, second: str) -> int:
    """Расстояние Хэмминга между двумя hex-хешами (0..64; 64 — нет данных)."""
    if not first or not second:
        return 64
    try:
        a = int(str(first), 16)
        b = int(str(second), 16)
    except (TypeError, ValueError):
        return 64
    return int((a ^ b).bit_count())


def features_from_image(im) -> dict:
    """Считает признаки по уже открытому RGB-изображению (уменьшает до ANALYZE_SIDE)."""
    w, h = im.size
    scale = ANALYZE_SIDE / max(w, h) if max(w, h) else 1.0
    if scale < 1:
        im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.BILINEAR)
    phash = perceptual_hash(im)
    arr = np.asarray(im.convert("RGB"), dtype=np.float32)
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    mean = float(luma.mean())
    std = float(luma.std())
    white_ratio = float((luma > 230).mean())
    dark_ratio = float((luma < 40).mean())
    # «Красочность» (Hasler–Süsstrunk): у документов и бумаг низкая
    rg = r - g
    yb = 0.5 * (r + g) - b
    colorfulness = float(
        np.sqrt(rg.std() ** 2 + yb.std() ** 2)
        + 0.3 * np.sqrt(rg.mean() ** 2 + yb.mean() ** 2)
    )
    if luma.shape[0] >= 3 and luma.shape[1] >= 3:
        lap = (
            4.0 * luma[1:-1, 1:-1]
            - luma[:-2, 1:-1] - luma[2:, 1:-1]
            - luma[1:-1, :-2] - luma[1:-1, 2:]
        )
        sharpness = float(lap.var())
        gx = np.abs(np.diff(luma, axis=1))
        gy = np.abs(np.diff(luma, axis=0))
        edge_density = float(((gx[:-1, :] > 18) | (gy[:, :-1] > 18)).mean())
    else:
        sharpness = 0.0
        edge_density = 0.0
    return {
        "sharpness": sharpness,
        "brightness": mean,
        "contrast": std,
        "colorfulness": colorfulness,
        "white_ratio": white_ratio,
        "dark_ratio": dark_ratio,
        "edge_density": edge_density,
        "phash": phash,
    }


def extract_features(path) -> Optional[dict]:
    """Признаки изображения по файлу или None, если файл не читается."""
    if not (PIL_OK and NP_OK):
        return None
    try:
        return features_from_image(_load_rgb(Path(path)))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Качество снимка → «Неважное»
# ---------------------------------------------------------------------------

def quality_issue(feat: dict) -> tuple[str, str]:
    """Возвращает (код, описание) для неважного снимка или ("", "")."""
    mean = feat.get("brightness", 128.0)
    std = feat.get("contrast", 50.0)
    dark_ratio = feat.get("dark_ratio", 0.0)
    white_ratio = feat.get("white_ratio", 0.0)
    sharp = feat.get("sharpness", 1000.0)
    if mean < DARK_MEAN and (dark_ratio >= DARK_RATIO or mean < 12.0):
        return "dark", f"слишком тёмное фото (яркость {mean:.0f})"
    # Засветка — почти белый кадр без деталей. Светлая страница с текстом
    # (высокая плотность краёв) засветкой не считается.
    if (mean > BRIGHT_MEAN and white_ratio >= WHITE_RATIO
            and feat.get("edge_density", 1.0) <= 0.02):
        return "overexposed", f"засвеченное фото (яркость {mean:.0f})"
    if std < BLANK_CONTRAST:
        return "blank", "однотонный кадр без деталей"
    if sharp < BLUR_THRESHOLD:
        return "blurry", f"размытое фото (резкость {sharp:.0f})"
    return "", ""


# ---------------------------------------------------------------------------
# Нормализация текста и классификация счётчиков
# ---------------------------------------------------------------------------

def normalize_text(text: str) -> str:
    """Приводит распознанный текст к виду, удобному для поиска ключевых слов."""
    t = (text or "").lower().replace("ё", "е")
    for src, dst in (
        ("•", "."), ("·", "."), ("×", "x"), ("–", "-"), ("—", "-"),
        ("²", "2"), ("³", "3"), ("\u00a0", " "), ("\u2009", " "), ("\u202f", " "),
    ):
        t = t.replace(src, dst)
    return re.sub(r"\s+", " ", t).strip()


# (регулярное выражение, вес, пояснение).
# Веса подобраны так, чтобы обычные документы и объявления с упоминанием
# «электроэнергии», «горячей воды» или «тарифа» не попадали в счётчики:
# сильные признаки (единицы измерения, ХВС/ГВС, «счётчик воды») дают 5–6 баллов,
# а слабые слова — по 1 баллу и требуют подтверждения числом.
_METER_PATTERNS: dict[str, list[tuple[str, float, str]]] = {
    "electricity": [
        (r"к\s*в\s*т", 6.0, "кВт"),
        (r"\bkw(?:h)?\b|\bkwh\b", 6.0, "kW"),
        (r"\bkbt", 6.0, "кВт"),
        (r"электросчет|электросчетчик", 5.0, "электросчётчик"),
        (r"счетчик\w*\s+электр|электр\w*\s+счетчик", 5.0, "электросчётчик"),
        (r"электроэнерг|электричеств|энергосбыт|энергокомпан|энергосет|энергосистем", 2.0, "электроэнергия"),
        (r"тариф", 1.0, "тариф"),
        (r"меркурий|энергомера|милур|топаз|пульсар|каскад|гран[- ]?ит|\bнева\b|\bсэу\b|\bсо-?эу\b",
         2.0, "марка электросчётчика"),
        (r"\b[тt]1\b", 1.0, "Т1"),
        (r"\b[тt]2\b", 1.0, "Т2"),
        (r"\b[тt]3\b", 1.0, "Т3"),
        (r"\bдень\b", 1.0, "день"),
        (r"\bночь\b", 1.0, "ночь"),
        (r"полупик", 1.0, "полупик"),
        (r"показ", 1.0, "показания"),
        (r"счетчик", 1.0, "счётчик"),
    ],
    "water": [
        (r"\bхвс\b|\bxbc\b", 5.0, "ХВС"),
        (r"\bгвс\b|\brbc\b", 5.0, "ГВС"),
        (r"водомер", 5.0, "водомер"),
        (r"счетчик\w*\s+(?:холодн|горяч|вод)|(?:холодн|горяч)\w*\s+вод\w*\s+счетчик",
         5.0, "счётчик воды"),
        (r"водоснабж|водоотвед|водоканал", 1.0, "водоснабжение"),
        (r"холодн\w*\s+вод", 1.0, "холодная вода"),
        (r"горяч\w*\s+вод", 1.0, "горячая вода"),
        (r"бетар|\bвсх\b|\bсгв\b", 2.0, "марка водосчётчика"),
        (r"\bм[з3]\b|куб\.?\s*м", 1.0, "м³"),
        (r"показ", 1.0, "показания"),
        (r"счетчик", 1.0, "счётчик"),
    ],
    "gas": [
        (r"счетчик\w*\s+газ|газ\w*\s+счетчик", 5.0, "счётчик газа"),
        (r"газоснабж|горгаз|газпром|межрегионгаз", 3.0, "газоснабжение"),
        (r"\bгаз\b|\bгаза\b|\bгазу\b|\bгазом\b", 1.0, "газ"),
        (r"\bм[з3]\b|куб\.?\s*м", 1.0, "м³"),
        (r"показ", 1.0, "показания"),
        (r"счетчик", 1.0, "счётчик"),
    ],
    "other": [
        (r"прибор\w*\s+учет", 2.0, "прибор учёта"),
        (r"показани\w*\s+счетчик|счетчик\w*\s+показ", 3.0, "показания счётчика"),
        (r"\bм[з3]\b|куб\.?\s*м", 1.0, "м³"),
        (r"показ", 1.0, "показания"),
        (r"счетчик", 1.0, "счётчик"),
    ],
}

# Подсказки в имени файла (например, «счетчик_воды_2024.jpg»)
_NAME_HINTS: dict[str, re.Pattern] = {
    "electricity": re.compile(
        r"(?:счетчик|показ|электросчетчик)\w*.*(?:электр|квт|энерг)|"
        r"(?:электр|квт|энерг)\w*.*(?:счетчик|показ)|"
        r"электросчетчик|электроэнерг|\bквт\b|\bkw\b"
    ),
    "water": re.compile(
        r"(?:счетчик|показ|водомер)\w*.*(?:вод|хвс|гвс)|"
        r"(?:вод|хвс|гвс)\w*.*(?:счетчик|показ|водомер)|"
        r"водомер|\bхвс\b|\bгвс\b"
    ),
    "gas": re.compile(
        r"(?:счетчик|показ)\w*.*газ|газ\w*.*(?:счетчик|показ|учет)|газомер|\bгаз\b"
    ),
}

_METER_RES: dict[str, list[tuple[re.Pattern, float, str]]] = {
    kind: [(re.compile(rx), weight, label) for rx, weight, label in patterns]
    for kind, patterns in _METER_PATTERNS.items()
}

# Даты и время вырезаются из текста перед поиском показаний, чтобы 17.05.2024
# и 8:00 не принимались за показания.
_DATE_RE = re.compile(r"\b\d{1,2}\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{2,4}\b")
_TIME_RE = re.compile(r"\b\d{1,2}\s*[:.]\s*\d{2}(?:\s*[:.]\s*\d{2})?\b")
_NUM_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[ \u00a0]\d{3})+|\d{4,9})(?:[.,]\d{1,3})?(?!\d)")
_CONTEXT_RE = re.compile(
    r"показ|тариф|день|ночь|хвс|гвс|квт|kw|м[з3]|счетчик|вод|газ|т[123]|итого"
)


def _score_kind(norm: str, patterns: list[tuple[re.Pattern, float, str]]) -> tuple[float, list[str]]:
    score = 0.0
    labels: list[str] = []
    for rx, weight, label in patterns:
        if rx.search(norm):
            score += weight
            labels.append(label)
    return score, labels


def extract_readings(norm: str, limit: int = 10) -> list[str]:
    """Ищет в нормализованном тексте числа, похожие на показания счётчика.

    Даты и время исключаются, годы (1990–2035) и длинные номера (10+ цифр) —
    тоже. Числа упорядочиваются по близости к ключевым словам (показания, тариф,
    ХВС, м3 и т. п.), ведущие нули сохраняются.
    """
    cleaned = _DATE_RE.sub(" ", norm)
    cleaned = _TIME_RE.sub(" ", cleaned)
    keyword_positions = [m.start() for m in _CONTEXT_RE.finditer(cleaned)]
    found: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for m in _NUM_RE.finditer(cleaned):
        token = m.group(0).replace(" ", "").replace("\u00a0", "")
        digits = re.sub(r"\D", "", token)
        if len(digits) == 4 and not token.startswith("0") and 1990 <= int(digits) <= 2035:
            continue  # похоже на год
        if token in seen:
            continue
        seen.add(token)
        if keyword_positions:
            distance = min(abs(m.start() - pos) for pos in keyword_positions)
        else:
            distance = 10_000 + m.start()
        found.append((distance, m.start(), token))
    found.sort(key=lambda item: (item[0], item[1]))
    return [token for _dist, _pos, token in found[:limit]]


def classify_meter(text: str, name_text: str = "") -> tuple[str, float, list[str], list[str]]:
    """Определяет, является ли текст показаниями счётчика.

    Возвращает (вид, уверенность, показания-кандидаты, ключевые признаки).
    Вид: "electricity" | "water" | "gas" | "other" или "" (не счётчик).
    ``name_text`` — имя файла без расширения: слова вроде «счетчик_воды» помогают
    классификации, если OCR не сработал.
    """
    norm = normalize_text(text)
    name = normalize_text(name_text)
    readings = extract_readings(norm)

    scores: dict[str, float] = {}
    labels: dict[str, list[str]] = {}
    for kind in METER_KINDS:
        text_score, labs = _score_kind(norm, _METER_RES[kind])
        score = text_score
        if text_score > 0 and readings:
            score += 2.0  # подтверждение числом (только вместе с текстом)
        if name and kind in _NAME_HINTS and _NAME_HINTS[kind].search(name):
            score += METER_NAME_HINT_SCORE
            labs.append("имя файла")
        scores[kind] = score
        labels[kind] = labs

    # Если в тексте нет вообще ничего, кроме найденных чисел, но есть «м3» —
    # это может быть плохо распознанный счётчик: сработает вид «other».
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    kind, best = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0.0
    if best < METER_MIN_SCORE:
        return "", 0.0, [], []
    if second > 0 and best - second < METER_MIN_MARGIN:
        # При явно сильном счёте допускаем небольшой отрыв, но не «ничью».
        if best < METER_STRONG_SCORE or best < second * 1.15:
            return "", 0.0, [], []
    return kind, best, readings, labels[kind]


# ---------------------------------------------------------------------------
# Документы
# ---------------------------------------------------------------------------

_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё]{3,}")
_GOOD_WORD_RE = re.compile(r"^(?:[а-яё]{4,}|[a-z]{4,})$")
_VOWEL_RE = re.compile(r"[аеёиоуыэюяaeiouy]")


def _good_words(text: str) -> set[str]:
    """Различные «нормальные» слова: только буквы, длина от 4, есть гласная.

    Отсекает мусор OCR вроде «мпа», «TlSA», «ПРиМЗ» и т. п., который часто
    распознаётся на приборных панелях, вывесках и этикетках.
    """
    result: set[str] = set()
    for token in _WORD_RE.findall((text or "").lower().replace("ё", "е")):
        if _GOOD_WORD_RE.match(token) and _VOWEL_RE.search(token):
            result.add(token)
    return result


def classify_document(text: str, feat: Optional[dict] = None) -> tuple[bool, str]:
    """Является ли снимок документом.

    Решение принимается только по распознанному тексту: на реальных фотографиях
    «бумажность» по пикселям ненадёжна (снег, белый стол, светлый фон легко
    путаются с документом). Без OCR документы не определяются.
    """
    words = _WORD_RE.findall(text or "")
    letters = sum(len(w) for w in words)
    good = _good_words(text or "")
    if (len(words) >= DOC_MIN_WORDS and letters >= DOC_MIN_LETTERS
            and len(good) >= DOC_MIN_GOOD_WORDS):
        return True, f"распознан текст: {len(words)} слов"
    return False, ""


def text_word_count(text: str) -> int:
    """Число слов (длиной от 2 букв/цифр) в тексте — для сводок и поиска."""
    return len(re.findall(r"[A-Za-zА-Яа-яЁё0-9]{2,}", text or ""))


# ---------------------------------------------------------------------------
# Чеки: сумма, дата, магазин
# ---------------------------------------------------------------------------

_RECEIPT_AMOUNT = (
    r"(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d{2})?|\d+(?:[.,]\d{1,2})?)"
)
_RECEIPT_PRIMARY_RE = re.compile(
    r"(?:итого|итог|к\s+оплате|сумма\s+к\s+оплате|всего\s+к\s+оплате)"
    r"[^\d\n]{0,25}\n?\s*(" + _RECEIPT_AMOUNT + r")(?!\s*%)",
    re.IGNORECASE,
)
_RECEIPT_SECONDARY_RE = re.compile(
    r"(?:сумма|всего|оплата|наличн\w*|безналичн\w*|получено|внесено)"
    r"[^\d\n]{0,18}\n?\s*(" + _RECEIPT_AMOUNT + r")(?!\s*%)",
    re.IGNORECASE,
)
_RECEIPT_EQ_RE = re.compile(r"=\s*(" + _RECEIPT_AMOUNT + r")(?!\s*%)")

_RECEIPT_KEYWORD_RES = [
    (re.compile(r"кассов\w*\s+чек"), 4.0),
    (re.compile(r"товарн\w*\s+чек"), 3.0),
    (re.compile(r"\bчек\b"), 2.0),
    (re.compile(r"фискальн"), 3.0),
    (re.compile(r"\bитого?\b"), 2.0),
    (re.compile(r"к\s+оплате"), 2.0),
    (re.compile(r"\bсдач[аи]\b"), 2.0),
    (re.compile(r"кассир"), 2.0),
    (re.compile(r"\bсмена\b"), 1.0),
    (re.compile(r"наличн|безналичн|банковск\w*\s+карт"), 1.0),
    (re.compile(r"\bндс\b"), 1.0),
    (re.compile(r"спасибо\s+за\s+покупк|добро\s+пожаловать"), 1.0),
    (re.compile(r"\bпродавец\b|\bпокупатель\b"), 1.0),
]
_RECEIPT_TOKEN_RE = re.compile(r"\b(?:фн|фд|фп|инн|сно|ккт)\b")

# «Сильные» признаки именно кассового/товарного чека: по ним документ
# (договор, акт, заявление) чеком не считается, даже если в нём есть «итого»,
# «кассир» или «НДС».
_RECEIPT_DOC_STRONG_RE = re.compile(
    r"кассов\w*\s+чек|товарн\w*\s+чек|фискальн|\b(?:фн|фд|фп|сно|ккт)\b"
)
# Признаки документа, а не чека: при них без сильного признака чека — отказ.
_RECEIPT_DOC_WORDS_RE = re.compile(
    r"договор|соглашени|контракт|акт\s+(?:выполн|при[её]мк|сдачи)|"
    r"заявлени|доверенност|\bустав\b|свидетельств|протокол|"
    r"решение\b|исков|претензи|служебн\w*\s+записк|приказ\b|распоряжени"
)
# Независимые «опоры» чека (без кассового/товарного чека и фискальных кодов):
# нужны минимум две, иначе договор с «итого к оплате» и «кассиром» пройдёт.
_RECEIPT_ANCHOR_CASH_RE = re.compile(
    r"\bсдач[аи]\b|наличн|безналичн|получено|внесено|банковск\w*\s+карт|"
    r"оплата\s+карт|\bсмена\b"
)
_RECEIPT_ANCHOR_OTHER_RE = re.compile(
    r"\bчек\b|кассир|спасибо\s+за\s+покупк|добро\s+пожаловать|"
    r"\bпродавец\b|\bпокупатель\b"
)

_RECEIPT_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{2,4})(?!\d)"
)

_SHOP_BOILERPLATE_RE = re.compile(
    r"кассов\w*\s+чек|чек\s*№|\bчек\b|итог|итого|к\s+оплате|сумма|"
    r"сдач|наличн|безналичн|кассир|\bфн\b|\bфд\b|\bфп\b|\bинн\b|"
    r"\bсно\b|\bккт\b|смена|ндс|спасибо|добро\s+пожаловать|"
    r"\bтел\b|телефон|адрес|сайт|www\.|https?://|@",
    re.IGNORECASE,
)
_SHOP_WORDS_RE = re.compile(
    r"магазин|маркет|супермаркет|гипермаркет|аптек|кафе|ресторан|\bбар\b|"
    r"салон|\bазс\b|заправк|лукойл|газпромнефт|роснефт|татнефт|"
    r"пятероч|магнит|дикси|перекрест|лента\b|ашан|\bметро\b|сбермаркет|"
    r"озон|wildberries|вайлдберриз|почта|\bбанк\b|\bмтс\b|билайн|"
    r"мегафон|теле2|сток|центр|сервис|авто|\bтсж\b|управляющ|"
    r"кофейн|пекарн|столов|\bcafe\b|market|shop|store"
)
_SHOP_LEGAL_RE = re.compile(
    r"\b(?:ООО|АО|ПАО|ЗАО|ОАО|ИП|НКО)\b", re.IGNORECASE
)
_SHOP_SINGLE_RE = re.compile(
    r"(?:ООО|АО|ПАО|ЗАО|ОАО|ИП|НКО)\s*[«\"'\u201c\u201e]?\s*"
    r"[A-Za-zА-Яа-яЁё0-9][\w\-]*(?:\s+[«\"'\u201c\u201e]?[A-Za-zА-Яа-яЁё0-9][\w\-]*){0,3}",
    re.IGNORECASE,
)
# «Магазин "Пятёрочка"», «Аптека ...», «Кафе ...» в одной строке OCR.
_SHOP_NAMED_RE = re.compile(
    r"(?:магазин|маркет|супермаркет|гипермаркет|аптек\w*|кафе|ресторан|"
    r"салон|парикмахерск\w*|автосервис|автомойк\w*)\s*[«\"'\u201c\u201e]?\s*"
    r"[A-Za-zА-Яа-яЁё0-9][\w\-]*(?:\s+[A-Za-zА-Яа-яЁё0-9][\w\-]*){0,3}"
    r"\s*[»\"'\u201c\u201d\u201e]?",
    re.IGNORECASE,
)
_SHOP_CUT_RE = re.compile(
    r"\s+(?:кассов\w*|чек\b|итог\w*|инн\b|фн\b|фд\b|фп\b|сно\b|ккт\b|"
    r"адрес|тел\b|телефон|сумма\b|кассир\b|дата\b|смена\b)",
    re.IGNORECASE,
)


def _parse_receipt_amount(token: str) -> Optional[float]:
    text = re.sub(r"[\s\u00a0\u202f]", "", token or "")
    text = text.replace(",", ".")
    try:
        value = float(text.rstrip("."))
    except ValueError:
        return None
    if not (0 < value < 1_000_000_000):
        return None
    return value


def _find_receipt_total(low: str) -> str:
    """Ищет сумму чека: сначала «итог/к оплате», затем «сумма/наличные»."""
    for pattern in (_RECEIPT_PRIMARY_RE, _RECEIPT_SECONDARY_RE):
        found = ""
        for match in pattern.finditer(low):
            value = _parse_receipt_amount(match.group(1))
            if value is not None:
                found = f"{value:.2f}"
        if found:
            return found
    # Строка вида «= 1234.56» — характерна для итога на чеках.
    found = ""
    for match in _RECEIPT_EQ_RE.finditer(low):
        value = _parse_receipt_amount(match.group(1))
        if value is not None:
            found = f"{value:.2f}"
    return found


def _find_receipt_date(raw: str, low: str) -> str:
    candidates: list[tuple[int, int, str]] = []
    now_year = datetime.now().year
    for match in _RECEIPT_DATE_RE.finditer(raw):
        day, month, year_text = match.groups()
        year = int(year_text)
        if len(year_text) == 2:
            year += 2000
        if not (2000 <= year <= now_year + 1):
            continue
        try:
            dt = datetime(year, int(month), int(day))
        except ValueError:
            continue
        window = low[max(0, match.start() - 35):match.end() + 15]
        priority = 0 if re.search(r"дата|чек|продаж|оплат|смена", window) else 1
        candidates.append((priority, match.start(), dt.strftime("%d.%m.%Y")))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def _clean_shop(text: str) -> str:
    # Кавычки из OCR бывают разными и «рваными» — убираем их для единообразия.
    cleaned = (text or "")
    for ch in "«»\"'“”„‟":
        cleaned = cleaned.replace(ch, " ")
    cleaned = " ".join(cleaned.split())
    cleaned = cleaned.strip(" ,;:-—=")
    if len(cleaned) > 80:
        cleaned = cleaned[:79].rstrip() + "…"
    return cleaned


def _find_receipt_shop(raw: str) -> str:
    lines = [" ".join(line.split()) for line in raw.splitlines() if line.strip()]
    if len(lines) <= 1:
        single = " ".join(raw.split())
        for regex in (_SHOP_NAMED_RE, _SHOP_SINGLE_RE):
            match = regex.search(single)
            if not match:
                continue
            text = match.group(0)
            cut = _SHOP_CUT_RE.search(text)
            if cut:
                text = text[:cut.start()]
            cleaned = _clean_shop(text)
            if cleaned:
                return cleaned
        return ""
    candidates: list[tuple[float, int, str]] = []
    for i, line in enumerate(lines[:10]):
        text = line
        if (i + 1 < len(lines)
                and re.fullmatch(r"(?:ООО|АО|ПАО|ЗАО|ОАО|ИП|НКО)\s*[«\"']?",
                                 line, re.IGNORECASE)):
            text = line + " " + lines[i + 1]
        low = text.lower().replace("ё", "е")
        if _SHOP_BOILERPLATE_RE.search(low):
            continue
        if len(re.findall(r"[A-Za-zА-Яа-яЁё]", text)) < 3:
            continue
        score = 0.0
        if _SHOP_LEGAL_RE.search(text):
            score += 4.0
        if _SHOP_WORDS_RE.search(low):
            score += 3.0
        if re.search(r"[«»\"]", text):
            score += 1.0
        words = re.findall(r"[A-Za-zА-Яа-яЁё]{2,}", text)
        score += min(len(words), 4)
        score -= i * 0.2
        candidates.append((score, -i, _clean_shop(text)))
    if not candidates:
        return ""
    candidates.sort(reverse=True)
    return candidates[0][2]


def classify_receipt(text: str) -> tuple[bool, str, str, str, str]:
    """Определяет кассовый чек и извлекает (признак, сумма, дата, магазин, пояснение).

    Сумма — строка с двумя знаками после точки («1234.56») или пустая строка.
    Дата — «ДД.ММ.ГГГГ» или пустая строка. Магазин — первая подходящая строка
    в начале текста (юрлицо/название) или пустая строка. Обычный документ с
    «ИТОГО» и «ИНН» чеком не считается: нужен набор кассовых признаков.
    """
    raw = text or ""
    low = raw.lower().replace("ё", "е").replace("\u00a0", " ")
    if not low.strip():
        return False, "", "", "", ""
    score = 0.0
    for rx, weight in _RECEIPT_KEYWORD_RES:
        if rx.search(low):
            score += weight
    tokens = set(_RECEIPT_TOKEN_RE.findall(low))
    score += 1.0 * len(tokens)
    total = _find_receipt_total(low)
    if total:
        score += 1.5
    # Договор/акт/заявление с «итого», «кассиром» и «ИНН» — не чек, если нет
    # явного признака кассового/товарного чека или фискальных кодов.
    strong = bool(_RECEIPT_DOC_STRONG_RE.search(low))
    if _RECEIPT_DOC_WORDS_RE.search(low) and not strong:
        return False, "", "", "", ""
    if strong:
        is_receipt = bool(total) or score >= 10.0
    else:
        # Без явного чека/фискальных кодов нужны сумма и минимум две
        # независимые опоры (чек/кассир/сдача/наличные/смена/продавец…).
        anchors = 0
        if _RECEIPT_ANCHOR_CASH_RE.search(low):
            anchors += 1
        if _RECEIPT_ANCHOR_OTHER_RE.search(low):
            anchors += 1
        is_receipt = bool(total) and score >= 7.0 and anchors >= 2
    if not is_receipt:
        return False, "", "", "", ""
    receipt_date = _find_receipt_date(raw, low)
    shop = _find_receipt_shop(raw)
    reason = (
        f"чек: сумма {total or '—'}, магазин {shop or '—'}, "
        f"дата {receipt_date or '—'}"
    )
    return True, total, receipt_date, shop, reason


# ---------------------------------------------------------------------------
# Основная точка входа
# ---------------------------------------------------------------------------

def analyze_photo(
    path,
    use_ocr: bool = True,
    run_ocr: bool = True,
    is_screenshot: bool = False,
) -> VisualInfo:
    """Полный визуальный анализ одного изображения.

    use_ocr — разрешён ли OCR (настройка пользователя);
    run_ocr — вызывать ли OCR для этого файла;
    is_screenshot — кадр является скриншотом: качество («Неважное») для него
    не оценивается (тёмная тема и однотонные окна — норма), но OCR, хеш и
    распознавание чеков/документов выполняются.
    """
    info = VisualInfo()
    if not (PIL_OK and NP_OK):
        return info
    path = Path(path)
    feat = extract_features(path)
    if feat is None:
        return info
    info.analyzed = True
    info.phash = feat.get("phash", "")
    info.sharpness = round(feat["sharpness"], 1)
    info.brightness = round(feat["brightness"], 1)
    info.contrast = round(feat["contrast"], 1)
    info.colorfulness = round(feat["colorfulness"], 1)
    info.white_ratio = round(feat["white_ratio"], 4)
    info.dark_ratio = round(feat["dark_ratio"], 4)
    info.edge_density = round(feat["edge_density"], 4)

    if not is_screenshot:
        info.low_kind, info.low_reason = quality_issue(feat)
        # У заведомо некачественных кадров текст искать бессмысленно.
        if info.low_kind:
            return info

    raw_text = ""
    if use_ocr and run_ocr and ocr_mod.available():
        result = ocr_mod.recognize(path)
        if result.text:
            raw_text = result.text
            text = " ".join(raw_text.split())
            info.ocr_engine = result.engine
            info.ocr_text = text

    # Скриншоты не классифицируются как документы/чеки/счётчики и не попадают
    # в «Неважное»: для них важен только распознанный текст и хеш.
    if is_screenshot:
        return info

    text = info.ocr_text
    kind, score, readings, labels = classify_meter(text, name_text=path.stem)
    if kind:
        info.meter_kind = kind
        info.meter_score = round(score, 1)
        info.readings = readings
        info.meter_labels = labels
        return info

    is_receipt, total, receipt_date, shop, receipt_reason = classify_receipt(
        raw_text or text
    )
    if is_receipt:
        info.is_receipt = True
        info.receipt_total = total
        info.receipt_date = receipt_date
        info.receipt_shop = shop
        info.receipt_reason = receipt_reason
        return info

    is_doc, doc_reason = classify_document(text)
    if is_doc:
        info.is_document = True
        info.doc_reason = doc_reason
    return info


def available() -> bool:
    """Доступен ли визуальный анализ (нужны Pillow и numpy)."""
    return bool(PIL_OK and NP_OK)
