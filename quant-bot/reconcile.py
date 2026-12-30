"""交易所实盘自动对账模块（借鉴 NautilusTrader Startup & Runtime Reconciliation）。

纯只读核对交易所真实可用余额/持仓与本地 `state_v36.json` 账本，绝不自动下补单或覆盖账本：
- 发现币安可用 USDT 低于本地账本现金 -> 严重差异（`cash_shortage`）
- 发现本地有持仓但交易所实际持仓明显缺失（例如在手机 App 手动卖出）-> 严重差异（`position_shortage`）
- 发现本地空仓但交易所持有监控标的（>= 5 USDT）-> 提醒差异（`untracked_holding`）
- 自动兼容币安现货按基础币种扣 0.1% 手续费与最小步长造成的微小尾差（容差 max(2*stepSize, 1.5%)）
"""
from datetime import datetime
import json
import os
from pathlib import Path

from config import BOT_DIR, Config
from strategy_v36 import PortfolioState

RECONCILE_PATH = BOT_DIR / 'reconcile_status.json'


def _atomic_write_json(path: Path, data: dict):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def load_reconcile_status() -> dict:
    if not RECONCILE_PATH.exists():
        return {'checked_at': '', 'ok': True, 'has_critical': False, 'has_warning': False, 'issues': [], 'summary': '尚未执行对账'}
    try:
        return json.loads(RECONCILE_PATH.read_text(encoding='utf-8'))
    except Exception:
        return {'checked_at': '', 'ok': True, 'has_critical': False, 'has_warning': False, 'issues': [], 'summary': '对账状态读取失败'}


def reconcile_portfolio(
    client,
    state: PortfolioState,
    cfg: Config,
    spot_map: dict[str, float] | None = None,
    *,
    save: bool = True,
) -> dict:
    """将交易所真实余额与本地 state_v36.json 逐项核对并返回结构化审计结果。"""
    balances = client.get_free_balances()
    local_cash = float(state.cash)
    exchange_usdt = float(balances.get('USDT', 0.0))

    issues = []
    items = []
    blocked_symbols = set()

    # 1. USDT 现金对账（允许账户保留额外非机器人 USDT；仅当交易所可用 USDT 明显低于本地账本现金时报严重差异）
    cash_tol = max(2.0, local_cash * 0.01)
    if exchange_usdt < local_cash - cash_tol:
        issues.append({
            'severity': 'critical',
            'code': 'cash_shortage',
            'symbol': 'USDT',
            'message': f'交易所可用 USDT ({exchange_usdt:.2f}) 低于本地账本现金 ({local_cash:.2f})，差额 {exchange_usdt - local_cash:+.2f} U',
        })
    elif exchange_usdt > local_cash + 15.0:
        issues.append({
            'severity': 'info',
            'code': 'extra_usdt',
            'symbol': 'USDT',
            'message': f'交易所可用 USDT ({exchange_usdt:.2f}) 高于策略账本 ({local_cash:.2f})，多出 {exchange_usdt - local_cash:.2f} U 属策略外闲置资金',
        })

    # 2. 逐标的持仓数量对账
    for sym in cfg.symbols:
        cs = state.coins.get(sym)
        local_qty = float(cs.qty) if cs else 0.0
        try:
            flt = client.get_symbol_filters(sym)
            base_asset = flt.get('baseAsset') or (sym[:-4] if sym.endswith('USDT') else sym)
            step_size = float(flt.get('stepSize') or 0.0)
            min_qty = float(flt.get('minQty') or 0.0)
        except Exception:
            base_asset = sym[:-4] if sym.endswith('USDT') else sym
            step_size, min_qty = 0.0, 0.0

        ex_qty = float(balances.get(base_asset, 0.0))
        earn_qty = float(balances.get(f'LD{base_asset}', 0.0))
        px = float((spot_map or {}).get(sym) or 0.0)
        if px <= 0 and (local_qty > 0 or ex_qty > 0 or earn_qty > 0):
            try:
                px = float(client.get_price(sym))
            except Exception:
                px = 0.0

        diff_qty = ex_qty - local_qty
        diff_usdt = diff_qty * px if px > 0 else 0.0
        # 容差：兼容现货 0.1%~0.2% 基础资产扣费及步长舍入
        tol_qty = max(step_size * 2.0, local_qty * 0.015, 1e-8)

        status = 'ok'
        if local_qty > 0:
            if ex_qty < local_qty - tol_qty and abs(diff_usdt) >= 2.0:
                status = 'critical'
                blocked_symbols.add(sym)
                if earn_qty > tol_qty:
                    issues.append({
                        'severity': 'critical',
                        'code': 'swept_to_earn',
                        'symbol': sym,
                        'message': (
                            f'{sym} 现货可用 {ex_qty:.6g}（账本 {local_qty:.6g}），但检测到币安理财 LD{base_asset}={earn_qty:.6g}！'
                            f'疑似开启了「自动申购」，止损时现货 API 将无法卖出，请立即赎回至现货钱包并关闭自动申购'
                        ),
                    })
                else:
                    issues.append({
                        'severity': 'critical',
                        'code': 'position_shortage',
                        'symbol': sym,
                        'message': (
                            f'{sym} 持仓缺失：本地账本 {local_qty:.6g}，交易所实际 {ex_qty:.6g} {base_asset}'
                            f'（约少 {abs(diff_usdt):.2f} U，疑似在交易所 App 手动卖出）'
                        ),
                    })
            elif ex_qty > local_qty + tol_qty and abs(diff_usdt) >= 5.0:
                status = 'warn'
                issues.append({
                    'severity': 'warn',
                    'code': 'position_excess',
                    'symbol': sym,
                    'message': (
                        f'{sym} 交易所实际持仓 ({ex_qty:.6g}) 多于本地账本 ({local_qty:.6g}，约多 {diff_usdt:.2f} U)'
                    ),
                })
        else:
            if ex_qty >= max(min_qty, 1e-8) and (px <= 0 or ex_qty * px >= 5.0):
                status = 'warn'
                issues.append({
                    'severity': 'warn',
                    'code': 'untracked_holding',
                    'symbol': sym,
                    'message': (
                        f'{sym} 本地为空仓，但交易所持有 {ex_qty:.6g} {base_asset}'
                        + (f'（约 {ex_qty * px:.2f} U，属人工持仓）' if px > 0 else '')
                    ),
                })

        items.append({
            'symbol': sym,
            'base_asset': base_asset,
            'local_qty': round(local_qty, 8),
            'exchange_qty': round(ex_qty, 8),
            'diff_qty': round(diff_qty, 8),
            'diff_usdt': round(diff_usdt, 2),
            'status': status,
        })

    has_critical = any(i['severity'] == 'critical' for i in issues)
    has_warning = any(i['severity'] == 'warn' for i in issues)
    if has_critical:
        summary = f'发现 {sum(1 for i in issues if i["severity"] == "critical")} 项严重账实差异，已拦截冲突下单'
    elif has_warning:
        summary = f'账实基本一致（含 {sum(1 for i in issues if i["severity"] == "warn")} 项人工持仓提醒）'
    else:
        summary = f'交易所与本地账本完全一致（可用 USDT {exchange_usdt:.2f} / 账本 {local_cash:.2f}）'

    result = {
        'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'ok': not has_critical,
        'has_critical': has_critical,
        'has_warning': has_warning,
        'local_cash': round(local_cash, 2),
        'exchange_usdt': round(exchange_usdt, 2),
        'blocked_symbols': sorted(blocked_symbols),
        'issues': issues,
        'items': items,
        'summary': summary,
    }
    if save:
        _atomic_write_json(RECONCILE_PATH, result)
    return result
