"""V3.8（方案二：盈利扩仓 A2 + 阶梯止损 F）单元测试。"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Config
from run_v36 import execute_live
from strategy_v36 import CoinState, PortfolioState
from strategy_v38 import decide_v38, efficiency_ratio_from_bars, paper_execute_v38, tiered_trail_k


class TestV38Engine(unittest.TestCase):
    def test_tiered_trail_k_thresholds(self):
        # V3.8.1 初始止损距 10（入场价 100，止损 90）：0~6R -> 4.0, 6~8R -> 3.5, >=8R -> 3.0
        self.assertEqual(tiered_trail_k(105.0, 100.0, 10.0), 4.0)
        self.assertEqual(tiered_trail_k(159.9, 100.0, 10.0), 4.0)
        self.assertEqual(tiered_trail_k(160.0, 100.0, 10.0), 3.5)
        self.assertEqual(tiered_trail_k(179.9, 100.0, 10.0), 3.5)
        self.assertEqual(tiered_trail_k(180.0, 100.0, 10.0), 3.0)
        self.assertEqual(tiered_trail_k(180.0, 100.0, 10.0, enabled=False), 4.0)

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

        # 2) 上涨 +2ATR (110) 触发第 1 次扩仓 (+40% -> 80U，不设单标上限时足额 80U)
        mkt_2atr = {'POPMARTBUSDT': (110.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        st1, sells1, buys1, views1, _ = decide_v38(st, mkt_2atr, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1, max_single_pos=0.0)
        self.assertEqual(sells1, [])
        self.assertEqual(len(buys1), 1)
        self.assertEqual(buys1[0][0], 'POPMARTBUSDT')
        self.assertAlmostEqual(buys1[0][1], 80.0, places=3)
        self.assertTrue(buys1[0][4]['is_add'])
        self.assertEqual(buys1[0][4]['add_step'], 1)
        self.assertEqual(views1['POPMARTBUSDT'].action, 'ADD')

        # 撮合第 1 次扩仓后 adds_done=1，原始 entry_price/entry_atr 保持不变，止损不降
        fills1, _ = paper_execute_v38(st1, sells1, buys1, {'POPMARTBUSDT': 110.0, 'BTCUSDT': 80.0}, 0.0015, '2026-01-10', max_single_pos=0.0)
        self.assertEqual(fills1[0]['side'], 'PAPER_ADD')
        self.assertEqual(st1.coins['POPMARTBUSDT'].adds_done, 1)
        self.assertEqual(st1.coins['POPMARTBUSDT'].entry_price, 100.0)
        self.assertGreaterEqual(st1.coins['POPMARTBUSDT'].stop, 85.0)

        # 3) 上涨 +4ATR (120) 触发第 2 次扩仓 (+25% -> 50U)
        mkt_4atr = {'POPMARTBUSDT': (120.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        st2, sells2, buys2, _, _ = decide_v38(st1, mkt_4atr, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1, max_single_pos=0.0)
        self.assertEqual(len(buys2), 1)
        self.assertAlmostEqual(buys2[0][1], 50.0, places=3)
        self.assertEqual(buys2[0][4]['add_step'], 2)
        paper_execute_v38(st2, sells2, buys2, {'POPMARTBUSDT': 120.0, 'BTCUSDT': 80.0}, 0.0015, '2026-01-20', max_single_pos=0.0)
        self.assertEqual(st2.coins['POPMARTBUSDT'].adds_done, 2)

        # 4) 已加满 2 次后继续上涨到 230 (+8.67R >= 8R) 触发 3×ATR 阶梯止损且不再加仓
        mkt_8r = {'POPMARTBUSDT': (230.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        st3, _, buys3, _, _ = decide_v38(st2, mkt_8r, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1, max_single_pos=0.0)
        self.assertEqual(buys3, [])
        # (230-100)/15 = 8.67R >= 8R -> 3×ATR 止损 = 230 - 3*5 = 215
        self.assertAlmostEqual(st3.coins['POPMARTBUSDT'].stop, 215.0, places=4)

    def test_single_position_40pct_cap_clips_pyramid_add(self):
        """V3.8.1 单标的累计持仓 40% 上限：已有市值 35% 时扩仓只补足剩余 5%；已超 40% 时禁止继续扩仓。"""
        syms = ['SOXLBUSDT', 'BTCUSDT']
        cov = [[0.04, 0.0], [0.0, 0.04]]
        ranks = {'SOXLBUSDT': 0.8, 'BTCUSDT': 0.5}
        # 总资产 = 650 现金 + 3.5 * 100 持仓 = 1000（占比 35%），触发 +2ATR (110 -> 市值 385，总净值 1035，40%上限=414，剩余空间 29）
        st = PortfolioState(
            cash=650.0,
            coins={
                'SOXLBUSDT': CoinState(
                    qty=3.5, stop=85.0, ref=100.0, entry_day='2026-01-01',
                    entry_price=100.0, entry_cost=350.0, entry_atr=5.0,
                    init_stop_dist=15.0, target_budget=350.0, adds_done=0,
                ),
                'BTCUSDT': CoinState(ref=100.0),
            },
        )
        mkt = {'SOXLBUSDT': (110.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        _, _, buys, _, _ = decide_v38(st, mkt, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1, max_single_pos=0.40)
        self.assertEqual(len(buys), 1)
        # 原扩仓请求 350*0.4=140，但 40% 上限剩余空间仅 1035*0.40 - 385 = 29.0
        self.assertAlmostEqual(buys[0][1], 29.0, places=2)

        # 若持仓市值已占 45% (4.5*110=495, total=1045, 40%=418)，不再生成扩仓单
        st.coins['SOXLBUSDT'].qty = 4.5
        st.cash = 550.0
        _, _, buys_full, _, _ = decide_v38(st, mkt, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1, max_single_pos=0.40)
        self.assertEqual(buys_full, [])

    def test_execute_live_enforces_40pct_single_pos_cap(self):
        """实盘 execute_live 也必须双重拦截超过 40% 单标累计上限的扩仓金额。"""
        class DummyClient:
            def __init__(self):
                self.orders = []
            def get_free_balances(self):
                return {'USDT': 600.0}
            def get_symbol_filters(self, sym):
                return {'baseAsset': 'SOXLB', 'quoteAsset': 'USDT', 'stepSize': 0.01, 'minQty': 0.01, 'minNotional': 10.0}
            def get_price(self, sym):
                return 100.0
            def market_buy_usdt(self, sym, usdt_amount, client_order_id, test_only=False):
                self.orders.append((sym, usdt_amount))
                return {'executedQty': str(usdt_amount / 100.0), 'cummulativeQuoteQty': str(usdt_amount)}

        cfg = Config(symbols=('SOXLBUSDT',), max_slots=4, crypto_cap=1, max_single_order_usdt=160.0, max_single_pos_ratio=0.40)
        # 现金 600 + 持仓 4.0*100 = 1000（已满 40%），应直接被 single_pos_cap 拦截
        st = PortfolioState(
            cash=600.0,
            coins={'SOXLBUSDT': CoinState(qty=4.0, stop=80.0, ref=100.0, entry_price=90.0, entry_cost=360.0)},
        )
        cli = DummyClient()
        fills, skips = execute_live(
            cli, st, [],
            [('SOXLBUSDT', 100.0, 0.15, 1.0, {'is_add': True, 'add_step': 1, 'atr': 5.0, 'target_budget': 250.0})],
            cfg, '2026-12-29',
        )
        self.assertEqual(fills, [])
        self.assertEqual(cli.orders, [])
        self.assertTrue(any(r == 'single_pos_cap' for _, _, r in skips))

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

    def test_weekend_flat_bars_do_not_deflate_atr(self):
        """股票代币补齐的周末平盘日（O=H=L=C=昨收，TR=0）不应压低 ATR(20)。"""
        from strategy_v31 import compute_indicators
        bars = []
        px = 100.0
        for i in range(260):
            day = f'2026-01-{i+1:03d}'
            if i % 7 in (5, 6):
                # 周末平盘填充
                bars.append((day, px, px, px, px))
            else:
                # 正常交易日波幅恒定为 4.0
                bars.append((day, px, px + 2.0, px - 2.0, px))
        _, atr_clean = compute_indicators(bars, ma_window=200, atr_window=20, skip_flat_bars=True)
        _, atr_raw = compute_indicators(bars, ma_window=200, atr_window=20, skip_flat_bars=False)
        self.assertAlmostEqual(atr_clean, 4.0, places=6)
        self.assertLess(atr_raw, 3.2)  # 原始口径被周末拉低约 25%~30%

    def test_intraday_emergency_guard_triggers_only_on_black_swan(self):
        """盘中黑天鹅守卫：普通回调不误杀，跌破 止损-1.5ATR 或 单日暴跌>=20%击穿止损 时触发。"""
        from intraday_guard import evaluate_intraday_emergency
        st = PortfolioState(
            cash=100.0,
            coins={
                'SOXLBUSDT': CoinState(qty=10.0, stop=90.0, ref=110.0, entry_price=100.0),
                'ZECUSDT': CoinState(qty=1.0, stop=800.0, ref=950.0, entry_price=850.0),
                'BTCUSDT': CoinState(qty=0.0, stop=0.0, ref=50000.0),
            },
        )
        # 场景1：SOXLB 跌破普通止损到 86（未破 90 - 1.5*4 = 84 且跌幅仅 -14%），ZEC 正常 -> 不触发盘中紧急卖
        a1 = evaluate_intraday_emergency(
            st,
            spot_map={'SOXLBUSDT': 86.0, 'ZECUSDT': 820.0, 'BTCUSDT': 40000.0},
            prev_close_map={'SOXLBUSDT': 100.0, 'ZECUSDT': 850.0, 'BTCUSDT': 50000.0},
            atr_map={'SOXLBUSDT': 4.0, 'ZECUSDT': 50.0, 'BTCUSDT': 2000.0},
        )
        self.assertEqual(a1, [])
        # 场景2：SOXLB 盘中闪崩至 82（低于 84），ZEC 暴跌 -22% 至 663（也低于 800）-> 双双触发
        a2 = evaluate_intraday_emergency(
            st,
            spot_map={'SOXLBUSDT': 82.0, 'ZECUSDT': 663.0, 'BTCUSDT': 40000.0},
            prev_close_map={'SOXLBUSDT': 100.0, 'ZECUSDT': 850.0, 'BTCUSDT': 50000.0},
            atr_map={'SOXLBUSDT': 4.0, 'ZECUSDT': 50.0, 'BTCUSDT': 2000.0},
        )
        self.assertEqual({x['symbol'] for x in a2}, {'SOXLBUSDT', 'ZECUSDT'})

    def test_protected_buy_switches_to_limit_ioc_on_wide_spread(self):
        """盘口点差 >0.4% 时自动切换 IOC 限价单保护，紧密盘口直接市价成交。"""
        from binance_client import BinanceSpotClient
        cli = BinanceSpotClient()
        cli._filters_cache['POPMARTBUSDT'] = {
            'baseAsset': 'POPMARTB', 'quoteAsset': 'USDT',
            'stepSize': 0.01, 'minQty': 0.01, 'tickSize': 0.01, 'minNotional': 10.0,
        }
        calls = []
        cli.get_book_ticker = lambda sym: {'bid': 19.80, 'ask': 20.20, 'mid': 20.00, 'spread_pct': 0.02}
        cli.limit_ioc_order = lambda sym, side, qty, px, cid, test_only=False: (
            calls.append((side, qty, px)) or {'executedQty': '5.0', 'cummulativeQuoteQty': '100.5'}
        )
        resp, meta = cli.protected_buy_usdt('POPMARTBUSDT', 100.5, 'TEST_WIDE')
        self.assertEqual(meta['exec_type'], 'LIMIT_IOC')
        self.assertEqual(len(calls), 1)
        self.assertAlmostEqual(float(resp['executedQty']), 5.0)
        self.assertAlmostEqual(meta['spread_bps'], 200.0)
        self.assertAlmostEqual(meta['slippage_bps'], 50.0)

    def test_pool_health_correlation_and_decay(self):
        """候选池体检应正确识别高相关配对与 3x 杠杆深水损耗。"""
        from dashboard import _compute_pool_health
        dates = [f'2026-01-{i+1:02d}' for i in range(30)]
        c1 = [100.0 * (1.01 ** i if i % 2 == 0 else 0.995 ** i) for i in range(30)]
        c2 = [50.0 * (1.01 ** i if i % 2 == 0 else 0.995 ** i) for i in range(30)]
        snap = {'coins': [
            {'symbol': 'SOXLBUSDT', 'series_dates': dates, 'series_closes': c1, 'ma_gap': -0.68, 'need_pct': 2.12, 'vol_blocked': True},
            {'symbol': 'KORUBUSDT', 'series_dates': dates, 'series_closes': c2, 'ma_gap': -0.64, 'need_pct': 1.83, 'vol_blocked': True},
        ]}
        ph = _compute_pool_health(snap, [])
        self.assertEqual(len(ph['high_corr_pairs']), 1)
        self.assertGreaterEqual(ph['high_corr_pairs'][0]['corr'], 0.95)
        self.assertEqual(len(ph['decay_warnings']), 2)


    def test_efficiency_ratio_straight_sawtooth_and_weekend_flat(self):
        """V3.8.2 考夫曼效率系数 ER20：单边趋势=1.0、锯齿震荡<0.2、股票代币周末平盘填充自动跳过。"""
        # 1) 纯单边直线拉升 25 天 -> ER20 == 1.0
        straight = [(f'2026-01-{i+1:02d}', 100 + i, 101 + i, 99 + i, 100.0 + i) for i in range(25)]
        self.assertAlmostEqual(efficiency_ratio_from_bars(straight, window=20), 1.0, places=6)

        # 2) 来回锯齿震荡（涨 5 跌 5 交替）-> ER20 极低
        saw = []
        px = 100.0
        for i in range(25):
            px = 105.0 if i % 2 == 1 else 100.0
            saw.append((f'2026-01-{i+1:02d}', px, px + 1.0, px - 1.0, px))
        self.assertLess(efficiency_ratio_from_bars(saw, window=20), 0.15)

        # 3) 插入周末平盘填充日（O=H=L=C=昨收）的股票代币：skip_flat_bars=True 仍精准得 1.0
        stock_token = []
        c_val = 100.0
        for i in range(35):
            if i % 7 in (5, 6):
                stock_token.append((f'2026-01-{i+1:02d}', c_val, c_val, c_val, c_val))
            else:
                c_val += 2.0
                stock_token.append((f'2026-01-{i+1:02d}', c_val - 1.0, c_val + 1.0, c_val - 2.0, c_val))
        self.assertAlmostEqual(efficiency_ratio_from_bars(stock_token, window=20, skip_flat_bars=True), 1.0, places=6)

    def test_v382_add2_er_filter_blocks_choppy_allows_add1_and_clean_trend(self):
        """V3.8.2：第 1 扩完全不受 ER 限制；高位第 2 扩在 ER20<0.30 时暂缓，在 ER20>=0.30 时正常放行。"""
        syms = ['POPMARTBUSDT', 'BTCUSDT']
        cov = [[0.04, 0.0], [0.0, 0.04]]
        ranks = {'POPMARTBUSDT': 0.8, 'BTCUSDT': 0.5}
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
        # 1) 第 1 次扩仓 (+2ATR = 110)：即使 ER20 仅 0.10 也完全放行
        mkt_add1 = {'POPMARTBUSDT': (110.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        _, _, buys1, views1, _ = decide_v38(
            st, mkt_add1, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1,
            max_single_pos=0.0, er_map={'POPMARTBUSDT': 0.10, 'BTCUSDT': 0.50}, add2_min_er=0.30,
        )
        self.assertEqual(len(buys1), 1)
        self.assertEqual(buys1[0][4]['add_step'], 1)
        self.assertEqual(views1['POPMARTBUSDT'].action, 'ADD')

        # 2) 高位第 2 次扩仓 (+4ATR = 120)：锯齿市 ER20=0.22 < 0.30 时被拦截且保留清晰理由
        st.coins['POPMARTBUSDT'].adds_done = 1
        mkt_add2 = {'POPMARTBUSDT': (120.0, 90.0, 5.0), 'BTCUSDT': (80.0, 100.0, 5.0)}
        _, _, buys2_blocked, views2_blocked, _ = decide_v38(
            st, mkt_add2, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1,
            max_single_pos=0.0, er_map={'POPMARTBUSDT': 0.22, 'BTCUSDT': 0.50}, add2_min_er=0.30,
        )
        self.assertEqual(buys2_blocked, [])
        self.assertEqual(views2_blocked['POPMARTBUSDT'].action, 'HOLD')
        self.assertIn('高位二扩暂缓', views2_blocked['POPMARTBUSDT'].reason)
        self.assertIn('ER20=0.22', views2_blocked['POPMARTBUSDT'].reason)

        # 3) 高位第 2 次扩仓：流畅趋势 ER20=0.35 >= 0.30 时正常放行
        _, _, buys2_ok, views2_ok, _ = decide_v38(
            st, mkt_add2, ranks, cov, syms, fee=0.0015, max_slots=4, crypto_cap=1,
            max_single_pos=0.0, er_map={'POPMARTBUSDT': 0.35, 'BTCUSDT': 0.50}, add2_min_er=0.30,
        )
        self.assertEqual(len(buys2_ok), 1)
        self.assertEqual(buys2_ok[0][4]['add_step'], 2)
        self.assertEqual(views2_ok['POPMARTBUSDT'].action, 'ADD')


    def test_reconcile_handles_fee_dust_and_catches_manual_sell(self):
        """借鉴 NautilusTrader 对账：自动容忍币安 0.1% 基础币手续费尾差，精准捕获人工卖出与现金不足。"""
        from reconcile import reconcile_portfolio

        class DummyCli:
            def __init__(self, bals):
                self._bals = bals
            def get_free_balances(self):
                return self._bals
            def get_symbol_filters(self, sym):
                return {'baseAsset': sym[:-4], 'stepSize': 0.001, 'minQty': 0.001}
            def get_price(self, sym):
                return 870.0 if sym == 'ZECUSDT' else 50000.0

        cfg = Config(symbols=('ZECUSDT', 'BTCUSDT'))
        st = PortfolioState(
            cash=431.95,
            coins={
                'ZECUSDT': CoinState(qty=0.078, stop=653.89, ref=872.5, entry_price=872.5),
                'BTCUSDT': CoinState(qty=0.0, ref=48000.0),
            },
        )
        # 1) 币安按基础币扣 0.1% 手续费（0.078 -> 0.077922），应判完全一致
        r_ok = reconcile_portfolio(DummyCli({'USDT': 431.95, 'ZEC': 0.077922, 'BTC': 0.0}), st, cfg, save=False)
        self.assertTrue(r_ok['ok'])
        self.assertFalse(r_ok['has_critical'])
        self.assertEqual(r_ok['blocked_symbols'], [])

        # 2) 用户在手机 App 手动卖光了 ZEC -> 严重差异并拦截 ZECUSDT
        r_miss = reconcile_portfolio(DummyCli({'USDT': 499.0, 'ZEC': 0.0, 'BTC': 0.0}), st, cfg, save=False)
        self.assertFalse(r_miss['ok'])
        self.assertTrue(r_miss['has_critical'])
        self.assertEqual(r_miss['blocked_symbols'], ['ZECUSDT'])

        # 3) 币安活期理财自动申购把 ZEC 划转成 LDZEC -> 精准诊断 swept_to_earn
        r_earn = reconcile_portfolio(DummyCli({'USDT': 431.95, 'ZEC': 0.0, 'LDZEC': 0.07523, 'BTC': 0.0}), st, cfg, save=False)
        self.assertFalse(r_earn['ok'])
        self.assertTrue(any(i['code'] == 'swept_to_earn' for i in r_earn['issues']))

        # 4) 用户在手机 App 转走 100U 导致现金短缺 -> 严重差异 cash_shortage
        r_cash = reconcile_portfolio(DummyCli({'USDT': 330.0, 'ZEC': 0.078, 'BTC': 0.0}), st, cfg, save=False)
        self.assertFalse(r_cash['ok'])
        self.assertTrue(any(i['code'] == 'cash_shortage' for i in r_cash['issues']))


    def test_execute_live_add_exit_floor_uses_combined_position_and_deducts_base_fee(self):
        """盈利扩仓检查退出下限时应合并已有持仓市值（避免误拦截 15U 二扩），并扣减币安基础币手续费防漂移。"""
        class DummyClient:
            def get_free_balances(self):
                return {'USDT': 400.0}
            def get_symbol_filters(self, sym):
                return {'baseAsset': 'ZEC', 'quoteAsset': 'USDT', 'stepSize': 0.001, 'minQty': 0.001, 'minNotional': 10.0}
            def get_price(self, sym):
                return 1000.0
            def market_buy_usdt(self, sym, usdt_amount, client_order_id, test_only=False):
                return {
                    'executedQty': '0.015',
                    'cummulativeQuoteQty': str(usdt_amount),
                    'fills': [{'commission': '0.000015', 'commissionAsset': 'ZEC'}],
                }

        cfg = Config(symbols=('ZECUSDT',), max_slots=4, crypto_cap=1, max_single_order_usdt=160.0, max_single_pos_ratio=0.40)
        # 已有 0.08 ZEC (市值 $80)，二扩 $15 且 width=0.28（若只看 $15 会得 15*0.72*0.9=9.72 < 10 被误杀；合并后 $95 远高于 $10）
        st = PortfolioState(
            cash=400.0,
            coins={'ZECUSDT': CoinState(qty=0.08, stop=700.0, ref=1000.0, entry_price=870.0, entry_cost=70.0, adds_done=1)},
        )
        fills, skips = execute_live(
            DummyClient(), st, [],
            [('ZECUSDT', 15.0, 0.28, 1.2, {'is_add': True, 'add_step': 2, 'atr': 70.0, 'target_budget': 68.0})],
            cfg, '2026-12-31',
        )
        self.assertEqual(len(fills), 1)
        self.assertEqual(skips, [])
        self.assertAlmostEqual(st.coins['ZECUSDT'].qty, 0.08 + 0.015 - 0.000015, places=6)

    def test_fund_nav_cashflow_invariance_and_withdrawal_guard(self):
        """基金份额净值法：加钱/提现前后 unit_nav 与 net_pnl 严格零跳变；超额提现拦截；旧 CSV 曲线回推无失真。"""
        from cashflow import apply_cashflow_to_state, enrich_equity_history

        cfg = Config(symbols=('BTCUSDT',), initial_capital_usdt=500.0, max_single_order_ratio=0.32)
        # 初始 500U：现金 400 + 持仓成本 100（现价翻倍市值 200 -> 总资产 600，净值 1.20，纯赚 +100U）
        st = PortfolioState(
            cash=400.0,
            coins={'BTCUSDT': CoinState(qty=1.0, stop=140.0, ref=200.0, entry_price=100.0, entry_cost=100.0)},
        )
        spots = {'BTCUSDT': 200.0}

        # 1) 盈利 20% 后追加入金 +500U -> 单位净值严守 1.2000，纯收益严守 +100U，单笔上限按已落袋 1000U × 32% = 320U
        rec_in = apply_cashflow_to_state(st, cfg, 500.0, spot_map=spots, note='追加本金', day_str='2027-01-02')
        self.assertAlmostEqual(rec_in['nav_before'], 1.2, places=6)
        self.assertAlmostEqual(rec_in['unit_nav_after'], 1.2, places=6)
        self.assertAlmostEqual(rec_in['net_pnl_after'], 100.0, places=2)
        self.assertAlmostEqual(st.net_deposited, 1000.0, places=2)
        self.assertAlmostEqual(st.realized_capital(), 1000.0, places=2)
        self.assertAlmostEqual(rec_in['max_order_after'], 320.0, places=2)

        # 2) 再提现 -200U -> 单位净值仍严守 1.2000，纯收益仍 +100U，单笔上限回落到 800 × 32% = 256U
        rec_out = apply_cashflow_to_state(st, cfg, -200.0, spot_map=spots, note='部分提现', day_str='2027-01-03')
        self.assertAlmostEqual(rec_out['unit_nav_after'], 1.2, places=6)
        self.assertAlmostEqual(rec_out['net_pnl_after'], 100.0, places=2)
        self.assertAlmostEqual(st.net_deposited, 800.0, places=2)
        self.assertAlmostEqual(rec_out['max_order_after'], 256.0, places=2)

        # 3) 超出当前账本可用现金 (700U) 提现必须报错拦截
        with self.assertRaises(ValueError):
            apply_cashflow_to_state(st, cfg, -750.0, spot_map=spots)

        # 4) 验证历史净值序列回推：入金当日总资产从 600 跳到 1100，但 TWR 严守 +20.0%、净盈亏严守 +100U
        hist = enrich_equity_history(
            equity_rows=[
                {'day': '2027-01-01', 'equity_usdt': '600.0', 'cash_usdt': '400.0'},
                {'day': '2027-01-02', 'equity_usdt': '1100.0', 'cash_usdt': '900.0'},
            ],
            cashflows=[rec_in],
            init_cap=500.0,
            st=st,
            total_eq=900.0,
            pos_val=200.0,
            today_bjt='2027-01-03',
        )
        self.assertAlmostEqual(hist[0]['twr_return'], 0.20, places=4)
        self.assertAlmostEqual(hist[1]['twr_return'], 0.20, places=4)
        self.assertAlmostEqual(hist[1]['net_pnl'], 100.0, places=2)
        self.assertAlmostEqual(hist[2]['twr_return'], 0.20, places=4)
        self.assertAlmostEqual(hist[2]['net_pnl'], 100.0, places=2)

    def test_dynamic_32pct_order_cap_realized_capital_only(self):
        """动态 32% 单笔上限严格绑定已落袋资金：未平仓浮盈不计入，清仓落袋后立即放大并在实盘下单中生效。"""
        class DummyClient:
            def __init__(self):
                self.orders = []
            def get_free_balances(self):
                return {'USDT': 1500.0}
            def get_symbol_filters(self, sym):
                return {'baseAsset': 'BTC', 'quoteAsset': 'USDT', 'stepSize': 0.0001, 'minQty': 0.0001, 'minNotional': 10.0}
            def get_price(self, sym):
                return 100.0
            def market_buy_usdt(self, sym, usdt_amount, client_order_id, test_only=False):
                self.orders.append(usdt_amount)
                return {'executedQty': str(usdt_amount / 100.0), 'cummulativeQuoteQty': str(usdt_amount)}

        cfg = Config(
            symbols=('BTCUSDT',), max_slots=4, crypto_cap=1,
            initial_capital_usdt=1000.0, max_single_order_usdt=160.0,
            max_single_order_ratio=0.32, max_single_pos_ratio=0.40,
        )
        # 场景 A：1000U 本金（现金 500 + 持仓成本 500），即使现价涨一倍带来 +500U 浮盈，未清仓前单笔上限仍是 1000 × 32% = 320U
        st = PortfolioState(
            cash=500.0,
            shares=1000.0,
            net_deposited=1000.0,
            coins={'BTCUSDT': CoinState(qty=5.0, stop=140.0, ref=200.0, entry_price=100.0, entry_cost=500.0)},
        )
        self.assertAlmostEqual(st.realized_capital(), 1000.0, places=2)
        self.assertAlmostEqual(cfg.effective_max_single_order(st), 320.0, places=2)

        # 场景 B：清仓卖出落袋 +500U（现金变为 1500，持仓清零）-> 已落袋资金 1500U，单笔上限立即升级为 1500 × 32% = 480U
        st.cash = 1500.0
        st.coins['BTCUSDT'] = CoinState(ref=100.0)
        self.assertAlmostEqual(st.realized_capital(), 1500.0, places=2)
        self.assertAlmostEqual(cfg.effective_max_single_order(st), 480.0, places=2)

        # 场景 C：实盘 execute_live 发出 600U 买入请求 -> 不再按旧固定 160U 截断，而是精准按动态 480U 上限成交
        cli = DummyClient()
        fills, skips = execute_live(
            cli, st, [],
            [('BTCUSDT', 600.0, 0.15, 1.0, {'is_add': False, 'add_step': 0, 'atr': 5.0, 'target_budget': 600.0})],
            cfg, '2027-01-02',
        )
        self.assertEqual(len(fills), 1)
        self.assertEqual(skips, [])
        self.assertAlmostEqual(cli.orders[0], 480.0, places=2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
