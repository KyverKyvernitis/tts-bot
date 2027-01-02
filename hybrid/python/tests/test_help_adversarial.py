"""Contraprovas da operação help.open na fronteira de ambos os transportes."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "crates/bot/tests/legacy"))
from help_support import Lab, LIMIT, confirmation, feedback, help_request, line, stop

MARKER = "DADO_PRIVADO_59"


class HelpBoundary(unittest.TestCase):
    def test_invalid_help_arguments_keep_only_the_validated_event_id(self):
        for stdio in (True, False):
            with self.subTest(stdio=stdio), Lab(ROOT, stdio=stdio) as lab:
                for source in ("prefix", "slash"):
                    for fields in ({"subject": "Ω" * 101}, {"subject": "ab\ncd"},
                                   {"bot_prefix": "?" * 33}):
                        req = help_request(source=source, **fields)
                        self.assertEqual(lab.ask(req), dict(
                            v=1, status="error", code="invalid_request", event_id="201"))
                        self.assertIsNone(lab.ask(dict(req, actor_id="0"))["event_id"])
                        self.assertIsNone(lab.ask(dict(req, event_id="0201"))["event_id"])
                    self.assertEqual(lab.ask(help_request(202, source))["action"], "help_card")
                self.assertEqual(lab.ask(feedback(203)), confirmation(203))

    def test_disabled_module_does_not_fall_back_to_another_operation(self):
        for stdio in (True, False):
            with self.subTest(stdio=stdio), Lab(ROOT, utility=False, stdio=stdio) as lab:
                self.assertEqual(lab.ask(feedback(101)), confirmation(101))
                self.assertEqual(lab.ask(help_request(201)), dict(
                    v=1, status="error", event_id="201", code="module_unavailable"))
                self.assertEqual(lab.ask(feedback(102)), confirmation(102))

    def test_only_a_typed_request_can_open_a_card(self):
        for stdio in (True, False):
            with self.subTest(stdio=stdio), Lab(ROOT, stdio=stdio) as lab:
                def reject(raw):
                    result = lab.ask(raw)
                    self.assertIn(result.get("event_id"), (None, "201"))
                    self.assertEqual(result, dict(v=1, status="error", code="invalid_request",
                                                  event_id=result["event_id"]))

                for field, values in {
                    "v": [True, 1.0, 2], "op": ["help.__class__", "utility.help", "eval", "ping"],
                    "source": ["Prefix", "message", False], "subject": [1, ["join"], {}, "x" * 101, "a\nb"],
                    "actor_id": [12, "012", "12:1:close", "18446744073709551616"],
                    "channel_id": ["0", "+11"], "guild_id": ["１", False],
                    "bot_prefix": ["", " " , "x y", "a\x00", "a" * 33], "remaining_ms": [True, -1, 3001],
                    "action": ["resolve_confirmation"], "components": [[]], "allowed_mentions": [{"parse":["everyone"]}],
                    "can_manage": [True], "administrator": [True], "ephemeral": [False],
                    "function": ["__import__"], "token": [MARKER], "code": [MARKER],
                }.items():
                    for value in values:
                        with self.subTest(field=field, value=value):
                            reject(help_request(**{field: value}))
                for field in help_request():
                    missing = help_request()
                    del missing[field]
                    reject(missing)
                reject(line(help_request()).replace(b'{', b'{"actor_id":"99",', 1))
                reject([*help_request().values()])
                reject(b'{"op":"help.open","subject":"\\ud800"}\n')
                self.assertEqual(lab.ask(help_request(remaining_ms=0)), dict(
                    v=1, event_id="201", status="error", code="expired"))
                self.assertEqual(lab.ask(feedback(301)), confirmation(301))
                self.assertNotIn(MARKER.encode(), lab.stderr())

    def test_unicode_limits_subject_is_text_and_state_does_not_escape_the_process(self):
        pairs = []
        for stdio in (True, False):
            with self.subTest(stdio=stdio), Lab(ROOT, stdio=stdio) as lab:
                path = lab.root / "injected"
                code = "__import__('pathlib').Path('injected').touch()"
                bad = help_request(201, "prefix", code, bot_prefix="🔥" * 32)
                card = lab.ask(bad)
                self.assertEqual((card["action"], card["ephemeral"]), ("help_card", False))
                self.assertIn(code, json.dumps(card["components"], ensure_ascii=False))
                self.assertFalse(path.exists())
                private = help_request(202, "slash", "🐾" * 100, actor_id="18446744073709551615")
                exact = line(private)[:-1].ljust(LIMIT - 1) + b"\n"
                next_card = lab.ask(exact)
                self.assertTrue(next_card["ephemeral"])
                self.assertNotIn(code, str(next_card))
                pairs.append((card, next_card))
                self.assertEqual(lab.ask(feedback(303)), confirmation(303))
        self.assertEqual(*pairs)

    def test_guild_prefix_and_owner_are_scoped_to_each_request_after_restart(self):
        with Lab(ROOT, trace=True) as lab:
            rows = [help_request(i, "prefix", None, guild_id=str(1 + i % 2),
                                 actor_id=str(i + 900), bot_prefix=f"Ω{i}☃") for i in range(210, 234)]
            with ThreadPoolExecutor(max_workers=4) as pool:
                for req, card in zip(rows, pool.map(lab.ask, rows), strict=True):
                    self.assertEqual((card["actor_id"], card["event_id"]), (req["actor_id"], req["event_id"]))
                    self.assertIn(req["bot_prefix"] + "help join", str(card["components"]))
                    self.assertIn(f'help:v1:prefix:{req["actor_id"]}:0:area', str(card["components"]))
            self.assertEqual(lab.snapshot()["calls"], len(rows))
            old = lab.helper.pid
            stop(lab.helper)
            lab.start_helper()
            self.assertNotEqual(lab.helper.pid, old)
            self.assertEqual(lab.snapshot()["calls"], 0)
            self.assertEqual(lab.ask(feedback(301)), confirmation(301))
            fresh = lab.ask(help_request(302, "prefix", None))
            self.assertIn("_help join", str(fresh))
            self.assertNotIn("Ω", str(fresh))


if __name__ == "__main__":
    unittest.main()
