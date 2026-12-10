"""Пустой каталог не виден в меню и возвращается, когда карточки есть.

Правило общее: у пункта меню может быть ключ каталога. Ноль публичных
карточек прячет пункт в шапке и в мобильном меню. «Досуг» — такой каталог,
а не особое имя.
"""
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.database import SessionLocal
from app.main import app
from app.models import LeisureOffer, LeisureProvider
from site_app.router import invalidate_home_cache, nav_for

_PROBE = "navprobe1"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _hrefs(html: str, cls: str) -> list[str]:
    match = re.search(rf'<nav class="{cls}"[^>]*>(.*?)</nav>', html, re.S)
    assert match, cls
    return re.findall(r'href="([^"]+)"', match.group(1))


def test_nav_for_hides_any_empty_catalog_not_a_hardcoded_name():
    empty = {"places": 4, "trails": 2, "leisure": 0, "scenarios": 0, "districts": 3, "articles": 1}
    shown = [item["id"] for item in nav_for("desktop", empty)]
    assert shown == ["places", "routes", "podbor", "districts", "articles", "demo"]
    assert "leisure" not in shown and "scenarios" not in shown

    filled = {**empty, "leisure": 1, "scenarios": 2}
    shown = [item["id"] for item in nav_for("desktop", filled)]
    assert "leisure" in shown and "scenarios" in shown

    mobile = [item["id"] for item in nav_for("mobile", empty)]
    assert "faq" in mobile and "club" in mobile and "leisure" not in mobile


def test_dosug_leaves_menu_until_a_public_card_exists(client):
    db = SessionLocal()
    provider_id = None
    saved = []
    try:
        stale = db.execute(select(LeisureProvider).where(LeisureProvider.code == _PROBE)).scalar_one_or_none()
        if stale is not None:
            db.delete(stale)
            db.commit()
        saved = db.execute(select(LeisureOffer.id, LeisureOffer.is_published)).all()
        db.execute(update(LeisureOffer).values(is_published=False))
        db.commit()
        invalidate_home_cache()

        page = client.get("/privacy").text
        assert "/dosug" not in _hrefs(page, "main-nav")
        assert "/dosug" not in _hrefs(page, "mobile-menu")
        assert "/podbor" in _hrefs(page, "main-nav")
        assert "/demo-domiki" in _hrefs(page, "main-nav")

        provider = LeisureProvider(code=_PROBE, display_name="Проверка меню", legal_status="self_employed")
        db.add(LeisureOffer(
            provider=provider,
            title="Проверка меню",
            slug="nav-probe-dosug",
            activity_type="excursion",
            description="Карточка только для проверки меню.",
            meeting_address="Демо",
            finish_address="Демо",
            duration_text="1 час",
            weather_terms="сухо",
            price_text="0",
            included="нет",
            excluded="нет",
            group_min=1,
            group_max=2,
            age_text="18+",
            weight_limit="нет",
            health_limits="нет",
            what_to_bring="нет",
            provided_gear="нет",
            conditions="нет",
            cancellation_terms="нет",
            gear_check="нет",
            status="approved",
            is_published=True,
        ))
        db.commit()
        provider_id = provider.id
        invalidate_home_cache()

        page = client.get("/privacy").text
        assert "/dosug" in _hrefs(page, "main-nav")
        assert "/dosug" in _hrefs(page, "mobile-menu")
        catalog = client.get("/dosug").text
        assert "0 в каталоге" not in catalog
        assert "1 в каталоге" in catalog
    finally:
        if provider_id is not None:
            probe = db.get(LeisureProvider, provider_id)
            if probe is not None:
                db.delete(probe)
        for offer_id, published in saved:
            row = db.get(LeisureOffer, offer_id)
            if row is not None:
                row.is_published = published
        db.commit()
        invalidate_home_cache()
        db.close()
