"""Limpeza local de acessos. O vínculo só determina a autorização e o bloqueio mútuo."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field

import discord

from .aplicacao import FALHAS_REDE, motivo
from .estado import Aviso, Servidor, Vinculo
from .inventario import CANAIS, autorizar, montar
from .limites import Escritas, prazo

logger = logging.getLogger(__name__)
MUDOU = "Os acessos ou a estrutura mudaram. Abra `_cmd perms` de novo."
INCOMPLETO = "Não foi possível conferir todos os canais e cargos deste servidor."
BOT = "A Osaka perderia acesso. Confira as permissões do cargo dela antes de continuar."
ADMIN = discord.Permissions(administrator=True).value
VER = discord.Permissions(view_channel=True).value


def _regras(canal):
    # A sincronização normal separa as regras locais. Aqui até as exceções
    # individuais precisam voltar exatamente ao mesmo canal e membro.
    resultado = []
    for r in canal["permission_overwrites"]:
        tipo = int(r["type"])
        if tipo not in (0, 1):
            raise Aviso(INCOMPLETO)
        resultado.append(
            {
                "id": str(int(r["id"])),
                "type": tipo,
                "allow": str(int(r["allow"])),
                "deny": str(int(r["deny"])),
            }
        )
    return sorted(resultado, key=lambda x: (x["type"], x["id"]))


def _valor(bruto, tipo):
    return str(int(bruto["permissions"])) if tipo == "cargo" else _regras(bruto)


@dataclass
class Leitura:
    vinculo: Vinculo
    origem: Servidor
    autor: int
    dados: dict
    protegidos: dict
    recuperacao: str | None
    backups: list = field(default_factory=list)


def _proteger(s, membro_bot, membro, dono):
    bot = set(map(str, membro_bot["roles"]))
    papeis = set(map(str, membro["roles"]))
    protegidos = {}
    administradores = []
    poderes = 0
    compartilhados = {}
    for k, item in s.itens.items():
        if item.tipo != "cargo" or k == s.id:
            continue
        valor = int(item.dados["permissions"])
        if item.gerido:
            protegidos[k] = "Osaka" if k in bot else "Integração"
        elif (item.posicao, -int(k)) >= s.hierarquia:
            protegidos[k] = "Topo da Osaka" if k in bot else "Hierarquia"
        if k in bot:
            if k in protegidos:
                poderes |= valor
            else:
                compartilhados[k] = valor
        if k in papeis and valor & ADMIN:
            administradores.append(k)
    # Se a Osaka já tem administrador no próprio cargo, os cargos comuns
    # que ela também recebeu podem ser limpos como os demais.
    if not poderes & ADMIN:
        for k, valor in compartilhados.items():
            poderes |= valor
            protegidos[k] = "Usado pela Osaka"
    flags = discord.Permissions(poderes)
    if not (
        flags.administrator
        or (flags.manage_roles and flags.manage_channels and flags.view_channel and flags.send_messages)
    ):
        raise Aviso(BOT)
    recuperacao = None
    if not dono:
        if not administradores:
            raise Aviso("Você perderia o acesso de administrador. Peça ao dono para fazer a limpeza.")
        # Preserva um acesso existente, nunca concede um cargo novo.
        recuperacao = max(administradores, key=lambda k: (k in protegidos, s.itens[k].posicao, -int(k)))
        protegidos.setdefault(recuperacao, "Recuperação")
    return protegidos, recuperacao, poderes


async def ler(bot, vinculo, servidor, autor):
    (guild, membro), _ = await asyncio.gather(
        autorizar(bot, servidor, autor, com_membro=True),
        autorizar(bot, vinculo.outro(servidor), autor),
    )
    gid = int(servidor)
    cargos, canais, osaka = await asyncio.gather(
        bot.http.get_roles(gid),
        bot.http.get_all_guild_channels(gid),
        bot.http.get_member(gid, bot.user.id),
    )
    ids = {str(r["id"]) for r in cargos}
    if (
        servidor not in ids
        or str(guild["id"]) != servidor
        or {str(r["id"]): r["permissions"] for r in cargos}
        != {str(r["id"]): r["permissions"] for r in guild["roles"]}
    ):
        raise Aviso(INCOMPLETO)
    vistos = {str(ch["id"]) for ch in canais}
    cache = bot.get_guild(gid)
    if any(str(ch.id) not in vistos for ch in getattr(cache, "channels", ())):
        raise Aviso(INCOMPLETO)
    if any(
        ch.get("type") not in CANAIS or not ch.get("name") or str(ch.get("guild_id", gid)) != servidor
        for ch in canais
    ):
        raise Aviso(INCOMPLETO)
    s = montar(dict(guild, roles=cargos), canais, [], [], osaka)
    protegidos, recuperacao, poderes = _proteger(s, osaka, membro, str(guild["owner_id"]) == str(autor))
    dados = {}
    for r in cargos:
        k = str(r["id"])
        dados[k] = {"tipo": "cargo", "valor": _valor(r, "cargo")}
    for ch in canais:
        k = str(ch["id"])
        # O Discord pode omitir a lista vazia. Em canais não visíveis, a
        # ausência de nome já interrompeu a coleta acima.
        regras = _regras(dict(ch, permission_overwrites=ch.get("permission_overwrites", [])))
        if any(r["type"] == 0 and r["id"] not in ids for r in regras):
            raise Aviso(INCOMPLETO)
        dados[k] = {
            "tipo": "categoria" if ch["type"] == 4 else "canal",
            "pai": str(ch["parent_id"]) if ch.get("parent_id") else None,
            "canal": ch["type"],
            "valor": regras,
        }
    if not poderes & ADMIN:
        # Evita deixar um backup que o bot não tem como reaplicar.
        s.permissoes = poderes
    return Leitura(vinculo, s, autor, dados, protegidos, recuperacao)


@dataclass
class Previa:
    leitura: Leitura
    metas: dict
    ordem: list[str]
    backup: str | None
    ausentes: int
    motivo: str = ""

    @property
    def contagem(self):
        return Counter(self.leitura.dados[k]["tipo"] for k in self.ordem)


def planejar(leitura, backup=None, salvos=None):
    s = leitura.origem
    dados = leitura.dados
    if backup and not salvos:
        raise Aviso("Backup vazio ou indisponível.")
    salvos = salvos or {}
    metas = {}
    bloqueio = ""
    for k, item in dados.items():
        valor = item["valor"]
        restaurar = salvos.get(k)
        if k in leitura.protegidos or (backup and not restaurar):
            metas[k] = valor
        elif backup:
            if (restaurar["tipo"], restaurar.get("canal")) != (item["tipo"], item.get("canal")):
                raise Aviso("O tipo de um canal mudou desde o backup. Confira a estrutura.")
            metas[k] = restaurar["valor"]
        else:
            metas[k] = "0" if item["tipo"] == "cargo" else []
    categorias = {k for k, d in dados.items() if d["tipo"] == "categoria" and d["valor"] != metas[k]}
    cargos = []
    canais = []
    for k, d in dados.items():
        atual, meta = d["valor"], metas[k]
        # Um filho sincronizado pode mudar junto com a categoria, mesmo
        # quando a própria lista de permissões dele deveria ficar intacta.
        pai = d.get("pai")
        afetado = pai in categorias and atual == dados[pai]["valor"]
        if meta == atual and not afetado:
            continue
        if d["tipo"] == "cargo":
            cargos.append(k)
            bits = int(atual) | int(meta)
        else:
            if d["tipo"] == "canal":
                canais.append(k)
            bits = 0
            for r in atual + meta:
                if r["type"] == 0 and r["id"] not in dados:
                    bloqueio = (
                        "O backup usa um cargo que já não existe. Confira os canais antes de restaurar."
                    )
                bits |= int(r["allow"]) | int(r["deny"])
        if not s.permissoes & ADMIN and bits & ~s.permissoes:
            bloqueio = (
                "A Osaka não possui todas as permissões necessárias para salvar e restaurar estes acessos."
            )
    if not backup:
        for k, causa in leitura.protegidos.items():
            valor = int(metas[k])
            if (
                causa != "Osaka"
                and valor & VER
                and not valor & ADMIN
                and any(
                    int(r["deny"]) & VER for d in dados.values() if d["tipo"] != "cargo" for r in d["valor"]
                )
            ):
                bloqueio = f"O cargo protegido {s.itens[k].nome[:50]} ainda pode liberar canais privados. Revise o acesso."
                break
    cargos.sort(key=lambda k: (k != s.id, int(k)))
    estrutura = sorted(categorias) + sorted(canais)
    # Ao restaurar, repor as restrições antes de reabrir os acessos gerais.
    ordem = estrutura + list(reversed(cargos)) if backup else cargos + estrutura
    return Previa(leitura, metas, ordem, backup, len(salvos.keys() - dados.keys()), bloqueio)


@dataclass
class Trabalho:
    servidor: str
    autor: int
    acao: str
    ordem: list[str]
    metas: dict
    protegidos: dict
    backup: str | None
    canal: int = 0
    mensagem: int = 0
    lote: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    inicio: float = field(default_factory=time.time)
    passo: int = 0
    em_voo: bool = False
    esperas: dict = field(default_factory=dict)
    aviso: str = ""
    cancelado: bool = False
    suspenso: bool = False

    @classmethod
    def criar(cls, previa, msg):
        leitura = previa.leitura
        return cls(
            leitura.origem.id,
            leitura.autor,
            "restaurar" if previa.backup else "zerar",
            previa.ordem,
            previa.metas,
            leitura.protegidos,
            previa.backup,
            msg.channel.id if msg else 0,
            msg.id if msg else 0,
        )

    def serializar(self):
        return json.dumps({"perms": asdict(self)}, separators=(",", ":"))

    @classmethod
    def ler(cls, dados, cancelado):
        t = cls(**json.loads(dados)["perms"])
        t.cancelado = bool(cancelado)
        t.suspenso = False
        return t


class Operacao:
    def __init__(self, servico, vinculo, trabalho, antes, publicar):
        self.servico = servico
        self.vinculo = vinculo
        self.t = trabalho
        self.antes = antes
        self.bot = servico.bot
        self.banco = servico.banco
        self.http = Escritas(self.bot.http)
        self.publicar = publicar
        self.parar = asyncio.Event()
        self.renovar = 0
        self.feitos = set(trabalho.ordem[: trabalho.passo])

    def suspender(self):
        self.t.suspenso = True
        self.parar.set()

    async def cancelar(self):
        self.t.cancelado = True
        self.parar.set()
        await asyncio.to_thread(self.banco.cancelar, self.vinculo.codigo, self.t.lote)

    async def salvar(self, *, inicio=False):
        await asyncio.to_thread(
            self.banco.salvar, self.vinculo, execucao=self.t, backup=self.antes if inicio else None
        )

    def validar_item(self, k, valor):
        # Em caso de queda entre PATCH e commit, aceite só o valor anterior
        # ou o alvo aprovado. Nunca sobrescreva uma terceira versão.
        t = self.t
        if k in self.feitos:
            if valor != t.metas[k]:
                raise Aviso(MUDOU)
            return
        if t.em_voo and k == t.ordem[t.passo] and valor == t.metas[k]:
            return
        antes = self.antes[k]
        if valor == antes["valor"]:
            return
        pai = antes.get("pai")
        if (
            pai
            and (pai in self.feitos or (t.em_voo and pai == t.ordem[t.passo]))
            and antes["valor"] == self.antes[pai]["valor"]
            and valor == t.metas[pai]
        ):
            return
        raise Aviso(MUDOU)

    async def conferir(self):
        t = self.t
        l = await ler(self.bot, self.vinculo, t.servidor, t.autor)
        if l.protegidos != t.protegidos or l.dados.keys() != self.antes.keys():
            raise Aviso(MUDOU)
        for k, d in l.dados.items():
            if dict(d, valor=None) != dict(self.antes[k], valor=None):
                raise Aviso(MUDOU)
            self.validar_item(k, d["valor"])
        self.renovar = time.monotonic() + 25

    async def consultar(self, k):
        d = self.antes[k]
        if d["tipo"] == "cargo":
            bruto = await self.bot.http.get_role(int(self.t.servidor), int(k))
            if bruto.get("managed"):
                raise Aviso(MUDOU)
        else:
            bruto = await self.bot.http.get_channel(int(k))
            if (
                str(bruto.get("guild_id", self.t.servidor)) != self.t.servidor
                or bruto.get("type") != d["canal"]
                or not bruto.get("name")
                or (str(bruto["parent_id"]) if bruto.get("parent_id") else None) != d["pai"]
            ):
                raise Aviso(MUDOU)
            bruto.setdefault("permission_overwrites", [])
        if str(bruto["id"]) != k:
            raise Aviso(MUDOU)
        return _valor(bruto, d["tipo"])

    async def executar_item(self, k):
        t = self.t
        tipo = self.antes[k]["tipo"]
        valor = await self.consultar(k)
        self.validar_item(k, valor)
        if valor != t.metas[k]:
            if self.parar.is_set():
                return
            t.em_voo = True
            await self.salvar()
            if self.parar.is_set():
                return
            motivo_log = f"Osaka • {t.acao} permissões • {t.lote} • admin {t.autor}"
            try:
                if tipo == "cargo":
                    resp = await self.http.edit_role(
                        int(t.servidor), int(k), permissions=t.metas[k], reason=motivo_log
                    )
                else:
                    resp = await self.http.edit_channel(
                        int(k), permission_overwrites=t.metas[k], reason=motivo_log
                    )
            except FALHAS_REDE as erro:
                if prazo(erro) or isinstance(erro, discord.HTTPException) and erro.status < 500:
                    raise
                if await self.consultar(k) != t.metas[k]:
                    raise Aviso(
                        "O Discord não confirmou a alteração. Confira o backup e os acessos."
                    ) from None
            else:
                campo = "permissions" if tipo == "cargo" else "permission_overwrites"
                if not resp or campo not in resp:
                    confirmado = await self.consultar(k) == t.metas[k]
                else:
                    confirmado = str(resp.get("id")) == k and _valor(resp, tipo) == t.metas[k]
                if not confirmado:
                    raise Aviso("O Discord devolveu permissões diferentes. A operação foi interrompida.")
        self.feitos.add(k)
        t.passo += 1
        t.em_voo = False
        await self.salvar()

    async def rodar(self):
        t = self.t
        while not self.parar.is_set() and not t.cancelado:
            if t.esperas:
                await self.publicar(self)
                atraso = max(t.esperas.values()) - time.time()
                if atraso > 0:
                    try:
                        await asyncio.wait_for(self.parar.wait(), atraso)
                        return
                    except asyncio.TimeoutError:
                        pass
                t.esperas.clear()
                self.renovar = 0
            try:
                if t.passo == len(t.ordem):
                    await self.conferir()
                    return
                k = t.ordem[t.passo]
                if t.passo and self.antes[t.ordem[t.passo - 1]]["tipo"] != self.antes[k]["tipo"]:
                    self.renovar = 0
                if time.monotonic() >= self.renovar:
                    await self.conferir()
                if self.parar.is_set():
                    return
                await self.executar_item(k)
                await self.publicar(self)
            except FALHAS_REDE as erro:
                espera = prazo(erro)
                if not espera:
                    raise
                t.esperas["perms"] = espera
                logger.info("Permissões %s | Discord limitou, retomada=%.2f", t.lote, espera)
                await self.salvar()


class Gestor:
    def __init__(self, servico):
        self.servico = servico
        self.banco = servico.banco
        self.ativos = {}

    async def abrir(self, servidor, autor):
        vinculo = await asyncio.to_thread(self.banco.carregar, servidor)
        if not vinculo:
            raise Aviso("Vincule os dois servidores com `_cmd link` antes de usar este painel.")
        leitura = await ler(self.servico.bot, vinculo, servidor, autor)
        leitura.backups = await asyncio.to_thread(self.banco.backups, vinculo.codigo, servidor)
        return leitura

    async def previa(self, leitura, backup=None):
        salvos = None
        if backup:
            salvos = await asyncio.to_thread(
                self.banco.backup, leitura.vinculo.codigo, leitura.origem.id, backup
            )
        return planejar(leitura, backup, salvos)

    async def aplicar(self, previa, autor, mensagem=None, progresso=None):
        l = previa.leitura
        if l.autor != autor or self.servico.fechando:
            raise Aviso("Abra o painel de novo com `_cmd perms`.")
        async with self.servico._reservar(l):
            fresca = await ler(self.servico.bot, l.vinculo, l.origem.id, autor)
            if fresca.dados != l.dados or fresca.protegidos != l.protegidos or fresca.origem != l.origem:
                raise Aviso(MUDOU)
            plano = await self.previa(fresca, previa.backup)
            if plano.ordem != previa.ordem or plano.metas != previa.metas:
                raise Aviso(MUDOU)
            if plano.motivo or not plano.ordem:
                raise Aviso(plano.motivo or "As permissões já estão em dia.")
            t = Trabalho.criar(plano, mensagem)
            limites = await asyncio.to_thread(self.banco.limites, t.servidor)
            if "perms" in limites:
                t.esperas["perms"] = limites["perms"]
            return await self._rodar(l.vinculo, t, fresca.dados, mensagem, progresso, inicio=True)

    async def retomar(self, codigo, dados, cancelado):
        t = Trabalho.ler(dados, cancelado)
        vinculo = await asyncio.to_thread(self.banco.carregar, t.servidor)
        if not vinculo or vinculo.codigo != codigo:
            raise Aviso(MUDOU)
        try:
            antes = await asyncio.to_thread(self.banco.backup, codigo, t.servidor, t.lote)
        except Aviso:
            await asyncio.to_thread(self.banco.encerrar, codigo, t.lote)
            logger.error("Permissões %s | retomada bloqueada por backup indisponível", t.lote)
            raise
        msg = None
        if t.mensagem:
            canal = self.servico.bot.get_partial_messageable(t.canal, guild_id=int(t.servidor))
            msg = canal.get_partial_message(t.mensagem)
        return await self._rodar(vinculo, t, antes, msg)

    async def _rodar(self, vinculo, t, antes, mensagem, progresso=None, *, inicio=False):
        from .painel_perms import Monitor

        monitor = Monitor(mensagem)
        op = Operacao(self.servico, vinculo, t, antes, progresso or monitor.atualizar)
        if self.servico.fechando:
            op.suspender()
            return t
        self.ativos[vinculo.codigo] = op
        try:
            if inicio:
                # Backup e intenção na mesma transação, antes do primeiro PATCH.
                await op.salvar(inicio=True)
                try:
                    salvo = await asyncio.to_thread(self.banco.backup, vinculo.codigo, t.servidor, t.lote)
                    if salvo != antes:
                        raise Aviso("Não foi possível verificar o backup. A operação foi interrompida.")
                except Exception:
                    await asyncio.to_thread(self.banco.encerrar, vinculo.codigo, t.lote)
                    raise
            try:
                await monitor.atualizar(op)
                await op.rodar()
            except (Aviso, *FALHAS_REDE) as erro:
                t.aviso = motivo(erro)
                logger.warning("Permissões %s | etapa=%s erro=%s", t.lote, t.passo, type(erro).__name__)
            except Exception:
                logger.exception("Permissões %s | falha após %s itens", t.lote, t.passo)
                t.aviso = "Operação interrompida. Confira o backup em `_cmd perms`."
            if not t.suspenso or t.cancelado:
                await asyncio.to_thread(self.banco.encerrar, vinculo.codigo, t.lote)
            await monitor.atualizar(op, final=True)
            return t
        finally:
            self.ativos.pop(vinculo.codigo, None)
