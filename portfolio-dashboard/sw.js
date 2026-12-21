self.addEventListener('install',()=>self.skipWaiting())
self.addEventListener('activate',event=>event.waitUntil(self.clients.claim()))
self.addEventListener('fetch',event=>{
 const r=event.request
 if(r.mode!=='navigate'||r.method!=='GET'||new URL(r.url).origin!==self.location.origin)return
 event.respondWith((async()=>{
  try{const response=await fetch(r,{cache:'no-store'});if(response.status<500)return response}catch{}
  return new Response('<!doctype html><html lang="zh"><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>衡远资本</title><body style="background:#10292e;color:white;font:16px/1.7 system-ui;padding:20vh 8vw"><small style="color:#dfc48f;letter-spacing:3px">HENGYUAN CAPITAL</small><h1>暂时无法连接</h1><p>请检查手机网络，并确认电脑已登录、联网且没有休眠。</p><a style="color:#9ce1cd" href="/">重新连接 →</a></body></html>',{status:503,headers:{'Content-Type':'text/html;charset=utf-8','Cache-Control':'no-store'}})
 })())
})
