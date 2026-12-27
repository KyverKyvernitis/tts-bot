"""#31. Reentrega simultânea do coletivo, falhas e independência entre formulários."""
import asyncio
from copy import deepcopy
import sys
from unittest.mock import AsyncMock

import pytest

from test_rust_tts_prefix_open import (
    GUILD, OTHER, OpenModal, ViewStore, open_bot, panel_apply, publish, start,
)


pytestmark = pytest.mark.asyncio
FIELDS = ("bot_prefix", "atts_prefix", "teto_prefix", "edge_prefix", "gtts_prefix")


class Deliveries:
    def __init__(self):
        self.store = ViewStore(None)
        self.tasks = []
        self.store.add_task = self.tasks.append

    def add(self, form):
        self.store.add_view(form.modal)
        form.modal.on_error = AsyncMock()

    def dispatch(self, form, *, changed=False, ident=16, user=5):
        interaction = form.interaction()
        interaction.id, interaction.user.id = ident, user
        data = [
            dict(type=4, custom_id=item.custom_id, value=alternate if changed else value)
            for (item, value), alternate in zip(form.inputs, "^&=|/", strict=True)
        ]
        count = len(self.tasks)
        self.store.dispatch_modal(form.modal.custom_id, interaction, data, {})
        return interaction, self.tasks[count] if len(self.tasks) > count else None


async def discarded(delivery):
    interaction, task = delivery
    if task is not None:
        await asyncio.wait_for(task, 3)
    interaction.response.send_message.assert_not_awaited()
    interaction.followup.send.assert_not_awaited()


async def persisted(db, expected, attempts):
    assert len(db.coll.writes) == attempts
    assert db.coll.docs == expected
    fresh = await open_bot(db.coll, restart=True)
    assert db.guild_cache == fresh.guild_cache
    for gid in (GUILD, OTHER):
        assert db.guild_cache[gid] == await fresh.reload_guild_cache(gid)


@pytest.mark.parametrize("kind", [*FIELDS, "all"])
@pytest.mark.parametrize("changed", [False, True], ids=["same", "altered"])
@pytest.mark.parametrize("pause_at", ["writer", "announcement"])
async def test_concurrent_duplicate_cannot_change_first_intent(kind, changed, pause_at, monkeypatch):
    db = await start(gtts_prefix=".", tts_prefix=".")
    choices = dict(zip(FIELDS, "?:;~+")) if kind == "all" else {kind: "?"}
    form = OpenModal(db, collective=True, **choices)
    events = Deliveries()
    events.add(form)
    expected = deepcopy(db.coll.docs)
    expected[0].update(choices)
    if "gtts_prefix" in choices:
        expected[0]["tts_prefix"] = choices["gtts_prefix"]
    entered, resume = asyncio.Event(), asyncio.Event()
    write = db.set_guild_tts_defaults
    announce = form.cog._announce_panel_change

    async def pause():
        if not entered.is_set():
            entered.set()
            await resume.wait()

    async def save(*args, **kwargs):
        if pause_at == "writer":
            await pause()
        return await write(*args, **kwargs)

    async def notice(*args, **kwargs):
        if pause_at == "announcement":
            await pause()

    setter = AsyncMock(side_effect=save)
    monkeypatch.setattr(db, "set_guild_tts_defaults", setter)
    announce.side_effect = notice
    _, first = events.dispatch(form)
    try:
        if pause_at == "writer":
            # As duas entregas entram na fila antes de a primeira tarefa executar.
            duplicate = events.dispatch(form, changed=changed)
        await asyncio.wait_for(entered.wait(), 3)
        if pause_at == "announcement":
            await persisted(db, expected, 1)
            publish(db, **dict(zip(choices, "#$@*-")))
            await db.reload_guild_cache(GUILD)
            expected = deepcopy(db.coll.docs)
            duplicate = events.dispatch(form, changed=changed)
        await discarded(duplicate)
        setter.assert_awaited_once()
        assert len(db.coll.writes) == int(pause_at == "announcement")
    finally:
        resume.set()
        await asyncio.wait_for(first, 3)
    form.modal.on_error.assert_not_awaited()
    form.cog._panel_update_after_change.assert_awaited_once()
    announce.assert_awaited_once()
    await persisted(db, expected, 1)


@pytest.mark.parametrize("cancel", [False, True], ids=["error", "cancel"])
async def test_failed_response_after_write_never_reopens_form(cancel):
    db = await start(gtts_prefix=".")
    form = OpenModal(db, collective=True, bot_prefix="?")
    events = Deliveries()
    events.add(form)
    replying = asyncio.Event()

    async def reply(*args, **kwargs):
        replying.set()
        if cancel:
            await asyncio.Future()
        raise TimeoutError("resposta indisponível")

    form.cog._panel_update_after_change.side_effect = reply
    _, first = events.dispatch(form)
    await asyncio.wait_for(replying.wait(), 3)
    if cancel:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    else:
        await asyncio.wait_for(first, 3)
        form.modal.on_error.assert_awaited_once()
        assert isinstance(form.modal.on_error.await_args.args[1], TimeoutError)
    assert db.coll.guild["bot_prefix"] == "?"
    publish(db, bot_prefix="#")
    await db.reload_guild_cache(GUILD)
    expected = deepcopy(db.coll.docs)
    form.cog._panel_update_after_change.side_effect = None
    await discarded(events.dispatch(form, changed=True))
    assert len(events.tasks) == 1  # A falha também libera o registro no ViewStore.
    form.cog._panel_update_after_change.assert_awaited_once()
    form.cog._announce_panel_change.assert_not_awaited()
    await persisted(db, expected, 1)


@pytest.mark.parametrize("fault", ["before", "after"])
async def test_uncertain_database_result_requires_a_fresh_form(fault, monkeypatch):
    monkeypatch.setitem(sys.modules, "cogs.tts.utils.panel_apply", panel_apply)
    db = await start(gtts_prefix=".")
    form = OpenModal(db, collective=True, bot_prefix="?")
    db.coll.timeout = fault
    first = form.interaction()
    for item, value in form.inputs:
        item._refresh_state(first, {"value": value})
    await form.modal.on_submit(first)
    first.response.send_message.assert_awaited_once()
    assert first.response.send_message.await_args.kwargs["ephemeral"] is True
    assert first.response.send_message.await_args.kwargs["embed"][0] is False
    assert db.coll.guild["bot_prefix"] == ("!" if fault == "before" else "?")
    expected = deepcopy(db.coll.docs)
    # Reentrega direta, sem depender da remoção pelo ViewStore.
    second = form.interaction()
    await form.modal.on_submit(second)
    second.response.send_message.assert_not_awaited()
    form.cog._panel_update_after_change.assert_not_awaited()
    form.cog._announce_panel_change.assert_not_awaited()
    await persisted(db, expected, 1)
    fresh = OpenModal(db, collective=True, bot_prefix="#")
    events = Deliveries()
    events.add(fresh)
    _, task = events.dispatch(fresh, ident=17)
    await asyncio.wait_for(task, 3)
    expected[0]["bot_prefix"] = "#"
    fresh.cog._announce_panel_change.assert_awaited_once()
    await persisted(db, expected, 2)


@pytest.mark.parametrize("gid", [GUILD, OTHER])
@pytest.mark.parametrize("user", [5, 6])
async def test_independent_forms_share_cog_without_blocking_each_other(gid, user):
    db = await start(gtts_prefix=".")
    first = OpenModal(db, collective=True, bot_prefix="?")
    second = OpenModal(db, gid=gid, collective=True, gtts_prefix="#")
    second.modal.cog = second.cog = first.cog
    events = Deliveries()
    events.add(first)
    events.add(second)
    expected = deepcopy(db.coll.docs)
    expected[0]["bot_prefix"] = "?"
    expected[0 if gid == GUILD else 2].update(gtts_prefix="#", tts_prefix="#")
    entered, resume = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await resume.wait()

    announce = first.cog._announce_panel_change
    announce.side_effect = hold
    _, task = events.dispatch(first)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        _, other = events.dispatch(second, ident=17, user=user)
        await asyncio.wait_for(other, 3)
        assert not task.done()
        await persisted(db, expected, 2)
    finally:
        resume.set()
        await asyncio.wait_for(task, 3)
    first.modal.on_error.assert_not_awaited()
    second.modal.on_error.assert_not_awaited()
    assert announce.await_count == 2
    await persisted(db, expected, 2)
