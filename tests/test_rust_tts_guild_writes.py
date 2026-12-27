"""Escritas do SettingsDB em coleção descartável para o lote 03D.

O painel é representado pelas imagens publicadas no contrato v1. O teste de
compatibilidade também usa a forma atual sem mapa nem corte. Nenhum cliente
MongoDB ou Discord é criado. Os cinco casos do primeiro quadro executam o
comparador Rust via Cargo offline e precisam das dependências do Cargo.lock.
"""
from collections import defaultdict
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


ROOT = Path(__file__).resolve().parents[1]
GUILD = 123456789012345678
OTHER = GUILD + 1
VOICE = "pt-BR-AntonioNeural"
pytestmark = pytest.mark.asyncio


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Isolar inclusive a leitura de configuração e os imports opcionais do bot.
with patch.dict(sys.modules, {
    "config": SimpleNamespace(),
    "motor.motor_asyncio": SimpleNamespace(
        AsyncIOMotorClient=lambda uri: {"test": defaultdict(lambda: None)},
    ),
    "discord": SimpleNamespace(),
}):
    SettingsDB = load_module("guild_write_db", "db.py").SettingsDB
    modal = load_module("guild_write_modal", "cogs/tts/interface/operacoes_painel.py")


def seven(guild_id=GUILD):
    return {
        "type": "guild", "guild_id": guild_id, "bot_prefix": "_",
        "tts_defaults": {"voice": "pt-BR-FranciscaNeural", "rate": "+0%"},
        "tts_enabled": True, "tts_last_disabled_revision": 0,
        "dashboard_revision": 7, "dashboard_updated_at": 107,
        "dashboard_section_revisions": {"tts": 7}, "dashboard_changed_sections": ["tts"],
        "tts_access": {"voice_required": True}, "gincana_input_mode": "triggers",
    }


def matches(doc, query):
    for key, value in query.items():
        if key == "$or":
            if not any(matches(doc, part) for part in value):
                return False
        elif isinstance(value, dict) and "$exists" in value:
            if (key in doc) != value["$exists"]:
                return False
        elif doc.get(key) != value:
            return False
    return True


class Collection:
    """Subconjunto de Motor usado pelo bot. Cada leitura tem sua própria cópia."""

    def __init__(self):
        self.guild = seven()
        self.birthday = {"type": "birthday_config", "guild_id": GUILD, "announce_hour": 6}
        self.docs = [
            self.guild, self.birthday, seven(OTHER),
            {"type": "user", "guild_id": GUILD, "user_id": 41, "tts_enabled": False},
            {"guild_id": GUILD, "user_id": 42, "bot_prefix": "perfil"},
        ]
        self.writes = []
        self.timeout = None
        self.before_update = None

    async def find(self, query, projection=None):
        assert not any((projection or {}).values())
        for doc in self.docs:
            if matches(doc, query):
                yield deepcopy({k: v for k, v in doc.items() if k not in (projection or {})})

    async def update_one(self, query, update, upsert=False):
        self.writes.append(deepcopy((query, update, upsert)))
        fault, self.timeout = self.timeout, None
        if fault == "before":
            raise TimeoutError("antes de persistir")
        hook, self.before_update = self.before_update, None
        if hook:
            hook()
        targets = [d for d in self.docs if matches(d, query)]
        if not targets:
            # Todos os cenários começam com uma guild tipada já existente.
            assert not upsert, f"tentativa de inserir outra guild após conflito: {query}"
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)
        (target,) = targets
        before = deepcopy(target)
        for op, fields in update.items():
            if op == "$setOnInsert":
                continue
            assert op in {"$set", "$unset", "$inc"}, op
            for path, value in deepcopy(fields).items():
                *parents, key = path.split(".")
                dest = target
                for parent in parents:
                    dest = dest.setdefault(parent, {})
                if op == "$set":
                    # $set do objeto inteiro substitui os campos irmãos.
                    dest[key] = value
                elif op == "$inc":
                    dest[key] = dest.get(key, 0) + value
                else:
                    dest.pop(key, None)
        if fault == "after":
            raise TimeoutError("resposta perdida após persistir")
        return SimpleNamespace(matched_count=1, modified_count=int(before != target), upserted_id=None)


async def open_bot(coll, *, restart=False):
    db = SettingsDB("unused", "test", "settings")
    db.coll = coll
    if restart:
        await db.load_cache()
    else:
        await db.reload_guild_cache(GUILD)
    return db


def publish(coll, through):
    """Escritor externo sintético. Parte de 7 e não toca no cache do bot."""
    guild = coll.guild
    for revision in range(8, through + 1):
        section = "birthday" if revision == 10 else "tts"
        guild.update(dashboard_revision=revision, dashboard_updated_at=100 + revision,
                     dashboard_changed_sections=[section])
        guild["dashboard_section_revisions"][section] = revision
        if revision == 10:
            coll.birthday["announce_hour"] = 10
        else:
            guild.update(tts_enabled=revision == 9, tts_last_disabled_revision=8)
            guild["tts_defaults"]["rate"] = "+15%"


async def assert_persisted(coll, expected):
    """Conferir a coleção, um novo SettingsDB e a recarga individual."""
    new = await open_bot(coll, restart=True)
    loaded = deepcopy(new.guild_cache[GUILD])
    effective = new.get_guild_tts_defaults(GUILD)
    reloaded = await new.reload_guild_cache(GUILD)
    assert new.guild_cache[OTHER] == seven(OTHER)
    assert new.user_cache[GUILD, 41]["tts_enabled"] is False
    assert loaded == reloaded == coll.guild
    assert effective["enabled"] is loaded["tts_enabled"]
    assert effective["bot_prefix"] == loaded["bot_prefix"]
    assert effective["voice"] == loaded.get("tts_defaults", {}).get("voice", "")
    assert effective["rate"] == loaded.get("tts_defaults", {}).get("rate", "")
    assert coll.guild == expected, f"update_one {coll.writes!r}"


@pytest.mark.parametrize("field", ["voice", "prefix", "gincana"])
@pytest.mark.parametrize("revision", [8, 9, 10])
@pytest.mark.parametrize("refresh", [False, True], ids=["cache7", "reloaded"])
async def test_edit_preserves_published_state(field, revision, refresh):
    coll = Collection()
    db = await open_bot(coll)
    publish(coll, revision)
    coll.guild["tts_access"]["voice_required"] = False
    coll.guild["new_field"] = {"untouched": True}
    assert db.guild_cache[GUILD] == seven()
    if refresh:
        await db.reload_guild_cache(GUILD)

    expected = deepcopy(coll.guild)
    others = deepcopy(coll.docs[1:])
    if field == "voice":
        expected["tts_defaults"]["voice"] = VOICE
        await db.set_guild_tts_defaults(GUILD, voice=VOICE)
    elif field == "prefix":
        expected["bot_prefix"] = "!"
        await db.set_guild_tts_defaults(GUILD, bot_prefix="!")
    else:
        expected["gincana_input_mode"] = "commands"
        await db.set_gincana_input_mode(GUILD, "commands")

    assert coll.docs[1:] == others
    assert coll.guild["tts_access"] == expected["tts_access"]
    await assert_persisted(coll, expected)


@pytest.mark.parametrize("new_markers", [False, True], ids=["current", "upgrade"])
async def test_prefix_from_cache_without_markers_keeps_new_voice_and_disable(new_markers):
    coll = Collection()
    for key in ("dashboard_section_revisions", "tts_last_disabled_revision", "tts_defaults"):
        del coll.guild[key]
    db = await open_bot(coll)
    coll.guild.update(dashboard_revision=8, dashboard_updated_at=108, tts_enabled=False,
                      tts_defaults={"voice": VOICE, "rate": "+5%"})
    if new_markers:
        coll.guild.update(dashboard_section_revisions={"tts": 8}, tts_last_disabled_revision=8)
    expected = dict(deepcopy(coll.guild), bot_prefix="!")
    await db.set_guild_tts_defaults(GUILD, bot_prefix="!")
    await assert_persisted(coll, expected)


@pytest.mark.parametrize("enable", [False, True], ids=["disable", "enable-after-panel-off"])
async def test_explicit_transition_is_visible_to_a_versioned_reader(enable):
    # Entrada direta do setter. Uma ativação pedida na 8 é intencional,
    # mesmo que coincida com o valor do cache 7.
    coll = Collection()
    db = await open_bot(coll)
    if enable:
        publish(coll, 8)
    expected = deepcopy(coll.guild)
    revision = expected["dashboard_revision"] + 1
    expected.update(tts_enabled=enable, tts_last_disabled_revision=8,
                    dashboard_revision=revision, dashboard_changed_sections=["tts"],
                    dashboard_section_revisions={"tts": revision})
    await db.set_guild_tts_defaults(GUILD, enabled=enable)
    # O instante de uma transição nova pertence ao escritor.
    previous = expected["dashboard_updated_at"]
    expected["dashboard_updated_at"] = coll.guild["dashboard_updated_at"]
    await assert_persisted(coll, expected)
    assert coll.guild["dashboard_updated_at"] >= previous


async def test_repeated_off_does_not_move_the_cut():
    coll = Collection()
    publish(coll, 8)
    db = await open_bot(coll)
    await db.set_guild_tts_defaults(GUILD, enabled=False)
    new = await open_bot(coll, restart=True)
    assert new.get_guild_tts_defaults(GUILD)["enabled"] is False
    doc = new.guild_cache[GUILD]
    assert doc["tts_last_disabled_revision"] == 8
    assert doc["dashboard_revision"] == doc["dashboard_section_revisions"]["tts"] >= 8


async def test_access_writer_preserves_cut_even_with_old_cache():
    # Controle de uma escrita do próprio bot já restrita a uma única chave.
    coll = Collection()
    db = await open_bot(coll)
    publish(coll, 10)
    expected = deepcopy(coll.guild)
    expected["tts_access"] = {"voice_required": False, "ignored_ids": []}
    await db.set_tts_voice_required(GUILD, False)
    await assert_persisted(coll, expected)


async def test_panel_can_commit_between_last_read_and_bot_update():
    coll = Collection()
    db = await open_bot(coll)
    # Reler logo antes de salvar ainda permite esta intercalação.
    coll.before_update = lambda: publish(coll, 10)
    await db.set_guild_tts_defaults(GUILD, bot_prefix="!")
    assert coll.before_update is None
    expected = Collection()
    publish(expected, 10)
    expected.guild["bot_prefix"] = "!"
    await assert_persisted(coll, expected.guild)


async def discord_voice(db, *, kick):
    # Permissão do modal do Discord, sem inferir acesso ao PATCH do painel web.
    user = SimpleNamespace(id=42, guild_permissions=SimpleNamespace(
        kick_members=kick, manage_guild=False, administrator=False,
    ))
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD), user=user, response=SimpleNamespace(send_message=AsyncMock()),
    )
    cog = SimpleNamespace(
        _get_db=lambda: db, _make_embed=lambda title, *a, **kw: title,
        _resolve_public_panel_message=lambda *a: (None, None),
        _resolve_panel_target_user=lambda *a, **kw: (user.id, "", False),
        _maybe_await=lambda result: result, _send_tts_notice=AsyncMock(),
        _announce_panel_change=AsyncMock(),
    )
    await modal.salvar_atualizacoes_modal_tts(
        cog, interaction, source_panel_message=None, server=True,
        updates={"voice": VOICE}, success_title="Voz", success_description=VOICE,
    )
    if kick:
        interaction.response.send_message.assert_not_awaited()
        cog._announce_panel_change.assert_awaited_once()
    else:
        interaction.response.send_message.assert_awaited_once()
        cog._announce_panel_change.assert_not_awaited()


@pytest.mark.parametrize("kick", [False, True], ids=["denied", "allowed"])
async def test_discord_before_panel(kick):
    coll = Collection()
    db = await open_bot(coll)
    await discord_voice(db, kick=kick)
    expected = seven()
    if kick:
        expected["tts_defaults"]["voice"] = VOICE
    else:
        assert not coll.writes
        assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)
    publish(coll, 10)
    assert coll.guild["tts_defaults"]["voice"] == expected["tts_defaults"]["voice"]
    assert coll.guild["tts_last_disabled_revision"] == 8


@pytest.mark.parametrize("reverse", [False, True], ids=["typed-first", "legacy-first"])
@pytest.mark.parametrize("panel_on", [False, True], ids=["inherit-off", "new-enable"])
async def test_discord_voice_respects_effective_legacy_state(reverse, panel_on):
    coll = Collection()
    coll.guild.clear()
    coll.guild.update(type="guild", guild_id=GUILD, bot_prefix="_")
    legacy = {"guild_id": GUILD, "tts_enabled": False,
              "tts_defaults": {"voice": "antiga", "rate": "+5%"}}
    coll.docs.append(deepcopy(legacy))
    if reverse:
        coll.docs.reverse()
    db = await open_bot(coll)
    assert db.get_guild_tts_defaults(GUILD)["enabled"] is False
    if panel_on:
        # O legado estava desligado. Ligar não cria uma marca de desligamento.
        coll.guild.update(tts_enabled=True, dashboard_revision=8, dashboard_changed_sections=["tts"],
                          dashboard_section_revisions={"tts": 8}, tts_last_disabled_revision=0)

    await discord_voice(db, kick=True)
    assert legacy in coll.docs
    new = await open_bot(coll, restart=True)
    for image in (new.guild_cache[GUILD], await new.reload_guild_cache(GUILD)):
        assert image["tts_defaults"] == {"voice": VOICE, "rate": "+5%"}
        assert image["tts_enabled"] is panel_on
        if panel_on:
            assert image["dashboard_revision"] == image["dashboard_section_revisions"]["tts"] == 8
            assert image["tts_last_disabled_revision"] == 0


@pytest.mark.parametrize("voice_first", [False, True], ids=["rate-first", "voice-first"])
async def test_two_writers_keep_both_default_changes(voice_first):
    coll = Collection()
    first, second = await open_bot(coll), await open_bot(coll)
    voice, rate = {"voice": VOICE}, {"rate": "+15%"}
    a, b = (voice, rate) if voice_first else (rate, voice)
    await first.set_guild_tts_defaults(GUILD, **a)
    await second.set_guild_tts_defaults(GUILD, **b)
    expected = seven()
    expected["tts_defaults"].update(voice | rate)
    await assert_persisted(coll, expected)


async def test_retry_after_lost_reply_preserves_intervening_cut():
    coll = Collection()
    db = await open_bot(coll)
    coll.timeout = "after"
    with pytest.raises(TimeoutError):
        await db.set_guild_tts_defaults(GUILD, voice=VOICE)
    assert coll.guild["tts_defaults"]["voice"] == VOICE
    publish(coll, 9)
    expected = deepcopy(coll.guild)
    await db.set_guild_tts_defaults(GUILD, voice=VOICE)
    await assert_persisted(coll, expected)


async def test_failed_voice_must_not_escape_through_next_prefix_write():
    coll = Collection()
    db = await open_bot(coll)
    coll.timeout = "before"
    with pytest.raises(TimeoutError):
        await db.set_guild_tts_defaults(GUILD, voice=VOICE)
    assert coll.guild == seven()
    await db.set_guild_tts_defaults(GUILD, bot_prefix="!")
    await assert_persisted(coll, dict(seven(), bot_prefix="!"))


@pytest.fixture(scope="module")
def cargo_target():
    with TemporaryDirectory(prefix="guild-writes-target-") as target:
        yield target


@pytest.mark.parametrize("revision, refresh, seen", [
    pytest.param(7, False, False, id="no-cut"),
    pytest.param(9, False, False, id="missed-off-on"),
    pytest.param(10, False, False, id="missed-off-on-birthday"),
    pytest.param(10, True, False, id="fresh-bot"),
    pytest.param(10, False, True, id="queue-already-saw-cut"),
])
async def test_reserved_b_first_frame(tmp_path, cargo_target, revision, refresh, seen):
    """A fila só pode agir com os documentos que recebeu, sem inventar eventos write."""
    coll = Collection()
    db = await open_bot(coll)
    initial = deepcopy(coll.guild)
    publish(coll, revision)
    confirmed = deepcopy(coll.guild)
    if refresh:
        await db.reload_guild_cache(GUILD)
    await db.set_guild_tts_defaults(GUILD, bot_prefix="!")
    new = await open_bot(coll, restart=True)

    # Reutilizar A tocando, B reservada e C pendente do contrato de voz.
    fixture = ROOT / "tests/fixtures/rust-migration/v1/voice.json"
    suite = json.loads(fixture.read_text(encoding="utf-8"))
    assert int(suite["guild_id"]) == GUILD
    suite["initial"].update(initial)
    events = [{"event": "prepared", "token": 2}]
    if seen:
        events.append({"event": "observe", **confirmed})
    events.extend([
        {"event": "observe", **new.guild_cache[GUILD]},
        {"event": "finished", "id": "A"},
        {"event": "try_first_frame", "id": "B"},
    ])
    for seq, event in enumerate(events, 1):
        event.update(at_ms=seq, seq=seq)
    suite["cases"] = [{
        "id": "bot-prefix",
        "events": events,
        "expect": {
            "finished_once": ["A"], "starts_B": int(revision == 7),
            "suspended": False, "tts_revision": 7 if revision == 7 else 9,
        },
    }]
    path = tmp_path / "voice.json"
    path.write_text(json.dumps(suite), encoding="utf-8")
    result = subprocess.run(
        ["cargo", "run", "--locked", "--offline", "--quiet", "--target-dir", str(cargo_target),
         "-p", "osaka-tts", "--example", "voice", "--", str(path)],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "bot-prefix ok"
