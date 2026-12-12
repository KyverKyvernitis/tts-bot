"""Tratamento local dos 429 do push, compartilhando o cliente e os limites do bot."""

from __future__ import annotations

import math
import time

import discord
from discord.http import HTTPClient


def segundos(valor):
    try:
        duracao = float(valor)
    except (TypeError, ValueError):
        return None
    return max(1.0, duracao) if math.isfinite(duracao) and duracao >= 0 else None


async def observar(resposta):
    # O discord.py normalmente dorme dentro de request(). O callback por requisição
    # do aiohttp devolve o controle à fila sem substituir o cliente nem a sessão.
    if resposta.status != 429 or not resposta.headers.get("Via"):
        return
    try:
        dados = await resposta.json(content_type=None)
    except (ValueError, UnicodeError):
        return
    if (
        not isinstance(dados, dict)
        or dados.get("global")
        or resposta.headers.get("X-RateLimit-Global")
        or resposta.headers.get("X-RateLimit-Scope") == "global"
    ):
        # O discord.py coordena o limite global com as outras funções do bot.
        return
    # O cabeçalho pode arredondar a fração do JSON. Respeitar ambos os prazos.
    espera = max(
        segundos(dados.get("retry_after")) or 0,
        segundos(resposta.headers.get("Retry-After")) or 0,
    )
    if espera:
        raise discord.RateLimited(espera)


class Escritas(HTTPClient):
    """Reusa os construtores de payload do discord.py. Não cria sessão ou buckets."""

    def __init__(self, http):
        self.cliente = http

    def request(self, route, **kwargs):
        return self.cliente.request(route, raise_for_status=observar, **kwargs)


def prazo(erro):
    if isinstance(erro, discord.RateLimited):
        duracao = segundos(erro.retry_after)
    elif isinstance(erro, discord.HTTPException) and erro.status == 429:
        cabecalhos = getattr(erro.response, "headers", {})
        duracao = segundos(cabecalhos.get("Retry-After"))
    else:
        return None
    if duracao is not None:
        return time.time() + duracao
    return None
