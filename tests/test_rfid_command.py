"""Experimental /rfid command: validated, idle-only, exact MQTT payload."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

SOURCE = Path(__file__).resolve().parents[1] / "bambu_telegram_bot" / "bambu_monitor.py"


class RfidCommandTest(unittest.TestCase):
    def setUp(self):
        node = next(n for n in ast.parse(SOURCE.read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == "cmd_rfid")
        node.decorator_list = []
        self.bot, self.cmd = Mock(), Mock(return_value=True)
        self.env = {"bot": self.bot, "chat_ok": lambda m: True, "LANGUAGE": "en", "log": Mock(),
                    "_mapping_block_reason": Mock(return_value=None), "printer_cmd": self.cmd}
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), self.env)

    def run_text(self, text):
        self.env["cmd_rfid"](SimpleNamespace(text=text, chat=SimpleNamespace(id=1)))
        return self.bot.reply_to.call_args.args[1]

    def test_sends_zero_based_slot_for_the_first_ams(self):
        self.assertIn("slot 3", self.run_text("/rfid 3"))
        self.cmd.assert_called_once_with({"command": "ams_get_rfid", "ams_id": 0, "slot_id": 2})

    def test_rejects_bad_input_and_busy_printer(self):
        for text in ("/rfid", "/rfid 0", "/rfid 5", "/rfid x", "/rfid 1 2"):
            self.assertIn("Usage", self.run_text(text))
        self.env["_mapping_block_reason"].return_value = "busy"
        self.assertIn("not printing", self.run_text("/rfid 1"))
        self.cmd.assert_not_called()

    def test_reports_when_not_sent(self):
        self.cmd.return_value = False
        self.assertIn("Could not send", self.run_text("/rfid 1"))


if __name__ == "__main__":
    unittest.main()
