"""Sincronização manual entre dois servidores pelo comando de prefixo _cmd."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from . import emojis, onboarding, visual
from .acompanhamento import Acompanhamento
from .aplicacao import DESATUALIZADO, FALHAS_REDE, Aplicacao, motivo
from .comparacao import Plano, fotografia, vincular
from .estado import Aviso, Banco
from .inventario import ADMIN, autorizar, ler_par, resolver
from .lote import Lote
from .painel import SEM_MENCOES, Abertura

logger = logging.getLogger(__name__)
SUBCOMANDOS = {"link", "push", "unlink"}
SEM_VINCULO = "Vincule os servidores com `_cmd link <convite ou ID>`."


class Sincronizacao:
    def __init__(self, bot, caminho: Path):
        self.bot = bot
        self.banco = Banco(caminho)
        self.em_uso = set()
        self.ativos = {}
        self.recuperacao = None
        self.fechando = False
        self.saida = asyncio.Event()

    def iniciar(self):
        self.recuperacao = asyncio.create_task(self._retomar(), name="sincronizacao-retomar")

    async def fechar(self):
        self.fechando = True
        self.saida.set()
        for app, _ in list(self.ativos.values()):
            app.suspender()
        if self.recuperacao and not self.ativos:
            self.recuperacao.cancel()
        if self.recuperacao:
            await asyncio.gather(self.recuperacao, return_exceptions=True)
        while self.ativos:
            await asyncio.sleep(0.1)

    async def _retomar(self):
        try:
            await self.bot.wait_until_ready()
            abertos = await asyncio.to_thread(self.banco.execucoes)
            await asyncio.gather(*(self._recuperar(codigo) for codigo, _, _ in abertos))
        except Exception:
            logger.exception("Falha ao consultar pushes pendentes")

    async def _recuperar(self, codigo):
        atraso = 5
        while not self.fechando:
            try:
                await self._carregar_push(codigo)
                return
            except (sqlite3.OperationalError, *FALHAS_REDE) as erro:
                # Uma falha temporária de leitura durante a inicialização não
                # descarta a seleção nem exige outro reinício.
                pausa = max(atraso, getattr(erro, "retry_after", 0) or 0)
                logger.warning(
                    "Retomada de push | falha=%s nova tentativa em %.2fs", type(erro).__name__, pausa
                )
                try:
                    await asyncio.wait_for(self.saida.wait(), timeout=pausa)
                except asyncio.TimeoutError:
                    atraso = min(atraso * 2, 120)
            except Exception:
                logger.exception("Falha ao recuperar push de sincronização")
                return

    async def _carregar_push(self, codigo):
        try:
            if self.fechando or codigo in self.em_uso:
                return
            with self.banco.reservar(codigo):
                # Outra instância pode ter encerrado a execução antes da reserva.
                registros = await asyncio.to_thread(self.banco.execucoes, codigo)
                if not registros:
                    return
                _, dados, cancelado = registros[0]
                lote = Lote.ler(dados, cancelado)
                msg = None
                if lote.mensagem:
                    canal = self.bot.get_partial_messageable(lote.canal, guild_id=int(lote.origem))
                    msg = canal.get_partial_message(lote.mensagem)
                painel = Acompanhamento(msg)
                if not cancelado:
                    vinculo = await asyncio.to_thread(self.banco.carregar, lote.origem)
                    if not vinculo or vinculo.codigo != codigo:
                        raise Aviso(DESATUALIZADO)
                    destino = vinculo.outro(lote.origem)
                    try:
                        a, b = await ler_par(self.bot, lote.origem, destino, lote.autor, vinculo)
                    except Aviso as erro:
                        lote.aviso = motivo(erro)
                    else:
                        if self.fechando:
                            return
                        await self._rodar(Plano(vinculo, a, b), lote, painel)
                        return
                await asyncio.to_thread(self.banco.encerrar, codigo, lote.lote)
                await painel.finalizar(lote)
        except Aviso as erro:
            logger.info("Retomada suspensa | %s", erro)

    @asynccontextmanager
    async def _reservar(self, plano):
        codigo = plano.vinculo.codigo
        if codigo in self.em_uso or codigo in self.ativos:
            raise Aviso("Já existe uma operação entre esses servidores.")
        self.em_uso.add(codigo)
        try:
            with self.banco.reservar(codigo):
                await self._conferir_versao(plano)
                if await asyncio.to_thread(self.banco.execucoes, codigo):
                    raise Aviso("Um push aguarda retomada. Abra `_cmd push` para acompanhar.")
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

    async def aplicar(self, plano, autor, selecao, progresso=None, *, mensagem=None):
        async with self._reservar(plano):
            lote = Lote.criar(plano, autor, selecao, mensagem)
            return await self._rodar(plano, lote, Acompanhamento(mensagem), selecao, progresso)

    async def _rodar(self, plano, lote, painel, selecao=None, progresso=None):
        if self.fechando:
            raise Aviso("O bot está reiniciando. Aguarde um instante.")
        app = Aplicacao(self.bot, self.banco, plano, lote)
        painel.app = app
        self.ativos[app.codigo] = app, painel
        try:
            try:
                await app.aplicar(progresso or painel.atualizar, selecao)
            except Aviso as erro:
                if selecao is not None and not app.iniciado:
                    raise
                lote.aviso = motivo(erro)
                logger.warning("Push %s | revisão necessária | %s", lote.lote, lote.aviso)
            except Exception as erro:
                logger.exception("Push %s | falha na sincronização", lote.lote)
                if not app.iniciado and selecao is not None:
                    raise
                lote.aviso = motivo(erro)
            if not lote.suspenso or lote.cancelado:
                await asyncio.to_thread(self.banco.encerrar, app.codigo, lote.lote)
            logger.info(
                "Push %s | fim feitos=%d falhas=%d cancelado=%s suspenso=%s",
                lote.lote,
                len(lote.feitos),
                len(lote.falhas),
                lote.cancelado,
                lote.suspenso,
            )
            await painel.finalizar(lote)
            return lote
        finally:
            self.ativos.pop(app.codigo, None)
            painel.fechar()

    async def associar(self, plano, autor, indice, alvo):
        async with self._reservar(plano):
            m = plano.mudancas[indice]
            if m.acao != "criar" or m.alvo or alvo not in plano.candidatos(m.item):
                raise Aviso("Escolha dois itens livres do mesmo tipo.")
            vinculo = plano.vinculo
            a, b = await ler_par(self.bot, plano.origem.id, plano.destino.id, autor, vinculo)
            if a != plano.origem or b != plano.destino:
                raise Aviso(DESATUALIZADO)
            if m.item.tipo == "pergunta":
                onboarding.associar(plano, m.item, alvo)
            else:
                vinculo.associar(a.id, m.chave, alvo)
                vinculo.bases[a.id][m.chave] = fotografia(a.itens[m.chave])
                vinculo.bases[b.id][alvo] = fotografia(b.itens[alvo])
            await asyncio.to_thread(self.banco.salvar, vinculo)
            atualizado = Plano(vinculo, a, b)
            atualizado.espera_emojis = plano.espera_emojis
            return atualizado

    async def preparar(self, origem, autor, argumento):
        vinculo = await asyncio.to_thread(self.banco.carregar, origem)
        if argumento:
            destino = await resolver(self.bot, argumento)
            if destino == origem:
                raise Aviso("Use o ID ou o convite do outro servidor.")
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
        elif a.onboarding is not None and b.onboarding is not None:
            if not vinculo.onboarding:
                # Completa vínculos antigos na primeira leitura válida.
                async with self._reservar(Plano(vinculo, a, b)):
                    onboarding.inicializar(vinculo, a, b)
                    await asyncio.to_thread(self.banco.salvar, vinculo)
            elif pendente := vinculo.onboarding.get("confirmacao"):
                # O novo comando pode ter vindo do lado inverso do último envio.
                x, y = (a, b) if pendente["origem"] == a.id else (b, a)
                anterior = Plano(vinculo, x, y)
                async with self._reservar(anterior):
                    if onboarding.recuperar(anterior):
                        await asyncio.to_thread(self.banco.salvar, vinculo)
        plano = Plano(vinculo, a, b)
        if any(emojis.novo(m) for m in plano.mudancas):
            limites = await asyncio.to_thread(self.banco.limites, destino)
            plano.espera_emojis = limites.get("emoji", 0)
        return plano, criado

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
            view=visual.cartao("Sincronização", "Comparando os servidores…"),
            mention_author=False,
            allowed_mentions=SEM_MENCOES,
        )
        try:
            if comando == "push":
                for app, painel in list(self.ativos.values()):
                    if str(ctx.guild.id) not in (app.lote.origem, app.plano.destino.id):
                        continue
                    await asyncio.gather(
                        autorizar(self.bot, app.lote.origem, autor.id),
                        autorizar(self.bot, app.plano.destino.id, autor.id),
                    )
                    if autor.id != app.autor or str(ctx.guild.id) != app.lote.origem:
                        raise Aviso(
                            "Já há um push em andamento. O autor pode acompanhá-lo no servidor de origem."
                        )
                    if not app.iniciado:
                        raise Aviso("Aguarde um instante. O bot está conferindo o push.")
                    await painel.reabrir(app, msg)
                    return
            plano, criado = await self.preparar(
                str(ctx.guild.id), autor.id, argumentos[0] if argumentos else None
            )
            vista = Abertura(self, autor.id, plano, comando, criado)
            vista.mensagem = msg
        except Exception as erro:
            if not isinstance(erro, Aviso):
                logger.exception("Falha ao preparar sincronização")
            vista = visual.cartao("Sincronização", motivo(erro), visual.AMBAR)
        await msg.edit(view=vista, allowed_mentions=SEM_MENCOES)
