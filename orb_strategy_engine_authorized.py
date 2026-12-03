
"""
VROTEX BOT V1 - ORB STRATEGY ENGINE
File: orb_strategy_engine.py

Main coordinator for the independent ORB strategy.

Workflow:
1. Detect the configured trading session.
2. Capture that session's first completed M5 opening candle.
3. Detect a completed M1 candle close beyond the opening-range high or low.
4. Wait for price to retest the broken opening-range boundary.
5. Generate a limit or rejection/confirmation entry candidate.
6. Pass candidates to central authorization and shared risk systems.

Entry zones are order blocks and fair value gaps inside the opening range.
The entry needs an engulfing or rejection candle inside the zone. No SMC
or M1 CHoCH/BOS gate is used.

This module does NOT execute orders or bypass
the central Vrotex authorization and risk controls.
"""

from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from orb_config import (
    ORB_ENABLED,
    ORB_SYMBOLS,
)

from orb_session_engine import ORBSessionEngine
from orb_analysis_engine import ORBAnalysisEngine
from orb_entry_engine import ORBEntryEngine
from central_authorization_engine import (
    CentralAuthorizationEngine,
    central_authorization_engine as default_central_authorization_engine,
)
from orb_risk_integration import (
    ORBSharedRiskGate,
    orb_shared_risk_gate as default_orb_shared_risk_gate,
)



# ============================================================
# ORB STRATEGY ANALYSIS (single source of truth)
# Breakout -> zone (OB/FVG inside range) -> retest -> reaction
# -> entry -> stop beyond zone -> target (nearest liquidity >= 1:3,
# else 1:3). Pure functions; the engine stores the results.
#
# Defaults for the two rules that were open:
#   ORB_TREND_EXIT_CANCELS_SETUP = True
#   ORB_ORDER_BLOCK_RULE = "OPPOSITE_COLOUR"
# ============================================================

# ============================================================
# ORB STRATEGY - FULL RULES
# These rules describe exactly what the code below does.
# ============================================================
#
# 1. OPENING RANGE
#    The opening range is the first completed 5-minute candle of the
#    session. Its high is the range top and its low is the range
#    bottom. The range must be captured within the first hour of the
#    session. The range is used for all later steps of that session.
#
# 2. TREND CHECK (100 EMA, 1-minute)
#    The EMA 100 is calculated on completed 1-minute closes, using the
#    candles before the range as well as after it.
#    A breakout is only valid in the EMA direction:
#      - Bullish breakout: the EMA is below price.
#      - Bearish breakout: the EMA is above price.
#    Trend exit: on every completed 1-minute candle after the breakout,
#    and before the entry, a close back through the EMA against the
#    trade cancels the setup. This is the state TREND_LOST.
#
# 3. BREAKOUT
#    A breakout is two consecutive completed 1-minute candles that
#    both close beyond the range, in the EMA direction:
#      - Bullish: both closes above the range top.
#      - Bearish: both closes below the range bottom.
#    A wick through the range does not count. Only a fresh cross
#    counts: the completed 1-minute candle before the first of the two
#    candles must still be inside the range. Later candles of the same
#    move are not new breakouts.
#    The breakout time is the time of the first of the two candles.
#    If a breakout has no zone (step 4), the next breakout is checked.
#
# 4. ZONE (order block and fair value gap)
#    Both zones must lie entirely inside the opening range. A zone
#    that sticks out of the range is not used.
#
#    Order block:
#      - Search backwards from the candle before the breakout.
#      - The first candle that is opposite in colour to the breakout
#        move is the order block: a red candle for a bullish breakout,
#        a green candle for a bearish breakout.
#      - If that candle is inside the range, it is the order block.
#        If it is not inside the range, there is no order block.
#      - Only candles after the opening range are searched.
#
#    Fair value gap:
#      - A three-candle gap in the breakout move.
#      - Bullish: candle 3's low is above candle 1's high.
#        The gap runs from candle 1's high to candle 3's low.
#      - Bearish: candle 1's low is below candle 3's high.
#        The gap runs from candle 3's high to candle 1's low.
#      - The search covers the breakout candle, two candles before it
#        and two candles after it. The last gap found is used.
#
#    A breakout can have an order block, a fair value gap, both, or
#    neither. Both are kept. If neither exists, the breakout is
#    skipped and the next breakout is checked.
#
# 5. RETEST
#    The retest window is 60 minutes, counted from the breakout time.
#    The retest is the first completed 1-minute candle after the
#    breakout whose range overlaps a zone (its high is at or above the
#    zone low, and its low is at or below the zone high).
#    If no candle overlaps a zone within the 60 minutes, the setup
#    expires (WINDOW_EXPIRED).
#
# 6. REACTION CANDLE
#    The reaction candle is a completed 1-minute candle that:
#      a) overlaps a zone (it is inside or touches the zone), AND
#      b) closes in the trade direction (green for a buy, red for a sell), AND
#      c) is one of these two patterns:
#         - ENGULFING: the candle's body fully covers the body of the
#           previous completed candle, and that previous candle was
#           opposite in colour to the trade.
#         - REJECTION: the wick on the far side of the trade is at
#           least twice the candle's body. For a buy, the lower wick.
#           For a sell, the upper wick.
#    The reaction can come on the retest candle itself or on any later
#    candle, as long as the setup has not been cancelled or expired.
#    Every completed candle after the retest is checked, not just the
#    most recent one.
#
# 7. ENTRY
#    The entry price is the close of the reaction candle.
#    The trade is buy when the breakout is bullish, sell when bearish.
#    The order is sent right after that candle closes. A signal older
#    than 3 minutes is not entered late.
#
# 8. STOP
#    The stop sits just beyond the zone that the reaction candle
#    touched, on the far side from the trade, plus the spread:
#      - Buy: stop = zone low minus spread.
#      - Sell: stop = zone high plus spread.
#    If the zone is touched by both the order block and the fair value
#    gap, the order block is used for the stop.
#    If the stop is not on the correct side of the entry, no trade.
#
# 9. TARGET
#    Liquidity levels used as targets:
#      - Previous UTC day high and low (from H1 candles).
#      - Confirmed 5-minute swing highs and lows (from M5 candles).
#        A swing high is a candle whose high is the highest of itself
#        and two candles either side. A swing low is the same for lows.
#    For a buy: the target is the lowest level that is at least 1:3
#    above the entry, measured from the risk (entry minus stop).
#    For a sell: the target is the highest level that is at least 1:3
#    below the entry, measured from the risk (stop minus entry).
#    If no level qualifies, the target is 1:3 from entry.
#
# 10. TRADE MANAGEMENT
#    Management runs on completed 1-minute candles after the entry.
#    When price has moved halfway from the entry to the target, the
#    stop moves to the entry price (break-even).
#    After break-even, the stop trails behind each confirmed 1-minute
#    swing: a swing low for a buy, a swing high for a sell.
#    The stop only ever moves in the trade's favour, never back.
#    If price reaches the stop, the trade exits at the stop.
#    If price reaches the target, the trade exits at the target.
#
# 11. RISK AND LIMITS
#    Risk per trade is 1% of the account balance.
#    One trade per instrument per session. Each instrument has its
#    own session lock, so EURUSD, GBPUSD and BTCUSD do not block one
#    another.
#    Daily loss limit: 2% of the day's starting balance, across all
#    strategies (ORB and SMC). When reached, trading stops for the day.
#    Risk slots: each losing trade and each open trade uses one slot
#    (2 slots at a 2% daily limit and 1% risk per trade).
#    When fewer slots are left than setups found in the same scan, the
#    setup with more confirmed steps is taken. A
#    confirmed step is: the breakout (1), each zone found (order block
#    and fair value gap, up to 2), EMA alignment, the retest and the
#    reaction. Equal steps: the setup with the nearest liquidity
#    target wins.
#
# CENTRAL CHECK BEFORE ANY ORDER
#    Every candidate passes the central authorization gate, which
#    checks: the order side matches the direction, the zone is one of
#    the breakout's zones, the retest touches the zone within the
#    60-minute window, the entry comes after the retest, the stop and
#    target are on the correct sides, and the target is at least 1:3.
#    One approval per session and symbol.
# ============================================================

ORB_EMA_PERIOD = 100
ORB_RETEST_WINDOW = timedelta(minutes=60)
ORB_MIN_REWARD_RISK = 3.0
ORB_TREND_EXIT_CANCELS_SETUP = True
ORB_ORDER_BLOCK_RULE = "OPPOSITE_COLOUR"
ORB_BULLISH = "BULLISH"
ORB_BEARISH = "BEARISH"


def _orb_time(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value) / 1000.0 if float(value) > 1e11 else float(value)
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _orb_row(raw):
    if not isinstance(raw, dict):
        return None
    ts = _orb_time(raw.get("timestamp", raw.get("time")))
    if ts is None:
        return None
    try:
        row = {k: float(raw[k]) for k in ("open", "high", "low", "close")}
    except (KeyError, TypeError, ValueError):
        return None
    if (
        row["low"] <= 0
        or row["high"] < max(row["open"], row["close"], row["low"])
        or row["low"] > min(row["open"], row["close"], row["high"])
    ):
        return None
    return {**row, "timestamp": ts}


def _orb_rows(candles):
    rows = [r for r in (_orb_row(c) for c in (candles or [])) if r is not None]
    rows.sort(key=lambda r: r["timestamp"])
    return rows


def _orb_ema_series(closes, period=ORB_EMA_PERIOD):
    out = [None] * len(closes)
    if len(closes) < period:
        return out
    k = 2.0 / (period + 1)
    ema = sum(closes[:period]) / period
    out[period - 1] = ema
    for i in range(period, len(closes)):
        ema = closes[i] * k + ema * (1 - k)
        out[i] = ema
    return out


def _orb_bull(c):
    return c["close"] > c["open"]


def _orb_bear(c):
    return c["close"] < c["open"]


def _orb_inside(lo, hi, range_low, range_high):
    return hi > lo and lo >= range_low and hi <= range_high


def _orb_order_block(candles, bo_idx, direction, range_low, range_high):
    for i in range(bo_idx - 1, -1, -1):
        c = candles[i]
        if ORB_ORDER_BLOCK_RULE == "OPPOSITE_COLOUR":
            opposite = _orb_bear(c) if direction == ORB_BULLISH else _orb_bull(c)
            if opposite:
                if _orb_inside(c["low"], c["high"], range_low, range_high):
                    return {"type": "OB", "direction": direction, "low": c["low"], "high": c["high"], "validated": True}
                return None
    return None


def _orb_fvg(candles, bo_idx, direction, range_low, range_high):
    found = None
    for i in range(max(0, bo_idx - 2), min(len(candles) - 2, bo_idx + 3)):
        c1, c3 = candles[i], candles[i + 2]
        if direction == ORB_BULLISH and c3["low"] > c1["high"]:
            lo, hi = c1["high"], c3["low"]
        elif direction == ORB_BEARISH and c1["low"] > c3["high"]:
            lo, hi = c3["high"], c1["low"]
        else:
            continue
        if _orb_inside(lo, hi, range_low, range_high):
            found = {"type": "FVG", "direction": direction, "low": lo, "high": hi, "validated": True}
    return found


def _orb_reaction(c, prev, direction):
    bull = direction == ORB_BULLISH
    if bull and not _orb_bull(c):
        return False
    if not bull and not _orb_bear(c):
        return False
    if prev is not None:
        prev_opposite = _orb_bear(prev) if bull else _orb_bull(prev)
        if prev_opposite and min(c["open"], c["close"]) <= min(prev["open"], prev["close"]) \
                and max(c["open"], c["close"]) >= max(prev["open"], prev["close"]):
            return True
    body = abs(c["close"] - c["open"])
    if body <= 0:
        return False
    far = (min(c["open"], c["close"]) - c["low"]) if bull else (c["high"] - max(c["open"], c["close"]))
    return far >= 2 * body


def _orb_price_digits(history, cap=8):
    """Decimals the instrument quotes, read from the raw candle prices."""
    digits = 0
    for c in history[-200:]:
        for key in ("open", "high", "low", "close"):
            text = repr(float(c[key]))
            if "e" in text.lower() or "." not in text:
                continue
            digits = max(digits, len(text.split(".")[1].rstrip("0")))
    return min(digits, cap)


def _orb_round(value, digits, mode):
    """Round a price to the instrument's precision, so no float noise reaches the broker."""
    step = Decimal(1).scaleb(-digits)
    return float(Decimal(repr(float(value))).quantize(step, rounding=mode))


def _orb_target(entry, risk, direction, liquidity_levels):
    minimum = risk * ORB_MIN_REWARD_RISK
    if direction == ORB_BULLISH:
        qualified = [p for p in liquidity_levels if p - entry >= minimum]
        if qualified:
            return min(qualified), "OPPOSING_LIQUIDITY"
        return entry + minimum, "MINIMUM_1_TO_3"
    qualified = [p for p in liquidity_levels if entry - p >= minimum]
    if qualified:
        return max(qualified), "OPPOSING_LIQUIDITY"
    return entry - minimum, "MINIMUM_1_TO_3"


def _orb_previous_day_levels(h1_rows, breakout_time):
    when = _orb_time(breakout_time)
    if when is None or not h1_rows:
        return []
    today = when.astimezone(timezone.utc).date()
    earlier = [r for r in h1_rows if r["timestamp"].astimezone(timezone.utc).date() < today]
    if not earlier:
        return []
    day = max(r["timestamp"].astimezone(timezone.utc).date() for r in earlier)
    day_rows = [r for r in earlier if r["timestamp"].astimezone(timezone.utc).date() == day]
    return [max(r["high"] for r in day_rows), min(r["low"] for r in day_rows)]


def _orb_swing_levels(m5_rows, lookback=2):
    levels = []
    for i in range(lookback, len(m5_rows) - lookback):
        window = m5_rows[i - lookback:i + lookback + 1]
        mid = m5_rows[i]
        if mid["high"] == max(r["high"] for r in window):
            levels.append(mid["high"])
        if mid["low"] == min(r["low"] for r in window):
            levels.append(mid["low"])
    return levels


# ---- step 1, step 9 (session levels), step 11 (ranking) ----

ORB_SESSION_OPEN_UTC = {"ASIAN": (0, 0), "LONDON": (8, 0), "NEW_YORK": (14, 30)}
ORB_RANGE_WINDOW = timedelta(minutes=60)


def _orb_session_open(session, day_utc):
    hour, minute = ORB_SESSION_OPEN_UTC[session]
    return day_utc.replace(hour=hour, minute=minute, second=0, microsecond=0)


def orb_capture_opening_range(m5_candles, session, now_utc):
    """Step 1. First completed 5-minute candle at or after the session open.

    Returns {"high", "low", "start_time"} or None. Must be captured within
    the first hour (ORB_RANGE_WINDOW) of the session.
    """
    session = str(session).upper()
    open_at = _orb_session_open(session, now_utc.astimezone(timezone.utc))
    if now_utc > open_at + ORB_RANGE_WINDOW:
        return None
    rows = _orb_rows(m5_candles)
    for r in rows:
        if r["timestamp"] >= open_at:
            return {"high": r["high"], "low": r["low"], "start_time": r["timestamp"]}
    return None


def orb_previous_session_levels(m5_candles, session, now_utc):
    """Step 9 (extra targets). High and low of the previous session.

    Previous session = the window from the previous session's opening to this
    session's opening, using only opening times. Returns a list of prices.
    """
    session = str(session).upper()
    order = ["ASIAN", "LONDON", "NEW_YORK"]
    idx = order.index(session)
    today_open = _orb_session_open(session, now_utc.astimezone(timezone.utc))
    prev_name = order[idx - 1]
    prev_open = _orb_session_open(prev_name, today_open)
    if prev_open >= today_open:
        prev_open -= timedelta(days=1)
    rows = [r for r in _orb_rows(m5_candles) if prev_open <= r["timestamp"] < today_open]
    if not rows:
        return []
    return [max(r["high"] for r in rows), min(r["low"] for r in rows)]


def orb_confirmed_steps(zones, retested, reacted, ema_aligned):
    """Step 11 ranking: count of confirmed steps.

    Breakout (1) + one point for each zone found (order block, fair value
    gap) + EMA alignment + retest + reaction.
    """
    return 1 + len(zones) + (1 if ema_aligned else 0) + (1 if retested else 0) + (1 if reacted else 0)


def orb_rank_setups(setups):
    """Step 11. Order setups: more confirmed steps first, then nearest liquidity.

    Each setup: {"steps": int, "target_distance": float, ...}.
    """
    return sorted(setups, key=lambda s: (-s["steps"], s["target_distance"]))


def orb_pick_setups(setups, risk_slots_left):
    """Step 11. Take only as many setups as there are risk slots left."""
    if risk_slots_left <= 0:
        return []
    return orb_rank_setups(setups)[:risk_slots_left]


def _orb_run(history, range_high, range_low, range_end, spread, liquidity_levels):
    """Runs steps 3 to 9 over the completed candles. Returns a stage dict.

    Stages: WAITING_FOR_BREAKOUT, WAITING_FOR_ZONE, WAITING_FOR_RETEST,
    WAITING_FOR_REACTION, TREND_LOST, WINDOW_EXPIRED, SIGNAL.
    Every stage after a breakout also carries breakout_time, direction and zones.
    """
    closes = [c["close"] for c in history]
    ema_all = _orb_ema_series(closes)
    start = next((i for i, c in enumerate(history) if c["timestamp"] >= range_end), None)
    if start is None:
        return {"stage": "WAITING_FOR_BREAKOUT"}
    candles = history[start:]
    ema = ema_all[start:]

    breakouts = []
    for i in range(len(candles) - 1):
        a, b = candles[i], candles[i + 1]
        ea, eb = ema[i], ema[i + 1]
        if ea is None or eb is None:
            continue
        before = history[start + i - 1]["close"] if start + i - 1 >= 0 else None
        fresh_up = before is None or before <= range_high
        fresh_down = before is None or before >= range_low
        if fresh_up and a["close"] > range_high and b["close"] > range_high and a["close"] > ea and b["close"] > eb:
            breakouts.append((i, ORB_BULLISH))
        elif fresh_down and a["close"] < range_low and b["close"] < range_low and a["close"] < ea and b["close"] < eb:
            breakouts.append((i, ORB_BEARISH))
    if not breakouts:
        return {"stage": "WAITING_FOR_BREAKOUT"}

    last = {"stage": "WAITING_FOR_ZONE"}
    for bo_idx, direction in breakouts:
        bo_time = candles[bo_idx]["timestamp"]
        zones = []
        ob = _orb_order_block(candles, bo_idx, direction, range_low, range_high)
        if ob:
            zones.append(ob)
        fvg = _orb_fvg(candles, bo_idx, direction, range_low, range_high)
        if fvg:
            zones.append(fvg)
        if not zones:
            last = {"stage": "WAITING_FOR_ZONE"}
            continue

        deadline = bo_time + ORB_RETEST_WINDOW
        retested = False
        outcome = {"stage": "WAITING_FOR_RETEST"}
        for j in range(bo_idx + 1, len(candles)):
            c = candles[j]
            prev = candles[j - 1]
            if not retested and c["timestamp"] > deadline:
                outcome = {"stage": "WINDOW_EXPIRED"}
                break
            e = ema[j]
            if ORB_TREND_EXIT_CANCELS_SETUP and e is not None:
                if (direction == ORB_BULLISH and c["close"] < e) or (direction == ORB_BEARISH and c["close"] > e):
                    outcome = {"stage": "TREND_LOST"}
                    break
            touched = [z for z in zones if c["high"] >= z["low"] and c["low"] <= z["high"]]
            if not touched:
                continue
            retested = True
            if _orb_reaction(c, prev, direction):
                zone = touched[0]
                entry = c["close"]
                if direction == ORB_BULLISH:
                    stop = zone["low"] - spread
                    risk = entry - stop
                else:
                    stop = zone["high"] + spread
                    risk = stop - entry
                if risk <= 0:
                    outcome = {"stage": "INVALID_STOP"}
                    break
                target, source = _orb_target(entry, risk, direction, liquidity_levels)
                return {
                    "stage": "SIGNAL",
                    "direction": direction,
                    "breakout_time": bo_time,
                    "zones": zones,
                    "zone": zone,
                    "entry": entry,
                    "stop": stop,
                    "target": target,
                    "target_source": source,
                    "reaction_candle": c,
                    "entry_time": c["timestamp"],
                }
            outcome = {"stage": "WAITING_FOR_REACTION"}
        if outcome["stage"] in ("WAITING_FOR_RETEST", "WAITING_FOR_REACTION"):
            return {**outcome, "direction": direction, "breakout_time": bo_time, "zones": zones}
        last = {**outcome, "direction": direction, "breakout_time": bo_time, "zones": zones}
    return last


class ORBStrategyEngine:

    def __init__(
        self,
        session_engine=None,
        analysis_engine=None,
        entry_engine=None,
        authorization_engine=None,
        risk_gate=None,
    ):

        self.session_engine = (
            session_engine or ORBSessionEngine()
        )

        self.analysis_engine = (
            analysis_engine or ORBAnalysisEngine(
                self.session_engine
            )
        )

        self.entry_engine = (
            entry_engine or ORBEntryEngine()
        )

        self.authorization_engine = (
            authorization_engine
            if authorization_engine is not None
            else default_central_authorization_engine
        )

        self.risk_gate = (
            risk_gate
            if risk_gate is not None
            else default_orb_shared_risk_gate
        )

        self.detected_breakouts = {}
        self.confirmed_breakouts = {}

        self.strategy_status = {}


    # --------------------------------------------------------
    # TIME
    # --------------------------------------------------------

    @staticmethod
    def _utc_now():

        return datetime.now(timezone.utc)

    # --------------------------------------------------------
    # IDENTITY
    # --------------------------------------------------------

    @staticmethod
    def _key(session, symbol):

        return (
            str(session).upper(),
            str(symbol).upper(),
        )

    @staticmethod
    def _validate_symbol(symbol):

        return (
            str(symbol).upper() in ORB_SYMBOLS
        )

    # --------------------------------------------------------
    # STATUS
    # --------------------------------------------------------

    def _set_status(
        self,
        session,
        symbol,
        status,
        details=None,
    ):

        key = self._key(session, symbol)

        self.strategy_status[key] = {
            "strategy": "ORB",
            "session": key[0],
            "symbol": key[1],
            "status": status,
            "details": details or {},
            "updated_at": self._utc_now(),
        }

    def get_status(self, session, symbol):

        result = self.strategy_status.get(
            self._key(session, symbol)
        )

        return result.copy() if result else None

    # --------------------------------------------------------
    # SESSION
    # --------------------------------------------------------

    def get_session_status(
        self,
        session,
        now=None,
    ):

        if not ORB_ENABLED:
            return {
                "available": False,
                "reason": "ORB_DISABLED",
            }

        window = self.session_engine.get_session_window(
            str(session).upper(),
            now,
        )

        if window is None:
            return {
                "available": False,
                "reason": "SESSION_UNAVAILABLE",
            }

        return {
            "available": True,
            "session": window["session"],
            "timezone": window["timezone"],
            "opening_time": window["opening_time"],
            "closing_time": window["closing_time"],
            "status": window["status"],
        }

    # --------------------------------------------------------
    # CAPTURE M5 OPENING RANGE
    # --------------------------------------------------------

    def capture_opening_range(
        self,
        session,
        symbol,
        m5_candle,
        now=None,
    ):

        if not ORB_ENABLED:
            return {
                "success": False,
                "reason": "ORB_DISABLED",
            }

        session = str(session).upper()
        symbol = str(symbol).upper()

        if not self._validate_symbol(symbol):
            return {
                "success": False,
                "reason": "UNAPPROVED_SYMBOL",
            }

        result = self.analysis_engine.capture_opening_range(
            session_name=session,
            symbol=symbol,
            candle=m5_candle,
            now=now,
        )

        if not result.get("success"):

            self._set_status(
                session,
                symbol,
                result.get("reason", "RANGE_CAPTURE_FAILED"),
            )

            return result

        self._set_status(
            session,
            symbol,
            "OPENING_RANGE_CAPTURED",
            {
                "high": result["opening_range"]["high"],
                "low": result["opening_range"]["low"],
            },
        )

        return result

    # --------------------------------------------------------
    # BREAKOUT DETECTION
    # --------------------------------------------------------

    def analyse_orb(
        self,
        session,
        symbol,
        m1_candles,
        h1_candles=None,
        m5_candles=None,
        spread=0.0,
        now_utc=None,
    ):
        """Full ORB analysis (steps 3 to 10).

        Takes the completed candles every scan, so no candle is skipped.
        Stores the breakout (with its zones) and, on a valid reaction, the
        entry candidate in the stores the rest of the engine already reads.
        """
        if not ORB_ENABLED:
            return {"success": False, "reason": "ORB_DISABLED", "stage": "ORB_DISABLED"}

        session = str(session).upper()
        symbol = str(symbol).upper()
        key = self._key(session, symbol)

        now_utc = _orb_time(now_utc) or datetime.now(timezone.utc)
        # The range is the first 5M candle of the session. It stays valid for the
        # whole session, so the capture is anchored to the session open, not to now.
        session_open = _orb_session_open(session, now_utc.astimezone(timezone.utc))
        opening = orb_capture_opening_range(_orb_rows(m5_candles), session, session_open)
        if not isinstance(opening, dict):
            return {"success": False, "reason": "OPENING_RANGE_NOT_CAPTURED", "stage": "OPENING_RANGE_NOT_CAPTURED"}

        range_start = _orb_time(opening.get("start_time"))
        range_high = self._orb_number(opening.get("high"))
        range_low = self._orb_number(opening.get("low"))
        if range_start is None or range_high is None or range_low is None or range_high <= range_low:
            return {"success": False, "reason": "OPENING_RANGE_INVALID", "stage": "OPENING_RANGE_INVALID"}

        history = _orb_rows(m1_candles)
        liquidity = (
            _orb_previous_day_levels(_orb_rows(h1_candles), range_start)
            + _orb_swing_levels(_orb_rows(m5_candles))
            + orb_previous_session_levels(_orb_rows(m5_candles), session, now_utc)
        )

        result = _orb_run(
            history, range_high, range_low, range_start + timedelta(minutes=5),
            float(spread or 0.0), liquidity,
        )
        stage = result["stage"]

        if result.get("zones"):
            direction = result["direction"]
            breakout = {
                "symbol": symbol,
                "session": session,
                "direction": direction,
                "detected": True,
                "breakout_confirmed": True,
                "confirmation_method": "TWO_M1_CLOSES_BEYOND_RANGE_IN_EMA_DIRECTION",
                "detected_at": result["breakout_time"],
                "breakout_level": range_high if direction == ORB_BULLISH else range_low,
                "entry_zones": result["zones"],
            }
            self.detected_breakouts[key] = breakout.copy()
            self.confirmed_breakouts[key] = breakout.copy()

        self._set_status(session, symbol, stage, {"direction": result.get("direction")})

        if stage != "SIGNAL":
            return {"success": False, "reason": stage, "stage": stage}

        direction = result["direction"]
        rc = result["reaction_candle"]

        # Prices go to the broker as exact decimals. The stop is rounded outward and the
        # target is recomputed from the rounded entry and stop, so 1:3 still holds.
        digits = _orb_price_digits(history)
        bullish = direction == ORB_BULLISH
        entry_price = _orb_round(result["entry"], digits, ROUND_HALF_UP)
        stop_price = _orb_round(result["stop"], digits, ROUND_FLOOR if bullish else ROUND_CEILING)
        risk = (entry_price - stop_price) if bullish else (stop_price - entry_price)
        if risk <= 0:
            return {"success": False, "reason": "INVALID_STOP", "stage": "INVALID_STOP"}
        target_price, target_source = _orb_target(entry_price, risk, direction, liquidity)
        target_price = _orb_round(target_price, digits, ROUND_CEILING if bullish else ROUND_FLOOR)
        result = {**result, "entry": entry_price, "stop": stop_price,
                  "target": target_price, "target_source": target_source}

        candidate = {
            "strategy": "ORB",
            "session": session,
            "symbol": symbol,
            "direction": direction,
            "entry_model": "CONFIRMATION",
            "order_type": "BUY" if direction == ORB_BULLISH else "SELL",
            "zone_type": result["zone"]["type"],
            "zone_low": result["zone"]["low"],
            "zone_high": result["zone"]["high"],
            "entry_price": result["entry"],
            "stop_loss": result["stop"],
            "take_profit": result["target"],
            "target_type": result["target_source"],
            "retest_candle": {
                "timestamp": rc["timestamp"],
                "open": rc["open"],
                "high": rc["high"],
                "low": rc["low"],
                "close": rc["close"],
            },
            "created_at": result["entry_time"],
            "success": True,
            "candidate_source": "ORB_STRATEGY_ENGINE",
            "confirmed_steps": orb_confirmed_steps(result["zones"], True, True, True),
            "target_distance": abs(result["target"] - result["entry"]),
        }
        self.entry_engine.completed_candidates[(session, symbol, direction)] = candidate.copy()
        self._set_status(session, symbol, "ENTRY_CANDIDATE_READY", {"direction": direction})

        return {
            "success": True,
            "reason": "ENTRY_CANDIDATE_REQUIRES_CENTRAL_AUTHORIZATION",
            "stage": "SIGNAL",
            "candidate": candidate,
            "execution_authorized": False,
        }

    @staticmethod
    def _orb_number(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number == number and abs(number) != float("inf") else None

    def get_opening_range(self, session, symbol):

        return self.analysis_engine.get_opening_range(
            str(session).upper(),
            str(symbol).upper(),
        )

    def get_breakout(self, session, symbol):

        result = self.confirmed_breakouts.get(
            self._key(session, symbol)
        )

        return result.copy() if result else None

    def get_detected_breakout(self, session, symbol):

        result = self.detected_breakouts.get(
            self._key(session, symbol)
        )

        return result.copy() if result else None

    def get_entry_candidate(
        self,
        session,
        symbol,
        direction,
    ):

        return self.entry_engine.get_candidate(
            str(session).upper(),
            str(symbol).upper(),
            str(direction).upper(),
        )

    # --------------------------------------------------------
    # CENTRAL AUTHORIZATION - ORB-OWNED ROUTE
    # --------------------------------------------------------

    def authorize_entry_candidate(self, session, symbol, direction):
        """Submit this ORB candidate to the central ORB authorization route.

        This method uses only ORB's confirmed breakout, selected opening
        range, and ORB entry candidate. It does not call or inspect Master SMC,
        ProTrend, or CounterTrend authorization results. Shared risk approval
        remains a separate downstream step.
        """
        session = str(session).upper()
        symbol = str(symbol).upper()
        direction = str(direction).upper()

        candidate = self.get_entry_candidate(
            session, symbol, direction
        )
        if not isinstance(candidate, dict):
            return {
                "success": False,
                "strategy": "ORB",
                "strategy_authorized": False,
                "execution_authorized": False,
                "reason": "ORB_ENTRY_CANDIDATE_NOT_FOUND",
            }

        breakout = self.get_breakout(session, symbol)
        if not isinstance(breakout, dict):
            return {
                "success": False,
                "strategy": "ORB",
                "strategy_authorized": False,
                "execution_authorized": False,
                "reason": "ORB_CONFIRMED_BREAKOUT_NOT_FOUND",
            }

        opening_range = self.get_opening_range(session, symbol)
        result = self.authorization_engine.authorize_orb_candidate(
            candidate=candidate,
            breakout=breakout,
            opening_range=opening_range,
        )

        if result.get("strategy_authorized") is True:
            self._set_status(
                session,
                symbol,
                "ORB_STRATEGY_AUTHORIZED_PENDING_SHARED_RISK",
                {
                    "direction": direction,
                    "authorization_status": result.get("authorization_status"),
                    "reason": result.get("reason"),
                },
            )
        else:
            self._set_status(
                session,
                symbol,
                result.get("reason", "ORB_CENTRAL_AUTHORIZATION_REJECTED"),
            )

        return result

    # --------------------------------------------------------
    # SHARED RISK - ORB ROUTE
    # --------------------------------------------------------

    def authorize_and_check_risk(
        self,
        session,
        symbol,
        direction,
        risk_snapshot,
        *,
        loss_per_lot_at_stop=None,
    ):
        """Run ORB strategy authorization, then the shared Vrotex risk gate.

        This method never places an order. It requires a fresh ORB candidate,
        the ORB-owned central authorization route, and a live RiskSnapshot
        supplied by the account/runtime layer.
        """
        authorization = self.authorize_entry_candidate(
            session, symbol, direction
        )
        if authorization.get("strategy_authorized") is not True:
            return {
                **authorization,
                "risk_approved": False,
                "execution_authorized": False,
                "risk_reason": "ORB_STRATEGY_AUTHORIZATION_NOT_GRANTED",
            }

        risk_result = self.risk_gate.evaluate_authorized_candidate(
            authorization,
            risk_snapshot,
            loss_per_lot_at_stop=loss_per_lot_at_stop,
        )
        return {
            **authorization,
            "risk": risk_result,
            "risk_approved": risk_result.get("risk_approved") is True,
            "execution_authorized": False,
            "reason": risk_result.get("reason", authorization.get("reason")),
        }

    # --------------------------------------------------------
    # RESET
    # --------------------------------------------------------

    def reset_session(self, session, symbol):

        session = str(session).upper()
        symbol = str(symbol).upper()

        key = self._key(session, symbol)

        self.detected_breakouts.pop(key, None)
        self.confirmed_breakouts.pop(key, None)
        self.strategy_status.pop(key, None)

        self.analysis_engine.reset_session(
            session,
            symbol,
        )

        self.entry_engine.reset_session(
            session,
            symbol,
        )
