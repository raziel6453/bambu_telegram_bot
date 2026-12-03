"""Offline checks for the MQTT bridge and authoritative mapping writer."""
import ast
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1] / "bambu_telegram_bot"
sys.path.insert(0, str(ROOT))
from ams_ha_sync import AMSHASync, eligible_ids


class MappingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "mapping.json"
        self.path.write_text('{"0":41}')
        self.env = {
            "os": os, "json": json, "SPOOLMAN_MAPPING_FILE": str(self.path),
            "_lock": threading.Lock(), "_mapping_lock": threading.RLock(),
            "_state": {"gcode_state": "IDLE", "_live_gcode": True},
            "LANGUAGE": "en", "t": lambda key: key, "log": Mock(),
            "_ams_ha_sync": Mock(),
            "_spoolman_get": Mock(return_value=[
                {"id": 41, "remaining_weight": 800},
                {"id": 42, "remaining_weight": 100},
                {"id": 43, "remaining_weight": 0},
            ]),
        }
        nodes = [n for n in ast.parse((ROOT / "bambu_monitor.py").read_text()).body
                 if isinstance(n, ast.FunctionDef) and n.name in
                 {"save_mapping", "_save_spool_mapping"}]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT / "bambu_monitor.py"), "exec"), self.env)
        self.assign = self.env["_save_spool_mapping"]

    def test_assign_and_unassign(self):
        self.assertIsNone(self.assign(2, 42))
        self.assertEqual(json.loads(self.path.read_text()), {"0": 41, "1": 42})
        self.assertIsNone(self.assign(2, 0))
        self.assertEqual(json.loads(self.path.read_text()), {"0": 41})
        self.assertEqual(self.env["_ams_ha_sync"].publish_state.call_count, 2)

    def test_duplicate_invalid_and_active_print_rejected(self):
        self.assertTrue(self.assign(2, 41))
        self.assertTrue(self.assign(2, 43))
        self.env["_state"]["gcode_state"] = "PREPARE"
        self.assertTrue(self.assign(2, 42))
        self.env["_state"].update(gcode_state="IDLE", _live_gcode=False)
        self.assertTrue(self.assign(2, 42))
        self.assertEqual(json.loads(self.path.read_text()), {"0": 41})
        self.env["_ams_ha_sync"].publish_state.assert_not_called()

    def test_corrupt_mapping_preserved(self):
        self.path.write_text("corrupt")
        self.assertTrue(self.assign(2, 42))
        self.assertEqual(self.path.read_text(), "corrupt")


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.mqtt = Mock()
        self.mapping = {"0": 41}
        self.bridge = AMSHASync(self.mqtt, {
            "ams_mqtt_host": "broker.invalid", "ams_mqtt_username": "test",
            "ams_mqtt_password": "test",
        }, "serial", lambda: self.mapping, Mock(return_value=None), Mock())
        self.bridge.connected = True
        self.bridge.ids = [41, 42]

    def test_state_and_discovery(self):
        self.bridge.publish_state()
        publications = {c.args[0]: c.args[1] for c in self.bridge.client.publish.call_args_list}
        self.assertEqual(publications["bambubuddy/serial/ams/1/state"], "41")
        self.assertEqual(publications["bambubuddy/serial/ams/2/state"], "0")
        cfg = json.loads(publications["homeassistant/select/bambubuddy_serial/slot_1/config"])
        self.assertEqual(cfg["options"], ["0", "41", "42"])
        self.assertFalse(cfg["optimistic"])
        self.assertFalse(cfg["retain"])

    def test_command_routes_to_authoritative_writer_and_ignores_retained(self):
        msg = SimpleNamespace(topic="bambubuddy/serial/ams/2/set", payload=b"42", retain=True)
        self.bridge.on_message(self.bridge.client, None, msg)
        self.bridge.assign.assert_not_called()
        msg.retain = False
        self.bridge.on_message(self.bridge.client, None, msg)
        self.bridge.assign.assert_called_once_with(2, 42)
        result = self.bridge.client.publish.call_args
        self.assertEqual(result.args[0], "bambubuddy/serial/ams/result")
        self.assertTrue(json.loads(result.args[1])["ok"])

    def test_eligible_inventory(self):
        self.assertEqual(eligible_ids([{"id": 1, "remaining_weight": 3},
                                       {"id": 2, "remaining_weight": 0},
                                       {"id": 3, "remaining_weight": 3, "archived": True}]), [1])
        self.assertIsNone(eligible_ids(None))


if __name__ == "__main__":
    unittest.main()
