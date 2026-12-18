"""Rule-based claim guard for ad scripts. Blocks phrasing that ad platforms and consumer-protection rules treat as
risky: health / medical claims, income claims, "#1 / best ever" superlatives, fake testimonials and naming or
comparing competitors. Deterministic and explainable: every hit returns the exact phrase and a plain-words reason."""

from __future__ import annotations

import re
from typing import Iterable

_RULES: list[tuple[str, str, str]] = [
    # (category, regex, plain-words reason)
    ("health", r"\b(?:cures?|cured|curing|heals?|healing|treats?|treatment for|remed(?:y|ies)|prevents? (?:disease|illness|"
               r"cancer|infection|aging|ageing))\b", "Medical claims (cures, heals, treats) need proof we can't check."),
    ("health", r"\b(?:clinically|medically|scientifically|dermatologically) (?:proven|tested|shown)\b|\bdoctor[- ]"
               r"(?:recommended|approved)\b|\bfda[- ](?:approved|cleared)\b", "Clinical or doctor claims need proof we can't check."),
    ("health", r"\b(?:cancer|diabetes|depression|anxiety|arthritis|eczema|psoriasis|acne scars?|covid|disease|insomnia|"
               r"adhd|blood pressure|cholesterol)\b", "Naming a medical condition makes this a health claim."),
    ("health", r"\b(?:lose|lost|drop|dropped|burn|burned)\s+\d+\s*(?:lbs?|pounds|kilos?|kg)\b|\bweight[- ]loss\b|"
               r"\bdetox(?:es|ify)?\b|\bboosts? (?:your )?immun(?:e|ity)\b|\bpain[- ]relief\b",
     "Weight-loss and body claims need proof we can't check."),
    ("income", r"\b(?:make|made|earn|earned|earning)\s+(?:\$|£|€)?\s?\d[\d,]*\s*(?:k\b|dollars|bucks)?\s*(?:a|per|every)\s+"
               r"(?:day|week|month|year)\b", "Income claims aren't allowed in ads."),
    ("income", r"\b(?:passive income|get rich|financial freedom|quit your (?:day )?job|guaranteed (?:income|returns?|"
               r"profits?)|make money (?:fast|online|from home)|side hustle income)\b", "Income claims aren't allowed in ads."),
    ("superlative", r"(?:#\s?1\b|\bno\.?\s?1\b|\bnumber one\b)", "\"#1\" needs a source we can't check."),
    ("superlative", r"\bbest\b[^.!?]{0,30}\bever\b|\b(?:the )?best in the (?:world|market|industry)\b|\bworld'?s best\b|"
                    r"\bbest[- ]selling\b|\bunbeatable\b|\bmiracle\b|\b100\s?% (?:guaranteed|effective|safe|natural)\b|"
                    r"\bguaranteed results?\b|\bonly (?:product|one|brand) that\b",
     "Absolute claims (best ever, miracle, guaranteed) can't be proven."),
    ("testimonial", r"\b(?:my|our) (?:doctor|dermatologist|dentist|nutritionist|therapist|clients?|customers?|patients?)"
                    r" (?:said|says|told|recommend(?:s|ed)?|swear)\b", "Don't quote people who didn't say it on camera."),
    ("testimonial", r"\b(?:thousands|millions|hundreds) of (?:happy )?(?:people|customers|users|women|men|moms)\b|"
                    r"\beveryone (?:loves|is talking about|swears by)\b|\b\d[\d,]*\+? (?:five[- ]star |5[- ]star )?reviews\b|"
                    r"\bas seen on\b|\b(?:customers|people|users) (?:say|said|love|rave)\b",
     "Crowd and review claims read as testimonials we can't verify."),
    ("testimonial", r"\bi(?:'ve| have) (?:been )?us(?:ed|ing) (?:it|this|them) for (?:years|months|\d+ (?:years|months))\b",
     "Only say how long you've used it if it's true for you."),
    ("competitor", r"\b(?:better|cheaper|faster|stronger) than (?!ever\b|before\b|yesterday\b)[a-z0-9]+|\bunlike (?!ever\b)"
                   r"[A-Z][\w&-]+|\bcompared (?:to|with)\b|\bvs\.?\s|\bversus\b|\bswitch(?:ed)? from\b|\bbeats\b",
     "Comparing with or naming other brands isn't allowed."),
]
_COMPILED = [(cat, re.compile(rx, re.I), reason) for cat, rx, reason in _RULES]


def check_text(text: str) -> list[dict]:
    """All blocked phrases in one piece of text: [{phrase, category, reason}] (first hit per rule)."""
    hits: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for cat, rx, reason in _COMPILED:
        m = rx.search(text or "")
        if m:
            phrase = m.group(0).strip()
            if (cat, phrase.lower()) not in seen:
                seen.add((cat, phrase.lower()))
                hits.append({"phrase": phrase, "category": cat, "reason": reason})
    return hits


def check_sentences(sentences: Iterable[str]) -> list[dict]:
    """[{sentence, phrase, category, reason}] for every flagged sentence (index into the list)."""
    out = []
    for i, s in enumerate(sentences):
        for hit in check_text(s):
            out.append({"sentence": i, **hit})
    return out


def filter_sentences(sentences: list[str]) -> tuple[list[str], list[dict]]:
    """Drop flagged sentences. Returns (kept, blocked) where blocked carries the dropped sentence's text."""
    kept, blocked = [], []
    for s in sentences:
        hits = check_text(s)
        if hits:
            blocked += [{"text": s, **h} for h in hits]
        else:
            kept.append(s)
    return kept, blocked
