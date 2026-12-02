from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sqlite3
import time
import uuid
from collections import deque
from pathlib import Path

import discord

from ..tts.configuracao.regras_de_fala import alvo_ignorado_tts
from .anuncios_tts import DIA, HistoricoAnunciosTTS, ler_autodelete


logger = logging.getLogger(__name__)
USO = "`_cmd anunciar [--teste] [--autodelete 48h]`"
TITULO = "Terminal · anunciar"
MAX_TEXTO = 2000


def _resumo(linha) -> str:
    texto = (
        f"Anúncio `{linha['codigo']}`\n"
        f"Enviados **{linha['enviados']}** · Ignorados **{linha['ignorados']}** · Falhas **{linha['falhas']}**"
    )
    if linha["pendentes"]:
        texto += f"\nEnvios pendentes **{linha['pendentes']}**"
    if linha["recolhido"]:
        texto += f"\nMensagens a recolher **{linha['mensagens_publicadas']}**"
    return texto


class _BotaoAnuncio(discord.ui.Button):
    def __init__(self, label, style, acao):
        super().__init__(label=label, style=style)
        self.acao = acao

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.acao(interaction)


class _TextoAnuncio(discord.ui.Modal):
    def __init__(self, abertura: _AbrirAnuncio):
        super().__init__(title="Escrever anúncio", timeout=600)
        self.abertura = abertura
        self.texto = discord.ui.TextInput(label="Texto do anúncio", style=discord.TextStyle.paragraph,
                                         max_length=MAX_TEXTO)
        self.add_item(self.texto)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        texto = self.texto.value.strip()
        if not texto:
            await interaction.response.send_message("Escreva o texto do anúncio.", ephemeral=True)
            return
        await self.abertura.mostrar_previa(interaction, texto)


class _AbrirAnuncio(discord.ui.LayoutView):
    def __init__(self, servico: AnunciosTTS, autor: int, servidor_teste: int | None,
                 texto: str, prazo: str, autodelete: int):
        super().__init__(timeout=600)
        self.servico = servico
        self.autor = autor
        self.servidor_teste = servidor_teste
        self.texto = texto
        self.prazo = prazo
        self.autodelete = autodelete
        self.mensagem: discord.Message | None = None
        rotulo = "Abrir prévia" if texto else "Escrever anúncio"
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("## Anúncio de atualização"),
            discord.ui.ActionRow(_BotaoAnuncio(rotulo, discord.ButtonStyle.primary, self.abrir)),
            accent_color=discord.Colour.blurple(),
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.autor and not self.is_finished():
            return True
        await interaction.response.send_message("Esta sessão está indisponível para você.", ephemeral=True)
        return False

    async def abrir(self, interaction: discord.Interaction) -> None:
        if self.texto:
            await self.mostrar_previa(interaction, self.texto)
        else:
            await interaction.response.send_modal(_TextoAnuncio(self))

    async def mostrar_previa(self, interaction: discord.Interaction, texto: str) -> None:
        if not await self.interaction_check(interaction):
            return
        painel = self.mensagem or interaction.message
        if painel is None:
            await interaction.response.send_message("Abra outro rascunho pelo comando.", ephemeral=True)
            return
        self.stop()
        await interaction.response.defer(ephemeral=True, thinking=True)
        with contextlib.suppress(discord.HTTPException):
            await painel.edit(view=self.servico.aviso(TITULO, "Prévia aberta pelo proprietário."))
        await interaction.edit_original_response(
            view=_PainelAnuncio(self, painel, texto), allowed_mentions=discord.AllowedMentions.none(),
        )

    async def on_timeout(self) -> None:
        if self.mensagem is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.mensagem.edit(view=self.servico.aviso(TITULO, "Rascunho expirado."))


class _PainelAnuncio(discord.ui.LayoutView):
    def __init__(self, abertura: _AbrirAnuncio, painel: discord.Message, texto: str):
        super().__init__(timeout=600)
        self.abertura = abertura
        self.painel = painel
        self.texto = texto
        self.servico = abertura.servico
        prazo = f"Autodelete em **{abertura.prazo}**" if abertura.prazo else "Sem autodelete"
        modo = " · Teste neste servidor" if abertura.servidor_teste is not None else ""
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(prazo + modo), discord.ui.TextDisplay(texto),
            discord.ui.ActionRow(
                _BotaoAnuncio("Enviar", discord.ButtonStyle.success, self.enviar),
                _BotaoAnuncio("Cancelar", discord.ButtonStyle.secondary, self.cancelar),
            ),
            accent_color=discord.Colour.blurple(),
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.abertura.autor and not self.is_finished()

    async def enviar(self, interaction: discord.Interaction) -> None:
        if self.is_finished():
            return
        self.stop()
        codigo = uuid.uuid4().hex[:12]
        await interaction.response.edit_message(view=self.servico.aviso(TITULO, f"Preparando anúncio `{codigo}`."))
        try:
            await self.servico.confirmar(
                codigo, self.texto, self.abertura.autodelete, self.abertura.servidor_teste,
                (self.painel.channel.id, self.painel.id),
            )
        except Exception as exc:
            logger.warning("Falha ao registrar anúncio de TTS (%s)", type(exc).__name__)
            await interaction.edit_original_response(
                view=self.servico.aviso(TITULO, "Falha ao preparar o anúncio.", ok=False),
            )

    async def cancelar(self, interaction: discord.Interaction) -> None:
        if self.is_finished():
            return
        self.stop()
        aviso = self.servico.aviso(TITULO, "Anúncio cancelado.")
        await interaction.response.edit_message(view=aviso)
        with contextlib.suppress(discord.HTTPException):
            await self.painel.edit(view=aviso)


class AnunciosTTS:
    def __init__(self, cog, caminho: Path):
        self.cog = cog
        self.bot = cog.bot
        self.banco = HistoricoAnunciosTTS(caminho)
        self.aviso = cog._make_notice
        self._eventos = deque(maxlen=8192)
        self._gravacao = asyncio.Lock()
        self._acordar = asyncio.Event()
        self._tarefa: asyncio.Task | None = None
        self._iniciado = False

    def iniciar(self) -> None:
        self._tarefa = asyncio.create_task(self._processar(), name="anuncios-tts")

    async def fechar(self) -> None:
        if self._tarefa is not None:
            self._tarefa.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._tarefa
        if self._iniciado:
            try:
                await self._gravar_uso()
            except Exception as exc:
                logger.warning("Falha ao gravar uso de TTS (%s)", type(exc).__name__)

    def registrar_uso(self, item, *, sintetizado: bool, reproduzido: bool) -> None:
        mensagem = getattr(item, "message_id", 0)
        servidor = getattr(item, "guild_id", 0)
        canal = getattr(item, "text_channel_id", 0)
        if not (mensagem and servidor and canal) or getattr(item, "chatbot_is_mirror", False):
            return
        agora = time.time()
        self._eventos.append((str(mensagem), str(servidor), str(canal),
                              agora if sintetizado else None, agora if reproduzido else None))

    async def _gravar_uso(self) -> None:
        async with self._gravacao:
            if self._eventos:
                eventos = list(self._eventos)
                self._eventos.clear()
                try:
                    await asyncio.to_thread(self.banco.registrar_uso, eventos)
                except BaseException:
                    self._eventos.extendleft(reversed(eventos))
                    raise

    def _canal_elegivel(self, servidor: int, canal: int):
        guild = self.bot.get_guild(servidor)
        db = getattr(self.bot, "settings_db", None)
        if guild is None or guild.unavailable or guild.me is None or db is None:
            return None
        destino = guild.get_channel_or_thread(canal)
        if not isinstance(destino, discord.abc.Messageable):
            return None
        regras = db.get_guild_tts_defaults(servidor)
        if alvo_ignorado_tts(regras, None, destino):
            return None
        permissoes = destino.permissions_for(guild.me)
        if not permissoes.view_channel:
            return None
        if isinstance(destino, discord.Thread):
            if destino.archived or destino.locked or not permissoes.send_messages_in_threads:
                return None
            if destino.is_private() and destino.me is None and not permissoes.manage_threads:
                return None
        elif not permissoes.send_messages:
            return None
        return destino

    def _destino(self, servidor: int, canais: list[int]):
        for canal in canais:
            destino = self._canal_elegivel(servidor, canal)
            if destino is not None:
                return destino
        return None

    async def confirmar(self, codigo: str, texto: str, autodelete: int, servidor_teste: int | None,
                        painel: tuple[int, int]) -> None:
        if not self._iniciado:
            raise RuntimeError("Armazenamento de anúncios indisponível")
        await self._gravar_uso()
        rankings = await asyncio.to_thread(self.banco.canais_por_uso, time.time())
        servidores = [servidor_teste] if servidor_teste is not None else [guild.id for guild in self.bot.guilds]
        destinos = []
        for servidor in servidores:
            canal = self._destino(servidor, rankings.get(servidor, []))
            if canal is not None:
                destinos.append((servidor, canal.id))
        await asyncio.to_thread(self.banco.criar, codigo, texto, autodelete, painel,
                                destinos, len(servidores) - len(destinos))
        self._acordar.set()

    async def _enviar(self, linha) -> None:
        servidor = int(linha["servidor"])
        destino = None
        mensagem = None
        try:
            destino = self._canal_elegivel(servidor, int(linha["canal"]))
            if destino is None:
                rankings = await asyncio.to_thread(self.banco.canais_por_uso, time.time())
                destino = self._destino(servidor, rankings.get(servidor, []))
            if destino is not None:
                mensagem = await destino.send(linha["texto"], allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:
            logger.info("Falha em entrega de anúncio de TTS (%s)", type(exc).__name__)
            estado = "falhou"
        else:
            estado = "enviado" if mensagem is not None else "ignorado"
        enviado_em = time.time()
        while True:
            try:
                await asyncio.to_thread(
                    self.banco.concluir_envio, linha["entrega_id"], estado, enviado_em,
                    canal=destino.id if mensagem is not None else None,
                    mensagem=mensagem.id if mensagem is not None else None,
                )
                return
            except sqlite3.OperationalError as exc:
                logger.warning("Falha ao gravar a entrega de um anúncio de TTS (%s)", type(exc).__name__)
                await asyncio.sleep(5)

    async def _excluir(self, linha) -> None:
        canal = self.bot.get_partial_messageable(int(linha["canal"]))
        mensagem = canal.get_partial_message(int(linha["mensagem"]))
        tentar_em = None
        try:
            await mensagem.delete()
        except discord.NotFound:
            pass
        except (discord.HTTPException, OSError, asyncio.TimeoutError):
            tentar_em = time.time() + 300
        await asyncio.to_thread(self.banco.concluir_exclusao, linha["entrega_id"], tentar_em=tentar_em)

    async def _publicar_resumo(self, linha) -> None:
        canal = self.bot.get_partial_messageable(int(linha["canal_painel"]))
        mensagem = canal.get_partial_message(int(linha["mensagem_painel"]))
        try:
            await mensagem.edit(view=self.aviso(TITULO, _resumo(linha), ok=not linha["falhas"]),
                                allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.Forbidden):
            pass
        except (discord.HTTPException, OSError, asyncio.TimeoutError):
            return
        await asyncio.to_thread(self.banco.marcar_relatado, linha["codigo"])

    async def _processar(self) -> None:
        await self.bot.wait_until_ready()
        proxima_limpeza = 0.0
        while True:
            self._acordar.clear()
            envios = []
            try:
                if not self._iniciado:
                    await asyncio.to_thread(self.banco.iniciar)
                    self._iniciado = True
                await self._gravar_uso()
                agora = time.time()
                if agora >= proxima_limpeza:
                    await asyncio.to_thread(self.banco.limpar_uso, agora)
                    proxima_limpeza = agora + DIA
                envios = await asyncio.to_thread(self.banco.reservar_envios, 3)
                await asyncio.gather(*(self._enviar(linha) for linha in envios))
                exclusoes = await asyncio.to_thread(self.banco.exclusoes_vencidas, time.time(), 6)
                await asyncio.gather(*(self._excluir(linha) for linha in exclusoes))
                for linha in await asyncio.to_thread(self.banco.resumos):
                    await self._publicar_resumo(linha)
            except Exception as exc:
                logger.warning("Falha no processamento de anúncios de TTS (%s)", type(exc).__name__)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._acordar.wait(), timeout=1 if envios else 5)

    async def executar(self, ctx, argumentos: list[str]) -> None:
        operacao = argumentos[0].casefold() if argumentos else ""
        if operacao in {"status", "recolher"}:
            if len(argumentos) != 2 or not re.fullmatch(r"[0-9a-f]{12}", argumentos[1].casefold()):
                await self.cog._reply_notice(ctx, TITULO, f"Use `_cmd anunciar {operacao} <código>`.", ok=False)
                return
            codigo = argumentos[1].casefold()
            if not self._iniciado:
                await self.cog._reply_notice(ctx, TITULO, "Armazenamento de anúncios indisponível.", ok=False)
                return
            try:
                if operacao == "recolher":
                    await asyncio.to_thread(self.banco.recolher, codigo, time.time())
                    self._acordar.set()
                linhas = await asyncio.to_thread(self.banco.resumos, codigo)
            except Exception as exc:
                logger.warning("Falha ao consultar anúncio de TTS (%s)", type(exc).__name__)
                await self.cog._reply_notice(ctx, TITULO, "Falha ao acessar o anúncio.", ok=False)
                return
            await self.cog._reply_notice(ctx, TITULO, _resumo(linhas[0]) if linhas else "Anúncio não encontrado.",
                                         ok=bool(linhas))
            return

        prazo = ""
        autodelete = 0
        servidor_teste = None
        opcoes = iter(argumentos)
        for opcao in opcoes:
            if opcao == "--autodelete" and not prazo:
                prazo = next(opcoes, "").casefold()
                try:
                    autodelete = ler_autodelete(prazo)
                except ValueError as exc:
                    await self.cog._reply_notice(ctx, TITULO, str(exc), ok=False)
                    return
            elif opcao == "--teste" and servidor_teste is None:
                servidor_teste = ctx.guild.id
            else:
                await self.cog._reply_notice(ctx, TITULO, f"Use {USO}.", ok=False)
                return

        texto = ""
        referencia = ctx.message.reference
        if referencia is not None:
            if getattr(referencia, "channel_id", None) != ctx.channel.id or not referencia.message_id:
                await self.cog._reply_notice(ctx, TITULO, "Responda a uma mensagem de texto deste canal.", ok=False)
                return
            try:
                mensagem = referencia.resolved
                if not isinstance(mensagem, discord.Message):
                    mensagem = await ctx.channel.fetch_message(referencia.message_id)
                texto = mensagem.content.strip()
            except discord.HTTPException:
                await self.cog._reply_notice(ctx, TITULO, "A mensagem respondida está indisponível.", ok=False)
                return
            if not 0 < len(texto) <= MAX_TEXTO:
                await self.cog._reply_notice(ctx, TITULO, "O anúncio deve ter entre 1 e 2.000 caracteres.", ok=False)
                return

        painel = _AbrirAnuncio(self, ctx.author.id, servidor_teste, texto, prazo, autodelete)
        painel.mensagem = await ctx.reply(view=painel, mention_author=False,
                                          allowed_mentions=discord.AllowedMentions.none())
