from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable


_COMMAND_TERMINAL_STATUSES = {"succeeded", "failed", "expired"}


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def json_loads(value: str | None, fallback: Any = None) -> Any:
    if value is None:
        return fallback
    try:
        return json.loads(value)
    except Exception:
        return fallback


@dataclass(frozen=True)
class AgentCommand:
    id: int
    command_key: str
    action: str
    account_id: str
    payload: dict[str, Any]
    status: str
    priority: int
    attempts: int
    max_attempts: int
    hard_timeout_seconds: float
    created_at: str
    updated_at: str
    claimed_at: str | None
    running_deadline_at: str | None
    completed_at: str | None
    expires_at: str | None
    error_code: str | None
    error_message: str | None
    result: dict[str, Any] | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "AgentCommand":
        return cls(
            id=int(row["id"]),
            command_key=str(row["command_key"]),
            action=str(row["action"]),
            account_id=str(row["account_id"]),
            payload=json_loads(row["payload_json"], {}) or {},
            status=str(row["status"]),
            priority=int(row["priority"]),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            hard_timeout_seconds=float(row["hard_timeout_seconds"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            claimed_at=row["claimed_at"],
            running_deadline_at=row["running_deadline_at"],
            completed_at=row["completed_at"],
            expires_at=row["expires_at"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            result=json_loads(row["result_json"], None),
        )


class AgentStore:
    def __init__(self, db_path: str, *, busy_timeout_ms: int = 3000) -> None:
        self.db_path = os.path.abspath(db_path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self.init_db()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=max(self.busy_timeout_ms / 1000.0, 0.1),
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def init_db(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_state (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_commands (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  command_key TEXT NOT NULL UNIQUE,
                  action TEXT NOT NULL,
                  account_id TEXT NOT NULL,
                  payload_json TEXT NOT NULL,
                  status TEXT NOT NULL,
                  priority INTEGER NOT NULL DEFAULT 100,
                  attempts INTEGER NOT NULL DEFAULT 0,
                  max_attempts INTEGER NOT NULL DEFAULT 3,
                  hard_timeout_seconds REAL NOT NULL DEFAULT 15.0,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  claimed_at TEXT,
                  running_deadline_at TEXT,
                  completed_at TEXT,
                  expires_at TEXT,
                  error_code TEXT,
                  error_message TEXT,
                  result_json TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_commands_status_priority
                ON agent_commands(status, priority, id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_commands_account_action
                ON agent_commands(account_id, action, created_at)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_order_map (
                  account_id TEXT NOT NULL,
                  client_order_id TEXT NOT NULL,
                  provider_order_id TEXT,
                  command_id INTEGER,
                  symbol TEXT,
                  order_side TEXT,
                  requested_quantity INTEGER,
                  limit_price REAL,
                  status TEXT NOT NULL,
                  raw_order_json TEXT,
                  last_result_json TEXT,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY(account_id, client_order_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_order_map_provider
                ON agent_order_map(account_id, provider_order_id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_order_events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  account_id TEXT,
                  provider_order_id TEXT,
                  client_order_id TEXT,
                  event_type TEXT NOT NULL,
                  payload_json TEXT NOT NULL,
                  created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_order_events_provider
                ON agent_order_events(account_id, provider_order_id, created_at)
                """
            )

    def mark_started(
        self,
        *,
        strategy_id: str | None,
        serv_addr: str | None,
        mode: str,
        pid: int | None = None,
    ) -> None:
        pid_value = str(pid if pid is not None else os.getpid())
        self.set_state_many(
            {
                "started_at": utcnow_iso(),
                "heartbeat_at": utcnow_iso(),
                "agent_pid": pid_value,
                "strategy_id": strategy_id or "",
                "serv_addr": serv_addr or "",
                "mode": mode,
                "last_error": "",
            }
        )

    def heartbeat(self) -> None:
        self.set_state("heartbeat_at", utcnow_iso())

    def set_last_error(self, value: str) -> None:
        self.set_state("last_error", value)

    def set_state(self, key: str, value: str) -> None:
        self.set_state_many({key: value})

    def set_state_many(self, values: dict[str, str]) -> None:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for key, value in values.items():
                conn.execute(
                    """
                    INSERT INTO agent_state(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                      value=excluded.value,
                      updated_at=excluded.updated_at
                    """,
                    (key, str(value), now),
                )
            conn.execute("COMMIT")

    def get_state(self) -> dict[str, Any]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT key, value, updated_at FROM agent_state ORDER BY key"
            ).fetchall()
        return {row["key"]: {"value": row["value"], "updated_at": row["updated_at"]} for row in rows}

    def is_heartbeat_stale(self, stale_seconds: float) -> bool:
        heartbeat = self.get_state().get("heartbeat_at")
        heartbeat_at = parse_iso_datetime(heartbeat.get("value") if heartbeat else None)
        if heartbeat_at is None:
            return True
        return datetime.now(timezone.utc) - heartbeat_at > timedelta(seconds=stale_seconds)

    def enqueue_command(
        self,
        *,
        command_key: str,
        action: str,
        account_id: str,
        payload: dict[str, Any],
        priority: int = 100,
        max_attempts: int = 3,
        hard_timeout_seconds: float = 15.0,
        expires_at: str | None = None,
    ) -> AgentCommand:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR IGNORE INTO agent_commands(
                  command_key, action, account_id, payload_json, status,
                  priority, attempts, max_attempts, hard_timeout_seconds,
                  created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, 'pending', ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    command_key,
                    action,
                    account_id,
                    json_dumps(payload),
                    int(priority),
                    int(max_attempts),
                    float(hard_timeout_seconds),
                    now,
                    now,
                    expires_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM agent_commands WHERE command_key=?",
                (command_key,),
            ).fetchone()
            conn.execute("COMMIT")
        return AgentCommand.from_row(row)

    def get_command(self, command_id: int) -> AgentCommand | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_commands WHERE id=?", (int(command_id),)
            ).fetchone()
        return AgentCommand.from_row(row) if row else None

    def get_command_by_key(self, command_key: str) -> AgentCommand | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_commands WHERE command_key=?", (command_key,)
            ).fetchone()
        return AgentCommand.from_row(row) if row else None

    def wait_for_command(
        self,
        command_id: int,
        *,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> AgentCommand | None:
        deadline = time.monotonic() + max(float(timeout_seconds), 0.0)
        while True:
            command = self.get_command(command_id)
            if command is None or command.status in _COMMAND_TERMINAL_STATUSES:
                return command
            if time.monotonic() >= deadline:
                return command
            time.sleep(max(float(poll_interval_seconds), 0.01))

    def claim_pending(self, *, limit: int = 1) -> list[AgentCommand]:
        now = utcnow_iso()
        claimed: list[AgentCommand] = []
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT * FROM agent_commands
                WHERE status='pending'
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY priority ASC, id ASC
                LIMIT ?
                """,
                (now, int(limit)),
            ).fetchall()
            for row in rows:
                deadline = (
                    datetime.now(timezone.utc)
                    + timedelta(seconds=float(row["hard_timeout_seconds"]))
                ).isoformat()
                conn.execute(
                    """
                    UPDATE agent_commands
                    SET status='running', claimed_at=?, running_deadline_at=?, updated_at=?
                    WHERE id=? AND status='pending'
                    """,
                    (now, deadline, now, int(row["id"])),
                )
                updated = conn.execute(
                    "SELECT * FROM agent_commands WHERE id=?", (int(row["id"]),)
                ).fetchone()
                if updated is not None and updated["status"] == "running":
                    claimed.append(AgentCommand.from_row(updated))
            conn.execute("COMMIT")
        return claimed

    def expire_pending(self) -> int:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                UPDATE agent_commands
                SET status='expired', updated_at=?, completed_at=?, error_code='expired',
                    error_message='command expired before execution'
                WHERE status IN ('pending','running') AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (now, now, now),
            )
            conn.execute("COMMIT")
        return int(cursor.rowcount or 0)

    def recover_stale_running(self, *, max_running_seconds: float | None = None) -> dict[str, int]:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        stale_before = now
        if max_running_seconds is not None:
            stale_before = (now_dt - timedelta(seconds=float(max_running_seconds))).isoformat()
        recovered = 0
        failed = 0
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT * FROM agent_commands
                WHERE status='running'
                  AND (running_deadline_at IS NULL OR running_deadline_at < ? OR claimed_at < ?)
                ORDER BY id ASC
                """,
                (now, stale_before),
            ).fetchall()
            for row in rows:
                attempts = int(row["attempts"] or 0) + 1
                if attempts < int(row["max_attempts"] or 1):
                    conn.execute(
                        """
                        UPDATE agent_commands
                        SET status='pending', attempts=?, claimed_at=NULL,
                            running_deadline_at=NULL, updated_at=?,
                            error_code=NULL, error_message=NULL
                        WHERE id=?
                        """,
                        (attempts, now, int(row["id"])),
                    )
                    recovered += 1
                else:
                    conn.execute(
                        """
                        UPDATE agent_commands
                        SET status='failed', attempts=?, completed_at=?, updated_at=?,
                            error_code='max_attempts_exceeded',
                            error_message='stale running command exceeded max attempts'
                        WHERE id=?
                        """,
                        (attempts, now, now, int(row["id"])),
                    )
                    failed += 1
            conn.execute("COMMIT")
        return {"recovered": recovered, "failed": failed}

    def complete_command(self, command_id: int, result: dict[str, Any]) -> AgentCommand | None:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE agent_commands
                SET status='succeeded', completed_at=?, updated_at=?,
                    result_json=?, error_code=NULL, error_message=NULL
                WHERE id=?
                """,
                (now, now, json_dumps(result), int(command_id)),
            )
            row = conn.execute(
                "SELECT * FROM agent_commands WHERE id=?", (int(command_id),)
            ).fetchone()
            conn.execute("COMMIT")
        return AgentCommand.from_row(row) if row else None

    def fail_command(
        self,
        command_id: int,
        *,
        error_code: str,
        error_message: str,
        result: dict[str, Any] | None = None,
    ) -> AgentCommand | None:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE agent_commands
                SET status='failed', completed_at=?, updated_at=?,
                    error_code=?, error_message=?, result_json=?
                WHERE id=?
                """,
                (
                    now,
                    now,
                    error_code,
                    error_message,
                    json_dumps(result) if result is not None else None,
                    int(command_id),
                ),
            )
            row = conn.execute(
                "SELECT * FROM agent_commands WHERE id=?", (int(command_id),)
            ).fetchone()
            conn.execute("COMMIT")
        return AgentCommand.from_row(row) if row else None

    def insert_order_map_if_absent(
        self,
        *,
        account_id: str,
        client_order_id: str,
        command_id: int,
        symbol: str,
        order_side: str,
        requested_quantity: int,
        limit_price: float | None,
        status: str = "pending",
    ) -> dict[str, Any]:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR IGNORE INTO agent_order_map(
                  account_id, client_order_id, command_id, symbol, order_side,
                  requested_quantity, limit_price, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    client_order_id,
                    int(command_id),
                    symbol,
                    order_side,
                    int(requested_quantity),
                    limit_price,
                    status,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM agent_order_map
                WHERE account_id=? AND client_order_id=?
                """,
                (account_id, client_order_id),
            ).fetchone()
            conn.execute("COMMIT")
        return self._order_map_from_row(row)

    def upsert_order_map(
        self,
        *,
        account_id: str,
        client_order_id: str,
        provider_order_id: str | None = None,
        command_id: int | None = None,
        symbol: str | None = None,
        order_side: str | None = None,
        requested_quantity: int | None = None,
        limit_price: float | None = None,
        status: str | None = None,
        raw_order: dict[str, Any] | None = None,
        last_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO agent_order_map(
                  account_id, client_order_id, provider_order_id, command_id, symbol,
                  order_side, requested_quantity, limit_price, status, raw_order_json,
                  last_result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, client_order_id) DO UPDATE SET
                  provider_order_id=COALESCE(excluded.provider_order_id, agent_order_map.provider_order_id),
                  command_id=COALESCE(excluded.command_id, agent_order_map.command_id),
                  symbol=COALESCE(excluded.symbol, agent_order_map.symbol),
                  order_side=COALESCE(excluded.order_side, agent_order_map.order_side),
                  requested_quantity=COALESCE(excluded.requested_quantity, agent_order_map.requested_quantity),
                  limit_price=COALESCE(excluded.limit_price, agent_order_map.limit_price),
                  status=COALESCE(excluded.status, agent_order_map.status),
                  raw_order_json=COALESCE(excluded.raw_order_json, agent_order_map.raw_order_json),
                  last_result_json=COALESCE(excluded.last_result_json, agent_order_map.last_result_json),
                  updated_at=excluded.updated_at
                """,
                (
                    account_id,
                    client_order_id,
                    provider_order_id,
                    command_id,
                    symbol,
                    order_side,
                    requested_quantity,
                    limit_price,
                    status or "pending",
                    json_dumps(raw_order) if raw_order is not None else None,
                    json_dumps(last_result) if last_result is not None else None,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM agent_order_map
                WHERE account_id=? AND client_order_id=?
                """,
                (account_id, client_order_id),
            ).fetchone()
            conn.execute("COMMIT")
        return self._order_map_from_row(row)

    def find_order_map(
        self,
        *,
        account_id: str,
        client_order_id: str | None = None,
        provider_order_id: str | None = None,
    ) -> dict[str, Any] | None:
        if not client_order_id and not provider_order_id:
            return None
        with self.connect() as conn:
            if client_order_id:
                row = conn.execute(
                    """
                    SELECT * FROM agent_order_map
                    WHERE account_id=? AND client_order_id=?
                    """,
                    (account_id, client_order_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM agent_order_map
                    WHERE account_id=? AND provider_order_id=?
                    ORDER BY updated_at DESC LIMIT 1
                    """,
                    (account_id, provider_order_id),
                ).fetchone()
        return self._order_map_from_row(row) if row else None

    def list_order_maps(
        self,
        *,
        account_id: str | None = None,
        client_order_id: str | None = None,
        provider_order_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if account_id:
            clauses.append("account_id=?")
            params.append(account_id)
        if client_order_id:
            clauses.append("client_order_id=?")
            params.append(client_order_id)
        if provider_order_id:
            clauses.append("provider_order_id=?")
            params.append(provider_order_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM agent_order_map
                {where}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._order_map_from_row(row) for row in rows]

    def insert_order_event(
        self,
        *,
        event_type: str,
        payload: dict[str, Any],
        account_id: str | None = None,
        provider_order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> int:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                INSERT INTO agent_order_events(
                  account_id, provider_order_id, client_order_id, event_type,
                  payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    provider_order_id,
                    client_order_id,
                    event_type,
                    json_dumps(payload),
                    now,
                ),
            )
            conn.execute("COMMIT")
        return int(cursor.lastrowid or 0)

    def cleanup_expired_events(self, *, retention_days: int) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=int(retention_days))).isoformat()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM agent_order_events WHERE created_at < ?", (cutoff,)
            )
            conn.execute("COMMIT")
        return int(cursor.rowcount or 0)

    def list_commands(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM agent_commands
                    WHERE status=?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM agent_commands
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
        return [self._command_to_dict(AgentCommand.from_row(row)) for row in rows]

    @staticmethod
    def _command_to_dict(command: AgentCommand) -> dict[str, Any]:
        return {
            "id": command.id,
            "command_key": command.command_key,
            "action": command.action,
            "account_id": command.account_id,
            "payload": command.payload,
            "status": command.status,
            "priority": command.priority,
            "attempts": command.attempts,
            "max_attempts": command.max_attempts,
            "hard_timeout_seconds": command.hard_timeout_seconds,
            "created_at": command.created_at,
            "updated_at": command.updated_at,
            "claimed_at": command.claimed_at,
            "running_deadline_at": command.running_deadline_at,
            "completed_at": command.completed_at,
            "expires_at": command.expires_at,
            "error_code": command.error_code,
            "error_message": command.error_message,
            "result": command.result,
        }

    @staticmethod
    def _order_map_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "account_id": row["account_id"],
            "client_order_id": row["client_order_id"],
            "provider_order_id": row["provider_order_id"],
            "command_id": row["command_id"],
            "symbol": row["symbol"],
            "order_side": row["order_side"],
            "requested_quantity": row["requested_quantity"],
            "limit_price": row["limit_price"],
            "status": row["status"],
            "raw_order": json_loads(row["raw_order_json"], None),
            "last_result": json_loads(row["last_result_json"], None),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
