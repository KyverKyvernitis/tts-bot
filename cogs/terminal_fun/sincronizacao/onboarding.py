"""Configuração de entrada da comunidade. Os IDs são locais a cada servidor."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import defaultdict
from copy import deepcopy

import aiohttp
import discord

from .estado import Aviso, Item

CONFIG = ("enabled", "mode", "default_channel_ids")
CAMPOS = ("title", "type", "required", "single_select", "in_onboarding", "options")
PODERES_SENSIVEIS = discord.Permissions(
    administrator=True,
    manage_guild=True,
    manage_roles=True,
    manage_channels=True,
    manage_webhooks=True,
    ban_members=True,
    kick_members=True,
    moderate_members=True,
    manage_messages=True,
).value
LEITURA = "Não foi possível conferir o onboarding. Verifique o acesso e tente de novo."
MUDOU = "O onboarding mudou desde a prévia. Confira as perguntas de novo."
PERMISSAO = "O bot precisa de Gerenciar servidor e Gerenciar cargos no destino."
INCOMPLETO = "O Discord não confirmou a configuração esperada. Confira o onboarding com `_cmd link`."
REDE = (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, asyncio.TimeoutError)


def pertence(m):
    return m.item.tipo in ("pergunta", "onboarding")


def suportado(servidor):
    return bool(
        servidor.recursos.intersection({"COMMUNITY", "GUILD_ONBOARDING", "GUILD_ONBOARDING_EVER_ENABLED"})
    )


def _id(valor):
    chave = str(valor)
    if not chave.isascii() or not chave.isdigit() or int(chave) <= 0:
        raise ValueError
    return chave


def _lista(itens):
    if not isinstance(itens, list):
        raise TypeError
    return itens


def _ids(itens):
    return sorted({_id(x) for x in _lista(itens)})


def por_id(itens):
    return {x["id"]: x for x in itens}


def _unicos(itens):
    if len(por_id(itens)) != len(itens) or any(
        not isinstance(i["title"], str) or not i["title"] for i in itens
    ):
        raise ValueError
    return itens


def _opcao(dados):
    emoji = dados.get("emoji") or {}
    chave = emoji.get("id") or dados.get("emoji_id")
    nome = emoji.get("name") or dados.get("emoji_name")
    descricao = dados.get("description")
    if (nome is not None and not isinstance(nome, str)) or (
        descricao is not None and not isinstance(descricao, str)
    ):
        raise ValueError
    return {
        "id": _id(dados["id"]),
        "title": dados["title"],
        "description": descricao or None,
        "role_ids": _ids(dados["role_ids"]),
        "channel_ids": _ids(dados["channel_ids"]),
        "emoji_id": _id(chave) if chave else None,
        "emoji_name": nome or None,
        "emoji_animated": bool(emoji.get("animated", dados.get("emoji_animated", False))) if chave else False,
    }


def normalizar(dados, servidor):
    """Não converter uma resposta incompleta em uma lista vazia."""
    if _id(dados["guild_id"]) != servidor or not isinstance(dados["enabled"], bool):
        raise ValueError
    modo = dados.get("mode", 0)
    if modo not in (0, 1):
        raise ValueError
    perguntas = []
    for bruto in _lista(dados["prompts"]):
        q = {k: bruto[k] for k in CAMPOS}
        q["id"] = _id(bruto["id"])
        if q["type"] not in (0, 1) or not all(
            isinstance(q[k], bool) for k in ("single_select", "required", "in_onboarding")
        ):
            raise ValueError
        q["options"] = _unicos([_opcao(o) for o in _lista(q["options"])])
        if not q["options"]:
            raise ValueError
        perguntas.append(q)
    return {
        "enabled": dados["enabled"],
        "mode": modo,
        "default_channel_ids": _ids(dados["default_channel_ids"]),
        "prompts": _unicos(perguntas),
    }


async def consultar(http, servidor):
    bruto = await http.get_guild_onboarding(int(servidor))
    try:
        return normalizar(bruto, servidor)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise Aviso(LEITURA) from None


async def ler(http, servidor):
    if not suportado(servidor):
        return
    try:
        servidor.onboarding = await consultar(http, servidor.id)
    except (Aviso, *REDE):
        servidor.erro_onboarding = LEITURA


def _referencias(opcoes):
    for op in opcoes:
        yield from op["role_ids"]
        yield from op["channel_ids"]
        if op["emoji_id"]:
            yield op["emoji_id"]


def requisitos(m):
    refs = set(m.dados.get("default_channel_ids", []))
    refs.update(_referencias(m.dados.get("options", [])))
    return refs


def emojis_ausentes(grupo, disponiveis):
    return {k for m in grupo for k in m.emojis_opcionais if k not in disponiveis}


def _ausencia(m, chave):
    if chave in m.dados.get("default_channel_ids", ()):
        return "Um canal padrão está indisponível na origem."
    for opcao in m.dados.get("options", ()):
        if chave in opcao["role_ids"]:
            return "Um cargo da resposta está indisponível na origem."
        if chave in opcao["channel_ids"]:
            return "Um canal da resposta está indisponível na origem."
    return "Um emoji da resposta está indisponível na origem."


async def validar_remocao(http, destino, chave):
    atual = await consultar(http, destino.id)
    if chave in atual["default_channel_ids"] or any(
        chave in _referencias(q["options"]) for q in atual["prompts"]
    ):
        raise Aviso("O onboarding ainda usa este item. Remova a referência antes de excluir.")


def _unir(a, b):
    def indice(itens):
        grupos = defaultdict(list)
        for item in itens:
            grupos[item["title"].strip().casefold()].append(item["id"])
        return grupos

    x, y = indice(a), indice(b)
    return {v[0]: y[k][0] for k, v in x.items() if len(v) == len(y.get(k, [])) == 1}


def _valor(opcao):
    # O nome de um emoji personalizado pode mudar, seu vínculo é pelo ID.
    return {k: v for k, v in opcao.items() if k != "id" and not (k == "emoji_name" and opcao["emoji_id"])}


def _conteudo(q):
    return {k: [_valor(o) for o in q[k]] if k == "options" else q[k] for k in CAMPOS}


def _base(cfg):
    return {
        "config": {k: cfg[k] for k in CONFIG},
        "ordem": [q["id"] for q in cfg["prompts"]],
        "perguntas": {q["id"]: _conteudo(q) for q in cfg["prompts"]},
    }


def inicializar(vinculo, a, b):
    if vinculo.onboarding or a.onboarding is None or b.onboarding is None:
        return
    lados = {a.id: a.onboarding, b.id: b.onboarding}
    x, y = (por_id(lados[s]["prompts"]) for s in (vinculo.a, vinculo.b))
    pares = _unir(x.values(), y.values())
    vinculo.onboarding = {
        "pares": pares,
        "opcoes": {k: _unir(x[k]["options"], y[v]["options"]) for k, v in pares.items()},
        "bases": {k: _base(v) for k, v in lados.items()},
    }


def _inverter(mapa):
    return {v: k for k, v in mapa.items()}


def mapas(p):
    estado = p.vinculo.onboarding
    if not estado:
        return {}, {}
    pares, opcoes = estado["pares"], estado["opcoes"]
    if p.origem.id == p.vinculo.a:
        return dict(pares), dict(opcoes)
    return _inverter(pares), {b: _inverter(opcoes.get(a, {})) for a, b in pares.items()}


def perguntas_livres(p):
    ocupadas = set(mapas(p)[0].values())
    return {
        q["id"]: Item("pergunta", dict(q, name=q["title"]))
        for q in p.destino.onboarding["prompts"]
        if q["id"] not in ocupadas
    }


def associar(p, item, alvo):
    """Mesmo botão Vincular dos canais. Só salva pares, sem alterar o Discord."""
    estado = p.vinculo.onboarding
    x, y = item.dados, perguntas_livres(p)[alvo].dados
    if p.origem.id != p.vinculo.a:
        x, y = y, x
    estado["pares"][x["id"]] = y["id"]
    estado["opcoes"][x["id"]] = _unir(x["options"], y["options"])
    for lado, q in ((p.vinculo.a, x), (p.vinculo.b, y)):
        estado["bases"][lado]["perguntas"][q["id"]] = _conteudo(q)


def traduzir_opcao(op, mapa, destino):
    dados = dict(op)
    for campo in ("channel_ids", "role_ids"):
        dados[campo] = sorted(mapa.get(k, k) for k in op[campo])
    if op["emoji_id"]:
        chave = mapa.get(op["emoji_id"], op["emoji_id"])
        dados["emoji_id"] = chave
        if chave in destino.itens:
            dados["emoji_name"] = destino.itens[chave].nome
            dados["emoji_animated"] = destino.itens[chave].animado
    return dados


def _intercalar(atuais, desejados, vinculados):
    """Mantém itens exclusivos nas suas vagas e insere os novos junto aos pares."""
    fila = iter([x for x in desejados if x["id"] in vinculados])
    resultado = [next(fila) if x["id"] in vinculados else x for x in atuais]
    _inserir(resultado, desejados)
    return resultado


def _inserir(resultado, desejados):
    # Um vizinho já presente serve de referência mesmo sem enviar a ordem.
    proximo = len(resultado)
    for item in reversed(desejados):
        indices = {x["id"]: i for i, x in enumerate(resultado)}
        if item["id"] in indices:
            proximo = indices[item["id"]]
        else:
            resultado.insert(proximo, item)


def opcoes_destino(p, q, outro, pares, adiar=frozenset()):
    atuais = outro["options"] if outro else []
    existentes = por_id(atuais)
    desejadas = []
    for o in q["options"]:
        alvo = pares.get(o["id"])
        novo = traduzir_opcao(o, p.mapa, p.destino)
        novo["id"] = alvo if alvo in existentes else "+" + o["id"]
        if o["emoji_id"] in adiar:
            # Manter o ícone local de uma resposta existente. Uma nova pode ficar sem ícone.
            anterior = existentes.get(alvo, {})
            novo.update(
                emoji_id=anterior.get("emoji_id"),
                emoji_name=anterior.get("emoji_name"),
                emoji_animated=anterior.get("emoji_animated", False),
            )
        desejadas.append(novo)
    vinculados = set(pares.values())
    remover = vinculados - set(por_id(desejadas))
    manter = [o for o in atuais if o["id"] not in remover]
    return _intercalar(manter, desejadas, vinculados), [o for o in atuais if o["id"] in remover]


def _opcionais(p, m, pares):
    if not p.completo or "options" not in m.campos:
        return frozenset()
    faltam = frozenset(
        o["emoji_id"]
        for o in m.item.dados["options"]
        if o["emoji_id"] and p.mapa.get(o["emoji_id"]) not in p.destino.itens
    )
    if faltam and m.campos == ("options",) and not m.remocoes:
        antes = por_id(p.destino.onboarding["prompts"])[m.alvo]
        adaptadas, _ = opcoes_destino(p, m.item.dados, antes, pares, faltam)
        # Se só faltam os ícones, não repetir um PUT que não mudaria nada.
        if [_valor(o) for o in adaptadas] == [_valor(o) for o in antes["options"]]:
            return frozenset()
    return faltam


def _permissao(servidor):
    permissoes = discord.Permissions(servidor.permissoes)
    return permissoes.manage_guild and permissoes.manage_roles


def _traduzir_canais(p, canais):
    return sorted(p.mapa.get(k, k) for k in canais)


def _revisar_opcoes(p, opcoes, antigas):
    """Uma resposta não pode conceder poderes de moderação sem revisão."""
    inverso = _inverter(p.mapa)
    for op in opcoes:
        antes = antigas.get(op["id"], {})
        anterior = antes.get("emoji_id")
        if anterior and anterior != op["emoji_id"] and (not op["emoji_id"] or anterior not in inverso):
            return "Confira a troca do emoji personalizado da resposta."
        cargos, canais = set(op["role_ids"]), set(op["channel_ids"])
        anteriores = set(antes.get("role_ids", ()))
        if not p.completo and (cargos != anteriores or canais != set(antes.get("channel_ids", ()))):
            return "Confira os cargos e canais das respostas."
        for chave in cargos - anteriores:
            lados = (p.destino.itens.get(chave), p.origem.itens.get(inverso.get(chave, chave)))
            if any(c and int(c.dados.get("permissions", 0)) & PODERES_SENSIVEIS for c in lados):
                return "Uma resposta concede um cargo com poderes de moderação. Confira o acesso."
    return ""


def ordem_comum(origem, destino, pares):
    comuns = set(destino).intersection(pares.values())
    alvo = [pares[k] for k in origem if pares.get(k) in comuns]
    comuns = set(alvo)
    return [k for k in destino if k in comuns], alvo


def comparar(p, Mudanca):
    a, b = p.origem.onboarding, p.destino.onboarding
    estado = p.vinculo.onboarding
    geral = Item("onboarding", {"name": "Configurações gerais"})
    if a is None or b is None:
        erro = p.origem.erro_onboarding or p.destino.erro_onboarding
        if not erro and (
            estado or any(c and (c["enabled"] or c["prompts"] or c["default_channel_ids"]) for c in (a, b))
        ):
            erro = "Ative Comunidade no destino." if b is None else "A origem não tem Comunidade ativa."
        if erro:
            yield Mudanca("local", "onboarding", None, geral, bloqueio=erro)
        return
    if not estado:
        # Uma leitura anterior falhou. Não inventar pares durante uma retomada.
        yield Mudanca(
            "local", "onboarding", None, geral, bloqueio="Atualize a prévia para comparar as perguntas."
        )
        return

    pares, opcoes = mapas(p)

    def preparar(m):
        if m.aplicavel:
            m.emojis_opcionais = _opcionais(p, m, opcoes.get(m.item.dados.get("id"), {}))
            if not _permissao(p.destino):
                m.bloqueio = PERMISSAO
            elif ausentes := sorted(
                k for k in p.obrigatorios(m) if k not in p.origem.itens or p.origem.itens[k].gerido
            ):
                m.bloqueio = _ausencia(m, ausentes[0])
            elif "onboarding" in p.vinculo.pendentes:
                m.aviso = "A tentativa anterior ficou sem confirmação. Confira o destino."
        return m

    base = estado["bases"][p.destino.id]
    campos = tuple(
        k for k in CONFIG if (a[k] if k != "default_channel_ids" else _traduzir_canais(p, a[k])) != b[k]
    )
    if campos:
        geral.dados.update({k: a[k] for k in CONFIG})
        aviso = "" if p.completo else "Confira o acesso de novos membros."
        if any(b[k] != base["config"][k] for k in campos):
            aviso = "As configurações do destino também mudaram."
        elif b["enabled"] and not a["enabled"]:
            aviso = "O onboarding será desativado no destino."
        elif set(b["default_channel_ids"]) - set(_traduzir_canais(p, a["default_channel_ids"])):
            aviso = "Alguns canais deixarão de ser padrão no destino."
        yield preparar(Mudanca("editar", "onboarding", None, geral, campos, aviso))

    esquerda, direita = por_id(a["prompts"]), por_id(b["prompts"])
    livres = set(direita) - set(pares.values())
    for chave, q in esquerda.items():
        alvo = pares.get(chave)
        outro = direita.get(alvo)
        item = Item("pergunta", dict(q, name=q["title"]))
        if not outro:
            aviso = ""
            if alvo:
                aviso = "A pergunta foi apagada no destino. Confira antes de recriar."
            elif any(x["title"].casefold() == q["title"].casefold() for x in direita.values()):
                aviso = "Já existe uma pergunta com esse título. Confira antes de criar outra."
            elif livres:
                aviso = "Há perguntas sem vínculo no destino. Confira se alguma corresponde a esta."
            else:
                aviso = _revisar_opcoes(p, [traduzir_opcao(o, p.mapa, p.destino) for o in q["options"]], {})
            yield preparar(Mudanca("criar", "pergunta:" + chave, alvo, item, CAMPOS, aviso))
            continue

        op_pares = opcoes.get(chave, {})
        novas, retiradas = opcoes_destino(p, q, outro, op_pares)
        atual = _conteudo(outro)
        desejada = _conteudo(dict(q, options=novas))
        campos = tuple(k for k in CAMPOS if atual[k] != desejada[k])
        # Uma opção excluída e recriada com o mesmo nome tem outro ID.
        # O usuário ainda precisa aprovar a substituição e refazer o vínculo.
        if retiradas and "options" not in campos:
            campos += ("options",)
        if not campos:
            continue
        aviso = ""
        if retiradas:
            aviso = "Esta edição remove opções. Confira antes de incluir."
        elif any(atual[k] != base["perguntas"].get(alvo, {}).get(k) for k in campos):
            aviso = "A pergunta também mudou no destino."
        elif "options" in campos:
            antigas = por_id(outro["options"])
            if any(op_pares.get(o["id"]) and op_pares[o["id"]] not in antigas for o in q["options"]):
                aviso = "Uma opção foi apagada no destino. Confira antes de recriar."
            elif any(
                o["id"].startswith("+")
                and any(
                    a["title"].strip().casefold() == o["title"].strip().casefold() for a in antigas.values()
                )
                for o in novas
            ):
                aviso = "Há opções com o mesmo nome no destino. Confira antes de incluir."
            else:
                aviso = _revisar_opcoes(p, novas, antigas)
        yield preparar(
            Mudanca(
                "editar",
                "pergunta:" + chave,
                alvo,
                item,
                campos,
                aviso,
                remocoes=tuple(o["title"] for o in retiradas),
            )
        )

    inverso = _inverter(pares)
    for alvo, outro in direita.items():
        if alvo in inverso and inverso[alvo] in esquerda:
            continue
        item = Item("pergunta", dict(outro, name=outro["title"]))
        if alvo in inverso:
            aviso = "O destino também foi editado." if base["perguntas"].get(alvo) != _conteudo(outro) else ""
            yield preparar(Mudanca("excluir", "pergunta:" + inverso[alvo], alvo, item, aviso=aviso))
        else:
            yield Mudanca("local", "local:" + alvo, alvo, item)
    atual, desejada = ordem_comum(esquerda, direita, pares)
    if atual != desejada:
        antes = [k for k in base["ordem"] if k in atual]
        aviso = "A ordem também mudou no destino." if antes != atual else ""
        item = Item("onboarding", {"name": "Ordem das perguntas", "atual": atual, "desejada": desejada})
        yield preparar(Mudanca("ordenar", "perguntas", None, item, aviso=aviso))


def preparar_envio(p, escolhidas, adiar=frozenset()):
    """Parte do destino confirmado. Só modifica os itens selecionados."""
    a, b = p.origem.onboarding, p.destino.onboarding
    nova = deepcopy(b)
    perguntas = por_id(nova["prompts"])
    pares, opcoes = mapas(p)
    campos = set()
    ordenar = False
    for m in escolhidas:
        if not m.aplicavel or not pertence(m):
            raise Aviso(MUDOU)
        if any(p.mapa.get(k) not in p.destino.itens for k in requisitos(m) - (m.emojis_opcionais & adiar)):
            raise Aviso("Inclua os canais, cargos e emojis da pergunta.")
        if m.chave == "onboarding":
            for k in m.campos:
                nova[k] = _traduzir_canais(p, a[k]) if k == "default_channel_ids" else a[k]
            campos.update(m.campos)
            continue
        campos.add("prompts")
        if m.acao == "ordenar":
            ordenar = True
            continue
        if m.acao == "excluir":
            perguntas.pop(m.alvo)
            continue
        q = m.item.dados
        atual = perguntas.get(m.alvo)
        chave = m.alvo if atual else "+" + q["id"]
        if not atual:
            pares[q["id"]] = chave
        editada = dict(atual or {"id": chave})
        for k in m.campos:
            if k == "options":
                options, removidas = opcoes_destino(
                    p, q, atual, opcoes.get(q["id"], {}), m.emojis_opcionais & adiar
                )
                if tuple(o["title"] for o in removidas) != m.remocoes:
                    raise Aviso(MUDOU)
                editada[k] = options
            else:
                editada[k] = q[k]
        perguntas[chave] = editada

    if "prompts" in campos:
        atuais = [perguntas[k] for k in perguntas if not k.startswith("+")]
        desejadas = [perguntas[pares[x["id"]]] for x in a["prompts"] if pares.get(x["id"]) in perguntas]
        if ordenar:
            comuns = {q["id"] for q in desejadas if not q["id"].startswith("+")}
            atuais = _intercalar(atuais, desejadas, comuns)
        else:
            _inserir(atuais, desejadas)
        nova["prompts"] = atuais
    return nova, campos


def envio(nova, campos):
    dados = {k: deepcopy(nova[k]) for k in campos}
    # IDs locais nas perguntas e respostas existentes. Para uma pergunta
    # nova, o índice temporário segue o formato de Guild.edit_onboarding.
    usados = {q["id"] for q in nova["prompts"]}
    temp = 0
    for q in dados.get("prompts", []):
        if q["id"].startswith("+"):
            while str(temp) in usados:
                temp += 1
            q["id"] = temp
            temp += 1
        for op in q["options"]:
            if op["id"].startswith("+"):
                op.pop("id")
            if not op["emoji_id"]:
                op.pop("emoji_animated")
                op.pop("emoji_id")
                if not op["emoji_name"]:
                    op.pop("emoji_name")
    return dados


def conferir(esperada, recebida):
    # IDs temporários podem ser substituídos. A ordem das listas é significativa.
    if any(esperada[k] != recebida[k] for k in CONFIG) or (
        [_conteudo(q) for q in esperada["prompts"]] != [_conteudo(q) for q in recebida["prompts"]]
    ):
        raise Aviso(INCOMPLETO)

    def validar_ids(antes, depois):
        ids = set(por_id(antes))
        for x, y in zip(antes, depois):
            if y["id"] in ids and y["id"] != x["id"]:
                raise Aviso(INCOMPLETO)

    validar_ids(esperada["prompts"], recebida["prompts"])
    for q, r in zip(esperada["prompts"], recebida["prompts"]):
        validar_ids(q["options"], r["options"])


def _selo_origem(p):
    bruto = json.dumps((p.origem.onboarding, mapas(p)), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(bruto.encode()).hexdigest()


def iniciar_envio(p, lote, grupo, esperada, campos):
    """Permite reconhecer o resultado depois de uma queda sem repetir o PUT."""
    p.vinculo.pendentes["onboarding"] = lote
    p.vinculo.onboarding["confirmacao"] = {
        "origem": p.origem.id,
        "selo": _selo_origem(p),
        "itens": [
            (
                m.acao,
                m.chave,
                m.alvo,
                tuple(k for k in m.campos if k in campos) if m.chave == "onboarding" else m.campos,
            )
            for m in grupo
        ],
        "esperada": esperada,
    }


def encerrar_envio(p):
    p.vinculo.onboarding.pop("confirmacao", None)
    p.vinculo.pendentes.pop("onboarding", None)


def recuperar(p):
    registro = p.vinculo.onboarding["confirmacao"]
    if registro["origem"] != p.origem.id or registro["selo"] != _selo_origem(p):
        return False
    try:
        conferir(registro["esperada"], p.destino.onboarding)
    except Aviso:
        return False
    registrar(p, p.destino.onboarding)
    return True


def registrar(p, recebida):
    """Reconcilia IDs após a leitura, incluindo os de itens mantidos pelo Discord."""
    estado = p.vinculo.onboarding
    esperada = estado["confirmacao"]["esperada"]
    escolhidas = estado["confirmacao"]["itens"]
    pares, opcoes = mapas(p)
    antes, depois = (estado["bases"][s.id] for s in (p.origem, p.destino))
    origem = por_id(p.origem.onboarding["prompts"])
    renomes = {x["id"]: y["id"] for x, y in zip(esperada["prompts"], recebida["prompts"])}
    escolhas = {
        x["id"]: {o["id"]: r["id"] for o, r in zip(x["options"], y["options"])}
        for x, y in zip(esperada["prompts"], recebida["prompts"])
    }
    atualizar = set()
    for acao, item, alvo, campos in escolhidas:
        if item == "onboarding":
            for campo in campos:
                antes["config"][campo] = p.origem.onboarding[campo]
                depois["config"][campo] = recebida[campo]
        elif acao == "excluir":
            chave = item.split(":", 1)[1]
            pares.pop(chave, None)
            opcoes.pop(chave, None)
            antes["perguntas"].pop(chave, None)
            depois["perguntas"].pop(alvo, None)
        elif item.startswith("pergunta:"):
            chave = item.split(":", 1)[1]
            atualizar.add(chave)
            if acao == "criar":
                pares[chave] = "+" + chave
                opcoes[chave] = {}
            if "options" in campos:
                antigos = opcoes.get(chave, {})
                ids = escolhas[pares[chave]]
                opcoes[chave] = {
                    o["id"]: antigos[o["id"]] if antigos.get(o["id"]) in ids else "+" + o["id"]
                    for o in origem[chave]["options"]
                }

    destino = por_id(recebida["prompts"])
    depois["perguntas"] = {renomes.get(k, k): v for k, v in depois["perguntas"].items()}
    for k, v in pares.items():
        if v not in renomes:
            continue
        opcoes[k] = {i: escolhas[v].get(j, j) for i, j in opcoes.get(k, {}).items()}
        if k in atualizar:
            antes["perguntas"][k] = _conteudo(origem[k])
            depois["perguntas"][renomes[v]] = _conteudo(destino[renomes[v]])
    pares = {k: renomes.get(v, v) for k, v in pares.items()}
    if any(acao in ("ordenar", "criar", "excluir") for acao, *_ in escolhidas):
        antes["ordem"], depois["ordem"] = list(origem), list(destino)
    else:
        depois["ordem"] = [renomes.get(k, k) for k in depois["ordem"]]
    if p.origem.id == p.vinculo.a:
        estado["pares"], estado["opcoes"] = pares, opcoes
    else:
        estado["pares"] = _inverter(pares)
        estado["opcoes"] = {v: _inverter(opcoes.get(k, {})) for k, v in pares.items()}
    p.destino.onboarding = recebida
    encerrar_envio(p)


def _pode_falar(servidor, chave):
    canal = servidor.itens.get(chave)
    if not canal or canal.tipo != "canal":
        return False
    permissoes = int(servidor.itens[servidor.id].dados["permissions"])
    for regra in canal.dados["permission_overwrites"]:
        if regra["id"] == servidor.id:
            permissoes = (permissoes & ~int(regra["deny"])) | int(regra["allow"])
    flags = discord.Permissions(permissoes)
    return flags.administrator or (flags.view_channel and flags.send_messages)


def validar(destino, nova, campos, *, plano=None):
    if not _permissao(destino):
        raise Aviso(PERMISSAO)
    if not nova["enabled"] or (not campos.intersection(CONFIG) and nova["mode"] == 0):
        return ""
    canais = set(nova["default_channel_ids"])
    if nova["mode"] == 1:
        for q in nova["prompts"]:
            for o in q["options"]:
                canais.update(o["channel_ids"])
    abertos = sum(_pode_falar(destino, k) for k in canais)
    faltou_obrigatoria = False
    if plano and plano.completo and "enabled" in campos:
        pares, _ = mapas(plano)
        presentes = {q["id"] for q in nova["prompts"] if q["required"] and q["in_onboarding"]}
        faltou_obrigatoria = any(
            q["required"]
            and q["in_onboarding"]
            and pares.get(q["id"]) not in presentes
            and "+" + q["id"] not in presentes
            for q in plano.origem.onboarding["prompts"]
        )
    if faltou_obrigatoria:
        motivo = "Falta uma pergunta obrigatória da entrada. Confira o filtro Onboarding."
    elif len(canais) < 7:
        motivo = f"Para ativar, inclua pelo menos 7 canais válidos. Há {len(canais)}."
    elif abertos < 5:
        motivo = f"O @everyone precisa ver e escrever em 5 canais. Há {abertos} com esse acesso."
    else:
        return ""
    # Nunca desativar um onboarding já ativo nem reenviar o que não mudou.
    if (
        not plano
        or not plano.completo
        or destino.onboarding["enabled"]
        or "enabled" not in campos
        or len(campos) == 1
    ):
        raise Aviso(motivo)
    campos.remove("enabled")
    nova["enabled"] = False
    return motivo
