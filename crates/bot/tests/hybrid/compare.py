"""Medição Linux da mesma cog com processos aquecidos. Sem rede nem banco."""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time


def metrics(pids):
    ticks, pss = 0, 0
    for pid in pids:
        root = Path("/proc") / str(pid)
        fields = (root / "stat").read_text().rsplit(")", 1)[1].split()
        ticks += int(fields[11]) + int(fields[12])
        value = next(line for line in (root / "smaps_rollup").read_text().splitlines()
                     if line.startswith("Pss:"))
        pss += int(value.split()[1])
    return ticks / os.sysconf("SC_CLK_TCK"), pss


def sample(root, binary, mode, event, hybrid):
    # A raiz b tem a versão reaplicada. A rota direta usa a mesma cópia.
    cmd = ([binary, mode, root, sys.executable, "a"] if hybrid else
           [sys.executable, "-I", "-B", "-u", root / "releases/b/hybrid/python/feedback.py", "--stdio"])
    elapsed = []
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={}) as proc:
        try:
            for i in range(1050):
                payload = dict(event, event_id=str(i + 1000))
                job = dict(kind="feedback", id=i, event=payload) if hybrid else payload
                data = json.dumps(job).encode() + b"\n"
                if i == 50:
                    pids = [proc.pid, reply["worker_pid"]] if hybrid else [proc.pid]
                    start_cpu, _ = metrics(pids)
                start = time.perf_counter_ns()
                proc.stdin.write(data)
                proc.stdin.flush()
                line = proc.stdout.readline()
                delta = time.perf_counter_ns() - start
                reply = json.loads(line)
                result = reply["result"] if hybrid else reply
                assert result == dict(v=1, event_id=payload["event_id"], status="ok", protocol="42",
                                      action="resolve_confirmation", ephemeral=True)
                if i >= 50:
                    elapsed.append(delta / 1000)
            end_cpu, pss = metrics(pids)
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
    return dict(path="hybrid" if hybrid else "python", n=len(elapsed),
                p50_us=round(statistics.median(elapsed)),
                p95_us=round(statistics.quantiles(elapsed, n=100)[94]),
                cpu_ms=round((end_cpu-start_cpu) * 1000), pss_kib=pss)


def run(root, binary, mode, event):
    for hybrid in (False, True, True, False):
        print(json.dumps(sample(root, binary, mode, event, hybrid)))
