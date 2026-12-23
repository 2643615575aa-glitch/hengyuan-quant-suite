"""AI 语义理解模块：为「一句话记账」和「投资复盘解读」提供大模型能力。

安全设计：
- 所有 API 密钥仅从环境变量读取，绝不写入源码或回传前端。
- 「一句话记账」解析结果必须经过本地 ledger.derived() 严格校验后才返回预览，绝不直接改写账本。
- 支持 Anthropic 兼容接口（如 DeepSeek Anthropic 端点 / Claude / 智谱）及 OpenAI 兼容接口。
"""
import copy
import datetime as dt
import json
import math
import os
import re
import requests

import ledger


def _ai_config():
    """自动发现可用的大模型配置，支持自定义 AI_*、ANTHROPIC_*、OPENAI_* 环境变量。"""
    base = (
        os.environ.get('AI_BASE_URL')
        or os.environ.get('ANTHROPIC_BASE_URL')
        or os.environ.get('OPENAI_BASE_URL')
        or ''
    ).strip().rstrip('/')
    key = (
        os.environ.get('AI_API_KEY')
        or os.environ.get('ANTHROPIC_AUTH_TOKEN')
        or os.environ.get('ANTHROPIC_API_KEY')
        or os.environ.get('OPENAI_API_KEY')
        or ''
    ).strip()
    model = (
        os.environ.get('AI_MODEL')
        or os.environ.get('ANTHROPIC_DEFAULT_HAIKU_MODEL')
        or os.environ.get('ANTHROPIC_MODEL')
        or os.environ.get('OPENAI_MODEL')
        or ''
    ).strip()
    if not base or not key or not model:
        return None
    is_anthropic = (
        'anthropic' in base.lower()
        or (not os.environ.get('AI_BASE_URL') and bool(os.environ.get('ANTHROPIC_BASE_URL')))
    )
    return {'base': base, 'key': key, 'model': model, 'anthropic': is_anthropic}


def is_available() -> bool:
    return _ai_config() is not None


def _call_llm(system_prompt: str, user_prompt: str, *, max_tokens: int = 1200, timeout: int = 25) -> tuple[str, str]:
    cfg = _ai_config()
    if not cfg:
        raise RuntimeError('未配置大模型环境变量（AI_BASE_URL / ANTHROPIC_BASE_URL 等）')
    if cfg['anthropic']:
        url = cfg['base'] if cfg['base'].endswith('/v1/messages') else cfg['base'] + '/v1/messages'
        headers = {
            'x-api-key': cfg['key'],
            'anthropic-version': '2023-06-01',
            'content-type': 'application/json',
        }
        payload = {
            'model': cfg['model'],
            'max_tokens': max_tokens,
            'system': system_prompt,
            'messages': [{'role': 'user', 'content': user_prompt}],
        }
        r = requests.post(url, headers=headers, json=payload, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        blocks = data.get('content') or []
        text = '\n'.join(b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'text').strip()
        return text, cfg['model']
    else:
        url = cfg['base'] if cfg['base'].endswith('/chat/completions') else cfg['base'] + '/chat/completions'
        headers = {
            'Authorization': f"Bearer {cfg['key']}",
            'content-type': 'application/json',
        }
        payload = {
            'model': cfg['model'],
            'max_tokens': max_tokens,
            'temperature': 0.1,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
        }
        r = requests.post(url, headers=headers, json=payload, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        text = (data['choices'][0]['message'].get('content') or '').strip()
        return text, cfg['model']


def _extract_json(text: str) -> dict:
    s = (text or '').strip()
    m = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', s)
    if m:
        s = m.group(1)
    else:
        i = s.find('{')
        j = s.rfind('}')
        if i != -1 and j > i:
            s = s[i:j + 1]
    return json.loads(s)


def _holdings_context(book: dict, today: str) -> tuple[list[dict], list[str]]:
    dates = sorted(book.get('h', {}).keys())
    if not dates:
        return [], []
    ref_day = today if today in book['h'] else dates[-1]
    try:
        derived = ledger.derived(book)
    except Exception:
        derived = {}
    snap = derived.get(ref_day) or book['h'][ref_day]
    items = []
    for a in snap.get('a', []):
        cat = a[0]
        name = a[1]
        cur = a[2]
        mv = a[3] if len(a) > 3 else None
        pnl = a[4] if len(a) > 4 else 0
        qty = a[5] if len(a) > 5 else None
        notional = a[6] if len(a) > 6 else None
        margin = a[7] if len(a) > 7 else None
        meta = a[10] if len(a) > 10 and isinstance(a[10], dict) else {}
        is_fut = (cat == '合约') or bool(meta.get('fut')) or (cat == '已平仓' and ('×' in name or '空' in name or '多' in name))
        unit_cost = meta.get('cost') or 0
        total_cost = 0.0
        if not is_fut and cat != 'ETH 期权':
            if unit_cost and qty:
                total_cost = round(float(unit_cost) * float(qty), 4)
            elif mv is not None and pnl is not None and (mv - pnl) > 0:
                total_cost = round(float(mv) - float(pnl), 4)
                if qty and not unit_cost:
                    unit_cost = round(total_cost / float(qty), 6)
        elif is_fut and margin:
            total_cost = round(float(margin), 4)
        items.append({
            'name': name,
            'status': '已平仓' if cat == '已平仓' else '持仓中',
            'category': '合约' if is_fut else cat,
            'cur': cur,
            'qty': qty,
            'unit_cost': round(float(unit_cost), 6) if unit_cost else None,
            'cost_base': total_cost if total_cost > 0 else None,
            'market_value': round(float(mv), 2) if mv is not None else None,
            'notional': round(float(notional), 2) if notional is not None else None,
            'margin': round(float(margin), 2) if margin is not None else None,
            'cum_pnl': round(float(pnl), 2) if pnl is not None else 0,
        })
    return items, dates[-14:]


TRADE_SYSTEM_PROMPT = """你是个人投资账本系统的专业交易解析器。你的任务是把用户的自然语言中文/英文交易描述，结合用户当前持仓与成本，严格解析为 JSON 交易对象。

必须严格只输出一个 JSON 对象，不要输出任何额外说明文字或 Markdown 以外的内容。

### 输出 JSON 结构
{
  "ok": true,
  "error": "",
  "tx": {
    "date": "YYYY-MM-DD",
    "type": "买入 | 卖出 | 全平 | 分红 | 费用",
    "name": "标的名称",
    "category": "美股 | A 股 | 韩股 | 指数基金 | 合约 | ETH 期权 | 其他",
    "cur": "U | USD | CNY | KRW",
    "qty": 0,
    "price": 0,
    "amount": 0,
    "fee": 0,
    "fund": 0,
    "margin": null,
    "roi": null,
    "total": false
  },
  "summary": "一句话清晰说明你是如何理解并换算这笔交易的（包含金额、均价或成本推算过程）"
}

### 核心账本规则（极其重要！）
1. **优先匹配现有持仓**：
   - 仔细对照传入的 `holdings` 列表，若用户提到简称/英文/口语（如 google->谷歌、海康->海康威视、纳指->纳斯达克 100、标普->标普 500、bwet->BWET 3× 空、海力士合约->海力士 3× 做多），必须使用 `holdings` 里完全一致的 `name` 和 `cur`！
   - 若用户提到「海力士」但没说明是韩股、美股还是合约，返回 `ok: false` 提示区分。
2. **合约多空方向规则（重中之重）**：
   - 账本中「空头合约」（`category="合约"` 且 `name` 含 `"空"`，例如 `"BWET 3× 空"`）：
     - **开空 / 加空 / 重开空单** → `type` 必须是 `"卖出"`！
     - **平空 / 减空** → `type` 必须是 `"买入"`（或全部平仓写净盈亏时用 `"全平"`）！
   - 账本中「多头合约」（`category="合约"` 且 `name` 含 `"多"`，例如 `"海力士 3× 做多"`）：
     - **开多 / 加多** → `type` 必须是 `"买入"`！
     - **平多 / 减多** → `type` 必须是 `"卖出"`（或 `"全平"`）！
   - **重开已平仓合约**：若 `BWET 3× 空` 当前状态为 `已平仓`，用户要再次开 3 倍空 BWET，请复用名称 `"BWET 3× 空"`，`category="合约"`，`type="卖出"`，填入 `qty`、`price` 和 `margin`（本金/保证金）。
   - **新建全新合约**：名称格式统一为 `"<代码或名称> <倍数>× <多/空>"`（如 `"BTC 5× 多"`、`"TSLA 3× 空"`），`category="合约"`，默认币种 `"U"`。
   - **杠杆自动补算**：开合约时若给了 `price + margin + 倍数` 但没给 `qty`，自动算 `qty = round(margin * 倍数 / price, 6)`；若给了 `price + qty + 倍数` 但没给 `margin`，自动算 `margin = round(price * qty / 倍数, 2)`。
3. **盈亏百分比自动反推（重中之重）**：
   - 当用户卖出/清仓已有持仓并只给盈亏百分比（如「盈利7.78%」「赚了7个点」「亏了5%」）：
     - **清仓 / 全部平仓**：从 `holdings` 取该标的 `cost_base`（现货为持仓总成本，合约为占用保证金），算 `net_pnl = round(cost_base * signed_pct, 4)`（若提到未扣手续费则减去 `fee+fund`）；设 `type="全平"`、`amount=net_pnl`、`roi=round(signed_pct*100, 4)`、`qty=0`、`price=0`。
     - **部分卖出（如卖一半 / 卖 0.5 股）**：从 `holdings` 取 `unit_cost`，算 `price = round(unit_cost * (1 + signed_pct), 6)`，`type="卖出"`，`qty=卖出股数`，`amount=0`。
     - 在 `summary` 里明确写出推算公式（例如：「按持仓成本 300.00 U × +7.78% 自动推算净盈利 +23.34 U，折合卖价 288.70 U」）。
4. **现货新建仓与总额换算**：
   - 首次买入新股票（如「花了5000元买了3股茅台」「300u买了1.12股谷歌」）：按 `price = round(total / qty, 6)` 算单价，`amount = total`；按币种自动推断 `category`（`CNY`->`A 股`，`U`/`USD`->`美股`，`KRW`->`韩股`）。若新建标的完全没说币种且无法确定市场，返回 `ok: false` 请用户补充币种。
   - 若已平仓现货再次买入（如 `谷歌` 已平仓后再次买入），允许复用原名称与币种重新建仓。
5. **日期规则**：
   - 未提日期默认用 `today`；提到「昨天」「前天」或具体日期时，换算为 `YYYY-MM-DD` 并尽量匹配 `available_dates`。
6. **风控拦截（必须返回 `ok: false`）**：
   - 仅记录已完成的真实交易；若是假设、计划、提问、模拟、未成交（「如果」「打算」「准备」「还没卖」「？」），返回 `ok: false`。
   - 若一句话包含两笔以上独立交易（如既买A又卖B），返回 `ok: false` 提示一次只记一笔。
   - 若核心数值（如买入既没单价也没总额，或数量无法推导）缺失，返回 `ok: false` 简明提示缺什么。
"""


def parse_trade(book: dict, raw_text: str, today: str) -> dict:
    raw_text = (raw_text or '').strip()
    if not raw_text:
        return {'ok': False, 'error': '请输入交易描述'}
    if len(raw_text) > 500:
        return {'ok': False, 'error': '输入过长，请控制在 500 字以内'}
    if not is_available():
        return {'ok': False, 'error': '本机尚未配置 AI 模型接口'}

    holdings, avail_dates = _holdings_context(book, today)
    user_payload = {
        'today': today,
        'available_dates': avail_dates,
        'holdings': holdings,
        'user_input': raw_text,
    }
    text, model = _call_llm(
        TRADE_SYSTEM_PROMPT,
        json.dumps(user_payload, ensure_ascii=False),
        max_tokens=1200,
        timeout=25,
    )
    parsed = _extract_json(text)
    if not parsed.get('ok'):
        return {
            'ok': False,
            'error': parsed.get('error') or 'AI 未能确认这笔交易，请补充更明确的数量、价格或标的。',
            'model': model,
        }

    raw_tx = parsed.get('tx') or {}
    t_type = str(raw_tx.get('type') or '').strip()
    if t_type not in ('买入', '卖出', '全平', '分红', '费用'):
        return {'ok': False, 'error': f'不支持的交易类型：{t_type}', 'model': model}

    date_str = str(raw_tx.get('date') or today).strip()
    if date_str not in book.get('h', {}):
        return {'ok': False, 'error': f'{date_str} 暂无持仓快照，请核实日期。', 'model': model}

    cur = str(raw_tx.get('cur') or '').strip().upper()
    if cur == 'USDT':
        cur = 'U'
    if cur not in ('CNY', 'USD', 'U', 'KRW'):
        return {'ok': False, 'error': f'未识别的币种：{cur or "空"}，请注明 U/USD/CNY/KRW。', 'model': model}

    name = str(raw_tx.get('name') or '').strip()
    if not name:
        return {'ok': False, 'error': '未能识别标的名称。', 'model': model}

    def num(v, default=0.0):
        if v is None or v == '':
            return default
        x = float(v)
        if not math.isfinite(x):
            raise ValueError('数值无效')
        return x

    tx = {
        'date': date_str,
        'name': name,
        'cur': cur,
        'type': t_type,
        'qty': round(num(raw_tx.get('qty'), 0.0), 8),
        'price': round(num(raw_tx.get('price'), 0.0), 8),
        'amount': round(num(raw_tx.get('amount'), 0.0), 4),
        'fee': round(num(raw_tx.get('fee'), 0.0), 6),
        'fund': round(num(raw_tx.get('fund'), 0.0), 6),
        'note': raw_text,
        'linked': True,
    }
    cat = str(raw_tx.get('category') or '').strip()
    if cat in ('A 股', '指数基金', '美股', '韩股', '其他', '合约', 'ETH 期权'):
        tx['category'] = cat
    if raw_tx.get('margin') is not None and raw_tx.get('margin') != '':
        tx['margin'] = round(num(raw_tx.get('margin'), 0.0), 4)
    if t_type == '全平':
        tx['total'] = bool(raw_tx.get('total', False))
        if raw_tx.get('roi') is not None and raw_tx.get('roi') != '':
            tx['roi'] = round(num(raw_tx.get('roi'), 0.0), 4)
        else:
            tx['roi'] = None

    # 确定性校验：用真实 ledger.derived() 在内存沙箱试跑，保证 100% 合法可入账
    test_book = copy.deepcopy(book)
    test_book.setdefault('transactions', []).append(tx)
    try:
        ledger.derived(test_book)
    except ledger.Invalid as e:
        return {'ok': False, 'error': f'账本校验未通过：{e}', 'model': model}

    return {
        'ok': True,
        'tx': tx,
        'summary': str(parsed.get('summary') or '').strip() or f'AI 已解析为 {name} · {t_type}',
        'model': model,
    }


REVIEW_SYSTEM_PROMPT = (
    '你是个人投资组合复盘助手。请基于用户提供的区间盈亏、持仓风险与期权到期摘要，'
    '用简洁、客观、结构化的中文给出 3~5 条复盘观察（盈亏归因、仓位集中度/杠杆风险、近期关注点）。'
    '不要编造未提供的数据，不要给出具体买卖点位指令，控制在 350 字以内。'
)


def review_portfolio(summary_text: str) -> dict:
    summary_text = (summary_text or '').strip()
    if not summary_text:
        return {'ok': False, 'error': '暂无可复盘的数据'}
    if not is_available():
        return {'ok': False, 'error': '本机尚未配置 AI 模型接口'}
    text, model = _call_llm(REVIEW_SYSTEM_PROMPT, summary_text[:4000], max_tokens=1500, timeout=30)
    return {'ok': True, 'answer': text, 'model': model}
