# Home Assistant AMS spool assignments (experimental)

This feature keeps the bot's existing `/data/spoolman_mapping.json` as the only
source of truth. It does not write to printer filament settings or change
Spoolman's weight accounting. No existing Spoolman entities need to be replaced.

## Setup (after the feature is reviewed and released)

1. Install/configure the Home Assistant MQTT integration and a private MQTT broker.
   For the official Mosquitto add-on on the same HA installation, the broker host
   is normally `core-mosquitto`. Create a dedicated MQTT user with access to
   the relevant topics (see ACL guidance below). Do not expose the broker to the internet.
2. In BambuBuddy's add-on configuration, keep your current Spoolman URL and
   existing settings and set:
   ```yaml
   ams_mqtt_host: core-mosquitto
   ams_mqtt_port: 1883
   ams_mqtt_username: YOUR_MQTT_USER
   ams_mqtt_password: YOUR_PRIVATE_MQTT_PASSWORD
   ams_mqtt_tls: false
   ams_mqtt_allow_local_plaintext: true
   ```
   This is an explicit opt-in for the same-host private broker only. Port 1883
   is unencrypted, including the password; do not use this over an untrusted network.
   For verified TLS instead, set the host to the DNS name in the broker's certificate,
   use its TLS listener (usually 8883), set `ams_mqtt_tls: true`, and leave
   `ams_mqtt_allow_local_plaintext: false`. If the CA is private, put only the
   CA certificate (not any private key) in `/config/ams_mqtt_ca/` and set
   `ams_mqtt_ca_file: your-ca.pem`. This does not require mounting HA's SSL key directory.
   The bridge requires TLS 1.2+ and verifies certificate identity. No insecure TLS fallback.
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
  Retained commands received on subscription, duplicate-marked packets and malformed
  or foreign topics are ignored. Commands use QoS 0 to avoid offline queue replay;
  authoritative states are retained at QoS 1. If a command is lost, retry after
  checking HA state. Broker access is the authorization boundary, not the topic name.
  MQTT broker credentials are separate from printer credentials. A disconnected
  printer or a gcode-state report older than 60 seconds also blocks mapping changes.
- Assignments persist across add-on restarts via atomic file replacement.

## Broker authorization and privacy

An opaque random identifier is generated and stored in the add-on's private
`/data/ams_bridge_id` file. Neither the printer serial nor Telegram identifiers
are included in new MQTT topics. The broker retains spool IDs, eligible inventory
IDs, assignment results and availability; authorized MQTT readers can see them.
The identifier is not a password. Retain the identity file across upgrades.

Use a dedicated broker account for BambuBuddy. An example least-privilege
Mosquitto ACL section is below. Substitute the installation's opaque ID locally
(find it from the discovered entity unique ID or MQTT discovery topic).
The bot does not need unrestricted access to unrelated printer or HA topics.

```text
user bambubuddy
topic read bambubuddy/<id>/ams/+/set
topic write bambubuddy/<id>/ams/+/state
topic write bambubuddy/<id>/ams/availability
topic write bambubuddy/<id>/ams/result
topic write homeassistant/select/bambubuddy_<id>/+/config
topic write homeassistant/sensor/bambubuddy_<id>/ams_result/config
```

Only authorized HA clients should publish commands. Review every existing user's
permissions, including wildcards, to prevent other clients from publishing
commands or spoofing states. The ACL is an example, not automatically installed.
Home Assistant's Mosquitto add-on requires its internal `homeassistant` and
`addons` accounts to retain broad access. Preserve all existing client rules
when enabling custom ACLs; otherwise devices may stop working. Consult the
[official Mosquitto add-on documentation](https://github.com/home-assistant/app-mosquitto/blob/main/mosquitto/DOCS.md#access-control-lists-acls).
Do not blindly replace a working broker configuration. Keep credentials out
of GitHub and screenshots, and do not enable verbose broker authentication logs.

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
states under the relevant `homeassistant/select/bambubuddy_<id>/...`,
`homeassistant/sensor/bambubuddy_<id>/...` and
`bambubuddy/<id>/ams/...` topics if removing the feature. The existing
Telegram mapping file remains compatible. Restore the previous release if needed.
