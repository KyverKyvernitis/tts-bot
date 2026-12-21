#!/usr/bin/env python3
"""Compare local FFmpeg output with the project's ReplayBuffer -> SourceHandle.

offline runs without a worker. integrated reads both tones across A -> B -> A
from the disposable cache proof. Neither mode synthesizes or plays audio.
"""

import argparse
import contextlib
import errno
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile


spec = importlib.util.spec_from_file_location("native_proof", Path(__file__).with_name("prove-tts-native.py"))
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)

FRAME = 3840  # 20 ms of stereo signed 16-bit little-endian PCM at 48 kHz
HITS = [("A", False), ("B", False), ("B", True), ("B", False), ("return-A", False), ("return-A", True)]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(command, data=b""):
    """Give the local codec and its child a private spool and a finite lifetime."""
    with tempfile.TemporaryDirectory(prefix="pcm-") as tmp:
        with subprocess.Popen(command, cwd=tmp, env={"HOME": tmp, "TMPDIR": tmp}, start_new_session=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                out, _ = proc.communicate(data, timeout=20)
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise
        if any(Path(tmp).iterdir()):
            raise RuntimeError("codec left files in the private spool")
        if proc.returncode:
            raise RuntimeError(f"local codec failed with exit code {proc.returncode}")
    return out


def sample(ffmpeg, segmented):
    # Same duration and bitrate, distinct frequencies. Delay the second tone
    # to exercise a first non-silent frame other than frame zero.
    hz, duration = (1511, "0.47") if segmented else (997, "0.53")
    filters = ["-af", "adelay=60:all=1"] if segmented else []
    result = run([ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                  f"sine=frequency={hz}:sample_rate=48000:duration={duration}", *filters,
                  "-map_metadata", "-1", "-threads", "1", "-ac", "1", "-ar", "48000",
                  "-c:a", "libmp3lame", "-b:a", "320k", "-fflags", "+bitexact", "-flags:a", "+bitexact",
                  "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "pipe:1"])
    if not 16384 < len(result) <= 49152:
        raise ValueError("expected a short multi-chunk MP3")
    return result


def reference(ffmpeg, mp3):
    # Use the same unseekable input as SourceHandle. Keep the unpadded length,
    # since silence at the end of a decoded MP3 is not necessarily padding.
    raw = run([ffmpeg, "-hide_banner", "-nostdin", "-f", "mp3", "-probesize", "32", "-analyzeduration", "0",
               "-i", "pipe:0", "-loglevel", "error", "-vn", "-f", "s16le", "-ar", "48000",
               "-ac", "2", "-acodec", "pcm_s16le", "pipe:1"], mp3)
    if not raw or len(raw) > 128 * FRAME or len(raw) % 4 or not any(raw):
        raise ValueError("invalid direct PCM reference")
    return raw


def decode(decoder, ffmpeg, body, raw, *, cancel=False):
    output = run([decoder, ffmpeg, "cancel" if cancel else "decode"], body)
    header, separator, pcm = output.partition(b"\n")
    if not separator or len(header) > 2048:
        raise ValueError("missing Rust PCM receipt")
    result = json.loads(header)
    padding = -len(raw) % FRAME
    expected = b"" if cancel else raw + bytes(padding)
    if pcm != expected:
        raise ValueError("PCM differs from direct decode or final padding")
    first = next((i // FRAME for i in range(0, len(pcm), FRAME) if any(pcm[i:i + FRAME])), None)
    wanted = dict(input_bytes=32 if cancel else len(body), frames=len(pcm) // FRAME, frame_bytes=FRAME,
                  first_non_silent_frame=first, reaped=True, cancelled=cancel, eof=not cancel, spool_cleaned=True)
    if (result != wanted or any(type(result[key]) is not type(value) for key, value in wanted.items())
            or (not cancel and first is None)):
        raise ValueError("invalid Rust PCM receipt or terminal state")
    if not cancel:
        result.update(direct_bytes=len(raw), direct_sha256=sha(raw), padding_bytes=padding,
                      last_frame_data_bytes=FRAME - padding, pcm_sha256=sha(pcm))
    return result


def cache_reads(args, report, samples):
    # Capture the actual dechunked bodies. Do not run the decoder on a copy of
    # the original fixtures or substitute the files observed on disk.
    received = []
    worker = report["worker"] = {}
    native.prove(argparse.Namespace(**{**vars(args), "shared_cache": True}), worker, samples=samples,
                 on_hit=lambda stage, segmented, body: received.append((stage, segmented, body)))
    if not all(worker.get(k) is True for k in ("ok", "http_verified", "cache_read_verified",
                                               "shared_cache_verified", "shared_cache_cleaned")):
        raise RuntimeError("incomplete shared worker proof")
    hits = [(step["stage"], event) for step in worker["stages"]
            for event in step["serving"]["shared_cache"] if event["operation"] == "hit"]
    if len(hits) != len(HITS) or [(stage, seg) for stage, seg, _ in received] != HITS:
        raise RuntimeError("missing or reordered cache streams")
    for (stage, segmented, body), (recorded_stage, event) in zip(received, hits):
        label, _, key, _ = native.cache_fixtures(event["writer_pid"])[segmented]
        if (recorded_stage != stage or event["variant"] != label or event["key"] != key
                or event["http_status"] != 200 or event["eof"] is not True
                or event["bytes"] != len(body) or event["sha256"] != sha(body) or samples[segmented] != body):
            raise RuntimeError("cache stream does not match its writer or MP3")
    report.update(http_verified=True, cache_files_verified=True, cache_read_verified=True)
    return received


def prove(args, report=None):
    if report is None:
        report = {}
    report.clear()
    report.update(ok=False, mode=args.mode, stage="preparation", reads=[], http_verified=False,
                  cache_files_verified=False, cache_read_verified=False, pcm_verified=False,
                  pcm_eof_verified=False, cancellation_verified=False, synthesis_verified=False,
                  playback_verified=False)
    if args.mode not in ("offline", "integrated"):
        raise ValueError("unknown PCM mode")
    binary = shutil.which(str(args.ffmpeg))
    if not binary:
        raise ValueError("FFmpeg executable not found")
    ffmpeg = Path(binary).resolve(strict=True)
    decoder = Path(args.decoder).resolve(strict=True)
    samples = {seg: sample(ffmpeg, seg) for seg in (False, True)}
    direct = {seg: reference(ffmpeg, data) for seg, data in samples.items()}
    if samples[False] == samples[True] or direct[False] == direct[True]:
        raise ValueError("indistinguishable test tones")
    if args.mode == "integrated":
        report["stage"] = "cache"
        reads = cache_reads(args, report, samples)
    else:
        reads = [("offline", seg, data) for seg, data in samples.items()]

    report["stage"] = "cancellation"
    report["cancel"] = decode(decoder, ffmpeg, reads[0][2], direct[False], cancel=True)
    report["cancellation_verified"] = True
    report["stage"] = "decode"
    for stage, seg, body in reads:
        result = decode(decoder, ffmpeg, body, direct[seg])
        report["reads"].append(dict(stage=stage, variant="startup_segments" if seg else "legacy",
                                    mp3_sha256=sha(body), **result))
    report.update(ok=True, pcm_verified=True, pcm_eof_verified=True, stage="complete")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for name in ("offline", "integrated"):
        sub = modes.add_parser(name)
        sub.add_argument("--decoder", required=True, type=Path, help="local osaka-tts example cache_pcm")
        sub.add_argument("--ffmpeg", default="ffmpeg", help="local FFmpeg executable with libmp3lame")
        if name == "integrated":
            native.add_package_arguments(sub)
    report = {}
    try:
        prove(parser.parse_args(), report)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        report["error"] = type(exc).__name__
        if isinstance(exc, OSError):
            report["errno"] = errno.errorcode.get(exc.errno, "unknown")
            report["reason"] = exc.strerror
        elif isinstance(exc, (RuntimeError, ValueError)):
            report["reason"] = str(exc)[:120]
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
