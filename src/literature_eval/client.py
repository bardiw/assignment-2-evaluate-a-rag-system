"""Budgeted, cached API access. Every attempted request gets an audit record."""
from datetime import datetime, timezone
from contextlib import contextmanager
import json
from pathlib import Path
import random
import sqlite3
import threading
import time

import httpx

from .config import redact
from .storage import fingerprint
from .storage import read_jsonl


class BudgetExceeded(RuntimeError):
    pass


class EndpointClient:
    RETRYABLE_STATUSES = (429, 502, 503, 504)

    def __init__(self, settings, root: Path, *, budget=900, max_attempts=3,
                 timeout=120, transport=None, sleep=time.sleep):
        if not 1 <= budget <= 900:
            raise ValueError("Request budget must be between 1 and 900")
        if not 1 <= max_attempts <= 4:
            raise ValueError("max_attempts must be between 1 and 4")
        settings.require_endpoint()
        self.settings = settings
        self.root = root
        self.budget = budget
        self.max_attempts = max_attempts
        self.sleep = sleep
        self.lock = threading.RLock()
        self.semaphore = threading.BoundedSemaphore(2)
        (root / ".cache").mkdir(parents=True, exist_ok=True)
        self.db_path = root / ".cache" / "endpoint.sqlite3"
        self.raw_path = root / "data" / "raw" / "endpoint.jsonl"
        self.raw_path.parent.mkdir(parents=True, exist_ok=True)
        self.http = httpx.Client(timeout=timeout, transport=transport, follow_redirects=False)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY, cache_key TEXT, record TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, record TEXT)")
            # Restore the lifetime budget and reusable responses from the audit log.
            if db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0:
                for record in read_jsonl(self.raw_path):
                    serialized = json.dumps(record, ensure_ascii=False)
                    db.execute("INSERT OR IGNORE INTO attempts(id,cache_key,record) VALUES (?,?,?)",
                               (record["request_id"], record["cache_key"], serialized))
                    if record.get("status_code") is not None and record["status_code"] not in (429, 502, 503, 504):
                        db.execute("INSERT OR REPLACE INTO cache VALUES (?,?)",
                                   (record["cache_key"], serialized))

    @contextmanager
    def _db(self):
        connection = sqlite3.connect(self.db_path, timeout=30)
        try:
            with connection:
                yield connection
        finally:
            # SQLite's own context manager commits/rolls back but does not close.
            connection.close()

    def _reserve(self, key):
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
            if count >= self.budget:
                raise BudgetExceeded(f"Persistent endpoint budget of {self.budget} exhausted")
            cursor = db.execute("INSERT INTO attempts(cache_key) VALUES (?)", (key,))
            return cursor.lastrowid

    def request(self, route, payload=None, *, case_id, method="POST", auth="valid",
                variant="default", raw_content=None):
        if route not in ("/v1/context", "/v1/chat/completions"):
            raise ValueError("Only the two assignment routes may be tested")
        if auth not in ("valid", "missing", "invalid"):
            raise ValueError("Unsupported authentication mode")
        key = fingerprint({"endpoint": fingerprint(self.settings.api_base_url),
                           "route": route, "payload": payload, "method": method,
                           "auth": auth, "variant": variant, "raw_content": raw_content})
        # Hold the process lock only for persistence; the semaphore bounds in-flight HTTP.
        with self.lock, self._db() as db:
            cached = db.execute("SELECT record FROM cache WHERE key=?", (key,)).fetchone()
        if cached:
            result = json.loads(cached[0])
            if (result.get("status_code") is not None
                    and result["status_code"] not in self.RETRYABLE_STATUSES):
                return {**result, "cached": True, "case_id": case_id}
        for attempt in range(1, self.max_attempts + 1):
            with self.semaphore:
                attempt_id = self._reserve(key)
                started = datetime.now(timezone.utc).isoformat()
                before = time.perf_counter()
                headers = {"Content-Type": "application/json"}
                if auth != "missing":
                    headers["Authorization"] = "Bearer " + (
                        self.settings.api_key if auth == "valid" else "intentionally-invalid-test-key")
                try:
                    kwargs = {"content": raw_content} if raw_content is not None else {"json": payload}
                    response = self.http.request(method, self.settings.api_base_url + route,
                                                 headers=headers, **kwargs)
                    try:
                        body = response.json()
                    except ValueError:
                        body = response.text
                    status = response.status_code
                    retry_header = response.headers.get("retry-after")
                    error = None
                except httpx.HTTPError as exc:
                    status, body, retry_header = None, None, None
                    error = redact(f"{type(exc).__name__}: {exc}", self.settings.secret_values())
                record = redact({
                    "request_id": attempt_id, "cache_key": key, "case_id": case_id,
                    "route": route, "method": method, "auth_mode": auth, "variant": variant,
                    "request": payload if raw_content is None else {"raw_content": raw_content},
                    "started_at": started, "latency_s": round(time.perf_counter() - before, 6),
                    "status_code": status, "body": body, "error": error, "attempt": attempt,
                }, self.settings.secret_values())
                serialized = json.dumps(record, ensure_ascii=False)
                with self.lock, self._db() as db:
                    db.execute("UPDATE attempts SET record=? WHERE id=?", (serialized, attempt_id))
                    with self.raw_path.open("a", encoding="utf-8") as f:
                        f.write(serialized + "\n")
            if status not in self.RETRYABLE_STATUSES or attempt == self.max_attempts:
                if status is not None and status not in self.RETRYABLE_STATUSES:
                    with self.lock, self._db() as db:
                        db.execute("INSERT OR REPLACE INTO cache VALUES (?, ?)", (key, serialized))
                return {**record, "cached": False}
            delay = 4 * (2 ** (attempt - 1)) + random.uniform(0, 1)
            if retry_header:
                try:
                    delay = max(delay, float(retry_header))
                except ValueError:
                    pass
            self.sleep(min(delay, 60))

    def close(self):
        self.http.close()
