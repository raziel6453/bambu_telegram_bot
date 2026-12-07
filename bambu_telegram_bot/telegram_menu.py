"""Small, localized navigation menus. Existing handlers retain all actions."""


def command_entries(language):
    he = language == 'he'
    return [(name, labels[int(he)]) for name, labels in (
        ('menu', ('Main menu', 'תפריט ראשי')),
        ('status', ('Printer status', 'סטטוס המדפסת')),
        ('cam', ('Camera snapshot', 'צילום מהמצלמה')),
        ('ams', ('AMS slots', 'מצב סלוטים ב־AMS')),
        ('spools', ('Spool inventory', 'מלאי גלילים')),
    )]


def menu_view(types, language, page='main', gcode='', control=True):
    he = language == 'he'
    def tr(en, hebrew):
        return hebrew if he else en
    pages = {
        'main': (tr('🖨️ BambuBuddy — choose an action', '🖨️ BambuBuddy — בחר פעולה'), [
            (tr('📊 Status', '📊 סטטוס'), 'action:status'),
            (tr('📷 Camera', '📷 צילום'), 'action:cam'),
            ('🧵 AMS', 'page:ams'),
            (tr('📦 Spools', '📦 גלילים'), 'page:spools'),
            # Without printer control the page would hold only the light, so
            # the light button goes straight on the main menu.
            ((tr('🎛️ Print controls', '🎛️ שליטה בהדפסה'), 'page:control') if control
             else (tr('💡 Light', '💡 תאורה'), 'action:light')),
            (tr('⚙️ More', '⚙️ עוד'), 'page:more'),
        ]),
        'ams': (tr('🧵 AMS — slots and mapping', '🧵 AMS — סלוטים ומיפוי'), [
            (tr('📊 Slot status', '📊 מצב הסלוטים'), 'action:ams'),
            (tr('🔗 Map spool', '🔗 שיוך גליל לסלוט'), 'action:map'),
        ]),
        'spools': (tr('📦 Spool inventory', '📦 מלאי גלילים'), [
            (tr('📋 Inventory', '📋 הצגת המלאי'), 'action:spools'),
            (tr('🔓 Open rolls', '🔓 גלילים פתוחים'), 'action:opened'),
            (tr('➕ Add spool', '➕ הוספת גליל'), 'action:addspool'),
            (tr('⚖️ Update weight', '⚖️ עדכון משקל'), 'action:update'),
        ]),
        'more': (tr('⚙️ More actions', '⚙️ פעולות נוספות'), [
            (tr('🗒️ History', '🗒️ היסטוריית הדפסות'), 'action:history'),
            ('🤖 Gadget', 'page:gadget'),
            (tr('🔎 Printer diagnostics', '🔎 אבחון מדפסת'), 'action:printerinfo'),
            (tr('🛠️ Debug details', '🛠️ נתוני בדיקה'), 'action:debug'),
            (tr('📖 All commands', '📖 כל הפקודות'), 'action:commands'),
        ]),
        'gadget': (tr('🤖 Gadget and OctoEverywhere', '🤖 Gadget ו־OctoEverywhere'), [
            (tr('📊 Gadget status', '📊 מצב Gadget'), 'action:gadget'),
            (tr('🔄 Retry inspection', '🔄 ניסיון בדיקה נוסף'), 'action:gadgetretry'),
            (tr('🔗 Webhook setup', '🔗 הגדרת התראות Octo'), 'action:octo'),
        ]),
    }
    controls = []
    # Without printer control (cloud mode), the printer rejects these commands.
    if control and gcode == 'RUNNING':
        controls.append((tr('⏸️ Pause', '⏸️ השהיה'), 'action:pause'))
    elif control and gcode == 'PAUSE':
        controls.append((tr('▶️ Resume', '▶️ המשך הדפסה'), 'action:resume'))
    controls.append((tr('💡 Light', '💡 תאורה'), 'action:light'))
    if control and gcode in ('RUNNING', 'PAUSE', 'PREPARE'):
        controls.append((tr('🛑 Cancel print', '🛑 ביטול הדפסה'), 'action:cancel'))
    pages['control'] = (tr('🎛️ Print controls', '🎛️ שליטה בהדפסה'), controls)
    if page not in pages:
        page = 'main'
    title, choices = pages[page]
    keyboard = types.InlineKeyboardMarkup(row_width=2)
    keyboard.add(*(types.InlineKeyboardButton(label, callback_data='menu:' + action)
                   for label, action in choices))
    if page != 'main':
        parent = 'more' if page == 'gadget' else 'main'
        keyboard.row(types.InlineKeyboardButton(tr('↩️ Back', '↩️ חזרה'),
                                                callback_data='menu:page:' + parent))
    return title, keyboard
