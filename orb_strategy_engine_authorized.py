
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

import json
import logging
import os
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
#   ORB_ORDER_BLOCK_RULE = "EXTREME_PIVOT"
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
#    It sets the direction of a breakout: the two confirmation closes
#    must be above the EMA for a bullish breakout and below it for a
#    bearish one.
#    Cancelling a setup before entry (ORB_TREND_EXIT_MODE):
#      - ZONE_INVALIDATION (default): the setup is cancelled when a
#        completed candle closes beyond the far edge of the zone, so
#        the zone has failed (SETUP_INVALIDATED).
#      - EMA_CROSS: the setup is cancelled when a close goes back
#        through the EMA (TREND_LOST). After a big displacement the
#        retest into the zone has to cross the lagging EMA, so this
#        mode cancels good setups. It is kept as a switch.
#    Whether the EMA was crossed before the entry is recorded on every
#    setup, so the bot can learn whether such setups win or lose.
#
# 3. BREAKOUT (a real displacement)
#    A breakout starts with two consecutive completed 1-minute candles
#    that both close beyond the range, in the EMA direction (above
#    the EMA for a bullish breakout, below it for a bearish one). A
#    wick through the range does not count.
#    The run then continues for as long as candles keep closing beyond
#    the range edge. Price often hugs the EMA during a displacement, so
#    one close under the EMA does not cut the move short. The EMA
#    confirms the direction. It does not have to confirm every candle.
#    The displacement must be real:
#      - Its wick reaches the Fibonacci -0.70 extension of the range.
#        The range height is 100%. Bullish: range top + 70% of the
#        range height. Bearish: range bottom - 70% of the range height.
#        A move that stops short is a minor breakout and is ignored.
#      - It leaves at least one fair value gap
#        (ORB_REQUIRE_FVG_ON_BREAKOUT). A displacement with no gap is
#        recorded as NO_FVG. The journal also records whether an order
#        block was present, so the miss can be reviewed.
#    A run is one breakout, however long it continues. If price goes
#    back inside the range and breaks out again, that is a new breakout.
#    The breakout time is the time of the first candle of the run.
#    If a breakout has no zone (step 4), the next breakout is checked.
#    Fakeout and flip: if an opposite breakout (a real displacement of
#    its own) arrives before the first one has produced an entry, the
#    first is a fakeout (FAKEOUT_REVERSED) and the bot works the new
#    breakout. Even when the first attempt never qualified (a minor
#    breakout, or no gap), it is recorded as a failed attempt, and the
#    reversal is recorded as coming after it. A new breakout in the same
#    direction before an entry replaces the earlier one (SUPERSEDED).
#
# 4. ZONE (order block and fair value gap)
#    A zone may extend outside the opening range, but it must overlap
#    the range. A zone entirely outside the range is not used.
#
#    Order block (the extreme pivot candle, the demand or supply zone):
#      - Look at the candles after the opening range, up to and
#        including the first candle of the breakout. The pivot is the
#        candle with the lowest low (bullish breakout) or the highest
#        high (bearish breakout). If several share the extreme, the
#        latest one is the pivot.
#      - The order block is the opposite-coloured candle at the pivot:
#        red for a bullish breakout, green for a bearish one. If the
#        pivot candle itself is the wrong colour, the nearest
#        opposite-coloured candle up to 3 candles before it is used.
#      - A red or green candle in the noise between the pivot and the
#        breakout is not an order block.
#
#    Fair value gap:
#      - A three-candle gap in the displacement: candle 1 and candle 3
#        do not overlap. Bullish: candle 3's low is above candle 1's
#        high. Bearish: candle 1's low is below candle 3's high.
#      - Gaps are searched from 3 candles before the breakout to one
#        candle after the extension is reached.
#      - The last gap that overlaps the range is the entry gap.
#
#    A breakout can have an order block, a fair value gap, both, or
#    neither. Both are kept. If neither overlaps the range, the
#    breakout is skipped and the next breakout is checked.
#
# 5. RETEST
#    The retest window is 60 minutes, counted from the first candle of
#    the breakout. The retest is the first completed 1-minute candle,
#    after the candle where the displacement reached its extension,
#    that enters a zone (its range overlaps the zone, not just touches
#    its edge). If none does within 60 minutes, the setup expires
#    (WINDOW_EXPIRED).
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
# LEARNING (the bot practises the same strategy and gets better at reading it)
#    The strategy never changes by itself. These records only make the
#    bot better at telling when the setup works.
#    - Every breakout is journalled with its displacement and what
#      happened: SIGNAL, FAKEOUT_REVERSED, SETUP_INVALIDATED,
#      TREND_LOST, WINDOW_EXPIRED, NO_ZONE, NO_FVG, SMALL_BREAKOUT,
#      SUPERSEDED. Flips are recorded on both attempts.
#    - Every signal is followed candle by candle to its target or its
#      stop (up to 24 hours), whether it was taken or not, with a reason
#      for the result: breakout failed (closed back inside the range),
#      trend lost (EMA cross), stopped without a structure break. After
#      a stop, the bot keeps watching whether price still reached the
#      target.
#    - Every zone that price came back to also gets a practice entry on
#      the first touch, never traded. Comparing it with the real
#      reaction-candle entry shows over time whether waiting for the
#      reaction helps (ORB COACH line).
#    - Each setup carries market conditions: how wide the range is
#      compared with normal, the displacement strength, the weekday,
#      whether the EMA was crossed, and whether it followed a failed
#      attempt. The bot looks for similar past setups first, and widens
#      to the same instrument, session and zone when there are too few.
#      With 8 or more examples that record breaks ties between equal
#      setups. It never blocks or changes an entry.
#    - At the start of each session the log shows ORB MEMORY (the last
#      5 days) and ORB REVIEW (yesterday, in plain words).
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
ORB_MIN_BREAKOUT_FRACTION = 0.70   # Fibonacci -0.70 extension of the range height, reached by the wick
ORB_REQUIRE_FVG_ON_BREAKOUT = True  # a real displacement leaves a fair value gap
ORB_JOURNAL_PATH = os.path.join("data", "vrotex_orb_journal.json")
ORB_JOURNAL_KEEP_DAYS = 30
ORB_PAPER_PATH = os.path.join("data", "vrotex_orb_paper.json")
ORB_PAPER_KEEP_DAYS = 60
ORB_PAPER_MAX_HOURS = 24
ORB_MEMORY_MIN_SAMPLE = 8
_orb_log = logging.getLogger("vrotex.orb_strategy")
ORB_TREND_EXIT_CANCELS_SETUP = True
# How a setup is cancelled before entry:
#   ZONE_INVALIDATION: a close beyond the far edge of the zone (the zone failed). Default.
#   EMA_CROSS: a close back through the EMA. After a big displacement the retest into the zone
#              must cross the lagging EMA, so this mode cancels good setups.
ORB_TREND_EXIT_MODE = "ZONE_INVALIDATION"
ORB_ORDER_BLOCK_RULE = "EXTREME_PIVOT"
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


def _orb_overlaps(lo, hi, range_low, range_high):
    """A zone may extend outside the range, as long as it overlaps the range."""
    return hi > lo and hi >= range_low and lo <= range_high


def _orb_order_block(candles, bo_idx, direction, range_low, range_high):
    """Order block = the extreme pivot candle that started the displacement.

    Pivot: the lowest low (bullish) or highest high (bearish) among the candles
    after the opening range and before the breakout. If several share the extreme,
    the latest is the pivot.
    The order block is the opposite-coloured candle at that pivot: the pivot candle
    itself, or the nearest opposite-coloured candle up to 3 candles before it
    (red for a bullish breakout, green for a bearish one).
    A noisy red or green candle between the pivot and the breakout is not an order block.
    The order block may extend outside the range, but must overlap it.
    """
    window = candles[:bo_idx + 1]
    if not window:
        return None
    bullish = direction == ORB_BULLISH
    if bullish:
        pivot = min(range(len(window)), key=lambda i: (window[i]["low"], -i))
    else:
        pivot = max(range(len(window)), key=lambda i: (window[i]["high"], i))
    for i in range(pivot, max(-1, pivot - 4), -1):
        c = window[i]
        opposite = _orb_bear(c) if bullish else _orb_bull(c)
        if opposite:
            if _orb_overlaps(c["low"], c["high"], range_low, range_high):
                return {"type": "OB", "direction": direction, "low": c["low"], "high": c["high"], "validated": True}
            return None
    return None


def _orb_fvg_gaps(candles, k_from, k_to, direction):
    """Every three-candle gap (candle 1 and candle 3 do not overlap) whose first
    candle is between k_from and k_to. Returns a list of (low, high)."""
    gaps = []
    for k in range(max(0, k_from), min(k_to, len(candles) - 2)):
        c1, c3 = candles[k], candles[k + 2]
        if direction == ORB_BULLISH and c3["low"] > c1["high"]:
            gaps.append((c1["high"], c3["low"]))
        elif direction == ORB_BEARISH and c1["low"] > c3["high"]:
            gaps.append((c3["high"], c1["low"]))
    return gaps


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
            return "ENGULFING"
    body = abs(c["close"] - c["open"])
    if body <= 0:
        return False
    far = (min(c["open"], c["close"]) - c["low"]) if bull else (c["high"] - max(c["open"], c["close"]))
    return "REJECTION" if far >= 2 * body else False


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
    return sorted(setups, key=lambda s: (-s["steps"], -s.get("memory", 0.0), s["target_distance"]))


def orb_pick_setups(setups, risk_slots_left):
    """Step 11. Take only as many setups as there are risk slots left."""
    if risk_slots_left <= 0:
        return []
    return orb_rank_setups(setups)[:risk_slots_left]


def _orb_aligned(c, e, direction, range_high, range_low):
    """A completed candle that closes beyond the range, on the correct side of the EMA."""
    if e is None:
        return False
    if direction == ORB_BULLISH:
        return c["close"] > range_high and c["close"] > e
    return c["close"] < range_low and c["close"] < e


def _orb_beyond(c, direction, range_high, range_low):
    return c["close"] > range_high if direction == ORB_BULLISH else c["close"] < range_low


def _orb_run(history, range_high, range_low, range_end, spread, liquidity_levels):
    """Runs steps 3 to 9 over the completed candles. Returns a stage dict.

    Stages: WAITING_FOR_BREAKOUT, NO_FVG_IN_DISPLACEMENT, WAITING_FOR_ZONE,
    WAITING_FOR_RETEST, WAITING_FOR_REACTION, SETUP_INVALIDATED, TREND_LOST,
    WINDOW_EXPIRED, FAKEOUT_REVERSED, SUPERSEDED, SIGNAL.
    Every result carries breakout_log: one entry per breakout attempt with its
    direction, displacement, outcome and the details behind that outcome.
    """
    log = []

    def finish(d):
        return {**d, "breakout_log": log}

    height = range_high - range_low
    closes = [c["close"] for c in history]
    ema_all = _orb_ema_series(closes)
    start = next((i for i, c in enumerate(history) if c["timestamp"] >= range_end), None)
    if start is None or height <= 0:
        return finish({"stage": "WAITING_FOR_BREAKOUT"})
    candles = history[start:]
    ema = ema_all[start:]

    # A run starts with two consecutive closes beyond the range in the EMA direction (the
    # confirmation). It then continues for as long as candles keep closing beyond the range
    # edge. The EMA decides the direction of the breakout, not every candle of the displacement:
    # price often hugs the EMA during a displacement, and one close under it must not cut the
    # run short and shrink the measured displacement.
    runs = []
    i = 0
    while i < len(candles) - 1:
        direction = None
        for d in (ORB_BULLISH, ORB_BEARISH):
            if (_orb_aligned(candles[i], ema[i], d, range_high, range_low)
                    and _orb_aligned(candles[i + 1], ema[i + 1], d, range_high, range_low)):
                direction = d
                break
        if direction is None:
            i += 1
            continue
        j = i + 1
        while j + 1 < len(candles) and _orb_beyond(candles[j + 1], direction, range_high, range_low):
            j += 1
        runs.append((i, j, direction))
        i = j + 1

    # A run is a breakout when its wick reaches the -0.70 Fibonacci extension of the range
    # height (70% beyond the edge) and the displacement leaves at least one fair value gap.
    breakouts = []
    for first, last_c, direction in runs:
        span = range(first, last_c + 1)
        if direction == ORB_BULLISH:
            level = range_high + ORB_MIN_BREAKOUT_FRACTION * height
            reach = next((k for k in span if candles[k]["high"] >= level), None)
            frac = (max(candles[k]["high"] for k in span) - range_high) / height
        else:
            level = range_low - ORB_MIN_BREAKOUT_FRACTION * height
            reach = next((k for k in span if candles[k]["low"] <= level), None)
            frac = (range_low - min(candles[k]["low"] for k in span)) / height
        entry_log = {"time": candles[first]["timestamp"].isoformat(), "direction": direction,
                     "displacement": round(frac, 3), "outcome": None, "detail": {}}
        log.append(entry_log)
        if reach is None:
            entry_log["outcome"] = "SMALL_BREAKOUT"
            continue
        gaps = _orb_fvg_gaps(candles, first - 3, reach + 1, direction)
        entry_log["detail"]["fvg"] = bool(gaps)
        entry_log["detail"]["reach_time"] = candles[reach]["timestamp"].isoformat()
        if ORB_REQUIRE_FVG_ON_BREAKOUT and not gaps:
            entry_log["outcome"] = "NO_FVG"
            ob_seen = _orb_order_block(candles, first, direction, range_low, range_high)
            entry_log["detail"]["order_block"] = [ob_seen["low"], ob_seen["high"]] if ob_seen else None
            continue
        breakouts.append({"first": first, "reach": reach, "direction": direction,
                          "disp": frac, "gaps": gaps, "log": entry_log})

    # A flip: an earlier attempt in one direction, then a real displacement the other way.
    # It is recorded on both, so the bot learns from days where the first move was the trap.
    for early in log:
        for late in log:
            if late["time"] > early["time"] and late["direction"] != early["direction"] \
                    and late["detail"].get("reach_time"):
                early["detail"]["reversed_by"] = [late["direction"], late["displacement"], late["time"]]
                late["detail"]["after_failed_attempt"] = early["direction"]
                break

    if not breakouts:
        if log and log[-1]["outcome"] == "NO_FVG":
            return finish({"stage": "NO_FVG_IN_DISPLACEMENT"})
        return finish({"stage": "WAITING_FOR_BREAKOUT"})

    last = {"stage": "WAITING_FOR_ZONE"}
    for n, bo in enumerate(breakouts):
        bo_idx, reach, direction, disp = bo["first"], bo["reach"], bo["direction"], bo["disp"]
        entry_log = bo["log"]
        bo_time = candles[bo_idx]["timestamp"]
        nxt = breakouts[n + 1] if n + 1 < len(breakouts) else None
        end = nxt["first"] if nxt else len(candles)

        zones = []
        ob = _orb_order_block(candles, bo_idx, direction, range_low, range_high)
        if ob:
            zones.append(ob)
        overlapping = [g for g in bo["gaps"] if _orb_overlaps(g[0], g[1], range_low, range_high)]
        if overlapping:
            lo, hi = overlapping[-1]
            zones.append({"type": "FVG", "direction": direction, "low": lo, "high": hi, "validated": True})
        entry_log["detail"]["zones"] = [[z["type"], z["low"], z["high"]] for z in zones]
        if not zones:
            entry_log["outcome"] = "NO_ZONE"
            last = {"stage": "WAITING_FOR_ZONE"}
            continue

        deadline = bo_time + ORB_RETEST_WINDOW
        retested = False
        ema_crossed = False
        outcome = {"stage": "WAITING_FOR_RETEST"}
        # The retest starts after the displacement has reached its extension. A retest has to
        # enter the zone, so the candle that forms the gap edge is not a retest.
        for j in range(reach + 1, end):
            c = candles[j]
            prev = candles[j - 1]
            if not retested and c["timestamp"] > deadline:
                outcome = {"stage": "WINDOW_EXPIRED"}
                break
            e = ema[j]
            crossed_now = e is not None and ((direction == ORB_BULLISH and c["close"] < e)
                                             or (direction == ORB_BEARISH and c["close"] > e))
            ema_crossed = ema_crossed or crossed_now
            if ORB_TREND_EXIT_CANCELS_SETUP:
                if ORB_TREND_EXIT_MODE == "EMA_CROSS":
                    if crossed_now:
                        outcome = {"stage": "TREND_LOST"}
                        break
                elif (direction == ORB_BULLISH and c["close"] < min(z["low"] for z in zones)) or \
                        (direction == ORB_BEARISH and c["close"] > max(z["high"] for z in zones)):
                    outcome = {"stage": "SETUP_INVALIDATED"}   # the zone failed
                    break
            touched = [z for z in zones if c["high"] > z["low"] and c["low"] < z["high"]]
            if not touched:
                continue
            retested = True
            entry_log["detail"]["retested"] = True
            if "touch" not in entry_log["detail"]:
                z0 = touched[0]
                entry_log["detail"]["touch"] = {
                    "time": c["timestamp"].isoformat(), "zone": [z0["type"], z0["low"], z0["high"]],
                    "minutes_after_breakout": int((c["timestamp"] - bo_time).total_seconds() // 60),
                }
            kind = _orb_reaction(c, prev, direction)
            if kind:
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
                entry_log["outcome"] = "SIGNAL"
                entry_log["detail"]["ema_crossed"] = ema_crossed
                return finish({
                    "stage": "SIGNAL",
                    "direction": direction,
                    "breakout_time": bo_time,
                    "displacement": disp,
                    "zones": zones,
                    "zone": zone,
                    "entry": entry,
                    "stop": stop,
                    "target": target,
                    "target_source": source,
                    "reaction_candle": c,
                    "reaction_kind": kind,
                    "ema_crossed": ema_crossed,
                    "after_failed_attempt": entry_log["detail"].get("after_failed_attempt"),
                    "entry_time": c["timestamp"],
                })
            outcome = {"stage": "WAITING_FOR_REACTION"}

        if outcome["stage"] in ("WAITING_FOR_RETEST", "WAITING_FOR_REACTION"):
            if nxt is not None:
                # A later breakout arrived before this one produced an entry. An opposite
                # breakout means this one was a fakeout; the bot moves on to the new one.
                outcome = {"stage": "FAKEOUT_REVERSED" if nxt["direction"] != direction else "SUPERSEDED"}
            else:
                entry_log["outcome"] = outcome["stage"]
                return finish({**outcome, "direction": direction, "breakout_time": bo_time,
                               "displacement": disp, "zones": zones})
        entry_log["outcome"] = outcome["stage"]
        last = {**outcome, "direction": direction, "breakout_time": bo_time,
                "displacement": disp, "zones": zones}
    return finish(last)


# ---- learning layer -------------------------------------------------------------
# Every signal is followed candle by candle until it reaches its target or its stop,
# whether or not the bot took the trade. Each result gets a reason. Similar past
# results are looked up for the next setup. Entry rules never change automatically.

def _orb_paper_load():
    try:
        with open(ORB_PAPER_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _orb_paper_save(data):
    try:
        os.makedirs(os.path.dirname(ORB_PAPER_PATH) or ".", exist_ok=True)
        tmp = ORB_PAPER_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, ORB_PAPER_PATH)
    except OSError:
        _orb_log.warning("ORB paper journal could not be saved", exc_info=True)


def orb_conditions(range_high, range_low, displacement, m5_rows, range_end, bo_time, minutes_to_retest=None,
                   ema_crossed=False, after_failed_attempt=None):
    """Market conditions around a setup, as simple labels. Used to find similar past setups."""
    height = range_high - range_low
    before = [r for r in m5_rows if r["timestamp"] < range_end - timedelta(minutes=5)][-100:]
    sizes = sorted(r["high"] - r["low"] for r in before if r["high"] > r["low"])
    if len(sizes) >= 10 and height > 0:
        ratio = height / sizes[len(sizes) // 2]
        regime = "WIDE" if ratio >= 1.5 else ("TIGHT" if ratio <= 0.7 else "NORMAL")
    else:
        regime = "UNKNOWN"
    disp = float(displacement or 0.0)
    bucket = "70-100" if disp < 1.0 else ("100-150" if disp < 1.5 else "150+")
    return {
        "range_regime": regime, "displacement_bucket": bucket,
        "weekday": bo_time.astimezone(timezone.utc).strftime("%a"),
        "minutes_to_retest": minutes_to_retest,
        "ema_crossed_before_entry": bool(ema_crossed),
        "after_failed_attempt": after_failed_attempt,
    }


def orb_paper_open_shadow(session, symbol, direction, touch, bo_time, displacement, spread,
                          liquidity_levels, range_high, range_low, conditions):
    """Practice track: what if the bot had entered on the first touch of the zone, without
    waiting for the reaction candle? Followed to its target or stop. Never traded."""
    kind, zlow, zhigh = touch["zone"]
    bullish = direction == ORB_BULLISH
    entry = zhigh if bullish else zlow                    # a limit order at the near edge of the zone
    stop = (zlow - spread) if bullish else (zhigh + spread)
    risk = (entry - stop) if bullish else (stop - entry)
    if risk <= 0:
        return None
    target, source = _orb_target(entry, risk, direction, liquidity_levels)
    touch_time = _orb_time(touch["time"])
    pid = "|".join(["SHADOW", touch_time.astimezone(timezone.utc).date().isoformat(), session, symbol,
                    direction, bo_time.isoformat()])
    data = _orb_paper_load()
    if pid in data:
        return pid
    data[pid] = {
        "id": pid, "kind": "SHADOW_TOUCH", "date": touch_time.astimezone(timezone.utc).date().isoformat(),
        "session": session, "symbol": symbol, "direction": direction, "zone_type": kind,
        "reaction": None, "displacement": round(displacement or 0.0, 3),
        "entry": entry, "stop": stop, "target": target, "risk": risk,
        "reward_r": round(abs(target - entry) / risk, 3), "entry_time": touch["time"],
        "range_high": range_high, "range_low": range_low, "conditions": conditions,
        "taken": False, "not_taken_reason": "PRACTICE_ENTRY_ON_TOUCH", "status": "OPEN",
        "resolved_time": None, "result_r": None, "mfe_r": 0.0, "mae_r": 0.0, "tags": [],
        "watch_after_stop": False, "after_stop_target_hit": None,
    }
    _orb_paper_save(data)
    return pid


def orb_paper_open(candidate, result, range_high, range_low, conditions=None):
    """Start following a signal. Safe to call every scan: one record per breakout."""
    entry_time = result["entry_time"]
    pid = "|".join([
        entry_time.astimezone(timezone.utc).date().isoformat(), candidate["session"],
        candidate["symbol"], candidate["direction"], result["breakout_time"].isoformat(),
    ])
    data = _orb_paper_load()
    if pid in data:
        return pid
    risk = abs(candidate["entry_price"] - candidate["stop_loss"])
    data[pid] = {
        "id": pid, "kind": "SIGNAL", "conditions": conditions or {},
        "date": entry_time.astimezone(timezone.utc).date().isoformat(),
        "session": candidate["session"], "symbol": candidate["symbol"],
        "direction": candidate["direction"], "zone_type": candidate["zone_type"],
        "reaction": result.get("reaction_kind"), "displacement": round(result.get("displacement") or 0.0, 3),
        "entry": candidate["entry_price"], "stop": candidate["stop_loss"], "target": candidate["take_profit"],
        "risk": risk, "reward_r": round(abs(candidate["take_profit"] - candidate["entry_price"]) / risk, 3) if risk else 0.0,
        "entry_time": entry_time.isoformat(), "range_high": range_high, "range_low": range_low,
        "taken": None, "not_taken_reason": None, "status": "OPEN", "resolved_time": None,
        "result_r": None, "mfe_r": 0.0, "mae_r": 0.0, "tags": [], "watch_after_stop": False,
        "after_stop_target_hit": None,
    }
    cutoff = (entry_time - timedelta(days=ORB_PAPER_KEEP_DAYS)).astimezone(timezone.utc).date().isoformat()
    data = {k: v for k, v in data.items() if v.get("date", "") >= cutoff}
    _orb_paper_save(data)
    return pid


def orb_paper_mark(session, symbol, direction, taken, reason, day):
    """Record whether the bot actually took the signal, and if not, why."""
    data = _orb_paper_load()
    changed = False
    for t in data.values():
        if (t["session"], t["symbol"], t["direction"], t["date"]) == (session, symbol, direction, day) \
                and t["status"] == "OPEN" and t.get("taken") != taken:
            t["taken"] = taken
            t["not_taken_reason"] = None if taken else str(reason)
            changed = True
    if changed:
        _orb_paper_save(data)
    return changed


def _orb_loss_tags(trade, path, ema_by_ts):
    """Why a stop was hit, from what price did between the entry and the stop."""
    bullish = trade["direction"] == ORB_BULLISH
    tags = []
    if any(trade["range_low"] <= c["close"] <= trade["range_high"] for c in path):
        tags.append("BREAKOUT_FAILED_CLOSED_BACK_IN_RANGE")
    for c in path:
        e = ema_by_ts.get(c["timestamp"])
        if e is not None and ((bullish and c["close"] < e) or (not bullish and c["close"] > e)):
            tags.append("TREND_LOST_EMA_CROSS")
            break
    return tags or ["STOPPED_WITHOUT_STRUCTURE_BREAK"]


def orb_paper_update(symbol, candles, now_utc):
    """Follow every open signal of this symbol forward through the completed candles.
    Returns the list of (trade, event) that changed."""
    data = _orb_paper_load()
    if not data:
        return []
    before = json.dumps(data, sort_keys=True)
    rows = _orb_rows(candles)
    if not rows:
        return []
    ema_series = _orb_ema_series([r["close"] for r in rows])
    ema_by_ts = {r["timestamp"]: e for r, e in zip(rows, ema_series)}
    events = []
    for t in data.values():
        if t.get("symbol") != symbol or not t.get("entry_time"):
            continue                                   # skip a malformed record instead of failing
        entry_time = _orb_time(t["entry_time"])
        after = entry_time + timedelta(minutes=1)          # the signal candle closes one minute after it opens
        horizon = entry_time + timedelta(hours=ORB_PAPER_MAX_HOURS)
        bullish = t["direction"] == ORB_BULLISH
        risk = t["risk"]
        if not risk or risk <= 0:
            continue

        if t["status"] == "OPEN":
            path, mfe, mae, hit = [], 0.0, 0.0, None
            for r in rows:
                if r["timestamp"] < after:
                    continue
                path.append(r)
                if bullish:
                    favour, adverse = (r["high"] - t["entry"]) / risk, (t["entry"] - r["low"]) / risk
                    stop_hit, target_hit = r["low"] <= t["stop"], r["high"] >= t["target"]
                else:
                    favour, adverse = (t["entry"] - r["low"]) / risk, (r["high"] - t["entry"]) / risk
                    stop_hit, target_hit = r["high"] >= t["stop"], r["low"] <= t["target"]
                mfe, mae = max(mfe, favour), max(mae, adverse)
                if stop_hit:                                # a candle that touches both counts as the stop
                    hit = "SL"
                    break
                if target_hit:
                    hit = "TP"
                    break
                if r["timestamp"] >= horizon:
                    break
            if hit:
                t["status"], t["resolved_time"] = hit, path[-1]["timestamp"].isoformat()
                t["result_r"] = t["reward_r"] if hit == "TP" else -1.0
                t["mfe_r"], t["mae_r"] = round(mfe, 2), round(mae, 2)
                if hit == "TP":
                    t["tags"] = ["TARGET_REACHED", "DEEP_PULLBACK_BEFORE_TARGET" if mae >= 0.5 else "CLEAN_RUN"]
                else:
                    t["tags"] = _orb_loss_tags(t, path, ema_by_ts)
                    t["watch_after_stop"] = True
                events.append((dict(t), "RESOLVED"))
            elif path and path[-1]["timestamp"] >= horizon:
                t["status"] = "EXPIRED"
                t["mfe_r"], t["mae_r"] = round(mfe, 2), round(mae, 2)
                events.append((dict(t), "EXPIRED"))
            else:
                t["mfe_r"], t["mae_r"] = round(mfe, 2), round(mae, 2)

        elif t["status"] == "SL" and t.get("watch_after_stop"):
            resolved = _orb_time(t["resolved_time"])
            for r in rows:
                if r["timestamp"] <= resolved:
                    continue
                reached = r["high"] >= t["target"] if bullish else r["low"] <= t["target"]
                if reached:
                    t["after_stop_target_hit"], t["watch_after_stop"] = True, False
                    t["tags"] = list(t["tags"]) + ["STOP_HUNT_TARGET_REACHED_AFTER"]
                    events.append((dict(t), "AFTER_STOP_TARGET_HIT"))
                    break
                if r["timestamp"] >= horizon:
                    t["after_stop_target_hit"], t["watch_after_stop"] = False, False
                    break
    if json.dumps(data, sort_keys=True) != before:
        _orb_paper_save(data)
    return events


def _orb_memory_stats(rows):
    wins = [t for t in rows if t["status"] == "TP"]
    reasons = {}
    for t in rows:
        if t["status"] == "SL":
            for tag in t.get("tags", []):
                reasons[tag] = reasons.get(tag, 0) + 1
    n = len(rows)
    return {
        "n": n, "wins": len(wins), "losses": n - len(wins),
        "avg_r": round(sum(t["result_r"] for t in rows) / n, 3) if n else 0.0,
        "loss_reasons": reasons,
        "stop_hunts": sum(1 for t in rows if t["status"] == "SL" and t.get("after_stop_target_hit")),
        "enough": n >= ORB_MEMORY_MIN_SAMPLE,
    }


def orb_memory_lookup(symbol, session, zone_type, conditions=None):
    """How similar past signals ended. Looks at the same conditions first (same range regime
    and displacement strength); if there are too few of those, it widens to the same
    instrument, session and zone type. Practice (what-if) entries are not counted here."""
    rows = [t for t in _orb_paper_load().values()
            if isinstance(t, dict) and t.get("kind", "SIGNAL") == "SIGNAL"
            and t.get("symbol") == symbol and t.get("session") == session
            and t.get("zone_type") == zone_type and t.get("status") in ("TP", "SL")
            and t.get("result_r") is not None]
    if conditions and conditions.get("range_regime") != "UNKNOWN":
        similar = [t for t in rows
                   if (t.get("conditions") or {}).get("range_regime") == conditions.get("range_regime")
                   and (t.get("conditions") or {}).get("displacement_bucket") == conditions.get("displacement_bucket")]
        stats = _orb_memory_stats(similar)
        if stats["enough"]:
            return {**stats, "scope": "similar conditions"}
    return {**_orb_memory_stats(rows), "scope": "same instrument, session and zone"}


def orb_touch_vs_reaction(symbol, session):
    """Practice results: entering on the first touch of the zone versus waiting for the
    reaction candle, over the setups both tracks have finished."""
    data = [t for t in _orb_paper_load().values()
            if isinstance(t, dict) and t.get("symbol") == symbol and t.get("session") == session
            and t.get("status") in ("TP", "SL") and t.get("result_r") is not None]
    out = {}
    for label, kind in (("touch", "SHADOW_TOUCH"), ("reaction", "SIGNAL")):
        rows = [t for t in data if t.get("kind", "SIGNAL") == kind]
        out[label] = _orb_memory_stats(rows)
    return out


def orb_paper_review(session, symbol, now_utc, days=1):
    """Plain-language lines about the previous day's signals for this instrument and session."""
    today = now_utc.astimezone(timezone.utc).date()
    first = (today - timedelta(days=days)).isoformat()
    lines = []
    for t in sorted((v for v in _orb_paper_load().values() if isinstance(v, dict) and v.get("entry_time")),
                    key=lambda x: (x.get("kind") == "SHADOW_TOUCH", x["entry_time"])):
        if t.get("symbol") != symbol or t.get("session") != session:
            continue
        if not (first <= t.get("date", "") < today.isoformat()):
            continue
        if t.get("taken") is False:
            took = "NOT TAKEN (%s)" % t.get("not_taken_reason")
        elif t.get("taken") is True:
            took = "TAKEN"
        else:
            took = "not recorded"
        end = {"TP": "reached the target", "SL": "hit the stop", "EXPIRED": "did not finish in 24h",
               "OPEN": "still open"}.get(t["status"], t["status"])
        why = ", ".join(t.get("tags", [])) or "-"
        label = "PRACTICE (entry on touch, never traded) " if t.get("kind") == "SHADOW_TOUCH" else ""
        lines.append(
            "%s%s %s %s | %s | it %s (%s R) | %s" % (
                label, t["direction"], t["zone_type"], t["entry_time"][11:16], took, end,
                t["result_r"] if t["result_r"] is not None else "?", why))
    return lines


# ---- market journal: records what each breakout did. It does not change the strategy. ----
def _orb_journal_load():
    try:
        with open(ORB_JOURNAL_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _orb_journal_save(data):
    try:
        os.makedirs(os.path.dirname(ORB_JOURNAL_PATH) or ".", exist_ok=True)
        tmp = ORB_JOURNAL_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, ORB_JOURNAL_PATH)
    except OSError:
        _orb_log.warning("ORB journal could not be saved", exc_info=True)


def orb_journal_record(session, symbol, breakout_log, now_utc):
    """Store each breakout and its outcome. Returns True if anything changed."""
    data = _orb_journal_load()
    day = now_utc.astimezone(timezone.utc).date().isoformat()
    changed = False
    for item in breakout_log:
        if not item.get("outcome"):
            continue
        key = f"{day}|{session}|{symbol}|{item['time']}|{item['direction']}"
        entry = {"date": day, "session": session, "symbol": symbol, "time": item["time"],
                 "direction": item["direction"], "displacement": item["displacement"],
                 "outcome": item["outcome"], "detail": item.get("detail", {})}
        if data.get(key) != entry:
            data[key] = entry
            changed = True
            notes = ""
            det = item.get("detail") or {}
            if det.get("reversed_by"):
                rb = det["reversed_by"]
                notes += " | FLIP: reversed by a %s displacement of %d%%" % (rb[0], int(round(rb[1] * 100)))
            if det.get("after_failed_attempt"):
                notes += " | FLIP: came after a failed %s attempt" % det["after_failed_attempt"]
            if item["outcome"] == "NO_FVG":
                ob = det.get("order_block")
                notes += " | order block %s" % ("present at %.5g-%.5g" % tuple(ob) if ob else "not found")
            _orb_log.info(
                "%s | ORB JOURNAL | Session=%s | %s | Displacement=%s%% | Outcome=%s%s",
                symbol, session, item["direction"], int(round(item["displacement"] * 100)), item["outcome"], notes,
            )
    if changed:
        cutoff = (now_utc - timedelta(days=ORB_JOURNAL_KEEP_DAYS)).astimezone(timezone.utc).date().isoformat()
        data = {k: v for k, v in data.items() if v.get("date", "") >= cutoff}
        _orb_journal_save(data)
    return changed


ORB_OUTCOME_REASON = {
    "SMALL_BREAKOUT": "a minor breakout, the wick did not reach the -0.70 extension, so it was ignored",
    "NO_FVG": "the displacement left no fair value gap, so it was not a real breakout",
    "NO_ZONE": "no order block or fair value gap overlapped the range",
    "TREND_LOST": "price closed back through the EMA before an entry",
    "SETUP_INVALIDATED": "price closed beyond the far edge of the zone before an entry, so the zone failed",
    "WINDOW_EXPIRED": "price did not retest the zone within 60 minutes",
    "WAITING_FOR_RETEST": "price never came back to the zone before the session ended",
    "WAITING_FOR_REACTION": "price entered the zone but no engulfing or rejection candle formed",
    "FAKEOUT_REVERSED": "an opposite breakout reversed it, so it was a fakeout",
    "SUPERSEDED": "a later breakout in the same direction replaced it",
}


def orb_journal_review(session, symbol, now_utc, days=1):
    """Why each non-signal breakout of the previous day did not become a trade."""
    today = now_utc.astimezone(timezone.utc).date()
    first = (today - timedelta(days=days)).isoformat()
    lines = []
    for e in sorted(_orb_journal_load().values(), key=lambda x: x.get("time", "")):
        if e.get("symbol") != symbol or e.get("session") != session:
            continue
        if not (first <= e.get("date", "") < today.isoformat()) or e.get("outcome") == "SIGNAL":
            continue
        reason = ORB_OUTCOME_REASON.get(e.get("outcome"), e.get("outcome"))
        det = e.get("detail") or {}
        extra = ""
        if det.get("reversed_by"):
            extra += " | it was then reversed by a %s displacement of %d%%" % (
                det["reversed_by"][0], int(round(det["reversed_by"][1] * 100)))
        if det.get("after_failed_attempt"):
            extra += " | it came after a failed %s attempt" % det["after_failed_attempt"]
        if e.get("outcome") == "NO_FVG" and det.get("order_block"):
            extra += " | an order block existed at %.5g-%.5g but the displacement has to leave a gap" % tuple(det["order_block"])
        lines.append("%s breakout %s (reached %d%% of the range beyond the edge) | no trade: %s%s" % (
            e.get("direction"), str(e.get("time", ""))[11:16], int(round(float(e.get("displacement", 0)) * 100)), reason, extra))
    return lines


def orb_journal_summary(session, symbol, now_utc, days=5):
    """What this instrument and session did over the previous days."""
    data = _orb_journal_load()
    today = now_utc.astimezone(timezone.utc).date()
    first = (today - timedelta(days=days)).isoformat()
    rows = [e for e in data.values()
            if e.get("symbol") == symbol and e.get("session") == session
            and first <= e.get("date", "") < today.isoformat()]

    def count(*names):
        return sum(1 for e in rows if e.get("outcome") in names)

    return {
        "days": days,
        "breakouts": len(rows),
        "signals": count("SIGNAL"),
        "fakeouts": count("FAKEOUT_REVERSED", "TREND_LOST", "SETUP_INVALIDATED"),
        "expired": count("WINDOW_EXPIRED"),
        "no_zone": count("NO_ZONE"),
    }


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
                "displacement": result.get("displacement"),
                "fvg_in_displacement": True,
                "fvg_required": ORB_REQUIRE_FVG_ON_BREAKOUT,
                "entry_zones": result["zones"],
            }
            self.detected_breakouts[key] = breakout.copy()
            self.confirmed_breakouts[key] = breakout.copy()

        self._set_status(session, symbol, stage, {"direction": result.get("direction")})

        # Practice: for every zone that price came back to, also follow the "enter on touch"
        # variant. It shows over time whether waiting for the reaction candle helps. It is
        # never traded and never changes the rules.
        try:
            m5_rows = _orb_rows(m5_candles)
            for item in result.get("breakout_log", []):
                touch = (item.get("detail") or {}).get("touch")
                if not touch:
                    continue
                bo_t = _orb_time(item["time"])
                orb_paper_open_shadow(
                    session, symbol, item["direction"], touch, bo_t, item["displacement"],
                    float(spread or 0.0), liquidity, range_high, range_low,
                    orb_conditions(range_high, range_low, item["displacement"], m5_rows,
                                   range_start + timedelta(minutes=5), bo_t, touch.get("minutes_after_breakout"),
                                   ema_crossed=(item.get("detail") or {}).get("ema_crossed"),
                                   after_failed_attempt=(item.get("detail") or {}).get("after_failed_attempt")),
                )
        except Exception:
            _orb_log.warning("%s | ORB practice tracking failed", symbol, exc_info=True)

        # Market journal: what each breakout did today, and a short memory of recent days.
        try:
            memory_key = (now_utc.date().isoformat(), session, symbol)
            logged = self.__dict__.setdefault("_orb_memory_logged", set())
            if memory_key not in logged:
                logged.add(memory_key)
                m = orb_journal_summary(session, symbol, now_utc)
                _orb_log.info(
                    "%s | ORB MEMORY | Session=%s | Last %s days: breakouts=%s fakeouts=%s signals=%s expired=%s no_zone=%s",
                    symbol, session, m["days"], m["breakouts"], m["fakeouts"], m["signals"], m["expired"], m["no_zone"],
                )
            reviewed = self.__dict__.setdefault("_orb_review_logged", set())
            if memory_key not in reviewed:
                reviewed.add(memory_key)
                for line in orb_paper_review(session, symbol, now_utc) + orb_journal_review(session, symbol, now_utc):
                    _orb_log.info("%s | ORB REVIEW | %s | yesterday: %s", symbol, session, line)
            coached = self.__dict__.setdefault("_orb_coach_logged", set())
            if memory_key not in coached:
                coached.add(memory_key)
                cmp_ = orb_touch_vs_reaction(symbol, session)
                if cmp_["touch"]["n"] >= 5 and cmp_["reaction"]["n"] >= 3:
                    _orb_log.info(
                        "%s | ORB COACH | %s | waiting for the reaction candle: n=%s avg=%+.2fR (%s wins) | "
                        "entering on touch (practice): n=%s avg=%+.2fR (%s wins)",
                        symbol, session, cmp_["reaction"]["n"], cmp_["reaction"]["avg_r"], cmp_["reaction"]["wins"],
                        cmp_["touch"]["n"], cmp_["touch"]["avg_r"], cmp_["touch"]["wins"],
                    )
            orb_journal_record(session, symbol, result.get("breakout_log", []), now_utc)
        except Exception:
            _orb_log.warning("%s | ORB journal failed", symbol, exc_info=True)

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
            "breakout_displacement": result.get("displacement"),
            "confirmed_steps": orb_confirmed_steps(result["zones"], True, True, True),
            "target_distance": abs(result["target"] - result["entry"]),
        }
        # What similar past signals did. Informational, and a tie-breaker between equal
        # setups once there are enough examples. It never blocks or changes an entry.
        try:
            conditions = orb_conditions(
                range_high, range_low, result.get("displacement"), _orb_rows(m5_candles),
                range_start + timedelta(minutes=5), result["breakout_time"],
                ema_crossed=result.get("ema_crossed"), after_failed_attempt=result.get("after_failed_attempt"),
            )
            mem = orb_memory_lookup(symbol, session, candidate["zone_type"], conditions)
            candidate["memory_n"] = mem["n"]
            candidate["memory_expectancy"] = mem["avg_r"] if mem["enough"] else None
            if mem["enough"]:
                top = max(mem["loss_reasons"], key=mem["loss_reasons"].get) if mem["loss_reasons"] else "none"
                _orb_log.info(
                    "%s | ORB MEMORY MATCH | %s %s | %s | n=%s wins=%s losses=%s avg=%+.2fR | "
                    "most common loss reason=%s | stopped out then target reached=%s",
                    symbol, session, candidate["zone_type"], mem["scope"], mem["n"], mem["wins"], mem["losses"],
                    mem["avg_r"], top, mem["stop_hunts"],
                )
            else:
                _orb_log.info(
                    "%s | ORB MEMORY MATCH | %s %s | only %s of %s examples so far, ranking unchanged",
                    symbol, session, candidate["zone_type"], mem["n"], ORB_MEMORY_MIN_SAMPLE,
                )
            orb_paper_open(candidate, result, range_high, range_low, conditions)
        except Exception:
            _orb_log.warning("%s | ORB memory/paper tracking failed", symbol, exc_info=True)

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

    def update_paper_trades(self, symbol, m1_candles, now_utc=None):
        """Follow every open signal of this symbol through the latest completed candles.
        Runs every scan, also after the session window has closed."""
        now_utc = _orb_time(now_utc) or datetime.now(timezone.utc)
        for t, event in orb_paper_update(str(symbol).upper(), m1_candles, now_utc):
            if event == "RESOLVED":
                _orb_log.info(
                    "%s | ORB PAPER RESULT | %s | %s %s %s | %s | %+.2fR | MFE=%.2fR MAE=%.2fR | taken=%s%s | why: %s",
                    t["symbol"], t["session"], "PRACTICE" if t.get("kind") == "SHADOW_TOUCH" else "SIGNAL",
                    t["direction"], t["zone_type"], t["status"], t["result_r"],
                    t["mfe_r"], t["mae_r"], t["taken"],
                    "" if t["taken"] is not False else " (%s)" % t["not_taken_reason"], ", ".join(t["tags"]),
                )
            elif event == "AFTER_STOP_TARGET_HIT":
                _orb_log.info(
                    "%s | ORB PAPER LESSON | %s | %s %s | stopped out, then price reached the target",
                    t["symbol"], t["session"], t["direction"], t["zone_type"],
                )
            elif event == "EXPIRED":
                _orb_log.info("%s | ORB PAPER | %s | %s did not finish within %sh",
                              t["symbol"], t["session"], t["direction"], ORB_PAPER_MAX_HOURS)

    def paper_mark(self, session, symbol, direction, taken, reason, now_utc=None):
        """Tell the learning layer whether the signal was actually traded, and why not."""
        now_utc = _orb_time(now_utc) or datetime.now(timezone.utc)
        return orb_paper_mark(str(session).upper(), str(symbol).upper(), str(direction).upper(),
                              bool(taken), reason, now_utc.astimezone(timezone.utc).date().isoformat())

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

        # The central gate keeps one approval per session and instrument. It must be cleared
        # with the rest of the session, or the next day's setup is refused as already authorized.
        reset_gate = getattr(self.authorization_engine, "reset_orb_session", None)
        if callable(reset_gate):
            reset_gate(session, symbol)
