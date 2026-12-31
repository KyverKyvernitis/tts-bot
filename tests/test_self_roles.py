from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.http import handle_message_parameters

from cogs.self_roles.cog import SelfRoles
from cogs.self_roles.editor import Confirm, Editor, PanelModal
from cogs.self_roles.panels import (
    PRESETS,
    PanelError,
    changes,
    editable_options,
    panels_from,
)
from cogs.self_roles.public import LAYOUT_VERSION, RoleCard
from cogs.self_roles.publish import prepare, publish, withdraw

PLACEHOLDERS = {
    "pronouns": "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘦𝘶𝘴 𝘱𝘳𝘰𝘯𝘰𝘮𝘦𝘴",
    "games": "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘦𝘶𝘴 𝘫𝘰𝘨𝘰𝘴",
    "relationship": "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘦𝘶 𝘴𝘵𝘢𝘵𝘶𝘴",
    "gender": "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘦𝘶 𝘨𝘦̂𝘯𝘦𝘳𝘰",
    "community": "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘶𝘢 𝘰𝘳𝘪𝘦𝘯𝘵𝘢𝘤̧𝘢̃𝘰",
    "age": "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘶𝘢 𝘪𝘥𝘢𝘥𝘦",
    "pings": "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘦𝘶𝘴 𝘱𝘪𝘯𝘨𝘴",
}


def card_text(view):
    assert isinstance(view, discord.ui.LayoutView)
    card, = view.to_components()
    assert card["type"] == 17 and card.get("accent_color") is None
    text = card["components"][0]
    assert text["type"] == 10
    return text["content"]


def published_select(msg):
    card, = msg.components
    title, row = card.children
    assert isinstance(title, discord.TextDisplay)
    menu, = row.children
    return menu


class Settings:
    def __init__(self):
        self.guild_cache = {1: {}}

    def get_self_roles_config(self, gid):
        return deepcopy(self.guild_cache[gid].get("self_roles", {}))

    async def reload_guild_cache(self, gid):
        return self.guild_cache[gid]

    async def set_self_roles_config(self, gid, field, value):
        stored = self.guild_cache[gid].setdefault("self_roles", {})
        stored[field] = deepcopy(value)
        if field == "panels":
            stored["preset_version"] = 2


def make_server():
    db = Settings()
    bot = NS(user=NS(id=4), settings_db=db, add_view=Mock(), is_ready=lambda: False)
    channels, roles, messages = {}, {}, {}
    guild = NS(
        id=1, me=NS(guild_permissions=NS(manage_roles=True), top_role=object()),
        get_channel=channels.get, get_role=roles.get, roles=[],
    )

    async def create_role(name, permissions, **kwargs):
        role = Mock(id=max(roles, default=69) + 1, managed=False, permissions=permissions, guild=guild, is_default=lambda: False)
        role.name = name
        role.__ge__ = Mock(return_value=False)

        async def rename(*, name, reason):
            role.name = name
            return role

        role.edit = AsyncMock(side_effect=rename)
        roles[role.id] = role
        guild.roles.append(role)
        return role

    guild.create_role = AsyncMock(side_effect=create_role)
    guild.fetch_roles = AsyncMock(side_effect=lambda: list(roles.values()))
    bot.get_guild = lambda gid: guild

    def make_channel(channel_id):
        channel = Mock(spec=discord.TextChannel, id=channel_id, guild=guild)
        channel.permissions_for.return_value = discord.Permissions.all()
        channel.overwrites = {}
        channel.fetch_message = AsyncMock(side_effect=messages.get)

        async def send(**kwargs):
            assert set(kwargs) == {"view", "allowed_mentions"}
            with handle_message_parameters(**kwargs) as data:
                assert data.payload["flags"] & 1 << 15
                assert "content" not in data.payload and "embeds" not in data.payload
            mid = 500 + len(messages)
            msg = NS(id=mid, channel=channel, author=bot.user, delete=AsyncMock(), **kwargs)
            msg.components = [discord.components._component_factory(row) for row in msg.view.to_components()]

            async def edit(*, view, **changes):
                msg.view = view
                msg.components = [discord.components._component_factory(row) for row in view.to_components()]
                for key, value in changes.items():
                    setattr(msg, key, value)

            msg.edit = AsyncMock(side_effect=edit)
            messages[mid] = msg
            return msg

        channel.send = AsyncMock(side_effect=send)
        return channel

    for cid in [10, 11]:
        channels[cid] = make_channel(cid)
    guild.channels = list(channels.values())
    cog = SelfRoles(bot)
    return NS(bot=bot, cog=cog, guild=guild, channels=channels, db=db, roles=roles, messages=messages)


@pytest.fixture
def server():
    return make_server()


def test_defaults_and_multiple_toggle_do_not_clear_other_games():
    panels = panels_from(PRESETS)
    assert [len(p["options"]) for p in panels] == [3, 12, 2, 5, 2, 2, 5]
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
    assert len(s.roles) == 31
    assert [m.channel.id for m in s.messages.values()] == [10, 11, 10, 10, 10, 10, 10]
    for msg, panel in zip(s.messages.values(), PRESETS, strict=True):
        menu = msg.view.menu
        assert isinstance(menu, discord.ui.Select) and menu.view is msg.view
        assert card_text(msg.view) == f"**{panel['message']}**"
        assert published_select(msg).custom_id == menu.custom_id
        assert menu.placeholder == PLACEHOLDERS[panel["id"]]
        assert msg.view.is_persistent()
        assert all(not o.description and not o.default for o in menu.options)
    games = s.messages[501].view.menu
    assert games.max_values == 12
    assert s.messages[502].view.menu.max_values == 1
    state["panels"][1]["message"] = "Quem joga com você?"
    await s.cog.save(1, state)
    await SelfRoles(s.bot).cog_load()
    assert s.bot.add_view.call_count == 7
    restored = {call.kwargs["message_id"]: call.args[0].menu for call in s.bot.add_view.call_args_list}
    assert restored[501].custom_id == games.custom_id
    assert restored[501].placeholder == PLACEHOLDERS["games"]
    assert card_text(s.messages[501].view) == "**Quais jogos você joga?**"
    chosen = prepare(s.cog, s.guild, state, "games", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    s.messages[501].edit.assert_awaited_once()
    updated = s.messages[501].edit.await_args.kwargs
    assert updated["view"].menu.placeholder == PLACEHOLDERS["games"]
    assert card_text(updated["view"]) == "**Quem joga com você?**"
    assert len(s.roles) == 31 and len(s.messages) == 7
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
    menu = RoleCard(s.cog, 1, post).menu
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
    assert menu.options[1].label == "˗ˏˋ💚´ˎ˗ 𝖲𝗈𝗅𝗍𝖾𝗂𝗋𝗈"
    assert await menu.apply(interaction, bad) is None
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
    assert "Pronomes" in card_text(editor)
    assert len(editor.children[0].children) == 6
    assert all(c.view is editor for c in editor.walk_children())
    assert len([c for c in editor.walk_children() if isinstance(c, discord.ui.Button)]) == 5
    assert PanelModal(editor, False).options.default.splitlines() == PRESETS[0]["options"]
    assert PanelModal(editor, False).message_input.default == "Quais são seus pronomes?"
    other = NS(user=NS(id=88), guild_id=1, response=NS(is_done=lambda: False, send_message=AsyncMock()))
    assert not await editor.interaction_check(other)
    request = NS(user=admin, guild=s.guild, guild_id=1, response=NS(send_message=AsyncMock()))
    editor.actions._values = ["all"]
    await editor.actions.callback(request)
    summary = request.response.send_message.await_args.kwargs
    assert summary["ephemeral"] and isinstance(summary["view"], Confirm)
    assert "content" not in summary and "Publicar?" in card_text(summary["view"])
    assert not s.roles and not s.messages
    admin.guild_permissions.administrator = False
    request.response.is_done = lambda: False
    assert not await summary["view"].interaction_check(request)
    admin.guild_permissions.administrator = True
    editor.message = NS(edit=AsyncMock())
    request.response.defer = AsyncMock()
    request.edit_original_response = AsyncMock()
    await summary["view"].confirm.callback(request)
    assert card_text(request.edit_original_response.await_args.kwargs["view"]) == "Registro atualizado"
    assert len(editor.state["posts"]) == len(s.messages) == 7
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
        await s.messages[501].view.menu.apply(interaction, [rid])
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
    assert "configuração mudou" in card_text(interaction.edit_original_response.await_args.kwargs["view"])
    assert editor.panel["title"] == "Atualizado no site"
    assert len(s.messages) == 1


@pytest.mark.asyncio
async def test_partial_switch_rolls_back_and_double_click_uses_updated_roles(server):
    s = server
    state = s.cog.config(1)
    chosen = prepare(s.cog, s.guild, state, "relationship", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    menu = s.messages[500].view.menu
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


@pytest.mark.asyncio
async def test_upgrade_original_message_uses_published_options_and_preserves_drafts(server):
    s = server
    state = s.cog.config(1)
    chosen = prepare(s.cog, s.guild, state, "games", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    raw = s.db.guild_cache[1]["self_roles"]
    old = raw["posts"]["games"]
    old.pop("layout")
    old["panel"].pop("message")
    raw["panels"][1]["message"] = "Rascunho privado"
    raw["panels"][1]["options"] = [{"label": "Jogo novo", "role_id": ""}]
    draft = deepcopy(raw["panels"])
    msg = s.messages[500]
    msg.components = [msg.components[0].children[1]]
    old_menu = msg.components[0].children[0]
    old_menu.placeholder = "🎮 Jogos"
    s.bot.is_ready = lambda: True
    new_cog = SelfRoles(s.bot)
    await new_cog.cog_load()
    await new_cog.on_ready()
    msg.edit.assert_awaited_once()
    s.channels[10].send.assert_awaited_once()
    msg.delete.assert_not_awaited()
    assert s.guild.create_role.await_count == 12
    with handle_message_parameters(**msg.edit.await_args.kwargs) as data:
        assert data.payload["embeds"] == [] and data.payload["content"] is None
        assert data.payload["flags"] & (1 << 15)
        title, row = data.payload["components"][0]["components"]
        assert title["content"] == "**Quais jogos você joga?**"
        menu, = row["components"]
        assert menu["placeholder"] == PLACEHOLDERS["games"]
        assert menu["custom_id"] == old_menu.custom_id
        assert [item["value"] for item in menu["options"]] == [o["role_id"] for o in old["panel"]["options"]]
        assert "attachments" not in data.payload
    assert raw["panels"] == draft
    assert raw["posts"]["games"]["panel"]["message"] == "Quais jogos você joga?"
    assert raw["posts"]["games"]["message_id"] == 500


@pytest.mark.asyncio
async def test_upgrade_skips_foreign_or_replaced_menus_and_keeps_custom_categories(server):
    s = server
    state = s.cog.config(1)
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, None, 10), True)
    raw = s.db.guild_cache[1]["self_roles"]
    for post in raw["posts"].values():
        post["panel"].pop("message")
    raw["posts"]["pronouns"]["panel"]["title"] = "Meus pronomes"
    s.messages[501].author = NS(id=2299)
    published_select(s.messages[502]).custom_id = "outro:menu"
    await s.cog.on_ready()
    assert card_text(s.messages[500].view) == "**Meus pronomes**"
    s.messages[501].edit.assert_not_awaited()
    s.messages[502].edit.assert_not_awaited()
    assert card_text(s.messages[503].view) == "**Qual é o seu gênero?**"
    assert "message" not in raw["posts"]["games"]["panel"]


@pytest.mark.asyncio
async def test_card_is_identical_without_embed_permission_and_never_pings(server):
    s = server
    state = s.cog.config(1)
    s.channels[10].permissions_for.return_value.embed_links = False
    state["panels"][1].update(message="", title="Jogos @everyone")
    chosen = prepare(s.cog, s.guild, state, "games", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    with handle_message_parameters(**s.channels[10].send.await_args.kwargs) as data:
        title, row = data.payload["components"][0]["components"]
        assert title["content"] == "**Jogos @everyone**"
        assert "content" not in data.payload
        assert not data.payload.get("embeds")
        assert data.payload["allowed_mentions"]["parse"] == []
        assert row["components"][0]["placeholder"] == "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘶𝘮𝘢 𝘰𝘱𝘤̧𝘢̃𝘰"
    s.channels[10].permissions_for.return_value.embed_links = True
    await publish(s.cog, s.guild, state, chosen, False)
    assert s.messages[500].edit.await_args.kwargs["content"] is None
    assert card_text(s.messages[500].view) == "**Jogos @everyone**"


def test_editable_message_limits_and_legacy_defaults():
    old = [{k: v for k, v in p.items() if k != "message"} for p in PRESETS]
    assert panels_from(old) == panels_from(PRESETS)
    old[0]["title"] = "Outros"
    assert panels_from(old)[0]["message"] == ""
    for text in ("x" * 181, "a\nb", "a\rb"):
        with pytest.raises(PanelError):
            panels_from([{**old[0], "message": text}])


@pytest.mark.asyncio
async def test_admin_edits_the_message_separately_from_the_category_name(server):
    s = server
    admin = NS(id=99, guild_permissions=NS(administrator=True))
    editor = Editor(s.cog, NS(guild=s.guild, channel=s.channels[10], author=admin))
    editor.message = NS(edit=AsyncMock())
    modal = PanelModal(editor, False)
    interaction = NS(user=admin, guild=s.guild, guild_id=1, response=NS(defer=AsyncMock()))
    controls = modal.to_dict()["components"]
    assert [c["type"] for c in controls] == [18] * 4
    for label in controls:
        field = label["component"]
        assert field["type"] == 4 and field.get("label") is None
        if field["custom_id"] == modal.message_input.custom_id:
            field["value"] = "Como posso te chamar?"
    modal._refresh(interaction, controls, {})
    await modal.on_submit(interaction)
    panel = s.cog.config(1)["panels"][0]
    assert panel["title"] == "Pronomes"
    assert panel["message"] == "Como posso te chamar?"
    assert editor.categories.options[0].label == "Pronomes"
    assert not s.messages and not s.roles


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["age", "pings"])
async def test_role_changes_are_silent_and_errors_are_private(server, key):
    s = server
    state = s.cog.config(1)
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, key, 10), False)
    msg = s.messages[500]
    menu = msg.view.menu
    role = s.guild.roles[0]
    member = Mock(spec=discord.Member, id=123, roles=[])
    menu._values = [str(role.id)]
    for roles in ([], [role]):
        member.roles = roles
        response = NS(is_done=Mock(side_effect=[False, True]), defer=AsyncMock(), send_message=AsyncMock())
        interaction = NS(guild=s.guild, guild_id=1, channel_id=10, user=member, message=msg,
                         response=response, followup=NS(send=AsyncMock()))
        await menu.callback(interaction)
        response.defer.assert_awaited_once_with(thinking=False, ephemeral=False)
        response.send_message.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()
    member.add_roles.assert_awaited_once()
    member.remove_roles.assert_awaited_once()
    msg.edit.assert_not_awaited()

    interaction.channel_id = 11
    response.is_done.side_effect = [False, True]
    await menu.callback(interaction)
    interaction.followup.send.assert_awaited_once()
    kwargs = interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] and card_text(kwargs["view"]) == "Este menu foi atualizado"


@pytest.mark.asyncio
async def test_age_is_exclusive_and_pings_toggle_individually(server):
    s = server
    state = s.cog.config(1)
    for key in ("age", "pings"):
        chosen = prepare(s.cog, s.guild, state, key, 10)
        await publish(s.cog, s.guild, state, chosen, False)
    small, large, reception, bump, call, events, partnerships = s.guild.roles
    member = Mock(spec=discord.Member, id=123, roles=[small, reception, bump])
    interaction = NS(guild=s.guild, guild_id=1, channel_id=10, user=member, message=s.messages[500])
    age = interaction.message.view.menu
    with pytest.raises(PanelError):
        await age.apply(interaction, [str(small.id), str(large.id)])
    s.channels[11].overwrites = {large: discord.PermissionOverwrite(view_channel=True)}
    with pytest.raises(PanelError):
        await age.apply(interaction, [str(large.id)])
    member.add_roles.assert_not_awaited()
    s.channels[11].overwrites = {}
    await age.apply(interaction, [str(large.id)])
    assert member.add_roles.await_args.args == (large,)
    assert member.remove_roles.await_args.args == (small,)
    member.roles = [large, reception, bump]
    member.add_roles.reset_mock()
    member.remove_roles.reset_mock()
    interaction.message = s.messages[501]
    pings = interaction.message.view.menu
    await pings.apply(interaction, [str(r.id) for r in (bump, call, events, partnerships)])
    assert [c.args[0] for c in member.add_roles.await_args_list] == [call, events, partnerships]
    member.remove_roles.assert_awaited_once()
    assert member.remove_roles.await_args.args == (bump,)


@pytest.mark.asyncio
async def test_all_linked_roles_fit_in_one_confirmation_with_realistic_ids(server):
    s = server
    await s.cog.sync_roles(s.guild)
    channel = s.channels.pop(10)
    channel.id = 1234567890123456789
    s.channels[channel.id] = channel
    s.roles.clear()
    for role in s.guild.roles:
        role.id += 1234567890123456700
        s.roles[role.id] = role
    options = (o for p in s.db.guild_cache[1]["self_roles"]["panels"] for o in p["options"])
    for option, role in zip(options, s.guild.roles, strict=True):
        option["role_id"] = str(role.id)
    admin = NS(id=99, guild_permissions=NS(administrator=True))
    editor = Editor(s.cog, NS(guild=s.guild, channel=channel, author=admin))
    request = NS(user=admin, guild=s.guild, guild_id=1, response=NS(send_message=AsyncMock()))
    editor.actions._values = ["all"]
    await editor.actions.callback(request)
    confirmation = request.response.send_message.await_args.kwargs["view"]
    assert len(confirmation.pages) == 1 and len(confirmation.content.encode("utf-16-le")) <= 4000
    assert confirmation.content.count("<@&") == 31 and "criados" not in confirmation.content
    assert "Quais pings você quer receber?" in confirmation.content
    assert not s.messages


@pytest.mark.asyncio
async def test_v2_upgrade_removes_only_the_heading_emoji(server):
    s = server
    state = s.cog.config(1)
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, "age", 10), False)
    stored = s.db.guild_cache[1]["self_roles"]
    stored["posts"]["age"]["layout"] = 2
    stored["panels"][5]["message"] = "Texto em revisão"
    msg = s.messages[500]
    msg.components[0].children[0].content = "**🎂 Qual é a sua faixa etária?**"
    menu = published_select(msg).to_dict()
    s.guild.create_role.reset_mock()
    await s.cog.on_ready()
    await s.cog.on_ready()
    msg.edit.assert_awaited_once()
    assert card_text(msg.view) == "**Qual é a sua faixa etária?**"
    assert published_select(msg).to_dict() == menu
    assert stored["posts"]["age"]["layout"] == LAYOUT_VERSION
    assert stored["panels"][5]["message"] == "Texto em revisão"
    s.guild.create_role.assert_not_awaited()
    s.guild.fetch_roles.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_embed_upgrades_in_place_once_without_syncing_roles(server):
    s = server
    state = s.cog.config(1)
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, "age", 10), False)
    stored = s.db.guild_cache[1]["self_roles"]
    old = stored["posts"]["age"]
    old.pop("layout")
    msg = s.messages[500]
    msg.components = [msg.components[0].children[1]]
    old_id = msg.components[0].children[0].custom_id
    msg.embeds = [discord.Embed(title="🎂 Qual é a sua faixa etária?", colour=discord.Colour.blurple())]
    msg.edit.side_effect = discord.Forbidden(NS(status=403, reason="Forbidden"), "negado")
    s.guild.create_role.reset_mock()
    await s.cog.on_ready()
    assert "layout" not in stored["posts"]["age"]
    msg.edit.reset_mock()
    msg.edit.side_effect = None
    await s.cog.on_ready()
    await s.cog.on_ready()
    msg.edit.assert_awaited_once()
    payload = msg.edit.await_args.kwargs
    assert payload["embeds"] == [] and payload["content"] is None
    assert card_text(payload["view"]) == "**Qual é a sua faixa etária?**"
    assert payload["view"].menu.custom_id == old_id
    assert stored["posts"]["age"]["layout"] == LAYOUT_VERSION
    assert stored["posts"]["age"]["message_id"] == msg.id
    s.guild.create_role.assert_not_called()
    s.guild.fetch_roles.assert_not_called()
    msg.delete.assert_not_called()


@pytest.mark.asyncio
async def test_editor_and_paged_confirmation_stay_interactive_inside_neutral_cards(server):
    s = server
    admin = NS(id=99, guild_permissions=NS(administrator=True))
    editor = Editor(s.cog, NS(guild=s.guild, channel=s.channels[10], author=admin))
    editor.payload()
    interaction = NS(user=admin, guild=s.guild, guild_id=1, response=NS(edit_message=AsyncMock()))
    editor.categories._values = ["pings"]
    await editor.categories.callback(interaction)
    assert "Quais pings" in card_text(interaction.response.edit_message.await_args.kwargs["view"])
    confirm = Confirm(editor, "all", editor.state, [], "Lista " * 500)
    assert len(confirm.pages) == 2 and confirm.confirm.disabled
    await confirm.next_page.callback(interaction)
    payload = interaction.response.edit_message.await_args.kwargs
    assert "content" not in payload and card_text(payload["view"]).startswith("2/2")
    assert not confirm.confirm.disabled
    await confirm.cancel.callback(interaction)
    assert card_text(interaction.response.edit_message.await_args.kwargs["view"]) == "Cancelado"
