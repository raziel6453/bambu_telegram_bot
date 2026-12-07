#!/usr/bin/env python3
"""
BambuBuddy — Home Assistant Add-on
Clean rewrite. Supports A1/P1/X1 via local or cloud MQTT.
"""

import os, sys, json, html, ssl, threading, logging, requests, yaml, time, math, re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from copy import copy
from spool_wizard import SpoolWizard
from spool_display import (slot_keyboard, spool_description, split_messages, color_emoji, color_name,
                           filament_hex, opened_report, printer_slot_reminder)
from inventory_share import start_inventory_share
from printer_diagnostics import PrinterDiagnostics
from pause_reason import PauseReason
from octoeverywhere_notifications import start_notifications, notification_text
from gadget_guard import GadgetGuard, urgent_text
from gadget_api import GadgetAPI
from telegram_menu import command_entries, menu_view
from ams_ha_sync import AMSHASync, bridge_id
from mapping_store import read_mapping, write_json_atomic
from command_guard import CommandGuard

_pause_reason = PauseReason()

_diagnostics = PrinterDiagnostics()
_octo_notifications = None
_gadget_guard = None
_gadget_api = None
_ams_ha_sync = None

VERSION = "2.5.1"

# ── Dependencies ──────────────────────────────────────────────────────────────
try:
    import paho.mqtt.client as mqtt
except ImportError:
    sys.exit("Missing paho-mqtt. Run: pip install paho-mqtt")

try:
    import telebot
except ImportError:
    sys.exit("Missing pyTelegramBotAPI. Run: pip install pyTelegramBotAPI")


# ── Config Loading ────────────────────────────────────────────────────────────
def load_config():
    # 1. HA Add-on path
    if os.path.exists("/data/options.json"):
        try:
            with open("/data/options.json") as f:
                return json.load(f), "/data"
        except Exception as e:
            print(f"Failed to load /data/options.json: {e}")

    # 2. Local options.json
    if os.path.exists("options.json"):
        try:
            with open("options.json") as f:
                return json.load(f), "."
        except Exception as e:
            print(f"Failed to load options.json: {e}")

    # 3. Local config.yaml (dev fallback)
    if os.path.exists("config.yaml"):
        try:
            with open("config.yaml") as f:
                cfg = yaml.safe_load(f)
                if isinstance(cfg, dict) and "options" in cfg:
                    return cfg["options"], "."
        except Exception as e:
            print(f"Failed to load config.yaml: {e}")

    return {}, "."


options, DATA_DIR = load_config()

# ── Settings ──────────────────────────────────────────────────────────────────
PRINTER_IP       = options.get("printer_ip", "").strip()
PRINTER_SERIAL   = options.get("printer_serial", "").strip()
PRINTER_PASSWORD = options.get("printer_password", "").strip()
BAMBU_USERNAME   = options.get("bambu_username", "").strip()
BAMBU_PASSWORD_  = options.get("bambu_password", "").strip()
TELEGRAM_TOKEN   = options.get("telegram_token", "").strip()
TELEGRAM_CHAT_ID = str(options.get("telegram_chat_id", "")).strip()
LANGUAGE         = options.get("language", "he")
SPOOLMAN_URL     = options.get("spoolman_url", "").strip().rstrip("/")
HA_CAMERA_ENTITY = options.get("ha_camera_entity", "").strip()
HA_LIGHT_ENTITY  = options.get("ha_light_entity", "").strip()
HA_WEIGHT_ENTITY = options.get("ha_weight_entity", "").strip()
LOW_STOCK_THRESH = int(options.get("low_stock_threshold", 100))
OPENED_FIELD     = str(options.get("opened_field") or "opened").strip()
# Bambu firmware rejects unsigned pause/resume/cancel unless LAN Only + Developer
# Mode is on, so printer control is off unless the user enables it.
PRINTER_CONTROL  = options.get("printer_control", False) is True
if not re.fullmatch(r"[A-Za-z0-9_]+", OPENED_FIELD):
    OPENED_FIELD = "opened"

SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
HA_API           = "http://supervisor/core/api"
HA_AVAILABLE     = bool(SUPERVISOR_TOKEN)

SPOOLMAN_MAPPING_FILE = os.path.join(DATA_DIR, "spoolman_mapping.json")
PRINT_HISTORY_FILE    = os.path.join(DATA_DIR, "print_history.json")
STATE_FILE            = os.path.join(DATA_DIR, "persist_state.json")

def local_timezone(name):
    """IANA time zone from the options (default Asia/Jerusalem); a bad name falls back."""
    try:
        return ZoneInfo(str(name or "Asia/Jerusalem").strip())
    except (ValueError, KeyError, OSError):
        print(f"Unknown timezone {name!r}; using Asia/Jerusalem", flush=True)
        return ZoneInfo("Asia/Jerusalem")


LOCAL_TZ = local_timezone(options.get("timezone"))

# ── Validation ────────────────────────────────────────────────────────────────
if not options:
    sys.exit("❌ No configuration found. Provide /data/options.json or config.yaml.")
if not PRINTER_IP or "YOUR_" in PRINTER_IP:
    sys.exit("❌ printer_ip not configured.")
if not TELEGRAM_TOKEN or "YOUR_" in TELEGRAM_TOKEN:
    sys.exit("❌ telegram_token not configured.")
if not TELEGRAM_CHAT_ID or "YOUR_" in TELEGRAM_CHAT_ID:
    sys.exit("❌ telegram_chat_id not configured.")

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("bambu")

log.info(f"=== BambuBuddy {VERSION} ===")
log.info(f"Printer IP: {PRINTER_IP}")
log.info(f"Spoolman: {SPOOLMAN_URL or 'not configured'}")
log.info(f"HA API: {'enabled' if HA_AVAILABLE else 'disabled'}")
log.info(f"Language: {LANGUAGE}")

# ── Telegram Init ─────────────────────────────────────────────────────────────
bot = telebot.TeleBot(TELEGRAM_TOKEN)

def setup_bot_commands():
    cmds = [telebot.types.BotCommand(name, description)
            for name, description in command_entries(LANGUAGE)]
    try:
        bot.set_my_commands(cmds)
        log.info("Registered Telegram bot commands menu.")
    except Exception as e:
        log.warning(f"Could not register bot commands: {e}")

setup_bot_commands()


# ── Localisation ─────────────────────────────────────────────────────────────
STRINGS = {
    "he": {
        "connected":         "✅ המדפסת מחוברת ({mode}) · v{version}",
        "mqtt_failed":       "❌ חיבור MQTT נכשל: {reason}",
        "disconnected":      "🔴 הבוט הופסק.",
        "print_start":       "🖨️ ההדפסה התחילה!\n📄 קובץ: {filename}",
        "print_done":        "✅ ההדפסה הסתיימה!\n📄 קובץ: {filename}\n🧵 חוט שהשתמש: {weight}\n⏱️ סה\"כ זמן: {duration}",
        "print_failed":      "❌ ההדפסה נכשלה.\n📄 קובץ: {filename}",
        "print_paused":      "⏸️ ההדפסה הושהתה.\n📄 קובץ: {filename} | {pct}% (שכבה {layer}/{total_layers})\n🔎 {reason}",
        "print_resumed":     "▶️ ההדפסה חזרה.\n📄 קובץ: {filename}",
        "early_layer":       "✅ שכבה {completed} הסתיימה\n📄 קובץ: {filename}\n⚖️ משקל צפוי: {weight}\n📊 התקדמות: {pct}% (שכבה {layer}/{total_layers})\n⏱️ נותר: {remaining} | יסיים ב: {finish}",
        "progress":          "📊 התקדמות: {pct}% (שכבה {layer}/{total_layers})\n⏱️ נותר: {remaining} | יסיים ב: {finish}",
        "status_printing":   (
            "🖨️ *מדפיס כעת...*\n"
            "📄 קובץ: `{filename}`\n"
            "⚖️ משקל צפוי: {weight}\n"
            "📦 סלוט פעיל: {slot_info}\n"
            "🧵 נותר בספול: {spool_rem}\n"
            "📊 התקדמות: {pct}% (שכבה {layer}/{total_layers})\n"
            "⏱️ נותר: {eta}\n"
            "🏁 יסיים ב: {finish}\n"
            "{light}"
        ),
        "status_paused":     "⏸️ *ההדפסה מושהית*\n📄 קובץ: `{filename}`\n📊 {pct}% (שכבה {layer}/{total_layers})\n{light}",
        "status_idle":       "💤 המדפסת במצב המתנה.\n{light}",
        "external_spool":    "סליל חיצוני",
        "ams_title":         "📦 <b>סטטוס AMS:</b>\n",
        "ams_slot_spoolman": "סלוט {slot}: <b>#{sid}</b> {emoji} {brand} {material} {filname} {color_name} — {grams}g (Spoolman)\n",
        "ams_slot_native":   "סלוט {slot}: {emoji} {ftype} ({brand}) {color_name} — {grams}g\n",
        "ams_slot_empty":    "סלוט {slot}: ❌ ריק\n",
        "ams_slot_unknown":  "סלוט {slot}: <b>#{sid}</b> (אין פרטים מ-Spoolman)\n",
        "ams_no_data":       "❌ אין נתוני AMS עדיין.\nשלח /debug לבדוק חיבור MQTT.",
        "ask_spool_id":      "👇 שיוך לסלוט AMS {slot}: בחר כפתור או שלח את מספר הספול (למשל 10).\nאפשר לפתוח /spools להצגת המלאי, או /cancel לביטול השיוך.",
        "ask_slot_to_map":   "👇 בחר את מספר הסלוט כפי שמסומן ב־AMS (1–4):",
        "map_invalid_spool": "❌ הספול לא נמצא, ריק או בארכיון. שלח מספר של ספול פעיל מתוך /spools.",
        "map_unreachable":   "❌ לא ניתן לאמת את הספול מול Spoolman. לא נשמר שיוך; נסה שוב.",
        "map_expired":       "⌛ בקשת השיוך פגה. התחל מחדש עם /map.",
        "map_cancelled":     "השיוך בוטל.",
        "invalid_number":    "❌ שגיאה: נא להקליד מספר חוקי.",
        "spools_title":      "📦 מלאי Spoolman:\n",
        "spools_empty":      "המלאי ריק.",
        "spoolman_unmapped": "✅ השיוך לסלוט {slot} הוסר.",
        "unassign_button":   "✖️ הסר שיוך מסלוט {slot}",
        "map_locked":        "❌ לא ניתן לשנות שיוך בזמן הדפסה או כשמצב המדפסת אינו ידוע.",
        "map_duplicate":     "❌ הספול כבר משויך לסלוט אחר. הסר קודם את השיוך הקיים.",
        "map_save_failed":   "❌ שמירת השיוך נכשלה. בדוק את קובץ השיוכים ואת הלוג.",
        "spoolman_mapped":   "✅ Spoolman ID {sid} שויך לסלוט {slot}.",
        "spoolman_usage":    "❌ שימוש: /map [סלוט 1-4] [spoolman_id]",
        "spoolman_no_url":   "❌ Spoolman לא הוגדר בהגדרות ה-Add-on.",
        "set_ok":            "✅ ספול חדש נוצר ב-Spoolman ושויך לסלוט {slot}.",
        "set_fail":          "❌ שגיאה ביצירת ספול.",
        "set_usage":         "❌ שימוש: /set [סלוט] [מותג] [חומר]\nלדוגמא: /set 1 Bambu PLA",
        "set_usage":         "❌ שימוש: /set [סלוט] [מותג] [חומר]\nלדוגמא: /set 1 Bambu PLA",
        "ask_update_spool":  "👇 בחר איזה ספול תרצה לעדכן:",
        "ask_new_weight":    "⚖️ מהו המשקל הנותר העדכני (בגרמים) עבור ספול #{sid}?\n\n(שלח מספר, או /cancel לביטול)",
        "update_success":    "✅ ספול #{sid} עודכן בהצלחה! משקל נותר: {weight}g.",
        "update_cancel":     "❌ העדכון בוטל.",
        "spool_loaded":      "🔄 <b>זוהה ספול חדש בסלוט {slot}</b>\nמותג: {brand}\nסוג: {type}\n\nמה תרצה לעשות?",
        "ask_create_weight": "⚖️ מה המשקל ההתחלתי (בגרמים) עבור גליל ה- {brand} {type} החדש?\n\n(שלח מספר, או /cancel לביטול)",
        "create_success":    "✅ ספול חדש נוצר ומופה לסלוט {slot}! מזהה ספול: #{sid}.",
        "spoolman_no_mapping": "⚠️ Spoolman: לא קוזז משקל מסלוט {slot} כי אין לו שיוך לספול. הגדר /map.",
        "spoolman_no_slot": "⚠️ Spoolman: המשקל לא עודכן כי לא ניתן לזהות סלוט משויך. בדוק /map ואת ha_weight_entity.",
        "spoolman_no_weight": "⚠️ Spoolman: המשקל לא עודכן כי חסרים נתוני צריכת פילמנט. בדוק את ha_weight_entity.",
        "spoolman_bad_breakdown": "⚠️ Spoolman: המשקל לא עודכן כי פירוט המשקל ישן, לא תקין או כולל סלוט שאינו נתמך. בדוק את חיישן ha_weight_entity.",
        "spoolman_deduct_ok": "✅ Spoolman: קוזז {amount} מספול #{sid}",
        "spoolman_deduct_fail": "❌ Spoolman: שגיאה בקיזוז משקל מספול #{sid}",
        "low_stock":         "⚠️ ספול #{sid} ({label}) על סיום — נותר {grams}g בלבד!",
        "history_title":     "🗒️ *היסטוריית הדפסות:*\n",
        "history_item":      "📅 {date} | {filename} | {duration} | {usage}\n",
        "history_empty":     "אין הדפסות שמורות.",
        "cam_ok":            "📸 {time}",
        "cam_no_entity":     "❌ לא נמצאה מצלמת Bambu ב-HA.",
        "cam_error":         "❌ שגיאה במשיכת תמונה: {error}",
        "ha_no_api":         "❌ הבוט לא רץ עם HA API.",
        "octo_disabled":     "להפעלת התראות OctoEverywhere: הפעל octoeverywhere_notifications בהגדרות BambuBuddy, שמור והפעל מחדש. לאחר מכן שלח /octo.",
        "octo_failed":       "❌ מקלט התראות OctoEverywhere לא התחיל. בדוק את לוג BambuBuddy.",
        "octo_private":      "פרטי חיבור OctoEverywhere מוצגים רק בצ׳אט הפרטי המורשה של הבוט.",
        "octo_setup":        "חיבור התראות OctoEverywhere ל־BambuBuddy:\n1. פתח https://octoeverywhere.com/notifications?handler=webhook\n2. בחר את המדפסת הזו ומצב LAN.\n3. הדבק את הכתובת ואת Secret Key המופיעים בהודעות הבאות.\n4. שמור ולחץ Test Notification.\n\nהכתובת מיועדת לתוספים באותו Home Assistant. התראות פעילות: חשד לכשל, צורך בהתערבות והתקררות המשטח. שמור את המפתח פרטי.",
        "octo_view":         "🔎 פתיחת המדפסת",
        "light_on":          "💡 המנורה דולקת",
        "light_off":         "🌑 המנורה כבויה",
        "light_no_entity":   "❌ לא נמצא רכיב תאורה של Bambu.",
        "light_error":       "❌ שגיאה בשליטה על המנורה: {error}",
        "ctrl_pause":        "⏸️ שולח פקודת עצירה...",
        "ctrl_resume":       "▶️ שולח פקודת המשך...",
        "ctrl_cancel_ask":   "⚠️ בטוח שברצונך לבטל את ההדפסה?",
        "ctrl_cancel_yes":   "❌ מבטל הדפסה...",
        "ctrl_cancel_no":    "✅ ביטול בוטל — ההדפסה ממשיכת.",
        "ctrl_not_printing": "❌ אין הדפסה פעילה כעת.",
        "help": (
            "🖨️ <b>BambuBuddy — פקודות:</b>\n\n"
            "/menu — תפריט ראשי\n\n"
            "📊 <b>סטטוס</b>\n"
            "/status — סטטוס נוכחי + תמונה\n"
            "/ams — מצב מגשי AMS\n"
            "/history — 10 הדפסות אחרונות\n\n"
            "🎥 <b>מצלמה</b>\n"
            "/cam — צילום חי\n\n"
            "/octo — חיבור התראות OctoEverywhere\n"
            "/gadgetretry — ניסיון Gadget נוסף אחרי תיקון תקלה או חידוש מכסה\n\n"
            "📦 <b>Spoolman</b>\n"
            "/spools — רשימת ספולים\n"
            "/opened — כמה גלילים פתוחים ואילו\n"
            "/map [סלוט] [id] — שיוך סלוט לספול\n"
            "/set [סלוט] [מותג] [חומר] — ספול חדש + שיוך\n"
            "/update — עדכון ידני של משקל ספול\n\n"
            "🔦 <b>כלים</b>\n"
            "/light — הדלקה/כיבוי נורה\n"
            "/addspool — הוספת ספול לפי חומר, צבע ומשקל\n"
            "/debug — נתוני MQTT גולמיים\n"
            "/help — תפריט זה"
        ),
    },
    "en": {
        "connected":         "✅ Printer connected ({mode}) · v{version}",
        "mqtt_failed":       "❌ MQTT connection failed: {reason}",
        "disconnected":      "🔴 Bot stopped.",
        "print_start":       "🖨️ Print started!\n📄 File: {filename}",
        "print_done":        "✅ Print finished!\n📄 File: {filename}\n🧵 Filament used: {weight}\n⏱️ Total time: {duration}",
        "print_failed":      "❌ Print failed.\n📄 File: {filename}",
        "print_paused":      "⏸️ Print paused.\n📄 File: {filename} | {pct}% (Layer {layer}/{total_layers})\n🔎 {reason}",
        "print_resumed":     "▶️ Print resumed.\n📄 File: {filename}",
        "early_layer":       "✅ Layer {completed} completed\n📄 File: {filename}\n⚖️ Est. filament: {weight}\n📊 Progress: {pct}% (Layer {layer}/{total_layers})\n⏱️ Remaining: {remaining} | Finishes at: {finish}",
        "progress":          "📊 Progress: {pct}% (Layer {layer}/{total_layers})\n⏱️ Remaining: {remaining} | Finishes at: {finish}",
        "status_printing":   (
            "🖨️ *Currently Printing...*\n"
            "📄 File: `{filename}`\n"
            "⚖️ Est. filament: {weight}\n"
            "📦 Active Slot: {slot_info}\n"
            "🧵 Spool remaining: {spool_rem}\n"
            "📊 Progress: {pct}% (Layer {layer}/{total_layers})\n"
            "⏱️ Remaining: {eta}\n"
            "🏁 Finishes at: {finish}\n"
            "{light}"
        ),
        "status_paused":     "⏸️ *Print is paused*\n📄 File: `{filename}`\n📊 {pct}% (Layer {layer}/{total_layers})\n{light}",
        "status_idle":       "💤 Printer is idle.\n{light}",
        "external_spool":    "External Spool",
        "ams_title":         "📦 <b>AMS Status:</b>\n",
        "ams_slot_spoolman": "Slot {slot}: <b>#{sid}</b> {emoji} {brand} {material} {filname} {color_name} — {grams}g (Spoolman)\n",
        "ams_slot_native":   "Slot {slot}: {emoji} {ftype} ({brand}) {color_name} — {grams}g\n",
        "ams_slot_empty":    "Slot {slot}: ❌ Empty\n",
        "ams_slot_unknown":  "Slot {slot}: <b>#{sid}</b> (no details from Spoolman)\n",
        "ams_no_data":       "❌ No AMS data yet.\nSend /debug to check MQTT connection.",
        "ask_spool_id":      "👇 Map AMS slot {slot}: choose a button or send the spool ID (e.g. 10).\nUse /spools to see the inventory, or /cancel to cancel mapping.",
        "ask_slot_to_map":   "👇 Choose the slot number marked on your AMS (1–4):",
        "map_invalid_spool": "❌ Spool not found, empty or archived. Send an active spool ID from /spools.",
        "map_unreachable":   "❌ Could not verify the spool with Spoolman. Mapping was not saved; try again.",
        "map_expired":       "⌛ Mapping request expired. Start again with /map.",
        "map_cancelled":     "Mapping cancelled.",
        "invalid_number":    "❌ Error: Please type a valid number.",
        "spools_title":      "📦 Spoolman Inventory:\n",
        "spools_empty":      "Inventory is empty.",
        "spoolman_unmapped": "✅ Slot {slot} unassigned.",
        "unassign_button":   "✖️ Unassign slot {slot}",
        "map_locked":        "❌ Cannot change mapping while printing or while the printer state is unknown.",
        "map_duplicate":     "❌ This spool is already assigned to another slot. Unassign it first.",
        "map_save_failed":   "❌ Could not save the spool mapping. Check the mapping file and the log.",
        "spoolman_mapped":   "✅ Spoolman ID {sid} mapped to Slot {slot}.",
        "spoolman_usage":    "❌ Usage: /map [slot 1-4] [spoolman_id]",
        "spoolman_no_url":   "❌ Spoolman is not configured in Add-on settings.",
        "set_ok":            "✅ New spool created in Spoolman and mapped to Slot {slot}.",
        "set_fail":          "❌ Failed to create spool.",
        "set_usage":         "❌ Usage: /set [slot] [brand] [material]\nExample: /set 1 Bambu PLA",
        "set_usage":         "❌ Usage: /set [slot] [brand] [material]\nExample: /set 1 Bambu PLA",
        "ask_update_spool":  "👇 Choose which spool you want to update:",
        "ask_new_weight":    "⚖️ What is the actual remaining weight (in grams) for Spool #{sid}?\n\n(Send a number, or /cancel to abort)",
        "update_success":    "✅ Spool #{sid} successfully updated! Remaining weight: {weight}g.",
        "update_cancel":     "❌ Update cancelled.",
        "spool_loaded":      "🔄 <b>New Spool Detected in Slot {slot}</b>\nBrand: {brand}\nType: {type}\n\nWhat would you like to do?",
        "ask_create_weight": "⚖️ What is the initial weight (in grams) for the new {brand} {type} spool?\n\n(Send a number, or /cancel to abort)",
        "create_success":    "✅ Spool successfully created and mapped to Slot {slot}! Spool #{sid}.",
        "spoolman_no_mapping": "⚠️ Spoolman: slot {slot} was not deducted because it has no spool mapping. Use /map.",
        "spoolman_no_slot": "⚠️ Spoolman: weight was not updated because the mapped slot could not be identified. Check /map and ha_weight_entity.",
        "spoolman_no_weight": "⚠️ Spoolman: weight was not updated because filament usage is missing. Check ha_weight_entity.",
        "spoolman_bad_breakdown": "⚠️ Spoolman: weight was not updated because the breakdown is stale, invalid or includes an unsupported slot. Check ha_weight_entity.",
        "spoolman_deduct_ok": "✅ Spoolman: Deducted {amount} from Spool #{sid}",
        "spoolman_deduct_fail": "❌ Spoolman: Failed to deduct weight from Spool #{sid}",
        "low_stock":         "⚠️ Spool #{sid} ({label}) is running low — only {grams}g left!",
        "history_title":     "🗒️ *Print History:*\n",
        "history_item":      "📅 {date} | {filename} | {duration} | {usage}\n",
        "history_empty":     "No prints saved yet.",
        "cam_ok":            "📸 {time}",
        "cam_no_entity":     "❌ No Bambu camera found in Home Assistant.",
        "cam_error":         "❌ Error fetching snapshot: {error}",
        "ha_no_api":         "❌ Bot is not running with HA API access.",
        "octo_disabled":     "To enable OctoEverywhere alerts: enable octoeverywhere_notifications in BambuBuddy settings, save and restart. Then send /octo.",
        "octo_failed":       "❌ The OctoEverywhere notification receiver did not start. Check the BambuBuddy log.",
        "octo_private":      "OctoEverywhere connection details are shown only in the bot's authorized private chat.",
        "octo_setup":        "Connect OctoEverywhere notifications to BambuBuddy:\n1. Open https://octoeverywhere.com/notifications?handler=webhook\n2. Select this printer and LAN mode.\n3. Paste the URL and Secret Key from the next messages.\n4. Save and click Test Notification.\n\nThe URL is for add-ons on the same Home Assistant. Enabled alerts: possible failure, user intervention and bed cooled. Keep the key private.",
        "octo_view":         "🔎 Open printer",
        "light_on":          "💡 Light is ON",
        "light_off":         "🌑 Light is OFF",
        "light_no_entity":   "❌ No Bambu light entity found in Home Assistant.",
        "light_error":       "❌ Error controlling light: {error}",
        "ctrl_pause":        "⏸️ Sending pause command...",
        "ctrl_resume":       "▶️ Sending resume command...",
        "ctrl_cancel_ask":   "⚠️ Are you sure you want to cancel the print?",
        "ctrl_cancel_yes":   "❌ Cancelling print...",
        "ctrl_cancel_no":    "✅ Cancel aborted — print continues.",
        "ctrl_not_printing": "❌ No print is currently active.",
        "help": (
            "🖨️ <b>BambuBuddy — Commands:</b>\n\n"
            "/menu — Main menu\n\n"
            "📊 <b>Status</b>\n"
            "/status — Current status + camera snapshot\n"
            "/ams — AMS slot status\n"
            "/history — Last 10 completed prints\n\n"
            "🎥 <b>Camera</b>\n"
            "/cam — Live snapshot (requires HA)\n\n"
            "/octo — Set up OctoEverywhere alerts\n"
            "/gadgetretry — Retry Gadget after fixing account/quota issues\n\n"
            "📦 <b>Spoolman</b>\n"
            "/spools — List inventory\n"
            "/opened — How many rolls are open, and which\n"
            "/map [slot] [id] — Map slot to existing spool\n"
            "/set [slot] [brand] [material] — Create new spool and map slot\n"
            "/update — Manually update a spool's remaining weight\n\n"
            "🔦 <b>Tools</b>\n"
            "/light — Toggle printer lamp\n"
            "/addspool — Add spool with color and weight\n"
            "/debug — Raw MQTT data for troubleshooting\n"
            "/help — Show this menu"
        ),
    },
}


def t(key, **kwargs):
    tmpl = STRINGS.get(LANGUAGE, STRINGS["en"]).get(key, key)
    try:
        return tmpl.format(**kwargs)
    except Exception:
        return tmpl


# ── Utility ───────────────────────────────────────────────────────────────────
def color_to_emoji(hexcode: str) -> str:
    return color_emoji(hexcode)


def hex_to_color_name(hexcode: str) -> str:
    return color_name(hexcode, LANGUAGE)


def fmt_mins(mins: int) -> str:
    if mins <= 0:
        return "–"
    h, m = divmod(int(mins), 60)
    return f"{h}h {m}m" if h else f"{m}m"


def fmt_duration(secs: float) -> str:
    h, rem = divmod(int(secs), 3600)
    m = rem // 60
    return f"{h}h {m}m" if h else f"{m}m"


def finish_time(remaining_mins: int) -> str:
    """Returns HH:MM finish time in the configured local time zone."""
    # Priority 1: HA end_time sensor
    if HA_AVAILABLE:
        we = _ha_weight_entity()
        if we and "_print_weight" in we:
            prefix = we.replace("_print_weight", "")
            raw = _ha_sensor(f"{prefix}_end_time")
            if raw and "T" in str(raw):
                try:
                    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                    if dt.tzinfo is not None:
                        return dt.astimezone(LOCAL_TZ).strftime("%H:%M")
                except Exception:
                    pass
    if remaining_mins <= 0:
        return "–"
    # Remaining minutes are elapsed time; add in UTC across DST transitions.
    return (datetime.now(timezone.utc) + timedelta(minutes=remaining_mins)).astimezone(LOCAL_TZ).strftime("%H:%M")


# ── JSON Persistence ──────────────────────────────────────────────────────────
def _load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f)
    except Exception as e:
        log.error(f"Failed to load {path}: {e}")
    return default


def _save_json(path, data):
    try:
        write_json_atomic(path, data, default=str)
    except Exception as e:
        log.error(f"Failed to save {path}: {e}")


def load_mapping():
    try:
        return read_mapping(SPOOLMAN_MAPPING_FILE)
    except (OSError, ValueError) as e:
        # Readers see no assignments (so nothing is charged to a guessed spool);
        # writers use read_mapping directly and refuse to overwrite the file.
        log.error(f"Spool mapping is unreadable ({type(e).__name__}); restore it from a backup")
        return {}


def save_mapping(m):
    # All assignment writes go through _save_spool_mapping.
    write_json_atomic(SPOOLMAN_MAPPING_FILE, m)


# ── HA Integration ────────────────────────────────────────────────────────────
_discovered = {}  # cache: "camera", "light", "weight"


def _ha_headers():
    return {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}


def _ha_all_states():
    try:
        r = requests.get(f"{HA_API}/states", headers=_ha_headers(), timeout=10)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        log.error(f"HA states fetch failed: {e}")
    return []


def _ha_sensor(entity_id: str):
    """Returns state string of an HA entity, or None if unavailable."""
    if not HA_AVAILABLE or not entity_id:
        return None
    try:
        r = requests.get(f"{HA_API}/states/{entity_id}", headers=_ha_headers(), timeout=5)
        if r.status_code == 200:
            val = r.json().get("state", "")
            if val not in ("unknown", "unavailable", "None", "none", ""):
                return val
    except Exception:
        pass
    return None


def _ha_discover(domain: str, keywords: list):
    """Find a HA entity matching domain + any keyword in entity name."""
    for state in _ha_all_states():
        eid = state.get("entity_id", "")
        if not eid.startswith(f"{domain}."):
            continue
        name = eid.lower()
        if "bambu" in name and any(k in name for k in keywords):
            log.info(f"Auto-discovered {domain}: {eid}")
            return eid
    return None


def _ha_camera_entity():
    if HA_CAMERA_ENTITY:
        return HA_CAMERA_ENTITY
    if "camera" not in _discovered:
        _discovered["camera"] = _ha_discover("camera", ["bambu", "camera"])
    return _discovered.get("camera")


def _ha_light_entity():
    if HA_LIGHT_ENTITY:
        return HA_LIGHT_ENTITY
    if "light" not in _discovered:
        _discovered["light"] = _ha_discover("light", ["lamp", "light", "chamber"])
    return _discovered.get("light")


def _ha_weight_entity():
    if HA_WEIGHT_ENTITY:
        return HA_WEIGHT_ENTITY
    if "weight" not in _discovered:
        for state in _ha_all_states():
            eid  = state.get("entity_id", "")
            sval = state.get("state", "")
            if (eid.startswith("sensor.")
                    and ("print_weight" in eid.lower() or ("bambu" in eid.lower() and "weight" in eid.lower()))
                    and sval not in ("", "unknown", "unavailable", "None")):
                log.info(f"Auto-discovered weight entity: {eid}")
                _discovered["weight"] = eid
                break
    return _discovered.get("weight")


def _parse_ha_slot_weights(entity, start_time=None):
    """HA print-weight attributes are estimated grams per physical AMS tray."""
    if not isinstance(entity, dict) or entity.get("state") in ("unknown", "unavailable"):
        return {}, "unavailable"
    attributes = entity.get("attributes") or {}
    if not isinstance(attributes, dict):
        return {}, "invalid"
    values = {}
    for label, value in attributes.items():
        match = re.fullmatch(r"AMS (\d+) Tray (\d+)", label)
        if not match and not label.lower().startswith("external spool"):
            continue
        try:
            grams = float(value)
            if isinstance(value, bool) or not math.isfinite(grams) or grams < 0:
                raise ValueError()
        except (TypeError, ValueError, OverflowError):
            return {}, "invalid"
        if grams == 0:
            continue
        # This bot maps only the four trays of its first AMS. Never merge others.
        if not match or int(match[1]) != 1 or not 1 <= int(match[2]) <= 4:
            return {}, "unsupported"
        values[int(match[2]) - 1] = grams
    if values:
        if attributes.get("unit_of_measurement") != "g":
            return {}, "invalid"
        if start_time:
            try:
                # Repeating the same print can report identical values. HA then
                # refreshes last_reported without changing last_updated.
                reported = entity.get("last_reported") or entity["last_updated"]
                updated = datetime.fromisoformat(reported.replace("Z", "+00:00"))
                # Allow a small lead: HA can receive the new job before this bot.
                if updated.timestamp() < start_time.timestamp() - 60:
                    return {}, "stale"
            except (KeyError, ValueError, TypeError, AttributeError):
                return {}, "stale"
    return values, None


def _ha_slot_weights():
    if not HA_AVAILABLE:
        return {}, "unavailable"
    entity = _ha_weight_entity()
    if not entity:
        return {}, "unavailable"
    try:
        response = requests.get(f"{HA_API}/states/{entity}", headers=_ha_headers(), timeout=5)
        if response.status_code == 200:
            return _parse_ha_slot_weights(response.json(), _state.get("start_time"))
    except Exception as error:
        log.warning("HA per-slot print weight unavailable (%s)", type(error).__name__)
    return {}, "unavailable"


def ha_snapshot():
    """Returns (bytes_or_None, error_str_or_None)."""
    if not HA_AVAILABLE:
        return None, t("ha_no_api")
    cam = _ha_camera_entity()
    if not cam:
        return None, t("cam_no_entity")
    try:
        r = requests.get(f"{HA_API}/camera_proxy/{cam}", headers=_ha_headers(), timeout=15)
        if r.status_code == 200:
            return r.content, None
        return None, t("cam_error", error=f"HTTP {r.status_code}")
    except Exception as e:
        return None, t("cam_error", error=str(e))


def ha_light_state():
    """Returns (state_str, entity_id)."""
    eid = _ha_light_entity()
    if not eid or not HA_AVAILABLE:
        return None, None
    try:
        r = requests.get(f"{HA_API}/states/{eid}", headers=_ha_headers(), timeout=5)
        if r.status_code == 200:
            return r.json().get("state"), eid
    except Exception:
        pass
    return None, eid


def ha_light_set(entity_id: str, state: str):
    """Returns error string or None on success."""
    service = "turn_on" if state == "on" else "turn_off"
    try:
        r = requests.post(
            f"{HA_API}/services/light/{service}",
            headers=_ha_headers(),
            json={"entity_id": entity_id},
            timeout=10,
        )
        return None if r.status_code in (200, 201) else f"HTTP {r.status_code}"
    except Exception as e:
        return str(e)


# ── Smart Remaining Time ──────────────────────────────────────────────────────
def smart_remaining() -> int:
    """Returns best estimate of remaining minutes."""
    # Priority 1: HA remaining_time sensor
    if HA_AVAILABLE:
        we = _ha_weight_entity()
        if we and "_print_weight" in we:
            prefix = we.replace("_print_weight", "")
            raw = _ha_sensor(f"{prefix}_remaining_time")
            if raw and str(raw).isdigit():
                return int(raw)

    # Priority 2: MQTT reported value
    return max(0, _state.get("mc_remaining_time", 0))


# ── State ─────────────────────────────────────────────────────────────────────
_state = {
    "printing":           False,
    "gcode_state":        "",
    "filename":           "",
    "start_time":         None,
    "mc_percent":         0,
    "mc_remaining_time":  0,
    "layer_num":          0,
    "total_layer_num":    0,
    "last_milestone":     0,
    "last_layer_notice":  0,
    "print_weight":       0.0,
    "tray_now":           255,
    "spool_start_weight": None,
    "filament_used":      None,
    "_raw_print":         {},
}
_ams_state     = {}       # slot_id (str "0"–"3") -> {type, color, brand, remain}
_alerted_slots = set()
_initial_ams_sync_done = False
_lock          = threading.Lock()
_mqtt_client   = None
_status_event  = threading.Event()


def _restore_state():
    saved = _load_json(STATE_FILE, {})
    if not saved:
        return
    for key in ("printing", "gcode_state", "filename", "mc_percent",
                "mc_remaining_time", "last_milestone", "last_layer_notice", "print_weight",
                "tray_now", "spool_start_weight", "filament_used"):
        if key in saved:
            _state[key] = saved[key]
    if saved.get("start_time"):
        try:
            _state["start_time"] = datetime.fromisoformat(saved["start_time"])
        except Exception:
            pass
    log.info(f"Restored state: printing={_state['printing']} gcode={_state['gcode_state']} pct={_state['mc_percent']}")


def _persist_state():
    _save_json(STATE_FILE, {
        "printing":           _state["printing"],
        "gcode_state":        _state["gcode_state"],
        "filename":           _state["filename"],
        "mc_percent":         _state["mc_percent"],
        "mc_remaining_time":  _state["mc_remaining_time"],
        "last_milestone":     _state["last_milestone"],
        "last_layer_notice":  _state.get("last_layer_notice", 0),
        "print_weight":       _state["print_weight"],
        "tray_now":           _state["tray_now"],
        "spool_start_weight": _state["spool_start_weight"],
        "filament_used":      _state["filament_used"],
        "start_time":         _state["start_time"].isoformat() if _state["start_time"] else None,
    })


# ── Telegram Helpers ──────────────────────────────────────────────────────────
def tg_send(text: str, reply_markup=None):
    try:
        bot.send_message(TELEGRAM_CHAT_ID, text, reply_markup=reply_markup)
    except Exception as e:
        log.error(f"Telegram send failed: {e}")


def tg_photo(text: str):
    """Send message with HA camera snapshot, falling back to plain text."""
    if HA_AVAILABLE:
        try:
            img, _ = ha_snapshot()
            if img:
                bot.send_photo(TELEGRAM_CHAT_ID, img, caption=text)
                return
        except Exception as e:
            log.warning(f"Photo send failed, falling back to text: {e}")
    tg_send(text)


def _send_octo_notification(event):
    """Called by the durable notification worker; let it retry delivery failures."""
    if "text" in event:
        bot.send_message(TELEGRAM_CHAT_ID, event["text"], parse_mode=None, timeout=15)
        return
    bed_temperature = None
    if event.get("EventType") == 15:
        with _lock:
            reading = _state.get("_bed_temperature")
        if reading and 0 <= time.monotonic() - reading[1] <= 180:
            bed_temperature = reading[0]
    text = notification_text(event, LANGUAGE, bed_temperature)
    keyboard = None
    if event.get("QuickViewUrl"):
        keyboard = telebot.types.InlineKeyboardMarkup()
        keyboard.add(telebot.types.InlineKeyboardButton(t("octo_view"), url=event["QuickViewUrl"]))
    if event.get("SnapshotUrl"):
        try:
            # The event's snapshot is independent of /cam and HA availability.
            bot.send_photo(TELEGRAM_CHAT_ID, event["SnapshotUrl"], caption=text,
                           reply_markup=keyboard, parse_mode=None, timeout=15)
            return
        except Exception as error:
            log.warning("OctoEverywhere alert photo unavailable (%s); sending text", type(error).__name__)
    bot.send_message(TELEGRAM_CHAT_ID, text, reply_markup=keyboard, parse_mode=None, timeout=15)


def _notify_pause(text):
    if _octo_notifications:
        try:
            if _octo_notifications.enqueue_pause(text, _pause_reason.code, _state.get("filename", "")):
                return
        except Exception as error:
            log.warning("Pause notification queue unavailable (%s)", type(error).__name__)
    tg_send(text)


def chat_ok(message) -> bool:
    return str(message.chat.id) == TELEGRAM_CHAT_ID


# ── Spoolman ──────────────────────────────────────────────────────────────────
def _spoolman_get(path: str, timeout=5):
    if not SPOOLMAN_URL:
        return None
    try:
        r = requests.get(f"{SPOOLMAN_URL}{path}", timeout=timeout)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        log.error(f"Spoolman GET {path}: {e}")
    return None


def _spoolman_put(path: str, data: dict, timeout=10):
    if not SPOOLMAN_URL:
        return False
    try:
        r = requests.put(f"{SPOOLMAN_URL}{path}", json=data, timeout=timeout)
        return r.status_code in (200, 201)
    except Exception as e:
        log.error(f"Spoolman PUT {path}: {e}")
    return False


def _spoolman_post(path: str, data: dict, timeout=10):
    if not SPOOLMAN_URL:
        return None
    try:
        r = requests.post(f"{SPOOLMAN_URL}{path}", json=data, timeout=timeout)
        if r.status_code in (200, 201):
            return r.json()
    except Exception as e:
        log.error(f"Spoolman POST {path}: {e}")
    return None


def _spoolman_patch(path: str, data: dict, timeout=10):
    if not SPOOLMAN_URL:
        return False
    try:
        r = requests.patch(f"{SPOOLMAN_URL}{path}", json=data, timeout=timeout)
        return r.status_code in (200, 204)
    except Exception as e:
        log.error(f"Spoolman PATCH {path}: {e}")
    return False


def _check_low_stock(spool_id):
    data = _spoolman_get(f"/api/v1/spool/{spool_id}")
    if not data:
        return
    rem = data.get("remaining_weight")
    if rem is None:
        rem = 9999
    if rem < LOW_STOCK_THRESH:
        fil   = data.get("filament", {})
        label = f"{fil.get('vendor', {}).get('name', '')} {fil.get('material', '')}".strip()
        tg_send(t("low_stock", sid=spool_id, label=label, grams=f"{float(rem):.1f}"))


def _capture_spool_start(tray: int):
    mapping  = load_mapping()
    spool_id = mapping.get(str(tray))
    if spool_id:
        data = _spoolman_get(f"/api/v1/spool/{spool_id}")
        if data:
            _state["spool_start_weight"] = data.get("remaining_weight")


def _spool_deduct(tray: int, weight_g: float = None, length_mm: float = None) -> str:
    if not SPOOLMAN_URL:
        return t("spoolman_no_url")
    if type(tray) is not int or not 0 <= tray <= 3:
        return t("spoolman_no_slot")
    mapping  = load_mapping()
    spool_id = mapping.get(str(tray))
    if not spool_id:
        return t("spoolman_no_mapping", slot=tray + 1)
        
    payload = {}
    val_str = ""
    if length_mm is not None and length_mm > 0:
        payload = {"use_length": length_mm}
        val_str = f"{length_mm:.1f}mm"
    elif weight_g is not None and weight_g > 0:
        payload = {"use_weight": weight_g}
        val_str = f"{weight_g:.1f}g"
    else:
        return ""

    ok = _spoolman_put(f"/api/v1/spool/{spool_id}/use", payload)
    if ok:
        log.info(f"Deducted {val_str} from Spoolman spool {spool_id}")
        return t("spoolman_deduct_ok", amount=val_str, sid=spool_id)
    else:
        log.error(f"Failed to deduct from Spoolman spool {spool_id}")
        return t("spoolman_deduct_fail", sid=spool_id)


# ── Print History ─────────────────────────────────────────────────────────────
def _add_history(entry: dict):
    history = _load_json(PRINT_HISTORY_FILE, [])
    history.append(entry)
    _save_json(PRINT_HISTORY_FILE, history[-100:])


# ── MQTT Publisher ────────────────────────────────────────────────────────────
def _mqtt_publish(payload: dict) -> bool:
    global _mqtt_client
    if not _mqtt_client:
        return False
    topic = f"device/{PRINTER_SERIAL}/request"
    try:
        _mqtt_client.publish(topic, json.dumps(payload))
        return True
    except Exception as e:
        log.error(f"MQTT publish failed: {e}")
        return False


def request_pushall():
    """Ask printer to push its full current state."""
    _mqtt_publish({"pushing": {"sequence_id": "0", "command": "pushall"}})
    log.info("Sent pushall request")


_command_guard = CommandGuard()


def printer_cmd(cmd: dict) -> bool:
    sent = _mqtt_publish({"print": {"sequence_id": "0", **cmd}})
    if sent and cmd.get("command"):
        _command_guard.sent_command(cmd["command"])
    return sent


def _rejected_text(command):
    names = {"pause": ("pause", "עצירה"), "resume": ("resume", "המשך"), "stop": ("cancel", "ביטול")}
    en, he = names.get(command, (command, command))
    if LANGUAGE == "he":
        return (f"⛔ המדפסת דחתה את פקודת ה{he} מהבוט (MQTT command verification failed, "
                "HMS 0500-0500-0001-0007). במצב ענן המדפסת מקבלת פקודות רק מאפליקציות של Bambu: "
                "השתמש ב-Bambu Handy. כדי לאפשר שליטה מהבוט צריך LAN Only + Developer Mode.")
    return (f"⛔ The printer rejected the bot's {en} command (MQTT command verification failed, "
            "HMS 0500-0500-0001-0007). In cloud mode it only accepts commands from Bambu apps: "
            "use Bambu Handy. Bot control needs LAN Only + Developer Mode.")


def _control_warning():
    """Said before sending, when the printer already refused bot commands."""
    if not _command_guard.blocked:
        return ""
    return ("\n⚠️ המדפסת דחתה קודם פקודות מהבוט; אם זה ייכשל שוב, השתמש ב-Bambu Handy." if LANGUAGE == "he"
            else "\n⚠️ The printer refused bot commands earlier; if this fails again, use Bambu Handy.")


def _gadget_printer_state():
    # Called with _lock held by the pause callback as well as by the worker.
    start = _state.get("start_time")
    reported = _state.get("_last_print_report")
    fresh = bool(_mqtt_client and _mqtt_client.is_connected()
                 and _state.get("_live_gcode") and reported is not None
                 and 0 <= time.monotonic() - reported <= 30)
    return {"job": f"{start.isoformat()}|{_state.get('filename', '')}" if start else None,
            "started": start.timestamp() if start else 0,
            "filename": _state.get("filename", ""), "state": _state.get("gcode_state"),
            "fresh": fresh}


def _gadget_snapshot():
    with _lock:
        return _gadget_printer_state()


def _gadget_pause(job):
    with _lock:
        current = _gadget_printer_state()
        if not current["fresh"] or current["job"] != job or current["state"] != "RUNNING":
            return False
        if _command_guard.blocked or not PRINTER_CONTROL:
            # Without control the printer rejects it; retrying would only flash
            # errors on its screen. The alert asks the user to pause in Handy.
            return "blocked"
        result = _mqtt_client.publish(f"device/{PRINTER_SERIAL}/request", json.dumps(
            {"print": {"sequence_id": "0", "command": "pause"}}))
        if result.rc == 0:
            _command_guard.sent_command("pause")
        return result.rc == 0  # Broker enqueue success only, not printer confirmation.


def _send_gadget_urgent(record):
    keyboard = telebot.types.InlineKeyboardMarkup()
    keyboard.add(telebot.types.InlineKeyboardButton(
        "✅ ראיתי — השתק תזכורות" if LANGUAGE == "he" else "✅ Acknowledge — silence reminders",
        callback_data=f"gadget_ack_{record['id']}"))
    if record["event"].get("QuickViewUrl"):
        keyboard.add(telebot.types.InlineKeyboardButton(
            t("octo_view"), url=record["event"]["QuickViewUrl"]))
    bot.send_message(TELEGRAM_CHAT_ID, urgent_text(record, LANGUAGE),
                     reply_markup=keyboard, parse_mode=None, disable_notification=False, timeout=15)


@bot.callback_query_handler(func=lambda call: call.data.startswith("gadget_ack_"))
def cb_gadget_ack(call):
    if not call.message or not chat_ok(call.message):
        return
    try:
        ok = _gadget_guard and _gadget_guard.acknowledge(call.data.removeprefix("gadget_ack_"))
    except OSError:
        ok = False
    if ok:
        text = ("התזכורות הושתקו. ההדפסה לא חודשה." if LANGUAGE == "he"
                else "Reminders silenced. Printing was not resumed.")
    else:
        text = ("האישור לא נשמר. נסה שוב." if LANGUAGE == "he"
                else "Acknowledgment was not saved. Please retry.")
    bot.answer_callback_query(call.id, text=text, show_alert=True)


# ── Print State Machine Handlers ──────────────────────────────────────────────
def _on_print_start(mc_percent, mc_remaining, filename, weight):
    _state["printing"]       = True
    _state["last_milestone"] = 0
    # When first seen mid-print, do not replay already completed layers.
    _state["last_layer_notice"] = max(
        (m for m in (1, 3) if _state.get("layer_num", 0) > m), default=0)

    # Backdate start_time if we're mid-print on fresh connect
    if 1 < mc_percent < 100 and mc_remaining > 0:
        try:
            total_est = mc_remaining / (1 - mc_percent / 100.0)
            elapsed   = total_est * (mc_percent / 100.0)
            _state["start_time"] = datetime.now() - timedelta(minutes=elapsed)
        except Exception:
            _state["start_time"] = datetime.now()
    else:
        _state["start_time"] = datetime.now()

    _capture_spool_start(_state.get("tray_now", 255))
    
    if weight <= 0:
        if HA_AVAILABLE:
            for _ in range(5):
                we = _ha_weight_entity()
                if we:
                    val = _ha_sensor(we)
                    if val and str(val).lower() not in ("0.0g", "0g", "unknown", "unavailable", "0.0", "0", "none"):
                        try:
                            weight = float(str(val).replace("g", "").strip())
                            break
                        except Exception:
                            pass
                time.sleep(1)
    if weight <= 0 and _state.get("print_weight", 0) > 0:
        weight = _state["print_weight"]
    if weight > 0:
        _state["print_weight"] = weight

    log.info(f"Print started: {filename}")
    tg_photo(t("print_start", filename=filename or "–"))
    _persist_state()


def _on_reconnect_recovery(mc_percent, mc_remaining):
    """Silently recover printing=True after bot restart mid-print."""
    _state["printing"] = True
    log.info(f"Mid-print reconnect recovery at {mc_percent}%")
    _state["last_layer_notice"] = max(
        (m for m in (1, 3) if _state.get("layer_num", 0) > m), default=0)

    if not _state["start_time"] and mc_percent and mc_remaining:
        try:
            total_est = mc_remaining / (1 - mc_percent / 100.0)
            elapsed   = total_est * (mc_percent / 100.0)
            _state["start_time"] = datetime.now() - timedelta(minutes=elapsed)
        except Exception:
            _state["start_time"] = datetime.now()

    # Mark all already-passed milestones so we don't re-fire them
    for m in (25, 50, 75):
        if mc_percent >= m:
            _state["last_milestone"] = m
    _persist_state()


def _notify_early_layers():
    """Entering layer 2/4 confirms layer 1/3 completed; keep notices durable."""
    layer = _state.get("layer_num", 0)
    if type(layer) is not int:
        return
    completed = max((m for m in (1, 3) if layer > m), default=0)
    if completed <= _state.get("last_layer_notice", 0):
        return
    # If reports skipped both thresholds, send one current status, not two.
    _state["last_layer_notice"] = completed
    weight = _state.get("print_weight", 0)
    if HA_AVAILABLE:
        entity = _ha_weight_entity()
        raw = _ha_sensor(entity) if entity else None
        try:
            value = float(str(raw).replace("g", "").strip())
            if math.isfinite(value) and value > 0:
                weight = value
                _state["print_weight"] = value
        except (TypeError, ValueError):
            pass
    rem = smart_remaining()
    tg_photo(t("early_layer", completed=completed, filename=_state.get("filename") or "–",
               weight=f"{weight:.1f}g" if weight > 0 else "–",
               pct=_state.get("mc_percent", 0), layer=layer,
               total_layers=_state.get("total_layer_num", 0),
               remaining=fmt_mins(rem), finish=finish_time(rem)))
    _persist_state()


def _on_print_finish(filename, weight):
    _state["printing"] = False
    if weight <= 0:
        weight = _state.get("print_weight", 0.0)
    
    if weight <= 0:
        if HA_AVAILABLE:
            we = _ha_weight_entity()
            if we:
                val = _ha_sensor(we)
                if val:
                    try:
                        weight = float(str(val).replace("g", "").strip())
                    except Exception:
                        pass
    dur  = ""
    if _state["start_time"]:
        dur = fmt_duration((datetime.now() - _state["start_time"]).total_seconds())
    active_tray  = _state.get("tray_now", 255)
    
    # ── Deduct from Spoolman ─────────────────────────────────────────────────
    filament_used = _state.get("filament_used")
    spool_status = ""
    spools_used = []
    mapping = load_mapping()

    if filament_used:
        if isinstance(filament_used, list):
            for i, length_m in enumerate(filament_used):
                try:
                    lm = float(length_m)
                    if lm > 0:
                        msg = _spool_deduct(tray=i, length_mm=lm * 1000)
                        val_str = f"{lm * 1000:.1f}mm"
                        spools_used.append({"slot": i, "spool_id": mapping.get(str(i)), "amount": val_str})
                        if msg:
                            spool_status += f"\n\n{msg}"
                except (ValueError, TypeError):
                    pass
        else:
            try:
                lm = float(filament_used)
                if lm > 0:
                    msg = _spool_deduct(tray=active_tray, length_mm=lm * 1000)
                    val_str = f"{lm * 1000:.1f}mm"
                    spools_used.append({"slot": active_tray, "spool_id": mapping.get(str(active_tray)), "amount": val_str})
                    if msg:
                        spool_status += f"\n\n{msg}"
            except (ValueError, TypeError):
                pass

    if not spools_used:
        slot_weights, weight_error = _ha_slot_weights()
        if slot_weights:
            weight = round(sum(slot_weights.values()), 2)
            for tray, grams in sorted(slot_weights.items()):
                msg = _spool_deduct(tray=tray, weight_g=grams)
                spools_used.append({"slot": tray, "spool_id": mapping.get(str(tray)),
                                    "amount": f"{grams:.2f}g", "source": "ha_print_weight"})
                spool_status += f"\n\n{msg}"
        elif weight_error in ("invalid", "unsupported", "stale"):
            # Partial/stale breakdowns must not charge the total to the last tray.
            spool_status += "\n\n" + t("spoolman_bad_breakdown")

    if not spools_used and not spool_status:
        # Use total weight only when no positive filament lengths were reported.
        # Missing mappings or failed requests must not charge another spool or
        # repeat a deduction that may already have reached Spoolman.
        if weight > 0 and active_tray != 255:
            msg = _spool_deduct(tray=active_tray, weight_g=weight)
            val_str = f"{weight:.1f}g"
            spools_used.append({"slot": active_tray, "spool_id": mapping.get(str(active_tray)), "amount": val_str})
            if msg:
                spool_status += f"\n\n{msg}"
        else:
            spool_status += "\n\n" + t("spoolman_no_weight" if weight <= 0 else "spoolman_no_slot")

    w_str = f"{weight:.1f}g" if weight > 0 else "–"
    log.info(f"Print finished: {filename} in {dur}")
    
    msg = t("print_done", filename=filename or "–", weight=w_str, duration=dur)
    if spool_status:
        msg += spool_status
        
    tg_photo(msg)

    _state["print_weight"] = 0  # Reset for next print
    _state["filament_used"] = None
    
    _add_history({
        "date":        datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M"),
        "filename":    filename or "Unknown",
        "duration":    dur or "–",
        "grams":       weight,
        "slot":        active_tray,
        "spools_used": spools_used,
    })

    if spools_used:
        for su in spools_used:
            if su.get("spool_id"):
                threading.Thread(target=_check_low_stock, args=(su["spool_id"],), daemon=True).start()
    elif active_tray != 255:
        mapping  = load_mapping()
        spool_id = mapping.get(str(active_tray))
        if spool_id:
            threading.Thread(target=_check_low_stock, args=(spool_id,), daemon=True).start()

    _persist_state()


# ── MQTT Callbacks ────────────────────────────────────────────────────────────
_RC_CODES = {
    1: "Incorrect protocol version",
    2: "Invalid client identifier",
    3: "Server unavailable",
    4: "Bad username or password — check your printer Access Code",
    5: "Not authorised — check printer Access Code (Access Code on printer screen)",
}


def on_connect(client, userdata, flags, rc):
    global _mqtt_client
    userdata["rc"] = rc
    mode = userdata["mode"]
    if rc == 0:
        _state["_live_gcode"] = False
        _mqtt_client = client
        topic = f"device/{PRINTER_SERIAL}/report"
        client.subscribe(topic)
        log.info("MQTT connected ✓ subscribed to printer reports")
        tg_send(t("connected", version=VERSION, mode=mode))
        # Request full state dump 2s after connect (gives printer time to respond)
        threading.Timer(2.0, request_pushall).start()
    else:
        reason = _RC_CODES.get(rc, f"Unknown error (rc={rc})")
        if mode == "Cloud" and rc in (4, 5):
            reason = "Cloud authentication rejected — check your Bambu account credentials"
        reason = f"{mode}: {reason}"
        log.error(f"MQTT connect failed: {reason}")
        tg_send(t("mqtt_failed", reason=reason))
        client.disconnect()


def on_disconnect(client, userdata, rc):
    _state["_live_gcode"] = False
    if rc != 0:
        log.warning(f"MQTT disconnected unexpectedly (rc={rc}), will auto-reconnect…")


def on_message(client, userdata, msg):
    try:
        payload = json.loads(msg.payload.decode())
    except Exception:
        return

    _diagnostics.ingest(payload)
    if not isinstance(payload, dict):
        return
    print_data = payload.get("print", {})
    if not print_data:
        return

    for command in _command_guard.observe(print_data):
        log.warning("Printer rejected the %s command (MQTT verification)", command)
        tg_send(_rejected_text(command))

    with _lock:
        _status_event.set()
        _state["_last_print_report"] = time.monotonic()
        if "gcode_state" in print_data:
            _state["_live_gcode"] = True
            _state["_last_gcode_report"] = time.monotonic()
        _state["_raw_print"] = print_data
        # MQTT reports are incremental; unrelated messages must not refresh the
        # age of a temperature sample. This transient reading is not restored.
        if "bed_temper" in print_data:
            value = print_data["bed_temper"]
            _state["_bed_temperature"] = (
                (value, time.monotonic())
                if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 150
                else None
            )

        # ── Extract fields, falling back to current state ──────────────────
        gcode_state  = print_data.get("gcode_state",         _state["gcode_state"])
        mc_percent   = print_data.get("mc_percent",          _state["mc_percent"])
        mc_remaining = print_data.get("mc_remaining_time",   _state["mc_remaining_time"])
        layer_num    = print_data.get("layer_num",           _state.get("layer_num", 0))
        total_layers = print_data.get("total_layer_num",     _state.get("total_layer_num", 0))
        filename     = print_data.get("subtask_name",        _state["filename"]) or _state["filename"]

        # AMS active tray
        ams_block = print_data.get("ams", {})
        if "tray_now" in ams_block:
            try:
                _state["tray_now"] = int(ams_block["tray_now"])
            except Exception:
                pass

        # Filament weight — try all known grams fields
        new_weight = _state["print_weight"]
        for field in ("subtask_weight", "print_weight", "total_weight", "weight"):
            val = print_data.get(field)
            if val is not None:
                try:
                    w = float(str(val).lower().replace("g", "").strip())
                    if w > 0:
                        new_weight = round(w, 1)
                        break
                except Exception:
                    pass

        prev_state   = _state["gcode_state"]
        was_printing = _state["printing"]
        if gcode_state != prev_state:
            _command_guard.state_changed(gcode_state)
        _pause_reason.update(print_data, gcode_state, prev_state)

        if "filament_used" in print_data:
            _state["filament_used"] = print_data["filament_used"]

        _state.update({
            "gcode_state":       gcode_state,
            "mc_percent":        mc_percent,
            "mc_remaining_time": mc_remaining,
            "layer_num":         layer_num,
            "total_layer_num":   total_layers,
        })
        if new_weight > 0:
            _state["print_weight"] = new_weight
        if filename:
            _state["filename"] = filename

        # ── State Machine ──────────────────────────────────────────────────

        if gcode_state == "RUNNING" and prev_state in ("PREPARE", "IDLE", "FINISH", "FAILED", ""):
            # Fresh print start
            if "layer_num" not in print_data:
                _state["layer_num"] = 0  # Do not inherit the previous job's last layer.
            _on_print_start(mc_percent, mc_remaining, filename, new_weight)
            _auto_light(True)

        elif gcode_state == "RUNNING" and not was_printing:
            # Bot restarted while printer was already printing — recover silently
            _on_reconnect_recovery(mc_percent, mc_remaining)
            _auto_light(True)

        elif gcode_state == "RUNNING" and was_printing:
            # Progress milestones: 25%, 50%, 75%
            for milestone in (25, 50, 75):
                if mc_percent >= milestone > _state["last_milestone"]:
                    _state["last_milestone"] = milestone
                    rem = smart_remaining()
                    tg_photo(t("progress", pct=milestone, layer=_state.get("layer_num", 0), total_layers=_state.get("total_layer_num", 0),
                               remaining=fmt_mins(rem), finish=finish_time(rem)))
                    break

        elif gcode_state == "FINISH" and was_printing:
            _on_print_finish(filename, new_weight)

        elif gcode_state == "FAILED" and was_printing:
            _state["printing"] = False
            log.info(f"Print failed: {filename}")
            tg_photo(t("print_failed", filename=filename or "–"))
            _persist_state()

        elif gcode_state == "PAUSE" and was_printing and prev_state == "RUNNING":
            _notify_pause(t("print_paused", filename=filename or "–", pct=mc_percent, layer=_state.get("layer_num", 0), total_layers=_state.get("total_layer_num", 0), reason=_pause_reason.describe(LANGUAGE, _state.get("tray_now"))))
            _pause_reason.announced = _pause_reason.code

        elif gcode_state == "RUNNING" and prev_state == "PAUSE":
            tg_send(t("print_resumed", filename=filename or "–"))

        if gcode_state in ("FINISH", "FAILED", "IDLE") and _state.get("auto_light"):
            _auto_light(False)

        if gcode_state == "PAUSE" and prev_state == "PAUSE" and _pause_reason.code and _pause_reason.announced is not None and _pause_reason.announced != _pause_reason.code:
            _notify_pause("⏸️ 🔎 " + _pause_reason.describe(LANGUAGE, _state.get("tray_now")))
            _pause_reason.announced = _pause_reason.code

        if gcode_state == "RUNNING" and "layer_num" in print_data:
            _notify_early_layers()

        # ── AMS slot data ──────────────────────────────────────────────────
        ams_data = ams_block.get("ams", [])
        if ams_data:
            global _initial_ams_sync_done
            for ams_unit in ams_data:
                for tray_info in ams_unit.get("tray", []):
                    sid = tray_info.get("id")
                    if sid is None:
                        continue
                    old_state = _ams_state.get(str(sid), {})
                    old_remain = old_state.get("remain", -1)

                    remain_pct = tray_info.get("remain", old_remain)
                    tray_type = tray_info.get("tray_type", old_state.get("type", "Unknown"))
                    tray_color = tray_info.get("tray_color", old_state.get("color", "FFFFFF"))
                    tray_brand = tray_info.get("tray_sub_brands", old_state.get("brand", ""))

                    _ams_state[str(sid)] = {
                        "type":   tray_type,
                        "color":  tray_color,
                        "brand":  tray_brand,
                        "remain": remain_pct,
                    }
                    
                    # Detect Spool Insertion
                    if _initial_ams_sync_done and old_remain < 0 and remain_pct >= 0:
                        msg = t("spool_loaded", slot=int(sid) + 1, brand=tray_brand or "Generic", type=tray_type)
                        kb = telebot.types.InlineKeyboardMarkup()
                        kb.row(
                            # Mapping callbacks use display slots (1–4); creation uses tray IDs (0–3).
                            telebot.types.InlineKeyboardButton("🔗 Map to Spoolman", callback_data=f"map_{int(sid) + 1}"),
                            telebot.types.InlineKeyboardButton("➕ Create New Spool", callback_data=f"create_spool_{sid}")
                        )
                        tg_send(msg, reply_markup=kb)

                    # Low filament alert (native, no Spoolman mapping)
                    mapping = load_mapping()
                    if str(sid) not in mapping and 0 <= remain_pct < 10:
                        if sid not in _alerted_slots:
                            tg_send(t("low_filament", slot=int(sid) + 1, grams=remain_pct * 10))
                            _alerted_slots.add(sid)
                    elif sid in _alerted_slots and remain_pct >= 10:
                        _alerted_slots.discard(sid)

            _initial_ams_sync_done = True


# ── Bot Commands ──────────────────────────────────────────────────────────────

_pending_maps = {}
_mapping_lock = threading.RLock()


def _mapping_key(message, user_id=None):
    return (str(message.chat.id), message.from_user.id if user_id is None else user_id)


def _clear_mapping(message, user_id=None):
    with _mapping_lock:
        pending = _pending_maps.pop(_mapping_key(message, user_id), None)
    if pending:
        try:
            bot.edit_message_reply_markup(message.chat.id, pending["prompt_id"], reply_markup=None)
        except Exception:
            pass


# A1/P1 printers send incremental reports: gcode_state is repeated only when it
# changes or on a full "pushall" report. Ask for one when ours has aged out.
GCODE_FRESH_SECONDS = 60
GCODE_REFRESH_TIMEOUT = 8
_MAPPING_SAFE_STATES = ("IDLE", "FINISH", "FAILED")


def _printer_link_up():
    client = _mqtt_client
    return bool(client and client.is_connected() and _state.get("_live_gcode"))


def _gcode_age():
    return time.monotonic() - _state.get("_last_gcode_report", -float("inf"))


def _refresh_printer_state():
    """Wait briefly for a current gcode_state. Never call while holding _lock."""
    if not _printer_link_up() or 0 <= _gcode_age() <= GCODE_FRESH_SECONDS:
        return
    requested = time.monotonic()
    request_pushall()
    while time.monotonic() - requested < GCODE_REFRESH_TIMEOUT:
        if _state.get("_last_gcode_report", -float("inf")) >= requested:
            return
        time.sleep(0.1)


def _printer_allows_mapping():
    return (_printer_link_up() and _state.get("gcode_state") in _MAPPING_SAFE_STATES
            and 0 <= _gcode_age() <= GCODE_FRESH_SECONDS)


def _mapping_block_reason():
    """Early check, used before creating inventory that is meant for a slot."""
    _refresh_printer_state()
    with _lock:
        return None if _printer_allows_mapping() else t("map_locked")


def _save_spool_mapping(slot, spool_id):
    """The only writer of slot assignments (spool_id 0 unassigns)."""
    if type(slot) is not int or type(spool_id) is not int or not 1 <= slot <= 4 or spool_id < 0:
        return t("spoolman_usage")
    if spool_id:
        spools = _spoolman_get("/api/v1/spool")
        if not isinstance(spools, list):
            return t("map_unreachable")
        spool = next((s for s in spools if isinstance(s, dict) and s.get("id") == spool_id), None)
        if not spool or spool.get("archived") or (spool.get("remaining_weight") or 0) <= 0:
            return t("map_invalid_spool")
    _refresh_printer_state()
    # Printer reports and print-finish accounting hold _lock, including deductions.
    # Telegram text replies already hold _mapping_lock. Keep this lock order
    # (_mapping_lock, then _lock) to avoid a cross-thread deadlock.
    with _mapping_lock, _lock:
        if not _printer_allows_mapping():
            return t("map_locked")
        try:
            mapping = read_mapping(SPOOLMAN_MAPPING_FILE)
            key = str(slot - 1)
            if spool_id and any(k != key and str(v) == str(spool_id) for k, v in mapping.items()):
                return t("map_duplicate")
            if spool_id:
                mapping[key] = spool_id
            else:
                mapping.pop(key, None)
            save_mapping(mapping)
        except (OSError, ValueError):
            log.error("Could not persist spool mapping")
            return t("map_save_failed")
    if _ams_ha_sync:
        try:
            _ams_ha_sync.publish_state()
        except Exception as error:
            # The assignment is saved; the periodic refresh will republish it.
            log.warning("AMS HA publish failed (%s)", type(error).__name__)
    if spool_id:
        _remind_printer_slot(slot, spool)
    return None


def _remind_printer_slot(slot, spool):
    """Bambu apps show the printer's own slot setting, which the bot cannot
    change in cloud mode: remind in Telegram when it differs from the spool."""
    try:
        with _lock:
            tray = dict(_ams_state.get(str(slot - 1), {}))
        text = printer_slot_reminder(slot, spool, tray, LANGUAGE)
        if text:
            tg_send(text)
    except Exception as error:
        log.warning("Slot reminder failed (%s)", type(error).__name__)


def _assigned_message(slot, spool_id):
    if spool_id:
        return t("spoolman_mapped", sid=spool_id, slot=slot)
    return t("spoolman_unmapped", slot=slot)


def _mapping_accepts_text(message):
    if not chat_ok(message):
        return False
    with _mapping_lock:
        if _mapping_key(message) not in _pending_maps:
            return False
        text = (message.text or "").strip()
        command = text.split()[0].split("@")[0].lower() if text else ""
        if command.startswith("/") and command != "/cancel":
            # Listing inventory is useful mid-mapping. Other commands leave the
            # flow and still reach their normal handlers (including /addspool).
            if command not in ("/spools", "/inventory"):
                _clear_mapping(message)
            return False
        return True


@bot.message_handler(func=_mapping_accepts_text, content_types=["text"])
def process_mapping_reply(message):
    if not chat_ok(message):
        return
    with _mapping_lock:
        pending = _pending_maps.get(_mapping_key(message))
        if not pending:
            return
        text = (message.text or "").strip()
        if text.split("@")[0].lower() == "/cancel":
            _clear_mapping(message)
            bot.reply_to(message, t("map_cancelled"))
            return
        if time.monotonic() - pending["updated"] > 900:
            _clear_mapping(message)
            bot.reply_to(message, t("map_expired"))
            return
        value = text.removeprefix("#").strip()
        if not value.isascii() or not value.isdecimal() or len(value) > 10 or int(value) <= 0:
            bot.reply_to(message, t("invalid_number"))
            return
        spool_id = int(value)
        error = _save_spool_mapping(pending["slot"], spool_id)
        if error:
            bot.reply_to(message, error)
            return
        _clear_mapping(message)
        bot.reply_to(message, t("spoolman_mapped", sid=spool_id, slot=pending["slot"]))


_spool_wizard = SpoolWizard(bot, telebot.types, TELEGRAM_CHAT_ID, LANGUAGE,
                            bool(SPOOLMAN_URL), _spoolman_post)
_spool_wizard.register()


def _clear_menu_inputs(message):
    _clear_mapping(message)
    with _spool_wizard.lock:
        _spool_wizard.sessions.pop(_mapping_key(message), None)
    bot.clear_step_handler_by_chat_id(message.chat.id)


def _show_menu(message, page="main", edit=False):
    with _lock:
        gcode = _state.get("gcode_state", "")
    title, keyboard = menu_view(telebot.types, LANGUAGE, page, gcode, control=PRINTER_CONTROL)
    if edit:
        try:
            bot.edit_message_text(title, message.chat.id, message.message_id,
                                  reply_markup=keyboard, parse_mode=None)
            return
        except Exception as error:
            if "message is not modified" in str(error).lower():
                return
    bot.send_message(message.chat.id, title, reply_markup=keyboard, parse_mode=None)


@bot.message_handler(commands=["start", "help", "menu"])
def cmd_help(message):
    if not chat_ok(message):
        return
    _clear_menu_inputs(message)
    _show_menu(message)


@bot.message_handler(commands=["commands"])
def cmd_commands(message):
    if not chat_ok(message):
        return
    text = t("help")
    if PRINTER_CONTROL:
        text += ("\n\n⚡ <b>שליטה מרחוק</b>\n/pause — עצירת הדפסה\n/resume — המשך הדפסה\n/cancel — ביטול הדפסה (עם אישור)"
                 if LANGUAGE == "he" else
                 "\n\n⚡ <b>Remote Control</b>\n/pause — Pause current print\n/resume — Resume paused print\n/cancel — Cancel print (asks confirmation)")
    bot.reply_to(message, text, parse_mode="HTML")


@bot.callback_query_handler(func=lambda call: call.data.startswith("menu:"))
def cb_menu(call):
    if not call.message or not chat_ok(call.message):
        return
    bot.answer_callback_query(call.id)
    # The original message is from the bot; flows must belong to the clicking user.
    message = copy(call.message)
    message.from_user = call.from_user
    parts = call.data.split(":")
    if len(parts) != 3:
        return
    _, kind, value = parts
    if kind == "page":
        _clear_menu_inputs(message)
        _show_menu(message, value, edit=True)
        return
    actions = {
        "status": cmd_status, "cam": cmd_cam, "ams": cmd_ams, "map": cmd_map,
        "spools": cmd_spools, "opened": cmd_opened, "addspool": _spool_wizard.start, "update": cmd_update,
        "pause": cmd_pause, "resume": cmd_resume, "cancel": cmd_cancel, "light": cmd_light,
        "history": cmd_history, "printerinfo": cmd_printerinfo, "debug": cmd_debug,
        "commands": cmd_commands, "gadgetretry": cmd_gadget_retry, "octo": cmd_octo,
    }
    if kind != "action":
        return
    if value == "gadget":
        bot.send_message(message.chat.id, _gadget_status_text(), parse_mode=None)
        return
    if value not in actions:
        return
    if value in ("map", "addspool", "update", "cancel"):
        _clear_menu_inputs(message)
    message.text = "/" + value
    actions[value](message)



GADGET_ALERT_MAX_AGE = 24 * 3600  # older webhook alerts are not shown in /status


def _auto_light_enabled():
    return bool(HA_AVAILABLE and options.get("gadget_api_enabled", False)
                and options.get("gadget_auto_light", True))


def _auto_light(turn_on):
    """Light on at print start for camera checks; off at the end only if the bot turned it on."""
    if not _auto_light_enabled():
        return
    # Called from on_message, which already holds _lock (not reentrant): only
    # the background thread below may take it.
    if not turn_on and not _state.pop("auto_light", False):
        return

    def run():
        state, eid = ha_light_state()
        if not eid:
            return
        if turn_on:
            if state == "off" and not ha_light_set(eid, "on"):
                with _lock:
                    _state["auto_light"] = True
                log.info("Chamber light turned on for Gadget camera checks")
        elif state == "on" and not ha_light_set(eid, "off"):
            log.info("Chamber light turned off after print")

    threading.Thread(target=run, daemon=True).start()


def _light_warning(light_state, gcode):
    """Camera checks in the dark are unreliable; say so in /status."""
    if not options.get("gadget_api_enabled", False) or gcode != "RUNNING" or light_state != "off":
        return ""
    return ("\n⚠️ המנורה כבויה: זיהוי הכשלים של Gadget לא אמין בחושך." if LANGUAGE == "he"
            else "\n⚠️ Light is off: Gadget failure detection is unreliable in the dark.")


def _gadget_status_text():
    if options.get("gadget_api_enabled", False):
        if _gadget_api:
            return _gadget_api.status_text()
        return ("🤖 Gadget API לא פעיל. בדוק gadget_api_key ואת לוג התוסף." if LANGUAGE == "he"
                else "🤖 Gadget API inactive. Check gadget_api_key and add-on logs.")
    if _octo_notifications:
        # Webhook alerts are history only; say plainly that nothing checks the camera.
        off = ("📷 בדיקות מצלמה חיות כבויות (gadget_api_enabled)." if LANGUAGE == "he"
               else "📷 Live camera checks are off (gadget_api_enabled).")
        return _octo_notifications.gadget_status(LANGUAGE, max_age=GADGET_ALERT_MAX_AGE) + "\n" + off
    if options.get("octoeverywhere_notifications", False):
        return ("🤖 Gadget: מקלט ההתראות אינו זמין. בדוק /octo." if LANGUAGE == "he"
                else "🤖 Gadget: notification receiver unavailable. Check /octo.")
    return ("🤖 Gadget: חיבור ההתראות לא הופעל בבוט. להגדרה: /octo." if LANGUAGE == "he"
            else "🤖 Gadget: alerts are not enabled in the bot. Set up with /octo.")


def _route_gadget_webhook(event):
    # Direct inspections own Gadget actions when enabled. Other Octo alerts
    # continue normally; webhook quotas cannot disable direct inspections.
    if options.get("gadget_api_enabled", False):
        return 200
    return _gadget_guard.receive(event) if _gadget_guard else 503


@bot.message_handler(commands=["gadgetretry"])
def cmd_gadget_retry(message):
    if not chat_ok(message):
        return
    if not _gadget_api:
        bot.reply_to(message, _gadget_status_text(), parse_mode=None)
        return
    try:
        _gadget_api.retry()
        text = ("🤖 Gadget ינסה שוב בבדיקה הבאה בזמן הדפסה. בדוק /status." if LANGUAGE == "he"
                else "🤖 Gadget will retry on the next inspection while printing. Check /status.")
    except OSError:
        text = "❌ Gadget: could not save retry state. Check add-on logs."
    bot.reply_to(message, text, parse_mode=None)


@bot.message_handler(commands=["status"])
def cmd_status(message):
    if not chat_ok(message):
        return
    try:
        # Request fresh data from printer and wait up to 3s
        _status_event.clear()
        request_pushall()
        _status_event.wait(timeout=3)

        # Light status string
        light_str = ""
        lstate = None
        if HA_AVAILABLE:
            lstate, _ = ha_light_state()
            light_str = "\n" + (t("light_on") if lstate == "on" else t("light_off"))

        with _lock:
            gcode = _state["gcode_state"]
            pct   = _state["mc_percent"]
            fn    = _state["filename"] or "Unknown"
            tray  = _state["tray_now"]

            if _state["printing"] and gcode not in ("IDLE", "FINISH", ""):
                # ── Weight ────────────────────────────────────────────────
                weight_str = "–"
                if HA_AVAILABLE:
                    we = _ha_weight_entity()
                    if we:
                        val = _ha_sensor(we)
                        if val:
                            try:
                                weight_str = f"{float(str(val).replace('g','').strip()):.1f}g"
                            except Exception:
                                pass
                if weight_str == "–" and _state["print_weight"] > 0:
                    weight_str = f"{_state['print_weight']:.1f}g"

                # ── Spool remaining ───────────────────────────────────────
                spool_rem = "–"
                if SPOOLMAN_URL and tray != 255:
                    mapping  = load_mapping()
                    spool_id = mapping.get(str(tray))
                    if spool_id:
                        data = _spoolman_get(f"/api/v1/spool/{spool_id}")
                        if data:
                            rem_w = data.get("remaining_weight")
                            if rem_w is not None:
                                spool_rem = f"{float(rem_w):.1f}g"

                rem_mins = smart_remaining()

                slot_info = t("external_spool") if tray == 255 else str(tray + 1)

                if gcode == "PAUSE":
                    res = t("status_paused", filename=fn, pct=pct, layer=_state.get("layer_num", 0), total_layers=_state.get("total_layer_num", 0), light=light_str)
                else:
                    res = t("status_printing",
                            filename=fn, pct=pct, layer=_state.get("layer_num", 0), total_layers=_state.get("total_layer_num", 0),
                            weight=weight_str, spool_rem=spool_rem, slot_info=slot_info,
                            eta=fmt_mins(rem_mins), finish=finish_time(rem_mins),
                            light=light_str)
            else:
                res = t("status_idle", light=light_str)

        res += "\n\n" + _gadget_status_text()
        res += _light_warning(lstate, gcode)

        # Send with photo if HA camera is available
        if HA_AVAILABLE:
            img, _ = ha_snapshot()
            if img:
                if len(res.encode("utf-16-le")) // 2 <= 1024:
                    bot.send_photo(message.chat.id, img, caption=res)
                else:
                    bot.send_photo(message.chat.id, img)
                    for chunk in split_messages(res):
                        bot.reply_to(message, chunk)
                return

        for chunk in split_messages(res):
            bot.reply_to(message, chunk)

    except Exception as e:
        import traceback
        bot.reply_to(message, f"❌ /status error:\n{e}\n{traceback.format_exc()[:400]}")


@bot.message_handler(commands=["ams"])
def cmd_ams(message):
    if not chat_ok(message):
        return
    with _lock:
        if not _ams_state:
            bot.reply_to(message, t("ams_no_data"))
            return

        mapping = load_mapping()
        res = t("ams_title")

        markup = slot_keyboard(telebot.types) if SPOOLMAN_URL else None

        for i in range(4):
            sid = str(i)
            slot_num = i + 1

            if sid in mapping and SPOOLMAN_URL:
                # Show Spoolman data
                data = _spoolman_get(f"/api/v1/spool/{mapping[sid]}")
                if data:
                    fil   = data.get("filament", {})
                    color_hex = filament_hex(fil)
                    emoji = color_to_emoji(color_hex)
                    cname = hex_to_color_name(color_hex)
                    color_str = f"({cname})" if cname else ""
                    brand = (fil.get("vendor") or {}).get("name", "Unknown")
                    mat   = fil.get("material", "")
                    filname = fil.get("name", "")
                    rem_w = data.get("remaining_weight")
                    grams = round(rem_w) if rem_w is not None else 0
                    e = lambda v: html.escape(str(v or ""))  # /ams is sent as HTML
                    res  += t("ams_slot_spoolman", slot=slot_num, sid=e(mapping[sid]), emoji=emoji,
                              brand=e(brand), material=e(mat), filname=e(filname),
                              color_name=e(color_str), grams=grams)
                else:
                    # Still assigned: show the number even when Spoolman is unreachable.
                    res += t("ams_slot_unknown", slot=slot_num, sid=html.escape(str(mapping[sid])))

            elif sid in _ams_state:
                # Show native MQTT data
                slot = _ams_state[sid]
                if slot.get("type") in ("Unknown", "", None) or slot.get("remain", -1) < 0:
                    res += t("ams_slot_empty", slot=slot_num)
                else:
                    color_hex = slot.get("color", "")
                    emoji = color_to_emoji(color_hex)
                    cname = hex_to_color_name(color_hex)
                    color_str = f"({cname})" if cname else ""
                    res  += t("ams_slot_native", slot=slot_num, emoji=emoji,
                              ftype=slot.get("type", ""), brand=slot.get("brand", ""), color_name=color_str,
                              grams=slot.get("remain", 0) * 10)
            else:
                res += t("ams_slot_empty", slot=slot_num)
                
    bot.reply_to(message, res, parse_mode="HTML", reply_markup=markup)

def _send_mapping_problem(message, text, unassign):
    """Unassigning must stay possible when there is nothing to choose from."""
    markup = None
    if unassign:
        markup = telebot.types.InlineKeyboardMarkup(row_width=1)
        markup.add(unassign)
    bot.send_message(message.chat.id, text, reply_markup=markup)


def _show_mapping_choices(message, slot, user_id, page=0, edit=False):
    if not SPOOLMAN_URL:
        bot.send_message(message.chat.id, t("spoolman_no_url"))
        return
    unassign = None
    if load_mapping().get(str(slot - 1)):
        unassign = telebot.types.InlineKeyboardButton(
            t("unassign_button", slot=slot), callback_data=f"setslot_{slot}_0")
    spools = _spoolman_get("/api/v1/spool")
    if spools is None:
        _send_mapping_problem(message, t("map_unreachable"), unassign)
        return
    available = sorted((s for s in spools if not s.get("archived")
                        and (s.get("remaining_weight") or 0) > 0), key=lambda s: s["id"])
    if not available:
        _send_mapping_problem(message, t("spools_empty"), unassign)
        return
    page_size = 6
    pages = (len(available) + page_size - 1) // page_size
    page = max(0, min(page, pages - 1))
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    descriptions = [t("ask_spool_id", slot=slot), f"{page + 1}/{pages}"]
    for spool in available[page * page_size:(page + 1) * page_size]:
        fil = spool.get("filament") or {}
        sid = spool["id"]
        emoji = color_to_emoji(filament_hex(fil))
        descriptions.append(spool_description(spool, emoji))
        markup.add(telebot.types.InlineKeyboardButton(
            f"#{sid} · {emoji} {spool['remaining_weight']:g} g", callback_data=f"setslot_{slot}_{sid}"))
    navigation = []
    if page > 0:
        navigation.append(telebot.types.InlineKeyboardButton(
            "◀", callback_data=f"map_{slot}_{page - 1}"))
    if page + 1 < pages:
        navigation.append(telebot.types.InlineKeyboardButton(
            "▶", callback_data=f"map_{slot}_{page + 1}"))
    if navigation:
        markup.row(*navigation)
    if unassign:
        markup.row(unassign)
    markup.row(telebot.types.InlineKeyboardButton(
        "↩️ AMS", callback_data="menu:page:ams"))
    texts = list(split_messages("\n\n".join(descriptions)))
    with _mapping_lock:
        key = _mapping_key(message, user_id)
        previous = _pending_maps.get(key)
        if previous and (not edit or previous["prompt_id"] != message.message_id):
            _clear_mapping(message, user_id)
        # An abandoned spool-creation draft must not consume the numeric reply.
        with _spool_wizard.lock:
            _spool_wizard.sessions.pop(key, None)
        # Legacy weight prompts use chat-wide next-step handlers, which take
        # precedence over message handlers. A new mapping replaces that prompt.
        bot.clear_step_handler_by_chat_id(message.chat.id)
        for text in texts[:-1]:
            bot.send_message(message.chat.id, text, parse_mode=None)
        if edit:
            bot.edit_message_text(texts[-1], message.chat.id, message.message_id,
                                  parse_mode=None, reply_markup=markup)
            prompt_id = message.message_id
        else:
            prompt = bot.send_message(message.chat.id, texts[-1], parse_mode=None, reply_markup=markup)
            prompt_id = prompt.message_id
        _pending_maps[key] = {"slot": slot, "updated": time.monotonic(), "prompt_id": prompt_id}


@bot.callback_query_handler(func=lambda call: call.data.startswith("map_"))
def cb_map(call):
    if not chat_ok(call.message):
        return
    bot.answer_callback_query(call.id)
    try:
        parts = call.data.split("_")
        slot = int(parts[1])
        page = int(parts[2]) if len(parts) == 3 else 0
        if not 1 <= slot <= 4 or len(parts) not in (2, 3):
            raise ValueError()
    except (ValueError, IndexError):
        bot.send_message(call.message.chat.id, t("spoolman_usage"))
        return
    _show_mapping_choices(call.message, slot, call.from_user.id, page, edit=len(parts) == 3)


@bot.callback_query_handler(func=lambda call: call.data.startswith("setslot_"))
def cb_setslot(call):
    if not chat_ok(call.message):
        return
    bot.answer_callback_query(call.id)
    try:
        _, slot, spool_id = call.data.split("_")
        slot, spool_id = int(slot), int(spool_id)
    except ValueError:
        bot.send_message(call.message.chat.id, t("spoolman_usage"))
        return
    error = _save_spool_mapping(slot, spool_id)
    if error:
        bot.send_message(call.message.chat.id, error)
        return
    _clear_mapping(call.message, call.from_user.id)
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    except Exception:
        pass
    bot.send_message(call.message.chat.id, _assigned_message(slot, spool_id))


@bot.message_handler(commands=["history"])
def cmd_history(message):
    if not chat_ok(message):
        return
    history = _load_json(PRINT_HISTORY_FILE, [])
    if not history:
        bot.reply_to(message, t("history_empty"))
        return
    last10 = history[-10:][::-1]
    res = t("history_title")
    for e in last10:
        spools_used = e.get("spools_used", [])
        if spools_used:
            usage_parts = []
            for su in spools_used:
                slot_txt = f"Slot {su.get('slot', '?')}"
                spool_id = su.get('spool_id')
                if spool_id:
                    slot_txt += f" (# {spool_id})"
                usage_parts.append(f"{su.get('amount', '?')} ({slot_txt})")
            usage_str = ", ".join(usage_parts)
        else:
            usage_str = f"{float(e.get('grams', 0)):.1f}g" if e.get("grams") else "–"

        res  += t("history_item",
                  date=e.get("date", "?"),
                  filename=(e.get("filename", "?"))[:22],
                  duration=e.get("duration", "?"),
                  usage=usage_str)
    bot.reply_to(message, res)


@bot.message_handler(commands=["cam", "snapshot"])
def cmd_cam(message):
    if not chat_ok(message):
        return
    if not HA_AVAILABLE:
        bot.reply_to(message, t("ha_no_api"))
        return
    try:
        bot.send_chat_action(message.chat.id, "upload_photo")
    except Exception:
        pass
    img, err = ha_snapshot()
    if err:
        bot.reply_to(message, err)
        return
    try:
        ts = datetime.now(LOCAL_TZ).strftime("%H:%M:%S")
        bot.send_photo(message.chat.id, img, caption=t("cam_ok", time=ts))
    except Exception as e:
        bot.reply_to(message, t("cam_error", error=str(e)))


@bot.message_handler(commands=["light", "lamp"])
def cmd_light(message):
    if not chat_ok(message):
        return
    if not HA_AVAILABLE:
        bot.reply_to(message, t("ha_no_api"))
        return
    lstate, eid = ha_light_state()
    if not eid:
        bot.reply_to(message, t("light_no_entity"))
        return
    new_state = "off" if lstate == "on" else "on"
    err = ha_light_set(eid, new_state)
    if err:
        bot.reply_to(message, t("light_error", error=err))
    else:
        bot.reply_to(message, t("light_on") if new_state == "on" else t("light_off"))


@bot.message_handler(commands=["printerinfo"])
def cmd_printerinfo(message):
    if not chat_ok(message):
        return
    _diagnostics.ready.clear()
    if not _mqtt_publish({"info": {"sequence_id": "0", "command": "get_version"}}):
        bot.reply_to(message, "Printer is not connected. Try /printerinfo after it reconnects.")
        return
    request_pushall()
    bot.reply_to(message, "Reading printer firmware and AMS status…")
    fresh = _diagnostics.ready.wait(8)
    bot.reply_to(message, _diagnostics.report(fresh), parse_mode=None)


def _no_control_text():
    return ("ℹ️ שליטה בהדפסה (עצירה, המשך, ביטול) זמינה ב-Bambu Handy. "
            "המדפסת לא מקבלת את הפקודות האלה מהבוט במצב ענן." if LANGUAGE == "he"
            else "ℹ️ Pause, resume and cancel are available in Bambu Handy. "
                 "In cloud mode the printer does not accept them from the bot.")


@bot.message_handler(commands=["pause"])
def cmd_pause(message):
    if not chat_ok(message):
        return
    if not PRINTER_CONTROL:
        bot.reply_to(message, _no_control_text())
        return
    with _lock:
        if not _state["printing"]:
            bot.reply_to(message, t("ctrl_not_printing"))
            return
    bot.reply_to(message, t("ctrl_pause") + _control_warning())
    printer_cmd({"command": "pause"})


@bot.message_handler(commands=["resume"])
def cmd_resume(message):
    if not chat_ok(message):
        return
    if not PRINTER_CONTROL:
        bot.reply_to(message, _no_control_text())
        return
    bot.reply_to(message, t("ctrl_resume") + _control_warning())
    printer_cmd({"command": "resume"})


@bot.message_handler(commands=["cancel"])
def cmd_cancel(message):
    if not chat_ok(message):
        return
    if not PRINTER_CONTROL:
        bot.reply_to(message, _no_control_text())
        return
    with _lock:
        if not _state["printing"]:
            bot.reply_to(message, t("ctrl_not_printing"))
            return
    markup = telebot.types.InlineKeyboardMarkup()
    markup.add(
        telebot.types.InlineKeyboardButton("✅ כן, בטל הדפסה" if LANGUAGE == "he" else "✅ Yes, cancel", callback_data="cancel_yes"),
        telebot.types.InlineKeyboardButton("❌ לא לבטל" if LANGUAGE == "he" else "❌ Keep printing", callback_data="cancel_no"),
    )
    bot.reply_to(message, t("ctrl_cancel_ask"), reply_markup=markup)


@bot.callback_query_handler(func=lambda c: c.data in ("cancel_yes", "cancel_no"))
def cb_cancel(call):
    if str(call.message.chat.id) != TELEGRAM_CHAT_ID:
        return
    bot.answer_callback_query(call.id)
    if call.data == "cancel_yes" and not PRINTER_CONTROL:
        bot.edit_message_text(_no_control_text(), call.message.chat.id, call.message.message_id)
    elif call.data == "cancel_yes":
        bot.edit_message_text(t("ctrl_cancel_yes") + _control_warning(), call.message.chat.id, call.message.message_id)
        printer_cmd({"command": "stop"})
    else:
        bot.edit_message_text(t("ctrl_cancel_no"), call.message.chat.id, call.message.message_id)


@bot.message_handler(commands=["spools", "inventory"])
def cmd_spools(message):
    if not chat_ok(message):
        return
    if not SPOOLMAN_URL:
        bot.reply_to(message, t("spoolman_no_url"))
        return
    spools = _spoolman_get("/api/v1/spool")
    if spools is None:
        bot.reply_to(message, "❌ Cannot reach Spoolman.")
        return
    descriptions = []
    for spool in sorted(spools, key=lambda s: s["id"]):
        if spool.get("archived") or (spool.get("remaining_weight") or 0) <= 0:
            continue
        fil = spool.get("filament") or {}
        descriptions.append(spool_description(spool, color_to_emoji(filament_hex(fil))))
    text = t("spools_title") + "\n\n".join(descriptions or [t("spools_empty")])
    for chunk in split_messages(text):
        bot.reply_to(message, chunk, parse_mode=None)


@bot.message_handler(commands=["opened"])
def cmd_opened(message):
    """How many rolls are open, and which (read-only)."""
    if not chat_ok(message):
        return
    if not SPOOLMAN_URL:
        bot.reply_to(message, t("spoolman_no_url"))
        return
    spools = _spoolman_get("/api/v1/spool")
    if not isinstance(spools, list):
        bot.reply_to(message, t("map_unreachable"))
        return
    for chunk in split_messages(opened_report(spools, OPENED_FIELD, LANGUAGE, color_to_emoji)):
        bot.reply_to(message, chunk, parse_mode=None)


@bot.message_handler(commands=["map"])
def cmd_map(message):
    """/map, /map <slot>, or /map <slot> <spool_id>."""
    if not chat_ok(message):
        return
    if not SPOOLMAN_URL:
        bot.reply_to(message, t("spoolman_no_url"))
        return
    _clear_mapping(message)
    parts = message.text.strip().split()
    if len(parts) == 1:
        bot.reply_to(message, t("ask_slot_to_map"), reply_markup=slot_keyboard(telebot.types))
        return
    try:
        slot = int(parts[1])
        if not 1 <= slot <= 4 or len(parts) not in (2, 3):
            raise ValueError()
        if len(parts) == 2:
            _show_mapping_choices(message, slot, message.from_user.id)
            return
        sid = int(parts[2])
        error = _save_spool_mapping(slot, sid)
        bot.reply_to(message, error or _assigned_message(slot, sid))
    except (ValueError, IndexError):
        bot.reply_to(message, t("spoolman_usage"))


@bot.message_handler(commands=["set"])
def cmd_set(message):
    """/set <slot 1-4> <brand> <material>"""
    if not chat_ok(message):
        return
    if not SPOOLMAN_URL:
        bot.reply_to(message, t("spoolman_no_url"))
        return
    parts = message.text.strip().split(maxsplit=3)
    if len(parts) < 4:
        bot.reply_to(message, t("set_usage"))
        return
    try:
        slot     = int(parts[1])
        brand    = parts[2]
        material = parts[3]
        if not 1 <= slot <= 4:
            raise ValueError("Slot out of range")

        blocked = _mapping_block_reason()
        if blocked:
            bot.reply_to(message, blocked)
            return

        ams_info = _ams_state.get(str(slot - 1), {})
        color    = ams_info.get("color", "FFFFFF")[:6]  # strip alpha if 8-char

        fil_payload = {
            "name":      f"{brand} {material}",
            "material":  material,
            "color_hex": color,
        }
        fil_res = _spoolman_post("/api/v1/filament", fil_payload)
        if not fil_res or not fil_res.get("id"):
            bot.reply_to(message, t("set_fail"))
            return

        payload = {
            "filament_id": fil_res["id"],
            "initial_weight": 1000,
        }
        result = _spoolman_post("/api/v1/spool", payload)
        if not result or not result.get("id"):
            bot.reply_to(message, t("set_fail"))
            return

        spool_id = result["id"]
        error = _save_spool_mapping(slot, spool_id)
        if error:
            bot.reply_to(message, f"Spool #{spool_id}: {error}")
            return
        log.info(f"Created Spoolman spool {spool_id} ({brand} {material}) → slot {slot - 1}")
        bot.reply_to(message, t("set_ok", slot=slot))

    except (ValueError, IndexError):
        bot.reply_to(message, t("set_usage"))
    except Exception as e:
        log.error(f"/set error: {e}")
        bot.reply_to(message, t("set_fail"))


@bot.message_handler(commands=["update"])
def cmd_update(message):
    if not chat_ok(message):
        return
    _clear_menu_inputs(message)
    _show_weight_choices(message)


def _show_weight_choices(message, page=0, edit=False):
    if not SPOOLMAN_URL:
        bot.reply_to(message, t("spoolman_no_url"))
        return
    spools = _spoolman_get("/api/v1/spool")
    if spools is None:
        bot.reply_to(message, "❌ Cannot reach Spoolman.")
        return
    available = sorted((s for s in spools if not s.get("archived")), key=lambda s: s["id"])
    if not available:
        bot.reply_to(message, t("spools_empty"))
        return
    page_size = 6
    pages = (len(available) + page_size - 1) // page_size
    page = max(0, min(page, pages - 1))
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    descriptions = [t("ask_update_spool"), f"{page + 1}/{pages}"]
    for spool in available[page * page_size:(page + 1) * page_size]:
        emoji = color_to_emoji(filament_hex(spool.get("filament")))
        descriptions.append(spool_description(spool, emoji))
        weight = spool.get("remaining_weight")
        grams = f"{weight:g}" if weight is not None else "?"
        markup.add(telebot.types.InlineKeyboardButton(
            f"#{spool['id']} · {emoji} {grams} g", callback_data=f"update_{spool['id']}"))
    navigation = []
    if page > 0:
        navigation.append(telebot.types.InlineKeyboardButton(
            "◀️ הקודם" if LANGUAGE == "he" else "◀️ Previous", callback_data=f"weightpage:{page - 1}"))
    if page + 1 < pages:
        navigation.append(telebot.types.InlineKeyboardButton(
            "הבא ▶️" if LANGUAGE == "he" else "Next ▶️", callback_data=f"weightpage:{page + 1}"))
    if navigation:
        markup.row(*navigation)
    markup.row(telebot.types.InlineKeyboardButton(
        "↩️ חזרה לגלילים" if LANGUAGE == "he" else "↩️ Back to spools", callback_data="menu:page:spools"))
    texts = list(split_messages("\n\n".join(descriptions)))
    for text in texts[:-1]:
        bot.send_message(message.chat.id, text, parse_mode=None)
    if edit:
        try:
            bot.edit_message_text(texts[-1], message.chat.id, message.message_id,
                                  reply_markup=markup, parse_mode=None)
            return
        except Exception as error:
            if "message is not modified" in str(error).lower():
                return
    bot.send_message(message.chat.id, texts[-1], reply_markup=markup, parse_mode=None)


@bot.callback_query_handler(func=lambda call: call.data.startswith("weightpage:"))
def cb_weight_page(call):
    if not call.message or not chat_ok(call.message):
        return
    bot.answer_callback_query(call.id)
    try:
        page = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        return
    message = copy(call.message)
    message.from_user = call.from_user
    _clear_menu_inputs(message)
    _show_weight_choices(call.message, page, edit=True)


@bot.callback_query_handler(func=lambda call: call.data.startswith("create_spool_"))
def cb_create_spool(call):
    if not chat_ok(call.message):
        return
    message = copy(call.message)
    message.from_user = call.from_user
    _clear_menu_inputs(message)
    slot = call.data.split("_")[2]
    
    ams_info = _ams_state.get(str(slot), {})
    brand = ams_info.get("brand") or "Generic"
    material = ams_info.get("type") or "Unknown"
    color = ams_info.get("color", "FFFFFF")[:6]
    
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    except:
        pass
        
    msg = bot.send_message(call.message.chat.id, t("ask_create_weight", brand=brand, type=material))
    bot.register_next_step_handler(msg, process_spool_create_weight, slot, brand, material, color)
    bot.answer_callback_query(call.id)

def process_spool_create_weight(message, slot, brand, material, color):
    if message.text and message.text.strip() and message.text.split()[0].split("@")[0].lower() in ("/menu", "/start", "/help"):
        cmd_help(message)
        return
    if message.text and message.text.strip().lower() == "/cancel":
        bot.reply_to(message, t("update_cancel"))
        return
        
    try:
        weight = float(message.text.strip())
        if weight <= 0:
            raise ValueError()

        blocked = _mapping_block_reason()
        if blocked:
            bot.reply_to(message, blocked)
            return

        fil_payload = {
            "name": f"{brand} {material}",
            "material": material,
            "color_hex": color,
        }
        if brand and brand != "Generic":
            fil_payload["vendor"] = {"name": brand}

        fil_res = _spoolman_post("/api/v1/filament", fil_payload)
        if not fil_res or not fil_res.get("id"):
            bot.reply_to(message, t("set_fail"))
            return

        payload = {
            "filament_id": fil_res["id"],
            "initial_weight": weight,
        }
        result = _spoolman_post("/api/v1/spool", payload)
        if not result or not result.get("id"):
            bot.reply_to(message, t("set_fail"))
            return

        spool_id = result["id"]
        error = _save_spool_mapping(int(slot) + 1, spool_id)
        if error:
            bot.reply_to(message, f"Spool #{spool_id}: {error}")
            return
        
        bot.reply_to(message, t("create_success", slot=int(slot)+1, sid=spool_id))
    except ValueError:
        msg = bot.reply_to(message, t("invalid_number"))
        bot.register_next_step_handler(msg, process_spool_create_weight, slot, brand, material, color)


@bot.callback_query_handler(func=lambda call: call.data.startswith("update_"))
def cb_update(call):
    if not chat_ok(call.message):
        return
    message = copy(call.message)
    message.from_user = call.from_user
    _clear_menu_inputs(message)
    spool_id = int(call.data.split("_")[1])
    
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    except:
        pass
        
    msg = bot.send_message(call.message.chat.id, t("ask_new_weight", sid=spool_id))
    bot.register_next_step_handler(msg, process_spool_update_weight, spool_id)
    bot.answer_callback_query(call.id)


def process_spool_update_weight(message, spool_id):
    if message.text and message.text.strip() and message.text.split()[0].split("@")[0].lower() in ("/menu", "/start", "/help"):
        cmd_help(message)
        return
    if message.text and message.text.strip().lower() == "/cancel":
        bot.reply_to(message, t("update_cancel"))
        return
        
    try:
        new_weight = float(message.text.strip())
        if new_weight < 0:
            raise ValueError()
            
        payload = {"remaining_weight": new_weight}
        if _spoolman_patch(f"/api/v1/spool/{spool_id}", payload):
            bot.reply_to(message, t("update_success", sid=spool_id, weight=new_weight))
        else:
            bot.reply_to(message, t("set_fail"))
    except ValueError:
        msg = bot.reply_to(message, t("invalid_number"))
        bot.register_next_step_handler(msg, process_spool_update_weight, spool_id)


@bot.message_handler(commands=["octo"])
def cmd_octo(message):
    if not chat_ok(message):
        return
    if getattr(message.chat, "type", "") != "private":
        bot.reply_to(message, t("octo_private"))
        return
    if not options.get("octoeverywhere_notifications", False):
        bot.reply_to(message, t("octo_disabled"))
        return
    if not _octo_notifications:
        bot.reply_to(message, t("octo_failed"))
        return
    hostname = None
    if HA_AVAILABLE:
        try:
            response = requests.get("http://supervisor/addons/self/info", headers=_ha_headers(), timeout=5)
            if response.status_code == 200:
                data = response.json().get("data", {})
                hostname = data.get("hostname") or data.get("slug")
        except Exception as error:
            log.warning("Could not read add-on hostname (%s)", type(error).__name__)
    url, secret = _octo_notifications.setup_values(hostname)
    bot.reply_to(message, t("octo_setup"), disable_web_page_preview=True)
    bot.send_message(message.chat.id, "Webhook URL:\n" + url, disable_web_page_preview=True)
    bot.send_message(message.chat.id, "Secret Key:\n<code>" + html.escape(secret) + "</code>", parse_mode="HTML")


@bot.message_handler(commands=["debug"])
def cmd_debug(message):
    if not chat_ok(message):
        return
    with _lock:
        state_copy = {k: v for k, v in _state.items() if k != "_raw_print"}
        raw        = _state.get("_raw_print", {})
    state_json = json.dumps(state_copy, indent=2, default=str)
    raw_json   = json.dumps(raw,        indent=2, default=str)
    msg = (
        "<b>🔍 Debug Info</b>\n\n"
        f"<b>Version:</b> {VERSION}\n"
        f"<b>HA API:</b> {'✅ enabled' if HA_AVAILABLE else '❌ disabled'}\n"
        f"<b>OctoEverywhere alerts:</b> {'✅ enabled' if _octo_notifications else '❌ inactive'}\n"
        f"<b>Spoolman:</b> {SPOOLMAN_URL or '❌ not configured'}\n\n"
        "<b>State:</b>\n<pre>" + html.escape(state_json) + "</pre>\n\n"
        "<b>Last Raw MQTT:</b>\n<pre>" + html.escape(raw_json) + "</pre>"
    )
    if len(msg) > 4000:
        msg = msg[:4000] + "\n… (truncated)"
    bot.reply_to(message, msg, parse_mode="HTML")


# ── MQTT Connection ───────────────────────────────────────────────────────────
def _make_client(cloud=False) -> mqtt.Client:
    # Handle paho-mqtt v1 vs v2 API differences gracefully
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1)
    except AttributeError:
        client = mqtt.Client()
    client.on_connect    = on_connect
    client.on_disconnect = on_disconnect
    client.on_message    = on_message
    if cloud:
        client.tls_set()
    else:
        client.tls_set(cert_reqs=ssl.CERT_NONE)
        client.tls_insecure_set(True)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    return client


def _connect_mqtt(host, username, password, mode):
    """Return a client only after the broker acknowledges authentication."""
    client = _make_client(cloud=mode == "Cloud")
    status = {"mode": mode, "rc": None}
    client.user_data_set(status)
    client.username_pw_set(username, password)
    try:
        client.connect(host, 8883, keepalive=60)
        deadline = time.monotonic() + 10
        while status["rc"] is None and time.monotonic() < deadline:
            result = client.loop(timeout=1.0)
            if result != mqtt.MQTT_ERR_SUCCESS and status["rc"] is None:
                raise ConnectionError(f"network error ({result})")
        if status["rc"] == 0:
            return client
        if status["rc"] is None:
            raise TimeoutError("broker did not acknowledge the connection within 10 seconds")
    except (OSError, RuntimeError) as error:
        log.error(f"{mode} MQTT connection failed: {error}")
        tg_send(t("mqtt_failed", reason=f"{mode}: {error}"))
    client.disconnect()
    return None


def _connect_local():
    log.info(f"Connecting via LOCAL MQTT at {PRINTER_IP}:8883 …")
    return _connect_mqtt(PRINTER_IP, "bblp", PRINTER_PASSWORD, "Local")


def _connect_cloud():
    if not BAMBU_USERNAME or not BAMBU_PASSWORD_ or "example.com" in BAMBU_USERNAME:
        msg = (
            "❌ Local MQTT failed and Cloud credentials not configured.\n"
            "Check printer_ip and bambu_username / bambu_password in Add-on settings."
        )
        log.error(msg)
        tg_send(msg)
        return None

    log.info("Fetching Bambu Cloud token…")
    try:
        r = requests.post(
            "https://api.bambulab.com/v1/user-service/user/login",
            json={"account": BAMBU_USERNAME, "password": BAMBU_PASSWORD_},
            timeout=15,
        )
        r.raise_for_status()
        data  = r.json()
        token = data.get("accessToken") or data.get("token")
        if not token:
            log.error("Cloud login returned no access token (additional verification may be required)")
            tg_send("❌ Bambu Cloud login returned no access token. Check your credentials; accounts requiring email or two-factor verification are not supported by this login flow.")
            return None
        profile = requests.get(
            "https://api.bambulab.com/v1/design-user-service/my/preference",
            headers={"Authorization": f"Bearer {token}"}, timeout=15,
        )
        profile.raise_for_status()
        uid = profile.json().get("uid")
        if uid is None:
            raise ValueError("Cloud account response did not include a user ID")
    except Exception as e:
        log.error(f"Cloud token fetch failed: {e}")
        tg_send(f"❌ Bambu Cloud login failed: {e}")
        return None

    log.info("Connecting via CLOUD MQTT…")
    return _connect_mqtt("us.mqtt.bambulab.com", f"u_{uid}", token, "Cloud")


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    log.info(f"Data dir: {DATA_DIR}")
    _restore_state()
    share_stop = start_inventory_share(
        SPOOLMAN_URL, options.get("inventory_share_url", "").strip(),
        options.get("inventory_share_token", "").strip(),
    )

    global _octo_notifications, _gadget_guard, _gadget_api, _ams_ha_sync
    if options.get("ams_mqtt_host"):
        try:
            if not SPOOLMAN_URL or not options.get("ams_mqtt_username") or not options.get("ams_mqtt_password"):
                raise ValueError("Spoolman and private MQTT credentials are required")
            _ams_ha_sync = AMSHASync(mqtt, options, bridge_id(DATA_DIR),
                                     lambda: read_mapping(SPOOLMAN_MAPPING_FILE),
                                     _save_spool_mapping, lambda: _spoolman_get("/api/v1/spool"))
            _ams_ha_sync.start()
        except Exception as exc:
            _ams_ha_sync = None
            log.error("Optional AMS HA sync could not start (%s); check local MQTT settings and TLS", type(exc).__name__)
    direct_enabled = options.get("gadget_api_enabled", False)
    if options.get("octoeverywhere_notifications", False) or direct_enabled:
        try:
            _gadget_guard = GadgetGuard(os.path.join(DATA_DIR, "gadget_incidents.json"),
                                        _gadget_snapshot, _gadget_pause, _send_gadget_urgent)
            _gadget_guard.start()
        except Exception as error:
            _gadget_guard = None
            log.error("Gadget automatic pause could not start (%s)", type(error).__name__)
            tg_send("❌ Gadget auto-pause unavailable. Check BambuBuddy logs; pause manually if needed.")
    if direct_enabled:
        key = options.get("gadget_api_key", "").strip()
        if not key or not _gadget_guard:
            tg_send("❌ Gadget API inactive. Set gadget_api_key in private add-on settings and restart.")
        else:
            try:
                _gadget_api = GadgetAPI(os.path.join(DATA_DIR, "gadget_api_state.json"), key,
                                        _gadget_snapshot, ha_snapshot, _gadget_guard.receive_detection,
                                        tg_send, interval=options.get("gadget_interval_seconds", 20),
                                        language=LANGUAGE)
                _gadget_api.start()
            except Exception as error:
                _gadget_api = None
                log.error("Gadget API could not start (%s)", type(error).__name__)
                tg_send("❌ Gadget API could not start. Check add-on logs; monitoring is unavailable.")
    _octo_notifications = start_notifications(
        options.get("octoeverywhere_notifications", False), DATA_DIR, _send_octo_notification,
        gadget_handler=_route_gadget_webhook if (_gadget_guard or direct_enabled) else None,
    )

    # Start Telegram polling in background thread
    threading.Thread(target=bot.infinity_polling, daemon=True, name="tg-polling").start()
    log.info("Telegram polling started")

    global _mqtt_client
    client = None
    try:
        while True:
            # Wait for broker acceptance before deciding whether cloud is needed.
            client = _connect_local() or _connect_cloud()
            if not client:
                log.error("Neither MQTT connection succeeded; retrying in 30 seconds")
                time.sleep(30)
                continue
            _mqtt_client = client
            log.info("Entering MQTT loop…")
            # Paho restores subscriptions via on_connect after transient drops.
            # Authentication rejection calls disconnect and returns here so we
            # can try both connections again, including a fresh cloud login.
            client.loop_forever()
            _mqtt_client = None
            client.disconnect()
            time.sleep(30)
    except KeyboardInterrupt:
        if client:
            client.disconnect()
        _mqtt_client = None
        tg_send(t("disconnected"))
        log.info("Stopped by user.")
    finally:
        if _ams_ha_sync:
            _ams_ha_sync.close()
        share_stop.set()
        if _octo_notifications:
            _octo_notifications.close()
        if _gadget_api:
            _gadget_api.close()
        if _gadget_guard:
            _gadget_guard.close()


if __name__ == "__main__":
    main()
