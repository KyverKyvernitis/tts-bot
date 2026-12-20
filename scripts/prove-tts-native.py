#!/usr/bin/env python3
"""Exercise two trusted, prebuilt local workers in a disposable A -> B -> A installation.

Supply the SHA-256 of each original manifest independently. Use a trusted local
osaka-release binary. By default the proof uses private HTTP status requests.
Use --cache to exercise only private cache reads and writes on each serving child.
No mode requests provider synthesis or audio playback.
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
import re
import socket
import stat
import struct
import subprocess
import tempfile
import time
from typing import NamedTuple


spec = importlib.util.spec_from_file_location("native_installer", Path(__file__).with_name("install-tts-native.py"))
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class Package(NamedTuple):
    directory: Path
    pin: str
    target: str
    version: str
    release: str
    worker_sha256: str
    manifest: dict


def package(directory, pin):
    if not re.fullmatch("[0-9a-fA-F]{64}", pin):
        raise ValueError("invalid manifest pin")
    directory = Path(directory).absolute()
    manifest, _, _ = installer.load_manifest(directory / "manifest.json", manifest_sha256=pin)
    workers = [item for item in manifest["artifacts"] if item["name"] == "tts-worker"]
    if not workers or any(item.get("file") != item["name"] for item in manifest["artifacts"]):
        raise ValueError("expected a local tts-worker package")
    return Package(directory, pin.lower(), manifest["target"], manifest["version"],
                   installer.release_id(manifest), workers[0]["sha256"], manifest)


def audit(verifier, target, current, previous, root=None):
    cmd = [Path(verifier).absolute(), target, current.directory, current.pin, previous.directory, previous.pin]
    if root is not None:
        cmd.append(root)
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, env={}, timeout=30)
    if result.returncode:
        failure = json.loads(result.stderr) if result.returncode == 1 else {}
        reason = failure.get("error", "verifier_failed") if isinstance(failure, dict) else "verifier_failed"
        raise RuntimeError(f"osaka-release: {reason}")
    evidence = json.loads(result.stdout)
    if (not isinstance(evidence, dict) or evidence.get("schema") != "osaka-release-check-v1"
            or evidence.get("target") != target
            or evidence.get("files_verified") is not True or evidence.get("running_process_verified") is not False
            or evidence.get("snapshot_verified") is not (root is not None)
            or evidence.get("restart_required") is not (True if root is not None else None)):
        raise RuntimeError("unexpected osaka-release evidence")
    for key, pkg in (("current", current), ("previous", previous)):
        if evidence.get(key) != {"release": pkg.release, "version": pkg.version}:
            raise RuntimeError("unexpected osaka-release pair")
    return evidence


def worker_digest(stream, manifest):
    worker, = (item for item in manifest["artifacts"] if item["name"] == "tts-worker")
    if os.fstat(stream.fileno()).st_size != worker["bytes"]:
        raise ValueError("unexpected worker size")
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(65536), b""):
        digest.update(chunk)
    if digest.hexdigest() != worker["sha256"]:
        raise ValueError("unexpected worker SHA-256")
    return digest.hexdigest()


def worker_identity(process, directory, manifest):
    """Measure the child's executable, not just the path used to launch it."""
    if process.poll() is not None:
        raise RuntimeError("worker exited before identity check")
    selected = (directory / "tts-worker").lstat()
    with Path(f"/proc/{process.pid}/exe").open("rb") as image:
        if not os.path.samestat(selected, os.fstat(image.fileno())):
            raise ValueError("worker executable inode mismatch")
        return worker_digest(image, manifest)


@contextlib.contextmanager
def peer_socket(process, path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))
        cred = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        pid, uid, _ = struct.unpack("iII", cred)
        if pid != process.pid or uid != os.getuid():
            raise ValueError("unexpected socket peer PID or UID")
        yield client


def request_json(process, path, task=False):
    body = b'{"task":"tts_agent_status"}' if task else b""
    route = "POST /task" if task else "GET /health"
    headers = (f"{route} HTTP/1.1\r\nHost: local\r\nConnection: close\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n")
    with peer_socket(process, path) as client:
        client.sendall(headers.encode("ascii") + body)
        with http.client.HTTPResponse(client) as response:
            response.begin()
            if (response.status != 200 or response.headers.get_content_type() != "application/json"
                    or response.getheader("Transfer-Encoding") is not None
                    or not 0 < int(response.getheader("Content-Length", "0")) <= 65536):
                raise ValueError("invalid worker HTTP response")
            return json.loads(response.read())


def validate_reply(payload, pid):
    if (not isinstance(payload, dict) or payload.get("ok") is not True
            or payload.get("native") is not True or payload.get("available") is not True
            or payload.get("state") != "ready" or payload.get("runtime_kind") != "rust"
            or type(payload.get("protocol")) is not int or payload["protocol"] != 1
            or type(payload.get("pid")) is not int or payload["pid"] != pid
            or not isinstance(payload.get("native_version"), str) or not payload["native_version"]):
        raise ValueError("invalid worker PID, protocol or readiness")


def verify_responder(process, path, directory, manifest, task=False):
    digest = worker_identity(process, directory, manifest)
    reply = request_json(process, path, task)
    validate_reply(reply, process.pid)
    if reply["native_version"] != manifest["version"]:
        raise ValueError("worker version differs from manifest")
    if worker_identity(process, directory, manifest) != digest or process.poll() is not None:
        raise RuntimeError("worker changed while answering")
    return {"pid": reply["pid"], "protocol": reply["protocol"], "native_version": reply["native_version"],
            "worker_health": reply["state"], "worker_sha256": digest, "http_status": 200,
            "response": "POST /task tts_agent_status" if task else "GET /health"}


# Small, bounded wire format for the local cache fixtures. Require the complete
# terminal chunk and a closed connection, including when the payload matches.
CACHE_WIRE_LIMIT = 65536


def parse_cache_response(raw: bytes):
    if len(raw) > CACHE_WIRE_LIMIT:
        raise ValueError("oversized cache response")
    head, separator, body = raw.partition(b"\r\n\r\n")
    if not separator or len(head) > 8192:
        raise ValueError("invalid cache response header")
    status, *lines = head.decode("ascii").split("\r\n")
    match = re.fullmatch(r"HTTP/1\.1 ([1-5][0-9]{2}) [ -~]+", status)
    if not match:
        raise ValueError("invalid cache response status")
    code = int(match[1])
    headers = {}
    for line in lines:
        field = re.fullmatch(r"([A-Za-z0-9-]+):([ -~]*)", line)
        if not field or field[1].lower() in headers:
            raise ValueError("ambiguous cache response header")
        headers[field[1].lower()] = field[2].strip()
    if headers.get("connection") != "close" or "content-encoding" in headers or "trailer" in headers:
        raise ValueError("unexpected cache response headers")
    if "transfer-encoding" not in headers:
        if headers.get("content-length") != str(len(body)):
            raise ValueError("cache response length mismatch")
        return code, headers, body
    if headers["transfer-encoding"] != "chunked" or "content-length" in headers:
        raise ValueError("ambiguous cache response framing")
    payload = bytearray()
    pos = 0
    while True:
        end = body.find(b"\r\n", pos, pos + 6)
        if end < 0 or not re.fullmatch(rb"0|[1-9A-Fa-f][0-9A-Fa-f]{0,3}", body[pos:end]):
            raise ValueError("invalid or missing cache chunk length")
        length = int(body[pos:end], 16)
        start = end + 2
        pos = start + length + 2
        if body[pos - 2:pos] != b"\r\n":
            raise ValueError("incomplete cache chunk")
        if not length:
            if pos != len(body):
                raise ValueError("trailing bytes after cache stream")
            return code, headers, bytes(payload)
        payload.extend(body[start:pos - 2])


def cache_exchange(process, path, directory, manifest, route, body, headers):
    fields = {name.lower(): value for name, value in headers.items()}
    if route == "/tts-agent/synthesize.stream":
        query = json.loads(body)
        if (not isinstance(query, dict) or query.get("engine") not in ("edge", "gtts")
                or query.get("cache_mode") != "only" or query.get("cache_only") is not True):
            raise ValueError("cache-only request required")
        allowed = {"content-type"}
    elif route == "/tts-agent/cache.raw":
        allowed = {"content-type", "x-core-cache-key", "x-core-audio-format", "x-core-sha256"}
    else:
        raise ValueError("unexpected cache route")
    if (len(fields) != len(headers) or not fields.keys() <= allowed
            or not all(re.fullmatch(r"[ -~]+", value) for value in fields.values())):
        raise ValueError("invalid cache request headers")
    request = (f"POST {route} HTTP/1.1\r\nHost: local\r\nConnection: close\r\n"
               f"Content-Length: {len(body)}\r\n")
    request += "".join(f"{name}: {value}\r\n" for name, value in fields.items())
    digest = worker_identity(process, directory, manifest)
    with peer_socket(process, path) as client:
        deadline = time.monotonic() + 3
        client.sendall((request + "\r\n").encode("ascii") + body)
        raw = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("cache response timeout")
            client.settimeout(remaining)
            part = client.recv(8192)
            if not part:
                break
            raw.extend(part)
            if len(raw) > CACHE_WIRE_LIMIT:
                raise ValueError("oversized cache response")
    if worker_identity(process, directory, manifest) != digest or process.poll() is not None:
        raise RuntimeError("worker changed during cache exchange")
    status, response, payload = parse_cache_response(bytes(raw))
    streaming = route == "/tts-agent/synthesize.stream" and status == 200
    if ("transfer-encoding" in response) != streaming:
        raise ValueError("wrong cache response framing for route")
    return status, response, payload


def cache_fixtures(pid):
    key = "u3-cache-proof-legacy-0001"
    variant = hashlib.sha256(b"tts-startup-segments-v1\0" + key.encode("ascii")).hexdigest()
    # The Rust worker reads at most 16 KiB per chunk. The distinguishing byte
    # follows a common first chunk and an embedded chunk terminator lookalike.
    prefix = bytes(range(256)) * 64 + b"\r\n0\r\n\r\n" + str(pid).encode("ascii")
    return (("legacy", False, key, prefix + b"\x00"), ("startup_segments", True, variant, prefix + b"\x01"))


def verify_cache_files(cache, expected):
    if not stat.S_ISDIR(cache.lstat().st_mode) or set(cache.iterdir()) != set(expected):
        raise RuntimeError("unexpected private cache files")
    for entry, content in expected.items():
        info = entry.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != len(content) or entry.read_bytes() != content:
            raise RuntimeError("private cache entry changed")


def exercise_cache(process, path, directory, manifest):
    """Require two independent cache hits and intact entries after a bad write."""
    cache = path.parent / "cache"
    if not stat.S_ISDIR(cache.lstat().st_mode) or any(cache.iterdir()):
        raise RuntimeError("expected empty private worker cache")
    expected = {}
    cases = cache_fixtures(process.pid)
    _, _, base_key, _ = cases[0]
    _, _, variant_key, variant_data = cases[1]

    def exchange(route, data, headers):
        return cache_exchange(process, path, directory, manifest, route, data, headers)

    def json_receipt(status, headers, data, wanted):
        if status != wanted or headers.get("content-type", "").split(";")[0] != "application/json":
            raise ValueError("unexpected cache HTTP response")
        reply = json.loads(data)
        if not isinstance(reply, dict) or reply.get("ok") is not (wanted == 200):
            raise ValueError("invalid cache JSON receipt")
        return reply

    def stream(segmented, payload=None):
        # Reads always use the base key. The worker must derive its own variant.
        data = json.dumps({"engine": "gtts", "text": "cache proof", "cache_key": base_key,
                           "cache_mode": "only", "cache_only": True, "startup_segments": segmented}).encode()
        status, headers, body = exchange("/tts-agent/synthesize.stream", data, {"Content-Type": "application/json"})
        if payload is None:
            reply = json_receipt(status, headers, body, 409)
            if (reply.get("error") != "cache_miss" or reply.get("cache_hit") is not False
                    or reply.get("cache_only") is not True or reply.get("engine") != "gtts"):
                raise ValueError("missing cache-only miss")
        else:
            required = {"transfer-encoding": "chunked", "content-type": "audio/mpeg",
                        "x-core-worker-audio-format": "mp3", "x-core-worker-engine": "gtts",
                        "x-core-worker-cache-hit": "true", "x-core-worker-stream-protocol": "2",
                        "x-core-worker-version": manifest["version"]}
            if status != 200 or body != payload or any(headers.get(k) != v for k, v in required.items()):
                raise ValueError("unexpected cache stream or bytes")
        return status

    def store(name, payload, invalid=False):
        headers = {"Content-Type": "application/octet-stream", "X-Core-Cache-Key": name,
                   "X-Core-Audio-Format": "mp3", "X-Core-Sha256": hashlib.sha256(payload).hexdigest()}
        data = payload[:-1] + b"!" if invalid else payload
        status, fields, body = exchange("/tts-agent/cache.raw", data, headers)
        reply = json_receipt(status, fields, body, 400 if invalid else 200)
        if invalid:
            if not isinstance(reply.get("error"), str) or "SHA-256" not in reply["error"]:
                raise ValueError("invalid cache write rejection")
        else:
            if (reply.get("cache_stored") is not True or type(reply.get("size")) is not int
                    or reply["size"] != len(payload)):
                raise ValueError("invalid cache write receipt")
            expected[cache / (name + ".mp3")] = payload
        verify_cache_files(cache, expected)
        return status

    worker, = (item for item in manifest["artifacts"] if item["name"] == "tts-worker")
    result = {"pid": process.pid, "worker_sha256": worker["sha256"]}
    for label, segmented, name, payload in cases:
        miss = stream(segmented)
        written = store(name, payload)
        hit = stream(segmented, payload)
        result[label] = {"key": name, "format": "mp3", "bytes": len(payload),
                         "sha256": hashlib.sha256(payload).hexdigest(), "miss_status": miss,
                         "write_status": written, "hit_status": hit, "eof": True}
    result["invalid_write_status"] = store(variant_key, variant_data, invalid=True)
    for label, segmented, _, payload in cases:
        result[label]["reread_status"] = stream(segmented, payload)
    return result


def verify_cache_receipt(serving):
    """Bind both complete readbacks to this stage's serving child."""
    proof = serving.get("cache")
    if (not isinstance(proof, dict) or type(proof.get("pid")) is not int
            or proof["pid"] != serving["pid"] or proof.get("worker_sha256") != serving["worker_sha256"]
            or proof.get("invalid_write_status") != 400):
        raise RuntimeError("inconsistent cache process or write receipt")
    for label, _, key, data in cache_fixtures(serving["pid"]):
        entry = proof.get(label)
        if (not isinstance(entry, dict) or entry.get("eof") is not True or entry.get("key") != key
                or entry.get("format") != "mp3" or entry.get("bytes") != len(data)
                or entry.get("sha256") != hashlib.sha256(data).hexdigest()
                or entry.get("miss_status") != 409 or entry.get("write_status") != 200
                or entry.get("hit_status") != 200 or entry.get("reread_status") != 200):
            raise RuntimeError("incomplete cache evidence: " + label)


@contextlib.contextmanager
def worker_child(directory, manifest, *, cache_proof=False):
    worker = (directory / "tts-worker").absolute()
    if not stat.S_ISREG(worker.lstat().st_mode):
        raise ValueError("expected regular worker executable")
    with worker.open("rb") as stream:
        worker_digest(stream, manifest)
    if not hasattr(socket, "SO_PEERCRED"):
        raise RuntimeError("SO_PEERCRED required for worker proof")
    # Fail explicitly in sandboxes without AF_UNIX, before spawning any worker.
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM):
            pass
    except OSError as exc:
        raise OSError(exc.errno, "private AF_UNIX socket unavailable") from exc
    with tempfile.TemporaryDirectory(prefix="u3-") as tmp:
        root = Path(tmp).resolve()
        path, cache = root / "s", root / "cache"
        cache.mkdir(mode=0o700)
        command = [str(worker), "--socket", str(path), "--cache-dir", str(cache), "--owner-stdin"]
        process = subprocess.Popen(command, cwd=root, env={"HOME": str(root), "TMPDIR": str(root)},
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, close_fds=True)
        try:
            deadline = time.monotonic() + 10
            while not path.is_socket() or stat.S_IMODE(path.lstat().st_mode) != 0o600:
                if process.poll() is not None:
                    raise RuntimeError(f"worker {process.pid} exited before readiness ({process.returncode})")
                if time.monotonic() >= deadline:
                    raise TimeoutError("private worker socket not ready")
                time.sleep(0.025)
            yield process, path
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise
        if process.returncode != 0 or os.path.lexists(path):
            raise RuntimeError("worker exit or socket check failed")
        # Check the final files again after shutdown, before the private directory is discarded.
        expected = {}
        if cache_proof:
            expected = {cache / (key + ".mp3"): data for _, _, key, data in cache_fixtures(process.pid)}
        verify_cache_files(cache, expected)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            try:
                client.connect(str(path))
            except FileNotFoundError:
                pass
            else:
                raise RuntimeError("old worker still accepts connections")


def probe(directory, manifest):
    with worker_child(directory, manifest) as (process, path):
        result = verify_responder(process, path, directory, manifest)
    return dict(result, role="probe", exited=True, socket_closed=True, cache_empty=True)


def serve(directory, manifest, *, cache=False):
    with worker_child(directory, manifest, cache_proof=cache) as (process, path):
        verify_responder(process, path, directory, manifest)
        result = verify_responder(process, path, directory, manifest, task=True)
        if cache:
            result["cache"] = exercise_cache(process, path, directory, manifest)
    return dict(result, role="serve", exited=True, socket_closed=True, cache_empty=not cache)


def select(root, pkg, previous, verifier, pids=None, *, cache=False):
    if pids is None:
        pids = set()
    probes = []

    def record(receipt, role):
        if not isinstance(receipt, dict):
            raise RuntimeError("missing worker receipt")
        pid = receipt.get("pid")
        response = "GET /health" if role == "probe" else "POST /task tts_agent_status"
        if (type(pid) is not int or pid < 1 or pid in pids or receipt.get("role") != role
                or receipt.get("native_version") != pkg.version
                or type(receipt.get("protocol")) is not int or receipt["protocol"] != 1
                or receipt.get("worker_sha256") != pkg.worker_sha256 or receipt.get("worker_health") != "ready"
                or receipt.get("exited") is not True or receipt.get("socket_closed") is not True
                or receipt.get("cache_empty") is not (role == "probe" or not cache)
                or receipt.get("http_status") != 200 or receipt.get("response") != response):
            raise RuntimeError("inconsistent worker receipt")
        if cache and role == "serve":
            verify_cache_receipt(receipt)
        pids.add(pid)
        return receipt

    def check(directory, manifest):
        if manifest != pkg.manifest:
            raise RuntimeError("candidate differs from pinned package")
        receipt = record(probe(directory, pkg.manifest), "probe")
        probes.append({**receipt, "phase": "current" if directory == root / "current" else "staging"})
        return receipt

    status = installer.install(pkg.directory / "manifest.json", root, target=pkg.target,
                               manifest_sha256=pkg.pin, check=check)
    expected = "releases/" + pkg.release
    backup = "releases/" + previous.release if previous else None
    # osaka-release requires a pair. Check the initial installation without inventing a backup.
    if (os.path.lexists(root / "transaction.json") or not probes or not isinstance(status.get("health"), dict)
            or probes[-1] != {**status["health"], "phase": "current"}
            or status != installer.read_record(root / "status.json") or status.get("restart_required") is not True
            or installer.read_pointer(root / "current", root) != expected
            or installer.read_pointer(root / "previous", root) != backup):
        raise RuntimeError("inconsistent installation")
    installer.verify_selection(root, expected, backup, status)
    if previous is not None:
        audit(verifier, pkg.target, pkg, previous, root)
    options = {"cache": True} if cache else {}
    serving = record(serve(root / "current", pkg.manifest, **options), "serve")
    return {"release": pkg.release, "previous": previous.release if previous else None,
            "pair_verified": previous is not None, "probes": probes, "serving": serving}


def prove(args, report=None):
    if report is None:
        report = {}
    report.clear()
    report.update(ok=False, stage="preflight", stages=[], http_verified=False,
                  cache_read_verified=False, synthesis_verified=False, playback_verified=False)
    cache = getattr(args, "cache", False) is True
    if cache:
        report["cache_requested"] = True
    target = installer.current_target()
    if args.target is not None and args.target != target:
        raise ValueError("host target mismatch")
    a, b = package(args.package_a, args.sha_a), package(args.package_b, args.sha_b)
    audit(args.verifier, target, a, b)
    # Different helpers or labels do not demonstrate different worker executables.
    if a.worker_sha256 == b.worker_sha256:
        raise RuntimeError("identical worker executables")
    report.update(target=target, packages={
        label: {"manifest_sha256": pkg.pin, "release": pkg.release, "worker_sha256": pkg.worker_sha256}
        for label, pkg in (("A", a), ("B", b))
    })
    pids = set()
    with tempfile.TemporaryDirectory(prefix="tts-aba-") as temp:
        root = Path(temp).resolve() / "runtime"
        for label, pkg, previous in (("A", a, None), ("B", b, a), ("return-A", a, b)):
            report["stage"] = label
            step = select(root, pkg, previous, args.verifier, pids, cache=cache)
            if label == "A":
                first = (root / "current" / "tts-worker").stat()
            elif label == "return-A" and not os.path.samestat(first, (root / "current" / "tts-worker").stat()):
                raise RuntimeError("return did not reuse the original worker")
            report["stages"].append({"stage": label, **step})
    report.update(ok=True, stage="complete", http_verified=True, cache_read_verified=cache)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for label in ("a", "b"):
        parser.add_argument("--package-" + label, type=Path, required=True)
        parser.add_argument("--sha-" + label, required=True, help="trusted SHA-256 of the original manifest")
    parser.add_argument("--verifier", type=Path, required=True, help="path to the local osaka-release executable")
    parser.add_argument("--target", help="expected host target")
    parser.add_argument("--cache", action="store_true",
                        help="also verify cache-only misses, writes and exact streaming hits for each worker")
    report = {}
    try:
        prove(parser.parse_args(), report)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        report["error"] = type(exc).__name__
        if isinstance(exc, OSError):
            report["errno"] = errno.errorcode.get(exc.errno, "unknown")
            if exc.strerror == "private AF_UNIX socket unavailable":
                report["reason"] = exc.strerror
        elif isinstance(exc, (RuntimeError, ValueError)) and re.fullmatch(r"[a-zA-Z0-9 .:_-]{1,100}", str(exc)):
            report["reason"] = str(exc)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
