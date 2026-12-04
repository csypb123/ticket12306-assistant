# -*- coding: utf-8 -*-
"""纯机票按 12306 直连承运人过滤的离线测试。"""
import unittest
from unittest.mock import patch

from flights import find_flight_plans
from planner import Requirement


def rows(flight_no):
    schedule = {"data": [{
        "flightNo": flight_no, "FlightCompany": "中国东方航空",
        "departureDateTime": "2026-12-20 08:00", "arrivalDateTime": "2026-12-20 10:00",
        "FlightDepcode": "BJS", "FlightArrcode": "CTU", "StopFlag": "0",
    }]}
    price = {"data": [{"flightno": flight_no, "cabinList": [
        {"cabinclass": 1, "price": 500, "seatnum": "9", "classname": "经济舱"}]}]}
    return schedule, price


def query(cfg, flight_no="MU5101"):
    schedule, price = rows(flight_no)
    req = Requirement(from_station="北京", to_station="成都", seat_prefs=["二等座"])
    cfg = {"air_rail": {"api_key": "test", "from_code": "BJS", "to_code": "CTU", **cfg}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def call_tool(self, name, arguments):
            return schedule if name == "searchFlightsByDepArr" else price

    with patch("flights.VariflightClient", FakeClient):
        return find_flight_plans(cfg, req, "2026-12-20")


class FlightCarrierTests(unittest.TestCase):
    def test_official_carrier_plan_kept(self):
        plans = query({})
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["carrier"], "MU")
        self.assertTrue(plans[0]["official_carrier"])

    def test_non_official_hidden(self):
        self.assertEqual(query({}, flight_no="GY7324"), [])

    def test_non_official_kept_with_flag(self):
        plans = query({"hide_non_official_carrier": False}, flight_no="GY7324")
        self.assertEqual(len(plans), 1)
        self.assertTrue(plans[0]["hidden_by_carrier"])
        self.assertFalse(plans[0]["official_carrier"])


if __name__ == "__main__":
    unittest.main()
