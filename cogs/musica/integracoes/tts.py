from __future__ import annotations

import contextlib
from typing import Any

from ...tts.uso_para_anuncios import registrar_reproducao_tts
from ..runtime_telefone.agente.efeitos import payload_efeitos_tts


_VOICE_LOG_THROTTLE: dict[tuple[int, str], float] = {}


class _TTVPerformancePlaybackError(RuntimeError):
    """Report a performance failure without substituting a text-only voice."""

    code = "ttv_singing_failed"


def _permitir_log_voz(guild_id: int, motivo: str, *, agora: float, intervalo: float = 20.0) -> bool:
    chave = (int(guild_id), str(motivo))
    proximo = float(_VOICE_LOG_THROTTLE.get(chave, 0.0) or 0.0)
    if agora < proximo:
        return False
    _VOICE_LOG_THROTTLE[chave] = agora + max(1.0, float(intervalo))
    # Evita crescimento indefinido em processos muito longos sem criar timer.
    if len(_VOICE_LOG_THROTTLE) > 512:
        expirados = [key for key, deadline in _VOICE_LOG_THROTTLE.items() if deadline <= agora]
        for key in expirados[:256]:
            _VOICE_LOG_THROTTLE.pop(key, None)
    return True


def _roteador(bot: Any):
    return getattr(bot, "audio_router", None) if bot is not None else None


def musica_ativa(bot: Any, guild_id: int) -> bool:
    router = _roteador(bot)
    metodo = getattr(router, "is_music_active", None)
    if not callable(metodo):
        return False
    with contextlib.suppress(Exception):
        return bool(metodo(int(guild_id)))
    return False


def lavalink_ativo(bot: Any, guild_id: int) -> bool:
    """Compatibilidade temporária enquanto o backend legado ainda existe."""
    router = _roteador(bot)
    metodo = getattr(router, "is_lavalink_active_for_guild", None)
    if not callable(metodo):
        return False
    with contextlib.suppress(Exception):
        return bool(metodo(int(guild_id)))
    return False


def eh_cliente_voz_lavalink(vc: Any) -> bool:
    """Reconhece o voice client Wavelink sem espalhar esse detalhe pelo TTS."""
    if vc is None:
        return False
    module = str(getattr(type(vc), "__module__", "") or "")
    qualname = str(getattr(type(vc), "__qualname__", "") or getattr(type(vc), "__name__", "") or "")
    return module.startswith("wavelink") or (
        qualname == "Player" and hasattr(vc, "node") and hasattr(vc, "play")
    )


def deve_bloquear_voz_tts_local(bot: Any, guild_id: int) -> bool:
    router = _roteador(bot)
    metodo = getattr(router, "should_block_tts_local_voice", None)
    if callable(metodo):
        with contextlib.suppress(Exception):
            return bool(metodo(int(guild_id)))
    return lavalink_ativo(bot, guild_id)


def deve_adiar_auto_leave_tts(bot: Any, guild_id: int) -> bool:
    router = _roteador(bot)
    metodo = getattr(router, "should_defer_tts_auto_leave", None)
    if not callable(metodo):
        return False
    with contextlib.suppress(Exception):
        return bool(metodo(int(guild_id)))
    return False


async def atualizar_ocupacao_ou_agendar_idle(
    bot: Any,
    guild_id: int,
    *,
    auto_leave_enabled: bool,
    apenas_bots_ou_vazio: bool,
) -> bool:
    """Aplica a política musical de auto-leave e informa se o TTS deve adiar."""
    router = _roteador(bot)
    if router is None or not deve_adiar_auto_leave_tts(bot, guild_id):
        return False

    occupancy_update = getattr(router, "handle_music_voice_occupancy_update", None)
    if callable(occupancy_update):
        with contextlib.suppress(Exception):
            await occupancy_update(int(guild_id), auto_leave_enabled=bool(auto_leave_enabled))
            return True

    if apenas_bots_ou_vazio:
        schedule_idle = getattr(router, "schedule_music_idle_disconnect", None)
        if callable(schedule_idle):
            with contextlib.suppress(Exception):
                await schedule_idle(int(guild_id))
    return True


async def agendar_idle_musica(bot: Any, guild_id: int) -> None:
    router = _roteador(bot)
    metodo = getattr(router, "schedule_music_idle_disconnect", None)
    if callable(metodo):
        with contextlib.suppress(Exception):
            await metodo(int(guild_id))


def deve_rotear_tts_para_agente(bot: Any, guild_id: int, channel_id: int) -> bool:
    router = _roteador(bot)
    metodo = getattr(router, "should_route_tts_to_music_agent", None)
    if not callable(metodo):
        return False
    with contextlib.suppress(Exception):
        return bool(metodo(int(guild_id), int(channel_id)))
    return False




async def revalidar_rota_tts_agente(bot: Any, guild_id: int, channel_id: int) -> bool:
    """Revalida a posse remota somente quando o espelho local pode estar stale."""
    router = _roteador(bot)
    metodo = getattr(router, "revalidate_tts_music_agent_route", None)
    if not callable(metodo):
        return deve_rotear_tts_para_agente(bot, guild_id, channel_id)
    with contextlib.suppress(Exception):
        return bool(await metodo(int(guild_id), int(channel_id)))
    return deve_rotear_tts_para_agente(bot, guild_id, channel_id)

def suporta_cache_tts_agente(bot: Any) -> bool:
    return bool(getattr(_roteador(bot), "_supports_tts_cached_audio", False))


async def tocar_tts_via_agente(bot: Any, **kwargs):
    router = _roteador(bot)
    metodo = getattr(router, "play_tts_via_music_agent", None)
    if not callable(metodo):
        raise RuntimeError("integração TTS/Music Agent indisponível")
    return await metodo(**kwargs)


def erro_agente_permite_fallback_local(bot: Any, guild_id: int, exc: Exception | str) -> bool:
    texto = str(exc or "").lower()
    # Confirmed worker absence invalidates the remote ownership claim. Local
    # Edge/gTTS can continue; an actual local music player remains protected
    # by the voice-client ownership checks in preparar_cliente_voz_tts.
    if type(exc).__name__ == "MusicWorkerUnavailable" or "nenhum worker online" in texto or "no worker online" in texto:
        return True
    if not musica_ativa(bot, guild_id):
        return True
    return any(
        marcador in texto
        for marcador in (
            "sem sessão musical ativa",
            "no active music",
            "no music session",
            "music session",
        )
    )


def roteador_suporta_tts(bot: Any) -> bool:
    return callable(getattr(_roteador(bot), "play_tts", None))


def roteador_suporta_preparo_tts(bot: Any) -> bool:
    return bool(getattr(_roteador(bot), "supports_prepared_tts_source", False))


def permite_streaming_tts_mixer_local(bot: Any, guild_id: int, vc: Any = None) -> bool:
    metodo = getattr(_roteador(bot), "should_allow_local_tts_streaming", None)
    if callable(metodo):
        with contextlib.suppress(Exception):
            return bool(metodo(int(guild_id), vc=vc))
    return False


async def tocar_tts_via_roteador(bot: Any, *, prepared: Any = None, **kwargs):
    router = _roteador(bot)
    metodo = getattr(router, "play_tts", None)
    if not callable(metodo):
        return None
    if prepared is not None:
        kwargs["prepared"] = prepared
    return normalizar_resultado_rota_tts(await metodo(**kwargs))


async def preparar_fallback_local_apos_lavalink(bot: Any, guild: Any, vc: Any, *, reason: str):
    router = _roteador(bot)
    metodo = getattr(router, "prepare_tts_local_fallback_after_lavalink_failure", None)
    if not callable(metodo):
        return None
    return await metodo(guild, vc, reason=reason)


async def cancelar_tts_remoto(owner: Any, item: Any, *, destino_musica: Any = None) -> None:
    """Cancela um overlay TTS ativo no Music Agent sem expor o protocolo ao TTS."""
    if not getattr(item, "_tts_remote_active", False):
        return
    item._tts_remote_active = False
    strict = getattr(item, "_tts_remote_existing_voice", False)
    item._tts_remote_existing_voice = False
    payload = {
        "action": "cancel_tts",
        "guild_id": int(getattr(item, "guild_id", 0) or 0),
        "tts_request_id": getattr(item, "request_id", None),
        "timeout_seconds": 2,
    }
    if strict:
        payload["require_existing_voice"] = True
    elif destino_musica is not None:
        from ..agente_telefone.protocolo import montar_comando
        from ..agente_telefone.roteamento import post_json_destino

        with contextlib.suppress(Exception):
            await post_json_destino(destino=destino_musica, payload=montar_comando(**payload), timeout_seconds=2)
        return
    requester = getattr(owner, "_request_phone_worker_json", None)
    if not callable(requester):
        return
    with contextlib.suppress(Exception):
        await requester(
            task="voice_agent_cancel_tts_existing" if strict else "music_agent_command",
            payload=payload,
            timeout_seconds=2,
            max_audio_mb=1,
            raise_on_worker_error=False,
        )


def resposta_tts_remoto_confirmada(result: Any, request_id: str) -> dict[str, Any] | None:
    """A confirmed before-frame failure permits fallback; a missing receipt does not."""
    if not isinstance(result, dict) or not request_id:
        return None
    receipt = result.get("worker_result")
    if not isinstance(receipt, dict):
        return None
    if (receipt.get("tts_request_id") != request_id
            or type(receipt.get("ok")) is not bool
            or result.get("ok") is not receipt["ok"]
            or type(receipt.get("first_frame_observed")) is not bool
            or (receipt["ok"] and not receipt["first_frame_observed"])):
        return None
    return receipt


def bloqueio_tts_direto_por_musica(bot: Any, guild_id: int, voice_agent: Any) -> str | None:
    """Retorna o motivo musical que impede a rota TTS direta, se houver."""
    if musica_ativa(bot, guild_id):
        return "music_active_uses_music_agent_tts_route"
    if isinstance(voice_agent, dict) and voice_agent and voice_agent.get("music_ready") is False:
        return "music_agent_not_ready"
    return None


async def rotear_item_tts_para_musica(
    owner: Any,
    guild: Any,
    item: Any,
    audio_task: Any,
) -> tuple[bool, Any]:
    """Tenta reproduzir um item TTS pela sessão musical ativa.

    Retorna ``(consumido, proxima_audio_task)``. Quando o Music Agent assume o
    item, toda a política de cache, overlay, métricas e fallback fica neste
    domínio, evitando que ``cogs/tts`` implemente detalhes de música.
    """
    import asyncio
    import logging
    import time

    logger = logging.getLogger("cogs.musica.integracoes.tts")
    bot = getattr(owner, "bot", None)
    guild_id = int(getattr(guild, "id", 0) or 0)
    channel_id = int(getattr(item, "channel_id", 0) or 0)
    if bool(getattr(item, "_skip_music_agent_tts_route", False)):
        return False, audio_task
    route_music = deve_rotear_tts_para_agente(bot, guild_id, channel_id)
    if not route_music:
        route_music = await revalidar_rota_tts_agente(bot, guild_id, channel_id)
    if not route_music:
        return False, audio_task

    # Singing/effects must reach the musical session as verified rendered audio.
    # Its text-only synthesis endpoint does not understand the performance score.
    performance = (getattr(item, "ttv_score", None) is not None
                   or getattr(item, "ttv_segments", None) is not None
                   or getattr(item, "ttv_arrangement", None) is not None)
    arrangement = getattr(item, 'ttv_arrangement', None)
    if performance:
        if not suporta_cache_tts_agente(bot):
            raise RuntimeError(
                "O worker de música precisa aceitar áudio pronto para reproduzir "
                "canto e efeitos de TTV. Atualize o worker e tente novamente."
            )
        if arrangement is not None and owner._estimate_playback_timeout(item) > 90.0:
            # Both the immutable phone bridge and musical overlay clamp to
            # 90s. Do not transfer ownership, truncate, or stop active music.
            raise _TTVPerformancePlaybackError(
                "Este arranjo ultrapassa o limite de 90 segundos da sessão musical. "
                "Encerre a música para reproduzir o arranjo completo pela VPS."
            )

    if audio_task is not None and not audio_task.done():
        audio_task.cancel()
        with contextlib.suppress(BaseException):
            await audio_task
    elif audio_task is not None and not audio_task.cancelled():
        with contextlib.suppress(Exception):
            routed_path, routed_cleanup = audio_task.result()
            if routed_cleanup and routed_path:
                await owner._discard_edge_stream_path(routed_path)
    audio_task = None

    dequeue_started_at = float(getattr(item, "_dequeued_at_monotonic", time.monotonic()))
    use_native = False
    destino_musica = None
    item._tts_remote_active = False
    try:
        cached_payload: dict[str, Any] = {}
        compatible_with_native = getattr(owner, "_native_existing_phone_voice_compatible", None)
        check_session = getattr(owner, "_native_existing_phone_voice_session", None)
        play_existing = getattr(owner, "_play_native_existing_worker_voice", None)
        use_native = callable(compatible_with_native) and compatible_with_native(guild, item)
        native_session = None
        if use_native:
            if callable(check_session) and callable(play_existing):
                native_session = check_session(guild, item)
            if not native_session:
                raise RuntimeError("TTS nativo sem sessão de voz confirmada")
        supports_cache = suporta_cache_tts_agente(bot)
        if supports_cache:
            await owner._maybe_attach_prebuilt_direct_tts_audio(
                cached_payload,
                item,
                generate_if_missing=not use_native,
            )
            cached_payload.setdefault("cache_key", owner._cache_key(item))
            cached_payload["tld"] = getattr(item, "tld", None)
            cached_payload["tts_request_id"] = getattr(item, "request_id", None)

        if performance:
            import base64
            import binascii
            import hashlib

            encoded = cached_payload.get("audio_b64")
            try:
                raw_audio = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b''
                audio_ready = bool(raw_audio)
            except (ValueError, binascii.Error):
                raw_audio = b''
                audio_ready = False
            if arrangement is not None:
                digest = str(getattr(item, 'ttv_arrangement_hash', '') or '')
                identity_ready = (len(digest) == 64 and cached_payload.get('cd_arrangement_sha256') == digest
                                  and cached_payload.get('cd_arrangement_audio_sha256')
                                  == hashlib.sha256(raw_audio).hexdigest())
            else:
                digest = str(getattr(item, "ttv_performance_hash", "") or "")
                identity_ready = bool(digest and cached_payload.get("ttv_performance_hash") == digest)
            if not audio_ready or cached_payload.get("prebuilt_audio") is not True or not identity_ready:
                raise _TTVPerformancePlaybackError(
                    "Não foi possível preparar o áudio do canto ou dos efeitos de TTV."
                )
            # These identities were checked locally. The Music router's
            # existing prebuilt API accepts audio, never musical-score kwargs.
            for key in ('ttv_score', 'ttv_segments', 'ttv_performance_hash',
                        'cd_arrangement_sha256', 'cd_arrangement_audio_sha256'):
                cached_payload.pop(key, None)

        if use_native:
            playback_result = await play_existing(guild, item, native_session, prebuilt=cached_payload)
            if playback_result is None:
                raise RuntimeError("TTS nativo recusado antes do primeiro frame")
        else:
            if supports_cache:
                # O vínculo da guild pode mudar enquanto a fala está tocando.
                from ..agente_telefone.roteamento import control_destination
                destino_musica = control_destination(guild_id, "tts")
                item._tts_remote_active = True
            # No áudio pré-gerado, os efeitos seguem a voz que gerou o arquivo.
            voz = getattr(item, "_tts_actual_item", None) if cached_payload.get("audio_b64") else None
            voz = voz or item
            playback_result = await tocar_tts_via_agente(
                bot,
                guild_id=guild_id,
                channel_id=channel_id,
                text=getattr(item, "text", ""),
                **cached_payload,
                engine=getattr(voz, "engine", "gtts"),
                voice=getattr(voz, "voice", ""),
                language=getattr(voz, "language", "pt-br"),
                rate=getattr(voz, "rate", "+0%"),
                pitch=getattr(voz, "pitch", "+0Hz"),
                **payload_efeitos_tts(
                    getattr(voz, "advanced_nightcore_level", 0),
                    getattr(voz, "advanced_slowed_level", 0),
                    getattr(voz, "advanced_reverb_level", 0),
                ),
                timeout=owner._estimate_playback_timeout(item),
            )
        item._tts_remote_active = False
        # Resposta HTTP bem-sucedida não significa que o overlay tocou. Antes
        # esse caso era marcado como consumido mesmo quando o agente respondia
        # ``ok=false`` (por exemplo, espelho stale e sessão já encerrada), fazendo
        # o TTS sumir. Transforme falha lógica em exceção para reutilizar a
        # política segura de fallback logo abaixo.
        if isinstance(playback_result, dict) and playback_result.get("ok") is False:
            worker_result = playback_result.get("worker_result")
            if (not performance and isinstance(worker_result, dict)
                    and worker_result.get("partial_playback") is True):
                logger.warning("[tts_voice] fala parcial no agente musical | guild=%s", guild_id)
                return True, audio_task
            worker_error = (worker_result or {}).get("error") if isinstance(worker_result, dict) else ""
            detail = str(
                worker_error
                or playback_result.get("error")
                or playback_result.get("reason")
                or "falha na sessão musical TTS"
            )
            raise RuntimeError(detail)
        playback_started_at = (
            float(playback_result.get("playback_started_at", time.monotonic()) or time.monotonic())
            if isinstance(playback_result, dict)
            else time.monotonic()
        )
        queue_wait_ms = max(
            0.0,
            (dequeue_started_at - float(getattr(item, "enqueued_at_monotonic", dequeue_started_at))) * 1000.0,
        )
        dispatch_ms = max(0.0, (playback_started_at - dequeue_started_at) * 1000.0)
        playback_ms = (
            max(0.0, float((playback_result or {}).get("playback_ms", 0.0) or 0.0))
            if isinstance(playback_result, dict)
            else 0.0
        )
        owner._record_queue_timing(
            queue_wait_ms=queue_wait_ms,
            dispatch_ms=dispatch_ms,
            source_setup_ms=0.0,
            play_call_ms=0.0,
            playback_ms=playback_ms,
            total_to_playback_ms=max(
                0.0,
                (playback_started_at - float(getattr(item, "enqueued_at_monotonic", playback_started_at))) * 1000.0,
            ),
        )
        if use_native:
            observe = getattr(owner, "_record_worker_first_frame_timing", None)
            if callable(observe):
                observe(playback_result, engine=getattr(item, "engine", "gtts"))
        else:
            registrar_reproducao_tts(bot, item, playback_result,
                                     worker_sintetiza=not cached_payload.get("audio_b64"))
            owner._schedule_worker_voice_agent_register_session(
                guild,
                item,
                None,
                source="tts_music_agent_route",
            )
        logger.info(
            "[tts_voice] TTS roteado pelo worker musical | guild=%s channel=%s engine=%s ok=%s",
            guild_id,
            channel_id,
            getattr(item, "engine", None),
            bool(isinstance(playback_result, dict) and playback_result.get("ok", True)),
        )
        return True, audio_task
    except asyncio.CancelledError:
        # _clear cancela a tarefa local. O mixer remoto tem vida própria.
        await cancelar_tts_remoto(owner, item, destino_musica=destino_musica)
        raise
    except Exception as exc:
        if use_native and getattr(exc, "code", None) in {"remote_playback_unconfirmed", "stream_incomplete"}:
            # Uma fala parcial ou sem recibo nunca entra no fallback.
            raise
        worker_unavailable = (type(exc).__name__ == "MusicWorkerUnavailable"
                              or "nenhum worker online" in str(exc).lower()
                              or "no worker online" in str(exc).lower())
        if worker_unavailable:
            item._tts_remote_active = False
            setattr(item, "_tts_music_worker_unavailable", True)
        else:
            # Uma perda de conexão também pode deixar o áudio ativo no agente.
            await cancelar_tts_remoto(owner, item, destino_musica=destino_musica)
        if performance:
            # Singing and text effects cannot use the Music Agent's text-only
            # fallback. Let the caller show a failure instead of consuming the
            # item silently or playing an ordinary spoken version of the lyrics.
            if getattr(exc, "code", None) in {
                "ttv_worker_outdated", "ttv_singing_bank_missing",
                "ttv_singing_failed", "ttv_singing_timeout",
            }:
                raise
            raise _TTVPerformancePlaybackError(
                "Não foi possível reproduzir o canto ou os efeitos de TTV."
            ) from exc
        safe_to_fallback = erro_agente_permite_fallback_local(bot, guild_id, exc)
        if safe_to_fallback:
            setattr(item, "_skip_music_agent_tts_route", True)
            logger.warning(
                "[tts_voice] TTS do worker musical falhou; seguindo fallback seguro | guild=%s channel=%s erro=%s",
                guild_id,
                channel_id,
                exc,
            )
            return False, audio_task
        logger.warning(
            "[tts_voice] TTS do worker musical falhou; mantendo música ativa e descartando TTS para não interromper | guild=%s channel=%s erro=%s",
            guild_id,
            channel_id,
            exc,
        )
        return True, audio_task


def cliente_voz_pertence_musica(vc: Any) -> bool:
    """Oculta do TTS os tipos concretos usados pelos backends musicais legados."""
    return eh_cliente_voz_lavalink(vc)


def estado_cliente_voz_musical(vc: Any, estado: str) -> bool | None:
    """Retorna estado de um voice client musical ou None para cliente comum."""
    if not cliente_voz_pertence_musica(vc):
        return None
    clean = str(estado or "").strip().lower()
    if clean == "connected":
        for attr in ("connected", "is_connected"):
            value = getattr(vc, attr, None)
            try:
                if callable(value):
                    value = value()
                if value is not None:
                    return bool(value)
            except Exception:
                continue
        return bool(getattr(vc, "channel", None) is not None or getattr(vc, "guild", None) is not None)
    if clean == "playing":
        return bool(getattr(vc, "playing", False))
    if clean == "paused":
        return bool(getattr(vc, "paused", False))
    return False


def motivo_bloqueio_streaming_local(bot: Any, guild_id: int, vc: Any = None) -> str | None:
    """Centraliza os motivos musicais que tornam FIFO/stream local inadequado."""
    if permite_streaming_tts_mixer_local(bot, guild_id, vc):
        return None
    if musica_ativa(bot, guild_id):
        return "music_active"
    if lavalink_ativo(bot, guild_id):
        return "music_voice_owned"
    if cliente_voz_pertence_musica(vc):
        return "music_voice_client"
    return None


def normalizar_resultado_rota_tts(result: Any) -> Any:
    """Traduz chaves internas do backend legado para um contrato neutro ao TTS."""
    if not isinstance(result, dict):
        return result
    normalized = dict(result)
    if normalized.get("tts_lavalink_failed"):
        normalized["music_route_failed"] = True
        normalized["music_route_error"] = str(
            normalized.get("tts_lavalink_error") or normalized.get("error") or "music_route_failed"
        )
    return normalized


async def preparar_fallback_local_apos_rota_musical(bot: Any, guild: Any, vc: Any, *, reason: str):
    """Pede ao domínio musical que libere/prepere voz antes do fallback local."""
    return await preparar_fallback_local_apos_lavalink(bot, guild, vc, reason=reason)


async def preparar_cliente_voz_tts(owner: Any, guild: Any, item: Any, state: Any, vc: Any) -> tuple[bool, Any]:
    """Resolve posse musical da voz antes de o TTS tentar conexão local.

    Retorna ``(tratado, voice_client)``. ``tratado=True`` significa que o TTS
    não deve executar sua conexão local: a música assumiu a voz ou o item deve
    aguardar/ser roteado pelo domínio musical.
    """
    import logging
    import time

    logger = logging.getLogger("cogs.musica.integracoes.tts")
    guild_id = int(getattr(guild, "id", 0) or 0)
    item_channel_id = int(getattr(item, "channel_id", 0) or 0)
    bot = getattr(owner, "bot", None)

    # A decisão síncrona é barata, mas pode estar stale exatamente durante uma
    # queda/rebind do monitor. Antes de conectar ou desconectar qualquer cliente
    # local, dê ao estado autoritativo uma chance curta de confirmar a posse da
    # sessão musical. Isso fecha a janela em que o TTS roubava a call e perdia
    # o overlay/ducking enquanto painel/status também estavam congelados.
    worker_confirmed_unavailable = bool(getattr(item, "_tts_music_worker_unavailable", False))
    block_local = deve_bloquear_voz_tts_local(bot, guild_id)
    if worker_confirmed_unavailable and not cliente_voz_pertence_musica(vc):
        # The remote music route already returned 'no worker online' for this
        # utterance. Do not wait for another HTTP check of the same worker.
        block_local = False
    elif not block_local:
        block_local = await revalidar_rota_tts_agente(bot, guild_id, item_channel_id)

    if cliente_voz_pertence_musica(vc):
        if not block_local:
            with contextlib.suppress(Exception):
                await vc.disconnect(force=True)
            return False, None

        channel_getter = getattr(owner, "_voice_client_channel", None)
        music_channel = channel_getter(vc) if callable(channel_getter) else getattr(vc, "channel", None)
        if music_channel is None:
            me = getattr(guild, "me", None)
            music_channel = getattr(getattr(me, "voice", None), "channel", None)
        music_channel_id = getattr(music_channel, "id", None)
        if music_channel_id is not None and int(music_channel_id) != item_channel_id:
            now = time.monotonic()
            if _permitir_log_voz(guild_id, "canal_diferente", agora=now):
                logger.info(
                    "[tts_voice] TTS ignorado porque a música está em outro canal | guild=%s music_channel=%s tts_channel=%s",
                    guild_id,
                    music_channel_id,
                    item_channel_id,
                )
            return True, None

        state.last_channel_id = int(music_channel_id or item_channel_id)
        registrar = getattr(owner, "_schedule_worker_voice_agent_register_session", None)
        if callable(registrar):
            registrar(guild, item, vc, source="tts_music_shared")
        logger.debug(
            "[tts_voice] sessão musical já possui a voz; conexão local do TTS não será criada | guild=%s channel=%s",
            guild_id,
            state.last_channel_id,
        )
        return True, vc

    if block_local:
        now = time.monotonic()
        if _permitir_log_voz(guild_id, "aguardando_sessao", agora=now):
            logger.info(
                "[tts_voice] TTS local aguardando sessão musical que possui a voz | guild=%s tts_channel=%s",
                guild_id,
                item_channel_id,
            )
        return True, None

    return False, vc
