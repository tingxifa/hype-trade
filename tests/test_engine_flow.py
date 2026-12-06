from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.database import Base, create_db_engine
from app.engine.trading_engine import TradingEngine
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

    # Case 2: Major trend reversal (-20% from lifetime peak) permanently STOPs even with COOLDOWN_REOPEN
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
