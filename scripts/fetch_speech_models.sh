#!/usr/bin/env bash
# Скачивание и проверка локальных моделей голосового ввода по манифесту
# infra/models/speech-models.json (ADR-0014). Секретов не требует.
#
#   bash scripts/fetch_speech_models.sh                 # в /srv/ai-house/models
#   SPEECH_MODELS_TARGET=/tmp/models bash scripts/fetch_speech_models.sh
#   SPEECH_MODELS_INCLUDE_V3=1 bash scripts/fetch_speech_models.sh   # + GigaAM v3
#
# Fail-fast: при несовпадении размера/SHA-256 или уже существующем файле
# с другим SHA-256 скрипт удаляет временный файл и завершается с кодом 1.
# Существующий файл с верным SHA-256 не перекачивается.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="${SPEECH_MODELS_MANIFEST:-${SCRIPT_DIR}/../infra/models/speech-models.json}"
TARGET_ROOT="${SPEECH_MODELS_TARGET:-/srv/ai-house/models}"
INCLUDE_V3="${SPEECH_MODELS_INCLUDE_V3:-0}"

if ! command -v python3 >/dev/null 2>&1; then
    echo "fetch_speech_models: нужен python3" >&2
    exit 1
fi

python3 - "${MANIFEST}" "${TARGET_ROOT}" "${INCLUDE_V3}" <<'PY'
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

manifest_path = Path(sys.argv[1])
target_root = Path(sys.argv[2])
include_v3 = sys.argv[3] == "1"
DOWNLOAD_TIMEOUT_SECONDS = 60
MAX_FILE_BYTES = 512 * 1024 * 1024


def fail(message: str) -> None:
    print(f"fetch_speech_models: {message}", file=sys.stderr)
    raise SystemExit(1)


if not manifest_path.is_file():
    fail(f"манифест не найден: {manifest_path}")
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

entries: list[tuple[Path, str, str, int]] = []

wake = manifest.get("models", {}).get("wake", {})
for key, item in wake.items():
    dest = target_root / item["path"]
    entries.append((dest, item["url"], item["sha256"], int(item["size_bytes"])))

stt = manifest.get("models", {}).get("stt", {})
for key, item in stt.items():
    if item.get("optional") and not include_v3:
        continue
    for file_item in item["files"]:
        dest = target_root / item["target_dir"] / file_item["name"]
        entries.append(
            (
                dest,
                file_item["url"],
                file_item["sha256"],
                int(file_item["size_bytes"]),
            )
        )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


for dest, url, expected_sha, expected_size in entries:
    if expected_size <= 0 or expected_size > MAX_FILE_BYTES:
        fail(f"недопустимый size_bytes в манифесте для {dest}")
    if dest.is_file():
        actual_sha = sha256_file(dest)
        if actual_sha == expected_sha and dest.stat().st_size == expected_size:
            print(f"OK уже на месте: {dest}")
            continue
        fail(
            f"существующий файл не совпадает с манифестом (SHA-256/размер): {dest}; "
            "удалите его вручную или проверьте манифест"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=dest.name + ".", suffix=".tmp", dir=dest.parent)
    tmp_path = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        size = 0
        request = urllib.request.Request(url, headers={"User-Agent": "ai-house-fetch-models/1"})
        with os.fdopen(tmp_fd, "wb") as output, urllib.request.urlopen(
            request, timeout=DOWNLOAD_TIMEOUT_SECONDS
        ) as response:
            content_length = response.headers.get("Content-Length")
            if content_length is not None and content_length.isdigit():
                if int(content_length) > expected_size:
                    fail(f"Content-Length больше ожидаемого размера: {dest}")
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                if size > expected_size:
                    fail(f"размер скачиваемого файла превышает ожидаемый: {dest}")
                output.write(chunk)
        if size != expected_size or digest.hexdigest() != expected_sha:
            fail(
                f"несовпадение после скачивания: {dest} "
                f"(size={size}, sha256={digest.hexdigest()})"
            )
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest)
        print(f"OK скачано и проверено: {dest}")
    except SystemExit:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001 - короткое сообщение без URL-секретов
        tmp_path.unlink(missing_ok=True)
        fail(f"ошибка скачивания {dest}: {type(exc).__name__}")
PY
