"""JSON-LD: абсолютные адреса, без undefined и без сырого HTML в script."""
import json
import re

from jinja2 import Environment, FileSystemLoader

from site_app import jsonld, seo
from site_app.jsonld import install as install_jsonld

SITE = "https://www.adygid.ru"


def _loads_script(html: str) -> list:
    raw_blocks = re.findall(
        r'<script type="application/ld\+json">\s*(.*?)\s*</script>', html, re.S
    )
    assert raw_blocks
    parsed = []
    for raw in raw_blocks:
        assert "<" not in raw
        assert "undefined" not in raw
        parsed.append(json.loads(raw))
    return parsed


def test_dumps_drops_undefined_and_escapes_script():
    raw = jsonld.dumps({
        "name": '</script><script>alert(1)',
        "missing": None,
        "junk": "undefined",
        "ok": False,
        "n": 0,
    })
    assert "<" not in raw and "undefined" not in raw
    data = json.loads(raw)
    assert data == {"name": '</script><script>alert(1)', "ok": False, "n": 0}


def test_website_and_organization_are_absolute():
    site = jsonld.website(SITE)
    org = jsonld.organization(SITE)
    assert site["@type"] == "WebSite"
    assert site["url"] == SITE
    assert site["publisher"]["@id"] == SITE + "/#organization"
    assert org["@type"] == "Organization"
    assert org["@id"] == SITE + "/#organization"
    assert org["logo"] == SITE + "/assets/logo-cat.png"
    assert org["logo"].startswith("https://")
    blob = jsonld.dumps([site, org])
    assert "undefined" not in blob and "null" not in blob


def test_breadcrumb_urls_are_absolute():
    block = jsonld.breadcrumb_list(SITE, [("Места", "/mesta"), ("Теснина", "/mesta/24")])
    assert block["@type"] == "BreadcrumbList"
    urls = [item["item"] for item in block["itemListElement"]]
    assert urls == [SITE + "/", SITE + "/mesta", SITE + "/mesta/24"]
    assert all(url.startswith("https://") for url in urls)


def test_place_blocks_absolutize_and_keep_schema():
    blocks = jsonld.place_blocks(
        seo.place_ld(
            52, name="Гранитный каньон", url="/mesta/52", description="Каньон",
            images=["/img/a.jpg", None], lat=None, lon=None,
        ),
        SITE,
    )
    attraction = blocks[0]
    assert attraction["@type"] == "TouristAttraction"
    assert attraction["url"] == SITE + "/mesta/52"
    assert attraction["@id"] == SITE + "/mesta/52#place"
    assert attraction["image"] == [SITE + "/img/a.jpg"]
    assert attraction["address"]["addressCountry"] == "RU"
    assert "geo" not in attraction
    assert "undefined" not in jsonld.dumps(blocks)


def test_place_with_coordinates_keeps_geo():
    blocks = jsonld.place_blocks(
        seo.place_ld(
            999001, name="Смотровая", url=SITE + "/mesta/x", description="Вид",
            images=[], lat=44.1234567, lon=40.5,
        ),
        SITE,
    )
    geo = blocks[0]["geo"]
    assert geo == {"@type": "GeoCoordinates", "latitude": 44.123457, "longitude": 40.5}
    assert "image" not in blocks[0]


def test_tourist_trip_itinerary_and_image():
    trip = jsonld.tourist_trip(
        {
            "name": "К теснине",
            "seo_description": "Короткий маршрут вдоль реки.",
            "cover": "/uploads/a.jpg",
            "access_label": "На машине по асфальту",
            "checkpoints": [
                {"name": "Старт", "url": "/mesta/start"},
                {"name": "Без страницы", "url": None},
                {"name": "undefined"},
            ],
        },
        SITE,
        "/marshruty/k-tesnine",
    )
    assert trip["@type"] == "TouristTrip"
    assert trip["name"] == "К теснине"
    assert trip["description"] == "Короткий маршрут вдоль реки."
    assert trip["url"] == SITE + "/marshruty/k-tesnine"
    assert trip["image"] == SITE + "/uploads/a.jpg"
    assert trip["touristType"] == "Автомобильный туризм"
    items = trip["itinerary"]["itemListElement"]
    assert trip["itinerary"]["numberOfItems"] == 2
    assert items[0]["position"] == 1
    assert items[0]["item"]["url"] == SITE + "/mesta/start"
    assert "url" not in items[1]["item"]
    assert "undefined" not in jsonld.dumps(trip)


def test_tourist_trip_without_stops_has_no_empty_itinerary():
    trip = jsonld.tourist_trip(
        {"name": "Петля", "excerpt": "Описание маршрута.", "access_label": "Только пешком"},
        SITE,
        SITE + "/marshruty/petlya",
    )
    assert "itinerary" not in trip
    assert "image" not in trip
    assert trip["touristType"] == "Пеший туризм"
    assert trip["description"] == "Описание маршрута."


def test_homepage_template_prints_valid_website():
    env = Environment(
        loader=FileSystemLoader("site_app/templates"),
        autoescape=True,
    )
    install_jsonld(env)
    html = env.get_template("_jsonld_website.html").render(site_url=SITE)
    org = (
        '<script type="application/ld+json">\n'
        "{{ jsonld_organization(site_url) | tojson }}\n"
        "</script>"
    )
    html += env.from_string(org).render(site_url=SITE)
    blocks = _loads_script(html)
    assert [block["@type"] for block in blocks] == ["WebSite", "Organization"]
    assert blocks[1]["logo"].endswith("/assets/logo-cat.png")
