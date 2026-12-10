import json
import os
import random
import re
import time
import uuid
from html import escape, unescape
from markupsafe import Markup
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from geoalchemy2.shape import to_shape
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database import SessionLocal, get_db
from app.models import (
    Article, AuthorTrip, Category, Checkpoint, DifficultyLevel, District, FaqSet, LeisureOffer, Like, Magnet,
    Scenario, SitePage, Trail,
)
from site_app.content import (
    ACCESS_LABELS,
    CLUB_URL,
    DIFFICULTY_INFO,
    DIFFICULTY_LABELS,
    DISTRICTS,
    POPULARITY_WEIGHT,
    SEASON_LABELS,
)
from site_app.icons import category_svg
from site_app.podbor_catalog import catalog_items, invalidate_podbor_cache, load_copy, script_json
from site_app import images as site_images
from site_app import seo
from site_app import trip_facts
from site_app import site_texts
from site_app import travel_notices
from site_app.autolink import autolink
from site_app.galleries import render_article_gallery as _render_article_gallery
from site_app.video import video_embed_src
from site_app import urls as site_urls
from site_app.urls import place_url, route_url
from app.models import SlugRedirect

router = APIRouter()
templates = Jinja2Templates(directory="site_app/templates")

# Канонический адрес сайта — нужен для canonical/og:url и sitemap.xml.
# На Railway задаётся переменной SITE_URL, локально падает на localhost.
SITE_URL = os.getenv("SITE_URL", "http://localhost:8000").rstrip("/")
# Номер счётчика Яндекс.Метрики. Пусто — счётчик не подключается (локальная
# разработка не должна плодить визиты в статистике).
YANDEX_METRIKA_ID = os.getenv("YANDEX_METRIKA_ID", "").strip()


def _media_origin() -> str:
    """Публичный хост фото (Supabase Storage) — только для preconnect в <head>.
    Пусто, если переменная не задана: локальные тесты не ходят во внешнее хранилище."""
    raw = (os.getenv("SUPABASE_URL") or "").strip()
    if not raw.startswith("https://"):
        return ""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(raw)
        if parsed.scheme == "https" and parsed.hostname:
            return f"https://{parsed.hostname}"
    except Exception:
        return ""
    return ""


MEDIA_ORIGIN = _media_origin()


def _asset_version() -> str:
    """Стили, скрипты и картинки лид-магнита отдаются с недельным кэшем,
    поэтому в ссылку добавляем метку версии: после правки файла адрес
    меняется, и браузер забирает новую версию сразу, а не через неделю."""
    stamp = 0
    names = [
        "site.css", "site.js", "metrica-core.js", "podbor.css", "podbor.js", "podbor-core.js",
        "magnet-gift.png", "magnet-tg.png", "magnet-max.png", "logo-cat.png",
        "favicon.ico", "favicon-32x32.png", "apple-touch-icon.png",
    ]
    for name in names:
        try:
            stamp = max(stamp, int(os.path.getmtime(os.path.join("site_app", "static", name))))
        except OSError:
            pass
    podbor_dir = os.path.join("site_app", "static", "podbor")
    try:
        for name in os.listdir(podbor_dir):
            if name.endswith(".webp"):
                stamp = max(stamp, int(os.path.getmtime(os.path.join(podbor_dir, name))))
    except OSError:
        pass
    return str(stamp or 1)


ASSET_VERSION = _asset_version()


def _abs_url(url: Optional[str]) -> str:
    """og:image обязан быть абсолютным — относительный путь мессенджеры и
    поисковики просто игнорируют, и ссылка разворачивается без картинки.
    Обложки, залитые в Supabase, уже приходят полным https-адресом; у старых,
    сохранённых локальным путём, дописываем адрес сайта."""
    if not url:
        return ""
    if url.startswith(("http://", "https://", "//")):
        return url
    return SITE_URL + url


templates.env.filters["abs_url"] = _abs_url
# t('ключ', 'текст') / tp(...) — тексты, которые правятся в админке «Тексты сайта».
site_texts.install(templates.env)
# /mesta/<id> в любом выводе шаблона (тексты из базы, url карточек, JSON для
# скриптов) → /mesta/<slug>: внутренние ссылки сразу канонические.
templates.env.finalize = site_urls.jinja_finalize
templates.env.filters["img_src"] = site_images.default_src
templates.env.filters["img_srcset"] = site_images.srcset
templates.env.globals["img_sizes"] = {
    "card": site_images.CARD_SIZES,
    "hero": site_images.HERO_SIZES,
    "article": site_images.ARTICLE_SIZES,
    "faq": site_images.FAQ_SIZES,
    "home_photo": site_images.HOME_PHOTO_SIZES,
    "seasonal": site_images.SEASONAL_SIZES,
}

# start-параметр бота отзывов: rv_ + m|r|s + id или slug из URL.
# В параметре только [A-Za-z0-9-], не длиннее 80 символов — так бот
# отличает место, маршрут и статью и не получает посторонние знаки.
_REVIEW_TOKEN_RE = re.compile(r"[^A-Za-z0-9-]")
_REVIEW_KINDS = {"m", "r", "s"}
REVIEW_BOT = "https://max.ru/se15002131_bot"
# Тот же код отзыва для Telegram. У Telegram параметр start — до 64 символов
# из [A-Za-z0-9_-], поэтому длинный слаг статьи обрезается (бот ищет по началу).
REVIEW_BOT_TG = "https://t.me/adygid_bot"


def review_token(value) -> str:
    if value is None:
        return ""
    return _REVIEW_TOKEN_RE.sub("", str(value))[:80]


def review_bot_url(kind: str, page_id) -> str:
    letter = kind if kind in _REVIEW_KINDS else ""
    return f"{REVIEW_BOT}?start=rv_{letter}{review_token(page_id)}"


def review_bot_url_tg(kind: str, page_id) -> str:
    letter = kind if kind in _REVIEW_KINDS else ""
    return f"{REVIEW_BOT_TG}?start={('rv_' + letter + review_token(page_id))[:64]}"


templates.env.globals["review_token"] = review_token
templates.env.globals["review_bot_url_tg"] = review_bot_url_tg
templates.env.globals["review_bot_url"] = review_bot_url


def _count_label(n: int, one: str, few: str, many: str) -> str:
    """«3 места», «2 маршрута» — число вместе с правильной формой слова."""
    return f"{n} {_ru_plural(n, one, few, many)}"


templates.env.globals["places_label"] = lambda n: _count_label(n, "место", "места", "мест")
templates.env.globals["routes_label"] = lambda n: _count_label(n, "маршрут", "маршрута", "маршрутов")
# То же без числа — счётчик в шапке главной набирает цифру крупнее слова,
# поэтому склеить их в одну строку там нельзя.
templates.env.globals["places_word"] = lambda n: _ru_plural(n, "место", "места", "мест")
templates.env.globals["routes_word"] = lambda n: _ru_plural(n, "маршрут", "маршрута", "маршрутов")

_POPULARITY_ORDER = case((Checkpoint.popularity == "top", 0), (Checkpoint.popularity == "popular", 1), else_=2)
_POPULARITY_ORDER_TRAIL = case((Trail.popularity == "top", 0), (Trail.popularity == "popular", 1), else_=2)


# Карточка каждого места/маршрута читает фото и категорию. Без явной подгрузки
# SQLAlchemy делает это отдельным запросом на каждую карточку — на списке из
# десятка объектов набегали десятки обращений к удалённой базе, и страница
# ждала их последовательно. Догружаем всё пачкой вместе с основной выборкой.
def _with_place_relations(stmt):
    # is_published фильтруется прямо здесь: этим select() пользуются и списки,
    # и страница самого места — скрытая точка не должна открываться и по
    # прямой ссылке, иначе переключатель в админке ничего не скрывает.
    return stmt.options(selectinload(Checkpoint.photos), joinedload(Checkpoint.category)) \
        .where(Checkpoint.is_published == True)


def _with_route_relations(stmt):
    return stmt.options(selectinload(Trail.photos), joinedload(Trail.category)) \
        .where(Trail.is_published == True)


# ─────────────────────────────────────────────
#  Мелкие помощники форматирования
# ─────────────────────────────────────────────

def _manual_seo(value: Optional[str]) -> Optional[str]:
    """Непустое SEO-поле из админки. Пустая строка — как будто поля нет."""
    text = " ".join((value or "").split())
    return text or None


def _excerpt(text: Optional[str], length: int = 140) -> str:
    if not text:
        return ""
    stripped = re.sub(r"<[^>]+>", " ", text)
    flat = " ".join(stripped.split())
    if len(flat) <= length:
        return flat
    return flat[:length].rsplit(" ", 1)[0] + "…"


def _duration_label(minutes: Optional[int]) -> Optional[str]:
    """Подпись длительности для гостя.

    None — длительность не задана. Это не «0 мин»: строку не показываем.
    0 по-прежнему тоже без подписи (прежняя проверка `if not minutes`).
    """
    if minutes is None or not minutes:
        return None
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} ч {m} мин"
    if h:
        return f"{h} ч"
    return f"{m} мин"


_MONTHS_RU = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def _updated_label(dt) -> Optional[str]:
    """«Актуально на 26 июля 2026» — для описаний с ценами и состоянием троп
    свежесть важнее, чем дата первой публикации."""
    if not dt:
        return None
    return f"Актуально на {dt.day} {_MONTHS_RU[dt.month - 1]} {dt.year}"


_EMPTY_SITE_PAGE = {
    "eyebrow": "", "title": "", "lead": "", "lead_extra": "", "button_text": "",
    "cover": None, "cover_style": "", "items": [], "telegram_url": "", "max_url": "",
}


def _site_page(db: Session, slug: str) -> dict:
    """Текст шапки главной / страницы клуба — правится в админке (SitePage),
    засеян дефолтом при первом старте, поэтому строка есть всегда."""
    p = db.execute(select(SitePage).where(SitePage.slug == slug)).scalars().first()
    if not p:
        return dict(_EMPTY_SITE_PAGE)
    return {
        "eyebrow": p.eyebrow or "", "title": p.title or "", "lead": p.lead or "",
        "lead_extra": p.lead_extra or "", "button_text": p.button_text or "",
        # Фото автора показывается крупно, поэтому берём оригинал, а не миниатюру:
        # thumb рассчитан на карточку в 150 px и в шапке заметно мылит.
        "cover": p.cover_url or None,
        "cover_style": _crop_style(p.cover_focus),
        "items": p.items or [],
        "telegram_url": p.telegram_url or "",
        "max_url": p.max_url or "",
    }


def _likes_label(count: int) -> str:
    n = abs(count) % 100
    n1 = n % 10
    word = "человек" if (11 <= n <= 14 or n1 in (0, 1) or n1 >= 5) else "человека"
    return f"Оценили: {count} {word}"


def _ru_plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    n1 = n % 10
    if 11 <= n <= 14:
        return many
    if n1 == 1:
        return one
    if 2 <= n1 <= 4:
        return few
    return many


def _with_responsive_images(html: str) -> str:
    """srcset для фото из хранилища в HTML описаний и статей. Подписи и набор
    кадров не меняются — только адрес доставки."""
    return site_images.enhance_html_images(html)


def _rich_text_html(text: Optional[str]) -> str:
    """Текст из Quill-редактора (статьи, описания мест/маршрутов) уже HTML —
    отдаём как есть (авторизуется только через админку). Записи, заведённые
    до редактора, хранят обычный текст с пустой строкой между абзацами —
    оборачиваем их в <p> на лету."""
    if not text:
        return ""
    if "<" in text:
        return text
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    return "".join(f"<p>{escape(p)}</p>" for p in paragraphs)


_TAG_STRIP_RE = re.compile(r"<[^>]+>")

# Оглавление собирает и h2, и h3: длинный разбор обычно делится на разделы и
# подразделы, и по одним только h2 непонятно, что внутри. Обратная ссылка \1
# нужна, чтобы <h2> не закрылся ближайшим </h3>.
_HEADING_RE = re.compile(r"<(h[23])(?![^>]*\bid=)([^>]*)>(.*?)</\1>", re.IGNORECASE | re.DOTALL)


def _add_toc_anchors(html: str) -> tuple[str, list[dict]]:
    """Проставляет id каждому заголовку без собственного id и параллельно
    собирает список якорей для бокового оглавления длинной статьи.
    Уровень (2 или 3) уезжает в шаблон — подпункты рисуются с отступом."""
    toc: list[dict] = []

    def repl(match: "re.Match[str]") -> str:
        tag, attrs, inner = match.group(1).lower(), match.group(2), match.group(3)
        anchor = f"section-{len(toc) + 1}"
        title = _TAG_STRIP_RE.sub("", inner).strip()
        if not title:
            return match.group(0)
        toc.append({"id": anchor, "title": title, "level": 3 if tag == "h3" else 2})
        return f'<{tag}{attrs} id="{anchor}">{inner}</{tag}>'

    return _HEADING_RE.sub(repl, html), toc


_MAGNET_EMBED_RE = re.compile(r'<div[^>]*data-magnet-id="(\d+)"[^>]*>\s*</div>', re.IGNORECASE)
_FAQ_EMBED_RE = re.compile(r'<div[^>]*data-faq-id="(\d+)"[^>]*>\s*</div>', re.IGNORECASE)
_CONSIDER_EMBED_RE = re.compile(r'<div[^>]*data-tips="([^"]*)"[^>]*>\s*</div>', re.IGNORECASE)


def _magnet_html(m) -> str:
    """Блок лид-магнита — двухъярусная карточка: сверху приманка (иконка
    подарка, заголовок, текст), снизу яркая CTA-полоса с кнопками мессенджеров.
    Обе ссылки, если заданы обе, показаны сразу — это один клик до перехода,
    а не скрытый выбор за <details>, как было раньше. Иконки — настоящие
    картинки из site_app/static (magnet-gift/tg/max), не эмодзи и не SVG."""
    links = [(u, label, cls, src) for u, label, cls, src in (
        (m.telegram_url, "Telegram", "magnet-pill-tg", f"/assets/magnet-tg.png?v={ASSET_VERSION}"),
        (m.max_url, "MAX", "magnet-pill-max", f"/assets/magnet-max.png?v={ASSET_VERSION}"),
    ) if u]
    if not links:
        return ""   # кнопка в никуда — лучше не показывать блок вовсе

    text_html = f'<p class="magnet-text">{escape(m.text)}</p>' if m.text else ""
    note_html = f'<p class="magnet-note">{escape(m.note)}</p>' if m.note else ""
    pills = "".join(
        f'<a class="magnet-pill {cls}" href="{escape(u, quote=True)}" target="_blank" rel="noopener">'
        f'<img src="{src}" alt="" loading="lazy"><span>{label}</span></a>'
        for u, label, cls, src in links
    )

    # data-magnet-* читает аналитика в site.js: без них в отчёте видно только
    # «кликнули по магниту», а не какой именно магнит сработал. Имя берём
    # служебное (m.name) — в списке целей оно короче и понятнее заголовка.
    return (
        f'<aside class="magnet" data-magnet-id="{m.id}" data-magnet-name="{escape(m.name, quote=True)}">'
        '<div class="magnet-top">'
        f'<img class="magnet-gift" src="/assets/magnet-gift.png?v={ASSET_VERSION}" alt="" loading="lazy">'
        f'<div class="magnet-copy"><p class="magnet-title">{escape(m.title)}</p>{text_html}</div>'
        '</div>'
        '<div class="magnet-cta">'
        '<div class="magnet-cta-copy"><span class="magnet-cta-kicker">Забирайте</span>'
        f'<span class="magnet-cta-text">Бесплатно</span>{note_html}</div>'
        f'<div class="magnet-actions">{pills}</div>'
        '</div>'
        '</aside>'
    )


def _faq_html(f) -> str:
    items = f.items or []
    if not items:
        return ""
    rows = "".join(
        '<details class="faq-item">'
        f'<summary>{escape(item.get("question", ""))}</summary>'
        f'<div class="faq-answer">{_with_responsive_images(_rich_text_html(item.get("answer", "")))}</div>'
        '</details>'
        for item in items
    )
    title = f'<h4>{escape(f.title)}</h4>' if f.title else '<h4>Частые вопросы</h4>'
    return f'<div class="faq-block">{title}{rows}</div>'


def _consider_html(tips_json: str) -> str:
    try:
        tips = json.loads(unescape(tips_json))
    except (ValueError, TypeError):
        return ""
    tips = [t for t in tips if isinstance(t, str) and t.strip()]
    if not tips:
        return ""
    items = "".join(f"<li>{escape(t)}</li>" for t in tips)
    return f'<div class="facts"><h4>Что учесть</h4><ul>{items}</ul></div>'


def _render_consider_blocks(html: str) -> str:
    """Разворачивает локальные вставки блока «Что учесть» — в отличие от
    лид-магнитов и наборов вопросов, советы не хранятся отдельной таблицей,
    их список лежит прямо в data-tips вставки (см. site_app/content.py)."""
    if not html or "data-tips" not in html:
        return html
    return _CONSIDER_EMBED_RE.sub(lambda mt: _consider_html(mt.group(1)), html)


def _faq_ld(items: list) -> Optional[dict]:
    """Разметка FAQPage для расширенного сниппета в поиске. Нужна и статьям, и
    сценариям (у «Впервые в Адыгею» вопросов не меньше, чем у иной статьи),
    поэтому собирается здесь, а не в теле маршрута. Jinja не умеет list
    comprehension в выражениях — готовый словарь отдаём в шаблон."""
    if not items:
        return None
    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": item["question"],
                "acceptedAnswer": {"@type": "Answer", "text": item["answer"]},
            }
            for item in items
        ],
    }


def _faq_items_html(items: list) -> list:
    """Ответы в наборах вопросов бывают и простым текстом, и HTML из
    редактора — в шаблон отдаём уже готовый HTML."""
    return [
        {"question": i.get("question", ""), "answer_html": _with_responsive_images(_rich_text_html(i.get("answer", "")))}
        for i in (items or []) if i.get("question") and i.get("answer")
    ]


def _auto_faq(db: Session, slug: str) -> dict:
    """Набор вопросов, привязанный к странице по слагу: mesta-24,
    marshruty-12, okrugi-khadzhokh, kuda-zimoy, stati-<slug>. Заводится в
    админке как обычный набор, вставлять его в текст не нужно — блок
    «Частые вопросы» сам встаёт после текста, до «Понравилось?»."""
    f = db.execute(
        select(FaqSet).where(FaqSet.slug == slug, FaqSet.is_published == True)
    ).scalars().first()
    if not f or not f.items:
        return {"title": None, "items": []}
    return {"title": f.title, "items": list(f.items)}


# Ссылка в тексте — по id (/mesta/24, так хранится в базе) или уже слагом.
_MENTION_RE = re.compile(r'href="(?:https?://(?:www\.)?adygid\.ru)?/(mesta|marshruty)/([a-z0-9-]+)[#"?]')


def _mention_id(kind: str, key: str) -> Optional[int]:
    if key.isdigit():
        return int(key)
    return site_urls.id_for_slug("place" if kind == "mesta" else "route", key)
_MENTIONS_CACHE: dict = {"value": None, "at": 0.0}


def _mentions_index(db: Session) -> dict:
    """Кто ссылается на место или маршрут: статьи и хабы /kuda, в тексте
    которых есть ссылка или которые вынесли объект карточкой. Отсюда
    берётся блок «Где ещё про это место» — обратная ссылка со слабых
    карточек на сильные статьи и наоборот, без ручной разметки."""
    now = time.monotonic()
    if _MENTIONS_CACHE["value"] is not None and now - _MENTIONS_CACHE["at"] < 300:
        return _MENTIONS_CACHE["value"]
    index: dict = {}

    def add(kind: str, obj_id: int, page: dict) -> None:
        index.setdefault((kind, obj_id), [])
        if all(p["url"] != page["url"] for p in index[(kind, obj_id)]):
            index[(kind, obj_id)].append(page)

    for a in db.execute(select(Article).where(Article.is_published == True)).scalars().all():
        page = dict(_article_card_dict(a), kind="article")
        for kind, key in _MENTION_RE.findall(a.body or ""):
            obj_id = _mention_id(kind, key)
            if obj_id is not None:
                add(kind, obj_id, page)
        for i in a.featured_checkpoint_ids or []:
            add("mesta", i, page)
        for i in a.featured_trail_ids or []:
            add("marshruty", i, page)
    for sc in db.execute(select(Scenario).where(Scenario.is_published == True)).scalars().all():
        page = {
            "id": sc.id, "url": f"/kuda/{sc.slug}", "title": sc.title, "excerpt": sc.seo_description or "",
            "cover": sc.cover_thumb_url or sc.cover_url, "cover_style": _crop_style(sc.cover_focus),
            "district_label": None, "kind": "scenario",
        }
        for kind, key in _MENTION_RE.findall(sc.lead or ""):
            obj_id = _mention_id(kind, key)
            if obj_id is not None:
                add(kind, obj_id, page)
    # Хабы /kuda — первыми: это самые сильные страницы сайта.
    for pages in index.values():
        pages.sort(key=lambda p: 0 if p["kind"] == "scenario" else 1)
    _MENTIONS_CACHE["value"] = index
    _MENTIONS_CACHE["at"] = now
    return index


def _mentioned_in(db: Session, kind: str, obj_id: int, limit: int = 3) -> list:
    return _mentions_index(db).get((kind, obj_id), [])[:limit]


def _next_hub(db: Session, article_slug: str) -> Optional[dict]:
    """Блок «Куда дальше» под статьёй: тематический хаб /kuda и подбор."""
    slug = seo.next_hub_slug(article_slug)
    sc = db.execute(
        select(Scenario).where(Scenario.slug == slug, Scenario.is_published == True)
    ).scalars().first()
    if not sc:
        return None
    return {"url": f"/kuda/{sc.slug}", "title": sc.title}


def _place_links(db: Session, ids: list) -> list:
    """[{name, url}] опубликованных карточек в заданном порядке — для
    текстовых ссылок с настоящим названием места."""
    if not ids:
        return []
    rows = {
        cp.id: cp for cp in db.execute(
            select(Checkpoint).where(
                Checkpoint.id.in_(ids), Checkpoint.is_published == True, Checkpoint.show_as_place == True
            )
        ).scalars().all()
    }
    return [{"name": rows[i].name, "url": place_url(rows[i])} for i in ids if i in rows]


def _place_practical(db: Session, cp: Checkpoint, block: Optional[dict] = None) -> list:
    """«Коротко для поездки»: [{label, text, source?, links?}] только по
    заполненным строкам блока (база place_trip_blocks, правится в админке;
    без записи в базе — seo.PLACE_PRACTICAL). Время посещения без ручного
    текста — из duration_minutes карточки."""
    block = block if block is not None else trip_facts.block_for(cp.id)
    if not block or not block.get("enabled"):
        return []
    links = _place_links(db, [i for i in block.get("combine_ids") or [] if i != cp.id])
    if block.get("route_id"):
        t = db.execute(
            select(Trail).where(Trail.id == block["route_id"], Trail.is_published == True)
        ).scalars().first()
        if t:
            links.append({"name": f"маршрут «{t.name}»", "url": route_url(t)})
    dur = _duration_label(cp.duration_minutes)
    return trip_facts.table_rows(
        block, visit_auto=f"Ориентир — {dur} без спешки." if dur else None, combine_links=links,
    )


def _render_embeds(db: Session, html: str) -> tuple[str, list]:
    """Подставляет в текст статьи содержимое вставленных блоков — лид-магнитов
    и наборов вопросов. В самой статье хранится только ссылка на id, поэтому
    правка блока в админке обновляет все статьи, где он вставлен.
    Возвращает готовый HTML и список вопросов для общей JSON-LD разметки."""
    collected_faq: list = []
    html = _render_consider_blocks(html)

    magnet_ids = [int(i) for i in set(_MAGNET_EMBED_RE.findall(html))]
    if magnet_ids:
        magnets = {
            m.id: m for m in db.execute(
                select(Magnet).where(Magnet.id.in_(magnet_ids), Magnet.is_published == True)
            ).scalars().all()
        }
        html = _MAGNET_EMBED_RE.sub(
            lambda mt: _magnet_html(magnets[int(mt.group(1))]) if int(mt.group(1)) in magnets else "",
            html,
        )

    faq_ids = [int(i) for i in set(_FAQ_EMBED_RE.findall(html))]
    if faq_ids:
        sets = {
            f.id: f for f in db.execute(
                select(FaqSet).where(FaqSet.id.in_(faq_ids), FaqSet.is_published == True)
            ).scalars().all()
        }
        for fid in faq_ids:
            if fid in sets:
                collected_faq.extend(sets[fid].items or [])
        html = _FAQ_EMBED_RE.sub(
            lambda mt: _faq_html(sets[int(mt.group(1))]) if int(mt.group(1)) in sets else "",
            html,
        )

    return html, collected_faq


def _cover_of(photos) -> Optional[str]:
    """Полноразмерное фото — для крупной обложки на детальной странице."""
    return photos[0].url if photos else None


# Кадрирование хранится одной строкой: «50% 30%» — только точка фокуса,
# «50% 30% 1.4» — она же плюс приближение. Два токена вместо трёх остались от
# записей, сделанных до появления зума, и читаются как масштаб 1.
def _crop_style(value: Optional[str]) -> str:
    """Готовый inline-стиль кадрирования для картинки внутри обрезающего блока.

    Приближаем от той же точки, что выбрана фокусом (transform-origin), — иначе
    зум тянул бы кадр к центру блока и уводил от того, что автор выбрал."""
    parts = (value or "").split()
    if len(parts) < 2:
        return ""
    position = f"{parts[0]} {parts[1]}"
    style = f"object-position: {position}"
    if len(parts) > 2:
        try:
            zoom = float(parts[2])
        except ValueError:
            zoom = 1.0
        if zoom > 1.001:
            style += f"; transform: scale({zoom:.2f}); transform-origin: {position}"
    return style


def _focus_of(photos) -> str:
    """Кадрирование первой фотографии — она и есть обложка карточки."""
    return _crop_style(photos[0].focus if photos else None)


def _thumb_of(photos) -> Optional[str]:
    """Для карточек берём миниатюру: оригиналы весят мегабайты, а показываются
    полоской в 150px. Миниатюры создаются при загрузке — просто используем их."""
    if not photos:
        return None
    return photos[0].thumb_url or photos[0].url


def _gallery_of(photos) -> list:
    """Данные для карусели на странице места/маршрута: полный размер (не
    миниатюра — карусель на весь экран, мылить незачем) плюс подпись.

    Первое фото пропускаем: оно уже показано крупной обложкой сверху, и в
    карусели шло вторым экземпляром той же картинки. У места с единственным
    фото (сейчас это почти все) карусели теперь просто нет — вместо
    бессмысленного повтора одного кадра.

    alt, если он есть у кадра отдельно от подписи, уходит в карусель как есть.
    У Photo такого поля нет: подпись (caption) и есть заданный alt, а пустую
    подпись шаблон заменяет на «название, фото N»."""
    out = []
    for p in photos[1:]:
        item = {"url": p.url, "caption": p.caption or ""}
        alt = (getattr(p, "alt", None) or "").strip()
        if alt:
            item["alt"] = alt
        out.append(item)
    return out


def _category_lite(cat) -> Optional[dict]:
    if not cat:
        return None
    # icon оставлен для совместимости (в базе там эмодзи), рисуется icon_svg —
    # см. site_app/icons.py: единый набор вместо системных эмодзи.
    return {
        "id": cat.id,
        "name": cat.name,
        "icon": cat.icon,
        "icon_svg": category_svg(cat.name, cat.icon),
    }


# Гостю при is_paid is None. В базе и в API при этом остаётся null:
# строка не значит «бесплатно», «платно» или ноль.
UNKNOWN_COST_LABEL = "уточняем, скоро появится :)"


def _price_label(is_paid: Optional[bool], price_note: Optional[str]) -> str:
    """Подпись стоимости для гостя.

    None в базе не превращается в false: на сайте это UNKNOWN_COST_LABEL.
    Проверенные false/true сохраняют «Бесплатно» и «Платно» (или price_note).
    """
    if is_paid is None:
        return UNKNOWN_COST_LABEL
    if is_paid is False:
        return "Бесплатно"
    return price_note or "Платно"


def _yandex_point_url(cp: Checkpoint) -> str:
    # Ручная ссылка из админки — приоритетнее автосборки (см. Checkpoint.yandex_url).
    if cp.yandex_url:
        return cp.yandex_url
    shp = to_shape(cp.geom)
    return f"https://yandex.ru/maps/?rtext=~{shp.y:.6f},{shp.x:.6f}&rtt=auto"


def _yandex_route_url(trail: Trail) -> Optional[str]:
    if trail.yandex_url:
        return trail.yandex_url
    ordered = sorted(trail.checkpoints, key=lambda c: c.order_index)
    pts = []
    for cp in ordered:
        shp = to_shape(cp.geom)
        pts.append(f"{shp.y:.6f},{shp.x:.6f}")
    if not pts:
        return None
    return f"https://yandex.ru/maps/?rtext=~{'~'.join(pts)}&rtt=auto"


def _weather_url(lat: float, lon: float) -> str:
    return f"https://yandex.ru/pogoda/?lat={lat:.6f}&lon={lon:.6f}"


def _difficulty_info(code: Optional[str], levels: Optional[dict] = None) -> dict:
    """Точки-индикатор + текст подсказки для текущего уровня сложности —
    вся шкала уходит в шаблон отдельно (DIFFICULTY_INFO), чтобы попап
    показывал все 4 уровня сразу, а не только выбранный."""
    info = (levels or DIFFICULTY_INFO).get(code, {})
    return {
        "code": code,
        "label": info.get("title") or DIFFICULTY_LABELS.get(code, code),
        "dots": info.get("dots", 0),
    }


def _nearby_places(db: Session, lat: float, lon: float, exclude_id: Optional[int] = None, limit: int = 4) -> list:
    """Места поблизости по прямой — используем ту же геопривязку, что и
    /api/checkpoints/nearby в админке, только отдаём в публичном формате
    карточки с добавленным расстоянием."""
    point = func.ST_SetSRID(func.ST_MakePoint(lon, lat), 4326)
    dist = func.ST_DistanceSphere(Checkpoint.geom, point).label("distance_m")
    q = _with_place_relations(select(Checkpoint, dist)).where(Checkpoint.show_as_place == True)
    if exclude_id is not None:
        q = q.where(Checkpoint.id != exclude_id)
    q = q.order_by(dist).limit(limit)
    result = []
    for cp, distance_m in db.execute(q).all():
        card = _place_card_dict(cp)
        card["distance_label"] = f"{distance_m / 1000:.1f} км"
        result.append(card)
    return result


def _similar_places(db: Session, cp: Checkpoint, exclude_ids: set, limit: int = 4) -> list:
    """«Похожие места» — это то же самое по сути: водопад к водопаду, пещера к
    пещере. Раньше условие было «тот же округ ИЛИ та же категория», и к
    Хаджохской теснине в похожие попадал монастырь — просто потому, что стоит
    в том же округе. Теперь совпадение категории обязательно, а округ только
    поднимает объект выше в списке.

    exclude_ids — то, что уже показано выше блоком «Места рядом»: два блока
    подряд с одними и теми же карточками выглядели как ошибка вёрстки."""
    if not cp.category_id:
        return []
    same_district = case((Checkpoint.district == cp.district, 0), else_=1)
    q = _with_place_relations(select(Checkpoint)).where(
        Checkpoint.id != cp.id,
        Checkpoint.show_as_place == True,
        Checkpoint.category_id == cp.category_id,
    )
    if exclude_ids:
        q = q.where(Checkpoint.id.notin_(exclude_ids))
    rows = db.execute(
        q.order_by(same_district, _POPULARITY_ORDER, Checkpoint.created_at.desc()).limit(limit)
    ).scalars().all()
    return [_place_card_dict(r) for r in rows]


def _similar_routes(db: Session, t: Trail, exclude_ids: set, limit: int = 4) -> list:
    """То же правило для маршрутов: похожий — значит того же типа (пеший к
    пешему, сплав к сплаву), а не «просто из этого же округа»."""
    if not t.category_id:
        return []
    same_district = case((Trail.district == t.district, 0), else_=1)
    q = _with_route_relations(select(Trail)).where(
        Trail.id != t.id, Trail.category_id == t.category_id
    )
    if exclude_ids:
        q = q.where(Trail.id.notin_(exclude_ids))
    rows = db.execute(
        q.order_by(same_district, _POPULARITY_ORDER_TRAIL, Trail.created_at.desc()).limit(limit)
    ).scalars().all()
    return [_route_card_dict(r) for r in rows]


def _routes_for_place(db: Session, cp: Checkpoint, radius_km: float = 12.0, limit: int = 4) -> list:
    """Обратная связь точка → маршрут. Сначала маршрут, частью которого точка
    является, затем маршруты, чьи точки проходят поблизости — чтобы у
    отдельно стоящих мест тоже была связь с маршрутами, а не только наоборот."""
    cards, seen = [], set()

    if cp.trail and cp.trail.is_published:
        card = _route_card_dict(cp.trail)
        card["relation"] = "Место на этом маршруте"
        cards.append(card)
        seen.add(cp.trail.id)

    shp = to_shape(cp.geom)
    point = func.ST_SetSRID(func.ST_MakePoint(shp.x, shp.y), 4326)
    # selectinload, а не joinedload: запрос уже с GROUP BY, и дополнительные
    # колонки из JOIN-а его сломают.
    rows = db.execute(
        select(Trail, func.min(func.ST_DistanceSphere(Checkpoint.geom, point)).label("d"))
        .options(selectinload(Trail.photos), selectinload(Trail.category))
        .join(Checkpoint, Checkpoint.trail_id == Trail.id)
        .where(Checkpoint.id != cp.id, Trail.is_published == True)
        .group_by(Trail.id)
        .having(func.min(func.ST_DistanceSphere(Checkpoint.geom, point)) < radius_km * 1000)
        .order_by("d")
        .limit(limit + len(seen))
    ).all()

    for trail, distance_m in rows:
        if trail.id in seen:
            continue
        card = _route_card_dict(trail)
        card["relation"] = f"Проходит в {distance_m / 1000:.1f} км отсюда"
        cards.append(card)
        seen.add(trail.id)

    return cards[:limit]


# ─────────────────────────────────────────────
#  Лайк «Пригодилось» — анонимный счётчик без аккаунтов
# ─────────────────────────────────────────────

VISITOR_COOKIE = "vid"
_LIKE_SUBJECT_TYPES = {"checkpoint", "trail", "scenario"}

# Троттлинг по IP в памяти процесса — не рассчитан на несколько инстансов за
# балансировщиком, но для личного гид-сайта с одним воркером этого достаточно
# как страховка от скрипта, а не как криптографическая защита.
_LIKE_RATE_LIMIT: dict[str, list[float]] = {}
_LIKE_RATE_WINDOW_S = 60
_LIKE_RATE_MAX = 20


def _rate_limit_ok(ip: str) -> bool:
    now = time.monotonic()
    hits = [t for t in _LIKE_RATE_LIMIT.get(ip, []) if now - t < _LIKE_RATE_WINDOW_S]
    hits.append(now)
    _LIKE_RATE_LIMIT[ip] = hits
    return len(hits) <= _LIKE_RATE_MAX


def _get_visitor_id(request: Request) -> Optional[str]:
    return request.cookies.get(VISITOR_COOKIE)


def _like_count(db: Session, subject_type: str, subject_id: int) -> int:
    return db.execute(
        select(func.count()).select_from(Like).where(
            Like.subject_type == subject_type, Like.subject_id == subject_id
        )
    ).scalar() or 0


def _like_info(db: Session, request: Request, subject_type: str, subject_id: int) -> dict:
    voter_id = _get_visitor_id(request)
    liked = False
    if voter_id:
        liked = db.execute(
            select(Like.id).where(
                Like.subject_type == subject_type,
                Like.subject_id == subject_id,
                Like.voter_id == voter_id,
            )
        ).first() is not None
    return {"count": _like_count(db, subject_type, subject_id), "liked": liked}


def _like_counts_map(db: Session, subject_type: str, ids: list) -> dict:
    """Батч-версия _like_count — одним запросом для списка карточек (главная),
    вместо запроса на каждую карточку по отдельности."""
    if not ids:
        return {}
    rows = db.execute(
        select(Like.subject_id, func.count()).where(
            Like.subject_type == subject_type, Like.subject_id.in_(ids)
        ).group_by(Like.subject_id)
    ).all()
    return {subject_id: count for subject_id, count in rows}


@router.post("/api/likes/{subject_type}/{subject_id}")
def toggle_like(subject_type: str, subject_id: int, request: Request, response: Response, db: Session = Depends(get_db)):
    if subject_type not in _LIKE_SUBJECT_TYPES:
        raise HTTPException(404, "Неизвестный тип")

    ip = request.client.host if request.client else "unknown"
    if not _rate_limit_ok(ip):
        raise HTTPException(429, "Слишком много запросов, попробуйте чуть позже")

    voter_id = _get_visitor_id(request)
    if not voter_id:
        voter_id = uuid.uuid4().hex
        # Год — не сессия браузера: возвращаясь через неделю, тот же лайк не
        # должен засчитаться второй раз.
        response.set_cookie(VISITOR_COOKIE, voter_id, max_age=365 * 24 * 3600, httponly=True, samesite="lax")

    existing = db.execute(
        select(Like).where(
            Like.subject_type == subject_type,
            Like.subject_id == subject_id,
            Like.voter_id == voter_id,
        )
    ).scalars().first()

    if existing:
        db.delete(existing)
        db.commit()
        liked = False
    else:
        db.add(Like(subject_type=subject_type, subject_id=subject_id, voter_id=voter_id))
        db.commit()
        liked = True

    return {"liked": liked, "count": _like_count(db, subject_type, subject_id)}


# ─────────────────────────────────────────────
#  Сериализация в карточки / детальные страницы
# ─────────────────────────────────────────────

def _place_card_dict(cp: Checkpoint) -> dict:
    return {
        "id": cp.id,
        "url": place_url(cp),
        "name": cp.name,
        "excerpt": _excerpt(cp.description),
        "cover": _thumb_of(cp.photos),
        "cover_style": _focus_of(cp.photos),
        "popularity": cp.popularity,
        "district_label": _DISTRICT_LABELS.get(cp.district),
        "category": _category_lite(cp.category),
        "is_paid": cp.is_paid,
        "price_label": _price_label(cp.is_paid, cp.price_note),
        "kid_friendly": cp.kid_friendly,
    }


def _route_card_dict(t: Trail) -> dict:
    return {
        "id": t.id,
        "url": route_url(t),
        "name": t.name,
        "excerpt": _excerpt(t.description),
        "cover": _thumb_of(t.photos),
        "cover_style": _focus_of(t.photos),
        "popularity": t.popularity,
        "district_label": _DISTRICT_LABELS.get(t.district),
        "category": _category_lite(t.category),
        "is_paid": t.is_paid,
        "price_label": _price_label(t.is_paid, t.price_note),
        "difficulty_label": DIFFICULTY_LABELS.get(t.difficulty, t.difficulty),
        "duration_label": _duration_label(t.duration_minutes),
    }


def _article_card_dict(a: Article) -> dict:
    return {
        "id": a.id,
        "url": f"/stati/{a.slug}",
        "title": a.title,
        "excerpt": a.excerpt,
        "cover": a.cover_thumb_url or a.cover_url,
        "cover_style": _crop_style(a.cover_focus),
        "district_label": _DISTRICT_LABELS.get(a.district),
    }


def _related_articles(db: Session, current: Article, limit: int = 3) -> list:
    """«Читали также» — автоматический подбор без ручных связей: очки за
    совпадение округа и за общие места/маршруты, вынесенные в статью через
    featured_*. При малом числе статей (сейчас) выборка почти всегда полная,
    но правило не завязано на объём контента и останется рабочим, когда
    статей станет намного больше."""
    others = db.execute(
        select(Article).where(Article.is_published == True, Article.id != current.id)
    ).scalars().all()
    if not others:
        return []

    own_places = set(current.featured_checkpoint_ids or [])
    own_trails = set(current.featured_trail_ids or [])

    def score(a: Article) -> tuple:
        s = 0
        if current.district and a.district == current.district:
            s += 2
        s += len(own_places & set(a.featured_checkpoint_ids or []))
        s += len(own_trails & set(a.featured_trail_ids or []))
        return (s, a.created_at or a.id)

    ranked = sorted(others, key=score, reverse=True)
    return [_article_card_dict(a) for a in ranked[:limit]]


def _fact_price_label(place_id: int, name: str = "") -> Optional[str]:
    return trip_facts.price_label(trip_facts.block_for(place_id), name)


def _place_detail_dict(db: Session, cp: Checkpoint) -> dict:
    # Тот же редактор, что у статьи (см. descEditorHtml в admin.js), даёт те
    # же вставки — коллаж, лид-магнит, набор вопросов. Раньше здесь разворачивался
    # только «Что учесть», поэтому коллаж на странице места оставался просто
    # набором подряд идущих <img> вместо галереи, а магнит/вопросы — сырым
    # <div data-...> без разметки.
    description_html = _render_article_gallery(_rich_text_html(cp.description))
    description_html, _faq = _render_embeds(db, description_html)
    description_html = _with_responsive_images(description_html)
    return {
        "id": cp.id,
        "name": cp.name,
        "excerpt": _excerpt(cp.description, 200),
        "description_html": description_html,
        "cover": _cover_of(cp.photos),
        "cover_style": _focus_of(cp.photos),
        "photos": [p.url for p in cp.photos],
        "gallery": _gallery_of(cp.photos),
        "district_label": _DISTRICT_LABELS.get(cp.district),
        "category": _category_lite(cp.category),
        "difficulty_label": DIFFICULTY_LABELS.get(cp.difficulty, cp.difficulty),
        "difficulty_info": _difficulty_info(cp.difficulty, _difficulty_levels(db)),
        "season_label": SEASON_LABELS.get(cp.seasonality, cp.seasonality),
        "access_label": ACCESS_LABELS.get(cp.access_type, cp.access_type),
        "is_paid": cp.is_paid,
        # Если цена проверена в «Коротко для поездки», в спецификации та же
        # цифра — иначе справа «уточняем», а слева «500 ₽».
        "price_label": _fact_price_label(cp.id, cp.name) or _price_label(cp.is_paid, cp.price_note),
        "kid_friendly": cp.kid_friendly,
        "equipment_tags": cp.equipment_tags or [],
        "yandex_url": _yandex_point_url(cp),
        "weather_url": _weather_url(to_shape(cp.geom).y, to_shape(cp.geom).x),
        "trail": {"name": cp.trail.name, "url": route_url(cp.trail)} if cp.trail else None,
        "district_url": f"/okrugi/{cp.district}" if cp.district in _DISTRICT_LABELS else None,
        "updated_label": _updated_label(cp.checked_at),
        # Title и description: ручная правка из админки, иначе из проверенных
        # фактов «Коротко для поездки» (site_app/trip_facts.py), иначе —
        # общее правило и начало описания.
        "seo_title": trip_facts.title(trip_facts.block_for(cp.id), cp.name, cp.district),
        "seo_description": trip_facts.description(trip_facts.block_for(cp.id), cp.name) or _excerpt(cp.description, 200) or cp.name,
        "lat": to_shape(cp.geom).y,
        "lon": to_shape(cp.geom).x,
    }


def _route_detail_dict(db: Session, t: Trail) -> dict:
    ordered_cps = sorted(t.checkpoints, key=lambda c: c.order_index)
    # Погода привязана к финальной точке маршрута — по ней ориентируются,
    # когда планируют выезд, а не по стартовой (та обычно у посёлка/парковки).
    weather_url = None
    if ordered_cps:
        shp = to_shape(ordered_cps[-1].geom)
        weather_url = _weather_url(shp.y, shp.x)
    description_html = _render_article_gallery(_rich_text_html(t.description))
    description_html, _faq = _render_embeds(db, description_html)
    description_html = _with_responsive_images(description_html)
    return {
        "id": t.id,
        "name": t.name,
        "excerpt": _excerpt(t.description, 200),
        "description_html": description_html,
        "cover": _cover_of(t.photos),
        "cover_style": _focus_of(t.photos),
        "gallery": _gallery_of(t.photos),
        "district_label": _DISTRICT_LABELS.get(t.district),
        "category": _category_lite(t.category),
        "difficulty_label": DIFFICULTY_LABELS.get(t.difficulty, t.difficulty),
        "difficulty_info": _difficulty_info(t.difficulty, _difficulty_levels(db)),
        "duration_label": _duration_label(t.duration_minutes),
        "season_label": SEASON_LABELS.get(t.seasonality, t.seasonality),
        "access_label": ACCESS_LABELS.get(t.access_type, t.access_type),
        "is_paid": t.is_paid,
        "price_label": _price_label(t.is_paid, t.price_note),
        "kid_friendly": t.kid_friendly,
        "equipment_tags": t.equipment_tags or [],
        "yandex_url": _yandex_route_url(t),
        "weather_url": weather_url,
        "gpx_url": f"{route_url(t)}/track.gpx" if t.segments else None,
        "district_url": f"/okrugi/{t.district}" if t.district in _DISTRICT_LABELS else None,
        "updated_label": _updated_label(t.checked_at),
        # Пусто — заголовок и description собирает шаблон, как раньше.
        # Словаря title для маршрутов в seo.py нет.
        "seo_title": _manual_seo(t.seo_title),
        "seo_description": _manual_seo(t.seo_description),
        "checkpoints": [
            {
                "name": cp.name,
                # Ссылка только у точек, выделенных в самостоятельные места —
                # у остальных страницы нет, ведут в 404.
                "id": cp.id,
                "url": place_url(cp) if cp.show_as_place else None,
                "category_name": cp.category.name if cp.category else None,
            }
            for cp in ordered_cps
        ],
    }


# ─────────────────────────────────────────────
#  Общий контекст рендера
# ─────────────────────────────────────────────

_FOOTER_CACHE: dict = {"value": None, "at": 0.0}
_FOOTER_TTL_S = 120

# Пункты меню. catalog — ключ счётчика из _public_counts.
# Пустой каталог в меню не обещаем: пункт возвращается, когда появляется
# хотя бы одна публичная карточка. Подбор, демо, вопросы и клуб — не каталоги.
_NAV_ITEMS = (
    {"id": "places", "href": "/mesta", "catalog": "places", "menus": ("desktop", "mobile")},
    {"id": "routes", "href": "/marshruty", "catalog": "trails", "menus": ("desktop", "mobile")},
    {"id": "leisure", "href": "/dosug", "catalog": "leisure", "menus": ("desktop", "mobile")},
    {"id": "podbor", "href": "/podbor", "catalog": None, "menus": ("desktop", "mobile")},
    {"id": "scenarios", "href": "/kuda", "catalog": "scenarios", "menus": ("desktop", "mobile")},
    {"id": "districts", "href": "/okrugi", "catalog": "districts", "menus": ("desktop", "mobile")},
    {"id": "articles", "href": "/stati", "catalog": "articles", "menus": ("desktop", "mobile")},
    {"id": "demo", "href": "/demo-domiki", "catalog": None, "menus": ("desktop", "mobile")},
    {"id": "faq", "href": "/voprosy", "catalog": None, "menus": ("mobile",)},
    {"id": "club", "href": "/klub", "catalog": None, "menus": ("mobile",)},
)


def nav_for(menu: str, counts: dict) -> list[dict]:
    """Пункты одного меню. Раздел с нулём публичных карточек пропускается."""
    items = []
    for item in _NAV_ITEMS:
        if menu not in item["menus"]:
            continue
        catalog = item["catalog"]
        if catalog and int(counts.get(catalog) or 0) <= 0:
            continue
        items.append(item)
    return items


def _public_counts(db: Session) -> dict:
    """Счётчики публичных карточек. Подвал и меню читают их на каждой
    странице, а меняются они редко — один запрос и короткий кэш.
    Сброс вместе с главной: любая правка в админке вызывает invalidate_home_cache."""
    now = time.monotonic()
    if _FOOTER_CACHE["value"] is not None and now - _FOOTER_CACHE["at"] < _FOOTER_TTL_S:
        return _FOOTER_CACHE["value"]

    places_q = select(func.count()).select_from(Checkpoint) \
        .where(Checkpoint.show_as_place == True, Checkpoint.is_published == True).scalar_subquery()
    trails_q = select(func.count()).select_from(Trail).where(Trail.is_published == True).scalar_subquery()
    leisure_q = select(func.count()).select_from(LeisureOffer).where(
        LeisureOffer.is_published == True, LeisureOffer.status == "approved",
    ).scalar_subquery()
    articles_q = select(func.count()).select_from(Article).where(Article.is_published == True).scalar_subquery()
    scenarios_q = select(func.count()).select_from(Scenario).where(Scenario.is_published == True).scalar_subquery()
    districts_q = select(func.count()).select_from(District).where(District.is_published == True).scalar_subquery()
    places, trails, leisure, articles, scenarios, districts = db.execute(
        select(places_q, trails_q, leisure_q, articles_q, scenarios_q, districts_q)
    ).one()
    _FOOTER_CACHE["value"] = {
        "places": places or 0,
        "trails": trails or 0,
        "leisure": leisure or 0,
        "articles": articles or 0,
        "scenarios": scenarios or 0,
        "districts": districts or 0,
    }
    _FOOTER_CACHE["at"] = now
    return _FOOTER_CACHE["value"]


def _footer_stats(db: Session) -> dict:
    """Счётчик в подвале: места и маршруты."""
    counts = _public_counts(db)
    return {"places": counts["places"], "trails": counts["trails"]}


_CLUB_URL_CACHE: dict = {"value": None, "at": 0.0}


def _club_url(db: Session) -> str:
    """Адрес клуба для кнопок «Открыть клуб» — они стоят на каждой странице
    (_club_cta.html), поэтому источник у них должен быть один: то, что задано
    в админке. Пока ссылку туда не завели, возвращаем зашитую CLUB_URL, как
    было раньше. Кэшируем на общий TTL — иначе это лишний запрос на каждый
    просмотр любой страницы сайта."""
    now = time.monotonic()
    if _CLUB_URL_CACHE["value"] is not None and now - _CLUB_URL_CACHE["at"] < _FOOTER_TTL_S:
        return _CLUB_URL_CACHE["value"]
    stored = db.execute(select(SitePage.max_url).where(SitePage.slug == "club")).scalar()
    _CLUB_URL_CACHE["value"] = stored or CLUB_URL
    _CLUB_URL_CACHE["at"] = now
    return _CLUB_URL_CACHE["value"]


_DISTRICT_CACHE: dict = {"value": None, "at": 0.0}
# Подписи округов для карточек: _place_card_dict и соседи вызываются без
# сессии, поэтому берут готовый словарь, а не ходят в базу сами.
_DISTRICT_LABELS: dict = {k: seo.district_display(k, v) for k, v in DISTRICTS.items()}


def _districts(db: Session) -> list:
    """Округа из админки. Нужны и в карточках (подпись округа), и в фильтрах,
    и на самих страницах округов — читаем одним запросом и держим в памяти,
    сбрасывая вместе с главной при любой правке."""
    now = time.monotonic()
    if _DISTRICT_CACHE["value"] is not None and now - _DISTRICT_CACHE["at"] < 300:
        return _DISTRICT_CACHE["value"]
    rows = db.execute(select(District).order_by(District.order_index, District.id)).scalars().all()
    _DISTRICT_CACHE["value"] = [
        {
            "slug": d.slug, "label": (label := seo.district_display(d.slug, d.name)),
            "heading": seo.district_look(label),
            "lead": d.lead or "", "facts": d.facts or [],
            "cover": d.cover_url, "cover_thumb": d.cover_thumb_url or d.cover_url,
            "cover_style": _crop_style(d.cover_focus),
            "published": d.is_published,
            # Title: поле админки, затем словарь. Description: поле, затем вступление в шаблоне.
            "seo_title": _manual_seo(d.seo_title) or seo.DISTRICT_TITLES.get(d.slug),
            "seo_description": _manual_seo(d.seo_description),
        }
        for d in rows
    ]
    _DISTRICT_CACHE["at"] = now
    _DISTRICT_LABELS.clear()
    _DISTRICT_LABELS.update({d["slug"]: d["label"] for d in _DISTRICT_CACHE["value"]})
    return _DISTRICT_CACHE["value"]


def _district_labels(db: Session) -> dict:
    """slug → название, в том же виде, в каком раньше лежал словарь DISTRICTS."""
    _districts(db)
    return dict(_DISTRICT_LABELS)


_DIFFICULTY_CACHE: dict = {"value": None, "at": 0.0}


def _difficulty_levels(db: Session) -> dict:
    """Шкала сложности из админки в том же виде, в каком её ждёт шаблон:
    код → {dots, title, text, color}. Меняется раз в год, а читается на каждой
    странице места и маршрута — держим в памяти, сбрасывается вместе с главной
    при любой правке в админке."""
    now = time.monotonic()
    if _DIFFICULTY_CACHE["value"] is not None and now - _DIFFICULTY_CACHE["at"] < 300:
        return _DIFFICULTY_CACHE["value"]
    rows = db.execute(select(DifficultyLevel).order_by(DifficultyLevel.order_index)).scalars().all()
    value = {d.code: {"dots": d.dots, "title": d.title, "text": d.text, "color": d.color} for d in rows}
    _DIFFICULTY_CACHE["value"] = value or DIFFICULTY_INFO
    _DIFFICULTY_CACHE["at"] = now
    return _DIFFICULTY_CACHE["value"]


def _ctx(request: Request, db: Session, **extra) -> dict:
    counts = _public_counts(db)
    base = {
        "request": request,
        "footer_stats": {"places": counts["places"], "trails": counts["trails"]},
        "nav_main": nav_for("desktop", counts),
        "nav_mobile": nav_for("mobile", counts),
        "districts": _district_labels(db),
        "site_url": SITE_URL,
        "canonical_url": SITE_URL + request.url.path,
        "yandex_metrika_id": YANDEX_METRIKA_ID,
        "club_url": _club_url(db),
        "difficulty_levels": _difficulty_levels(db),
        "difficulty_intro": _site_page(db, "difficulty"),
        "asset_version": ASSET_VERSION,
        "media_origin": MEDIA_ORIGIN,
    }
    base.update(extra)
    return base


# ─────────────────────────────────────────────
#  Случайное место/маршрут — взвешенный рандом
# ─────────────────────────────────────────────

def _pick_highlight(db: Session) -> dict:
    """Для жеребьёвки достаточно id и популярности — тянуть все объекты
    целиком (с описаниями и фото) ради одной карточки незачем. Полностью
    читаем только выпавший."""
    place_rows = db.execute(
        select(Checkpoint.id, Checkpoint.popularity)
        .where(Checkpoint.show_as_place == True, Checkpoint.is_published == True)
    ).all()
    trail_rows = db.execute(select(Trail.id, Trail.popularity).where(Trail.is_published == True)).all()
    pool = [("place", r) for r in place_rows] + [("route", r) for r in trail_rows]

    if not pool:
        return {
            "name": "Пока пусто",
            "excerpt": "Добавьте места или маршруты в админке — здесь появится случайная подборка.",
            "cover": None,
            "tag_label": "Скоро",
            "url": "/",
        }

    weights = [POPULARITY_WEIGHT.get(row.popularity, 6) for _, row in pool]
    kind, row = random.choices(pool, weights=weights, k=1)[0]

    if kind == "place":
        cp = db.execute(
            _with_place_relations(select(Checkpoint)).where(Checkpoint.id == row.id)
        ).scalars().first()
        d = _place_card_dict(cp)
        d["tag_label"] = "Случайное место"
    else:
        t = db.execute(
            _with_route_relations(select(Trail)).where(Trail.id == row.id)
        ).scalars().first()
        d = _route_card_dict(t)
        d["tag_label"] = "Случайный маршрут"
    return d


@router.get("/api/site/random")
def api_random(db: Session = Depends(get_db)):
    return _pick_highlight(db)


@router.get("/naugad")
def naugad(db: Session = Depends(get_db)):
    """«Ткнуть наугад» — сразу перекидывает на случайное место или маршрут.
    Раньше жеребьёвка занимала половину первого экрана колодой карточек, но
    гостю, который ещё ничего не смотрел, случайность не помогает выбрать;
    теперь это обычная ссылка рядом с «Куда вы едете?», и работает она без JS.
    Ответ не кэшируем — иначе все переходы за минуту приведут в одно место."""
    target = _pick_highlight(db).get("url") or "/mesta"
    return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})


@router.get("/api/site/favorites")
def api_favorites(items: str = "", db: Session = Depends(get_db)):
    """Избранное живёт только в localStorage браузера — сервер лишь
    досдаёт карточки по списку "place:24,route:8" для рендера на главной."""
    place_ids, route_ids = [], []
    for token in items.split(","):
        kind, _, raw_id = token.strip().partition(":")
        if not raw_id.isdigit():
            continue
        if kind == "place":
            place_ids.append(int(raw_id))
        elif kind == "route":
            route_ids.append(int(raw_id))

    places_by_id = {
        cp.id: cp
        for cp in db.execute(
            _with_place_relations(select(Checkpoint)).where(Checkpoint.id.in_(place_ids), Checkpoint.show_as_place == True)
        ).scalars().all()
    } if place_ids else {}
    routes_by_id = {
        t.id: t for t in db.execute(_with_route_relations(select(Trail)).where(Trail.id.in_(route_ids))).scalars().all()
    } if route_ids else {}

    result = []
    for pid in place_ids:
        if pid in places_by_id:
            card = _place_card_dict(places_by_id[pid])
            card["kind"] = "place"
            result.append(card)
    for tid in route_ids:
        if tid in routes_by_id:
            card = _route_card_dict(routes_by_id[tid])
            card["kind"] = "route"
            result.append(card)
    return result


# ─────────────────────────────────────────────
#  Главная
# ─────────────────────────────────────────────

# Главная — единственная страница, которая собирается из 15 запросов к базе, и
# при этом одинакова для всех: избранное подгружает браузер, лайки показаны
# общим счётчиком, личного в разметке нет. Под наплывом из канала это 15 × N
# обращений к удалённой базе ради одного и того же HTML — держим готовый ответ
# минуту. Любая правка в админке сбрасывает кэш сразу (см. _cache_policy
# в app/main.py: он зовёт invalidate_home_cache на каждый не-GET запрос),
# так что «поправил и не вижу» не случится.
_HOME_CACHE: dict = {"body": None, "at": 0.0}
_HOME_TTL_S = 60


def invalidate_home_cache() -> None:
    _HOME_CACHE["body"] = None
    _FOOTER_CACHE["value"] = None
    _DIFFICULTY_CACHE["value"] = None
    _DISTRICT_CACHE["value"] = None
    _CLUB_URL_CACHE["value"] = None
    _MENTIONS_CACHE["value"] = None
    site_urls.invalidate()
    invalidate_podbor_cache()
    # Тексты из админки «Тексты сайта»: правка видна со следующего запроса.
    trip_facts.invalidate()
    site_texts.invalidate()
    travel_notices.invalidate()


def _seasonal_block(db: Session) -> Optional[dict]:
    """«Сейчас в Адыгее: зима» — 3–4 карточки по сезону (site_app/seo.py).
    Обложку и заголовок берём у самой страницы; неопубликованные пропускаем,
    чтобы блок не вёл в 404."""
    cfg = seo.seasonal_for()
    if not cfg:
        return None
    cards = []
    for item in cfg["items"]:
        url = item["url"]
        cover = None
        if url.startswith("/stati/"):
            a = db.execute(select(Article).where(
                Article.slug == url.split("/")[-1], Article.is_published == True)).scalars().first()
            if not a:
                continue
            cover = a.cover_thumb_url or a.cover_url
            style = _crop_style(a.cover_focus)
        elif url.startswith("/kuda/"):
            sc = db.execute(select(Scenario).where(
                Scenario.slug == url.split("/")[-1], Scenario.is_published == True)).scalars().first()
            if not sc:
                continue
            cover = sc.tile_cover_thumb_url or sc.cover_thumb_url or sc.cover_url
            style = _crop_style(sc.tile_cover_focus or sc.cover_focus)
        else:
            style = ""
        if item.get("cover"):
            cover, style = item["cover"], ""
        cards.append(dict(item, cover=cover, cover_style=style))
    if len(cards) < 2:
        return None
    return dict(cfg, items=cards[:4], place_links=_place_links(db, cfg.get("places", [])))


@router.get("/")
def home(request: Request, db: Session = Depends(get_db)):
    cached = _HOME_CACHE["body"]
    if cached is not None and time.monotonic() - _HOME_CACHE["at"] < _HOME_TTL_S:
        return Response(cached, media_type="text/html; charset=utf-8")

    highlight = _pick_highlight(db)
    # Тот же расчёт, что у мест и маршрутов: пять карточек плюс плитка «ещё N».
    articles_total = db.execute(
        select(func.count()).select_from(Article).where(Article.is_published == True)
    ).scalar() or 0
    articles = [
        _article_card_dict(a)
        for a in db.execute(
            select(Article).where(Article.is_published == True).order_by(Article.created_at.desc()).limit(5)
        ).scalars().all()
    ]
    # В ряду три карточки, а сетка должна закрыться ровно двумя рядами. У мест
    # две последние клетки заняты «Ткнуть наугад» и «ещё N», поэтому самих мест
    # берём четыре — у маршрутов и статей плитка одна, там по-прежнему пять.
    place_rows = db.execute(
        _with_place_relations(select(Checkpoint)).where(Checkpoint.show_as_place == True)
        .order_by(_POPULARITY_ORDER, Checkpoint.created_at.desc()).limit(4)
    ).scalars().all()
    places = [_place_card_dict(cp) for cp in place_rows]
    place_likes = _like_counts_map(db, "checkpoint", [cp.id for cp in place_rows])
    for p in places:
        if place_likes.get(p["id"]):
            p["likes_label"] = _likes_label(place_likes[p["id"]])

    route_rows = db.execute(
        _with_route_relations(select(Trail)).order_by(_POPULARITY_ORDER_TRAIL, Trail.created_at.desc()).limit(5)
    ).scalars().all()
    routes = [_route_card_dict(t) for t in route_rows]
    route_likes = _like_counts_map(db, "trail", [t.id for t in route_rows])
    for r in routes:
        if route_likes.get(r["id"]):
            r["likes_label"] = _likes_label(route_likes[r["id"]])

    stats = _footer_stats(db)
    places_remaining = max(stats["places"] - len(places), 0)
    routes_remaining = max(stats["trails"] - len(routes), 0)
    articles_remaining = max(articles_total - len(articles), 0)
    places_remaining_word = _ru_plural(places_remaining, "место", "места", "мест")
    routes_remaining_word = _ru_plural(routes_remaining, "маршрут", "маршрута", "маршрутов")
    articles_remaining_word = _ru_plural(articles_remaining, "статью", "статьи", "статей")

    doors = _scenario_doors(db)
    wizard_categories = db.execute(
        select(Category).where(Category.is_public == True, Category.type.in_(["checkpoint", "both"]))
    ).scalars().all()
    response = templates.TemplateResponse(
        "home.html",
        _ctx(
            request, db, active_nav="home", highlight=highlight, articles=articles, places=places, routes=routes,
            places_remaining=places_remaining, places_remaining_word=places_remaining_word,
            routes_remaining=routes_remaining, routes_remaining_word=routes_remaining_word,
            articles_remaining=articles_remaining, articles_remaining_word=articles_remaining_word,
            wizard_categories=wizard_categories, doors=doors, page=_site_page(db, "home"),
            seasonal=_seasonal_block(db),
        ),
    )
    _HOME_CACHE["body"] = response.body
    _HOME_CACHE["at"] = time.monotonic()
    return response


@router.get("/podbor")
def podbor_page(request: Request, db: Session = Depends(get_db), src: str = "", season: str = ""):
    """Подбор маршрута. Каталог собирается из опубликованных мест и маршрутов."""
    items = catalog_items(db)
    known_src = src if src in ("home_widget", "direct", "max", "bot_max", "bot_tg") else "direct"
    known_season = season if season in ("winter", "summer", "any") else ""
    packed = load_copy()
    boot = {
        "items": items,
        "copy": packed.get("copy") or {},
        "refine": packed.get("refine") or [],
        "src": known_src if (src or known_season) else "direct",
        "season": known_season,
        "fresh": bool(src or known_season),
        # Клуб в MAX — для блока «уточните детали» между днями плана.
        "club": _club_url(db),
    }
    return templates.TemplateResponse(
        "podbor.html",
        _ctx(
            request, db, active_nav="podbor",
            boot_json=script_json(boot),
            holiday=travel_notices.current_notice("podbor"),
            n_places=sum(1 for item in items if item["type"] == "place"),
            n_routes=sum(1 for item in items if item["type"] == "route"),
        ),
    )


# ─────────────────────────────────────────────
#  Адреса страниц: слаг канонический, id и прежние слаги — 301
# ─────────────────────────────────────────────

_KIND_MODEL = {"place": Checkpoint, "route": Trail, "article": Article, "trip": AuthorTrip}
_KIND_PREFIX = {"place": "/mesta", "route": "/marshruty", "article": "/stati", "trip": "/poezdki"}


def _visible(kind: str, obj) -> bool:
    if obj is None or not obj.is_published:
        return False
    return obj.show_as_place if kind == "place" else True


def _redirect_301(request: Request, path: str) -> RedirectResponse:
    q = request.url.query
    return RedirectResponse(path + (f"?{q}" if q else ""), status_code=301)


def _resolve_page(db: Session, request: Request, kind: str, key: str, suffix: str = ""):
    """(id, None) — страница по каноническому слагу; (None, redirect) — 301 на
    текущий адрес: /mesta/<id>, старый слаг из slug_redirects, слаг в другом
    регистре. Скрытые и несуществующие — 404. Ссылки на /mesta/<id> работают
    вечно и у новых карточек: слаг появляется у записи сразу при создании."""
    model = _KIND_MODEL[kind]
    prefix = _KIND_PREFIX[kind]

    def go(obj):
        if not _visible(kind, obj):
            raise HTTPException(404, "Страница не найдена")
        if not obj.slug:  # запись без слага (до миграции) — отдаём по id
            return obj.id, None
        return None, _redirect_301(request, f"{prefix}/{obj.slug}{suffix}")

    if len(key) <= 120:
        obj = db.execute(select(model).where(model.slug == key)).scalars().first()
        if obj is not None:
            if not _visible(kind, obj):
                raise HTTPException(404, "Страница не найдена")
            return obj.id, None
    if key.isdigit() and len(key) <= 9:
        obj = db.get(model, int(key))
        if obj is not None and obj.slug is None and _visible(kind, obj):
            return obj.id, None
        # Точка маршрута без своей страницы (старые ссылки вида /mesta/96) —
        # на её строку в списке точек на странице маршрута.
        if kind == "place" and obj is not None and not obj.show_as_place and obj.is_published \
                and obj.trail is not None and obj.trail.is_published:
            return None, RedirectResponse(f"{route_url(obj.trail)}#stop-{obj.id}", status_code=301)
        return go(obj)
    low = key.lower().strip("-")
    if low != key and len(low) <= 120:
        obj = db.execute(select(model).where(model.slug == low)).scalars().first()
        if obj is not None:
            return go(obj)
    old = db.execute(
        select(SlugRedirect.entity_id).where(SlugRedirect.kind == kind, SlugRedirect.old_slug.in_({key, low}))
    ).scalars().first()
    if old is not None:
        return go(db.get(model, old))
    raise HTTPException(404, "Страница не найдена")


# ─────────────────────────────────────────────
#  Места
# ─────────────────────────────────────────────

@router.get("/mesta")
def places_list(
    request: Request,
    type: Optional[str] = None,
    district: Optional[str] = None,
    paid: Optional[str] = None,
    kid: Optional[str] = None,
    db: Session = Depends(get_db),
):
    q = _with_place_relations(select(Checkpoint)).where(Checkpoint.show_as_place == True)
    if type and type.isdigit():
        q = q.where(Checkpoint.category_id == int(type))
    if district:
        q = q.where(Checkpoint.district == district)
    # NULL не входит ни в «бесплатные», ни в «платные»: непроверенная
    # стоимость не должна всплывать в фильтре как бесплатная.
    if paid == "0":
        q = q.where(Checkpoint.is_paid.is_(False))
    elif paid == "1":
        q = q.where(Checkpoint.is_paid.is_(True))
    if kid == "1":
        q = q.where(Checkpoint.kid_friendly == True)
    q = q.order_by(_POPULARITY_ORDER, Checkpoint.created_at.desc())

    places = [_place_card_dict(cp) for cp in db.execute(q).scalars().all()]
    categories = db.execute(
        select(Category).where(Category.is_public == True, Category.type.in_(["checkpoint", "both"]))
    ).scalars().all()

    selected = {"type": type or "", "district": district or "", "paid": paid or "", "kid": kid or ""}
    return templates.TemplateResponse(
        "places_list.html",
        _ctx(request, db, active_nav="places", places=places, categories=categories, selected=selected),
    )


@router.get("/mesta/{key}")
def place_detail(request: Request, key: str, db: Session = Depends(get_db)):
    place_id, redirect = _resolve_page(db, request, "place", key)
    if redirect:
        return redirect
    # Забираем место сразу с фото, категорией и маршрутом (вместе с его фото и
    # категорией) — иначе каждое из этих полей уходит отдельным запросом.
    cp = db.execute(
        _with_place_relations(select(Checkpoint))
        .options(
            joinedload(Checkpoint.trail).selectinload(Trail.photos),
            joinedload(Checkpoint.trail).joinedload(Trail.category),
        )
        .where(Checkpoint.id == place_id)
    ).scalars().first()
    # Промежуточная точка маршрута — не самостоятельное место, своей страницы
    # у неё нет (иначе в индекс попадут пустышки вроде «развилка у ручья»).
    if not cp or not cp.show_as_place:
        raise HTTPException(404, "Место не найдено")

    place = _place_detail_dict(db, cp)

    # Порядок важен: сначала считаем «рядом», потом исключаем эти карточки из
    # «похожих» — иначе оба блока показывают одно и то же.
    shp = to_shape(cp.geom)
    nearby = [p for p in _nearby_places(db, shp.y, shp.x, exclude_id=cp.id, limit=5) if p["id"] != cp.id][:4]
    related_routes = _routes_for_place(db, cp)
    similar = _similar_places(db, cp, {p["id"] for p in nearby} | {cp.id})

    crumbs = [("Места", "/mesta")]
    if place["district_url"]:
        crumbs.append((place["district_label"], place["district_url"]))
    crumbs.append((place["name"], place_url(cp)))
    faq = _auto_faq(db, f"mesta-{cp.id}")
    block = trip_facts.block_for(cp.id)
    return templates.TemplateResponse(
        "place_detail.html",
        _ctx(
            request, db, active_nav="places", place=place, similar=similar, nearby=nearby,
            related_routes=related_routes,
            faq=faq, faq_items=_faq_items_html(faq["items"]), faq_ld=_faq_ld(faq["items"]),
            breadcrumbs_ld=seo.breadcrumbs_ld(SITE_URL, crumbs),
            mentioned_in=_mentioned_in(db, "mesta", cp.id),
            practical=_place_practical(db, cp, block),
            practical_heading=trip_facts.heading(block, cp.name),
            practical_checked=trip_facts.checked(block),
            place_ld=seo.place_ld(
                cp.id, name=place["name"], url=SITE_URL + place_url(cp),
                description=place["seo_description"], images=place["photos"],
                lat=place["lat"], lon=place["lon"], is_paid=place["is_paid"],
                facts=trip_facts.facts(block, cp.name), checked=trip_facts.checked(block),
            ),
            like=_like_info(db, request, "checkpoint", cp.id),
        ),
    )


# ─────────────────────────────────────────────
#  Маршруты
# ─────────────────────────────────────────────

@router.get("/marshruty")
def routes_list(
    request: Request,
    type: Optional[str] = None,
    district: Optional[str] = None,
    difficulty: Optional[str] = None,
    kid: Optional[str] = None,
    db: Session = Depends(get_db),
):
    q = _with_route_relations(select(Trail))
    if type and type.isdigit():
        q = q.where(Trail.category_id == int(type))
    if district:
        q = q.where(Trail.district == district)
    if difficulty:
        q = q.where(Trail.difficulty == difficulty)
    if kid == "1":
        q = q.where(Trail.kid_friendly == True)
    q = q.order_by(_POPULARITY_ORDER_TRAIL, Trail.created_at.desc())

    routes = [_route_card_dict(t) for t in db.execute(q).scalars().all()]
    categories = db.execute(
        select(Category).where(Category.is_public == True, Category.type.in_(["trail", "both"]))
    ).scalars().all()

    selected = {"type": type or "", "district": district or "", "difficulty": difficulty or "", "kid": kid or ""}
    return templates.TemplateResponse(
        "routes_list.html",
        _ctx(request, db, active_nav="routes", routes=routes, categories=categories, selected=selected),
    )


@router.get("/marshruty/{key}")
def route_detail(request: Request, key: str, db: Session = Depends(get_db)):
    route_id, redirect = _resolve_page(db, request, "route", key)
    if redirect:
        return redirect
    # Точки по пути показываются с категориями — тянем их одной пачкой.
    t = db.execute(
        _with_route_relations(select(Trail))
        .options(
            selectinload(Trail.checkpoints).joinedload(Checkpoint.category),
            selectinload(Trail.segments),
        )
        .where(Trail.id == route_id)
    ).scalars().first()
    if not t:
        raise HTTPException(404, "Маршрут не найден")

    route = _route_detail_dict(db, t)
    # «Рядом» считаем от стартовой точки маршрута — по ней ориентируются,
    # что ещё посмотреть, добравшись до начала тропы.
    nearby = []
    ordered_cps = sorted(t.checkpoints, key=lambda c: c.order_index)
    if ordered_cps:
        shp = to_shape(ordered_cps[0].geom)
        own_ids = {c.id for c in ordered_cps}
        nearby = [p for p in _nearby_places(db, shp.y, shp.x, limit=4 + len(own_ids)) if p["id"] not in own_ids][:4]

    # «Рядом» здесь про места, а «похожие» про маршруты — пересечься они не
    # могут, но правило отбора то же: совпадение типа обязательно.
    similar = _similar_routes(db, t, {t.id})

    crumbs = [("Маршруты", "/marshruty")]
    if route["district_url"]:
        crumbs.append((route["district_label"], route["district_url"]))
    crumbs.append((route["name"], route_url(t)))
    faq = _auto_faq(db, f"marshruty-{t.id}")
    return templates.TemplateResponse(
        "route_detail.html",
        _ctx(
            request, db, active_nav="routes", route=route, similar=similar, nearby=nearby,
            faq=faq, faq_items=_faq_items_html(faq["items"]), faq_ld=_faq_ld(faq["items"]),
            breadcrumbs_ld=seo.breadcrumbs_ld(SITE_URL, crumbs),
            mentioned_in=_mentioned_in(db, "marshruty", t.id),
            like=_like_info(db, request, "trail", t.id),
        ),
    )


@router.get("/marshruty/{key}/track.gpx")
def route_gpx(request: Request, key: str, db: Session = Depends(get_db)):
    """Трек маршрута в GPX — чтобы залить в навигатор и идти по нему там,
    где нет связи. Ссылки на сайте пока нет: включим, когда тропы будут
    отрисованы, а сейчас файл уже отдаётся по прямому адресу."""
    route_id, redirect = _resolve_page(db, request, "route", key, suffix="/track.gpx")
    if redirect:
        return redirect
    t = db.get(Trail, route_id)
    if not t:
        raise HTTPException(404, "Маршрут не найден")

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="АдыГид" xmlns="http://www.topografix.com/GPX/1/1">',
        f"<metadata><name>{escape(t.name)}</name><link href=\"{escape(SITE_URL + route_url(t))}\"/></metadata>",
    ]

    for cp in sorted(t.checkpoints, key=lambda c: c.order_index):
        shp = to_shape(cp.geom)
        parts.append(
            f'<wpt lat="{shp.y:.6f}" lon="{shp.x:.6f}"><name>{escape(cp.name)}</name></wpt>'
        )

    if t.segments:
        parts.append(f"<trk><name>{escape(t.name)}</name>")
        for seg in sorted(t.segments, key=lambda s: s.order_index):
            parts.append("<trkseg>")
            for lon, lat in to_shape(seg.geom).coords:
                parts.append(f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"></trkpt>')
            parts.append("</trkseg>")
        parts.append("</trk>")

    parts.append("</gpx>")
    filename = f"adygid-route-{t.id}.gpx"
    return Response(
        "\n".join(parts),
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ─────────────────────────────────────────────
#  Сценарии — вход по ситуации человека
# ─────────────────────────────────────────────

def _scenario_conditions(model, sc: Scenario) -> list:
    """Переводит правило отбора сценария (поля filter_* в БД, редактируются
    в админке) в условия запроса. Поля у Checkpoint и Trail называются
    одинаково, поэтому одна функция работает и для мест, и для маршрутов.
    Пустой список/None в filter_* — «без ограничения», условие не добавляется."""
    conditions = []
    if sc.filter_kid_friendly is not None:
        conditions.append(model.kid_friendly == sc.filter_kid_friendly)
    if sc.filter_popularity:
        conditions.append(model.popularity.in_(sc.filter_popularity))
    if sc.filter_difficulty:
        conditions.append(model.difficulty.in_(sc.filter_difficulty))
    if sc.filter_seasonality:
        conditions.append(model.seasonality == sc.filter_seasonality)
    if sc.filter_access:
        conditions.append(model.access_type.in_(sc.filter_access))
    return conditions


def _door_dict(sc: Scenario) -> dict:
    return {
        "slug": sc.slug, "url": f"/kuda/{sc.slug}", "door": sc.door, "hint": sc.hint or "",
        "icon": sc.icon or "", "cover": sc.tile_cover_thumb_url or sc.tile_cover_url or "",
    }


def _scenario_doors(db: Session, current: Optional[str] = None) -> list:
    """Двери развилки — один и тот же список на главной и внизу сценария."""
    rows = db.execute(
        select(Scenario).where(Scenario.is_published == True).order_by(Scenario.order_index, Scenario.id)
    ).scalars().all()
    return [_door_dict(sc) for sc in rows if sc.slug != current]


@router.get("/kuda")
def scenarios_index(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        "scenarios_list.html",
        _ctx(request, db, active_nav="scenarios", doors=_scenario_doors(db)),
    )


@router.get("/kuda/{slug}")
def scenario_detail(request: Request, slug: str, db: Session = Depends(get_db)):
    sc = db.execute(select(Scenario).where(Scenario.slug == slug, Scenario.is_published == True)).scalars().first()
    if not sc:
        raise HTTPException(404, "Сценарий не найден")

    curated = seo.SCENARIO_CURATED.get(sc.slug)
    if curated:
        # Ручная подборка (site_app/seo.py): хаб ведёт в 10–15 главных
        # карточек, а не повторяет весь каталог.
        by_id = {
            cp.id: cp for cp in db.execute(
                _with_place_relations(select(Checkpoint))
                .where(Checkpoint.show_as_place == True, Checkpoint.id.in_(curated["places"]))
            ).scalars().all()
        }
        places = [_place_card_dict(by_id[i]) for i in curated["places"] if i in by_id]
        by_id_t = {
            t.id: t for t in db.execute(
                _with_route_relations(select(Trail)).where(Trail.id.in_(curated["routes"]))
            ).scalars().all()
        }
        routes = [_route_card_dict(by_id_t[i]) for i in curated["routes"] if i in by_id_t]
    else:
        place_conditions = [Checkpoint.show_as_place == True] + _scenario_conditions(Checkpoint, sc)
        places = [
            _place_card_dict(cp)
            for cp in db.execute(
                _with_place_relations(select(Checkpoint))
                .where(*place_conditions)
                .order_by(_POPULARITY_ORDER, Checkpoint.created_at.desc())
            ).scalars().all()
        ]

        route_conditions = _scenario_conditions(Trail, sc)
        routes = [
            _route_card_dict(t)
            for t in db.execute(
                _with_route_relations(select(Trail))
                .where(*route_conditions)
                .order_by(_POPULARITY_ORDER_TRAIL)
            ).scalars().all()
        ]

    article_ids = sc.featured_article_ids or []
    articles = []
    if article_ids:
        by_id = {
            a.id: a
            for a in db.execute(
                select(Article).where(Article.id.in_(article_ids), Article.is_published == True)
            ).scalars().all()
        }
        articles = [_article_card_dict(by_id[i]) for i in article_ids if i in by_id]

    lead_html = _render_article_gallery(_rich_text_html(sc.lead))
    lead_html, toc = _add_toc_anchors(lead_html)
    lead_html, embedded_faq = _render_embeds(db, lead_html)
    lead_html = _with_responsive_images(lead_html)
    auto_faq = _auto_faq(db, f"kuda-{sc.slug}")

    scenario = {
        "id": sc.id,
        "slug": sc.slug,
        "title": sc.title,
        "door": sc.door,
        "cover_url": sc.cover_url,
        "cover_style": _crop_style(sc.cover_focus),
        "lead": lead_html,
        "toc": toc if sum(1 for i in toc if i["level"] == 2) >= 3 else [],
        # Вопросы из вставленных наборов раньше собирались и молча терялись:
        # сценарий с полноценным гайдом внутри оставался без сниппета в поиске.
        # К ним добавляется набор, привязанный слагом kuda-<slug>.
        "faq_ld": _faq_ld(embedded_faq + auto_faq["items"]),
        "faq": auto_faq,
        "faq_items": _faq_items_html(auto_faq["items"]),
        "curated": bool(curated),
        "seo_title": _manual_seo(sc.seo_title) or seo.SCENARIO_TITLES.get(sc.slug),
        "updated_iso": (getattr(sc, "updated_at", None) or sc.created_at).date().isoformat() if (getattr(sc, "updated_at", None) or sc.created_at) else None,
        "breadcrumbs_ld": seo.breadcrumbs_ld(SITE_URL, [("Куда поехать", "/kuda"), (sc.title, f"/kuda/{sc.slug}")]),
        "seo_description": sc.seo_description or _excerpt(sc.lead, 200) or sc.title,
        "places": places,
        "routes": routes,
        "articles": articles,
    }
    return templates.TemplateResponse(
        "scenario.html",
        _ctx(
            request, db, active_nav="scenarios", scenario=scenario, doors=_scenario_doors(db, slug),
            like=_like_info(db, request, "scenario", sc.id),
        ),
    )


# ─────────────────────────────────────────────
#  Округа — навигация по географии, а не только фильтр
# ─────────────────────────────────────────────

@router.get("/okrugi")
def districts_index(request: Request, db: Session = Depends(get_db)):
    # Считаем всё двумя групповыми запросами, а не парой на каждый округ.
    # is_published обязателен: без него в счётчик попадали черновики, и округ
    # обещал «12 мест», а на его странице открывалось четыре — списки ниже
    # фильтруются через _with_place_relations, а этот подсчёт шёл мимо.
    place_counts = dict(db.execute(
        select(Checkpoint.district, func.count())
        .where(Checkpoint.show_as_place == True, Checkpoint.is_published == True)
        .group_by(Checkpoint.district)
    ).all())
    route_counts = dict(db.execute(
        select(Trail.district, func.count())
        .where(Trail.is_published == True)
        .group_by(Trail.district)
    ).all())

    items = []
    for d in _districts(db):
        if not d["published"]:
            continue
        items.append({
            "slug": d["slug"],
            "label": d["label"],
            "heading": d["heading"],
            "url": f"/okrugi/{d['slug']}",
            "lead": d["lead"],
            "cover": d["cover_thumb"],
            "places": place_counts.get(d["slug"], 0),
            "routes": route_counts.get(d["slug"], 0),
        })
    return templates.TemplateResponse(
        "districts_list.html", _ctx(request, db, active_nav="districts", districts_list=items)
    )


@router.get("/okrugi/{slug}")
def district_detail(request: Request, slug: str, db: Session = Depends(get_db)):
    page = next((d for d in _districts(db) if d["slug"] == slug and d["published"]), None)
    if not page:
        raise HTTPException(404, "Район не найден")

    places = [
        _place_card_dict(cp)
        for cp in db.execute(
            _with_place_relations(select(Checkpoint))
            .where(Checkpoint.district == slug, Checkpoint.show_as_place == True)
            .order_by(_POPULARITY_ORDER, Checkpoint.created_at.desc())
        ).scalars().all()
    ]
    routes = [
        _route_card_dict(t)
        for t in db.execute(
            _with_route_relations(select(Trail)).where(Trail.district == slug).order_by(_POPULARITY_ORDER_TRAIL)
        ).scalars().all()
    ]
    articles = [
        _article_card_dict(a)
        for a in db.execute(
            select(Article).where(Article.is_published == True, Article.district == slug)
        ).scalars().all()
    ]
    # Статьи и хабы без поля «округ», но про места этого округа (ссылаются
    # на два и больше его места) — тоже «про этот округ».
    place_ids = {p["id"] for p in places}
    hits: dict = {}
    for (kind, obj_id), pages in _mentions_index(db).items():
        if kind == "mesta" and obj_id in place_ids:
            for ref in pages:
                hits.setdefault(ref["url"], [ref, 0])[1] += 1
    have = {a["url"] for a in articles}
    extra = [pg for pg, n in sorted(hits.values(), key=lambda x: -x[1]) if n >= 2 and pg["url"] not in have]
    articles = articles + extra[: max(0, 6 - len(articles))]
    faq = _auto_faq(db, f"okrugi-{slug}")

    district = {
        "slug": slug,
        "label": page["label"],
        "heading": page["heading"],
        "lead": page["lead"],
        # Первое упоминание места этого района в тексте — ссылка на карточку.
        "lead_html": Markup(autolink(str(escape(page["lead"])), place_ids, max_links=4)[0]),
        "facts": page.get("facts", []),
        "cover": page["cover"],
        "cover_style": page["cover_style"],
        "places": places,
        "routes": routes,
        "articles": articles,
        # Поле админки, затем словарь — уже собрано в _districts. Шаблон
        # подставляет heading («{район}: что посмотреть»), если и то и другое пусто.
        "seo_title": page.get("seo_title"),
        "seo_description": page.get("seo_description"),
        "faq": faq,
        "faq_items": _faq_items_html(faq["items"]),
        "faq_ld": _faq_ld(faq["items"]),
        "breadcrumbs_ld": seo.breadcrumbs_ld(SITE_URL, [("Районы", "/okrugi"), (page["label"], f"/okrugi/{slug}")]),
        "start_links": _place_links(db, seo.DISTRICT_START.get(slug, [])),
    }
    return templates.TemplateResponse(
        "district.html", _ctx(request, db, active_nav="districts", district=district)
    )


# ─────────────────────────────────────────────
#  Статьи
# ─────────────────────────────────────────────

@router.get("/stati")
def articles_list(request: Request, db: Session = Depends(get_db)):
    arts = db.execute(
        select(Article).where(Article.is_published == True).order_by(Article.created_at.desc())
    ).scalars().all()
    return templates.TemplateResponse(
        "articles_list.html",
        _ctx(request, db, active_nav="articles", articles=[_article_card_dict(a) for a in arts]),
    )


@router.get("/stati/{slug}")
def article_detail(request: Request, slug: str, db: Session = Depends(get_db)):
    # /stati/<id> и прежние слаги статьи — 301 на текущий слаг.
    article_id, redirect = _resolve_page(db, request, "article", slug)
    if redirect:
        return redirect
    # is_published проверяем здесь же, как у мест и маршрутов: снятая с публикации
    # статья не должна открываться и по прямой ссылке. Без этого переключатель в
    # админке лишь убирал её из списков и sitemap, а сама страница оставалась
    # доступной — и черновик мог утечь в поиск по уже проиндексированному адресу.
    a = db.execute(
        select(Article).where(Article.slug == slug, Article.is_published == True)
    ).scalars().first()
    if not a:
        raise HTTPException(404, "Статья не найдена")

    # Забираем все привязанные места и маршруты пачкой, сохраняя порядок,
    # выбранный в админке (раньше это был отдельный запрос на каждую карточку).
    place_ids = a.featured_checkpoint_ids or []
    featured_places = []
    if place_ids:
        by_id = {
            cp.id: cp
            for cp in db.execute(
                _with_place_relations(select(Checkpoint))
                .where(Checkpoint.id.in_(place_ids), Checkpoint.show_as_place == True)
            ).scalars().all()
        }
        featured_places = [_place_card_dict(by_id[i]) for i in place_ids if i in by_id]

    trail_ids = a.featured_trail_ids or []
    featured_routes = []
    if trail_ids:
        by_id = {
            t.id: t
            for t in db.execute(
                _with_route_relations(select(Trail)).where(Trail.id.in_(trail_ids))
            ).scalars().all()
        }
        featured_routes = [_route_card_dict(by_id[i]) for i in trail_ids if i in by_id]

    body_html = _render_article_gallery(_rich_text_html(a.body))
    body_html, toc = _add_toc_anchors(body_html)
    # Вставленные в текст блоки подставляем последними: их разметка не должна
    # попасть ни в галереи, ни в оглавление.
    body_html, embedded_faq = _render_embeds(db, body_html)
    body_html = _with_responsive_images(body_html)

    # В сниппет поиска отдаём и «хвостовой» FAQ статьи, и все вопросы из
    # вставленных в текст наборов — для поисковика это одна страница.
    faq = list(a.faq or [])
    faq_title = None
    if not faq:
        auto = _auto_faq(db, f"stati-{a.slug}")
        faq, faq_title = auto["items"], auto["title"]
    faq_ld = _faq_ld(list(faq) + embedded_faq)
    modified = getattr(a, "updated_at", None) or a.created_at

    article = {
        "title": a.title,
        "slug": a.slug,
        "excerpt": a.excerpt or _excerpt(a.body, 200),
        "district_label": _DISTRICT_LABELS.get(a.district),
        "cover_url": a.cover_url,
        "cover_style": _crop_style(a.cover_focus),
        "body_html": body_html,
        "toc": toc if sum(1 for i in toc if i["level"] == 2) >= 3 else [],
        "faq": faq,
        "faq_title": faq_title,
        "faq_items": _faq_items_html(faq),
        "faq_ld": faq_ld,
        "seo_title": _manual_seo(a.seo_title) or seo.ARTICLE_TITLES.get(a.slug),
        "seo_description": _manual_seo(a.seo_description),
        "published_iso": a.created_at.date().isoformat() if a.created_at else None,
        "modified_iso": modified.date().isoformat() if modified else None,
        "next_hub": _next_hub(db, a.slug),
        "breadcrumbs_ld": seo.breadcrumbs_ld(SITE_URL, [("Статьи", "/stati"), (a.title, f"/stati/{a.slug}")]),
        "featured_places": featured_places,
        "featured_routes": featured_routes,
    }

    similar_places = []
    if a.district:
        exclude_ids = set(a.featured_checkpoint_ids or [])
        rows = db.execute(
            _with_place_relations(select(Checkpoint)).where(
                Checkpoint.district == a.district,
                Checkpoint.show_as_place == True,
                Checkpoint.id.notin_(exclude_ids),
            ).limit(4)
        ).scalars().all()
        similar_places = [_place_card_dict(r) for r in rows]

    related_articles = _related_articles(db, a)

    return templates.TemplateResponse(
        "article_detail.html",
        _ctx(
            request, db, active_nav="articles", article=article,
            similar_places=similar_places, related_articles=related_articles,
        ),
    )


# ─────────────────────────────────────────────
#  Общая страница вопросов
# ─────────────────────────────────────────────

@router.get("/voprosy")
def faq_page(request: Request, db: Session = Depends(get_db)):
    sets = db.execute(
        select(FaqSet)
        .where(FaqSet.is_published == True, FaqSet.on_faq_page == True)
        .order_by(FaqSet.order_index, FaqSet.id)
    ).scalars().all()

    blocks = [{"title": f.title or f.name, "html": _faq_html(f)} for f in sets if f.items]
    all_items = [i for f in sets for i in (f.items or [])]
    faq_ld = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {"@type": "Question", "name": i["question"],
             "acceptedAnswer": {"@type": "Answer", "text": i["answer"]}}
            for i in all_items
        ],
    } if all_items else None

    return templates.TemplateResponse(
        "faq.html", _ctx(request, db, active_nav="faq", blocks=blocks, faq_ld=faq_ld)
    )


# ─────────────────────────────────────────────
#  Клуб
# ─────────────────────────────────────────────

@router.get("/klub")
def club(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse("club.html", _ctx(request, db, active_nav="club", page=_site_page(db, "club")))


# ─────────────────────────────────────────────
#  Автор и поездки автора
# ─────────────────────────────────────────────

_RU_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def _ru_date(value) -> str:
    if not value:
        return ""
    return f"{value.day} {_RU_MONTHS[value.month - 1]} {value.year}"


def _https(url: Optional[str]) -> str:
    raw = (url or "").strip()
    if raw.startswith("https://") and not any(ch in raw for ch in " \t\r\n\"<>"):
        return raw
    return ""


def _trip_places(db: Session, ids) -> list:
    if not ids:
        return []
    by_id = {
        cp.id: cp
        for cp in db.execute(
            _with_place_relations(select(Checkpoint)).where(
                Checkpoint.id.in_(list(ids)),
                Checkpoint.show_as_place == True,
                Checkpoint.is_published == True,
            )
        ).scalars().all()
    }
    return [_place_card_dict(by_id[i]) for i in ids if i in by_id]


def _trip_photos(trip: AuthorTrip) -> list:
    out = []
    for item in trip.photos or []:
        url = _https((item or {}).get("url"))
        alt = ((item or {}).get("alt") or "").strip()
        if url and alt:
            out.append({"url": url, "alt": alt})
    return out


def _trip_public(db: Session, trip: AuthorTrip) -> dict:
    photos = _trip_photos(trip)
    video = _https(trip.video_url)
    return {
        "id": trip.id,
        "title": trip.title,
        "slug": trip.slug,
        "url": f"/poezdki/{trip.slug}",
        "date_label": _ru_date(trip.trip_date),
        "date_iso": trip.trip_date.isoformat() if trip.trip_date else "",
        "excerpt": site_texts.render_plain(trip.body or "")[:200],
        "body_html": site_texts.render_inline(trip.body or ""),
        "changes_html": site_texts.render_inline(trip.changes_note or "") if trip.changes_note else "",
        "spent": (trip.spent_note or "").strip(),
        "photos": photos,
        "gallery": [{"url": p["url"], "caption": p["alt"]} for p in photos],
        "cover": photos[0]["url"] if photos else None,
        "cover_alt": photos[0]["alt"] if photos else "",
        "video_src": video_embed_src(video),
        "video_url": video,
        "source_url": _https(trip.source_url),
        "places": _trip_places(db, trip.place_ids or []),
    }


# На /avtor карточек меньше, чем на главной: два ряда поездок и по три
# последних статьи и маршрута. Остальное — ссылкой «все» и плиткой «ещё N».
_AUTHOR_TRIPS_LIMIT = 6
_AUTHOR_MATERIAL_LIMIT = 3


@router.get("/avtor")
def author_page(request: Request, db: Session = Depends(get_db)):
    trip_rows = db.execute(
        select(AuthorTrip).where(AuthorTrip.is_published == True)
        .order_by(AuthorTrip.trip_date.desc(), AuthorTrip.id.desc())
    ).scalars().all()
    shown_trips = trip_rows[:_AUTHOR_TRIPS_LIMIT]
    trips_remaining = max(len(trip_rows) - len(shown_trips), 0)

    article_rows = db.execute(
        select(Article).where(Article.is_published == True)
        .order_by(Article.created_at.desc().nulls_last(), Article.id.desc())
        .limit(_AUTHOR_MATERIAL_LIMIT)
    ).scalars().all()
    route_rows = db.execute(
        _with_route_relations(select(Trail))
        .order_by(Trail.created_at.desc().nulls_last(), Trail.id.desc())
        .limit(_AUTHOR_MATERIAL_LIMIT)
    ).scalars().all()
    routes = [_route_card_dict(trail) for trail in route_rows]
    route_likes = _like_counts_map(db, "trail", [trail.id for trail in route_rows])
    for route in routes:
        if route_likes.get(route["id"]):
            route["likes_label"] = _likes_label(route_likes[route["id"]])

    return templates.TemplateResponse(
        "author.html",
        _ctx(
            request, db, active_nav=None,
            breadcrumbs_ld=seo.breadcrumbs_ld(SITE_URL, [("Об авторе", "/avtor")]),
            # Фото автора уже лежит на главной (SitePage «home»). Страницу
            # автора им не дублируем в админке: то же кадрирование, тот же файл.
            portrait=_site_page(db, "home"),
            trips=[_trip_public(db, trip) for trip in shown_trips],
            trips_remaining=trips_remaining,
            trips_remaining_word=_ru_plural(trips_remaining, "поездку", "поездки", "поездок"),
            articles=[_article_card_dict(article) for article in article_rows],
            routes=routes,
        ),
    )


@router.get("/poezdki")
def trips_list(request: Request, db: Session = Depends(get_db)):
    rows = db.execute(
        select(AuthorTrip).where(AuthorTrip.is_published == True)
        .order_by(AuthorTrip.trip_date.desc(), AuthorTrip.id.desc())
    ).scalars().all()
    return templates.TemplateResponse(
        "trips_list.html",
        _ctx(
            request, db, active_nav=None,
            trips=[_trip_public(db, t) for t in rows],
            breadcrumbs_ld=seo.breadcrumbs_ld(SITE_URL, [("Поездки автора", "/poezdki")]),
        ),
    )


@router.get("/poezdki/{key}")
def trip_detail(request: Request, key: str, db: Session = Depends(get_db)):
    trip_id, redirect = _resolve_page(db, request, "trip", key)
    if redirect:
        return redirect
    trip = db.get(AuthorTrip, trip_id)
    if not trip or not trip.is_published:
        raise HTTPException(404, "Поездка не найдена")
    public = _trip_public(db, trip)
    return templates.TemplateResponse(
        "trip_detail.html",
        _ctx(
            request, db, active_nav=None, trip=public,
            breadcrumbs_ld=seo.breadcrumbs_ld(
                SITE_URL, [("Поездки автора", "/poezdki"), (trip.title, public["url"])]
            ),
        ),
    )


# ─────────────────────────────────────────────
#  Политика и согласие. В sitemap их нет, в шаблонах стоит noindex:
#  страницы должны открываться (в том числе по ссылке из бота), но не
#  попадать в поиск. Подвал и базовый шаблон здесь не меняются.
# ─────────────────────────────────────────────

@router.get("/privacy")
def privacy_policy(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse("privacy.html", _ctx(request, db, active_nav=None))


@router.get("/soglasie")
def personal_data_consent(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse("soglasie.html", _ctx(request, db, active_nav=None))


# ─────────────────────────────────────────────
#  «Демо домики»: готовая демо-страница гостевого дома для разговора
#  с владельцами. Отдельный статичный HTML без базы, с плашкой «это пример»
#  и noindex. В sitemap не попадает.
# ─────────────────────────────────────────────

_DEMO_DOMIKI_FILE = os.path.join(os.path.dirname(__file__), "static", "demo-domiki", "index.html")


@router.get("/demo-domiki", response_class=HTMLResponse)
def demo_domiki_page():
    with open(_DEMO_DOMIKI_FILE, encoding="utf-8") as fh:
        html = fh.read()
    return HTMLResponse(html, headers={"X-Robots-Tag": "noindex", "Cache-Control": "public, max-age=300"})


@router.get("/demo-domiki/")
def demo_domiki_slash():
    return RedirectResponse("/demo-domiki", status_code=301)


# ─────────────────────────────────────────────
#  robots.txt / sitemap.xml — чтобы поисковики знали, что обходить
# ─────────────────────────────────────────────

def render_not_found(request: Request) -> Response:
    """Человеческая 404 вместо {"detail": "..."} от FastAPI.

    Вызывается из обработчика исключений в app/main.py, а туда запрос приходит
    уже без зависимостей — сессию открываем сами (в подвале нужен счётчик мест
    и маршрутов). Если и база недоступна, отдаём тот же шаблон с нулями:
    страница ошибки не имеет права падать со второй ошибкой."""
    db = SessionLocal()
    try:
        ctx = _ctx(request, db, active_nav=None)
    except Exception:
        ctx = {
            "request": request, "footer_stats": {"places": 0, "trails": 0},
            "nav_main": nav_for("desktop", {}),
            "nav_mobile": nav_for("mobile", {}),
            "districts": _district_labels(db), "site_url": SITE_URL,
            "canonical_url": SITE_URL + request.url.path,
            "yandex_metrika_id": YANDEX_METRIKA_ID, "club_url": CLUB_URL,
            "difficulty_levels": _difficulty_levels(db),
        "difficulty_intro": _site_page(db, "difficulty"), "asset_version": ASSET_VERSION,
            "media_origin": MEDIA_ORIGIN,
            "active_nav": None,
        }
    finally:
        db.close()
    return templates.TemplateResponse("404.html", ctx, status_code=404)


@router.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return (
        "User-agent: *\n"
        "Allow: /\n"
        # Служебное — в индексе не нужно.
        # /m: только точный адрес превью в рамке телефона. Знак $ значит
        # «конец адреса». Без него правило /m закрывает всё, что начинается
        # на /m, то есть /mesta, /marshruty и /map.
        "Disallow: /admin\n"
        "Disallow: /api/\n"
        "Disallow: /m$\n"
        "Disallow: /m/\n"
        # Страницы с фильтрами дублируют списки — пусть в индекс идут списки
        "Clean-param: type&district&paid&kid&difficulty\n"
        f"\nSitemap: {SITE_URL}/sitemap.xml\n"
    )


# Подтверждение прав в Яндекс Вебмастере. Кабинет показывает два точных адреса;
# в индекс и sitemap эти файлы не входят.
_YANDEX_VERIFICATION_HTML = (
    "<html>\n"
    "    <head>\n"
    '        <meta http-equiv="Content-Type" content="text/html; charset=UTF-8">\n'
    "    </head>\n"
    "    <body>Verification: {code}</body>\n"
    "</html>"
)


def _yandex_verification_page(code: str) -> HTMLResponse:
    return HTMLResponse(
        _YANDEX_VERIFICATION_HTML.format(code=code),
        media_type="text/html; charset=UTF-8",
    )


@router.get("/yandex_eb29101ea5533cf1.html", response_class=HTMLResponse)
def yandex_verification_eb29101ea5533cf1():
    return _yandex_verification_page("eb29101ea5533cf1")


@router.get("/yandex_30c724c08ddd1bbd.html", response_class=HTMLResponse)
def yandex_verification_30c724c08ddd1bbd():
    return _yandex_verification_page("30c724c08ddd1bbd")


@router.get("/sitemap.xml")
def sitemap_xml(db: Session = Depends(get_db)):
    """lastmod — дата последней правки (updated_at), а не создания: иначе
    поисковик не узнаёт, что страницу переписали. У разделов и округов —
    самая свежая правка среди того, что на них показано."""
    def day(dt) -> Optional[str]:
        return dt.date().isoformat() if dt else None

    def latest(*values) -> Optional[str]:
        vals = [v for v in values if v]
        return max(vals) if vals else None

    places = db.execute(
        select(Checkpoint.id, Checkpoint.slug, Checkpoint.district, Checkpoint.updated_at, Checkpoint.created_at)
        .where(Checkpoint.show_as_place == True, Checkpoint.is_published == True)
    ).all()
    trails = db.execute(
        select(Trail.id, Trail.slug, Trail.district, Trail.updated_at, Trail.created_at).where(Trail.is_published == True)
    ).all()
    articles = db.execute(
        select(Article.slug, Article.district, Article.updated_at, Article.created_at).where(Article.is_published == True)
    ).all()
    scenarios = db.execute(
        select(Scenario.slug, Scenario.updated_at, Scenario.created_at).where(Scenario.is_published == True)
    ).all()
    trips = db.execute(
        select(AuthorTrip.slug, AuthorTrip.updated_at, AuthorTrip.created_at).where(
            AuthorTrip.is_published == True, AuthorTrip.slug.isnot(None)
        )
    ).all()

    place_urls = [(place_url(r), day(r.updated_at or r.created_at), "monthly") for r in places]
    trail_urls = [(route_url(r), day(r.updated_at or r.created_at), "monthly") for r in trails]
    article_urls = [(f"/stati/{r.slug}", day(r.updated_at or r.created_at), "monthly") for r in articles]
    scenario_urls = [(f"/kuda/{r.slug}", day(r.updated_at or r.created_at), "weekly") for r in scenarios]
    trip_urls = [(f"/poezdki/{r.slug}", day(r.updated_at or r.created_at), "monthly") for r in trips]
    leisure = db.execute(
        select(LeisureOffer.slug, LeisureOffer.updated_at, LeisureOffer.created_at).where(
            LeisureOffer.is_published == True,
            LeisureOffer.status == "approved",
            LeisureOffer.slug.is_not(None),
        )
    ).all()
    leisure_urls = [
        (f"/dosug/{r.slug}", day(r.updated_at or r.created_at), "weekly")
        for r in leisure if r.slug and not str(r.slug).isdigit()
    ]

    last_places = latest(*[u[1] for u in place_urls])
    last_trails = latest(*[u[1] for u in trail_urls])
    last_articles = latest(*[u[1] for u in article_urls])
    last_scenarios = latest(*[u[1] for u in scenario_urls])
    last_trips = latest(*[u[1] for u in trip_urls])
    last_leisure = latest(*[u[1] for u in leisure_urls])

    district_urls = []
    for d in _districts(db):
        if not d["published"]:
            continue
        mod = latest(
            *[day(r.updated_at or r.created_at) for r in places if r.district == d["slug"]],
            *[day(r.updated_at or r.created_at) for r in trails if r.district == d["slug"]],
            *[day(r.updated_at or r.created_at) for r in articles if r.district == d["slug"]],
        )
        district_urls.append((f"/okrugi/{d['slug']}", mod, "monthly"))

    urls: list[tuple[str, Optional[str], str]] = [
        ("/", latest(last_places, last_trails, last_articles, last_scenarios, last_trips), "daily"),
        ("/mesta", last_places, "weekly"),
        ("/marshruty", last_trails, "weekly"),
        ("/stati", last_articles, "weekly"),
        ("/poezdki", last_trips, "weekly"),
        ("/avtor", None, "monthly"),
        ("/kuda", last_scenarios, "monthly"),
        ("/okrugi", latest(*[u[1] for u in district_urls]), "monthly"),
        ("/voprosy", None, "monthly"),
        ("/klub", None, "monthly"),
        ("/podbor", latest(last_places, last_trails), "weekly"),
        ("/dosug", last_leisure, "weekly"),
        ("/partners", None, "monthly"),
    ]
    urls += scenario_urls + district_urls + place_urls + trail_urls + article_urls + trip_urls + leisure_urls

    body = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for path, lastmod, changefreq in urls:
        body.append("<url>")
        body.append(f"<loc>{escape(SITE_URL + path)}</loc>")
        if lastmod:
            body.append(f"<lastmod>{lastmod}</lastmod>")
        body.append(f"<changefreq>{changefreq}</changefreq>")
        body.append("</url>")
    body.append("</urlset>")
    return Response("\n".join(body), media_type="application/xml")
