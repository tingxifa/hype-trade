from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class CoinMeta:
    symbol: str
    sz_decimals: int = 2
    max_leverage: int = 20
    mark_price: float = 0.0


@dataclass
class Candle:
    timestamp_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class PositionInfo:
    symbol: str
    side: str  # LONG | SHORT
    size: float
    entry_price: float
    margin_used: float
    unrealized_pnl: float
    leverage: int
    margin_mode: str  # ISOLATED | CROSS
    liquidation_price: float | None = None


@dataclass
class AccountState:
    equity: float
    available_balance: float
    total_margin_used: float
    unrealized_pnl: float
    positions: dict[str, PositionInfo] = field(default_factory=dict)
    account_mode: str = "PAPER"  # PAPER | UNIFIED | PORTFOLIO_MARGIN | STANDARD
    spot_equity: float = 0.0


@dataclass
class OrderResult:
    cloid: str
    exchange_oid: str | None = None
    status: str = "FAILED"  # FILLED | OPEN | CANCELED | FAILED
    filled_size: float = 0.0
    avg_fill_price: float | None = None
    fee: float = 0.0
    error_message: str | None = None


class ExchangeClient(ABC):
    mode: str = "PAPER"

    @abstractmethod
    async def connect(self) -> None:
        ...

    @abstractmethod
    async def close(self) -> None:
        ...

    @abstractmethod
    async def get_coins_meta(self) -> dict[str, CoinMeta]:
        ...

    @abstractmethod
    async def get_all_mids(self) -> dict[str, float]:
        ...

    async def get_mid_price(self, symbol: str) -> float | None:
        mids = await self.get_all_mids()
        return mids.get(symbol.upper())

    async def get_best_bid_ask(self, symbol: str) -> tuple[float | None, float | None]:
        mid = await self.get_mid_price(symbol)
        return mid, mid

    async def get_candles(self, symbol: str, interval: str = "5m", limit: int = 25) -> list[Candle]:
        return []

    @abstractmethod
    async def get_account_state(self) -> AccountState:
        ...

    @abstractmethod
    async def set_leverage(self, symbol: str, leverage: int, margin_mode: str) -> None:
        ...

    @abstractmethod
    async def place_market_order(
        self,
        symbol: str,
        is_buy: bool,
        size: float,
        reduce_only: bool,
        slippage_pct: float,
        cloid: str,
    ) -> OrderResult:
        ...

    @abstractmethod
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
        ...

    @abstractmethod
    async def check_order_status(
        self, symbol: str, cloid: str, exchange_oid: str | None = None
    ) -> OrderResult:
        ...

    @abstractmethod
    async def cancel_order(
        self, symbol: str, cloid: str, exchange_oid: str | None = None
    ) -> bool:
        ...

    @abstractmethod
    async def test_connection(self) -> dict:
        ...
