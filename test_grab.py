# -*- coding: utf-8 -*-
"""全局抢票顺序的离线测试，所有下单、登录、通知均为模拟。"""
import threading
import unittest
from unittest.mock import Mock, patch

from grab import _attempt_transfer, run_grab
from transfer_order import TransferOrderUnknown
from planner import Requirement, direct_option, option_identity
from query import segment_key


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


def train(code, minutes, price=300):
    t = FakeTrain(code, minutes)
    t.can_web_buy = True
    t.from_station, t.to_station = "北京", "上海"
    t.arrive_time = "18:00"
    t.start_date = "20261220"
    t.query_date = "2026-12-20"
    t.train_no = "test-" + code
    t.from_station_no, t.to_station_no = "01", "02"
    t.from_station_code, t.to_station_code = "AAA", "BBB"
    t.seats = {"二等座": {"available": True, "num": 5}}
    t.price = price
    return t


def cfg_for():
    return {
        "trip": {"dates": ["2026-12-20"], "allow_transfer": True, "min_transfer": 40},
        "passengers": [{"name": "测试乘车人"}],
        "query": {"min_interval": 0, "max_interval": 0},
        "schedule": {}, "standby": {}, "notify": {},
    }


class GrabTests(unittest.TestCase):
    @patch("grab.TransferOrderClient")
    @patch("grab.open_unpaid_order_page")
    @patch("grab.notify")
    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_best_transfer_attempted_before_direct(
            self, query_class, ensure, order_class, notify, open_page, transfer_order_class):
        direct = train("G1", 600, 600)
        leg1, leg2 = train("G2", 120, 150), train("G3", 120, 150)
        client = query_class.return_value
        client.query.return_value = [direct]
        client.query_prices.side_effect = lambda trains, max_workers=5, segmented=False: {
            (segment_key(t) if segmented else t.code): {"二等座": t.price} for t in trains}
        order = order_class.return_value
        plan = {"leg1": leg1, "leg2": leg2, "hub": "南京南", "wait": 60, "total": 240,
                "seat1": "二等座", "seat2": "二等座", "lc_secret_str": "secret"}
        transfer_order = transfer_order_class.return_value
        transfer_order.place_order.return_value = ("LC1", ("二等座", "二等座"))
        req = Requirement(from_station="北京", to_station="上海", seat_prefs=["二等座"])
        with patch("transfer.find_transfer_plans", return_value=[plan]):
            run_grab(cfg_for(), req)
        order.place_order.assert_not_called()
        transfer_order.place_order.assert_called_once()
        self.assertIs(transfer_order.place_order.call_args.args[0], plan)
        self.assertIn("一笔联程订单", notify.call_args.args[2])
        self.assertEqual(open_page.call_count, 1)

    def test_grab_requires_at_least_one_mode(self):
        cfg = cfg_for()
        cfg["grab_modes"] = {"direct": False, "transfer": False}
        with self.assertRaisesRegex(SystemExit, "至少选择一种"):
            run_grab(cfg, Requirement())

    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_transfer_only_never_adds_direct_candidates(self, query_class, ensure, order_class):
        stop = threading.Event()
        direct = train("G1", 600, 600)
        client = query_class.return_value

        def query_once(*args):
            stop.set()
            return [direct]

        client.query.side_effect = query_once
        cfg = cfg_for()
        cfg["trip"].update(min_transfer=15, cross_min_transfer=80, max_wait=300)
        cfg["grab_modes"] = {"direct": False, "transfer": True}
        req = Requirement(from_station="北京", to_station="上海", seat_prefs=["二等座"])
        with patch("transfer.find_transfer_plans", return_value=[]) as find_transfer:
            run_grab(cfg, req, stop_event=stop)
        find_transfer.assert_called_once()
        self.assertEqual(find_transfer.call_args.kwargs["min_transfer"], 15)
        self.assertEqual(find_transfer.call_args.kwargs["cross_min_transfer"], 80)
        self.assertEqual(find_transfer.call_args.kwargs["max_wait"], 300)
        client.query_prices.assert_not_called()
        order_class.return_value.place_order.assert_not_called()

    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_ignored_option_is_not_ordered(self, query_class, ensure, order_class):
        stop = threading.Event()
        direct = train("G1", 600, 600)
        req = Requirement(from_station="北京", to_station="上海", seat_prefs=["二等座"])
        prices = {"G1": {"二等座": 600}}
        option = direct_option(direct, req, prices)
        option_id = option_identity(option, "2026-12-20")
        self.assertNotEqual(option_id, option_identity(option, "2026-12-21"))
        client = query_class.return_value
        client.query_prices.return_value = prices

        def query_once(*args):
            stop.set()
            return [direct]

        client.query.side_effect = query_once
        cfg = cfg_for()
        cfg["grab_modes"] = {"direct": True, "transfer": False}
        cfg["ignored_options"] = [option_id]
        run_grab(cfg, req, stop_event=stop)
        order_class.return_value.place_order.assert_not_called()

    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_ignored_transfer_is_not_ordered(self, query_class, ensure, order_class):
        stop = threading.Event()
        leg1, leg2 = train("G2", 120, 150), train("G3", 120, 150)
        plan = {"leg1": leg1, "leg2": leg2, "hub": "南京南", "wait": 60, "total": 240,
                "seat1": "二等座", "seat2": "二等座"}
        identity = option_identity({"kind": "transfer", "plan": plan}, "2026-12-20")
        client = query_class.return_value
        client.query.side_effect = lambda *args: (stop.set() or [])
        client.query_prices.return_value = {}
        cfg = cfg_for()
        cfg["grab_modes"] = {"direct": False, "transfer": True}
        cfg["ignored_options"] = [identity]
        with patch("transfer.find_transfer_plans", return_value=[plan]):
            run_grab(cfg, Requirement(from_station="北京", to_station="上海",
                                      seat_prefs=["二等座"]), stop_event=stop)
        order_class.return_value.place_order.assert_not_called()

    @patch("grab.TransferOrderClient")
    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_official_transfer_refreshes_whole_plan_and_preserves_second_date(
            self, query_class, ensure, order_class, transfer_order_class):
        leg1, leg2 = train("G2", 120, 150), train("G3", 120, 150)
        leg1.query_date, leg2.query_date = "2026-12-20", "2026-12-21"
        for item in (leg1, leg2):
            item.from_station_code, item.to_station_code = "AAA", "BBB"
        client = query_class.return_value
        client.query.return_value = []
        client.query_prices.return_value = {}
        transfer_order = transfer_order_class.return_value
        transfer_order.place_order.return_value = ("LC2", ("二等座", "二等座"))
        plan = {"leg1": leg1, "leg2": leg2, "hub": "南京南", "wait": 60, "total": 240,
                "seat1": "二等座", "seat2": "二等座", "same_station": True,
                "lc_secret_str": "old-secret"}
        with patch("transfer.find_transfer_plans", return_value=[plan]), \
                patch("grab.notify"), patch("grab.open_unpaid_order_page"):
            run_grab(cfg_for(), Requirement(from_station="北京", to_station="上海",
                                            seat_prefs=["二等座"]))
        order_class.return_value.place_order.assert_not_called()
        args = transfer_order.place_order.call_args.args
        self.assertIs(args[0], plan)
        self.assertEqual(args[1], "2026-12-20")
        self.assertEqual(args[0]["leg2"].query_date, "2026-12-21")

    @patch("grab.open_unpaid_order_page")
    @patch("grab.notify")
    @patch("grab.TransferOrderClient")
    def test_unknown_transfer_result_stops_without_standby_or_retry(
            self, transfer_order_class, notify, open_page):
        leg1, leg2 = train("G2", 120, 150), train("G3", 120, 150)
        plan = {"leg1": leg1, "leg2": leg2, "hub": "南京南", "wait": 60, "total": 240,
                "seat1": "二等座", "seat2": "二等座", "lc_secret_str": "secret"}
        option = {"kind": "transfer", "plan": plan, "score": 90}
        transfer_order_class.return_value.place_order.side_effect = TransferOrderUnknown("状态不明")
        with patch("transfer.refresh_transfer_plan", return_value=plan), \
                patch("grab.submit_standby") as standby:
            stopped = _attempt_transfer(option, "2026-12-20", Requirement(), ["测试乘车人"],
                                        Mock(), Mock(), cfg_for(), Mock())
        self.assertTrue(stopped)
        self.assertIn("已停止", notify.call_args.args[2])
        standby.assert_not_called()
        open_page.assert_called_once()


if __name__ == "__main__":
    unittest.main()
