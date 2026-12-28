"""V3.8 盘中黑天鹅极端熔断守卫（不影响正常 08:10 收盘判定，仅防盘中闪崩/插针）。

设计原则：
- 空仓时零动作、零 API 消耗；
- 仅在已持仓标的盘中出现极端黑天鹅时介入：
  1) 现价跌破 `锁定止损 - 1.5 × ATR(20)`；或
  2) 较前一日收盘单日暴跌 >= 20% 且已跌破锁定止损。
- 触发后立即执行紧急清仓并强制推送告警，避免 3× 杠杆 ETF 或高波加密币半夜腰斩拖到次日早 8 点才割肉。
"""
from datetime import datetime
import json
from pathlib import Path

from config import BOT_DIR

GUARD_STATUS_PATH = BOT_DIR / 'intraday_guard_status.json'
EXTRA_STOP_ATR = 1.5
FLASH_DROP_PCT = 0.20


def evaluate_intraday_emergency(
    state,
    spot_map: dict,
    prev_close_map: dict,
    atr_map: dict,
    *,
    extra_atr: float = EXTRA_STOP_ATR,
    flash_drop_pct: float = FLASH_DROP_PCT,
) -> list[dict]:
    """纯函数校验：返回触发盘中黑天鹅紧急保护的持仓列表。"""
    alerts = []
    for sym, cs in state.coins.items():
        if cs.qty <= 0 or cs.stop <= 0:
            continue
        spot = float(spot_map.get(sym) or 0.0)
        if spot <= 0:
            continue
        atr = float(atr_map.get(sym) or 0.0)
        prev_c = float(prev_close_map.get(sym) or 0.0)
        hard_floor = max(0.0, cs.stop - extra_atr * atr) if atr > 0 else cs.stop * 0.88
        day_chg = (spot / prev_c - 1.0) if prev_c > 0 else 0.0

        reason = ''
        if spot <= hard_floor:
            reason = f'盘中跌破黑天鹅底线 {hard_floor:.4g}（止损 {cs.stop:.4g} - {extra_atr:.1f}×ATR，现价 {spot:.4g}）'
        elif prev_c > 0 and day_chg <= -flash_drop_pct and spot <= cs.stop:
            reason = f'盘中闪崩 {day_chg:.1%} 且已击穿锁定止损 {cs.stop:.4g}（现价 {spot:.4g}）'

        if reason:
            alerts.append({
                'symbol': sym,
                'spot': spot,
                'stop': cs.stop,
                'hard_floor': round(hard_floor, 6),
                'day_chg': day_chg,
                'reason': reason,
            })
    return alerts


def load_guard_status() -> dict:
    default = {
        'enabled': True,
        'last_check': '',
        'monitored_positions': 0,
        'triggered': [],
        'error': '',
        'rule': f'仅监控已持仓标的：盘中跌破 止损-{EXTRA_STOP_ATR:.1f}×ATR 或 日内暴跌≥{int(FLASH_DROP_PCT * 100)}%且击穿止损 时紧急护盘',
    }
    if not GUARD_STATUS_PATH.exists():
        return default
    try:
        saved = json.loads(GUARD_STATUS_PATH.read_text(encoding='utf-8'))
        default.update(saved)
    except Exception:
        pass
    return default


def save_guard_status(*, monitored_positions: int, triggered: list, error: str = '') -> dict:
    obj = {
        'enabled': True,
        'last_check': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'monitored_positions': monitored_positions,
        'triggered': triggered,
        'error': error[:300] if error else '',
        'rule': f'仅监控已持仓标的：盘中跌破 止损-{EXTRA_STOP_ATR:.1f}×ATR 或 日内暴跌≥{int(FLASH_DROP_PCT * 100)}%且击穿止损 时紧急护盘',
    }
    tmp = GUARD_STATUS_PATH.with_suffix('.part')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(GUARD_STATUS_PATH)
    return obj
