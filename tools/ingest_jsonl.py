"""从 JSONL 文件导入真实/外部试投日志（每行一条会话）。

用法：
    python -m tools.ingest_jsonl --db data/archive.db --file data/trials.jsonl

JSONL 每行字段：session_id, branch_id, displayed_at_utc, latency_ms, layout(simple|standard), picked_up(bool)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/archive.db")
    parser.add_argument("--file", required=True)
    args = parser.parse_args()

    rows = []
    with Path(args.file).open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SystemExit(f"第 {lineno} 行不是合法 JSON: {exc}")

    conn = db.connect(args.db)
    try:
        db.init_db(conn)
        with db.write_tx(conn):
            n = db.upsert_sessions(conn, rows)
        print(f"upserted={n} total={db.count_sessions(conn)}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
