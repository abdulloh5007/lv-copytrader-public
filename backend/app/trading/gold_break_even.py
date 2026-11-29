"""Defer a linked break-even stop until the broker can accept it."""
from __future__ import annotations

import asyncio
import json

from sqlalchemy import delete, select

from app.ai.uz_gold_zone import parse_uz_gold_post
from app.db import get_setting, session_scope, set_setting
from app.errors import ConfigError
from app.models import AppSetting, Trade
from app.trading import guards, pricing
from app.util.logging import get_logger

PREFIX = "trading.gold_break_even."
PENDING = "Break-even pending. The current stop stays in place until the price allows the move."
log = get_logger(__name__)


async def permitted(executor, position, side: str, stop: float) -> bool:
    ref = await executor.resolver.get(str(position.symbol))
    quote = await executor.resolver.quote(ref.name)
    market = quote.bid if side == "buy" else quote.ask
    distance = market - stop if side == "buy" else stop - market
    if distance <= ref.point * max(ref.freeze_level_points, ref.stops_level_points):
        return False
    return not guards.check_stops_level(ref, side, market, stop, 0.0, quote.bid, quote.ask, pending=False)


async def request(executor, position, side, stop, work, original_ctx, *, notify: bool = False) -> dict:
    """Apply an acceptable stop now or save the exact ticket and linked post."""
    if await permitted(executor, position, side, stop):
        result = await executor.modify_position(work, ticket=int(position.ticket), sl=stop,
                                                reason="channel requested break-even", notify=notify)
        if result.get("ok") or result.get("stage") != "stops_level":
            return result
    return await defer(executor, position, side, stop, work, original_ctx)


async def defer(executor, position, side, stop, work, original_ctx) -> dict:
    account = await executor.rpc.account_info()
    async with session_scope() as session:
        binding = await get_setting(session, "trading.account_binding")
        if not binding or account is None or int(account.login) != int(binding["login"]) or (
                str(account.server).casefold() != str(binding["server"]).casefold()):
            return {"ok": False, "message": "Broker account could not be verified for the break-even request."}
        ticket = int(position.ticket)
        key = PREFIX + str(ticket)
        prior = await get_setting(session, key)
        await set_setting(session, key, {
            "ticket": ticket, "symbol": str(position.symbol), "side": side,
            "entry": float(position.price_open), "original_sl": float(position.sl), "stop": stop,
            "login": int(account.login), "server": str(account.server).casefold(),
            "source_id": original_ctx.source_id, "message_row_id": original_ctx.message_row_id,
            "post_ref": original_ctx.signal_ref, "signal_ref": work.signal_ref, "run_id": work.run_id,
        })
    return {"ok": True, "pending": True, "new_pending": prior is None, "message": PENDING}


async def run_once(runtime) -> None:
    from app.trading.executor import RunContext, broker_write_lock

    async with session_scope() as session:
        pending = (await session.execute(select(AppSetting.key, AppSetting.value).where(
            AppSetting.key.startswith(PREFIX), AppSetting.value != "null",
        ))).all()
    if not pending or not await runtime.armed():
        return

    executor = runtime.executor
    async with broker_write_lock():
        account = await runtime.rpc.account_info()
        if account is None:
            return
        async with session_scope() as session:
            binding = await get_setting(session, "trading.account_binding")
        if not binding or int(account.login) != int(binding["login"]) or (
                str(account.server).casefold() != str(binding["server"]).casefold()):
            return
        for key, raw in pending:
            data = json.loads(raw)
            async with session_scope() as session:
                if await get_setting(session, key) != data:
                    continue
                trade = (await session.execute(select(Trade).where(Trade.ticket == data["ticket"]))).scalar_one_or_none()
            done = (data["login"] != int(account.login) or data["server"] != str(account.server).casefold()
                    or trade is None or trade.external or trade.status != "open"
                    or trade.signal_ref != data["signal_ref"])
            if not done:
                context = RunContext(data["run_id"], data["post_ref"], data["source_id"], data["message_row_id"])
                try:
                    row, _ = await executor._uz_gold_context(context)
                    done = (row.catchup or not row.reply_to_message_id or
                            parse_uz_gold_post(row.text, quote=None).action != "break_even_request")
                except ConfigError:
                    done = True
            if not done:
                position, _ = await executor._find_position(data["ticket"])
                side = data["side"]
                done = (position is None or str(position.symbol) != data["symbol"]
                        or int(position.type) != (0 if side == "buy" else 1)
                        or float(position.price_open) != data["entry"]
                        or float(position.sl) != data["original_sl"]
                        or pricing.stop_is_at_or_beyond_breakeven(side, data["entry"], float(position.sl)))
            if not done and await permitted(executor, position, side, data["stop"]):
                ctx = RunContext(data["run_id"], data["signal_ref"], data["source_id"], data["message_row_id"],
                                 origin="uz_gold_management")
                result = await executor.modify_position(ctx, ticket=data["ticket"], sl=data["stop"],
                                                        reason="price now allows the requested break-even")
                done = bool(result.get("ok")) or result.get("stage") != "stops_level"
                if done and not result.get("ok"):
                    log.warning("gold_break_even_broker_refused ticket=%s", data["ticket"])
                    runtime.notifier.fire("attention", "The broker refused the planned break-even change. Check this position in MT5.")
            if done:
                async with session_scope() as session:
                    await session.execute(delete(AppSetting).where(AppSetting.key == key))


async def watch(runtime) -> None:
    while True:
        await asyncio.sleep(3)
        try:
            await run_once(runtime)
        except Exception as exc:
            log.warning("gold_break_even_wait_failed error=%s", type(exc).__name__)
