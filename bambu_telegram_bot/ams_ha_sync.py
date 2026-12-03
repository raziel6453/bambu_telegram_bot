"""Optional MQTT bridge for Home Assistant; the bot owns the persisted mapping."""
import json
import logging
import threading

log = logging.getLogger(__name__)


def eligible_ids(spools):
    if not isinstance(spools, list):
        return None
    return sorted({s["id"] for s in spools if isinstance(s, dict)
                   and type(s.get("id")) is int and s["id"] > 0
                   and not s.get("archived")
                   and type(s.get("remaining_weight")) in (int, float)
                   and s["remaining_weight"] > 0})


class AMSHASync:
    def __init__(self, mqtt, options, serial, load, assign, inventory):
        self.load, self.assign, self.inventory = load, assign, inventory
        self.prefix = f"bambubuddy/{serial}/ams"
        self.discovery = f"homeassistant/select/bambubuddy_{serial}"
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.ids = []
        self.configs = {}
        self.connected = False
        try:
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1)
        except AttributeError:
            self.client = mqtt.Client()
        self.client.username_pw_set(options["ams_mqtt_username"], options["ams_mqtt_password"])
        self.client.will_set(self.prefix + "/availability", "offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.connect_async(options["ams_mqtt_host"], int(options.get("ams_mqtt_port", 1883)), 60)

    def start(self):
        self.client.loop_start()
        self.worker = threading.Thread(target=self.refresh_loop, daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        if self.connected:
            self.client.publish(self.prefix + "/availability", "offline", qos=1, retain=True).wait_for_publish(timeout=2)
        self.client.disconnect()
        self.client.loop_stop()

    def on_connect(self, client, userdata, flags, rc):
        if rc != 0:
            log.warning("AMS HA MQTT connection rejected: %s", rc)
            return
        with self.lock:
            self.connected = True
            self.configs.clear()
        client.subscribe(self.prefix + "/+/set", qos=1)
        client.publish(f"homeassistant/sensor/bambubuddy_{self.prefix.split('/')[1]}/ams_result/config",
                       json.dumps({"name": "AMS assignment result",
                                   "unique_id": self.prefix.replace("/", "_") + "_result",
                                   "state_topic": self.prefix + "/result",
                                   "value_template": "{{ 'OK' if value_json.ok else 'Rejected' }}",
                                   "json_attributes_topic": self.prefix + "/result",
                                   "availability_topic": self.prefix + "/availability",
                                   "icon": "mdi:information-outline"}), qos=1, retain=True)
        client.publish(self.prefix + "/availability", "online", qos=1, retain=True)
        self.publish_state()

    def on_disconnect(self, client, userdata, rc):
        with self.lock:
            self.connected = False

    def refresh_loop(self):
        while not self.stop.is_set():
            try:
                if self.connected:
                    ids = eligible_ids(self.inventory())
                    with self.lock:
                        if ids is not None:
                            self.ids = ids
                    self.publish_state()
            except Exception:
                log.exception("AMS HA inventory refresh failed")
            self.stop.wait(30)

    def publish_state(self):
        # Mapping reads are atomic file reads, not calls into the printer lock.
        with self.lock:
            if not self.connected:
                return
            mapping = self.load()
            options = ["0"] + [str(i) for i in sorted(set(self.ids) |
                       {i for i in mapping.values() if type(i) is int and i > 0})]
            for slot in range(1, 5):
                base = f"{self.prefix}/{slot}"
                config = {
                    "name": f"AMS slot {slot} spool", "unique_id": f"{self.prefix.replace('/', '_')}_{slot}",
                    "command_topic": base + "/set", "state_topic": base + "/state",
                    "availability_topic": self.prefix + "/availability", "options": options,
                    "optimistic": False, "qos": 1, "retain": False,
                    "icon": "mdi:printer-3d-nozzle",
                }
                if self.configs.get(slot) != config:
                    self.client.publish(f"{self.discovery}/slot_{slot}/config", json.dumps(config), qos=1, retain=True)
                    self.configs[slot] = config
                self.client.publish(base + "/state", str(mapping.get(str(slot - 1), 0)), qos=1, retain=True)

    def on_message(self, client, userdata, msg):
        if msg.retain:
            return
        try:
            slot = int(msg.topic.split("/")[-2])
            raw = msg.payload.decode("ascii")
            if not 1 <= slot <= 4 or not raw.isdecimal() or len(raw) > 10:
                return
            error = self.assign(slot, int(raw))
            # Never acknowledge a requested value unless it is persisted.
            self.publish_state()
            client.publish(self.prefix + "/result", json.dumps({
                "slot": slot, "spool_id": int(raw), "ok": not error, "error": error,
            }), qos=1, retain=True)
            if error:
                log.warning("AMS HA assignment rejected: %s", error)
        except Exception:
            log.exception("AMS HA assignment failed")
