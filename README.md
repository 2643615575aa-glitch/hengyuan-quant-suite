# Hengyuan Quant Suite · 衡远量化与个人投资工作台

一套纯 Python 标准库 + 零前端框架依赖打造的**全资产个人投资工作台**与 **V3.6 趋势量化自动交易系统**，全站采用 **Apple 轻盈毛玻璃视觉风格（支持浅色 / 深色模式与手机 PWA）**。

> **免责声明**：本项目仅用于量化策略研究、个人资产记账与技术学习，不构成任何投资建议。实盘交易涉及本金亏损风险，请先在模拟盘（Paper Mode）充分验证后再谨慎评估。

---

## 核心模块一览

| 目录 | 模块 | 核心能力 |
|---|---|---|
| [`quant-bot/`](quant-bot/) | **V3.6 量化实盘引擎 & 本地监控台** | 统一现金池 + 30/90/180日相对强度排名（0.5×～1.5×预算倍率）+ MA200趋势过滤 + 3×ATR反弹入场 + 4×ATR只升不降锁定止损 + 60日协方差40%波动上限；内置只读本地监控台（`127.0.0.1:8787`），支持 15 日真实走势 Sparkline 卡片与桌面/手机双视图。 |
| [`portfolio-dashboard/`](portfolio-dashboard/) | **衡远资本 · 个人投资工作台** | 本地 SQLite 多币种资产总览、自然语言「一句话记账」、财报与单季经营趋势、敞口与压力测试、收益日历、Excel 导出、手机端密码鉴权网关与 PWA 支持，并内置 `#quant` 模块无缝桥接 V3.6 实盘监控台。 |
| [`research/`](research/) | **策略演进与单元测试归档** | 从 V1 概率期望对数评分、V3.1 止损审计修复到 V3.6 统一现金池回测引擎的核心算法与回归测试代码。 |

---

## 快速开始

### 1. 运行 V3.6 量化引擎（默认模拟盘，零风险）

```bash
cd quant-bot
cp .env.example .env
# 默认 LIVE_TRADING=false（模拟盘），无需填写 API 密钥即可测试策略引擎与双锁安全机制
python -B test_smoke.py

# 查看策略状态（不下单）
python -B run_v36.py --status

# 启动本地 Apple 风格可视化监控面板（只读，绝不触发下单）
python -B dashboard.py --host 127.0.0.1 --port 8787
# 浏览器打开 http://127.0.0.1:8787/
```

如需连接币安现货 API：
1. 在币安后台创建 **仅开启「读取 + 现货交易」** 的 API Key，严禁勾选提币、合约与万向划转，并配置交易币对白名单与固定 IP 白名单。
2. 将密钥填入本地 `.env`（已被 `.gitignore` 严格忽略，切勿提交）。
3. 如需专属独立代理通道，可复制 `binance_node.example.json` 为 `binance_node.json` 并填入自己的 sing-box 节点配置。
4. 先执行 `python -B run_v36.py --test-binance` 通过币安官方 `/api/v3/order/test` 模拟下单测试。

### 2. 运行个人投资工作台（内置示例账本）

```bash
cd portfolio-dashboard
pip install requests flask waitress qrcode
python -B server.py
# 浏览器打开 http://127.0.0.1:18763/
```

- 首次运行会自动使用脱敏示例账本 `seed.json` 初始化本地 SQLite 数据库（默认存放在系统用户目录下 `HengyuanPortfolio/`，可通过环境变量 `PORTFOLIO_DATA_DIR` 自定义路径）。
- 如已同时启动 `quant-bot/dashboard.py`（`127.0.0.1:8787`），在工作台左侧栏点击 **「V3.6 实盘监控」** 即可直接聚合查看量化实盘状态。
- 如需配置手机端公网中转，请通过环境变量设置 `RELAY_TARGET` 与 `RELAY_PUBLIC_URL`，切勿将真实服务器 IP 写入源码。

---

## 安全与隐私规范

- 所有敏感文件（`.env`、`binance_node.json`、`*.sqlite3`、`state*.json`、`*.log`、`reports*/`）均已写入 `.gitignore`。
- Web 监控面板（`dashboard.py` 与 `/quant` 代理）为**纯只读接口**，不提供任何实盘下单入口。
- 手机端访问默认开启独立密码哈希校验、HttpOnly Secure Cookie 及防爆破限频。

---

## License

[MIT License](LICENSE)
