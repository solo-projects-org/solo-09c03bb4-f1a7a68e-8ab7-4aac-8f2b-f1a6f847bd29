"""SQLite 持久层：会话日志、简版展示概率表与更正版本号。

设计要点：
- 时段以“UTC 日内分钟数”存储（0..1440），区间为 [start, end)，含起不含止。
- 概率表整份更正放在一个写事务内：先校验，通过后整表替换并递增版本号；
  校验失败抛 ProbabilityTableError，原表保持不变。
- 读取使用显式只读事务（BEGIN DEFERRED），一次试算内的所有读取落在同一快照，
  保证“每次只用同一已提交状态”，即使更正与试算并发。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from .config import DB_PATH, LAYOUTS, SIMPLE, STANDARD

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id       TEXT PRIMARY KEY,
    branch_id        TEXT NOT NULL,
    displayed_at_utc TEXT NOT NULL,          -- ISO8601，UTC，形如 2026-12-01T08:23:45Z
    latency_ms       INTEGER NOT NULL,       -- 展示前延迟（毫秒）
    layout           TEXT NOT NULL,          -- 实际版式：simple / standard
    picked_up        INTEGER NOT NULL        -- 是否取件：1 / 0
);

CREATE TABLE IF NOT EXISTS probabilities (
    branch_id   TEXT NOT NULL,
    slot_start  INTEGER NOT NULL,            -- 起时（UTC 分钟），含
    slot_end    INTEGER NOT NULL,            -- 止时（UTC 分钟），不含
    p_simple    REAL NOT NULL,               -- 该时段简版展示概率
    p_standard  REAL NOT NULL,               -- 该时段标准版展示概率
    PRIMARY KEY (branch_id, slot_start)
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

META_REVISION_KEY = "probability_revision"


class ProbabilityTableError(ValueError):
    """概率表更正校验失败；调用方据此回退并沿用原表。"""


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if get_revision(conn) is None:
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?)", (META_REVISION_KEY, "1"))


@contextmanager
def read_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """只读快照事务：多条 SELECT 看到同一个已提交版本。"""
    conn.execute("BEGIN DEFERRED")
    try:
        yield conn
    finally:
        conn.execute("COMMIT")


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ---------- 时间工具 ----------

def _parse_clock(value: str) -> tuple[int, int]:
    if not isinstance(value, str):
        raise ProbabilityTableError(f"时刻必须是 HH:MM 字符串，收到: {value!r}")
    parts = value.split(":")
    if len(parts) != 2:
        raise ProbabilityTableError(f"时刻格式应为 HH:MM，收到: {value!r}")
    hh, mm = parts
    if not (hh.isdigit() and mm.isdigit()):
        raise ProbabilityTableError(f"时刻格式应为 HH:MM，收到: {value!r}")
    return int(hh), int(mm)


def parse_hhmm(value: str) -> int:
    """把 'HH:MM' 解析为 UTC 日内分钟数。起时合法范围 00:00..23:59。"""
    hour, minute = _parse_clock(value)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ProbabilityTableError(f"起时时刻超出范围: {value!r}")
    return hour * 60 + minute


def parse_hhmm_end(value: str) -> int:
    """止时解析；允许 24:00 表示日终（1440 分钟）。"""
    hour, minute = _parse_clock(value)
    if hour == 24 and minute == 0:
        return 24 * 60
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ProbabilityTableError(f"止时时刻超出范围: {value!r}")
    return hour * 60 + minute


def format_hhmm(total_minutes: int) -> str:
    return f"{total_minutes // 60:02d}:{total_minutes % 60:02d}"


def utc_minute_of(iso_text: str) -> int:
    """取 ISO8601 UTC 时刻的日内分钟数。接受结尾 Z 或带偏移的写法。"""
    text = iso_text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.hour * 60 + dt_utc.minute


# ---------- meta ----------

def get_revision(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (META_REVISION_KEY,)).fetchone()
    return int(row["value"]) if row else None


# ---------- 概率表 ----------

def list_probabilities(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT branch_id, slot_start, slot_end, p_simple, p_standard "
        "FROM probabilities ORDER BY branch_id, slot_start"
    ).fetchall()
    return [
        {
            "branch_id": r["branch_id"],
            "slot_start": format_hhmm(r["slot_start"]),
            "slot_end": format_hhmm(r["slot_end"]),
            "p_simple": r["p_simple"],
            "p_standard": r["p_standard"],
        }
        for r in rows
    ]


def find_slot(conn: sqlite3.Connection, branch_id: str, minute: int) -> sqlite3.Row | None:
    """按馆号与 UTC 日内分钟定位唯一时段（含起不含止）。"""
    return conn.execute(
        "SELECT branch_id, slot_start, slot_end, p_simple, p_standard "
        "FROM probabilities WHERE branch_id=? AND slot_start<=? AND slot_end>? "
        "ORDER BY slot_start LIMIT 1",
        (branch_id, minute, minute),
    ).fetchone()


def _validate_new_table(entries: Iterable[dict], conn: sqlite3.Connection) -> list[tuple]:
    """校验整份新表，返回可直接 INSERT 的元组列表。"""
    parsed: dict[str, list[tuple]] = {}
    seen_keys: set[tuple[str, int]] = set()
    for idx, e in enumerate(entries):
        prefix = f"第 {idx + 1} 条"
        missing = [k for k in ("branch_id", "slot_start", "slot_end", "p_simple", "p_standard") if k not in e]
        if missing:
            raise ProbabilityTableError(f"{prefix} 缺少字段: {', '.join(missing)}")
        branch_id = str(e["branch_id"]).strip()
        if not branch_id:
            raise ProbabilityTableError(f"{prefix} branch_id 不能为空")
        start = parse_hhmm(str(e["slot_start"]))
        end = parse_hhmm_end(str(e["slot_end"]))
        if start >= end:
            raise ProbabilityTableError(
                f"{prefix} 时段非法：起时 {format_hhmm(start)} 必须早于止时 {format_hhmm(end)}（含起不含止）"
            )
        key = (branch_id, start)
        if key in seen_keys:
            raise ProbabilityTableError(f"{prefix} 与同馆另一条记录的起时重复: {branch_id} {format_hhmm(start)}")
        seen_keys.add(key)
        probs = {}
        for layout in LAYOUTS:
            field = "p_simple" if layout == SIMPLE else "p_standard"
            try:
                p = float(e[field])
            except (TypeError, ValueError):
                raise ProbabilityTableError(f"{prefix} {field} 不是数值: {e[field]!r}")
            if not (0.0 <= p <= 1.0):
                raise ProbabilityTableError(f"{prefix} {field} 必须落在 [0,1]，收到 {p}")
            probs[layout] = p
        parsed.setdefault(branch_id, []).append((start, end, probs[SIMPLE], probs[STANDARD]))

    # 规则 1：同一馆时段不得重叠（半开区间 [start,end)）
    for branch_id, slots in parsed.items():
        slots.sort()
        for (s1, e1, *_), (s2, e2, *_) in zip(slots, slots[1:]):
            if s2 < e1:
                raise ProbabilityTableError(
                    f"馆 {branch_id} 时段重叠: {format_hhmm(s1)}-{format_hhmm(e1)} 与 "
                    f"{format_hhmm(s2)}-{format_hhmm(e2)}"
                )

    # 规则 2/3：每个会话都能在新表找到对应时段，且实际版式的展示概率 > 0
    sessions = conn.execute("SELECT session_id, branch_id, displayed_at_utc, layout FROM sessions").fetchall()
    for s in sessions:
        minute = utc_minute_of(s["displayed_at_utc"])
        slot = next(
            (row for row in parsed.get(s["branch_id"], []) if row[0] <= minute < row[1]),
            None,
        )
        if slot is None:
            raise ProbabilityTableError(
                f"会话 {s['session_id']} 在馆 {s['branch_id']} 的 UTC 时刻 "
                f"{s['displayed_at_utc']} 找不到对应时段，更正被拒绝"
            )
        p_actual = slot[2] if s["layout"] == SIMPLE else slot[3]
        if p_actual <= 0.0:
            raise ProbabilityTableError(
                f"会话 {s['session_id']} 实际版式 {s['layout']} 在馆 {s['branch_id']} "
                f"时段 {format_hhmm(slot[0])}-{format_hhmm(slot[1])} 的展示概率为零，更正被拒绝"
            )

    return [(b, *row) for b, rows in parsed.items() for row in rows]


def replace_probabilities(conn: sqlite3.Connection, entries: Iterable[dict]) -> int:
    """整份更正概率表。校验失败抛 ProbabilityTableError，原表保持不变。

    必须在 write_tx 事务内调用；返回更正后的版本号。
    """
    normalized = _validate_new_table(entries, conn)
    conn.execute("DELETE FROM probabilities")
    conn.executemany(
        "INSERT INTO probabilities(branch_id, slot_start, slot_end, p_simple, p_standard) "
        "VALUES (?, ?, ?, ?, ?)",
        normalized,
    )
    revision = (get_revision(conn) or 1) + 1
    conn.execute("UPDATE meta SET value=? WHERE key=?", (str(revision), META_REVISION_KEY))
    return revision


# ---------- 会话 ----------

def upsert_sessions(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    count = 0
    for r in rows:
        layout = r["layout"]
        if layout not in LAYOUTS:
            raise ValueError(f"非法版式 {layout!r}（仅支持 {LAYOUTS}）")
        latency = int(r["latency_ms"])
        if latency < 0:
            raise ValueError("latency_ms 不能为负")
        picked = 1 if bool(r["picked_up"]) else 0
        # 严格校验 UTC 时刻可解析
        utc_minute_of(r["displayed_at_utc"])
        conn.execute(
            "INSERT INTO sessions(session_id, branch_id, displayed_at_utc, latency_ms, layout, picked_up) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET branch_id=excluded.branch_id, "
            "displayed_at_utc=excluded.displayed_at_utc, latency_ms=excluded.latency_ms, "
            "layout=excluded.layout, picked_up=excluded.picked_up",
            (r["session_id"], r["branch_id"], r["displayed_at_utc"], latency, layout, picked),
        )
        count += 1
    return count


def list_sessions(conn: sqlite3.Connection, limit: int, offset: int) -> list[dict]:
    rows = conn.execute(
        "SELECT session_id, branch_id, displayed_at_utc, latency_ms, layout, picked_up "
        "FROM sessions ORDER BY session_id LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    return [dict(r) for r in rows]


def count_sessions(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"]
