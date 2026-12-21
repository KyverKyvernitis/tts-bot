"""Cross-build cache controls for the disposable worker proof.

The default tests simulate processes and the wire, with the real installer,
cache files and HTTP client. TTS_PROOF_LIVE=1 requires the pinned local packages.
"""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import test_tts_native_cache as cache_tests
else:
    import test_tts_native_cache as cache_tests

proof = cache_tests.proof
process_tests = cache_tests.process_tests
recovery = process_tests.recovery
KEY, SEGMENTED = cache_tests.KEY, cache_tests.SEGMENTED
SEQUENCE = [
    [("miss", KEY), ("write", KEY), ("hit", KEY), ("miss", SEGMENTED)],
    [("hit", KEY), ("miss", SEGMENTED), ("write", SEGMENTED), ("hit", SEGMENTED), ("hit", KEY)],
    [("hit", KEY), ("hit", SEGMENTED)],
]


def json_response(code, **fields):
    data = json.dumps(fields).encode()
    return (f"HTTP/1.1 {code} Reply\r\nConnection: close\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(data)}\r\n\r\n").encode() + data


def stream(data):
    head = (cache_tests.HEAD[:-2] + b"X-Core-Worker-Cache-Hit: true\r\nX-Core-Worker-Engine: gtts\r\n"
            b"X-Core-Worker-Audio-Format: mp3\r\nX-Core-Worker-Stream-Protocol: 2\r\n"
            b"X-Core-Worker-Version: 1.0.0\r\n\r\n")
    return head + b"%x\r\n" % len(data) + data + b"\r\n0\r\n\r\n"


class SimulatedWorkers:
    """A/B/A fixtures shared by the byte and PCM proofs."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        a, b = (recovery.package(Path(temp.name).resolve(), recovery.GNU, name) for name in "AB")
        self.args = SimpleNamespace(package_a=a.manifest_path.parent, sha_a=a.pin,
                                    package_b=b.manifest_path.parent, sha_b=b.pin,
                                    verifier=None, target=recovery.GNU, shared_cache=True)
        self.report = {}

    def respond(self, raw):
        head, body = raw.split(b"\r\n\r\n", 1)
        start, *lines = head.decode().split("\r\n")
        headers = dict(line.split(": ", 1) for line in lines)
        self.assertEqual(int(headers["Content-Length"]), len(body))
        if start == "POST /tts-agent/cache.raw HTTP/1.1":
            key = headers["x-core-cache-key"]
            self.assertEqual(headers["x-core-sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(headers["x-core-audio-format"], "mp3")
            self.calls[-1].append(("write", key))
            with (self.directory / (key + ".mp3")).open("xb") as file:
                file.write(body)
            return json_response(200, ok=True, cache_stored=True, size=len(body))

        self.assertEqual(start, "POST /tts-agent/synthesize.stream HTTP/1.1")
        query = json.loads(body)
        self.assertIs(query["cache_only"], True)
        self.assertEqual((query["cache_mode"], query["engine"], query["cache_key"]), ("only", "gtts", KEY))
        self.assertIs(type(query["startup_segments"]), bool)
        key = SEGMENTED if query["startup_segments"] else KEY
        path = self.directory / (key + ".mp3")
        if not path.exists():
            self.calls[-1].append(("miss", key))
            if self.fault == "fallback" and key == SEGMENTED:
                return stream((self.directory / (KEY + ".mp3")).read_bytes())
            return json_response(409, ok=False, cache_only=True, cache_hit=False,
                                 engine="gtts", error="busy" if self.fault == "busy" else "cache_miss")
        self.calls[-1].append(("hit", key))
        data = path.read_bytes()
        if len(self.calls) == 3 and key == SEGMENTED:
            if self.fault == "wrong_key":
                return json_response(409, ok=False, cache_only=True, cache_hit=False, engine="gtts", error="cache_miss")
            if self.fault == "swapped_reply":
                return stream((self.directory / (KEY + ".mp3")).read_bytes())
            if self.fault == "short_body":
                return stream(data[:-1])
            if self.fault == "short_eof":
                return stream(data)[:-1]
            if self.fault == "tail":
                return stream(data) + b"\x00"
        return stream(data)

    def change_at_exit(self):
        first = self.directory / (KEY + ".mp3")
        second = self.directory / (SEGMENTED + ".mp3")
        if self.fault == "partial":
            first.rename(first.with_suffix(".part"))
        if self.fault == "truncated_file":
            first.write_bytes(first.read_bytes()[:-1])
        if self.fault == "replaced":
            copy = first.with_suffix(".tmp")
            copy.write_bytes(first.read_bytes())
            copy.replace(first)
        if self.fault == "swapped_files":
            a, b = first.read_bytes(), second.read_bytes()
            first.write_bytes(b)
            second.write_bytes(a)
        if self.fault == "shutdown":
            raise RuntimeError("child exit failed")

    @contextmanager
    def child(self, directory, manifest, *, cache_proof=False, shared=None):
        process = SimpleNamespace(pid=next(self.pids), poll=lambda: None)
        self.assertFalse(cache_proof)
        if shared is None:
            self.probes.append(process.pid)
            yield process, None
            return
        if not self.calls:
            self.directory = shared.directory
            self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
            self.assertEqual(list(self.directory.iterdir()), [])
        self.assertEqual(shared.directory, self.directory)
        self.servers.append(process.pid)
        self.calls.append([])
        peer = self.servers[0] if self.fault == "old_peer" and len(self.calls) == 3 else process.pid
        with patch.object(proof.socket, "socket") as factory:
            client = factory.return_value.__enter__.return_value
            client.getsockopt.return_value = struct.pack("iII", peer, os.getuid(), os.getgid())
            client.sendall.side_effect = lambda raw: setattr(client, "reply", io.BytesIO(self.respond(raw)))
            client.recv.side_effect = lambda size: client.reply.read(min(size, 31))
            yield process, self.directory.parent / "synthetic"
        if len(self.calls) == self.change_stage:
            self.change_at_exit()

    @contextmanager
    def simulated_workers(self, fault=None, change_stage=2):
        self.fault, self.change_stage = fault, change_stage
        self.calls, self.servers, self.probes = [], [], []
        self.pids = iter(range(101, 109))

        def identity(process, directory, manifest):
            return recovery.check(directory, manifest)["worker_sha256"]

        def status(process, path, directory, manifest, task=False):
            return dict(pid=process.pid, protocol=1, native_version=manifest["version"],
                        worker_sha256=identity(process, directory, manifest),
                        response="POST /task tts_agent_status" if task else "GET /health",
                        http_status=200, worker_health="ready")

        with patch.object(proof.installer, "current_target", return_value=recovery.GNU), \
                patch.object(proof, "audit"), patch.object(proof, "worker_child", side_effect=self.child), \
                patch.object(proof, "verify_responder", side_effect=status), \
                patch.object(proof, "worker_identity", side_effect=identity):
            yield


class SharedProof(SimulatedWorkers, unittest.TestCase):
    def simulate(self, fault=None, change_stage=2):
        with self.simulated_workers(fault, change_stage):
            return proof.prove(self.args, self.report)

    def check_cleanup(self, success):
        self.assertIs(self.report["shared_cache_requested"], True)
        self.assertIs(self.report["shared_cache_cleaned"], True)
        self.assertFalse(os.path.lexists(self.directory.parent))
        for field in ("ok", "http_verified", "cache_read_verified", "shared_cache_verified"):
            self.assertIs(self.report[field], success)
        self.assertFalse(self.report["synthesis_verified"] or self.report["playback_verified"])

    def test_only_two_writes_and_no_shared_probes(self):
        report = self.simulate()
        self.check_cleanup(True)
        self.assertEqual(self.calls, SEQUENCE)
        self.assertEqual(self.servers, [103, 106, 108])
        self.assertEqual(self.probes, [101, 102, 104, 105, 107])
        check_reads(self, report)

    def test_final_response_or_stale_server_cannot_certify_the_return(self):
        for fault in ("old_peer", "wrong_key", "swapped_reply", "short_body", "short_eof", "tail"):
            with self.subTest(fault=fault):
                with self.assertRaises(ValueError):
                    self.simulate(fault)
                self.assertEqual(len(self.report["stages"]), 2)
                self.assertEqual(len(self.calls[-1]), 0 if fault == "old_peer" else 2)
                self.check_cleanup(False)

    def test_miss_must_be_explicit_and_variant_specific(self):
        for fault in ("busy", "fallback"):
            with self.subTest(fault=fault):
                with self.assertRaises(ValueError):
                    self.simulate(fault)
                self.assertEqual(self.report["stages"], [])
                self.check_cleanup(False)

    def test_changes_after_each_exit_abort_before_the_next_child(self):
        for stage in (1, 2, 3):
            faults = ["partial", "truncated_file", "replaced", "shutdown"]
            if stage > 1:
                faults.append("swapped_files")
            for fault in faults:
                with self.subTest(stage=stage, fault=fault):
                    with self.assertRaises(RuntimeError):
                        self.simulate(fault, stage)
                    self.assertEqual(len(self.servers), stage)
                    self.assertEqual(len(self.report["stages"]), stage - 1)
                    self.check_cleanup(False)

    def test_reject_mixed_receipts_even_with_same_executable_on_return(self):
        stages = self.simulate()["stages"]
        serving = stages[2]["serving"]
        for field, value in (("pid", self.servers[0]), ("worker_sha256", "b" * 64),
                             ("writer_pid", self.servers[0]), ("writer_sha256", "a" * 64),
                             ("key", KEY), ("bytes", 16384), ("sha256", "c" * 64),
                             ("eof", False), ("eof", 1), ("http_status", 409)):
            with self.subTest(field=field, value=value):
                changed = deepcopy(serving)
                changed["shared_cache"][-1][field] = value
                with self.assertRaises(RuntimeError):
                    proof.verify_shared_receipt("return-A", changed, stages[:2])
        with self.assertRaises(RuntimeError):
            proof.verify_shared_receipt("return-A", serving, stages[:1])

    def test_options_are_exclusive_before_installation(self):
        self.args.cache = True
        with patch.object(proof, "package") as package, self.assertRaisesRegex(ValueError, "only one"):
            proof.prove(self.args, self.report)
        package.assert_not_called()
        self.assertFalse(self.report["ok"] or self.report["shared_cache_verified"])

    def test_cannot_reuse_an_existing_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp)
            cache = parent / "shared-cache"
            cache.mkdir(mode=0o700)
            saved = cache / (KEY + ".mp3")
            saved.write_bytes(b"previous run")
            with self.assertRaises(FileExistsError):
                proof.SharedCache(parent)
            self.assertEqual(saved.read_bytes(), b"previous run")

    def test_cleanup_failure_does_not_certify_three_complete_stages(self):
        # Postpone cleanup until after the assertion, without relying on a finalizer.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.object(proof.tempfile, "TemporaryDirectory", return_value=temp), \
                patch.object(temp, "cleanup", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "cleanup"):
                self.simulate()
            self.assertEqual(len(self.report["stages"]), 3)
            self.assertFalse(self.report["shared_cache_cleaned"] or self.report["shared_cache_verified"])
            self.assertFalse(self.report["ok"] or self.report["cache_read_verified"])


def check_reads(test, report):
    test.assertEqual([s["stage"] for s in report["stages"]], ["A", "B", "return-A"])
    servers = [s["serving"] for s in report["stages"]]
    test.assertEqual(len({s["pid"] for s in servers}), 3)
    for actor, expected in zip(servers, SEQUENCE):
        test.assertIs(actor["files_preserved"], True)
        events = actor["shared_cache"]
        test.assertEqual([(e["operation"], e["key"]) for e in events], expected)
        for event in events:
            test.assertEqual(event["pid"], actor["pid"])
            test.assertEqual(event["worker_sha256"], actor["worker_sha256"])
            if event["operation"] == "miss":
                test.assertEqual(event["http_status"], 409)
                continue
            segmented = event["key"] == SEGMENTED
            writer = servers[1 if segmented else 0]
            original = bytes(range(256)) * 64 + b"\r\n0\r\n\r\n" + str(writer["pid"]).encode() + bytes([segmented])
            test.assertEqual(event["http_status"], 200)
            test.assertEqual(event["writer_pid"], writer["pid"])
            test.assertEqual(event["writer_sha256"], writer["worker_sha256"])
            test.assertEqual(event["sha256"], hashlib.sha256(original).hexdigest())
            test.assertEqual(event["bytes"], len(original))
            if event["operation"] == "hit":
                test.assertIs(event["eof"], True)


@unittest.skipUnless(process_tests.LIVE, "set TTS_PROOF_LIVE=1 for A/B/A on private sockets")
class LiveSharedCache(unittest.TestCase):
    def setUp(self):
        missing = [key for key in (*process_tests.PACKAGES, "OSAKA_RELEASE_BIN") if not os.environ.get(key)]
        if missing:
            self.fail("Missing " + ", ".join(missing))
        self.args = SimpleNamespace(package_a=Path(os.environ["TTS_PROOF_PACKAGE_A"]),
                                    sha_a=os.environ["TTS_PROOF_SHA_A"],
                                    package_b=Path(os.environ["TTS_PROOF_PACKAGE_B"]),
                                    sha_b=os.environ["TTS_PROOF_SHA_B"],
                                    verifier=Path(os.environ["OSAKA_RELEASE_BIN"]), target=None, shared_cache=True)

    def test_read_across_restarts(self):
        report = proof.prove(self.args)
        for field in ("ok", "http_verified", "cache_read_verified", "shared_cache_verified", "shared_cache_cleaned"):
            self.assertIs(report[field], True)
        self.assertFalse(report["synthesis_verified"] or report["playback_verified"])
        check_reads(self, report)

    def test_shortened_file_before_first_read_in_b(self):
        """Distinguish a worker miss or a short 200 from a successful cross-build proof."""
        exercise = proof.SharedCache.exercise
        exchange = proof.cache_exchange
        report = {}
        responses = []

        def observe(*args):
            response = exchange(*args)
            responses.append(response)
            return response

        def shorten(shared, stage, process, path, directory, manifest):
            if stage == "B":
                entry = shared.directory / (KEY + ".mp3")
                original = entry.read_bytes()
                entry.write_bytes(original[:-1])
                client = proof.CacheClient(process, path, directory, manifest)
                with patch.object(proof, "cache_exchange", observe):
                    with self.assertRaisesRegex(ValueError, "unexpected cache stream or bytes"):
                        client.stream(False, original)
                (code, headers, body), = responses
                if code == 409:
                    self.assertEqual(json.loads(body)["error"], "cache_miss")
                else:
                    self.assertEqual((code, headers["x-core-worker-cache-hit"]), (200, "true"))
                    self.assertEqual(body, original[:-1])
                print("Shortened private file before B read, HTTP", code)
            return exercise(shared, stage, process, path, directory, manifest)

        with patch.object(proof.SharedCache, "exercise", shorten):
            with self.assertRaisesRegex(RuntimeError, "private cache entry changed"):
                proof.prove(self.args, report)
        self.assertEqual([s["stage"] for s in report["stages"]], ["A"])
        self.assertIs(report["shared_cache_cleaned"], True)
        self.assertFalse(report["ok"] or report["shared_cache_verified"] or report["cache_read_verified"])


if __name__ == "__main__":
    unittest.main()
