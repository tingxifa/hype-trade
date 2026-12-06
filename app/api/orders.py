from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.auth import require_auth
from app.database import get_db
from app.engine.trading_engine import TradingEngine
from app.models import EventLog, OrderRecord, RollCycle, Strategy
from app.schemas import EventLogOut, OrderOut, RollCycleOut

router = APIRouter(tags=["orders_logs"])


def get_engine(request: Request) -> TradingEngine:
    return request.app.state.engine


def _resolve_mode(mode: str | None, default_mode: str) -> str:
    if not mode:
        return default_mode
    m = mode.strip().upper()
    if m not in ("PAPER", "TESTNET", "MAINNET"):
        raise HTTPException(status_code=400, detail=f"不支持的环境模式: {mode}")
    return m


@router.get("/api/orders", response_model=list[OrderOut])
async def list_orders(
    strategy_id: int | None = None,
    status: str | None = None,
    mode: str | None = None,
    limit: int = 100,
    engine: TradingEngine = Depends(get_engine),
    db: Session = Depends(get_db),
):
    target_mode = _resolve_mode(mode, engine.trading_mode)
    stmt = (
        select(OrderRecord)
        .where(OrderRecord.trading_mode == target_mode)
        .order_by(desc(OrderRecord.id))
        .limit(min(limit, 500))
    )
    if strategy_id is not None:
        stmt = stmt.where(OrderRecord.strategy_id == strategy_id)
    if status:
        stmt = stmt.where(OrderRecord.status == status.upper())
    rows = db.scalars(stmt).all()
    return [OrderOut.model_validate(r) for r in rows]


@router.post("/api/orders/{cloid}/cancel", dependencies=[Depends(require_auth)])
async def cancel_order(
    cloid: str,
    engine: TradingEngine = Depends(get_engine),
    db: Session = Depends(get_db),
):
    rec = db.scalar(select(OrderRecord).where(OrderRecord.cloid == cloid))
    if not rec:
        raise HTTPException(status_code=404, detail="订单不存在")
    if rec.trading_mode != engine.trading_mode:
        raise HTTPException(
            status_code=400,
            detail=f"该订单属于 {rec.trading_mode} 环境，请先切换交易引擎到对应环境再撤单",
        )
    if rec.status != "OPEN":
        raise HTTPException(status_code=400, detail=f"订单状态为 {rec.status}，无法撤单")
    ok = await engine.client.cancel_order(rec.symbol, rec.cloid, rec.exchange_oid)
    if ok:
        rec.status = "CANCELED"
        if rec.strategy_id:
            st = db.get(Strategy, rec.strategy_id)
            if st and st.active_order_cloid == cloid:
                st.active_order_cloid = None
                st.status = "PAUSED"
        db.commit()
        engine._log_event(rec.strategy_id, "INFO", "ORDER_CANCELED", f"手动撤单成功: {rec.symbol} {cloid[:10]}...")
        return {"ok": True}
    raise HTTPException(status_code=400, detail="交易所撤单失败")


@router.get("/api/cycles", response_model=list[RollCycleOut])
async def list_all_cycles(
    mode: str | None = None,
    limit: int = 100,
    engine: TradingEngine = Depends(get_engine),
    db: Session = Depends(get_db),
):
    target_mode = _resolve_mode(mode, engine.trading_mode)
    stmt = (
        select(RollCycle)
        .join(Strategy, RollCycle.strategy_id == Strategy.id)
        .where(Strategy.trading_mode == target_mode)
        .order_by(desc(RollCycle.id))
        .limit(min(limit, 500))
    )
    rows = db.scalars(stmt).all()
    return [RollCycleOut.model_validate(r) for r in rows]


@router.get("/api/logs", response_model=list[EventLogOut])
async def list_logs(
    strategy_id: int | None = None,
    level: str | None = None,
    mode: str | None = None,
    limit: int = 150,
    engine: TradingEngine = Depends(get_engine),
    db: Session = Depends(get_db),
):
    target_mode = _resolve_mode(mode, engine.trading_mode)
    stmt = (
        select(EventLog)
        .where(EventLog.trading_mode == target_mode)
        .order_by(desc(EventLog.id))
        .limit(min(limit, 500))
    )
    if strategy_id is not None:
        stmt = stmt.where(EventLog.strategy_id == strategy_id)
    if level:
        stmt = stmt.where(EventLog.level == level.upper())
    rows = db.scalars(stmt).all()
    return [EventLogOut.model_validate(r) for r in rows]
