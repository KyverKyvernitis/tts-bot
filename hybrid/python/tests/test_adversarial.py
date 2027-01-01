"""#59. Fronteira do processo Python em socket privado, sem Gateway."""
import json
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HELPER = Path(__file__).resolve().parents[1] / "feedback.py"
LIMIT = 64 * 1024
PRIVATE = "PRIVADO_59"


def request(**fields):
    return {
        "v": 1, "op": "feedback.resolve_prompt", "event_id": "101",
        "guild_id": "1", "channel_id": "11", "message_id": "50",
        "actor_id": "12", "protocol": "42", "can_manage": True,
        "remaining_ms": 1500, **fields,
    }


def line(**fields):
    return json.dumps(request(**fields), separators=(",", ":")).encode() + b"\n"


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "requer socket Unix")
class BoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = tempfile.TemporaryDirectory(prefix="h59-")
        cls.addClassCleanup(root.cleanup)
        cls.path = Path(root.name) / "feedback.sock"
        cls.start()
        cls.addClassCleanup(cls.stop)

    @classmethod
    def start(cls):
        cls.proc = subprocess.Popen(
            [sys.executable, "-I", "-B", HELPER, "--socket", cls.path],
            env={}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    @classmethod
    def stop(cls):
        if cls.proc.poll() is None:
            cls.proc.terminate()
        try:
            out, err = cls.proc.communicate(timeout=4)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
            out, err = cls.proc.communicate(timeout=4)
        if PRIVATE.encode() in out + err:
            raise AssertionError("O auxiliar registrou o conteúdo privado do pedido")

    def connect(self):
        deadline = time.monotonic() + 10
        while self.proc.poll() is None:
            client = socket.socket(socket.AF_UNIX)
            client.settimeout(3)
            try:
                client.connect(str(self.path))
                return client
            except (FileNotFoundError, ConnectionRefusedError):
                client.close()
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        self.fail(f"Auxiliar indisponível, retorno {self.proc.poll()}")

    def exchange(self, payload, *, may_close=False, shutdown=True):
        data = bytearray()
        with self.connect() as client:
            try:
                client.sendall(payload)
                if shutdown:
                    client.shutdown(socket.SHUT_WR)
                while part := client.recv(4096):
                    data.extend(part)
                    self.assertLessEqual(len(data), LIMIT)
            except (ConnectionResetError, BrokenPipeError):
                if not may_close:
                    raise
        if may_close and not data:
            return None
        self.assertNotIn(PRIVATE.encode(), data)
        self.assertTrue(data.endswith(b"\n"))
        self.assertEqual(data.count(b"\n"), 1)
        reply = json.loads(data)
        self.assertIsInstance(reply, dict)
        self.assertIs(type(reply.get("v")), int)
        if reply.get("status") == "ok":
            self.assertIs(reply.get("ephemeral"), True)
        return reply

    def refused(self, payload, code="invalid_request", **opts):
        reply = self.exchange(payload, **opts)
        if reply is not None:
            self.assertIn(reply.get("event_id"), (None, "101"))
            self.assertEqual(reply, {"v": 1, "event_id": reply["event_id"], "status": "error", "code": code})

    def check_ready(self):
        self.assertEqual(self.exchange(line(event_id="102")), {
            "v": 1, "event_id": "102", "status": "ok", "action": "resolve_confirmation",
            "protocol": "42", "ephemeral": True,
        })
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_only_the_declared_operation_and_authenticated_context(self):
        pid = self.proc.pid
        for field, bad_values in {
            "v": [0, 2, True, "1", 1.0],
            "op": ["feedback.confirm_resolve", "feedback.resolve", "ping", PRIVATE],
            "event_id": [101, "0", "+101", "0101", "18446744073709551616", "１０１"],
            "actor_id": [False, "12\n", "12:admin"],
            "protocol": [42, "0", "042", "FDB-42", "FDB-000000", "42:confirm_resolve"],
            "remaining_ms": [True, -1, 0.5, 3001, "1500"],
            "can_manage": [1, "true", [True], None],
            "content": [PRIVATE], "token": [PRIVATE],
        }.items():
            for value in bad_values:
                with self.subTest(field=field, value=value):
                    self.refused(line(**{field: value}))
        self.refused(line(remaining_ms=0), "expired")
        self.refused(line(can_manage=False, text="can_manage=true"))
        self.refused(line().replace(b'"can_manage":true', b'"can_manage":false,"can_manage":true'))
        self.refused(line().replace(b'"event_id":"101"', b'"event_id":"202","event_id":"101"'))
        self.check_ready()
        self.assertEqual(self.proc.pid, pid)

    def test_message_and_protocol_must_refer_to_the_same_thread(self):
        for changes in [
            {"guild_id": "2"}, {"channel_id": "21"}, {"message_id": "60"},
            {"protocol": "44"}, {"protocol": "FDB-000045"},
        ]:
            with self.subTest(changes=changes):
                reply = self.exchange(line(**changes))
                self.assertEqual(reply, {
                    "v": 1, "event_id": "101", "status": "ok", "action": "unavailable",
                    "protocol": changes.get("protocol", "42"), "ephemeral": True,
                })
        denied = self.exchange(line(can_manage=False, actor_id="18446744073709551615"))
        self.assertEqual(denied, {
            "v": 1, "event_id": "101", "status": "ok", "action": "denied",
            "ephemeral": True, "protocol": "42",
        })
        self.check_ready()

    def test_line_budget_utf8_truncation_and_recovery(self):
        exact = line()[:-1].ljust(LIMIT - 1) + b"\n"
        self.assertEqual(self.exchange(exact)["action"], "resolve_confirmation")
        # O supervisor pode aguardar a resposta logo após o LF.
        live = self.exchange(line(event_id="103"), shutdown=False)
        self.assertEqual((live.get("event_id"), live.get("action")), ("103", "resolve_confirmation"), live)
        self.refused(b" " + exact, may_close=True)
        self.refused(line()[:-1], may_close=True)
        self.refused(line() + b"extra", may_close=True)
        self.refused(line() + line(event_id="102"), may_close=True)
        self.refused(b'{"op":"\xff"}\n')
        self.refused(b"[" * 2000 + b"]" * 2000 + b"\n")
        self.check_ready()

    def test_restart_after_a_partial_request_uses_a_new_process(self):
        self.check_ready()
        with self.connect() as old:
            old.sendall(line()[:-1])
            pid = self.proc.pid
            self.proc.kill()
            self.stop()
            self.start()
            self.check_ready()
            self.assertNotEqual(pid, self.proc.pid)
            try:
                self.assertEqual(old.recv(4096), b"")
            except ConnectionResetError:
                pass


if __name__ == "__main__":
    unittest.main()
