# -*- coding: utf-8 -*-
"""纯机票解析、价格与独立开关的离线测试，不访问真实接口。"""
import unittest
from unittest.mock import patch

from air_rail import _tool_payload
from flights import (_flight_cache_clear, _normalize_flight, fetch_city_flights,
                     find_flight_plans)
from planner import Requirement, flight_option, option_identity


SCHEDULE = {
    "code": 200,
    "data": [{
        "FlightNo": "EU2227", "FlightCompany": "成都航空有限公司",
        "FlightDepcode": "SHE", "FlightArrcode": "HYN",
        "FlightDeptimePlanDate": "2026-12-15 08:00:00",
        "FlightArrtimePlanDate": "2026-12-15 10:55:00",
        "FlightDepAirport": "沈阳桃仙", "FlightArrAirport": "台州路桥",
        "StopFlag": "0",
    }],
}
PRICES = {
    "code": 200,
    "data": [{
        "flightno": "EU2227", "oilfee": "140", "tax": "50",
        "cabins": [
            {"classname": "经济舱", "cabincode": "B", "seatnum": 5, "price": 620},
            {"classname": "经济舱", "cabincode": "K", "seatnum": 8, "price": 600},
            {"classname": "经济舱", "cabincode": "W", "seatnum": 0, "price": 500},
        ],
    }],
}


class FlightTests(unittest.TestCase):
    def test_real_tool_text_prefixes_are_decoded(self):
        for prefix, payload in (("Flight search results", SCHEDULE), ("Flight prices", PRICES)):
            result = _tool_payload({"content": [{"type": "text", "text": f"{prefix}: {payload!r}"}]})
            self.assertEqual(result["code"], 200)
            self.assertTrue(result["data"])

    def test_normalize_real_fields(self):
        plan = _normalize_flight(SCHEDULE["data"][0], "2026-12-15")
        self.assertEqual(plan["flight_no"], "EU2227")
        self.assertEqual(plan["start"], "2026-12-15 08:00")
        self.assertEqual(plan["arrive"], "2026-12-15 10:55")
        self.assertEqual(plan["total"], 175)
        self.assertEqual(plan["from"], "沈阳桃仙")
        self.assertEqual(plan["to"], "台州路桥")

    def test_query_uses_two_documented_tools_and_calculates_total(self):
        req = Requirement(from_station="沈阳", to_station="台州", budget=800)
        cfg = {"air_rail": {"api_key": "test", "hide_non_official_carrier": False}}
        with patch("flights.VariflightClient") as client_class:
            client = client_class.return_value
            client.call_tool.side_effect = [SCHEDULE, PRICES]
            plans = find_flight_plans(cfg, req, "2026-12-15")
        self.assertEqual(client.call_tool.call_args_list[0].args[0], "searchFlightsByDepArr")
        self.assertEqual(client.call_tool.call_args_list[1].args[0], "getFlightPriceByCities")
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["base_price"], 600)
        self.assertEqual(plans[0]["cabin_code"], "K")
        self.assertEqual(plans[0]["oil_fee"], 140)
        self.assertEqual(plans[0]["tax"], 50)
        self.assertEqual(plans[0]["total_price"], 790)
        self.assertTrue(plans[0]["reference_available"])
        self.assertIn("score", plans[0])

    def test_budget_uses_total_including_fees(self):
        req = Requirement(from_station="沈阳", to_station="台州", budget=700)
        with patch("flights.VariflightClient") as client_class:
            client_class.return_value.call_tool.side_effect = [SCHEDULE, PRICES]
            self.assertEqual(find_flight_plans({"air_rail": {"api_key": "x",
                                                          "hide_non_official_carrier": False}}, req, "2026-12-15"), [])

    def test_no_available_cabin_is_not_marked_available(self):
        prices = {"data": [{**PRICES["data"][0], "cabins": [
            {"classname": "经济舱", "cabincode": "W", "seatnum": 0, "price": 500}]}]}
        with patch("flights.VariflightClient") as client_class:
            client_class.return_value.call_tool.side_effect = [SCHEDULE, prices]
            plans = find_flight_plans({"air_rail": {"api_key": "x",
                                                     "hide_non_official_carrier": False}}, Requirement(
                from_station="沈阳", to_station="台州"), "2026-12-15")
        self.assertEqual(plans[0]["total_price"], 690)
        self.assertFalse(plans[0]["reference_available"])

    def test_flight_identity_depends_on_date_and_flight_number(self):
        plan = _normalize_flight(SCHEDULE["data"][0], "2026-12-15")
        identity = option_identity(flight_option(plan), "2026-12-15")
        self.assertNotEqual(identity, option_identity(flight_option(plan), "2026-12-16"))
        changed = dict(plan, flight_no="OTHER1")
        self.assertNotEqual(identity, option_identity(flight_option(changed), "2026-12-15"))

    def test_fetch_city_flights_caches_and_skips_price_when_not_wanted(self):
        payload = {"data": [{"FlightNo": "MU5682", "FlightCompany": "中国东方航空股份有限公司",
                             "FlightDepcode": "SHE", "FlightArrcode": "SHA",
                             "FlightDepAirport": "沈阳桃仙", "FlightArrAirport": "上海虹桥",
                             "FlightDeptimePlanDate": "2026-12-15 13:00:00",
                             "FlightArrtimePlanDate": "2026-12-15 15:45:00"}]}
        cfg = {"air_rail": {"api_key": "test"}}
        _flight_cache_clear()
        with patch("flights.VariflightClient") as client_class:
            call = client_class.return_value.call_tool
            call.return_value = payload
            first = fetch_city_flights(cfg, "2026-12-15", "沈阳", "上海", want_price=False)
            second = fetch_city_flights(cfg, "2026-12-15", "沈阳", "上海", want_price=False)
        self.assertEqual(call.call_count, 1)  # 第二次命中缓存，不再计费
        self.assertEqual([f["flight_no"] for f in first], ["MU5682"])
        self.assertEqual(first, second)

    def test_flight_cache_key_separates_price_and_no_price_requests(self):
        schedule = {"data": [{"FlightNo": "MU5682", "FlightDepcode": "SHE",
                              "FlightArrcode": "SHA",
                              "FlightDeptimePlanDate": "2026-12-15 13:00:00",
                              "FlightArrtimePlanDate": "2026-12-15 15:45:00"}]}
        prices = {"data": [{"flightno": "MU5682", "oilfee": "140", "tax": "50",
                            "cabins": [{"classname": "经济舱", "cabincode": "B",
                                        "seatnum": 5, "price": 600}]}]}
        cfg = {"air_rail": {"api_key": "test"}}
        _flight_cache_clear()
        with patch("flights.VariflightClient") as client_class:
            call = client_class.return_value.call_tool
            call.side_effect = lambda name, arguments: (prices if name == "getFlightPriceByCities"
                                                        else schedule)
            without_price = fetch_city_flights(cfg, "2026-12-15", "沈阳", "上海", want_price=False)
            with_price = fetch_city_flights(cfg, "2026-12-15", "沈阳", "上海", want_price=True)
            again_without_price = fetch_city_flights(cfg, "2026-12-15", "沈阳", "上海",
                                                     want_price=False)
        self.assertEqual(call.call_count, 3)  # 两种键各自缓存，互不命中
        self.assertIsNone(without_price[0]["total_price"])
        self.assertEqual(with_price[0]["total_price"], 790)
        self.assertIsNone(again_without_price[0]["total_price"])


if __name__ == "__main__":
    unittest.main()
