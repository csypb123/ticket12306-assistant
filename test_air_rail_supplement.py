# -*- coding: utf-8 -*-
"""枢纽机场补齐的离线测试：不访问任何真实接口。"""
import unittest
from unittest.mock import patch

from air_rail_supplement import (buffer_minutes_for, fetch_city_trains, find_supplement_plans,
                                 _train_cache_clear)
from planner import Requirement


def _train(code, dep, arr, from_station="上海虹桥", to_station="台州"):
    return {"kind": "train", "code": code, "from": from_station, "to": to_station,
            "start_text": dep, "arrive_text": arr, "price": 200.0, "seat": "二等座",
            "from_city": "", "to_city": "", "airline": ""}


def _flight(no, dep, arr, to_code="PVG", to="上海浦东", price=500.0, carrier="MU"):
    return {"kind": "flight", "flight_no": no, "from": "沈阳桃仙", "to": to,
            "from_code": "SHE", "to_code": to_code, "start": dep, "arrive": arr,
            "total_price": price, "carrier": carrier, "airline": "中国东方航空股份有限公司"}


def _bundle(train_legs=(), airports=("SHA",)):
    return {"plans": [],
            "train_pool": {"SHA": list(train_legs)},
            "hub_airports": {"SHA": set(airports)}}


def _cfg(**over):
    cfg = {"air_rail": {"api_key": "test", "hide_non_official_carrier": True,
                        "max_wait": 720, "supplement_cross_city_buffer": 90,
                        "supplement_query_trains": False,
                        "supplement_trains_per_flight": 1,
                        "supplement_max_plans_per_hub": 60,
                        "supplement_same_hub_buffer": 45,
                        "supplement_max_flights_per_hub": 10}}
    cfg["air_rail"].update(over)
    return cfg


class SupplementTests(unittest.TestCase):
    def test_pairs_pvg_flight_with_upstream_train_when_buffer_met(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        flights = [_flight("MU5602", "2026-12-15 09:15", "2026-12-15 11:40")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(_cfg(), Requirement(from_station="沈阳", to_station="台州"),
                                          "2026-12-15", _bundle([leg]))
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertEqual(plan["kind"], "air_rail_supplement")
        self.assertTrue(plan["synthetic"])
        self.assertEqual(plan["waits"], [340])
        self.assertEqual(plan["buffer_minutes"], 90)
        self.assertEqual([l["code"] for l in plan["legs"]], ["MU5602", "G7585"])
        self.assertEqual(plan["total_price"], 500.0)

    def test_buffer_boundary_equal_passes_one_minute_short_fails(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        exact = [_flight("MU1", "2026-12-15 13:00", "2026-12-15 15:50")]   # 90 分钟
        short = [_flight("MU2", "2026-12-15 13:00", "2026-12-15 15:51")]   # 89 分钟
        with patch("air_rail_supplement.fetch_city_flights", return_value=exact):
            self.assertEqual(len(find_supplement_plans(_cfg(), Requirement(), "2026-12-15",
                                                       _bundle([leg]))), 1)
        with patch("air_rail_supplement.fetch_city_flights", return_value=short):
            self.assertEqual(find_supplement_plans(_cfg(), Requirement(), "2026-12-15",
                                                   _bundle([leg])), [])

    def test_overnight_train_counts_as_next_day(self):
        leg = _train("K1", "2026-12-16 06:00", "2026-12-16 12:00")
        flights = [_flight("MU3", "2026-12-15 23:00", "2026-12-16 00:30")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(_cfg(), Requirement(), "2026-12-15", _bundle([leg]))
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["waits"], [330])

    def test_ignores_airports_upstream_already_used(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        flights = [_flight("MU5682", "2026-12-15 13:00", "2026-12-15 15:45", to_code="SHA",
                           to="上海虹桥机场")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(_cfg(), Requirement(), "2026-12-15", _bundle([leg]))
        self.assertEqual(plans, [])

    def test_string_buffer_from_console_is_accepted(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        flights = [_flight("MU1", "2026-12-15 13:30", "2026-12-15 15:50")]   # 90 分钟
        cfg = _cfg(supplement_cross_city_buffer="90")
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(cfg, Requirement(), "2026-12-15", _bundle([leg]))
        self.assertEqual(plans[0]["buffer_minutes"], 90)
        self.assertEqual(buffer_minutes_for(flights[0], leg, cfg["air_rail"]), 90)

    def test_pvg_is_not_special_cased_any_more(self):
        # 浦东走通用同城跨点规则：90 分钟过、89 分钟不过。
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        exact = [_flight("MU1", "2026-12-15 13:30", "2026-12-15 15:50")]   # 90 分钟
        short = [_flight("MU2", "2026-12-15 13:30", "2026-12-15 15:51")]   # 89 分钟
        for flights, expected in ((exact, 1), (short, 0)):
            with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
                self.assertEqual(len(find_supplement_plans(_cfg(), Requirement(), "2026-12-15",
                                                           _bundle([leg]))), expected)
        # 同名枢纽仍然更宽松
        same_hub = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10", from_station="上海浦东")
        self.assertEqual(buffer_minutes_for(exact[0], same_hub, _cfg()["air_rail"]), 45)

    def test_upstream_mode_does_not_touch_12306(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        with patch("air_rail_supplement.fetch_city_flights", return_value=[]), \
                patch("air_rail_supplement.fetch_city_trains",
                      side_effect=AssertionError("上游模式不应查 12306")):
            find_supplement_plans(_cfg(), Requirement(), "2026-12-15", _bundle([leg]))

    def test_uses_12306_trains_and_marks_source(self):
        repo_leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        live = [_train("G7575", "2026-12-15 14:18", "2026-12-15 16:53"),
                _train("G7571", "2026-12-15 16:11", "2026-12-15 19:19")]
        flights = [_flight("MU5602", "2026-12-15 09:15", "2026-12-15 11:40")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights), \
                patch("air_rail_supplement.fetch_city_trains", return_value=live):
            plans = find_supplement_plans(_cfg(supplement_query_trains=True), Requirement(),
                                          "2026-12-15", _bundle([repo_leg]))
        self.assertEqual([p["legs"][1]["code"] for p in plans], ["G7575"])
        self.assertTrue(all(p["train_source"] == "12306" for p in plans))

    def test_falls_back_to_upstream_trains_when_12306_fails(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        flights = [_flight("MU5602", "2026-12-15 09:15", "2026-12-15 11:40")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights), \
                patch("air_rail_supplement.fetch_city_trains", side_effect=RuntimeError("12306 风控")):
            plans = find_supplement_plans(_cfg(supplement_query_trains=True), Requirement(),
                                          "2026-12-15", _bundle([leg]))
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["legs"][1]["code"], "G7585")
        self.assertEqual(plans[0]["train_source"], "upstream")

    def test_live_train_cache_avoids_repeat_12306_queries(self):
        class _FakeTrain:
            def __init__(self, code, start, arrive):
                self.code, self.start_time, self.arrive_time = code, start, arrive
                self.from_station, self.to_station = "上海虹桥", "台州"

        class _FakeClient:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            def query(self, date, from_station, to_station):
                _FakeClient.calls += 1
                return [_FakeTrain("G7575", "14:18", "16:53")]

        _train_cache_clear()
        with patch("air_rail_supplement.QueryClient", _FakeClient):
            first = fetch_city_trains(_cfg(), "2026-12-15", "SHA", "台州")
            second = fetch_city_trains(_cfg(), "2026-12-15", "SHA", "台州")
        self.assertEqual(_FakeClient.calls, 1)
        self.assertEqual(first, second)
        self.assertEqual(first[0]["start_text"], "2026-12-15 14:18")
        self.assertEqual(first[0]["arrive_text"], "2026-12-15 16:53")

    def test_city_without_train_legs_is_skipped(self):
        with patch("air_rail_supplement.fetch_city_flights") as fetch:
            plans = find_supplement_plans(_cfg(), Requirement(), "2026-12-15",
                                          {"plans": [], "train_pool": {}, "hub_airports": {}})
        self.assertEqual(plans, [])
        fetch.assert_not_called()

    def test_limit_keeps_shortest_waits_not_api_order(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        flights = [_flight("MU1", "2026-12-15 09:00", "2026-12-15 11:00"),   # 380 分钟
                   _flight("MU2", "2026-12-15 13:30", "2026-12-15 15:40"),   # 100 分钟
                   _flight("MU3", "2026-12-15 12:00", "2026-12-15 14:00")]   # 200 分钟
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(_cfg(supplement_max_flights_per_hub=2),
                                          Requirement(), "2026-12-15", _bundle([leg]))
        self.assertEqual([p["legs"][0]["code"] for p in plans], ["MU2", "MU3"])

    def test_each_flight_pairs_with_nearest_trains(self):
        # 一个航班可以配多趟车，按等待时长从近到远。
        legs = [_train("G1", "2026-12-15 12:10", "2026-12-15 14:30"),   # 90
                _train("G2", "2026-12-15 13:10", "2026-12-15 15:30"),   # 150
                _train("G3", "2026-12-15 14:10", "2026-12-15 16:30"),   # 210
                _train("G4", "2026-12-15 15:10", "2026-12-15 17:30")]   # 270
        flights = [_flight("MU1", "2026-12-15 09:00", "2026-12-15 10:40")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(_cfg(supplement_trains_per_flight=3),
                                          Requirement(), "2026-12-15", _bundle(legs))
        self.assertEqual([p["legs"][1]["code"] for p in plans], ["G1", "G2", "G3"])
        self.assertEqual([p["waits"][0] for p in plans], [90, 150, 210])

    def test_max_plans_per_hub_caps_total(self):
        legs = [_train("G1", "2026-12-15 12:10", "2026-12-15 14:30"),
                _train("G2", "2026-12-15 13:10", "2026-12-15 15:30")]
        flights = [_flight("MU1", "2026-12-15 09:00", "2026-12-15 10:40"),
                   _flight("MU2", "2026-12-15 09:30", "2026-12-15 11:10")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(
                _cfg(supplement_trains_per_flight=2, supplement_max_plans_per_hub=3),
                Requirement(), "2026-12-15", _bundle(legs))
        self.assertEqual(len(plans), 3)
        self.assertEqual([p["waits"][0] for p in plans], sorted(p["waits"][0] for p in plans))

    def test_string_false_price_flag_means_no_price_query(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        cfg = _cfg(supplement_flight_price="false")
        with patch("air_rail_supplement.fetch_city_flights", return_value=[]) as fetch:
            find_supplement_plans(cfg, Requirement(), "2026-12-15", _bundle([leg]))
        self.assertFalse(fetch.call_args.kwargs["want_price"])


if __name__ == "__main__":
    unittest.main()
