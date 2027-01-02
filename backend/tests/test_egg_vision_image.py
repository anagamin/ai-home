"""Тесты подготовки vision-кадра учёта яиц: кроп зоны, ресайз, валидация."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from ai_house.egg_vision_image import prepare_vision_jpeg, validate_vision_crop
from ai_house.image_crop import CropError


def _image_bytes(
    size: tuple[int, int],
    color: tuple[int, int, int] = (120, 80, 40),
    *,
    fmt: str = "JPEG",
) -> bytes:
    image = Image.new("RGB", size, color)
    output = io.BytesIO()
    image.save(output, format=fmt)
    return output.getvalue()


def _decode(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def test_prepare_crops_relative_rect_and_keeps_jpeg() -> None:
    image = Image.new("RGB", (200, 100), (200, 20, 20))
    image.paste((20, 20, 200), (100, 0, 200, 100))
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=95)
    prepared = prepare_vision_jpeg(output.getvalue(), (0.5, 0.0, 1.0, 1.0), max_side=1024)
    assert prepared[:2] == b"\xff\xd8"
    with _decode(prepared) as result:
        assert result.format == "JPEG"
        assert result.size == (100, 100)
        r, g, b = result.getpixel((50, 50))
        assert b > 150 and r < 80 and g < 80


def test_prepare_crop_disabled_uses_full_frame() -> None:
    source = _image_bytes((200, 100))
    prepared = prepare_vision_jpeg(source, None, max_side=1024)
    with _decode(prepared) as result:
        assert result.size == (200, 100)


def test_prepare_resizes_by_longer_side_preserving_aspect() -> None:
    landscape = prepare_vision_jpeg(_image_bytes((1280, 720)), None, max_side=1024)
    with _decode(landscape) as result:
        assert result.size == (1024, 576)
    portrait = prepare_vision_jpeg(_image_bytes((720, 1280)), None, max_side=1024)
    with _decode(portrait) as result:
        assert result.size == (576, 1024)
    cropped = prepare_vision_jpeg(_image_bytes((1000, 800)), (0.0, 0.0, 0.5, 0.5), max_side=250)
    with _decode(cropped) as result:
        assert result.size == (250, 200)


def test_prepare_does_not_upscale() -> None:
    prepared = prepare_vision_jpeg(_image_bytes((200, 100)), None, max_side=1024)
    with _decode(prepared) as result:
        assert result.size == (200, 100)
    cropped = prepare_vision_jpeg(_image_bytes((200, 100)), (0.0, 0.0, 0.5, 1.0), max_side=1024)
    with _decode(cropped) as result:
        assert result.size == (100, 100)


@pytest.mark.parametrize(
    "crop",
    [
        (),
        (0.1, 0.2, 0.5),
        (0.1, 0.2, 0.5, 0.6, 0.7),
        ("0.1", 0.2, 0.5, 0.6),
        (True, 0.2, 0.5, 0.6),
        (0.1, 0.2, float("nan"), 0.6),
        (0.1, 0.2, float("inf"), 0.6),
        (-0.1, 0.2, 0.5, 0.6),
        (0.1, 0.2, 1.1, 0.6),
        (0.5, 0.2, 0.5, 0.6),
        (0.5, 0.2, 0.4, 0.6),
        (0.1, 0.6, 0.5, 0.5),
        (0.1, 0.2, 0.12, 0.6),
        (0.1, 0.2, 0.5, 0.22),
    ],
)
def test_validate_vision_crop_rejects_invalid(crop: object) -> None:
    with pytest.raises(CropError):
        validate_vision_crop(crop)


def test_prepare_rejects_bad_image_and_params() -> None:
    with pytest.raises(CropError):
        prepare_vision_jpeg(b"", None, max_side=256)
    with pytest.raises(CropError):
        prepare_vision_jpeg(b"not an image", None, max_side=256)
    with pytest.raises(CropError):
        prepare_vision_jpeg(_image_bytes((64, 64)), (0.6, 0.2, 0.4, 0.8), max_side=256)
    for bad_side in (0, -10, True, "256"):
        with pytest.raises(ValueError):
            prepare_vision_jpeg(_image_bytes((64, 64)), None, max_side=bad_side)  # type: ignore[arg-type]
