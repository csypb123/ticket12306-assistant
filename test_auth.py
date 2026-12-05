# -*- coding: utf-8 -*-
"""登录保持逻辑的离线测试；不读取真实登录态、不访问 12306。"""
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests

import auth
import server
from auth import (_browser_login_confirmed, _wait_for_browser_login, check_login,
                  ensure_login, restore_session, save_session_state)


class AuthTests(unittest.TestCase):
    def test_browser_confirmation_reads_only_login_flag(self):
        context = Mock()
        response = context.request.post.return_value
        response.json.return_value = {"status": True, "data": {"flag": True}}
        self.assertTrue(_browser_login_confirmed(context))
        self.assertEqual(context.request.post.call_args.kwargs["form"], {"_json_att": ""})

    def test_wait_really_polls_until_login(self):
        context, page = Mock(), Mock()
        page.is_closed.return_value = False
        with patch("auth._browser_login_confirmed", side_effect=[False, False, True]) as confirmed:
            _wait_for_browser_login(context, page, timeout=2)
        self.assertEqual(confirmed.call_count, 3)
        self.assertEqual(page.wait_for_timeout.call_args_list[0].args, (2000,))
        self.assertEqual(page.wait_for_timeout.call_count, 2)

    def test_closed_window_has_specific_error(self):
        context, page = Mock(), Mock()
        page.is_closed.return_value = True
        with self.assertRaisesRegex(RuntimeError, "尚未确认登录"):
            _wait_for_browser_login(context, page, timeout=2)

    def test_timeout_has_actionable_error(self):
        context, page = Mock(), Mock()
        page.is_closed.return_value = False
        with self.assertRaisesRegex(RuntimeError, "超时"):
            _wait_for_browser_login(context, page, timeout=0)


class LoginPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.temporary.name, "storage_state.json")
        self.patches = [
            patch("auth.BASE_DIR", self.temporary.name),
            patch("auth.STATE_FILE", self.state_file),
            patch("auth._SESSION_CACHE", None),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temporary.cleanup()

    def write_state(self, value="old-session"):
        state = {
            "cookies": [{
                "name": "JSESSIONID", "value": value, "domain": "kyfw.12306.cn",
                "path": "/", "expires": -1, "httpOnly": True, "secure": True,
                "sameSite": "Lax",
            }],
            "origins": [{"origin": "https://example.test", "localStorage": []}],
        }
        with open(self.state_file, "w", encoding="utf-8") as file:
            json.dump(state, file)

    def test_network_error_is_unknown_not_explicit_logout(self):
        session = Mock()
        session.post.side_effect = requests.ConnectionError("offline")
        self.assertIsNone(check_login(session))
        session.post.side_effect = None
        response = session.post.return_value
        response.raise_for_status.return_value = None
        response.json.return_value = {"status": True, "data": {"flag": False}}
        self.assertFalse(check_login(session))

    def test_cookie_rotation_is_atomically_saved_with_origins(self):
        self.write_state()
        session = requests.Session()
        session.cookies.set("JSESSIONID", "new-session", domain="kyfw.12306.cn", path="/")
        save_session_state(session)
        with open(self.state_file, encoding="utf-8") as file:
            saved = json.load(file)
        self.assertEqual(saved["cookies"][0]["value"], "new-session")
        self.assertTrue(saved["cookies"][0]["httpOnly"])
        self.assertEqual(saved["origins"], [{"origin": "https://example.test", "localStorage": []}])
        self.assertEqual([name for name in os.listdir(self.temporary.name) if name.endswith(".tmp")], [])

    def test_cookie_dropped_in_memory_is_not_resurrected_from_disk(self):
        with open(self.state_file, "w", encoding="utf-8") as file:
            json.dump({"cookies": [
                {"name": "tk", "value": "stale", "domain": "kyfw.12306.cn", "path": "/"},
                {"name": "tk", "value": "fresh", "domain": "kyfw.12306.cn", "path": "/otn"},
            ], "origins": []}, file)
        session = requests.Session()
        session.cookies.set("tk", "fresh", domain="kyfw.12306.cn", path="/otn")
        save_session_state(session)
        with open(self.state_file, encoding="utf-8") as file:
            saved = json.load(file)
        self.assertEqual(
            [cookie["path"] for cookie in saved["cookies"] if cookie["name"] == "tk"],
            ["/otn"])

    def test_restore_reuses_one_session_and_persists_each_rotation(self):
        self.write_state("session-0")

        def rotate(session):
            current = session.cookies.get("JSESSIONID", domain="kyfw.12306.cn", path="/")
            session.cookies.set("JSESSIONID", current + "-new", domain="kyfw.12306.cn", path="/")
            return True

        with patch("auth.check_login", side_effect=rotate) as checked:
            first, first_status = restore_session()
            second, second_status = restore_session()
        self.assertIs(first, second)
        self.assertTrue(first_status)
        self.assertTrue(second_status)
        self.assertEqual(checked.call_count, 2)
        with open(self.state_file, encoding="utf-8") as file:
            saved = json.load(file)
        self.assertEqual(saved["cookies"][0]["value"], "session-0-new-new")

    def test_sso_refresh_replaces_ticket_token_without_password(self):
        session = requests.Session()
        passport_response = Mock()
        passport_response.raise_for_status.return_value = None
        passport_response.json.return_value = {"result_code": 0, "newapptk": "passport-token"}
        client_response = Mock()
        client_response.raise_for_status.return_value = None
        client_response.json.return_value = {
            "result_code": 0, "apptk": "new-ticket-token", "username": "test-account",
        }
        session.post = Mock(side_effect=[passport_response, client_response])
        with patch("auth.check_login", return_value=True):
            self.assertTrue(auth.refresh_login(session))
        self.assertEqual(
            session.cookies.get("tk", domain="kyfw.12306.cn", path="/"), "new-ticket-token")
        self.assertEqual(session.post.call_args_list[0].kwargs["data"], {"appid": "otn"})
        self.assertEqual(session.post.call_args_list[1].kwargs["data"], {"tk": "passport-token"})

    def test_restore_attempts_sso_before_declaring_logout(self):
        self.write_state()
        with patch("auth.check_login", return_value=False), \
                patch("auth.refresh_login", return_value=True) as refreshed:
            session, status = restore_session()
        self.assertIsNotNone(session)
        self.assertTrue(status)
        refreshed.assert_called_once_with(session)

    def test_unknown_network_state_never_opens_qr_login(self):
        existing = Mock()
        with patch("auth.restore_session", return_value=(existing, None)), \
                patch("auth.qr_login") as qr:
            self.assertIs(ensure_login(), existing)
        qr.assert_not_called()

    def test_only_explicit_logout_opens_qr_login(self):
        fresh = Mock()
        with patch("auth.restore_session", return_value=(None, False)), \
                patch("auth.qr_login", return_value=fresh):
            self.assertIs(ensure_login(), fresh)


class KeepaliveTests(unittest.TestCase):
    """主动保活：不等 tk 过期就换新，并区分“被官网拒绝”和“网络异常”。"""

    @staticmethod
    def _reply(payload):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = payload
        return response

    def _sso_session(self, apptk="fresh-token"):
        session = requests.Session()
        session.post = Mock(side_effect=[
            self._reply({"result_code": 0, "newapptk": "passport-token"}),
            self._reply({"result_code": 0, "apptk": apptk, "username": "test-account"}),
        ])
        return session

    def test_duplicate_ticket_token_collapses_to_single_cookie(self):
        state = {"cookies": [
            {"name": "tk", "value": "same", "domain": "kyfw.12306.cn", "path": "/otn"},
            {"name": "tk", "value": "same", "domain": "kyfw.12306.cn", "path": "/"},
        ], "origins": []}
        session = auth.cookies_to_session(state)
        tokens = [cookie for cookie in session.cookies if cookie.name == "tk"]
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0].path, "/otn")

    def test_renewal_replaces_every_old_ticket_token_path(self):
        session = requests.Session()
        session.cookies.set("tk", "stale-otn", domain="kyfw.12306.cn", path="/otn")
        session.cookies.set("tk", "stale-root", domain="kyfw.12306.cn", path="/")
        renewed = self._sso_session()
        session.post = renewed.post
        with patch("auth.check_login", return_value=True):
            self.assertTrue(auth.refresh_login(session))
        tokens = [cookie for cookie in session.cookies if cookie.name == "tk"]
        self.assertEqual([cookie.value for cookie in tokens], ["fresh-token"])

    def test_renewal_keeps_only_the_path_the_server_actually_reads(self):
        session = requests.Session()
        renewed = self._sso_session()
        session.post = renewed.post

        def server_writes_otn_token(current):
            # 官网会在续期响应里回写一条 /otn 的 tk，与上文写到 / 的那条并存。
            current.cookies.set("tk", "fresh-token", domain="kyfw.12306.cn", path="/otn")
            return True

        with patch("auth.check_login", side_effect=server_writes_otn_token):
            self.assertTrue(auth.refresh_login(session))
        tokens = [cookie for cookie in session.cookies if cookie.name == "tk"]
        self.assertEqual([cookie.path for cookie in tokens], ["/otn"])

    def test_keepalive_renews_even_while_ticket_token_still_valid(self):
        session = self._sso_session()
        with patch("auth.check_login", return_value=True):
            status, reason = auth.keepalive(session)
        self.assertTrue(status)
        self.assertIn("uamtk", session.post.call_args_list[0].args[0])
        self.assertIn("tk", reason)

    def test_keepalive_flags_session_kicked_by_another_device(self):
        session = requests.Session()
        session.post = Mock(return_value=self._reply(
            {"result_code": 1, "result_message": "用户未登录"}))
        status, reason = auth.keepalive(session)
        self.assertIs(status, False)
        self.assertIn("设备", reason)

    def test_keepalive_keeps_unknown_when_network_fails(self):
        session = requests.Session()
        session.post = Mock(side_effect=requests.ConnectionError("offline"))
        status, reason = auth.keepalive(session)
        self.assertIsNone(status)
        self.assertIn("网络", reason)

    def test_restore_records_specific_passport_reason(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state_file = os.path.join(temporary.name, "storage_state.json")
        with open(state_file, "w", encoding="utf-8") as file:
            json.dump({"cookies": [{"name": "JSESSIONID", "value": "x",
                                     "domain": "kyfw.12306.cn", "path": "/"}],
                       "origins": []}, file)
        with patch("auth.BASE_DIR", temporary.name), patch("auth.STATE_FILE", state_file), \
                patch("auth._SESSION_CACHE", None), \
                patch("auth.check_login", return_value=False), \
                patch("auth._sso_renew",
                      return_value=(False, "passport 会话已被官网判定未登录（result_code=1）")):
            session, status = restore_session()
        self.assertIsNone(session)
        self.assertIs(status, False)
        self.assertIn("passport", auth.last_result()["reason"])


class LoginApiTests(unittest.TestCase):
    def setUp(self):
        self.old_state = dict(server.STATE)
        server.STATE.update(login_running=False, login_state=None, login_check_ts=0.0,
                            login_last_reason="上一次检查失败", login_ok_ts=0.0)
        self.client = server.app.test_client()

    def tearDown(self):
        server.STATE.clear()
        server.STATE.update(self.old_state)

    def test_unknown_login_status_does_not_start_qr_thread(self):
        with patch("server.check_login_cached", return_value=None), \
                patch("server.threading.Thread") as thread:
            response = self.client.post("/api/login")
        self.assertEqual(response.status_code, 503)
        self.assertIn("无需立即扫码", response.get_json()["message"])
        thread.assert_not_called()

    def test_cached_status_preserves_network_unknown(self):
        with patch("server.restore_session", return_value=(Mock(), None)), \
                patch("server.last_result", return_value={"reason": "网络异常"}):
            self.assertIsNone(server.check_login_cached())
        self.assertIsNone(server.STATE["login_state"])
        self.assertEqual(server.STATE["login_last_reason"], "网络异常")

    def test_successful_cached_status_replaces_stale_failure_reason(self):
        session = Mock()
        with patch("server.restore_session", return_value=(session, True)), \
                patch("server.last_result", return_value={"reason": "当前登录态有效"}):
            self.assertTrue(server.check_login_cached())
        self.assertEqual(server.STATE["login_last_reason"], "当前登录态有效")
        self.assertGreater(server.STATE["login_ok_ts"], 0)

    def test_logout_clears_state_and_reports(self):
        server.STATE.update(grabbing=False, login_state=True, login_ok_ts=123.0)
        with patch("server.logout", return_value=True) as cleared, \
                patch("server.last_result", return_value={"reason": "已退出登录，需要重新扫码"}):
            response = self.client.post("/api/logout")
        cleared.assert_called_once()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])
        self.assertFalse(server.STATE["login_state"])
        self.assertEqual(server.STATE["login_last_reason"], "已退出登录，需要重新扫码")
        self.assertEqual(server.STATE["login_ok_ts"], 0.0)

    def test_logout_rejected_while_grabbing(self):
        server.STATE.update(grabbing=True)
        with patch("server.logout") as cleared:
            response = self.client.post("/api/logout")
        cleared.assert_not_called()
        self.assertEqual(response.status_code, 409)


class LogoutTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.temporary.name, "storage_state.json")
        self.patches = [
            patch("auth.BASE_DIR", self.temporary.name),
            patch("auth.STATE_FILE", self.state_file),
            patch("auth._SESSION_CACHE", None),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temporary.cleanup()

    def test_logout_removes_file_and_records_reason(self):
        with open(self.state_file, "w", encoding="utf-8") as file:
            json.dump({"cookies": [{"name": "tk", "value": "x", "domain": "kyfw.12306.cn",
                                    "path": "/", "expires": -1}], "origins": []}, file)
        session = Mock()
        with patch("auth.cookies_to_session", return_value=session):
            auth.logout()
        self.assertFalse(os.path.exists(self.state_file))
        self.assertEqual(auth.last_result()["status"], False)
        self.assertIn("退出登录", auth.last_result()["reason"])
        session.get.assert_called_once()

    def test_logout_without_state_file_still_records_reason(self):
        auth.logout()
        self.assertEqual(auth.last_result()["status"], False)
        self.assertIn("重新扫码", auth.last_result()["reason"])



class KeepaliveLoopTests(unittest.TestCase):
    def setUp(self):
        self.old_state = dict(server.STATE)
        server.STATE.update(login_state=None, login_check_ts=0.0,
                            login_last_reason="", login_ok_ts=0.0)

    def tearDown(self):
        server.STATE.clear()
        server.STATE.update(self.old_state)

    def test_rejected_session_records_reason_instead_of_silent_false(self):
        session = Mock()
        with patch("server.restore_session", return_value=(session, False)), \
                patch("server.keepalive", return_value=(False, "passport 会话已被官网判定未登录")), \
                patch("server.save_session_state") as saved:
            self.assertIs(server.keepalive_login(), False)
        self.assertIs(server.STATE["login_state"], False)
        self.assertIn("官网", server.STATE["login_last_reason"])
        saved.assert_called_once_with(session)

    def test_dead_local_state_keeps_passport_reason(self):
        with patch("server.restore_session", return_value=(None, False)), \
                patch("server.last_result",
                      return_value={"status": False,
                                    "reason": "passport 会话已被官网判定未登录（result_code=1）"}):
            self.assertIs(server.keepalive_login(), False)
        self.assertIn("passport", server.STATE["login_last_reason"])

    def test_skips_renewal_while_grabbing(self):
        server.STATE.update(grabbing=True, login_state=True)
        with patch("server.restore_session") as restored:
            self.assertIs(server.keepalive_login(), True)
        restored.assert_not_called()

    def test_successful_renewal_updates_last_ok_time(self):
        before = time.time()
        with patch("server.restore_session", return_value=(Mock(), True)), \
                patch("server.keepalive", return_value=(True, "已换新 tk")), \
                patch("server.save_session_state"):
            self.assertTrue(server.keepalive_login())
        self.assertGreaterEqual(server.STATE["login_ok_ts"], before)

    def test_loop_uses_configured_interval(self):
        calls, sleeps = [], []
        stop = threading.Event()

        def fake_keepalive():
            calls.append(1)
            if len(calls) >= 3:
                stop.set()

        with patch("server.keepalive_login", side_effect=fake_keepalive), \
                patch("server.time.sleep", side_effect=sleeps.append):
            thread = server.start_login_keepalive(stop=stop)
            thread.join(timeout=5)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [server.KEEPALIVE_SECONDS] * 2)

    def test_status_exposes_reason_and_last_success(self):
        server.STATE["login_last_reason"] = "passport 会话已被官网判定未登录（多为其它设备登录顶掉）"
        server.STATE["login_ok_ts"] = 1000.0
        client = server.app.test_client()
        with patch("server.check_login_cached", return_value=False):
            payload = client.get("/api/status").get_json()
        self.assertIn("官网", payload["login_reason"])
        self.assertEqual(payload["login_ok_at"], 1000.0)


class FileLogTests(unittest.TestCase):
    def test_setup_logging_writes_log_file_to_disk(self):
        root = logging.getLogger()
        with tempfile.TemporaryDirectory() as temporary:
            path = os.path.join(temporary, "logs", "app.log")
            with patch("server.LOG_FILE", path):
                added = server.setup_web_logging()
            try:
                logging.getLogger("ticket12306.filetest").info("保活巡检")
                for handler in added:
                    handler.flush()
                with open(path, encoding="utf-8") as file:
                    content = file.read()
            finally:
                for handler in added:
                    root.removeHandler(handler)
                    handler.close()
        self.assertIn("保活巡检", content)


if __name__ == "__main__":
    unittest.main()
