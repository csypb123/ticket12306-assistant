# -*- coding: utf-8 -*-
"""承运人识别与 12306 直连白名单的离线测试。"""
import unittest

from carriers import (OFFICIAL_AS_OF, carrier_code, carrier_label, carrier_name,
                      is_official_carrier)


class CarrierTests(unittest.TestCase):
    def test_code_from_flight_number_prefix(self):
        self.assertEqual(carrier_code("MU5101"), "MU")
        self.assertEqual(carrier_code("9C8701"), "9C")
        self.assertEqual(carrier_code("3U8881"), "3U")
        self.assertEqual(carrier_code("mu5101"), "MU")
        self.assertEqual(carrier_code("  GY7324 "), "GY")

    def test_code_from_chinese_airline_name(self):
        self.assertEqual(carrier_code("", "中国东方航空"), "MU")
        self.assertEqual(carrier_code("", "上航"), "FM")
        self.assertEqual(carrier_code("", "中国南方航空股份有限公司"), "CZ")

    def test_unknown_carrier_is_empty_not_guess(self):
        self.assertEqual(carrier_code("", "吉祥航空"), "")
        self.assertEqual(carrier_code("", ""), "")
        self.assertEqual(carrier_code("G1234"), "")

    def test_official_membership(self):
        self.assertTrue(is_official_carrier("MU"))
        self.assertTrue(is_official_carrier("FM"))
        self.assertFalse(is_official_carrier("GY"))
        self.assertFalse(is_official_carrier(""))

    def test_whitelist_override(self):
        self.assertTrue(is_official_carrier("HU", {"HU"}))
        self.assertFalse(is_official_carrier("MU", {"HU"}))

    def test_labels(self):
        self.assertEqual(carrier_name("MU"), "中国东方航空")
        self.assertEqual(carrier_label("MU"), "中国东方航空（12306 直连，2025-12 口径）")
        self.assertEqual(carrier_label("GY"), "GY（未接入 12306）")
        self.assertEqual(carrier_label(""), "承运人未知")
        self.assertEqual(OFFICIAL_AS_OF, "2025-12")


if __name__ == "__main__":
    unittest.main()
