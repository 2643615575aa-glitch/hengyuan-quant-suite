"""多源行情获取：优先币安现货 K 线；支持新上线代币化股票（如 SOXLBUSDT）上市前历史日线补齐。"""
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import requests

PRELIST_CACHE_DIR = Path(__file__).resolve().parent / 'backtest_cache'
YAHOO_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
    'Accept': 'application/json,text/plain,*/*',
}

# 币安新上线代币化股票/ETF（不足 200 根 K 线时），自动用对应底层证券补齐上市前历史日期
BACKFILL_YAHOO_MAP = {
    'SOXLBUSDT': 'SOXL',
    'SOXXBUSDT': 'SOXX',
    'SOXSBUSDT': 'SOXS',
    'EWYBUSDT': 'EWY',
    'KORUBUSDT': 'KORU',
    'TQQQBUSDT': 'TQQQ',
    'QQQBUSDT': 'QQQ',
    'SPYBUSDT': 'SPY',
    'SKHYBUSDT': '000660.KS',
    'TENCENTBUSDT': '0700.HK',
    'XIAOMIBUSDT': '1810.HK',
    'POPMARTBUSDT': '9992.HK',
    'BYDBUSDT': '1211.HK',
    'BRKBBUSDT': 'BRK-B',
}

NATIVE_B_CRYPTO = {
    'BNBUSDT', 'SHIBUSDT', 'ARBUSDT', 'CKBUSDT', 'DGBUSDT', 'TRBUSDT',
    'PHBUSDT', 'MOBUSDT', 'VIBUSDT', 'AMBUSDT', 'BBUSDT', 'YBUSDT',
}
# Gate.io 原生加密币（以 ON / X / G 结尾，防止误当成代币化股票剥离后缀）
NATIVE_ON_CRYPTO = {'TON', 'AEON', 'ANON', 'AUCTION', 'BOSON', 'COMMON', 'ELON', 'LEGION', 'MON', 'HOLDSTATION', 'XCN', 'BON'}
NATIVE_X_CRYPTO = {'AVAX', 'DYDX', 'CFX', 'GMX', 'STX', 'TRX', 'IMX', 'SNX', 'ALCX', 'FXS', 'FLUX', 'FRAX', 'WAXP', 'ADX', 'ACX', 'BTX', 'CHEX', 'ELX', 'GMRX', 'FOREX', 'CODEX', 'EDGEX', 'BDX', 'BOX', 'GHX'}
NATIVE_G_CRYPTO = {'PAXG', 'AGLD', 'OG', 'YGG', 'OMG', 'ONG', 'CFG', 'ERG', 'BTG', 'DOG', 'GOG', 'ARG', 'DAG', 'BELONG', 'GOMINING'}

GATE_EXPLICIT_MAP = {
    'SKHYON': '000660.KS', 'SKHYG': '000660.KS', 'SKHYNIXG': '000660.KS',
    'BRKBG': 'BRK-B', 'BRKBON': 'BRK-B', 'BRKBX': 'BRK-B',
    'TENCENTG': '0700.HK', 'XIAOMIG': '1810.HK', 'POPMARTG': '9992.HK',
    'XAUT': 'GC=F',
}


def resolve_backfill_yahoo(symbol: str) -> str | None:
    """将币安 *BUSDT 与 Gate.io *ON_USDT / *X_USDT / *G_USDT 股票/ETF 代币自动解析为 Yahoo 底层代码。"""
    su = symbol.strip().upper()
    compact = su.replace('_', '')
    if compact in BACKFILL_YAHOO_MAP:
        return BACKFILL_YAHOO_MAP[compact]
    if compact.endswith('BUSDT') and len(compact) >= 7 and compact not in NATIVE_B_CRYPTO:
        return compact[:-5]
    if compact.endswith('USDT') and len(compact) > 5:
        base = compact[:-4]
        if base in GATE_EXPLICIT_MAP:
            return GATE_EXPLICIT_MAP[base]
        # Gate Ondo (*ON_USDT)
        if base.endswith('ON') and len(base) >= 4 and base not in NATIVE_ON_CRYPTO:
            return base[:-2]
        # Gate xStocks (*X_USDT)
        if base.endswith('X') and len(base) >= 3 and base not in NATIVE_X_CRYPTO and '_' in su:
            return base[:-1]
        # Gate Stock Tokens (*G_USDT)
        if base.endswith('G') and len(base) >= 3 and base not in NATIVE_G_CRYPTO and '_' in su:
            return base[:-1]
    return None


def _fetch_yahoo_raw_daily(yahoo_symbol: str, days: int = 340, *, use_adj: bool = False, proxy_url: str = ''):
    import time
    now = datetime.now(timezone.utc)
    today_utc = now.date().isoformat()
    p2 = int(now.timestamp())
    p1 = p2 - days * 86400
    params = {'period1': p1, 'period2': p2, 'interval': '1d'}
    if use_adj:
        params['includeAdjustedClose'] = 'true'
    hosts = ('query1.finance.yahoo.com', 'query2.finance.yahoo.com')
    proxy_modes = [None, {'http': proxy_url, 'https': proxy_url}] if proxy_url else [None]
    r = None
    last_err = None
    for pm in proxy_modes:
        for host in hosts:
            url = f'https://{host}/v8/finance/chart/{yahoo_symbol}'
            for attempt in range(2):
                try:
                    r = requests.get(url, params=params, headers=YAHOO_HEADERS, proxies=pm, timeout=18)
                    r.raise_for_status()
                    break
                except Exception as e:
                    last_err = e
                    r = None
                    time.sleep(0.4 * (attempt + 1))
            if r is not None:
                break
        if r is not None:
            break
    if r is None:
        raise last_err
    res = r.json()['chart']['result'][0]
    ts_list = res.get('timestamp') or []
    q = res['indicators']['quote'][0]
    adj_list = (res['indicators'].get('adjclose') or [{}])[0].get('adjclose') if use_adj else None
    tz_off = (res.get('meta', {}).get('gmtoffset', 0) or 0) if use_adj else 0
    rows = {}
    for i, t in enumerate(ts_list):
        o, h, l, c = q['open'][i], q['high'][i], q['low'][i], q['close'][i]
        if any(v is None or not math.isfinite(v) or v <= 0 for v in (o, h, l, c)):
            continue
        if adj_list and i < len(adj_list) and adj_list[i] is not None and math.isfinite(adj_list[i]) and adj_list[i] > 0:
            ratio = adj_list[i] / c
            o, h, l, c = o * ratio, h * ratio, l * ratio, c * ratio
        day = datetime.fromtimestamp(t + tz_off, timezone.utc).date().isoformat()
        if day < today_utc:
            rows[day] = (day, o, max(h, o, c), min(l, o, c), c)
    return sorted(rows.values())


def fetch_yahoo_completed_daily(binance_symbol: str, days: int = 320):
    """仅用于模拟盘降级读取公开日线（兼容 BTCUSDT / BTC_USDT / *BUSDT / Gate *ON_USDT/*X_USDT/*G_USDT）。"""
    ysym = resolve_backfill_yahoo(binance_symbol)
    if ysym:
        return _fetch_yahoo_raw_daily(ysym, days=days, use_adj=True)
    compact = binance_symbol.strip().upper().replace('_', '')
    if not compact.endswith('USDT'):
        raise ValueError(f'Unsupported symbol for Yahoo fallback: {binance_symbol}')
    return _fetch_yahoo_raw_daily(compact[:-4] + '-USD', days=days, use_adj=False)


def _backfill_prelisting(binance_bars, yahoo_symbol: str, target_len: int = 220, proxy_url: str = ''):
    """用底层美股复权日线补齐币安上市前的历史日线，美股周末/休市按前收盘平盘填充以对齐 7x24 日历。"""
    first_bn_day = binance_bars[0][0]
    cache_path = PRELIST_CACHE_DIR / f'prelist_{yahoo_symbol}.json'
    need_days = max(0, target_len - len(binance_bars)) + 20
    need_start = (date.fromisoformat(first_bn_day) - timedelta(days=need_days)).isoformat()
    y_rows = None
    # 上市前历史日线为已定型历史数据：本地缓存若已覆盖 [need_start, first_bn_day] 则毫秒级复用，避免每次刷新重复请求 Yahoo
    if cache_path.exists():
        try:
            cached = [tuple(x) for x in json.loads(cache_path.read_text(encoding='utf-8'))]
            if cached and cached[0][0] <= need_start and cached[-1][0] >= first_bn_day:
                y_rows = cached
        except Exception:
            y_rows = None
    if y_rows is None:
        try:
            y_rows = _fetch_yahoo_raw_daily(yahoo_symbol, days=400, use_adj=True, proxy_url=proxy_url)
            PRELIST_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(y_rows), encoding='utf-8')
        except Exception:
            if cache_path.exists():
                y_rows = [tuple(x) for x in json.loads(cache_path.read_text(encoding='utf-8'))]
            else:
                # 若回测实验室已有同标的日线缓存，也可安全复用上市前历史
                lab_cache = PRELIST_CACHE_DIR / f'{yahoo_symbol}.json'
                if lab_cache.exists():
                    y_rows = [tuple(x) for x in json.loads(lab_cache.read_text(encoding='utf-8')).get('bars', [])]
                else:
                    raise
    y_all = {r[0]: r for r in y_rows}
    y_map = {d: r for d, r in y_all.items() if d < first_bn_day}
    if not y_map:
        raise RuntimeError(f'无法获取 {yahoo_symbol} 上市前历史用于补齐')

    # 自动汇率/面值接缝对齐（关键！例如 9992.HK/1810.HK 为港币 HKD，000660.KS 为韩元 KRW，而币安代币为 USDT 计价）
    overlaps = [
        b[4] / y_all[b[0]][4]
        for b in binance_bars[:5]
        if b[0] in y_all and y_all[b[0]][4] > 0 and b[4] > 0
    ]
    if overlaps:
        overlaps.sort()
        fx_scale = overlaps[len(overlaps) // 2]
    else:
        prev_y_day = max(y_map)
        seam_y = y_map[prev_y_day][4]
        seam_bn = binance_bars[0][1]
        fx_scale = (seam_bn / seam_y) if (seam_y > 0 and seam_bn > 0) else 1.0
    # 若与 1.0 差距超过 8%（如港币 ~0.128、韩元 ~0.0007 或拆股差异），则按接缝中位比例无缝缩放历史 K 线至 USDT 刻度
    if abs(fx_scale - 1.0) > 0.08:
        y_map = {
            d: (d, r[1] * fx_scale, r[2] * fx_scale, r[3] * fx_scale, r[4] * fx_scale)
            for d, r in y_map.items()
        }

    # 按自然日连续回填至 first_bn_day 前一天，确保与加密 7x24 日历严格无缺口
    need_days = max(0, target_len - len(binance_bars)) + 20
    start_d = date.fromisoformat(first_bn_day) - timedelta(days=need_days)
    end_d = date.fromisoformat(first_bn_day) - timedelta(days=1)

    # 找到 start_d 当天或之前的最近一个交易日作为初始收盘价
    earlier = [d for d in sorted(y_map) if d <= start_d.isoformat()]
    if not earlier:
        raise RuntimeError(f'{yahoo_symbol} 历史长度不足以覆盖 {start_d}')
    last_c = y_map[earlier[-1]][4]

    prefix = []
    cur = start_d
    while cur <= end_d:
        ds = cur.isoformat()
        if ds in y_map:
            row = y_map[ds]
            last_c = row[4]
            prefix.append(row)
        else:
            prefix.append((ds, last_c, last_c, last_c, last_c))
        cur += timedelta(days=1)
    return prefix + list(binance_bars)


_BINANCE_BLOCKED_IN_SESSION = False


def get_daily_bars_and_spot(client, symbol: str, *, allow_fallback: bool = True):
    """返回 (bars, spot_price, source_name)。实盘模式严禁整段降级，但允许为新上线代币化股票补齐上市前历史。"""
    global _BINANCE_BLOCKED_IN_SESSION
    if not (_BINANCE_BLOCKED_IN_SESSION and allow_fallback):
        try:
            bars = client.get_completed_daily_klines(symbol, limit=280)
            spot = client.get_price(symbol)
            ex_name = 'gate' if client.__class__.__name__.startswith('Gate') else 'binance'
            if len(bars) >= 210:
                return bars, spot, ex_name
            yahoo_sym = resolve_backfill_yahoo(symbol)
            if yahoo_sym and len(bars) >= 5:
                px_url = getattr(client, 'https_proxy', '') or ''
                merged = _backfill_prelisting(bars, yahoo_sym, target_len=220, proxy_url=px_url)
                return merged, spot, f'{ex_name}+prelist_backfill'
            raise RuntimeError(f'{ex_name} K线不足 ({len(bars)})')
        except Exception as binance_err:
            if not allow_fallback:
                raise RuntimeError(f'实盘模式禁止降级，交易所行情获取失败: {binance_err}') from binance_err
            if '451' in str(binance_err) or 'ProxyError' in str(binance_err):
                _BINANCE_BLOCKED_IN_SESSION = True
    bars = fetch_yahoo_completed_daily(symbol, days=320)
    if len(bars) < 210:
        raise RuntimeError(f'Yahoo 降级行情也不足 ({len(bars)})')
    return bars, bars[-1][4], 'yahoo_fallback'
