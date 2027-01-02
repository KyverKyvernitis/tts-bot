"""Regressões do inventário. As provas com registro real exigem a cópia de c8a18255."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[1] / "inventory"
sys.path.insert(0, str(HERE))
from collect import REFERENCE, stage
from generate import render
from surface import owner, surfaces

REF = os.getenv("OSAKA_TEST_PYTHON_REFERENCE")


class OfflineInventoryTests(unittest.TestCase):
    def test_auxiliary_domains_never_become_cogs(self):
        self.assertEqual(owner("cogs/terminal_fun/sincronizacao/estado.py"), "cogs.terminal_cmd")
        self.assertEqual(owner("utility/commands/help.py"), "cogs.utility")
        self.assertEqual(owner("cogs/tts/interface/application_emojis.py"), "cogs.tts.cog")
        self.assertEqual(owner("cogs/tts/toggle.py"), "cogs.tts.toggle")
        for path in ("cogs/__init__.py", "cogs/musica/testes/test_fluxo.py",
                     "cogs/musica/runtime_telefone/agente/servidor.py"):
            self.assertIsNone(owner(path))

    def test_untrusted_sources_are_rejected_before_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "bot.py").write_text('raise AssertionError("executado")')
            with self.assertRaisesRegex(ValueError, "fontes divergente"):
                stage(root, root / "copy")
            (root / "config.py").symlink_to("bot.py")
            with self.assertRaisesRegex(ValueError, "inválido"):
                stage(root, root / "links")

    def test_evidence_includes_dynamic_ids_without_running_callbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "cogs").mkdir()
            (folder / "cogs/panel.py").write_text(
                'raise AssertionError("executado")\n'
                'class Picker(discord.ui.Select[str]): pass\n'
                'class Derived(Picker): pass\n'
                'bot.get_cog(name)\nbot.get_cog("Utility")\n'
                'ui.Button(custom_id=f"open:{actor}")\nbot.add_view(card)\n'
                '@tasks.loop(hours=1)\nasync def work(): asyncio.create_task(refresh())\n')
            evidence = surfaces(folder, ["cogs/panel.py"], ["cogs.panel"])["cogs.panel"]
            self.assertEqual(evidence["lookups"], ["Utility"])
            self.assertIn("Derived (Select, L3)", evidence["ui"]["cogs/panel.py"])
            self.assertIn("open:{actor}", evidence["ids"]["cogs/panel.py"][0])
            self.assertEqual(evidence["views"], ["cogs/panel.py:7"])
            self.assertEqual(evidence["loops"], ["cogs/panel.py:8"])
            self.assertEqual(evidence["tasks"]["cogs/panel.py"], ["refresh (L9)"])


@unittest.skipUnless(REF, "defina OSAKA_TEST_PYTHON_REFERENCE para usar a cópia de c8a18255")
class OriginalRegistrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = subprocess.run([sys.executable, "-I", "-B", HERE / "generate.py",
                                 "--reference", REF, "--json"], env={}, stdout=subprocess.PIPE,
                                check=True, timeout=60)
        cls.report = json.loads(result.stdout)
        cls.rows = cls.report["extensions"]

    def test_frozen_report_matches_registered_extensions(self):
        self.assertEqual(self.report["reference"], REFERENCE)
        self.assertEqual(render(self.report).encode(), (HERE / "INVENTARIO.md").read_bytes())
        self.assertEqual(len(self.rows), 20)
        self.assertEqual(len({row["name"] for row in self.rows.values()}), 20)
        self.assertNotIn("cogs.terminal_fun", self.rows)
        self.assertNotIn("cogs.tts", self.rows)
        self.assertIn("cogs.tts.toggle", self.rows)
        for name in ("birthday", "welcome"):
            self.assertTrue(self.rows[f"cogs.{name}"]["origin"].startswith(f"cogs/{name}/cog.py:"))

    def test_qualified_names_aliases_and_scopes(self):
        rows = self.rows.values()
        self.assertEqual(sum(len(row["listeners"]) for row in rows), 42)
        prefix = [cmd for row in rows for cmd in row["prefix"].values()]
        self.assertEqual((len(prefix), sum(len(cmd["aliases"]) for cmd in prefix)), (65, 73))
        groups = {name for row in rows for name in row["groups"]}
        self.assertEqual(groups, {"chatbot", "chatbotadmin", "tts", "tts server", "tts voices"})
        slash = {cmd["name"]: cmd["guild"] for row in rows for cmd in row["slash"]}
        self.assertEqual(len(slash), 17)
        self.assertIn("tts server menu", slash)
        self.assertFalse(groups.intersection(slash))
        self.assertEqual([name for name, guild in slash.items() if guild], ["ttsendpoint"])

    def test_controls_and_mixin_listeners(self):
        controls = self.report["controls"]
        self.assertEqual((len(controls), sum(map(len, controls.values()))), (17, 44))
        self.assertIn("painel", controls["panel_user"])
        self.assertIn("sp", controls["panel_server"])
        utility = self.rows["cogs.utility"]
        self.assertTrue(utility["prefix"]["workers"]["hidden"])
        for cmd in ("ping", "help"):
            self.assertNotIn(cmd, utility["prefix"])
            self.assertIn(cmd, controls)
            self.assertTrue(any(f"utility/commands/{cmd}.py" in cb for cb in utility["listeners"]))
        self.assertEqual(self.rows["cogs.forms"]["triggers"], ["c", "form", "formulario", "formulário"])

    def test_roles_welcome_and_restoration(self):
        roles = self.rows["cogs.self_roles"]
        self.assertIn("cargos", roles["prefix"])
        self.assertTrue(roles["views"])
        self.assertIn("syncroles", self.rows["cogs.terminal_cmd"]["subcommands"])
        self.assertIn("SelfRoles", self.rows["cogs.terminal_cmd"]["lookups"])
        self.assertIn("bv", self.rows["cogs.welcome"]["prefix"]["welcome"]["aliases"])
        ids = self.rows["cogs.feedback"]["ids"]["cogs/feedback/views.py"]
        self.assertTrue(any("feedback:resolve:" in item for item in ids))
        self.assertTrue(any("feedback:confirm_resolve:" in item for item in ids))


if __name__ == "__main__":
    unittest.main()
