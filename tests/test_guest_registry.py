"""Реестровый номер гостевого дома: поле необязательное, бейдж только при номере."""
import re

import pytest
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader

from app.main import app
from site_app import guest_registry
from site_app.guest_registry import install as install_registry

CTA = '<button class="btn btn-gold" data-modal>Забронировать</button>'
OWNER_CTA = '<a class="btn btn-gold owner-cta" href="/partners">Хочу такую страницу для своего дома</a>'
PAGE = """
<div class="chips"><span class="chip">до 4 гостей</span></div>
<aside id="book">""" + CTA + """</aside>
""" + OWNER_CTA


def test_missing_number_renders_nothing():
    for value in (None, "", "   ", "undefined", "null", "без цифр", "1<2", True):
        assert guest_registry.badge_html(value) == ""
        assert guest_registry.inject_registry_badge(PAGE, value) == PAGE


def test_badge_text_and_escape():
    html = guest_registry.badge_html("  № С782024015782  ")
    assert "Реестр классификации: № С782024015782" in html
    assert "пример" not in html
    assert "<script>" not in guest_registry.badge_html("12")
    weird = guest_registry.normalize_registry_number('12" onclick=1')
    assert weird is None


def test_both_field_names_and_example_mark():
    assert guest_registry.registry_number_of({"registry_number": "000000"}) == "000000"
    assert guest_registry.registry_number_of({"registryNumber": "РА-01/2026"}) == "РА-01/2026"
    assert guest_registry.registry_number_of({}) is None
    html = guest_registry.badge_html("000000", example=True)
    assert "Реестр классификации: № 000000" in html
    assert 'class="ex">пример</span>' in html


def test_injection_stays_away_from_booking_button():
    html = guest_registry.inject_registry_badge(PAGE, "000000", example=True)
    assert CTA in html and OWNER_CTA in html
    assert html.index('class="registry-badge"') < html.index('id="book"')
    assert html.index(OWNER_CTA) > html.index("registry-badge")
    # Повтор не дублирует бейдж.
    assert html.count('class="registry-badge"') == 1
    assert guest_registry.inject_registry_badge(html, "000000").count("registry-badge") == 1


def test_page_without_chips_is_left_alone():
    bare = "<button class=\"btn btn-gold\" data-modal>Забронировать</button>"
    assert guest_registry.inject_registry_badge(bare, "123") == bare


def test_macro_uses_the_same_badge():
    env = Environment(loader=FileSystemLoader("site_app/templates"), autoescape=True)
    install_registry(env)
    html = env.from_string(
        '{% import "_registry_badge.html" as reg %}'
        '{{ reg.badge(number) }}|{{ reg.badge("", example=true) }}'
    ).render(number="РА-15")
    assert "Реестр классификации: № РА-15" in html
    assert html.endswith("|")


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def test_demo_house_shows_example_badge_and_keeps_booking_button(client):
    html = client.get("/demo-domiki").text
    assert "Реестр классификации: № 000000" in html
    assert 'class="ex">пример</span>' in html
    assert CTA in html
    assert html.index("registry-badge") < html.index('id="book"')
    assert 'class="btn btn-gold" data-modal>Забронировать</button>' in html
    # Кнопки заказа услуг на месте, бейдж их не подменяет.
    assert len(re.findall(r'data-modal>Заказать</button>', html)) == 5


def test_demo_without_number_has_no_badge(client, monkeypatch):
    monkeypatch.setattr(guest_registry, "load_demo_house", lambda: {"name": "А-фрейм у леса"})
    html = client.get("/demo-domiki").text
    assert "registry-badge" not in html
    assert "Реестр классификации" not in html
    assert CTA in html
