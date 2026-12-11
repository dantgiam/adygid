"""JSON-LD для Яндекса и Google.

Шаблоны печатают результат через фильтр ``tojson``: он даёт валидный JSON
и экранирует ``<``, ``>`` и ``&``, чтобы строка не закрыла тег script.
Здесь нет ``None`` и строки ``undefined`` — в разметку они не попадают.
Адреса картинок и страниц собираются абсолютными.
"""
from __future__ import annotations

import json
from typing import Optional

from site_app import seo

_DROP = {"undefined", "null", "none"}

_ACCESS_TOURIST = {
    "Только пешком": "Пеший туризм",
    "На машине по асфальту": "Автомобильный туризм",
    "Нужен клиренс": "Автомобильный туризм",
}


def install(env) -> None:
    env.globals["jsonld_website"] = website
    env.globals["jsonld_organization"] = organization
    env.globals["jsonld_trip"] = tourist_trip
    env.globals["jsonld_place_blocks"] = place_blocks


def _origin(site_url: Optional[str]) -> str:
    return (site_url or "").strip().rstrip("/")


def absolute_url(site_url: Optional[str], url: Optional[str]) -> Optional[str]:
    """Абсолютный http(s)-адрес. Пустое и ``undefined`` — ничего."""
    if url is None:
        return None
    text = " ".join(str(url).split())
    if not text or text.lower() in _DROP:
        return None
    if text.startswith(("http://", "https://")):
        return text
    if text.startswith("//"):
        return "https:" + text
    origin = _origin(site_url)
    if not origin:
        return None
    if text.startswith("/"):
        return origin + text
    return origin + "/" + text


def prune(value):
    """Убрать None и мусорные строки. False и 0 остаются."""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            kept = prune(item)
            if kept is None:
                continue
            if isinstance(kept, str) and kept.strip().lower() in _DROP:
                continue
            cleaned[key] = kept
        return cleaned
    if isinstance(value, list):
        cleaned = []
        for item in value:
            kept = prune(item)
            if kept is None:
                continue
            if isinstance(kept, str) and kept.strip().lower() in _DROP:
                continue
            cleaned.append(kept)
        return cleaned
    if value is None:
        return None
    return value


def dumps(value) -> str:
    """JSON для вставки в HTML. Угловые скобки — юникодом, не сырым текстом."""
    raw = json.dumps(prune(value), ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def website(site_url: Optional[str]) -> dict:
    origin = _origin(site_url)
    data = {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": "АдыГид",
        "alternateName": "Личный гид по Адыгее",
        "url": origin,
        "inLanguage": "ru-RU",
    }
    if origin:
        data["publisher"] = {"@id": origin + "/#organization"}
    return data


def organization(site_url: Optional[str]) -> dict:
    origin = _origin(site_url)
    data = {
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": "АдыГид",
        "url": origin,
    }
    if origin:
        data["@id"] = origin + "/#organization"
        data["logo"] = origin + "/assets/logo-cat.png"
    return data


def breadcrumb_list(site_url: str, crumbs: list) -> dict:
    """Крошки с абсолютными адресами. Главную добавляет seo.breadcrumbs_ld."""
    block = seo.breadcrumbs_ld(site_url, crumbs)
    for item in block.get("itemListElement") or []:
        url = item.get("item")
        if isinstance(url, str) and not url.startswith(("http://", "https://")):
            absolute = absolute_url(site_url, url)
            if absolute:
                item["item"] = absolute
    return prune(block)


def _image_urls(images, site_url: str) -> list:
    if isinstance(images, str):
        images = [images]
    urls = []
    for image in images or []:
        if isinstance(image, dict):
            image = image.get("url")
        absolute = absolute_url(site_url, image if isinstance(image, str) else None)
        if absolute:
            urls.append(absolute)
    return urls


def place_blocks(blocks, site_url: str) -> list:
    """Дочистить уже собранный TouristAttraction/Offer: абсолютные URL, без None."""
    result = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        cleaned = dict(block)
        images = _image_urls(cleaned.get("image"), site_url) if "image" in cleaned else None
        if images:
            cleaned["image"] = images
        elif "image" in cleaned:
            cleaned.pop("image", None)
        for key in ("url", "@id"):
            value = cleaned.get(key)
            if isinstance(value, str):
                absolute = absolute_url(site_url, value)
                if absolute:
                    cleaned[key] = absolute
                else:
                    cleaned.pop(key, None)
        if cleaned.get("@type") == "TouristAttraction" and not cleaned.get("inLanguage"):
            cleaned["inLanguage"] = "ru-RU"
        pruned = prune(cleaned)
        if pruned:
            result.append(pruned)
    return result


def _plain(*candidates) -> str:
    for value in candidates:
        if not isinstance(value, str):
            continue
        text = " ".join(value.split())
        if text and text.lower() not in _DROP:
            return text
    return ""


def _stops(checkpoints, site_url: str) -> list:
    items = []
    for stop in checkpoints or []:
        if isinstance(stop, str):
            name, url = stop, None
        elif isinstance(stop, dict):
            name, url = stop.get("name"), stop.get("url")
        else:
            continue
        title = _plain(name)
        if not title:
            continue
        thing = {"@type": "TouristAttraction", "name": title}
        absolute = absolute_url(site_url, url) if isinstance(url, str) else None
        if absolute:
            thing["url"] = absolute
        items.append(thing)
    return items


def tourist_trip(route: dict, site_url: str, page_url: str) -> dict:
    """TouristTrip страницы маршрута. Крошки собираются отдельно."""
    route = route or {}
    data = {
        "@context": "https://schema.org",
        "@type": "TouristTrip",
        "name": _plain(route.get("name")) or "Маршрут",
        "description": _plain(
            route.get("seo_description"), route.get("excerpt"), route.get("name")
        ),
        "url": absolute_url(site_url, page_url),
        "inLanguage": "ru-RU",
        "touristType": _ACCESS_TOURIST.get(
            _plain(route.get("access_label")), "Пеший туризм"
        ),
    }
    if not data["description"]:
        data.pop("description")
    if not data["url"]:
        data.pop("url")
    cover = absolute_url(site_url, route.get("cover") if isinstance(route.get("cover"), str) else None)
    if cover:
        data["image"] = cover
    stops = _stops(route.get("checkpoints"), site_url)
    if stops:
        data["itinerary"] = {
            "@type": "ItemList",
            "numberOfItems": len(stops),
            "itemListElement": [
                {"@type": "ListItem", "position": index, "item": thing}
                for index, thing in enumerate(stops, start=1)
            ],
        }
    return prune(data)
