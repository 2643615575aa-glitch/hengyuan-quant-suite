"""基金份额净值法（Unitized NAV / TWR）与出入金登记引擎。

核心数学不变量（彻底解决后期加钱/提现导致曲线失真）：
1. 单位净值 `unit_nav = 总资产 / shares`（时间加权收益率 TWR = `unit_nav - 1`）；
   - 入金 `+D` 或出金 `-W` 时，按当下 `unit_nav` 增发/赎回份额 `delta_shares = amount / unit_nav`；
   - 入/出金前后 `unit_nav` 严格保持不变（零跳变、零失真）！
2. 累计纯收益金额 `net_pnl = 总资产 - net_deposited`；
   - 入/出金时 `总资产` 与 `net_deposited` 同增同减，`net_pnl` 严格保持不变！
3. 动态单笔上限基数 `realized_capital = cash + sum(持仓成本)` = `net_deposited + 已实现净盈亏`；
   - 入金或清仓落袋盈利时立刻同步放大 `32%` 单笔上限，未平仓浮盈不计入基数。
"""
import csv
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from config import BOT_DIR, Config
from strategy_v36 import CoinState, PortfolioState

STATE_PATH = BOT_DIR / 'state_v36.json'
EQUITY_CSV = BOT_DIR / 'equity_v36.csv'
CASHFLOWS_CSV = BOT_DIR / 'cashflows_v36.csv'
SNAPSHOT_CACHE = BOT_DIR / 'web_snapshot.json'

CF_FIELDS = [
    'time', 'day', 'type', 'amount_usdt', 'nav_before',
    'shares_delta', 'shares_after', 'net_deposited_after',
    'cash_after', 'realized_cap_after', 'max_order_after', 'note',
]


def _today_bjt() -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _atomic_write_json(path: Path, data: dict):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def _append_csv(path: Path, row: dict, fieldnames: list[str]):
    exists = path.exists() and path.stat().st_size > 0
    if exists:
        with path.open('r', newline='', encoding='utf-8-sig') as f:
            r = csv.DictReader(f)
            old_fields = list(r.fieldnames or [])
            if old_fields and any(k not in old_fields for k in fieldnames):
                old_rows = list(r)
                merged = old_fields + [k for k in fieldnames if k not in old_fields]
                with path.open('w', newline='', encoding='utf-8-sig') as wf:
                    w = csv.DictWriter(wf, fieldnames=merged)
                    w.writeheader()
                    for rr in old_rows:
                        w.writerow({k: rr.get(k, '') for k in merged})
                fieldnames = merged
            elif old_fields:
                fieldnames = old_fields
    with path.open('a', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        if not exists:
            w.writeheader()
        w.writerow({k: row.get(k, '') for k in fieldnames})


def load_cashflows(path: Path | None = None) -> list[dict]:
    p = path or CASHFLOWS_CSV
    if not p.exists():
        return []
    out = []
    with p.open('r', newline='', encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            try:
                out.append({
                    'time': r.get('time', ''),
                    'day': r.get('day', ''),
                    'type': r.get('type', 'DEPOSIT'),
                    'amount_usdt': float(r.get('amount_usdt') or 0.0),
                    'nav_before': float(r.get('nav_before') or 1.0),
                    'shares_delta': float(r.get('shares_delta') or 0.0),
                    'shares_after': float(r.get('shares_after') or 0.0),
                    'net_deposited_after': float(r.get('net_deposited_after') or 0.0),
                    'cash_after': float(r.get('cash_after') or 0.0),
                    'realized_cap_after': float(r.get('realized_cap_after') or 0.0),
                    'max_order_after': float(r.get('max_order_after') or 0.0),
                    'note': r.get('note', ''),
                })
            except ValueError:
                continue
    return out


def _latest_spot_map(st: PortfolioState) -> dict[str, float]:
    spots: dict[str, float] = {}
    if SNAPSHOT_CACHE.exists():
        try:
            snap = json.loads(SNAPSHOT_CACHE.read_text(encoding='utf-8'))
            for c in snap.get('coins', []):
                px = float(c.get('spot') or c.get('close') or 0.0)
                if px > 0:
                    spots[c['symbol']] = px
        except Exception:
            pass
    for sym, cs in st.coins.items():
        if sym not in spots and cs.entry_price > 0:
            spots[sym] = cs.entry_price
    return spots


def apply_cashflow_to_state(
    st: PortfolioState,
    cfg: Config,
    amount_usdt: float,
    spot_map: dict[str, float] | None = None,
    note: str = '',
    *,
    day_str: str = '',
) -> dict:
    """纯内存对 PortfolioState 执行一次出入金份数申赎，返回变更记录（便于单测与复用）。"""
    amt = round(float(amount_usdt), 2)
    if abs(amt) < 0.01:
        raise ValueError('出入金金额不能为 0')
    if amt < 0 and abs(amt) > st.cash + 1e-6:
        raise ValueError(f'提现金额 ({abs(amt):.2f} U) 超过当前账本可用现金 ({st.cash:.2f} U)，请先平仓或减少提现额')

    st.ensure_fund_fields(cfg.initial_capital_usdt)
    spots = spot_map if spot_map is not None else _latest_spot_map(st)
    pos_val = sum(
        cs.qty * float(spots.get(sym) or cs.entry_price or 0.0)
        for sym, cs in st.coins.items() if cs.qty > 0
    )
    eq_before = st.cash + pos_val
    if eq_before <= 1e-9 or st.shares <= 1e-9:
        nav_before = 1.0
    else:
        nav_before = eq_before / st.shares

    shares_delta = amt / nav_before
    new_shares = st.shares + shares_delta
    if new_shares <= 1e-6:
        raise ValueError('提现后剩余份额不能为 0（如需全部清户请保留至少 1 U）')

    st.cash = round(max(0.0, st.cash + amt), 6)
    st.shares = round(new_shares, 8)
    st.net_deposited = round(st.net_deposited + amt, 2)
    eq_after = st.cash + pos_val
    st.peak_equity = max(st.peak_equity, eq_after)
    st.peak_nav = max(st.peak_nav, nav_before)

    rc_after = round(st.realized_capital(), 2)
    max_ord_after = cfg.effective_max_single_order(st)
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    d_str = day_str or _today_bjt()

    return {
        'time': now_str,
        'day': d_str,
        'type': 'DEPOSIT' if amt > 0 else 'WITHDRAW',
        'amount_usdt': amt,
        'nav_before': round(nav_before, 6),
        'shares_delta': round(shares_delta, 6),
        'shares_after': round(st.shares, 6),
        'net_deposited_after': round(st.net_deposited, 2),
        'cash_after': round(st.cash, 2),
        'equity_after': round(eq_after, 2),
        'unit_nav_after': round(eq_after / st.shares, 6),
        'net_pnl_after': round(eq_after - st.net_deposited, 2),
        'realized_cap_after': rc_after,
        'max_order_after': max_ord_after,
        'note': (note or '').strip()[:120],
    }


def record_cashflow(
    amount_usdt: float,
    note: str = '',
    *,
    spot_map: dict[str, float] | None = None,
    state_path: Path | None = None,
    cashflows_path: Path | None = None,
    cfg: Config | None = None,
) -> dict:
    """持久化执行一次实盘出入金登记：原子更新 state_v36.json + 写入 cashflows_v36.csv。"""
    run_cfg = cfg or Config.from_env(reload_env=True)
    sp = state_path or STATE_PATH
    cp = cashflows_path or CASHFLOWS_CSV
    if sp.exists():
        st = PortfolioState.from_dict(json.loads(sp.read_text(encoding='utf-8')))
    else:
        st = PortfolioState(cash=run_cfg.initial_capital_usdt)
    for s in run_cfg.symbols:
        st.coins.setdefault(s, CoinState())

    rec = apply_cashflow_to_state(st, run_cfg, amount_usdt, spot_map=spot_map, note=note)
    data = st.to_dict()
    data['updated_utc'] = datetime.now(timezone.utc).isoformat()
    _atomic_write_json(sp, data)
    _append_csv(cp, {k: rec.get(k, '') for k in CF_FIELDS}, CF_FIELDS)
    return rec


def enrich_equity_history(
    equity_rows: list[dict],
    cashflows: list[dict],
    init_cap: float,
    st: PortfolioState,
    total_eq: float,
    pos_val: float,
    today_bjt: str,
) -> list[dict]:
    """为历史与当日净值序列补齐 unit_nav / twr_return / net_deposited / net_pnl，确保曲线永不因出入金跳变。"""
    st.ensure_fund_fields(init_cap)
    # 按日期归集出入金事件，供旧 CSV 行（未自带 unit_nav/shares）回推还原
    cf_by_day: dict[str, list[dict]] = {}
    for cf in cashflows:
        cf_by_day.setdefault(cf['day'], []).append(cf)

    rows = []
    run_shares = float(init_cap or 500.0)
    run_dep = float(init_cap or 500.0)
    applied_cf_days = set()

    for r in equity_rows:
        d = r.get('day', '')
        eq = float(r.get('equity_usdt') or 0.0)
        if not d or eq <= 0:
            continue
        # 若该行已由新版 run_v36.py 写入精确份额与净投入，直接使用
        raw_sh = r.get('shares')
        raw_dep = r.get('net_deposited')
        raw_nav = r.get('unit_nav')
        if raw_sh not in (None, '') and raw_dep not in (None, '') and float(raw_sh) > 0:
            run_shares = float(raw_sh)
            run_dep = float(raw_dep)
            nav = float(raw_nav) if raw_nav not in (None, '') else (eq / run_shares)
            applied_cf_days.add(d)
        else:
            # 历史旧行回推：先应用当日及之前尚未计入的出入金份额变动
            for cfd in sorted(k for k in cf_by_day if k <= d and k not in applied_cf_days):
                for cf in cf_by_day[cfd]:
                    if cf['shares_after'] > 0:
                        run_shares = cf['shares_after']
                        run_dep = cf['net_deposited_after']
                    else:
                        run_shares += cf['shares_delta']
                        run_dep += cf['amount_usdt']
                applied_cf_days.add(cfd)
            nav = (eq / run_shares) if run_shares > 0 else 1.0

        net_pnl = eq - run_dep
        rows.append({
            'day': d,
            'equity_usdt': round(eq, 2),
            'cash_usdt': round(float(r.get('cash_usdt') or 0.0), 2),
            'positions_usdt': round(float(r.get('positions_usdt') or max(0.0, eq - float(r.get('cash_usdt') or 0.0))), 2),
            'shares': round(run_shares, 6),
            'net_deposited': round(run_dep, 2),
            'unit_nav': round(nav, 6),
            'twr_return': round(nav - 1.0, 6),
            'net_pnl': round(net_pnl, 2),
            'is_live': False,
        })

    # 当日实时盯市点（严格采用当前 state 份额与净投入）
    cur_nav = (total_eq / st.shares) if st.shares > 0 else 1.0
    cur_pnl = total_eq - st.net_deposited
    live_pt = {
        'day': today_bjt,
        'equity_usdt': round(total_eq, 2),
        'cash_usdt': round(st.cash, 2),
        'positions_usdt': round(pos_val, 2),
        'shares': round(st.shares, 6),
        'net_deposited': round(st.net_deposited, 2),
        'unit_nav': round(cur_nav, 6),
        'twr_return': round(cur_nav - 1.0, 6),
        'net_pnl': round(cur_pnl, 2),
        'is_live': True,
    }
    if not rows or rows[-1]['day'] != today_bjt:
        rows.append(live_pt)
    else:
        rows[-1] = live_pt
    return rows
