"""Formulário coletivo de prefixos do Discord, sem conexão com o Discord."""
from copy import deepcopy
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from cogs.tts.prefix import validate_prefix_values
from test_rust_tts_guild_writes import Collection, GUILD, assert_persisted, open_bot
from test_tts_modularizacao_interface_modais_servidor import _carregar_modulo as load_form
from test_tts_modularizacao_interface_operacoes_painel import _carregar_modulo as load_operations


pytestmark = pytest.mark.asyncio
FIELDS = ("bot_prefix", "atts_prefix", "teto_prefix", "gtts_prefix", "edge_prefix")


async def open_form(coll, *, kick=True):
    db = await open_bot(coll)
    module, _, cog = load_form(prefix_validator=validate_prefix_values)
    module.salvar_atualizacoes_modal_tts = load_operations().salvar_atualizacoes_modal_tts
    cog._get_db = lambda: db
    cog._maybe_await = lambda result: result
    cog._resolve_public_panel_message = lambda i, m: (None, 0)
    cog._resolve_panel_target_user = lambda i, **kw: (i.user.id, "user", False)
    cog._send_tts_notice = AsyncMock()
    cog._announce_panel_change = AsyncMock()
    guild = SimpleNamespace(id=GUILD)
    form = module.ModalPrefixosServidor(cog, SimpleNamespace(guild=guild))
    interaction = SimpleNamespace(
        guild=guild, user=SimpleNamespace(id=10, guild_permissions=SimpleNamespace(kick_members=kick)),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    async def submit(**edits):
        for key in FIELDS:
            item = getattr(form, key)
            item.value = edits.get(key, item.default)
        with patch.dict(sys.modules, {
            "discord": SimpleNamespace(Interaction=object, Message=object),
            "cogs.tts.common": SimpleNamespace(validate_mode=None),
        }):
            await form.on_submit(interaction)
        sent = interaction.response.send_message
        if sent.await_count:
            sent.assert_awaited_once()
            assert sent.await_args.kwargs["ephemeral"] is True
            cog._send_tts_notice.assert_not_awaited()
            cog._announce_panel_change.assert_not_awaited()
            return False, str(sent.await_args)
        cog._send_tts_notice.assert_awaited_once()
        cog._announce_panel_change.assert_awaited_once()
        return True, cog._announce_panel_change.await_args.kwargs["description"]

    return db, submit


async def test_form_keeps_concurrent_edits_even_if_the_cache_changed_while_open():
    coll = Collection()
    coll.guild.update(atts_prefix="%", gtts_prefix=".", tts_prefix=".")
    db, submit = await open_form(coll)
    coll.guild.update(edge_prefix="+", gtts_prefix="?", tts_prefix="?")
    await db.reload_guild_cache(GUILD)
    expected = dict(deepcopy(coll.guild), bot_prefix="%", atts_prefix="_")
    ok, message = await submit(bot_prefix="%", atts_prefix="_")
    assert ok and "Edge" not in message and "gTTS" not in message
    assert coll.writes[0][1] == {"$set": {"bot_prefix": "%", "atts_prefix": "_"}}
    assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)


async def test_form_rechecks_a_freed_prefix_and_writes_both_gtts_keys():
    coll = Collection()
    db, submit = await open_form(coll)
    coll.guild["edge_prefix"] = "+"
    expected = dict(deepcopy(coll.guild), gtts_prefix=",", tts_prefix=",")
    ok, _ = await submit(gtts_prefix=",")
    assert ok and db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)


@pytest.mark.parametrize("already_migrated", [False, True])
async def test_form_recomputes_the_suggested_legacy_migration(already_migrated):
    coll = Collection()
    coll.guild["tts_prefix"] = ","
    db, submit = await open_form(coll)
    if already_migrated:
        coll.guild.update(gtts_prefix="?", tts_prefix="?")
    else:
        coll.guild["atts_prefix"] = "."  # A sugestão da abertura já está ocupada.
    chosen = "?" if already_migrated else "!"
    expected = dict(deepcopy(coll.guild), gtts_prefix=chosen, tts_prefix=chosen)
    ok, _ = await submit()
    assert ok is not already_migrated
    assert len(coll.writes) == int(ok)
    assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)


@pytest.mark.parametrize("case", ["permission", "empty", "collision", "lost", "unchanged"])
async def test_form_does_not_announce_unconfirmed_edits(case):
    coll = Collection()
    db, submit = await open_form(coll, kick=case != "permission")
    edits = {"bot_prefix": "?", "teto_prefix": "~"}
    if case == "collision":
        coll.guild["atts_prefix"] = "?"
    if case == "empty":
        edits["teto_prefix"] = " "
    if case == "lost":
        coll.timeout = "after"
    if case == "unchanged":
        edits.clear()
    expected = deepcopy(coll.guild)
    if case == "lost":
        expected.update(edits)
    ok, message = await submit(**edits)
    assert not ok and len(coll.writes) == int(case == "lost")
    if case == "collision":
        assert "bot e Piper não podem ser iguais" in message
    if case == "lost":
        assert "não confirmada" in message and "TimeoutError" not in message
    assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)
