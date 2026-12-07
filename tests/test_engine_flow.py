from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.database import Base, create_db_engine
from app.engine.trading_engine import TradingEngine
from app.exchange.base import Candle
from app.exchange.paper import PaperExchangeClient
from app.models import OrderRecord, RollCycle, Strategy, utcnow


@pytest.fixture
def env(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    eng = create_db_engine(db_url)
    Base.metadata.create_all(bind=eng)
    sf = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    paper = PaperExchangeClient(initial_balance=10000.0, fetch_live_prices=False)
    paper.set_price_override("HYPE", 20.0)
    engine = TradingEngine(session_factory=sf, exchange_client=paper, fetch_live_prices=False)
    return sf, paper, engine


def _create_strategy(sf, **kwargs) -> int:
    defaults = dict(
        name="Test HYPE Roll",
        symbol="HYPE",
        side="LONG",
        margin_mode="ISOLATED",
        leverage=5,
        initial_margin=100.0,
        current_margin=100.0,
        peak_equity=100.0,
        roll_mode="CLOSE_REOPEN",
        trigger_type="NET_ROE_PCT",
        trigger_pct=10.0,
        profit_keep_ratio=0.0,
        max_rolls=0,
        order_type="MARKET",
        stop_loss_type="ROE_PCT",
        stop_loss_pct=10.0,
        trading_mode="PAPER",
        status="IDLE",
    )
    defaults.update(kwargs)
    with sf() as db:
        st = Strategy(**defaults)
        db.add(st)
        db.commit()
        db.refresh(st)
        return st.id


@pytest.mark.asyncio
async def test_close_reopen_compounding_rolls(env):
    sf, paper, engine = env
    sid = _create_strategy(sf, initial_margin=100.0, current_margin=100.0, leverage=5, trigger_type="NET_ROE_PCT", trigger_pct=10.0)

    await engine.start_strategy(sid)
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.position_size > 24.0  # ~500U / 20 = 25 HYPE

    # Pump +2.2% -> 5x leverage net ROE > 10% -> Roll #1
    paper.set_price_override("HYPE", 20.45)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.current_roll_count == 1
        assert st.current_margin > 109.0  # Compounded!
        assert st.entry_price >= 20.44

    # Pump another +2.2% -> Roll #2
    paper.set_price_override("HYPE", 20.92)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.current_roll_count == 2
        assert st.current_margin > 118.0
        cycles = db.scalars(select(RollCycle).where(RollCycle.strategy_id == sid)).all()
        assert len(cycles) == 3  # 2 closed rolls + 1 currently open

        # Verify current-round vs cumulative strategy metrics differ accurately
        paper.set_price_override("HYPE", 21.02)
        await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        m = engine.compute_strategy_live_metrics(st)
        assert 0.0 < m.round_pnl < 6.0  # small current round profit
        assert m.total_pnl > 20.0  # cumulative includes round 1 + round 2 + round 3
        assert m.total_roi_pct > 20.0


@pytest.mark.asyncio
async def test_short_price_pct_roll_and_profit_skim(env):
    sf, paper, engine = env
    sid = _create_strategy(
        sf,
        side="SHORT",
        trigger_type="PRICE_PCT",
        trigger_pct=2.0,
        profit_keep_ratio=0.3,
    )
    await engine.start_strategy(sid)

    # Price drops 2.1% -> triggers SHORT roll!
    paper.set_price_override("HYPE", 19.58)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.current_roll_count == 1
        assert st.locked_profit > 2.5  # ~30% of ~10U profit locked
        assert st.current_margin > 106.0  # ~70% reinvested


@pytest.mark.asyncio
async def test_addon_pyramiding_roll(env):
    sf, paper, engine = env
    sid = _create_strategy(
        sf,
        initial_margin=200.0,
        current_margin=200.0,
        peak_equity=200.0,
        margin_mode="CROSS",
        leverage=5,
        roll_mode="ADD_ON",
        trigger_type="PRICE_PCT",
        trigger_pct=2.0,
    )
    await engine.start_strategy(sid)
    with sf() as db:
        st = db.get(Strategy, sid)
        init_size = st.position_size
        init_entry = st.entry_price

    # Price rises 2.1% -> adds incremental position without closing old position
    paper.set_price_override("HYPE", 20.42)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.current_roll_count == 1
        assert st.position_size > init_size
        assert st.entry_price > init_entry  # weighted average shifted slightly up
        assert st.roll_anchor_price == pytest.approx(20.42, rel=1e-2)
        # Verify fees are much smaller than a close-and-reopen cycle
        assert st.total_fees < 0.6

    # Slight pullback after ADD_ON (price 20.30 < anchor 20.42, but > avg entry ~20.04):
    # Left (current round vs anchor) is negative, Right (cumulative vs avg entry) is positive!
    paper.set_price_override("HYPE", 20.30)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        m = engine.compute_strategy_live_metrics(st)
        assert m.round_pnl < 0  # below anchor 20.42
        assert m.total_pnl > 10.0  # above avg entry ~20.04
        assert m.total_roi_pct > 5.0


@pytest.mark.asyncio
async def test_limit_offset_order_fill_and_timeout_fallback(env):
    sf, paper, engine = env
    # Case 1: entry_offset_pct = -0.5% -> limit order at 19.90 fills when price dips to 19.89
    sid1 = _create_strategy(
        sf,
        order_type="LIMIT_OFFSET",
        entry_offset_pct=-0.5,
        limit_timeout_sec=120,
        limit_timeout_action="FALLBACK_MARKET",
    )
    await engine.start_strategy(sid1)

    with sf() as db:
        st = db.get(Strategy, sid1)
        assert st.status == "OPENING"
        assert st.active_order_cloid is not None
        ord_rec = db.scalar(select(OrderRecord).where(OrderRecord.cloid == st.active_order_cloid))
        assert ord_rec.status == "OPEN"
        assert ord_rec.limit_price == pytest.approx(19.9)

    # Price dips to 19.89 -> Maker limit fills!
    paper.set_price_override("HYPE", 19.89)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid1)
        assert st.status == "HOLDING"
        assert st.entry_price == pytest.approx(19.9)
        assert st.active_order_cloid is None

    # Close sid1 before testing Case 2 on same symbol
    await engine.manual_close_strategy(sid1)

    # Case 2: Timeout fallback to market
    paper.set_price_override("HYPE", 20.0)
    sid2 = _create_strategy(
        sf,
        order_type="LIMIT_OFFSET",
        entry_offset_pct=-1.0,  # 19.80
        limit_timeout_sec=10,
        limit_timeout_action="FALLBACK_MARKET",
    )
    await engine.start_strategy(sid2)
    with sf() as db:
        st = db.get(Strategy, sid2)
        assert st.status == "OPENING"
        ord_rec = db.scalar(select(OrderRecord).where(OrderRecord.cloid == st.active_order_cloid))
        # Backdate created_at to simulate timeout
        ord_rec.created_at = utcnow() - timedelta(seconds=30)
        db.commit()

    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid2)
        assert st.status == "HOLDING"
        assert st.entry_price == pytest.approx(20.0, rel=1e-2)


@pytest.mark.asyncio
async def test_stop_loss_roe_and_price_and_cooldown(env):
    sf, paper, engine = env
    # ROE -10% stop loss on 5x LONG -> triggers around -2% price drop
    sid = _create_strategy(
        sf,
        leverage=5,
        stop_loss_type="ROE_PCT",
        stop_loss_pct=10.0,
        on_stop_loss="COOLDOWN_REOPEN",
        reentry_mode="TIMER",
        cooldown_sec=30,
    )
    await engine.start_strategy(sid)

    paper.set_price_override("HYPE", 19.55)  # -2.25% -> ~-11.25% ROE
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "COOLDOWN"
        assert st.current_roll_count == 1  # Stop-loss counts as 1 completed roll round
        assert st.position_size == 0.0
        assert st.current_margin < 90.0
        # Fast-forward cooldown
        st.cooldown_until = utcnow() - timedelta(seconds=5)
        db.commit()

    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.position_size > 0
        cycles = db.scalars(select(RollCycle).where(RollCycle.strategy_id == sid).order_by(RollCycle.id)).all()
        assert [c.round_no for c in cycles] == [1, 2]


@pytest.mark.asyncio
async def test_trailing_stop_and_emergency_kill_switch(env):
    sf, paper, engine = env
    sid = _create_strategy(
        sf,
        trigger_type="PRICE_PCT",
        trigger_pct=50.0,  # high so trailing stop triggers first
        stop_loss_type="NONE",
        trailing_stop_pct=2.0,
    )
    await engine.start_strategy(sid)

    # Pump +10% to 22.0
    paper.set_price_override("HYPE", 22.0)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.peak_price == pytest.approx(22.0)

    # Pull back >2% to 21.50 -> triggers trailing stop in profit!
    paper.set_price_override("HYPE", 21.50)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "STOPPED"
        assert st.total_realized_pnl > 30.0

    # Test Emergency Stop All
    paper.set_price_override("HYPE", 20.0)
    sid2 = _create_strategy(sf, name="Emergency Target")
    await engine.start_strategy(sid2)
    res = await engine.emergency_stop_all()
    assert res["closed_strategies"] == 1
    with sf() as db:
        st2 = db.get(Strategy, sid2)
        assert st2.status == "STOPPED"
        assert st2.position_size == 0.0


@pytest.mark.asyncio
async def test_addon_anchor_stop_loss_locks_profits(env):
    """ADD_ON with stop_loss_ref='ANCHOR' raises stop-loss with each roll and locks profit on pullback."""
    sf, paper, engine = env
    sid = _create_strategy(
        sf,
        initial_margin=1000.0,
        current_margin=1000.0,
        peak_equity=1000.0,
        margin_mode="CROSS",
        leverage=5,
        roll_mode="ADD_ON",
        trigger_type="PRICE_PCT",
        trigger_pct=2.0,
        stop_loss_type="PRICE_PCT",
        stop_loss_pct=1.0,
        stop_loss_ref="ANCHOR",
    )
    await engine.start_strategy(sid)

    # 3 consecutive ADD_ON rolls: 20 -> 20.44 -> 20.90 -> 21.38
    for px in (20.44, 20.90, 21.38):
        paper.set_price_override("HYPE", px)
        await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.current_roll_count == 3
        assert st.roll_anchor_price == pytest.approx(21.38, rel=1e-2)

    # Pull back -1.1% from anchor 21.38 -> 21.14 (still way above entry ~20.15!)
    paper.set_price_override("HYPE", 21.14)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "STOPPED"
        assert st.position_size == 0.0
        # Profit is locked in (> $1,250) instead of giving it all back down to $900!
        assert st.current_margin > 1250.0
        assert st.total_realized_pnl > 250.0
        # Verify closing RollCycle obeys chain conservation: margin_used + net_pnl == remaining current_margin
        last_cycle = db.scalars(
            select(RollCycle).where(RollCycle.strategy_id == sid).order_by(RollCycle.id.desc())
        ).first()
        assert last_cycle is not None
        assert last_cycle.margin_used + last_cycle.net_pnl == pytest.approx(st.current_margin, abs=0.05)


@pytest.mark.asyncio
async def test_take_profit_pct_auto_pause_and_reversal_stop(env):
    """Tests cumulative profit % auto-pause AND major trend reversal permanent stop."""
    sf, paper, engine = env
    # Case 1: +25% cumulative ROI -> close & PAUSE
    sid1 = _create_strategy(
        sf,
        leverage=5,
        trigger_type="PRICE_PCT",
        trigger_pct=50.0,
        take_profit_pct=25.0,
        on_take_profit="PAUSE",
        stop_loss_type="NONE",
    )
    await engine.start_strategy(sid1)
    paper.set_price_override("HYPE", 21.10)  # +5.5% price -> ~+27.5% ROI
    await engine.tick()

    with sf() as db:
        st1 = db.get(Strategy, sid1)
        assert st1.status == "PAUSED"
        assert st1.position_size == 0.0
        assert st1.current_margin > 125.0

    # Case 2: Major trend reversal (-20% from lifetime peak) with on_reversal='STOP' permanently STOPs
    paper.set_price_override("HYPE", 20.0)
    sid2 = _create_strategy(
        sf,
        leverage=2,
        trigger_type="PRICE_PCT",
        trigger_pct=100.0,
        stop_loss_type="PRICE_PCT",
        stop_loss_pct=5.0,
        on_stop_loss="COOLDOWN_REOPEN",
        cooldown_sec=60,
        reversal_stop_pct=20.0,
        on_reversal="STOP",
    )
    await engine.start_strategy(sid2)
    # Price pumps to 25.0 -> strategy_peak_price becomes 25.0
    paper.set_price_override("HYPE", 25.0)
    await engine.tick()
    with sf() as db:
        assert db.get(Strategy, sid2).strategy_peak_price == pytest.approx(25.0)

    # Price reverses -20.5% from 25.0 -> 19.85 -> permanently STOPPED (not COOLDOWN!)
    paper.set_price_override("HYPE", 19.85)
    await engine.tick()
    with sf() as db:
        st2 = db.get(Strategy, sid2)
        assert st2.status == "STOPPED"
        assert st2.position_size == 0.0
        assert st2.cooldown_until is None


@pytest.mark.asyncio
async def test_paper_equity_conservation_across_addon_and_restart(env):
    """Verify Paper equity == initial + realized + unrealized across ADD_ON rolls, restart, and close."""
    sf, paper, engine = env
    sid = _create_strategy(
        sf,
        initial_margin=1000.0,
        current_margin=1000.0,
        peak_equity=1000.0,
        margin_mode="ISOLATED",
        leverage=5,
        roll_mode="ADD_ON",
        trigger_type="PRICE_PCT",
        trigger_pct=2.0,
        stop_loss_type="PRICE_PCT",
        stop_loss_pct=1.0,
        stop_loss_ref="ANCHOR",
    )
    await engine.start_strategy(sid)

    for px in (20.44, 20.90, 21.38):
        paper.set_price_override("HYPE", px)
        await engine.tick()
        summary = await engine.get_dashboard_summary()
        expected_eq = 10000.0 + summary["total_realized_pnl"] + summary["unrealized_pnl"]
        assert summary["account_equity"] == pytest.approx(expected_eq, abs=0.05)

    # Simulate full server restart with a brand new PaperExchangeClient + reconcile
    paper2 = PaperExchangeClient(initial_balance=10000.0, fetch_live_prices=False)
    paper2.set_price_override("HYPE", 21.38)
    engine2 = TradingEngine(session_factory=sf, exchange_client=paper2, fetch_live_prices=False)
    await engine2._reconcile_on_startup()
    summary_after_restart = await engine2.get_dashboard_summary()
    expected_after_restart = 10000.0 + summary_after_restart["total_realized_pnl"] + summary_after_restart["unrealized_pnl"]
    assert summary_after_restart["account_equity"] == pytest.approx(expected_after_restart, abs=0.05)

    # Now close via stop-loss pullback and verify zero phantom money!
    paper2.set_price_override("HYPE", 21.14)
    await engine2.tick()
    final_summary = await engine2.get_dashboard_summary()
    assert final_summary["unrealized_pnl"] == pytest.approx(0.0, abs=0.01)
    assert final_summary["total_margin_used"] == pytest.approx(0.0, abs=0.01)
    assert final_summary["account_equity"] == pytest.approx(10000.0 + final_summary["total_realized_pnl"], abs=0.05)


@pytest.mark.asyncio
async def test_smart_reentry_rebound_anti_falling_knife_and_circuit_breaker(env):
    """REBOUND waits out falling knife, reopens on rebound, and triggers circuit breaker on consecutive losses."""
    sf, paper, engine = env
    sid = _create_strategy(
        sf,
        leverage=5,
        stop_loss_type="PRICE_PCT",
        stop_loss_pct=2.0,
        on_stop_loss="COOLDOWN_REOPEN",
        reentry_mode="REBOUND",
        reentry_rebound_pct=0.8,
        cooldown_sec=0,
        max_consecutive_losses=2,
    )
    await engine.start_strategy(sid)

    # Loss #1: price drops -2.25% to 19.55 -> stops out & enters stabilization watch
    paper.set_price_override("HYPE", 19.55)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "COOLDOWN"
        assert st.consecutive_losses == 1
        assert st.last_stop_price == pytest.approx(19.55, rel=1e-2)

    # Falling knife: price keeps crashing 19.00 -> 18.50 -> MUST NOT reopen!
    for px in (19.00, 18.50):
        paper.set_price_override("HYPE", px)
        await engine.tick()
        with sf() as db:
            st = db.get(Strategy, sid)
            assert st.status == "COOLDOWN"
            assert st.reentry_extreme_price == pytest.approx(px)

    # Rebound +0.9% from 18.50 -> 18.67 -> confirms stabilization & reopens!
    paper.set_price_override("HYPE", 18.67)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.entry_price == pytest.approx(18.67, rel=1e-2)

    # Loss #2: drops -2.5% to 18.20 -> hits max_consecutive_losses=2 -> enters TREND_WAIT (15m cooldown + auto-scan)!
    paper.set_price_override("HYPE", 18.20)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.consecutive_losses == 2
        assert st.status == "TREND_WAIT"
        assert st.cooldown_until is not None
        assert st.stop_reason and "熔断" in st.stop_reason

    # During mandatory 15m cooldown, even a strong rally MUST NOT wake prematurely
    paper.set_price_override("HYPE", 19.00)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "TREND_WAIT"

    # Expire cooldown and feed favorable 15m candles + strong reclaim (> +1.5% above 18.20 -> 18.60) -> Track B auto-wakes!
    from datetime import datetime, timedelta, timezone
    from app.exchange.base import Candle

    with sf() as db:
        st = db.get(Strategy, sid)
        st.cooldown_until = datetime.now(timezone.utc) - timedelta(seconds=5)
        db.commit()

    async def _fake_15m_candles(symbol: str, interval: str = "15m", limit: int = 30):
        return [
            Candle(timestamp_ms=1000 * i, open=18.30, high=18.70, low=18.25, close=18.60, volume=100.0)
            for i in range(1, 26)
        ]

    paper.get_candles = _fake_15m_candles
    paper.set_price_override("HYPE", 18.60)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.consecutive_losses == 0
        assert st.stop_reason is None

    # Manual pause MUST stay PAUSED forever (never auto-wakes)
    await engine.pause_strategy(sid)
    paper.set_price_override("HYPE", 19.50)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "PAUSED"


@pytest.mark.asyncio
async def test_smart_reentry_candle_hybrid_and_breakout(env):
    """Tests real OHLC candle + EMA7 stabilization and fake-breakdown BREAKOUT reclaim."""
    sf, paper, engine = env
    # Case 1: HYBRID (rebound + 2 green candles above EMA7)
    sid1 = _create_strategy(
        sf,
        leverage=5,
        stop_loss_type="PRICE_PCT",
        stop_loss_pct=2.0,
        on_stop_loss="COOLDOWN_REOPEN",
        reentry_mode="HYBRID",
        reentry_rebound_pct=0.5,
        reentry_candle_interval="5m",
        reentry_confirm_candles=2,
        reentry_require_ema=True,
        cooldown_sec=0,
    )
    await engine.start_strategy(sid1)
    paper.set_price_override("HYPE", 19.50)
    await engine.tick()

    # Bearish red candles even though price rebounds slightly -> MUST STAY IN COOLDOWN
    red_candles = [
        Candle(1, 20.2, 20.3, 19.9, 20.0),
        Candle(2, 20.0, 20.0, 19.6, 19.7),
        Candle(3, 19.7, 19.7, 19.4, 19.5),
    ]
    paper.set_candles_override("HYPE", red_candles)
    paper.set_price_override("HYPE", 19.65)  # +0.77% rebound, but candles are red
    await engine.tick()
    with sf() as db:
        assert db.get(Strategy, sid1).status == "COOLDOWN"

    # Now 2 consecutive green candles closing above EMA7 -> triggers HYBRID reopen!
    green_candles = [
        Candle(1, 20.0, 20.0, 19.5, 19.6),
        Candle(2, 19.6, 19.6, 19.4, 19.45),
        Candle(3, 19.45, 19.65, 19.44, 19.62),  # green #1
        Candle(4, 19.62, 19.85, 19.60, 19.82),  # green #2 above EMA7
    ]
    paper.set_candles_override("HYPE", green_candles)
    paper.set_price_override("HYPE", 19.85)
    await engine.tick()
    with sf() as db:
        assert db.get(Strategy, sid1).status == "HOLDING"

    await engine.manual_close_strategy(sid1)

    # Case 2: BREAKOUT reclaim of stop-loss price
    paper.set_price_override("HYPE", 20.0)
    sid2 = _create_strategy(
        sf,
        leverage=5,
        stop_loss_type="PRICE_PCT",
        stop_loss_pct=2.0,
        on_stop_loss="COOLDOWN_REOPEN",
        reentry_mode="BREAKOUT",
        reentry_rebound_pct=0.5,
        cooldown_sec=0,
    )
    await engine.start_strategy(sid2)
    paper.set_price_override("HYPE", 19.50)  # stop-loss at ~19.50
    await engine.tick()
    paper.set_price_override("HYPE", 19.20)  # still below stop price
    await engine.tick()
    with sf() as db:
        assert db.get(Strategy, sid2).status == "COOLDOWN"

    paper.set_price_override("HYPE", 19.65)  # reclaimed +0.77% above 19.50 -> reopens!
    await engine.tick()
    with sf() as db:
        assert db.get(Strategy, sid2).status == "HOLDING"


@pytest.mark.asyncio
async def test_macro_trend_wait_hibernation_and_auto_wake(env):
    """Major reversal (-20%) enters TREND_WAIT hibernation, ignores dead-cat bounce, auto-wakes on 1h EMA7>EMA20 recovery."""
    sf, paper, engine = env
    sid = _create_strategy(
        sf,
        leverage=2,
        trigger_type="PRICE_PCT",
        trigger_pct=100.0,
        stop_loss_type="NONE",
        reversal_stop_pct=20.0,
        on_reversal="TREND_WAIT",
        trend_recovery_interval="1h",
        trend_recovery_rebound_pct=5.0,
    )
    await engine.start_strategy(sid)

    # Pump to 25.0, then crash -20.6% to 19.85 -> closes & enters TREND_WAIT
    paper.set_price_override("HYPE", 25.0)
    await engine.tick()
    paper.set_price_override("HYPE", 19.85)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "TREND_WAIT"
        assert st.position_size == 0.0
        assert st.reentry_extreme_price == pytest.approx(19.85, rel=1e-2)

    # Keeps crashing to 18.00 with bearish 1h candles (EMA7 < EMA20)
    bear_1h = [Candle(i, 24.0 - i * 0.25, 24.1 - i * 0.25, 23.7 - i * 0.25, 23.8 - i * 0.25) for i in range(25)]
    paper.set_candles_override("HYPE", bear_1h)
    paper.set_price_override("HYPE", 18.00)
    await engine.tick()
    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "TREND_WAIT"
        assert st.reentry_extreme_price == pytest.approx(18.00)

    # Dead-cat bounce +6.7% to 19.20, BUT 1h EMA7 is still below EMA20 -> MUST STAY HIBERNATING!
    paper.set_price_override("HYPE", 19.20)
    await engine.tick()
    with sf() as db:
        assert db.get(Strategy, sid).status == "TREND_WAIT"

    # Macro uptrend recovery: 1h candles turn bullish with EMA7 > EMA20 and price >= EMA20 -> AUTO-WAKE!
    bull_1h = [Candle(i, 18.0 + i * 0.12, 18.2 + i * 0.12, 17.9 + i * 0.12, 18.15 + i * 0.12) for i in range(25)]
    paper.set_candles_override("HYPE", bull_1h)
    paper.set_price_override("HYPE", 21.20)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.position_size > 0
        assert st.stop_reason is None
        assert st.strategy_peak_price == pytest.approx(21.20)


@pytest.mark.asyncio
async def test_addon_small_notional_falls_back_to_close_reopen(env):
    """When ADD_ON incremental notional < $10, automatically falls back to CLOSE_REOPEN roll with exact equity."""
    sf, paper, engine = env
    # Small margin ($30) * 5x = $150 notional. +5% ROE -> +$1.50 profit -> $1.50 * 5 = $7.50 < $10!
    sid = _create_strategy(
        sf,
        initial_margin=30.0,
        leverage=5,
        roll_mode="ADD_ON",
        trigger_type="NET_ROE_PCT",
        trigger_pct=5.0,
    )
    await engine.start_strategy(sid)

    # Price rises +1.1% (20.0 -> 20.22) -> ROE ~ +5.5% -> profit ~$1.65 -> add notional ~$8.25 < $10 -> fallback ROLLING_CLOSE!
    paper.set_price_override("HYPE", 20.22)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.roll_mode == "ADD_ON"  # keeps ADD_ON mode for future larger rounds
        assert st.current_roll_count == 1
        assert st.current_margin > 31.0  # profits compounded into next round margin!
        assert st.entry_price == pytest.approx(20.22, rel=1e-2)

    summary = await engine.get_dashboard_summary()
    expected_eq = 10000.0 + summary["total_realized_pnl"] + summary["unrealized_pnl"]
    assert summary["account_equity"] == pytest.approx(expected_eq, abs=0.05)


@pytest.mark.asyncio
async def test_maker_chase_fee_savings_and_zero_fee_breakeven_lock(env):
    """Tests MAKER_CHASE (Post-Only ALO Maker 0.015% fee) and zero-fee breakeven stop-loss protection."""
    sf, paper, engine = env
    sid = _create_strategy(
        sf,
        initial_margin=100.0,
        leverage=5,
        roll_mode="CLOSE_REOPEN",
        trigger_type="NET_ROE_PCT",
        trigger_pct=15.0,
        order_type="MAKER_CHASE",
        stop_loss_type="ROE_PCT",
        stop_loss_pct=8.0,
        breakeven_trigger_roe_pct=8.0,
        on_stop_loss="COOLDOWN_REOPEN",
    )
    await engine.start_strategy(sid)

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        # Maker fee = 500 * 0.00015 = $0.075 (1/3 of Taker $0.225!)
        assert st.total_fees == pytest.approx(0.075, abs=0.01)
        m0 = engine.compute_strategy_live_metrics(st)
        assert m0.breakeven_active is False

    # Price rises +1.8% (20.0 -> 20.36) -> ROE = +9.0% >= 8.0% -> zero-fee breakeven locks in!
    paper.set_price_override("HYPE", 20.36)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "HOLDING"
        assert st.current_roll_count == 0  # did NOT waste fees rolling yet!
        m1 = engine.compute_strategy_live_metrics(st)
        assert m1.breakeven_active is True
        assert m1.breakeven_price is not None and m1.breakeven_price > 20.0
        assert m1.stop_loss_price == m1.breakeven_price

    # Price pulls back to 20.01 (below breakeven ~20.024) -> exits at breakeven with 0 loss streak!
    paper.set_price_override("HYPE", 20.01)
    await engine.tick()

    with sf() as db:
        st = db.get(Strategy, sid)
        assert st.status == "COOLDOWN"
        assert st.consecutive_losses == 0  # breakeven exit is not a losing trade!
        assert st.current_margin >= 99.5  # principal preserved instead of losing -8% ($8)!
