from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace

import discord

from . import emojis, foruns, onboarding
from .estado import Item, Servidor, Vinculo
from .inventario import MANTER_ADMIN, MANTER_BOT

REFERENCIA = re.compile(r"<(?:#|@&|a?:[A-Za-z0-9_]+:)([0-9]{15,20})>")
ORDEM = {"cargo": 0, "categoria": 1, "emoji": 2, "canal": 3, "topico": 4, "som": 5, "servidor": 6}
ACESSOS = {"permissions", "permission_overwrites"}
ADMIN = discord.Permissions(administrator=True).value


def fotografia(item: Item) -> dict:
    return {
        **item.dados,
        "_tipo": item.tipo,
        "_posicao": item.posicao,
        "_canal": item.canal,
        "_animado": item.animado,
    }


def assinatura(item: Item):
    return item.tipo, item.canal, item.animado


def _bots(servidor):
    por_bot = defaultdict(list)
    for chave, item in servidor.itens.items():
        if item.tipo == "cargo" and item.bot_id and chave != servidor.id:
            por_bot[item.bot_id].append(chave)
    return {
        bot: ids[0] for bot, ids in por_bot.items() if len(ids) == 1 and ids[0] not in servidor.cargos_bot
    }


def pares_bots(origem, destino):
    # Pares transitórios exclusivos da ordenação. Um bot que sair de um
    # servidor nunca deve gerar uma exclusão, criação ou cópia de permissões.
    direita = _bots(destino)
    return {k: direita[bot] for bot, k in _bots(origem).items() if bot in direita}


def exclusivos_do_destino(origem, destino, mapa):
    """Cargos sem correspondente, da base ao topo. Não cria vínculos por nome."""
    vinculados = {v for k, v in mapa.items() if k not in origem.ausencias}
    # Um bot com identificação ambígua em qualquer lado fica fora da movimentação.
    presentes = {i.bot_id for i in origem.itens.values() if i.bot_id}
    locais = {k for bot, k in _bots(destino).items() if bot not in presentes}
    moveis, protegidos = [], []
    for k, item in destino.itens.items():
        if item.tipo != "cargo" or k == destino.id or k in vinculados:
            continue
        if item.gerido and k not in locais:
            continue
        # A hierarquia é a do membro da Osaka no destino, inclusive nos empates.
        if (item.posicao, -int(k)) < destino.hierarquia:
            moveis.append(k)
        else:
            protegidos.append(k)
    return ordenados(destino, moveis), protegidos


def _estilo_disponivel(item: Item, destino: Servidor) -> Item:
    """Adapta a taxa de voz e a aparência dos cargos sem tocar na origem."""
    if item.canal in (2, 13):
        teto = 64000 if item.canal == 13 else destino.limite_bitrate
        taxa = min(teto, max(8000, item.dados["bitrate"]))
        if taxa != item.dados["bitrate"]:
            return replace(item, dados=dict(item.dados, bitrate=taxa))
    if item.tipo != "cargo":
        return item
    dados = dict(item.dados)
    if "ROLE_ICONS" not in destino.recursos and (dados.get("icon") or dados.get("unicode_emoji")):
        dados.update(icon=None, unicode_emoji=None)
    cores = dados.get("colors")
    if cores and "ENHANCED_ROLE_COLORS" not in destino.recursos:
        dados["colors"] = dict(cores, secondary_color=None, tertiary_color=None)
    return replace(item, dados=dados) if dados != item.dados else item


def _indice(servidor: Servidor, pais=None):
    indice = defaultdict(list)
    for chave, item in servidor.itens.items():
        if item.gerido or chave in (servidor.id, "perfil"):
            continue
        if item.tipo == "topico":
            pai = item.dados["parent_id"]
            if pais and pai in pais and pai not in servidor.foruns_incompletos:
                indice[assinatura(item), item.nome.casefold(), pais[pai]].append(chave)
            continue
        if pais is not None:
            continue
        categoria = servidor.itens.get(item.dados.get("parent_id"))
        nome_pai = categoria.nome.casefold() if categoria else ""
        indice[assinatura(item), item.nome.casefold(), nome_pai].append(chave)
    return indice


def vincular(a: Servidor, b: Servidor) -> Vinculo:
    pares = {"perfil": "perfil", a.id: b.id}
    # Dois fóruns podem ter tópicos com o mesmo título. Vincular primeiro os pais.
    for topicos in (False, True):
        esquerda = _indice(a, pares if topicos else None)
        direita = _indice(b, {k: k for k in pares.values()} if topicos else None)
        for criterio, ids in esquerda.items():
            candidatos = direita.get(criterio, [])
            if len(ids) == len(candidatos) == 1:
                pares[ids[0]] = candidatos[0]
    bases = {s.id: {k: fotografia(item) for k, item in s.itens.items()} for s in (a, b)}
    vinculo = Vinculo(a.id, b.id, pares, bases)
    onboarding.inicializar(vinculo, a, b)
    return vinculo


def referencias(dados: dict) -> set[str]:
    ids = set(dados.get("roles", []))
    ids.update(regra["id"] for regra in dados.get("permission_overwrites", []))
    for campo in ("parent_id", "emoji_id"):
        if dados.get(campo):
            ids.add(dados[campo])
    return ids


def traduzir(dados: dict, mapa: dict[str, str]) -> dict:
    """Converte referências para IDs locais. IDs ainda sem par continuam distinguíveis na prévia."""
    resultado = dict(dados)
    for campo in ("parent_id", "emoji_id"):
        if dados.get(campo):
            resultado[campo] = mapa.get(dados[campo], dados[campo])
    if "permission_overwrites" in dados:
        regras = [
            dict(regra, id=mapa.get(regra["id"], regra["id"])) for regra in dados["permission_overwrites"]
        ]
        resultado["permission_overwrites"] = sorted(regras, key=lambda regra: regra["id"])
    if "roles" in dados:
        resultado["roles"] = sorted(mapa.get(chave, chave) for chave in dados["roles"])
    if dados.get("topic"):

        def substituir(match):
            chave = match[1]
            return match[0].replace(chave, mapa.get(chave, chave))

        resultado["topic"] = REFERENCIA.sub(substituir, dados["topic"])
    return resultado


@dataclass
class Mudanca:
    acao: str
    chave: str
    alvo: str | None
    item: Item
    campos: tuple[str, ...] = ()
    aviso: str = ""
    bloqueio: str = ""
    remocoes: tuple[str, ...] = ()
    emojis_opcionais: frozenset[str] = frozenset()

    @property
    def grupo(self):
        if self.bloqueio:
            return "pendente"
        if self.acao == "excluir":
            return "excluir"
        if self.aviso:
            return "revisar"
        return self.acao

    @property
    def aplicavel(self):
        return self.acao != "local" and not self.bloqueio

    @property
    def automatica(self):
        return self.aplicavel and not self.aviso and not self.remocoes and self.acao != "excluir"

    @property
    def altera_acessos(self):
        return self.item.tipo in ("cargo", "canal", "categoria") and (
            self.acao in ("criar", "excluir") or bool(ACESSOS.intersection(self.campos))
        )

    @property
    def pode_retirar_admin(self):
        return self.item.tipo == "cargo" and (
            self.acao == "excluir"
            or self.acao == "editar"
            and "permissions" in self.campos
            and not int(self.dados["permissions"]) & ADMIN
        )

    @property
    def identidade(self):
        return self.acao, self.chave, self.alvo, self.campos, self.aviso

    @property
    def dados(self):
        return {k: self.item.dados[k] for k in self.campos}


def _impedimento(m: Mudanca, destino: Servidor) -> str:
    item = m.item
    permissoes = discord.Permissions(destino.permissoes)
    if m.acao == "excluir" and m.alvo in destino.protegidos:
        return "Canal reservado nas configurações do servidor."
    if item.gerido:
        return "Este item pertence a uma integração."
    if item.tipo == "cargo":
        if m.acao == "excluir" and (m.alvo == destino.id or m.alvo in destino.cargos_bot):
            return MANTER_BOT
        if not permissoes.manage_roles:
            return "O bot precisa da permissão Gerenciar cargos."
        if m.acao != "criar" and m.alvo and m.alvo != destino.id:
            atual = destino.itens[m.alvo]
            if (atual.posicao, -int(m.alvo)) >= destino.hierarquia:
                return "Coloque este cargo abaixo do cargo do bot."
        if not permissoes.administrator and int(m.dados.get("permissions", 0)) & ~destino.permissoes:
            return "O cargo concede permissões que o bot não tem."
        if (m.dados.get("icon") or m.dados.get("unicode_emoji")) and "ROLE_ICONS" not in destino.recursos:
            return "O servidor de destino não aceita ícones nos cargos."
    if item.tipo in ("categoria", "canal"):
        if m.acao == "criar" and item.canal in (13, 15) and "COMMUNITY" not in destino.recursos:
            return foruns.COMUNIDADE
        if m.acao == "criar" and item.canal == 5 and not destino.recursos.intersection({"COMMUNITY", "NEWS"}):
            return "Ative Comunidade no destino para criar canais de anúncios."
        if "available_tags" in m.campos and len(m.dados["available_tags"]) > 20:
            return "O fórum de destino não tem espaço para todas as etiquetas."
        if not permissoes.manage_channels:
            return "O bot precisa da permissão Gerenciar canais."
        if (
            "permission_overwrites" in m.campos
            and not permissoes.manage_roles
            and (m.acao != "criar" or m.dados["permission_overwrites"])
        ):
            return "Para copiar os acessos, o bot precisa de Gerenciar cargos."
        if m.acao == "criar" and any(int(regra["deny"]) for regra in item.locais):
            return "Há restrições individuais ou de integrações. Revise os acessos na origem."
    if item.tipo == "topico":
        if m.acao == "criar" and not permissoes.send_messages:
            return "O bot precisa de Enviar mensagens no fórum de destino."
        if (
            m.acao == "editar" or any(item.dados[c] for c in foruns.ESTADO)
        ) and not permissoes.manage_threads:
            return "O bot precisa de Gerenciar tópicos no destino."
        if (
            m.acao == "editar"
            and destino.itens[m.alvo].dados["archived"]
            and m.dados.get("archived") is not False
        ):
            return "Reabra o tópico de destino antes de editar."
    if item.tipo in ("som", "emoji"):
        if m.acao == "criar" and not permissoes.create_expressions:
            return "O bot precisa da permissão Criar expressões."
        if m.acao != "criar" and not permissoes.manage_expressions:
            return "O bot precisa da permissão Gerenciar expressões."
    if item.tipo == "servidor" and not permissoes.manage_guild:
        return "O bot precisa da permissão Gerenciar servidor."
    return ""


def grupo_ordem(item: Item, mapa: dict | None = None):
    pai = item.dados.get("parent_id")
    if mapa:
        pai = mapa.get(pai, pai)
    return item.tipo, pai, item.canal in (2, 13)


def ordenados(servidor, ids, base=None):
    def posicao(chave):
        item = servidor.itens[chave]
        pos = base.get(chave, {}).get("_posicao", item.posicao) if base else item.posicao
        return pos, -int(chave) if item.tipo == "cargo" else int(chave)

    return sorted(ids, key=posicao)


@dataclass
class Plano:
    vinculo: Vinculo
    origem: Servidor
    destino: Servidor
    so_estrutura: bool = False
    completo: bool = False
    mudancas: list[Mudanca] = field(default_factory=list, init=False)
    espera_emojis: float = field(default=0, init=False)

    def __post_init__(self):
        self.mapa = self.vinculo.mapa(self.origem.id)
        self.bots = pares_bots(self.origem, self.destino)
        self.cargos_exclusivos, self.exclusivos_protegidos = exclusivos_do_destino(
            self.origem, self.destino, self.mapa
        )
        self.ocupados = set(self.mapa.values())
        self.livres = defaultdict(list)
        self.nomes_livres = set()
        for chave, item in self.destino.itens.items():
            if chave not in self.ocupados and not item.gerido:
                self.livres[assinatura(item)].append(chave)
                self.nomes_livres.add((assinatura(item), item.nome.casefold()))
        self.base = self.vinculo.bases[self.origem.id]
        self.outra_base = self.vinculo.bases[self.destino.id]
        # Entre zerar a cópia e reconstruí-la, não sugerir que se apague
        # também o acesso de todos os membros do outro servidor.
        self.acessos_vazios = not any(
            not item.gerido
            and (
                item.tipo == "cargo"
                and int(item.dados["permissions"])
                and not int(item.dados["permissions"]) & ADMIN
                or item.dados.get("permission_overwrites")
            )
            for item in self.origem.itens.values()
        )
        self._comparar()
        self.acessos = {i for i, m in enumerate(self.mudancas) if m.altera_acessos and m.acao != "excluir"}
        self.criacoes = {m.chave: i for i, m in enumerate(self.mudancas) if m.acao == "criar"}
        self.estrutura = {
            i for i in self.criacoes.values() if self.mudancas[i].item.tipo in ("canal", "categoria")
        }
        self.topicos = {i for i, m in enumerate(self.mudancas) if m.item.tipo == "topico"}
        self.onboarding = {i for i, m in enumerate(self.mudancas) if onboarding.pertence(m)}
        self.ordem_cargos = next(
            (i for i, m in enumerate(self.mudancas) if m.acao == "ordenar" and m.chave == "cargo"), None
        )

    def adaptacoes(self, m):
        if m.acao not in ("criar", "editar") or onboarding.pertence(m):
            return set()
        bruto = self.origem.itens[m.chave].dados
        return {
            k
            for k in m.campos
            if k in ("icon", "unicode_emoji", "colors", "bitrate", "permissions", "permission_overwrites")
            and bruto[k] != m.item.dados[k]
        }

    def candidatos(self, item: Item):
        if item.tipo == "pergunta":
            return list(onboarding.perguntas_livres(self))
        candidatos = self.livres.get(assinatura(item), [])
        if item.tipo == "topico":
            pai = self.mapa.get(item.dados["parent_id"])
            return [k for k in candidatos if self.destino.itens[k].dados["parent_id"] == pai]
        return candidatos

    def _adicionar(self, m):
        if m.aplicavel and m.item.tipo == "topico":
            origem = m.item.dados["parent_id"]
            pai = self.mapa.get(origem)
            if pai in self.destino.foruns_incompletos or (
                pai and pai not in self.destino.itens and pai not in self.destino.ausencias
            ):
                m.bloqueio = foruns.LEITURA
            elif pai not in self.destino.itens and "COMMUNITY" not in self.destino.recursos:
                m.bloqueio = foruns.COMUNIDADE
            elif m.acao == "editar" and self.destino.itens[m.alvo].dados["parent_id"] != pai:
                m.bloqueio = "O tópico pertence a outro fórum. Confira o vínculo."
            elif pai in self.destino.itens and not m.aviso:
                forum = self.origem.itens[origem]
                outro = self.destino.itens[pai]
                acesso = traduzir(forum.dados, self.mapa)["permission_overwrites"]
                if (
                    forum.locais != outro.locais
                    or acesso != outro.dados["permission_overwrites"]
                    or forum.dados["nsfw"] != outro.dados["nsfw"]
                ):
                    m.aviso = "Os fóruns têm acessos diferentes. Confira quem verá o tópico."
        if m.aplicavel:
            m.bloqueio = _impedimento(m, self.destino)
        if m.aplicavel and any(
            k not in self.origem.itens or self.origem.itens[k].gerido for k in referencias(m.dados)
        ):
            m.bloqueio = "Um item necessário está ausente ou pertence a uma integração."
        self.mudancas.append(m)

    def _comparar(self):
        for chave, item in self.origem.itens.items():
            if item.gerido:
                continue
            if self.so_estrutura and item.tipo not in ("cargo", "canal", "categoria"):
                continue
            item = _estilo_disponivel(item, self.destino)
            if self.completo and item.individuais:
                # A origem só fornece cargos. Uma negação de membro não pode
                # vetar a criação nem retirar o acesso do canal da seleção.
                item = replace(item, locais=item.cargos_locais)
            alvo = self.mapa.get(chave)
            outro = self.destino.itens.get(alvo)
            if outro is None:
                self._novo(chave, item, alvo)
            elif assinatura(outro) != assinatura(item) or outro.gerido:
                self._adicionar(
                    Mudanca("editar", chave, alvo, item, bloqueio="O tipo do item ou a integração mudou.")
                )
            else:
                self._edicoes(chave, item, alvo, outro)

        for chave, alvo in self.mapa.items():
            if chave in self.origem.itens or alvo not in self.destino.itens:
                continue
            item = self.destino.itens[alvo]
            if item.tipo == "cargo" and item.gerido:
                # Um vínculo antigo pode apontar para um cargo agora protegido.
                continue
            # Excluir um cargo também altera os acessos dos membros e canais.
            if self.so_estrutura and item.tipo not in ("canal", "categoria"):
                continue
            if item.tipo == "topico":
                self._adicionar(
                    Mudanca(
                        "local", chave, alvo, item, bloqueio="Tópico ausente na origem. A cópia será mantida."
                    )
                )
                continue
            m = Mudanca("excluir", chave, alvo, item)
            if chave not in self.origem.ausencias:
                m.bloqueio = "Sem acesso à origem, o bot não pode confirmar a exclusão."
            elif any(self.outra_base[alvo].get(k) != v for k, v in item.dados.items()):
                m.aviso = "O destino também foi editado."
            self._adicionar(m)

        for alvo, item in self.destino.itens.items():
            if self.so_estrutura and item.tipo not in ("cargo", "canal", "categoria"):
                continue
            if alvo not in self.ocupados and not item.gerido:
                self._adicionar(Mudanca("local", alvo, alvo, item))

        self._preservar_administrador()
        self._ordem("cargo")
        self._ordem("canal")
        if not self.so_estrutura:
            self.mudancas.extend(onboarding.comparar(self, Mudanca))
        # Priorizar emojis usados nas perguntas, nos sons e nos assuntos. A ordem
        # original desempata e continua valendo para os demais itens.
        usos = Counter(
            chave
            for m in self.mudancas
            if m.automatica and m.item.tipo in ("canal", "som", "pergunta")
            for chave in self.requisitos(m)
        )
        grupos = ("criar", "editar", "ordenar", "excluir", "revisar", "pendente", "local")
        self.mudancas.sort(key=lambda m: (grupos.index(m.grupo), -usos[m.chave] if emojis.novo(m) else 0))

    def _preservar_administrador(self):
        admins = self.destino.admin_autor
        if not admins:
            return
        riscos = {
            m.alvo: m for m in self.mudancas if m.aplicavel and m.pode_retirar_admin and m.alvo in admins
        }
        if admins <= riscos.keys():
            # Mesmo marcando todas as páginas, um dos acessos atuais precisa ficar.
            manter = ordenados(self.destino, admins)[-1]
            riscos[manter].bloqueio = MANTER_ADMIN

    def mapa_ordem(self, tipo):
        return self.mapa | self.bots if tipo == "cargo" else self.mapa

    def _novo(self, chave, item, alvo):
        if self.so_estrutura:
            dados = dict(item.dados)
            if item.tipo == "cargo":
                dados["permissions"] = "0"
            else:
                # O ID local de @everyone é o do servidor. A tradução normal do
                # push resolve o ID de destino, sem dependências da ACL original.
                dados["permission_overwrites"] = [
                    {"type": 0, "id": self.origem.id, "allow": "0", "deny": "1024"}
                ]
            item = replace(item, dados=dados, locais=[])
        m = Mudanca("criar", chave, alvo, item, tuple(item.dados))
        if chave in self.vinculo.pendentes:
            m.aviso = "O Discord não confirmou a criação. Confira o destino antes de tentar de novo."
        elif alvo:
            if alvo not in self.destino.ausencias:
                m.bloqueio = "Sem acesso ao item no destino."
            else:
                m.aviso = "Este item foi apagado no destino. Uma nova cópia terá outro ID."
        elif (assinatura(item), item.nome.casefold()) in self.nomes_livres and (
            item.tipo != "topico"
            or any(
                self.destino.itens[k].nome.casefold() == item.nome.casefold() for k in self.candidatos(item)
            )
        ):
            m.aviso = "Já existe um item com esse nome. Vincule os dois ou crie uma cópia."
        elif self.completo and item.tipo == "cargo" and int(item.dados["permissions"]) & ADMIN:
            m.aviso = "Este cargo dá acesso de administrador."
        self._adicionar(m)

    def _aviso_acesso(self, campo, valor, existente, alvo, item):
        if not self.completo:
            return "Confira quem ganha ou perde acesso."
        if self.acessos_vazios or self.origem.canais_incompletos:
            return "Confira a configuração da origem antes de substituir os acessos."
        if campo == "permissions":
            if alvo in self.destino.cargos_bot:
                return "Este cargo é usado pela Osaka no destino."
            if (int(valor) ^ int(existente)) & ADMIN:
                return "A permissão de administrador vai mudar."
        elif any(int(r["deny"]) for r in item.locais):
            return "A origem tem restrições de integração. Confira os cargos no destino."
        return ""

    def _edicoes(self, chave, item, alvo, outro):
        original, atual = self.base[chave], self.outra_base[alvo]
        if item.canal == 15:
            # Fóruns de vínculos da v5 já podem ter etiquetas e tópicos locais.
            etiquetas = foruns.acrescentar(outro.dados["available_tags"], item.dados["available_tags"])
            item = replace(item, dados=dict(item.dados, available_tags=etiquetas))
        dados = traduzir(item.dados, self.mapa)
        grupos = defaultdict(list)
        for campo, valor in dados.items():
            if self.so_estrutura and campo not in ("name", "parent_id"):
                continue
            existente = outro.dados.get(campo)
            # Mesmo quando os cargos coincidem, o push precisa limpar as
            # exceções individuais. O link também mostra esta diferença.
            limpar = campo == "permission_overwrites" and outro.individuais
            if valor == existente and not limpar:
                continue
            if campo == "applied_tags" and sorted(s.casefold() for s in valor) == sorted(
                s.casefold() for s in existente
            ):
                continue
            mudou_a = original.get(campo) != item.dados[campo]
            mudou_b = campo in atual and atual[campo] != existente
            # No sentido inverso, uma adaptação feita pelo bot não é um pedido
            # de apagar o assunto, o ícone ou o gradiente do servidor original.
            if (
                original.get("_parcial_" + campo)
                and original.get(campo) == self.origem.itens[chave].dados[campo]
            ):
                continue
            if (
                item.tipo == "cargo"
                and campo in ("icon", "unicode_emoji")
                and "ROLE_ICONS" not in self.destino.recursos
            ):
                continue
            if campo in ("banner", "icon") and atual.get("_ok_" + campo) and not (mudou_a or mudou_b):
                continue
            if item.tipo == "servidor" and campo in ("icon", "banner") and valor:
                recurso = "ANIMATED_" + campo.upper() if valor.startswith("a_") else campo.upper()
                if recurso != "ICON" and recurso not in self.destino.recursos:
                    self._adicionar(
                        Mudanca(
                            "editar",
                            chave,
                            alvo,
                            item,
                            (campo,),
                            bloqueio="O destino não suporta essa imagem.",
                        )
                    )
                    continue
            aviso = ""
            if mudou_b and valor != existente:
                aviso = (
                    "Os dois servidores mudaram. Confira qual versão manter."
                    if mudou_a
                    else "A versão do destino foi alterada. Confira antes de substituir."
                )
            elif campo in ACESSOS:
                aviso = self._aviso_acesso(campo, valor, existente, alvo, item)
            elif campo == "roles":
                aviso = "Confira quem ganha ou perde acesso."
            elif item.tipo == "topico" and any(dados[k] != outro.dados[k] for k in foruns.ESTADO):
                aviso = foruns.REVISAO_ESTADO
            elif item.tipo == "servidor":
                aviso = "Confira como o servidor vai aparecer para os membros."
            # O usuário pode retirar só o acesso sem perder uma mudança de nome.
            if self.completo and campo in ACESSOS:
                self._adicionar(Mudanca("editar", chave, alvo, item, (campo,), aviso))
            else:
                grupos[aviso].append(campo)

        # O Discord recebe cada representação de emoji como um par de campos.
        for par in (("emoji_id", "emoji_name"), ("icon", "unicode_emoji")):
            if not all(c in dados for c in par):
                continue
            avisos = [a for a, campos in grupos.items() if set(par).intersection(campos)]
            if avisos:
                for a in avisos:
                    grupos[a] = [c for c in grupos[a] if c not in par]
                grupos[max(avisos, key=bool)].extend(par)
        for aviso, campos in grupos.items():
            # Uma referência no assunto não impede renomear ou mover um canal.
            if len(campos) > 1 and "topic" in campos and REFERENCIA.search(dados.get("topic") or ""):
                campos.remove("topic")
                self._adicionar(Mudanca("editar", chave, alvo, item, ("topic",), aviso))
            if campos:
                self._adicionar(Mudanca("editar", chave, alvo, item, tuple(campos), aviso))

    def _ordem(self, tipo):
        mapa = self.mapa_ordem(tipo)
        grupos = defaultdict(list)
        quantidades = defaultdict(int)
        novos_grupos = set()
        acima = []
        participantes = []
        novos = {m.chave for m in self.mudancas if m.acao == "criar" and m.aplicavel}
        for chave, item in self.origem.itens.items():
            if (item.tipo == "categoria" and tipo == "canal") or item.tipo == tipo:
                if (item.gerido and chave not in self.bots) or chave == self.origem.id:
                    continue
                alvo = mapa.get(chave)
                grupo = grupo_ordem(item, self.mapa)
                if alvo not in self.destino.itens:
                    if chave in novos:
                        participantes.append(chave)
                        quantidades[grupo] += 1
                        novos_grupos.add(grupo)
                    continue
                outro = self.destino.itens[alvo]
                if (outro.gerido and chave not in self.bots) or assinatura(outro) != assinatura(item):
                    continue
                participantes.append(chave)
                if tipo == "cargo" and (outro.posicao, -int(alvo)) >= self.destino.hierarquia:
                    acima.append(chave)
                    continue
                quantidades[grupo] += 1
                if grupo == grupo_ordem(outro):
                    grupos[grupo].append(chave)
                else:
                    novos_grupos.add(grupo)
        mudou, aviso = False, ""
        for ids in grupos.values():
            desejada = [mapa[k] for k in ordenados(self.origem, ids)]
            existente = ordenados(self.destino, desejada)
            if tipo == "cargo" and self.cargos_exclusivos:
                # Mesmo um único par pode estar abaixo de um cargo local.
                junta = self.cargos_exclusivos + desejada
                if ordenados(self.destino, junta) != junta:
                    mudou = True
            if desejada != existente:
                mudou = True
                if existente != ordenados(self.destino, desejada, self.outra_base):
                    aviso = "A ordem também mudou no destino."
        if tipo == "cargo":
            self.cargos_protegidos = acima
            # O Discord insere o cargo recém-criado na base do destino.
            if novos_grupos and self.cargos_exclusivos:
                mudou = True
            if acima:
                # Os pares protegidos devem ficar no topo, na mesma ordem relativa.
                # A parte editável continua disponível mesmo quando isso é impossível.
                topo = ordenados(self.origem, participantes)[-len(acima) :]
                if [mapa.get(k) for k in topo] != ordenados(self.destino, [mapa[k] for k in acima]):
                    self._adicionar(
                        Mudanca(
                            "ordenar",
                            "protegidos",
                            None,
                            Item("cargo", {"name": "Cargos acima do bot"}),
                            bloqueio="Mova o cargo do bot acima dos cargos que deseja ordenar no destino.",
                        )
                    )
        if mudou or any(quantidades[g] > 1 for g in novos_grupos):
            rotulo = "Ordem dos cargos" if tipo == "cargo" else "Ordem dos canais"
            m = Mudanca("ordenar", tipo, None, Item(tipo, {"name": rotulo}), aviso=aviso)
            self._adicionar(m)

    def selecionadas(self):
        automaticas = {n for n, m in enumerate(self.mudancas) if m.automatica}
        selecao = self.ajustar_selecao(automaticas)
        return selecao - self.categorias_com_impacto(selecao).keys()

    def individuais_a_remover(self, m):
        if m.acao == "editar" and "permission_overwrites" in m.campos:
            return self.destino.itens[m.alvo].individuais
        return 0

    def categorias_com_impacto(self, selecao):
        """As alterações da categoria alcançam também os filhos sincronizados."""
        if not self.completo or self.so_estrutura:
            return {}
        categorias = {}
        cobertos = set()
        for i in selecao:
            m = self.mudancas[i]
            if m.acao != "editar":
                continue
            if m.item.tipo == "categoria" and "permission_overwrites" in m.campos:
                categorias[m.alvo] = i
            elif m.item.tipo == "canal" and ("parent_id" in m.campos or "permission_overwrites" in m.campos):
                cobertos.add(m.alvo)
        riscos = defaultdict(list)
        if categorias:
            for k, filho in self.destino.itens.items():
                pai = filho.dados.get("parent_id")
                if filho.tipo != "canal" or pai not in categorias or k in cobertos:
                    continue
                categoria = self.destino.itens[pai]
                if (
                    filho.dados["permission_overwrites"] == categoria.dados["permission_overwrites"]
                    and filho.locais == categoria.locais
                ):
                    riscos[categorias[pai]].append(k)
        return dict(riscos)

    def excedentes(self, selecao):
        return emojis.excedentes(self.destino, ((i, self.mudancas[i]) for i in sorted(selecao)))

    def ajustar_selecao(self, selecao):
        # Não reservar uma vaga para um emoji que ainda precisa de um cargo.
        selecao = self._sem_dependencias_ausentes(selecao)
        return self._sem_dependencias_ausentes(selecao - self.excedentes(selecao))

    def _sem_dependencias_ausentes(self, selecao):
        # Uma dependência bloqueada não deve travar todo o lote.
        while faltam := self.dependencias(selecao):
            selecao = {n for n in selecao if not faltam.intersection(self.obrigatorios(self.mudancas[n]))}
        return selecao

    def obrigatorios(self, m):
        if onboarding.pertence(m):
            return onboarding.requisitos(m) - m.emojis_opcionais
        # O canal pode nascer sem o assunto. Categoria e regras de acesso
        # precisam existir desde o POST inicial, inclusive no push inverso.
        return referencias(m.dados) if m.acao == "criar" else self.requisitos(m)

    def requisitos(self, m):
        if onboarding.pertence(m):
            return onboarding.requisitos(m)
        ids = referencias(m.dados)
        for chave in REFERENCIA.findall(m.dados.get("topic") or ""):
            if chave in self.origem.itens and not self.origem.itens[chave].gerido:
                ids.add(chave)
        return ids

    def referencias_disponiveis(self, mudancas):
        disponiveis = {k for k, v in self.mapa.items() if v in self.destino.itens}
        disponiveis.update(m.chave for m in mudancas if m.acao == "criar")
        return disponiveis

    def disponiveis(self, selecao):
        return self.referencias_disponiveis(self.mudancas[i] for i in selecao)

    def dependencias(self, selecao: set[int]):
        disponiveis = self.disponiveis(selecao)
        faltam = set()
        for n in selecao:
            faltam.update(self.obrigatorios(self.mudancas[n]) - disponiveis)
        return faltam

    def assuntos_pendentes(self, selecao):
        disponiveis = self.disponiveis(selecao)
        pendentes = {}
        for i in self.estrutura & selecao:
            m = self.mudancas[i]
            faltam = self.requisitos(m) - self.obrigatorios(m) - disponiveis
            if faltam:
                pendentes[i] = faltam
        return pendentes

    def canais_disponiveis(self, selecao):
        # Incluir apenas criações automáticas. Não acrescentar cargos, conflitos,
        # exclusões ou edições de acesso sem escolha explícita.
        novas = {i for i in self.estrutura - selecao if self.mudancas[i].automatica}
        return self._sem_dependencias_ausentes(selecao | novas) - selecao

    def requisito_pendente(self, m, selecao):
        """Seguir a categoria até o cargo que precisa de atenção no painel."""
        disponiveis = self.disponiveis(selecao)
        vistos = set()
        indice = None
        while True:
            chaves = sorted(self.obrigatorios(m) - disponiveis - vistos)
            if not chaves:
                return indice
            chave = chaves[0]
            vistos.add(chave)
            proximo = self.criacoes.get(chave)
            if proximo is None:
                return indice
            indice = proximo
            m = self.mudancas[indice]
            if not m.automatica:
                return indice
