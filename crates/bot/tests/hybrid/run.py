"""python3 -I -B crates/bot/tests/hybrid/run.py target/debug/bot"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
BOT = Path(sys.argv[1]).resolve()
MODE = "--hybrid-lab" if "--named" in sys.argv else "--hybrid-pair-lab"
LINES = (HERE.parent / "cancellation/clear.ndjson").read_text().splitlines()
PING = json.loads((HERE.parent / "ping/full.ndjson").read_text().splitlines()[1])
PING["command"]["ping"] = {"ack_elapsed_us": 500}
EXPECTED = dict(v=1, op="feedback.resolve_prompt", event_id="101", guild_id="1",
                channel_id="11", message_id="50", actor_id="12", protocol="42",
                can_manage=True, remaining_ms=1500)


def release(root, name, action):
    bundle = root / "releases" / name
    for subdir in ("cogs/palette/ui", "cogs/feedback", "hybrid/python"):
        (bundle / subdir).mkdir(parents=True)
    for mod in ("palette", "feedback"):
        (bundle / "cogs" / mod / "__init__.py").touch()
    (bundle / "modules.json").write_text(json.dumps({"modules": {"palette": [], "feedback": ["palette"]}}))
    (bundle / "cogs/palette/ui/label.py").write_text(action)
    shutil.copyfile(HERE / "worker_fixture.py", bundle / "hybrid/python/feedback.py")
    return bundle


class Session:
    def __init__(self, root):
        self.proc = subprocess.Popen(
            [BOT, MODE, root, sys.executable, "a"], bufsize=0,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "DISCORD_TOKEN": "sentinel-never-inherited"})
        self.poll = selectors.DefaultSelector()
        self.poll.register(self.proc.stdout, selectors.EVENT_READ)
        self.number = 0
        self.answered = set()

    def send(self, kind, **args):
        self.number += 1
        data = json.dumps(dict(id=self.number, kind=kind, **args)) + "\n"
        self.proc.stdin.write(data.encode())
        return self.number

    def read(self):
        assert self.poll.select(timeout=8), "missing terminal response"
        line = self.proc.stdout.readline()
        assert line, self.proc.poll()
        response = json.loads(line)
        assert response["core_pid"] == self.proc.pid
        assert response["id"] not in self.answered
        self.answered.add(response["id"])
        return response

    def ask(self, kind, **args):
        number = self.send(kind, **args)
        result = self.read()
        assert result["id"] == number, result
        return result

    def update(self, action, generation, name=None):
        change = {"action": action}
        if name:
            change["release"] = name
        req = dict(operation_id=f"{action}-{generation}-{name}", expected_generation=generation, change=change)
        return self.ask("update", request=req)

    def click(self, number, **overrides):
        return self.ask("feedback", event={**EXPECTED, "event_id": str(number), **overrides})

    def ping(self):
        PING["command"]["event_id"] += 1
        return PING

    def healthy(self, old_pid=None):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            reply = self.ask("status")
            if reply["worker_pid"] and reply["worker_pid"] != old_pid:
                return reply
            time.sleep(.04)
        raise AssertionError(reply)


@contextmanager
def launch(root):
    s = Session(root)
    try:
        yield s
        assert s.number == len(s.answered)
        s.proc.stdin.close()
        assert s.proc.wait(timeout=7) == 0, s.proc.stderr.read()
        assert s.proc.stdout.read() == b""
        assert s.proc.stderr.read() == b""
        assert not (root / "feedback.sock").exists()
    finally:
        s.poll.close()
        if s.proc.poll() is None:
            s.proc.kill()
            s.proc.wait()
        for stream in (s.proc.stdin, s.proc.stdout, s.proc.stderr):
            stream.close()


def switch_and_recover(root):
    with launch(root) as s:
        initial = s.healthy()
        for line in LINES[:7]:
            state = s.ask("core", event=json.loads(line))["state"]
        assert state["playing"] == 1 and state["reserved"] == 2
        assert s.click(101)["result"]["action"] == "resolve_confirmation"
        assert s.click(101)["error"] == "duplicate"
        assert s.click(102, can_manage=False)["result"]["action"] == "denied"
        assert s.healthy()["worker_pid"] == initial["worker_pid"]
        applied = s.update("apply", 0, "b")
        assert applied["ok"] and applied["generation"] == 1, applied
        assert applied["result"]["impact"] == {"changed": ["palette"], "affected": ["feedback", "palette"]}
        assert initial["worker_pid"] != applied["worker_pid"]
        assert s.click(103)["result"]["action"] == "unavailable"
        assert s.ask("core", event=s.ping())["state"] == state
        again = s.update("apply", 0, "b")
        assert again["result"]["replayed"] and again["worker_pid"] == applied["worker_pid"]
        assert s.update("rollback", 1)["active"] == "a"
        assert s.click(104)["result"]["action"] == "resolve_confirmation"
        assert s.ask("core", event=s.ping())["state"] == state
        assert s.update("rollback", 0)["error"] == "stale_generation"
        print("apply_us", applied["elapsed_us"], "same_voice", state["playing"], state["reserved"])
    with launch(root) as s:
        assert s.healthy()["generation"] == 2
        assert s.update("redo", 2)["active"] == "b"
        assert s.click(105)["result"]["action"] == "unavailable"
        assert s.update("redo", 2)["result"]["replayed"]
        for candidate, err in (("broken", "worker_exit" if MODE == "--hybrid-lab" else "probe_failed"), ("wrong", "probe_failed"), ("core", "restart_required")):
            reply = s.update("apply", 3, candidate)
            assert not reply["ok"] and reply["error"] == err, reply
            assert reply["active"] == "b" and reply["worker_pid"] and reply["generation"] == 3
            assert s.click(s.number + 500)["result"]["action"] == "unavailable"
            if candidate != "core":
                retry = s.update("apply", 3, candidate)
                assert retry["error"] == "already_failed" and retry["worker_pid"] == reply["worker_pid"]
        assert s.update("rollback", 3)["active"] == "a"
        assert s.click(106)["result"]["action"] == "resolve_confirmation"


def faults(root):
    with launch(root) as s:
        prev = s.healthy()
        os.kill(prev["worker_pid"], signal.SIGKILL)
        new = s.healthy(prev["worker_pid"])
        assert new["active"] == "a"
        s.ask("core", event=json.loads(LINES[0]))
        hanging = s.send("feedback", event={**EXPECTED, "protocol": "HANG", "remaining_ms": 700})
        ping = s.send("core", event=s.ping())
        fast = s.read()
        assert fast["id"] == ping and fast["ok"] and fast["result"]["actions"], fast
        slow = s.read()
        assert slow["id"] == hanging and slow["error"] == "expired", slow
        assert s.click(101)["error"] == "duplicate"
        for i, reason in enumerate(("SWAP", "CRASH", "TOO_BIG", "FORGED")):
            s.healthy()
            failed = s.click(200 + i, protocol=reason, can_manage=reason != "FORGED")
            assert not failed["ok"] and "result" not in failed, failed
        s.healthy()
        assert s.click(301)["ok"]
        refused = s.click(302, protocol="REFUSE")
        assert refused["error"] == "worker_rejected" and "internal-no-echo" not in str(refused)
        assert s.healthy()["worker_pid"] == refused["worker_pid"]
        busy = s.click(303, protocol="BUSY")
        assert busy["error"] == "busy" and busy["worker_pid"] == refused["worker_pid"]
        assert s.click(303)["error"] == "duplicate"
        fresh = s.click(304)
        assert fresh["ok"] and fresh["worker_pid"] == busy["worker_pid"]
        wrong = s.click(305, protocol="BUSY_WRONG")
        assert wrong["error"] == "invalid_feedback_reply" and "result" not in wrong
        assert s.click(305)["error"] == "duplicate"
        s.healthy(busy["worker_pid"])
        s.send("feedback", event={**EXPECTED, "event_id": "399", "protocol": "HANG", "remaining_ms": 400})
        clicks = {}
        for i in range(32):
            request = s.send("feedback", event={**EXPECTED, "event_id": str(400 + i), "remaining_ms": 100})
            clicks[request] = 400 + i
        results = [s.read() for _ in range(33)]
        full = [clicks[r["id"]] for r in results if r.get("error") == "queue_full"]
        assert full
        assert not any(r["ok"] for r in results)
        s.healthy()
        for number in full:
            assert s.click(number)["error"] == "duplicate"
            assert s.click(number, can_manage=False)["error"] == "duplicate"


def interrupted(root):
    release(root, "staged", "staging_wait")
    session = Session(root)
    before = session.healthy()
    try:
        session.send("update", request=dict(operation_id="lost",
                     expected_generation=before["generation"],
                     change=dict(action="apply", release="staged")))
        until = time.monotonic() + 4
        while not (root / "staging").exists():
            assert time.monotonic() < until
            time.sleep(.01)
        # A nova versão começou a carregar, mas ainda não passou na prova.
        assert session.ask("core", event=json.loads(LINES[0]))["ok"]
    finally:
        session.proc.kill()
        session.proc.wait(timeout=5)
        session.poll.close()
        for stream in (session.proc.stdin, session.proc.stdout, session.proc.stderr):
            stream.close()
    with launch(root) as s:
        after = s.healthy()
        assert (after["generation"], after["active"]) == (before["generation"], before["active"])
        assert s.click(701)["result"]["action"] == "resolve_confirmation"


def measure(root):
    with launch(root) as s:
        s.healthy()
        times = []
        for i in range(105):
            t = time.perf_counter_ns()
            assert s.click(i + 1000)["ok"]
            times.append((time.perf_counter_ns() - t) / 1000)
        sample = times[5:]
        print("local_roundtrip_us", "n", len(sample), "p50", round(statistics.median(sample)),
              "p95", round(statistics.quantiles(sample, n=100)[94]))


def real_cog(root):
    source = HERE.parents[3] / "cogs"
    for name in ("a", "b"):
        package = root / "releases" / name
        bindir = package / "hybrid/python"
        bindir.mkdir(parents=True)
        shutil.copyfile(HERE / "cog_fixture.py", bindir / "feedback.py")
        shutil.copytree(source / "feedback", package / "cogs/feedback",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copyfile(source / "__init__.py", package / "cogs/__init__.py")
        (package / "modules.json").write_text('{"modules":{"feedback":[]}}')
        if name == "b":
            views = package / "cogs/feedback/views.py"
            original = views.read_text()
            assert original.count("# Confirmar resolução") == 1
            views.write_text(original.replace("# Confirmar resolução", "# Confirmar resolução [B]"))
    with launch(root) as s:
        prev = s.healthy()
        for line in LINES[:7]:
            state = s.ask("core", event=json.loads(line))["state"]
        assert state["playing"] == 1 and state["reserved"] == 2
        assert s.click(101)["result"]["action"] == "resolve_confirmation"
        assert s.click(102, can_manage=False)["result"]["action"] == "denied"
        for i, action in enumerate(("apply", "rollback", "redo")):
            response = s.update(action, i, "b" if i == 0 else None)
            assert response["ok"] and response["worker_pid"] != prev["worker_pid"], response
            assert response["active"] == ("a" if i == 1 else "b")
            assert response["result"]["impact"]["changed"] == ["feedback"]
            assert s.click(110 + i)["result"]["action"] == "resolve_confirmation"
            assert s.ask("core", event=s.ping())["state"] == state
            print("feedback", action, "us", response["elapsed_us"])
            prev = response
    measure(root)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for release_id, behavior in (("a", "resolve_confirmation"), ("b", "unavailable"),
                                     ("broken", "startup_failure"), ("wrong", "bad_probe"),
                                     ("core", "unavailable")):
            release(base, release_id, behavior)
        (base / "releases/core/bot.py").write_text("# needs restart")
        switch_and_recover(base)
        faults(base)
        interrupted(base)
        measure(base)
        print("hybrid process, recovery, update and replay OK")
    if "--cog" in sys.argv or "--compare" in sys.argv:
        with tempfile.TemporaryDirectory() as tmp:
            real_cog(Path(tmp))
            print("original feedback callback and view OK")
            if "--compare" in sys.argv:
                import runpy
                compare = runpy.run_path(str(HERE / "compare.py"))
                compare["run"](Path(tmp), BOT, MODE, EXPECTED)
