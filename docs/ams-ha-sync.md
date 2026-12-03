# Home Assistant AMS spool assignments (experimental)

This feature keeps the bot's existing `/data/spoolman_mapping.json` as the only
source of truth. It does not write to printer filament settings or change
Spoolman's weight accounting. No existing Spoolman entities need to be replaced.

## Setup (after the feature is reviewed and released)

1. Install/configure the Home Assistant MQTT integration and a private MQTT broker.
   For the official Mosquitto add-on on the same HA installation, the broker host
   is normally `core-mosquitto`. Create a dedicated MQTT user with access to
   the relevant topics; use the private HA network only (this example uses
   plaintext MQTT, not the printer's broker or Bambu Cloud).
2. In BambuBuddy's add-on configuration, keep your current Spoolman URL and
   existing settings and set:
   ```yaml
   ams_mqtt_host: core-mosquitto
   ams_mqtt_port: 1883
   ams_mqtt_username: YOUR_MQTT_USER
   ams_mqtt_password: YOUR_PRIVATE_MQTT_PASSWORD
   ```
   Do not commit credentials. Leave the host empty to disable this optional bridge.
3. Restart the add-on. MQTT discovery must be enabled (default). Four MQTT
   select entities named **AMS slot 1 spool** through **AMS slot 4 spool** and an
   **AMS assignment result** sensor should appear. Options refresh every 30
   seconds; positive IDs are existing non-archived, non-empty spool IDs.
   **0 means unassigned.** Current assigned IDs remain visible even if empty.
4. Check exact entity IDs under Settings > Devices & services > MQTT > Entities.
   They can differ if similar entities already exist.

## Dashboard

Keep the existing Bambu A1 card and place the native selectors under it in the
same physical AMS Lite order (1, 3 / 2, 4). Replace the example device ID and
entity IDs with the ones from your installation. Preserve any other existing
Bambu A1 card options.

```yaml
type: vertical-stack
cards:
  - type: custom:bambu-a1-card
    device: YOUR_EXISTING_PRINTER_DEVICE_ID
  - type: grid
    columns: 2
    square: false
    cards:
      - type: entities
        entities:
          - entity: select.ams_slot_1_spool
            name: Slot 1
      - type: entities
        entities:
          - entity: select.ams_slot_3_spool
            name: Slot 3
      - type: entities
        entities:
          - entity: select.ams_slot_2_spool
            name: Slot 2
      - type: entities
        entities:
          - entity: select.ams_slot_4_spool
            name: Slot 4
  - type: entities
    entities:
      - entity: sensor.ams_assignment_result
```

The original Bambu A1 card is not modified by this dashboard arrangement.
Spoolman Inventory Card can remain on the same dashboard to view spool details.

## Behaviour and validation

- In Telegram, `/map 2 42` links slot 2 to spool 42; `/map 2 0` unassigns it.
- In HA, select a spool number; the bot validates availability and rejects
  duplicates. To move a spool, unassign its old slot first.
- Changes are rejected while printing, preparing, paused, or before live
  printer state is known. If a creation command creates a spool but mapping is
  rejected, the spool remains in inventory and the bot reports the failed mapping.
- HA receives retained authoritative state after successful persistence.
  The result sensor has details of the most recent HA assignment request.
  Retained commands are ignored. MQTT broker credentials are separate from
  printer credentials.
- Assignments persist across add-on restarts via atomic file replacement.

## Test before relying on it

Run `python -m unittest discover -s tests` from the repository root.

On an idle printer: assign a test spool in Telegram, verify HA; assign another
in HA, verify Telegram; attempt a duplicate; unassign; restart the bot; repeat.
During a test print, verify changes are rejected. Confirm weight deductions only
after reviewing the mapping. Do not test with valuable prints. No live HA,
MQTT or Spoolman tests have been performed during development of this branch.

## Rollback

Back up the add-on mapping file before upgrading. Clear the optional MQTT host
to disable new bridge connections; remove the retained discovery configs and
states under the relevant `homeassistant/select/bambubuddy_<serial>/...`,
`homeassistant/sensor/bambubuddy_<serial>/...` and
`bambubuddy/<serial>/ams/...` topics if removing the feature. The existing
Telegram mapping file remains compatible. Restore the previous release if needed.
