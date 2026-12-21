"""二元事件评分的纯函数。无网络、账户、下单或定时任务。直接运行仅打印假设情景。"""
from dataclasses import dataclass
from math import expm1, fsum, isfinite, log1p


def _check(p, *, interior=False):
    if not isfinite(p) or not 0 <= p <= 1 or (interior and p in (0, 1)):
        raise ValueError(f"Invalid probability, cost or fraction: {p}")


def fit_weight(rows):
    """固定预测时点，输入 (事件组 ID, 当时市场概率, 样本外模型预测, 已知结局 0/1)。

    调用者须先按时间截断，确保标签在拟合时已经可见。这里只拟合一个收缩系数，
    不能用拟合样本评价该系数。没有分歧时返回 None，无法识别权重。
    """
    seen, xy, xx = set(), [], []
    for event_id, market, model, outcome in rows:
        if event_id in seen or outcome not in (0, 1):
            raise ValueError("Use one binary outcome per distinct event group")
        seen.add(event_id)
        _check(market)
        _check(model)
        d = model - market
        xy.append(d * (outcome - market))
        xx.append(d * d)
    denom = fsum(xx)
    return min(1., max(0., fsum(xy) / denom)) if denom else None


@dataclass(frozen=True)
class Side:
    name: str
    probability: float
    stressed: float
    cost: float
    roi: float                  # 中心概率下的算术期望收益 / 投入，非实际收益
    score: float                # 相对于基准的账户对数增长，万分之一为 1 分
    min_probability: float      # 压力折扣前的零分临界值，>1 表示无法通过
    max_cost: float             # 零分临界全成本，严格低于才有正分
    terms: dict                 # 各项的分数贡献，可加总


def evaluate(*, market_yes, model_yes, weight, cost_yes, cost_no,
             margin, fraction, days, annual_rate, eligible=True):
    """只适用互补的 1/0 兑付、持有到结算。价格用美元，概率和年率用小数。

    两边全成本须分别按指定测试金额估算。eligible 代表调用方已核实规则、时效、
    深度及适用范围。未验证权重请传 None。输出是研究候选，不是交易指令。
    """
    if not eligible or weight is None:
        return "观察", ()
    for x in (market_yes, model_yes, weight, margin):
        _check(x)
    for x in (cost_yes, cost_no, fraction):
        _check(x, interior=True)
    if not all(isfinite(x) and x >= 0 for x in (annual_rate, days)):
        raise ValueError("Invalid time or opportunity rate")
    if cost_yes + cost_no < 1 - 1e-12:
        return "复核报价", ()
    p = market_yes + weight * (model_yes - market_yes)
    loss = -log1p(-fraction)
    hurdle = log1p(fraction * annual_rate * days / 365)
    ratio = fraction / (1 - fraction)

    def side(name, m, center, cost):
        low = max(0., center - margin)
        a = log1p(ratio / cost)
        terms = {
            "预测分歧": 1e4 * a * (center - m),
            "执行差额": -1e4 * a * (cost - m),
            "误差压力": -1e4 * a * (center - low),
            "赔率风险": 1e4 * (a * cost - loss),
            "时间成本": -1e4 * hurdle,
        }
        cutoff = (loss + hurdle) / low if low else float("inf")
        limit = ratio / expm1(cutoff) if cutoff < 700 else 0.
        return Side(name, center, low, cost, center / cost - 1,
                    1e4 * (low * a - loss - hurdle),
                    (loss + hurdle) / a + margin, limit, terms)

    sides = (side("YES", market_yes, p, cost_yes),
             side("NO", 1 - market_yes, 1 - p, cost_no))
    best = max(sides, key=lambda s: s.score)
    return best.name if best.score > 1e-10 else "放弃", sides


if __name__ == "__main__":
    print("仅为假设示例，未使用实时数据。")
    for w in (1., .5, 0.):
        result, pair = evaluate(market_yes=.65, model_yes=.60, weight=w,
                                cost_yes=.66, cost_no=.36, margin=.02,
                                fraction=.01, days=30, annual_rate=.04)
        print(f"模型权重 {w:.0%} | {result}")
        for s in pair:
            print(f"  {s.name:3} {s.score:+.2f} 分 | 中心概率 {s.probability:.2%}"
                  f" | 零分所需概率 {s.min_probability:.2%} | 临界成本 {100*s.max_cost:.2f} 美分")
