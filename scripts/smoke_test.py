"""端到端冒烟自测（独立临时数据目录，跑完即弃）。

覆盖需求中的硬场景：
  A. 分批回填 + 两端同修订同箱号
  B. 回填与改箱交错：改箱不等整批、已删箱号不被回填写回
  C. 旧端过期提交：409、当前箱号保留、拿新修订号重试成功
  D. 重启续跑：processing 回收、进度不丢
  E. 后台回填线程与在线改箱并发不冲突
  F. 换库：副本被拒（漏单/降级/同修订改箱，报原因列单号、原副本不动）、
     合格副本切换成功（新单可查可回填、改箱按新副本物化）、
     切换与回填交错（切换前认领的回填不落旧副本箱号，回滚后以新副本重试）

用法： PYTHONPATH=.pydeps python3 scripts/smoke_test.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPS = os.path.join(ROOT, ".pydeps")
for p in (DEPS, ROOT):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((PASS if cond else FAIL, name, detail))
    print(f"[{PASS if cond else FAIL}] {name}" + (f" -- {detail}" if detail else ""))
    if not cond:
        raise AssertionError(f"{name}: {detail}")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="waybill-smoke-")
    legacy_path = os.path.join(tmp, "legacy.db")
    boxes_path = os.path.join(tmp, "boxes.db")

    # 换库候选只能从数据目录选择：让数据目录就是临时目录（须在导入 app.config 前设置）
    os.environ["APP_DATA_DIR"] = tmp

    # ---- 播种旧库样例（含空串、空白、重复） ----
    sample = [
        ("WB0001", "BOX-A1,BOX-A2,BOX-A3", 1),
        ("WB0002", " BOX-B1 ,BOX-B2,BOX-B3", 2),
        ("WB0003", "", 1),
        ("WB0004", "BOX-D1,BOX-D1,BOX-D2", 1),
        ("WB0005", "BOX-E1,BOX-E2,BOX-E3,BOX-E4,BOX-E5", 3),
        ("WB0006", "BOX-F1,BOX-F2", 1),
    ]
    conn = sqlite3.connect(legacy_path)
    conn.execute(
        "CREATE TABLE legacy_waybills (code TEXT PRIMARY KEY, boxes_csv TEXT, revision INTEGER)"
    )
    conn.executemany("INSERT INTO legacy_waybills VALUES (?,?,?)", sample)
    conn.commit()
    conn.close()

    os.environ["LEGACY_DB_PATH"] = legacy_path
    os.environ["BOXES_DB_PATH"] = boxes_path
    os.environ["BACKFILL_BATCH_SIZE"] = "2"
    os.environ["BACKFILL_INTERVAL"] = "0.05"

    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app
    from app.database import init_db
    from app import backfill
    from app import source_switch

    # 环境变量在 settings 实例化前已就绪（本进程首次导入）
    check("配置指向临时库", settings.legacy_db_path == legacy_path)

    with TestClient(app) as c:
        # ---- A. 迁移前读视图 + 分批回填 ----
        v = c.get("/api/legacy/waybills/WB0001").json()
        check("A1 迁移前读旧字符串", v["source"] == "legacy_string" and v["boxes"] == ["BOX-A1", "BOX-A2", "BOX-A3"])
        check("A2 空串与重复箱号处理",
              c.get("/api/legacy/waybills/WB0003").json()["boxes"] == []
              and c.get("/api/legacy/waybills/WB0004").json()["boxes"] == ["BOX-D1", "BOX-D2"])

        b = c.post("/api/admin/backfill/run?batch_size=2").json()
        check("A3 首批认领2张", b["claimed"] == 2 and b["materialized"] == 2, str(b["processed_codes"]))

        lv = c.get("/api/legacy/waybills/WB0001").json()
        sv = c.get("/api/scan/waybills/WB0001").json()
        check("A4 两端同修订同箱号", lv == sv and lv["revision"] == 1 and lv["source"] == "detail")

        # ---- B. 回填与改箱交错 ----
        # WB0005 仍 pending，扫描端先删后增（即时物化），不等任何批次结束
        c.delete("/api/scan/waybills/WB0005/boxes/BOX-E3")
        c.post("/api/scan/waybills/WB0005/boxes", json={"box_no": "BOX-E9"})
        w5 = c.get("/api/scan/waybills/WB0005").json()
        check("B1 改箱即时生效（不等整批）",
              w5["boxes"] == ["BOX-E1", "BOX-E2", "BOX-E4", "BOX-E5", "BOX-E9"] and w5["revision"] == 5)

        c.post("/api/admin/backfill/run?batch_size=10")
        w5b = c.get("/api/scan/waybills/WB0005").json()
        check("B2 回填后已删箱号不复活",
              "BOX-E3" not in w5b["boxes"] and "BOX-E9" in w5b["boxes"] and w5b["revision"] == 5)
        st = c.get("/api/admin/backfill/status").json()
        check("B3 全部回填完成", st["done"] == 6 and st["pending"] == 0, str(st))

        # ---- C. 过期提交 ----
        first = c.get("/api/legacy/waybills/WB0002").json()
        c.post("/api/scan/waybills/WB0002/boxes", json={"box_no": "BOX-LATE"})
        r = c.put("/api/legacy/waybills/WB0002/boxes",
                  json={"expected_revision": first["revision"], "boxes": ["STALE"]})
        check("C1 过期提交返回409", r.status_code == 409, str(r.json()))
        body = r.json()
        check("C2 409带回当前修订号与当前箱号",
              body["current_revision"] == 3 and "BOX-LATE" in body["current_boxes"]
              and "STALE" not in body["current_boxes"])
        now = c.get("/api/legacy/waybills/WB0002").json()
        check("C3 当前箱号原样保留", now["revision"] == 3 and "STALE" not in now["boxes"])
        r2 = c.put("/api/legacy/waybills/WB0002/boxes",
                   json={"expected_revision": now["revision"], "boxes": ["FINAL-1", "FINAL-2"]})
        check("C4 新修订号重试成功",
              r2.status_code == 200 and r2.json()["boxes"] == ["FINAL-1", "FINAL-2"]
              and r2.json()["revision"] == 4)

        # ---- D. 重启续跑 ----
        # 造一个全新的部分回填现场：新库只回填 3 张，并把一张置 processing 模拟崩溃
        boxes2 = os.path.join(tmp, "boxes2.db")
        os.environ["BOXES_DB_PATH"] = boxes2
        object.__setattr__(settings, "boxes_db_path", boxes2)
        init_db()
        backfill.seed_pending()
        c.post("/api/admin/backfill/run?batch_size=3")
        with sqlite3.connect(boxes2) as cc:
            cc.execute("UPDATE backfill_state SET state='processing' WHERE waybill_code='WB0004'")
            cc.commit()
        # 模拟进程重启：再跑一次 init_db
        init_db()
        with sqlite3.connect(boxes2) as cc:
            state = cc.execute(
                "SELECT state FROM backfill_state WHERE waybill_code='WB0004'"
            ).fetchone()[0]
        check("D1 残留processing回收为pending", state == "pending")
        rest = c.post("/api/admin/backfill/run?batch_size=10").json()
        check("D2 重启后续跑完成", rest["finished"] and rest["done_total"] == 6, str(rest))
        check("D3 明细与旧端视图一致",
              c.get("/api/legacy/waybills/WB0004").json()["boxes"] == ["BOX-D1", "BOX-D2"])

        # ---- E. 后台线程并发（新数据目录重新演示） ----
        boxes3 = os.path.join(tmp, "boxes3.db")
        os.environ["BOXES_DB_PATH"] = boxes3
        object.__setattr__(settings, "boxes_db_path", boxes3)
        init_db()
        backfill.seed_pending()
        started = c.post("/api/admin/backfill/start").json()
        check("E1 后台回填启动", started["started"] is True)
        # 回填进行中不断发起在线改箱
        for i in range(10):
            c.post("/api/scan/waybills/WB0006/boxes", json={"box_no": f"BOX-LIVE-{i}"})
        c.post("/api/admin/backfill/stop")
        mid_st = c.get("/api/admin/backfill/status").json()
        # stop 是可中断的：剩余 pending 不丢，手动补跑即可续完
        c.post("/api/admin/backfill/run?batch_size=10")
        final_st = c.get("/api/admin/backfill/status").json()
        w6 = c.get("/api/scan/waybills/WB0006").json()
        check("E2 并发无冲突，停止后可续跑且在线箱号全在",
              final_st["done"] == 6 and final_st["pending"] == 0
              and all(f"BOX-LIVE-{i}" in w6["boxes"] for i in range(10)),
              f"mid={mid_st}, final={final_st}, w6_rev={w6['revision']}")

        # ---- F. 换库（新数据目录重新演示，便于精确控制回填进度） ----
        boxes4 = os.path.join(tmp, "boxes4.db")
        os.environ["BOXES_DB_PATH"] = boxes4
        object.__setattr__(settings, "boxes_db_path", boxes4)
        init_db()
        backfill.seed_pending()

        def make_copy(name, rows):
            p = os.path.join(tmp, name)
            cc = sqlite3.connect(p)
            cc.execute("CREATE TABLE legacy_waybills "
                       "(code TEXT PRIMARY KEY, boxes_csv TEXT, revision INTEGER)")
            cc.executemany("INSERT INTO legacy_waybills VALUES (?,?,?)", rows)
            cc.commit()
            cc.close()
            return name

        base = list(sample)

        # F1 漏单副本被拒：原因 + 单号，原副本保持生效
        miss_rows = [r for r in base if r[0] != "WB0003"]
        make_copy("missing.db", miss_rows)
        r = c.post("/api/admin/source/switch", json={"filename": "missing.db"})
        check("F1a 漏单副本被拒并列出单号",
              r.status_code == 409 and r.json()["reason"] == "missing_waybills"
              and r.json()["waybill_codes"] == ["WB0003"], str(r.json()))
        check("F1b 拒绝后原副本不变",
              c.get("/api/admin/source").json()["active_filename"] == "legacy.db")

        # F2 修订号降级被拒（WB0005 当前 revision=3，候选降到 2）
        down_rows = [(code_, csv_, 2 if code_ == "WB0005" else rev_)
                     for code_, csv_, rev_ in base]
        make_copy("down.db", down_rows)
        r = c.post("/api/admin/source/switch", json={"filename": "down.db"})
        check("F2 修订号降级被拒并列出单号",
              r.status_code == 409 and r.json()["reason"] == "revision_downgrade"
              and r.json()["waybill_codes"] == ["WB0005"], str(r.json()))

        # F3 同修订改箱（未上调修订号）被拒
        mm_rows = [(code_, "BOX-A1,BOX-A2,BOX-A99" if code_ == "WB0001" else csv_, rev_)
                   for code_, csv_, rev_ in base]
        make_copy("mismatch.db", mm_rows)
        r = c.post("/api/admin/source/switch", json={"filename": "mismatch.db"})
        check("F3 同修订箱号不一致被拒",
              r.status_code == 409
              and r.json()["reason"] == "boxes_mismatch_same_revision"
              and r.json()["waybill_codes"] == ["WB0001"], str(r.json()))

        # F4 合格副本：高修订改箱 + 新单
        good_rows = []
        bump = {"WB0002": ("BOX-B1,BOX-B2X,BOX-B3", 3), "WB0006": ("BOX-F1,BOX-F2,BOX-F3", 2)}
        for code_, csv_, rev_ in base:
            if code_ in bump:
                csv_, rev_ = bump[code_]
            good_rows.append((code_, csv_, rev_))
        good_rows.append(("WB0011", "BOX-K1,BOX-K2", 1))
        make_copy("replica.db", good_rows)

        # 回填先认领一批（WB0001,WB0002），制造"切换前已启动"的回填
        claimed = backfill.claim_batch(2)
        check("F4a 切换前已认领回填批次", claimed == ["WB0001", "WB0002"], str(claimed))
        r = c.post("/api/admin/source/switch",
                   json={"filename": "replica.db", "reason": "冒烟补发换库"})
        body = r.json()
        check("F4b 合格副本切换成功", r.status_code == 200 and body["switched"] is True
              and body["requeued_processing"] == 2, str(body))
        check("F4c 新单补登 pending", body["new_pending_registered"] == 1)
        # 切换后读视图立刻来自新副本
        v2 = c.get("/api/legacy/waybills/WB0002").json()
        check("F4d 改箱运单读新副本", v2["boxes"] == ["BOX-B1", "BOX-B2X", "BOX-B3"]
              and v2["revision"] == 3, str(v2))
        v11 = c.get("/api/legacy/waybills/WB0011").json()
        check("F4e 新单可查", v11["boxes"] == ["BOX-K1", "BOX-K2"] and v11["backfilled"] is False)

        # F5 继续回填：旧批次被回收为 pending，全部以新副本物化，旧副本箱号不落库
        batch = c.post("/api/admin/backfill/run?batch_size=50").json()
        check("F5a 回填全部完成且无失败", batch["finished"] is True and batch["failed"] == 0, str(batch))
        v2d = c.get("/api/legacy/waybills/WB0002").json()
        check("F5b 旧副本箱号未落库，按新副本物化",
              v2d["backfilled"] is True and "BOX-B2" not in v2d["boxes"]
              and v2d["boxes"] == ["BOX-B1", "BOX-B2X", "BOX-B3"], str(v2d))
        v11d = c.get("/api/legacy/waybills/WB0011").json()
        check("F5c 新单可回填", v11d["backfilled"] is True and v11d["boxes"] == ["BOX-K1", "BOX-K2"])
        # 已有明细的运单不被新副本覆盖（明细为准）
        v1 = c.get("/api/legacy/waybills/WB0001").json()
        check("F5d 先回填明细保持为准", v1["boxes"] == ["BOX-A1", "BOX-A2", "BOX-A3"])

        # F6 重启沿用切换副本
        restored = source_switch.restore_on_startup()
        check("F6a 重启恢复到切换副本",
              restored is not None and os.path.basename(restored["path"]) == "replica.db")
        check("F6b 重启后仍读新副本",
              c.get("/api/legacy/waybills/WB0011").json()["boxes"] == ["BOX-K1", "BOX-K2"])

    n_fail = sum(1 for r in results if r[0] == FAIL)
    print(f"\n冒烟自测结束: {len(results) - n_fail}/{len(results)} 通过"
          + (f"，失败 {n_fail}" if n_fail else "，全部通过"))
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
