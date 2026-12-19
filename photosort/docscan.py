"""Подготовка документов к OCR: выравнивание перспективы, поворот, улучшение.

Модуль не использует OpenCV — только Pillow и numpy. Все функции безопасны:
при любой проблеме возвращается ``None`` (или исходный кадр), а не исключение.

Основные шаги:
    find_document_quad(image)  — ищет четырёхугольник светлого листа на фоне;
    warp_quad(image, quad)     — выпрямляет перспективу по четырём углам;
    enhance_for_ocr(image)     — серый + автоконтраст + лёгкая резкость;
    text_orientation_hint(img) — 0 или 90 градусов: как повернуть, чтобы строки
                                 текста стали горизонтальными;
    ocr_variants(image)        — упорядоченный список вариантов для OCR.
"""

from __future__ import annotations

import math
from typing import Optional

try:
    import numpy as np

    NP_OK = True
except Exception:  # pragma: no cover - зависит от окружения
    np = None  # type: ignore[assignment]
    NP_OK = False

try:
    from PIL import Image, ImageEnhance, ImageOps

    PIL_OK = True
except Exception:  # pragma: no cover - зависит от окружения
    Image = None  # type: ignore[assignment]
    ImageEnhance = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    PIL_OK = False

WORK_SIDE = 300          # сторона уменьшенной копии для поиска листа
MIN_QUAD_AREA = 0.10     # доля площади кадра
MAX_QUAD_AREA = 0.92
DOC_MAX_SIDE = 1800


def available() -> bool:
    return bool(PIL_OK and NP_OK)


# ---------------------------------------------------------------------------
# Вспомогательные вычисления
# ---------------------------------------------------------------------------

def _otsu(values) -> float:
    """Порог Оцу (0..255) для массива яркостей/«белизны»."""
    vals = np.clip(values, 0, 255).astype(np.uint8)
    hist = np.bincount(vals.ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    if total <= 0:
        return 128.0
    omega_b = 0.0
    sum_b = 0.0
    sum_all = float(np.dot(np.arange(256, dtype=np.float64), hist))
    best_var = -1.0
    threshold = 128.0
    for i in range(256):
        omega_b += hist[i]
        if omega_b <= 0:
            continue
        omega_f = total - omega_b
        if omega_f <= 0:
            break
        sum_b += i * hist[i]
        mu_b = sum_b / omega_b
        mu_f = (sum_all - sum_b) / omega_f
        var = omega_b * omega_f * (mu_b - mu_f) ** 2
        if var > best_var:
            best_var = var
            threshold = float(i)
    return threshold


def _convex_hull(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Выпуклая оболочка (алгоритм Эндрю)."""
    pts = sorted(set(points))
    if len(pts) <= 1:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[int, int]] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[int, int]] = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _polygon_area(points) -> float:
    n = len(points)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def _order_quad(points) -> Optional[list[tuple[float, float]]]:
    """Упорядочивает 4 точки: TL, TR, BR, BL."""
    if len(points) != 4:
        return None
    pts = [(float(x), float(y)) for x, y in points]
    if len(set(pts)) < 4:
        return None
    tl = min(pts, key=lambda p: p[0] + p[1])
    br = max(pts, key=lambda p: p[0] + p[1])
    tr = max(pts, key=lambda p: p[0] - p[1])
    bl = min(pts, key=lambda p: p[0] - p[1])
    quad = [tl, tr, br, bl]
    if len(set(quad)) < 4:
        return None
    return quad


def _largest_component(mask) -> Optional[list[tuple[int, int]]]:
    """Пиксели крупнейшей связной области маски (4-связность)."""
    h, w = mask.shape
    flat = mask.ravel().tolist()
    seen = bytearray(h * w)
    best: list[int] = []
    best_len = 0
    total = h * w
    for start in range(total):
        if not flat[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        comp: list[int] = []
        while stack:
            idx = stack.pop()
            comp.append(idx)
            y, x = divmod(idx, w)
            if x > 0:
                n = idx - 1
                if flat[n] and not seen[n]:
                    seen[n] = 1
                    stack.append(n)
            if x + 1 < w:
                n = idx + 1
                if flat[n] and not seen[n]:
                    seen[n] = 1
                    stack.append(n)
            if y > 0:
                n = idx - w
                if flat[n] and not seen[n]:
                    seen[n] = 1
                    stack.append(n)
            if y + 1 < h:
                n = idx + w
                if flat[n] and not seen[n]:
                    seen[n] = 1
                    stack.append(n)
        if len(comp) > best_len:
            best_len = len(comp)
            best = comp
        if best_len > total * 0.80:
            break
    if not best:
        return None
    return [(idx % w, idx // w) for idx in best]


# ---------------------------------------------------------------------------
# Поиск листа и выравнивание перспективы
# ---------------------------------------------------------------------------

def _paper_likeness(arr):
    """«Белизна» пикселя: яркость со штрафом за насыщенность цвета."""
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    sat = arr.max(axis=2) - arr.min(axis=2)
    return luma - 0.6 * sat, luma, sat


def find_document_quad(image) -> Optional[list[tuple[float, float]]]:
    """Ищет четыре угла светлого листа на более тёмном/цветном фоне.

    Возвращает [(x, y) × 4] в координатах исходного изображения (TL, TR, BR, BL)
    или None, если уверенного четырёхугольника нет.
    """
    if not (PIL_OK and NP_OK) or image is None:
        return None
    try:
        rgb = image.convert("RGB")
        w, h = rgb.size
        if min(w, h) < 160:
            return None
        scale = WORK_SIDE / max(w, h)
        sw, sh = max(2, round(w * scale)), max(2, round(h * scale))
        small = rgb.resize((sw, sh), Image.BILINEAR)
        arr = np.asarray(small, dtype=np.float32)
        score, luma, sat = _paper_likeness(arr)

        # Быстрый отсев: в кадре должно быть заметное количество светлых
        # нейтральных пикселей (бумага), но не почти весь кадр.
        bright_neutral = (luma > 120.0) & (sat < 70.0)
        frac_bright = float(bright_neutral.mean())
        if frac_bright < 0.10 or frac_bright > 0.97:
            return None

        thr = _otsu(score)
        thr = max(thr, 85.0)
        mask = (score >= thr) & (luma >= 90.0)
        area_frac = float(mask.mean())
        if area_frac < MIN_QUAD_AREA or area_frac > MAX_QUAD_AREA:
            return None

        pixels = _largest_component(mask)
        if pixels is None or len(pixels) < MIN_QUAD_AREA * sw * sh * 0.8:
            return None

        hull = _convex_hull(pixels)
        if len(hull) < 4:
            return None
        hull_area = _polygon_area(hull)
        if hull_area <= 0:
            return None

        tl = min(hull, key=lambda p: p[0] + p[1])
        br = max(hull, key=lambda p: p[0] + p[1])
        tr = max(hull, key=lambda p: p[0] - p[1])
        bl = min(hull, key=lambda p: p[0] - p[1])
        quad = _order_quad([tl, tr, br, bl])
        if quad is None:
            return None

        quad_area = _polygon_area(quad)
        if quad_area <= 0:
            return None
        # Четырёхугольник должен хорошо описывать найденную светлую область:
        # если оболочка «лохматая» (не лист, а блик/стол/стена), отказываемся.
        if quad_area < hull_area * 0.72:
            return None
        quad_frac = quad_area / float(sw * sh)
        if quad_frac < MIN_QUAD_AREA or quad_frac > MAX_QUAD_AREA:
            return None

        diag = math.hypot(sw, sh)
        for i in range(4):
            x1, y1 = quad[i]
            x2, y2 = quad[(i + 1) % 4]
            side = math.hypot(x2 - x1, y2 - y1)
            if side < 0.15 * diag:
                return None

        # Проверка углов: слишком острые/тупые — скорее не лист.
        for i in range(4):
            px, py = quad[(i - 1) % 4]
            cx, cy = quad[i]
            nx, ny = quad[(i + 1) % 4]
            v1 = (px - cx, py - cy)
            v2 = (nx - cx, ny - cy)
            n1 = math.hypot(*v1)
            n2 = math.hypot(*v2)
            if n1 == 0 or n2 == 0:
                return None
            cos_a = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
            angle = math.degrees(math.acos(cos_a))
            if angle < 45.0 or angle > 135.0:
                return None

        kx, ky = w / float(sw), h / float(sh)
        result = [(max(0.0, min(float(w), x * kx)), max(0.0, min(float(h), y * ky)))
                  for x, y in quad]
        return result
    except Exception:
        return None


def _perspective_coeffs(dst_pts, src_pts) -> Optional[tuple[float, ...]]:
    a = []
    b = []
    for (x, y), (u, v) in zip(dst_pts, src_pts):
        a.append([x, y, 1.0, 0.0, 0.0, 0.0, -u * x, -u * y])
        b.append(u)
        a.append([0.0, 0.0, 0.0, x, y, 1.0, -v * x, -v * y])
        b.append(v)
    try:
        coeffs = np.linalg.solve(np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64))
    except Exception:
        return None
    if not np.all(np.isfinite(coeffs)):
        return None
    return tuple(float(c) for c in coeffs)


def warp_quad(image, quad, max_side: int = DOC_MAX_SIDE):
    """Выпрямляет четырёхугольник листа в прямоугольник."""
    if not (PIL_OK and NP_OK) or image is None:
        return None
    try:
        q = _order_quad(quad)
        if q is None:
            return None
        (tl, tr, br, bl) = q
        width_top = math.hypot(tr[0] - tl[0], tr[1] - tl[1])
        width_bottom = math.hypot(br[0] - bl[0], br[1] - bl[1])
        height_left = math.hypot(bl[0] - tl[0], bl[1] - tl[1])
        height_right = math.hypot(br[0] - tr[0], br[1] - tr[1])
        out_w = max(8.0, (width_top + width_bottom) / 2.0)
        out_h = max(8.0, (height_left + height_right) / 2.0)
        scale = min(1.0, max_side / max(out_w, out_h))
        ow, oh = max(8, int(round(out_w * scale))), max(8, int(round(out_h * scale)))
        if ow > 4 * out_w or oh > 4 * out_h:
            return None
        dst = [(0, 0), (ow, 0), (ow, oh), (0, oh)]
        coeffs = _perspective_coeffs(dst, q)
        if coeffs is None:
            return None
        return image.convert("RGB").transform((ow, oh), Image.PERSPECTIVE, coeffs, Image.BICUBIC)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Улучшение и ориентация
# ---------------------------------------------------------------------------

def fit_side(image, max_side: int):
    """Уменьшает изображение, чтобы большая сторона не превышала max_side."""
    w, h = image.size
    longest = max(w, h)
    if longest <= max_side or longest == 0:
        return image
    scale = max_side / float(longest)
    return image.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)


def enhance_for_ocr(image):
    """Серый кадр с автоконтрастом и лёгким повышением резкости."""
    try:
        gray = image.convert("L")
        gray = ImageOps.autocontrast(gray, cutoff=1)
        gray = ImageEnhance.Contrast(gray).enhance(1.15)
        gray = ImageEnhance.Sharpness(gray).enhance(1.4)
        return Image.merge("RGB", (gray, gray, gray))
    except Exception:
        return image.convert("RGB")


def rotate_image(image, angle: int):
    """Поворачивает на угол, кратный 90° (против часовой стрелки)."""
    angle = int(angle) % 360
    if angle == 0:
        return image
    try:
        return image.rotate(angle, expand=True, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
    except Exception:
        return image


def text_orientation_hint(image) -> int:
    """0 или 90: на какой угол повернуть кадр, чтобы строки стали горизонтальными.

    Анализируется профиль «чернил»: у горизонтальных строк разброс по строкам
    заметно больше, чем по столбцам; у вертикальных (повёрнутый документ) —
    наоборот. Направление 90 против 270 (и 0 против 180) не различается —
    второй вариант проверяется через OCR.
    """
    if not (PIL_OK and NP_OK) or image is None:
        return 0
    try:
        w, h = image.size
        side = 200
        scale = min(1.0, side / float(max(w, h)))
        small = image.convert("L").resize(
            (max(8, round(w * scale)), max(8, round(h * scale))), Image.BILINEAR)
        arr = np.asarray(small, dtype=np.float32)
        mean = float(arr.mean())
        std = float(arr.std())
        if std < 8.0:
            return 0
        ink = arr < min(170.0, mean * 0.78)
        frac = float(ink.mean())
        if frac < 0.008 or frac > 0.55:
            return 0
        rows = ink.sum(axis=1).astype(np.float64)
        cols = ink.sum(axis=0).astype(np.float64)
        row_var = float(rows.var()) / max(float(rows.mean()), 1.0)
        col_var = float(cols.var()) / max(float(cols.mean()), 1.0)
        # Разброс по строкам при горизонтальном тексте больше разброса по столбцам.
        if col_var > row_var * 1.25:
            return 90
        return 0
    except Exception:
        return 0


def looks_like_document(image) -> bool:
    """Быстрая оценка: в кадре много светлых нейтральных пикселей (бумага)."""
    if not (PIL_OK and NP_OK) or image is None:
        return False
    try:
        w, h = image.size
        scale = min(1.0, 160.0 / float(max(w, h)))
        small = image.convert("RGB").resize(
            (max(8, round(w * scale)), max(8, round(h * scale))), Image.BILINEAR)
        arr = np.asarray(small, dtype=np.float32)
        _, luma, sat = _paper_likeness(arr)
        paper = ((luma > 140.0) & (sat < 60.0)).mean()
        return bool(paper >= 0.20 and float(luma.std()) >= 8.0)
    except Exception:
        return False


def ocr_variants(image, max_side: int = DOC_MAX_SIDE):
    """Варианты изображения для OCR: [(метка, картинка), ...].

    Первый вариант: лист выровнен по перспективе (если найден), уменьшен,
    переведён в серый с автоконтрастом и повёрнут по подсказке ориентации.
    Второй: тот же кадр, повёрнутый на 180° (проверка «вверх ногами»).
    Третий: исходный цветной кадр без улучшений — запасной, если выравнивание
    или контраст что-то испортили.
    """
    result = []
    if not (PIL_OK and NP_OK) or image is None:
        return result
    try:
        rgb = image.convert("RGB")
        quad = find_document_quad(rgb)
        warped = warp_quad(rgb, quad, max_side) if quad is not None else None
        work = warped if warped is not None else fit_side(rgb, max_side)
        work = fit_side(work, max_side)
        enhanced = enhance_for_ocr(work)
        hint = text_orientation_hint(work)
        first = rotate_image(enhanced, hint)
        second = rotate_image(enhanced, hint + 180)
        label = "документ: выравнивание и улучшение" if warped is not None else "документ: улучшение"
        if hint:
            label += f", поворот {hint}°"
        result.append((label, first))
        result.append((label + " (+180°)", second))
        result.append(("оригинал", fit_side(rgb, max_side)))
    except Exception:
        return []
    return result


def auto_prepare(image, max_side: int = DOC_MAX_SIDE):
    """Готовит один улучшенный кадр (для предпросмотра/тестов)."""
    variants = ocr_variants(image, max_side)
    return variants[0][1] if variants else image.convert("RGB")
