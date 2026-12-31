"""Compara os dois executáveis por NDJSON sem instrumentar o caminho quente.

python -I -B crates/bot/tests/legacy/measure.py target/release/examples/legacy_feedback

Latência de lote desde a escrita até cada linha completa. A CPU e o RSS somam
os processos medidos, sem o controlador. RSS amostrado a cada 120 respostas.
"""
import asyncio
from itertools import count
import json
from pathlib import Path
import sys
from time import perf_counter

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
from differential import CAPACITY, STATS, check, click, laboratory, line, percentiles, ping, ping_replies, reply


def rss(processes):
    return round(sum(p.memory_info().rss for p in processes) / 2**20, 2)


def cpu(processes):
    times = [p.cpu_times() for p in processes]
    return sum(t.user + t.system for t in times)


async def run_load(lab, processes, ids, expected, per_route, width):
    # O mesmo conjunto rotativo com 1 ou 24 pedidos enviados de uma vez.
    rows = []
    for _ in range(per_route):
        req = click(next(ids))
        rows.append((line(req), reply(req, "resolve_confirmation")))
        for slash in (False, True):
            rows.append((line(ping(next(ids), slash)), expected[slash]))
    latency = {"feedback": [], "prefix": [], "slash": []}
    if lab.helper:
        attempts = (await lab.ask(STATS))["attempts"]
    memory = rss(processes)
    baseline = cpu(processes)
    start = perf_counter()
    for i in range(0, len(rows), width):
        batch = rows[i:i + width]
        data = b"".join(raw for raw, _ in batch)
        prompts = {item["event_id"]: item for _, item in batch if "event_id" in item}
        pings = [item for _, item in batch if "event_id" not in item]
        sent = perf_counter()
        lab.core.stdin.write(data)
        await lab.core.stdin.drain()
        replies = []
        for _ in batch:
            raw = await lab.core.stdout.readline()
            replies.append((raw, perf_counter() - sent))
        for raw, elapsed in replies:
            item = json.loads(raw)
            if "event_id" in item:
                check.assertEqual(item, prompts.pop(item["event_id"]))
                kind = "feedback"
            else:
                check.assertEqual(item, pings.pop(0))
                kind = "slash" if item["result"]["ephemeral"] else "prefix"
            latency[kind].append(elapsed)
        if (i + len(batch)) % 120 == 0:
            memory = max(memory, rss(processes))
    wall = perf_counter() - start
    consumed = cpu(processes) - baseline
    report = dict(per_route=per_route, batch=width, wall_ms=round(1000 * wall, 2),
                  cpu_ms=round(consumed * 1000, 2), cpu_one_core_pct=round(consumed / wall * 100, 1),
                  sampled_rss_mib=max(memory, rss(processes)),
                  latency_ms={k: percentiles(v) for k, v in latency.items()})
    if lab.helper:
        stats = await lab.ask(STATS)
        check.assertEqual(stats["attempts"] - attempts, per_route)
        check.assertEqual((stats["queued"], stats["in_flight"]), (0, 0))
        check.assertLessEqual(stats["peak"], CAPACITY)
        report["queue"] = stats
    return report


async def measure(binary):
    ids = count(101)
    async with asyncio.timeout(60), laboratory(binary) as lab:
        request = click(next(ids))
        check.assertEqual(await lab.ask(request), reply(request, "resolve_confirmation"))
        startup = 1000 * (perf_counter() - lab.start)
        processes = [psutil.Process(p.pid) for p in (lab.core, lab.helper) if p]
        report = dict(path=str(binary) if binary else "python", until_prompt_ms=round(startup, 2),
                      helper_socket_ms=round(lab.helper_ms, 2) if binary else None,
                      initial_rss_mib=rss(processes))
        expected = await ping_replies(lab.state)
        await run_load(lab, processes, ids, expected, 32, 1)
        report["serial"] = await run_load(lab, processes, ids, expected, 600, 1)
        report["burst"] = await run_load(lab, processes, ids, expected, 600, 3 * CAPACITY)
        print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(measure(None))
    asyncio.run(measure(Path(sys.argv[1]).resolve(strict=True)))
