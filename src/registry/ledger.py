"""L2 全局配额账本。

必须是全局单例，不能放在 session 内：多个 session 争抢同一批免费额度，
各记各的账必然会超发。

策略是「预扣 + 结算」：派发前先扣，执行完按实际用量结算，失败则全额退回。
否则并发派发会在结算前一起冲过额度上限。
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from models import QuotaSpec, QuotaSnapshot, QuotaUnit, QuotaWindow


class InsufficientQuota(RuntimeError):
    def __init__(self, provider_id: str, need: float, available: float) -> None:
        super().__init__(f"{provider_id} 额度不足：需 {need}，可用 {available}")
        self.provider_id = provider_id
        self.need = need
        self.available = available


class QuotaLedger:
    """单机 SQLite 实现。后续换 Redis 只需替换本类实现。"""

    _instance: "QuotaLedger | None" = None
    _lock = threading.Lock()

    def __init__(self, db_path: str | Path = "data/ledger.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._mutex = threading.RLock()
        self._init_schema()

    # ------------------------------------------------------------ 单例

    @classmethod
    def instance(cls, db_path: str | Path = "data/ledger.db") -> "QuotaLedger":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls(db_path)
            return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        """仅测试使用。"""
        with cls._lock:
            cls._instance = None

    # ------------------------------------------------------------ schema

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._mutex, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS quota (
                    provider_id  TEXT PRIMARY KEY,
                    unit         TEXT NOT NULL,
                    window       TEXT NOT NULL,
                    limit_value  REAL,
                    remaining    REAL NOT NULL DEFAULT 0,
                    reserved     REAL NOT NULL DEFAULT 0,
                    reset_at     TEXT,
                    updated_at   TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reservation (
                    id           TEXT PRIMARY KEY,
                    provider_id  TEXT NOT NULL,
                    amount       REAL NOT NULL,
                    state        TEXT NOT NULL,
                    created_at   TEXT NOT NULL,
                    settled_at   TEXT,
                    actual       REAL
                );
                CREATE INDEX IF NOT EXISTS idx_res_provider
                    ON reservation(provider_id, state);
                """
            )

    # ------------------------------------------------------------ 注册

    def register(self, provider_id: str, spec: QuotaSpec) -> None:
        """登记额度规格。已存在则只更新上限，不动 remaining。"""
        now = datetime.now(timezone.utc).isoformat()
        limit = spec.limit
        with self._mutex, self._connect() as conn:
            row = conn.execute(
                "SELECT provider_id FROM quota WHERE provider_id = ?", (provider_id,)
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE quota SET unit=?, window=?, limit_value=?, updated_at=? WHERE provider_id=?",
                    (spec.unit.value, spec.window.value, limit, now, provider_id),
                )
            else:
                conn.execute(
                    """INSERT INTO quota
                       (provider_id, unit, window, limit_value, remaining, reserved, reset_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 0, NULL, ?)""",
                    (
                        provider_id,
                        spec.unit.value,
                        spec.window.value,
                        limit,
                        limit if limit is not None else 1e18,  # 不限量用大数占位
                        now,
                    ),
                )

    # ------------------------------------------------------------ 读写

    def available(self, provider_id: str) -> float:
        with self._mutex, self._connect() as conn:
            row = conn.execute(
                "SELECT remaining, reserved FROM quota WHERE provider_id = ?", (provider_id,)
            ).fetchone()
        if not row:
            return 0.0
        return max(0.0, row["remaining"] - row["reserved"])

    def snapshot(self, provider_id: str) -> QuotaSnapshot | None:
        with self._mutex, self._connect() as conn:
            row = conn.execute("SELECT * FROM quota WHERE provider_id = ?", (provider_id,)).fetchone()
        if not row:
            return None
        reset_at = datetime.fromisoformat(row["reset_at"]) if row["reset_at"] else None
        return QuotaSnapshot(
            unit=QuotaUnit(row["unit"]),
            remaining=max(0.0, row["remaining"] - row["reserved"]),
            limit=row["limit_value"],
            reset_at=reset_at,
        )

    # ------------------------------------------------------------ 预扣

    def reserve(self, provider_id: str, amount: float) -> str:
        """预扣。额度不足抛 InsufficientQuota，绝不透支。"""
        amount = max(0.0, amount)
        with self._mutex, self._connect() as conn:
            row = conn.execute(
                "SELECT remaining, reserved FROM quota WHERE provider_id = ?", (provider_id,)
            ).fetchone()
            if not row:
                raise InsufficientQuota(provider_id, amount, 0.0)
            avail = row["remaining"] - row["reserved"]
            if amount > avail:
                raise InsufficientQuota(provider_id, amount, max(0.0, avail))
            rid = uuid.uuid4().hex
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "UPDATE quota SET reserved = reserved + ?, updated_at = ? WHERE provider_id = ?",
                (amount, now, provider_id),
            )
            conn.execute(
                """INSERT INTO reservation (id, provider_id, amount, state, created_at)
                   VALUES (?, ?, ?, 'reserved', ?)""",
                (rid, provider_id, amount, now),
            )
        return rid

    # ------------------------------------------------------------ 结算

    def settle(self, reservation_id: str, actual: float) -> None:
        """按实际用量结算，多扣的退回。actual 可以大于预扣（按实际计费平台）。"""
        actual = max(0.0, actual)
        with self._mutex, self._connect() as conn:
            res = conn.execute(
                "SELECT * FROM reservation WHERE id = ?", (reservation_id,)
            ).fetchone()
            if not res or res["state"] != "reserved":
                return
            now = datetime.now(timezone.utc).isoformat()
            delta = res["amount"] - actual
            conn.execute(
                """UPDATE quota
                   SET reserved = MAX(0, reserved - ?),
                       remaining = MAX(0, remaining - ?),
                       updated_at = ?
                   WHERE provider_id = ?""",
                (res["amount"], actual, now, res["provider_id"]),
            )
            conn.execute(
                "UPDATE reservation SET state='settled', settled_at=?, actual=? WHERE id=?",
                (now, actual, reservation_id),
            )
            _ = delta

    def rollback(self, reservation_id: str) -> None:
        """全额退回，用于执行失败或取消。"""
        with self._mutex, self._connect() as conn:
            res = conn.execute(
                "SELECT * FROM reservation WHERE id = ?", (reservation_id,)
            ).fetchone()
            if not res or res["state"] != "reserved":
                return
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "UPDATE quota SET reserved = MAX(0, reserved - ?), updated_at = ? WHERE provider_id = ?",
                (res["amount"], now, res["provider_id"]),
            )
            conn.execute(
                "UPDATE reservation SET state='rolled_back', settled_at=? WHERE id=?",
                (now, reservation_id),
            )

    # ------------------------------------------------------------ 窗口重置

    def reset_window(self, provider_id: str, at: datetime | None = None) -> None:
        with self._mutex, self._connect() as conn:
            row = conn.execute(
                "SELECT limit_value FROM quota WHERE provider_id = ?", (provider_id,)
            ).fetchone()
            if not row:
                return
            limit = row["limit_value"]
            now = at or datetime.now(timezone.utc)
            conn.execute(
                "UPDATE quota SET remaining = ?, reserved = 0, reset_at = ?, updated_at = ? WHERE provider_id = ?",
                (
                    limit if limit is not None else 1e18,
                    (now.replace(microsecond=0)).isoformat(),
                    now.isoformat(),
                    provider_id,
                ),
            )
