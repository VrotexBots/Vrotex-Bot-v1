"""
bot_memory.py - VROTEX brain memory.

Starts empty (0%). Records what the bot sees, what it does, what happened
afterwards, and the SMC example charts the user supplies. It never edits
the strategy rules.

LOCKED   : the strategy definition (timeframes, structure, liquidity,
           order blocks, FVGs, session rules). Memory cannot change these.
TUNABLE  : how the bot enters, spots fakeouts, reads market condition and
           exits. Lessons may only target these.

A lesson moves through a fixed pipeline and cannot skip a step:
    proposed -> replayed -> demo_tested -> approved
A lesson can be rejected at any step. Only the user approves.

Storage: SQLite file. Set VROTEX_BRAIN_DB to a path on a persistent disk,
or the memory is lost whenever the host wipes its filesystem.
"""

import gzip
import json
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone

DB_PATH = os.environ.get("VROTEX_BRAIN_DB", "vrotex_brain.db")

LOCKED_RULES = (
    "timeframes_h1_m5_m1",
    "external_and_internal_structure",
    "liquidity_and_inducement",
    "order_blocks_and_fvg",
    "premium_discount_and_dealing_range",
    "session_rules",
    "risk_per_trade",
    "daily_loss_limit",
)

TUNABLE_SKILLS = (
    "entry_timing",
    "entry_confirmation",
    "fakeout_detection",
    "opportunity_detection",
    "market_condition_filter",
    "exit_on_flip",
)

LESSON_PIPELINE = ("proposed", "replayed", "demo_tested", "approved")

CASE_LABELS = (
    "valid_setup",
    "fakeout",
    "missed_entry",
    "good_exit",
    "bad_entry",
    "market_flip_exit",
)

# What "100%" means. Each target is capped at 1, then averaged.
PROGRESS_TARGETS = {
    "cases": 30,
    "scans_with_outcome": 200,
    "closed_trades": 30,
    "lessons_replayed": 5,
    "lessons_demo_tested": 3,
}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class BotMemory:

    def __init__(self, path=None):
        self.path = path or DB_PATH
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._create()

    def _create(self):
        with self._lock:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS scans(
                    id INTEGER PRIMARY KEY, ts TEXT, symbol TEXT,
                    pathway TEXT, stage TEXT, scores TEXT, missing TEXT,
                    why TEXT, price REAL, outcome TEXT);
                CREATE TABLE IF NOT EXISTS trades(
                    id INTEGER PRIMARY KEY, ts TEXT, symbol TEXT,
                    pathway TEXT, direction TEXT, entry REAL, stop REAL,
                    target REAL, tags TEXT, plan TEXT, status TEXT,
                    result TEXT, r_multiple REAL, closed_ts TEXT,
                    review TEXT, executed INTEGER DEFAULT 1);
                CREATE TABLE IF NOT EXISTS cases(
                    id INTEGER PRIMARY KEY, ts TEXT, symbol TEXT,
                    timeframe TEXT, direction TEXT, label TEXT,
                    notes TEXT, markers TEXT, image_path TEXT);
                CREATE TABLE IF NOT EXISTS lessons(
                    id INTEGER PRIMARY KEY, ts TEXT, skill TEXT,
                    text TEXT, evidence TEXT, status TEXT,
                    history TEXT);
                """
            )
            columns = [r[1] for r in self._db.execute("PRAGMA table_info(trades)")]
            if "executed" not in columns:
                self._db.execute(
                    "ALTER TABLE trades ADD COLUMN executed INTEGER DEFAULT 1")
            self._db.commit()

    # ------------------------------------------------------------ helpers
    def _run(self, sql, args=()):
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _all(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # -------------------------------------------------------------- scans
    def record_scan(self, symbol, pathway, stage, scores, missing,
                    why="", price=None):
        """Store one pathway's view of one scan. Returns the scan id."""
        cur = self._run(
            "INSERT INTO scans(ts,symbol,pathway,stage,scores,missing,why,"
            "price) VALUES(?,?,?,?,?,?,?,?)",
            (_now(), symbol, pathway, stage, json.dumps(scores or {}),
             json.dumps(list(missing or [])), why, price),
        )
        return cur.lastrowid

    def record_scan_outcome(self, scan_id, price_after, minutes_after):
        """Attach what price did after a scan (filled in later)."""
        row = self._all("SELECT outcome,price FROM scans WHERE id=?",
                        (scan_id,))
        if not row:
            raise KeyError("unknown scan id %s" % scan_id)
        outcome = json.loads(row[0]["outcome"] or "{}")
        outcome["after_%sm" % minutes_after] = price_after
        self._run("UPDATE scans SET outcome=? WHERE id=?",
                  (json.dumps(outcome), scan_id))

    # ------------------------------------------------------------- trades
    def open_trade(self, symbol, pathway, direction, entry, stop, target,
                   tags=None, plan=None, executed=True):
        """Record a trade plan or entry. Tags describe the conditions,
        for example ["h1_sweep", "london", "fvg_entry"]. executed=False
        records a setup the bot skipped, so it can still be graded after
        the fact (a shadow trade)."""
        cur = self._run(
            "INSERT INTO trades(ts,symbol,pathway,direction,entry,stop,"
            "target,tags,plan,status,executed) "
            "VALUES(?,?,?,?,?,?,?,?,?,'open',?)",
            (_now(), symbol, pathway, direction, entry, stop, target,
             json.dumps(sorted(set(tags or []))), json.dumps(plan or {}),
             1 if executed else 0),
        )
        return cur.lastrowid

    def close_trade(self, trade_id, result, exit_price, review=""):
        """result: 'win', 'loss' or 'breakeven'. R is measured against
        the planned stop. The review is the bot's own explanation."""
        if result not in ("win", "loss", "breakeven"):
            raise ValueError("result must be win, loss or breakeven")
        rows = self._all("SELECT * FROM trades WHERE id=?", (trade_id,))
        if not rows:
            raise KeyError("unknown trade id %s" % trade_id)
        t = rows[0]
        risk = abs(t["entry"] - t["stop"])
        sign = 1 if t["direction"] in ("BULLISH", "BUY", "LONG") else -1
        r = ((exit_price - t["entry"]) * sign / risk) if risk else 0.0
        self._run(
            "UPDATE trades SET status='closed',result=?,r_multiple=?,"
            "closed_ts=?,review=? WHERE id=?",
            (result, round(r, 3), _now(), review, trade_id),
        )
        return round(r, 3)

    def tag_stats(self, min_count=1):
        """Win rate and average R for each condition tag, closed trades
        only. This is the evidence lessons must cite."""
        stats = {}
        for t in self._all("SELECT tags,result,r_multiple FROM trades "
                           "WHERE status='closed'"):
            for tag in json.loads(t["tags"] or "[]"):
                s = stats.setdefault(tag, {"n": 0, "wins": 0, "r": 0.0})
                s["n"] += 1
                s["wins"] += 1 if t["result"] == "win" else 0
                s["r"] += t["r_multiple"] or 0.0
        return {
            tag: {"trades": s["n"],
                  "win_rate": round(s["wins"] / s["n"], 3),
                  "avg_r": round(s["r"] / s["n"], 3)}
            for tag, s in stats.items() if s["n"] >= min_count
        }

    # -------------------------------------------------- screenshot cases
    def add_case(self, symbol, timeframe, direction, label, notes="",
                 markers=None, image_path=""):
        """One user-supplied SMC example. markers is a dict of the levels
        you marked, e.g. {"poi": [low, high], "entry": x, "stop": y}."""
        if label not in CASE_LABELS:
            raise ValueError("label must be one of %s" % (CASE_LABELS,))
        cur = self._run(
            "INSERT INTO cases(ts,symbol,timeframe,direction,label,notes,"
            "markers,image_path) VALUES(?,?,?,?,?,?,?,?)",
            (_now(), symbol, timeframe, direction, label, notes,
             json.dumps(markers or {}), image_path),
        )
        return cur.lastrowid

    def cases(self, label=None):
        if label:
            return self._all("SELECT * FROM cases WHERE label=?", (label,))
        return self._all("SELECT * FROM cases")

    # ----------------------------------------------------------- lessons
    def propose_lesson(self, skill, text, evidence=None):
        """The brain may only propose changes to TUNABLE skills. Anything
        aimed at a locked strategy rule is refused."""
        if skill in LOCKED_RULES:
            raise PermissionError(
                "'%s' is a locked strategy rule and cannot be changed" % skill)
        if skill not in TUNABLE_SKILLS:
            raise ValueError("skill must be one of %s" % (TUNABLE_SKILLS,))
        cur = self._run(
            "INSERT INTO lessons(ts,skill,text,evidence,status,history) "
            "VALUES(?,?,?,?, 'proposed', ?)",
            (_now(), skill, text, json.dumps(evidence or {}),
             json.dumps([["proposed", _now(), ""]])),
        )
        return cur.lastrowid

    def advance_lesson(self, lesson_id, new_status, note=""):
        """Move a lesson one step forward, or reject it. It cannot skip
        replay or demo testing."""
        rows = self._all("SELECT * FROM lessons WHERE id=?", (lesson_id,))
        if not rows:
            raise KeyError("unknown lesson id %s" % lesson_id)
        lesson = rows[0]
        current = lesson["status"]
        if current in ("approved", "rejected"):
            raise ValueError("lesson already %s" % current)
        if new_status != "rejected":
            if new_status not in LESSON_PIPELINE:
                raise ValueError("unknown status %s" % new_status)
            if (LESSON_PIPELINE.index(new_status)
                    != LESSON_PIPELINE.index(current) + 1):
                raise ValueError(
                    "a lesson must go %s next, not %s" % (
                        LESSON_PIPELINE[LESSON_PIPELINE.index(current) + 1],
                        new_status))
        history = json.loads(lesson["history"])
        history.append([new_status, _now(), note])
        self._run("UPDATE lessons SET status=?,history=? WHERE id=?",
                  (new_status, json.dumps(history), lesson_id))

    def lessons(self, status=None):
        if status:
            return self._all("SELECT * FROM lessons WHERE status=?",
                             (status,))
        return self._all("SELECT * FROM lessons")

    def approved_lessons(self):
        """The only lessons the live bot is allowed to use."""
        return self.lessons("approved")

    # ---------------------------------------------------------- progress
    def counts(self):
        one = lambda sql: self._all(sql)[0]["n"]
        replayed = one("SELECT COUNT(*) n FROM lessons WHERE status IN "
                       "('replayed','demo_tested','approved')")
        demo = one("SELECT COUNT(*) n FROM lessons WHERE status IN "
                   "('demo_tested','approved')")
        return {
            "cases": one("SELECT COUNT(*) n FROM cases"),
            "scans_with_outcome": one(
                "SELECT COUNT(*) n FROM scans WHERE outcome IS NOT NULL"),
            "closed_trades": one(
                "SELECT COUNT(*) n FROM trades WHERE status='closed'"),
            "lessons_replayed": replayed,
            "lessons_demo_tested": demo,
        }

    def progress(self):
        """Learning progress, 0 to 100. Starts at 0 with an empty memory
        and only reaches 100 when every target is met with real data."""
        counts = self.counts()
        parts = {k: min(counts[k] / float(t), 1.0)
                 for k, t in PROGRESS_TARGETS.items()}
        return {
            "percent": round(100 * sum(parts.values()) / len(parts), 1),
            "counts": counts,
            "targets": dict(PROGRESS_TARGETS),
        }

    # ------------------------------------------------- backup / restore
    def is_empty(self):
        """True when nothing has been recorded yet."""
        for table in ("scans", "trades", "cases", "lessons"):
            if self._all("SELECT COUNT(*) n FROM %s" % table)[0]["n"]:
                return False
        return True

    def snapshot_bytes(self):
        """A consistent, gzip-compressed copy of the whole memory."""
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            with self._lock:
                dest = sqlite3.connect(tmp)
                try:
                    self._db.backup(dest)
                finally:
                    dest.close()
            with open(tmp, "rb") as handle:
                return gzip.compress(handle.read())
        finally:
            os.remove(tmp)

    def restore_bytes(self, data):
        """Replace this memory with a snapshot. Used only when the
        current memory is empty (see memory_backup.restore_if_empty)."""
        raw = gzip.decompress(data)
        if not raw.startswith(b"SQLite format 3\x00"):
            raise ValueError("backup is not a valid memory file")
        tmp = self.path + ".restore"
        with open(tmp, "wb") as handle:
            handle.write(raw)
        with self._lock:
            self._db.close()
            os.replace(tmp, self.path)
            self._db = sqlite3.connect(self.path, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
        self._create()

    def close(self):
        with self._lock:
            self._db.close()
