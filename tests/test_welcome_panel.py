import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from cogs.welcome import WelcomeCog
from cogs.welcome.ui import WelcomeAdminView

pytestmark = pytest.mark.asyncio


def _panel(**config):
    guild = SimpleNamespace(id=42, name="Clube", member_count=12)
    collection = SimpleNamespace(find_one=AsyncMock(), update_one=AsyncMock())

    async def update_one(query, update, *, upsert):
        collection.find_one.return_value = update["$set"]

    collection.update_one.side_effect = update_one
    bot = SimpleNamespace(get_guild=lambda _: guild, settings_db=SimpleNamespace(coll=collection))
    cog = WelcomeCog(bot)
    cog._refresh_invite_cache_for_guild = AsyncMock()
    return WelcomeAdminView(cog, owner_id=7, guild_id=guild.id, config=config)


def _interaction():
    response = AsyncMock()
    response.is_done = lambda: False
    return SimpleNamespace(
        user=SimpleNamespace(id=7, guild_permissions=discord.Permissions(manage_guild=True)),
        guild=SimpleNamespace(id=42),
        response=response,
        followup=AsyncMock(),
    )


def _text(view):
    return "\n".join(
        item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay)
    )


def _buttons(view):
    return {item.label: item for item in view.walk_children() if isinstance(item, discord.ui.Button)}


async def _choose_channel(panel, channel_id, *, can_send=True):
    (picker,) = (item for item in panel.walk_children() if isinstance(item, discord.ui.ChannelSelect))
    interaction = _interaction()
    channel = Mock(spec=discord.TextChannel, id=channel_id)
    channel.permissions_for.return_value = discord.Permissions(
        view_channel=True,
        send_messages=can_send,
        embed_links=True,
    )
    picker.values[:] = [channel]
    await picker.callback(interaction)
    return interaction


async def _select(view, value):
    (menu,) = (
        item
        for item in view.walk_children()
        if isinstance(item, discord.ui.Select) and any(option.value == value for option in item.options)
    )
    menu.values[:] = [value]
    interaction = _interaction()
    await menu.callback(interaction)
    return interaction


async def test_first_channel_does_not_start_sending():
    panel = _panel(delete_on_leave_enabled=True, auto_role_ids=[13])
    assert "Ativar" not in _buttons(panel)
    assert "Editar texto" in _buttons(panel) and "Ver prévia" in _buttons(panel)
    assert "Components V2" not in _text(panel)
    await _choose_channel(panel, 123)
    assert not panel.config["enabled"]
    assert "<#123>" in _text(panel)
    assert "pausad" in _text(panel).lower()
    await _buttons(panel)["Ativar"].callback(_interaction())
    await asyncio.sleep(0)
    assert panel.config["enabled"]
    panel.cog._refresh_invite_cache_for_guild.assert_awaited_once()
    await _buttons(panel)["Pausar"].callback(_interaction())
    assert not panel.config["enabled"]
    assert panel.config["channel_id"] == 123
    assert panel.config["delete_on_leave_enabled"]
    assert panel.config["auto_role_ids"] == [13]


async def test_invalid_channel_does_not_replace_the_previous_one():
    panel = _panel(channel_id=123, enabled=True)
    await _buttons(panel)["Trocar canal"].callback(_interaction())
    interaction = await _choose_channel(panel, 456, can_send=False)
    error = interaction.response.send_message.call_args.kwargs
    assert error["ephemeral"] and "enviar mensagens" in _text(error["view"])
    panel.cog.db.coll.update_one.assert_not_awaited()
    assert panel.config["channel_id"] == 123
    await _select(panel, "clear")
    assert not panel.config["channel_id"] and not panel.config["enabled"]
    assert panel.screen == "home"


async def test_failed_activation_does_not_refresh_invites():
    panel = _panel(channel_id=123)
    panel.cog._save_config = AsyncMock(return_value=False)
    await _buttons(panel)["Ativar"].callback(_interaction())
    assert "Não consegui salvar" in _text(panel)
    assert "Ativar" in _buttons(panel)
    panel.cog._refresh_invite_cache_for_guild.assert_not_called()


@pytest.mark.parametrize("mode", ["components_v2", "normal", "embed"])
async def test_edit_and_preview_from_home(mode):
    panel = _panel(render_mode=mode, channel_id=123)
    interaction = _interaction()
    await _buttons(panel)["Editar texto"].callback(interaction)
    modal = interaction.response.send_modal.call_args.args[0]
    field = modal.description_input if mode == "embed" else modal.body_input
    field._refresh_state(interaction, {"value": "Oi, {membro}!"})
    modal.title_input._refresh_state(interaction, {"value": ""})
    await modal.on_submit(_interaction())
    assert panel.screen == "home"
    preview = _interaction()
    await _buttons(panel)["Ver prévia"].callback(preview)
    payload = preview.followup.send.call_args.kwargs
    assert payload["ephemeral"] and payload["allowed_mentions"].to_dict()["parse"] == []
    if mode == "embed":
        text = payload["embed"].description
    elif mode == "normal":
        text = payload["content"]
    else:
        text = _text(payload["view"])
    assert text.splitlines()[0] == "Oi, novo membro!"
    assert not panel.config["enabled"]


async def test_more_options_and_back():
    panel = _panel(channel_id=123, enabled=True)
    for screen in ("dm", "roles", "special", "webhook", "leave", "message"):
        await _select(panel, screen)
        assert panel.screen == screen
        if screen == "message":
            for subpage in ("visual", "variables", "presets", "variants"):
                await _select(panel, subpage)
                assert panel.screen == subpage
                await _buttons(panel)["Voltar"].callback(_interaction())
                assert panel.screen == "message"
        await _buttons(panel)["Voltar"].callback(_interaction())
        assert panel.screen == "home"
    panel.cog.db.coll.update_one.assert_not_awaited()


async def test_variant_can_be_created_and_previewed_from_the_editor():
    panel = _panel()
    await _select(panel, "message")
    await _select(panel, "variants")
    interaction = await _select(panel, "create")
    modal = interaction.response.send_modal.call_args.args[0]
    await modal.on_submit(_interaction())
    assert panel.config["variants"][0]["id"] == panel.selected_variant_id
    await panel.update_variant(
        panel.selected_variant_id, {"public": {"body": "Oi, pessoal!"}, "enabled": False}, ""
    )
    preview = _interaction()
    await _buttons(panel)["Ver prévia"].callback(preview)
    payload = preview.followup.send.call_args.kwargs
    assert payload["ephemeral"] and "Oi, pessoal!" in _text(payload["view"])
    await _buttons(panel)["Voltar"].callback(_interaction())
    assert panel.screen == "variants"


async def test_only_the_admin_who_opened_the_panel_can_use_it():
    panel = _panel()
    interaction = _interaction()
    assert await panel.interaction_check(interaction)
    interaction.user.id = 8
    assert not await panel.interaction_check(interaction)
    interaction.user.id = 7
    interaction.user.guild_permissions = discord.Permissions.none()
    assert not await panel.interaction_check(interaction)
    assert all(call.kwargs["ephemeral"] for call in interaction.response.send_message.call_args_list)


async def test_command_can_open_panel_without_replying_to_the_original_message():
    bot = SimpleNamespace()
    cog = WelcomeCog(bot)
    interaction = _interaction()
    missing_message = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "gone")
    ctx = SimpleNamespace(
        guild=interaction.guild,
        channel=SimpleNamespace(id=3),
        author=interaction.user,
        message=AsyncMock(),
        reply=AsyncMock(side_effect=missing_message),
        send=AsyncMock(),
    )
    await cog.welcome_panel.callback(cog, ctx)
    kwargs = ctx.send.call_args.kwargs
    assert "content" not in kwargs
    with discord.http.handle_message_parameters(**kwargs) as params:
        assert params.payload["components"][0]["type"] == discord.ComponentType.container.value
        assert params.payload["allowed_mentions"]["parse"] == []
    panel = kwargs["view"]
    await _buttons(panel)["Fechar"].callback(_interaction())
    ctx.message.delete.assert_awaited_once()
    ctx.send.return_value.delete.assert_awaited_once()


async def test_private_text_is_only_visible_in_the_ephemeral_preview():
    panel = _panel(dm_enabled=True, dm={"body": "Mensagem só para você."}, dm_render_mode="normal")
    await _select(panel, "dm")
    assert "Mensagem só para você." not in _text(panel)
    preview = _interaction()
    await _buttons(panel)["Ver prévia"].callback(preview)
    payload = preview.followup.send.call_args.kwargs
    assert payload["ephemeral"]
    assert "Mensagem só para você." in payload["content"]
    panel.cog.db.coll.update_one.assert_not_awaited()


async def test_model_and_plain_text_survive_switching_format():
    panel = _panel(render_mode="normal", public={"title": "", "body": "Oi, {membro}!"})
    await _select(panel, "message")

    async def change_mode(mode):
        interaction = await _select(panel, "change_mode")
        modal = interaction.response.send_modal.call_args.args[0]
        modal.mode_group._handle_submit(interaction, {"value": mode}, {})
        await modal.on_submit(_interaction())

    await change_mode("embed")
    await _select(panel, "presets")
    await _select(panel, "gamer")
    assert panel.screen == "message"
    assert "party" in panel.config["embed"]["title"]
    await change_mode("normal")
    assert panel.config["public"]["body"] == "Oi, {membro}!"
    assert panel.config["public"]["title"] == ""
    await _buttons(panel)["Voltar"].callback(_interaction())
    assert panel.screen == "home"


async def test_leave_policy_does_not_change_activation_or_channel():
    panel = _panel(channel_id=123, enabled=True)
    await _select(panel, "leave")
    for choice in ("delete", "keep"):
        await _select(panel, choice)
        assert panel.config["delete_on_leave_enabled"] is (choice == "delete")
        assert panel.config["enabled"]
        assert panel.config["channel_id"] == 123


async def test_channel_change_preserves_activation():
    panel = _panel(channel_id=123, enabled=True)
    await _buttons(panel)["Trocar canal"].callback(_interaction())
    await _choose_channel(panel, 456)
    assert panel.screen == "home" and not panel.screen_history
    assert panel.config["enabled"]
    assert "<#456>" in _text(panel) and "<#123>" not in _text(panel)
