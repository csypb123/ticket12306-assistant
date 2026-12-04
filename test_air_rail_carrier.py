# -*- coding: utf-8 -*-
"""空铁方案按 12306 直连承运人过滤的离线测试。"""
import unittest
from unittest.mock import patch

from air_rail import _plan_carriers, find_air_rail_plans
from planner import Requirement


def payload(flight_no):
    return {"data": {"plans": [{
        "id": "p1",
        "flightInfo": {"fnum": flight_no, "depCityName": "北京", "arrCityName": "西安",
                       "depTime": "08:00", "arrTime": "10:00", "price": "500"},
        "trainInfo": {"trainNo": "G87", "fromStation": "西安北", "toStation": "成都东",
                      "startTime": "14:30", "arriveTime": "18:30", "price": "300"},
    }]}}


def query(cfg, flight_no="MU1234"):
    req = Requirement(from_station="北京", to_station="成都", seat_prefs=["二等座"])
    cfg = {"air_rail": {"api_key": "test", "min_transfer": 120, **cfg}}
    with patch("air_rail.VariflightClient") as client_class:
        client_class.return_value.query.return_value = payload(flight_no)
        return find_air_rail_plans(cfg, req, "2026-12-20")


class AirRailCarrierTests(unittest.TestCase):
    def test_plan_carriers_flags_unknown(self):
        legs = [{"kind": "flight", "code": "GY7324", "airline": ""},
                {"kind": "train", "code": "G87", "airline": ""}]
        self.assertEqual(_plan_carriers(legs), (["GY"], False))
        legs[0]["code"] = ""
        self.assertEqual(_plan_carriers(legs), ([], True))

    def test_non_official_hidden_by_default(self):
        self.assertEqual(query({}, flight_no="GY7324"), [])

    def test_non_official_kept_when_switch_off(self):
        plans = query({"hide_non_official_carrier": False}, flight_no="GY7324")
        self.assertEqual(len(plans), 1)
        self.assertFalse(plans[0]["official_carrier"])
        self.assertTrue(plans[0]["hidden_by_carrier"])

    def test_official_plan_is_labelled(self):
        plans = query({})
        self.assertEqual(len(plans), 1)
        self.assertTrue(plans[0]["official_carrier"])
        self.assertEqual(plans[0]["carriers"], ["MU"])
        self.assertEqual(plans[0]["carrier_labels"],
                         ["中国东方航空（12306 直连，2025-12 口径）"])
        self.assertNotIn("hidden_by_carrier", plans[0])

    def test_whitelist_config_override(self):
        self.assertEqual(query({"official_carriers": ["GY"]}), [])
        self.assertEqual(len(query({"official_carriers": ["GY"]}, flight_no="GY7324")), 1)

    def test_invalid_whitelist_falls_back_to_default(self):
        self.assertEqual(len(query({"official_carriers": None})), 1)
        self.assertEqual(len(query({"official_carriers": "MU"})), 1)


if __name__ == "__main__":
    unittest.main()
