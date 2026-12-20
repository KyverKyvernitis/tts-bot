"""Rodada 4. Dois clientes, dois processos mongod em sequência e somente dados temporários."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from verify_rust_tts_guild_mongo import (
    CHANNEL as X, GUILD, OTHER, Collection, SettingsDB, disposable_server, publish, seven,
)

Y = X + 1
CHANNEL = "tts_voice_channel_id"
TOKEN = "tts_voice_session_id"
CASES = {
    "alone": (),
    "overlap_y": (Y,),
    "overlap_x": (X,),
    "overlap_yx": (Y, X),
    "lost_y": (Y,),
    "lost_x": (X,),
    "retry_y": (Y,),
    "retry_x": (X,),
    "retry_yx": (Y, X),
    "legacy": (),
    "late_legacy": (),
    "legacy_only": (),
    "legacy_only_y": (Y,),
    "legacy_only_x": (X,),
    "legacy_only_prefix": (),
    "unversioned_x": (X,),
}


def capture(db):
    if hasattr(db, "get_tts_voice_session"):
        return db.get_tts_voice_session(GUILD)
    channel = db.get_tts_voice_channel_id(GUILD)
    return (channel, None) if channel else None


async def leave(db, original):
    # Rodar também contra eca139fb, que recebia apenas guilda e canal.
    kwargs = {"expected_session": original} if hasattr(db, "get_tts_voice_session") else {}
    await db.set_tts_voice_channel_id(GUILD, None, **kwargs)


async def prepare(uri, name, sequence):
    a, b = [SettingsDB(uri, "voice", name) for _ in range(2)]
    try:
        await a._ensure_indexes()
        assert (await a.coll.index_information())["guild_id_1_type_1"]["unique"]
        data = Collection()
        publish(data, 10)
        data.guild["music_volume"] = 0.4
        data.guild["bot_prefix"] = "!"
        legacy = {"guild_id": GUILD, CHANNEL: X}
        if name.startswith("legacy_only"):
            data.docs.remove(data.guild)
            data.docs.append(deepcopy(legacy))
        elif name == "unversioned_x":
            data.guild[CHANNEL] = X
        elif name == "legacy":
            data.docs.append(deepcopy(legacy))
        await a.coll.insert_many(deepcopy(data.docs))
        await a.load_cache()
        if not name.startswith("legacy_only") and name != "unversioned_x":
            await a.set_tts_voice_channel_id(GUILD, X)
        await b.reload_guild_cache(GUILD)
        original = capture(a)
        assert original[0] == X
        write = a.coll.update_one
        lost = name.startswith(("lost_", "retry_"))
        expected = None

        async def enter():
            nonlocal expected
            for channel in sequence:
                await b.set_tts_voice_channel_id(GUILD, channel)
                expected = capture(b)
                assert expected[0] == channel
                if expected[1] is not None:
                    assert expected[1] and expected[1] != original[1]

        async def interleave(*args, **kwargs):
            a.coll.update_one = write
            if name == "late_legacy":
                await b.coll.insert_one(deepcopy(legacy))
            if name == "legacy_only_prefix":
                # A primeira guild tipada apareceu, mas o canal continua vindo do legado.
                await b.set_guild_tts_defaults(GUILD, bot_prefix="!")
            if not lost:
                await enter()
            result = await write(*args, **kwargs)
            if lost:
                raise TimeoutError("resposta perdida após confirmação no servidor")
            return result

        with patch.object(a.coll, "update_one", interleave):
            try:
                await leave(a, original)
            except TimeoutError:
                if not lost:
                    raise
                await enter()
            else:
                assert not lost
        assert not sequence or expected is not None
        return original, expected, data, legacy
    finally:
        a.client.close()
        b.client.close()


async def check(uri, name, saved):
    original, expected, data, legacy = saved
    db = SettingsDB(uri, "voice", name)
    try:
        await db.load_cache()
        if name.startswith("retry_"):
            # Reentrega em outro processo com cache já atualizado para a sessão seguinte.
            assert capture(db) == expected
            await leave(db, original)
            assert capture(db) == expected, "a repetição alterou a nova sessão"
            await db.load_cache()
        for reload in (False, True):
            if reload:
                await db.reload_guild_cache(GUILD)
            assert capture(db) == expected, (capture(db), expected)
            assert db.iter_tts_voice_channel_ids() == ({GUILD: expected[0]} if expected else {})
            assert db.guild_cache[OTHER] == seven(OTHER)
        doc = await db.coll.find_one({"type": "guild", "guild_id": GUILD}, {"_id": 0})
        assert doc.pop(CHANNEL, 0) == (expected[0] if expected else 0)
        assert doc.pop(TOKEN, None) == (expected[1] if expected else None)
        if name.startswith("legacy_only"):
            fields = {"bot_prefix": "!"} if name == "legacy_only_prefix" else {}
            assert doc == {"type": "guild", "guild_id": GUILD, **fields}
        else:
            assert doc == {k: v for k, v in data.guild.items() if k != CHANNEL}
        if "legacy" in name:
            assert await db.coll.find_one(
                {"guild_id": GUILD, "type": {"$exists": False}, "user_id": {"$exists": False}},
                {"_id": 0},
            ) == legacy
        assert await db.coll.find_one(
            {"type": "birthday_config", "guild_id": GUILD}, {"_id": 0},
        ) == data.birthday
    finally:
        db.client.close()


async def run(binary, folder):
    with disposable_server(binary, folder) as uri:
        saved = {name: await prepare(uri, name, seq) for name, seq in CASES.items()}
    failures = []
    with disposable_server(binary, folder) as uri:
        for name, snapshot in saved.items():
            try:
                await check(uri, name, snapshot)
            except AssertionError as exc:
                print(name, "FALHA", exc)
                failures.append(name)
            else:
                print(name, "ok")
    print(f"{len(CASES) - len(failures)}/{len(CASES)} após reinício")
    assert not failures, failures


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Informe apenas o caminho do executável mongod local")
    with TemporaryDirectory(prefix="tts-session-") as temp:
        asyncio.run(run(str(Path(sys.argv[1]).resolve()), Path(temp)))
