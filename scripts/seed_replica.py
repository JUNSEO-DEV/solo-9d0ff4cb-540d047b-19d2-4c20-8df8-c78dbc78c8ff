"""生成"补发运单库"样例 data/legacy_replica.db，供换库 API 演示。

场景设定：旧系统补发的运单库已经关闭、不再改写，里面有
  * 改过箱号的运单（同时把修订号上调，因此能通过换库校验）；
  * 全新运单（当前副本里没有，切换后补登为 pending，可查、可回填）；
  * 其余运单保持同修订、同箱号同顺序（校验要求同修订必须完全一致）。

脚本幂等：副本文件已存在时不做任何改动。
注意：本脚本只负责造样例，切换动作本身走 POST /api/admin/source/switch。
"""
from __future__ import annotations

import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import settings  # noqa: E402

# 与 seed_legacy.py 的初始样例对齐：未列出的运单沿用原始行（见下）
BASE_ROWS = [
    ("WB0001", "BOX-A1,BOX-A2,BOX-A3", 1),
    ("WB0002", "BOX-B1, BOX-B2 ,BOX-B3,BOX-B4", 2),
    ("WB0003", "", 1),
    ("WB0004", "BOX-D1,BOX-D1,BOX-D2", 1),
    ("WB0005", "BOX-E1,BOX-E2,BOX-E3,BOX-E4,BOX-E5", 3),
    ("WB0006", "BOX-F1,BOX-F2", 1),
    ("WB0007", "BOX-G1,BOX-G2,BOX-G3,BOX-G4,BOX-G5,BOX-G6", 1),
    ("WB0008", "BOX-H1", 5),
    ("WB0009", "BOX-I1,BOX-I2,BOX-I3", 1),
    ("WB0010", "BOX-J1,BOX-J2,BOX-J3,BOX-J4", 1),
]

# 补发改动：改箱必须伴随修订号上调，否则同修订箱号不一致会被换库校验拒绝
REVISION_BUMP = {
    # code: (新 boxes_csv, 新 revision)
    "WB0002": ("BOX-B1,BOX-B2X,BOX-B3,BOX-B4", 3),   # BOX-B2 改成 BOX-B2X
    "WB0006": ("BOX-F1,BOX-F2,BOX-F3", 2),           # 补发增加一箱
    "WB0008": ("BOX-H1,BOX-H2", 6),                  # 改箱并加箱
}

# 补发新单：当前副本没有，切换后自动登记 pending 并可回填
NEW_ROWS = [
    ("WB0011", "BOX-K1,BOX-K2,BOX-K3", 1),
    ("WB0012", "BOX-L1,BOX-L2", 1),
]


def build_rows() -> list[tuple[str, str, int]]:
    rows: list[tuple[str, str, int]] = []
    for code, csv_text, revision in BASE_ROWS:
        if code in REVISION_BUMP:
            csv_text, revision = REVISION_BUMP[code]
        rows.append((code, csv_text, revision))
    rows.extend(NEW_ROWS)
    return rows


def main() -> int:
    path = os.path.join(settings.data_dir, "legacy_replica.db")
    if os.path.exists(path):
        print(f"[seed-replica] 补发副本已存在，跳过播种: {path}")
        return 0

    os.makedirs(settings.data_dir, exist_ok=True)
    rows = build_rows()
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            CREATE TABLE legacy_waybills (
                code      TEXT PRIMARY KEY,
                boxes_csv TEXT NOT NULL DEFAULT '',
                revision  INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.executemany(
            "INSERT INTO legacy_waybills(code, boxes_csv, revision) VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    print(f"[seed-replica] 已播种补发副本 {len(rows)} 张运单（含 {len(NEW_ROWS)} 张新单）: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
