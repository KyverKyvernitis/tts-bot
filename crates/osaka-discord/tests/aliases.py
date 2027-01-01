"""#56. Na raiz, execute python3 -B crates/osaka-discord/tests/aliases.py CAMINHO_DO_BOT."""
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from cogs.tts.aliases import matches_prefixed_command
from cogs.tts.prefix import validate_prefix_values


def samples(prefix):
    # lower, upper e casefold produzem entradas distintas. A referência decide
    # quais são comandos, inclusive quando o prefixo muda de comprimento.
    for form in dict.fromkeys((prefix, prefix.lower(), prefix.upper(), prefix.casefold(), prefix.swapcase())):
        for tail in ("ping", "PiNG", "pıng", "pİng", "pingx", "ping extra", "ping\u200b",
                     "help", "HELP Música", "help\tassunto", "helpX", "ping\u00a0"):
            yield form + tail
    for code in range(0x1C, 0x20):
        sep = chr(code)
        yield sep + prefix + "ping" + sep
        yield prefix + "pi" + sep + "ng"
        yield sep + prefix + "help assunto" + sep


def compare(binary, full):
    events, cases = [], []
    for guild, prefix in enumerate(("ΟΣ", "Οσ", "Ος", "Σ", "ΣΣ", "Α.Σ", "İΣ", "ΟΣ\u0301", "İ",
                                    "ß", "ẞ", "é", "e\u0301", "🏓", "!", "ping", "hel"), 1):
        valid, reason = validate_prefix_values(bot_prefix=prefix, atts_prefix="%", teto_prefix="'",
                                               edge_prefix=",", gtts_prefix=".")
        assert valid, reason
        events.append(dict(guild_id=guild, op="observe", records=[
            dict(guild_id=guild, dashboard_revision=7, bot_prefix=prefix)]))
        cases.append(None)
        for content in samples(prefix):
            # Mesma função chamada pelos listeners de ping e ajuda no Python.
            kinds = ("ping",) if full else ("ping", "help")
            route = next((k for k in kinds if matches_prefixed_command(content, prefix, kind=k)), None)
            command = dict(bot_id=10, actor_id=11, channel_id=12, event_id=len(events), utility=True,
                           now_ms=1, deadline_ms=10, input=dict(kind="message", content=content))
            if full:
                command["ping"] = dict(ack_elapsed_us=500)
            events.append(dict(guild_id=guild, op="command", command=command))
            cases.append((prefix, content, route))

    lines = "".join(json.dumps(event) + "\n" for event in events)
    out = subprocess.run([binary, "--replay"], input=lines, capture_output=True,
                         encoding="utf-8", env={}, timeout=30, check=True)
    mismatches = []
    total = 0
    for case, line in zip(cases, out.stdout.splitlines(), strict=True):
        reply = json.loads(line)
        if case is None:
            assert reply["ok"], reply
            state = reply["state"]
            continue
        total += 1
        prefix, content, route = case
        assert reply["state"] == state, case
        result = reply.get("result", {})
        assert reply.get("error") == (None if reply["ok"] else "unsupported"), case
        assert reply["ok"] == ("route" in result), case
        if result.get("route") != route:
            mismatches.append((prefix, content, route, result.get("route")))
        if reply["ok"]:
            assert result["revision"] == 7 and result["ephemeral"] is False, case
            actions = [(a["kind"], a["ok"]) for a in result.get("actions", [])]
            assert actions == ([("send", True), ("edit", True)] if full else []), case
    print("completo" if full else "compacto", f"{len(mismatches)} divergências em {total}", mismatches[:3])
    return len(mismatches)


if __name__ == "__main__":
    executable = Path(sys.argv[1]).resolve(strict=True)
    sys.exit(int(sum(compare(executable, full) for full in (False, True)) != 0))
