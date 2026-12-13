"""
m1_entry_models.py - finds the M1 entry model for Counter-Trend.

All five entry models of smc_entry_model_engine.py are detected here from
completed M1 candles, in the evidence form that engine requires, then
confirmed by that engine:

  1. CHOCH_FVG               M1 body-close CHoCH + clean unmitigated FVG
  2. SWEEP_ENGULFING         wick through a swing, close back inside, then
                             an engulfing candle
  3. BREAKER_RETEST          an order block that failed after a new extreme
                             took liquidity, broken by a body close, then
                             retested
  4. MSS_SWEEP_DISPLACEMENT  liquidity sweep, then a body-close market
                             structure shift, then displacement with an FVG
  5. SUPPLY_DEMAND_FLIP      an order block broken by a body close, then
                             retested from the other side

When the M5 POI is given, a model counts only if its entry sits inside that
POI and it formed after the POI was tapped.

Entry / stop rules
  CHOCH_FVG, MSS_SWEEP_DISPLACEMENT   entry = proximal edge of the FVG
  SWEEP_ENGULFING                     entry = close of the engulfing candle
  BREAKER_RETEST, SUPPLY_DEMAND_FLIP  entry = proximal edge of the zone
  Stops: beyond the M1 leg extreme (CHoCH+FVG), beyond the sweep wick
  (sweep+engulfing, MSS), beyond the far edge of the zone (breaker, flip).

Assumptions to confirm: the breaker definition (an order block that failed
after a higher high / lower low took liquidity) and the sweep+engulfing entry
at the engulfing close. They are marked in the code.
"""

from technical_analysis_counter_trend import (
    M1_FALLBACK_WINDOW, _fvg, _order_blocks, _pivots, _ts, normalize_candles,
)
from smc_entry_model_engine import SMCEntryModelEngine

SWING_WINDOW = 2          # candles each side that confirm an M1 pivot
ENTRY_FRESH_CANDLES = 3   # a CHoCH / sweep / MSS / retest older than this is stale
STOP_BUFFER = 0.0         # no buffer: it needs the instrument tick size

MODEL_NAME_FOR_COUNTER_TREND = {
    "CHOCH_FVG": "CHOCH_FVG",
    "SWEEP_ENGULFING": "SWEEP_ENGULFING",
    "BREAKER_RETEST": "BREAKER",
    "MSS_SWEEP_DISPLACEMENT": "MSS_SWEEP_DISPLACEMENT",
    "SUPPLY_DEMAND_FLIP": "FLIP_S2D_D2S",
}

PREFERENCE = (
    "CHOCH_FVG",
    "SWEEP_ENGULFING",
    "BREAKER_RETEST",
    "MSS_SWEEP_DISPLACEMENT",
    "SUPPLY_DEMAND_FLIP",
)

_engine = SMCEntryModelEngine()


def _beyond(candle_close, level, side):
    """Body close beyond a level in the trade direction."""
    return candle_close < level if side == "SHORT" else candle_close > level


def _choch_fvg(c, side, direction, highs, lows, ws):
    latest = len(c) - 1
    pivots = lows if side == "SHORT" else highs
    opposite = highs if side == "SHORT" else lows
    usable = [p for p in pivots if p["index"] < len(c) - SWING_WINDOW]
    for pivot in reversed(usable[-6:]):
        broken_at = next((x["index"] for x in c[pivot["index"] + 1:]
                          if _beyond(x["close"], pivot["price"], side)), None)
        if broken_at is None or broken_at < ws or latest - broken_at > ENTRY_FRESH_CANDLES:
            continue
        # CHoCH: the broken swing must have led into an extreme first.
        if not any(pivot["index"] < o["index"] < broken_at for o in opposite):
            continue
        wanted = "BEARISH" if side == "SHORT" else "BULLISH"
        fvgs = [z for z in _fvg(c)
                if z["direction"] == wanted and z["formation_index"] >= broken_at]
        if not fvgs:
            return None, None, "NO_FVG_AFTER_CHOCH"
        zone = fvgs[-1]
        formed = zone["formation_index"]
        if any(x["low"] <= zone["high"] and x["high"] >= zone["low"] for x in c[formed + 1:]):
            return None, None, "FVG_ALREADY_MITIGATED"
        segment = c[pivot["index"]:broken_at + 1]
        if side == "SHORT":
            entry, stop = zone["low"], max(x["high"] for x in segment) + STOP_BUFFER
        else:
            entry, stop = zone["high"], min(x["low"] for x in segment) - STOP_BUFFER
        evidence = {
            "choch": {"type": "CHOCH", "direction": direction, "confirmed": True,
                      "body_close_confirmed": True, "fresh": True,
                      "candle_index": broken_at, "level": pivot["price"]},
            "fvg": {"direction": direction, "clean": True, "unmitigated": True,
                    "lower": zone["low"], "upper": zone["high"],
                    "midpoint": (zone["low"] + zone["high"]) / 2,
                    "formation_index": formed},
        }
        return evidence, {"entry": entry, "stop": stop,
                          "entry_basis": "FVG_PROXIMAL_EDGE",
                          "stop_basis": "M1_LEG_EXTREME_BEYOND_CHOCH"}, None
    return None, None, "NO_FRESH_M1_CHOCH"


def _sweep_candidates(c, side, highs, lows, ws):
    """Sweeps (wick through a swing, close back inside), newest first."""
    levels = highs if side == "SHORT" else lows
    found = []
    for candle in reversed(c[ws:]):
        prior = [p for p in levels if p["index"] < candle["index"]]
        if not prior:
            continue
        level = prior[-1]["price"]
        if side == "SHORT":
            swept, wick = candle["high"] > level and candle["close"] < level, candle["high"]
        else:
            swept, wick = candle["low"] < level and candle["close"] > level, candle["low"]
        if swept:
            found.append({"candle": candle, "level": level, "wick": wick})
    return found


def _sweep_event(item, side):
    return {"type": "BUY_SIDE_SWEEP" if side == "SHORT" else "SELL_SIDE_SWEEP",
            "confirmation": "WICK_THROUGH_CLOSE_BACK_INSIDE",
            "level": item["level"], "wick": item["wick"],
            "candle_index": item["candle"]["index"]}


def _sweep_engulfing(c, side, direction, highs, lows, ws):
    latest = len(c) - 1
    for item in _sweep_candidates(c, side, highs, lows, ws):
        if latest - item["candle"]["index"] > ENTRY_FRESH_CANDLES:
            break
        wick = item["wick"]
        stop = wick + STOP_BUFFER if side == "SHORT" else wick - STOP_BUFFER
        # ASSUMPTION: entry at the close of the engulfing candle.
        return ({"sweep": _sweep_event(item, side)},
                {"entry": c[-1]["close"], "stop": stop,
                 "entry_basis": "ENGULFING_CLOSE", "stop_basis": "BEYOND_SWEEP_WICK"}, None)
    return None, None, "NO_FRESH_SWEEP"


def _mss_sweep_displacement(c, side, direction, highs, lows, ws):
    latest = len(c) - 1
    opposite = lows if side == "SHORT" else highs
    wanted = "BEARISH" if side == "SHORT" else "BULLISH"
    reason = "NO_SWEEP_FOLLOWED_BY_MSS"
    for item in _sweep_candidates(c, side, highs, lows, ws):
        sweep_idx = item["candle"]["index"]
        swing = [p for p in opposite if p["index"] < sweep_idx]
        if not swing:
            continue
        line = swing[-1]["price"]
        mss_idx = next((x["index"] for x in c[sweep_idx + 1:]
                        if _beyond(x["close"], line, side)), None)
        if mss_idx is None or latest - mss_idx > ENTRY_FRESH_CANDLES:
            continue
        fvgs = [z for z in _fvg(c) if z["direction"] == wanted and z["formation_index"] >= mss_idx]
        if not fvgs:
            reason = "NO_DISPLACEMENT_FVG"
            continue
        zone = fvgs[-1]
        if any(x["low"] <= zone["high"] and x["high"] >= zone["low"]
               for x in c[zone["formation_index"] + 1:]):
            reason = "FVG_ALREADY_MITIGATED"
            continue
        wick = item["wick"]
        evidence = {
            "mss": {"type": "MSS", "direction": direction, "confirmed": True,
                    "body_close_confirmed": True, "fresh": True,
                    "candle_index": mss_idx, "level": line},
            "sweep": _sweep_event(item, side),
            "displacement": {"type": "DISPLACEMENT", "direction": direction,
                             "confirmed": True, "fresh": True,
                             "candle_index": zone["formation_index"],
                             "lower": zone["low"], "upper": zone["high"]},
        }
        return evidence, {
            "entry": zone["low"] if side == "SHORT" else zone["high"],
            "stop": wick + STOP_BUFFER if side == "SHORT" else wick - STOP_BUFFER,
            "entry_basis": "DISPLACEMENT_FVG_PROXIMAL_EDGE",
            "stop_basis": "BEYOND_SWEEP_WICK"}, None
    return None, None, reason


def _zone_retest(c, side, direction, highs, lows, ws, breaker):
    """Breaker (breaker=True) or supply/demand flip (breaker=False).

    SHORT: a bullish order block that a later body close breaks below, then
    price returns into it from below. LONG is the mirror. A breaker also
    needs a new extreme formed after the order block that took liquidity
    beyond it (ASSUMPTION: this is what separates a breaker from a plain
    flip). The zone must not have closed back through its far side."""
    latest = len(c) - 1
    wanted = "BULLISH" if side == "SHORT" else "BEARISH"
    swings = highs if side == "SHORT" else lows
    zones = [z for z in _order_blocks(c)
             if z["direction"] == wanted and z["source_index"] >= ws and z["high"] > z["low"]]
    reason = "NO_BREAKER_ZONE" if breaker else "NO_FLIP_ZONE"
    for z in reversed(zones):
        start = z["formation_index"]
        if breaker:
            before = [p["price"] for p in swings if p["index"] < z["source_index"]]
            took = [p for p in swings if p["index"] > start
                    and ((p["price"] > z["high"]) if side == "SHORT" else (p["price"] < z["low"]))
                    and (not before or ((p["price"] > max(before)) if side == "SHORT"
                                        else (p["price"] < min(before))))]
            if not took:
                continue
            start = took[0]["index"]
        broke = next((x["index"] for x in c[start + 1:] if _beyond(
            x["close"], z["low"] if side == "SHORT" else z["high"], side)), None)
        if broke is None:
            continue
        post = c[broke + 1:]
        if any((x["close"] > z["high"]) if side == "SHORT" else (x["close"] < z["low"])
               for x in post):
            reason = "ZONE_INVALIDATED"
            continue
        touches = [x for x in post if x["low"] <= z["high"] and x["high"] >= z["low"]]
        if not touches:
            reason = "NO_RETEST_YET"
            continue
        retest = touches[-1]
        if latest - retest["index"] > ENTRY_FRESH_CANDLES:
            reason = "RETEST_STALE"
            continue
        price = (min(retest["high"], z["high"]) if side == "SHORT"
                 else max(retest["low"], z["low"]))
        zone = {"direction": direction, "active": True, "invalidated": False,
                "retest_confirmed": True, "retest_price": price,
                "lower": z["low"], "upper": z["high"], "retest_index": retest["index"]}
        if breaker:
            zone.update({"broken": True, "break_index": broke})
            key = "breaker"
        else:
            zone.update({"flip_confirmed": True, "body_close_confirmed": True,
                         "break_index": broke})
            key = "flip"
        return ({key: zone}, {
            "entry": z["low"] if side == "SHORT" else z["high"],
            "stop": z["high"] + STOP_BUFFER if side == "SHORT" else z["low"] - STOP_BUFFER,
            "entry_basis": "ZONE_PROXIMAL_EDGE",
            "stop_basis": "BEYOND_ORDER_BLOCK_FAR_EDGE"}, None)
    return None, None, reason


DETECTORS = (
    ("CHOCH_FVG", _choch_fvg),
    ("SWEEP_ENGULFING", _sweep_engulfing),
    ("BREAKER_RETEST", lambda *a: _zone_retest(*a, True)),
    ("MSS_SWEEP_DISPLACEMENT", _mss_sweep_displacement),
    ("SUPPLY_DEMAND_FLIP", lambda *a: _zone_retest(*a, False)),
)


def _window_start(c, since_time):
    """First M1 index at or after the M5 POI tap, or 0 when no time given."""
    if since_time is None:
        return 0
    anchor = _ts(since_time)
    times = [_ts(x.get("time")) for x in c]
    if anchor is not None and all(t is not None for t in times):
        return next((x["index"] for x, t in zip(c, times) if t >= anchor), len(c))
    return max(0, len(c) - M1_FALLBACK_WINDOW)


def find_m1_entry_model(m1_candles, side, symbol=None, poi=None, since_time=None):
    """
    m1_candles: completed M1 candles.  side: "LONG" or "SHORT".
    poi: the tapped M5 POI ({"low", "high"}); models must sit inside it.
    since_time: time the M5 POI was first tapped; models must form after it.

    Returns {"entry_model": dict or None, "confirmed_models": [...],
             "reasons": {...}, "models": {...}}. entry_model is in the shape
    the Counter-Trend engine accepts (it passes it to the engine under that
    engine's own parameter name, entry_model_evidence).
    """
    side = str(side or "").upper()
    out = {"entry_model": None, "confirmed_models": [], "reasons": {}, "models": {}}
    if side not in ("LONG", "SHORT"):
        out["reasons"]["all"] = "NO_COUNTER_TREND_SIDE"
        return out

    c = normalize_candles(m1_candles)
    if len(c) < SWING_WINDOW * 2 + 6:
        out["reasons"]["all"] = "INSUFFICIENT_M1_CANDLES"
        return out

    direction = "BEARISH" if side == "SHORT" else "BULLISH"
    highs, lows = _pivots(c, SWING_WINDOW)
    ws = _window_start(c, since_time)
    if ws >= len(c):
        out["reasons"]["all"] = "NO_M1_CANDLES_AFTER_POI_TAP"
        return out

    for name, detector in DETECTORS:
        evidence, plan, reason = detector(c, side, direction, highs, lows, ws)
        if evidence is None:
            out["reasons"][name] = reason
            continue
        entry, stop = plan["entry"], plan["stop"]
        if (stop >= entry) if side == "LONG" else (stop <= entry):
            out["reasons"][name] = "STOP_NOT_BEYOND_ENTRY"
            continue
        if poi and not (poi["low"] <= entry <= poi["high"]):
            out["reasons"][name] = "ENTRY_OUTSIDE_M5_POI"
            continue
        result = _engine.evaluate_all(m1_candles, direction, evidence,
                                      symbol=symbol, timeframe="M1")
        model = (result.get("models") or {}).get(name) or {}
        if not model.get("confirmed"):
            out["reasons"][name] = model.get("reason")
            continue
        out["confirmed_models"].append(name)
        out["models"][name] = {"entry_price": entry, "stop_loss": stop,
                               "entry_basis": plan["entry_basis"],
                               "stop_basis": plan["stop_basis"]}
        if out["entry_model"] is None:
            out["entry_model"] = {
                "model": MODEL_NAME_FOR_COUNTER_TREND[name],
                "direction": side, "confirmed": True,
                "entry_price": entry, "stop_loss": stop,
                "entry_basis": plan["entry_basis"], "stop_basis": plan["stop_basis"],
                "evidence": model.get("evidence"),
            }
    return out
