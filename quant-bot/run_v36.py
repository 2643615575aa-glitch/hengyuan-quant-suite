"""V3.6 币安现货实盘主程序（统一现金池 + 30/90/180 相对强度分配 + 60天协方差新仓风控）。

用法：
  python -B run_v36.py                # 每日收盘执行（实盘或模拟盘由 .env 双锁决定）
  python -B run_v36.py --status       # 只读查看当前各币状态、强度排名与触发价，不改账本
  python -B run_v36.py --test-binance # 无真单自检（行情、余额、5币测试下单）
  python -B run_v36.py --test-notify  # 发送测试推送邮件/Webhook
"""
import argparse
import csv
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timezone
import json
from pathlib import Path

from binance_client import BinanceSpotClient
from config import BOT_DIR, Config
from dedicated_proxy import BACKUP_NODE_CONFIG, NODE_CONFIG, dedicated_binance_proxy, ordered_proxy_stages
from gate_client import GateSpotClient
from intraday_guard import evaluate_intraday_emergency, save_guard_status
from market_data import get_daily_bars_and_spot
from notifier import push_notifications, save_report
from reconcile import reconcile_portfolio
from strategy_v31 import compute_indicators
from strategy_v36 import (
    EXIT_BUFFER,
    CoinState,
    PortfolioState,
    strength_at,
)
from strategy_v37 import is_crypto_symbol, multi_cov_at
from strategy_v38 import decide_v38, efficiency_ratio_from_bars, paper_execute_v38, tiered_trail_k

STATE_PATH = BOT_DIR / 'state_v36.json'
TRADES_CSV = BOT_DIR / 'trades_v36.csv'
EQUITY_CSV = BOT_DIR / 'equity_v36.csv'
REPORTS_DIR = BOT_DIR / 'reports_v36'
HEALTH_PATH = BOT_DIR / 'last_run_status.json'


def fmt_px(x: float) -> str:
    if x >= 100:
        return f'{x:,.2f}'
    if x >= 1:
        return f'{x:.3f}'
    return f'{x:.5f}'


def atomic_write_json(path: Path, obj: dict):
    tmp = path.with_suffix('.part')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def append_csv(path: Path, row: dict):
    exists = path.exists()
    fieldnames = list(row.keys())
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


def load_or_init_state(cfg: Config) -> PortfolioState:
    if STATE_PATH.exists():
        st = PortfolioState.from_dict(json.loads(STATE_PATH.read_text(encoding='utf-8')))
        for s in cfg.symbols:
            st.coins.setdefault(s, CoinState())
        st.ensure_fund_fields(cfg.initial_capital_usdt)
        return st
    st = PortfolioState(
        cash=cfg.initial_capital_usdt,
        coins={s: CoinState() for s in cfg.symbols},
        last_processed_day='',
        peak_equity=cfg.initial_capital_usdt,
        created_utc=datetime.now(timezone.utc).isoformat(),
        shares=cfg.initial_capital_usdt,
        net_deposited=cfg.initial_capital_usdt,
        peak_nav=1.0,
    )
    return st


def save_state(st: PortfolioState):
    data = st.to_dict()
    data['updated_utc'] = datetime.now(timezone.utc).isoformat()
    atomic_write_json(STATE_PATH, data)


def execute_live(client: BinanceSpotClient, st: PortfolioState, sells, buys, cfg: Config, day: str):
    """实盘执行：先卖后买；支持部分成交余量追踪，卖出受阻时严禁新买单超额占用槽位。"""
    fills, skips = [], []
    free_bal = client.get_free_balances()
    pool_cash_before = st.cash

    for s in sells:
        cs = st.coins[s]
        flt = client.get_symbol_filters(s)
        avail = free_bal.get(flt['baseAsset'], 0.0)
        sell_qty = min(cs.qty, avail)
        px = client.get_price(s)
        if sell_qty * px < flt['minNotional']:
            cs.retry = True
            skips.append((day, s, 'exit_blocked'))
            continue
        cid = f'V38_{s}_{day.replace("-", "")}_S'
        if hasattr(client, 'protected_sell_qty'):
            resp, emeta = client.protected_sell_qty(s, sell_qty, client_order_id=cid, test_only=False)
        else:
            resp = client.market_sell_qty(s, sell_qty, client_order_id=cid, test_only=False)
            emeta = {'exec_type': 'MARKET', 'spread_bps': 0.0, 'slippage_bps': 0.0}
        exec_qty = float(resp.get('executedQty', 0.0))
        proceeds = float(resp.get('cummulativeQuoteQty', 0.0))
        if exec_qty <= 0:
            cs.retry = True
            skips.append((day, s, 'sell_zero_fill'))
            continue
        avg_px = proceeds / exec_qty if proceeds > 0 else px
        sold_ratio = min(1.0, exec_qty / cs.qty) if cs.qty > 0 else 1.0
        cost_closed = cs.entry_cost * sold_ratio
        pnl = proceeds - cost_closed
        st.cash += proceeds
        fills.append(dict(day=day, symbol=s, side='LIVE_SELL', qty=exec_qty, price=avg_px,
                          usdt=proceeds, fee=proceeds * cfg.est_one_way_fee, pnl_usdt=pnl,
                          exec_type=emeta.get('exec_type', 'MARKET'),
                          spread_bps=emeta.get('spread_bps', 0.0),
                          slippage_bps=emeta.get('slippage_bps', 0.0)))
        rem_qty = max(0.0, cs.qty - exec_qty)
        step = flt.get('stepSize', 0.0) or 0.0
        # 若发生部分成交且剩余仓位仍达到交易所最小成交额，保留余量并标记次日继续重试卖出
        if rem_qty > max(1e-12, step) and rem_qty * avg_px >= flt['minNotional']:
            cs.qty = rem_qty
            cs.entry_cost = max(0.0, cs.entry_cost - cost_closed)
            cs.retry = True
            skips.append((day, s, 'sell_partial_rem'))
        else:
            st.coins[s] = CoinState(ref=cs.ref)

    if buys:
        free_bal = client.get_free_balances()
        avail_usdt = min(pool_cash_before, free_bal.get('USDT', 0.0) * 0.995)
        # 卖出完成后按真实剩余持仓重新核算已用槽位与加密席位，防止 exit_blocked 导致超配
        active_slots = sum(1 for sym in cfg.symbols if sym in st.coins and st.coins[sym].qty > 0)
        active_crypto = sum(1 for sym in cfg.symbols if sym in st.coins and st.coins[sym].qty > 0 and is_crypto_symbol(sym))
        slot_cap = min(len(cfg.symbols), cfg.max_slots) if cfg.max_slots > 0 else len(cfg.symbols)
        for item in buys:
            s, budget, width, _, meta = item if len(item) == 5 else (*item, {})
            is_add = bool(meta.get('is_add')) and s in st.coins and st.coins[s].qty > 0
            if not is_add:
                if active_slots >= slot_cap:
                    skips.append((day, s, 'slot_full_after_sell'))
                    continue
                if cfg.crypto_cap > 0 and is_crypto_symbol(s) and active_crypto >= cfg.crypto_cap:
                    skips.append((day, s, 'crypto_cap_after_sell'))
                    continue
            flt = client.get_symbol_filters(s)
            min_n = max(12.0, flt['minNotional'])
            dyn_max_order = cfg.effective_max_single_order(st)
            spend = min(budget, dyn_max_order, avail_usdt)
            if cfg.max_single_pos_ratio > 0:
                live_px_map = {}
                for sym_k in cfg.symbols:
                    if sym_k in st.coins and st.coins[sym_k].qty > 0:
                        try:
                            live_px_map[sym_k] = client.get_price(sym_k)
                        except Exception:
                            live_px_map[sym_k] = st.coins[sym_k].entry_price
                eq_est = st.cash + sum(st.coins[k].qty * live_px_map.get(k, 0.0) for k in live_px_map)
                cur_sym_val = st.coins[s].qty * live_px_map.get(s, 0.0) if (s in st.coins and st.coins[s].qty > 0) else 0.0
                pos_room = max(0.0, eq_est * cfg.max_single_pos_ratio - cur_sym_val)
                if spend > pos_room + 1e-6:
                    spend = pos_room
                    if spend < min_n:
                        skips.append((day, s, 'single_pos_cap'))
                        continue
            if spend < min_n:
                skips.append((day, s, 'entry_floor'))
                continue
            # 退出金额安全检查：首次建仓按本单金额核算；盈利扩仓合并已有持仓市值核算，避免误拦截有效二次扩仓
            existing_val = 0.0
            if is_add and s in st.coins and st.coins[s].qty > 0:
                try:
                    existing_val = st.coins[s].qty * client.get_price(s)
                except Exception:
                    existing_val = st.coins[s].entry_cost
            if (existing_val + spend) * (1.0 - width) * (1.0 - EXIT_BUFFER) < flt['minNotional']:
                skips.append((day, s, 'entry_floor'))
                continue
            add_step = int(meta.get('add_step', 1)) if is_add else 0
            cid = f'V38_{s}_{day.replace("-", "")}_A{add_step}' if is_add else f'V38_{s}_{day.replace("-", "")}_B'
            if hasattr(client, 'protected_buy_usdt'):
                resp, emeta = client.protected_buy_usdt(s, spend, client_order_id=cid, test_only=False)
            else:
                resp = client.market_buy_usdt(s, spend, client_order_id=cid, test_only=False)
                emeta = {'exec_type': 'MARKET', 'spread_bps': 0.0, 'slippage_bps': 0.0}
            exec_qty = float(resp.get('executedQty', 0.0))
            spent = float(resp.get('cummulativeQuoteQty', 0.0))
            if exec_qty <= 0 or spent <= 0:
                skips.append((day, s, 'buy_zero_fill'))
                continue
            # 精确扣除币安按基础币种收取的现货手续费，使本地账本持仓数量与交易所真实可用余额零漂移
            base_fee = sum(
                float(f.get('commission', 0.0))
                for f in (resp.get('fills') or [])
                if (f.get('commissionAsset') or '').upper() == (flt.get('baseAsset') or '').upper()
            )
            net_qty = max(0.0, exec_qty - base_fee) if base_fee < exec_qty else exec_qty
            avg_px = spent / exec_qty
            st.cash = max(0.0, st.cash - spent)
            avail_usdt = max(0.0, avail_usdt - spent)
            cs = st.coins[s]
            if is_add:
                cs.qty += net_qty
                cs.entry_cost += spent
                cs.adds_done = add_step
                cs.stop = max(cs.stop, avg_px * (1.0 - width))
                side_lbl = 'LIVE_ADD'
            else:
                cs.qty = net_qty
                cs.stop = avg_px * (1.0 - width)
                cs.retry = False
                cs.entry_day = day
                cs.entry_price = avg_px
                cs.entry_cost = spent
                cs.entry_atr = float(meta.get('atr', 0.0))
                cs.init_stop_dist = max(1e-9, avg_px - cs.stop)
                cs.target_budget = float(meta.get('target_budget', spent))
                cs.adds_done = 0
                active_slots += 1
                if is_crypto_symbol(s):
                    active_crypto += 1
                side_lbl = 'LIVE_BUY'
            fills.append(dict(day=day, symbol=s, side=side_lbl, qty=exec_qty, price=avg_px,
                              usdt=spent, fee=spent * cfg.est_one_way_fee, pnl_usdt=0.0,
                              exec_type=emeta.get('exec_type', 'MARKET'),
                              spread_bps=emeta.get('spread_bps', 0.0),
                              slippage_bps=emeta.get('slippage_bps', 0.0)))
    return fills, skips


def build_exchange_client(cfg: Config):
    if cfg.exchange == 'gate':
        return GateSpotClient(
            cfg.gate_base_url, cfg.gate_api_key, cfg.gate_api_secret,
            cfg.https_proxy, account=cfg.gate_account,
        )
    return BinanceSpotClient(cfg.binance_base_url, cfg.api_key, cfg.api_secret, cfg.https_proxy)


def test_binance_connection(cfg: Config):
    client = build_exchange_client(cfg)
    corr_txt = f'ρ<{cfg.corr_cap:.2f}' if cfg.corr_cap > 0 else '多周期协方差柔性控仓'
    ccap_txt = f' · 加密≤{cfg.crypto_cap}席' if cfg.crypto_cap > 0 else ''
    base_url = cfg.gate_base_url if cfg.exchange == 'gate' else cfg.binance_base_url
    print(f'交易所: {cfg.exchange_label} ({cfg.exchange}) | 策略版本: {cfg.strategy_version} 动态跨资产池（最多持 {cfg.max_slots} 仓{ccap_txt} · {corr_txt}）')
    print(f'测试节点: {base_url}  代理: {cfg.https_proxy or "直连/系统默认"}')
    print(f'监控标的 ({len(cfg.symbols)}个): {", ".join(cfg.symbols)}')
    print(f'资金配置: 现金池 {cfg.initial_capital_usdt:,.2f} USDT | 单笔上限 {cfg.max_single_order_usdt:,.2f} USDT | 实盘开关: {"已开启" if cfg.is_live_armed else "关闭(安全)"}')
    client.ping()
    st_ms = client.server_time_ms()
    print(f'[OK] 公共行情连通 | 服务器时间 {st_ms}')
    for sym in cfg.symbols:
        bars, px, src = get_daily_bars_and_spot(client, sym, allow_fallback=False)
        print(f'  [行情OK] {sym:12s} 现价 {fmt_px(px):>10s} | 日K {len(bars)} 根 (最新 {bars[-1][0]}, 源:{src})')
    if cfg.active_api_key and cfg.active_api_secret:
        bal = client.get_free_balances()
        print(f'[OK] API 签名与 IP 白名单认证通过 | 现货可用 USDT: {bal.get("USDT", 0.0):,.2f}')
        for sym in cfg.symbols:
            client.market_buy_usdt(sym, 20.0, f'V37_TEST_{sym}', test_only=True)
            print(f'  [下单前校验OK] {sym} (只读校验通过，未产生真实成交)')


def run_once(cfg: Config, status_only: bool = False):
    live = cfg.is_live_armed and not status_only
    if cfg.live_trading and not cfg.is_live_armed:
        print('[安全拦截] LIVE_TRADING=true 但未同时满足 LIVE_CONFIRM 与 API 密钥，已降级为模拟盘！')

    mode_label = 'LIVE 实盘' if live else ('STATUS 只读' if status_only else 'PAPER 模拟盘')
    client = build_exchange_client(cfg)
    st = load_or_init_state(cfg)
    syms = list(cfg.symbols)
    today_utc = datetime.now(timezone.utc).date()

    # 1. 拉取全部币种已完成日线与现价（实盘严禁降级）
    bars_map, spot_map, sources = {}, {}, set()
    for s in syms:
        bars, spot, src = get_daily_bars_and_spot(client, s, allow_fallback=not live)
        latest = date.fromisoformat(bars[-1][0])
        if (today_utc - latest).days > cfg.data_stale_max_days:
            raise RuntimeError(f'{s} 行情过期：最新完整日线 {latest}，今日 UTC {today_utc}')
        bars_map[s] = bars
        spot_map[s] = spot
        sources.add(src)

    common_days = sorted(set.intersection(*({b[0] for b in bars_map[s]} for s in syms)))
    report_day = common_days[-1]

    # 2. 构造行情指标、横截面强度排名、20日趋势效率 ER20 与多周期协方差矩阵
    mkt = {}
    closes_dict = {}
    series_dict = {}
    er_map = {}
    for s in syms:
        trimmed = [b for b in bars_map[s] if b[0] <= report_day]
        ma, a20 = compute_indicators(trimmed, cfg.ma_window, cfg.atr_window)
        mkt[s] = (trimmed[-1][4], ma, a20)
        closes_dict[s] = {b[0]: b[4] for b in trimmed}
        series_dict[s] = [(b[0], b[4]) for b in trimmed]
        er_map[s] = efficiency_ratio_from_bars(trimmed)

    ranks = strength_at(closes_dict, report_day)
    cov = multi_cov_at(series_dict, report_day)

    already_done = (st.last_processed_day == report_day)
    first_init = (not st.last_processed_day)
    # 兼容新加入组合的标的（ref 尚未初始化时以最新收盘价初始化）
    newly_added = [s for s in syms if st.coins[s].ref <= 0]
    for s in newly_added:
        st.coins[s].ref = mkt[s][0]
    # 清理已移出监控且零持仓的旧标的
    for old_s in [k for k in list(st.coins) if k not in syms and st.coins[k].qty == 0]:
        st.coins.pop(old_s)

    fills, skips, scale_k = [], [], None
    circuit_tripped = False

    use_v38 = cfg.strategy_version.upper().startswith('V3.8')
    pyr_on = use_v38 and cfg.enable_pyramid
    tier_on = use_v38 and cfg.enable_tiered_stop

    if first_init:
        for s in syms:
            st.coins[s].ref = mkt[s][0]
        _, _, _, views, _ = decide_v38(
            st, mkt, ranks, cov, syms, cfg.est_one_way_fee,
            max_slots=cfg.max_slots, corr_cap=cfg.corr_cap, crypto_cap=cfg.crypto_cap,
            enable_pyramid=pyr_on, enable_tiered_stop=tier_on,
            max_single_pos=cfg.max_single_pos_ratio,
            er_map=er_map, add2_min_er=cfg.add2_min_er,
        )
        for s in syms:
            views[s].action = 'INIT_WATCH'
            views[s].reason = f'首次初始化参考价（{views[s].reason}）'
        if not status_only:
            st.last_processed_day = report_day
    elif already_done:
        _, _, _, views, _ = decide_v38(
            st, mkt, ranks, cov, syms, cfg.est_one_way_fee,
            max_slots=cfg.max_slots, corr_cap=cfg.corr_cap, crypto_cap=cfg.crypto_cap,
            enable_pyramid=pyr_on, enable_tiered_stop=tier_on,
            max_single_pos=cfg.max_single_pos_ratio,
            er_map=er_map, add2_min_er=cfg.add2_min_er,
        )
        for s in syms:
            views[s].action = 'INIT_WATCH' if s in newly_added else 'ALREADY_DONE'
            views[s].reason = '新增标的已初始化参考价' if s in newly_added else '今日已处理，跳过防重'
        if newly_added and not status_only:
            save_state(st)
    else:
        # 若中间跳过 1~2 天，先补齐参考极值
        missed_days = [d for d in common_days[:-1] if d > st.last_processed_day]
        for md in missed_days:
            for s in syms:
                mc = closes_dict[s][md]
                if st.coins[s].qty > 0:
                    st.coins[s].ref = max(st.coins[s].ref, mc)
                else:
                    st.coins[s].ref = min(st.coins[s].ref, mc)

        eq_before = st.cash + sum(st.coins[s].qty * spot_map[s] for s in syms)
        st.ensure_fund_fields(cfg.initial_capital_usdt)
        nav_before = eq_before / st.shares if st.shares > 0 else 1.0
        st.peak_equity = max(st.peak_equity, eq_before)
        st.peak_nav = max(st.peak_nav, nav_before)
        dd = nav_before / st.peak_nav - 1.0 if st.peak_nav > 0 else 0.0
        circuit_tripped = dd <= -cfg.max_portfolio_drawdown

        new_st, sells, buys, views, scale_k = decide_v38(
            st, mkt, ranks, cov, syms, cfg.est_one_way_fee,
            max_slots=cfg.max_slots, corr_cap=cfg.corr_cap, crypto_cap=cfg.crypto_cap,
            enable_pyramid=pyr_on, enable_tiered_stop=tier_on,
            max_single_pos=cfg.max_single_pos_ratio,
            er_map=er_map, add2_min_er=cfg.add2_min_er,
        )
        if circuit_tripped and buys:
            for item in buys:
                s = item[0]
                views[s].action = 'BLOCKED'
                views[s].reason = f'组合回撤熔断({dd:.1%})，暂停新开多仓与扩仓'
            buys = []

        if not status_only:
            st = new_st
            if live:
                recon = reconcile_portfolio(client, st, cfg, spot_map, save=True)
                if recon['has_critical']:
                    crit_msgs = [i['message'] for i in recon['issues'] if i['severity'] == 'critical']
                    print('[对账拦截] 检测到严重账实差异：' + '；'.join(crit_msgs))
                    blocked = set(recon['blocked_symbols'])
                    sells = [s for s in sells if s not in blocked]
                    if any(i['code'] == 'cash_shortage' for i in recon['issues']):
                        buys = []
                    else:
                        buys = [b for b in buys if b[0] not in blocked]
                    for m in crit_msgs:
                        skips.append(('RECONCILE', 'ACCOUNT', m))
                    try:
                        push_notifications(
                            cfg,
                            f'【账实差异告警】{cfg.strategy_version} 实盘自动对账拦截',
                            '# 交易所与本地账本自动对账告警\n\n' + '\n'.join(f'- {m}' for m in crit_msgs),
                        )
                    except Exception:
                        pass
                fills, more_skips = execute_live(client, st, sells, buys, cfg, report_day)
                skips.extend(more_skips)
            else:
                fills, skips = paper_execute_v38(
                    st, sells, buys, spot_map, cfg.est_one_way_fee, report_day,
                    max_single_pos=cfg.max_single_pos_ratio,
                )
            st.last_processed_day = report_day
            for fl in fills:
                append_csv(TRADES_CSV, {**fl, 'mode': mode_label})

    # 3. 更新净值并持久化（单位净值 TWR 口径，出入金永不失真）
    st.ensure_fund_fields(cfg.initial_capital_usdt)
    total_eq = st.cash + sum(st.coins[s].qty * spot_map[s] for s in syms)
    unit_nav = total_eq / st.shares if st.shares > 0 else 1.0
    net_pnl = total_eq - st.net_deposited
    st.peak_equity = max(st.peak_equity, total_eq)
    st.peak_nav = max(st.peak_nav, unit_nav)
    cur_dd = unit_nav / st.peak_nav - 1.0 if st.peak_nav > 0 else 0.0
    pos_cnt = sum(1 for s in syms if st.coins[s].qty > 0)
    realized_cap = st.realized_capital()
    eff_max_ord = cfg.effective_max_single_order(st)

    if not status_only and not already_done:
        save_state(st)
        append_csv(EQUITY_CSV, {
            'day': report_day,
            'run_utc': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
            'mode': mode_label,
            'equity_usdt': round(total_eq, 2),
            'cash_usdt': round(st.cash, 2),
            'peak_usdt': round(st.peak_equity, 2),
            'drawdown': round(cur_dd, 4),
            'positions': pos_cnt,
            'shares': round(st.shares, 6),
            'net_deposited': round(st.net_deposited, 2),
            'unit_nav': round(unit_nav, 6),
            'net_pnl': round(net_pnl, 2),
        })

    # 4. 生成报告与推送
    corr_txt = f'ρ<{cfg.corr_cap:.2f} · 多周期协方差' if cfg.corr_cap > 0 else '多周期协方差柔性控仓'
    ccap_txt = f' · 加密≤{cfg.crypto_cap}席' if cfg.crypto_cap > 0 else ''
    v38_txt = ' · 盈利扩仓+阶梯止损' if (pyr_on and tier_on) else (' · 盈利扩仓' if pyr_on else (' · 阶梯止损' if tier_on else ''))
    lines = [
        f'# {cfg.strategy_version} 每日信号与账户报告（{report_day}）',
        '',
        f'- 运行模式：**{mode_label}** | 行情源：`{", ".join(sorted(sources))}`',
        f'- 统一现金池净值：**{total_eq:,.2f} USDT**（现金 {st.cash:,.2f}，净投入 {st.net_deposited:,.2f}，纯盈亏 {net_pnl:+.2f} U，基金净值收益 {unit_nav - 1:+.2%}，回撤 {cur_dd:.2%}）',
        f'- 动态单笔上限：**{eff_max_ord:,.2f} USDT**（已落袋基数 {realized_cap:,.2f} U × {cfg.max_single_order_ratio*100:.0f}%，不含未平仓浮盈）',
        f'- 持仓槽位：{pos_cnt} / {min(len(syms), cfg.max_slots)}（候选池 {len(syms)} 标的{ccap_txt}{v38_txt} · {corr_txt}） | 今日成交：{len(fills)} 笔'
        + (f' | 新仓协方差缩放：{scale_k:.2f}' if scale_k is not None else '')
        + (' | **已触发回撤熔断**' if circuit_tripped else ''),
        '',
        '| 币种 | 最新收盘 | MA200偏离 | 强度排名(倍率) | 3×ATR宽 | 今日信号 | 当前状态 / 说明 |',
        '|---|---:|---:|---:|---:|---|---|',
    ]
    for s in syms:
        v = views[s]
        cs = st.coins[s]
        pos_txt = f'持仓 {cs.qty:.5g}(止损 {fmt_px(cs.stop)})' if cs.qty > 0 else '空仓'
        mult = 1.0 + (v.rank - 0.5)
        lines.append(
            f'| {s} | {fmt_px(v.close)} | {v.close / v.ma - 1:+.1%} | {v.rank:.2f} ({mult:.2f}x) | '
            f'{v.width:.1%} | **{v.action}** | {pos_txt}；{v.reason} |'
        )
    if fills:
        lines.extend(['', '## 今日成交明细', ''])
        for fl in fills:
            lines.append(
                f'- `{fl["symbol"]}` **{fl["side"]}** 数量 {fl["qty"]:.6g} @ {fmt_px(fl["price"])} '
                f'(金额 {fl["usdt"]:.2f} USDT，盈亏 {fl["pnl_usdt"]:+.2f})'
            )
    if skips:
        lines.extend(['', '## 跳过记录', ''])
        for _, sym, rsn in skips:
            lines.append(f'- `{sym}`: {rsn}')

    md = '\n'.join(lines)
    print(md)
    if not status_only:
        path = save_report(REPORTS_DIR, report_day, md)
        print(f'\n[已保存报告] {path}')
        if not already_done:
            should_mail = (cfg.email_mode == 'always') or (cfg.email_mode == 'trades_only' and bool(fills))
            if should_mail or cfg.webhook_url or cfg.telegram_bot_token:
                mail_cfg = cfg if should_mail else replace(cfg, smtp_user='', smtp_pass='')
                sent = push_notifications(mail_cfg, f'{cfg.strategy_version} 每日报告 ({report_day} | {mode_label})', md)
                if sent:
                    print(f'[已推送通知] {", ".join(sent)}')


def _record_health(ok: bool, *, report_day: str = '', error: str = '', proxy_used: str = ''):
    prev = {}
    if HEALTH_PATH.exists():
        try:
            prev = json.loads(HEALTH_PATH.read_text(encoding='utf-8'))
        except Exception:
            prev = {}
    fails = 0 if ok else int(prev.get('consecutive_failures', 0)) + 1
    obj = {
        'ok': ok,
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'report_day': report_day or prev.get('report_day', ''),
        'proxy_used': proxy_used,
        'error': '' if ok else error[:400],
        'consecutive_failures': fails,
    }
    atomic_write_json(HEALTH_PATH, obj)
    return obj


def _send_failure_alert(cfg: Config, err_msg: str, fails: int):
    """实盘/定时运行报错时强制发告警邮件或 Webhook（即便 EMAIL_MODE=off 也必须通知）。"""
    title = f'【紧急告警】{cfg.strategy_version} 实盘巡检失败（连续第 {fails} 次）'
    body = (
        f'# {cfg.strategy_version} 实盘巡检异常告警\n\n'
        f'- 发生时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}\n'
        f'- 连续失败次数：{fails} 次\n'
        f'- 错误详情：`{err_msg[:500]}`\n\n'
        f'请检查节点 IP 是否被币安限制（HTTP 451）或白名单是否变动。\n'
    )
    try:
        sent = push_notifications(cfg, title, body)
        if sent:
            print(f'[已发送异常告警] {", ".join(sent)}')
    except Exception as mail_err:
        print(f'[告警推送失败] {mail_err}')


def run_intraday_guard(cfg: Config) -> dict:
    """盘中黑天鹅极端熔断守卫：空仓零网络消耗；有持仓时检查是否击穿 止损-1.5×ATR 或暴跌≥20%破止损。"""
    st = load_or_init_state(cfg)
    held = [s for s in cfg.symbols if s in st.coins and st.coins[s].qty > 0]
    if not held:
        return save_guard_status(monitored_positions=0, triggered=[])

    # 读取最近快照的 atr20 与前收盘价作为参考基准
    snap_path = BOT_DIR / 'web_snapshot.json'
    atr_map, prev_close_map = {}, {}
    if snap_path.exists():
        try:
            snap = json.loads(snap_path.read_text(encoding='utf-8'))
            for c in snap.get('coins', []):
                atr_map[c['symbol']] = float(c.get('atr20') or 0.0)
                prev_close_map[c['symbol']] = float(c.get('close') or 0.0)
        except Exception:
            pass

    client = build_exchange_client(cfg)
    spot_map = {}
    for s in held:
        spot_map[s] = client.get_price(s)
        if atr_map.get(s, 0.0) <= 0:
            bars, _, _ = get_daily_bars_and_spot(client, s, allow_fallback=not cfg.is_live_armed)
            _, a20 = compute_indicators(bars, cfg.ma_window, cfg.atr_window)
            atr_map[s] = a20
            prev_close_map[s] = bars[-1][4]

    alerts = evaluate_intraday_emergency(st, spot_map, prev_close_map, atr_map)
    if not alerts:
        return save_guard_status(monitored_positions=len(held), triggered=[])

    today_str = datetime.now().strftime('%Y-%m-%d')
    sells = [a['symbol'] for a in alerts]
    mode_label = 'LIVE 黑天鹅护盘' if cfg.is_live_armed else 'PAPER 黑天鹅护盘'
    if cfg.is_live_armed:
        fills, _ = execute_live(client, st, sells, [], cfg, today_str)
    else:
        fills, _ = paper_execute_v38(st, sells, [], spot_map, cfg.est_one_way_fee, today_str)
    for fl in fills:
        fl['side'] = 'LIVE_EMERGENCY_SELL' if cfg.is_live_armed else 'PAPER_EMERGENCY_SELL'
        append_csv(TRADES_CSV, {**fl, 'mode': mode_label})
    save_state(st)

    title = f'【黑天鹅紧急护盘】{cfg.strategy_version} 触发盘中紧急清仓 ({", ".join(sells)})'
    body = '\n'.join([
        f'# {title}',
        f'- 触发时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
        *[f'- `{a["symbol"]}`：{a["reason"]}' for a in alerts],
        f'- 已执行紧急卖出：{len(fills)} 笔',
    ])
    try:
        push_notifications(cfg, title, body)
    except Exception:
        pass
    return save_guard_status(monitored_positions=len(held), triggered=alerts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--status', action='store_true', help='只读查看状态，不写入账本或下单')
    parser.add_argument('--test-binance', '--test-exchange', dest='test_exchange', action='store_true', help='测试交易所 API 连通性与下单前校验（不发真单）')
    parser.add_argument('--test-notify', action='store_true', help='发送一条测试通知')
    parser.add_argument('--intraday-guard', action='store_true', help='执行一次盘中黑天鹅极端护盘巡检')
    parser.add_argument('--reconcile', action='store_true', help='只读核对交易所真实持仓/现金与本地账本是否一致')
    args = parser.parse_args()
    cfg = Config.from_env()
    if args.test_notify:
        sent = push_notifications(cfg, f'{cfg.strategy_version} 机器人推送测试', f'{cfg.strategy_version} 每日 08:10 自动报告推送通道正常！')
        print('[OK] 已发送测试通知到:' if sent else '[提示] 未配置推送通道', ', '.join(sent))
        return

    try:
        # 三层容灾：自动优先使用最近一次成功的健康节点（日本 10818 / 香港 10819 / 本机代理）
        stages = ordered_proxy_stages(cfg.https_proxy)

        for idx, (stage_name, cfg_path) in enumerate(stages):
            ctx = (
                dedicated_binance_proxy(cfg.https_proxy, config_path=cfg_path)
                if cfg_path is not None else nullcontext(cfg.https_proxy)
            )
            try:
                with ctx as proxy_url:
                    run_cfg = replace(cfg, https_proxy=proxy_url)
                    if args.intraday_guard:
                        res = run_intraday_guard(run_cfg)
                        print(json.dumps(res, ensure_ascii=False, indent=2))
                    elif args.reconcile:
                        cli = build_exchange_client(run_cfg)
                        st_r = load_or_init_state(run_cfg)
                        res = reconcile_portfolio(cli, st_r, run_cfg, save=True)
                        print(json.dumps(res, ensure_ascii=False, indent=2))
                    elif args.test_exchange:
                        test_binance_connection(run_cfg)
                    else:
                        run_once(run_cfg, status_only=args.status)
                    if not args.status and not args.test_exchange and not args.intraday_guard and not args.reconcile:
                        st = load_or_init_state(cfg)
                        _record_health(True, report_day=st.last_processed_day, proxy_used=f'{stage_name} ({proxy_url})')
                    break
            except Exception as exc:
                msg = f'{type(exc).__name__}: {exc}'
                is_net_or_451 = any(k in msg for k in (
                    '451', 'ProxyError', 'ReadTimeout', 'ConnectTimeout', 'ConnectionError',
                    'Connection aborted', 'ConnectionReset', 'RemoteDisconnected', '10054',
                    'SSLError', '403', '专属代理启动失败', 'timed out',
                ))
                if idx + 1 < len(stages) and is_net_or_451:
                    next_name = stages[idx + 1][0]
                    print(f'[容灾切换] {stage_name} 异常 ({msg[:120]})，自动切换至 {next_name} 重试…')
                    continue
                raise
    except Exception as exc:
        if not args.status and not args.test_exchange and not args.intraday_guard and not args.reconcile:
            h = _record_health(False, error=str(exc))
            _send_failure_alert(cfg, str(exc), h['consecutive_failures'])
        raise


if __name__ == '__main__':
    main()
