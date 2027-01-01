import os,sys,threading,subprocess,json,secrets,time,ctypes,re,collections,io,base64
from pathlib import Path
data=Path(os.environ.get('PORTFOLIO_DATA_DIR') or (Path(os.environ.get('LOCALAPPDATA', str(Path.home())))/'HengyuanPortfolio'))
sys.path.insert(0,str(data/'mobilelib'))
from flask import Flask,request,redirect,abort,Response,render_template_string
from werkzeug.security import generate_password_hash,check_password_hash
from waitress import create_server
import requests,qrcode,qrcode.image.svg
local=Flask('setup',static_folder=None)
gate=Flask('gateway',static_folder=None)
config=data/'mobile.bin'
sess_file=data/'sessions.bin'
SESSION_TTL_LONG=2592000   # 信任此设备：30 天免重登
SESSION_TTL_SHORT=43200    # 临时登录：12 小时
import atexit
admin='http://127.0.0.1:18766'
origin='http://127.0.0.1:18763'
state={'url':'','status':'等待配置','child':None}
devices={};auth={};sessions={};attempts=collections.deque()
guard=threading.RLock()
class Blob(ctypes.Structure):
 _fields_=[('length',ctypes.c_uint32),('ptr',ctypes.c_void_p)]
def crypt(raw,decrypt=False):
 buf=ctypes.create_string_buffer(raw)
 a=Blob(len(raw),ctypes.addressof(buf));b=Blob()
 api=ctypes.windll.crypt32
 fn=api.CryptUnprotectData if decrypt else api.CryptProtectData
 if not fn(ctypes.byref(a),None,None,None,None,1,ctypes.byref(b)):raise ctypes.WinError()
 try:return ctypes.string_at(b.ptr,b.length)
 finally:ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(b.ptr))
def _save_sessions():
 try:
  now_t=time.time()
  alive={k:v for k,v in sessions.items() if v>now_t}
  payload=json.dumps({'sessions':alive,'devices':{k:devices.get(k,['','']) for k in alive}}).encode()
  tmp=sess_file.with_suffix('.tmp');tmp.write_bytes(crypt(payload));tmp.replace(sess_file)
 except Exception:pass
def _load_sessions():
 if not sess_file.exists():return
 try:
  raw=json.loads(crypt(sess_file.read_bytes(),True))
  now_t=time.time()
  for k,exp in raw.get('sessions',{}).items():
   if exp>now_t:
    sessions[k]=exp
    devices[k]=raw.get('devices',{}).get(k,['',''])
 except Exception:pass
def _cleanup_stale_tunnels():
 """清理遗留的僵尸 ssh.exe 隧道，避免旧进程占用阿里云 19865 端口导致新隧道失败并触发 403。"""
 try:
  subprocess.run(
   ['powershell','-NoProfile','-WindowStyle','Hidden','-Command',
    "Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" | Where-Object { $_.CommandLine -like '*19865:127.0.0.1:18765*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"],
   stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
   creationflags=subprocess.CREATE_NO_WINDOW,timeout=8
  )
 except Exception:pass
def stop_child():
 child=state.get('child')
 if child and child.poll() is None:child.terminate()
atexit.register(stop_child)
def worker():
 cmd=['ssh.exe','-NT','-i',str(data/'ecs_relay'),'-o','UserKnownHostsFile='+str(data/'ecs_hosts'),'-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes','-o','BatchMode=yes','-o','ConnectTimeout=10','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3','-o','ExitOnForwardFailure=yes','-R','127.0.0.1:19865:127.0.0.1:18765',os.environ.get('RELAY_TARGET','relay-user@your-server-ip')]
 while True:
  if not auth.get('enabled'):time.sleep(1);continue
  try:
   state.update(status='正在连接阿里云…',url='')
   _cleanup_stale_tunnels()
   time.sleep(1)
   c=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
   state['child']=c
   time.sleep(3)
   if c.poll() is None and auth.get('enabled'):
    state.update(url=os.environ.get('RELAY_PUBLIC_URL','https://your-server-ip:8443'),status='阿里云 · 扫码后输入手机访问密码')
    while auth.get('enabled') and state['url'] and c.poll() is None:time.sleep(1)
  except OSError:pass
  finally:
   state['url']=''
   stop_child()
   if auth.get('enabled'):state['status']='连接中断，正在重试'
  time.sleep(5)
style="""<!doctype html><html lang=zh><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover"><title>衡远资本 · 个人工作台</title><style>*{box-sizing:border-box}body{margin:0;min-height:100dvh;display:grid;place-items:center;padding:20px;font:15px/1.6 -apple-system,BlinkMacSystemFont,"SF Pro Display","PingFang SC","Microsoft YaHei",sans-serif;color:#0f172a;background:radial-gradient(60% 45% at 10% 0%,rgba(186,230,253,.48),transparent 70%),radial-gradient(50% 45% at 92% 10%,rgba(167,243,208,.45),transparent 72%),linear-gradient(155deg,#eaf2f8 0%,#f7fafc 48%,#eafbf3 100%)}main{width:min(420px,100%);background:rgba(255,255,255,.88);backdrop-filter:blur(22px);-webkit-backdrop-filter:blur(22px);border:1px solid rgba(255,255,255,.96);border-radius:28px;padding:30px 26px;box-shadow:0 20px 48px rgba(15,23,42,.09),0 2px 8px rgba(15,23,42,.04)}h2{margin:0 0 6px;font-size:22px;font-weight:800;letter-spacing:-.02em}input,button{width:100%;font-family:inherit;font-size:15px;padding:13px 15px;margin:8px 0 14px;transition:all .16s ease}input{border:1px solid rgba(15,23,42,.12);border-radius:14px;background:rgba(255,255,255,.95);color:#0f172a}input:focus{outline:none;border-color:#10b981;box-shadow:0 0 0 3px rgba(16,185,129,.18)}button{border:none;border-radius:999px;font-weight:700;color:#fff;background:#0f172a;cursor:pointer;box-shadow:0 10px 24px rgba(15,23,42,.18)}button:hover{background:#1e293b;transform:translateY(-1px)}p,small{color:#64748b;font-size:13px}a{color:#059669;font-weight:600;overflow-wrap:anywhere}img{display:block;margin:14px auto;width:210px;border-radius:16px;padding:8px;background:#fff;box-shadow:0 6px 20px rgba(15,23,42,.06)}</style><main>"""
def headers(r):
 r.headers.update({'Cache-Control':'no-store','X-Frame-Options':'DENY','Referrer-Policy':'same-origin','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})
 return r
local.after_request(headers);gate.after_request(headers)
setup_nonce=secrets.token_urlsafe(32)
@local.before_request
def onlylocal():
 if request.host!=admin[7:]:abort(403)
 if request.method=='POST':
  if not secrets.compare_digest(request.form.get('nonce','').encode(),setup_nonce.encode()):
   return redirect('/?reload=1',303)
  if request.headers.get('Origin') not in (None,'null',admin):abort(403)
@local.route('/',methods=['GET','POST'])
def setup():
 error='设置页面已更新，请重新填写并保存。' if request.args.get('reload') else ''
 if request.method=='POST':
  pw=request.form.get('pw','');action=request.form.get('action')
  if action=='save' and (len(pw)<12 or pw!=request.form.get('confirm')):error='请设置至少 12 位的独立密码，两次输入需一致。'
  elif action=='stop' or action=='save':
   new=dict(auth,enabled=False) if action=='stop' else dict(enabled=True,password=generate_password_hash(pw))
   tmp=config.with_suffix('.tmp');tmp.write_bytes(crypt(json.dumps(new).encode()));tmp.replace(config)
   auth.update(new);sessions.clear();devices.clear();_save_sessions();state.update(url='',status='配置已保存' if new['enabled'] else '已暂停')

   return redirect('/')
 u=state['url'];qr=''
 if u:
  b=io.BytesIO();qrcode.make(u,image_factory=qrcode.image.svg.SvgPathImage).save(b);qr=base64.b64encode(b.getvalue()).decode()
 return render_template_string(style+"""<h2>手机访问 · 本机设置</h2><p>{{status}}</p>{% if u %}<a href="{{u}}">{{u}}</a><img src="data:image/svg+xml;base64,{{qr}}">{% elif enabled and not error and not edit %}<meta http-equiv=refresh content=6>{% endif %}
 {% if enabled %}<form method=post><input type=hidden name=nonce value="{{nonce}}"><button name=action value=stop>暂停外网访问并退出登录</button></form><a href="/?edit=1">修改密码</a>{% endif %}
 {% if not enabled or error or edit %}
 <form method=post autocomplete=off><input type=hidden name=nonce value="{{nonce}}"><label>自定手机登录密码（至少 12 位）<input type=password name=pw minlength=12 required autocomplete=new-password></label><input type=password name=confirm placeholder="重复登录密码" required autocomplete=new-password><p>{{error}}</p><button name=action value=save>保存并开启手机访问</button></form>{% endif %}<small>此页仅本机可见。登录密码只保存哈希。你的阿里云服务器将中转登录和账本流量，请勿复用其他账户密码。</small></main>""",nonce=setup_nonce,status=state['status'],u=u,qr=qr,edit=request.args.get('edit'),error=error,enabled=auth.get('enabled'))
@gate.before_request
def check():
 if not state['url'] or not auth.get('enabled') or 'https://'+request.host!=state['url']:abort(403)
 if request.method=='POST' and request.headers.get('Origin')!=state['url']:abort(403)
 if request.path in ['/login','/manifest.webmanifest','/icon.png','/sw.js']:return
 if sessions.get(request.cookies.get('__Host-portfolio',''),0)<time.time():
  return redirect('/login') if request.path=='/' else ('',401)
@gate.route('/login',methods=['GET','POST'])
def login():
 msg=''
 if request.method=='POST':
  with guard:
   t=time.time()
   while attempts and attempts[0]<t-300:attempts.popleft()
   if len(attempts)>=10:return '尝试次数过多，5 分钟后重试',429
   attempts.append(t)
   if check_password_hash(auth['password'],request.form.get('pw','')):
    attempts.clear();sid=secrets.token_urlsafe(36)
    vals=request.form.getlist('remember')
    remember=(not vals) or ('1' in vals)
    ttl=SESSION_TTL_LONG if remember else SESSION_TTL_SHORT
    sessions[sid]=t+ttl;devices[sid]=[time.strftime('%m-%d %H:%M')+(' · 30天' if remember else ' · 12时'),request.user_agent.string[:140]]
    _save_sessions()
    res=redirect('/');res.set_cookie('__Host-portfolio',sid,max_age=ttl,secure=True,httponly=True,samesite='Lax');return res
   msg='登录密码不正确'
 return render_template_string(style+'<h2>登录投资工作台</h2><p>输入电脑上设置的手机访问密码</p><form method=post><input name=pw type=password autocomplete=current-password required placeholder="访问密码"><label style="display:flex;align-items:center;gap:8px;font-size:13px;color:#475569;margin:2px 0 14px;cursor:pointer"><input type=hidden name=remember value=0><input type=checkbox name=remember value=1 checked style="width:auto;margin:0;accent-color:#059669"> 信任此设备（30 天免重新输入密码，可随时远程踢出）</label><button>登录</button>{{msg}}</form></main>',msg=msg)
@gate.route('/logout',methods=['POST'])
def logout():
 sid=request.cookies.get('__Host-portfolio','')
 sessions.pop(sid,None);devices.pop(sid,None);_save_sessions();return redirect('/login')
@gate.route('/',defaults={'path':''},methods=['GET','POST'])
@gate.route('/<path:path>',methods=['GET','POST'])
def proxy(path):
 if path=='restorePreview':abort(403)
 if path=='devices':
  cur=request.cookies.get('__Host-portfolio')
  if request.method=='POST' and request.is_json:
   for k in list(sessions):
    if k!=cur:sessions.pop(k,None);devices.pop(k,None)
   _save_sessions()
  return {'list':[[k==cur,*devices.get(k,['',''])] for k,v in list(sessions.items()) if v>time.time()]}

 if path not in (['save','sync','ocr','restorePreview','ai_parse','ai_review','send_brief','quant_cashflow'] if request.method=='POST' else ['','extras','manifest.webmanifest','icon.png','sw.js','state','excel','quarterly','news','factors','quant','quant_refresh','quant_backtest','cockpit','morning_brief']):abort(404)
 if request.method=='POST' and not request.is_json:abort(415)
 qs=('?'+request.query_string.decode('utf-8')) if request.query_string else ''
 try:r=requests.request(request.method,origin+'/'+path+qs,data=request.get_data(),headers={'Content-Type':'application/json','Origin':origin},timeout=60,allow_redirects=False)
 except requests.RequestException:return '本机账本暂时未启动',503
 res=Response(r.content,status=r.status_code,content_type=r.headers.get('Content-Type'))
 if 'Content-Disposition' in r.headers:res.headers['Content-Disposition']=r.headers['Content-Disposition']
 return res
def start():
 if config.exists():auth.update(json.loads(crypt(config.read_bytes(),True)))
 _load_sessions()
 servers=[create_server(a,host='127.0.0.1',port=p,threads=4,max_request_body_size=32000000) for a,p in [(gate,18765),(local,18766)]]
 for srv in servers:threading.Thread(target=srv.run,daemon=True).start()
 threading.Thread(target=worker,daemon=True).start()
if __name__=='__main__':
 start()
 while True:time.sleep(60)
