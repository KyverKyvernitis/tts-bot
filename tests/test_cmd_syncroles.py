from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from test_self_roles import PLACEHOLDERS, card_text, make_server, published_select

from cogs.self_roles.names import name_key, styled_name
from cogs.self_roles.panels import PRESETS, PanelError, panels_from
from cogs.self_roles.public import LAYOUT_VERSION, public_message
from cogs.self_roles.publish import prepare, publish
from cogs.terminal_cmd import TerminalCommandCog

MARRIED = "˗ˏˋ💍´ˎ˗ 𝖢𝖺𝗌𝖺𝖽𝗈 (𝖺)"
SINGLE = "˗ˏˋ💚´ˎ˗ 𝖲𝗈𝗅𝗍𝖾𝗂𝗋𝗈"
VALORANT = "⊱  ۫ ׅ ✧ Valorant"
OLD_VALORANT = "˗ˏˋ🎮´ˎ˗ 𝖵𝖺𝗅𝗈𝗋𝖺𝗇𝗍"
PRONOUNS = ["˗ˏˋ🌹´ˎ˗ 𝖤𝗅𝖾/𝖽𝖾𝗅𝖾", "˗ˏˋ🌷´ˎ˗ 𝖤𝗅𝖺/𝖽𝖾𝗅𝖺"]
ANY_PRONOUN = "˗ˏˋ💬´ˎ˗ 𝖰𝗎𝖺𝗅𝗊𝗎𝖾𝗋 𝗉𝗋𝗈𝗇𝗈𝗆𝖾"


def test_exact_names_and_complete_aliases():
    for plain, expected in {
        "Ele/dele": PRONOUNS[0],
        "Ela/dela": PRONOUNS[1],
        "Valorant": VALORANT,
        "Recepcionista": "˗ˏˋ👋´ˎ˗ 𝖱𝖾𝖼𝖾𝗉𝖼𝗂𝗈𝗇𝗂𝗌𝗍𝖺",
        "Bump": "˗ˏˋ🚀´ˎ˗ 𝖡𝗎𝗆𝗉",
        "Call": "˗ˏˋ📞´ˎ˗ 𝖢𝖺𝗅𝗅",
        "Eventos": "˗ˏˋ🎉´ˎ˗ 𝖤𝗏𝖾𝗇𝗍𝗈𝗌",
        "Parcerias": "˗ˏˋ🤝´ˎ˗ 𝖯𝖺𝗋𝖼𝖾𝗋𝗂𝖺𝗌",
        "-18": "˗ˏˋ🍼´ˎ˗ -18",
        "+18": "˗ˏˋ🥃´ˎ˗ +18",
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


def test_game_decoration_is_only_removed_for_comparison():
    assert name_key(OLD_VALORANT) == name_key(VALORANT) == name_key("⊱ ۫ ׅ ✧  VALORANT") == "valorant"
    assert name_key("Staff " + VALORANT) != "valorant"
    assert name_key(VALORANT + " BR") != "valorant"
    assert styled_name(OLD_VALORANT, "🎮", game=True) == VALORANT
    assert styled_name("˗ˏˋ🎮´ˎ˗ 𝖢𝖲2", "🎮", game=True) == "⊱  ۫ ׅ ✧ CS2"
    assert styled_name("CS2", "🔔") == "˗ˏˋ🔔´ˎ˗ 𝖢𝖲2"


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
    for call in ctx.reply.await_args_list:
        assert card_text(call.kwargs["view"])
    assert "Tudo certo" in card_text(ctx.reply.return_value.edit.await_args.kwargs["view"])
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


async def old_pronouns(s):
    labels = [PRONOUNS[0].replace("🌹", "💬"), PRONOUNS[1].replace("🌷", "💬"), ANY_PRONOUN]
    roles = [await s.guild.create_role(label, discord.Permissions.none()) for label in labels]
    options = [{"label": r.name, "role_id": str(r.id)} for r in roles]
    panel = {**PRESETS[0], "channel_id": "10", "options": options}
    post = {"panel": panel, "version": "old", "layout": LAYOUT_VERSION, "message_id": 500}
    draft = deepcopy(panel)
    draft["message"] = "Pergunta em revisão"
    s.db.guild_cache[1]["self_roles"] = {"panels": [draft], "preset_version": 2, "posts": {"pronouns": post}}
    await s.channels[10].send(**public_message(s.cog, 1, post))
    s.guild.create_role.reset_mock()
    return roles


@pytest.mark.asyncio
async def test_pronouns_upgrade_only_removes_the_old_option_until_manual_sync():
    s = make_server()
    first, second, retired = await old_pronouns(s)
    msg = s.messages[500]
    custom_id = published_select(msg).custom_id
    await s.cog.on_ready()
    await s.cog.on_ready()
    msg.edit.assert_awaited_once()
    menu = published_select(msg)
    assert menu.custom_id == custom_id and menu.max_values == 2
    assert [o.value for o in menu.options] == [str(first.id), str(second.id)]
    s.guild.fetch_roles.assert_not_called()
    for role in (first, second, retired):
        role.edit.assert_not_called()
        role.delete.assert_not_called()
    member = Mock(spec=discord.Member, id=123, roles=[retired])
    interaction = NS(user=member, guild=s.guild, guild_id=1, channel_id=10, message=msg)
    with pytest.raises(PanelError):
        await msg.view.menu.apply(interaction, [str(retired.id)])
    member.remove_roles.assert_not_called()
    member.add_roles.assert_not_called()
    assert "Renomeados **2**" in await s.cog.sync_roles(s.guild)
    assert [first.name, second.name] == PRONOUNS
    assert [o.label for o in published_select(msg).options] == PRONOUNS
    assert [o.value for o in published_select(msg).options] == [str(first.id), str(second.id)]
    assert "Menus atualizados **0**" in await s.cog.sync_roles(s.guild)
    s.guild.create_role.assert_not_called()
    retired.edit.assert_not_called()
    retired.delete.assert_not_called()


@pytest.mark.asyncio
async def test_sync_prefers_the_original_flower_roles_even_before_the_menu_upgrade():
    s = make_server()
    copies = await old_pronouns(s)
    originals = [await s.guild.create_role(label, discord.Permissions.none()) for label in PRONOUNS]
    s.guild.create_role.reset_mock()
    expected = [{"label": r.name, "role_id": str(r.id)} for r in originals]
    assert prepare(s.cog, s.guild, s.cog.config(1), "pronouns", 10)[0]["options"] == expected
    assert "Reutilizados **2**" in await s.cog.sync_roles(s.guild)
    stored = s.db.guild_cache[1]["self_roles"]
    assert stored["panels"][0]["options"] == stored["posts"]["pronouns"]["panel"]["options"] == expected
    assert stored["panels"][0]["message"] == "Pergunta em revisão"
    msg = s.messages[500]
    assert card_text(msg.view) == "**Quais são seus pronomes?**"
    assert [(o.label, o.value) for o in published_select(msg).options] == [(r.name, str(r.id)) for r in originals]
    await s.cog.on_ready()
    await s.cog.sync_roles(s.guild)
    msg.edit.assert_awaited_once()
    s.guild.create_role.assert_not_called()
    for role in copies + originals:
        role.edit.assert_not_called()
        role.delete.assert_not_called()


def test_plain_pronoun_draft_keeps_custom_options_order_and_other_panels():
    s = make_server()
    panel = {**PRESETS[0], "options": ["Ela/dela", "Qualquer pronome", "Ele/dele", "Elu/delu"]}
    custom = {**panel, "id": "custom"}
    s.db.guild_cache[1]["self_roles"] = {"panels": [panel, custom], "preset_version": 2}
    first, second = s.cog.config(1)["panels"]
    assert [o["label"] for o in first["options"]] == [PRONOUNS[1], PRONOUNS[0], "Elu/delu"]
    assert [o["label"] for o in second["options"]] == custom["options"]


@pytest.mark.asyncio
async def test_sync_persists_removal_even_if_both_flowers_are_already_linked():
    s = make_server()
    labels = [*PRONOUNS, "Qualquer pronome"]
    roles = [await s.guild.create_role(label, discord.Permissions.none()) for label in labels]
    options = [{"label": r.name, "role_id": str(r.id)} for r in roles]
    s.db.guild_cache[1]["self_roles"] = {"panels": [{**PRESETS[0], "options": options}], "preset_version": 2}
    s.guild.create_role.reset_mock()
    await s.cog.sync_roles(s.guild)
    assert s.db.guild_cache[1]["self_roles"]["panels"][0]["options"] == options[:2]
    s.guild.create_role.assert_not_called()
    for role in roles:
        role.edit.assert_not_called()
        role.delete.assert_not_called()


@pytest.mark.asyncio
async def test_existing_game_roles_are_reused_for_all_twelve_options():
    s = make_server()
    games = [
        "Minecraft", "Roblox", "Valorant", "League of Legends", "Fortnite", "Grand Theft Auto",
        "Dead by Daylight", "Wild Rift", "Overwatch", "Wuthering Waves", "Genshin Impact", "Marvel Rivals",
    ]
    originals = [await s.guild.create_role("⊱  ۫ ׅ ✧ " + name, discord.Permissions.none()) for name in games]
    assert PRESETS[1]["options"] == [r.name for r in originals]
    s.guild.create_role.reset_mock()
    state = {"panels": panels_from([{**PRESETS[1], "options": games}]), "posts": {}}
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, "games", 10), False)
    assert [(o.label, o.value) for o in published_select(s.messages[500]).options] == [
        (r.name, str(r.id)) for r in originals
    ]
    assert "Reutilizados **12**" in await s.cog.sync_roles(s.guild)
    s.guild.create_role.assert_not_called()
    s.messages[500].edit.assert_not_called()
    for role in originals:
        role.edit.assert_not_called()


@pytest.mark.asyncio
async def test_publish_checks_discord_before_creating_a_game_missing_from_cache():
    s = make_server()
    original = await s.guild.create_role("⊱ ۫ ׅ ✧ Valorant", discord.Permissions.none())
    s.guild.roles.clear()  # O cargo só está na lista retornada por fetch_roles.
    s.guild.create_role.reset_mock()
    state = {"panels": panels_from([{**PRESETS[1], "options": [OLD_VALORANT, "CS2"]}]), "posts": {}}
    chosen = prepare(s.cog, s.guild, state, "games", 10)
    assert chosen[0]["options"][0] == {"label": VALORANT, "role_id": ""}
    s.guild.fetch_roles.assert_not_called()
    await publish(s.cog, s.guild, state, chosen, False)
    s.guild.fetch_roles.assert_awaited_once()
    s.guild.create_role.assert_awaited_once()
    assert s.guild.create_role.await_args.kwargs["name"] == "⊱  ۫ ׅ ✧ CS2"
    first, second = published_select(s.messages[500]).options
    assert (first.label, first.value) == (original.name, str(original.id))
    assert second.label == "⊱  ۫ ׅ ✧ CS2"
    assert "Reutilizados **2**" in await s.cog.sync_roles(s.guild)
    original.edit.assert_not_called()


@pytest.mark.asyncio
async def test_sync_relinks_a_published_game_copy_to_the_original_id_once():
    s = make_server()
    copy = await s.guild.create_role(OLD_VALORANT, discord.Permissions.none())
    state = {"panels": panels_from([{**PRESETS[1], "options": [OLD_VALORANT]}]), "posts": {}}
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, "games", 10), False)
    msg = s.messages[500]
    assert published_select(msg).options[0].value == str(copy.id)
    original = await s.guild.create_role(VALORANT, discord.Permissions.none())
    s.guild.create_role.reset_mock()
    await s.cog.on_ready()
    msg.edit.assert_not_called()
    preview = prepare(s.cog, s.guild, s.cog.config(1), "games", 10)
    expected = [{"label": VALORANT, "role_id": str(original.id)}]
    assert preview[0]["options"] == expected
    assert "Menus atualizados **1**" in await s.cog.sync_roles(s.guild)
    after = s.cog.config(1)
    assert after["posts"]["games"]["message_id"] == msg.id
    assert after["panels"][0]["options"] == after["posts"]["games"]["panel"]["options"] == expected
    option, = published_select(msg).options
    assert (option.label, option.value) == (original.name, str(original.id))
    member = Mock(spec=discord.Member, id=123, roles=[original])
    interaction = NS(guild=s.guild, guild_id=1, channel_id=10, user=member, message=msg)
    with pytest.raises(PanelError):
        await msg.view.menu.apply(interaction, [str(copy.id)])
    await msg.view.menu.apply(interaction, [option.value])
    member.remove_roles.assert_awaited_once()
    assert member.remove_roles.await_args.args == (original,)
    member.add_roles.assert_not_called()
    assert "Menus atualizados **0**" in await s.cog.sync_roles(s.guild)
    msg.edit.assert_awaited_once()
    s.guild.create_role.assert_not_called()
    for role in (original, copy):
        role.edit.assert_not_called()
        role.delete.assert_not_called()


@pytest.mark.asyncio
async def test_sync_renames_a_lone_legacy_game_in_place():
    s = make_server()
    legacy = await s.guild.create_role(OLD_VALORANT, discord.Permissions.none())
    panel = {**PRESETS[1], "id": "custom", "options": [OLD_VALORANT]}
    s.db.guild_cache[1]["self_roles"] = {"panels": [panel]}
    s.guild.create_role.reset_mock()
    assert "Renomeados **1**" in await s.cog.sync_roles(s.guild)
    assert s.cog.config(1)["panels"][0]["options"] == [{"label": VALORANT, "role_id": str(legacy.id)}]
    assert "Reutilizados **1**" in await s.cog.sync_roles(s.guild)
    legacy.edit.assert_awaited_once()
    s.guild.create_role.assert_not_called()


@pytest.mark.asyncio
async def test_game_with_channel_access_cannot_be_substituted_or_copied():
    s = make_server()
    original = await s.guild.create_role(VALORANT, discord.Permissions.none())
    s.channels[11].overwrites = {original: discord.PermissionOverwrite(view_channel=True)}
    s.db.guild_cache[1]["self_roles"] = {"panels": [{**PRESETS[1], "options": [OLD_VALORANT]}]}
    s.guild.create_role.reset_mock()
    with pytest.raises(PanelError):
        prepare(s.cog, s.guild, s.cog.config(1), "games", 10)
    assert "Pendências" in await s.cog.sync_roles(s.guild)
    assert not s.cog.config(1)["panels"][0]["options"][0]["role_id"]
    original.edit.assert_not_called()
    s.guild.create_role.assert_not_called()


@pytest.mark.asyncio
async def test_two_original_game_roles_require_an_explicit_id():
    s = make_server()
    originals = [await s.guild.create_role(VALORANT, discord.Permissions.none()) for _ in range(2)]
    s.db.guild_cache[1]["self_roles"] = {"panels": [{**PRESETS[1], "options": [OLD_VALORANT]}]}
    s.guild.create_role.reset_mock()
    with pytest.raises(PanelError, match="repetidos"):
        prepare(s.cog, s.guild, s.cog.config(1), "games", 10)
    assert "Pendências" in await s.cog.sync_roles(s.guild)
    assert not s.cog.config(1)["panels"][0]["options"][0]["role_id"]
    state = s.cog.config(1)
    state["panels"][0]["options"][0]["role_id"] = str(originals[1].id)
    await s.cog.save(1, state)
    assert "Reutilizados **1**" in await s.cog.sync_roles(s.guild)
    assert s.cog.config(1)["panels"][0]["options"][0]["role_id"] == str(originals[1].id)
    s.guild.create_role.assert_not_called()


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
    assert card_text(message.view) == "**Qual é o seu status de relacionamento?**"
    assert [o.label for o in message.view.menu.options] == [MARRIED, SINGLE]
    for option in message.view.menu.options:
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
    assert not s.messages and s.guild.create_role.await_count == 29
    assert all(call.kwargs["permissions"].value == 0 for call in s.guild.create_role.await_args_list)
    state = s.cog.config(1)
    assert state["panels"][4]["options"][0] == {"label": old.name, "role_id": str(old.id)}
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, None, 10), True)
    await s.cog.sync_roles(s.guild)
    assert len(s.roles) == 30 and len(s.messages) == 7
    for msg in s.messages.values():
        assert all(o.label == s.guild.get_role(int(o.value)).name for o in msg.view.menu.options)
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
    assert msg.view.menu.options[0].value == str(replacement.id)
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
async def test_five_live_messages_receive_new_placeholders_and_two_separate_drafts():
    s = make_server()
    state = {"panels": panels_from(PRESETS[:5]), "posts": {}}
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, None, 10), True)
    s.guild.fetch_roles.assert_awaited_once()
    s.guild.fetch_roles.reset_mock()
    raw = s.db.guild_cache[1]["self_roles"]
    raw.pop("preset_version")
    raw["panels"][1]["message"] = "Texto ainda não publicado"
    for msg in s.messages.values():
        published_select(msg).placeholder = "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘰 𝘴𝘦𝘶 𝘤𝘢𝘳𝘨𝘰"
    younger = await s.guild.create_role("˗ˏˋ🍼´ˎ˗ -18", discord.Permissions.none())
    older = await s.guild.create_role("˗ˏˋ🥃´ˎ˗ +18", discord.Permissions.none())
    bump = await s.guild.create_role("Bump", discord.Permissions.none())
    s.guild.create_role.reset_mock()
    assert [p["id"] for p in s.cog.config(1)["panels"]][-2:] == ["age", "pings"]
    assert len(raw["panels"]) == 5
    await s.cog.on_ready()
    s.guild.create_role.assert_not_called()
    s.guild.fetch_roles.assert_not_called()
    summary = await s.cog.sync_roles(s.guild)
    assert "Idade e Pings" in summary and "Pendências" not in summary
    assert "Menus atualizados **5**" in summary
    assert len(s.messages) == 5 and s.guild.create_role.await_count == 4
    assert raw["preset_version"] == 2
    assert raw["panels"][1]["message"] == "Texto ainda não publicado"
    assert card_text(s.messages[501].view) == "**Quais jogos você joga?**"
    age, pings = raw["panels"][-2:]
    assert age["options"] == [
        {"label": younger.name, "role_id": str(younger.id)},
        {"label": older.name, "role_id": str(older.id)},
    ]
    assert pings["options"][1] == {"label": "˗ˏˋ🚀´ˎ˗ 𝖡𝗎𝗆𝗉", "role_id": str(bump.id)}
    assert [o["label"] for o in pings["options"]] == PRESETS[6]["options"]
    younger.edit.assert_not_called()
    older.edit.assert_not_called()
    assert "Menus atualizados **0**" in await s.cog.sync_roles(s.guild)
    for key, post in state["posts"].items():
        msg = s.messages[post["message_id"]]
        msg.edit.assert_awaited_once()
        assert msg.edit.await_args.kwargs["embeds"] == []
        assert published_select(msg).placeholder == PLACEHOLDERS[key]
        msg.delete.assert_not_called()
    assert s.guild.create_role.await_count == 4
    state = s.cog.config(1)
    await publish(s.cog, s.guild, state, prepare(s.cog, s.guild, state, None, 10), True)
    assert len(s.messages) == 7 and len(s.roles) == 30
    for mid, key, limit in [(505, "age", 1), (506, "pings", 5)]:
        menu = s.messages[mid].view.menu
        assert menu.placeholder == PLACEHOLDERS[key] and menu.max_values == limit
        assert all(o.label == s.guild.get_role(int(o.value)).name for o in menu.options)


@pytest.mark.asyncio
async def test_channel_access_cannot_be_granted_through_an_age_role():
    s = make_server()
    older = await s.guild.create_role("+18", discord.Permissions.none())
    s.channels[10].overwrites = {older: discord.PermissionOverwrite(view_channel=True)}
    assert "Pendências" in await s.cog.sync_roles(s.guild)
    older.edit.assert_not_called()
    state = s.cog.config(1)
    assert state["panels"][5]["options"][1]["role_id"] == ""
    with pytest.raises(PanelError):
        prepare(s.cog, s.guild, state, "age", 10)
    assert len([r for r in s.roles.values() if name_key(r.name) == "+18"]) == 1


@pytest.mark.asyncio
async def test_migration_respects_existing_drafts_and_deliberate_removals():
    s = make_server()
    custom = {**PRESETS[5], "id": "years", "title": "Faixa", "options": ["−18", "+18"]}
    raw = {"panels": panels_from([*PRESETS[:5], custom])}
    s.db.guild_cache[1]["self_roles"] = raw
    state = s.cog.config(1)
    assert [p["id"] for p in state["panels"]][-2:] == ["years", "pings"]
    state["panels"].pop()
    await s.cog.save(1, state)
    assert s.cog.config(1)["panels"] == state["panels"]
    await s.cog.sync_roles(s.guild)
    assert len(s.cog.config(1)["panels"]) == 6


@pytest.mark.asyncio
async def test_publish_reuses_existing_names_and_does_not_run_bulk_sync():
    s = make_server()
    original = await s.guild.create_role(MARRIED, discord.Permissions.none())
    single = await s.guild.create_role("Solteiro(a)", discord.Permissions.none())
    state = s.cog.config(1)
    chosen = prepare(s.cog, s.guild, state, "relationship", 10)
    await publish(s.cog, s.guild, state, chosen, False)
    assert len(s.guild.roles) == 2
    options = s.messages[500].view.menu.options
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
    assert [opt.label for opt in msg.view.menu.options] == [MARRIED, SINGLE]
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
