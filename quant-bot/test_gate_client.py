"""Gate.io API v4 客户端单元测试与公开行情集成测试（纯只读，绝不下单）。"""
import hashlib
import hmac
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from backtest_lab import run_backtest_query
from config import Config
from gate_client import GateSpotClient, normalize_gate_pair, round_precision_down
from market_data import get_daily_bars_and_spot, resolve_backfill_yahoo


class TestGateClient(unittest.TestCase):
    def test_pair_normalization_and_rounding(self):
        self.assertEqual(normalize_gate_pair('BTCUSDT'), 'BTC_USDT')
        self.assertEqual(normalize_gate_pair('slvon_usdt'), 'SLVON_USDT')
        self.assertEqual(normalize_gate_pair('SOXLG-USDT'), 'SOXLG_USDT')
        self.assertEqual(round_precision_down(1.2399, 2), '1.23')
        self.assertEqual(round_precision_down(10.9, 0), '10')

    def test_hmac_sha512_signature(self):
        cli = GateSpotClient(api_key='demo_key', api_secret='demo_secret')
        hdr = cli._sign_headers('POST', '/api/v4/spot/orders', '', '{"a":1}')
        self.assertEqual(hdr['KEY'], 'demo_key')
        ts = hdr['Timestamp']
        expected_body_hash = hashlib.sha512(b'{"a":1}').hexdigest()
        expected_str = f'POST\n/api/v4/spot/orders\n\n{expected_body_hash}\n{ts}'
        expected_sig = hmac.new(b'demo_secret', expected_str.encode(), hashlib.sha512).hexdigest()
        self.assertEqual(hdr['SIGN'], expected_sig)

    def test_gate_live_arming_safety_lock(self):
        c1 = Config(exchange='gate', live_trading=True, live_confirm='I_UNDERSTAND_REAL_MONEY', api_key='bn', api_secret='bn')
        self.assertFalse(c1.is_live_armed)  # Gate 模式不能用币安密钥解锁
        c2 = Config(exchange='gate', live_trading=True, live_confirm='I_UNDERSTAND_REAL_MONEY', gate_api_key='gk', gate_api_secret='gs')
        self.assertTrue(c2.is_live_armed)

    def test_gate_backfill_symbol_resolution(self):
        self.assertEqual(resolve_backfill_yahoo('SLVON_USDT'), 'SLV')
        self.assertEqual(resolve_backfill_yahoo('TLTON_USDT'), 'TLT')
        self.assertEqual(resolve_backfill_yahoo('SOXLG_USDT'), 'SOXL')
        self.assertEqual(resolve_backfill_yahoo('KORUG_USDT'), 'KORU')
        self.assertEqual(resolve_backfill_yahoo('SKHYON_USDT'), '000660.KS')
        self.assertEqual(resolve_backfill_yahoo('GLDX_USDT'), 'GLD')
        # 原生加密币不得被误剥离
        self.assertIsNone(resolve_backfill_yahoo('AVAX_USDT'))
        self.assertIsNone(resolve_backfill_yahoo('PAXG_USDT'))
        self.assertIsNone(resolve_backfill_yahoo('TON_USDT'))
        self.assertIsNone(resolve_backfill_yahoo('BNB_USDT'))

    def test_live_gate_public_market_and_backfill(self):
        cli = GateSpotClient()
        st_ms = cli.server_time_ms()
        self.assertGreater(st_ms, 1_700_000_000_000)

        for sym in ('BTC_USDT', 'SLVON_USDT', 'SOXLG_USDT'):
            bars, spot, src = get_daily_bars_and_spot(cli, sym, allow_fallback=False)
            self.assertGreaterEqual(len(bars), 205)
            self.assertGreater(spot, 0.0)
            dry = cli.market_buy_usdt(sym, 20.0, f'V371_TEST_{sym}', test_only=True)
            self.assertEqual(dry['status'], 'dry_run_ok')
            print(f'  [Gate 实测OK] {sym:12s} 现价 {spot:>10.2f} | 日K {len(bars)} 根 (源: {src}) | 最小下单额 ${dry["minNotional"]}')

    def test_backtest_lab_gate_symbols(self):
        res = run_backtest_query('SLVON_USDT, SOXLG_USDT, AVAX_USDT')
        syms = [a['symbol'] for a in res['assets']]
        self.assertEqual(syms, ['SLV', 'SOXL', 'AVAX-USD'])
        self.assertEqual(len(res['current_signals']), 3)
        print('  [Gate 回测实验室识别OK]', [(s['symbol'], s['action_cn']) for s in res['current_signals']])


if __name__ == '__main__':
    unittest.main(verbosity=2)
