"""试算核心：给定延迟阈值，用 IPW（逆概率加权）估计取件率。

策略（统计员可反复修改阈值 threshold_ms）：
- latency_ms >= threshold_ms  -> 简版 simple
- latency_ms <  threshold_ms  -> 标准版 standard

只有“实际展示版式 == 策略选版”的会话进入估计。
每个入选会话的权重 = 当时该版式展示概率的倒数。

暂缓报率的两种情形：
1. matched 为空（全批没有匹配会话）；
2. 任一入选会话的策略选版在其馆/时段的展示概率为 0，
   此时列出对应的馆与时段（含起不含止的 UTC 时间区间）。
"""
from __future__ import annotations

import sqlite3

from .config import SIMPLE, STANDARD
from .db import find_slot, format_hhmm, utc_minute_of


def calculate(conn: sqlite3.Connection, threshold_ms: int) -> dict:
    sessions = conn.execute(
        "SELECT session_id, branch_id, displayed_at_utc, latency_ms, layout, picked_up "
        "FROM sessions ORDER BY session_id"
    ).fetchall()

    matched: list[sqlite3.Row] = []
    missing_slots: list[dict] = []

    for s in sessions:
        policy_layout = SIMPLE if s["latency_ms"] >= threshold_ms else STANDARD
        if s["layout"] != policy_layout:
            continue  # 实际展示与策略选版不一致，不参与
        minute = utc_minute_of(s["displayed_at_utc"])
        slot = find_slot(conn, s["branch_id"], minute)
        if slot is None:
            # 已提交表理应覆盖全部会话（更正时已校验）；这里做防御性处理
            missing_slots.append(
                {
                    "session_id": s["session_id"],
                    "branch_id": s["branch_id"],
                    "slot": None,
                    "reason": "no_matching_slot",
                }
            )
            continue
        matched.append((s, slot, policy_layout))

    # 情形 1：全批没有匹配会话
    if not matched:
        return {
            "status": "no_matching_sessions",
            "threshold_ms": threshold_ms,
            "matched_count": 0,
            "message": "全批没有实际展示与策略选版一致的会话，暂不报率。",
        }

    # 情形 2：入选会话的策略选版概率为 0（去重列出馆与时段）
    zero_prob: list[dict] = []
    seen: set[tuple] = set()
    for s, slot, policy_layout in matched:
        p = slot["p_simple"] if policy_layout == SIMPLE else slot["p_standard"]
        if p <= 0.0:
            key = (slot["branch_id"], slot["slot_start"], slot["slot_end"], policy_layout)
            if key not in seen:
                seen.add(key)
                zero_prob.append(
                    {
                        "branch_id": slot["branch_id"],
                        "slot_start": format_hhmm(slot["slot_start"]),
                        "slot_end": format_hhmm(slot["slot_end"]),
                        "policy_layout": policy_layout,
                        "probability": 0.0,
                    }
                )
    if zero_prob or missing_slots:
        return {
            "status": "zero_probability",
            "threshold_ms": threshold_ms,
            "matched_count": len(matched),
            "zero_probability_slots": zero_prob,
            "missing_slots": missing_slots,
            "message": "存在策略选版展示概率为零（或缺时段）的入选会话，暂不报率。",
        }

    # IPW 加权取件率：sum(pick / p) / sum(1 / p)
    weighted_pickups = 0.0
    weight_sum = 0.0
    per_session = []
    for s, slot, policy_layout in matched:
        p = slot["p_simple"] if policy_layout == SIMPLE else slot["p_standard"]
        weight = 1.0 / p
        weighted_pickups += s["picked_up"] * weight
        weight_sum += weight
        per_session.append(
            {
                "session_id": s["session_id"],
                "branch_id": s["branch_id"],
                "policy_layout": policy_layout,
                "actual_layout": s["layout"],
                "probability_used": p,
                "weight": weight,
                "picked_up": bool(s["picked_up"]),
            }
        )

    rate = weighted_pickups / weight_sum
    return {
        "status": "ok",
        "threshold_ms": threshold_ms,
        "matched_count": len(matched),
        "weighted_pickup_rate": rate,
        "weighted_pickups": weighted_pickups,
        "weight_sum": weight_sum,
        "sessions": per_session,
    }
