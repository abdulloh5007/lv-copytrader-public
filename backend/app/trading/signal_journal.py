"""Private read-only diagnostics for signals, hypothetical stop touches, and strategy equity."""
from __future__ import annotations

import asyncio
import json
import math
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import raiseload

from app.ai.uz_gold_addon import is_addon_post
from app.ai.uz_gold_zone import parse_uz_gold_post
from app.db import get_setting, session_scope, set_setting
from app.errors import SignalPilotError
from app.models import AppSetting, Message, Run, RunStep, Source, Trade
from app.trading.exit_review import timestamp
from app.trading.performance import TZ, month_start, utc_start, week_start
from app.trading.symbols import _strip_suffix, server_time_offset
from app.util.logging import redact

EQUITY_PREFIX = "performance.signal_equity."
ENTRY_STEPS = ("gold_channel_entry", "gold_channel_addon", "open_market", "place_pending")
ENTRY_LIMIT = 5 * 60
REPLAY_LIMIT = 4 * 3600
_REENTRY = re.compile(r"\bre\s*-?\s*entry\b|\brentery\b", re.I)
_REPLAY_LOCK = asyncio.Lock()


def entry_kind(text: str) -> str | None:
    if is_addon_post(text):
        return "addon"
    post = parse_uz_gold_post(text, quote=None)
    if post.kind == "entry" or post.reason == "missing_or_invalid_gold_quote":
        return "reentry" if _REENTRY.search(text) else "entry"
    return None


def owns_trade(config):
    return or_(Trade.magic == config.MAGIC_NUMBER, Trade.operator_gold_binding.is_not(None))


async def journal(config, session, period: str) -> dict:
    today = datetime.now(TZ).date()
    start = month_start(today) if period == "month" else week_start(today)
    cutoff = utc_start(start)
    posts = (await session.execute(select(Message, Source.title).join(Source, Source.id == Message.source_id)
        .options(raiseload(Message.images)).where(Message.posted_at >= cutoff)
        .order_by(Message.received_at.desc(), Message.id.desc()).limit(2001))).all()
    groups = defaultdict(list)
    for post, title in posts[:2000]:
        groups[(post.source_id, post.message_id)].append((post, title))
    trades = (await session.scalars(select(Trade).where(Trade.external.is_(False), owns_trade(config),
        Trade.signal_ref.is_not(None), or_(Trade.closed_at >= cutoff, Trade.opened_at >= cutoff,
                                          Trade.status.in_(("open", "pending")))))).all()
    by_ref = defaultdict(list)
    for trade in trades:
        by_ref[trade.signal_ref].append(trade)
    entries = []
    for group in groups.values():
        revisions = sorted((item[0] for item in group), key=lambda p: (p.received_at, p.id))
        first = next((post for post in revisions if entry_kind(post.text)), None)
        if first or by_ref[revisions[0].signal_ref]:
            entries.append((first or revisions[0], revisions, group[0][1]))
    ids = [post.id for _, revisions, _ in entries for post in revisions]
    runs = (await session.scalars(select(Run).options(raiseload(Run.steps)).where(Run.kind == "signal",
        Run.message_row_id.in_(ids)).order_by(Run.started_at, Run.id))).all() if ids else []
    by_post = defaultdict(list)
    for run in runs:
        by_post[run.message_row_id].append(run)
    steps = (await session.execute(select(RunStep.run_id, RunStep.created_at, RunStep.payload).where(
        RunStep.run_id.in_([run.id for run in runs]), RunStep.type == "tool_result", RunStep.name.in_(ENTRY_STEPS))
        .order_by(RunStep.created_at))).all() if runs else []
    first_result = {}
    simulated_runs = set()
    for run_id, at, payload in steps:
        first_result.setdefault(run_id, timestamp(at))
        result = payload.get("result")
        if isinstance(result, dict) and result.get("simulated") is True:
            simulated_runs.add(run_id)
    rows = []
    for post, revisions, title in entries:
        related = [run for revision in revisions for run in by_post[revision.id]]
        fills = sorted(by_ref[post.signal_ref], key=lambda trade: trade.opened_at or trade.updated_at)
        filled = next((trade for trade in fills if trade.opened_at and trade.kind == "position"), None)
        decisions = [run for run in related if run.decision or run.error]
        final = next((run for run in reversed(decisions) if filled and run.id == filled.run_id), None)
        final = final or next((run for run in reversed(decisions) if run.id in first_result), None)
        final = final or (decisions[-1] if decisions else None)
        latest = revisions[-1]
        reason = (final.error or final.summary) if final else latest.error or latest.skip_reason
        kind = entry_kind(post.text) or "entry"
        states = ("manual" if filled.operator_gold_binding is not None else "filled") if filled else (
            "pending" if any(trade.status == "pending" for trade in fills) else
            "simulated" if final and final.id in simulated_runs else
            "error" if latest.status == "error" or (final and final.error) else
            "skipped" if (final and final.decision == "ignored") or latest.skip_reason else "unconfirmed")
        rows.append({"id": post.id, "source": title, "kind": kind, "status": states,
                     "text": redact(post.text)[:700], "revisions": len(revisions), "reason": redact(str(reason))[:350] if reason else None,
                     "posted_at": timestamp(post.posted_at), "received_at": timestamp(post.received_at),
                     "started_at": timestamp(final.started_at) if final else None,
                     "decision_at": timestamp(final.finished_at) if final and final.finished_at else None,
                     "entry_checked_at": min((first_result[r.id] for r in related if r.id in first_result), default=None),
                     "filled_at": timestamp(filled.opened_at) if filled else None,
                     "fill_price": filled.entry_price if filled else None,
                     "changes": [{"at": timestamp(revision.received_at), "number": revision.revision,
                                  "reason": redact(str(runs[-1].error or runs[-1].summary or ""))[:350]
                                  if (runs := by_post[revision.id]) else None}
                                 for revision in revisions[-10:]] if len(revisions) > 1 else [],
                     "replay": entry_kind(post.text) in ("entry", "reentry")})
    rows.sort(key=lambda row: row["received_at"], reverse=True)
    realized = [trade for trade in trades if trade.closed_at and trade.closed_at >= cutoff and trade.profit is not None
                and trade.kind == "position" and trade.status == "closed"]
    net = round(sum(trade.profit for trade in realized), 2)
    return {"rows": rows, "truncated": len(posts) > 2000, "since": start.isoformat(), "currency": config.PERFORMANCE_CURRENCY,
            "net": net, "closed": len(realized), "average": round(net / len(realized), 2) if realized else None,
            **await sampled_drawdown(session, start, today, realized)}


async def sampled_drawdown(session, start, end, realized) -> dict:
    saved = (await session.execute(select(AppSetting.key, AppSetting.value).where(
        AppSetting.key.between(EQUITY_PREFIX + start.isoformat(), EQUITY_PREFIX + end.isoformat()),
        AppSetting.is_secret.is_(False)).order_by(AppSetting.key))).all()
    movements = sorted((timestamp(trade.closed_at), trade.profit) for trade in realized)
    samples = [point for _, raw in saved for point in json.loads(raw)]
    peak = None
    drawdown = net = 0.0
    index = 0
    for at, floating in samples:
        while index < len(movements) and movements[index][0] <= at:
            net += movements[index][1]
            index += 1
        equity = net + floating
        peak = equity if peak is None else max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {"drawdown": round(drawdown, 2) if samples else None, "samples": len(samples),
            "sampled_from": samples[0][0] if samples else None}


async def sample_equity(runtime, now: datetime) -> float | None:
    async with session_scope() as session:
        binding = await get_setting(session, "trading.account_binding", {})
        tickets = (await session.scalars(select(Trade.ticket).where(Trade.external.is_(False), owns_trade(runtime.settings),
            Trade.kind == "position", Trade.status == "open", Trade.signal_ref.is_not(None)))).all()
    if not isinstance(binding, dict) or not binding.get("login"):
        return
    account = await runtime.rpc.account_info()
    if (account is None or str(account.currency) != runtime.settings.PERFORMANCE_CURRENCY
            or account.login != binding.get("login") or str(account.server).casefold() != str(binding.get("server", "")).casefold()):
        return
    amount = getattr(account, "balance", None)
    balance = round(amount, 2) if isinstance(amount, (int, float)) and math.isfinite(amount) else None
    positions = await runtime.rpc.positions_get()
    if positions is None:
        return balance
    known = set(tickets)
    floating = sum(float(position.profit) + float(position.swap) for position in positions if int(position.ticket) in known)
    if not math.isfinite(floating):
        return balance
    key = EQUITY_PREFIX + now.astimezone(TZ).date().isoformat()
    at = int(now.timestamp())
    async with session_scope() as session:
        samples = await get_setting(session, key, [])
        await set_setting(session, key, [*samples, [at, round(floating, 2)]][-1500:])
    return balance


def replay_ticks(revisions, ticks, pip: float) -> dict:
    receipt = revisions[0][0]
    first = entry = target = parsed = None
    revision = 0
    stops = {75: None, 150: None}
    tp_hit = None
    for at, bid, ask in ticks:
        if at < receipt or not (0 < bid <= ask and math.isfinite(ask)):
            continue
        if first is None:
            first = {"at": at, "bid": bid, "ask": ask}
        while revision < len(revisions) and revisions[revision][0] <= at:
            candidate = parse_uz_gold_post(revisions[revision][1], quote=(bid + ask) / 2, fallback_levels=True)
            announced = candidate.targets[0] if candidate.targets else candidate.verified_first_target
            if entry is None:
                parsed = candidate
                target = announced
            elif candidate.kind == "entry" and candidate.side == entry["side"] and announced is not None:
                if (announced - entry["price"]) * (1 if entry["side"] == "buy" else -1) > 0:
                    target = announced
            revision += 1
        if entry is None:
            if at > receipt + ENTRY_LIMIT:
                break
            if parsed is None or parsed.kind != "entry":
                continue
            price = ask if parsed.side == "buy" else bid
            if (parsed.zone and not parsed.zone[0] <= price <= parsed.zone[1]) or (
                    target is not None and (target - price) * (1 if parsed.side == "buy" else -1) <= 0):
                continue
            entry = {"at": at, "price": price, "side": parsed.side}
        sign = 1 if entry["side"] == "buy" else -1
        price = bid if sign == 1 else ask
        for distance, hit in stops.items():
            if hit is None and tp_hit is None and (price - entry["price"]) * sign <= -distance * pip + 1e-9:
                stops[distance] = {"at": at, "price": price}
        if target is not None and (price - target) * sign >= 0:
            tp_hit = {"at": at, "price": target}
            break
    return {"quote": first, "entry": entry, "stops": stops, "tp": tp_hit,
            "status": "checked" if entry else "no_entry" if first else "no_quotes"}


async def replay_signal(runtime, session, row_id: int) -> dict:
    post = await session.get(Message, row_id, options=[raiseload(Message.images)])
    if post is None or entry_kind(post.text) not in ("entry", "reentry"):
        return {"status": "unsupported"}
    if runtime is None:
        return {"status": "unavailable"}
    revisions = (await session.execute(select(Message.received_at, Message.text).where(
        Message.source_id == post.source_id, Message.message_id == post.message_id, Message.received_at >= post.received_at)
        .order_by(Message.received_at, Message.id))).all()
    start = timestamp(post.received_at)
    texts = [(timestamp(at), text) for at, text in revisions]
    end = min(start + REPLAY_LIMIT, datetime.now(UTC).timestamp())
    if not texts or _REPLAY_LOCK.locked():
        return {"status": "unavailable"}
    async with _REPLAY_LOCK:
        try:
            async with asyncio.timeout(24):
                refs = await runtime.resolver.candidates("XAUUSD")
                ref = next((ref for ref in refs if _strip_suffix(ref.name.upper()) == "XAUUSD" and ref.tradable), None)
                if ref is None or ref.pip_size <= 0:
                    return {"status": "unavailable"}
                offset = await server_time_offset(runtime.rpc, runtime.resolver)
                left, right = math.floor(start + offset), math.floor(end + offset)
                ticks = []
                while left < right:
                    after = min(left + 900, right)
                    chunk = await runtime.rpc.copy_quote_ticks(ref.name, left, after)
                    if chunk is None:
                        return {"status": "no_quotes"}
                    ticks.extend((at / 1000 - offset, bid, ask) for at, bid, ask in chunk if bid is not None and ask is not None)
                    left = after
                    await asyncio.sleep(.05)
                return {**replay_ticks(texts, ticks, ref.pip_size), "through": end}
        except (TimeoutError, SignalPilotError):
            return {"status": "unavailable"}
