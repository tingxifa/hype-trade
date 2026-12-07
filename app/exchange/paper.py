from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass

import httpx

from app.engine.calculator import (
    DEFAULT_MAKER_FEE_RATE,
    DEFAULT_TAKER_FEE_RATE,
    calc_est_liquidation_price,
    calc_unrealized_pnl,
    round_price_hl,
    round_size_hl,
)
from app.exchange.base import AccountState, Candle, CoinMeta, ExchangeClient, OrderResult, PositionInfo
from app.exchange.ws_feed import HyperliquidWSFeed

logger = logging.getLogger(__name__)

HL_MAINNET_INFO_URL = "https://api.hyperliquid.xyz/info"

FALLBACK_COINS: dict[str, tuple[int, int, float]] = {
    "HYPE": (2, 10, 22.5),
    "BTC": (5, 40, 95000.0),
    "ETH": (4, 25, 3200.0),
    "SOL": (2, 20, 185.0),
    "ARB": (1, 10, 0.85),
    "SUI": (1, 10, 3.60),
    "DOGE": (0, 10, 0.32),
    "WIF": (0, 10, 1.95),
    "AVAX": (2, 10, 36.0),
    "LINK": (1, 10, 21.0),
}


@dataclass
class _PaperPosition:
    symbol: str
    side: str  # LONG | SHORT
    size: float
    entry_price: float
    margin_used: float
    leverage: int
    margin_mode: str


@dataclass
class _PaperOpenOrder:
    cloid: str
    exchange_oid: str
    symbol: str
    is_buy: bool
    size: float
    limit_price: float
    reduce_only: bool
    created_at: float
    status: str = "OPEN"  # OPEN | FILLED | CANCELED
    filled_size: float = 0.0
    avg_fill_price: float | None = None
    fee: float = 0.0


class PaperExchangeClient(ExchangeClient):
    """
    Full-fidelity local Paper Trading engine.
    - Pulls real live Hyperliquid perp universe & mid prices (with offline fallback).
    - Supports manual price overrides for testing/simulation.
    - Simulates Maker/Taker fees, Isolated/Cross margin, limit order resting & fills,
      partial/full closes, and weighted-average ADD_ON pyramiding.
    """

    mode = "PAPER"

    def __init__(self, initial_balance: float = 10000.0, fetch_live_prices: bool = True) -> None:
        self.initial_balance = initial_balance
        self.wallet_balance = initial_balance  # Free cash (not locked in positions)
        self.realized_pnl: float = 0.0  # Exact cumulative realized cash PnL (incl. all fees)
        self.fetch_live_prices = fetch_live_prices
        self._http: httpx.AsyncClient | None = None
        self._coins_meta: dict[str, CoinMeta] = {}
        self._mids: dict[str, float] = {}
        self._price_overrides: dict[str, float] = {}
        self._last_meta_fetch: float = 0.0
        self._last_mids_fetch: float = 0.0
        self._leverage_cfg: dict[str, tuple[int, str]] = {}
        self._positions: dict[str, _PaperPosition] = {}
        self._orders: dict[str, _PaperOpenOrder] = {}
        self._live_feed_ok: bool = False
        self._ws_feed: HyperliquidWSFeed | None = None
        self._candle_cache: dict[tuple[str, str], tuple[float, list[Candle]]] = {}
        self._candle_overrides: dict[str, list[Candle]] = {}
        self._init_fallback_coins()

    def _init_fallback_coins(self) -> None:
        for sym, (sz_dec, max_lev, px) in FALLBACK_COINS.items():
            self._coins_meta[sym] = CoinMeta(symbol=sym, sz_decimals=sz_dec, max_leverage=max_lev, mark_price=px)
            self._mids[sym] = px

    async def connect(self) -> None:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=6.0)
        if self.fetch_live_prices:
            await self._refresh_meta(force=True)
            await self._refresh_mids(force=True)
            if self._ws_feed is None:
                self._ws_feed = HyperliquidWSFeed(testnet=False)
            await self._ws_feed.start()

    async def close(self) -> None:
        if self._ws_feed is not None:
            await self._ws_feed.stop()
            self._ws_feed = None
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def reset_account(self, new_balance: float) -> None:
        self.initial_balance = new_balance
        self.wallet_balance = new_balance
        self.realized_pnl = 0.0
        self._positions.clear()
        self._orders.clear()

    def restore_state(self, wallet_balance: float, positions: list[PositionInfo], realized_pnl: float = 0.0) -> None:
        self.wallet_balance = wallet_balance
        self.realized_pnl = realized_pnl
        self._positions.clear()
        for p in positions:
            if p.size > 0:
                self._positions[p.symbol] = _PaperPosition(
                    symbol=p.symbol,
                    side=p.side,
                    size=p.size,
                    entry_price=p.entry_price,
                    margin_used=p.margin_used,
                    leverage=p.leverage,
                    margin_mode=p.margin_mode,
                )

    def export_positions_margin(self) -> dict[str, float]:
        return {sym: round(pos.margin_used, 6) for sym, pos in self._positions.items() if pos.size > 0}

    def set_price_override(self, symbol: str, price: float) -> None:
        sym = symbol.upper()
        self._price_overrides[sym] = price
        self._mids[sym] = price
        if sym in self._coins_meta:
            self._coins_meta[sym].mark_price = price
        else:
            self._coins_meta[sym] = CoinMeta(symbol=sym, sz_decimals=2, max_leverage=20, mark_price=price)
        self._match_open_orders()

    def clear_price_override(self, symbol: str) -> None:
        self._price_overrides.pop(symbol.upper(), None)

    def get_price_overrides(self) -> dict[str, float]:
        return dict(self._price_overrides)

    def set_candles_override(self, symbol: str, candles: list[Candle]) -> None:
        self._candle_overrides[symbol.upper()] = list(candles)

    def clear_candles_override(self, symbol: str) -> None:
        self._candle_overrides.pop(symbol.upper(), None)

    async def get_candles(self, symbol: str, interval: str = "5m", limit: int = 25) -> list[Candle]:
        sym = symbol.upper()
        if sym in self._candle_overrides:
            return self._candle_overrides[sym][-limit:]
        if not self.fetch_live_prices:
            return []
        key = (sym, interval)
        now = time.monotonic()
        cache_ttl = 30.0 if interval in ("1h", "4h") else 10.0
        cached = self._candle_cache.get(key)
        if cached and now - cached[0] < cache_ttl:
            return cached[1][-limit:]
        interval_ms_map = {
            "1m": 60_000,
            "3m": 180_000,
            "5m": 300_000,
            "15m": 900_000,
            "1h": 3_600_000,
            "4h": 14_400_000,
        }
        step_ms = interval_ms_map.get(interval, 300_000)
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - step_ms * max(limit + 2, 30)
        try:
            if self._http is None:
                self._http = httpx.AsyncClient(timeout=6.0)
            resp = await self._http.post(
                HL_MAINNET_INFO_URL,
                json={"type": "candleSnapshot", "req": {"coin": sym, "interval": interval, "startTime": start_ms, "endTime": end_ms}},
            )
            resp.raise_for_status()
            raw = resp.json()
            candles = [
                Candle(
                    timestamp_ms=int(c["t"]),
                    open=float(c["o"]),
                    high=float(c["h"]),
                    low=float(c["l"]),
                    close=float(c["c"]),
                    volume=float(c.get("v", 0.0)),
                )
                for c in raw
                if isinstance(c, dict) and "o" in c and "c" in c
            ]
            self._candle_cache[key] = (now, candles)
            return candles[-limit:]
        except Exception as exc:
            logger.debug("Paper candle fetch failed for %s %s: %s", sym, interval, exc)
            return cached[1][-limit:] if cached else []

    async def _refresh_meta(self, force: bool = False) -> None:
        if not self.fetch_live_prices:
            return
        now = time.monotonic()
        if not force and now - self._last_meta_fetch < 300:
            return
        try:
            if self._http is None:
                self._http = httpx.AsyncClient(timeout=6.0)
            resp = await self._http.post(HL_MAINNET_INFO_URL, json={"type": "meta"})
            resp.raise_for_status()
            data = resp.json()
            universe = data.get("universe", [])
            if universe:
                for item in universe:
                    sym = item["name"].upper()
                    sz_dec = int(item.get("szDecimals", 2))
                    max_lev = int(item.get("maxLeverage", 20))
                    prev_px = self._mids.get(sym, 0.0)
                    self._coins_meta[sym] = CoinMeta(
                        symbol=sym, sz_decimals=sz_dec, max_leverage=max_lev, mark_price=prev_px
                    )
                self._last_meta_fetch = now
                self._live_feed_ok = True
        except Exception as exc:
            logger.debug("Paper meta fetch failed (using fallback): %s", exc)
            self._live_feed_ok = False

    async def _refresh_mids(self, force: bool = False) -> None:
        if not self.fetch_live_prices:
            return
        now = time.monotonic()
        if not force and now - self._last_mids_fetch < 0.8:
            return
        try:
            if self._http is None:
                self._http = httpx.AsyncClient(timeout=5.0)
            resp = await self._http.post(HL_MAINNET_INFO_URL, json={"type": "allMids"})
            resp.raise_for_status()
            raw = resp.json()
            if isinstance(raw, dict):
                for sym, val in raw.items():
                    u_sym = sym.upper()
                    if u_sym.startswith("@"):
                        continue
                    try:
                        px = float(val)
                    except (ValueError, TypeError):
                        continue
                    if u_sym not in self._price_overrides:
                        self._mids[u_sym] = px
                        if u_sym in self._coins_meta:
                            self._coins_meta[u_sym].mark_price = px
                self._last_mids_fetch = now
                self._live_feed_ok = True
                self._match_open_orders()
        except Exception as exc:
            logger.debug("Paper allMids fetch failed (using cached/fallback): %s", exc)
            self._live_feed_ok = False

    async def get_coins_meta(self) -> dict[str, CoinMeta]:
        await self._refresh_meta()
        await self._refresh_mids()
        for sym, meta in self._coins_meta.items():
            if sym in self._mids:
                meta.mark_price = self._mids[sym]
        return dict(self._coins_meta)

    async def get_all_mids(self) -> dict[str, float]:
        if self._ws_feed and self._ws_feed.connected and self._ws_feed.mids:
            for sym, px in self._ws_feed.mids.items():
                if sym not in self._price_overrides:
                    self._mids[sym] = px
                    if sym in self._coins_meta:
                        self._coins_meta[sym].mark_price = px
            self._live_feed_ok = True
            self._match_open_orders()
        else:
            await self._refresh_mids()
        mids = dict(self._mids)
        mids.update(self._price_overrides)
        return mids

    def get_feed_status(self) -> dict:
        if self._ws_feed:
            return self._ws_feed.get_status()
        return {"ws_connected": False, "ws_msg_count": 0, "ws_last_age_ms": None}

    async def set_leverage(self, symbol: str, leverage: int, margin_mode: str) -> None:
        sym = symbol.upper()
        self._leverage_cfg[sym] = (leverage, margin_mode)
        if sym in self._positions:
            self._positions[sym].leverage = leverage
            self._positions[sym].margin_mode = margin_mode

    def _get_symbol_meta(self, symbol: str) -> CoinMeta:
        return self._coins_meta.get(symbol.upper(), CoinMeta(symbol=symbol.upper(), sz_decimals=2, max_leverage=20))

    def _execute_fill(
        self,
        symbol: str,
        is_buy: bool,
        size: float,
        fill_price: float,
        reduce_only: bool,
        is_maker: bool,
    ) -> tuple[bool, float, str | None]:
        """Apply fill to simulated positions & wallet balance. Returns (ok, fee, error)."""
        sym = symbol.upper()
        meta = self._get_symbol_meta(sym)
        sz = round_size_hl(size, meta.sz_decimals)
        if sz <= 0:
            return False, 0.0, "下单数量经精度截断后为 0"

        notional = sz * fill_price
        fee_rate = DEFAULT_MAKER_FEE_RATE if is_maker else DEFAULT_TAKER_FEE_RATE
        fee = notional * fee_rate
        leverage, margin_mode = self._leverage_cfg.get(sym, (5, "ISOLATED"))
        pos = self._positions.get(sym)
        order_side = "LONG" if is_buy else "SHORT"

        if reduce_only:
            if pos is None or pos.size <= 0:
                return False, 0.0, "无持仓可平"
            if pos.side == order_side:
                return False, 0.0, "只减仓订单方向与持仓同向"
            close_sz = min(sz, pos.size)
            close_notional = close_sz * fill_price
            fee = close_notional * fee_rate
            pnl = calc_unrealized_pnl(pos.side, pos.entry_price, fill_price, close_sz)
            ratio = close_sz / pos.size
            released_margin = pos.margin_used * ratio
            settlement = max(0.0, released_margin + pnl - fee)
            self.wallet_balance += settlement
            self.realized_pnl += settlement - released_margin
            remaining = round_size_hl(pos.size - close_sz, meta.sz_decimals)
            if remaining <= 0 or close_sz >= pos.size - 1e-12:
                self._positions.pop(sym, None)
            else:
                pos.size = remaining
                pos.margin_used = max(0.0, pos.margin_used - released_margin)
            return True, fee, None

        # Opening or adding to position
        if pos is None:
            req_margin = notional / leverage
            if self.wallet_balance + 1e-6 < req_margin + fee:
                return (
                    False,
                    0.0,
                    f"模拟盘可用余额不足: 需要 ${req_margin + fee:.2f}, 可用 ${self.wallet_balance:.2f}",
                )
            self.wallet_balance -= req_margin + fee
            self.realized_pnl -= fee
            self._positions[sym] = _PaperPosition(
                symbol=sym,
                side=order_side,
                size=sz,
                entry_price=fill_price,
                margin_used=req_margin,
                leverage=leverage,
                margin_mode=margin_mode,
            )
            return True, fee, None

        if pos.side == order_side:
            # Pyramiding / ADD_ON: unrealized profit covers incremental margin first so wallet isn't drained
            req_margin = notional / leverage
            cur_upnl = calc_unrealized_pnl(pos.side, pos.entry_price, fill_price, pos.size)
            usable_funds = self.wallet_balance + max(0.0, cur_upnl)
            if usable_funds + 1e-6 < req_margin + fee:
                return (
                    False,
                    0.0,
                    f"加仓保证金不足: 需要 ${req_margin + fee:.2f}, 可用 ${usable_funds:.2f}",
                )
            # Only lock extra cash from wallet if req_margin exceeds current unrealized profit
            extra_cash_margin = max(0.0, req_margin - max(0.0, cur_upnl))
            cash_needed = extra_cash_margin + fee
            actual_cash_margin = min(extra_cash_margin, max(0.0, self.wallet_balance - fee))
            self.wallet_balance = max(0.0, self.wallet_balance - (actual_cash_margin + fee))
            pos.margin_used += actual_cash_margin
            self.realized_pnl -= fee
            total_sz = pos.size + sz
            pos.entry_price = (pos.entry_price * pos.size + fill_price * sz) / total_sz
            pos.size = total_sz
            return True, fee, None

        # Opposite direction non-reduce-only: close existing first
        close_sz = min(sz, pos.size)
        pnl = calc_unrealized_pnl(pos.side, pos.entry_price, fill_price, close_sz)
        ratio = close_sz / pos.size
        released_margin = pos.margin_used * ratio
        settlement = max(0.0, released_margin + pnl - fee)
        self.wallet_balance += settlement
        self.realized_pnl += settlement - released_margin
        if close_sz >= pos.size - 1e-12:
            self._positions.pop(sym, None)
        else:
            pos.size = round_size_hl(pos.size - close_sz, meta.sz_decimals)
            pos.margin_used = max(0.0, pos.margin_used - released_margin)
        return True, fee, None

    def _match_open_orders(self) -> None:
        for order in list(self._orders.values()):
            if order.status != "OPEN":
                continue
            cur_px = self._price_overrides.get(order.symbol) or self._mids.get(order.symbol)
            if cur_px is None or cur_px <= 0:
                continue
            triggered = (order.is_buy and cur_px <= order.limit_price) or (
                (not order.is_buy) and cur_px >= order.limit_price
            )
            if triggered:
                ok, fee, err = self._execute_fill(
                    symbol=order.symbol,
                    is_buy=order.is_buy,
                    size=order.size,
                    fill_price=order.limit_price,
                    reduce_only=order.reduce_only,
                    is_maker=True,
                )
                if ok:
                    order.status = "FILLED"
                    order.filled_size = order.size
                    order.avg_fill_price = order.limit_price
                    order.fee = fee
                else:
                    order.status = "CANCELED"
                    logger.warning("Paper limit order %s failed on fill: %s", order.cloid, err)

    async def place_market_order(
        self,
        symbol: str,
        is_buy: bool,
        size: float,
        reduce_only: bool,
        slippage_pct: float,
        cloid: str,
    ) -> OrderResult:
        sym = symbol.upper()
        mids = await self.get_all_mids()
        px = mids.get(sym)
        if not px or px <= 0:
            return OrderResult(cloid=cloid, status="FAILED", error_message=f"无法获取 {sym} 实时价格")

        # Small realistic simulated slippage (10% of max slippage cap, capped at 0.02%)
        sim_slip = min(slippage_pct / 100.0 * 0.05, 0.0002)
        fill_px = px * (1.0 + sim_slip) if is_buy else px * (1.0 - sim_slip)
        meta = self._get_symbol_meta(sym)
        fill_px = round_price_hl(fill_px, meta.sz_decimals)
        sz = round_size_hl(size, meta.sz_decimals)

        ok, fee, err = self._execute_fill(
            symbol=sym,
            is_buy=is_buy,
            size=sz,
            fill_price=fill_px,
            reduce_only=reduce_only,
            is_maker=False,
        )
        if not ok:
            return OrderResult(cloid=cloid, status="FAILED", error_message=err)

        oid = f"paper-{uuid.uuid4().hex[:10]}"
        return OrderResult(
            cloid=cloid,
            exchange_oid=oid,
            status="FILLED",
            filled_size=sz,
            avg_fill_price=fill_px,
            fee=fee,
        )

    async def place_limit_order(
        self,
        symbol: str,
        is_buy: bool,
        size: float,
        limit_price: float,
        reduce_only: bool,
        cloid: str,
        post_only: bool = False,
    ) -> OrderResult:
        sym = symbol.upper()
        meta = self._get_symbol_meta(sym)
        sz = round_size_hl(size, meta.sz_decimals)
        lpx = round_price_hl(limit_price, meta.sz_decimals)
        if sz <= 0:
            return OrderResult(cloid=cloid, status="FAILED", error_message="下单数量过小，截断后为 0")

        mids = await self.get_all_mids()
        cur_px = mids.get(sym, 0.0)
        oid = f"paper-{uuid.uuid4().hex[:10]}"

        # Post-Only (ALO) top-of-book Maker order in Paper mode fills at Maker fee (0.015%) with 0 slippage
        if post_only and cur_px > 0 and ((is_buy and lpx >= cur_px) or ((not is_buy) and lpx <= cur_px)):
            fill_px = lpx
            ok, fee, err = self._execute_fill(
                symbol=sym,
                is_buy=is_buy,
                size=sz,
                fill_price=fill_px,
                reduce_only=reduce_only,
                is_maker=True,
            )
            if not ok:
                return OrderResult(cloid=cloid, status="FAILED", error_message=err)
            return OrderResult(
                cloid=cloid,
                exchange_oid=oid,
                status="FILLED",
                filled_size=sz,
                avg_fill_price=fill_px,
                fee=fee,
            )

        # If regular GTC limit price immediately crosses current mid price, fill immediately as taker
        if cur_px > 0 and ((is_buy and lpx >= cur_px) or ((not is_buy) and lpx <= cur_px)):
            fill_px = cur_px
            ok, fee, err = self._execute_fill(
                symbol=sym,
                is_buy=is_buy,
                size=sz,
                fill_price=fill_px,
                reduce_only=reduce_only,
                is_maker=False,
            )
            if not ok:
                return OrderResult(cloid=cloid, status="FAILED", error_message=err)
            return OrderResult(
                cloid=cloid,
                exchange_oid=oid,
                status="FILLED",
                filled_size=sz,
                avg_fill_price=fill_px,
                fee=fee,
            )

        order = _PaperOpenOrder(
            cloid=cloid,
            exchange_oid=oid,
            symbol=sym,
            is_buy=is_buy,
            size=sz,
            limit_price=lpx,
            reduce_only=reduce_only,
            created_at=time.time(),
        )
        self._orders[cloid] = order
        return OrderResult(cloid=cloid, exchange_oid=oid, status="OPEN")

    async def check_order_status(
        self, symbol: str, cloid: str, exchange_oid: str | None = None
    ) -> OrderResult:
        await self._refresh_mids()
        self._match_open_orders()
        order = self._orders.get(cloid)
        if order is None:
            return OrderResult(cloid=cloid, exchange_oid=exchange_oid, status="CANCELED")
        return OrderResult(
            cloid=cloid,
            exchange_oid=order.exchange_oid,
            status=order.status,
            filled_size=order.filled_size,
            avg_fill_price=order.avg_fill_price,
            fee=order.fee,
        )

    async def cancel_order(
        self, symbol: str, cloid: str, exchange_oid: str | None = None
    ) -> bool:
        order = self._orders.get(cloid)
        if order and order.status == "OPEN":
            order.status = "CANCELED"
            return True
        return False

    async def get_account_state(self) -> AccountState:
        mids = await self.get_all_mids()
        self._match_open_orders()
        positions_out: dict[str, PositionInfo] = {}
        total_margin = 0.0
        total_upnl = 0.0

        for sym, pos in list(self._positions.items()):
            px = mids.get(sym, pos.entry_price)
            upnl = calc_unrealized_pnl(pos.side, pos.entry_price, px, pos.size)
            liq = calc_est_liquidation_price(pos.side, pos.entry_price, pos.leverage)
            total_margin += pos.margin_used
            total_upnl += upnl
            positions_out[sym] = PositionInfo(
                symbol=sym,
                side=pos.side,
                size=pos.size,
                entry_price=pos.entry_price,
                margin_used=pos.margin_used,
                unrealized_pnl=upnl,
                leverage=pos.leverage,
                margin_mode=pos.margin_mode,
                liquidation_price=liq,
            )

        equity = self.wallet_balance + total_margin + total_upnl
        return AccountState(
            equity=round(equity, 4),
            available_balance=round(max(0.0, self.wallet_balance), 4),
            total_margin_used=round(total_margin, 4),
            unrealized_pnl=round(total_upnl, 4),
            positions=positions_out,
        )

    async def test_connection(self) -> dict:
        await self._refresh_mids(force=True)
        ws_st = self.get_feed_status()
        return {
            "ok": True,
            "mode": "PAPER",
            "live_price_feed": self._live_feed_ok,
            "ws_connected": ws_st.get("ws_connected", False),
            "ws_msg_count": ws_st.get("ws_msg_count", 0),
            "coins_loaded": len(self._coins_meta),
            "hype_price": self._mids.get("HYPE"),
            "message": "模拟盘运行正常（WebSocket 毫秒级实时行情流）"
            if ws_st.get("ws_connected")
            else (
                "模拟盘运行正常（REST 实时行情）"
                if self._live_feed_ok
                else "模拟盘运行正常（离线模式，使用本地缓存/手动行情）"
            ),
        }
