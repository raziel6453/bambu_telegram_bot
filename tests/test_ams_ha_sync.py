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
from mapping_store import read_mapping, write_json_atomic


class MappingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "mapping.json"
        self.path.write_text('{"0":41}')
        self.env = {
            "_command_guard": __import__("types").SimpleNamespace(blocked=False, sent_command=lambda c: None, observe=lambda d: [], state_changed=lambda g: None), "PRINTER_CONTROL": True, "_remind_printer_slot": lambda slot, spool: None,
            "os": os, "json": json, "SPOOLMAN_MAPPING_FILE": str(self.path),
            "read_mapping": read_mapping, "write_json_atomic": write_json_atomic,
            "request_pushall": Mock(),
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
        functions = {"save_mapping", "_save_spool_mapping", "_printer_link_up", "_gcode_age",
                     "_refresh_printer_state", "_printer_allows_mapping", "_mapping_block_reason"}
        constants = {"GCODE_FRESH_SECONDS", "GCODE_REFRESH_TIMEOUT", "_MAPPING_SAFE_STATES"}
        nodes = [n for n in ast.parse((ROOT / "bambu_monitor.py").read_text()).body
                 if (isinstance(n, ast.FunctionDef) and n.name in functions) or
                 (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) in constants)]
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

    def test_stale_state_rejected_when_printer_does_not_answer(self):
        self.env["_state"]["_last_gcode_report"] = time.monotonic() - 61
        self.env["GCODE_REFRESH_TIMEOUT"] = 0.2
        self.assertTrue(self.assign(2, 42))
        self.env["request_pushall"].assert_called_once()
        self.assertEqual(json.loads(self.path.read_text()), {"0": 41})

    def test_idle_delta_printer_is_refreshed_then_accepted(self):
        state = self.env["_state"]
        state["_last_gcode_report"] = time.monotonic() - 3600
        self.env["request_pushall"].side_effect = lambda: state.update(
            _last_gcode_report=time.monotonic())
        self.assertIsNone(self.assign(2, 42))
        self.env["request_pushall"].assert_called_once()

    def test_refresh_revealing_a_print_is_rejected(self):
        state = self.env["_state"]
        state["_last_gcode_report"] = time.monotonic() - 3600
        self.env["request_pushall"].side_effect = lambda: state.update(
            gcode_state="RUNNING", _last_gcode_report=time.monotonic())
        self.assertEqual(self.assign(2, 42), "map_locked")

    def test_paused_offline_and_disconnected_are_rejected(self):
        for change in ({"gcode_state": "PAUSE"}, {"gcode_state": "RUNNING"}, {"gcode_state": ""}):
            self.env["_state"].update(change)
            self.assertEqual(self.assign(2, 0), "map_locked")
        self.env["_state"]["gcode_state"] = "IDLE"
        self.env["_mqtt_client"].is_connected.return_value = False
        self.assertEqual(self.assign(2, 0), "map_locked")
        self.env["_mqtt_client"] = None
        self.assertEqual(self.assign(2, 0), "map_locked")

    def test_stale_printing_flag_does_not_lock_an_idle_printer(self):
        self.env["_state"]["printing"] = True
        self.assertIsNone(self.assign(2, 42))

    def test_spoolman_outage_blocks_assign_but_not_unassign(self):
        self.env["_spoolman_get"].return_value = None
        self.assertEqual(self.assign(2, 42), "map_unreachable")
        self.assertIsNone(self.assign(1, 0))
        self.assertEqual(json.loads(self.path.read_text()), {})

    def test_upgrade_preserves_other_entries_and_restricts_permissions(self):
        self.path.write_text('{"0":41,"3":"77"}')
        os.chmod(self.path, 0o644)
        self.assertIsNone(self.assign(2, 42))
        self.assertEqual(read_mapping(self.path), {"0": 41, "1": 42, "3": "77"})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_failed_write_keeps_previous_file(self):
        self.env["write_json_atomic"] = Mock(side_effect=OSError("disk full"))
        self.assertEqual(self.assign(2, 42), "map_save_failed")
        self.assertEqual(self.path.read_text(), '{"0":41}')

    def test_publish_failure_does_not_report_a_saved_assignment_as_failed(self):
        self.env["_ams_ha_sync"].publish_state.side_effect = RuntimeError
        self.assertIsNone(self.assign(2, 42))

    def test_simultaneous_requests_never_duplicate_a_spool(self):
        for _ in range(20):
            self.path.write_text("{}")
            results = []
            gate = threading.Barrier(4)
            def run(slot):
                gate.wait()
                results.append(self.assign(slot, 42))
            threads = [threading.Thread(target=run, args=(s,)) for s in (1, 2, 3, 4)]
            [x.start() for x in threads]; [x.join(5) for x in threads]
            self.assertEqual(results.count(None), 1)
            self.assertEqual(list(read_mapping(self.path).values()), [42])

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

    def drain(self):
        while not self.bridge.commands.empty():
            self.bridge.handle_command(*self.bridge.commands.get_nowait())

    def test_command_routes_to_authoritative_writer_and_ignores_retained(self):
        msg = SimpleNamespace(topic="bambubuddy/" + "a" * 32 + "/ams/2/set", payload=b"42", retain=True)
        self.bridge.on_message(self.bridge.client, None, msg)
        self.bridge.assign.assert_not_called()
        msg.retain = False
        self.bridge.on_message(self.bridge.client, None, msg)
        self.bridge.assign.assert_not_called()  # never on the network thread
        self.drain()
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
        self.bridge.on_message(self.bridge.client, None, SimpleNamespace(
            topic=prefix + "/2/set", payload=b"42", retain=False, dup=True))
        self.drain()
        self.bridge.assign.assert_not_called()

    def results(self):
        return [json.loads(c.args[1]) for c in self.bridge.client.publish.call_args_list
                if c.args[0] == self.bridge.prefix + "/result"]

    def test_rejection_and_crash_give_distinct_feedback(self):
        self.bridge.assign.side_effect = ["nope", RuntimeError("secret detail")]
        self.bridge.handle_command(2, 42)
        self.bridge.handle_command(2, 42)
        first, second = self.results()
        self.assertEqual((first["ok"], first["error"]), (False, "nope"))
        self.assertFalse(second["ok"])
        self.assertNotIn("secret", second["error"])
        self.assertGreater(second["sequence"], first["sequence"])

    def test_command_flood_is_bounded(self):
        msg = SimpleNamespace(topic=self.bridge.prefix + "/2/set", payload=b"42", retain=False)
        for _ in range(50):
            self.bridge.on_message(self.bridge.client, None, msg)
        self.assertEqual(self.bridge.commands.qsize(), 8)
        self.assertFalse(self.results()[-1]["ok"])

    def test_damaged_mapping_marks_unavailable_instead_of_unassigned(self):
        self.bridge.load = Mock(side_effect=ValueError)
        self.bridge.publish_state()
        self.assertEqual([c.args[:2] for c in self.bridge.client.publish.call_args_list],
                         [(self.bridge.prefix + "/availability", "offline")])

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
            path = Path(d) / "ams_bridge_id"
            path.write_text(value + "\n")  # format written by the earlier branch build
            self.assertEqual(value, bridge_id(d))
            path.write_text("damaged")
            with self.assertRaises(ValueError):
                bridge_id(d)

    def test_eligible_inventory(self):
        self.assertEqual(eligible_ids([{"id": 1, "remaining_weight": 3},
                                       {"id": 2, "remaining_weight": 0},
                                       {"id": 3, "remaining_weight": 3, "archived": True}]), [1])
        self.assertIsNone(eligible_ids(None))


if __name__ == "__main__":
    unittest.main()
