# -*- coding: utf-8 -*-
"""独立登录保活命令的离线测试；不读取真实登录态、不访问 12306。"""
import unittest
from unittest.mock import Mock, patch

import login_keepalive


class LoginKeepaliveTests(unittest.TestCase):
    def test_missing_state_never_opens_login_window(self):
        with patch("login_keepalive.os.path.exists", return_value=False), \
                patch("login_keepalive.restore_session") as restore:
            self.assertEqual(login_keepalive.run_once(), 1)
        restore.assert_not_called()

    def test_valid_session_refreshes_and_persists_state(self):
        session = Mock()
        with patch("login_keepalive.os.path.exists", return_value=True), \
                patch("login_keepalive.restore_session", return_value=(session, True)), \
                patch("login_keepalive.keepalive", return_value=(True, "已续期")) as refresh, \
                patch("login_keepalive.save_session_state") as persist:
            self.assertEqual(login_keepalive.run_once(), 0)
        refresh.assert_called_once_with(session)
        persist.assert_called_once_with(session)

    def test_explicit_logout_requires_manual_qr_login(self):
        with patch("login_keepalive.os.path.exists", return_value=True), \
                patch("login_keepalive.restore_session", return_value=(None, False)), \
                patch("login_keepalive.last_result", return_value={"reason": "官网明确失效"}), \
                patch("login_keepalive.keepalive") as refresh:
            self.assertEqual(login_keepalive.run_once(), 1)
        refresh.assert_not_called()

    def test_network_unknown_preserves_state_and_returns_retry_code(self):
        session = Mock()
        with patch("login_keepalive.os.path.exists", return_value=True), \
                patch("login_keepalive.restore_session", return_value=(session, None)), \
                patch("login_keepalive.keepalive", return_value=(None, "网络异常")), \
                patch("login_keepalive.save_session_state"):
            self.assertEqual(login_keepalive.run_once(), 2)


if __name__ == "__main__":
    unittest.main()
