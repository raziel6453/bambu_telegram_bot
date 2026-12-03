"""Offline checks for the MQTT bridge and authoritative mapping writer."""
import ast
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1] / "bambu_telegram_bot"
sys.path.insert(0, str(ROOT))
from ams_ha_sync import AMSHASync, eligible_ids, bridge_id


class MappingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "mapping.json"
        self.path.write_text('{"0":41}')
        self.env = {
            "os": os, "json": json, "SPOOLMAN_MAPPING_FILE": str(self.path),
            "_lock": threading.Lock(), "_mapping_lock": threading.RLock(),
            "_state": {"gcode_state": "IDLE", "_live_gcode": True, "_last_gcode_report": time.monotonic()},
            "time": time, "_mqtt_client": Mock(),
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

    def test_stale_state_rejected(self):
        self.env["_state"]["_last_gcode_report"] = time.monotonic() - 61
        self.assertTrue(self.assign(2, 42))
        self.assertEqual(json.loads(self.path.read_text()), {"0": 41})

    def test_corrupt_mapping_preserved(self):
        self.path.write_text("corrupt")
        self.assertTrue(self.assign(2, 42))
        self.assertEqual(self.path.read_text(), "corrupt")


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.mqtt = Mock()
        self.mapping = {"0": 41}
        self.bridge = AMSHASync(self.mqtt, {
            "ams_mqtt_host": "core-mosquitto", "ams_mqtt_allow_local_plaintext": True, "ams_mqtt_username": "test",
            "ams_mqtt_password": "test",
        }, "a" * 32, lambda: self.mapping, Mock(return_value=None), Mock())
        self.bridge.connected = True
        self.bridge.ids = [41, 42]

    def test_state_and_discovery(self):
        self.bridge.publish_state()
        publications = {c.args[0]: c.args[1] for c in self.bridge.client.publish.call_args_list}
        self.assertEqual(publications["bambubuddy/" + "a" * 32 + "/ams/1/state"], "41")
        self.assertEqual(publications["bambubuddy/" + "a" * 32 + "/ams/2/state"], "0")
        cfg = json.loads(publications["homeassistant/select/bambubuddy_" + "a" * 32 + "/slot_1/config"])
        self.assertEqual(cfg["options"], ["0", "41", "42"])
        self.assertFalse(cfg["optimistic"])
        self.assertFalse(cfg["retain"])
        self.assertEqual(cfg["qos"], 0)

    def test_command_routes_to_authoritative_writer_and_ignores_retained(self):
        msg = SimpleNamespace(topic="bambubuddy/" + "a" * 32 + "/ams/2/set", payload=b"42", retain=True)
        self.bridge.on_message(self.bridge.client, None, msg)
        self.bridge.assign.assert_not_called()
        msg.retain = False
        self.bridge.on_message(self.bridge.client, None, msg)
        self.bridge.assign.assert_called_once_with(2, 42)
        result = self.bridge.client.publish.call_args
        self.assertEqual(result.args[0], "bambubuddy/" + "a" * 32 + "/ams/result")
        self.assertTrue(json.loads(result.args[1])["ok"])

    def test_malformed_and_foreign_commands(self):
        prefix = self.bridge.prefix
        for topic, payload in [(prefix + "/5/set", b"42"), ("other/2/set", b"42"),
                               (prefix + "/2/set", b"00042"), (prefix + "/2/set", b"x" * 100),
                               (prefix + "/2/set", b"\xff")]:
            self.bridge.on_message(self.bridge.client, None, SimpleNamespace(topic=topic, payload=payload, retain=False))
        self.bridge.assign.assert_not_called()

    def test_plaintext_requires_same_host_and_explicit_consent(self):
        config = {"ams_mqtt_host": "core-mosquitto", "ams_mqtt_username": "u", "ams_mqtt_password": "p"}
        for host, opt_in in [("core-mosquitto", False), ("external.invalid", True)]:
            with self.assertRaises(ValueError):
                AMSHASync(self.mqtt, dict(config, ams_mqtt_host=host, ams_mqtt_allow_local_plaintext=opt_in),
                          "b" * 32, Mock(), Mock(), Mock())

    def test_tls_uses_verified_context(self):
        config = {"ams_mqtt_host": "broker.invalid", "ams_mqtt_username": "u", "ams_mqtt_password": "p",
                  "ams_mqtt_tls": True, "ams_mqtt_port": 8883}
        bridge = AMSHASync(self.mqtt, config, "b" * 32, Mock(), Mock(), Mock())
        ctx = bridge.client.tls_set_context.call_args.args[0]
        self.assertTrue(ctx.check_hostname)
        self.assertNotEqual(ctx.verify_mode, 0)

    def test_persistent_opaque_id(self):
        with tempfile.TemporaryDirectory() as d:
            value = bridge_id(d)
            self.assertRegex(value, r"^[a-f0-9]{32}$")
            self.assertEqual(value, bridge_id(d))

    def test_eligible_inventory(self):
        self.assertEqual(eligible_ids([{"id": 1, "remaining_weight": 3},
                                       {"id": 2, "remaining_weight": 0},
                                       {"id": 3, "remaining_weight": 3, "archived": True}]), [1])
        self.assertIsNone(eligible_ids(None))


if __name__ == "__main__":
    unittest.main()
