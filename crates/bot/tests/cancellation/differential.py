"""Compare o efeito do clear no replay com o controle TTS original."""
import json
from pathlib import Path
import subprocess
import sys
from unittest import TestCase

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3]))
from cogs.tts.prefix import match_prefix_control_command, validate_prefix_values

check = TestCase()
TRACE = (HERE / "clear.ndjson").read_text(encoding="utf-8").splitlines()


def run(binary):
    total = 0
    for prefix in ("ΟΣ", "Ος", "Οσ", "Σ", "ΣΣ", "Α.Σ", "İΣ", "ΟΣ\u0301", "İ",
                   "ß", "ẞ", "é", "e\u0301", "🏓", "!", "_", "clear"):
        valid, reason = validate_prefix_values(bot_prefix=prefix, atts_prefix="%", teto_prefix="'",
                                               edge_prefix=",", gtts_prefix=".")
        check.assertTrue(valid, reason)
        events, cases = [], []
        forms = dict.fromkeys((prefix, prefix.lower(), prefix.upper(), prefix.casefold(), prefix.swapcase()))
        for form in forms:
            for pattern in ("{}clear", "{}CLEAR", "{}cLeAr", " {}clear ", "\x1c{}clear\x1f",
                            "{}clear x", "{}clear\u200b", "{}cl ear", "{}cleaR!", "{} clear"):
                content = pattern.format(form)
                reference = match_prefix_control_command(content, prefix)
                guild = str(len(cases) + 1)
                batch = [json.loads(row) for row in TRACE[:7] + [TRACE[17]]]
                for event in batch:
                    event["guild_id"] = guild
                batch[0]["records"][0].update(guild_id=guild, bot_prefix=prefix)
                batch[-1]["command"]["input"]["content"] = content
                events.extend(batch)
                cases.append((content, getattr(reference, "kind", None) == "clear"))
        data = "".join(json.dumps(event) + "\n" for event in events)
        result = subprocess.run([binary, "--replay"], input=data, encoding="utf-8", env={},
                                capture_output=True, timeout=30, check=True)
        replies = [json.loads(row) for row in result.stdout.splitlines()]
        check.assertEqual(len(replies), len(events))
        for i, (content, expected) in enumerate(cases):
            before, after = replies[8 * i + 6:8 * i + 8]
            check.assertEqual(before["state"]["reserved"], 2)
            check.assertEqual(after.get("result", {}).get("route") == "clear", expected, (prefix, content))
            if expected:
                check.assertEqual(after["state"]["discarded"], [2, 3])
                check.assertEqual(after["state"]["generation"], 1)
            else:
                check.assertEqual(after["state"], before["state"], (prefix, content))
            total += 1
    print("clear", total, "entradas sem divergência")


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(strict=True))
