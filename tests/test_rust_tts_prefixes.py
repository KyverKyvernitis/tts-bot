"""O modal e o escritor de prefixos devem recusar uma escolha que ficou inválida."""
from copy import deepcopy
from functools import partial
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from test_rust_tts_guild_writes import Collection, GUILD, assert_persisted, open_bot
from verify_rust_tts_prefixes import submit_modal


with patch.dict(sys.modules, {
    "discord": SimpleNamespace(Interaction=object, Message=object),
    "cogs.tts.common": SimpleNamespace(validate_mode=None),
}):
    from cogs.tts.utils.panel_apply import _apply_server_prefix_from_modal


submit = partial(submit_modal, _apply_server_prefix_from_modal)
pytestmark = pytest.mark.asyncio


async def test_prefix_requires_permission_before_writing():
    coll = Collection()
    db = await open_bot(coll)
    ok, title, _ = await submit(db, GUILD, "bot", kick=False)
    assert not ok and title == "Sem permissão"
    assert not coll.writes


@pytest.mark.parametrize("kind, other", [("bot", "atts_prefix"), ("atts", "bot_prefix")])
async def test_modal_accepts_a_prefix_released_since_the_last_cache_read(kind, other):
    coll = Collection()
    coll.guild[other] = "?"
    db = await open_bot(coll)
    coll.guild[other] = "+"
    expected = dict(deepcopy(coll.guild), **{kind + "_prefix": "?"})

    ok, _, _ = await submit(db, GUILD, kind)

    assert ok and len(coll.writes) == 1
    assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)


@pytest.mark.parametrize("kind, other", [("bot", "atts_prefix"), ("atts", "bot_prefix")])
@pytest.mark.parametrize("modal", [False, True], ids=["direct", "modal"])
@pytest.mark.parametrize("chosen", ["?", "+"], ids=["conflict", "compatible"])
async def test_panel_publishes_between_read_and_update(kind, other, modal, chosen):
    coll = Collection()
    coll.guild.update(bot_prefix="!", atts_prefix="%")
    db = await open_bot(coll)
    section = "general" if other == "bot_prefix" else "tts"
    expected = dict(
        coll.guild, **{other: chosen}, dashboard_revision=8, dashboard_updated_at=108,
        dashboard_section_revisions={"tts": 7, section: 8}, dashboard_changed_sections=[section],
    )
    coll.before_update = lambda: coll.guild.update(deepcopy(expected))
    target = {kind + "_prefix": "?"}
    if modal:
        ok, _, reason = await submit(db, GUILD, kind)
        assert ok is (chosen != "?")
        if not ok:
            assert "bot e Piper não podem ser iguais" in reason
    elif chosen == "?":
        with pytest.raises(ValueError, match="bot e Piper não podem ser iguais"):
            await db.set_guild_tts_defaults(GUILD, **target)
    else:
        await db.set_guild_tts_defaults(GUILD, **target)

    assert coll.before_update is None
    if chosen != "?":
        expected.update(target)
    assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)
