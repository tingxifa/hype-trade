from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.api import auth, dashboard, orders, settings as settings_api, strategies
from app.config import settings
from app.database import SessionLocal, get_db, init_db
from app.engine.trading_engine import TradingEngine

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

WEB_DIR = Path(__file__).resolve().parent / "web"
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))


def create_app(
    session_factory=None,
    exchange_client=None,
    start_engine: bool = True,
    fetch_live_prices: bool = True,
) -> FastAPI:
    sf = session_factory or SessionLocal

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db()
        engine = TradingEngine(
            session_factory=sf,
            exchange_client=exchange_client,
            fetch_live_prices=fetch_live_prices,
        )
        app.state.engine = engine
        if start_engine:
            await engine.start()
        yield
        if start_engine:
            await engine.stop()

    app = FastAPI(
        title="Hype-Trade | Hyperliquid 自动滚仓交易系统",
        version="1.0.0",
        lifespan=lifespan,
    )

    if session_factory is not None:
        def _override_get_db():
            db = session_factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _override_get_db

    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

    app.include_router(auth.router)
    app.include_router(dashboard.router)
    app.include_router(strategies.router)
    app.include_router(orders.router)
    app.include_router(settings_api.router)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return templates.TemplateResponse(request, "index.html")

    return app


app = create_app()
