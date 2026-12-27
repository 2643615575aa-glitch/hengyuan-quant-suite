"""V3.6 本地可视化监控网站后端（纯标准库 ThreadingHTTPServer，零额外依赖，绝不暴露密钥）。

接口（全部只读，绝不触发实盘下单）：
- GET /                 -> 前端监控单页应用 (web/index.html)
- GET /api/dashboard    -> 汇总账户净值、5标的指标/强度/触发价、净值历史、成交、报告列表、日志
- GET /api/refresh      -> 实时通过专属代理拉取币安最新价格与日K（只读，不修改账本）
- GET /api/report?day=  -> 读取指定日期的 Markdown 报告原文
"""
import argparse
from contextlib import nullcontext
import csv
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlparse

from backtest_lab import run_backtest_query
from binance_client import BinanceSpotClient
from config import BOT_DIR, Config
from dedicated_proxy import dedicated_binance_proxy
from gate_client import GateSpotClient
from market_data import get_daily_bars_and_spot
from strategy_v31 import compute_indicators
from strategy_v36 import (
    ENTRY_K,
    INITIAL_K,
    MAX_WIDTH,
    PortfolioState,
    strength_at,
)
from strategy_v37 import is_crypto_symbol, multi_cov_at
from strategy_v38 import PYRAMID_STEPS, decide_v38, tiered_trail_k

WEB_DIR = BOT_DIR / 'web'
STATE_PATH = BOT_DIR / 'state_v36.json'
TRADES_CSV = BOT_DIR / 'trades_v36.csv'
EQUITY_CSV = BOT_DIR / 'equity_v36.csv'
REPORTS_DIR = BOT_DIR / 'reports_v36'
LOG_PATH = BOT_DIR / 'scheduler.log'
SNAPSHOT_CACHE = BOT_DIR / 'web_snapshot.json'
HEALTH_PATH = BOT_DIR / 'last_run_status.json'

_LOCK = threading.Lock()


def _today_bjt() -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _read_csv(path: Path):
    if not path.exists():
        return []
    with path.open(encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def _realized_pnl_by_symbol(trade_rows) -> dict[str, float]:
    out: dict[str, float] = {}
    for r in trade_rows:
        side = (r.get('side') or '').upper()
        if 'BUY' in side:
            continue
        sym = (r.get('symbol') or '').upper()
        if not sym:
            continue
        try:
            out[sym] = out.get(sym, 0.0) + float(r.get('pnl_usdt') or 0.0)
        except ValueError:
            pass
    return out


def _fetch_live_snapshot(cfg: Config) -> dict:
    """只读拉取币安最新行情与指标并缓存到 web_snapshot.json（不改 state_v36.json，不下单）。"""
    syms = list(cfg.symbols)
    st = (PortfolioState.from_dict(json.loads(STATE_PATH.read_text(encoding='utf-8')))
          if STATE_PATH.exists() else PortfolioState(cash=cfg.initial_capital_usdt))

    bars_map, spot_map, sources = {}, {}, set()
    with dedicated_binance_proxy(cfg.https_proxy) as proxy_url:
        run_cfg = replace(cfg, https_proxy=proxy_url)
        cli = (
            GateSpotClient(run_cfg.gate_base_url, run_cfg.gate_api_key, run_cfg.gate_api_secret, run_cfg.https_proxy, account=run_cfg.gate_account)
            if run_cfg.exchange == 'gate'
            else BinanceSpotClient(run_cfg.binance_base_url, run_cfg.api_key, run_cfg.api_secret, run_cfg.https_proxy)
        )
        for s in syms:
            bars, spot, src = get_daily_bars_and_spot(cli, s, allow_fallback=not run_cfg.is_live_armed)
            bars_map[s] = bars
            spot_map[s] = spot
            sources.add(src)
        real_usdt = None
        if run_cfg.active_api_key and run_cfg.active_api_secret:
            try:
                bal = cli.get_free_balances()
                real_usdt = bal.get('USDT', 0.0)
            except Exception:
                real_usdt = None

    common_days = sorted(set.intersection(*({b[0] for b in bars_map[s]} for s in syms)))
    latest_day = common_days[-1]
    mkt, closes_dict, series_dict, trimmed_map = {}, {}, {}, {}
    for s in syms:
        trimmed = [b for b in bars_map[s] if b[0] <= latest_day]
        trimmed_map[s] = trimmed
        ma, a20 = compute_indicators(trimmed, cfg.ma_window, cfg.atr_window)
        mkt[s] = (trimmed[-1][4], ma, a20)
        closes_dict[s] = {b[0]: b[4] for b in trimmed}
        series_dict[s] = [(b[0], b[4]) for b in trimmed]

    ranks = strength_at(closes_dict, latest_day)
    cov = multi_cov_at(series_dict, latest_day)
    for s in syms:
        st.coins.setdefault(s)
        if st.coins[s] is None:
            from strategy_v36 import CoinState
            st.coins[s] = CoinState(ref=mkt[s][0])
        elif st.coins[s].ref <= 0:
            st.coins[s].ref = mkt[s][0]

    use_v38 = cfg.strategy_version.upper().startswith('V3.8')
    pyr_on = use_v38 and cfg.enable_pyramid
    tier_on = use_v38 and cfg.enable_tiered_stop
    _, _, _, views, _ = decide_v38(
        st, mkt, ranks, cov, syms, cfg.est_one_way_fee,
        max_slots=cfg.max_slots, corr_cap=cfg.corr_cap, crypto_cap=cfg.crypto_cap,
        enable_pyramid=pyr_on, enable_tiered_stop=tier_on,
    )

    today_bjt = _today_bjt()
    coin_cards = []
    for s in syms:
        c, ma, a20 = mkt[s]
        spot = spot_map[s]
        cs = st.coins[s]
        rk = ranks[s]
        mult = 1.0 + (rk - 0.5)
        width = INITIAL_K * a20 / c
        ref_base = min(cs.ref, c) if cs.qty == 0 else max(cs.ref, c)
        reb_trigger = ref_base + ENTRY_K * a20
        buy_trigger = max(ma, reb_trigger)
        need_pct = (buy_trigger / spot - 1.0) if spot > 0 else 0.0
        planned_sell_trigger = round(buy_trigger * max(0.0, 1.0 - width), 6)
        trimmed = trimmed_map[s]
        spark = [round(b[4], 6) for b in trimmed[-14:]] + [round(spot, 6)]
        tail_180 = trimmed[-180:]
        series_dates = [b[0] for b in tail_180]
        series_closes = [round(b[4], 6) for b in tail_180]
        if not series_dates or series_dates[-1] < today_bjt:
            series_dates.append(today_bjt)
            series_closes.append(round(spot, 6))
        else:
            series_closes[-1] = round(spot, 6)
        chg_1d = (spot / c - 1.0) if c > 0 else 0.0
        chg_7d = (spot / trimmed[-8][4] - 1.0) if len(trimmed) >= 8 and trimmed[-8][4] > 0 else 0.0
        coin_cards.append(dict(
            symbol=s,
            is_crypto=is_crypto_symbol(s),
            spot=spot,
            close=c,
            chg_1d=chg_1d,
            chg_7d=chg_7d,
            spark=spark,
            series_dates=series_dates,
            series_closes=series_closes,
            ma200=ma,
            ma_gap=spot / ma - 1.0,
            atr20=a20,
            stop_width=width,
            vol_blocked=width > MAX_WIDTH,
            rank=rk,
            multiplier=mult,
            qty=cs.qty,
            position_usdt=cs.qty * spot,
            locked_stop=cs.stop,
            entry_price=cs.entry_price,
            entry_day=cs.entry_day,
            entry_cost=cs.entry_cost,
            ref_price=cs.ref,
            buy_trigger=buy_trigger,
            need_pct=need_pct,
            planned_sell_trigger=planned_sell_trigger,
            sell_trigger=cs.stop if (cs.qty > 0 and cs.stop > 0) else planned_sell_trigger,
            sell_drop_pct=((cs.stop / spot - 1.0) if (cs.qty > 0 and cs.stop > 0 and spot > 0) else -width),
            action=views[s].action,
            reason=views[s].reason,
        ))

    snap = dict(
        fetched_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        fetched_day=today_bjt,
        strategy_version=cfg.strategy_version,
        crypto_cap=cfg.crypto_cap,
        latest_bar_day=latest_day,
        sources=sorted(sources),
        real_exchange_usdt=real_usdt,
        coins=coin_cards,
    )
    SNAPSHOT_CACHE.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding='utf-8')
    return snap


def build_payload(force_refresh: bool = False) -> dict:
    cfg = Config.from_env(reload_env=True)
    st = (PortfolioState.from_dict(json.loads(STATE_PATH.read_text(encoding='utf-8')))
          if STATE_PATH.exists() else PortfolioState(cash=cfg.initial_capital_usdt))
    today_bjt = _today_bjt()

    snap = None
    if force_refresh or not SNAPSHOT_CACHE.exists():
        with _LOCK:
            snap = _fetch_live_snapshot(cfg)
    else:
        try:
            snap = json.loads(SNAPSHOT_CACHE.read_text(encoding='utf-8'))
            # 若跨日、已有更新的收盘日线、标的池/策略版本变化、或缺少可选曲线字段，自动刷新
            snap_syms = [c['symbol'] for c in snap.get('coins', [])]
            has_fields = all(
                'spark' in c and 'series_closes' in c and 'planned_sell_trigger' in c
                for c in snap.get('coins', [])
            )
            stale = (
                not has_fields
                or snap_syms != list(cfg.symbols)
                or snap.get('fetched_day') != today_bjt
                or snap.get('strategy_version') != cfg.strategy_version
                or snap.get('crypto_cap') != cfg.crypto_cap
                or (st.last_processed_day and snap.get('latest_bar_day', '') < st.last_processed_day)
            )
            if stale:
                with _LOCK:
                    snap = _fetch_live_snapshot(cfg)
        except Exception:
            with _LOCK:
                snap = _fetch_live_snapshot(cfg)

    equity_rows = _read_csv(EQUITY_CSV)
    raw_trades = _read_csv(TRADES_CSV)
    trade_rows = list(reversed(raw_trades))
    realized_by_sym = _realized_pnl_by_symbol(raw_trades)

    # 每次请求都直接叠加最新 state_v36.json 持仓/止损与成交盈亏，保证持仓一变页面立刻反应
    unrealized_total = 0.0
    pos_val = 0.0
    for c in snap.get('coins', []):
        s = c['symbol']
        spot = float(c.get('spot') or 0.0)
        cs = st.coins.get(s)
        qty = float(cs.qty) if cs else 0.0
        entry_price = float(cs.entry_price) if cs else 0.0
        entry_day = (cs.entry_day or '') if cs else ''
        entry_cost = float(cs.entry_cost) if cs else 0.0
        if qty > 0 and entry_cost <= 0 and entry_price > 0:
            entry_cost = qty * entry_price
        locked_stop = float(cs.stop) if cs else 0.0
        val = qty * spot
        pos_val += val
        unr = (val - entry_cost) if (qty > 0 and entry_cost > 0) else 0.0
        unr_pct = (val / entry_cost - 1.0) if (qty > 0 and entry_cost > 0) else 0.0
        unrealized_total += unr
        realized = realized_by_sym.get(s, 0.0)
        planned_stop = float(c.get('planned_sell_trigger') or 0.0)
        width = float(c.get('stop_width') or 0.0)
        c['is_crypto'] = is_crypto_symbol(s)
        c['qty'] = qty
        c['position_usdt'] = round(val, 2)
        c['entry_price'] = entry_price
        c['entry_day'] = entry_day
        c['entry_cost'] = round(entry_cost, 2)
        c['locked_stop'] = locked_stop
        c['sell_trigger'] = locked_stop if (qty > 0 and locked_stop > 0) else planned_stop
        c['sell_drop_pct'] = ((locked_stop / spot - 1.0) if (qty > 0 and locked_stop > 0 and spot > 0) else -width)
        c['unrealized_pnl_usdt'] = round(unr, 2)
        c['unrealized_pnl_pct'] = unr_pct
        c['realized_pnl_usdt'] = round(realized, 2)
        adds_done = int(getattr(cs, 'adds_done', 0)) if cs else 0
        entry_atr = float(getattr(cs, 'entry_atr', 0.0)) if cs else 0.0
        init_sd = float(getattr(cs, 'init_stop_dist', 0.0)) if cs else 0.0
        c['adds_done'] = adds_done
        c['trail_k'] = tiered_trail_k(spot, entry_price, init_sd, enabled=cfg.strategy_version.upper().startswith('V3.8') and cfg.enable_tiered_stop) if qty > 0 else 4.0
        c['next_add_price'] = (
            round(entry_price + PYRAMID_STEPS[adds_done][0] * entry_atr, 6)
            if (qty > 0 and entry_price > 0 and entry_atr > 0 and adds_done < len(PYRAMID_STEPS))
            else None
        )
        c['holding_status'] = (
            'holding' if qty > 0
            else ('vol_blocked' if c.get('vol_blocked') else ('buy_signal' if c.get('action') == 'BUY' else 'flat'))
        )

    total_eq = st.cash + pos_val
    peak = max(st.peak_equity, total_eq, cfg.initial_capital_usdt)
    dd = total_eq / peak - 1.0 if peak > 0 else 0.0
    realized_total = round(sum(realized_by_sym.values()), 2)
    total_pnl_usdt = round(total_eq - cfg.initial_capital_usdt, 2)

    # 实时把当日最新账户净值追加到曲线末尾，保证曲线永远反映当下持仓和价格
    live_eq_rows = list(equity_rows)
    if not live_eq_rows or live_eq_rows[-1].get('day') != today_bjt:
        live_eq_rows.append({
            'day': today_bjt,
            'equity_usdt': f'{total_eq:.2f}',
            'cash_usdt': f'{st.cash:.2f}',
            'positions_usdt': f'{pos_val:.2f}',
            'is_live': True,
        })
    else:
        live_eq_rows[-1] = {
            **live_eq_rows[-1],
            'equity_usdt': f'{total_eq:.2f}',
            'cash_usdt': f'{st.cash:.2f}',
            'positions_usdt': f'{pos_val:.2f}',
            'is_live': True,
        }

    reports = sorted([p.stem for p in REPORTS_DIR.glob('*.md')], reverse=True) if REPORTS_DIR.exists() else []
    report_contents = {
        day: (REPORTS_DIR / f'{day}.md').read_text(encoding='utf-8')
        for day in reports[:14]
    }
    log_tail = ''
    if LOG_PATH.exists():
        lines = LOG_PATH.read_text(encoding='utf-8', errors='replace').splitlines()
        log_tail = '\n'.join(lines[-80:])

    # 巡检健康状态检测：一旦最近一次定时巡检报错或停更超过 1 天，立刻在网站顶部亮红告警
    health_alert = ''
    health_info = {}
    if HEALTH_PATH.exists():
        try:
            health_info = json.loads(HEALTH_PATH.read_text(encoding='utf-8'))
        except Exception:
            health_info = {}
    if health_info and not health_info.get('ok', True):
        cnt = health_info.get('consecutive_failures', 1)
        health_alert = f"最近定时巡检失败（连续 {cnt} 次，{health_info.get('time', '')}）：{health_info.get('error', '')}"
    elif st.last_processed_day:
        try:
            lag_days = (datetime.now(timezone.utc).date() - datetime.strptime(st.last_processed_day, '%Y-%m-%d').date()).days
            if lag_days > 1:
                health_alert = f"实盘巡检已停更 {lag_days - 1} 天（最后成功处理日线：{st.last_processed_day}），请检查运行日志与代理节点！"
        except Exception:
            pass
    if not health_alert and not health_info and log_tail:
        exit_lines = [ln for ln in log_tail.splitlines() if 'Exit code:' in ln]
        if exit_lines and 'Exit code: 0' not in exit_lines[-1]:
            health_alert = f"最近一次定时任务异常退出（{exit_lines[-1].strip()}），请检查运行日志！"

    slot_cap = min(len(cfg.symbols), cfg.max_slots)
    ccap_txt = f' · 加密≤{cfg.crypto_cap}席' if cfg.crypto_cap > 0 else ''
    use_v38 = cfg.strategy_version.upper().startswith('V3.8')
    v38_txt = ' · 盈利扩仓+阶梯止损' if (use_v38 and cfg.enable_pyramid and cfg.enable_tiered_stop) else ''
    corr_txt = f'ρ<{cfg.corr_cap:.2f} · 多周期协方差' if cfg.corr_cap > 0 else '多周期协方差柔性控仓'
    return dict(
        version=f'{cfg.strategy_version} 动态跨资产池（{len(cfg.symbols)}选{slot_cap}{ccap_txt}{v38_txt} · {corr_txt}）',
        exchange=cfg.exchange,
        exchange_label=cfg.exchange_label,
        strategy_tag=cfg.strategy_version,
        max_slots=slot_cap,
        crypto_cap=cfg.crypto_cap,
        corr_cap=cfg.corr_cap,
        enable_pyramid=use_v38 and cfg.enable_pyramid,
        enable_tiered_stop=use_v38 and cfg.enable_tiered_stop,
        mode='LIVE 实盘' if cfg.is_live_armed else 'PAPER 模拟盘',
        is_live=cfg.is_live_armed,
        email_mode=cfg.email_mode,
        initial_capital=cfg.initial_capital_usdt,
        max_single_order=cfg.max_single_order_usdt,
        max_drawdown_limit=cfg.max_portfolio_drawdown,
        last_processed_day=st.last_processed_day,
        total_equity=round(total_eq, 2),
        cash_usdt=round(st.cash, 2),
        position_usdt=round(pos_val, 2),
        total_return=total_eq / cfg.initial_capital_usdt - 1.0,
        total_pnl_usdt=total_pnl_usdt,
        unrealized_pnl_usdt=round(unrealized_total, 2),
        realized_pnl_usdt=realized_total,
        drawdown=dd,
        peak_equity=round(peak, 2),
        holding_count=sum(1 for s in cfg.symbols if s in st.coins and st.coins[s].qty > 0),
        total_symbols=len(cfg.symbols),
        schedule_time='每天 08:10（自动补跑）',
        snapshot=snap,
        equity_history=live_eq_rows,
        trades=trade_rows[:100],
        reports=reports,
        report_contents=report_contents,
        log_tail=log_tail,
        health_alert=health_alert,
        health_info=health_info,
    )


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return  # 静默常规访问日志

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path: Path):
        body = path.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ('/', '/index.html'):
            self._send_html(WEB_DIR / 'index.html')
        elif parsed.path == '/api/dashboard':
            try:
                self._send_json(build_payload(force_refresh=False))
            except Exception as e:
                self._send_json({'error': str(e)}, code=500)
        elif parsed.path == '/api/refresh':
            try:
                self._send_json(build_payload(force_refresh=True))
            except Exception as e:
                self._send_json({'error': str(e)}, code=500)
        elif parsed.path == '/api/backtest':
            qs = parse_qs(parsed.query)
            raw = (qs.get('symbols') or [''])[0].strip()
            force = (qs.get('refresh') or ['0'])[0] in ('1', 'true', 'yes')
            if not raw:
                self._send_json({'error': '请输入至少一个标的（例如：美光 / ZEC, 耐克）'}, code=400)
                return
            try:
                self._send_json(run_backtest_query(raw, force_refresh=force))
            except ValueError as e:
                self._send_json({'error': str(e)}, code=400)
            except Exception as e:
                self._send_json({'error': f'回测计算失败: {e}'}, code=500)
        elif parsed.path == '/api/report':
            qs = parse_qs(parsed.query)
            day = (qs.get('day') or [''])[0]
            target = REPORTS_DIR / f'{day}.md'
            if not day or '/' in day or '\\' in day or '..' in day or not target.exists():
                self._send_json({'error': 'report not found'}, code=404)
                return
            self._send_json({'day': day, 'content': target.read_text(encoding='utf-8')})
        else:
            self._send_json({'error': 'not found'}, code=404)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8787)
    args = parser.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    cfg = Config.from_env()
    print(f'{cfg.strategy_version} 监控面板已启动: http://{args.host}:{args.port}', flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
