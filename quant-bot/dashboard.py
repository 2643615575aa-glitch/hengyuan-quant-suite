"""V3.6 本地可视化监控网站后端（纯标准库 ThreadingHTTPServer，零额外依赖，绝不暴露密钥）。

接口（全部只读，绝不触发实盘下单）：
- GET /                 -> 前端监控单页应用 (web/index.html)
- GET /api/dashboard    -> 汇总账户净值、5标的指标/强度/触发价、净值历史、成交、报告列表、日志
- GET /api/refresh      -> 实时通过专属代理拉取币安最新价格与日K（只读，不修改账本）
- GET /api/report?day=  -> 读取指定日期的 Markdown 报告原文
"""
import argparse
import csv
from dataclasses import replace
from datetime import datetime, timezone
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
from market_data import get_daily_bars_and_spot
from strategy_v31 import compute_indicators
from strategy_v36 import (
    ENTRY_K,
    INITIAL_K,
    MAX_WIDTH,
    PortfolioState,
    strength_at,
)
from strategy_v37 import decide_v37, multi_cov_at

WEB_DIR = BOT_DIR / 'web'
STATE_PATH = BOT_DIR / 'state_v36.json'
TRADES_CSV = BOT_DIR / 'trades_v36.csv'
EQUITY_CSV = BOT_DIR / 'equity_v36.csv'
REPORTS_DIR = BOT_DIR / 'reports_v36'
LOG_PATH = BOT_DIR / 'scheduler.log'
SNAPSHOT_CACHE = BOT_DIR / 'web_snapshot.json'

_LOCK = threading.Lock()


def _read_csv(path: Path):
    if not path.exists():
        return []
    with path.open(encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def _fetch_live_snapshot(cfg: Config) -> dict:
    """只读拉取币安最新行情与指标并缓存到 web_snapshot.json（不改 state_v36.json，不下单）。"""
    syms = list(cfg.symbols)
    st = (PortfolioState.from_dict(json.loads(STATE_PATH.read_text(encoding='utf-8')))
          if STATE_PATH.exists() else PortfolioState(cash=cfg.initial_capital_usdt))

    bars_map, spot_map, sources = {}, {}, set()
    with dedicated_binance_proxy(cfg.https_proxy) as proxy_url:
        run_cfg = replace(cfg, https_proxy=proxy_url)
        cli = BinanceSpotClient(run_cfg.binance_base_url, run_cfg.api_key, run_cfg.api_secret, run_cfg.https_proxy)
        for s in syms:
            bars, spot, src = get_daily_bars_and_spot(cli, s, allow_fallback=not run_cfg.is_live_armed)
            bars_map[s] = bars
            spot_map[s] = spot
            sources.add(src)
        real_usdt = None
        if run_cfg.api_key and run_cfg.api_secret:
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

    _, _, _, views, _ = decide_v37(
        st, mkt, ranks, cov, syms, cfg.est_one_way_fee,
        max_slots=cfg.max_slots, corr_cap=cfg.corr_cap,
    )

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
        trimmed = trimmed_map[s]
        spark = [round(b[4], 6) for b in trimmed[-14:]] + [round(spot, 6)]
        chg_1d = (spot / c - 1.0) if c > 0 else 0.0
        chg_7d = (spot / trimmed[-8][4] - 1.0) if len(trimmed) >= 8 and trimmed[-8][4] > 0 else 0.0
        coin_cards.append(dict(
            symbol=s,
            spot=spot,
            close=c,
            chg_1d=chg_1d,
            chg_7d=chg_7d,
            spark=spark,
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
            ref_price=cs.ref,
            buy_trigger=buy_trigger,
            need_pct=need_pct,
            action=views[s].action,
            reason=views[s].reason,
        ))

    snap = dict(
        fetched_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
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

    snap = None
    if force_refresh or not SNAPSHOT_CACHE.exists():
        with _LOCK:
            snap = _fetch_live_snapshot(cfg)
    else:
        try:
            snap = json.loads(SNAPSHOT_CACHE.read_text(encoding='utf-8'))
            # 若已有更新的收盘日线、标的配置变化或缺少走势数组，自动刷新一次
            snap_syms = [c['symbol'] for c in snap.get('coins', [])]
            has_spark = all('spark' in c for c in snap.get('coins', []))
            if not has_spark or snap_syms != list(cfg.symbols) or (st.last_processed_day and snap.get('latest_bar_day', '') < st.last_processed_day):
                with _LOCK:
                    snap = _fetch_live_snapshot(cfg)
        except Exception:
            with _LOCK:
                snap = _fetch_live_snapshot(cfg)

    spot_by_sym = {c['symbol']: c['spot'] for c in snap['coins']}
    pos_val = sum(st.coins[s].qty * spot_by_sym.get(s, 0.0) for s in cfg.symbols if s in st.coins)
    total_eq = st.cash + pos_val
    peak = max(st.peak_equity, total_eq, cfg.initial_capital_usdt)
    dd = total_eq / peak - 1.0 if peak > 0 else 0.0

    equity_rows = _read_csv(EQUITY_CSV)
    trade_rows = list(reversed(_read_csv(TRADES_CSV)))
    reports = sorted([p.stem for p in REPORTS_DIR.glob('*.md')], reverse=True) if REPORTS_DIR.exists() else []
    report_contents = {
        day: (REPORTS_DIR / f'{day}.md').read_text(encoding='utf-8')
        for day in reports[:14]
    }
    log_tail = ''
    if LOG_PATH.exists():
        lines = LOG_PATH.read_text(encoding='utf-8', errors='replace').splitlines()
        log_tail = '\n'.join(lines[-80:])

    slot_cap = min(len(cfg.symbols), cfg.max_slots)
    corr_txt = f'ρ<{cfg.corr_cap:.2f} · 多周期协方差' if cfg.corr_cap > 0 else '多周期协方差柔性控仓'
    return dict(
        version=f'{cfg.strategy_version} 动态跨资产池（{len(cfg.symbols)}选{slot_cap} · {corr_txt}）',
        strategy_tag=cfg.strategy_version,
        max_slots=slot_cap,
        corr_cap=cfg.corr_cap,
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
        drawdown=dd,
        peak_equity=round(peak, 2),
        holding_count=sum(1 for s in cfg.symbols if s in st.coins and st.coins[s].qty > 0),
        total_symbols=len(cfg.symbols),
        schedule_time='每天 08:10（自动补跑）',
        snapshot=snap,
        equity_history=equity_rows,
        trades=trade_rows[:100],
        reports=reports,
        report_contents=report_contents,
        log_tail=log_tail,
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
