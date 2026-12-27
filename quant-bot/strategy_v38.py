"""V3.8 动态跨资产趋势增强引擎（方案二：盈利扩仓金字塔 A2 + 盈利阶梯止损 F）。

经 7 标的现役池（16 起点全胜）及 21 只随机样本外标的（近 1/2/3/5 年 + 30 组随机 7 选 4）验证，
在保留 V3.7.2 极简核心（MA200 + 3×ATR 入场 + 多周期协方差 40% 波动上限 + 7 选 4 / 加密≤1席）基础上，
仅保留两项经受住样本外大考的模块：
1. **盈利扩仓（A2）**：初始仓位保持满配，持仓盈利达到 `+2×入场ATR` 时用闲置现金扩仓 `40%`，
   达到 `+4×入场ATR` 时再扩仓 `25%`（每轮趋势最多加仓 2 次，亏损绝不补仓，仍受 40% 组合波动率与现金约束，
   加仓后止损线只升不降）。
2. **阶梯止损（F）**：按初始风险倍数 `R = (收盘 - 入场价) / 初始止损距离` 阶梯保护浮盈：
   `0~3R` 维持 `4.0×ATR`，`3~5R` 收紧至 `3.5×ATR`，`>=5R` 收紧至 `3.0×ATR`（止损位严格只升不降）。
"""
import copy

from strategy_v36 import (
    ENTRY_K,
    EXIT_BUFFER,
    INITIAL_K,
    MAX_RISK,
    MAX_WIDTH,
    TILT,
    TRAIL_K,
    VOL_CAP,
    CoinState,
    CoinView,
    PortfolioState,
    space,
)
from strategy_v37 import (
    DEFAULT_CORR_CAP,
    DEFAULT_CRYPTO_CAP,
    DEFAULT_MAX_SLOTS,
    _pair_corr,
    is_crypto_symbol,
)

# V3.8-A2 盈利扩仓阶梯：(相对入场价上涨的 ATR 倍数, 扩仓占原基础预算比例)
PYRAMID_STEPS = (
    (2.0, 0.40),
    (4.0, 0.25),
)

# V3.8-F 阶梯追踪止损：(盈利 R 倍数阈值, 移动止损 ATR 倍数)
TIERED_STOP_LEVELS = (
    (5.0, 3.0),
    (3.0, 3.5),
)


def tiered_trail_k(close: float, entry_price: float, init_stop_dist: float, *, enabled: bool = True) -> float:
    """按当前浮盈 R 倍数返回阶梯追踪止损 ATR 倍数（默认 4.0，>=3R 收紧至 3.5，>=5R 收紧至 3.0）。"""
    if not enabled or entry_price <= 0 or init_stop_dist <= 1e-12:
        return TRAIL_K
    r_mult = (close - entry_price) / init_stop_dist
    for r_thresh, k_val in TIERED_STOP_LEVELS:
        if r_mult >= r_thresh:
            return k_val
    return TRAIL_K


def decide_v38(
    state: PortfolioState,
    mkt: dict,
    ranks: dict,
    cov: list,
    syms: list,
    fee: float,
    *,
    max_slots: int = DEFAULT_MAX_SLOTS,
    corr_cap: float = DEFAULT_CORR_CAP,
    crypto_cap: int = DEFAULT_CRYPTO_CAP,
    crypto_syms=None,
    enable_pyramid: bool = True,
    enable_tiered_stop: bool = True,
):
    """V3.8 决策引擎。

    返回 `(new_state, sells, buys, views, scale_k)`：
    - `sells`: 需全部平仓的 symbol 列表
    - `buys`: `[(sym, budget_usdt, width, mult, meta)]`，其中 `meta` 包含：
        `{'is_add': bool, 'add_step': int, 'atr': float, 'target_budget': float}`
    """
    st = copy.deepcopy(state)
    n = len(syms)
    slot_div = min(n, max_slots) if (max_slots and max_slots > 0) else n
    crypto_set = set(crypto_syms) if crypto_syms is not None else {s for s in syms if is_crypto_symbol(s)}
    total = st.cash + sum(st.coins[s].qty * mkt[s][0] for s in syms)

    sells, raw_candidates, add_candidates, views = [], [], [], {}
    live = [0.0] * n
    held_idx = []

    for j, s in enumerate(syms):
        c, ma, a = mkt[s]
        cs = st.coins[s]
        rk = ranks[s]
        mult = 1.0 + TILT * (rk - 0.5)
        width = INITIAL_K * a / c if c > 0 else 1.0

        if cs.qty > 0:
            cs.ref = max(cs.ref, c)
            tk = tiered_trail_k(c, cs.entry_price, cs.init_stop_dist, enabled=enable_tiered_stop)
            cs.stop = max(cs.stop, cs.ref - tk * a)
            if c <= cs.stop or cs.retry:
                sells.append(s)
                cs.ref = c
                views[s] = CoinView(
                    'SELL', c, ma, a, rk, mult, width=width,
                    reason=f'收盘 {c:.6g} <= 止损 {cs.stop:.6g} ({tk:.1f}×ATR)' if not cs.retry else '上次卖单未成交，重试',
                )
            else:
                live[j] = cs.qty * c / total if total > 0 else 0.0
                held_idx.append(j)
                r_txt = ''
                if cs.entry_price > 0 and cs.init_stop_dist > 1e-12:
                    r_val = (c - cs.entry_price) / cs.init_stop_dist
                    r_txt = f' · 浮盈 {r_val:+.1f}R ({tk:.1f}×ATR)'
                views[s] = CoinView(
                    'HOLD', c, ma, a, rk, mult, width=width,
                    reason=f'持仓中，止损 {cs.stop:.6g}（距 {c / cs.stop - 1:+.1%}{r_txt}）',
                )
                # V3.8-A2 盈利扩仓检查：严格盈利且未超波动保护上限，最多加仓 2 次
                if (
                    enable_pyramid
                    and cs.adds_done < len(PYRAMID_STEPS)
                    and cs.entry_price > 0
                    and cs.entry_atr > 1e-12
                    and c > cs.entry_price
                    and 0 < width <= MAX_WIDTH
                ):
                    gain_atr = (c - cs.entry_price) / cs.entry_atr
                    req_atr, ratio = PYRAMID_STEPS[cs.adds_done]
                    if gain_atr >= req_atr:
                        base_b = cs.target_budget if cs.target_budget > 0 else cs.entry_cost
                        if base_b > 0:
                            add_candidates.append((j, s, base_b * ratio, width, mult, a, base_b, cs.adds_done + 1))
            continue

        cs.ref = min(cs.ref, c)
        trigger = max(ma, cs.ref + ENTRY_K * a)
        if c > ma and c >= cs.ref + ENTRY_K * a and 0 < width <= MAX_WIDTH:
            raw_candidates.append((j, s, c, ma, a, rk, mult, trigger, width))
        else:
            why = (
                f'低于MA200 {c / ma - 1:+.1%}' if c <= ma
                else f'波动过大（3×ATR宽 {width:.1%}）' if width > MAX_WIDTH
                else f'反弹未达 3×ATR（需 >= {cs.ref + ENTRY_K * a:.6g}）'
            )
            views[s] = CoinView('FLAT', c, ma, a, rk, mult, trigger, width, why)

    # 动态择优新开仓
    free_slots = max(0, slot_div - len(held_idx))
    raw_candidates.sort(key=lambda x: x[5], reverse=True)
    selected_idx = list(held_idx)
    crypto_used = sum(1 for k_idx in selected_idx if syms[k_idx] in crypto_set)

    # planned: {sym: (budget, width, mult, meta)}
    planned = {}
    new_w = [0.0] * n

    for j, s, c, ma, a, rk, mult, trigger, width in raw_candidates:
        if len(planned) >= free_slots:
            views[s] = CoinView('SKIP', c, ma, a, rk, mult, trigger, width, f'持仓槽位已满（上限 {slot_div} 仓）')
            continue
        if crypto_cap and crypto_cap > 0 and s in crypto_set and crypto_used >= crypto_cap:
            views[s] = CoinView('SKIP', c, ma, a, rk, mult, trigger, width, f'加密席位已满（上限 {crypto_cap} 席）')
            continue
        blocked_by = None
        if corr_cap is not None and corr_cap > 0:
            for k_idx in selected_idx:
                rho = _pair_corr(cov, j, k_idx)
                if rho > corr_cap:
                    blocked_by = (syms[k_idx], rho)
                    break
        if blocked_by is not None:
            views[s] = CoinView(
                'SKIP', c, ma, a, rk, mult, trigger, width,
                f'相关性去重（与 {blocked_by[0]} ρ={blocked_by[1]:.2f} > {corr_cap:.2f}）',
            )
            continue

        st.coins[s].ref = c
        loss = 1.0 - (1.0 - width) * (1.0 - fee) / (1.0 + fee)
        budget = total / slot_div * mult * min(1.0, MAX_RISK / max(loss, 1e-9))
        planned[s] = (budget, width, mult, dict(is_add=False, add_step=0, atr=a, target_budget=budget))
        new_w[j] += budget / ((1.0 + fee) * total) if total > 0 else 0.0
        selected_idx.append(j)
        if s in crypto_set:
            crypto_used += 1
        views[s] = CoinView('BUY', c, ma, a, rk, mult, trigger, width, '站上MA200且动量入选')

    # 并入盈利扩仓单，统一接受 40% 多周期协方差波动上限与可用现金约束
    for j, s, add_b, width, mult, a, base_b, next_step in add_candidates:
        planned[s] = (add_b, width, mult, dict(is_add=True, add_step=next_step, atr=a, target_budget=base_b))
        new_w[j] += add_b / ((1.0 + fee) * total) if total > 0 else 0.0

    buys, k = [], None
    if planned:
        requested = sum(b for b, _, _, _ in planned.values())
        k = min(1.0, max(0.0, st.cash) / requested, space(live, new_w, cov, VOL_CAP)) if requested > 0 else 0.0
        for s, (b, w, m, meta) in planned.items():
            if k > 0.01:
                buys.append((s, b * k, w, m, meta))
                if meta['is_add']:
                    views[s].action = 'ADD'
                    views[s].reason = f"盈利扩仓第 {meta['add_step']} 笔（+{PYRAMID_STEPS[meta['add_step'] - 1][0]:.0f}×ATR，加仓 {PYRAMID_STEPS[meta['add_step'] - 1][1]:.0%}）"
            else:
                if not meta['is_add']:
                    views[s].action = 'SKIP'
                    views[s].reason = '现金或组合波动率上限已满'

    return st, sells, buys, views, k


def paper_execute_v38(st: PortfolioState, sells, buys, fill_prices, fee, day, min_notional=10.0):
    """V3.8 模拟盘撮合：支持首次建仓与盈利扩仓（扩仓时止损线只升不降，保留原始入场价/ATR/初始止损距）。"""
    fills, skips = [], []
    pool_cash_before = st.cash

    for s in sells:
        cs = st.coins[s]
        px = fill_prices[s]
        if cs.qty * px < min_notional:
            cs.retry = True
            skips.append((day, s, 'exit_blocked'))
            continue
        proceeds = cs.qty * px * (1.0 - fee)
        pnl = proceeds - cs.entry_cost
        st.cash += proceeds
        fills.append(dict(day=day, symbol=s, side='PAPER_SELL', qty=cs.qty, price=px,
                          usdt=proceeds, fee=cs.qty * px * fee, pnl_usdt=pnl))
        st.coins[s] = CoinState(ref=cs.ref)

    avail = pool_cash_before
    for item in buys:
        s, budget, width, _, meta = item
        px = fill_prices[s]
        spend = min(budget, avail)
        if spend < min_notional or spend * (1.0 - width) * (1.0 - EXIT_BUFFER) < min_notional:
            skips.append((day, s, 'entry_floor'))
            continue
        exec_qty = spend / (px * (1.0 + fee))
        st.cash = max(0.0, st.cash - spend)
        avail = max(0.0, avail - spend)
        cs = st.coins[s]
        if meta.get('is_add') and cs.qty > 0:
            cs.qty += exec_qty
            cs.entry_cost += spend
            cs.adds_done = int(meta.get('add_step', cs.adds_done + 1))
            cs.stop = max(cs.stop, px * (1.0 - width))
            side_lbl = 'PAPER_ADD'
        else:
            cs.qty = exec_qty
            cs.stop = px * (1.0 - width)
            cs.retry = False
            cs.entry_day = day
            cs.entry_price = px
            cs.entry_cost = spend
            cs.entry_atr = float(meta.get('atr', 0.0))
            cs.init_stop_dist = max(1e-9, px - cs.stop)
            cs.target_budget = float(meta.get('target_budget', spend))
            cs.adds_done = 0
            side_lbl = 'PAPER_BUY'
        fills.append(dict(day=day, symbol=s, side=side_lbl, qty=exec_qty, price=px,
                          usdt=spend, fee=spend * fee, pnl_usdt=0.0))
    return fills, skips
