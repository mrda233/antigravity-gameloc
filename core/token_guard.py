"""Control token & placeholder extraction and integrity comparison."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Pattern, Tuple

# Critical tokens whose loss or alteration will crash or corrupt in-game rendering.
CRITICAL_PATTERNS: Dict[str, List[Pattern[str]]] = {
    "adv": [
        re.compile(r"\\n"),
        re.compile(r"%\d+"),
        re.compile(r"%[sdif]"),
        re.compile(r"\{[a-zA-Z0-9_.-]+\}"),
    ],
    "rpg": [
        re.compile(r"\\[A-Za-z]\[\d+\]"),
        re.compile(r"\\[\.\|\!\^\{\}\$G<>]", re.IGNORECASE),
        re.compile(r"\\n"),
        re.compile(r"%\d+"),
        re.compile(r"%[sdif]"),
        re.compile(r"\{[a-zA-Z0-9_.-]+\}"),
        re.compile(r"<[A-Za-z_][A-Za-z0-9_]*(?::[^<>]+)?>"),
        re.compile(r"\b(?:if|en)\(s\[\d+\]\)"),
    ],
    "unity": [
        re.compile(r"\\n"),
        re.compile(r"\{[0-9a-zA-Z_.,:-]+\}"),
        re.compile(r"%\d+"),
        re.compile(r"%[sdif]"),
        re.compile(r"</?(?:color|size|b|i|material|quad|sprite|link)(?:=[^<>]+)?>", re.IGNORECASE),
    ],
}

# Soft / stylistic tokens (e.g., Japanese furigana <r...>...</r>) that translators
# legitimately drop or adapt when translating JP -> ZH.
SOFT_PATTERNS: Dict[str, List[Pattern[str]]] = {
    "adv": [
        re.compile(r"<r[^>]*>.*?</?r>"),
    ],
    "rpg": [
        re.compile(r"<r[^>]*>.*?</?r>"),
    ],
}


@dataclass
class TokenDiff:
    """Comparison result between source and translated control tokens."""

    missing_critical: List[str] = field(default_factory=list)
    extra_critical: List[str] = field(default_factory=list)
    missing_soft: List[str] = field(default_factory=list)

    @property
    def has_critical_mismatch(self) -> bool:
        return bool(self.missing_critical or self.extra_critical)


def _match_all(text: str, patterns: List[Pattern[str]]) -> List[str]:
    found: List[Tuple[int, str]] = []
    for pat in patterns:
        for m in pat.finditer(text):
            found.append((m.start(), m.group(0)))
    found.sort(key=lambda item: item[0])
    return [tok for _, tok in found]


def extract_critical_tokens(text: str, profile: str = "adv") -> List[str]:
    """Extract critical engine control tokens in order of appearance."""
    patterns = CRITICAL_PATTERNS.get(profile, CRITICAL_PATTERNS["adv"])
    return _match_all(text, patterns)


def extract_soft_tokens(text: str, profile: str = "adv") -> List[str]:
    """Extract soft/stylistic tokens (such as furigana ruby tags)."""
    patterns = SOFT_PATTERNS.get(profile, SOFT_PATTERNS["adv"])
    return _match_all(text, patterns)


def _counter_diff(expected: List[str], actual: List[str]) -> Tuple[List[str], List[str]]:
    c_exp = Counter(expected)
    c_act = Counter(actual)
    missing: List[str] = []
    extra: List[str] = []
    for tok, cnt in (c_exp - c_act).items():
        missing.extend([tok] * cnt)
    for tok, cnt in (c_act - c_exp).items():
        extra.extend([tok] * cnt)
    return missing, extra


def diff_tokens(source: str, translated: str, profile: str = "adv") -> TokenDiff:
    """Compare critical and soft control tokens between source and translation."""
    src_crit = extract_critical_tokens(source, profile)
    dst_crit = extract_critical_tokens(translated, profile)
    missing_crit, extra_crit = _counter_diff(src_crit, dst_crit)

    src_soft = extract_soft_tokens(source, profile)
    dst_soft = extract_soft_tokens(translated, profile)
    missing_soft, _ = _counter_diff(src_soft, dst_soft)

    return TokenDiff(
        missing_critical=missing_crit,
        extra_critical=extra_crit,
        missing_soft=missing_soft,
    )
