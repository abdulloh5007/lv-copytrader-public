from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.config import settings
from app.db import init_db, session_scope, set_setting
from app.models import DailySimulation, Trade
from app.trading.daily_target import STATE_KEY, TARGET_REACHED, UNAVAILABLE, daily_target
from app.trading.performance import calendar_data, next_month, public_snapshot, report_html, utc_start, week_start
from tests.test_executor import _build


def row(ticket, *, pnl=None, cause=None, at=None, status="closed", external=False):
    return Trade(
        ticket=ticket, symbol="XAUUSDm", kind="position", side="buy", order_type=0,
        status=status, volume=.1, entry_price=2380, magic=settings.MAGIC_NUMBER,
        external=external, signal_ref="SIG:1:20", closed_at=at, profit=pnl, close_cause=cause,
    )


async def test_calendar_uses_tashkent_date_and_keeps_missing_pnl_distinct(data_dir):
    await init_db()
    start = date(2026, 8, 1)
    end = next_month(start)
    assert week_start(start) == date(2026, 7, 27) and end == date(2026, 9, 1)
    boundary = utc_start(date(2026, 8, 3))
    async with session_scope() as session:
        session.add_all([
            row(1, pnl=20, cause="sl", at=boundary - timedelta(seconds=1)),
            row(2, pnl=-10, cause="sl", at=boundary),
            row(3, pnl=999, external=True, at=boundary),
            row(4, at=boundary + timedelta(days=1)),
        ])
    cfg = settings.model_copy(update={"PERFORMANCE_START_DATE": start})
    result = await calendar_data(cfg, start, end, today=date(2026, 8, 6))
    assert len(result["days"]) == 31
    assert result["days"][0]["state"] == "weekend"
    assert result["days"][1]["state"] == "win" and result["days"][1]["stops"] == 1
    assert result["days"][2]["net"] == -10
    assert result["days"][3]["state"] == "unknown"
    assert result["days"][4]["state"] == "idle"
    assert result["days"][6]["state"] == "future"
    assert (result["net"], result["active_days"], result["win_days"], result["loss_days"], result["unknown"]) == (10, 3, 1, 1, 1)
    attachment = report_html("month", result, "USD")
    assert b"+10.00 USD" in attachment and b"Unknown results: 1" in attachment
    assert b"SIG:1:20" not in attachment


async def test_public_notes_use_daily_goal_and_only_safe_simulation_totals(data_dir):
    await init_db()
    start, today = date(2026, 11, 25), date(2026, 11, 26)
    closed_at = utc_start(start) + timedelta(hours=1)

    def simulated(key, day, *, pnl, currency="USD"):
        return DailySimulation(
            key=key, day=day, signal_ref="SIG:1:20", symbol="XAUUSDm", side="buy", currency=currency,
            volume=.01, entry=2380, sl=2370, tp=2390, gain_per_price=100, loss_per_price=100,
            opened_at=1, searched_until=2, status="open" if pnl is None else "closed", pnl=pnl,
        )

    async with session_scope() as session:
        await set_setting(session, STATE_KEY, {"date": today.isoformat(), "reached": True})
        session.add_all([
            row(1, pnl=20.34, cause="daily_target", at=closed_at),
            simulated("closed-at-cap:1", "2026-11-25", pnl=3.35),
            simulated("post-cap:2", "2026-11-25", pnl=None),
            simulated("closed-at-cap:3", "2026-11-24", pnl=42),
            simulated("closed-at-cap:4", "2026-11-25", pnl=58, currency="EUR"),
        ])
    cfg = settings.model_copy(update={"PERFORMANCE_START_DATE": start, "PERFORMANCE_CURRENCY": "USD"})
    data = await public_snapshot(cfg, today)
    for period in ("week", "month"):
        days = {item["date"]: item for item in data[period]["days"]}
        assert days["2026-11-25"]["net"] == 20.34
        assert days["2026-11-25"]["goal_reached"] is True
        assert days["2026-11-25"]["simulation"] == {"gross": 3.35, "closed": 1, "open": 1}
        assert days["2026-11-26"]["goal_reached"] is True
        assert "simulation" not in days["2026-11-24"]
    assert "SIG:1:20" not in str(data) and "XAUUSDm" not in str(data)


async def test_public_balances_show_active_ledgers_and_tp200_small_sizing(data_dir):
    from app.trading.lot_comparison import PREFIX
    from app.trading.tp75_simulation import storage_keys

    await init_db()
    day = date(2026, 12, 3)
    key = day.isoformat()
    async with session_scope() as session:
        await set_setting(session, PREFIX + key, {"target": 20, "opened": [{"result": {"gross": -7.51}}],
                                                 "net": -7.51, "reached": False, "pip": .1})
        for index, (addons, classic) in enumerate(((False, False), (True, False), (False, True))):
            control, prefix = storage_keys(addons, classic=classic)
            await set_setting(session, control, {"start": key, "day": key, "balance": 1000 + index})
            if not addons:
                await set_setting(session, prefix + key, {"opening": 1000 + index, "net": -10.52, "signals": []})
    cfg = settings.model_copy(update={"PERFORMANCE_START_DATE": day, "PERFORMANCE_CURRENCY": "USD"})
    snapshot = await public_snapshot(cfg, day, account_balance=115.75)
    assert snapshot["balances"] == {"actual": 115.75, "tp75": 989.48, "tp200": 991.48}
    assert snapshot["tp200_small"] == {"scale": .1, "starting_balance": 1000}
    current = next(item for item in snapshot["week"]["days"] if item["date"] == key)
    assert "comparison" not in current and "tp75_addons" not in current


@pytest.mark.parametrize("side,sign", [("buy", 1), ("sell", -1)])
def test_exit_review_tracks_channel_targets_and_price_after_first_tp(side, sign):
    from app.trading.exit_review import initial_review, replay

    trade = SimpleNamespace(closed_at=datetime(2026, 11, 25, 12, tzinfo=UTC), side=side,
                            entry_price=100, close_price=100 + 2 * sign,
                            tp=100 + 4 * sign, sl=100 - 5 * sign,
                            volume=.01, profit=2, close_cause="daily_target")
    ref = SimpleNamespace(trade_tick_size=.01, trade_tick_value=1, trade_tick_value_loss=1, pip_size=.1)
    state = initial_review(trade, ref)
    start = state["closed_at"]
    events = [{"id": 1, "at": start - 1, "targets": [100 + 4 * sign, 100 + 7 * sign]},
              {"id": 2, "at": start + 2, "progress": {"pips": 80, "target": 2}},
              {"id": 3, "at": start + 3, "close": True}]
    def quotes(values):
        points = []
        for seconds, distance in values:
            p = 100 + sign * distance
            points.append(((start + seconds) * 1000, p if sign == 1 else p - .1, p + .1 if sign == 1 else p))
        return points
    replay(state, quotes([(1, 4), (2, 7)]), events, start + 2, 0)
    replay(state, quotes([(3, 6), (4, 11), (5, -6)]), events, start + 5, 0)
    assert state["fixed"]["result"]["gross"] == 4
    assert state["targets"]["2"]["result"]["gross"] == 7
    assert state["channel"]["result"]["gross"] == 6 and state["channel"]["result"]["cause"] == "channel_close"
    assert state["best"]["gross"] == 11 and state["worst"]["gross"] == -6
    assert state["milestones"][0]["observed_pips"] == 70


def test_exit_review_keeps_a_first_stop_even_if_price_later_reaches_tp():
    from app.trading.exit_review import initial_review, replay

    trade = SimpleNamespace(closed_at=datetime(2026, 11, 25, 12, tzinfo=UTC), side="sell",
                            entry_price=100, close_price=98, tp=90, sl=105,
                            volume=.01, profit=2, close_cause="daily_target")
    ref = SimpleNamespace(trade_tick_size=.01, trade_tick_value=1, trade_tick_value_loss=1, pip_size=.1)
    state = initial_review(trade, ref)
    start = state["closed_at"]
    ticks = [((start + 1) * 1000, 105, 105.2), ((start + 2) * 1000, 89.9, 90)]
    replay(state, ticks, [], start + 2, 0)
    assert state["fixed"]["result"]["cause"] == "sl"
    assert state["fixed"]["result"]["gross"] == -5.2
    assert state["best"]["gross"] == 10


@pytest.mark.parametrize(("side", "direction"), [("buy", 1), ("sell", -1)])
def test_lot_comparison_counts_prior_stop_towards_the_daily_goal(side, direction):
    from app.trading.lot_comparison import new_day, replay

    ref = SimpleNamespace(pip_size=.1, trade_tick_value=1, trade_tick_value_loss=1, trade_tick_size=.01)
    state = new_day([[1, 3601, side, 100], [2, 3606, side, 100], [3, 3610, side, 100]], 28, ref)

    def quote(at, move):
        price = 100 + direction * move
        return at * 1000, price if direction == 1 else price - 0.1, price + 0.1 if direction == 1 else price

    replay(state, [quote(3600, -20), quote(3601, 2.7), quote(3604, -7.5)], 3604, 0)
    assert state["opened"][0]["result"]["cause"] == "sl"
    assert state["opened"][0]["best_pips"] == 27
    replay(state, [quote(3606, 14), quote(3607, 21.49)], 3607, 0)
    assert state["net"] == -15 and state["opened"][1]["result"] is None
    assert state["opened"][1]["tp"] == 100 + direction * 21.5
    replay(state, [quote(3609, 21.5), quote(3610, 22), quote(3900, 25)], 3900, 0)
    assert state["net"] == 28 and state["reached"] is True and len(state["opened"]) == 2
    assert state["opened"][1]["result"] == {"at": 3609, "cause": "tp", "gross": 43, "price": 100 + direction * 21.5}
    assert state["bid"][-1][0] == 3900 and state["ask"][-1][0] == 3900


def test_lot_comparison_closes_both_positions_when_combined_profit_reaches_goal():
    from app.trading.lot_comparison import new_day, replay

    ref = SimpleNamespace(pip_size=.1, trade_tick_value=1, trade_tick_value_loss=1, trade_tick_size=.01)
    state = new_day([[1, 3601, "buy", 100], [2, 3602, "buy", 101]], 28, ref)
    replay(state, [(3601000, 100, 100.1), (3602000, 101, 101.1), (3603000, 107.49, 107.59)], 3603, 0)
    assert state["net"] == 0 and not state["reached"]
    replay(state, [(3604000, 107.5, 107.6)], 3604, 0)
    assert state["reached"] and state["net"] == 28
    assert [(t["result"]["at"], t["result"]["gross"]) for t in state["opened"]] == [(3604, 15), (3604, 13)]


async def test_lot_comparison_loads_archived_balance_and_publishes_candles_separately(data_dir, monkeypatch):
    from app.db import get_setting
    from app.trading.lot_comparison import BALANCE_PREFIX, PREFIX, advance, public_chart, public_days

    _, _, runtime = await _build(data_dir)
    runtime.settings = settings.model_copy(update={"PERFORMANCE_START_DATE": date(2026, 11, 25)})
    closed = datetime(2026, 11, 25, 12, tzinfo=UTC)
    day_end = utc_start(date(2026, 11, 26)).replace(tzinfo=UTC).timestamp()
    opened = (closed - timedelta(minutes=3)).timestamp()
    async with session_scope() as session:
        trade = row(1, pnl=-15, cause="sl", at=closed.replace(tzinfo=None))
        trade.volume = 0.01
        trade.opened_at = (closed - timedelta(minutes=3)).replace(tzinfo=None)
        trade.entry_price, trade.close_price = 2380, 2365
        session.add(trade)
        await set_setting(session, BALANCE_PREFIX + "2026-11-25", {"balance": 140, "currency": "USD"})

    async def offset(*args): return 0

    async def quotes(symbol, left, right):
        return [[int(at * 1000), px, px + .1] for at, px in ((opened, 2380), (opened + 1, 2390), (opened + 61, 2394))
                if left <= at <= right]

    monkeypatch.setattr(runtime.rpc, "copy_quote_ticks", quotes, raising=False)
    monkeypatch.setattr("app.trading.lot_comparison.server_time_offset", offset)
    await advance(runtime, day_end + 30)
    await advance(runtime, day_end + 30)
    selected = date(2026, 11, 25)
    published = (await public_days(selected, selected))[selected.isoformat()]
    assert published["target"] == 28 and published["reached"]
    [trade] = published["opened"]
    assert trade["tp"] == 2394 and trade["result"]["gross"] == 28
    assert set(published) == {"target", "opened", "reached", "pip", "balance"}
    assert published["balance"] == 168
    candles = await public_chart(selected)
    assert candles["interval"] == 60
    assert [candle[2] for candle in candles["bid"]] == [2390, 2394]

    legacy = PREFIX + selected.isoformat()
    async with session_scope() as session:
        state = await get_setting(session, legacy)
        state.pop("interval")
        state.pop("candle_through")
        state["bid"] = state["ask"] = [[opened, 2380, 2394, 2380, 2394]]
        await set_setting(session, legacy, state)
    assert (await public_chart(selected))["interval"] == 300
    await advance(runtime, day_end + 30)
    await advance(runtime, day_end + 30)
    assert await public_chart(selected) == candles
    assert (await public_days(selected, selected))[selected.isoformat()] == published


async def test_lot_comparison_recovers_opening_balance_from_verified_broker_deals(data_dir, monkeypatch):
    from app.trading.lot_comparison import opening_balance

    _, _, runtime = await _build(data_dir)
    async with session_scope() as session:
        await set_setting(session, "trading.account_binding", {"login": 12, "server": "Demo"})
    selected = date(2026, 11, 25)
    at = utc_start(selected).replace(tzinfo=UTC).timestamp()

    async def account_info():
        return SimpleNamespace(login=12, server="Demo", currency="USD", balance=159)

    async def deals(*args):
        return [SimpleNamespace(position_id=ticket, type=kind, time=at + 60, profit=profit, swap=0, commission=fee)
                for ticket, kind, profit, fee in ((61, 0, 10, -1), (0, 2, 10, 0), (0, 3, 30, 0))]

    monkeypatch.setattr(runtime.rpc, "account_info", account_info)
    monkeypatch.setattr(runtime.rpc, "history_deals_get", deals)
    assert await opening_balance(runtime, selected, {61}, 0, at + 120) == 140
    assert await opening_balance(runtime, selected, {62}, 0, at + 120) is None


async def test_daily_target_latches_and_does_not_close_unrelated_positions(data_dir, monkeypatch):
    executor, _, runtime = await _build(data_dir)
    runtime.settings = settings.model_copy(update={"DAILY_PROFIT_TARGET_PERCENT": 20})
    async with session_scope() as session:
        await set_setting(session, "trading.account_binding", {"login": 12, "server": "Demo"})
        session.add(row(55, status="open"))
    account = SimpleNamespace(login=12, server="Demo", balance=100, currency="USD")
    positions = [
        SimpleNamespace(ticket=55, type=0, magic=settings.MAGIC_NUMBER, symbol="XAUUSDm", profit=0, swap=0),
        SimpleNamespace(ticket=99, type=0, magic=0, symbol="XAUUSDm", profit=900, swap=0),
    ]
    closes = []

    async def account_info(): return account
    async def positions_get(): return positions
    async def orders_get(): return []
    async def deals(*args): return []
    async def offset(*args): return 0
    async def close(ctx, *, ticket, **kwargs):
        closes.append(ticket)
        return {"ok": False}

    monkeypatch.setattr(runtime.rpc, "account_info", account_info)
    monkeypatch.setattr(runtime.rpc, "positions_get", positions_get)
    monkeypatch.setattr(runtime.rpc, "orders_get", orders_get)
    monkeypatch.setattr(runtime.rpc, "history_deals_get", deals)
    monkeypatch.setattr(executor, "close_position", close)
    monkeypatch.setattr("app.trading.daily_target.server_time_offset", offset)

    now = datetime(2026, 11, 24, 18, 59, tzinfo=UTC)
    assert await daily_target(runtime, now=now) is None
    positions[0].profit = 20
    assert await daily_target(runtime, now=now + timedelta(seconds=30)) == TARGET_REACHED
    assert await daily_target(runtime, now=now + timedelta(seconds=40)) == TARGET_REACHED
    assert closes == [55] and await runtime.armed()
    assert await daily_target(runtime, now=now + timedelta(minutes=1)) is None
    account.login = 13
    assert await daily_target(runtime, now=now + timedelta(minutes=2)) == UNAVAILABLE
    assert closes == [55]


async def test_scheduled_daily_target_starts_at_tashkent_midnight(data_dir):
    _, _, runtime = await _build(data_dir)
    runtime.settings = settings.model_copy(update={
        "DAILY_PROFIT_TARGET_PERCENT": 20,
        "DAILY_PROFIT_TARGET_START_DATE": date(2026, 11, 25),
    })
    midnight = datetime(2026, 11, 24, 19, 0, tzinfo=UTC)

    assert await daily_target(runtime, now=midnight - timedelta(seconds=1)) is None
    assert await daily_target(runtime, now=midnight) == UNAVAILABLE  # No verified account binding.


@pytest.mark.parametrize("text,tp,direction,reaches_daily_goal", [
    ("XAUUSD BUY 2378-2382 SL 2373 TP 2403 TP 2420", 2403, 1, True),
    ("XAUUSD SELL 2378-2382 SL 2387 TP 2357 TP 2340", 2357, -1, True),
    ("XAUUSD BUY 2378-2382 SL 2373 TP 2385 TP 2420", 2385, 1, False),
    ("XAUUSD SELL 2378-2382 SL 2387 TP 2375 TP 2340", 2375, -1, False),
])
async def test_daily_gold_uses_channel_tp1_and_keeps_daily_goal(data_dir, text, tp, direction, reaches_daily_goal):
    from app.models import Source
    from tests.test_fast_entry import _ScriptedProvider, _drive, _install_provider, _seed

    _, broker, runtime = await _build(data_dir, balance=100.08)
    runtime.settings = settings.model_copy(update={
        "DAILY_PROFIT_TARGET_PERCENT": 20,
        "DAILY_PROFIT_DYNAMIC_GOLD_SIZE": True,
    })
    account = broker.m_account_info()
    chat = -1005555555555
    async with session_scope() as session:
        session.add(Source(kind="telegram", chat_id=chat, title="Gold", entity_type="channel", is_active=True))
        await set_setting(session, "ingest.research_only_chat_id", chat)
        await set_setting(session, "trading.uz_gold_policy", {"enabled": True, "total_lots": 0.2, "stop_distance": 15})
        await set_setting(session, "trading.account_binding", {"login": account["login"], "server": account["server"]})

    provider = _ScriptedProvider("yes")
    _install_provider(runtime, provider)
    _, message = await _seed(text, message_id=9876)
    result = await _drive(runtime, provider, message)
    assert result["decision"] == "acted", result
    assert len(broker.positions) == 1
    position = next(iter(broker.positions.values()))
    assert position["volume"] == 0.01
    assert position["tp"] == tp
    assert (position["price_open"] - position["sl"]) * direction > 0
    if not reaches_daily_goal:
        assert abs(position["tp"] - position["price_open"]) < 1.5 * abs(position["price_open"] - position["sl"])
        return
    broker.move("XAUUSDm", 2380 + 22 * direction)
    position["profit"] = broker.m_account_info()["profit"]
    assert await daily_target(runtime) == TARGET_REACHED
    assert not broker.positions and await runtime.armed()

    from app.trading.daily_simulation import summary
    from app.trading.performance import TZ

    broker.move("XAUUSDm", 2380)
    sends_before = sum(method == "order_send" for method, _ in broker.calls)
    _, shadow_message = await _seed(text, message_id=9877)
    shadow = await _drive(runtime, provider, shadow_message)
    assert "simulated trade" in shadow["summary"]
    assert sum(method == "order_send" for method, _ in broker.calls) == sends_before
    snapshot = await summary(datetime.now(TZ).date().isoformat())
    assert snapshot["open"] == 2
    assert {row["continuation"] for row in snapshot["positions"]} == {False, True}


async def test_gold_daily_sizing_fallback_uses_a_protected_order(data_dir):
    from app.trading.daily_gold_size import gold_size_error, size_gold_for_day
    from app.trading.daily_target import DailyGoal

    _, _, runtime = await _build(data_dir)
    ref = await runtime.resolver.get("XAUUSDm")
    quote = await runtime.resolver.quote(ref.name)
    goal = DailyGoal(20.02, 20.02)
    plan = size_gold_for_day(ref, quote, "buy", channel_stop=None, fallback_distance=15,
                            channel_targets=(), goal=goal, max_volume=1)
    assert plan is not None and plan.fallback_stop and plan.fallback_target
    assert plan.stop_loss <= goal.target / 1.5
    assert plan.take_profit_gain > goal.remaining
    assert gold_size_error(ref, quote, "buy", plan) is None
    assert size_gold_for_day(ref, quote, "buy", channel_stop=quote.ask - 16, fallback_distance=15,
                             channel_targets=(quote.ask + 60,), goal=goal, max_volume=1) is None
    remaining = DailyGoal(20.02, 50)
    partial = size_gold_for_day(ref, quote, "buy", channel_stop=quote.ask - 10, fallback_distance=15,
                                channel_targets=(quote.ask + 20, quote.ask + 50), goal=remaining, max_volume=1)
    assert partial is not None and partial.volume == 0.01
    assert partial.take_profit == pytest.approx(quote.ask + 20)
    assert partial.take_profit_gain < remaining.remaining
    close_tp = size_gold_for_day(ref, quote, "buy", channel_stop=quote.ask - 10, fallback_distance=15,
                                 channel_targets=(quote.ask + 5, quote.ask + 50), goal=remaining, max_volume=1)
    assert close_tp is not None and not close_tp.fallback_target and close_tp.volume == 0.01
    assert close_tp.take_profit == pytest.approx(quote.ask + 5)
    assert close_tp.take_profit_gain < close_tp.stop_loss * 1.5
    assert gold_size_error(ref, quote, "buy", close_tp) is None
    assert gold_size_error(ref, quote, "buy", replace(close_tp, fallback_target=True))


async def test_daily_simulation_replays_first_bid_or_ask_exit_without_broker_writes(data_dir, monkeypatch):
    from app.trading.daily_simulation import advance, record, summary
    from app.trading.performance import TZ

    _, broker, runtime = await _build(data_dir)
    ref = await runtime.resolver.get("XAUUSDm")
    start = datetime(2026, 11, 24, 12, tzinfo=UTC).timestamp()
    for side, stop, tp in (("buy", 2375, 2390), ("sell", 2385, 2370)):
        assert await record(key=side, signal_ref=f"test:{side}", ref=ref, side=side, volume=0.01,
                            entry=2380, sl=stop, tp=tp, currency="USD", opened_at=start)

    async def offset(*args):
        return 10800

    async def history(symbol, lower, upper):
        assert symbol == "XAUUSDm" and lower == start + 10800
        # At 2384.90 bid is still below the short SL, but ask trips it. Later the buy takes profit.
        return [[int((start + 10801) * 1000), 2384.90, 2385.20],
                [int((start + 10802) * 1000), 2391.00, 2391.20]]

    monkeypatch.setattr("app.trading.daily_simulation.server_time_offset", offset)
    monkeypatch.setattr(runtime.rpc, "copy_quote_ticks", history, raising=False)
    await advance(runtime, now=start + 5)
    await advance(runtime, now=start + 10)
    value = await summary(datetime.fromtimestamp(start, TZ).date().isoformat())
    assert value["open"] == 0 and value["wins"] == value["losses"] == 1
    assert value["estimated_gross_pnl"] == {"USD": 4.80}
    assert not any(method == "order_send" for method, _ in broker.calls)


async def test_performance_api_only_exposes_enabled_snapshot(data_dir, monkeypatch):
    import httpx

    from app.main import create_app

    monkeypatch.setattr(settings, "SP_ALLOW_UNAUTHENTICATED", False)
    monkeypatch.setattr(settings, "SP_ALLOWED_HOSTS", "testserver")
    monkeypatch.setattr(settings, "PERFORMANCE_START_DATE", date(2026, 1, 1))
    monkeypatch.setattr(settings, "PERFORMANCE_PUBLIC", False)
    dist = data_dir / "static"
    dist.mkdir(exist_ok=True)
    bootstrap = "document.documentElement.lang = 'en';"
    (dist / "index.html").write_text(f"<script>{bootstrap}</script><p>Dashboard</p>")
    (dist / "performance.html").write_text(f"<script>{bootstrap}</script><p>Performance entry</p>")
    monkeypatch.setattr(settings, "FRONTEND_DIST", str(dist))
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        assert (await client.get("/api/performance")).status_code == 404
        document = await client.get("/performance")
        assert document.status_code == 200 and "Performance entry" in document.text
        assert "sha256-" in document.headers["Content-Security-Policy"]
        assert (await client.get("/performance/")).text == document.text
        assert (await client.get("/api/history/trades")).status_code == 401
        assert (await client.get("/api/performance/simulation")).status_code == 401
        monkeypatch.setattr(settings, "PERFORMANCE_PUBLIC", True)
        assert (await client.get("/api/performance")).status_code == 503
        app.state.performance_snapshot = {"today": "2026-11-24", "currency": "USD"}
        response = await client.get("/api/performance")
        assert response.json() == app.state.performance_snapshot
        assert response.headers["Cache-Control"] == "no-store"
        assert (await client.post("/api/performance")).status_code == 401


async def test_report_is_sent_once_and_only_to_a_configured_private_chat(data_dir):
    import httpx

    from app.db import get_setting
    from app.telegram.notifier import Notifier

    await init_db()
    runtime = SimpleNamespace(settings=settings)
    notifier = Notifier(runtime)
    calls = []

    def telegram(request):
        calls.append(request.read())
        assert request.url.path.endswith("/sendDocument")
        return httpx.Response(200, json={"ok": True})

    data = {"start": "2026-11-01", "end": "2026-11-30", "active_days": 2, "win_days": 1,
            "loss_days": 1, "net": 3.25}
    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
        notifier._client = client
        async with session_scope() as session:
            await set_setting(session, "notifier.bot_token", "12345:mock", secret=True)
            await set_setting(session, "notifier.enabled", True)
            await set_setting(session, "notifier.chat_id", -22)
        await notifier.send_performance_report("performance.report.month.2026-12-01", "month", data, b"<html>")
        assert not calls
        async with session_scope() as session:
            await set_setting(session, "notifier.chat_id", 22)
        key = "performance.report.month.2026-12-01"
        await notifier.send_performance_report(key, "month", data, b"<html>")
        await notifier.send_performance_report(key, "month", data, b"<html>")
        assert len(calls) == 1 and b"lvct-month-2026-11-01.html" in calls[0]
        async with session_scope() as session:
            assert await get_setting(session, key) == "sent"
