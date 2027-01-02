"""Controles da cog, das views e do estado local do auxiliar da #59."""

import asyncio
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


spec = importlib.util.spec_from_file_location(
    "feedback_helper", Path(__file__).resolve().parents[1] / "feedback.py"
)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)

CLICK = dict(
    v=1, op="feedback.resolve_prompt", event_id="101", guild_id="1",
    channel_id="11", message_id="50", actor_id="12", protocol="42",
    can_manage=True, remaining_ms=1500,
)


def reader(**changes):
    stream = asyncio.StreamReader()
    stream.feed_data(json.dumps(CLICK | changes).encode() + b"\n")
    stream.feed_eof()
    return stream


class FeedbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service = await helper.FeedbackService.create()
        self.cog = self.service.cog
        self.cog.resolve_feedback = AsyncMock(side_effect=AssertionError("exclusão indevida"))

    async def asyncTearDown(self):
        self.cog.resolve_feedback.assert_not_called()
        self.assertIsNone(helper.current.get(None))

    async def test_restores_each_open_view_once(self):
        views = self.service.views.copy()
        self.assertEqual({key: view.protocol for key, view in views.items()},
                         {50: "42", 52: "FDB-000045", 60: "44"})
        await self.cog._restore_persistent_views()
        self.assertEqual(self.service.views, views)
        for view in views.values():
            self.assertTrue(view.is_persistent())
            self.assertIsNone(view.timeout)

    async def test_button_calls_cog_and_only_the_actor_can_confirm(self):
        with patch.object(self.cog, "ask_resolve_confirmation",
                          wraps=self.cog.ask_resolve_confirmation) as ask:
            view = await self.service.prompt(CLICK)
            ask.assert_awaited_once()
            self.assertEqual(ask.await_args.args[1], "42")
        self.assertIsInstance(view, helper.ResolveConfirmationView)
        self.assertEqual((view.protocol, view.timeout, view.actor_id), ("42", 60, 12))
        self.assertEqual(self.service.callbacks, 1)
        self.assertNotIn(view, self.service.views.values())
        interaction = SimpleNamespace(user=SimpleNamespace(id=12), response=AsyncMock())
        self.assertTrue(await view.interaction_check(interaction))
        interaction.user.id = 13
        self.assertFalse(await view.interaction_check(interaction))
        self.assertIs(interaction.response.send_message.await_args.kwargs["ephemeral"], True)

    async def test_denial_precedes_document_lookup_even_for_a_closed_ticket(self):
        with patch.object(self.cog.feedbacks, "find_one", side_effect=AssertionError) as find:
            for protocol, message in (("42", "50"), ("43", "51"), ("99", "50")):
                result = await helper.Server(self.service, None).receive(
                    reader(protocol=protocol, message_id=message, can_manage=False)
                )
                self.assertEqual(result["action"], "denied")
                self.assertIs(result["ephemeral"], True)
            find.assert_not_called()

    async def test_restored_button_checks_the_current_state_on_each_click(self):
        server = helper.Server(self.service, None)
        self.assertEqual((await server.receive(reader()))["action"], "resolve_confirmation")
        closed = tuple(dict(doc, status=helper.STATUS_RESOLVED) for doc in helper.RECORDS)
        with patch.object(helper, "RECORDS", closed):
            result = await server.receive(reader(event_id="102"))
        self.assertEqual(result["action"], "unavailable")
        self.assertEqual(self.service.callbacks, 2)

    async def test_origin_guild_cannot_use_the_forum_guild_button(self):
        server = helper.Server(self.service, None)
        ticket = dict(protocol="44", channel_id="21", message_id="60")
        origin = await server.receive(reader(guild_id="1", **ticket))
        self.assertEqual(origin["action"], "unavailable")
        self.assertEqual(self.service.callbacks, 0)
        forum = await server.receive(reader(event_id="102", guild_id="2", **ticket))
        self.assertEqual(forum["action"], "resolve_confirmation")
        self.assertEqual(self.service.callbacks, 1)

    async def test_concurrent_clicks_keep_their_own_message_binding(self):
        started, resume = asyncio.Event(), asyncio.Event()
        original = self.cog.feedbacks.find_one

        async def paused(query):
            if not started.is_set():
                started.set()
                await resume.wait()
            return await original(query)

        server = helper.Server(self.service, None)
        async with asyncio.timeout(2):
            self.enterContext(patch.object(self.cog.feedbacks, "find_one", paused))
            first = asyncio.create_task(server.receive(reader()))
            await started.wait()
            second = await server.receive(reader(event_id="102", message_id="51"))
            resume.set()
            result = await first
        self.assertEqual((result["action"], second["action"]),
                         ("resolve_confirmation", "unavailable"))

    async def test_failure_and_timeout_are_private_errors_without_action(self):
        server = helper.Server(self.service, None)
        for effect, code in ((ValueError("detalhes internos"), "internal"),
                             (asyncio.Event().wait, "expired")):
            async def fail(*args):
                if isinstance(effect, Exception):
                    raise effect
                await effect()

            with patch.object(self.cog, "ask_resolve_confirmation", fail):
                result = await server.receive(reader(remaining_ms=40))
            self.assertEqual(result, dict(v=1, event_id="101", status="error", code=code))
        self.assertEqual((await server.receive(reader()))["action"], "resolve_confirmation")

    async def test_cog_cannot_reply_twice_or_change_privacy_actor_or_protocol(self):
        server = helper.Server(self.service, None)
        for fault in ("twice", "public", "actor", "protocol"):
            async def wrong(interaction, protocol):
                await self.cog.feedbacks.find_one({"protocol": protocol})
                view = helper.ResolveConfirmationView(
                    self.cog, "43" if fault == "protocol" else protocol,
                    actor_id=13 if fault == "actor" else 12,
                )
                await interaction.response.send_message(view=view, ephemeral=fault != "public")
                if fault == "twice":
                    await interaction.response.send_message(view=view, ephemeral=True)

            with self.subTest(fault=fault), patch.object(self.cog, "ask_resolve_confirmation", wrong):
                result = await server.receive(reader())
                self.assertEqual(result, dict(v=1, event_id="101", status="error", code="internal"))

    async def test_atomic_observation_matches_the_real_view(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observed.json"
            server = helper.Server(self.service, path)
            result = await server.receive(reader())
            expected = await self.service.prompt(CLICK)
            stats = json.loads(path.read_bytes())
            self.assertEqual(stats, dict(
                pid=os.getpid(), calls=1, callbacks=1, restored=3,
                last=dict(action=result["action"], ephemeral=True, actor_id=12,
                          callback=True, components=expected.to_components()),
            ))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    async def test_observation_never_replaces_another_file_link_or_socket(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as live:
            root = Path(directory)
            path, other = root / "listener", root / "other"
            helper.bind(live, other)
            identity = other.stat()
            original = root / "existing"
            original.write_text("preservar")
            link = root / "alias"
            link.symlink_to(original)
            broken = root / "broken"
            broken.symlink_to(root / "absent")
            for stats in (path, helper.lock_path(path), other, link, broken, original):
                with self.subTest(stats=stats), self.assertRaises(ValueError):
                    await asyncio.wait_for(helper.run(path, stats), timeout=1)
            self.assertTrue(os.path.samestat(identity, other.stat()))
            self.assertTrue(link.is_symlink() and broken.is_symlink())
            self.assertEqual(original.read_text(), "preservar")

    async def listen(self, server, sock):
        task = asyncio.create_task(server.serve(sock))

        async def shutdown():
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.addAsyncCleanup(shutdown)

    async def start_server(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(root) / "s"
        server = helper.Server(self.service, None)
        sock = self.enterContext(socket.socket(socket.AF_UNIX))
        helper.bind(sock, path)
        await self.listen(server, sock)
        return path

    async def exchange(self, path, **changes):
        async with asyncio.timeout(2):
            stream, writer = await asyncio.open_unix_connection(path)
            try:
                # Assim como o runtime, espere a resposta sem fechar a escrita.
                writer.write(json.dumps(CLICK | changes).encode() + b"\n")
                await writer.drain()
                raw = await stream.read()
                self.assertEqual(raw.count(b"\n"), 1)
                self.assertTrue(raw.endswith(b"\n"))
                return json.loads(raw)
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_runtime_probe_does_not_require_write_shutdown(self):
        path = await self.start_server()
        event = "18446744073709551614"
        result = await self.exchange(path, event_id=event, can_manage=False, remaining_ms=500)
        self.assertEqual(result, dict(v=1, event_id=event, status="ok",
                                      action="denied", ephemeral=True, protocol="42"))
        self.assertEqual(self.service.callbacks, 1)

    async def test_real_helper_starts_while_supervisor_locks_the_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = os.open(root, os.O_DIRECTORY)
        self.addCleanup(os.close, directory)
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path, stats = root / "feedback.sock", root / "stats"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", helper.__file__, "--socket", path, "--stats", stats,
            env={}, stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(10):
                while not stats.exists():
                    self.assertIsNone(proc.returncode)
                    await asyncio.sleep(0.01)
            result = await self.exchange(path)
            self.assertEqual(result["action"], "resolve_confirmation")
            self.assertEqual(json.loads(stats.read_bytes())["pid"], proc.pid)
        finally:
            if proc.returncode is None:
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(path.exists())
        self.assertEqual(helper.lock_path(path).stat().st_mode & 0o777, 0o600)

    async def test_queued_eighteenth_client_preserves_the_next_confirmation(self):
        # Só a fila de accept é controlada. Todos os pares são AF_UNIX reais.
        loop = asyncio.get_running_loop()
        queued = asyncio.Queue()

        async def accept(_):
            return await queued.get(), None

        def client():
            local, remote = socket.socketpair()
            local.setblocking(False)
            remote.setblocking(False)
            self.addCleanup(local.close)
            queued.put_nowait(remote)
            return local

        async def request(event):
            peer = client()
            await loop.sock_sendall(peer, json.dumps(CLICK | {"event_id": event}).encode() + b"\n")
            reader, writer = await asyncio.open_connection(sock=peer)
            try:
                return json.loads(await reader.read())
            finally:
                writer.close()
                await writer.wait_closed()

        self.enterContext(patch.object(loop, "sock_accept", accept))
        server = helper.Server(self.service, None)
        listener, control = socket.socketpair()
        self.enterContext(control)
        await self.listen(server, self.enterContext(listener))
        async with asyncio.timeout(5):
            for index in range(4):
                idle = [client() for _ in range(17)]
                number = str(200 + 2 * index)
                self.assertEqual(await request(number), helper.error(number, "busy"))
                self.assertEqual(self.service.callbacks, index)
                for peer in idle:
                    peer.close()
                while server.active:
                    await asyncio.sleep(.001)
                result = await request(str(201 + 2 * index))
                self.assertEqual(result["action"], "resolve_confirmation")
                self.assertEqual(self.service.callbacks, index + 1)

    async def test_seventeenth_client_gets_a_correlated_refusal_then_recovers(self):
        path = await self.start_server()
        pending = []
        async with asyncio.timeout(2):
            for _ in range(16):
                stream, writer = await asyncio.open_unix_connection(path)
                self.addCleanup(writer.close)
                writer.write(b"{")
                pending.append((stream, writer))
            result = await self.exchange(path)
            self.assertEqual(result, dict(v=1, event_id="101", status="error", code="busy"))
            self.assertEqual(self.service.callbacks, 0)
            for stream, writer in pending:
                writer.write_eof()
                self.assertEqual(json.loads(await stream.read())["code"], "invalid_request")
                writer.close()
                await writer.wait_closed()
            result = await self.exchange(path, event_id="102")
            self.assertEqual(result["action"], "resolve_confirmation")
            self.assertEqual(self.service.callbacks, 1)


class SocketTests(unittest.TestCase):
    def test_lock_never_follows_a_link_or_changes_an_existing_file(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            path = Path(directory) / "listener"
            lock = helper.lock_path(path)
            original = Path(directory) / "existing"
            original.write_text("preservar")
            original.chmod(0o640)
            lock.symlink_to(original)
            with self.assertRaises(OSError):
                helper.bind(sock, path)
            self.assertTrue(lock.is_symlink())
            lock.unlink()
            original.rename(lock)
            with self.assertRaises(ValueError):
                helper.bind(sock, path)
            self.assertEqual(lock.read_text(), "preservar")
            self.assertEqual(lock.stat().st_mode & 0o777, 0o640)

    def test_refuses_exposed_directory_and_existing_file(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            path = Path(directory) / "listener"
            path.parent.chmod(0o755)
            with self.assertRaises(ValueError):
                helper.bind(sock, path)
            path.parent.chmod(0o700)
            path.write_text("preservar")
            with self.assertRaises(FileExistsError):
                helper.bind(sock, path)
            self.assertEqual(path.read_text(), "preservar")

    def test_live_socket_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as original:
            path = Path(directory) / "listener"
            helper.bind(original, path)
            identity = path.stat()
            with socket.socket(socket.AF_UNIX) as other, self.assertRaises(FileExistsError):
                helper.bind(other, path)
            self.assertTrue(os.path.samestat(identity, path.stat()))
            self.assertTrue(original.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))


if __name__ == "__main__":
    unittest.main()
