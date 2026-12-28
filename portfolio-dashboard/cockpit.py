"""衡远资本 · 今日驾驶舱引擎（全口径并表 · 风险雷达 · 主仓 V3.8 体检 · 08:15 精简晨报）。

所有接口均为只读分析与可选通知推送，绝不修改账本持仓、绝不触发实盘下单、绝不对外暴露任何密钥。
"""
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import smtplib
from email.header import Header
from email.mime.text import MIMEText
import requests

import ledger
import valuation as val

ROOT = Path(__file__).resolve().parent
BOT_DIR = Path(
    os.environ.get('QUANT_BOT_DIR')
    or (ROOT.parent / 'quant-bot')
)
QUANT_API = os.environ.get('QUANT_DASHBOARD_API', 'http://127.0.0.1:8787')


def _mobile_home_url() -> str:
    try:
        import mobile
        u = (mobile.state.get('url') or '').rstrip('/')
        if u:
            return u + '/#home'
    except Exception:
        pass
    return os.environ.get('HENGYUAN_MOBILE_URL', 'http://127.0.0.1:18763/#home')

# 映射主仓持仓名称/报价代码 -> V3.8 回测实验室查询标识
HOLDING_TO_V38_QUERY = {
    '标普 500': 'SPY',
    '纳斯达克 100': 'QQQ',
    '科创创业 50 ETF': '159781.SZ',
    '海康威视': '002415.SZ',
    '天山铝业': '002532.SZ',
    '中国船舶': '600150.SS',
    'SK 海力士': '000660.KS',
    '海力士': '000660.KS',
    '英伟达 2× 做多 ETF': 'NVDL',
    '台积电': 'TSM',
    '英伟达': 'NVDA',
}

SEMI_KEYWORDS = ('海力士', '英伟达', '台积电', '半导体', '美光', '阿斯麦', 'SOXL', 'NVDA', 'NVDL', 'TSM')


def _now_bjt() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def _resolve_v38_query(asset: list, symbols_map: dict) -> str | None:
    cat, name = asset[0], asset[1]
    if cat in ('已平仓', 'ETH 期权', '合约'):
        return None
    if name in HOLDING_TO_V38_QUERY:
        return HOLDING_TO_V38_QUERY[name]
    code = (asset[8] if len(asset) > 8 and asset[8] else '') or symbols_map.get(name, '')
    if code:
        if code.startswith('us') and len(code) > 2:
            return code[2:].upper()
        if re.fullmatch(r'sh\d{6}', code):
            return code[2:] + '.SS'
        if re.fullmatch(r'sz\d{6}', code):
            return code[2:] + '.SZ'
        if code == 'KR':
            return '000660.KS'
    if cat in ('美股', 'A 股', '港股', '韩股', '指数基金'):
        return name
    return None


def _load_quant_dashboard() -> dict | None:
    """优先向本机 8787 监控服务取数，离线时退回读取本地 state_v36.json + web_snapshot.json。"""
    try:
        r = requests.get(f'{QUANT_API}/api/dashboard', timeout=(1.5, 4.0))
        if r.ok:
            return r.json()
    except Exception:
        pass
    try:
        snap_p = BOT_DIR / 'web_snapshot.json'
        st_p = BOT_DIR / 'state_v36.json'
        if not snap_p.exists() or not st_p.exists():
            return None
        snap = json.loads(snap_p.read_text(encoding='utf-8'))
        st = json.loads(st_p.read_text(encoding='utf-8'))
        cash = float(st.get('cash', 0.0))
        pos_val = 0.0
        hold_cnt = 0
        for c in snap.get('coins', []):
            cs = st.get('coins', {}).get(c['symbol'], {})
            qty = float(cs.get('qty', 0.0))
            spot = float(c.get('spot', 0.0))
            if qty > 0:
                hold_cnt += 1
                pos_val += qty * spot
            c['qty'] = qty
            c['position_usdt'] = round(qty * spot, 2)
        eq = round(cash + pos_val, 2)
        return {
            'strategy_tag': snap.get('strategy_version', 'V3.8'),
            'is_live': True,
            'total_equity': eq,
            'cash_usdt': round(cash, 2),
            'position_usdt': round(pos_val, 2),
            'initial_capital': 500.0,
            'total_return': (eq / 500.0 - 1.0) if eq > 0 else 0.0,
            'total_pnl_usdt': round(eq - 500.0, 2),
            'holding_count': hold_cnt,
            'max_slots': 4,
            'health_alert': '',
            'snapshot': snap,
        }
    except Exception:
        return None


def _fetch_v38_checkup(queries: list[str], force_refresh: bool = False) -> dict:
    """调用 8787 量化服务的 V3.8 批量体检接口（带快速缓存，绝不阻塞主界面）。"""
    uniq = list(dict.fromkeys(q for q in queries if q))
    if not uniq:
        return {'strategy_tag': 'V3.8', 'checked_at': '', 'items': {}}
    try:
        r = requests.get(
            f'{QUANT_API}/api/v38_checkup',
            params={'symbols': '|'.join(uniq), 'refresh': '1' if force_refresh else '0'},
            timeout=(2.0, 22.0),
        )
        if r.ok:
            return r.json()
    except Exception:
        pass
    return {'strategy_tag': 'V3.8', 'checked_at': '', 'items': {}, 'offline': True}


def _extract_eth_spot(quant: dict | None, snap: dict) -> float | None:
    if quant and quant.get('snapshot'):
        for c in quant['snapshot'].get('coins', []):
            if c.get('symbol') == 'ETHUSDT' and float(c.get('spot') or 0) > 0:
                return float(c['spot'])
    q = snap.get('q', {}).get('ETH')
    if q and q[0]:
        return float(q[0])
    return None


def _parse_option_leg(asset: list, settled_map: dict, eth_spot: float | None, today: dt.date) -> dict | None:
    name = asset[1]
    note = str(asset[9] if len(asset) > 9 and asset[9] else '')
    m_exp = re.search(r'(\d{4}-\d{2}-\d{2})', note)
    exp_str = m_exp.group(1) if m_exp else (val.legs[name][0] if name in val.legs else '')
    if not exp_str or exp_str in settled_map:
        return None
    try:
        exp_date = dt.date.fromisoformat(exp_str)
    except ValueError:
        return None
    if exp_date < today and (asset[3] == 0 or asset[5] == 0):
        return None
    m_leg = re.search(r'(买|卖)\s*(\d+(?:\.\d+)?)\s*(Put|Call)', name, re.I)
    if not m_leg:
        return None
    direction = 'LONG' if m_leg.group(1) == '买' else 'SHORT'
    strike = float(m_leg.group(2))
    opt_type = m_leg.group(3).capitalize()
    qty = float(asset[5] or 0.0)
    if qty <= 0:
        return None
    prem = 0.0
    if name in val.legs:
        prem = float(val.legs[name][2])
    else:
        m_p = re.search(r'(?:开仓|成本)\s*(\d+(?:\.\d+)?)', note)
        if m_p:
            prem = float(m_p.group(1))
    days_left = (exp_date - today).days
    pnl_u = float(asset[4] or 0.0)

    # 估算期权当前市值（长仓按成本+浮盈兜底内在价值；卖方按内在负债为负或保证金占用，不虚增净值）
    intrinsic = 0.0
    if eth_spot and eth_spot > 0:
        intrinsic = max(0.0, eth_spot - strike) if opt_type == 'Call' else max(0.0, strike - eth_spot)
    if direction == 'LONG':
        est_val_u = max(intrinsic * qty, prem * qty + pnl_u, 0.0)
    else:
        # 卖方已收权利金若计入现金则负债为内在+时间价值；此处按 -max(内在, -pnl_u) 估算净权益影响，避免虚高
        est_val_u = -intrinsic * qty

    dist_pct = ((strike / eth_spot - 1.0) if (eth_spot and eth_spot > 0) else None)
    # 安全垫定义：卖 Put 时 eth_spot 高于 strike 越多越安全；买 Call 时 eth_spot 越接近/高于 strike 越接近盈利
    if eth_spot and eth_spot > 0:
        if opt_type == 'Put':
            cushion_pct = (eth_spot - strike) / eth_spot  # 正数表示在行权价上方（安全）
        else:
            cushion_pct = (eth_spot - strike) / eth_spot  # 正数表示已实值
    else:
        cushion_pct = None

    return {
        'name': name,
        'direction': direction,
        'opt_type': opt_type,
        'strike': strike,
        'qty': qty,
        'premium': prem,
        'expiry': exp_str,
        'days_left': days_left,
        'pnl_u': round(pnl_u, 2),
        'intrinsic_u': round(intrinsic * qty, 2),
        'est_value_u': round(est_val_u, 2),
        'eth_spot': eth_spot,
        'dist_pct': round(dist_pct, 4) if dist_pct is not None else None,
        'cushion_pct': round(cushion_pct, 4) if cushion_pct is not None else None,
        'itm': intrinsic > 0,
    }


def _parse_contract_row(asset: list, fx_rate: float) -> dict:
    name = asset[1]
    cur = asset[2]
    pnl = float(asset[4] or 0.0)
    notional = float(asset[6] or 0.0)
    margin = float(asset[7] or 0.0)
    meta = asset[10] if len(asset) > 10 and isinstance(asset[10], dict) else {}
    is_short = '空' in name
    # 若有联动成本记录（如 BWET 3×空），用未实现盈亏动态折算保证金净权益；否则以账面保证金为准
    if meta and 'real' in meta:
        unr = pnl - float(meta.get('real') or 0.0)
        est_equity = max(0.0, margin + unr)
    else:
        unr = None
        est_equity = margin if margin > 0 else max(0.0, float(asset[3] or 0.0))
    eff_lev = (notional / est_equity) if (est_equity > 0 and notional > 0) else 0.0
    # 估算距离强平的安全缓冲：假设维持保证金率 ~5%，强平距离 ≈ max(0, (est_equity - 0.05*notional) / notional)
    liq_cushion = max(0.0, (est_equity - 0.05 * notional) / notional) if notional > 0 else None
    return {
        'name': name,
        'cur': cur,
        'direction': 'SHORT' if is_short else 'LONG',
        'notional': round(notional, 2),
        'notional_cny': round(notional * fx_rate, 2),
        'margin': round(margin, 2),
        'est_equity': round(est_equity, 2),
        'est_equity_cny': round(est_equity * fx_rate, 2),
        'cum_pnl': round(pnl, 2),
        'unrealized_pnl': round(unr, 2) if unr is not None else None,
        'eff_leverage': round(eff_lev, 2),
        'liq_cushion': round(liq_cushion, 4) if liq_cushion is not None else None,
    }


def build_cockpit(book: dict, *, include_v38: bool = True, force_v38: bool = False) -> dict:
    """构建衡远资本「今日驾驶舱」完整数据载荷。"""
    now = _now_bjt()
    today = now.date()
    derived = ledger.derived(book)
    days = sorted(derived)
    latest_day = days[-1]
    prev_day = days[-2] if len(days) >= 2 else None
    snap = derived[latest_day]
    prev_snap = derived[prev_day] if prev_day else None
    rates = snap['r']
    rate_u = float(rates.get('U') or rates.get('USD') or 7.0)
    assets = snap['a']
    settled = snap.get('settled', {})
    symbols_map = book.get('symbols', {})

    quant = _load_quant_dashboard()
    eth_spot = _extract_eth_spot(quant, snap)

    # 1. 全口径资产分类汇总
    spot_cny = 0.0
    spot_pnl_cny = 0.0
    closed_pnl_cny = 0.0
    futures_list = []
    options_list = []
    semi_notional_cny = 0.0
    semi_breakdown = []
    spot_movers = []
    prev_pnl_map = {}
    if prev_snap:
        for pa in prev_snap['a']:
            prev_pnl_map[(pa[0], pa[1], pa[2])] = float(pa[4] or 0.0) * float(prev_snap['r'].get(pa[2], 1.0))

    total_book_pnl_cny = 0.0
    prev_book_pnl_cny = sum(
        float(pa[4] or 0.0) * float(prev_snap['r'].get(pa[2], 1.0))
        for pa in prev_snap['a']
    ) if prev_snap else None

    v38_query_pairs = []  # (asset_name, query_str, asset_row)

    for a in assets:
        cat, name, cur = a[0], a[1], a[2]
        fx = float(rates.get(cur, 1.0))
        val_orig = float(a[3]) if a[3] is not None else None
        pnl_orig = float(a[4] or 0.0)
        pnl_cny = pnl_orig * fx
        total_book_pnl_cny += pnl_cny

        if cat == '已平仓':
            closed_pnl_cny += pnl_cny
            continue

        day_chg_cny = None
        if prev_snap and (cat, name, cur) in prev_pnl_map:
            day_chg_cny = pnl_cny - prev_pnl_map[(cat, name, cur)]

        if cat == '合约':
            crow = _parse_contract_row(a, fx)
            crow['day_chg_cny'] = round(day_chg_cny, 2) if day_chg_cny is not None else None
            futures_list.append(crow)
            if any(k in name for k in SEMI_KEYWORDS):
                sign = -1.0 if crow['direction'] == 'SHORT' else 1.0
                semi_notional_cny += sign * crow['notional_cny']
                semi_breakdown.append({'name': name, 'exposure_cny': round(sign * crow['notional_cny'], 2), 'note': '3×合约名义'})
            if day_chg_cny is not None and abs(day_chg_cny) >= 0.5:
                spot_movers.append({'name': name, 'cat': cat, 'day_chg_cny': round(day_chg_cny, 2)})
            continue

        if cat == 'ETH 期权':
            orow = _parse_option_leg(a, settled, eth_spot, today)
            if orow:
                orow['est_value_cny'] = round(orow['est_value_u'] * fx, 2)
                orow['pnl_cny'] = round(pnl_cny, 2)
                options_list.append(orow)
            continue

        # 现货股票 / ETF / 指数基金
        v_cny = (val_orig * fx) if (val_orig is not None and val_orig > 0) else 0.0
        spot_cny += v_cny
        spot_pnl_cny += pnl_cny
        if day_chg_cny is not None and abs(day_chg_cny) >= 0.5:
            spot_movers.append({'name': name, 'cat': cat, 'day_chg_cny': round(day_chg_cny, 2)})

        if any(k in name for k in SEMI_KEYWORDS) and v_cny > 0:
            lev = 2.0 if ('2×' in name or '2x' in name.lower()) else (3.0 if ('3×' in name or '3x' in name.lower()) else 1.0)
            exp_cny = v_cny * lev
            semi_notional_cny += exp_cny
            semi_breakdown.append({'name': name, 'exposure_cny': round(exp_cny, 2), 'note': f'{int(lev)}×敞口' if lev > 1 else '现货'})

        q_tok = _resolve_v38_query(a, symbols_map)
        if q_tok:
            v38_query_pairs.append((name, q_tok, v_cny, pnl_cny, cat))

    futures_cny = sum(x['est_equity_cny'] for x in futures_list)
    options_cny = sum(x['est_value_cny'] for x in options_list)
    quant_usdt = float(quant.get('total_equity', 0.0)) if quant else 0.0
    quant_pnl_usdt = float(quant.get('total_pnl_usdt', 0.0)) if quant else 0.0
    quant_cny = quant_usdt * rate_u
    quant_pnl_cny = quant_pnl_usdt * rate_u

    total_net_worth_cny = round(spot_cny + futures_cny + options_cny + quant_cny, 2)
    today_pnl_cny = round(total_book_pnl_cny - prev_book_pnl_cny, 2) if prev_book_pnl_cny is not None else None
    total_all_pnl_cny = round(total_book_pnl_cny + quant_pnl_cny, 2)

    semi_ratio = (semi_notional_cny / total_net_worth_cny) if total_net_worth_cny > 0 else 0.0

    # 2. 主仓 V3.8 趋势自动体检
    v38_checkup = _fetch_v38_checkup([q for _, q, _, _, _ in v38_query_pairs], force_refresh=force_v38) if include_v38 else {'strategy_tag': 'V3.8', 'items': {}}
    v38_items = v38_checkup.get('items') or {}
    holdings_v38 = []
    for name, q_tok, v_cny, pnl_cny, cat in v38_query_pairs:
        sig = v38_items.get(q_tok)
        if sig and sig.get('ok'):
            act = sig.get('action', 'FLAT')
            ma_gap = float(sig.get('ma_gap') or 0.0)
            stop_px = sig.get('locked_stop') or sig.get('planned_sell_trigger')
            buy_px = sig.get('buy_trigger')
            need_pct = sig.get('need_pct')
            stop_dist = sig.get('stop_dist')
            # 给出主仓风控视角的直白中文体检灯号
            if act in ('BUY', 'ADD'):
                badge, level = ('V3.8 看多信号', 'green')
            elif act == 'HOLD':
                if stop_dist is not None and stop_dist <= 0.06:
                    badge, level = ('贴近止损线', 'amber')
                else:
                    badge, level = ('主升持有安全', 'green')
            elif act == 'SELL':
                badge, level = ('触发破位卖出', 'red')
            elif act == 'VOL_BLOCKED':
                badge, level = ('高波警告(>30%)', 'amber')
            else:
                if ma_gap <= -0.15:
                    badge, level = ('深处熊市/防回撤', 'red')
                elif need_pct is not None and need_pct <= 0.08:
                    badge, level = ('临近走强买点', 'amber')
                else:
                    badge, level = ('均线下方观望', 'muted')
            holdings_v38.append({
                'name': name,
                'cat': cat,
                'query': q_tok,
                'symbol': sig.get('symbol', q_tok),
                'currency': sig.get('currency', 'USD'),
                'value_cny': round(v_cny, 2),
                'pnl_cny': round(pnl_cny, 2),
                'close': sig.get('close'),
                'ma200': sig.get('ma200'),
                'ma_gap': ma_gap,
                'action': act,
                'action_cn': sig.get('action_cn', ''),
                'badge': badge,
                'level': level,
                'buy_trigger': buy_px,
                'need_pct': need_pct,
                'stop_trigger': stop_px,
                'stop_dist': stop_dist,
                'headline': sig.get('headline', ''),
                'as_of': sig.get('as_of', ''),
            })
        else:
            holdings_v38.append({
                'name': name, 'cat': cat, 'query': q_tok, 'value_cny': round(v_cny, 2),
                'pnl_cny': round(pnl_cny, 2), 'badge': '待同步行情', 'level': 'muted',
                'action': 'UNKNOWN', 'headline': (sig or {}).get('error', '等待量化服务响应'),
            })
    holdings_v38.sort(key=lambda x: x.get('value_cny', 0.0), reverse=True)

    # 3. 风险与机会雷达（按红 > 黄 > 绿排序）
    radars = []

    # (a) V3.8 实盘健康 + 临近买点/卖点雷达
    if quant:
        if quant.get('health_alert'):
            radars.append({
                'level': 'red', 'tag': '实盘巡检异常',
                'title': 'V3.8 定时任务告警',
                'detail': quant['health_alert'],
                'link': '#quant',
            })
        for c in (quant.get('snapshot') or {}).get('coins', []):
            sym = c['symbol'].replace('USDT', '')
            qty = float(c.get('qty') or 0.0)
            need = float(c.get('need_pct') or 0.0)
            act = c.get('action', '')
            if qty > 0:
                sdrop = abs(float(c.get('sell_drop_pct') or 0.0))
                if sdrop <= 0.06:
                    radars.append({
                        'level': 'amber', 'tag': '量化止损预警',
                        'title': f'{sym} 贴近锁定止损（仅余 -{sdrop * 100:.1f}%）',
                        'detail': f'现价 ${c["spot"]:.4g}，止损线 ${c["sell_trigger"]:.4g}，若明早 08:10 收破将自动止损。',
                        'link': '#quant',
                    })
            else:
                if act == 'BUY' or (not c.get('vol_blocked') and 0 < need <= 0.08):
                    radars.append({
                        'level': 'green' if act == 'BUY' else 'amber',
                        'tag': '量化临近开仓',
                        'title': f'{sym} 距 V3.8 买点仅 {need * 100:+.1f}%',
                        'detail': f'现价 ${c["spot"]:.4g}，买点触发价 ${c["buy_trigger"]:.4g}（3×ATR宽 {float(c.get("stop_width", 0)) * 100:.1f}%），明早 08:10 收盘站上即自动建仓。',
                        'link': '#quant',
                    })

    # (b) 半导体含杠杆集中度雷达
    if total_net_worth_cny > 0 and semi_ratio >= 0.35:
        lvl = 'red' if semi_ratio >= 0.50 else 'amber'
        top_semi = ' + '.join(f'{x["name"]}' for x in sorted(semi_breakdown, key=lambda i: abs(i['exposure_cny']), reverse=True)[:4])
        radars.append({
            'level': lvl, 'tag': '行业集中度',
            'title': f'半导体含杠杆真实敞口达 {semi_ratio * 100:.1f}%（¥{semi_notional_cny:,.0f}）',
            'detail': f'包含 {top_semi}（合约与 2×ETF 已按名义杠杆还原）。若半导体板块单周回撤 10%，全账户预计波动约 ¥{semi_notional_cny * 0.10:,.0f}。',
            'link': '#stress',
        })

    # (c) 3× 合约安全垫雷达
    for fr in futures_list:
        cush = fr.get('liq_cushion')
        if cush is not None:
            if cush <= 0.18:
                lvl = 'red'
            elif cush <= 0.30:
                lvl = 'amber'
            else:
                lvl = 'green'
            if lvl in ('red', 'amber'):
                radars.append({
                    'level': lvl, 'tag': '合约杠杆雷达',
                    'title': f'{fr["name"]} 估算强平安全垫 {cush * 100:.1f}%（实际杠杆 {fr["eff_leverage"]:.1f}×）',
                    'detail': f'名义敞口 {fr["notional"]:,.1f} {fr["cur"]}，估算剩余净保证金 {fr["est_equity"]:,.1f} {fr["cur"]}；请结合交易所实时标记价留意爆仓风险。',
                    'link': '#hold',
                })

    # (d) ETH 期权到期与行权价安全垫雷达
    for op in options_list:
        dl = op['days_left']
        cush = op.get('cushion_pct')
        if op['direction'] == 'SHORT' and cush is not None:
            if dl <= 7 or cush <= 0.15:
                radars.append({
                    'level': 'red' if cush <= 0.10 else 'amber', 'tag': '期权卖方警报',
                    'title': f'ETH {op["name"]} 距行权安全垫 {cush * 100:.1f}%（剩 {dl} 天）',
                    'detail': f'ETH 现价 ${op["eth_spot"]:,.1f} vs 行权价 ${op["strike"]:,.0f}，到期日 {op["expiry"]}，数量 {op["qty"]:g} 张。',
                    'link': '#expiry',
                })
        elif op['direction'] == 'LONG' and dl <= 14:
            radars.append({
                'level': 'amber', 'tag': '期权到期提醒',
                'title': f'ETH {op["name"]} 仅剩 {dl} 天到期（{op["expiry"]}）',
                'detail': f'ETH 现价 ${op["eth_spot"]:,.1f} vs 行权价 ${op["strike"]:,.0f}，临近到期时间价值加速衰减。',
                'link': '#expiry',
            })

    # (e) 主仓重仓股 V3.8 破位提醒
    weak_heavy = [h for h in holdings_v38 if h.get('value_cny', 0) >= 3000 and h.get('level') == 'red']
    if weak_heavy:
        names_str = '、'.join(f'{h["name"]}({h["ma_gap"] * 100:+.1f}%)' for h in weak_heavy[:4])
        radars.append({
            'level': 'amber', 'tag': '主仓趋势体检',
            'title': f'{len(weak_heavy)} 只主力持仓处于 V3.8 熊市/破位区',
            'detail': f'{names_str} 当前位于 MA200 下方较深或触发卖出信号，建议按持仓体检表核对止损或减仓纪律。',
            'link': '#hold',
        })

    if not radars:
        radars.append({
            'level': 'green', 'tag': '全盘平稳',
            'title': '今日无紧急风险告警',
            'detail': 'V3.8 量化实盘、主仓敞口、合约及期权均在安全区间内。',
            'link': '#hold',
        })

    lvl_order = {'red': 0, 'amber': 1, 'green': 2}
    radars.sort(key=lambda r: lvl_order.get(r['level'], 9))

    # 涨跌 Top3
    spot_movers.sort(key=lambda x: x['day_chg_cny'], reverse=True)
    top_up = [x for x in spot_movers if x['day_chg_cny'] > 0][:3]
    top_dn = list(reversed([x for x in spot_movers if x['day_chg_cny'] < 0][-3:]))

    return {
        'generated_at': now.strftime('%Y-%m-%d %H:%M:%S'),
        'as_of_day': latest_day,
        'prev_day': prev_day,
        'summary': {
            'total_net_worth_cny': total_net_worth_cny,
            'spot_cny': round(spot_cny, 2),
            'futures_cny': round(futures_cny, 2),
            'options_cny': round(options_cny, 2),
            'quant_cny': round(quant_cny, 2),
            'quant_usdt': round(quant_usdt, 2),
            'rate_u': rate_u,
            'today_pnl_cny': today_pnl_cny,
            'total_all_pnl_cny': total_all_pnl_cny,
            'closed_pnl_cny': round(closed_pnl_cny, 2),
            'semi_notional_cny': round(semi_notional_cny, 2),
            'semi_ratio': round(semi_ratio, 4),
        },
        'quant_brief': {
            'online': quant is not None,
            'strategy_tag': quant.get('strategy_tag', 'V3.8') if quant else 'V3.8',
            'is_live': bool(quant.get('is_live')) if quant else False,
            'total_equity_usdt': round(quant_usdt, 2),
            'total_return': quant.get('total_return', 0.0) if quant else 0.0,
            'holding_count': quant.get('holding_count', 0) if quant else 0,
            'max_slots': quant.get('max_slots', 4) if quant else 4,
            'health_alert': quant.get('health_alert', '') if quant else '',
            'closest': sorted(
                [
                    {
                        'symbol': c['symbol'],
                        'spot': c['spot'],
                        'buy_trigger': c['buy_trigger'],
                        'need_pct': c['need_pct'],
                        'qty': c.get('qty', 0.0),
                        'vol_blocked': bool(c.get('vol_blocked')),
                    }
                    for c in (quant.get('snapshot') or {}).get('coins', [])
                    if float(c.get('qty') or 0.0) == 0 and not c.get('vol_blocked')
                ],
                key=lambda x: abs(float(x.get('need_pct') or 9.9)),
            )[:3] if quant else [],
        },
        'radars': radars,
        'futures': futures_list,
        'options': options_list,
        'eth_spot': eth_spot,
        'holdings_v38': holdings_v38,
        'v38_checked_at': v38_checkup.get('checked_at', ''),
        'v38_offline': bool(v38_checkup.get('offline')),
        'top_up': top_up,
        'top_dn': top_dn,
        'semi_breakdown': semi_breakdown,
    }


def _read_bot_env() -> dict:
    """只读读取量化目录 .env 中的推送通道配置（不打印、不外泄）。"""
    env_p = BOT_DIR / '.env'
    out = {}
    if not env_p.exists():
        return out
    for raw in env_p.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def build_morning_brief(book: dict) -> tuple[str, str]:
    """生成 30 秒可读完的精简 08:15 每日投资晨报 (title, text)。"""
    ck = build_cockpit(book, include_v38=True, force_v38=False)
    s = ck['summary']
    qb = ck['quant_brief']
    day_str = _now_bjt().strftime('%Y-%m-%d')
    day_chg = f"{s['today_pnl_cny']:+,.0f} 元" if s['today_pnl_cny'] is not None else '待次日对比'
    title = f"【衡远晨报 {day_str}】全口径 ¥{s['total_net_worth_cny']:,.0f}（日变动 {day_chg}）"

    lines = [
        f"衡远资本 · 08:15 投资简报（{day_str}）",
        f"1. 全口径总资产：¥{s['total_net_worth_cny']:,.0f}（现货 ¥{s['spot_cny']:,.0f} + 合约净值 ¥{s['futures_cny']:,.0f} + 期权 ¥{s['options_cny']:,.0f} + 量化 ¥{s['quant_cny']:,.0f}）",
        f"   今日变动：{day_chg} | 累计总盈亏：{s['total_all_pnl_cny']:+,.0f} 元 | 半导体含杠杆敞口：{s['semi_ratio'] * 100:.1f}%",
    ]
    step = 2
    if ck['top_up'] or ck['top_dn']:
        up_s = '、'.join(f"{x['name']}({x['day_chg_cny']:+,.0f})" for x in ck['top_up'][:2]) or '无'
        dn_s = '、'.join(f"{x['name']}({x['day_chg_cny']:+,.0f})" for x in ck['top_dn'][:2]) or '无'
        lines.append(f"{step}. 持仓日波动：领涨 {up_s} | 领跌 {dn_s}")
        step += 1

    # V3.8 实盘速览
    if qb['online']:
        near = qb['closest'][0] if qb['closest'] else None
        near_s = f"；最近买点 {near['symbol'].replace('USDT','')}（还差 {near['need_pct']*100:+.1f}%）" if near else ''
        lines.append(f"{step}. {qb['strategy_tag']} 实盘：${qb['total_equity_usdt']:,.2f} U（持仓 {qb['holding_count']}/{qb['max_slots']}）{near_s}")
    else:
        lines.append(f"{step}. V3.8 量化服务：未检测到在线快照")
    step += 1

    # 重点雷达（最多 3 条）
    hot_radars = [r for r in ck['radars'] if r['level'] in ('red', 'amber')][:3]
    if hot_radars:
        lines.append(f"{step}. 今日重点风险/机会预警：")
        for r in hot_radars:
            icon = '🔴' if r['level'] == 'red' else '🟡'
            lines.append(f"   {icon} [{r['tag']}] {r['title']}")
    else:
        lines.append(f"{step}. 风险雷达：🟢 全盘无紧急预警")
    step += 1

    # 期权速览
    if ck['options']:
        op_s = '；'.join(f"{o['name']}(剩{o['days_left']}天)" for o in ck['options'][:3])
        lines.append(f"{step}. 未到期 ETH 期权（现价 ${ck['eth_spot']:,.0f}）：{op_s}" if ck['eth_spot'] else f"{step}. 未到期 ETH 期权：{op_s}")
        step += 1

    lines.append(f"{step}. 手机直达驾驶舱：{_mobile_home_url()}")
    return title, '\n'.join(lines)


def send_morning_brief(book: dict) -> dict:
    """通过 .env 已配置的 SMTP / Webhook / Telegram 通道发送精简晨报。"""
    title, text = build_morning_brief(book)
    env = _read_bot_env()
    sent = []
    errors = []

    smtp_user = env.get('SMTP_USER', '')
    smtp_pass = env.get('SMTP_PASS', '')
    smtp_host = env.get('SMTP_HOST', 'smtp.qq.com')
    smtp_port = int(env.get('SMTP_PORT', '465') or 465)
    mail_to = env.get('MAIL_TO', '') or smtp_user
    if smtp_user and smtp_pass:
        try:
            msg = MIMEText(text, 'plain', 'utf-8')
            msg['From'] = smtp_user
            msg['To'] = mail_to
            msg['Subject'] = Header(title, 'utf-8')
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15) as srv:
                srv.login(smtp_user, smtp_pass)
                srv.sendmail(smtp_user, [mail_to], msg.as_string())
            sent.append(f'邮箱({mail_to})')
        except Exception as e:
            errors.append(f'邮箱推送失败: {e}')

    wh = env.get('WEBHOOK_URL', '')
    if wh:
        try:
            payload = (
                {'msg_type': 'text', 'content': {'text': f'{title}\n\n{text}'}}
                if ('feishu' in wh or 'larksuite' in wh)
                else {'msgtype': 'text', 'text': {'content': f'{title}\n\n{text}'}}
            )
            requests.post(wh, json=payload, timeout=10).raise_for_status()
            sent.append('Webhook')
        except Exception as e:
            errors.append(f'Webhook 推送失败: {e}')

    tg_tok = env.get('TELEGRAM_BOT_TOKEN', '')
    tg_cid = env.get('TELEGRAM_CHAT_ID', '')
    if tg_tok and tg_cid:
        try:
            proxy = env.get('HTTPS_PROXY', '')
            proxies = {'http': proxy, 'https': proxy} if proxy else None
            requests.post(
                f'https://api.telegram.org/bot{tg_tok}/sendMessage',
                json={'chat_id': tg_cid, 'text': f'{title}\n\n{text}'},
                proxies=proxies, timeout=10,
            ).raise_for_status()
            sent.append('Telegram')
        except Exception as e:
            errors.append(f'Telegram 推送失败: {e}')

    return {
        'ok': bool(sent) or not errors,
        'sent': sent,
        'errors': errors,
        'title': title,
        'text': text,
    }
