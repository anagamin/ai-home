"""Тесты модуля фото учёта яиц: имена, нормализация JPEG, атомарность, очистка."""

from __future__ import annotations

import io
import os
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image

from ai_house.egg_photos import (
    EggPhotoStore,
    make_photo_name,
    normalize_jpeg,
    validate_photo_name,
)
from ai_house.image_crop import MAX_SNAPSHOT_BYTES, CropError


def _image_bytes(fmt: str, color: tuple[int, int, int] = (120, 80, 40)) -> bytes:
    image = Image.new("RGB", (32, 24), color)
    output = io.BytesIO()
    image.save(output, format=fmt)
    return output.getvalue()


def test_validate_photo_name_accepts_only_canonical_templates() -> None:
    uid = uuid.uuid4()
    for prefix in ("visit", "count"):
        name = f"{prefix}_{uid}.jpg"
        assert validate_photo_name(name) == name
        assert make_photo_name(prefix, str(uid).upper()) == name
    for bad in (
        "",
        "photo.jpg",
        f"visit_{uid}.png",
        f"visit_{uid}.jpeg",
        f"visit_{uid.hex}.jpg",
        f"visit_{str(uid).upper()}.jpg",
        f"other_{uid}.jpg",
        f"visit_{uid}.jpg.tmp",
        f"../visit_{uid}.jpg",
        f"visit_{uid}.jpg/../../x",
        "visit_../../etc/passwd.jpg",
    ):
        with pytest.raises(ValueError):
            validate_photo_name(bad)
    with pytest.raises(ValueError):
        make_photo_name("other", uid)
    with pytest.raises(ValueError):
        make_photo_name("visit", "not-a-uuid")


def test_normalize_jpeg_keeps_jpeg_and_converts_webp() -> None:
    jpeg = _image_bytes("JPEG")
    assert normalize_jpeg(jpeg) == jpeg
    webp = _image_bytes("WEBP")
    converted = normalize_jpeg(webp)
    assert converted != webp
    assert converted[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(converted)) as image:
        assert image.format == "JPEG"
        assert image.size == (32, 24)
    with pytest.raises(CropError):
        normalize_jpeg(b"not an image")
    with pytest.raises(CropError):
        normalize_jpeg(b"")


def test_save_atomic_normalizes_and_leaves_no_tmp(tmp_path) -> None:
    store = EggPhotoStore(tmp_path / "eggs")
    store.ensure_ready()
    assert store.root.is_dir()
    name = make_photo_name("visit", uuid.uuid4())
    webp = _image_bytes("WEBP")
    assert store.save(name, webp) == name
    saved = store.read(name)
    assert saved is not None
    assert saved[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(saved)) as image:
        assert image.format == "JPEG"
    entries = sorted(os.listdir(store.root))
    assert entries == [name]
    # Повторное сохранение атомарно перезаписывает файл без временных хвостов.
    new_jpeg = _image_bytes("JPEG", (1, 2, 3))
    assert store.save(name, new_jpeg) == name
    assert sorted(os.listdir(store.root)) == [name]
    # Ошибка обработки не оставляет tmp и не портит существующий файл.
    with pytest.raises(CropError):
        store.save(name, b"broken")
    assert store.read(name) == new_jpeg
    assert sorted(os.listdir(store.root)) == [name]


def test_save_rejects_bad_name_and_read_limits(tmp_path) -> None:
    store = EggPhotoStore(tmp_path / "eggs")
    store.ensure_ready()
    with pytest.raises(ValueError):
        store.save("../evil.jpg", _image_bytes("JPEG"))
    with pytest.raises(ValueError):
        store.read("../evil.jpg")
    assert store.read(make_photo_name("count", uuid.uuid4())) is None
    big_name = make_photo_name("count", uuid.uuid4())
    (store.root / big_name).write_bytes(b"x" * (MAX_SNAPSHOT_BYTES + 1))
    assert store.read(big_name) is None


def test_cleanup_only_allowed_old_unreferenced_files(tmp_path) -> None:
    root = tmp_path / "eggs"
    store = EggPhotoStore(root)
    store.ensure_ready()
    old = time.time() - 40 * 24 * 3600
    keep_referenced = make_photo_name("visit", uuid.uuid4())
    remove_old = make_photo_name("count", uuid.uuid4())
    keep_new = make_photo_name("count", uuid.uuid4())
    unknown = "random.jpg"
    visit_other = f"visit_{uuid.uuid4()}.png"
    (root / keep_referenced).write_bytes(_image_bytes("JPEG"))
    (root / remove_old).write_bytes(_image_bytes("JPEG"))
    (root / keep_new).write_bytes(_image_bytes("JPEG"))
    (root / unknown).write_bytes(b"unknown")
    (root / visit_other).write_bytes(b"unknown2")
    for name in (keep_referenced, remove_old, unknown, visit_other):
        os.utime(root / name, (old, old))
    cutoff = datetime.now(tz=UTC) - timedelta(days=30)
    removed = store.cleanup(cutoff, {keep_referenced})
    assert removed == 1
    assert (root / keep_referenced).exists()
    assert not (root / remove_old).exists()
    assert (root / keep_new).exists()
    assert (root / unknown).exists()
    assert (root / visit_other).exists()
    # Несуществующий каталог — не ошибка.
    assert EggPhotoStore(tmp_path / "missing").cleanup(cutoff, set()) == 0
