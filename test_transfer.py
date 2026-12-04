# -*- coding: utf-8 -*-
"""12306 官网中转解析、分页和下单前刷新测试，全部离线模拟。"""
import unittest
from unittest.mock import Mock

from planner import Requirement
from transfer import (TransferError, TransferLeg, find_transfer_plans,
                      refresh_transfer_leg, refresh_transfer_plan)


def raw_leg(code="TEST1", origin="沈阳北", destination="济南西", date="20261215"):
    return {
        "train_no": "internal-" + code, "station_train_code": code,
        "from_station_telecode": "AAA", "to_station_telecode": "BBB",
        "from_station_name": origin, "to_station_name": destination,
        "start_time": "08:00", "arrive_time": "12:00", "lishi": "04:00",
        "start_train_date": date, "from_station_no": "01", "to_station_no": "05",
        "ze_num": "有", "zy_num": "无",
    }


def raw_plan(index=1, wait=50, same_station="0", middle_date="2026-12-15"):
    return {
        "same_train": "N", "same_station": same_station,
        "wait_time_minutes": wait, "all_lishi_minutes": 600,
        "train_date": "2026-12-15", "middle_date": middle_date,
        "scretstr": f"official-lc-secret-{index}",
        "middle_station_name": "济南西" if same_station == "0" else "济南西-济南",
        "fullList": [raw_leg(f"TEST{index}A"),
                     raw_leg(f"TEST{index}B", "济南西" if same_station == "0" else "济南", "台州西")],
    }


class FakeResponse:
    def __init__(self, text="", payload=None):
        self.text = text
        self.payload = payload
        self.headers = {"Content-Type": "application/json"}

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def client_for_pages(pages):
    client = Mock()
    client._transfer_query_url = None
    responses = [FakeResponse(text="var lc_search_url = '/lcquery/queryG'")]
    responses.extend(FakeResponse(payload={
        "status": True,
        "data": {"middleList": page, "can_query": "N" if i == len(pages) - 1 else "Y",
                 "result_index": sum(len(p) for p in pages[:i + 1])},
    }) for i, page in enumerate(pages))
    client.session.get.side_effect = responses
    return client


class OfficialTransferTests(unittest.TestCase):
    def test_reads_all_official_pages_without_ten_item_cap(self):
        client = client_for_pages([[raw_plan(i) for i in range(10)],
                                   [raw_plan(i) for i in range(10, 13)]])
        req = Requirement(from_station="沈阳", to_station="台州", seat_prefs=["二等座"])
        with unittest.mock.patch("transfer.time.sleep", return_value=None):
            plans = find_transfer_plans(client, req, "2026-12-15", [], min_transfer=40)
        self.assertEqual(len(plans), 13)
        self.assertEqual(client.session.get.call_count, 3)
        second_page = client.session.get.call_args_list[2]
        self.assertEqual(second_page.kwargs["params"]["result_index"], "10")
        self.assertTrue(all(p["source"] == "12306 官网中转查询" for p in plans))

    def test_same_and_cross_station_have_separate_minimum_wait(self):
        plans_raw = [raw_plan(1, wait=39, same_station="0"),
                     raw_plan(2, wait=40, same_station="0"),
                     raw_plan(3, wait=89, same_station="1"),
                     raw_plan(4, wait=90, same_station="1")]
        client = client_for_pages([plans_raw])
        req = Requirement(from_station="沈阳", to_station="台州", seat_prefs=["二等座"])
        plans = find_transfer_plans(client, req, "2026-12-15", [], min_transfer=40)
        self.assertEqual([p["leg1"].code for p in plans], ["TEST2A", "TEST4A"])
        self.assertEqual(plans[1]["transfer_type"], "同城跨站换乘")
        self.assertEqual(plans[1]["leg1"].to_station, "济南西")
        self.assertEqual(plans[1]["leg2"].from_station, "济南")

    def test_custom_cross_station_minimum_and_maximum_wait(self):
        plans_raw = [raw_plan(1, wait=79, same_station="1"),
                     raw_plan(2, wait=80, same_station="1"),
                     raw_plan(3, wait=181, same_station="1")]
        req = Requirement(from_station="沈阳", to_station="台州", seat_prefs=["二等座"])
        plans = find_transfer_plans(client_for_pages([plans_raw]), req, "2026-12-15", [],
                                    min_transfer=15, cross_min_transfer=80, max_wait=180)
        self.assertEqual([p["leg1"].code for p in plans], ["TEST2A"])

        plans = find_transfer_plans(client_for_pages([plans_raw]), req, "2026-12-15", [],
                                    min_transfer=15, cross_min_transfer=80, max_wait=300)
        self.assertEqual([p["leg1"].code for p in plans], ["TEST2A", "TEST3A"])

    def test_second_leg_uses_actual_middle_date(self):
        client = client_for_pages([[raw_plan(1, middle_date="2026-12-16")]])
        req = Requirement(from_station="沈阳", to_station="台州", seat_prefs=["二等座"])
        plans = find_transfer_plans(client, req, "2026-12-15")
        self.assertEqual(plans[0]["leg1"].query_date, "2026-12-15")
        self.assertEqual(plans[0]["leg2"].query_date, "2026-12-16")

    def test_requires_selected_seat_on_both_legs(self):
        plan = raw_plan()
        plan["fullList"][1]["ze_num"] = "无"
        client = client_for_pages([[plan]])
        req = Requirement(from_station="沈阳", to_station="台州", seat_prefs=["二等座"])
        self.assertEqual(find_transfer_plans(client, req, "2026-12-15"), [])

    def test_refresh_requires_exact_train_segment_and_date(self):
        leg = TransferLeg(raw_leg("TEST1"), "2026-12-16")
        wrong = Mock(train_no="other")
        actual = Mock(train_no=leg.train_no, from_station_code=leg.from_station_code,
                      to_station_code=leg.to_station_code, start_date=leg.start_date)
        client = Mock()
        client.query.return_value = [wrong, actual]
        self.assertIs(refresh_transfer_leg(client, leg), actual)
        self.assertEqual(actual.query_date, "2026-12-16")
        client.query.assert_called_once_with("2026-12-16", "沈阳北", "济南西")

        client.query.return_value = [wrong]
        with self.assertRaisesRegex(TransferError, "无法匹配最新余票"):
            refresh_transfer_leg(client, leg)

    def test_preserves_whole_plan_secret_and_rejects_missing_secret(self):
        req = Requirement(from_station="沈阳", to_station="台州", seat_prefs=["二等座"])
        plans = find_transfer_plans(client_for_pages([[raw_plan(1)]]), req, "2026-12-15")
        self.assertEqual(plans[0]["lc_secret_str"], "official-lc-secret-1")

        missing = raw_plan(2)
        del missing["scretstr"]
        self.assertEqual(find_transfer_plans(
            client_for_pages([[missing]]), req, "2026-12-15"), [])

    def test_refresh_replaces_whole_plan_and_requires_exact_segments(self):
        req = Requirement(from_station="沈阳", to_station="台州", seat_prefs=["二等座"])
        old = find_transfer_plans(client_for_pages([[raw_plan(1)]]), req, "2026-12-15")[0]
        fresh = find_transfer_plans(client_for_pages([[raw_plan(1)]]), req, "2026-12-15")[0]
        fresh["lc_secret_str"] = "fresh-secret"
        with unittest.mock.patch("transfer.find_transfer_plans", return_value=[fresh]):
            self.assertIs(refresh_transfer_plan(Mock(), req, "2026-12-15", old), fresh)

        other = find_transfer_plans(client_for_pages([[raw_plan(2)]]), req, "2026-12-15")[0]
        with unittest.mock.patch("transfer.find_transfer_plans", return_value=[other]):
            with self.assertRaisesRegex(TransferError, "已不在当前可订官方联程组合"):
                refresh_transfer_plan(Mock(), req, "2026-12-15", old)


if __name__ == "__main__":
    unittest.main()
