"""Vagas de armazenamento no destino. A espera por HTTP 429 é independente."""

from __future__ import annotations

from collections import Counter

TIPOS = {"estatico": "Estáticos", "animado": "Animados", "assinante": "De assinante"}
SEM_VAGAS = {
    "estatico": "Sem vagas para emojis estáticos.",
    "animado": "Sem vagas para emojis animados.",
    "assinante": "Sem vagas para emojis de assinantes.",
    "som": "Sem vagas no painel de sons do destino.",
}
LOTACAO = {30008: "estatico", 30018: "animado", 30056: "assinante", 30045: "som"}


def capacidade(guild):
    # Mesmas vagas de Guild.emoji_limit, com os dados recém-lidos do servidor.
    # O nível de impulso não informa quantos envios o Discord aceita por hora.
    nivel = guild.get("premium_tier")
    por_nivel = {0: 50, 1: 100, 2: 150, 3: 250}
    if nivel not in por_nivel:
        return None
    especial = 200 if "MORE_EMOJI" in guild.get("features", ()) else 0
    return max(especial, por_nivel[nivel])


def tipo(item):
    if item.tipo == "som":
        return "som"
    if item.de_assinante:
        return "assinante"
    return "animado" if item.animado else "estatico"


def novo(m):
    return m.item.tipo == "emoji" and m.acao == "criar"


def novo_som(m):
    return m.item.tipo == "som" and m.acao == "criar"


def vagas_sons(destino):
    if destino.limite_sons is None:
        return None
    ocupadas = sum(i.tipo == "som" for i in destino.itens.values())
    return max(0, destino.limite_sons - ocupadas)


def vagas(destino):
    ocupadas = Counter(
        tipo(item) for item in destino.itens.values() if item.tipo == "emoji" and not item.gerido
    )
    limites = {"assinante": 25}
    if destino.limite_emojis is not None:
        limites.update(estatico=destino.limite_emojis, animado=destino.limite_emojis)
    return {k: max(0, n - ocupadas[k]) for k, n in limites.items()}


def excedentes(destino, candidatas):
    """Reservar só vagas livres agora. Exclusões são opcionais e acontecem por último."""
    livres = vagas(destino)
    if (sons := vagas_sons(destino)) is not None:
        livres["som"] = sons
    fora = set()
    for i, m in candidatas:
        if not (novo(m) or novo_som(m)):
            continue
        grupo = tipo(m.item)
        if grupo in livres:
            if livres[grupo] <= 0:
                fora.add(i)
            else:
                livres[grupo] -= 1
    return fora
