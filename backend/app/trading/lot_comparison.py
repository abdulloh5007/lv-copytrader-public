"""Read-only 0.02-lot replay of recorded gold entries against each day's profit goal."""
from __future__ import annotations

import asyncio
import json
import math
import time
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import or_, select

from app.db import get_setting, session_scope, set_setting
from app.models import AppSetting, Trade
from app.trading.performance import TZ, utc_start
from app.trading.symbols import _strip_suffix, server_time_offset
from app.util.logging import get_logger

log = get_logger(__name__)
PREFIX = "performance.lot_comparison."
BALANCE_PREFIX = "performance.daily_balance."
VOLUME = 0.02
STOP_PIPS = 75
TARGET_PERCENT = 20
CANDLE_SECONDS = 60
CHART_CONTEXT = 15 * 60


def timestamp(value: datetime) -> float:
    return value.replace(tzinfo=UTC).timestamp() if value.tzinfo is None else value.timestamp()


def chart_start(plans: list) -> int:
    return math.floor((plans[0][1] - CHART_CONTEXT) / CANDLE_SECONDS) * CANDLE_SECONDS


def new_day(plans: list, target: float, ref) -> dict:
    start = chart_start(plans)
    return {"plans": plans, "opened": [], "target": target, "net": 0.0, "reached": False,
            "through": start, "candle_through": start, "interval": CANDLE_SECONDS,
            "pip": ref.pip_size, "gain": VOLUME * ref.trade_tick_value / ref.trade_tick_size,
            "loss": VOLUME * (ref.trade_tick_value_loss or ref.trade_tick_value) / ref.trade_tick_size,
            "bid": [], "ask": []}


def add_candle(candles: list, bucket: int, price: float) -> None:
    if not candles or candles[-1][0] != bucket:
        candles.append([bucket, price, price, price, price])
    else:
        candle = candles[-1]
        candle[2] = max(price, candle[2])
        candle[3] = min(price, candle[3])
        candle[4] = price


def replay(day: dict, ticks: list, horizon: float, offset: float) -> None:
    opened = day["opened"]
    waiting = iter(day["plans"][len(opened):] if not day["reached"] else ())
    next_plan = next(waiting, None)
    active = [trade for trade in opened if trade["result"] is None]
    for stamp, bid, ask in ticks:
        at = stamp / 1000 - offset
        if at > horizon or bid is None or ask is None or not 0 < bid <= ask or not math.isfinite(ask):
            continue
        if at > day["candle_through"]:
            bucket = math.floor(at / CANDLE_SECONDS) * CANDLE_SECONDS
            add_candle(day["bid"], bucket, bid)
            add_candle(day["ask"], bucket, ask)
        if at <= day["through"]:
            continue
        while next_plan is not None and not day["reached"] and next_plan[1] <= at:
            _, opened_at, side, entry = next_plan
            sign = 1 if side == "buy" else -1
            trade = {"opened_at": opened_at, "side": side, "entry": entry, "best_pips": 0,
                     "sl": round(entry - sign * STOP_PIPS * day["pip"], 8), "tp": None, "result": None}
            opened.append(trade)
            active.append(trade)
            next_plan = next(waiting, None)
        if not active:
            continue
        marks = []
        for trade in active:
            sign = 1 if trade["side"] == "buy" else -1
            quote = bid if sign == 1 else ask
            move = (quote - trade["entry"]) * sign
            gross = round(move * (day["gain"] if move >= 0 else day["loss"]), 2)
            trade["best_pips"] = max(trade["best_pips"], round(move / day["pip"], 1))
            marks.append((trade, sign, quote, gross, (quote - trade["sl"]) * sign <= 1e-9))
        marked_total = round(day["net"] + sum(mark[3] for mark in marks), 2)
        reached = marked_total >= day["target"]
        for trade, sign, quote, gross, stopped in marks:
            required = day["target"] - (marked_total - gross)
            rate = day["gain"] if required >= 0 else day["loss"]
            trade["tp"] = round(trade["entry"] + sign * required / rate, 8)
            if stopped or reached:
                trade["result"] = {"at": at, "price": quote, "gross": gross, "cause": "sl" if stopped else "tp"}
                day["net"] = round(day["net"] + gross, 2)
        if reached or any(mark[4] for mark in marks):
            active = [trade for trade in active if trade["result"] is None]
        if reached:
            day["reached"] = True
            day["reached_at"] = at
    day["through"] = max(day["through"], horizon)
    day["candle_through"] = max(day["candle_through"], horizon)


async def opening_balance(runtime, day: date, tickets: set[int], offset: float, now: float) -> float | None:
    """Prefer the saved trading baseline. For older days, verify the account and unwind its deals."""
    from app.trading.daily_target import STATE_KEY

    async with session_scope() as session:
        archived = await get_setting(session, BALANCE_PREFIX + day.isoformat(), {})
        current = await get_setting(session, STATE_KEY, {})
        binding = await get_setting(session, "trading.account_binding", {})
    if archived.get("currency") == runtime.settings.PERFORMANCE_CURRENCY:
        return float(archived["balance"])
    account = await runtime.rpc.account_info()
    if (account is None or str(account.currency) != runtime.settings.PERFORMANCE_CURRENCY
            or int(account.login) != binding.get("login")
            or str(account.server).casefold() != str(binding.get("server", "")).casefold()):
        return None
    if current.get("date") == day.isoformat() and current.get("account") == f"{account.login}@{account.server}":
        return float(current["balance"])
    start = timestamp(utc_start(day)) + offset
    deals = await runtime.rpc.history_deals_get(start, now + offset + 86400)
    if deals is None or not tickets.intersection(int(deal.position_id) for deal in deals):
        return None
    latest = await runtime.rpc.account_info()
    if (latest is None or latest.balance != account.balance or latest.login != account.login
            or latest.server != account.server):
        return None
    # MT5 credit is separate from account balance (DEAL_TYPE_CREDIT = 3).
    delta = sum(float(deal.profit) + float(deal.swap) + float(deal.commission) + float(getattr(deal, "fee", 0))
                for deal in deals if float(deal.time) >= start and int(deal.type) != 3)
    return round(float(account.balance) - delta, 2)


async def advance(runtime, now: float) -> None:
    config = runtime.settings
    today = datetime.fromtimestamp(now, TZ).date()
    since = max(min(today - timedelta(days=7), today.replace(day=1)), config.PERFORMANCE_START_DATE or today)
    async with session_scope() as session:
        rows = (await session.execute(select(Trade.id, Trade.ticket, Trade.opened_at, Trade.symbol,
                                             Trade.side, Trade.entry_price).where(
            Trade.kind == "position", Trade.external.is_(False), Trade.volume == 0.01,
            Trade.signal_ref.is_not(None), Trade.status.in_(("open", "closed")),
            or_(Trade.magic == config.MAGIC_NUMBER, Trade.operator_gold_binding.is_not(None)),
            Trade.opened_at >= utc_start(since), Trade.entry_price > 0,
        ).order_by(Trade.opened_at, Trade.id))).all()
    by_day = defaultdict(list)
    for row in rows:
        if _strip_suffix(row.symbol.upper()) == "XAUUSD" and row.side in ("buy", "sell"):
            by_day[datetime.fromtimestamp(timestamp(row.opened_at), TZ).date()].append(row)
    offset = None
    for day, entries in by_day.items():
        # Broker symbol aliases can reflect a different account. Each replay has one quote stream.
        symbols = {row.symbol for row in entries}
        if len(symbols) != 1:
            continue
        symbol = symbols.pop()
        plans = [[row.id, timestamp(row.opened_at), row.side, row.entry_price] for row in entries]
        key = PREFIX + day.isoformat()
        async with session_scope() as session:
            state = await get_setting(session, key)
        if state is None:
            if offset is None:
                offset = await server_time_offset(runtime.rpc, runtime.resolver)
            balance = await opening_balance(runtime, day, {row.ticket for row in entries}, offset, now)
            if balance is None or not math.isfinite(balance) or balance <= 0:
                continue
            ref = await runtime.resolver.get(symbol)
            if min(ref.pip_size, ref.trade_tick_size, ref.trade_tick_value) <= 0:
                continue
            state = new_day(plans, round(balance * TARGET_PERCENT / 100, 2), ref)
            state["opening"] = balance
        else:
            cutoff = state.get("reached_at", state["through"])
            before = [plan for plan in state["plans"] if plan[1] <= cutoff]
            after = [plan for plan in plans if plan[1] <= cutoff]
            if before != after:
                ref = await runtime.resolver.get(symbol)
                opening = state.get("opening")
                state = new_day(plans, state["target"], ref)
                if opening is not None:
                    state["opening"] = opening
            state["plans"] = plans
        if state.get("interval") != CANDLE_SECONDS:
            # Rebuild minute candles from quotes without re-evaluating completed trades.
            state.update(interval=CANDLE_SECONDS, candle_through=chart_start(plans), bid=[], ask=[])
        end = min(timestamp(utc_start(day + timedelta(days=1))), math.floor(now) - 2)
        opened = state["opened"]
        if opened and (state["reached"] or (len(opened) == len(plans) and all(trade["result"] for trade in opened))):
            end = min(end, math.ceil(max(trade["result"]["at"] for trade in opened)) + CHART_CONTEXT)
        cursor = min(state["through"], state["candle_through"])
        if end - cursor < (5 if day == today else 1):
            continue
        if offset is None:
            offset = await server_time_offset(runtime.rpc, runtime.resolver)
        left = math.floor(cursor + offset)
        right = min(math.floor(end + offset), left + 900)
        ticks = await runtime.rpc.copy_quote_ticks(symbol, left, right)
        if ticks is None:
            continue
        replay(state, ticks, right - offset, offset)
        async with session_scope() as session:
            await set_setting(session, key, state)


async def watch(runtime) -> None:
    while True:
        try:
            await advance(runtime, time.time())
        except Exception:
            log.exception("lot_comparison_refresh_failed")
        await asyncio.sleep(3)


async def public_days(start: date, today: date) -> dict:
    async with session_scope() as session:
        rows = (await session.execute(select(AppSetting.key, AppSetting.value).where(
            AppSetting.key.between(PREFIX + start.isoformat(), PREFIX + today.isoformat()),
            AppSetting.is_secret.is_(False),
        ))).all()
    days = {}
    for key, raw in rows:
        state = json.loads(raw)
        item = {field: state[field] for field in ("target", "opened", "reached", "pip")}
        opening = state.get("opening")
        if opening is not None:
            item["balance"] = round(opening + state["net"], 2)
        days[key.removeprefix(PREFIX)] = item
    return days


async def public_chart(day: date) -> dict | None:
    async with session_scope() as session:
        state = await get_setting(session, PREFIX + day.isoformat())
    if not state:
        return None
    return {"bid": state["bid"], "ask": state["ask"], "interval": state.get("interval", 300)}
