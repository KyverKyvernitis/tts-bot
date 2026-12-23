from __future__ import annotations

import math
import time
from collections import Counter
from textwrap import wrap

import discord
from discord import ui

from .. import _progress_bar
from . import emojis, foruns, onboarding
from .comparacao import grupo_ordem, ordenados, traduzir
from .hierarquia import EMPATE_MANTIDO, EMPATE_RECUSADO, faixa_cargos, pares_ordenaveis
from .inventario import CANAIS, url_midia
from .lote import FILAS, fila

AZUL = 0x737CF7
VERDE = 0x33B580
AMBAR = 0xE4A451
VERMELHO = 0xD34558
NEUTRO = 0x767E91
GRUPOS = {
    "todas": ("Todas as mudanças", "📋"),
    "criar": ("Criações", "➕"),
    "editar": ("Edições", "✏️"),
    "ordenar": ("Posições", "↕️"),
    "excluir": ("Exclusões", "🗑️"),
    "revisar": ("Revisar", "⚠️"),
    "pendente": ("Indisponíveis", "🔒"),
    "local": ("Só no destino", "📌"),
}
ACOES = {
    "criar": "Criar",
    "editar": "Editar",
    "ordenar": "Organizar",
    "excluir": "Excluir",
    "local": "Só no destino",
}
TIPOS = {
    "cargo": "Cargo",
    "emoji": "Emoji",
    "som": "Som",
    "servidor": "Servidor",
    "topico": "Tópico",
    "pergunta": "Pergunta",
    "onboarding": "Onboarding",
}
CAMPOS = {
    "title": "Título",
    "type": "Formato",
    "single_select": "Respostas",
    "required": "Obrigatória",
    "in_onboarding": "Exibição",
    "options": "Opções",
    "default_channel_ids": "Canais padrão",
    "mode": "Modo",
    "enabled": "Ativado",
    "name": "Nome",
    "icon": "Ícone",
    "banner": "Banner",
    "description": "Descrição",
    "colors": "Cor",
    "hoist": "Destaque",
    "mentionable": "Mencionável",
    "unicode_emoji": "Emoji",
    "permissions": "Permissões",
    "permission_overwrites": "Acesso",
    "parent_id": "Categoria",
    "topic": "Assunto",
    "nsfw": "Restrição de idade",
    "rate_limit_per_user": "Modo lento",
    "bitrate": "Taxa de bits",
    "user_limit": "Limite de pessoas",
    "rtc_region": "Região",
    "video_quality_mode": "Qualidade do vídeo",
    "default_thread_rate_limit_per_user": "Intervalo entre publicações",
    "default_sort_order": "Ordem das publicações",
    "default_forum_layout": "Layout do fórum",
    "available_tags": "Etiquetas do fórum",
    "applied_tags": "Etiquetas do tópico",
    "auto_archive_duration": "Arquivar após",
    "archived": "Arquivado",
    "locked": "Trancado",
    "roles": "Cargos permitidos",
    "volume": "Volume",
    "emoji_id": "Emoji do servidor",
    "emoji_name": "Emoji",
}
PERMISSOES = {
    "administrator": "Administrador",
    "view_channel": "Ver canais",
    "read_messages": "Ver canais",
    "send_messages": "Enviar mensagens",
    "connect": "Conectar",
    "speak": "Falar",
    "manage_channels": "Gerenciar canais",
    "manage_roles": "Gerenciar cargos",
    "manage_guild": "Gerenciar servidor",
    "manage_messages": "Gerenciar mensagens",
    "ban_members": "Banir",
    "kick_members": "Expulsar",
    "attach_files": "Anexar arquivos",
    "read_message_history": "Ler histórico",
    "mention_everyone": "Mencionar todos",
    "manage_webhooks": "Gerenciar webhooks",
    "moderate_members": "Moderar membros",
    "manage_expressions": "Gerenciar expressões",
    "view_audit_log": "Ver auditoria",
    "add_reactions": "Adicionar reações",
    "create_instant_invite": "Criar convite",
    "priority_speaker": "Voz prioritária",
    "stream": "Transmitir",
    "send_tts_messages": "Enviar TTS",
    "embed_links": "Inserir links",
    "external_emojis": "Usar emojis externos",
    "view_guild_insights": "Ver estatísticas",
    "mute_members": "Silenciar membros",
    "deafen_members": "Ensurdecer membros",
    "move_members": "Mover membros",
    "use_voice_activation": "Atividade de voz",
    "change_nickname": "Alterar apelido",
    "manage_nicknames": "Gerenciar apelidos",
    "use_application_commands": "Usar comandos",
    "request_to_speak": "Pedir para falar",
    "manage_events": "Gerenciar eventos",
    "manage_threads": "Gerenciar tópicos",
    "create_public_threads": "Criar tópicos públicos",
    "create_private_threads": "Criar tópicos privados",
    "external_stickers": "Usar figurinhas externas",
    "send_messages_in_threads": "Enviar em tópicos",
    "use_embedded_activities": "Usar atividades",
    "view_creator_monetization_analytics": "Ver monetização",
    "use_soundboard": "Usar painel de sons",
    "create_expressions": "Criar expressões",
    "create_events": "Criar eventos",
    "use_external_sounds": "Usar sons externos",
    "send_voice_messages": "Enviar áudios",
    "set_voice_channel_status": "Definir status de voz",
    "send_polls": "Criar enquetes",
    "use_external_apps": "Usar apps externos",
    "pin_messages": "Fixar mensagens",
    "bypass_slowmode": "Ignorar modo lento",
}


def curto(valor, limite=64):
    texto = " ".join(str(valor).split()).replace("`", "ʼ")
    return texto if len(texto) <= limite else texto[: limite - 1] + "…"


def codigo(valor, limite=64):
    return f"`{curto(valor, limite)}`"


def rotulo(item):
    return CANAIS.get(item.canal) or TIPOS.get(item.tipo, "Canais")


def nome(item):
    prefixo = "#" if item.canal in (0, 5, 15, 16) else "@" if item.tipo == "cargo" else ""
    return prefixo + item.nome.lstrip("@") if prefixo else item.nome


def cartao(titulo, texto, cor=AZUL):
    vista = ui.LayoutView(timeout=None)
    vista.add_item(ui.Container(ui.TextDisplay(f"## {titulo}\n{texto}"), accent_color=cor))
    return vista


def servidor(s, legenda):
    texto = ui.TextDisplay(f"-# {legenda}  ·  {s.id}\n**{discord.utils.escape_markdown(curto(s.nome, 55))}**")
    icone = url_midia(s.id, "perfil", s.itens["perfil"])
    if icone:
        return ui.Section(texto, accessory=ui.Thumbnail(icone, description=legenda))
    return texto


def cabecalho(plano, titulo):
    return [
        ui.TextDisplay("## " + titulo),
        servidor(plano.origem, "Origem ↓"),
        servidor(plano.destino, "Destino"),
        ui.Separator(),
    ]


def resumo(plano):
    contagem = Counter(m.grupo for m in plano.mudancas)
    if not contagem:
        if plano.so_estrutura:
            return "A estrutura vinculada já está em dia."
        if plano.origem.foruns_incompletos or plano.destino.foruns_incompletos:
            return "Alguns fóruns ficaram com a leitura incompleta. Confira a prévia."
        return "Os itens vinculados já estão em dia."
    linhas = []
    for grupo, (texto, icone) in GRUPOS.items():
        if contagem[grupo]:
            linhas.append(f"{icone} {texto} **{contagem[grupo]}**")
    return "　".join(linhas)


def resumo_acessos(plano, selecao, *, final=False):
    incluidos = plano.acessos & selecao
    linhas = [f"**Permissões**  ·  {len(incluidos)}/{len(plano.acessos)}"]
    itens = [plano.mudancas[i] for i in incluidos]
    if plano.completo and (total := sum(plano.individuais_a_remover(m) for m in itens)):
        linhas.append(f"**Exceções individuais a remover · {total}**")
        if final:
            linhas.append("-# Pessoas e bots passam a usar os cargos. O acesso pode aumentar ou diminuir.")
    if plano.acessos_vazios:
        linhas.append("-# A origem parece estar sem acessos configurados. Confira antes de enviar.")
    if final:
        qtd = Counter(m.item.tipo for m in itens)
        if qtd:
            linhas.append(
                f"Cargos **{qtd['cargo']}**  ·  Categorias **{qtd['categoria']}**  ·  Canais **{qtd['canal']}**"
            )
        if any(m.chave == plano.origem.id for m in itens):
            linhas.append("**Inclui as permissões de @everyone.**")
        if any(m.alvo in plano.destino.itens and plano.destino.itens[m.alvo].cargos_locais for m in itens):
            linhas.append("-# As regras dos cargos de integração do destino serão mantidas.")
        if any(
            "permission_overwrites" in m.campos and plano.origem.itens[m.chave].individuais for m in itens
        ):
            linhas.append("-# As permissões individuais da origem não serão copiadas.")
    if faltam := len(plano.acessos - incluidos):
        linhas.append(f"-# {faltam} fora da seleção · Veja o filtro Permissões.")
    return "\n".join(linhas)


def resumo_onboarding(p, selecao):
    alteracoes = {i for i in p.onboarding if p.mudancas[i].acao != "local" or p.mudancas[i].bloqueio}
    if not alteracoes:
        return ""
    incluidos = alteracoes & selecao
    partes = [f"**Onboarding**  ·  {len(incluidos)}/{len(alteracoes)}"]
    antes = p.destino.onboarding
    config = next((i for i in alteracoes if p.mudancas[i].chave == "onboarding"), None)
    if config is not None and "default_channel_ids" in p.mudancas[config].campos:
        total = len(p.origem.onboarding["default_channel_ids"])
        status = (
            f"{len(antes['default_channel_ids'])} → {total}" if config in incluidos else "fora da seleção"
        )
        partes.append("Canais padrão **" + status + "**")
    if config in incluidos and "enabled" in p.mudancas[config].campos:
        partes.append("Ativar" if p.origem.onboarding["enabled"] else "Desativar")
    linhas = ["  ·  ".join(partes)]
    if adiados := onboarding.emojis_ausentes((p.mudancas[i] for i in incluidos), p.disponiveis(selecao)):
        linhas.append(f"-# Emojis de respostas que ficarão pendentes · {len(adiados)}")
    if pendentes := alteracoes - incluidos:
        motivo = ""
        for i in sorted(pendentes):
            m = p.mudancas[i]
            if m.bloqueio:
                motivo = m.bloqueio
                break
            if (dep := p.requisito_pendente(m, selecao)) is not None:
                motivo = motivo_dependencia(p.mudancas[dep])
                break
        linhas.append("-# " + (motivo or "Veja os itens fora da seleção no filtro Onboarding."))
    return "\n".join(linhas)


def previa_emojis(plano, selecao=None):
    novas = {i: emojis.tipo(m.item) for i, m in enumerate(plano.mudancas) if m.aplicavel and emojis.novo(m)}
    if not novas:
        return None
    totais = Counter(novas.values())
    incluir = Counter(k for i, k in novas.items() if selecao is None or i in selecao)
    vagas = emojis.vagas(plano.destino)
    linhas = ["**Novos emojis**" if selecao is None else "**Novos emojis**  ·  seleção / total"]
    for tipo, nome_tipo in emojis.TIPOS.items():
        if not totais[tipo]:
            continue
        n = vagas.get(tipo)
        quantidade = f"{incluir[tipo]}/{totais[tipo]}" if selecao is not None else str(totais[tipo])
        texto = f"{nome_tipo}  ·  **{quantidade}**"
        if n is not None:
            texto += f"  ·  {n} {'vaga' if n == 1 else 'vagas'}"
            if selecao is not None and incluir[tipo] > n:
                texto += f"  ·  retire **{incluir[tipo] - n}**"
            elif totais[tipo] > n:
                texto += f"  ·  **{totais[tipo] - n}** sem vaga"
        linhas.append(texto)
    if plano.espera_emojis > time.time() and incluir:
        quando = math.ceil(plano.espera_emojis)
        linhas.append(f"-# ⏳ Próxima tentativa <t:{quando}:R>  ·  <t:{quando}:T>")
    elif selecao is not None and sum(incluir.values()) > 1:
        linhas.append("-# Se o Discord pausar os envios, o bot retoma sozinho.")
    return ui.TextDisplay("\n".join(linhas))


def resumo_exclusivos(plano):
    if not plano.cargos_exclusivos:
        return ""
    linha = f"-# Só no destino · {len(plano.cargos_exclusivos)} abaixo dos vinculados"
    if any(plano.destino.itens[k].bot_id for k in plano.cargos_exclusivos):
        linha += "\n-# Bots que descerem podem perder alcance de moderação."
    return linha


def previa_estrutura(plano, selecao):
    linhas = []
    if plano.estrutura and selecao is not None:
        incluidos = len(plano.estrutura & selecao)
        linhas.append(f"**Novos canais e categorias**  ·  {incluidos}/{len(plano.estrutura)}")
    if any(m.bloqueio == foruns.COMUNIDADE for m in plano.mudancas):
        linhas.append("-# " + foruns.COMUNIDADE)
    for lado, s in (("Origem", plano.origem), ("Destino", plano.destino)):
        if s.foruns_incompletos:
            n = len(s.foruns_incompletos)
            linhas.append(
                f"-# {lado} · Leitura incompleta em {n} {'fórum' if n == 1 else 'fóruns'}. Confira o acesso ao histórico."
            )
    criacoes = {i for i in plano.topicos if plano.mudancas[i].acao == "criar"}
    if criacoes:
        total = str(len(criacoes)) if selecao is None else f"{len(criacoes & selecao)}/{len(criacoes)}"
        linhas.append(f"**Novos tópicos de fórum**  ·  {total}")
        if selecao is not None and criacoes & selecao:
            linhas.append("-# O bot publica uma abertura sem menções. O histórico fica na origem.")
    sons = {i for i, m in enumerate(plano.mudancas) if m.aplicavel and emojis.novo_som(m)}
    if sons:
        n = emojis.vagas_sons(plano.destino)
        quantidade = str(len(sons)) if selecao is None else f"{len(sons & selecao)}/{len(sons)}"
        linha = f"**Novos sons**  ·  {quantidade}"
        if n is not None:
            linha += f"  ·  {n} {'vaga' if n == 1 else 'vagas'}"
            if selecao is not None and len(sons & selecao) > n:
                linha += f"  ·  retire **{len(sons & selecao) - n}**"
            elif len(sons) > n:
                linha += f"  ·  **{len(sons) - n}** sem vaga"
        linhas.append(linha)
    if fixos := len(plano.cargos_protegidos) + len(plano.exclusivos_protegidos):
        linhas.append(f"-# Fora do alcance da Osaka · {fixos}")
    if selecao is None:
        return ui.TextDisplay("\n".join(linhas)) if linhas else None
    ordem = plano.ordem_cargos
    if ordem is not None and plano.mudancas[ordem].aplicavel:
        estado = "incluída" if ordem in selecao else "fora da seleção"
        linhas.append(f"**Ordem dos cargos**  ·  {estado}")
        bots = len(plano.bots.keys() - set(plano.cargos_protegidos))
        bots += sum(bool(plano.destino.itens[k].bot_id) for k in plano.cargos_exclusivos)
        if bots:
            linhas.append(f"-# Cargos de bots · {bots} na ordenação")
        if ordem in selecao and (resumo := resumo_exclusivos(plano)):
            linhas.append(resumo)
    adaptacoes = [plano.adaptacoes(plano.mudancas[i]) for i in selecao]
    adaptados = sum(bool(a & {"colors", "icon", "unicode_emoji"}) for a in adaptacoes)
    if adaptados:
        linhas.append(f"-# Cargos com visual adaptado ao destino · {adaptados}")
    if taxas := sum("bitrate" in a for a in adaptacoes):
        linhas.append(f"-# Canais com taxa de bits ajustada ao limite do destino · {taxas}")
    pendentes = len(plano.assuntos_pendentes(selecao))
    if pendentes:
        linhas.append(f"-# Canais que serão criados sem o assunto por enquanto · {pendentes}")
    return ui.TextDisplay("\n".join(linhas)) if linhas else None


def motivo_dependencia(m):
    alvo = codigo(nome(m.item), 34)
    if m.bloqueio:
        return f"{alvo} indisponível"
    if m.aviso:
        return f"revise {alvo}"
    return f"falta incluir {alvo}"


def linha(plano, m):
    antes = plano.destino.itens.get(m.alvo)
    if m.acao == "ordenar":
        return m.item.nome
    if m.acao == "editar" and "name" in m.campos:
        extra = f" · +{len(m.campos) - 1}" if len(m.campos) > 1 else ""
        return f"{codigo(nome(antes), 28)} → {codigo(nome(m.item), 28)}" + extra
    if m.acao == "editar" and m.campos == ("parent_id",):
        pai = plano.origem.itens.get(m.dados["parent_id"])
        return f"{codigo(nome(m.item), 28)} → {codigo(pai.nome if pai else 'Sem categoria', 28)}"
    extra = ""
    if m.acao == "editar":
        extra = " · " + curto(", ".join(CAMPOS[c] for c in m.campos), 42)
    elif m.item.dados.get("parent_id"):
        lado = plano.destino if m.acao in ("local", "excluir") else plano.origem
        pai = lado.itens.get(m.item.dados["parent_id"])
        if pai:
            extra = " · " + codigo(pai.nome, 28)
    elif m.item.tipo == "som":
        extra = f" · {m.item.dados['volume']:.0%}"
    return codigo(nome(m.item), 38) + extra


def _permissoes(numero):
    permissoes = discord.Permissions(int(numero))
    return ", ".join(PERMISSOES.get(k, k.replace("_", " ")) for k, v in permissoes if v) or "Nenhuma"


def _valor(campo, valor, lado):
    if valor is None:
        return "Nenhum"
    if isinstance(valor, bool):
        return "Sim" if valor else "Não"
    if campo == "volume":
        return f"{valor:.0%}"
    if campo in ("icon", "banner"):
        return "Imagem"
    if campo in ("parent_id", "emoji_id"):
        return nome(lado.itens[valor]) if valor in lado.itens else valor
    if campo == "roles":
        return ", ".join(nome(lado.itens[k]) for k in valor if k in lado.itens) or "Todos"
    if campo == "applied_tags":
        return ", ".join(valor) or "Nenhuma"
    if campo == "available_tags":
        return ", ".join(e["name"] for e in valor) or "Nenhuma"
    if campo == "auto_archive_duration":
        return f"{valor} min"
    if campo == "colors":
        return " · ".join(f"#{cor:06X}" for cor in valor.values() if cor is not None)
    if campo == "permissions":
        return _permissoes(valor)
    if campo == "permission_overwrites":
        regras = []
        for regra in valor:
            chave = regra["id"]
            cargo = lado.itens.get(chave)
            partes = [nome(cargo) if cargo else chave]
            if int(regra["allow"]):
                partes.append("+ " + _permissoes(regra["allow"]))
            if int(regra["deny"]):
                partes.append("− " + _permissoes(regra["deny"]))
            regras.append(" ".join(partes))
        return " · ".join(regras) or "Padrão"
    if campo == "bitrate":
        return f"{valor // 1000} kbps"
    if campo in ("rate_limit_per_user", "default_thread_rate_limit_per_user"):
        return f"{valor} s"
    return str(valor)


def resumo_hierarquia(destino):
    faixa = faixa_cargos(destino)
    if faixa.empatados:
        return f"-# Abaixo do bot · {faixa.abaixo} cargos  ·  {faixa.empatados} com posição repetida"
    return ""


def mudancas_de_ordem(plano):
    if plano.ordem_cargos is None or not plano.mudancas[plano.ordem_cargos].aplicavel:
        return []
    servidor = plano.destino
    desejada = plano.cargos_exclusivos + pares_ordenaveis(plano, servidor)
    atual = ordenados(servidor, desejada)
    return [
        f"{codigo(nome(servidor.itens[a]), 31)} → {codigo(nome(servidor.itens[b]), 31)}"
        for a, b in zip(reversed(atual), reversed(desejada))
        if a != b
    ]


def _ordem(plano, tipo):
    lado = plano.origem
    chaves = [
        chave
        for chave, item in lado.itens.items()
        if (not item.gerido or chave in plano.bots)
        and chave != lado.id
        and (item.tipo == tipo or (tipo == "canal" and item.tipo == "categoria"))
    ]
    grupos = {}
    sequencia = ordenados(lado, chaves)
    if tipo == "cargo":
        sequencia.reverse()
    for chave in sequencia:
        item = lado.itens[chave]
        if tipo == "cargo" and chave in plano.cargos_protegidos:
            continue
        rotulo_cargo = codigo(nome(item), 32)
        if chave in plano.bots:
            rotulo_cargo = codigo(nome(plano.destino.itens[plano.bots[chave]]), 32) + " (bot)"
        grupos.setdefault(grupo_ordem(item), []).append(rotulo_cargo)
    linhas = ["-# Do topo para a base, abaixo do cargo mais alto da Osaka."] if tipo == "cargo" else []
    for (categoria, pai, voz), nomes in grupos.items():
        titulo = "Cargos" if categoria == "cargo" else "Categorias" if categoria == "categoria" else "Canais"
        if pai in lado.itens:
            titulo = codigo(lado.itens[pai].nome, 28)
        if voz:
            titulo += " · voz"
        for i in range(0, len(nomes), 6):
            linhas.append(f"**{titulo}**\n" + " → ".join(nomes[i : i + 6]))
    if tipo == "cargo" and plano.cargos_exclusivos:
        nomes = [codigo(nome(plano.destino.itens[k]), 32) for k in reversed(plano.cargos_exclusivos)]
        for i in range(0, len(nomes), 6):
            linhas.append("**Só no destino**\n" + " → ".join(nomes[i : i + 6]))
    return linhas


def _blocos(campo, texto):
    return [f"**{campo}**\n{codigo(parte, 420)}" for parte in wrap(texto, width=420, break_on_hyphens=False)]


def detalhes(plano, m, pagina):
    if onboarding.pertence(m):
        return _detalhes_onboarding(plano, m, pagina)
    lado = plano.destino if m.acao in ("local", "excluir") else plano.origem
    chave = m.alvo if lado is plano.destino else m.chave
    titulo = f"## {ACOES[m.acao]} · {rotulo(m.item)}"
    if m.acao == "editar" and "name" in m.campos:
        antes = plano.destino.itens[m.alvo]
        titulo += f"\n{codigo(nome(antes), 110)} → {codigo(nome(m.item), 110)}"
    elif m.acao != "ordenar":
        titulo += "\n" + codigo(nome(m.item), 110)
    linhas = []
    if m.acao == "ordenar" and m.chave == "protegidos":
        linhas.extend(codigo(nome(lado.itens[k])) for k in plano.cargos_protegidos)
    elif m.acao == "ordenar":
        linhas.extend(_ordem(plano, m.chave))
    elif chave != "perfil":
        titulo += f"\n-# ID {chave}" + (f" → {m.alvo}" if m.alvo and chave != m.alvo else "")
    if m.bloqueio or m.aviso:
        linhas.append("**" + (m.bloqueio or m.aviso) + "**")
    adaptacoes = plano.adaptacoes(m)
    if adaptacoes & {"icon", "unicode_emoji"}:
        linhas.append("O destino não aceita ícones de cargo. As permissões serão mantidas.")
    if "colors" in adaptacoes:
        linhas.append("O destino aceita apenas a cor principal do cargo.")
    if "bitrate" in adaptacoes:
        linhas.append(f"Taxa ajustada ao destino · {m.item.dados['bitrate'] // 1000} kbps")
    if m.item.tipo == "topico" and m.acao == "criar":
        linhas.append(f"**Abertura do bot**\n{foruns.ABERTURA}\n-# Sem mensagens ou anexos da origem.")
    if m.acao == "excluir" and m.item.canal == 15:
        linhas.append("Apagar este fórum também remove seus tópicos e mensagens.")
    elif m.acao == "excluir":
        linhas.append(
            "As mensagens deste canal também serão apagadas."
            if m.item.tipo == "canal"
            else "A exclusão é permanente."
        )
    if m.acao == "editar":
        antes = plano.destino.itens[m.alvo].dados
        individuais = plano.individuais_a_remover(m)
        if individuais:
            linhas.append(f"**Exceções individuais no destino**  {individuais} → 0")
        for campo in m.campos:
            de = _valor(campo, antes.get(campo), plano.destino)
            para = _valor(campo, m.dados[campo], plano.origem)
            if (
                campo == "permission_overwrites"
                and individuais
                and antes[campo] == traduzir(m.dados, plano.mapa)[campo]
            ):
                linhas.append("Os acessos dos cargos já coincidem.")
                continue
            if campo == "name" or (de == para == "Nenhum"):
                continue
            if len(de) + len(para) > 80:
                linhas.extend(_blocos(CAMPOS[campo] + " · antes", de))
                linhas.extend(_blocos(CAMPOS[campo] + " · depois", para))
            else:
                linhas.append(f"**{CAMPOS[campo]}**  {codigo(de, 80)} → {codigo(para, 80)}")
    if m.acao == "criar":
        if plano.so_estrutura:
            linhas.append("Cargo sem permissões." if m.item.tipo == "cargo" else "Privado para @everyone.")
        for campo, valor in m.dados.items():
            if plano.so_estrutura and campo in ("permissions", "permission_overwrites"):
                continue
            if campo != "name" and valor:
                rotulo_campo = "Fórum" if campo == "parent_id" and m.item.tipo == "topico" else CAMPOS[campo]
                linhas.extend(_blocos(rotulo_campo, _valor(campo, valor, lado)))

    paginas = [titulo]
    for linha_detalhe in linhas:
        if len(paginas[-1]) + len(linha_detalhe) > 950:
            paginas.append(titulo)
        paginas[-1] += "\n" + linha_detalhe
    itens = [ui.TextDisplay(paginas[pagina])]
    galeria = ui.MediaGallery()
    for campo in ("icon", "banner"):
        if campo not in m.campos and not (campo == "icon" and m.item.tipo == "emoji"):
            continue
        if m.acao == "editar":
            url = url_midia(plano.destino.id, m.alvo, plano.destino.itens[m.alvo], campo)
            if url:
                galeria.add_item(media=url, description="Antes · " + CAMPOS[campo])
        url = url_midia(lado.id, chave, m.item, campo)
        if url:
            galeria.add_item(media=url, description=rotulo(m.item) + " · " + curto(m.item.nome))
    if galeria.items:
        itens.append(galeria)
    return itens, len(paginas)


def _barra(lote):
    total = len(lote.itens)
    finalizados = sum(t.estado != "pendente" for t in lote.itens)
    percentual = int(100 * finalizados / total)
    return f"`{_progress_bar(percentual, blocks=10)}`  **{finalizados}/{total}**  ·  {percentual}%"


def progresso(app, privado=False):
    """O cartão público nunca contém nomes de itens ou dados do outro servidor."""
    lote = app.lote
    trabalhando = {fila(p.m): p.m for p in app.ativos.values()}
    aguardando = bool(lote.esperas) and not trabalhando
    titulo = "Aguardando o Discord" if aguardando else "Sincronizando servidores"
    pausa_emojis = aguardando and set(lote.esperas) == {"emoji"}
    if pausa_emojis:
        titulo = "Emojis em pausa"
    cor = AMBAR if aguardando else AZUL
    if lote.cancelado:
        titulo, cor = "Encerrando o push", AMBAR
    itens = [ui.TextDisplay(f"## {titulo}\n{_barra(lote)}")]
    if privado:
        itens.append(servidor(app.plano.destino, "Destino"))
    linhas = []
    for grupo, nome_fila in FILAS.items():
        grupo_itens = [item for item in lote.itens if item.fila == grupo]
        if not grupo_itens:
            continue
        total = len(grupo_itens)
        feitos = sum(item.estado == "feito" for item in grupo_itens)
        falhas = sum(item.estado == "falha" for item in grupo_itens)
        status = f"**{nome_fila}**  ·  {feitos}/{total}"
        if grupo == "cargo" and lote.ordem_cargos and feitos < total:
            ordem = lote.ordem_cargos
            status += f"\n-# Na posição certa · {ordem.certos}/{len(ordem.moveis)}"
        if falhas:
            status += f"  ·  {falhas} com falha"
        if grupo in lote.esperas and not lote.cancelado:
            quando = math.ceil(lote.esperas[grupo])
            status += f"  ·  {total - feitos - falhas} na fila"
            status += f"\n-# ⏳ Retomada automática <t:{quando}:R>  ·  <t:{quando}:T>"
            if privado:
                if grupo == "emoji":
                    tipos = Counter(emojis.tipo(m.item) for m in app.pendentes.values() if emojis.novo(m))
                    if tipos:
                        status += "\n-# " + "  ·  ".join(f"{emojis.TIPOS[k]} {n}" for k, n in tipos.items())
                pendente = next((t for t in grupo_itens if t.estado == "pendente"), None)
                if pendente:
                    status += f"\n-# Na fila · {codigo(pendente.nome, 48)}"
        elif grupo in trabalhando:
            m = trabalhando[grupo]
            if privado:
                status += f"\n-# {ACOES[m.acao]} · {codigo(nome(m.item), 48)}"
            else:
                status += "  ·  em andamento"
        elif total == feitos:
            status = "✓  " + status
        elif feitos + falhas < total and not lote.cancelado:
            status += "  ·  na fila"
        linhas.append(status)
    itens.extend((ui.Separator(), ui.TextDisplay("\n".join(linhas))))
    rodape = "Se cancelar, o que já foi aplicado fica como está."
    if lote.cancelado:
        rodape = "Concluindo apenas os pedidos já enviados."
    elif pausa_emojis:
        rodape = "Aguardando o Discord liberar novos envios. O progresso está salvo."
    elif aguardando:
        rodape = "A sincronização continua automaticamente assim que o Discord liberar."
    elif lote.esperas:
        rodape = "As outras filas continuam enquanto o Discord limita os pedidos."
    itens.append(ui.TextDisplay(f"-# {rodape}"))
    return ui.Container(*itens, accent_color=cor)


def resultado(lote, destino=None):
    privado = destino is not None
    if lote.cancelado:
        cor, titulo = NEUTRO, "Push cancelado"
    elif lote.suspenso:
        cor, titulo = AMBAR, "Progresso salvo"
    elif lote.aviso:
        cor, titulo = AMBAR, "Revise o push"
    elif lote.falhas or lote.onboarding_pendente:
        cor, titulo = AMBAR, "Push com pendências"
    else:
        cor, titulo = VERDE, "Push concluído"
    contagem = Counter(m.acao for m in lote.feitos if m.acao != "ordenar")
    resumo_acoes = "  ·  ".join(f"{GRUPOS[k][1]} {GRUPOS[k][0]} **{n}**" for k, n in contagem.items())
    linhas = [f"## {titulo}"]
    if resumo_acoes:
        linhas.append(resumo_acoes)
    if privado and lote.onboarding_confirmado:
        cfg = lote.onboarding_confirmado
        estado = "ativo" if cfg["ativo"] else "desativado"
        linhas.append(
            f"**Onboarding** · {estado}  ·  Canais padrão **{cfg['canais']}**  ·  Perguntas **{cfg['perguntas']}**"
        )
    if lote.onboarding_pendente:
        linhas.append(
            lote.onboarding_pendente if privado else "Onboarding salvo com pendências. Veja os detalhes."
        )
    if privado and lote.onboarding_fora:
        linhas.append(f"-# Onboarding · {lote.onboarding_fora} fora deste push. Confira o filtro Onboarding.")
    ordens = {m.chave for m in lote.feitos if m.acao == "ordenar"}
    if "canal" in ordens:
        linhas.append("✓ Ordem dos canais e categorias")
    if "perguntas" in ordens:
        linhas.append("✓ Ordem das perguntas conferida")
    ordem = lote.ordem_cargos
    if "cargo" in ordens and ordem and len(ordem.moveis) < 2:
        linhas.append("Sem posições para alterar abaixo da Osaka.")
    elif "cargo" in ordens:
        total = f"  ·  {ordem.certos}/{len(ordem.moveis)}" if ordem else ""
        linhas.append("✓ Ordem dos cargos conferida" + total)
    elif ordem:
        linhas.append(
            f"**Ordem dos cargos pendente**  ·  {ordem.certos}/{len(ordem.moveis)} na posição certa"
        )
        if privado and ordem.isolados:
            nomes = [
                codigo(nome(destino.itens[k]), 32) if k in destino.itens else codigo(k)
                for k in ordem.isolados
            ]
            linhas.append("Movimentos recusados · " + ", ".join(nomes[:3]))
    if not lote.feitos and not ordem:
        linhas.append("Nenhuma alteração concluída.")
    if incompletos := sum(t.falta_estado_topico for t in lote.itens):
        linhas.append(f"Tópicos criados com arquivamento ou trava pendente · **{incompletos}**")
    assuntos = sum(t.falta_assunto for t in lote.itens)
    if assuntos:
        linhas.append(f"Canais criados com assunto pendente · **{assuntos}**")
        if not lote.suspenso:
            linhas.append(
                "Quando os itens citados estiverem disponíveis, complete os assuntos com `_cmd push`."
            )
    faltam = len(lote.itens) - len(lote.feitos) - len(lote.falhas)
    if lote.cancelado:
        if faltam:
            linhas.append(f"Ficaram na fila · **{faltam}**")
        linhas.append("As mudanças já aplicadas foram mantidas.")
    elif lote.suspenso:
        linhas.append("O bot vai conferir os dois servidores ao voltar.")
    elif lote.aviso:
        linhas.append(
            lote.aviso if privado else "As mudanças já aplicadas foram mantidas. Confira `_cmd push`."
        )
    if lote.falhas:
        linhas.append(f"**Pendências · {len(lote.falhas)}**")
        por_vaga = Counter(erro for _, erro in lote.falhas if erro in emojis.SEM_VAGAS.values())
        for erro, quantidade in por_vaga.items():
            linhas.append(f"**{quantidade}**  ·  {erro}")
        if privado:
            demais = [(etapa, erro) for etapa, erro in lote.falhas if erro not in por_vaga]
            for erro in por_vaga:
                nomes = [codigo(t.nome, 28) for t, causa in lote.falhas if causa == erro]
                linhas.append(", ".join(nomes[:4]) + (f" e mais {len(nomes) - 4}" if len(nomes) > 4 else ""))
            causas = Counter(erro for _, erro in demais)
            for erro, quantidade in causas.most_common(6):
                nomes = [codigo(t.nome, 32) for t, causa in demais if causa == erro]
                linhas.append(f"**{quantidade}**  ·  {curto(erro, 145)}")
                linhas.append(", ".join(nomes[:3]) + (f" e mais {quantidade - 3}" if quantidade > 3 else ""))
            if len(causas) > 6:
                linhas.append(f"-# Outros motivos · {len(causas) - 6}. Confira a prévia.")
        falhou_desempate = privado and any(
            erro in (EMPATE_RECUSADO, EMPATE_MANTIDO) for _, erro in lote.falhas
        )
        if falhou_desempate:
            linhas.append(
                "No destino, tente mover um dos cargos empatados para a posição desejada e salve. "
                "Depois, use `_cmd push` → **Só ordenar cargos**."
            )
        if por_vaga:
            linhas.append("Libere vagas no destino e revise com `_cmd push`.")
        elif not lote.aviso and not falhou_desempate:
            linhas.append("Use `_cmd push` para conferir o que faltou.")
    if privado and lote.restantes:
        so_ordem = len(lote.itens) == 1 and lote.itens[0].acao == "ordenar" and lote.itens[0].chave == "cargo"
        rotulo = "Outras mudanças fora deste push" if so_ordem else "Fora da seleção"
        linhas.append(f"-# {rotulo} · {lote.restantes}")
    if privado and lote.backup_acessos and not (lote.aviso and not lote.feitos):
        linhas.append(f"-# Permissões anteriores · `_cmd perms` no destino · Backup `{lote.lote}`")
    linhas.append(f"-# Início <t:{int(lote.inicio)}:t>  ·  Push {lote.lote}")
    itens = [ui.TextDisplay("\n".join(linhas))]
    if privado:
        itens = [servidor(destino, "Destino"), ui.Separator(), *itens]
    vista = ui.LayoutView(timeout=None)
    vista.add_item(ui.Container(*itens, accent_color=cor))
    return vista


def _campo_entrada(campo, valor, servidor):
    if campo in ("default_channel_ids", "channel_ids", "role_ids"):
        return ", ".join(nome(servidor.itens[k]) if k in servidor.itens else k for k in valor) or "Nenhum"
    if campo == "mode":
        return "Avançado" if valor else "Padrão"
    if campo == "type":
        return "Lista suspensa" if valor else "Botões"
    if campo == "single_select":
        return "Uma" if valor else "Várias"
    if campo == "in_onboarding":
        return "Na entrada" if valor else "Só em Canais e cargos"
    return _valor(campo, valor, servidor)


def _alteracao(linhas, rotulo, novo, anterior=None):
    if anterior is None:
        linhas.extend(_blocos(rotulo, novo))
    elif len(novo) + len(anterior) > 100:
        linhas.extend(_blocos(rotulo + " · antes", anterior))
        linhas.extend(_blocos(rotulo + " · depois", novo))
    else:
        linhas.append(f"**{rotulo}**  {codigo(anterior, 100)} → {codigo(novo, 100)}")


def _respostas(p, pergunta, anterior, linhas):
    pares = onboarding.mapas(p)[1].get(pergunta["id"], {})
    antigas = onboarding.por_id(anterior["options"]) if anterior else {}
    for op in pergunta["options"]:
        alvo = pares.get(op["id"])
        antes = antigas.get(alvo)
        depois = onboarding.traduzir_opcao(op, p.mapa, p.destino)
        dif = []
        for campo, rotulo in (
            ("title", "Nome"),
            ("description", "Descrição"),
            ("channel_ids", "Canais"),
            ("role_ids", "Cargos"),
        ):
            if not antes and (campo == "title" or not op[campo]):
                continue
            if antes and antes[campo] == depois[campo]:
                continue
            novo = _campo_entrada(campo, op[campo], p.origem)
            velho = _campo_entrada(campo, antes[campo], p.destino) if antes else None
            _alteracao(dif, rotulo, novo, velho)
        velho_emoji = (antes["emoji_id"] or antes["emoji_name"]) if antes else None
        if velho_emoji != (depois["emoji_id"] or depois["emoji_name"]):
            _alteracao(
                dif,
                "Emoji",
                op["emoji_name"] or op["emoji_id"] or "Nenhum",
                (antes["emoji_name"] or velho_emoji or "Nenhum") if antes else None,
            )
        if dif or not antes:
            linhas.append(("✏️ " if antes else "➕ ") + codigo(op["title"], 110))
            linhas.extend(dif)
    if anterior:
        existentes, meta = onboarding.ordem_comum(onboarding.por_id(pergunta["options"]), antigas, pares)
        if meta != existentes:
            _alteracao(
                linhas,
                "Ordem das opções",
                " → ".join(antigas[k]["title"] for k in meta),
                " → ".join(antigas[k]["title"] for k in existentes),
            )


def _detalhes_onboarding(p, m, pagina):
    titulo = f"## {ACOES[m.acao]} · {rotulo(m.item)}\n{codigo(m.item.nome, 110)}"
    linhas = []
    if m.bloqueio or m.aviso:
        linhas.append("**" + (m.bloqueio or m.aviso) + "**")
    if m.acao == "ordenar":
        atuais = m.item.dados["atual"]
        nomes = onboarding.por_id(p.destino.onboarding["prompts"])
        for pos, chave in enumerate(m.item.dados["desejada"], 1):
            antes = atuais.index(chave) + 1
            if antes != pos:
                linhas.append(f"**{antes} → {pos}**  ·  {codigo(nomes[chave]['title'], 100)}")
    elif m.acao == "excluir":
        linhas.append(f"A pergunta e suas {len(m.item.dados['options'])} opções serão removidas.")
    elif m.acao in ("criar", "editar"):
        anterior = None
        if m.acao == "editar":
            anterior = p.destino.onboarding
            if m.item.tipo == "pergunta":
                anterior = onboarding.por_id(anterior["prompts"])[m.alvo]
        for k in m.campos:
            if k == "options":
                _respostas(p, m.item.dados, anterior, linhas)
                linhas.extend("➖ " + codigo(t, 110) for t in m.remocoes)
            elif not (k == "title" and not anterior):
                _alteracao(
                    linhas,
                    CAMPOS[k],
                    _campo_entrada(k, m.item.dados[k], p.origem),
                    _campo_entrada(k, anterior[k], p.destino) if anterior else None,
                )
    paginas = [titulo]
    for linha_detalhe in linhas:
        if len(paginas[-1]) + len(linha_detalhe) > 950:
            paginas.append(titulo)
        paginas[-1] += "\n" + linha_detalhe
    return [ui.TextDisplay(paginas[pagina])], len(paginas)
