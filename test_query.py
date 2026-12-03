import datetime
import unittest
from unittest.mock import Mock, patch

from query import PRESALE_DAYS, QueryClient, segment_key, validate_query_date


class QueryDateTests(unittest.TestCase):
    def test_last_presale_date_is_allowed(self):
        date = datetime.date.today() + datetime.timedelta(days=PRESALE_DAYS - 1)
        self.assertEqual(validate_query_date(date.isoformat()), date)

    def test_future_date_has_actionable_error(self):
        date = datetime.date.today() + datetime.timedelta(days=PRESALE_DAYS)
        with self.assertRaisesRegex(ValueError, "预售期.*目前可查询至.*春运"):
            validate_query_date(date.isoformat())

    def test_past_and_malformed_dates_are_rejected(self):
        yesterday = datetime.date.today() - datetime.timedelta(days=1)
        with self.assertRaisesRegex(ValueError, "已过去"):
            validate_query_date(yesterday.isoformat())
        with self.assertRaisesRegex(ValueError, "日期格式不正确"):
            validate_query_date("12/30/2026")

    def test_web_query_rejects_future_date_without_starting_job(self):
        import server

        future = (datetime.date.today() + datetime.timedelta(days=PRESALE_DAYS)).isoformat()
        body = {
            "from": "沈阳", "to": "台州", "date": future,
            "seat_prefs": ["二等座"], "transfer": False, "air_rail": False,
        }
        cfg = {"trip": {}, "air_rail": {}, "llm": {}}
        with patch.object(server, "load_config", return_value=cfg), \
                patch.object(server, "save_config"), patch.object(server.threading, "Thread") as thread:
            response = server.app.test_client().post("/api/query", json=body)
        self.assertEqual(response.status_code, 400)
        self.assertIn("预售期", response.get_json()["error"])
        thread.assert_not_called()

    def test_web_query_forwards_independent_flight_switch(self):
        import server

        date = datetime.date.today().isoformat()
        body = {"from": "沈阳", "to": "台州", "date": date, "seat_prefs": ["二等座"],
                "transfer": False, "air_rail": False, "flight": True, "min_transfer": 15,
                "cross_min_transfer": 80, "max_wait": 300}
        cfg = {"trip": {"min_transfer": 40}, "air_rail": {"api_key": "test"}, "llm": {}}
        with patch.object(server, "load_config", return_value=cfg), \
                patch.object(server, "save_config") as save, patch.object(server.threading, "Thread") as thread:
            response = server.app.test_client().post("/api/query", json=body)
        self.assertEqual(response.status_code, 200)
        args = thread.call_args.kwargs["args"]
        self.assertEqual(args[-3:], (False, False, True))
        saved = save.call_args.args[0]
        self.assertTrue(saved["air_rail"]["flight_enabled"])
        self.assertEqual(saved["trip"]["min_transfer"], 15)
        self.assertEqual(saved["trip"]["cross_min_transfer"], 80)
        self.assertEqual(saved["trip"]["max_wait"], 300)
        self.assertEqual(args[1]["trip"]["min_transfer"], 15)
        self.assertEqual(args[1]["trip"]["cross_min_transfer"], 80)
        self.assertEqual(args[1]["trip"]["max_wait"], 300)

    def test_price_cache_distinguishes_segments_of_same_train(self):
        client = object.__new__(QueryClient)
        client._clone_session = Mock(return_value=object())
        client._fetch_price = Mock(side_effect=lambda session, train: {
            "二等座": float(train.to_station_no) * 100})
        first = Mock(code="G1", train_no="same", from_station_no="01",
                     to_station_no="05", start_date="20261215")
        second = Mock(code="G1", train_no="same", from_station_no="01",
                      to_station_no="09", start_date="20261215")
        with patch("query._PRICE_CACHE", {}), patch("query.time.sleep"):
            prices = client.query_prices([first, second], max_workers=1, segmented=True)
        self.assertEqual(prices[segment_key(first)]["二等座"], 500)
        self.assertEqual(prices[segment_key(second)]["二等座"], 900)


if __name__ == "__main__":
    unittest.main()
