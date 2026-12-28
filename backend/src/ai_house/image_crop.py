"""Подготовка кропа снимка события по нормализованному bbox (Pillow).

Frigate 0.18.4 отдаёт `data.box` как относительный `[x, y, w, h]` в долях
кадра 0..1 (`to_relative_box`); парсер `frigate._parse_event_box` переводит
его во внутренний нормализованный `(x1, y1, x2, y2)`, поэтому bbox здесь
всегда в этом формате: перевод в пиксели выполняется по фактическим
размерам скачанного JPEG.
"""

from __future__ import annotations

import io
import math

from PIL import Image, UnidentifiedImageError

from ai_house.scenarios import parse_snapshot_box

MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024  # предохранитель размера входа изображения
MAX_IMAGE_PIXELS = 24_000_000  # предохранитель декодирования (до load/convert)
CROP_MARGIN_FRACTION = 0.25
MIN_CROP_SIZE = 8
JPEG_QUALITY = 85
_BOX_EPSILON = 1e-3  # допуск на погрешность float у границ 0..1


class CropError(Exception):
    """Не удалось подготовить кроп кадра (bbox/изображение/размер входа)."""


def validate_box(box: object) -> tuple[float, float, float, float]:
    """Проверяет нормализованный bbox события: 0 <= x1 < x2 <= 1, 0 <= y1 < y2 <= 1.

    Небольшое отклонение за границы 0..1 в пределах _BOX_EPSILON клэмпится;
    всё остальное (не 4 числа, NaN/inf, порядок x2<=x1/y2<=y1, выход за
    пределы, пиксельные координаты) — CropError.
    """
    if isinstance(box, str):
        box = parse_snapshot_box(box)
    if not isinstance(box, list | tuple) or len(box) != 4:
        raise CropError("bbox отсутствует или невалиден")
    coords: list[float] = []
    for value in box:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise CropError("bbox отсутствует или невалиден")
        number = float(value)
        if not math.isfinite(number):
            raise CropError("bbox отсутствует или невалиден")
        coords.append(number)
    x1, y1, x2, y2 = coords
    if any(value < -_BOX_EPSILON or value > 1.0 + _BOX_EPSILON for value in coords):
        raise CropError("bbox отсутствует или невалиден")
    x1 = min(1.0, max(0.0, x1))
    y1 = min(1.0, max(0.0, y1))
    x2 = min(1.0, max(0.0, x2))
    y2 = min(1.0, max(0.0, y2))
    if x2 <= x1 or y2 <= y1:
        raise CropError("bbox отсутствует или невалиден")
    return (x1, y1, x2, y2)


def _expand_to_min_size(start: int, end: int, limit: int, minimum: int) -> tuple[int, int]:
    """Расширяет отрезок [start, end) до minimum пикселей в границах [0, limit]."""
    if end - start >= minimum or limit <= 0:
        return start, end
    if limit <= minimum:
        return 0, limit
    center = (start + end) / 2
    new_start = int(math.floor(center - minimum / 2))
    new_end = new_start + minimum
    if new_start < 0:
        new_start = 0
        new_end = minimum
    if new_end > limit:
        new_end = limit
        new_start = limit - minimum
    return max(0, new_start), min(limit, new_end)


def _check_snapshot_bytes(image_bytes: bytes) -> None:
    if not image_bytes:
        raise CropError("пустой кадр")
    if len(image_bytes) > MAX_SNAPSHOT_BYTES:
        raise CropError("снимок события слишком большой")


def validate_snapshot(image_bytes: bytes) -> None:
    """Проверяет полный снимок события без кропа: размер, декодируемость, пиксели.

    Те же предохранители, что и в crop_snapshot (вход ≤ MAX_SNAPSHOT_BYTES,
    изображение ≤ MAX_IMAGE_PIXELS до load()), для сценария, когда в облачную
    vision-проверку уходит полный кадр события.
    """
    _check_snapshot_bytes(image_bytes)
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            width, height = image.size
            if width <= 0 or height <= 0:
                raise CropError("некорректный размер изображения")
            # Проверка до load(): не декодируем заведомо огромный кадр.
            if width * height > MAX_IMAGE_PIXELS:
                raise CropError("изображение слишком большое")
            image.load()
    except CropError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise CropError("не удалось обработать изображение") from exc


def crop_snapshot(
    image_bytes: bytes,
    box: object,
    *,
    margin_fraction: float = CROP_MARGIN_FRACTION,
    min_size: int = MIN_CROP_SIZE,
) -> bytes:
    """Кроп кадра вокруг нормализованного bbox с запасом 25% с каждой стороны.

    Нормализованные координаты переводятся в пиксели по фактическим width/height
    изображения (floor/ceil как у Frigate), кроп клэмпится к границам кадра,
    слишком маленький расширяется до min_size пикселей. На выходе JPEG.
    Размер входа и число пикселей ограничены до декодирования. Sync-функция,
    вызывается через asyncio.to_thread.
    """
    _check_snapshot_bytes(image_bytes)
    x1, y1, x2, y2 = validate_box(box)
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            width, height = image.size
            if width <= 0 or height <= 0:
                raise CropError("некорректный размер изображения")
            # Проверка до load()/convert(): не декодируем заведомо огромный кадр.
            if width * height > MAX_IMAGE_PIXELS:
                raise CropError("изображение слишком большое")
            image.load()
            rgb = image.convert("RGB")
            left_px = x1 * width
            right_px = x2 * width
            top_px = y1 * height
            bottom_px = y2 * height
            pad_x = (right_px - left_px) * margin_fraction
            pad_y = (bottom_px - top_px) * margin_fraction
            left = max(0.0, min(float(width), left_px - pad_x))
            right = max(0.0, min(float(width), right_px + pad_x))
            top = max(0.0, min(float(height), top_px - pad_y))
            bottom = max(0.0, min(float(height), bottom_px + pad_y))
            if right <= left or bottom <= top:
                raise CropError("bbox не пересекается с кадром")
            left_i = int(math.floor(left))
            top_i = int(math.floor(top))
            right_i = int(math.ceil(right))
            bottom_i = int(math.ceil(bottom))
            left_i, right_i = _expand_to_min_size(left_i, right_i, width, min_size)
            top_i, bottom_i = _expand_to_min_size(top_i, bottom_i, height, min_size)
            if right_i <= left_i or bottom_i <= top_i:
                raise CropError("пустой кроп кадра")
            cropped = rgb.crop((left_i, top_i, right_i, bottom_i))
            output = io.BytesIO()
            cropped.save(output, format="JPEG", quality=JPEG_QUALITY)
            return output.getvalue()
    except CropError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise CropError("не удалось обработать изображение") from exc
