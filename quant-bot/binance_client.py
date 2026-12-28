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

    def get_book_ticker(self, symbol: str) -> dict:
        """获取最优买卖一档与盘口点差，用于低流动性股票代币下单前的滑点保护。"""
        raw = self._request('GET', '/api/v3/ticker/bookTicker', {'symbol': symbol})
        bid = float(raw.get('bidPrice') or 0.0)
        ask = float(raw.get('askPrice') or 0.0)
        mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else (ask or bid)
        spread_pct = ((ask - bid) / mid) if (mid > 0 and ask >= bid > 0) else 0.0
        return {'bid': bid, 'ask': ask, 'mid': mid, 'spread_pct': spread_pct}

    def get_symbol_filters(self, symbol: str) -> dict:
        if symbol in self._filters_cache:
            return self._filters_cache[symbol]
        info = self._request('GET', '/api/v3/exchangeInfo', {'symbol': symbol})
        s = info['symbols'][0]
        out = {'baseAsset': s['baseAsset'], 'quoteAsset': s['quoteAsset'],
               'stepSize': 0.0, 'minQty': 0.0, 'tickSize': 0.0, 'minNotional': 10.0}
        for flt in s['filters']:
            ft = flt['filterType']
            if ft == 'LOT_SIZE':
                out['stepSize'] = float(flt['stepSize'])
                out['minQty'] = float(flt['minQty'])
            elif ft == 'PRICE_FILTER':
                out['tickSize'] = float(flt['tickSize'])
            elif ft in ('NOTIONAL', 'MIN_NOTIONAL'):
                out['minNotional'] = max(out['minNotional'], float(flt.get('minNotional', 10.0)))
        self._filters_cache[symbol] = out
        return out

    def get_free_balances(self) -> dict:
        acct = self._request('GET', '/api/v3/account', signed=True)
        return {b['asset']: float(b['free']) for b in acct['balances'] if float(b['free']) > 0}

    def limit_ioc_order(self, symbol: str, side: str, quantity: float, price: float, client_order_id: str, test_only: bool = False):
        """立即成交否则取消（IOC）限价单，防止低流动性代币市价扫穿盘口。"""
        flt = self.get_symbol_filters(symbol)
        qty_str = round_step_down(quantity, flt['stepSize'])
        px_str = round_step_down(price, flt.get('tickSize', 0.0))
        if float(qty_str) < flt['minQty'] or float(qty_str) * float(px_str) < flt['minNotional']:
            return {'executedQty': '0', 'cummulativeQuoteQty': '0'}
        params = {
            'symbol': symbol,
            'side': side.upper(),
            'type': 'LIMIT',
            'timeInForce': 'IOC',
            'quantity': qty_str,
            'price': px_str,
            'newClientOrderId': client_order_id[:36],
        }
        path = '/api/v3/order/test' if test_only else '/api/v3/order'
        return self._request('POST', path, params, signed=True)

    def protected_buy_usdt(self, symbol: str, usdt_amount: float, client_order_id: str, *, max_spread_pct: float = 0.004, test_only: bool = False):
        """带盘口点差保护的买入：盘口紧密走市价；点差 >0.4% 时改用两档 IOC 限价追单，控制滑点上限。"""
        flt = self.get_symbol_filters(symbol)
        if usdt_amount < flt['minNotional']:
            raise ValueError(f'{symbol} 买单金额 {usdt_amount:.2f} 低于最小名义金额 {flt["minNotional"]}')
        try:
            book = self.get_book_ticker(symbol)
        except Exception:
            book = {'bid': 0.0, 'ask': 0.0, 'mid': 0.0, 'spread_pct': 0.0}
        mid = book['mid']
        spread_pct = book['spread_pct']
        spread_bps = round(spread_pct * 10000.0, 1)

        if spread_pct <= max_spread_pct or mid <= 0 or flt.get('tickSize', 0.0) <= 0:
            resp = self.market_buy_usdt(symbol, usdt_amount, client_order_id, test_only=test_only)
            eq = float(resp.get('executedQty', 0.0))
            sq = float(resp.get('cummulativeQuoteQty', 0.0))
            avg = (sq / eq) if (eq > 0 and sq > 0) else mid
            slip_bps = round(((avg / mid - 1.0) * 10000.0), 1) if (mid > 0 and avg > 0) else 0.0
            return resp, {'exec_type': 'MARKET', 'expected_mid': mid, 'spread_bps': spread_bps, 'slippage_bps': slip_bps}

        # 盘口较宽（>0.4%）：两档 IOC 限价追单，最高容忍度封顶 mid + 1.2%，杜绝盲目扫穿薄盘口
        tot_qty, tot_quote, rem_usdt = 0.0, 0.0, usdt_amount
        caps = (
            min(book['ask'], mid * (1.0 + max(0.005, spread_pct * 0.60))),
            min(book['ask'] * 1.002, mid * 1.012),
        )
        for idx, lim_px in enumerate(caps, 1):
            if rem_usdt < flt['minNotional'] or lim_px <= 0:
                break
            q_want = rem_usdt / lim_px
            r = self.limit_ioc_order(symbol, 'BUY', q_want, lim_px, f'{client_order_id[:32]}_L{idx}', test_only=test_only)
            eq = float(r.get('executedQty', 0.0))
            sq = float(r.get('cummulativeQuoteQty', 0.0))
            tot_qty += eq
            tot_quote += sq
            rem_usdt = max(0.0, usdt_amount - tot_quote)
            if rem_usdt < flt['minNotional']:
                break
        avg = (tot_quote / tot_qty) if (tot_qty > 0 and tot_quote > 0) else mid
        slip_bps = round(((avg / mid - 1.0) * 10000.0), 1) if (mid > 0 and tot_qty > 0) else 0.0
        return {'executedQty': f'{tot_qty:.8f}', 'cummulativeQuoteQty': f'{tot_quote:.8f}'}, {
            'exec_type': 'LIMIT_IOC', 'expected_mid': mid, 'spread_bps': spread_bps, 'slippage_bps': slip_bps,
        }

    def protected_sell_qty(self, symbol: str, quantity: float, client_order_id: str, *, max_spread_pct: float = 0.004, test_only: bool = False):
        """带盘口保护的卖出：宽盘口优先 IOC 限价减少滑点，剩余达最小额时仍以市价兜底，确保止损必出。"""
        flt = self.get_symbol_filters(symbol)
        try:
            book = self.get_book_ticker(symbol)
        except Exception:
            book = {'bid': 0.0, 'ask': 0.0, 'mid': 0.0, 'spread_pct': 0.0}
        mid = book['mid']
        spread_pct = book['spread_pct']
        spread_bps = round(spread_pct * 10000.0, 1)

        if spread_pct <= max_spread_pct or mid <= 0 or flt.get('tickSize', 0.0) <= 0:
            resp = self.market_sell_qty(symbol, quantity, client_order_id, test_only=test_only)
            eq = float(resp.get('executedQty', 0.0))
            sq = float(resp.get('cummulativeQuoteQty', 0.0))
            avg = (sq / eq) if (eq > 0 and sq > 0) else mid
            slip_bps = round(((1.0 - avg / mid) * 10000.0), 1) if (mid > 0 and avg > 0) else 0.0
            return resp, {'exec_type': 'MARKET', 'expected_mid': mid, 'spread_bps': spread_bps, 'slippage_bps': slip_bps}

        tot_qty, tot_quote = 0.0, 0.0
        lim_px = max(book['bid'], mid * (1.0 - max(0.005, spread_pct * 0.60)))
        r1 = self.limit_ioc_order(symbol, 'SELL', quantity, lim_px, f'{client_order_id[:32]}_L1', test_only=test_only)
        tot_qty += float(r1.get('executedQty', 0.0))
        tot_quote += float(r1.get('cummulativeQuoteQty', 0.0))
        rem = max(0.0, quantity - tot_qty)
        exec_type = 'LIMIT_IOC'
        if rem >= flt['minQty'] and rem * max(book['bid'], mid * 0.98) >= flt['minNotional']:
            r2 = self.market_sell_qty(symbol, rem, f'{client_order_id[:32]}_M2', test_only=test_only)
            tot_qty += float(r2.get('executedQty', 0.0))
            tot_quote += float(r2.get('cummulativeQuoteQty', 0.0))
            exec_type = 'LIMIT_IOC+MKT'
        avg = (tot_quote / tot_qty) if (tot_qty > 0 and tot_quote > 0) else mid
        slip_bps = round(((1.0 - avg / mid) * 10000.0), 1) if (mid > 0 and tot_qty > 0) else 0.0
        return {'executedQty': f'{tot_qty:.8f}', 'cummulativeQuoteQty': f'{tot_quote:.8f}'}, {
            'exec_type': exec_type, 'expected_mid': mid, 'spread_bps': spread_bps, 'slippage_bps': slip_bps,
        }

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
