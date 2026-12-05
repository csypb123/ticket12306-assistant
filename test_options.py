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
            "air_rail": {}, "passengers": [], "contacts": [],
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
        self.cfg["air_rail"] = {"api_key": "flight-secret"}
        self.cfg["llm"] = {"api_key": "llm-secret"}
        self.cfg["notify"] = {"email": {"password": "mail-secret"},
                              "serverchan": {"sendkey": "push-secret"},
                              "nested": [{"access-token": "token-secret"}]}
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)):
            response = server.app.test_client().get("/api/config")
        data = response.get_data(as_text=True)
        for secret in ("flight-secret", "llm-secret", "mail-secret", "push-secret", "token-secret"):
            self.assertNotIn(secret, data)
        self.assertEqual(self.cfg["air_rail"]["api_key"], "flight-secret")
        self.assertEqual(response.get_json()["air_rail"]["api_key"], "")

    def test_air_status_exposes_supplement_settings(self):
        cfg = {"air_rail": {"supplement_hubs": True, "supplement_cross_city_buffer": 135}}
        air = server._air_status(cfg)
        self.assertTrue(air["supplement_hubs"])
        self.assertEqual(air["supplement_buffer"], 135)

    def test_supplement_settings_saved_as_int(self):
        cfg = {"air_rail": {}}
        server._apply_supplement_settings(cfg["air_rail"], {"supplement_hubs": True,
                                                            "supplement_buffer": "150"})
        self.assertTrue(cfg["air_rail"]["supplement_hubs"])
        self.assertEqual(cfg["air_rail"]["supplement_cross_city_buffer"], 150)

    def test_status_reads_supplement_settings_from_config(self):
        # 控制台要能读到开关与通用接驳缓冲；字符串 "false" 不能被当成开。
        self.cfg["air_rail"] = {"supplement_hubs": "false", "supplement_cross_city_buffer": "135"}
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)), \
                patch("server.check_login_cached", return_value=True):
            air = server.app.test_client().get("/api/status").get_json()["air_rail"]
        self.assertFalse(air["supplement_hubs"])
        self.assertEqual(air["supplement_buffer"], 135)

    def test_query_endpoint_applies_supplement_settings(self):
        # 控制台勾选是跟着 /api/query 提交的，不能因为没走 /api/config 就被丢掉。
        self.cfg["air_rail"] = {"api_key": "test", "supplement_hubs": False}
        body = {"from": "沈阳", "to": "台州", "date": "2026-12-15",
                "supplement_hubs": True, "supplement_buffer": "95"}
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)), \
                patch("server.save_config") as save, \
                patch("server.threading.Thread") as thread:
            response = server.app.test_client().post("/api/query", json=body)
        self.assertEqual(response.status_code, 200)
        saved = save.call_args.args[0]
        self.assertIs(saved["air_rail"]["supplement_hubs"], True)
        self.assertEqual(saved["air_rail"]["supplement_cross_city_buffer"], 95)

    def test_config_post_normalizes_supplement_settings(self):
        self.cfg["air_rail"] = {"supplement_hubs": False, "supplement_cross_city_buffer": 90}
        submitted = copy.deepcopy(self.cfg)
        submitted["air_rail"]["supplement_hubs"] = "true"
        submitted["air_rail"]["supplement_buffer"] = "150"
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)), \
                patch("server.save_config") as save:
            response = server.app.test_client().post("/api/config", json=submitted)
        self.assertEqual(response.status_code, 200)
        saved = save.call_args.args[0]
        self.assertIs(saved["air_rail"]["supplement_hubs"], True)
        self.assertEqual(saved["air_rail"]["supplement_cross_city_buffer"], 150)

    def test_config_post_blank_secret_preserves_original(self):
        self.cfg["air_rail"] = {"api_key": "flight-secret"}
        self.cfg["notify"] = {"email": {"password": "mail-secret"}}
        submitted = copy.deepcopy(self.cfg)
        submitted["air_rail"]["api_key"] = ""
        submitted["notify"]["email"]["password"] = ""
        with patch("server.load_config", side_effect=lambda: copy.deepcopy(self.cfg)), \
                patch("server.save_config") as save:
            response = server.app.test_client().post("/api/config", json=submitted)
        self.assertEqual(response.status_code, 200)
        saved = save.call_args.args[0]
        self.assertEqual(saved["air_rail"]["api_key"], "flight-secret")
        self.assertEqual(saved["notify"]["email"]["password"], "mail-secret")


class QueryJobSupplementTests(unittest.TestCase):
    """补齐结果必须单独放进 job 结果，且失败不影响整次查询。"""

    class _FakeClient:
        last_transfer_total = 0

        def __init__(self, *args, **kwargs):
            pass

        def query(self, date, from_station, to_station, purpose=None):
            return []

        def query_prices(self, *args, **kwargs):
            return {}

    def _run(self, cfg, supplement):
        job_id = "supplement-job"
        server.JOBS[job_id] = {"status": "pending", "results": [], "error": None, "created": 0}
        cfg = dict(cfg)
        cfg.setdefault("query", {"min_interval": 0, "max_interval": 0})
        with patch("server.QueryClient", self._FakeClient), \
                patch("air_rail.find_air_rail_bundle",
                      return_value={"plans": [], "train_pool": {}, "hub_airports": {}}), \
                patch("air_rail_supplement.find_supplement_plans", side_effect=supplement):
            server.run_query_job(job_id, cfg, Requirement(from_station="沈阳", to_station="台州"),
                                 "2026-12-15", allow_air_rail=True)
        return server.JOBS.pop(job_id)

    def test_job_has_supplement_defaults_when_disabled(self):
        job = self._run({"air_rail": {"api_key": "test", "supplement_hubs": False}},
                        AssertionError("补齐关闭时不应调用"))
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["air_rail_supplement"], [])
        self.assertIsNone(job["air_rail_supplement_error"])

    def test_job_keeps_main_results_when_supplement_raises(self):
        job = self._run({"air_rail": {"api_key": "test", "supplement_hubs": True}},
                        RuntimeError("航班接口超时"))
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["air_rail_supplement"], [])
        self.assertEqual(job["air_rail_supplement_error"], "航班接口超时")

    def test_job_returns_supplement_plans_when_enabled(self):
        plan = {"kind": "air_rail_supplement", "id": "supp-MU1-G1", "synthetic": True}
        job = self._run({"air_rail": {"api_key": "test", "supplement_hubs": True}},
                        lambda *args: [plan])
        self.assertEqual(job["air_rail_supplement"], [plan])
        self.assertIsNone(job["air_rail_supplement_error"])


if __name__ == "__main__":
    unittest.main()
