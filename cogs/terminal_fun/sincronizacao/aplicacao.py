from __future__ import annotations

import asyncio
import base64
import copy
import logging
import time
from collections import defaultdict
from dataclasses import dataclass

import aiohttp
import discord

from . import emojis, foruns, onboarding
from .comparacao import (
    ADMIN,
    ORDEM,
    Mudanca,
    Plano,
    fotografia,
    grupo_ordem,
    ordenados,
    referencias,
    traduzir,
)
from .estado import Aviso, Banco, Servidor
from .hierarquia import OrdemCargos, faixa_cargos, hierarquia
from .inventario import (
    MANTER_ADMIN,
    CargoProtegido,
    autorizar,
    capturar_acessos,
    cargos_administrador,
    ler_par,
    montar,
    regras_canal,
    separar_regras,
    url_midia,
    validar_exclusao,
)
from .limites import Escritas, prazo
from .lote import Lote, fila

logger = logging.getLogger(__name__)
DESATUALIZADO = "Algo mudou desde a prévia. Abra `_cmd push` de novo para revisar."
FALHAS_REDE = (aiohttp.ClientError, OSError, asyncio.TimeoutError, discord.HTTPException, discord.RateLimited)


_CAMPOS = {
    "name": "nome",
    "type": "tipo do canal",
    "parent_id": "categoria ou fórum",
    "permission_overwrites": "permissões do canal",
    "bitrate": "taxa de bits",
    "user_limit": "limite de pessoas",
    "rtc_region": "região de voz",
    "rate_limit_per_user": "modo lento",
    "video_quality_mode": "qualidade de vídeo",
    "topic": "assunto",
    "nsfw": "restrição de idade",
    "available_tags": "etiquetas do fórum",
    "applied_tags": "etiquetas do tópico",
    "position": "posição",
    "sound": "arquivo de som",
    "permissions": "permissões",
    "colors": "cores",
    "icon": "ícone",
}


def _campos_invalidos(erro):
    # Somente nomes conhecidos. Nunca gravar a resposta, a mídia ou o texto dos usuários.
    erros = getattr(erro, "_errors", None)
    if not isinstance(erros, dict):
        return []
    return [
        c
        for c in _CAMPOS
        if c in erros or any(k.isdigit() and isinstance(v, dict) and c in v for k, v in erros.items())
    ]


def motivo(erro, m=None):
    if isinstance(erro, Aviso):
        return str(erro)
    if isinstance(erro, discord.HTTPException):
        if m and m.acao == "excluir" and m.item.tipo == "cargo":
            if erro.code == 10011:
                return "O cargo não existe mais no destino."
            if erro.code == 50013:
                return "O Discord recusou a exclusão deste cargo. Confira a hierarquia (50013)."
        if erro.code == 50024:
            if m and m.item.canal in (5, 13, 15):
                return "O Discord recusou esse tipo de canal. Confira Comunidade no destino (50024)."
            return "O Discord não permite essa ação neste tipo de canal (50024)."
        if erro.code == 50035:
            campos = ", ".join(_CAMPOS[k] for k in _campos_invalidos(erro)[:3])
            if campos:
                return f"O Discord recusou o envio. Confira {campos} (50035)."
            return "O Discord recusou os dados do item sem indicar o campo (50035)."
        if erro.code == 50013 or isinstance(erro, discord.Forbidden):
            if m and m.item.tipo == "cargo":
                return "A Osaka precisa da permissão Gerenciar cargos e de um cargo acima do alvo."
            if m and m.item.tipo == "topico":
                return "Confira Enviar mensagens e Gerenciar tópicos no fórum de destino."
            return "Confira as permissões e a posição do cargo do bot."
    if isinstance(erro, discord.NotFound):
        return "O Discord não encontrou este item."
    if (
        isinstance(erro, discord.RateLimited)
        or isinstance(erro, discord.HTTPException)
        and erro.status == 429
    ):
        return "O Discord limitou os pedidos. Tente novamente mais tarde."
    if isinstance(erro, discord.HTTPException):
        if erro.code in emojis.LOTACAO:
            return emojis.SEM_VAGAS[emojis.LOTACAO[erro.code]]
        return {
            30005: "O servidor não tem espaço para mais cargos.",
            30013: "O servidor não tem espaço para mais canais.",
            160006: "O destino atingiu o limite de tópicos ativos.",
        }.get(erro.code, f"Discord · erro {erro.code or erro.status}")
    if isinstance(erro, FALHAS_REDE):
        return "A conexão caiu. Confira o destino antes de tentar de novo."
    return "Algo impediu a sincronização. Confira a prévia com `_cmd link`."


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
        raise Aviso("Vincule primeiro o cargo, a categoria, o fórum ou o emoji necessário.")
    campos = traduzir(m.dados, mapa)
    if m.acao == "criar":
        campos = {campo: valor for campo, valor in campos.items() if valor is not None}
        if m.item.canal in (2, 13):
            for campo in ("nsfw", "user_limit", "rate_limit_per_user"):
                if not campos.get(campo):
                    campos.pop(campo, None)
    foruns.preparar(plano, m, campos, mapa)
    if "permission_overwrites" in campos and m.acao == "editar":
        alvo = plano.destino.itens[m.alvo]
        campos["permission_overwrites"].extend(alvo.cargos_locais if plano.completo else alvo.locais)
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
    if tipo == "topico":
        if criar:
            return await foruns.criar(http, dados, razao)
        if not excluir:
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
        plano.base[m.chave] = fotografia(origem.itens[m.chave])
        plano.outra_base[alvo] = fotografia(novo)
    item = destino.itens[alvo]
    if item.canal == 15 and "available_tags" in m.campos:
        item.etiquetas = retorno.get("available_tags") or []
    adaptados = plano.adaptacoes(m)
    acessos_confirmados = True
    for campo, valor in traduzir(m.dados, plano.mapa).items():
        parcial = "_parcial_" + campo
        plano.base[m.chave].pop(parcial, None)
        plano.outra_base[alvo].pop(parcial, None)
        if campo in adaptados:
            plano.outra_base[alvo][parcial] = True
        if campo == "available_tags":
            valor = foruns.definicoes(item.etiquetas)
        if campo == "permission_overwrites" and plano.completo and not plano.so_estrutura:
            # Um POST já confirmado mantém seu vínculo mesmo que a lista de
            # acessos divirja. A próxima prévia oferece só a correção do canal.
            regras, locais = separar_regras(retorno, destino.itens)
            acessos_confirmados = (
                "permission_overwrites" in retorno and regras == valor and locais == item.cargos_locais
            )
            valor, item.locais = regras, locais
        if campo in ("icon", "banner"):
            valor = retorno.get(campo)
            plano.base[m.chave]["_ok_" + campo] = campo not in adaptados
            plano.outra_base[alvo]["_ok_" + campo] = campo not in adaptados
        item.dados[campo] = valor
        plano.base[m.chave][campo] = origem.itens[m.chave].dados[campo]
        plano.outra_base[alvo][campo] = valor
    return acessos_confirmados


def posicoes(plano: Plano, atual: Servidor, tipo: str):
    """Ordena os cargos pela hierarquia e os canais pelas vagas de cada grupo."""
    if tipo == "cargo":
        movimento = OrdemCargos.iniciar(plano, atual).planejar(plano, atual)
        return movimento.dados if movimento else []
    grupos = defaultdict(list)
    for chave, alvo in plano.mapa.items():
        a = plano.origem.itens.get(chave)
        b = atual.itens.get(alvo)
        if not a or not b or a.gerido or b.gerido or chave == plano.origem.id or alvo == atual.id:
            continue
        if a.tipo != tipo and not (tipo == "canal" and a.tipo == "categoria"):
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
class Pedido:
    indice: int
    m: Mudanca
    enviado: bool = False
    adiar: bool = False
    estado: tuple[str, ...] = ()
    cargos: OrdemCargos | None = None
    perguntas: tuple[int, ...] = ()
    pendencia_onboarding: str = ""
    acessos_confirmados: bool = True


def _prioridade(m):
    if onboarding.pertence(m):
        return 2, len(ORDEM)
    if m.acao == "excluir":
        return 3, -ORDEM[m.item.tipo]
    if m.acao == "ordenar":
        return 2, 0
    if m.item.tipo == "topico":
        if m.acao == "editar" and any(k in m.campos for k in foruns.ESTADO):
            # Fechar um tópico recém-criado antes de publicar o próximo.
            return -1, ORDEM["topico"]
        if m.acao == "criar":
            return 0, ORDEM["topico"], int(m.chave)
    if m.acao == "criar" and m.item.tipo == "cargo":
        # O Discord insere o cargo novo na base. Criar primeiro o mais alto.
        return 0, ORDEM["cargo"], -m.item.posicao, int(m.chave)
    return 0 if m.acao == "criar" else 1, ORDEM[m.item.tipo]


class Aplicacao:
    """Uma requisição por fila. Só o coordenador altera os pares e grava o banco."""

    def __init__(self, bot, banco: Banco, plano: Plano, lote: Lote):
        self.bot = bot
        self.http = Escritas(bot.http)
        self.banco = banco
        self.plano = plano
        self.lote = lote
        self.autor = lote.autor
        self.razao = f"Osaka • push {lote.lote} • admin {self.autor}"
        self.destino = int(plano.destino.id)
        self.parar = asyncio.Event()
        self.pendentes = {}
        self.ativos = {}
        self.reler = set(lote.esperas)
        self.renovar = 0
        self.iniciado = False

    @property
    def codigo(self):
        return self.plano.vinculo.codigo

    def suspender(self):
        self.lote.suspenso = True
        self.parar.set()

    async def cancelar(self):
        if self.parar.is_set():
            return
        self.lote.cancelado = True
        self.parar.set()
        await asyncio.to_thread(self.banco.cancelar, self.codigo, self.lote.lote)
        logger.info("Push %s | cancelamento solicitado", self.lote.lote)

    async def _salvar(self, registro=None):
        await asyncio.to_thread(self.banco.salvar, self.plano.vinculo, registro, execucao=self.lote)

    async def _iniciar_com_backup(self, novo):
        p, lote = self.plano, self.lote
        antes = None
        if novo:
            # O servidor foi relido e comparado com a prévia. Salvar uma única
            # vez mesmo que o push volte a rodar após uma queda ou um 429.
            antes = capturar_acessos(p.destino)
            await asyncio.to_thread(self.banco.salvar, p.vinculo, execucao=lote, backup=antes)
        try:
            salvo = await asyncio.to_thread(self.banco.backup, p.vinculo.codigo, p.destino.id, lote.lote)
            if not salvo or (novo and salvo != antes):
                raise Aviso("O backup do destino não foi confirmado. Push interrompido.")
        except Exception:
            if novo:
                await asyncio.to_thread(self.banco.encerrar, p.vinculo.codigo, lote.lote)
            raise
        if not novo:
            await self._salvar()

    async def _revalidar(self):
        p = self.plano
        a, b = await ler_par(self.bot, p.origem.id, p.destino.id, self.autor, p.vinculo)
        novo = Plano(p.vinculo, a, b, so_estrutura=self.lote.so_estrutura, completo=self.lote.completo)
        self.pendentes = self.lote.revalidar(novo)
        self.plano = novo
        self._conferir_vagas()
        self.renovar = time.monotonic() + 30

    async def _ordenar(self, pedido):
        p = self.plano
        tipo = pedido.m.chave
        # Ordenar cargos ou canais não depende da rota de emojis nem da de sons.
        gid = int(p.destino.id)
        if tipo == "cargo":
            origem, guild, membro_bot = await asyncio.gather(
                autorizar(self.bot, p.origem.id, self.autor, http=self.http),
                autorizar(self.bot, p.destino.id, self.autor, http=self.http),
                self.http.get_member(gid, self.bot.user.id),
            )
            if p.bots:
                atuais = {str(r["id"]): r for r in origem["roles"]}
                for k in p.bots:
                    cargo = atuais.get(k)
                    if (
                        not cargo
                        or str((cargo.get("tags") or {}).get("bot_id")) != p.origem.itens[k].bot_id
                        or cargo["position"] != p.origem.itens[k].posicao
                    ):
                        raise Aviso("Os cargos de bots mudaram na origem. Confira a ordem em `_cmd push`.")
            bots_locais = {p.destino.itens[k].bot_id for k in p.cargos_exclusivos} - {None}
            if bots_locais and any(
                str((r.get("tags") or {}).get("bot_id")) in bots_locais for r in origem["roles"]
            ):
                raise Aviso("Os cargos de bots mudaram na origem. Confira a ordem em `_cmd push`.")
            return await self._ordenar_cargos(pedido, guild, membro_bot)
        guild = await autorizar(self.bot, p.destino.id, self.autor)
        membro = await self.bot.http.get_member(gid, self.bot.user.id)
        canais = await self.bot.http.get_all_guild_channels(gid)
        atual = montar(guild, canais, [], [], membro)
        mudancas = posicoes(p, atual, tipo)
        antes = {d["id"]: atual.itens[d["id"]].posicao for d in mudancas}
        if mudancas and not self.parar.is_set():
            pedido.enviado = True
            await self.http.bulk_channel_update(self.destino, mudancas, reason=self.razao)
        depois = {d["id"]: d["position"] for d in mudancas}
        return atual, antes, depois

    async def _ordenar_cargos(self, pedido, guild, membro_bot):
        # Um passo por vez. O coordenador salva a sequência confirmada entre
        # passos e a fila normal trata cancelamento, reinício e HTTP 429.
        async def ler():
            roles = await self.http.get_roles(self.destino)
            return montar(dict(guild, roles=roles), [], [], [], membro_bot)

        atual = await ler()
        sequencia = hierarquia(atual)
        faixa = faixa_cargos(atual, sequencia)
        logger.info(
            "Push %s | ordem=cargos leitura topo_id=%d topo_bruto=%d abaixo=%d empatados=%d total=%d",
            self.lote.lote,
            -atual.hierarquia[1],
            faixa.topo_bruto,
            faixa.abaixo,
            faixa.empatados,
            len(sequencia),
        )
        if self.lote.ordem_cargos is None:
            anteriores = set(self.lote.anteriores)
            previa = [k for k in hierarquia(self.plano.destino) if k in anteriores]
            if [k for k in sequencia if k in anteriores] != previa:
                raise Aviso(DESATUALIZADO)
        ordem = copy.deepcopy(self.lote.ordem_cargos) or OrdemCargos.iniciar(self.plano, atual)
        pedido.cargos = ordem
        movimento = ordem.planejar(self.plano, atual, faixa)
        if movimento is None or self.parar.is_set():
            return atual, {}, {}
        dados = movimento.dados
        logger.info(
            "Push %s | ordem=cargos pares=%d exclusivos=%d corretos=%d desempate=%s "
            "destino_min=%d destino_max=%d enviar=%d",
            self.lote.lote,
            len(ordem.pares),
            len(ordem.exclusivos),
            ordem.certos,
            movimento.desempate,
            min(d["position"] for d in dados),
            max(d["position"] for d in dados),
            len(dados),
        )
        pedido.enviado = True
        try:
            resposta = await self.http.move_role_position(self.destino, dados, reason=self.razao)
        except discord.HTTPException as erro:
            if erro.code != 50013 or erro.status not in (400, 403):
                raise
            # Revalidar a hierarquia e as permissões antes de decidir se há
            # uma operação menor a tentar. Não repetir o lote negado.
            ordem.recusar(movimento)
            logger.warning(
                "Push %s | ordem=cargos codigo=50013 status=%d recusas=%d tamanho=%d cargo=%s",
                self.lote.lote,
                erro.status,
                ordem.recusas,
                len(dados),
                dados[0]["id"] if len(dados) == 1 else "-",
            )
            return atual, {}, {}

        conferido = None
        if resposta and all("position" in r and "permissions" in r for r in resposta):
            conferido = montar(dict(guild, roles=resposta), [], [], [], membro_bot)
        if (
            movimento.desempate
            or not conferido
            or hierarquia(conferido) != movimento.esperada
            or movimento.esperada == ordem.meta
        ):
            # Confirmar o desempate e o resultado final por uma leitura independente.
            conferido = await ler()
        observada = hierarquia(conferido)
        if movimento.desempate or observada != movimento.esperada:
            nova_faixa = faixa_cargos(conferido, observada)
            logger.info(
                "Push %s | ordem=cargos conferência mudou=%s esperada=%s topo_bruto=%d abaixo=%d empatados=%d",
                self.lote.lote,
                observada != sequencia,
                observada == movimento.esperada,
                nova_faixa.topo_bruto,
                nova_faixa.abaixo,
                nova_faixa.empatados,
            )
        ordem.conferir(movimento, conferido, atual)
        alterados = [k for k in ordem.moveis if atual.itens[k].posicao != conferido.itens[k].posicao]
        antes = {k: atual.itens[k].posicao for k in alterados}
        depois = {k: conferido.itens[k].posicao for k in alterados}
        return conferido, antes, depois

    def _atualizar_posicoes_cargos(self, atual):
        p = self.plano
        # O Discord pode renumerar também os cargos fixos. A retomada precisa
        # da mesma ordem do GET, inclusive para os cargos sem par no destino.
        for alvo, item in atual.itens.items():
            if item.tipo == "cargo" and alvo in p.destino.itens:
                p.destino.itens[alvo].posicao = item.posicao
        p.destino.hierarquia = atual.hierarquia

    async def _salvar_passo_cargos(self, pedido, resultado):
        _, antes, depois = resultado
        self.lote.salvar_ordem(pedido.indice, self.plano, pedido.m, pedido.cargos)
        registro = None
        if antes != depois:
            registro = (self.lote.lote, self.autor, self.destino, "ordenar", "cargo", antes, depois)
        await self._salvar(registro)

    def _confirmar_ordem(self, tipo, resultado):
        atual, antes, depois = resultado
        p = self.plano
        tipos = {"cargo"} if tipo == "cargo" else {"categoria", "canal"}
        for origem, alvo in p.mapa_ordem(tipo).items():
            if alvo in atual.itens and origem in p.origem.itens and atual.itens[alvo].tipo in tipos:
                p.base.setdefault(origem, {})["_posicao"] = p.origem.itens[origem].posicao
                p.outra_base.setdefault(alvo, {})["_posicao"] = depois.get(alvo, atual.itens[alvo].posicao)
                if alvo in p.destino.itens:
                    p.destino.itens[alvo].posicao = p.outra_base[alvo]["_posicao"]
        return tipo, antes, depois

    async def _enviar_onboarding(self, pedido):
        p = self.plano
        grupo = [self.pendentes[i] for i in pedido.perguntas]
        if self.lote.falhas and any(m.acao == "excluir" or m.remocoes for m in grupo):
            raise Aviso("Há exclusões no onboarding. Revise as falhas antes de aplicar.")
        # Confere novamente os dois administradores, a configuração e as referências
        # depois da criação de cargos/canais/emojis, inclusive após uma pausa.
        origem, destino = await ler_par(self.bot, p.origem.id, p.destino.id, self.autor, so_onboarding=True)
        if origem.onboarding != p.origem.onboarding or destino.onboarding != p.destino.onboarding:
            raise Aviso(onboarding.MUDOU)
        adiar = set()
        for m in grupo:
            for k in onboarding.requisitos(m):
                item = destino.itens.get(p.mapa.get(k))
                if not item and k in m.emojis_opcionais:
                    adiar.add(k)
                    continue
                if not item or not origem.itens.get(k) or item.tipo != origem.itens[k].tipo or item.gerido:
                    raise Aviso("Confira os canais, cargos e emojis vinculados à pergunta.")
                if (
                    item.tipo == "cargo"
                    and item.dados["permissions"] != p.destino.itens[p.mapa[k]].dados["permissions"]
                ):
                    raise Aviso("As permissões de um cargo da resposta mudaram. Revise o push.")
        nova, campos = onboarding.preparar_envio(p, grupo, adiar)
        ativacao = onboarding.validar(destino, nova, campos, plano=p)
        avisos = []
        if ativacao:
            avisos.append("Ativação pendente. " + ativacao)
        if adiar:
            avisos.append(f"Emojis de respostas pendentes · {len(adiar)}")
        pedido.pendencia_onboarding = "\n".join(avisos)
        if self.parar.is_set():
            return None
        # Guardar a configuração anterior e a intenção no mesmo commit do lote.
        onboarding.iniciar_envio(p, self.lote.lote, grupo, nova, campos)
        await self._salvar(
            (self.lote.lote, self.autor, self.destino, "backup", "onboarding", destino.onboarding, None)
        )
        if self.parar.is_set():
            return None
        pedido.enviado = True
        try:
            await self.http.edit_guild_onboarding(
                self.destino, reason=self.razao, **onboarding.envio(nova, campos)
            )
        except FALHAS_REDE as erro:
            if prazo(erro) or isinstance(erro, discord.HTTPException) and erro.status < 500:
                raise
            # Se a resposta se perdeu, verificar antes de considerar outro envio.
            logger.warning("Push %s | fila=onboarding resposta incerta, conferindo", self.lote.lote)
        try:
            resultado = await onboarding.consultar(self.bot.http, destino.id)
        except (Aviso, *FALHAS_REDE):
            # Um 429 na verificação não deve repetir um PUT já aceito.
            raise Aviso(onboarding.INCOMPLETO) from None
        onboarding.conferir(nova, resultado)
        return resultado

    async def _receber_onboarding(self, pedido, tarefa):
        p = self.plano
        grupo = [self.pendentes[i] for i in pedido.perguntas]
        registro = None
        try:
            retorno = tarefa.result()
        except (Aviso, *FALHAS_REDE) as erro:
            ate = prazo(erro)
            if p.vinculo.pendentes.get("onboarding") == self.lote.lote and (
                not pedido.enviado
                or ate
                or (isinstance(erro, discord.HTTPException) and 400 <= erro.status < 500)
            ):
                onboarding.encerrar_envio(p)
            if ate:
                self.lote.esperas["onboarding"] = ate
                self.reler.add("onboarding")
                logger.info("Push %s | fila=onboarding retomada=%.3f", self.lote.lote, ate)
            else:
                msg = motivo(erro)
                if isinstance(erro, discord.HTTPException):
                    if erro.code == 50013 or erro.status == 403:
                        msg = onboarding.PERMISSAO
                    elif erro.status == 400:
                        msg = f"Confira as perguntas e os canais exigidos pelo Discord ({erro.code or 400})."
                for i in pedido.perguntas:
                    self._falhar(i, msg)
                logger.warning(
                    "Push %s | fila=onboarding falha=%s codigo=%s",
                    self.lote.lote,
                    type(erro).__name__,
                    getattr(erro, "code", None),
                )
        else:
            if retorno is None:
                if p.vinculo.pendentes.get("onboarding") == self.lote.lote:
                    onboarding.encerrar_envio(p)
            else:
                registro = (
                    self.lote.lote,
                    self.autor,
                    self.destino,
                    "editar",
                    "onboarding",
                    p.destino.onboarding,
                    retorno,
                )
                onboarding.registrar(p, retorno)
                self.lote.onboarding_pendente = pedido.pendencia_onboarding
                self.lote.onboarding_confirmado = {
                    "ativo": retorno["enabled"],
                    "canais": len(retorno["default_channel_ids"]),
                    "perguntas": len(retorno["prompts"]),
                }
                for i in pedido.perguntas:
                    self.lote.itens[i].estado = "feito"
                    self.pendentes.pop(i)
                logger.info(
                    "Push %s | fila=onboarding conferido itens=%d canais=%d perguntas=%d ativo=%s parcial=%s",
                    self.lote.lote,
                    len(grupo),
                    len(retorno["default_channel_ids"]),
                    len(retorno["prompts"]),
                    retorno["enabled"],
                    bool(self.lote.onboarding_pendente),
                )
        if self.lote.falhas:
            self._propagar_falhas()
        await self._salvar(registro)

    async def _conferir_acessos(self, m):
        # Uma exceção incluída depois do backup não foi aprovada para remoção.
        canais = ()
        if m.item.tipo == "categoria":
            canais = await self.http.get_all_guild_channels(self.destino)
            atual = next((c for c in canais if str(c["id"]) == m.alvo), None)
        else:
            atual = await self.http.get_channel(int(m.alvo))
        destino = self.plano.destino.itens[m.alvo]
        esperado = regras_canal(
            {"permission_overwrites": destino.dados["permission_overwrites"] + destino.locais}
        )
        if (
            not atual
            or str(atual.get("id")) != m.alvo
            or str(atual.get("guild_id", self.destino)) != str(self.destino)
            or atual.get("type") != destino.canal
            or regras_canal(atual) != esperado
        ):
            raise Aviso(DESATUALIZADO)
        # Uma categoria pode propagar a mudança a um filho que ficou de fora.
        for canal in canais:
            if str(canal.get("parent_id")) == m.alvo and (
                not canal.get("name") or regras_canal(canal) == esperado
            ):
                raise Aviso("Um canal ainda está sincronizado com esta categoria. Revise os acessos.")

    async def _requisitar(self, pedido):
        p, m = self.plano, pedido.m
        if self.parar.is_set():
            return None
        if pedido.perguntas:
            return await self._enviar_onboarding(pedido)
        if m.acao == "ordenar":
            return await self._ordenar(pedido)
        if m.acao == "excluir":
            alvo = await validar_exclusao(self.bot, p.origem, p.destino, m, http=self.http)
            if self.parar.is_set():
                return None
            pedido.enviado = True
            await _enviar(self.http, self.destino, m, {}, self.razao)
            return alvo
        # Fixar o mapa antes de baixar arquivos. Os pares de outras filas podem mudar.
        mapa = dict(p.mapa)
        if p.completo and m.acao == "editar" and "permission_overwrites" in m.campos:
            await self._conferir_acessos(m)
        dados = await _preparar(self.bot.http, p, m, mapa)
        if (
            p.so_estrutura
            and m.acao == "criar"
            and "permission_overwrites" in dados
            and not discord.Permissions(p.destino.permissoes).administrator
        ):
            dados["permission_overwrites"].append(
                {"type": 1, "id": str(self.bot.user.id), "allow": "1024", "deny": "0"}
            )
        if m.acao == "criar" and any(mapa.get(k) not in p.destino.itens for k in p.requisitos(m)):
            pedido.adiar = True
            dados.pop("topic", None)
        if self.parar.is_set():
            return None
        pedido.enviado = True
        retorno = await _enviar(self.http, self.destino, m, dados, self.razao)
        if (
            p.completo
            and not p.so_estrutura
            and "permission_overwrites" in dados
            and "permission_overwrites" not in retorno
        ):
            # Se faltar a lista na resposta, conferir sem repetir o POST/PATCH.
            try:
                atual = await self.http.get_channel(int(retorno["id"]))
            except FALHAS_REDE:
                pass  # A ausência da confirmação vira pendência, mantendo o vínculo.
            else:
                if str(atual.get("id")) == str(retorno["id"]) and "permission_overwrites" in atual:
                    retorno = dict(retorno, permission_overwrites=atual["permission_overwrites"])
        if m.item.tipo == "topico" and m.acao == "editar":
            meta = retorno.get("thread_metadata", {})
            if any(meta.get(k) != m.dados[k] for k in foruns.ESTADO if k in m.campos):
                raise Aviso("O Discord não confirmou o estado do tópico. Confira o arquivamento e a trava.")
        return retorno

    def _confirmar(self, pedido, resultado):
        p, m = self.plano, pedido.m
        if m.acao == "ordenar":
            return self._confirmar_ordem(m.chave, resultado)
        if m.acao == "excluir":
            p.vinculo.separar(p.origem.id, m.chave, m.alvo)
            p.mapa.pop(m.chave)
            p.destino.itens.pop(m.alvo)
            return m.alvo, fotografia(resultado), None
        criar = m.acao == "criar"
        antes = None if criar else fotografia(p.destino.itens[m.alvo])
        alvo = str(resultado["sound_id" if m.item.tipo == "som" else "id"]) if criar else m.alvo
        pedido.acessos_confirmados = _confirmar_campos(p, m, alvo, resultado)
        if criar and m.item.tipo == "topico":
            # O Discord só aceita arquivar/trancar após criar. Gravar o par e o
            # selo do PATCH na mesma transação, antes de iniciar outra requisição.
            meta = resultado.get("thread_metadata", {})
            for campo in foruns.ESTADO:
                p.destino.itens[alvo].dados[campo] = p.outra_base[alvo][campo] = meta.get(campo, False)
            pedido.estado = tuple(k for k in foruns.ESTADO if m.dados[k] != p.outra_base[alvo][k])
            if pedido.estado:
                edicao = Mudanca("editar", m.chave, alvo, m.item, pedido.estado, aviso=foruns.REVISAO_ESTADO)
                self.pendentes[pedido.indice] = edicao
                self.lote.adiar_estado(pedido.indice, p, edicao)
        if pedido.adiar:
            p.destino.itens[alvo].dados["topic"] = None
            p.outra_base[alvo]["topic"] = None
            p.outra_base[alvo]["_parcial_topic"] = True
            assunto = Mudanca("editar", m.chave, alvo, m.item, ("topic",))
            self.pendentes[pedido.indice] = assunto
            self.lote.adiar_assunto(pedido.indice, p, assunto)
        return alvo, antes, fotografia(p.destino.itens[alvo])

    def _falhar(self, indice, motivo_falha):
        etapa = self.lote.itens[indice]
        etapa.estado, etapa.erro = "falha", motivo_falha
        self.pendentes.pop(indice)

    def _conferir_vagas(self):
        # Uma fila salva na versão anterior ou uma mudança de nível durante a
        # pausa podem deixar mais criações aprovadas do que vagas no destino.
        fora = emojis.excedentes(self.plano.destino, self.pendentes.items())
        if fora:
            logger.info("Push %s | expressões sem vaga=%d", self.lote.lote, len(fora))
            for i in fora:
                grupo = emojis.tipo(self.pendentes[i].item)
                self._falhar(i, emojis.SEM_VAGAS[grupo])
            self._propagar_falhas()

    def _propagar_falhas(self):
        # Não esperar uma hora por um som cujo emoji já ficou sem vaga.
        # Uma requisição em andamento ainda pode confirmar um canal sem assunto.
        ativos = {pedido.indice for pedido in self.ativos.values()}
        ausentes = {
            item.chave
            for item in self.lote.itens
            if item.estado == "falha"
            and item.acao == "criar"
            and self.plano.mapa.get(item.chave) not in self.plano.destino.itens
        }
        while ausentes:
            proximas = set()
            for i, m in list(self.pendentes.items()):
                if i not in ativos and self.plano.obrigatorios(m) & ausentes:
                    if self.lote.itens[i].falta_assunto:
                        # O canal já foi confirmado. Só o assunto segue para outro push.
                        self.lote.itens[i].estado = "feito"
                        self.pendentes.pop(i)
                        continue
                    self._falhar(i, "Um item necessário não pôde ser criado.")
                    if m.acao == "criar":
                        proximas.add(m.chave)
            ausentes = proximas
        # O prazo do destino continua salvo no banco, inclusive após o fim do lote.
        grupos = {fila(m) for m in self.pendentes.values()}
        for grupo in self.lote.esperas.keys() - grupos:
            self.lote.esperas.pop(grupo)
            self.reler.discard(grupo)

    def _aguardar_limite(self, m, ate):
        grupo = fila(m)
        espera = ate - time.time()
        self.lote.esperas[grupo] = ate
        if espera >= 29:
            self.reler.add(grupo)
        logger.warning(
            "Push %s | fila=%s item=%s limite retomada=%.3f espera=%.2fs",
            self.lote.lote,
            grupo,
            m.chave,
            ate,
            espera,
        )

    async def _receber(self, tarefa):
        pedido = self.ativos.pop(tarefa)
        if pedido.perguntas:
            await self._receber_onboarding(pedido, tarefa)
            return
        i, m = pedido.indice, pedido.m
        grupo = fila(m)
        registro = None
        try:
            retorno = tarefa.result()
        except (Aviso, *FALHAS_REDE) as erro:
            ate = prazo(erro)
            rejeitado = isinstance(erro, discord.HTTPException) and 400 <= erro.status < 500
            if m.acao == "criar" and (not pedido.enviado or rejeitado or ate):
                self.plano.vinculo.pendentes.pop(m.chave, None)
            if ate:
                self._aguardar_limite(m, ate)
            else:
                # Só uma recusa específica do cargo ou sua ausência confirmada
                # libera as próximas exclusões. Falhas de rede continuam bloqueando.
                if (
                    m.acao == "excluir"
                    and m.item.tipo == "cargo"
                    and (
                        isinstance(erro, CargoProtegido)
                        or isinstance(erro, discord.HTTPException)
                        and (erro.code == 10011 or pedido.enviado and erro.code == 50013)
                    )
                ):
                    self.lote.itens[i].cargo_mantido = True
                self._falhar(i, motivo(erro, m))
                if (emojis.novo(m) or emojis.novo_som(m)) and getattr(erro, "code", None) in emojis.LOTACAO:
                    # A resposta do Discord prevalece sobre a estimativa local.
                    # Não repetir o POST para cada emoji da mesma categoria.
                    tipo = emojis.tipo(m.item)
                    for outro, restante in list(self.pendentes.items()):
                        if (emojis.novo(restante) or emojis.novo_som(restante)) and emojis.tipo(
                            restante.item
                        ) == tipo:
                            self._falhar(outro, motivo(erro))
                logger.warning(
                    "Push %s | fila=%s item=%s falha=%s status=%s codigo=%s tipo_canal=%s campos=%s",
                    self.lote.lote,
                    grupo,
                    m.chave,
                    type(erro).__name__,
                    getattr(erro, "status", None),
                    getattr(erro, "code", None),
                    m.item.canal,
                    ",".join(_campos_invalidos(erro)) or "-",
                )
        else:
            if self.parar.is_set() and not pedido.enviado:
                if m.acao == "criar":
                    self.plano.vinculo.pendentes.pop(m.chave, None)
            else:
                if pedido.cargos is not None:
                    self._atualizar_posicoes_cargos(retorno[0])
                    if pedido.cargos.atual != pedido.cargos.meta:
                        await self._salvar_passo_cargos(pedido, retorno)
                        return
                    self.lote.ordem_cargos = pedido.cargos
                    logger.info(
                        "Push %s | ordem=cargos confirmada cargos=%d passos=%d",
                        self.lote.lote,
                        pedido.cargos.certos,
                        pedido.cargos.passos,
                    )
                chave, antes, depois = self._confirmar(pedido, retorno)
                registro = (self.lote.lote, self.autor, self.destino, m.acao, chave, antes, depois)
                etapa = self.lote.itens[i]
                if not pedido.acessos_confirmados:
                    self._falhar(i, "O Discord não confirmou as permissões. Confira os cargos no destino.")
                    esperar = True
                elif pedido.estado:
                    esperar = True
                elif pedido.adiar:
                    # Só aguardar referências que ainda podem chegar neste lote.
                    # As demais voltam na prévia como uma edição, sem novo POST.
                    disponiveis = self.plano.referencias_disponiveis(self.pendentes.values())
                    esperar = self.plano.requisitos(self.pendentes[i]) <= disponiveis
                else:
                    etapa.falta_assunto = False
                    etapa.falta_estado_topico = False
                    esperar = False
                if not esperar:
                    etapa.estado = "feito"
                    self.pendentes.pop(i)
        if self.lote.falhas:
            self._propagar_falhas()
        await self._salvar(registro)

    def _disponiveis(self):
        p = self.plano
        ocupadas = {fila(pedido.m) for pedido in self.ativos.values()} | set(self.lote.esperas)
        escolhidas = []
        perguntas = tuple(i for i, m in self.pendentes.items() if onboarding.pertence(m))
        if perguntas and not self.ativos and "onboarding" not in ocupadas:
            # Nunca disputar o PUT com uma criação ou remoção de dependência.
            # Uma fila sem relação com a pergunta pode estar aguardando o Discord.
            aguardando = {m.chave for m in self.pendentes.values() if emojis.novo(m)}
            prontas = all(
                aguardando.isdisjoint(self.pendentes[i].emojis_opcionais) for i in perguntas
            ) and all(
                p.mapa.get(k) in p.destino.itens for i in perguntas for k in p.obrigatorios(self.pendentes[i])
            )
            if prontas and all(
                onboarding.pertence(m) or m.acao == "excluir" or fila(m) in self.lote.esperas
                for m in self.pendentes.values()
            ):
                return [Pedido(perguntas[0], self.pendentes[perguntas[0]], perguntas=perguntas)]
        # Um assunto que espera por um emoji não impede organizar os canais.
        antes_da_ordem = {
            fila(m) for m in self.pendentes.values() if m.acao == "criar" or "parent_id" in m.campos
        }
        foruns_em_edicao = {
            m.chave
            for m in self.pendentes.values()
            if m.item.canal == 15
            and m.acao == "editar"
            and {"permission_overwrites", "nsfw", "available_tags"}.intersection(m.campos)
        }
        # Primeiro editar ou mover os canais. Assim a categoria não altera
        # antecipadamente os filhos nem invalida o diff após um 429.
        pais_pendentes = {
            p.destino.itens[m.alvo].dados.get("parent_id")
            for m in self.pendentes.values()
            if p.completo
            and m.item.tipo == "canal"
            and m.acao == "editar"
            and ("parent_id" in m.campos or "permission_overwrites" in m.campos)
        }
        for i, m in sorted(self.pendentes.items(), key=lambda x: _prioridade(x[1])):
            if onboarding.pertence(m):
                continue
            grupo = fila(m)
            if m.acao == "excluir":
                # Última fase, em ordem inversa das dependências. Nunca ultrapassar
                # uma exclusão limitada ou enviar várias remoções simultâneas.
                if (
                    not perguntas
                    and grupo not in ocupadas
                    and not self.ativos
                    and all(x.acao == "excluir" for x in self.pendentes.values())
                ):
                    escolhidas.append(Pedido(i, m))
                break
            if grupo in ocupadas or m.acao == "ordenar" and grupo in antes_da_ordem:
                continue
            if (
                m.item.tipo == "categoria"
                and m.acao == "editar"
                and m.altera_acessos
                and m.alvo in pais_pendentes
            ):
                continue
            if m.item.tipo == "topico" and m.item.dados["parent_id"] in foruns_em_edicao:
                continue
            ids = p.obrigatorios(m)
            if any(p.mapa.get(k) not in p.destino.itens for k in ids):
                continue
            ocupadas.add(grupo)
            escolhidas.append(Pedido(i, m))
        return escolhidas

    async def _iniciar(self, prontos):
        if prontos[0].perguntas:
            pedido = prontos[0]
            tarefa = asyncio.create_task(self._requisitar(pedido))
            self.ativos[tarefa] = pedido
            return
        if prontos[0].m.acao == "excluir" and self.lote.bloqueia_exclusoes:
            for i in list(self.pendentes):
                self._falhar(i, "Exclusão suspensa. Revise as falhas primeiro.")
            await self._salvar()
            return
        excluir = prontos[0].m.acao == "excluir"
        riscos = [
            pedido.m.alvo
            for pedido in prontos
            if pedido.m.pode_retirar_admin
            and (excluir or int(self.plano.destino.itens[pedido.m.alvo].dados["permissions"]) & ADMIN)
        ]
        if excluir or riscos or time.monotonic() >= self.renovar:
            # Na fase de exclusão há um único pedido. Se até a leitura de
            # acesso receber 429, exibir a espera e repetir a autorização depois.
            http = self.http if excluir else self.bot.http
            try:
                _, (guild, membro) = await asyncio.gather(
                    autorizar(self.bot, self.plano.origem.id, self.autor, http=http),
                    autorizar(self.bot, self.plano.destino.id, self.autor, com_membro=True, http=http),
                )
            except (discord.RateLimited, discord.HTTPException) as erro:
                if not excluir or not (ate := prazo(erro)):
                    raise
                self._aguardar_limite(prontos[0].m, ate)
                await self._salvar()
                return
            if riscos and (admins := cargos_administrador(guild, membro)) and admins.issubset(riscos):
                raise Aviso(MANTER_ADMIN)
            self.renovar = time.monotonic() + 30
        if self.parar.is_set():
            return
        criacoes = [pedido.m.chave for pedido in prontos if pedido.m.acao == "criar"]
        if criacoes:
            # Uma queda após o POST e antes da confirmação exige revisão manual.
            self.plano.vinculo.pendentes.update(dict.fromkeys(criacoes, self.lote.lote))
            await self._salvar()
        for pedido in prontos:
            tarefa = asyncio.create_task(self._requisitar(pedido))
            self.ativos[tarefa] = pedido

    async def _aguardar(self, parada):
        limites = self.lote.esperas.values()
        tempo = max(0, min(limites) - time.time()) if limites else None
        prontas, _ = await asyncio.wait(
            [*self.ativos, parada], timeout=tempo, return_when=asyncio.FIRST_COMPLETED
        )
        for tarefa in prontas:
            if tarefa != parada:
                await self._receber(tarefa)

    async def _filas(self, progresso, parada):
        while self.pendentes and not self.parar.is_set():
            liberadas = {k for k, ate in self.lote.esperas.items() if ate <= time.time()}
            if self.reler & liberadas:
                # A nova leitura precisa refletir todas as respostas em andamento.
                if self.ativos:
                    prontas, _ = await asyncio.wait(
                        [*self.ativos, parada], return_when=asyncio.FIRST_COMPLETED
                    )
                    for tarefa in prontas - {parada}:
                        await self._receber(tarefa)
                    continue
                await self._revalidar()
                self.reler.difference_update(liberadas)
            for grupo in liberadas:
                self.lote.esperas.pop(grupo, None)
                logger.info("Push %s | fila=%s retomando", self.lote.lote, grupo)
            if not self.pendentes or self.parar.is_set():
                break
            prontos = self._disponiveis()
            if prontos:
                await self._iniciar(prontos)
            await progresso(self)
            if not self.pendentes or self.parar.is_set():
                break
            if not self.ativos and not self.lote.esperas:
                # Uma criação falhou. Marcar só o que depende dela e reavaliar a ordem.
                bloqueados = [i for i, m in self.pendentes.items() if m.acao not in ("ordenar", "excluir")]
                if not bloqueados:
                    raise Aviso("Não foi possível concluir a fila. Revise o push.")
                for i in bloqueados:
                    self._falhar(i, "Um item necessário não pôde ser criado.")
                await self._salvar()
                continue
            await self._aguardar(parada)

    async def aplicar(self, progresso, selecao=None):
        p = self.plano
        if selecao is None:
            self.pendentes = self.lote.revalidar(p)
            self._conferir_vagas()
        else:
            a, b = await ler_par(self.bot, p.origem.id, p.destino.id, self.autor, p.vinculo)
            if a != p.origem or b != p.destino:
                raise Aviso(DESATUALIZADO)
            self.pendentes = {i: p.mudancas[n] for i, n in enumerate(sorted(selecao))}
            grupos = {fila(m) for m in self.pendentes.values()}
            limites = await asyncio.to_thread(self.banco.limites, p.destino.id)
            self.lote.esperas = {k: ate for k, ate in limites.items() if k in grupos}
            self.reler.update(self.lote.esperas)
        self.renovar = time.monotonic() + 30
        if self.lote.backup_acessos:
            await self._iniciar_com_backup(selecao is not None)
        else:
            await self._salvar()
        self.iniciado = True
        if p.onboarding:
            logger.info(
                "Push %s | fila=onboarding selecionados=%d fora=%d",
                self.lote.lote,
                sum(t.fila == "onboarding" for t in self.lote.itens),
                self.lote.onboarding_fora,
            )
        logger.info(
            "Push %s | %s total=%d concluidos=%d",
            self.lote.lote,
            "retomado" if selecao is None else "iniciado",
            len(self.lote.itens),
            len(self.lote.feitos),
        )
        parada = asyncio.create_task(self.parar.wait())
        try:
            await self._filas(progresso, parada)
        finally:
            parada.cancel()
            await asyncio.gather(parada, return_exceptions=True)
            # As escritas já iniciadas podem ter sido aceitas. Nunca cancelar a
            # conexão para depois repetir o POST às cegas.
            if self.ativos:
                await asyncio.gather(*self.ativos, return_exceptions=True)
                for tarefa in list(self.ativos):
                    await self._receber(tarefa)
        return self.lote
