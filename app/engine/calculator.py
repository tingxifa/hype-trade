from __future__ import annotations

import math
from dataclasses import dataclass

# Hyperliquid standard tier fee rates
DEFAULT_TAKER_FEE_RATE = 0.00045  # 0.045%
DEFAULT_MAKER_FEE_RATE = 0.00015  # 0.015%
DEFAULT_MAINTENANCE_MARGIN_RATE = 0.005  # 0.5% approx for standard perps


def round_size_hl(size: float, sz_decimals: int) -> float:
    """Truncate size to Hyperliquid szDecimals precision to avoid exceeding margin."""
    if size <= 0:
        return 0.0
    factor = 10 ** max(0, sz_decimals)
    return math.floor(size * factor) / factor


def round_price_hl(price: float, sz_decimals: int = 2) -> float:
    """
    Hyperliquid perp price tick rule:
    - Up to 5 significant figures
    - Up to (6 - szDecimals) decimal places
    - Integer prices are always allowed
    """
    if price <= 0:
        return 0.0
    max_decimals = max(0, 6 - sz_decimals)
    if price >= 100_000:
        return round(price)
    # 5 significant figures
    sig_decimals = 5 - 1 - int(math.floor(math.log10(abs(price))))
    decimals = max(0, min(max_decimals, sig_decimals))
    return round(price, decimals)


def calc_unrealized_pnl(side: str, entry_price: float, current_price: float, size: float) -> float:
    if size <= 0 or entry_price <= 0 or current_price <= 0:
        return 0.0
    if side == "LONG":
        return (current_price - entry_price) * size
    return (entry_price - current_price) * size


def calc_favorable_price_change_pct(side: str, anchor_price: float, current_price: float) -> float:
    """Positive when price moves in favor of side; negative when adverse."""
    if anchor_price <= 0 or current_price <= 0:
        return 0.0
    if side == "LONG":
        return ((current_price - anchor_price) / anchor_price) * 100.0
    return ((anchor_price - current_price) / anchor_price) * 100.0


def calc_est_liquidation_price(
    side: str,
    entry_price: float,
    leverage: int,
    maintenance_margin_rate: float = DEFAULT_MAINTENANCE_MARGIN_RATE,
) -> float:
    """Approximate isolated margin liquidation price."""
    if entry_price <= 0 or leverage <= 0:
        return 0.0
    liq_move = (1.0 / leverage) - maintenance_margin_rate
    liq_move = max(0.005, liq_move)
    if side == "LONG":
        return max(0.0, entry_price * (1.0 - liq_move))
    return entry_price * (1.0 + liq_move)


def calc_limit_offset_price(base_price: float, offset_pct: float, sz_decimals: int = 2) -> float:
    """
    offset_pct = -0.5 means 0.5% below base_price
    offset_pct = +0.5 means 0.5% above base_price
    """
    raw = base_price * (1.0 + offset_pct / 100.0)
    return round_price_hl(max(raw, 1e-8), sz_decimals)


def get_fee_rate(order_type: str) -> float:
    return DEFAULT_MAKER_FEE_RATE if order_type in ("LIMIT_OFFSET", "MAKER_CHASE") else DEFAULT_TAKER_FEE_RATE


def calc_net_roe_pct(
    side: str,
    entry_price: float,
    current_price: float,
    size: float,
    margin: float,
    fee_rate: float,
    roll_mode: str = "CLOSE_REOPEN",
) -> tuple[float, float, float]:
    """
    Returns (gross_pnl, est_round_trip_fee, net_roe_pct).
    For CLOSE_REOPEN: accounts for both opening fee and closing fee on current notional.
    For ADD_ON: accounts for opening fee on current notional.
    """
    if margin <= 0 or size <= 0 or entry_price <= 0:
        return 0.0, 0.0, 0.0
    gross = calc_unrealized_pnl(side, entry_price, current_price, size)
    open_fee = entry_price * size * fee_rate
    close_fee = (current_price * size * fee_rate) if roll_mode == "CLOSE_REOPEN" else 0.0
    est_fee = open_fee + close_fee
    net_pnl = gross - est_fee
    roe_pct = (net_pnl / margin) * 100.0
    return gross, est_fee, roe_pct


def calc_next_roll_price(
    side: str,
    anchor_price: float,
    entry_price: float,
    leverage: int,
    trigger_type: str,
    trigger_pct: float,
    roll_mode: str,
    order_type: str,
    margin: float = 100.0,
    size: float = 0.0,
    sz_decimals: int = 2,
) -> float:
    """Estimate exact price that will trigger the next roll."""
    if anchor_price <= 0 or entry_price <= 0 or leverage <= 0:
        return 0.0
    direction = 1.0 if side == "LONG" else -1.0

    if trigger_type == "PRICE_PCT":
        target = anchor_price * (1.0 + direction * (trigger_pct / 100.0))
        return round_price_hl(max(target, 1e-8), sz_decimals)

    # NET_ROE_PCT
    fee_rate = get_fee_rate(order_type)
    # Approximate required price move on current position to reach trigger_pct net ROE
    # If ADD_ON and we have an existing position, base delta on anchor_price increment
    if roll_mode == "ADD_ON" and size > 0 and anchor_price != entry_price:
        # Incremental profit needed from anchor_price = margin * trigger_pct/100
        # Using current size: delta_p * size = margin * trigger_pct / 100
        needed_pnl = margin * (trigger_pct / 100.0)
        delta_p = needed_pnl / size
        target = anchor_price + direction * delta_p
        return round_price_hl(max(target, 1e-8), sz_decimals)

    fee_multiplier = 2.0 if roll_mode == "CLOSE_REOPEN" else 1.0
    required_price_move = (trigger_pct / 100.0) / leverage + fee_multiplier * fee_rate
    target = anchor_price * (1.0 + direction * required_price_move)
    return round_price_hl(max(target, 1e-8), sz_decimals)


def calc_stop_loss_price(
    side: str,
    entry_price: float,
    leverage: int,
    stop_loss_type: str,
    stop_loss_pct: float,
    sz_decimals: int = 2,
) -> float | None:
    if stop_loss_type == "NONE" or stop_loss_pct <= 0 or entry_price <= 0 or leverage <= 0:
        return None
    direction = -1.0 if side == "LONG" else 1.0
    if stop_loss_type == "PRICE_PCT":
        move = stop_loss_pct / 100.0
    else:  # ROE_PCT
        move = (stop_loss_pct / 100.0) / leverage
    target = entry_price * (1.0 + direction * move)
    return round_price_hl(max(target, 1e-8), sz_decimals)


def calc_trailing_stop_price(
    side: str,
    peak_price: float | None,
    trailing_stop_pct: float,
    sz_decimals: int = 2,
) -> float | None:
    if not peak_price or peak_price <= 0 or trailing_stop_pct <= 0:
        return None
    if side == "LONG":
        return round_price_hl(peak_price * (1.0 - trailing_stop_pct / 100.0), sz_decimals)
    return round_price_hl(peak_price * (1.0 + trailing_stop_pct / 100.0), sz_decimals)


def calc_ema(values: list[float], period: int = 7) -> float | None:
    if not values or period <= 0:
        return None
    if len(values) < period:
        return sum(values) / len(values)
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def evaluate_candle_stabilization(
    side: str,
    candles: list,
    current_price: float,
    confirm_candles: int = 2,
    require_ema: bool = True,
    interval: str = "5m",
) -> dict:
    """
    Evaluate whether recent Hyperliquid OHLC candles show trend stabilization in `side` direction.
    - Counts consecutive favorable candles (green for LONG, red for SHORT) from the most recent candles.
    - Checks higher-low (LONG) / lower-high (SHORT) structure on the latest candle.
    - Optionally checks current_price vs EMA7.
    """
    req = max(1, confirm_candles)
    if not candles:
        return {
            "ready": False,
            "favorable_streak": 0,
            "required_streak": req,
            "ema7": None,
            "ema_ok": not require_ema,
            "summary": f"{interval} K线加载中...",
        }

    closes = [float(c.close) for c in candles]
    ema7 = calc_ema(closes, period=7)

    # Evaluate most recent candles (including forming candle if clearly favorable, or last closed)
    streak = 0
    for c in reversed(candles[-max(req + 1, 5):]):
        is_fav = (float(c.close) >= float(c.open)) if side == "LONG" else (float(c.close) <= float(c.open))
        if is_fav:
            streak += 1
        else:
            break

    # Structure check: latest candle must not be making a steep new adverse extreme vs previous candle
    structure_ok = True
    if len(candles) >= 2:
        prev_c, last_c = candles[-2], candles[-1]
        if side == "LONG" and float(last_c.low) < float(prev_c.low) * 0.998:
            structure_ok = False
        elif side == "SHORT" and float(last_c.high) > float(prev_c.high) * 1.002:
            structure_ok = False

    if not require_ema or ema7 is None:
        ema_ok = True
    else:
        ema_ok = (current_price >= ema7) if side == "LONG" else (current_price <= ema7)

    ready = (streak >= req) and structure_ok and ema_ok
    candle_dir_label = "阳线" if side == "LONG" else "阴线"
    ema_txt = f" · EMA7 ${ema7:.4g}{'✓' if ema_ok else '✗'}" if (require_ema and ema7 is not None) else ""
    struct_txt = "" if structure_ok else " · 破前低/高"
    summary = f"{interval} K线 {min(streak, req)}/{req} {candle_dir_label}{ema_txt}{struct_txt}"
    return {
        "ready": ready,
        "favorable_streak": streak,
        "required_streak": req,
        "ema7": round(ema7, 6) if ema7 is not None else None,
        "ema_ok": ema_ok,
        "structure_ok": structure_ok,
        "summary": summary,
    }


def evaluate_macro_trend_recovery(
    side: str,
    candles: list,
    current_price: float,
    extreme_price: float,
    min_rebound_pct: float = 5.0,
    interval: str = "1h",
) -> dict:
    """
    Macro trend recovery evaluator after a major reversal (e.g. -20% drop -> TREND_WAIT hibernation).
    Requires all 3 confirmations before auto-waking the strategy:
      1. Macro EMA alignment: LONG => EMA7 > EMA20 and price >= EMA20 (SHORT => EMA7 < EMA20 and price <= EMA20)
      2. Latest macro candle confirmation: favorable close (green for LONG, red for SHORT)
      3. Minimum rebound from hibernation extreme price (if min_rebound_pct > 0)
    """
    rebound_pct = calc_favorable_price_change_pct(side, extreme_price, current_price) if extreme_price > 0 else 0.0
    rebound_ok = (min_rebound_pct <= 0) or (rebound_pct >= min_rebound_pct)

    if not candles:
        return {
            "ready": False,
            "ema7": None,
            "ema20": None,
            "ema_ok": False,
            "candle_ok": False,
            "rebound_pct": round(rebound_pct, 2),
            "rebound_ok": rebound_ok,
            "progress_pct": 0.0,
            "summary": f"{interval} 大周期 K 线加载中...",
        }

    closes = [float(c.close) for c in candles]
    ema7 = calc_ema(closes, period=7)
    ema20 = calc_ema(closes, period=20)

    if ema7 is not None and ema20 is not None:
        if side == "LONG":
            ema_ok = (ema7 > ema20) and (current_price >= ema20)
        else:
            ema_ok = (ema7 < ema20) and (current_price <= ema20)
    else:
        ema_ok = False

    last_c = candles[-1]
    candle_ok = (float(last_c.close) >= float(last_c.open)) if side == "LONG" else (float(last_c.close) <= float(last_c.open))

    ready = ema_ok and candle_ok and rebound_ok

    # Smooth 0..100 progress indicator across the 3 gates
    reb_score = 1.0 if rebound_ok else max(0.0, min(1.0, rebound_pct / max(min_rebound_pct, 0.1)))
    progress = ((1.0 if ema_ok else 0.0) + (1.0 if candle_ok else 0.0) + reb_score) / 3.0 * 100.0

    dir_txt = "多头排列" if side == "LONG" else "空头排列"
    c_txt = "收阳" if side == "LONG" else "收阴"
    ema_str = f"EMA7 ${ema7:.4g} / EMA20 ${ema20:.4g}" if (ema7 is not None and ema20 is not None) else "均线计算中"
    summary = f"{interval} {ema_str} ({dir_txt}{'✓' if ema_ok else '✗'}) · {c_txt}{'✓' if candle_ok else '✗'}"

    return {
        "ready": ready,
        "ema7": round(ema7, 6) if ema7 is not None else None,
        "ema20": round(ema20, 6) if ema20 is not None else None,
        "ema_ok": ema_ok,
        "candle_ok": candle_ok,
        "rebound_pct": round(rebound_pct, 2),
        "rebound_ok": rebound_ok,
        "progress_pct": round(progress, 1),
        "summary": summary,
    }


@dataclass
class PreviewRound:
    round_no: int
    price: float
    margin: float
    notional: float
    round_gross_pnl: float
    round_fee: float
    round_net_pnl: float
    locked_profit_total: float
    total_equity: float
    cumulative_roi_pct: float


def simulate_rolling_preview(
    side: str,
    initial_margin: float,
    leverage: int,
    roll_mode: str,
    trigger_type: str,
    trigger_pct: float,
    profit_keep_ratio: float,
    order_type: str,
    stop_loss_type: str,
    stop_loss_pct: float,
    reference_price: float,
    rounds: int = 10,
) -> dict:
    """
    Simulate N consecutive successful rolls for strategy form real-time preview.
    Also produces fee comparison & liquidation safety warnings.
    """
    fee_rate = get_fee_rate(order_type)
    direction = 1.0 if side == "LONG" else -1.0

    # Per-roll price move ratio
    if trigger_type == "PRICE_PCT":
        step_move = trigger_pct / 100.0
    else:
        fee_mult = 2.0 if roll_mode == "CLOSE_REOPEN" else 1.0
        step_move = (trigger_pct / 100.0) / leverage + fee_mult * fee_rate

    price = reference_price
    margin = initial_margin
    locked_profit = 0.0
    total_fees = 0.0

    # Initial opening fee
    init_notional = margin * leverage
    init_fee = init_notional * fee_rate
    total_fees += init_fee

    schedule: list[dict] = []
    current_notional = init_notional

    for r in range(1, rounds + 1):
        next_price = price * (1.0 + direction * step_move)
        if next_price <= 0:
            break
        gross_pnl = current_notional * step_move

        if roll_mode == "CLOSE_REOPEN":
            close_fee = (current_notional * (1.0 + step_move)) * fee_rate
            net_before_reopen = gross_pnl - close_fee
            kept = max(0.0, net_before_reopen * profit_keep_ratio)
            reinvest = net_before_reopen - kept
            new_margin = max(0.0, margin + reinvest)
            reopen_notional = new_margin * leverage
            reopen_fee = reopen_notional * fee_rate
            round_fee = close_fee + reopen_fee
            new_margin = max(0.0, new_margin - reopen_fee)
            round_net = gross_pnl - round_fee
            locked_profit += kept
            margin = new_margin
            current_notional = margin * leverage
        else:  # ADD_ON
            kept = max(0.0, gross_pnl * profit_keep_ratio)
            add_margin = max(0.0, gross_pnl - kept)
            add_notional = add_margin * leverage
            add_fee = add_notional * fee_rate
            round_fee = add_fee
            round_net = gross_pnl - add_fee
            locked_profit += kept
            margin = max(0.0, margin + add_margin - add_fee)
            current_notional = margin * leverage

        total_fees += round_fee
        total_eq = margin + locked_profit
        cum_roi = ((total_eq - initial_margin) / initial_margin) * 100.0
        price = next_price

        schedule.append(
            {
                "round_no": r,
                "price": round(price, 4),
                "margin": round(margin, 2),
                "notional": round(current_notional, 2),
                "round_gross_pnl": round(gross_pnl, 2),
                "round_fee": round(round_fee, 4),
                "round_net_pnl": round(round_net, 2),
                "locked_profit_total": round(locked_profit, 2),
                "total_equity": round(total_eq, 2),
                "cumulative_roi_pct": round(cum_roi, 2),
            }
        )

    est_liq = calc_est_liquidation_price(side, reference_price, leverage)
    est_sl = calc_stop_loss_price(side, reference_price, leverage, stop_loss_type, stop_loss_pct)

    warnings: list[str] = []
    if init_notional < 10.0:
        warnings.append(f"初始名义仓位 ${init_notional:.2f} 低于 Hyperliquid 最低下单额 $10，实盘将无法下单。")
    if est_sl is not None:
        if side == "LONG" and est_sl <= est_liq:
            warnings.append(
                f"警告：止损价 ${est_sl:.4f} 低于预估强平价 ${est_liq:.4f}，{leverage}x 杠杆下可能在触发止损前就已爆仓！建议调小止损百分比或降低杠杆。"
            )
        elif side == "SHORT" and est_sl >= est_liq:
            warnings.append(
                f"警告：止损价 ${est_sl:.4f} 高于预估强平价 ${est_liq:.4f}，{leverage}x 杠杆下可能在触发止损前就已爆仓！建议调小止损百分比或降低杠杆。"
            )
    if stop_loss_type == "NONE":
        warnings.append("未设置止损：滚仓在连续盈利后仓位放大，若遭遇剧烈反向回调可能一次性回吐全部本金。")
    if roll_mode == "CLOSE_REOPEN" and order_type == "MARKET" and schedule:
        fee_share = (schedule[0]["round_fee"] / max(schedule[0]["round_gross_pnl"], 1e-6)) * 100.0
        if fee_share > 10.0:
            warnings.append(
                f"市价平仓重开模式下，单轮手续费占毛利约 {fee_share:.1f}%，可考虑改用「浮盈加仓」或「限价偏移单」大幅降低磨损。"
            )

    return {
        "initial_notional": round(init_notional, 2),
        "fee_rate_pct": round(fee_rate * 100, 4),
        "step_price_move_pct": round(step_move * 100, 4),
        "est_first_roll_price": round(reference_price * (1.0 + direction * step_move), 4),
        "est_liq_price": round(est_liq, 4),
        "est_stop_loss_price": round(est_sl, 4) if est_sl is not None else None,
        "total_fees_10_rounds": round(total_fees, 4),
        "final_equity_10_rounds": schedule[-1]["total_equity"] if schedule else initial_margin,
        "warnings": warnings,
        "rounds": schedule,
    }
