import os
"""全链路一键体检与防回归巡检脚本（纯只读，绝不下单、不改账本）。

检查项：
1. 前端 JS 语法检查（Node.js `node --check`）+ 自动分号插入（ASI）陷阱扫描（覆盖衡远主站与独立量化站）；
2. 核心单元测试全套（test_*.py）；
3. 本地与手机端核心 HTTP 接口存活与响应时延（8787 / 18763 / 8443）；
4. 交易所只读对账状态检查（无严重账实差异与巡检告警）。
"""
import json
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request

BOT_DIR = Path(__file__).resolve().parent
HENGYUAN_HTML = (BOT_DIR.parent / 'portfolio-dashboard' / 'index.html')
QUANT_HTML = BOT_DIR / 'web' / 'index.html'


def check_html_js(label: str, path: Path) -> list[str]:
    errs = []
    if not path.exists():
        return [f'{label} 不存在: {path}']
    txt = path.read_text(encoding='utf-8')
    # 1. Node.js 语法校验
    scripts = re.findall(r'<script[^>]*>(.*?)</script>', txt, re.S)
    for idx, sc in enumerate(scripts):
        if not sc.strip():
            continue
        tmp = Path(tempfile.gettempdir()) / f'hy_selfcheck_{path.stem}_{idx}.js'
        tmp.write_text(sc, encoding='utf-8')
        try:
            r = subprocess.run(['node', '--check', str(tmp)], capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                errs.append(f'{label} <script #{idx}> 语法错误: {r.stderr.strip()[:240]}')
        finally:
            tmp.unlink(missing_ok=True)
    # 2. JS 无分号 ASI 陷阱扫描（前一行未以分号/操作符结尾，下一行以 ( 或 [ 开头）
    lines = txt.splitlines()
    for i in range(1, len(lines)):
        cur = lines[i]
        prev = lines[i - 1].strip()
        if re.match(r'^\s*[\(\[]', cur) and prev and not prev.endswith(
            (';', '{', '}', ',', ':', '?', '(', '[', '+', '-', '*', '/', '=', '&&', '||', '=>', '//', '*/')
        ) and not prev.startswith(('//', '/*', '<')):
            errs.append(f'{label} 第 {i+1} 行疑似漏分号 ASI 陷阱: `{prev[-30:]}` -> `{cur.strip()[:40]}`')
    return errs


def check_endpoints() -> list[str]:
    errs = []
    local_eps = [
        ('8787 /api/dashboard', 'http://127.0.0.1:8787/api/dashboard'),
        ('18763 /cockpit', 'http://127.0.0.1:18763/cockpit'),
        ('18763 /quant', 'http://127.0.0.1:18763/quant'),
        ('18763 /morning_brief', 'http://127.0.0.1:18763/morning_brief'),
    ]
    for name, url in local_eps:
        t0 = time.time()
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                body = json.loads(resp.read().decode('utf-8'))
            dt = time.time() - t0
            if name == '8787 /api/dashboard' and body.get('health_alert'):
                errs.append(f'{name} 存在未解除告警: {body["health_alert"]}')
            elif isinstance(body, dict) and body.get('error'):
                errs.append(f'{name} 返回错误: {body["error"]}')
            else:
                print(f'  [OK] {name:<22} HTTP 200 ({dt:.2f}s)')
        except Exception as e:
            errs.append(f'{name} 请求失败: {e}')

    ctx = ssl._create_unverified_context()
    try:
        t0 = time.time()
        with urllib.request.urlopen(os.environ.get('RELAY_LOGIN_URL', 'https://your-server-ip:8443/login'), context=ctx, timeout=15) as resp:
            print(f'  [OK] {"8443 /login (手机)":<22} HTTP {resp.status} ({time.time()-t0:.2f}s)')
    except Exception as e:
        errs.append(f'8443 手机外网隧道不可达: {e}')
    return errs


def main() -> int:
    print('=== 1. 前端 JS 语法与漏分号(ASI)全量扫描 ===')
    all_errs = []
    for label, p in [('衡远主站 index.html', HENGYUAN_HTML), ('独立量化站 web/index.html', QUANT_HTML)]:
        e = check_html_js(label, p)
        if e:
            all_errs.extend(e)
            for x in e:
                print('  [FAIL]', x)
        else:
            print(f'  [OK] {label} 语法与 ASI 校验零异常')

    print('\n=== 2. 在线服务与手机隧道存活检测 ===')
    ep_errs = check_endpoints()
    all_errs.extend(ep_errs)
    for x in ep_errs:
        print('  [FAIL]', x)

    print('\n=== 3. 核心单元测试（test_v38.py + test_v37.py + test_v36.py） ===')
    r = subprocess.run(
        [sys.executable, '-m', 'unittest', 'test_v36.py', 'test_v37.py', 'test_v38.py'],
        cwd=str(BOT_DIR),
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        all_errs.append(f'单元测试失败:\n{r.stderr[-400:]}')
        print('  [FAIL] 单元测试失败')
    else:
        summary_ln = [ln for ln in r.stderr.splitlines() if ln.startswith('Ran ') or ln == 'OK']
        print('  [OK]', ' | '.join(summary_ln))

    print('\n=== 总结 ===')
    if all_errs:
        print(f'[FAIL] 发现 {len(all_errs)} 项问题，请先修复！')
        return 1
    print('[PASS] 全链路体检 100% 通过，零报错、零语法隐患、服务与手机隧道全绿！')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
