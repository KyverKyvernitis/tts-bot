"""Prazo durante um find retido. Driver real e respostas BSON simuladas em loopback.

Requer pymongo, discord.py e psutil. Sem banco, credenciais ou Discord externos.
"""
from argparse import ArgumentParser
from copy import deepcopy
from pathlib import Path
from select import select
import socketserver
import struct
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time

from bson import BSON, Int64

sys.path.insert(0, str(Path(__file__).resolve().parent))
from supervised import ACTIONS, CLICKS, HELLO, READY, Lab, check, prepare


class LocalPanel(socketserver.StreamRequestHandler):
    def handle(self):
        while header := self.rfile.read(16):
            size, number, _, op = struct.unpack("<iiii", header)
            if not 16 < size <= 65536 or op not in (2004, 2013):
                return
            body = self.rfile.read(size - 16)
            start = body.index(b"\0", 4) + 9 if op == 2004 else 5
            command = BSON(body[start:]).decode()
            kind = next(iter(command)).lower()
            if kind in ("ismaster", "hello"):
                result = dict(ok=1.0, ismaster=True, isWritablePrimary=True, helloOk=True,
                              minWireVersion=0, maxWireVersion=21, maxBsonObjectSize=16777216,
                              maxMessageSizeBytes=48000000, maxWriteBatchSize=100000)
            elif kind == "find" and command["find"] == "settings" and command["$db"] == "lab":
                self.server.finds += 1
                if not self.server.release.is_set():
                    self.server.blocked.set()
                    if not self.server.release.wait(5):
                        return
                record = dict(guild_id=Int64(command["filter"]["guild_id"]), type="guild",
                              bot_prefix="_", dashboard_revision=7, dashboard_section_revisions={"tts": 7},
                              tts_enabled=True, tts_last_disabled_revision=0)
                result = dict(ok=1.0, cursor=dict(id=Int64(0), ns="lab.settings", firstBatch=[record]))
            else:
                result = dict(ok=0.0, errmsg="unsupported operation", code=59)
            prefix = struct.pack("<iqii", 0, 0, 0, 1) if op == 2004 else bytes(5)
            reply = prefix + BSON.encode(result)
            self.wfile.write(struct.pack("<iiii", 16 + len(reply), 1, number, 1 if op == 2004 else 2013)
                             + reply)


def exercise(lab, panel, durable):
    worker = lab.health()
    hello = deepcopy(HELLO)
    hello["frame"]["d"]["heartbeat_interval"] = 60000
    check.assertEqual(lab.ask(hello)["gateway"]["op"], 2)
    check.assertTrue(lab.ask(READY)["ready"])
    lab.access(CLICKS[0])
    lab.click(CLICKS[0])
    lab.expect_click(CLICKS[0], ACTIONS[0])
    before = panel.finds
    panel.release.clear()
    event = dict(CLICKS[0], event_id="102")
    start = time.monotonic()

    def until(ms):
        time.sleep(max(0, start + ms / 1000 - time.monotonic()))

    def duplicate():
        lab.click(event, ttl=250)
        check.assertEqual(lab.read(), dict(event_id="102", error="duplicate"))

    lab.click(event, ttl=250)
    check.assertTrue(panel.blocked.wait(.2))
    check.assertEqual(lab.ask({"frame": {"op": 1}})["gateway"], {"op": 1, "d": lab.seq})
    check.assertTrue(lab.ask({"frame": {"op": 11}})["ready"])
    until(35)
    duplicate()
    check.assertEqual(lab.read(), dict(event_id="102", error="expired"))
    elapsed = (time.monotonic() - start) * 1000
    check.assertTrue(240 <= elapsed < 500, elapsed)
    until(400)
    duplicate()
    until(700)
    check.assertEqual(panel.finds, before + 1)
    panel.release.set()
    duplicate()
    fresh = dict(event, event_id="103")
    lab.click(fresh)
    lab.expect_click(fresh, ACTIONS[0])
    check.assertEqual(lab.health(), worker)
    check.assertFalse(select([lab.process.stdout], [], [], .05)[0])
    print(f"journal={durable} expired={elapsed:.2f} ms · 3 duplicates · one find · same PID", flush=True)


def run(binary, named, durable):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), LocalPanel) as panel, \
            tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        prepare(root, "a")
        panel.daemon_threads = True
        panel.finds = 0
        panel.release, panel.blocked = Event(), Event()
        panel.release.set()
        thread = Thread(target=panel.serve_forever, args=(.05,), daemon=True)
        thread.start()
        args = [binary, "--port", str(panel.server_address[1])]
        if durable:
            args.extend(["--receipts", root / "journal"])
        args.extend(["--supervised" if named else "--supervised-pair", root, sys.executable, "a"])
        with subprocess.Popen(args, env={}, bufsize=0, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                exercise(Lab(proc), panel, durable)
                proc.stdin.close()
                check.assertEqual(proc.wait(timeout=8), 0)
                check.assertFalse(proc.stdout.read() or proc.stderr.read())
            finally:
                panel.release.set()
                if proc.poll() is None:
                    proc.kill()
                panel.shutdown()
                thread.join()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--named", action="store_true")
    options = parser.parse_args()
    for journal in (False, True):
        run(options.binary.resolve(strict=True), options.named, journal)
