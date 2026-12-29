"""Rodada 9. Reentrega no ViewStore durante o anúncio e depois da conclusão.

Na raiz do bot, com OSAKA_TEST_MONGOD e npm ci no backend da base:

    python3 -B -u tests/verify_rust_tts_prefix_redelivery.py dashboard/backend
"""
import argparse
import asyncio
from collections import Counter
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, patch

from verify_rust_tts_prefixes import exchange, matrix, prefixes


async def case(panel, db, reader, gid, collective, kind):
    key = {"type": "guild", "guild_id": gid}
    initial = dict(
        key, dashboard_revision=7, dashboard_updated_at=107,
        dashboard_section_revisions={"tts": 7}, dashboard_changed_sections=["tts"],
        tts_enabled=True, tts_last_disabled_revision=3,
        bot_prefix="!", atts_prefix="%", teto_prefix="'", edge_prefix=",", gtts_prefix=".",
        tts_defaults={"voice": "antiga", "rate": "+0%"},
        tts_access={"voice_required": True},
        tts_voice_channel_id=422, tts_voice_session_id="sessao-original",
    )
    await db.coll.insert_one(dict(initial))
    assert await db.reload_guild_cache(gid) == initial

    async def raw():
        return await reader.coll.find_one(key, {"_id": 0})

    new = ({k + "_prefix": v for k, v in zip(CLASSES, "?:;~+")}
           if kind == "all" else {kind + "_prefix": "?"})
    choices = dict(zip(new, "#$@*-"))
    first_image = initial | new
    if "gtts_prefix" in new:
        first_image["tts_prefix"] = new["gtts_prefix"]

    form = OpenModal(
        db, gid=gid, collective=collective, **(new if collective else {"bot_prefix": "?"}),
    )
    cog = form.cog
    message = form.modal.panel_message
    if not collective:
        form.modal = CLASSES[kind](cog, message, 5, gid)
        form.inputs = [(form.modal.new_prefix, "?")]
    for name in (
        "_panel_update_after_change", "_announce_panel_change", "_prepare_panel_payload",
        "_is_components_v2_panel_view", "_edit_panel_message_payload",
    ):
        setattr(cog, name, MethodType(getattr(TTSVoice, name), cog))
    message.edit = AsyncMock()
    store, tasks = ViewStore(None), []
    store.add_task = tasks.append
    store.add_view(form.modal)
    form.modal.on_error = AsyncMock()
    ready, resume = asyncio.Event(), asyncio.Event()
    snapshots = []

    async def announce(**kwargs):
        if not ready.is_set():
            ready.set()
            await resume.wait()

    channel = SimpleNamespace(send=AsyncMock(side_effect=announce))

    def dispatch(duplicate):
        interaction = form.interaction()
        interaction.id = gid + 100000
        interaction.channel = channel
        if not collective:
            interaction.message = message

        async def respond(*args, **kwargs):
            # Ler por outra conexão antes de devolver o erro à reentrega.
            snapshots.append(await raw())
            if duplicate:
                raise discord.HTTPException(
                    SimpleNamespace(status=400, reason="Bad Request"),
                    {"code": 40060, "message": "Interaction has already been acknowledged."},
                )
            interaction.response.is_done = lambda: True

        for name in ("edit_message", "send_message", "defer"):
            setattr(interaction.response, name, AsyncMock(side_effect=respond))
        interaction.followup.edit_message = AsyncMock()
        components = [
            dict(type=4, custom_id=item.custom_id, value=value)
            for item, value in form.inputs
        ]
        store.dispatch_modal(form.modal.custom_id, interaction, components, {})
        return interaction

    async def redeliver():
        before = len(tasks)
        interaction = dispatch(True)
        assert interaction.id == first.id
        assert len(tasks) in (before, before + 1)
        if len(tasks) > before:
            await asyncio.wait_for(tasks[-1], 8)
        return interaction

    with (
        patch.object(db.coll, "update_one", wraps=db.coll.update_one) as write,
        patch.object(db, "set_guild_tts_defaults", wraps=db.set_guild_tts_defaults) as setter,
    ):
        def effects():
            return (
                setter.call_count, write.call_count, channel.send.await_count,
                message.edit.await_count, cog._build_settings_embed.await_count,
                len(snapshots),
            )

        first = dispatch(False)
        assert len(tasks) == 1
        try:
            await asyncio.wait_for(ready.wait(), 8)
            assert first.response.is_done() and snapshots == [first_image]
            assert not tasks[0].done()
            assert await raw() == db.guild_cache[gid] == first_image
            assert effects() == (1, 1, 1, int(collective), 1, 1)
            if collective:
                first.response.defer.assert_awaited_once()
            else:
                first.response.edit_message.assert_awaited_once()
                first.followup.send.assert_awaited_once()
                assert first.followup.send.await_args.kwargs["ephemeral"] is True
                assert first.followup.send.await_args.kwargs["embed"][0] is True

            updates = {
                ("general." if name == "bot_prefix" else "tts.") + name: value
                for name, value in choices.items()
            }
            reply = await exchange(panel, "patch", id=str(gid), updates=updates)
            published = await db.reload_guild_cache(gid)
            stamp = published["dashboard_updated_at"]
            assert isinstance(stamp, int) and stamp > 107
            sections = list(dict.fromkeys(name.split(".")[0] for name in updates))
            # O painel muda gtts_prefix. O alias gravado pelo modal permanece.
            assert published == dict(
                first_image | choices,
                dashboard_revision=8, dashboard_updated_at=stamp,
                dashboard_section_revisions={"tts": 7} | dict.fromkeys(sections, 8),
                dashboard_changed_sections=sections,
            )
            assert reply == {"revision": 8, "writes": 1, "prefixes": prefixes(published)}
            assert await raw() == published

            again = await redeliver()
            during = await raw()
            assert not tasks[0].done()
            assert during == db.guild_cache[gid]
            assert await exchange(panel, "read", id=str(gid)) == prefixes(during)
        finally:
            resume.set()
            await asyncio.wait_for(tasks[0], 8)

        completed = await raw()
        assert completed == db.guild_cache[gid]
        before = effects()
        late = await redeliver()
        final = await raw()
        assert final == completed == db.guild_cache[gid]
        assert effects() == before
        late.followup.send.assert_not_awaited()
        late.followup.edit_message.assert_not_awaited()
        assert not late.response.is_done()
        assert all(
            getattr(call.args[1], "code", None) == 40060
            for call in form.modal.on_error.await_args_list
        )

        # Acumular as perdas para conferir os dois reinícios também na base.
        lost = any(image != published for image in [*snapshots[1:], during, completed, final])
        ok = (
            not lost
            and effects()[:5] == (1, 1, 1, int(collective), 1)
            and len(snapshots) in (1, 2)
            and not again.response.is_done()
            and not again.followup.send.await_count
            and not again.followup.edit_message.await_count
        )
        print(
            "coletivo" if collective else "simples", kind,
            "setter", setter.call_count, "escritas_bot", write.call_count,
            "escritas_painel", reply["writes"], "respostas", len(snapshots),
            "anúncios", channel.send.await_count, "publicado", prefixes(published),
            "durante", prefixes(during), "final", prefixes(final),
            "revisão", final["dashboard_revision"], "perda", lost, "ok", ok,
        )
        return final, lost, ok


async def run(backend):
    counts = {"simples": Counter(), "coletivo": Counter()}
    failures = []

    async def cases(panel, db, mode):
        saved = {}
        uri = await exchange(panel, "uri")
        assert uri.startswith("mongodb://127.0.0.1:")
        reader = SettingsDB(uri, "lab", "settings")
        gid = 123456789012348100
        try:
            for collective in (False, True):
                label = "coletivo" if collective else "simples"
                kinds = [*CLASSES] + (["all"] if collective else [])
                for kind in kinds:
                    gid += 1
                    final, lost, ok = await case(panel, db, reader, gid, collective, kind)
                    saved[gid] = final
                    counts[label]["casos"] += 1
                    counts[label]["perdas"] += int(lost)
                    counts[label]["aprovados"] += int(ok)
                    if not ok:
                        failures.append((mode, label, kind))
        finally:
            reader.client.close()
        return saved

    for mode in ("standalone", "replica"):
        await matrix(backend, mode, cases)
    for label, result in counts.items():
        print(label, dict(result))
    assert not failures, failures
    for label, total in (("simples", 10), ("coletivo", 12)):
        assert counts[label] == {"casos": total, "perdas": 0, "aprovados": total}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", type=Path)
    args = parser.parse_args()
    if not __debug__ or not Path("db.py").is_file():
        parser.error("Use Python sem -O na raiz da cópia do bot a testar")
    sys.path.insert(0, str(Path.cwd()))
    with TemporaryDirectory() as tmp:
        sys.modules["config"] = SimpleNamespace(TTS_TEMP_DIR=tmp, TTS_PIPER_MODEL_NAME="fake")
        import discord
        from db import SettingsDB
        from cogs.tts.cog import TTSVoice
        from cogs.tts.interface import modais_simples as modals
        from test_rust_tts_prefix_open import OpenModal, ViewStore

        CLASSES = {
            "bot": modals.ModalPrefixoBot, "atts": modals.ModalPrefixoATTS,
            "teto": modals.ModalPrefixoTeto, "edge": modals.ModalPrefixoEdge,
            "gtts": modals.ModalPrefixoGTTS,
        }
        asyncio.run(run(args.backend))
