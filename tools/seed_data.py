"""生成合成的“随机试投日志”并写入 SQLite，同时导出 JSONL 副本。

仓库未附带真实档案馆日志，本脚本用固定随机种子生成可复现的合成数据，
字段与题面要求一致：会话号、馆号、UTC 展示时刻、展示前延迟、实际版式、是否取件。
另写入初始概率表（各馆分时段的简版/标准版展示概率）。

用法：
    python -m tools.seed_data --db data/archive.db --jsonl data/sample_trials.jsonl
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
from app.config import SIMPLE, STANDARD  # noqa: E402

# 各馆分时段概率（UTC，[start,end) 含起不含止）
INITIAL_TABLE = {
    "B01": [
        ("00:00", "08:00", 0.25, 0.75),
        ("08:00", "16:00", 0.40, 0.60),
        ("16:00", "24:00", 0.55, 0.45),
    ],
    "B02": [
        ("00:00", "12:00", 0.30, 0.70),
        ("12:00", "20:00", 0.50, 0.50),
        ("20:00", "24:00", 0.70, 0.30),
    ],
}


def logistic(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def slot_for(branch: str, minute: int) -> tuple[str, str, float, float]:
    for start, end, ps, pstd in INITIAL_TABLE[branch]:
        sh, sm = map(int, start.split(":"))
        eh, em = map(int, end.split(":"))
        if sh * 60 + sm <= minute < eh * 60 + em:
            return start, end, ps, pstd
    raise RuntimeError("概率表未覆盖该时刻")


def generate(seed: int = 20261208, per_branch: int = 240) -> list[dict]:
    rng = random.Random(seed)
    base = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
    sessions: list[dict] = []
    for branch in ("B01", "B02"):
        for i in range(per_branch):
            # 均匀散布在 14 天内，得到各时段样本
            displayed = base + timedelta(seconds=rng.randrange(0, 14 * 24 * 3600))
            minute = displayed.hour * 60 + displayed.minute
            _, _, p_simple, p_standard = slot_for(branch, minute)
            # 展示前延迟：对数正态，毫秒
            latency_ms = int(max(20, rng.lognormvariate(math.log(450), 0.55)))
            layout = SIMPLE if rng.random() < p_simple else STANDARD
            # 取件倾向：慢网络/简版影响取件
            if layout == SIMPLE:
                z = 1.1 - 0.0009 * latency_ms
            else:
                z = 1.6 - 0.0016 * latency_ms
            picked_up = rng.random() < logistic(z)
            sessions.append(
                {
                    "session_id": f"{branch}-S{i + 1:05d}",
                    "branch_id": branch,
                    "displayed_at_utc": displayed.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "latency_ms": latency_ms,
                    "layout": layout,
                    "picked_up": bool(picked_up),
                }
            )
    sessions.sort(key=lambda r: r["session_id"])
    return sessions


def initial_entries() -> list[dict]:
    entries = []
    for branch, slots in INITIAL_TABLE.items():
        for start, end, ps, pstd in slots:
            entries.append(
                {
                    "branch_id": branch,
                    "slot_start": start,
                    "slot_end": end,
                    "p_simple": ps,
                    "p_standard": pstd,
                }
            )
    return entries


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/archive.db")
    parser.add_argument("--jsonl", default="data/sample_trials.jsonl")
    parser.add_argument("--seed", type=int, default=20261208)
    parser.add_argument("--per-branch", type=int, default=240)
    args = parser.parse_args()

    sessions = generate(args.seed, args.per_branch)
    jsonl_path = Path(args.jsonl)
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("w", encoding="utf-8") as f:
        for row in sessions:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    conn = db.connect(args.db)
    try:
        db.init_db(conn)
        with db.write_tx(conn):
            db.upsert_sessions(conn, sessions)
            # 初始概率表：仅当表为空时写入，避免重复 seed 覆盖已更正版本
            if not db.list_probabilities(conn):
                conn.execute("DELETE FROM probabilities")
                conn.executemany(
                    "INSERT INTO probabilities(branch_id, slot_start, slot_end, p_simple, p_standard) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [
                        (
                            e["branch_id"],
                            db.parse_hhmm(e["slot_start"]),
                            db.parse_hhmm_end(e["slot_end"]),
                            e["p_simple"],
                            e["p_standard"],
                        )
                        for e in initial_entries()
                    ],
                )
        print(f"sessions={db.count_sessions(conn)} revision={db.get_revision(conn)}")
    finally:
        conn.close()
    print(f"wrote {len(sessions)} sessions -> {args.db} and {jsonl_path}")


if __name__ == "__main__":
    main()
