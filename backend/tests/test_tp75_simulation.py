from datetime import UTC, date, datetime, timedelta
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


def test_tp200_uses_fixed_lots_and_accepts_reentry_after_two_stops():
    state = paper.new_day(1000, 1, REF, classic=True)
    plans = [plan("1", 2, "BUY NOW"), plan("2", 4, "BUY NOW"), plan("3", 6, "00-05 reentry sell")]
    paper.replay(state, plans, [tick(2, 3599.9, 3600), tick(3, 3590), tick(4, 3599.9, 3600), tick(5, 3590),
                tick(6, 3600), tick(7, 3579.9, 3580), tick(8, 3574.9, 3575), tick(9, 3579.9, 3580)], 9, 0)
    assert state["full_stops"] == 2 and not state["reached"]
    sell = state["signals"][2]
    first, runner = sell["orders"]
    assert first["lots"] == runner["lots"] == .1
    assert first["initial_sl"] == runner["initial_sl"] == 3610
    assert first["tp"] == 3580 and first["result"]["cause"] == "tp"
    assert runner["tp"] is None and runner["result"]["cause"] == "trailing"
    assert not any(move["cause"] == "day_goal" for move in sell["stop_moves"])


def test_tp200_opens_opposite_signal_while_previous_pair_is_still_open():
    state = paper.new_day(1000, 1, REF, classic=True)
    plans = [plan("12317", 2, "3750-55 sell"), plan("12322", 3, "Gold 55-50 buy"),
             plan("12323", 4, "BUY NOW")]
    paper.replay(state, plans, [tick(2, 3750.16, 3750.22), tick(3, 3756.322, 3756.382),
                               tick(4, 3756.5, 3756.56)], 4, 0)
    sell, buy = state["signals"]
    assert [sell["signal_id"], buy["signal_id"]] == ["12317", "12322"]
    assert buy["entry"] == 3756.382
    assert [(o["lots"], o["initial_sl"], o["tp"]) for o in buy["orders"]] == [
        (.1, 3746.382, 3776.382), (.1, 3746.382, None),
    ]

    paper.replay(state, plans, [tick(305, 3760.128, 3760.188), tick(306, 3776.401),
                               tick(307, 3780), tick(308, 3771)], 308, 0)
    assert [o["result"]["cause"] for o in sell["orders"]] == ["sl", "sl"]
    assert [o["result"]["cause"] for o in buy["orders"]] == ["tp", "trailing"]
    assert len(state["signals"]) == 2


async def test_tp200_replays_linked_addon_as_one_independent_fixed_order(data_dir, monkeypatch):
    await init_db()
    day = date(2026, 12, 2)
    first = utc_start(day) + timedelta(hours=8)
    at = first.timestamp()
    async with session_scope() as session:
        source = Source(kind="telegram", chat_id=432, title="Example", entity_type="channel", is_active=True)
        session.add(source)
        await session.flush()
        await paper.set_setting(session, paper.CLASSIC_CONTROL, {
            "source": source.id, "start": day.isoformat(), "day": day.isoformat(), "balance": 1000,
        })
        session.add_all([
            Message(source_id=source.id, message_id=12283, kind="text", status="received", text="Gold sell 3624-28",
                    posted_at=first, received_at=first),
            Message(source_id=source.id, message_id=12284, kind="text", status="received", text="31dalivka qiling",
                    posted_at=first + timedelta(seconds=3), received_at=first + timedelta(seconds=3), reply_to_message_id=12283),
        ])

    async def quotes(_symbol, left, right):
        return [point for point in [tick(at, 3624), tick(at+3, 3630.083), tick(at+5, 3634.042, 3634.142),
                                    tick(at+7, 3640.022, 3640.122)] if left*1000 <= point[0] <= right*1000]

    async def candidates(_symbol):
        return [REF]

    async def offset(*_):
        return 0

    monkeypatch.setattr(paper, "server_time_offset", offset)
    runtime = SimpleNamespace(settings=settings, resolver=SimpleNamespace(candidates=candidates),
                              rpc=SimpleNamespace(copy_quote_ticks=quotes))
    await paper.advance(runtime, at + 19, classic=True)
    await paper.advance(runtime, at + 20, classic=True)
    _, days = await paper.public_days(day, day, classic=True)
    primary, addon = days[day.isoformat()]["signals"]
    assert len(primary["orders"]) == 2 and primary["orders"][0]["initial_sl"] == 3634
    assert addon["kind"] == "addon"
    order, = addon["orders"]
    assert (order["lots"], order["entry"], order["initial_sl"], order["tp"]) == (.1, 3630.083, 3640.083, 3610.083)
    assert order["result"]["cause"] == "sl"


async def test_tp200_carries_the_runner_and_counts_exits_on_their_own_day(data_dir, monkeypatch):
    await init_db()
    day = date(2026, 12, 1)
    boundary = utc_start(day + timedelta(days=1)).timestamp()
    async with session_scope() as session:
        source = Source(kind="telegram", chat_id=123, title="private channel", entity_type="channel", is_active=True)
        session.add(source)
        await session.flush()
        await paper.set_setting(session, paper.CLASSIC_CONTROL, {
            "source": source.id, "start": day.isoformat(), "day": day.isoformat(), "balance": 1000,
        })
        state = paper.new_day(1000, boundary - 6, REF, classic=True)
        paper.replay(state, [plan("1", boundary - 5, "BUY NOW")], [tick(boundary - 5, 3599.9, 3600),
                     tick(boundary - 4, 3620)], boundary - 3, 0)
        await paper.set_setting(session, paper.CLASSIC_PREFIX + day.isoformat(), state)

    async def quotes(symbol, left, right):
        return [tick(boundary + 2, 3615)] if left <= boundary + 2 <= right else []

    async def offset(*_):
        return 0

    monkeypatch.setattr(paper, "server_time_offset", offset)
    runtime = SimpleNamespace(settings=settings, resolver=None, rpc=SimpleNamespace(copy_quote_ticks=quotes))
    await paper.advance(runtime, boundary + 5, classic=True)
    await paper.advance(runtime, boundary + 6, classic=True)
    _, days = await paper.public_days(day, day + timedelta(days=1), classic=True)
    first, second = days.values()
    assert (first["net"], first["counts"]["closed"], first["counts"]["open"]) == (199.3, 1, 1)
    assert (second["net"], second["counts"]["closed"], second["counts"]["opened"]) == (149.3, 1, 0)
    assert second["signals"][0]["orders"][1]["result"]["cause"] == "trailing"


async def test_trade_chart_joins_midnight_and_extends_after_each_exit(data_dir, monkeypatch):
    await init_db()
    yesterday = date(2026, 12, 4)
    today = yesterday + timedelta(days=1)
    midnight = int(utc_start(today).replace(tzinfo=UTC).timestamp())
    entry = midnight - 125 * 60 + 30
    exit_at = midnight + 11 * 60 + 1
    entry_bar = entry // 60 * 60
    exit_bar = exit_at // 60 * 60
    signal = {"opened_at": entry, "orders": [{"opened_at": entry, "result": {"at": exit_at}}]}

    def stored(start, end, signals):
        bid = [[at, 3700, 3701, 3699, 3700] for at in range(start, end, 60)]
        ask = [[at, 3700.1, 3701.1, 3699.1, 3700.1] for at in range(start, end, 60)]
        return {"symbol": REF.name, "bid": bid, "ask": ask, "signals": signals}

    async with session_scope() as session:
        await paper.set_setting(session, paper.CLASSIC_PREFIX + yesterday.isoformat(),
                                stored(entry_bar - 50 * 60, midnight, []))
        await paper.set_setting(session, paper.CLASSIC_PREFIX + today.isoformat(),
                                stored(midnight, exit_bar + 60, [signal]))

    class Rpc:
        async def copy_quote_ticks(self, symbol, start, end):
            assert symbol == REF.name and end - start <= 900
            return [tick(at + 1, 3705, 3705.1) for at in range(start, end, 60)]

    async def offset(*_):
        return 0

    monkeypatch.setattr(paper, "server_time_offset", offset)
    runtime = SimpleNamespace(rpc=Rpc(), resolver=None)
    args = (runtime, today, entry * 1000, exit_at * 1000)
    partial = await paper.public_trade_chart(*args, classic=True, now=exit_bar + 4 * 60 + 10)
    assert partial["live"] and partial["after"] == 3
    full = await paper.public_trade_chart(*args, classic=True, now=exit_bar + 21 * 60 + 20)
    assert not full["live"] and full["after"] == 20
    times = [bar[0] for bar in full["bid"]]
    assert times[0] == entry_bar - 50 * 60 and times[-1] == exit_bar + 20 * 60
    assert len(times) > 180 and entry_bar in times and exit_bar in times
    assert await paper.public_trade_chart(runtime, today, (entry + 1) * 1000, exit_at * 1000,
                                          classic=True, now=exit_bar + 22 * 60) is None


@pytest.mark.parametrize("target_text,command,target,closed", [
    ("68-72 buy zone", "B/u da yoping narx entry zoneda", 2, True),
    ("68-72 buy zone", "B/u da yoping narx entry zoneda", 1, False),
    ("68-73 buy zone", "B/u da yoping narx entry zoneda", 2, False),
    ("68-72 buy zone", "B/u ga obqoying", 2, False),
    ("68-72 buy zone", "B/u da yoping narx entry zoneda", None, False),
])
def test_tp200_closes_only_a_verified_link_and_can_take_the_next_sell(target_text, command, target, closed):
    def row(key, at, body, deleted=None, reply=None):
        return SimpleNamespace(id=key, message_id=key, received_at=datetime.fromtimestamp(at, UTC), text=body,
                               catchup=False, deleted_at=datetime.fromtimestamp(deleted, UTC) if deleted else None,
                               reply_to_message_id=reply)

    rows = [row(1, 2, "72-68 buy zone", deleted=4), row(2, 5, target_text), row(3, 7, command, reply=target),
            row(4, 9, "67-73 sell zone")]
    state = paper.new_day(1000, 1, REF, classic=True)
    paper.replay(state, paper.plans_from_rows(rows, include_reentries=True), [
        tick(2, 3666, 3666.028), tick(5, 3668.9, 3669), tick(6, 3667), tick(8, 3664.52), tick(9, 3669.167),
        tick(10, 3648.9, 3649.008), tick(11, 3654, 3654.026),
    ], 11, 0, close_plans=paper.close_plans_from_rows(rows))
    buy = state["signals"][0]
    assert [s["signal_id"] for s in state["signals"]] == ["1", "4"]
    assert state["signals"][1]["orders"][0]["result"]["cause"] == "tp"
    if closed:
        assert [o["result"]["cause"] for o in buy["orders"]] == ["channel_close", "channel_close"]
        assert [o["result"]["price"] for o in buy["orders"]] == [3664.52, 3664.52]
        assert state["net"] == pytest.approx(320.04)
    else:
        assert all(o["result"]["cause"] == "sl" for o in buy["orders"])


def test_tp75_uses_only_entry_levels_and_trails_after_fixing_tp1():
    state = paper.new_day(1000, 1, REF)
    first = plan("1", 2, "BUY NOW\nTP1 3599\nSL 4000")
    spoof_addon = plan("2", 9, "dalivka 75 SELL NOW\nTP 3000")
    paper.replay(state, [first, spoof_addon], [
        tick(2, 3599.9, 3600), tick(3, 3607.5),
    ], 3, 0)
    assert len(state["signals"]) == 1
    assert state["lots"] == (.07, .07)
    signal = state["signals"][0]
    first, runner = signal["orders"]
    assert (first["initial_sl"], first["tp"]) == (3595, 3607.5)
    assert first["result"]["net"] == 52.01 and first["result"]["cause"] == "tp"
    assert runner["result"] is None
    assert (runner["entry"], runner["opened_at"], runner["initial_sl"]) == (3600., 2, 3595.)
    assert paper.pnl(state, runner, 7.5) == pytest.approx(first["result"]["net"])
    assert not state["reached"]
    paper.replay(state, [spoof_addon], [tick(4, 3617), tick(5, 3622), tick(6, 3616.99), tick(9, 3618)], 10, 0)
    assert runner["result"]["cause"] == "trailing"
    assert runner["result"]["level"] == 3617
    assert signal["stop_moves"][0]["cause"] == "breakeven"
    assert any(move["cause"] == "day_goal" for move in signal["stop_moves"])
    assert state["net"] == pytest.approx(170.45)
    assert state["reached"]


def test_tp75_uses_realized_goal_and_reduces_the_next_pair_after_partial_profit():
    state = paper.new_day(1200, 1, REF)
    plans = [plan("1", 2, "BUY NOW"), plan("2", 7, "BUY NOW"), plan("3", 12, "BUY NOW")]
    paper.replay(state, plans, [tick(2, 3599.9, 3600), tick(3, 3607.5)], 3, 0)
    old_runner = state["signals"][0]["orders"][1]
    assert old_runner["sl"] > 3605
    assert state["net"] == pytest.approx(66.87)
    assert not state["reached"]
    paper.replay(state, plans, [tick(4, 3602.64)], 4, 0)
    assert old_runner["result"]["cause"] == "day_goal"
    assert state["net"] == pytest.approx(90)
    assert not state["reached"]
    paper.replay(state, plans, [tick(7, 3599.9, 3600)], 7, 0)
    first, runner = state["signals"][1]["orders"]
    assert first["lots"] == runner["lots"] == .02
    assert first["tp"] == 3607.57 and runner["tp"] is None
    paper.replay(state, plans, [tick(8, 3607.57), tick(9, 3608.2), tick(10, 3607.57), tick(12, 3608)], 12, 0)
    assert first["result"]["net"] == runner["result"]["net"] == 15.
    assert state["net"] == pytest.approx(120)
    assert state["reached"]
    assert len(state["signals"]) == 2


def test_tp75_recalculates_lot_and_target_after_a_reduced_pair_hits_stops():
    state = paper.new_day(1200, 1, REF)
    plans = [plan("1", 2, "BUY NOW"), plan("2", 7, "SELL NOW"), plan("3", 10, "SELL NOW")]
    paper.replay(state, plans, [tick(2, 3599.9, 3600), tick(3, 3607.5), tick(4, 3602.64)], 4, 0)
    assert state["net"] == pytest.approx(90)
    paper.replay(state, plans, [tick(7, 3600), tick(8, 3604.9, 3605), tick(10, 3600)], 10, 0)
    assert state["net"] == pytest.approx(69.72)
    assert state["full_stops"] == 1
    reduced, recovery = (signal["orders"] for signal in state["signals"][1:])
    assert [order["lots"] for order in reduced] == [.02, .02]
    assert reduced[0]["tp"] == 3592.43
    assert [order["lots"] for order in recovery] == [.04, .04]
    assert recovery[0]["tp"] == 3593.645
    assert paper.pnl(state, recovery[0], recovery[0]["entry"] - recovery[0]["tp"]) == pytest.approx(25.14)
    assert recovery[1]["tp"] is None


def test_tp75_accepts_third_entry_after_two_full_stops_at_same_lot():
    state = paper.new_day(1200, 1, REF)
    plans = [plan("1", 2, "BUY NOW"), plan("2", 4, "SELL NOW"), plan("3", 6, "BUY NOW")]
    paper.replay(state, plans, [tick(2, 3599.9, 3600), tick(3, 3595)], 3, 0)
    assert state["full_stops"] == 1
    paper.replay(state, plans, [tick(4, 3600), tick(5, 3604.9, 3605), tick(6, 3600)], 7, 0)
    assert [signal["side"] for signal in state["signals"]] == ["buy", "sell", "buy"]
    assert all([order["lots"] for order in signal["orders"]] == [.09, .09] for signal in state["signals"])
    assert state["signals"][2]["orders"][0]["tp"] == 3607.6
    assert state["full_stops"] == 2
    assert state["net"] == pytest.approx(-182.52)
    assert not state["reached"]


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


@pytest.mark.parametrize("include_reentries", [False, True])
def test_tp75_only_replays_reentry_in_the_mode_with_addons(include_reentries):
    state = paper.new_day(1000, 1, REF)
    posts = [(1, 2, "SELL NOW"), (2, 4, "Stop urdi, reentry beraman"),
             (3, 5, "65-70 reentry sell"), (3, 7, "65-70 reentry sell\n\nTP 45\nTP 25")]
    rows = [SimpleNamespace(id=i, message_id=key, received_at=datetime.fromtimestamp(at, UTC),
                            text=text, catchup=False, deleted_at=None)
            for i, (key, at, text) in enumerate(posts, 1)]
    plans = paper.plans_from_rows(rows, include_reentries=include_reentries)
    paper.replay(state, plans, [
        tick(2, 3661), tick(3, 3665.95, 3666), tick(4, 3667),
        tick(5, 3666.5), tick(7, 3666.6), tick(8, 3658.9, 3659.),
    ], 8, 0)
    assert state["full_stops"] == 1
    assert not state.get("addons")
    if not include_reentries:
        assert [signal["signal_id"] for signal in state["signals"]] == ["1"]
        assert state["net"] == pytest.approx(-70.98)
        return
    assert [signal["signal_id"] for signal in state["signals"]] == ["1", "3"]
    second = state["signals"][1]
    assert second["side"] == "sell" and second["entry"] == 3666.5
    assert len(second["orders"]) == 2 and second["orders"][0]["tp"] == 3659.
    assert second["orders"][0]["result"]["cause"] == "tp"


def test_tp75_sell_limit_replaces_pending_zone_after_market_wait_and_uses_bid():
    state = paper.new_day(1000, 1, REF)
    state.pop("pending_limits")
    revisions = [("1", 2, None, [(1, 2, "3698-3703 SELL ZONE"),
                                  (2, 400, "3700-3705 SELL ZONE")])]
    paper.replay(state, revisions, [tick(2, 3689), tick(303, 3690)], 303, 0)
    assert state["pending_limits"] == {"1": ["sell", 3698.]}
    assert not state["signals"]
    paper.replay(state, revisions, [tick(400, 3697), tick(401, 3698),
                                    tick(402, 3699.95, 3700.05)], 402, 0)
    assert state["pending_limits"] == {"1": ["sell", 3700.]}
    assert not state["signals"]
    paper.replay(state, revisions, [tick(403, 3700.05), tick(404, 3704.953, 3705.013)], 404, 0)
    signal, = state["signals"]
    assert (signal["side"], signal["entry_mode"], signal["entry"], signal["opened_at"]) == ("sell", "limit", 3700, 403)
    assert [(order["entry"], order["opened_at"], order["sl"]) for order in signal["orders"]] == [
        (3700, 403, 3705), (3700, 403, 3705),
    ]
    assert [order["result"]["cause"] for order in signal["orders"]] == ["sl", "sl"]
    assert signal["stop_moves"] == []
    assert round(state["net"], 2) == -71.16


def test_tp75_does_not_require_a_retracement_to_open_second_sell():
    state = paper.new_day(1000, 1, REF)
    plans = [plan("1", 2, "SELL NOW")]
    paper.replay(state, plans, [tick(2, 3700), tick(3, 3692.4, 3692.5), tick(4, 3689.9, 3690)], 4, 0)
    first, second = state["signals"][0]["orders"]
    assert first["result"]["cause"] == "tp"
    assert second["opened_at"] == first["opened_at"] == 2
    assert second["entry"] == first["entry"] == 3700
    assert second["tp"] is None and second["result"] is None
    assert any(move["cause"] == "breakeven" for move in state["signals"][0]["stop_moves"])
    assert state["signals"][0]["trail_move"] is not None


def test_tp75_deleted_post_cancels_pending_limit_before_fill():
    state = paper.new_day(1000, 1, REF)
    plans = [("1", 2, 400, [(1, 2, "3698-3703 SELL ZONE")])]
    paper.replay(state, plans, [tick(2, 3689), tick(399, 3694), tick(401, 3698.1)], 402, 0)
    assert not state["signals"] and not state["pending_limits"]


@pytest.mark.parametrize("prior_stops", [0, 2])
async def test_tp75_replays_channel_without_real_trades_and_rolls_paper_balance(data_dir, monkeypatch, prior_stops):
    await init_db()
    day = date(2026, 11, 25)
    first_tick = utc_start(day + timedelta(days=1)) - timedelta(seconds=10)
    at = first_tick.timestamp()
    async with session_scope() as session:
        source = Source(kind="telegram", chat_id=123, title="private channel", entity_type="channel", is_active=True)
        session.add(source)
        await session.flush()
        if prior_stops:
            control = {"start": day.isoformat(), "day": day.isoformat(), "source": source.id, "balance": 1000}
            state = paper.new_day(control["balance"], at - 1, REF)
            state.update(net=-141.96, full_stops=prior_stops)
            control_key, prefix = paper.storage_keys(False)
            await paper.set_setting(session, control_key, control)
            await paper.set_setting(session, prefix + day.isoformat(), state)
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
    assert result["full_stops"] == prior_stops
    assert result["balance"] == (972.56 if prior_stops else 1114.52)
    assert result["signals"][0]["orders"][1]["result"]["cause"] == "day_end"
    assert not any(value in str(snapshot) for value in ("private channel", "SELL NOW", "consumed"))
    assert (await paper.public_chart(day))["interval"] == 60
    async with session_scope() as session:
        assert (await paper.get_setting(session, paper.CONTROL))["day"] == "2026-11-26"
        assert (await session.scalars(select(Trade))).all() == []


def test_tp75_addon_can_enter_after_two_full_stops():
    state = paper.new_day(1000, 1, REF)
    entered = [plan("1", 2, "SELL NOW"), plan("2", 4, "SELL NOW")]
    addon = ("3", 6, None, [(6, "4000 dalivka")], [(4, "sell", None)])
    paper.replay(state, entered, [
        tick(2, 4000), tick(3, 4004.9, 4005), tick(4, 4000), tick(5, 4004.9, 4005),
        tick(6, 4000), tick(7, 3992.4, 3992.5),
    ], 8, 0, addon_plans=[addon])
    assert state["full_stops"] == 2
    assert state["addons"][0]["orders"][0]["result"]["cause"] == "tp"
    assert state["net"] == pytest.approx(-89.95)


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
                    kind="text", status="received", text="06dalivka✅",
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
    assert snapshot["tp75_start"] == day.isoformat()
    displayed = next(item for item in snapshot["week"]["days"] if item["date"] == day.isoformat())
    assert "tp75_addons" not in displayed
    baseline = displayed["tp75"]
    _, archived = await paper.public_days(day, day, include_addons=True)
    addons = archived[day.isoformat()]
    assert baseline["balance"] == 929.02
    assert len(baseline["signals"]) == 1 and baseline["full_stops"] == 1
    assert addons["balance"] == 981.03
    assert addons["full_stops"] == 1 and addons["addons_net"] == 52.01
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
