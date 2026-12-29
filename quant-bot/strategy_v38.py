"""V3.8.2 动态跨资产趋势增强引擎（盈利扩仓 A2 + 40% 单标累计上限 + 6R/8R 阶梯止损 + 高位二扩 ER≥0.30 过滤）。

经全天候 10 类市场（美/A/港/商品/加密/杠杆ETF/全球宏观）× 1/2/3/5 年及全球 55 资产 100 组随机盲盒验证：
1. **盈利扩仓（A2）**：初始仓位保持满配，盈利 `+2×ATR` 时扩仓 `40%`，盈利 `+4×ATR` 时扩仓 `25%`（亏损绝不补仓）。
2. **单标的累计持仓上限（40%）**：新开仓与扩仓后单个标的市值不超过总净值 `40%`。
3. **高门槛阶梯止损（6R/8R）**：`0~6R` 守 `4.0×ATR` 不误杀健康长牛；`6~8R` 收 `3.5×ATR`；`>=8R` 收 `3.0×ATR` 防腰斩。
4. **高位二扩趋势效率过滤（ER20 ≥ 0.30）**：底仓与第 1 扩完全放行；仅在追加高位第 2 扩（`+4×ATR`）时要求近 20 个有效交易日
   考夫曼效率系数 `ER20 >= 0.30`，锯齿震荡市自动管住手不追高，在 1/2/3/5 年全球随机盲盒中实现收益与回撤四连胜。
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

# V3.8.1 单标的累计市值占比上限（新开仓与盈利扩仓均受此上限约束，0 表示不限）
DEFAULT_MAX_SINGLE_POS = 0.40

# V3.8.2 高位第 2 次盈利扩仓趋势效率过滤（仅作用于第 2 扩 +4×ATR，底仓与第 1 扩不受限；<=0 表示关闭）
DEFAULT_ER_WINDOW = 20
DEFAULT_ADD2_MIN_ER = 0.30

# V3.8-A2 盈利扩仓阶梯：(相对入场价上涨的 ATR 倍数, 扩仓占原基础预算比例)
PYRAMID_STEPS = (
    (2.0, 0.40),
    (4.0, 0.25),
)

# V3.8.1 高门槛阶梯追踪止损：(盈利 R 倍数阈值, 移动止损 ATR 倍数)
# 0~6R 保持原版 4.0×ATR 不误杀健康长牛；6~8R 收至 3.5×ATR；>=8R 收至 3.0×ATR 防超级暴涨腰斩
TIERED_STOP_LEVELS = (
    (8.0, 3.0),
    (6.0, 3.5),
)


def efficiency_ratio_from_bars(bars, window: int = DEFAULT_ER_WINDOW, skip_flat_bars: bool = True) -> float:
    """计算考夫曼效率系数 ER_n = |P_t - P_{t-n}| / sum(|P_i - P_{i-1}|)。

    自动跳过股票代币周末平盘填充日（O=H=L=C=昨收），使股票代币严格按有效交易日计算 20 日趋势效率。
    """
    if len(bars) <= window:
        return 1.0
    if skip_flat_bars:
        active_closes = [bars[0][4]]
        for i in range(1, len(bars)):
            _, o, h, l, c = bars[i]
            prev_c = bars[i - 1][4]
            if h == l and o == c and abs(c - prev_c) <= max(1e-12, abs(prev_c) * 1e-9):
                continue
            active_closes.append(c)
        closes = active_closes if len(active_closes) > window else [b[4] for b in bars]
    else:
        closes = [b[4] for b in bars]
    seg = closes[-(window + 1):]
    net = abs(seg[-1] - seg[0])
    path = sum(abs(seg[i] - seg[i - 1]) for i in range(1, len(seg)))
    return (net / path) if path > 1e-12 else 0.0


def tiered_trail_k(close: float, entry_price: float, init_stop_dist: float, *, enabled: bool = True) -> float:
    """按当前浮盈 R 倍数返回阶梯追踪止损 ATR 倍数（默认 4.0，>=6R 收紧至 3.5，>=8R 收紧至 3.0）。"""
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
    max_single_pos: float = DEFAULT_MAX_SINGLE_POS,
    er_map: dict | None = None,
    add2_min_er: float = DEFAULT_ADD2_MIN_ER,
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
                        next_step = cs.adds_done + 1
                        # V3.8.2：仅高位第 2 次扩仓（+4×ATR）检查趋势效率 ER20 >= 0.30；第 1 扩完全放行
                        if (
                            next_step >= 2
                            and add2_min_er > 0
                            and er_map is not None
                            and s in er_map
                            and float(er_map[s]) < add2_min_er
                        ):
                            views[s].reason += f' · 高位二扩暂缓(ER20={float(er_map[s]):.2f}<{add2_min_er:.2f})'
                        else:
                            base_b = cs.target_budget if cs.target_budget > 0 else cs.entry_cost
                            if base_b > 0:
                                req_add = base_b * ratio
                                if max_single_pos and max_single_pos > 0 and total > 0:
                                    room = max(0.0, total * max_single_pos - cs.qty * c)
                                    req_add = min(req_add, room)
                                if req_add > 1e-6:
                                    add_candidates.append((j, s, req_add, width, mult, a, base_b, next_step))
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
        if max_single_pos and max_single_pos > 0 and total > 0:
            budget = min(budget, total * max_single_pos)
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


def paper_execute_v38(
    st: PortfolioState, sells, buys, fill_prices, fee, day,
    min_notional=10.0, max_single_pos: float = DEFAULT_MAX_SINGLE_POS,
):
    """V3.8.1 模拟盘撮合：支持首次建仓、盈利扩仓与单标累计持仓上限（止损线只升不降）。"""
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
        if max_single_pos and max_single_pos > 0:
            eq_now = st.cash + sum(
                c_st.qty * fill_prices.get(sym_k, c_st.entry_price)
                for sym_k, c_st in st.coins.items() if c_st.qty > 0
            )
            cur_sym_val = st.coins[s].qty * px if s in st.coins else 0.0
            spend = min(spend, max(0.0, eq_now * max_single_pos - cur_sym_val))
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
