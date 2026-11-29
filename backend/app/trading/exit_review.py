"""Quote-only review of what happened after a tracked position closed."""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import or_, select

from app.ai.uz_gold_zone import parse_uz_gold_post, stop_only_post
from app.db import get_setting, session_scope, set_setting
from app.models import AppSetting, Message, Trade
from app.trading import guards
from app.trading.performance import TZ, utc_start
from app.trading.symbols import server_time_offset
from app.util.logging import get_logger

log = get_logger(__name__)
PREFIX = "performance.exit_review."
PIPS = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*pips?\b", re.I)
REACHED = re.compile(r"\b(\d+)\s*[-–]?\s*tp\s*✅", re.I)
CLOSE = re.compile(r"^\s*(?:close(?:\s+(?:all|now))?|exit|yoping(?:lar)?|закройте(?: всё)?)[\s.!✅‼️]*$", re.I)
TARGET_REPLY = re.compile(r"^\s*(?:TP\s*[:=]?\s*\d+(?:\.\d+)?\s*){1,3}$", re.I)


def timestamp(value: datetime) -> float:
    return value.replace(tzinfo=UTC).timestamp() if value.tzinfo is None else value.timestamp()


def money(state: dict, price: float) -> float:
    move = (price - state["entry"]) * state["direction"]
    rate = state["gain_rate"] if move >= 0 else state["loss_rate"]
    return round(move * rate * state["volume"], 2)


def outcome(state: dict, at: float, price: float, cause: str) -> dict:
    return {"at": at, "price": price, "gross": money(state, price), "cause": cause}


def initial_review(trade, ref) -> dict:
    closed = timestamp(trade.closed_at)
    stop, target = float(trade.sl or 0), float(trade.tp or 0)
    state = {
        "day": trade.closed_at.replace(tzinfo=UTC).astimezone(TZ).date().isoformat(),
        "entry": float(trade.entry_price), "exit": float(trade.close_price),
        "closed_at": closed, "through": closed, "ticks": 0, "side": trade.side,
        "actual_net": trade.profit, "actual_cause": trade.close_cause,
        "direction": 1 if trade.side == "buy" else -1,
        "gain_rate": ref.trade_tick_value / ref.trade_tick_size,
        "loss_rate": (ref.trade_tick_value_loss or ref.trade_tick_value) / ref.trade_tick_size,
        "volume": float(trade.volume), "pip_size": ref.pip_size,
        "fixed": {"sl": stop, "tp": target, "result": None},
        "channel": {"sl": stop, "tp": 0, "result": None},
        "targets": {}, "best": None, "worst": None, "last": None,
        "milestones": [], "unread_voice": 0, "processed": [],
    }
    if trade.close_cause in ("sl", "tp"):
        state["fixed"]["result"] = outcome(state, closed, state["exit"], trade.close_cause)
    return state


async def relevant_events(trade, horizon: float) -> list[dict]:
    anchor = guards.parse_signal_ref(trade.signal_ref)
    if anchor is None or anchor[0] != trade.source_id:
        return []
    source, root = anchor
    cutoff = datetime.fromtimestamp(horizon, UTC).replace(tzinfo=None)
    async with session_scope() as session:
        rows = (await session.execute(select(
            Message.id, Message.message_id, Message.reply_to_message_id, Message.text, Message.kind,
            Message.received_at, Message.posted_at, Message.edit_date,
        ).where(Message.source_id == source, Message.message_id >= root,
                Message.received_at <= cutoff,
                Message.posted_at >= trade.opened_at - timedelta(minutes=5))
         .order_by(Message.message_id, Message.received_at, Message.id))).all()
    linked = {root}
    seen = set()
    events = []
    for row in rows:
        key = (row.message_id, row.text, row.kind)
        if (row.message_id not in linked and row.reply_to_message_id not in linked) or key in seen:
            continue
        linked.add(row.message_id)
        seen.add(key)
        at = max(timestamp(row.received_at), timestamp(row.posted_at), row.edit_date or 0)
        parsed = parse_uz_gold_post(row.text, quote=trade.entry_price, fallback_levels=True)
        payload = {"id": row.id, "at": at}
        if row.kind == "voice":
            payload["voice"] = True
        if row.message_id == root and parsed.kind == "entry" and parsed.side == trade.side:
            if parsed.targets:
                payload["targets"] = parsed.targets
            if parsed.sl or parsed.sl_pips:
                payload["stop"] = [parsed.sl, parsed.sl_pips]
        elif row.message_id != root:
            if parsed.action == "close_at_break_even_request" or CLOSE.fullmatch(row.text):
                payload["close"] = True
            elif parsed.action == "break_even_request":
                payload["be"] = True
            else:
                try:
                    stop = stop_only_post(row.text)
                except ValueError:
                    stop = None
                if stop:
                    payload["stop"] = stop
                if TARGET_REPLY.fullmatch(row.text):
                    levels = parse_uz_gold_post(f"{trade.side.upper()} NOW {row.text.strip()}", quote=trade.entry_price)
                    if levels.targets:
                        payload["targets"] = levels.targets
            pips = PIPS.search(row.text)
            hit = REACHED.search(row.text)
            if pips or hit:
                payload["progress"] = {"pips": float(pips[1]) if pips else None, "target": int(hit[1]) if hit else None}
        if len(payload) > 2:
            events.append(payload)
    return sorted(events, key=lambda item: (item["at"], item["id"]))


def apply_events(state: dict, events: list[dict], at: float, price: float) -> bool:
    close = False
    for event in events:
        state["processed"].append(event["id"])
        observed_after_exit = event["at"] > state["closed_at"]
        if event.get("voice") and observed_after_exit:
            state["unread_voice"] += 1
        stop = state["channel"]["sl"]
        if "stop" in event and observed_after_exit:
            value, pips = event["stop"]
            proposed = value if value is not None else state["entry"] - state["direction"] * pips * state["pip_size"]
            if proposed > 0 and (price - proposed) * state["direction"] > 0:
                stop = proposed
        if event.get("be") and observed_after_exit and (price - state["entry"]) * state["direction"] > 0:
            stop = (max(stop, state["entry"]) if state["direction"] == 1
                    else min(stop or state["entry"], state["entry"]))
        state["channel"]["sl"] = stop
        for case in state["targets"].values():
            case["sl"] = stop
        for index, target in enumerate(event.get("targets", ()), 1):
            case = state["targets"].setdefault(str(index), {"result": None})
            if case["result"] is None:
                case.update(tp=target, sl=stop)
        if "progress" in event and observed_after_exit:
            pip = state["pip_size"]
            movement = (price - state["entry"]) * state["direction"]
            state["milestones"].append({"at": at, **event["progress"],
                                        "observed_pips": round(movement / pip, 1) if pip > 0 else None})
        close |= event.get("close", False) and observed_after_exit
    return close


def replay(state: dict, ticks: list, events: list[dict], horizon: float, offset: float) -> None:
    processed = set(state["processed"])
    pending = iter(event for event in events if event["id"] not in processed)
    event = next(pending, None)
    direction = state["direction"]
    for stamp, bid, ask in ticks:
        at = stamp / 1000 - offset
        if not state["through"] < at <= horizon or bid is None or ask is None or not 0 < bid <= ask:
            continue
        price = bid if direction == 1 else ask
        due = []
        while event is not None and event["at"] <= at:
            due.append(event)
            event = next(pending, None)
        close = apply_events(state, due, at, price) if due else False
        point = outcome(state, at, price, "quote")
        state["last"] = point
        state["ticks"] += 1
        if state["best"] is None or price * direction > state["best"]["price"] * direction:
            state["best"] = point
        if state["worst"] is None or price * direction < state["worst"]["price"] * direction:
            state["worst"] = point
        for case in (state["fixed"], state["channel"], *state["targets"].values()):
            if case["result"] is not None:
                continue
            if case["sl"] > 0 and (price - case["sl"]) * direction <= 0:
                case["result"] = outcome(state, at, price, "sl")
            elif case["tp"] > 0 and (price - case["tp"]) * direction >= 0:
                case["result"] = outcome(state, at, case["tp"], "tp")
            elif close and case is not state["fixed"]:
                case["result"] = outcome(state, at, price, "channel_close")
    state["through"] = horizon


async def update_reviews(runtime, tick_time: float) -> None:
    config = runtime.settings
    today = datetime.fromtimestamp(tick_time, TZ).date()
    start = max(today - timedelta(days=7), config.PERFORMANCE_START_DATE or today)
    async with session_scope() as session:
        items = (await session.execute(select(
            Trade.id, Trade.opened_at, Trade.closed_at, Trade.close_price, Trade.entry_price,
            Trade.sl, Trade.tp, Trade.side, Trade.profit, Trade.symbol, Trade.volume,
            Trade.close_cause, Trade.signal_ref, Trade.source_id,
        ).where(Trade.kind == "position", Trade.status == "closed", Trade.external.is_(False),
                or_(Trade.magic == config.MAGIC_NUMBER, Trade.operator_gold_binding.is_not(None)),
                Trade.signal_ref.is_not(None),
                Trade.closed_at >= utc_start(start), Trade.opened_at.is_not(None),
                Trade.close_price > 0, Trade.entry_price > 0)
         .order_by(Trade.closed_at.desc()).limit(100))).mappings().all()
    offset = None
    batches = 0
    for item in items:
        trade = SimpleNamespace(**item)
        key = PREFIX + str(trade.id)
        day = trade.closed_at.replace(tzinfo=UTC).astimezone(TZ).date()
        day_end = timestamp(utc_start(day + timedelta(days=1)))
        end = min(day_end, math.floor(tick_time) - 2)
        async with session_scope() as session:
            state = await get_setting(session, key)
        if state is None:
            ref = await runtime.resolver.get(trade.symbol)
            if min(ref.trade_tick_size, ref.trade_tick_value) <= 0:
                continue
            state = initial_review(trade, ref)
        if not (end - state["through"] >= 12 or state["through"] < end == day_end):
            continue
        if offset is None:
            offset = await server_time_offset(runtime.rpc, runtime.resolver)
        left = math.floor(state["through"] + offset)
        right = min(math.floor(end + offset), left + 900)
        if right <= left:
            continue
        horizon = right - offset
        ticks = await runtime.rpc.copy_quote_ticks(trade.symbol, left, right)
        if ticks is None:
            continue
        events = await relevant_events(trade, horizon)
        replay(state, ticks, events, horizon, offset)
        async with session_scope() as session:
            await set_setting(session, key, state)
        batches += 1
        if batches == 2:
            return


async def watch(runtime) -> None:
    while True:
        try:
            await update_reviews(runtime, time.time())
        except Exception:
            log.exception("exit_review_refresh_failed")
        await asyncio.sleep(2)


async def public_reviews(start: str, today: str) -> dict:
    async with session_scope() as session:
        values = (await session.scalars(select(AppSetting.value).where(
            AppSetting.key.startswith(PREFIX), AppSetting.is_secret.is_(False)))).all()
    by_day = defaultdict(list)
    for raw in values:
        row = json.loads(raw)
        if not start <= row["day"] <= today or row["ticks"] <= 0:
            continue
        public = {key: row[key] for key in ("entry", "exit", "closed_at", "actual_net", "actual_cause",
                                            "side", "best", "worst", "last", "through", "milestones", "unread_voice")}
        public["fixed"] = row["fixed"]["result"]
        public["channel"] = row["channel"]["result"]
        public["targets"] = [{"number": int(index), "price": case["tp"], "result": case["result"]}
                             for index, case in row["targets"].items()]
        by_day[row["day"]].append(public)
    return by_day
