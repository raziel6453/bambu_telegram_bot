# Changelog

## 2.5.1

- Without printer control, the main menu shows 💡 Light directly instead of a
  Print controls page that only held the light.

## 2.5.0

- New option `printer_control` (default `false`). Bambu firmware with
  Authorization Control refuses the bot's pause, resume and cancel unless the
  printer is in LAN Only + Developer Mode. Without the option those buttons are
  hidden, the commands point to Bambu Handy, and Gadget sends urgent reminders
  without sending pause commands.
- With printer control on, a refused command (HMS 0500-0500-0001-0007) is
  reported once in Telegram and Gadget stops retrying.
- After a spool assignment from Telegram or Home Assistant, a Telegram reminder
  gives the material and colour to set in Bambu Handy when the printer's slot
  setting differs.

## 2.4.1

- Removed the experimental `/rfid` command: the A1 accepts `ams_get_rfid`
  but does not turn the spool, so it had no effect.

## 2.4.0

- With direct Gadget checks enabled, the chamber light turns on when a print
  starts (or the bot rejoins one) and off at the end, only if the bot turned
  it on. Option `gadget_auto_light`, default on. `/status` warns when the light
  is off during a monitored print.
- `/status` hides webhook Gadget alerts older than 24 hours and says when live
  camera checks are off.

## 2.3.1

- Experimental `/rfid <slot>`: asks the AMS to re-read a slot's RFID tag
  (only while idle; no heating or loading). Not in the menus.

## 2.3.0

- New `timezone` option (IANA name, default `Asia/Jerusalem`) for finish
  times, camera timestamps and history. Unknown names fall back to the default.
- MIT license.

## 2.2.1

- `/opened` counts rolls without an opened value as sealed.

## 2.2.0

- `/opened` (and **Spools → Open rolls**): how many rolls are open and which,
  least remaining first, with counts of sealed and unmarked rolls. Reads the
  Spoolman Boolean extra field `opened` (option `opened_field`); read-only.

## 2.1.2

- Colour emoji and names now use the closest colour family to the Spoolman
  hex (or the printer's tray colour) instead of a few fixed ranges, so far
  fewer spools fall back to 🧵. Multi-colour filaments use their first colour.

## 2.1.1

- `/ams` shows the assigned Spoolman spool number in each slot, also when
  Spoolman cannot be reached; spool names are HTML-escaped.

## 2.1.0

- Optional two-way AMS spool assignment sync with Home Assistant over MQTT
  (see `docs/ams-ha-sync.md`).
- Assignments are refused while printing or paused, or when the printer state
  cannot be confirmed; a stale state is refreshed on demand.
- One spool per slot; unassign with `/map <slot> 0` or the new button.
- Mapping, history and state files are written atomically with mode 0600; a
  damaged mapping file is never overwritten.
- Least privilege: the add-on maps only `/share` read-only; printer access code
  and Telegram token are masked fields; the printer serial is no longer logged.
- Dependency version ranges are pinned.
