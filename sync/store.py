"""SQLite state: runs, proposals and their decisions, the write audit log, and
the ownership history. This file is the system's memory between daily runs.

Idempotency lives here. A proposal's fingerprint is a hash of WHAT it would
change (case + accounts + field values), never of the run that produced it, so
tomorrow's run maps the same finding onto the same row instead of a new one.
"""
import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, status TEXT,
  locations INTEGER, accounts INTEGER, stats_json TEXT, warnings_json TEXT, report_json TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS proposals (
  id INTEGER PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, case_key TEXT NOT NULL,
  title TEXT, subtitle TEXT, tags_json TEXT, confidence TEXT, summary TEXT,
  reasons_json TEXT, evidence_json TEXT, actions_json TEXT,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | applied | rejected | failed | superseded
  created_run INTEGER, last_seen_run INTEGER, created_at TEXT, decided_at TEXT, decision_note TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY, ts TEXT, proposal_id INTEGER, method TEXT, path TEXT,
  body_json TEXT, http_status INTEGER, response_json TEXT);
CREATE TABLE IF NOT EXISTS ownership_history (
  id INTEGER PRIMARY KEY, account_id TEXT, event TEXT, former_name TEXT, current_name TEXT,
  former_parent TEXT, current_parent TEXT, related_account_id TEXT, detail TEXT,
  detected_at TEXT, applied_at TEXT, proposal_id INTEGER, source_url TEXT);
CREATE TABLE IF NOT EXISTS locations (slug TEXT PRIMARY KEY, json TEXT, first_seen_run INTEGER, last_seen_run INTEGER);
"""
JSON_COLUMNS = ("tags", "reasons", "evidence", "actions")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _any_written(actions_json):
    return any(action.get("done") for action in json.loads(actions_json or "[]"))


def fingerprint(case):
    core = [case["case_key"]] + [
        [a["op"], a.get("account_id") or a.get("ref"),
         sorted((k, v) for k, v in a["fields"].items() if k != "note")]  # notes carry dates, not identity
        for a in case["actions"]]
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:20]


class Store:
    def __init__(self, path=None):
        path = path or config.DB_PATH
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ------------------------------------------------------------ runs ----
    def start_run(self):
        with self.db:
            return self.db.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (now(),)).lastrowid

    def finish_run(self, run_id, status, locations=0, accounts=0, stats=None, warnings=None, report=None, error=None):
        with self.db:
            self.db.execute(
                "UPDATE runs SET finished_at=?, status=?, locations=?, accounts=?, stats_json=?, warnings_json=?, "
                "report_json=?, error=? WHERE id=?",
                (now(), status, locations, accounts, json.dumps(stats or {}), json.dumps(warnings or []),
                 json.dumps(report or []), error, run_id))

    def last_good_run(self):
        row = self.db.execute("SELECT * FROM runs WHERE status='ok' ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def save_locations(self, run_id, locations):
        with self.db:
            for location in locations:
                self.db.execute(
                    "INSERT INTO locations (slug, json, first_seen_run, last_seen_run) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(slug) DO UPDATE SET json=excluded.json, last_seen_run=excluded.last_seen_run",
                    (location["slug"], json.dumps(location), run_id, run_id))

    def missing_locations(self, run_id, current_slugs):
        """Names of locations that were on the website in run `run_id` and are not in today's scrape."""
        rows = self.db.execute("SELECT slug, json FROM locations WHERE last_seen_run=?", (run_id,)).fetchall()
        return sorted(json.loads(r["json"])["name"] for r in rows if r["slug"] not in current_slugs)

    # ------------------------------------------------------- proposals ----
    def sync_cases(self, run_id, cases):
        """Fold this run's findings into the queue. Returns counts for the run log."""
        stats = {"new": 0, "still_pending": 0, "already_decided": 0, "reopened": 0, "superseded": 0}
        seen = set()
        with self.db:
            for case in cases:
                if not case["actions"]:
                    continue
                fp = fingerprint(case)
                seen.add(fp)
                fresh = (case["title"], case["subtitle"], json.dumps(case["tags"]), case["confidence"], case["summary"],
                         json.dumps(case["reasons"]), json.dumps(case["evidence"]), json.dumps(case["actions"]), run_id)
                row = self.db.execute("SELECT id, status, decided_at, actions_json FROM proposals WHERE fingerprint=?", (fp,)).fetchone()
                if row is None:
                    self.db.execute(
                        "INSERT INTO proposals (title, subtitle, tags_json, confidence, summary, reasons_json, evidence_json, "
                        "actions_json, last_seen_run, fingerprint, case_key, created_run, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        fresh + (fp, case["case_key"], run_id, now()))
                    stats["new"] += 1
                elif row["status"] in ("pending", "superseded"):
                    self.db.execute(
                        "UPDATE proposals SET title=?, subtitle=?, tags_json=?, confidence=?, summary=?, reasons_json=?, "
                        "evidence_json=?, actions_json=?, last_seen_run=?, status='pending' WHERE id=?", fresh + (row["id"],))
                    stats["still_pending"] += 1
                elif row["status"] == "applied":
                    # We wrote this once and the CRM no longer shows it: someone reverted it. Ask again.
                    case["reasons"].insert(0, f"Applied on {row['decided_at']} but the CRM no longer reflects it. Proposed again.")
                    self.db.execute(
                        "UPDATE proposals SET reasons_json=?, evidence_json=?, actions_json=?, last_seen_run=?, status='pending', "
                        "decided_at=NULL WHERE id=?",
                        (json.dumps(case["reasons"]), json.dumps(case["evidence"]), json.dumps(case["actions"]), run_id, row["id"]))
                    stats["reopened"] += 1
                elif row["status"] == "failed" and not _any_written(row["actions_json"]):
                    # A failed write is not a decision. Nothing landed, so rebuild the plan from today's data and ask again.
                    self.db.execute(
                        "UPDATE proposals SET title=?, subtitle=?, tags_json=?, confidence=?, summary=?, reasons_json=?, "
                        "evidence_json=?, actions_json=?, last_seen_run=?, status='pending', decided_at=NULL WHERE id=?", fresh + (row["id"],))
                    stats["still_pending"] += 1
                elif row["status"] == "failed":
                    # Partly written: keep the saved progress so Retry finishes the remaining steps.
                    self.db.execute("UPDATE proposals SET last_seen_run=? WHERE id=?", (run_id, row["id"]))
                    stats["still_pending"] += 1
                else:  # rejected: a person decided, do not ask again
                    self.db.execute("UPDATE proposals SET last_seen_run=? WHERE id=?", (run_id, row["id"]))
                    stats["already_decided"] += 1
            # Pending proposals the data no longer supports (CRM or website changed underneath them).
            for row in self.db.execute("SELECT id, fingerprint, status, actions_json FROM proposals WHERE status IN ('pending', 'failed')").fetchall():
                if row["fingerprint"] not in seen and not (row["status"] == "failed" and _any_written(row["actions_json"])):
                    self.db.execute("UPDATE proposals SET status='superseded', error='No longer supported by current data' WHERE id=?", (row["id"],))
                    stats["superseded"] += 1
        return stats

    def _decode(self, row):
        item = dict(row)
        for column in JSON_COLUMNS:
            item[column] = json.loads(item.pop(column + "_json") or "null")
        return item

    def get_proposal(self, proposal_id):
        row = self.db.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        return self._decode(row) if row else None

    def list_proposals(self):
        order = "CASE confidence WHEN 'low' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, title"
        return [self._decode(r) for r in self.db.execute(f"SELECT * FROM proposals ORDER BY {order}")]

    def save_progress(self, proposal_id, actions, evidence=None, summary=None, reasons=None):
        with self.db:
            self.db.execute("UPDATE proposals SET actions_json=? WHERE id=?", (json.dumps(actions), proposal_id))
            if evidence is not None:
                self.db.execute("UPDATE proposals SET evidence_json=?, summary=?, reasons_json=? WHERE id=?",
                                (json.dumps(evidence), summary, json.dumps(reasons), proposal_id))

    def decide(self, proposal_id, status, note="", error=None):
        with self.db:
            self.db.execute("UPDATE proposals SET status=?, decided_at=?, decision_note=?, error=? WHERE id=?",
                            (status, now(), note, error, proposal_id))

    # ------------------------------------------------- audit + history ----
    def audit(self, proposal_id, method, path, body, status, response):
        with self.db:
            self.db.execute(
                "INSERT INTO audit (ts, proposal_id, method, path, body_json, http_status, response_json) VALUES (?,?,?,?,?,?,?)",
                (now(), proposal_id, method, path, json.dumps(body), status, json.dumps(response)[:4000]))

    def add_history(self, **row):
        columns = ", ".join(row)
        with self.db:
            self.db.execute(f"INSERT INTO ownership_history ({columns}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))

    def snapshot(self):
        """Everything the review app shows, in one read."""
        last = self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        good = self.last_good_run()
        audit = {}
        for row in self.db.execute("SELECT * FROM audit ORDER BY id"):
            audit.setdefault(row["proposal_id"], []).append(
                {"ts": row["ts"], "method": row["method"], "path": row["path"], "status": row["http_status"],
                 "body": json.loads(row["body_json"])})
        return {
            "last_run": dict(last) if last else None,
            "last_good_run": {k: good[k] for k in ("id", "started_at", "finished_at", "locations", "accounts")} | {
                "stats": json.loads(good["stats_json"]), "warnings": json.loads(good["warnings_json"])} if good else None,
            "clean": json.loads(good["report_json"]) if good else [],
            "proposals": self.list_proposals(),
            "audit": audit,
            "history": [dict(r) for r in self.db.execute("SELECT * FROM ownership_history ORDER BY id DESC")],
            "run_count": self.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
        }
