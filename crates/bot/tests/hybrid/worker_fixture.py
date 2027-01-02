"""Auxiliar exclusivo do teste de processo. Nenhum acesso a serviços externos."""
import json
import os
from pathlib import Path
import socket
import sys
import time

assert "DISCORD_TOKEN" not in os.environ and sys.flags.isolated
assert sys.argv[1] in ("--socket", "--stdio")
action = Path("cogs/palette/ui/label.py").read_text().strip()
if action == "startup_failure":
    raise SystemExit(1)

if action == "staging_wait":
    (Path.cwd().parents[1] / "staging").touch()
    time.sleep(2)


def respond(request, send):
    protocol = request["protocol"]
    event = request["event_id"]
    if protocol in ("REFUSE", "BUSY", "BUSY_WRONG"):
        reply = dict(v=1, event_id="789" if protocol == "BUSY_WRONG" else event,
                     status="error", code="internal-no-echo" if protocol == "REFUSE" else "busy")
        send(json.dumps(reply).encode() + b"\n")
        return
    if protocol == "HANG":
        time.sleep(8)
    if protocol == "CRASH":
        os._exit(9)
    if protocol == "TOO_BIG":
        send(b"a" * 65536 + b"\n")
        return
    if protocol == "SWAP":
        event = "789"
    result = action if request["can_manage"] or protocol == "FORGED" else "denied"
    if action == "bad_probe":
        result = "resolve_confirmation"
    reply = dict(v=1, event_id=event, status="ok", action=result,
                 ephemeral=True, protocol=protocol)
    send(json.dumps(reply).encode() + b"\n")


if sys.argv[1] == "--stdio":
    for line in sys.stdin.buffer:
        respond(json.loads(line), sys.stdout.buffer.write)
else:
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(sys.argv[2])
        listener.listen(4)
        while True:
            channel, _ = listener.accept()
            with channel, channel.makefile("rb") as stream:
                respond(json.loads(stream.readline(65537)), channel.sendall)
