from __future__ import annotations

import pytest

from app.engine.calculator import (
    calc_est_liquidation_price,
    calc_limit_offset_price,
    calc_stop_loss_price,
    round_price_hl,
    round_size_hl,
    simulate_rolling_preview,
)


def test_rounding_rules():
    assert round_size_hl(12.3499, 2) == 12.34
    assert round_size_hl(0.00459, 4) == 0.0045
    assert round_price_hl(22.123456, 2) == 22.123
    assert round_price_hl(95123.45, 5) == 95123.0


def test_limit_offset_price():
    assert calc_limit_offset_price(20.0, -0.5, 2) == pytest.approx(19.9)
    assert calc_limit_offset_price(20.0, 0.5, 2) == pytest.approx(20.1)


def test_stop_loss_and_liquidation_warning():
    # 5x LONG at 20 -> 10% ROE stop-loss = 2% price drop -> 19.60 (safe above liq ~16.10)
    sl_roe = calc_stop_loss_price("LONG", 20.0, 5, "ROE_PCT", 10.0, 2)
    assert sl_roe == pytest.approx(19.6)

    # 10x LONG at 20 -> 10% PRICE stop-loss = 18.00, while est liq is ~18.10 -> triggers warning!
    liq = calc_est_liquidation_price("LONG", 20.0, 10)
    assert liq > 18.0
    preview = simulate_rolling_preview(
        side="LONG",
        initial_margin=100.0,
        leverage=10,
        roll_mode="CLOSE_REOPEN",
        trigger_type="NET_ROE_PCT",
        trigger_pct=10.0,
        profit_keep_ratio=0.0,
        order_type="MARKET",
        stop_loss_type="PRICE_PCT",
        stop_loss_pct=10.0,
        reference_price=20.0,
    )
    assert any("强平价" in w for w in preview["warnings"])


def test_addon_saves_fees_vs_close_reopen():
    p_close = simulate_rolling_preview(
        side="LONG",
        initial_margin=100.0,
        leverage=5,
        roll_mode="CLOSE_REOPEN",
        trigger_type="PRICE_PCT",
        trigger_pct=2.0,
        profit_keep_ratio=0.0,
        order_type="MARKET",
        stop_loss_type="ROE_PCT",
        stop_loss_pct=10.0,
        reference_price=20.0,
    )
    p_addon = simulate_rolling_preview(
        side="LONG",
        initial_margin=100.0,
        leverage=5,
        roll_mode="ADD_ON",
        trigger_type="PRICE_PCT",
        trigger_pct=2.0,
        profit_keep_ratio=0.0,
        order_type="MARKET",
        stop_loss_type="ROE_PCT",
        stop_loss_pct=10.0,
        reference_price=20.0,
    )
    assert p_addon["total_fees_10_rounds"] < p_close["total_fees_10_rounds"] * 0.25
    assert p_addon["final_equity_10_rounds"] > p_close["final_equity_10_rounds"]
