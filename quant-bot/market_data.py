"""多源行情获取：优先币安现货 K 线；支持新上线代币化股票（如 SOXLBUSDT）上市前历史日线补齐。"""
from datetime import date, datetime, timedelta, timezone
import math
import requests

# 币安新上线代币化 ETF（不足 200 根 K 线时），仅用对应美股底层标的补齐上市前历史日期
BACKFILL_YAHOO_MAP = {
    'SOXLBUSDT': 'SOXL',
    'SOXXBUSDT': 'SOXX',
    'SOXSBUSDT': 'SOXS',
}


def _fetch_yahoo_raw_daily(yahoo_symbol: str, days: int = 340, *, use_adj: bool = False):
    now = datetime.now(timezone.utc)
    today_utc = now.date().isoformat()
    p2 = int(now.timestamp())
    p1 = p2 - days * 86400
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}'
    params = {'period1': p1, 'period2': p2, 'interval': '1d'}
    if use_adj:
        params['includeAdjustedClose'] = 'true'
    r = requests.get(url, params=params, headers={'User-Agent': 'Mozilla/5.0'}, timeout=20)
    r.raise_for_status()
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
    """仅用于模拟盘降级读取公开日线（如 BTCUSDT -> BTC-USD），自动丢弃未收盘 UTC 当日。"""
    if binance_symbol in BACKFILL_YAHOO_MAP:
        return _fetch_yahoo_raw_daily(BACKFILL_YAHOO_MAP[binance_symbol], days=days, use_adj=True)
    if not binance_symbol.endswith('USDT'):
        raise ValueError(f'Unsupported symbol for Yahoo fallback: {binance_symbol}')
    return _fetch_yahoo_raw_daily(binance_symbol[:-4] + '-USD', days=days, use_adj=False)


def _backfill_prelisting(binance_bars, yahoo_symbol: str, target_len: int = 220):
    """用底层美股复权日线补齐币安上市前的历史日线，美股周末/休市按前收盘平盘填充以对齐 7x24 日历。"""
    first_bn_day = binance_bars[0][0]
    y_rows = _fetch_yahoo_raw_daily(yahoo_symbol, days=400, use_adj=True)
    y_map = {r[0]: r for r in y_rows if r[0] < first_bn_day}
    if not y_map:
        raise RuntimeError(f'无法获取 {yahoo_symbol} 上市前历史用于补齐')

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
            if len(bars) >= 210:
                return bars, spot, 'binance'
            if symbol in BACKFILL_YAHOO_MAP and len(bars) >= 60:
                merged = _backfill_prelisting(bars, BACKFILL_YAHOO_MAP[symbol], target_len=220)
                return merged, spot, 'binance+prelist_backfill'
            raise RuntimeError(f'Binance K线不足 ({len(bars)})')
        except Exception as binance_err:
            if not allow_fallback:
                raise RuntimeError(f'实盘模式禁止降级，币安行情获取失败: {binance_err}') from binance_err
            if '451' in str(binance_err) or 'ProxyError' in str(binance_err):
                _BINANCE_BLOCKED_IN_SESSION = True
    bars = fetch_yahoo_completed_daily(symbol, days=320)
    if len(bars) < 210:
        raise RuntimeError(f'Yahoo 降级行情也不足 ({len(bars)})')
    return bars, bars[-1][4], 'yahoo_fallback'
