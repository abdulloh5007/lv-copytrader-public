from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import settings
from app.db import init_db, session_scope
from app.models import Message, Source, Trade
from app.trading import tp75_simulation as paper
from app.trading.performance import public_snapshot, utc_start


REF = SimpleNamespace(name="XAUUSDm", pip_size=.1, contract_size=100, trade_tick_size=.001,
                      currency_profit="USD", tradable=True)


def tick(at: float, bid: float, ask: float | None = None) -> tuple:
    return (round(at * 1000), bid, bid + .1 if ask is None else ask)


def plan(key: str, at: float, text: str) -> tuple:
    return (key, at, None, [(int(key), at, paper.entry_text(text))])


def test_tp75_uses_only_entry_levels_and_trails_after_fixing_tp1():
    state = paper.new_day(1000, 1, REF)
    first = plan("1", 2, "BUY NOW\nTP1 3599\nSL 4000")
    spoof_addon = plan("2", 9, "dalivka 75 SELL NOW\nTP 3000")
    paper.replay(state, [first, spoof_addon], [
        tick(2, 3599.9, 3600), tick(3, 3607.5), tick(4, 3617),
        tick(5, 3622), tick(6, 3616.99), tick(9, 3618),
    ], 10, 0)
    assert len(state["signals"]) == 1
    assert state["lots"] == (.07, .03)
    signal = state["signals"][0]
    first, runner = signal["orders"]
    assert (first["initial_sl"], first["tp"]) == (3595, 3607.5)
    assert first["result"]["net"] == 52.01 and first["result"]["cause"] == "tp"
    assert runner["result"]["cause"] == "trailing"
    assert runner["result"]["level"] == 3617
    assert signal["stop_moves"][0]["cause"] == "breakeven"
    assert any(move["cause"] == "day_goal" for move in signal["stop_moves"])
    assert state["reached"] and state["net"] == pytest.approx(102.77)


def test_tp75_keeps_lots_after_loss_and_blocks_third_entry_after_two_full_stops():
    state = paper.new_day(1000, 1, REF)
    plans = [plan("1", 2, "BUY NOW"), plan("2", 4, "SELL NOW"), plan("3", 6, "BUY NOW")]
    paper.replay(state, plans, [tick(2, 3599.9, 3600), tick(3, 3595)], 3, 0)
    paper.replay(state, plans, [tick(3, 3595), tick(4, 3600), tick(5, 3604.9, 3605), tick(6, 3600)], 7, 0)
    assert [signal["side"] for signal in state["signals"]] == ["buy", "sell"]
    assert [[order["lots"] for order in signal["orders"]] for signal in state["signals"]] == [[.07, .03], [.07, .03]]
    assert state["full_stops"] == 2
    assert state["net"] == pytest.approx(-101.40)


def test_tp75_uses_latest_revision_for_pending_entry_without_duplicate_trade():
    state = paper.new_day(1000, 1, REF)
    revisions = [("1", 2, None, [(1, 2, "3990-3992 BUY"), (2, 4, "SELL NOW"), (3, 6, "SELL NOW")])]
    paper.replay(state, revisions, [
        tick(2, 4000), tick(3, 4000.5), tick(4, 4000), tick(5, 3992.4, 3992.5),
        tick(6, 3995), tick(7, 3999.9),
    ], 8, 0)
    assert len(state["signals"]) == 1
    assert state["signals"][0]["opened_at"] == 4
    assert state["signals"][0]["side"] == "sell"
    assert state["signals"][0]["orders"][0]["result"]["cause"] == "tp"


async def test_tp75_replays_channel_without_real_trades_and_rolls_paper_balance(data_dir, monkeypatch):
    await init_db()
    day = date(2026, 11, 25)
    first_tick = utc_start(day + timedelta(days=1)) - timedelta(seconds=10)
    at = first_tick.timestamp()
    async with session_scope() as session:
        source = Source(kind="telegram", chat_id=123, title="private channel", entity_type="channel", is_active=True)
        session.add(source)
        await session.flush()
        session.add_all([
            Message(source_id=source.id, message_id=101, kind="text", status="received",
                    text="SELL NOW\nTP1 9000\nSL 100", posted_at=first_tick, received_at=first_tick),
            Message(source_id=source.id, message_id=102, kind="text", status="received",
                    text="3998 dolivka", posted_at=first_tick, received_at=first_tick),
        ])

    async def quotes(symbol, left, right):
        assert symbol == REF.name
        return [item for item in [tick(at, 4000), tick(at+1, 3992.3, 3992.5), tick(at+2, 3990.9, 3991)]
                if left*1000 <= item[0] <= right*1000]

    async def candidates(_symbol):
        return [REF]

    async def offset(*_args):
        return 0

    monkeypatch.setattr(paper, "server_time_offset", offset)
    config = settings.model_copy(update={"PERFORMANCE_START_DATE": day, "PERFORMANCE_TP75_START_DATE": day, "PERFORMANCE_PUBLIC": True})
    runtime = SimpleNamespace(settings=config, resolver=SimpleNamespace(candidates=candidates),
                              rpc=SimpleNamespace(copy_quote_ticks=quotes))
    await paper.advance(runtime, at + 4)
    await paper.advance(runtime, at + 5)
    start, days = await paper.public_days(day, day)
    assert start == day.isoformat()
    state = days[day.isoformat()]
    assert len(state["signals"]) == 1
    assert state["signals"][0]["orders"][0]["result"]["net"] == 52.01
    assert state["signals"][0]["orders"][1]["result"] is None
    await paper.advance(runtime, at + 6)
    await paper.advance(runtime, at + 12)
    snapshot = await public_snapshot(config, day + timedelta(days=1))
    result = next(item["tp75"] for item in snapshot["week"]["days"] if "tp75" in item)
    assert result["balance"] == 1078.80
    assert result["signals"][0]["orders"][1]["result"]["cause"] == "day_end"
    assert not any(value in str(snapshot) for value in ("private channel", "SELL NOW", "consumed"))
    assert (await paper.public_chart(day))["interval"] == 60
    async with session_scope() as session:
        assert (await paper.get_setting(session, paper.CONTROL))["day"] == "2026-11-26"
        assert (await session.scalars(select(Trade))).all() == []


def test_tp75_addon_honors_daily_pause_and_does_not_change_primary_stops():
    state = paper.new_day(1000, 1, REF)
    entered = [plan("1", 2, "SELL NOW"), plan("2", 4, "SELL NOW")]
    addon = ("3", 6, None, [(6, "4000 dalivka")], [(4, "sell", None)])
    paper.replay(state, entered, [
        tick(2, 4000), tick(3, 4004.9, 4005), tick(4, 4000),
        tick(5, 4004.9, 4005), tick(6, 4000), tick(7, 3992.4, 3992.5),
    ], 8, 0, addon_plans=[addon])
    assert state["full_stops"] == 2
    assert not state.get("addons")
    assert state["net"] == pytest.approx(-101.40)


async def test_tp75_addon_scenario_has_its_own_balance_and_replays_a_closed_parent(data_dir, monkeypatch):
    await init_db()
    day = date(2026, 11, 25)
    first = utc_start(day) + timedelta(hours=8)
    addon_at = first + timedelta(seconds=5)
    at = first.timestamp()
    async with session_scope() as session:
        source = Source(kind="telegram", chat_id=432, title="private channel", entity_type="channel", is_active=True)
        session.add(source)
        await session.flush()
        session.add_all([
            Message(source_id=source.id, message_id=201, kind="text", status="received",
                    text="SELL NOW", posted_at=first, received_at=first),
            Message(source_id=source.id, message_id=202, reply_to_message_id=201, kind="text", status="received",
                    text="4006 dalivka\nTP1 9000\nSL 100", posted_at=addon_at, received_at=addon_at),
            Message(source_id=source.id, message_id=202, reply_to_message_id=201, edit_date=1,
                    kind="text", status="received", text="4006 dalivka TP 1",
                    posted_at=addon_at, received_at=addon_at + timedelta(seconds=3)),
            Message(source_id=source.id, message_id=204, kind="text", status="received",
                    text="4000 dalivka", posted_at=addon_at, received_at=addon_at),
        ])

    async def quotes(symbol, left, right):
        assert symbol == REF.name
        values = [tick(at, 4000), tick(at+2, 4004.9, 4005), tick(at+5, 4006),
                  tick(at+7, 3998.4, 3998.5), tick(at+8, 4006)]
        return [item for item in values if left*1000 <= item[0] <= right*1000]

    async def candidates(_symbol):
        return [REF]

    async def offset(*_args):
        return 0

    monkeypatch.setattr(paper, "server_time_offset", offset)
    cfg = settings.model_copy(update={"PERFORMANCE_START_DATE": day, "PERFORMANCE_TP75_START_DATE": day, "PERFORMANCE_PUBLIC": True})
    runtime = SimpleNamespace(settings=cfg, resolver=SimpleNamespace(candidates=candidates), rpc=SimpleNamespace(copy_quote_ticks=quotes))
    for include_addons in (False, True):
        await paper.advance(runtime, at + 15, include_addons=include_addons)
        await paper.advance(runtime, at + 16, include_addons=include_addons)
        await paper.advance(runtime, utc_start(day + timedelta(days=1)).timestamp() + 2, include_addons=include_addons)

    snapshot = await public_snapshot(cfg, day + timedelta(days=1))
    assert snapshot["tp75_start"] == snapshot["tp75_addons_start"] == day.isoformat()
    displayed = next(item for item in snapshot["week"]["days"] if item["date"] == day.isoformat())
    baseline, addons = displayed["tp75"], displayed["tp75_addons"]
    assert baseline["balance"] == 949.30
    assert len(baseline["signals"]) == 1 and baseline["full_stops"] == 1
    assert addons["balance"] == 971.59
    assert addons["full_stops"] == 1 and addons["addons_net"] == 22.29
    assert addons["signals"][0] == baseline["signals"][0]
    second = addons["signals"][1]
    assert second["kind"] == "addon" and len(second["orders"]) == 1
    assert second["entry"] == 4006 and second["orders"][0]["tp"] == 3998.5
    assert second["orders"][0]["initial_sl"] == 4011 and second["orders"][0]["result"]["cause"] == "tp"
    assert not any(value in str(snapshot) for value in ("private channel", "dalivka", "consumed"))
    assert await paper.public_chart(day, include_addons=True)
    async with session_scope() as session:
        assert await paper.get_setting(session, paper.CONTROL) != await paper.get_setting(session, paper.ADDON_CONTROL)
        assert (await session.scalars(select(Trade))).all() == []
