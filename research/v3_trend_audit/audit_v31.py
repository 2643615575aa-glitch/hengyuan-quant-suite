"""Offline audit. Fixed initial sleeves, actual units, no implicit rebalancing."""
import csv
import math
from datetime import date, timedelta
from statistics import stdev, mean
from trend_kelly import Params, load_csv, sma, atr, calc_metrics, DATA_DIR

END='2026-12-19'  # last completed UTC day at audit
START='2022-01-10'
SYMS=('BTC','ETH','SOL')


def bars(symbol,end=END):
    rows=[r for r in load_csv(symbol+'-USD') if r[0]<=end]
    prev=None
    for d,o,h,l,c in rows:
        day=date.fromisoformat(d)
        if prev and day-prev!=timedelta(days=1):
            raise ValueError('missing or duplicate day '+d)
        if not (0<l<=min(o,c)<=max(o,c)<=h<math.inf):
            raise ValueError('bad OHLC '+d)
        prev=day
    return rows


def sleeve(rows,start,p=Params(),mode='ledger',delay=1):
    """ledger keeps original signals. tight locks the closing stop and budgets both fees."""
    dates,opens,high,low,close=zip(*rows)
    i0=dates.index(start)
    if mode not in ('hold','ledger','tight') or delay not in (1,2):
        raise ValueError('invalid run')
    if i0<max(p.ma_window,p.atr_window)-1 or i0>=len(rows)-1:
        raise ValueError('insufficient history')
    fee=p.cost_one_way
    if not (0<=fee<1 and 0<p.max_risk_per_trade<=1 and 0<p.max_stop_width<1):
        raise ValueError('invalid costs or risk')
    cash,qty=1.,0.
    curve=[cash]
    trades=[]
    rate=(1+p.cash_annual_rate)**(1/365)
    ma=sma(close,p.ma_window)
    vol=atr(high,low,close,p.atr_window)
    ref=close[i0]
    stop=0.
    order=None
    for i in range(i0,len(rows)):
        d,o,_,_,c=rows[i]
        if i>i0:
            cash*=rate
            if order and i==order[0]:
                _,signal,w,width=order
                if w:
                    base=cash
                    spent=base*w
                    qty=spent/(o*(1+fee))
                    cash-=spent
                    entry=(signal,d,o,w,width)
                    if mode=='tight':
                        stop=o*(1-width)
                else:
                    proceeds=qty*o*(1-fee)
                    trades.append((*entry,signal,d,o,proceeds/spent-1,(proceeds-spent)/base))
                    cash+=proceeds
                    qty=0.
                order=None
            curve.append(cash+qty*c)
        if order:
            continue
        if mode=='hold':
            if i==i0:
                order=(i+1,d,1.,0.)
            continue
        a=vol[i]
        if qty:
            ref=max(ref,c)
            level=ref-p.k_exit*a
            stop=max(stop,level) if mode=='tight' else level
            if c<=stop:
                ref=c
                order=(i+delay,d,0.,0.)
        else:
            ref=min(ref,c)
            width=p.k_exit*a/c
            if 0<width<=p.max_stop_width and c>=ref+p.k_entry*a and c>ma[i]:
                risk=1-(1-width)*(1-fee)/(1+fee) if mode=='tight' else width
                order=(i+delay,d,min(1.,p.max_risk_per_trade/risk),width)
                ref=c
    return dates[i0:],curve,trades


def portfolio(names,start=START,p=Params(),mode='ledger',delay=1):
    units=[sleeve(bars(s),start,p,mode,delay) for s in names]
    dates=units[0][0]
    if any(u[0]!=dates for u in units):
        raise ValueError('calendar mismatch')
    curve=[mean(values)*1e6 for values in zip(*(u[1] for u in units))]
    metrics=calc_metrics(curve,dates)
    rf=(1+p.cash_annual_rate)**(1/365)-1
    excess=[b/a-1-rf for a,b in zip(curve,curve[1:])]
    metrics['sharpe']=math.sqrt(365)*mean(excess)/stdev(excess) if stdev(excess) else None
    fills=[(sym,*trade) for sym,u in zip(names,units) for trade in u[2]]
    return metrics,curve,fills


def main():
    out=DATA_DIR.parent
    with (out/'audit_v31.csv').open('w',newline='') as f,(out/'fills_v31.csv').open('w',newline='') as g:
        w,t=csv.writer(f),csv.writer(g)
        w.writerow('symbol start end mode fee risk cash_rate delay final cagr drawdown sharpe closed violations worst_sleeve'.split())
        t.writerow('run symbol entry_signal buy_date open_buy fraction width exit_signal sell_date open_sell trade_return sleeve_effect'.split())
        configs=[(m,Params(),1) for m in ('hold','ledger','tight')]
        for names,start in [((s,),d) for s,d in [('BTC','2020-08-01'),('ETH','2020-08-01'),('SOL',START),('PAXG','2025-12-20')]]+[(SYMS,START)]:
            if names==SYMS:
                configs.extend([('ledger',Params(cash_annual_rate=.035),1),
                                ('ledger',Params(max_risk_per_trade=.05),1),
                                ('ledger',Params(cost_one_way=.003),1),('ledger',Params(),2),
                                ('tight',Params(cost_one_way=.003),1),('tight',Params(),2)])
            for mode,p,delay in configs:
                m,_,fills=portfolio(names,start,p,mode,delay)
                effects=[r[-1] for r in fills]
                key=['+'.join(names),start,END,mode,p.cost_one_way,p.max_risk_per_trade,p.cash_annual_rate,delay]
                w.writerow(key+[m[k] for k in ('end','cagr','mdd','sharpe')]+[len(fills),
                           sum(x < -p.max_risk_per_trade for x in effects),min(effects,default=None)])
                t.writerows([['|'.join(map(str,key)),*r] for r in fills])


if __name__=='__main__':
    main()
