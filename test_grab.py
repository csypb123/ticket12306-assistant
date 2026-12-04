# -*- coding: utf-8 -*-
"""全局抢票顺序的离线测试，所有下单、登录、通知均为模拟。"""
import threading
import unittest
from unittest.mock import Mock, patch

from grab import _attempt_transfer, _format_air_rail_card, run_grab
from transfer_order import TransferOrderUnknown
from planner import Requirement, direct_option, option_identity
from query import segment_key
from test_air_rail import FakeTrain, sample_payload
from air_rail import _normalize_plan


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


def cfg_for(air=False):
    return {
        "trip": {"dates": ["2026-12-20"], "allow_transfer": True, "allow_air_rail": air,
                 "min_transfer": 40},
        "passengers": [{"name": "测试乘车人"}],
        "query": {"min_interval": 0, "max_interval": 0},
        "schedule": {}, "standby": {}, "notify": {},
        "air_rail": {"api_key": "test", "min_transfer": 240},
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

    @patch("grab.open_unpaid_order_page")
    @patch("grab.notify")
    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_best_air_rail_never_partially_orders(self, query_class, ensure, order_class, notify, open_page):
        direct = train("G1", 900, 600)
        client = query_class.return_value
        client.query.return_value = [direct]
        client.query_prices.return_value = {"G1": {"二等座": 600}}
        order = order_class.return_value
        order.place_order.return_value = ("D1", "二等座")
        air = _normalize_plan(sample_payload()["data"]["plans"][0], "2026-12-20")
        req = Requirement(from_station="北京", to_station="成都", seat_prefs=["二等座"])
        cfg = cfg_for(air=True)
        cfg["trip"]["allow_transfer"] = False
        with patch("air_rail.find_air_rail_plans", return_value=[air]):
            run_grab(cfg, req)
        # 空铁不与官方火车争夺最优；直达成功时不会再推送第三方空铁参考。
        self.assertEqual([call.args[0].code for call in order.place_order.call_args_list], ["G1"])
        air_cards = [call.args[2] for call in notify.call_args_list
                     if "第三方空铁参考" in call.args[1]]
        self.assertEqual(air_cards, [])

    def test_air_rail_card_marks_unknown_price_for_manual_review(self):
        air = _normalize_plan(sample_payload()["data"]["plans"][0], "2026-12-20")
        air["total_price"] = None
        card = _format_air_rail_card({"score": 88.8, "plan": air}, "2026-12-20", cfg_for())
        self.assertIn("合计价格：请在 12306 App 复核", card)
        self.assertIn("不能视为免费", card)
        self.assertIn("接驳提醒", card)
        self.assertIn("空铁内部参考评分", card)
        self.assertIn("不与官方火车方案比较", card)
        self.assertIn("未核验铁路 12306 是否可售", card)
        self.assertIn("查不到就直接忽略，不要分开购买", card)
        self.assertIn("脚本未购买任何一段", card)

    def test_grab_requires_at_least_one_mode(self):
        cfg = cfg_for()
        cfg["grab_modes"] = {"direct": False, "transfer": False, "air_rail": False}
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
        cfg["grab_modes"] = {"direct": False, "transfer": True, "air_rail": False}
        req = Requirement(from_station="北京", to_station="上海", seat_prefs=["二等座"])
        with patch("transfer.find_transfer_plans", return_value=[]) as find_transfer:
            run_grab(cfg, req, stop_event=stop)
        find_transfer.assert_called_once()
        self.assertEqual(find_transfer.call_args.kwargs["min_transfer"], 15)
        self.assertEqual(find_transfer.call_args.kwargs["cross_min_transfer"], 80)
        self.assertEqual(find_transfer.call_args.kwargs["max_wait"], 300)
        client.query_prices.assert_not_called()
        order_class.return_value.place_order.assert_not_called()

    @patch("grab.notify")
    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_air_rail_only_does_not_query_trains(self, query_class, ensure, order_class, notify):
        stop = threading.Event()
        air = _normalize_plan(sample_payload()["data"]["plans"][0], "2026-12-20")

        def find_air_once(*args):
            stop.set()
            return [air]

        cfg = cfg_for(air=True)
        cfg["grab_modes"] = {"direct": False, "transfer": False, "air_rail": True}
        req = Requirement(from_station="北京", to_station="成都", seat_prefs=["二等座"])
        with patch("air_rail.find_air_rail_plans", side_effect=find_air_once):
            run_grab(cfg, req, stop_event=stop)
        query_class.return_value.query.assert_not_called()
        order_class.return_value.place_order.assert_not_called()
        self.assertTrue(any("第三方空铁参考" in call.args[1] for call in notify.call_args_list))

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
        cfg["grab_modes"] = {"direct": True, "transfer": False, "air_rail": False}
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
        cfg["grab_modes"] = {"direct": False, "transfer": True, "air_rail": False}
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

    @patch("grab.notify")
    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_ignored_air_rail_is_not_notified(self, query_class, ensure, order_class, notify):
        stop = threading.Event()
        air = _normalize_plan(sample_payload()["data"]["plans"][0], "2026-12-20")
        identity = option_identity({"kind": "air_rail", "plan": air}, "2026-12-20")
        cfg = cfg_for(air=True)
        cfg["grab_modes"] = {"direct": False, "transfer": False, "air_rail": True}
        cfg["ignored_options"] = [identity]
        with patch("air_rail.find_air_rail_plans", side_effect=lambda *args: (stop.set() or [air])):
            run_grab(cfg, Requirement(from_station="北京", to_station="成都",
                                      seat_prefs=["二等座"]), stop_event=stop)
        notify.assert_not_called()
        order_class.return_value.place_order.assert_not_called()


    @patch("grab.notify")
    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    @patch("grab.QueryClient")
    def test_flight_only_notifies_without_login_passenger_or_order(
            self, query_class, ensure, order_class, notify):
        from flights import _normalize_flight
        from test_flights import SCHEDULE
        stop = threading.Event()
        plan = _normalize_flight(SCHEDULE["data"][0], "2026-12-20")
        plan.update(base_price=600, oil_fee=140, tax=50, total_price=790,
                    cabin="经济舱", cabin_code="K", seat_num=8, reference_available=True)
        cfg = cfg_for()
        cfg["passengers"] = []
        cfg["grab_modes"] = {"direct": False, "transfer": False, "air_rail": False, "flight": True}
        with patch("flights.find_flight_plans", side_effect=lambda *args: (stop.set() or [plan])):
            run_grab(cfg, Requirement(from_station="沈阳", to_station="台州"), stop_event=stop)
        ensure.assert_not_called()
        query_class.assert_not_called()
        order_class.assert_not_called()
        self.assertTrue(any("第三方机票参考" in call.args[1] for call in notify.call_args_list))
        card = notify.call_args.args[2]
        self.assertIn("参考合计：¥790", card)
        self.assertIn("脚本未提交任何机票订单", card)

    @patch("grab.notify")
    @patch("grab.OrderClient")
    @patch("grab.ensure_login")
    def test_flight_without_inventory_is_not_notified(self, ensure, order_class, notify):
        from flights import _normalize_flight
        from test_flights import SCHEDULE
        stop = threading.Event()
        plan = _normalize_flight(SCHEDULE["data"][0], "2026-12-20")
        plan.update(reference_available=False, seat_num=0)
        cfg = cfg_for()
        cfg["passengers"] = []
        cfg["grab_modes"] = {"direct": False, "transfer": False, "air_rail": False, "flight": True}
        with patch("flights.find_flight_plans", side_effect=lambda *args: (stop.set() or [plan])):
            run_grab(cfg, Requirement(from_station="沈阳", to_station="台州"), stop_event=stop)
        notify.assert_not_called()
        ensure.assert_not_called()
        order_class.assert_not_called()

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


    def test_air_rail_card_shows_carrier_line(self):
        option = {"score": 80, "plan": {
            "id": "p1", "from": "北京", "to": "成都", "start": "2026-12-20 08:00",
            "arrive": "2026-12-20 18:30", "total": 630, "waits": [270],
            "total_price": 800, "official_carrier": True,
            "carriers": ["MU"], "carrier_labels": ["中国东方航空（12306 直连，2025-12 口径）"],
            "legs": [
                {"kind": "flight", "code": "MU1234", "from": "北京首都", "to": "西安咸阳",
                 "start_text": "2026-12-20 08:00", "arrive_text": "2026-12-20 10:00"},
                {"kind": "train", "code": "G87", "from": "西安北", "to": "成都东",
                 "start_text": "2026-12-20 14:30", "arrive_text": "2026-12-20 18:30"},
            ]}}
        text = _format_air_rail_card(option, "2026-12-20", {"notify": {}, "passengers": []})
        self.assertIn("承运人：中国东方航空（12306 直连，2025-12 口径）", text)
        self.assertIn("12306 直连承运人，不代表该组合必然可售", text)

if __name__ == "__main__":
    unittest.main()
