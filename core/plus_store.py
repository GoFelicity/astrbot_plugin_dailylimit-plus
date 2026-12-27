"""Plus 数据的统一 SQLite 存储。

v3.0.0-plus.2 起，Plus 的 VIP/订单、token 统计、用户条款签署状态改用 SQLite
（WAL + busy_timeout + 线程锁）；v3.0.0-plus.3 起存在**独立的** ``plus.sqlite3``，
与上游额度库 ``dailylimit.sqlite3`` 分开，任一方损坏不会互相拖垮。
不再使用 ``user_data.json`` / ``token_stats.json`` / ``user_terms.json``。

旧 JSON 文件在首次打开时由 ``import_legacy_json()`` 一次性导入（``plus_meta``
里的标记保证幂等），原文件保留不删，作为升级前的备份。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_PLUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS plus_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plus_user (
    user_id     TEXT PRIMARY KEY,
    daily_limit INTEGER NOT NULL DEFAULT 0,
    limit_override INTEGER,
    remaining   INTEGER NOT NULL DEFAULT 0,
    last_reset  TEXT NOT NULL DEFAULT '',
    vip_level   TEXT NOT NULL DEFAULT 'normal',
    vip_expire  TEXT
);
CREATE TABLE IF NOT EXISTS plus_order (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id  TEXT NOT NULL,
    order_id TEXT NOT NULL,
    UNIQUE(user_id, order_id)
);
CREATE TABLE IF NOT EXISTS plus_token_daily (
    user_id TEXT NOT NULL,
    day     TEXT NOT NULL,
    input   INTEGER NOT NULL DEFAULT 0,
    output  INTEGER NOT NULL DEFAULT 0,
    total   INTEGER NOT NULL DEFAULT 0,
    calls   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS plus_token_monthly (
    user_id TEXT NOT NULL,
    month   TEXT NOT NULL,
    input   INTEGER NOT NULL DEFAULT 0,
    output  INTEGER NOT NULL DEFAULT 0,
    total   INTEGER NOT NULL DEFAULT 0,
    calls   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, month)
);
CREATE TABLE IF NOT EXISTS plus_terms (
    scope_id TEXT PRIMARY KEY,
    status   TEXT NOT NULL DEFAULT '',
    prompted INTEGER NOT NULL DEFAULT 0,
    revision TEXT NOT NULL DEFAULT ''
);
"""

_USER_FIELDS = (
    "daily_limit",
    "limit_override",
    "remaining",
    "last_reset",
    "vip_level",
    "vip_expire",
)
_TOKEN_COLUMNS = "input, output, total, calls"
_MAX_ORDERS_PER_USER = 500

_LEGACY_USER_FLAG = "legacy_user_json"
_LEGACY_TOKEN_FLAG = "legacy_token_json"
_LEGACY_TERMS_FLAG = "legacy_terms_json"
_SAME_DB_FLAG = "legacy_same_db"


def _read_json(path: Path) -> Any:
    """读 JSON 文件；缺失或损坏返回 None（导入永远不阻断启动）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_opt_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class PlusStore:
    """Plus 业务数据的同步 SQLite 访问层（线程安全）。

    与上游 ``Store``（aiosqlite）共用同一个数据库文件，但保持自己的同步连接：
    VIP 限额解析等回调是同步接口，不需要在事件循环里 await。
    """

    def __init__(self, plugin, db_path: str | Path):
        self.plugin = plugin
        self._path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------------
    # 连接 / 事务
    # ------------------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    def open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self._path), timeout=5.0, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_PLUS_SCHEMA)
            # plus.3 的 plus_user 没有 limit_override 列：就地补齐（旧行=NULL）
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(plus_user)").fetchall()
            }
            if "limit_override" not in columns:
                conn.execute(
                    "ALTER TABLE plus_user ADD COLUMN limit_override INTEGER"
                )
            conn.commit()
            self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            db = self._db()
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise

    # ------------------------------------------------------------------
    # meta
    # ------------------------------------------------------------------

    def meta_get(self, key: str) -> str | None:
        with self._lock:
            row = self._db().execute(
                "SELECT value FROM plus_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else None

    def meta_set(self, key: str, value: str) -> None:
        with self._lock:
            db = self._db()
            db.execute(
                "INSERT INTO plus_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            db.commit()

    # ------------------------------------------------------------------
    # VIP 用户 / 订单
    # ------------------------------------------------------------------

    def get_user(self, user_id: str | int) -> dict[str, Any] | None:
        with self._lock:
            row = self._db().execute(
                "SELECT daily_limit, limit_override, remaining, last_reset, "
                "vip_level, vip_expire "
                "FROM plus_user WHERE user_id = ?",
                (str(user_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "daily_limit": int(row["daily_limit"]),
            "limit_override": (
                int(row["limit_override"])
                if row["limit_override"] is not None
                else None
            ),
            "remaining": int(row["remaining"]),
            "last_reset": str(row["last_reset"]),
            "vip_level": str(row["vip_level"]),
            "vip_expire": row["vip_expire"],
        }

    def _write_user(self, db: sqlite3.Connection, user_id: str, data: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO plus_user"
            " (user_id, daily_limit, limit_override, remaining, last_reset, "
            " vip_level, vip_expire) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            " daily_limit = excluded.daily_limit,"
            " limit_override = excluded.limit_override,"
            " remaining = excluded.remaining,"
            " last_reset = excluded.last_reset,"
            " vip_level = excluded.vip_level,"
            " vip_expire = excluded.vip_expire",
            (
                str(user_id),
                _as_int(data.get("daily_limit"), 0),
                _as_opt_int(data.get("limit_override")),
                _as_int(data.get("remaining"), 0),
                str(data.get("last_reset") or ""),
                str(data.get("vip_level") or "normal"),
                data.get("vip_expire"),
            ),
        )

    def upsert_user(self, user_id: str | int, data: dict[str, Any]) -> None:
        """整行写入用户数据（缺失字段用中性默认值）。"""
        with self._lock:
            db = self._db()
            self._write_user(db, str(user_id), data)
            db.commit()

    def update_user(self, user_id: str | int, updates: dict[str, Any]) -> dict[str, Any]:
        """只更新指定字段并返回更新后的完整用户数据（缺失则新建）。"""
        with self._lock:
            uid = str(user_id)
            user = self.get_user(uid)
            if user is None:
                user = {
                    "daily_limit": 0,
                    "limit_override": None,
                    "remaining": 0,
                    "last_reset": "",
                    "vip_level": "normal",
                    "vip_expire": None,
                }
            for key in _USER_FIELDS:
                if key in updates:
                    user[key] = updates[key]
            self.upsert_user(uid, user)
            return user

    def all_users(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._db().execute(
                "SELECT user_id, daily_limit, limit_override, remaining, last_reset, "
                "vip_level, vip_expire FROM plus_user"
            ).fetchall()
        return {
            str(row["user_id"]): {
                "daily_limit": int(row["daily_limit"]),
                "limit_override": (
                    int(row["limit_override"])
                    if row["limit_override"] is not None
                    else None
                ),
                "remaining": int(row["remaining"]),
                "last_reset": str(row["last_reset"]),
                "vip_level": str(row["vip_level"]),
                "vip_expire": row["vip_expire"],
            }
            for row in rows
        }

    # ------------------------------------------------------------------
    # 管理台（admin_page.py）用的查询/编辑
    # ------------------------------------------------------------------

    def admin_stats(self) -> dict[str, Any]:
        """计数摘要（用户数、按等级分布、条款记录数）。"""
        with self._lock:
            db = self._db()
            total = int(
                db.execute("SELECT COUNT(*) AS n FROM plus_user").fetchone()["n"]
            )
            rows = db.execute(
                "SELECT vip_level, COUNT(*) AS n FROM plus_user GROUP BY vip_level"
            ).fetchall()
            terms = int(
                db.execute("SELECT COUNT(*) AS n FROM plus_terms").fetchone()["n"]
            )
        return {
            "users": total,
            "by_vip": {str(row["vip_level"]): int(row["n"]) for row in rows},
            "terms": terms,
        }

    def search_users(self, query: str = "", limit: int = 200) -> list[dict[str, Any]]:
        """按 user_id 子串搜索 Plus 用户（管理员编辑台用）。"""
        q = (query or "").strip()
        limit = max(1, min(int(limit), 1000))
        cols = (
            "user_id, daily_limit, limit_override, remaining, last_reset, "
            "vip_level, vip_expire"
        )
        with self._lock:
            db = self._db()
            if q:
                rows = db.execute(
                    f"SELECT {cols} FROM plus_user WHERE user_id LIKE ? "
                    "ORDER BY user_id LIMIT ?",
                    (f"%{q}%", limit),
                ).fetchall()
            else:
                rows = db.execute(
                    f"SELECT {cols} FROM plus_user "
                    "ORDER BY user_id LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "user_id": str(row["user_id"]),
                "daily_limit": int(row["daily_limit"]),
                "limit_override": (
                    int(row["limit_override"])
                    if row["limit_override"] is not None
                    else None
                ),
                "remaining": int(row["remaining"]),
                "last_reset": str(row["last_reset"]),
                "vip_level": str(row["vip_level"]),
                "vip_expire": row["vip_expire"],
            }
            for row in rows
        ]

    def delete_user(self, user_id: str | int) -> bool:
        """删除 Plus 用户及其 token 统计（订单历史保留，防重放）。"""
        uid = str(user_id)
        with self._lock:
            db = self._db()
            cur = db.execute("DELETE FROM plus_user WHERE user_id = ?", (uid,))
            db.execute("DELETE FROM plus_token_daily WHERE user_id = ?", (uid,))
            db.execute("DELETE FROM plus_token_monthly WHERE user_id = ?", (uid,))
            db.commit()
            return (cur.rowcount or 0) > 0

    def token_top(
        self, scope: str, key: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """某天/某月的 token 排行（总量降序）。"""
        table, key_col = self._token_table(scope)
        limit = max(1, min(int(limit), 500))
        with self._lock:
            rows = self._db().execute(
                f"SELECT user_id, input, output, total, calls FROM {table} "
                f"WHERE {key_col} = ? ORDER BY total DESC, user_id LIMIT ?",
                (key, limit),
            ).fetchall()
        return [
            {
                "user_id": str(row["user_id"]),
                "input": int(row["input"]),
                "output": int(row["output"]),
                "total": int(row["total"]),
                "calls": int(row["calls"]),
            }
            for row in rows
        ]

    def add_processed_order(self, user_id: str | int, order_id: str) -> bool:
        """记录已处理订单（幂等）；返回 True 表示新加入。"""
        uid = str(user_id)
        oid = str(order_id)
        with self._lock:
            db = self._db()
            cur = db.execute(
                "INSERT OR IGNORE INTO plus_order(user_id, order_id) VALUES (?, ?)",
                (uid, oid),
            )
            inserted = cur.rowcount > 0
            if inserted:
                # 每个用户只保留最近 500 条（与旧 JSON 行为一致）
                db.execute(
                    "DELETE FROM plus_order WHERE user_id = ? AND id NOT IN "
                    "(SELECT id FROM plus_order WHERE user_id = ? "
                    " ORDER BY id DESC LIMIT ?)",
                    (uid, uid, _MAX_ORDERS_PER_USER),
                )
            db.commit()
            return inserted

    def is_order_processed(self, user_id: str | int, order_id: str) -> bool:
        with self._lock:
            row = self._db().execute(
                "SELECT 1 FROM plus_order WHERE user_id = ? AND order_id = ?",
                (str(user_id), str(order_id)),
            ).fetchone()
            return row is not None

    # ------------------------------------------------------------------
    # token 统计
    # ------------------------------------------------------------------

    @staticmethod
    def _token_table(scope: str) -> tuple[str, str]:
        if scope == "daily":
            return "plus_token_daily", "day"
        if scope == "monthly":
            return "plus_token_monthly", "month"
        raise ValueError(f"unknown token scope: {scope}")

    def token_add(
        self,
        user_id: str,
        day: str,
        month: str,
        input_tokens: int,
        output_tokens: int,
        calls: int = 1,
    ) -> None:
        """累加一条每日 + 每月 token 记录。"""
        total = input_tokens + output_tokens
        with self._lock:
            db = self._db()
            for scope, key in (("daily", day), ("monthly", month)):
                table, key_col = self._token_table(scope)
                db.execute(
                    f"INSERT INTO {table}"
                    f" (user_id, {key_col}, input, output, total, calls) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    f"ON CONFLICT(user_id, {key_col}) DO UPDATE SET "
                    " input = input + excluded.input,"
                    " output = output + excluded.output,"
                    " total = total + excluded.total,"
                    " calls = calls + excluded.calls",
                    (user_id, key, input_tokens, output_tokens, total, calls),
                )
            db.commit()

    def token_get(self, user_id: str, scope: str, key: str) -> dict[str, int]:
        table, key_col = self._token_table(scope)
        with self._lock:
            row = self._db().execute(
                f"SELECT input, output, total, calls FROM {table} "
                f"WHERE user_id = ? AND {key_col} = ?",
                (str(user_id), key),
            ).fetchone()
        if row is None:
            return {"input": 0, "output": 0, "total": 0, "calls": 0}
        return {
            "input": int(row["input"]),
            "output": int(row["output"]),
            "total": int(row["total"]),
            "calls": int(row["calls"]),
        }

    def token_reset_user(self, user_id: str | int) -> bool:
        uid = str(user_id)
        with self._lock:
            db = self._db()
            cur1 = db.execute("DELETE FROM plus_token_daily WHERE user_id = ?", (uid,))
            cur2 = db.execute("DELETE FROM plus_token_monthly WHERE user_id = ?", (uid,))
            db.commit()
            return (cur1.rowcount or 0) + (cur2.rowcount or 0) > 0

    def token_summary(self, day: str) -> dict[str, int]:
        with self._lock:
            db = self._db()
            active = db.execute(
                "SELECT COUNT(*) AS n FROM ("
                " SELECT user_id FROM plus_token_daily"
                " UNION SELECT user_id FROM plus_token_monthly)"
            ).fetchone()
            row = db.execute(
                "SELECT COALESCE(SUM(input), 0) AS i, COALESCE(SUM(output), 0) AS o,"
                " COALESCE(SUM(calls), 0) AS c FROM plus_token_daily WHERE day = ?",
                (day,),
            ).fetchone()
        today_input = int(row["i"])
        today_output = int(row["o"])
        return {
            "active_users": int(active["n"]) if active else 0,
            "today_input": today_input,
            "today_output": today_output,
            "today_total": today_input + today_output,
            "today_calls": int(row["c"]),
        }

    # ------------------------------------------------------------------
    # 用户条款签署状态
    # ------------------------------------------------------------------

    def terms_get(self, scope_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._db().execute(
                "SELECT status, prompted, revision FROM plus_terms WHERE scope_id = ?",
                (scope_id,),
            ).fetchone()
        if row is None:
            return {}
        return {
            "status": str(row["status"]),
            "prompted": bool(row["prompted"]),
            "revision": str(row["revision"]),
        }

    def terms_put(self, scope_id: str, record: dict[str, Any]) -> None:
        with self._lock:
            db = self._db()
            db.execute(
                "INSERT INTO plus_terms(scope_id, status, prompted, revision) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(scope_id) DO UPDATE SET "
                " status = excluded.status,"
                " prompted = excluded.prompted,"
                " revision = excluded.revision",
                (
                    scope_id,
                    str(record.get("status") or ""),
                    1 if record.get("prompted") else 0,
                    str(record.get("revision") or ""),
                ),
            )
            db.commit()

    def terms_delete(self, scope_id: str) -> bool:
        with self._lock:
            db = self._db()
            cur = db.execute("DELETE FROM plus_terms WHERE scope_id = ?", (scope_id,))
            db.commit()
            return (cur.rowcount or 0) > 0

    def terms_all(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._db().execute(
                "SELECT scope_id, status, prompted, revision FROM plus_terms"
            ).fetchall()
        return {
            str(row["scope_id"]): {
                "status": str(row["status"]),
                "prompted": bool(row["prompted"]),
                "revision": str(row["revision"]),
            }
            for row in rows
        }

    # ------------------------------------------------------------------
    # plus.2 同库数据搬迁（plus.2 把 Plus 表放在 dailylimit.sqlite3 里）
    # ------------------------------------------------------------------

    def import_from_quota_db(self, old_path: str | Path) -> dict[str, int]:
        """把 plus.2 放在 dailylimit.sqlite3 的 Plus 表一次性搬到 plus.sqlite3。

        旧库不存在或没有 Plus 表时什么都不做（不写标记，下次启动再查）。
        """
        old_path = Path(old_path)
        counts = {"users": 0, "orders": 0, "tokens": 0, "terms": 0}
        with self._lock:
            if self.meta_get(_SAME_DB_FLAG) is not None:
                return counts
            if not old_path.is_file():
                return counts
            db = self._db()
            attached = False
            try:
                db.execute("ATTACH DATABASE ? AS oldplus", (str(old_path),))
                attached = True
                names = {
                    row["name"]
                    for row in db.execute(
                        "SELECT name FROM oldplus.sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                if "plus_user" not in names:
                    return counts
                if "plus_meta" in names:
                    db.execute(
                        "INSERT OR IGNORE INTO plus_meta(key, value) "
                        "SELECT key, value FROM oldplus.plus_meta"
                    )

                def copy(table: str, cols: str) -> int:
                    cur = db.execute(
                        f"INSERT OR IGNORE INTO {table} ({cols}) "
                        f"SELECT {cols} FROM oldplus.{table}"
                    )
                    return cur.rowcount or 0

                if "plus_user" in names:
                    counts["users"] = copy(
                        "plus_user",
                        "user_id, daily_limit, remaining, last_reset, vip_level, vip_expire",
                    )
                if "plus_order" in names:
                    counts["orders"] = copy("plus_order", "user_id, order_id")
                if "plus_token_daily" in names:
                    counts["tokens"] += copy(
                        "plus_token_daily",
                        "user_id, day, input, output, total, calls",
                    )
                if "plus_token_monthly" in names:
                    counts["tokens"] += copy(
                        "plus_token_monthly",
                        "user_id, month, input, output, total, calls",
                    )
                if "plus_terms" in names:
                    counts["terms"] = copy(
                        "plus_terms", "scope_id, status, prompted, revision"
                    )
                db.execute(
                    "INSERT OR REPLACE INTO plus_meta(key, value) VALUES (?, '1')",
                    (_SAME_DB_FLAG,),
                )
                db.commit()
            except sqlite3.Error:
                db.rollback()
                return counts
            finally:
                if attached:
                    try:
                        db.execute("DETACH DATABASE oldplus")
                    except sqlite3.Error:
                        pass
        return counts

    # ------------------------------------------------------------------
    # 旧 JSON 一次性导入
    # ------------------------------------------------------------------

    def import_legacy_json(self, extra_terms_files: list[Path] | None = None) -> dict[str, int]:
        """把旧版 JSON 文件导入 SQLite（每个来源只导一次）。

        - ``user_data.json``：VIP 等级/额度 + processed_orders
        - ``token_stats.json``：每日/每月 token 桶
        - ``user_terms.json``：条款签署记录（先找数据目录，再找 extra_terms_files）
        """
        data_dir = self._path.parent
        counts = {"users": 0, "tokens": 0, "terms": 0}

        with self._lock:
            db = self._db()

            if self.meta_get(_LEGACY_USER_FLAG) is None:
                raw = _read_json(data_dir / "user_data.json")
                if isinstance(raw, dict):
                    with self.transaction() as tx:
                        for uid, info in raw.items():
                            if str(uid).startswith("__") or not isinstance(info, dict):
                                continue
                            tx.execute(
                                "INSERT OR IGNORE INTO plus_user"
                                " (user_id, daily_limit, remaining, last_reset,"
                                "  vip_level, vip_expire) VALUES (?, ?, ?, ?, ?, ?)",
                                (
                                    str(uid),
                                    _as_int(info.get("daily_limit"), 0),
                                    _as_int(info.get("remaining"), 0),
                                    str(info.get("last_reset") or ""),
                                    str(info.get("vip_level") or "normal"),
                                    info.get("vip_expire"),
                                ),
                            )
                            orders = info.get("processed_orders")
                            if isinstance(orders, list):
                                for oid in orders[-_MAX_ORDERS_PER_USER:]:
                                    tx.execute(
                                        "INSERT OR IGNORE INTO plus_order"
                                        " (user_id, order_id) VALUES (?, ?)",
                                        (str(uid), str(oid)),
                                    )
                            counts["users"] += 1
                        tx.execute(
                            "INSERT OR REPLACE INTO plus_meta(key, value) VALUES (?, '1')",
                            (_LEGACY_USER_FLAG,),
                        )
                else:
                    self.meta_set(_LEGACY_USER_FLAG, "1")

            if self.meta_get(_LEGACY_TOKEN_FLAG) is None:
                raw = _read_json(data_dir / "token_stats.json")
                users = raw.get("users") if isinstance(raw, dict) else None
                if isinstance(users, dict):
                    with self.transaction() as tx:
                        for uid, entry in users.items():
                            if not isinstance(entry, dict):
                                continue
                            for scope, table, key_col in (
                                ("daily", "plus_token_daily", "day"),
                                ("monthly", "plus_token_monthly", "month"),
                            ):
                                buckets = entry.get(scope)
                                if not isinstance(buckets, dict):
                                    continue
                                for key, bucket in buckets.items():
                                    if not isinstance(bucket, dict):
                                        continue
                                    inp = _as_int(bucket.get("input"), 0)
                                    out = _as_int(bucket.get("output"), 0)
                                    total = _as_int(bucket.get("total"), inp + out)
                                    calls = _as_int(bucket.get("calls"), 0)
                                    tx.execute(
                                        f"INSERT OR IGNORE INTO {table}"
                                        f" (user_id, {key_col}, input, output, total, calls)"
                                        " VALUES (?, ?, ?, ?, ?, ?)",
                                        (str(uid), str(key), inp, out, total, calls),
                                    )
                                    counts["tokens"] += 1
                        tx.execute(
                            "INSERT OR REPLACE INTO plus_meta(key, value) VALUES (?, '1')",
                            (_LEGACY_TOKEN_FLAG,),
                        )
                else:
                    self.meta_set(_LEGACY_TOKEN_FLAG, "1")

            if self.meta_get(_LEGACY_TERMS_FLAG) is None:
                candidates = [data_dir / "user_terms.json"]
                if extra_terms_files:
                    candidates.extend(Path(p) for p in extra_terms_files)
                raw = None
                for path in candidates:
                    if path.is_file():
                        raw = _read_json(path)
                        if isinstance(raw, dict):
                            break
                records = raw.get("records") if isinstance(raw, dict) else None
                if isinstance(records, dict):
                    with self.transaction() as tx:
                        for scope_id, record in records.items():
                            if not isinstance(record, dict):
                                continue
                            tx.execute(
                                "INSERT OR IGNORE INTO plus_terms"
                                " (scope_id, status, prompted, revision) VALUES (?, ?, ?, ?)",
                                (
                                    str(scope_id),
                                    str(record.get("status") or ""),
                                    1 if record.get("prompted") else 0,
                                    str(record.get("revision") or ""),
                                ),
                            )
                            counts["terms"] += 1
                        tx.execute(
                            "INSERT OR REPLACE INTO plus_meta(key, value) VALUES (?, '1')",
                            (_LEGACY_TERMS_FLAG,),
                        )
                else:
                    self.meta_set(_LEGACY_TERMS_FLAG, "1")

        return counts
