"""Ensaio opcional de 03D. Execute com o caminho de um mongod local, nunca com uma URI."""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import asyncio
import socket
import subprocess
import sys

from pymongo import MongoClient
from pymongo.errors import ServerSelectionTimeoutError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(sys.modules, {"config": SimpleNamespace()}):
    from db import SettingsDB

from test_rust_tts_guild_writes import GUILD, OTHER, VOICE, Collection, publish, seven
from test_rust_tts_guild_persistence import CHANNEL, check_first_frame


@contextmanager
def disposable_server(binary, folder):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    uri = f"mongodb://127.0.0.1:{port}/?directConnection=true"
    process = subprocess.Popen([
        binary, "--bind_ip", "127.0.0.1", "--port", str(port), "--nounixsocket",
        "--dbpath", str(folder), "--wiredTigerCacheSizeGB", "0.25",
        "--logpath", str(folder / "mongo.log"), "--logappend", "--quiet",
    ])
    try:
        with MongoClient(uri, serverSelectionTimeoutMS=500) as admin:
            for _ in range(40):
                if process.poll() is not None:
                    raise RuntimeError("mongod encerrou antes de aceitar conexões")
                try:
                    if admin.admin.command("serverStatus")["pid"] != process.pid:
                        raise RuntimeError("A porta não pertence ao processo do ensaio")
                    print("MongoDB", admin.server_info()["version"], "PID", process.pid)
                    break
                except ServerSelectionTimeoutError:
                    continue
            else:
                raise TimeoutError("mongod indisponível")
        yield uri
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=30)


# Controles e operações em coleções distintas. O cliente externo publica imagens
# sintéticas, sem chamar o backend ou imitar uma transação entre documentos.
async def prepare(uri, case):
    bot = SettingsDB(uri, "lab", case)
    other = SettingsDB(uri, "lab", case)
    identity = {"type": "guild", "guild_id": GUILD}
    model = Collection()
    model.guild["tts_voice_channel_id"] = CHANNEL
    initial = deepcopy(model.guild)

    async def dashboard():
        publish(model, 10)
        await other.coll.update_one(identity, {"$set": model.guild})
        await other.coll.update_one(
            {"type": "birthday_config", "guild_id": GUILD}, {"$set": model.birthday},
        )

    try:
        await bot._ensure_indexes()
        assert (await bot.coll.index_information())["guild_id_1_type_1"]["unique"]
        await bot.coll.insert_many(deepcopy(model.docs))
        await bot.reload_guild_cache(GUILD)
        await other.reload_guild_cache(GUILD)
        write = bot.coll.update_one

        if case == "conflict":
            async def interleave(*args, **kwargs):
                # Outra conexão confirma a 10 depois da leitura e antes do update.
                bot.coll.update_one = write
                await dashboard()
                return await write(*args, **kwargs)

            with patch.object(bot.coll, "update_one", interleave):
                await bot.set_guild_tts_defaults(GUILD, enabled=False, voice=VOICE)
            assert model.guild["dashboard_revision"] == 10
            model.guild.update(tts_enabled=False, tts_last_disabled_revision=11,
                               dashboard_revision=11, dashboard_changed_sections=["tts"])
            model.guild["dashboard_section_revisions"]["tts"] = 11
            model.guild["tts_defaults"]["voice"] = VOICE
        else:
            if case == "lost":
                async def lost_reply(*args, **kwargs):
                    await write(*args, **kwargs)
                    raise TimeoutError("resposta perdida")

                with patch.object(bot.coll, "update_one", lost_reply):
                    try:
                        await bot.set_tts_voice_channel_id(GUILD, None)
                    except TimeoutError:
                        pass
                    else:
                        raise AssertionError("erro de transporte ocultado")
                model.guild.pop("tts_voice_channel_id")
            if case != "alone":
                await dashboard()
            if case == "fresh":
                await bot.reload_guild_cache(GUILD)
            if case == "prefix":
                await bot.set_guild_tts_defaults(GUILD, bot_prefix="!")
                model.guild["bot_prefix"] = "!"
            else:
                await bot.set_tts_voice_channel_id(GUILD, None)
                model.guild.pop("tts_voice_channel_id", None)
                if case == "late_voice":
                    await other.set_guild_tts_defaults(GUILD, voice=VOICE)
                    model.guild["tts_defaults"]["voice"] = VOICE
        return initial, model
    finally:
        bot.client.close()
        other.client.close()


async def run(binary, folder):
    cases = ("alone", "stale", "fresh", "prefix", "late_voice", "lost", "conflict")
    with disposable_server(binary, folder) as uri:
        saved = {case: await prepare(uri, case) for case in cases}

    failures = []
    with disposable_server(binary, folder) as uri:
        for case, (initial, model) in saved.items():
            reader = SettingsDB(uri, "lab", case)
            try:
                await reader.load_cache()
                image = reader.guild_cache[GUILD]
                wanted = model.guild
                if case == "conflict":
                    # O instante da gravação é definido pelo bot.
                    wanted["dashboard_updated_at"] = image["dashboard_updated_at"]
                remembered = reader.iter_tts_voice_channel_ids()
                assert reader.guild_cache[OTHER] == seven(OTHER)
                assert await reader.coll.find_one(
                    {"type": "birthday_config", "guild_id": GUILD}, {"_id": 0},
                ) == model.birthday
                if image != wanted or remembered != ({GUILD: CHANNEL} if case in ("prefix", "conflict") else {}):
                    failures.append((case, "guild"))
                print(case, image["dashboard_revision"], image["dashboard_section_revisions"],
                      image["tts_last_disabled_revision"], "canal", remembered.get(GUILD))
                if case != "conflict":
                    try:
                        await check_first_frame(folder, folder / "target", initial, image, wanted["dashboard_revision"])
                    except AssertionError as error:
                        failures.append((case, "fila"))
                        print(error)
            finally:
                reader.client.close()
    assert not failures, failures
    print("7 documentos e 6 decisões de fila conferidos após reiniciar o servidor")


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Informe apenas o caminho do executável mongod")
    with TemporaryDirectory(prefix="tts-guild-") as temporary:
        asyncio.run(run(str(Path(sys.argv[1]).resolve()), Path(temporary)))
