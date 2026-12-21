"""bot_v31_binance 单元测试：验证与 V3.1 审计回测 100% 一致、防重复下单、止损锁死、精度取整与双锁安全。"""
import sys
from pathlib import Path
import unittest

BOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BOT_DIR))
sys.path.insert(0, str(BOT_DIR.parent / 'v3'))

from audit_v31 import bars as audit_bars, sleeve as audit_sleeve
from binance_client import round_step_down
from config import Config
from strategy_v31 import SleeveState, apply_paper_fill, evaluate_sleeve


class TestBotV31(unittest.TestCase):
    def test_exact_parity_with_audit_v31(self):
        """逐日重放实盘状态机，应与 v3/audit_v31.py (mode='tight') 的净值与交易笔数完全一致。"""
        rows = audit_bars('BTC')
        start = '2022-03-01'
        dates, ref_curve, ref_trades = audit_sleeve(rows, start, mode='tight', delay=1)

        cfg = Config()
        i0 = next(i for i, r in enumerate(rows) if r[0] == start)
        st = SleeveState(symbol='BTCUSDT', cash_usdt=1.0)
        pending = None
        replay_curve = []
        replay_sells = 0

        for i in range(i0, len(rows)):
            day, o, _, _, c = rows[i]
            if pending is not None:
                fill = apply_paper_fill(st, pending, exec_price=o, fee=cfg.est_one_way_fee)
                if fill and fill['side'] == 'SELL':
                    replay_sells += 1
                pending = None
            replay_curve.append(st.cash_usdt + st.qty * c)
            sig = evaluate_sleeve(st, rows[:i + 1], cfg)
            if sig.action == 'INIT_WATCH':
                st.ref_price = sig.ref_price
                st.last_processed_day = sig.day
                # 初始化日之后同一天按 audit_v31 逻辑允许直接检查空仓信号（audit_v31 起点 i0 即参与评估）
                sig = evaluate_sleeve(st, rows[:i + 1], cfg)
            if sig.action in ('BUY', 'SELL'):
                pending = sig
            elif sig.action != 'ALREADY_DONE':
                st.ref_price = sig.ref_price
                st.locked_stop = sig.locked_stop
                st.last_processed_day = sig.day

        self.assertEqual(replay_sells, len(ref_trades))
        self.assertAlmostEqual(replay_curve[-1], ref_curve[-1], places=6)

    def test_idempotency_same_day(self):
        rows = audit_bars('BTC')[:400]
        cfg = Config()
        st = SleeveState(symbol='BTCUSDT', cash_usdt=1000.0, ref_price=100.0, last_processed_day=rows[-1][0])
        sig = evaluate_sleeve(st, rows, cfg)
        self.assertEqual(sig.action, 'ALREADY_DONE')

    def test_locked_stop_never_drops_on_atr_spike(self):
        rows = audit_bars('ETH')[:300]
        cfg = Config()
        # 构造极端高波动最后一日，确认止损价只升不降
        d, o, h, l, c = rows[-1]
        spiked = rows[:-1] + [(d, c, c * 1.4, c * 0.6, c)]
        st = SleeveState(symbol='ETHUSDT', cash_usdt=0.0, qty=1.0, ref_price=c,
                         locked_stop=c * 0.95, last_processed_day=rows[-2][0])
        sig = evaluate_sleeve(st, spiked, cfg)
        self.assertGreaterEqual(sig.locked_stop, c * 0.95)

    def test_round_step_down(self):
        self.assertEqual(round_step_down(1.23456789, 0.0001), '1.2345')
        self.assertEqual(round_step_down(99.999, 0.1), '99.9')
        self.assertEqual(round_step_down(15.9, 1.0), '15')

    def test_live_double_lock(self):
        self.assertFalse(Config(live_trading=True, live_confirm='NO', api_key='k', api_secret='s').is_live_armed)
        self.assertFalse(Config(live_trading=True, live_confirm='I_UNDERSTAND_REAL_MONEY', api_key='', api_secret='s').is_live_armed)
        self.assertTrue(Config(live_trading=True, live_confirm='I_UNDERSTAND_REAL_MONEY', api_key='k', api_secret='s').is_live_armed)


if __name__ == '__main__':
    unittest.main()
