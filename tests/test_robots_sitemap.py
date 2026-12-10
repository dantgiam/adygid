"""robots.txt не должен закрывать адреса из sitemap.

Правило Disallow в robots.txt — это префикс. «Disallow: /m» закрывает и /m,
и /mesta, и /marshruty. Знак $ в конце правила означает конец адреса, поэтому
«Disallow: /m$» оставляет закрытым только превью /m.
"""
import re
from urllib.parse import urlparse
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from app.main import app

_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _star_rules(text: str) -> list[tuple[str, str]]:
    """Allow/Disallow группы User-agent: * до следующей группы."""
    rules = []
    capture = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if capture:
                break
            capture = value == "*"
            continue
        if capture and key in ("allow", "disallow"):
            rules.append((key, value))
    return rules


def _matches(pattern: str, path: str) -> bool:
    """Совпадение как у Google и Яндекса: * — любая строка, $ — конец адреса.

    Без $ правило — префикс: /m совпадает с /mesta.
    """
    end = pattern.endswith("$")
    body = pattern[:-1] if end else pattern
    parts = ["^"]
    for ch in body:
        parts.append(".*" if ch == "*" else re.escape(ch))
    if end:
        parts.append("$")
    return re.search("".join(parts), path) is not None


def blocked(path: str, rules: list[tuple[str, str]]) -> bool:
    """Самое длинное совпавшее правило решает. При равной длине побеждает Allow."""
    best_len = -1
    best_allow = True
    for kind, pattern in rules:
        if not pattern or not _matches(pattern, path):
            continue
        length = len(pattern)
        if length > best_len or (length == best_len and kind == "allow"):
            best_len = length
            best_allow = kind == "allow"
    return best_len >= 0 and not best_allow


def _sitemap_paths(xml: str) -> list[str]:
    paths = []
    for loc in ElementTree.fromstring(xml).iter(f"{_NS}loc"):
        parsed = urlparse(loc.text or "")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        paths.append(path)
    return paths


def test_dollar_anchor_does_not_eat_longer_paths():
    prefix = [("allow", "/"), ("disallow", "/m")]
    assert blocked("/m", prefix)
    assert blocked("/mesta", prefix)
    assert blocked("/mesta/hadzhohskaya-tesnina", prefix)
    assert blocked("/marshruty", prefix)
    assert blocked("/map", prefix)

    exact = [("allow", "/"), ("disallow", "/m$"), ("disallow", "/m/")]
    assert blocked("/m", exact)
    assert blocked("/m/", exact)
    assert not blocked("/mesta", exact)
    assert not blocked("/mesta/hadzhohskaya-tesnina", exact)
    assert not blocked("/marshruty", exact)
    assert not blocked("/marshruty/peshiy", exact)
    assert not blocked("/map", exact)
    service = exact + [("disallow", "/admin"), ("disallow", "/api/")]
    assert blocked("/admin", service)
    assert blocked("/admin/partners", service)
    assert blocked("/api/places", service)
    assert not blocked("/apples", service)


def test_robots_do_not_block_sitemap_urls(client):
    robots = client.get("/robots.txt").text
    rules = _star_rules(robots)
    assert ("disallow", "/m$") in rules
    assert ("disallow", "/m") not in rules

    paths = _sitemap_paths(client.get("/sitemap.xml").text)
    assert "/mesta" in paths and "/marshruty" in paths
    blocked_paths = [path for path in paths if blocked(path, rules)]
    assert blocked_paths == []
    assert blocked("/m", rules)
    assert not blocked("/map", rules)
