"""«Демо домики»: статичная демо-страница гостевого дома и пункт меню.

База не пишется: страница читает только файл из site_app/static.
"""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "site_app" / "static" / "demo-domiki"


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def test_page_opens_with_example_banner_and_noindex(client):
    r = client.get("/demo-domiki")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert r.headers.get("x-robots-tag") == "noindex"
    html = r.text
    assert "Это <b>пример</b> страницы гостевого дома" in html
    assert '<meta name="robots" content="noindex">' in html
    for anchor in ('id="book"', 'id="rules"', 'id="reviews"', 'id="map"', 'id="near"'):
        assert anchor in html


def test_slash_redirects(client):
    r = client.get("/demo-domiki/", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == "/demo-domiki"


def test_all_images_exist_and_are_served(client):
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    paths = set(re.findall(r"/assets/demo-domiki/img/[a-z0-9-]+\.webp", html))
    assert paths
    assert "/img/" not in html.replace("/assets/demo-domiki/img/", "")
    for p in paths:
        assert (STATIC / "img" / p.rsplit("/", 1)[1]).is_file(), p
        r = client.get(p)
        assert r.status_code == 200, p


def test_owner_cta_goes_to_partners(client):
    html = client.get("/demo-domiki").text
    assert 'href="/partners">Хочу такую страницу для своего дома</a>' in html
    assert "Для владельцев" in html


def test_menu_has_demo_domiki_link(client):
    r = client.get("/privacy")
    assert r.status_code == 200
    links = re.findall(r'<a href="/demo-domiki"[^>]*>\s*Демо домики\s*</a>', r.text)
    assert len(links) == 2  # шапка и мобильное меню


def test_not_in_sitemap(client):
    r = client.get("/sitemap.xml")
    if r.status_code == 200:
        assert "demo-domiki" not in r.text
