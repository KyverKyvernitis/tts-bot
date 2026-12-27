"""#31. Abrir o modal antes de outra publicação e entregar pelo cog real."""
import asyncio
from copy import deepcopy
import sys
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from test_rust_tts_guild_writes import Collection, GUILD, OTHER, open_bot


# O cog inicializa pastas ao importar. Isolar configuração e arquivos do bot.
with TemporaryDirectory() as folder, patch.dict(sys.modules, {
    "config": SimpleNamespace(TTS_TEMP_DIR=folder, TTS_PIPER_MODEL_NAME="fake"),
}):
    from cogs.tts.cog import TTSVoice
    from cogs.tts.interface.modais_servidor import ModalPrefixosServidor
    from cogs.tts.interface.modais_simples import ModalPrefixoBot, ModalPrefixoGTTS
    from cogs.tts.utils import panel_apply
    from discord.ui.view import ViewStore


pytestmark = pytest.mark.asyncio
both = pytest.mark.parametrize("collective", [False, True], ids=["simple", "form"])


class OpenModal:
    """O mesmo formulário pode voltar enquanto o cache muda."""
    def __init__(self, db, *, gid=GUILD, collective=False, **choices):
        self.guild = SimpleNamespace(id=gid)
        self.collective = collective
        self.cog = cog = SimpleNamespace(
            _get_db=lambda: db, _maybe_await=lambda result: result, _public_panel_states={},
            _make_embed=lambda title, description, *, ok: (ok, title, description),
            _build_settings_embed=AsyncMock(), _build_panel_view=lambda *a, **kw: SimpleNamespace(),
            _edit_panel_message_payload=AsyncMock(), _panel_update_after_change=AsyncMock(),
            _announce_panel_change=AsyncMock(), _resolve_public_panel_message=lambda i, m: (m, m.id),
            _resolve_panel_target_user=lambda i, **kw: (i.user.id, "user", False),
        )
        cog._apply_server_prefix_from_modal = MethodType(TTSVoice._apply_server_prefix_from_modal, cog)
        message = SimpleNamespace(id=42, guild=self.guild)
        if collective:
            self.modal = ModalPrefixosServidor(cog, message)
            self.inputs = []
            for key in self.modal._rotulos:
                item = getattr(self.modal, key)
                self.inputs.append((item, choices.get(key, item.default)))
        else:
            (key,) = choices
            cls = {"bot_prefix": ModalPrefixoBot, "gtts_prefix": ModalPrefixoGTTS}[key]
            self.modal = cls(cog, message, 5, gid)
            self.inputs = [(self.modal.new_prefix, choices[key])]

    def interaction(self):
        return SimpleNamespace(
            id=16, guild=self.guild, guild_id=self.guild.id, _state=None, extras={},
            response=SimpleNamespace(send_message=AsyncMock(), is_done=lambda: False),
            user=SimpleNamespace(id=5, guild_permissions=SimpleNamespace(kick_members=True)),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    async def send(self, *, accepted, redelivery=False):
        cog = self.cog
        interaction = self.interaction()
        response, followup = interaction.response.send_message, interaction.followup.send
        for item, value in self.inputs:
            item._refresh_state(interaction, {"value": value})
        edit = cog._panel_update_after_change if self.collective else cog._edit_panel_message_payload
        for call in (edit, cog._build_settings_embed, cog._announce_panel_change):
            call.reset_mock()
        # O formulário coletivo importa o relator de erros ao recusar.
        with patch.dict(sys.modules, {"cogs.tts.utils.panel_apply": panel_apply}):
            await self.modal.on_submit(interaction)
        if accepted:
            edit.assert_awaited_once()
            cog._announce_panel_change.assert_awaited_once()
            response.assert_not_awaited()
            if not self.collective:
                followup.assert_awaited_once()
                assert followup.await_args.kwargs["ephemeral"] is True
                assert followup.await_args.kwargs["embed"][0] is True
        else:
            cog._announce_panel_change.assert_not_awaited()
            cog._build_settings_embed.assert_not_awaited()
            edit.assert_not_awaited()
            followup.assert_not_awaited()
            if redelivery and self.collective:
                response.assert_not_awaited()
                return
            response.assert_awaited_once()
            assert response.await_args.kwargs["ephemeral"] is True
            valid, title, reason = response.await_args.kwargs["embed"]
            assert valid is False
            if redelivery:
                assert title == "Formulário já enviado"
            else:
                assert "não podem ser iguais" in reason and "gTTS" in reason


async def start(*, inherited=None, **prefixes):
    coll = Collection()
    coll.guild.update(bot_prefix="!", atts_prefix="%", teto_prefix="'", edge_prefix=",",
                      tts_voice_channel_id=100, tts_voice_session_id="A")
    coll.guild.update(prefixes)
    if inherited is not None:
        coll.docs.append(dict(guild_id=GUILD, tts_prefix=inherited))
    return await open_bot(coll, restart=True)


def publish(db, **fields):
    """Outra gravação sintética, sem alterar o cache local."""
    guild = db.coll.guild
    rev = guild["dashboard_revision"] + 1
    sections = ["general" if key == "bot_prefix" else "tts" for key in fields]
    guild.update(fields, dashboard_revision=rev, dashboard_updated_at=100 + rev,
                 dashboard_changed_sections=sorted(set(sections)), tts_voice_session_id=f"B{rev}")
    guild["dashboard_section_revisions"].update(dict.fromkeys(sections, rev))


async def check(db, form, *, changes=None, redelivery=False):
    expected = deepcopy(db.coll.docs)
    if changes:
        typed = next(doc for doc in expected if doc.get("type") == "guild" and doc["guild_id"] == GUILD)
        typed.update(changes)
    before = len(db.coll.writes)
    await form.send(accepted=bool(changes), redelivery=redelivery)
    assert len(db.coll.writes) - before == int(bool(changes))
    assert db.coll.docs == expected
    fresh = await open_bot(db.coll, restart=True)
    assert db.guild_cache == fresh.guild_cache
    assert db.guild_cache[GUILD] == await fresh.reload_guild_cache(GUILD)


@both
@pytest.mark.parametrize("reload", [False, True], ids=["stale", "reload"])
@pytest.mark.parametrize("opening,new,taken", [
    ({"tts_prefix": "~"}, {"tts_prefix": "?"}, "?"),
    ({"inherited": "~"}, {"tts_prefix": "?"}, "?"),
    ({"inherited": "?", "gtts_prefix": None}, {"gtts_prefix": "?"}, "?"),
    ({"tts_prefix": "~", "gtts_prefix": "?"}, {"gtts_prefix": None}, "."),
    ({"tts_prefix": ","}, {"gtts_prefix": "?"}, "?"),
], ids=["alias", "inherited", "null-masked", "now-null", "collision-resolved"])
async def test_modal_cannot_relocate_a_new_effective_gtts(collective, reload, opening, new, taken):
    db = await start(**opening)
    form = OpenModal(db, collective=collective, bot_prefix=taken)
    publish(db, **new)
    if reload:
        await db.reload_guild_cache(GUILD)
    await check(db, form)
    assert db.get_guild_tts_defaults(GUILD)["gtts_prefix"] == taken


@pytest.mark.parametrize("reload", [False, True], ids=["stale", "reload"])
@pytest.mark.parametrize("opening,target", [
    ({"tts_prefix": "?"}, "?"),
    ({"inherited": "?"}, "?"),
    ({"tts_prefix": "?", "gtts_prefix": None}, "."),
], ids=["alias", "inherited", "null"])
async def test_explicit_gtts_replaces_the_fallback_even_with_the_same_symbol(reload, opening, target):
    db = await start(**opening)
    assert db.get_guild_tts_defaults(GUILD)["gtts_prefix"] == target
    form = OpenModal(db, bot_prefix=target)
    publish(db, gtts_prefix=target)
    if reload:
        await db.reload_guild_cache(GUILD)
    await check(db, form)


@pytest.mark.parametrize("legacy_first", [False, True], ids=["typed-first", "legacy-first"])
@pytest.mark.parametrize("reload", [False, True], ids=["stale", "reload"])
@pytest.mark.parametrize("explicit", [False, True], ids=["independent", "materialized"])
async def test_same_gtts_key_from_another_document(legacy_first, reload, explicit):
    db = await start()
    legacy = dict(guild_id=GUILD, gtts_prefix="?")
    db.coll.docs.insert(0 if legacy_first else len(db.coll.docs), legacy)
    await db.load_cache()
    assert db.get_guild_tts_defaults(GUILD)["gtts_prefix"] == "?"
    assert "gtts_prefix" not in db.coll.guild
    form = OpenModal(db, bot_prefix="?")
    if explicit:
        # O painel publicou a mesma chave e o mesmo símbolo, agora no tipado.
        publish(db, gtts_prefix="?")
    else:
        # A origem continua no legado e a primeira alternativa já está ocupada.
        publish(db, atts_prefix=".")
    if reload:
        await db.reload_guild_cache(GUILD)
    expected = None if explicit else dict(bot_prefix="?", gtts_prefix="!", tts_prefix="!")
    await check(db, form, changes=expected)
    assert legacy == {"guild_id": GUILD, "gtts_prefix": "?"}


async def test_explicit_gtts_appears_between_last_read_and_update():
    db = await start(tts_prefix="?")
    form = OpenModal(db, bot_prefix="?")
    # O plano inicial ainda podia realocar o símbolo herdado do alias.
    db.coll.before_update = lambda: publish(db, gtts_prefix="?")
    expected = deepcopy(db.coll.docs)
    expected[0].update(gtts_prefix="?", dashboard_revision=8, dashboard_updated_at=108,
                       dashboard_section_revisions={"tts": 8}, tts_voice_session_id="B8")
    await form.send(accepted=False)
    assert db.coll.before_update is None and len(db.coll.writes) == 1
    assert db.coll.docs == expected
    assert db.guild_cache == (await open_bot(db.coll, restart=True)).guild_cache


@pytest.mark.parametrize("final_reload", [False, True], ids=["middle", "middle-and-final"])
async def test_observed_change_and_return_do_not_restore_permission_to_move_gtts(final_reload):
    db = await start(gtts_prefix="?")
    form = OpenModal(db, bot_prefix="?")
    publish(db, gtts_prefix="#")
    await db.reload_guild_cache(GUILD)
    publish(db, gtts_prefix="?")
    if final_reload:
        await db.reload_guild_cache(GUILD)
    await check(db, form)


@both
@pytest.mark.parametrize("taken", [True, False], ids=["taken", "compatible"])
async def test_reverse_gtts_edit_after_bot_changes(collective, taken):
    db = await start(inherited="~")
    form = OpenModal(db, collective=collective, gtts_prefix="?")
    publish(db, bot_prefix="?" if taken else "#")
    await db.reload_guild_cache(GUILD)
    await check(db, form, changes=None if taken else dict(gtts_prefix="?", tts_prefix="?"))


@both
@pytest.mark.parametrize("reload", [False, True], ids=["stale", "reload"])
async def test_symbol_released_by_gtts_is_available(collective, reload):
    db = await start(inherited="?")
    form = OpenModal(db, collective=collective, bot_prefix="?")
    publish(db, gtts_prefix="#", tts_prefix="#")
    if reload:
        await db.reload_guild_cache(GUILD)
    await check(db, form, changes=dict(bot_prefix="?"))


@both
async def test_historical_collision_picks_a_still_free_symbol(collective):
    db = await start(inherited=",")
    form = OpenModal(db, collective=collective, bot_prefix="?")
    # O Edge e o gTTS já colidiam. A primeira sugestão ficou ocupada.
    publish(db, atts_prefix=".")
    await db.reload_guild_cache(GUILD)
    await check(db, form, changes=dict(bot_prefix="?", gtts_prefix="!", tts_prefix="!"))


@pytest.mark.parametrize("opening,target,replacement", [
    ({"inherited": "~"}, "~", "!"),
    ({"inherited": "~", "gtts_prefix": None}, ".", "!"),
    ({"gtts_prefix": "?"}, "?", "!"),
], ids=["inherited", "masked", "explicit"])
async def test_simple_modal_can_still_move_the_original_gtts(opening, target, replacement):
    db = await start(**opening)
    form = OpenModal(db, bot_prefix=target)
    publish(db, atts_prefix="." if target != "." else "#")
    await db.reload_guild_cache(GUILD)
    await check(db, form, changes=dict(bot_prefix=target, gtts_prefix=replacement, tts_prefix=replacement))


@pytest.mark.parametrize("taken", [True, False], ids=["taken", "compatible"])
async def test_absent_db_at_opening_never_grants_permission_to_relocate(taken):
    form = OpenModal(None, bot_prefix="?")
    db = await start(gtts_prefix="?" if taken else "#")
    form.cog._get_db = lambda: db
    await check(db, form, changes=None if taken else dict(bot_prefix="?"))


@both
async def test_redelivery_cannot_displace_a_later_choice(collective):
    db = await start(gtts_prefix=".")
    form = OpenModal(db, collective=collective, bot_prefix="?")
    await check(db, form, changes=dict(bot_prefix="?"))
    publish(db, bot_prefix="!", gtts_prefix="?", tts_prefix="?")
    await db.reload_guild_cache(GUILD)
    await check(db, form, redelivery=True)
    await check(db, form, redelivery=True)


@pytest.mark.parametrize("reclaimed", [False, True], ids=["unchanged", "reclaimed"])
async def test_redelivery_while_first_announcement_is_pending(reclaimed, monkeypatch):
    monkeypatch.setitem(sys.modules, "cogs.tts.utils.panel_apply", panel_apply)
    db = await start(gtts_prefix="?", tts_prefix="?")
    form = OpenModal(db, bot_prefix="?")
    store, tasks = ViewStore(None), []
    store.add_task = tasks.append
    store.add_view(form.modal)
    form.modal.on_error = AsyncMock()
    announce = form.cog._announce_panel_change
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause(*args, **kwargs):
        if announce.await_count == 1:
            entered.set()
            await resume.wait()

    def dispatch():
        interaction = form.interaction()
        data = [dict(type=4, custom_id=form.modal.new_prefix.custom_id, value="?")]
        store.dispatch_modal(form.modal.custom_id, interaction, data, {})
        return interaction

    announce.side_effect = pause
    first = dispatch()
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert db.coll.guild["bot_prefix"] == "?" and db.coll.guild["gtts_prefix"] == "."
        if reclaimed:
            publish(db, bot_prefix="!", gtts_prefix="?")
            await db.reload_guild_cache(GUILD)
        expected = deepcopy(db.coll.docs)
        second = dispatch()
        assert len(tasks) == 2
        await asyncio.wait_for(tasks[1], 3)
    finally:
        resume.set()
        await asyncio.wait_for(tasks[0], 3)
    form.modal.on_error.assert_not_awaited()
    assert db.coll.docs == expected and len(db.coll.writes) == 1
    assert db.guild_cache == (await open_bot(db.coll, restart=True)).guild_cache
    first.followup.send.assert_awaited_once()
    form.cog._edit_panel_message_payload.assert_awaited_once()
    announce.assert_awaited_once()
    second.followup.send.assert_not_awaited()
    response = second.response.send_message
    response.assert_awaited_once()
    assert response.await_args.kwargs["ephemeral"] is True
    assert response.await_args.kwargs["embed"][0] is False


@pytest.mark.parametrize("reader", ["writer", "reload"])
async def test_old_read_cannot_cancel_migration_in_a_new_modal(reader):
    db = await start(gtts_prefix=".")
    old = OpenModal(db, bot_prefix="?")
    read = db._guild_sources
    new = None

    async def delayed(gid):
        nonlocal new
        snapshot = await read(gid)
        db._guild_sources = read
        publish(db, gtts_prefix="#")
        await db.reload_guild_cache(gid)
        new = OpenModal(db, bot_prefix="#")
        return snapshot

    with patch.object(db, "_guild_sources", delayed):
        if reader == "writer":
            await old.send(accepted=True)
            assert db.coll.guild["bot_prefix"] == "?"
        else:
            assert await db.reload_guild_cache(GUILD) == db.coll.guild
    assert db.guild_cache[GUILD]["gtts_prefix"] == "#"
    await check(db, new, changes=dict(bot_prefix="#", gtts_prefix=".", tts_prefix="."))


async def test_second_guild_may_migrate_while_first_must_refuse():
    db = await start(gtts_prefix=".")
    other = db.coll.docs[2]
    other["gtts_prefix"] = "?"
    await db.reload_guild_cache(OTHER)
    first = OpenModal(db, bot_prefix="?")
    second = OpenModal(db, gid=OTHER, bot_prefix="?")
    publish(db, gtts_prefix="?")
    await db.reload_guild_cache(GUILD)
    expected = deepcopy(db.coll.docs)
    expected[2].update(bot_prefix="?", gtts_prefix=".", tts_prefix=".")
    write = db.coll.update_one
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause(*args, **kwargs):
        db.coll.update_one = write
        entered.set()
        await resume.wait()
        return await write(*args, **kwargs)

    db.coll.update_one = pause
    sending = asyncio.create_task(second.send(accepted=True))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        # A segunda guilda ainda detém a própria trava.
        await asyncio.wait_for(first.send(accepted=False), 3)
    finally:
        resume.set()
        await asyncio.wait_for(sending, 3)
    assert len(db.coll.writes) == 1
    assert db.coll.docs == expected
    assert db.guild_cache == (await open_bot(db.coll, restart=True)).guild_cache
