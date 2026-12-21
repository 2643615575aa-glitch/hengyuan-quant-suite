"""全为构造数据，验证公式与边界行为，不检验盈利。"""
from math import log
import unittest
from score import evaluate, fit_weight


def case(**changes):
    args = dict(market_yes=.65, model_yes=.60, weight=1., cost_yes=.66,
                cost_no=.36, margin=.02, fraction=.01, days=30, annual_rate=.04)
    return evaluate(**(args | changes))


class TestScore(unittest.TestCase):
    def test_original(self):
        pick, (y, n) = case(cost_no=.35, cost_yes=.65, margin=0, days=0)
        self.assertEqual(pick, "NO")
        self.assertAlmostEqual(n.roi, 1/7)
        self.assertAlmostEqual(y.roi, -1/13)

    def test_two_scenarios(self):
        pick, (y, n) = case()
        self.assertEqual(pick, "NO")
        self.assertAlmostEqual(n.score, 4.32124112)
        self.assertAlmostEqual(n.min_probability, .38438403)
        self.assertAlmostEqual(n.max_cost, .37564258)
        self.assertEqual(case(weight=.5)[0], "放弃")
        self.assertEqual(case(weight=0)[0], "放弃")
        self.assertEqual(case(cost_no=.38)[0], "放弃")
        self.assertEqual(case(margin=.04)[0], "放弃")
        self.assertEqual(case(model_yes=.75)[0], "YES")

    def test_threshold(self):
        n = case()[1][1]
        self.assertEqual(case(cost_no=n.max_cost)[0], "放弃")
        self.assertEqual(case(cost_no=n.max_cost - 1e-6)[0], "NO")
        self.assertEqual(case(model_yes=1 - n.min_probability)[0], "放弃")
        self.assertEqual(case(model_yes=1 - n.min_probability - 1e-6)[0], "NO")

    def test_long_shot(self):
        pick, (y, _) = case(market_yes=.01, model_yes=.013, cost_yes=.01,
                            cost_no=.99, margin=0)
        self.assertAlmostEqual(y.roi, .30)
        self.assertLess(y.score, 0)
        self.assertEqual(pick, "放弃")

    def test_symmetric(self):
        y, n = case()[1]
        ny, nn = case(market_yes=.35, model_yes=.40, cost_yes=.36, cost_no=.66)[1]
        self.assertAlmostEqual(y.score, nn.score)
        self.assertAlmostEqual(n.score, ny.score)

    def test_grid(self):
        for p in range(101):
            for c in range(1, 100):
                _, sides = case(model_yes=p/100, market_yes=c/100, cost_yes=c/100,
                                cost_no=1-c/100)
                self.assertLessEqual(sum(s.score > 0 for s in sides), 1)
                for s in sides:
                    direct = (s.stressed * log(.99 + .01/s.cost)
                              + (1-s.stressed) * log(.99) - log(1+.01*.04*30/365))
                    self.assertAlmostEqual(s.score, 10000 * direct)
                    self.assertAlmostEqual(s.score, sum(s.terms.values()))
                    self.assertEqual(s.score > 0, s.cost < s.max_cost)

    def test_guardrails(self):
        self.assertEqual(case(eligible=False), ("观察", ()))
        self.assertEqual(case(weight=None), ("观察", ()))
        self.assertEqual(case(cost_no=.30), ("复核报价", ()))
        for change in (dict(fraction=1), dict(cost_yes=0), dict(days=-1),
                       dict(weight=1.01), dict(margin=float('nan'))):
            with self.assertRaises(ValueError):
                case(**change)

    def test_fit(self):
        self.assertIsNone(fit_weight([]))
        self.assertIsNone(fit_weight([("a", .6, .6, 1)]))
        rows = [(i, .4, .6, i%2) for i in range(10)]
        self.assertAlmostEqual(fit_weight(rows), .5)
        self.assertEqual(fit_weight(rows[:1]), 0)
        self.assertEqual(fit_weight(rows[1:2]), 1)
        with self.assertRaises(ValueError):
            fit_weight(rows * 2)


if __name__ == "__main__":
    unittest.main()
