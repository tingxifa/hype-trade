from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session, sessionmaker

from app.auth import decrypt_secret, encrypt_secret, ensure_default_admin, mask_secret
from app.config import settings as env_settings
from app.engine.calculator import (
    calc_est_liquidation_price,
    calc_favorable_price_change_pct,
    calc_limit_offset_price,
    calc_net_roe_pct,
    calc_next_roll_price,
    calc_stop_loss_price,
    calc_trailing_stop_price,
    calc_unrealized_pnl,
    evaluate_candle_stabilization,
    evaluate_macro_trend_recovery,
    get_fee_rate,
    round_price_hl,
    round_size_hl,
)
from app.engine.notifier import WebhookNotifier
from app.exchange.base import AccountState, CoinMeta, ExchangeClient, OrderResult, PositionInfo
from app.exchange.hyperliquid_client import HyperliquidExchangeClient
from app.exchange.paper import PaperExchangeClient
from app.models import AccountSnapshot, EventLog, OrderRecord, RollCycle, Strategy, SystemSetting, utcnow
from app.schemas import StrategyLiveMetrics

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = {"OPENING", "HOLDING", "ROLLING_CLOSE", "ROLLING_ADD", "CLOSING", "COOLDOWN", "TREND_WAIT"}


def new_cloid() -> str:
    return "0x" + uuid.uuid4().hex


class TradingEngine:
    """
    Core Async Rolling Trading Engine.
    Drives all active strategies for the current trading_mode using a persistent SQLite state machine.
    """

    def __init__(
        self,
        session_factory: sessionmaker,
        exchange_client: ExchangeClient | None = None,
        fetch_live_prices: bool = True,
        fixed_mode: str | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.fetch_live_prices = fetch_live_prices
        self.notifier = WebhookNotifier()
        self._lock = asyncio.Lock()
        self._running = False
        self._loop_task: asyncio.Task | None = None
        self._snapshot_task: asyncio.Task | None = None
        self._ws_subscribers: set[asyncio.Queue] = set()
        self._mids: dict[str, float] = {}
        self._coins_meta: dict[str, CoinMeta] = {}
        self._last_account_state: AccountState | None = None
        self._closing_reasons: dict[int, str] = {}  # strategy_id -> reason while CLOSING
        self._pending_add_info: dict[int, tuple[float, float]] = {}  # strategy_id -> (add_margin, kept_profit)
        self._reentry_candle_eval: dict[int, dict] = {}  # strategy_id -> latest candle stabilization status
        self._maker_chase_counts: dict[int, int] = {}  # strategy_id -> requote count for MAKER_CHASE
        self._active_db: Session | None = None

        self._fixed_mode: bool = bool(fixed_mode)
        self.trading_mode: str = (fixed_mode or env_settings.trading_mode).upper()
        self.client: ExchangeClient = exchange_client or self._build_client(self.trading_mode)

    @contextmanager
    def _db_scope(self):
        with self.session_factory() as db:
            prev = self._active_db
            self._active_db = db
            try:
                yield db
            finally:
                self._active_db = prev

    # ------------------------------------------------------------------
    # Settings & Lifecycle
    # ------------------------------------------------------------------

    def _get_setting(self, db: Session, key: str, default: str = "") -> str:
        row = db.get(SystemSetting, key)
        return row.value if row else default

    def _set_setting(self, db: Session, key: str, value: str) -> None:
        row = db.get(SystemSetting, key)
        if row:
            row.value = value
        else:
            db.add(SystemSetting(key=key, value=value))

    def _resolve_hl_credentials(self, db: Session, mode: str) -> tuple[str, str]:
        """Resolve (account_address, api_secret_key) for TESTNET or MAINNET. UI DB overrides .env."""
        prefix = "mainnet" if mode.upper() == "MAINNET" else "testnet"
        addr = self._get_setting(db, f"{prefix}_account_address", "").strip()
        enc_key = self._get_setting(db, f"{prefix}_api_secret_key", "").strip()
        secret = decrypt_secret(db, enc_key) if enc_key else ""
        if not addr:
            addr = env_settings.hl_account_address.strip()
        if not secret:
            secret = env_settings.hl_api_secret_key.strip()
        return addr, secret

    def get_all_settings(self) -> dict[str, Any]:
        with self.session_factory() as db:
            mode = self._get_setting(db, "trading_mode", self.trading_mode)
            tn_addr, tn_key = self._resolve_hl_credentials(db, "TESTNET")
            mn_addr, mn_key = self._resolve_hl_credentials(db, "MAINNET")
            cur_addr, cur_key = (mn_addr, mn_key) if mode == "MAINNET" else (tn_addr, tn_key)
            return {
                "trading_mode": mode,
                "paper_initial_balance": float(
                    self._get_setting(db, "paper_initial_balance", str(env_settings.paper_initial_balance))
                ),
                "paper_wallet_balance": float(
                    self._get_setting(db, "paper_wallet_balance", str(env_settings.paper_initial_balance))
                ),
                "testnet_account_address": tn_addr,
                "testnet_api_configured": bool(tn_key),
                "testnet_api_masked": mask_secret(tn_key),
                "mainnet_account_address": mn_addr,
                "mainnet_api_configured": bool(mn_key),
                "mainnet_api_masked": mask_secret(mn_key),
                "hl_account_address": cur_addr,
                "hl_api_configured": bool(cur_key),
                "hl_api_masked": mask_secret(cur_key),
                "webhook_url": self._get_setting(db, "webhook_url", ""),
                "webhook_type": self._get_setting(db, "webhook_type", "GENERIC"),
                "telegram_chat_id": self._get_setting(db, "telegram_chat_id", ""),
                "notify_on_roll": self._get_setting(db, "notify_on_roll", "true") == "true",
                "notify_on_stop_loss": self._get_setting(db, "notify_on_stop_loss", "true") == "true",
                "notify_on_error": self._get_setting(db, "notify_on_error", "true") == "true",
                "poll_interval_ms": int(self._get_setting(db, "poll_interval_ms", "250")),
            }

    async def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with self._lock:
            mode_changed = False
            creds_changed = False
            new_mode = payload.get("trading_mode")
            with self.session_factory() as db:
                if new_mode and new_mode != self.trading_mode:
                    self._set_setting(db, "trading_mode", new_mode)
                    mode_changed = True
                for env_prefix in ("testnet", "mainnet"):
                    addr_k = f"{env_prefix}_account_address"
                    key_k = f"{env_prefix}_api_secret_key"
                    clr_k = f"clear_{env_prefix}_secret"
                    if addr_k in payload and payload[addr_k] is not None:
                        self._set_setting(db, addr_k, payload[addr_k].strip())
                        creds_changed = True
                    if payload.get(clr_k):
                        self._set_setting(db, key_k, "")
                        creds_changed = True
                    elif key_k in payload and payload[key_k] and payload[key_k].strip():
                        self._set_setting(db, key_k, encrypt_secret(db, payload[key_k].strip()))
                        creds_changed = True

                for k in (
                    "paper_initial_balance",
                    "webhook_url",
                    "webhook_type",
                    "telegram_chat_id",
                    "poll_interval_ms",
                ):
                    if k in payload and payload[k] is not None:
                        self._set_setting(db, k, str(payload[k]))
                for b in ("notify_on_roll", "notify_on_stop_loss", "notify_on_error"):
                    if b in payload and payload[b] is not None:
                        self._set_setting(db, b, "true" if payload[b] else "false")
                db.commit()

            if mode_changed and new_mode:
                await self.switch_mode(new_mode)
            elif creds_changed and self.trading_mode in ("TESTNET", "MAINNET"):
                await self.switch_mode(self.trading_mode)
            return self.get_all_settings()

    def _build_client(self, mode: str) -> ExchangeClient:
        m = mode.upper()
        if m == "PAPER":
            return PaperExchangeClient(
                initial_balance=env_settings.paper_initial_balance,
                fetch_live_prices=self.fetch_live_prices,
            )
        with self.session_factory() as db:
            addr, secret = self._resolve_hl_credentials(db, m)
        return HyperliquidExchangeClient(
            mode=m,
            account_address=addr,
            api_secret_key=secret,
        )

    async def switch_mode(self, mode: str) -> None:
        new_mode = mode.upper()
        await self.client.close()
        self.trading_mode = new_mode
        self._last_account_state = None
        self.client = self._build_client(new_mode)
        await self.client.connect()
        self._coins_meta = await self.client.get_coins_meta()
        self._mids = await self.client.get_all_mids()
        await self._reconcile_on_startup()
        await self.record_snapshot()
        self._log_event(None, "INFO", "MODE_SWITCH", f"交易运行环境已切换为 {new_mode}")

    async def reset_paper_account(self, balance: float) -> dict[str, Any]:
        async with self._lock:
            if not isinstance(self.client, PaperExchangeClient):
                raise ValueError("仅本地模拟盘 (PAPER) 模式支持重置资金")
            with self.session_factory() as db:
                # Stop any running paper strategies
                running = db.scalars(
                    select(Strategy).where(
                        Strategy.trading_mode == "PAPER", Strategy.status.in_(ACTIVE_STATUSES)
                    )
                ).all()
                for st in running:
                    st.status = "STOPPED"
                    st.position_size = 0.0
                    st.entry_price = None
                    st.active_order_cloid = None
                self._set_setting(db, "paper_initial_balance", str(balance))
                self._set_setting(db, "paper_wallet_balance", str(balance))
                self._set_setting(db, "paper_realized_pnl", "0.0")
                self._set_setting(db, "paper_positions_margin", "{}")
                db.commit()
            self.client.reset_account(balance)
            self._log_event(None, "INFO", "PAPER_RESET", f"模拟盘资金已重置为 ${balance:.2f} USDC")
            return await self.get_dashboard_summary()

    async def start(self) -> None:
        if self._running:
            return
        with self.session_factory() as db:
            ensure_default_admin(db)
            if not self._fixed_mode:
                saved_mode = self._get_setting(db, "trading_mode", "")
                if saved_mode and saved_mode in ("PAPER", "TESTNET", "MAINNET") and saved_mode != self.trading_mode:
                    self.trading_mode = saved_mode
                    self.client = self._build_client(saved_mode)
            if not self._get_setting(db, "trading_mode", ""):
                init_bal = (
                    self.client.initial_balance
                    if isinstance(self.client, PaperExchangeClient)
                    else env_settings.paper_initial_balance
                )
                self._set_setting(db, "trading_mode", self.trading_mode)
                self._set_setting(db, "paper_initial_balance", str(init_bal))
                self._set_setting(db, "paper_wallet_balance", str(init_bal))
                self._set_setting(db, "paper_realized_pnl", "0.0")
                self._set_setting(db, "paper_positions_margin", "{}")
                db.commit()

        await self.client.connect()
        self._coins_meta = await self.client.get_coins_meta()
        self._mids = await self.client.get_all_mids()
        await self._reconcile_on_startup()
        await self.record_snapshot()

        self._running = True
        self._loop_task = asyncio.create_task(self._main_loop(), name="trading-engine-loop")
        self._snapshot_task = asyncio.create_task(self._snapshot_loop(), name="account-snapshot-loop")
        self._log_event(None, "INFO", "ENGINE_START", f"自动滚仓交易引擎已启动 [{self.trading_mode}]")

    async def stop(self) -> None:
        self._running = False
        for task in (self._loop_task, self._snapshot_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._loop_task = None
        self._snapshot_task = None
        await self.client.close()

    async def _reconcile_on_startup(self) -> None:
        with self._db_scope() as db:
            holding = db.scalars(
                select(Strategy).where(
                    Strategy.trading_mode == self.trading_mode,
                    Strategy.position_size > 0,
                )
            ).all()

            if isinstance(self.client, PaperExchangeClient):
                init_bal = float(
                    self._get_setting(db, "paper_initial_balance", str(self.client.initial_balance))
                )
                self.client.initial_balance = init_bal
                saved_margins_raw = self._get_setting(db, "paper_positions_margin", "")
                saved_realized_raw = self._get_setting(db, "paper_realized_pnl", "")

                if saved_margins_raw and saved_realized_raw != "":
                    # Exact conserved paper ledger already initialized
                    saved_wallet = float(self._get_setting(db, "paper_wallet_balance", str(init_bal)))
                    saved_realized = float(saved_realized_raw)
                    try:
                        margins_map = json.loads(saved_margins_raw)
                    except Exception:
                        margins_map = {}
                    positions = [
                        PositionInfo(
                            symbol=st.symbol,
                            side=st.side,
                            size=st.position_size,
                            entry_price=st.entry_price or 0.0,
                            margin_used=float(margins_map.get(st.symbol, st.initial_margin)),
                            unrealized_pnl=0.0,
                            leverage=st.leverage,
                            margin_mode=st.margin_mode,
                        )
                        for st in holding
                        if st.entry_price
                    ]
                    self.client.restore_state(saved_wallet, positions, realized_pnl=saved_realized)
                else:
                    # One-time self-healing migration for pre-fix DBs to eliminate phantom ADD_ON margin
                    all_paper_strats = db.scalars(
                        select(Strategy).where(Strategy.trading_mode == "PAPER")
                    ).all()
                    realized_sum = 0.0
                    for s in all_paper_strats:
                        if s.total_realized_pnl == 0 and s.total_fees > 0:
                            realized_sum -= s.total_fees
                        else:
                            realized_sum += s.total_realized_pnl

                    positions = []
                    locked_cash_total = 0.0
                    for st in holding:
                        if not st.entry_price:
                            continue
                        if st.roll_mode == "ADD_ON":
                            st_real = st.total_realized_pnl if (st.total_realized_pnl != 0 or st.total_fees == 0) else -st.total_fees
                            real_margin = max(0.0, st.initial_margin + st_real - st.locked_profit)
                        else:
                            real_margin = max(0.0, st.current_margin)
                        locked_cash_total += real_margin
                        positions.append(
                            PositionInfo(
                                symbol=st.symbol,
                                side=st.side,
                                size=st.position_size,
                                entry_price=st.entry_price,
                                margin_used=real_margin,
                                unrealized_pnl=0.0,
                                leverage=st.leverage,
                                margin_mode=st.margin_mode,
                            )
                        )
                    reconciled_wallet = max(0.0, init_bal + realized_sum - locked_cash_total)
                    self.client.restore_state(reconciled_wallet, positions, realized_pnl=realized_sum)
                    self._persist_paper_balance(db)
                    db.commit()
            else:
                # Reconcile live positions
                try:
                    acct = await self.client.get_account_state()
                    for st in holding:
                        live_pos = acct.positions.get(st.symbol)
                        if not live_pos:
                            self._log_event(
                                st.id,
                                "WARN",
                                "RECONCILE",
                                f"重启对账：交易所无 {st.symbol} 持仓，但本地状态为 {st.status}，已暂停该策略请人工核对",
                            )
                            st.status = "PAUSED"
                            st.last_error = "重启对账发现交易所无对应持仓"
                        else:
                            st.position_size = live_pos.size
                            st.entry_price = live_pos.entry_price
                    db.commit()
                except Exception as exc:
                    self._log_event(None, "WARN", "RECONCILE", f"启动对账失败: {exc}")

    def _persist_paper_balance(self, db: Session) -> None:
        if isinstance(self.client, PaperExchangeClient):
            self._set_setting(db, "paper_wallet_balance", str(round(self.client.wallet_balance, 6)))
            self._set_setting(db, "paper_realized_pnl", str(round(self.client.realized_pnl, 6)))
            self._set_setting(db, "paper_positions_margin", json.dumps(self.client.export_positions_margin()))

    # ------------------------------------------------------------------
    # Logging & Notifications
    # ------------------------------------------------------------------

    def _log_event(
        self,
        strategy_id: int | None,
        level: str,
        event_type: str,
        message: str,
        db: Session | None = None,
    ) -> None:
        try:
            target_db = db or self._active_db
            entry = EventLog(
                trading_mode=self.trading_mode,
                strategy_id=strategy_id,
                level=level,
                event_type=event_type,
                message=message,
            )
            if target_db is not None:
                target_db.add(entry)
                return
            with self.session_factory() as new_db:
                new_db.add(entry)
                new_db.commit()
        except Exception as exc:
            logger.error("Failed writing event log: %s", exc)

    async def _notify(self, category: str, title: str, message: str) -> None:
        cfg = self.get_all_settings()
        if not cfg.get("webhook_url"):
            return
        if category == "ROLL" and not cfg.get("notify_on_roll"):
            return
        if category == "STOP_LOSS" and not cfg.get("notify_on_stop_loss"):
            return
        if category == "ERROR" and not cfg.get("notify_on_error"):
            return
        asyncio.create_task(
            self.notifier.send(
                webhook_url=cfg["webhook_url"],
                webhook_type=cfg["webhook_type"],
                title=title,
                content=message,
                telegram_chat_id=cfg.get("telegram_chat_id", ""),
            )
        )

    # ------------------------------------------------------------------
    # WebSocket Live Broadcast
    # ------------------------------------------------------------------

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=10)
        self._ws_subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._ws_subscribers.discard(q)

    async def _broadcast_live(self) -> None:
        if not self._ws_subscribers:
            return
        try:
            payload = await self.build_live_payload()
            for q in list(self._ws_subscribers):
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass
        except Exception as exc:
            logger.debug("Live broadcast error: %s", exc)

    # ------------------------------------------------------------------
    # Background Loops
    # ------------------------------------------------------------------

    async def _main_loop(self) -> None:
        while self._running:
            t0 = time.monotonic()
            try:
                await self.tick()
                await self._broadcast_live()
            except Exception as exc:
                logger.exception("Engine tick error: %s", exc)
            cfg = self.get_all_settings()
            interval = max(0.1, cfg.get("poll_interval_ms", 250) / 1000.0)
            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0.05, interval - elapsed))

    async def _snapshot_loop(self) -> None:
        while self._running:
            await asyncio.sleep(60)
            try:
                await self.record_snapshot()
            except Exception as exc:
                logger.debug("Snapshot loop error: %s", exc)

    async def record_snapshot(self) -> None:
        try:
            acct = await self.client.get_account_state()
            self._last_account_state = acct
            with self.session_factory() as db:
                strats = db.scalars(
                    select(Strategy).where(Strategy.trading_mode == self.trading_mode)
                ).all()
                realized = sum(s.total_realized_pnl for s in strats)
                fees = sum(s.total_fees for s in strats)
                active_cnt = sum(1 for s in strats if s.status in ACTIVE_STATUSES)
                db.add(
                    AccountSnapshot(
                        trading_mode=self.trading_mode,
                        account_equity=acct.equity,
                        available_balance=acct.available_balance,
                        unrealized_pnl=acct.unrealized_pnl,
                        realized_pnl_total=realized,
                        total_fees=fees,
                        active_strategies=active_cnt,
                    )
                )
                db.commit()
        except Exception as exc:
            logger.debug("record_snapshot error: %s", exc)

    # ------------------------------------------------------------------
    # Strategy Commands (Start / Pause / Manual Close / Manual Roll / Kill Switch)
    # ------------------------------------------------------------------

    async def start_strategy(self, strategy_id: int) -> Strategy:
        async with self._lock:
            with self._db_scope() as db:
                st = db.get(Strategy, strategy_id)
                if not st:
                    raise ValueError("策略不存在")
                if st.trading_mode != self.trading_mode:
                    raise ValueError(f"该策略属于 {st.trading_mode} 环境，当前运行环境为 {self.trading_mode}")

                # Prevent two active strategies on the same coin (Hyperliquid nets same-coin positions)
                conflict = db.scalar(
                    select(Strategy).where(
                        Strategy.id != st.id,
                        Strategy.symbol == st.symbol,
                        Strategy.trading_mode == self.trading_mode,
                        Strategy.status.in_(ACTIVE_STATUSES),
                    )
                )
                if conflict:
                    raise ValueError(
                        f"币种 {st.symbol} 已有活跃策略「{conflict.name}」，Hyperliquid 同币种不支持同时运行多个策略"
                    )

                # Validate leverage against coin max_leverage
                meta = (await self.client.get_coins_meta()).get(st.symbol)
                if meta and st.leverage > meta.max_leverage:
                    raise ValueError(f"{st.symbol} 最大允许杠杆为 {meta.max_leverage}x，当前设置了 {st.leverage}x")

                st.last_error = None
                st.stop_reason = None
                st.cooldown_until = None
                st.reentry_extreme_price = None
                self._reentry_candle_eval.pop(st.id, None)
                if st.position_size > 0 and st.entry_price:
                    st.status = "HOLDING"
                    self._log_event(st.id, "INFO", "STRATEGY_RESUME", f"策略「{st.name}」恢复持仓监控")
                else:
                    if st.status in ("IDLE", "STOPPED", "ERROR"):
                        if st.current_margin <= 0 or st.status == "IDLE":
                            st.current_margin = st.initial_margin
                        if st.peak_equity <= 0:
                            st.peak_equity = st.current_margin + st.locked_profit
                        st.strategy_peak_price = None
                        st.consecutive_losses = 0
                        st.last_stop_price = None
                    elif st.status == "PAUSED":
                        st.consecutive_losses = 0
                    st.status = "OPENING"
                    st.active_order_cloid = None
                    self._log_event(
                        st.id,
                        "INFO",
                        "STRATEGY_START",
                        f"策略「{st.name}」启动 [{st.symbol} {st.side} {st.leverage}x 本金 ${st.current_margin:.2f}]",
                    )
                db.commit()
                db.refresh(st)

        # Run an immediate tick so user gets instant feedback
        await self.tick()
        with self.session_factory() as db:
            return db.get(Strategy, strategy_id)  # type: ignore

    async def pause_strategy(self, strategy_id: int) -> Strategy:
        async with self._lock:
            with self._db_scope() as db:
                st = db.get(Strategy, strategy_id)
                if not st:
                    raise ValueError("策略不存在")
                if st.active_order_cloid:
                    await self._cancel_active_order(db, st)
                st.status = "PAUSED"
                st.stop_reason = "手动暂停策略"
                db.commit()
                db.refresh(st)
                self._log_event(st.id, "INFO", "STRATEGY_PAUSE", f"策略「{st.name}」已暂停")
                return st

    async def manual_close_strategy(self, strategy_id: int) -> Strategy:
        async with self._lock:
            with self._db_scope() as db:
                st = db.get(Strategy, strategy_id)
                if not st:
                    raise ValueError("策略不存在")
                if st.active_order_cloid:
                    await self._cancel_active_order(db, st)
                if st.position_size <= 0:
                    st.status = "STOPPED"
                    st.stop_reason = "手动停止（空仓）"
                    db.commit()
                    db.refresh(st)
                    return st
                self._closing_reasons[st.id] = "MANUAL_CLOSE"
                st.status = "CLOSING"
                db.commit()
                await self._handle_closing(db, st, force_market=True)
                self._persist_paper_balance(db)
                db.commit()
                db.refresh(st)
                return st

    async def manual_roll_strategy(self, strategy_id: int) -> Strategy:
        async with self._lock:
            with self._db_scope() as db:
                st = db.get(Strategy, strategy_id)
                if not st:
                    raise ValueError("策略不存在")
                if st.status != "HOLDING" or st.position_size <= 0:
                    raise ValueError("仅持仓监控中的策略可以手动触发滚仓")
                mids = await self.client.get_all_mids()
                price = mids.get(st.symbol)
                if not price:
                    raise ValueError(f"无法获取 {st.symbol} 当前行情")
                self._log_event(st.id, "INFO", "MANUAL_ROLL", f"用户手动触发滚仓 @ ${price:.4f}")
                await self._initiate_roll(db, st, price)
                self._persist_paper_balance(db)
                db.commit()
                db.refresh(st)
                return st

    async def force_reopen_strategy(self, strategy_id: int) -> Strategy:
        """Manually skip stabilization wait in COOLDOWN and immediately reopen."""
        async with self._lock:
            with self._db_scope() as db:
                st = db.get(Strategy, strategy_id)
                if not st:
                    raise ValueError("策略不存在")
                if st.status not in ("COOLDOWN", "TREND_WAIT"):
                    raise ValueError("仅处于企稳观察中或大周期休眠中的策略可立即重开")
                if st.current_margin * st.leverage < 10.0:
                    raise ValueError(f"剩余本金 ${st.current_margin:.2f} × {st.leverage}x 低于最低下单额 $10")
                prev_status = st.status
                st.cooldown_until = None
                st.reentry_extreme_price = None
                st.stop_reason = None
                if prev_status == "TREND_WAIT":
                    st.strategy_peak_price = None
                    st.consecutive_losses = 0
                self._reentry_candle_eval.pop(st.id, None)
                st.status = "OPENING"
                self._log_event(st.id, "INFO", "MANUAL_REOPEN", f"管理员跳过观察等待({prev_status})，手动触发重开（本金 ${st.current_margin:.2f}）")
                db.commit()
        await self.tick()
        with self.session_factory() as db:
            return db.get(Strategy, strategy_id)  # type: ignore

    async def emergency_stop_all(self) -> dict[str, Any]:
        closed = 0
        canceled = 0
        async with self._lock:
            with self._db_scope() as db:
                strats = db.scalars(
                    select(Strategy).where(
                        Strategy.trading_mode == self.trading_mode,
                        Strategy.status.in_(ACTIVE_STATUSES | {"PAUSED"}),
                    )
                ).all()
                for st in strats:
                    if st.active_order_cloid:
                        if await self._cancel_active_order(db, st):
                            canceled += 1
                    if st.position_size > 0:
                        self._closing_reasons[st.id] = "EMERGENCY_STOP"
                        st.status = "CLOSING"
                        await self._handle_closing(db, st, force_market=True)
                        closed += 1
                    else:
                        st.status = "STOPPED"
                        st.stop_reason = "触发一键急停停止"
                self._persist_paper_balance(db)
                db.commit()
        self._log_event(None, "WARN", "EMERGENCY_STOP", f"触发一键急停：平仓 {closed} 个策略，撤单 {canceled} 笔")
        await self._notify("STOP_LOSS", "一键紧急全平已触发", f"环境: {self.trading_mode}\n已平仓策略: {closed}\n已撤挂单: {canceled}")
        return {"closed_strategies": closed, "canceled_orders": canceled}

    # ------------------------------------------------------------------
    # Single Engine Tick (State Machine Driver)
    # ------------------------------------------------------------------

    async def tick(self) -> None:
        async with self._lock:
            self._mids = await self.client.get_all_mids()
            if not self._coins_meta:
                self._coins_meta = await self.client.get_coins_meta()

            with self._db_scope() as db:
                active = db.scalars(
                    select(Strategy).where(
                        Strategy.trading_mode == self.trading_mode,
                        Strategy.status.in_(ACTIVE_STATUSES),
                    )
                ).all()

                # Ensure real-time WS BBO stream covers every active strategy symbol
                ws_feed = getattr(self.client, "_ws_feed", None)
                if ws_feed is not None and active:
                    await ws_feed.ensure_bbo_symbols([s.symbol for s in active])

                for st in active:
                    try:
                        await self._process_strategy(db, st)
                    except Exception as exc:
                        logger.exception("Error processing strategy %s: %s", st.id, exc)
                        st.status = "ERROR"
                        st.last_error = str(exc)
                        self._log_event(st.id, "ERROR", "STRATEGY_ERROR", f"策略异常暂停: {exc}")
                        await self._notify("ERROR", f"策略「{st.name}」运行异常", f"{st.symbol}: {exc}")
                self._persist_paper_balance(db)
                db.commit()

            try:
                self._last_account_state = await self.client.get_account_state()
            except Exception as exc:
                logger.debug("Refresh account state error: %s", exc)

    async def _process_strategy(self, db: Session, st: Strategy) -> None:
        price = self._mids.get(st.symbol)
        if not price or price <= 0:
            return

        # Track lifetime favorable extreme price for major trend reversal protection
        if st.status in ("OPENING", "HOLDING", "COOLDOWN"):
            if st.strategy_peak_price is None:
                st.strategy_peak_price = price
            elif st.side == "LONG" and price > st.strategy_peak_price:
                st.strategy_peak_price = price
            elif st.side == "SHORT" and price < st.strategy_peak_price:
                st.strategy_peak_price = price

            # Major trend reversal stop (e.g., -20% from strategy peak -> close & permanently STOP)
            if st.reversal_stop_pct > 0 and st.strategy_peak_price:
                reversal_move = -calc_favorable_price_change_pct(st.side, st.strategy_peak_price, price)
                if reversal_move >= st.reversal_stop_pct:
                    msg = (
                        f"触发行情大反转结束策略：从极值 ${st.strategy_peak_price:.4f} 反向波动 "
                        f"{reversal_move:.2f}% >= {st.reversal_stop_pct:.2f}% (现价 ${price:.4f})"
                    )
                    self._log_event(st.id, "WARN", "REVERSAL_STOP", msg)
                    if st.active_order_cloid:
                        await self._cancel_active_order(db, st)
                    if st.position_size > 0:
                        self._closing_reasons[st.id] = "REVERSAL_STOP"
                        st.status = "CLOSING"
                        await self._handle_closing(db, st, force_market=True)
                    else:
                        st.cooldown_until = None
                        if st.on_reversal == "TREND_WAIT" and st.current_margin * st.leverage >= 10.0:
                            st.status = "TREND_WAIT"
                            st.last_stop_price = price
                            st.reentry_extreme_price = price
                            st.stop_reason = f"行情大反转 {reversal_move:.2f}%，进入 {st.trend_recovery_interval} 大周期休眠等待趋势恢复"
                            await self._notify("STOP_LOSS", f"策略「{st.name}」触发大反转进入大周期休眠", msg)
                        else:
                            st.status = "STOPPED"
                            st.stop_reason = f"行情大反转 {reversal_move:.2f}%（极值 ${st.strategy_peak_price:.4f} → 现价 ${price:.4f}）自动结束"
                            await self._notify("STOP_LOSS", f"策略「{st.name}」触发行情大反转自动结束", msg)
                    return

        if st.status == "TREND_WAIT":
            await self._handle_trend_wait(db, st, price)
            return

        if st.status == "COOLDOWN":
            await self._handle_waiting_reentry(db, st, price)
            return

        if st.status == "OPENING":
            await self._handle_opening(db, st, price)
        elif st.status == "HOLDING":
            await self._handle_holding(db, st, price)
        elif st.status == "ROLLING_CLOSE":
            await self._handle_rolling_close(db, st, price)
        elif st.status == "ROLLING_ADD":
            await self._handle_rolling_add(db, st, price)
        elif st.status == "CLOSING":
            await self._handle_closing(db, st, force_market=True)

    async def _handle_waiting_reentry(self, db: Session, st: Strategy, price: float) -> None:
        """Smart post-stop-loss stabilization monitor (anti-falling-knife re-entry)."""
        # 1. Always track post-stop extreme price (lowest for LONG, highest for SHORT)
        if st.reentry_extreme_price is None:
            st.reentry_extreme_price = price
        elif st.side == "LONG" and price < st.reentry_extreme_price:
            st.reentry_extreme_price = price
        elif st.side == "SHORT" and price > st.reentry_extreme_price:
            st.reentry_extreme_price = price

        # 2. Fetch & evaluate real Hyperliquid candles if CANDLE or HYBRID mode
        mode = (st.reentry_mode or "REBOUND").upper()
        candle_eval: dict | None = None
        if mode in ("CANDLE", "HYBRID"):
            candles = await self.client.get_candles(st.symbol, st.reentry_candle_interval or "5m", limit=20)
            candle_eval = evaluate_candle_stabilization(
                side=st.side,
                candles=candles,
                current_price=price,
                confirm_candles=st.reentry_confirm_candles or 2,
                require_ema=bool(st.reentry_require_ema),
                interval=st.reentry_candle_interval or "5m",
            )
            self._reentry_candle_eval[st.id] = candle_eval

        # 3. Respect minimum cool-down floor (filters 1-second wick noise)
        now = utcnow()
        cd = st.cooldown_until
        if cd is not None:
            if cd.tzinfo is None:
                cd = cd.replace(tzinfo=timezone.utc)
            if now < cd:
                return

        # 4. Evaluate stabilization signal
        ready = False
        reason_desc = ""
        rebound_pct = calc_favorable_price_change_pct(st.side, st.reentry_extreme_price, price)

        if mode == "TIMER":
            ready = True
            reason_desc = f"定时冷静期结束 ({st.cooldown_sec}s)"
        elif mode == "REBOUND":
            if rebound_pct >= st.reentry_rebound_pct:
                ready = True
                reason_desc = (
                    f"止跌反弹企稳：极值 ${st.reentry_extreme_price:.4f} → 现价 ${price:.4f} "
                    f"(反弹 +{rebound_pct:.2f}% >= +{st.reentry_rebound_pct:.2f}%)"
                )
        elif mode == "BREAKOUT":
            ref_px = st.last_stop_price or st.reentry_extreme_price
            brk_pct = calc_favorable_price_change_pct(st.side, ref_px, price)
            if brk_pct >= st.reentry_rebound_pct:
                ready = True
                reason_desc = (
                    f"假跌破收回确认：止损价 ${ref_px:.4f} → 现价 ${price:.4f} "
                    f"(收回 +{brk_pct:.2f}% >= +{st.reentry_rebound_pct:.2f}%)"
                )
        elif mode == "CANDLE":
            if candle_eval and candle_eval.get("ready"):
                ready = True
                reason_desc = f"K线企稳确认 ({candle_eval.get('summary')})"
        elif mode == "HYBRID":
            if rebound_pct >= st.reentry_rebound_pct and candle_eval and candle_eval.get("ready"):
                ready = True
                reason_desc = (
                    f"双重企稳确认：极值反弹 +{rebound_pct:.2f}% 且 {candle_eval.get('summary')}"
                )

        if not ready:
            return

        if st.current_margin * st.leverage < 10.0:
            st.status = "STOPPED"
            st.cooldown_until = None
            st.stop_reason = f"剩余本金 ${st.current_margin:.2f} × {st.leverage}x 低于最低下单额($10)自动停止"
            self._log_event(st.id, "WARN", "REENTRY_ABORT", "企稳信号已出现但剩余本金不足最低下单额($10)，策略停止")
            return

        st.cooldown_until = None
        st.reentry_extreme_price = None
        self._reentry_candle_eval.pop(st.id, None)
        st.status = "OPENING"
        self._log_event(
            st.id,
            "INFO",
            "REENTRY_TRIGGERED",
            f"企稳重开触发 [{mode}]：{reason_desc} | 本金 ${st.current_margin:.2f}",
        )
        await self._handle_opening(db, st, price)

    async def _handle_trend_wait(self, db: Session, st: Strategy, price: float) -> None:
        """
        System auto-protection hibernation (TREND_WAIT) for:
        1) Consecutive-loss circuit breaker: 15m mandatory cooldown + dual-track auto-wake
           (Track A: 15m EMA7>EMA20 + rebound >= 2.0% | Track B: reclaim last_stop_price +1.5% & favorable 15m candle).
        2) Macro reversal (-20% etc.): 1h/4h EMA7/EMA20 alignment + minimum rebound.
        Manual PAUSED / STOPPED strategies never enter TREND_WAIT and never auto-wake.
        """
        if st.reentry_extreme_price is None:
            st.reentry_extreme_price = price
        elif st.side == "LONG" and price < st.reentry_extreme_price:
            st.reentry_extreme_price = price
        elif st.side == "SHORT" and price > st.reentry_extreme_price:
            st.reentry_extreme_price = price

        is_loss_breaker_wait = (
            (st.max_consecutive_losses > 0 and st.consecutive_losses >= st.max_consecutive_losses)
            or ("熔断" in (st.stop_reason or ""))
        )

        # Respect mandatory cooldown window (e.g., 15m after consecutive-loss circuit breaker)
        if st.cooldown_until is not None:
            cd = st.cooldown_until if st.cooldown_until.tzinfo else st.cooldown_until.replace(tzinfo=timezone.utc)
            now = utcnow()
            if now < cd:
                rem = int((cd - now).total_seconds())
                reb = calc_favorable_price_change_pct(st.side, st.reentry_extreme_price, price)
                self._reentry_candle_eval[st.id] = {
                    "ready": False,
                    "is_loss_breaker": is_loss_breaker_wait,
                    "cooldown_remaining_sec": rem,
                    "rebound_pct": round(reb, 2),
                    "progress_pct": round(max(0.0, min(100.0, (900 - rem) / 900.0 * 100.0)), 1),
                    "summary": f"熔断强制冷静中，剩余 {rem // 60}分{rem % 60:02d}秒 · 实时跟踪极值 ${st.reentry_extreme_price:.5f}",
                }
                return

        if is_loss_breaker_wait:
            candles = await self.client.get_candles(st.symbol, "15m", limit=30)
            ev = evaluate_macro_trend_recovery(
                side=st.side,
                candles=candles,
                current_price=price,
                extreme_price=st.reentry_extreme_price,
                min_rebound_pct=2.0,
                interval="15m",
            )
            track_a_ready = bool(ev.get("ready"))

            stop_px = st.last_stop_price or st.reentry_extreme_price
            reclaim_pct = calc_favorable_price_change_pct(st.side, stop_px, price)
            last_candle_ok = bool(candles) and (
                (candles[-1].close > candles[-1].open) if st.side == "LONG" else (candles[-1].close < candles[-1].open)
            )
            track_b_ready = (reclaim_pct >= 1.5) and last_candle_ok

            prog_b = max(0.0, min(100.0, (reclaim_pct / 1.5) * 100.0)) if reclaim_pct > 0 else 0.0
            ev["is_loss_breaker"] = True
            ev["cooldown_remaining_sec"] = 0
            ev["reclaim_pct"] = round(reclaim_pct, 2)
            ev["progress_pct"] = round(max(float(ev.get("progress_pct", 0.0)), prog_b), 1)
            ev["ready"] = track_a_ready or track_b_ready
            if track_b_ready and not track_a_ready:
                ev["summary"] = f"轨道B触发：强势收复止损位 +{reclaim_pct:.2f}% 且 15m 收{'阳' if st.side == 'LONG' else '阴'}"
            else:
                ev["summary"] = (
                    f"{ev.get('summary', '15m 趋势扫描中')} | 收复止损位 {reclaim_pct:+.2f}%/1.5%"
                )
            self._reentry_candle_eval[st.id] = ev

            if not ev["ready"]:
                return

            if st.current_margin * st.leverage < 10.0:
                st.status = "STOPPED"
                st.cooldown_until = None
                st.stop_reason = f"熔断唤醒条件已满足，但剩余本金 ${st.current_margin:.2f} 不足最低下单额($10)自动停止"
                self._log_event(st.id, "WARN", "TREND_WAKE_ABORT", st.stop_reason)
                return

            st.strategy_peak_price = price
            st.consecutive_losses = 0
            st.cooldown_until = None
            st.reentry_extreme_price = None
            st.stop_reason = None
            self._reentry_candle_eval.pop(st.id, None)
            st.status = "OPENING"

            track_desc = "15m 均线趋势恢复" if track_a_ready else f"强势收复止损位 +{reclaim_pct:.2f}%"
            wake_msg = (
                f"连亏熔断自动唤醒（{track_desc}）！{ev.get('summary')} | 连亏已清零 | 重启本金 ${st.current_margin:.2f}"
            )
            self._log_event(st.id, "INFO", "LOSS_BREAKER_WAKE", wake_msg)
            await self._notify("ROLL", f"策略「{st.name}」熔断休眠结束，自动唤醒重启", wake_msg)
            await self._handle_opening(db, st, price)
            return

        interval = st.trend_recovery_interval or "1h"
        candles = await self.client.get_candles(st.symbol, interval, limit=30)
        ev = evaluate_macro_trend_recovery(
            side=st.side,
            candles=candles,
            current_price=price,
            extreme_price=st.reentry_extreme_price,
            min_rebound_pct=st.trend_recovery_rebound_pct or 0.0,
            interval=interval,
        )
        self._reentry_candle_eval[st.id] = ev

        if not ev.get("ready"):
            return

        if st.trend_recovery_reset_margin and st.current_margin > st.initial_margin:
            locked_delta = st.current_margin - st.initial_margin
            st.locked_profit += locked_delta
            st.current_margin = st.initial_margin

        if st.current_margin * st.leverage < 10.0:
            st.status = "STOPPED"
            st.stop_reason = f"大周期趋势已恢复，但剩余本金 ${st.current_margin:.2f} 不足最低下单额($10)自动停止"
            self._log_event(st.id, "WARN", "TREND_WAKE_ABORT", st.stop_reason)
            return

        st.strategy_peak_price = price
        st.consecutive_losses = 0
        st.cooldown_until = None
        st.reentry_extreme_price = None
        st.stop_reason = None
        self._reentry_candle_eval.pop(st.id, None)
        st.status = "OPENING"

        wake_msg = (
            f"大周期趋势恢复自动唤醒！{ev.get('summary')} | "
            f"自休眠极值反弹 +{ev.get('rebound_pct', 0):.2f}% | 重启本金 ${st.current_margin:.2f}"
        )
        self._log_event(st.id, "INFO", "TREND_RECOVERY_WAKE", wake_msg)
        await self._notify("ROLL", f"策略「{st.name}」大周期趋势恢复，自动唤醒重启", wake_msg)
        await self._handle_opening(db, st, price)

    # ------------------------------------------------------------------
    # State Handlers
    # ------------------------------------------------------------------

    def _get_sz_decimals(self, symbol: str) -> int:
        meta = self._coins_meta.get(symbol)
        return meta.sz_decimals if meta else 2

    async def _cancel_active_order(self, db: Session, st: Strategy) -> bool:
        cloid = st.active_order_cloid
        if not cloid:
            return False
        rec = db.scalar(select(OrderRecord).where(OrderRecord.cloid == cloid))
        ok = await self.client.cancel_order(st.symbol, cloid, rec.exchange_oid if rec else None)
        if rec and rec.status in ("PENDING", "OPEN"):
            rec.status = "CANCELED"
        st.active_order_cloid = None
        return ok

    async def _place_order_and_record(
        self,
        db: Session,
        st: Strategy,
        *,
        is_buy: bool,
        size: float,
        reduce_only: bool,
        action: str,
        use_limit: bool,
        limit_price: float | None,
        trigger_price: float,
        cycle_id: int | None = None,
        post_only: bool = False,
    ) -> tuple[OrderRecord, OrderResult]:
        sz_dec = self._get_sz_decimals(st.symbol)
        sz = round_size_hl(size, sz_dec)
        cloid = new_cloid()
        order_side = "BUY" if is_buy else "SELL"
        otype = "LIMIT_ALO" if (use_limit and post_only) else ("LIMIT" if use_limit else "MARKET")

        rec = OrderRecord(
            strategy_id=st.id,
            cycle_id=cycle_id,
            cloid=cloid,
            symbol=st.symbol,
            side=order_side,
            order_type=otype,
            action=action,
            reduce_only=reduce_only,
            limit_price=limit_price if use_limit else None,
            trigger_price=trigger_price,
            size=sz,
            status="PENDING",
            trading_mode=self.trading_mode,
        )
        db.add(rec)
        db.flush()

        if use_limit and limit_price is not None:
            res = await self.client.place_limit_order(
                symbol=st.symbol,
                is_buy=is_buy,
                size=sz,
                limit_price=limit_price,
                reduce_only=reduce_only,
                cloid=cloid,
                post_only=post_only,
            )
        else:
            res = await self.client.place_market_order(
                symbol=st.symbol,
                is_buy=is_buy,
                size=sz,
                reduce_only=reduce_only,
                slippage_pct=st.market_slippage_pct,
                cloid=cloid,
            )

        rec.exchange_oid = res.exchange_oid
        rec.status = res.status
        rec.filled_size = res.filled_size
        rec.avg_fill_price = res.avg_fill_price
        rec.fee = res.fee
        rec.error_message = res.error_message
        return rec, res

    async def _check_pending_order(self, db: Session, st: Strategy) -> tuple[OrderRecord | None, OrderResult | None, bool]:
        """Returns (record, result, timed_out)."""
        cloid = st.active_order_cloid
        if not cloid:
            return None, None, False
        rec = db.scalar(select(OrderRecord).where(OrderRecord.cloid == cloid))
        if not rec:
            st.active_order_cloid = None
            return None, None, False

        res = await self.client.check_order_status(st.symbol, cloid, rec.exchange_oid)
        rec.status = res.status
        rec.filled_size = res.filled_size
        rec.avg_fill_price = res.avg_fill_price
        rec.fee = res.fee
        if res.exchange_oid:
            rec.exchange_oid = res.exchange_oid

        timed_out = False
        timeout_sec = 5 if st.order_type == "MAKER_CHASE" else st.limit_timeout_sec
        if res.status == "OPEN":
            if timeout_sec > 0:
                created = rec.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if (utcnow() - created).total_seconds() >= timeout_sec:
                    timed_out = True
        elif res.status == "CANCELED":
            # Grace period: if order was placed < 3s ago, Hyperliquid info node may not have indexed it yet
            created = rec.created_at
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if (utcnow() - created).total_seconds() < 3.0 and not isinstance(self.client, PaperExchangeClient):
                res = OrderResult(cloid=cloid, exchange_oid=rec.exchange_oid, status="OPEN")
                rec.status = "OPEN"
        return rec, res, timed_out

    async def _clamp_open_margin(self, st: Strategy, *, use_limit: bool, force_refresh: bool = False) -> float:
        """
        Ensure open margin respects real account available_balance with a small fee/slippage buffer
        so tiny funding/fee/rounding drifts never trigger Hyperliquid 'Insufficient margin' errors.
        """
        safety_factor = 0.985 if use_limit else 0.975
        desired = st.current_margin
        acct = None
        if not force_refresh and self._last_account_state is not None:
            acct = self._last_account_state
        if acct is None or force_refresh or desired > acct.available_balance * safety_factor:
            try:
                if isinstance(self.client, HyperliquidExchangeClient):
                    acct = await self.client.get_account_state(force=True)
                else:
                    acct = await self.client.get_account_state()
                self._last_account_state = acct
            except Exception:
                return desired

        max_safe = round(max(0.0, acct.available_balance * safety_factor), 4)
        if max_safe > 0 and desired > max_safe:
            if max_safe * st.leverage >= 10.0:
                self._log_event(
                    st.id,
                    "INFO",
                    "MARGIN_AUTO_CLAMP",
                    f"保证金自动校准：理论本金 ${desired:.2f} > 可用余额 ${acct.available_balance:.2f}，已按留出手续费缓冲后的 ${max_safe:.2f} 下单",
                )
                st.current_margin = max_safe
                return max_safe
            return max_safe
        return desired

    async def _resolve_maker_chase_price(
        self, symbol: str, is_buy: bool, fallback_price: float, sz_dec: int
    ) -> float:
        try:
            bid, ask = await self.client.get_best_bid_ask(symbol)
            px = bid if is_buy else ask
            if px and px > 0:
                return round_price_hl(px, sz_dec)
        except Exception:
            pass
        return round_price_hl(fallback_price, sz_dec)

    def _compute_breakeven_state(self, st: Strategy, sz_dec: int) -> tuple[bool, float | None]:
        """Zero-fee breakeven lock: once round peak ROE reaches breakeven_trigger_roe_pct, lock SL at ref + fee buffer."""
        if (
            not st.breakeven_trigger_roe_pct
            or st.breakeven_trigger_roe_pct <= 0
            or not st.entry_price
            or st.position_size <= 0
            or st.current_margin <= 0
            or not st.peak_price
        ):
            return False, None
        anchor = st.roll_anchor_price or st.entry_price
        ref_px = anchor if st.stop_loss_ref == "ANCHOR" else st.entry_price
        peak_pnl = calc_unrealized_pnl(st.side, ref_px, st.peak_price, st.position_size)
        peak_roe = (peak_pnl / st.current_margin) * 100.0
        if peak_roe < st.breakeven_trigger_roe_pct:
            return False, None
        fee_buf = 0.0012  # ~0.12% price buffer to cover maker/taker fees cleanly
        be_px = round_price_hl(
            ref_px * (1.0 + fee_buf) if st.side == "LONG" else ref_px * (1.0 - fee_buf),
            sz_dec,
        )
        return True, be_px

    async def _try_adopt_live_exchange_position(self, db: Session, st: Strategy) -> bool:
        """
        On live Hyperliquid, before placing a fresh open order (or if order polling missed a fast fill),
        check if the exchange ALREADY holds an open position in the same symbol & side.
        If so, adopt it into HOLDING instead of double-opening or failing with Insufficient margin!
        """
        if isinstance(self.client, PaperExchangeClient):
            return False
        try:
            acct = await self.client.get_account_state(force=True)
            self._last_account_state = acct
        except Exception:
            return False
        pos = acct.positions.get(st.symbol)
        if not pos or pos.size <= 0 or pos.side != st.side:
            return False

        st.position_size = pos.size
        st.entry_price = pos.entry_price
        st.roll_anchor_price = pos.entry_price
        st.peak_price = pos.entry_price
        if st.strategy_peak_price is None:
            st.strategy_peak_price = pos.entry_price
        elif st.side == "LONG" and pos.entry_price > st.strategy_peak_price:
            st.strategy_peak_price = pos.entry_price
        elif st.side == "SHORT" and pos.entry_price < st.strategy_peak_price:
            st.strategy_peak_price = pos.entry_price
        st.active_order_cloid = None
        st.last_error = None
        st.stop_reason = None
        st.status = "HOLDING"
        self._maker_chase_counts.pop(st.id, None)

        open_cycle = db.scalar(
            select(RollCycle)
            .where(RollCycle.strategy_id == st.id, RollCycle.close_reason == "OPEN")
            .order_by(desc(RollCycle.id))
        )
        if not open_cycle:
            db.add(
                RollCycle(
                    strategy_id=st.id,
                    round_no=st.current_roll_count + 1,
                    roll_mode=st.roll_mode,
                    side=st.side,
                    leverage=st.leverage,
                    margin_used=round(st.current_margin, 4),
                    entry_price=pos.entry_price,
                    size=pos.size,
                    fee=0.0,
                    close_reason="OPEN",
                )
            )
        self._log_event(
            st.id,
            "INFO",
            "POSITION_ADOPTED",
            f"检测到 Hyperliquid 已有同向实盘持仓 {pos.size} {st.symbol} @ ${pos.entry_price:.5f}，已自动接管同步为持仓监控（避免重复开仓）",
        )
        return True

    async def _handle_opening(self, db: Session, st: Strategy, price: float) -> None:
        is_buy = st.side == "LONG"
        sz_dec = self._get_sz_decimals(st.symbol)

        if st.active_order_cloid:
            rec, res, timed_out = await self._check_pending_order(db, st)
            if not res:
                return
            if res.status == "FILLED":
                self._maker_chase_counts.pop(st.id, None)
                self._finalize_open_fill(db, st, res)
                return
            if res.status == "OPEN":
                if not timed_out:
                    return
                if st.order_type == "MAKER_CHASE":
                    chase_cnt = self._maker_chase_counts.get(st.id, 0) + 1
                    await self._cancel_active_order(db, st)
                    if chase_cnt <= 3 or st.limit_timeout_action != "FALLBACK_MARKET":
                        self._maker_chase_counts[st.id] = chase_cnt
                        self._log_event(st.id, "INFO", "MAKER_CHASE_REQUOTE", f"开仓 Post-Only 挂单第 {chase_cnt} 次追盘口一档 @ ${price:.4f}")
                        # Fall through to place fresh BBO ALO order
                    else:
                        self._maker_chase_counts.pop(st.id, None)
                        self._log_event(st.id, "WARN", "LIMIT_FALLBACK", "开仓 Post-Only 追单 3 次未成交，自动转市价兜底")
                        notional = st.current_margin * st.leverage
                        sz = notional / price
                        _, mres = await self._place_order_and_record(
                            db, st, is_buy=is_buy, size=sz, reduce_only=False,
                            action="OPEN", use_limit=False, limit_price=None, trigger_price=price,
                        )
                        if mres.status == "FILLED":
                            self._finalize_open_fill(db, st, mres)
                        else:
                            st.status = "ERROR"
                            st.last_error = mres.error_message or "市价兜底开仓失败"
                            self._log_event(st.id, "ERROR", "OPEN_FAILED", st.last_error)
                        return
                else:
                    if st.limit_timeout_action == "WAIT":
                        return
                    await self._cancel_active_order(db, st)
                    if st.limit_timeout_action == "CANCEL_RETRY":
                        self._log_event(st.id, "INFO", "LIMIT_RETRY", f"开仓限价单超时，按最新价 ${price:.4f} 重新挂偏移单")
                        # Fall through to place a fresh limit order
                    else:
                        # FALLBACK_MARKET
                        self._log_event(st.id, "WARN", "LIMIT_FALLBACK", f"开仓限价单超时({st.limit_timeout_sec}s)，自动转市价成交")
                        notional = st.current_margin * st.leverage
                        sz = notional / price
                        _, mres = await self._place_order_and_record(
                            db,
                            st,
                            is_buy=is_buy,
                            size=sz,
                            reduce_only=False,
                            action="OPEN",
                            use_limit=False,
                            limit_price=None,
                            trigger_price=price,
                        )
                        if mres.status == "FILLED":
                            self._finalize_open_fill(db, st, mres)
                        else:
                            st.status = "ERROR"
                            st.last_error = mres.error_message or "市价兜底开仓失败"
                            self._log_event(st.id, "ERROR", "OPEN_FAILED", st.last_error)
                        return
            else:
                st.active_order_cloid = None
                # Before concluding canceled/failed, check if the order actually filled on Hyperliquid!
                if await self._try_adopt_live_exchange_position(db, st):
                    return
                if st.order_type == "MAKER_CHASE" and res.status == "CANCELED":
                    # Soft ALO cancel -> retry on next tick
                    return
                st.status = "ERROR"
                st.last_error = f"开仓挂单异常终止 ({res.status})"
                self._log_event(st.id, "ERROR", "OPEN_FAILED", st.last_error)
                return

        # Before placing a fresh open order, check if Hyperliquid already has a live position for this strategy!
        if await self._try_adopt_live_exchange_position(db, st):
            return

        # Fresh open order
        await self.client.set_leverage(st.symbol, st.leverage, st.margin_mode)
        is_maker_chase = st.order_type == "MAKER_CHASE"
        use_limit = is_maker_chase or (st.order_type == "LIMIT_OFFSET")
        if is_maker_chase:
            limit_px = await self._resolve_maker_chase_price(st.symbol, is_buy, price, sz_dec)
        elif use_limit:
            limit_px = calc_limit_offset_price(price, st.entry_offset_pct, sz_dec)
        else:
            limit_px = None
        ref_px = limit_px if (use_limit and limit_px) else price
        effective_margin = await self._clamp_open_margin(st, use_limit=use_limit)
        notional = effective_margin * st.leverage
        if notional < 10.0:
            st.status = "ERROR"
            st.last_error = f"名义仓位 ${notional:.2f}（可用保证金 ${effective_margin:.2f} × {st.leverage}x）小于最低下单额 $10"
            self._log_event(st.id, "ERROR", "MIN_NOTIONAL", st.last_error)
            return

        sz = notional / ref_px
        rec, res = await self._place_order_and_record(
            db,
            st,
            is_buy=is_buy,
            size=sz,
            reduce_only=False,
            action="OPEN",
            use_limit=use_limit,
            limit_price=limit_px,
            trigger_price=price,
            post_only=is_maker_chase,
        )
        # Auto-retry once with force-refreshed available balance if Hyperliquid still reports Insufficient margin
        if res.status == "FAILED" and res.error_message and "insufficient margin" in res.error_message.lower():
            retry_margin = await self._clamp_open_margin(st, use_limit=False, force_refresh=True)
            retry_margin = round(retry_margin * 0.98, 4)
            if retry_margin * st.leverage >= 10.0 and retry_margin < effective_margin:
                st.current_margin = retry_margin
                self._log_event(
                    st.id,
                    "WARN",
                    "MARGIN_RETRY",
                    f"检测到保证金略微不足，已按实时可用余量自动下调至 ${retry_margin:.2f} 重试开仓",
                )
                rec, res = await self._place_order_and_record(
                    db,
                    st,
                    is_buy=is_buy,
                    size=(retry_margin * st.leverage) / ref_px,
                    reduce_only=False,
                    action="OPEN",
                    use_limit=use_limit,
                    limit_price=limit_px,
                    trigger_price=price,
                    post_only=is_maker_chase,
                )
        if res.status == "FILLED":
            self._maker_chase_counts.pop(st.id, None)
            self._finalize_open_fill(db, st, res)
        elif res.status == "OPEN":
            st.active_order_cloid = rec.cloid
            label = "Post-Only 盘口一档挂单" if is_maker_chase else f"限价偏移单 (偏移 {st.entry_offset_pct:+.2f}%)"
            self._log_event(
                st.id,
                "INFO",
                "OPEN_LIMIT_PLACED",
                f"已挂开仓{label} {st.symbol} {st.side} 数量 {rec.size} @ ${limit_px:.4f}",
            )
        elif is_maker_chase and res.status == "CANCELED" and res.error_message == "ALO_WOULD_CROSS":
            # Price moved before ALO landed -> stay in OPENING and retry fresh BBO next tick
            return
        else:
            st.status = "ERROR"
            st.last_error = res.error_message or "开仓下单失败"
            self._log_event(st.id, "ERROR", "OPEN_FAILED", st.last_error)
            await self._notify("ERROR", f"策略「{st.name}」开仓失败", st.last_error)

    def _finalize_open_fill(self, db: Session, st: Strategy, res: OrderResult) -> None:
        fill_px = res.avg_fill_price or self._mids.get(st.symbol, 0.0)
        st.entry_price = fill_px
        st.roll_anchor_price = fill_px
        st.position_size = res.filled_size
        st.peak_price = fill_px
        st.total_fees += res.fee
        st.total_realized_pnl -= res.fee
        st.current_margin = max(0.0, st.current_margin - res.fee)
        st.active_order_cloid = None
        st.status = "HOLDING"

        cur_equity = st.current_margin + st.locked_profit
        if cur_equity > st.peak_equity:
            st.peak_equity = cur_equity

        cycle = RollCycle(
            strategy_id=st.id,
            round_no=st.current_roll_count + 1,
            roll_mode=st.roll_mode,
            side=st.side,
            leverage=st.leverage,
            margin_used=round(st.current_margin, 4),
            entry_price=fill_px,
            size=res.filled_size,
            fee=res.fee,
            close_reason="OPEN",
        )
        db.add(cycle)
        self._log_event(
            st.id,
            "INFO",
            "POSITION_OPENED",
            f"第 {cycle.round_no} 轮开仓成交: {st.symbol} {st.side} {res.filled_size} @ ${fill_px:.4f} | 手续费 ${res.fee:.4f}",
        )

    async def _handle_holding(self, db: Session, st: Strategy, price: float) -> None:
        if not st.entry_price or st.position_size <= 0:
            st.status = "OPENING"
            return

        # Update favorable peak price
        if st.peak_price is None:
            st.peak_price = price
        elif st.side == "LONG" and price > st.peak_price:
            st.peak_price = price
        elif st.side == "SHORT" and price < st.peak_price:
            st.peak_price = price

        gross_pnl = calc_unrealized_pnl(st.side, st.entry_price, price, st.position_size)
        unrealized_roe = (gross_pnl / st.current_margin * 100.0) if st.current_margin > 0 else 0.0
        anchor = st.roll_anchor_price or st.entry_price

        # Accurate total strategy PnL & Equity (no double-counting in ADD_ON)
        if st.roll_mode == "ADD_ON":
            realized_base = st.total_realized_pnl if (st.total_realized_pnl != 0 or st.total_fees == 0) else -st.total_fees
            total_pnl = realized_base + gross_pnl
            total_equity = st.initial_margin + total_pnl
        else:
            total_equity = st.current_margin + gross_pnl + st.locked_profit
            total_pnl = total_equity - st.initial_margin
        total_roi_pct = (total_pnl / st.initial_margin * 100.0) if st.initial_margin > 0 else 0.0

        if total_equity > st.peak_equity:
            st.peak_equity = total_equity

        # Check isolated liquidation simulation (Paper safety)
        if isinstance(self.client, PaperExchangeClient) and st.margin_mode == "ISOLATED":
            est_liq = calc_est_liquidation_price(st.side, st.entry_price, st.leverage)
            if (st.side == "LONG" and price <= est_liq) or (st.side == "SHORT" and price >= est_liq):
                self._log_event(
                    st.id,
                    "ERROR",
                    "LIQUIDATION",
                    f"模拟盘触发逐仓强平！现价 ${price:.4f} 触及预估强平价 ${est_liq:.4f}",
                )
                self._closing_reasons[st.id] = "LIQUIDATION"
                st.status = "CLOSING"
                await self._handle_closing(db, st, force_market=True)
                return

        # 1a. Cumulative Profit ROI % Take-Profit (e.g., +50% -> close & PAUSE or STOP)
        if st.take_profit_pct > 0 and total_roi_pct >= st.take_profit_pct:
            action_txt = "暂停" if st.on_take_profit == "PAUSE" else "结束"
            self._log_event(
                st.id,
                "INFO",
                "TAKE_PROFIT_PCT",
                f"策略累计收益率 +{total_roi_pct:.2f}% (净盈利 ${total_pnl:+.2f}) 达到止盈目标 +{st.take_profit_pct:.2f}%，平仓落袋并自动{action_txt}",
            )
            self._closing_reasons[st.id] = "TAKE_PROFIT"
            st.status = "CLOSING"
            await self._handle_closing(db, st, force_market=True)
            return

        # 1b. Target equity take-profit
        if st.take_profit_equity and total_equity >= st.take_profit_equity:
            action_txt = "暂停" if st.on_take_profit == "PAUSE" else "结束"
            self._log_event(
                st.id,
                "INFO",
                "TAKE_PROFIT_TARGET",
                f"策略总权益 ${total_equity:.2f} 达到止盈目标 ${st.take_profit_equity:.2f}，执行止盈平仓并自动{action_txt}",
            )
            self._closing_reasons[st.id] = "TAKE_PROFIT"
            st.status = "CLOSING"
            await self._handle_closing(db, st, force_market=True)
            return

        # 2. Max total equity drawdown stop
        if st.max_drawdown_pct > 0 and st.peak_equity > 0:
            dd_pct = ((st.peak_equity - total_equity) / st.peak_equity) * 100.0
            if dd_pct >= st.max_drawdown_pct:
                self._log_event(
                    st.id,
                    "WARN",
                    "MAX_DRAWDOWN",
                    f"触发最大回撤止损：回撤 {dd_pct:.2f}% >= {st.max_drawdown_pct:.2f}% (峰值 ${st.peak_equity:.2f} -> 当前 ${total_equity:.2f})",
                )
                self._closing_reasons[st.id] = "MAX_DRAWDOWN"
                st.status = "CLOSING"
                await self._handle_closing(db, st, force_market=True)
                return

        # 3a. Zero-fee Breakeven Stop-Loss (once peak ROE >= breakeven_trigger_roe_pct, lock SL at ref + fee buffer)
        be_active, be_px = self._compute_breakeven_state(st, self._get_sz_decimals(st.symbol))
        if be_active and be_px is not None:
            be_hit = (st.side == "LONG" and price <= be_px) or (st.side == "SHORT" and price >= be_px)
            if be_hit:
                self._log_event(
                    st.id,
                    "INFO",
                    "BREAKEVEN_STOP",
                    f"触发零手续费浮盈保本止损（已锁定保本线 ${be_px:.4f}，现价 ${price:.4f}）",
                )
                self._closing_reasons[st.id] = "STOP_LOSS"
                st.status = "CLOSING"
                await self._handle_closing(db, st, force_market=True)
                return

        # 3b. Single-round reverse stop-loss (ROE_PCT or PRICE_PCT, ref = ANCHOR or ENTRY)
        if st.stop_loss_type != "NONE" and st.stop_loss_pct > 0:
            sl_hit = False
            sl_detail = ""
            sl_ref_px = anchor if st.stop_loss_ref == "ANCHOR" else st.entry_price
            ref_label = "锚定价" if st.stop_loss_ref == "ANCHOR" else "开仓均价"
            if st.stop_loss_type == "ROE_PCT":
                sl_pnl = calc_unrealized_pnl(st.side, sl_ref_px, price, st.position_size)
                sl_roe = (sl_pnl / st.current_margin * 100.0) if st.current_margin > 0 else 0.0
                if sl_roe <= -st.stop_loss_pct:
                    sl_hit = True
                    sl_detail = f"相对{ref_label} ${sl_ref_px:.4f} 收益率 {sl_roe:.2f}% <= -{st.stop_loss_pct:.2f}%"
            elif st.stop_loss_type == "PRICE_PCT":
                px_chg_from_ref = calc_favorable_price_change_pct(st.side, sl_ref_px, price)
                if px_chg_from_ref <= -st.stop_loss_pct:
                    sl_hit = True
                    sl_detail = f"相对{ref_label} ${sl_ref_px:.4f} 反向波动 {px_chg_from_ref:.2f}% <= -{st.stop_loss_pct:.2f}%"
            if sl_hit:
                self._log_event(st.id, "WARN", "STOP_LOSS", f"触发反向止损 ({sl_detail}) @ ${price:.4f}")
                self._closing_reasons[st.id] = "STOP_LOSS"
                st.status = "CLOSING"
                await self._handle_closing(db, st, force_market=True)
                return

        # 4. Trailing stop
        if st.trailing_stop_pct > 0 and st.peak_price:
            in_profit_peak = (st.side == "LONG" and st.peak_price > st.entry_price) or (
                st.side == "SHORT" and st.peak_price < st.entry_price
            )
            if in_profit_peak:
                trail_px = calc_trailing_stop_price(st.side, st.peak_price, st.trailing_stop_pct, self._get_sz_decimals(st.symbol))
                if trail_px and (
                    (st.side == "LONG" and price <= trail_px) or (st.side == "SHORT" and price >= trail_px)
                ):
                    self._log_event(
                        st.id,
                        "WARN",
                        "TRAILING_STOP",
                        f"触发移动止损：峰值 ${st.peak_price:.4f} 回撤 {st.trailing_stop_pct:.2f}% -> 现价 ${price:.4f}",
                    )
                    self._closing_reasons[st.id] = "TRAILING_STOP"
                    st.status = "CLOSING"
                    await self._handle_closing(db, st, force_market=True)
                    return

        # 5. Roll condition evaluation
        anchor = st.roll_anchor_price or st.entry_price
        fee_rate = get_fee_rate(st.order_type)
        roll_triggered = False

        if st.trigger_type == "PRICE_PCT":
            move_pct = calc_favorable_price_change_pct(st.side, anchor, price)
            if move_pct >= st.trigger_pct:
                roll_triggered = True
        else:  # NET_ROE_PCT
            if st.roll_mode == "CLOSE_REOPEN":
                _, _, net_roe = calc_net_roe_pct(
                    st.side, st.entry_price, price, st.position_size, st.current_margin, fee_rate, "CLOSE_REOPEN"
                )
                if net_roe >= st.trigger_pct:
                    roll_triggered = True
            else:  # ADD_ON: incremental profit since anchor
                incr_pnl = calc_unrealized_pnl(st.side, anchor, price, st.position_size)
                est_add_fee = max(0.0, incr_pnl) * st.leverage * fee_rate
                incr_roe = ((incr_pnl - est_add_fee) / st.current_margin * 100.0) if st.current_margin > 0 else 0.0
                if incr_roe >= st.trigger_pct:
                    roll_triggered = True

        if roll_triggered:
            if st.max_rolls > 0 and st.current_roll_count >= st.max_rolls:
                self._log_event(
                    st.id,
                    "INFO",
                    "MAX_ROLLS_REACHED",
                    f"已达到最大滚仓次数 {st.max_rolls} 次，当前盈利触发后自动止盈平仓落袋",
                )
                self._closing_reasons[st.id] = "TAKE_PROFIT"
                st.status = "CLOSING"
                await self._handle_closing(db, st, force_market=True)
                return
            await self._initiate_roll(db, st, price)

    async def _initiate_roll(self, db: Session, st: Strategy, price: float) -> None:
        if st.roll_mode == "CLOSE_REOPEN":
            st.status = "ROLLING_CLOSE"
            self._log_event(
                st.id,
                "INFO",
                "ROLL_TRIGGERED",
                f"第 {st.current_roll_count + 1} 次滚仓触发 [平仓重开] @ ${price:.4f}",
            )
            await self._handle_rolling_close(db, st, price)
        else:
            st.status = "ROLLING_ADD"
            self._log_event(
                st.id,
                "INFO",
                "ROLL_TRIGGERED",
                f"第 {st.current_roll_count + 1} 次滚仓触发 [浮盈加仓] @ ${price:.4f}",
            )
            await self._handle_rolling_add(db, st, price)

    async def _handle_rolling_close(self, db: Session, st: Strategy, price: float) -> None:
        close_is_buy = st.side == "SHORT"
        sz_dec = self._get_sz_decimals(st.symbol)

        if st.active_order_cloid:
            rec, res, timed_out = await self._check_pending_order(db, st)
            if not res:
                return
            if res.status == "FILLED":
                self._maker_chase_counts.pop(st.id, None)
                await self._finalize_roll_close_fill(db, st, res, price)
                return
            if res.status == "OPEN":
                if not timed_out:
                    return
                if st.order_type == "MAKER_CHASE":
                    chase_cnt = self._maker_chase_counts.get(st.id, 0) + 1
                    await self._cancel_active_order(db, st)
                    if chase_cnt <= 3 or st.limit_timeout_action != "FALLBACK_MARKET":
                        self._maker_chase_counts[st.id] = chase_cnt
                        self._log_event(st.id, "INFO", "MAKER_CHASE_REQUOTE", f"滚仓平仓 Post-Only 第 {chase_cnt} 次追盘口一档 @ ${price:.4f}")
                    else:
                        self._maker_chase_counts.pop(st.id, None)
                        self._log_event(st.id, "WARN", "LIMIT_FALLBACK", "滚仓平仓 Post-Only 追单 3 次未成交，转市价平仓")
                        _, mres = await self._place_order_and_record(
                            db, st, is_buy=close_is_buy, size=st.position_size, reduce_only=True,
                            action="CLOSE_ROLL", use_limit=False, limit_price=None, trigger_price=price,
                        )
                        if mres.status == "FILLED":
                            await self._finalize_roll_close_fill(db, st, mres, price)
                        else:
                            st.status = "ERROR"
                            st.last_error = mres.error_message or "市价滚仓平仓失败"
                        return
                else:
                    if st.limit_timeout_action == "WAIT":
                        return
                    await self._cancel_active_order(db, st)
                    if st.limit_timeout_action == "FALLBACK_MARKET":
                        self._log_event(st.id, "WARN", "LIMIT_FALLBACK", "滚仓平仓限价单超时，自动转市价平仓")
                        _, mres = await self._place_order_and_record(
                            db,
                            st,
                            is_buy=close_is_buy,
                            size=st.position_size,
                            reduce_only=True,
                            action="CLOSE_ROLL",
                            use_limit=False,
                            limit_price=None,
                            trigger_price=price,
                        )
                        if mres.status == "FILLED":
                            await self._finalize_roll_close_fill(db, st, mres, price)
                        else:
                            st.status = "ERROR"
                            st.last_error = mres.error_message or "市价滚仓平仓失败"
                        return
                    self._log_event(st.id, "INFO", "LIMIT_RETRY", f"滚仓平仓限价单超时，按 ${price:.4f} 重新挂单")
            else:
                st.active_order_cloid = None
                if st.order_type == "MAKER_CHASE" and res.status == "CANCELED":
                    return
                st.status = "HOLDING"
                return

        is_maker_chase = st.order_type == "MAKER_CHASE"
        use_limit = is_maker_chase or (st.order_type == "LIMIT_OFFSET" and st.exit_offset_pct != 0.0)
        if is_maker_chase:
            limit_px = await self._resolve_maker_chase_price(st.symbol, close_is_buy, price, sz_dec)
        elif use_limit:
            limit_px = calc_limit_offset_price(price, st.exit_offset_pct, sz_dec)
        else:
            limit_px = None
        rec, res = await self._place_order_and_record(
            db,
            st,
            is_buy=close_is_buy,
            size=st.position_size,
            reduce_only=True,
            action="CLOSE_ROLL",
            use_limit=use_limit,
            limit_price=limit_px,
            trigger_price=price,
            post_only=is_maker_chase,
        )
        if res.status == "FILLED":
            self._maker_chase_counts.pop(st.id, None)
            await self._finalize_roll_close_fill(db, st, res, price)
        elif res.status == "OPEN":
            st.active_order_cloid = rec.cloid
            label = "Post-Only 盘口一档挂单" if is_maker_chase else f"限价单 (偏移 {st.exit_offset_pct:+.2f}%)"
            self._log_event(
                st.id,
                "INFO",
                "ROLL_CLOSE_LIMIT_PLACED",
                f"已挂滚仓平仓{label} {st.symbol} @ ${limit_px:.4f}",
            )
        elif is_maker_chase and res.status == "CANCELED" and res.error_message == "ALO_WOULD_CROSS":
            return
        else:
            st.status = "ERROR"
            st.last_error = res.error_message or "滚仓平仓失败"
            self._log_event(st.id, "ERROR", "ROLL_CLOSE_FAILED", st.last_error)

    async def _finalize_roll_close_fill(self, db: Session, st: Strategy, res: OrderResult, cur_price: float) -> None:
        fill_px = res.avg_fill_price or cur_price
        entry_px = st.entry_price or fill_px
        closed_sz = res.filled_size or st.position_size
        gross_pnl = calc_unrealized_pnl(st.side, entry_px, fill_px, closed_sz)
        close_fee = res.fee
        net_after_close = gross_pnl - close_fee

        st.total_realized_pnl += net_after_close
        st.total_fees += close_fee
        kept = 0.0
        if st.roll_mode == "ADD_ON":
            equity_avail = max(0.0, st.initial_margin + st.total_realized_pnl - st.locked_profit)
            round_gain = equity_avail - st.current_margin
            if round_gain > 0 and st.profit_keep_ratio > 0:
                kept = round_gain * st.profit_keep_ratio
            st.locked_profit += kept
            st.current_margin = max(0.0, equity_avail - kept)
        else:
            if net_after_close > 0 and st.profit_keep_ratio > 0:
                kept = net_after_close * st.profit_keep_ratio
            reinvest = net_after_close - kept
            st.locked_profit += kept
            st.current_margin = max(0.0, st.current_margin + reinvest)

        st.current_roll_count += 1
        if net_after_close > 0:
            st.consecutive_losses = 0
        st.position_size = 0.0
        st.entry_price = None
        st.roll_anchor_price = None
        st.peak_price = None
        st.active_order_cloid = None

        # Update open RollCycle
        open_cycle = db.scalar(
            select(RollCycle)
            .where(RollCycle.strategy_id == st.id, RollCycle.close_reason == "OPEN")
            .order_by(desc(RollCycle.id))
        )
        if open_cycle:
            open_cycle.exit_price = fill_px
            open_cycle.fee = round(open_cycle.fee + close_fee, 4)
            if st.roll_mode == "ADD_ON" and open_cycle.margin_used > 0:
                round_net = (st.current_margin + kept) - open_cycle.margin_used
                open_cycle.net_pnl = round(round_net, 4)
                open_cycle.gross_pnl = round(round_net + close_fee, 4)
            else:
                open_cycle.gross_pnl = round(gross_pnl, 4)
                open_cycle.net_pnl = round(gross_pnl - open_cycle.fee, 4)
            open_cycle.profit_locked = round(kept, 4)
            open_cycle.close_reason = "ROLL"
            open_cycle.closed_at = utcnow()

        msg = (
            f"第 {st.current_roll_count} 轮平仓滚仓完成: 平仓价 ${fill_px:.4f} | "
            f"毛利 ${gross_pnl:+.2f} | 手续费 ${close_fee:.4f} | 锁定利润 ${kept:.2f} | 下轮本金 ${st.current_margin:.2f}"
        )
        self._log_event(st.id, "INFO", "ROLL_COMPLETED", msg)
        await self._notify("ROLL", f"策略「{st.name}」滚仓成功 (第 {st.current_roll_count} 轮)", msg)

        # Immediately transition to OPENING for next round
        st.status = "OPENING"
        await self._handle_opening(db, st, cur_price)

    async def _handle_rolling_add(self, db: Session, st: Strategy, price: float) -> None:
        add_is_buy = st.side == "LONG"
        sz_dec = self._get_sz_decimals(st.symbol)

        if st.active_order_cloid:
            rec, res, timed_out = await self._check_pending_order(db, st)
            if not res:
                return
            if res.status == "FILLED":
                await self._finalize_roll_add_fill(db, st, res, price)
                return
            if res.status == "OPEN":
                if not timed_out or st.limit_timeout_action == "WAIT":
                    return
                await self._cancel_active_order(db, st)
                if st.limit_timeout_action == "FALLBACK_MARKET":
                    add_margin, _ = self._pending_add_info.get(st.id, (0.0, 0.0))
                    add_sz = (add_margin * st.leverage) / price
                    self._log_event(st.id, "WARN", "LIMIT_FALLBACK", "浮盈加仓限价单超时，自动转市价加仓")
                    _, mres = await self._place_order_and_record(
                        db,
                        st,
                        is_buy=add_is_buy,
                        size=add_sz,
                        reduce_only=False,
                        action="ADD_ROLL",
                        use_limit=False,
                        limit_price=None,
                        trigger_price=price,
                    )
                    if mres.status == "FILLED":
                        await self._finalize_roll_add_fill(db, st, mres, price)
                    else:
                        st.status = "HOLDING"
                        self._log_event(st.id, "WARN", "ROLL_ADD_SKIP", f"加仓失败保持原持仓: {mres.error_message}")
                    return
                self._log_event(st.id, "INFO", "LIMIT_RETRY", f"浮盈加仓限价单超时，按 ${price:.4f} 重新挂单")
            else:
                st.active_order_cloid = None
                st.status = "HOLDING"
                return

        anchor = st.roll_anchor_price or st.entry_price or price
        incr_pnl = calc_unrealized_pnl(st.side, anchor, price, st.position_size)
        if incr_pnl <= 0:
            st.status = "HOLDING"
            return

        kept = incr_pnl * st.profit_keep_ratio
        add_margin = incr_pnl - kept
        is_maker_chase = st.order_type == "MAKER_CHASE"
        use_limit = is_maker_chase or (st.order_type == "LIMIT_OFFSET")
        if is_maker_chase:
            limit_px = await self._resolve_maker_chase_price(st.symbol, add_is_buy, price, sz_dec)
        elif use_limit:
            limit_px = calc_limit_offset_price(price, st.entry_offset_pct, sz_dec)
        else:
            limit_px = None
        ref_px = limit_px if (use_limit and limit_px) else price
        add_notional = add_margin * st.leverage

        add_sz_raw = add_notional / ref_px
        add_sz_rounded = round_size_hl(add_sz_raw, sz_dec)
        actual_add_notional = add_sz_rounded * ref_px

        if add_notional < 10.0 or actual_add_notional < 10.0 or add_sz_rounded <= 0:
            eff_notional = min(add_notional, actual_add_notional) if add_sz_rounded > 0 else add_notional
            self._log_event(
                st.id,
                "INFO",
                "ADD_FALLBACK_CLOSE_REOPEN",
                f"浮盈加仓增量名义价值 ${eff_notional:.2f} < $10，自动转为平仓重开滚仓",
            )
            st.status = "ROLLING_CLOSE"
            await self._handle_rolling_close(db, st, price)
            return

        add_sz = add_sz_raw
        self._pending_add_info[st.id] = (add_margin, kept)

        rec, res = await self._place_order_and_record(
            db,
            st,
            is_buy=add_is_buy,
            size=add_sz,
            reduce_only=False,
            action="ADD_ROLL",
            use_limit=use_limit,
            limit_price=limit_px,
            trigger_price=price,
            post_only=is_maker_chase,
        )
        if res.status == "FILLED":
            await self._finalize_roll_add_fill(db, st, res, price)
        elif res.status == "OPEN":
            st.active_order_cloid = rec.cloid
            self._log_event(
                st.id,
                "INFO",
                "ADD_LIMIT_PLACED",
                f"已挂浮盈加仓限价单 {st.symbol} +{rec.size} @ ${limit_px:.4f} (偏移 {st.entry_offset_pct:+.2f}%)",
            )
        else:
            st.status = "HOLDING"
            self._log_event(st.id, "WARN", "ROLL_ADD_FAILED", f"浮盈加仓下单失败，保持原仓位: {res.error_message}")

    async def _finalize_roll_add_fill(self, db: Session, st: Strategy, res: OrderResult, cur_price: float) -> None:
        fill_px = res.avg_fill_price or cur_price
        add_sz = res.filled_size
        old_sz = st.position_size
        old_entry = st.entry_price or fill_px
        old_anchor = st.roll_anchor_price or old_entry

        add_margin, kept = self._pending_add_info.pop(st.id, (0.0, 0.0))
        incr_pnl = calc_unrealized_pnl(st.side, old_anchor, fill_px, old_sz)

        new_total_sz = old_sz + add_sz
        new_avg_entry = (old_entry * old_sz + fill_px * add_sz) / max(new_total_sz, 1e-12)

        st.entry_price = new_avg_entry
        st.roll_anchor_price = fill_px
        st.position_size = new_total_sz
        st.current_margin = max(0.0, st.current_margin + add_margin - res.fee)
        st.locked_profit += kept
        st.total_fees += res.fee
        st.total_realized_pnl -= res.fee
        st.current_roll_count += 1
        st.consecutive_losses = 0
        st.active_order_cloid = None
        st.status = "HOLDING"

        # Mark previous RollCycle milestone as ADD_ON and open a new milestone cycle
        prev_cycle = db.scalar(
            select(RollCycle)
            .where(RollCycle.strategy_id == st.id, RollCycle.close_reason == "OPEN")
            .order_by(desc(RollCycle.id))
        )
        if prev_cycle:
            prev_cycle.exit_price = fill_px
            prev_cycle.gross_pnl = round(incr_pnl, 4)
            prev_cycle.net_pnl = round(incr_pnl - prev_cycle.fee, 4)
            prev_cycle.profit_locked = round(kept, 4)
            prev_cycle.close_reason = "ADD_ON"
            prev_cycle.closed_at = utcnow()

        db.add(
            RollCycle(
                strategy_id=st.id,
                round_no=st.current_roll_count + 1,
                roll_mode="ADD_ON",
                side=st.side,
                leverage=st.leverage,
                margin_used=round(st.current_margin, 4),
                entry_price=new_avg_entry,
                size=new_total_sz,
                fee=res.fee,
                close_reason="OPEN",
            )
        )

        msg = (
            f"第 {st.current_roll_count} 轮浮盈加仓成交: +{add_sz} @ ${fill_px:.4f} | "
            f"总仓位 {new_total_sz:.4f} (均价 ${new_avg_entry:.4f}) | 手续费 ${res.fee:.4f}"
        )
        self._log_event(st.id, "INFO", "ROLL_ADD_COMPLETED", msg)
        await self._notify("ROLL", f"策略「{st.name}」浮盈加仓成功 (第 {st.current_roll_count} 轮)", msg)

    async def _handle_closing(self, db: Session, st: Strategy, force_market: bool = True) -> None:
        reason = self._closing_reasons.get(st.id, "MANUAL_CLOSE")
        price = self._mids.get(st.symbol) or st.entry_price or 1.0
        close_is_buy = st.side == "SHORT"

        if st.position_size <= 0:
            st.status = "STOPPED"
            self._closing_reasons.pop(st.id, None)
            return

        _, res = await self._place_order_and_record(
            db,
            st,
            is_buy=close_is_buy,
            size=st.position_size,
            reduce_only=True,
            action=reason,
            use_limit=not force_market,
            limit_price=None,
            trigger_price=price,
        )
        if res.status != "FILLED":
            st.status = "ERROR"
            st.last_error = res.error_message or f"平仓失败 ({reason})"
            self._log_event(st.id, "ERROR", "CLOSE_FAILED", st.last_error)
            await self._notify("ERROR", f"策略「{st.name}」平仓失败", st.last_error)
            return

        fill_px = res.avg_fill_price or price
        entry_px = st.entry_price or fill_px
        closed_sz = res.filled_size or st.position_size
        gross_pnl = calc_unrealized_pnl(st.side, entry_px, fill_px, closed_sz)
        close_fee = res.fee
        net_after_close = gross_pnl - close_fee

        st.total_realized_pnl += net_after_close
        st.total_fees += close_fee
        if st.roll_mode == "ADD_ON":
            st.current_margin = max(0.0, st.initial_margin + st.total_realized_pnl - st.locked_profit)
        else:
            st.current_margin = max(0.0, st.current_margin + net_after_close)
        if reason in ("STOP_LOSS", "TRAILING_STOP", "MAX_DRAWDOWN", "REVERSAL_STOP", "LIQUIDATION"):
            st.current_roll_count += 1
        if reason == "STOP_LOSS":
            if gross_pnl <= 0:
                st.consecutive_losses += 1
            else:
                # Profit-locking anchor/trailing stop is a winning exit, reset loss streak
                st.consecutive_losses = 0
        st.position_size = 0.0
        st.entry_price = None
        st.roll_anchor_price = None
        st.peak_price = None
        st.active_order_cloid = None
        self._closing_reasons.pop(st.id, None)

        open_cycle = db.scalar(
            select(RollCycle)
            .where(RollCycle.strategy_id == st.id, RollCycle.close_reason == "OPEN")
            .order_by(desc(RollCycle.id))
        )
        if open_cycle:
            open_cycle.exit_price = fill_px
            open_cycle.fee = round(open_cycle.fee + close_fee, 4)
            if st.roll_mode == "ADD_ON" and open_cycle.margin_used > 0:
                # For ADD_ON, previous rows already counted incremental paper gains into margin_used.
                # Record this closing round's exact equity delta so `margin_used + net_pnl == next round margin`!
                round_net = st.current_margin - open_cycle.margin_used
                open_cycle.net_pnl = round(round_net, 4)
                open_cycle.gross_pnl = round(round_net + close_fee, 4)
            else:
                open_cycle.gross_pnl = round(gross_pnl, 4)
                open_cycle.net_pnl = round(gross_pnl - open_cycle.fee, 4)
            open_cycle.close_reason = reason
            open_cycle.closed_at = utcnow()

        msg = (
            f"平仓成交 [{reason}] {st.symbol} @ ${fill_px:.4f} | "
            f"整仓毛利 ${gross_pnl:+.2f} | 手续费 ${close_fee:.4f} | 结余真实本金 ${st.current_margin:.2f} | 锁定利润 ${st.locked_profit:.2f}"
        )
        self._log_event(st.id, "WARN" if "STOP" in reason or reason == "LIQUIDATION" else "INFO", reason, msg)

        if reason in ("STOP_LOSS", "TRAILING_STOP", "MAX_DRAWDOWN", "REVERSAL_STOP", "LIQUIDATION"):
            await self._notify("STOP_LOSS", f"策略「{st.name}」触发 {reason}", msg)
        elif reason == "TAKE_PROFIT":
            await self._notify("ROLL", f"策略「{st.name}」达成止盈目标", msg)

        max_rolls_reached = st.max_rolls > 0 and st.current_roll_count >= st.max_rolls
        loss_breaker_hit = (
            reason == "STOP_LOSS"
            and st.max_consecutive_losses > 0
            and st.consecutive_losses >= st.max_consecutive_losses
        )

        if reason == "TAKE_PROFIT":
            st.status = "PAUSED" if st.on_take_profit == "PAUSE" else "STOPPED"
            action_lbl = "自动暂停" if st.on_take_profit == "PAUSE" else "自动结束"
            st.stop_reason = f"达成止盈目标（剩余本金 ${st.current_margin:.2f}）{action_lbl}"
        elif reason == "REVERSAL_STOP" and st.on_reversal == "TREND_WAIT" and st.current_margin * st.leverage >= 10.0:
            st.status = "TREND_WAIT"
            st.last_stop_price = fill_px
            st.reentry_extreme_price = fill_px
            st.cooldown_until = None
            st.stop_reason = f"行情大反转 {st.reversal_stop_pct}% 已平仓，进入 {st.trend_recovery_interval} 大周期休眠等待趋势恢复"
            self._log_event(
                st.id,
                "WARN",
                "TREND_WAIT_ENTER",
                f"触发行情大反转平仓 @ ${fill_px:.4f}，进入大周期休眠（监控 {st.trend_recovery_interval} EMA7/EMA20 恢复 + 反弹 ≥ {st.trend_recovery_rebound_pct}%）",
            )
        elif loss_breaker_hit:
            if (
                st.on_stop_loss == "COOLDOWN_REOPEN"
                and not max_rolls_reached
                and st.current_margin * st.leverage >= 10.0
            ):
                st.status = "TREND_WAIT"
                st.last_stop_price = fill_px
                st.reentry_extreme_price = fill_px
                st.cooldown_until = utcnow() + timedelta(seconds=900)
                st.stop_reason = (
                    f"连亏熔断休眠 ({st.consecutive_losses}/{st.max_consecutive_losses}次)："
                    "冷静15分钟后按 15m 趋势/收复止损位自动唤醒"
                )
                cb_msg = (
                    f"触发连续止损熔断（{st.consecutive_losses}/{st.max_consecutive_losses}次），"
                    f"已进入自动休眠保护（冷静15分钟 + 15m 均线/收复止损位双轨自动唤醒 | 本金 ${st.current_margin:.2f}）"
                )
                self._log_event(st.id, "WARN", "LOSS_CIRCUIT_BREAKER", cb_msg)
                await self._notify("STOP_LOSS", f"策略「{st.name}」触发连亏熔断，进入自动休眠扫描", cb_msg)
            else:
                st.status = "STOPPED"
                st.stop_reason = f"连续亏损止损 {st.consecutive_losses}/{st.max_consecutive_losses} 次触发熔断保护"
                cb_msg = f"触发连续止损熔断：已连续亏损止损 {st.consecutive_losses}/{st.max_consecutive_losses} 次，策略自动停止保护本金 (${st.current_margin:.2f})"
                self._log_event(st.id, "ERROR", "LOSS_CIRCUIT_BREAKER", cb_msg)
                await self._notify("STOP_LOSS", f"策略「{st.name}」触发连亏熔断停止", cb_msg)
        elif (
            reason == "STOP_LOSS"
            and st.on_stop_loss == "COOLDOWN_REOPEN"
            and not max_rolls_reached
            and st.current_margin * st.leverage >= 10.0
        ):
            st.status = "COOLDOWN"
            st.stop_reason = None
            st.last_stop_price = fill_px
            st.reentry_extreme_price = fill_px
            st.cooldown_until = utcnow() + timedelta(seconds=max(0, st.cooldown_sec))
            mode_names = {
                "REBOUND": f"止跌反弹 +{st.reentry_rebound_pct}%",
                "CANDLE": f"{st.reentry_candle_interval} K线企稳 ({st.reentry_confirm_candles}根)",
                "HYBRID": f"反弹+{st.reentry_rebound_pct}% & {st.reentry_candle_interval} K线双确认",
                "BREAKOUT": f"收回止损价 +{st.reentry_rebound_pct}%",
                "TIMER": f"定时冷却 {st.cooldown_sec}s",
            }
            mode_desc = mode_names.get((st.reentry_mode or "REBOUND").upper(), st.reentry_mode)
            self._log_event(
                st.id,
                "INFO",
                "REENTRY_WAIT_ENTER",
                f"第 {st.current_roll_count} 轮止损平仓 @ ${fill_px:.4f}，进入智能企稳观察 [{mode_desc}]（冷静期 {st.cooldown_sec}s，连亏 {st.consecutive_losses}/{st.max_consecutive_losses or '∞'}）",
            )
        else:
            st.status = "STOPPED"
            reason_map = {
                "STOP_LOSS": (
                    f"已达最大滚仓次数 {st.max_rolls} 次后止损停止"
                    if max_rolls_reached
                    else (
                        f"剩余本金 ${st.current_margin:.2f} 不足最低下单额($10)自动停止"
                        if (st.on_stop_loss == "COOLDOWN_REOPEN" and st.current_margin * st.leverage < 10.0)
                        else f"触发反向止损自动停止（平仓价 ${fill_px:.4f}）"
                    )
                ),
                "TRAILING_STOP": f"触发移动止损自动停止（平仓价 ${fill_px:.4f}）",
                "MAX_DRAWDOWN": f"触发总权益最大回撤 {st.max_drawdown_pct}% 自动停止",
                "REVERSAL_STOP": f"触发行情大反转 {st.reversal_stop_pct}% 自动结束（平仓价 ${fill_px:.4f}）",
                "LIQUIDATION": f"触发模拟盘逐仓强平自动停止（${fill_px:.4f}）",
                "MANUAL_CLOSE": "手动平仓停止",
                "EMERGENCY_STOP": "一键急停全平停止",
            }
            st.stop_reason = reason_map.get(reason, f"平仓停止 ({reason})")

    # ------------------------------------------------------------------
    # Live Metrics & Dashboard Aggregation
    # ------------------------------------------------------------------

    def compute_strategy_live_metrics(self, st: Strategy) -> StrategyLiveMetrics:
        cur_px = self._mids.get(st.symbol)
        sz_dec = self._get_sz_decimals(st.symbol)

        if not cur_px or not st.entry_price or st.position_size <= 0:
            if st.roll_mode == "ADD_ON" and st.status == "IDLE":
                total_eq = st.initial_margin
                total_pnl = 0.0
            else:
                total_eq = st.current_margin + st.locked_profit
                total_pnl = total_eq - st.initial_margin
            total_roi = (total_pnl / st.initial_margin * 100.0) if st.initial_margin > 0 else 0.0
            rev_px = calc_trailing_stop_price(st.side, st.strategy_peak_price, st.reversal_stop_pct, sz_dec)

            # Live smart re-entry stabilization telemetry when in COOLDOWN
            re_trig_px: float | None = None
            re_prog: float = 0.0
            re_text: str = ""
            re_candle_sum: str = ""
            if st.status == "TREND_WAIT" and cur_px:
                direction = 1.0 if st.side == "LONG" else -1.0
                extreme = st.reentry_extreme_price or cur_px
                is_lb = (
                    (st.max_consecutive_losses > 0 and st.consecutive_losses >= st.max_consecutive_losses)
                    or ("熔断" in (st.stop_reason or ""))
                )
                cd_rem = 0
                if st.cooldown_until is not None:
                    cd = st.cooldown_until if st.cooldown_until.tzinfo else st.cooldown_until.replace(tzinfo=timezone.utc)
                    cd_rem = max(0, int((cd - utcnow()).total_seconds()))

                if is_lb:
                    re_trig_px = round_price_hl(extreme * (1.0 + direction * 0.02), sz_dec)
                elif st.trend_recovery_rebound_pct > 0:
                    re_trig_px = round_price_hl(
                        extreme * (1.0 + direction * (st.trend_recovery_rebound_pct / 100.0)), sz_dec
                    )

                ce = self._reentry_candle_eval.get(st.id)
                if ce:
                    re_prog = float(ce.get("progress_pct", 0.0))
                    re_candle_sum = ce.get("summary", "")
                    reb = ce.get("rebound_pct", 0.0)
                    if is_lb and cd_rem > 0:
                        re_text = f"连亏熔断休眠 · 冷静期剩余 {cd_rem // 60}m{cd_rem % 60:02d}s · 反弹 +{max(0.0, reb):.2f}%"
                    elif is_lb:
                        re_text = f"连亏熔断休眠 · 自动扫描中（15m趋势+2% / 收复止损+1.5%）"
                    else:
                        re_text = (
                            f"大周期休眠中 · 较极值反弹 +{max(0.0, reb):.2f}% / {st.trend_recovery_rebound_pct}%"
                            if st.trend_recovery_rebound_pct > 0
                            else f"大周期休眠中 · 等待 {st.trend_recovery_interval} 均线趋势恢复"
                        )
                else:
                    re_text = (
                        f"连亏熔断休眠 · 冷静期剩余 {cd_rem // 60}m{cd_rem % 60:02d}s"
                        if (is_lb and cd_rem > 0)
                        else ("连亏熔断休眠 · 正在拉取 15m K线..." if is_lb else f"正在拉取 {st.trend_recovery_interval} 大周期 K 线...")
                    )
            elif st.status == "COOLDOWN" and cur_px:
                mode = (st.reentry_mode or "REBOUND").upper()
                direction = 1.0 if st.side == "LONG" else -1.0
                extreme = st.reentry_extreme_price or cur_px
                stop_px = st.last_stop_price or extreme

                cd_rem = 0
                if st.cooldown_until is not None:
                    cd = st.cooldown_until if st.cooldown_until.tzinfo else st.cooldown_until.replace(tzinfo=timezone.utc)
                    cd_rem = max(0, int((cd - utcnow()).total_seconds()))

                ce = self._reentry_candle_eval.get(st.id)
                if ce:
                    re_candle_sum = ce.get("summary", "")

                if mode in ("REBOUND", "HYBRID"):
                    re_trig_px = round_price_hl(extreme * (1.0 + direction * (st.reentry_rebound_pct / 100.0)), sz_dec)
                    reb = calc_favorable_price_change_pct(st.side, extreme, cur_px)
                    re_prog = max(0.0, min(100.0, (reb / max(st.reentry_rebound_pct, 0.01)) * 100.0))
                    if cd_rem > 0:
                        re_text = f"冷静观察期剩余 {cd_rem}s · 反弹 +{max(0.0, reb):.2f}%/{st.reentry_rebound_pct}%"
                    elif reb <= 0.01:
                        re_text = f"{'仍在探底中' if st.side == 'LONG' else '仍在冲顶中'}，极值实时更新，暂不接飞刀"
                    else:
                        re_text = f"已反弹 +{reb:.2f}% / 目标 +{st.reentry_rebound_pct}%"
                elif mode == "BREAKOUT":
                    re_trig_px = round_price_hl(stop_px * (1.0 + direction * (st.reentry_rebound_pct / 100.0)), sz_dec)
                    dist_total = abs(re_trig_px - extreme)
                    dist_done = (cur_px - extreme) if st.side == "LONG" else (extreme - cur_px)
                    re_prog = max(0.0, min(100.0, (dist_done / max(dist_total, 1e-8)) * 100.0))
                    re_text = f"等待收回止损位 ${re_trig_px:.4f}" + (f" (冷静 {cd_rem}s)" if cd_rem > 0 else "")
                elif mode == "CANDLE":
                    if ce:
                        re_prog = min(100.0, (ce.get("favorable_streak", 0) / max(ce.get("required_streak", 1), 1)) * 100.0)
                        re_text = ce.get("summary", "") + (f" · 冷静 {cd_rem}s" if cd_rem > 0 else "")
                    else:
                        re_text = f"等待 {st.reentry_candle_interval} K线企稳信号..."
                else:  # TIMER
                    total_cd = max(1, st.cooldown_sec)
                    re_prog = max(0.0, min(100.0, ((total_cd - cd_rem) / total_cd) * 100.0))
                    re_text = f"定时冷却剩余 {cd_rem}s" if cd_rem > 0 else "冷却完成，准备重开"

            return StrategyLiveMetrics(
                current_price=cur_px,
                total_pnl=round(total_pnl, 4),
                total_roi_pct=round(total_roi, 2),
                reversal_stop_price=rev_px,
                reentry_trigger_price=re_trig_px,
                reentry_progress_pct=round(re_prog, 1),
                reentry_status_text=re_text,
                reentry_candle_summary=re_candle_sum,
                total_equity=round(total_eq, 2),
                notional_value=0.0,
            )

        upnl = calc_unrealized_pnl(st.side, st.entry_price, cur_px, st.position_size)
        roe_pct = (upnl / st.current_margin * 100.0) if st.current_margin > 0 else 0.0
        anchor = st.roll_anchor_price or st.entry_price
        px_chg = calc_favorable_price_change_pct(st.side, anchor, cur_px)

        # 1. Current Round PnL & ROE (Left panel, directly under 本轮锚定价):
        # Measured against roll_anchor_price (equals entry_price in CLOSE_REOPEN or round 0)
        round_pnl = calc_unrealized_pnl(st.side, anchor, cur_px, st.position_size)
        round_roe = (round_pnl / st.current_margin * 100.0) if st.current_margin > 0 else 0.0

        # 2. Cumulative Strategy Net PnL & ROI (Right panel, directly under 开仓均价):
        # Since initial_margin, including all realized rounds + open floating PnL vs entry_price - all fees
        if st.roll_mode == "ADD_ON":
            realized_base = st.total_realized_pnl if (st.total_realized_pnl != 0 or st.total_fees == 0) else -st.total_fees
            total_pnl = realized_base + upnl
            total_equity = st.initial_margin + total_pnl
        else:
            total_equity = st.current_margin + upnl + st.locked_profit
            total_pnl = total_equity - st.initial_margin
        total_roi = (total_pnl / st.initial_margin * 100.0) if st.initial_margin > 0 else 0.0

        next_roll = calc_next_roll_price(
            side=st.side,
            anchor_price=anchor,
            entry_price=st.entry_price,
            leverage=st.leverage,
            trigger_type=st.trigger_type,
            trigger_pct=st.trigger_pct,
            roll_mode=st.roll_mode,
            order_type=st.order_type,
            margin=st.current_margin,
            size=st.position_size,
            sz_decimals=sz_dec,
        )
        sl_ref_px = anchor if st.stop_loss_ref == "ANCHOR" else st.entry_price
        sl_px = calc_stop_loss_price(
            st.side, sl_ref_px, st.leverage, st.stop_loss_type, st.stop_loss_pct, sz_dec
        )
        be_active, be_px = self._compute_breakeven_state(st, sz_dec)
        if be_active and be_px is not None:
            if sl_px is None:
                sl_px = be_px
            else:
                sl_px = max(sl_px, be_px) if st.side == "LONG" else min(sl_px, be_px)
        trail_px = calc_trailing_stop_price(st.side, st.peak_price, st.trailing_stop_pct, sz_dec)
        rev_px = calc_trailing_stop_price(st.side, st.strategy_peak_price, st.reversal_stop_pct, sz_dec)
        liq_px = calc_est_liquidation_price(st.side, st.entry_price, st.leverage)

        # Visual progress bar centered on sl_ref_px (anchor when ANCHOR mode, entry when ENTRY mode):
        # Right green = progress from center toward next_roll_price; Left red = progress from center toward sl_px.
        roll_progress = 0.0
        sl_progress = 0.0
        bar_center = sl_ref_px
        in_favorable_zone = (cur_px >= bar_center) if st.side == "LONG" else (cur_px <= bar_center)

        if in_favorable_zone:
            if next_roll and next_roll != bar_center:
                denom = (next_roll - bar_center) if st.side == "LONG" else (bar_center - next_roll)
                numer = (cur_px - bar_center) if st.side == "LONG" else (bar_center - cur_px)
                if denom > 0:
                    roll_progress = max(0.0, min(100.0, (numer / denom) * 100.0))
        else:
            ref_sl = sl_px if sl_px else liq_px
            if ref_sl and ref_sl != bar_center:
                denom = (bar_center - ref_sl) if st.side == "LONG" else (ref_sl - bar_center)
                numer = (bar_center - cur_px) if st.side == "LONG" else (cur_px - bar_center)
                if denom > 0:
                    sl_progress = max(0.0, min(100.0, (numer / denom) * 100.0))

        return StrategyLiveMetrics(
            current_price=round(cur_px, 6),
            unrealized_pnl=round(upnl, 4),
            unrealized_roe_pct=round(roe_pct, 2),
            round_pnl=round(round_pnl, 4),
            round_roe_pct=round(round_roe, 2),
            total_pnl=round(total_pnl, 4),
            total_roi_pct=round(total_roi, 2),
            price_change_pct=round(px_chg, 2),
            next_roll_price=next_roll,
            stop_loss_price=sl_px,
            breakeven_active=be_active,
            breakeven_price=be_px,
            trailing_stop_price=trail_px,
            reversal_stop_price=rev_px,
            est_liq_price=round(liq_px, 4),
            roll_progress_pct=round(roll_progress, 1),
            stop_loss_progress_pct=round(sl_progress, 1),
            total_equity=round(total_equity, 2),
            notional_value=round(st.position_size * cur_px, 2),
        )

    async def get_dashboard_summary(self, view_mode: str | None = None) -> dict[str, Any]:
        target_mode = (view_mode or self.trading_mode).strip().upper()
        if target_mode not in ("PAPER", "TESTNET", "MAINNET"):
            target_mode = self.trading_mode
        is_active_mode = target_mode == self.trading_mode

        with self.session_factory() as db:
            strats = db.scalars(
                select(Strategy).where(Strategy.trading_mode == target_mode)
            ).all()
            total_realized = sum(s.total_realized_pnl for s in strats)
            total_fees = sum(s.total_fees for s in strats)
            total_locked = sum(s.locked_profit for s in strats)
            total_rolls = sum(s.current_roll_count for s in strats)
            active_cnt = sum(1 for s in strats if s.status in ACTIVE_STATUSES)
            holding_cnt = sum(1 for s in strats if s.status == "HOLDING")

            total_notional = 0.0
            strat_upnl = 0.0
            for s in strats:
                if s.position_size > 0:
                    px = self._mids.get(s.symbol) or s.entry_price or 0.0
                    total_notional += s.position_size * px
                    if s.entry_price and px > 0:
                        strat_upnl += calc_unrealized_pnl(s.side, s.entry_price, px, s.position_size)

            account_mode = "PAPER" if target_mode == "PAPER" else "STANDARD"
            spot_equity = 0.0
            if is_active_mode:
                acct = self._last_account_state or await self.client.get_account_state()
                equity = acct.equity
                available = acct.available_balance
                margin_used = acct.total_margin_used
                upnl = acct.unrealized_pnl
                account_mode = getattr(acct, "account_mode", account_mode)
                spot_equity = float(getattr(acct, "spot_equity", 0.0) or 0.0)
                if isinstance(self.client, PaperExchangeClient):
                    total_realized = self.client.realized_pnl
                    init_bal: float | None = self.client.initial_balance
                else:
                    init_bal = None
                price_overrides = self.client.get_price_overrides() if isinstance(self.client, PaperExchangeClient) else {}
            elif target_mode == "PAPER":
                init_bal = float(
                    self._get_setting(db, "paper_initial_balance", str(env_settings.paper_initial_balance))
                )
                wallet_bal = float(
                    self._get_setting(db, "paper_wallet_balance", str(init_bal))
                )
                saved_realized_raw = self._get_setting(db, "paper_realized_pnl", "")
                if saved_realized_raw != "":
                    total_realized = float(saved_realized_raw)
                saved_margins_raw = self._get_setting(db, "paper_positions_margin", "")
                margin_used = 0.0
                if saved_margins_raw:
                    try:
                        margins_map = json.loads(saved_margins_raw)
                        margin_used = sum(float(v) for v in margins_map.values() if float(v) > 0)
                    except Exception:
                        margin_used = sum(s.current_margin for s in strats if s.position_size > 0)
                else:
                    margin_used = sum(s.current_margin for s in strats if s.position_size > 0)
                upnl = strat_upnl
                equity = wallet_bal + upnl
                available = max(0.0, wallet_bal - margin_used)
                price_overrides = {}
            else:
                init_bal = None
                snap = db.scalar(
                    select(AccountSnapshot)
                    .where(AccountSnapshot.trading_mode == target_mode)
                    .order_by(desc(AccountSnapshot.id))
                    .limit(1)
                )
                if snap is not None:
                    equity = float(snap.account_equity)
                    available = float(snap.available_balance)
                    upnl = float(snap.unrealized_pnl)
                    margin_used = max(0.0, equity - available)
                    if margin_used <= 0:
                        margin_used = sum(s.current_margin for s in strats if s.position_size > 0)
                else:
                    equity = 0.0
                    available = 0.0
                    upnl = strat_upnl
                    margin_used = sum(s.current_margin for s in strats if s.position_size > 0)
                price_overrides = {}

        margin_util_pct = (margin_used / equity * 100.0) if equity > 0 else 0.0
        total_pnl_all = total_realized + upnl
        total_return_pct = ((equity - init_bal) / init_bal * 100.0) if (init_bal and init_bal > 0) else None

        feed_status = self.client.get_feed_status() if hasattr(self.client, "get_feed_status") else {}
        return {
            "trading_mode": target_mode,
            "active_engine_mode": self.trading_mode,
            "is_viewing_active_mode": is_active_mode,
            "account_mode": account_mode,
            "spot_equity": round(spot_equity, 2),
            "paper_initial_balance": round(init_bal, 2) if init_bal is not None else None,
            "account_equity": round(equity, 2),
            "available_balance": round(available, 2),
            "total_margin_used": round(margin_used, 2),
            "margin_utilization_pct": round(margin_util_pct, 1),
            "total_notional_value": round(total_notional, 2),
            "unrealized_pnl": round(upnl, 2),
            "total_realized_pnl": round(total_realized, 2),
            "total_pnl": round(total_pnl_all, 2),
            "total_return_pct": round(total_return_pct, 2) if total_return_pct is not None else None,
            "total_fees": round(total_fees, 4),
            "total_locked_profit": round(total_locked, 2),
            "total_rolls": total_rolls,
            "total_strategies": len(strats),
            "active_strategies": active_cnt,
            "holding_strategies": holding_cnt,
            "hype_price": self._mids.get("HYPE"),
            "btc_price": self._mids.get("BTC"),
            "eth_price": self._mids.get("ETH"),
            "price_overrides": price_overrides,
            "feed_status": feed_status,
        }

    async def build_live_payload(self) -> dict[str, Any]:
        summary = await self.get_dashboard_summary()
        with self.session_factory() as db:
            strats = db.scalars(
                select(Strategy)
                .where(Strategy.trading_mode == self.trading_mode)
                .order_by(desc(Strategy.id))
            ).all()
            live_map = {str(s.id): self.compute_strategy_live_metrics(s).model_dump() for s in strats}
            status_map = {
                str(s.id): {
                    "status": s.status,
                    "current_margin": round(s.current_margin, 2),
                    "locked_profit": round(s.locked_profit, 2),
                    "current_roll_count": s.current_roll_count,
                    "consecutive_losses": s.consecutive_losses,
                    "entry_price": s.entry_price,
                    "roll_anchor_price": s.roll_anchor_price,
                    "last_stop_price": s.last_stop_price,
                    "reentry_extreme_price": s.reentry_extreme_price,
                    "position_size": s.position_size,
                    "total_realized_pnl": round(s.total_realized_pnl, 2),
                    "total_fees": round(s.total_fees, 4),
                    "active_order_cloid": s.active_order_cloid,
                    "stop_reason": s.stop_reason,
                    "last_error": s.last_error,
                }
                for s in strats
            }
        return {
            "type": "live_update",
            "timestamp": utcnow().isoformat(),
            "summary": summary,
            "strategies_live": live_map,
            "strategies_state": status_map,
        }
