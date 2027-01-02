"""Pacotes descartáveis e transporte local para a continuação da #59."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
from select import select
import socket
import subprocess
import sys
import tempfile
import time
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[4]
PYTHON = (sys.executable, "-I", "-B")
LIMIT = 65_536
STATS = {"op": "legacy.stats"}
check = TestCase()


def help_request(event=201, source="slash", subject="ping", **fields):
    return dict(v=1, op="help.open", event_id=str(event), guild_id="1", channel_id="11",
                actor_id="12", bot_prefix="_", source=source, subject=subject, remaining_ms=1500) | fields


def feedback(event):
    return dict(v=1, op="feedback.resolve_prompt", event_id=str(event), guild_id="1",
                channel_id="11", message_id="50", actor_id="12", protocol="42",
                can_manage=True, remaining_ms=1500)


def confirmation(event):
    return dict(v=1, event_id=str(event), status="ok", action="resolve_confirmation",
                ephemeral=True, protocol="42")


def line(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def wait_for(predicate, seconds=6):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("Processo local não avançou")
        time.sleep(0.005)


def stop(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=4)


class Lab(ExitStack):
    """Um PID de auxiliar por vez, opcionalmente atrás do consumidor Rust."""

    def __init__(self, reference, *, binary=None, utility=True, trace=False, delivery=False,
                 stdio=False, capacity=16):
        super().__init__()
        self.reference = Path(reference).resolve(strict=True)
        self.binary = Path(binary).resolve(strict=True) if binary else None
        self.utility = utility
        self.trace = trace
        self.delivery = delivery
        self.stdio = stdio
        self.capacity = capacity
        self.pending = bytearray()
        self.core = None

    def __enter__(self):
        super().__enter__()
        try:
            self.root = Path(self.enter_context(tempfile.TemporaryDirectory(prefix="help59-")))
            self.errors = self.enter_context(tempfile.TemporaryFile())
            self.bundle = self.root / "package"
            self.path = self.root / "s"
            self.stats = self.root / "observed.json"
            args = [] if self.utility else ["--feedback-only"]
            subprocess.run([*PYTHON, ROOT / "hybrid/python/bundle.py", "--reference", self.reference,
                            "--output", self.bundle, *args], cwd=self.root, env={}, check=True,
                           timeout=20, stdout=subprocess.DEVNULL)
            self.start_helper()
            if self.binary:
                extra = ["--delivery"] if self.delivery else []
                self.core = self.spawn(self.binary, "--socket", self.path, "--capacity",
                                       str(self.capacity), *extra)
            return self
        except BaseException:
            self.close()
            raise

    def spawn(self, *argv):
        child = self.enter_context(subprocess.Popen(
            argv, env={}, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.errors, bufsize=0,
        ))
        self.callback(stop, child)
        return child

    def start_helper(self):
        self.stats.unlink(missing_ok=True)
        args = ["--stdio"] if self.stdio else ["--socket", self.path]
        if self.trace:
            args.extend(["--stats", self.stats])
        self.helper = self.spawn(*PYTHON, self.bundle / "hybrid/python/feedback.py", *args)
        if self.stdio:
            return

        def ready():
            if self.helper.poll() is not None:
                raise AssertionError(self.stderr().decode(errors="replace")[-700:])
            if self.trace:
                return self.stats.exists() and self.snapshot()["pid"] == self.helper.pid
            if self.path.is_socket():
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(1)
                    try:
                        sock.connect(str(self.path))
                    except (FileNotFoundError, ConnectionRefusedError):
                        return False
                    return True
            return False
        wait_for(ready)

    def stderr(self):
        return os.pread(self.errors.fileno(), 65_536, 0)

    def snapshot(self):
        result = json.loads(self.stats.read_bytes())
        check.assertEqual(result["pid"], self.helper.pid)
        return result

    def socket_call(self, data):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(4)
            client.connect(str(self.path))
            client.sendall(data)
            with client.makefile("rb") as stream:
                response = stream.read(LIMIT + 1)
        check.assertLessEqual(len(response), LIMIT)
        check.assertTrue(response.endswith(b"\n"))
        check.assertEqual(response.count(b"\n"), 1)
        return json.loads(response)

    def send(self, data):
        output = self.core or self.helper
        rest = memoryview(data)
        while rest:
            written = output.stdin.write(rest)
            if not written:
                raise IOError("Falha ao escrever pedido local")
            rest = rest[written:]

    def read(self):
        pipe = (self.core or self.helper).stdout
        deadline = time.monotonic() + 5
        while b"\n" not in self.pending:
            if len(self.pending) > LIMIT or not select([pipe], [], [], max(deadline-time.monotonic(), 0))[0]:
                raise TimeoutError("Linha ausente ou excessiva")
            data = os.read(pipe.fileno(), LIMIT)
            if not data:
                raise EOFError(self.stderr().decode(errors="replace")[-700:])
            self.pending.extend(data)
        end = self.pending.index(10) + 1
        check.assertLessEqual(end, LIMIT)
        row = bytes(self.pending[:end])
        del self.pending[:end]
        return row

    def ask(self, request):
        raw = request if isinstance(request, bytes) else line(request)
        if self.core or self.stdio:
            self.send(raw)
            return json.loads(self.read())
        return self.socket_call(raw)
