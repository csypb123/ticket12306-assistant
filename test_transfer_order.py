# -*- coding: utf-8 -*-
"""官方联程下单的离线测试；全部使用模拟会话，不访问 12306。"""
import unittest
from unittest.mock import Mock, patch

from order import OrderError
from planner import Requirement
from transfer import TransferLeg
from transfer_order import TransferOrderClient, TransferOrderUnknown
from test_transfer import raw_leg


def make_plan():
    leg1 = TransferLeg(raw_leg("G1", "沈阳北", "济南西"), "2026-12-15")
    leg2 = TransferLeg(raw_leg("G2", "济南西", "台州西", "20261216"), "2026-12-16")
    return {"leg1": leg1, "leg2": leg2, "seat1": "二等座", "seat2": "一等座",
            "lc_secret_str": "abc%2Fdef"}


def make_form(leg, is_async="1"):
    return {
        "leftTicketStr": "left-" + leg.code, "train_location": "loc-" + leg.code,
        "purpose_codes": "ADULT", "isAsync": is_async,
        "queryLeftTicketRequestDTO": {
            "train_date": leg.query_date, "train_no": leg.train_no,
            "station_train_code": leg.code, "from_station": leg.from_station_code,
            "to_station": leg.to_station_code, "ypInfoDetail": "yp-" + leg.code,
        },
        "queryLeftNewDetailDTO": {
            "station_train_code": leg.code,
            "from_station_telecode": leg.from_station_code,
            "to_station_telecode": leg.to_station_code,
        },
    }


def confirm_html(forms, is_async="1"):
    return (
        "var globalRepeatSubmitToken = 'token';\n"
        "var ticketInfoForPassengerForm=" + repr(forms) + ";\n"
        "var key_check_isChange_lc='key';\n"
        "var train_location_lc='loc-G1';\n"
        "var purpose_codes_lc='ADULT';\n"
        "var tour_flag_lc='lc';\n"
        f"var isAsync_lc='{is_async}';\n"
    )


def response(payload=None, text=""):
    result = Mock()
    result.json.return_value = payload
    result.text = text
    result.raise_for_status.return_value = None
    return result


class TransferOrderFormatTests(unittest.TestCase):
    def setUp(self):
        self.plan = make_plan()
        self.forms = [make_form(self.plan["leg1"]), make_form(self.plan["leg2"])]
        self.req = Requirement(from_station="沈阳", to_station="台州",
                               seat_prefs=["二等座", "一等座"])

    def test_submit_uses_native_lc_endpoint_and_refreshed_secret(self):
        client = TransferOrderClient(Mock())
        client._post = Mock(return_value={"status": True, "data": "N"})
        client.submit_order_request(self.plan, "2026-12-15", self.req)
        path, data = client._post.call_args.args[:2]
        self.assertEqual(path, "/lcQuery/submitOrderRequest")
        self.assertEqual(data["secretStr"], "abc/def")
        self.assertEqual(data["tour_flag"], "lc")
        self.assertEqual(data["query_from_station_name"], "沈阳")

    def test_missing_secret_never_falls_back_to_two_orders(self):
        self.plan["lc_secret_str"] = ""
        client = TransferOrderClient(Mock())
        with self.assertRaisesRegex(OrderError, "禁止拆成两笔订单"):
            client.submit_order_request(self.plan, "2026-12-15", self.req)
        client.session.post.assert_not_called()

    def test_confirmation_parses_two_forms_and_cross_day_date(self):
        session = Mock()
        session.post.return_value = response(text=confirm_html(self.forms))
        context = TransferOrderClient(session).init_order_page(self.plan)
        self.assertEqual(len(context["forms"]), 2)
        self.assertEqual(context["forms"][1]["queryLeftTicketRequestDTO"]["train_date"],
                         "2026-12-16")
        self.assertEqual(context["key"], "key")

    def test_confirmation_rejects_changed_second_leg(self):
        self.forms[1]["queryLeftTicketRequestDTO"]["train_no"] = "changed"
        session = Mock()
        session.post.return_value = response(text=confirm_html(self.forms))
        with self.assertRaisesRegex(OrderError, "第 2 段与所选方案不一致"):
            TransferOrderClient(session).init_order_page(self.plan)

    def test_seat_and_queue_strings_cover_both_legs(self):
        seat_select = TransferOrderClient.build_seat_select(
            self.forms, ("二等座", "一等座"))
        self.assertEqual(seat_select, "G1,O,二等座,2026-12-15,AAA,BBB#"
                                      "G2,M,一等座,2026-12-16,AAA,BBB#")
        queue = TransferOrderClient.build_queue_data(self.forms, ("二等座", "一等座"))
        self.assertEqual(queue, "2026-12-15|internal-G1|G1|O|AAA|BBB|yp-G1|00|二等座|loc-G1#"
                                "2026-12-16|internal-G2|G2|M|AAA|BBB|yp-G2|00|一等座|loc-G2#")
        self.assertEqual(TransferOrderClient.build_choose_seats(self.forms), "G1_*#G2_*#")

    def test_passenger_string_matches_current_official_shape(self):
        passengers = [{
            "passenger_type": "1", "passenger_name": "测试", "passenger_id_type_code": "1",
            "passenger_id_no": "ID", "mobile_no": "PHONE", "save_status": "", "allEncStr": "ENC",
        }]
        value = TransferOrderClient.build_passenger_ticket_str(passengers)
        self.assertEqual(value, ",0,1,测试,1,ID,PHONE,N,ENC")

    def test_confirm_supports_async_and_sync_official_endpoints(self):
        for is_async, endpoint in (("1", "/lcConfirmPassenger/confirmLCForQueue"),
                                   ("0", "/lcConfirmPassenger/confirmSingle")):
            with self.subTest(is_async=is_async):
                client = TransferOrderClient(Mock())
                client._post = Mock(return_value={"status": True, "data": {"submitStatus": True}})
                context = {"forms": self.forms, "is_async": is_async, "tour_flag": "lc",
                           "purpose_codes": "ADULT", "key": "key", "train_location": "loc-G1",
                           "token": "token"}
                with patch("transfer_order.time.sleep", return_value=None):
                    client.confirm_order(context, "tickets", "seats", 0)
                self.assertEqual(client._post.call_args.args[0], endpoint)


class TransferOrderFlowTests(unittest.TestCase):
    def setUp(self):
        self.plan = make_plan()
        self.forms = [make_form(self.plan["leg1"]), make_form(self.plan["leg2"])]
        self.context = {"forms": self.forms, "is_async": "1", "tour_flag": "lc",
                        "purpose_codes": "ADULT", "key": "key", "train_location": "loc-G1",
                        "token": "token"}
        self.req = Requirement(from_station="沈阳", to_station="台州")
        self.client = TransferOrderClient(Mock())
        self.client.submit_order_request = Mock()
        self.client.init_order_page = Mock(return_value=self.context)
        self.client._passenger_client.get_passengers = Mock(return_value=[])
        self.client.check_order_info = Mock(return_value=0)
        self.client.get_queue_count = Mock()

    def test_async_flow_submits_once_and_returns_one_order(self):
        self.client.confirm_order = Mock(return_value=({"isAsync": "1"}, True))
        self.client.wait_order_result = Mock(return_value="LC-ORDER")
        self.client.result_order = Mock(return_value="LC-ORDER")
        order_id, seats = self.client.place_order(self.plan, "2026-12-15", self.req, [])
        self.assertEqual(order_id, "LC-ORDER")
        self.assertEqual(seats, ("二等座", "一等座"))
        self.client.confirm_order.assert_called_once()
        self.client.result_order.assert_called_once_with("LC-ORDER", "token")

    def test_sync_flow_does_not_poll_or_fabricate_order_id(self):
        self.context["is_async"] = "0"
        self.client.confirm_order = Mock(return_value=({"submitStatus": True}, False))
        self.client.wait_order_result = Mock()
        self.client.result_order = Mock()
        order_id, _ = self.client.place_order(self.plan, "2026-12-15", self.req, [])
        self.assertEqual(order_id, "")
        self.client.wait_order_result.assert_not_called()
        self.client.result_order.assert_not_called()

    def test_final_network_error_becomes_unknown_and_blocks_retry(self):
        self.client._post = Mock(side_effect=RuntimeError("network"))
        with patch("transfer_order.time.sleep", return_value=None):
            with self.assertRaises(TransferOrderUnknown):
                self.client.place_order(self.plan, "2026-12-15", self.req, [])
        self.assertTrue(self.client._final_started)

    def test_pre_final_error_is_not_mislabeled_as_unknown(self):
        self.client.submit_order_request = Mock(side_effect=RuntimeError("offline"))
        with self.assertRaises(OrderError) as caught:
            self.client.place_order(self.plan, "2026-12-15", self.req, [])
        self.assertNotIsInstance(caught.exception, TransferOrderUnknown)
        self.assertFalse(self.client._final_started)

    def test_queue_wait_accepts_only_terminal_order_id(self):
        self.client._get = Mock(side_effect=[
            response({"data": {"queryOrderWaitTimeStatus": True, "waitTime": -100}}),
            response({"data": {"queryOrderWaitTimeStatus": True, "waitTime": -1,
                               "orderId": "LC-ORDER"}}),
        ])
        with patch("transfer_order.time.sleep", return_value=None):
            self.assertEqual(self.client.wait_order_result(), "LC-ORDER")
        self.assertEqual(self.client._get.call_args.kwargs["params"]["tourFlag"], "lc")


if __name__ == "__main__":
    unittest.main()
