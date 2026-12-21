"""每日报告保存与官方推送（直连 QQ/SMTP 邮箱、飞书/钉钉 Webhook、Telegram，零第三方中转）。"""
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path
import smtplib
import requests


def save_report(report_dir: Path, day: str, markdown: str) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    dest = report_dir / f'{day}.md'
    dest.write_text(markdown, encoding='utf-8')
    return dest


def push_notifications(cfg, title: str, text: str) -> list:
    """按 .env 配置发送通知，返回成功通道列表；异常只打印告警，不中断主程序。"""
    sent = []

    # 1. 官方 SMTP 邮箱直连（默认腾讯 QQ 邮箱 SSL 465，免费正规，手机 QQ + 微信均可直接收提醒）
    if cfg.smtp_user and cfg.smtp_pass:
        to_addr = cfg.mail_to or cfg.smtp_user
        try:
            msg = MIMEText(text, 'plain', 'utf-8')
            msg['From'] = cfg.smtp_user
            msg['To'] = to_addr
            msg['Subject'] = Header(title, 'utf-8')
            with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=15) as server:
                server.login(cfg.smtp_user, cfg.smtp_pass)
                server.sendmail(cfg.smtp_user, [to_addr], msg.as_string())
            sent.append(f'email({to_addr})')
        except Exception as e:
            print(f'[告警] 邮箱推送失败: {e}')

    # 2. 飞书 / 钉钉 / 企业微信自定义机器人 Webhook
    if cfg.webhook_url:
        try:
            if 'feishu' in cfg.webhook_url or 'larksuite' in cfg.webhook_url:
                payload = {'msg_type': 'text', 'content': {'text': f'{title}\n\n{text}'}}
            else:
                payload = {'msgtype': 'text', 'text': {'content': f'{title}\n\n{text}'}}
            requests.post(cfg.webhook_url, json=payload, timeout=10).raise_for_status()
            sent.append('webhook')
        except Exception as e:
            print(f'[告警] Webhook 推送失败: {e}')

    # 3. Telegram Bot
    if cfg.telegram_bot_token and cfg.telegram_chat_id:
        try:
            url = f'https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage'
            proxies = {'http': cfg.https_proxy, 'https': cfg.https_proxy} if cfg.https_proxy else None
            requests.post(url, json={'chat_id': cfg.telegram_chat_id, 'text': f'{title}\n\n{text}'},
                          proxies=proxies, timeout=10).raise_for_status()
            sent.append('telegram')
        except Exception as e:
            print(f'[告警] Telegram 推送失败: {e}')

    return sent
