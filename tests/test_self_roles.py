from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from cogs.self_roles.cog import SelfRoles
from cogs.self_roles.editor import Confirm, Editor, PanelModal
from cogs.self_roles.panels import (
    PRESETS,
    PanelError,
    changes,
    editable_options,
    panels_from,
)
from cogs.self_roles.public import public_view
from cogs.self_roles.publish import prepare, publish, withdraw


class Settings:
    def __init__(self):
        self.guild_cache = {1: {}}

    def get_self_roles_config(self, gid):
        return deepcopy(self.guild_cache[gid].get("self_roles", {}))

    async def reload_guild_cache(self, gid):
        return self.guild_cache[gid]

    async def set_self_roles_config(self, gid, field, value):
        self.guild_cache[gid].setdefault("self_roles", {})[field] = deepcopy(value)


@pytest.fixture
def server():
    db = Settings()
    bot = NS(user=NS(id=4), settings_db=db, add_view=Mock())
    channels, roles, messages = {}, {}, {}
    guild = NS(
        id=1, me=NS(guild_permissions=NS(manage_roles=True), top_role=object()),
        get_channel=channels.get, get_role=roles.get, roles=[],
    )

    async def create_role(name, permissions, **kwargs):
        role = Mock(id=len(roles) + 70, managed=False, permissions=permissions, guild=guild, is_default=lambda: False)
        role.name = name
        role.__ge__ = Mock(return_value=False)
        roles[role.id] = role
        guild.roles.append(role)
        return role

    guild.create_role = AsyncMock(side_effect=create_role)
    bot.get_guild = lambda gid: guild

    def make_channel(channel_id):
        channel = Mock(spec=discord.TextChannel, id=channel_id, guild=guild)
        channel.permissions_for.return_value = discord.Permissions.all()
        channel.fetch_message = AsyncMock(side_effect=messages.get)

        async def send(**kwargs):
            assert set(kwargs) == {"view"}
            mid = 500 + len(messages)
            msg = NS(id=mid, channel=channel, author=bot.user, edit=AsyncMock(), delete=AsyncMock(), view=kwargs["view"])
            messages[mid] = msg
            return msg

        channel.send = AsyncMock(side_effect=send)
        return channel

    for cid in [10, 11]:
        channels[cid] = make_channel(cid)
    cog = SelfRoles(bot)
    return NS(bot=bot, cog=cog, guild=guild, channels=channels, db=db, roles=roles, messages=messages)


def test_defaults_and_multiple_toggle_do_not_clear_other_games():
    panels = panels_from(PRESETS)
    assert [len(p["options"]) for p in panels] == [3, 12, 2, 5, 2]
    games = panels[1]
    for rid, option in enumerate(games["options"], 20):
        option["role_id"] = str(rid)
    assert changes(games, ["21", "22"], {20, 21, 200}) == ({22}, {21})
    games["multiple"] = False
    assert changes(games, ["22"], {20, 21, 200}) == ({22}, {20, 21})
    assert changes(games, ["22"], {22}) == (set(), {22})
    for values in (["20", "21"], ["20", "20"], ["999"], []):
        with pytest.raises(PanelError):
            changes(games, values, set())


def test_edit_preserves_bindings_and_rejects_duplicates_and_oversize():
    options = editable_options("Roblox\nMinecraft | 876", [{"label": "Roblox", "role_id": "567"}])
    assert [o["role_id"] for o in options] == ["567", "876"]
    for values in ([], ["a"] * 2, [str(i) for i in range(26)], ["a" * 101]):
        with pytest.raises(PanelError):
            panels_from([{**PRESETS[0], "options": values}])
    with pytest.raises(PanelError):
        panels_from([{**PRESETS[0], "options": options}, {**PRESETS[1], "options": options}])


@pytest.mark.asyncio
async def test_publish_independent_channels_and_restore_with_draft(server):
    s = server
    state = s.cog.config(1)
    state["panels"][1]["channel_id"] = "11"
    role = await s.guild.create_role("Minecraft", discord.Permissions.none())
    chosen = prepare(s.cog, s.guild, state, None, 10)
    assert chosen[1]["options"][0]["role_id"] == str(role.id)
    assert len(s.roles) == 1 and not s.messages
    await publish(s.cog, s.guild, state, chosen, True)
    assert len(s.roles) == 24
    assert [m.channel.id for m in s.messages.values()] == [10, 11, 10, 10, 10]
    for msg in s.messages.values():
        menu, = msg.view.children
        assert isinstance(menu, discord.ui.Select)
        assert msg.view.is_persistent()
        assert all(not o.description and not o.default for o in menu.options)
    games = s.messages[501].view.children[0]
    assert games.max_values == 12
    assert s.messages[502].view.children[0].max_values == 1
    state["panels"][1]["title"] = "Novo rascunho"
    await s.cog.save(1, state)
    await SelfRoles(s.bot).cog_load()
    assert s.bot.add_view.call_count == 5
    restored = {call.kwargs["message_id"]: call.args[0].children[0] for call in s.bot.add_view.call_args_list}
    assert restored[501].custom_id == games.custom_id
    assert restored[501].placeholder == "🎮 Jogos"
    chosen = prepare(s.cog, s.guild, state, "games", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    s.messages[501].edit.assert_awaited_once()
    assert s.messages[501].edit.await_args.kwargs["view"].children[0].placeholder == "🎮 Novo rascunho"
    assert len(s.roles) == 24 and len(s.messages) == 5
    await withdraw(s.cog, s.guild, state, "games")
    assert "games" not in s.cog.config(1)["posts"]
    s.messages[501].delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_reorder_republishes_only_what_must_move(server):
    s = server
    state = s.cog.config(1)
    state["panels"] = state["panels"][:2]
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, None, 10), True)
    state["panels"].reverse()
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, None, 10), True)
    assert [state["posts"][key]["message_id"] for key in ("games", "pronouns")] == [501, 502]
    s.messages[500].delete.assert_awaited_once()
    s.messages[501].delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_published_safe_roles_can_be_assigned(server):
    s = server
    state = s.cog.config(1)
    chosen = prepare(s.cog, s.guild, state, "relationship", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    post = state["posts"]["relationship"]
    menu = public_view(s.cog, 1, post).children[0]
    first, second = s.roles.values()
    member = Mock(spec=discord.Member, id=123, roles=[first])
    interaction = NS(guild=s.guild, guild_id=1, channel_id=10, user=member, message=NS(id=500))
    bad = [str(second.id)]
    for field, value in (("channel_id", 11), ("guild_id", 2), ("message", NS(id=123))):
        with pytest.raises(PanelError):
            await menu.apply(NS(**{**vars(interaction), field: value}), bad)
    with pytest.raises(PanelError):
        await menu.apply(interaction, ["123"])
    second.permissions = discord.Permissions(administrator=True)
    with pytest.raises(PanelError):
        await menu.apply(interaction, bad)
    second.permissions = discord.Permissions.none()
    second.managed = True
    with pytest.raises(PanelError):
        await menu.apply(interaction, bad)
    second.managed = False
    s.db.guild_cache[1]["forms"] = {"approval": {"role_id": second.id}}
    with pytest.raises(PanelError):
        await menu.apply(interaction, bad)
    del s.db.guild_cache[1]["forms"]
    member.add_roles.assert_not_awaited()
    member.remove_roles.assert_not_awaited()
    assert "Solteiro" in await menu.apply(interaction, bad)
    assert member.add_roles.await_args.args == (second,)
    assert member.remove_roles.await_args.args == (first,)
    state["posts"]["relationship"]["version"] = "new"
    await s.cog.save(1, state, field="posts")
    with pytest.raises(PanelError):
        await menu.apply(interaction, bad)


@pytest.mark.asyncio
async def test_editor_permissions_and_confirmation(server):
    s = server
    admin = NS(id=99, guild_permissions=NS(administrator=True))
    ctx = NS(guild=s.guild, channel=s.channels[10], author=admin)
    editor = Editor(s.cog, ctx)
    editor.payload()
    assert len(editor.to_components()) == 5
    assert PanelModal(editor, False).options.default.splitlines() == PRESETS[0]["options"]
    other = NS(user=NS(id=88), guild_id=1, response=NS(is_done=lambda: False, send_message=AsyncMock()))
    assert not await editor.interaction_check(other)
    request = NS(user=admin, guild=s.guild, guild_id=1, response=NS(send_message=AsyncMock()))
    editor.actions._values = ["all"]
    await editor.actions.callback(request)
    summary = request.response.send_message.await_args.kwargs
    assert summary["ephemeral"] and isinstance(summary["view"], Confirm)
    assert not s.roles and not s.messages
    admin.guild_permissions.administrator = False
    request.response.is_done = lambda: False
    assert not await summary["view"].interaction_check(request)
    admin.guild_permissions.administrator = True
    editor.message = NS(edit=AsyncMock())
    request.response.defer = AsyncMock()
    request.edit_original_response = AsyncMock()
    await summary["view"].confirm.callback(request)
    assert request.edit_original_response.await_args.kwargs["content"] == "Registro atualizado"
    assert len(editor.state["posts"]) == len(s.messages) == 5
    editor.message.edit.assert_awaited_once()


@pytest.mark.asyncio
async def test_republish_after_channel_deletion_and_fail_closed_on_missing_role(server):
    s = server
    state = s.cog.config(1)
    chosen = prepare(s.cog, s.guild, state, "relationship", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    s.channels.pop(10)
    with pytest.raises(PanelError, match="canal"):
        prepare(s.cog, s.guild, state, "relationship", 11)
    s.guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(NS(status=404, reason="Gone"), "deleted"))
    chosen[0]["channel_id"] = "11"
    chosen = prepare(s.cog, s.guild, state, "relationship", 11)
    await publish(s.cog, s.guild, state, chosen, False)
    s.guild.fetch_channel.assert_awaited_once_with(10)
    assert s.messages[501].channel.id == 11
    assert s.cog.config(1)["posts"]["relationship"]["message_id"] == 501

    rid = chosen[0]["options"][0]["role_id"]
    s.roles.pop(int(rid))
    with pytest.raises(PanelError, match="apagado"):
        prepare(s.cog, s.guild, state, "relationship", 11)
    member = Mock(spec=discord.Member, id=122, roles=[])
    interaction = NS(guild=s.guild, guild_id=1, channel_id=11, user=member, message=s.messages[501])
    with pytest.raises(PanelError, match="apagado"):
        await s.messages[501].view.children[0].apply(interaction, [rid])
    member.add_roles.assert_not_awaited()
    assert s.guild.create_role.await_count == 2


@pytest.mark.asyncio
async def test_dashboard_edits_survive_publication_and_stale_confirmation(server):
    s = server
    state = s.cog.config(1)
    chosen = prepare(s.cog, s.guild, state, "relationship", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    draft = s.cog.config(1)
    draft["panels"][0]["title"] = "Outro título"
    await s.cog.save(1, draft)
    await withdraw(s.cog, s.guild, state, "relationship")
    assert s.cog.config(1)["panels"][0]["title"] == "Outro título"
    assert s.cog.config(1)["posts"] == {}

    admin = NS(id=99, guild_permissions=NS(administrator=True))
    ctx = NS(guild=s.guild, channel=s.channels[10], author=admin, send=AsyncMock())
    await s.cog.cargos.callback(s.cog, ctx)
    editor = ctx.send.await_args.kwargs["view"]
    interaction = NS(user=admin, guild=s.guild, guild_id=1, edit_original_response=AsyncMock(),
                     response=NS(send_message=AsyncMock(), defer=AsyncMock()))
    editor.actions._values = ["all"]
    await editor.actions.callback(interaction)
    confirmation = interaction.response.send_message.await_args.kwargs["view"]
    draft["panels"][0]["title"] = "Atualizado no site"
    await s.cog.save(1, draft)
    await confirmation.confirm.callback(interaction)
    assert "configuração mudou" in interaction.edit_original_response.await_args.kwargs["content"]
    assert editor.panel["title"] == "Atualizado no site"
    assert len(s.messages) == 1


@pytest.mark.asyncio
async def test_partial_switch_rolls_back_and_double_click_uses_updated_roles(server):
    s = server
    state = s.cog.config(1)
    chosen = prepare(s.cog, s.guild, state, "relationship", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    menu = s.messages[500].view.children[0]
    first, second = s.roles.values()
    member = Mock(spec=discord.Member, id=123, roles=[first])
    updated = Mock(spec=discord.Member, id=123, roles=[second])
    interaction = NS(guild=s.guild, guild_id=1, channel_id=10, user=member, message=s.messages[500])
    member.remove_roles.side_effect = [discord.Forbidden(NS(status=403, reason="Forbidden"), "denied"), None]
    with pytest.raises(discord.Forbidden):
        await menu.apply(interaction, [str(second.id)])
    assert member.add_roles.await_args.args == (second,)
    assert [c.args for c in member.remove_roles.await_args_list] == [(first,), (second,)]
    s.guild.fetch_member = AsyncMock(return_value=updated)
    await menu.apply(interaction, [str(second.id)], refresh_member=True)
    updated.remove_roles.assert_awaited_once()
    updated.add_roles.assert_not_awaited()
