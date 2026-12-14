"""Progresso de longa duração pela mensagem normal do comando."""

from __future__ import annotations

import asyncio
import logging
import time

from discord import NotFound, ui

from . import visual as v
from .aplicacao import FALHAS_REDE, motivo
from .estado import Aviso
from .inventario import autorizar
from .painel import PERIGO, SEM_MENCOES, Botao

logger = logging.getLogger(__name__)


class Controle(ui.LayoutView):
    def __init__(self, monitor, app, *, final=False):
        super().__init__(timeout=480 if final else None)
        self.monitor = monitor
        self.app = app
        self.final = final
        if final:
            self.add_item(v.resultado(app.lote).children[0])
            self.add_item(ui.ActionRow(Botao("detalhes", "Ver pendências")))
        else:
            caixa = v.progresso(app)
            caixa.add_item(
                ui.ActionRow(
                    Botao("detalhes", "Ver detalhes"),
                    Botao("parar", "Cancelar push", estilo=PERIGO, desativado=app.parar.is_set()),
                )
            )
            self.add_item(caixa)

    async def on_timeout(self):
        if self.final:
            await self.monitor.editar(v.resultado(self.app.lote))

    async def interaction_check(self, interaction):
        if (
            interaction.user.id == self.app.autor
            and str(interaction.guild_id) == self.app.lote.origem
            and not self.is_finished()
        ):
            return True
        await interaction.response.send_message(
            view=v.cartao("Acesso restrito", "Só quem iniciou este push pode usar o painel.", v.NEUTRO),
            ephemeral=True,
            allowed_mentions=SEM_MENCOES,
        )
        return False

    async def clicar(self, interaction, acao):
        await interaction.response.defer(ephemeral=True, thinking=True)
        app = self.app
        p = app.plano
        try:
            await asyncio.gather(
                autorizar(app.bot, p.origem.id, interaction.user.id),
                autorizar(app.bot, p.destino.id, interaction.user.id),
            )
            if self.final or self.monitor.encerrado:
                vista = v.resultado(app.lote, p.destino)
            elif acao == "parar":
                await app.cancelar()
                vista = v.cartao(
                    "Cancelamento solicitado",
                    "O que já foi enviado ao Discord pode terminar. O restante fica de fora.",
                    v.AMBAR,
                )
            else:
                vista = ui.LayoutView(timeout=None)
                vista.add_item(v.progresso(app, privado=True))
        except Exception as erro:
            if not isinstance(erro, Aviso):
                logger.exception("Push %s | erro no controle", app.lote.lote)
            vista = v.cartao("Não foi possível concluir", motivo(erro), v.AMBAR)
        await interaction.edit_original_response(view=vista, allowed_mentions=SEM_MENCOES)


class Acompanhamento:
    def __init__(self, mensagem):
        self.mensagem = mensagem
        self.app = None
        self.vista = None
        self.encerrado = False
        self.proxima = 0
        self.tarefa = None
        self.sinal = asyncio.Event()
        self.fim = asyncio.Event()
        self.bloqueio = asyncio.Lock()

    async def editar(self, vista):
        # Nunca usar edit_original_response para atualizar o progresso.
        try:
            await asyncio.wait_for(self.mensagem.edit(view=vista, allowed_mentions=SEM_MENCOES), timeout=12)
        except FALHAS_REDE as erro:
            vista.stop()
            logger.warning(
                "Painel de sincronização | mensagem=%s falha=%s", self.mensagem.id, type(erro).__name__
            )
            if isinstance(erro, NotFound):
                self.mensagem = None
                if self.vista:
                    self.vista.stop()
        else:
            if self.vista:
                self.vista.stop()
            self.vista = vista

    async def reabrir(self, app, mensagem):
        async with self.bloqueio:
            if self.encerrado:
                await mensagem.edit(view=v.resultado(app.lote), allowed_mentions=SEM_MENCOES)
                return
            if self.mensagem:
                await self.editar(
                    v.cartao("Painel movido", "O progresso está na mensagem mais recente.", v.NEUTRO)
                )
            self.mensagem = mensagem
            app.lote.mensagem, app.lote.canal = mensagem.id, mensagem.channel.id
            await asyncio.to_thread(
                app.banco.trocar_painel, app.codigo, app.lote.lote, mensagem.channel.id, mensagem.id
            )
            self.app = app
            self.sinal.clear()
            await self.editar(Controle(self, app))
            self.proxima = time.monotonic() + 3

    async def atualizar(self, app):
        self.app = app
        if self.mensagem and not self.encerrado:
            self.sinal.set()
            if self.tarefa is None:
                self.tarefa = asyncio.create_task(self._publicar())

    async def _publicar(self):
        # Mesclar avanços rápidos. A contagem regressiva usa o relógio do Discord.
        while not self.encerrado:
            await self.sinal.wait()
            if self.encerrado:
                return
            atraso = self.proxima - time.monotonic()
            if atraso > 0:
                try:
                    await asyncio.wait_for(self.fim.wait(), timeout=atraso)
                except asyncio.TimeoutError:
                    pass
            if self.encerrado:
                return
            async with self.bloqueio:
                if not self.sinal.is_set() or not self.mensagem:
                    self.sinal.clear()
                    continue
                self.sinal.clear()
                await self.editar(Controle(self, self.app))
            self.proxima = time.monotonic() + 3

    async def finalizar(self, lote):
        self.encerrado = True
        self.fim.set()
        self.sinal.set()
        if self.tarefa:
            await asyncio.gather(self.tarefa, return_exceptions=True)
        async with self.bloqueio:
            if not self.mensagem:
                return
            if self.app and (lote.falhas or lote.aviso or lote.onboarding_pendente) and not lote.suspenso:
                await self.editar(Controle(self, self.app, final=True))
            else:
                await self.editar(v.resultado(lote))

    def fechar(self):
        if self.tarefa and not self.tarefa.done():
            self.tarefa.cancel()
        if self.vista and not getattr(self.vista, "final", False):
            self.vista.stop()
