"""Python 3.11+, discord.py 2.7.1, pymongo e psutil. Execute na raiz.

cargo build --locked -p bot --example legacy_feedback
python -I -B crates/bot/tests/legacy/differential.py target/debug/examples/legacy_feedback
python -I -B crates/bot/tests/legacy/measure.py target/debug/examples/legacy_feedback
"""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from itertools import count
import json
from math import ceil
from pathlib import Path
import runpy
import signal
import sys
import tempfile
from time import perf_counter
from types import SimpleNamespace as NS

import psutil

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from reference import DOCS, ROOT, Member, Reference, action, check, components, line, python_actions, reply

HELPER = ROOT / "hybrid/python/feedback.py"
PYTHON = (sys.executable, "-I", "-B")
CAPACITY = 8
STATS = {"op": "legacy.stats"}
OBSERVE = dict(op="observe", guild_id="1", records=[dict(
    type="guild", guild_id="1", bot_prefix="!", dashboard_revision=7,
    dashboard_section_revisions={"tts": 7}, dashboard_changed_sections=["tts"],
    tts_enabled=True, tts_last_disabled_revision=0,
)])


def click(event, protocol="42", actor=12):
    guild, channel, message = {
        "42": (1, 11, 50), "43": (1, 11, 51), "44": (2, 21, 60),
        "FDB-000045": (1, 11, 52), "99": (1, 11, 59),
    }[protocol]
    return dict(v=1, op="feedback.resolve_prompt", event_id=str(event), guild_id=str(guild),
                channel_id=str(channel), message_id=str(message), actor_id=str(actor),
                protocol=protocol, can_manage=True, remaining_ms=1500)


def ping(event, slash):
    body = dict(kind="slash", name="ping") if slash else dict(kind="message", content="!ping")
    return dict(op="command", guild_id="1", command=dict(
        bot_id="10", actor_id="12", channel_id="11", event_id=str(event), utility=True, input=body,
        now_ms=1000, deadline_ms=2500, ping=dict(ack_elapsed_us=444000, metrics={"mongo_ok": True}),
    ))


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}": round(1000 * ordered[ceil(p / 100 * len(values)) - 1], 3) for p in (50, 95)}


async def spawn(*args):
    return await asyncio.create_subprocess_exec(*args, env={}, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE)


async def stop(process):
    if process and process.returncode is None:
        process.kill()
        await process.wait()


class Lab:
    core = helper = None

    def __init__(self, directory, trace):
        self.socket = Path(directory) / "feedback.sock"
        self.report = Path(directory) / "stats.json"
        self.trace = trace

    def stats(self):
        data = json.loads(self.report.read_bytes())
        check.assertEqual(data["pid"], self.helper.pid)
        check.assertEqual(data["restored"], 3)
        return data

    async def start_helper(self):
        # Após SIGKILL a recuperação do socket antigo cabe ao próprio auxiliar.
        self.report.unlink(missing_ok=True)
        trace = ("--stats", self.report) if self.trace else ()
        self.helper = await spawn(*PYTHON, HELPER, "--socket", self.socket, *trace)
        async with asyncio.timeout(10):
            while not self.socket.is_socket() or (self.trace and not self.report.exists()):
                check.assertIsNone(self.helper.returncode)
                await asyncio.sleep(0.001)

    async def read(self):
        raw = await self.core.stdout.readline()
        check.assertTrue(raw.endswith(b"\n"), "Saída NDJSON interrompida")
        return json.loads(raw)

    async def ask(self, req):
        self.core.stdin.write(line(req))
        return await self.read()


@asynccontextmanager
async def laboratory(binary, trace=False):
    with tempfile.TemporaryDirectory(prefix="osaka-") as directory:
        lab = Lab(directory, trace)
        try:
            lab.start = perf_counter()
            if binary:
                await lab.start_helper()
                lab.helper_ms = (perf_counter() - lab.start) * 1000
                lab.core = await spawn(binary, "--socket", lab.socket, "--capacity", str(CAPACITY))
            else:
                lab.core = await spawn(*PYTHON, HERE / "reference.py")
            initial = await lab.ask(OBSERVE)
            check.assertIs(initial["ok"], True)
            lab.state = initial["state"]
            yield lab
            lab.core.stdin.close()
            check.assertEqual(await lab.core.stdout.read(), b"", "Resposta adicional no encerramento")
            check.assertEqual(await lab.core.wait(), 0)
            if lab.helper:
                lab.helper.terminate()
                check.assertEqual(await lab.helper.wait(), 0)
        finally:
            await stop(lab.core)
            await stop(lab.helper)


async def actor_check(view, actor):
    notices = []

    async def send(*, view, ephemeral):
        check.assertIs(ephemeral, True)
        notices.append(components(view))

    ctx = NS(user=NS(id=actor), response=NS(send_message=send))
    check.assertIs(await view.interaction_check(ctx), True)
    check.assertEqual(notices, [])
    ctx.user.id += 1
    check.assertIs(await view.interaction_check(ctx), False)
    notice, = notices
    return notice


def thread_components(view):
    result = view.to_components()
    post = result[0]["components"][0]
    # Sem created_at na coleção sintética, a cog usa a hora atual.
    post["content"], timestamp = post["content"].rsplit("\n**Criado em**\n", 1)
    check.assertRegex(timestamp, r"^<t:\d+:f>$")
    return result


async def parity(lab, ids):
    ref = Reference()
    await ref.restore()
    service = await runpy.run_path(str(HELPER))["FeedbackService"].create()
    check.assertEqual(set(service.views), set(ref.views))
    for mid, view in service.views.items():
        check.assertTrue(view.is_persistent())
        check.assertEqual(view.protocol, ref.views[mid].protocol)
        check.assertEqual(thread_components(view), thread_components(ref.views[mid]))

    calls = callbacks = 0
    actions = Counter()
    roles = ("manage_threads", "bot_owner", "guild_owner", "administrator", "manage_guild",
             "manage_messages", "member", "kick_members")
    for protocol in ("42", "44", "FDB-000045", "43", "99"):
        for i, role in enumerate(roles):
            actor = 12 if i == 0 else 2**53 + i
            request = click(next(ids), protocol, actor)
            member = Member(actor, role, request["guild_id"])
            allowed = await ref.cog._can_manage_feedback(member)
            check.assertIs(allowed, i < 6)
            request["can_manage"] = allowed
            reads = ref.reads
            original = await ref.prompt(request, member)
            if calls == 0:
                confirmation = components(original)
            check.assertEqual(ref.reads - reads, int(allowed))
            actual = await service.prompt(request)
            check.assertEqual(components(actual), components(original))
            name = action(original)
            actions[name] += 1
            if name == "resolve_confirmation":
                check.assertEqual(actual.actor_id, actor)
                check.assertEqual(await actor_check(actual, actor), await actor_check(original, actor))

            # Conferir a view produzida no PID de fato chamado pelo Rust, fora do socket.
            response = await lab.ask(request)
            check.assertIs(response["ephemeral"], True)
            check.assertEqual(response, reply(request, name))
            calls += 1
            callback = int(request["message_id"]) in ref.views
            callbacks += callback
            stats = lab.stats()
            check.assertEqual((stats["calls"], stats["callbacks"]), (calls, callbacks))
            last = dict(action=name, ephemeral=True, callback=callback, components=components(original),
                        actor_id=getattr(original, "actor_id", None))
            check.assertEqual(json.dumps(stats["last"], sort_keys=True), json.dumps(last, sort_keys=True))
    check.assertEqual((calls, callbacks), (40, 24))
    check.assertEqual(actions, {"resolve_confirmation": 18, "denied": 10, "unavailable": 12})
    check.assertEqual((await lab.ask(STATS))["attempts"], calls)
    # Controle de contexto do adaptador, separado dos 40 casos da cog.
    doc = next(d for d in DOCS if d["protocol"] == "44")
    wrong = click(next(ids), "44")
    check.assertEqual(int(wrong["guild_id"]), doc["forum_guild_id"])
    wrong["guild_id"] = str(doc["guild_id"])
    check.assertEqual(await lab.ask(wrong), reply(wrong, "unavailable"))
    stats = lab.stats()
    check.assertEqual((stats["calls"], stats["callbacks"]), (41, 24))
    check.assertIs(stats["last"]["callback"], False)
    print("paridade", dict(pid=lab.helper.pid, calls=calls, callbacks=callbacks, roles=len(roles),
                           actions=dict(actions), source_as_forum=stats["last"]["action"]))
    return confirmation


async def ping_replies(state):
    expected = []
    for slash in (False, True):
        actions = await python_actions("!", None if slash else "!ping", 444000, {"mongo_ok": True}, None)
        expected.append(dict(guild_id="1", ok=True, state=state, result=dict(
            route="ping", revision=7, ephemeral=slash, actions=actions)))
    return expected


async def pings(lab, ids, expected, samples=1):
    prior = await lab.ask(STATS)
    times = [[], []]
    for _ in range(samples):
        for slash in (False, True):
            started = perf_counter()
            response = await lab.ask(ping(next(ids), slash))
            times[slash].append(perf_counter() - started)
            check.assertEqual(response, expected[slash])
    check.assertEqual((await lab.ask(STATS))["attempts"], prior["attempts"])
    return dict(prefix=percentiles(times[0]), slash=percentiles(times[1]))


async def pressure(lab, ids, expected, confirmation):
    before = lab.stats()
    lab.helper.send_signal(signal.SIGSTOP)
    try:
        child = psutil.Process(lab.helper.pid)
        while child.status() != psutil.STATUS_STOPPED:
            await asyncio.sleep(0.001)
        pending = [click(next(ids)) for _ in range(CAPACITY + 1)]
        lab.core.stdin.write(line(pending[0]))
        while (await lab.ask(STATS))["in_flight"] != 1:
            await asyncio.sleep(0.001)
        overflow = [click(next(ids)) for _ in range(4)]
        for request in pending[1:] + overflow:
            lab.core.stdin.write(line(request))
        for req in (ping(next(ids), False), ping(next(ids), True), STATS):
            lab.core.stdin.write(line(req))
        busy, replies = set(), []
        for _ in range(len(overflow) + 3):
            answer = await lab.read()
            if "event_id" in answer:
                check.assertEqual(answer["code"], "busy")
                busy.add(answer["event_id"])
            elif answer.get("op") == "legacy.stats":
                stats = answer
            else:
                replies.append(answer)
        check.assertEqual(busy, {r["event_id"] for r in overflow})
        check.assertEqual((stats["in_flight"], stats["queued"], stats["peak"]), (1, CAPACITY, CAPACITY))
        check.assertEqual(replies, expected)
        check.assertEqual(stats["attempts"], before["calls"] + 1)
        times = await pings(lab, ids, expected, samples=64)
        check.assertEqual(await lab.ask(STATS), stats)
        check.assertEqual(lab.stats(), before)
        check.assertEqual(child.status(), psutil.STATUS_STOPPED)
        print("travado", dict(stats=stats, busy=len(busy), per_route=64, ping_ms=times))
        restart = perf_counter()
        await stop(lab.helper)
    finally:
        if lab.helper.returncode is None:
            lab.helper.send_signal(signal.SIGCONT)

    failures = [await lab.read() for _ in pending]
    check.assertEqual({f["event_id"] for f in failures}, {q["event_id"] for q in pending})
    for failure in failures:
        check.assertEqual(failure["status"], "error")
        check.assertIn(failure["code"], ("expired", "unavailable"))
        check.assertNotIn("action", failure)
    await pings(lab, ids, expected)
    absent = click(next(ids))
    check.assertEqual(await lab.ask(absent), dict(v=1, event_id=absent["event_id"],
                                                 status="error", code="unavailable"))
    await lab.start_helper()
    check.assertNotEqual(before["pid"], lab.helper.pid)
    check.assertEqual(lab.stats()["calls"], 0)
    for old in (pending[0], overflow[0], absent):
        check.assertEqual(await lab.ask(old), dict(v=1, event_id=old["event_id"],
                                                  status="error", code="duplicate"))
    req = click(next(ids))
    check.assertEqual(await lab.ask(req), reply(req, "resolve_confirmation"))
    elapsed = 1000 * (perf_counter() - restart)
    after = lab.stats()
    check.assertEqual((after["calls"], after["callbacks"]), (1, 1))
    check.assertEqual(after["last"]["components"], confirmation)
    await pings(lab, ids, expected)
    check.assertEqual(lab.stats(), after)
    check.assertEqual((await lab.ask(STATS))["pid"], lab.core.pid)
    print("retorno", dict(rust=lab.core.pid, python=lab.helper.pid, interrupted=len(failures),
                          restored=after["restored"], until_prompt_ms=round(elapsed, 3)))


async def main(binary):
    ids = count(101)
    async with asyncio.timeout(30), laboratory(binary, trace=True) as lab:
        expected = await ping_replies(lab.state)
        check.assertEqual((await lab.ask(STATS))["pid"], lab.core.pid)
        confirmation = await parity(lab, ids)
        prior = lab.stats()
        await pings(lab, ids, expected)
        check.assertEqual(lab.stats(), prior)
        await pressure(lab, ids, expected, confirmation)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]).resolve(strict=True)))
