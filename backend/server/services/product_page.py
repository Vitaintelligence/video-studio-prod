"""Extracts product facts from a fetched page. Reads ONLY: <title>, meta description, og:title / og:description /
og:image and JSON-LD Product fields (name, description, brand, offers price / currency). Everything else in the page
is ignored; nothing is executed."""

from __future__ import annotations

import html
import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

MAX_FACTS = 8
MAX_FACT_CHARS = 160
MAX_TITLE_CHARS = 120
_WS = re.compile(r"\s+")
_TAGS = re.compile(r"<[^>]+>")


def clean_text(v: Any, limit: int = 400) -> str:
    if not isinstance(v, str):
        return ""
    v = html.unescape(_TAGS.sub(" ", v))
    v = "".join(ch for ch in v if ch.isprintable() or ch == " ")
    return _WS.sub(" ", v).strip()[:limit]


class _HeadParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.meta: dict[str, str] = {}
        self.jsonld: list[str] = []
        self._in_title = False
        self._in_jsonld = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("description", "og:title", "og:description", "og:image", "og:image:secure_url", "twitter:image"):
                self.meta.setdefault(key, a.get("content", ""))
        elif tag == "script" and a.get("type", "").lower().strip() == "application/ld+json":
            self._in_jsonld, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            if len(self.jsonld) < 20:
                self.jsonld.append("".join(self._buf)[:200_000])

    def handle_data(self, data):
        if self._in_title and len(self.title) < 1000:
            self.title += data
        elif self._in_jsonld:
            self._buf.append(data)


def _products(node: Any, depth: int = 0) -> list[dict]:
    if depth > 6:
        return []
    out: list[dict] = []
    if isinstance(node, list):
        for x in node[:50]:
            out += _products(x, depth + 1)
    elif isinstance(node, dict):
        t = node.get("@type")
        types = [t] if isinstance(t, str) else (t if isinstance(t, list) else [])
        if any(isinstance(x, str) and x.lower() in ("product", "productgroup") for x in types):
            out.append(node)
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in node:
                out += _products(node[key], depth + 1)
    return out


def _first(v: Any) -> Any:
    return v[0] if isinstance(v, list) and v else v


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\s*[\u2022|\n]\s*", text)
    out = []
    for p in parts:
        p = p.strip(" -\u2013\u2014")
        if 12 <= len(p) <= MAX_FACT_CHARS and len(p.split()) >= 3:
            out.append(p if p[-1] in ".!?" else p + ".")
    return out


def _safe_image_url(url: str, base: str) -> str | None:
    if not url:
        return None
    full = urljoin(base, url.strip())
    return full if urlsplit(full).scheme in ("http", "https") and len(full) <= 2000 else None


def parse_product_page(body: bytes, base_url: str) -> dict[str, Any]:
    """{name, brand, price, currency, description, image_url, facts[]} - every field optional."""
    text = body.decode("utf-8", "replace")
    p = _HeadParser()
    try:
        p.feed(text)
        p.close()
    except Exception:  # noqa: BLE001 - malformed HTML: keep what was read so far
        pass
    product: dict = {}
    for raw in p.jsonld:
        try:
            found = _products(json.loads(raw))
        except (ValueError, RecursionError):
            continue
        if found:
            product = found[0]
            break
    brand = _first(product.get("brand"))
    brand = brand.get("name") if isinstance(brand, dict) else brand
    offer = _first(product.get("offers"))
    offer = offer if isinstance(offer, dict) else {}
    price = offer.get("price", offer.get("lowPrice"))
    name = clean_text(product.get("name"), MAX_TITLE_CHARS) or clean_text(p.meta.get("og:title"), MAX_TITLE_CHARS) \
        or clean_text(p.title, MAX_TITLE_CHARS)
    description = clean_text(product.get("description"), 1500) or clean_text(p.meta.get("og:description"), 1500) \
        or clean_text(p.meta.get("description"), 1500)
    image = _first(product.get("image"))
    image = image.get("url") if isinstance(image, dict) else image
    image_url = _safe_image_url(image if isinstance(image, str) else "", base_url) or _safe_image_url(
        p.meta.get("og:image") or p.meta.get("og:image:secure_url") or p.meta.get("twitter:image", ""), base_url)
    price_s = clean_text(str(price), 20) if isinstance(price, (int, float, str)) and str(price).strip() else ""
    if price_s and not re.fullmatch(r"\d+(?:[.,]\d{1,2})?", price_s):
        price_s = ""
    currency = clean_text(offer.get("priceCurrency"), 3).upper()
    facts = _sentences(description)[:MAX_FACTS]
    return {"name": name, "brand": clean_text(brand, 60), "price": price_s, "currency": currency if len(currency) == 3 else "",
            "description": description, "image_url": image_url, "facts": facts}
