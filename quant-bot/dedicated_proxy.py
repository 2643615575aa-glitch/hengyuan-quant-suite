"""专属固定节点代理上下文管理器：仅在机器人运行时临时拉起独立 sing-box（端口 10818），跑完自动关闭。

优势：
- 与桌面 v2rayN（端口 10808 / 10813）完全隔离，互不抢端口、不锁 cache.db；
- 平时 v2rayN 随便切美国/新加坡节点甚至关闭，机器人仍固定通过同一白名单 IP 访问币安。
"""
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import subprocess
import time

BOT_DIR = Path(__file__).resolve().parent
NODE_CONFIG = BOT_DIR / 'binance_node.json'
BACKUP_NODE_CONFIG = BOT_DIR / 'binance_node_backup.json'
SING_BOX_CANDIDATES = (
    Path(r'D:\v2rayN\bin\sing_box\sing-box.exe'),
    Path(r'C:\v2rayN\bin\sing_box\sing-box.exe'),
)


def _find_sing_box():
    for p in SING_BOX_CANDIDATES:
        if p.exists():
            return p
    return None


def _wait_port(host: str, port: int, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.15)
    return False


@contextmanager
def dedicated_binance_proxy(fallback_proxy: str = '', config_path: Path | None = None):
    """若存在节点配置与 sing-box.exe，则拉起专属代理并返回其 URL；否则回退原代理。"""
    exe = _find_sing_box()
    target_cfg = config_path or NODE_CONFIG
    if not target_cfg.exists() or exe is None:
        yield fallback_proxy
        return

    cfg = json.loads(target_cfg.read_text(encoding='utf-8'))
    inb = cfg['inbounds'][0]
    host = inb.get('listen', '127.0.0.1')
    port = int(inb['listen_port'])

    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    proc = subprocess.Popen(
        [str(exe), 'run', '-c', str(target_cfg)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )
    try:
        if not _wait_port(host, port, timeout=6.0):
            err = (proc.stderr.read() or b'').decode('utf-8', errors='replace')[:240]
            raise RuntimeError(f'专属代理启动失败 (port {port}): {err}')
        yield f'http://{host}:{port}'
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
