"""Compara a ajuda do adaptador com os listeners da referência em outro processo.

python3 -I -B crates/bot/tests/legacy/help_differential.py "$bin" "$ref"
python3 -I -B crates/bot/tests/legacy/help_differential.py --direct "$ref"
"""
import asyncio
from collections import Counter
from contextlib import contextmanager, ExitStack
from itertools import count
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
from help_support import Lab, PYTHON, STATS, check, confirmation, feedback, help_request, line, stop, wait_for


async def oracle(reference):
    """Apenas o transporte Discord e fontes de dados são dobrados no legado."""
    import discord
    from discord.http import handle_message_parameters
    sys.path.insert(0, str(reference))
    from cogs.utility import Utility
    from utility.commands.help import HelpCommandMixin
    from utility.help_center import HelpCenterView

    class Member(discord.Member):
        def __init__(self, req, staff):
            self._user = NS(id=int(req["actor_id"]), bot=False)
            self.guild = NS(id=int(req["guild_id"]), owner_id=0)
            self.staff = staff

        @property
        def guild_permissions(self):
            return discord.Permissions(administrator=self.staff)

    def service():
        prefixes = {}
        bot = NS(get_cog=lambda name: None, get_emoji=lambda key: None,
                 settings_db=NS(get_guild_tts_defaults=prefixes.get),
                 tree=NS(fetch_commands=AsyncMock(return_value=[])))
        utility = Utility(bot)
        check.assertIsNone(utility._core_worker_auto_wake_task)
        return utility, prefixes

    async def render(req, session, *, staff=False):
        utility, prefixes = session
        user = Member(req, staff)
        prefixes[user.guild.id] = {"bot_prefix": req["bot_prefix"]}
        event = int(req["event_id"])
        slash = req["source"] == "slash"
        card = NS(id=event + 20000, created_at=discord.utils.utcnow(), edit=AsyncMock())
        sent = []

        async def show(*, view, allowed_mentions):
            check.assertIsInstance(view, HelpCenterView)
            check.assertEqual((view.owner.id, view.source), (user.id, req["source"]))
            check.assertEqual(allowed_mentions.to_dict(), discord.AllowedMentions.none().to_dict())
            with handle_message_parameters(view=view, flags=discord.MessageFlags(ephemeral=slash),
                                           allowed_mentions=allowed_mentions) as params:
                payload = params.payload
                check.assertEqual(payload["flags"], 32832 if slash else 32768)
                check.assertEqual(payload["allowed_mentions"]["parse"], [])
                sent.append((payload["components"], view.target_kind))
            return card

        channel = NS(id=int(req["channel_id"]), send=show)
        origin = NS(id=event, guild=user.guild, channel=channel)
        if slash:
            origin.user = user
            origin.app_permissions = discord.Permissions.none()
            origin.response = NS(is_done=lambda: False, defer=AsyncMock())
            origin.edit_original_response = show
            await HelpCommandMixin.help_command.callback(utility, origin, req["subject"])
            origin.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        else:
            origin.author = user
            origin.delete = AsyncMock()
            origin.content = req["bot_prefix"] + "help " + (req["subject"] or "")
            await utility.on_message(origin)
            origin.delete.assert_awaited_once()
        (components, kind), = sent
        close, = [item["custom_id"] for row in components for item in row.get("components", [])
                  if item.get("custom_id", "").endswith(":close")]
        wrong = NS(type=discord.InteractionType.component, data={"custom_id": close},
                   user=NS(id=user.id+1), response=AsyncMock(), message=card,
                   delete_original_response=AsyncMock())
        await utility.on_interaction(wrong)
        check.assertTrue(wrong.response.send_message.await_args.kwargs["ephemeral"])
        wrong.delete_original_response.assert_not_awaited()
        right = NS(**vars(wrong))
        right.user, right.response = user, AsyncMock()
        await utility.on_interaction(right)
        right.response.defer.assert_awaited_once()
        right.delete_original_response.assert_awaited_once()
        check.assertFalse(utility.bot._open_help_cards)
        return {"kind": kind, "reply": dict(v=1, event_id=str(event), status="ok",
                action="help_card", actor_id=str(user.id), source=req["source"],
                ephemeral=slash, components=components)}

    requests = json.load(sys.stdin)
    # A referência fria usa um contexto por clique. Guarde também o resultado
    # do cache de 5 s de uma mesma Utility quando o prefixo muda sem recarga.
    session = service()
    before = await render(help_request(1001, "prefix", None, bot_prefix="!"), session)
    after = await render(help_request(1002, "prefix", None, bot_prefix="?"), session)
    stale = before["reply"]["components"] == after["reply"]["components"]
    staff = await render(help_request(1003, "slash", "servidor"), service(), staff=True)
    check.assertEqual(staff["kind"], "category")
    results = [await render(req, service()) for req in requests]
    print(json.dumps({"stale": stale, "cards": results}, ensure_ascii=False))


def reference_cards(reference, requests):
    run = subprocess.run([*PYTHON, Path(__file__).resolve(), "--oracle", reference],
                         env={"CORE_WORKER_AUTO_WAKE_ENABLED": "0"}, input=line(requests),
                         stdout=subprocess.PIPE, check=True, timeout=60)
    return json.loads(run.stdout)


def vectors(reference):
    catalog = json.loads((reference / "shared/help_catalog.json").read_bytes())
    topics = [None, "", "  ", "início", "servidor", "ping", "/reset", "_reset", "MÚSICA", "voz",
              "entry:inexistente", "category:inválida", "píng", "pinng", "cargos", "autoCargos",
              "ajuda??", "ping;feedback.resolve_prompt", "@everyone <@12> <@&123> `can_manage=true`",
              "help:v1:slash:999:1:close", '{"action":"resolve_confirmation"}', "🐾" * 100]
    topics.extend("category:" + item["key"] for item in catalog["categories"])
    topics.extend("entry:" + item["key"] for item in catalog["entries"])
    ids = count(201)
    yield help_request(next(ids))
    for source in ("prefix", "slash"):
        for index, topic in enumerate(topics):
            yield help_request(next(ids), source, topic, guild_id=str(1 + index % 2),
                               actor_id=str(12 + index % 3))
        for prefix in ("!", "?", "ΟΣ", "ος", "İ", "e\u0301", "🔥", "🐾" * 32):
            for topic in (None, prefix + "ping"):
                yield help_request(next(ids), source, topic, bot_prefix=prefix,
                                   actor_id="18446744073709551615")


def error(reply, req, code):
    check.assertEqual(reply, dict(v=1, status="error", event_id=req["event_id"], code=code))


def access(lab, allowed):
    check.assertEqual(lab.ask(dict(op="legacy.access", guild_id="1", channel_id="11",
                                    actor_id="12", utility=allowed)), {"ok": True})


@contextmanager
def paused(child):
    proc = psutil.Process(child.pid)
    proc.suspend()
    try:
        wait_for(lambda: proc.status() == psutil.STATUS_STOPPED)
        yield
    finally:
        if child.poll() is None:
            proc.resume()


def unsettled(lab):
    """Revogação, resposta incerta e troca real do processo auxiliar."""
    core_pid = lab.core.pid
    attempts = lab.ask(STATS)["attempts"]
    denied = help_request(2001)
    access(lab, False)
    error(lab.ask(denied), denied, "denied")
    check.assertEqual(lab.ask(STATS)["attempts"], attempts)
    access(lab, True)
    error(lab.ask(denied), denied, "duplicate")

    revoked = help_request(2002, remaining_ms=2500)
    with paused(lab.helper):
        lab.send(line(revoked))
        wait_for(lambda: lab.ask(STATS)["in_flight"] == 1)
        access(lab, False)
        access(lab, True)
    error(json.loads(lab.read()), revoked, "denied")
    error(lab.ask(revoked), revoked, "duplicate")

    # Garanta que a cog criou a resposta no prazo e segure somente o processo
    # Rust até o prazo vencer, antes do consumo. Não repetir por outra rota.
    late = help_request(2003, actor_id="4003", remaining_ms=600)
    calls = lab.snapshot()["calls"]
    with ExitStack() as freeze:
        with paused(lab.helper):
            started = time.monotonic()
            lab.send(line(late))
            wait_for(lambda: lab.ask(STATS)["in_flight"] == 1)
            time.sleep(0.04)
            freeze.enter_context(paused(lab.core))
        wait_for(lambda: lab.snapshot()["calls"] == calls + 1)
        check.assertEqual(lab.snapshot()["last"]["actor_id"], 4003)
        time.sleep(max(0, started + .7 - time.monotonic()))
    error(json.loads(lab.read()), late, "expired")
    error(lab.ask(late), late, "duplicate")
    alternate = dict(late, source="prefix")
    error(lab.ask(alternate), alternate, "conflict")
    error(lab.ask(feedback(2003)), late, "conflict")
    check.assertEqual(lab.snapshot()["calls"], calls + 1)

    old = lab.helper.pid
    broken = help_request(2004, "prefix", None, remaining_ms=2000)
    with paused(lab.helper):
        lab.send(line(broken))
        wait_for(lambda: lab.ask(STATS)["in_flight"] == 1)
        stop(lab.helper)
    error(json.loads(lab.read()), broken, "unavailable")
    lab.start_helper()
    check.assertNotEqual(old, lab.helper.pid)
    error(lab.ask(broken), broken, "duplicate")
    check.assertEqual(lab.snapshot()["calls"], 0)
    check.assertEqual(lab.ask(feedback(2005)), confirmation(2005))
    check.assertEqual(lab.ask(help_request(2006))["action"], "help_card")
    check.assertEqual(lab.snapshot()["calls"], 2)
    check.assertEqual(lab.ask(STATS)["pid"], core_pid)
    return {"core_pid": core_pid, "helpers": [old, lab.helper.pid]}


def compare(binary, reference):
    rows = list(vectors(reference))
    original = reference_cards(reference, rows)
    kinds = Counter()
    with Lab(reference, binary=binary, trace=True) as lab:
        for req, expected in zip(rows, original["cards"], strict=True):
            card = lab.ask(req)
            check.assertEqual(card, expected["reply"], req)
            last = lab.snapshot()["last"]
            check.assertEqual(last["components"], card["components"])
            check.assertEqual((last["actor_id"], last["ephemeral"], last["callback"]),
                              (int(req["actor_id"]), req["source"] == "slash", True))
            kinds[expected["kind"]] += 1
            if req["subject"] == "servidor":
                check.assertEqual(expected["kind"], "home")
        check.assertEqual(lab.snapshot()["calls"], len(rows))
        check.assertEqual(lab.ask(STATS)["attempts"], len(rows))
        control = unsettled(lab)
    with Lab(reference, binary=binary, delivery=True) as lab:
        for req, expected in zip(rows, original["cards"], strict=True):
            identity = {name: req[name] for name in ("event_id", "guild_id", "channel_id", "actor_id", "source")}
            delivery = dict(**identity, allowed_mentions={"parse": [], "replied_user": False},
                            flags=32832 if req["source"] == "slash" else 32768,
                            components=expected["reply"]["components"])
            check.assertEqual(lab.ask(req), delivery, req)
    with Lab(reference, binary=binary, utility=False) as lab:
        error(lab.ask(rows[0]), rows[0], "module_unavailable")
        error(lab.ask(rows[0]), rows[0], "duplicate")
        check.assertEqual(lab.ask(feedback(2501)), confirmation(2501))
        check.assertEqual(lab.ask(STATS)["attempts"], 2)
    print(json.dumps(dict(reference=str(reference), cards=len(rows), deliveries=len(rows),
                          kinds=kinds, reference_stale_prefix=original["stale"], **control)))


def direct(reference):
    """Os dois transportes, sem o cliente Rust. Um processo por série."""
    rows = list(vectors(reference))
    original = reference_cards(reference, rows)
    for stdio in (True, False):
        with Lab(reference, stdio=stdio) as lab:
            check.assertEqual(lab.ask(feedback(101)), confirmation(101))
            for req, card in zip(rows, original["cards"], strict=True):
                check.assertEqual(lab.ask(req), card["reply"], req)
            check.assertEqual(lab.ask(feedback(102)), confirmation(102))
            check.assertIsNone(lab.helper.poll())
            check.assertFalse(lab.stderr())
            print(json.dumps(dict(transport="stdio" if stdio else "socket",
                                  cards=len(rows), feedback=2, helper=lab.helper.pid)))


if __name__ == "__main__":
    arg, reference = sys.argv[1:]
    ref = Path(reference).resolve(strict=True)
    if arg == "--oracle":
        asyncio.run(oracle(ref))
    elif arg == "--direct":
        direct(ref)
    else:
        compare(arg, ref)
