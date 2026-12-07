from __future__ import annotations

from datetime import datetime
from typing import Literal
from pydantic import BaseModel, Field, field_validator


SideType = Literal["LONG", "SHORT"]
MarginModeType = Literal["ISOLATED", "CROSS"]
RollModeType = Literal["CLOSE_REOPEN", "ADD_ON"]
TriggerType = Literal["PRICE_PCT", "NET_ROE_PCT"]
OrderModeType = Literal["MARKET", "LIMIT_OFFSET", "MAKER_CHASE"]
TimeoutActionType = Literal["FALLBACK_MARKET", "CANCEL_RETRY", "WAIT"]
StopLossType = Literal["NONE", "ROE_PCT", "PRICE_PCT"]
StopLossRefType = Literal["ANCHOR", "ENTRY"]
OnStopLossType = Literal["STOP", "COOLDOWN_REOPEN"]
OnReversalType = Literal["TREND_WAIT", "STOP"]
OnTakeProfitType = Literal["PAUSE", "STOP"]
ReentryModeType = Literal["REBOUND", "CANDLE", "HYBRID", "BREAKOUT", "TIMER"]
CandleIntervalType = Literal["1m", "3m", "5m", "15m", "1h", "4h"]
TrendIntervalType = Literal["15m", "1h", "4h"]
TradingModeType = Literal["PAPER", "TESTNET", "MAINNET"]


class StrategyBase(BaseModel):
    name: str = Field("", max_length=120)
    symbol: str = Field(..., min_length=1, max_length=32)
    side: SideType = "LONG"
    margin_mode: MarginModeType = "ISOLATED"
    leverage: int = Field(5, ge=1, le=50)
    initial_margin: float = Field(100.0, gt=0)

    # Rolling config
    roll_mode: RollModeType = "CLOSE_REOPEN"
    trigger_type: TriggerType = "NET_ROE_PCT"
    trigger_pct: float = Field(10.0, gt=0, le=1000)
    profit_keep_ratio: float = Field(0.0, ge=0.0, le=0.95)
    max_rolls: int = Field(0, ge=0, le=10000)
    take_profit_equity: float | None = Field(None, gt=0)
    take_profit_pct: float = Field(0.0, ge=0.0, le=100000.0)
    on_take_profit: OnTakeProfitType = "PAUSE"

    # Order execution config
    order_type: OrderModeType = "MARKET"
    market_slippage_pct: float = Field(0.5, ge=0.05, le=10.0)
    entry_offset_pct: float = Field(-0.5, ge=-20.0, le=20.0)
    exit_offset_pct: float = Field(0.0, ge=-20.0, le=20.0)
    limit_timeout_sec: int = Field(60, ge=0, le=86400)
    limit_timeout_action: TimeoutActionType = "FALLBACK_MARKET"

    # Risk & stop-loss config
    stop_loss_type: StopLossType = "ROE_PCT"
    stop_loss_pct: float = Field(10.0, ge=0.0, le=500.0)
    stop_loss_ref: StopLossRefType = "ANCHOR"
    breakeven_trigger_roe_pct: float = Field(0.0, ge=0.0, le=500.0)
    trailing_stop_pct: float = Field(0.0, ge=0.0, le=100.0)
    max_drawdown_pct: float = Field(0.0, ge=0.0, le=99.0)
    reversal_stop_pct: float = Field(0.0, ge=0.0, le=99.0)
    on_reversal: OnReversalType = "TREND_WAIT"
    trend_recovery_interval: TrendIntervalType = "1h"
    trend_recovery_rebound_pct: float = Field(5.0, ge=0.0, le=50.0)
    trend_recovery_reset_margin: bool = False
    on_stop_loss: OnStopLossType = "STOP"
    cooldown_sec: int = Field(30, ge=0, le=86400)
    reentry_mode: ReentryModeType = "REBOUND"
    reentry_rebound_pct: float = Field(0.8, ge=0.05, le=50.0)
    reentry_candle_interval: CandleIntervalType = "5m"
    reentry_confirm_candles: int = Field(2, ge=1, le=5)
    reentry_require_ema: bool = True
    max_consecutive_losses: int = Field(3, ge=0, le=50)

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, v: str) -> str:
        return v.strip().upper().replace("-USD", "").replace("/USD", "").replace("-PERP", "")


class StrategyCreate(StrategyBase):
    auto_start: bool = False


class StrategyUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    margin_mode: MarginModeType | None = None
    leverage: int | None = Field(None, ge=1, le=50)
    initial_margin: float | None = Field(None, gt=0)
    roll_mode: RollModeType | None = None
    trigger_type: TriggerType | None = None
    trigger_pct: float | None = Field(None, gt=0, le=1000)
    profit_keep_ratio: float | None = Field(None, ge=0.0, le=0.95)
    max_rolls: int | None = Field(None, ge=0, le=10000)
    take_profit_equity: float | None = None
    take_profit_pct: float | None = Field(None, ge=0.0, le=100000.0)
    on_take_profit: OnTakeProfitType | None = None

    order_type: OrderModeType | None = None
    market_slippage_pct: float | None = Field(None, ge=0.05, le=10.0)
    entry_offset_pct: float | None = Field(None, ge=-20.0, le=20.0)
    exit_offset_pct: float | None = Field(None, ge=-20.0, le=20.0)
    limit_timeout_sec: int | None = Field(None, ge=0, le=86400)
    limit_timeout_action: TimeoutActionType | None = None

    stop_loss_type: StopLossType | None = None
    stop_loss_pct: float | None = Field(None, ge=0.0, le=500.0)
    stop_loss_ref: StopLossRefType | None = None
    breakeven_trigger_roe_pct: float | None = Field(None, ge=0.0, le=500.0)
    trailing_stop_pct: float | None = Field(None, ge=0.0, le=100.0)
    max_drawdown_pct: float | None = Field(None, ge=0.0, le=99.0)
    reversal_stop_pct: float | None = Field(None, ge=0.0, le=99.0)
    on_reversal: OnReversalType | None = None
    trend_recovery_interval: TrendIntervalType | None = None
    trend_recovery_rebound_pct: float | None = Field(None, ge=0.0, le=50.0)
    trend_recovery_reset_margin: bool | None = None
    on_stop_loss: OnStopLossType | None = None
    cooldown_sec: int | None = Field(None, ge=0, le=86400)
    reentry_mode: ReentryModeType | None = None
    reentry_rebound_pct: float | None = Field(None, ge=0.05, le=50.0)
    reentry_candle_interval: CandleIntervalType | None = None
    reentry_confirm_candles: int | None = Field(None, ge=1, le=5)
    reentry_require_ema: bool | None = None
    max_consecutive_losses: int | None = Field(None, ge=0, le=50)


class StrategyLiveMetrics(BaseModel):
    current_price: float | None = None
    unrealized_pnl: float = 0.0
    unrealized_roe_pct: float = 0.0
    round_pnl: float = 0.0
    round_roe_pct: float = 0.0
    total_pnl: float = 0.0
    total_roi_pct: float = 0.0
    price_change_pct: float = 0.0
    next_roll_price: float | None = None
    stop_loss_price: float | None = None
    breakeven_active: bool = False
    breakeven_price: float | None = None
    trailing_stop_price: float | None = None
    reversal_stop_price: float | None = None
    est_liq_price: float | None = None
    roll_progress_pct: float = 0.0
    stop_loss_progress_pct: float = 0.0
    reentry_trigger_price: float | None = None
    reentry_progress_pct: float = 0.0
    reentry_status_text: str = ""
    reentry_candle_summary: str = ""
    total_equity: float = 0.0
    notional_value: float = 0.0


class StrategyOut(StrategyBase):
    id: int
    trading_mode: str
    current_margin: float
    locked_profit: float
    status: str
    current_roll_count: int
    consecutive_losses: int
    entry_price: float | None
    roll_anchor_price: float | None
    position_size: float
    peak_price: float | None
    strategy_peak_price: float | None
    last_stop_price: float | None
    reentry_extreme_price: float | None
    peak_equity: float
    total_realized_pnl: float
    total_fees: float
    active_order_cloid: str | None
    cooldown_until: datetime | None
    stop_reason: str | None = None
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    live: StrategyLiveMetrics = Field(default_factory=StrategyLiveMetrics)

    model_config = {"from_attributes": True}


class RollCycleOut(BaseModel):
    id: int
    strategy_id: int
    round_no: int
    roll_mode: str
    side: str
    leverage: int
    margin_used: float
    entry_price: float
    exit_price: float | None
    size: float
    gross_pnl: float
    fee: float
    funding_fee: float
    net_pnl: float
    profit_locked: float
    close_reason: str
    opened_at: datetime
    closed_at: datetime | None

    model_config = {"from_attributes": True}


class OrderOut(BaseModel):
    id: int
    strategy_id: int | None
    cycle_id: int | None
    cloid: str
    exchange_oid: str | None
    symbol: str
    side: str
    order_type: str
    action: str
    reduce_only: bool
    limit_price: float | None
    trigger_price: float | None
    size: float
    filled_size: float
    avg_fill_price: float | None
    fee: float
    status: str
    error_message: str | None
    trading_mode: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class EventLogOut(BaseModel):
    id: int
    trading_mode: str
    strategy_id: int | None
    level: str
    event_type: str
    message: str
    created_at: datetime

    model_config = {"from_attributes": True}


class PreviewRequest(BaseModel):
    symbol: str = "HYPE"
    side: SideType = "LONG"
    initial_margin: float = Field(100.0, gt=0)
    leverage: int = Field(5, ge=1, le=50)
    roll_mode: RollModeType = "CLOSE_REOPEN"
    trigger_type: TriggerType = "NET_ROE_PCT"
    trigger_pct: float = Field(10.0, gt=0)
    profit_keep_ratio: float = Field(0.0, ge=0.0, le=0.95)
    order_type: OrderModeType = "MARKET"
    stop_loss_type: StopLossType = "ROE_PCT"
    stop_loss_pct: float = Field(10.0, ge=0.0)
    reference_price: float = Field(20.0, gt=0)


class SettingsUpdate(BaseModel):
    trading_mode: TradingModeType | None = None
    paper_initial_balance: float | None = Field(None, gt=0)
    # In-UI API Wallet configuration (per environment)
    testnet_account_address: str | None = None
    testnet_api_secret_key: str | None = None
    clear_testnet_secret: bool | None = None
    mainnet_account_address: str | None = None
    mainnet_api_secret_key: str | None = None
    clear_mainnet_secret: bool | None = None
    # Notification & engine
    webhook_url: str | None = None
    webhook_type: Literal["GENERIC", "TELEGRAM", "FEISHU", "DINGTALK"] | None = None
    telegram_chat_id: str | None = None
    notify_on_roll: bool | None = None
    notify_on_stop_loss: bool | None = None
    notify_on_error: bool | None = None
    poll_interval_ms: int | None = Field(None, ge=100, le=10000)


class PaperPriceOverride(BaseModel):
    symbol: str
    price: float = Field(..., gt=0)
