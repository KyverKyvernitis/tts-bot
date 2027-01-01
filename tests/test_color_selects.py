from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace as NS
from unicodedata import normalize
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.http import handle_message_parameters
from PIL import Image, ImageDraw

from cogs.color_roles import (
    COLOR_STAR_PATH,
    ColorRolesCog,
    _AddOptionButton,
    _BlockSlotSelect,
    _color_star_png,
    _ColorPublicPanelView,
    _ColorRoleLinkModal,
    _ColorSlotEditModal,
    _ColorTemplatesEditModal,
    _ColorUnifiedEditView,
    _ConfirmActionView,
    _deepcopy_default_config,
    _RemoveOptionButton,
)
from cogs.tts.interface.application_emojis import emoji_name

pytestmark = pytest.mark.asyncio
PLACEHOLDER = "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘶𝘢 𝘤𝘰𝘳"


def attachment(filename, aid=200):
    return discord.Attachment(
        data={"id": str(aid), "filename": filename, "size": 2048, "url": "https://example.org/p.png",
              "proxy_url": "https://example.org/p.png", "content_type": "image/png"},
        state=NS(http=Mock()),
    )


def assert_palette(view, filename):
    assert isinstance(view, discord.ui.LayoutView)
    assert view.menu.view is view
    card, = view.to_components()
    assert card["type"] == 17 and card.get("accent_color") is None
    gallery, row = card["components"]
    assert gallery["type"] == 12 and row["type"] == 1
    image, = gallery["items"]
    assert image["media"]["url"] == f"attachment://{filename}"
    assert "description" not in image
    select, = row["components"]
    assert select["type"] == 3 and select["placeholder"] == PLACEHOLDER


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
        assert_palette(view, f"colors-{index + 1}.png")
        menu = view.menu
        assert isinstance(menu, discord.ui.Select)
        assert not menu.disabled and menu.max_values == menu.min_values == 1
        assert menu.placeholder == PLACEHOLDER
        assert len(menu.options) == 10
        for position, option in enumerate(menu.options, 1):
            slot = str(index * 10 + position)
            assert option.value == slot
            assert option.label == f"{slot}. {config['slots'][slot]['name']}"


@pytest.mark.parametrize("color", ["#000000", "#ffffff", "#8217e3", "#8b0000", "#1f1f1f"])
async def test_recolored_star_preserves_every_alpha_value_and_has_no_outline(color):
    data = _color_star_png(color)
    assert len(data) < 256 * 1024
    with Image.open(COLOR_STAR_PATH) as original, Image.open(BytesIO(data)) as image:
        assert (image.format, image.size, image.mode) == ("PNG", (128, 128), "RGBA")
        assert image.getchannel("A").tobytes() == original.getchannel("A").tobytes()
        assert image.getpixel((31, 31))[3] == 0
        assert image.getpixel((64, 64)) == (*bytes.fromhex(color[1:]), 255)
        assert image.convert("RGB").getextrema() == tuple((v, v) for v in bytes.fromhex(color[1:]))


@pytest.fixture
def published_colors(colors):
    cog, cfg = colors
    cfg.update(panel_layout=[{"slots": [25, 4]}, {"slots": [11]}], message_ids=[101, 102])
    cfg["slots"]["25"]["role_id"] = 700
    cfg["slots"]["4"]["role_hex"] = "#620A33"
    role = NS(id=700, colour=discord.Colour(0x620A33))
    messages, remote = {}, []
    channel = NS(fetch_message=AsyncMock(side_effect=messages.get))
    guild = NS(id=1, get_channel_or_thread=lambda _: channel, get_role=lambda rid: role if rid == role.id else None)
    role.guild = guild
    cog.bot.guilds = [guild]
    cog.bot.get_guild = lambda gid: guild if gid == 1 else None
    cog.bot.get_channel = lambda _: channel

    def create(*, name, image):
        emoji = NS(name=name, id=5000 + len(remote), image=image)
        remote.append(emoji)
        return emoji

    cog.bot.fetch_application_emojis = AsyncMock(side_effect=lambda: remote.copy())
    cog.bot.create_application_emoji = AsyncMock(side_effect=create)

    for index, mid in enumerate(cfg["message_ids"], 1):
        def update(*, view, mid=mid, **kwargs):
            messages[mid].components = [discord.components._component_factory(c) for c in view.to_components()]

        messages[mid] = NS(id=mid, author=cog.bot.user, edit=AsyncMock(side_effect=update),
                           attachments=[attachment(f"colors-{index}.png")])
        update(view=_ColorPublicPanelView(cog, 1, index))
    yield cog, messages, remote, role
    cog.cog_unload()


async def test_startup_replaces_both_dot_versions_with_stars_on_published_menus(published_colors):
    cog, messages, remote, _ = published_colors
    cfg = cog._get_config(1)
    cfg["slots"]["11"]["role_hex"] = "#ffd700"
    cog.db.get_color_roles_config = lambda _: cfg
    for index, asset in enumerate(("#620a33:solid", "#ffd700"), 1):
        old = NS(name=emoji_name("oskcolor", asset), id=4000 + index)
        remote.append(old)
        view = _ColorPublicPanelView(cog, 1, index)
        for option in view.menu.options:
            option.emoji = discord.PartialEmoji(name=old.name, id=old.id)
        messages[100 + index].components = [discord.components._component_factory(c) for c in view.to_components()]

    await cog.on_ready()
    await cog._color_emojis._task
    assert cog.bot.create_application_emoji.await_count == 2
    for mid, star, slots in [(101, remote[2], ["25", "4"]), (102, remote[3], ["11"])]:
        messages[mid].edit.assert_awaited_once()
        args = messages[mid].edit.await_args.kwargs
        assert args["attachments"] == messages[mid].attachments
        assert [(o.value, o.emoji.id) for o in args["view"].menu.options] == [(slot, star.id) for slot in slots]
        with Image.open(BytesIO(star.image)) as image, Image.open(COLOR_STAR_PATH) as original:
            assert image.getchannel("A").tobytes() == original.getchannel("A").tobytes()


async def test_published_selects_reuse_application_emojis_across_slots_and_restarts(published_colors):
    cog, messages, remote, _ = published_colors
    cog._make_block_image = Mock(side_effect=AssertionError("O PNG original deve ser mantido"))
    await cog.on_ready()
    await cog._color_emojis._task
    assert len(remote) == 2
    with Image.open(BytesIO(remote[0].image)) as image:
        assert image.getpixel((64, 64)) == (0x62, 0x0A, 0x33, 255)
    for index, msg in enumerate(messages.values(), 1):
        msg.edit.assert_awaited_once()
        args = msg.edit.await_args.kwargs
        assert args["attachments"] == msg.attachments
        assert_palette(args["view"], f"colors-{index}.png")
        with handle_message_parameters(**args) as data:
            assert not data.files
            options = data.payload["components"][0]["components"][1]["components"][0]["options"]
            assert all(int(o["emoji"]["id"]) == remote[index - 1].id for o in options)
    options = messages[101].edit.await_args.kwargs["view"].menu.options
    assert [(o.label, o.value) for o in options] == [("1. Rosa claro", "25"), ("2. Azul escuro", "4")]
    assert messages[102].edit.await_args.kwargs["view"].menu.options[0].label == "3. Vermelho"
    cog.cog_unload()
    restarted = ColorRolesCog(cog.bot)
    await restarted.on_ready()
    await restarted._color_emojis._task
    assert cog.bot.fetch_application_emojis.await_count == 2
    assert cog.bot.create_application_emoji.await_count == 2
    for msg in messages.values():
        msg.edit.assert_awaited_once()
    restarted.cog_unload()


async def test_startup_shares_emojis_between_guilds_and_ignores_unpublished_palettes(published_colors):
    cog, messages, remote, _ = published_colors
    first = cog._get_config(1)
    second = _deepcopy_default_config()
    second.update(enabled=True, channel_id=22, message_ids=[201], panel_layout=[{"slots": [11, 30]}])
    cog.db.get_color_roles_config = {1: first, 2: second}.get
    second_panel = _ColorPublicPanelView(cog, 2, 1)
    other = NS(id=201, author=cog.bot.user, edit=AsyncMock(), attachments=[attachment("colors-1.png")],
               components=[discord.components._component_factory(c) for c in second_panel.to_components()])
    channel = NS(fetch_message=AsyncMock(return_value=other))
    cog.bot.guilds.extend([NS(id=2, get_channel_or_thread=lambda _: channel),
                           NS(id=3, get_channel_or_thread=lambda _: None)])
    cog.bot.get_guild = {guild.id: guild for guild in cog.bot.guilds}.get
    await cog.on_ready()
    await cog._color_emojis._task
    cog.bot.fetch_application_emojis.assert_awaited_once()
    assert len(remote) == 3
    red = messages[102].edit.await_args.kwargs["view"].menu.options[0]
    shared, white = other.edit.await_args.kwargs["view"].menu.options
    assert red.emoji == shared.emoji and white.emoji != shared.emoji
    assert red.label == "3. Vermelho" and shared.label == "1. Vermelho"


async def test_role_color_change_refreshes_only_its_panel_and_open_editor(published_colors):
    cog, messages, remote, role = published_colors
    await cog.on_ready()
    await cog._color_emojis._task
    for msg in messages.values():
        msg.edit.reset_mock()
    editor = _ColorUnifiedEditView(cog, guild_id=1, owner_id=7)
    editor.message = NS(edit=AsyncMock())
    cog._color_editors.add(editor)
    before = NS(colour=role.colour)
    await cog.on_guild_role_update(before, role)
    messages[101].edit.assert_not_awaited()
    role.colour = discord.Colour(0x2A8BEC)
    await cog.on_guild_role_update(before, role)
    await cog._color_emojis._task
    assert len(remote) == 3
    messages[102].edit.assert_not_awaited()
    menu = messages[101].edit.await_args.kwargs["view"].menu
    editor_menu = next(m for m in editor.walk_children() if isinstance(m, _BlockSlotSelect))
    for select in (menu, editor_menu):
        assert [o.emoji.id for o in select.options] == [remote[2].id, remote[0].id]
        assert [o.value for o in select.options] == ["25", "4"]
    assert editor_menu.options[0].default
    with Image.open(BytesIO(remote[2].image)) as image:
        assert image.getpixel((64, 64)) == (42, 139, 236, 255)


async def test_application_emoji_limit_keeps_text_select_and_schedules_retry(published_colors):
    cog, messages, remote, _ = published_colors
    cog.bot.create_application_emoji.side_effect = discord.Forbidden(
        NS(status=403, reason="Forbidden"), {"message": "Forbidden", "code": 50013},
    )
    await cog.on_ready()
    await cog._color_emojis._task
    assert not remote
    cog.bot.create_application_emoji.assert_awaited_once()
    assert cog._color_emojis._retry_handle is not None
    for msg in messages.values():
        msg.edit.assert_not_awaited()
    menu = _ColorPublicPanelView(cog, 1, 1).menu
    assert not menu.disabled and all(o.emoji is None for o in menu.options)
    assert [o.value for o in menu.options] == ["25", "4"]


@pytest.mark.parametrize("panels", [
    [list(range(1, 11)), list(range(11, 21)), list(range(21, 31))],
    [[25, 4, 16], [11, 2], [30, 5, 7]],
])
async def test_numbering_matches_image_select_and_editor_without_changing_slot_ids(colors, panels, monkeypatch):
    cog, config = colors
    config["panel_layout"] = [{"id": str(i), "slots": slots} for i, slots in enumerate(panels)]
    editor = _ColorUnifiedEditView(cog, guild_id=1, owner_id=7)
    drawn = []
    original = ImageDraw.ImageDraw.text

    def record(draw, xy, text, **kwargs):
        if kwargs.get("fill") != (0, 0, 0, 190) and text.endswith("."):
            drawn.append((xy, normalize("NFKC", text)))
        return original(draw, xy, text, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    start = 1
    for index, slots in enumerate(panels, 1):
        drawn.clear()
        payload = cog._public_message_kwargs(1, index)
        assert drawn == [
            ((18 if offset % 2 == 0 else 465, 10 + offset // 2 * 65), f"{start + offset}.")
            for offset in range(len(slots))
        ]
        editor.selected_slots[index] = slots[0]
        for menu in (payload["view"].menu, _BlockSlotSelect(editor, index)):
            assert [(o.label, o.value) for o in menu.options] == [
                (f"{position}. {config['slots'][str(slot)]['name']}", str(slot))
                for position, slot in enumerate(slots, start)
            ]
        assert f"**Opção:** {start}" in editor._slot_editor_lines(index)
        for modal in (_ColorRoleLinkModal, _ColorSlotEditModal):
            assert modal(editor, index, slots[0]).title.endswith(f"opção {start}")
        start += len(slots)


async def test_adding_and_removing_a_color_renumbers_only_affected_messages(colors):
    cog, cfg = colors
    cfg["panel_layout"] = [{"slots": [30, 5]}, {"slots": [7, 2]}, {"slots": [4]}]
    cog.db.set_color_roles_config = AsyncMock(side_effect=lambda gid, updated: cfg.update(updated))
    messages = {mid: NS(author=cog.bot.user, edit=AsyncMock()) for mid in cfg["message_ids"]}
    channel = NS(fetch_message=AsyncMock(side_effect=messages.get))
    cog.bot.get_channel = Mock(return_value=channel)
    editor = _ColorUnifiedEditView(cog, guild_id=1, owner_id=7)
    editor.active_block = 2
    interaction = NS(user=NS(id=7), message=None, response=NS(
        defer=AsyncMock(), is_done=lambda: True, send_message=AsyncMock(),
    ))
    for action, expected in [(_AddOptionButton, "6. Azul escuro"), (_RemoveOptionButton, "5. Azul escuro")]:
        await action(editor, 2).callback(interaction)
        if action is _RemoveOptionButton:
            await interaction.response.send_message.await_args.kwargs["view"].action()
        messages[101].edit.assert_not_awaited()
        for mid in (102, 103):
            messages[mid].edit.assert_awaited_once()
            args = messages[mid].edit.await_args.kwargs
            assert_palette(args["view"], args["attachments"][0].filename)
            if mid == 103:
                option, = args["view"].menu.options
                assert (option.label, option.value) == (expected, "4")
            messages[mid].edit.reset_mock()


async def test_selection_uses_real_slot_after_reorder(colors):
    cog, config = colors
    config["panel_layout"] = [{"id": "edit", "slots": [25, 4, 11]}]
    config["slots"]["25"]["name"] = "Rosa bebê"
    payload = cog._public_message_kwargs(1, 1)
    assert set(payload) == {"file", "view"}
    assert payload["file"].filename == "colors-1.png"
    assert_palette(payload["view"], payload["file"].filename)
    menu = payload["view"].menu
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
    assert _ColorPublicPanelView(cog, 1, 1).menu.disabled


async def test_upgrade_reuses_attachments_and_skips_other_messages(colors):
    cog, config = colors
    def message(component, author=42, placeholder=None):
        child = NS(custom_id=component, placeholder=placeholder)
        return NS(author=NS(id=author), components=[NS(children=[child])], edit=AsyncMock(),
                  attachments=[attachment("paleta-antiga.png")])
    messages = {
        101: message("color:pick:1:4"), 102: message("color:select:1:2", placeholder=PLACEHOLDER),
        103: message("color:pick:1:26", 88),
    }
    messages[102].components[0].children[0].options = _ColorPublicPanelView(cog, 1, 2).menu.options
    channel = NS(fetch_message=AsyncMock(side_effect=messages.get))
    guild = NS(id=1, get_channel_or_thread=lambda _: channel)
    cog._make_block_image = Mock(side_effect=AssertionError("A migração não gera uma imagem"))
    await cog._upgrade_color_selects(guild)
    await cog._upgrade_color_selects(guild)
    for mid in (101, 102):
        msg = messages[mid]
        msg.edit.assert_awaited_once()
        args = msg.edit.await_args.kwargs
        assert_palette(args["view"], "paleta-antiga.png")
        assert args["attachments"] == msg.attachments
        with handle_message_parameters(**args) as data:
            assert data.payload["flags"] & (1 << 15)
            assert not data.files and not data.multipart
            assert data.payload["embeds"] == [] and data.payload["content"] is None
            assert data.payload["attachments"][0]["id"] == msg.attachments[0].id
    messages[103].edit.assert_not_awaited()
    assert config["message_ids"] == [101, 102, 103]


async def test_old_palettes_lose_alt_and_only_renumbered_images_are_replaced_once(colors):
    cog, cfg = colors
    messages = {}
    for index, mid in enumerate(cfg["message_ids"], 1):
        card, = _ColorPublicPanelView(cog, 1, index).to_components()
        gallery, row = card["components"]
        gallery["items"][0]["description"] = f"Paleta de cores {index}"
        for number, option in enumerate(row["components"][0]["options"], 1):
            option["label"] = f"{number}. {option['label'].split('. ', 1)[1]}"
        messages[mid] = NS(id=mid, author=cog.bot.user, edit=AsyncMock(),
                           components=[discord.components._component_factory(card)],
                           attachments=[attachment(f"colors-{index}.png")])
    channel = NS(fetch_message=AsyncMock(side_effect=messages.get))
    guild = NS(id=1, get_channel_or_thread=lambda _: channel)
    await cog._upgrade_color_selects(guild)
    for index, msg in enumerate(messages.values(), 1):
        msg.edit.assert_awaited_once()
        args = msg.edit.await_args.kwargs
        assert_palette(args["view"], f"colors-{index}.png")
        first = args["view"].menu.options[0]
        assert first.label.startswith(f"{1 + 10 * (index - 1)}. ")
        with handle_message_parameters(**args) as data:
            if index == 1:
                assert args["attachments"] == msg.attachments and not data.files
            else:
                assert len(data.files) == 1 and data.files[0].filename == f"colors-{index}.png"
        msg.components = [discord.components._component_factory(c) for c in args["view"].to_components()]
    await ColorRolesCog(cog.bot)._upgrade_color_selects(guild)
    for msg in messages.values():
        msg.edit.assert_awaited_once()


async def test_old_select_changes_only_its_view_on_reload(colors):
    cog, config = colors
    child = NS(custom_id="color:select:1:1", placeholder="❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘰 𝘴𝘦𝘶 𝘤𝘢𝘳𝘨𝘰")
    msg = NS(author=cog.bot.user, components=[NS(children=[child])], edit=AsyncMock(),
             attachments=[attachment("colors-1.png")])
    config["message_ids"] = [101]
    channel = NS(fetch_message=AsyncMock(return_value=msg))
    cog.bot.guilds = [NS(id=1, get_channel_or_thread=lambda _: channel)]
    cog.bot.is_ready = lambda: True
    cog._make_block_image = Mock(side_effect=AssertionError("O PNG não pode ser recriado"))
    await cog.cog_load()
    await cog.on_ready()
    msg.edit.assert_awaited_once()
    assert_palette(msg.edit.await_args.kwargs["view"], "colors-1.png")
    menu = msg.edit.await_args.kwargs["view"].menu
    assert menu.placeholder == PLACEHOLDER and menu.custom_id == child.custom_id


async def test_color_switch_toggle_and_stale_panels(colors):
    cog, config = colors
    config["panel_layout"] = [{"slots": [1, 3, 4]}, {"slots": [15, 2]}, {"slots": [30]}]
    config["templates"]["switch"] = "{numero}. {cor_adicionada}"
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
    confirmation = interaction.followup.send.await_args.kwargs["view"]
    assert confirmation.children[0].children[0].content == "4. rosa"
    assert cog.bot.dispatch.call_args.args[:2] == ("member_color_changed", member)
    member.roles = [roles[1]]
    await cog._handle_public_pick(interaction, 15)
    assert member.remove_roles.await_args.args == (roles[1],)
    assert member.add_roles.await_count == 1
    cog.bot.dispatch.assert_called_with("member_color_changed", member, None)
    interaction.message.id = 999
    await cog._handle_public_pick(interaction, 15)
    assert member.remove_roles.await_count == 2
    assert interaction.followup.send.await_count == 4
    for call in interaction.followup.send.await_args_list:
        assert call.kwargs["ephemeral"]
        assert isinstance(call.kwargs["view"], discord.ui.LayoutView)
        assert call.kwargs["view"].children[0].accent_color is None


async def test_enabling_published_palettes_does_not_reupload_the_png(colors):
    cog, cfg = colors
    messages = {
        mid: NS(author=cog.bot.user, id=mid, edit=AsyncMock(), attachments=[attachment(f"colors-{i}.png")])
        for i, mid in enumerate(cfg["message_ids"], 1)
    }
    channel = NS(fetch_message=AsyncMock(side_effect=messages.get))
    cog.bot.get_channel = Mock(return_value=channel)
    cog._make_block_image = Mock(side_effect=AssertionError("A imagem já foi enviada"))
    await cog._refresh_public_panel_messages(1, components_only=True)
    for message in messages.values():
        args = message.edit.await_args.kwargs
        assert args["attachments"] == message.attachments
        assert_palette(args["view"], message.attachments[0].filename)
        assert not args["view"].menu.disabled


async def test_switching_colors_preserves_a_registration_role_with_the_same_name(colors):
    cog, cfg = colors
    cfg["slots"]["1"]["role_id"] = 301
    profile, color = [NS(id=rid, name="Vermelho escuro", is_default=lambda: False) for rid in (300, 301)]
    cog.db.guild_cache[1]["self_roles"] = {"posts": {"teams": {"panel": {"options": [{"role_id": "300"}]}}}}
    assert cog._member_color_roles(NS(id=1), NS(roles=[profile, color])) == [color]


async def test_reload_keeps_v2_card_and_skips_unrelated_messages_or_missing_images(colors):
    cog, cfg = colors
    view = _ColorPublicPanelView(cog, 1, 1)
    messages = {
        101: NS(author=cog.bot.user, edit=AsyncMock(), attachments=[attachment("colors-1.png")],
                components=[discord.components._component_factory(c) for c in view.to_components()]),
        102: NS(author=cog.bot.user, edit=AsyncMock(), attachments=[attachment("colors-2.png")],
                components=[NS(children=[NS(custom_id="unrelated")])]),
        103: NS(id=103, author=cog.bot.user, edit=AsyncMock(), attachments=[],
                components=[NS(children=[NS(custom_id="color:select:1:3")])]),
    }
    channel = NS(fetch_message=AsyncMock(side_effect=messages.get))
    guild = NS(id=1, get_channel_or_thread=lambda _: channel)
    await cog._upgrade_color_selects(guild)
    for message in messages.values():
        message.edit.assert_not_awaited()
    assert cfg["message_ids"] == [101, 102, 103]


async def test_color_editor_and_confirmation_have_no_accents(colors):
    cog, _ = colors
    view = _ColorUnifiedEditView(cog, guild_id=1, owner_id=7)
    assert len(view.children) == 3
    header, preview, _ = view.to_components()
    assert header["components"][0]["content"].startswith("# Editor do painel de cores")
    assert "description" not in preview["components"][1]["items"][0]
    for modal in (_ColorRoleLinkModal(view, 1, 1), _ColorSlotEditModal(view, 1, 1), _ColorTemplatesEditModal(view)):
        for field in modal.to_dict()["components"]:
            assert field["type"] == 18 and field["component"]["type"] == 4
    assert all(card["type"] == 17 and card.get("accent_color") is None for card in view.to_components())
    assert all(item.style == discord.ButtonStyle.secondary for item in view.walk_children()
               if isinstance(item, discord.ui.Button))
    action = AsyncMock()
    prompt = _ConfirmActionView(7, action, "Remover opção?", "Opção removida")
    assert prompt.children[0].accent_color is None and prompt.description.content == "Remover opção?"
    interaction = NS(user=NS(id=7), response=NS(defer=AsyncMock()), edit_original_response=AsyncMock())
    assert await prompt.interaction_check(interaction)
    await prompt.confirm.callback(interaction)
    action.assert_awaited_once()
    result = interaction.edit_original_response.await_args.kwargs["view"]
    assert result.children[0].accent_color is None
    assert result.children[0].children[0].content == "Opção removida"
