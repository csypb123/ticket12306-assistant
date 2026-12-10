# -*- coding: utf-8 -*-
"""忽略与恢复接口的离线测试，不读取或改写真实 config.yaml。"""
import copy
import unittest
from unittest.mock import patch

import server
from planner import Requirement


class OptionApiTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "trip": {"from": "北京", "to": "上海", "dates": ["2026-12-20"]},
            "query": {}, "schedule": {}, "standby": {}, "notify": {},
            "passengers": [], "contacts": [],
            "ignored_options": [],
        }
        self.old_grabbing = server.STATE["grabbing"]
        server.STATE["grabbing"] = False

    def tearDown(self):
        server.STATE["grabbing"] = self.old_grabbing

    def _client(self, save):
        load = patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg))
        with load, patch("server.save_config", side_effect=save):
            return server.app.test_client()

    def test_ignore_valid_option_is_idempotent(self):
        saved = []
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)), \
                patch("server.save_config", side_effect=lambda cfg: saved.append(cfg)):
            client = server.app.test_client()
            first = client.post("/api/options/ignore", json={"option_id": "a" * 20})
            second = client.post("/api/options/ignore", json={"option_id": "a" * 20})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["ignored_count"], 1)
        self.assertEqual(second.get_json()["ignored_count"], 1)
        self.assertEqual(saved[-1]["ignored_options"], ["a" * 20])

    def test_invalid_option_does_not_write_config(self):
        with patch("server.load_config") as load, patch("server.save_config") as save:
            response = server.app.test_client().post(
                "/api/options/ignore", json={"option_id": "not-valid"})
        self.assertEqual(response.status_code, 400)
        load.assert_not_called()
        save.assert_not_called()

    def test_running_task_blocks_changes(self):
        server.STATE["grabbing"] = True
        with patch("server.load_config") as load, patch("server.save_config") as save:
            client = server.app.test_client()
            ignored = client.post("/api/options/ignore", json={"option_id": "b" * 20})
            restored = client.post("/api/options/restore")
        self.assertEqual(ignored.status_code, 409)
        self.assertEqual(restored.status_code, 409)
        load.assert_not_called()
        save.assert_not_called()

    def test_restore_clears_every_ignored_option(self):
        self.cfg["ignored_options"] = ["a" * 20, "b" * 20]
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)), \
                patch("server.save_config") as save:
            response = server.app.test_client().post("/api/options/restore")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ignored_count"], 0)
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0]["ignored_options"], [])


    def test_config_get_redacts_nested_secrets_without_mutating_source(self):
        self.cfg["llm"] = {"api_key": "llm-secret"}
        self.cfg["notify"] = {"email": {"password": "mail-secret"},
                              "serverchan": {"sendkey": "push-secret"},
                              "nested": [{"access-token": "token-secret"}]}
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)):
            response = server.app.test_client().get("/api/config")
        data = response.get_data(as_text=True)
        for secret in ("llm-secret", "mail-secret", "push-secret", "token-secret"):
            self.assertNotIn(secret, data)
        self.assertEqual(self.cfg["llm"]["api_key"], "llm-secret")
        self.assertEqual(response.get_json()["llm"]["api_key"], "")

    def test_config_post_blank_secret_preserves_original(self):
        self.cfg["llm"] = {"api_key": "llm-secret"}
        self.cfg["notify"] = {"email": {"password": "mail-secret"}}
        submitted = copy.deepcopy(self.cfg)
        submitted["llm"]["api_key"] = ""
        submitted["notify"]["email"]["password"] = ""
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)), \
                patch("server.save_config") as save:
            response = server.app.test_client().post("/api/config", json=submitted)
        self.assertEqual(response.status_code, 200)
        saved = save.call_args.args[0]
        self.assertEqual(saved["llm"]["api_key"], "llm-secret")
        self.assertEqual(saved["notify"]["email"]["password"], "mail-secret")


class QueryJobTests(unittest.TestCase):
    """查询任务只返回官方火车候选，不再包含任何第三方参考字段。"""

    class _FakeClient:
        last_transfer_total = 0

        def __init__(self, *args, **kwargs):
            pass

        def query(self, date, from_station, to_station, purpose=None):
            return []

        def query_prices(self, *args, **kwargs):
            return {}

    def _run(self, cfg, allow_transfer=False):
        job_id = "query-job"
        server.JOBS[job_id] = {"status": "pending", "results": [], "error": None, "created": 0}
        cfg = dict(cfg)
        cfg.setdefault("query", {"min_interval": 0, "max_interval": 0})
        with patch("server.QueryClient", self._FakeClient):
            server.run_query_job(job_id, cfg, Requirement(from_station="沈阳", to_station="台州"),
                                 "2026-12-15", allow_transfer=allow_transfer)
        return server.JOBS.pop(job_id)

    def test_job_returns_only_official_train_fields(self):
        job = self._run({"trip": {}})
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["results"], [])
        self.assertEqual(job["transfers"], [])
        for key in ("air_rail", "flights", "air_rail_error", "flight_error",
                    "air_rail_supplement", "air_rail_supplement_error"):
            self.assertNotIn(key, job)

    def test_job_records_transfer_budget_fields(self):
        with patch("transfer.find_transfer_plans", return_value=[]):
            job = self._run({"trip": {}}, allow_transfer=True)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["transfer_budget_filtered"], 0)
        self.assertIsNone(job["transfer_min_price"])


if __name__ == "__main__":
    unittest.main()
