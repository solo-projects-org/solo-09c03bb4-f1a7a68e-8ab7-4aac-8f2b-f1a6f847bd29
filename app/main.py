"""FastAPI 应用：试算 API、概率表查询/整份更正、会话查询。

并发约定：
- 每个请求独立连接，try/finally 关闭；
- 试算在一个 DEFERRED 只读事务里完成，多次读取同一已提交快照；
- 概率表更正在 IMMEDIATE 写事务里先校验后替换，失败则整体回滚、沿用原表。
"""
from __future__ import annotations

from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from . import db, estimator

app = FastAPI(
    title="档案馆简版检索页取件率试算 API",
    version="1.0.0",
    description="基于随机试投日志，按延迟阈值估计切换简版检索页后的加权（IPW）取件率。",
)


@app.on_event("startup")
def _startup() -> None:
    conn = db.connect()
    try:
        db.init_db(conn)
    finally:
        conn.close()


def get_conn():
    conn = db.connect()
    db.init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


Conn = Depends(get_conn)


# ---------- 请求/响应模型 ----------

class TrialRequest(BaseModel):
    threshold_ms: int = Field(..., ge=0, description="延迟阈值（毫秒）：延迟达到该值选简版，否则选标准版")


class ProbabilityEntry(BaseModel):
    branch_id: str = Field(..., min_length=1)
    slot_start: str = Field(..., description="时段起时 UTC，HH:MM，含")
    slot_end: str = Field(..., description="时段止时 UTC，HH:MM，不含")
    p_simple: float = Field(..., ge=0, le=1)
    p_standard: float = Field(..., ge=0, le=1)


class ReplaceTableRequest(BaseModel):
    entries: list[ProbabilityEntry]


class SessionIn(BaseModel):
    session_id: str = Field(..., min_length=1)
    branch_id: str = Field(..., min_length=1)
    displayed_at_utc: str = Field(..., description="UTC 展示时刻，ISO8601，如 2026-12-01T08:23:45Z")
    latency_ms: int = Field(..., ge=0)
    layout: Literal["simple", "standard"]
    picked_up: bool


class IngestRequest(BaseModel):
    sessions: list[SessionIn]


# ---------- 路由 ----------

@app.get("/health")
def health(conn=Conn):
    with db.read_tx(conn):
        return {"status": "ok", "probability_revision": db.get_revision(conn)}


@app.post("/api/v1/trials")
def run_trial(req: TrialRequest, conn=Conn):
    """按阈值试算加权取件率。可反复修改阈值调用。"""
    with db.read_tx(conn):
        result = estimator.calculate(conn, req.threshold_ms)
        result["probability_revision"] = db.get_revision(conn)
        return result


@app.get("/api/v1/probabilities")
def get_probabilities(conn=Conn):
    """读取当前已提交的概率表。"""
    with db.read_tx(conn):
        return {
            "probability_revision": db.get_revision(conn),
            "entries": db.list_probabilities(conn),
        }


@app.put("/api/v1/probabilities")
def replace_probabilities(req: ReplaceTableRequest, conn=Conn):
    """整份更正概率表。

    校验项：时段格式/顺序合法、同馆时段不重叠、每个会话都能匹配到时段、
    每个会话实际版式的展示概率大于 0。任一不满足则整体回退并沿用原表。
    """
    if not req.entries:
        raise HTTPException(status_code=422, detail="概率表不能为空，更正被拒绝，沿用原表。")
    with db.write_tx(conn):
        try:
            revision = db.replace_probabilities(conn, [e.model_dump() for e in req.entries])
        except db.ProbabilityTableError as exc:
            raise HTTPException(
                status_code=422,
                detail={"message": f"校验失败，已回退并沿用原表：{exc}"},
            )
        return {
            "status": "replaced",
            "probability_revision": revision,
            "entry_count": len(req.entries),
        }


@app.get("/api/v1/sessions")
def get_sessions(
    conn=Conn,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    with db.read_tx(conn):
        return {
            "total": db.count_sessions(conn),
            "limit": limit,
            "offset": offset,
            "sessions": db.list_sessions(conn, limit, offset),
        }


@app.post("/api/v1/sessions/ingest")
def ingest_sessions(req: IngestRequest, conn=Conn):
    """导入/更新试投会话（upsert，按 session_id 去重）。"""
    if not req.sessions:
        raise HTTPException(status_code=422, detail="sessions 不能为空")
    with db.write_tx(conn):
        n = db.upsert_sessions(conn, [s.model_dump() for s in req.sessions])
        return {"status": "ingested", "upserted": n}
