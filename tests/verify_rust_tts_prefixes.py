"""Rodada 7. Na raiz da cópia Python a conferir, com OSAKA_TEST_MONGOD definido.

    python3 -B /caminho/tests/verify_rust_tts_prefixes.py /painel/dashboard/backend [--all-prefixes]

Usar o backend adc211f1 com npm ci e as dependências do bot. A única URI
vem de mongoLab. O mesmo ensaio deve falhar em e361a687 e passar na correção.
"""
import argparse
import asyncio
from collections import Counter
from functools import partial
from itertools import permutations, product
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


LABELS = {"bot": "bot", "atts": "Piper", "teto": "TTV", "edge": "Edge", "gtts": "gTTS"}


def open_form(cog, interaction, *, prefix_kind, prefix, panel_message):
    """O formulário coletivo recebe os cinco campos, só um foi editado."""
    from cogs.tts.interface.modais_servidor import ModalPrefixosServidor

    cog._resolve_public_panel_message = lambda i, m: (m, m.id)
    cog._resolve_panel_target_user = lambda i, **kw: (i.user.id, "user", False)
    modal = ModalPrefixosServidor(cog, panel_message)
    for kind in LABELS:
        item = getattr(modal, kind + "_prefix")
        value = prefix if kind == prefix_kind else item.default
        item._refresh_state(interaction, {"value": value})
    return modal


async def apply_form(cog, interaction, **kwargs):
    await open_form(cog, interaction, **kwargs).on_submit(interaction)


def modal_context(db, gid, *, kick=True):
    cog = SimpleNamespace(
        _get_db=lambda: db, _maybe_await=lambda result: result, _public_panel_states={},
        _make_embed=lambda title, description, *, ok: (ok, title, description),
        _build_settings_embed=AsyncMock(), _build_panel_view=lambda *a, **kw: SimpleNamespace(),
        _edit_panel_message_payload=AsyncMock(), _panel_update_after_change=AsyncMock(),
        _announce_panel_change=AsyncMock(),
    )
    response, followup = AsyncMock(), AsyncMock()
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=5, guild_permissions=SimpleNamespace(kick_members=kick)),
        guild=SimpleNamespace(id=gid), response=SimpleNamespace(send_message=response, is_done=lambda: False),
        followup=SimpleNamespace(send=followup),
    )
    panel = SimpleNamespace(id=42, guild=interaction.guild)
    return cog, interaction, panel


def check_modal(cog, interaction, panel, prefix, *, form):
    """Discord simulado. Verificar o que o usuário e o canal receberam."""
    response, followup = interaction.response.send_message, interaction.followup.send
    if cog._panel_update_after_change.await_count:
        # A confirmação do formulário é entregue por este auxiliar do cog.
        assert form
        cog._panel_update_after_change.assert_awaited_once()
        response.assert_not_awaited()
        followup.assert_not_awaited()
        state = cog._panel_update_after_change.await_args.kwargs
        ok, title, reason = True, state["title"], state["description"]
    else:
        (message,) = response.await_args_list + followup.await_args_list
        assert message.kwargs["ephemeral"] is True
        ok, title, reason = message.kwargs["embed"]
        if ok:
            followup.assert_awaited_once()
            cog._edit_panel_message_payload.assert_awaited_once()
    if ok:
        assert ok is True
        cog._announce_panel_change.assert_awaited_once_with(
            interaction, title=title, description=reason, target_message=panel,
        )
        assert prefix.strip()[:8] in reason
    else:
        assert ok is False
        response.assert_awaited_once()
        cog._edit_panel_message_payload.assert_not_awaited()
        cog._announce_panel_change.assert_not_awaited()
    return ok, title, reason


async def submit_modal(apply, db, gid, kind, prefix="?", *, kick=True):
    cog, interaction, panel = modal_context(db, gid, kick=kick)
    await apply(cog, interaction, prefix_kind=kind, prefix=prefix, panel_message=panel)
    return check_modal(cog, interaction, panel, prefix, form=apply is apply_form)


async def exchange(panel, action=None, **fields):
    if action:
        panel.stdin.write((json.dumps(dict(action=action, **fields)) + "\n").encode())
        await panel.stdin.drain()
    line = await asyncio.wait_for(panel.stdout.readline(), timeout=90)
    assert line, "O painel de teste encerrou sem responder"
    return json.loads(line)


def prefixes(doc):
    return [
        doc["bot_prefix"], doc["atts_prefix"], doc["teto_prefix"], doc["edge_prefix"],
        doc.get("gtts_prefix", doc.get("tts_prefix")),
    ]


async def dispute(panel, db, gid, path, pair, bot_first, collision):
    kind, peer = pair
    key = {"type": "guild", "guild_id": gid}
    initial = dict(
        key, dashboard_revision=7, dashboard_updated_at=107, dashboard_section_revisions={"tts": 7},
        dashboard_changed_sections=["tts"], tts_enabled=True, tts_last_disabled_revision=3,
        bot_prefix="!", atts_prefix="%", teto_prefix="'", edge_prefix=",",
        tts_defaults={"voice": "voz"}, tts_access={"voice_required": True},
        tts_voice_channel_id=1234, tts_voice_session_id="original",
    )
    if path == "direct":
        initial["tts_prefix"] = "~"  # gTTS herdado no mesmo documento
    else:
        initial["gtts_prefix"] = "."
        if path == "form":
            initial["tts_prefix"] = "."
    await db.coll.insert_one(dict(initial))
    assert await db.reload_guild_cache(gid) == initial
    section = "general" if peer == "bot" else "tts"
    other = peer + "_prefix"
    field = f"{section}.{other}"
    choice = "?" if collision else "+"
    target = {kind + "_prefix": "?"}
    if kind == "gtts" and path != "direct":
        target["tts_prefix"] = "?"
    reply = panel_image = None
    # No modal, pausar depois de validar a entrada. No escritor direto, só
    # depois da última leitura, imediatamente antes do update condicional.
    owner, name = (db.coll, "update_one") if path == "direct" else (db, "set_guild_tts_defaults")
    write = getattr(owner, name)

    async def pause(*args, **kwargs):
        nonlocal reply, panel_image
        if reply is None:
            reply = await exchange(panel, "write", id=str(gid), field=field, choice=choice, botFirst=bot_first)
            if not bot_first:
                panel_image = await db.coll.find_one(key, {"_id": 0})
        return await write(*args, **kwargs)

    with patch.object(owner, name, pause):
        if path != "direct":
            submit = apply_form if path == "form" else apply
            ok, _, reason = await submit_modal(submit, db, gid, kind)
        else:
            try:
                assert await db.set_guild_tts_defaults(gid, **target) is None
                ok = True
            except ValueError as exc:
                ok, reason = False, str(exc)
    if not ok:
        assert "não podem ser iguais" in reason and all(LABELS[k] in reason for k in pair), reason
    assert reply is not None, "Não houve cruzamento"
    if bot_first:
        assert reply == "ready" and ok
        assert db.guild_cache[gid] == initial | target
        reply = await exchange(panel, "resume")

    raw = await db.coll.find_one(key, {"_id": 0})
    if not bot_first:
        assert db.guild_cache[gid] == raw
    if bot_first and collision:
        assert reply == {"checks": 1, "error": "invalid_setting", "field": field}
        expected = initial | target
    else:
        published = initial | {other: choice}
        if bot_first:
            published.update(target)
        assert reply == {"checks": 2 if bot_first else 1, "revision": 8, "prefixes": prefixes(published)}
        assert isinstance(raw["dashboard_updated_at"], int) and raw["dashboard_updated_at"] > 107
        expected = dict(
            published, dashboard_revision=8, dashboard_updated_at=raw["dashboard_updated_at"],
            dashboard_section_revisions={"tts": 7, section: 8}, dashboard_changed_sections=[section],
        )
        if not bot_first:
            # Inclusive o instante original da publicação deve sobreviver.
            assert panel_image == expected
        if not collision:
            expected.update(target)
    # O símbolo estava livre na abertura. Uma escolha nova do painel para
    # o gTTS também deve sobreviver, sem acionar a migração do legado.
    return ok, raw, expected


async def matrix(backend, mode, run_cases):
    """Executar os casos e conferir as imagens nas duas leituras após reinício."""
    from db import SettingsDB

    panel = await asyncio.create_subprocess_exec(
        "node", "--import", "tsx", str(Path(__file__).with_suffix(".mjs").resolve()), mode,
        cwd=backend, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    db = None
    try:
        uri = await exchange(panel)
        assert uri.startswith("mongodb://127.0.0.1:")
        db = SettingsDB(uri, "lab", "settings")
        await db._ensure_indexes()
        indexes = await db.coll.index_information()
        for name in ("guild_id_1_type_1", "guild_id_1_user_id_1_type_1"):
            assert indexes[name]["unique"]
        saved = await run_cases(panel, db, mode)
        db.client.close()
        assert await exchange(panel, "restart") == uri
        db = SettingsDB(uri, "lab", "settings")
        await db.load_cache()
        assert db.guild_cache == saved
        assert await db.coll.count_documents({}) == len(saved)
        for gid, raw in saved.items():
            assert await db.coll.find_one({"type": "guild", "guild_id": gid}, {"_id": 0}) == raw
            assert prefixes(db.get_guild_tts_defaults(gid)) == prefixes(raw)
            assert await db.reload_guild_cache(gid) == raw
            assert prefixes(db.get_guild_tts_defaults(gid)) == prefixes(raw)
            assert await exchange(panel, "read", id=str(gid)) == prefixes(raw)
        print(mode, len(saved), "imagens conferidas após reinício")
    finally:
        if db is not None:
            db.client.close()
        panel.stdin.close()
        assert await asyncio.wait_for(panel.wait(), timeout=90) == 0


async def verify_pairs(panel, db, mode, *, kinds, counts, failures):
    saved = {}
    cases = product(counts, permutations(kinds, 2), [True, False], [True, False])
    for gid, case in enumerate(cases, start=123456789012346601):
        path, pair, bot_first, collision = case
        ok, raw, expected = await dispute(panel, db, gid, *case)
        saved[gid] = raw
        should_accept = bot_first or not collision
        counter = counts[path]
        counter["disputas"] += int(collision)
        counter["duplicatas"] += int(len(set(prefixes(raw))) != 5)
        counter["falsos_sucessos"] += int(not should_accept and ok)
        counter["compatíveis"] += int(not collision and ok and raw == expected)
        other = pair[1] + "_prefix"
        counter["perdas_indevidas_painel"] += int(not bot_first and raw[other] != expected[other])
        if raw != expected or ok != should_accept:
            order = "bot primeiro" if bot_first else "painel primeiro"
            failures.append((mode, path, pair, order, collision, ok, raw["dashboard_revision"], prefixes(raw)))
    return saved


async def run(backend, all_prefixes):
    failures = []
    kinds = LABELS if all_prefixes else ("bot", "atts")
    total = 80 if all_prefixes else 8
    counts = {path: Counter() for path in ("modal", "direct", "form")}
    run_cases = partial(verify_pairs, kinds=kinds, counts=counts, failures=failures)
    for mode in ("standalone", "replica"):
        await matrix(backend, mode, run_cases)
    for path, result in counts.items():
        print(path, dict(result))
    assert not failures, failures
    for result in counts.values():
        assert result == {
            "disputas": total, "duplicatas": 0, "falsos_sucessos": 0, "compatíveis": total,
            "perdas_indevidas_painel": 0,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", type=Path)
    parser.add_argument("--all-prefixes", action="store_true", help="testar os 20 pares dos cinco prefixos")
    args = parser.parse_args()
    if not __debug__ or not Path("db.py").is_file():
        parser.error("Use Python sem -O na raiz da cópia do bot a testar")
    sys.path.insert(0, str(Path.cwd()))
    with TemporaryDirectory() as tmp:
        sys.modules["config"] = SimpleNamespace(TTS_TEMP_DIR=tmp, TTS_PIPER_MODEL_NAME="fake")
        from cogs.tts.utils.panel_apply import _apply_server_prefix_from_modal as apply

        asyncio.run(run(args.backend, args.all_prefixes))
