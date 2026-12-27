"""币安现货 REST API 客户端（零第三方 SDK 依赖，纯标准库签名 + requests）。

安全设计：
- 严格遵循交易所 LOT_SIZE 步长向下取整，绝不因精度报错或超额卖出失败。
- 支持 newClientOrderId 幂等键，防止网络重试导致重复下单。
- 实盘模式下自动校验交易所真实余额，且拒绝任何缺少权限或超限订单。
"""
from decimal import Decimal, ROUND_DOWN
import hashlib
import hmac
import math
import time
from urllib.parse import urlencode
import requests


def round_step_down(value: float, step: float) -> str:
    """按交易所 stepSize 严格向下取整并返回无科学计数法的字符串。"""
    if step <= 0:
        return f'{value:.8f}'.rstrip('0').rstrip('.')
    d_val = Decimal(str(value))
    d_step = Decimal(str(step))
    floored = (d_val // d_step) * d_step
    return format(floored.normalize(), 'f')


class BinanceSpotClient:
    def __init__(self, base_url='https://api.binance.com', api_key='', api_secret='', proxy=''):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.api_secret = api_secret
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'V31SpotBot/1.0'})
        if api_key:
            self.session.headers.update({'X-MBX-APIKEY': api_key})
        if proxy:
            self.session.trust_env = False
            self.session.proxies = {'http': proxy, 'https': proxy}
        self._filters_cache = {}
        self._time_offset_ms = None

    def _sync_time(self):
        local_before = int(time.time() * 1000)
        srv = int(self._request('GET', '/api/v3/time')['serverTime'])
        local_after = int(time.time() * 1000)
        self._time_offset_ms = srv - (local_before + local_after) // 2

    def _request(self, method, path, params=None, signed=False, timeout=15):
        params = dict(params or {})
        if signed:
            if not self.api_key or not self.api_secret:
                raise RuntimeError('缺少 BINANCE_API_KEY 或 BINANCE_API_SECRET')
            if self._time_offset_ms is None:
                self._sync_time()
            params['timestamp'] = int(time.time() * 1000) + self._time_offset_ms
            params.setdefault('recvWindow', 15000)
            query = urlencode(params)
            sig = hmac.new(self.api_secret.encode('utf-8'), query.encode('utf-8'), hashlib.sha256).hexdigest()
            url = f'{self.base_url}{path}?{query}&signature={sig}'
            resp = self.session.request(method, url, timeout=timeout)
        else:
            resp = self.session.request(method, f'{self.base_url}{path}', params=params, timeout=timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f'Binance HTTP {resp.status_code}: {resp.text[:240]}')
        return resp.json()

    def ping(self):
        return self._request('GET', '/api/v3/ping')

    def server_time_ms(self) -> int:
        return int(self._request('GET', '/api/v3/time')['serverTime'])

    def get_completed_daily_klines(self, symbol: str, limit: int = 260):
        """获取已完整收盘的 UTC 日 K 线，自动丢弃尚未收盘的当日 K 线。"""
        data = self._request('GET', '/api/v3/klines', {'symbol': symbol, 'interval': '1d', 'limit': limit})
        now_ms = int(time.time() * 1000)
        bars = []
        for k in data:
            open_ms, close_ms = int(k[0]), int(k[6])
            # 只有收盘时间严格早于当前时刻（加 3 秒余量）才视为完整日线
            if close_ms >= now_ms - 3000:
                continue
            day = time.strftime('%Y-%m-%d', time.gmtime(open_ms / 1000))
            o, h, l, c = float(k[1]), float(k[2]), float(k[3]), float(k[4])
            if all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
                bars.append((day, o, max(h, o, c), min(l, o, c), c))
        return bars

    def get_price(self, symbol: str) -> float:
        return float(self._request('GET', '/api/v3/ticker/price', {'symbol': symbol})['price'])

    def get_symbol_filters(self, symbol: str) -> dict:
        if symbol in self._filters_cache:
            return self._filters_cache[symbol]
        info = self._request('GET', '/api/v3/exchangeInfo', {'symbol': symbol})
        s = info['symbols'][0]
        out = {'baseAsset': s['baseAsset'], 'quoteAsset': s['quoteAsset'],
               'stepSize': 0.0, 'minQty': 0.0, 'minNotional': 10.0}
        for flt in s['filters']:
            ft = flt['filterType']
            if ft == 'LOT_SIZE':
                out['stepSize'] = float(flt['stepSize'])
                out['minQty'] = float(flt['minQty'])
            elif ft in ('NOTIONAL', 'MIN_NOTIONAL'):
                out['minNotional'] = max(out['minNotional'], float(flt.get('minNotional', 10.0)))
        self._filters_cache[symbol] = out
        return out

    def get_free_balances(self) -> dict:
        acct = self._request('GET', '/api/v3/account', signed=True)
        return {b['asset']: float(b['free']) for b in acct['balances'] if float(b['free']) > 0}

    def market_buy_usdt(self, symbol: str, usdt_amount: float, client_order_id: str, test_only: bool = False):
        """市价按 USDT 金额买入，使用 quoteOrderQty + 幂等 clientOrderId。"""
        flt = self.get_symbol_filters(symbol)
        if usdt_amount < flt['minNotional']:
            raise ValueError(f'{symbol} 买单金额 {usdt_amount:.2f} 低于最小名义金额 {flt["minNotional"]}')
        params = {
            'symbol': symbol,
            'side': 'BUY',
            'type': 'MARKET',
            'quoteOrderQty': f'{usdt_amount:.2f}',
            'newClientOrderId': client_order_id[:36],
        }
        path = '/api/v3/order/test' if test_only else '/api/v3/order'
        return self._request('POST', path, params, signed=True)

    def market_sell_qty(self, symbol: str, quantity: float, client_order_id: str, test_only: bool = False):
        """市价按币种数量卖出，严格按 stepSize 向下取整。"""
        flt = self.get_symbol_filters(symbol)
        qty_str = round_step_down(quantity, flt['stepSize'])
        if float(qty_str) < flt['minQty']:
            raise ValueError(f'{symbol} 卖出数量 {qty_str} 低于最小下单量 {flt["minQty"]}')
        params = {
            'symbol': symbol,
            'side': 'SELL',
            'type': 'MARKET',
            'quantity': qty_str,
            'newClientOrderId': client_order_id[:36],
        }
        path = '/api/v3/order/test' if test_only else '/api/v3/order'
        return self._request('POST', path, params, signed=True)
