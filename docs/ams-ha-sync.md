# Home Assistant AMS spool assignments (BambuBuddy 2.1.0)

Assign Spoolman spool IDs to AMS Lite slots 1–4 from Telegram or Home Assistant.
`/data/spoolman_mapping.json` in the add-on is the only source of truth; Home
Assistant shows what the bot has saved. The feature never writes filament
settings to the printer and does not change how weight is deducted. When the
printer's own slot setting (shown in Bambu Studio and Handy) differs from the
assigned spool, the bot sends a Telegram reminder to set it in Handy.

## How it behaves

- Telegram: `/map 2 42` assigns, `/map 2 0` unassigns. The `/ams` mapping menu
  also has an unassign button.
- Home Assistant: pick a value in a slot selector; `0` means unassigned.
- A spool can be in one slot only. To move it, unassign the old slot first.
  Duplicates already in an older mapping file are kept until you change them.
- Assign and unassign are refused unless the printer link is up and the printer
  reports `IDLE`, `FINISH` or `FAILED`. A1/P1 printers send only changed values,
  so when the last state report is older than 60 seconds the bot requests a full
  report and waits up to 8 seconds. No answer means the change is refused.
- Assigning needs Spoolman; unassigning does not.
- If the mapping file is damaged, the selectors become unavailable, changes are
  refused and the file is left untouched for you to restore.
- Rejections appear in `sensor` "AMS assignment result" (attribute `error`) and
  on the card.
- Without `ams_mqtt_host` the bridge is off. The printer-state protection and the
  one-slot-per-spool rule still apply to Telegram.

## 1. Back up first

1. In Telegram send `/ams` and keep a note of the spool ID in each slot.
2. Home Assistant → **Settings → System → Backups** → create a backup that
   includes the **BambuBuddy** add-on (its private data holds the mapping and
   history), the **Mosquitto broker** add-on, `/share`, and Home Assistant
   configuration. Store the backup and its encryption key privately.
3. Open your dashboard → **Edit → Raw configuration editor**, copy the YAML to a
   private file.

## 2. Update BambuBuddy

Home Assistant installs add-ons from this repository's `main` branch, so version
2.1.0 appears only after the pull request is merged.

1. **Settings → Add-ons → Add-on Store → ⋮ → Check for updates**.
2. Open **BambuBuddy → Update**, keeping "create backup" enabled.
3. Start it and confirm `/status` and `/ams` work. Existing assignments remain.

Do not add the feature branch as a second add-on repository: it would install a
second bot with empty data that competes for the same Telegram token.

## 3. Give BambuBuddy its own broker login

In **Mosquitto broker → Configuration**, add one entry to `logins` and keep all
existing entries:

```yaml
logins:
  - username: bambubuddy
    password: CHOOSE_A_LONG_UNIQUE_PASSWORD
```

Save and restart the broker (other devices reconnect on their own). Type the
password only into Home Assistant; never into chat, GitHub or a screenshot.
Do not forward ports 1883/8883 on your router.

## 4. Configure the bot

**BambuBuddy → Configuration** (keep your other settings):

```yaml
ams_mqtt_host: core-mosquitto
ams_mqtt_port: 1883
ams_mqtt_username: bambubuddy
ams_mqtt_password: THE_PASSWORD_FROM_STEP_3
ams_mqtt_tls: false
ams_mqtt_allow_local_plaintext: true
```

Plaintext is accepted only for `core-mosquitto`, which stays on the Home
Assistant host's internal network. Restart BambuBuddy. The log should show
`AMS HA MQTT connected (id …)`.

### Verified TLS (required for any other broker host)

Set `ams_mqtt_host` to a DNS name present in the broker certificate,
`ams_mqtt_port: 8883`, `ams_mqtt_tls: true`,
`ams_mqtt_allow_local_plaintext: false`. For a private CA put **only the CA
certificate** in `/share/ams_mqtt_ca/` and set `ams_mqtt_ca_file: your-ca.pem`.
TLS 1.2+ with certificate and hostname verification; there is no insecure
fallback.

## 5. Find the entities

**Settings → Devices & services → MQTT → BambuBuddy** device. New installs get:

- `select.bambubuddy_ams_slot_1_spool` … `_4_spool`
- `sensor.bambubuddy_ams_assignment_result`

IDs can differ if similar entities already existed; use what the device page shows.

## 6. Install the forked card

See the [card README](https://github.com/raziel6453/bambu-a1-card#replace-the-original-card-with-this-fork).

## 7. Dashboard configuration

Add to your existing `custom:bambu-a1-card` YAML, keeping the other options.
List the entities in numeric order; the card draws them as 1, 3 / 2, 4.

```yaml
spool_assignment_entities:
  - select.bambubuddy_ams_slot_1_spool
  - select.bambubuddy_ams_slot_2_spool
  - select.bambubuddy_ams_slot_3_spool
  - select.bambubuddy_ams_slot_4_spool
spool_assignment_result_entity: sensor.bambubuddy_ams_assignment_result
```

Names and remaining grams come from the Spoolman integration's spool sensors.

## 8. Verify (printer idle)

1. Telegram `/map 2 <id>` → slot 2 on the dashboard shows it within seconds.
2. Choose another spool for slot 3 on the dashboard → Telegram `/ams` shows it.
3. Choose slot 2's spool for slot 4 → rejected as already assigned.
4. Set slot 3 to Unassigned → `/ams` no longer maps it.
5. Restart BambuBuddy → assignments unchanged.
6. Leave the printer idle for 5 minutes, then change a slot → still works.
7. During a print you can afford to lose, confirm that changes are refused,
   both while running and paused, and that the deduction after completion goes
   to the assigned spool.

## 9. Roll back

- **Only turn the sync off:** clear `ams_mqtt_host` and restart.
- **Bot:** restore the BambuBuddy add-on from the backup of step 1 (or the one
  made during the update). Version 2.0.31 reads the same mapping file; restoring
  also restores the mapping as it was then.
- **Card:** see the card README.
- **Remove leftover MQTT entities:** in **Developer tools → Actions →
  mqtt.publish**, publish an empty payload with `retain: true` to
  `homeassistant/select/bambubuddy_<id>/slot_1/config` (…`slot_4`) and
  `homeassistant/sensor/bambubuddy_<id>/ams_result/config`.
- **Broker:** remove the `bambubuddy` login and any ACL files you added, then
  restart Mosquitto.

## Security model

- **Broker credentials and ACLs are the authorization boundary.** The random
  `<id>` in topic names only keeps installations apart; it is not a secret.
- Without an ACL, **every account on your broker can send assignment commands
  and publish fake states.** The bot still validates every command.
- Retained and duplicate-flagged commands and malformed topics or payloads are
  ignored. Commands use QoS 0 with a clean session, so nothing is queued while
  the bot is offline; retry if a change did not apply. A client that is allowed
  to publish can repeat an old command, which is why publishing must be limited.
  States are retained at QoS 1. At most 8 commands wait at once.
- Retained topics reveal spool IDs and assignment results to allowed readers.
- The mapping, identity and state files are written atomically, mode 0600.
- The add-on now mounts only `/share`, read-only (previously the whole Home
  Assistant configuration folder, read-write, which nothing used).

## Optional: Mosquitto ACL

This is optional but recommended if other devices or people use your broker.
**Enabling ACLs affects every broker client**: a user missing from the file
loses access. Back up first and list every existing user.

Copy `<id>` from the bot log line `AMS HA MQTT connected (id …)`.
The block for the bot:

<!-- acl-start -->
```text
user bambubuddy
topic read bambubuddy/<id>/ams/+/set
topic write bambubuddy/<id>/ams/+/state
topic write bambubuddy/<id>/ams/availability
topic write bambubuddy/<id>/ams/result
topic write homeassistant/select/bambubuddy_<id>/+/config
topic write homeassistant/sensor/bambubuddy_<id>/ams_result/config
```
<!-- acl-end -->

Home Assistant's own accounts must keep full access, and each *other* existing
login keeps its access except for BambuBuddy's topics:

<!-- acl-others-start -->
```text
user homeassistant
topic readwrite #

user addons
topic readwrite #

user YOUR_OTHER_LOGIN
topic readwrite #
topic deny bambubuddy/#
topic deny homeassistant/select/bambubuddy_<id>/#
topic deny homeassistant/sensor/bambubuddy_<id>/#
```
<!-- acl-others-end -->

Put both blocks in `/share/mosquitto/accesscontrollist`, create
`/share/mosquitto/acl.conf` containing
`acl_file /share/mosquitto/accesscontrollist`, set the add-on option
`customize: {active: true, folder: mosquitto}` and restart Mosquitto. Then check
every device still reports. To undo, set `active: false` and restart. See the
[official add-on documentation](https://github.com/home-assistant/addons/blob/master/mosquitto/DOCS.md#access-control-lists-acls).
If `/share/mosquitto` already has custom configuration, merge rather than replace.

## Tests

```bash
python -m compileall -q bambu_telegram_bot tests
python -m unittest discover -s tests -v              # offline unit tests
pip install -r bambu_telegram_bot/requirements.txt   # plus mosquitto and openssl
python -m unittest discover -s tests/integration -v  # real brokers, simulated printer
```

The integration tests use local port 8883. They simulate the printer, Spoolman
and the Home Assistant MQTT client; they are not a test against a real A1, a real
Home Assistant or a real Spoolman server. Complete step 8 on your system.
