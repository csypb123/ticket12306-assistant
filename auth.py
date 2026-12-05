# -*- coding: utf-8 -*-
"""扫码登录、Cookie 续期回写与登录态持久化。

用 Playwright 打开 12306 登录页，用户用铁路 12306 App 扫码。登录状态保存到
storage_state.json；官网轮换的 Cookie 会同步回写，避免把可续期的会话提前丢弃。
网络故障与官网明确退出严格区分，只有后者才要求重新扫码。
"""
import json
import logging
import os
import tempfile
import threading
import time

import requests

log = logging.getLogger("ticket12306.auth")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "storage_state.json")
LOGIN_URL = "https://kyfw.12306.cn/otn/resources/login.html"
CHECK_USER_URL = "https://kyfw.12306.cn/otn/login/checkUser"
LOGOUT_URL = "https://kyfw.12306.cn/otn/login/loginOut"
UAMTK_URL = "https://kyfw.12306.cn/passport/web/auth/uamtk"
UAMAUTH_URL = "https://kyfw.12306.cn/otn/uamauthclient"
HOME_URL = "https://kyfw.12306.cn/otn/view/index.html"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
}
CHECK_HEADERS = {
    "Referer": LOGIN_URL,
    "Origin": "https://kyfw.12306.cn",
    "X-Requested-With": "XMLHttpRequest",
}

# 状态页、联系人同步和抢票共用内存会话，避免不同 Cookie 副本互相覆盖。
_STATE_LOCK = threading.RLock()
_SESSION_CACHE = None
# 最近一次检查的结论；只含可读原因，不含任何 Cookie 值。
_LAST_RESULT = {"status": None, "reason": "尚未检查登录态"}


def last_result():
    """返回最近一次登录态检查的 (状态, 原因)，供控制台展示与日志诊断。"""
    return dict(_LAST_RESULT)


def _record(status, reason):
    _LAST_RESULT.update(status=status, reason=reason)
    return status


def _dedupe_cookies(cookies):
    """同名同域同值只留一条，保留路径更具体的那条（请求头里也是它先发）。

    官网续期会在 / 和 /otn 各留一份 tk，两个值一旦不同，服务端只会读先发的那条，
    新令牌就被旧值盖住了。
    """
    kept, seen = [], {}
    for cookie in cookies:
        key = (cookie.get("name"), cookie.get("domain"), cookie.get("value"))
        index = seen.get(key)
        if index is None:
            seen[key] = len(kept)
            kept.append(cookie)
            continue
        if len(cookie.get("path", "/")) > len(kept[index].get("path", "/")):
            kept[index] = cookie
    return kept


def cookies_to_session(state, session=None):
    """把 Playwright storage_state 里的 Cookie 灌进 requests.Session。"""
    session = session or requests.Session()
    session.headers.update(HEADERS)
    for cookie in _dedupe_cookies(state.get("cookies", [])):
        session.cookies.set(
            cookie["name"], cookie["value"], domain=cookie.get("domain"),
            path=cookie.get("path", "/"))
    return session


def _keep_most_specific(session, name):
    """同名 Cookie 只留路径最具体的那条：它就是请求时排在最前、服务端真正读到的那条。"""
    matches = [cookie for cookie in session.cookies if cookie.name == name]
    if len(matches) < 2:
        return
    keep = max(matches, key=lambda cookie: len(cookie.path or "/"))
    for cookie in matches:
        if cookie is not keep:
            session.cookies.clear(cookie.domain, cookie.path, cookie.name)


def _set_cookie_single(session, name, value, domain="kyfw.12306.cn", path="/"):
    """同名 Cookie 只留一条：先清掉其它路径上的旧副本，再写入新值。"""
    for cookie in list(session.cookies):
        if cookie.name == name:
            session.cookies.clear(cookie.domain, cookie.path, cookie.name)
    session.cookies.set(name, value, domain=domain, path=path)


def _state_signature():
    try:
        stat = os.stat(STATE_FILE)
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def _read_state():
    with open(STATE_FILE, "r", encoding="utf-8") as file:
        state = json.load(file)
    if not isinstance(state, dict) or not isinstance(state.get("cookies", []), list):
        raise ValueError("登录态文件结构不正确")
    state.setdefault("cookies", [])
    state.setdefault("origins", [])
    return state


def _write_state(state):
    """同目录原子替换，避免控制台异常退出留下半个 JSON 文件。"""
    descriptor, temporary = tempfile.mkstemp(prefix=".storage_state-", suffix=".tmp", dir=BASE_DIR)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, STATE_FILE)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _cache_session(session):
    global _SESSION_CACHE
    _SESSION_CACHE = {
        "path": STATE_FILE, "signature": _state_signature(), "session": session,
    }


def save_session_state(session, state=None):
    """合并并持久化官网轮换的 Cookie；绝不打印 Cookie 内容。"""
    with _STATE_LOCK:
        if state is None:
            try:
                state = _read_state()
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                state = {"cookies": [], "origins": []}
        saved = {
            (c.get("name"), c.get("domain"), c.get("path", "/")): dict(c)
            for c in state.get("cookies", [])
        }
        # 内存会话里出现过的 Cookie 名称以内存为准：官网删掉或合并掉的旧副本不能从磁盘复活。
        session_keys = {(cookie.name, cookie.domain or "kyfw.12306.cn", cookie.path or "/")
                        for cookie in session.cookies}
        session_names = {key[0] for key in session_keys}
        for key in list(saved):
            if key[0] in session_names and key not in session_keys:
                del saved[key]
        for cookie in session.cookies:
            domain = cookie.domain or "kyfw.12306.cn"
            path = cookie.path or "/"
            key = (cookie.name, domain, path)
            item = saved.get(key, {"name": cookie.name, "domain": domain, "path": path})
            item.update({
                "name": cookie.name, "value": cookie.value, "domain": domain, "path": path,
                "expires": int(cookie.expires) if cookie.expires else -1,
                "secure": bool(cookie.secure),
            })
            rest = getattr(cookie, "_rest", {}) or {}
            if "HttpOnly" in rest:
                item["httpOnly"] = True
            else:
                item.setdefault("httpOnly", False)
            same_site = rest.get("SameSite") or rest.get("samesite")
            if same_site:
                item["sameSite"] = str(same_site).capitalize()
            else:
                item.setdefault("sameSite", "Lax")
            saved[key] = item
        now = time.time()
        state["cookies"] = _dedupe_cookies([
            item for item in saved.values()
            if float(item.get("expires", -1)) <= 0 or float(item["expires"]) > now
        ])
        state.setdefault("origins", [])
        _write_state(state)


def save_browser_state(context):
    """原子保存浏览器最新状态，并让当前进程立即复用这份会话。"""
    with _STATE_LOCK:
        state = context.storage_state()
        _write_state(state)
        session = cookies_to_session(state)
        _cache_session(session)
        return session


def check_login(session):
    """True=已登录，False=官网明确未登录，None=网络或响应异常、暂不能确定。"""
    try:
        response = session.post(
            CHECK_USER_URL, data={"_json_att": ""}, timeout=10, headers=CHECK_HEADERS)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            return None
        return bool(payload["data"].get("flag"))
    except Exception as exc:
        log.info("暂时无法确认 12306 登录态：%s", type(exc).__name__)
        return None


def _sso_renew(session):
    """用官方 SSO 换新 tk；返回 (状态, 原因)，原因只用于日志、不含任何敏感值。"""
    try:
        response = session.post(
            UAMTK_URL, data={"appid": "otn"}, timeout=10,
            headers={**CHECK_HEADERS, "Referer": "https://kyfw.12306.cn/passport/web/login"})
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        return None, f"uamtk 网络异常：{type(exc).__name__}"
    if payload.get("result_code") != 0 or not payload.get("newapptk"):
        return False, (
            "passport 会话已被官网判定未登录（result_code=%s）：多为手机 App 等其它设备"
            "登录顶掉，或闲置超过官网时限" % payload.get("result_code"))
    try:
        response = session.post(
            UAMAUTH_URL, data={"tk": payload["newapptk"]}, timeout=10, headers=CHECK_HEADERS)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        return None, f"uamauthclient 网络异常：{type(exc).__name__}"
    token = payload.get("apptk")
    if payload.get("result_code") != 0 or not token or not payload.get("username"):
        return False, f"车票页令牌握手被拒绝（result_code={payload.get('result_code')}）"
    _set_cookie_single(session, "tk", token)
    status = check_login(session)
    # 官网会在续期响应里再回写一条 /otn 的 tk，只保留服务端实际读到的那条。
    _keep_most_specific(session, "tk")
    if status is True:
        return True, "已通过官方 SSO 换新 tk"
    if status is None:
        return None, "已换新 tk，但网络异常、暂不能确认登录态"
    return False, "已换新 tk，但官网仍判定未登录"


def refresh_login(session):
    """使用官网 SSO 换取新的车票页令牌；护照会话也失效才返回 False。"""
    status, reason = _sso_renew(session)
    if status is True:
        log.info("已通过 12306 官方 SSO 自动续期，无需扫码")
    elif status is False:
        log.info("12306 SSO 明确拒绝续期：%s", reason)
    else:
        log.info("12306 SSO 自动续期暂时不可用（网络异常）")
    _record(status, reason)
    return status


def keepalive(session):
    """主动保活：即使 tk 仍有效，也先握手 passport 换新 tk，避免闲置被动过期。

    返回 (状态, 原因)：True=已续期，False=官网明确拒绝（只能重新扫码），
    None=网络异常、暂无法确认（保留现有会话，不要求扫码）。
    """
    status, reason = _sso_renew(session)
    if status is not None:
        return status, reason
    # SSO 只是网络不通，不等于退出：再单独确认一次车票页登录态。
    fallback = check_login(session)
    if fallback is True:
        return True, "SSO 暂时不可用，但车票页登录态仍有效"
    if fallback is False:
        return False, "车票页登录态已失效，且 SSO 暂时不可用"
    return None, "网络异常，暂时无法确认登录态（已保留现有会话）"


def restore_session():
    """返回 (会话, 状态)；状态为三态，网络未知时保留会话且不要求扫码。"""
    global _SESSION_CACHE
    with _STATE_LOCK:
        if not os.path.exists(STATE_FILE):
            _SESSION_CACHE = None
            _record(False, "本地没有登录态文件，需要扫码登录")
            return None, False
        signature = _state_signature()
        try:
            cached = _SESSION_CACHE
            if (cached and cached["path"] == STATE_FILE
                    and cached["signature"] == signature):
                session = cached["session"]
            else:
                session = cookies_to_session(_read_state())
        except Exception as exc:
            _SESSION_CACHE = None
            log.warning("读取登录态失败，需要重新扫码：%s", type(exc).__name__)
            _record(False, "读取登录态失败（文件损坏或被占用），需要重新扫码")
            return None, False

        status = check_login(session)
        if status is True:
            reason = "本地登录态有效，免扫码"
        elif status is None:
            reason = "网络异常，暂时无法确认登录态（已保留现有会话）"
        else:
            # refresh_login 会把 SSO 的具体结论（拒绝/网络）写进 _LAST_RESULT。
            status = refresh_login(session)
            reason = _LAST_RESULT["reason"]
        try:
            # checkUser / SSO 会轮换 Cookie，必须立即保存最新副本。
            save_session_state(session)
        except Exception as exc:
            # 内存会话仍可使用，但应明确记录持久化失败，便于诊断。
            log.warning("登录 Cookie 回写失败：%s", type(exc).__name__)
        _cache_session(session)
        _record(status, reason)
        if status is True:
            log.info("本地登录态有效，免扫码")
            return session, True
        if status is None:
            log.warning("官网暂时无法确认登录态；保留现有会话，不触发重复扫码")
            return session, None
        log.info("官网已明确判定本地登录态和 SSO 均失效，需要重新扫码：%s", reason)
        return None, False


def load_session(allow_unknown=False):
    """恢复登录态；allow_unknown=True 时，网络故障不阻止后续接口自行重试。"""
    session, status = restore_session()
    if session is not None and (status is True or allow_unknown):
        return session
    return None


def logout():
    """退出登录：尽力通知官网注销会话，删除本地登录态文件并清空内存缓存。

    只清理本地，不会自动重新扫码；后台保活任务在没有登录态时只会记录失败。
    """
    global _SESSION_CACHE
    with _STATE_LOCK:
        session = (_SESSION_CACHE or {}).get("session")
        if session is None and os.path.exists(STATE_FILE):
            try:
                session = cookies_to_session(_read_state())
            except Exception:
                session = None
        if session is not None:
            try:
                session.get(LOGOUT_URL, timeout=10, headers=CHECK_HEADERS)
            except Exception as exc:
                log.info("通知 12306 注销失败（不影响本地退出）：%s", type(exc).__name__)
        _SESSION_CACHE = None
        try:
            os.remove(STATE_FILE)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("删除登录态文件失败：%s", type(exc).__name__)
        _record(False, "已退出登录，需要重新扫码")
        return True


def _browser_login_confirmed(context):
    """在浏览器 Cookie 上下文中检查登录，不记录响应或 Cookie。"""
    try:
        response = context.request.post(
            CHECK_USER_URL, form={"_json_att": ""}, timeout=10_000,
            headers=CHECK_HEADERS)
        data = response.json()
        return bool(data.get("data", {}).get("flag"))
    except Exception as exc:
        log.info("等待 12306 登录确认：%s", type(exc).__name__)
        return False


def _wait_for_browser_login(context, page, timeout=300):
    """真正轮询直到已登录；不要在未知状态下提前保存并关闭浏览器。"""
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
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=headless, args=["--disable-blink-features=AutomationControlled"])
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
            session = save_browser_state(context)
            status = check_login(session)
            if status is False:
                status = refresh_login(session)
            save_session_state(session)
            _cache_session(session)
            if status is False:
                session = None
                raise RuntimeError("浏览器已确认登录，但本地会话被官网明确拒绝；请查看日志后重试")
            if status is None:
                log.warning("浏览器已确认登录；本地二次校验暂时不可用，保留浏览器会话")
        finally:
            browser.close()

    log.info("登录成功，登录态已保存到 %s", STATE_FILE)
    return session


def ensure_login():
    """优先复用本地登录态；仅官网明确失效或无可用会话时扫码。"""
    session, _ = restore_session()
    if session is not None:
        return session
    return qr_login()


def open_unpaid_order_page():
    """抢到票后：用保存的登录态打开浏览器，停在未完成订单页供用户支付。"""
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    browser = playwright.chromium.launch(
        headless=False, args=["--disable-blink-features=AutomationControlled"])
    context = browser.new_context(storage_state=STATE_FILE if os.path.exists(STATE_FILE) else None)
    context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    page = context.new_page()
    page.goto("https://kyfw.12306.cn/otn/queryOrder/initNoComplete", wait_until="domcontentloaded")
    print("浏览器已打开未完成订单页，请核对订单并手动支付（30 分钟内）。")
    print("支付完成后可直接关闭浏览器；此窗口由你手动关闭，脚本不代付。")
    try:
        page.wait_for_event("close", timeout=0)
    except Exception:
        pass
    finally:
        try:
            # 支付页可能刷新登录 Cookie，关闭前同步回控制台。
            save_browser_state(context)
        except Exception as exc:
            log.info("关闭订单页前未能回写浏览器状态：%s", type(exc).__name__)
        browser.close()
        playwright.stop()
