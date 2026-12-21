"""V3.1 币安现货自动化主程序（默认模拟盘，带实盘双锁开关与风控熔断）。

用法：
  python -B run_daily.py                # 执行每日收盘扫描（默认模拟盘记账 + 生成报告）
  python -B run_daily.py --status       # 只读查看当前各币状态，不修改账本
  python -B run_daily.py --test-binance # 测试币安 API 连通性、签名认证与余额读取（不下真单）
"""
import argparse
import csv
from dataclasses import replace
from datetime import date, datetime, timezone
import json
from pathlib import Path

from binance_client import BinanceSpotClient
from config import BOT_DIR, Config
from dedicated_proxy import dedicated_binance_proxy
from market_data import get_daily_bars_and_spot
from notifier import push_notifications, save_report
from strategy_v31 import SleeveState, apply_paper_fill, evaluate_sleeve

STATE_PATH = BOT_DIR / 'state.json'
TRADES_CSV = BOT_DIR / 'trades.csv'
EQUITY_CSV = BOT_DIR / 'equity_log.csv'
REPORTS_DIR = BOT_DIR / 'reports'


def atomic_write_json(path: Path, obj: dict):
    tmp = path.with_suffix('.part')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def load_or_init_state(cfg: Config) -> dict:
    if STATE_PATH.exists():
        raw = json.loads(STATE_PATH.read_text(encoding='utf-8'))
        raw['sleeves'] = {k: SleeveState.from_dict(v) for k, v in raw['sleeves'].items()}
        # 自动补充配置里新增的币种
        per_sleeve = cfg.initial_capital_usdt / len(cfg.symbols)
        for s in cfg.symbols:
            if s not in raw['sleeves']:
                raw['sleeves'][s] = SleeveState(symbol=s, cash_usdt=per_sleeve)
        return raw
    per_sleeve = cfg.initial_capital_usdt / len(cfg.symbols)
    return {
        'created_utc': datetime.now(timezone.utc).isoformat(),
        'peak_equity_usdt': cfg.initial_capital_usdt,
        'sleeves': {s: SleeveState(symbol=s, cash_usdt=per_sleeve) for s in cfg.symbols},
    }


def save_state(state_obj: dict):
    serializable = {
        'created_utc': state_obj['created_utc'],
        'updated_utc': datetime.now(timezone.utc).isoformat(),
        'peak_equity_usdt': state_obj['peak_equity_usdt'],
        'sleeves': {k: v.to_dict() for k, v in state_obj['sleeves'].items()},
    }
    atomic_write_json(STATE_PATH, serializable)


def append_csv(path: Path, row: dict):
    exists = path.exists()
    with path.open('a', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if not exists:
            w.writeheader()
        w.writerow(row)


def execute_live_order(client: BinanceSpotClient, state: SleeveState, sig, cfg: Config, free_balances: dict):
    """实盘下单：带单笔硬上限、真实余额核对与交易所级幂等 clientOrderId。"""
    base_asset = sig.symbol.replace('USDT', '')
    cid = f'V31_{sig.symbol}_{sig.day.replace("-", "")}_{sig.action[0]}'

    if sig.action == 'BUY':
        avail_usdt = free_balances.get('USDT', 0.0)
        spend = min(sig.spend_usdt, cfg.max_single_order_usdt, avail_usdt * 0.995)
        if spend < 12.0:
            raise RuntimeError(f'{sig.symbol} 可用 USDT 不足或低于最小额: spend={spend:.2f}, avail={avail_usdt:.2f}')
        resp = client.market_buy_usdt(sig.symbol, spend, client_order_id=cid, test_only=False)
        exec_qty = float(resp.get('executedQty', 0.0))
        quote_spent = float(resp.get('cummulativeQuoteQty', spend))
        avg_px = quote_spent / exec_qty if exec_qty > 0 else sig.close
        state.cash_usdt = max(0.0, state.cash_usdt - quote_spent)
        state.qty = exec_qty
        state.entry_price = avg_px
        state.entry_date = sig.day
        state.entry_cost_usdt = quote_spent
        state.ref_price = sig.close
        state.locked_stop = avg_px * (1.0 - sig.stop_width)
        state.last_processed_day = sig.day
        return dict(day=sig.day, symbol=sig.symbol, side='LIVE_BUY', price=avg_px,
                    qty=exec_qty, usdt=quote_spent, stop=state.locked_stop, pnl_usdt=0.0)

    if sig.action == 'SELL':
        avail_coin = free_balances.get(base_asset, 0.0)
        sell_qty = min(state.qty, avail_coin)
        resp = client.market_sell_qty(sig.symbol, sell_qty, client_order_id=cid, test_only=False)
        exec_qty = float(resp.get('executedQty', sell_qty))
        proceeds = float(resp.get('cummulativeQuoteQty', 0.0))
        avg_px = proceeds / exec_qty if exec_qty > 0 else sig.close
        pnl = proceeds - state.entry_cost_usdt
        state.cash_usdt += proceeds
        state.qty = 0.0
        state.locked_stop = 0.0
        state.ref_price = sig.close
        state.entry_price = 0.0
        state.entry_date = ''
        state.entry_cost_usdt = 0.0
        state.last_processed_day = sig.day
        return dict(day=sig.day, symbol=sig.symbol, side='LIVE_SELL', price=avg_px,
                    qty=exec_qty, usdt=proceeds, stop=0.0, pnl_usdt=pnl)
    return None


def fmt_px(x: float) -> str:
    if x >= 100:
        return f'{x:,.2f}'
    if x >= 1:
        return f'{x:.3f}'
    return f'{x:.5f}'


def test_binance_connection(cfg: Config):
    client = BinanceSpotClient(cfg.binance_base_url, cfg.api_key, cfg.api_secret, cfg.https_proxy)
    print(f'测试节点: {cfg.binance_base_url}  代理: {cfg.https_proxy or "系统默认"}')
    print(f'监控币种 ({len(cfg.symbols)}个): {", ".join(cfg.symbols)}')
    print(f'资金配置: 总预算 {cfg.initial_capital_usdt:,.2f} USDT | 单笔上限 {cfg.max_single_order_usdt:,.2f} USDT | 实盘开关: {"已开启" if cfg.is_live_armed else "关闭(安全)"}')
    client.ping()
    st = client.server_time_ms()
    print(f'[OK] 公共行情连通 | 服务器时间 {st}')
    for sym in cfg.symbols:
        px = client.get_price(sym)
        bars = client.get_completed_daily_klines(sym, limit=220)
        print(f'  [行情OK] {sym:8s} 现价 {fmt_px(px):>10s} | 已收盘日K {len(bars)} 根 (最新 {bars[-1][0]})')
    if cfg.api_key and cfg.api_secret:
        bal = client.get_free_balances()
        print(f'[OK] API 签名与 IP 白名单认证通过 | 现货可用 USDT: {bal.get("USDT", 0.0):,.2f}')
        for sym in cfg.symbols:
            client.market_buy_usdt(sym, 20.0, f'V31_TEST_{sym}', test_only=True)
            print(f'  [下单测试OK] {sym} (/api/v3/order/test 通过，未产生真实成交)')
    else:
        print('[提示] 未配置 BINANCE_API_KEY / SECRET，仅验证了公共行情接口。')


def run_once(cfg: Config, status_only: bool = False):
    live = cfg.is_live_armed and not status_only
    if cfg.live_trading and not cfg.is_live_armed:
        print('[安全拦截] LIVE_TRADING=true 但未同时满足 LIVE_CONFIRM=I_UNDERSTAND_REAL_MONEY 和 API 密钥，已自动降级为模拟盘！')

    mode_label = 'LIVE 实盘' if live else ('STATUS 只读' if status_only else 'PAPER 模拟盘')
    client = BinanceSpotClient(cfg.binance_base_url, cfg.api_key, cfg.api_secret, cfg.https_proxy)
    state_obj = load_or_init_state(cfg)
    sleeves = state_obj['sleeves']
    today_utc = datetime.now(timezone.utc).date()

    # 1. 先拉取所有币种最新完整日线与现价，并校验新鲜度
    market_snap = {}
    sources = set()
    for sym in cfg.symbols:
        bars, spot, src = get_daily_bars_and_spot(client, sym, allow_fallback=not live)
        latest_day = date.fromisoformat(bars[-1][0])
        if (today_utc - latest_day).days > cfg.data_stale_max_days:
            raise RuntimeError(f'{sym} 行情过期：最新完整日线为 {latest_day}，今日 UTC 为 {today_utc}')
        market_snap[sym] = (bars, spot, src)
        sources.add(src)

    # 2. 计算当前组合总净值与回撤熔断状态
    total_equity_before = sum(sleeves[s].cash_usdt + sleeves[s].qty * market_snap[s][1] for s in cfg.symbols)
    peak = max(state_obj['peak_equity_usdt'], total_equity_before)
    dd = total_equity_before / peak - 1.0 if peak > 0 else 0.0
    circuit_tripped = dd <= -cfg.max_portfolio_drawdown

    free_balances = client.get_free_balances() if live else {}
    signals = []
    fills = []
    report_day = max(market_snap[s][0][-1][0] for s in cfg.symbols)

    # 3. 逐币计算 V3.1 信号并执行（先卖后买，释放 USDT）
    evaluated = [(sym, evaluate_sleeve(sleeves[sym], market_snap[sym][0], cfg)) for sym in cfg.symbols]
    evaluated.sort(key=lambda item: 0 if item[1].action == 'SELL' else 1)

    for sym, sig in evaluated:
        st = sleeves[sym]
        _, spot, _ = market_snap[sym]

        if sig.action == 'BUY' and circuit_tripped:
            sig = type(sig)(**{**sig.__dict__, 'action': 'FLAT', 'spend_usdt': 0.0,
                               'reason': f'组合回撤熔断({dd:.1%})，暂停新开多仓'})
        signals.append((sym, sig, spot))

        if status_only or sig.action == 'ALREADY_DONE':
            continue

        if live and sig.action in ('BUY', 'SELL'):
            fill = execute_live_order(client, st, sig, cfg, free_balances)
            free_balances = client.get_free_balances()
        else:
            fill = apply_paper_fill(st, sig, exec_price=spot, fee=cfg.est_one_way_fee)

        if fill:
            fills.append(fill)
            append_csv(TRADES_CSV, {**fill, 'mode': mode_label})

    # 4. 更新净值并持久化状态
    total_equity_after = sum(sleeves[s].cash_usdt + sleeves[s].qty * market_snap[s][1] for s in cfg.symbols)
    state_obj['peak_equity_usdt'] = max(peak, total_equity_after)
    if not status_only:
        save_state(state_obj)
        append_csv(EQUITY_CSV, {
            'day': report_day,
            'run_utc': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
            'mode': mode_label,
            'equity_usdt': round(total_equity_after, 2),
            'peak_usdt': round(state_obj['peak_equity_usdt'], 2),
            'drawdown': round(total_equity_after / state_obj['peak_equity_usdt'] - 1.0, 4),
            'positions': sum(1 for s in cfg.symbols if sleeves[s].qty > 0),
        })

    # 5. 生成并输出每日报告
    signals_by_sym = {sym: (sig, spot) for sym, sig, spot in signals}
    lines = [
        f'# V3.1 每日信号与账户报告（{report_day}）',
        '',
        f'- 运行模式：**{mode_label}** | 行情源：`{", ".join(sorted(sources))}`',
        f'- 当前总净值：**{total_equity_after:,.2f} USDT**（初始 {cfg.initial_capital_usdt:,.2f}，收益 {total_equity_after / cfg.initial_capital_usdt - 1:+.2%}，当前回撤 {total_equity_after / state_obj["peak_equity_usdt"] - 1:.2%}）',
        f'- 持仓币数：{sum(1 for s in cfg.symbols if sleeves[s].qty > 0)} / {len(cfg.symbols)} | 今日成交：{len(fills)} 笔'
        + (' | **已触发回撤熔断**' if circuit_tripped else ''),
        '',
        '| 币种 | 最新收盘 | MA200 偏离 | 4×ATR宽 | 今日信号 | 当前状态 / 说明 |',
        '|---|---:|---:|---:|---|---|',
    ]
    for sym in cfg.symbols:
        sig, spot = signals_by_sym[sym]
        st = sleeves[sym]
        ma_gap = sig.close / sig.ma200 - 1.0
        pos_txt = f'持仓 {st.qty:.4g} (锁止损 {fmt_px(st.locked_stop)})' if st.qty > 0 else '空仓'
        lines.append(
            f'| {sym} | {fmt_px(sig.close)} | {ma_gap:+.1%} | {sig.stop_width:.1%} | **{sig.action}** | {pos_txt}；{sig.reason} |'
        )
    if fills:
        lines.extend(['', '## 今日成交明细', ''])
        for fl in fills:
            lines.append(
                f'- `{fl["symbol"]}` **{fl["side"]}** 数量 {fl["qty"]:.6g} @ {fmt_px(fl["price"])} '
                f'(金额 {fl["usdt"]:.2f} USDT，锁止损 {fmt_px(fl["stop"])}，盈亏 {fl["pnl_usdt"]:+.2f})'
            )

    md = '\n'.join(lines)
    print(md)
    if not status_only:
        path = save_report(REPORTS_DIR, report_day, md)
        print(f'\n[已保存报告] {path}')
        push_notifications(cfg, f'V3.1 每日报告 ({report_day} | {mode_label})', md)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--status', action='store_true', help='只读查看状态，不写入账本或下单')
    parser.add_argument('--test-binance', action='store_true', help='测试币安 API 连通性与下单测试接口')
    parser.add_argument('--test-notify', action='store_true', help='发送一条测试通知（邮箱/Webhook/Telegram）')
    args = parser.parse_args()
    cfg = Config.from_env()
    if args.test_notify:
        sent = push_notifications(cfg, 'V3.1 机器人推送测试', '如果你收到这条消息，说明每日 08:10 自动报告推送已彻底通畅！')
        print('[OK] 已发送测试通知到:' if sent else '[提示] 未配置任何推送通道（请在 .env 填写邮箱或 Webhook）', ', '.join(sent))
        return

    with dedicated_binance_proxy(cfg.https_proxy) as proxy_url:
        run_cfg = replace(cfg, https_proxy=proxy_url)
        if args.test_binance:
            test_binance_connection(run_cfg)
        else:
            run_once(run_cfg, status_only=args.status)


if __name__ == '__main__':
    main()
