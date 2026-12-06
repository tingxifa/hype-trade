from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import require_auth
from app.engine.notifier import validate_webhook_url
from app.engine.trading_engine import TradingEngine
from app.exchange.paper import PaperExchangeClient
from app.schemas import PaperPriceOverride, SettingsUpdate

router = APIRouter(tags=["settings"], dependencies=[Depends(require_auth)])


def get_engine(request: Request) -> TradingEngine:
    return request.app.state.engine


@router.get("/api/settings")
async def get_settings(engine: TradingEngine = Depends(get_engine)):
    return engine.get_all_settings()


@router.patch("/api/settings")
async def update_settings(req: SettingsUpdate, engine: TradingEngine = Depends(get_engine)):
    payload = req.model_dump(exclude_unset=True)
    if "webhook_url" in payload and payload["webhook_url"]:
        ok, reason = validate_webhook_url(payload["webhook_url"])
        if not ok:
            raise HTTPException(status_code=400, detail=reason)
    try:
        return await engine.update_settings(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/settings/test-connection")
async def test_connection(engine: TradingEngine = Depends(get_engine)):
    return await engine.client.test_connection()


@router.post("/api/settings/test-webhook")
async def test_webhook(engine: TradingEngine = Depends(get_engine)):
    cfg = engine.get_all_settings()
    ok, msg = await engine.notifier.send(
        webhook_url=cfg.get("webhook_url", ""),
        webhook_type=cfg.get("webhook_type", "GENERIC"),
        title="测试通知",
        content=f"Hype-Trade Webhook 连通性测试成功！当前环境: {engine.trading_mode}",
        telegram_chat_id=cfg.get("telegram_chat_id", ""),
    )
    return {"ok": ok, "message": msg}


@router.post("/api/settings/paper/reset")
async def reset_paper(balance: float = 10000.0, engine: TradingEngine = Depends(get_engine)):
    if balance <= 0:
        raise HTTPException(status_code=400, detail="初始资金必须大于 0")
    try:
        summary = await engine.reset_paper_account(balance)
        return {"ok": True, "summary": summary}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/settings/paper/price-override")
async def set_paper_price_override(req: PaperPriceOverride, engine: TradingEngine = Depends(get_engine)):
    if not isinstance(engine.client, PaperExchangeClient):
        raise HTTPException(status_code=400, detail="仅本地模拟盘模式支持手动模拟价格")
    sym = req.symbol.strip().upper()
    engine.client.set_price_override(sym, req.price)
    await engine.tick()
    return {"ok": True, "symbol": sym, "price": req.price, "overrides": engine.client.get_price_overrides()}


@router.delete("/api/settings/paper/price-override/{symbol}")
async def clear_paper_price_override(symbol: str, engine: TradingEngine = Depends(get_engine)):
    if not isinstance(engine.client, PaperExchangeClient):
        raise HTTPException(status_code=400, detail="仅本地模拟盘模式支持此操作")
    engine.client.clear_price_override(symbol)
    return {"ok": True, "overrides": engine.client.get_price_overrides()}


@router.post("/api/emergency-stop")
async def emergency_stop(engine: TradingEngine = Depends(get_engine)):
    return await engine.emergency_stop_all()
