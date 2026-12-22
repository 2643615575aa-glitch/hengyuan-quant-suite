"""V3.7 动态跨资产趋势引擎（基于 V3.6 极简核心，仅保留经消融实验验证通过的 2 项升级）。

升级项：
1. 多周期协方差矩阵：0.5·Σ20 + 0.3·Σ60 + 0.2·Σ120（加快对突发相关性飙升的响应，零副作用）。
2. 动态候选池 + 持仓上限（默认最多持 4 仓）+ 相关性去重（ρ < 0.65）：
   - 已有持仓绝不因排名微变强行换仓，严格按只升不降的 4×ATR 锁定止损退出；
   - 触发新仓信号时按 30/90/180 动量排名择优填补空槽，跳过与已持仓/已入选标的 60 日相关性 > 0.65 的同质化标的，
     把槽位自然留给独立走势的大类引擎（如黄金 PAXG、3x半导体 SOXLB、韩国大盘 EWYB、独立黑马币）。
"""
import copy
import math
from statistics import covariance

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
    paper_execute,
    space,
    strength_at,
)

DEFAULT_MAX_SLOTS = 4
DEFAULT_CRYPTO_CAP = 1
DEFAULT_CORR_CAP = 0.0  # <= 0 表示关闭硬相关性去重，由多周期协方差 40% 波动率上限柔性控仓
MULTI_COV_WINDOWS = ((20, 0.5), (60, 0.3), (120, 0.2))

_GOLD_TOKENS = {'PAXGUSDT', 'PAXG_USDT', 'XAUTUSDT', 'XAUT_USDT', 'PAXG-USD', 'XAUT-USD'}
_NATIVE_B_CRYPTO = {
    'BNBUSDT', 'SHIBUSDT', 'ARBUSDT', 'CKBUSDT', 'DGBUSDT', 'TRBUSDT',
    'PHBUSDT', 'MOBUSDT', 'VIBUSDT', 'AMBUSDT', 'BBUSDT', 'YBUSDT',
}


def is_crypto_symbol(sym: str) -> bool:
    """判断标的是否属于原生加密货币（用于 V3.7.2 加密组席位上限控制，排除美股/港股代币与黄金代币）。"""
    s = sym.strip().upper()
    compact = s.replace('_', '')
    if s in _GOLD_TOKENS or compact in _GOLD_TOKENS:
        return False
    if s.endswith('-USD'):
        return True
    if compact.endswith('BUSDT') and compact not in _NATIVE_B_CRYPTO and len(compact) >= 7:
        return False
    if '_' in s and compact.endswith('USDT'):
        base = compact[:-4]
        if base.endswith(('ON', 'X', 'G')) and base not in ('TON', 'AVAX', 'DYDX', 'CFX', 'GMX', 'STX', 'TRX', 'IMX', 'SNX', 'PAXG', 'AGLD', 'OG', 'YGG'):
            return False
    return compact.endswith('USDT')


def multi_cov_at(series, day, windows=MULTI_COV_WINDOWS):
    """返回 day 当天的多周期加权年化协方差矩阵（按 series 顺序）：0.5·Σ20 + 0.3·Σ60 + 0.2·Σ120。"""
    changes = []
    for rows in series.values():
        changes.append({rows[i][0]: rows[i][1] / rows[i - 1][1] - 1.0 for i in range(1, len(rows))})
    days = sorted(set.intersection(*(set(x) for x in changes)))
    i = days.index(day)
    min_w = min(w for w, _ in windows)
    if i < min_w - 1:
        raise ValueError(f'多周期协方差历史不足（仅 {i + 1} 天）')

    n = len(changes)
    acc = [[0.0] * n for _ in range(n)]
    w_sum = 0.0
    for w, wt in windows:
        if i < w - 1:
            continue
        win_days = days[i - w + 1:i + 1]
        samples = [[x[d] for d in win_days] for x in changes]
        for a in range(n):
            for b in range(n):
                acc[a][b] += wt * 365.0 * covariance(samples[a], samples[b])
        w_sum += wt

    if w_sum <= 0:
        raise ValueError('多周期协方差权重和为零')
    if abs(w_sum - 1.0) > 1e-9:
        acc = [[v / w_sum for v in row] for row in acc]
    return acc


def _pair_corr(cov, i: int, j: int) -> float:
    denom = math.sqrt(max(0.0, cov[i][i] * cov[j][j]))
    return (cov[i][j] / denom) if denom > 1e-12 else 0.0


def decide_v37(
    state,
    mkt,
    ranks,
    cov,
    syms,
    fee,
    *,
    max_slots: int = DEFAULT_MAX_SLOTS,
    corr_cap: float = DEFAULT_CORR_CAP,
    crypto_cap: int = 0,
    crypto_syms=None,
):
    """V3.7.x 决策：返回 (新状态, 卖单列表, 买单列表[(sym,budget,width,mult)], 视图, 缩放系数)。"""
    st = copy.deepcopy(state)
    n = len(syms)
    slot_div = min(n, max_slots) if (max_slots and max_slots > 0) else n
    crypto_set = set(crypto_syms) if crypto_syms is not None else {s for s in syms if is_crypto_symbol(s)}
    total = st.cash + sum(st.coins[s].qty * mkt[s][0] for s in syms)

    sells, raw_candidates, views = [], [], {}
    live = [0.0] * n
    held_idx = []

    for j, s in enumerate(syms):
        c, ma, a = mkt[s]
        cs = st.coins[s]
        rk = ranks[s]
        mult = 1.0 + TILT * (rk - 0.5)
        if cs.qty > 0:
            cs.ref = max(cs.ref, c)
            cs.stop = max(cs.stop, cs.ref - TRAIL_K * a)
            if c <= cs.stop or cs.retry:
                sells.append(s)
                cs.ref = c
                views[s] = CoinView(
                    'SELL', c, ma, a, rk, mult,
                    reason=f'收盘 {c:.6g} <= 止损 {cs.stop:.6g}' if not cs.retry else '上次卖单未成交，重试',
                )
            else:
                live[j] = cs.qty * c / total if total > 0 else 0.0
                held_idx.append(j)
                views[s] = CoinView('HOLD', c, ma, a, rk, mult, reason=f'持仓中，止损 {cs.stop:.6g}（距离 {c / cs.stop - 1:+.1%}）')
            continue

        cs.ref = min(cs.ref, c)
        width = INITIAL_K * a / c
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

    # 动态择优入场：按 30/90/180 动量排名降序筛选，满足总槽位上限 + 加密分组席位上限 + 可选相关性去重
    free_slots = max(0, slot_div - len(held_idx))
    raw_candidates.sort(key=lambda x: x[5], reverse=True)
    selected_idx = list(held_idx)
    crypto_used = sum(1 for k_idx in selected_idx if syms[k_idx] in crypto_set)
    entries = {}
    new_w = [0.0] * n

    for j, s, c, ma, a, rk, mult, trigger, width in raw_candidates:
        if len(entries) >= free_slots:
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
        entries[s] = (budget, width, mult)
        new_w[j] = budget / ((1.0 + fee) * total) if total > 0 else 0.0
        selected_idx.append(j)
        if s in crypto_set:
            crypto_used += 1
        views[s] = CoinView('BUY', c, ma, a, rk, mult, trigger, width, '站上MA200且动量入选')

    buys, k = [], None
    if entries:
        requested = sum(b for b, _, _ in entries.values())
        k = min(1.0, max(0.0, st.cash) / requested, space(live, new_w, cov, VOL_CAP))
        for s, (b, w, m) in entries.items():
            if k > 0:
                buys.append((s, b * k, w, m))
            else:
                views[s].action = 'SKIP'
                views[s].reason = '现金或组合波动率上限已满'

    return st, sells, buys, views, k
