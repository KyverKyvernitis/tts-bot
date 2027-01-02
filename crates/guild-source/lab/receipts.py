"""#56. Linux, Python >= 3.11. Sem rede nem credenciais.

python3 crates/guild-source/lab/receipts.py target/debug --finite
python3 crates/guild-source/lab/receipts.py target/release
"""
import argparse
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import json
from pathlib import Path
import signal
import subprocess
import tempfile
import time


LIMIT, COUNT, BURST = 4096, 20_000, 32


def event(i):
    # Acima do inteiro exato de JS. Os ímpares ficam livres para chegadas tardias.
    return 2**53 + 2 * i


def line(row):
    return json.dumps(row, separators=(",", ":")).encode() + b"\n"


def setup(guilds):
    yield {"frame": {"op": 10, "d": {"heartbeat_interval": 3_600_000}}}
    yield {"frame": {"op": 0, "s": 1, "t": "READY", "d": {"session_id": "lab-receipts"}}}
    for guild in range(1, guilds + 1):
        yield {"cache": dict(guild_id=str(guild), channel_id="11", actor_id="12",
                             until_ms=3_600_000, antibot=False, author_bot=False,
                             update_channel=False, utility=True, manage_threads=True,
                             card=dict(message_id="50", protocol="42"))}


def message(number, guilds, seq, changed=False):
    guild = ((number - event(1)) // 2) % guilds + 1
    return {"frame": {"op": 0, "s": seq, "t": "MESSAGE_CREATE", "d": {
        "id": str(number), "guild_id": str(guild), "channel_id": "11",
        "author": {"id": "12"}, "content": "_PING" if changed else "_ping"}}}


def argv(bin_dir, journal):
    mode = ["--receipts", journal] if journal else ["--scripted"]
    return [bin_dir / "hybrid-gateway", "--fixture", *mode]


class Session:
    def __init__(self, child, guilds):
        self.child = child
        self.guilds = guilds
        self.seq = 1
        self.refusals = Counter()

    async def exchange(self, rows):
        # Até 32 pedidos em trânsito. Cronometre da entrega da rajada ao pipe
        # à leitura da linha completa no controlador, antes de decodificar JSON.
        assert 0 < len(rows) <= BURST
        data = b"".join(map(line, rows))
        async with asyncio.timeout(30):
            start = time.perf_counter_ns()
            self.child.stdin.write(data)
            await self.child.stdin.drain()
            received = [(await self.child.stdout.readline(), time.perf_counter_ns() - start)
                        for _ in rows]
        return [(json.loads(raw), ns) for raw, ns in received]

    async def control(self, row):
        return (await self.exchange([row]))[0][0]

    async def send(self, numbers, changed=False):
        rows = []
        expected = {}
        for number in numbers:
            self.seq += 1
            row = message(number, self.guilds, self.seq, changed)
            rows.append(row)
            expected[str(number)] = row["frame"]["d"]["guild_id"]
        results = {}
        for reply, ns in await self.exchange(rows):
            # Não pressupor ordem global de conclusão entre guildas independentes.
            key = reply["event_id"]
            guild = expected.pop(key)
            error = reply.get("error")
            if error:
                assert not reply.get("ok") and "result" not in reply and "request" not in reply, reply
            else:
                assert reply["ok"] and reply["guild_id"] == guild, reply
                assert reply["result"]["route"] == "ping", reply
                actions = [(a["kind"], a["ok"]) for a in reply["result"]["actions"]]
                assert actions == [("send", True), ("edit", True)], reply
            results[int(key)] = (error, ns)
        assert not expected, expected
        return results

    async def probe(self, number, expected, changed=False):
        actual, _ = (await self.send([number], changed))[number]
        assert actual == expected, (number, changed, expected, actual)
        if actual:
            self.refusals[actual] += 1

    async def replay(self, number, stale=False):
        await self.probe(number, "stale" if stale else "duplicate")
        await self.probe(number, "stale" if stale else "conflict", changed=True)

    def memory(self):
        # Somente o processo Rust. VmHWM inclui os picos entre as amostras.
        status = Path(f"/proc/{self.child.pid}/status").read_text().splitlines()
        return {row.split(":")[0]: int(row.split()[1])
                for row in status if row.startswith(("VmRSS:", "VmHWM:"))}


@asynccontextmanager
async def session(bin_dir, guilds, journal=None, crash=False):
    child = await asyncio.create_subprocess_exec(*argv(bin_dir, journal), env={},
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    client = Session(child, guilds)
    try:
        hello, ready, *caches = setup(guilds)
        assert (await client.control(hello))["gateway"]["op"] == 2
        assert (await client.control(ready))["ready"]
        for row in caches:
            assert (await client.control(row))["cached"]
        yield client
        if crash:
            # Este é o filho descartável aberto acima. Não enviar EOF antes
            # da interrupção, pois o encerramento normal pode drenar trabalhos.
            child.kill()
        else:
            child.stdin.close()
        async with asyncio.timeout(30):
            extra = await child.stdout.read()
            assert not extra, extra[:200]
            assert await child.wait() == (-signal.SIGKILL if crash else 0)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def finite(bin_dir):
    stop = LIMIT + 2
    data = line(dict(op="observe", guild_id="1", records=[dict(
        guild_id="1", type="guild", dashboard_revision=7, bot_prefix="_")]))
    data += b"".join(line(dict(op="command", guild_id="1", command=dict(
        bot_id="10", actor_id="12", channel_id="11", event_id=str(event(i)),
        utility=True, now_ms=1, deadline_ms=3000, input=dict(kind="message", content="_ping"))))
        for i in range(1, stop + 1))
    result = subprocess.run([bin_dir / "bot", "--replay"], input=data, env={},
                            stdout=subprocess.PIPE, check=True, timeout=30)
    first, *commands = map(json.loads, result.stdout.splitlines())
    assert first["ok"] and len(commands) == stop
    assert all(r["ok"] and r["result"]["route"] == "ping" for r in commands[:LIMIT])
    assert [r.get("error") for r in commands[LIMIT:]] == ["command_limit"] * 2

    async with session(bin_dir, 1) as gateway:
        seen = {}
        for start in range(1, stop + 1, BURST):
            seen.update(await gateway.send(map(event, range(start, min(stop + 1, start + BURST)))))
        for i in range(1, stop + 1):
            assert seen[event(i)][0] == (None if i <= LIMIT else "event_limit"), i
    print(json.dumps(dict(mode="finite", accepted_each=LIMIT, first_rejected=LIMIT + 1,
                          command_limit=2, event_limit=2)), flush=True)


async def interrupted_feedback(bin_dir, finite_mode=False):
    # Um pedido observado pelo controlador, sem resposta do auxiliar.
    def click(seq, protocol="42"):
        return {"frame": {"op": 0, "s": seq, "t": "INTERACTION_CREATE", "d": {
            "id": "101", "application_id": "10", "type": 3, "guild_id": "1", "channel_id": "11",
            "member": {"user": {"id": "12"}}, "message": {"id": "50", "author": {"id": "10"}},
            "data": {"component_type": 2, "custom_id": "feedback:resolve:" + protocol}}}}

    refusals = Counter()
    with tempfile.TemporaryDirectory(prefix="feedback-") as folder:
        async with session(bin_dir, 1, None if finite_mode else folder, crash=True) as gateway:
            reply = await gateway.control(click(2))
            request = reply["request"]
            assert request["op"] == "feedback.resolve_prompt" and request["event_id"] == "101"
            assert request["protocol"] == "42" and request["can_manage"] is True
        if finite_mode:
            # Controle negativo. Dois replays independentes não compartilham recibos.
            async with session(bin_dir, 1) as fresh:
                reply = await fresh.control(click(2))
                assert reply["request"] == request
            print(json.dumps(dict(mode="finite", feedback_requests=2, restarts=1)), flush=True)
            return
        for _ in range(2):
            async with session(bin_dir, 1, folder) as restored:
                for row, reason in [(click(2), "uncertain"), (click(3, "43"), "conflict"),
                                    (click(4), "uncertain")]:
                    reply = await restored.control(row)
                    assert reply.get("event_id") == "101" and reply.get("error") == reason, reply
                    assert "request" not in reply and "result" not in reply, reply
                    refusals[reason] += 1
    print(json.dumps(dict(feedback_requests=1, restarts=2, refusals=refusals)), flush=True)


async def refused_max_id(bin_dir):
    # Retirar o primeiro concluído aqui elevaria o piso a u64::MAX e
    # impediria indefinidamente novos pedidos das duas guildas.
    rejected = message(2**64 - 1, 2, 2)
    rejected["frame"]["d"]["author"]["id"] = "99"
    with tempfile.TemporaryDirectory(prefix="max-id-") as folder:
        async with session(bin_dir, 2, folder) as gateway:
            assert (await gateway.control(rejected))["error"] == "unknown_member"
            gateway.seq = 2
            for start in range(1, LIMIT + 2, BURST):
                jobs = map(event, range(start, min(LIMIT + 2, start + BURST)))
                for number, (error, _) in (await gateway.send(jobs)).items():
                    assert error is None, (number, error)
            await gateway.replay(event(1), stale=True)
        async with session(bin_dir, 2, folder) as restored:
            assert (await restored.control(rejected))["error"] == "duplicate"
            restored.seq = 2
            for i in (LIMIT + 2, LIMIT + 3):
                await restored.probe(event(i), None)
                await restored.replay(event(i))
    print(json.dumps(dict(refused_max_id=True, accepted=LIMIT + 1, accepted_after_restart=2)),
          flush=True)


async def pressure(bin_dir, guilds):
    latency = []
    errors = Counter()
    memory = {}
    with tempfile.TemporaryDirectory(prefix="receipts-") as folder:
        journal = Path(folder)
        async with session(bin_dir, guilds, journal) as gateway:
            memory["initial"] = gateway.memory()
            sent = 0
            # Isolar as sentinelas para que estejam concluídas antes de
            # cruzar os limites, mesmo com várias guildas em paralelo.
            for stop in (1, 2, LIMIT, LIMIT + 1, COUNT - LIMIT - 1, COUNT - LIMIT,
                         COUNT - LIMIT + 1, COUNT):
                while sent < stop:
                    end = min(stop, sent + BURST)
                    batch = await gateway.send(map(event, range(sent + 1, end + 1)))
                    for error, ns in batch.values():
                        latency.append(ns)
                        if error:
                            errors[error] += 1
                    sent = end
                if stop not in (LIMIT, LIMIT + 1, COUNT):
                    continue
                memory[str(stop)] = gateway.memory()
                if stop == LIMIT:
                    await gateway.replay(event(1))
                    await gateway.replay(event(LIMIT))
                else:
                    await gateway.replay(event(stop - LIMIT), stale=True)
                    await gateway.replay(event(stop - LIMIT + 1))
                    await gateway.replay(event(stop))
            # Um ID inédito dentro da janela entra uma vez. Abaixo do piso,
            # até um ID inédito fica vedado, pois pode ser uma reentrega.
            await gateway.probe(event(2) - 1, "stale")
            late = event(COUNT) - 1
            await gateway.probe(late, None)
            await gateway.replay(late)
            pool = await gateway.control({"metrics": True})
            before = gateway.refusals

        # Descarte real da saída do filho. O chamador não tem a resposta
        # nem como saber pelo pipe se o primeiro envio produziu efeito.
        missing = event(COUNT + 1)
        rows = [*setup(guilds), message(missing, guilds, 2)]
        subprocess.run(argv(bin_dir, journal), input=b"".join(map(line, rows)),
                       env={}, stdout=subprocess.DEVNULL, check=True, timeout=30)
        async with session(bin_dir, guilds, journal) as restored:
            await restored.replay(event(1), stale=True)
            await restored.replay(event(COUNT))
            await restored.replay(late)
            await restored.replay(missing)
            await restored.probe(event(COUNT + 2), None)
            after = restored.refusals
        size = sum(p.stat().st_size for p in journal.rglob("*") if p.is_file())

    latency.sort()
    assert len(latency) == COUNT
    print(json.dumps(dict(guilds=guilds, ids=COUNT, burst=BURST,
                          p50_ms=round(latency[COUNT // 2 - 1] / 1e6, 3),
                          p95_ms=round(latency[COUNT * 95 // 100 - 1] / 1e6, 3),
                          memory_kib=memory, journal_bytes=size, refusals=errors,
                          probes=before, after_restart=after, pool=pool)), flush=True)
    assert not errors, errors


async def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("bin_dir", type=Path)
    args.add_argument("--finite", action="store_true", help="Verificar os dois limites originais")
    options = args.parse_args()
    if options.finite:
        await finite(options.bin_dir)
        await interrupted_feedback(options.bin_dir, finite_mode=True)
    else:
        await interrupted_feedback(options.bin_dir)
        await refused_max_id(options.bin_dir)
        for guilds in (100, 1):
            await pressure(options.bin_dir, guilds)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Os testes exigem os asserts do Python habilitados")
    asyncio.run(main())
