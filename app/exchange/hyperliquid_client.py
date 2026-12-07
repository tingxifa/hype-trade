from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants
from hyperliquid.utils.types import Cloid

from app.engine.calculator import DEFAULT_MAKER_FEE_RATE, DEFAULT_TAKER_FEE_RATE, round_price_hl, round_size_hl
from app.exchange.base import AccountState, Candle, CoinMeta, ExchangeClient, OrderResult, PositionInfo
from app.exchange.ws_feed import HyperliquidWSFeed

logger = logging.getLogger(__name__)


class HyperliquidExchangeClient(ExchangeClient):
    """
    Production Hyperliquid Exchange Client using official hyperliquid-python-sdk.
    Supports TESTNET and MAINNET via API/Agent wallet (cannot withdraw funds).
    """

    def __init__(self, mode: str, account_address: str, api_secret_key: str) -> None:
        self.mode = mode.upper()
        self.base_url = constants.MAINNET_API_URL if self.mode == "MAINNET" else constants.TESTNET_API_URL
        self.account_address = account_address.strip()
        self._api_secret_key = api_secret_key.strip()
        self._info: Info | None = None
        self._exchange: Exchange | None = None
        self._coins_meta: dict[str, CoinMeta] = {}
        self._mids: dict[str, float] = {}
        self._last_meta_fetch: float = 0.0
        self._last_mids_fetch: float = 0.0
        self._last_acct_fetch: float = 0.0
        self._cached_acct: AccountState | None = None
        self._user_abstraction: str | None = None
        self._last_abstraction_fetch: float = 0.0
        self._spot_token_prices: dict[str, float] = {"USDC": 1.0, "USDT0": 1.0, "USDE": 1.0, "USDH": 1.0}
        self._last_spot_px_fetch: float = 0.0
        self._candle_cache: dict[tuple[str, str], tuple[float, list[Candle]]] = {}
        self._ws_feed: HyperliquidWSFeed | None = None

    def _ensure_clients(self) -> None:
        if self._info is None:
            self._info = Info(self.base_url, skip_ws=True)
        if self._exchange is None and self._api_secret_key:
            key = self._api_secret_key if self._api_secret_key.startswith("0x") else f"0x{self._api_secret_key}"
            wallet = Account.from_key(key)
            acct_addr = self.account_address or wallet.address
            self.account_address = acct_addr
            self._exchange = Exchange(wallet, base_url=self.base_url, account_address=acct_addr)

    async def connect(self) -> None:
        await asyncio.to_thread(self._ensure_clients)
        if self._ws_feed is None:
            self._ws_feed = HyperliquidWSFeed(testnet=(self.mode != "MAINNET"))
        await self._ws_feed.start()
        try:
            await self.get_coins_meta()
        except Exception as exc:
            logger.warning("Initial meta fetch warning (%s): %s", self.mode, exc)

    async def close(self) -> None:
        if self._ws_feed is not None:
            await self._ws_feed.stop()
            self._ws_feed = None
        self._info = None
        self._exchange = None

    def get_feed_status(self) -> dict:
        if self._ws_feed:
            return self._ws_feed.get_status()
        return {"ws_connected": False, "ws_msg_count": 0, "ws_last_age_ms": None}

    async def get_coins_meta(self) -> dict[str, CoinMeta]:
        now = time.monotonic()
        if self._coins_meta and now - self._last_meta_fetch < 300:
            return dict(self._coins_meta)
        await asyncio.to_thread(self._ensure_clients)
        meta = await asyncio.to_thread(self._info.meta)
        mids = await self.get_all_mids()
        result: dict[str, CoinMeta] = {}
        for item in meta.get("universe", []):
            sym = item["name"].upper()
            result[sym] = CoinMeta(
                symbol=sym,
                sz_decimals=int(item.get("szDecimals", 2)),
                max_leverage=int(item.get("maxLeverage", 20)),
                mark_price=mids.get(sym, 0.0),
            )
        self._coins_meta = result
        self._last_meta_fetch = now
        return dict(self._coins_meta)

    async def get_all_mids(self) -> dict[str, float]:
        if self._ws_feed and self._ws_feed.connected and self._ws_feed.mids:
            self._mids.update(self._ws_feed.mids)
            return dict(self._mids)
        now = time.monotonic()
        if self._mids and now - self._last_mids_fetch < 1.0:
            return dict(self._mids)
        await asyncio.to_thread(self._ensure_clients)
        raw = await asyncio.to_thread(self._info.all_mids)
        parsed: dict[str, float] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k.startswith("@"):
                    continue
                try:
                    parsed[k.upper()] = float(v)
                except (ValueError, TypeError):
                    continue
        self._mids = parsed
        self._last_mids_fetch = now
        return dict(self._mids)

    async def get_candles(self, symbol: str, interval: str = "5m", limit: int = 25) -> list[Candle]:
        sym = symbol.upper()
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
            await asyncio.to_thread(self._ensure_clients)
            raw = await asyncio.to_thread(self._info.candles_snapshot, sym, interval, start_ms, end_ms)
            candles = [
                Candle(
                    timestamp_ms=int(c["t"]),
                    open=float(c["o"]),
                    high=float(c["h"]),
                    low=float(c["l"]),
                    close=float(c["c"]),
                    volume=float(c.get("v", 0.0)),
                )
                for c in (raw or [])
                if isinstance(c, dict) and "o" in c and "c" in c
            ]
            self._candle_cache[key] = (now, candles)
            return candles[-limit:]
        except Exception as exc:
            logger.debug("Hyperliquid candle fetch failed for %s %s: %s", sym, interval, exc)
            return cached[1][-limit:] if cached else []

    async def _get_user_abstraction(self, force: bool = False) -> str:
        now = time.monotonic()
        if not force and self._user_abstraction is not None and now - self._last_abstraction_fetch < 60.0:
            return self._user_abstraction
        try:
            raw = await asyncio.to_thread(self._info.query_user_abstraction_state, self.account_address)
            mode_str = str(raw).strip() if raw is not None else "disabled"
        except Exception as exc:
            logger.debug("query_user_abstraction_state failed (%s): %s", self.mode, exc)
            mode_str = self._user_abstraction or "disabled"
        self._user_abstraction = mode_str
        self._last_abstraction_fetch = now
        return mode_str

    async def _get_spot_token_prices(self) -> dict[str, float]:
        now = time.monotonic()
        if len(self._spot_token_prices) > 4 and now - self._last_spot_px_fetch < 60.0:
            return self._spot_token_prices
        prices = {"USDC": 1.0, "USDT0": 1.0, "USDE": 1.0, "USDH": 1.0}
        try:
            raw = await asyncio.to_thread(self._info.spot_meta_and_asset_ctxs)
            if isinstance(raw, list) and len(raw) >= 2:
                meta_obj, ctxs = raw[0], raw[1]
                tokens = {t["index"]: str(t["name"]).upper() for t in meta_obj.get("tokens", [])}
                for u, ctx in zip(meta_obj.get("universe", []), ctxs):
                    t_list = u.get("tokens", [])
                    if len(t_list) == 2 and tokens.get(t_list[1]) == "USDC":
                        px = float(ctx.get("midPx") or ctx.get("markPx") or 0.0)
                        base_name = tokens.get(t_list[0], "")
                        if base_name and px > 0:
                            prices[base_name] = px
            self._spot_token_prices = prices
            self._last_spot_px_fetch = now
        except Exception as exc:
            logger.debug("spot_meta_and_asset_ctxs fetch failed (%s): %s", self.mode, exc)
        return self._spot_token_prices

    async def get_account_state(self, force: bool = False) -> AccountState:
        now = time.monotonic()
        if not force and self._cached_acct is not None and now - self._last_acct_fetch < 2.0:
            return self._cached_acct
        await asyncio.to_thread(self._ensure_clients)
        if not self.account_address:
            return AccountState(
                equity=0.0,
                available_balance=0.0,
                total_margin_used=0.0,
                unrealized_pnl=0.0,
                account_mode="STANDARD",
            )

        # Query Perp clearinghouseState + Spot clearinghouseState + User Abstraction together
        # so Unified Account / Portfolio Margin / Standard accounts all report real Hyperliquid balances.
        state_task = asyncio.to_thread(self._info.user_state, self.account_address)
        spot_task = asyncio.to_thread(self._info.spot_user_state, self.account_address)
        abs_task = self._get_user_abstraction(force=force)
        state, spot_state, abstraction = await asyncio.gather(
            state_task,
            spot_task,
            abs_task,
            return_exceptions=True,
        )
        if isinstance(state, Exception):
            raise state
        if isinstance(spot_state, Exception):
            logger.debug("spot_user_state fetch failed (%s): %s", self.mode, spot_state)
            spot_state = {}
        if isinstance(abstraction, Exception):
            abstraction = "disabled"

        margin_summary = (state or {}).get("marginSummary", {})
        perp_equity = float(margin_summary.get("accountValue", 0.0))
        perp_margin_used = float(margin_summary.get("totalMarginUsed", 0.0))
        perp_withdrawable = float((state or {}).get("withdrawable", max(0.0, perp_equity - perp_margin_used)))

        positions: dict[str, PositionInfo] = {}
        total_upnl = 0.0
        for item in (state or {}).get("assetPositions", []):
            p = item.get("position", {})
            szi = float(p.get("szi", 0.0))
            if abs(szi) <= 1e-12:
                continue
            sym = str(p.get("coin", "")).upper()
            side = "LONG" if szi > 0 else "SHORT"
            entry_px = float(p.get("entryPx") or 0.0)
            upnl = float(p.get("unrealizedPnl") or 0.0)
            margin_used = float(p.get("marginUsed") or 0.0)
            lev_info = p.get("leverage", {})
            lev = int(lev_info.get("value", 1))
            mmode = "CROSS" if lev_info.get("type") == "cross" else "ISOLATED"
            liq_raw = p.get("liquidationPx")
            liq_px = float(liq_raw) if liq_raw not in (None, "") else None
            total_upnl += upnl
            positions[sym] = PositionInfo(
                symbol=sym,
                side=side,
                size=abs(szi),
                entry_price=entry_px,
                margin_used=margin_used,
                unrealized_pnl=upnl,
                leverage=lev,
                margin_mode=mmode,
                liquidation_price=liq_px,
            )

        # Parse Spot / Unified balances
        spot_balances = (spot_state or {}).get("balances", []) if isinstance(spot_state, dict) else []
        usdc_total = 0.0
        usdc_hold = 0.0
        usdc_spot_hold = 0.0
        non_usdc_balances: list[tuple[str, float]] = []
        for b in spot_balances:
            coin = str(b.get("coin", "")).upper()
            tot = float(b.get("total", 0.0) or 0.0)
            if coin == "USDC":
                usdc_total = tot
                usdc_hold = float(b.get("hold", 0.0) or 0.0)
                usdc_spot_hold = float(b.get("spotHold", 0.0) or 0.0)
            elif abs(tot) > 1e-8:
                non_usdc_balances.append((coin, tot))

        spot_other_usd = 0.0
        if non_usdc_balances:
            spot_px_map = await self._get_spot_token_prices()
            for coin, tot in non_usdc_balances:
                px = spot_px_map.get(coin) or self._mids.get(coin) or 0.0
                spot_other_usd += tot * px
        spot_all_usd = usdc_total + spot_other_usd

        abs_lower = str(abstraction).lower()
        is_portfolio_margin = abs_lower == "portfoliomargin" or bool(
            isinstance(spot_state, dict) and spot_state.get("portfolioMarginEnabled")
        )
        is_unified = abs_lower in ("unifiedaccount", "dexabstraction") or is_portfolio_margin

        if is_unified:
            account_mode = "PORTFOLIO_MARGIN" if is_portfolio_margin else "UNIFIED"
            # In Hyperliquid Unified Account / Portfolio Margin:
            # spotClearinghouseState is the source of truth for total equity (already reflects perp PnL & margins).
            # clearinghouseState.marginSummary ONLY reflects margin currently allocated to open perp positions.
            equity = spot_all_usd if (spot_all_usd > 0 or perp_equity <= 0) else perp_equity
            total_margin_used = perp_margin_used
            if is_portfolio_margin and usdc_hold < 0:
                available_balance = max(0.0, usdc_total - perp_margin_used - max(0.0, usdc_spot_hold))
            else:
                available_balance = max(0.0, usdc_total - max(0.0, usdc_hold)) + max(0.0, perp_withdrawable)
                if equity > 0:
                    available_balance = min(equity, available_balance)
            spot_equity = spot_other_usd
        else:
            account_mode = "STANDARD"
            equity = perp_equity
            total_margin_used = perp_margin_used
            available_balance = perp_withdrawable
            spot_equity = spot_all_usd

        acct = AccountState(
            equity=equity,
            available_balance=available_balance,
            total_margin_used=total_margin_used,
            unrealized_pnl=total_upnl,
            positions=positions,
            account_mode=account_mode,
            spot_equity=spot_equity,
        )
        self._cached_acct = acct
        self._last_acct_fetch = time.monotonic()
        return acct

    async def set_leverage(self, symbol: str, leverage: int, margin_mode: str) -> None:
        await asyncio.to_thread(self._ensure_clients)
        if self._exchange is None:
            raise RuntimeError("未配置 HL_API_SECRET_KEY，无法执行实盘杠杆设置")
        is_cross = margin_mode.upper() == "CROSS"
        res = await asyncio.to_thread(self._exchange.update_leverage, leverage, symbol.upper(), is_cross)
        if isinstance(res, dict) and res.get("status") != "ok":
            logger.warning("update_leverage response for %s: %s", symbol, res)

    def _format_hl_error(self, raw_err: Any) -> str:
        msg = str(raw_err.get("response", raw_err)) if isinstance(raw_err, dict) else str(raw_err)
        low = msg.lower()
        if "does not exist" in low:
            return f"钱包或 API Wallet 未在 {self.mode} 激活/授权（请确认已在官网领水/入金并授权 API 钱包）｜原文: {msg}"
        if "insufficient margin" in low or "insufficient balance" in low:
            return f"账户可用保证金不足｜原文: {msg}"
        if "minimum value" in low:
            return f"下单金额低于 Hyperliquid 最低限额($10)｜原文: {msg}"
        if "could not immediately match" in low:
            return f"市价单(IOC)未能匹配到盘口对手单（通常是盘口价差大于最大滑点，尤其测试网 HYPE 等币种点差可达 5%~10%，建议调大滑点或用 BTC/ETH 测试）｜原文: {msg}"
        if "invalid price" in low or "tick" in low:
            return f"委托价格精度不符合交易所要求｜原文: {msg}"
        return msg

    def _parse_order_response(self, cloid: str, res: Any, is_maker: bool) -> OrderResult:
        if not isinstance(res, dict) or res.get("status") != "ok":
            return OrderResult(cloid=cloid, status="FAILED", error_message=self._format_hl_error(res))
        statuses = res.get("response", {}).get("data", {}).get("statuses", [])
        if not statuses:
            return OrderResult(cloid=cloid, status="FAILED", error_message="交易所返回空订单状态")
        st = statuses[0]
        if "error" in st:
            return OrderResult(cloid=cloid, status="FAILED", error_message=self._format_hl_error(st["error"]))
        if "filled" in st:
            f = st["filled"]
            sz = float(f.get("totalSz", 0.0))
            px = float(f.get("avgPx", 0.0))
            oid = str(f.get("oid", ""))
            fee = sz * px * (DEFAULT_MAKER_FEE_RATE if is_maker else DEFAULT_TAKER_FEE_RATE)
            return OrderResult(
                cloid=cloid,
                exchange_oid=oid,
                status="FILLED",
                filled_size=sz,
                avg_fill_price=px,
                fee=fee,
            )
        if "resting" in st:
            oid = str(st["resting"].get("oid", ""))
            return OrderResult(cloid=cloid, exchange_oid=oid, status="OPEN")
        return OrderResult(cloid=cloid, status="FAILED", error_message=f"Unknown status: {st}")

    async def place_market_order(
        self,
        symbol: str,
        is_buy: bool,
        size: float,
        reduce_only: bool,
        slippage_pct: float,
        cloid: str,
    ) -> OrderResult:
        await asyncio.to_thread(self._ensure_clients)
        if self._exchange is None:
            return OrderResult(cloid=cloid, status="FAILED", error_message="未配置 HL_API_SECRET_KEY，无法下单")
        sym = symbol.upper()
        meta_map = await self.get_coins_meta()
        meta = meta_map.get(sym, CoinMeta(symbol=sym, sz_decimals=2, max_leverage=20))
        mids = await self.get_all_mids()
        mid = mids.get(sym)
        if not mid or mid <= 0:
            return OrderResult(cloid=cloid, status="FAILED", error_message=f"无法获取 {sym} 市价")

        sz = round_size_hl(size, meta.sz_decimals)
        if sz <= 0:
            return OrderResult(cloid=cloid, status="FAILED", error_message="下单数量过小，截断后为 0")

        # Use real top-of-book (best_ask for BUY / best_bid for SELL) for accurate IOC pricing
        base_px = mid
        try:
            book = await asyncio.to_thread(self._info.l2_snapshot, sym)
            levels = book.get("levels", [[], []]) if isinstance(book, dict) else [[], []]
            best_bid = float(levels[0][0]["px"]) if levels and levels[0] else None
            best_ask = float(levels[1][0]["px"]) if len(levels) > 1 and levels[1] else None
            if is_buy and best_ask and best_ask > 0:
                spread_from_mid = (best_ask - mid) / mid
                if self.mode == "TESTNET" or spread_from_mid <= max(slippage_pct / 100.0, 0.02):
                    base_px = best_ask
            elif (not is_buy) and best_bid and best_bid > 0:
                spread_from_mid = (mid - best_bid) / mid
                if self.mode == "TESTNET" or spread_from_mid <= max(slippage_pct / 100.0, 0.02):
                    base_px = best_bid
        except Exception as exc:
            logger.debug("l2_snapshot fallback to mid for %s: %s", sym, exc)

        eff_slip = max(slippage_pct, 1.5) / 100.0 if self.mode == "TESTNET" else (slippage_pct / 100.0)
        limit_px = round_price_hl(base_px * (1.0 + eff_slip) if is_buy else base_px * (1.0 - eff_slip), meta.sz_decimals)
        hl_cloid = Cloid.from_str(cloid)
        order_type = {"limit": {"tif": "Ioc"}}

        res = await asyncio.to_thread(
            self._exchange.order,
            sym,
            is_buy,
            sz,
            limit_px,
            order_type,
            reduce_only,
            hl_cloid,
        )
        return self._parse_order_response(cloid, res, is_maker=False)

    async def get_best_bid_ask(self, symbol: str) -> tuple[float | None, float | None]:
        sym = symbol.upper()
        await asyncio.to_thread(self._ensure_clients)
        try:
            book = await asyncio.to_thread(self._info.l2_snapshot, sym)
            levels = book.get("levels", [[], []]) if isinstance(book, dict) else [[], []]
            best_bid = float(levels[0][0]["px"]) if levels and levels[0] else None
            best_ask = float(levels[1][0]["px"]) if len(levels) > 1 and levels[1] else None
            if best_bid and best_ask:
                return best_bid, best_ask
        except Exception as exc:
            logger.debug("get_best_bid_ask l2_snapshot fallback for %s: %s", sym, exc)
        mid = await self.get_mid_price(sym)
        return mid, mid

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
        await asyncio.to_thread(self._ensure_clients)
        if self._exchange is None:
            return OrderResult(cloid=cloid, status="FAILED", error_message="未配置 HL_API_SECRET_KEY，无法下单")
        sym = symbol.upper()
        meta_map = await self.get_coins_meta()
        meta = meta_map.get(sym, CoinMeta(symbol=sym, sz_decimals=2, max_leverage=20))
        sz = round_size_hl(size, meta.sz_decimals)
        lpx = round_price_hl(limit_price, meta.sz_decimals)
        if sz <= 0:
            return OrderResult(cloid=cloid, status="FAILED", error_message="下单数量过小，截断后为 0")

        hl_cloid = Cloid.from_str(cloid)
        order_type = {"limit": {"tif": "Alo" if post_only else "Gtc"}}
        res = await asyncio.to_thread(
            self._exchange.order,
            sym,
            is_buy,
            sz,
            lpx,
            order_type,
            reduce_only,
            hl_cloid,
        )
        parsed = self._parse_order_response(cloid, res, is_maker=True)
        # If Post-Only (ALO) would have immediately crossed the book, treat as soft CANCELED so chase requotes cleanly
        if post_only and parsed.status == "FAILED" and parsed.error_message:
            low = parsed.error_message.lower()
            if "post only" in low or "immediately match" in low or "alo" in low:
                return OrderResult(cloid=cloid, status="CANCELED", error_message="ALO_WOULD_CROSS")
        return parsed

    async def check_order_status(
        self, symbol: str, cloid: str, exchange_oid: str | None = None
    ) -> OrderResult:
        await asyncio.to_thread(self._ensure_clients)
        if not self.account_address:
            return OrderResult(cloid=cloid, status="FAILED", error_message="未配置主钱包地址")
        hl_cloid = Cloid.from_str(cloid)
        res = await asyncio.to_thread(self._info.query_order_by_cloid, self.account_address, hl_cloid)
        # Fallback to query_order_by_oid when cloid lookup hasn't indexed yet or returns unknownOid
        if (not isinstance(res, dict) or res.get("status") != "order") and exchange_oid and str(exchange_oid).isdigit():
            try:
                res = await asyncio.to_thread(self._info.query_order_by_oid, self.account_address, int(exchange_oid))
            except Exception:
                pass
        if not isinstance(res, dict) or res.get("status") != "order":
            # Double-check live open_orders before ever concluding CANCELED (prevents orphaned orders locking margin!)
            try:
                open_orders = await asyncio.to_thread(self._info.open_orders, self.account_address)
                for oo in (open_orders or []):
                    if (
                        str(oo.get("cloid", "")).lower() == cloid.lower()
                        or (exchange_oid and str(oo.get("oid", "")) == str(exchange_oid))
                    ):
                        return OrderResult(cloid=cloid, exchange_oid=str(oo.get("oid", exchange_oid or "")), status="OPEN")
            except Exception:
                pass
            return OrderResult(cloid=cloid, exchange_oid=exchange_oid, status="CANCELED")
        order_wrap = res.get("order", {})
        status_str = str(order_wrap.get("status", "")).lower()
        order_obj = order_wrap.get("order", {})
        oid = str(order_obj.get("oid", exchange_oid or ""))
        orig_sz = float(order_obj.get("origSz", 0.0))
        rem_sz = float(order_obj.get("sz", 0.0))
        filled_sz = max(0.0, orig_sz - rem_sz)
        limit_px = float(order_obj.get("limitPx", 0.0))

        if status_str == "filled":
            fee = filled_sz * limit_px * DEFAULT_MAKER_FEE_RATE
            return OrderResult(
                cloid=cloid,
                exchange_oid=oid,
                status="FILLED",
                filled_size=filled_sz if filled_sz > 0 else orig_sz,
                avg_fill_price=limit_px,
                fee=fee,
            )
        if status_str == "open":
            return OrderResult(cloid=cloid, exchange_oid=oid, status="OPEN", filled_size=filled_sz)
        return OrderResult(cloid=cloid, exchange_oid=oid, status="CANCELED", filled_size=filled_sz)

    async def cancel_order(
        self, symbol: str, cloid: str, exchange_oid: str | None = None
    ) -> bool:
        await asyncio.to_thread(self._ensure_clients)
        if self._exchange is None:
            return False
        hl_cloid = Cloid.from_str(cloid)
        res = await asyncio.to_thread(self._exchange.cancel_by_cloid, symbol.upper(), hl_cloid)
        return isinstance(res, dict) and res.get("status") == "ok"

    async def test_connection(self) -> dict:
        try:
            await asyncio.to_thread(self._ensure_clients)
            meta = await self.get_coins_meta()
            mids = await self.get_all_mids()
            acct = await self.get_account_state(force=True) if self.account_address else None
            ws_st = self.get_feed_status()
            mode_cn = {
                "UNIFIED": "统一账户",
                "PORTFOLIO_MARGIN": "组合保证金",
                "STANDARD": "标准合约账户",
            }.get(acct.account_mode if acct else "", "")
            mode_suffix = f" · {mode_cn}" if mode_cn else ""
            return {
                "ok": True,
                "mode": self.mode,
                "account_address": self.account_address,
                "account_mode": acct.account_mode if acct else None,
                "signer_ready": self._exchange is not None,
                "ws_connected": ws_st.get("ws_connected", False),
                "ws_msg_count": ws_st.get("ws_msg_count", 0),
                "coins_loaded": len(meta),
                "hype_price": mids.get("HYPE"),
                "equity": round(acct.equity, 2) if acct else None,
                "available_balance": round(acct.available_balance, 2) if acct else None,
                "message": f"Hyperliquid {self.mode} 连接成功（{'WS实时流' if ws_st.get('ws_connected') else 'REST'}{mode_suffix}）",
            }
        except Exception as exc:
            return {
                "ok": False,
                "mode": self.mode,
                "message": f"连接失败: {exc}",
            }
