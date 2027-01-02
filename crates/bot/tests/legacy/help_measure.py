"""Carga local do mesmo adaptador com pacotes de uma e duas famílias.

python3 -I -B crates/bot/tests/legacy/help_measure.py "$bin" "$ref" [--runs 3]
Os tempos incluem NDJSON, decisão do Rust e ida e volta ao mesmo PID Python.
O controlador, o pacote em disco e a referência ficam fora das medições de memória.
"""
import argparse
from itertools import count
import json
from math import ceil
from pathlib import Path
from statistics import median
import sys
from time import perf_counter_ns

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
from help_support import Lab, STATS, check, confirmation, feedback, help_request, line


def memory(lab):
    snapshot = {}
    for name, process in (("python", lab.helper), ("rust", lab.core)):
        stats = psutil.Process(process.pid).memory_full_info()
        snapshot[name + "_rss_kib"] = stats.rss // 1024
        snapshot[name + "_pss_kib"] = stats.pss // 1024
    return snapshot


def percentiles(times):
    ordered = sorted(times)
    return {"p" + str(p): round(ordered[ceil(len(ordered)*p/100)-1] / 1000, 1) for p in (50, 95)}


def series(lab, ids, routes, repeats, width):
    subjects = (None, "ping", "category:voice", "cargos", "entry:join", "???")
    inputs = []
    for n in range(repeats):
        for route in routes:
            event = next(ids)
            if route == "feedback":
                row = feedback(event)
            else:
                row = help_request(event, route, subjects[n % len(subjects)], guild_id=str(1 + n % 2),
                                   actor_id=str(10_000 + event), bot_prefix=("Ω", "_")[n % 2])
            inputs.append((row, route, line(row)))

    attempts = lab.ask(STATS)["attempts"]
    latencies = {route: [] for route in routes}
    peak = memory(lab)
    for first in range(0, len(inputs), width):
        batch = inputs[first:first + width]
        raw = b"".join(row for _, _, row in batch)
        awaiting = {row["event_id"]: (row, kind) for row, kind, _ in batch}
        started = perf_counter_ns()
        lab.send(raw)
        timed = [(lab.read(), perf_counter_ns() - started) for _ in batch]
        # Leia o lote antes de validar para não somar o custo das asserções.
        for response, elapsed in timed:
            reply = json.loads(response)
            row, route = awaiting.pop(reply["event_id"])
            latencies[route].append(elapsed)
            if route == "feedback":
                check.assertEqual(reply, confirmation(row["event_id"]))
            else:
                check.assertEqual((reply["status"], reply["action"], reply["source"], reply["actor_id"]),
                                  ("ok", "help_card", route, row["actor_id"]))
                check.assertIs(reply["ephemeral"], route == "slash")
                check.assertTrue(reply["components"])
        check.assertFalse(awaiting)
        if (first + len(batch)) % 60 == 0:
            peak = {name: max(value, peak[name]) for name, value in memory(lab).items()}
    stats = lab.ask(STATS)
    check.assertEqual(stats["attempts"] - attempts, len(inputs))
    check.assertEqual((stats["queued"], stats["in_flight"]), (0, 0))
    check.assertLessEqual(stats["peak"], stats["capacity"])
    return dict(per_route=repeats, batch=width, sampled_peak=peak, queued_peak=stats["peak"],
                latency_us={name: percentiles(samples) for name, samples in latencies.items()})


def sample(binary, ref, utility):
    with Lab(ref, binary=binary, utility=utility, trace=False) as lab:
        ids = count(1)
        pid = lab.helper.pid
        series(lab, ids, ["feedback"], 60, 1)
        result = dict(python_pid=pid, rust_pid=lab.core.pid)
        result["baseline"] = series(lab, ids, ["feedback"], 300, 1)
        result["before"] = memory(lab)
        if utility:
            first = help_request(next(ids))
            start = perf_counter_ns()
            first_reply = lab.ask(first)
            result["first_card_us"] = round((perf_counter_ns()-start) / 1000, 1)
            check.assertEqual(first_reply["action"], "help_card")
            result["after_first"] = memory(lab)
            routes = ["feedback", "prefix", "slash"]
            series(lab, ids, routes, 20, 1)
            result["mixed"] = series(lab, ids, routes, 300, 1)
            result["burst"] = series(lab, ids, routes, 300, 12)
        else:
            result["burst"] = series(lab, ids, ["feedback"], 300, 12)
        result["after"] = memory(lab)
        check.assertEqual(lab.helper.pid, pid)
        check.assertIsNone(lab.helper.poll())
        check.assertFalse(lab.stderr())
        return result


def summarize(runs):
    """Mediana por célula. Não agregar amostras de processos distintos."""
    if isinstance(runs[0], dict):
        return {key: summarize([run[key] for run in runs])
                for key in runs[0] if not key.endswith("_pid")}
    return median(runs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs deve ser positivo")
    reports = []
    for i in range(args.runs):
        # Alterne a ordem para que a mesma família não seja sempre a primeira.
        report = {}
        for enabled in ((False, True) if i % 2 == 0 else (True, False)):
            report["two" if enabled else "one"] = sample(args.binary, args.reference, enabled)
        reports.append(report)
        print(json.dumps({"run": i + 1, **report}), flush=True)
    print(json.dumps({"median": summarize(reports)}))
