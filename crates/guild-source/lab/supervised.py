"""Gateway + supervisor Rust + cog de feedback original, sem login.
Use o binário hybrid-gateway e opcionalmente --named ou --port PORTA_DO_LAB.
"""
from argparse import ArgumentParser
from copy import deepcopy
import json
from pathlib import Path
from select import select
import subprocess
import sys
import tempfile
import time
from unittest import TestCase

import psutil

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "bot/tests"))
from legacy_supervisor import ACTIONS, CLICKS, prepare

check = TestCase()
HELLO, READY, ACCESS, PING, CLICK, SLASH = [
    json.loads(row) for row in (HERE / "hybrid.ndjson").read_bytes().splitlines()
]


class Lab:
    def __init__(self, process):
        self.process = process
        self.seq = 1

    def send(self, row):
        self.process.stdin.write(json.dumps(row).encode() + b"\n")

    def read(self):
        check.assertTrue(select([self.process.stdout], [], [], 8)[0], "sem resposta")
        line = self.process.stdout.readline()
        check.assertTrue(line, self.process.poll())
        result = json.loads(line)
        check.assertNotIn("request", result)
        return result

    def ask(self, row):
        self.send(row)
        return self.read()

    def health(self, previous=None):
        until = time.monotonic() + 6
        while True:
            reply = self.ask({"supervisor": "status"})["supervisor"]
            check.assertEqual(reply["core_pid"], self.process.pid)
            if reply["worker_ready"] and reply["worker_pid"] != previous:
                return reply["worker_pid"]
            check.assertLess(time.monotonic(), until, reply)
            time.sleep(.04)

    def dispatch(self, row, event_id):
        self.seq += 1
        row = deepcopy(row)
        row["frame"]["s"] = self.seq
        row["frame"]["d"]["id"] = str(event_id)
        self.send(row)

    def access(self, event):
        cache = dict(ACCESS["cache"], guild_id=event["guild_id"], channel_id=event["channel_id"],
                     actor_id=event["actor_id"], manage_threads=event["can_manage"],
                     card=dict(message_id=event["message_id"], protocol=event["protocol"]))
        check.assertEqual(self.ask({"cache": cache}), {"cached": True})

    def click(self, event, ttl=1500):
        row = deepcopy(CLICK)
        row["ttl_ms"] = ttl
        data = row["frame"]["d"]
        data.update(guild_id=event["guild_id"], channel_id=event["channel_id"])
        data["member"]["user"]["id"] = event["actor_id"]
        data["message"]["id"] = event["message_id"]
        data["data"]["custom_id"] = "feedback:resolve:" + event["protocol"]
        self.dispatch(row, event["event_id"])

    def expect_click(self, event, action):
        check.assertEqual(self.read(), dict(event_id=event["event_id"], result=dict(
            route="feedback", action=action, protocol=event["protocol"], ephemeral=True,
            actor_id=event["actor_id"], guild_id=event["guild_id"], channel_id=event["channel_id"])))

    def ping(self, number, slash=True):
        self.dispatch(SLASH if slash else PING, number)
        reply = self.read()
        check.assertEqual(reply["event_id"], str(number))
        check.assertEqual(reply["result"]["route"], "ping")
        check.assertEqual(reply["result"]["ephemeral"], slash)
        check.assertEqual(len(reply["result"]["actions"]), 2)

    def exercise(self):
        workers = [self.health()]
        hello = deepcopy(HELLO)
        hello["frame"]["d"]["heartbeat_interval"] = 60_000
        check.assertEqual(self.ask(hello)["gateway"]["op"], 2)
        check.assertTrue(self.ask(READY)["ready"])
        check.assertTrue(self.ask(ACCESS)["cached"])
        self.ping(100, slash=False)
        for event, action in zip(CLICKS, ACTIONS, strict=True):
            self.access(event)
            self.click(event)
            self.expect_click(event, action)
            self.click(event)
            check.assertEqual(self.read(), dict(event_id=event["event_id"], error="duplicate"))
        check.assertEqual(self.health(), workers[0])
        check.assertEqual(self.ask({"reply_for": "101", "line": "{}\n"}),
                          {"error": "external_reply_disabled"})

        self.access(CLICKS[0])
        child = psutil.Process(workers[0])
        check.assertEqual(child.ppid(), self.process.pid)
        child.suspend()
        try:
            self.click(dict(CLICKS[0], event_id="110"))
            self.ping(111)
            beat = self.ask({"frame": {"op": 1}})
            check.assertEqual(beat["gateway"], {"op": 1, "d": self.seq})
            check.assertTrue(self.ask({"frame": {"op": 11}})["ready"])
            self.access(dict(CLICKS[0], can_manage=False))
        finally:
            child.resume()
        check.assertEqual(self.read(), {"event_id": "110", "error": "revoked"})
        self.access(CLICKS[0])
        child.kill()
        workers.append(self.health(workers[0]))

        times = {}
        for i, action in enumerate(("apply", "rollback", "redo")):
            change = {"action": action}
            if not i:
                change["release"] = "b"
            job = dict(operation_id=f"gateway-{i}", expected_generation=i, change=change)
            self.send({"supervisor": {"update": job}})
            self.ping(120 + i)
            reply = self.read()["supervisor"]
            check.assertTrue(reply["ok"], reply)
            check.assertEqual(reply["core_pid"], self.process.pid)
            check.assertEqual(reply["active"], ("b", "a", "b")[i])
            check.assertEqual(reply["generation"], i + 1)
            check.assertNotIn(reply["worker_pid"], workers)
            workers.append(reply["worker_pid"])
            times[action] = reply["elapsed_us"]
            replay = self.ask({"supervisor": {"update": job}})["supervisor"]
            check.assertTrue(replay["result"]["replayed"])
            check.assertEqual(replay["worker_pid"], workers[-1])
            self.click(CLICKS[0])
            check.assertEqual(self.read(), dict(event_id="101", error="duplicate"))
            event = dict(CLICKS[0], event_id=str(130 + i))
            self.click(event)
            self.expect_click(event, ACTIONS[0])

        # A barreira de atualização vai durar pelo menos 700 ms. Um pedido
        # com 250 ms deve vencer na recepção mesmo com o supervisor ocupado.
        slow = dict(operation_id="slow", expected_generation=3, change=dict(action="apply", release="slow"))
        self.send({"supervisor": {"update": slow}})
        short = dict(CLICKS[0], event_id="150")
        start = time.monotonic()
        self.click(short, ttl=250)
        self.ping(151)
        check.assertEqual(self.read(), {"event_id": "150", "error": "expired"})
        waited = time.monotonic() - start
        check.assertTrue(.21 <= waited < .55, waited)
        self.click(short)
        check.assertEqual(self.read(), {"event_id": "150", "error": "duplicate"})
        applied = self.read()["supervisor"]
        check.assertTrue(applied["ok"], applied)
        check.assertEqual(applied["active"], "slow")
        check.assertEqual(applied["core_pid"], self.process.pid)
        check.assertGreaterEqual(applied["elapsed_us"], 700000)
        workers.append(applied["worker_pid"])
        event = dict(CLICKS[0], event_id="152")
        self.click(event)
        self.expect_click(event, ACTIONS[0])
        self.process.stdin.close()
        check.assertEqual(self.process.wait(timeout=8), 0)
        check.assertFalse(self.process.stdout.read() or self.process.stderr.read())
        print(json.dumps(dict(core=self.process.pid, workers=workers, clicks=len(CLICKS),
                              updates_us=times, revoked=1, pings=6, duplicates=12,
                              expired_ms=round(waited * 1000, 2))))


def run(args):
    with tempfile.TemporaryDirectory(prefix="gateway-") as tmp:
        root = Path(tmp)
        for release in ("a", "b", "slow"):
            prepare(root, release)
        with (root / "releases/slow/cogs/feedback/views.py").open("a", encoding="utf-8") as fixture:
            fixture.write("\nimport time\ntime.sleep(.7)\n")
        source = ["--port", str(args.port)] if args.port is not None else ["--fixture"]
        mode = "--supervised" if args.named else "--supervised-pair"
        cmd = [args.binary.resolve(strict=True), *source, mode, root, sys.executable, "a"]
        with subprocess.Popen(cmd, bufsize=0, env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            try:
                Lab(process).exercise()
            finally:
                if process.poll() is None:
                    process.kill()
        check.assertFalse((root / "feedback.sock").exists())


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--named", action="store_true")
    parser.add_argument("--port", type=int)
    run(parser.parse_args())
