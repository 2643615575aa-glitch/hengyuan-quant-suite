import requests,re,html,datetime,json,concurrent.futures,logging,threading,math
lock=threading.Lock()
companies={'海康威视':('quote/she/002415','CNY'),'天山铝业':('quote/she/002532','CNY'),'中国船舶':('quote/sha/600150','CNY'),'SK 海力士':('quote/krx/000660','KRW'),'台积电':('quote/tpe/2330','TWD'),'英伟达':('stocks/nvda','USD')}
metrics=['Revenue','Operating Income','Net Income','Operating Margin','Profit Margin','Operating Cash Flow','Free Cash Flow','Gross Margin']
def fetch(name):
 code,currency=companies[name]
 url='https://stockanalysis.com/'+code+'/financials/?p=quarterly'
 res=requests.get(url,timeout=15);res.raise_for_status();t=res.content.decode()
 if 'millions '+currency not in t.lower().replace(currency.lower(),currency):raise ValueError('currency '+name)
 table={}
 for r in re.findall(r'<tr\b.*?</tr>',t,re.S):
  a=[html.unescape(re.sub('<[^>]*>','',x)).strip() for x in re.findall(r'<t[hd]\b[^>]*>(.*?)</t[hd]>',r,re.S)]
  if not a:continue
  key=re.split(r'\s{2,}',a[0])[0]
  if key in ['Fiscal Quarter','Period Ending']+metrics:table[key]=a[1:]
 def number(x):
  try:
   v=float(x.replace(',','').replace('%','').replace('−','-'))
   return v if math.isfinite(v) else None
  except ValueError:return None
 rows=[]
 for j,q in enumerate(table['Fiscal Quarter'][:16]):
  if not re.fullmatch('Q[1-4] 20[0-9]{2}',q):continue
  end=datetime.datetime.strptime(table['Period Ending'][j].split("'")[1][3:].strip(),'%b %d, %Y').date().isoformat()
  vs=[number(table[k][j]) if len(table.get(k,[]))>j else None for k in metrics]
  if vs[0] is None:continue
  rows.append([q,end,*vs])
 if len(rows)<4 or any(all(x[i] is None for x in rows) for i in range(2,8)):raise ValueError(str(list(table)))
 return dict(rows=rows[::-1],currency=currency,url=url)
def usd(new,old):
 cur=new['currency']
 if cur not in ('TWD','KRW'):return new
 rates=dict(old.get('rates',{}))
 missing=[row[1] for row in new['rows'] if row[1] not in rates]
 if missing:
  first=datetime.date.fromisoformat(min(missing))
  start=first.replace(month=((first.month-1)//3)*3+1,day=1)
  url=f'https://api.frankfurter.dev/v2/rates?from={start}&to={max(missing)}&base=USD&quotes=KRW,TWD'
  res=requests.get(url,timeout=25);res.raise_for_status()
  daily={x['date']:float(x['rate']) for x in res.json() if x['quote']==cur and x['base']=='USD'}
  for end in missing:
   d=datetime.date.fromisoformat(end)
   begin=d.replace(month=((d.month-1)//3)*3+1,day=1)
   values=[v for k,v in daily.items() if str(begin)<=k<=end and math.isfinite(v) and v>0]
   if len(values)<55:raise ValueError('Insufficient FX '+end)
   rates[end]=sum(values)/len(values)
 for row in new['rows']:
  for j in (2,3,4,7,8):
   if row[j] is not None:row[j]/=rates[row[1]]
 new.update(currency='USD',original=cur,rates=rates)
 return new
def refresh(data):
 if not lock.acquire(False):return
 try:
  f=data/'quarterly.json'
  out=json.loads(f.read_bytes()) if f.exists() else dict(series={})
  out['failed']=[]
  with concurrent.futures.ThreadPoolExecutor(3) as pool:
   for n,job in [(n,pool.submit(fetch,n)) for n in companies]:
    try:
     new=usd(job.result(),out['series'].get(n,{}))
     if n in out['series'] and new['rows'][-1][1]<out['series'][n]['rows'][-1][1]:raise ValueError('stale data')
     out['series'][n]=new
    except Exception:logging.exception(n);out['failed'].append(n)
  import outlook
  with concurrent.futures.ThreadPoolExecutor(3) as pool:
   for n,future in [(n,pool.submit(outlook.annual,n)) for n in out['series']]:
    try:out.setdefault('guidance',{})[n]=future.result()
    except Exception:logging.warning('Consensus unavailable %s',n)
    try:
     c=out['series'][n];c['outlook']=outlook.forecast(n,c,out.get('guidance',{}).get(n))
    except Exception:logging.exception('outlook '+n)
  out['checked']=datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
  tmp=f.with_suffix('.tmp');tmp.write_text(json.dumps(out,ensure_ascii=False),encoding='utf8');tmp.replace(f)
  return out
 finally:lock.release()
