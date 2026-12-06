"""End-to-end: real bot process, real Mosquitto brokers, simulated printer and Spoolman.

Needs mosquitto, mosquitto_passwd, openssl and the add-on requirements.
Ports are local only; the simulated printer must use 8883 because the bot does.
"""
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import paho.mqtt.client as mqtt

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "bambu_telegram_bot"
MOSQUITTO = shutil.which("mosquitto") or "/usr/sbin/mosquitto"
SERIAL = "TESTSERIAL"
PASSWORDS = {"bambubuddy": "bot-test-pw", "homeassistant": "ha-test-pw",
             "intruder": "other-test-pw", "bblp": "printer-code"}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(check, timeout=15, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for " + message)


def run(*args):
    subprocess.run(args, check=True, capture_output=True)


def make_ca(directory, name):
    key, crt = directory / f"{name}.key", directory / f"{name}.pem"
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-subj", f"/CN={name}", "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(key), "-out", str(crt))
    return key, crt


def make_server_cert(directory, ca_key, ca_crt):
    key, csr, crt, ext = (directory / n for n in ("server.key", "server.csr", "server.crt", "server.ext"))
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
        "-keyout", str(key), "-out", str(csr))
    ext.write_text("subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\n"
                   "keyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
                   "authorityKeyIdentifier=keyid\n")
    run("openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
        "-CAcreateserial", "-days", "2", "-extfile", str(ext), "-out", str(crt))
    return key, crt


class Broker:
    def __init__(self, directory, name, port, users, acl=None):
        self.port, self.log = port, directory / f"{name}.log"
        passwords = directory / f"{name}.passwd"
        for index, user in enumerate(users):
            run("mosquitto_passwd", *(["-c"] if index == 0 else []), "-b", str(passwords), user, PASSWORDS[user])
        lines = [f"listener {port} 127.0.0.1", "allow_anonymous false", *(["user root"] if os.geteuid() == 0 else []),
                 f"password_file {passwords}", "persistence false",
                 f"certfile {directory}/server.crt", f"keyfile {directory}/server.key"]
        if acl:
            path = directory / f"{name}.acl"
            path.write_text(acl)
            path.chmod(0o600)
            lines.append(f"acl_file {path}")
        self.config = directory / f"{name}.conf"
        self.config.write_text("\n".join(lines) + "\n")
        self.process = None

    def start(self):
        self.sink = self.log.open("a")
        self.process = subprocess.Popen([MOSQUITTO, "-c", str(self.config)],
                                        stdout=self.sink, stderr=subprocess.STDOUT)

        def listening():
            if self.process.poll() is not None:
                raise AssertionError(self.log.read_text())
            with socket.socket() as s:
                return s.connect_ex(("127.0.0.1", self.port)) == 0
        wait_for(listening, message="broker")

    def stop(self):
        if self.process:
            self.process.terminate()
            self.process.wait(10)
            self.sink.close()
            self.process = None


def client(user, port, ca=None):
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1)
    c.username_pw_set(user, PASSWORDS[user])
    if ca:
        c.tls_set_context(ssl.create_default_context(cafile=str(ca)))
    else:  # test double talking to the simulated printer only
        c.tls_set(cert_reqs=ssl.CERT_NONE)
        c.tls_insecure_set(True)
    c.reconnect_delay_set(1, 1)
    return c


class Printer:
    """Delta-reporting printer: gcode_state only on change or pushall."""
    def __init__(self):
        self.state, self.answers, self.pushalls = "IDLE", True, 0
        self.client = client("bblp", 8883)
        self.client.on_connect = lambda c, *a: c.subscribe(f"device/{SERIAL}/request")
        self.client.on_message = self.request
        self.client.connect_async("localhost", 8883)
        self.client.loop_start()

    def report(self, **fields):
        self.client.publish(f"device/{SERIAL}/report", json.dumps({"print": fields}), qos=1)

    def set(self, state, **fields):
        self.state = state
        self.report(gcode_state=state, **fields)

    def request(self, c, u, msg):
        if b"pushall" in msg.payload:
            self.pushalls += 1
            if self.answers:
                self.report(gcode_state=self.state, mc_percent=0, tray_now="1")


class Spoolman:
    def __init__(self):
        self.up, self.uses = True, []
        self.spools = [{"id": i, "remaining_weight": 500, "filament": {"name": f"Test {i}"}}
                       for i in (41, 42, 43, 44, 45)]
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, data):
                self.send_response(200 if outer.up else 503)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                tail = self.path.rsplit("/", 1)[-1]
                self.send(next(s for s in outer.spools if s["id"] == int(tail)) if tail.isdigit() else outer.spools)

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.uses.append((self.path, body))
                self.send({})

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, address):
                pass  # the bot is killed mid-request by restart scenarios

        self.server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


class HomeAssistant:
    def __init__(self, port, ca):
        self.topics, self.log, self.connected = {}, [], threading.Event()
        self.client = client("homeassistant", port, ca)

        def connected(c, *a):
            c.subscribe([("bambubuddy/#", 1), ("homeassistant/#", 1)])
            self.connected.set()

        def message(c, u, m):
            self.topics[m.topic] = m.payload.decode()
            self.log.append((m.topic, m.payload.decode()))
        self.client.on_connect, self.client.on_message = connected, message
        self.client.connect_async("localhost", port)
        self.client.loop_start()


class EndToEnd(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.data = self.dir / "data"
        self.certs = self.dir / "certs"
        self.data.mkdir()
        self.certs.mkdir()
        ca_key, self.ca = make_ca(self.dir, "test-ca")
        make_ca(self.certs, "wrong-ca")
        shutil.copy(self.ca, self.certs / "test-ca.pem")
        make_server_cert(self.dir, ca_key, self.ca)
        self.identity = "0123456789abcdef" * 2
        (self.data / "ams_bridge_id").write_text(self.identity + "\n")
        self.prefix = f"bambubuddy/{self.identity}/ams"
        self.printer_broker = Broker(self.dir, "printer", 8883, ["bblp"])
        self.broker = Broker(self.dir, "ha", free_port(), ["bambubuddy", "homeassistant", "intruder"], self.acl())
        self.printer_broker.start()
        self.addCleanup(self.printer_broker.stop)
        self.addCleanup(self.broker.stop)
        self.spoolman = Spoolman()
        self.addCleanup(self.spoolman.server.shutdown)
        self.printer = Printer()
        self.addCleanup(self.printer.client.loop_stop)
        self.process = None
        self.addCleanup(self.stop_bot)

    def acl(self):
        """Both ACL blocks are the documented templates, read from the docs."""
        docs = (HERE.parents[1] / "docs" / "ams-ha-sync.md").read_text()
        blocks = [docs.split(f"<!-- {name}-start -->")[1].split(f"<!-- {name}-end -->")[0]
                  for name in ("acl", "acl-others")]
        text = "\n".join(blocks).replace("```text", "").replace("```", "")
        return text.replace("<id>", self.identity).replace("YOUR_OTHER_LOGIN", "intruder")

    # ── helpers ────────────────────────────────────────────────────────────
    def start_ha(self):
        self.ha = HomeAssistant(self.broker.port, self.ca)
        self.addCleanup(self.ha.client.loop_stop)
        self.assertTrue(self.ha.connected.wait(10))

    def start_bot(self, fresh=60, **overrides):
        options = {"printer_ip": "localhost", "printer_serial": SERIAL,
                   "printer_password": PASSWORDS["bblp"], "telegram_token": "1:test",
                   "telegram_chat_id": "123", "spoolman_url": self.spoolman.url, "language": "en",
                   "ams_mqtt_host": "localhost", "ams_mqtt_port": self.broker.port,
                   "ams_mqtt_username": "bambubuddy", "ams_mqtt_password": PASSWORDS["bambubuddy"],
                   "ams_mqtt_tls": True, "ams_mqtt_ca_file": "test-ca.pem"}
        options.update(overrides)
        (self.data / "options.json").write_text(json.dumps(options))
        env = dict(os.environ, BOT_SOURCE=str(SOURCE), CA_DIR=str(self.certs),
                   GCODE_FRESH_SECONDS=str(fresh), PYTHONDONTWRITEBYTECODE="1")
        self.output = queue.Queue()
        self.bot_log = []
        self.process = subprocess.Popen([sys.executable, str(HERE / "bot_harness.py")], cwd=self.data,
                                        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True)

        def read(stream, out, log):
            for line in stream:
                log.append(line)
                if line.startswith("TG "):
                    out.put(json.loads(line[3:]))
        self.reader = threading.Thread(target=read, args=(self.process.stdout, self.output, self.bot_log),
                                       daemon=True)
        self.reader.start()
        self.expect("connected", timeout=25)
        time.sleep(2.5)  # initial pushall

    def stop_bot(self):
        if self.process:
            self.process.kill()
            self.process.wait(10)
            self.process.stdin.close()
            self.reader.join(5)
            self.process.stdout.close()
            self.process = None

    def expect(self, text, timeout=15):
        seen = []

        def found():
            while not self.output.empty():
                seen.append(self.output.get())
            return any(text.lower() in s.lower() for s in seen)
        try:
            wait_for(found, timeout, f"Telegram text {text!r}")
        except AssertionError as error:
            raise AssertionError(f"{error}; saw {seen}; log: {''.join(self.bot_log[-30:])}")

    def telegram(self, text, reply):
        while not self.output.empty():
            self.output.get()
        self.process.stdin.write(text + "\n")
        self.process.stdin.flush()
        self.expect(reply)

    def mapping(self):
        path = self.data / "spoolman_mapping.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def ready(self):
        wait_for(lambda: self.ha.topics.get(self.prefix + "/availability") == "online"
                 and '"41"' in self.ha.topics.get(
                     f"homeassistant/select/bambubuddy_{self.identity}/slot_1/config", ""),
                 25, "bridge discovery")

    def command(self, slot, value):
        """Publish as HA does and return the bot's acknowledgement."""
        before = len(self.ha.log)
        self.ha.client.publish(f"{self.prefix}/{slot}/set", str(value), qos=1).wait_for_publish(5)
        return wait_for(lambda: next((json.loads(p) for t, p in self.ha.log[before:]
                                      if t == self.prefix + "/result"), None), message="result")

    def slot(self, number, value):
        wait_for(lambda: self.ha.topics.get(f"{self.prefix}/{number}/state") == str(value),
                 message=f"slot {number} = {value}")

    def full_start(self, **kwargs):
        self.broker.start()
        self.start_ha()
        self.start_bot(**kwargs)
        self.ready()

    # ── scenarios ──────────────────────────────────────────────────────────
    def test_sync_both_directions_duplicates_unassign_and_restart(self):
        (self.data / "spoolman_mapping.json").write_text('{"0": 41}')  # existing install
        self.full_start()
        self.slot(1, 41)
        self.telegram("/map 2 42", "mapped to Slot 2")
        self.slot(2, 42)
        self.assertTrue(self.command(3, 43)["ok"])
        self.slot(3, 43)
        # An assignment made in Home Assistant reminds in Telegram to set the
        # printer's own slot in Bambu Handy (the simulated slot is not set).
        self.expect("Also set it in Bambu Handy")
        self.assertEqual(self.mapping(), {"0": 41, "1": 42, "2": 43})
        self.telegram("/map 4 43", "already assigned")
        self.assertFalse(self.command(4, 42)["ok"])
        self.slot(4, 0)
        self.assertFalse(self.command(4, 999)["ok"])
        self.assertTrue(self.command(2, 0)["ok"])
        self.slot(2, 0)
        self.telegram("/map 3 0", "unassigned")
        self.slot(3, 0)
        self.stop_bot()
        # The broker marks the dead bot unavailable through its last will.
        wait_for(lambda: self.ha.topics.get(self.prefix + "/availability") == "offline", message="will")
        # A retained command left on the broker must not be replayed.
        self.ha.client.publish(self.prefix + "/4/set", "44", qos=1, retain=True).wait_for_publish(5)
        self.start_bot()
        self.ready()
        time.sleep(1)
        self.assertEqual(self.mapping(), {"0": 41})
        self.slot(1, 41)
        self.assertNotIn(PASSWORDS["bambubuddy"], "".join(self.bot_log))
        self.assertNotIn(SERIAL, "".join(self.bot_log))

    def test_simultaneous_requests_assign_a_spool_once(self):
        self.full_start()
        for slot in (1, 2, 3):
            self.ha.client.publish(f"{self.prefix}/{slot}/set", "45", qos=1)
        self.process.stdin.write("/map 4 45\n")
        self.process.stdin.flush()
        wait_for(lambda: sum(t == self.prefix + "/result" for t, _ in self.ha.log) >= 3, message="results")
        time.sleep(1)
        self.assertEqual(list(self.mapping().values()), [45])

    def test_printer_states_staleness_and_offline(self):
        self.full_start(fresh=2)
        time.sleep(3)  # idle printer sends only deltas
        self.printer.report(wifi_signal="-40dBm")
        before = self.printer.pushalls
        self.assertTrue(self.command(1, 41)["ok"])
        self.assertGreater(self.printer.pushalls, before)
        for state in ("PREPARE", "RUNNING", "PAUSE"):
            self.printer.set(state)
            time.sleep(0.5)
            self.assertFalse(self.command(2, 42)["ok"], state)
            self.telegram("/map 1 0", "Cannot change mapping")
        self.printer.set("IDLE")
        time.sleep(0.5)
        self.printer.answers = False
        time.sleep(3)
        self.assertFalse(self.command(2, 42)["ok"])
        self.printer.answers = True
        self.assertTrue(self.command(2, 42)["ok"])
        self.printer_broker.stop()
        time.sleep(1)
        self.assertFalse(self.command(3, 43)["ok"])
        self.printer_broker.start()
        wait_for(lambda: self.command(3, 43)["ok"], 45, "printer reconnect")

    def test_completion_deducts_from_the_assigned_spool(self):
        self.full_start()
        self.assertTrue(self.command(2, 42)["ok"])
        self.printer.set("RUNNING", subtask_name="part", tray_now="1", ams={"tray_now": "1"})
        time.sleep(6)
        self.assertFalse(self.command(2, 43)["ok"])
        self.printer.set("FINISH", print_weight=12.5)
        wait_for(lambda: self.spoolman.uses, 20, "deduction")
        time.sleep(1)
        self.assertEqual(self.spoolman.uses, [("/api/v1/spool/42/use", {"use_weight": 12.5})])
        self.assertTrue(self.command(2, 43)["ok"])

    def test_spoolman_outage_corrupt_file_and_malformed_commands(self):
        self.full_start()
        self.spoolman.up = False
        self.assertIn("Spoolman", self.command(1, 41)["error"])
        self.spoolman.up = True
        for topic, payload in ((self.prefix + "/9/set", "41"), (self.prefix + "/1/set", "41; x"),
                               (self.prefix + "/1/set", "-1"), (self.prefix + "/1/set", "9" * 5000)):
            self.ha.client.publish(topic, payload, qos=1)
        time.sleep(1)
        self.assertEqual(self.mapping(), {})
        self.assertIsNone(self.process.poll())
        path = self.data / "spoolman_mapping.json"
        path.write_text("{broken")
        wait_for(lambda: self.ha.topics[self.prefix + "/availability"] == "offline", message="unavailable")
        self.telegram("/map 1 41", "Could not save")
        self.assertEqual(path.read_text(), "{broken")
        path.write_text('{"0": 44}')
        self.slot(1, 44)
        wait_for(lambda: self.ha.topics[self.prefix + "/availability"] == "online", message="recovered")

    def test_broker_starts_late_and_restarts(self):
        self.start_bot()  # broker still down: the bot itself keeps working
        self.telegram("/map 1 41", "mapped to Slot 1")
        self.broker.start()
        self.start_ha()
        self.ready()
        self.slot(1, 41)
        self.broker.stop()  # no persistence: all retained data is lost
        self.telegram("/map 2 42", "mapped to Slot 2")
        self.ha.topics.clear()
        self.broker.start()
        self.ready()
        self.slot(2, 42)
        wait_for(lambda: self.ha.client.is_connected(), message="HA reconnect")
        time.sleep(1)
        self.assertTrue(self.command(3, 43)["ok"])

    def test_other_broker_users_cannot_command_or_spoof(self):
        self.full_start()
        intruder = client("intruder", self.broker.port, self.ca)
        seen = []
        intruder.on_connect = lambda c, *a: c.subscribe("bambubuddy/#")
        intruder.on_message = lambda c, u, m: seen.append(m.topic)
        intruder.connect("localhost", self.broker.port)
        intruder.loop_start()
        self.addCleanup(intruder.loop_stop)
        time.sleep(0.5)
        intruder.publish(self.prefix + "/1/set", "41", qos=1)
        intruder.publish(self.prefix + "/1/state", "45", qos=1, retain=True)
        time.sleep(1.5)
        self.assertEqual((self.mapping(), seen), ({}, []))
        unrelated = []
        intruder.on_message = lambda c, u, m: unrelated.append(m.topic)
        intruder.subscribe("other/#")
        time.sleep(0.5)
        intruder.publish("other/device", "still works", qos=1)
        wait_for(lambda: unrelated, message="unrelated topics unaffected")
        self.assertNotEqual(self.ha.topics.get(self.prefix + "/1/state"), "45")

    def test_tls_rejects_wrong_ca_and_wrong_hostname(self):
        self.broker.start()
        self.start_ha()
        for overrides in ({"ams_mqtt_ca_file": "wrong-ca.pem"}, {"ams_mqtt_ca_file": ""},
                          {"ams_mqtt_host": "127.0.0.1"}):
            self.start_bot(**overrides)
            time.sleep(2)
            self.assertNotIn(self.prefix + "/availability", self.ha.topics, overrides)
            self.assertIn("TLS verification", "".join(self.bot_log), overrides)
            self.stop_bot()

    def test_wrong_password_is_refused(self):
        self.broker.start()
        self.start_ha()
        self.start_bot(ams_mqtt_password="incorrect")
        time.sleep(2)
        self.assertNotIn(self.prefix + "/availability", self.ha.topics)
        self.telegram("/map 1 41", "mapped to Slot 1")

    def test_mqtt_sync_disabled_keeps_telegram_mapping(self):
        self.start_bot(ams_mqtt_host="")
        self.telegram("/map 1 41", "mapped to Slot 1")
        self.telegram("/map 1 0", "unassigned")
        self.assertEqual(self.mapping(), {})


if __name__ == "__main__":
    unittest.main()
