# -*- coding: utf-8 -*-
"""扫码登录 + cookie 持久化。

用 Playwright 打开 12306 登录页，用户用铁路 12306 App 扫码。
登录状态保存到 storage_state.json，后续启动自动复用；失效再重扫。
"""
import json
import logging
import os

import requests

log = logging.getLogger("ticket12306.auth")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "storage_state.json")
LOGIN_URL = "https://kyfw.12306.cn/otn/resources/login.html"
CHECK_USER_URL = "https://kyfw.12306.cn/otn/login/checkUser"
HOME_URL = "https://kyfw.12306.cn/otn/view/index.html"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
}


def cookies_to_session(state, session=None):
    """把 Playwright storage_state 里的 cookie 灌进 requests.Session。"""
    session = session or requests.Session()
    session.headers.update(HEADERS)
    for c in state.get("cookies", []):
        session.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
    return session


def check_login(session):
    """用 checkUser 接口确认登录态是否有效。"""
    try:
        resp = session.post(CHECK_USER_URL, data={"_json_att": ""}, timeout=10)
        data = resp.json()
        return bool(data.get("data", {}).get("flag"))
    except Exception:
        return False


def load_session():
    """从本地缓存恢复登录态；无效返回 None。"""
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        session = cookies_to_session(state)
        if check_login(session):
            log.info("本地登录态有效，免扫码")
            return session
        log.info("本地登录态已失效，需要重新扫码")
    except Exception as e:
        log.warning("读取登录态失败: %s", e)
    return None


def _browser_login_confirmed(context):
    """在浏览器 Cookie 上下文中检查登录，不记录响应或 Cookie。"""
    try:
        response = context.request.post(
            CHECK_USER_URL, form={"_json_att": ""}, timeout=10_000,
            headers={"Referer": LOGIN_URL, "Origin": "https://kyfw.12306.cn",
                     "X-Requested-With": "XMLHttpRequest"})
        data = response.json()
        return bool(data.get("data", {}).get("flag"))
    except Exception as exc:
        log.info("等待 12306 登录确认：%s", type(exc).__name__)
        return False


def _wait_for_browser_login(context, page, timeout=300):
    """真正轮询直到已登录；不要在未知状态下提前保存并关闭浏览器。"""
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if page.is_closed():
            raise RuntimeError("登录窗口已关闭，但 12306 尚未确认登录")
        if _browser_login_confirmed(context):
            return
        page.wait_for_timeout(2000)
    raise RuntimeError("等待扫码登录超时（5 分钟）；请重新打开二维码，并在 App 中确认登录")


def qr_login(headless=False):
    """弹浏览器扫码登录，确认有效后才保存状态并关闭窗口。"""
    from playwright.sync_api import sync_playwright

    session = None
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, args=["--disable-blink-features=AutomationControlled"])
        context = browser.new_context()
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = context.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        print("\n" + "=" * 50)
        print("请在浏览器中点击【扫码登录】，用铁路 12306 App 扫码并在 App 中确认")
        print("脚本会每 2 秒检查登录状态；确认成功后才关闭窗口")
        print("=" * 50 + "\n")
        try:
            _wait_for_browser_login(context, page)
            context.storage_state(path=STATE_FILE)
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            session = cookies_to_session(state)
            if not check_login(session):
                session = None
                raise RuntimeError("浏览器已确认登录，但本地会话校验失败；请查看日志后重试")
        finally:
            browser.close()

    log.info("登录成功，登录态已保存到 %s", STATE_FILE)
    return session


def ensure_login():
    """优先复用本地登录态，否则扫码。返回 requests.Session。"""
    session = load_session()
    if session is None:
        session = qr_login()
    return session


def open_unpaid_order_page():
    """抢到票后：用保存的登录态打开浏览器，停在未完成订单页供用户支付。"""
    from playwright.sync_api import sync_playwright

    p = sync_playwright().start()
    browser = p.chromium.launch(headless=False, args=["--disable-blink-features=AutomationControlled"])
    context = browser.new_context(storage_state=STATE_FILE if os.path.exists(STATE_FILE) else None)
    # 隐藏自动化特征，避免 12306 页面卡加载
    context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    page = context.new_page()
    page.goto("https://kyfw.12306.cn/otn/queryOrder/initNoComplete", wait_until="domcontentloaded")
    print("浏览器已打开未完成订单页，请核对订单并手动支付（30 分钟内）。")
    print("支付完成后可直接关闭浏览器；此窗口由你手动关闭，脚本不代付。")
    # 保持打开，直到用户关闭浏览器
    try:
        page.wait_for_event("close", timeout=0)
    except Exception:
        pass
    finally:
        browser.close()
        p.stop()
