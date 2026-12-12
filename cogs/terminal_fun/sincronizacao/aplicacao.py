from __future__ import annotations

import asyncio
import base64
import copy
import logging
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import chain

import aiohttp
import discord

from .comparacao import (
    ORDEM,
    Mudanca,
    Plano,
    fotografia,
    grupo_ordem,
    ordenados,
    referencias,
    traduzir,
)
from .estado import Aviso, Banco, Servidor, VinculoAlterado
from .inventario import autorizar, ler, ler_par, url_midia, validar_exclusao

logger = logging.getLogger(__name__)
DESATUALIZADO = "Algo mudou desde a prévia. Abra `_cmd push` de novo para revisar."
FALHAS_REDE = (aiohttp.ClientError, OSError, discord.HTTPException, discord.RateLimited)


def motivo(erro):
    if isinstance(erro, Aviso):
        return str(erro)
    if isinstance(erro, discord.Forbidden):
        return "Confira as permissões e a hierarquia do bot."
    if isinstance(erro, discord.NotFound):
        return "Item indisponível no Discord."
    if isinstance(erro, discord.HTTPException):
        return {
            30005: "Limite de cargos atingido.",
            30008: "Limite de emojis atingido.",
            30013: "Limite de canais atingido.",
            30018: "Limite de emojis animados atingido.",
            50035: "Confira os limites e recursos do destino.",
        }.get(erro.code, f"Discord · erro {erro.code or erro.status}")
    if isinstance(erro, FALHAS_REDE):
        return "Conexão interrompida. Confira a próxima prévia."
    return "Falha ao concluir. Confira o vínculo novamente."


async def _arquivo(http, url, audio=False):
    bruto = await http.get_from_cdn(url)
    if audio and bruto.startswith(b"OggS"):
        return "data:audio/ogg;base64," + base64.b64encode(bruto).decode("ascii")
    if audio and bruto.startswith(b"\xff") and len(bruto) > 1 and bruto[1] & 0xE0 == 0xE0:
        return "data:audio/mpeg;base64," + base64.b64encode(bruto).decode("ascii")
    try:
        return discord.utils._bytes_to_base64_data(bruto, audio=audio)
    except ValueError:
        raise Aviso("O formato da mídia é incompatível.") from None


async def _preparar(http, plano, m, mapa):
    if any(mapa.get(chave) not in plano.destino.itens for chave in referencias(m.dados)):
        raise Aviso("Falta um cargo, categoria ou emoji vinculado.")
    campos = traduzir(m.dados, mapa)
    if m.acao == "criar":
        campos = {campo: valor for campo, valor in campos.items() if valor is not None}
    if "permission_overwrites" in campos and m.acao == "editar":
        campos["permission_overwrites"].extend(plano.destino.itens[m.alvo].locais)
    for campo in ("icon", "banner"):
        if campos.get(campo):
            url = url_midia(plano.origem.id, m.chave, m.item, campo)
            campos[campo] = await _arquivo(http, url)
    if m.acao == "criar" and m.item.tipo in ("som", "emoji"):
        audio = m.item.tipo == "som"
        url = url_midia(plano.origem.id, m.chave, m.item)
        campos["sound" if audio else "image"] = await _arquivo(http, url, audio)
    return campos


async def _enviar(http, servidor, m, dados, razao):
    tipo = m.item.tipo
    criar = m.acao == "criar"
    excluir = m.acao == "excluir"
    alvo = int(m.alvo) if m.alvo and m.alvo != "perfil" else None
    if tipo == "servidor":
        return await http.edit_guild(servidor, reason=razao, **dados)
    if tipo == "cargo":
        if criar:
            return await http.create_role(servidor, reason=razao, **dados)
        if excluir:
            return await http.delete_role(servidor, alvo, reason=razao)
        return await http.edit_role(servidor, alvo, reason=razao, **dados)
    if tipo in ("canal", "categoria"):
        if criar:
            return await http.create_channel(servidor, m.item.canal, reason=razao, **dados)
        if excluir:
            return await http.delete_channel(alvo, reason=razao)
        return await http.edit_channel(alvo, reason=razao, **dados)
    if tipo == "emoji":
        if criar:
            return await http.create_custom_emoji(servidor, reason=razao, **dados)
        if excluir:
            return await http.delete_custom_emoji(servidor, alvo, reason=razao)
        return await http.edit_custom_emoji(servidor, alvo, payload=dados, reason=razao)
    if tipo == "som":
        if criar:
            return await http.create_soundboard_sound(servidor, reason=razao, **dados)
        if excluir:
            return await http.delete_soundboard_sound(servidor, alvo, reason=razao)
        return await http.edit_soundboard_sound(servidor, alvo, reason=razao, **dados)
    raise Aviso("Tipo de item indisponível.")


def _confirmar_campos(plano, m, alvo, retorno):
    origem = plano.origem
    destino = plano.destino
    if m.acao == "criar":
        if m.alvo:
            plano.vinculo.separar(origem.id, m.chave, m.alvo)
        plano.vinculo.associar(origem.id, m.chave, alvo)
        plano.mapa[m.chave] = alvo
        novo = copy.deepcopy(m.item)
        novo.locais = []
        novo.posicao = retorno.get("position", 0)
        destino.itens[alvo] = novo
        plano.base[m.chave] = fotografia(m.item)
        plano.outra_base[alvo] = fotografia(novo)
    item = destino.itens[alvo]
    for campo, valor in traduzir(m.dados, plano.mapa).items():
        if campo in ("icon", "banner"):
            valor = retorno.get(campo)
            plano.base[m.chave]["_ok_" + campo] = True
            plano.outra_base[alvo]["_ok_" + campo] = True
        item.dados[campo] = valor
        plano.base[m.chave][campo] = m.item.dados[campo]
        plano.outra_base[alvo][campo] = valor


def posicoes(plano: Plano, atual: Servidor, tipo: str):
    """Ordena os pares nas vagas que eles já ocupam. Mantém os itens sem par nas suas vagas."""
    grupos = defaultdict(list)
    for chave, alvo in plano.mapa.items():
        a = plano.origem.itens.get(chave)
        b = atual.itens.get(alvo)
        if not a or not b or b.gerido or chave == plano.origem.id:
            continue
        if a.tipo != tipo and not (tipo == "canal" and a.tipo == "categoria"):
            continue
        if tipo == "cargo" and (b.posicao, -int(alvo)) >= atual.hierarquia:
            continue
        grupo = grupo_ordem(a, plano.mapa)
        if grupo == grupo_ordem(b):
            grupos[grupo].append(chave)

    mudancas = []
    for ids in grupos.values():
        desejada = [plano.mapa[k] for k in ordenados(plano.origem, ids)]
        existente = ordenados(atual, desejada)
        if desejada == existente:
            continue
        ultima = -1
        for chave, vaga in zip(desejada, existente):
            posicao = max(ultima + 1, atual.itens[vaga].posicao)
            mudancas.append({"id": chave, "position": posicao})
            ultima = posicao
    return mudancas


@dataclass
class Resultado:
    lote: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    feitos: list[Mudanca] = field(default_factory=list)
    falhas: list[tuple[Mudanca, str]] = field(default_factory=list)


def _prioridade(m: Mudanca):
    if m.acao == "excluir":
        return 3, -ORDEM[m.item.tipo]
    if m.acao == "ordenar":
        return 2, 0
    return 0 if m.acao == "criar" else 1, ORDEM[m.item.tipo]


class Aplicacao:
    def __init__(self, bot, banco: Banco, plano: Plano, autor: int):
        self.bot = bot
        self.http = bot.http
        self.banco = banco
        self.plano = plano
        self.autor = autor
        self.resultado = Resultado()
        self.razao = f"Osaka • push {self.resultado.lote} • admin {autor}"
        self.destino = int(plano.destino.id)

    async def _registrar(self, m, chave, antes, depois):
        registro = (self.resultado.lote, self.autor, self.destino, m.acao, chave, antes, depois)
        await asyncio.to_thread(self.banco.salvar, self.plano.vinculo, registro)

    async def _ordenar(self, m):
        p = self.plano
        guild = await autorizar(self.bot, p.destino.id, self.autor)
        atual = await ler(self.bot, guild)
        mudancas = posicoes(p, atual, m.chave)
        antes = {d["id"]: atual.itens[d["id"]].posicao for d in mudancas}
        if mudancas:
            if m.chave == "cargo":
                await self.http.move_role_position(self.destino, mudancas, reason=self.razao)
            else:
                await self.http.bulk_channel_update(self.destino, mudancas, reason=self.razao)
        depois = {d["id"]: d["position"] for d in mudancas}
        tipos = {"cargo"} if m.chave == "cargo" else {"categoria", "canal"}
        for origem, alvo in p.mapa.items():
            if alvo in atual.itens and origem in p.origem.itens and atual.itens[alvo].tipo in tipos:
                p.base[origem]["_posicao"] = p.origem.itens[origem].posicao
                p.outra_base[alvo]["_posicao"] = depois.get(alvo, atual.itens[alvo].posicao)
        await self._registrar(m, m.chave, antes, depois)

    async def _excluir(self, m):
        p = self.plano
        # Verificação imediatamente antes da ação irreversível, inclusive em lotes longos.
        alvo = await validar_exclusao(self.bot, p.origem, p.destino, m)
        await _enviar(self.http, self.destino, m, {}, self.razao)
        p.vinculo.separar(p.origem.id, m.chave, m.alvo)
        p.mapa.pop(m.chave)
        p.destino.itens.pop(m.alvo)
        await self._registrar(m, m.alvo, fotografia(alvo), None)

    async def _gravar(self, m):
        p = self.plano
        dados = await _preparar(self.http, p, m, p.mapa)
        criar = m.acao == "criar"
        falta_id = any(p.mapa.get(chave) not in p.destino.itens for chave in p.requisitos(m))
        if falta_id and not criar:
            raise Aviso("Falta criar o item mencionado no assunto.")
        if falta_id:
            # Canais podem mencionar a si mesmos ou outros canais criados neste lote.
            # A descrição só é publicada quando todos os IDs do destino existem.
            dados.pop("topic")
        antes = None if criar else fotografia(p.destino.itens[m.alvo])
        if criar:
            # Persistir a intenção antes do POST. Uma queda pode ocorrer após a criação remota.
            p.vinculo.pendentes[m.chave] = self.resultado.lote
            await asyncio.to_thread(self.banco.salvar, p.vinculo)
        try:
            retorno = await _enviar(self.http, self.destino, m, dados, self.razao)
        except discord.HTTPException as erro:
            if criar and 400 <= erro.status < 500:
                p.vinculo.pendentes.pop(m.chave, None)
                await asyncio.to_thread(self.banco.salvar, p.vinculo)
            raise
        alvo = str(retorno["sound_id" if m.item.tipo == "som" else "id"]) if criar else m.alvo
        _confirmar_campos(p, m, alvo, retorno)
        if falta_id:
            p.destino.itens[alvo].dados["topic"] = None
            p.outra_base[alvo]["topic"] = None
        await self._registrar(m, alvo, antes, fotografia(p.destino.itens[alvo]))
        return falta_id

    async def aplicar(self, selecao, progresso):
        p = self.plano
        lista = [p.mudancas[n] for n in sorted(selecao)]
        if not lista or not all(m.aplicavel for m in lista) or p.dependencias(selecao):
            raise Aviso("Confira os itens selecionados e suas dependências.")
        a, b = await ler_par(self.bot, p.origem.id, p.destino.id, self.autor, p.vinculo)
        if a != p.origem or b != p.destino:
            raise Aviso(DESATUALIZADO)

        proxima_edicao = time.monotonic()
        renovar_acesso = proxima_edicao + 30
        fila = sorted(lista, key=_prioridade)
        criacoes = [m for m in fila if m.acao == "criar"]
        assuntos = []
        adiados = {}
        exclusoes_iniciadas = False
        for m in chain(criacoes, assuntos, fila[len(criacoes) :]):
            agora = time.monotonic()
            if agora >= proxima_edicao:
                concluidos = len(self.resultado.feitos) + len(self.resultado.falhas)
                await progresso(concluidos, len(lista), m)
                proxima_edicao = agora + 3
            primeira_exclusao = m.acao == "excluir" and not exclusoes_iniciadas
            if primeira_exclusao and self.resultado.falhas:
                self.resultado.falhas.extend(
                    (exclusao, "Revise as falhas antes de excluir.")
                    for exclusao in fila
                    if exclusao.acao == "excluir"
                )
                break
            if primeira_exclusao or agora >= renovar_acesso:
                await asyncio.gather(autorizar(self.bot, a.id, self.autor), autorizar(self.bot, b.id, self.autor))
                renovar_acesso = agora + 30
            try:
                if m.acao == "ordenar":
                    await self._ordenar(m)
                elif m.acao == "excluir":
                    exclusoes_iniciadas = True
                    await self._excluir(m)
                elif await self._gravar(m):
                    adiados[m.chave] = m
                    assuntos.append(Mudanca("editar", m.chave, p.mapa[m.chave], m.item, ("topic",)))
                    continue
            except VinculoAlterado:
                raise
            except (Aviso, *FALHAS_REDE) as erro:
                self.resultado.falhas.append((m, motivo(erro)))
                logger.info("Push %s | item=%s falha=%s", self.resultado.lote, m.chave, type(erro).__name__)
            else:
                self.resultado.feitos.append(adiados.pop(m.chave, m))
        return self.resultado
