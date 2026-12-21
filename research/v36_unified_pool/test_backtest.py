import unittest
import backtest as b
from datetime import date

class Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data,cls.book,cls.cov=b.load()
        cls.ranks=b.strength(cls.book)

    def test_no_micro_orders(self):
        for _,start in b.old.WINDOWS:
            m,f,nav,_,_=b.simulate(self.book,self.cov,self.ranks,start)
            pos={}
            cash=1e6
            for signal,d,s,side,q,op,value,cost in f:
                self.assertEqual((date.fromisoformat(d)-date.fromisoformat(signal)).days,1)
                self.assertEqual(op,self.book[s][d][0])
                self.assertGreaterEqual(value,10)
                if side=='buy':
                    self.assertNotIn(s,pos)
                    pos[s]=q
                    cash-=value+cost
                else:
                    self.assertEqual(pos.pop(s),q)
                    cash+=value-cost
                self.assertGreaterEqual(cash,-1e-6)
            self.assertEqual(m['orders'],len(f))
            self.assertAlmostEqual(cash+sum(q*self.book[s][nav[-1][0]][1] for s,q in pos.items()),m['end'],5)

    def test_truncated(self):
        cutoff='2024-06-01'
        data={s:[r for r in rows if r[0]<=cutoff] for s,rows in self.data.items()}
        book=b.old.inputs(data)
        short=b.simulate(book,b.old.build_cov_matrices(data,b.old.NAMES),b.strength(book),b.START,end=cutoff)
        full=b.simulate(self.book,self.cov,self.ranks,b.START)
        for i in (1,2,3,4):
            self.assertEqual(full[i][:len(short[i])],short[i])

    def test_rank(self):
        for d,r in self.ranks.items():
            self.assertAlmostEqual(sum(r.values()),5.)
            self.assertTrue(0<=min(r.values())<=max(r.values())<=1)

    def test_no_tilt(self):
        m,*_=b.simulate(self.book,self.cov,self.ranks,b.START,tilt=0)
        neutral={d:dict.fromkeys(r,.5) for d,r in self.ranks.items()}
        self.assertEqual(m,b.simulate(self.book,self.cov,neutral,b.START)[0])
