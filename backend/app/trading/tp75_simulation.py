"""Independent USD paper account fed by Telegram entries and read-only gold quotes."""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import select

from app.ai.uz_gold_addon import addon_price
from app.ai.uz_gold_zone import entry_identity, parse_uz_gold_post
from app.db import get_setting, session_scope, set_setting
from app.models import AppSetting, Message, Source
from app.trading.lot_comparison import CANDLE_SECONDS, CHART_CONTEXT, add_candle, timestamp
from app.trading.performance import TZ, utc_start
from app.trading.signal_journal import ENTRY_LIMIT
from app.trading.symbols import _strip_suffix, server_time_offset
from app.util.logging import get_logger

log = get_logger(__name__)
CONTROL = "performance.tp75.control"
PREFIX = "performance.tp75.day."
ADDON_CONTROL = "performance.tp75_addons.control"
ADDON_PREFIX = "performance.tp75_addons.day."
STARTING_BALANCE = 1000.0
FEE_PER_LOT = 7
TAKE_PIPS = 75
STOP_PIPS = 50
TRAIL_STEP_PIPS = 20
TRAIL_DISTANCE_PIPS = 50
ENTRY_TOLERANCE = 2
STOP_BUFFER = .50
LEVELS = re.compile(r"(?<!\w)(?:tp|sl|тп|сл)(?=\b|\d)", re.I)


ADDON_ENTRY = re.compile(r"^\s*(\d{2,5}(?:\.\d+)?)\s*dalivka\b", re.I)


def storage_keys(include_addons: bool) -> tuple[str, str]:
    return (ADDON_CONTROL, ADDON_PREFIX) if include_addons else (CONTROL, PREFIX)


def entry_text(text: str) -> str:
    if ADDON_ENTRY.match(text or ""):
        return ""
    return LEVELS.split(text, maxsplit=1)[0].rstrip(" \t\r\n,;:–—-")


def plans_from_rows(rows) -> list:
    groups = defaultdict(list)
    for row in rows:
        groups[row.message_id].append(row)
    plans = []
    for revisions in groups.values():
        first = next((row for row in revisions if not row.catchup and (
            (parsed := parse_uz_gold_post(entry_text(row.text), quote=None)).kind == "entry"
            or parsed.reason == "missing_or_invalid_gold_quote"
        )), None)
        if first is None:
            continue
        receipt = timestamp(first.received_at)
        deleted = next((timestamp(row.deleted_at) for row in revisions if row.deleted_at), None)
        plans.append((str(first.message_id), receipt, deleted, [
            (row.id, timestamp(row.received_at), entry_text(row.text)) for row in revisions
            if not row.catchup and first.received_at <= row.received_at
            and timestamp(row.received_at) <= receipt + ENTRY_LIMIT
        ]))
    return sorted(plans, key=lambda plan: (plan[1], int(plan[0])))


def addon_plans_from_rows(rows, parents) -> list:
    grouped = defaultdict(list)
    for row in rows:
        if not row.catchup:
            grouped[row.message_id].append(row)
    linked = defaultdict(list)
    for row in parents:
        if not row.catchup:
            identity = entry_identity(entry_text(row.text))
            linked[row.message_id].append((timestamp(row.received_at), identity[0] if identity else None,
                                          timestamp(row.deleted_at) if row.deleted_at else None))
    plans = []
    for revisions in grouped.values():
        first = next((row for row in revisions if ADDON_ENTRY.match(row.text or "")), None)
        if first is None or first.reply_to_message_id not in linked:
            continue
        receipt = timestamp(first.received_at)
        deleted = next((timestamp(row.deleted_at) for row in revisions if row.deleted_at), None)
        versions = []
        for row in revisions:
            at = timestamp(row.received_at)
            if receipt <= at <= receipt + ENTRY_LIMIT:
                match = ADDON_ENTRY.match(row.text or "")
                versions.append((at, f"{match[1]} dalivka" if match else ""))
        plans.append((str(first.message_id), receipt, deleted, versions, linked[first.reply_to_message_id]))
    return sorted(plans, key=lambda plan: (plan[1], int(plan[0])))


def sizes(balance: float, pip: float, rate: float) -> tuple[float, float]:
    cents = round(balance * 100)
    total_steps = 2 * ((cents + 9999) // 20000)
    target = Decimal(str(round(balance * .10, 2))) / 2
    tp_per_step = Decimal(str(round(TAKE_PIPS * pip * rate - FEE_PER_LOT, 8))) / 100
    if tp_per_step <= 0:
        return 0.0, 0.0
    first_steps = int((target / tp_per_step).to_integral_value(rounding=ROUND_CEILING))
    if not 0 < first_steps < total_steps:
        return 0.0, 0.0
    return first_steps / 100, (total_steps - first_steps) / 100


def new_day(opening: float, start: float, ref) -> dict:
    lots = sizes(opening, ref.pip_size, ref.contract_size)
    return {"opening": opening, "target": round(opening * .10, 2), "net": 0., "lots": lots,
            "pip": ref.pip_size, "rate": ref.contract_size, "point": ref.trade_tick_size,
            "symbol": ref.name, "through": start, "signals": [], "consumed": [], "entry_cache": {},
            "full_stops": 0, "reached": False, "last_quote": None, "bid": [], "ask": []}


def open_signal(state: dict, at: float, side: str, entry: float, *, addon: bool = False) -> dict:
    sign = 1 if side == "buy" else -1
    stop = round(entry - sign * STOP_PIPS * state["pip"], 8)
    volumes = state["lots"][1:] if addon else state["lots"]
    return {"side": side, "entry": entry, "opened_at": at, "stop_moves": [], "trail_move": None,
            "orders": [{"lots": lots, "sl": stop, "initial_sl": stop,
                        "tp": round(entry + sign * TAKE_PIPS * state["pip"], 8) if index == 0 else None,
                        "best_pips": 0., "result": None} for index, lots in enumerate(volumes)]}


def pnl(state: dict, order: dict, move: float) -> float:
    return (move * state["rate"] - FEE_PER_LOT) * order["lots"]


def close_order(state: dict, order: dict, move: float, at: float, quote: float, reason: str,
                level: float | None = None) -> None:
    amount = pnl(state, order, move)
    order["result"] = {"at": at, "price": quote, "gross": round(move * state["rate"] * order["lots"], 6),
                       "net": round(amount, 6), "fee": round(FEE_PER_LOT * order["lots"], 6),
                       "cause": reason, "level": level}
    state["net"] += amount


def move_stop(signal: dict, order: dict, sign: int, at: float, level: float, reason: str) -> None:
    if (level - order["sl"]) * sign > 1e-8:
        order["sl"] = round(level, 8)
        signal["stop_moves"].append({"at": at, "price": order["sl"], "cause": reason})


def price_signal(state: dict, signal: dict, at: float, bid: float, ask: float, *,
                 finish: bool = False, addon_mark: float = 0.) -> None:
    sign = 1 if signal["side"] == "buy" else -1
    quote = bid if sign == 1 else ask
    move = (quote - signal["entry"]) * sign
    first, runner = signal["orders"]
    marked = state["net"] + addon_mark + sum(pnl(state, order, move) for order in signal["orders"] if not order["result"])
    initial_stops = 0
    for order in signal["orders"]:
        if order["result"]:
            continue
        order["best_pips"] = max(order["best_pips"], round(move / state["pip"], 1))
        if finish:
            close_order(state, order, move, at, quote, "day_end")
        elif (quote - order["sl"]) * sign <= 1e-8:
            initial = order["sl"] == order["initial_sl"]
            initial_stops += int(initial)
            cause = "sl" if initial else signal["stop_moves"][-1]["cause"]
            close_order(state, order, move, at, quote, cause, order["sl"])
    state["full_stops"] += int(initial_stops == 2)
    if finish:
        return
    if first["result"] is None and (quote - first["tp"]) * sign >= -1e-8:
        close_order(state, first, move, at, quote, "tp", first["tp"])
        if runner["result"] is None:
            move_stop(signal, runner, sign, at, signal["entry"] + sign * FEE_PER_LOT / state["rate"], "breakeven")
    if first["result"] is None:
        return
    if marked >= state["target"] - 1e-8:
        state["reached"] = True
        if runner["result"] is None:
            needed = ((state["target"] - state["net"]) / runner["lots"] + FEE_PER_LOT) / state["rate"]
            point = state["point"]
            floor = sign * math.ceil((sign * signal["entry"] + needed) / point - 1e-8) * point
            if (quote - floor) * sign >= STOP_BUFFER - 1e-8:
                move_stop(signal, runner, sign, at, floor, "day_goal")
    if runner["result"] is None and (pnl(state, runner, move) >= .4 * state["target"] or state["reached"]):
        prior = signal["trail_move"]
        if prior is None or move >= prior + TRAIL_STEP_PIPS * state["pip"] - 1e-8:
            signal["trail_move"] = move
            level = signal["entry"] + sign * (move - TRAIL_DISTANCE_PIPS * state["pip"])
            move_stop(signal, runner, sign, at, level, "trailing")


def active_signal(state: dict, collection: str = "signals") -> dict | None:
    signals = state.get(collection, [])
    return signals[-1] if signals and any(order["result"] is None for order in signals[-1]["orders"]) else None


def price_addon(state: dict, signal: dict, at: float, bid: float, ask: float, *, finish: bool = False) -> float:
    order = signal["orders"][0]
    sign = 1 if signal["side"] == "buy" else -1
    quote = bid if sign == 1 else ask
    move = (quote - signal["entry"]) * sign
    order["best_pips"] = max(order["best_pips"], round(move / state["pip"], 1))
    if finish:
        close_order(state, order, move, at, quote, "day_end")
    elif (quote - order["sl"]) * sign <= 1e-8:
        close_order(state, order, move, at, quote, "sl", order["sl"])
    elif (quote - order["tp"]) * sign >= -1e-8:
        close_order(state, order, move, at, quote, "tp", order["tp"])
    else:
        return pnl(state, order, move)
    return 0.


def replay_addon_entries(state: dict, plans: list, consumed: set, at: float, bid: float, ask: float) -> list:
    due = []
    for plan in plans:
        key, receipt, deleted, versions, parent = plan
        if at < receipt:
            due.append(plan)
            continue
        if at > receipt + ENTRY_LIMIT or (deleted is not None and at >= deleted):
            continue
        parent_version = next((version for version in reversed(parent) if version[0] <= at), None)
        text = next((text for when, text in reversed(versions) if when <= at), "")
        if parent_version is None or (parent_version[2] is not None and at >= parent_version[2]):
            continue
        side = parent_version[1]
        level = addon_price(text, reference=(bid + ask) / 2)
        entry = ask if side == "buy" else bid
        if side not in ("buy", "sell") or level is None or abs(entry - level) > ENTRY_TOLERANCE + 1e-8:
            due.append(plan)
            continue
        consumed.add(key)
        if active_signal(state, "addons") is None:
            signal = open_signal(state, at, side, entry, addon=True)
            state.setdefault("addons", []).append(signal)
            price_addon(state, signal, at, bid, ask)
    return due


def replay(state: dict, plans: list, ticks: list, through: float, offset: float, *,
           addon_plans=()) -> None:
    consumed = set(state["consumed"])
    pending = [plan for plan in plans if plan[0] not in consumed and plan[1] + ENTRY_LIMIT > state["through"]]
    pending_addons = [plan for plan in addon_plans if plan[0] not in consumed and plan[1] + ENTRY_LIMIT > state["through"]]
    for stamp, bid, ask in ticks:
        at = stamp / 1000 - offset
        if not state["through"] < at <= through or bid is None or ask is None or not 0 < bid <= ask or not math.isfinite(ask):
            continue
        bucket = math.floor(at / CANDLE_SECONDS) * CANDLE_SECONDS
        add_candle(state["bid"], bucket, bid)
        add_candle(state["ask"], bucket, ask)
        state["last_quote"] = [at, bid, ask]
        active = active_signal(state)
        addon = active_signal(state, "addons")
        addon_mark = price_addon(state, addon, at, bid, ask) if addon else 0.
        if active is not None:
            price_signal(state, active, at, bid, ask, addon_mark=addon_mark)
        elif addon and state["net"] + addon_mark >= state["target"] - 1e-8:
            state["reached"] = True
        if state["reached"] or state["full_stops"] >= 2 or min(state["lots"]) <= 0:
            continue
        due = []
        for plan in pending:
            key, receipt, deleted, versions = plan
            if at < receipt:
                due.append(plan)
                continue
            if at > receipt + ENTRY_LIMIT or (deleted is not None and at >= deleted):
                state["entry_cache"].pop(key, None)
                continue
            version, _, text = next(item for item in reversed(versions) if item[1] <= at)
            cached = state["entry_cache"].get(key)
            if cached is None or cached[0] != version:
                post = parse_uz_gold_post(text, quote=(bid + ask) / 2, fallback_levels=True)
                cached = [version, post.side if post.kind == "entry" else None, post.zone]
                state["entry_cache"][key] = cached
            _, side, zone = cached
            entry = ask if side == "buy" else bid
            if side not in ("buy", "sell") or (zone and not zone[0]-ENTRY_TOLERANCE <= entry <= zone[1]+ENTRY_TOLERANCE):
                due.append(plan)
                continue
            consumed.add(key)
            state["entry_cache"].pop(key, None)
            risk = sum(state["lots"]) * (STOP_PIPS * state["pip"] * state["rate"] + FEE_PER_LOT)
            if active is None and state["opening"] + state["net"] >= risk:
                active = open_signal(state, at, side, entry)
                state["signals"].append(active)
                price_signal(state, active, at, bid, ask, addon_mark=addon_mark)
        pending = due
        if pending_addons and not state["reached"] and state["full_stops"] < 2:
            pending_addons = replay_addon_entries(state, pending_addons, consumed, at, bid, ask)
    state["consumed"] = sorted(consumed)
    state["through"] = through


async def advance(runtime, now: float, *, include_addons: bool = False) -> None:
    control_key, prefix = storage_keys(include_addons)
    today = datetime.fromtimestamp(now, TZ).date()
    async with session_scope() as session:
        control = await get_setting(session, control_key)
        if control is None:
            baseline = await get_setting(session, CONTROL, {}) if include_addons else {}
            source = baseline.get("source")
            if source is None:
                source = await session.scalar(select(Source.id).where(Source.is_active.is_(True), Source.kind == "telegram").order_by(Source.id))
            if source is None:
                return
            start = runtime.settings.PERFORMANCE_TP75_START_DATE or today
            start = baseline.get("start") or max(start, runtime.settings.PERFORMANCE_START_DATE or start).isoformat()
            control = {"start": start, "day": start, "source": source, "balance": STARTING_BALANCE}
            await set_setting(session, control_key, control)
        day = date.fromisoformat(control["day"])
        if day > today:
            return
        key = prefix + day.isoformat()
        state = await get_setting(session, key)
        start = timestamp(utc_start(day))
        boundary = timestamp(utc_start(day + timedelta(days=1)))
        message_fields = (Message.id, Message.message_id, Message.received_at, Message.text,
                          Message.catchup, Message.deleted_at, Message.reply_to_message_id)
        source_rows = select(*message_fields).where(Message.source_id == control["source"])
        rows = (await session.execute(source_rows.where(Message.received_at >= utc_start(day),
            Message.received_at < utc_start(day + timedelta(days=1))).order_by(Message.received_at, Message.id))).all()
        parent_ids = {row.reply_to_message_id for row in rows if include_addons
                      and row.reply_to_message_id and ADDON_ENTRY.match(row.text or "")}
        parents = (await session.execute(source_rows.where(Message.message_id.in_(parent_ids))
                   .order_by(Message.received_at, Message.id))).all() if parent_ids else []
    plans = plans_from_rows(rows)
    addons = addon_plans_from_rows(rows, parents) if parents else []
    candidates = sorted([*plans, *addons], key=lambda plan: plan[1])
    if state is None:
        if not candidates:
            if day < today:
                async with session_scope() as session:
                    await set_setting(session, control_key, {**control, "day": (day + timedelta(days=1)).isoformat()})
            return
        refs = await runtime.resolver.candidates("XAUUSD")
        ref = next((ref for ref in refs if _strip_suffix(ref.name.upper()) == "XAUUSD" and ref.currency_profit == "USD"
                    and ref.pip_size > 0 and ref.contract_size > 0 and ref.trade_tick_size > 0 and ref.tradable), None)
        if ref is None:
            return
        state = new_day(control["balance"], max(start - .001, math.floor(candidates[0][1]) - CHART_CONTEXT - .001), ref)
    end = min(boundary - .001, math.floor(now) - 2)
    active = active_signal(state) or active_signal(state, "addons")
    future = [plan for plan in candidates if plan[1] + ENTRY_LIMIT > state["through"] and plan[0] not in state["consumed"]]
    waiting = not state["reached"] and state["full_stops"] < 2 and min(state["lots"]) > 0
    if state["through"] < end and (active or (waiting and future)):
        offset = await server_time_offset(runtime.rpc, runtime.resolver)
        left = math.floor(state["through"] + offset)
        if not active:
            left = max(left, math.floor(future[0][1] + offset) - CHART_CONTEXT)
        right = min(math.ceil(end + offset), left + 900)
        if right <= left:
            return
        ticks = await runtime.rpc.copy_quote_ticks(state["symbol"], left, right)
        if ticks is None:
            return
        replay(state, plans, ticks, min(end, right - offset - .001), offset, addon_plans=addons)
    elif day < today:
        state["through"] = end
    else:
        return
    async with session_scope() as session:
        if day < today and state["through"] >= boundary - .001:
            active = active_signal(state)
            addon = active_signal(state, "addons")
            if state["last_quote"]:
                if active:
                    price_signal(state, active, *state["last_quote"], finish=True)
                if addon:
                    price_addon(state, addon, *state["last_quote"], finish=True)
            await set_setting(session, control_key, {**control, "day": (day + timedelta(days=1)).isoformat(),
                              "balance": round(state["opening"] + round(state["net"], 2), 2)})
        await set_setting(session, key, state)


async def watch(runtime) -> None:
    while True:
        now = time.time()
        for include_addons in (False, True):
            try:
                await advance(runtime, now, include_addons=include_addons)
            except Exception:
                log.exception("tp75_simulation_refresh_failed include_addons=%s", include_addons)
        await asyncio.sleep(4)


async def public_days(start: date, end: date, *, include_addons: bool = False) -> tuple[str | None, dict]:
    control_key, prefix = storage_keys(include_addons)
    async with session_scope() as session:
        control = await get_setting(session, control_key, {})
        rows = (await session.execute(select(AppSetting.key, AppSetting.value).where(
            AppSetting.key.between(prefix + start.isoformat(), prefix + end.isoformat()),
            AppSetting.is_secret.is_(False),
        ))).all()
    days = {}
    for key, raw in rows:
        state = json.loads(raw)
        addons = state.get("addons", [])
        signals = [(signal, "entry") for signal in state["signals"]] + [(signal, "addon") for signal in addons]
        if not signals:
            continue
        days[key.removeprefix(prefix)] = {**{field: state[field] for field in ("opening", "target", "reached", "full_stops")},
            "net": round(state["net"], 2), "balance": round(state["opening"] + round(state["net"], 2), 2),
            "addons_net": round(sum(signal["orders"][0]["result"]["net"] for signal in addons
                                   if signal["orders"][0]["result"]), 2),
            "signals": [{"kind": kind, "side": signal["side"], "entry": signal["entry"], "opened_at": signal["opened_at"],
                         "orders": signal["orders"], "stop_moves": signal["stop_moves"]}
                         for signal, kind in sorted(signals, key=lambda item: item[0]["opened_at"])]}
    return control.get("start"), days


async def public_chart(day: date, *, include_addons: bool = False) -> dict | None:
    _, prefix = storage_keys(include_addons)
    async with session_scope() as session:
        state = await get_setting(session, prefix + day.isoformat())
    if not state or not (state["signals"] or state.get("addons")):
        return None
    return {"bid": state["bid"], "ask": state["ask"], "interval": CANDLE_SECONDS}
