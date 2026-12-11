"""Independent USD paper account fed by Telegram entries and read-only gold quotes."""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import OrderedDict, defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from types import SimpleNamespace

from sqlalchemy import select

from app.ai.uz_gold_addon import addon_price
from app.ai.uz_gold_zone import entry_identity, is_explicit_reentry, parse_uz_gold_post
from app.db import get_setting, session_scope, set_setting
from app.models import AppSetting, Message, Run, RunStep, Source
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
PREVIOUS_CLASSIC_CONTROL = "performance.tp200.v2.control"
CLASSIC_CONTROL = "performance.tp200.v3.control"
CLASSIC_PREFIX = "performance.tp200.v3.day."
CLASSIC_HISTORY_DAYS = 14
CLASSIC_LOT = .10
CLASSIC_SMALL_LOT = .01
CLASSIC_STOP_PIPS = 100
CLASSIC_TAKE_PIPS = 200
TRADE_CHART_BEFORE = 50
TRADE_CHART_AFTER = 20
CHART_TICK_BLOCK = 900
STARTING_BALANCE = 1000.0
FEE_PER_LOT = 7
TAKE_PIPS = 75
REMAINDER_TAKE_MAX_PIPS = 76
STOP_PIPS = 50
TRAIL_STEP_PIPS = 20
TRAIL_DISTANCE_PIPS = 50
ENTRY_TOLERANCE = 2
STOP_BUFFER = .50
LEVELS = re.compile(r"(?<!\w)(?:tp|sl|тп|сл)(?=\b|\d)", re.I)


ADDON_ENTRY = re.compile(r"^\s*(\d{2,5}(?:\.\d+)?)\s*dalivka\b", re.I)


def storage_keys(include_addons: bool, *, classic: bool = False) -> tuple[str, str]:
    if classic:
        return CLASSIC_CONTROL, CLASSIC_PREFIX
    return (ADDON_CONTROL, ADDON_PREFIX) if include_addons else (CONTROL, PREFIX)


def entry_text(text: str, *, include_reentries: bool = True) -> str:
    if ADDON_ENTRY.match(text or ""):
        return ""
    entry = LEVELS.split(text, maxsplit=1)[0].rstrip(" \t\r\n,;:–—-")
    return "" if not include_reentries and is_explicit_reentry(entry) else entry


def plans_from_rows(rows, *, include_reentries: bool, interpretations: dict | None = None) -> list:
    groups = defaultdict(list)
    interpreted = {}
    for row in rows:
        groups[row.message_id].append(row)
        if interpretations and row.id in interpretations:
            interpreted[row.message_id, row.text] = interpretations[row.id]
    plans = []
    for revisions in groups.values():
        entries = [(row, entry_text(interpreted.get((row.message_id, row.text), row.text),
                                    include_reentries=include_reentries))
                   for row in revisions if not row.catchup]
        first = next((row for row, text in entries if (
            (parsed := parse_uz_gold_post(text, quote=None)).kind == "entry"
            or parsed.reason == "missing_or_invalid_gold_quote"
        )), None)
        if first is None:
            continue
        receipt = timestamp(first.received_at)
        deleted = next((timestamp(row.deleted_at) for row in revisions if row.deleted_at), None)
        plans.append((str(first.message_id), receipt, deleted, [
            (row.id, timestamp(row.received_at), text) for row, text in entries
            if first.received_at <= row.received_at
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


def close_plans_from_rows(rows) -> list:
    groups = defaultdict(list)
    for row in rows:
        if not row.catchup:
            groups[row.message_id].append(row)
    plans = []
    for revisions in groups.values():
        versions = []
        for row in revisions:
            target = str(row.reply_to_message_id) if row.reply_to_message_id and (
                parse_uz_gold_post(row.text, quote=None).action == "close_at_break_even_request"
            ) else None
            versions.append((timestamp(row.received_at), target))
        receipt = next((at for at, target in versions if target), None)
        if receipt is not None:
            deleted = next((timestamp(row.deleted_at) for row in revisions if row.deleted_at), None)
            plans.append((str(revisions[0].message_id), receipt, deleted, versions))
    return sorted(plans, key=lambda plan: (plan[1], int(plan[0])))


def close_matches(active: dict, target: str, at: float, entries: dict) -> bool:
    opened_id = active["signal_id"]
    original = entries.get(opened_id)
    if opened_id == target:
        return not original or original[2] is None or at < original[2]
    repost = entries.get(target)
    if not original or not repost or int(target) <= int(opened_id):
        return False
    _, before, removed, old_versions = original
    _, after, cancelled, new_versions = repost
    if (removed is None or not before < removed <= after <= at or after - before > 1800
            or after - removed > 120 or (cancelled is not None and cancelled <= at)):
        return False
    if any(int(opened_id) < int(key) < int(target) and entry[1] <= at for key, entry in entries.items()):
        return False
    old_text = next(text for _, when, text in reversed(old_versions) if when <= removed)
    new_text = next(text for _, when, text in reversed(new_versions) if when <= at)
    quote = active["entry"]
    previous = parse_uz_gold_post(old_text, quote=quote, fallback_levels=True)
    current = parse_uz_gold_post(new_text, quote=quote, fallback_levels=True)
    return previous.kind == current.kind == "entry" and previous.side == current.side == active["side"] and (
        previous.zone is not None and previous.zone == current.zone
    )


def apply_close_requests(state: dict, active: list[dict], pending: list, entries: dict,
                         consumed: set, at: float, bid: float, ask: float) -> list:
    due = []
    for key, receipt, deleted, versions in pending:
        if receipt > at:
            due.append((key, receipt, deleted, versions))
            continue
        if at > receipt + ENTRY_LIMIT or (deleted is not None and at >= deleted):
            continue
        target = next(target for when, target in reversed(versions) if when <= at)
        if target is None:
            due.append((key, receipt, deleted, versions))
            continue
        consumed.add(key)
        for signal in active:
            if not close_matches(signal, target, at, entries):
                continue
            sign = 1 if signal["side"] == "buy" else -1
            quote = bid if sign == 1 else ask
            for order in signal["orders"]:
                if order["result"] is None:
                    close_order(state, order, (quote - order["entry"]) * sign, at, quote, "channel_close")
    return due


def sizes(balance: float, pip: float, rate: float) -> tuple[float, float]:
    target = Decimal(str(round(balance * .10, 2))) / 2
    tp_per_step = Decimal(str(round(TAKE_PIPS * pip * rate - FEE_PER_LOT, 8))) / 100
    if target <= 0 or tp_per_step <= 0:
        return 0.0, 0.0
    steps = int((target / tp_per_step).to_integral_value(rounding=ROUND_CEILING))
    lots = steps / 100
    return lots, lots


def new_day(opening: float, start: float, ref, *, classic: bool = False) -> dict:
    lots = (CLASSIC_LOT, CLASSIC_LOT) if classic else sizes(opening, ref.pip_size, ref.contract_size)
    return {"opening": opening, "target": None if classic else round(opening * .10, 2), "net": 0., "lots": lots,
            "pip": ref.pip_size, "rate": ref.contract_size, "point": ref.trade_tick_size,
            "symbol": ref.name, "through": start, "signals": [], "consumed": [], "entry_cache": {},
            "pending_limits": {},
            "full_stops": 0, "reached": False, "last_quote": None, "bid": [], "ask": []}


def remaining_pair(state: dict) -> tuple[float, float]:
    """Return lots per leg and the first take-profit distance in price units."""
    if state["target"] is None:
        return CLASSIC_LOT, CLASSIC_TAKE_PIPS * state["pip"]
    normal = TAKE_PIPS * state["pip"]
    opening_lots = state["lots"][0]
    realized = round(state["net"], 2)
    if realized <= 0.0 or opening_lots <= 0.0:
        return opening_lots, normal
    half_remaining = max(0., state["target"] - realized) / 2
    max_move = REMAINDER_TAKE_MAX_PIPS * state["pip"]
    per_step = (max_move * state["rate"] - FEE_PER_LOT) * .01
    if per_step <= 0:
        return opening_lots, normal
    steps = max(1, math.ceil(half_remaining / per_step - 1e-8))
    lots = min(steps / 100, opening_lots)
    return lots, (half_remaining / lots + FEE_PER_LOT) / state["rate"]


def take_level(state: dict, entry: float, sign: int, distance: float) -> float:
    point = state["point"]
    return round(sign * math.ceil((sign * entry + distance) / point - 1e-8) * point, 8)


def make_order(state: dict, entry: float, lots: float, sign: int, at: float, *, tp: float | None) -> dict:
    stop_pips = CLASSIC_STOP_PIPS if state["target"] is None else STOP_PIPS
    stop = round(entry - sign * stop_pips * state["pip"], 8)
    return {"lots": lots, "entry": entry, "opened_at": at, "sl": stop, "initial_sl": stop,
            "tp": tp,
            "best_pips": 0., "result": None}


def open_signal(state: dict, at: float, side: str, entry: float, *, addon: bool = False,
                pair: tuple[float, float] | None = None) -> dict:
    sign = 1 if side == "buy" else -1
    addon_take_pips = CLASSIC_TAKE_PIPS if state["target"] is None else TAKE_PIPS
    lots, distance = (state["lots"][1], addon_take_pips * state["pip"]) if addon else pair or remaining_pair(state)
    orders = [make_order(state, entry, lots, sign, at, tp=take_level(state, entry, sign, distance))]
    if not addon:
        orders.append(make_order(state, entry, lots, sign, at, tp=None))
    return {"side": side, "entry": entry, "opened_at": at, "stop_moves": [], "trail_move": None,
            "orders": orders}


def pnl(state: dict, order: dict, move: float) -> float:
    return (move * state["rate"] - FEE_PER_LOT) * order["lots"]


def goal_reached(state: dict) -> bool:
    return state["target"] is not None and round(state["net"], 2) >= state["target"]


def close_order(state: dict, order: dict, move: float, at: float, quote: float, reason: str,
                level: float | None = None) -> None:
    amount = pnl(state, order, move)
    order["result"] = {"at": at, "price": quote, "gross": round(move * state["rate"] * order["lots"], 6),
                       "net": round(amount, 6), "fee": round(FEE_PER_LOT * order["lots"], 6),
                       "cause": reason, "level": level}
    state["net"] += amount
    state["reached"] = goal_reached(state)


def move_stop(signal: dict, order: dict, sign: int, at: float, level: float, reason: str) -> None:
    if (level - order["sl"]) * sign > 1e-8:
        order["sl"] = round(level, 8)
        signal["stop_moves"].append({"at": at, "price": order["sl"], "cause": reason})


def price_signal(state: dict, signal: dict, at: float, bid: float, ask: float, *,
                 finish: bool = False) -> None:
    sign = 1 if signal["side"] == "buy" else -1
    quote = bid if sign == 1 else ask
    first, *others = signal["orders"]
    runner = others[0] if others else None
    # Previously saved, unfilled second limits must never become market fills.
    if runner and runner.get("opened_at", signal["opened_at"]) is None and runner.get("cancelled_at") is None:
        runner["cancelled_at"] = at
    moves = [(order, (quote - order.get("entry", signal["entry"])) * sign) for order in signal["orders"]
             if not order["result"] and order.get("opened_at", signal["opened_at"]) is not None]
    for order, move in moves:
        order["best_pips"] = max(order["best_pips"], round(move / state["pip"], 1))
        if finish:
            close_order(state, order, move, at, quote, "day_end")
        elif (quote - order["sl"]) * sign <= 1e-8:
            initial = order["sl"] == order["initial_sl"]
            cause = "sl" if initial else signal["stop_moves"][-1]["cause"]
            close_order(state, order, move, at, quote, cause, order["sl"])
    if runner and not signal.get("full_stop_recorded") and all(
        (order["result"] or {}).get("cause") == "sl" for order in signal["orders"]
    ):
        state["full_stops"] += 1
        signal["full_stop_recorded"] = True
    if finish:
        return
    if first["result"] is None and (quote - first["tp"]) * sign >= -1e-8:
        first_move = (quote - first.get("entry", signal["entry"])) * sign
        close_order(state, first, first_move, at, quote, "tp", first["tp"])
        if runner and runner["result"] is None and runner.get("opened_at", signal["opened_at"]) is not None:
            move_stop(signal, runner, sign, at,
                      runner.get("entry", signal["entry"]) + sign * FEE_PER_LOT / state["rate"], "breakeven")
    if first["result"] is None:
        return
    runner_open = runner is not None and runner["result"] is None and runner.get("opened_at", signal["opened_at"]) is not None
    if not runner_open:
        return
    runner_entry = runner.get("entry", signal["entry"])
    move = (quote - runner_entry) * sign
    if first["result"]["cause"] == "sl":
        take_pips = CLASSIC_TAKE_PIPS if state["target"] is None else TAKE_PIPS
        runner["tp"] = round(runner_entry + sign * take_pips * state["pip"], 8)
        if (quote - runner["tp"]) * sign >= -1e-8:
            close_order(state, runner, move, at, quote, "tp", runner["tp"])
        return
    if state["target"] is not None:
        needed = ((state["target"] - state["net"]) / runner["lots"] + FEE_PER_LOT) / state["rate"]
        floor = take_level(state, runner_entry, sign, needed)
        if (quote - floor) * sign >= STOP_BUFFER - 1e-8:
            move_stop(signal, runner, sign, at, floor, "day_goal")
    prior = signal["trail_move"]
    if prior is None or move >= prior + TRAIL_STEP_PIPS * state["pip"] - 1e-8:
        signal["trail_move"] = move
        level = runner_entry + sign * (move - TRAIL_DISTANCE_PIPS * state["pip"])
        move_stop(signal, runner, sign, at, level, "trailing")


def is_open(signal: dict) -> bool:
    return any(order["result"] is None and order.get("cancelled_at") is None for order in signal["orders"])


def active_signal(state: dict, collection: str = "signals") -> dict | None:
    signals = state.get(collection, [])
    return signals[-1] if signals and is_open(signals[-1]) else None


def price_addon(state: dict, signal: dict, at: float, bid: float, ask: float, *, finish: bool = False) -> None:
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
            signal["signal_id"] = key
            state.setdefault("addons", []).append(signal)
            price_addon(state, signal, at, bid, ask)
    return due


def replay(state: dict, plans: list, ticks: list, through: float, offset: float, *,
           addon_plans=(), close_plans=(), close_context=()) -> None:
    state["reached"] = goal_reached(state)
    consumed = set(state["consumed"])
    limits = state.setdefault("pending_limits", {})
    pending = [plan for plan in plans if plan[0] not in consumed
               and (plan[0] in limits or plan[1] + ENTRY_LIMIT > state["through"])]
    pending_addons = [plan for plan in addon_plans if plan[0] not in consumed and plan[1] + ENTRY_LIMIT > state["through"]]
    closes = [plan for plan in close_plans if plan[0] not in consumed and plan[1] + ENTRY_LIMIT > state["through"]]
    close_entries = {plan[0]: plan for plan in (*close_context, *plans)} if closes else {}
    classic = state["target"] is None
    active = [signal for signal in state["signals"] if is_open(signal)]
    for stamp, bid, ask in ticks:
        at = stamp / 1000 - offset
        if not state["through"] < at <= through or bid is None or ask is None or not 0 < bid <= ask or not math.isfinite(ask):
            continue
        bucket = math.floor(at / CANDLE_SECONDS) * CANDLE_SECONDS
        add_candle(state["bid"], bucket, bid)
        add_candle(state["ask"], bucket, ask)
        state["last_quote"] = [at, bid, ask]
        addon = active_signal(state, "addons")
        if addon is not None:
            price_addon(state, addon, at, bid, ask)
        for signal in active:
            price_signal(state, signal, at, bid, ask)
        if closes and closes[0][1] <= at:
            closes = apply_close_requests(state, active, closes, close_entries, consumed, at, bid, ask)
        active = [signal for signal in active if is_open(signal)]
        if state["reached"] or min(state["lots"]) <= 0:
            limits.clear()
            continue
        due = []
        for plan in pending:
            key, receipt, deleted, versions = plan
            if at < receipt:
                due.append(plan)
                continue
            old_limit = limits.get(key)
            if (old_limit is None and at > receipt + ENTRY_LIMIT) or (deleted is not None and at >= deleted):
                state["entry_cache"].pop(key, None)
                limits.pop(key, None)
                continue
            version, _, text = next(item for item in reversed(versions) if item[1] <= at)
            cached = state["entry_cache"].get(key)
            if cached is None or cached[0] != version:
                post = parse_uz_gold_post(text, quote=(bid + ask) / 2, fallback_levels=True)
                cached = [version, post.side if post.kind == "entry" else None, post.zone]
                state["entry_cache"][key] = cached
            _, side, zone = cached
            if side not in ("buy", "sell"):
                limits.pop(key, None)
                if at <= receipt + ENTRY_LIMIT:
                    due.append(plan)
                continue
            occupied = any(signal["side"] == side for signal in active) if classic else bool(active)
            entry = ask if side == "buy" else bid
            limit_fill = False
            if zone:
                edge = zone[1] if side == "buy" else zone[0]
                sign = 1 if side == "buy" else -1
                distance = (entry-edge)*sign
                if old_limit == [side, edge]:
                    if distance > 0:
                        due.append(plan)
                        continue
                    entry = edge
                    limit_fill = True
                else:
                    limits.pop(key, None)
                    minimum = 0 if old_limit else ENTRY_TOLERANCE
                    if distance > minimum and not occupied:
                        limits[key] = [side, edge]
                        due.append(plan)
                        continue
                    if not zone[0]-ENTRY_TOLERANCE <= entry <= zone[1]+ENTRY_TOLERANCE:
                        if at <= receipt + ENTRY_LIMIT:
                            due.append(plan)
                        continue
            elif old_limit:
                limits.pop(key, None)
                if at > receipt + ENTRY_LIMIT:
                    continue
            consumed.add(key)
            limits.pop(key, None)
            state["entry_cache"].pop(key, None)
            pair = remaining_pair(state)
            risk = 2 * pair[0] * (STOP_PIPS * state["pip"] * state["rate"] + FEE_PER_LOT)
            sufficient = state["target"] is None or state["opening"] + state["net"] >= risk
            if not occupied and pair[0] > 0 and sufficient:
                signal = open_signal(state, at, side, entry, pair=pair)
                signal["signal_id"] = key
                if limit_fill:
                    signal["entry_mode"] = "limit"
                state["signals"].append(signal)
                price_signal(state, signal, at, bid, ask)
                if is_open(signal):
                    active.append(signal)
        pending = due
        if pending_addons and not state["reached"]:
            pending_addons = replay_addon_entries(state, pending_addons, consumed, at, bid, ask)
    state["consumed"] = sorted(consumed)
    state["through"] = through


async def advance(runtime, now: float, *, include_addons: bool = False, classic: bool = False) -> None:
    control_key, prefix = storage_keys(include_addons, classic=classic)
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
            if classic:
                source = (await get_setting(session, CONTROL, {})).get("source", source)
                previous = await get_setting(session, PREVIOUS_CLASSIC_CONTROL, {})
                start = previous.get("start") or (today - timedelta(days=CLASSIC_HISTORY_DAYS)).isoformat()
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
        interpreted = RunStep.payload["interpreted_entry"].as_string()
        interpretations = dict((await session.execute(select(Run.message_row_id, interpreted)
            .join(Run, Run.id == RunStep.run_id).join(Message, Message.id == Run.message_row_id)
            .where(Message.source_id == control["source"], Message.received_at >= utc_start(day),
                   Message.received_at < utc_start(day + timedelta(days=1)), RunStep.name == "triage",
                   RunStep.ok.is_(True), interpreted.is_not(None)).order_by(RunStep.id))).all())
        context = (await session.execute(source_rows.where(
            Message.received_at >= utc_start(day) - timedelta(minutes=30), Message.received_at < utc_start(day),
        ).order_by(Message.received_at, Message.id))).all() if classic and any(row.reply_to_message_id for row in rows) else []
        parent_ids = {row.reply_to_message_id for row in rows if (include_addons or classic)
                      and row.reply_to_message_id and ADDON_ENTRY.match(row.text or "")}
        parents = (await session.execute(source_rows.where(Message.message_id.in_(parent_ids))
                   .order_by(Message.received_at, Message.id))).all() if parent_ids else []
    plans = plans_from_rows(rows, include_reentries=include_addons or classic, interpretations=interpretations)
    addons = addon_plans_from_rows(rows, parents) if parents else []
    closes = close_plans_from_rows(rows) if classic else []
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
        state = new_day(control["balance"], max(start - .001, math.floor(candidates[0][1]) - CHART_CONTEXT - .001), ref,
                        classic=classic)
    elif not classic:
        # A saved order keeps its own volume. Only the sizes for new entries are refreshed.
        state["lots"] = sizes(state["opening"], state["pip"], state["rate"])
        state["reached"] = goal_reached(state)
    end = min(boundary - .001, math.floor(now) - 2)
    active = any(is_open(signal) for signal in state["signals"]) or active_signal(state, "addons")
    limits = state.get("pending_limits", {})
    future = [plan for plan in candidates if plan[0] not in state["consumed"]
              and (plan[0] in limits or plan[1] + ENTRY_LIMIT > state["through"])]
    waiting = not state["reached"] and min(state["lots"]) > 0
    if state["through"] < end and (active or (waiting and future)):
        offset = await server_time_offset(runtime.rpc, runtime.resolver)
        left = math.floor(state["through"] + offset)
        if not active and not limits:
            left = max(left, math.floor(future[0][1] + offset) - CHART_CONTEXT)
        right = min(math.ceil(end + offset), left + 900)
        if right <= left:
            return
        ticks = await runtime.rpc.copy_quote_ticks(state["symbol"], left, right)
        if ticks is None:
            return
        replay(state, plans, ticks, min(end, right - offset - .001), offset, addon_plans=addons,
               close_plans=closes, close_context=plans_from_rows(context, include_reentries=True) if closes else ())
    elif day < today:
        state["through"] = end
    else:
        return
    async with session_scope() as session:
        if day < today and state["through"] >= boundary - .001:
            active = [signal for signal in state["signals"] if is_open(signal)]
            addon = active_signal(state, "addons")
            next_day = (day + timedelta(days=1)).isoformat()
            if not classic and state["last_quote"]:
                for signal in active:
                    price_signal(state, signal, *state["last_quote"], finish=True)
                if addon:
                    price_addon(state, addon, *state["last_quote"], finish=True)
            balance = round(state["opening"] + round(state["net"], 2), 2)
            if classic and (active or addon):
                ref = SimpleNamespace(name=state["symbol"], pip_size=state["pip"],
                                      contract_size=state["rate"], trade_tick_size=state["point"])
                following = new_day(balance, boundary - .001, ref, classic=True)
                following["signals"].extend(active)
                if addon:
                    following["addons"] = [addon]
                await set_setting(session, prefix + next_day, following)
            await set_setting(session, control_key, {**control, "day": next_day, "balance": balance})
        await set_setting(session, key, state)


async def watch(runtime) -> None:
    while True:
        try:
            await advance(runtime, time.time())
        except Exception:
            log.exception("tp75_simulation_refresh_failed")
        await asyncio.sleep(4)


async def watch_classic(runtime) -> None:
    while True:
        pause = 4
        try:
            now = time.time()
            await advance(runtime, now, classic=True)
            async with session_scope() as session:
                control = await get_setting(session, CLASSIC_CONTROL, {})
            if control and control["day"] < datetime.fromtimestamp(now, TZ).date().isoformat():
                pause = .3
        except Exception:
            log.exception("tp200_simulation_refresh_failed")
        await asyncio.sleep(pause)


async def public_days(start: date, end: date, *, include_addons: bool = False, classic: bool = False) -> tuple[str | None, dict]:
    control_key, prefix = storage_keys(include_addons, classic=classic)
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
        day = key.removeprefix(prefix)
        days[day] = {**{field: state[field] for field in ("opening", "target", "full_stops")},
            "reached": goal_reached(state),
            "net": round(state["net"], 2), "balance": round(state["opening"] + round(state["net"], 2), 2),
            "addons_net": round(sum(signal["orders"][0]["result"]["net"] for signal in addons
                                   if signal["orders"][0]["result"]), 2),
            "signals": [{"kind": kind, "side": signal["side"], "entry": signal["entry"], "opened_at": signal["opened_at"],
                         "orders": signal["orders"], "stop_moves": signal["stop_moves"]}
                         for signal, kind in sorted(signals, key=lambda item: item[0]["opened_at"])]}
        if classic:
            orders = [order for signal, _ in signals for order in signal["orders"]]
            closed = [order["result"] for order in orders if order["result"]
                      and datetime.fromtimestamp(order["result"]["at"], TZ).date().isoformat() == day]
            days[day]["counts"] = {"opened": sum(datetime.fromtimestamp(order["opened_at"], TZ).date().isoformat() == day
                                                       for order in orders),
                                   "open": sum(order["result"] is None for order in orders),
                                   "closed": len(closed), "wins": sum(result["net"] > 0 for result in closed),
                                   "losses": sum(result["net"] < 0 for result in closed),
                                   "stops": sum(result["cause"] == "sl" for result in closed)}
    return control.get("start"), days


async def public_chart(day: date, *, include_addons: bool = False, classic: bool = False) -> dict | None:
    _, prefix = storage_keys(include_addons, classic=classic)
    async with session_scope() as session:
        state = await get_setting(session, prefix + day.isoformat())
    if not state or not (state["signals"] or state.get("addons")):
        return None
    return {"bid": state["bid"], "ask": state["ask"], "interval": CANDLE_SECONDS}


_chart_blocks: OrderedDict = OrderedDict()
_chart_block_lock = asyncio.Lock()


async def _chart_quote_block(runtime, symbol: str, offset: int, start: int, now: float):
    key = (runtime.rpc, symbol, offset, start)
    async with _chart_block_lock:
        cached = _chart_blocks.get(key)
        if cached and cached[0] > now:
            _chart_blocks.move_to_end(key)
            return cached[1]
        end = min(start + CHART_TICK_BLOCK, math.floor(now))
        if start >= end:
            return None
        try:
            ticks = await runtime.rpc.copy_quote_ticks(symbol, start + offset, end + offset)
        except Exception:
            log.warning("performance_chart_quote_history_unavailable")
            return None
        if ticks is None:
            return None
        bid, ask = [], []
        for stamp, b, a in ticks:
            minute = (stamp // 1000 - offset) // CANDLE_SECONDS * CANDLE_SECONDS
            if start <= minute < end and 0 < b <= a and math.isfinite(a):
                add_candle(bid, minute, b)
                add_candle(ask, minute, a)
        result = (bid, ask)
        _chart_blocks[key] = (now + (3600 if end == start + CHART_TICK_BLOCK else 12), result)
        while len(_chart_blocks) > 96:
            _chart_blocks.popitem(last=False)
        return result


async def _chart_context_minutes(runtime, symbol: str, offset: int, marker: int, *, before: bool) -> list[int]:
    """Locate the adjacent trading minutes even when the market closes between them."""
    async def rates(index: int, count: int) -> list:
        return await runtime.rpc.copy_rates_from_pos(symbol, 1, index, count) or []

    try:
        latest = await rates(0, 1)
        if not latest:
            return []
        threshold = marker - int(before)
        left, right = 0, max(0, (int(latest[0][0]) - offset - threshold) // CANDLE_SECONDS + 1)
        # MT5 indexes from the most recent bar; past weekends have no indexes.
        while left < right:
            middle = (left + right) // 2
            row = await rates(middle, 1)
            if not row or int(row[0][0]) - offset <= threshold:
                right = middle
            else:
                left = middle + 1
        if before:
            return [int(row[0]) - offset for row in await rates(left, TRADE_CHART_BEFORE)
                    if int(row[0]) - offset < marker]
        start = max(0, left - TRADE_CHART_AFTER)
        return [int(row[0]) - offset for row in await rates(start, left - start)
                if int(row[0]) - offset > marker] if left else []
    except Exception:
        log.warning("performance_chart_minute_index_unavailable")
        return []


async def public_trade_chart(runtime, day: date, opened_ms: int, closed_ms: int | None, *,
                             classic: bool = False, include_addons: bool = False, now: float) -> dict | None:
    """Read the published order's candles across days, with exact Bid/Ask context."""
    _, prefix = storage_keys(include_addons, classic=classic)
    async with session_scope() as session:
        state = await get_setting(session, prefix + day.isoformat())
        if not state:
            return None
        match = next((order for signal in (*state["signals"], *state.get("addons", []))
                      for order in signal["orders"]
                      if (at := order.get("opened_at", signal["opened_at"])) is not None
                      and round(at * 1000) == opened_ms
                      and (round(order["result"]["at"] * 1000) if order["result"] else None) == closed_ms), None)
        if match is None:
            return None
        opening = opened_ms // 60000 * CANDLE_SECONDS
        exit_bar = closed_ms // 60000 * CANDLE_SECONDS if closed_ms is not None else None
        start = opening - TRADE_CHART_BEFORE * CANDLE_SECONDS
        end = exit_bar + TRADE_CHART_AFTER * CANDLE_SECONDS if exit_bar is not None else int(now)
        current_bar = int(now) // CANDLE_SECONDS * CANDLE_SECONDS
        start_day = datetime.fromtimestamp(start, TZ).date()
        end_day = datetime.fromtimestamp(min(end, current_bar), TZ).date()
        rows = (await session.scalars(select(AppSetting.value).where(
            AppSetting.key.between(prefix + start_day.isoformat(), prefix + end_day.isoformat()),
            AppSetting.is_secret.is_(False),
        ))).all()
    series: tuple[dict, dict] = ({}, {})
    symbol = state["symbol"]
    for raw in rows:
        stored = json.loads(raw)
        if stored["symbol"] == symbol:
            for values, side in zip(series, ("bid", "ask")):
                values.update((bar[0], bar) for bar in stored[side] if start <= bar[0] <= min(end, current_bar))
    # Trades already record the minutes between their entry and exit. Fill
    # missing context, plus the exact marker minutes if an archived day is sparse.
    required = set(range(start, opening + CANDLE_SECONDS, CANDLE_SECONDS))
    if exit_bar is not None:
        required.update(range(exit_bar, min(end + CANDLE_SECONDS, current_bar + CANDLE_SECONDS), CANDLE_SECONDS))
    elif current_bar >= opening:
        required.add(current_bar)
    complete_at = end + CANDLE_SECONDS if exit_bar is not None else None
    missing = required - (series[0].keys() & series[1].keys())
    if runtime is not None and missing:
        try:
            offset = int(await server_time_offset(runtime.rpc, runtime.resolver))
        except Exception:
            log.warning("performance_chart_clock_unavailable")
        else:
            async def fetch(minutes: set[int], first: int, last: int) -> None:
                for block in sorted({at // CHART_TICK_BLOCK * CHART_TICK_BLOCK for at in minutes}):
                    quotes = await _chart_quote_block(runtime, symbol, offset, block, now)
                    if quotes is not None:
                        for values, bars in zip(series, quotes):
                            values.update((bar[0], bar) for bar in bars if first <= bar[0] <= last)
            await fetch(missing, start, min(end, current_bar))
            extra = set()
            if sum(at < opening for at in series[0]) < TRADE_CHART_BEFORE:
                extra.update(await _chart_context_minutes(runtime, symbol, offset, opening, before=True))
            if exit_bar is not None and now >= complete_at and sum(at > exit_bar for at in series[0]) < TRADE_CHART_AFTER:
                extra.update(await _chart_context_minutes(runtime, symbol, offset, exit_bar, before=False))
            extra.difference_update(series[0].keys() & series[1].keys())
            if extra:
                await fetch(extra, min(start, min(extra)), min(current_bar, max(end, max(extra))))
    def window(values: dict) -> list:
        stamps = sorted(values)
        before = [at for at in stamps if at < opening][-TRADE_CHART_BEFORE:]
        body = [at for at in stamps if opening <= at and (exit_bar is None or at <= exit_bar)]
        after = [at for at in stamps if exit_bar is not None and at > exit_bar][:TRADE_CHART_AFTER]
        return [values[at] for at in (*before, *body, *after)]

    bid, ask = map(window, series)
    return {
        "interval": CANDLE_SECONDS,
        "bid": bid,
        "ask": ask,
        "after": sum(exit_bar < at < current_bar for at, *_ in bid) if exit_bar is not None else None,
        "live": complete_at is None or now < complete_at,
    }
