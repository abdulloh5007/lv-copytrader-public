"""Size a protected gold entry against the remaining daily profit goal."""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from app.trading import guards, pricing
from app.trading.daily_target import DailyGoal
from app.trading.symbols import Quote, SymbolRef

REWARD_RISK = 1.5
DAILY_RISK_FRACTION = 2 / 3
GOLD_RISK_CHANGED = "price no longer meets the daily sizing risk limit"
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class GoldDaySize:
    stop: float
    take_profit: float
    volume: float
    max_loss: float
    stop_loss: float
    take_profit_gain: float
    fallback_stop: bool
    fallback_target: bool
    sizing_bid: float
    sizing_ask: float


def _money_per_price(ref: SymbolRef) -> tuple[float, float]:
    tick = ref.trade_tick_size
    gain = ref.trade_tick_value
    loss = ref.trade_tick_value_loss or gain
    if any(not math.isfinite(value) or value <= 0 for value in (tick, gain, loss)):
        raise ValueError("broker tick values are unavailable")
    return loss / tick, gain / tick


def gold_size_error(ref: SymbolRef, quote: Quote, side: str, plan: GoldDaySize, *,
                    signal_ref: str | None = None) -> str | None:
    loss, gain = _money_per_price(ref)
    sign = 1 if side == "buy" else -1
    entry = quote.ask if side == "buy" else quote.bid
    risk = (entry - plan.stop) * sign * loss * plan.volume
    reward = (plan.take_profit - entry) * sign * gain * plan.volume
    if risk <= 0 or risk > plan.max_loss + 1e-7:
        if signal_ref is not None:
            log.info("gold_pre_send_risk_refused signal=%s side=%s sizing_bid=%s sizing_ask=%s "
                     "current_bid=%s current_ask=%s volume=%s sl=%s sizing_loss=%.4f "
                     "current_loss=%.4f max_loss=%.4f",
                     signal_ref, side, plan.sizing_bid, plan.sizing_ask, quote.bid, quote.ask,
                     plan.volume, plan.stop, plan.stop_loss, risk, plan.max_loss)
        return GOLD_RISK_CHANGED
    if reward <= 0:
        return "price has reached or passed the take-profit"
    if plan.fallback_target and reward + 1e-7 < risk * REWARD_RISK:
        return "price no longer meets the fallback TP reward requirement"
    return guards.check_stops_level(ref, side, entry, plan.stop, plan.take_profit,
                                    quote.bid, quote.ask, pending=False)


def size_gold_for_day(
    ref: SymbolRef, quote: Quote, side: str, *, channel_stop: float | None,
    fallback_distance: float, channel_targets: tuple[float, ...], goal: DailyGoal,
    max_volume: float,
) -> GoldDaySize | None:
    loss, gain = _money_per_price(ref)
    step = ref.volume_step
    if not math.isfinite(step) or step <= 0:
        raise ValueError("broker volume step is unavailable")
    sign = 1 if side == "buy" else -1
    entry = quote.ask if side == "buy" else quote.bid
    # A losing signal never increases the next position's risk budget.
    max_loss = min(goal.target, goal.remaining) * DAILY_RISK_FRACTION
    cushion = max(ref.point, quote.ask - quote.bid)
    fallback_stop = channel_stop is None
    fallback_target = not channel_targets
    if fallback_stop:
        # Keep the normal fallback distance when possible. Snap toward entry
        # before rounding SL away, so the minimum lot cannot exceed the budget.
        affordable = (math.floor((max_loss / (loss * ref.volume_min) - cushion) / ref.point + 1e-9)
                      * ref.point)
        distance = min(fallback_distance, affordable)
        channel_stop = entry - sign * distance
    stop = pricing.round_stop_away(ref, channel_stop, side, "sl")
    risk_per_lot = round((entry - stop) * sign, ref.digits) * loss
    if risk_per_lot <= 0:
        return None
    maximum = min(max_volume, ref.volume_max, max_loss / (risk_per_lot + cushion * loss))
    max_steps = math.floor(maximum / step + 1e-9)
    if round(max_steps * step, 8) < ref.volume_min:
        return None

    if fallback_target:
        volume = round(max_steps * step, 8)
        # Leave room for the threshold to close the order before the fallback TP.
        distance = max(risk_per_lot * REWARD_RISK / gain, goal.remaining / (volume * gain))
        target = entry + sign * (distance + ref.point)
    else:
        target = channel_targets[0]

    tp = pricing.round_stop_away(ref, target, side, "tp")
    reward_per_lot = round((tp - entry) * sign, ref.digits) * gain
    if reward_per_lot <= 0:
        return None
    # TP1 can contribute only part of the daily goal. Size within the risk limit.
    needed_steps = math.ceil(goal.remaining / (reward_per_lot * step) - 1e-9)
    min_steps = math.ceil(ref.volume_min / step - 1e-9)
    volume = round(min(max_steps, max(min_steps, needed_steps)) * step, 8)
    plan = GoldDaySize(stop, tp, volume, max_loss, risk_per_lot * volume,
                       reward_per_lot * volume, fallback_stop, fallback_target, quote.bid, quote.ask)
    return None if gold_size_error(ref, quote, side, plan) else plan
