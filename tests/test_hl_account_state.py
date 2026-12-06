from __future__ import annotations

import pytest

from app.exchange.hyperliquid_client import HyperliquidExchangeClient


class FakeInfo:
    def __init__(self, user_state_data, spot_state_data, abstraction="unifiedAccount", spot_meta_ctxs=None):
        self._user_state = user_state_data
        self._spot_state = spot_state_data
        self._abstraction = abstraction
        self._spot_meta_ctxs = spot_meta_ctxs or [{"tokens": [], "universe": []}, []]

    def user_state(self, address: str):
        return self._user_state

    def spot_user_state(self, address: str):
        return self._spot_state

    def query_user_abstraction_state(self, address: str):
        return self._abstraction

    def spot_meta_and_asset_ctxs(self):
        return self._spot_meta_ctxs


def _make_client(fake_info: FakeInfo) -> HyperliquidExchangeClient:
    c = HyperliquidExchangeClient(mode="MAINNET", account_address="0x1234567890abcdef1234567890abcdef12345678", api_secret_key="")
    c._info = fake_info
    return c


@pytest.mark.asyncio
async def test_unified_account_with_isolated_position_matches_real_hl_equity():
    """Reproduces the user's screenshot: 1 isolated ETH position ($4.86) + idle USDC ($15.00) in Unified Account."""
    fake = FakeInfo(
        abstraction="unifiedAccount",
        user_state_data={
            "marginSummary": {
                "accountValue": "4.86",
                "totalMarginUsed": "4.86",
                "totalNtlPos": "25.00",
                "totalRawUsd": "-20.14",
            },
            "withdrawable": "0.0",
            "assetPositions": [
                {
                    "position": {
                        "coin": "ETH",
                        "szi": "0.0179",
                        "entryPx": "1396.50",
                        "unrealizedPnl": "-0.14",
                        "marginUsed": "4.86",
                        "leverage": {"type": "isolated", "value": 5, "rawUsd": "-20.14"},
                        "liquidationPx": "1120.0",
                    }
                }
            ],
        },
        spot_state_data={
            "balances": [
                {"coin": "USDC", "token": 0, "total": "19.86", "hold": "4.86", "entryNtl": "0.0"}
            ]
        },
    )
    client = _make_client(fake)
    acct = await client.get_account_state(force=True)
    assert acct.account_mode == "UNIFIED"
    assert acct.equity == pytest.approx(19.86)
    assert acct.total_margin_used == pytest.approx(4.86)
    assert acct.available_balance == pytest.approx(15.00)
    assert acct.unrealized_pnl == pytest.approx(-0.14)
    assert "ETH" in acct.positions


@pytest.mark.asyncio
async def test_unified_account_flat_with_zero_positions():
    """Unified account with 0 open perp positions has perp accountValue=0 but full USDC in spotClearinghouseState."""
    fake = FakeInfo(
        abstraction="unifiedAccount",
        user_state_data={
            "marginSummary": {"accountValue": "0.0", "totalMarginUsed": "0.0"},
            "withdrawable": "0.0",
            "assetPositions": [],
        },
        spot_state_data={
            "balances": [
                {"coin": "USDC", "token": 0, "total": "341.80", "hold": "0.0", "entryNtl": "0.0"}
            ]
        },
    )
    client = _make_client(fake)
    acct = await client.get_account_state(force=True)
    assert acct.account_mode == "UNIFIED"
    assert acct.equity == pytest.approx(341.80)
    assert acct.available_balance == pytest.approx(341.80)
    assert acct.total_margin_used == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_unified_account_with_spot_tokens_and_portfolio_margin():
    fake = FakeInfo(
        abstraction="portfolioMargin",
        user_state_data={
            "marginSummary": {"accountValue": "200.0", "totalMarginUsed": "150.0"},
            "withdrawable": "0.0",
            "assetPositions": [],
        },
        spot_state_data={
            "portfolioMarginEnabled": True,
            "balances": [
                {"coin": "USDC", "token": 0, "total": "400.0", "hold": "-50.0", "spotHold": "20.0"},
                {"coin": "HYPE", "token": 150, "total": "10.0", "hold": "0.0"},
            ],
        },
        spot_meta_ctxs=[
            {
                "tokens": [{"index": 0, "name": "USDC"}, {"index": 150, "name": "HYPE"}],
                "universe": [{"tokens": [150, 0]}],
            },
            [{"midPx": "60.0"}],
        ],
    )
    client = _make_client(fake)
    acct = await client.get_account_state(force=True)
    assert acct.account_mode == "PORTFOLIO_MARGIN"
    assert acct.equity == pytest.approx(1000.0)  # 400 USDC + 10 * 60 HYPE
    assert acct.spot_equity == pytest.approx(600.0)
    assert acct.total_margin_used == pytest.approx(150.0)
    assert acct.available_balance == pytest.approx(230.0)  # 400 - 150 - 20


@pytest.mark.asyncio
async def test_standard_disabled_account_uses_perp_equity_and_reports_spot():
    fake = FakeInfo(
        abstraction="disabled",
        user_state_data={
            "marginSummary": {"accountValue": "17761.49", "totalMarginUsed": "3317.01"},
            "withdrawable": "14444.49",
            "assetPositions": [],
        },
        spot_state_data={
            "balances": [
                {"coin": "USDC", "token": 0, "total": "50.00", "hold": "0.0"}
            ]
        },
    )
    client = _make_client(fake)
    acct = await client.get_account_state(force=True)
    assert acct.account_mode == "STANDARD"
    assert acct.equity == pytest.approx(17761.49)
    assert acct.total_margin_used == pytest.approx(3317.01)
    assert acct.available_balance == pytest.approx(14444.49)
    assert acct.spot_equity == pytest.approx(50.00)
