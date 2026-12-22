"""Zero-data-dependency smoke tests for V3.7.2 quant engine & safety locks."""
from datetime import date, timedelta
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from binance_client import round_step_down
from config import Config
from strategy_v31 import SleeveState, evaluate_sleeve
from strategy_v36 import CoinState, PortfolioState, decide, paper_execute, strength_at
from strategy_v37 import decide_v37, multi_cov_at


class TestSmoke(unittest.TestCase):
    def test_live_safety_lock(self):
        cfg_bad = Config(live_trading=True, live_confirm='WRONG', api_key='demo', api_secret='demo')
        self.assertFalse(cfg_bad.is_live_armed)
        cfg_nokey = Config(live_trading=True, live_confirm='I_UNDERSTAND_REAL_MONEY')
        self.assertFalse(cfg_nokey.is_live_armed)
        cfg_ok = Config(live_trading=True, live_confirm='I_UNDERSTAND_REAL_MONEY', api_key='demo', api_secret='demo')
        self.assertTrue(cfg_ok.is_live_armed)

    def test_step_rounding(self):
        self.assertEqual(round_step_down(1.2349, 0.001), '1.234')
        self.assertEqual(round_step_down(0.0004, 0.001), '0')

    def test_stop_never_moves_down(self):
        d0 = date(2026, 1, 1)
        bars = [((d0 + timedelta(days=i)).isoformat(), 100.0, 108.0, 92.0, 98.0) for i in range(210)]
        st = SleeveState(
            symbol='BTCUSDT', cash_usdt=0.0, qty=1.0,
            ref_price=100.0, locked_stop=92.0, last_processed_day=bars[-2][0],
        )
        sig = evaluate_sleeve(st, bars, Config())
        self.assertEqual(sig.action, 'HOLD')
        self.assertGreaterEqual(sig.locked_stop, 92.0)

    def test_v36_strength_and_entry(self):
        d0 = date(2026, 1, 1)
        days = [(d0 + timedelta(days=i)).isoformat() for i in range(200)]
        closes = {
            'A': {d: 100.0 + i for i, d in enumerate(days)},
            'B': {d: 100.0 for d in days},
        }
        day = days[-1]
        ranks = strength_at(closes, day)
        self.assertGreater(ranks['A'], ranks['B'])

        st = PortfolioState(cash=1000.0, coins={'A': CoinState(ref=100.0), 'B': CoinState(ref=100.0)})
        mkt = {'A': (120.0, 105.0, 5.0), 'B': (95.0, 100.0, 5.0)}
        cov = [[0.04, 0.0], [0.0, 0.04]]
        st, sells, buys, _, _ = decide(st, mkt, ranks, cov, ['A', 'B'], fee=0.0015)
        self.assertEqual(sells, [])
        self.assertEqual([b[0] for b in buys], ['A'])
        fills, _ = paper_execute(st, sells, buys, {'A': 120.0, 'B': 95.0}, 0.0015, day)
        self.assertEqual(len(fills), 1)
        self.assertGreater(st.coins['A'].qty, 0.0)

    def test_v371_plan_c_slots_and_multi_cov(self):
        d0 = date(2026, 1, 1)
        days = [(d0 + timedelta(days=i)).isoformat() for i in range(130)]
        series = {
            s: [(d, 100.0 * (1.0 + 0.01 * (((i + idx) % 5) - 2))) for i, d in enumerate(days)]
            for idx, s in enumerate(['A', 'B', 'C', 'D', 'E', 'F'])
        }
        cov = multi_cov_at(series, days[-1])
        self.assertEqual(len(cov), 6)
        syms = ['A', 'B', 'C', 'D', 'E', 'F']
        st = PortfolioState(cash=10000.0, coins={s: CoinState(ref=100.0) for s in syms})
        mkt = {s: (120.0, 105.0, 4.0) for s in syms}
        ranks = {'A': 0.9, 'B': 0.8, 'C': 0.7, 'D': 0.6, 'E': 0.5, 'F': 0.4}
        _, sells, buys, views, _ = decide_v37(st, mkt, ranks, cov, syms, fee=0.0015, max_slots=4, corr_cap=0.0, crypto_cap=0)
        self.assertEqual(sells, [])
        self.assertEqual([b[0] for b in buys], ['A', 'B', 'C', 'D'])
        self.assertEqual(views['E'].action, 'SKIP')

    def test_v372_crypto_cap_1(self):
        syms = ['POPMARTBUSDT', 'XIAOMIBUSDT', 'SOXLBUSDT', 'BTCUSDT', 'ETHUSDT', 'ZECUSDT']
        st = PortfolioState(cash=10000.0, coins={s: CoinState(ref=100.0) for s in syms})
        mkt = {s: (120.0, 105.0, 4.0) for s in syms}
        cov = [[0.04 if i == j else 0.0 for j in range(6)] for i in range(6)]
        ranks = {'ZECUSDT': 0.95, 'BTCUSDT': 0.90, 'ETHUSDT': 0.85, 'POPMARTBUSDT': 0.70, 'XIAOMIBUSDT': 0.65, 'SOXLBUSDT': 0.60}
        _, sells, buys, views, _ = decide_v37(st, mkt, ranks, cov, syms, fee=0.0015, max_slots=4, corr_cap=0.0, crypto_cap=1)
        self.assertEqual(sells, [])
        self.assertEqual([b[0] for b in buys], ['ZECUSDT', 'POPMARTBUSDT', 'XIAOMIBUSDT', 'SOXLBUSDT'])
        self.assertEqual(views['BTCUSDT'].action, 'SKIP')
        self.assertEqual(views['ETHUSDT'].action, 'SKIP')


if __name__ == '__main__':
    unittest.main(verbosity=2)
