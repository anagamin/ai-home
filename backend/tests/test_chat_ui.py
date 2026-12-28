"""Проверки веб-UI вкладки «Чат»: чекбокс озвучки, localStorage и JS-логика."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import make_client


def test_index_page_chat_voice_controls() -> None:
    response = make_client().get("/")
    assert response.status_code == 200
    html = response.text
    assert 'id="chat-voice-enabled"' in html
    assert '<input id="chat-voice-enabled" type="checkbox">' in html
    assert "Озвучивать ответ голосом" in html
    assert 'id="chat-voice-status"' in html
    assert 'aria-live="polite"' in html
    assert "AIHouseChatLogic" in html
    assert "aihouse_chat_voice" in html
    assert "buildChatPayload" in html
    assert "voiceStatusText" in html
    assert "speak" in html
    assert "chatVoice.checked" in html
    assert ".innerHTML" not in html
    # Чекбокс и статус находятся внутри формы чата; сетка переносится.
    form = re.search(r'<form id="chat-form">([\s\S]*?)</form>', html)
    assert form is not None
    assert 'id="chat-voice-enabled"' in form.group(1)
    assert 'id="chat-voice-status"' in form.group(1)
    assert re.search(r"\.chat-voice-row\s*\{[^}]*flex-wrap\s*:\s*wrap", html)


def test_chat_ui_logic_js() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node не установлен — JS-проверка вкладки «Чат» пропущена")
    script = Path(__file__).with_name("check_chat_ui_logic.js")
    result = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
