"""Isolated controls for prove-tts-native.py.

Pass OSAKA_RELEASE_BIN and TTS_PROOF_PACKAGE_{A,B}, TTS_PROOF_SHA_{A,B}
to run --version-json on trusted local builds. TTS_PROOF_LIVE=1 additionally
requires private Unix sockets and starts our own test children. No external
service is used.
"""

from contextlib import nullcontext
import hashlib
import http.client
import importlib.util
import io
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import test_tts_native_recovery as recovery
else:
    import test_tts_native_recovery as recovery


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prove-tts-native.py"
spec = importlib.util.spec_from_file_location("native_proof", SCRIPT)
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)
LIVE = os.environ.get("TTS_PROOF_LIVE") == "1"
PACKAGES = ("TTS_PROOF_PACKAGE_A", "TTS_PROOF_SHA_A", "TTS_PROOF_PACKAGE_B", "TTS_PROOF_SHA_B")
REPLY = {"ok": True, "native": True, "available": True, "pid": 212, "protocol": 1,
         "state": "ready", "runtime_kind": "rust", "native_version": "1.0.0"}


class SyntheticControls(unittest.TestCase):
    def test_stale_or_invalid_reply(self):
        proof.validate_reply(REPLY, 212)
        for field, value in (("pid", 211), ("pid", 212.0), ("protocol", True),
                             ("protocol", 2), ("state", "stale"), ("native", 1)):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                proof.validate_reply(dict(REPLY, **{field: value}), 212)

    def test_socket_peer_checked_before_sending_task(self):
        with patch.object(proof.socket, "socket") as factory:
            client = factory.return_value.__enter__.return_value
            client.getsockopt.return_value = struct.pack("iII", 211, os.getuid(), os.getgid())
            with self.assertRaisesRegex(ValueError, "peer PID"):
                proof.request_json(SimpleNamespace(pid=212), "synthetic", task=True)
            client.sendall.assert_not_called()

    def test_partial_http_reply_is_not_a_receipt(self):
        # The JSON itself parses, but the advertised body is one byte longer.
        body = json.dumps(REPLY).encode()
        headers = (f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                   f"Content-Length: {len(body) + 1}\r\n\r\n")
        with patch.object(proof.socket, "socket") as factory:
            client = factory.return_value.__enter__.return_value
            client.getsockopt.return_value = struct.pack("iII", 212, os.getuid(), os.getgid())
            client.makefile.return_value = io.BytesIO(headers.encode() + body)
            with self.assertRaises(http.client.IncompleteRead):
                proof.request_json(SimpleNamespace(pid=212), "synthetic", task=True)

    def test_health_is_not_a_task_receipt(self):
        process = SimpleNamespace(pid=212, poll=lambda: None)
        for failure, error in ((TimeoutError("lost"), TimeoutError), (dict(REPLY, pid=211), ValueError),
                               (dict(REPLY, native_version="old"), ValueError)):
            with self.subTest(failure=failure), \
                    patch.object(proof, "worker_child", return_value=nullcontext((process, "synthetic"))), \
                    patch.object(proof, "worker_identity", return_value="a" * 64), \
                    patch.object(proof, "request_json", side_effect=[REPLY, failure]) as request:
                with self.assertRaises(error):
                    proof.serve(None, {"version": REPLY["native_version"]})
                self.assertEqual(request.call_count, 2)

    def test_probe_cannot_double_as_serving_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            fixture = recovery.package(base, recovery.ANDROID, "A")
            pkg = proof.package(fixture.manifest_path.parent, fixture.pin)
            receipt = dict(pid=212, role="probe", protocol=1, worker_health="ready",
                           worker_sha256=pkg.worker_sha256, native_version="1.0.0", http_status=200,
                           response="GET /health", exited=True, socket_closed=True, cache_empty=True)
            stale = dict(receipt, role="serve", response="POST /task tts_agent_status")
            with patch.object(proof, "probe", side_effect=[dict(receipt, pid=211), receipt]), \
                    patch.object(proof, "serve", return_value=stale) as serve:
                with self.assertRaisesRegex(RuntimeError, "receipt"):
                    proof.select(base / "runtime", pkg, None, None)
                serve.assert_called_once()

    def test_identical_bytes_at_another_inode_do_not_identify_a_child(self):
        # Only an idle Python child. No worker or socket is involved in this control.
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / "tts-worker"
            shutil.copyfile(sys.executable, worker)
            sha = hashlib.sha256(worker.read_bytes()).hexdigest()
            manifest = {"artifacts": [{"name": worker.name, "bytes": worker.stat().st_size, "sha256": sha}]}
            command = [sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.buffer.read(1)"]
            with subprocess.Popen(command, cwd=tmp, stdin=subprocess.PIPE, env={}) as child:
                try:
                    with Path(f"/proc/{child.pid}/exe").open("rb") as image:
                        self.assertEqual(proof.worker_digest(image, manifest), sha)
                    with self.assertRaisesRegex(ValueError, "inode mismatch"):
                        proof.worker_identity(child, worker.parent, manifest)
                finally:
                    child.stdin.close()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        raise
            with self.assertRaisesRegex(RuntimeError, "exited"):
                proof.worker_identity(child, worker.parent, manifest)

    @unittest.skipUnless(os.environ.get("OSAKA_RELEASE_BIN"), "provide the Rust verifier")
    def test_distinct_helpers_do_not_prove_different_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = (recovery.package(Path(tmp).resolve(), recovery.GNU, name) for name in "AB")
            left, right = a.manifest_path.parent, b.manifest_path.parent
            shutil.copyfile(left / "tts-worker", right / "tts-worker")
            b.manifest["artifacts"][0] = a.manifest["artifacts"][0]
            raw = json.dumps(b.manifest).encode()
            b.manifest_path.write_bytes(raw)
            args = SimpleNamespace(package_a=left, sha_a=a.pin, package_b=right,
                                   sha_b=hashlib.sha256(raw).hexdigest(),
                                   verifier=Path(os.environ["OSAKA_RELEASE_BIN"]), target=recovery.GNU)
            with patch.object(proof.installer, "current_target", return_value=recovery.GNU), \
                    patch.object(proof, "worker_child", side_effect=AssertionError("same worker")):
                with self.assertRaisesRegex(RuntimeError, "identical worker"):
                    proof.prove(args)

    @unittest.skipUnless(os.environ.get("OSAKA_RELEASE_BIN"), "provide the Rust verifier")
    def test_orchestration_with_simulated_replies(self):
        # Deliberately synthetic PIDs and replies. Use the real installer and snapshot verifier.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            a, b = (recovery.package(base, recovery.GNU, name) for name in "AB")
            args = SimpleNamespace(package_a=a.manifest_path.parent, sha_a=a.pin,
                                   package_b=b.manifest_path.parent, sha_b=b.pin,
                                   verifier=Path(os.environ["OSAKA_RELEASE_BIN"]), target=recovery.GNU)
            pids = iter(range(101, 109))

            def receipt(directory, manifest, role):
                return dict(pid=next(pids), role=role, protocol=1, native_version=manifest["version"],
                            worker_sha256=recovery.check(directory, manifest)["worker_sha256"],
                            response="POST /task tts_agent_status" if role == "serve" else "GET /health",
                            http_status=200, worker_health="ready", exited=True, socket_closed=True, cache_empty=True)

            with patch.object(proof.installer, "current_target", return_value=recovery.GNU), \
                    patch.object(proof, "probe", side_effect=lambda *x: receipt(*x, "probe")), \
                    patch.object(proof, "serve", side_effect=lambda *x: receipt(*x, "serve")):
                report = proof.prove(args)
            self.assertTrue(report["ok"])
            self.assertFalse(report["synthesis_verified"])
            self.assertFalse(report["playback_verified"])
            self.assertEqual([s["release"] for s in report["stages"]], [a.identity, b.identity, a.identity])
            self.assertEqual([s["previous"] for s in report["stages"]], [None, a.identity, b.identity])
            self.assertEqual([s["serving"]["pid"] for s in report["stages"]], [103, 106, 108])


@unittest.skipUnless(LIVE or any(os.environ.get(key) for key in PACKAGES), "provide both pinned packages")
class PinnedControls(unittest.TestCase):
    def setUp(self):
        missing = [key for key in (*PACKAGES, "OSAKA_RELEASE_BIN") if not os.environ.get(key)]
        if missing:
            self.fail("Missing " + ", ".join(missing))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "runtime"
        self.verifier = Path(os.environ["OSAKA_RELEASE_BIN"])
        self.target = proof.installer.current_target()
        self.a, self.b = (proof.package(Path(os.environ["TTS_PROOF_PACKAGE_" + label]),
                                      os.environ["TTS_PROOF_SHA_" + label]) for label in "AB")
        proof.audit(self.verifier, self.target, self.a, self.b)
        self.assertNotEqual(self.a.worker_sha256, self.b.worker_sha256)

    def test_selected_version_commands_without_http(self):
        # A separate CLI diagnostic. It must never stand in for a live socket proof.
        def version_only(directory, manifest):
            worker = directory / "tts-worker"
            with worker.open("rb") as stream:
                sha = proof.worker_digest(stream, manifest)
                with subprocess.Popen([worker, "--version-json"], env={}, cwd=self.base,
                                      stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE) as child:
                    try:
                        # This short-lived command may exit before /proc can be sampled.
                        # The live HTTP proof separately requires a matching image twice.
                        try:
                            image = Path(f"/proc/{child.pid}/exe").open("rb")
                        except FileNotFoundError:
                            observed = None
                        else:
                            with image:
                                self.assertTrue(os.path.samestat(os.fstat(image.fileno()), os.fstat(stream.fileno())))
                                observed = proof.worker_digest(image, manifest)
                        out, _ = child.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)
                        raise
                    self.assertEqual(child.returncode, 0)
                self.assertTrue(os.path.samestat(os.fstat(stream.fileno()), worker.stat()))
            data = json.loads(out)
            self.assertIs(data["ok"], True)
            self.assertEqual(data["service"], "tts-worker")
            self.assertIs(type(data["protocol"]), int)
            self.assertEqual(data["protocol"], 1)
            self.assertEqual(data["version"], manifest["version"])
            self.assertEqual(data["target_arch"], self.target.split("-")[0])
            self.assertEqual(data["target_os"], "android" if self.target.endswith("android") else "linux")
            return {"cli_pid": child.pid, "worker_sha256": sha, "proc_exe_sha256": observed,
                    "cli": data, "http_verified": False}

        for label, pkg, previous in (("A", self.a, None), ("B", self.b, self.a), ("return-A", self.a, self.b)):
            status = proof.installer.install(pkg.directory / "manifest.json", self.root, target=self.target,
                                             manifest_sha256=pkg.pin, check=version_only)
            self.assertEqual(status["release"], pkg.release)
            self.assertEqual(status["health"]["worker_sha256"], pkg.worker_sha256)
            self.assertFalse(os.path.lexists(self.root / "transaction.json"))
            selected = (self.root / "current" / "tts-worker").stat()
            if previous is None:
                self.assertFalse(os.path.lexists(self.root / "previous"))
                initial = selected
            else:
                evidence = proof.audit(self.verifier, self.target, pkg, previous, self.root)
                self.assertIs(evidence["running_process_verified"], False)
            if label == "return-A":
                self.assertTrue(os.path.samestat(initial, selected))
            print(json.dumps({"stage": label, "release": pkg.release, "inode": selected.st_ino,
                              **status["health"]}, sort_keys=True))

    def test_socket_denial_cannot_pass_as_http_evidence(self):
        args = SimpleNamespace(package_a=self.a.directory, sha_a=self.a.pin, package_b=self.b.directory,
                               sha_b=self.b.pin, verifier=self.verifier, target=self.target)
        report = {}
        with patch.object(proof.socket, "socket", side_effect=PermissionError(1, "denied")):
            with self.assertRaises(PermissionError):
                proof.prove(args, report)
        self.assertFalse(report["ok"])
        self.assertFalse(report["http_verified"])
        self.assertEqual(report["stage"], "A")
        self.assertEqual(report["stages"], [])

    def test_wrong_pin_or_damaged_package_cannot_start(self):
        bad = self.base / "bad-b"
        bad.mkdir()
        for file in ["manifest.json"] + [item["file"] for item in self.b.manifest["artifacts"]]:
            shutil.copyfile(self.b.directory / file, bad / file)
        args = SimpleNamespace(package_a=self.a.directory, sha_a=self.a.pin, package_b=bad,
                               sha_b=self.a.pin, verifier=self.verifier, target=self.target)
        with patch.object(proof, "worker_child", side_effect=AssertionError("unverified package")) as start:
            report = {}
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                proof.prove(args, report)
            self.assertIs(report["ok"], False)
            args.sha_b = self.b.pin
            with (bad / "tts-worker").open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                last = stream.read(1)
                stream.seek(-1, os.SEEK_END)
                stream.write(bytes([last[0] ^ 1]))
            with self.assertRaisesRegex(RuntimeError, "artifact_hash"):
                proof.prove(args, report)
            self.assertIs(report["ok"], False)
            start.assert_not_called()

    def test_interruption_requires_recovery_before_pair_check(self):
        # Simulated probe only. Neither installation metadata nor recovery proves a live PID.
        a, b = (recovery.Package(pkg.directory / "manifest.json", pkg.manifest, pkg.pin, pkg.release)
                for pkg in (self.a, self.b))
        recovery.activate(self.root, a)
        recovery.activate(self.root, b)
        for edge, current, previous in (("before", self.b, self.a), ("after", self.a, self.b)):
            with self.subTest(edge=edge):
                child = multiprocessing.get_context("spawn").Process(
                    target=recovery.interrupt, args=(self.root, a, ("replace", "status.json"), edge))
                child.start()
                child.join(30)
                if child.is_alive():
                    child.kill()
                    child.join()
                    self.fail("interrupted installer did not exit")
                self.assertEqual(child.exitcode, recovery.CRASH)
                with self.assertRaisesRegex(RuntimeError, "journal_unresolved"):
                    proof.audit(self.verifier, self.target, current, previous, self.root)
                for _ in range(2):
                    proof.installer.recover(self.root)
                    report = proof.audit(self.verifier, self.target, current, previous, self.root)
                    self.assertIs(report["snapshot_verified"], True)
                    self.assertIs(report["running_process_verified"], False)

    @unittest.skipUnless(LIVE, "set TTS_PROOF_LIVE=1 for two live workers")
    def test_old_worker_still_responding_on_its_private_socket(self):
        def install(pkg):
            proof.installer.install(pkg.directory / "manifest.json", self.root, target=self.target,
                                    manifest_sha256=pkg.pin, check=proof.probe)

        install(self.a)
        current = self.root / "current"
        with proof.worker_child(current, self.a.manifest) as (old, old_path):
            install(self.b)
            proof.audit(self.verifier, self.target, self.b, self.a, self.root)
            with proof.worker_child(current, self.b.manifest) as (new, new_path):
                proof.verify_responder(old, old_path, self.root / "previous", self.a.manifest, task=True)
                proof.verify_responder(new, new_path, current, self.b.manifest, task=True)
                self.assertNotEqual(old.pid, new.pid)
                with self.assertRaisesRegex(ValueError, "peer PID"):
                    proof.verify_responder(new, old_path, current, self.b.manifest, task=True)
                with self.assertRaisesRegex(ValueError, "inode mismatch"):
                    proof.worker_identity(old, current, self.b.manifest)


if __name__ == "__main__":
    unittest.main()
