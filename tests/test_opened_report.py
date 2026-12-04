"""/opened: which rolls are open, from the Spoolman Boolean extra field."""
import ast
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1] / "bambu_telegram_bot"
sys.path.insert(0, str(ROOT))
import spool_display
from spool_display import color_emoji, opened_report, opened_value
from telegram_menu import menu_view


def spool(sid, grams, opened=None, **extra):
    data = {"id": sid, "remaining_weight": grams, "archived": False,
            "filament": {"name": f"PLA {sid}", "vendor": {"name": "Brand"}, "color_hex": "FF0000"}, "extra": {}}
    if opened is not None:
        data["extra"]["opened"] = opened
    data.update(extra)
    return data


class OpenedReportTest(unittest.TestCase):
    def test_spoolman_json_text_and_native_values(self):
        for raw, value in (('"true"', True),  # double-encoded by inventory card <= 1.1.0
                            ("true", True), ("false", False), (True, True), (False, False),
                           ("True", True), ("", None), ("maybe", None)):
            with self.subTest(raw):
                self.assertIs(opened_value({"extra": {"opened": raw}}), value)
        self.assertIsNone(opened_value({}))
        self.assertIs(opened_value({"extra": {"used": "true"}}, "used"), True)

    def test_lists_open_rolls_least_first_and_counts_the_rest(self):
        spools = [spool(1, 500, "true"), spool(2, 64, "true"), spool(3, 900, "false"), spool(4, 300),
                  spool(5, 100, "true", archived=True), spool(6, 0, "true"), spool(7, None, "true")]
        text = opened_report(spools, "opened", "en", color_emoji)
        lines = text.splitlines()
        self.assertEqual(lines[0], "🔓 Open rolls: 3 · 0.56 kg")
        self.assertEqual(lines[1:4], ["#2 🔴 Brand PLA 2 · 64 g", "#1 🔴 Brand PLA 1 · 500 g",
                                      "#7 🔴 Brand PLA 7 · weight unknown"])
        self.assertTrue(text.endswith("🔒 Sealed: 2"))  # unmarked counts as sealed
        self.assertNotIn("#5", text)
        self.assertNotIn("#6", text)

    def test_hebrew_and_no_marks_yet(self):
        self.assertIn("גלילים פתוחים: 1", opened_report([spool(1, 10, "true")], "opened", "he", color_emoji))
        self.assertEqual(opened_report([spool(1, 10)], "opened", "en", color_emoji),
                         "🔓 Open rolls: 0 · 0.00 kg\nNo open rolls.\n\n🔒 Sealed: 1")
        self.assertIn("No open rolls.", opened_report([spool(1, 10, "false")], "opened", "en", color_emoji))

    def test_command_is_read_only_and_reports_outages(self):
        source = (ROOT / "bambu_monitor.py").read_text()
        node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "cmd_opened")
        node.decorator_list = []
        bot = Mock()
        env = {"bot": bot, "chat_ok": lambda m: True, "SPOOLMAN_URL": "http://spoolman.invalid",
               "t": lambda key, **kw: key, "OPENED_FIELD": "opened", "LANGUAGE": "en",
               "opened_report": opened_report, "color_to_emoji": color_emoji,
               "split_messages": spool_display.split_messages,
               "_spoolman_get": Mock(return_value=[spool(1, 10, "true")])}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "bambu_monitor.py", "exec"), env)
        message = SimpleNamespace(chat=SimpleNamespace(id=1))
        env["cmd_opened"](message)
        self.assertIn("Open rolls: 1", bot.reply_to.call_args.args[1])
        env["_spoolman_get"].assert_called_once_with("/api/v1/spool")
        env["_spoolman_get"].return_value = None
        env["cmd_opened"](message)
        self.assertEqual(bot.reply_to.call_args.args[1], "map_unreachable")

    def test_menu_has_the_button_and_dispatch_knows_it(self):
        class Types:
            class InlineKeyboardMarkup:
                def __init__(self, **kw): self.buttons = []
                def add(self, *b): self.buttons += b
                def row(self, *b): self.buttons += b
            InlineKeyboardButton = staticmethod(lambda text, callback_data: SimpleNamespace(data=callback_data))
        _, keyboard = menu_view(Types, "en", "spools")
        self.assertIn("menu:action:opened", [b.data for b in keyboard.buttons])
        self.assertIn('"opened": cmd_opened', (ROOT / "bambu_monitor.py").read_text())


if __name__ == "__main__":
    unittest.main()
