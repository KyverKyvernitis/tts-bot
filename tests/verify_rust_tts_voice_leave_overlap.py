"""Controles de Órion. O outro cliente entra durante a espera da saída original."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from verify_rust_tts_guild_mongo import GUILD, SettingsDB
from test_rust_tts_voice_session_events import Events, X
from test_rust_tts_voice_leave_dispatch import IDENTITY, enter_route
from verify_rust_tts_voice_leave_mongo import ROUTES, Trial, check_index, model, run


CASES = {
    f"{mode}_{name}": (mode, route)
    for mode in ("manual", "idle", "gateway")
    for name, route in ROUTES.items()
}


async def overlap(uri, name, mode, route):
    a, b = [SettingsDB(uri, "voice_leave", name) for _ in range(2)]
    try:
        await a._ensure_indexes()
        await check_index(a.coll)
        await a.coll.insert_many(model().docs)
        await a.load_cache()
        first, second = Events(a), Events(b)
        before = await first.enter(X, "old")
        original = a.get_tts_voice_session(GUILD)
        assert original[0] == X and original[1]
        await b.load_cache()
        assert b.get_tts_voice_session(GUILD) == original
        vc = first.guild.voice_client
        vc.channel.members.clear()
        write = a.coll.update_one
        writes = []
        expected = None

        async def interleave():
            nonlocal expected
            assert expected is None, "a saída não deve ser repetida durante o conflito"
            await enter_route(second, route, original)
            expected = b.get_tts_voice_session(GUILD) if route else (0, None)
            await a.reload_guild_cache(GUILD)
            assert a.get_tts_voice_session(GUILD) == (expected if route else original)

        async def disconnect(*, force):
            await interleave()
            first.me.voice = first.guild.voice_client = None

        async def trace(query, update, **kwargs):
            writes.append((deepcopy(query), kwargs.get("upsert", False)))
            if mode == "gateway":
                await interleave()
            return await write(query, update, **kwargs)

        vc.disconnect.side_effect = disconnect
        with patch.object(a.coll, "update_one", trace):
            if mode == "gateway":
                await first.deliver_exit(before)
                vc.disconnect.assert_not_awaited()
            elif mode == "idle":
                await first.cog._disconnect_idle(first.guild)
            else:
                await first.cog._disconnect_and_clear(first.guild)
        if mode != "gateway":
            vc.disconnect.assert_awaited_once()
        assert expected is not None and len(writes) == 1
        actual = await b.coll.find_one(IDENTITY, {"_id": 0})
        return Trial(original, expected, actual, writes)
    finally:
        a.client.close()
        b.client.close()


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Informe apenas o caminho do executável mongod local")
    with TemporaryDirectory(prefix="tts-overlap-") as temp:
        binary = str(Path(sys.argv[1]).resolve())
        asyncio.run(run(binary, Path(temp), cases=CASES, prepare_case=overlap))
