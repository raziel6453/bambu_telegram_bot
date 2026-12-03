"""Optional MQTT bridge for Home Assistant; the bot owns the persisted mapping."""
import json
import logging
import os
import re
import ssl
import tempfile
import threading
import uuid
from pathlib import Path

log = logging.getLogger(__name__)


def bridge_id(data_dir):
    """Persist an opaque, installation-local identifier, never printer metadata."""
    path = Path(data_dir) / "ams_bridge_id"
    if path.exists():
        value = path.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", value):
            raise ValueError("Invalid AMS bridge identity")
        return value
    value = uuid.uuid4().hex
    fd, tmp = tempfile.mkstemp(prefix=".ams-identity-", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(value + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return value


def eligible_ids(spools):
    if not isinstance(spools, list):
        return None
    return sorted({s["id"] for s in spools if isinstance(s, dict)
                   and type(s.get("id")) is int and s["id"] > 0
                   and not s.get("archived")
                   and type(s.get("remaining_weight")) in (int, float)
                   and s["remaining_weight"] > 0})


class AMSHASync:
    def __init__(self, mqtt, options, identity, load, assign, inventory):
        self.load, self.assign, self.inventory = load, assign, inventory
        if not re.fullmatch(r"[a-f0-9]{32}", identity):
            raise ValueError("Invalid AMS bridge identity")
        host = options["ams_mqtt_host"].strip()
        tls = options.get("ams_mqtt_tls", False) is True
        # Explicit plaintext opt-in is restricted to the same-host HA add-on.
        if not tls and (host != "core-mosquitto" or options.get("ams_mqtt_allow_local_plaintext") is not True):
            raise ValueError("Use verified TLS or explicitly allow same-host Mosquitto plaintext")
        if not options.get("ams_mqtt_username") or not options.get("ams_mqtt_password"):
            raise ValueError("Private MQTT credentials are required")
        self.prefix = f"bambubuddy/{identity}/ams"
        self.discovery = f"homeassistant/select/bambubuddy_{identity}"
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
        if tls:
            # System trust store by default; optional private CA from existing /config access.
            ca_name = options.get("ams_mqtt_ca_file", "").strip()
            if ca_name and not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.pem", ca_name):
                raise ValueError("Invalid MQTT CA filename")
            context = ssl.create_default_context(cafile=f"/config/ams_mqtt_ca/{ca_name}" if ca_name else None)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.client.tls_set_context(context)
        self.client.will_set(self.prefix + "/availability", "offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.connect_async(host, int(options.get("ams_mqtt_port", 1883)), 60)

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
        # Exact subscriptions; QoS 0 commands are not queued for later replay.
        for slot in range(1, 5):
            client.subscribe(f"{self.prefix}/{slot}/set", qos=0)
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
            except Exception as exc:
                log.error("AMS HA inventory refresh failed (%s)", type(exc).__name__)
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
                    "optimistic": False, "qos": 0, "retain": False,
                    "icon": "mdi:printer-3d-nozzle",
                }
                if self.configs.get(slot) != config:
                    self.client.publish(f"{self.discovery}/slot_{slot}/config", json.dumps(config), qos=1, retain=True)
                    self.configs[slot] = config
                self.client.publish(base + "/state", str(mapping.get(str(slot - 1), 0)), qos=1, retain=True)

    def on_message(self, client, userdata, msg):
        if not self.connected or msg.retain or getattr(msg, "dup", False):
            return
        try:
            match = re.fullmatch(re.escape(self.prefix) + r"/([1-4])/set", msg.topic)
            if not match or len(msg.payload) > 10:
                return
            raw = msg.payload.decode("ascii")
            if not re.fullmatch(r"0|[1-9][0-9]{0,9}", raw):
                return
            slot = int(match.group(1))
            error = self.assign(slot, int(raw))
            # Never acknowledge a requested value unless it is persisted.
            self.publish_state()
            client.publish(self.prefix + "/result", json.dumps({
                "slot": slot, "spool_id": int(raw), "ok": not error, "error": error,
            }), qos=1, retain=True)
            if error:
                log.warning("AMS HA assignment rejected")
        except (UnicodeError, ValueError, TypeError):
            return
        except Exception as exc:
            log.error("AMS HA assignment failed (%s)", type(exc).__name__)
