from __future__ import annotations

import asyncio
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.engine.trading_engine import TradingEngine
from app.models import AccountSnapshot

router = APIRouter(tags=["dashboard"])


def get_engine(request: Request) -> TradingEngine:
    return request.app.state.engine


def _resolve_mode(mode: str | None, default_mode: str) -> str:
    if not mode:
        return default_mode
    m = mode.strip().upper()
    if m not in ("PAPER", "TESTNET", "MAINNET"):
        raise HTTPException(status_code=400, detail=f"不支持的环境模式: {mode}")
    return m


@router.get("/api/dashboard/summary")
async def dashboard_summary(
    mode: str | None = None,
    engine: TradingEngine = Depends(get_engine),
):
    target_mode = _resolve_mode(mode, engine.trading_mode)
    return await engine.get_dashboard_summary(view_mode=target_mode)


@router.get("/api/dashboard/equity-curve")
async def equity_curve(
    limit: int = 200,
    mode: str | None = None,
    engine: TradingEngine = Depends(get_engine),
    db: Session = Depends(get_db),
):
    target_mode = _resolve_mode(mode, engine.trading_mode)
    rows = db.scalars(
        select(AccountSnapshot)
        .where(AccountSnapshot.trading_mode == target_mode)
        .order_by(desc(AccountSnapshot.id))
        .limit(min(limit, 1000))
    ).all()
    rows.reverse()
    return [
        {
            "timestamp": r.timestamp.isoformat(),
            "account_equity": round(r.account_equity, 2),
            "available_balance": round(r.available_balance, 2),
            "unrealized_pnl": round(r.unrealized_pnl, 2),
            "realized_pnl_total": round(r.realized_pnl_total, 2),
            "total_fees": round(r.total_fees, 4),
            "active_strategies": r.active_strategies,
        }
        for r in rows
    ]


@router.get("/api/coins")
async def list_coins(engine: TradingEngine = Depends(get_engine)):
    meta = await engine.client.get_coins_meta()
    mids = await engine.client.get_all_mids()
    # Prioritize popular coins at the top
    priority = ["HYPE", "BTC", "ETH", "SOL", "SUI", "ARB", "DOGE", "WIF", "AVAX", "LINK"]
    items = []
    for sym, m in meta.items():
        items.append(
            {
                "symbol": sym,
                "sz_decimals": m.sz_decimals,
                "max_leverage": m.max_leverage,
                "mark_price": mids.get(sym, m.mark_price),
            }
        )
    items.sort(key=lambda x: (priority.index(x["symbol"]) if x["symbol"] in priority else 999, x["symbol"]))
    return items


@router.websocket("/ws/live")
async def ws_live(websocket: WebSocket):
    await websocket.accept()
    engine: TradingEngine = websocket.app.state.engine
    q = engine.subscribe()
    try:
        # Send immediate snapshot
        initial = await engine.build_live_payload()
        await websocket.send_json(initial)
        while True:
            try:
                data = await asyncio.wait_for(q.get(), timeout=15.0)
                await websocket.send_json(data)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        engine.unsubscribe(q)
