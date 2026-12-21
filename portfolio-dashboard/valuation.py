import datetime as dt,math
extra=['usQQQ','usNVDL','usBWET','sz159781']
base={'usQQQ':640.57,'usNVDL':9.69,'usBWET':694.62,'sz159781':0.737}
mapping={'标普 500':'us.INX','纳斯达克 100':'usQQQ','科创创业 50 ETF':'sz159781','英伟达 2× 做多 ETF':'usNVDL','海力士':'KRUSD','台积电':'usTSM','英伟达':'usNVDA','海力士 3× 做多':'KRUSD','BWET 3× 空':'usBWET'}
legs={}  # Optional custom option legs: {'Name': ('YYYY-MM-DD', strike, premium, side)}
dates=sorted(set(z[0] for z in legs.values()))
def price(s,k):
 if k=='KRUSD':return s['q']['KR'][0]*s['r']['KRW']/s['r']['USD']
 return s['q'][k][0]
def update(prev,x):
 for a in x['a']:
  k=mapping.get(a[1])
  if not k or (len(a)>8 and a[8]) or a[0]=='已平仓':continue
  rate=price(x,k)/price(prev,k)
  if a[0]=='指数基金' and k.startswith('us'):rate*=x['r']['USD']/prev['r']['USD']
  if a[0]=='合约' and a[6]:
   n=round(a[6]*rate,7)
   a[4]=round(a[4]+(n-a[6])*(-1 if k=='usBWET' else 1),7);a[6]=n
  elif a[3]!=None:
   n=round(a[3]*rate,7)
   a[4]=round(a[4]+n-a[3],7);a[3]=n
def reference(query,d):
 u=f'https://api.exchange.coinbase.com/products/ETH-USD/candles?granularity=60&start={d}T07:30:00Z&end={d}T08:00:00Z'
 start=int(dt.datetime.fromisoformat(d+'T07:30:00+00:00').timestamp())
 bars={int(x[0]):float(x[4]) for x in query(u)}
 vals=[bars[i] for i in range(start,start+1800,60)]
 if not all(math.isfinite(x) and x>0 for x in vals):raise ValueError('ETH')
 return round(sum(vals)/30,6)
def settle(x,d,v):
 if d not in dates or not v:return
 for a in x['a']:
  if a[0]!='ETH 期权' or a[1] not in legs:continue
  expiry,k,p,side=legs[a[1]]
  if d!=expiry:continue
  a[4]=round((max(0,side*(v-k))-p)*side*a[5],6)
  a[3]=0
 x.setdefault('settled',{})[d]=v
