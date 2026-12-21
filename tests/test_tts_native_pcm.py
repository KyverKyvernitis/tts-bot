"""PCM proof controls. Set TTS_PROOF_DECODER to the local cache_pcm example
to exercise real FFmpeg and Rust. TTS_PROOF_LIVE=1 also requires two pinned
local worker packages and private Unix sockets.
"""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import test_tts_native_shared_cache as shared
else:
    import test_tts_native_shared_cache as shared

script = Path(__file__).resolve().parents[1] / "scripts" / "prove-tts-pcm.py"
spec = importlib.util.spec_from_file_location("pcm_proof", script)
pcm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pcm)
DECODER = os.environ.get("TTS_PROOF_DECODER")
FFMPEG = os.environ.get("TTS_PROOF_FFMPEG", "ffmpeg")
FRAME = 3840


def receipt(raw, size, cancel=False, **changes):
    data = b"" if cancel else raw + bytes(-len(raw) % FRAME)
    first = next((i // FRAME for i, b in enumerate(data) if b), None)
    meta = dict(input_bytes=32 if cancel else size, frames=len(data) // FRAME, frame_bytes=FRAME,
                first_non_silent_frame=first, reaped=True, cancelled=cancel, eof=not cancel, spool_cleaned=True)
    meta.update(changes)
    return json.dumps(meta).encode() + b"\n" + data


class PCMContract(unittest.TestCase):
    def test_exact_frames_and_short_tail_with_natural_silence(self):
        for size in (4, FRAME, FRAME + 4, 2 * FRAME):
            raw = b"\x01" + bytes(size - 1)
            with self.subTest(size=size), patch.object(pcm, "run", return_value=receipt(raw, 42)):
                result = pcm.decode(None, None, bytes(42), raw)
                self.assertEqual(result["padding_bytes"], -size % FRAME)
                self.assertEqual(result["last_frame_data_bytes"], (size - 1) % FRAME + 1)
                self.assertEqual(result["direct_bytes"], size)
                self.assertEqual(result["first_non_silent_frame"], 0)

    def test_matching_pcm_alone_cannot_certify_eof_or_cleanup(self):
        raw = bytes(FRAME) + b"\x01\x00\x01\x00"
        for field, bad in (("eof", False), ("eof", 1), ("frames", 1), ("input_bytes", 41),
                           ("reaped", False), ("spool_cleaned", False), ("cancelled", True),
                           ("first_non_silent_frame", 0)):
            with self.subTest(field=field, bad=bad), \
                    patch.object(pcm, "run", return_value=receipt(raw, 42, **{field: bad})):
                with self.assertRaises(ValueError):
                    pcm.decode(None, None, bytes(42), raw)

    def test_refuse_corruption_of_pcm_and_last_padding(self):
        raw = b"\x01" + bytes(FRAME)
        good = receipt(raw, 42)
        for bad in (good[:-1], good + b"\x00", good[:-1] + b"\x01", good.replace(b"\x01", b"\x02"), b""):
            with self.subTest(length=len(bad)), patch.object(pcm, "run", return_value=bad):
                with self.assertRaises(ValueError):
                    pcm.decode(None, None, bytes(42), raw)

    def test_cancellation_must_be_distinct_from_eof(self):
        raw = b"\x01" + bytes(3)
        for field, bad in (("cancelled", False), ("eof", True), ("frames", 1), ("reaped", False),
                           ("spool_cleaned", False), ("input_bytes", 0)):
            with self.subTest(field=field), \
                    patch.object(pcm, "run", return_value=receipt(raw, 42, cancel=True, **{field: bad})):
                with self.assertRaises(ValueError):
                    pcm.decode(None, None, bytes(42), raw, cancel=True)


class PCMCache(shared.SimulatedWorkers, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.args.mode = "integrated"
        self.args.decoder = self.args.ffmpeg = sys.executable
        self.samples = {seg: bytes(16384) + bytes([seg]) for seg in (False, True)}
        self.direct = {data: bytes(FRAME * seg) + b"\x01\x00\x01\x00" for seg, data in self.samples.items()}
        self.received = []
        self.inputs = []

    def run_proof(self, fault=None):
        exchange = shared.proof.cache_exchange

        def observe(*args):
            status, headers, body = exchange(*args)
            if status == 200 and args[4] == shared.cache_tests.STREAM:
                if fault == "changed_bit" and len(self.received) == 5:
                    body = body[:-1] + bytes([body[-1] ^ 2])
                self.received.append(body)
            return status, headers, body

        def codec(command, body):
            if command[-1] == "cancel":
                return receipt(self.direct[body], len(body), cancel=True)
            self.inputs.append(body)
            return receipt(self.direct[body], len(body), eof=fault != "decoder_error")

        with patch.object(pcm, "native", shared.proof), self.simulated_workers(fault), \
                patch.object(shared.proof, "cache_exchange", side_effect=observe), \
                patch.object(pcm, "sample", side_effect=lambda _, seg: self.samples[seg]), \
                patch.object(pcm, "reference", side_effect=lambda _, data: self.direct[data]), \
                patch.object(pcm, "run", side_effect=codec):
            return pcm.prove(self.args, self.report)

    def test_six_http_bodies_reach_decoder_in_order(self):
        result = self.run_proof()
        self.assertEqual(self.calls, shared.SEQUENCE)
        self.assertEqual(len(self.inputs), 6)
        self.assertEqual(len(self.received), 6)
        for decoder_input, received in zip(self.inputs, self.received):
            self.assertIs(decoder_input, received)
        self.assertEqual([r["first_non_silent_frame"] for r in result["reads"]], [0, 0, 1, 0, 0, 1])
        self.assertTrue(result["ok"] and result["pcm_eof_verified"] and result["cache_files_verified"])
        self.assertFalse(result["synthesis_verified"] or result["playback_verified"])
        self.assertFalse(self.directory.parent.exists())

    def test_incomplete_or_wrong_worker_response_cannot_use_reference_as_fallback(self):
        for fault in ("short_body", "short_eof", "swapped_reply", "changed_bit", "wrong_key", "old_peer",
                      "replaced", "swapped_files"):
            with self.subTest(fault=fault):
                self.received.clear()
                with self.assertRaises((ValueError, RuntimeError)):
                    self.run_proof(fault)
                self.assertFalse(self.inputs)
                self.assertFalse(self.report["ok"] or self.report["pcm_verified"] or self.report["pcm_eof_verified"])
                self.assertTrue(self.report["worker"]["shared_cache_cleaned"])
                self.assertFalse(self.directory.parent.exists())

    def test_cache_success_does_not_hide_decoder_failure(self):
        with self.assertRaisesRegex(ValueError, "terminal state"):
            self.run_proof("decoder_error")
        self.assertTrue(self.report["http_verified"] and self.report["cache_files_verified"])
        self.assertFalse(self.report["ok"] or self.report["pcm_verified"] or self.report["pcm_eof_verified"])
        self.assertFalse(self.directory.parent.exists())


@unittest.skipUnless(DECODER, "set TTS_PROOF_DECODER to the compiled cache_pcm example")
class OfflinePCM(shared.SimulatedWorkers, unittest.TestCase):
    def test_real_reference_and_cancel_without_worker(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, "tempdir", tmp), \
                patch.object(pcm.native, "prove", side_effect=AssertionError("unexpected worker")):
            report = pcm.prove(SimpleNamespace(mode="offline", decoder=DECODER, ffmpeg=FFMPEG))
            self.assertTrue(report["ok"] and report["pcm_verified"] and report["pcm_eof_verified"])
            for key in ("http_verified", "cache_files_verified", "cache_read_verified",
                        "synthesis_verified", "playback_verified"):
                self.assertIs(report[key], False)
            cancel = report["cancel"]
            self.assertTrue(cancel["reaped"] and cancel["cancelled"] and cancel["spool_cleaned"])
            self.assertEqual((cancel["input_bytes"], cancel["frames"], cancel["eof"]), (32, 0, False))
            self.assertEqual(len(report["reads"]), 2)
            for seg, read in enumerate(report["reads"]):
                original = pcm.sample(Path(shutil.which(FFMPEG)).resolve(), bool(seg))
                self.assertEqual(read["mp3_sha256"], pcm.sha(original))
                self.assertGreater(read["frames"], 1)
                self.assertIsNotNone(read["first_non_silent_frame"])
                self.assertLess(read["first_non_silent_frame"], read["frames"])
                self.assertEqual(read["frames"] * FRAME, read["direct_bytes"] + read["padding_bytes"])
                self.assertTrue(0 < read["padding_bytes"] < FRAME)
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_real_decoder_with_simulated_http(self):
        self.args.mode, self.args.decoder, self.args.ffmpeg = "integrated", DECODER, FFMPEG
        with patch.object(pcm, "native", shared.proof), self.simulated_workers():
            result = pcm.prove(self.args)
        self.assertEqual(self.calls, shared.SEQUENCE)
        self.assertFalse(self.directory.parent.exists())
        self.assertTrue(result["pcm_verified"] and result["pcm_eof_verified"])
        self.assertEqual(len(result["reads"]), 6)
        for key in ("mp3_sha256", "pcm_sha256"):
            a, b, c, d, e, f = [r[key] for r in result["reads"]]
            self.assertEqual((b, d, e, f), (a, a, a, c))
            self.assertNotEqual(a, c)

    def test_http_200_with_short_mp3_or_other_tone_is_not_a_hit(self):
        # Decoding can produce identical PCM after the last MP3 byte was lost.
        # Require the original bytes even when the response framing is complete.
        ffmpeg = Path(shutil.which(FFMPEG)).resolve()
        original, other = (pcm.sample(ffmpeg, seg) for seg in (False, True))
        client = pcm.native.CacheClient(SimpleNamespace(pid=212), None, None, {"version": "1.0.0"})
        for bad in (original[:-1], original[:-1] + bytes([original[-1] ^ 1]), other):
            response = pcm.native.parse_cache_response(shared.stream(bad))
            self.assertEqual(response[0], 200)
            with self.subTest(digest=pcm.sha(bad)), patch.object(pcm.native, "cache_exchange", return_value=response):
                with self.assertRaisesRegex(ValueError, "unexpected cache stream or bytes"):
                    client.read_stream(False, original)


@unittest.skipUnless(shared.process_tests.LIVE and DECODER, "set TTS_PROOF_LIVE=1 and TTS_PROOF_DECODER")
class LivePCM(unittest.TestCase):
    def test_worker_to_pcm(self):
        args = SimpleNamespace(mode="integrated", decoder=DECODER, ffmpeg=FFMPEG, target=None,
                               verifier=os.environ["OSAKA_RELEASE_BIN"],
                               package_a=os.environ["TTS_PROOF_PACKAGE_A"], sha_a=os.environ["TTS_PROOF_SHA_A"],
                               package_b=os.environ["TTS_PROOF_PACKAGE_B"], sha_b=os.environ["TTS_PROOF_SHA_B"])
        report = pcm.prove(args)
        for key in ("ok", "http_verified", "cache_files_verified", "cache_read_verified",
                    "cancellation_verified", "pcm_verified", "pcm_eof_verified"):
            self.assertIs(report[key], True)
        self.assertFalse(report["synthesis_verified"] or report["playback_verified"])
        self.assertEqual([r["stage"] for r in report["reads"]], ["A", "B", "B", "B", "return-A", "return-A"])
        for key in ("mp3_sha256", "pcm_sha256"):
            a, b, c, d, e, f = [r[key] for r in report["reads"]]
            self.assertEqual((b, d, e, f), (a, a, a, c))
            self.assertNotEqual(a, c)


if __name__ == "__main__":
    unittest.main()
