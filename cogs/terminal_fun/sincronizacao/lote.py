"""Só as operações aprovadas podem voltar a rodar depois de uma pausa."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import asdict, dataclass, field

from . import onboarding
from .comparacao import Mudanca, Plano, grupo_ordem, ordenados
from .estado import Aviso
from .hierarquia import OrdemCargos
from .inventario import MANTER_INTEGRACAO

FILAS = {
    "cargo": "Cargos",
    "canal": "Canais e categorias",
    "topico": "Tópicos de fórum",
    "emoji": "Emojis",
    "som": "Sons",
    "servidor": "Perfil",
    "onboarding": "Onboarding",
}
REVISAO = "A prévia mudou. As alterações concluídas foram mantidas. Revise o restante com `_cmd push`."


def fila(m):
    if onboarding.pertence(m):
        return "onboarding"
    return "canal" if m.item.tipo == "categoria" else m.item.tipo


def _ordem(lado, tipo, ids=None, bots=()):
    chaves = [
        k
        for k, item in lado.itens.items()
        if (ids is None or k in ids)
        and (not item.gerido or k in bots)
        and k != lado.id
        and (item.tipo == tipo or tipo == "canal" and item.tipo == "categoria")
    ]
    return [(k, grupo_ordem(lado.itens[k])) for k in ordenados(lado, chaves)]


def _selo(p: Plano, m: Mudanca, anteriores):
    # IDs estáveis e conteúdo dos campos aprovados. Índices mudam ao refazer o diff.
    # Na ordenação as criações do próprio lote podem deslocar as posições numéricas.
    if onboarding.pertence(m):
        # A escrita pode reenviar a lista inteira. Verificar também os itens
        # não selecionados antes de retomar uma execução suspensa.
        dados = (p.origem.onboarding, p.destino.onboarding, m.alvo, m.campos, m.remocoes)
        if p.completo and m.aviso:
            dados += (m.aviso,)
    elif m.acao == "ordenar":
        bots = p.bots if m.chave == "cargo" else {}
        exclusivos = p.cargos_exclusivos if m.chave == "cargo" else []
        dados = (
            _ordem(p.origem, m.chave, bots=bots),
            _ordem(p.destino, m.chave, anteriores, set(bots.values()).union(exclusivos)),
        )
        if exclusivos:
            # A sequência atual já está em _ordem. Selar também a identidade
            # dos exclusivos para não ampliar uma aprovação antiga na retomada.
            dados += ("exclusivos", sorted((k, p.destino.itens[k].bot_id) for k in exclusivos))
        if m.chave == "cargo" and p.cargos_protegidos:
            # A Osaka pode receber ou perder um cargo sem alterar a lista do servidor.
            dados += ("protegidos", sorted(p.cargos_protegidos))
        if bots:
            # Um bot removido e convidado de novo recebe outro cargo.
            dados += (sorted((k, v, p.origem.itens[k].bot_id) for k, v in bots.items()),)
    elif m.acao == "excluir":
        dados = (m.alvo, m.item.dados, m.item.locais, m.item.canal, m.item.animado)
    else:
        antes = p.destino.itens.get(m.alvo)
        campos = {k: antes.dados.get(k) for k in m.campos} if antes else None
        dados = (
            m.alvo,
            m.dados,
            m.item.canal,
            m.item.animado,
            m.item.locais,
            campos,
            antes and antes.locais,
            m.aviso,
        )
        # Não retomar com remoções uma edição aprovada antes desta política.
        if p.completo and p.individuais_a_remover(m):
            dados += ("somente_cargos",)
    bruto = json.dumps((m.acao, m.chave, fila(m), dados), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(bruto.encode()).hexdigest()


@dataclass
class Etapa:
    acao: str
    chave: str
    fila: str
    selo: str
    nome: str
    estado: str = "pendente"
    erro: str = ""
    falta_assunto: bool = False
    falta_estado_topico: bool = False
    emojis_opcionais: list[str] = field(default_factory=list)
    cargo_mantido: bool = False
    ordena_bots: bool = False
    ordena_exclusivos: bool = False


@dataclass
class Lote:
    origem: str
    autor: int
    canal: int
    mensagem: int
    itens: list[Etapa]
    anteriores: list[str]
    restantes: int
    lote: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    esperas: dict[str, float] = field(default_factory=dict)
    inicio: float = field(default_factory=time.time)
    cancelado: bool = False
    suspenso: bool = False
    aviso: str = ""
    ordem_cargos: OrdemCargos | None = None
    so_estrutura: bool = False
    completo: bool = False
    backup_acessos: bool = False
    onboarding_fora: int = 0
    onboarding_pendente: str = ""
    onboarding_confirmado: dict = field(default_factory=dict)

    @classmethod
    def criar(cls, p, autor, selecao, mensagem=None):
        escolhidas = [p.mudancas[i] for i in sorted(selecao)]
        if not escolhidas or not all(m.aplicavel for m in escolhidas) or p.dependencias(selecao):
            raise Aviso("Confira a seleção. Faltam itens necessários para aplicar o push.")
        if p.excedentes(selecao):
            raise Aviso("A seleção excede as vagas de emojis ou sons do destino. Revise as quantidades.")
        if p.categorias_com_impacto(selecao):
            raise Aviso("A categoria afetaria canais fora da seleção. Confira as permissões.")
        anteriores = set(p.destino.itens) if any(m.acao == "ordenar" for m in escolhidas) else set()
        itens = [
            Etapa(
                m.acao,
                m.chave,
                fila(m),
                _selo(p, m, anteriores),
                m.item.nome,
                emojis_opcionais=sorted(m.emojis_opcionais),
                ordena_bots=m.acao == "ordenar" and m.chave == "cargo" and bool(p.bots),
                ordena_exclusivos=m.acao == "ordenar" and m.chave == "cargo" and bool(p.cargos_exclusivos),
            )
            for m in escolhidas
        ]
        canal = mensagem.channel.id if mensagem else 0
        return cls(
            p.origem.id,
            autor,
            canal,
            mensagem.id if mensagem else 0,
            itens,
            sorted(anteriores),
            sum(m.aplicavel for m in p.mudancas) - len(itens),
            so_estrutura=p.so_estrutura,
            completo=p.completo,
            backup_acessos=p.completo and any(m.altera_acessos for m in escolhidas),
            onboarding_fora=sum(
                p.mudancas[i].acao != "local" or bool(p.mudancas[i].bloqueio) for i in p.onboarding - selecao
            ),
        )

    def serializar(self):
        # Não persistir tokens, mídia ou a sessão da interação.
        return json.dumps(
            {
                "origem": self.origem,
                "autor": self.autor,
                "canal": self.canal,
                "mensagem": self.mensagem,
                "lote": self.lote,
                "so_estrutura": self.so_estrutura,
                "completo": self.completo,
                "backup_acessos": self.backup_acessos,
                "onboarding_fora": self.onboarding_fora,
                "onboarding_pendente": self.onboarding_pendente,
                "onboarding_confirmado": self.onboarding_confirmado,
                "itens": [vars(item) for item in self.itens],
                "anteriores": self.anteriores,
                "restantes": self.restantes,
                "esperas": self.esperas,
                "inicio": self.inicio,
                "ordem_cargos": asdict(self.ordem_cargos) if self.ordem_cargos else None,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def ler(cls, dados, cancelado=False):
        campos = json.loads(dados)
        campos["itens"] = [Etapa(**item) for item in campos["itens"]]
        if campos.get("ordem_cargos"):
            campos["ordem_cargos"] = OrdemCargos(**campos["ordem_cargos"])
        return cls(**campos, cancelado=bool(cancelado))

    def salvar_ordem(self, indice, plano, mudanca, ordem):
        self.ordem_cargos = ordem
        self.itens[indice].selo = _selo(plano, mudanca, set(self.anteriores))

    @property
    def feitos(self):
        return [item for item in self.itens if item.estado == "feito"]

    @property
    def falhas(self):
        return [(item, item.erro) for item in self.itens if item.estado == "falha"]

    @property
    def bloqueia_exclusoes(self):
        return any(not item.cargo_mantido for item, _ in self.falhas)

    def adiar_assunto(self, indice, plano, mudanca):
        # Um canal já criado volta apenas como uma edição do assunto.
        self.itens[indice].selo = _selo(plano, mudanca, None)
        self.itens[indice].falta_assunto = True

    def adiar_estado(self, indice, plano, mudanca):
        # O POST do tópico já foi confirmado. A retomada só pode executar o PATCH.
        self.itens[indice].selo = _selo(plano, mudanca, None)
        self.itens[indice].falta_estado_topico = True

    def revalidar(self, p: Plano):
        if self.so_estrutura != p.so_estrutura or self.completo != p.completo:
            raise Aviso(REVISAO)
        anteriores = set(self.anteriores)
        possiveis = {_selo(p, m, anteriores): (i, m) for i, m in enumerate(p.mudancas) if m.aplicavel}
        fila_atual = {}
        indices = set()
        for n, etapa in enumerate(self.itens):
            if etapa.estado != "pendente":
                continue
            if etapa.fila == "onboarding" and p.vinculo.pendentes.get("onboarding") == self.lote:
                raise Aviso("O envio do onboarding ficou sem confirmação. Confira com `_cmd link`.")
            if etapa.acao == "criar" and p.vinculo.pendentes.get(etapa.chave) == self.lote:
                raise Aviso(
                    "Uma criação ficou sem confirmação. Confira o item em `_cmd push` antes de repetir."
                )
            if etapa.selo not in possiveis:
                if etapa.fila == "cargo" and etapa.acao == "excluir" and etapa.chave in p.origem.ausencias:
                    atual = p.destino.itens.get(p.mapa.get(etapa.chave))
                    if atual and atual.tipo == "cargo" and atual.gerido:
                        etapa.estado = "falha"
                        etapa.erro = MANTER_INTEGRACAO
                        etapa.cargo_mantido = True
                        continue
                if etapa.fila == "onboarding" or (
                    etapa.acao == "ordenar"
                    and etapa.chave == "cargo"
                    and (etapa.ordena_bots or etapa.ordena_exclusivos or self.ordem_cargos is not None)
                ):
                    # Perder acesso a um cargo não transforma uma etapa parcial em sucesso.
                    raise Aviso(REVISAO)
                if etapa.acao == "ordenar" and not any(
                    m.acao == "ordenar" and m.chave == etapa.chave for m in p.mudancas
                ):
                    etapa.estado = "feito"
                    continue
                raise Aviso(REVISAO)
            indice, m = possiveis[etapa.selo]
            # Um emoji criado pelo próprio lote deixa de ser opcional. Perder
            # um vínculo que existia na revisão, por outro lado, requer nova prévia.
            if not m.emojis_opcionais.issubset(etapa.emojis_opcionais):
                raise Aviso(REVISAO)
            indices.add(indice)
            fila_atual[n] = m
        if len(indices) != len(fila_atual) or p.dependencias(indices):
            raise Aviso(REVISAO)
        return fila_atual
