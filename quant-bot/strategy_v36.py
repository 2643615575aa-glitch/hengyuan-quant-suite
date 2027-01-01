"""V3.6 实盘策略引擎（纯函数，逐笔复刻 v36/backtest.py 的 simulate 逻辑）。

规则（冻结参数）：
- 统一现金池；新仓预算 = 当前总净值 / N × 强度倍率 × min(1, 10% / 含双边费的预计亏损率)
- 强度倍率 = 1 + (排名 - 0.5)，排名 = 30/90/180 天涨幅在 N 个币中的分位数均值（0 最弱，1 最强）
- 入场：收盘 > MA200，且从空仓最低收盘反弹 >= 3×ATR(20)，且 3×ATR/收盘 <= 30%
- 初始止损：成交价 × (1 - 3×ATR/收盘)；之后只上移：max(止损, 最高收盘 - 4×ATR)
- 离场：收盘 <= 锁定止损，全部卖出；卖单金额低于交易所下限则保留并次日重试
- 同日多个新仓：按 60 天协方差把组合预估年化波动率限制在 40% 以内，并受可用现金约束
"""
from dataclasses import asdict, dataclass, field
from datetime import date
import copy
import math
from statistics import covariance

INITIAL_K = 3.0
TRAIL_K = 4.0
ENTRY_K = 3.0
MAX_RISK = 0.10
MAX_WIDTH = 0.30
VOL_CAP = 0.40
TILT = 1.0
PERIODS = (30, 90, 180)
COV_WINDOW = 60
EXIT_BUFFER = 0.10


@dataclass
class CoinState:
    qty: float = 0.0
    stop: float = 0.0
    ref: float = 0.0
    retry: bool = False
    entry_day: str = ''
    entry_price: float = 0.0
    entry_cost: float = 0.0
    # V3.8 盈利扩仓与阶梯止损状态（均带默认值，完全兼容旧版 state_v36.json）
    entry_atr: float = 0.0
    init_stop_dist: float = 0.0
    target_budget: float = 0.0
    adds_done: int = 0


@dataclass
class PortfolioState:
    cash: float
    coins: dict = field(default_factory=dict)
    last_processed_day: str = ''
    peak_equity: float = 0.0
    created_utc: str = ''
    # 基金份额净值法（出入金不失真）：单位净值 = 总资产 / shares；纯盈亏 = 总资产 - net_deposited
    shares: float = 0.0
    net_deposited: float = 0.0
    peak_nav: float = 1.0

    def ensure_fund_fields(self, initial_capital: float):
        """兼容旧版 state_v36.json：自动补齐初始份额、累计净投入本金与净值峰值。"""
        base = float(initial_capital or self.cash or 500.0)
        if self.shares <= 0:
            self.shares = base
        if self.net_deposited <= 0:
            self.net_deposited = base
        if self.peak_nav <= 0:
            self.peak_nav = max(1.0, (self.peak_equity / self.shares) if (self.shares > 0 and self.peak_equity > 0) else 1.0)
        elif self.peak_equity > 0 and self.shares > 0:
            self.peak_nav = max(self.peak_nav, self.peak_equity / self.shares) if self.net_deposited == self.shares else self.peak_nav

    def realized_capital(self) -> float:
        """已落袋资金基数 = 现金 + 持仓成本（即净投入本金 + 已实现净盈亏，严格不计未平仓浮盈）。"""
        cost_sum = 0.0
        for cs in self.coins.values():
            if cs.qty > 0:
                cost_sum += cs.entry_cost if cs.entry_cost > 0 else (cs.qty * cs.entry_price)
        return max(0.0, float(self.cash) + cost_sum)

    def to_dict(self):
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d):
        coins = {k: CoinState(**v) for k, v in d['coins'].items()}
        return cls(
            cash=d['cash'],
            coins=coins,
            last_processed_day=d.get('last_processed_day', ''),
            peak_equity=d.get('peak_equity', 0.0),
            created_utc=d.get('created_utc', ''),
            shares=float(d.get('shares', 0.0) or 0.0),
            net_deposited=float(d.get('net_deposited', 0.0) or 0.0),
            peak_nav=float(d.get('peak_nav', 1.0) or 1.0),
        )


# ---------- 数学工具（与 v35/v36 研究代码一致） ----------
def vol(w, cov):
    return math.sqrt(max(0.0, sum(x * y * cov[i][j] for i, x in enumerate(w) for j, y in enumerate(w))))


def space(old, new, cov, cap):
    """同日新仓的最大共同缩放系数（已有持仓不动）。"""
    if cap is None or vol([a + b for a, b in zip(old, new)], cov) <= cap:
        return 1.0
    if vol(old, cov) >= cap:
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(35):
        mid = (lo + hi) / 2
        if vol([a + mid * b for a, b in zip(old, new)], cov) <= cap:
            lo = mid
        else:
            hi = mid
    return lo


def strength_at(closes, day, periods=PERIODS):
    """closes: {sym: {date_str: close}}，返回 day 当天各币的强度分位（0~1），与 v36.strength 同公式。"""
    days = sorted(set.intersection(*(set(x) for x in closes.values())))
    if any((date.fromisoformat(b) - date.fromisoformat(a)).days != 1 for a, b in zip(days, days[1:])):
        raise ValueError('强度计算发现缺失日线')
    i = days.index(day)
    if i < max(periods):
        raise ValueError('强度计算历史不足')
    acc = dict.fromkeys(closes, 0.0)
    for h in periods:
        r = {s: b[day] / b[days[i - h]] - 1 for s, b in closes.items()}
        for s, x in r.items():
            acc[s] += sum((x > y) + .5 * (x == y) for k, y in r.items() if k != s) / ((len(r) - 1) * len(periods))
    return acc


def cov_at(series, day, window=COV_WINDOW):
    """series: {sym: [(date_str, close), ...] 按日期升序}，返回 day 当天的 60 天年化协方差矩阵（按 series 顺序）。"""
    changes = []
    for rows in series.values():
        changes.append({rows[i][0]: rows[i][1] / rows[i - 1][1] - 1.0 for i in range(1, len(rows))})
    days = sorted(set.intersection(*(set(x) for x in changes)))
    i = days.index(day)
    if i < window - 1:
        raise ValueError('协方差历史不足')
    samples = [[x[d] for d in days[i - window + 1:i + 1]] for x in changes]
    return [[365.0 * covariance(a, b) for b in samples] for a in samples]


# ---------- 决策与执行 ----------
@dataclass
class CoinView:
    action: str
    close: float
    ma: float
    atr: float
    rank: float
    mult: float = 0.0
    trigger: float = 0.0
    width: float = 0.0
    reason: str = ''


def decide(state, mkt, ranks, cov, syms, fee):
    """mkt: {sym: (close, ma200, atr20)}。返回 (新状态, 卖单列表, 买单列表[(sym,budget,width,mult)], 视图, 缩放系数)。"""
    st = copy.deepcopy(state)
    n = len(syms)
    total = st.cash + sum(st.coins[s].qty * mkt[s][0] for s in syms)
    sells, entries, views = [], {}, {}
    live, new = [0.0] * n, [0.0] * n
    for j, s in enumerate(syms):
        c, ma, a = mkt[s]
        cs = st.coins[s]
        rk = ranks[s]
        if cs.qty > 0:
            cs.ref = max(cs.ref, c)
            cs.stop = max(cs.stop, cs.ref - TRAIL_K * a)
            if c <= cs.stop or cs.retry:
                sells.append(s)
                cs.ref = c
                views[s] = CoinView('SELL', c, ma, a, rk, reason=f'收盘 {c:.6g} <= 止损 {cs.stop:.6g}' if not cs.retry else '上次卖单未成交，重试')
            else:
                live[j] = cs.qty * c / total
                views[s] = CoinView('HOLD', c, ma, a, rk, reason=f'持仓中，止损 {cs.stop:.6g}（距离 {c / cs.stop - 1:+.1%}）')
            continue
        cs.ref = min(cs.ref, c)
        width = INITIAL_K * a / c
        trigger = max(ma, cs.ref + ENTRY_K * a)
        if c > ma and c >= cs.ref + ENTRY_K * a and 0 < width <= MAX_WIDTH:
            cs.ref = c
            loss = 1 - (1 - width) * (1 - fee) / (1 + fee)
            mult = 1 + TILT * (rk - .5)
            budget = total / n * mult * min(1.0, MAX_RISK / loss)
            entries[s] = (budget, width, mult)
            new[j] = budget / ((1 + fee) * total)
            views[s] = CoinView('BUY', c, ma, a, rk, mult, trigger, width, '站上MA200且反弹达标')
        else:
            why = (f'低于MA200 {c / ma - 1:+.1%}' if c <= ma
                   else f'波动过大（3×ATR宽 {width:.1%}）' if width > MAX_WIDTH
                   else f'反弹未达 3×ATR（需 >= {cs.ref + ENTRY_K * a:.6g}）')
            views[s] = CoinView('FLAT', c, ma, a, rk, 1 + TILT * (rk - .5), trigger, width, why)
    buys, k = [], None
    if entries:
        requested = sum(b for b, _, _ in entries.values())
        k = min(max(0.0, st.cash) / requested, space(live, new, cov, VOL_CAP))
        for s, (b, w, m) in entries.items():
            if k > 0:
                buys.append((s, b * k, w, m))
            else:
                views[s].action = 'SKIP'
                views[s].reason = '现金或组合波动率上限已满'
    return st, sells, buys, views, k


def paper_execute(st, sells, buys, prices, fee, day, min_notional=10.0):
    """按 v36 口径模拟成交（就地修改 st），返回 (fills, skips)。"""
    fills, skips = [], []
    for s in sells:
        cs, op = st.coins[s], prices[s]
        q = cs.qty
        if q * op < min_notional:
            cs.retry = True
            skips.append((day, s, 'exit_blocked'))
            continue
        proceeds = q * op * (1 - fee)
        st.cash += proceeds
        fills.append(dict(day=day, symbol=s, side='SELL', qty=q, price=op, usdt=q * op,
                          fee=q * op * fee, pnl_usdt=proceeds - cs.entry_cost))
        st.coins[s] = CoinState(ref=cs.ref)
    for s, budget, width, _ in buys:
        op = prices[s]
        q = budget / ((1 + fee) * op)
        if q * op < min_notional or q * op * (1 - width) * (1 - EXIT_BUFFER) < min_notional:
            skips.append((day, s, 'entry_floor'))
            continue
        cost = q * op * (1 + fee)
        st.cash -= cost
        cs = st.coins[s]
        cs.qty, cs.stop, cs.retry = q, op * (1 - width), False
        cs.entry_day, cs.entry_price, cs.entry_cost = day, op, cost
        fills.append(dict(day=day, symbol=s, side='BUY', qty=q, price=op, usdt=q * op,
                          fee=q * op * fee, pnl_usdt=0.0))
    return fills, skips
