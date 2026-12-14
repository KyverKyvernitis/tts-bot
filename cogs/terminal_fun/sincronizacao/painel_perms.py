"""Painéis V2. O canal do comando recebe apenas o andamento e o resultado geral."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time

import discord
from discord import ui

from . import visual as v
from .aplicacao import FALHAS_REDE, motivo
from .estado import Aviso
from .inventario import autorizar
from .painel import PERIGO, PRIMARIO, SEM_MENCOES, Botao, Menu, Vista, navegacao
from .permissoes import planejar

logger = logging.getLogger(__name__)


class AbrirPermissoes(Vista):
    def __init__(self, servico, autor, plano):
        super().__init__(servico, autor, plano, "perms")
        self.add_item(
            ui.Container(
                ui.TextDisplay("## Permissões\nApenas neste servidor."),
                ui.ActionRow(Botao("abrir", "Ver permissões", estilo=PRIMARIO)),
                accent_color=v.AZUL,
            )
        )

    async def clicar(self, interaction, acao):
        self.ocupado = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.servico._conferir_versao(self.plano)
        await _validar(self.servico.bot, self.plano.vinculo, self.plano.origem.id, self.autor)
        painel = PainelPermissoes(self.servico, self.autor, self.plano)
        painel.publica = self.mensagem
        painel.mensagem = await interaction.edit_original_response(view=painel, allowed_mentions=SEM_MENCOES)
        self.stop()
        if self.mensagem:
            with contextlib.suppress(*FALHAS_REDE):
                await self.mensagem.edit(
                    view=v.cartao("Permissões", "Painel privado aberto.", v.NEUTRO),
                    allowed_mentions=SEM_MENCOES,
                )


async def _validar(bot, vinculo, gid, autor):
    await asyncio.gather(autorizar(bot, gid, autor), autorizar(bot, vinculo.outro(gid), autor))


def _resumo(p):
    c = p.contagem
    n = sum(
        r["type"] == 1
        for k in p.ordem
        if p.leitura.dados[k]["tipo"] != "cargo"
        for r in (p.metas[k] if p.backup else p.leitura.dados[k]["valor"])
    )
    linhas = [f"Cargos **{c['cargo']}**  ·  Categorias **{c['categoria']}**  ·  Canais **{c['canal']}**"]
    if n:
        linhas.append(f"Exceções individuais **{n}**")
    if p.leitura.protegidos:
        linhas.append(f"-# Cargos preservados · {len(p.leitura.protegidos)}")
    if p.leitura.recuperacao:
        cargo = p.leitura.origem.itens[p.leitura.recuperacao]
        linhas.append(f"Quem já tem {v.codigo(v.nome(cargo), 45)} continuará como administrador.")
    if p.ausentes:
        linhas.append(f"Já não existem · {p.ausentes} itens do backup")
    if p.motivo:
        linhas.append("**" + discord.utils.escape_markdown(p.motivo) + "**")
    elif not p.ordem:
        linhas.append("Nenhuma permissão para alterar.")
    return "\n".join(linhas)


class PainelPermissoes(Vista):
    def __init__(self, servico, autor, plano):
        super().__init__(servico, autor, plano, "perms")
        self.zerar = planejar(plano)
        self.atual = self.zerar
        self.tela = "inicio"
        self.pagina = 0
        self.montar()

    def montar(self):
        self.clear_items()
        l = self.plano
        p = self.atual
        cor = v.AZUL
        componentes = [v.servidor(l.origem, "Servidor atual"), ui.Separator()]
        if self.tela == "protegidos":
            pares = list(l.protegidos.items())
            linhas = [
                f"{v.codigo(v.nome(l.origem.itens[k]), 45)} · {motivo}"
                for k, motivo in pares[self.pagina * 8 : self.pagina * 8 + 8]
            ]
            texto = "## Cargos preservados\n" + "\n".join(linhas)
            if len(pares) > 8:
                componentes.append(navegacao(self.pagina, math.ceil(len(pares) / 8), "anterior", "proxima"))
            botoes = [Botao("voltar", "Voltar")]
        elif self.tela == "inicio":
            texto = (
                "## Permissões\n" + _resumo(p) + "\n-# Um backup será salvo antes de cada alteração em lote."
            )
            botoes = []
            if l.protegidos:
                botoes.append(Botao("protegidos", "Preservados"))
            if l.backups:
                botoes.append(Botao("restaurar", "Restaurar"))
            if botoes:
                componentes.append(ui.ActionRow(*botoes))
            botoes = [Botao("cancelar", "Cancelar")]
            botoes.append(
                Botao("zerar", "Zerar permissões", estilo=PERIGO, desativado=bool(p.motivo or not p.ordem))
            )
        else:
            restaurar = self.tela == "restaurar"
            if restaurar:
                cor = v.AMBAR
                instante, origem = next((t, a) for k, t, a in l.backups if k == p.backup)
                nome = "Antes do push" if origem == "push" else "Backup"
                texto = f"## Restaurar permissões?\n{nome} <t:{instante}:f>  ·  `{p.backup}`\n"
                texto += _resumo(p) + "\n-# Os acessos salvos substituirão os atuais nos itens do backup."
                if len(l.backups) > 1:
                    opcoes = [
                        discord.SelectOption(
                            label={
                                "zerar": "Antes de zerar",
                                "restaurar": "Antes de restaurar",
                                "push": "Antes do push",
                            }[acao]
                            + " · "
                            + time.strftime("%d/%m %H:%M UTC", time.gmtime(t)),
                            description=k,
                            value=k,
                            default=k == p.backup,
                        )
                        for k, t, acao in l.backups[self.pagina * 25 : self.pagina * 25 + 25]
                    ]
                    componentes.append(ui.ActionRow(Menu("escolher", "Escolha o backup", opcoes)))
                    if len(l.backups) > 25:
                        componentes.append(
                            navegacao(self.pagina, math.ceil(len(l.backups) / 25), "anterior", "proxima")
                        )
            else:
                cor = v.VERMELHO
                texto = "## Zerar permissões?\n" + _resumo(p)
                texto += "\n**Inclui @everyone.** Membros podem perder acesso aos canais.\n-# O backup guarda permissões. Cargos, canais e mensagens serão mantidos."
            botoes = [
                Botao("voltar", "Voltar"),
                Botao(
                    "aplicar",
                    "Restaurar backup" if restaurar else "Confirmar limpeza",
                    estilo=PERIGO,
                    desativado=bool(p.motivo or not p.ordem),
                ),
            ]
        componentes.insert(2, ui.TextDisplay(texto))
        self.add_item(ui.Container(*componentes, ui.ActionRow(*botoes), accent_color=cor))

    async def clicar(self, interaction, acao, valor=None):
        self.ocupado = True
        await interaction.response.defer()
        try:
            if acao == "cancelar":
                self.stop()
                await interaction.edit_original_response(
                    view=v.cartao("Painel fechado", "Nenhuma alteração.", v.NEUTRO)
                )
                return
            if acao == "aplicar" and self.tela in ("zerar", "restaurar"):
                if (
                    self.atual.motivo
                    or not self.atual.ordem
                    or bool(self.atual.backup) != (self.tela == "restaurar")
                ):
                    raise Aviso("Confira os itens selecionados.")
                self.stop()
                inicio = time.monotonic()
                await interaction.edit_original_response(
                    view=v.cartao("Conferindo permissões", "Acompanhe o andamento na mensagem do comando.")
                )
                t = await self.servico.perms.aplicar(self.atual, self.autor, self.publica)
                if time.monotonic() - inicio < 840:
                    with contextlib.suppress(*FALHAS_REDE):
                        await interaction.edit_original_response(
                            view=resultado(t, privado=True), allowed_mentions=SEM_MENCOES
                        )
                return
            if acao in ("anterior", "proxima"):
                self.pagina += 1 if acao == "proxima" else -1
            elif acao == "voltar":
                self.tela = "inicio"
                self.pagina = 0
                self.atual = self.zerar
            elif acao in ("zerar", "protegidos") and self.tela == "inicio":
                self.tela = acao
            elif (acao == "restaurar" and self.tela == "inicio") or (
                acao == "escolher" and self.tela == "restaurar"
            ):
                await self.servico._conferir_versao(self.plano)
                await _validar(self.servico.bot, self.plano.vinculo, self.plano.origem.id, self.autor)
                codigo = valor if acao == "escolher" else self.plano.backups[0][0]
                self.atual = await self.servico.perms.previa(self.plano, codigo)
                self.tela = "restaurar"
            self.montar()
            self.mensagem = await interaction.edit_original_response(view=self, allowed_mentions=SEM_MENCOES)
        finally:
            self.ocupado = False


def resultado(t, *, privado=False):
    if t.cancelado:
        titulo, cor = "Operação cancelada", v.AMBAR
    elif t.suspenso:
        titulo, cor = "Progresso salvo", v.AMBAR
    elif t.aviso:
        titulo, cor = "Operação interrompida", v.AMBAR
    else:
        titulo, cor = ("Permissões restauradas" if t.backup else "Limpeza concluída"), v.VERDE
    texto = f"**{t.passo}/{len(t.ordem)}**  ·  Backup `{t.lote}`"
    if privado and t.aviso:
        texto += "\n" + t.aviso
    texto += "\n-# Os acessos anteriores ficam em `_cmd perms`."
    return v.cartao(titulo, texto, cor)


class ControlePermissoes(ui.LayoutView):
    def __init__(self, op, *, temporario=False):
        super().__init__(timeout=480 if temporario else None)
        self.op = op
        t = op.t
        titulo = "Restaurando permissões" if t.backup else "Zerando permissões"
        corpo = f"## {titulo}\n**{t.passo}/{len(t.ordem)}**  ·  {t.passo * 100 // max(1, len(t.ordem))}%"
        if t.esperas:
            corpo += f"\n-# O Discord limitou os envios. Retomada <t:{math.ceil(max(t.esperas.values()))}:R>."
        self.add_item(
            ui.Container(
                ui.TextDisplay(corpo),
                ui.ActionRow(Botao("parar", "Cancelar", estilo=PERIGO)),
                accent_color=v.AMBAR if t.esperas else v.AZUL,
            )
        )

    async def clicar(self, interaction, acao):
        await interaction.response.defer(ephemeral=True, thinking=True)
        t = self.op.t
        if (
            interaction.user.id != t.autor
            or str(interaction.guild_id) != t.servidor
            or self.op.servico.perms.ativos.get(self.op.vinculo.codigo) is not self.op
        ):
            texto = "Somente quem iniciou a operação pode interrompê-la enquanto estiver em andamento."
        else:
            try:
                await _validar(self.op.bot, self.op.vinculo, t.servidor, t.autor)
                await self.op.cancelar()
                texto = "O que já foi alterado fica salvo. Use `_cmd perms` para restaurar."
            except (Aviso, *FALHAS_REDE) as erro:
                texto = motivo(erro)
        await interaction.edit_original_response(
            view=v.cartao("Permissões", texto), allowed_mentions=SEM_MENCOES
        )


class Monitor:
    def __init__(self, mensagem):
        self.mensagem = mensagem
        self.proxima = 0
        self.vista = None
        self.espera = None

    async def atualizar(self, op, *, final=False):
        if not self.mensagem:
            return
        espera = op.t.esperas.get("perms")
        if not final and time.monotonic() < self.proxima and self.espera == espera:
            return
        self.espera = espera
        vista = resultado(op.t) if final else ControlePermissoes(op)
        try:
            await asyncio.wait_for(self.mensagem.edit(view=vista, allowed_mentions=SEM_MENCOES), 10)
        except FALHAS_REDE as erro:
            vista.stop()
            logger.warning("Permissões %s | painel indisponível (%s)", op.t.lote, type(erro).__name__)
            if isinstance(erro, discord.NotFound):
                self.mensagem = None
        else:
            if self.vista:
                self.vista.stop()
            self.vista = vista
        self.proxima = time.monotonic() + 4
