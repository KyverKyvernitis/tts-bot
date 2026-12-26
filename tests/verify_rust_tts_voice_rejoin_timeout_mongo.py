"""Rodada 8. Reiniciar um mongod local após a entrada nova em X, sem enviar 103."""
import asyncio
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from verify_rust_tts_guild_mongo import GUILD, SettingsDB, disposable_server
from verify_rust_tts_voice_leave_mongo import check_index, model
from test_rust_tts_voice_leave_boot import boot_channel, restore_after_restart
from test_rust_tts_voice_leave_dispatch import CHANNEL, IDENTITY, TOKEN, check_reader, pair
from test_rust_tts_voice_rejoin_timeout import new_session, rejoin
from test_rust_tts_voice_session_events import Events, X


async def prepare(uri, name, mode, phase):
    db = SettingsDB(uri, "voice_rejoin", name)
    try:
        await db._ensure_indexes()
        await check_index(db.coll)
        await db.coll.insert_many(model().docs)
        await db.load_cache()
        await Events(db).enter(X, "previous")
        events, channel = boot_channel(db)
        if mode == "runtime":
            await events.enter(X, "original")
            events.cog._runtime_should_restore_voice = AsyncMock(return_value=True)

        original = db.get_tts_voice_session(GUILD)
        session, reused = await rejoin(events, channel, mode, phase, X, "clock")
        doc = await db.coll.find_one(IDENTITY, {"_id": 0})
        assert doc == db.guild_cache[GUILD] and pair(doc) != original
        assert pair(doc) == (session or (0, None))
        check_reader(db, pair(doc))
        return original, doc, reused
    finally:
        db.client.close()


async def verify(uri, name, original, doc, reused):
    db = SettingsDB(uri, "voice_rejoin", name)
    try:
        await check_index(db.coll)
        await db.load_cache()
        assert db.guild_cache[GUILD] == doc
        check_reader(db, pair(doc))
        assert await db.reload_guild_cache(GUILD) == doc
        check_reader(db, pair(doc))
        fixture = model()
        records = [row async for row in db.coll.find({}, {"_id": 0})]
        assert len(records) == len(fixture.docs) and all(row in records for row in fixture.docs[1:])
        assert {k: v for k, v in doc.items() if k not in (CHANNEL, TOKEN)} == fixture.guild

        # Medir o boot mesmo na base em que o canal novo desapareceu.
        saved = new_session(pair(doc), original, X)
        joins = await restore_after_restart(db)
        if joins:
            restored = db.get_tts_voice_session(GUILD)
            assert new_session(restored, pair(doc), X) and new_session(restored, original, X)
            assert pair(await db.coll.find_one(IDENTITY)) == restored
            check_reader(db, restored)
        ok = saved and reused and joins == 1
        print(name, "ok" if ok else "FALHA", "canal", doc[CHANNEL], "UUID novo", saved,
              "reuso", reused, "restaurações", joins)
        return ok
    finally:
        db.client.close()


async def run(binary, folder):
    cases = {}
    with disposable_server(binary, folder) as uri:
        for mode in ("boot", "runtime"):
            for phase in (2, 3):
                name = f"{mode}_{phase}"
                cases[name] = await prepare(uri, name, mode, phase)
    failures = []
    with disposable_server(binary, folder) as uri:
        for name, case in cases.items():
            if not await verify(uri, name, *case):
                failures.append(name)
    print(f"{len(cases) - len(failures)}/{len(cases)} após reinício")
    assert not failures, failures


if __name__ == "__main__":
    if not __debug__ or len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Use Python sem -O e informe apenas o caminho do executável mongod local")
    with TemporaryDirectory(prefix="tts-rejoin-") as temp:
        asyncio.run(run(str(Path(sys.argv[1]).resolve()), Path(temp)))
