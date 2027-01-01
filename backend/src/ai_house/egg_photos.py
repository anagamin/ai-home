"""Фото учёта яиц: валидация имён, атомарное сохранение JPEG и очистка.

Имена файлов строго фиксированы: visit_<uuid>.jpg (снимок события-визита) и
count_<uuid>.jpg (кадр подсчёта). Всё остальное в каталоге не трогается.
Сохранение — скрытый временный файл в том же каталоге + os.replace; WebP
(или другой не-JPEG кадр) нормализуется Pillow в JPEG. Размер входа и число
пикселей ограничены теми же предохранителями, что у vision-сценариев.
"""

from __future__ import annotations

import io
import logging
import os
import re
import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from ai_house.image_crop import (
    JPEG_QUALITY,
    MAX_IMAGE_PIXELS,
    MAX_SNAPSHOT_BYTES,
    CropError,
    validate_snapshot,
)

logger = logging.getLogger(__name__)

PHOTO_NAME_PATTERN = (
    r"^((visit|count)_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jpg)$"
)
PHOTO_NAME_RE = re.compile(PHOTO_NAME_PATTERN)


class EggPhotoError(Exception):
    """Не удалось сохранить/обработать фото учёта яиц."""


def validate_photo_name(name: str) -> str:
    """Проверяет имя файла фото: только visit_<uuid>.jpg / count_<uuid>.jpg."""
    if not isinstance(name, str) or PHOTO_NAME_RE.fullmatch(name) is None:
        raise ValueError("недопустимое имя фото")
    return name


def make_photo_name(prefix: str, item_id: uuid.UUID | str) -> str:
    """Каноническое имя фото (канонический UUID в нижнем регистре)."""
    if prefix not in ("visit", "count"):
        raise ValueError("недопустимый префикс фото")
    name = f"{prefix}_{uuid.UUID(str(item_id))}.jpg"
    validate_photo_name(name)
    return name


def normalize_jpeg(data: bytes) -> bytes:
    """Проверяет снимок и возвращает JPEG: JPEG оставляется как есть, иное конвертируется."""
    validate_snapshot(data)
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format == "JPEG":
                image.load()
                return data
            width, height = image.size
            if width <= 0 or height <= 0:
                raise CropError("некорректный размер изображения")
            if width * height > MAX_IMAGE_PIXELS:
                raise CropError("изображение слишком большое")
            image.load()
            rgb = image.convert("RGB")
            output = io.BytesIO()
            rgb.save(output, format="JPEG", quality=JPEG_QUALITY)
            return output.getvalue()
    except CropError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise CropError("не удалось обработать изображение") from exc


class EggPhotoStore:
    """Файловое хранилище фото учёта яиц (каталог EGG_PHOTO_DIR)."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    def ensure_ready(self) -> None:
        """Создаёт каталог фото (вызывается только воркером egg-tracker)."""
        self._root.mkdir(parents=True, exist_ok=True)

    def save(self, name: str, data: bytes) -> str:
        """Сохраняет кадр под валидным именем: нормализация JPEG и атомарная запись."""
        validate_photo_name(name)
        jpeg = normalize_jpeg(data)
        if len(jpeg) > MAX_SNAPSHOT_BYTES:
            raise EggPhotoError("фото слишком большое")
        self._root.mkdir(parents=True, exist_ok=True)
        target = self._root / name
        tmp = self._root / f".{name}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp, "xb") as handle:
                handle.write(jpeg)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise EggPhotoError("не удалось сохранить фото") from exc
        return name

    def read(self, name: str) -> bytes | None:
        """Читает фото (≤ MAX_SNAPSHOT_BYTES).

        Невалидное имя — ValueError; отсутствующий/слишком большой файл — None.
        """
        validate_photo_name(name)
        path = self._root / name
        if path.is_symlink():
            return None
        try:
            with open(path, "rb") as handle:
                data = handle.read(MAX_SNAPSHOT_BYTES + 1)
        except OSError:
            return None
        if len(data) > MAX_SNAPSHOT_BYTES:
            return None
        return data

    def cleanup(self, cutoff: datetime | float, referenced_names: Collection[str]) -> int:
        """Удаляет старые фото (строго два разрешённых шаблона) без ссылок в БД.

        Неизвестные имена, каталоги и символические ссылки не трогаются.
        """
        if not self._root.exists():
            return 0
        if isinstance(cutoff, datetime):
            cutoff_ts = (
                cutoff.timestamp() if cutoff.tzinfo else cutoff.replace(tzinfo=UTC).timestamp()
            )
        else:
            cutoff_ts = float(cutoff)
        referenced = set(referenced_names)
        removed = 0
        try:
            entries = list(os.scandir(self._root))
        except OSError:
            return 0
        for entry in entries:
            name = entry.name
            if PHOTO_NAME_RE.fullmatch(name) is None:
                continue
            if name in referenced:
                continue
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                if entry.stat(follow_symlinks=False).st_mtime >= cutoff_ts:
                    continue
                os.unlink(entry.path)
                removed += 1
            except OSError:
                logger.warning("Не удалось удалить старое фото учёта яиц")
        return removed
