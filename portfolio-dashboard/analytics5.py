from quarterly import companies
import requests,json,datetime,html,re,math,logging,threading,concurrent.futures,time
from io import BytesIO
guard=threading.Lock()
fields={'ratios':['PE Ratio','PB Ratio','PS Ratio','PEG Ratio','Return on Equity (ROE)','Return on Invested Capital (ROIC)','Market Capitalization'],'income-statement':['Research & Development'],'balance-sheet':['Inventory','Total Liabilities','Total Assets'],'cash-flow-statement':['Capital Expenditures']}
def fetch(n,k):
 url='https://stockanalysis.com/'+companies[n][0]+('/' if k=='calendar' else '/financials/'+k+'/?p=quarterly')
 res=requests.get(url,timeout=14);res.raise_for_status()
 t=res.content.decode();tab={}
 for rr in re.findall(r'<tr\b.*?</tr>',t,re.S):
  a=[html.unescape(re.sub('<[^>]*>','',x)).strip() for x in re.findall(r'<t[hd]\b[^>]*>(.*?)</t[hd]>',rr,re.S)]
  if a:tab[re.split(r'\s{2,}',a[0])[0]]=a[1:]
 if k=='calendar':
  out={}
  for key in ('Earnings Date','Ex-Dividend Date'):
   try:out[key]=datetime.datetime.strptime(tab[key][0],'%b %d, %Y').date().isoformat()
   except (KeyError,IndexError,ValueError):pass
  return out
 out={}
 for i,q in enumerate(tab['Fiscal Quarter']):
  if not re.fullmatch('Q[1-4] 20[0-9]{2}',q):continue
  out[q]={}
  for m in fields[k]:
   try:
    x=float(tab[m][i].replace(',','').replace('%','').replace('−','-'))
    if math.isfinite(x):out[q][m]=x
   except (KeyError,ValueError,IndexError):pass
 if not any(out.values()):raise ValueError(n+k)
 return out
def refresh(data):
 if not guard.acquire(False):return
 try:
  path=data/'factors.json'
  if path.exists() and 'calendar' in json.loads(path.read_bytes())['series'].get('英伟达',{}) and time.time()-path.stat().st_mtime<10000:return
  data=json.loads(path.read_bytes()) if path.exists() else dict(series={})
  data['errors']=[]
  with concurrent.futures.ThreadPoolExecutor(3) as pool:
   for n,k,f in [(n,k,pool.submit(fetch,n,k)) for n in companies for k in [*fields,'calendar']]:
    try:data['series'].setdefault(n,{})[k]=f.result()
    except Exception:data['errors'].append(n+' '+k);logging.exception(n+k)
  data['checked']=datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
  tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf8');tmp.replace(path)
 finally:guard.release()
def excel(b):
 import xlsxwriter
 buf=BytesIO()
 w=xlsxwriter.Workbook(buf,{'in_memory':True,'strings_to_urls':False,'strings_to_formulas':False})
 header=w.add_format({'bg_color':'#12584F','font_color':'white','bold':True})
 def tab(name,head,rows):
  s=w.add_worksheet(name)
  s.write_row(0,0,head.split(),header)
  for i,row in enumerate(rows,1):s.write_row(i,0,row)
  s.freeze_panes(1,0);s.autofilter(0,0,max(1,len(rows)),len(head.split())-1)
  s.set_column(0,len(head.split())-1,22)
 h=b['h'];d=max(h)
 tab('持仓 '+d,'分类 标的 币种 市值 累计损益 数量 敞口 保证金 代码 备注',[row[:10] for row in h[d]['a']])
 def total(s,j):return sum((a[j] or 0)*s['r'][a[2]] for a in s['a'])
 tab('历史快照','日期 已知市值人民币 累计损益人民币',[[k,total(h[k],3),total(h[k],4)] for k in sorted(h)])
 tab('流水','日期 类型 标的 数量 单价 币种 手续费 资金费 金额 备注',[[x.get(k) for k in 'date type name qty price cur fee fund amount note'.split()] for x in b.get('transactions',[])])
 tab('日志','日期 标的 内容',[[x['date'],x['name'],x['note']] for x in b.get('diary',[])])
 w.close();return buf.getvalue()

