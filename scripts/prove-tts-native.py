#!/usr/bin/env python3
"""Exercise two trusted, prebuilt local workers in a disposable A -> B -> A installation.

Supply the SHA-256 of each original manifest independently. Use a trusted local
osaka-release binary. The proof is limited to private HTTP status requests.
It uses a fresh cache and never requests speech or audio playback.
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


def request_json(process, path, task=False):
    body = b'{"task":"tts_agent_status"}' if task else b""
    route = "POST /task" if task else "GET /health"
    headers = (f"{route} HTTP/1.1\r\nHost: local\r\nConnection: close\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))
        cred = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        pid, uid, _ = struct.unpack("iII", cred)
        if pid != process.pid or uid != os.getuid():
            raise ValueError("unexpected socket peer PID or UID")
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


@contextlib.contextmanager
def worker_child(directory, manifest):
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
        if process.returncode != 0 or os.path.lexists(path) or any(cache.iterdir()):
            raise RuntimeError("worker exit, socket or empty cache check failed")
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


def serve(directory, manifest):
    with worker_child(directory, manifest) as (process, path):
        verify_responder(process, path, directory, manifest)
        result = verify_responder(process, path, directory, manifest, task=True)
    return dict(result, role="serve", exited=True, socket_closed=True, cache_empty=True)


def select(root, pkg, previous, verifier, pids=None):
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
                or receipt.get("cache_empty") is not True
                or receipt.get("http_status") != 200 or receipt.get("response") != response):
            raise RuntimeError("inconsistent worker receipt")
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
    serving = record(serve(root / "current", pkg.manifest), "serve")
    return {"release": pkg.release, "previous": previous.release if previous else None,
            "pair_verified": previous is not None, "probes": probes, "serving": serving}


def prove(args, report=None):
    if report is None:
        report = {}
    report.clear()
    report.update(ok=False, stage="preflight", stages=[], http_verified=False,
                  cache_read_verified=False, synthesis_verified=False, playback_verified=False)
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
            step = select(root, pkg, previous, args.verifier, pids)
            if label == "A":
                first = (root / "current" / "tts-worker").stat()
            elif label == "return-A" and not os.path.samestat(first, (root / "current" / "tts-worker").stat()):
                raise RuntimeError("return did not reuse the original worker")
            report["stages"].append({"stage": label, **step})
    report.update(ok=True, stage="complete", http_verified=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for label in ("a", "b"):
        parser.add_argument("--package-" + label, type=Path, required=True)
        parser.add_argument("--sha-" + label, required=True, help="trusted SHA-256 of the original manifest")
    parser.add_argument("--verifier", type=Path, required=True, help="path to the local osaka-release executable")
    parser.add_argument("--target", help="expected host target")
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
