"""SQLite storage: fictitious accounts, sessions, private reports, and the daily model-run counter.

Why a database at all: reports must survive a restart and belong to one account, and
the project-wide daily limit (when one is set) must be counted atomically. One local SQLite file covers both.

Rules:
- Accounts come only from DEMO_ACCOUNTS in .env (fictitious names). Passwords are stored
  as salted PBKDF2 hashes, never in plain text.
- A report is private: every read checks the owner. Another account gets "not found",
  so it cannot even learn the report exists.
- An account becomes "invited" by redeeming INVITE_CODE once. Invited accounts may use
  the paid model, with no per-account daily quota; the only daily cap is project-wide.
- The daily counter resets at midnight UTC.
- Evidence: a live report's citations are the exact API requests that produced its figures.
  Each is saved with the report (request body, retrieval time, raw response bytes and their
  SHA-256), so reopening a report or a citation never calls the network and always shows
  what the answer used. Evidence is read only through its report, which checks the owner.
- One connection, one lock: FastAPI runs requests on several threads, and they all share this
  connection. Every method holds the store's lock for all its database access, and a report is
  saved with its evidence in one transaction under that lock. Model and network calls never
  happen inside the store, so the lock is only held for quick local work.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (username TEXT PRIMARY KEY, salt TEXT, pw_hash TEXT, invited INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, username TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, owner TEXT, created_at TEXT, question TEXT, status TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, model_runs INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS evidence (report_id TEXT, citation_id TEXT, endpoint TEXT, method TEXT,
    request_body TEXT, retrieved_at_utc TEXT, response_sha256 TEXT, response BLOB,
    PRIMARY KEY (report_id, citation_id));
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()


class Store:
    def __init__(self, path: str | Path, demo_accounts: dict[str, str]):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.executescript(SCHEMA)
        for user, pw in demo_accounts.items():
            row = self.db.execute("SELECT salt, pw_hash FROM accounts WHERE username=?", (user,)).fetchone()
            if row and hmac.compare_digest(row["pw_hash"], _hash(pw, row["salt"])):
                continue
            salt = secrets.token_hex(16)
            self.db.execute(
                "INSERT INTO accounts(username, salt, pw_hash) VALUES(?,?,?) "
                "ON CONFLICT(username) DO UPDATE SET salt=excluded.salt, pw_hash=excluded.pw_hash",
                (user, salt, _hash(pw, salt)))

    # accounts and sessions
    def login(self, username: str, password: str) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT salt, pw_hash FROM accounts WHERE username=?", (username,)).fetchone()
        # The slow password hash runs outside the lock so one sign-in does not stall other requests.
        if not row or not hmac.compare_digest(row["pw_hash"], _hash(password, row["salt"])):
            return None
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.db.execute("INSERT INTO sessions VALUES(?,?,?)", (token, username, now()))
        return token

    def logout(self, token: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM sessions WHERE token=?", (token,))

    def user_for_token(self, token: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                "SELECT a.username, a.invited FROM sessions s JOIN accounts a USING(username) WHERE s.token=?",
                (token,)).fetchone()
            return {"username": row["username"], "invited": bool(row["invited"])} if row else None

    def mark_invited(self, username: str) -> None:
        with self.lock:
            self.db.execute("UPDATE accounts SET invited=1 WHERE username=?", (username,))

    # daily project-wide limit
    def model_runs_today(self) -> int:
        with self.lock:
            row = self.db.execute("SELECT model_runs FROM usage WHERE day=?", (now()[:10],)).fetchone()
            return row["model_runs"] if row else 0

    def take_model_run(self, daily_limit: int | None) -> bool:
        """Atomically count one model run; False if the project limit is already used up (None: no limit)."""
        with self.lock:
            day = now()[:10]
            self.db.execute("INSERT OR IGNORE INTO usage(day, model_runs) VALUES(?, 0)", (day,))
            if daily_limit is None:
                cur = self.db.execute("UPDATE usage SET model_runs = model_runs + 1 WHERE day=?", (day,))
            else:
                cur = self.db.execute(
                    "UPDATE usage SET model_runs = model_runs + 1 WHERE day=? AND model_runs < ?", (day, daily_limit))
            return cur.rowcount == 1

    # private reports
    def save_report(self, owner: str, report: dict, evidence: list | tuple = ()) -> str:
        """Save a report and its evidence together; fill in the report's detail paths.

        `evidence` items have citation_id, endpoint, method, request_body, retrieved_at_utc,
        response_bytes and sha256 (see live.Evidence).
        """
        body = deepcopy(report)  # the caller's report changes only after the commit succeeds
        rid = secrets.token_hex(8)
        body["report_id"], body["created_at"] = rid, now()
        for c in body.get("citations", []):
            c["detail_path"] = c["detail_path"].replace("{report_id}", rid)
        with self.lock:
            self.db.execute("BEGIN")
            try:
                self.db.execute("INSERT INTO reports VALUES(?,?,?,?,?,?)",
                                (rid, owner, body["created_at"], body["question"], body["status"], json.dumps(body)))
                for e in evidence:
                    self.db.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?)",
                                    (rid, e.citation_id, e.endpoint, e.method, json.dumps(e.request_body),
                                     e.retrieved_at_utc, e.sha256, e.response_bytes))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        report.clear()
        report.update(body)
        return rid

    def get_evidence(self, rid: str, owner: str, citation_id: str) -> dict | None:
        """One saved request, only if the report belongs to `owner`."""
        with self.lock:
            row = self.db.execute(
                "SELECT e.* FROM evidence e JOIN reports r ON r.id = e.report_id "
                "WHERE e.report_id=? AND r.owner=? AND e.citation_id=?", (rid, owner, citation_id)).fetchone()
            if not row:
                return None
            return {"citation_id": row["citation_id"], "endpoint": row["endpoint"], "method": row["method"],
                    "request_body": json.loads(row["request_body"]), "retrieved_at_utc": row["retrieved_at_utc"],
                    "response_sha256": row["response_sha256"], "response_bytes": bytes(row["response"])}

    def get_report(self, rid: str, owner: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT body FROM reports WHERE id=? AND owner=?", (rid, owner)).fetchone()
            return json.loads(row["body"]) if row else None

    def list_reports(self, owner: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT id, created_at, question, status FROM reports WHERE owner=? ORDER BY created_at DESC, rowid DESC",
                (owner,)).fetchall()
            return [{"report_id": r["id"], "created_at": r["created_at"], "question": r["question"], "status": r["status"]}
                    for r in rows]
