"""动态策略引擎 · 任意标的 / 多标的组合 1~5 年滚动回测与当前操作建议（纯只读历史模拟，绝不下单、绝不改账本）。

支持：
- 自动同步 `.env` / `config.py` 中当前生效的策略版本（如 V3.7）与风控参数（持仓上限、相关性去重、多周期协方差）；
- 任意股票（美股/A股/港股/韩股/ETF）、大宗商品与加密货币，支持中英文名称及东方财富实时中文检索；
- 输出每个查询标的的「当前最新算法操作建议」（买入 / 卖出 / 持仓中 / 空仓观望 / 高波保护）与精确触发价/止损价；
- 单标的与多标的组合近 1/2/3/5 年动态滚动回测对比与净值双曲线。
"""
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import socket
from statistics import covariance, mean, stdev
import time
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from config import BOT_DIR, Config
from strategy_v36 import (
    COV_WINDOW,
    ENTRY_K,
    INITIAL_K,
    MAX_RISK,
    MAX_WIDTH,
    PERIODS,
    TILT,
    TRAIL_K,
    VOL_CAP,
    space,
)
from strategy_v37 import DEFAULT_CORR_CAP, DEFAULT_CRYPTO_CAP, DEFAULT_MAX_SLOTS, MULTI_COV_WINDOWS, _pair_corr
from strategy_v38 import DEFAULT_ADD2_MIN_ER, DEFAULT_ER_WINDOW, DEFAULT_MAX_SINGLE_POS, PYRAMID_STEPS, tiered_trail_k

CACHE_DIR = BOT_DIR / 'backtest_cache'
CACHE_TTL_SEC = 6 * 3600  # 日内最多缓存 6 小时，且跨自然日（北京时间）自动强制更新
HORIZON_YEARS = (1, 2, 3, 5)
ONE_WAY_FEE = 0.0015
INIT_CAPITAL = 100.0  # 归一化基准 100（前端可按 100 万或收益率展示）
HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}

# 常见中英文别名 -> (Yahoo代码, 显示名, 市场分类)
ALIASES = {
    # 加密货币
    'BTC': ('BTC-USD', '比特币', '加密'), 'BTCUSDT': ('BTC-USD', '比特币', '加密'), '比特币': ('BTC-USD', '比特币', '加密'), '大饼': ('BTC-USD', '比特币', '加密'),
    'ETH': ('ETH-USD', '以太坊', '加密'), 'ETHUSDT': ('ETH-USD', '以太坊', '加密'), '以太坊': ('ETH-USD', '以太坊', '加密'), '二饼': ('ETH-USD', '以太坊', '加密'),
    'BNB': ('BNB-USD', '币安币', '加密'), 'BNBUSDT': ('BNB-USD', '币安币', '加密'), '币安币': ('BNB-USD', '币安币', '加密'),
    'SOL': ('SOL-USD', 'Solana', '加密'), 'SOLUSDT': ('SOL-USD', 'Solana', '加密'), 'SOLANA': ('SOL-USD', 'Solana', '加密'), '索拉纳': ('SOL-USD', 'Solana', '加密'),
    'ZEC': ('ZEC-USD', '大零币 ZEC', '加密'), 'ZECUSDT': ('ZEC-USD', '大零币 ZEC', '加密'), '大零币': ('ZEC-USD', '大零币 ZEC', '加密'),
    'DOGE': ('DOGE-USD', '狗狗币', '加密'), 'DOGEUSDT': ('DOGE-USD', '狗狗币', '加密'), '狗狗币': ('DOGE-USD', '狗狗币', '加密'),
    'XRP': ('XRP-USD', '瑞波币', '加密'), 'XRPUSDT': ('XRP-USD', '瑞波币', '加密'), '瑞波币': ('XRP-USD', '瑞波币', '加密'),
    'ADA': ('ADA-USD', '艾达币', '加密'), 'ADAUSDT': ('ADA-USD', '艾达币', '加密'),
    'LINK': ('LINK-USD', 'Chainlink', '加密'), 'LINKUSDT': ('LINK-USD', 'Chainlink', '加密'),
    'LTC': ('LTC-USD', '莱特币', '加密'), 'LTCUSDT': ('LTC-USD', '莱特币', '加密'), '莱特币': ('LTC-USD', '莱特币', '加密'),
    'AVAX': ('AVAX-USD', 'Avalanche', '加密'), 'AVAXUSDT': ('AVAX-USD', 'Avalanche', '加密'),
    'TRX': ('TRX-USD', '波场 TRX', '加密'), 'TRXUSDT': ('TRX-USD', '波场 TRX', '加密'),
    'DOT': ('DOT-USD', '波卡 DOT', '加密'), 'DOTUSDT': ('DOT-USD', '波卡 DOT', '加密'),
    'BCH': ('BCH-USD', '比特币现金', '加密'), 'BCHUSDT': ('BCH-USD', '比特币现金', '加密'),
    'AAVE': ('AAVE-USD', 'AAVE', '加密'), 'AAVEUSDT': ('AAVE-USD', 'AAVE', '加密'),
    'UNI': ('UNI7083-USD', 'Uniswap', '加密'), 'UNIUSDT': ('UNI7083-USD', 'Uniswap', '加密'),
    'SUI': ('SUI20947-USD', 'SUI', '加密'), 'SUIUSDT': ('SUI20947-USD', 'SUI', '加密'),
    'TON': ('TON11419-USD', 'TON', '加密'), 'TONUSDT': ('TON11419-USD', 'TON', '加密'),
    'SHIB': ('SHIB-USD', '柴犬币 SHIB', '加密'), '柴犬币': ('SHIB-USD', '柴犬币 SHIB', '加密'),
    'PEPE': ('PEPE24478-USD', 'PEPE', '加密'), 'ETC': ('ETC-USD', '以太经典 ETC', '加密'), '以太经典': ('ETC-USD', '以太经典 ETC', '加密'),
    'FIL': ('FIL-USD', 'Filecoin', '加密'), 'NEAR': ('NEAR-USD', 'NEAR', '加密'), 'ATOM': ('ATOM-USD', 'Cosmos ATOM', '加密'),
    'SOXLB': ('SOXL', '3x做多半导体 SOXL', '美股ETF'), 'SOXLBUSDT': ('SOXL', '3x做多半导体 SOXL', '美股ETF'),
    'PAXG': ('PAXG-USD', '现货黄金 PAXG', '加密黄金'), 'PAXGUSDT': ('PAXG-USD', '现货黄金 PAXG', '加密黄金'),
    'EWY': ('EWY', '韩国大盘 EWY', '美股ETF'), 'EWYB': ('EWY', '韩国大盘 EWY', '美股ETF'), 'EWYBUSDT': ('EWY', '韩国大盘 EWY', '美股ETF'), '韩国大盘': ('EWY', '韩国大盘 EWY', '美股ETF'),
    'KORU': ('KORU', '3x做多韩国 KORU', '美股ETF'), 'KORUB': ('KORU', '3x做多韩国 KORU', '美股ETF'), 'KORUBUSDT': ('KORU', '3x做多韩国 KORU', '美股ETF'),
    'SKHYBUSDT': ('000660.KS', 'SK海力士 (币安代币)', '韩股'), 'SKHYB': ('000660.KS', 'SK海力士', '韩股'),
    'TENCENTBUSDT': ('0700.HK', '腾讯控股 (币安代币)', '港股'), 'XIAOMIBUSDT': ('1810.HK', '小米集团 (币安代币)', '港股'),
    'POPMARTBUSDT': ('9992.HK', '泡泡玛特 (币安代币)', '港股'), 'BYDBUSDT': ('1211.HK', '比亚迪股份 (币安代币)', '港股'),
    'BRKBBUSDT': ('BRK-B', '伯克希尔 B (币安代币)', '美股'), 'VSTBUSDT': ('VST', 'Vistra 电力', '美股'),
    'TMFBUSDT': ('TMF', '3x长期美债 TMF', '美股ETF'), 'RKLBBUSDT': ('RKLB', 'Rocket Lab 航天', '美股'),
    'EWZBUSDT': ('EWZ', '巴西大盘 EWZ', '美股ETF'), 'EWJBUSDT': ('EWJ', '日本大盘 EWJ', '美股ETF'),
    'EWTBUSDT': ('EWT', '台湾大盘 EWT', '美股ETF'), 'MRNABUSDT': ('MRNA', 'Moderna 生物药', '美股'),
    # 美股 & ETF
    'SOXL': ('SOXL', '3x做多半导体 SOXL', '美股ETF'), 'TQQQ': ('TQQQ', '3x做多纳指 TQQQ', '美股ETF'),
    'QQQ': ('QQQ', '纳斯达克100 QQQ', '美股ETF'), '纳指': ('QQQ', '纳斯达克100 QQQ', '美股ETF'), '纳斯达克': ('QQQ', '纳斯达克100 QQQ', '美股ETF'),
    'SPY': ('SPY', '标普500 SPY', '美股ETF'), '标普': ('SPY', '标普500 SPY', '美股ETF'), '标普500': ('SPY', '标普500 SPY', '美股ETF'),
    'NVDA': ('NVDA', '英伟达', '美股'), '英伟达': ('NVDA', '英伟达', '美股'),
    'NVDL': ('NVDL', '英伟达 2× 做多 ETF', '美股ETF'), '英伟达2×做多ETF': ('NVDL', '英伟达 2× 做多 ETF', '美股ETF'), '英伟达2X做多ETF': ('NVDL', '英伟达 2× 做多 ETF', '美股ETF'),
    'BWET': ('BWET', 'Breakwave 油轮 ETF', '美股ETF'),
    '天山铝业': ('002532.SZ', '天山铝业', 'A股'), '002532': ('002532.SZ', '天山铝业', 'A股'),
    '纳斯达克100': ('QQQ', '纳斯达克100 QQQ', '美股ETF'),
    'MU': ('MU', '美光科技', '美股'), '美光': ('MU', '美光科技', '美股'), '美光科技': ('MU', '美光科技', '美股'),
    'ASML': ('ASML', '阿斯麦', '美股'), '阿斯麦': ('ASML', '阿斯麦', '美股'),
    'INTC': ('INTC', '英特尔', '美股'), '英特尔': ('INTC', '英特尔', '美股'),
    'QCOM': ('QCOM', '高通', '美股'), '高通': ('QCOM', '高通', '美股'),
    'WDC': ('WDC', '西部数据', '美股'), '西部数据': ('WDC', '西部数据', '美股'),
    'STX': ('STX', '希捷科技', '美股'), '希捷': ('STX', '希捷科技', '美股'),
    'SMCI': ('SMCI', '超微电脑', '美股'), '超微电脑': ('SMCI', '超微电脑', '美股'),
    'ORCL': ('ORCL', '甲骨文', '美股'), '甲骨文': ('ORCL', '甲骨文', '美股'),
    'LLY': ('LLY', '礼来', '美股'), '礼来': ('LLY', '礼来', '美股'),
    'BRK-B': ('BRK-B', '伯克希尔', '美股'), '伯克希尔': ('BRK-B', '伯克希尔', '美股'), '巴菲特': ('BRK-B', '伯克希尔', '美股'),
    'KO': ('KO', '可口可乐', '美股'), '可口可乐': ('KO', '可口可乐', '美股'),
    'COST': ('COST', '好市多', '美股'), '好市多': ('COST', '好市多', '美股'),
    'AAPL': ('AAPL', '苹果', '美股'), '苹果': ('AAPL', '苹果', '美股'),
    'MSFT': ('MSFT', '微软', '美股'), '微软': ('MSFT', '微软', '美股'),
    'GOOGL': ('GOOGL', '谷歌', '美股'), 'GOOG': ('GOOGL', '谷歌', '美股'), '谷歌': ('GOOGL', '谷歌', '美股'),
    'AMZN': ('AMZN', '亚马逊', '美股'), '亚马逊': ('AMZN', '亚马逊', '美股'),
    'META': ('META', 'Meta', '美股'), 'TSLA': ('TSLA', '特斯拉', '美股'), '特斯拉': ('TSLA', '特斯拉', '美股'),
    'TSM': ('TSM', '台积电', '美股'), '台积电': ('TSM', '台积电', '美股'),
    'NKE': ('NKE', '耐克', '美股'), 'NIKE': ('NKE', '耐克', '美股'), '耐克': ('NKE', '耐克', '美股'),
    'WMT': ('WMT', '沃尔玛', '美股'), '沃尔玛': ('WMT', '沃尔玛', '美股'),
    'NFLX': ('NFLX', '奈飞', '美股'), '奈飞': ('NFLX', '奈飞', '美股'),
    'MRVL': ('MRVL', '迈威尔', '美股'), '迈威尔': ('MRVL', '迈威尔', '美股'),
    'AMD': ('AMD', 'AMD', '美股'), 'AVGO': ('AVGO', '博通', '美股'), '博通': ('AVGO', '博通', '美股'),
    'SNDK': ('SNDK', '闪迪', '美股'), '闪迪': ('SNDK', '闪迪', '美股'),
    'COIN': ('COIN', 'Coinbase', '美股'), 'MSTR': ('MSTR', 'MicroStrategy', '美股'),
    'PLTR': ('PLTR', 'Palantir', '美股'), 'BABA': ('BABA', '阿里巴巴', '美股'), '阿里巴巴': ('BABA', '阿里巴巴', '美股'),
    'PDD': ('PDD', '拼多多', '美股'), '拼多多': ('PDD', '拼多多', '美股'),
    # A股 & ETF
    '茅台': ('600519.SS', '贵州茅台', 'A股'), '贵州茅台': ('600519.SS', '贵州茅台', 'A股'),
    '五粮液': ('000858.SZ', '五粮液', 'A股'), '宁德时代': ('300750.SZ', '宁德时代', 'A股'), '宁德': ('300750.SZ', '宁德时代', 'A股'),
    '紫金矿业': ('601899.SS', '紫金矿业', 'A股'), '招商银行': ('600036.SS', '招商银行', 'A股'),
    '万华化学': ('600309.SS', '万华化学', 'A股'), '德业股份': ('605117.SS', '德业股份', 'A股'),
    '东吴证券': ('601555.SS', '东吴证券', 'A股'), '东山精密': ('002384.SZ', '东山精密', 'A股'),
    '比亚迪': ('002594.SZ', '比亚迪', 'A股'), '海康威视': ('002415.SZ', '海康威视', 'A股'),
    '中国船舶': ('600150.SS', '中国船舶', 'A股'), '沪深300': ('510300.SS', '沪深300ETF', 'A股ETF'),
    '科创创业50': ('159781.SZ', '科创创业50ETF', 'A股ETF'), '科创创业50ETF': ('159781.SZ', '科创创业50ETF', 'A股ETF'),
    # 港股 & 韩股
    '腾讯': ('0700.HK', '腾讯控股', '港股'), '腾讯控股': ('0700.HK', '腾讯控股', '港股'),
    '小米': ('1810.HK', '小米集团', '港股'), '美团': ('3690.HK', '美团', '港股'),
    '海力士': ('000660.KS', 'SK海力士', '韩股'), 'SK海力士': ('000660.KS', 'SK海力士', '韩股'),
    '三星': ('005930.KS', '三星电子', '韩股'), '三星电子': ('005930.KS', '三星电子', '韩股'),
    # 大宗商品
    '黄金': ('GC=F', '黄金 COMEX', '大宗商品'), 'GOLD': ('GC=F', '黄金 COMEX', '大宗商品'), 'GLD': ('GLD', '黄金ETF GLD', '大宗商品'),
    '原油': ('CL=F', '原油 WTI', '大宗商品'), 'OIL': ('CL=F', '原油 WTI', '大宗商品'),
    '白银': ('SI=F', '白银 COMEX', '大宗商品'), 'SILVER': ('SI=F', '白银 COMEX', '大宗商品'),
}


def _detect_local_proxy() -> str:
    """若本机 10808/7890 等常见代理在监听，返回可用代理 URL，否则返回空串。"""
    for port in (10808, 7890, 7897, 10809):
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                return f'http://127.0.0.1:{port}'
        except OSError:
            continue
    return ''


def _http_get_json(url: str, timeout: int = 15) -> dict:
    """优先直连，失败自动切换本机代理（如有），零外部依赖。"""
    req = Request(url, headers=HEADERS)
    last_err = None
    # 尝试顺序：先试直连，再试本机代理
    proxy = _detect_local_proxy()
    modes = [None, proxy] if proxy else [None]
    for p in modes:
        for attempt in range(2):
            try:
                if p:
                    opener = build_opener(ProxyHandler({'http': p, 'https': p}))
                    with opener.open(req, timeout=timeout) as resp:
                        return json.loads(resp.read().decode('utf-8'))
                else:
                    with urlopen(req, timeout=timeout) as resp:
                        return json.loads(resp.read().decode('utf-8'))
            except Exception as e:
                last_err = e
                if '404' in str(e) or '400' in str(e):
                    raise
                time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f'行情接口请求失败: {last_err}')


def _today_bjt() -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _fetch_yahoo_bars(yahoo_sym: str, years: int = 7, force_refresh: bool = False) -> tuple[list, dict]:
    """抓取 Yahoo Finance 前复权日 K 线，跨自然日（北京时间）或超过 6 小时自动更新，确保区间每日滚动。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[^A-Za-z0-9._=-]', '_', yahoo_sym)
    cpath = CACHE_DIR / f'{safe}.json'
    today_bjt = _today_bjt()
    if not force_refresh and cpath.exists() and (time.time() - cpath.stat().st_mtime) < CACHE_TTL_SEC:
        cached = json.loads(cpath.read_text(encoding='utf-8'))
        if cached.get('bars') and cached.get('fetched_day') == today_bjt:
            return cached['bars'], cached.get('meta', {})

    now_utc = datetime.now(timezone.utc)
    p1 = int((now_utc - timedelta(days=int(years * 365 + 120))).timestamp())
    p2 = int(now_utc.timestamp())
    qs = urlencode(dict(period1=p1, period2=p2, interval='1d', includeAdjustedClose='true'))
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{quote(yahoo_sym, safe="=.-^")}?{qs}'
    data = _http_get_json(url, timeout=18)['chart']
    if data.get('error') or not data.get('result'):
        raise ValueError(f'无行情数据: {yahoo_sym}')

    res = data['result'][0]
    ts_list = res.get('timestamp') or []
    q = res['indicators']['quote'][0]
    adj_list = (res['indicators'].get('adjclose') or [{}])[0].get('adjclose')
    meta = res.get('meta', {})
    tz_off = meta.get('gmtoffset', 0) or 0
    today_str = now_utc.date().isoformat()

    rows = {}
    for i, t in enumerate(ts_list):
        o, h, l, c = q['open'][i], q['high'][i], q['low'][i], q['close'][i]
        if any(v is None or not math.isfinite(v) or v <= 0 for v in (o, h, l, c)):
            continue
        adj = adj_list[i] if (adj_list and i < len(adj_list) and adj_list[i] is not None) else c
        if not math.isfinite(adj) or adj <= 0:
            adj = c
        ratio = adj / c
        o, h, l, c = o * ratio, h * ratio, l * ratio, c * ratio
        h = max(h, o, c)
        l = min(l, o, c)
        d = datetime.fromtimestamp(t + tz_off, timezone.utc).date().isoformat()
        if d <= today_str:
            rows[d] = [d, round(o, 6), round(h, 6), round(l, 6), round(c, 6)]

    bars = sorted(rows.values(), key=lambda x: x[0])
    if len(bars) < 30:
        raise ValueError(f'{yahoo_sym} 可用日K线过少（仅 {len(bars)} 根）')

    meta_small = dict(
        symbol=meta.get('symbol', yahoo_sym),
        shortName=meta.get('shortName') or meta.get('longName') or yahoo_sym,
        instrumentType=meta.get('instrumentType', ''),
        currency=meta.get('currency', 'USD'),
    )
    cpath.write_text(
        json.dumps({'fetched_day': today_bjt, 'meta': meta_small, 'bars': bars}, ensure_ascii=False),
        encoding='utf-8',
    )
    return bars, meta_small


def _eastmoney_search(query: str) -> list[tuple[str, str, str]]:
    """东方财富实时中文财经搜索：可自动识别任意美股/A股/港股中文简称（如美光、阿斯麦、寒武纪、泡泡玛特、礼来等）。"""
    url = (
        'https://searchapi.eastmoney.com/api/suggest/get?input='
        + quote(query)
        + '&type=14&token=D43BF722C8E33BDC906FB84D85E326E8&count=12'
    )
    try:
        data = _http_get_json(url, timeout=8)
    except Exception:
        return []

    rows = data.get('QuotationCodeTable', {}).get('Data') or []
    scored = []
    q_low = query.strip().lower()
    for r in rows:
        code = (r.get('Code') or '').strip()
        name = (r.get('Name') or '').strip()
        mkt_num = str(r.get('MktNum') or '')
        sec_type = (r.get('SecurityTypeName') or '').strip()
        if not code or not name:
            continue

        # 仅映射主流交易所代码到 Yahoo Finance 代码
        if mkt_num in ('105', '106', '107'):
            ysym, mkt, pri = code.replace('.', '-'), '美股', 100
        elif mkt_num == '1' and re.fullmatch(r'\d{6}', code):
            ysym, mkt, pri = f'{code}.SS', 'A股', 98
        elif mkt_num == '0' and re.fullmatch(r'\d{6}', code):
            ysym, mkt, pri = f'{code}.SZ', 'A股', 98
        elif mkt_num == '116' and re.fullmatch(r'\d{4,5}', code):
            ysym, mkt, pri = f'{code.lstrip("0").zfill(4)}.HK', '港股', 95
        else:
            continue

        # 过滤掉查询公司名时混入的杠杆/反向/对冲 ETF
        if any(tag in name for tag in ('做多', '做空', '两倍', '二倍', '三倍', '反向', 'ADRhedged')) and not any(
            tag in query for tag in ('做多', '做空', '倍', 'ETF', 'etf')
        ):
            pri -= 40

        n_low = name.lower()
        if n_low == q_low or code.lower() == q_low:
            pri += 60
        elif n_low.startswith(q_low):
            pri += 40
        elif q_low in n_low:
            pri += 20
        if 'ETF' in sec_type.upper():
            mkt = mkt + 'ETF' if not mkt.endswith('ETF') else mkt
        scored.append((pri, ysym, name, mkt))

    scored.sort(key=lambda x: x[0], reverse=True)
    out, seen = [], set()
    for _, ysym, name, mkt in scored:
        if ysym not in seen:
            seen.add(ysym)
            out.append((ysym, name, mkt))
    return out[:4]


def _yahoo_search(query: str) -> tuple[str, str, str] | None:
    """Yahoo 搜索兜底，支持任意美股/A股/港股/ETF/加密代码或英文名称。"""
    url = f'https://query2.finance.yahoo.com/v1/finance/search?q={quote(query)}&quotesCount=6&newsCount=0'
    try:
        data = _http_get_json(url, timeout=10)
    except Exception:
        return None
    for q in data.get('quotes') or []:
        sym = q.get('symbol')
        qtype = (q.get('quoteType') or '').upper()
        if not sym or qtype not in ('EQUITY', 'ETF', 'CRYPTOCURRENCY', 'FUTURE', 'INDEX'):
            continue
        name = q.get('shortname') or q.get('longname') or sym
        mkt_map = {'CRYPTOCURRENCY': '加密', 'ETF': 'ETF', 'FUTURE': '大宗商品', 'INDEX': '指数'}
        mkt = mkt_map.get(qtype, '股票')
        if sym.endswith('.SS') or sym.endswith('.SZ'):
            mkt = 'A股'
        elif sym.endswith('.HK'):
            mkt = '港股'
        elif sym.endswith('.KS'):
            mkt = '韩股'
        return sym, name, mkt
    return None


def parse_user_tokens(raw: str) -> list[str]:
    """把用户输入拆分为标的名称/代码列表（支持逗号、顿号、空格、+、和、与）。"""
    if not raw or not raw.strip():
        return []
    # 保护带空格的常见名（如 标普 500 -> 标普500）
    cleaned = re.sub(r'标普\s*500', '标普500', raw.strip())
    cleaned = re.sub(r'沪深\s*300', '沪深300', cleaned)
    cleaned = re.sub(r'科创创业\s*50\s*ETF', '科创创业50ETF', cleaned, flags=re.I)
    cleaned = re.sub(r'SK\s*海力士', 'SK海力士', cleaned, flags=re.I)
    parts = re.split(r'[,，、;；+&/|]+|\s+|(?<=[\u4e00-\u9fa5A-Za-z0-9])(?:和|与)(?=[\u4e00-\u9fa5A-Za-z0-9])', cleaned)
    out, seen = [], set()
    for p in parts:
        p = p.strip()
        if not p or p in ('和', '与', '跟') or p.upper() == 'AND':
            continue
        k = p.upper()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out[:8]


# 以 B 结尾的传统原生加密币（严禁误当成币安股票代币 *BUSDT 剥离 B）
NATIVE_B_CRYPTO = {
    'BNBUSDT', 'SHIBUSDT', 'ARBUSDT', 'CKBUSDT', 'DGBUSDT', 'TRBUSDT',
    'PHBUSDT', 'MOBUSDT', 'VIBUSDT', 'AMBUSDT', 'BBUSDT', 'YBUSDT', 'BNCUSDT',
}
NATIVE_ON_CRYPTO = {'TON', 'AEON', 'ANON', 'AUCTION', 'BOSON', 'COMMON', 'ELON', 'LEGION', 'MON', 'HOLDSTATION'}
NATIVE_X_CRYPTO = {'AVAX', 'DYDX', 'CFX', 'GMX', 'STX', 'TRX', 'IMX', 'SNX', 'ALCX', 'FXS', 'FLUX', 'FRAX', 'WAXP', 'ADX', 'ACX', 'BTX', 'CHEX', 'ELX', 'GMRX', 'FOREX', 'CODEX', 'EDGEX', 'BDX', 'BOX', 'GHX'}
NATIVE_G_CRYPTO = {'PAXG', 'AGLD', 'OG', 'YGG', 'OMG', 'ONG', 'CFG', 'ERG', 'BTG', 'DOG', 'GOG', 'ARG', 'DAG', 'BELONG', 'GOMINING'}
GATE_EXPLICIT_UNDERLYING = {
    'SKHYON': ('000660.KS', 'SK海力士', '韩股'),
    'SKHYG': ('000660.KS', 'SK海力士', '韩股'),
    'SKHYNIXG': ('000660.KS', 'SK海力士', '韩股'),
    'SLVON': ('SLV', '白银ETF SLV', '大宗商品'),
    'TLTON': ('TLT', '20年长期美债 TLT', '美股ETF'),
    'GLDX': ('GLD', '黄金ETF GLD', '大宗商品'),
    'IAUON': ('IAU', '黄金ETF IAU', '大宗商品'),
    'CVXON': ('CVX', '雪佛龙石油 CVX', '美股'),
    'LMTON': ('LMT', '洛克希德马丁军工 LMT', '美股'),
    'SOXLG': ('SOXL', '3x做多半导体 SOXL', '美股ETF'),
    'KORUG': ('KORU', '3x做多韩国 KORU', '美股ETF'),
    'EWYG': ('EWY', '韩国大盘 EWY', '美股ETF'),
    'TQQQG': ('TQQQ', '3x做多纳指 TQQQ', '美股ETF'),
    'TQQQX': ('TQQQ', '3x做多纳指 TQQQ', '美股ETF'),
    'BRKBG': ('BRK-B', '伯克希尔 B', '美股'),
    'XAUT': ('GC=F', '黄金 XAUT', '大宗商品'),
}


def resolve_and_fetch(token: str, force_refresh: bool = False) -> dict:
    """多级智能解析单个用户输入（别名表 -> 币安*BUSDT & Gate *ON/*X/*G股票代币自动还原底层正股/ETF -> 代码格式 -> 东方财富中文搜索 -> Yahoo）。"""
    t = token.strip()
    tu = t.upper()
    tu_compact = tu.replace('_', '')

    # 1) 别名表直接命中（同时兼容 BTC_USDT / PAXG_USDT 下划线写法）
    if t in ALIASES or tu in ALIASES or tu_compact in ALIASES:
        ysym, name, mkt = ALIASES.get(t) or ALIASES.get(tu) or ALIASES[tu_compact]
        bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
        return dict(query=t, symbol=ysym, name=name, market=mkt, currency=meta.get('currency', 'USD'), bars=bars)

    # 2) Gate.io 代币化股票/ETF（*ON_USDT / *X_USDT / *G_USDT）与 币安 *BUSDT 自动映射到真实底层证券
    if re.fullmatch(r'[A-Z0-9]{2,12}_?USDT', tu):
        base = tu_compact[:-4]
        if base in GATE_EXPLICIT_UNDERLYING:
            ysym, name, mkt = GATE_EXPLICIT_UNDERLYING[base]
            bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
            return dict(query=t, symbol=ysym, name=f'{name} (映射 {tu})', market=mkt, currency=meta.get('currency', 'USD'), bars=bars)

        underlying = None
        if tu_compact.endswith('BUSDT') and tu_compact not in NATIVE_B_CRYPTO and len(base) >= 3:
            underlying = base[:-1]
        elif base.endswith('ON') and len(base) >= 4 and base not in NATIVE_ON_CRYPTO:
            underlying = base[:-2]
        elif '_' in tu and base.endswith('X') and len(base) >= 3 and base not in NATIVE_X_CRYPTO:
            underlying = base[:-1]
        elif '_' in tu and base.endswith('G') and len(base) >= 3 and base not in NATIVE_G_CRYPTO:
            underlying = base[:-1]

        if underlying:
            if underlying in ALIASES:
                ysym, name, mkt = ALIASES[underlying]
                bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
                return dict(query=t, symbol=ysym, name=f'{name} (映射 {tu})', market=mkt, currency=meta.get('currency', 'USD'), bars=bars)
            try:
                bars, meta = _fetch_yahoo_bars(underlying, force_refresh=force_refresh)
                if len(bars) >= 200:
                    itype = (meta.get('instrumentType') or '').upper()
                    mkt = '美股ETF' if itype == 'ETF' else '美股'
                    sname = meta.get('shortName') or underlying
                    return dict(query=t, symbol=underlying, name=f'{sname} (映射 {tu})', market=mkt, currency=meta.get('currency', 'USD'), bars=bars)
            except Exception:
                pass

    # 3) 6位 A股代码自动补全 .SS / .SZ
    if re.fullmatch(r'\d{6}', tu):
        suffix = '.SS' if tu[0] in ('5', '6', '9') else '.SZ'
        ysym = tu + suffix
        bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
        return dict(query=t, symbol=ysym, name=meta.get('shortName', ysym), market='A股', currency='CNY', bars=bars)

    # 4) 4~5位 港股代码（如 0700 / 09992）
    if re.fullmatch(r'\d{4,5}', tu):
        ysym = tu.lstrip('0').zfill(4) + '.HK'
        bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
        return dict(query=t, symbol=ysym, name=meta.get('shortName', ysym), market='港股', currency='HKD', bars=bars)

    # 5) XXXUSDT / XXX_USDT 自动转为 XXX-USD
    if re.fullmatch(r'[A-Z0-9]{2,10}_?USDT', tu):
        base = tu_compact[:-4]
        ysym = base + '-USD'
        bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
        return dict(query=t, symbol=ysym, name=base, market='加密', currency='USD', bars=bars)

    # 5) 若包含中文，优先使用东方财富实时中文财经搜索（支持任意美股/A股/港股中文名，如美光、阿斯麦、寒武纪、泡泡玛特等）
    if re.search(r'[\u4e00-\u9fa5]', t):
        for ysym, name, mkt in _eastmoney_search(t):
            try:
                bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
                return dict(query=t, symbol=ysym, name=name, market=mkt, currency=meta.get('currency', 'USD'), bars=bars)
            except Exception:
                continue

    # 6) 英文代码直接尝试 Yahoo，若失败且是纯字母短代码再尝试 -USD 加密货币
    candidates = [tu] if not re.search(r'[\u4e00-\u9fa5]', t) else []
    if re.fullmatch(r'[A-Z]{2,6}', tu):
        candidates.append(tu + '-USD')

    for cand in candidates:
        try:
            bars, meta = _fetch_yahoo_bars(cand, force_refresh=force_refresh)
            itype = (meta.get('instrumentType') or '').upper()
            mkt = '加密' if cand.endswith('-USD') or itype == 'CRYPTOCURRENCY' else (
                'A股' if cand.endswith(('.SS', '.SZ')) else (
                    '港股' if cand.endswith('.HK') else ('ETF' if itype == 'ETF' else '美股')
                )
            )
            return dict(query=t, symbol=cand, name=meta.get('shortName', cand), market=mkt, currency=meta.get('currency', 'USD'), bars=bars)
        except Exception:
            continue

    # 7) 东方财富（非中文英文公司名）+ Yahoo Search 兜底
    for ysym, name, mkt in _eastmoney_search(t):
        try:
            bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
            return dict(query=t, symbol=ysym, name=name, market=mkt, currency=meta.get('currency', 'USD'), bars=bars)
        except Exception:
            continue

    found = _yahoo_search(t)
    if found:
        ysym, name, mkt = found
        bars, meta = _fetch_yahoo_bars(ysym, force_refresh=force_refresh)
        return dict(query=t, symbol=ysym, name=name, market=mkt, currency=meta.get('currency', 'USD'), bars=bars)

    raise ValueError(f'未能识别标的「{t}」，请尝试更完整的公司名或代码（如 美光/MU、阿斯麦/ASML、ZEC、600519）')


def _prepare_asset(item: dict) -> dict:
    """在单标的原生交易日线上预计算 MA200、ATR20、单日收益率与 30/90/180 天滚动涨幅。"""
    bars = item['bars']
    dates = [b[0] for b in bars]
    opens = {b[0]: b[1] for b in bars}
    closes = [b[4] for b in bars]
    close_map = {b[0]: b[4] for b in bars}

    ma_map, atr_map, ret_map, er20_map = {}, {}, {}, {}
    trs = [0.0]
    abs_diff = [0.0]
    for i in range(1, len(bars)):
        _, o, h, l, c = bars[i]
        pc = bars[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        abs_diff.append(abs_diff[-1] + abs(c - pc))
        ret_map[dates[i]] = c / pc - 1.0

    for i in range(DEFAULT_ER_WINDOW, len(bars)):
        path = abs_diff[i] - abs_diff[i - DEFAULT_ER_WINDOW]
        er20_map[dates[i]] = (abs(closes[i] - closes[i - DEFAULT_ER_WINDOW]) / path) if path > 1e-12 else 0.0

    # 累计求和加速 MA200 / ATR20
    c_prefix = [0.0]
    tr_prefix = [0.0]
    for c, tr in zip(closes, trs):
        c_prefix.append(c_prefix[-1] + c)
        tr_prefix.append(tr_prefix[-1] + tr)

    for i in range(199, len(bars)):
        d = dates[i]
        ma_map[d] = (c_prefix[i + 1] - c_prefix[i + 1 - 200]) / 200.0
        atr_map[d] = (tr_prefix[i + 1] - tr_prefix[i + 1 - 20]) / 20.0

    # 估算年交易日数（加密约 365，股票约 252）
    span_days = max(1, (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days)
    bars_per_year = min(365.0, max(200.0, len(bars) / (span_days / 365.25)))

    first_ready = dates[199] if len(dates) >= 200 else None
    return dict(
        **item,
        dates=dates,
        date_set=set(dates),
        opens=opens,
        closes=closes,
        close_map=close_map,
        ma_map=ma_map,
        atr_map=atr_map,
        ret_map=ret_map,
        er20_map=er20_map,
        bars_per_year=bars_per_year,
        first_ready=first_ready,
    )


def _latest_close_on_or_before(asset: dict, target_iso: str):
    idx = bisect_right(asset['dates'], target_iso) - 1
    if idx < 0:
        return None
    return asset['closes'][idx]


def _strength_ranks(assets: list[dict], day_iso: str) -> dict[str, float]:
    """按日历回看 30/90/180 天涨幅计算截面强度分位（兼容股票休市与加密 24/7 混排）。"""
    n = len(assets)
    if n == 1:
        return {assets[0]['symbol']: 0.5}
    d_obj = date.fromisoformat(day_iso)
    acc = {a['symbol']: 0.0 for a in assets}
    valid_periods = 0
    for h in PERIODS:
        past_iso = (d_obj - timedelta(days=h)).isoformat()
        rets = {}
        ok = True
        for a in assets:
            c_now = _latest_close_on_or_before(a, day_iso)
            c_old = _latest_close_on_or_before(a, past_iso)
            if not c_now or not c_old or c_old <= 0:
                ok = False
                break
            rets[a['symbol']] = c_now / c_old - 1.0
        if not ok:
            continue
        valid_periods += 1
        for s, x in rets.items():
            acc[s] += sum((x > y) + 0.5 * (x == y) for k, y in rets.items() if k != s) / (n - 1)
    if valid_periods == 0:
        return {a['symbol']: 0.5 for a in assets}
    return {s: v / valid_periods for s, v in acc.items()}


CURR_PREFIX = {'USD': '$', 'CNY': '¥', 'HKD': 'HK$', 'KRW': '₩', 'EUR': '€', 'JPY': '¥', 'GBP': '£'}


def _fmt_px(x: float, currency: str = 'USD') -> str:
    pref = CURR_PREFIX.get((currency or 'USD').upper(), '$')
    if x >= 100:
        return f'{pref}{x:,.2f}'
    if x >= 1:
        return f'{pref}{x:.2f}'
    return f'{pref}{x:.4f}'


def _cov_matrix(
    assets: list[dict],
    day_iso: str,
    *,
    use_multi_cov: bool = True,
    common_days: list[str] | None = None,
) -> list[list[float]]:
    """计算年化协方差矩阵：V3.7+ 采用多周期加权 0.5·Σ20 + 0.3·Σ60 + 0.2·Σ120，V3.6 采用单周期 60 日。"""
    n = len(assets)
    windows = MULTI_COV_WINDOWS if use_multi_cov else ((COV_WINDOW, 1.0),)

    if n == 1:
        a = assets[0]
        idx = bisect_right(a['dates'], day_iso) - 1
        acc_var = 0.0
        w_sum = 0.0
        for w, wt in windows:
            lo = max(1, idx - w + 1)
            rs = [a['ret_map'][a['dates'][k]] for k in range(lo, idx + 1) if a['dates'][k] in a['ret_map']]
            if len(rs) < min(10, w):
                continue
            acc_var += wt * a['bars_per_year'] * covariance(rs, rs)
            w_sum += wt
        return [[acc_var / w_sum]] if w_sum > 0 else [[0.0]]

    common = common_days if common_days is not None else sorted(set.intersection(*(set(a['ret_map']) for a in assets)))
    idx = bisect_right(common, day_iso) - 1
    if idx < 15:
        return [[0.0] * n for _ in range(n)]

    acc = [[0.0] * n for _ in range(n)]
    w_sum = 0.0
    for w, wt in windows:
        if idx + 1 < min(15, w):
            continue
        win_days = common[max(0, idx - w + 1):idx + 1]
        if len(win_days) < 10:
            continue
        span_days = max(1, (date.fromisoformat(win_days[-1]) - date.fromisoformat(win_days[0])).days)
        ann_factor = min(365.0, max(200.0, len(win_days) / (span_days / 365.25)))
        samples = [[a['ret_map'][d] for d in win_days] for a in assets]
        for r_i in range(n):
            for c_i in range(n):
                acc[r_i][c_i] += wt * ann_factor * covariance(samples[r_i], samples[c_i])
        w_sum += wt

    if w_sum <= 0:
        return [[0.0] * n for _ in range(n)]
    if abs(w_sum - 1.0) > 1e-9:
        acc = [[v / w_sum for v in row] for row in acc]
    return acc


def _metrics(nav_series: list[tuple[str, float]]) -> dict:
    """基于日度净值序列计算总收益、年化收益、最大回撤与夏普比率。"""
    if len(nav_series) < 2:
        return dict(ret=0.0, cagr=0.0, max_dd=0.0, sharpe=0.0, final=INIT_CAPITAL)
    start_val = nav_series[0][1]
    end_val = nav_series[-1][1]
    ret = end_val / start_val - 1.0
    days_span = max(1, (date.fromisoformat(nav_series[-1][0]) - date.fromisoformat(nav_series[0][0])).days)
    yrs = days_span / 365.25
    cagr = (end_val / start_val) ** (1.0 / yrs) - 1.0 if yrs > 0.05 and end_val > 0 else ret

    peak = start_val
    max_dd = 0.0
    rets = []
    for i, (_, v) in enumerate(nav_series):
        if v > peak:
            peak = v
        dd = v / peak - 1.0 if peak > 0 else 0.0
        if dd < max_dd:
            max_dd = dd
        if i > 0 and nav_series[i - 1][1] > 0:
            rets.append(v / nav_series[i - 1][1] - 1.0)

    bars_per_yr = len(rets) / max(yrs, 0.05)
    sd = stdev(rets) if len(rets) >= 5 else 0.0
    sharpe = (mean(rets) / sd * math.sqrt(bars_per_yr)) if sd > 1e-12 else 0.0
    return dict(
        ret=round(ret, 4),
        cagr=round(cagr, 4),
        max_dd=round(max_dd, 4),
        sharpe=round(sharpe, 2),
        final=round(end_val, 2),
    )


def _latest_bar_on_or_before(asset: dict, target_iso: str):
    idx = bisect_right(asset['dates'], target_iso) - 1
    if idx < 0:
        return None
    d = asset['dates'][idx]
    if d not in asset['ma_map']:
        return None
    return d, asset['close_map'][d], asset['ma_map'][d], asset['atr_map'][d]


def simulate_window(
    assets: list[dict],
    start_iso: str,
    end_iso: str,
    need_curve: bool = False,
    *,
    strategy_version: str = 'V3.8.2',
    max_slots: int = DEFAULT_MAX_SLOTS,
    corr_cap: float = DEFAULT_CORR_CAP,
    crypto_cap: int = 0,
    max_single_pos: float = DEFAULT_MAX_SINGLE_POS,
    add2_min_er: float = DEFAULT_ADD2_MIN_ER,
    need_signal: bool = False,
) -> dict:
    """在 [start_iso, end_iso] 区间内运行当前生效版本策略（默认 V3.8.2）与等权一直持有（无隐形再平衡）。"""
    syms = [a['symbol'] for a in assets]
    sym_idx = {s: i for i, s in enumerate(syms)}
    amap = {a['symbol']: a for a in assets}
    n = len(assets)
    sv = (strategy_version or 'V3.8.2').strip().upper()
    use_v37 = sv != 'V3.6'
    use_v38 = sv.startswith('V3.8')
    eff_single_pos = max_single_pos if (use_v38 and n > 1 and max_single_pos and max_single_pos > 0) else 0.0
    slot_div = min(n, max_slots) if (use_v37 and max_slots and max_slots > 0) else n
    crypto_set = {a['symbol'] for a in assets if a.get('market') == '加密'}
    eff_crypto_cap = crypto_cap if (use_v37 and crypto_cap and crypto_cap > 0 and len(crypto_set) < n) else 0
    common_ret_days = (
        sorted(set.intersection(*(set(a['ret_map']) for a in assets)))
        if n > 1 else None
    )

    # 区间内的全市场交易日并集
    all_days = sorted({d for a in assets for d in a['dates'] if start_iso <= d <= end_iso})
    if len(all_days) < 10:
        raise ValueError('回测窗口有效交易日不足')

    # --- 1) 等权一直持有（Buy & Hold，严禁隐形再平衡） ---
    bh_qty = {}
    bh_cash = 0.0
    slot_cap = INIT_CAPITAL / n
    for s in syms:
        a = amap[s]
        first_d = next((d for d in a['dates'] if d >= start_iso), None)
        if first_d:
            px = a['opens'][first_d]
            bh_qty[s] = (slot_cap * (1.0 - ONE_WAY_FEE)) / px
        else:
            bh_qty[s] = 0.0
            bh_cash += slot_cap

    # --- 2) 策略状态（V3.8 盈利扩仓+阶梯止损 / V3.7 / V3.6 兼容） ---
    cash = INIT_CAPITAL
    qty = {s: 0.0 for s in syms}
    stop = {s: 0.0 for s in syms}
    ref = {}
    cost_basis = {s: 0.0 for s in syms}
    entry_price = {s: 0.0 for s in syms}
    entry_day = {s: '' for s in syms}
    entry_atr = {s: 0.0 for s in syms}
    init_stop_dist = {s: 0.0 for s in syms}
    target_budget = {s: 0.0 for s in syms}
    adds_done = {s: 0 for s in syms}
    for s in syms:
        c0 = _latest_close_on_or_before(amap[s], start_iso)
        ref[s] = c0 if c0 else amap[s]['closes'][0]

    pending_sells = set()
    pending_buys = {}  # s -> (budget_usdt, init_width, is_add, add_step, atr, base_budget)
    closed_trades = 0
    win_trades = 0

    strat_nav = []
    bh_nav = []
    current_signals = []

    for d in all_days:
        # Step A: 次日开盘成交（仅在标的当日开市时执行）
        for s in list(pending_sells):
            a = amap[s]
            if d in a['date_set'] and qty[s] > 0:
                px = a['opens'][d]
                proceeds = qty[s] * px * (1.0 - ONE_WAY_FEE)
                cash += proceeds
                closed_trades += 1
                if proceeds > cost_basis[s]:
                    win_trades += 1
                qty[s] = 0.0
                stop[s] = 0.0
                cost_basis[s] = 0.0
                entry_price[s] = 0.0
                entry_day[s] = ''
                entry_atr[s] = 0.0
                init_stop_dist[s] = 0.0
                target_budget[s] = 0.0
                adds_done[s] = 0
                ref[s] = px
                pending_sells.discard(s)

        for s in list(pending_buys):
            a = amap[s]
            if d in a['date_set']:
                budget, init_w, is_add, add_step, atr_v, base_b = pending_buys.pop(s)
                px = a['opens'][d]
                spend = min(budget, cash)
                if eff_single_pos > 0:
                    eq_open = cash + sum(
                        qty[k] * (amap[k]['opens'].get(d) or _latest_close_on_or_before(amap[k], d) or 0.0)
                        for k in syms if qty[k] > 0
                    )
                    spend = min(spend, max(0.0, eq_open * eff_single_pos - qty[s] * px))
                if spend > 1e-6:
                    if is_add and qty[s] > 0:
                        qty[s] += (spend * (1.0 - ONE_WAY_FEE)) / px
                        cash -= spend
                        cost_basis[s] += spend
                        adds_done[s] = add_step
                        stop[s] = max(stop[s], px * (1.0 - init_w))
                    elif not is_add and qty[s] == 0:
                        qty[s] = (spend * (1.0 - ONE_WAY_FEE)) / px
                        cash -= spend
                        cost_basis[s] = spend
                        entry_price[s] = px
                        entry_day[s] = d
                        stop[s] = px * (1.0 - init_w)
                        entry_atr[s] = atr_v
                        init_stop_dist[s] = max(1e-9, px - stop[s])
                        target_budget[s] = base_b
                        adds_done[s] = 0
                        ref[s] = px

        # Step B: 收盘按各自最新已知收盘价计算组合净值
        marks = {}
        for s in syms:
            m = _latest_close_on_or_before(amap[s], d)
            marks[s] = m if m else amap[s]['closes'][0]

        eq_strat = cash + sum(qty[s] * marks[s] for s in syms)
        eq_bh = bh_cash + sum(bh_qty[s] * marks[s] for s in syms)
        strat_nav.append((d, eq_strat))
        bh_nav.append((d, eq_bh))

        # Step C: 收盘生成下一交易日信号；若为最后一日且需要输出当前操作建议，则只读评估最新信号不下单
        is_last = (d == all_days[-1])
        if is_last and not need_signal:
            break

        want_buy = []
        want_add = []
        held_idx = []
        sig_by_sym = {}

        for s in syms:
            a = amap[s]
            if is_last:
                bar = _latest_bar_on_or_before(a, d)
                if not bar:
                    continue
                bar_day, c, ma, a20 = bar
            else:
                if d not in a['date_set'] or d not in a['ma_map']:
                    if qty[s] > 0 and s not in pending_sells:
                        held_idx.append(sym_idx[s])
                    continue
                bar_day, c, ma, a20 = d, a['close_map'][d], a['ma_map'][d], a['atr_map'][d]

            ma_gap = (c / ma - 1.0) if ma > 0 else 0.0
            width = (INITIAL_K * a20 / c) if c > 0 else 0.0
            cur = a['currency']

            if qty[s] > 0:
                new_ref = max(ref[s], c)
                tk = tiered_trail_k(c, entry_price[s], init_stop_dist[s], enabled=use_v38)
                new_stop = max(stop[s], new_ref - tk * a20)
                if not is_last:
                    ref[s] = new_ref
                    stop[s] = new_stop
                pnl = (c / entry_price[s] - 1.0) if entry_price[s] > 0 else 0.0
                stop_dist = ((c - new_stop) / c) if c > 0 else 0.0
                r_mult = ((c - entry_price[s]) / init_stop_dist[s]) if (init_stop_dist[s] > 1e-12 and entry_price[s] > 0) else 0.0
                if s in pending_sells or c <= new_stop:
                    if not is_last:
                        pending_sells.add(s)
                        pending_buys.pop(s, None)
                    if is_last:
                        sig_by_sym[s] = dict(
                            symbol=s, name=a['name'], market=a['market'], currency=cur,
                            as_of_date=bar_day, latest_price=round(c, 6), ma200=round(ma, 6),
                            ma_gap=round(ma_gap, 4), atr20=round(a20, 6), stop_width=round(width, 4),
                            vol_blocked=width > MAX_WIDTH,
                            action='SELL', action_cn='触发卖出', badge='sell',
                            in_position=True, entry_day=entry_day[s], entry_price=round(entry_price[s], 6),
                            float_pnl=round(pnl, 4), locked_stop=round(new_stop, 6),
                            stop_dist=round(stop_dist, 4), buy_trigger=None, need_pct=None,
                            headline='已触发止损卖出信号（下一交易日开盘清仓）',
                            detail=(
                                f'最新收盘 {_fmt_px(c, cur)} ≤ 锁定止损价 {_fmt_px(new_stop, cur)}（{tk:.1f}×ATR档）'
                                f'（本轮 {entry_day[s]} @ {_fmt_px(entry_price[s], cur)} 入场，累计 {pnl*100:+.1f}%）'
                            ),
                            empty_note='若当前空仓：禁止抄底追买，等回调企稳并重新触发买入信号后再看',
                        )
                else:
                    held_idx.append(sym_idx[s])
                    # V3.8-A2 盈利扩仓触发判断（V3.8.2：高位第 2 扩需满足 ER20 >= add2_min_er）
                    add_triggered = None
                    er_blocked_note = ''
                    if (
                        use_v38
                        and s not in pending_buys
                        and adds_done[s] < len(PYRAMID_STEPS)
                        and entry_atr[s] > 1e-12
                        and c > entry_price[s]
                        and 0 < width <= MAX_WIDTH
                    ):
                        gain_atr = (c - entry_price[s]) / entry_atr[s]
                        req_atr, ratio = PYRAMID_STEPS[adds_done[s]]
                        if gain_atr >= req_atr:
                            next_step = adds_done[s] + 1
                            er_now = a.get('er20_map', {}).get(bar_day, 1.0)
                            if next_step >= 2 and add2_min_er > 0 and er_now < add2_min_er:
                                er_blocked_note = f' · 高位二扩暂缓(ER20={er_now:.2f}<{add2_min_er:.2f})'
                            else:
                                base_b = target_budget[s] if target_budget[s] > 0 else cost_basis[s]
                                req_add = base_b * ratio
                                if eff_single_pos > 0 and eq_strat > 0:
                                    req_add = min(req_add, max(0.0, eq_strat * eff_single_pos - qty[s] * c))
                                if req_add > 1e-6:
                                    add_triggered = (s, req_add, width, next_step, a20, base_b, req_atr, ratio)
                                    want_add.append(add_triggered)
                    if is_last:
                        v38_note = f' · 浮盈 {r_mult:+.1f}R / {tk:.1f}×ATR止损 · 已扩仓 {adds_done[s]}/2{er_blocked_note}' if use_v38 else ''
                        sig_by_sym[s] = dict(
                            symbol=s, name=a['name'], market=a['market'], currency=cur,
                            as_of_date=bar_day, latest_price=round(c, 6), ma200=round(ma, 6),
                            ma_gap=round(ma_gap, 4), atr20=round(a20, 6), stop_width=round(width, 4),
                            vol_blocked=width > MAX_WIDTH,
                            action='HOLD', action_cn=('持仓中 · 触发盈利扩仓' if add_triggered else '持仓中 · 暂不卖出'),
                            badge=('buy' if add_triggered else 'hold'),
                            in_position=True, entry_day=entry_day[s], entry_price=round(entry_price[s], 6),
                            float_pnl=round(pnl, 4), locked_stop=round(new_stop, 6),
                            stop_dist=round(stop_dist, 4), buy_trigger=None, need_pct=None,
                            headline=(
                                f'趋势走强 · 触发盈利扩仓第 {add_triggered[3]} 笔（+{add_triggered[6]:.0f}×ATR）'
                                if add_triggered else '趋势延续 · 算法当前持仓中（未跌破止损，继续持有不卖）'
                            ),
                            detail=(
                                f'策略于 {entry_day[s]} @ {_fmt_px(entry_price[s], cur)} 入场，当前浮盈 {pnl*100:+.1f}%{v38_note}；'
                                f'锁定止损价 {_fmt_px(new_stop, cur)}（自现价再跌 {stop_dist*100:.1f}% 才触发卖出）'
                            ),
                            empty_note=(
                                f'若你当前空仓：该标的已在多头趋势中途（高于 MA200 {ma_gap*100:+.1f}%），'
                                f'严格按策略规则不中途追高；若强行轻仓跟随，硬止损须守在 {_fmt_px(new_stop, cur)}'
                            ),
                        )
            else:
                new_ref = min(ref[s], c)
                if not is_last:
                    ref[s] = new_ref
                reb_trigger = new_ref + ENTRY_K * a20
                buy_trigger = max(ma, reb_trigger)
                need_pct = (buy_trigger / c - 1.0) if c > 0 else 0.0
                if s in pending_buys:
                    if is_last:
                        init_stop = c * (1.0 - width)
                        sig_by_sym[s] = dict(
                            symbol=s, name=a['name'], market=a['market'], currency=cur,
                            as_of_date=bar_day, latest_price=round(c, 6), ma200=round(ma, 6),
                            ma_gap=round(ma_gap, 4), atr20=round(a20, 6), stop_width=round(width, 4),
                            vol_blocked=False,
                            action='BUY', action_cn='建议买入', badge='buy',
                            in_position=False, entry_day='', entry_price=None, float_pnl=None,
                            locked_stop=round(init_stop, 6), stop_dist=round(width, 4),
                            buy_trigger=round(buy_trigger, 6), need_pct=round(need_pct, 4),
                            headline='已触发买入信号（待下一交易日开盘执行）',
                            detail=f'已满足全部入场条件，计划初始止损约 {_fmt_px(init_stop, cur)}（3×ATR宽 {width*100:.1f}%）',
                            empty_note='',
                        )
                    continue
                if c > ma and c >= reb_trigger and 0 < width <= MAX_WIDTH:
                    want_buy.append((s, width, bar_day, c, ma, a20, ma_gap, new_ref, buy_trigger, need_pct))
                elif is_last:
                    if width > MAX_WIDTH:
                        act, act_cn, bdg = 'VOL_BLOCKED', '高波保护 · 暂不买入', 'warn'
                        hl = '高波动熔断保护中 · 暂不开新仓'
                        dtl = (
                            f'3×ATR 止损宽度达 {width*100:.1f}%（超过 30% 安全上限），极端波动期禁止盲目追入；'
                            f'当前距 MA200 {ma_gap*100:+.1f}%'
                        )
                    else:
                        act, act_cn, bdg = 'FLAT', '空仓观望 · 暂不买入', 'flat'
                        if c <= ma:
                            hl = '处于 200 日均线下方 · 空仓等待右侧趋势'
                            dtl = (
                                f'最新收盘 {_fmt_px(c, cur)} 低于 MA200（{_fmt_px(ma, cur)}，偏离 {ma_gap*100:+.1f}%）；'
                                f'需涨至 {_fmt_px(buy_trigger, cur)}（还需 {need_pct*100:+.1f}%）才触发买入'
                            )
                        else:
                            hl = '反弹幅度未达 3×ATR · 暂不买入'
                            dtl = (
                                f'虽站上 MA200（{ma_gap*100:+.1f}%），但距阶段低点 {_fmt_px(new_ref, cur)} 反弹未满 3×ATR；'
                                f'需涨至 {_fmt_px(buy_trigger, cur)}（还需 {need_pct*100:+.1f}%）才触发买入'
                            )
                    sig_by_sym[s] = dict(
                        symbol=s, name=a['name'], market=a['market'], currency=cur,
                        as_of_date=bar_day, latest_price=round(c, 6), ma200=round(ma, 6),
                        ma_gap=round(ma_gap, 4), atr20=round(a20, 6), stop_width=round(width, 4),
                        vol_blocked=width > MAX_WIDTH,
                        action=act, action_cn=act_cn, badge=bdg,
                        in_position=False, entry_day='', entry_price=None, float_pnl=None,
                        locked_stop=None, stop_dist=None,
                        buy_trigger=round(buy_trigger, 6), need_pct=round(need_pct, 4),
                        headline=hl, detail=dtl, empty_note='',
                    )

        ranks = _strength_ranks(assets, d) if (want_buy or want_add or is_last) else {}
        if (want_buy or want_add) and (cash > 1e-6 or is_last):
            cov = _cov_matrix(assets, d, use_multi_cov=use_v37, common_days=common_ret_days)
            base_slot = eq_strat / slot_div

            # V3.7+ 动态择优：按动量排名降序筛选，执行总槽位上限（含待成交新买单）+ 加密组席位上限 + 可选相关性去重
            ordered_buy = sorted(want_buy, key=lambda x: ranks.get(x[0], 0.5), reverse=True) if use_v37 else want_buy
            selected_idx = list(held_idx) + [sym_idx[q] for q, pb in pending_buys.items() if not pb[2]]
            crypto_used = sum(1 for k_i in selected_idx if syms[k_i] in crypto_set)
            free_slots = max(0, slot_div - len(selected_idx)) if use_v37 else len(ordered_buy)

            accepted = []
            raw_budgets = {}
            for item_b in ordered_buy:
                s, width, bar_day, c, ma, a20, ma_gap, new_ref, buy_trigger, need_pct = item_b
                j = sym_idx[s]
                a = amap[s]
                cur = a['currency']
                skip_reason = None
                if use_v37 and len(accepted) >= free_slots:
                    skip_reason = f'组合持仓槽位已满（上限 {slot_div} 仓）'
                elif eff_crypto_cap > 0 and s in crypto_set and crypto_used >= eff_crypto_cap:
                    skip_reason = f'加密组席位已满（上限 {eff_crypto_cap} 席）'
                elif use_v37 and corr_cap is not None and corr_cap > 0 and n > 1:
                    for k_idx in selected_idx:
                        rho = _pair_corr(cov, j, k_idx)
                        if rho > corr_cap:
                            skip_reason = f'相关性去重（与 {amap[syms[k_idx]]["name"]} 相关性 ρ={rho:.2f} > {corr_cap:.2f}）'
                            break
                if skip_reason is not None:
                    if is_last:
                        sig_by_sym[s] = dict(
                            symbol=s, name=a['name'], market=a['market'], currency=cur,
                            as_of_date=bar_day, latest_price=round(c, 6), ma200=round(ma, 6),
                            ma_gap=round(ma_gap, 4), atr20=round(a20, 6), stop_width=round(width, 4),
                            vol_blocked=False,
                            action='SKIP', action_cn='满足趋势 · 组合去重跳过', badge='warn',
                            in_position=False, entry_day='', entry_price=None, float_pnl=None,
                            locked_stop=None, stop_dist=None,
                            buy_trigger=round(buy_trigger, 6), need_pct=round(need_pct, 4),
                            headline=f'单标的满足买入条件，但组合风控跳过（{skip_reason}）',
                            detail=f'高于 MA200 {ma_gap*100:+.1f}%，但被 {strategy_version} 组合规则拦截：{skip_reason}',
                            empty_note='',
                        )
                    continue

                loss_rate = 1.0 - (1.0 - width) * (1.0 - ONE_WAY_FEE) / (1.0 + ONE_WAY_FEE)
                risk_frac = min(1.0, MAX_RISK / max(loss_rate, 1e-9))
                mult = 1.0 + TILT * (ranks.get(s, 0.5) - 0.5)
                b_raw = base_slot * mult * risk_frac
                if eff_single_pos > 0 and eq_strat > 0:
                    b_raw = min(b_raw, eq_strat * eff_single_pos)
                raw_budgets[s] = b_raw
                selected_idx.append(j)
                if s in crypto_set:
                    crypto_used += 1
                accepted.append(item_b)

            # 并入 V3.8-A2 盈利扩仓预算，与新开仓共同接受 40% 组合波动率上限与现金约束
            add_budgets = {it[0]: it[1] for it in want_add}
            requested = sum(raw_budgets.values()) + sum(add_budgets.values())
            scale = 0.0
            if requested > 0 and eq_strat > 0 and cash > 1e-6:
                live_w = [qty[s] * marks[s] / eq_strat for s in syms]
                new_w = [(raw_budgets.get(s, 0.0) + add_budgets.get(s, 0.0)) / eq_strat for s in syms]
                scale = min(1.0, cash / requested, space(live_w, new_w, cov, VOL_CAP))

            if is_last:
                for item_b in accepted:
                    s, width, bar_day, c, ma, a20, ma_gap, new_ref, buy_trigger, need_pct = item_b
                    a = amap[s]
                    cur = a['currency']
                    init_stop = c * (1.0 - width)
                    if scale > 1e-6:
                        sig_by_sym[s] = dict(
                            symbol=s, name=a['name'], market=a['market'], currency=cur,
                            as_of_date=bar_day, latest_price=round(c, 6), ma200=round(ma, 6),
                            ma_gap=round(ma_gap, 4), atr20=round(a20, 6), stop_width=round(width, 4),
                            vol_blocked=False,
                            action='BUY', action_cn='建议买入', badge='buy',
                            in_position=False, entry_day='', entry_price=None, float_pnl=None,
                            locked_stop=round(init_stop, 6), stop_dist=round(width, 4),
                            buy_trigger=round(buy_trigger, 6), need_pct=round(need_pct, 4),
                            headline='满足全部入场条件 · 建议下一交易日开盘买入',
                            detail=(
                                f'站上 MA200（{ma_gap*100:+.1f}%）且较阶段低点 {_fmt_px(new_ref, cur)} 反弹达 3×ATR，'
                                f'波动健康（3×ATR宽 {width*100:.1f}% ≤ 30%）；计划初始止损约 {_fmt_px(init_stop, cur)}'
                            ),
                            empty_note='',
                        )
                    else:
                        sig_by_sym[s] = dict(
                            symbol=s, name=a['name'], market=a['market'], currency=cur,
                            as_of_date=bar_day, latest_price=round(c, 6), ma200=round(ma, 6),
                            ma_gap=round(ma_gap, 4), atr20=round(a20, 6), stop_width=round(width, 4),
                            vol_blocked=False,
                            action='SKIP', action_cn='波动/现金已满 · 暂缓买入', badge='warn',
                            in_position=False, entry_day='', entry_price=None, float_pnl=None,
                            locked_stop=round(init_stop, 6), stop_dist=round(width, 4),
                            buy_trigger=round(buy_trigger, 6), need_pct=round(need_pct, 4),
                            headline='趋势已触发，但组合 40% 年化波动上限或可用现金已满',
                            detail=f'单标的已达标，按 {strategy_version} 组合风控暂缓开新仓',
                            empty_note='',
                        )
            elif scale > 0.01:
                for item_b in accepted:
                    s, width, _, _, _, a20 = item_b[0], item_b[1], item_b[2], item_b[3], item_b[4], item_b[5]
                    b = raw_budgets[s] * scale
                    if b > 1e-6:
                        pending_buys[s] = (b, width, False, 0, a20, raw_budgets[s])
                for s, add_b, width, next_step, a20, base_b, _, _ in want_add:
                    b = add_b * scale
                    if b > 1e-6:
                        pending_buys[s] = (b, width, True, next_step, a20, base_b)

        if is_last:
            for s in syms:
                if s in sig_by_sym:
                    rk = ranks.get(s, 0.5)
                    sig_by_sym[s]['rank'] = round(rk, 2)
                    sig_by_sym[s]['multiplier'] = round(1.0 + TILT * (rk - 0.5), 2)
                    current_signals.append(sig_by_sym[s])
            break

    sm = _metrics(strat_nav)
    bm = _metrics(bh_nav)
    res = dict(
        start_date=all_days[0],
        end_date=all_days[-1],
        bh_return=bm['ret'],
        bh_cagr=bm['cagr'],
        bh_max_dd=bm['max_dd'],
        bh_sharpe=bm['sharpe'],
        bh_final=bm['final'],
        strat_return=sm['ret'],
        strat_cagr=sm['cagr'],
        strat_max_dd=sm['max_dd'],
        strat_sharpe=sm['sharpe'],
        strat_final=sm['final'],
        trades=closed_trades,
        win_rate=round(win_trades / closed_trades, 4) if closed_trades > 0 else None,
        excess_return=round(sm['ret'] - bm['ret'], 4),
        dd_improve=round(sm['max_dd'] - bm['max_dd'], 4),  # 正值表示回撤更小
    )

    if need_curve:
        # 等间隔抽样至最多 140 个点，前端绘图顺滑
        step = max(1, len(strat_nav) // 135)
        idxs = list(range(0, len(strat_nav), step))
        if idxs[-1] != len(strat_nav) - 1:
            idxs.append(len(strat_nav) - 1)
        res['curve'] = dict(
            dates=[strat_nav[i][0] for i in idxs],
            strat=[round(strat_nav[i][1] / INIT_CAPITAL, 4) for i in idxs],
            bh=[round(bh_nav[i][1] / INIT_CAPITAL, 4) for i in idxs],
        )
    if need_signal:
        res['current_signals'] = current_signals
    return res


def _run_horizons(
    assets: list[dict],
    title: str,
    *,
    strategy_version: str = 'V3.8.2',
    max_slots: int = DEFAULT_MAX_SLOTS,
    corr_cap: float = DEFAULT_CORR_CAP,
    crypto_cap: int = 0,
    max_single_pos: float = DEFAULT_MAX_SINGLE_POS,
    add2_min_er: float = DEFAULT_ADD2_MIN_ER,
) -> dict:
    """对单标的或组合运行近 1、2、3、5 年动态滚动回测，并从最长连续窗口提取最新实时操作信号。"""
    ready_dates = [a['first_ready'] for a in assets if a['first_ready']]
    if len(ready_dates) != len(assets):
        short_syms = [a['name'] for a in assets if not a['first_ready']]
        raise ValueError(f'以下标的上市时间不足 200 个交易日，无法计算 MA200：{", ".join(short_syms)}')

    min_start = max(ready_dates)
    end_iso = min(a['dates'][-1] for a in assets)
    if min_start >= end_iso:
        raise ValueError('所选标的历史时间区间无重叠，无法组合回测')

    end_dt = date.fromisoformat(end_iso)
    min_dt = date.fromisoformat(min_start)
    avail_years = (end_dt - min_dt).days / 365.25

    # 先确定最长可用窗口，只在最长窗口计算 current_signals（最完整连续状态机）
    avail_flags = []
    for y in HORIZON_YEARS:
        ok = min_start <= (end_dt - timedelta(days=int(round(y * 365.25)) - 25)).isoformat()
        avail_flags.append(ok)
    longest_idx = max((i for i, ok in enumerate(avail_flags) if ok), default=-1)

    horizons = []
    best_curve = None
    best_curve_label = ''
    latest_signals = []
    for idx_y, y in enumerate(HORIZON_YEARS):
        if not avail_flags[idx_y]:
            horizons.append(dict(years=y, label=f'近 {y} 年', available=False))
            continue
        target_start = (end_dt - timedelta(days=int(round(y * 365.25)))).isoformat()
        actual_start = max(target_start, min_start)
        want_sig = (idx_y == longest_idx)
        row = simulate_window(
            assets, actual_start, end_iso, need_curve=True,
            strategy_version=strategy_version, max_slots=max_slots, corr_cap=corr_cap,
            crypto_cap=crypto_cap, max_single_pos=max_single_pos, add2_min_er=add2_min_er, need_signal=want_sig,
        )
        if want_sig:
            latest_signals = row.pop('current_signals', [])
        best_curve = row['curve']
        best_curve_label = f'近 {y} 年'
        horizons.append(dict(years=y, label=f'近 {y} 年', available=True, **row))

    if best_curve is None:
        row = simulate_window(
            assets, min_start, end_iso, need_curve=True,
            strategy_version=strategy_version, max_slots=max_slots, corr_cap=corr_cap,
            crypto_cap=crypto_cap, max_single_pos=max_single_pos, add2_min_er=add2_min_er, need_signal=True,
        )
        latest_signals = row.pop('current_signals', [])
        best_curve = row['curve']
        best_curve_label = f'全历史 ({avail_years:.1f}年)'
        horizons.insert(0, dict(years=round(avail_years, 2), label=best_curve_label, available=True, **row))

    return dict(
        title=title,
        symbols=[a['symbol'] for a in assets],
        min_start=min_start,
        end_date=end_iso,
        avail_years=round(avail_years, 2),
        horizons=horizons,
        curve_label=best_curve_label,
        curve=best_curve,
        current_signals=latest_signals,
    )


def run_backtest_query(raw_query: str, force_refresh: bool = False) -> dict:
    """主入口：自动同步当前生效策略版本（如 V3.7.2），返回各标的当前操作建议 + 近 1/2/3/5 年滚动回测对比。"""
    cfg = Config.from_env(reload_env=True)
    stag = cfg.strategy_version or 'V3.8.2'
    max_slots = cfg.max_slots
    crypto_cap = cfg.crypto_cap
    corr_cap = cfg.corr_cap
    max_single_pos = cfg.max_single_pos_ratio
    add2_min_er = cfg.add2_min_er

    tokens = parse_user_tokens(raw_query)
    if not tokens:
        raise ValueError('请输入至少一个股票或加密货币名称/代码（例如：英伟达 / 美光 / ZEC, 耐克）')

    fetched_map = {}
    errors = []
    with ThreadPoolExecutor(max_workers=min(4, len(tokens))) as pool:
        futs = {pool.submit(resolve_and_fetch, tk, force_refresh): tk for tk in tokens}
        for fut in as_completed(futs):
            tk = futs[fut]
            try:
                fetched_map[tk] = fut.result()
            except Exception as e:
                errors.append(str(e))
    if errors:
        raise ValueError('；'.join(errors))

    assets = []
    seen_sym = set()
    for tk in tokens:
        item = fetched_map[tk]
        if item['symbol'] in seen_sym:
            continue
        seen_sym.add(item['symbol'])
        assets.append(_prepare_asset(item))

    meta_list = [
        dict(
            query=a['query'],
            symbol=a['symbol'],
            name=a['name'],
            market=a['market'],
            currency=a['currency'],
            bars_count=len(a['bars']),
            start_date=a['dates'][0],
            end_date=a['dates'][-1],
            ready_date=a['first_ready'],
        )
        for a in assets
    ]

    singles = [
        _run_horizons(
            [a], f"{a['name']} ({a['symbol']})",
            strategy_version=stag, max_slots=max_slots, corr_cap=corr_cap, crypto_cap=0,
            add2_min_er=add2_min_er,
        )
        for a in assets
    ]
    combined = None
    if len(assets) >= 2:
        combo_title = ' + '.join(a['name'] for a in assets)
        combined = _run_horizons(
            assets, f'动态组合：{combo_title}',
            strategy_version=stag, max_slots=max_slots, corr_cap=corr_cap,
            crypto_cap=crypto_cap, max_single_pos=max_single_pos, add2_min_er=add2_min_er,
        )

    # 顶层当前操作建议：多标的时给出组合视角（含去重/槽位状态），单标的直接给出单标的建议
    if combined is not None:
        single_sig_map = {
            s['current_signals'][0]['symbol']: s['current_signals'][0]
            for s in singles if s.get('current_signals')
        }
        top_signals = []
        for sig in combined.get('current_signals', []):
            item = dict(sig)
            solo = single_sig_map.get(sig['symbol'])
            if solo and solo['action'] != sig['action']:
                item['solo_note'] = f"单独看该标的：{solo['action_cn']}"
            top_signals.append(item)
    else:
        top_signals = singles[0].get('current_signals', []) if singles else []

    latest_end = min(a['dates'][-1] for a in assets)
    corr_desc = f'ρ<{corr_cap:.2f} 去重' if (corr_cap is not None and corr_cap > 0) else '多周期协方差柔性控仓'
    ccap_desc = f' · 加密≤{crypto_cap}席' if (crypto_cap and crypto_cap > 0) else ''
    er_desc = f' + 二扩ER≥{add2_min_er:.2f}' if add2_min_er > 0 else ''
    v38_desc = (
        f' · 盈利扩仓(+2/+4ATR) + 单标≤{int(round(max_single_pos * 100))}% + 阶梯止损(6R/8R){er_desc}'
        if stag.upper().startswith('V3.8') else ' · 4×ATR锁定止损'
    )
    strat_desc = (
        f'{stag}（动态跨资产池 · 多周期协方差 20/60/120 · 最多持 {max_slots} 仓{ccap_desc} · {corr_desc}{v38_desc}）'
        if stag != 'V3.6'
        else 'V3.6（统一现金池 + 相对强度分配 + MA200 + 3×ATR入场 / 4×ATR锁定止损 + 40%波动上限）'
    )
    return dict(
        query=raw_query.strip(),
        strategy_tag=stag,
        max_slots=max_slots,
        crypto_cap=crypto_cap,
        corr_cap=corr_cap,
        add2_min_er=add2_min_er,
        strategy=strat_desc,
        fee_one_way=ONE_WAY_FEE,
        generated_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        as_of_date=latest_end,
        rolling_note=f'{stag} 动态滚动区间（截至最新收盘 {latest_end}，每日自动向前顺延）',
        horizons_order=list(HORIZON_YEARS),
        assets=meta_list,
        current_signals=top_signals,
        combined=combined,
        singles=singles,
    )


_CHECKUP_CACHE: dict[str, tuple[float, dict]] = {}
_CHECKUP_TTL = 900  # 15 分钟内存缓存，确保首页与持仓页秒开


def check_holdings_signals(queries: list[str], force_refresh: bool = False) -> dict:
    """为主仓持仓列表批量生成 V3.8 实时趋势体检信号（纯只读、单标的 1.5 年窗口，速度快）。"""
    cfg = Config.from_env(reload_env=True)
    stag = cfg.strategy_version or 'V3.8.2'
    cleaned = [q.strip() for q in queries if q and q.strip()]
    if not cleaned:
        return {'strategy_tag': stag, 'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'items': {}}

    cache_key = f'{stag}|{_today_bjt()}|' + '|'.join(cleaned)
    now_ts = time.time()
    if not force_refresh and cache_key in _CHECKUP_CACHE:
        ts, cached = _CHECKUP_CACHE[cache_key]
        if now_ts - ts < _CHECKUP_TTL:
            return cached

    def _one(q: str):
        try:
            item = resolve_and_fetch(q, force_refresh=force_refresh)
            asset = _prepare_asset(item)
            end_iso = asset['dates'][-1]
            start_dt = date.fromisoformat(end_iso) - timedelta(days=540)
            start_iso = max(asset['first_ready'], start_dt.isoformat())
            sim = simulate_window(
                [asset], start_iso, end_iso,
                need_curve=False, strategy_version=stag,
                max_slots=cfg.max_slots, corr_cap=cfg.corr_cap, crypto_cap=0,
                add2_min_er=cfg.add2_min_er,
                need_signal=True,
            )
            sigs = sim.get('current_signals') or []
            if not sigs:
                return q, {'ok': False, 'error': '无信号'}
            sig = dict(sigs[0])
            sig['ok'] = True
            sig['query'] = q
            sig['close'] = sig.get('latest_price')
            sig['as_of'] = sig.get('as_of_date', '')
            sig['ret_1y'] = sim.get('strat_return')
            sig['bh_1y'] = sim.get('bh_return')
            return q, sig
        except Exception as e:
            return q, {'ok': False, 'query': q, 'error': str(e)}

    out_items = {}
    with ThreadPoolExecutor(max_workers=min(6, len(cleaned))) as pool:
        for q, res in pool.map(_one, cleaned):
            out_items[q] = res

    result = {
        'strategy_tag': stag,
        'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'items': out_items,
    }
    _CHECKUP_CACHE[cache_key] = (now_ts, result)
    return result
