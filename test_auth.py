# -*- coding: utf-8 -*-
"""登录保持逻辑的离线测试；不读取真实登录态、不访问 12306。"""
import json
import os
import tempfile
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


class LoginApiTests(unittest.TestCase):
    def setUp(self):
        self.old_state = dict(server.STATE)
        server.STATE.update(login_running=False, login_state=None, login_check_ts=0.0)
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
        with patch("server.restore_session", return_value=(Mock(), None)):
            self.assertIsNone(server.check_login_cached())
        self.assertIsNone(server.STATE["login_state"])


if __name__ == "__main__":
    unittest.main()
