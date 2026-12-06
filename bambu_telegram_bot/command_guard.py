"""Notice when the printer refuses the bot's commands.

Since Bambu's "Authorization Control" firmware, a printer outside LAN-only
Developer Mode rejects unsigned MQTT commands and shows
HMS-0500-0500-0001-0007 ("MQTT command verification failed"). Reading
reports still works, so monitoring continues; only control is refused.
"""
import threading
import time

REJECT_ATTR, REJECT_CODE = 0x05000500, 0x00010007
WINDOW_SECONDS = 30
# State a command should reach when the printer accepts it.
EFFECTS = {"pause": ("PAUSE",), "resume": ("RUNNING",), "stop": ("IDLE", "FAILED", "FINISH")}


def is_rejection(print_data):
    """True for the verification HMS code or a failed command ack about verification."""
    for item in print_data.get("hms") or []:
        if isinstance(item, dict) and item.get("attr") == REJECT_ATTR and item.get("code") == REJECT_CODE:
            return True
    result = str(print_data.get("result", "")).lower()
    reason = str(print_data.get("reason", "")).lower()
    return result in ("fail", "failed") and "verif" in reason


class CommandGuard:
    """Remembers recent commands so a rejection can be reported once for each."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.sent = {}
        self.blocked = False  # learned again after a restart, never assumed

    def sent_command(self, command):
        with self.lock:
            self.sent[command] = self.clock()

    def observe(self, print_data):
        """Commands rejected by this report (each reported once)."""
        if not is_rejection(print_data):
            return []
        with self.lock:
            now = self.clock()
            rejected = [c for c, at in self.sent.items() if now - at <= WINDOW_SECONDS]
            for command in rejected:
                del self.sent[command]
            self.blocked = True
            return rejected

    def state_changed(self, gcode_state):
        """A recent command took effect, so commands are accepted again."""
        with self.lock:
            now = self.clock()
            for command, at in list(self.sent.items()):
                if now - at <= WINDOW_SECONDS and gcode_state in EFFECTS.get(command, ()):
                    del self.sent[command]
                    self.blocked = False
