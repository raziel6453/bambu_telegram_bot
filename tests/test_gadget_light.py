"""Chamber light for Gadget camera checks, and recent-only webhook alerts."""
import ast
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

APP = Path(__file__).resolve().parents[1] / "bambu_telegram_bot"
sys.path.insert(0, str(APP))
import octoeverywhere_notifications as octo


class ImmediateThread:
    def __init__(self, target, daemon=None):
        self.target = target

    def start(self):
        self.target()


class AutoLightTest(unittest.TestCase):
    def setUp(self):
        names = {"_auto_light_enabled", "_auto_light", "_light_warning"}
        nodes = [n for n in ast.parse((APP / "bambu_monitor.py").read_text()).body
                 if isinstance(n, ast.FunctionDef) and n.name in names]
        self.light = {"state": "off"}
        self.set = Mock(side_effect=lambda eid, state: self.light.update(state=state))
        self.env = {"HA_AVAILABLE": True, "options": {"gadget_api_enabled": True}, "_state": {},
                    "_lock": threading.Lock(), "log": Mock(), "LANGUAGE": "en",
                    "threading": type("T", (), {"Thread": ImmediateThread}),
                    "ha_light_state": lambda: (self.light["state"], "light.a1_chamber"),
                    "ha_light_set": lambda eid, state: self.set(eid, state)}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "bambu_monitor.py", "exec"), self.env)

    def test_turns_on_at_start_and_off_at_end(self):
        self.env["_auto_light"](True)
        self.assertEqual(self.light["state"], "on")
        self.assertTrue(self.env["_state"]["auto_light"])
        self.env["_auto_light"](False)
        self.assertEqual(self.light["state"], "off")
        self.assertNotIn("auto_light", self.env["_state"])

    def test_turning_off_while_the_message_handler_holds_the_lock_does_not_hang(self):
        self.env["_auto_light"](True)
        done = threading.Event()

        def end_of_print():
            with self.env["_lock"]:  # as on_message does
                self.env["_auto_light"](False)
            done.set()
        threading.Thread(target=end_of_print, daemon=True).start()
        self.assertTrue(done.wait(2), "deadlock: _auto_light(False) waited for _lock")
        self.assertEqual(self.light["state"], "off")

    def test_never_turns_off_a_light_the_user_turned_on(self):
        self.light["state"] = "on"
        self.env["_auto_light"](True)
        self.env["_auto_light"](False)
        self.assertEqual(self.light["state"], "on")
        self.set.assert_not_called()

    def test_disabled_without_gadget_option_or_home_assistant(self):
        for change in ({"options": {"gadget_api_enabled": False}},
                       {"options": {"gadget_api_enabled": True, "gadget_auto_light": False}},
                       {"HA_AVAILABLE": False}):
            self.env.update(change)
            self.env["_auto_light"](True)
            self.set.assert_not_called()

    def test_status_warning_only_for_a_monitored_running_print_in_the_dark(self):
        warn = self.env["_light_warning"]
        self.assertIn("unreliable", warn("off", "RUNNING"))
        self.assertEqual(warn("on", "RUNNING"), "")
        self.assertEqual(warn("off", "PAUSE"), "")
        self.assertEqual(warn(None, "RUNNING"), "")
        self.env["options"]["gadget_api_enabled"] = False
        self.assertEqual(warn("off", "RUNNING"), "")

    def test_state_machine_calls_light_on_start_and_off_at_end(self):
        source = (APP / "bambu_monitor.py").read_text()
        start = source.index("_on_print_start(mc_percent, mc_remaining, filename, new_weight)")
        self.assertIn("_auto_light(True)", source[start:start + 120])
        self.assertIn('if gcode_state in ("FINISH", "FAILED", "IDLE") and _state.get("auto_light"):\n'
                      '            _auto_light(False)', source)


class RecentAlertTest(unittest.TestCase):
    def test_old_alerts_are_left_out_of_status(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [1_000_000.0]
            relay = octo.NotificationRelay(Path(directory) / "state.json", Mock(), clock=lambda: now[0])
            relay.state["last_gadget"] = {"received": now[0], "event": 7, "file": "Vase"}
            self.assertIn("Vase", relay.gadget_status("en", max_age=86400))
            now[0] += 12 * 86400
            self.assertEqual(relay.gadget_status("en", max_age=86400), "🤖 Gadget: no alerts in the last 24 hours.")
            self.assertIn("12 days ago", relay.gadget_status("en"))  # unchanged without max_age


if __name__ == "__main__":
    unittest.main()
