"""Rodada 6. Saída sem cliente local, dois clientes do MongoDB e boot após reinício."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from verify_rust_tts_guild_mongo import GUILD, SettingsDB, disposable_server
from verify_rust_tts_voice_leave_mongo import ROUTES, Trial, check_index, model, verify
from test_rust_tts_voice_leave_boot import restore_after_restart
from test_rust_tts_voice_leave_dispatch import IDENTITY, enter_route, pair, targets_original
from test_rust_tts_voice_leave_lifecycle import leave, release_on_disconnect
from test_rust_tts_voice_session_events import Events, X


CAUSES = ("gateway", "before", "after", "gateway_off", "same_id")


def reply(message):
    send = message.channel.send
    if not send.await_count:
        return "silêncio"
    send.assert_awaited_once()
    embed = send.await_args.kwargs.get("embed")
    return "sucesso" if embed and "Saí da call" in embed.description else "outra"


async def prepare(uri, name, cause, route):
    first, second = [SettingsDB(uri, "voice_leave", name) for _ in range(2)]
    try:
        await first._ensure_indexes()
        await check_index(first.coll)
        await first.coll.insert_many(model().docs)
        await first.load_cache()
        local = Events(first)
        before = await local.enter(X, "old")
        original = first.get_tts_voice_session(GUILD)
        assert original[0] == X and UUID(original[1]).int
        local.cog._voice_auto_restore_enabled = cause != "gateway_off"
        write = first.coll.update_one
        attempts = []
        matched = []

        async def trace(query, update, **kwargs):
            attempts.append((deepcopy(query), kwargs.get("upsert", False)))
            return await write(query, update, **kwargs)

        async def lost(query, update, **kwargs):
            if cause == "after":
                result = await trace(query, update, **kwargs)
                matched.append(result.matched_count)
                raise TimeoutError("resposta perdida depois de gravar")
            attempts.append((deepcopy(query), kwargs.get("upsert", False)))
            raise TimeoutError("falha antes de gravar")

        initial_reply = None
        if cause.startswith("gateway"):
            with patch.object(first.coll, "update_one", trace):
                await local.deliver_exit(before)
        else:
            client = release_on_disconnect(local)
            with patch.object(first.coll, "update_one", lost):
                initial_reply = reply(await leave(local, 101))
            client.disconnect.assert_awaited_once()
            assert attempts and matched == ([1] if cause == "after" else [])

        assert local.guild.voice_client is local.me.voice is None
        assert all(not upsert and targets_original(query, original) for query, upsert in attempts)
        await second.load_cache()
        pending = None if cause in ("after", "gateway_off") else original
        assert second.get_tts_voice_session(GUILD) == pending
        remote = Events(second)
        await enter_route(remote, route, original)
        expected = second.get_tts_voice_session(GUILD) if route else (0, None)
        await first.reload_guild_cache(GUILD)
        assert first.get_tts_voice_session(GUILD) == second.get_tts_voice_session(GUILD)

        # O UUID lido na recarga já pode pertencer ao segundo cliente.
        attempts.clear()
        ident = 101 if cause == "same_id" else 102
        with patch.object(first.coll, "update_one", trace):
            final_reply = reply(await leave(local, ident))
        if ident == 102:
            assert final_reply != "silêncio"
        if route:
            remote.guild.voice_client.disconnect.assert_not_awaited()
        raw = await second.coll.find_one(IDENTITY, {"_id": 0})
        trial = Trial(original, expected, raw, attempts)
        return trial, initial_reply, final_reply
    finally:
        first.client.close()
        second.client.close()


async def run(binary, folder):
    saved = {}
    with disposable_server(binary, folder) as uri:
        for cause in CAUSES:
            for suffix, route in ROUTES.items():
                name = f"{cause}_{suffix}"
                saved[name] = await prepare(uri, name, cause, route)

    failures = []
    with disposable_server(binary, folder) as uri:
        for name, (trial, first_reply, last_reply) in saved.items():
            errors = []
            try:
                # Inspecionar a imagem antes que um boot indevido possa alterá-la.
                await verify(uri, name, trial)
            except AssertionError as exc:
                errors.append(repr(exc))

            joins = 0
            if not trial.expected[0]:
                fresh = SettingsDB(uri, "voice_leave", name)
                try:
                    await fresh.load_cache()
                    joins = await restore_after_restart(fresh)
                    if joins:
                        errors.append(f"{joins} tentativa(s) de reconexão")
                finally:
                    fresh.client.close()

            if errors:
                failures.append(name)
            print(name, "FALHA" if errors else "ok", "respostas", first_reply, last_reply,
                  "tentativas", len(trial.writes), "original persistiu",
                  pair(trial.before_restart) == trial.original, *errors)
    print(f"{len(saved) - len(failures)}/{len(saved)} após reinício")
    assert not failures, failures


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Informe apenas o caminho do executável mongod local")
    with TemporaryDirectory(prefix="tts-voice-absent-") as temp:
        asyncio.run(run(str(Path(sys.argv[1]).resolve()), Path(temp)))
