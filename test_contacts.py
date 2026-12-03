# -*- coding: utf-8 -*-
"""联系人读取与同步的离线测试，不访问 12306，不写入真实配置。"""
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

import server
from order import OrderClient


class ContactTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(dir=os.path.dirname(server.CONFIG_PATH))
        self.config_path = os.path.join(self.temp_dir.name, "config.yaml")
        self.config_patch = patch.object(server, "CONFIG_PATH", self.config_path)
        self.config_patch.start()
        server.save_config({
            "trip": {}, "schedule": {}, "standby": {}, "air_rail": {},
            "contacts": [], "passengers": [{"name": "已选甲"}, {"name": "已失效"}],
        })
        self.client = server.app.test_client()

    def tearDown(self):
        self.config_patch.stop()
        self.temp_dir.cleanup()

    def read_config(self):
        with open(self.config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)

    def test_order_client_can_list_all_and_filter_for_order(self):
        rows = [
            {"passenger_name": "联系人甲", "passenger_id_no": "ID-A"},
            {"passenger_name": "联系人乙", "passenger_id_no": "ID-B"},
        ]
        client = OrderClient(Mock())
        client._post = Mock(return_value={"data": {"normal_passengers": rows}})
        self.assertEqual(client.list_passengers(), rows)
        selected = client.get_passengers(["联系人乙"])
        self.assertEqual([p["passenger_name"] for p in selected], ["联系人乙"])

    def test_sync_stores_only_names_and_does_not_select_all(self):
        rows = [
            {"passenger_name": "联系人甲", "passenger_id_no": "ID-A"},
            {"passenger_name": "已选甲", "passenger_id_no": "ID-B"},
            {"passenger_name": "联系人乙", "passenger_id_no": "ID-C"},
        ]
        with patch("server.load_session", return_value=Mock()), patch("server.OrderClient") as order_class:
            order_class.return_value.list_passengers.return_value = rows
            response = self.client.post("/api/passengers/sync")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["count"], 3)
        self.assertEqual(response.get_json()["selected_count"], 1)
        saved = self.read_config()
        self.assertEqual([p["name"] for p in saved["contacts"]], ["联系人甲", "已选甲", "联系人乙"])
        self.assertEqual(saved["passengers"], [{"name": "已选甲"}])
        with open(self.config_path, "r", encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("passenger_id_no", raw)
        self.assertNotIn("ID-A", raw)

    def test_sync_requires_valid_login(self):
        before = self.read_config()
        with patch("server.load_session", return_value=None):
            response = self.client.post("/api/passengers/sync")
        self.assertEqual(response.status_code, 401)
        self.assertIn("请重新扫码登录", response.get_json()["error"])
        self.assertEqual(self.read_config(), before)

    def test_status_separates_contacts_and_selected_passengers(self):
        cfg = self.read_config()
        cfg["contacts"] = [{"name": "联系人甲"}, {"name": "已选甲"}, {"name": "联系人乙"}]
        server.save_config(cfg)
        with patch("server.check_login_cached", return_value=True):
            data = self.client.get("/api/status").get_json()
        self.assertEqual(len(data["contacts"]), 3)
        self.assertEqual(data["passengers"], ["已选甲", "已失效"])
        self.assertEqual(data["grab_modes"],
                         {"direct": True, "transfer": False, "air_rail": False, "flight": False})

    def test_grab_start_rejects_empty_modes_without_starting_thread(self):
        with patch("server.run_grab") as run:
            response = self.client.post("/api/grab/start", json={
                "grab_modes": {"direct": False, "transfer": False, "air_rail": False}
            })
        self.assertEqual(response.status_code, 400)
        self.assertIn("至少选择一种", response.get_json()["error"])
        run.assert_not_called()

    def test_ignore_is_deduplicated_and_can_be_restored(self):
        option_id = "a" * 20
        with patch.dict(server.STATE, {"grabbing": False}):
            first = self.client.post("/api/options/ignore", json={"option_id": option_id})
            second = self.client.post("/api/options/ignore", json={"option_id": option_id})
            self.assertEqual(first.get_json()["ignored_count"], 1)
            self.assertEqual(second.get_json()["ignored_count"], 1)
            self.assertEqual(self.read_config()["ignored_options"], [option_id])
            restored = self.client.post("/api/options/restore")
        self.assertEqual(restored.get_json()["ignored_count"], 0)
        self.assertEqual(self.read_config()["ignored_options"], [])

    def test_running_grab_cannot_change_ignore_list(self):
        with patch.dict(server.STATE, {"grabbing": True}):
            response = self.client.post("/api/options/ignore", json={"option_id": "b" * 20})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("ignored_options", self.read_config())


if __name__ == "__main__":
    unittest.main()
