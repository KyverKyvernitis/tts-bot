"""Diferencial dos 55 pares posteriores ao Unicode do bot (Python 3.11–3.13)."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import unicodedata
from unittest import TestCase

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3]))
from cogs.tts.aliases import matches_prefixed_command
from cogs.tts.prefix import match_prefix_control_command, validate_prefix_values

check = TestCase()
TRACE = [json.loads(row) for row in (HERE / "clear.ndjson").read_bytes().splitlines()]
PAIRS = [(0x1C89, 0x1C8A), (0xA7CB, 0x264), (0xA7CC, 0xA7CD), (0xA7CE, 0xA7CF),
         (0xA7D2, 0xA7D3), (0xA7D4, 0xA7D5), (0xA7DA, 0xA7DB), (0xA7DC, 0x19B)]
PAIRS.extend((upper, upper + 32) for upper in range(0x10D50, 0x10D66))
PAIRS.extend((upper, upper + 27) for upper in range(0x16EA0, 0x16EB9))


def replay(binary, events):
    data = "".join(json.dumps(event) + "\n" for event in events)
    out = subprocess.check_output([binary, "--replay"], input=data, encoding="utf8", env={}, timeout=30)
    replies = [json.loads(row) for row in out.splitlines()]
    check.assertEqual(len(replies), len(events))
    return replies


def finish_queue(binary, events):
    # Até o clear recusado, depois terminar A, B e C sem outro comando.
    drain = []
    for offset in range(0, len(events), 15):
        batch = events[offset:offset+11]
        guild = batch[0]["guild_id"]
        batch.append(dict(guild_id=guild, op="finish", token=1))
        for token in (2, 3):
            if token == 3:
                batch.extend([dict(guild_id=guild, op="reserve"),
                              dict(guild_id=guild, op="prepared", token=3)])
            play = dict(TRACE[4]["play"], tts_request_id=f"f{token}", command_id=f"c{token}")
            batch.extend([dict(guild_id=guild, op="first_frame", token=token, play=play),
                          dict(guild_id=guild, op="finish", token=token)])
        drain.extend(batch)
    replies = replay(binary, drain)
    for i in range(0, len(replies), 18):
        batch = replies[i:i+18]
        check.assertEqual(batch[10]["error"], "unsupported")
        check.assertTrue(all(row["ok"] for row in batch[11:]), batch[11:])
        check.assertEqual([batch[n]["state"]["playing"] for n in (6, 11, 12, 13, 16, 17)],
                          [1, None, 2, None, 3, None])
        check.assertEqual(batch[-1]["state"]["discarded"], [])
        check.assertEqual(batch[-1]["state"]["generation"], batch[6]["state"]["generation"])


def run(binary):
    check.assertEqual(len(PAIRS), 55)
    events, cases = [], []
    for upper, lower in PAIRS:
        for prefix, other in ((chr(upper), chr(lower)), (chr(lower), chr(upper))):
            check.assertNotEqual(prefix.lower(), other.lower(), unicodedata.unidata_version)
            valid, reason = validate_prefix_values(bot_prefix=prefix, atts_prefix="%", teto_prefix="'",
                                                   edge_prefix=",", gtts_prefix=".")
            check.assertTrue(valid, reason)
            guild = str(len(cases) + 1)
            batch = deepcopy(TRACE[:7])
            batch[0]["records"][0].update(guild_id=guild, bot_prefix=prefix)
            expected = []
            for form in (other, prefix):
                for name, full in (("help", False), ("ping", False), ("ping", True), ("clear", False)):
                    raw = form + name.upper()
                    if name == "clear":
                        match = getattr(match_prefix_control_command(raw, prefix), "kind", None) == name
                    else:
                        match = matches_prefixed_command(raw, prefix, kind=name)
                    check.assertEqual(bool(match), form == prefix, (prefix, raw))
                    event = deepcopy(TRACE[17])
                    command = event["command"]
                    command.update(utility=True, event_id=str(1000 + len(events) + len(batch)))
                    command["input"]["content"] = raw
                    if full:
                        command["ping"] = dict(ack_elapsed_us=500)
                    expected.append((raw, name if match else None))
                    batch.append(event)
            for event in batch:
                event["guild_id"] = guild
            events.extend(batch)
            cases.append((prefix, expected))
    replies = replay(binary, events)
    for i, (prefix, expected) in enumerate(cases):
        batch = replies[15*i:15*i+15]
        check.assertTrue(all(r["ok"] for r in batch[:7]), batch[:7])
        before = batch[6]["state"]
        check.assertEqual((before["playing"], before["reserved"]), (1, 2))
        for (raw, route), reply in zip(expected, batch[7:], strict=True):
            check.assertEqual(reply.get("result", {}).get("route"), route, (prefix, raw, reply))
            if route == "clear":
                check.assertEqual(reply["state"]["discarded"], [2, 3])
                check.assertEqual(reply["state"]["generation"], 1)
            else:
                check.assertEqual(reply["state"], before, (prefix, raw))
                if not route:
                    check.assertEqual(reply["error"], "unsupported")
    finish_queue(binary, events)
    print(f"UCD {unicodedata.unidata_version} · {len(cases)} sentidos × 4 rotas × 2 formas e A/B/C em ordem")


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(strict=True))
