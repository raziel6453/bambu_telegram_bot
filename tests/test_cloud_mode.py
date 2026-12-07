"""Cloud mode: no printer control from the bot, refusal detection, Handy reminder."""
import ast
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

APP = Path(__file__).resolve().parents[1] / "bambu_telegram_bot"
sys.path.insert(0, str(APP))
from command_guard import CommandGuard, is_rejection
from spool_display import printer_slot_reminder
from telegram_menu import menu_view

SOURCE = APP / "bambu_monitor.py"


def load(names, env):
    nodes = []
    for node in ast.parse(SOURCE.read_text()).body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            node.decorator_list = []
            nodes.append(node)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), env)
    return env


class Types:
    class InlineKeyboardMarkup:
        def __init__(self, **kw): self.buttons = []
        def add(self, *b): self.buttons += b
        def row(self, *b): self.buttons += b
    InlineKeyboardButton = staticmethod(lambda text, callback_data: SimpleNamespace(data=callback_data))


class MenuAndCommandsTest(unittest.TestCase):
    def actions(self, gcode, control):
        _, keyboard = menu_view(Types, "en", "control", gcode, control=control)
        return [b.data for b in keyboard.buttons]

    def test_menu_hides_controls_without_printer_control(self):
        for gcode in ("RUNNING", "PAUSE", "PREPARE"):
            actions = self.actions(gcode, False)
            self.assertIn("menu:action:light", actions)
            for hidden in ("pause", "resume", "cancel"):
                self.assertNotIn(f"menu:action:{hidden}", actions)
        self.assertIn("menu:action:pause", self.actions("RUNNING", True))
        self.assertIn("menu:action:cancel", self.actions("RUNNING", True))

    def test_main_menu_has_light_directly_without_control(self):
        _, keyboard = menu_view(Types, "en", "main", "RUNNING", control=False)
        actions = [b.data for b in keyboard.buttons]
        self.assertIn("menu:action:light", actions)
        self.assertNotIn("menu:page:control", actions)
        _, keyboard = menu_view(Types, "en", "main", "RUNNING", control=True)
        actions = [b.data for b in keyboard.buttons]
        self.assertIn("menu:page:control", actions)
        self.assertNotIn("menu:action:light", actions)

    def test_commands_point_to_handy_and_send_nothing(self):
        bot, send = Mock(), Mock()
        env = load({"cmd_pause", "cmd_resume", "cmd_cancel", "cb_cancel", "_no_control_text"},
                   {"bot": bot, "chat_ok": lambda m: True, "PRINTER_CONTROL": False, "LANGUAGE": "en",
                    "printer_cmd": send, "_lock": threading.Lock(), "_state": {"printing": True},
                    "t": lambda k, **kw: k, "_control_warning": lambda: "", "TELEGRAM_CHAT_ID": "1"})
        message = SimpleNamespace(chat=SimpleNamespace(id=1), text="/pause")
        for name in ("cmd_pause", "cmd_resume", "cmd_cancel"):
            env[name](message)
            self.assertIn("Bambu Handy", bot.reply_to.call_args.args[1])
        # An old confirmation button cannot cancel either.
        env["cb_cancel"](SimpleNamespace(id="x", data="cancel_yes",
                                         message=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=5)))
        self.assertIn("Bambu Handy", bot.edit_message_text.call_args.args[0])
        send.assert_not_called()

    def test_help_lists_controls_only_when_enabled(self):
        bot = Mock()
        env = load({"cmd_commands"}, {"bot": bot, "chat_ok": lambda m: True, "PRINTER_CONTROL": False,
                                      "LANGUAGE": "en", "t": lambda k: "help"})
        env["cmd_commands"](SimpleNamespace())
        self.assertNotIn("/pause", bot.reply_to.call_args.args[1])
        env["PRINTER_CONTROL"] = True
        env["cmd_commands"](SimpleNamespace())
        self.assertIn("/pause", bot.reply_to.call_args.args[1])

    def test_gadget_never_publishes_pause_without_control(self):
        client = Mock()
        env = load({"_gadget_pause"}, {
            "_lock": threading.Lock(), "_mqtt_client": client, "PRINTER_SERIAL": "S", "json": __import__("json"),
            "_command_guard": CommandGuard(), "PRINTER_CONTROL": False,
            "_gadget_printer_state": lambda: {"fresh": True, "job": "j", "state": "RUNNING"}})
        self.assertEqual(env["_gadget_pause"]("j"), "blocked")
        client.publish.assert_not_called()
        env["PRINTER_CONTROL"] = True
        client.publish.return_value = SimpleNamespace(rc=0)
        self.assertTrue(env["_gadget_pause"]("j"))
        client.publish.assert_called_once()


class CommandGuardTest(unittest.TestCase):
    def test_recognises_the_verification_refusal(self):
        self.assertTrue(is_rejection({"hms": [{"attr": 0x05000500, "code": 0x00010007}]}))
        self.assertTrue(is_rejection({"command": "pause", "result": "failed", "reason": "mqtt message verify failed"}))
        self.assertFalse(is_rejection({"hms": [{"attr": 0x05000500, "code": 0x1}]}))
        self.assertFalse(is_rejection({"result": "success"}))

    def test_reports_each_command_once_and_clears_when_a_command_works(self):
        now = [0]
        guard = CommandGuard(clock=lambda: now[0])
        guard.sent_command("pause")
        refusal = {"hms": [{"attr": 0x05000500, "code": 0x00010007}]}
        self.assertEqual(guard.observe(refusal), ["pause"])
        self.assertEqual(guard.observe(refusal), [])
        self.assertTrue(guard.blocked)
        guard.sent_command("pause")
        now[0] = 31  # too old to blame on this command
        self.assertEqual(guard.observe(refusal), [])
        guard.sent_command("resume")
        guard.state_changed("RUNNING")
        self.assertFalse(guard.blocked)


class HandyReminderTest(unittest.TestCase):
    spool = {"id": 42, "filament": {"material": "PLA", "color_hex": "F5E10A", "name": "Lemon Yellow",
                                     "vendor": {"name": "YOOPAI"}}}

    def test_no_reminder_when_printer_already_matches_material_and_colour_family(self):
        self.assertIsNone(printer_slot_reminder(3, self.spool, {"type": "PLA", "color": "FFE000FF"}))
        self.assertIsNone(printer_slot_reminder(3, self.spool, {"type": "pla", "color": "#F5E10A"}))

    def test_reminds_with_exact_values_when_different_or_empty(self):
        text = printer_slot_reminder(3, self.spool, {"type": "PETG", "color": "FFFFFFFF"})
        self.assertIn("slot 3 → PLA · 🟡 Yellow (#F5E10A)", text)
        self.assertIn("Spool #42 YOOPAI Lemon Yellow", text)
        self.assertIn("currently shows: PETG · ⚪ White", text)
        self.assertIn("not set", printer_slot_reminder(1, self.spool, {"type": "Unknown"}))
        self.assertIn("not set", printer_slot_reminder(1, self.spool, None))
        self.assertIn("סלוט 1", printer_slot_reminder(1, self.spool, {}, "he"))

    def test_missing_spoolman_details_still_remind(self):
        text = printer_slot_reminder(2, {"id": 7, "filament": {}}, {"type": "PLA", "color": "000000FF"})
        self.assertIn("unknown material", text)

    def test_reminder_runs_after_assign_only(self):
        source = SOURCE.read_text()
        body = source[source.index("def _save_spool_mapping"):source.index("def _remind_printer_slot")]
        self.assertIn("    if spool_id:\n        _remind_printer_slot(slot, spool)\n    return None", body)


if __name__ == "__main__":
    unittest.main()
