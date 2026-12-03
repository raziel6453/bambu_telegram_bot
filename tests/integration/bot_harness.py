"""Run the real bot with Telegram's network calls replaced by stdin/stdout."""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.environ["BOT_SOURCE"])
import ams_ha_sync

ams_ha_sync.CA_DIR = os.environ["CA_DIR"]
ams_ha_sync.REFRESH_SECONDS = 1
import telebot

telebot.TeleBot.set_my_commands = lambda *a, **kw: None  # called at import
import bambu_monitor as bot_module

bot_module.GCODE_FRESH_SECONDS = float(os.environ.get("GCODE_FRESH_SECONDS", "60"))
bot_module.GCODE_REFRESH_TIMEOUT = 2
output_lock = threading.Lock()


class Sent:
    message_id = 999


def emit(chat, text=None, *args, **kwargs):
    with output_lock:
        # One write, so concurrent log lines cannot split a message.
        sys.stdout.write("\nTG " + json.dumps(str(text)) + "\n")
        sys.stdout.flush()
    return Sent()


bot = bot_module.bot
bot.send_message = emit
bot.reply_to = lambda message, text, **kw: emit(message.chat.id, text)
bot.send_photo = lambda *a, **kw: Sent()
bot.edit_message_text = lambda text, *a, **kw: emit(0, text)
bot.edit_message_reply_markup = lambda *a, **kw: None
bot.answer_callback_query = lambda *a, **kw: None
bot.infinity_polling = lambda *a, **kw: None


def telegram():
    for number, line in enumerate(sys.stdin, 1):
        chat = {"id": 123, "type": "private"}
        bot.process_new_messages([telebot.types.Message.de_json({
            "message_id": number, "date": int(time.time()), "chat": chat,
            "from": {"id": 7, "is_bot": False, "first_name": "t"}, "text": line.strip(),
        })])


threading.Thread(target=telegram, daemon=True).start()
bot_module.main()
