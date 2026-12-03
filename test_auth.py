# -*- coding: utf-8 -*-
"""登录等待逻辑的离线测试，不读取真实登录态、不访问 12306。"""
import unittest
from unittest.mock import Mock, patch

from auth import _browser_login_confirmed, _wait_for_browser_login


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


if __name__ == "__main__":
    unittest.main()
