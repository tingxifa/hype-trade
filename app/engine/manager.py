from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy.orm import sessionmaker

from app.auth import encrypt_secret, ensure_default_admin
from app.config import settings as env_settings
from app.engine.trading_engine import TradingEngine
from app.exchange.base import ExchangeClient

logger = logging.getLogger(__name__)

ALL_MODES = ("PAPER", "TESTNET", "MAINNET")


class EngineManager:
    """
    Runs PAPER, TESTNET, and MAINNET TradingEngine instances concurrently in parallel!
    Switching frontend view tabs NEVER stops or affects any background trading engine.
    """

    def __init__(
        self,
        session_factory: sessionmaker,
        exchange_client: ExchangeClient | None = None,
        fetch_live_prices: bool = True,
    ) -> None:
        self.session_factory = session_factory
        self.fetch_live_prices = fetch_live_prices
        self._single_test_mode = exchange_client is not None

        if exchange_client is not None:
            # Test mode with injected mock/paper client: run PAPER with injected client
            self.engines: dict[str, TradingEngine] = {
                "PAPER": TradingEngine(
                    session_factory=session_factory,
                    exchange_client=exchange_client,
                    fetch_live_prices=fetch_live_prices,
                    fixed_mode="PAPER",
                )
            }
            self.default_mode = "PAPER"
        else:
            self.engines = {
                mode: TradingEngine(
                    session_factory=session_factory,
                    exchange_client=None,
                    fetch_live_prices=fetch_live_prices,
                    fixed_mode=mode,
                )
                for mode in ALL_MODES
            }
            self.default_mode = env_settings.trading_mode.upper()
            if self.default_mode not in ALL_MODES:
                self.default_mode = "PAPER"

    @property
    def default_engine(self) -> TradingEngine:
        return self.engines.get(self.default_mode) or next(iter(self.engines.values()))

    def get_engine(self, mode: str | None = None) -> TradingEngine:
        if not mode:
            return self.default_engine
        m = mode.strip().upper()
        if m in self.engines:
            return self.engines[m]
        # In single-test mode, fall back to PAPER engine (which still supports view_mode queries)
        return self.default_engine

    def running_modes(self) -> list[str]:
        return [m for m, eng in self.engines.items() if eng._running]

    async def start_all(self) -> None:
        with self.session_factory() as db:
            ensure_default_admin(db)
            saved = self.default_engine._get_setting(db, "trading_mode", "")
            if saved in self.engines:
                self.default_mode = saved

        async def _safe_start(mode: str, eng: TradingEngine) -> None:
            try:
                await eng.start()
            except Exception as exc:
                logger.exception("Failed to start %s engine (other modes unaffected): %s", mode, exc)

        await asyncio.gather(*(_safe_start(m, e) for m, e in self.engines.items()))

    async def stop_all(self) -> None:
        await asyncio.gather(*(e.stop() for e in self.engines.values()), return_exceptions=True)

    def get_all_settings(self) -> dict[str, Any]:
        cfg = self.default_engine.get_all_settings()
        cfg["trading_mode"] = self.default_mode
        cfg["running_modes"] = self.running_modes()
        return cfg

    async def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        testnet_creds_changed = False
        mainnet_creds_changed = False
        new_default_mode = payload.get("trading_mode")

        with self.session_factory() as db:
            eng = self.default_engine
            if new_default_mode and new_default_mode.upper() in ALL_MODES:
                self.default_mode = new_default_mode.upper()
                eng._set_setting(db, "trading_mode", self.default_mode)

            for env_prefix in ("testnet", "mainnet"):
                addr_k = f"{env_prefix}_account_address"
                key_k = f"{env_prefix}_api_secret_key"
                clr_k = f"clear_{env_prefix}_secret"
                changed = False
                if addr_k in payload and payload[addr_k] is not None:
                    eng._set_setting(db, addr_k, payload[addr_k].strip())
                    changed = True
                if payload.get(clr_k):
                    eng._set_setting(db, key_k, "")
                    changed = True
                elif key_k in payload and payload[key_k] and payload[key_k].strip():
                    eng._set_setting(db, key_k, encrypt_secret(db, payload[key_k].strip()))
                    changed = True
                if changed:
                    if env_prefix == "testnet":
                        testnet_creds_changed = True
                    else:
                        mainnet_creds_changed = True

            for k in (
                "paper_initial_balance",
                "webhook_url",
                "webhook_type",
                "telegram_chat_id",
                "poll_interval_ms",
            ):
                if k in payload and payload[k] is not None:
                    eng._set_setting(db, k, str(payload[k]))
            for b in ("notify_on_roll", "notify_on_stop_loss", "notify_on_error"):
                if b in payload and payload[b] is not None:
                    eng._set_setting(db, b, "true" if payload[b] else "false")
            db.commit()

        # Reconnect ONLY the specific environment whose credentials changed — never interrupt other running modes!
        if testnet_creds_changed and "TESTNET" in self.engines:
            async with self.engines["TESTNET"]._lock:
                await self.engines["TESTNET"].switch_mode("TESTNET")
        if mainnet_creds_changed and "MAINNET" in self.engines:
            async with self.engines["MAINNET"]._lock:
                await self.engines["MAINNET"].switch_mode("MAINNET")

        return self.get_all_settings()
