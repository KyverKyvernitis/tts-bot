#!/usr/bin/env bash
# Compila só o cliente da bancada, sem novo alvo nem dependência na aplicação.
set -euo pipefail
profile=${1:-debug}
args=()
case "$profile" in
    debug) ;;
    release) args=(--release) ;;
    *) echo "Use debug ou release" >&2; exit 2 ;;
esac
cargo build --locked -p bot --lib "${args[@]}" --message-format=json-render-diagnostics |
python3 -I -B -c '
import json, pathlib, subprocess, sys
libs = {}
for raw in sys.stdin:
    entry = json.loads(raw)
    if entry["reason"] != "compiler-artifact":
        continue
    name = entry["target"]["name"]
    if name in {"bot", "serde", "serde_json"}:
        for f in entry["filenames"]:
            if f.endswith(".rlib"):
                libs[name] = pathlib.Path(f)
target = libs["bot"].parent
cmd = ["rustc", "--edition=2021", "-Dwarnings", "-L", "dependency=" + str(target/"deps")]
if sys.argv[1] == "release":
    cmd += ["-Copt-level=3", "-Ccodegen-units=1", "-Clto=thin"]
for name in ("bot", "serde", "serde_json"):
    cmd += ["--extern", name + "=" + str(libs[name])]
subprocess.run(cmd + ["crates/bot/tests/legacy/help_lab.rs", "-o", target/"help_lab"], check=True)
print(target/"help_lab")
' "$profile"
