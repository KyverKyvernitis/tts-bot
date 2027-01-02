"""Reutiliza os testes integrados originais com --receipts em cada núcleo.

python3 -I -B crates/guild-source/lab/continuous.py target/debug/hybrid-gateway
"""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile


def run(binary, mongo):
    lab = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="gateway-continuous-") as tmp:
        # Os controladores fornecem só o executável e limpam o ambiente.
        # exec preserva o PID inspecionado pelo supervisor e pelo teste de RSS.
        launcher = Path(tmp) / "hybrid-gateway"
        launcher.write_text(f"""#!{sys.executable} -I
import os, sys, tempfile
binary = {str(binary.resolve(strict=True))!r}
assert sys.argv[1] in ("--port", "--fixture")
i = 3 if sys.argv[1] == "--port" else 2
folder = tempfile.mkdtemp(dir={tmp!r})
os.execv(binary, [binary, *sys.argv[1:i], "--receipts", folder, *sys.argv[i:]])
""", encoding="utf-8")
        launcher.chmod(0o700)
        subprocess.run([sys.executable, "-I", "-B", lab / "supervised.py", launcher], check=True)
        if mongo:
            subprocess.run(["node", "--import", "tsx", lab / "hybrid.mjs", tmp],
                           cwd=lab.parents[2] / "dashboard/backend", check=True)
        journals = list(Path(tmp).glob("*/receipts.wal"))
        assert len(journals) == (5 if mongo else 1) and all(
            p.stat().st_size > 48 for p in journals
        ), journals


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--mongo", action="store_true")
    options = parser.parse_args()
    run(options.binary, options.mongo)
