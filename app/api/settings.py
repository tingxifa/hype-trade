from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import require_auth
from app.engine.manager import EngineManager
from app.engine.notifier import validate_webhook_url
from app.exchange.paper import PaperExchangeClient
from app.schemas import PaperPriceOverride, SettingsUpdate

router = APIRouter(tags=["settings"], dependencies=[Depends(require_auth)])


def get_manager(request: Request) -> EngineManager:
    return request.app.state.engine_manager


@router.get("/api/settings")
async def get_settings(manager: EngineManager = Depends(get_manager)):
    return manager.get_all_settings()


@router.patch("/api/settings")
async def update_settings(req: SettingsUpdate, manager: EngineManager = Depends(get_manager)):
    payload = req.model_dump(exclude_unset=True)
    if "webhook_url" in payload and payload["webhook_url"]:
        ok, reason = validate_webhook_url(payload["webhook_url"])
        if not ok:
            raise HTTPException(status_code=400, detail=reason)
    try:
        return await manager.update_settings(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/settings/test-connection")
async def test_connection(
    mode: str | None = None,
    manager: EngineManager = Depends(get_manager),
):
    engine = manager.get_engine(mode)
    return await engine.client.test_connection()


@router.post("/api/settings/test-webhook")
async def test_webhook(manager: EngineManager = Depends(get_manager)):
    cfg = manager.get_all_settings()
    ok, msg = await manager.default_engine.notifier.send(
        webhook_url=cfg.get("webhook_url", ""),
        webhook_type=cfg.get("webhook_type", "GENERIC"),
        title="测试通知",
        content=f"Hype-Trade Webhook 连通性测试成功！当前并行运行环境: {', '.join(manager.running_modes())}",
        telegram_chat_id=cfg.get("telegram_chat_id", ""),
    )
    return {"ok": ok, "message": msg}


@router.post("/api/settings/paper/reset")
async def reset_paper(balance: float = 10000.0, manager: EngineManager = Depends(get_manager)):
    if balance <= 0:
        raise HTTPException(status_code=400, detail="初始资金必须大于 0")
    paper_engine = manager.get_engine("PAPER")
    try:
        summary = await paper_engine.reset_paper_account(balance)
        return {"ok": True, "summary": summary}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/settings/paper/price-override")
async def set_paper_price_override(req: PaperPriceOverride, manager: EngineManager = Depends(get_manager)):
    paper_engine = manager.get_engine("PAPER")
    if not isinstance(paper_engine.client, PaperExchangeClient):
        raise HTTPException(status_code=400, detail="仅本地模拟盘模式支持手动模拟价格")
    sym = req.symbol.strip().upper()
    paper_engine.client.set_price_override(sym, req.price)
    await paper_engine.tick()
    return {"ok": True, "symbol": sym, "price": req.price, "overrides": paper_engine.client.get_price_overrides()}


@router.delete("/api/settings/paper/price-override/{symbol}")
async def clear_paper_price_override(symbol: str, manager: EngineManager = Depends(get_manager)):
    paper_engine = manager.get_engine("PAPER")
    if not isinstance(paper_engine.client, PaperExchangeClient):
        raise HTTPException(status_code=400, detail="仅本地模拟盘模式支持此操作")
    paper_engine.client.clear_price_override(symbol)
    return {"ok": True, "overrides": paper_engine.client.get_price_overrides()}


@router.post("/api/emergency-stop")
async def emergency_stop(
    mode: str | None = None,
    manager: EngineManager = Depends(get_manager),
):
    engine = manager.get_engine(mode)
    return await engine.emergency_stop_all()
