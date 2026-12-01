"""
trade_monitor.py

Live management of an open ORB trade on completed 1-minute candles.

Rules:
- Original stop stays in place until the trade has moved 50% of the way
  from entry to the liquidity target.
- At 50% of target, the stop moves to break-even (entry).
- After break-even, the stop trails behind each confirmed 1M swing
  (swing low for BUY, swing high for SELL). It only moves in the trade's
  favour, never back.
- If price hits the active stop, the trade exits.
- If price hits the target, the trade exits at target.

This module only decides actions. It does not place or modify broker orders.
Connect it to the executor/trade manager where the broker stop is updated.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any


@dataclass
class MonitoredTrade:
    symbol: str
    side: str                 # "BUY" or "SELL"
    entry: float
    initial_stop: float
    take_profit: float
    position_id: Any = None
    current_stop: float = 0.0
    breakeven_done: bool = False
    closed: bool = False
    close_reason: Optional[str] = None
    history: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self):
        if not self.current_stop:
            self.current_stop = self.initial_stop


class TradeMonitor:
    """Evaluates an open trade against completed 1M candles."""

    SWING_LOOKBACK = 2  # candles on each side needed to confirm a swing

    def __init__(self, breakeven_fraction: float = 0.5):
        self.breakeven_fraction = breakeven_fraction

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _is_buy(trade: MonitoredTrade) -> bool:
        return str(trade.side).upper() == "BUY"

    def _progress_level(self, trade: MonitoredTrade) -> float:
        """Price level at which break-even activates."""
        return trade.entry + self.breakeven_fraction * (trade.take_profit - trade.entry)

    def _best_price_since_entry(self, trade: MonitoredTrade, candles: List[Dict]) -> Optional[float]:
        """Most favourable price reached since entry (highest high for BUY, lowest low for SELL)."""
        if not candles:
            return None
        if self._is_buy(trade):
            return max(c["high"] for c in candles)
        return min(c["low"] for c in candles)

    def _confirmed_swing(self, trade: MonitoredTrade, candles: List[Dict]) -> Optional[float]:
        """
        Most recent confirmed swing in the protective direction:
        swing low for BUY, swing high for SELL.
        A candle is a swing only if it is more extreme than
        SWING_LOOKBACK candles on each side. The last SWING_LOOKBACK
        candles cannot be confirmed yet, so they are excluded.
        """
        k = self.SWING_LOOKBACK
        if len(candles) < 2 * k + 1:
            return None
        buy = self._is_buy(trade)
        # Scan from newest confirmable candle backwards
        for i in range(len(candles) - k - 1, k - 1, -1):
            window = candles[i - k:i + k + 1]
            mid = candles[i]
            if buy:
                if mid["low"] == min(c["low"] for c in window):
                    return mid["low"]
            else:
                if mid["high"] == max(c["high"] for c in window):
                    return mid["high"]
        return None

    def _stop_hit(self, trade: MonitoredTrade, candle: Dict) -> bool:
        if self._is_buy(trade):
            return candle["low"] <= trade.current_stop
        return candle["high"] >= trade.current_stop

    def _target_hit(self, trade: MonitoredTrade, candle: Dict) -> bool:
        if self._is_buy(trade):
            return candle["high"] >= trade.take_profit
        return candle["low"] <= trade.take_profit

    # ------------------------------------------------------------------
    # Main evaluation
    # ------------------------------------------------------------------
    def evaluate(self, trade: MonitoredTrade, candles_since_entry: List[Dict]) -> Dict[str, Any]:
        """
        candles_since_entry: completed 1M candles from the entry candle onward,
        oldest first, each a dict with open/high/low/close.

        Returns a dict:
          action: "HOLD" | "MOVE_STOP" | "EXIT_STOP" | "EXIT_TARGET"
          stop: current stop after this evaluation
          reason: short text for logs
        """
        if trade.closed:
            return {"action": "HOLD", "stop": trade.current_stop, "reason": "trade already closed"}

        if not candles_since_entry:
            return {"action": "HOLD", "stop": trade.current_stop, "reason": "no candles since entry"}

        last = candles_since_entry[-1]

        # 1. Exit checks on the latest completed candle.
        #    The stop is checked first, so a candle that touches both is treated as a stop-out.
        if self._stop_hit(trade, last):
            trade.closed = True
            trade.close_reason = "STOP"
            return {"action": "EXIT_STOP", "stop": trade.current_stop,
                    "reason": f"price hit stop {trade.current_stop}"}

        if self._target_hit(trade, last):
            trade.closed = True
            trade.close_reason = "TARGET"
            return {"action": "EXIT_TARGET", "stop": trade.current_stop,
                    "reason": f"price reached target {trade.take_profit}"}

        # 2. Break-even activation at 50% of the way to target.
        if not trade.breakeven_done:
            best = self._best_price_since_entry(trade, candles_since_entry)
            level = self._progress_level(trade)
            reached = best >= level if self._is_buy(trade) else best <= level
            if reached:
                trade.breakeven_done = True
                # Only tighten, never loosen.
                if self._is_buy(trade):
                    trade.current_stop = max(trade.current_stop, trade.entry)
                else:
                    trade.current_stop = min(trade.current_stop, trade.entry)
                return {"action": "MOVE_STOP", "stop": trade.current_stop,
                        "reason": f"50% of target reached, stop to break-even {trade.entry}"}
            return {"action": "HOLD", "stop": trade.current_stop,
                    "reason": "waiting for 50% of target"}

        # 3. Trail behind confirmed swings after break-even.
        swing = self._confirmed_swing(trade, candles_since_entry)
        if swing is not None:
            if self._is_buy(trade):
                new_stop = max(trade.current_stop, swing)
                # Never trail above the best price reached, and never past the last close.
                if new_stop > trade.current_stop and new_stop < last["close"]:
                    trade.current_stop = new_stop
                    return {"action": "MOVE_STOP", "stop": trade.current_stop,
                            "reason": f"trailed stop to swing low {swing}"}
            else:
                new_stop = min(trade.current_stop, swing)
                if new_stop < trade.current_stop and new_stop > last["close"]:
                    trade.current_stop = new_stop
                    return {"action": "MOVE_STOP", "stop": trade.current_stop,
                            "reason": f"trailed stop to swing high {swing}"}

        return {"action": "HOLD", "stop": trade.current_stop, "reason": "holding"}
