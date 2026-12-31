"""Prova opcional da #59 com o bot --hybrid-lab de Atlas (43ebc6f8).

Passe o caminho absoluto do binário daquele SHA. A bancada usa o supervisor
e o cliente de Atlas, e o auxiliar desta árvore. Nenhuma composição de Git.
"""
import json
from pathlib import Path
from select import select
import shutil
import signal
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from unittest import TestCase

import psutil

check = TestCase()
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CLICKS = [json.loads(row) for row in (HERE / "legacy_gateway.ndjson").read_bytes().splitlines()]
ACTIONS = ("resolve_confirmation", "denied", "unavailable", "unavailable",
           "resolve_confirmation", "unavailable", "resolve_confirmation", "unavailable")


def prepare(root, version):
    bundle = root / "releases" / version
    (bundle / "hybrid/python").mkdir(parents=True)
    shutil.copyfile(ROOT / "hybrid/python/feedback.py", bundle / "hybrid/python/feedback.py")
    shutil.copytree(ROOT / "cogs/feedback", bundle / "cogs/feedback",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copyfile(ROOT / "cogs/__init__.py", bundle / "cogs/__init__.py")
    (bundle / "modules.json").write_text('{"modules":{"feedback":[]}}')
    if version == "b":
        # A única diferença entre os pacotes é um comentário na cópia descartável.
        with (bundle / "cogs/feedback/views.py").open("a", encoding="utf-8") as views:
            views.write("\n# Teste de troca da cog de feedback.\n")


def probe(binary, root):
    for name in ("a", "b"):
        prepare(root, name)
    command = [binary, "--hybrid-lab", root, sys.executable, "a"]
    with subprocess.Popen(command, env={}, bufsize=0, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as core:
        ids = set()

        def ask(kind, **fields):
            index = len(ids) + 1
            request = dict(id=index, kind=kind, **fields)
            core.stdin.write(json.dumps(request).encode() + b"\n")
            check.assertTrue(select([core.stdout], [], [], 8)[0], "sem resposta do supervisor")
            response = json.loads(core.stdout.readline())
            check.assertEqual((response["core_pid"], response["id"]), (core.pid, index))
            ids.add(index)
            return response

        def healthy():
            until = monotonic() + 6
            while True:
                result = ask("status")
                if result["worker_ready"]:
                    check.assertIsNone(result["worker_error"])
                    return result["worker_pid"]
                check.assertLess(monotonic(), until, result)
                sleep(.05)

        def click(event, expected, pid):
            reply = ask("feedback", event=event)
            check.assertEqual(reply["worker_pid"], pid)
            check.assertIs(reply["ok"], True)
            check.assertEqual(reply["result"], dict(v=1, event_id=event["event_id"],
                              status="ok", action=expected, ephemeral=True, protocol=event["protocol"]))

        def unchanged(event_id):
            for i, body in enumerate((dict(kind="message", content="_ping"), dict(kind="slash", name="ping"))):
                command = dict(bot_id="10", channel_id="11", actor_id="12", event_id=str(event_id + i),
                               now_ms=100, deadline_ms=1600, utility=True, input=body, ping={"ack_elapsed_us": 500})
                result = ask("core", event=dict(guild_id="1", op="command", command=command))
                check.assertEqual(result["state"], state)
                check.assertEqual(result["result"]["route"], "ping")
                check.assertEqual(result["result"]["ephemeral"], bool(i))
                check.assertEqual(len(result["result"]["actions"]), 2)

        try:
            workers = [healthy()]
            check.assertEqual((root / "feedback.sock").stat().st_mode & 0o777, 0o600)
            for row in (HERE / "cancellation/clear.ndjson").read_bytes().splitlines()[:7]:
                state = ask("core", event=json.loads(row))["state"]
            check.assertEqual((state["playing"], state["reserved"]), (1, 2))
            for event, action in zip(CLICKS, ACTIONS, strict=True):
                click(event, action, workers[0])
            check.assertEqual(ask("feedback", event=CLICKS[0])["error"], "duplicate")
            child = psutil.Process(workers[0])
            check.assertEqual(child.ppid(), core.pid)
            child.send_signal(signal.SIGKILL)
            child.wait(timeout=5)
            workers.append(healthy())
            check.assertNotEqual(*workers)
            check.assertEqual(ask("feedback", event=CLICKS[0])["error"], "duplicate")
            click(dict(CLICKS[0], event_id="109"), ACTIONS[0], workers[-1])
            unchanged(200)
            times = {}
            for i, action in enumerate(("apply", "rollback", "redo")):
                change = {"action": action}
                if not i:
                    change["release"] = "b"
                job = dict(operation_id=f"feedback-{i}", change=change, expected_generation=i)
                response = ask("update", request=job)
                check.assertIs(response["ok"], True, response)
                check.assertEqual(response["generation"], i + 1)
                check.assertEqual(response["active"], ("b", "a", "b")[i])
                check.assertEqual(response["result"]["impact"]["changed"], ["feedback"])
                check.assertNotIn(response["worker_pid"], workers)
                workers.append(response["worker_pid"])
                times[action] = response["elapsed_us"]
                check.assertEqual(ask("feedback", event=CLICKS[0])["error"], "duplicate")
                click(dict(CLICKS[0], event_id=str(110 + i)), ACTIONS[0], workers[-1])
                unchanged(300 + 2 * i)
            core.stdin.close()
            check.assertEqual(core.wait(timeout=6), 0)
            check.assertFalse(core.stdout.read() or core.stderr.read())
            check.assertFalse((root / "feedback.sock").exists())
            print(json.dumps(dict(rust=core.pid, workers=workers, first_clicks=len(CLICKS),
                                  playing=state["playing"], reserved=state["reserved"], elapsed_us=times)))
        finally:
            if core.poll() is None:
                core.kill()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="u4-") as directory:
        probe(Path(sys.argv[1]).resolve(strict=True), Path(directory))
