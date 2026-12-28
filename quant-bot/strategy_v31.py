"""V3.1 策略状态机（纯函数计算，100% 忠实于已审计的 v3/audit_v31.py）。

规则摘要（冻结参数）：
- 大趋势开关：收盘价 > 200 日均线（MA200）才允许新开多仓
- 入场触发：空仓期间最低收盘价起反弹 >= 3 × ATR(20)，且 4×ATR/收盘价 <= 30%
- 风险控仓：单笔初始止损预算 10%（含双边摩擦），仓位 = min(100%, 10% / 含费风险)
- 锁定止损：入场按成交价锁定初始止损，此后仅允许上移 Stop = max(Stop, 最高收盘 - 4×ATR)
- 离场触发：收盘价 <= 锁定止损价，次日开盘/收盘后执行全部卖出
"""
from dataclasses import asdict, dataclass


@dataclass
class SleeveState:
    symbol: str
    cash_usdt: float
    qty: float = 0.0
    ref_price: float = 0.0
    locked_stop: float = 0.0
    entry_price: float = 0.0
    entry_date: str = ''
    entry_cost_usdt: float = 0.0
    last_processed_day: str = ''

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        return cls(**d)


@dataclass(frozen=True)
class Signal:
    symbol: str
    day: str
    action: str           # INIT_WATCH | ALREADY_DONE | BUY | SELL | HOLD | FLAT
    close: float
    ma200: float
    atr20: float
    stop_width: float
    ref_price: float
    locked_stop: float
    target_fraction: float = 0.0
    spend_usdt: float = 0.0
    sell_qty: float = 0.0
    reason: str = ''


def compute_indicators(bars, ma_window=200, atr_window=20, skip_flat_bars=True):
    """返回最新一根已完成日线的 (ma200, atr20)，并校验历史长度充足。

    当 skip_flat_bars=True 时，计算 ATR(20) 会自动跳过休市/周末平盘填充日（O=H=L=C=昨收，真实波幅 TR≈0），
    保证美股/港股代币（如 SOXLB/POPMARTB/XIAOMIB）不会被周末零波幅拉低 25%~30% 的 ATR；
    对 7×24 加密币无任何影响，且若有效日不足 atr_window 则自动回退原始口径兼容合成测试数据。
    """
    if len(bars) < max(ma_window, atr_window + 1):
        raise ValueError(f'K线数量不足: {len(bars)}')
    closes = [b[4] for b in bars]
    ma200 = sum(closes[-ma_window:]) / ma_window
    if skip_flat_bars:
        active_trs = []
        for i in range(len(bars) - 1, 0, -1):
            _, o, h, l, c = bars[i]
            prev_c = bars[i - 1][4]
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            # 跳过周末/节假日平盘填充日（O==H==L==C 且相对昨收几乎无变动）
            if h == l and o == c and tr <= max(1e-12, abs(prev_c) * 1e-9):
                continue
            active_trs.append(tr)
            if len(active_trs) >= atr_window:
                break
        if len(active_trs) >= atr_window:
            return ma200, sum(active_trs) / atr_window
    trs = []
    for i in range(len(bars) - atr_window, len(bars)):
        _, o, h, l, c = bars[i]
        prev_c = bars[i - 1][4]
        trs.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    atr20 = sum(trs) / atr_window
    return ma200, atr20


def evaluate_sleeve(state: SleeveState, bars, cfg) -> Signal:
    """根据当前槽位状态与完整历史日线，给出今日最新收盘的交易信号（不直接修改 state）。"""
    ma200, atr20 = compute_indicators(bars, cfg.ma_window, cfg.atr_window)
    day, _, _, _, close = bars[-1]
    width = cfg.k_exit * atr20 / close

    if state.last_processed_day == day:
        return Signal(
            symbol=state.symbol, day=day, action='ALREADY_DONE', close=close,
            ma200=ma200, atr20=atr20, stop_width=width,
            ref_price=state.ref_price, locked_stop=state.locked_stop,
            reason='今日已处理，跳过防重',
        )

    # 首次初始化：记下起点参考价，从今日起正式监控（不伪造历史交易）
    if not state.last_processed_day:
        return Signal(
            symbol=state.symbol, day=day, action='INIT_WATCH', close=close,
            ma200=ma200, atr20=atr20, stop_width=width,
            ref_price=close, locked_stop=0.0,
            reason='首次启动初始化参考价，开始监控',
        )

    # 若之前漏跑了中间几天，先用中间日收盘价补齐参考极值与锁定止损（不回溯发单）
    ref = state.ref_price
    stop = state.locked_stop
    missed = [b for b in bars[:-1] if b[0] > state.last_processed_day]
    for mb in missed:
        mc = mb[4]
        if state.qty > 0:
            ref = max(ref, mc)
        else:
            ref = min(ref, mc)

    # 1. 持仓分支：更新最高收盘与锁定止损，判断是否跌破止损
    if state.qty > 0:
        ref = max(ref, close)
        stop = max(stop, ref - cfg.k_exit * atr20)
        if close <= stop:
            return Signal(
                symbol=state.symbol, day=day, action='SELL', close=close,
                ma200=ma200, atr20=atr20, stop_width=width,
                ref_price=close, locked_stop=stop, sell_qty=state.qty,
                reason=f'收盘 {close:.4g} <= 锁定止损 {stop:.4g}，触发清仓',
            )
        return Signal(
            symbol=state.symbol, day=day, action='HOLD', close=close,
            ma200=ma200, atr20=atr20, stop_width=width,
            ref_price=ref, locked_stop=stop,
            reason=f'持仓中，距止损 {(close / stop - 1):+.1%}',
        )

    # 2. 空仓分支：更新空仓最低收盘，判断是否满足 V3.1 入场三条件
    ref = min(ref, close)
    trigger_px = ref + cfg.k_entry * atr20
    if close <= ma200:
        return Signal(
            symbol=state.symbol, day=day, action='FLAT', close=close,
            ma200=ma200, atr20=atr20, stop_width=width,
            ref_price=ref, locked_stop=0.0,
            reason=f'熊市空仓（低于MA200 {(close / ma200 - 1):+.1%}）',
        )
    if not (0 < width <= cfg.max_stop_width):
        return Signal(
            symbol=state.symbol, day=day, action='FLAT', close=close,
            ma200=ma200, atr20=atr20, stop_width=width,
            ref_price=ref, locked_stop=0.0,
            reason=f'波动过大跳过（4xATR宽 {width:.1%} > {cfg.max_stop_width:.0%}）',
        )
    if close >= trigger_px:
        fee = cfg.est_one_way_fee
        risk = 1.0 - (1.0 - width) * (1.0 - fee) / (1.0 + fee)
        fraction = min(1.0, cfg.max_risk_per_trade / risk)
        spend = state.cash_usdt * fraction
        return Signal(
            symbol=state.symbol, day=day, action='BUY', close=close,
            ma200=ma200, atr20=atr20, stop_width=width,
            ref_price=close, locked_stop=0.0,
            target_fraction=fraction, spend_usdt=spend,
            reason=f'站上MA200且反弹达标(>= {trigger_px:.4g})，按风险预算买 {fraction:.0%}',
        )

    return Signal(
        symbol=state.symbol, day=day, action='FLAT', close=close,
        ma200=ma200, atr20=atr20, stop_width=width,
        ref_price=ref, locked_stop=0.0,
        reason=f'高于MA200但反弹未满3xATR（需 >= {trigger_px:.4g}）',
    )


def apply_paper_fill(state: SleeveState, sig: Signal, exec_price: float, fee: float):
    """按模拟盘真实台账更新 state，并返回成交记录字典（若有成交）。"""
    state.last_processed_day = sig.day
    if sig.action == 'BUY' and sig.spend_usdt > 0:
        spent = min(state.cash_usdt, sig.spend_usdt)
        qty = spent / (exec_price * (1.0 + fee))
        state.cash_usdt -= spent
        state.qty = qty
        state.entry_price = exec_price
        state.entry_date = sig.day
        state.entry_cost_usdt = spent
        state.ref_price = sig.close
        state.locked_stop = exec_price * (1.0 - sig.stop_width)
        return dict(day=sig.day, symbol=sig.symbol, side='BUY', price=exec_price,
                    qty=qty, usdt=spent, stop=state.locked_stop, pnl_usdt=0.0)
    if sig.action == 'SELL' and state.qty > 0:
        sold_qty = state.qty
        proceeds = sold_qty * exec_price * (1.0 - fee)
        pnl = proceeds - state.entry_cost_usdt
        state.cash_usdt += proceeds
        state.qty = 0.0
        state.locked_stop = 0.0
        state.ref_price = sig.close
        state.entry_price = 0.0
        state.entry_date = ''
        state.entry_cost_usdt = 0.0
        return dict(day=sig.day, symbol=sig.symbol, side='SELL', price=exec_price,
                    qty=sold_qty, usdt=proceeds, stop=0.0, pnl_usdt=pnl)
    # 无成交：更新极值与锁定止损
    state.ref_price = sig.ref_price
    state.locked_stop = sig.locked_stop
    return None
