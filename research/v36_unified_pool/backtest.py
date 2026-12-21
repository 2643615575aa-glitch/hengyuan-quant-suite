"""V3.6 offline research. No broker, network, or writes to earlier versions."""
import sys,csv,math
from pathlib import Path
from datetime import date
from statistics import mean
from functools import lru_cache

ROOT=Path(__file__).resolve().parent
sys.dont_write_bytecode=True
sys.path.insert(0,str(ROOT.parent/'v35'))
import research as old
START=old.START

@lru_cache(None)
def load():
    data={s:old.load_bars(s) for s in old.NAMES}
    return data,old.inputs(data),old.build_cov_matrices(data,old.NAMES)

def strength(book,periods=(30,90,180)):
    """Cross-sectional fractional midrank, 0 weakest, 1 strongest."""
    days=sorted(set.intersection(*(set(x) for x in book.values())))
    if any((date.fromisoformat(b)-date.fromisoformat(a)).days!=1 for a,b in zip(days,days[1:])):
        raise ValueError('missing date')
    out={}
    for i in range(max(periods),len(days)):
        d=days[i]
        acc=dict.fromkeys(book,0.)
        for h in periods:
            r={s:b[d][1]/b[days[i-h]][1]-1 for s,b in book.items()}
            for s,x in r.items():
                acc[s]+=sum((x>y)+.5*(x==y) for k,y in r.items() if k!=s)/((len(r)-1)*len(periods))
        out[d]=acc
    return out

def simulate(book,cov,ranks,start,end=old.END_DATE,tilt=1.,fee=.0015,capital=1e6,filters=None):
    if not -1<=tilt<=1 or not 0<=fee<1 or capital<=0:
        raise ValueError('invalid settings')
    dates=sorted(d for d in ranks if start<=d<=end)
    if dates[0]!=start or dates[-1]!=end:
        raise ValueError('window or warmup')
    cash=capital
    ref={s:b[start][1] for s,b in book.items()}
    n=len(book)
    lots={}; pending={}; fills=[]; nav=[]; allocations=[]; skips=[]
    for day in dates:
        # Orders use yesterday's free cash only. No reliance on same-open sale proceeds.
        for s,(signal,budget,width) in pending.items():
            op=book[s][day][0]
            spec=(filters or {}).get(s,old.Filter())
            if budget==0:
                q=lots[s][0]
                if not spec.size(q,op):
                    skips.append((day,s,'exit_blocked'))
                    continue
                lots.pop(s)
                cash+=q*op*(1-fee)
                side='sell'
            else:
                assert s not in lots
                q=spec.size(budget/((1+fee)*op),op)
                if not q or not spec.can_exit(q,op,width):
                    skips.append((day,s,'entry_floor'))
                    continue
                cash-=q*op*(1+fee)
                lots[s]=(q,op*(1-width))
                side='buy'
            assert cash>=-1e-6
            fills.append((signal,day,s,side,q,op,q*op,q*op*fee))
        retry=set(pending)&set(lots)
        retry={s for s in retry if not pending[s][1]}
        pending={}
        total=cash+sum(q*book[s][day][1] for s,(q,_) in lots.items())
        nav.append((day,total,cash))
        live=[0.]*n; new=[0.]*n; entries={}
        for j,(s,bars) in enumerate(book.items()):
            _,c,ma,a=bars[day]
            if s in lots:
                q,stop=lots[s]
                ref[s]=max(ref[s],c)
                stop=max(stop,ref[s]-4*a)
                lots[s]=(q,stop)
                if c<=stop or s in retry:
                    pending[s]=(day,0.,0.)
                    ref[s]=c
                else:
                    live[j]=q*c/total
                continue
            ref[s]=min(ref[s],c)
            width=3*a/c
            if c>ma and c>=ref[s]+3*a and 0<width<=.30:
                ref[s]=c
                loss=1-(1-width)*(1-fee)/(1+fee)
                mult=1+tilt*(ranks[day][s]-.5)
                budget=total/n*mult*min(1.,.10/loss)
                entries[s]=(budget,width,mult)
                new[j]=budget/((1+fee)*total)
        if entries:
            requested=sum(x[0] for x in entries.values())
            k=min(max(0,cash)/requested,old.space(live,new,cov[day],.40))
            for s,(budget,width,mult) in entries.items():
                allocations.append((day,s,ranks[day][s],mult,budget,k,budget*k))
                if k>0:
                    pending[s]=(day,budget*k,width)
                else:
                    skips.append((day,s,'no_capacity'))
    metric=old.calc_metrics([r[1] for r in nav],dates)
    metric.update(end=nav[-1][1],orders=len(fills),fees=sum(x[-1] for x in fills),
                  closes=sum(x[3]=='sell' for x in fills),adjustments=0)
    return metric,fills,nav,allocations,skips

def save(name,cols,rows):
    with (ROOT/(name+'.csv')).open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.writer(f);w.writerow(cols.split());w.writerows(rows)

def main():
    data,book,cov=load()
    ranks=strength(book)
    rows=[]
    keys='end total_ret cagr mdd sharpe orders closes adjustments fees'
    for years,(_,start) in enumerate(old.WINDOWS,1):
        for fee in (.0015,.003):
            def record(label,m):
                rows.append([years,start,fee,label]+[m[k] for k in keys.split()])
            m,st,_=old.run_v34(data,old.NAMES,cov,start,3,4,1000,fee)
            m.update(st,adjustments=st['orders']-st['opens']-st['closes'])
            record('V3.1',m)
            record('V3.5',old.simulate(book,cov,start,fee=fee)[0])
            for label,tilt in [('pool',0),('V3.6',1)]:
                m,f,nav,a,b=simulate(book,cov,ranks,start,tilt=tilt,fee=fee)
                record(label,m)
                if tilt and fee==.0015:
                    save(f'orders_{years}y','signal date symbol side quantity price amount fee',f)
                    if years==5:
                        save('nav','day equity cash',nav)
                        save('allocation','signal symbol strength multiplier requested scale approved',a)
                        save('skipped','date symbol reason',b)
    save('results','years start fee model '+keys,rows)
    for r in rows:
        if r[2]==.0015 or r[0]==5:
            print(*r[:4],*[round(x,4) for x in r[4:]])

if __name__=='__main__':
    main()
