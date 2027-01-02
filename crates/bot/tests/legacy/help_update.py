"""Troca real com o supervisor de 9ad1bd7b e um único cliente Rust de ajuda.

Execute help_update.py REFERÊNCIA BOT HELP_LAB. O supervisor antigo prova feedback.
O cliente de laboratório abre ajuda pelo mesmo socket depois da ativação.
"""
import argparse
from collections import Counter
import itertools
import json
from pathlib import Path
from select import select
import shutil
import subprocess
import sys
import tempfile

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
from help_support import (PYTHON, ROOT, STATS, check, confirmation, feedback,
                          help_request, line, stop)


def prepare(root, reference):
    releases = root / "releases"
    subprocess.run([*PYTHON, ROOT / "hybrid/python/bundle.py", "--reference", reference,
                    "--output", releases / "a"], cwd=root, env={}, check=True, timeout=20)
    # Na troca permitida, só o arquivo da extensão muda. Os comentários e o
    # caso negativo de manifesto ficam exclusivamente nas cópias descartáveis.
    for name, relative in (("b", "cogs/utility.py"), ("outside", "utility/commands/help.py")):
        shutil.copytree(releases / "a", releases / name)
        with (releases / name / relative).open("a", encoding="utf-8") as source:
            source.write("\n# Sonda de atualização da ajuda.\n")
    shutil.copytree(releases / "a", releases / "off")
    (releases / "off/modules.json").write_bytes(line({"modules": {"feedback": []}}))


def exchange(process, request):
    process.stdin.write(line(request))
    process.stdin.flush()
    check.assertTrue(select([process.stdout], [], [], 10)[0], "sem resposta do processo")
    return json.loads(process.stdout.readline())


def probe(root, core, client):
    serial = itertools.count(1)
    workers = []
    cards = {}
    totals = Counter()

    def ask(kind, **fields):
        index = next(serial)
        reply = exchange(core, dict(kind=kind, id=index, **fields))
        check.assertEqual((reply["core_pid"], reply["id"]), (core.pid, index))
        return reply

    def verify(generation, name):
        current = ask("status")
        check.assertEqual((current["active"], current["generation"]), (name, generation))
        check.assertIs(current["worker_ready"], True, current)
        check.assertEqual(current["starts"], generation + 1)
        pid = current["worker_pid"]
        check.assertNotIn(pid, workers)
        check.assertEqual([p.pid for p in psutil.Process(core.pid).children()], [pid])
        child = psutil.Process(pid)
        check.assertEqual(Path(child.cwd()), root / "releases" / name)
        check.assertIn(str(root / "feedback.sock"), [s.laddr for s in child.net_connections(kind="unix")])
        workers.append(pid)

        event = 1000 + 10 * generation
        prompt = ask("feedback", event=feedback(event))
        check.assertEqual(prompt["worker_pid"], pid)
        check.assertEqual(prompt["result"], confirmation(event))
        totals["feedback"] += 1
        for offset, source in enumerate(("prefix", "slash")):
            request = help_request(event + 1 + offset, source, bot_prefix="🎵")
            reply = exchange(client, request)
            components = reply.pop("components")
            check.assertIs(reply["ephemeral"], bool(offset))
            check.assertEqual(reply, dict(v=1, status="ok", event_id=request["event_id"],
                              action="help_card", source=source, actor_id="12", ephemeral=bool(offset)))
            check.assertEqual(components[0]["type"], 17)
            check.assertIn("🎵ping", json.dumps(components, ensure_ascii=False))
            check.assertEqual(components[1]["components"][0]["custom_id"], f"help:v1:{source}:12:0:area")
            check.assertEqual(components, cards.setdefault(source, components))
            totals["ajudas"] += 1
            body = dict(kind="slash", name="ping") if offset else dict(kind="message", content="_ping")
            command = dict(bot_id="10", channel_id="11", actor_id="12", event_id=str(event + 3 + offset),
                           now_ms=100, deadline_ms=1600, utility=True, input=body, ping={"ack_elapsed_us": 500})
            ping = ask("core", event=dict(guild_id="1", op="command", command=command))
            check.assertEqual(ping["state"], state)
            check.assertEqual(ping["result"]["route"], "ping")
            check.assertIs(ping["result"]["ephemeral"], bool(offset))
            check.assertEqual(len(ping["result"]["actions"]), 2)
            totals["pings"] += 1

        # Mesmo após a troca, nenhuma reentrega deve atingir o novo auxiliar.
        check.assertEqual(ask("feedback", event=feedback(1000))["error"], "duplicate")
        duplicate = exchange(client, help_request(1001, "prefix", bot_prefix="🎵"))
        check.assertEqual(duplicate, dict(v=1, event_id="1001", status="error", code="duplicate"))
        stats = exchange(client, STATS)
        check.assertEqual((stats["pid"], stats["attempts"]), (client.pid, totals["ajudas"]))
        check.assertEqual(ask("status")["worker_pid"], pid)

    lines = (ROOT / "crates/bot/tests/cancellation/clear.ndjson").read_bytes().splitlines()
    for row in lines[:7]:
        state = ask("core", event=json.loads(row))["state"]
    check.assertEqual((state["playing"], state["reserved"]), (1, 2))
    verify(0, "a")
    for release in ("off", "outside"):
        job = dict(operation_id=release, expected_generation=0, change=dict(action="apply", release=release))
        reply = ask("update", request=job)
        check.assertEqual(reply["error"], "restart_required")
        check.assertEqual((reply["active"], reply["generation"], reply["worker_pid"]), ("a", 0, workers[0]))
    for i, action in enumerate(("apply", "rollback", "redo")):
        change = dict(action=action)
        if not i:
            change["release"] = "b"
        job = dict(operation_id=f"help-{i}", expected_generation=i, change=change)
        reply = ask("update", request=job)
        check.assertIs(reply["ok"], True, reply)
        check.assertEqual(reply["result"]["impact"], dict(changed=["utility"], affected=["utility"]))
        verify(i + 1, ("b", "a", "b")[i])
        replay = ask("update", request=job)
        check.assertIs(replay["result"]["replayed"], True)
        check.assertEqual((replay["worker_pid"], replay["generation"]), (workers[-1], i + 1))
    return dict(supervisor=core.pid, help_lab=client.pid, auxiliares=workers,
                versoes="a/b/a/b", reinicio_exigido=["off", "outside"], **totals)


def run(reference, bot, help_lab):
    with tempfile.TemporaryDirectory(prefix="troca59-") as directory:
        root = Path(directory).resolve()
        prepare(root, reference)
        path = root / "feedback.sock"
        args = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=root, env={})
        with (subprocess.Popen([bot, "--hybrid-lab", root, sys.executable, "a"], **args) as core,
              subprocess.Popen([help_lab, "--socket", path], **args) as client):
            try:
                summary = probe(root, core, client)
                for proc in (client, core):
                    proc.stdin.close()
                    check.assertEqual(proc.wait(timeout=6), 0)
                    check.assertEqual(proc.stdout.read(), b"")
                check.assertFalse(path.exists())
                print(json.dumps(summary, ensure_ascii=False))
            finally:
                for proc in (client, core):
                    stop(proc)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("reference", "bot", "help_lab"):
        parser.add_argument(name, type=lambda value: Path(value).resolve(strict=True))
    run(**vars(parser.parse_args()))
