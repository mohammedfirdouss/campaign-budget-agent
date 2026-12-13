"""Deterministic language check: the ad copy's language vs the audience's language setting.

The problem statement: "For a language comparison, check both the language of the ad
copy and the audience's language setting." Copy language is detected from the script
plus a few high-frequency function words. That is enough to separate the languages
that occur in this dataset (en, es, fr, de, nl, sv, pt, cy, vi, ja, ko, hi, mr, te).
"""
from __future__ import annotations

import re

_SCRIPT = [("te", r"[ఀ-౿]"), ("ja", r"[぀-ヿ]"), ("ko", r"[가-힯]"),
           ("deva", r"[ऀ-ॿ]")]
_WORDS = {  # distinctive function words only (no overlap with English)
    "es": r"\b(el|los|las|del|de|con|para|tu|tus|una|como|si|ahora|pide|compra|gratis|tienda|envío|aquí|prueba)\b",
    "fr": r"\b(les|des|avec|vous|votre|pour|est|une|maintenant)\b",
    "de": r"\b(der|die|das|und|mit|für|jetzt|ihre|nicht|ist)\b",
    "nl": r"\b(het|een|voor|jouw|nu|niet|bij|ook)\b",
    "sv": r"\b(och|för|din|ditt|är|inte|att|nu)\b",
    "pt": r"\b(os|com|seu|sua|agora|não|você|loja)\b",
    "cy": r"\b(yr|gyda|eich|nawr|ddim|chi|ac|yn|ein)\b",
    "vi": r"[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]",
    "en": r"\b(the|and|your|you|with|for|now|get|in|to|of|at|on|is|a|our)\b",
}
_MARATHI = r"(आहे|आहात|मध्ये|करा|आणि|तुमच|साठी|ला\b)"
_HINDI = r"(है|हैं|में|करें|और|आपके|के लिए|पर\b)"


def copy_language(text: str | None) -> str | None:
    if not text:
        return None
    for lang, pat in _SCRIPT:
        if re.search(pat, text):
            if lang != "deva":
                return lang
            mr, hi = len(re.findall(_MARATHI, text)), len(re.findall(_HINDI, text))
            return "mr" if mr >= hi else "hi"
    low = text.lower()
    scores = {k: len(re.findall(p, low)) for k, p in _WORDS.items()}
    en = scores.pop("en")
    best = max(scores, key=scores.get)
    if scores[best] >= 2 and scores[best] > en:
        return best
    return "en" if re.search(r"[a-z]", low) else None  # Latin script with no other signal


def audience_language(scope: dict) -> str | None:
    lang = (scope or {}).get("language")
    return lang.split("-")[0].lower() if lang else None


def check(ad_copy: str | None, scope: dict) -> dict:
    c, a = copy_language(ad_copy), audience_language(scope)
    return {"copy_language": c, "audience_language": (scope or {}).get("language"),
            "matches": None if (c is None or a is None) else c == a}
