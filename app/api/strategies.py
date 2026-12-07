from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.auth import require_auth
from app.database import get_db
from app.engine.calculator import simulate_rolling_preview
from app.engine.manager import EngineManager
from app.engine.trading_engine import ACTIVE_STATUSES, TradingEngine
from app.models import RollCycle, Strategy
from app.schemas import PreviewRequest, RollCycleOut, StrategyCreate, StrategyOut, StrategyUpdate

router = APIRouter(prefix="/api/strategies", tags=["strategies"])


def get_manager(request: Request) -> EngineManager:
    return request.app.state.engine_manager


def _resolve_mode(mode: str | None, default_mode: str) -> str:
    if not mode:
        return default_mode
    m = mode.strip().upper()
    if m not in ("PAPER", "TESTNET", "MAINNET"):
        raise HTTPException(status_code=400, detail=f"不支持的环境模式: {mode}")
    return m


def _serialize_strategy(st: Strategy, engine: TradingEngine) -> StrategyOut:
    out = StrategyOut.model_validate(st)
    out.live = engine.compute_strategy_live_metrics(st)
    return out


def _get_strategy_and_engine(
    strategy_id: int, manager: EngineManager, db: Session
) -> tuple[Strategy, TradingEngine]:
    st = db.get(Strategy, strategy_id)
    if not st:
        raise HTTPException(status_code=404, detail="策略不存在")
    return st, manager.get_engine(st.trading_mode)


@router.post("/preview", dependencies=[Depends(require_auth)])
async def preview_strategy(
    req: PreviewRequest,
    mode: str | None = None,
    manager: EngineManager = Depends(get_manager),
):
    engine = manager.get_engine(_resolve_mode(mode, manager.default_mode))
    mids = await engine.client.get_all_mids()
    sym = req.symbol.strip().upper()
    ref_price = mids.get(sym) or req.reference_price
    return simulate_rolling_preview(
        side=req.side,
        initial_margin=req.initial_margin,
        leverage=req.leverage,
        roll_mode=req.roll_mode,
        trigger_type=req.trigger_type,
        trigger_pct=req.trigger_pct,
        profit_keep_ratio=req.profit_keep_ratio,
        order_type=req.order_type,
        stop_loss_type=req.stop_loss_type,
        stop_loss_pct=req.stop_loss_pct,
        reference_price=ref_price,
        rounds=10,
    )


@router.get("", response_model=list[StrategyOut])
async def list_strategies(
    all_modes: bool = False,
    mode: str | None = None,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    stmt = select(Strategy).order_by(desc(Strategy.id))
    if not all_modes:
        target_mode = _resolve_mode(mode, manager.default_mode)
        stmt = stmt.where(Strategy.trading_mode == target_mode)
    rows = db.scalars(stmt).all()
    return [_serialize_strategy(s, manager.get_engine(s.trading_mode)) for s in rows]


@router.post("", response_model=StrategyOut, dependencies=[Depends(require_auth)])
async def create_strategy(
    req: StrategyCreate,
    mode: str | None = None,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    target_mode = _resolve_mode(mode, manager.default_mode)
    engine = manager.get_engine(target_mode)
    if req.initial_margin * req.leverage < 10.0:
        raise HTTPException(
            status_code=400,
            detail=f"初始名义仓位 ${req.initial_margin * req.leverage:.2f} 低于 Hyperliquid 最低下单额 $10",
        )
    data = req.model_dump(exclude={"auto_start"})
    if not (data.get("name") or "").strip():
        margin_val = req.initial_margin
        margin_str = str(int(margin_val)) if float(margin_val).is_integer() else f"{margin_val:g}"
        data["name"] = f"{req.symbol} {req.leverage}x {margin_str}U"
    else:
        data["name"] = data["name"].strip()
    st = Strategy(
        **data,
        current_margin=req.initial_margin,
        peak_equity=req.initial_margin,
        trading_mode=target_mode,
        status="IDLE",
    )
    db.add(st)
    db.commit()
    db.refresh(st)
    engine._log_event(
        st.id,
        "INFO",
        "STRATEGY_CREATED",
        f"创建策略「{st.name}」[{st.symbol} {st.side} {st.leverage}x 本金 ${st.initial_margin:.2f} 模式 {st.roll_mode}]",
    )
    if req.auto_start:
        try:
            st = await engine.start_strategy(st.id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    return _serialize_strategy(st, engine)


@router.get("/{strategy_id}", response_model=StrategyOut)
async def get_strategy(
    strategy_id: int,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    st, engine = _get_strategy_and_engine(strategy_id, manager, db)
    return _serialize_strategy(st, engine)


@router.patch("/{strategy_id}", response_model=StrategyOut, dependencies=[Depends(require_auth)])
async def update_strategy(
    strategy_id: int,
    req: StrategyUpdate,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    st, engine = _get_strategy_and_engine(strategy_id, manager, db)

    updates = req.model_dump(exclude_unset=True)
    if st.position_size > 0:
        # While holding a position, leverage/margin_mode/initial_margin cannot be arbitrarily mutated
        for locked_field in ("margin_mode", "initial_margin"):
            updates.pop(locked_field, None)

    for k, v in updates.items():
        setattr(st, k, v)

    if st.status == "IDLE" and "initial_margin" in updates:
        st.current_margin = st.initial_margin
        st.peak_equity = st.initial_margin

    db.commit()
    db.refresh(st)
    engine._log_event(st.id, "INFO", "STRATEGY_UPDATED", f"更新策略「{st.name}」参数")
    return _serialize_strategy(st, engine)


@router.delete("/{strategy_id}", dependencies=[Depends(require_auth)])
async def delete_strategy(
    strategy_id: int,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    st, engine = _get_strategy_and_engine(strategy_id, manager, db)
    if st.status in ACTIVE_STATUSES or st.position_size > 0:
        raise HTTPException(status_code=400, detail="请先暂停并平仓后再删除该策略")
    name = st.name
    db.delete(st)
    db.commit()
    engine._log_event(None, "INFO", "STRATEGY_DELETED", f"已删除策略「{name}」(#{strategy_id})")
    return {"ok": True}


@router.post("/{strategy_id}/start", response_model=StrategyOut, dependencies=[Depends(require_auth)])
async def start_strategy(
    strategy_id: int,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    _, engine = _get_strategy_and_engine(strategy_id, manager, db)
    try:
        st = await engine.start_strategy(strategy_id)
        return _serialize_strategy(st, engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{strategy_id}/pause", response_model=StrategyOut, dependencies=[Depends(require_auth)])
async def pause_strategy(
    strategy_id: int,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    _, engine = _get_strategy_and_engine(strategy_id, manager, db)
    try:
        st = await engine.pause_strategy(strategy_id)
        return _serialize_strategy(st, engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{strategy_id}/close", response_model=StrategyOut, dependencies=[Depends(require_auth)])
async def close_strategy(
    strategy_id: int,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    _, engine = _get_strategy_and_engine(strategy_id, manager, db)
    try:
        st = await engine.manual_close_strategy(strategy_id)
        return _serialize_strategy(st, engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{strategy_id}/roll", response_model=StrategyOut, dependencies=[Depends(require_auth)])
async def roll_strategy(
    strategy_id: int,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    _, engine = _get_strategy_and_engine(strategy_id, manager, db)
    try:
        st = await engine.manual_roll_strategy(strategy_id)
        return _serialize_strategy(st, engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{strategy_id}/reopen", response_model=StrategyOut, dependencies=[Depends(require_auth)])
async def force_reopen_strategy(
    strategy_id: int,
    manager: EngineManager = Depends(get_manager),
    db: Session = Depends(get_db),
):
    _, engine = _get_strategy_and_engine(strategy_id, manager, db)
    try:
        st = await engine.force_reopen_strategy(strategy_id)
        return _serialize_strategy(st, engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/{strategy_id}/cycles", response_model=list[RollCycleOut])
async def get_strategy_cycles(strategy_id: int, db: Session = Depends(get_db)):
    rows = db.scalars(
        select(RollCycle)
        .where(RollCycle.strategy_id == strategy_id)
        .order_by(desc(RollCycle.round_no), desc(RollCycle.id))
    ).all()
    return [RollCycleOut.model_validate(r) for r in rows]
