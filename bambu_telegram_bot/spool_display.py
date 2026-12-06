"""Shared, unabridged Telegram inventory text and AMS slot buttons."""
import json
import re

# Colour family -> (emoji, English, Hebrew). Emoji match the /addspool colours.
COLOR_FAMILIES = {
    "black": ("⚫", "Black", "שחור"), "white": ("⚪", "White", "לבן"), "gray": ("🩶", "Gray", "אפור"),
    "brown": ("🟤", "Brown", "חום"), "red": ("🔴", "Red", "אדום"), "orange": ("🟠", "Orange", "כתום"),
    "yellow": ("🟡", "Yellow", "צהוב"), "green": ("🟢", "Green", "ירוק"), "cyan": ("🩵", "Cyan", "טורקיז"),
    "blue": ("🔵", "Blue", "כחול"), "purple": ("🟣", "Purple", "סגול"), "pink": ("🌸", "Pink", "ורוד"),
}


def _rgb(hexcode):
    value = str(hexcode or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", value):
        return None
    if len(value) == 8 and value[6:] == "00":
        return None  # Printer reports fully transparent 00000000 for an empty tray.
    return tuple(int(value[i:i + 2], 16) / 255 for i in (0, 2, 4))


def color_family(hexcode):
    """Closest colour family by hue, lightness and saturation; None if unknown."""
    rgb = _rgb(hexcode)
    if rgb is None:
        return None
    r, g, b = rgb
    high, low = max(rgb), min(rgb)
    delta = high - low
    if high < 0.18:
        return "black"
    if delta < 0.12 or (delta < 0.2 and high > 0.9):
        return "white" if high > 0.86 else "black" if high < 0.3 else "gray"
    if high == r:
        hue = ((g - b) / delta) % 6
    elif high == g:
        hue = (b - r) / delta + 2
    else:
        hue = (r - g) / delta + 4
    hue *= 60
    if 12 < hue < 45 and high < 0.66:
        return "brown"
    if hue < 15 or hue >= 345:
        return "pink" if low > 0.55 else "red"
    if hue < 45:
        return "orange"
    if hue < 70:
        return "yellow"
    if hue < 165:
        return "green"
    if hue < 195:
        return "cyan"
    if hue < 255:
        return "blue"
    if hue < 290 or (hue < 335 and high < 0.75):
        return "purple"
    return "pink"


def filament_hex(filament):
    """Spoolman colour: color_hex, or the first colour of a multi-colour filament."""
    filament = filament or {}
    single = filament.get("color_hex")
    if single:
        return single
    return str(filament.get("multi_color_hexes") or "").split(",")[0].strip()


def color_emoji(hexcode):
    family = color_family(hexcode)
    return COLOR_FAMILIES[family][0] if family else "🧵"


def color_name(hexcode, language="en"):
    family = color_family(hexcode)
    return COLOR_FAMILIES[family][2 if language == "he" else 1] if family else ""



def slot_keyboard(types, spool_id=None):
    # Match the user's AMS Lite: top row 1, 3; bottom row 2, 4.
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(*(types.InlineKeyboardButton(
        str(slot), callback_data=(f"map_{slot}" if spool_id is None
                                  else f"setslot_{slot}_{spool_id}"))
        for slot in (1, 3, 2, 4)))
    return markup


def spool_description(spool, emoji):
    filament = spool.get("filament") or {}
    brand = (filament.get("vendor") or {}).get("name") or "Unknown"
    material = filament.get("material") or "Unknown"
    name = filament.get("name") or material
    weight = spool.get("remaining_weight")
    grams = f"{weight:g}" if weight is not None else "?"
    return f"#{spool['id']} · {brand} · {material}\n{name}\n{emoji} {grams} g"


def split_messages(text, limit=3500):
    """Split at entry/line boundaries when possible; preserve every character.

    Count UTF-16 units conservatively for Telegram, including emoji.
    """
    while text:
        units = end = 0
        for char in text:
            size = 2 if ord(char) > 0xFFFF else 1
            if units + size > limit:
                break
            units += size
            end += 1
        if end < len(text):
            boundary = text.rfind("\n\n", 0, end)
            if boundary < 0:
                boundary = text.rfind("\n", 0, end)
            if boundary > 0:
                end = boundary + 1
        yield text[:end]
        text = text[end:]


def opened_value(spool, key="opened"):
    """Spoolman returns extra fields as JSON text ("true"); None when unset."""
    raw = ((spool or {}).get("extra") or {}).get(key)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = raw.strip().lower()
    if raw in (True, "true"):
        return True
    if raw in (False, "false"):
        return False
    return None


def opened_report(spools, key, language, emoji):
    """Count and list open rolls, least remaining first (use those first)."""
    he = language == "he"
    active = [s for s in spools if isinstance(s, dict) and not s.get("archived")
              and (s.get("remaining_weight") is None or s.get("remaining_weight") > 0)]
    states = [(s, opened_value(s, key)) for s in active]
    opened = [s for s, v in states if v is True]
    # A roll nobody marked as opened is treated as sealed.
    sealed = len(states) - len(opened)
    grams = lambda s: s.get("remaining_weight")
    opened.sort(key=lambda s: (grams(s) is None, grams(s) or 0, s.get("id", 0)))
    total = sum(grams(s) or 0 for s in opened) / 1000
    lines = [f"🔓 גלילים פתוחים: {len(opened)} · {total:.2f} kg" if he
             else f"🔓 Open rolls: {len(opened)} · {total:.2f} kg"]
    for s in opened:
        f = s.get("filament") or {}
        name = " ".join(x for x in ((f.get("vendor") or {}).get("name"), f.get("name") or f.get("material")) if x)
        weight = f"{grams(s):g} g" if grams(s) is not None else ("משקל לא ידוע" if he else "weight unknown")
        lines.append(f"#{s.get('id')} {emoji(filament_hex(f))} {name or '?'} · {weight}")
    if not opened:
        lines.append("אין גלילים פתוחים." if he else "No open rolls.")
    lines.append(f"\n🔒 סגורים: {sealed}" if he else f"\n🔒 Sealed: {sealed}")
    return "\n".join(lines)


def printer_slot_reminder(slot, spool, tray, language="en"):
    """Telegram text asking to set the slot in Bambu Handy, or None when the
    printer already shows the same material and colour family.

    The printer only accepts filament settings from Bambu's own apps in cloud
    mode, so the bot can only remind. tray is the printer's report for the slot.
    """
    he = language == "he"
    f = (spool or {}).get("filament") or {}
    material = str(f.get("material") or "").strip()
    hexcode = filament_hex(f).strip().lstrip("#")[:6].upper()
    tray = tray or {}
    shown_type = str(tray.get("type") or "").strip()
    shown_hex = str(tray.get("color") or "").strip().lstrip("#")[:6].upper()
    if shown_type.lower() in ("unknown", "none", "empty"):
        shown_type = ""
    if (material and shown_type and material.upper() == shown_type.upper()
            and color_family(hexcode) and color_family(hexcode) == color_family(shown_hex)):
        return None
    vendor = (f.get("vendor") or {}).get("name") or ""
    name = " ".join(x for x in (vendor, f.get("name")) if x)
    colour = f"{color_emoji(hexcode)} {color_name(hexcode, language)}".strip()
    if hexcode:
        colour += f" (#{hexcode})"
    want = " · ".join(x for x in (material or ("חומר לא ידוע" if he else "unknown material"), colour) if x)
    if shown_type:
        shown = " · ".join(x for x in (shown_type, f"{color_emoji(shown_hex)} {color_name(shown_hex, language)}".strip()) if x)
    else:
        shown = "לא מוגדר" if he else "not set"
    if he:
        return (f"📝 עדכן גם ב-Bambu Handy (או במסך המדפסת): סלוט {slot} ← {want}\n"
                f"ספול #{spool.get('id')} {name}\n"
                f"כרגע המדפסת מציגה: {shown}")
    return (f"📝 Also set it in Bambu Handy (or on the printer): slot {slot} → {want}\n"
            f"Spool #{spool.get('id')} {name}\n"
            f"The printer currently shows: {shown}")
