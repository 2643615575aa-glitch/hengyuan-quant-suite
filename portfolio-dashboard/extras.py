from pathlib import Path
import json,datetime,os,re,sqlite3,logging,requests,threading,subprocess,base64,tempfile
home=Path(__file__).parent
data=Path(os.environ.get('PORTFOLIO_DATA_DIR') or (Path(os.environ.get('LOCALAPPDATA', str(Path.home())))/'HengyuanPortfolio'))
folder=home.parent/'02-数据备份'/'每日账本'
lock=threading.Lock()
def archive(c,force=False):
 with lock:
  folder.mkdir(exist_ok=True,parents=True)
  now=datetime.datetime.now()
  path=folder/(now.strftime('%Y-%m-%d_%H%M%S%f' if force else '%Y-%m-%d')+'.sqlite3')
  if not path.exists():
   tmp=path.with_suffix('.tmp')
   with sqlite3.connect(tmp) as dest:
    c.backup(dest)
    assert dest.execute('pragma integrity_check').fetchone()==('ok',)
   dest.close();tmp.replace(path)
def tick():
 try:
  with sqlite3.connect(data/'portfolio.sqlite3') as c:archive(c)
  f=data/'quarterly.json'
  if f.exists():
   with sqlite3.connect(data/'research.db') as c:
    c.execute('create table if not exists forecasts(name,period,stamp,rev,actual,primary key(name,period))')
    for n,a in json.loads(f.read_bytes())['series'].items():
     q=a.get('outlook')
     if q:c.execute('insert or ignore into forecasts values(?,?,?,?,NULL)',(n,q['period'],str(datetime.date.today()),q['values'][0]))
     for row in a['rows']:c.execute('update forecasts set actual=? where name=? and period=?',(row[2],n,row[0]))
 except Exception:logging.exception('archive')
def info():
 out={'dates':sorted([x.stem for x in folder.glob('*.sqlite3')],reverse=True),'history':[],'flows':[]}
 try:
  with sqlite3.connect(data/'research.db') as c:out['history']=c.execute('select * from forecasts order by stamp desc').fetchall()
 except sqlite3.Error:pass
 f=data/'flows.json'
 if f.exists():out['flows']=json.loads(f.read_bytes())
 return out
def flows():
 try:
  a=requests.get('https://m.stock.naver.com/api/stock/000660/trend?pageSize=60&page=1',timeout=7).json()
  v=lambda x:float(x.replace(',',''))
  rows=[[i['bizdate'],v(i['foreignerPureBuyQuant'])*v(i['closePrice']),v(i['organPureBuyQuant'])*v(i['closePrice'])] for i in a]
  f=data/'flows.json';tmp=f.with_suffix('.part');tmp.write_text(json.dumps(rows));tmp.replace(f)
 except Exception:logging.exception('flow')
def restore(key):
 if not re.fullmatch(r'\d{4}-\d\d-\d\d(_\d{12})?',key):raise ValueError()
 path=folder/(key+'.sqlite3')
 if not path.is_file():raise ValueError()
 with sqlite3.connect(path) as c:
  return json.loads(c.execute('select book from state').fetchone()[0])
def ocr(raw):
 buf=base64.b64decode(raw,validate=True)
 if not buf.startswith(b'\x89PNG\r\n\x1a\n') or int.from_bytes(buf[16:20],'big')*int.from_bytes(buf[20:24],'big')>16000000:raise ValueError()
 with tempfile.TemporaryDirectory() as d:
  path=Path(d)/'shot.png';path.write_bytes(buf)
  return subprocess.check_output(['powershell.exe','-NoProfile','-NonInteractive','-File',str(home/'ocr.ps1'),str(path)],timeout=25,creationflags=subprocess.CREATE_NO_WINDOW).decode('utf8').strip()
