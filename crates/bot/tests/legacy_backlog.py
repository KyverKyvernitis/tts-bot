"""#59. Execute com o caminho do exemplo legacy_feedback como único argumento.

O ouvinte local simula um auxiliar travado no accept. O binário Rust é real.
"""
import json
from pathlib import Path
from select import select
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack


def bind(resources, path):
    server = resources.enter_context(socket.socket(socket.AF_UNIX))
    server.bind(str(path))
    path.chmod(0o600)
    server.listen(1)
    server.settimeout(2)
    return server


def prompt(event_id, ms=1500):
    return {
        "v": 1, "op": "feedback.resolve_prompt", "event_id": event_id, "guild_id": "1",
        "channel_id": "11", "message_id": "50", "actor_id": "12", "protocol": "42",
        "can_manage": True, "remaining_ms": ms,
    }


def send(core, value):
    if isinstance(value, dict):
        value = json.dumps(value).encode()
    core.stdin.write(value + b"\n")
    core.stdin.flush()


def read(core):
    if not select([core.stdout], [], [], 3)[0]:
        raise TimeoutError("O núcleo não respondeu")
    return json.loads(core.stdout.readline())


def stats(core):
    send(core, {"op": "legacy.stats"})
    reply = read(core)
    assert reply["op"] == "legacy.stats" and reply["pid"] == core.pid, reply
    assert reply["capacity"] == 1 and reply["peak"] <= 1
    return reply


def error(core, event_id, code):
    actual = read(core)
    assert actual == {"v": 1, "event_id": event_id, "status": "error", "code": code}, actual


def run(binary):
    with ExitStack() as resources:
        path = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="h59-"))) / "s"
        old = bind(resources, path)
        # Em Linux, listen(1) retém dois clientes no socket Unix. Confirme que
        # a próxima abertura bloquearia antes de iniciar o adaptador.
        for _ in range(2):
            stream = resources.enter_context(socket.socket(socket.AF_UNIX))
            stream.settimeout(2)
            stream.connect(str(path))
        with socket.socket(socket.AF_UNIX) as probe:
            probe.setblocking(False)
            try:
                probe.connect(str(path))
            except BlockingIOError:
                pass
            else:
                raise AssertionError("o backlog não está cheio")

        core = resources.enter_context(subprocess.Popen(
            [binary, "--socket", path, "--capacity", "1"], env={},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        ))
        resources.callback(core.kill)
        send(core, b'{"op":"observe","guild_id":"1","records":[{"x":1e999}]}')
        error(core, None, "invalid_request")
        send(core, prompt("100", 250))
        error(core, "100", "expired")
        deadline = time.monotonic() + 1
        while stats(core)["in_flight"]:
            if time.monotonic() >= deadline:
                raise TimeoutError("connect reteve o trabalhador após o prazo")
            time.sleep(0.01)
        send(core, prompt("100"))
        error(core, "100", "duplicate")
        send(core, prompt("101"))
        error(core, "101", "busy")

        # Sem liberar a escuta antiga, substitua o nó no mesmo caminho.
        path.unlink()
        new = bind(resources, path)
        send(core, prompt("102"))
        with new.accept()[0] as client:
            client.settimeout(2)
            with client.makefile("rb") as incoming:
                payload = incoming.read(65_537)
            assert payload.endswith(b"\n") and payload.count(b"\n") == 1
            request = json.loads(payload)
            assert 0 < request["remaining_ms"] <= 1500
            assert request == prompt("102", request["remaining_ms"])
            expected = {"v": 1, "event_id": "102", "status": "ok", "action": "resolve_confirmation",
                        "ephemeral": True, "protocol": "42"}
            client.sendall(json.dumps(expected).encode() + b"\n")
        assert read(core) == expected

        # Drene os dois ocupantes originais. Um connect tardio pode finalmente
        # abrir um descritor em qualquer um dos caminhos, sem transmitir bytes.
        for _ in range(2):
            old.accept()[0].close()
        for listener in select([old, new], [], [], 0.5)[0]:
            with listener.accept()[0] as late:
                late.settimeout(1)
                assert late.recv(1) == b"", "pedido expirado enviado tardiamente"
        final = stats(core)
        assert final["attempts"] == 3 and final["in_flight"] == final["queued"] == 0, final
        core.stdin.close()
        assert core.wait(timeout=3) == 0
        assert not core.stderr.read()
        assert not core.stdout.read()
        print(json.dumps(final))


if __name__ == "__main__":
    if not __debug__ or not sys.platform.startswith("linux"):
        raise SystemExit("Requer Linux e Python sem otimização.")
    run(Path(sys.argv[1]).resolve())
