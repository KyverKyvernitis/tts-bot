"""Referência de bancada. Só a coleta de dados, o transporte e o contexto são locais."""
import asyncio
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace as NS
from unittest import TestCase

import discord
from discord.http import handle_message_parameters

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from cogs.feedback.cog import FeedbackCog, ResolveConfirmationView
from cogs.feedback.views import FeedbackThreadView

# Mesmo transporte local da #51 para o listener e o callback de slash originais.
python_actions = runpy.run_path(str(Path(__file__).parent.parent / "ping/differential.py"))["python_actions"]
check = TestCase()
DOCS = [
    # A cog mostra o servidor de origem. A interação chega no servidor do fórum.
    dict(protocol=p, guild_id=1, forum_guild_id=g, thread_id=c, starter_message_id=m, status=s)
    for p, g, c, m, s in (("42", 1, 11, 50, "open"), ("43", 1, 11, 51, "resolved"),
                         ("44", 2, 21, 60, "in_review"), ("FDB-000045", 1, 11, 52, "open"))
]


class Member(discord.Member):
    def __init__(self, actor, role, guild=1):
        self._user = NS(id=int(actor))
        self.guild = NS(id=int(guild), owner_id=self.id if role == "guild_owner" else 0)
        self.role = role

    @property
    def guild_permissions(self):
        if self.role in ("bot_owner", "guild_owner", "member"):
            return discord.Permissions.none()
        return discord.Permissions(**{self.role: True})


class Reference:
    def __init__(self):
        self.views = {}
        self.reads = 0
        settings = NS(coll=NS(name="settings"), db={"settings_feedbacks": self})
        self.cog = FeedbackCog(NS(settings_db=settings, is_owner=self.is_owner, add_view=self.add_view))

    async def is_owner(self, user):
        return user.role == "bot_owner"

    def add_view(self, view, *, message_id):
        check.assertTrue(view.is_persistent())
        check.assertIsInstance(view, FeedbackThreadView)
        check.assertNotIn(message_id, self.views)
        self.views[message_id] = view

    async def find(self, query):
        for doc in DOCS:
            if doc["status"] in query["status"]["$in"] and doc["starter_message_id"] > query["starter_message_id"]["$gt"]:
                yield doc.copy()

    async def find_one(self, query):
        self.reads += 1
        return next((d.copy() for d in DOCS if d["protocol"] == query["protocol"]), None)

    async def restore(self):
        await self.cog._restore_persistent_views()
        await self.cog.on_ready()
        check.assertEqual(set(self.views), {50, 52, 60})

    async def prompt(self, req, user=None):
        sent = []

        async def send(*, view, ephemeral):
            check.assertIs(ephemeral, True)
            sent.append(view)

        user = user or Member(req["actor_id"], "manage_threads" if req["can_manage"] else "member", req["guild_id"])
        interaction = NS(user=user, response=NS(send_message=send, is_done=lambda: False))
        p = req["protocol"]
        view = self.views.get(int(req["message_id"]))
        if view is None:
            # A view antiga pode ter sido clicada após encerramento ou remoção.
            await self.cog.ask_resolve_confirmation(interaction, p)
        else:
            button, = [b for b in view.walk_children() if getattr(b, "custom_id", None) == f"feedback:resolve:{p}"]
            check.assertFalse(button.disabled)
            check.assertTrue(await button.interaction_check(interaction))
            check.assertTrue(await view.interaction_check(interaction))
            await button.callback(interaction)
        answer, = sent
        return answer


def components(view):
    with handle_message_parameters(view=view, flags=discord.MessageFlags(ephemeral=True)) as params:
        check.assertEqual(params.payload["flags"], 32832)
        check.assertIs(params.payload["tts"], False)
        return params.payload["components"]


def action(view):
    if isinstance(view, ResolveConfirmationView):
        return "resolve_confirmation"
    heading = view.to_components()[0]["components"][0]["content"].splitlines()[0]
    return {"# Sem permissão": "denied", "# Feedback indisponível": "unavailable"}[heading]


def reply(req, name):
    return dict(v=1, event_id=req["event_id"], status="ok", action=name, ephemeral=True, protocol=req["protocol"])


def line(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


async def serve():
    """Mesmo NDJSON externo e uma guilda fixa na comparação de custo, sem socket interno."""
    ref = Reference()
    await ref.restore()
    state = dict(revision=7, tts_revision=7, tts_enabled=True, voice_ready=True,
                 generation=None, playing=None, reserved=None, next=None, discarded=[])
    for raw in sys.stdin.buffer:
        req = json.loads(raw)
        if req["op"] == "feedback.resolve_prompt":
            result = reply(req, action(await ref.prompt(req)))
        else:
            payload = {"new_receipts": 0}
            if req["op"] == "observe":
                prefix = req["records"][0]["bot_prefix"]
            else:
                command = req["command"]
                data, ping = command["input"], command["ping"]
                actions = await python_actions(prefix, data.get("content"), ping["ack_elapsed_us"], ping["metrics"], None)
                payload = dict(route="ping", ephemeral=data["kind"] == "slash", revision=7, actions=actions)
            result = dict(guild_id=req["guild_id"], ok=True, state=state, result=payload)
        sys.stdout.buffer.write(line(result))
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    asyncio.run(serve())
