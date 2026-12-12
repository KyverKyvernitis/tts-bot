"""Sincronização manual entre dois servidores pelo comando de prefixo _cmd."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from . import visual
from .aplicacao import DESATUALIZADO, Aplicacao, motivo
from .comparacao import Plano, fotografia, vincular
from .estado import Aviso, Banco
from .inventario import ADMIN, autorizar, ler_par, resolver
from .painel import SEM_MENCOES, Abertura

logger = logging.getLogger(__name__)
SUBCOMANDOS = {"link", "push", "unlink"}
SEM_VINCULO = "Use `_cmd link <convite ou ID>` para vincular outro servidor."


class Sincronizacao:
    def __init__(self, bot, caminho: Path):
        self.bot = bot
        self.banco = Banco(caminho)
        self.em_uso = set()

    @asynccontextmanager
    async def _reservar(self, plano):
        codigo = plano.vinculo.codigo
        if codigo in self.em_uso:
            raise Aviso("Já existe uma operação entre esses servidores.")
        self.em_uso.add(codigo)
        try:
            with self.banco.reservar(codigo):
                await self._conferir_versao(plano)
                yield
        finally:
            self.em_uso.discard(codigo)

    async def _conferir_versao(self, plano):
        atual = await asyncio.to_thread(self.banco.carregar, plano.origem.id)
        if not atual or atual.codigo != plano.vinculo.codigo or atual.versao != plano.vinculo.versao:
            raise Aviso(DESATUALIZADO)

    async def validar(self, plano, autor):
        await self._conferir_versao(plano)
        await asyncio.gather(
            autorizar(self.bot, plano.origem.id, autor), autorizar(self.bot, plano.destino.id, autor)
        )

    async def desvincular(self, plano, autor):
        async with self._reservar(plano):
            await asyncio.gather(
                autorizar(self.bot, plano.origem.id, autor), autorizar(self.bot, plano.destino.id, autor)
            )
            await asyncio.to_thread(self.banco.excluir, plano.vinculo)

    async def aplicar(self, plano, autor, selecao, progresso):
        async with self._reservar(plano):
            return await Aplicacao(self.bot, self.banco, plano, autor).aplicar(selecao, progresso)

    async def associar(self, plano, autor, indice, alvo):
        async with self._reservar(plano):
            m = plano.mudancas[indice]
            if m.acao != "criar" or m.alvo or alvo not in plano.candidatos(m.item):
                raise Aviso("Escolha dois itens livres do mesmo tipo.")
            vinculo = plano.vinculo
            a, b = await ler_par(self.bot, plano.origem.id, plano.destino.id, autor, vinculo)
            if a != plano.origem or b != plano.destino:
                raise Aviso(DESATUALIZADO)
            vinculo.associar(a.id, m.chave, alvo)
            vinculo.bases[a.id][m.chave] = fotografia(a.itens[m.chave])
            vinculo.bases[b.id][alvo] = fotografia(b.itens[alvo])
            await asyncio.to_thread(self.banco.salvar, vinculo)
            return Plano(vinculo, a, b)

    async def preparar(self, origem, autor, argumento):
        vinculo = await asyncio.to_thread(self.banco.carregar, origem)
        if argumento:
            destino = await resolver(self.bot, argumento)
            if destino == origem:
                raise Aviso("Escolha outro servidor para fazer o vínculo.")
            if vinculo and vinculo.outro(origem) != destino:
                raise Aviso("Este servidor já tem um vínculo. Confira com `_cmd link`.")
        elif vinculo:
            destino = vinculo.outro(origem)
        else:
            raise Aviso(SEM_VINCULO)

        a, b = await ler_par(self.bot, origem, destino, autor, vinculo)
        criado = vinculo is None
        if criado:
            vinculo = vincular(a, b)
            await asyncio.to_thread(self.banco.criar, vinculo)
        return Plano(vinculo, a, b), criado

    async def executar(self, ctx, comando, argumentos):
        if not ctx.guild:
            return
        autor = ctx.author
        if not autor.guild_permissions.administrator:
            await ctx.reply(
                view=visual.cartao("Acesso restrito", ADMIN, visual.AMBAR),
                mention_author=False,
                allowed_mentions=SEM_MENCOES,
            )
            return
        if len(argumentos) > (1 if comando == "link" else 0):
            uso = "`_cmd link [convite ou ID]`" if comando == "link" else f"`_cmd {comando}`"
            await ctx.reply(
                view=visual.cartao("Sincronização", "Use " + uso + "."),
                mention_author=False,
                allowed_mentions=SEM_MENCOES,
            )
            return
        msg = await ctx.reply(
            view=visual.cartao("Sincronização", "Conferindo os servidores…"),
            mention_author=False,
            allowed_mentions=SEM_MENCOES,
        )
        try:
            plano, criado = await self.preparar(str(ctx.guild.id), autor.id, argumentos[0] if argumentos else None)
            vista = Abertura(self, autor.id, plano, comando, criado)
            vista.mensagem = msg
        except Exception as erro:
            if not isinstance(erro, Aviso):
                logger.exception("Falha ao preparar sincronização")
            vista = visual.cartao("Sincronização", motivo(erro), visual.AMBAR)
        await msg.edit(view=vista, allowed_mentions=SEM_MENCOES)
