"""Ordem dos cargos do push. Cada passo afeta apenas pares aprovados."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

import discord

from .comparacao import ordenados
from .estado import Aviso

MUDOU = "A hierarquia mudou durante o push. Confira a ordem em `_cmd push`."
SEM_PERMISSAO = "O bot precisa da permissão Gerenciar cargos no destino."
EMPATE_RECUSADO = "O Discord recusou o desempate dos cargos (50013)."
EMPATE_MANTIDO = "O Discord manteve as posições empatadas."
SEM_CONFIRMACAO = "O Discord não confirmou a ordem dos cargos. Confira a hierarquia e revise as posições."


def hierarquia(servidor):
    ids = [k for k, item in servidor.itens.items() if item.tipo == "cargo" and k != servidor.id]
    return ordenados(servidor, ids)


@dataclass(frozen=True)
class FaixaCargos:
    vagas: list[int]
    empatados: int
    topo_bruto: int

    @property
    def abaixo(self):
        return len(self.vagas)


def faixa_cargos(servidor, ordem=None):
    """Calcula o limite e as posições na mesma escala, sem @everyone."""
    if ordem is None:
        ordem = hierarquia(servidor)
    topo, menos_id = servidor.hierarquia
    # A sequência já inclui o desempate por ID, as integrações e os cargos
    # locais. O índice do bot é a quantidade de vagas abaixo dele.
    if menos_id:
        abaixo = ordem.index(str(-menos_id))
    else:
        abaixo = len(ordem) if topo > 0 else 0
    posicoes = [servidor.itens[k].posicao for k in ordem[:abaixo]]
    contagem = Counter(posicoes)
    if menos_id:
        contagem[topo] += 1
    empatados = sum(contagem[p] > 1 for p in posicoes)
    # Manter vagas esparsas distintas. Em empates, os índices começam em 1.
    if empatados or any(p <= 0 for p in posicoes):
        posicoes = list(range(1, abaixo + 1))
    return FaixaCargos(posicoes, empatados, topo)


def pares_ordenaveis(plano, atual):
    """IDs do destino, do cargo mais baixo para o mais alto da origem."""
    ids = []
    for origem, destino in plano.mapa.items():
        a, b = plano.origem.itens.get(origem), atual.itens.get(destino)
        if origem == plano.origem.id or destino == atual.id or not a or not b:
            continue
        if a.tipo != "cargo" or b.tipo != "cargo" or a.gerido or b.gerido:
            continue
        if (b.posicao, -int(destino)) < atual.hierarquia:
            ids.append(origem)
    return [plano.mapa[k] for k in ordenados(plano.origem, ids)]


def _encaixar(ordem, pares):
    """Preserva as vagas de @everyone, integrações, cargos locais e protegidos."""
    mover = set(pares)
    fila = iter(pares)
    return [next(fila) if k in mover else k for k in ordem]


@dataclass
class Movimento:
    dados: list[dict]
    esperada: list[str]
    desempate: bool = False


@dataclass
class OrdemCargos:
    # Persistir a sequência por ID. A posição numérica pode mudar entre dois PATCHes.
    pares: list[str]
    atual: list[str]
    meta: list[str]
    limite: int = 0
    recusas: int = 0
    isolados: list[str] = field(default_factory=list)
    inverter: bool = False
    passos: int = 0
    tentar_troca: bool = False

    @classmethod
    def iniciar(cls, plano, servidor):
        pares = pares_ordenaveis(plano, servidor)
        ordem = hierarquia(servidor)
        # Não ampliar o alcance da operação se o cargo do bot subir depois da revisão.
        protegidos = {plano.mapa[k] for k in plano.cargos_protegidos}
        aprovados = {
            v
            for k, v in plano.mapa.items()
            if k in plano.origem.itens
            and plano.origem.itens[k].tipo == "cargo"
            and k != plano.origem.id
            and not plano.origem.itens[k].gerido
            and v in plano.destino.itens
            and not plano.destino.itens[v].gerido
            and v not in protegidos
        }
        if set(pares) != aprovados:
            raise Aviso(MUDOU)
        return cls(pares, ordem, _encaixar(ordem, pares))

    @property
    def certos(self):
        pares = set(self.pares)
        return sum(k == alvo and k in pares for k, alvo in zip(self.atual, self.meta))

    def _objetivo(self):
        if not self.isolados:
            return self.meta
        return _encaixar(self.atual, [k for k in self.pares if k not in self.isolados])

    def _recusa(self):
        return Aviso(
            f"O Discord recusou a movimentação (50013). Posições conferidas · {self.certos}/{len(self.pares)}."
        )

    def planejar(self, plano, servidor, faixa=None):
        if not discord.Permissions(servidor.permissoes).manage_roles:
            raise Aviso(SEM_PERMISSAO)
        if hierarquia(servidor) != self.atual or pares_ordenaveis(plano, servidor) != self.pares:
            raise Aviso(MUDOU)
        if self.atual == self.meta:
            return None
        if self.recusas >= 5:
            raise self._recusa()
        if self.passos > len(self.pares) + 3:
            raise Aviso(SEM_CONFIRMACAO)

        objetivo = self._objetivo()
        diferentes = [i for i, (a, b) in enumerate(zip(self.atual, objetivo)) if a != b]
        if not diferentes:
            raise self._recusa()

        faixa = faixa or faixa_cargos(servidor, self.atual)
        if diferentes[-1] >= faixa.abaixo:
            raise Aviso(MUDOU)
        vagas = faixa.vagas
        # O valor bruto só indica quando experimentar um movimento pequeno.
        # A autorização depende da hierarquia completa, inclusive nos empates.
        desempate = bool(faixa.empatados) and vagas[diferentes[-1]] >= faixa.topo_bruto
        if desempate and self.recusas:
            raise Aviso(EMPATE_RECUSADO)
        if self.limite == 1 or (desempate and not self.tentar_troca and not self.passos):
            movimento = self._descida(objetivo, diferentes, vagas, desempate)
            if movimento:
                return movimento
            if self.limite == 1:
                raise self._recusa()

        # Se a descida cruzaria um cargo fixo ou foi aceita sem efeito,
        # tentar uma troca fechada entre dois pares antes de enviar o resto.
        limite = 2 if desempate and not self.passos else self.limite
        if limite and len(diferentes) > limite:
            # Trocas disjuntas. Dividir uma lista de PATCH ao meio deixaria
            # posições sem par e poderia deslocar os cargos exclusivos do destino.
            indices = {k: i for i, k in enumerate(self.atual)}
            esperada = self.atual.copy()
            usadas = set()
            for i in diferentes:
                j = indices[objetivo[i]]
                if i in usadas or j in usadas:
                    continue
                esperada[i], esperada[j] = self.atual[j], self.atual[i]
                usadas.update((i, j))
                if len(usadas) + 2 > limite:
                    break
            diferentes = sorted(usadas)
            objetivo = esperada

        dados = [{"id": objetivo[i], "position": vagas[i]} for i in diferentes]
        if self.inverter:
            dados.reverse()
        return Movimento(dados, objetivo, desempate)

    def _descida(self, objetivo, diferentes, vagas, desempate):
        # Um movimento para baixo pode fazer o Discord recalcular posições
        # empatadas. Não deslocar um cargo local ou protegido no intervalo.
        moveis = set(self.pares) - set(self.isolados)
        indices = {k: i for i, k in enumerate(self.atual)}
        for i in diferentes:
            j = indices[objetivo[i]]
            if j <= i or not moveis.issuperset(self.atual[i : j + 1]):
                continue
            esperada = self.atual.copy()
            esperada.insert(i, esperada.pop(j))
            return Movimento([{"id": objetivo[i], "position": vagas[i]}], esperada, desempate)
        return None

    def recusar(self, movimento):
        self.recusas += 1
        self.inverter = False
        if movimento.desempate:
            # Uma recusa de desempate não identifica um cargo culpado.
            return
        n = len(movimento.dados)
        if n == 1:
            self.isolados.append(movimento.dados[0]["id"])
            self.limite = 2
        elif n == 2:
            self.limite = 1
        else:
            divisor = 4 if self.recusas > 1 and n >= 8 else 2
            self.limite = min(16, max(2, n // divisor))

    def conferir(self, movimento, servidor, anterior):
        recebida = hierarquia(servidor)
        if recebida != self.atual:
            # Aceitar uma resposta parcial somente quando cada troca observada
            # é a que pedimos. Cargos novos, ausentes ou fora do plano exigem revisão.
            if (
                len(recebida) == len(self.atual)
                and set(recebida) == set(self.atual)
                and all(k == a or k == b for k, a, b in zip(recebida, self.atual, movimento.esperada))
            ):
                self.atual = recebida
                self.passos += 1
                self.inverter = False
                return
            raise Aviso(MUDOU)
        if movimento.desempate:
            # A API pode recalcular os números sem mudar a sequência de IDs.
            antes = faixa_cargos(anterior, self.atual)
            depois = faixa_cargos(servidor, self.atual)
            if depois.empatados < antes.empatados or depois.topo_bruto > antes.topo_bruto:
                self.passos += 1
                self.inverter = False
                return
            if len(movimento.dados) == 1 and not self.tentar_troca:
                self.tentar_troca = True
                return
            raise Aviso(EMPATE_MANTIDO)
        if len(movimento.dados) == 1:
            raise Aviso(SEM_CONFIRMACAO)
        if self.inverter:
            raise Aviso(SEM_CONFIRMACAO)
        self.inverter = True
