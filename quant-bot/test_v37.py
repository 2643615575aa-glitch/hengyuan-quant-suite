"""V3.7 动态跨资产引擎单元测试：验证多周期协方差、ρ<0.65 相关性去重、最多持 4 仓与止损锁定。"""
from datetime import date, timedelta
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from strategy_v37 import CoinState, PortfolioState, decide_v37, multi_cov_at


class TestV37Engine(unittest.TestCase):
    def test_multi_cov_symmetric_and_positive(self):
        d0 = date(2026, 1, 1)
        days = [(d0 + timedelta(days=i)).isoformat() for i in range(130)]
        series = {
            'A': [(d, 100.0 * (1.0 + 0.01 * ((i % 5) - 2))) for i, d in enumerate(days)],
            'B': [(d, 50.0 * (1.0 + 0.01 * ((i % 5) - 2))) for i, d in enumerate(days)],
            'C': [(d, 80.0 * (1.0 + 0.01 * (((i + 2) % 7) - 3))) for i, d in enumerate(days)],
        }
        cov = multi_cov_at(series, days[-1])
        self.assertAlmostEqual(cov[0][1], cov[1][0], places=10)
        self.assertGreater(cov[0][0], 0.0)

    def test_corr_dedup_blocks_eth_keeps_gold(self):
        """BTC 与 ETH 相关性 0.90(>0.65)，应入选动量更高的 BTC 并去重跳过 ETH，同时放行低相关的 PAXG。"""
        syms = ['BTCUSDT', 'ETHUSDT', 'PAXGUSDT']
        st = PortfolioState(cash=1000.0, coins={s: CoinState(ref=100.0) for s in syms})
        mkt = {s: (120.0, 105.0, 4.0) for s in syms}
        ranks = {'BTCUSDT': 0.9, 'ETHUSDT': 0.7, 'PAXGUSDT': 0.4}
        # var=0.04 => sd=0.2; cov(BTC,ETH)=0.036 => corr=0.90; cov(*,PAXG)=0.002 => corr=0.05
        cov = [
            [0.04, 0.036, 0.002],
            [0.036, 0.04, 0.002],
            [0.002, 0.002, 0.04],
        ]
        _, sells, buys, views, _ = decide_v37(st, mkt, ranks, cov, syms, 0.0015, max_slots=4, corr_cap=0.65)
        self.assertEqual(sells, [])
        self.assertEqual([b[0] for b in buys], ['BTCUSDT', 'PAXGUSDT'])
        self.assertEqual(views['ETHUSDT'].action, 'SKIP')
        self.assertIn('相关性去重', views['ETHUSDT'].reason)

    def test_plan_c_corr_cap_disabled_allows_strong_peers_under_vol_cap(self):
        """方案 C（corr_cap=0）：关闭硬去重，强动量标的均可入场，由多周期协方差 40% 波动上限柔性控仓。"""
        syms = ['BTCUSDT', 'ETHUSDT', 'PAXGUSDT']
        st = PortfolioState(cash=1000.0, coins={s: CoinState(ref=100.0) for s in syms})
        mkt = {s: (120.0, 105.0, 4.0) for s in syms}
        ranks = {'BTCUSDT': 0.9, 'ETHUSDT': 0.7, 'PAXGUSDT': 0.4}
        cov = [
            [0.04, 0.036, 0.002],
            [0.036, 0.04, 0.002],
            [0.002, 0.002, 0.04],
        ]
        _, sells, buys, views, _ = decide_v37(st, mkt, ranks, cov, syms, 0.0015, max_slots=4, corr_cap=0.0)
        self.assertEqual(sells, [])
        self.assertEqual([b[0] for b in buys], ['BTCUSDT', 'ETHUSDT', 'PAXGUSDT'])
        self.assertEqual(views['ETHUSDT'].action, 'BUY')

    def test_v372_crypto_cap_1_keeps_top_crypto_and_all_stocks(self):
        """V3.7.2（crypto_cap=1）：4 股 + 3 币同时触发买点，最多持 4 仓且加密组最多只买动量最强的 1 个币。"""
        syms = ['POPMARTBUSDT', 'XIAOMIBUSDT', 'SOXLBUSDT', 'BTCUSDT', 'ETHUSDT', 'ZECUSDT']
        st = PortfolioState(cash=10000.0, coins={s: CoinState(ref=100.0) for s in syms})
        mkt = {s: (120.0, 105.0, 4.0) for s in syms}
        ranks = {'ZECUSDT': 0.95, 'BTCUSDT': 0.85, 'ETHUSDT': 0.75, 'POPMARTBUSDT': 0.60, 'XIAOMIBUSDT': 0.50, 'SOXLBUSDT': 0.40}
        cov = [[0.01 if i == j else 0.0 for j in range(6)] for i in range(6)]
        _, sells, buys, views, _ = decide_v37(st, mkt, ranks, cov, syms, 0.0015, max_slots=4, corr_cap=0.0, crypto_cap=1)
        self.assertEqual(sells, [])
        bought = [b[0] for b in buys]
        self.assertEqual(bought, ['ZECUSDT', 'POPMARTBUSDT', 'XIAOMIBUSDT', 'SOXLBUSDT'])
        self.assertEqual(views['BTCUSDT'].action, 'SKIP')
        self.assertIn('加密席位已满', views['BTCUSDT'].reason)
        self.assertEqual(views['ETHUSDT'].action, 'SKIP')

    def test_max_slots_cap_4(self):
        """6 个互不相关标的同日触发买点，最多只买入动量排前 4 的标的。"""
        syms = ['A', 'B', 'C', 'D', 'E', 'F']
        st = PortfolioState(cash=10000.0, coins={s: CoinState(ref=100.0) for s in syms})
        mkt = {s: (120.0, 105.0, 4.0) for s in syms}
        ranks = {'A': 0.9, 'B': 0.8, 'C': 0.7, 'D': 0.6, 'E': 0.5, 'F': 0.4}
        cov = [[0.01 if i == j else 0.0 for j in range(6)] for i in range(6)]
        _, _, buys, views, _ = decide_v37(st, mkt, ranks, cov, syms, 0.0015, max_slots=4, corr_cap=0.65)
        self.assertEqual([b[0] for b in buys], ['A', 'B', 'C', 'D'])
        self.assertEqual(views['E'].action, 'SKIP')
        self.assertIn('槽位已满', views['E'].reason)

    def test_existing_holdings_never_churned_and_stop_locked(self):
        """已持仓标的即便动量垫底也不会被强卖，且止损线只升不降。"""
        syms = ['BTCUSDT', 'PAXGUSDT']
        st = PortfolioState(
            cash=500.0,
            coins={
                'BTCUSDT': CoinState(qty=1.0, stop=110.0, ref=120.0, entry_price=105.0, entry_cost=105.0),
                'PAXGUSDT': CoinState(ref=100.0),
            },
        )
        mkt = {'BTCUSDT': (115.0, 100.0, 10.0), 'PAXGUSDT': (95.0, 100.0, 3.0)}
        ranks = {'BTCUSDT': 0.1, 'PAXGUSDT': 0.9}
        cov = [[0.04, 0.0], [0.0, 0.04]]
        new_st, sells, buys, views, _ = decide_v37(st, mkt, ranks, cov, syms, 0.0015, max_slots=4, corr_cap=0.65)
        self.assertEqual(sells, [])
        self.assertEqual(buys, [])
        self.assertEqual(views['BTCUSDT'].action, 'HOLD')
        self.assertGreaterEqual(new_st.coins['BTCUSDT'].stop, 110.0)

    def test_execute_live_partial_sell_and_exit_blocked_slot_guard(self):
        """实盘卖出部分成交应保留余量并置 retry=True；卖出受阻(exit_blocked)时禁止买单超占槽位或加密席位。"""
        from config import Config
        from run_v36 import execute_live

        class DummyClient:
            def __init__(self, mode):
                self.mode = mode
                self.buy_calls = []

            def get_free_balances(self):
                if self.mode == 'partial':
                    return {'BTC': 1.0, 'USDT': 500.0}
                return {'BTC': 0.00001, 'USDT': 500.0}  # 余额不足触发 exit_blocked

            def get_symbol_filters(self, sym):
                base = sym.replace('USDT', '')
                return {'baseAsset': base, 'quoteAsset': 'USDT', 'stepSize': 0.001, 'minQty': 0.001, 'minNotional': 10.0}

            def get_price(self, sym):
                return 100.0

            def market_sell_qty(self, sym, qty, client_order_id, test_only=False):
                # 仅部分成交 0.4 个（剩余 0.6 个 = $60 >= minNotional）
                return {'executedQty': '0.4', 'cummulativeQuoteQty': '40.0'}

            def market_buy_usdt(self, sym, usdt_amount, client_order_id, test_only=False):
                self.buy_calls.append(sym)
                return {'executedQty': str(usdt_amount / 100.0), 'cummulativeQuoteQty': str(usdt_amount)}

        # 1) 部分成交余量保留 + 按比例扣成本
        cfg = Config(symbols=('BTCUSDT', 'ETHUSDT', 'POPMARTBUSDT'), max_slots=2, crypto_cap=1, max_single_order_usdt=160.0)
        st1 = PortfolioState(
            cash=300.0,
            coins={
                'BTCUSDT': CoinState(qty=1.0, stop=95.0, ref=110.0, entry_price=80.0, entry_cost=80.0),
                'ETHUSDT': CoinState(ref=100.0),
                'POPMARTBUSDT': CoinState(ref=100.0),
            },
        )
        cli1 = DummyClient('partial')
        fills1, skips1 = execute_live(cli1, st1, ['BTCUSDT'], [('ETHUSDT', 100.0, 0.15, 0.0)], cfg, '2026-12-27')
        self.assertEqual(len(fills1), 1)
        self.assertAlmostEqual(fills1[0]['pnl_usdt'], 8.0, places=4)  # 40 - 80*0.4 = +8
        self.assertAlmostEqual(st1.coins['BTCUSDT'].qty, 0.6, places=6)
        self.assertAlmostEqual(st1.coins['BTCUSDT'].entry_cost, 48.0, places=4)
        self.assertTrue(st1.coins['BTCUSDT'].retry)
        # BTC 未清完仍占加密 1 席，ETH 买单必须被拦截
        self.assertEqual(cli1.buy_calls, [])
        self.assertTrue(any(r == 'crypto_cap_after_sell' for _, _, r in skips1))

        # 2) exit_blocked 时同样不释放加密席位，但允许非加密标的在未满槽位时买入
        st2 = PortfolioState(
            cash=300.0,
            coins={
                'BTCUSDT': CoinState(qty=1.0, stop=95.0, ref=110.0, entry_price=80.0, entry_cost=80.0),
                'ETHUSDT': CoinState(ref=100.0),
                'POPMARTBUSDT': CoinState(ref=100.0),
            },
        )
        cli2 = DummyClient('blocked')
        fills2, skips2 = execute_live(
            cli2, st2, ['BTCUSDT'],
            [('ETHUSDT', 100.0, 0.15, 0.0), ('POPMARTBUSDT', 100.0, 0.15, 0.0)],
            cfg, '2026-12-27',
        )
        self.assertTrue(st2.coins['BTCUSDT'].retry)
        self.assertEqual(cli2.buy_calls, ['POPMARTBUSDT'])
        self.assertTrue(any(s == 'BTCUSDT' and r == 'exit_blocked' for _, s, r in skips2))
        self.assertTrue(any(s == 'ETHUSDT' and r == 'crypto_cap_after_sell' for _, s, r in skips2))


if __name__ == '__main__':
    unittest.main(verbosity=2)
