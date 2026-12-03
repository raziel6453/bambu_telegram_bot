"""Optional MQTT bridge for Home Assistant; the bot owns the persisted mapping."""
import json
import logging
import queue
import re
import ssl
import threading
import time
import uuid
from pathlib import Path

from mapping_store import write_json_atomic

log = logging.getLogger(__name__)

# Only a public CA certificate belongs here; the add-on mounts /share read-only.
CA_DIR = "/share/ams_mqtt_ca"
REFRESH_SECONDS = 30
MAX_PENDING_COMMANDS = 8


def bridge_id(data_dir):
    """Persist an opaque, installation-local identifier, never printer metadata."""
    path = Path(data_dir) / "ams_bridge_id"
    if path.exists():
        value = path.read_text(encoding="utf-8").strip().strip('"')
    else:
        value = uuid.uuid4().hex
        write_json_atomic(path, value)
    if not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError("Invalid AMS bridge identity")
    return value


def eligible_ids(spools):
    if not isinstance(spools, list):
        return None
    return sorted({s["id"] for s in spools if isinstance(s, dict)
                   and type(s.get("id")) is int and s["id"] > 0
                   and not s.get("archived")
                   and type(s.get("remaining_weight")) in (int, float)
                   and s["remaining_weight"] > 0})


def _spool_number(value):
    """Mapping values are integers; tolerate digit strings from hand edits."""
    if type(value) is str and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and value > 0 else 0


class AMSHASync:
    def __init__(self, mqtt, options, identity, load, assign, inventory):
        """load() must raise on a damaged mapping; assign() returns an error or None."""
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
        self.identity = identity
        self.prefix = f"bambubuddy/{identity}/ams"
        self.discovery = f"homeassistant/select/bambubuddy_{identity}"
        self.result_discovery = f"homeassistant/sensor/bambubuddy_{identity}/ams_result/config"
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.RLock()
        self.commands = queue.Queue(maxsize=MAX_PENDING_COMMANDS)
        self.threads = []
        self.ids = []
        self.configs = {}
        self.connected = False
        self.sequence = 0
        try:
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1)
        except AttributeError:
            self.client = mqtt.Client()
        self.client.username_pw_set(options["ams_mqtt_username"], options["ams_mqtt_password"])
        if tls:
            # System trust store by default; optional private CA.
            ca_name = (options.get("ams_mqtt_ca_file") or "").strip()
            if ca_name and not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.pem", ca_name):
                raise ValueError("Invalid MQTT CA filename")
            context = ssl.create_default_context(cafile=f"{CA_DIR}/{ca_name}" if ca_name else None)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.client.tls_set_context(context)
        self.client.will_set(self.prefix + "/availability", "offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_connect_fail = self.on_connect_fail
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.connect_async(host, int(options.get("ams_mqtt_port") or 1883), 60)

    def start(self):
        self.client.loop_start()
        # Assignments can wait on Spoolman and the printer, so they must not run
        # on the MQTT network thread.
        for target in (self.refresh_loop, self.command_loop):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self.threads.append(thread)

    def close(self):
        self.stop.set()
        self.wake.set()
        try:
            if self.connected:
                self.client.publish(self.prefix + "/availability", "offline",
                                    qos=1, retain=True).wait_for_publish(timeout=2)
        except (RuntimeError, ValueError):
            log.warning("AMS HA could not announce shutdown")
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
        client.publish(self.result_discovery, json.dumps({
            "name": "AMS assignment result",
            "unique_id": self.prefix.replace("/", "_") + "_result",
            "default_entity_id": "sensor.bambubuddy_ams_assignment_result",
            "state_topic": self.prefix + "/result",
            "value_template": "{{ 'OK' if value_json.ok else 'Rejected' }}",
            "json_attributes_topic": self.prefix + "/result",
            "availability_topic": self.prefix + "/availability",
            "icon": "mdi:information-outline",
            "device": self._device(),
        }), qos=1, retain=True)
        self.publish_state()
        self.wake.set()
        log.info("AMS HA MQTT connected (id %s)", self.identity)

    def on_connect_fail(self, client, userdata):
        log.warning("AMS HA MQTT connection failed (network or TLS verification); retrying")

    def on_disconnect(self, client, userdata, rc):
        with self.lock:
            self.connected = False
        if rc != 0 and not self.stop.is_set():
            log.warning("AMS HA MQTT disconnected; reconnecting")

    def refresh_loop(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if self.connected:
                    self.refresh()
            except Exception as exc:
                log.error("AMS HA inventory refresh failed (%s)", type(exc).__name__)
            self.wake.wait(REFRESH_SECONDS)

    def refresh(self):
        ids = eligible_ids(self.inventory())
        with self.lock:
            if ids is not None:
                self.ids = ids
        self.publish_state()

    def _device(self):
        return {"identifiers": [f"bambubuddy_{self.identity}"], "name": "BambuBuddy"}

    def publish_state(self):
        # Mapping reads are atomic file reads, not calls into the printer lock.
        with self.lock:
            if not self.connected:
                return
            try:
                raw = self.load()
            except (OSError, ValueError):
                # Never present a damaged mapping as "everything unassigned".
                log.error("AMS HA cannot read the spool mapping; selectors marked unavailable")
                self.client.publish(self.prefix + "/availability", "offline", qos=1, retain=True)
                return
            mapping = [_spool_number(raw.get(str(i))) for i in range(4)]
            options = ["0"] + [str(i) for i in sorted(set(self.ids) | {i for i in mapping if i})]
            for slot in range(1, 5):
                base = f"{self.prefix}/{slot}"
                config = {
                    "name": f"AMS slot {slot} spool", "unique_id": f"{self.prefix.replace('/', '_')}_{slot}",
                    "default_entity_id": f"select.bambubuddy_ams_slot_{slot}_spool",
                    "command_topic": base + "/set", "state_topic": base + "/state",
                    "availability_topic": self.prefix + "/availability", "options": options,
                    "optimistic": False, "qos": 0, "retain": False,
                    "icon": "mdi:printer-3d-nozzle", "device": self._device(),
                }
                if self.configs.get(slot) != config:
                    self.client.publish(f"{self.discovery}/slot_{slot}/config", json.dumps(config), qos=1, retain=True)
                    self.configs[slot] = config
                self.client.publish(base + "/state", str(mapping[slot - 1]), qos=1, retain=True)
            self.client.publish(self.prefix + "/availability", "online", qos=1, retain=True)

    def on_message(self, client, userdata, msg):
        """Validate on the network thread, then queue for the command worker."""
        if not self.connected or msg.retain or getattr(msg, "dup", False):
            return
        match = re.fullmatch(re.escape(self.prefix) + r"/([1-4])/set", msg.topic)
        if not match or len(msg.payload) > 10 or not re.fullmatch(rb"0|[1-9][0-9]{0,9}", msg.payload):
            log.warning("AMS HA ignored a malformed command")
            return
        try:
            self.commands.put_nowait((int(match.group(1)), int(msg.payload)))
        except queue.Full:
            log.warning("AMS HA command queue full; command dropped")
            self.publish_result(int(match.group(1)), int(msg.payload),
                                "Too many pending requests; please retry.")

    def command_loop(self):
        while not self.stop.is_set():
            try:
                command = self.commands.get(timeout=0.5)
            except queue.Empty:
                continue
            self.handle_command(*command)

    def handle_command(self, slot, spool_id):
        try:
            error = self.assign(slot, spool_id)
        except Exception as exc:
            log.error("AMS HA assignment failed (%s)", type(exc).__name__)
            error = "Assignment failed; check the BambuBuddy log."
        # Never acknowledge a requested value unless it is persisted.
        self.publish_state()
        self.publish_result(slot, spool_id, error)
        if error:
            log.warning("AMS HA assignment rejected")

    def publish_result(self, slot, spool_id, error):
        with self.lock:
            # Unique per request so identical consecutive rejections still change.
            self.sequence = max(self.sequence + 1, time.time_ns() // 1_000_000)
            self.client.publish(self.prefix + "/result", json.dumps({
                "slot": slot, "spool_id": spool_id, "ok": not error, "error": error,
                "sequence": self.sequence,
            }), qos=1, retain=True)
