from __future__ import annotations

import hashlib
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
from app.engine.manager import EngineManager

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
        manager = EngineManager(
            session_factory=sf,
            exchange_client=exchange_client,
            fetch_live_prices=fetch_live_prices,
        )
        app.state.engine_manager = manager
        app.state.engine = manager.default_engine
        if start_engine:
            await manager.start_all()
        yield
        if start_engine:
            await manager.stop_all()

    app = FastAPI(
        title="Hype-Trade | Hyperliquid 自动滚仓交易系统",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url="/redoc" if settings.enable_docs else None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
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

    def _compute_asset_version() -> str:
        h = hashlib.md5()
        for fname in ("app.js", "style.css"):
            fpath = WEB_DIR / "static" / fname
            if fpath.exists():
                h.update(fpath.read_bytes())
        return h.hexdigest()[:10]

    asset_v = _compute_asset_version()

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        resp = templates.TemplateResponse(request, "index.html", {"asset_v": asset_v})
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    return app


app = create_app()
