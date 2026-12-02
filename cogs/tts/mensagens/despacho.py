from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .preparacao import PayloadTTSMensagem, preparar_payload_tts_mensagem


@dataclass(slots=True)
class ResultadoDespachoMensagem:
    payload: PayloadTTSMensagem | None
    enqueued: bool
    dropped_count: int
    deduplicated: bool
    dispatch_ms: float
    payload_ms: float


async def despachar_mensagem_tts(
    cog: Any,
    message: Any,
    *,
    guild_defaults: dict | None,
    active_prefix: str,
    forced_engine: str,
    construir_payload: Callable[..., Awaitable[PayloadTTSMensagem | None]] | None = None,
    received_at_monotonic: float | None = None,
    voice_channel: Any | None = None,
    existing_voice_only: bool = False,
) -> ResultadoDespachoMensagem:
    dispatch_started = time.monotonic()
    payload_started = time.monotonic()
    construtor_payload = construir_payload or preparar_payload_tts_mensagem
    destination = {"voice_channel": voice_channel, "existing_voice_only": existing_voice_only} if voice_channel is not None else {}
    payload = await construtor_payload(
        cog,
        message,
        guild_defaults=guild_defaults,
        active_prefix=active_prefix,
        forced_engine=forced_engine,
        **destination,
    )
    payload_ms = (time.monotonic() - payload_started) * 1000.0
    if hasattr(cog, "_record_message_payload_timing"):
        try:
            cog._record_message_payload_timing(payload_ms)
        except Exception:
            pass
    if payload is None:
        return ResultadoDespachoMensagem(None, False, 0, False, (time.monotonic() - dispatch_started) * 1000.0, payload_ms)

    payload.queue_item.message_id = int(getattr(message, "id", 0) or 0)
    payload.queue_item.text_channel_id = int(getattr(message.channel, "id", 0) or 0)
    payload.queue_item.enqueued_at_monotonic = dispatch_started
    payload.queue_item.received_at_monotonic = received_at_monotonic if received_at_monotonic is not None else dispatch_started
    state = cog._get_state(message.guild.id)
    state.last_text_channel_id = getattr(message.channel, "id", None)
    items = [payload.queue_item]
    expand = getattr(cog, "_expand_tts_queue_item", None)
    if callable(expand):
        try:
            items = list(expand(payload.queue_item)) or [payload.queue_item]
        except Exception:
            items = [payload.queue_item]

    enqueued = False
    dropped_count = 0
    deduplicated = False
    enqueue_group = getattr(cog, "_enqueue_tts_items", None)
    if callable(enqueue_group):
        enqueued, dropped_count, deduplicated = await enqueue_group(message.guild.id, items)
    else:
        for item in items:
            item_enqueued, item_dropped, item_dedup = await cog._enqueue_tts_item(message.guild.id, item)
            enqueued = enqueued or bool(item_enqueued)
            dropped_count += int(item_dropped or 0)
            deduplicated = deduplicated or bool(item_dedup)
    if enqueued:
        record_channel = getattr(getattr(cog, "bot", None), "record_tts_channel_for_updates", None)
        if callable(record_channel):
            try:
                record_channel(int(message.guild.id), int(message.channel.id))
            except Exception:
                pass  # Indexação é opcional; nunca interfere na fala.
    dispatch_ms = (time.monotonic() - dispatch_started) * 1000.0
    return ResultadoDespachoMensagem(payload, enqueued, dropped_count, deduplicated, dispatch_ms, payload_ms)
