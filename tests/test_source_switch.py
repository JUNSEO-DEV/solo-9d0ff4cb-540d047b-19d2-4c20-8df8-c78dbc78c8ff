"""换库（旧库副本切换）专项测试。

覆盖需求：
  拒绝面：文件不在数据目录 / 非 SQLite / 表结构不符 / 漏单 / 修订号降级 /
          同修订箱号顺序不一致 / 切到当前副本；拒绝后原副本保持生效并列出单号
  通过面：高修订改箱 + 新单可切换；切换后新单可查、可回填；改箱运单以新副本回填
  交错面：切换与回填/扫描并发，切换前启动的回填不会把旧副本箱号落库（自动重试）
  重启面：重启沿用最近一次成功切换的副本
"""
from __future__ import annotations

import os
import sqlite3
import threading

from app.config import settings
from app.database import (
    active_legacy_path,
    source_generation,
)
from app import source_switch

from conftest import base_rows, make_replica


SWITCH_URL = "/api/admin/source/switch"


def _switch(client, filename: str, reason: str | None = None):
    return client.post(SWITCH_URL, json={"filename": filename, "reason": reason})


# ------------------------------------------------------------ 候选文件类拒绝

def test_switch_rejects_path_traversal_and_missing_file(client, tmp_path):
    r = _switch(client, "../evil.db")
    assert r.status_code == 409 and r.json()["reason"] == "invalid_filename"
    assert r.json()["active_unchanged"] is True

    r2 = _switch(client, "nonexistent.db")
    assert r2.status_code == 409 and r2.json()["reason"] == "file_not_found"
    # 原副本不变
    assert source_switch.get_source_status()["active_filename"] == "legacy.db"


def test_switch_rejects_non_sqlite_and_bad_schema(client, tmp_path):
    bad = tmp_path / "notdb.db"
    bad.write_text("this is not a sqlite database")
    r = _switch(client, "notdb.db")
    assert r.status_code == 409 and r.json()["reason"] == "not_a_sqlite_db"

    # 只有错误表、没有 legacy_waybills 的库
    wrong = str(tmp_path / "wrongtable.db")
    conn = sqlite3.connect(wrong)
    conn.execute("CREATE TABLE some_other_table (code TEXT PRIMARY KEY, data TEXT)")
    conn.execute("INSERT INTO some_other_table VALUES ('X', 'a,b')")
    conn.commit()
    conn.close()
    r2 = _switch(client, "wrongtable.db")
    assert r2.status_code == 409 and r2.json()["reason"] == "schema_mismatch"


def test_switch_rejects_wal_sidecar(client, tmp_path):
    make_replica(tmp_path, "open.db", base_rows())
    # 模拟副本仍被别的进程挂着 WAL
    (tmp_path / "open.db-wal").write_bytes(b"")
    r = _switch(client, "open.db")
    assert r.status_code == 409 and r.json()["reason"] == "candidate_not_closed"


def test_switch_to_current_copy_rejected(client, tmp_path):
    # 当前副本就是夹具播种的 legacy.db（active_legacy_path 指向它）
    assert os.path.basename(active_legacy_path()) == "legacy.db"
    r = _switch(client, "legacy.db")
    assert r.status_code == 409 and r.json()["reason"] == "already_active"


# ------------------------------------------------------------ 数据规则类拒绝

def test_switch_rejects_missing_waybills_and_lists_codes(client, tmp_path):
    rows = [r for r in base_rows() if r[0] != "WB0005"]  # 漏掉 WB0005
    make_replica(tmp_path, "missing.db", rows)
    r = _switch(client, "missing.db")
    assert r.status_code == 409
    body = r.json()
    assert body["reason"] == "missing_waybills"
    assert body["waybill_codes"] == ["WB0005"]
    assert body["active_unchanged"] is True
    # 原副本仍生效：视图不变
    assert client.get("/api/legacy/waybills/WB0005").json()["boxes"] == [
        "BOX-E1", "BOX-E2", "BOX-E3", "BOX-E4", "BOX-E5"
    ]


def test_switch_rejects_revision_downgrade(client, tmp_path):
    rows = base_rows()
    idx = next(i for i, r in enumerate(rows) if r[0] == "WB0008")
    code, csv_text, _ = rows[idx]
    rows[idx] = (code, csv_text, 4)  # 当前是 5，候选降到 4
    make_replica(tmp_path, "downgrade.db", rows)
    r = _switch(client, "downgrade.db")
    assert r.status_code == 409
    body = r.json()
    assert body["reason"] == "revision_downgrade"
    assert body["waybill_codes"] == ["WB0008"]


def test_switch_rejects_boxes_mismatch_at_same_revision(client, tmp_path):
    rows = base_rows()
    idx = next(i for i, r in enumerate(rows) if r[0] == "WB0001")
    # 同修订号 1，但箱号被改
    rows[idx] = ("WB0001", "BOX-A1,BOX-A2,BOX-A99", 1)
    make_replica(tmp_path, "mismatch.db", rows)
    r = _switch(client, "mismatch.db")
    assert r.status_code == 409
    body = r.json()
    assert body["reason"] == "boxes_mismatch_same_revision"
    assert body["waybill_codes"] == ["WB0001"]


def test_switch_rejects_order_mismatch_at_same_revision(client, tmp_path):
    rows = base_rows()
    idx = next(i for i, r in enumerate(rows) if r[0] == "WB0001")
    rows[idx] = ("WB0001", "BOX-A3,BOX-A2,BOX-A1", 1)  # 同箱号、顺序不同
    make_replica(tmp_path, "order.db", rows)
    r = _switch(client, "order.db")
    assert r.status_code == 409
    assert r.json()["reason"] == "boxes_mismatch_same_revision"
    assert r.json()["waybill_codes"] == ["WB0001"]


def test_materialized_waybills_are_excluded_from_validation(client, tmp_path):
    """已有明细的运单继续作准，不参与候选比对（即使候选里改了它的同修订箱号）。"""
    # 先回填 WB0001，使其在新库有明细
    client.post("/api/admin/backfill/run?batch_size=1")
    rows = base_rows()
    idx = next(i for i, r in enumerate(rows) if r[0] == "WB0001")
    rows[idx] = ("WB0001", "BOX-A1,BOX-A2,BOX-A99", 1)  # 同修订改箱，本应被拒
    make_replica(tmp_path, "skip-detail.db", rows)
    r = _switch(client, "skip-detail.db")
    assert r.status_code == 200
    # 明细为准，候选里的改箱没有覆盖已有明细
    assert client.get("/api/legacy/waybills/WB0001").json()["boxes"] == [
        "BOX-A1", "BOX-A2", "BOX-A3"
    ]


# ------------------------------------------------------------ 切换成功

def _good_replica_rows() -> list[tuple[str, str, int]]:
    rows = base_rows()
    bump = {
        "WB0002": ("BOX-B1,BOX-B2X,BOX-B3,BOX-B4", 3),
        "WB0006": ("BOX-F1,BOX-F2,BOX-F3", 2),
    }
    out = []
    for code, csv_text, rev in rows:
        if code in bump:
            csv_text, rev = bump[code]
        out.append((code, csv_text, rev))
    out.append(("WB0011", "BOX-K1,BOX-K2,BOX-K3", 1))
    out.append(("WB0012", "BOX-L1", 1))
    return out


def test_switch_accepts_bumped_revision_and_new_waybills(client, tmp_path):
    make_replica(tmp_path, "replica.db", _good_replica_rows())
    gen_before = source_generation()

    r = _switch(client, "replica.db", reason="值班补发换库")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["switched"] is True
    assert body["generation"] == gen_before + 1
    assert "WB0001" in body["checked_waybills"]  # 无明细运单都参与了校验
    assert body["new_pending_registered"] == 2   # 两张新单补登 pending

    status = client.get("/api/admin/source").json()
    assert status["active_filename"] == "replica.db"
    assert status["generation"] == gen_before + 1
    assert status["history"][0]["filename"] == "replica.db"
    assert status["history"][0]["reason"] == "值班补发换库"
    assert len(status["history"][0]["sha256"]) == 64

    # 高修订改箱的运单，读视图立刻来自新副本
    v2 = client.get("/api/legacy/waybills/WB0002").json()
    assert v2["revision"] == 3 and v2["boxes"] == ["BOX-B1", "BOX-B2X", "BOX-B3", "BOX-B4"]

    # 新单可查
    v11 = client.get("/api/legacy/waybills/WB0011").json()
    assert v11["boxes"] == ["BOX-K1", "BOX-K2", "BOX-K3"] and v11["backfilled"] is False


def test_after_switch_new_waybills_backfill_from_new_copy(client, tmp_path):
    make_replica(tmp_path, "replica.db", _good_replica_rows())
    _switch(client, "replica.db")

    st = client.get("/api/admin/backfill/status").json()
    assert st["legacy_total"] == 10  # 新副本 10 张老单
    # 新单已登记 pending
    conn = sqlite3.connect(settings.boxes_db_path)
    states = dict(
        conn.execute("SELECT waybill_code, state FROM backfill_state").fetchall()
    )
    conn.close()
    assert states["WB0011"] == "pending" and states["WB0012"] == "pending"

    # 回填剩余全部：新单与改箱单都按新副本物化
    batch = client.post("/api/admin/backfill/run?batch_size=50").json()
    assert batch["finished"] is True and batch["failed"] == 0

    v6 = client.get("/api/legacy/waybills/WB0006").json()
    assert v6["backfilled"] is True and v6["boxes"] == ["BOX-F1", "BOX-F2", "BOX-F3"]
    v11 = client.get("/api/legacy/waybills/WB0011").json()
    assert v11["backfilled"] is True and v11["boxes"] == ["BOX-K1", "BOX-K2", "BOX-K3"]
    # 新单也出现在全量列表里
    codes = {w["code"] for w in client.get("/api/legacy/waybills").json()}
    assert {"WB0011", "WB0012"}.issubset(codes)


def test_switch_twice_and_candidate_listing(client, tmp_path):
    make_replica(tmp_path, "replica1.db", _good_replica_rows())
    r1 = _switch(client, "replica1.db")
    assert r1.status_code == 200

    # 第二份副本在第一份基础上再补发，必须不漏单、不降级
    rows2 = _good_replica_rows()
    idx = next(i for i, r in enumerate(rows2) if r[0] == "WB0011")
    rows2[idx] = ("WB0011", "BOX-K1,BOX-K2,BOX-K3,BOX-K4", 2)
    make_replica(tmp_path, "replica2.db", rows2)
    r2 = _switch(client, "replica2.db")
    assert r2.status_code == 200 and r2.json()["generation"] == 2

    candidates = client.get("/api/admin/source/candidates").json()
    names = {c["filename"] for c in candidates}
    # 当前生效的 replica2 不再出现在候选里
    assert "replica1.db" in names and "replica2.db" not in names
    assert all(c["valid"] for c in candidates if c["filename"] == "replica1.db")


# ------------------------------------------------------------ 重启恢复

def test_restart_uses_last_switched_copy(client, tmp_path):
    make_replica(tmp_path, "replica.db", _good_replica_rows())
    body = _switch(client, "replica.db").json()

    # 模拟进程重启：运行时状态恢复（lifespan 中的 restore_on_startup）
    restored = source_switch.restore_on_startup()
    assert restored is not None
    assert restored["path"] == body["path"]
    assert restored["generation"] == body["generation"]
    assert active_legacy_path() == body["path"]
    assert source_generation() == body["generation"]

    # 重启后新连接读到的仍是新副本
    assert client.get("/api/legacy/waybills/WB0011").json()["boxes"] == [
        "BOX-K1", "BOX-K2", "BOX-K3"
    ]


def test_restart_fails_fast_when_switched_copy_missing(client, tmp_path):
    make_replica(tmp_path, "replica.db", _good_replica_rows())
    _switch(client, "replica.db")
    os.remove(str(tmp_path / "replica.db"))
    try:
        source_switch.restore_on_startup()
        raise AssertionError("副本缺失时应快速失败，而不是静默回退")
    except FileNotFoundError:
        pass


# ------------------------------------------------------------ 切换 × 回填/扫描交错

def test_interleaved_backfill_never_lands_old_copy_boxes(client, tmp_path):
    """回填先认领（连接挂旧副本），提交前发生切换：事务回滚并用新副本重试。"""
    make_replica(tmp_path, "replica.db", _good_replica_rows())

    import app.backfill as backfill

    # 先认领一批，拿到 processing 的运单（此时还没物化，连接尚未打开）
    codes = backfill.claim_batch(2)
    assert codes == ["WB0001", "WB0002"]

    switched = threading.Event()

    def do_switch():
        r = _switch(client, "replica.db")
        switched.set()
        assert r.status_code == 200, r.text

    t = threading.Thread(target=do_switch)
    t.start()
    switched.wait(5)
    t.join(timeout=5)

    # 回填在切换后继续落库：新打开的连接挂新副本，重试机制兜底
    batch = client.post("/api/admin/backfill/run?batch_size=50").json()
    assert batch["failed"] == 0, str(batch)

    # WB0002 在新副本里是改箱后的版本；绝不能出现旧副本的 BOX-B2
    v2 = client.get("/api/legacy/waybills/WB0002").json()
    assert v2["boxes"] == ["BOX-B1", "BOX-B2X", "BOX-B3", "BOX-B4"]
    assert "BOX-B2" not in v2["boxes"]
    conn = sqlite3.connect(settings.boxes_db_path)
    db_boxes = [
        r[0]
        for r in conn.execute(
            "SELECT b.box_no FROM waybill_boxes b JOIN waybills w ON w.id=b.waybill_id "
            "WHERE w.code='WB0002' ORDER BY b.position"
        ).fetchall()
    ]
    conn.close()
    assert db_boxes == ["BOX-B1", "BOX-B2X", "BOX-B3", "BOX-B4"]


def test_concurrent_switch_and_scan_writes(client, tmp_path):
    """校验期间扫描改箱照常提交，切换完成后扫描落到新副本视图。"""
    make_replica(tmp_path, "replica.db", _good_replica_rows())
    errors: list[Exception] = []

    def scanner():
        try:
            for i in range(10):
                r = client.post(
                    "/api/scan/waybills/WB0007/boxes", json={"box_no": f"BOX-LIVE-{i}"}
                )
                assert r.status_code == 200
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    scan_thread = threading.Thread(target=scanner)
    scan_thread.start()
    r = _switch(client, "replica.db")
    scan_thread.join(timeout=10)

    assert not errors, errors
    assert r.status_code == 200, r.text
    # WB0007 在扫描期间被物化（明细为准），在线新增箱号全部保留
    v7 = client.get("/api/scan/waybills/WB0007").json()
    for i in range(10):
        assert f"BOX-LIVE-{i}" in v7["boxes"]


def test_backfill_retry_path_when_switch_happens_mid_transaction(client, tmp_path, monkeypatch):
    """直接构造"连接打开于切换前"的回填：验证 LegacySourceChanged 回滚 + 新副本重试。"""
    make_replica(tmp_path, "replica.db", _good_replica_rows())

    from app.database import LegacySourceChanged, get_conn, transaction, write_lock
    from app.services import materialize_locked

    # 手工打开一个挂着当前（旧）副本的连接并持有，随后切换
    with get_conn() as stale_conn:
        _switch(client, "replica.db")
        try:
            with write_lock, transaction(stale_conn):
                materialize_locked(stale_conn, "WB0003")
            raise AssertionError("旧连接物化应被拒绝")
        except LegacySourceChanged:
            pass  # 期望：整事务回滚，旧副本箱号没有落库

    # 旧副本内容没有写进新库
    conn = sqlite3.connect(settings.boxes_db_path)
    n = conn.execute("SELECT COUNT(*) FROM waybills WHERE code='WB0003'").fetchone()[0]
    conn.close()
    assert n == 0

    # 回填正常用新副本跑完
    batch = client.post("/api/admin/backfill/run?batch_size=50").json()
    assert batch["failed"] == 0
    assert client.get("/api/legacy/waybills/WB0003").json()["backfilled"] is True


def test_switch_rollback_resets_processing_to_pending(client, tmp_path, monkeypatch):
    """代际回滚后重试耗尽，运单退回 pending，不卡死在 processing，下一批可正常物化。"""
    make_replica(tmp_path, "replica.db", _good_replica_rows())

    import app.backfill as backfill
    from app.database import LegacySourceChanged

    # 先切换到新副本
    assert _switch(client, "replica.db").status_code == 200
    # 让 run_batch 认领后物化必失败：patch 后认领一张，处理循环对它重试两次
    def always_stale(conn, code):
        raise LegacySourceChanged("old", "new")

    monkeypatch.setattr(backfill, "materialize_locked", always_stale)
    batch = backfill.run_batch(1)
    monkeypatch.undo()

    assert batch["claimed"] == 1 and batch["retried_after_source_switch"] == 2
    stuck_code = batch["processed_codes"][0]
    conn = sqlite3.connect(settings.boxes_db_path)
    state = conn.execute(
        "SELECT state FROM backfill_state WHERE waybill_code=?", (stuck_code,)
    ).fetchone()[0]
    conn.close()
    assert state == "pending"  # 没有卡死在 processing

    # 恢复后下一批正常以新副本物化，全部完成
    batch = client.post("/api/admin/backfill/run?batch_size=50").json()
    assert batch["failed"] == 0 and batch["finished"] is True
    assert client.get(f"/api/legacy/waybills/{stuck_code}").json()["backfilled"] is True
