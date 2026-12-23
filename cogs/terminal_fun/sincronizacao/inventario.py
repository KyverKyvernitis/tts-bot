from __future__ import annotations

import asyncio
import re

import discord

from . import foruns, onboarding
from .emojis import capacidade
from .estado import Aviso, Item, Servidor, Vinculo

CANAIS = {0: "Texto", 2: "Voz", 4: "Categoria", 5: "Anúncios", 13: "Palco", 15: "Fórum", 16: "Mídia"}
ADMIN = "Você precisa da permissão **Administrador** nos dois servidores."
ACESSO = "Confira se o bot está nos dois servidores e se você administra ambos."
INCOMPLETO = "Não foi possível conferir todos os canais e cargos deste servidor."
MANTER_ADMIN = "Mantenha este cargo para não perder seu acesso de Administrador no destino."
MANTER_BOT = "A Osaka usa este cargo no destino. Ele será mantido."
MANTER_INTEGRACAO = "A Osaka preservou o cargo de bot ou integração."
TAGS_INTEGRACAO = {
    "integration_id",
    "premium_subscriber",
    "subscription_listing_id",
    "available_for_purchase",
    "guild_connections",
}


class CargoProtegido(Aviso):
    """Um cargo que não pode ser excluído não impede remover os demais."""


async def resolver(bot, argumento: str) -> str:
    valor = argumento.strip("<>").rstrip("/")
    if re.fullmatch(r"[0-9]{15,20}", valor):
        return valor
    if not re.fullmatch(
        r"(?:(?:https?://)?(?:www\.)?discord(?:\.gg|(?:app)?\.com/invite)/)?"
        r"([A-Za-z0-9_-]{1,100})(?:\?[^\s]*)?",
        valor,
    ):
        raise Aviso("Use `_cmd link <convite ou ID>`.")
    codigo = valor.split("?")[0].split("/")[-1]
    try:
        convite = await bot.fetch_invite(codigo, with_counts=False)
    except (discord.HTTPException, ValueError):
        raise Aviso("Convite inválido ou expirado. Você também pode usar o ID.") from None
    if convite.guild is None:
        raise Aviso("Escolha um convite de servidor.")
    return str(convite.guild.id)


def _poderes(guild, membro):
    if str(membro["user"]["id"]) == str(guild["owner_id"]):
        return discord.Permissions.all().value, (10**6, 0)
    ids = {str(chave) for chave in membro["roles"]} | {str(guild["id"])}
    # @everyone concede permissões, mas fica abaixo de todo cargo, inclusive
    # quando a API também informa posição zero para outros cargos.
    permissoes, topo = 0, (-1, 0)
    for cargo in guild["roles"]:
        if str(cargo["id"]) in ids:
            permissoes |= int(cargo["permissions"])
            if str(cargo["id"]) != str(guild["id"]):
                topo = max(topo, (cargo["position"], -int(cargo["id"])))
    if discord.Permissions(permissoes).administrator:
        permissoes = discord.Permissions.all().value
    return permissoes, topo


async def autorizar(bot, servidor: str, autor: int, *, com_membro=False, http=None):
    guild_id = int(servidor)
    http = http or bot.http
    if not bot.get_guild(guild_id):
        raise Aviso(ACESSO)
    try:
        guild, membro = await asyncio.gather(
            http.get_guild(guild_id, with_counts=False),
            http.get_member(guild_id, autor),
        )
    except (discord.Forbidden, discord.NotFound):
        raise Aviso(ACESSO) from None
    permissoes, _ = _poderes(guild, membro)
    if not discord.Permissions(permissoes).administrator:
        raise Aviso(ADMIN)
    return (guild, membro) if com_membro else guild


def cargos_administrador(guild, membro):
    if str(guild["owner_id"]) == str(membro["user"]["id"]):
        return set()
    ids = set(map(str, membro["roles"])) | {str(guild["id"])}
    return {
        str(r["id"])
        for r in guild["roles"]
        if str(r["id"]) in ids and discord.Permissions(int(r["permissions"])).administrator
    }


def _cargo(bruto, servidor):
    ident = str(bruto["id"])
    dados = {"name": bruto["name"], "permissions": str(bruto["permissions"])}
    if ident != servidor:
        cores = bruto.get("colors") or {}
        dados.update(
            colors={
                "primary_color": cores.get("primary_color", bruto.get("color", 0)),
                "secondary_color": cores.get("secondary_color"),
                "tertiary_color": cores.get("tertiary_color"),
            },
            hoist=bruto.get("hoist", False),
            mentionable=bruto.get("mentionable", False),
            icon=bruto.get("icon"),
            unicode_emoji=bruto.get("unicode_emoji"),
        )
    # Algumas tags são sinalizadas pela presença da chave, com valor null.
    tags = bruto.get("tags") or {}
    especial = not TAGS_INTEGRACAO.isdisjoint(tags)
    gerido = bruto.get("managed") or "bot_id" in tags or especial
    bot_id = str(tags.get("bot_id", ""))
    if especial or not (bot_id.isascii() and bot_id.isdecimal() and int(bot_id) > 0):
        bot_id = None
    return Item(
        "cargo",
        dados,
        posicao=bruto["position"],
        gerido="Bot" if bot_id else "Integração" if gerido else "",
        bot_id=bot_id,
    )


def _canal(bruto, itens):
    tipo = bruto["type"]
    if tipo not in CANAIS or "name" not in bruto or not bruto["name"]:
        return None
    locais, regras = [], []
    for entrada in bruto.get("permission_overwrites", []):
        chave = str(entrada["id"])
        regra = {
            "id": chave,
            "type": entrada["type"],
            "allow": str(entrada["allow"]),
            "deny": str(entrada["deny"]),
        }
        if entrada["type"] == 1 or (chave in itens and itens[chave].gerido):
            locais.append(regra)
        else:
            regras.append(regra)
    dados = {"name": bruto["name"], "permission_overwrites": sorted(regras, key=lambda r: r["id"])}
    if tipo != 4:
        dados.update(
            parent_id=str(bruto["parent_id"]) if bruto.get("parent_id") else None,
            nsfw=bruto.get("nsfw", False),
        )
    if tipo in (0, 5, 15, 16):
        dados.update(topic=bruto.get("topic") or None)
    if tipo in (0, 2, 13, 15, 16):
        dados.update(rate_limit_per_user=bruto.get("rate_limit_per_user", 0))
    if tipo in (2, 13):
        dados.update(
            bitrate=bruto.get("bitrate", 64000),
            user_limit=bruto.get("user_limit", 0),
            rtc_region=bruto.get("rtc_region"),
        )
    if tipo == 2:
        dados.update(video_quality_mode=bruto.get("video_quality_mode", 1))
    if tipo in (15, 16):
        dados.update(
            default_thread_rate_limit_per_user=bruto.get("default_thread_rate_limit_per_user", 0),
            default_sort_order=bruto.get("default_sort_order"),
        )
    etiquetas = []
    if tipo == 15:
        dados.update(default_forum_layout=bruto.get("default_forum_layout", 0))
        etiquetas = bruto.get("available_tags") or []
        dados["available_tags"] = foruns.definicoes(etiquetas)
    return Item(
        "categoria" if tipo == 4 else "canal",
        dados,
        canal=tipo,
        posicao=bruto.get("position", 0),
        locais=sorted(locais, key=lambda r: r["id"]),
        etiquetas=etiquetas,
    )


def _emoji(bruto):
    dados = {"name": bruto["name"], "roles": sorted(map(str, bruto.get("roles", [])))}
    return Item(
        "emoji",
        dados,
        animado=bruto.get("animated", False),
        gerido="Integração" if bruto.get("managed") else "",
    )


def _som(bruto):
    dados = {
        "name": bruto["name"],
        "volume": bruto.get("volume", 1),
        "emoji_id": str(bruto["emoji_id"]) if bruto.get("emoji_id") else None,
        "emoji_name": bruto.get("emoji_name"),
    }
    return Item("som", dados)


def _protegidos(guild):
    return {
        str(guild[c])
        for c in (
            "rules_channel_id",
            "public_updates_channel_id",
            "system_channel_id",
            "safety_alerts_channel_id",
            "afk_channel_id",
        )
        if guild.get(c)
    }


def montar(guild, canais, emojis, sons, membro_bot):
    servidor = str(guild["id"])
    perfil = {campo: guild.get(campo) for campo in ("name", "icon", "banner", "description")}
    itens = {"perfil": Item("servidor", perfil)}
    for bruto in guild["roles"]:
        item = _cargo(bruto, servidor)
        if item.bot_id == str(membro_bot["user"]["id"]):
            # O cargo da própria Osaka fica fixo mesmo com um cargo auxiliar acima.
            item.bot_id = None
        itens[str(bruto["id"])] = item
    for bruto in canais:
        canal = _canal(bruto, itens)
        if canal:
            itens[str(bruto["id"])] = canal
    assinantes = {
        str(cargo["id"])
        for cargo in guild["roles"]
        if (cargo.get("tags") or {}).get("subscription_listing_id")
    }
    for bruto in emojis:
        item = _emoji(bruto)
        item.de_assinante = not assinantes.isdisjoint(item.dados["roles"])
        itens[str(bruto["id"])] = item
    for bruto in sons:
        itens[str(bruto["sound_id"])] = _som(bruto)
    permissoes, hierarquia = _poderes(guild, membro_bot)
    nivel = guild.get("premium_tier")
    bitrate = {0: 96000, 1: 128000, 2: 256000, 3: 384000}.get(nivel, 96000)
    return Servidor(
        servidor,
        itens,
        set(guild.get("features", [])),
        _protegidos(guild),
        permissoes,
        hierarquia,
        limite_emojis=capacidade(guild),
        limite_sons={0: 8, 1: 24, 2: 36, 3: 48}.get(nivel),
        limite_bitrate=384000 if "VIP_REGIONS" in guild.get("features", ()) else bitrate,
        cargos_bot=set(map(str, membro_bot["roles"])),
        canais_incompletos=any(
            c.get("type") not in CANAIS or not c.get("name") or str(c.get("guild_id", servidor)) != servidor
            for c in canais
        ),
    )


def regras_canal(canal):
    # A sincronização normal separa as regras locais. Aqui até as exceções
    # individuais precisam voltar exatamente ao mesmo canal e membro.
    resultado = []
    for r in canal.get("permission_overwrites", []):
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


def capturar_acessos(s: Servidor):
    """Usa os mesmos dados completos e os mesmos IDs na limpeza e no push."""
    ids = {k for k, item in s.itens.items() if item.tipo == "cargo"}
    if s.canais_incompletos or s.id not in ids:
        raise Aviso(INCOMPLETO)
    dados = {}
    for k, item in s.itens.items():
        if item.tipo == "cargo":
            dados[k] = {"tipo": "cargo", "valor": str(int(item.dados["permissions"]))}
        elif item.tipo in ("categoria", "canal"):
            regras = regras_canal(
                {"permission_overwrites": item.dados["permission_overwrites"] + item.locais}
            )
            if any(r["type"] == 0 and r["id"] not in ids for r in regras):
                raise Aviso(INCOMPLETO)
            pai = item.dados.get("parent_id")
            dados[k] = {
                "tipo": item.tipo,
                "pai": str(pai) if pai else None,
                "canal": item.canal,
                "valor": regras,
            }
    return dados


async def ler(bot, guild, *, so_onboarding=False):
    gid = int(guild["id"])
    http = bot.http
    leituras = [
        http.get_all_guild_channels(gid),
        http.get_all_custom_emojis(gid),
        http.get_member(gid, bot.user.id),
        http.get_roles(gid),
    ]
    if not so_onboarding:
        leituras.append(http.get_soundboard_sounds(gid))
    canais, emojis, membro_bot, cargos, *sons = await asyncio.gather(*leituras)
    if {str(r["id"]) for r in guild["roles"]} != {str(r["id"]) for r in cargos}:
        raise Aviso("A lista de cargos mudou durante a leitura. Abra a prévia novamente.")
    servidor = montar(dict(guild, roles=cargos), canais, emojis, sons[0]["items"] if sons else [], membro_bot)
    if any(str(ch.id) not in servidor.itens for ch in getattr(bot.get_guild(gid), "channels", ())):
        servidor.canais_incompletos = True
    if so_onboarding:
        if not onboarding.suportado(servidor):
            raise Aviso(onboarding.LEITURA)
        servidor.onboarding = await onboarding.consultar(http, servidor.id)
        return servidor
    if servidor.limite_emojis is None:
        servidor.limite_emojis = getattr(bot.get_guild(gid), "emoji_limit", None)
    await asyncio.gather(foruns.ler(http, servidor), onboarding.ler(http, servidor))
    return servidor


async def _canal_excluido(bot, servidor, chave):
    # A listagem pode omitir canais invisíveis. Um 403 ou metadados ainda
    # presentes no gateway impedem que a perda de acesso vire uma exclusão.
    guild = bot.get_guild(int(servidor))
    if hasattr(guild, "get_channel") and guild.get_channel(int(chave)) is not None:
        return False
    try:
        await bot.http.get_channel(int(chave))
    except discord.NotFound as erro:
        return erro.code == 10003
    except discord.Forbidden:
        return False
    return False


async def _ausencias(bot, a, b, vinculo: Vinculo):
    for chave, alvo in vinculo.mapa(a.id).items():
        if chave in a.itens or alvo not in b.itens:
            continue
        tipo = vinculo.bases[a.id].get(chave, {}).get("_tipo")
        if (
            tipo in ("cargo", "emoji", "som")
            or tipo in ("canal", "categoria")
            and await _canal_excluido(bot, a.id, chave)
        ):
            a.ausencias.add(chave)


async def ler_par(bot, origem, destino, autor, vinculo=None, *, so_onboarding=False):
    (a, autor_a), (b, autor_b) = await asyncio.gather(
        autorizar(bot, origem, autor, com_membro=True),
        autorizar(bot, destino, autor, com_membro=True),
    )
    esquerda, direita = await asyncio.gather(
        ler(bot, a, so_onboarding=so_onboarding), ler(bot, b, so_onboarding=so_onboarding)
    )
    esquerda.admin_autor = cargos_administrador(a, autor_a)
    direita.admin_autor = cargos_administrador(b, autor_b)
    if vinculo and not so_onboarding:
        await asyncio.gather(
            _ausencias(bot, esquerda, direita, vinculo), _ausencias(bot, direita, esquerda, vinculo)
        )
    return esquerda, direita


async def validar_exclusao(bot, origem, destino, m, *, http=None):
    """Consulta só o recurso prestes a ser apagado, sem reler os demais pares."""
    http = http or bot.http
    gid = int(destino.id)
    if m.item.tipo == "cargo":
        if m.alvo == destino.id or m.alvo in destino.cargos_bot:
            raise CargoProtegido(MANTER_BOT)
        bruto = await http.get_role(gid, int(m.alvo))
        if str(bruto["id"]) != m.alvo:
            raise Aviso("O cargo do destino mudou. Revise a seleção.")
        alvo = _cargo(bruto, destino.id)
        if alvo.gerido:
            raise CargoProtegido(MANTER_INTEGRACAO)
        if (alvo.posicao, -int(m.alvo)) >= destino.hierarquia:
            raise CargoProtegido("O cargo está fora do alcance da Osaka.")
    elif m.item.tipo in ("categoria", "canal"):
        if not await _canal_excluido(bot, origem.id, m.chave):
            raise Aviso("Confira o acesso ao canal na origem.")
        if m.item.tipo == "categoria":
            canais = await http.get_all_guild_channels(gid)
            if any(str(c.get("parent_id")) == m.alvo for c in canais):
                raise Aviso("Mova ou remova primeiro os canais da categoria.")
        bruto, guild = await asyncio.gather(
            http.get_channel(int(m.alvo)), http.get_guild(gid, with_counts=False)
        )
        if m.alvo in _protegidos(guild):
            raise Aviso("Canal reservado nas configurações do servidor.")
        if str(bruto.get("guild_id", gid)) != destino.id:
            raise Aviso("Confira o servidor de destino.")
        alvo = _canal(bruto, destino.itens)
    elif m.item.tipo == "emoji":
        alvo = _emoji(await http.get_custom_emoji(gid, int(m.alvo)))
    elif m.item.tipo == "som":
        alvo = _som(await http.get_soundboard_sound(gid, int(m.alvo)))
    else:
        raise Aviso("Item protegido.")
    if (
        m.chave not in origem.ausencias
        or not alvo
        or alvo.dados != m.item.dados
        or alvo.locais != m.item.locais
        or alvo.canal != m.item.canal
        or m.alvo in destino.protegidos
        or alvo.gerido
    ):
        raise Aviso("O item ou o acesso mudou. Revise a exclusão.")
    if m.item.tipo in ("canal", "emoji", "cargo") and onboarding.suportado(destino):
        await onboarding.validar_remocao(http, destino, m.alvo)
    return alvo


def url_midia(servidor: str, chave: str, item: Item, campo="icon"):
    cdn = "https://cdn.discordapp.com"
    if item.tipo == "emoji":
        return f"{cdn}/emojis/{chave}.{'gif' if item.animado else 'png'}?size=128"
    if item.tipo == "som":
        return f"{cdn}/soundboard-sounds/{chave}"
    imagem = item.dados.get(campo)
    if not imagem:
        return None
    if item.tipo == "cargo":
        return f"{cdn}/role-icons/{chave}/{imagem}.png?size=64"
    pasta = "banners" if campo == "banner" else "icons"
    extensao = "gif" if imagem.startswith("a_") else "png"
    return f"{cdn}/{pasta}/{servidor}/{imagem}.{extensao}?size=1024"
