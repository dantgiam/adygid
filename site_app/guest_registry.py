"""Реестровый номер классификации гостевого дома.

Закон Республики Адыгея требует указать номер в рекламе дома, который
прошёл классификацию. Поле необязательное: пока номера нет, страница
выглядит как раньше и существующие данные не трогаем.

Каноническое имя — ``registry_number``, как остальные поля проекта.
При чтении словаря принимается и ``registryNumber``.
"""
from __future__ import annotations

import json
import re
from html import escape
from pathlib import Path
from typing import Mapping, Optional, TypedDict

from markupsafe import Markup

DATA_PATH = Path(__file__).resolve().parent / "data" / "demo_house.json"

_INVALID = {"", "undefined", "null", "none", "nan"}
_NUMBER_RE = re.compile(
    r"^[0-9A-Za-zА-Яа-яЁё](?:[0-9A-Za-zА-Яа-яЁё./\- ]{0,63})$"
)
_CHIPS_RE = re.compile(r'<div class="chips">.*?</div>', re.DOTALL)
_BADGE_STYLE = (
    "display:inline-flex;align-items:center;gap:8px;margin:12px 0 0;"
    "padding:7px 12px;border-radius:999px;"
    "background:rgba(255,255,255,.94);color:#1f2a22;"
    "border:1px solid rgba(47,93,58,.28);"
    "font-size:13.5px;font-weight:700;line-height:1.35"
)


class GuestHouse(TypedDict, total=False):
    """Страница домика. ``registry_number`` можно не задавать."""

    name: str
    registry_number: str
    registry_example: bool


def install(env) -> None:
    env.globals["registry_badge_html"] = badge_html


def normalize_registry_number(value) -> Optional[str]:
    """Пустое, ``undefined`` и строка без цифр — номера нет."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        return None
    text = " ".join(value.replace("\u00a0", " ").split())
    text = re.sub(r"^[№#]\s*", "", text)
    if text.lower() in _INVALID or not _NUMBER_RE.fullmatch(text):
        return None
    if not re.search(r"\d", text):
        return None
    return text


def registry_number_of(data: Optional[Mapping]) -> Optional[str]:
    if not data:
        return None
    raw = data.get("registry_number")
    if raw is None:
        raw = data.get("registryNumber")
    return normalize_registry_number(raw)


def _example(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "да"}
    return bool(value)


def badge_html(number, *, example: bool = False) -> Markup:
    """Бейдж «Реестр классификации: № …» или пустая строка."""
    clean = normalize_registry_number(number)
    if not clean:
        return Markup("")
    mark = ' <span class="ex">пример</span>' if _example(example) else ""
    return Markup(
        f'<p class="registry-badge" style="{_BADGE_STYLE}">'
        f"Реестр классификации: № {escape(clean, quote=True)}{mark}</p>"
    )


def inject_registry_badge(html: str, number, *, example: bool = False) -> str:
    """Вставить бейдж после чипов героя. Кнопки брони и заявки не трогаем.

    Нет номера или на странице нет блока чипов — HTML возвращается как был.
    """
    if 'class="registry-badge"' in html:
        return html
    badge = badge_html(number, example=example)
    if not badge:
        return html
    match = _CHIPS_RE.search(html)
    if not match:
        return html
    return html[: match.end()] + "\n    " + str(badge) + html[match.end() :]


def load_demo_house() -> GuestHouse:
    try:
        data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def inject_demo_page(html: str, house: Optional[Mapping] = None) -> str:
    """Демо-страница домика: номер берётся из data/demo_house.json."""
    data = load_demo_house() if house is None else house
    example = _example(data.get("registry_example", data.get("registryExample")))
    return inject_registry_badge(html, registry_number_of(data), example=example)
