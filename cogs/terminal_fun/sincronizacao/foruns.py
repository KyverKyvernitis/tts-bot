"""Estrutura de fóruns públicos. O inventário não lê mensagens dos usuários."""

from __future__ import annotations

import discord
from discord.http import MultipartParameters

from .estado import Aviso, Item

COMUNIDADE = "Ative Comunidade no destino para criar palcos e fóruns."
LEITURA = "Confira Ver canal e Ler histórico de mensagens no fórum de destino."
ESTADO = ("archived", "locked")
REVISAO_ESTADO = "Confira se este tópico deve ficar aberto, arquivado ou trancado."
ABERTURA = "Tópico criado na sincronização do servidor."


def definicoes(etiquetas):
    # Um emoji personalizado também teria um ID local. A etiqueta pode existir sem ele.
    return [
        {
            "name": e["name"],
            "moderated": e.get("moderated", False),
            "emoji_name": e.get("emoji_name"),
            "emoji_id": None,
        }
        for e in etiquetas
    ]


def acrescentar(atuais, origem):
    """Preserva etiquetas do destino, inclusive seus IDs e os emojis locais."""
    nomes = {e["name"].casefold() for e in atuais}
    return [*atuais, *(e for e in origem if e["name"].casefold() not in nomes)]


def _incluir(servidor, bruto, pais):
    pai = str(bruto.get("parent_id"))
    if pai not in pais or bruto.get("type") != 11 or not bruto.get("name"):
        return
    forum = servidor.itens[pai]
    nomes = {str(e["id"]): e["name"] for e in forum.etiquetas}
    ids = [str(i) for i in bruto.get("applied_tags") or []]
    meta = bruto.get("thread_metadata", {})
    dados = {
        "name": bruto["name"],
        "parent_id": pai,
        "applied_tags": sorted(nomes[i] for i in ids if i in nomes),
        "auto_archive_duration": meta.get("auto_archive_duration", 1440),
        "rate_limit_per_user": bruto.get("rate_limit_per_user", 0),
        "archived": meta.get("archived", False),
        "locked": meta.get("locked", False),
    }
    if len(dados["applied_tags"]) != len(ids):
        servidor.foruns_incompletos.add(pai)
        return
    servidor.itens[str(bruto["id"])] = Item("topico", dados, canal=11)


async def ler(http, servidor):
    pais = {k for k, item in servidor.itens.items() if item.canal == 15}
    if not pais:
        return
    # A rota de ativos é por servidor. A de arquivados é por fórum e usa data como cursor.
    try:
        ativos = await http.get_active_threads(int(servidor.id))
    except (discord.Forbidden, discord.NotFound):
        servidor.foruns_incompletos.update(pais)
        return
    for canal in ativos["threads"]:
        _incluir(servidor, canal, pais)
    for pai in sorted(pais):
        antes = None
        vistos = set()
        while True:
            try:
                pagina = await http.get_public_archived_threads(int(pai), before=antes, limit=100)
            except (discord.Forbidden, discord.NotFound):
                servidor.foruns_incompletos.add(pai)
                break
            canais = pagina["threads"]
            for canal in canais:
                _incluir(servidor, canal, {pai})
            if not pagina.get("has_more"):
                break
            antes = canais[-1].get("thread_metadata", {}).get("archive_timestamp") if canais else None
            if not antes or antes in vistos:
                servidor.foruns_incompletos.add(pai)
                break
            vistos.add(antes)


def preparar(plano, m, campos, mapa):
    tipo = m.item.tipo
    if tipo == "canal" and "available_tags" in campos and m.acao == "editar":
        forum = plano.destino.itens[m.alvo]
        campos["available_tags"] = acrescentar(forum.etiquetas, campos["available_tags"])
    if tipo != "topico":
        return
    pai = mapa.get(m.item.dados["parent_id"])
    forum = plano.destino.itens.get(pai)
    if not forum or forum.canal != 15 or pai in plano.destino.foruns_incompletos:
        raise Aviso(LEITURA)
    if "applied_tags" in campos:
        ids = {}
        for etiqueta in forum.etiquetas:
            ids.setdefault(etiqueta["name"].casefold(), []).append(str(etiqueta["id"]))
        nomes = [nome.casefold() for nome in campos["applied_tags"]]
        if any(len(ids.get(nome, [])) != 1 for nome in nomes) or len(nomes) != len(set(nomes)):
            raise Aviso("Confira as etiquetas do fórum. Há nomes repetidos ou ausentes.")
        campos["applied_tags"] = [ids[nome][0] for nome in nomes]
    if m.acao == "criar":
        for chave in ESTADO:
            campos.pop(chave, None)


async def criar(http, campos, razao):
    pai = int(campos.pop("parent_id"))
    campos["message"] = {"content": ABERTURA, "allowed_mentions": {"parse": []}, "flags": 4096}
    return await http.start_thread_in_forum(
        pai, params=MultipartParameters(payload=campos, multipart=None, files=None), reason=razao
    )
