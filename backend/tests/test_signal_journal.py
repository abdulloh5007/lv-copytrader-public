from datetime import UTC, datetime, timedelta

import httpx

from app.config import settings
from app.db import init_db, session_scope, set_setting
from app.models import Message, Run, RunStep, Source
from app.trading.performance import TZ, utc_start
from app.trading.signal_journal import EQUITY_PREFIX, journal, replay_ticks


def test_stops_use_ask_for_sell_and_ignore_tp_touch_before_edit():
    revisions = [(100, "SELL NOW"), (140, "SELL NOW TP 2375")]
    ticks = [(100, 2380, 2380.1), (110, 2387.4, 2387.6), (130, 2374, 2374.1),
             (140, 2377, 2377.1), (150, 2374, 2374.1)]
    result = replay_ticks(revisions, ticks, .1)
    assert result["entry"] == {"at": 100, "price": 2380, "side": "sell"}
    assert result["stops"][75] == {"at": 110, "price": 2387.6}
    assert result["stops"][150] is None
    assert result["tp"] == {"at": 150, "price": 2375}


def test_replay_does_not_enter_after_the_five_minute_window():
    result = replay_ticks([(100, "XAUUSD BUY 2379-2382 TP 2390")],
                          [(100, 2384, 2384.1), (401, 2380, 2380.1)], .1)
    assert result["status"] == "no_entry" and result["entry"] is None
    assert result["quote"]["at"] == 100


async def test_journal_groups_edits_preserves_entry_refusal_and_reports_sampled_risk(data_dir):
    await init_db()
    now = datetime.now(UTC)
    posted = max(utc_start(now.astimezone(TZ).date()), now.replace(tzinfo=None) - timedelta(minutes=4))
    async with session_scope() as session:
        source = Source(kind="telegram", chat_id=-10001, entity_type="channel", title="Test channel")
        session.add(source)
        await session.flush()
        base = Message(source_id=source.id, message_id=10, kind="text", status="processed",
                       text="SELL NOW", posted_at=posted, received_at=posted + timedelta(seconds=1))
        edited = Message(source_id=source.id, message_id=10, kind="text", status="processed", revision=2,
                         edit_date=int(now.timestamp()), text="SELL NOW TP 2375", posted_at=posted,
                         received_at=posted + timedelta(seconds=4))
        session.add_all([base, edited])
        await session.flush()
        session.add_all([
            Run(id="entry", message_row_id=base.id, source_id=source.id, status="finished", decision="ignored",
                summary="Quote outside entry zone", started_at=posted + timedelta(seconds=2),
                finished_at=posted + timedelta(seconds=3)),
            Run(id="edit", message_row_id=edited.id, source_id=source.id, status="finished", decision="ignored",
                summary="No live positions match", started_at=posted + timedelta(seconds=5)),
        ])
        await session.flush()
        session.add(RunStep(run_id="entry", idx=0, type="tool_result", name="gold_channel_entry", ok=False,
                            created_at=posted + timedelta(seconds=3)))
        start = int(now.timestamp()) - 90
        await set_setting(session, EQUITY_PREFIX + now.astimezone(TZ).date().isoformat(), [[start, 8], [start + 60, -3]])
    async with session_scope() as session:
        result = await journal(settings, session, "month")
    [signal] = result["rows"]
    assert signal["reason"] == "Quote outside entry zone"
    assert signal["status"] == "skipped" and signal["revisions"] == 2
    assert signal["changes"][-1]["reason"] == "No live positions match"
    assert result["drawdown"] == 11 and result["samples"] == 2


async def test_signal_journal_and_replay_are_private(data_dir, monkeypatch):
    from app.main import create_app

    monkeypatch.setattr(settings, "SP_ALLOW_UNAUTHENTICATED", False)
    monkeypatch.setattr(settings, "SP_ALLOWED_HOSTS", "testserver")
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        assert (await client.get("/api/history/signals")).status_code == 401
        assert (await client.get("/api/history/signals/1/replay")).status_code == 401
