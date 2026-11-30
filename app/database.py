"""SQLite 连接管理、建表与旧库只读挂载。

写路径统一使用：
  * 进程内可重入写锁 ``write_lock`` 串行化所有写事务（FastAPI 同步端点在线程池执行）；
  * ``BEGIN IMMEDIATE`` 立即拿到保留锁，避免多连接写冲突；
  * WAL + busy_timeout 让读不阻塞写、写不阻塞读。
旧库以 ``mode=ro`` 只读 URI  ATTACH，本服务对旧库不可能产生写操作。

运行期换库（见 app/source_switch.py）：
  * 当前生效旧库路径由本模块的 ``active_legacy_path()`` 管理，可在运行期原子切换；
  * 每次切换代际 ``source_generation`` +1，连接上记录打开时的代际与路径，
    回填等长事务在提交前可调用 ``assert_connection_fresh()`` 检测换库并重连重试，
    保证切换前启动的回填不会把旧副本的箱号写进新库。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator
from urllib.request import pathname2url

from .config import settings

# 串行化进程内所有写事务（可重入，便于 service 与 backfill 嵌套调用同一套写法）
write_lock = threading.RLock()

# 当前生效旧库路径与代际：换库只改这两个值，已打开的连接不受影响（仍只读挂着旧文件），
# 新打开的连接一律 ATTACH 最新路径。
_state_lock = threading.RLock()
_active_legacy_path: str = settings.legacy_db_path
_source_generation: int = 0

# sqlite3.Connection 是 C 类型、不能动态挂属性也不支持弱引用，
# 用普通映射按 id 记录每个连接的来源元数据，连接关闭时删除条目。
_conn_meta: dict[int, tuple[str, int]] = {}


def active_legacy_path() -> str:
    """当前生效的旧库副本绝对路径。"""
    with _state_lock:
        return _active_legacy_path


def source_generation() -> int:
    """当前旧库代际：每次成功切换 +1，重启后从换库记录恢复。"""
    with _state_lock:
        return _source_generation


def commit_active_legacy_path(path: str, generation: int) -> None:
    """换库事务提交成功后，把生效路径与预先分配的代际一起原子落位。"""
    global _active_legacy_path, _source_generation
    with _state_lock:
        _active_legacy_path = path
        _source_generation = generation


def restore_active_legacy_path(path: str, generation: int) -> None:
    """启动恢复：把换库记录中的路径与代际恢复为运行时状态。"""
    global _active_legacy_path, _source_generation
    with _state_lock:
        _active_legacy_path = path
        _source_generation = generation


def reset_active_legacy_path(path: str) -> None:
    """重置运行时旧库状态（测试夹具或显式重新配置时使用）。"""
    global _active_legacy_path, _source_generation
    with _state_lock:
        _active_legacy_path = path
        _source_generation = 0


def _connect_main() -> sqlite3.Connection:
    # autocommit 模式（isolation_level=None）：事务边界完全由我们手工控制，
    # 避免 Python sqlite3 在 ATTACH/DDL 场景下隐式开启事务带来的混乱。
    conn = sqlite3.connect(
        settings.boxes_db_path,
        isolation_level=None,
        check_same_thread=False,
        timeout=5.0,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _legacy_uri(path: str) -> str:
    # pathname2url 处理空格、中文等特殊字符，mode=ro 保证任何写操作都被 SQLite 拒绝
    return "file:%s?mode=ro" % pathname2url(path)


def attach_legacy(conn: sqlite3.Connection, path: str | None = None) -> None:
    """把旧库以只读方式挂到当前连接，别名 legacy。

    同时记录连接打开时的旧库路径与代际，供提交前新鲜度检查使用。
    """
    target = path or active_legacy_path()
    conn.execute("ATTACH DATABASE ? AS legacy", (_legacy_uri(target),))
    _conn_meta[id(conn)] = (target, source_generation())


def is_connection_fresh(conn: sqlite3.Connection) -> bool:
    """连接打开后旧库是否未发生切换。"""
    meta = _conn_meta.get(id(conn))
    if meta is None:
        return False
    path, gen = meta
    return gen == source_generation() and path == active_legacy_path()


def assert_connection_fresh(conn: sqlite3.Connection) -> None:
    """提交前校验：连接若打开于换库之前，抛异常让上层重连重试。"""
    if not is_connection_fresh(conn):
        old_path = _conn_meta.get(id(conn), ("?", -1))[0]
        raise LegacySourceChanged(old_path, active_legacy_path())


class LegacySourceChanged(Exception):
    """连接打开后旧库副本被切换，本事务必须放弃并以新副本重连重试。"""

    def __init__(self, old_path: str, new_path: str):
        self.old_path = old_path
        self.new_path = new_path
        super().__init__(f"旧库副本已切换: {old_path} -> {new_path}")


def init_db() -> None:
    """新库建表，并把上次进程崩溃时残留的 processing 回收为 pending。"""
    conn = _connect_main()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS waybills (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                code       TEXT NOT NULL UNIQUE,
                revision   INTEGER NOT NULL DEFAULT 1,
                materialized_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS waybill_boxes (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                waybill_id INTEGER NOT NULL REFERENCES waybills(id) ON DELETE CASCADE,
                box_no     TEXT NOT NULL,
                position   INTEGER NOT NULL,
                UNIQUE(waybill_id, box_no),
                UNIQUE(waybill_id, position)
            );

            CREATE INDEX IF NOT EXISTS idx_waybill_boxes_waybill
                ON waybill_boxes(waybill_id);

            CREATE TABLE IF NOT EXISTS backfill_state (
                waybill_code TEXT PRIMARY KEY,
                state        TEXT NOT NULL CHECK (state IN ('pending','processing','done','failed')),
                error        TEXT,
                updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_backfill_state_state
                ON backfill_state(state);

            CREATE TABLE IF NOT EXISTS source_switch (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                filename    TEXT NOT NULL,
                path        TEXT NOT NULL,
                sha256      TEXT NOT NULL,
                generation  INTEGER NOT NULL UNIQUE,
                reason      TEXT,
                switched_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            """
        )
        # 重启续跑：没有正常跑完的批次重新回到待处理（物化本身幂等，重做无副作用）
        conn.execute(
            "UPDATE backfill_state SET state='pending', error=NULL, "
            "updated_at=datetime('now') WHERE state='processing'"
        )
    finally:
        conn.close()


def load_last_switch() -> sqlite3.Row | None:
    """读取最近一次成功切换记录（重启恢复用）。"""
    conn = _connect_main()
    try:
        return conn.execute(
            "SELECT * FROM source_switch ORDER BY generation DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()


def record_switch(
    conn: sqlite3.Connection,
    filename: str,
    path: str,
    sha256: str,
    generation: int,
    reason: str | None,
) -> None:
    """在调用方事务内落盘一次成功切换记录。"""
    conn.execute(
        "INSERT INTO source_switch(filename, path, sha256, generation, reason) "
        "VALUES (?, ?, ?, ?, ?)",
        (filename, path, sha256, generation, reason),
    )


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """打开一个带当前生效旧库只读 ATTACH 的连接。"""
    conn = _connect_main()
    try:
        attach_legacy(conn)
        yield conn
    finally:
        _conn_meta.pop(id(conn), None)
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式立即事务：拿到写锁后再开始，提交/回滚由上下文负责。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
