"""Vrotex Bot V1 - Central Strategy Authorization Engine.

Integration 4: independent strategy authorization routes.

This module deliberately contains no Master SMC imports, SMC scoring,
SMC evidence adapters, or strategy-to-strategy dependencies. ORB is
validated from ORB-owned breakout/M1/retest evidence only.

Authorization here means strategy approval only. The shared Risk Manager
(Integration 5) must still approve the candidate before execution.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Dict, Iterable, Optional, Tuple


class CentralAuthorizationError(ValueError):
    """Raised when an authorization request is malformed."""


class CentralAuthorizationEngine:
    VERSION = "1.0"
    ORB_SYMBOLS = ("EURUSD", "GBPUSD", "BTCUSD")
    ORB_SESSIONS = ("ASIAN", "LONDON", "NEW_YORK")
    ORB_DIRECTIONS = ("BULLISH", "BEARISH")
    ORB_ENTRY_MODELS = ("LIMIT", "CONFIRMATION")
    ORB_ZONE_TYPES = ("ORB_RANGE_BOUNDARY",)

    def __init__(self, allowed_orb_symbols: Optional[Iterable[str]] = None):
        symbols = allowed_orb_symbols or self.ORB_SYMBOLS
        self.allowed_orb_symbols = frozenset(
            str(symbol).strip().upper() for symbol in symbols
        )
        self._lock = RLock()
        self._orb_approvals: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._orb_rejections: Dict[Tuple[str, str], Dict[str, Any]] = {}

    @staticmethod
    def _dict(value: Any) -> dict:
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _list(value: Any) -> list:
        return list(value) if isinstance(value, (list, tuple)) else []

    @staticmethod
    def _number(value: Any) -> Optional[float]:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if number == number and abs(number) != float("inf") else None

    @staticmethod
    def _timestamp(value: Any) -> Optional[datetime]:
        if isinstance(value, datetime):
            stamp = value
        elif isinstance(value, str):
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return None
        if stamp.tzinfo is None:
            return None
        return stamp.astimezone(timezone.utc)

    @staticmethod
    def _result(approved: bool, reason: str, **details: Any) -> dict:
        return {
            "success": approved,
            "strategy": "ORB",
            "authorization_status": (
                "STRATEGY_APPROVED_PENDING_RISK"
                if approved else "STRATEGY_REJECTED"
            ),
            "strategy_authorized": approved,
            # Risk Manager and Execution are later integration stages.
            "execution_authorized": False,
            "reason": reason,
            "authorized_at": datetime.now(timezone.utc).isoformat(),
            **details,
        }

    def authorize_orb_candidate(
        self,
        candidate: dict,
        breakout: dict,
        opening_range: Optional[dict] = None,
    ) -> dict:
        """Authorize an ORB candidate against the full ORB strategy.

        The gate does not trust the engine blindly. It checks every step the
        candidate must have passed:
          1. Breakout: confirmed, same session, symbol and direction.
          2. Zone: an order block or fair value gap, inside the opening range,
             and listed on the breakout.
          3. Retest: the retest candle touches the zone, and happens within
             the retest window after the breakout.
          4. Reaction and order of events: breakout, retest and entry in time
             order.
          5. Levels: stop beyond the zone, target on the correct side, and at
             least 1:3 from entry.
        One approval per session and symbol, as before.
        """
        ORB_RETEST_WINDOW_MINUTES = 60
        candidate = self._dict(candidate)
        breakout = self._dict(breakout)
        opening_range = self._dict(opening_range)

        strategy = str(candidate.get("strategy", "")).strip().upper()
        session = str(candidate.get("session", "")).strip().upper()
        symbol = str(candidate.get("symbol", "")).strip().upper()
        direction = str(candidate.get("direction", "")).strip().upper()
        entry_model = str(candidate.get("entry_model", "")).strip().upper()
        order_type = str(candidate.get("order_type", "")).strip().upper()
        zone_type = str(candidate.get("zone_type", "")).strip().upper()
        target_type = str(candidate.get("target_type", "")).strip().upper()

        def reject(reason: str) -> dict:
            result = self._result(False, reason, session=session, symbol=symbol)
            with self._lock:
                if session and symbol:
                    self._orb_rejections[(session, symbol)] = deepcopy(result)
            return result

        # Candidate identity
        if strategy != "ORB":
            return reject("STRATEGY_MISMATCH_ORB_ROUTE_ONLY")
        if session not in self.ORB_SESSIONS:
            return reject("UNAPPROVED_ORB_SESSION")
        if symbol not in self.allowed_orb_symbols:
            return reject("UNAPPROVED_ORB_SYMBOL")
        if direction not in self.ORB_DIRECTIONS:
            return reject("INVALID_ORB_DIRECTION")
        if entry_model != "CONFIRMATION":
            return reject("UNAPPROVED_ORB_ENTRY_MODEL")
        if candidate.get("success") is not True:
            return reject("ENTRY_CANDIDATE_NOT_SUCCESSFUL")
        expected_order = "BUY" if direction == "BULLISH" else "SELL"
        if order_type != expected_order:
            return reject("ORDER_SIDE_DOES_NOT_MATCH_DIRECTION")
        if zone_type not in ("OB", "FVG"):
            return reject("ENTRY_ZONE_TYPE_NOT_APPROVED")
        if target_type not in ("OPPOSING_LIQUIDITY", "MINIMUM_1_TO_3"):
            return reject("TARGET_TYPE_NOT_APPROVED")

        # 1. Breakout
        if breakout.get("breakout_confirmed") is not True or breakout.get("detected") is not True:
            return reject("ORB_BREAKOUT_NOT_CONFIRMED")
        if str(breakout.get("direction", "")).strip().upper() != direction:
            return reject("BREAKOUT_DIRECTION_MISMATCH")
        if str(breakout.get("session", "")).strip().upper() != session:
            return reject("BREAKOUT_SESSION_MISMATCH")
        if str(breakout.get("symbol", "")).strip().upper() != symbol:
            return reject("BREAKOUT_SYMBOL_MISMATCH")
        breakout_time = self._timestamp(breakout.get("detected_at"))
        if breakout_time is None:
            return reject("BREAKOUT_TIME_MISSING_OR_INVALID")
        displacement = self._number(breakout.get("displacement"))
        if displacement is None or displacement < 0.70 - 1e-9:
            return reject("BREAKOUT_DISPLACEMENT_BELOW_70_PERCENT")
        if breakout.get("fvg_required", True) and breakout.get("fvg_in_displacement") is not True:
            return reject("BREAKOUT_DISPLACEMENT_LEFT_NO_FAIR_VALUE_GAP")

        # 2. Zone: inside the opening range, and listed on the breakout
        zone_low = self._number(candidate.get("zone_low"))
        zone_high = self._number(candidate.get("zone_high"))
        if zone_low is None or zone_high is None or zone_high <= zone_low:
            return reject("ENTRY_ZONE_RANGE_INVALID")
        listed = [
            z for z in self._list(breakout.get("entry_zones"))
            if str(self._dict(z).get("type", "")).upper() == zone_type
            and abs(self._number(self._dict(z).get("low")) - zone_low) <= 1e-10
            and abs(self._number(self._dict(z).get("high")) - zone_high) <= 1e-10
        ]
        if not listed:
            return reject("CANDIDATE_ZONE_NOT_ON_CONFIRMED_BREAKOUT")
        if opening_range:
            range_data = self._dict(opening_range.get("opening_range", opening_range))
            range_high = self._number(range_data.get("high"))
            range_low = self._number(range_data.get("low"))
            if range_high is None or range_low is None or range_high <= range_low:
                return reject("OPENING_RANGE_INVALID")
            # The zone may extend outside the range, but it must overlap it.
            if zone_high < range_low - 1e-10 or zone_low > range_high + 1e-10:
                return reject("ENTRY_ZONE_OUTSIDE_OPENING_RANGE")

        # 3. Retest: touches the zone, inside the retest window
        retest = self._dict(candidate.get("retest_candle"))
        retest_time = self._timestamp(retest.get("timestamp"))
        retest_high = self._number(retest.get("high"))
        retest_low = self._number(retest.get("low"))
        if retest_time is None or retest_high is None or retest_low is None or retest_high < retest_low:
            return reject("VALID_RETEST_CANDLE_MISSING")
        if retest_high < zone_low or retest_low > zone_high:
            return reject("RETEST_CANDLE_DID_NOT_TOUCH_ENTRY_ZONE")
        if retest_time < breakout_time:
            return reject("ORB_EVENT_SEQUENCE_INVALID")
        if retest_time > breakout_time + timedelta(minutes=ORB_RETEST_WINDOW_MINUTES):
            return reject("RETEST_OUTSIDE_RETEST_WINDOW")

        # 4. Entry time: after the retest, not before it
        created_at = self._timestamp(candidate.get("created_at"))
        if created_at is None or created_at < retest_time:
            return reject("ORB_EVENT_SEQUENCE_INVALID")

        # 5. Levels
        entry = self._number(candidate.get("entry_price"))
        stop = self._number(candidate.get("stop_loss"))
        target = self._number(candidate.get("take_profit"))
        if None in (entry, stop, target) or min(entry, stop, target) <= 0:
            return reject("ENTRY_STOP_OR_TARGET_PRICE_MISSING")
        if direction == "BULLISH":
            if not (stop <= zone_low and stop < entry < target):
                return reject("BULLISH_TRADE_LEVELS_INVALID")
            risk = entry - stop
            reward = target - entry
        else:
            if not (stop >= zone_high and target < entry < stop):
                return reject("BEARISH_TRADE_LEVELS_INVALID")
            risk = stop - entry
            reward = entry - target
        if risk <= 0 or reward < 3.0 * risk - 1e-12:
            return reject("ORB_MINIMUM_REWARD_RISK_1_TO_3_NOT_MET")

        key = (session, symbol)
        with self._lock:
            if key in self._orb_approvals:
                return self._result(
                    False,
                    "ORB_SESSION_SYMBOL_ALREADY_AUTHORIZED",
                    session=session,
                    symbol=symbol,
                    existing_approval=deepcopy(self._orb_approvals[key]),
                )
            approved = self._result(
                True,
                "ORB_STRATEGY_CHECKS_PASSED_PENDING_SHARED_RISK",
                session=session,
                symbol=symbol,
                direction=direction,
                entry_model=entry_model,
                order_type=order_type,
                execution_order_type=("MARKET" if order_type in {"BUY", "SELL"} else "LIMIT"),
                entry_price=entry,
                stop_loss=stop,
                take_profit=target,
                zone_type=zone_type,
                target_type=target_type,
                confirmation_source="BREAKOUT_ZONE_RETEST_REACTION",
                risk_manager_required=True,
            )
            self._orb_approvals[key] = deepcopy(approved)
            self._orb_rejections.pop(key, None)
            return approved

    def get_orb_authorization(self, session: str, symbol: str) -> Optional[dict]:
        key = (str(session).upper(), str(symbol).upper())
        with self._lock:
            value = self._orb_approvals.get(key)
            return deepcopy(value) if value else None

    def get_orb_rejection(self, session: str, symbol: str) -> Optional[dict]:
        key = (str(session).upper(), str(symbol).upper())
        with self._lock:
            value = self._orb_rejections.get(key)
            return deepcopy(value) if value else None

    def reset_orb_session(self, session: str, symbol: str) -> None:
        """Clear only this in-memory session authorization state."""
        key = (str(session).upper(), str(symbol).upper())
        with self._lock:
            self._orb_approvals.pop(key, None)
            self._orb_rejections.pop(key, None)


central_authorization_engine = CentralAuthorizationEngine()
