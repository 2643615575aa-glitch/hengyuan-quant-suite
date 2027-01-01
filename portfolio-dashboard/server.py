import extras,re,ai_parser,cockpit
import ledger
import analytics5
import quarterly
import disclosures
import valuation as val
import copy,datetime as dt,json,math,sqlite3,threading,time,logging,requests,concurrent.futures,webbrowser,sys,os
from pathlib import Path
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from logging.handlers import RotatingFileHandler
root=Path(__file__).resolve().parent
data=Path(os.environ.get('PORTFOLIO_DATA_DIR') or (Path(os.environ.get('LOCALAPPDATA', str(Path.home())))/'HengyuanPortfolio'))
data.mkdir(exist_ok=True)
logging.basicConfig(handlers=[RotatingFileHandler(data/'service.log',maxBytes=500000,backupCount=2,encoding='utf8')],level=logging.INFO,format='%(asctime)s %(message)s')
url='http://127.0.0.1:18763'
lock=threading.RLock()
busy=threading.Lock()
day=dt.timedelta(days=1)
date=dt.date.fromisoformat
def now():return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
def pack(x):return json.dumps(x,ensure_ascii=False,allow_nan=False,separators=(',',':'))
def query(u):
 r=requests.get(u,timeout=(5,12));r.raise_for_status();return r.json()
codes=['sz002415','sz002532','sh600150','sh000300','usNDX','us.INX','usTSM','usNVDA']
def history(k,n,begin):
 if k=='KR':
  a=query(f'https://m.stock.naver.com/api/stock/000660/price?pageSize={min(n,100)}&page=1')
  return [(k,x['localTradedAt'][:10],float(x['closePrice'].replace(',',''))) for x in a]
 if k=='FX':
  a=query(f'https://api.frankfurter.dev/v1/{begin}..?base=USD&symbols=CNY,KRW')['rates']
  return [(c,d,r['CNY'] if c=='USD' else r['CNY']/r['KRW']) for d,r in a.items() for c in ['USD','KRW']]
 a=query(f'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={k},day,,,{n},')['data'][k]['day']
 return [(k,x[0],float(x[2])) for x in a]
def connection():
 return sqlite3.connect(data/'portfolio.sqlite3',timeout=10)
def read(c):
 row=c.execute('select rev,book,msg from state').fetchone()
 return row[0],json.loads(row[1]),row[2]
def write(c,b,msg):
 c.execute('update state set book=?,msg=?,rev=rev+1',(pack(b),msg))
def init():
 with connection() as c:
  c.execute('create table if not exists state(rev integer,book text,msg text)')
  c.execute('create table if not exists quotes(k text,d text,v real,primary key(k,d))')
  c.execute('create table if not exists backups(d text primary key,book text)')
  if not c.execute('select count(*) from state').fetchone()[0]:
   c.execute('insert into state values(1,?,?)',((root/'seed.json').read_text(encoding='utf8'),'首次同步中'))
def replay(b,prices,today):
 h=b['h'];first=min(h);d=date(first);last=h[first]
 for snap in h.values():
  for k,v in val.base.items():snap['q'].setdefault(k,[v,'2026-12-11'])
 while d<today:
  d+=day;s=str(d)
  old=h.get(s,{})
  if old and 'manual' not in old:
   last=old;continue
  x=copy.deepcopy(last);x['manual']=old.get('manual',{})
  for k,v in prices.get(s,{}).items():
   if k=='ETH':continue
   if k in ('USD','KRW'):
    if k=='USD' and x['r']['U']==x['r']['USD']:x['r']['U']=v
    x['r'][k]=v
   for a in x['a']:
    if len(a)>8 and a[8]==k and a[5] and a[3]!=None:
     nv=round(v*a[5],6);a[4]=round(a[4]+nv-a[3],6);a[3]=nv
   x['q'][k]=[v,s]
  val.update(last,x)
  m=x['manual']
  for i in sorted(map(int,m.get('rows',{}))):
   row=m['rows'][str(i)]
   if i<len(x['a']):x['a'][i]=row
   else:x['a'].append(row)
  if 'size' in m:x['a']=x['a'][:m['size']]
  x['r'].update(m.get('rates',{}))
  val.settle(x,s,b.get('expiryPrice',{}).get(s) or prices.get(s,{}).get('ETH'))
  h[s]=last=x
def sync():
 if not busy.acquire(False):return
 try:
  with connection() as c:
   book=read(c)[1];sym=dict(book.get('symbols',{}))
   latest=max(book['h'])
   for a in ledger.derived(book).get(latest,book['h'][latest])['a']:
    if a[0] not in ('美股','A 股'):continue
    if a[1] in ('谷歌','谷歌A','Google','Alphabet'):sym.setdefault(a[1],'usGOOGL')
    if len(a)>8 and a[8] and re.fullmatch('us[A-Z]{1,8}|s[hz][0-9]{6}',a[8]):sym.setdefault(a[1],a[8])
  for code in set(sym.values()):
   if re.fullmatch('us[A-Z]{1,8}',code):quarterly.companies[code[2:]]=('stocks/'+code[2:].lower(),'USD')
   elif re.fullmatch('s[hz][0-9]{6}',code):quarterly.companies[code[2:]]=('quote/'+('sha/' if code.startswith('sh') else 'she/')+code[2:],'CNY')
  disclosures.custom=list(set(sym.values()))
  threading.Thread(target=analytics5.refresh,args=(data,),daemon=True).start()
  threading.Thread(target=quarterly.refresh,args=(data,),daemon=True).start()
  threading.Thread(target=disclosures.refresh,args=(data,),daemon=True).start()
  t=now();today=t.date()
  with connection() as c:
   _,b,_=read(c)
   begin=max(date(min(b['h']))-7*day,today-365*day)
   n=min(500,max(30,(today-begin).days+5))
   known={x[0] for x in c.execute("select d from quotes where k='ETH'")}
  extras.tick()
  threading.Thread(target=extras.flows,daemon=True).start()
  with connection() as c:custom=list(read(c)[1].get('symbols',{}).values())
  good=[];bad=[]
  for d in val.dates:
   if d not in known and not b.get('expiryPrice',{}).get(d) and (str(today)>d or str(today)==d and t.hour>=16):
    try:good.append(('ETH',d,val.reference(query,d)))
    except Exception:bad.append('ETH '+d);logging.exception('ETH reference')
  with concurrent.futures.ThreadPoolExecutor(5) as pool:
   tasks={pool.submit(history,k,n,begin):k for k in codes+val.extra+custom+['KR','FX']}
   for f,k in tasks.items():
    try:
     result=f.result()
     if not result:raise ValueError('empty')
     for sym,d,v in result:
      if not math.isfinite(v) or v<=0:continue
      limit=today-(day if sym.startswith('us') or t.hour<(20 if sym=='KR' else 16) else dt.timedelta())
      if date(d)<=limit:good.append((sym,d,v))
    except Exception as e:bad.append(k);logging.warning('%s %s',k,e)
  with lock,connection() as c:
   c.executemany('insert or replace into quotes values(?,?,?)',good)
   _,b,_=read(c);p={}
   for k,d,v in c.execute('select k,d,v from quotes'):p.setdefault(d,{})[k]=v
   c.execute('insert or ignore into backups values(?,?)',(str(today),pack(b)))
   c.execute('delete from backups where d<?',(str(today-30*day),))
   for k,v in val.base.items():
    if k not in p.get('2026-12-11',{}):p.setdefault('2026-12-11',{})[k]=v
   replay(b,p,today)
   msg=t.strftime('%Y-%m-%d %H:%M')+' 检查 · '+('未获取 '+', '.join(bad) if bad else '公开行情已检查')+' · 缺价沿用上次记录'
   if pack(b)!=pack(read(c)[1]):write(c,b,msg)
   else:c.execute('update state set msg=?',(msg,))
   logging.info(msg+' quotes=%s',len(good))
 except Exception:logging.exception('sync')
 finally:busy.release()
_brief_fail_day=''
_brief_fail_cnt=0
def _maybe_send_daily_brief(t):
 """每日 08:15（北京时间）自动推送一次精简晨报：仅在真正投递成功后写当日标记，遇网络抖动自动重试（最多 3 次）。"""
 global _brief_fail_day,_brief_fail_cnt
 if t.hour<8 or (t.hour==8 and t.minute<15):return
 flag=data/'last_brief_day.txt'
 today_s=str(t.date())
 if flag.exists() and flag.read_text(encoding='utf8').strip()==today_s:return
 if _brief_fail_day!=today_s:_brief_fail_day=today_s;_brief_fail_cnt=0
 if _brief_fail_cnt>=3:return
 try:
  with connection() as c:_,b,_=read(c)
  res=cockpit.send_morning_brief(b)
  if res.get('sent'):
   flag.write_text(today_s,encoding='utf8')
   _brief_fail_cnt=0
  else:
   _brief_fail_cnt+=1
  logging.info('morning_brief sent=%s err=%s try=%s',res.get('sent'),res.get('errors'),_brief_fail_cnt)
 except Exception:
  _brief_fail_cnt+=1
  logging.exception('morning_brief')
def worker():
 prev=None
 while True:
  t=now();slot=(t.date(),t.hour,t.minute//30)
  if slot!=prev or (data/'refresh.flag').exists():
   (data/'refresh.flag').unlink(missing_ok=True)
   sync();prev=slot
  _maybe_send_daily_brief(t)
  time.sleep(45)
def validate(b):
 for key in ('transactions','diary','watchlist'):
  for x in b.get(key,[]):
   assert isinstance(x,dict) and all(isinstance(x.get(k),str) for k in ['name','note','date'])
   if key=='transactions':
    assert x['cur'] in ('CNY','USD','U','KRW') and all(type(x[k]) in (float,int) for k in ['qty','price','amount','fee','fund'])

 for d,v in b.get('expiryPrice',{}).items():
  assert d in val.dates and type(v) in (float,int) and 0<v<1e8 and now().replace(tzinfo=None)>=dt.datetime.fromisoformat(d+'T16:00')
 assert 0<len(b['h'])<=20000 and type(b['goal']) in (int,float)
 for d,s in b['h'].items():
  assert str(date(d))==d and date(d)<=now().date()
  for k in ['CNY','USD','KRW','U']:assert type(s['r'][k]) in (float,int) and s['r'][k]>0
  for k in codes+['KR','USD','KRW']:
   v,t=s['q'][k];assert type(v) in (float,int) and str(date(t))==t
  for a in s['a']:
   assert len(a)>=5 and a[2] in ['CNY','USD','U','KRW'] and type(a[4]) in (int,float)
   assert all(x is None or type(x) in (int,float) for x in a[3:8])
 pack(b)
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def reply(self,v,status=200,html=False):
  body=v if html else pack(v).encode()
  self.send_response(status);self.send_header('Content-Type',('text/html' if html else 'application/json')+'; charset=utf-8')
  self.send_header('Cache-Control','no-store');self.send_header('X-Frame-Options','DENY');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
 def do_GET(self):
  if self.headers.get('Host')!=url[7:]:return self.reply({},403)
  if self.path.split('?')[0]=='/':return self.reply((root/'index.html').read_bytes(),html=True)
  if self.path=='/extras':
   out=extras.info();out['quotes']=list(quarterly.companies);return self.reply(out)
  if self.path in ['/manifest.webmanifest','/icon.png','/sw.js']:
   body=(root/self.path[1:]).read_bytes()
   self.send_response(200);self.send_header('Content-Type',{'/manifest.webmanifest':'application/manifest+json','/icon.png':'image/png','/sw.js':'application/javascript'}[self.path]);self.end_headers();return self.wfile.write(body)
  if self.path=='/factors':
   f=data/'factors.json'
   return self.reply(json.loads(f.read_bytes()) if f.exists() else {})
  if self.path=='/excel':
   with connection() as c:export=read(c)[1]
   export['h'].update(ledger.derived(export));payload=analytics5.excel(export)
   self.send_response(200);self.send_header('Content-Type','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');self.send_header('Cache-Control','no-store');self.send_header('Content-Disposition','attachment; filename=Portfolio.xlsx');self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload);return
  if self.path=='/quarterly':
   file=data/'quarterly.json'
   return self.reply(json.loads(file.read_bytes()) if file.exists() else {})
  if self.path=='/news':
   file=data/'disclosures.json'
   return self.reply(json.loads(file.read_bytes()) if file.exists() else dict(rows=[],failed=[]))
  if self.path.startswith('/cockpit'):
   try:
    force=('refresh=1' in self.path)
    fast=('fast=1' in self.path)
    with connection() as c:_,b,_=read(c)
    return self.reply(cockpit.build_cockpit(b,include_v38=not fast,force_v38=force))
   except Exception as e:
    logging.exception('cockpit')
    return self.reply({'error':f'驾驶舱加载失败：{e}'},500)
  if self.path=='/morning_brief':
   try:
    with connection() as c:_,b,_=read(c)
    title,text=cockpit.build_morning_brief(b)
    return self.reply({'ok':True,'title':title,'text':text})
   except Exception as e:return self.reply({'ok':False,'error':str(e)},500)
  if self.path.startswith('/quant_backtest'):
   try:
    qstr=self.path.split('?',1)[1] if '?' in self.path else ''
    r=requests.get(f'http://127.0.0.1:8787/api/backtest?{qstr}',timeout=(3,60))
    return self.reply(r.json(),r.status_code)
   except Exception:return self.reply({'error':'本机量化回测服务未启动（127.0.0.1:8787）'},503)
  if self.path in ('/quant','/quant_refresh'):
   try:
    ep='refresh' if self.path=='/quant_refresh' else 'dashboard'
    r=requests.get(f'http://127.0.0.1:8787/api/{ep}',timeout=(3,30))
    return self.reply(r.json(),r.status_code)
   except Exception:return self.reply({'error':'本机量化监控服务未启动（127.0.0.1:8787）'},503)
  if self.path=='/state':
   with connection() as c:r,b,m=read(c)
   return self.reply(dict(rev=r,book=b,positions=ledger.derived(b),msg=m,busy=busy.locked()))
  self.reply({},404)
 def do_POST(self):
  if self.headers.get('Host')!=url[7:] or self.headers.get('Origin')!=url or self.headers.get('Content-Type')!='application/json':return self.reply({},403)
  if self.path=='/sync':
   threading.Thread(target=sync,daemon=True).start();return self.reply({})
  if self.path=='/send_brief':
   try:
    with connection() as c:_,b,_=read(c)
    return self.reply(cockpit.send_morning_brief(b))
   except Exception as e:
    logging.exception('send_brief')
    return self.reply({'ok':False,'error':f'晨报发送失败：{e}'},500)
  if self.path=='/quant_cashflow':
   try:
    size=int(self.headers.get('Content-Length') or 0);assert 0<size<65536
    raw=self.rfile.read(size)
    r=requests.post('http://127.0.0.1:8787/api/cashflow',data=raw,headers={'Content-Type':'application/json'},timeout=(3,15))
    return self.reply(r.json(),r.status_code)
   except Exception as e:
    return self.reply({'ok':False,'error':f'量化出入金登记失败：{e}'},503)
  if self.path in ['/restorePreview','/ocr','/ai_parse','/ai_review']:
   try:
    size=int(self.headers['Content-Length']);assert 0<size<16000000
    x=json.loads(self.rfile.read(size))
    if self.path=='/ocr':return self.reply({'text':extras.ocr(x['image'])})
    if self.path=='/ai_parse':
     with connection() as c:_,b,_=read(c)
     return self.reply(ai_parser.parse_trade(b,x.get('text',''),x.get('today') or str(now().date())))
    if self.path=='/ai_review':
     return self.reply(ai_parser.review_portfolio(x.get('text','')))
    return self.reply(extras.restore(x['date']))
   except Exception as e:
    logging.exception('post %s',self.path)
    return self.reply({'ok':False,'error':f'处理失败：{e}'},400)
  if self.path!='/save':return self.reply({},404)
  try:
   size=int(self.headers['Content-Length']);assert 0<size<32000000
   obj=json.loads(self.rfile.read(size));b=obj['book'];validate(b)
   with lock,connection() as c:
    r,old,m=read(c)
    if obj['rev']!=r:return self.reply({},409)
    symbols=b.get('symbols',{})
    if len(symbols)>60 or any(not re.fullmatch(r'us[A-Z]{1,8}|s[hz][0-9]{6}',v) for v in symbols.values()):raise ledger.Invalid('股票代码格式不正确')
    if obj.get('restore'):extras.archive(c,True)
    b['changes']=(old.get('changes',[])+[dict(time=now().strftime('%Y-%m-%d %H:%M'),keys=[k for k in set(b)|set(old) if b.get(k)!=old.get(k)],restore=bool(obj.get('restore')))])[-200:]
    for d,s in b['h'].items():
     if s==old['h'].get(d):continue
     if obj.get('restore') or d==min(b['h']):s.pop('manual',None);continue
     before=old['h'].get(d) or old['h'][max(k for k in old['h'] if k<d)]
     meta=copy.deepcopy(old['h'].get(d,{}).get('manual',{}))
     if len(s['a'])!=len(before['a']) or ('manual' not in before and d in old['h']):
      meta['size']=len(s['a']);meta['rows']={str(i):a for i,a in enumerate(s['a'])}
     else:
      for i,a in enumerate(s['a']):
       if a!=before['a'][i]:meta.setdefault('rows',{})[str(i)]=a
     for k,v in s['r'].items():
      if v!=before['r'][k]:meta.setdefault('rates',{})[k]=v
     s['manual']=meta
    c.execute('insert or replace into backups values(?,?)',('manual',pack(old)))
    if b.get('expiryPrice')!=old.get('expiryPrice'):
     prices={}
     for k,d,v in c.execute('select k,d,v from quotes'):prices.setdefault(d,{})[k]=v
     replay(b,prices,now().date())
    ledger.derived(b)
    write(c,b,m)
   self.reply({'rev':r+1})
  except ledger.Invalid as e:return self.reply({'error':str(e)},422)
  except Exception:logging.exception('save');self.reply({},400)
if __name__=='__main__':
 # A second shortcut must not start another sync worker on Windows.
 ThreadingHTTPServer.allow_reuse_address=False
 try:server=ThreadingHTTPServer(('127.0.0.1',18763),Handler)
 except OSError:
  if '--open' in sys.argv:webbrowser.open(url)
  sys.exit()
 init()
 try:
  import mobile
  mobile.start()
 except Exception:logging.exception('mobile service startup')
 threading.Thread(target=worker,daemon=True).start()
 if '--open' in sys.argv:webbrowser.open(url)
 server.serve_forever()
