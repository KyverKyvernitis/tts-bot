"""Exercise cache evidence with synthetic frames and private temporary files.

TTS_PROOF_LIVE=1 enables a separate run with the pinned local packages from
test_tts_native_process. This requires private Unix sockets and procfs.
"""

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import test_tts_native_process as process_tests
else:
    import test_tts_native_process as process_tests

proof = process_tests.proof
STREAM = "/tts-agent/synthesize.stream"
STORE = "/tts-agent/cache.raw"
HEAD = (b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: audio/mpeg\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n")
CHUNKS = b"6\r\nA0\r\n\r\n\r\n2\r\n\x00B\r\n0\r\n\r\n"
KEY = "u3-cache-proof-legacy-0001"
SEGMENTED = hashlib.sha256(b"tts-startup-segments-v1\0" + KEY.encode()).hexdigest()


class CacheTransport(unittest.TestCase):
    def test_exact_terminal_chunk_and_no_following_bytes(self):
        status, _, body = proof.parse_cache_response(HEAD + CHUNKS)
        self.assertEqual((status, body), (200, b"A0\r\n\r\n\x00B"))
        # A terminator inside the payload or an EOF just after "0\r\n" is not enough.
        for cut in range(len(CHUNKS)):
            with self.subTest(cut=cut), self.assertRaises(ValueError):
                proof.parse_cache_response(HEAD + CHUNKS[:cut])
        for invalid in (HEAD + CHUNKS + b"x", HEAD + CHUNKS * 2, HEAD + b"+1\r\na\r\n0\r\n\r\n",
                        HEAD[:-2] + b"Content-Length: 8\r\n\r\n" + CHUNKS,
                        HEAD[:-2] + b"transfer-encoding: chunked\r\n\r\n" + CHUNKS):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                proof.parse_cache_response(invalid)

    def setUp(self):
        self.process = SimpleNamespace(pid=212, poll=lambda: None)
        self.query = dict(engine="gtts", text="cache proof", cache_mode="only", cache_only=True, cache_key=KEY)

    def exchange(self, **changes):
        body = json.dumps({**self.query, **changes}).encode()
        return proof.cache_exchange(self.process, "private", None, {}, STREAM, body,
                                    {"Content-Type": "application/json"})

    def test_wrong_peer_before_send_and_changed_image_after_reply(self):
        with patch.object(proof.socket, "socket") as factory, patch.object(proof, "worker_identity") as identity:
            client = factory.return_value.__enter__.return_value
            client.getsockopt.return_value = struct.pack("iII", 211, os.getuid(), os.getgid())
            identity.return_value = "a" * 64
            with self.assertRaisesRegex(ValueError, "peer PID"):
                self.exchange()
            client.sendall.assert_not_called()

            client.getsockopt.return_value = struct.pack("iII", 212, os.getuid(), os.getgid())
            client.recv.side_effect = [HEAD, CHUNKS, b""]
            identity.side_effect = ["a" * 64, "b" * 64]
            with self.assertRaises(RuntimeError):
                self.exchange()
            client.sendall.assert_called_once()

    def test_wrong_selected_executable_cannot_send(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(proof, "peer_socket") as connect:
            root = Path(tmp)
            (root / "tts-worker").write_bytes(b"wrong package")
            child = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
            with self.assertRaisesRegex(ValueError, "inode mismatch"):
                proof.cache_exchange(child, root / "s", root, {}, STREAM, json.dumps(self.query).encode(), {})
            connect.assert_not_called()

    def test_terminal_chunk_without_connection_close_times_out(self):
        with patch.object(proof.socket, "socket") as factory, \
                patch.object(proof, "worker_identity", return_value="a" * 64):
            client = factory.return_value.__enter__.return_value
            client.getsockopt.return_value = struct.pack("iII", 212, os.getuid(), os.getgid())
            client.recv.side_effect = [HEAD[:-1], HEAD[-1:] + CHUNKS[:-2], CHUNKS[-2:], b""]
            status, _, data = self.exchange()
            self.assertEqual((status, data), (200, b"A0\r\n\r\n\x00B"))
            client.recv.side_effect = [HEAD + CHUNKS, TimeoutError("still open")]
            with self.assertRaises(TimeoutError):
                self.exchange()

    def test_cannot_request_a_provider(self):
        with patch.object(proof, "peer_socket", side_effect=AssertionError("unsafe request")), \
                patch.object(proof, "worker_identity", return_value="a" * 64):
            for changes in (dict(cache_only=False, cache_mode="prefer"), dict(engine="teto")):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    self.exchange(**changes)


def reply(status, **values):
    data = json.dumps(values).encode()
    return status, {"content-type": "application/json; charset=utf-8", "content-length": str(len(data))}, data


class CacheScenario(unittest.TestCase):
    def run_scenario(self, fault=None, pid=212, sha="a" * 64, run=None):
        """Model the worker's two namespaces independently of the client under test."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "cache"
            cache.mkdir()
            process = SimpleNamespace(pid=pid, poll=lambda: None)
            manifest = {"version": "0.1.0", "artifacts": [{"name": "tts-worker", "sha256": sha}]}
            good = {}
            calls = []

            def exchange(child, path, directory, selected, route, body, headers):
                self.assertIs(child, process)
                self.assertEqual((path, directory, selected), (root / "s", root, manifest))
                if route == STORE:
                    headers = {k.lower(): v for k, v in headers.items()}
                    key = headers["x-core-cache-key"]
                    self.assertIn(key, (KEY, SEGMENTED))
                    self.assertEqual(headers["x-core-audio-format"], "mp3")
                    file = cache / (key + ".mp3")
                    if hashlib.sha256(body).hexdigest() != headers["x-core-sha256"]:
                        self.assertIn(key, good)
                        calls.append(("rejected", key))
                        if fault == "corrupt_file":
                            file.write_bytes(body)
                        if fault == "false_accept":
                            return reply(200, ok=True, cache_stored=True, size=len(body))
                        return reply(400, ok=False, error="tamanho ou SHA-256 inválido")
                    calls.append(("stored", key))
                    good[key] = body
                    file.write_bytes(body)
                    return reply(200, ok=True, cache_stored=True, size=len(body))

                self.assertEqual(route, STREAM)
                query = json.loads(body)
                self.assertEqual((query["engine"], query["cache_key"], query["cache_mode"]), ("gtts", KEY, "only"))
                self.assertIs(query["cache_only"], True)
                key = SEGMENTED if query.get("startup_segments") else KEY
                if key not in good and not (fault == "legacy_fallback" and key == SEGMENTED):
                    calls.append(("miss", key))
                    return reply(409, ok=False, engine="gtts", cache_only=True, cache_hit=False,
                                 error="cache_miss" if fault != "wrong_409" else "busy")
                calls.append(("hit", key))
                data = good[KEY] if fault in ("legacy_fallback", "wrong_entry") else good[key]
                fields = {"transfer-encoding": "chunked", "content-type": "audio/mpeg",
                          "x-core-worker-cache-hit": "true", "x-core-worker-audio-format": "mp3",
                          "x-core-worker-stream-protocol": "2", "x-core-worker-engine": "gtts",
                          "x-core-worker-version": manifest["version"]}
                if fault == "bad_tail":
                    data = data[:-1] + bytes([data[-1] ^ 1])
                if fault == "format":
                    fields["x-core-worker-audio-format"] = "wav"
                if fault == "uncached":
                    fields["x-core-worker-cache-hit"] = "false"
                return 200, fields, data

            with patch.object(proof, "cache_exchange", side_effect=exchange), \
                    patch.object(proof, "worker_identity", return_value=sha):
                result = (run or proof.exercise_cache)(process, root / "s", root, manifest)
            self.assertNotEqual(good[KEY], good[SEGMENTED])
            for key in (KEY, SEGMENTED):
                self.assertEqual((cache / (key + ".mp3")).read_bytes(), good[key])
            return result, calls

    def test_nonempty_cache_cannot_substitute_for_a_cold_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cache").mkdir()
            saved = root / "cache" / (KEY + ".mp3")
            saved.write_bytes(b"earlier run")
            with patch.object(proof, "cache_exchange", side_effect=AssertionError("unexpected request")):
                with self.assertRaisesRegex(RuntimeError, "empty"):
                    proof.exercise_cache(SimpleNamespace(pid=212), root / "s", root, {})
            self.assertEqual(saved.read_bytes(), b"earlier run")

    def test_legacy_and_startup_have_independent_bytes_and_survive_bad_write(self):
        report, calls = self.run_scenario()
        self.assertEqual(report["pid"], 212)
        self.assertEqual(report["invalid_write_status"], 400)
        self.assertEqual(calls, [("miss", KEY), ("stored", KEY), ("hit", KEY),
                                 ("miss", SEGMENTED), ("stored", SEGMENTED), ("hit", SEGMENTED),
                                 ("rejected", SEGMENTED), ("hit", KEY), ("hit", SEGMENTED)])

    def test_invalid_evidence_must_not_return_a_receipt(self):
        for fault in ("wrong_409", "legacy_fallback", "wrong_entry", "bad_tail",
                      "format", "uncached", "false_accept", "corrupt_file"):
            with self.subTest(fault=fault), self.assertRaises((ValueError, RuntimeError)):
                self.run_scenario(fault)

    def test_receipt_is_bound_to_its_child_and_both_readbacks(self):
        report, _ = self.run_scenario()
        serving = {"pid": 212, "worker_sha256": "a" * 64, "cache": report}
        proof.verify_cache_receipt(serving)
        for bad in (dict(report, pid=211), dict(report, worker_sha256="b" * 64),
                    dict(report, invalid_write_status=200), dict(report, startup_segments=report["legacy"]),
                    dict(report, legacy=dict(report["legacy"], eof=False)),
                    dict(report, startup_segments=dict(report["startup_segments"], reread_status=409))):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                proof.verify_cache_receipt(dict(serving, cache=bad))

    def test_status_stays_independent_and_cache_needs_all_three_stages(self):
        # Run the installer and the real orchestration with synthetic child receipts.
        with tempfile.TemporaryDirectory() as tmp:
            recovery = process_tests.recovery
            a, b = (recovery.package(Path(tmp).resolve(), recovery.GNU, label) for label in "AB")
            args = SimpleNamespace(package_a=a.manifest_path.parent, sha_a=a.pin, package_b=b.manifest_path.parent,
                                   sha_b=b.pin, verifier=None, target=recovery.GNU)
            pids = iter(range(101, 130))

            def child(directory, manifest, **kwargs):
                return nullcontext((SimpleNamespace(pid=next(pids)), "synthetic"))

            def status(process, path, directory, manifest, task=False):
                return dict(pid=process.pid, protocol=1, native_version=manifest["version"],
                            worker_sha256=recovery.check(directory, manifest)["worker_sha256"],
                            response="POST /task tts_agent_status" if task else "GET /health",
                            http_status=200, worker_health="ready")

            run_cache = proof.exercise_cache

            def cache(process, path, directory, manifest):
                sha = recovery.check(directory, manifest)["worker_sha256"]
                return self.run_scenario(pid=process.pid, sha=sha, run=run_cache)[0]

            with patch.object(proof.installer, "current_target", return_value=recovery.GNU), \
                    patch.object(proof, "audit"), patch.object(proof, "worker_child", side_effect=child), \
                    patch.object(proof, "verify_responder", side_effect=status), \
                    patch.object(proof, "exercise_cache", side_effect=cache) as exercise:
                report = proof.prove(args)
                exercise.assert_not_called()
                self.assertTrue(report["http_verified"])
                self.assertFalse(report["cache_read_verified"])
                args.cache = True
                proof.prove(args, report)
                self.assertEqual(exercise.call_count, 3)
                self.assertTrue(report["http_verified"] and report["cache_read_verified"])
                self.assertFalse(report["synthesis_verified"] or report["playback_verified"])
                stale = report["stages"][0]["serving"]["cache"]
                exercise.side_effect = lambda *a: stale if exercise.call_count == 6 else cache(*a)
                with self.assertRaisesRegex(RuntimeError, "cache process"):
                    proof.prove(args, report)
                self.assertEqual([s["stage"] for s in report["stages"]], ["A", "B"])
                self.assertFalse(report["ok"] or report["cache_read_verified"])


@unittest.skipUnless(process_tests.LIVE, "set TTS_PROOF_LIVE=1 for A/B/A on private sockets")
class LiveCache(unittest.TestCase):
    def test_cache_in_each_serving_process(self):
        missing = [key for key in (*process_tests.PACKAGES, "OSAKA_RELEASE_BIN") if not os.environ.get(key)]
        if missing:
            self.fail("Missing " + ", ".join(missing))
        args = SimpleNamespace(package_a=Path(os.environ["TTS_PROOF_PACKAGE_A"]), sha_a=os.environ["TTS_PROOF_SHA_A"],
                               package_b=Path(os.environ["TTS_PROOF_PACKAGE_B"]), sha_b=os.environ["TTS_PROOF_SHA_B"],
                               verifier=Path(os.environ["OSAKA_RELEASE_BIN"]), target=None, cache=True)
        report = proof.prove(args)
        for field in ("ok", "http_verified", "cache_read_verified"):
            self.assertIs(report[field], True)
        for field in ("synthesis_verified", "playback_verified"):
            self.assertIs(report[field], False)
        self.assertEqual([s["stage"] for s in report["stages"]], ["A", "B", "return-A"])
        for stage in report["stages"]:
            serving = stage["serving"]
            cache = serving["cache"]
            self.assertEqual(cache["pid"], serving["pid"])
            self.assertEqual(cache["worker_sha256"], serving["worker_sha256"])
            self.assertEqual(cache["invalid_write_status"], 400)
            for name, key in (("legacy", KEY), ("startup_segments", SEGMENTED)):
                hit = cache[name]
                self.assertEqual(hit["key"], key)
                self.assertEqual([hit[k] for k in ("miss_status", "write_status", "hit_status", "reread_status")],
                                 [409, 200, 200, 200])
                self.assertIs(hit["eof"], True)
            self.assertNotEqual(cache["legacy"]["sha256"], cache["startup_segments"]["sha256"])


if __name__ == "__main__":
    unittest.main()
