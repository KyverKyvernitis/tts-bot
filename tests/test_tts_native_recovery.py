"""Crash tests for the native installer. Only synthetic files are used.

Set OSAKA_RELEASE_BIN to the built osaka-release CLI for independent verification.
"""

import errno
import hashlib
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from dataclasses import dataclass, replace
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-tts-native.py"
spec = importlib.util.spec_from_file_location("native_installer", SCRIPT)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)

ANDROID = "aarch64-linux-android"
GNU = "x86_64-unknown-linux-gnu"
CRASH = 77


@dataclass
class Package:
    manifest_path: Path
    manifest: dict
    pin: str
    identity: str


def package(base, target, label):
    directory = base / label
    directory.mkdir()
    names = ["tts-worker"]
    if target == GNU:
        names.append("tts-worldline-native")
    artifacts = []
    for name in names:
        data = bytearray(64)
        data[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<HH", data, 16, 3, 62 if target == GNU else 183)
        data.extend(f"{name}-{label}".encode("ascii"))
        (directory / name).write_bytes(data)
        artifacts.append({"name": name, "file": name, "bytes": len(data),
                          "sha256": hashlib.sha256(data).hexdigest()})
    manifest = {"schema": "tts-native-artifact-v1", "target": target,
                "version": "1.0.0", "artifacts": artifacts}
    raw = json.dumps(manifest, indent=2).encode()
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    path = directory / "manifest.json"
    path.write_bytes(raw)
    return Package(path, manifest, hashlib.sha256(raw).hexdigest(),
                   hashlib.sha256(canonical).hexdigest())


def check(directory, manifest):
    digest = hashlib.sha256((directory / "tts-worker").read_bytes()).hexdigest()
    if digest != manifest["artifacts"][0]["sha256"]:
        raise RuntimeError("unexpected worker in simulated check")
    return {"worker_health": "simulated", "worker_sha256": digest}


def activate(root, pkg, probe=check):
    return installer.install(pkg.manifest_path, root, target=pkg.manifest["target"],
                             manifest_sha256=pkg.pin, check=probe)


def interrupt(root, pkg, action, edge, rollback=False):
    """In the spawned child only, exit at a real filesystem operation."""
    if multiprocessing.parent_process() is None:
        raise RuntimeError("interrupt requires an isolated child")
    restoring = False

    def probe(directory, manifest):
        nonlocal restoring
        if rollback and directory == root / "current":
            restoring = True
            raise RuntimeError("candidate refused")
        return check(directory, manifest)

    def hook(operation, verb, index):
        def wrapped(*args, **kwargs):
            selected = (restoring == rollback and verb == action[0]
                        and Path(args[index]) == root / action[1])
            if selected and edge == "before":
                os._exit(CRASH)
            result = operation(*args, **kwargs)
            if selected and edge == "after":
                os._exit(CRASH)
            return result
        return wrapped

    with patch.object(os, "replace", hook(os.replace, "replace", 1)), \
            patch.object(os, "unlink", hook(os.unlink, "unlink", 0)):
        if pkg is None:
            installer.recover(root)
        else:
            activate(root, pkg, probe)


class NativeRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "runtime"
        self.a = package(self.base, ANDROID, "A")
        self.b = package(self.base, ANDROID, "B")
        activate(self.root, self.a)

    def crash(self, pkg, action, edge, rollback=False):
        child = multiprocessing.get_context("spawn").Process(
            target=interrupt, args=(self.root, pkg, action, edge, rollback))
        child.start()
        child.join(15)
        if child.is_alive():
            child.kill()
            child.join()
            self.fail("synthetic installer did not terminate")
        self.assertEqual(child.exitcode, CRASH, (action, edge))

    def assert_selection(self, current, previous):
        self.assertFalse(os.path.lexists(self.root / "transaction.json"))
        for link, pkg in [("current", current), ("previous", previous)]:
            path = self.root / link
            if pkg is None:
                self.assertFalse(os.path.lexists(path))
                continue
            self.assertTrue(path.is_symlink(), f"missing pointer {link}")
            self.assertEqual(os.readlink(path), "releases/" + pkg.identity)
            self.assertEqual(json.loads((path / "manifest.json").read_bytes()), pkg.manifest)
            for item in pkg.manifest["artifacts"]:
                payload = (path / item["name"]).read_bytes()
                self.assertEqual(len(payload), item["bytes"])
                self.assertEqual(hashlib.sha256(payload).hexdigest(), item["sha256"])

        status = self.root / "status.json"
        if current is None:
            self.assertFalse(os.path.lexists(status))
            return
        self.assertTrue(status.is_file(), "missing status for selected release")
        expected = current.manifest
        self.assertEqual(json.loads(status.read_bytes()), {
            "ok": True, "release": current.identity, "restart_required": True,
            "target": expected["target"], "version": expected["version"],
            "schema": expected["schema"],
            "health": {"worker_health": "simulated",
                       "worker_sha256": expected["artifacts"][0]["sha256"]},
        })
        if previous is not None:
            self.audit(current, previous)

    def audit(self, current, previous, error=None):
        """Optionally check the same temporary snapshot with the read-only Rust CLI."""
        verifier = os.environ.get("OSAKA_RELEASE_BIN")
        if not verifier:
            return
        cmd = [verifier, current.manifest["target"], current.manifest_path.parent, current.pin,
               previous.manifest_path.parent, previous.pin, self.root]
        result = subprocess.run(cmd, capture_output=True, timeout=10)
        if error:
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(json.loads(result.stderr)["error"], error)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        evidence = json.loads(result.stdout)
        self.assertEqual(evidence["current"]["release"], current.identity)
        self.assertEqual(evidence["previous"]["release"], previous.identity)
        self.assertIs(evidence["snapshot_verified"], True)
        self.assertIs(evidence["files_verified"], True)
        self.assertIs(evidence["restart_required"], True)
        self.assertIs(evidence["running_process_verified"], False)

    def assert_recovered(self, current, previous):
        status = self.root / "status.json"
        published = status.read_bytes() if status.exists() else None
        with patch.object(installer, "health_check", side_effect=AssertionError("unexpected probe")):
            for _ in range(2):
                installer.recover(self.root)
                self.assert_selection(current, previous)
                if published is not None:
                    self.assertEqual(status.read_bytes(), published)

    def test_status_after_journal_removal(self):
        self.crash(self.b, ("unlink", "transaction.json"), "after")
        self.assertFalse(os.path.lexists(self.root / "transaction.json"))
        installer.recover(self.root)
        installer.recover(self.root)
        self.assert_selection(self.b, self.a)

    def transitions(self):
        # First install, replacement without a backup, return to a cached build.
        base = self.base / "gnu"
        base.mkdir()
        a, b = (package(base, GNU, label) for label in ("A", "B"))
        return [((), self.a), ((self.a,), self.b), ((a, b), a)]

    def cuts(self, before, candidate, actions, rollback=False):
        old = before[-1] if before else None
        backup = before[-2] if len(before) > 1 else None
        for action in actions:
            for edge in ("before", "after"):
                with self.subTest(installed=len(before), action=action, edge=edge):
                    self.root = Path(tempfile.mkdtemp(dir=self.base))
                    for pkg in before:
                        activate(self.root, pkg)
                    self.crash(candidate, action, edge, rollback)
                    pending = os.path.lexists(self.root / "transaction.json")
                    # The selected pair is committed by publishing its status.
                    published = (action == ("replace", "status.json") and edge == "after"
                                 or action == ("unlink", "transaction.json"))
                    if published and not rollback:
                        self.assert_recovered(candidate, old)
                    else:
                        self.assert_recovered(old, backup)
                    self.assertEqual(pending, (action, edge) not in {
                        (("replace", "transaction.json"), "before"),
                        (("unlink", "transaction.json"), "after"),
                    })

    def test_interrupt_selection(self):
        for before, candidate in self.transitions():
            actions = [("replace", "transaction.json")]
            if before:
                actions.append(("replace", "previous"))
            actions.extend([("replace", "current"), ("replace", "status.json"),
                            ("unlink", "transaction.json")])
            self.cuts(before, candidate, actions)

    def test_interrupt_rollback_after_failed_probe(self):
        for before, candidate in self.transitions():
            actions = [("replace" if before else "unlink", "current")]
            if before:
                actions.append(("replace" if len(before) == 2 else "unlink", "previous"))
            actions.append(("unlink", "transaction.json"))
            self.cuts(before, candidate, actions, rollback=True)

    def test_failed_status_write(self):
        dump = json.dump

        def full_disk(value, stream, **kwargs):
            if value.get("release") == self.b.identity:
                stream.write('{"ok":')
                raise OSError(errno.ENOSPC, "synthetic full disk")
            return dump(value, stream, **kwargs)

        with patch.object(json, "dump", full_disk):
            with self.assertRaisesRegex(OSError, "synthetic full disk"):
                activate(self.root, self.b)
        self.assert_selection(self.a, None)
        self.assert_recovered(self.a, None)

    def test_failed_probe_restores_original_evidence(self):
        def refuse(directory, manifest):
            if directory == self.root / "current":
                raise RuntimeError("candidate refused")
            return check(directory, manifest)

        status = self.root / "status.json"
        saved = status.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "candidate refused"):
            activate(self.root, self.b, refuse)
        self.assertEqual(status.read_bytes(), saved)
        self.assert_selection(self.a, None)
        self.assert_recovered(self.a, None)

    def test_return_to_cached_build_with_pinned_manifest_only(self):
        for target in (ANDROID, GNU):
            with self.subTest(target=target):
                base = self.base / target
                base.mkdir()
                self.root = base / "runtime"
                a, b = (package(base, target, label) for label in ("A", "B"))
                self.assertEqual(a.manifest["version"], b.manifest["version"])
                self.assertNotEqual(a.identity, b.identity)
                activate(self.root, a)
                self.assert_selection(a, None)
                activate(self.root, b)
                self.assert_selection(b, a)
                # Supply just the pinned manifest. The verifier retains both full packages.
                cached = replace(a, manifest_path=base / "manifest.json")
                cached.manifest_path.write_bytes(a.manifest_path.read_bytes())
                files = []
                for pkg in (a, b):
                    for item in pkg.manifest["artifacts"]:
                        files.append(self.root / "releases" / pkg.identity / item["name"])
                inodes = [p.stat().st_ino for p in files]
                for _ in range(2):
                    activate(self.root, cached)
                    self.assert_selection(a, b)
                    self.assertEqual([p.stat().st_ino for p in files], inodes)

    def test_recovery_can_itself_be_interrupted(self):
        activate(self.root, self.b)
        steps = (("replace", "current"), ("replace", "previous"), ("unlink", "transaction.json"))
        for step in steps:
            for edge in ("before", "after"):
                with self.subTest(step=step, edge=edge):
                    self.crash(self.a, ("replace", "current"), "after")
                    self.crash(None, step, edge)
                    pending = (self.root / "transaction.json").exists()
                    self.assertEqual(pending, (step[0], edge) != ("unlink", "after"))
                    self.assert_recovered(self.b, self.a)
                    activate(self.root, self.b)
                    self.assert_recovered(self.b, self.a)

    def test_damaged_backup_cannot_be_promoted_kept_or_discarded(self):
        activate(self.root, self.b)
        c = package(self.base, ANDROID, "C")
        # Keep the installed artifact and manifest mutually consistent.
        # The directory identity must still match the pinned release.
        backup = self.root / "releases" / self.a.identity
        worker = backup / "tts-worker"
        data = worker.read_bytes()[:-1] + b"!"
        worker.write_bytes(data)
        manifest = json.loads((backup / "manifest.json").read_bytes())
        manifest["artifacts"][0]["sha256"] = hashlib.sha256(data).hexdigest()
        (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        status = (self.root / "status.json").read_bytes()
        self.audit(self.b, self.a, "installed_manifest_mismatch")
        for candidate in (self.a, self.b, c):
            with self.subTest(candidate=candidate.identity):
                with self.assertRaises(ValueError):
                    activate(self.root, candidate)
                self.assertFalse((self.root / "transaction.json").exists())
                self.assertEqual((self.root / "status.json").read_bytes(), status)
                self.assertEqual(os.readlink(self.root / "current"), "releases/" + self.b.identity)
                self.assertEqual(os.readlink(self.root / "previous"), "releases/" + self.a.identity)

    def test_recovery_preserves_journal_until_backup_helper_is_intact(self):
        self.root = self.base / "gnu"
        a, b, c = (package(self.base, GNU, label) for label in ("GA", "GB", "GC"))
        activate(self.root, a)
        activate(self.root, b)
        self.crash(c, ("replace", "current"), "after")
        # The live links now name C/B. Recovery needs B/A from the journal.
        helper = self.root / "releases" / a.identity / "tts-worldline-native"
        original = helper.read_bytes()
        helper.write_bytes(original[:-1] + b"!")
        journal = (self.root / "transaction.json").read_bytes()
        for _ in range(2):
            with self.assertRaises(ValueError):
                installer.recover(self.root)
            self.assertEqual((self.root / "transaction.json").read_bytes(), journal)
            self.assertEqual(os.readlink(self.root / "current"), "releases/" + c.identity)
            self.assertEqual(os.readlink(self.root / "previous"), "releases/" + b.identity)
            self.audit(b, a, "journal_unresolved")
        helper.write_bytes(original)
        self.assert_recovered(b, a)
        activate(self.root, a)
        activate(self.root, a)
        self.assert_recovered(a, b)

    def test_legacy_split_without_journal_requires_diagnosis(self):
        status = self.root / "status.json"
        old = status.read_bytes()
        activate(self.root, self.b)
        status.write_bytes(old)
        self.audit(self.b, self.a, "status_mismatch")
        for _ in range(2):
            with self.assertRaises(ValueError):
                activate(self.root, self.b)
            self.assertFalse((self.root / "transaction.json").exists())
            self.assertEqual(status.read_bytes(), old)
            self.assertEqual(os.readlink(self.root / "current"), "releases/" + self.b.identity)

    def test_invalid_status_keeps_journal(self):
        self.crash(self.b, ("replace", "status.json"), "after")
        journal = self.root / "transaction.json"
        self.assertTrue(journal.is_file())
        saved = journal.read_bytes()
        status = self.root / "status.json"
        published = status.read_bytes()
        for field, value in (("release", "0" * 64), ("ok", 1), ("target", GNU)):
            with self.subTest(field=field):
                data = json.loads(published)
                data[field] = value
                status.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ValueError):
                    installer.recover(self.root)
                self.assertEqual(journal.read_bytes(), saved)
                self.audit(self.b, self.a, "journal_unresolved")
        status.write_bytes(published)
        self.assert_recovered(self.b, self.a)

    def test_sync_error_after_status_rename_does_not_undo_selection(self):
        sync = installer.sync_directory
        failed = False

        def fail_once(directory):
            nonlocal failed
            if directory == self.root and not failed:
                status = json.loads((directory / "status.json").read_bytes())
                if status["release"] == self.b.identity:
                    failed = True
                    raise OSError(errno.EIO, "synthetic sync failure")
            sync(directory)

        with patch.object(installer, "sync_directory", fail_once):
            with self.assertRaisesRegex(OSError, "synthetic sync failure"):
                activate(self.root, self.b)
        self.assert_recovered(self.b, self.a)


if __name__ == "__main__":
    unittest.main()
