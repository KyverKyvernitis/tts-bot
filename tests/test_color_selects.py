from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from cogs.color_roles import (
    ColorRolesCog,
    _ColorPublicPanelView,
    _deepcopy_default_config,
)

pytestmark = pytest.mark.asyncio
PLACEHOLDER = "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘶𝘢 𝘤𝘰𝘳"


@pytest.fixture
def colors():
    cfg = _deepcopy_default_config()
    cfg.update(enabled=True, channel_id=11, message_ids=[101, 102, 103])
    db = NS(get_color_roles_config=lambda _: deepcopy(cfg), guild_cache={1: {}})
    bot = NS(settings_db=db, user=NS(id=42), add_view=Mock(), get_guild=lambda _: None, guilds=[], is_ready=lambda: False)
    return ColorRolesCog(bot), cfg


async def test_each_existing_palette_has_only_one_persistent_select(colors):
    cog, config = colors
    await cog.cog_load()
    await cog._restore_public_panel_views()
    assert cog.bot.add_view.call_count == 3
    for index, call in enumerate(cog.bot.add_view.call_args_list):
        (view,) = call.args
        assert call.kwargs["message_id"] == config["message_ids"][index]
        assert view.is_persistent()
        menu, = view.children
        assert isinstance(menu, discord.ui.Select)
        assert not menu.disabled and menu.max_values == menu.min_values == 1
        assert menu.placeholder == PLACEHOLDER
        assert len(menu.options) == 10
        for position, option in enumerate(menu.options, 1):
            slot = str(index * 10 + position)
            assert option.value == slot
            assert option.label == f"{position}. {config['slots'][slot]['name']}"


async def test_selection_uses_real_slot_after_reorder(colors):
    cog, config = colors
    config["panel_layout"] = [{"id": "edit", "slots": [25, 4, 11]}]
    config["slots"]["25"]["name"] = "Rosa bebê"
    payload = cog._public_message_kwargs(1, 1)
    assert set(payload) == {"file", "view"}
    assert payload["file"].filename == "colors-1.png"
    menu, = payload["view"].children
    assert [(o.label, o.value) for o in menu.options] == [
        ("1. Rosa bebê", "25"), ("2. Azul escuro", "4"), ("3. Vermelho", "11"),
    ]
    cog._handle_public_pick = AsyncMock()
    interaction = NS(guild_id=1, response=NS(is_done=lambda: False, send_message=AsyncMock()))
    menu._values = ["25"]
    await menu.callback(interaction)
    cog._handle_public_pick.assert_awaited_once_with(interaction, 25)
    for menu._values in ([], ["20"], ["25", "4"], ["x"]):
        await menu.callback(interaction)
    assert cog._handle_public_pick.await_count == 1
    config["enabled"] = False
    assert _ColorPublicPanelView(cog, 1, 1).children[0].disabled


async def test_upgrade_reuses_attachments_and_skips_other_messages(colors):
    cog, config = colors
    def message(component, author=42, placeholder=None):
        child = NS(custom_id=component, placeholder=placeholder)
        return NS(author=NS(id=author), components=[NS(children=[child])], edit=AsyncMock())
    messages = {
        101: message("color:pick:1:4"), 102: message("color:select:1:2", placeholder=PLACEHOLDER),
        103: message("color:pick:1:26", 88),
    }
    channel = NS(fetch_message=AsyncMock(side_effect=messages.get))
    guild = NS(id=1, get_channel_or_thread=lambda _: channel)
    cog._make_block_image = Mock(side_effect=AssertionError("A migração não gera uma imagem"))
    await cog._upgrade_color_selects(guild)
    await cog._upgrade_color_selects(guild)
    messages[101].edit.assert_awaited_once()
    args = messages[101].edit.await_args.kwargs
    assert list(args) == ["view"]
    assert isinstance(args["view"].children[0], discord.ui.Select)
    assert args["view"].children[0].placeholder == PLACEHOLDER
    messages[102].edit.assert_not_awaited()
    messages[103].edit.assert_not_awaited()
    assert config["message_ids"] == [101, 102, 103]


async def test_old_select_changes_only_its_view_on_reload(colors):
    cog, config = colors
    child = NS(custom_id="color:select:1:1", placeholder="❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘰 𝘴𝘦𝘶 𝘤𝘢𝘳𝘨𝘰")
    msg = NS(author=cog.bot.user, components=[NS(children=[child])], edit=AsyncMock())
    config["message_ids"] = [101]
    channel = NS(fetch_message=AsyncMock(return_value=msg))
    cog.bot.guilds = [NS(id=1, get_channel_or_thread=lambda _: channel)]
    cog.bot.is_ready = lambda: True
    cog._make_block_image = Mock(side_effect=AssertionError("O PNG não pode ser recriado"))
    await cog.cog_load()
    await cog.on_ready()
    msg.edit.assert_awaited_once()
    assert set(msg.edit.await_args.kwargs) == {"view"}
    menu, = msg.edit.await_args.kwargs["view"].children
    assert menu.placeholder == PLACEHOLDER and menu.custom_id == child.custom_id


async def test_color_switch_toggle_and_stale_panels(colors):
    cog, config = colors
    roles = []
    for rid, number in [(501, 1), (502, 15)]:
        role = Mock(id=rid, is_default=lambda: False)
        role.name = config["slots"][str(number)]["name"]
        role.__ge__ = Mock(return_value=False)
        config["slots"][str(number)]["role_id"] = rid
        roles.append(role)
    cog.bot.dispatch = Mock()
    guild = NS(id=1, name="Servidor", me=NS(top_role=object()), get_role=lambda rid: next((r for r in roles if r.id == rid), None))
    member = Mock(spec=discord.Member, id=77, mention="<@77>", roles=[roles[0]], guild=guild, display_name="Pessoa")
    interaction = NS(user=member, guild=guild, message=NS(id=102),
                     response=NS(is_done=lambda: True), followup=NS(send=AsyncMock()))
    await cog._handle_public_pick(interaction, 1)
    member.remove_roles.assert_not_awaited()
    await cog._handle_public_pick(interaction, 15)
    assert member.remove_roles.await_args.args == (roles[0],)
    assert member.add_roles.await_args.args == (roles[1],)
    assert cog.bot.dispatch.call_args.args[:2] == ("member_color_changed", member)
    member.roles = [roles[1]]
    await cog._handle_public_pick(interaction, 15)
    assert member.remove_roles.await_args.args == (roles[1],)
    assert member.add_roles.await_count == 1
    cog.bot.dispatch.assert_called_with("member_color_changed", member, None)
    interaction.message.id = 999
    await cog._handle_public_pick(interaction, 15)
    assert member.remove_roles.await_count == 2
    assert all(call.kwargs["ephemeral"] for call in interaction.followup.send.await_args_list)


async def test_enabling_published_palettes_does_not_reupload_the_png(colors):
    cog, cfg = colors
    messages = {mid: NS(edit=AsyncMock()) for mid in cfg["message_ids"]}
    channel = NS(fetch_message=AsyncMock(side_effect=messages.get))
    cog.bot.get_channel = Mock(return_value=channel)
    cog._make_block_image = Mock(side_effect=AssertionError("A imagem já foi enviada"))
    await cog._refresh_public_panel_messages(1, components_only=True)
    for message in messages.values():
        assert set(message.edit.await_args.kwargs) == {"view"}
        assert not message.edit.await_args.kwargs["view"].children[0].disabled


async def test_switching_colors_preserves_a_registration_role_with_the_same_name(colors):
    cog, cfg = colors
    cfg["slots"]["1"]["role_id"] = 301
    profile, color = [NS(id=rid, name="Vermelho escuro", is_default=lambda: False) for rid in (300, 301)]
    cog.db.guild_cache[1]["self_roles"] = {"posts": {"teams": {"panel": {"options": [{"role_id": "300"}]}}}}
    assert cog._member_color_roles(NS(id=1), NS(roles=[profile, color])) == [color]
