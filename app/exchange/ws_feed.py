from __future__ import annotations

import asyncio
import json
import logging
import time

import websockets

logger = logging.getLogger(__name__)

HL_MAINNET_WS_URL = "wss://api.hyperliquid.xyz/ws"
HL_TESTNET_WS_URL = "wss://api.hyperliquid-testnet.xyz/ws"

DEFAULT_BBO_COINS = ("HYPE", "BTC", "ETH", "SOL")


class HyperliquidWSFeed:
    """
    Ultra-low-latency Hyperliquid WebSocket price stream:
    - Subscribes to `allMids` (covers all 235+ perps)
    - Subscribes to `bbo` (Best Bid/Offer) for HYPE/BTC/ETH/SOL + all active strategy coins,
      receiving ~50-100ms real-time tick-by-tick price pushes with ZERO REST rate-limit weight!
    - Auto JSON heartbeat (`{"method": "ping"}`) every 25s + auto reconnect on disconnect.
    """

    def __init__(self, testnet: bool = False) -> None:
        self.ws_url = HL_TESTNET_WS_URL if testnet else HL_MAINNET_WS_URL
        self.mids: dict[str, float] = {}
        self.connected: bool = False
        self.last_update_ts: float = 0.0
        self.msg_count: int = 0
        self.last_error: str | None = None
        self._running: bool = False
        self._task: asyncio.Task | None = None
        self._ws = None
        self._desired_bbo: set[str] = set(DEFAULT_BBO_COINS)
        self._subscribed_bbo: set[str] = set()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name=f"hl-ws-{self.ws_url}")

    async def stop(self) -> None:
        self._running = False
        self.connected = False
        self._ws = None
        self._subscribed_bbo.clear()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def ensure_bbo_symbols(self, symbols: list[str] | set[str]) -> None:
        """Dynamically subscribe `bbo` channel for any newly added strategy coins."""
        new_syms: list[str] = []
        for s in symbols:
            u = s.strip().upper()
            if u and u not in self._desired_bbo:
                self._desired_bbo.add(u)
                new_syms.append(u)
        if self._ws is not None and self.connected:
            for sym in list(self._desired_bbo - self._subscribed_bbo):
                try:
                    await self._ws.send(
                        json.dumps({"method": "subscribe", "subscription": {"type": "bbo", "coin": sym}})
                    )
                    self._subscribed_bbo.add(sym)
                except Exception:
                    break

    async def _run_loop(self) -> None:
        backoff = 1.0
        while self._running:
            try:
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=None,
                    close_timeout=5,
                    open_timeout=10,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    self._subscribed_bbo.clear()
                    self.connected = True
                    self.last_error = None
                    backoff = 1.0
                    logger.info("Connected to Hyperliquid WS: %s", self.ws_url)

                    # Subscribe to allMids + real-time BBO for majors & active strategy coins
                    await ws.send(
                        json.dumps({"method": "subscribe", "subscription": {"type": "allMids"}})
                    )
                    for sym in sorted(self._desired_bbo):
                        await ws.send(
                            json.dumps({"method": "subscribe", "subscription": {"type": "bbo", "coin": sym}})
                        )
                        self._subscribed_bbo.add(sym)

                    ping_task = asyncio.create_task(self._heartbeat(ws))
                    try:
                        async for raw in ws:
                            if not self._running:
                                break
                            self._handle_message(raw)
                    finally:
                        self._ws = None
                        self._subscribed_bbo.clear()
                        ping_task.cancel()
                        try:
                            await ping_task
                        except asyncio.CancelledError:
                            pass
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.connected = False
                self._ws = None
                self._subscribed_bbo.clear()
                self.last_error = str(exc)
                logger.warning("Hyperliquid WS disconnected (%s), reconnecting in %.1fs...", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.8, 10.0)
        self.connected = False

    async def _heartbeat(self, ws) -> None:
        while self._running:
            await asyncio.sleep(25)
            try:
                await ws.send(json.dumps({"method": "ping"}))
            except Exception:
                break

    def _handle_message(self, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
        except Exception:
            return
        if not isinstance(msg, dict):
            return
        channel = msg.get("channel")
        if channel == "bbo":
            data = msg.get("data", {})
            coin = str(data.get("coin", "")).upper()
            bbo = data.get("bbo", [])
            if coin and isinstance(bbo, list) and len(bbo) >= 2:
                bid_obj, ask_obj = bbo[0], bbo[1]
                prices = []
                if isinstance(bid_obj, dict) and bid_obj.get("px"):
                    prices.append(float(bid_obj["px"]))
                if isinstance(ask_obj, dict) and ask_obj.get("px"):
                    prices.append(float(ask_obj["px"]))
                if prices:
                    self.mids[coin] = sum(prices) / len(prices)
                    self.last_update_ts = time.time()
                    self.msg_count += 1
        elif channel == "allMids":
            mids_raw = msg.get("data", {}).get("mids", {})
            if isinstance(mids_raw, dict):
                for sym, val in mids_raw.items():
                    if sym.startswith("@"):
                        continue
                    try:
                        self.mids[sym.upper()] = float(val)
                    except (ValueError, TypeError):
                        continue
                self.last_update_ts = time.time()
                self.msg_count += 1

    def get_status(self) -> dict:
        age_ms = int((time.time() - self.last_update_ts) * 1000) if self.last_update_ts > 0 else None
        return {
            "ws_connected": self.connected,
            "ws_url": self.ws_url,
            "ws_msg_count": self.msg_count,
            "ws_bbo_coins": sorted(self._subscribed_bbo),
            "ws_last_age_ms": age_ms,
            "ws_error": self.last_error,
        }
