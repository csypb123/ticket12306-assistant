# -*- coding: utf-8 -*-
"""12306 登录保活：供 Windows 计划任务定时调用。

该脚本只执行一次官方登录态检查与 SSO 续期，然后立即退出：
- 登录有效：换新 tk 并原子回写 Cookie；
- 网络异常：保留现有登录态，返回 2；
- 官网明确拒绝：返回 1，等待下次扫码；绝不自动打开登录窗口。
"""
import argparse
import logging
import os
import sys

from auth import STATE_FILE, keepalive, last_result, restore_session, save_session_state

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "login_keepalive.log")

log = logging.getLogger("ticket12306.login_keepalive")


def setup_logging(to_console=False):
    os.makedirs(LOG_DIR, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    if to_console and not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)


def run_once():
    """执行一轮保活。返回 0=成功，1=官网明确要求重新扫码，2=网络异常但已保留状态。"""
    if not os.path.exists(STATE_FILE):
        log.warning("本地没有登录态文件，登录保活未运行；下次扫码后会自动生效")
        return 1

    session, _ = restore_session()
    if session is None:
        log.warning("登录保活终止：%s", last_result()["reason"])
        return 1

    status, reason = keepalive(session)
    try:
        save_session_state(session)
    except Exception as exc:
        # 本次官网响应已在内存会话中，先明确记录磁盘回写问题。
        log.warning("登录保活后写回本地状态失败：%s", type(exc).__name__)

    if status is True:
        log.info("登录保活成功：%s", reason)
        return 0
    if status is None:
        log.warning("登录保活暂不能确认：%s（已保留现有登录态）", reason)
        return 2
    log.warning("登录保活被官网明确拒绝：%s（需要重新扫码）", reason)
    return 1


def main():
    parser = argparse.ArgumentParser(description="12306 登录保活（单次执行）")
    parser.add_argument("--quiet", action="store_true", help="只写日志文件，不在终端输出")
    args = parser.parse_args()
    setup_logging(to_console=not args.quiet)
    code = run_once()
    if not args.quiet:
        print("12306 登录保活完成", {"exit_code": code})
    return code


if __name__ == "__main__":
    sys.exit(main())
