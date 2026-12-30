"""Exercita a cog original sem Gateway, MongoDB ou envio ao Discord.
Somente a interface de entrada, os dados e a resposta remota são de teste.
"""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cogs.feedback.cog import FeedbackCog
from cogs.feedback.views import ResolveConfirmationView


class Records:
    def __init__(self):
        self.doc = dict(protocol="42", status="open", starter_message_id=50,
                        author_id=12, guild_id=1, category="help")

    async def find(self, query):
        yield self.doc

    async def find_one(self, query):
        if query["protocol"] == self.doc["protocol"]:
            return self.doc


class Harness:
    def __init__(self):
        self.settings_db = SimpleNamespace(coll=None, db={"settings_feedbacks": Records()})
        self.views = {}
        self.cog = FeedbackCog(self)

    def add_view(self, view, *, message_id):
        assert message_id not in self.views and view.is_persistent()
        self.views[message_id] = view

    async def is_owner(self, user):
        return user.granted

    async def start(self):
        await self.cog._restore_persistent_views()
        await self.cog._restore_persistent_views()
        assert list(self.views) == [50]

    async def click(self, req):
        view = self.views[int(req["message_id"])]
        button = next(i for i in view.walk_children()
                      if getattr(i, "custom_id", "") == "feedback:resolve:" + req["protocol"])
        user = SimpleNamespace(id=int(req["actor_id"]), granted=req["can_manage"])
        response = Response()
        await button.callback(SimpleNamespace(user=user, response=response))
        assert response.view is not None
        if isinstance(response.view, ResolveConfirmationView):
            assert req["can_manage"] and response.view.actor_id == user.id
            body = json.dumps(response.view.to_components(), ensure_ascii=False)
            # Só a cópia B tem essa alteração no texto da view.
            assert ("[B]" in body) == (ROOT.name == "b")
            action = "resolve_confirmation"
        else:
            assert not req["can_manage"]
            action = "denied"
        return dict(v=1, event_id=req["event_id"], protocol=req["protocol"],
                    status="ok", ephemeral=True, action=action)


class Response:
    view = None

    def is_done(self):
        return self.view is not None

    async def send_message(self, *, view, ephemeral):
        assert self.view is None and ephemeral
        self.view = view


async def main():
    lab = Harness()
    await lab.start()
    if sys.argv[1] == "--stdio":
        for line in sys.stdin.buffer:
            print(json.dumps(await lab.click(json.loads(line))), flush=True)
    else:
        async def handle(reader, writer):
            try:
                reply = await lab.click(json.loads(await reader.readline()))
                writer.write(json.dumps(reply).encode() + b"\n")
                await writer.drain()
            finally:
                writer.close()
        async with await asyncio.start_unix_server(handle, path=sys.argv[2]) as server:
            await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
