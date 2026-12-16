"""
bot_learning.py - the bot decides on its own how to trade better.

It saves information about how to trade, never candles: trade results with
their conditions, graded misses, and the rules it learned from them.

The loop, repeated for as long as the bot runs:

  1. SUGGEST   A condition (tag) that keeps losing becomes a challenger
               rule: "do not take setups tagged X".
  2. REPLAY    The rule is tried on past results. It must beat the current
               rules there first.
  3. FORWARD   Then it is tried on results that came AFTER the rule was
               created. This is the real test, because the rule did not see
               those trades when it was made.
  4. APPROVE   If it beats the current rules in both, the bot adopts it by
               itself and the old way is left behind.
  5. WATCH     For the next trades the new rule is compared with the old
               level. If it does worse, the bot rolls it back by itself.
  6. REPEAT    The new rule set is now the one to beat. When several
               challengers in a row fail to beat it, the bot reports that
               it has reached a plateau.

"Beats" is not just a higher win rate. With only a few trades a 70% win rate
can be luck, and a rule that wins more often but cuts the payoff can lose
money. A challenger must (a) have enough trades, (b) improve the average
result in R by a clear margin, (c) pass a statistical check on that gain, and
(d) not lose much win rate. Shadow trades (setups the bot skipped, graded
afterwards) count, so skipping a setup can be judged fairly.

Locked strategy rules can never be changed (see bot_memory.LOCKED_RULES).
"""

import json
import math
from datetime import datetime, timezone

from bot_memory import TUNABLE_SKILLS

MIN_TRADES = 30          # trades a challenger needs in each test
MIN_R_GAIN = 0.10        # average R must improve by at least this
Z_REQUIRED = 1.64        # one-sided 95% check on the gain in average R
MAX_WINRATE_DROP = 0.05  # a challenger may not lose more win rate than this
MIN_TAG_TRADES = 15      # trades with a tag before it can be suggested
MIN_R_GAP = 0.30         # a tag must trail the average by this much in R
MONITOR_TRADES = 20      # trades watched after a rule is adopted
PLATEAU_ROUNDS = 5       # failed challengers in a row = plateau

FILTER_SKILL = "market_condition_filter"


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stats(trades):
    n = len(trades)
    if n == 0:
        return {"n": 0, "win_rate": 0.0, "avg_r": 0.0, "var_r": 0.0}
    rs = [t["r"] for t in trades]
    mean = sum(rs) / n
    var = (sum((r - mean) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    wins = sum(1 for t in trades if t["result"] == "win")
    return {"n": n, "win_rate": wins / n, "avg_r": mean, "var_r": var}


def beats(champion, challenger):
    """Does the challenger beat the champion? Returns (bool, reason)."""
    if challenger["n"] < MIN_TRADES:
        return False, "NOT_ENOUGH_TRADES (%d of %d)" % (challenger["n"], MIN_TRADES)
    gain = challenger["avg_r"] - champion["avg_r"]
    if gain < MIN_R_GAIN:
        return False, "R_GAIN_TOO_SMALL (%.2f)" % gain
    if challenger["win_rate"] < champion["win_rate"] - MAX_WINRATE_DROP:
        return False, "WIN_RATE_DROPPED"
    se = math.sqrt(
        challenger["var_r"] / challenger["n"]
        + champion["var_r"] / max(champion["n"], 1)
    )
    z = float("inf") if se == 0 else gain / se
    if z < Z_REQUIRED:
        return False, "GAIN_NOT_SIGNIFICANT (z=%.2f)" % z
    return True, "BEATS_CHAMPION (gain %.2fR, z=%s)" % (
        gain, "inf" if z == float("inf") else "%.2f" % z)


def beats_filter(champion, kept, excluded):
    """A skip-rule splits the champion's trades into KEPT and EXCLUDED. The
    check compares those two disjoint groups: the excluded trades must be
    clearly worse than the kept ones, and dropping them must raise the
    average result by a clear margin."""
    if kept["n"] < MIN_TRADES:
        return False, "NOT_ENOUGH_TRADES (%d of %d kept)" % (kept["n"], MIN_TRADES)
    if excluded["n"] < MIN_TAG_TRADES:
        return False, "NOT_ENOUGH_EXCLUDED_TRADES (%d of %d)" % (
            excluded["n"], MIN_TAG_TRADES)
    gain = kept["avg_r"] - champion["avg_r"]
    if gain < MIN_R_GAIN:
        return False, "R_GAIN_TOO_SMALL (%.2f)" % gain
    if kept["win_rate"] < champion["win_rate"] - MAX_WINRATE_DROP:
        return False, "WIN_RATE_DROPPED"
    se = math.sqrt(kept["var_r"] / kept["n"] + excluded["var_r"] / excluded["n"])
    z = float("inf") if se == 0 else (kept["avg_r"] - excluded["avg_r"]) / se
    if z < Z_REQUIRED:
        return False, "EXCLUDED_NOT_CLEARLY_WORSE (z=%.2f)" % z
    return True, "BEATS_CHAMPION (win rate %.0f%% -> %.0f%%, avg R %.2f -> %.2f, z=%s)" % (
        100 * champion["win_rate"], 100 * kept["win_rate"],
        champion["avg_r"], kept["avg_r"],
        "inf" if z == float("inf") else "%.2f" % z)


class LearningEngine:

    def __init__(self, memory):
        self.memory = memory

    # --------------------------------------------------------------- data
    def _closed(self):
        rows = self.memory._all(
            "SELECT tags,result,r_multiple,ts,closed_ts FROM trades "
            "WHERE status='closed' ORDER BY id")
        return [{"tags": set(json.loads(r["tags"] or "[]")),
                 "result": r["result"], "r": r["r_multiple"] or 0.0,
                 "ts": r["ts"], "closed_ts": r["closed_ts"]} for r in rows]

    @staticmethod
    def _lesson_meta(lesson):
        return json.loads(lesson["evidence"] or "{}")

    def _filter_lessons(self, status=None):
        out = []
        for lesson in self.memory.lessons(status):
            meta = self._lesson_meta(lesson)
            if meta.get("kind") == "filter":
                out.append((lesson, meta))
        return out

    def _active_tags(self):
        return {meta["exclude_tag"]
                for lesson, meta in self._filter_lessons("approved")}

    # --------------------------------------------------------- live usage
    def allows(self, tags):
        """The live bot calls this before taking a setup. False means a
        rule the bot learned and adopted says to skip it."""
        blocked = self._active_tags() & set(tags or [])
        return (not blocked), sorted(blocked)

    # ------------------------------------------------------------ suggest
    def suggest(self):
        """Turn a consistently losing condition into a challenger rule."""
        trades = self._closed()
        active = self._active_tags()
        kept = [t for t in trades if not (t["tags"] & active)]
        if len(kept) < MIN_TRADES:
            return []
        overall = _stats(kept)["avg_r"]
        existing = {meta["exclude_tag"] for _, meta in self._filter_lessons()}
        created = []
        tags = set().union(*(t["tags"] for t in kept)) - existing - active
        for tag in sorted(tags):
            group = [t for t in kept if tag in t["tags"]]
            if len(group) < MIN_TAG_TRADES:
                continue
            gap = overall - _stats(group)["avg_r"]
            if gap < MIN_R_GAP:
                continue
            lesson_id = self.memory.propose_lesson(
                FILTER_SKILL,
                "Skip setups tagged '%s'" % tag,
                {"kind": "filter", "exclude_tag": tag,
                 "created_at": _now(), "trades_at_creation": len(trades),
                 "tag_avg_r": round(_stats(group)["avg_r"], 3),
                 "overall_avg_r": round(overall, 3)})
            created.append(lesson_id)
        return created

    # ----------------------------------------------------------- evaluate
    def _champion_and_challenger(self, trades, tag, active):
        champion = [t for t in trades if not (t["tags"] & active)]
        kept = [t for t in champion if tag not in t["tags"]]
        excluded = [t for t in champion if tag in t["tags"]]
        return _stats(champion), _stats(kept), _stats(excluded)

    def _history_time(self, lesson, status):
        for entry in json.loads(lesson["history"]):
            if entry[0] == status:
                return entry[1]
        return None

    def evaluate(self, lesson_id):
        lesson = self.memory._all("SELECT * FROM lessons WHERE id=?", (lesson_id,))[0]
        meta = self._lesson_meta(lesson)
        tag = meta["exclude_tag"]
        active = self._active_tags() - {tag}
        trades = self._closed()
        status = lesson["status"]
        if status == "proposed":
            window = [t for t in trades if t["closed_ts"] <= meta["created_at"]]
            stage = "replay"
        elif status == "replayed":
            since = self._history_time(lesson, "replayed")
            window = [t for t in trades if t["closed_ts"] > since]
            stage = "forward"
        else:
            return {"stage": status, "passes": None, "reason": "NOTHING_TO_EVALUATE"}
        champion, kept, excluded = self._champion_and_challenger(window, tag, active)
        passes, reason = beats_filter(champion, kept, excluded)
        return {"stage": stage, "passes": passes, "reason": reason,
                "champion": champion, "challenger": kept, "excluded": excluded}

    # ------------------------------------------------------------- review
    def review(self):
        """One pass of the loop. Call it after trades close (or on a timer).
        Returns what it decided, so the bot can log it."""
        decisions = []
        decisions.extend(self._check_rollbacks())
        for lesson, meta in self._filter_lessons():
            lid, status = lesson["id"], lesson["status"]
            if status not in ("proposed", "replayed"):
                continue
            result = self.evaluate(lid)
            note = result["reason"]
            if result["passes"]:
                if status == "proposed":
                    self.memory.advance_lesson(lid, "replayed", note)
                    decisions.append((lid, "replayed", note))
                else:
                    self.memory.advance_lesson(lid, "demo_tested", note)
                    self._approve(lid, meta, result)
                    decisions.append((lid, "approved", note))
            elif not note.startswith("NOT_ENOUGH"):
                self.memory.advance_lesson(lid, "rejected", note)
                decisions.append((lid, "rejected", note))
        return decisions

    def _approve(self, lesson_id, meta, result):
        self.memory.advance_lesson(
            lesson_id, "approved",
            "adopted automatically: " + result["reason"])
        meta = dict(meta)
        meta["adopted_at"] = _now()
        meta["baseline_avg_r"] = round(result["champion"]["avg_r"], 4)
        self.memory._run("UPDATE lessons SET evidence=? WHERE id=?",
                         (json.dumps(meta), lesson_id))

    # ------------------------------------------------------------ rollback
    def _check_rollbacks(self):
        decisions = []
        trades = self._closed()
        for lesson, meta in self._filter_lessons("approved"):
            since = meta.get("adopted_at")
            if not since:
                continue
            others = self._active_tags()
            after = [t for t in trades if t["closed_ts"] > since
                     and not (t["tags"] & others)]
            if len(after) < MONITOR_TRADES:
                continue
            recent = _stats(after[:MONITOR_TRADES])
            if recent["avg_r"] < meta.get("baseline_avg_r", 0.0) - MIN_R_GAIN:
                history = json.loads(lesson["history"])
                history.append(["rolled_back", _now(),
                                "avg R %.2f fell below the level it was adopted at"
                                % recent["avg_r"]])
                self.memory._run(
                    "UPDATE lessons SET status='rolled_back',history=? WHERE id=?",
                    (json.dumps(history), lesson["id"]))
                decisions.append((lesson["id"], "rolled_back",
                                  "avg R %.2f" % recent["avg_r"]))
        return decisions

    # ------------------------------------------------------------- status
    def plateau(self):
        """True after PLATEAU_ROUNDS challengers in a row failed to beat
        the current rules: the bot has stopped finding improvements."""
        ordered = sorted(
            [l for l, _ in self._filter_lessons()
             if l["status"] in ("approved", "rejected", "rolled_back")],
            key=lambda l: json.loads(l["history"])[-1][1])
        streak = 0
        for lesson in reversed(ordered):
            if lesson["status"] == "rejected":
                streak += 1
            else:
                break
        return streak >= PLATEAU_ROUNDS

    def report(self):
        """Plain-English state of learning, for the dashboard or the log."""
        trades = self._closed()
        active = sorted(self._active_tags())
        kept = [t for t in trades if not (t["tags"] & set(active))]
        return {
            "closed_trades": len(trades),
            "current_rules_skip_tags": active,
            "performance_under_current_rules": _stats(kept),
            "waiting_for_more_trades": [
                l["text"] for l, _ in self._filter_lessons()
                if l["status"] in ("proposed", "replayed")],
            "plateau_reached": self.plateau(),
        }
