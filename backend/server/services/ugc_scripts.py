"""UGC script writer: three angles from deterministic templates, built ONLY from the product's facts and the user's
note. No LLM call, no invented claims; every sentence then goes through the claim guard.

PROVIDER HOOK (disabled): `_provider_scripts` is the single place a paid LLM writer would plug in. It runs only when
Settings.ugc_script_llm_enabled is true AND a provider is passed in. Both are off: paid LLM use needs Saksham's
explicit approval and a budget. Until then templates are the only path.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Callable

ANGLES = ("first_look", "problem_solution", "three_reasons")
TONES = ("casual", "energetic", "calm", "funny")
WORDS_PER_SECOND = 2.5
_HOOKS = {
    "first_look": {"casual": "Okay, I finally tried {name}.", "energetic": "Stop scrolling, I have to show you {name}!",
                   "calm": "Let me show you {name}.", "funny": "My wallet said no, but I got {name} anyway."},
    "problem_solution": {"casual": "Here's why I picked up {name}.", "energetic": "This is why {name} is in my cart!",
                         "calm": "Here's the reason I chose {name}.",
                         "funny": "I didn't plan on talking about {name} today, but here we are."},
    "three_reasons": {"casual": "Three things I like about {name}.", "energetic": "Three reasons {name} is a yes for me!",
                      "calm": "Three things worth knowing about {name}.",
                      "funny": "Three reasons I keep talking about {name}."},
}
_BRIDGES = {"casual": "Here's the deal.", "energetic": "Listen to this!", "calm": "Here's what it does.",
            "funny": "Bear with me."}
_CTAS = {"casual": "Check it out at the link.", "energetic": "Go grab yours now!", "calm": "The link is below if you're curious.",
         "funny": "Link's below, you're welcome."}
_ORDINALS = ("One", "Two", "Three")


def _sentence(s: str) -> str:
    s = " ".join(s.split()).strip()
    if not s:
        return s
    s = s[0].upper() + s[1:]
    return s if s[-1] in ".!?" else s + "."


def _note_line(note: str) -> str | None:
    note = " ".join((note or "").split()).strip(" .")
    if not note:
        return None
    lower = note[0].lower() + note[1:]
    if re.match(r"(?i)^(i|i'm|i've|my|we|our)\b", note):
        return _sentence(note)
    return _sentence(f"For me, it's {lower}" if re.match(r"(?i)^(for|great|perfect|ideal)\b", note) else note)


def _words(sentences: list[str]) -> int:
    return sum(len(s.split()) for s in sentences)


def _fit(head: list[str], body: list[str], tail: list[str], length_s: int) -> list[str]:
    """Hook + as many fact lines as fit the target length + CTA. Never pads with invented lines."""
    budget = int(length_s * WORDS_PER_SECOND)
    out = list(head)
    for line in body:
        if out and _words(out + [line] + tail) > budget and len(out) > len(head):
            break
        out.append(line)
    return out + tail


def _price_line(product: dict) -> str | None:
    price, cur = product.get("price"), product.get("currency")
    if not price:
        return None
    symbol = {"USD": "$", "GBP": "£", "EUR": "€", "INR": "₹"}.get(cur or "", "")
    return _sentence(f"It's {symbol}{price}" + (f" {cur}" if cur and not symbol else ""))


def template_scripts(product: dict[str, Any], length_s: int, tone: str) -> list[dict[str, Any]]:
    """[{angle, sentences}] for the three angles. `product`: {name, brand, facts[], note, price, currency}."""
    tone = tone if tone in TONES else "casual"
    name = (product.get("name") or "this").strip()
    if product.get("brand") and product["brand"].lower() not in name.lower():
        name = f"{name} by {product['brand']}"
    name = name[:60]
    facts = [_sentence(f) for f in product.get("facts", []) if f and f.strip()]
    note = _note_line(product.get("note") or "")
    price = _price_line(product)
    cta = [_CTAS[tone]]
    scripts = []

    head = [_HOOKS["first_look"][tone].format(name=name)]
    body = [*([note] if note else []), *facts, *([price] if price else [])]
    scripts.append({"angle": "first_look", "sentences": _fit(head, body, cta, length_s)})

    head = [_HOOKS["problem_solution"][tone].format(name=name), *([note] if note else [_BRIDGES[tone]])]
    body = [*facts[::-1], *([price] if price else [])]  # same facts, different lead: the user's reason first
    scripts.append({"angle": "problem_solution", "sentences": _fit(head, body, cta, length_s)})

    head = [_HOOKS["three_reasons"][tone].format(name=name)]
    reasons = ([note] if note else []) + facts
    body = [f"{_ORDINALS[i]}: {r}" for i, r in enumerate(reasons[:3])]  # the fact's own wording and casing
    if price:
        body.append(price)
    scripts.append({"angle": "three_reasons", "sentences": _fit(head, body, cta, length_s)})
    return scripts


def script_id(product_id: str, angle: str, length_s: int, tone: str, sentences: list[str]) -> str:
    h = hashlib.sha256("\x1f".join([product_id, angle, str(length_s), tone, *sentences]).encode()).hexdigest()
    return h[:24]


def _provider_scripts(product: dict, length_s: int, tone: str, *, enabled: bool,
                      provider: Callable[..., list[dict]] | None) -> list[dict] | None:
    """=== PAID LLM PROVIDER HOOK - DISABLED ===
    Returns None (templates are used) unless BOTH Settings.ugc_script_llm_enabled is true AND a provider callable is
    wired in. Nothing wires one in today. Turning this on is a spending decision that needs Saksham's yes and a budget.
    A provider's output must still go through the claim guard (the caller does that)."""
    if not enabled or provider is None:
        return None
    try:
        out = provider(product=product, length_s=length_s, tone=tone)
    except Exception:  # noqa: BLE001 - a provider failure falls back to templates
        return None
    if not isinstance(out, list):
        return None
    valid = [s for s in out if isinstance(s, dict) and s.get("angle") in ANGLES and isinstance(s.get("sentences"), list)]
    return valid or None


def write_scripts(product: dict, length_s: int, tone: str, *, llm_enabled: bool = False,
                  provider: Callable[..., list[dict]] | None = None) -> list[dict]:
    """Three angles, each {angle, sentences, blocked}. Sentences tripping the claim guard are removed and reported."""
    from server.services.claim_guard import filter_sentences

    drafts = _provider_scripts(product, length_s, tone, enabled=llm_enabled, provider=provider) \
        or template_scripts(product, length_s, tone)
    out = []
    for d in drafts:
        kept, blocked = filter_sentences([str(s) for s in d["sentences"]][:40])
        out.append({"angle": d["angle"], "sentences": kept, "blocked": blocked})
    return out
