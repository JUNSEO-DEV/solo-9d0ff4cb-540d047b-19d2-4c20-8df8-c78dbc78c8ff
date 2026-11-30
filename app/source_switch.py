"""运行期旧库副本切换（换库）。

业务背景：旧系统补发的运单库里带有改过的箱号和新单，值班员在回填途中要换用
这份"已关闭且不再改写"的 SQLite 副本。切换全程只读使用候选副本，不改动它。

校验规则（以**切换时尚无明细**的运单为准，已有明细的运单一律以明细为准、不参与比对）：
  1. 候选副本必须位于数据目录内，是带 legacy_waybills 表的合法 SQLite 库；
  2. 候选不能漏单：每个无明细运单都必须能在候选中查到；
  3. 候选不能降低修订号：候选 revision >= 当前生效副本 revision；
  4. 同一修订下查到的箱号与顺序必须完全相同（沿用 parse_legacy_boxes 的拆分规则）。

两段式提交，保证与在线写互不破坏：
  * 阶段一（无锁）：打开候选只读连接全量比对，期间扫描改箱照常提交、已有明细继续作准；
  * 阶段二（写锁 + IMMEDIATE 事务）：重新计算"此刻仍无明细"的运单集合并复核，
    通过后原子推进代际/路径、落盘 source_switch 记录、补登新单 pending，事务一起提交。

拒绝切换时不改动任何运行时状态，当前副本保持生效，错误原因与涉及单号一并返回。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from typing import Any
from urllib.request import pathname2url

from . import database
from .config import settings
from .database import (
    active_legacy_path,
    get_conn,
    record_switch,
    source_generation,
    transaction,
    write_lock,
)
from .services import parse_legacy_boxes

LEGACY_TABLE = "legacy_waybills"


class SwitchRejected(Exception):
    """换库被拒绝：reason 为原因代码，waybill_codes 为涉及的单号（可能为空）。"""

    def __init__(self, reason: str, message: str, waybill_codes: list[str] | None = None):
        self.reason = reason
        self.message = message
        self.waybill_codes = waybill_codes or []
        super().__init__(message)


# ------------------------------------------------------------ 候选文件校验

def _resolve_candidate(filename: str) -> str:
    """把文件名解析为数据目录内的绝对路径，拒绝目录穿越与绝对路径。"""
    if not filename or not filename.strip():
        raise SwitchRejected("empty_filename", "候选副本文件名不能为空")
    name = os.path.basename(filename.strip())
    if name != filename.strip() or name in (".", "..") or os.sep in name or "/" in name:
        raise SwitchRejected(
            "invalid_filename",
            "只允许选择数据目录内的副本文件名，不能包含路径分隔符或目录穿越",
        )
    path = os.path.abspath(os.path.join(settings.data_dir, name))
    data_dir = os.path.abspath(settings.data_dir)
    if os.path.dirname(path) != data_dir:
        raise SwitchRejected("invalid_filename", "候选副本必须位于数据目录内")
    if not os.path.isfile(path):
        raise SwitchRejected("file_not_found", f"数据目录中不存在该副本: {name}")
    return path


def _sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _open_readonly(path: str) -> sqlite3.Connection:
    uri = "file:%s?mode=ro" % pathname2url(path)
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _verify_candidate_file(path: str) -> None:
    """结构与完整性校验：合法 SQLite、表结构正确、quick_check 通过、无 WAL 旁挂文件。"""
    name = os.path.basename(path)
    # 已关闭、不再改写的副本不应残留 -wal/-shm；存在说明它可能仍被别的进程写
    for suffix in ("-wal", "-shm"):
        if os.path.exists(path + suffix):
            raise SwitchRejected(
                "candidate_not_closed",
                f"候选副本存在 {suffix} 旁挂文件，可能仍在改写，拒绝切换",
            )
    try:
        conn = _open_readonly(path)
    except sqlite3.Error as exc:
        raise SwitchRejected(
            "not_a_sqlite_db", f"候选副本不是合法 SQLite 数据库: {exc}"
        ) from exc
    try:
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        except sqlite3.Error as exc:
            # mode=ro 下连接可惰性打开，首次查询才暴露"不是数据库"
            raise SwitchRejected(
                "not_a_sqlite_db", f"候选副本不是合法 SQLite 数据库: {exc}"
            ) from exc
        if LEGACY_TABLE not in tables:
            raise SwitchRejected(
                "schema_mismatch",
                f"候选副本缺少 {LEGACY_TABLE} 表，不是运单旧库副本",
            )
        try:
            cols = {
                r[1]
                for r in conn.execute(f"PRAGMA table_info({LEGACY_TABLE})").fetchall()
            }
            qc = conn.execute("PRAGMA quick_check").fetchone()[0]
        except sqlite3.Error as exc:
            raise SwitchRejected(
                "integrity_check_failed", f"候选副本无法完成完整性检查: {exc}"
            ) from exc
        if not {"code", "boxes_csv", "revision"}.issubset(cols):
            raise SwitchRejected(
                "schema_mismatch",
                f"候选副本 {LEGACY_TABLE} 表结构不符，需要 code/boxes_csv/revision 列",
            )
        if qc != "ok":
            raise SwitchRejected("integrity_check_failed", f"候选副本完整性检查失败: {qc}")
    finally:
        conn.close()


# ------------------------------------------------------------ 比对

def _candidate_rows(path: str) -> dict[str, sqlite3.Row]:
    conn = _open_readonly(path)
    try:
        return {
            r["code"]: r
            for r in conn.execute(
                f"SELECT code, boxes_csv, revision FROM {LEGACY_TABLE}"
            ).fetchall()
        }
    finally:
        conn.close()


def _current_rows(codes: list[str]) -> dict[str, sqlite3.Row]:
    """从当前生效副本读取指定运单（走 ATTACH 的只读连接）。"""
    out: dict[str, sqlite3.Row] = {}
    with get_conn() as conn:
        for code in codes:
            row = conn.execute(
                f"SELECT code, boxes_csv, revision FROM legacy.{LEGACY_TABLE} WHERE code = ?",
                (code,),
            ).fetchone()
            if row is not None:
                out[code] = row
    return out


def _unmaterialized_codes(conn: sqlite3.Connection) -> list[str]:
    """切换基准：当前在新库中尚无明细的运单（来自当前副本，排除已物化/已建单）。"""
    return [
        r["code"]
        for r in conn.execute(
            f"SELECT l.code FROM legacy.{LEGACY_TABLE} l "
            "LEFT JOIN waybills w ON w.code = l.code "
            "WHERE w.id IS NULL ORDER BY l.code"
        ).fetchall()
    ]


def _compare(codes: list[str], candidate_path: str) -> dict[str, list[str]]:
    """对给定运单集合执行三条规则比对，返回按原因归类的单号。"""
    missing: list[str] = []
    revision_downgrade: list[str] = []
    boxes_mismatch: list[str] = []

    candidate = _candidate_rows(candidate_path)
    current = _current_rows(codes)

    for code in codes:
        cand = candidate.get(code)
        if cand is None:
            missing.append(code)
            continue
        cur = current.get(code)
        if cur is None:
            # 当前副本读不到（理论上不该发生）：无法保证不降级，按漏单处理
            missing.append(code)
            continue
        if int(cand["revision"]) < int(cur["revision"]):
            revision_downgrade.append(code)
            continue
        # 同修订必须箱号与顺序完全一致；修订更高时允许箱号变化（补发修订）
        if int(cand["revision"]) == int(cur["revision"]):
            if parse_legacy_boxes(cand["boxes_csv"]) != parse_legacy_boxes(cur["boxes_csv"]):
                boxes_mismatch.append(code)
    return {
        "missing": missing,
        "revision_downgrade": revision_downgrade,
        "boxes_mismatch": boxes_mismatch,
    }


def _raise_if_violations(violations: dict[str, list[str]]) -> None:
    if not any(violations.values()):
        return
    # 一次把全部问题报给值班员，原因按固定顺序取最主要的一个作为 reason 代码
    if violations["missing"]:
        reason = "missing_waybills"
        message = "候选副本漏掉了切换时仍无明细的运单"
    elif violations["revision_downgrade"]:
        reason = "revision_downgrade"
        message = "候选副本中存在修订号低于当前副本的运单"
    else:
        reason = "boxes_mismatch_same_revision"
        message = "同一修订号下候选副本的箱号或顺序与当前副本不一致"
    codes = violations["missing"] + violations["revision_downgrade"] + violations["boxes_mismatch"]
    raise SwitchRejected(reason, message, sorted(set(codes)))


# ------------------------------------------------------------ 对外操作

def list_candidates() -> list[dict[str, Any]]:
    """列出数据目录内可选择的 SQLite 副本（不含当前新库自身与 WAL 临时文件）。"""
    data_dir = os.path.abspath(settings.data_dir)
    active = os.path.abspath(active_legacy_path())
    items: list[dict[str, Any]] = []
    for name in sorted(os.listdir(data_dir)):
        full = os.path.join(data_dir, name)
        if not os.path.isfile(full) or not name.endswith(".db"):
            continue
        if os.path.abspath(full) == active:
            continue
        item: dict[str, Any] = {"filename": name, "size_bytes": os.path.getsize(full)}
        try:
            _verify_candidate_file(full)
            item["valid"] = True
        except SwitchRejected as exc:
            item["valid"] = False
            item["invalid_reason"] = exc.message
        items.append(item)
    return items


def get_source_status() -> dict[str, Any]:
    """当前生效副本与历史切换记录。"""
    path = active_legacy_path()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT generation, filename, path, sha256, reason, switched_at "
            "FROM source_switch ORDER BY generation DESC"
        ).fetchall()
    history = [dict(r) for r in rows]
    return {
        "active_filename": os.path.basename(path),
        "active_path": path,
        "generation": source_generation(),
        "switch_count": len(history),
        "history": history,
    }


def switch_legacy_source(filename: str, reason: str | None = None) -> dict[str, Any]:
    """换库主流程；任何校验不通过都抛 SwitchRejected 且保持当前副本不变。"""
    candidate_path = _resolve_candidate(filename)
    candidate_path = os.path.abspath(candidate_path)
    current_path = os.path.abspath(active_legacy_path())
    if candidate_path == current_path:
        raise SwitchRejected(
            "already_active", "该副本就是当前生效副本，无需切换"
        )
    _verify_candidate_file(candidate_path)

    # 阶段一：无锁全量比对。期间在线改箱照常提交，无明细集合可能变化，
    # 所以这里的结果只用于尽早拒绝明显不合格的副本；最终以阶段二复核为准。
    with get_conn() as probe:
        baseline = _unmaterialized_codes(probe)
    violations = _compare(baseline, candidate_path)
    _raise_if_violations(violations)

    # 阶段二：写锁事务内复核 + 落盘切换记录。
    # 写锁与在线写互斥，复核集合就是"切换成功瞬间仍无明细"的运单集合。
    # 注意：活动事务内不能 DETACH 已 ATTACH 的库（SQLite: database is locked），
    # 因此新单编码从候选库的独立只读连接读取，生效路径在事务提交成功后再翻转。
    candidate_all = _candidate_rows(candidate_path)
    with write_lock, get_conn() as conn, transaction(conn):
        final_codes = _unmaterialized_codes(conn)
        _raise_if_violations(_compare(final_codes, candidate_path))

        digest = _sha256_of(candidate_path)
        new_generation = source_generation() + 1
        record_switch(
            conn,
            filename=os.path.basename(candidate_path),
            path=candidate_path,
            sha256=digest,
            generation=new_generation,
            reason=reason,
        )
        # 认领于切换之前、尚未物化的 processing 运单，其连接挂的是旧副本，
        # 回收为 pending 让后续批次以新副本重新回填（物化幂等，已完成的不受影响）。
        cur = conn.execute(
            "UPDATE backfill_state SET state='pending', error=NULL, "
            "updated_at=datetime('now') WHERE state='processing'"
        )
        requeued = cur.rowcount
        # 补登新副本带来的新单为 pending；明细已存在的运单状态不动。
        inserted = 0
        for code in sorted(candidate_all):
            ins = conn.execute(
                "INSERT OR IGNORE INTO backfill_state(waybill_code, state) "
                "VALUES (?, 'pending')",
                (code,),
            )
            inserted += ins.rowcount

    # 事务已提交成功：原子翻转生效路径与代际。此后新连接一律挂新副本；
    # 此前打开的连接因代际不新鲜，会在提交前被 assert_connection_fresh 拦下。
    database.commit_active_legacy_path(candidate_path, new_generation)
    return {
        "switched": True,
        "filename": os.path.basename(candidate_path),
        "path": candidate_path,
        "sha256": digest,
        "generation": new_generation,
        "checked_waybills": final_codes,
        "requeued_processing": requeued,
        "new_pending_registered": inserted,
    }


def restore_on_startup() -> dict[str, Any] | None:
    """启动恢复：沿用最近一次成功切换的副本；记录文件缺失时快速失败。"""
    row = database.load_last_switch()
    if row is None:
        return None
    path = row["path"]
    if not os.path.isfile(path):
        raise FileNotFoundError(
            f"最近一次切换的旧库副本已不存在，拒绝静默回退到初始旧库: {path}"
        )
    # 恢复前再做一次只读完整性确认
    _verify_candidate_file(path)
    database.restore_active_legacy_path(path, int(row["generation"]))
    return {
        "filename": row["filename"],
        "path": path,
        "generation": int(row["generation"]),
        "switched_at": row["switched_at"],
    }
