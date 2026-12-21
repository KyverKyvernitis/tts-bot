"""Rodada 5. Repetir os nove caminhos de Órion e reler cada coleção após reiniciar o mongod."""
import asyncio
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from verify_rust_tts_guild_mongo import Collection, GUILD, SettingsDB, disposable_server, publish
from test_rust_tts_voice_session_events import Events, X, Y, state
from test_rust_tts_voice_leave_dispatch import (
    CHANNEL, IDENTITY, TOKEN, check_reader, enter_route, pair, release_on_disconnect,
    start_queue, targets_original,
)


LOST_REPLY = ("retry", "no_retry", "no_refresh", "no_task")
MODES = (*LOST_REPLY, "clear", "idle", "panel", "event", "duplicate")
ROUTES = {"alone": (), "x": (X,), "y": (Y,), "yx": (Y, X)}
CASES = {f"{mode}_{name}": (mode, path) for mode in MODES for name, path in ROUTES.items()}


@dataclass
class Trial:
    original: tuple[int, str]
    expected: tuple[int, str | None]
    before_restart: dict
    writes: list


def model():
    data = Collection()
    publish(data, 10)
    data.guild.update(music_volume=0.4, bot_prefix="!")
    return data


async def check_index(coll):
    index = (await coll.index_information())["guild_id_1_type_1"]
    assert index["unique"] and index["key"] == [("guild_id", 1), ("type", 1)]
    assert index["partialFilterExpression"] == {"type": "guild"}


async def prepare(uri, name, mode, route):
    a, b = [SettingsDB(uri, "voice_leave", name) for _ in range(2)]
    try:
        await a._ensure_indexes()
        await check_index(a.coll)
        await a.coll.insert_many(model().docs)
        await a.load_cache()
        first, second = Events(a), Events(b)
        before = await first.enter(X, "old")
        original = a.get_tts_voice_session(GUILD)
        assert original[0] == X and UUID(original[1]).int
        await b.load_cache()
        assert b.get_tts_voice_session(GUILD) == original

        cog, guild = first.cog, first.guild
        vc = release_on_disconnect(first)
        msg = SimpleNamespace(id=1, guild=guild, channel=SimpleNamespace(send=AsyncMock()))
        task = await start_queue(cog) if mode != "no_task" else None
        write = a.coll.update_one

        async def current():
            return await b.coll.find_one(IDENTITY, {"_id": 0})

        if mode in LOST_REPLY:
            confirmed = []

            async def lose(query, update, **kwargs):
                result = await write(query, update, **kwargs)
                confirmed.append((deepcopy(query), result.matched_count))
                raise TimeoutError("resposta perdida depois de gravar a saída")

            with patch.object(a.coll, "update_one", lose):
                await cog._prefix_leave(msg)
            (query, matched), = confirmed
            assert matched == 1 and targets_original(query, original)
            vc.disconnect.assert_awaited_once()
            cleared = await current()
            assert guild.voice_client is None and cleared[CHANNEL] == 0 and TOKEN not in cleared
        else:
            await cog._prefix_clear(SimpleNamespace(id=2, guild=guild, add_reaction=AsyncMock()))
            vc.disconnect.assert_not_awaited()
            assert guild.voice_client is vc and vc.connected and pair(await current()) == original
        assert task is None or task.cancelled()

        await enter_route(second, route, original)
        winner = pair(await current())
        if route:
            assert winner == b.get_tts_voice_session(GUILD)
        expected = winner if route or mode == "duplicate" else (0, None)
        if mode != "no_refresh":
            await a.reload_guild_cache(GUILD)
            assert pair(a.guild_cache[GUILD]) == winner

        # Capturar as tentativas, inclusive uma remoção que não encontrou o alvo.
        writes = []

        async def trace(query, update, **kwargs):
            writes.append((deepcopy(query), kwargs.get("upsert", False)))
            return await write(query, update, **kwargs)

        with patch.object(a.coll, "update_one", trace):
            if mode == "idle":
                vc.channel.members.clear()
                await cog._disconnect_idle(guild)
            elif mode == "panel":
                panel = SimpleNamespace(
                    id=3, guild=guild, user=SimpleNamespace(voice=before),
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                await cog._leave_from_panel(panel)
            elif mode == "event":
                await first.deliver_exit(before)
            elif mode == "duplicate":
                await cog.on_voice_state_update(first.me, state(None, "old"), before)
            elif mode != "no_retry":
                await cog._prefix_leave(msg)
        return Trial(original, expected, await current(), writes)
    finally:
        a.client.close()
        b.client.close()


async def verify(uri, name, trial):
    db = SettingsDB(uri, "voice_leave", name)
    try:
        await check_index(db.coll)
        raw = await db.coll.find_one(IDENTITY, {"_id": 0})
        actual = pair(raw)
        assert raw == trial.before_restart
        await db.load_cache()
        assert db.guild_cache[GUILD] == raw
        check_reader(db, actual)
        assert await db.reload_guild_cache(GUILD) == raw
        check_reader(db, actual)

        data = model()
        records = [doc async for doc in db.coll.find({}, {"_id": 0})]
        assert len(records) == len(data.docs) and all(doc in records for doc in data.docs[1:])
        assert {k: v for k, v in raw.items() if k not in (CHANNEL, TOKEN)} == data.guild
        assert raw["tts_last_disabled_revision"] == 8
        assert raw["dashboard_section_revisions"] == {"tts": 9, "birthday": 10}
        if not actual[0]:
            assert raw[CHANNEL] == 0 and TOKEN not in raw

        wrong = [q for q, upsert in trial.writes if upsert or not targets_original(q, trial.original)]
        if actual != trial.expected or wrong:
            used_winner = trial.expected[1] is not None and any(pair(q) == trial.expected for q in wrong)
            raise AssertionError(
                f"canal esperado {trial.expected[0]}, observado {actual[0]}, "
                f"UUID preservado {actual[1] == trial.expected[1]}, "
                f"filtros indevidos {len(wrong)}, usou UUID vencedor {used_winner}"
            )
    finally:
        db.client.close()


async def run(binary, folder, *, cases=CASES, prepare_case=prepare):
    with disposable_server(binary, folder) as uri:
        saved = {name: await prepare_case(uri, name, *case) for name, case in cases.items()}
    failures = []
    with disposable_server(binary, folder) as uri:
        for name, trial in saved.items():
            try:
                await verify(uri, name, trial)
            except AssertionError as exc:
                print(name, "FALHA", exc)
                failures.append(name)
            else:
                print(name, "ok")
    print(f"{len(saved) - len(failures)}/{len(saved)} após reinício")
    assert not failures, failures


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Informe apenas o caminho do executável mongod local")
    with TemporaryDirectory(prefix="tts-voice-leave-") as temp:
        asyncio.run(run(str(Path(sys.argv[1]).resolve()), Path(temp)))
