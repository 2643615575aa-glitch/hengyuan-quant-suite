import requests,json,re,html,datetime,concurrent.futures,logging,threading,xml.etree.ElementTree as ET
from urllib.parse import urlsplit
names=['海康威视','天山铝业','中国船舶','SK 海力士','台积电','英伟达']
lock=threading.Lock()
def get(u):
 r=requests.get(u,timeout=(5,14),headers={'User-Agent':'PortfolioReader/1.0 personal desktop'})
 r.raise_for_status();return r.content
def item(i,d,t,u,report,source):
 assert urlsplit(u).scheme=='https' and urlsplit(u).hostname in ('www.sec.gov','news.skhynix.com','blogs.nvidia.com','nvidianews.nvidia.com','data.eastmoney.com')
 return [names[i],d[:10],html.unescape(t),u,'财报' if report else '公告',source]
def cn(i,k=None):
 k=k or ['002415','002532','600150'][i]
 a=json.loads(get('https://np-anotice-stock.eastmoney.com/api/security/ann?sr=-1&page_size=100&page_index=1&ann_type=A&stock_list='+k))['data']['list']
 for x in a:
  t=x['title'].split(':',1)[-1]
  yield item(i,x['notice_date'],t,'https://data.eastmoney.com/notices/detail/'+k+'/'+x['art_code']+'.html',bool(re.search(r'年(第?[一二三四1234]季度|半年(度)?|年度|年)报告(全文|（修订版）)?$',t)) or bool(re.search(r'年(年度|半年度)报告$',t)),'东方财富')
def korea():
 for x in json.loads(get('https://news.skhynix.com/wp-json/wp/v2/posts?per_page=100&categories=4&_fields=title,date,link')):
  t=x['title']['rendered']
  yield item(3,x['date'],t,x['link'],'financial results' in t.lower(),'SK hynix')
custom=[]
def extra(code):
 if code.startswith('us'):
  tickers=json.loads(get('https://www.sec.gov/files/company_tickers.json'))
  k=next(str(r['cik_str']) for r in tickers.values() if r['ticker']==code[2:])
  for row in sec(5,k):row[0]=code[2:];yield row
 else:
  for row in cn(0,code[2:]):row[0]=code[2:];yield row
def sec(i,k=None):
 k=k or ['1046179','1045810'][i-4]
 a=json.loads(get('https://data.sec.gov/submissions/CIK'+k.zfill(10)+'.json'))['filings']['recent']
 for j,f in enumerate(a['form']):
  if f not in ['10-Q','10-K','8-K','20-F','6-K','DEF 14A','10-Q/A','10-K/A','20-F/A','6-K/A','8-K/A']:continue
  n=a['primaryDocument'][j];ac=a['accessionNumber'][j]
  report=f.startswith(('10-','20-')) or 'tsm-fs' in n
  title={'10-Q':'季度报告','10-K':'年度报告','20-F':'年度报告','8-K':'重大事项披露','DEF 14A':'股东大会委托书'}.get(f,'公司公告')
  for part,label in [('tsm-fs','财务报表'),('revenue','月度营收'),('dividend','股息调整'),('board','董事会决议'),('monthend','月度公告')]:
   if part in n:title=label
  if '2.02' in a['items'][j]:title='业绩公告'
  if report:title+=' · '+a['reportDate'][j]
  yield item(i,a['filingDate'][j],title+'  '+f,'https://www.sec.gov/Archives/edgar/data/'+k+'/'+ac.replace('-','')+'/'+ac+'-index.htm',report,'SEC')
def nv():
 from email.utils import parsedate_to_datetime
 for x in ET.fromstring(get('https://nvidianews.nvidia.com/releases.xml')).findall('.//item'):
  t=x.findtext('title')
  if 'blogs.nvidia.com' in x.findtext('link'):continue
  yield item(5,parsedate_to_datetime(x.findtext('pubDate')).date().isoformat(),t,x.findtext('link'),'financial results' in t.lower(),'NVIDIA')
def refresh(data):
 if not lock.acquire(False):return
 try:
  path=data/'disclosures.json'
  old=json.loads(path.read_bytes()) if path.exists() else {'rows':[]}
  rows={x[3]:x for x in old['rows']};fail=[]
  jobs=[(cn,(i,),names[i]) for i in range(3)]+[(korea,(),names[3]),(sec,(4,),names[4]),(sec,(5,),names[5])]
  jobs.extend((extra,(code,),code) for code in custom)
  with concurrent.futures.ThreadPoolExecutor(4) as pool:
   for future,label in [(pool.submit(list,fn(*args)),label) for fn,args,label in jobs]:
    try:
     a=future.result()
     if not a:raise ValueError('empty')
     rows.update({x[3]:x for x in a})
    except Exception:fail.append(label);logging.exception(label)
  out=dict(rows=sorted(rows.values(),key=lambda x:x[1],reverse=True),checked=datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),failed=fail)
  tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(out,ensure_ascii=False),encoding='utf8');tmp.replace(path)
  return out
 finally:lock.release()
