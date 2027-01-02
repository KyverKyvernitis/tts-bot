"""Controles técnicos da segunda família da #59. Sem rede ou depósito externo."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from hybrid.python import bundle, feedback as helper


HELP = dict(
    v=1, op="help.open", event_id="201", guild_id="1", channel_id="11",
    actor_id="12", bot_prefix="_", source="slash", subject="ping", remaining_ms=1500,
)
PROBE = dict(
    v=1, op="feedback.resolve_prompt", event_id="18446744073709551614", guild_id="1",
    channel_id="11", message_id="50", actor_id="12", protocol="42",
    can_manage=False, remaining_ms=500,
)
DENIED = dict(v=1, event_id=PROBE["event_id"], status="ok", action="denied",
              protocol="42", ephemeral=True)
UNAVAILABLE = dict(v=1, event_id="201", status="error", code="module_unavailable")


async def request(server, obj):
    reader = asyncio.StreamReader()
    reader.feed_data(json.dumps(obj).encode() + b"\n")
    reader.feed_eof()
    return await server.receive(reader)


class HelpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.object(helper, "utility_enabled", return_value=True):
            self.server = helper.Server(await helper.FeedbackService.create(), None)

    def assert_clean(self):
        family = self.server.help
        self.assertFalse(family.lock.locked())
        self.assertIsNone(family.bot.settings_db)
        self.assertFalse(family.bot._help_activities)
        self.assertFalse(getattr(family.bot, "_open_help_cards", {}))
        self.assertIsNone(family.cog._core_worker_auto_wake_task)
        self.assertFalse(family.cog._help_permission_cache)
        self.assertFalse(family.cog._help_prefix_cache)
        self.assertFalse(family.cog._app_command_id_cache)

    async def test_feedback_and_rejected_requests_do_not_load_utility(self):
        self.assertEqual(await request(self.server, PROBE), DENIED)
        for fields in ({"op": "help.close"}, {"op": ["help.open"]}, {"source": {"slash": None}},
                       {"subject": "\ud800"}, {"remaining_ms": 0}, {"function": "help_command"}):
            with self.subTest(fields=fields):
                result = await request(self.server, HELP | fields)
                self.assertEqual(result["status"], "error")
                self.assertIsNone(self.server.help)
        self.assertEqual((await request(self.server, HELP))["action"], "help_card")
        self.assert_clean()

    async def test_uses_one_cog_for_the_real_prefix_and_slash_entrypoints(self):
        tasks = asyncio.all_tasks()
        await request(self.server, HELP)
        from utility.commands.help import HelpCommandMixin

        cog = self.server.help.cog
        self.assertIs(cog.on_message.__func__, HelpCommandMixin.on_message)
        self.assertIs(cog.help_command.callback, HelpCommandMixin.help_command.callback)
        with patch.object(cog, "_send_help_response", wraps=cog._send_help_response) as send:
            for i in range(24):
                source = "slash" if i % 2 else "prefix"
                prefix = f"Ω{i}!"
                result = await request(self.server, HELP | dict(
                    event_id=str(300 + i), bot_prefix=prefix, source=source,
                    guild_id=str(i % 3 + 1), actor_id=str(i + 40),
                ))
                self.assertIs(self.server.help.cog, cog)
                self.assertIs(result["ephemeral"], source == "slash")
                self.assertIn(prefix + "ping", str(result["components"]))
                self.assertIn(f"help:v1:{source}:{i + 40}:0:area", str(result["components"]))
                self.assertEqual(send.await_args.kwargs["subject"], "ping")
                self.assertIsNone(send.await_args.kwargs.get(
                    "prefix_command_message" if source == "slash" else "interaction"
                ))
                self.assert_clean()
            self.assertEqual(send.await_count, 24)
        self.assertEqual(asyncio.all_tasks(), tasks)

    async def test_cold_load_can_expire_before_the_listener_starts(self):
        loop = asyncio.get_running_loop()
        when = loop.time()
        handler = AsyncMock()
        check, _ = self.server.operations["help.open"]

        def load():
            nonlocal when
            when += 2
            return handler

        self.server.operations["help.open"] = (check, load)
        with patch.object(loop, "time", side_effect=lambda: when):
            result = await request(self.server, HELP)
        self.assertEqual(result, dict(v=1, event_id="201", status="error", code="expired"))
        handler.assert_not_called()
        self.assertEqual(await request(self.server, PROBE), DENIED)

    async def test_cancelled_build_releases_context_and_does_not_retry(self):
        await request(self.server, HELP)

        async def stalled(**kwargs):
            await asyncio.Event().wait()

        cog = self.server.help.cog
        with patch.object(cog, "_build_help_view", side_effect=stalled) as build:
            result = await request(self.server, HELP | dict(event_id="202", remaining_ms=40))
            self.assertEqual(result, dict(v=1, event_id="202", status="error", code="expired"))
            build.assert_awaited_once()
        self.assert_clean()
        self.assertEqual(await request(self.server, PROBE), DENIED)
        fresh = await request(self.server, HELP | dict(event_id="203", bot_prefix="?"))
        self.assertIn("?ping", str(fresh["components"]))
        self.assert_clean()

    async def test_wrong_owner_or_source_fails_without_a_second_route(self):
        await request(self.server, HELP)
        family = self.server.help
        _, old, _ = await family.respond(HELP)
        for fields in (dict(actor_id="99"), dict(source="prefix")):
            with self.subTest(**fields), patch.object(family.cog, "_build_help_view",
                                                       return_value=old) as build:
                result = await request(self.server, HELP | fields)
                self.assertEqual(result, dict(v=1, event_id="201", status="error", code="internal"))
                build.assert_awaited_once()
                self.assert_clean()

    async def test_duplicate_or_mention_enabled_delivery_is_rejected(self):
        await request(self.server, HELP)
        from hybrid.python.help_service import _Capture
        import discord

        _, view, _ = await self.server.help.respond(HELP)
        capture = _Capture(HELP)
        await capture.defer(ephemeral=True, thinking=True)
        with self.assertRaises(RuntimeError):
            await capture.send(view=view, allowed_mentions=discord.AllowedMentions.all())
        await capture.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        with self.assertRaises(RuntimeError):
            await capture.send(view=view, allowed_mentions=discord.AllowedMentions.none())

    def test_invalid_result_is_a_bounded_error(self):
        for invalid in ("🔥" * 16384, object(), float("nan"), "\ud800"):
            encoded = helper.encode(dict(event_id="201", components=[invalid]))
            self.assertLessEqual(len(encoded), helper.MAX_BYTES)
            self.assertEqual(json.loads(encoded), dict(v=1, event_id="201", status="error", code="internal"))


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.package = self.root / "version"

    def session(self):
        # Um processo, cwd fora da árvore e nenhuma variável de ambiente herdada.
        commands = (PROBE, HELP, PROBE | {"event_id": "102"})
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-u", self.package / "hybrid/python/feedback.py", "--stdio"],
            input=b"".join(json.dumps(cmd).encode() + b"\n" for cmd in commands),
            cwd=self.root, env={}, capture_output=True, check=True, timeout=8,
        )
        self.assertFalse(proc.stderr)
        first, help_result, last = map(json.loads, proc.stdout.splitlines())
        self.assertEqual(first, DENIED)
        self.assertEqual(last, DENIED | {"event_id": "102"})
        return help_result

    def test_complete_bundle_uses_the_original_sources(self):
        bundle.build(ROOT, self.package)
        for name in bundle.FEEDBACK + bundle.UTILITY:
            self.assertEqual((ROOT / name).read_bytes(), (self.package / name).read_bytes())
        self.assertEqual(self.session()["action"], "help_card")
        with self.assertRaises(FileExistsError):
            bundle.build(ROOT, self.package)
        self.assertFalse(any(self.package.rglob("*.pyc")))

    def test_feedback_only_works_without_manifest_or_utility_files(self):
        bundle.build(ROOT, self.package, utility=False)
        (self.package / "modules.json").unlink()
        (self.package / "cogs/__init__.py").unlink()
        self.assertFalse((self.package / "cogs/utility.py").exists())
        self.assertEqual(self.session(), UNAVAILABLE)

    def test_failed_utility_import_cannot_disable_the_feedback_probe(self):
        bundle.build(ROOT, self.package)
        (self.package / "shared/help_catalog.json").unlink()
        self.assertEqual(self.session(), UNAVAILABLE)

    def test_manifest_is_a_declaration_not_an_import_instruction(self):
        manifest = self.root / "modules.json"
        with patch.object(helper, "ROOT", self.root):
            for data in (
                '{"modules":{"feedback":[]}}',
                '{"modules":{"feedback":[],"utility":[],"utility":[]}}',
                '{"modules":{"feedback":[],"utility":["missing"]}}',
                '{"modules":{"feedback":[],"utility":[]},"call":"help.open"}',
                '{"modules":{"feedback":[],"utility":[],"../import":[]}}',
                '{"modules":{"feedback":[],"utility":[]}}' + " " * 65536,
            ):
                manifest.write_text(data)
                self.assertFalse(helper.utility_enabled())
            manifest.write_text('{"modules":{"feedback":[],"utility":[]}}')
            self.assertTrue(helper.utility_enabled())


if __name__ == "__main__":
    unittest.main()
