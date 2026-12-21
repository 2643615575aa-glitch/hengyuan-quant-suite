import statistics as st,datetime,re,html,requests
from quarterly import companies
notes={
'海康威视':('国信证券 · 2026-10-24','https://data.eastmoney.com/report/zw_stock.jshtml?infocode=AP202610241830879509','全年归母净利预测 184.6 亿元，减前三季 129.11 亿元，作为净利润近似参考。'),
'天山铝业':('东吴证券 · 2026-10-22','https://pdf.dfcfw.com/pdf/H3_AP202610221830813274_1.pdf','全年收入预测 355.64 亿元，减前三季营收。'),
'中国船舶':('东吴证券 · 2026-11-02','https://pdf.dfcfw.com/pdf/H3_AP202611031831339421_1.pdf','全年收入预测 1,880.07 亿元，减前三季营收。'),
'SK 海力士':('未来资产证券 · 2026-10-29','https://securities.miraeasset.com/bbs/download/2148103.pdf?attachmentId=2148103','第四季收入 135.2 万亿韩元，营业利润率 79.9%。'),
'台积电':('高盛研报转述 · 2026-12','https://www.aicoin.com/en/article/562261','公司前 11 个月营收 50,475.2 亿新台币，加高盛预估 12 月营收 5,725.92 亿，减前三季营收。'),
'英伟达':('国新证券周报 · 2026-11-23','https://pdf.dfcfw.com/pdf/H3_AP202612081832479845_1.pdf#page=13','采用研报引用的公司指引中值 1,300 亿美元，非券商独立预测。')}
def annual(n):
 u='https://stockanalysis.com/'+companies[n][0]+'/forecast/'
 r=requests.get(u,timeout=10);r.raise_for_status()
 t=' '.join(html.unescape(re.sub('<[^>]*>',' ',r.content.decode())).split())
 m=re.search(r'Revenue Forecast Chart Revenue (20\d\d) .{0,100}?Avg ([\d.,]+)([TBM])',t)
 if not m:raise ValueError('no forecast')
 return [int(m[1]),float(m[2].replace(',',''))*{'T':1e6,'B':1e3,'M':1}[m[3]],u,str(datetime.date.today())]
def forecast(n,c,consensus):
 rows=c['rows'];q,yr=rows[-1][0].split();q=int(q[1]);year=int(yr)+(q==4);target=f'Q{q%4+1} {year}'
 fx=lambda r:c.get('rates',{}).get(r[1],1)
 rate=fx(rows[-1])
 rev=[r[2]*fx(r) for r in rows]
 def clamp(x,a,b):return min(b,max(a,x))
 def trend(a):
  if len(a)<5:return a[-1]
  seq=st.median(a[i]/a[i-1] for i in [-1,-2,-3])
  seasonal=st.median(a[i]/a[i-1] for i in range(len(a)-4,0,-4))
  return a[-1]*clamp(.6*seq+.4*seasonal,.65,1.45)
 model=trend(rev);prior=sum(rev[-q:]) if q!=4 else 0
 inst=None;broker=None;cite=None
 if consensus and consensus[0]==year:
  remain=consensus[1]-prior
  hist=rev[-4:];inst=remain*hist[0]/sum(hist[:4-q%4]) if remain>0 else None
 if target==('Q4 2027' if n=='英伟达' else 'Q4 2026'):
  cite=notes.get(n)
  broker={'中国船舶':188007-prior,'天山铝业':35564-prior,'SK 海力士':135200000,'台积电':5620112-prior,'英伟达':130000}.get(n)
 refs=[i for i in (inst,broker) if i and i>0]
 revenue=(.4*model+.6*st.mean(refs) if refs else model)/rate
 def margin(j):
  recent=[r[j]/r[2] for r in rows[-4:] if r[j]!=None]
  similar=[r[j]/r[2] for r in rows[-4::-4] if r[j]!=None]
  if not recent:return None
  return .60*recent[-1]+.20*st.median(recent)+.20*st.median(similar or recent)
 op=margin(3);net=margin(4);oc=margin(7);free=margin(8)
 if cite and n=='SK 海力士':op=.6*op+.4*.799
 if cite and n=='海康威视':net=.6*net+.4*5549/revenue
 gross=st.median(r[9] for r in rows[-4:] if r[9]!=None)
 return dict(period=target,anchor=rows[-1][1],rate=rate,values=[revenue,op*revenue,net*revenue,op*100,net*100,oc*revenue if oc!=None else None,free*revenue if free!=None else None,gross],model=model/rate,consensus=consensus if inst else None,implied=inst/rate if inst else None,broker=broker/rate if broker else None,cite=cite)
