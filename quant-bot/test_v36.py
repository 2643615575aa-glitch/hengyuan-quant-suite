"""V3.6 实盘引擎单元测试：与 v36/backtest.py 逐笔一致、强度与协方差计算一致、执行约束正确。"""
import sys
from pathlib import Path
import unittest

BOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BOT_DIR))
sys.path.insert(0, str(BOT_DIR.parent / 'v36'))

import backtest as v36  # noqa: E402
from strategy_v36 import CoinState, PortfolioState, cov_at, decide, paper_execute, strength_at  # noqa: E402

FEE = 0.0015


class TestV36Engine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data, cls.book, cls.cov = v36.load()
        cls.ranks = v36.strength(cls.book)
        cls.syms = list(cls.book)

    def replay(self, start):
        dates = sorted(d for d in self.ranks if start <= d <= v36.old.END_DATE)
        st = PortfolioState(cash=1e6, coins={s: CoinState(ref=self.book[s][start][1]) for s in self.syms})
        sells, buys = [], []
        fills, nav = [], []
        for day in dates:
            if sells or buys:
                f, _ = paper_execute(st, sells, buys, {s: self.book[s][day][0] for s in self.syms}, FEE, day)
                fills.extend(f)
            nav.append(st.cash + sum(st.coins[s].qty * self.book[s][day][1] for s in self.syms))
            mkt = {s: self.book[s][day][1:] for s in self.syms}
            st, sells, buys, _, _ = decide(st, mkt, self.ranks[day], self.cov[day], self.syms, FEE)
        return fills, nav

    def test_parity_with_v36_backtest(self):
        for _, start in v36.old.WINDOWS:
            m, ref_fills, ref_nav, _, _ = v36.simulate(self.book, self.cov, self.ranks, start, fee=FEE)
            fills, nav = self.replay(start)
            self.assertEqual(len(fills), len(ref_fills), start)
            for a, b in zip(fills, ref_fills):
                self.assertEqual((a['day'], a['symbol'], a['side'].lower()), (b[1], b[2], b[3]))
                self.assertAlmostEqual(a['qty'], b[4], places=9)
                self.assertAlmostEqual(a['price'], b[5], places=9)
            self.assertAlmostEqual(nav[-1], ref_nav[-1][1], places=4)

    def test_strength_matches(self):
        closes = {s: {d: v[1] for d, v in self.book[s].items()} for s in self.syms}
        for day in ('2022-06-30', '2024-03-15', '2026-12-19'):
            got = strength_at(closes, day)
            for s in self.syms:
                self.assertAlmostEqual(got[s], self.ranks[day][s], places=12)

    def test_cov_matches(self):
        series = {s: [(r[0], r[4]) for r in self.data[s]] for s in self.syms}
        for day in ('2022-06-30', '2026-12-19'):
            got = cov_at(series, day)
            for i in range(len(self.syms)):
                for j in range(len(self.syms)):
                    self.assertAlmostEqual(got[i][j], self.cov[day][i][j], places=12)

    def test_exit_blocked_retry(self):
        st = PortfolioState(cash=0.0, coins={'X': CoinState(qty=0.01, stop=90, ref=100)})
        fills, skips = paper_execute(st, ['X'], [], {'X': 100.0}, FEE, 'd')
        self.assertEqual(fills, [])
        self.assertTrue(st.coins['X'].retry)


if __name__ == '__main__':
    unittest.main()
