"""Na raiz, com discord.py 2.7.1 e o binário de cargo build --locked -p bot:

python -B -m unittest discover -s tests -p test_ping_command.py
python -I -B crates/bot/tests/ping/differential.py target/debug/bot --matrix
"""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import product
import json
import math
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

import discord
from discord.http import handle_message_parameters

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
with patch.dict(sys.modules, psutil=None):  # Não consultar o processo do laboratório.
    from utility.commands import ping

check = TestCase()
check.maxDiff = None
NOW = 100_000_000
ACK = 444_000
AVATAR = "https://cdn.discordapp.com/avatars/10/0123456789abcdef0123456789abcdef.png?size=128"
NORMAL = dict(
    websocket_ms=120, event_loop_ms=1, mongo_ok=True, ready=True, closed=False,
    started_at_ms=NOW + ACK // 1000 - 90_061_000, rss_bytes=123 * 2**20 + 2**18,
    cpu_percent=8.25, guild_count=7, shard_count=3, shard_id=1, avatar_url=AVATAR,
    voice_clients=["connected", "disconnected", "missing", "error", "connected"],
)


def voice(state):
    def connected():
        if state == "error":
            raise RuntimeError
        return state == "connected"
    return NS() if state == "missing" else NS(is_connected=connected)


class Reference(ping.PingCommandMixin):
    def __init__(self, prefix, metrics):
        self.prefix = prefix
        m = metrics
        latency = m.get("websocket_ms")
        health = {k: m[k] for k in ("mongo_ok", "healthy") if k in m}
        if "event_loop_ms" in m:
            health["event_loop_last_lag_ms"] = m["event_loop_ms"]
        self.bot = NS(
            latency=None if latency is None else latency / 1000,
            health_state=health, _event_loop_last_lag_ms=m.get("fallback_event_loop_ms"),
            settings_db=object() if m.get("settings_db") else None,
            failed_extensions={"ext": {"critical": m.get("critical_failed", False)}},
            user=NS(display_avatar=NS(url=m.get("avatar_url"))),
            guilds=range(m.get("guild_count", 0)), shard_count=m.get("shard_count"),
            voice_clients=[voice(v) for v in m.get("voice_clients", [])],
        )
        if m.get("started_at_ms") is not None:
            self.bot.started_at = datetime.fromtimestamp(m["started_at_ms"] / 1000, timezone.utc)
        if m.get("ready") is not None:
            self.bot.is_ready = lambda: m["ready"]
        if m.get("closed") is not None:
            self.bot.is_closed = lambda: m["closed"]

    async def _get_prefix_data(self, guild):
        return {"bot_prefix": self.prefix}


async def python_actions(prefix, text, elapsed, metrics, failure):
    """Só a fronteira do Discord é local. O comando, os helpers e as views são reais."""
    actions = []
    stage = {"send": "ack", "defer": "ack", "edit": "edit", "edit_original": "edit", "followup": "followup"}

    async def capture(kind, *args, **kwargs):
        failed = failure == stage[kind] or (failure == "followup" and stage[kind] == "edit")
        if kind != "defer":
            # Webhook.send omite content=None e transfere ephemeral para os flags.
            if kind == "followup":
                check.assertEqual(args, (None,))
                kwargs["flags"] = discord.MessageFlags(ephemeral=kwargs["ephemeral"])
            ephemeral = kwargs.pop("ephemeral", None)
            with handle_message_parameters(**kwargs) as params:
                kwargs = params.payload
                # O replay omite unicamente o valor padrão de tts do serializador.
                check.assertIs(kwargs.pop("tts"), False)
            if ephemeral is not None:
                kwargs["ephemeral"] = ephemeral
        actions.append(dict(kind=kind, ok=not failed, **kwargs))
        if failed:
            raise RuntimeError("falha simulada")
        return NS(edit=partial(capture, "edit"))

    process = None
    if "rss_bytes" in metrics or "cpu_percent" in metrics:
        process = NS(memory_info=lambda: NS(rss=metrics.get("rss_bytes")),
                     cpu_percent=lambda interval: metrics.get("cpu_percent"))
    now = datetime.fromtimestamp(NOW / 1000, timezone.utc) + timedelta(microseconds=elapsed)
    # Relógio monotônico com origem zero, independente da data usada no uptime.
    clock = NS(perf_counter=iter((0.0, elapsed / 1_000_000)).__next__)
    ref = Reference(prefix, metrics)
    guild = NS(shard_id=metrics.get("shard_id"))
    with (patch.object(ping, "_PROCESS", process), patch.object(ping, "time", clock),
          patch.object(discord.utils, "utcnow", lambda: now), patch.object(ping.logger, "disabled", True)):
        if text is not None:
            message = NS(guild=guild, author=NS(bot=False), content=text, channel=NS(send=partial(capture, "send")))
            await ref.on_ping_message(message)
        else:
            interaction = NS(
                guild=guild, response=NS(is_done=lambda: bool(actions), defer=partial(capture, "defer")),
                edit_original_response=partial(capture, "edit_original"), followup=NS(send=partial(capture, "followup")),
            )
            await ref.ping.callback(ref, interaction)
    return actions


def samples():
    yield "normal", NORMAL, ACK
    yield "indisponíveis", {}, 0
    # Um microssegundo antes, no limite e um depois. A severidade usa o valor sem arredondar.
    for name, limits in (("websocket_ms", (180, 350, 700)), ("event_loop_ms", (80, 200, 750)),
                         ("response_ms", (700, 1300, 2500))):
        for limit in limits:
            for delta in (-1, 0, 1):
                us = limit * 1000 + delta
                m = {} if name == "response_ms" else {name: us / 1000}
                yield f"{name}={us}us", NORMAL | m, us if not m else ACK
    yield "empate triplo", NORMAL | dict(websocket_ms=700, event_loop_ms=750), 2_896_000
    yield "ping e loop", NORMAL | dict(websocket_ms=350, event_loop_ms=200), 843_000
    yield "arredondamento", NORMAL | dict(websocket_ms=120.5, event_loop_ms=1.5, cpu_percent=12.75), 444_500
    # Ping e Resposta passam por segundos em Python. O EventLoop lê ms diretamente.
    for us in (500_500, 501_500, 502_500, 2_000_500):
        yield f"meio ms em {us}us", NORMAL | dict(websocket_ms=us / 1000, event_loop_ms=us / 1000), us
    yield "negativos", NORMAL | dict(websocket_ms=-1, event_loop_ms=-2, cpu_percent=-3), ACK
    for name, changes in {
        "DB off": dict(mongo_ok=False, settings_db=True, healthy=True, ready=False),
        "DB nulo": dict(mongo_ok=None, settings_db=True),
        "DB n/a": dict(settings_db=True),
        "monitor": dict(settings_db=True, healthy=False),
        "saúde nula": dict(mongo_ok=True, healthy=None),
        "saúde recalculada": dict(mongo_ok=True, healthy=False, ready=True, closed=False),
        "extensão crítica": dict(mongo_ok=True, ready=True, closed=False, critical_failed=True),
        "fechado": dict(mongo_ok=True, ready=True, closed=True),
        "lag alternativo": dict(mongo_ok=True, fallback_event_loop_ms=220, shard_id=-1, shard_count=2),
        "lag nulo": dict(mongo_ok=True, fallback_event_loop_ms=220, event_loop_ms=None),
        "lag monitorado": dict(mongo_ok=True, fallback_event_loop_ms=750, event_loop_ms=1),
        "só RAM": dict(mongo_ok=True, rss_bytes=0, avatar_url="https://cdn.discordapp.com/embed/avatars/5.png"),
        "só CPU": dict(mongo_ok=True, cpu_percent=100.125, shard_count=1),
    }.items():
        yield name, changes, ACK
    for ms in (-1, 0, 999, 1_000, 60_000, 119_999, 120_000, 3_600_000, 86_400_000):
        yield f"ativo {ms}ms", NORMAL | dict(ready=False, started_at_ms=NOW + ACK // 1000 - ms), ACK


def half_milliseconds():
    for ms in range(3000):
        value = ms + 0.5
        yield None, dict(mongo_ok=True, websocket_ms=value, event_loop_ms=value), ms * 1000 + 500


def numeric_edges():
    for key, limits in (("websocket_ms", (180, 350, 700)), ("event_loop_ms", (80, 200, 750))):
        for t in limits:
            for value in (math.nextafter(t, 0), t, math.nextafter(t, math.inf)):
                yield None, {"mongo_ok": True, key: value}, ACK
    for key in ("websocket_ms", "event_loop_ms", "cpu_percent"):
        for value in (-0.0, 0.0, None):
            yield None, {"mongo_ok": True, key: value}, ACK
    for i in range(500):
        yield None, dict(mongo_ok=True, cpu_percent=(i + 0.5) / 10), ACK
    for rss in (0, 2**20 - 1, 2**20, 2**53, 2**53 + 1, 2**64 - 1):
        yield None, dict(mongo_ok=True, rss_bytes=rss), ACK


def health_voice_and_process():
    missing = object()
    states = (missing, False, True, None)
    checks = (missing, False, True)
    flags = (False, True)
    for db, present, ready, closed, critical, health, uptime in product(
        states, flags, checks, checks, flags, states, (missing, -1, 119_999, 120_000)
    ):
        m = dict(mongo_ok=db, settings_db=present, ready=ready, closed=closed,
                 critical_failed=critical, healthy=health)
        if uptime is not missing:
            m["started_at_ms"] = NOW + ACK // 1000 - uptime
        yield {k: v for k, v in m.items() if v is not missing}
    for i, clients in enumerate(product(("connected", "disconnected", "missing", "error"), repeat=4)):
        yield dict(mongo_ok=True, voice_clients=clients, shard_id=(-1, 0, 5, 2**63 - 1)[i % 4],
                   shard_count=i % 5 - 1, guild_count=i,
                   avatar_url=f"https://cdn.discordapp.com/embed/avatars/{i % 6}.png?size={2**(4 + i % 9)}")
    for i in range(1500):
        yield dict(mongo_ok=True, cpu_percent=(2 * i + 1) / 20, rss_bytes=(2 * i + 1) * 2**18,
                   websocket_ms=i + 0.5, event_loop_ms=i + 0.5)


async def main(binary, label="referência", rows=None, count=None):
    cases = []
    state = dict(revision=7, tts_revision=7, tts_enabled=True, voice_ready=True,
                 generation=None, playing=None, reserved=None, next=None, discarded=[])

    def add(label, event, result):
        outcome = dict(ok=True, result=result) if result is not None else dict(ok=False, error="unsupported")
        reply = dict(guild_id="1", state=state, **outcome)
        cases.append((label, dict(guild_id="1", **event), reply))

    def settings(op, prefix):
        record = dict(guild_id="1", type="guild", bot_prefix=prefix, dashboard_revision=7,
                      dashboard_changed_sections=["tts"], dashboard_section_revisions={"tts": 7},
                      tts_enabled=True, tts_last_disabled_revision=0)
        add(op, dict(op=op, records=[record]), {"new_receipts": 0} if op == "observe" else {})

    async def command(label, text, metrics=NORMAL, elapsed=ACK, failure=None, *, valid=True, compact=False):
        slash = text is None
        body = dict(kind="slash", name="ping") if slash else dict(kind="message", content=text)
        command = dict(bot_id="10", channel_id="11", actor_id="12", event_id=len(cases), utility=True,
                       now_ms=NOW, deadline_ms=NOW + 3000, input=body)
        result = dict(route="ping", revision=7, ephemeral=slash) if valid else None
        if not compact:
            command["ping"] = dict(ack_elapsed_us=elapsed, metrics=metrics)
            if failure:
                command["ping"]["failure"] = failure
            actions = await python_actions(prefix, text, elapsed, metrics, failure)
            if valid:
                count = 1 if failure == "ack" else 3 if slash and failure else 2
                check.assertEqual(len(actions), count, label)
                result["actions"] = actions
            else:
                check.assertEqual(actions, [], label)
        add(f"{label} {body['kind']}", dict(op="command", command=command), result)

    prefix = "!"
    settings("observe", prefix)
    if label == "referência":
        await command("antes", "!ping")
        prefix = "?"
        settings("refresh", prefix)
        for text in ("!ping", "?ping agora", "?pingando"):
            await command(text, text, valid=False)
        for text in ("  ?PING ", None):
            await command("compacto", text, compact=True)
            for name, metrics, elapsed in samples():
                await command(name, text, metrics, elapsed)
            for failure in ("ack", "edit", "followup") if text is None else ("ack", "edit"):
                await command(failure, text, failure=failure)
        check.assertEqual(len(cases), 131)
    elif label == "prefixos":
        for prefix in ("!", "P", "Ω", "ß", "ẞ", "?a:", "㊗️", "🏓", "Oś", "İ", "Ž", "ก", "ﬂ", "あ", "ς",
                       "Σ", "ΟΣ", "Α.Σ", "Ος", "Ασ", "ßΣ", "İΣ", "AA", "é", "ΣΑ", "ẖ", "π", "Π", "ΩΣΣ", "中-", "👍🏽"):
            settings("refresh", prefix)
            forms = dict.fromkeys((prefix, prefix.lower(), prefix.upper(), prefix.casefold(), prefix.swapcase()))
            for form in forms:
                for pattern in ("{}ping", "{}PING", " {}Ping  ", "{}ping extra", "{}pInG", "{}ping\x1c",
                                "{}ping\u200b", "{}ping\t", "{}ping!", "{}pıng", "{}pİng"):
                    text = pattern.format(form)
                    valid = ping.matches_prefixed_command(text, prefix, kind="ping")
                    await command(f"{prefix!r} {text!r}", text, valid=valid)
        check.assertEqual(len(cases), 1 + 31 + 814)
    else:
        for i, (text, metrics, elapsed) in enumerate(rows, 1):
            await command(f"{label} {i}", text, metrics, elapsed)
        check.assertEqual(len(cases), count + 1)  # observe e um comando por amostra

    data = "".join(json.dumps(event, allow_nan=False) + "\n" for _, event, _ in cases)
    proc = subprocess.run([binary, "--replay"], input=data, capture_output=True,
                          encoding="utf-8", env={}, timeout=30)
    lines = proc.stdout.splitlines()
    check.assertEqual(proc.returncode, 0, f"Eventos processados: {len(lines)}. {proc.stderr}")
    check.assertEqual(proc.stderr, "")
    check.assertTrue(proc.stdout.endswith("\n"), "Resposta NDJSON incompleta")
    check.assertEqual(len(lines), len(cases))

    # Comparação estrita inclusive de booleanos (True == 1 em Python).
    def canonical(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2)
    for line, (case, _, expected) in zip(lines, cases, strict=True):
        check.assertEqual(canonical(json.loads(line)), canonical(expected), case)
    print(f"OK · discord.py {discord.__version__} · {label} · {len(cases)} eventos · {binary}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--matrix", action="store_true", help="Incluir quatro varreduras em replays independentes")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    asyncio.run(main(binary))
    if args.matrix:
        # Cada processo guarda no máximo 4.096 recibos.
        asyncio.run(main(binary, "prefixos"))
        asyncio.run(main(binary, "meios ms", half_milliseconds(), 3000))
        asyncio.run(main(binary, "limites numéricos", numeric_edges(), 533))
        alternating = (("!ping" if i % 2 == 0 else None, m, ACK) for i, m in enumerate(health_voice_and_process()))
        asyncio.run(main(binary, "saúde, voz e processo", alternating, 4060))
