# -*- coding: utf-8 -*-
"""抢到票通知：Windows 弹窗 + 提示音、邮件、Server酱（微信）。"""
import logging
import threading

import requests

log = logging.getLogger("ticket12306.notify")


def _popup(title, message):
    """Windows 弹窗 + 提示音（ctypes/winsound 标准库，不依赖第三方）。"""
    def _beep():
        try:
            import winsound
            for _ in range(6):
                winsound.Beep(1200, 300)
                winsound.Beep(900, 200)
        except Exception:
            pass

    def _msgbox():
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x40 | 0x1000)
        except Exception as e:
            log.warning("弹窗失败: %s", e)

    threading.Thread(target=_beep, daemon=True).start()
    threading.Thread(target=_msgbox, daemon=True).start()


def _email(cfg, title, message):
    import smtplib
    from email.header import Header
    from email.mime.text import MIMEText

    msg = MIMEText(message, "plain", "utf-8")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = cfg["username"]
    msg["To"] = cfg["to"]
    with smtplib.SMTP_SSL(cfg["smtp_host"], cfg["smtp_port"], timeout=15) as s:
        s.login(cfg["username"], cfg["password"])
        s.sendmail(cfg["username"], [cfg["to"]], msg.as_string())
    log.info("邮件通知已发送到 %s", cfg["to"])


def _serverchan(sendkey, title, message):
    resp = requests.post(f"https://sctapi.ftqq.com/{sendkey}.send",
                         data={"title": title, "desp": message}, timeout=15)
    result = resp.json()
    if result.get("code") == 0 or result.get("errno") == 0:
        log.info("Server酱推送成功")
    else:
        log.warning("Server酱推送返回: %s", result)


def notify(cfg, title, message):
    """按配置触发所有已开启的通知渠道；单个渠道失败不影响其他渠道。"""
    log.info("通知: %s | %s", title, message)
    if cfg.get("popup", True):
        _popup(title, message)
    email_cfg = cfg.get("email", {})
    if email_cfg.get("enabled"):
        try:
            _email(email_cfg, title, message)
        except Exception as e:
            log.warning("邮件通知失败: %s", e)
    sc_cfg = cfg.get("serverchan", {})
    if sc_cfg.get("enabled") and sc_cfg.get("sendkey"):
        try:
            _serverchan(sc_cfg["sendkey"], title, message)
        except Exception as e:
            log.warning("Server酱通知失败: %s", e)
