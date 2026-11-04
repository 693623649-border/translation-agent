"""Deterministic page-language classification shared by compile and verify.

The compiler and the release verifier must agree on whether a page is
Japanese, Chinese, Korean, Russian, English, or something else.  A threshold
drift between the two layers makes the verifier demand translation for a page
the compiler considered Chinese (or the reverse), so the rule lives here once.
"""

from __future__ import annotations

import re


def detect_language(text: str) -> str:
    han = len(re.findall(r"[㐀-鿿]", text))
    kana = len(re.findall(r"[぀-ヿ]", text))
    hangul = len(re.findall(r"[가-힯]", text))
    cyrillic = len(re.findall(r"[Ѐ-ӿ]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    significant = han + kana + hangul + cyrillic + latin
    if significant < 12:
        return "unknown"
    # Classical/Japanese-heavy prose is kanji-dominated: two kana characters
    # are already conclusive evidence of Japanese (Chinese text contains no
    # kana at all), so the old 5-kana / 8% threshold misfiled literary
    # Japanese pages as Chinese and silently skipped their translation.
    if kana >= 2 and kana / max(1, han + kana) >= 0.02:
        return "ja"
    if hangul >= max(5, significant * 0.2):
        return "ko"
    if cyrillic >= max(5, significant * 0.25):
        return "ru"
    if han >= max(8, latin * 0.35):
        return "zh"
    if latin >= max(8, significant * 0.6):
        return "en"
    return "other"
