"""专属固定节点代理上下文管理器：仅在机器人运行时临时拉起独立 sing-box（端口 10818/10819），跑完自动关闭。

高可靠加固：
- 与桌面 v2rayN（端口 10808 / 10813）完全隔离，互不抢端口、不锁 cache.db；
- 端口并发复用保护：若同一节点端口已被同机并发进程（如 08:10 实盘 / 盘中守卫 / 看板刷新）拉起，直接安全复用而不重复启动或误杀；
- 智能节点排序（ordered_proxy_stages）：自动优先使用最近一次成功的健康节点，彻底消除每天死等失效节点的卡顿。
"""
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import subprocess
import threading
import time

BOT_DIR = Path(__file__).resolve().parent
NODE_CONFIG = BOT_DIR / 'binance_node.json'
BACKUP_NODE_CONFIG = BOT_DIR / 'binance_node_backup.json'
HEALTH_PATH = BOT_DIR / 'last_run_status.json'
SING_BOX_CANDIDATES = (
    Path(r'D:\v2rayN\bin\sing_box\sing-box.exe'),
    Path.home() / 'Desktop' / 'v2rayN' / 'bin' / 'sing_box' / 'sing-box.exe',
    Path(r'C:\v2rayN\bin\sing_box\sing-box.exe'),
)

_PROXY_LOCK = threading.Lock()


def _find_sing_box():
    for p in SING_BOX_CANDIDATES:
        if p.exists():
            return p
    return None


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_port(host: str, port: int, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _port_open(host, port, timeout=0.5):
            return True
        time.sleep(0.15)
    return False


def ordered_proxy_stages(fallback_proxy: str = '') -> list[tuple[str, Path | None]]:
    """返回三层容灾节点顺序：优先尝试最近一次实盘巡检成功的节点，其次另一专属节点，最后本机代理/直连。"""
    prefer_backup = False
    if HEALTH_PATH.exists():
        try:
            h = json.loads(HEALTH_PATH.read_text(encoding='utf-8'))
            if '备用' in (h.get('proxy_used') or ''):
                prefer_backup = True
        except Exception:
            pass

    stages: list[tuple[str, Path | None]] = []
    if prefer_backup:
        if BACKUP_NODE_CONFIG.exists():
            stages.append(('备用专属节点', BACKUP_NODE_CONFIG))
        if NODE_CONFIG.exists():
            stages.append(('主专属节点', NODE_CONFIG))
    else:
        if NODE_CONFIG.exists():
            stages.append(('主专属节点', NODE_CONFIG))
        if BACKUP_NODE_CONFIG.exists():
            stages.append(('备用专属节点', BACKUP_NODE_CONFIG))

    if fallback_proxy:
        stages.append(('本机代理', None))
    elif not stages:
        stages.append(('默认直连', None))
    return stages


@contextmanager
def dedicated_binance_proxy(fallback_proxy: str = '', config_path: Path | None = None):
    """若存在节点配置与 sing-box.exe，则拉起专属代理并返回其 URL；若同端口已在运行则直接复用，绝不冲突误杀。"""
    exe = _find_sing_box()
    target_cfg = config_path or NODE_CONFIG
    if not target_cfg.exists() or exe is None:
        yield fallback_proxy
        return

    cfg = json.loads(target_cfg.read_text(encoding='utf-8'))
    inb = cfg['inbounds'][0]
    host = inb.get('listen', '127.0.0.1')
    port = int(inb['listen_port'])

    # 并发安全检查：若同端口已有本机专属代理在服务，直接复用且退出时不杀掉它
    proc = None
    with _PROXY_LOCK:
        if _port_open(host, port, timeout=0.35):
            reused = True
        else:
            reused = False
            creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            proc = subprocess.Popen(
                [str(exe), 'run', '-c', str(target_cfg)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
            )

    if reused:
        yield f'http://{host}:{port}'
        return

    try:
        if not _wait_port(host, port, timeout=6.0):
            err = ''
            try:
                err = (proc.stderr.read() or b'').decode('utf-8', errors='replace')[:240]
            except Exception:
                pass
            raise RuntimeError(f'专属代理启动失败 (port {port}): {err}')
        yield f'http://{host}:{port}'
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass
            try:
                if proc.stderr:
                    proc.stderr.close()
            except Exception:
                pass
