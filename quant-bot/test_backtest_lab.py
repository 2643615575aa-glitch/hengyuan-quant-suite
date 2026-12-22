"""backtest_lab 单元与真实多市场集成测试（验证 ZEC + 耐克 等跨市场组合与单标的 1~5 年对比）。"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from backtest_lab import parse_user_tokens, run_backtest_query
from config import Config


class TestBacktestLab(unittest.TestCase):
    def test_parse_tokens(self):
        self.assertEqual(parse_user_tokens('zec和耐克'), ['zec', '耐克'])
        self.assertEqual(parse_user_tokens('BTC, 英伟达、黄金 + SOXL'), ['BTC', '英伟达', '黄金', 'SOXL'])
        self.assertEqual(parse_user_tokens('标普 500 和 茅台'), ['标普500', '茅台'])

    def test_live_nvda_signal_and_version_sync(self):
        cfg = Config.from_env()
        res = run_backtest_query('英伟达')
        self.assertEqual(res['strategy_tag'], cfg.strategy_version)
        self.assertIn(cfg.strategy_version, res['strategy'])
        self.assertEqual(len(res['current_signals']), 1)
        sig = res['current_signals'][0]
        self.assertEqual(sig['symbol'], 'NVDA')
        self.assertIn(sig['action'], ('BUY', 'SELL', 'HOLD', 'FLAT', 'VOL_BLOCKED', 'SKIP'))
        self.assertGreater(sig['latest_price'], 0)
        self.assertGreater(sig['ma200'], 0)
        self.assertTrue(sig['action_cn'])
        self.assertTrue(sig['detail'])
        print(
            f"\n=== 英伟达 ({sig['symbol']}) {res['strategy_tag']} 当前信号 ({sig['as_of_date']}) ===\n"
            f"  动作: {sig['action_cn']} ({sig['action']}) | 现价: ${sig['latest_price']} | MA200: ${sig['ma200']} ({sig['ma_gap']*100:+.1f}%)\n"
            f"  结论: {sig['headline']}\n"
            f"  详情: {sig['detail']}"
        )

    def test_binance_tokenized_busdt_auto_underlying(self):
        # 币安新上线股票/ETF代币（KORUBUSDT、LLYBUSDT、SKHYBUSDT）自动穿透至底层美股/韩股完整 5 年历史，同时保护 BNBUSDT 不被误剥离
        res = run_backtest_query('KORUBUSDT, LLYBUSDT, BNBUSDT')
        syms = [a['symbol'] for a in res['assets']]
        self.assertEqual(syms, ['KORU', 'LLY', 'BNB-USD'])
        self.assertEqual(len(res['current_signals']), 3)
        c5 = [h for h in res['combined']['horizons'] if h['years'] == 5][0]
        self.assertTrue(c5['available'])
        print('\n=== 币安 *BUSDT 自动还原底层证券实测 ===')
        for s in res['current_signals']:
            print(f"  {s['name']} ({s['symbol']}): {s['action_cn']} | {s['detail']}")

    def test_live_zec_and_nike_5y(self):
        cfg = Config.from_env()
        res = run_backtest_query('zec和耐克')
        self.assertEqual(res['strategy_tag'], cfg.strategy_version)
        self.assertEqual(len(res['assets']), 2)
        self.assertEqual(len(res['current_signals']), 2)
        syms = [a['symbol'] for a in res['assets']]
        self.assertEqual(syms, ['ZEC-USD', 'NKE'])
        self.assertIsNotNone(res['combined'])
        self.assertEqual(len(res['singles']), 2)

        # 组合与单标的均应有 5 年窗口结果与双曲线
        c5 = [h for h in res['combined']['horizons'] if h['years'] == 5][0]
        self.assertTrue(c5['available'])
        self.assertLessEqual(c5['bh_max_dd'], 0.0)
        self.assertLessEqual(c5['strat_max_dd'], 0.0)
        self.assertGreater(len(res['combined']['curve']['dates']), 30)

        print(f"\n=== ZEC + 耐克 实测 5 年结果 ({res['strategy_tag']}) ===")
        for sig in res['current_signals']:
            print(f"  [当前操作] {sig['name']}: {sig['action_cn']} | {sig['detail']}")
        for label, obj in [('组合', res['combined']), *[(s['title'], s) for s in res['singles']]]:
            print(f'\n[{label}]')
            for h in obj['horizons']:
                if h['available']:
                    print(
                        f"  {h['label']}: 持有 {h['bh_return']*100:+6.1f}% (回撤 {h['bh_max_dd']*100:5.1f}%) | "
                        f"{res['strategy_tag']} {h['strat_return']*100:+6.1f}% (回撤 {h['strat_max_dd']*100:5.1f}%, 交易 {h['trades']}次)"
                    )


    def test_chinese_search_micron_and_cambricon(self):
        # 美光（美股 MU）、寒武纪（A股 688256.SS，不在静态别名表里，全靠东方财富实时检索）
        res = run_backtest_query('美光和寒武纪')
        syms = [a['symbol'] for a in res['assets']]
        self.assertEqual(syms, ['MU', '688256.SS'])
        self.assertEqual([h['years'] for h in res['combined']['horizons']], [1, 2, 3, 5])
        self.assertEqual(len(res['current_signals']), 2)
        for h in res['combined']['horizons']:
            if h['available']:
                self.assertIn('curve', h)
                self.assertGreater(len(h['curve']['dates']), 10)
        print(f"\n=== 美光 + 寒武纪 4 区间实测 ({res['strategy_tag']}) ===")
        for sig in res['current_signals']:
            print(f"  [当前操作] {sig['name']}: {sig['action_cn']} | {sig['detail']}")
        for h in res['combined']['horizons']:
            if h['available']:
                print(
                    f"  {h['label']} ({h['start_date']}~{h['end_date']}): "
                    f"持有 {h['bh_return']*100:+6.1f}% (撤 {h['bh_max_dd']*100:5.1f}%) | "
                    f"{res['strategy_tag']} {h['strat_return']*100:+6.1f}% (撤 {h['strat_max_dd']*100:5.1f}%, 交易 {h['trades']}次)"
                )


if __name__ == '__main__':
    unittest.main(verbosity=2)
