
"""
Vrotex Bot V1
Market Scanner V3.5
Autonomous Strategy Recognition Integration

H1 -> M5 -> M1
EURUSD, GBPUSD, BTCUSD

Recognizes:
- technical_analysis_pro_trend.py
- technical_analysis_counter_trend.py

Responsibilities:
- Collect market candles and live prices.
- Run both strategy engines independently.
- Preserve strategy evidence.
- Collect fundamental and risk information.
- Prepare evidence for the Master SMC Engine.
- Preserve Master SMC authorization.

SMC trades remain under Master SMC authorization. ORB candidates use the
independent central ORB authorization route and shared Exness executor.
"""

import asyncio
import inspect
import logging
import threading
import time
import math
import re
import json
import os

# ORB must use the approved independent range-break/retest engine.
# Do not silently fall back to legacy CHoCH/BOS/OB/FVG-gated ORB logic.
from orb_strategy_engine_authorized import ORBStrategyEngine

from datetime import datetime, timedelta, timezone

from config import settings

logger = logging.getLogger("vrotex.market_scanner")


class MarketScanner:

    VERSION = "3.5"

    INSTRUMENTS = ("EURUSD", "GBPUSD", "BTCUSD")
    TIMEFRAMES = ("H1", "M5", "M1")

    CATEGORIES = (
        "structure",
        "poi",
        "liquidity",
        "entry_models",
        "timeframe_alignment",
        "fundamentals",
        "trade_quality_risk",
    )

    CANDLE_COUNT = 1000

    # Each session gets one trade chance, within the first hour after opening.
    ORB_WINDOW_MINUTES = 60

    # ORB trades the London and New York sessions only. SMC takes new
    # entries only inside the trading hours below (UTC, end exclusive).
    ORB_SESSIONS = ("LONDON", "NEW_YORK")
    TRADING_HOURS_UTC = (8, 24)

    # ORB target must be at least this many times the stop distance (1:3).
    ORB_MIN_REWARD_RISK = 3.0
    SCAN_INTERVAL = 30

    def __init__(
        self,
        market_data_engine=None,
        pro_trend_engine=None,
        counter_trend_engine=None,
        fundamental_analysis_engine=None,
        risk_management_engine=None,
        smc_engine=None,
        scan_interval=None,
    ):

        self.market_data_engine = market_data_engine
        self.pro_trend_engine = pro_trend_engine
        self.counter_trend_engine = counter_trend_engine
        self.orb_strategy_engine = ORBStrategyEngine()
        self.orb_execution_engine = self._load_engine(
            "exness_order_executor",
            ("exness_order_executor",),
        )
        self._orb_execution_states = {}
        self._orb_authorizations = {}
        self._orb_logged_events = set()
        # One successful/submitted ORB trade is allowed per session opening,
        # shared across all enabled instruments (not one per symbol).
        self._orb_session_trade_locks = self._load_orb_session_locks()
        self._orb_candidate_queue = []
        self._orb_saved_breakouts = self._load_orb_breakouts()
        
        self.fundamental_analysis_engine = (
            fundamental_analysis_engine
        )

        self.risk_management_engine = (
            risk_management_engine
        )

        self.smc_engine = smc_engine

        self.scan_interval = (
            scan_interval or self.SCAN_INTERVAL
        )

        self.running = False
        self._stop_event = threading.Event()
        self._lock = threading.RLock()

        self.last_scan_time = None
        self.last_scan_results = {}

        self.scan_count = 0
        self.error_count = 0

        self.instrument_states = {
            symbol: {
                "symbol": symbol,
                "status": "INITIALIZING",
                "last_scan": None,
                "last_price": None,
                "last_error": None,
                "setup_found": False,
                "setup_direction": None,
                "setup_type": None,
                "a_plus_score": 0,
                "category_scores": {},
                "execution_authorized": False,
                "pro_trend_status": "NOT_ANALYZED",
                "counter_trend_status": "NOT_ANALYZED",
            }
            for symbol in self.INSTRUMENTS
        }

        self._initialize_engines()

        logger.info(
            "Scanner V%s initialized | Symbols=%s | TF=%s",
            self.VERSION,
            self.INSTRUMENTS,
            self.TIMEFRAMES,
        )

    # =====================================================
    # GENERAL HELPERS
    # =====================================================

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _dict(value):
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _list(value):
        if isinstance(value, list):
            return value

        if isinstance(value, tuple):
            return list(value)

        return []

    @staticmethod
    def _number(value, default=None):

        try:
            result = float(value)

            if math.isfinite(result):
                return result

        except (TypeError, ValueError, OverflowError):
            pass

        return default

    @staticmethod
    def _has(value):

        if value is None:
            return False

        if isinstance(value, (dict, list, tuple)):
            return len(value) > 0

        return bool(value)

    @staticmethod
    async def _invoke(method, *args, **kwargs):

        if inspect.iscoroutinefunction(method):
            return await method(*args, **kwargs)

        result = await asyncio.to_thread(
            method,
            *args,
            **kwargs,
        )

        if inspect.isawaitable(result):
            return await result

        return result

    @staticmethod
    def _filter_kwargs(method, kwargs):

        try:
            signature = inspect.signature(method)

            if any(
                parameter.kind
                == inspect.Parameter.VAR_KEYWORD
                for parameter in signature.parameters.values()
            ):
                return kwargs

            return {
                key: value
                for key, value in kwargs.items()
                if key in signature.parameters
            }

        except (TypeError, ValueError):
            return kwargs

    @staticmethod
    def _load_engine(module_name, names):

        try:
            module = __import__(
                module_name,
                fromlist=list(names),
            )

            for name in names:

                obj = getattr(module, name, None)

                if obj is not None:
                    return obj

        except Exception as exc:

            logger.warning(
                "Engine import failed | %s | %s",
                module_name,
                exc,
            )

        return None

    # =====================================================
    # ENGINE INITIALIZATION
    # =====================================================

    def _initialize_engines(self):

        if self.market_data_engine is None:

            self.market_data_engine = self._load_engine(
                "market_data_engine",
                ("market_data_engine",),
            )

        if self.pro_trend_engine is None:

            self.pro_trend_engine = self._load_engine(
                "technical_analysis_pro_trend",
                (
                    "pro_trend_strategy",
                    "technical_analysis_pro_trend",
                ),
            )

        if self.counter_trend_engine is None:

            self.counter_trend_engine = self._load_engine(
                "technical_analysis_counter_trend",
                (
                    "technical_analysis_counter_trend",
                    "TechnicalAnalysisCounterTrend",
                ),
            )

            if inspect.isclass(self.counter_trend_engine):

                self.counter_trend_engine = (
                    self.counter_trend_engine()
                )

        if self.fundamental_analysis_engine is None:

            self.fundamental_analysis_engine = (
                self._load_engine(
                    "fundamental_analysis_engine",
                    (
                        "fundamental_analysis_engine",
                        "fundamental_engine",
                    ),
                )
            )

        if self.risk_management_engine is None:

            self.risk_management_engine = self._load_engine(
                "risk_manager",
                (
                    "risk_manager",
                    "risk_management_engine",
                ),
            )

        if self.smc_engine is None:

            self.smc_engine = self._load_engine(
                "smc_engine",
                (
                    "smc_engine",
                    "master_smc_engine",
                ),
            )

        logger.info(
            "Strategy initialization | "
            "Pro-Trend=%s | Counter-Trend=%s | "
            "MarketData=%s | MasterSMC=%s",
            self.pro_trend_engine is not None,
            self.counter_trend_engine is not None,
            self.market_data_engine is not None,
            self.smc_engine is not None,
        )

    # =====================================================
    # MARKET DATA
    # =====================================================

    async def _get_candles(self, symbol, timeframe):

        engine = self.market_data_engine

        if engine is None:
            raise RuntimeError(
                "Market data engine unavailable"
            )

        method = getattr(
            engine,
            "get_recent_candles",
            None,
        )

        if not callable(method):
            raise RuntimeError(
                "get_recent_candles method unavailable"
            )

        kwargs = self._filter_kwargs(
            method,
            {"price_type": "bid"},
        )

        candles = await self._invoke(
            method,
            symbol,
            timeframe,
            self.CANDLE_COUNT,
            **kwargs,
        )

        if isinstance(candles, dict):

            candles = candles.get(
                "candles",
                candles.get("data", []),
            )

        return self._list(candles)

    async def _get_live_price(self, symbol):

        engine = self.market_data_engine

        if engine is None:
            return None

        for name in (
            "get_live_tick",
            "get_latest_tick",
            "get_tick",
            "get_current_price",
        ):

            method = getattr(engine, name, None)

            if not callable(method):
                continue

            try:

                tick = await self._invoke(
                    method,
                    symbol,
                )

                if isinstance(tick, (int, float)):
                    return self._number(tick)

                if isinstance(tick, dict):

                    bid = self._number(tick.get("bid"))
                    ask = self._number(tick.get("ask"))

                    if bid is not None and ask is not None:
                        return (bid + ask) / 2

                    for key in (
                        "price",
                        "last",
                        "mid",
                        "close",
                    ):

                        value = self._number(
                            tick.get(key)
                        )

                        if value is not None:
                            return value

            except Exception:

                logger.debug(
                    "Price method failed: %s",
                    name,
                    exc_info=True,
                )

        return None

    async def _get_live_quote(self, symbol):
        """Return a fresh bid/ask quote; never fabricate spread data."""
        engine = self.market_data_engine
        if engine is None:
            return None
        for name in ("get_live_tick", "get_latest_tick", "get_tick"):
            method = getattr(engine, name, None)
            if not callable(method):
                continue
            try:
                quote = await self._invoke(method, symbol)
                if not isinstance(quote, dict):
                    continue
                bid = self._number(quote.get("bid"))
                ask = self._number(quote.get("ask"))
                if bid is None or ask is None or bid <= 0 or ask < bid:
                    continue
                return {**quote, "bid": bid, "ask": ask, "spread": ask - bid}
            except Exception:
                logger.debug("Live quote method failed: %s", name, exc_info=True)
        return None

    @staticmethod
    def _orb_lock_file():
        return os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "data",
            "vrotex_orb_session_locks.json",
        )

    def _load_orb_session_locks(self):
        """Restore today's ORB session locks. A corrupt file raises, so
        startup fails visibly instead of silently allowing a second trade."""
        path = self._orb_lock_file()
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise RuntimeError("ORB session lock file has an invalid structure.")
        return {
            str(key).upper(): value
            for key, value in data.items()
            if isinstance(value, dict)
        }

    def _save_orb_session_locks(self):
        path = self._orb_lock_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp_path = path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(self._orb_session_trade_locks, handle, default=str)
        os.replace(temp_path, path)

    @staticmethod
    def _orb_candle_time(value):
        """Parse a broker candle time into timezone-aware UTC, or None.

        Accepts datetimes, ISO-8601 strings, and Unix seconds or milliseconds.
        Naive values are treated as UTC, matching the market-data module.
        Unparseable values return None instead of being silently dropped
        without any log.
        """
        try:
            if isinstance(value, datetime):
                stamp = value
            elif isinstance(value, bool):
                return None
            elif isinstance(value, (int, float)):
                number = float(value)
                if abs(number) >= 100_000_000_000:
                    number /= 1000.0
                stamp = datetime.fromtimestamp(number, tz=timezone.utc)
            elif isinstance(value, str):
                raw = value.strip()
                if not raw:
                    return None
                try:
                    number = float(raw)
                except ValueError:
                    stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                else:
                    if abs(number) >= 100_000_000_000:
                        number /= 1000.0
                    stamp = datetime.fromtimestamp(number, tz=timezone.utc)
            else:
                return None
        except (TypeError, ValueError, OverflowError, OSError):
            return None

        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)

    def _orb_stage_message(self, session, symbol):
        """Plain-language ORB stage, including stages not yet reached."""
        key = (str(session).upper(), str(symbol).upper())

        execution_state = self._orb_execution_states.get(key)
        state_now = str(execution_state.get("status", "")).upper() if isinstance(execution_state, dict) else ""
        window = self.orb_strategy_engine.get_session_status(session)
        window_open = window.get("opening_time") if isinstance(window, dict) else None
        if isinstance(window_open, datetime):
            now_utc = datetime.now(timezone.utc)
            if now_utc < window_open:
                # Yesterday's breakout, candidate and order state are not shown for a session
                # that has not opened yet. They are cleared when the new opening candle completes.
                return "SESSION NOT STARTED YET - opens %s UTC" % window_open.astimezone(timezone.utc).strftime("%H:%M")
            if now_utc > window_open + timedelta(minutes=self.ORB_WINDOW_MINUTES) and state_now not in ("PENDING", "CONFIRMED"):
                if state_now in ("RETRY_AFTER", "FAILED"):
                    return "SESSION WINDOW EXPIRED - the last order was refused by the broker"
                return "SESSION WINDOW EXPIRED - no trade this session"

        if not isinstance(self.orb_strategy_engine.get_opening_range(session, symbol), dict):
            return "OPENING RANGE NOT CAPTURED YET"

        breakout = self.orb_strategy_engine.get_breakout(session, symbol)
        if not isinstance(breakout, dict):
            return "BREAKOUT NOT CONFIRMED YET - waiting for a real displacement: two closes beyond the range, wick to the -0.70 extension, with a fair value gap"

        direction = str(breakout.get("direction", "")).upper()
        candidate = self.orb_strategy_engine.get_entry_candidate(session, symbol, direction)
        if not isinstance(candidate, dict):
            return "RETEST NOT CONFIRMED YET - waiting for price to retest the order block or fair value gap"

        execution_state = self._orb_execution_states.get(key)
        if isinstance(execution_state, dict):
            state = str(execution_state.get("status", "")).upper()
            if state == "CONFIRMED":
                return "POSITION CONFIRMED BY BROKER"
            if state == "PENDING":
                return "ORDER SUBMITTED - waiting for broker position confirmation"
            if state == "FAILED":
                return "ORDER FAILED - see execution log for reason"

        if not isinstance(self._orb_authorizations.get(key), dict):
            return "RETEST CONFIRMED - ORDER NOT SUBMITTED YET (awaiting central ORB authorization)"

        return "RETEST CONFIRMED - ORDER NOT SUBMITTED YET (awaiting shared risk and execution checks)"

    @staticmethod
    def _orb_breakout_file():
        return os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "data",
            "vrotex_orb_breakouts.json",
        )

    def _load_orb_breakouts(self):
        path = self._orb_breakout_file()
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise RuntimeError("ORB breakout file has an invalid structure.")
        return {
            str(key).upper(): value
            for key, value in data.items()
            if isinstance(value, dict)
        }

    def _save_orb_breakouts(self):
        path = self._orb_breakout_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp_path = path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(self._orb_saved_breakouts, handle, default=str)
        os.replace(temp_path, path)

    def _persist_orb_breakout(self, session, symbol, range_id):
        """Save the confirmed breakout once, tied to its opening range."""
        breakout = self.orb_strategy_engine.get_breakout(session, symbol)
        if not isinstance(breakout, dict):
            return
        slot = f"{str(session).upper()}|{str(symbol).upper()}"
        saved = self._orb_saved_breakouts.get(slot)
        if isinstance(saved, dict) and saved.get("opening_id") == range_id:
            return
        self._orb_saved_breakouts[slot] = {"opening_id": range_id, "breakout": breakout}
        self._save_orb_breakouts()
        logger.info("%s | ORB BREAKOUT SAVED | Session=%s", symbol, session)

    def _restore_orb_breakout(self, session, symbol, range_id):
        """After a restart, restore the saved breakout if it belongs to the
        same opening range. The retest timer keeps its original start time."""
        key = (str(session).upper(), str(symbol).upper())
        if self.orb_strategy_engine.get_breakout(session, symbol) is not None:
            return
        saved = self._orb_saved_breakouts.get(f"{key[0]}|{key[1]}")
        if not isinstance(saved, dict) or saved.get("opening_id") != range_id:
            return
        breakout = dict(saved.get("breakout") or {})
        breakout["detected_at"] = self._orb_candle_time(breakout.get("detected_at"))
        candle = breakout.get("breakout_candle")
        if isinstance(candle, dict):
            candle = dict(candle)
            candle["timestamp"] = self._orb_candle_time(candle.get("timestamp"))
            breakout["breakout_candle"] = candle
        if breakout["detected_at"] is None:
            return
        engine = self.orb_strategy_engine
        engine.detected_breakouts[key] = dict(breakout)
        engine.confirmed_breakouts[key] = dict(breakout)
        opening_range = engine.analysis_engine.opening_ranges.get(key)
        if opening_range is not None:
            opening_range["breakout_detected"] = True
        engine.analysis_engine.breakout_states[key] = dict(breakout)
        logger.info("%s | ORB BREAKOUT RESTORED AFTER RESTART | Session=%s", symbol, session)

    def _log_orb_once(self, key, event, message, *args):
        log_key = (key, event)
        if log_key in self._orb_logged_events:
            return
        self._orb_logged_events.add(log_key)
        logger.info(message, *args)

    @staticmethod
    def _orb_retest_tolerance_price(symbol):
        """Convert the approved two-pip retest tolerance to quote-price units.

        EURUSD/GBPUSD use the conventional 0.0001 FX pip. BTCUSD uses a
        one-dollar price pip. The entry engine consumes absolute price units,
        never a raw spread value.
        """
        from orb_config import ORB_RETEST_TOLERANCE_PIPS

        normalized = str(symbol).strip().upper()
        pip_size = {
            "EURUSD": 0.0001,
            "GBPUSD": 0.0001,
            "BTCUSD": 1.0,
        }.get(normalized)
        if pip_size is None:
            raise ValueError(f"No approved ORB pip convention for {normalized}")
        return float(ORB_RETEST_TOLERANCE_PIPS) * pip_size

    @staticmethod
    def _orb_prepare_order_levels(side, stop, target, bid, ask, digits):
        """Round the stop and target to the broker's price digits (both move outward, so the
        stop is never tighter and the target is never closer), then check each is on the
        correct side of the live price. A buy closes at the bid, a sell closes at the ask.
        Returns (stop, target, problem). problem is None when the levels are valid."""
        from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

        step = Decimal(1).scaleb(-int(digits))

        def snap(value, mode):
            return float(Decimal(repr(float(value))).quantize(step, rounding=mode))

        if side == "buy":
            stop_r, target_r = snap(stop, ROUND_FLOOR), snap(target, ROUND_CEILING)
            if not stop_r < bid:
                return stop_r, target_r, "STOP_NOT_BELOW_LIVE_BID"
            if not target_r > ask:
                return stop_r, target_r, "TARGET_NOT_ABOVE_LIVE_ASK"
        else:
            stop_r, target_r = snap(stop, ROUND_CEILING), snap(target, ROUND_FLOOR)
            if not stop_r > ask:
                return stop_r, target_r, "STOP_NOT_ABOVE_LIVE_ASK"
            if not target_r < bid:
                return stop_r, target_r, "TARGET_NOT_BELOW_LIVE_BID"
        return stop_r, target_r, None

    async def _process_orb_candidate(self, session, symbol, candidate, quote):
        """Central ORB authorization -> shared executor. No Master SMC gate."""
        key = (str(session).upper(), str(symbol).upper())
        if not isinstance(candidate, dict) or not isinstance(quote, dict):
            return {"status": "WAITING_FOR_VALID_ORB_CANDIDATE_OR_QUOTE"}
        opening_range = self.orb_strategy_engine.get_opening_range(session, symbol)
        opening_time = opening_range.get("start_time") if isinstance(opening_range, dict) else None
        if isinstance(opening_time, datetime):
            opening_id = opening_time.isoformat()
        else:
            opening_id = str(opening_time or "UNKNOWN")
        lock_key = f"{str(session).upper()}|{str(symbol).upper()}"
        session_lock = self._orb_session_trade_locks.get(lock_key)
        if isinstance(session_lock, dict) and session_lock.get("opening_id") == opening_id:
            if str(session_lock.get("symbol", "")).upper() != str(symbol).upper():
                return {
                    "status": "SESSION_TRADE_ALREADY_TAKEN",
                    "symbol": session_lock.get("symbol"),
                    "request_id": session_lock.get("request_id"),
                }
        elif session_lock is not None:
            # New session opening: the previous session lock has expired.
            self._orb_session_trade_locks.pop(lock_key, None)
        execution_state = self._orb_execution_states.get(key)
        if isinstance(execution_state, dict):
            state = str(execution_state.get("status", "")).upper()
            request_id = execution_state.get("request_id")
            if state == "CONFIRMED":
                return {"status": "CONFIRMED", "request_id": request_id}
            if state == "FAILED":
                return {"status": "FAILED", "request_id": request_id}
            if state == "RETRY_AFTER":
                # The broker refused the last order. Wait before sending it again, so a
                # bad order is not sent on every scan.
                if time.time() < float(execution_state.get("retry_at", 0)):
                    return {"status": "RETRY_WAIT", "request_id": request_id}
                self._orb_execution_states.pop(key, None)
            if state == "PENDING":
                completed = getattr(executor := self.orb_execution_engine, "completed_orders", {})
                confirmed = completed.get(request_id) if isinstance(completed, dict) else None
                if isinstance(confirmed, dict) and str(confirmed.get("status", "")).upper() == "CONFIRMED":
                    self._orb_execution_states[key] = {"status": "CONFIRMED", "request_id": request_id}
                    verification = self._dict(confirmed.get("verification"))
                    logger.info(
                        "%s | ORB POSITION CONFIRMED | Session=%s | Position ID=%s",
                        symbol, session, verification.get("position_id"),
                    )
                    return confirmed
                pending = getattr(executor, "pending_orders", {})
                if isinstance(pending, dict) and request_id in pending:
                    reconcile = getattr(executor, "reconcile_pending", None)
                    if callable(reconcile):
                        try:
                            reconciled = await self._invoke(reconcile)
                            for item in reconciled if isinstance(reconciled, list) else []:
                                if not isinstance(item, dict) or item.get("request_id") != request_id:
                                    continue
                                reconciled_status = str(item.get("status", "")).upper()
                                if reconciled_status == "CONFIRMED":
                                    self._orb_execution_states[key] = {"status": "CONFIRMED", "request_id": request_id}
                                    verification = self._dict(item.get("verification"))
                                    logger.info(
                                        "%s | ORB POSITION CONFIRMED | Session=%s | Position ID=%s",
                                        symbol, session, verification.get("position_id"),
                                    )
                                    return item
                                if reconciled_status == "FAILED":
                                    self._orb_execution_states[key] = {"status": "FAILED", "request_id": request_id}
                                    return item
                        except Exception:
                            logger.exception("ORB pending position reconciliation failed | %s | %s", symbol, session)
                return {"status": "PENDING", "request_id": request_id}

        authorization = self._orb_authorizations.get(key)
        if not isinstance(authorization, dict):
            authorization = self.orb_strategy_engine.authorize_entry_candidate(
                session, symbol, candidate.get("direction")
            )
            if authorization.get("strategy_authorized") is not True:
                logger.warning(
                    "%s | ORB CENTRAL AUTHORIZATION REJECTED | Session=%s | Reason=%s",
                    symbol, session, authorization.get("reason"),
                )
                return authorization
            self._orb_authorizations[key] = authorization

        direction = str(candidate.get("direction", "")).upper()
        side = "buy" if direction == "BULLISH" else "sell"
        live_entry = quote["ask"] if side == "buy" else quote["bid"]
        stop = self._number(candidate.get("stop_loss"))
        target = self._number(candidate.get("take_profit"))
        if stop is None or target is None:
            return {"status": "ORB_LEVELS_MISSING"}
        if side == "buy" and not (stop < live_entry < target):
            return {"status": "ORB_LIVE_ENTRY_MOVED_OUTSIDE_TRADE_LEVELS"}
        if side == "sell" and not (target < live_entry < stop):
            return {"status": "ORB_LIVE_ENTRY_MOVED_OUTSIDE_TRADE_LEVELS"}

        executor = self.orb_execution_engine
        execute = getattr(executor, "execute", None) if executor is not None else None
        if not callable(execute):
            logger.error("ORB execution blocked | ExnessOrderExecutor unavailable")
            return {"status": "ORB_EXECUTOR_UNAVAILABLE"}

        # Prices must match the broker's own precision, and sit on the correct side of the live
        # price. The digits come from the broker's instrument conditions.
        digits = None
        try:
            connection = getattr(executor, "connection", None)
            fetch_conditions = getattr(connection, "get_instrument_conditions", None)
            if callable(fetch_conditions):
                conditions = await self._invoke(fetch_conditions, symbol)
                digits = int(conditions.get("point_digits"))
        except Exception:
            logger.warning("%s | ORB could not read the broker's price digits", symbol, exc_info=True)
        if digits is not None:
            stop, target, problem = self._orb_prepare_order_levels(
                side, stop, target, quote["bid"], quote["ask"], digits)
            if problem:
                logger.warning(
                    "%s | ORB ORDER NOT SENT | %s | Side=%s | SL=%s | TP=%s | Bid=%s | Ask=%s | Digits=%s",
                    symbol, problem, side, stop, target, quote["bid"], quote["ask"], digits,
                )
                return {"status": "ORB_LEVELS_INVALID_FOR_LIVE_PRICE", "problem": problem}
        logger.info(
            "%s | ORB ORDER PAYLOAD | Session=%s | Side=%s | SL=%s | TP=%s | Bid=%s | Ask=%s | Spread=%s | Digits=%s",
            symbol, session, side, stop, target, quote["bid"], quote["ask"], quote.get("spread"), digits,
        )

        setup = {
            **candidate,
            "strategy": "ORB",
            "strategy_authorized": True,
            "execution_authorized": False,
            "approved": True,
            "instrument": symbol,
            "symbol": symbol,
            "side": side,
            "direction": side,
            "entry_price": live_entry,
            "stop_loss_price": stop,
            "take_profit_price": target,
            "spread": quote["spread"],
            "spread_valid": True,
            "maximum_spread": None,
        }
        self._log_orb_once(
            key, "RETEST_CONFIRMED",
            "%s | ORB RETEST CONFIRMED | Session=%s | Direction=%s | Entry=%s | SL=%s | TP=%s",
            symbol, session, direction, live_entry, stop, target,
        )
        result = await self._invoke(execute, setup)
        if not isinstance(result, dict):
            return {"status": "ORB_EXECUTOR_INVALID_RESPONSE"}

        status = str(result.get("status", "UNKNOWN")).upper()
        if status in ("SUBMITTED", "PENDING", "CONFIRMED") or (
            result.get("request_id") and status not in ("ERROR", "FAILED", "REJECTED")
        ):
            logger.info(
                "%s | ORB ORDER SUBMITTED | Session=%s | Status=%s | Request=%s",
                symbol, session, status, result.get("request_id"),
            )
        if status == "CONFIRMED":
            self._orb_execution_states[key] = {"status": "CONFIRMED", "request_id": result.get("request_id")}
            self._orb_session_trade_locks[f"{str(session).upper()}|{str(symbol).upper()}"] = {
                "opening_id": opening_id, "symbol": str(symbol).upper(),
                "request_id": result.get("request_id"), "status": "CONFIRMED",
            }
            self._save_orb_session_locks()
            verification = self._dict(result.get("verification"))
            logger.info(
                "%s | ORB POSITION CONFIRMED | Session=%s | Position ID=%s",
                symbol, session, verification.get("position_id"),
            )
        elif status in ("ERROR", "REJECTED"):
            # The broker refused the order or the request errored. No position exists, so the
            # instrument is not locked. It retries after 60 seconds while the signal is fresh.
            self._orb_execution_states[key] = {
                "status": "RETRY_AFTER",
                "request_id": result.get("request_id"),
                "retry_at": time.time() + 60,
            }
            logger.error(
                "%s | ORB ORDER REFUSED BY BROKER | Session=%s | Status=%s | Retry in 60s",
                symbol, session, status,
            )
        elif status == "FAILED":
            self._orb_execution_states[key] = {"status": "FAILED", "request_id": result.get("request_id")}
            logger.error("%s | ORB EXECUTION FAILED | Session=%s | %s", symbol, session, result.get("reason"))
        elif status in ("SUBMITTED", "PENDING") or result.get("request_id"):
            self._orb_execution_states[key] = {"status": "PENDING", "request_id": result.get("request_id")}
            self._orb_session_trade_locks[f"{str(session).upper()}|{str(symbol).upper()}"] = {
                "opening_id": opening_id, "symbol": str(symbol).upper(),
                "request_id": result.get("request_id"), "status": "PENDING",
            }
            self._save_orb_session_locks()
            logger.warning(
                "%s | ORB POSITION AWAITING EXNESS CONFIRMATION | Session=%s",
                symbol, session,
            )
        else:
            # A pre-submission rejection (e.g. stale quote or risk rejection)
            # may be retried on the next fresh scan without creating a duplicate.
            logger.warning("%s | ORB EXECUTION NOT SUBMITTED | Session=%s | Reason=%s", symbol, session, result.get("reason", status))
        return result

    async def _collect_market_data(self, symbol):

        data = {}

        # Sequential candle collection preserves phone resources.
        for timeframe in self.TIMEFRAMES:

            if self._stop_event.is_set():
                break

            try:

                candles = await self._get_candles(
                    symbol,
                    timeframe,
                )

                if len(candles) < 50:

                    data[timeframe] = {
                        "candles": candles,
                        "technical": {
                            "success": False,
                            "status": "INSUFFICIENT_DATA",
                            "candles_analyzed": len(candles),
                            "timeframe": timeframe,
                            "symbol": symbol,
                        },
                    }

                    logger.warning(
                        "%s | %s | Insufficient candles=%s",
                        symbol,
                        timeframe,
                        len(candles),
                    )

                    continue

                data[timeframe] = {
                    "candles": candles,
                    "technical": {
                        "success": True,
                        "status": "RAW_CANDLES_COLLECTED",
                        "candles_analyzed": len(candles),
                        "timeframe": timeframe,
                        "symbol": symbol,
                    },
                }

                logger.info(
                    "%s | %s | Candles collected=%s",
                    symbol,
                    timeframe,
                    len(candles),
                )

            except Exception as exc:

                logger.exception(
                    "%s | %s | Candle collection failed",
                    symbol,
                    timeframe,
                )

                data[timeframe] = {
                    "candles": [],
                    "technical": {
                        "success": False,
                        "status": "ERROR",
                        "error": str(exc),
                        "symbol": symbol,
                        "timeframe": timeframe,
                    },
                }

        return data

    # =====================================================
    # STRATEGY INVOCATION
    # =====================================================

    @staticmethod
    def _smc_swing_points(candles, side, lookback=2):
        """Confirmed swing points: (index, price). side is 'low' or 'high'."""
        rows = []
        for c in candles or []:
            try:
                rows.append((float(c["high"]), float(c["low"])))
            except (KeyError, TypeError, ValueError):
                rows.append(None)
        points = []
        for i in range(lookback, len(rows) - lookback):
            if rows[i] is None:
                continue
            window = [r for r in rows[i - lookback:i + lookback + 1] if r is not None]
            if side == "low" and rows[i][1] == min(r[1] for r in window):
                points.append((i, rows[i][1]))
            if side == "high" and rows[i][0] == max(r[0] for r in window):
                points.append((i, rows[i][0]))
        return points

    @classmethod
    def _smc_inducement_in_front(cls, candles, bias, price):
        """The most recent swing that sits in front of price on the bias side: below price
        for a bullish bias (a swing low to be swept), above price for a bearish bias."""
        if not candles or price is None or bias not in ("BULLISH", "BEARISH"):
            return None
        side = "low" if bias == "BULLISH" else "high"
        points = cls._smc_swing_points(candles, side)
        if bias == "BULLISH":
            in_front = [p for p in points if p[1] < price]
        else:
            in_front = [p for p in points if p[1] > price]
        return in_front[-1][1] if in_front else None

    async def _run_pro_trend(self, market_data, symbol):

        engine = self.pro_trend_engine

        if engine is None:

            return {
                "available": False,
                "status": "PRO_TREND_UNAVAILABLE",
            }

        method = getattr(engine, "analyze", None)

        if not callable(method):

            method = getattr(
                engine,
                "analyze_pro_trend",
                None,
            )

        if not callable(method):

            return {
                "available": False,
                "status": "PRO_TREND_METHOD_UNAVAILABLE",
            }

        h1 = market_data["H1"]["candles"]
        m5 = market_data["M5"]["candles"]
        m1 = market_data["M1"]["candles"]

        kwargs = self._filter_kwargs(
            method,
            {
                "symbol": symbol,
            },
        )

        try:

            result = await self._invoke(
                method,
                h1,
                m5,
                m1,
                **kwargs,
            )

            # The POI needs an inducement in front of price (the liquidity the market sweeps
            # before it moves). The scanner supplies it from the candles, on the bias side.
            bias = str((result.get("h1") or {}).get("bias", "")).upper() if isinstance(result, dict) else ""
            if bias in ("BULLISH", "BEARISH"):
                price_h1 = float(h1[-1]["close"])
                price_m5 = float(m5[-1]["close"])
                price_m1 = float(m1[-1]["close"])
                inducement = {
                    "h1_inducement_price": self._smc_inducement_in_front(h1, bias, price_h1),
                    "m5_inducement_price": self._smc_inducement_in_front(m5, bias, price_m5),
                    "m1_final_sweep_level": self._smc_inducement_in_front(m1, bias, price_m1),
                }
                if any(v is not None for v in inducement.values()):
                    result = await self._invoke(
                        method,
                        h1,
                        m5,
                        m1,
                        **{**kwargs, **inducement},
                    )

            if not isinstance(result, dict):
                raise RuntimeError(
                    "Invalid Pro-Trend response"
                )

            logger.info(
                "%s | Pro-Trend analysis completed",
                symbol,
            )

            return {
                "available": True,
                "status": "ANALYZED",
                "result": result,
            }

        except Exception as exc:

            logger.exception(
                "%s | Pro-Trend analysis failed",
                symbol,
            )

            return {
                "available": False,
                "status": "PRO_TREND_ERROR",
                "error": str(exc),
            }

    async def _run_counter_trend(
        self,
        market_data,
        symbol,
    ):

        engine = self.counter_trend_engine

        if engine is None:

            return {
                "available": False,
                "status": "COUNTER_TREND_UNAVAILABLE",
            }

        method = getattr(engine, "analyze", None)

        if not callable(method):

            method = getattr(
                engine,
                "analyze_counter_trend",
                None,
            )

        if not callable(method):

            return {
                "available": False,
                "status": "COUNTER_TREND_METHOD_UNAVAILABLE",
            }

        h1 = market_data["H1"]["candles"]
        m5 = market_data["M5"]["candles"]
        m1 = market_data["M1"]["candles"]

        values = {
            "h1_candles": h1,
            "m5_candles": m5,
            "m1_candles": m1,
            "h1": h1,
            "m5": m5,
            "m1": m1,
            "symbol": symbol,
        }

        try:

            signature = inspect.signature(method)

            parameters = signature.parameters

            accepts_kwargs = any(
                parameter.kind
                == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )

            if accepts_kwargs:

                kwargs = {
                    "h1_candles": h1,
                    "m5_candles": m5,
                    "m1_candles": m1,
                    "symbol": symbol,
                }

                result = await self._invoke(
                    method,
                    **kwargs,
                )

            else:

                kwargs = {
                    name: values[name]
                    for name in parameters
                    if name in values
                }

                required = [
                    parameter
                    for parameter in parameters.values()
                    if (
                        parameter.default
                        is inspect.Parameter.empty
                        and parameter.kind
                        in (
                            inspect.Parameter.POSITIONAL_ONLY,
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        )
                    )
                ]

                if all(
                    parameter.name in kwargs
                    for parameter in required
                ):

                    result = await self._invoke(
                        method,
                        **kwargs,
                    )

                else:

                    # Compatibility with a three-positional-candle
                    # analyze(h1, m5, m1) interface.
                    positional = [
                        parameter
                        for parameter in parameters.values()
                        if parameter.kind
                        in (
                            inspect.Parameter.POSITIONAL_ONLY,
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        )
                    ]

                    if len(positional) < 3:
                        raise RuntimeError(
                            "Counter-Trend method signature "
                            "does not accept H1/M5/M1 candles"
                        )

                    result = await self._invoke(
                        method,
                        h1,
                        m5,
                        m1,
                    )

            if isinstance(result, dict):
                try:
                    result = await self._counter_trend_second_pass(
                        method,
                        parameters,
                        symbol,
                        h1,
                        m5,
                        m1,
                        result,
                    )
                except Exception:
                    logger.exception(
                        "%s | Counter-Trend second pass failed",
                        symbol,
                    )

            if not isinstance(result, dict):
                raise RuntimeError(
                    "Invalid Counter-Trend response"
                )

            logger.info(
                "%s | Counter-Trend analysis completed",
                symbol,
            )

            return {
                "available": True,
                "status": "ANALYZED",
                "result": result,
            }

        except Exception as exc:

            logger.exception(
                "%s | Counter-Trend analysis failed",
                symbol,
            )

            return {
                "available": False,
                "status": "COUNTER_TREND_ERROR",
                "error": str(exc),
            }

    def _counter_trend_inducement(self, m5, side, m5_layer, price):
        """M5 inducement for the M5-to-M1 layer.

        The inducement is the last minor M5 swing before the M5 weak
        extreme, on the side the final push took out: a swing HIGH below
        the weak high for a SHORT, a swing LOW above the weak low for a
        LONG. It counts as swept when the weak extreme went beyond it and
        price is now back on the original side of it.
        Returns (level, swept)."""

        weak = self._dict(
            self._dict(
                self._dict(m5_layer.get("structure")).get("m5")
            ).get("weak")
        )

        weak_index = weak.get("index")
        weak_price = self._number(weak.get("price"))

        if weak_index is None or weak_price is None or price is None:
            return None, False

        weak_index = int(weak_index)

        if side == "SHORT":
            points = [
                p for p in self._smc_swing_points(m5, "high")
                if p[0] < weak_index and p[1] < weak_price
            ]
            if not points:
                return None, False
            level = points[-1][1]
            return level, bool(weak_price > level and price < level)

        points = [
            p for p in self._smc_swing_points(m5, "low")
            if p[0] < weak_index and p[1] > weak_price
        ]
        if not points:
            return None, False
        level = points[-1][1]
        return level, bool(weak_price < level and price > level)

    async def _counter_trend_second_pass(
        self,
        method,
        parameters,
        symbol,
        h1,
        m5,
        m1,
        first,
    ):
        """Feed Counter-Trend what it cannot find in candles.

        1. Live price, so the POI tap can be seen as it happens.
        2. The M5 POI and its tap come from the engine itself. Only then are
           the five M1 entry models searched, and only inside that POI and
           after the tap.
        3. The M5 inducement, applied to the M5-to-M1 layer only."""

        m5_method = getattr(
            self.counter_trend_engine,
            "analyze_m5_to_m1",
            None,
        )

        extra = {}
        quote = await self._get_live_quote(symbol)

        if quote:
            live_price = (quote["bid"] + quote["ask"]) / 2
            extra["h1_live_price"] = live_price
            extra["m5_live_price"] = live_price

        live = extra.get("m5_live_price")

        if not callable(m5_method):
            return first

        # Step 1: the M5 layer with the live price and no entry model yet.
        layer0 = await self._invoke(
            m5_method,
            m5,
            m1,
            m5_live_price=live,
        )

        if not isinstance(layer0, dict):
            return first

        side = str(layer0.get("direction") or "").upper()
        poi_info = self._dict(layer0.get("poi"))
        poi = self._dict(poi_info.get("selected"))
        tapped = bool(poi_info.get("tapped"))
        invalidated = bool(poi_info.get("invalidated"))

        logger.info(
            "%s | COUNTER_TREND M5 POI | Side=%s | POI=%s | Tapped=%s | "
            "Invalidated=%s",
            symbol,
            side,
            (poi.get("low"), poi.get("high")) if poi else None,
            tapped,
            invalidated,
        )

        # Step 2: the five M1 entry models, inside the tapped POI only.
        built = {}

        if side in ("LONG", "SHORT") and poi and tapped and not invalidated:
            try:
                from m1_entry_models import find_m1_entry_model
                built = find_m1_entry_model(
                    m1,
                    side,
                    symbol,
                    poi={"low": poi["low"], "high": poi["high"]},
                    since_time=poi_info.get("tap_time"),
                )
            except Exception:
                logger.exception(
                    "%s | M1 entry model detection unavailable",
                    symbol,
                )

            logger.info(
                "%s | COUNTER_TREND M1 entry models | Side=%s | "
                "Confirmed=%s | Reasons=%s",
                symbol,
                side,
                built.get("confirmed_models"),
                built.get("reasons"),
            )

        evidence = built.get("entry_model")

        if evidence:
            extra["entry_model_evidence"] = evidence

        # Step 3: both layers again, with live price and the entry model.
        result = first

        accepts_any = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in parameters.values()
        )

        kwargs = {
            "h1_candles": h1,
            "m5_candles": m5,
            "m1_candles": m1,
            **extra,
        }

        if not accepts_any:
            kwargs = {k: v for k, v in kwargs.items() if k in parameters}

        second = await self._invoke(method, **kwargs)

        if isinstance(second, dict):
            result = second

        result["m1_entry_models"] = {
            "confirmed_models": built.get("confirmed_models"),
            "reasons": built.get("reasons"),
        }

        # Step 4: M5 inducement, applied to the M5-to-M1 layer only.
        if side in ("LONG", "SHORT"):

            reference_price = live

            if reference_price is None and m5:
                reference_price = self._number(m5[-1].get("close"))

            level, swept = self._counter_trend_inducement(
                m5,
                side,
                layer0,
                reference_price,
            )

            logger.info(
                "%s | COUNTER_TREND M5 inducement | Side=%s | "
                "Price=%s | Swept=%s",
                symbol,
                side,
                level,
                swept,
            )

            if level is not None:

                layer = await self._invoke(
                    m5_method,
                    m5,
                    m1,
                    m5_live_price=live,
                    entry_model_evidence=evidence,
                    m5_inducement_price=level,
                    m5_inducement_swept=swept,
                )

                if isinstance(layer, dict):

                    result["layers"]["M5_COUNTER_TREND_TO_M1"] = layer

                    h1_layer = self._dict(
                        result["layers"].get("H1_COUNTER_TREND_TO_M5")
                    )

                    ready_layers = [
                        name
                        for name, item in (
                            ("H1_COUNTER_TREND_TO_M5", h1_layer),
                            ("M5_COUNTER_TREND_TO_M1", layer),
                        )
                        if item.get("trade_setup_ready")
                    ]

                    result["active_ready_layers"] = ready_layers
                    result["trade_setup_ready"] = bool(ready_layers)
                    result["status"] = (
                        "SETUP_READY_FOR_EXECUTION_MODULE"
                        if ready_layers
                        else "NO_COUNTER_TREND_SETUP_READY"
                    )

        return result

    async def _run_strategies(self, market_data, symbol):

        required = ("H1", "M5", "M1")

        missing = [
            timeframe
            for timeframe in required
            if (
                not isinstance(market_data.get(timeframe), dict)
                or len(
                    self._list(
                        market_data[timeframe].get("candles")
                    )
                ) < 50
            )
        ]

        if missing:

            return {
                "symbol": symbol,
                "status": "INCOMPLETE_STRATEGY_DATA",
                "missing_timeframes": missing,
                "pro_trend": {
                    "available": False,
                    "status": "INCOMPLETE_DATA",
                },
                "counter_trend": {
                    "available": False,
                    "status": "INCOMPLETE_DATA",
                },
                "both_strategies_available": False,
                "evidence_only": True,
            }

        # Both strategies receive the same market data.
        # They run independently and cannot authorize execution.
        pro_result, counter_result = await asyncio.gather(
            self._run_pro_trend(
                market_data,
                symbol,
            ),
            self._run_counter_trend(
                market_data,
                symbol,
            ),
        )

        result = {
            "symbol": symbol,
            "status": "ANALYZED",
            "pro_trend": pro_result,
            "counter_trend": counter_result,
            "both_strategies_available": (
                pro_result.get("available") is True
                and counter_result.get("available") is True
            ),
            "evidence_only": True,
        }

        logger.info(
            "%s | Strategy cycle | Pro=%s | Counter=%s",
            symbol,
            pro_result.get("status"),
            counter_result.get("status"),
        )

        return result

    # =====================================================
    # TECHNICAL EVIDENCE COMPATIBILITY
    # =====================================================

    def _ta(self, market_data, timeframe):

        return self._dict(
            self._dict(
                market_data.get(timeframe)
            ).get("technical")
        )

    def _structure_evidence(self, market_data):

        output = {}

        for timeframe in self.TIMEFRAMES:

            ta = self._ta(
                market_data,
                timeframe,
            )

            structure = ta.get("structure", {})
            swings = ta.get("swings", {})

            output[timeframe] = {
                "bias": ta.get("bias"),
                "direction": ta.get("direction"),
                "structure": structure,
                "swings": swings,
                "breaks": self._list(
                    ta.get("breaks")
                ),
                "latest_swing_high": self._dict(
                    structure
                ).get("latest_swing_high"),
                "latest_swing_low": self._dict(
                    structure
                ).get("latest_swing_low"),
            }

        return output

    def _poi_evidence(self, market_data):

        output = {}

        for timeframe in self.TIMEFRAMES:

            ta = self._ta(
                market_data,
                timeframe,
            )

            output[timeframe] = {
                "fvgs": self._list(
                    ta.get(
                        "fvgs",
                        ta.get("fair_value_gaps", []),
                    )
                ),
                "order_blocks": self._list(
                    ta.get(
                        "clean_order_blocks",
                        ta.get(
                            "order_block_candidates",
                            [],
                        ),
                    )
                ),
                "premium_discount": ta.get(
                    "premium_discount"
                ),
                "support_resistance": ta.get(
                    "support_resistance"
                ),
            }

        return output

    def _liquidity_evidence(self, market_data):

        output = {}

        for timeframe in self.TIMEFRAMES:

            ta = self._ta(
                market_data,
                timeframe,
            )

            output[timeframe] = {
                "sweeps": self._list(
                    ta.get("liquidity_sweeps")
                ),
                "equal_highs": self._list(
                    ta.get("equal_highs")
                ),
                "equal_lows": self._list(
                    ta.get("equal_lows")
                ),
                "swings": ta.get("swings"),
            }

        return output

    def _displacement_evidence(self, market_data):

        output = {}

        for timeframe in self.TIMEFRAMES:

            ta = self._ta(
                market_data,
                timeframe,
            )

            displacement = ta.get(
                "displacement",
                ta.get("displacement_evidence"),
            )

            if displacement is not None:
                output[timeframe] = displacement

        return output

    def _fvg_evidence(self, market_data):

        return {
            timeframe: self._list(
                self._ta(
                    market_data,
                    timeframe,
                ).get(
                    "fvgs",
                    self._ta(
                        market_data,
                        timeframe,
                    ).get(
                        "fair_value_gaps",
                        [],
                    ),
                )
            )
            for timeframe in self.TIMEFRAMES
        }

    def _entry_evidence(self, market_data):

        ta = self._ta(
            market_data,
            "M1",
        )

        return {
            "timeframe": "M1",
            "explicit_entry_models": ta.get(
                "entry_models",
                ta.get(
                    "entry_evidence",
                    ta.get("confirmed_entry_models"),
                ),
            ),
            "structure_breaks": self._list(
                ta.get("breaks")
            ),
            "liquidity_sweeps": self._list(
                ta.get("liquidity_sweeps")
            ),
            "displacement": ta.get(
                "displacement",
                ta.get("displacement_evidence"),
            ),
            "fvgs": self._list(
                ta.get("fvgs")
            ),
            "order_blocks": self._list(
                ta.get("clean_order_blocks")
            ),
            "candle_metrics": ta.get(
                "candle_metrics"
            ),
            "momentum": ta.get("momentum"),
            "bias": ta.get("bias"),
            "direction": ta.get("direction"),
        }

    def _alignment_evidence(self, market_data):

        biases = {}
        details = {}

        for timeframe in self.TIMEFRAMES:

            ta = self._ta(
                market_data,
                timeframe,
            )

            bias = str(
                ta.get("bias", "UNKNOWN")
            ).upper()

            biases[timeframe] = bias

            details[timeframe] = {
                "bias": bias,
                "direction": ta.get("direction"),
                "structure": ta.get("structure"),
                "breaks": self._list(
                    ta.get("breaks")
                ),
                "momentum": ta.get("momentum"),
                "emas": ta.get("emas"),
            }

        h1 = biases["H1"]
        m5 = biases["M5"]
        m1 = biases["M1"]

        directional = ("BULLISH", "BEARISH")

        if (
            h1 in directional
            and m5 == h1
            and m1 == h1
        ):
            state = "FULL_ALIGNMENT"

        elif (
            h1 in directional
            and m5 == h1
        ):
            state = "H1_M5_ALIGNMENT"

        elif (
            h1 in directional
            and m5 in directional
            and h1 != m5
        ):
            state = "CONFLICT"

        else:
            state = "UNCONFIRMED"

        return {
            "strategy_timeframes": self.TIMEFRAMES,
            "biases": biases,
            "H1": details["H1"],
            "M5": details["M5"],
            "M1": details["M1"],
            "alignment_state": state,
            "aligned_direction": (
                h1 if state == "FULL_ALIGNMENT" else None
            ),
            "evidence_only": True,
        }

    # =====================================================
    # TRADE QUALITY / RISK EVIDENCE
    # =====================================================

    def _trade_quality_evidence(
        self,
        market_data,
        current_price,
        risk_checks,
    ):

        technical_metrics = {}

        for timeframe in self.TIMEFRAMES:

            ta = self._ta(
                market_data,
                timeframe,
            )

            technical_metrics[timeframe] = {
                "atr": ta.get("atr"),
                "rsi": ta.get("rsi"),
                "emas": ta.get("emas"),
                "momentum": ta.get("momentum"),
                "candle_metrics": ta.get(
                    "candle_metrics"
                ),
                "support_resistance": ta.get(
                    "support_resistance"
                ),
                "premium_discount": ta.get(
                    "premium_discount"
                ),
            }

        return {
            "current_price": current_price,
            "technical_metrics": technical_metrics,
            "risk_validation": risk_checks,
            "risk_engine_available": (
                self.risk_management_engine is not None
            ),
            "evidence_only": True,
        }

    # =====================================================
    # FUNDAMENTALS
    # =====================================================

    async def _collect_fundamentals(
        self,
        symbol,
        market_data,
        current_price,
    ):

        engine = self.fundamental_analysis_engine

        if engine is None:

            return {
                "available": False,
                "status": "UNAVAILABLE",
                "symbol": symbol,
            }

        method = None

        for name in (
            "analyze_instrument",
            "analyse_instrument",
            "analyze",
            "analyse",
        ):

            candidate = getattr(
                engine,
                name,
                None,
            )

            if callable(candidate):
                method = candidate
                break

        if method is None:

            return {
                "available": False,
                "status": "METHOD_UNAVAILABLE",
                "symbol": symbol,
            }

        kwargs = self._filter_kwargs(
            method,
            {
                "symbol": symbol,
                "market_data": market_data,
                "current_price": current_price,
            },
        )

        try:

            result = await self._invoke(
                method,
                **kwargs,
            )

            if isinstance(result, dict):

                return {
                    "available": True,
                    "status": result.get(
                        "status",
                        "ANALYZED",
                    ),
                    "symbol": symbol,
                    "data": result,
                    "score": result.get("score"),
                    "category_scores": result.get(
                        "category_scores",
                        {},
                    ),
                }

            return {
                "available": False,
                "status": "INVALID_RESULT",
                "symbol": symbol,
            }

        except Exception as exc:

            logger.exception(
                "%s | Fundamental analysis error",
                symbol,
            )

            return {
                "available": False,
                "status": "ERROR",
                "symbol": symbol,
                "error": str(exc),
            }

    # =====================================================
    # RISK MANAGER
    # =====================================================

    async def _collect_risk_checks(
        self,
        symbol,
        market_data,
        current_price,
        trade_plan=None,
    ):

        engine = self.risk_management_engine

        if engine is None:

            return {
                "available": False,
                "status": "UNAVAILABLE",
            }

        # The risk manager validates a specific trade (entry, stop,
        # target). Without a plan every check reads False, which means
        # "nothing to check", not a failure. Report it as not scored.
        trade_plan = self._dict(trade_plan)

        if not trade_plan:

            logger.info(
                "%s | Risk validation skipped | NO_TRADE_PLAN",
                symbol,
            )

            return {
                "available": True,
                "status": "NO_TRADE_PLAN",
                "checks": {},
                "category_scores": {},
            }

        method = None

        for name in (
            "check_trade",
            "validate_trade",
            "validate_risk",
            "check_risk",
            "analyze_risk",
            "analyse_risk",
            "get_risk_checks",
        ):

            candidate = getattr(
                engine,
                name,
                None,
            )

            if callable(candidate):
                method = candidate
                break

        if method is None:

            return {
                "available": False,
                "status": "METHOD_UNAVAILABLE",
            }

        kwargs = self._filter_kwargs(
            method,
            {
                "symbol": symbol,
                "market_data": market_data,
                "current_price": current_price,
                **trade_plan,
            },
        )

        try:

            result = await self._invoke(
                method,
                **kwargs,
            )

            if isinstance(result, dict):

                return {
                    "available": True,
                    "status": result.get(
                        "status",
                        "CHECKS_RETURNED",
                    ),
                    "checks": result,
                    "category_scores": result.get(
                        "category_scores",
                        {},
                    ),
                }

            return {
                "available": False,
                "status": "INVALID_RESULT",
            }

        except Exception as exc:

            logger.exception(
                "%s | Risk manager check error",
                symbol,
            )

            return {
                "available": False,
                "status": "ERROR",
                "error": str(exc),
            }

    def _within_trading_hours(self, now=None):
        """True while new SMC entries are allowed (UTC)."""
        now = now or datetime.now(timezone.utc)
        start, end = self.TRADING_HOURS_UTC
        return start <= now.hour < end

    def _pathway_wait_reason(self, kind, result):
        """Short, factual reason a pathway has not reached entry."""

        try:

            result = self._dict(result)

            if kind == "pro_trend":

                stage = result.get("stage")

                if stage == "H1":
                    h1 = self._dict(result.get("h1"))
                    failed = [
                        str(c.get("name"))
                        for c in self._list(h1.get("preflight"))
                        if isinstance(c, dict) and not c.get("passed")
                    ]
                    return "STAGE=H1 | H1 handover not satisfied | %s" % (
                        ("failed: " + ", ".join(failed)) if failed
                        else (h1.get("reason") or h1.get("waiting_for") or "no reason reported")
                    )

                m5 = self._dict(result.get("m5"))

                if stage == "M5":
                    failed = [
                        str(c.get("name"))
                        for c in self._list(m5.get("preflight"))
                        if isinstance(c, dict) and not c.get("passed")
                    ]
                    return "STAGE=M5 | %s" % (
                        m5.get("waiting_for")
                        or ("failed: " + ", ".join(failed) if failed else m5.get("reason") or "waiting")
                    )

                if stage == "M1":
                    return "STAGE=M1 | %s" % result.get("next_action")

                return "STAGE=%s" % stage

            layers = self._dict(result.get("layers"))
            parts = []

            for name, layer in layers.items():
                blockers = self._list(self._dict(layer).get("blockers"))
                if blockers:
                    parts.append("%s: %s" % (name, " / ".join(str(b) for b in blockers[:3])))

            return " || ".join(parts) if parts else "no blockers reported"

        except Exception:
            return "unavailable"

    # =====================================================
    # SMC TRADE PLAN (per pathway)
    # =====================================================

    def _previous_day_levels(self, h1_candles):
        """Previous UTC day's high and low from H1 candles, or (None, None)."""

        by_day = {}

        for candle in self._list(h1_candles):

            if not isinstance(candle, dict):
                continue

            stamp = self._orb_candle_time(
                candle.get("time", candle.get("timestamp"))
            )
            high = self._number(candle.get("high"))
            low = self._number(candle.get("low"))

            if stamp is None or high is None or low is None:
                continue

            day = stamp.date()
            seen = by_day.get(day)

            if seen is None:
                by_day[day] = [high, low]
            else:
                seen[0] = max(seen[0], high)
                seen[1] = min(seen[1], low)

        days = sorted(by_day)

        if len(days) < 2:
            return None, None

        previous = by_day[days[-2]]

        return previous[0], previous[1]

    def _build_trade_plan(self, kind, symbol, result, h1_candles):
        """Entry, stop and target from a pathway's own output, or {}.

        Entry and stop come only from what the strategy engine produced.
        Target rule: previous-day high/low when it is at least 1:3,
        otherwise 1:3 from entry. Nothing is invented when the engine
        has not produced an entry and stop.
        """

        result = self._dict(result)
        direction = None
        entry = None
        stop = None
        engine_target = None
        engine_basis = None

        if kind == "pro_trend":

            m1 = self._dict(result.get("m1"))
            bias = str(m1.get("bias", "")).upper()
            zone = self._dict(m1.get("step_3_entry_zone"))
            refs = self._dict(m1.get("step_4_execution_references"))

            if bias in ("BULLISH", "BEARISH"):
                direction = bias

            entry = self._number(zone.get("entry_price_reference"))
            stop = self._number(refs.get("stop_loss_reference"))

        else:

            layers = self._dict(result.get("layers"))

            for name in (
                "M5_COUNTER_TREND_TO_M1",
                "H1_COUNTER_TREND_TO_M5",
            ):

                layer = self._dict(layers.get(name))
                targets = self._dict(layer.get("risk_targets"))
                layer_entry = self._number(targets.get("entry_price"))
                layer_stop = self._number(targets.get("stop_loss"))
                side = str(layer.get("direction", "")).upper()

                if (
                    layer_entry is not None
                    and layer_stop is not None
                    and side in ("LONG", "SHORT")
                ):
                    direction = "BULLISH" if side == "LONG" else "BEARISH"
                    entry = layer_entry
                    stop = layer_stop
                    engine_target = self._number(targets.get("target_primary"))
                    engine_basis = targets.get("target_primary_basis")
                    break

        if direction is None or entry is None or stop is None:
            return {}

        if direction == "BULLISH" and not stop < entry:
            return {}

        if direction == "BEARISH" and not stop > entry:
            return {}

        distance = abs(entry - stop)

        if distance <= 0:
            return {}

        # Counter-Trend's own target: the 50% of the M5 range or the first
        # opposing order block on the edge, whichever price meets first.
        if engine_target is not None and (
            (direction == "BULLISH" and engine_target > entry)
            or (direction == "BEARISH" and engine_target < entry)
        ):
            return {
                "symbol": symbol,
                "direction": direction,
                "entry": entry,
                "entry_price": entry,
                "stop": stop,
                "stop_loss": stop,
                "target": engine_target,
                "take_profit": engine_target,
                "target_basis": engine_basis,
            }

        prev_high, prev_low = self._previous_day_levels(h1_candles)

        if direction == "BULLISH":
            minimum = entry + 3 * distance
            target = prev_high if (
                prev_high is not None and prev_high >= minimum
            ) else minimum
            target_basis = (
                "PREVIOUS_DAY_HIGH" if target != minimum else "RR_1_TO_3"
            )
        else:
            minimum = entry - 3 * distance
            target = prev_low if (
                prev_low is not None and prev_low <= minimum
            ) else minimum
            target_basis = (
                "PREVIOUS_DAY_LOW" if target != minimum else "RR_1_TO_3"
            )

        return {
            "symbol": symbol,
            "direction": direction,
            "entry": entry,
            "entry_price": entry,
            "stop": stop,
            "stop_loss": stop,
            "target": target,
            "take_profit": target,
            "target_basis": target_basis,
        }

    async def _collect_pathway_risk(
        self,
        symbol,
        market_data,
        current_price,
        strategy_results,
    ):
        """Risk-check each pathway on its own plan. No plan = not scored."""

        output = {}
        h1_candles = self._dict(market_data.get("H1")).get("candles")
        quote = None
        quote_loaded = False

        for kind in ("pro_trend", "counter_trend"):

            result = self._dict(
                self._dict(strategy_results.get(kind)).get("result")
            )

            plan = self._build_trade_plan(
                kind,
                symbol,
                result,
                h1_candles,
            ) if result else {}

            if not plan:

                output[kind] = {
                    "available": True,
                    "status": "NO_TRADE_PLAN",
                    "checks": {},
                    "category_scores": {},
                }
                continue

            if not quote_loaded:
                quote = await self._get_live_quote(symbol)
                quote_loaded = True

            if isinstance(quote, dict):
                plan["spread"] = quote.get("spread")

            risk_percent = getattr(
                self.risk_management_engine,
                "max_risk_percent",
                None,
            )

            if risk_percent is not None:
                plan["risk"] = risk_percent
                plan["risk_percent"] = risk_percent

            logger.info(
                "%s | SMC %s trade plan | Direction=%s | Entry=%s | "
                "Stop=%s | Target=%s (%s) | Spread=%s",
                symbol,
                kind.upper(),
                plan["direction"],
                plan["entry"],
                plan["stop"],
                plan["target"],
                plan["target_basis"],
                plan.get("spread"),
            )

            output[kind] = await self._collect_risk_checks(
                symbol,
                market_data,
                current_price,
                trade_plan=plan,
            )

            logger.info(
                "%s | SMC %s risk validation | Status=%s | Checks=%s",
                symbol,
                kind.upper(),
                output[kind].get("status"),
                output[kind].get("checks"),
            )

        return output

    # =====================================================
    # CATEGORY SCORES
    # =====================================================

    def _normalize_scores(self, source):

        source = self._dict(source)

        aliases = {
            "structure": (
                "structure",
                "structure_score",
            ),
            "poi": (
                "poi",
                "poi_score",
            ),
            "liquidity": (
                "liquidity",
                "liquidity_score",
            ),
            "entry_models": (
                "entry_models",
                "entry_models_score",
                "entry_score",
            ),
            "timeframe_alignment": (
                "timeframe_alignment",
                "timeframe_alignment_score",
                "alignment_score",
            ),
            "fundamentals": (
                "fundamentals",
                "fundamental_score",
                "fundamentals_score",
            ),
            "trade_quality_risk": (
                "trade_quality_risk",
                "trade_quality_score",
                "risk_quality_score",
            ),
        }

        scores = {}

        for category, names in aliases.items():

            for name in names:

                if name not in source:
                    continue

                value = source[name]

                if isinstance(value, dict):
                    value = value.get("score")

                value = self._number(value)

                if (
                    value is not None
                    and 0 <= value <= 100
                ):
                    scores[category] = value
                    break

        return scores

    @staticmethod
    def _valid_direction(value):
        return str(value or "").upper() in ("BULLISH", "BEARISH")

    @staticmethod
    def _price_in_zone(price, zone):
        if not isinstance(zone, dict):
            return False

        price = MarketScanner._number(price)
        low = MarketScanner._number(
            zone.get("lower", zone.get("low", zone.get("bottom")))
        )
        high = MarketScanner._number(
            zone.get("upper", zone.get("high", zone.get("top")))
        )

        return (
            price is not None
            and low is not None
            and high is not None
            and low <= price <= high
        )

    @staticmethod
    def _sweep_is_confirmed(sweep):
        if not isinstance(sweep, dict):
            return False

        if sweep.get("confirmed") is True:
            return True

        level = MarketScanner._number(sweep.get("level"))
        wick = MarketScanner._number(sweep.get("wick"))
        close = MarketScanner._number(sweep.get("close"))
        side = str(sweep.get("direction", "")).upper()

        if None in (level, wick, close):
            return False

        if side in ("BULLISH", "LONG"):
            return wick < level and close > level

        if side in ("BEARISH", "SHORT"):
            return wick > level and close < level

        return False

    @staticmethod
    def _accepted_entry_model(value):
        accepted = {
            "CHOCH_FVG",
            "SWEEP_ENGULFING",
            "BREAKER",
            "MSS_SWEEP_DISPLACEMENT",
            "FLIP_S2D_D2S",
        }

        if isinstance(value, dict):
            model = re.sub(
                r"[^A-Z0-9]+", "_",
                str(value.get("model", value.get("name", ""))).upper(),
            ).strip("_")

            confirmed = (
                value.get("confirmed") is True
                or value.get("valid") is True
            )
            direction = str(value.get("direction", "")).upper()

            if (
                model in accepted
                and confirmed
                and direction in ("BULLISH", "BEARISH", "LONG", "SHORT")
            ):
                return True

            for key, item in value.items():
                normalized = re.sub(
                    r"[^A-Z0-9]+", "_", str(key).upper()
                ).strip("_")

                if normalized in accepted and isinstance(item, dict):
                    if item.get("confirmed") is True or item.get("valid") is True:
                        item_direction = str(item.get("direction", "")).upper()

                        if item_direction in (
                            "BULLISH", "BEARISH", "LONG", "SHORT"
                        ):
                            return True

                if isinstance(item, (dict, list, tuple)):
                    if MarketScanner._accepted_entry_model(item):
                        return True

            return False

        if isinstance(value, (list, tuple)):
            return any(
                MarketScanner._accepted_entry_model(item)
                for item in value
            )

        return False

    @staticmethod
    def _score_criteria(criteria):
        score = 0
        observed_count = 0
        passed_count = 0
        details = {}

        for name, points, observed, passed in criteria:
            observed = bool(observed)
            passed = bool(passed) if observed else False

            if observed:
                observed_count += 1

                if passed:
                    score += points
                    passed_count += 1

            details[name] = {
                "points": points if passed else 0,
                "maximum_points": points,
                "observed": observed,
                "passed": passed,
            }

        return {
            "score": float(score) if observed_count else None,
            "observed_criteria": observed_count,
            "passed_criteria": passed_count,
            "status": (
                "MISSING" if not observed_count
                else "VALIDATED" if score == 100
                else "PARTIAL" if score > 0
                else "OBSERVED_NO_PASS"
            ),
            "criteria": details,
        }


    def _strategy_pathway_scores(
        self,
        strategy_result,
        strategy_kind,
        fundamentals,
        risk_checks,
        current_price,
        market_data=None,
    ):
        """Translate strategy outputs into the approved seven-category rubric."""
        strategy_result = self._dict(strategy_result)
        market_data = self._dict(market_data)
        fundamentals = self._dict(fundamentals)
        risk_checks = self._dict(risk_checks)
        scores = {}
        details = {}

        if strategy_kind == "pro_trend":
            h1 = self._dict(strategy_result.get("h1"))
            m5 = self._dict(strategy_result.get("m5"))
            m1 = self._dict(strategy_result.get("m1"))
            h1_structure = self._dict(h1.get("structure"))
            h1_range = self._dict(h1.get("dealing_range"))
            m5_external = self._dict(m5.get("external_structure"))
            m1_choch = self._dict(m1.get("step_2_choch"))
            h1_inducement = self._dict(h1.get("inducement"))
            m5_inducement = self._dict(m5.get("inducement"))
            m1_sweep = self._dict(self._dict(m1.get("step_1_tap_and_sweep")).get("sweep_evidence"))
            h1_sweep = h1_inducement.get("sweep_evidence")
            m5_sweep = m5_inducement.get("sweep")
            selected_h1_poi = self._dict(self._dict(h1.get("poi")).get("selected"))
            selected_m5_poi = self._dict(self._dict(m5.get("poi")).get("selected"))
            h1_bias = str(h1.get("bias", "")).upper()
            h1_anchor_values = (
                h1_structure.get("strong_low"),
                h1_structure.get("weak_high"),
                h1_structure.get("strong_high"),
                h1_structure.get("weak_low"),
            )
            protected_swings = sum(isinstance(x, dict) and self._number(x.get("price")) is not None for x in h1_anchor_values) >= 2
            range_valid = h1_range.get("valid") is True and self._number(h1_range.get("equilibrium")) is not None
            body_close_break = (
                str(self._dict(h1.get("choch")).get("confirmation", "")).upper() == "FULL_BODY_CLOSE"
                or (m5_external.get("choch_confirmed") is True and str(m5_external.get("confirmation", "")).upper() == "BODY_CLOSE")
                or m1_choch.get("body_close_confirmed") is True
            )
            structure_criteria = [
                ("h1_directional_bias", 25, "bias" in h1, self._valid_direction(h1_bias)),
                ("body_close_structure_break", 25, ("choch" in h1 or "external_structure" in m5 or "step_2_choch" in m1), body_close_break),
                ("protected_external_swings", 25, bool(h1_structure) or bool(h1.get("dealing_range")), protected_swings),
                ("valid_range_and_equilibrium", 25, bool(h1_range), range_valid),
            ]
            poi_location = str(h1.get("location", "")).upper()
            location_ok = poi_location == ("DISCOUNT" if h1_bias == "BULLISH" else "PREMIUM") if self._valid_direction(h1_bias) else False
            h1_poi_observed = "selected" in self._dict(h1.get("poi"))
            selected_poi = selected_h1_poi if selected_h1_poi else selected_m5_poi
            poi_clean = selected_poi.get("unmitigated") is True and selected_poi.get("invalidated") is not True
            poi_tap_observed = bool(selected_poi) and current_price is not None
            poi_tapped = self._price_in_zone(current_price, selected_poi)
            poi_criteria = [
                ("valid_h1_or_m5_poi", 25, h1_poi_observed or "selected" in self._dict(m5.get("poi")), bool(selected_poi)),
                ("clean_unmitigated_poi", 25, bool(selected_poi) and "unmitigated" in selected_poi, poi_clean),
                ("correct_premium_discount_location", 25, "location" in h1, location_ok),
                ("live_price_inside_selected_poi", 25, poi_tap_observed, poi_tapped),
            ]
            sweep_candidates = [h1_sweep, m5_sweep, m1_sweep]
            sweep_observed = any(key in h1_inducement for key in ("sweep_evidence", "swept")) or any(key in m5_inducement for key in ("sweep", "swept")) or "sweep_evidence" in self._dict(m1.get("step_1_tap_and_sweep"))
            confirmed_sweep = any(self._sweep_is_confirmed(x) for x in sweep_candidates)
            sweep_obj = next((x for x in sweep_candidates if isinstance(x, dict) and x), None)
            close_back_inside = bool(sweep_obj and (
                sweep_obj.get("confirmed") is True
                or str(sweep_obj.get("confirmation", "")).upper() == "WICK_THROUGH_CLOSE_BACK_INSIDE"
                or self._sweep_is_confirmed(sweep_obj)
            ))
            pool_observed = "price" in h1_inducement or "price" in m5_inducement
            pool_found = self._number(h1_inducement.get("price")) is not None or self._number(m5_inducement.get("price")) is not None
            reaction_observed = "step_2_choch" in m1 or "choch" in h1
            reaction_found = m1_choch.get("body_close_confirmed") is True or bool(h1.get("choch"))
            liquidity_criteria = [
                ("relevant_liquidity_or_inducement_level", 25, "price" in h1_inducement or "price" in m5_inducement, pool_found),
                ("completed_liquidity_sweep", 25, sweep_observed, confirmed_sweep),
                ("wick_through_and_close_back_inside", 25, isinstance(sweep_obj, dict), close_back_inside),
                ("post_sweep_structure_reaction", 25, reaction_observed, reaction_found),
            ]
            m1_ta = self._ta(market_data, "M1")
            explicit_models = m1_ta.get(
                "entry_models",
                m1_ta.get("entry_evidence", m1_ta.get("confirmed_entry_models")),
            )
            accepted_model = self._accepted_entry_model(explicit_models)
            m1_disp = self._dict(m1.get("displacement"))
            m1_zone = self._dict(m1.get("step_3_entry_zone"))
            m1_refs = self._dict(m1.get("step_4_execution_references"))
            entry_criteria = [
                ("approved_m1_entry_model_identified", 25, explicit_models is not None, accepted_model),
                ("m1_external_choch_body_close", 25, "body_close_confirmed" in m1_choch, m1_choch.get("body_close_confirmed") is True),
                ("m1_displacement_and_fvg", 25, bool(m1_disp), m1_disp.get("confirmed") is True and bool(self._list(m1_disp.get("directional_fvgs")))),
                ("entry_zone_and_structural_stop", 25, bool(m1_zone) or bool(m1_refs), m1_zone.get("unmitigated") is True and self._number(m1_refs.get("stop_loss_reference")) is not None),
            ]
            h1_ready = h1.get("handover_to_m5") is True
            m5_ready = m5.get("handover_to_m1") is True
            m1_ready = m1.get("m1_entry_setup_ready") is True
            alignment_criteria = [
                ("h1_narrative_established", 34, "h1" in strategy_result, self._valid_direction(h1_bias)),
                ("m5_confirmation_handover", 33, "handover_to_m1" in m5, h1_ready and m5_ready),
                ("m1_entry_confirmation", 33, "m1" in strategy_result, m1_ready),
            ]
        else:
            layers = self._dict(strategy_result.get("layers"))
            h1 = self._dict(layers.get("H1_COUNTER_TREND_TO_M5"))
            m5 = self._dict(layers.get("M5_COUNTER_TREND_TO_M1"))
            h1_checks = self._dict(h1.get("checks"))
            m5_checks = self._dict(m5.get("checks"))
            # The engine writes the M5 CHoCH, range lock and selected POI into the
            # H1_COUNTER_TREND_TO_M5 layer, not the M5_COUNTER_TREND_TO_M1 layer.
            # Read those checks from the layer that produces them.
            for _key in (
                "m5_external_choch_against_h1",
                "m5_body_close_beyond_external_line",
                "m5_range_locked",
                "m5_poi_selected_unmitigated_correct_location",
                "m5_physical_poi_tap",
            ):
                if _key in h1_checks:
                    m5_checks[_key] = h1_checks[_key]
            h1_poi_block = self._dict(h1.get("poi"))
            h1_structure = self._dict(self._dict(h1.get("structure")).get("h1"))
            m5_structure = self._dict(self._dict(m5.get("structure")).get("m5"))
            h1_sweep = h1_structure.get("exhaustion_sweep")
            m5_sweep = m5_structure.get("exhaustion_sweep")
            selected_poi = self._dict(h1_poi_block.get("selected"))
            h1_trend = str(h1_structure.get("trend", "")).upper()
            range_low = self._number(h1_structure.get("range_low"))
            range_high = self._number(h1_structure.get("range_high"))
            equilibrium = self._number(h1_structure.get("equilibrium_50"))
            range_valid = range_low is not None and range_high is not None and range_high > range_low and equilibrium is not None
            protected = isinstance(h1_structure.get("strong"), dict) and isinstance(h1_structure.get("weak"), dict)
            body_close = m5_checks.get("m5_body_close_beyond_external_line") is True or m5_checks.get("m5_external_choch_against_h1") is True
            structure_criteria = [
                ("h1_directional_bias", 25, "trend" in h1_structure, self._valid_direction(h1_trend)),
                ("body_close_structure_break", 25, "m5_body_close_beyond_external_line" in m5_checks or "m5_external_choch_against_h1" in m5_checks, body_close),
                ("protected_external_swings", 25, "strong" in h1_structure or "weak" in h1_structure, protected),
                ("valid_range_and_equilibrium", 25, "range_low" in h1_structure or "range_high" in h1_structure, range_valid),
            ]
            poi_check_observed = "m5_poi_selected_unmitigated_correct_location" in m5_checks
            poi_criteria = [
                ("valid_h1_or_m5_poi", 25, "selected" in h1_poi_block, bool(selected_poi)),
                ("clean_unmitigated_poi", 25, bool(selected_poi) and any(k in selected_poi for k in ("unmitigated", "clean", "mitigated")), (selected_poi.get("unmitigated") is True or selected_poi.get("clean") is True or selected_poi.get("mitigated") is False) and selected_poi.get("invalidated") is not True),
                ("correct_premium_discount_location", 25, poi_check_observed, m5_checks.get("m5_poi_selected_unmitigated_correct_location") is True),
                ("live_price_inside_selected_poi", 25, "m5_physical_poi_tap" in m5_checks, m5_checks.get("m5_physical_poi_tap") is True),
            ]
            pool_observed = "weak" in h1_structure or "m5_inducement_price" in self._dict(m5.get("poi")) or "inducement" in h1_poi_block
            pool_found = (
                isinstance(h1_structure.get("weak"), dict)
                or self._number(self._dict(m5.get("poi")).get("m5_inducement_price")) is not None
                or self._number(self._dict(h1_poi_block.get("inducement")).get("price")) is not None
            )
            sweep_observed = "exhaustion_sweep" in h1_structure or "exhaustion_sweep" in m5_structure
            sweep_found = self._sweep_is_confirmed(h1_sweep) or self._sweep_is_confirmed(m5_sweep)
            close_inside = sweep_found
            reaction_observed = "internal_choch" in h1_structure or "m5_signal_b_internal_choch" in m5_checks
            reaction_found = isinstance(h1_structure.get("internal_choch"), dict) or m5_checks.get("m5_signal_b_internal_choch") is True
            liquidity_criteria = [
                ("relevant_liquidity_or_inducement_level", 25, pool_observed, pool_found),
                ("completed_liquidity_sweep", 25, sweep_observed, sweep_found),
                ("wick_through_and_close_back_inside", 25, isinstance(h1_sweep, dict) or isinstance(m5_sweep, dict), close_inside),
                ("post_sweep_structure_reaction", 25, reaction_observed, reaction_found),
            ]
            entry = self._dict(m5.get("entry_evidence"))
            model_confirmed = self._accepted_entry_model(entry)
            m1_choch_observed = "m1_external_choch_body_close" in m5_checks
            displacement_observed = "m1_displacement" in m5_checks
            entry_criteria = [
                ("approved_m1_entry_model_identified", 25, bool(entry), model_confirmed),
                ("m1_external_choch_body_close", 25, m1_choch_observed, m5_checks.get("m1_external_choch_body_close") is True),
                ("m1_displacement_and_fvg", 25, displacement_observed, m5_checks.get("m1_displacement") is True),
                ("entry_zone_and_structural_stop", 25, bool(entry), self._number(entry.get("entry_price")) is not None and self._number(entry.get("stop_loss")) is not None),
            ]
            alignment_criteria = [
                ("h1_narrative_established", 34, bool(h1_structure), self._valid_direction(h1_trend)),
                ("m5_confirmation_handover", 33, bool(m5_checks), m5_checks.get("m5_external_choch_against_h1") is True and m5_checks.get("m5_range_locked") is True),
                ("m1_entry_confirmation", 33, "m1_entry_trigger_confirmed" in m5_checks or "existing_m1_entry_model_confirmed" in m5_checks, m5_checks.get("m1_entry_trigger_confirmed") is True and m5_checks.get("existing_m1_entry_model_confirmed") is True),
            ]

        criteria_by_category = {
            "structure": structure_criteria,
            "poi": poi_criteria,
            "liquidity": liquidity_criteria,
            "entry_models": entry_criteria,
            "timeframe_alignment": alignment_criteria,
        }

        for category, criteria in criteria_by_category.items():
            details[category] = self._score_criteria(criteria)
            if details[category]["score"] is not None:
                scores[category] = details[category]["score"]

        fundamental_data = self._dict(fundamentals.get("data"))
        fundamental_sources = (
            fundamentals.get("category_scores"),
            fundamental_data.get("category_scores"),
        )
        fundamental_score = None
        for source in fundamental_sources:
            normalized = self._normalize_scores(source)
            if "fundamentals" in normalized:
                fundamental_score = normalized["fundamentals"]
                break
        if fundamental_score is None:
            candidate = self._number(fundamentals.get("score", fundamental_data.get("score")))
            if candidate is not None and 0 <= candidate <= 100:
                fundamental_score = candidate
        details["fundamentals"] = {
            "score": fundamental_score,
            "observed_criteria": 1 if fundamental_score is not None else 0,
            "passed_criteria": 1 if fundamental_score is not None and fundamental_score > 0 else 0,
            "status": "SOURCE_SCORE" if fundamental_score is not None else "MISSING",
            "criteria": {
                "source_fundamental_score": {
                    "points": fundamental_score or 0,
                    "maximum_points": 100,
                    "observed": fundamental_score is not None,
                    "passed": fundamental_score is not None and fundamental_score > 0,
                }
            },
        }
        if fundamental_score is not None:
            scores["fundamentals"] = fundamental_score

        # Each pathway is risk-checked on its own trade plan. No plan = not scored.
        pathway_risk = self._dict(self._dict(risk_checks.get("by_pathway")).get(strategy_kind))
        if pathway_risk:
            risk_checks = pathway_risk
        raw_risk = self._dict(risk_checks.get("checks"))
        nested_risk = self._dict(raw_risk.get("checks"))
        if nested_risk:
            raw_risk = {**raw_risk, **nested_risk}
        risk_checks_observed = {
            "spread_valid": raw_risk.get("spread_valid"),
            "stop_loss_valid": raw_risk.get("stop_loss_valid"),
            "risk_limits_valid": (
                raw_risk.get("risk_within_limit") is True
                and raw_risk.get("daily_limit_valid") is True
                and raw_risk.get("consecutive_loss_limit_valid") is True
            ),
            "reward_risk_valid": raw_risk.get("reward_risk_valid"),
        }
        risk_criteria = [
            ("spread_and_execution_buffer", 25, isinstance(risk_checks_observed["spread_valid"], bool), risk_checks_observed["spread_valid"] is True),
            ("structural_stop_loss", 25, isinstance(risk_checks_observed["stop_loss_valid"], bool), risk_checks_observed["stop_loss_valid"] is True),
            ("per_trade_daily_and_consecutive_loss_limits", 25, all(isinstance(raw_risk.get(k), bool) for k in ("risk_within_limit", "daily_limit_valid", "consecutive_loss_limit_valid")), risk_checks_observed["risk_limits_valid"]),
            ("reward_to_risk_and_target", 25, isinstance(risk_checks_observed["reward_risk_valid"], bool), risk_checks_observed["reward_risk_valid"] is True),
        ]
        details["trade_quality_risk"] = self._score_criteria(risk_criteria)
        if details["trade_quality_risk"]["score"] is not None:
            scores["trade_quality_risk"] = details["trade_quality_risk"]["score"]

        return {"scores": scores, "details": details}

    def _extract_category_scores(
    self,
    market_data,
    fundamentals,
    risk_checks,
    strategy_results,
    current_price,
):

        collected = {
            category: []
            for category in self.CATEGORIES
        }

        # Strategy score outputs are preserved separately.
        # They are not silently converted into SMC category scores.

        for timeframe in self.TIMEFRAMES:

            ta = self._ta(
                market_data,
                timeframe,
            )

            for key in (
                "category_scores",
                "smc_category_scores",
                "scoring",
            ):

                scores = self._normalize_scores(
                    ta.get(key)
                )

                for category, score in scores.items():
                    collected[category].append(score)

        fundamental_data = self._dict(
            fundamentals.get("data")
        )

        for source in (
            fundamentals.get("category_scores"),
            fundamental_data.get("category_scores"),
        ):

            scores = self._normalize_scores(source)

            if "fundamentals" in scores:

                collected["fundamentals"].append(
                    scores["fundamentals"]
                )

        fundamental_score = self._number(
            fundamentals.get(
                "score",
                fundamental_data.get("score"),
            )
        )

        if (
            fundamental_score is not None
            and 0 <= fundamental_score <= 100
            and not collected["fundamentals"]
        ):

            collected["fundamentals"].append(
                fundamental_score
            )

        risk_data = self._dict(
            risk_checks.get("checks")
        )

        for source in (
            risk_checks.get("category_scores"),
            risk_data.get("category_scores"),
            risk_data.get("scoring"),
        ):

            scores = self._normalize_scores(source)

            if "trade_quality_risk" in scores:

                collected["trade_quality_risk"].append(
                    scores["trade_quality_risk"]
                )
        # Score Pro-Trend and Counter-Trend independently.
        # Never blend their scores together.
        strategy_results = self._dict(strategy_results)

        strategy_pathways = {}

        for strategy_kind in (
            "pro_trend",
            "counter_trend",
        ):

            strategy_output = self._dict(
                strategy_results.get(strategy_kind)
            )

            strategy_result = self._dict(
                strategy_output.get("result")
            )

            if (
                strategy_output.get("available") is True
                and strategy_result
            ):

                strategy_pathways[strategy_kind] = (
                    self._strategy_pathway_scores(
                        strategy_result,
                        strategy_kind,
                        fundamentals,
                        risk_checks,
                        current_price,
                        market_data,
                    )
                )

            else:

                strategy_pathways[strategy_kind] = {
                    "scores": {},
                    "details": {},
                    "status": "UNAVAILABLE",
                }
    
        final = {}

        for category, values in collected.items():

            if values:

                final[category] = round(
                    sum(values) / len(values),
                    2,
                )

        missing = [
            category
            for category in self.CATEGORIES
            if category not in final
        ]

        return {
            "scores": final,
                        "strategy_pathways": strategy_pathways,
            "category_count": len(final),
            "required_category_count": len(
                self.CATEGORIES
            ),
            "complete": not missing,
            "missing_categories": missing,
        }

    # =====================================================
    # EVIDENCE PACKAGE
    # =====================================================

    def _build_evidence_package(
        self,
        market_data,
        current_price,
        fundamentals,
        risk_checks,
        strategy_results,
    ):

        structure = self._structure_evidence(
            market_data
        )

        poi = self._poi_evidence(
            market_data
        )

        liquidity = self._liquidity_evidence(
            market_data
        )

        displacement = self._displacement_evidence(
            market_data
        )

        fvg = self._fvg_evidence(
            market_data
        )

        entry = self._entry_evidence(
            market_data
        )

        alignment = self._alignment_evidence(
            market_data
        )

        trade_quality_risk = (
            self._trade_quality_evidence(
                market_data,
                current_price,
                risk_checks,
            )
        )

        category_evidence = {
            "structure": structure,
            "poi": poi,
            "liquidity": liquidity,
            "entry_models": entry,
            "timeframe_alignment": alignment,
            "fundamentals": fundamentals,
            "trade_quality_risk": trade_quality_risk,
        }

        present = [
            category
            for category, item in category_evidence.items()
            if self._has(item)
        ]

        missing = [
            category
            for category in self.CATEGORIES
            if category not in present
        ]
        
        score_report = self._extract_category_scores(
            market_data,
            fundamentals,
            risk_checks,
            strategy_results,
            current_price,
        )

        validated_categories = set(
            score_report.get("scores", {}).keys()
        )

        present = [
            category
            for category in self.CATEGORIES
            if category in validated_categories
        ]

        missing = [
            category
            for category in self.CATEGORIES
            if category not in present
        ]        

        return {
            "structure": structure,
            "poi": poi,
            "liquidity": liquidity,
            "entry_models": entry,
            "timeframe_alignment": alignment,
            "fundamentals": fundamentals,
            "trade_quality_risk": trade_quality_risk,

            "displacement": displacement,
            "fvg": fvg,

            "risk_checks": risk_checks,
            "category_scores": score_report,

            "strategy_analysis": strategy_results,

            "evidence_report": {
                "present_categories": present,
                "missing_categories": missing,
                "category_count": len(present),
                "required_category_count": 7,
                "complete": not missing,
            },
        }

    # =====================================================
    # MASTER SMC ENGINE
    # =====================================================

    async def _run_smc(
        self,
        symbol,
        market_data,
        current_price,
        fundamentals,
        risk_checks,
        evidence,
    ):

        engine = self.smc_engine

        if engine is None:

            return {
                "status": "SMC_ENGINE_UNAVAILABLE",
                "a_plus": False,
                "execution_authorized": False,
            }

        method = None

        for name in (
            "analyse",
            "analyze",
            "evaluate",
            "evaluate_setup",
        ):

            candidate = getattr(
                engine,
                name,
                None,
            )

            if callable(candidate):
                method = candidate
                break

        if method is None:

            return {
                "status": "SMC_METHOD_UNAVAILABLE",
                "a_plus": False,
                "execution_authorized": False,
            }

        market_payload = dict(market_data)

        market_payload["symbol"] = symbol
        market_payload["current_price"] = current_price

        market_payload["smc_analysis_evidence"] = evidence

        kwargs = {
            "symbol": symbol,
            "market_data": market_payload,
            "current_price": current_price,
            "entry_evidence": evidence["entry_models"],
            "poi_evidence": evidence["poi"],
            "displacement_evidence": evidence["displacement"],
            "fvg_evidence": evidence["fvg"],
            "liquidity_evidence": evidence["liquidity"],
            "structure_evidence": evidence["structure"],
            "timeframe_alignment": evidence["timeframe_alignment"],
            "trade_quality_risk": evidence["trade_quality_risk"],
            "risk_checks": risk_checks,
            "category_scores": evidence["category_scores"].get(
                "scores", {}
            ),
            "strategy_pathways": evidence["category_scores"].get(
                "strategy_pathways", {}
            ),
            "fundamentals": fundamentals,
        }

        filtered_kwargs = self._filter_kwargs(
            method,
            kwargs,
        )

        try:

            result = await self._invoke(
                method,
                **filtered_kwargs,
            )

        except TypeError:

            # Compatibility with positional market-data interfaces.
            result = await self._invoke(
                method,
                market_payload,
            )

        if not isinstance(result, dict):

            result = {
                "status": "INVALID_SMC_RESULT",
                "raw_result": str(result),
            }

        result.setdefault("symbol", symbol)

        result["scanner_version"] = self.VERSION

        result["scanner_category_scores"] = (
            evidence["category_scores"]
        )

        result["scanner_evidence_report"] = (
            evidence["evidence_report"]
        )

        result["scanner_evidence"] = evidence

        return result

    # =====================================================
    # SCAN ONE INSTRUMENT
    # =====================================================

    async def scan_instrument(self, symbol):

        if symbol not in self.INSTRUMENTS:

            raise ValueError(
                "Instrument is not approved for V1: "
                + str(symbol)
            )

        started = time.time()

        state = self.instrument_states[symbol]

        state["status"] = "SCANNING"
        state["last_error"] = None
        state["last_scan"] = self._now()

        try:

            current_price = await self._get_live_price(
                symbol
            )

            market_data = await self._collect_market_data(
                symbol
            )

            missing_tf = [
                timeframe
                for timeframe in self.TIMEFRAMES
                if len(
                    self._list(
                        self._dict(
                            market_data.get(timeframe)
                        ).get("candles")
                    )
                ) < 50
            ]

            if missing_tf:

                result = {
                    "symbol": symbol,
                    "status": "INCOMPLETE_MARKET_DATA",
                    "missing_timeframes": missing_tf,
                    "current_price": current_price,
                    "market_data": market_data,
                    "a_plus": False,
                    "execution_authorized": False,
                    "timestamp": self._now(),
                }

                state.update({
                    "status": result["status"],
                    "setup_found": False,
                    "execution_authorized": False,
                })

                return result
            # ORB is an independent pathway: fixed M5 opening range, M1
            # body-close breakout, M1 range-boundary retest, central ORB
            # authorization and the shared Exness demo executor.
            market_data["orb_analysis"] = {
                "opening_ranges": {},
                "breakouts": {},
                "confirmations": {},
                "retests": {},
                "execution": {},
                "status": "SCANNING",
            }
            orb_now = datetime.now(timezone.utc)
            m5_candles = self._list(self._dict(market_data.get("M5")).get("candles"))
            m1_candles = self._list(self._dict(market_data.get("M1")).get("candles"))
            orb_quote = await self._get_live_quote(symbol)

            # First capture only the exact completed M5 candle at each
            # configured session opening. Existing ranges are never changed.
            for orb_session in self.ORB_SESSIONS:
                try:
                    session_window = self.orb_strategy_engine.get_session_status(orb_session, now=orb_now)
                    if not isinstance(session_window, dict):
                        continue
                    opening_time = session_window.get("opening_time")
                    closing_time = session_window.get("closing_time")
                    if not isinstance(opening_time, datetime) or not isinstance(closing_time, datetime):
                        continue
                    if opening_time.tzinfo is None or closing_time.tzinfo is None or orb_now < closing_time:
                        continue
                    if orb_now > opening_time + timedelta(minutes=self.ORB_WINDOW_MINUTES):
                        continue
                    existing_range = self.orb_strategy_engine.get_opening_range(orb_session, symbol)
                    if existing_range:
                        old_start = existing_range.get("start_time")
                        if isinstance(old_start, str):
                            try:
                                old_start = datetime.fromisoformat(old_start.replace("Z", "+00:00"))
                            except ValueError:
                                old_start = None
                        if old_start != opening_time:
                            # Session state is scoped to the actual local-date
                            # opening timestamp; clear yesterday's state only
                            # when today's new M5 opening candle is complete.
                            self.orb_strategy_engine.reset_session(orb_session, symbol)
                            self._orb_execution_states.pop((orb_session, symbol), None)
                            self._orb_authorizations.pop((orb_session, symbol), None)
                            self._orb_logged_events = {
                                item for item in self._orb_logged_events
                                if not (isinstance(item, tuple) and item and item[0] == (orb_session, symbol))
                            }
                            existing_range = None
                    if existing_range:
                        market_data["orb_analysis"]["opening_ranges"][orb_session] = existing_range
                        self._log_orb_once(
                            (orb_session, symbol), "SESSION_ACTIVE",
                            "%s | ORB SESSION ACTIVE | Session=%s | Timezone=%s",
                            symbol, orb_session, session_window.get("timezone"),
                        )
                        continue
                    opening_candle = None
                    for raw in m5_candles:
                        if not isinstance(raw, dict):
                            continue
                        stamp = self._orb_candle_time(raw.get("time", raw.get("timestamp")))
                        if isinstance(stamp, datetime) and stamp == opening_time:
                            opening_candle = {**raw, "timestamp": stamp}
                            break
                    if opening_candle is None:
                        continue
                    captured = self.orb_strategy_engine.capture_opening_range(
                        session=orb_session, symbol=symbol, m5_candle=opening_candle, now=orb_now
                    )
                    if captured.get("success") is True:
                        market_data["orb_analysis"]["opening_ranges"][orb_session] = captured
                        self._log_orb_once(
                            (orb_session, symbol), "SESSION_ACTIVE",
                            "%s | ORB SESSION ACTIVE | Session=%s | Timezone=%s",
                            symbol, orb_session, session_window.get("timezone"),
                        )
                        logger.info(
                            "%s | ORB RANGE ESTABLISHED | Session=%s | High=%s | Low=%s",
                            symbol, orb_session, captured["opening_range"]["high"], captured["opening_range"]["low"],
                        )
                except Exception as orb_exc:
                    logger.exception("%s | ORB opening-range check failed | Session=%s | %s", symbol, orb_session, orb_exc)

            # The latest safely completed M1 candle is [-2]; the forming
            # candle [-1] is never used for breakout or retest confirmation.
            if len(m1_candles) >= 2:
                raw_m1 = m1_candles[-2]
                raw_m1_prev = m1_candles[-3] if len(m1_candles) >= 3 else None
                stamp = self._orb_candle_time(raw_m1.get("time", raw_m1.get("timestamp"))) if isinstance(raw_m1, dict) else None
                if isinstance(stamp, datetime) and isinstance(raw_m1, dict):
                    completed_m1 = {**raw_m1, "timestamp": stamp}
                    for orb_session in self.ORB_SESSIONS:
                        try:
                            opening_range = self.orb_strategy_engine.get_opening_range(orb_session, symbol)
                            if not isinstance(opening_range, dict):
                                continue
                            range_start = opening_range.get("start_time")
                            if isinstance(range_start, datetime) and orb_now > range_start + timedelta(minutes=self.ORB_WINDOW_MINUTES):
                                continue
                            range_high = self._number(opening_range.get("high", opening_range.get("opening_high")))
                            range_low = self._number(opening_range.get("low", opening_range.get("opening_low")))
                            if range_high is None or range_low is None or range_high <= range_low:
                                continue

                            # Full ORB analysis lives in the strategy engine. The scanner only
                            # passes the completed candles and acts on the result.
                            retest_result = self.orb_strategy_engine.analyse_orb(
                                session=orb_session,
                                symbol=symbol,
                                m1_candles=m1_candles[:-1],
                                h1_candles=self._list(self._dict(market_data.get("H1")).get("candles")),
                                m5_candles=self._list(self._dict(market_data.get("M5")).get("candles")),
                                spread=float(orb_quote.get("spread", 0.0)) if isinstance(orb_quote, dict) else 0.0,
                            )
                            market_data["orb_analysis"]["retests"][orb_session] = retest_result
                            candidate = retest_result.get("candidate") if retest_result.get("success") is True else None

                            if isinstance(candidate, dict):
                                # Not submitted here. Candidates from every instrument are
                                # collected, ranked and submitted once the scan is done.
                                self._orb_candidate_queue.append({
                                    "session": orb_session,
                                    "symbol": symbol,
                                    "candidate": candidate,
                                    "quote": orb_quote,
                                    "market_data": market_data,
                                })
                        except Exception as orb_exc:
                            logger.exception("%s | ORB lifecycle failed | Session=%s | %s", symbol, orb_session, orb_exc)
                            market_data["orb_analysis"]["execution"][orb_session] = {
                                "status": "ERROR", "error": str(orb_exc),
                            }
            try:
                stage_parts = []
                for orb_session in self.ORB_SESSIONS:
                    stage_parts.append(
                        "%s: %s" % (orb_session, self._orb_stage_message(orb_session, symbol))
                    )
                logger.info("%s | ORB STATUS | %s", symbol, " | ".join(stage_parts))
            except Exception:
                logger.exception("%s | ORB STATUS FAILED - status line not written", symbol)
            try:
                from trade_management import trade_manager as orb_trade_manager
                await orb_trade_manager.apply_orb_monitor(symbol, m1_candles[:-1])
            except Exception:
                logger.exception("%s | ORB trade monitor failed", symbol)
            try:
                # Learning: follow every signal to its target or stop, taken or not.
                self.orb_strategy_engine.update_paper_trades(symbol, m1_candles[:-1])
            except Exception:
                logger.exception("%s | ORB paper tracking failed", symbol)
            market_data["orb_analysis"]["status"] = "CHECKED"

            # Run both strategies before preparing SMC evidence.
            strategy_results = await self._run_strategies(
                market_data,
                symbol,
            )

            market_data["strategy_analysis"] = (
                strategy_results
            )

            fundamentals = await self._collect_fundamentals(
                symbol,
                market_data,
                current_price,
            )

            risk_checks = await self._collect_risk_checks(
                symbol,
                market_data,
                current_price,
            )

            try:
                risk_checks["by_pathway"] = await self._collect_pathway_risk(
                    symbol,
                    market_data,
                    current_price,
                    strategy_results,
                )
            except Exception:
                logger.exception(
                    "%s | Pathway risk check failed",
                    symbol,
                )

            evidence = self._build_evidence_package(
                market_data,
                current_price,
                fundamentals,
                risk_checks,
                strategy_results,
            )

            report = evidence["category_scores"]
            evidence_report = evidence["evidence_report"]

            logger.info(
                "%s | SMC evidence prepared | "
                "Evidence=%s/7 | Scores=%s/7 | "
                "Missing scores=%s",
                symbol,
                evidence_report["category_count"],
                report["category_count"],
                report["missing_categories"],
            )

            # Per-pathway breakdown: pro-trend and counter-trend are logged
            # separately and never blended into one score.
            try:
                pathways = self._dict(report.get("strategy_pathways"))
                for kind in ("pro_trend", "counter_trend"):
                    pathway = self._dict(pathways.get(kind))
                    pscores = self._dict(pathway.get("scores"))
                    pmissing = [c for c in self.CATEGORIES if c not in pscores]
                    logger.info(
                        "%s | SMC %s | Status=%s | Categories scored=%s/%s | Scores=%s | Missing=%s | Why=%s",
                        symbol,
                        kind.upper(),
                        pathway.get("status", "ANALYZED"),
                        len([c for c in self.CATEGORIES if c in pscores]),
                        len(self.CATEGORIES),
                        {k: pscores[k] for k in pscores},
                        pmissing,
                        self._pathway_wait_reason(
                            kind,
                            self._dict(
                                self._dict(strategy_results.get(kind)).get("result")
                            ),
                        ),
                    )
            except Exception:
                logger.debug("SMC pathway logging failed | %s", symbol, exc_info=True)

            logger.info(
                "%s | Strategy availability | Pro=%s | Counter=%s",
                symbol,
                strategy_results["pro_trend"].get("available"),
                strategy_results["counter_trend"].get("available"),
            )

            smc_result = await self._run_smc(
                symbol,
                market_data,
                current_price,
                fundamentals,
                risk_checks,
                evidence,
            )

            status = str(
                smc_result.get(
                    "status",
                    "UNKNOWN",
                )
            ).upper()

            a_plus = (
                status == "A_PLUS_SETUP"
                and smc_result.get("a_plus") is True
            )

            authorization = (
                smc_result.get(
                    "execution_authorized",
                    smc_result.get(
                        "trade_authorized",
                        False,
                    ),
                )
                is True
            )

            # Do not treat strategy readiness as SMC authorization.
            if not authorization:
                a_plus = False

            # New SMC entries only inside the trading hours. Analysis and
            # learning keep running outside them.
            if not self._within_trading_hours():
                a_plus = False
                authorization = False
                if status == "A_PLUS_SETUP":
                    status = "OUTSIDE_TRADING_HOURS"

            result = {
                "symbol": symbol,
                "status": status,
                "timestamp": self._now(),
                "scan_duration": round(
                    time.time() - started,
                    3,
                ),
                "current_price": current_price,
                "market_data": market_data,
                "strategy_analysis": strategy_results,
                "fundamentals": fundamentals,
                "risk_checks": risk_checks,
                "evidence": evidence,
                "category_scores": report["scores"],
                "category_score_report": report,
                "evidence_report": evidence_report,
                "smc_result": smc_result,
                "a_plus": a_plus,
                "setup_found": a_plus,
                "execution_authorized": authorization,
            }

            state.update({
                "status": status,
                "last_scan": result["timestamp"],
                "last_price": current_price,
                "setup_found": a_plus,
                "setup_direction": smc_result.get(
                    "direction"
                ),
                "setup_type": smc_result.get(
                    "pathway",
                    smc_result.get("setup_type"),
                ),
                "a_plus_score": smc_result.get(
                    "score",
                    smc_result.get("a_plus_score", 0),
                ),
                "category_scores": report["scores"],
                "evidence_complete": evidence_report[
                    "complete"
                ],
                "execution_authorized": authorization,
                "pro_trend_status": strategy_results[
                    "pro_trend"
                ].get("status"),
                "counter_trend_status": strategy_results[
                    "counter_trend"
                ].get("status"),
                "last_error": None,
            })

            if a_plus:

                logger.info(
                    "%s | A+ SETUP | Direction=%s | "
                    "Score=%s | Authorized=%s",
                    symbol,
                    smc_result.get("direction"),
                    smc_result.get("score"),
                    authorization,
                )

            else:

                logger.info(
                    "%s | Status=%s | "
                    "Pro=%s | Counter=%s | No authorized A+ setup",
                    symbol,
                    status,
                    strategy_results["pro_trend"].get("status"),
                    strategy_results["counter_trend"].get("status"),
                )

            return result

        except Exception as exc:

            self.error_count += 1

            logger.exception(
                "%s | Instrument scan failed",
                symbol,
            )

            state.update({
                "status": "SCAN_ERROR",
                "last_error": str(exc),
                "last_scan": self._now(),
                "setup_found": False,
                "execution_authorized": False,
            })

            return {
                "symbol": symbol,
                "status": "SCAN_ERROR",
                "error": str(exc),
                "timestamp": self._now(),
                "a_plus": False,
                "execution_authorized": False,
            }

    # =====================================================
    # SCAN ALL INSTRUMENTS
    # =====================================================

    async def _flush_orb_candidates(self):
        """Step 11. Rank this scan's ORB candidates and submit only as many as there
        are risk slots left: more confirmed steps first, then the nearest liquidity."""
        queue = self._orb_candidate_queue
        self._orb_candidate_queue = []
        if not queue:
            return

        from orb_strategy_engine_authorized import orb_pick_setups
        from trade_management import trade_manager as orb_trade_manager

        now = datetime.now(timezone.utc)
        fresh = []
        for item in queue:
            created = item["candidate"].get("created_at")
            age = (now - created).total_seconds() if isinstance(created, datetime) else None
            if age is None or age > 180:
                # The entry is the close of the reaction candle. An old signal is not entered late.
                logger.info(
                    "%s | ORB signal stale, not entered | Session=%s | Age=%ss | Limit=180s",
                    item["symbol"], item["session"], "unknown" if age is None else int(age),
                )
                item["market_data"]["orb_analysis"]["execution"][item["session"]] = {
                    "status": "ORB_SIGNAL_STALE_NOT_SUBMITTED",
                }
                self.orb_strategy_engine.paper_mark(
                    item["session"], item["symbol"], item["candidate"].get("direction"), False, "SIGNAL_STALE")
                continue
            fresh.append(item)
        if not fresh:
            return

        try:
            max_at_risk = max(1, int(float(settings.MAX_DAILY_LOSS_PERCENT) // 1.0))
        except Exception:
            max_at_risk = 2
        slots = orb_trade_manager.risk_slots_left(max_trades_at_risk=max_at_risk)

        setups = [
            {
                "item": item,
                "steps": int(item["candidate"].get("confirmed_steps", 0)),
                "target_distance": float(item["candidate"].get("target_distance", float("inf"))),
                "memory": float(item["candidate"].get("memory_expectancy") or 0.0),
            }
            for item in fresh
        ]
        chosen = orb_pick_setups(setups, slots)
        chosen_ids = {id(s["item"]) for s in chosen}

        logger.info(
            "ORB ranking | Candidates=%s | Risk slots left=%s | Submitting=%s",
            len(fresh), slots, len(chosen),
        )
        for setup in sorted(setups, key=lambda s: (-s["steps"], s["target_distance"])):
            item = setup["item"]
            if id(item) in chosen_ids:
                cand = item["candidate"]
                logger.info(
                    "%s | ORB candidate | Session=%s | %s | Zone=%s | Entry=%s | SL=%s | TP=%s | Steps=%s",
                    item["symbol"], item["session"], cand.get("direction"), cand.get("zone_type"),
                    cand.get("entry_price"), cand.get("stop_loss"), cand.get("take_profit"),
                    cand.get("confirmed_steps"),
                )
                executed = await self._process_orb_candidate(
                    item["session"], item["symbol"], item["candidate"], item["quote"]
                )
                item["market_data"]["orb_analysis"]["execution"][item["session"]] = executed
                status = str(executed.get("status", "")).upper() if isinstance(executed, dict) else ""
                self.orb_strategy_engine.paper_mark(
                    item["session"], item["symbol"], item["candidate"].get("direction"),
                    status in ("SUBMITTED", "PENDING", "CONFIRMED"), status or "NO_RESULT")
            else:
                logger.info(
                    "%s | ORB candidate not submitted | Steps=%s | No risk slot or lower rank",
                    item["symbol"], setup["steps"],
                )
                item["market_data"]["orb_analysis"]["execution"][item["session"]] = {
                    "status": "ORB_RANKED_OUT_NO_RISK_SLOT",
                }
                self.orb_strategy_engine.paper_mark(
                    item["session"], item["symbol"], item["candidate"].get("direction"), False,
                    "RANKED_OUT_NO_RISK_SLOT")

    async def scan_all(self):

        started = time.time()

        results = {}

        logger.info(
            "Full scan started | Instruments=%s",
            len(self.INSTRUMENTS),
        )

        # Sequential instrument scanning is retained for
        # resource protection on the phone host.
        for symbol in self.INSTRUMENTS:

            if self._stop_event.is_set():
                break

            results[symbol] = await self.scan_instrument(
                symbol
            )

        await self._flush_orb_candidates()

        duration = round(
            time.time() - started,
            3,
        )

        self.last_scan_time = self._now()
        self.last_scan_results = results
        self.scan_count += 1

        logger.info(
            "Full scan completed | Instruments=%s | Duration=%.2fs",
            len(results),
            duration,
        )

        return results

    # =====================================================
    # CONTINUOUS SCANNER
    # =====================================================

    async def run(self):

        self.running = True
        self._stop_event.clear()

        logger.info(
            "Market Scanner V%s started | Interval=%ss",
            self.VERSION,
            self.scan_interval,
        )

        try:

            while (
                self.running
                and not self._stop_event.is_set()
            ):

                cycle_started = time.time()

                await self.scan_all()

                elapsed = time.time() - cycle_started

                wait_time = max(
                    0,
                    self.scan_interval - elapsed,
                )

                if self._stop_event.is_set():
                    break

                await asyncio.sleep(wait_time)

        except asyncio.CancelledError:

            logger.info(
                "Market Scanner cancelled"
            )

            raise

        except Exception:

            logger.exception(
                "Scanner loop failure"
            )

        finally:

            self.running = False

            logger.info(
                "Market Scanner stopped"
            )

    def stop(self):

        self.running = False
        self._stop_event.set()

        logger.info(
            "Market Scanner stop requested"
        )

    # =====================================================
    # STATUS
    # =====================================================

    def get_status(self):

        with self._lock:

            return {
                "version": self.VERSION,
                "running": self.running,
                "scan_interval": self.scan_interval,
                "instruments": list(self.INSTRUMENTS),
                "timeframes": list(self.TIMEFRAMES),
                "last_scan_time": self.last_scan_time,
                "scan_count": self.scan_count,
                "error_count": self.error_count,
                "strategy_engines": {
                    "pro_trend_available": (
                        self.pro_trend_engine is not None
                    ),
                    "counter_trend_available": (
                        self.counter_trend_engine is not None
                    ),
                },
                "instrument_states": self.instrument_states,
            }

    def get_last_scan_results(self):

        with self._lock:
            return self.last_scan_results


# =========================================================
# SHARED INSTANCE
# =========================================================

market_scanner = MarketScanner()
scanner = market_scanner
