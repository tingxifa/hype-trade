from __future__ import annotations

from datetime import datetime, timezone
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Strategy(Base):
    __tablename__ = "strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    side: Mapped[str] = mapped_column(String(10), nullable=False)  # LONG | SHORT
    margin_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="ISOLATED")  # ISOLATED | CROSS
    leverage: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    initial_margin: Mapped[float] = mapped_column(Float, nullable=False)
    current_margin: Mapped[float] = mapped_column(Float, nullable=False)
    locked_profit: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    # Rolling configuration
    roll_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="CLOSE_REOPEN")  # CLOSE_REOPEN | ADD_ON
    trigger_type: Mapped[str] = mapped_column(String(20), nullable=False, default="NET_ROE_PCT")  # PRICE_PCT | NET_ROE_PCT
    trigger_pct: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    profit_keep_ratio: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 0.0 - 0.95
    max_rolls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 0 = unlimited
    take_profit_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    take_profit_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 0 = disabled; e.g. 50.0 = +50% ROI
    on_take_profit: Mapped[str] = mapped_column(String(16), nullable=False, default="PAUSE")  # PAUSE | STOP

    # Order execution configuration
    order_type: Mapped[str] = mapped_column(String(20), nullable=False, default="MARKET")  # MARKET | LIMIT_OFFSET
    market_slippage_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    entry_offset_pct: Mapped[float] = mapped_column(Float, nullable=False, default=-0.5)
    exit_offset_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    limit_timeout_sec: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    limit_timeout_action: Mapped[str] = mapped_column(String(24), nullable=False, default="FALLBACK_MARKET")  # FALLBACK_MARKET | CANCEL_RETRY | WAIT

    # Risk & Stop-loss configuration
    stop_loss_type: Mapped[str] = mapped_column(String(20), nullable=False, default="ROE_PCT")  # NONE | ROE_PCT | PRICE_PCT
    stop_loss_pct: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    stop_loss_ref: Mapped[str] = mapped_column(String(16), nullable=False, default="ANCHOR")  # ANCHOR | ENTRY
    breakeven_trigger_roe_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 0 = off; e.g. 8.0 = move SL to breakeven at +8% ROE
    trailing_stop_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 0 = disabled
    max_drawdown_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 0 = disabled
    reversal_stop_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 0 = disabled; e.g. 20.0 = 20% trend reversal
    on_reversal: Mapped[str] = mapped_column(String(20), nullable=False, default="TREND_WAIT")  # TREND_WAIT | STOP
    trend_recovery_interval: Mapped[str] = mapped_column(String(8), nullable=False, default="1h")  # 15m | 1h | 4h
    trend_recovery_rebound_pct: Mapped[float] = mapped_column(Float, nullable=False, default=5.0)
    trend_recovery_reset_margin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    on_stop_loss: Mapped[str] = mapped_column(String(24), nullable=False, default="STOP")  # STOP | COOLDOWN_REOPEN
    cooldown_sec: Mapped[int] = mapped_column(Integer, nullable=False, default=30)

    # Smart re-entry after stop-loss
    reentry_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="REBOUND")  # REBOUND | CANDLE | HYBRID | BREAKOUT | TIMER
    reentry_rebound_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.8)
    reentry_candle_interval: Mapped[str] = mapped_column(String(8), nullable=False, default="5m")
    reentry_confirm_candles: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    reentry_require_ema: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    max_consecutive_losses: Mapped[int] = mapped_column(Integer, nullable=False, default=3)  # 0 = unlimited

    # Live runtime state
    trading_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER")  # PAPER | TESTNET | MAINNET
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="IDLE", index=True)
    current_roll_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consecutive_losses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    entry_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    roll_anchor_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_size: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    peak_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    strategy_peak_price: Mapped[float | None] = mapped_column(Float, nullable=True)  # lifetime favorable extreme for reversal stop
    last_stop_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    reentry_extreme_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    peak_equity: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_realized_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_fees: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    active_order_cloid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    cycles: Mapped[list["RollCycle"]] = relationship(back_populates="strategy", cascade="all, delete-orphan")
    orders: Mapped[list["OrderRecord"]] = relationship(back_populates="strategy", cascade="all, delete-orphan")


class RollCycle(Base):
    __tablename__ = "roll_cycles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[int] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False, index=True)
    round_no: Mapped[int] = mapped_column(Integer, nullable=False)
    roll_mode: Mapped[str] = mapped_column(String(20), nullable=False)
    side: Mapped[str] = mapped_column(String(10), nullable=False)
    leverage: Mapped[int] = mapped_column(Integer, nullable=False)
    margin_used: Mapped[float] = mapped_column(Float, nullable=False)
    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    size: Mapped[float] = mapped_column(Float, nullable=False)
    gross_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    fee: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    funding_fee: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    net_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    profit_locked: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    close_reason: Mapped[str] = mapped_column(String(32), nullable=False, default="OPEN")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    strategy: Mapped["Strategy"] = relationship(back_populates="cycles")


class OrderRecord(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[int | None] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"), nullable=True, index=True)
    cycle_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cloid: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    exchange_oid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)  # BUY | SELL
    order_type: Mapped[str] = mapped_column(String(16), nullable=False)  # MARKET | LIMIT
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    reduce_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    trigger_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    size: Mapped[float] = mapped_column(Float, nullable=False)
    filled_size: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    avg_fill_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    fee: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING", index=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    trading_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    strategy: Mapped["Strategy | None"] = relationship(back_populates="orders")


class AccountSnapshot(Base):
    __tablename__ = "account_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trading_mode: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    account_equity: Mapped[float] = mapped_column(Float, nullable=False)
    available_balance: Mapped[float] = mapped_column(Float, nullable=False)
    unrealized_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    realized_pnl_total: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_fees: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    active_strategies: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class EventLog(Base):
    __tablename__ = "event_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trading_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER", index=True)
    strategy_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO")  # INFO | WARN | ERROR
    event_type: Mapped[str] = mapped_column(String(48), nullable=False, default="SYSTEM")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class SystemSetting(Base):
    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
