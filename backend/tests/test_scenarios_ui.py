"""Проверки веб-UI вкладки «Сценарии»: разметка действий и JS-логика каналов."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import make_client


def test_index_page_scenario_action_checkboxes() -> None:
    response = make_client().get("/")
    assert response.status_code == 200
    html = response.text
    assert 'id="scenario-action-telegram"' in html
    assert 'id="scenario-action-voice"' in html
    assert "Telegram" in html
    assert "Голосом" in html
    assert '<input id="scenario-action-telegram" type="checkbox" checked>' in html
    assert '<input id="scenario-action-voice" type="checkbox">' in html
    # Селект action и неподдерживаемое действие counter из формы убраны.
    assert 'id="scenario-action"' not in html
    assert '<select id="scenario-action"' not in html
    assert "counter" not in html
    # Сохранение всегда отправляет action="notify" и выбранные каналы.
    assert 'action: "notify"' in html
    assert "actions: selectedScenarioActions()" in html
    assert "AIHouseScenarioActionsLogic" in html
    assert "Уведомления: " in html
    assert ".innerHTML" not in html


def test_index_page_scenario_form_hidden_by_default() -> None:
    html = make_client().get("/").text
    # Правило формы сценария должно скрывать её с классом hidden (раньше
    # .scenario-form-card { display: flex } перекрывал .hidden).
    assert re.search(r"\.scenario-form-card\.hidden\s*\{[^}]*display\s*:\s*none", html)
    assert re.search(r'<form[^>]*id="scenario-form"[^>]*class="[^"]*\bhidden\b', html)
    assert 'scenarioForm.classList.add("hidden")' in html
    assert 'scenarioForm.classList.remove("hidden")' in html


def test_scenarios_ui_logic_js() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node не установлен — JS-проверка вкладки «Сценарии» пропущена")
    script = Path(__file__).with_name("check_scenarios_ui_logic.js")
    result = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
