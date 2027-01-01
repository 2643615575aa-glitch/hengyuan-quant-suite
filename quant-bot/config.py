"""配置加载：从本地 .env 和环境变量读取设置，所有参数默认安全（模拟盘模式）。"""
from dataclasses import dataclass
import os
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent


def load_dotenv(path=None, override=False):
    env_path = path or (BOT_DIR / '.env')
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if override:
            os.environ[k] = v
        else:
            os.environ.setdefault(k, v)


def _bool(name, default=False):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ('1', 'true', 'yes', 'on')


def _float(name, default):
    val = os.environ.get(name)
    return float(val) if val not in (None, '') else default


DEFAULT_SYMBOLS = (
    'BTCUSDT', 'ETHUSDT', 'BNBUSDT', 'SOLUSDT', 'XRPUSDT',
    'DOGEUSDT', 'ADAUSDT', 'AVAXUSDT', 'LINKUSDT', 'LTCUSDT',
)


@dataclass(frozen=True)
class Config:
    # 交易标的（币安现货交易对）
    symbols: tuple = DEFAULT_SYMBOLS

    # V3.1 冻结策略参数（请勿随意根据历史反复修改）
    ma_window: int = 200
    atr_window: int = 20
    k_entry: float = 3.0
    k_exit: float = 4.0
    max_risk_per_trade: float = 0.10
    max_stop_width: float = 0.30
    est_one_way_fee: float = 0.0015  # 估算单边 0.10% 手续费 + 0.05% 滑点

    # 运行与风控开关
    exchange: str = 'binance'  # binance | gate
    strategy_version: str = 'V3.8.2'
    max_slots: int = 4
    crypto_cap: int = 1  # 加密组最大同时持仓席位数（0 表示不限）
    corr_cap: float = 0.0  # <= 0 表示关闭硬相关性去重，仅由多周期协方差 40% 波动上限柔性控仓
    max_single_pos_ratio: float = 0.40  # V3.8.1 单标的累计持仓市值占比上限（0 表示不限）
    add2_min_er: float = 0.30  # V3.8.2 高位第 2 次扩仓趋势效率最低门槛（<=0 表示关闭）
    enable_pyramid: bool = True  # V3.8-A2：盈利扩仓金字塔（+2ATR扩40% / +4ATR扩25%）
    enable_tiered_stop: bool = True  # V3.8.1：高门槛阶梯止损（6R收3.5ATR / 8R收3ATR）
    live_trading: bool = False
    live_confirm: str = 'NO'
    binance_testnet: bool = False
    api_key: str = ''
    api_secret: str = ''
    gate_api_key: str = ''
    gate_api_secret: str = ''
    gate_account: str = 'auto'  # auto（自动识别） | spot（经典现货） | unified（统一账户）
    https_proxy: str = ''

    initial_capital_usdt: float = 10000.0
    max_single_order_usdt: float = 1500.0
    max_single_order_ratio: float = 0.32  # 按已落袋资金（净投入+已实现盈亏，不含未平仓浮盈）自动浮动单笔上限；<=0 时回退固定 max_single_order_usdt
    max_portfolio_drawdown: float = 0.35
    data_stale_max_days: int = 2

    # 通知配置
    webhook_url: str = ''
    telegram_bot_token: str = ''
    telegram_chat_id: str = ''
    smtp_host: str = 'smtp.qq.com'
    smtp_port: int = 465
    smtp_user: str = ''
    smtp_pass: str = ''
    mail_to: str = ''
    email_mode: str = 'off'  # off | trades_only | always

    @property
    def active_api_key(self) -> str:
        return self.gate_api_key if self.exchange == 'gate' else self.api_key

    @property
    def active_api_secret(self) -> str:
        return self.gate_api_secret if self.exchange == 'gate' else self.api_secret

    @property
    def is_live_armed(self) -> bool:
        return (
            self.live_trading
            and self.live_confirm == 'I_UNDERSTAND_REAL_MONEY'
            and bool(self.active_api_key)
            and bool(self.active_api_secret)
        )

    @property
    def exchange_label(self) -> str:
        return 'Gate.io 现货' if self.exchange == 'gate' else '币安现货'

    @property
    def binance_base_url(self) -> str:
        return 'https://testnet.binance.vision' if self.binance_testnet else 'https://api.binance.com'

    def effective_max_single_order(self, state) -> float:
        """动态单笔上限：默认按「已落袋资金基数 × 32%」计算（含出入金与已清仓落袋盈亏，不计未平仓浮盈）。"""
        if self.max_single_order_ratio and self.max_single_order_ratio > 0 and state is not None:
            rc = state.realized_capital() if hasattr(state, 'realized_capital') else float(getattr(state, 'cash', 0.0))
            return round(max(0.0, rc) * self.max_single_order_ratio, 2)
        return float(self.max_single_order_usdt)

    @property
    def gate_base_url(self) -> str:
        return 'https://api.gateio.ws'

    @classmethod
    def from_env(cls, reload_env: bool = False):
        load_dotenv(override=reload_env)
        ex = os.environ.get('EXCHANGE', 'binance').strip().lower() or 'binance'
        if ex not in ('binance', 'gate'):
            ex = 'binance'
        raw_syms = os.environ.get('SYMBOLS', '').strip()
        syms = tuple(s.strip().upper() for s in raw_syms.split(',') if s.strip()) if raw_syms else DEFAULT_SYMBOLS
        raw_corr = os.environ.get('CORR_CAP', '').strip().lower()
        corr_cap = 0.0 if raw_corr in ('', '0', '0.0', 'off', 'none', 'false') else float(raw_corr)
        return cls(
            symbols=syms,
            exchange=ex,
            strategy_version=os.environ.get('STRATEGY_VERSION', 'V3.8.2').strip().upper() or 'V3.8.2',
            max_slots=int(_float('MAX_SLOTS', 4)),
            crypto_cap=int(_float('CRYPTO_CAP', 1)),
            corr_cap=corr_cap,
            max_single_pos_ratio=_float('MAX_SINGLE_POS_RATIO', 0.40),
            add2_min_er=_float('ADD2_MIN_ER', 0.30),
            enable_pyramid=_bool('ENABLE_PYRAMID', True),
            enable_tiered_stop=_bool('ENABLE_TIERED_STOP', True),
            live_trading=_bool('LIVE_TRADING', False),
            live_confirm=os.environ.get('LIVE_CONFIRM', 'NO').strip(),
            binance_testnet=_bool('BINANCE_TESTNET', False),
            api_key=os.environ.get('BINANCE_API_KEY', '').strip(),
            api_secret=os.environ.get('BINANCE_API_SECRET', '').strip(),
            gate_api_key=os.environ.get('GATE_API_KEY', '').strip(),
            gate_api_secret=os.environ.get('GATE_API_SECRET', '').strip(),
            gate_account=os.environ.get('GATE_ACCOUNT', 'auto').strip().lower() or 'auto',
            https_proxy=os.environ.get('HTTPS_PROXY', '').strip(),
            initial_capital_usdt=_float('INITIAL_CAPITAL_USDT', 10000.0),
            max_single_order_usdt=_float('MAX_SINGLE_ORDER_USDT', 1500.0),
            max_single_order_ratio=_float('MAX_SINGLE_ORDER_RATIO', 0.32),
            max_portfolio_drawdown=_float('MAX_PORTFOLIO_DRAWDOWN', 0.35),
            webhook_url=os.environ.get('WEBHOOK_URL', '').strip(),
            telegram_bot_token=os.environ.get('TELEGRAM_BOT_TOKEN', '').strip(),
            telegram_chat_id=os.environ.get('TELEGRAM_CHAT_ID', '').strip(),
            smtp_host=os.environ.get('SMTP_HOST', 'smtp.qq.com').strip() or 'smtp.qq.com',
            smtp_port=int(_float('SMTP_PORT', 465)),
            smtp_user=os.environ.get('SMTP_USER', '').strip(),
            smtp_pass=os.environ.get('SMTP_PASS', '').strip(),
            mail_to=os.environ.get('MAIL_TO', '').strip(),
            email_mode=os.environ.get('EMAIL_MODE', 'off').strip().lower() or 'off',
        )
