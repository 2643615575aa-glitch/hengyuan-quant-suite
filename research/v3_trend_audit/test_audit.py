import unittest
from audit_v31 import *
from trend_kelly import signal_weights

class Audit(unittest.TestCase):
    def test_hold(self):
        r=bars('BTC')
        _,curve,_=sleeve(r,START,mode='hold')
        o=next(x[1] for x in r if x[0]>START)
        self.assertEqual(curve[0],1)
        self.assertAlmostEqual(curve[-1],r[-1][4]/o/1.0015)

    def test_open(self):
        for sym in SYMS:
            r=bars(sym)
            next_bar={a[0]:b for a,b in zip(r,r[1:])}
            fills=sleeve(r,START)[2]
            self.assertEqual([t[0] for t in fills],[t[0] for t in signal_weights(r,START)[1]])
            for sig,d,o,w,width,out,e,x,ret,risk in fills:
                self.assertEqual(next_bar[sig][:2],(d,o))
                self.assertEqual(next_bar[out][:2],(e,x))
                self.assertAlmostEqual(risk,w*(x*.9985/(o*1.0015)-1))

    def test_prefix(self):
        r=bars('SOL')
        for mode in ('tight','ledger'):
            _,curve,log=sleeve(r,START,mode=mode)
            d,c,t=sleeve(r[:-300],START,mode=mode)
            self.assertEqual(curve[:-300],c)
            self.assertEqual([x for x in log if x[6]<=d[-1]],t)
