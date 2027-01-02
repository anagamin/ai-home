"""Проверки веб-UI вкладки «Курятник»: разметка, отсутствие innerHTML, JS-логика."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import make_client


def test_index_page_coop_markup() -> None:
    response = make_client().get("/")
    assert response.status_code == 200
    html = response.text
    # Кнопка навигации после «Камеры» и секция после cameras-page.
    assert re.search(
        r'data-page="cameras"[^>]*>Камеры</button>\s*'
        r'<button[^>]*class="nav-button"[^>]*data-page="coop"[^>]*>Курятник</button>',
        html,
    )
    assert re.search(
        r'<section id="cameras-page"[\s\S]*?</section>\s*'
        r'<section id="coop-page" class="page hidden"',
        html,
    )
    assert "AIHouseCoopLogic" in html
    assert ".innerHTML" not in html
    for text in (
        "Сейчас лежит:",
        "Сегодня снесли:",
        "Последний подсчёт:",
        "Собрал яйца",
        "Требуется проверка",
        "Подтвердить",
        "Отклонить",
        "Последние визиты",
        "Недавно снесли",
        "История по дням",
        "обнаружено при пересчёте",
        "без фото",
        "Требуется проверка",
    ):
        assert text in html, text
    # Секция «Последние визиты» перед «Недавно снесли».
    assert '<h3>Последние визиты</h3>\n    <div id="coop-visits" class="coop-list"></div>\n' in html
    assert html.index('<div id="coop-visits"') < html.index('<div id="coop-lays"')
    # В фильтр «Отладки» добавлен источник egg-tracker.
    assert '<option value="egg-tracker">egg-tracker</option>' in html
    # Ключевые обращения к API и keyed-рендер/пауза вкладки.
    assert "/api/coop/overview" in html
    assert "/api/coop/collected" in html
    assert "/api/coop/pending/" in html
    assert "loading" in html
    assert 'img.loading = "lazy"' in html
    assert "document.hidden" in html
    assert "coopVisitsSignature" in html
    assert "renderCoopVisits" in html
    assert "coopLaysSignature" in html
    assert "renderKeyedCoopList" in html
    assert "reloadCoopAfterMutation" in html
    keyed = re.search(
        r"function renderKeyedCoopList\([\s\S]*?\n  function buildCoopVisitNode\(",
        html,
    )
    assert keyed is not None
    assert "clearElement(" not in keyed.group(0)
    visits_render = re.search(
        r"function renderCoopVisits\([\s\S]*?\n  function renderCoopLays\(",
        html,
    )
    assert visits_render is not None
    assert "renderKeyedCoopList(" in visits_render.group(0)
    assert "coopVisitsSignature" in visits_render.group(0)
    assert "buildCoopVisitNode" in visits_render.group(0)
    assert "formatApiError(" in html
    assert ".coop-pending.hidden" in html
    # Фото визитов в pending-блоке: подзаголовок, список, signature и keyed-узел.
    assert "Визиты кур" in html
    assert ".coop-pending-visits" in html
    pending_render = re.search(
        r"function renderCoopPending\([\s\S]*?\n  function renderCoopOverview\(",
        html,
    )
    assert pending_render is not None
    pending_block = pending_render.group(0)
    assert "pending.visits" in pending_block
    assert "visitsSignature" in pending_block
    assert "buildCoopVisitNode" in pending_block
    assert 'textContent = "Визиты кур"' in pending_block
    assert "innerHTML" not in pending_block
    # Попап просмотра фото: разметка, стили и обработчики.
    assert (
        '<div id="coop-photo-viewer" class="coop-photo-viewer hidden" '
        'role="dialog" aria-modal="true" aria-label="Просмотр фото">' in html
    )
    assert '<img id="coop-photo-viewer-image" class="coop-photo-viewer-image" alt="">' in html
    assert 'id="coop-photo-viewer-close"' in html
    assert 'aria-label="Закрыть">×</button>' in html
    assert ".coop-photo-viewer.hidden { display: none; }" in html
    assert "position: fixed;" in html
    assert "max-width: 95vw;" in html
    assert "max-height: 92vh;" in html
    assert "object-fit: contain;" in html
    assert ".coop-thumb, .coop-pending-photo { cursor: pointer; }" in html
    assert "function openCoopPhoto(src, altText)" in html
    assert "function closeCoopPhoto()" in html
    assert "function makeCoopPhotoClickable(img)" in html
    assert html.count("makeCoopPhotoClickable(img);") == 3
    assert "img.tabIndex = 0;" in html
    assert 'img.setAttribute("role", "button");' in html
    assert '"Открыть фото в полном размере"' in html
    assert 'event.key === "Enter"' in html
    assert '"Escape"' in html
    assert "coopPhotoViewerClose.addEventListener" in html


def test_coop_ui_logic_js() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node не установлен — JS-проверка вкладки «Курятник» пропущена")
    script = Path(__file__).with_name("check_coop_ui_logic.js")
    result = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
