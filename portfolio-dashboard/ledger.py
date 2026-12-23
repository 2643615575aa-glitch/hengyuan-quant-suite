"""Materialize portfolio snapshots from unchanged market baselines and dated fills."""
import copy,datetime,math
from valuation import legs,mapping,price
class Invalid(ValueError): pass
def need(condition,msg):
 if not condition:raise Invalid(msg)
def tag(row):
 return (row[1],row[2])
def field(row,i):
 return row[i] if i<len(row) else None
def setfield(row,i,v):
 while len(row)<=i:row.append(None)
 row[i]=v
def quote(x,a):
 code=field(a,8) or mapping.get(a[1])
 if code=='KRUSD':return price(x,code)
 if code in x['q']:return x['q'][code][0]
def open_position(a,x,t):
 cat,n,c,v,p=a[:5];q=field(a,5);fut=cat=='合约';opt=cat=='ETH 期权'
 side=-1 if (opt and '卖' in n) or (fut and '空' in n) else 1
 estimate=False
 if opt:
  need(n in legs,'暂无该期权的合约参数')
  cost=legs[n][2];mark=cost+side*p/q
 elif fut:
  mark=923.49 if '海力士' in n else quote(x,a)
  margin=field(a,7)
  if not q and not a[6]:
   return dict(q=0,c=0,mark=t.get('price') or mark or 0,g=p,side=side,fut=True,opt=False,estimate=False,cat=cat,margin=margin or 0)
  need(mark and a[6]!=None,'缺少合约参考价或敞口')
  q=q or t.get('opening') or a[6]/mark
  estimate=not field(a,5) and not t.get('opening')
  mark=a[6]/q if q else mark
  cost=mark-side*p/q if q else 0
 else:
  if not q and v:
   q=t.get('opening')
   if not q and n in ('台积电','英伟达') and quote(x,a):
    q=v/quote(x,a);estimate=True
   need(q and q>0,'该持仓只有市值，请在本次流水填写成交前持有数量。')
  q=q or 0
  mark=v/q if q else (quote(x,a) if field(a,8) else None)
  cost=(v-p)/q if q else 0
 if t.get('unitCost') is not None:cost=t['unitCost']
 return dict(q=q,c=cost,mark=mark,g=round(p-side*((mark or 0)-cost)*q,8),side=side,fut=fut,opt=opt,estimate=estimate,cat=cat,margin=field(a,7) if fut else None)
def derived(book):
 events={}
 for t in book.get('transactions',[]):
  if not t.get('linked'):continue
  if t['type'] not in ('买入','卖出','期初持仓','分红','费用','全平'):continue
  need(t['date'] in book['h'],'该交易日尚无持仓快照，请先记录该日快照。')
  events.setdefault(t['date'],[]).append(t)
 if not events:return {}
 positions={};result={};prev=None
 for d,src in sorted(book['h'].items()):
  if d<min(events):continue
  snap=copy.deepcopy(src);rows=snap['a']
  for key,z in positions.items():
   a=next((r for r in rows if tag(r)==key),None)
   if not a:
    a=copy.deepcopy(z['row']);rows.append(a)
   if z.get('custom'):
    a[8]=z['custom']
    if quote(snap,a) and snap['q'][a[8]][1]>=z['since']:z['mark']=quote(snap,a)
   elif not z['opt']:
    old=quote(prev,a);new=quote(snap,a)
    if old and new:
     z['mark']*=new/old
     if z['cat']=='指数基金' and mapping.get(a[1],'').startswith('us'):z['mark']*=snap['r']['USD']/prev['r']['USD']
   z['row']=a
  for t in events.get(d,[]):
   n,c=t['name'].strip(),t['cur'];key=(n,c);typ=t['type'];qty=t['qty'];px=t['price'];fee=t['fee']+t['fund']
   need(n and math.isfinite(fee),'请选择标的')
   if typ in ('买入','卖出','期初持仓'):need(qty>0 and px>0,'成交数量及单价必须为正数')
   for k in ('opening','unitCost'):
    if t.get(k)!=None:need(type(t[k]) in (int,float) and t[k]>0,'期初数量与成本应大于零')
   if t.get('margin')!=None:need(type(t['margin']) in (int,float) and t['margin']>=0,'保证金不能为负数')
   if typ=='全平':
    candidates=[a for a in rows if tag(a)==key]
    need(len(candidates)==1 and math.isfinite(t['amount']),'无法确定平仓标的或净额')
    a=candidates[0];z=positions.get(key)
    need(z['q']>0 if z else a[0]!='已平仓' and any(field(a,j) for j in [3,5,6]),'没有未平持仓')
    if a[0]=='ETH 期权':need(a[9][:10] not in snap.get('settled',{}),'期权已结算')
    if not z:
     opt=a[0]=='ETH 期权';fut=a[0]=='合约'
     side=-1 if opt and n.startswith('卖') or fut and '空' in n else 1
     z=positions[key]=dict(cat=a[0],opt=opt,fut=fut,side=side,g=0,row=a,estimate=False,margin=0 if fut else None)
    z.update(g=(0 if t.get('total') else z['g'])+t['amount'],q=0,c=0,mark=0,traded=True)
    if z['fut']:z['margin']=0
    continue
   if key not in positions:
    matches=[r for r in rows if tag(r)==key]
    need(len(matches)<=1,'标的名称重复，请先区分账户')
    if not matches:
     need(not any(r[1]==n for r in rows),'币种与现有持仓不一致')
     cat=t.get('category') or {'CNY':'A 股','U':'其他','USD':'美股','KRW':'韩股'}[c]
     need(cat in ('A 股','指数基金','美股','韩股','其他','合约'),'请指定现货或合约品类')
     is_short_fut=cat=='合约' and '空' in n
     need(typ in ('买入','期初持仓') or (is_short_fut and typ=='卖出'),'该标的没有可用持仓')
     a=(['合约',n,c,None,0,0,0,t.get('margin') or 0,'','流水创建'] if cat=='合约' else [cat,n,c,0,0,0,None,None,'','流水创建'])
     rows.append(a)
    else:a=matches[0]
    need(a[0]!='已平仓','已归档的历史损益不参与交易')
    if typ=='期初持仓':t={**t,'opening':qty,'unitCost':px}
    z=positions[key]=open_position(a,snap,t);z['row']=a
   else:z=positions[key];a=z['row']
   if not z['opt'] and not z['fut'] and n in book.get('symbols',{}):
    z['custom']=book['symbols'][n];setfield(a,8,z['custom']);z['since']=d
   if z['opt']:need(d<legs[n][0] or (d==legs[n][0] and d not in snap.get('settled',{})),'期权已到期，请核对成交日期')
   if typ in ('分红','费用'):
    z['g']+=(t['amount'] if typ=='分红' else 0)-fee
    continue
   if typ=='期初持仓' and z['q']:
    need(abs(qty-z['q'])<1e-7 and not z.get('traded'),'已有数量，请勿重复录入期初仓位')
    z['c']=px;z['g']=a[4]-z['side']*(z['mark']-px)*qty-fee;z['traded']=True;continue
   add=(typ=='买入')==(z['side']==1) or typ=='期初持仓'
   if (not z['q'] and not field(a,8)) or not z['mark'] or (not quote(snap,a) and not z['opt']):z['mark']=px
   if z.get('custom'):z['mark']=px
   if add:
    prev_q=z['q']
    z['c']=(z['q']*z['c']+qty*px+fee*z['side'])/(z['q']+qty);z['q']+=qty
    if z['fut'] and t.get('margin') is not None:
     z['margin']=t['margin'] if prev_q<1e-8 else (z.get('margin') or 0)+t['margin']
   else:
    need(qty<=z['q']+1e-8,n+' 卖出或平仓数量超过现有持仓')
    z['g']+=z['side']*(px-z['c'])*qty-fee;z['q']=max(0,z['q']-qty)
    if z['q']<1e-8:
     z['q']=z['c']=0
     if z['fut']:z['margin']=0
   z['traded']=True
  for key,z in positions.items():
   a=z['row'];q=z['q'];m=z['mark'] or 0
   if z['opt']:
    exp,strike,_,side=legs[key[0]];settle=snap.get('settled',{}).get(exp)
    if settle and q:
     z['g']+=side*(max(0,side*(settle-strike))-z['c'])*q
     z['q']=q=z['c']=0
    a[3]=None if q else 0
   elif z['fut']:
    setfield(a,6,round(q*m,7))
    if z.get('margin') is not None:setfield(a,7,round(z['margin'],7) if q else 0)
   else:a[3]=round(q*m,7)
   setfield(a,5,round(q,9))
   a[4]=round(z['g']+z['side']*(m-z['c'])*q,7)
   if not q:
    a[0]='已平仓'
    if z['fut']:setfield(a,7,0)
   else:a[0]=z['cat']
   setfield(a,10,dict(cost=z['c'],real=z['g'],est=z['estimate'],mark=m,fut=z['fut']))
  result[d]=snap;prev=snap
 return result
