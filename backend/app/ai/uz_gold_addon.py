"""Recognition and price checks for a channel's explicit add-on instruction.

This module never sends an order. Linking to the original broker position,
deduplication, protection and all broker checks are the executor's job.
"""
from __future__ import annotations

import math
import re

_PRICE = r'\d{2,5}(?:\.\d+)?'
_LEVEL = re.compile(rf'\btp\s*[:=]?\s*(?P<tp>{_PRICE})|\bsl\s*[:=]?\s*(?P<sl>{_PRICE})|'
                    rf'(?P<before>{_PRICE})\s*sl\b', re.I)
_ADDON = re.compile(
    r'^\s*(?P<price>\d{2,5}(?:\.\d+)?)\s*dalivka'
    r'(?:\s+(?:minimal|min)\s+risk)?'
    rf'(?P<levels>(?:\s+(?:{_PRICE}\s*sl\b|sl\s*[:=]?\s*{_PRICE}|tp\s*[:=]?\s*{_PRICE})){{0,2}})'
    r'\s*[.!‼️✅]*\s*$', re.I
)


def is_addon_post(text: str) -> bool:
    return _ADDON.fullmatch(text or '') is not None


def _resolve_price(raw: str, reference: float, *, max_distance: float = 30) -> float | None:
    if not math.isfinite(reference) or reference <= 0:
        return None
    if '.' in raw or len(raw) >= 4:
        result = float(raw)
    else:
        modulus = 10 ** len(raw)
        base = int(reference // modulus) * modulus + int(raw)
        candidates = sorted((abs(value - reference), value)
                            for value in (base - modulus, base, base + modulus) if value > 0)
        if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
            return None
        result = float(candidates[0][1])
    return result if 0 < result and abs(result - reference) <= max_distance else None


def addon_price(text: str, *, reference: float) -> float | None:
    """Resolve an explicit add-on price without guessing its direction."""
    match = _ADDON.fullmatch(text or '')
    return _resolve_price(match.group('price'), reference) if match else None


def addon_channel_stop(text: str, *, reference: float) -> float | None:
    """Resolve an explicitly printed stop against the add-on entry zone."""
    match = _ADDON.fullmatch(text or '')
    if not match:
        raise ValueError('invalid add-on post')
    stops = [level['sl'] or level['before'] for level in _LEVEL.finditer(match['levels']) if level['tp'] is None]
    if not stops:
        return None
    if len(stops) != 1:
        raise ValueError('ambiguous add-on stop')
    stop = _resolve_price(stops[0], reference)
    if stop is None:
        raise ValueError('ambiguous add-on stop')
    return stop


def addon_channel_target(text: str, *, reference: float) -> float | None:
    """Resolve a TP supplied on the add-on before using the parent signal's TP."""
    match = _ADDON.fullmatch(text or '')
    if not match:
        raise ValueError('invalid add-on post')
    targets = [level['tp'] for level in _LEVEL.finditer(match['levels']) if level['tp'] is not None]
    if not targets:
        return None
    if len(targets) != 1:
        raise ValueError('ambiguous add-on target')
    raw = targets[0]
    target = _resolve_price(raw, reference, max_distance=250 if '.' in raw or len(raw) >= 4 else 30)
    if target is None:
        raise ValueError('ambiguous add-on target')
    return target
