from __future__ import annotations


def registrar_uso_tts(bot, item, *, sintetizado: bool = False, reproduzido: bool = False) -> None:
    registrar = getattr(bot, "record_tts_announcement_usage", None)
    if item is not None and callable(registrar):
        registrar(item, sintetizado=sintetizado, reproduzido=reproduzido)


def registrar_reproducao_tts(bot, item, resultado, *, worker_sintetiza: bool = False) -> None:
    recibo = resultado
    while isinstance(recibo, dict):
        if recibo.get("ok") is False or recibo.get("tts_discarded") or recibo.get("music_route_failed"):
            return
        detalhe = recibo.get("worker_result")
        if not isinstance(detalhe, dict):
            break
        recibo = detalhe
    if not isinstance(recibo, dict) or recibo.get("first_frame_observed") is not True:
        return
    motor = str(recibo.get("engine") or "").casefold()
    # O agente distingue o áudio vindo do cache com o sufixo "-cache".
    sintetizado = bool(worker_sintetiza and motor and not motor.endswith("-cache") and not recibo.get("cache_hit"))
    registrar_uso_tts(bot, item, sintetizado=sintetizado, reproduzido=True)
