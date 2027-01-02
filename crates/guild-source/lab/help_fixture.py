"""Auxiliar de teste de Atlas. Captura o listener e a view originais sem Discord."""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import feedback_base as base
from utility.commands.help import HelpCommandMixin
from utility.help_center import HelpCenterView, send_help_layout


class Capture(HelpCommandMixin):
    def __init__(self, event):
        self.event = event
        self.components = None

    async def _get_prefix_data(self, guild):
        return {"bot_prefix": self.event["bot_prefix"]}

    async def _send_help_response(self, *, guild, owner, subject, ephemeral=False, **kwargs):
        assert ephemeral == (self.event["source"] == "slash")
        assert subject == self.event["subject"]
        card = HelpCenterView(owner=owner, prefixes=await self._get_prefix_data(guild),
                              root_ids={}, source=self.event["source"], subject=subject,
                              hidden_categories=frozenset({"music"}))

        async def record(*, view, allowed_mentions):
            assert not allowed_mentions.to_dict()["parse"] and self.components is None
            self.components = view.to_components()
        await send_help_layout(record, card)

    async def render(self):
        request = self.event
        actor = SimpleNamespace(id=int(request["actor_id"]), bot=False)
        context = dict(guild=SimpleNamespace(id=int(request["guild_id"])),
                       channel=SimpleNamespace(id=int(request["channel_id"])))
        subject = request["subject"]
        if request["source"] == "prefix":
            text = request["bot_prefix"] + "help" + (" " + subject if subject else "")
            await self.on_message(SimpleNamespace(**context, author=actor, content=text))
        else:
            interaction = SimpleNamespace(**context, user=actor)
            await HelpCommandMixin.help_command.callback(self, interaction, subject)
        return dict(v=1, status="ok", action="help_card", event_id=request["event_id"],
                    actor_id=request["actor_id"], source=request["source"],
                    ephemeral=request["source"] == "slash", components=self.components)


async def main():
    server = base.Server(await base.FeedbackService.create(), None)
    while line := await asyncio.to_thread(sys.stdin.buffer.readline, base.MAX_BYTES + 1):
        if len(line) > base.MAX_BYTES or not line.endswith(b"\n"):
            return
        event = json.loads(line, object_pairs_hook=base.unique)
        if event["op"] == "help.open":
            result = await Capture(event).render()
        else:
            reader = asyncio.StreamReader()
            reader.feed_data(line)
            reader.feed_eof()
            result = await server.receive(reader)
        print(json.dumps(result, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    assert sys.argv[1:] == ["--stdio"]
    asyncio.run(main())
