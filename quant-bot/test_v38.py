"""V3.8（方案二：盈利扩仓 A2 + 阶梯止损 F）单元测试。"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Config
from run_v36 import execute_live
from strategy_v36 import CoinState, PortfolioState
from strategy_v38 import decide_v38, paper_execute_v38, tiered_trail_k


class TestV38Engine(unittest.TestCase):
    def test_tiered_trail_k_thresholds(self):
        # 初始止损距 10（入场价 100，止损 90）：0~3R -> 4.0, 3~5R -> 3.5, >=5R -> 3.0
        self.assertEqual(tiered_trail_k(105.0, 100.0, 10.0), 4.0)
        self.assertEqual(tiered_trail_k(129.9, 100.0, 10.0), 4.0)
        self.assertEqual(tiered_trail_k(130.0, 100.0, 10.0), 3.5)
        self.assertEqual(tiered_trail_k(149.9, 100.0, 10.0), 3.5)
        self.assertEqual(tiered_trail_k(150.0, 100.0, 10.0), 3.0)
        self.assertEqual(tiered_trail_k(150.0, 100.0, 10.0, enabled=False), 4.0)

    def test_pyramid_adds_at_2atr_and_4atr_never_when_losing(self):
        syms = ['POPMARTBUSDT', 'BTCUSDT']
        cov = [[0.04, 0.0], [0.0, 0.04]]
        ranks = {'POPMARTBUSDT': 0.8, 'BTCUSDT': 0.5}
        # 入场价 100, entry_atr 5, init_stop_dist 15, target_budget 200
        st = PortfolioState(
            cash=400.0,
            coins={
                'POPMARTBUSDT': CoinState(
                    qty=2.0, stop=85.0, ref=100.0, entry_day='2026-01-01',
                    entry_price=100.0, entry_cost=200.0, entry_atr=5.0,
                    init_stop_dist=15.0, target_budget=200.0, adds_done=0,
                ),
                'BTCUSDT': CoinState(ref=100.0),
            },
        )
        # 1) 亏损时绝不加仓
        mkt_loss = {'POPMARTBUSDT': (95.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        _, sells, buys, _, _ = decide_v38(st, mkt_loss, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1)
        self.assertEqual(sells, [])
        self.assertEqual(buys, [])

        # 2) 上涨 +2ATR (110) 触发第 1 次扩仓 (+40% -> 80U)
        mkt_2atr = {'POPMARTBUSDT': (110.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        st1, sells1, buys1, views1, _ = decide_v38(st, mkt_2atr, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1)
        self.assertEqual(sells1, [])
        self.assertEqual(len(buys1), 1)
        self.assertEqual(buys1[0][0], 'POPMARTBUSDT')
        self.assertAlmostEqual(buys1[0][1], 80.0, places=3)
        self.assertTrue(buys1[0][4]['is_add'])
        self.assertEqual(buys1[0][4]['add_step'], 1)
        self.assertEqual(views1['POPMARTBUSDT'].action, 'ADD')

        # 撮合第 1 次扩仓后 adds_done=1，原始 entry_price/entry_atr 保持不变，止损不降
        fills1, _ = paper_execute_v38(st1, sells1, buys1, {'POPMARTBUSDT': 110.0, 'BTCUSDT': 80.0}, 0.0015, '2026-01-10')
        self.assertEqual(fills1[0]['side'], 'PAPER_ADD')
        self.assertEqual(st1.coins['POPMARTBUSDT'].adds_done, 1)
        self.assertEqual(st1.coins['POPMARTBUSDT'].entry_price, 100.0)
        self.assertGreaterEqual(st1.coins['POPMARTBUSDT'].stop, 85.0)

        # 3) 上涨 +4ATR (120) 触发第 2 次扩仓 (+25% -> 50U)
        mkt_4atr = {'POPMARTBUSDT': (120.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        st2, sells2, buys2, _, _ = decide_v38(st1, mkt_4atr, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1)
        self.assertEqual(len(buys2), 1)
        self.assertAlmostEqual(buys2[0][1], 50.0, places=3)
        self.assertEqual(buys2[0][4]['add_step'], 2)
        paper_execute_v38(st2, sells2, buys2, {'POPMARTBUSDT': 120.0, 'BTCUSDT': 80.0}, 0.0015, '2026-01-20')
        self.assertEqual(st2.coins['POPMARTBUSDT'].adds_done, 2)

        # 4) 已加满 2 次后继续上涨到 +6ATR (130) 不再加仓，且 5R 以上触发 3×ATR 阶梯止损
        mkt_6atr = {'POPMARTBUSDT': (180.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        st3, _, buys3, _, _ = decide_v38(st2, mkt_6atr, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1)
        self.assertEqual(buys3, [])
        # (180-100)/15 = 5.33R >= 5R -> 3×ATR 止损 = 180 - 3*5 = 165
        self.assertAlmostEqual(st3.coins['POPMARTBUSDT'].stop, 165.0, places=4)

    def test_execute_live_allows_pyramid_add_when_slots_and_crypto_cap_full(self):
        """已持仓 BTCUSDT 触发盈利扩仓 LIVE_ADD 时，即便总槽位与加密1席均已满也应放行，并严守止损只升不降。"""
        class DummyClient:
            def __init__(self):
                self.orders = []

            def get_free_balances(self):
                return {'USDT': 400.0}

            def get_symbol_filters(self, sym):
                return {'baseAsset': 'BTC', 'quoteAsset': 'USDT', 'stepSize': 0.0001, 'minQty': 0.0001, 'minNotional': 10.0}

            def get_price(self, sym):
                return 120.0

            def market_buy_usdt(self, sym, usdt_amount, client_order_id, test_only=False):
                self.orders.append((sym, usdt_amount, client_order_id))
                return {'executedQty': str(usdt_amount / 120.0), 'cummulativeQuoteQty': str(usdt_amount)}

        cfg = Config(symbols=('BTCUSDT', 'ETHUSDT'), max_slots=1, crypto_cap=1, max_single_order_usdt=160.0)
        st = PortfolioState(
            cash=300.0,
            coins={
                'BTCUSDT': CoinState(
                    qty=1.0, stop=105.0, ref=120.0, entry_day='2026-01-01',
                    entry_price=100.0, entry_cost=100.0, entry_atr=5.0,
                    init_stop_dist=15.0, target_budget=100.0, adds_done=0,
                ),
                'ETHUSDT': CoinState(ref=100.0),
            },
        )
        cli = DummyClient()
        buys = [
            ('BTCUSDT', 40.0, 0.15, 1.0, {'is_add': True, 'add_step': 1, 'atr': 5.0, 'target_budget': 100.0}),
            ('ETHUSDT', 100.0, 0.15, 1.0, {'is_add': False, 'add_step': 0, 'atr': 5.0, 'target_budget': 100.0}),
        ]
        fills, skips = execute_live(cli, st, [], buys, cfg, '2026-12-27')
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]['side'], 'LIVE_ADD')
        self.assertEqual(st.coins['BTCUSDT'].adds_done, 1)
        self.assertGreaterEqual(st.coins['BTCUSDT'].stop, 105.0)
        self.assertTrue(any(s == 'ETHUSDT' and r == 'slot_full_after_sell' for _, s, r in skips))


if __name__ == '__main__':
    unittest.main(verbosity=2)
