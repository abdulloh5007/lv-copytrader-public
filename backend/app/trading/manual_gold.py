"""Verify a single broker position explicitly enrolled by the operator."""
from __future__ import annotations


def matches_manual_gold(position, account, binding: dict | None) -> bool:
    if not isinstance(binding, dict) or account is None:
        return False
    try:
        return (int(position.magic) == 0
                and str(position.symbol).upper().startswith("XAUUSD")
                and int(account.login) == int(binding["login"])
                and str(account.server).casefold() == str(binding["server"]).casefold()
                and int(position.ticket) == int(binding["ticket"])
                and int(position.identifier) == int(binding["identifier"])
                and str(position.symbol) == binding["symbol"]
                and int(position.type) == int(binding["side"])
                and abs(float(position.price_open) - float(binding["entry"])) < 1e-8
                and 0 < float(position.volume) <= float(binding["volume"]))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
