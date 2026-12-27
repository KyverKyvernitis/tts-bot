"""Rodada 8. Prova de Órion com o modal aberto durante o PATCH do painel.

Na raiz do bot, com OSAKA_TEST_MONGOD e npm ci no backend de Atlas.

    python3 -B /caminho/tests/verify_rust_tts_prefix_modal.py /painel/dashboard/backend [--revalidate]
"""
import argparse
import asyncio
from collections import Counter
from functools import partial
from itertools import product
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace
from unittest.mock import patch

from verify_rust_tts_prefixes import (
    LABELS, check_modal, exchange, matrix, modal_context, open_form, prefixes,
)


async def open_modal(db, gid, kind, target):
    key = {"type": "guild", "guild_id": gid}
    initial = dict(
        key, dashboard_revision=7, dashboard_updated_at=107, dashboard_section_revisions={"tts": 7},
        dashboard_changed_sections=["tts"], tts_enabled=True, tts_last_disabled_revision=3,
        bot_prefix="!", atts_prefix="%", teto_prefix="'", edge_prefix=",", gtts_prefix=".",
        tts_defaults={"voice": "antiga", "rate": "+0%"}, tts_access={"voice_required": True},
        tts_voice_channel_id=422, tts_voice_session_id="sessao-original",
    )
    await db.coll.insert_one(dict(initial))
    assert await db.reload_guild_cache(gid) == initial
    cog, interaction, message = modal_context(db, gid)
    form = kind == "coletivo"
    if form:
        modal = open_form(cog, interaction, prefix_kind="bot", prefix=target, panel_message=message)
    else:
        cog._apply_server_prefix_from_modal = MethodType(TTSVoice._apply_server_prefix_from_modal, cog)
        modal = CLASSES[kind](cog, message, interaction.user.id, gid)
        modal.new_prefix._refresh_state(interaction, {"value": target})
    return key, initial, cog, interaction, message, modal


async def dispute(panel, db, gid, kind, refresh, choice):
    key, initial, cog, interaction, message, modal = await open_modal(db, gid, kind, "?")
    form = kind == "coletivo"

    # Só a recarga muda de posição. O modal é o mesmo que abriu na revisão 7.
    result = await exchange(panel, "patch", id=str(gid), choice=choice)
    published = await db.coll.find_one(key, {"_id": 0})
    stamp = published["dashboard_updated_at"]
    assert isinstance(stamp, int) and stamp > 107
    assert published == dict(
        initial, gtts_prefix=choice, dashboard_revision=8, dashboard_updated_at=stamp,
        dashboard_section_revisions={"tts": 8},
    )
    assert result == {"revision": 8, "prefixes": prefixes(published)}
    if refresh:
        assert await db.reload_guild_cache(gid) == published
    assert db.guild_cache[gid] == (published if refresh else initial)
    await modal.on_submit(interaction)
    ok, title, reason = check_modal(cog, interaction, message, "?", form=form)
    target = "bot" if form else kind
    if not ok:
        assert title == "Prefixo inválido" and "não podem ser iguais" in reason
        assert LABELS[target] in reason and "gTTS" in reason
    raw = await db.coll.find_one(key, {"_id": 0})
    assert db.guild_cache[gid] == raw
    assert await exchange(panel, "read", id=str(gid)) == prefixes(raw)
    expected = published if choice == "?" else published | {target + "_prefix": "?"}
    return raw, expected, ok


async def verify_modals(panel, db, mode, *, counts, failures):
    saved = {}
    cases = product([*CLASSES, "coletivo"], [False, True], ["?", "#"])
    for gid, case in enumerate(cases, start=123456789012346900):
        kind, refresh, choice = case
        with patch.object(db.coll, "update_one", wraps=db.coll.update_one) as write:
            raw, expected, ok = await dispute(panel, db, gid, *case)
        writes = write.call_count
        saved[gid] = raw
        accept = choice != "?"
        counts["perdas_gtts"] += int(raw["gtts_prefix"] != choice)
        counts["falsos_sucessos"] += int(ok and not accept)
        counts["escritas_em_conflito"] += 0 if accept else writes
        counts["revisões_extras"] += int(raw["dashboard_revision"] != 8)
        if raw != expected or ok != accept or writes != int(accept):
            failures.append((mode, kind, refresh, choice, ok, writes, prefixes(raw)))
        elif accept:
            counts["compatíveis"] += 1
        elif kind == "coletivo":
            counts["recusas_coletivo"] += 1
        else:
            counts["recusas_com_recarga" if refresh else "recusas_sem_recarga"] += 1
    return saved


async def verify_revalidation(panel, db, mode):
    """Uma escolha pode mudar e voltar antes mesmo de o update chegar ao Mongo."""
    saved = {}
    # Número de documentos casados em cada tentativa do bot, na ordem.
    cases = {
        "volta antes do envio": [],
        "volta durante a escrita": [0],
        "símbolo liberado": [0, 1],
        "edição independente": [0, 1],
        "migração original": [1],
    }
    for gid, (case, expected) in enumerate(cases.items(), start=123456789012348100):
        key, initial, cog, interaction, message, modal = await open_modal(db, gid, "bot", ".")
        write = db.coll.update_one
        matched = []
        published = initial

        async def publish():
            nonlocal published
            independent = case == "edição independente"
            choices = ["#"] if case == "símbolo liberado" else ["#", "%" if independent else "."]
            for revision, choice in enumerate(choices, start=8):
                if independent:
                    result = await exchange(panel, "write", id=str(gid), field="tts.atts_prefix", choice=choice)
                else:
                    result = await exchange(panel, "patch", id=str(gid), choice=choice)
                published = await db.reload_guild_cache(gid)
                assert result["revision"] == published["dashboard_revision"] == revision
                assert result["prefixes"] == prefixes(published)
                assert published["atts_prefix" if independent else "gtts_prefix"] == choice

        async def pause(*args, **kwargs):
            if not matched and case not in ("volta antes do envio", "migração original"):
                await publish()
            result = await write(*args, **kwargs)
            matched.append(result.matched_count)
            return result

        if case == "volta antes do envio":
            await publish()
        with patch.object(db.coll, "update_one", pause):
            await modal.on_submit(interaction)
        ok, title, reason = check_modal(cog, interaction, message, ".", form=False)
        assert matched == expected and ok == (1 in expected), (mode, case, matched, ok)
        if not ok:
            assert title == "Prefixo inválido" and "não podem ser iguais" in reason
            assert "bot" in reason and "gTTS" in reason
        wanted = dict(published)
        if ok:
            wanted["bot_prefix"] = "."
            if published["gtts_prefix"] == ".":
                wanted.update(gtts_prefix="!", tts_prefix="!")
        assert await db.coll.find_one(key, {"_id": 0}) == db.guild_cache[gid] == wanted
        assert await exchange(panel, "read", id=str(gid)) == prefixes(wanted)
        saved[gid] = wanted
    return saved


async def run(backend, revalidate):
    counts, failures = Counter(), []
    run_cases = partial(verify_modals, counts=counts, failures=failures)
    for mode in ("standalone", "replica"):
        await matrix(backend, mode, run_cases)
    print(f"{40 - len(failures)}/40", dict(counts))
    assert not failures, failures
    assert counts == {
        "perdas_gtts": 0, "falsos_sucessos": 0, "escritas_em_conflito": 0, "revisões_extras": 0,
        "compatíveis": 20, "recusas_coletivo": 4, "recusas_com_recarga": 8, "recusas_sem_recarga": 8,
    }
    if revalidate:
        for mode in ("standalone", "replica"):
            await matrix(backend, mode, verify_revalidation)
        print("10/10 verificações adicionais de migração e concorrência")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", type=Path)
    parser.add_argument("--revalidate", action="store_true", help="exercitar alterações entre plano e escrita")
    args = parser.parse_args()
    if not __debug__ or not Path("db.py").is_file():
        parser.error("Use Python sem -O na raiz da cópia do bot a testar")
    sys.path.insert(0, str(Path.cwd()))
    with TemporaryDirectory() as tmp:
        sys.modules["config"] = SimpleNamespace(TTS_TEMP_DIR=tmp, TTS_PIPER_MODEL_NAME="fake")
        from cogs.tts.cog import TTSVoice
        from cogs.tts.interface import modais_simples as modals

        CLASSES = {
            "bot": modals.ModalPrefixoBot, "atts": modals.ModalPrefixoATTS,
            "teto": modals.ModalPrefixoTeto, "edge": modals.ModalPrefixoEdge,
        }
        asyncio.run(run(args.backend, args.revalidate))
