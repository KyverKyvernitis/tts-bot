from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from test_self_roles import make_server

from cogs.self_roles.names import name_key, styled_name
from cogs.self_roles.panels import PRESETS, PanelError, panels_from
from cogs.self_roles.publish import prepare, publish
from cogs.terminal_cmd import TerminalCommandCog

MARRIED = "˗ˏˋ💍´ˎ˗ 𝖢𝖺𝗌𝖺𝖽𝗈 (𝖺)"
SINGLE = "˗ˏˋ💚´ˎ˗ 𝖲𝗈𝗅𝗍𝖾𝗂𝗋𝗈"


def test_exact_names_and_complete_aliases():
    for plain, expected in {
        "Casado(a)": MARRIED,
        "Solteiro(a)": SINGLE,
        "Hétero": "˗ˏˋ🏁´ˎ˗ 𝖧𝖾𝗍𝖾𝗋𝗈𝗌𝗌𝖾𝗑𝗎𝖺𝗅",
        "Não binário": "˗ˏˋ👤´ˎ˗ 𝖭𝖺𝗈 𝖻𝗂𝗇𝖺𝗋𝗂𝗈",
        "Homem": "˗ˏˋ♂️´ˎ˗ 𝖧𝗈𝗆𝖾𝗆",
        "Mulher": "˗ˏˋ♀️´ˎ˗ 𝖬𝗎𝗅𝗁𝖾𝗋",
        "Mulher trans": "˗ˏˋ🏳️‍⚧️´ˎ˗ 𝖬𝗎𝗅𝗁𝖾𝗋 𝗍𝗋𝖺𝗇𝗌",
        "Homem trans": "˗ˏˋ🏳️‍⚧️´ˎ˗ 𝖧𝗈𝗆𝖾𝗆 𝗍𝗋𝖺𝗇𝗌",
        "LGBTQIA+": "˗ˏˋ🏳️‍🌈´ˎ˗ 𝖫𝖦𝖡𝖳𝖰𝖨𝖠+",
    }.items():
        assert styled_name(plain, "✨") == expected
        assert name_key(plain) == name_key(expected)
        assert styled_name(expected, "✨") == expected
    assert name_key("˗ˏˋ🍼´ˎ˗ -18") != name_key("˗ˏˋ🥃´ˎ˗ +18")
    assert name_key("Homem") != name_key("Homem trans")
    assert name_key("Staff Casado (a)") != name_key(MARRIED)
    assert name_key("LGBTQIA") != name_key("LGBTQIA+")
    assert all(styled_name(label, p["emoji"]) == label for p in PRESETS for label in p["options"])
    assert styled_name("Café", "☕") == "˗ˏˋ☕´ˎ˗ 𝖢𝖺𝖿𝖾́"
    with pytest.raises(PanelError):
        styled_name("a" * 100, "👀")


def terminal(s, admin=True):
    s.bot.get_cog = Mock(return_value=s.cog)
    cog = TerminalCommandCog(s.bot)
    cog._is_owner = AsyncMock(return_value=False)
    cog._run_shell = AsyncMock()
    cog._sincronizacao.preparar = AsyncMock()
    ctx = NS(
        author=NS(id=456, guild_permissions=discord.Permissions(administrator=admin)),
        guild=s.guild, reply=AsyncMock(return_value=NS(edit=AsyncMock())),
    )
    return cog, ctx


@pytest.mark.asyncio
async def test_terminal_is_local_admin_only_and_never_falls_back_to_shell():
    s = make_server()
    t, ctx = terminal(s)
    s.cog.sync_roles = AsyncMock(return_value="Tudo certo")
    for command in ("help syncroles", "syncroles outro", "syncroles ; ls"):
        await t.terminal_command.callback(t, ctx, command=command)
    ctx.author.guild_permissions.administrator = False
    await t.terminal_command.callback(t, ctx, command="syncroles")
    s.cog.sync_roles.assert_not_called()
    ctx.author.guild_permissions.administrator = True
    await t.terminal_command.callback(t, ctx, command="SyNcRoLeS")
    s.cog.sync_roles.assert_awaited_once_with(s.guild)
    t._run_shell.assert_not_called()
    t._is_owner.assert_not_called()
    t._sincronizacao.preparar.assert_not_called()
    assert "syncroles" in t._fun_router.help_page_content("tools")
    assert "syncroles" in t._fun_router.help_page_content("overview")


async def old_relationship(s):
    old = {**PRESETS[2], "options": ["Casado(a)", "Solteiro(a)"]}
    state = {"panels": panels_from([old]), "posts": {}}
    chosen = prepare(s.cog, s.guild, state, None, 10)
    await publish(s.cog, s.guild, state, chosen, True)
    return s.messages[500]


@pytest.mark.asyncio
async def test_reuses_decorated_role_over_old_plain_copy_and_edits_only_select_once():
    s = make_server()
    message = await old_relationship(s)
    old_married, old_single = s.guild.roles
    original = await s.guild.create_role(MARRIED, discord.Permissions.none())
    other = await s.guild.create_role("✦••••๑••••๑••••✦", discord.Permissions.none())
    before = s.cog.config(1)
    before["panels"][0]["message"] = "Pergunta em rascunho"
    await s.cog.save(1, before)
    s.guild.create_role.reset_mock()
    s.bot.is_ready = lambda: True
    await s.cog.cog_load()
    await s.cog.on_ready()
    s.guild.fetch_roles.assert_not_called()
    message.edit.assert_not_called()
    t, ctx = terminal(s)
    await t.terminal_command.callback(t, ctx, command="syncroles")
    state = s.cog.config(1)
    items = [{"label": MARRIED, "role_id": str(original.id)}, {"label": SINGLE, "role_id": str(old_single.id)}]
    assert state["panels"][0]["options"] == state["posts"]["relationship"]["panel"]["options"] == items
    assert state["panels"][0]["message"] == "Pergunta em rascunho"
    assert state["posts"]["relationship"]["panel"]["message"] == PRESETS[2]["message"]
    assert state["posts"]["relationship"]["message_id"] == 500
    assert set(message.edit.await_args.kwargs) == {"view"}
    assert [o.label for o in message.view.children[0].options] == [MARRIED, SINGLE]
    for option in message.view.children[0].options:
        assert option.label == s.guild.get_role(int(option.value)).name
    await t.terminal_command.callback(t, ctx, command="syncroles")
    assert s.cog.config(1) == state
    message.edit.assert_awaited_once()
    message.delete.assert_not_called()
    old_single.edit.assert_awaited_once()
    assert set(old_single.edit.await_args.kwargs) == {"name", "reason"}
    for role in (original, old_married, other):
        role.edit.assert_not_called()
    s.guild.create_role.assert_not_called()
    assert len(s.messages) == 1


@pytest.mark.asyncio
async def test_drafts_bind_missing_roles_and_publish_without_duplicates():
    s = make_server()
    old = await s.guild.create_role("Hétero", discord.Permissions.none())
    s.guild.create_role.reset_mock()
    await s.cog.sync_roles(s.guild)
    assert not s.messages and s.guild.create_role.await_count == 23
    assert all(call.kwargs["permissions"].value == 0 for call in s.guild.create_role.await_args_list)
    state = s.cog.config(1)
    assert state["panels"][4]["options"][0] == {"label": old.name, "role_id": str(old.id)}
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, None, 10), True)
    await s.cog.sync_roles(s.guild)
    assert len(s.roles) == 24
    for msg in s.messages.values():
        assert all(o.label == s.guild.get_role(int(o.value)).name for o in msg.view.children[0].options)
        msg.edit.assert_not_called()


@pytest.mark.asyncio
async def test_sync_ignores_conflicts_privileged_roles_and_channel_grants():
    s = make_server()
    s.db.guild_cache[1]["self_roles"] = {"panels": [PRESETS[1]]}
    roles = [await s.guild.create_role(label, discord.Permissions.none()) for label in (
        "Minecraft", "Minecraft", "Roblox", "Valorant", "League of Legends", "Fortnite", "Grand Theft Auto",
    )]
    roles[2].permissions = discord.Permissions(administrator=True)
    roles[3].managed = True
    roles[4].__ge__.return_value = True
    s.db.guild_cache[1]["color_roles"] = {"slots": {"1": {"role_id": roles[5].id}}}
    s.channels[10].overwrites = {roles[6]: discord.PermissionOverwrite(view_channel=True)}
    s.guild.create_role.reset_mock()
    summary = await s.cog.sync_roles(s.guild)
    assert "Pendências" in summary
    assert all(not item["role_id"] for item in s.cog.config(1)["panels"][0]["options"][:6])
    assert s.guild.create_role.await_count == 6
    for role in roles:
        role.edit.assert_not_called()
    for role in s.guild.roles:
        role.delete.assert_not_called()


@pytest.mark.asyncio
async def test_sync_preserves_unknown_posts_and_recovers_stale_ids():
    s = make_server()
    msg = await old_relationship(s)
    msg.author = NS(id=700)
    before = s.cog.config(1)
    await s.cog.sync_roles(s.guild)
    msg.edit.assert_not_called()
    assert before == s.cog.config(1)
    msg.author = s.bot.user
    s.roles.pop(70)
    replacement = await s.guild.create_role(MARRIED, discord.Permissions.none())
    await s.cog.sync_roles(s.guild)
    assert msg.view.children[0].options[0].value == str(replacement.id)
    msg.edit.assert_awaited_once()


@pytest.mark.asyncio
async def test_simultaneous_admin_action_and_missing_permissions():
    s = make_server()
    async with s.cog.member_lock(1, 0):
        assert "Aguarde" in await s.cog.sync_roles(s.guild)
    s.guild.me.guild_permissions.manage_roles = False
    assert "Gerenciar cargos" in await s.cog.sync_roles(s.guild)
    s.guild.fetch_roles.assert_not_called()
    s.guild.create_role.assert_not_called()


@pytest.mark.asyncio
async def test_private_draft_not_overwritten_during_sync():
    s = make_server()
    state = s.cog.config(1)
    draft = deepcopy(state["panels"])
    draft[0]["message"] = "Mudou no site"

    async def update_draft():
        s.db.guild_cache[1]["self_roles"] = {"panels": draft}
        return []

    s.guild.fetch_roles.side_effect = update_draft
    assert "preservado" in await s.cog.sync_roles(s.guild)
    assert s.cog.config(1)["panels"] == draft


@pytest.mark.asyncio
async def test_age_requires_two_existing_roles_and_stays_in_draft():
    s = make_server()
    s.db.guild_cache[1]["self_roles"] = {"panels": [PRESETS[0]]}
    younger = await s.guild.create_role("˗ˏˋ🍼´ˎ˗ -18", discord.Permissions.none())
    await s.cog.sync_roles(s.guild)
    assert len(s.cog.config(1)["panels"]) == 1
    older = await s.guild.create_role("˗ˏˋ🥃´ˎ˗ +18", discord.Permissions.none())
    s.guild.create_role.reset_mock()
    s.channels[10].overwrites = {older: discord.PermissionOverwrite(view_channel=True)}
    await s.cog.sync_roles(s.guild)
    assert len(s.cog.config(1)["panels"]) == 1
    s.channels[10].overwrites = {}
    assert "rascunho" in await s.cog.sync_roles(s.guild)
    await s.cog.sync_roles(s.guild)
    assert not s.messages
    assert len(s.cog.config(1)["panels"]) == 2
    age = s.cog.config(1)["panels"][-1]
    assert age["id"] == "age" and not age["multiple"]
    assert age["options"] == [
        {"label": younger.name, "role_id": str(younger.id)},
        {"label": older.name, "role_id": str(older.id)},
    ]
    s.guild.create_role.assert_not_called()


@pytest.mark.asyncio
async def test_publish_reuses_existing_names_and_does_not_run_bulk_sync():
    s = make_server()
    original = await s.guild.create_role(MARRIED, discord.Permissions.none())
    single = await s.guild.create_role("Solteiro(a)", discord.Permissions.none())
    state = s.cog.config(1)
    chosen = prepare(s.cog, s.guild, state, "relationship", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    assert len(s.guild.roles) == 2
    options = s.messages[500].view.children[0].options
    assert [(o.value, o.label) for o in options] == [(str(r.id), r.name) for r in (original, single)]
    s.guild.fetch_roles.assert_not_called()
    single.edit.assert_not_called()
    original.edit.assert_not_called()


@pytest.mark.asyncio
async def test_incomplete_message_update_can_be_retried_without_new_roles():
    s = make_server()
    msg = await old_relationship(s)
    edit = msg.edit
    msg.edit = AsyncMock(side_effect=discord.Forbidden(NS(status=403, reason="Forbidden"), "denied"))
    original = s.cog.config(1)
    assert "Pendências" in await s.cog.sync_roles(s.guild)
    assert s.cog.config(1) == original
    msg.edit = edit
    await s.cog.sync_roles(s.guild)
    assert [opt.label for opt in msg.view.children[0].options] == [MARRIED, SINGLE]
    assert len(s.roles) == 2
    for role in s.guild.roles:
        role.edit.assert_awaited_once()


@pytest.mark.asyncio
async def test_changed_binding_cannot_be_reused_by_another_option():
    s = make_server()
    msg = await old_relationship(s)
    first, second = s.guild.roles
    first.name = SINGLE
    s.roles.pop(second.id)
    before = s.cog.config(1)
    assert "Pendências" in await s.cog.sync_roles(s.guild)
    assert before == s.cog.config(1)
    msg.edit.assert_not_called()
    first.edit.assert_not_called()
