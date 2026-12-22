"""Gate.io 现货 API v4 精简客户端（纯现货只读行情与下单，与 BinanceSpotClient 同接口）。

安全边界：
- 仅调用 `/api/v4/spot/*` 公共行情、现货余额与现货市价单接口；
- 绝不接触合约（futures）、杠杆借币（margin）、划转（wallet/transfers）或提币（withdrawals）；
- 自动兼容 `BTC_USDT` 与 `BTCUSDT` 两种符号写法，内部统一规范为 Gate v4 的 `BASE_QUOTE` 格式。
"""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode
import requests


def normalize_gate_pair(symbol: str) -> str:
    """将 BTCUSDT / BTC_USDT / sol_usdt 统一规范为 Gate 现货格式（如 BTC_USDT）。"""
    s = symbol.strip().upper().replace('-', '_').replace('/', '_')
    if '_' in s:
        return s
    for quote in ('USDT', 'USDC', 'USD', 'BTC', 'ETH'):
        if s.endswith(quote) and len(s) > len(quote):
            return f'{s[:-len(quote)]}_{quote}'
    return s


def round_precision_down(value: float, precision: int) -> str:
    """按小数位向下截断（绝不向上进位导致余额不足）。"""
    if precision <= 0:
        q = Decimal('1')
    else:
        q = Decimal('1.' + '0' * precision)
    d = Decimal(str(value)).quantize(q, rounding=ROUND_DOWN)
    txt = format(d, 'f')
    if '.' in txt:
        txt = txt.rstrip('0').rstrip('.')
    return txt or '0'


class GateSpotClient:
    """与 BinanceSpotClient 对齐的 Gate.io Spot API v4 适配器。"""

    def __init__(
        self,
        base_url: str = 'https://api.gateio.ws',
        api_key: str = '',
        api_secret: str = '',
        https_proxy: str = '',
        account: str = 'spot',
    ):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.api_secret = api_secret
        self.https_proxy = https_proxy
        self.account = (account or 'auto').strip().lower()
        self._resolved_account = None if self.account == 'auto' else self.account
        self.session = requests.Session()
        self.session.headers.update({
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'User-Agent': 'V371-GateSpotBot/1.0',
        })
        if https_proxy:
            self.session.proxies = {'http': https_proxy, 'https': https_proxy}
        self._pair_cache = {}

    def _sign_headers(self, method: str, path: str, query_str: str = '', body_str: str = '') -> dict:
        ts = str(int(time.time()))
        body_hash = hashlib.sha512(body_str.encode('utf-8')).hexdigest()
        sign_str = f'{method.upper()}\n{path}\n{query_str}\n{body_hash}\n{ts}'
        sig = hmac.new(self.api_secret.encode('utf-8'), sign_str.encode('utf-8'), hashlib.sha512).hexdigest()
        return {
            'KEY': self.api_key,
            'Timestamp': ts,
            'SIGN': sig,
        }

    def _request(self, method: str, path: str, params=None, body=None, signed: bool = False, timeout: int = 15):
        full_path = path if path.startswith('/api/v4') else '/api/v4' + path
        query_str = urlencode(params) if params else ''
        body_str = json.dumps(body, separators=(',', ':')) if body is not None else ''
        headers = {}
        if signed:
            if not self.api_key or not self.api_secret:
                raise RuntimeError('Gate.io 签名接口缺少 GATE_API_KEY 或 GATE_API_SECRET')
            headers.update(self._sign_headers(method, full_path, query_str, body_str))
        url = f'{self.base_url}{full_path}' + (f'?{query_str}' if query_str else '')
        resp = self.session.request(
            method.upper(),
            url,
            data=body_str if body is not None else None,
            headers=headers,
            timeout=timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f'Gate HTTP {resp.status_code}: {resp.text[:260]}')
        return resp.json() if resp.text else {}

    # ----- 公共行情 -----
    def ping(self):
        return self._request('GET', '/spot/time')

    def server_time_ms(self) -> int:
        return int(self._request('GET', '/spot/time')['server_time'])

    def get_price(self, symbol: str) -> float:
        pair = normalize_gate_pair(symbol)
        rows = self._request('GET', '/spot/tickers', params={'currency_pair': pair})
        if not rows:
            raise RuntimeError(f'Gate 未返回 {pair} 现价')
        return float(rows[0]['last'])

    def get_completed_daily_klines(self, symbol: str, limit: int = 280):
        """返回已完成 UTC 日线 [(YYYY-MM-DD, open, high, low, close), ...]，自动丢弃未收盘当日。"""
        pair = normalize_gate_pair(symbol)
        raw = self._request(
            'GET',
            '/spot/candlesticks',
            params={'currency_pair': pair, 'interval': '1d', 'limit': min(limit + 2, 1000)},
        )
        today_utc = datetime.now(timezone.utc).date().isoformat()
        rows = []
        for k in raw:
            # Gate v4: [0]=ts_sec, [1]=quote_vol, [2]=close, [3]=high, [4]=low, [5]=open, [6]=base_vol, [7]=is_closed
            ts = int(float(k[0]))
            day = datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
            is_closed = (str(k[7]).lower() == 'true') if len(k) > 7 else (day < today_utc)
            if not is_closed or day >= today_utc:
                continue
            c, h, l, o = float(k[2]), float(k[3]), float(k[4]), float(k[5])
            rows.append((day, o, max(h, o, c), min(l, o, c), c))
        rows.sort(key=lambda x: x[0])
        return rows[-limit:]

    def get_symbol_filters(self, symbol: str) -> dict:
        pair = normalize_gate_pair(symbol)
        if pair not in self._pair_cache:
            info = self._request('GET', f'/spot/currency_pairs/{pair}')
            if info.get('trade_status') != 'tradable':
                raise RuntimeError(f'Gate 交易对 {pair} 当前不可交易（status={info.get("trade_status")}）')
            amt_prec = int(info.get('amount_precision', 4))
            px_prec = int(info.get('precision', 2))
            step = 10.0 ** (-amt_prec) if amt_prec > 0 else 1.0
            min_quote = float(info.get('min_quote_amount') or 3.0)
            min_base = float(info.get('min_base_amount') or 0.0)
            self._pair_cache[pair] = {
                'pair': pair,
                'baseAsset': info['base'],
                'quoteAsset': info['quote'],
                'stepSize': step,
                'amountPrecision': amt_prec,
                'pricePrecision': px_prec,
                'minQty': min_base,
                'minNotional': max(min_quote, 3.0),
                'tradeStatus': info.get('trade_status', ''),
            }
        return self._pair_cache[pair]

    # ----- 账户与纯现货下单 -----
    def get_free_balances(self) -> dict:
        rows = self._request('GET', '/spot/accounts', signed=True)
        out = {}
        for r in rows:
            avail = float(r.get('available', 0.0))
            if avail > 0:
                out[r['currency'].upper()] = avail
        return out

    def _safe_text(self, client_order_id: str) -> str:
        """Gate v4 要求自定义订单号必须以 t- 开头且不超过 28 字节（仅字母数字_-）。"""
        cleaned = ''.join(ch if (ch.isalnum() or ch in ('-', '_')) else '_' for ch in (client_order_id or 'bot'))
        if not cleaned.startswith('t-'):
            cleaned = 't-' + cleaned
        return cleaned[:28]

    def _verify_market_readiness(self, pair: str, usdt_amount: float):
        """只读校验下单前条件（交易对可交易、最小额满足、盘口存在买卖深度），绝不发真实订单。"""
        flt = self.get_symbol_filters(pair)
        if usdt_amount < flt['minNotional']:
            raise RuntimeError(f'{pair} 测试金额 {usdt_amount} < 最小下单额 {flt["minNotional"]}')
        book = self._request('GET', '/spot/order_book', params={'currency_pair': pair, 'limit': 5})
        if not book.get('asks') or not book.get('bids'):
            raise RuntimeError(f'{pair} 盘口深度为空，暂不适合市价成交')
        return {'status': 'dry_run_ok', 'pair': pair, 'minNotional': flt['minNotional']}

    def resolve_account_mode(self) -> str:
        """自动探测 Gate 账户属于经典现货（spot）还是统一账户（unified），避免手动猜测。"""
        if self._resolved_account:
            return self._resolved_account
        if self.api_key and self.api_secret:
            try:
                info = self._request('GET', '/unified/unified_mode', signed=True)
                mode = str(info.get('mode', '')).lower()
                if mode and mode != 'classic':
                    self._resolved_account = 'unified'
                    return self._resolved_account
            except Exception:
                pass
        self._resolved_account = 'spot'
        return self._resolved_account

    def market_buy_usdt(self, symbol: str, usdt_amount: float, client_order_id: str, test_only: bool = True):
        pair = normalize_gate_pair(symbol)
        if test_only:
            return self._verify_market_readiness(pair, usdt_amount)
        body = {
            'currency_pair': pair,
            'type': 'market',
            'account': self.resolve_account_mode(),
            'side': 'buy',
            'amount': f'{usdt_amount:.2f}',  # Gate v4 市价买单 amount 为计价币 USDT 金额
            'time_in_force': 'ioc',
            'text': self._safe_text(client_order_id),
        }
        resp = self._request('POST', '/spot/orders', body=body, signed=True)
        # 统一返回字段以复用 run_v36.execute_live
        return {
            **resp,
            'executedQty': resp.get('filled_amount', '0'),
            'cummulativeQuoteQty': resp.get('filled_total', str(usdt_amount)),
        }

    def market_sell_qty(self, symbol: str, qty: float, client_order_id: str, test_only: bool = True):
        pair = normalize_gate_pair(symbol)
        flt = self.get_symbol_filters(pair)
        qty_str = round_precision_down(qty, flt['amountPrecision'])
        if float(qty_str) <= 0:
            raise ValueError(f'{pair} 卖出数量 {qty} 向下取整后为 0')
        if test_only:
            return {'status': 'dry_run_ok', 'pair': pair, 'qty': qty_str}
        body = {
            'currency_pair': pair,
            'type': 'market',
            'account': self.resolve_account_mode(),
            'side': 'sell',
            'amount': qty_str,  # Gate v4 市价卖单 amount 为基础币数量
            'time_in_force': 'ioc',
            'text': self._safe_text(client_order_id),
        }
        resp = self._request('POST', '/spot/orders', body=body, signed=True)
        return {
            **resp,
            'executedQty': resp.get('filled_amount', qty_str),
            'cummulativeQuoteQty': resp.get('filled_total', '0'),
        }
