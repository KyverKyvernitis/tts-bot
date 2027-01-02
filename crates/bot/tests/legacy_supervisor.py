"""Prova da #59 com o supervisor da mesma árvore.

Passe o binário bot. Use --pair para o par Unix anônimo. O modo por caminho
inclui saturação da fila de conexões em Linux.
"""
from contextlib import ExitStack
import json
from pathlib import Path
from select import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Timer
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


def backlog(path, child, send, read, ask, state, first=950, hold=False):
    """Conexão bloqueada até 700 ms, clique válido apenas por 250 ms."""
    with ExitStack() as resources:
        child.suspend()
        resources.callback(child.resume)
        until = monotonic() + 2
        while child.status() != psutil.STATUS_STOPPED:
            check.assertLess(monotonic(), until)
            sleep(.005)
        for _ in range(17):
            client = resources.enter_context(socket.socket(socket.AF_UNIX))
            client.setblocking(False)
            client.connect(str(path))
        with socket.socket(socket.AF_UNIX) as extra:
            extra.setblocking(False)
            with check.assertRaises(BlockingIOError):
                extra.connect(str(path))
        click = dict(CLICKS[0], event_id=str(first), remaining_ms=250)
        ping = dict(bot_id="10", channel_id="11", actor_id="12", event_id=str(first + 1),
                    now_ms=100, deadline_ms=1600, utility=True, input=dict(kind="slash", name="ping"),
                    ping=dict(ack_elapsed_us=500))
        timer = Timer(.7, child.resume)
        timer.start()
        try:
            start = monotonic()
            pending = send("feedback", event=click)
            fast = send("core", event=dict(guild_id="1", op="command", command=ping))
            reply = read(fast)
            check.assertEqual(reply["state"], state)
            check.assertEqual(reply["result"]["route"], "ping")
            refused = read(pending)
            elapsed = monotonic() - start
            check.assertEqual(refused["error"], "expired")
            check.assertLess(elapsed, .5)
            check.assertGreaterEqual(elapsed, .22)
            check.assertEqual(refused["worker_pid"], child.pid)
            check.assertEqual(ask("feedback", event=click)["error"], "duplicate")
            print("backlog_ms", round(elapsed * 1000, 2))
        finally:
            timer.join()
        if hold:
            # Não fechar os 17 clientes até provar a recusa. Repetir depois
            # da vaga curta, quando o conector vencido já pôde sair do kernel.
            for delay in (0, .075):
                sleep(delay)
                event = dict(CLICKS[0], event_id=str(send.serial + 10000))
                refused = ask("feedback", event=event)
                check.assertEqual(refused.get("error"), "busy", refused)
                check.assertEqual(refused["worker_pid"], child.pid)
                check.assertEqual(ask("feedback", event=event)["error"], "duplicate")
    # A abertura que sair do kernel após o prazo não pode entregar o clique.
    until = monotonic() + 2
    while True:
        event = dict(CLICKS[0], event_id=str(send.serial + 10000))
        result = ask("feedback", event=event)
        check.assertEqual(result["worker_pid"], child.pid, result)
        check.assertEqual(ask("feedback", event=event)["error"], "duplicate")
        if result.get("error") != "busy":
            check.assertEqual(result["result"]["action"], ACTIONS[0])
            break
        check.assertLess(monotonic(), until)
        sleep(.02)


def probe(binary, root, pair=False):
    for name in ("a", "b"):
        prepare(root, name)
    command = [binary, "--hybrid-pair-lab" if pair else "--hybrid-lab", root, sys.executable, "a"]
    with subprocess.Popen(command, env={}, bufsize=0, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as core:
        ids = set()

        def send(kind, **fields):
            send.serial += 1
            request = dict(id=send.serial, kind=kind, **fields)
            core.stdin.write(json.dumps(request).encode() + b"\n")
            return send.serial

        send.serial = 0

        def read(index):
            check.assertTrue(select([core.stdout], [], [], 8)[0], "sem resposta do supervisor")
            response = json.loads(core.stdout.readline())
            check.assertEqual((response["core_pid"], response["id"]), (core.pid, index))
            check.assertNotIn(index, ids)
            ids.add(index)
            return response

        def ask(kind, **fields):
            return read(send(kind, **fields))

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
            if not pair:
                check.assertEqual((root / "feedback.sock").stat().st_mode & 0o777, 0o600)
            for row in (HERE / "cancellation/clear.ndjson").read_bytes().splitlines()[:7]:
                state = ask("core", event=json.loads(row))["state"]
            check.assertEqual((state["playing"], state["reserved"]), (1, 2))
            for event, action in zip(CLICKS, ACTIONS, strict=True):
                click(event, action, workers[0])
            check.assertEqual(ask("feedback", event=CLICKS[0])["error"], "duplicate")
            child = psutil.Process(workers[0])
            check.assertEqual(child.ppid(), core.pid)
            if not pair and sys.platform.startswith("linux"):
                for first in range(950, 966, 2):
                    backlog(root / "feedback.sock", child, send, read, ask, state, first, first >= 958)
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
        probe(Path(sys.argv[1]).resolve(strict=True), Path(directory), "--pair" in sys.argv)
