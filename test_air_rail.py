# -*- coding: utf-8 -*-
"""空铁适配与混合方案排序的离线测试，不访问生产接口、不下单。"""
import unittest
from unittest.mock import Mock, patch

from air_rail import (VariflightClient, _connection_city_matches, _decode_http_json,
                      _normalize_plan, _tool_payload, find_air_rail_bundle,
                      find_air_rail_plans, resolve_city_code)
from planner import Requirement, air_rail_option, direct_option, rank_mixed_options, transfer_option


class FakeTrain:
    def __init__(self, code, duration, start="08:00"):
        self.code = code
        self.duration = f"{duration // 60:02d}:{duration % 60:02d}"
        self.start_time = start

    def duration_minutes(self):
        h, m = self.duration.split(":")
        return int(h) * 60 + int(m)

    def start_minutes(self):
        h, m = self.start_time.split(":")
        return int(h) * 60 + int(m)

    def has_seat(self, seat):
        return seat == "二等座"


def _transfer_payload(fnum, train_no, dep, arr, train_start, train_arrive, date=None):
    """一个“航班 + 火车”方案；date 为空时只给 HH:MM，日期由调用方传入。"""
    stamp = (lambda value: value) if not date else (lambda value: f"{date} {value}")
    return {"data": {"plans": [{
        "flightInfo": {"fnum": fnum, "depCityName": "沈阳", "arrCityName": "上海",
                       "depTime": stamp(dep), "arrTime": stamp(arr),
                       "price": "¥500", "cabinName": "经济舱"},
        "trainInfo": {"trainNo": train_no, "fromStation": "上海虹桥", "toStation": "台州",
                      "startTime": stamp(train_start), "arriveTime": stamp(train_arrive),
                      "price": "200", "seatName": "二等座"},
    }]}}


def sample_payload():
    return {"data": {"plans": [{
        "id": "demo-1",
        "flightInfo": {
            "fnum": "MU1234", "depCityName": "北京", "arrCityName": "西安",
            "depTime": "08:00", "arrTime": "10:00", "price": "¥500", "cabinName": "经济舱",
        },
        "trainInfo": {
            "trainNo": "G87", "fromStation": "西安北", "toStation": "成都东",
            "startTime": "14:30", "arriveTime": "18:30", "price": "300", "seatName": "二等座",
        },
    }]}}


class AirRailTests(unittest.TestCase):
    def test_city_code_from_station_name(self):
        self.assertEqual(resolve_city_code("北京南"), "BJS")
        self.assertEqual(resolve_city_code("上海虹桥"), "SHA")
        self.assertEqual(resolve_city_code("台州"), "HYN")
        self.assertEqual(resolve_city_code("任意站", "ctu"), "CTU")

    def test_connection_rejects_extra_cross_station_transfer(self):
        flight = {"to_city": "宁波市"}
        self.assertTrue(_connection_city_matches(flight, {"from": "宁波"}))
        self.assertFalse(_connection_city_matches(flight, {"from": "奉化"}))
        self.assertTrue(_connection_city_matches({}, {"from": "奉化"}))

    def test_decode_sse(self):
        response = Mock()
        response.headers = {"Content-Type": "text/event-stream"}
        response.text = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"structuredContent":{"data":{"plans":[]}}}}\n\n'
        message = _decode_http_json(response)
        self.assertIn("result", message)

    def test_call_tool_accepts_json_content(self):
        client = VariflightClient("test-key")
        response = Mock()
        response.status_code = 200
        response.headers = {"Content-Type": "application/json"}
        response.json.return_value = {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": '{"data":{"plans":[]}}'}]}}
        response.raise_for_status.return_value = None
        client.session.post = Mock(return_value=response)
        self.assertEqual(client.query("BJS", "CTU", "2026-12-20"), {"data": {"plans": []}})
        arguments = client.session.post.call_args.kwargs["json"]["params"]["arguments"]
        self.assertEqual(arguments["depcity"], "BJS")
        self.assertEqual(arguments["limit"], 100)

    def test_normalize_plan_and_total_price(self):
        plan = _normalize_plan(sample_payload()["data"]["plans"][0], "2026-12-20")
        self.assertEqual([leg["kind"] for leg in plan["legs"]], ["flight", "train"])
        self.assertEqual(plan["waits"], [270])
        self.assertEqual(plan["total"], 630)
        self.assertEqual(plan["total_price"], 800)
        self.assertEqual(plan["start"], "2026-12-20 08:00")

    def test_real_tripmatch_text_and_epoch_segments(self):
        text = ("Flight and train transfer info: {'code': 200, 'data': [["
                "{'type': '航班', 'num': 'GY7324', 'src': '沈阳桃仙', 'dst': '宁波栎社', "
                "'deptime': 1797303600000, 'arrtime': 1797312300000}, "
                "{'type': '火车', 'num': 'G2357', 'src': '宁波', 'dst': '台州西', "
                "'deptime': 1797324660000, 'arrtime': 1797324660000}]]}")
        payload = _tool_payload({"content": [{"type": "text", "text": text}]})
        req = Requirement(from_station="沈阳", to_station="台州")
        cfg = {"air_rail": {"api_key": "test", "min_transfer": 120,
                          "hide_non_official_carrier": False}}
        with patch("air_rail.VariflightClient") as client_class:
            client_class.return_value.query.return_value = payload
            plans = find_air_rail_plans(cfg, req, "2026-12-15")
        self.assertEqual(len(plans), 1)
        self.assertEqual([leg["code"] for leg in plans[0]["legs"]], ["GY7324", "G2357"])
        self.assertEqual(plans[0]["waits"], [206])
        self.assertEqual(plans[0]["legs"][0]["from"], "沈阳桃仙")
        self.assertEqual(plans[0]["legs"][1]["to"], "台州西")
        self.assertIsNone(plans[0]["total_price"])

    def test_connection_and_budget_filter(self):
        req = Requirement(from_station="北京", to_station="成都", budget=700, seat_prefs=["二等座"])
        cfg = {"air_rail": {"api_key": "test", "min_transfer": 240}}
        with patch("air_rail.VariflightClient") as client_class:
            client_class.return_value.query.return_value = sample_payload()
            self.assertEqual(find_air_rail_plans(cfg, req, "2026-12-20"), [])
            req.budget = 900
            self.assertEqual(len(find_air_rail_plans(cfg, req, "2026-12-20")), 1)
            cfg["air_rail"]["min_transfer"] = 300
            self.assertEqual(find_air_rail_plans(cfg, req, "2026-12-20"), [])

    def test_bundle_collects_train_pool_even_when_plan_is_filtered(self):
        req = Requirement(from_station="沈阳", to_station="台州")
        cfg = {"air_rail": {"api_key": "test", "min_transfer": 120,
                            "hide_non_official_carrier": False, "lookback_days": 0}}
        payload = _transfer_payload("MU5682", "G7585", "13:00", "15:45", "17:20", "20:10")
        with patch("air_rail.VariflightClient") as client_class:
            client_class.return_value.query.return_value = payload
            bundle = find_air_rail_bundle(cfg, req, "2026-12-15")
        self.assertEqual(bundle["plans"], [])  # 95 分钟 < 120，被现有过滤丢弃
        self.assertEqual(bundle["hub_airports"]["SHA"], {"SHA"})
        self.assertEqual([leg["code"] for leg in bundle["train_pool"]["SHA"]], ["G7585"])
        self.assertEqual(bundle["train_pool"]["SHA"][0]["start_text"], "2026-12-15 17:20")

    def test_lookback_days_merge_windows_and_dedupe(self):
        req = Requirement(from_station="沈阳", to_station="台州")
        cfg = {"air_rail": {"api_key": "test", "min_transfer": 60,
                          "hide_non_official_carrier": False, "lookback_days": 1}}
        target = _transfer_payload("MU5682", "G7585", "13:00", "15:45", "17:20", "20:10")
        earlier = _transfer_payload("MF8050", "G7485", "11:55", "14:20", "16:45", "20:00")
        earlier["data"]["plans"].append(_transfer_payload(
            "CZ6501", "G7555", "15:00", "17:45", "19:10", "22:13",
            date="2026-12-14")["data"]["plans"][0])
        with patch("air_rail.VariflightClient") as client_class:
            query = client_class.return_value.query
            query.side_effect = [target, earlier]
            plans = find_air_rail_plans(cfg, req, "2026-12-15")
        self.assertEqual([c.args[2] for c in query.call_args_list], ["2026-12-15", "2026-12-14"])
        self.assertEqual(sorted(p["legs"][0]["code"] for p in plans), ["MF8050", "MU5682"])

    def test_lookback_days_dedupes_same_plan_from_two_windows(self):
        req = Requirement(from_station="沈阳", to_station="台州")
        cfg = {"air_rail": {"api_key": "test", "min_transfer": 60,
                          "hide_non_official_carrier": False, "lookback_days": 2}}
        same = _transfer_payload("MU5682", "G7585", "13:00", "15:45", "17:20", "20:10")
        with patch("air_rail.VariflightClient") as client_class:
            query = client_class.return_value.query
            query.side_effect = [same, same, same]
            plans = find_air_rail_plans(cfg, req, "2026-12-15")
        self.assertEqual(query.call_count, 3)
        self.assertEqual(len(plans), 1)

    def test_lookback_days_zero_keeps_single_paid_call(self):
        req = Requirement(from_station="沈阳", to_station="台州")
        cfg = {"air_rail": {"api_key": "test", "min_transfer": 60,
                          "hide_non_official_carrier": False, "lookback_days": 0}}
        with patch("air_rail.VariflightClient") as client_class:
            query = client_class.return_value.query
            query.return_value = _transfer_payload("MU5682", "G7585", "13:00", "15:45",
                                                   "17:20", "20:10")
            plans = find_air_rail_plans(cfg, req, "2026-12-15")
        self.assertEqual(query.call_count, 1)
        self.assertEqual(len(plans), 1)

    def test_reference_options_can_be_ranked_only_within_their_own_collection(self):
        req = Requirement(seat_prefs=["二等座"])
        direct = direct_option(FakeTrain("G1", 300), req, {"G1": {"二等座": 600}})
        transfer = transfer_option({
            "leg1": FakeTrain("G2", 300), "leg2": FakeTrain("G3", 300),
            "total": 600, "total_price": 300,
        })
        air = air_rail_option(_normalize_plan(sample_payload()["data"]["plans"][0], "2026-12-20"))
        ranked = rank_mixed_options([direct, transfer, air], req)
        self.assertEqual(len(ranked), 3)
        self.assertTrue(all("score" in option and "score_detail" in option for option in ranked))
        self.assertEqual(ranked, sorted(ranked, key=lambda o: -o["score"]))


if __name__ == "__main__":
    unittest.main()
