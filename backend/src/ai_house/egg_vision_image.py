"""Подготовка кадра для vision-подсчёта яиц: кроп зоны и ресайз (Pillow).

Полный нормализованный кадр сохраняется для UI (`count_<uuid>.jpg`), а в
облачную vision уходит кроп относительного прямоугольника зоны (доли 0..1)
с сохранением пропорций и ограничением большей стороны; увеличение не
выполняется. Ошибки подготовки — CropError (как при нормализации кадра).
"""

from __future__ import annotations

import io
import math

from PIL import Image, UnidentifiedImageError

from ai_house.image_crop import (
    JPEG_QUALITY,
    MAX_IMAGE_PIXELS,
    MAX_SNAPSHOT_BYTES,
    CropError,
)

MIN_VISION_CROP_SIDE = 0.05


def validate_vision_crop(crop: object) -> tuple[float, float, float, float]:
    """Проверяет относительный прямоугольник кропа: 0 <= x1 < x2 <= 1, 0 <= y1 < y2 <= 1.

    Каждая сторона области должна быть не меньше MIN_VISION_CROP_SIDE (0.05).
    """
    if not isinstance(crop, tuple | list) or len(crop) != 4:
        raise CropError("некорректный кроп кадра")
    coords: list[float] = []
    for value in crop:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise CropError("некорректный кроп кадра")
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise CropError("некорректный кроп кадра")
        coords.append(number)
    x1, y1, x2, y2 = coords
    if x2 <= x1 or y2 <= y1:
        raise CropError("некорректный кроп кадра")
    if x2 - x1 < MIN_VISION_CROP_SIDE or y2 - y1 < MIN_VISION_CROP_SIDE:
        raise CropError("область кропа слишком мала")
    return (x1, y1, x2, y2)


def prepare_vision_jpeg(
    image_bytes: bytes,
    crop: tuple[float, float, float, float] | None,
    *,
    max_side: int,
    quality: int = JPEG_QUALITY,
) -> bytes:
    """Кроп прямоугольника зоны (None — полный кадр) и ресайз до max_side по большей стороне.

    Sync-функция (вызывается через asyncio.to_thread). Возвращает JPEG; если
    кадр меньше max_side, размеры не увеличиваются. Размер входа и число
    пикселей ограничены до декодирования.
    """
    if isinstance(max_side, bool) or not isinstance(max_side, int) or max_side <= 0:
        raise ValueError("некорректный максимальный размер кадра")
    if not image_bytes:
        raise CropError("пустой кадр")
    if len(image_bytes) > MAX_SNAPSHOT_BYTES:
        raise CropError("снимок события слишком большой")
    box = validate_vision_crop(crop) if crop is not None else None
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            width, height = image.size
            if width <= 0 or height <= 0:
                raise CropError("некорректный размер изображения")
            # Проверка до load(): не декодируем заведомо огромный кадр.
            if width * height > MAX_IMAGE_PIXELS:
                raise CropError("изображение слишком большое")
            image.load()
            rgb = image.convert("RGB")
            if box is not None:
                x1, y1, x2, y2 = box
                left = max(0, min(width, int(math.floor(x1 * width))))
                top = max(0, min(height, int(math.floor(y1 * height))))
                right = max(0, min(width, int(math.ceil(x2 * width))))
                bottom = max(0, min(height, int(math.ceil(y2 * height))))
                if right <= left or bottom <= top:
                    raise CropError("пустой кроп кадра")
                rgb = rgb.crop((left, top, right, bottom))
            w, h = rgb.size
            if max(w, h) > max_side:
                if w >= h:
                    new_size = (max_side, max(1, round(h * max_side / w)))
                else:
                    new_size = (max(1, round(w * max_side / h)), max_side)
                rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
            output = io.BytesIO()
            rgb.save(output, format="JPEG", quality=quality)
            return output.getvalue()
    except CropError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise CropError("не удалось обработать изображение") from exc
